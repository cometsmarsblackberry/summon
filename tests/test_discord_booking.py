"""Offline tests for the Discord /summon booking pilot."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
from nacl.signing import SigningKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.database import Base, get_db
from app.main import app
from app.models import (
    DiscordActionToken,
    DiscordBookingDraft,
    DiscordInteractionReceipt,
    DiscordLink,
    EnabledLocation,
    Reservation,
    ReservationStatus,
    SiteSetting,
    User,
)
from app.models.instance import GameMap
from app.routers import auth as auth_router
from app.routers import discord as discord_router
from app.services import catalog as catalog_service
from app.services import discord_booking
from app.services import discord_client
from app.services.booking_views import is_safe_console_password, is_sdr_address
from app.services.csrf import generate_csrf_token, verify_csrf_token
from app.services.discord_security import (
    ALLOWED_MENTIONS_NONE,
    escape_discord_markdown,
    verify_discord_signature,
)
from app.services.runtime import RuntimeCapacity
from scripts import register_discord_commands

APP_ID = "123456789012345678"
GUILD_ID = "223456789012345678"
OTHER_GUILD_ID = "323456789012345678"
DISCORD_USER_1 = "423456789012345678"
DISCORD_USER_2 = "523456789012345678"
STEAM_1 = "76561198000000001"
STEAM_2 = "76561198000000002"
STEAM_ADMIN = "76561198000000099"
CLIENT_SECRET = "discord-client-secret-for-tests"

_INTERACTION_SEQ = 600000000000000000


def _next_id() -> str:
    global _INTERACTION_SEQ
    _INTERACTION_SEQ += 1
    return str(_INTERACTION_SEQ)


def _sign(signing_key: SigningKey, body: bytes, timestamp: str | None = None) -> dict[str, str]:
    ts = timestamp if timestamp is not None else str(int(time.time()))
    sig = signing_key.sign(ts.encode("ascii") + body).signature.hex()
    return {
        "Content-Type": "application/json",
        "X-Signature-Ed25519": sig,
        "X-Signature-Timestamp": ts,
    }


def _session_cookie(user_id: int, steam_id: str) -> str:
    return auth_router._session_serializer().dumps({"user_id": user_id, "steam_id": steam_id})


class DiscordBookingBaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.signing_key = SigningKey.generate()
        self.public_key_hex = self.signing_key.verify_key.encode().hex()
        self.settings = get_settings()
        self.enterContext(patch.multiple(
            self.settings,
            discord_booking_enabled=True,
            discord_application_id=APP_ID,
            discord_public_key=self.public_key_hex,
            discord_client_secret=CLIENT_SECRET,
            discord_allowed_guild_ids=GUILD_ID,
            base_url="https://summon.test",
            admin_steam_ids=STEAM_ADMIN,
            beta_mode=False,
            beta_allowlist_steam_ids="",
            hcaptcha_site_key="",
            hcaptcha_secret_key="",
            mge_logs_url="",
            mge_logs_apikey="",
        ))
        discord_router.reset_discord_runtime_state()
        catalog_service.clear_catalog_cache()

        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(self.engine.dispose)
        self.addAsyncCleanup(discord_booking.cancel_background_tasks)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        async def test_db():
            async with self.sessions() as db:
                yield db

        self.enterContext(patch.dict(app.dependency_overrides, {get_db: test_db}))
        self.enterContext(patch.object(discord_booking, "async_session_maker", self.sessions))
        self.enterContext(patch(
            "app.services.catalog.get_status_snapshot",
            new=AsyncMock(return_value={"singapore": {"reservable": True, "instant_available": True}}),
        ))

        async with self.sessions() as db:
            db.add_all([
                User(id=1, steam_id=STEAM_1, display_name="Player One"),
                User(id=2, steam_id=STEAM_2, display_name="Player Two"),
                User(id=3, steam_id=STEAM_ADMIN, display_name="Admin User", is_admin=True),
                EnabledLocation(code="singapore", name="Singapore", city="Singapore", country="Singapore", continent="Asia", enabled=True),
                GameMap(name="cp_process_f12", display_name="Process", enabled=True, in_league_rotation=True),
                GameMap(name="cp_badlands", display_name="Badlands", enabled=True, in_league_rotation=True),
            ])
            await db.commit()

        self.http = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://summon.test",
        ))

    async def link_user(self, user_id: int, discord_user_id: str, username: str = "tester") -> DiscordLink:
        async with self.sessions() as db:
            link = DiscordLink(
                link_id=f"link{user_id:012d}",
                discord_user_id=discord_user_id,
                discord_username=username,
                user_id=user_id,
            )
            db.add(link)
            await db.commit()
            await db.refresh(link)
            return link

    async def post_interaction(
        self,
        payload: dict,
        *,
        headers: dict[str, str] | None = None,
        timestamp: str | None = None,
        signing_key: SigningKey | None = None,
    ) -> httpx.Response:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        req_headers = _sign(signing_key or self.signing_key, body, timestamp=timestamp)
        if headers:
            req_headers.update(headers)
        return await self.http.post("/discord/interactions", content=body, headers=req_headers)

    def command_payload(
        self,
        subcommand: str,
        options: list[dict] | None = None,
        *,
        user_id: str = DISCORD_USER_1,
        guild_id: str | None = GUILD_ID,
        interaction_id: str | None = None,
        application_id: str = APP_ID,
        token: str = "ephemeral-interaction-token-secret",
    ) -> dict:
        payload: dict = {
            "id": interaction_id or _next_id(),
            "application_id": application_id,
            "type": 2,
            "token": token,
            "data": {
                "name": "summon",
                "options": [{"type": 1, "name": subcommand, "options": options or []}],
            },
        }
        if guild_id is not None:
            payload["guild_id"] = guild_id
            payload["member"] = {"user": {"id": user_id, "username": "player"}}
        else:
            payload["user"] = {"id": user_id, "username": "player"}
        return payload

    def component_payload(
        self,
        custom_id: str,
        *,
        user_id: str = DISCORD_USER_1,
        guild_id: str = GUILD_ID,
        interaction_id: str | None = None,
        token: str = "component-interaction-token-secret",
    ) -> dict:
        return {
            "id": interaction_id or _next_id(),
            "application_id": APP_ID,
            "type": 3,
            "guild_id": guild_id,
            "token": token,
            "member": {"user": {"id": user_id, "username": "player"}},
            "data": {"component_type": 2, "custom_id": custom_id},
        }


class SignatureAndEndpointTests(DiscordBookingBaseTest):
    async def test_disabled_by_default_returns_404(self):
        self.settings.discord_booking_enabled = False
        resp = await self.post_interaction({"type": 1, "application_id": APP_ID})
        self.assertEqual(404, resp.status_code)

    async def test_enabled_but_misconfigured_returns_503(self):
        self.settings.discord_client_secret = ""
        resp = await self.post_interaction({"type": 1, "application_id": APP_ID})
        self.assertEqual(503, resp.status_code)

    async def test_signed_ping_answered_before_guild_check(self):
        resp = await self.post_interaction({"type": 1, "application_id": APP_ID})
        self.assertEqual(200, resp.status_code)
        self.assertEqual({"type": 1}, resp.json())

    async def test_invalid_signature_tampered_body_and_wrong_app_id_rejected(self):
        other_key = SigningKey.generate()
        resp = await self.post_interaction({"type": 1, "application_id": APP_ID}, signing_key=other_key)
        self.assertEqual(401, resp.status_code)

        # Wrong application_id even with valid signature
        resp = await self.post_interaction({"type": 1, "application_id": "999999999999999999"})
        self.assertEqual(401, resp.status_code)

        # Tampered body
        body = json.dumps({"type": 1, "application_id": APP_ID}).encode()
        headers = _sign(self.signing_key, body)
        resp = await self.http.post("/discord/interactions", content=body + b" ", headers=headers)
        self.assertEqual(401, resp.status_code)

    async def test_stale_and_future_timestamps_and_duplicate_headers_rejected(self):
        old_ts = str(int(time.time()) - 600)
        future_ts = str(int(time.time()) + 600)
        self.assertEqual(401, (await self.post_interaction({"type": 1, "application_id": APP_ID}, timestamp=old_ts)).status_code)
        self.assertEqual(401, (await self.post_interaction({"type": 1, "application_id": APP_ID}, timestamp=future_ts)).status_code)

        # Duplicate signature headers
        body = json.dumps({"type": 1, "application_id": APP_ID}).encode()
        sig = self.signing_key.sign(str(int(time.time())).encode() + body).signature.hex()
        ts = str(int(time.time()))
        raw_headers = [
            (b"content-type", b"application/json"),
            (b"x-signature-ed25519", sig.encode()),
            (b"x-signature-ed25519", sig.encode()),
            (b"x-signature-timestamp", ts.encode()),
        ]
        # Verify missing headers return 401
        resp = await self.http.post("/discord/interactions", content=body)
        self.assertEqual(401, resp.status_code)
        self.assertFalse(verify_discord_signature(body, "not-hex", ts, self.public_key_hex))

        # Test raw duplicate headers via ASGI directly
        messages = []
        sent = False
        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}
        async def send(msg):
            messages.append(msg)
        await app(
            {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "POST", "scheme": "https", "path": "/discord/interactions",
                "raw_path": b"/discord/interactions", "query_string": b"",
                "headers": raw_headers, "server": ("summon.test", 443), "client": ("127.0.0.1", 12345),
            },
            receive, send,
        )
        self.assertEqual(401, messages[0]["status"])

    async def test_oversized_body_rejected_with_413(self):
        big_body = b"x" * (256 * 1024 + 1)
        headers = _sign(self.signing_key, big_body)
        resp = await self.http.post("/discord/interactions", content=big_body, headers=headers)
        self.assertEqual(413, resp.status_code)

    async def test_dm_and_unapproved_guild_rejected_with_403(self):
        dm_resp = await self.post_interaction(self.command_payload("status", guild_id=None))
        self.assertEqual(403, dm_resp.status_code)
        other_guild_resp = await self.post_interaction(self.command_payload("status", guild_id=OTHER_GUILD_ID))
        self.assertEqual(403, other_guild_resp.status_code)
        bot_payload = self.command_payload("status")
        bot_payload["member"]["user"]["bot"] = True
        bot_resp = await self.post_interaction(bot_payload)
        self.assertEqual(403, bot_resp.status_code)

    async def test_log_redacting_filter_and_malformed_unlink_json(self):
        from app.main import _SecretRedactingFilter

        flt = _SecretRedactingFilter()
        rec = logging.LogRecord(
            name="httpx", level=logging.INFO, pathname="", lineno=0,
            msg='PATCH https://discord.com/api/v10/webhooks/%s/%s/messages/@original?token=%s&code=%s',
            args=(APP_ID, "secret-interaction-tok", "secret-url-tok", "secret-oauth-code"),
            exc_info=None,
        )
        flt.filter(rec)
        rendered = rec.getMessage()
        for leaked in ("secret-interaction-tok", "secret-url-tok", "secret-oauth-code"):
            self.assertNotIn(leaked, rendered)
        self.assertIn("[REDACTED]", rendered)
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)

        self.http.cookies.set("session", _session_cookie(1, STEAM_1))
        bad_json = await self.http.post(
            "/discord/unlink",
            content=b"{not-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(400, bad_json.status_code)

    async def test_duplicate_interaction_id_rejected_with_409(self):
        iid = _next_id()
        first = await self.post_interaction(self.command_payload("link", interaction_id=iid))
        second = await self.post_interaction(self.command_payload("link", interaction_id=iid))
        self.assertEqual(200, first.status_code)
        self.assertEqual(409, second.status_code)

    async def test_rate_limiting_throttles_spam(self):
        for i in range(10):
            resp = await self.post_interaction(self.command_payload("status"))
            self.assertEqual(200, resp.status_code)
        throttled = await self.post_interaction(self.command_payload("status"))
        self.assertEqual(200, throttled.status_code)
        self.assertIn("Slow down", throttled.json()["data"]["content"])

    async def test_autocomplete_returns_canonical_values_capped_at_25(self):
        payload = {
            "id": _next_id(),
            "application_id": APP_ID,
            "type": 4,
            "guild_id": GUILD_ID,
            "member": {"user": {"id": DISCORD_USER_1}},
            "data": {
                "name": "summon",
                "options": [{
                    "type": 1, "name": "book",
                    "options": [{"type": 3, "name": "location", "value": "sing", "focused": True}],
                }],
            },
        }
        resp = await self.post_interaction(payload)
        self.assertEqual(200, resp.status_code)
        choices = resp.json()["data"]["choices"]
        self.assertEqual(1, len(choices))
        self.assertEqual("singapore", choices[0]["value"])
        self.assertIn("available", choices[0]["name"])


class AccountLinkingAndLifecycleTests(DiscordBookingBaseTest):
    async def test_unlinked_command_returns_ephemeral_link_prompt(self):
        resp = await self.post_interaction(self.command_payload("status"))
        self.assertEqual(200, resp.status_code)
        data = resp.json()["data"]
        self.assertEqual(64, data["flags"])
        self.assertEqual(ALLOWED_MENTIONS_NONE, data["allowed_mentions"])
        url = data["components"][0]["components"][0]["url"]
        self.assertTrue(url.startswith("https://summon.test/discord/link/start?token="))

    async def test_login_next_allowlist_blocks_open_redirects(self):
        self.assertEqual("/", auth_router._safe_login_next("https://evil.example/phish"))
        self.assertEqual("/", auth_router._safe_login_next("//evil.example/phish"))
        self.assertEqual("/", auth_router._safe_login_next("/admin"))
        self.assertEqual("/reservations/42", auth_router._safe_login_next("/reservations/42"))
        tok = "a" * 32
        self.assertEqual(f"/discord/link/start?token={tok}", auth_router._safe_login_next(f"/discord/link/start?token={tok}"))
        self.assertEqual(f"/discord/captcha?token={tok}", auth_router._safe_login_next(f"/discord/captcha?token={tok}"))

        # Unauthenticated /discord/link/start preserves next inside signed cookie
        raw_token = await self._issue_link_token(DISCORD_USER_1)
        r = await self.http.get(f"/discord/link/start?token={raw_token}", follow_redirects=False)
        self.assertEqual(302, r.status_code)
        self.assertTrue(r.headers["location"].startswith("/login?next="))

        login_resp = await self.http.get(r.headers["location"], follow_redirects=False)
        self.assertEqual(307, login_resp.status_code)
        self.assertIn("steamcommunity.com", login_resp.headers["location"])
        cookie_val = login_resp.cookies.get(auth_router.LOGIN_STATE_COOKIE)
        payload = auth_router._login_state_serializer().loads(cookie_val)
        self.assertEqual(f"/discord/link/start?token={raw_token}", payload["next"])
        # OpenID return_to must NOT carry extra query params
        self.assertNotIn("next=", login_resp.headers["location"].split("return_to=")[1].split("&")[0])

    async def _issue_link_token(self, discord_user_id: str) -> str:
        async with self.sessions() as db:
            return await discord_booking.create_link_action_token(discord_user_id, GUILD_ID, db)

    async def test_full_oauth_link_confirm_and_single_use_checks(self):
        raw_token = await self._issue_link_token(DISCORD_USER_1)
        self.http.cookies.set("session", _session_cookie(1, STEAM_1))

        start = await self.http.get(f"/discord/link/start?token={raw_token}", follow_redirects=False)
        self.assertEqual(302, start.status_code)
        self.assertIn("scope=identify", start.headers["location"])
        self.assertNotIn("prompt=none", start.headers["location"])
        self.assertEqual("no-referrer", start.headers.get("referrer-policy"))
        state = start.cookies.get("discord_oauth_state")
        self.assertIsNotNone(state)

        with (
            patch("app.routers.discord.exchange_oauth_code", new=AsyncMock(return_value={"access_token": "secret-oauth-tok", "refresh_token": "secret-refresh"})) as ex,
            patch("app.routers.discord.fetch_oauth_user", new=AsyncMock(return_value={"id": DISCORD_USER_1, "global_name": "Alice"})),
        ):
            cb = await self.http.get(f"/discord/link/callback?code=oauth-code-123&state={state}")
            self.assertEqual(200, cb.status_code)
            self.assertIn("Alice", cb.text)
            self.assertNotIn("secret-oauth-tok", cb.text)
            self.assertNotIn("secret-refresh", cb.text)
            ex.assert_awaited_once()

            # Replaying same OAuth state must fail
            self.http.cookies.set("discord_oauth_state", state)
            replay = await self.http.get(f"/discord/link/callback?code=oauth-code-123&state={state}")
            self.assertEqual(400, replay.status_code)

        import re
        confirm_token = re.search(r'name="confirm_token" value="([^"]+)"', cb.text).group(1)
        csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', cb.text).group(1)

        # Bad CSRF rejected
        bad_csrf = await self.http.post("/discord/link/confirm", data={"confirm_token": confirm_token, "csrf_token": "bad"})
        self.assertEqual(403, bad_csrf.status_code)

        # Cross-origin Origin header rejected
        bad_origin = await self.http.post(
            "/discord/link/confirm",
            data={"confirm_token": confirm_token, "csrf_token": csrf_token},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(403, bad_origin.status_code)

        # Valid confirm links account
        ok = await self.http.post(
            "/discord/link/confirm",
            data={"confirm_token": confirm_token, "csrf_token": csrf_token},
            headers={"Origin": "https://summon.test"},
        )
        self.assertEqual(200, ok.status_code)

        async with self.sessions() as db:
            link = await db.scalar(select(DiscordLink).where(DiscordLink.user_id == 1))
            self.assertIsNotNone(link)
            self.assertEqual(DISCORD_USER_1, link.discord_user_id)
            self.assertEqual("Alice", link.discord_username)

        # Reusing confirm token fails
        reuse = await self.http.post(
            "/discord/link/confirm",
            data={"confirm_token": confirm_token, "csrf_token": csrf_token},
        )
        self.assertEqual(400, reuse.status_code)

    async def test_mismatched_oauth_user_and_conflicts_rejected(self):
        raw_token = await self._issue_link_token(DISCORD_USER_1)
        self.http.cookies.set("session", _session_cookie(1, STEAM_1))
        start = await self.http.get(f"/discord/link/start?token={raw_token}", follow_redirects=False)
        state = start.cookies.get("discord_oauth_state")

        with (
            patch("app.routers.discord.exchange_oauth_code", new=AsyncMock(return_value={"access_token": "tok"})),
            patch("app.routers.discord.fetch_oauth_user", new=AsyncMock(return_value={"id": DISCORD_USER_2, "username": "Mallory"})),
        ):
            cb = await self.http.get(f"/discord/link/callback?code=code&state={state}")
            self.assertEqual(403, cb.status_code)

        # Existing link conflict blocks linking another user
        await self.link_user(1, DISCORD_USER_1)
        raw_token_2 = await self._issue_link_token(DISCORD_USER_1)
        self.http.cookies.set("session", _session_cookie(2, STEAM_2))
        conflict = await self.http.get(f"/discord/link/start?token={raw_token_2}", follow_redirects=False)
        self.assertEqual(409, conflict.status_code)

    async def test_unlink_works_when_disabled_and_revokes_drafts_and_tokens(self):
        link = await self.link_user(1, DISCORD_USER_1)
        async with self.sessions() as db:
            db.add(DiscordActionToken(
                token_hash=discord_booking.hash_token("pending-token"),
                discord_user_id=DISCORD_USER_1,
                guild_id=GUILD_ID,
                purpose="link",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            ))
            db.add(DiscordBookingDraft(
                draft_id="draft_to_revoke_1",
                link_id=link.link_id,
                user_id=1,
                discord_user_id=DISCORD_USER_1,
                guild_id=GUILD_ID,
                location="singapore",
                first_map="cp_process_f12",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            ))
            db.add(Reservation(
                id=10, reservation_number=100, user_id=1,
                api_client_id=discord_booking.discord_client_id(link),
                location="singapore", status=ReservationStatus.ACTIVE,
                starts_at=datetime.now(timezone.utc), ends_at=datetime.now(timezone.utc) + timedelta(hours=1),
                password="pw", rcon_password="rcon", tv_password="tv",
                motd_token="motd-10", logsecret="log-10",
            ))
            await db.commit()

        # Disable Discord booking — unlink MUST still work
        self.settings.discord_booking_enabled = False
        self.http.cookies.set("session", _session_cookie(1, STEAM_1))
        async with self.sessions() as db:
            user = await db.get(User, 1)
            csrf = generate_csrf_token(user, "discord-unlink")

        # Profile renders link info and unlink button
        prof = await self.http.get("/profile")
        self.assertEqual(200, prof.status_code)
        self.assertIn("Unlink Discord", prof.text)

        res = await self.http.post("/discord/unlink", data={"csrf_token": csrf}, follow_redirects=False)
        self.assertEqual(303, res.status_code)
        self.assertEqual("/profile", res.headers["location"])

        async with self.sessions() as db:
            self.assertIsNone(await db.scalar(select(DiscordLink).where(DiscordLink.user_id == 1)))
            self.assertEqual([], list((await db.execute(select(DiscordBookingDraft))).scalars().all()))
            self.assertEqual([], list((await db.execute(select(DiscordActionToken))).scalars().all()))
            # Existing reservation remains intact for web management
            self.assertIsNotNone(await db.get(Reservation, 10))

    async def test_export_and_both_account_deletion_paths_purge_discord_data(self):
        # Regular account
        link1 = await self.link_user(1, DISCORD_USER_1, username="Alice")
        self.http.cookies.set("session", _session_cookie(1, STEAM_1))
        exported = (await self.http.get("/api/account/export")).json()
        self.assertEqual(DISCORD_USER_1, exported["discord_link"]["discord_user_id"])
        self.assertEqual("Alice", exported["discord_link"]["discord_username"])

        async with self.sessions() as db:
            db.add(DiscordBookingDraft(
                draft_id="draft_del_123456",
                link_id=link1.link_id,
                user_id=1,
                discord_user_id=DISCORD_USER_1,
                guild_id=GUILD_ID,
                location="singapore",
                first_map="cp_process_f12",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            ))
            await db.commit()

        del_ok = await self.http.delete("/api/account")
        self.assertEqual(200, del_ok.status_code)
        async with self.sessions() as db:
            self.assertIsNone(await db.scalar(select(DiscordLink).where(DiscordLink.discord_user_id == DISCORD_USER_1)))
            self.assertEqual([], list((await db.execute(select(DiscordBookingDraft))).scalars().all()))

        # Banned skeleton deletion path
        async with self.sessions() as db:
            u2 = await db.get(User, 2)
            u2.is_banned = True
            await db.commit()
        await self.link_user(2, DISCORD_USER_2, username="BannedUser")
        self.http.cookies.set("session", _session_cookie(2, STEAM_2))
        del_banned = await self.http.delete("/api/account")
        self.assertEqual(200, del_banned.status_code)
        async with self.sessions() as db:
            self.assertIsNone(await db.scalar(select(DiscordLink).where(DiscordLink.discord_user_id == DISCORD_USER_2)))
            u2 = await db.get(User, 2)
            self.assertIsNotNone(u2.deleted_at)


class PermissionsBookingAndRecoveryTests(DiscordBookingBaseTest):
    async def test_admin_banned_and_non_beta_users_blocked(self):
        await self.link_user(3, DISCORD_USER_1)
        resp = await self.post_interaction(self.command_payload("status", user_id=DISCORD_USER_1))
        self.assertIn("Admin accounts", resp.json()["data"]["content"])

        # User in ADMIN_STEAM_IDS even if DB flag is False
        async with self.sessions() as db:
            u3 = await db.get(User, 3)
            u3.is_admin = False
            await db.commit()
        resp = await self.post_interaction(self.command_payload("status", user_id=DISCORD_USER_1))
        self.assertIn("Admin accounts", resp.json()["data"]["content"])

        # Banned user blocked
        await self.link_user(2, DISCORD_USER_2)
        async with self.sessions() as db:
            u2 = await db.get(User, 2)
            u2.is_banned = True
            await db.commit()
        resp = await self.post_interaction(self.command_payload("status", user_id=DISCORD_USER_2))
        self.assertIn("banned", resp.json()["data"]["content"].lower())

        # Non-beta user blocked
        self.settings.beta_mode = True
        self.settings.beta_allowlist_steam_ids = ""
        await self.link_user(1, "623456789012345678")
        resp = await self.post_interaction(self.command_payload("status", user_id="623456789012345678"))
        self.assertIn("beta access", resp.json()["data"]["content"].lower())

    async def test_preview_toggle_invalidates_old_button_and_cross_owner_rejected(self):
        await self.link_user(1, DISCORD_USER_1)
        await self.link_user(2, DISCORD_USER_2)

        resp = await self.post_interaction(self.command_payload(
            "book",
            options=[
                {"type": 3, "name": "location", "value": "singapore"},
                {"type": 3, "name": "map", "value": "cp_process_f12"},
                {"type": 3, "name": "config", "value": "auto"},
            ],
        ))
        self.assertEqual(200, resp.status_code)
        data = resp.json()["data"]
        self.assertEqual(64, data["flags"])
        self.assertIn("Singapore", data["content"])
        self.assertNotIn("MGE logs", data["content"])  # MGE not configured
        buttons = data["components"][0]["components"]
        book_r1 = buttons[0]["custom_id"]
        toggle_r1 = buttons[1]["custom_id"]

        # Cross-owner click rejected
        cross = await self.post_interaction(self.component_payload(book_r1, user_id=DISCORD_USER_2))
        self.assertIn("not available", cross.json()["data"]["content"].lower())

        # Toggle uploads -> revision 2
        toggled = await self.post_interaction(self.component_payload(toggle_r1, user_id=DISCORD_USER_1))
        self.assertEqual(7, toggled.json()["type"])
        self.assertIn("Uploads disabled", toggled.json()["data"]["content"])

        # Old revision 1 book button rejected
        stale = await self.post_interaction(self.component_payload(book_r1, user_id=DISCORD_USER_1))
        self.assertIn("updated", stale.json()["data"]["content"].lower())

    async def test_concurrent_book_clicks_create_exactly_one_reservation_and_edit_failure_does_not_block(self):
        link = await self.link_user(1, DISCORD_USER_1)
        draft = DiscordBookingDraft(
            draft_id="draft_race_123456",
            link_id=link.link_id,
            user_id=1,
            discord_user_id=DISCORD_USER_1,
            guild_id=GUILD_ID,
            location="singapore",
            first_map="cp_process_f12",
            config_file="auto",
            uploads_enabled=True,
            revision=1,
            state="preview",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        async with self.sessions() as db:
            db.add(draft)
            await db.commit()

        edit_mock = AsyncMock(return_value=False)  # Simulate Discord outage
        provision_mock = AsyncMock()
        with (
            patch("app.services.booking.ensure_location_capacity", return_value=RuntimeCapacity(0, 1)),
            patch("app.services.booking.provision_reservation_background", new=provision_mock),
            patch.object(discord_booking, "edit_interaction_response", new=edit_mock),
            patch.object(discord_booking, "STATUS_POLL_MAX_SECONDS", 0.0),
        ):
            await asyncio.gather(
                discord_booking.run_deferred_booking(
                    draft_id="draft_race_123456", revision=1,
                    discord_user_id=DISCORD_USER_1, guild_id=GUILD_ID,
                    application_id=APP_ID, interaction_token="tok-1",
                ),
                discord_booking.run_deferred_booking(
                    draft_id="draft_race_123456", revision=1,
                    discord_user_id=DISCORD_USER_1, guild_id=GUILD_ID,
                    application_id=APP_ID, interaction_token="tok-2",
                ),
            )
            await asyncio.sleep(0.05)

        async with self.sessions() as db:
            rows = list((await db.execute(select(Reservation))).scalars().all())
            self.assertEqual(1, len(rows))
        # Provisioning ran even though Discord edit returned False
        self.assertEqual(1, provision_mock.await_count)

    async def test_two_owners_can_book_concurrently(self):
        l1 = await self.link_user(1, DISCORD_USER_1)
        l2 = await self.link_user(2, DISCORD_USER_2)
        async with self.sessions() as db:
            db.add_all([
                DiscordBookingDraft(
                    draft_id="draft_u1_1234567", link_id=l1.link_id, user_id=1,
                    discord_user_id=DISCORD_USER_1, guild_id=GUILD_ID,
                    location="singapore", first_map="cp_process_f12",
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                ),
                DiscordBookingDraft(
                    draft_id="draft_u2_1234567", link_id=l2.link_id, user_id=2,
                    discord_user_id=DISCORD_USER_2, guild_id=GUILD_ID,
                    location="singapore", first_map="cp_badlands",
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                ),
            ])
            await db.commit()

        with (
            patch("app.services.booking.ensure_location_capacity", return_value=RuntimeCapacity(0, 2)),
            patch("app.services.booking.provision_reservation_background", new=AsyncMock()),
            patch.object(discord_booking, "edit_interaction_response", new=AsyncMock(return_value=True)),
            patch.object(discord_booking, "STATUS_POLL_MAX_SECONDS", 0.0),
        ):
            await asyncio.gather(
                discord_booking.run_deferred_booking(
                    draft_id="draft_u1_1234567", revision=1, discord_user_id=DISCORD_USER_1,
                    guild_id=GUILD_ID, application_id=APP_ID, interaction_token="t1",
                ),
                discord_booking.run_deferred_booking(
                    draft_id="draft_u2_1234567", revision=1, discord_user_id=DISCORD_USER_2,
                    guild_id=GUILD_ID, application_id=APP_ID, interaction_token="t2",
                ),
            )
            await asyncio.sleep(0.05)

        async with self.sessions() as db:
            rows = list((await db.execute(select(Reservation))).scalars().all())
            self.assertEqual(2, len(rows))

    async def test_captcha_required_flow_get_is_safe_and_post_uses_same_identity(self):
        self.settings.hcaptcha_site_key = "site-key"
        self.settings.hcaptcha_secret_key = "secret-key"
        link = await self.link_user(1, DISCORD_USER_1)
        async with self.sessions() as db:
            db.add(DiscordBookingDraft(
                draft_id="draft_cap_123456", link_id=link.link_id, user_id=1,
                discord_user_id=DISCORD_USER_1, guild_id=GUILD_ID,
                location="singapore", first_map="cp_process_f12",
                revision=1, state="preview",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            ))
            await db.commit()

        edit_mock = AsyncMock(return_value=True)
        with (
            patch("app.services.booking.ensure_location_capacity", return_value=RuntimeCapacity(0, 1)),
            patch.object(discord_booking, "edit_interaction_response", new=edit_mock),
        ):
            await discord_booking.run_deferred_booking(
                draft_id="draft_cap_123456", revision=1, discord_user_id=DISCORD_USER_1,
                guild_id=GUILD_ID, application_id=APP_ID, interaction_token="tok-cap",
            )

        finish_url = edit_mock.await_args.args[2]["components"][0]["components"][0]["url"]
        token = finish_url.split("token=")[1]
        self.http.cookies.set("session", _session_cookie(1, STEAM_1))

        # GET must never create a reservation
        page = await self.http.get(f"/discord/captcha?token={token}")
        self.assertEqual(200, page.status_code)
        self.assertEqual("no-referrer", page.headers.get("referrer-policy"))
        async with self.sessions() as db:
            self.assertEqual([], list((await db.execute(select(Reservation))).scalars().all()))

        import re
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)

        # Failed captcha keeps draft retryable
        with (
            patch("app.services.booking.ensure_location_capacity", return_value=RuntimeCapacity(0, 1)),
            patch("app.services.captcha.verify_captcha", new=AsyncMock(return_value=False)),
        ):
            fail_resp = await self.http.post(
                "/discord/captcha",
                data={"token": token, "csrf_token": csrf, "h-captcha-response": "bad"},
            )
            self.assertEqual(400, fail_resp.status_code)

        # Successful retry creates one reservation with draft's RequestIdentity
        with (
            patch("app.services.booking.ensure_location_capacity", return_value=RuntimeCapacity(0, 1)),
            patch("app.services.captcha.verify_captcha", new=AsyncMock(return_value=True)),
            patch("app.services.booking.provision_reservation_background", new=AsyncMock()),
        ):
            ok_resp = await self.http.post(
                "/discord/captcha",
                data={"token": token, "csrf_token": csrf, "h-captcha-response": "good"},
                follow_redirects=False,
            )
            self.assertEqual(303, ok_resp.status_code)

        async with self.sessions() as db:
            rows = list((await db.execute(select(Reservation))).scalars().all())
            self.assertEqual(1, len(rows))
            self.assertEqual(discord_booking.discord_client_id(link), rows[0].api_client_id)

    async def test_connect_command_sdr_only_and_password_safety(self):
        link = await self.link_user(1, DISCORD_USER_1)
        now = datetime.now(timezone.utc)
        async with self.sessions() as db:
            res = Reservation(
                id=50, reservation_number=501, user_id=1,
                api_client_id=discord_booking.discord_client_id(link),
                location="singapore", status=ReservationStatus.ACTIVE,
                starts_at=now - timedelta(minutes=5), ends_at=now + timedelta(hours=2),
                sdr_ip="203.0.113.10", sdr_port=27015,  # Public IP fallback!
                enable_direct_connect=True, direct_ip="203.0.113.10", direct_port=27015,
                password="safePassword1", rcon_password="rcon-secret", tv_password="tv-secret",
                motd_token="motd-50", logsecret="log-50",
            )
            db.add(res)
            await db.commit()

        # Public IP fallback in sdr_ip must NOT be disclosed
        resp = await self.post_interaction(self.component_payload("d:cn:50"))
        self.assertNotIn("203.0.113.10", resp.text)
        self.assertNotIn("safePassword1", resp.text)
        self.assertIn("Open Summon for connection options", resp.json()["data"]["content"])

        # Valid SDR FakeIP works and re-reads current password
        async with self.sessions() as db:
            res = await db.get(Reservation, 50)
            res.sdr_ip = "169.254.10.20"
            res.sdr_port = 40001
            res.password = "newPass99"
            await db.commit()
        resp = await self.post_interaction(self.component_payload("d:cn:50"))
        self.assertIn("connect 169.254.10.20:40001; password newPass99", resp.json()["data"]["content"])

        # Unsafe password with semicolon falls back to website
        async with self.sessions() as db:
            res = await db.get(Reservation, 50)
            res.password = "bad;quit"
            await db.commit()
        resp = await self.post_interaction(self.component_payload("d:cn:50"))
        self.assertNotIn("bad;quit", resp.text)
        self.assertIn("cannot be safely formatted", resp.json()["data"]["content"])

        # Expired reservation hides credentials
        async with self.sessions() as db:
            res = await db.get(Reservation, 50)
            res.password = "safePass1"
            res.ends_at = now - timedelta(seconds=10)
            await db.commit()
        resp = await self.post_interaction(self.component_payload("d:cn:50"))
        self.assertNotIn("safePass1", resp.text)

    async def test_web_reservation_hidden_and_stale_end_button_leaves_newer_untouched(self):
        link = await self.link_user(1, DISCORD_USER_1)
        now = datetime.now(timezone.utc)
        async with self.sessions() as db:
            db.add_all([
                Reservation(
                    id=60, reservation_number=601, user_id=1, api_client_id=None,  # web booking
                    location="singapore", status=ReservationStatus.ACTIVE,
                    starts_at=now, ends_at=now + timedelta(hours=1),
                    sdr_ip="169.254.1.1", sdr_port=40001,
                    password="web-pw-secret", rcon_password="rcon", tv_password="tv",
                    motd_token="motd-60", logsecret="log-60",
                ),
                Reservation(
                    id=61, reservation_number=602, user_id=1,
                    api_client_id=discord_booking.discord_client_id(link),
                    location="singapore", status=ReservationStatus.ENDED,
                    starts_at=now - timedelta(hours=2), ends_at=now - timedelta(hours=1),
                    ended_at=now - timedelta(hours=1),
                    password="old-pw", rcon_password="rcon", tv_password="tv",
                    motd_token="motd-61", logsecret="log-61",
                ),
                Reservation(
                    id=62, reservation_number=603, user_id=1,
                    api_client_id=discord_booking.discord_client_id(link),
                    location="singapore", status=ReservationStatus.ACTIVE,
                    starts_at=now, ends_at=now + timedelta(hours=2),
                    password="new-pw", rcon_password="rcon", tv_password="tv",
                    motd_token="motd-62", logsecret="log-62",
                ),
            ])
            await db.commit()

        # Web reservation cannot be accessed via Discord button
        web_resp = await self.post_interaction(self.component_payload("d:cn:60"))
        self.assertNotIn("web-pw-secret", web_resp.text)
        self.assertIn("not found", web_resp.json()["data"]["content"].lower())

        # Stale end button for #602 leaves #603 active
        stale_end = await self.post_interaction(self.component_payload("d:ec:61"))
        self.assertEqual(200, stale_end.status_code)
        async with self.sessions() as db:
            self.assertEqual(ReservationStatus.ACTIVE, (await db.get(Reservation, 62)).status)

    async def test_discord_client_honors_429_and_never_logs_secrets(self):
        attempts = 0
        def handler(request: httpx.Request):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"retry_after": 0.01})
            return httpx.Response(200, json={"id": "1"})

        transport = httpx.MockTransport(handler)
        orig_async_client = httpx.AsyncClient
        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_async_client(*args, **kwargs)

        secret_tok = "SUPER_SECRET_INTERACTION_TOKEN_999"
        with (
            patch.object(discord_client.httpx, "AsyncClient", side_effect=fake_client),
            self.assertLogs("app.services.discord_client", level="INFO") as logs,
        ):
            ok = await discord_client.edit_interaction_response(APP_ID, secret_tok, {"content": "hi"})
        self.assertTrue(ok)
        self.assertEqual(2, attempts)
        joined = "\n".join(logs.output)
        self.assertNotIn(secret_tok, joined)
        self.assertNotIn("/webhooks/", joined)

    def test_helpers_and_register_script(self):
        self.assertTrue(is_sdr_address("169.254.1.2"))
        self.assertFalse(is_sdr_address("203.0.113.1"))
        self.assertFalse(is_safe_console_password("a;quit"))
        self.assertFalse(is_safe_console_password("a b"))
        self.assertTrue(is_safe_console_password("Abc123!@#"))
        self.assertIn("\\@everyone", escape_discord_markdown("@everyone"))

        payload = register_discord_commands.build_command_payload()
        self.assertEqual("summon", payload[0]["name"])
        self.assertEqual([0], payload[0]["contexts"])

        seen = []
        def handler(request: httpx.Request):
            seen.append((request.method, str(request.url)))
            if request.url.path.endswith("/oauth2/token"):
                return httpx.Response(200, json={"access_token": "tok"})
            return httpx.Response(200, json=[{"name": "summon"}])

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            res = register_discord_commands.register_guild_commands(
                application_id=APP_ID, client_secret="sec", guild_id=GUILD_ID, client=client,
            )
        self.assertEqual(1, len(res))
        self.assertEqual(
            [
                ("POST", "https://discord.com/api/v10/oauth2/token"),
                ("PUT", f"https://discord.com/api/v10/applications/{APP_ID}/guilds/{GUILD_ID}/commands"),
            ],
            seen,
        )


if __name__ == "__main__":
    unittest.main()
