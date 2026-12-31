import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.database import Base, _create_and_migrate, get_db
from app.models.mvm_mission import MvMMissionRevision
from app.models.reservation import Reservation, ReservationStatus, RuntimeKind
from app.models.user import User
from app.routers import auth, internal, reservations
from app.services import mvm_missions
from app.services.mvm_popfile import MAX_LIBRARIES, MAX_UPLOAD_BYTES
from tests.test_mvm_popfile import MINIMAL_DECOY_POP


class MvMMissionAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="summon-mvm-api-"))
        self.db_path = self.tmpdir / "test.db"
        self.missions_dir = self.tmpdir / "mvm_missions"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.db_path}")
        self.session_maker = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        # Seed owner, other user, and active MvM cloud reservation
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        async with self.session_maker() as db:
            owner = User(steam_id="76561198000000001", display_name="Owner", is_admin=False)
            other = User(steam_id="76561198000000002", display_name="Other", is_admin=False)
            db.add_all([owner, other])
            await db.flush()
            res = Reservation(
                reservation_number=77,
                user_id=owner.id,
                location="hel",
                starts_at=now,
                ends_at=now + timedelta(hours=2),
                password="pw",
                rcon_password="rcon",
                tv_password="tv",
                first_map="mvm_decoy",
                current_map="mvm_decoy",
                motd_token="motd-77",
                logsecret="log-77",
                plugin_api_key="res-key-77",
                status=ReservationStatus.ACTIVE,
                runtime_kind=RuntimeKind.CLOUD,
            )
            db.add(res)
            await db.commit()
            self.owner_id = owner.id
            self.other_id = other.id
            self.res_id = res.id
            self.owner = owner
            self.other = other

        self.current_user = self.owner
        self.app = FastAPI()
        self.app.include_router(reservations.router)
        self.app.include_router(internal.router)

        async def override_db():
            async with self.session_maker() as s:
                yield s

        async def override_user():
            return self.current_user

        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[auth.require_user] = override_user

        settings = get_settings()
        self.patches = [
            patch.object(settings, "mvm_missions_dir", str(self.missions_dir)),
            patch.object(settings, "internal_api_key", "global-legacy-secret"),
            patch.object(settings, "allow_legacy_internal_api_key", True),
            patch.object(internal, "async_session_maker", self.session_maker),
            patch.object(reservations, "rcon_reservation_runtime", AsyncMock(return_value=True)),
        ]
        for p in self.patches:
            p.start()

        self.client = TestClient(self.app)
        self.path = f"/api/reservations/{self.res_id}/mvm-mission"
        mvm_missions.clear_mission_state(77)

    async def asyncTearDown(self):
        self.client.close()
        mvm_missions.clear_mission_state(77)
        for p in reversed(self.patches):
            p.stop()
        await self.engine.dispose()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _csrf_headers(self):
        return {"X-Requested-With": "Summon", "Sec-Fetch-Site": "same-origin"}

    def _upload(self, raw=MINIMAL_DECOY_POP.encode(), name="sample.pop"):
        return self.client.post(
            self.path + "/upload", headers=self._csrf_headers(),
            files={"file": (name, raw, "text/plain")},
        )

    def _remove(self, revision, headers=None):
        return self.client.delete(
            f"{self.path}/{revision}", headers=headers or self._csrf_headers()
        )

    def _revisions(self):
        return [rev["revision_id"] for rev in self.client.get(self.path).json()["revisions"]]

    def _stored(self):
        folder = self.missions_dir / str(self.res_id)
        return {path.stem for path in folder.iterdir()} if folder.exists() else set()

    def _action(self, action, revision=None):
        return self.client.post(
            self.path + "/" + action, headers=self._csrf_headers(),
            json={"revision_id": revision} if revision else None,
        )

    def _heartbeat(self, status, seq, revision=None, error=None):
        fields = {
            "map": "mvm_decoy", "player_count": 1, "mvm_mode": True,
            "mvm_custom_status": status, "mvm_ack_seq": seq,
            "mvm_popfile": f"mvm_decoy_summon_{revision}" if revision else "mvm_decoy",
            "mvm_wave": 1, "mvm_max_waves": 1 if revision else 8,
        }
        if revision:
            fields["mvm_custom_revision"] = revision
        if error:
            fields["mvm_custom_error"] = error
        response = self.client.post(
            "/internal/reservations/77/players", headers={"X-API-Key": "res-key-77"},
            json=fields,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["mvm_mission"]

    async def test_revision_warnings_survive_refresh_and_require_confirmation(self):
        raw = MINIMAL_DECOY_POP.replace("Class Scout", "Class Scout CustomKey custom_value")
        upload = self._upload(raw.encode()).json()
        revision = upload["revision"]
        self.assertTrue(revision["requires_confirmation"])
        self.assertEqual(upload["warnings"], revision["warnings"])
        warning, = upload["warnings"]
        self.assertEqual(warning["code"], "unknown_key")
        self.assertEqual(warning["wave"], 1)
        self.assertTrue(warning["requires_confirmation"])
        rev_id = revision["revision_id"]
        stored = mvm_missions.read_revision_bytes(self.res_id, rev_id)
        self.assertNotIn(b"CustomKey", stored)
        mvm_missions.clear_mission_state(77)
        self.assertEqual(self.client.get(self.path).json()["revisions"][0], revision)
        for action in ("load", "replace"):
            self.assertEqual(self._action(action, rev_id).status_code, 409)
        self.assertIsNone(mvm_missions.get_mission_state(77))
        accepted = self.client.post(
            self.path + "/load", headers=self._csrf_headers(),
            json={"revision_id": rev_id, "accept_compatibility_fixes": True},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)

    async def test_upload_with_companion_stores_one_self_contained_revision(self):
        mission = b"""#base robots.pop
        WaveSchedule { Wave {
            WaveSpawn { Where spawnbot TotalCount 1 TFBot { Template Runner } }
        } }"""
        library = b"WaveSchedule { Templates { Runner { Class Scout ClassIcon custom_runner } } }"

        def upload(name, contents):
            return self.client.post(
                self.path + "/upload", headers=self._csrf_headers(),
                files={"file": ("mission.pop", mission), "templates": (name, contents)},
            )

        missing = upload("other.pop", library)
        self.assertEqual(missing.status_code, 422)
        self.assertEqual(missing.json()["missing_templates"], ["robots.pop"])
        self.assertEqual(upload("robots.pop", library.ljust(MAX_UPLOAD_BYTES)).status_code, 413)
        self.assertEqual(upload("robots.pop", b"#include other.pop\n" + library).status_code, 422)
        too_many = [("file", ("mission.pop", mission))] + [
            ("templates", (f"robots{i}.pop", library)) for i in range(MAX_LIBRARIES + 1)
        ]
        for field in ("file", "other", None):
            duplicate = self.client.post(
                self.path + "/upload", headers=self._csrf_headers(),
                files=too_many if field is None else [
                    ("file", ("mission.pop", mission)), (field, ("robots.pop", library)),
                ],
            )
            self.assertEqual(duplicate.status_code, 400)
        self.assertFalse(self.missions_dir.exists())
        response = upload("Robots.pop", library)
        self.assertEqual(response.status_code, 200, response.text)
        revision = response.json()["revision"]
        self.assertFalse(revision["requires_confirmation"])
        self.assertEqual({w["code"] for w in revision["warnings"]}, {"templates_imported", "class_icon_fallback"})
        stored = mvm_missions.read_revision_bytes(self.res_id, revision["revision_id"])
        self.assertNotIn(b"#base", stored)
        self.assertNotIn(b"custom_runner", stored)
        self.assertIn(b'Class "Scout"', stored)
        self.assertEqual(self._action("load", revision["revision_id"]).status_code, 200)

    async def test_upload_with_several_companions(self):
        mission = b"""#base robots.pop
        #base giants.pop
        WaveSchedule { Wave {
            WaveSpawn { Where spawnbot TotalCount 1 TFBot { Template Runner } }
            WaveSpawn { Where spawnbot TotalCount 1 TFBot { Template Giant } }
        } }"""
        library = b"WaveSchedule { Templates { %s { Class %s } } }"
        response = self.client.post(
            self.path + "/upload", headers=self._csrf_headers(),
            files=[
                ("file", ("mission.pop", mission)),
                ("templates", ("robots.pop", library % (b"Runner", b"Scout"))),
                ("templates", ("giants.pop", library % (b"Giant", b"Heavy"))),
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        revision = response.json()["revision"]
        self.assertFalse(revision["requires_confirmation"])
        stored = mvm_missions.read_revision_bytes(self.res_id, revision["revision_id"])
        self.assertIn(b'Class "Scout"', stored)
        self.assertIn(b'Class "Heavy"', stored)

    async def test_informational_warning_and_rejected_upload(self):
        raw = MINIMAL_DECOY_POP.replace('"fire rate bonus"', '"made up attribute"')
        invalid = self._upload(raw.replace("TotalCount 8", "TotalCount nan").encode())
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["errors"][0]["code"], "non_finite_number")
        self.assertEqual(invalid.json()["missing_templates"], [])
        self.assertEqual(invalid.json()["warnings"][0]["code"], "unknown_attribute")
        self.assertEqual(self.client.get(self.path).json()["revisions"], [])
        revision = self._upload(raw.encode()).json()["revision"]
        self.assertFalse(revision["requires_confirmation"])
        self.assertEqual(self._action("replace", revision["revision_id"]).status_code, 200)

    async def test_upgrade_allows_existing_revisions_without_warnings(self):
        revision = self._upload().json()["revision"]
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("ALTER TABLE mvm_mission_revisions DROP COLUMN warnings")
            await _create_and_migrate(conn)
        saved = self.client.get(self.path).json()["revisions"][0]
        self.assertEqual(saved["warnings"], [])
        self.assertFalse(saved["requires_confirmation"])
        self.assertEqual(self._action("load", revision["revision_id"]).status_code, 200)

    async def test_quarantine_survives_delayed_confirmation_and_restart(self):
        rev = self._upload().json()["revision"]["revision_id"]
        seq = self._action("load", rev).json()["seq"]
        self._heartbeat("active", seq, rev)
        restore = self._heartbeat("quarantined", seq, rev, "Exceeded live tank limit.")
        self.assertEqual(restore["action"], "restore")
        self.assertEqual(self._heartbeat("active", seq, rev), restore)
        self.assertIsNone(self._heartbeat("stock", restore["seq"]))
        for restart in (False, True):
            if restart:
                mvm_missions.clear_mission_state(77)
            self.assertIsNone(self._heartbeat("active", seq, rev))
            state = self.client.get(self.path).json()
            self.assertEqual(state["live"]["status"], "stock")
            self.assertIsNone(state["live"]["error"])
            self.assertIsNone(state["live"]["custom_revision"])
            self.assertEqual(state["revisions"][0]["status"], "quarantined")
            self.assertIn("tank", state["revisions"][0]["failure_reason"])
            self.assertEqual(self._action("replace", rev).status_code, 409)

    async def test_commands_survive_web_restarts_before_and_after_a_heartbeat(self):
        rev = self._upload().json()["revision"]["revision_id"]
        self._heartbeat("stock", 7)
        mvm_missions.clear_mission_state(77)
        load_seq = self._action("load", rev).json()["seq"]
        self.assertGreater(load_seq, 7)
        self.assertEqual(self._heartbeat("stock", 7)["seq"], load_seq)
        self._heartbeat("active", load_seq, rev)
        self._heartbeat("selected", load_seq, rev)
        self.assertEqual(self.client.get(self.path).json()["live"]["status"], "active")

        mvm_missions.clear_mission_state(77)
        restore_seq = self._action("restore").json()["seq"]
        self.assertGreater(restore_seq, load_seq)
        directive = self._heartbeat("active", load_seq, rev)
        self.assertEqual((directive["action"], directive["seq"]), ("restore", restore_seq))
        self.assertIsNone(self._heartbeat("stock", restore_seq))

        mvm_missions.clear_mission_state(77)
        self._heartbeat("stock", restore_seq)
        replace_seq = self._action("replace", rev).json()["seq"]
        self.assertGreater(replace_seq, restore_seq)
        self.assertEqual(self._heartbeat("stock", restore_seq)["seq"], replace_seq)
        self._heartbeat("active", replace_seq, rev)
        self.assertEqual(self.client.get(self.path).json()["revisions"][0]["status"], "applied")

    async def test_upgrade_preserves_running_reservations_and_commands_in_flight(self):
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("ALTER TABLE reservations DROP COLUMN mvm_mission_seq")
            await _create_and_migrate(conn)
        rev = self._upload().json()["revision"]["revision_id"]
        seq = self._action("load", rev).json()["seq"]
        self.assertEqual(seq, 1)
        mvm_missions.clear_mission_state(77)
        self._heartbeat("stock", 0)
        self.assertEqual(self.client.get(self.path).json()["revisions"][0]["status"], "selected")
        self._heartbeat("active", seq, rev)
        self.assertEqual(self.client.get(self.path).json()["revisions"][0]["status"], "applied")
        mvm_missions.clear_mission_state(77)
        self.assertGreater(self._action("restore").json()["seq"], seq)

    async def test_in_game_stock_switch_clears_the_selected_revision(self):
        rev = self._upload().json()["revision"]["revision_id"]
        seq = self._action("load", rev).json()["seq"]
        self._heartbeat("active", seq, rev)
        self.assertIsNone(self._heartbeat("stock", seq))
        self.assertIsNone(self._heartbeat("active", seq, rev))
        result = self.client.get(self.path).json()
        self.assertEqual(result["live"]["status"], "stock")
        self.assertIsNone(result["live"]["custom_revision"])
        self.assertIsNone(result["live"]["desired_revision"])
        self.assertEqual(result["revisions"][0]["status"], "restored")
        fetch = self.client.get(
            f"/internal/reservations/77/mvm-mission/{rev}", headers={"X-API-Key": "res-key-77"}
        )
        self.assertEqual(fetch.status_code, 404)
        mvm_missions.clear_mission_state(77)
        self.assertIsNone(self._heartbeat("active", seq, rev))
        after_restart = self.client.get(self.path).json()
        self.assertEqual(after_restart["live"]["status"], "stock")
        self.assertIsNone(after_restart["live"]["custom_revision"])

    async def test_rejects_oversized_and_unauthorized_bodies_before_multipart_parsing(self):
        with patch("starlette.formparsers.MultiPartParser.parse", new_callable=AsyncMock) as parse:
            no_csrf = self.client.post(self.path + "/upload", files={"file": ("sample.pop", b"")})
            self.assertEqual(no_csrf.status_code, 403)
            self.current_user = self.other
            self.assertEqual(self._upload().status_code, 404)
            self.current_user = self.owner
            self.assertEqual(self._upload(b"x" * (MAX_UPLOAD_BYTES * 2)).status_code, 413)

            async def chunks():
                yield b"x" * MAX_UPLOAD_BYTES
                yield b"x" * 16385
                self.fail("Oversize stream was not stopped")

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url="http://testserver"
            ) as client:
                for extra in ({}, {"Content-Length": "1"}):
                    response = await client.post(
                        self.path + "/upload", content=chunks(),
                        headers={**self._csrf_headers(), "Content-Type": "multipart/form-data; boundary=a", **extra},
                    )
                    self.assertEqual(response.status_code, 413)
            parse.assert_not_called()
        multiple = self.client.post(
            self.path + "/upload", headers=self._csrf_headers(),
            files=[("file", ("one.pop", b"")), ("file", ("two.pop", b""))],
        )
        self.assertEqual(multiple.status_code, 400)
        self.assertFalse(self.missions_dir.exists())

    async def test_upload_file_size_and_mission_quota(self):
        self.assertEqual(self._upload(b"invalid").status_code, 422)
        exact = MINIMAL_DECOY_POP.encode().ljust(MAX_UPLOAD_BYTES, b" ")
        self.assertEqual(self._upload(exact + b" ").status_code, 413)
        self.assertEqual(self._upload(exact).status_code, 200)
        limit = mvm_missions.MAX_MISSIONS_PER_RESERVATION
        for i in range(limit - 2):
            self.assertEqual(self._upload(name=f"mission {i}.pop").status_code, 200)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://testserver"
        ) as client:
            responses = await asyncio.gather(*(
                client.post(
                    self.path + "/upload", headers=self._csrf_headers(),
                    files={"file": (f"{i}.pop", MINIMAL_DECOY_POP.encode())},
                )
                for i in range(2)
            ))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 429])
        mvm_missions.clear_mission_state(77)
        self.assertEqual(self._upload(name="one more.pop").status_code, 429)
        self.assertEqual(len(self._stored()), limit)
        async with self.session_maker() as db:
            revisions = (await db.scalars(select(MvMMissionRevision))).all()
            self.assertEqual({rev.revision_id for rev in revisions}, self._stored())

        # A full list still takes a new version of a mission, and removing one
        # makes room for another.
        updated = self._upload(name="Mission 0.pop").json()["revision"]["revision_id"]
        self.assertEqual(len(self._stored()), limit)
        self.assertEqual(self._upload(name="one more.pop").status_code, 429)
        self.assertEqual(self._remove(updated).status_code, 200)
        self.assertEqual(self._upload(name="one more.pop").status_code, 200)

    async def test_uploads_for_other_maps_wait_for_that_map(self):
        with patch.object(mvm_missions, "ACTION_COOLDOWN_SECONDS", 0.0):
            here = self._upload(name="anything.pop").json()["revision"]
            self.assertEqual(here["map_name"], "mvm_decoy")
            # Only Decoy has this spawn, so Coal Town's check has to change it.
            raw = MINIMAL_DECOY_POP.replace("Where spawnbot", "Where spawnbot_left").encode()
            self.assertEqual(self._upload(raw, "mvm_decoy_spawn.pop").json()["warnings"], [])
            changed, = self._upload(raw, "mvm_coaltown_spawn.pop").json()["warnings"]
            self.assertEqual(changed["code"], "invalid_spawn")
            later = self._upload(name="MVM_Coaltown_later.pop").json()["revision"]
            self.assertEqual(later["map_name"], "mvm_coaltown")
            self.assertEqual(self._action("load", later["revision_id"]).status_code, 409)
            unsupported = self._upload(name="mvm_isolation_rc3.pop").json()["revision"]
            self.assertEqual(unsupported["map_name"], "mvm_decoy")

            self.client.post(
                "/internal/reservations/77/players", headers={"X-API-Key": "res-key-77"},
                json={"map": "mvm_coaltown", "player_count": 1, "mvm_mode": True,
                      "mvm_popfile": "mvm_coaltown", "mvm_custom_status": "stock", "mvm_ack_seq": 0},
            )
            self.assertEqual(self._action("load", later["revision_id"]).status_code, 200)
            self.assertEqual(self._action("load", here["revision_id"]).status_code, 409)

            # Missions can be prepared from a map without custom missions too.
            mvm_missions.get_mission_state(77).reported_map = "mvm_isolation_rc3"
            self.assertEqual(self._upload(name="anything.pop").status_code, 400)
            self.assertEqual(self._upload(name="mvm_decoy_ahead.pop").status_code, 200)

    async def test_uploading_a_name_again_replaces_the_mission(self):
        first = self._upload(name="a.pop").json()["revision"]["revision_id"]
        other = self._upload(name="b.pop").json()["revision"]["revision_id"]
        other_map = self._upload(name="mvm_coaltown_a.pop").json()["revision"]["revision_id"]
        second = self._upload(name="A.pop").json()["revision"]["revision_id"]
        self.assertEqual(self._revisions(), [second, other_map, other])
        self.assertEqual(self._stored(), {second, other_map, other})
        self.assertEqual(self._action("load", first).status_code, 404)

        # The version being played stays until the server is done with it.
        seq = self._action("load", second).json()["seq"]
        third = self._upload(name="a.pop").json()["revision"]["revision_id"]
        self.assertEqual(self._revisions(), [third, second, other_map, other])
        self._heartbeat("active", seq, second)
        fourth = self._upload(name="a.pop").json()["revision"]["revision_id"]
        self.assertEqual(self._revisions(), [fourth, second, other_map, other])
        mvm_missions.clear_mission_state(77)
        self.assertEqual(self._revisions(), [fourth, second, other_map, other])
        self._heartbeat("stock", seq)
        self.assertEqual(self._revisions(), [fourth, other_map, other])
        self._upload(name="b.pop")
        self.assertNotIn(second, self._stored())

    async def test_server_is_told_the_mission_name(self):
        rev = self._upload(name="mvm_decoy_Foo Bar.pop").json()["revision"]["revision_id"]
        self._action("load", rev)
        self.assertEqual(self._heartbeat("stock", 0)["name"], "Foo Bar")
        for label, name in (
            ("MVM_Decoy_foo.POP", "foo"), ("foo.pop", "foo"), ("mvm_decoy.pop", "mvm_decoy"),
            ("mvm_decoy_.pop", "mvm_decoy_"), ("mvm_decoy2_foo.pop", "mvm_decoy2_foo"),
            ("ミッション.pop", "ミッション"), ("pop", "pop"),
        ):
            self.assertEqual(mvm_missions.mission_name(label, "mvm_decoy"), name)

    async def test_failed_load_keeps_track_of_the_mission_still_playing(self):
        playing = self._upload(name="playing.pop").json()["revision"]["revision_id"]
        other = self._upload(name="other.pop").json()["revision"]["revision_id"]

        def status(revision):
            revisions = self.client.get(self.path).json()["revisions"]
            return next(rev["status"] for rev in revisions if rev["revision_id"] == revision)

        def fail():
            seq = self._action("load", other).json()["seq"]
            # The error belongs to the mission that was asked for. The other plays on.
            self.assertIsNone(self._heartbeat("failed", seq, error="A wave is running."))
            live = self.client.get(self.path).json()["live"]
            self.assertEqual((live["status"], live["desired_revision"]), ("failed", other))
            return seq

        with patch.object(mvm_missions, "ACTION_COOLDOWN_SECONDS", 0.0):
            # Nobody was on the server yet, so the mission starts after the failed load.
            self._heartbeat("selected", self._action("load", playing).json()["seq"], playing)
            seq = fail()
            for _ in range(2):
                self.assertIsNone(self._heartbeat("active", seq, playing))
                live = self.client.get(self.path).json()["live"]
                self.assertEqual((live["status"], live["custom_revision"]), ("active", playing))
                self.assertEqual(status(playing), "applied")

            seq = fail()
            restore = self._heartbeat("quarantined", seq, playing, "Server entity limit exceeded.")
        self.assertEqual(restore["action"], "restore")
        self.assertEqual(status(playing), "quarantined")
        self.assertNotEqual(status(other), "quarantined")

    async def test_different_names_stay_different_missions(self):
        for name in ("ミッション一.pop", "ミッション二.pop", "a!.pop", "a?.pop"):
            self.assertEqual(self._upload(name=name).json()["revision"]["display_label"], name)
        self.assertEqual(len(self._revisions()), 4)

    async def test_remove_mission(self):
        playing = self._upload(name="playing.pop").json()["revision"]["revision_id"]
        failing = self._upload(name="failing.pop").json()["revision"]["revision_id"]
        self.assertEqual(self._remove(playing, headers={"X-Requested-With": "x"}).status_code, 403)
        self.current_user = self.other
        self.assertEqual(self._remove(playing).status_code, 404)
        self.current_user = self.owner
        self.assertEqual(self._remove("0" * 16).status_code, 404)

        with patch.object(mvm_missions, "ACTION_COOLDOWN_SECONDS", 0.0):
            seq = self._action("load", playing).json()["seq"]
            self.assertEqual(self._remove(playing).status_code, 409)
            self._heartbeat("active", seq, playing)
            self.assertEqual(self._remove(playing).status_code, 409)

            # A mission that failed to load can go, the one still running cannot.
            seq = self._action("load", failing).json()["seq"]
            self.assertEqual(self._remove(failing).status_code, 409)
            self.client.post(
                "/internal/reservations/77/players", headers={"X-API-Key": "res-key-77"},
                json={"map": "mvm_decoy", "player_count": 1, "mvm_mode": True,
                      "mvm_popfile": f"mvm_decoy_summon_{playing}", "mvm_custom_status": "failed",
                      "mvm_custom_revision": failing, "mvm_custom_error": "A wave is running.",
                      "mvm_ack_seq": seq},
            )
            self.assertEqual(self._remove(playing).status_code, 409)
            self.assertEqual(self._remove(failing).status_code, 200)

            # A replaced version must not come back once the new one is removed.
            newer = self._upload(name="playing.pop").json()["revision"]["revision_id"]
            seq = self._action("restore").json()["seq"]
            self._heartbeat("stock", seq)
            self.assertEqual(self._revisions(), [newer])
            self.assertEqual(self._remove(newer).status_code, 200)
        self.assertEqual(self._revisions(), [])
        self.assertEqual(self._stored(), set())

    async def test_full_upload_load_fetch_confirm_quarantine_cleanup_flow(self):
        # 1. CSRF rejected without header
        r = self.client.post(
            f"/api/reservations/{self.res_id}/mvm-mission/upload",
            files={"file": ("../../evil.pop", MINIMAL_DECOY_POP.encode("utf-8"), "text/plain")},
        )
        self.assertEqual(r.status_code, 403)

        # 2. Non-owner gets 404
        self.current_user = self.other
        r = self.client.get(f"/api/reservations/{self.res_id}/mvm-mission")
        self.assertEqual(r.status_code, 404)
        self.current_user = self.owner

        # 3. Oversized upload -> 413
        r = self.client.post(
            f"/api/reservations/{self.res_id}/mvm-mission/upload",
            headers=self._csrf_headers(),
            files={"file": ("big.pop", b"a" * (MAX_UPLOAD_BYTES + 1), "text/plain")},
        )
        self.assertEqual(r.status_code, 413)

        # 4. Invalid popfile -> 422 with line-specific error
        bad = MINIMAL_DECOY_POP.replace("StartingCurrency 1234", "StartingCurrency NaN")
        r = self.client.post(
            f"/api/reservations/{self.res_id}/mvm-mission/upload",
            headers=self._csrf_headers(),
            files={"file": ("bad.pop", bad.encode("utf-8"), "text/plain")},
        )
        self.assertEqual(r.status_code, 422)
        errs = r.json()["errors"]
        self.assertEqual(errs[0]["line"], 6)
        self.assertEqual(errs[0]["code"], "non_finite_number")

        # 5. Valid upload stores canonical bytes privately under opaque revision ID
        r = self.client.post(
            f"/api/reservations/{self.res_id}/mvm-mission/upload",
            headers=self._csrf_headers(),
            files={"file": ("../../my mission!.pop", MINIMAL_DECOY_POP.encode("utf-8"), "text/plain")},
        )
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        rev_id = data["revision"]["revision_id"]
        self.assertRegex(rev_id, r"^[0-9a-f]{16}$")
        self.assertNotIn("..", data["revision"]["display_label"])
        stored_path = self.missions_dir / str(self.res_id) / f"{rev_id}.pop"
        self.assertTrue(stored_path.is_file())

        # 6. Load mission -> selected, cooldown enforced on immediate retry
        r = self.client.post(
            f"/api/reservations/{self.res_id}/mvm-mission/load",
            headers=self._csrf_headers(),
            json={"revision_id": rev_id},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "selected")

        r_cd = self.client.post(
            f"/api/reservations/{self.res_id}/mvm-mission/load",
            headers=self._csrf_headers(),
            json={"revision_id": rev_id},
        )
        self.assertEqual(r_cd.status_code, 429)

        # 7. Internal fetch strictly rejects legacy global key
        r_legacy = self.client.get(
            f"/internal/reservations/77/mvm-mission/{rev_id}",
            headers={"X-API-Key": "global-legacy-secret"},
        )
        self.assertEqual(r_legacy.status_code, 403)

        # 8. Internal fetch succeeds with reservation's own key & returns SHA-256
        r_fetch = self.client.get(
            f"/internal/reservations/77/mvm-mission/{rev_id}",
            headers={"X-API-Key": "res-key-77"},
        )
        self.assertEqual(r_fetch.status_code, 200)
        self.assertEqual(r_fetch.headers["x-summon-mission-sha256"], data["revision"]["sha256"])
        self.assertEqual(r_fetch.headers["x-summon-mission-size"], str(data["revision"]["size_bytes"]))

        # 9. Plugin heartbeat confirms active load
        r_hb = self.client.post(
            "/internal/reservations/77/players",
            headers={"X-API-Key": "res-key-77"},
            json={
                "player_count": 1,
                "map": "mvm_decoy",
                "mvm_mode": True,
                "mvm_popfile": f"mvm_decoy_summon_{rev_id}",
                "mvm_wave": 1,
                "mvm_max_waves": 1,
                "mvm_between_waves": True,
                "mvm_custom_revision": rev_id,
                "mvm_custom_status": "active",
                "mvm_ack_seq": 1,
            },
        )
        self.assertEqual(r_hb.status_code, 200)
        async with self.session_maker() as db:
            row = (await db.execute(
                select(MvMMissionRevision).where(MvMMissionRevision.revision_id == rev_id)
            )).scalar_one()
            self.assertEqual(row.status, "applied")

        # 10. Plugin reports quarantine -> backend marks quarantined and emits restore
        r_q = self.client.post(
            "/internal/reservations/77/players",
            headers={"X-API-Key": "res-key-77"},
            json={
                "player_count": 1,
                "map": "mvm_decoy",
                "mvm_mode": True,
                "mvm_popfile": "mvm_decoy",
                "mvm_wave": 1,
                "mvm_max_waves": 8,
                "mvm_between_waves": True,
                "mvm_custom_revision": rev_id,
                "mvm_custom_status": "quarantined",
                "mvm_custom_error": "Exceeded live tank limit (4).",
                "mvm_ack_seq": 1,
            },
        )
        self.assertEqual(r_q.status_code, 200)
        self.assertEqual(r_q.json()["mvm_mission"]["action"], "restore")
        async with self.session_maker() as db:
            row = (await db.execute(
                select(MvMMissionRevision).where(MvMMissionRevision.revision_id == rev_id)
            )).scalar_one()
            self.assertEqual(row.status, "quarantined")
            self.assertIn("tank", row.failure_reason.lower())

        # 11. Fetch of quarantined revision is blocked
        r_fetch_q = self.client.get(
            f"/internal/reservations/77/mvm-mission/{rev_id}",
            headers={"X-API-Key": "res-key-77"},
        )
        self.assertEqual(r_fetch_q.status_code, 404)

        # 12. Reservation cleanup deletes private files
        mvm_missions.cleanup_reservation_mvm_missions(self.res_id, 77)
        self.assertFalse(stored_path.exists())


if __name__ == "__main__":
    unittest.main()
