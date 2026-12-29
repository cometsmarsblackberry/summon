"""Exercise integration access through the real routes, middleware and error handlers."""

import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.database import Base, get_db
from app.main import app
from app.models import EnabledLocation, Reservation, ReservationStatus, SiteSetting, User
from app.models.instance import GameMap
from app.routers.auth import _session_serializer


STEAM_ID = "76561198000000001"
TOKEN = "test-api-access-token"
ROOT = "/api/v1/reservations"
BOOKING = f"{ROOT}/17"
OPERATIONS = {
    "create": ("POST", ROOT, {
        "json": {"locations": ["europe"]},
        "headers": {"Idempotency-Key": "test-discord-interaction-17"},
    }),
    "read": ("GET", BOOKING, {}),
    "join": ("GET", f"{BOOKING}/join", {}),
    "end": ("DELETE", BOOKING, {}),
}


def clients(*scopes):
    return json.dumps([{
        "client_id": "discord-bot",
        "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
        "steam_id": STEAM_ID,
        "scopes": scopes,
    }])


class ReservationAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = get_settings()
        self.enterContext(patch.multiple(
            self.settings, api_clients=clients(*OPERATIONS), admin_steam_ids="",
            beta_mode=True, beta_allowlist_steam_ids=STEAM_ID, hcaptcha_site_key="",
        ))
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        now = datetime.now(timezone.utc)
        async with self.sessions() as db:
            db.add_all([
                User(id=1, steam_id=STEAM_ID, display_name="Owner"),
                User(id=2, steam_id="76561198000000002", display_name="Other"),
            ])
            await db.flush()
            db.add(Reservation(
                id=17, reservation_number=501, user_id=1, api_client_id="discord-bot",
                location="europe", status=ReservationStatus.ACTIVE,
                starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1),
                sdr_ip="169.254.1.2", sdr_port=40001, sdr_tv_port=40002,
                enable_direct_connect=True, direct_ip="203.0.113.8", direct_port=27015,
                enable_rcon=True, owner_rcon_password="owner-secret",
                password="join-secret", tv_password="tv-secret", rcon_password="rcon-secret",
                logsecret="logs-secret", motd_token="motd-secret", plugin_api_key="plugin-secret",
            ))
            await db.commit()

        async def test_db():
            async with self.sessions() as db:
                yield db

        self.enterContext(patch.dict(app.dependency_overrides, {get_db: test_db}))
        self.http = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ))

    async def update_booking(self, **fields):
        async with self.sessions() as db:
            booking = await db.get(Reservation, 17)
            for name, value in fields.items():
                setattr(booking, name, value)
            await db.commit()

    async def request(self, operation, status, code=None):
        method, path, kwargs = OPERATIONS[operation]
        response = await self.http.request(method, path, **kwargs)
        self.assertEqual(status, response.status_code, response.text)
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertIn("application/json", response.headers["content-type"])
        if code:
            self.assertEqual(code, response.json()["detail"]["code"])
        if operation != "join" or status != 200:
            for value in ("-secret", "169.254.1.2", "203.0.113.8", TOKEN, STEAM_ID):
                self.assertNotIn(value, response.text)
        return response.json()

    async def test_browser_session_cannot_replace_bearer_authentication(self):
        del self.http.headers["authorization"]
        self.http.cookies.set("session", _session_serializer().dumps(
            {"user_id": 1, "steam_id": STEAM_ID}
        ))
        # Confirm the cookie actually works with the browser API.
        self.assertEqual(200, (await self.http.get("/api/reservations/17")).status_code)
        for operation in OPERATIONS:
            with self.subTest(operation=operation):
                await self.request(operation, 401, "invalid_token")

    async def test_bearer_token_does_not_authorize_browser_routes(self):
        for path in ("/api/reservations/17", "/api/reservations/17/events", "/api/account/export"):
            with self.subTest(path=path):
                self.assertEqual(401, (await self.http.get(path)).status_code)

    async def test_disabled_clients_and_missing_scopes_deny_each_operation(self):
        for operation in OPERATIONS:
            with self.subTest(operation=operation):
                self.settings.api_clients = "[]"
                await self.request(operation, 503, "api_unavailable")
                self.settings.api_clients = clients(*(OPERATIONS.keys() - {operation}))
                await self.request(operation, 403, "insufficient_scope")

    async def test_client_and_owner_must_both_match_even_for_the_same_steam_account(self):
        for owner, client in [(1, None), (1, "pugs"), (2, "discord-bot"), (None, None)]:
            await self.update_booking(user_id=owner, api_client_id=client)
            for operation in ("read", "join", "end"):
                with self.subTest(owner=owner, client=client, operation=operation):
                    await self.request(operation, 404, "reservation_not_found")
        async with self.sessions() as db:
            self.assertEqual(ReservationStatus.ACTIVE, (await db.get(Reservation, 17)).status)

    async def test_status_omits_connection_and_internal_details_even_with_all_scopes(self):
        status = await self.request("read", 200)
        self.assertEqual(17, status["id"])
        self.assertEqual("active", status["status"])
        self.assertEqual("europe", status["location"])
        self.assertFalse(status.keys() & {
            "connection", "password", "tv_password", "rcon_password", "owner_rcon_password",
            "sdr_ip", "sdr_port", "direct_ip", "direct_port", "plugin_api_key", "logsecret",
            "motd_token", "api_request_digest", "api_idempotency_digest",
        })
        await self.update_booking(status=ReservationStatus.FAILED, failure_reason="provider-secret")
        self.assertEqual("failed", (await self.request("read", 200))["status"])

    async def test_join_only_returns_the_sdr_addresses_and_current_passwords(self):
        self.settings.api_clients = clients("join")
        await self.update_booking(password="updated-secret", tv_password="updated-tv-secret")
        self.assertEqual(
            {
                "address": "169.254.1.2", "port": 40001, "password": "updated-secret",
                "sourcetv": {"address": "169.254.1.2", "port": 40002, "password": "updated-tv-secret"},
            },
            await self.request("join", 200),
        )

    async def test_join_leaves_out_sourcetv_until_the_server_reports_its_port(self):
        await self.update_booking(sdr_tv_port=None)
        join = await self.request("join", 200)
        self.assertEqual(40001, join["port"])
        self.assertIsNone(join["sourcetv"])

    async def test_join_never_publishes_a_direct_address_as_a_relay(self):
        # Both cloud and Instant can store a public fallback in sdr_ip.
        for direct in (False, True):
            for address in ("203.0.113.8", "169.254.1.999", "169.254.example", "::1"):
                with self.subTest(direct=direct, address=address):
                    await self.update_booking(enable_direct_connect=direct, sdr_ip=address)
                    await self.request("join", 409, "not_joinable")

    async def test_join_requires_valid_player_and_sourcetv_ports(self):
        for port in (-1, 0, 65536):
            with self.subTest(port=port):
                await self.update_booking(sdr_port=port)
                await self.request("join", 409, "not_joinable")
                await self.update_booking(sdr_port=40001, sdr_tv_port=port)
                self.assertIsNone((await self.request("join", 200))["sourcetv"])

    async def test_join_denies_unready_ended_and_expired_servers_even_with_a_direct_ip(self):
        for state in (ReservationStatus.PENDING, ReservationStatus.PROVISIONING, ReservationStatus.ENDED):
            with self.subTest(state=state):
                await self.update_booking(status=state)
                await self.request("join", 409)
        await self.update_booking(status=ReservationStatus.ACTIVE, sdr_ip=None)
        await self.request("join", 409)
        await self.update_booking(sdr_ip="169.254.1.2", ended_at=datetime.now(timezone.utc))
        await self.request("join", 409)
        await self.update_booking(ended_at=None, sdr_port=None)
        await self.request("join", 409)
        await self.update_booking(sdr_port=40001, ends_at=datetime.now(timezone.utc) - timedelta(seconds=5))
        await self.request("join", 409)

    async def prepare_creation(self):
        await self.update_booking(status=ReservationStatus.ENDED)
        async with self.sessions() as db:
            db.add_all([
                EnabledLocation(code="europe", name="Europe"),
                EnabledLocation(code="asia", name="Asia"),
                GameMap(name="cp_badlands", display_name="Badlands"),
            ])
            await db.commit()

    async def test_capacity_code_is_specific_to_v1(self):
        await self.prepare_creation()
        response = await self.http.post(
            ROOT, headers={"Idempotency-Key": "all-full"}, json={"locations": ["asia", "europe"]},
        )
        self.assertEqual(409, response.status_code)
        self.assertEqual("capacity", response.json()["detail"]["code"])
        self.http.cookies.set("session", _session_serializer().dumps(
            {"user_id": 1, "steam_id": STEAM_ID}
        ))
        response = await self.http.post("/api/reservations", json={"location": "europe"})
        self.assertEqual(409, response.status_code)
        self.assertEqual("location_capacity", response.json()["detail"]["code"])

    async def prepare_vac_check(self, age):
        await self.prepare_creation()
        async with self.sessions() as db:
            db.add(SiteSetting(key="steam_block_vac_banned", value="true"))
            user = await db.get(User, 1)
            user.has_vac_ban = False
            user.steam_data_updated_at = datetime.now(timezone.utc) - age if age else None
            await db.commit()
        self.summary = self.enterContext(patch(
            "app.routers.auth.get_steam_player_info", return_value={"communityvisibilitystate": 3},
        ))
        self.bans = self.enterContext(patch(
            "app.services.steam_trust.fetch_player_bans", return_value={"VACBanned": True},
        ))
        self.enterContext(patch("app.services.steam_trust.fetch_tf2_ownership", return_value=(None, None)))

    async def test_create_refreshes_stale_trust_before_booking(self):
        await self.prepare_vac_check(timedelta(days=60))
        await self.request("create", 403, "steam_trust")
        self.bans.assert_awaited_once_with(STEAM_ID)
        await self.request("create", 403, "steam_trust")
        self.bans.assert_awaited_once()

    async def test_create_uses_recent_trust_without_contacting_steam(self):
        await self.prepare_vac_check(timedelta(hours=23))
        await self.request("create", 409, "capacity")
        self.summary.assert_not_awaited()
        self.bans.assert_not_awaited()

    async def test_partial_refresh_cannot_renew_stale_ban_data(self):
        await self.prepare_vac_check(None)
        self.bans.return_value = None
        await self.request("create", 503, "steam_unavailable")
        self.bans.return_value = {"VACBanned": True}
        await self.request("create", 403, "steam_trust")
        self.assertEqual(2, self.bans.await_count)

    async def test_refresh_failure_does_not_authorize_a_stale_account(self):
        await self.prepare_vac_check(timedelta(hours=25))
        self.summary.side_effect = httpx.ConnectError("Steam unavailable")
        await self.request("create", 503, "steam_unavailable")

    async def test_replay_does_not_require_fresh_trust_or_another_server(self):
        from app.services.runtime import RuntimeCapacity

        await self.prepare_vac_check(timedelta(hours=23))
        with (
            patch("app.services.booking.ensure_location_capacity", return_value=RuntimeCapacity(0, 1)),
            patch("app.services.booking.provision_reservation_background", new=AsyncMock()) as start,
        ):
            created = await self.request("create", 202)
            async with self.sessions() as db:
                (await db.get(User, 1)).steam_data_updated_at = None
                await db.commit()
            self.assertEqual(created, await self.request("create", 202))
            start.assert_awaited_once()
            self.summary.assert_not_awaited()
