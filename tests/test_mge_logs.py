import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, _create_and_migrate
from app.models import Reservation, ReservationStatus
from app.models.upload_link import UploadLink, UploadType
from app.routers import internal, reservations
from app.services import mge_logs
from app.services.orchestrator import build_reservation_config

SITE = "https://logs.example.test"


def settings(url=SITE, key="mge-key"):
    return SimpleNamespace(mge_logs_url=url, mge_logs_apikey=key)


class MGELogURLTests(unittest.TestCase):
    def parse(self, link, base=SITE):
        with patch.object(mge_logs, "get_settings", return_value=settings(base)):
            return mge_logs.parse_mge_log_url(link)

    def test_accepts_links_to_logs_on_the_configured_site(self):
        self.assertEqual(12, self.parse("https://logs.example.test/12"))
        self.assertEqual(12, self.parse(" https://LOGS.example.test/12 "))
        self.assertEqual(7, self.parse("https://example.test/mge/7", base="https://example.test/mge/"))

    def test_rejects_other_links(self):
        for link in [
            "https://evil.test/12",
            "https://logs.example.test.evil.test/12",
            "https://logs.example.test/12?x=1",
            "https://logs.example.test/12#x",
            "https://logs.example.test/012",
            "https://logs.example.test/12/raw",
            "https://logs.example.test/",
            "http://logs.example.test/12",
            "javascript:alert(1)//logs.example.test/12",
            "",
        ]:
            with self.subTest(link=link):
                self.assertIsNone(self.parse(link))

    def test_accepts_the_sites_own_scheme_for_local_setups(self):
        # The Summon plugin rewrites http:// to https://, so both arrive.
        self.assertEqual(3, self.parse("http://localhost:3417/3", base="http://localhost:3417"))
        self.assertEqual(3, self.parse("https://localhost:3417/3", base="http://localhost:3417"))

    def test_label_names_the_site(self):
        for url, label in [
            ("https://logs.example.test/", "logs.example.test"),
            ("https://example.test/mge/", "example.test/mge"),
            ("http://localhost:3417", "localhost:3417"),
            ("", ""),
        ]:
            with self.subTest(url=url):
                with patch.object(mge_logs, "get_settings", return_value=settings(url)):
                    self.assertEqual(label, mge_logs.mge_logs_site_label())

    def test_rejects_everything_when_not_configured(self):
        self.assertIsNone(self.parse("https://logs.example.test/12", base=""))

    def test_upload_url_needs_both_settings(self):
        with patch.object(mge_logs, "get_settings", return_value=settings(SITE + "/")):
            self.assertEqual(f"{SITE}/api/v1/logs/upload", mge_logs.mge_logs_upload_url())
        with patch.object(mge_logs, "get_settings", return_value=settings(key=" ")):
            self.assertEqual("", mge_logs.mge_logs_upload_url())
        with patch.object(mge_logs, "get_settings", return_value=settings(url="")):
            self.assertEqual("", mge_logs.mge_logs_upload_url())


class DuelTitleTests(unittest.TestCase):
    def test_one_versus_one(self):
        summary = {
            "arena": "Badlands Middle 4 [1v1 MGE]",
            "aborted": False,
            "players": [
                {"name": "Bob", "team": "Blue", "score": 15, "won": False},
                {"name": "Alice", "team": "Red", "score": 20, "won": True},
            ],
        }
        self.assertEqual("Alice 20–15 Bob · Badlands Middle", mge_logs.duel_title(summary))

    def test_two_versus_two(self):
        summary = {
            "arena": "Ultiduo [2v2]",
            "players": [
                {"name": "A", "team": "Red", "score": 5, "won": True},
                {"name": "B", "team": "Red", "score": 5, "won": True},
                {"name": "C", "team": "Blue", "score": 3, "won": False},
                {"name": "D", "team": "Blue", "score": 3, "won": False},
            ],
        }
        self.assertEqual("A & B 5–3 C & D · Ultiduo", mge_logs.duel_title(summary))

    def test_aborted_duel_uses_teams(self):
        summary = {
            "aborted": True,
            "players": [
                {"name": "Blu", "team": "Blue", "score": 2, "won": False},
                {"name": "Red", "team": "Red", "score": 1, "won": False},
            ],
        }
        self.assertEqual("Red 1–2 Blu", mge_logs.duel_title(summary))

    def test_drops_control_characters_and_caps_length(self):
        summary = {
            "players": [
                {"name": "A\x07" + "x" * 300, "team": "Red", "score": 1, "won": True},
                {"name": "B", "team": "Blue", "score": 0, "won": False},
            ],
        }
        title = mge_logs.duel_title(summary)
        self.assertNotIn("\x07", title)
        self.assertEqual(mge_logs.MAX_TITLE_LENGTH, len(title))

    def test_no_players_gives_no_title(self):
        self.assertIsNone(mge_logs.duel_title({"players": []}))
        self.assertIsNone(mge_logs.duel_title({}))


class ReservationConfigTests(unittest.TestCase):
    def reservation(self):
        return SimpleNamespace(
            id=1, reservation_number=1, location="test", password="pw", rcon_password="rcon",
            tv_password="tv", first_map="mge_training_v8_beta4b", config_file=None, logsecret="s",
            ends_at=datetime.now(timezone.utc) + timedelta(hours=1), plugin_api_key="plugin",
            enable_direct_connect=False, enable_logs_tf_upload=True, enable_demos_tf_upload=True,
            motd_token="motd",
        )

    def test_passes_the_upload_url_and_key_to_the_agent(self):
        reservation = self.reservation()
        reservation.enable_mge_logs_upload = False
        with patch.object(mge_logs, "get_settings", return_value=settings()), \
                patch("app.services.orchestrator.settings.mge_logs_apikey", "mge-key"):
            config = build_reservation_config(reservation)
        self.assertEqual(f"{SITE}/api/v1/logs/upload", config["mge_logs_upload_url"])
        self.assertEqual("mge-key", config["mge_logs_apikey"])
        self.assertFalse(config["enable_mge_logs_upload"])

    def test_sends_nothing_when_not_configured(self):
        with patch.object(mge_logs, "get_settings", return_value=settings(url="")), \
                patch("app.services.orchestrator.settings.mge_logs_apikey", "mge-key"):
            config = build_reservation_config(self.reservation())
        self.assertEqual("", config["mge_logs_upload_url"])
        self.assertEqual("", config["mge_logs_apikey"])


class ReportMGELogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        path = Path(self.tempdir.name) / "mge-logs.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        now = datetime.now(timezone.utc)
        async with self.sessions() as db:
            db.add(Reservation(
                id=401, reservation_number=401, user_id=7, location="test",
                starts_at=now, ends_at=now + timedelta(hours=2),
                first_map="mge_training_v8_beta4b", current_map="mge_training_v8_beta4b",
                password="pw", rcon_password="rcon", tv_password="tv",
                motd_token="motd-401", logsecret="log", plugin_api_key="key",
                status=ReservationStatus.ACTIVE,
            ))
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.tempdir.cleanup()

    async def report(self, url, external_id="260428051241f6e8", title="Alice 20–15 Bob"):
        fetch = AsyncMock(return_value=title)
        with (
            patch.object(mge_logs, "get_settings", return_value=settings()),
            patch.object(internal, "async_session_maker", self.sessions),
            patch.object(internal, "validate_reservation_api_key", AsyncMock(return_value=True)),
            patch.object(internal, "fetch_duel_title", fetch),
        ):
            response = await internal.report_upload_link(
                401,
                internal.UploadLinkRequest(type="mge_log", external_id=external_id, url=url),
                x_api_key="key",
            )
        return response, fetch

    async def links(self):
        async with self.sessions() as db:
            return (await db.execute(select(UploadLink))).scalars().all()

    async def test_stores_the_canonical_link_and_title(self):
        # The plugin rewrites http:// to https://; the stored link is the site's own.
        response, fetch = await self.report("https://logs.example.test/12")
        self.assertTrue(response.success)
        fetch.assert_awaited_once_with(12)

        [link] = await self.links()
        self.assertEqual(UploadType.MGE_LOG, link.type)
        self.assertEqual("260428051241f6e8", link.external_id)
        self.assertEqual("https://logs.example.test/12", link.url)
        self.assertEqual("Alice 20–15 Bob", link.title)

    async def test_ignores_repeated_reports(self):
        await self.report("https://logs.example.test/12")
        _, fetch = await self.report("https://logs.example.test/12")
        fetch.assert_not_awaited()
        self.assertEqual(1, len(await self.links()))

    async def test_simultaneous_reports_both_succeed_and_store_one_link(self):
        # Both requests must pass the initial lookup before either can insert.
        barrier = asyncio.Barrier(2)

        async def fetch_title(log_id):
            await asyncio.wait_for(barrier.wait(), timeout=5)
            return "Alice 20–15 Bob"

        body = internal.UploadLinkRequest(type="mge_log", external_id="match", url=f"{SITE}/12")
        with (
            patch.object(mge_logs, "get_settings", return_value=settings()),
            patch.object(internal, "async_session_maker", self.sessions),
            patch.object(internal, "validate_reservation_api_key", AsyncMock(return_value=True)),
            patch.object(internal, "fetch_duel_title", fetch_title),
        ):
            responses = await asyncio.gather(
                internal.report_upload_link(401, body, x_api_key="key"),
                internal.report_upload_link(401, body, x_api_key="key"),
            )
        self.assertTrue(all(response.success for response in responses))
        [link] = await self.links()
        self.assertEqual("Alice 20–15 Bob", link.title)

    async def test_migration_deduplicates_only_matching_uploads_and_is_repeatable(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("DROP INDEX uq_upload_links_reservation_type_external_id"))
            await conn.execute(text("""
                INSERT INTO upload_links (id, reservation_id, type, external_id, url, title) VALUES
                    (1, 401, 'MGE_LOG', 'match', 'url', NULL),
                    (2, 401, 'MGE_LOG', 'match', 'url', 'Duel'),
                    (3, 401, 'MGE_LOG', 'match', 'url', 'Duel'),
                    (4, 401, 'LOG', 'match', 'log', NULL),
                    (5, 402, 'MGE_LOG', 'match', 'other', NULL),
                    (6, 401, 'MGE_LOG', 'another', 'another', NULL)
            """))
            await _create_and_migrate(conn)
            await _create_and_migrate(conn)

        self.assertEqual([2, 4, 5, 6], sorted(link.id for link in await self.links()))
        with self.assertRaises(IntegrityError):
            async with self.engine.begin() as conn:
                await conn.execute(text("""
                    INSERT INTO upload_links (reservation_id, type, external_id, url)
                    VALUES (401, 'MGE_LOG', 'match', 'url')
                """))

    async def test_stores_the_link_when_the_site_gives_no_title(self):
        await self.report("https://logs.example.test/12", title=None)
        [link] = await self.links()
        self.assertIsNone(link.title)

    async def test_rejects_links_to_other_sites(self):
        with self.assertRaises(HTTPException) as caught:
            await self.report("https://evil.test/12")
        self.assertEqual(400, caught.exception.status_code)
        self.assertEqual([], await self.links())

    async def test_follows_its_own_setting(self):
        async with self.sessions() as db:
            reservation = await db.get(Reservation, 401)
            reservation.enable_logs_tf_upload = False
            await db.commit()
        # logs.tf being off does not matter.
        await self.report("https://logs.example.test/12")
        self.assertEqual(1, len(await self.links()))

        async with self.sessions() as db:
            reservation = await db.get(Reservation, 401)
            reservation.enable_mge_logs_upload = False
            await db.commit()
        response, fetch = await self.report("https://logs.example.test/13", external_id="other")
        self.assertTrue(response.success)
        fetch.assert_not_awaited()
        self.assertEqual(1, len(await self.links()))

    async def test_upload_settings_endpoint_changes_mge_logs(self):
        user = SimpleNamespace(id=7, is_admin=False)
        configure = AsyncMock(return_value=True)
        async with self.sessions() as db:
            with patch.object(reservations, "configure_uploads_runtime", configure):
                response = await reservations.update_upload_settings(
                    401,
                    reservations.UploadSettingsRequest(
                        enable_logs_tf_upload=True,
                        enable_demos_tf_upload=True,
                        enable_mge_logs_upload=False,
                    ),
                    user=user,
                    db=db,
                )
        self.assertFalse(response["enable_mge_logs_upload"])
        self.assertFalse(configure.await_args.kwargs["mge_logs"])
        async with self.sessions() as db:
            self.assertFalse((await db.get(Reservation, 401)).enable_mge_logs_upload)

    async def test_new_reservations_default_to_on(self):
        async with self.sessions() as db:
            self.assertTrue((await db.get(Reservation, 401)).enable_mge_logs_upload)

    async def test_rejects_long_external_ids(self):
        with self.assertRaises(HTTPException) as caught:
            await self.report("https://logs.example.test/12", external_id="x" * 65)
        self.assertEqual(400, caught.exception.status_code)

    async def test_uploads_api_returns_titles(self):
        await self.report("https://logs.example.test/12")
        user = SimpleNamespace(id=7, is_admin=False)
        async with self.sessions() as db:
            response = await reservations.get_reservation_uploads(401, user=user, db=db)
        [upload] = response["uploads"]
        self.assertEqual("mge_log", upload["type"])
        self.assertEqual("https://logs.example.test/12", upload["url"])
        self.assertEqual("Alice 20–15 Bob", upload["title"])


class FetchDuelTitleTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_the_summary(self):
        import httpx

        def handler(request):
            self.assertEqual("https://logs.example.test/api/v1/logs/12", str(request.url))
            return httpx.Response(200, json={
                "arena": "Spire",
                "players": [
                    {"name": "Alice", "team": "Red", "score": 20, "won": True},
                    {"name": "Bob", "team": "Blue", "score": 3, "won": False},
                ],
            })

        real_client = httpx.AsyncClient
        with patch.object(mge_logs, "get_settings", return_value=settings()), \
                patch.object(mge_logs.httpx, "AsyncClient",
                             lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
            self.assertEqual("Alice 20–3 Bob · Spire", await mge_logs.fetch_duel_title(12))

    async def test_returns_none_when_the_site_fails(self):
        import httpx

        real_client = httpx.AsyncClient
        for response in [httpx.Response(404), httpx.Response(200, text="not json")]:
            with self.subTest(status=response.status_code), \
                    patch.object(mge_logs, "get_settings", return_value=settings()), \
                    patch.object(mge_logs.httpx, "AsyncClient",
                                 lambda **kw: real_client(
                                     transport=httpx.MockTransport(lambda r: response), **kw)):
                self.assertIsNone(await mge_logs.fetch_duel_title(12))


if __name__ == "__main__":
    unittest.main()
