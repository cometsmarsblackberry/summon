import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.database import Base
from app.models.reservation import Reservation, ReservationStatus
from app.models.upload_link import UploadLink  # noqa: F401 - registers relationship
from app.routers.reservations import (
    CreateReservationRequest,
    UploadSettingsRequest,
    restart_reservation_endpoint,
    update_upload_settings,
)
from app.services.orchestrator import build_reservation_config
from app.services.reservation import create_reservation


class CreateReservationOptionsTests(unittest.IsolatedAsyncioTestCase):
    def test_request_defaults_enable_external_uploads(self):
        request = CreateReservationRequest(location="test", first_map="cp_badlands")

        self.assertIsNone(request.config_file)
        self.assertTrue(request.enable_logs_tf_upload)
        self.assertTrue(request.enable_demos_tf_upload)

    async def test_service_persists_config_and_upload_preferences(self):
        user = SimpleNamespace(id=7, steam_id="76561198000000000", reservation_count=0)
        db = SimpleNamespace(add=Mock(), commit=AsyncMock(), refresh=AsyncMock())

        with (
            patch(
                "app.services.settings.get_reservation_settings",
                new=AsyncMock(return_value={"max_duration_hours": 4}),
            ),
            patch(
                "app.services.reservation.get_next_reservation_number",
                new=AsyncMock(return_value=42),
            ),
        ):
            reservation = await create_reservation(
                user=user,
                location="test",
                duration_hours=4,
                first_map="cp_badlands",
                config_file="rgl_6s_5cp_match_pro",
                enable_logs_tf_upload=False,
                enable_demos_tf_upload=True,
                db=db,
            )

        self.assertEqual("rgl_6s_5cp_match_pro", reservation.config_file)
        self.assertFalse(reservation.enable_logs_tf_upload)
        self.assertTrue(reservation.enable_demos_tf_upload)
        db.add.assert_called_once_with(reservation)
        db.commit.assert_awaited_once()

    def test_agent_config_includes_initial_reservation_options(self):
        now = datetime.now(timezone.utc)
        reservation = SimpleNamespace(
            id=42,
            reservation_number=42,
            location="test",
            password="server-password",
            rcon_password="rcon-password",
            tv_password="tv-password",
            first_map="cp_process_f12",
            config_file="rgl_6s_5cp_match_pro",
            logsecret="log-secret",
            ends_at=now + timedelta(hours=4),
            plugin_api_key="plugin-key",
            enable_direct_connect=False,
            enable_logs_tf_upload=False,
            enable_demos_tf_upload=True,
            motd_token="motd-token",
        )

        config = build_reservation_config(reservation)

        self.assertEqual("rgl_6s_5cp_match_pro", config["config_file"])
        self.assertFalse(config["enable_logs_tf_upload"])
        self.assertTrue(config["enable_demos_tf_upload"])


class ActiveUploadSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_updates_running_agent_and_persists_preferences(self):
        reservation = SimpleNamespace(
            id=9,
            user_id=3,
            status=ReservationStatus.ACTIVE,
            instance_id="cloud-record-id",
            enable_logs_tf_upload=True,
            enable_demos_tf_upload=True,
            enable_mge_logs_upload=True,
        )
        cloud_instance = SimpleNamespace(instance_id="agent-id", current_reservation_id=9)
        result = SimpleNamespace(scalar_one_or_none=lambda: cloud_instance)
        db = SimpleNamespace(execute=AsyncMock(return_value=result), commit=AsyncMock())
        user = SimpleNamespace(id=3, is_admin=False)

        with (
            patch(
                "app.routers.reservations.get_reservation_by_id",
                new=AsyncMock(return_value=reservation),
            ),
            patch(
                "app.routers.internal.send_upload_settings",
                new=AsyncMock(return_value=True),
            ) as send_settings,
        ):
            response = await update_upload_settings(
                reservation_id=9,
                body=UploadSettingsRequest(
                    enable_logs_tf_upload=False,
                    enable_demos_tf_upload=True,
                ),
                user=user,
                db=db,
            )

        # A request without the MGE setting keeps the reservation's current one.
        send_settings.assert_awaited_once_with(
            "agent-id",
            logs_tf=False,
            demos_tf=True,
            mge_logs=True,
        )
        self.assertFalse(reservation.enable_logs_tf_upload)
        self.assertTrue(reservation.enable_demos_tf_upload)
        self.assertFalse(response["enable_logs_tf_upload"])
        db.commit.assert_awaited_once()

    async def test_rejects_changes_when_server_is_not_active(self):
        reservation = SimpleNamespace(
            id=9,
            user_id=3,
            status=ReservationStatus.PROVISIONING,
            instance_id="cloud-record-id",
        )
        user = SimpleNamespace(id=3, is_admin=False)

        with (
            patch(
                "app.routers.reservations.get_reservation_by_id",
                new=AsyncMock(return_value=reservation),
            ),
            patch("app.routers.reservations.t", return_value="Server is not active"),
        ):
            with self.assertRaises(HTTPException) as exc:
                await update_upload_settings(
                    reservation_id=9,
                    body=UploadSettingsRequest(
                        enable_logs_tf_upload=False,
                        enable_demos_tf_upload=False,
                    ),
                    user=user,
                    db=SimpleNamespace(),
                )

        self.assertEqual(400, exc.exception.status_code)


class RestartRotatesMotdLinkTests(unittest.IsolatedAsyncioTestCase):
    def _reservation(self):
        now = datetime.now(timezone.utc)
        return Reservation(
            id=9,
            user_id=3,
            location="test",
            starts_at=now,
            ends_at=now + timedelta(hours=1),
            logsecret="test",
            reservation_number=9,
            status=ReservationStatus.ACTIVE,
            password="old-password",
            rcon_password="old-rcon",
            tv_password="old-tv",
            motd_token="old-motd-token",
            config_file=None,
            enable_logs_tf_upload=True,
            enable_demos_tf_upload=True,
            enable_mge_logs_upload=False,
            empty_since=None,
        )

    async def _restart(self, reservation, accepted):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        db = await self.enterAsyncContext(AsyncSession(engine, expire_on_commit=False))
        db.add(reservation)
        await db.commit()
        user = SimpleNamespace(id=3, is_admin=False)
        with patch("app.routers.reservations.restart_reservation_runtime", return_value=accepted) as restart:
            if accepted:
                await restart_reservation_endpoint(reservation_id=9, user=user, db=db)
            else:
                with self.assertRaises(HTTPException) as exc:
                    await restart_reservation_endpoint(reservation_id=9, user=user, db=db)
                self.assertEqual(503, exc.exception.status_code)
        return restart.await_args.args[2]

    async def test_restart_keeps_the_mge_logs_setting(self):
        config = await self._restart(self._reservation(), accepted=True)
        self.assertFalse(config["enable_mge_logs_upload"])

    async def test_restart_moves_the_motd_page_to_a_new_link(self):
        reservation = self._reservation()

        config = await self._restart(reservation, accepted=True)

        self.assertNotEqual("old-motd-token", reservation.motd_token)
        self.assertEqual(ReservationStatus.PROVISIONING, reservation.status)
        self.assertTrue(config["motd_url"].endswith(f"/motd/{reservation.motd_token}"))
        self.assertEqual(config["password"], reservation.password)
        self.assertNotEqual("old-password", reservation.password)

    async def test_unaccepted_restart_keeps_the_current_link(self):
        reservation = self._reservation()

        await self._restart(reservation, accepted=False)

        self.assertEqual("old-motd-token", reservation.motd_token)
        self.assertEqual("old-password", reservation.password)


if __name__ == "__main__":
    unittest.main()
