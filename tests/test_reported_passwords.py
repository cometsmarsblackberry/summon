import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.reservation import Reservation, ReservationStatus
from app.routers import internal
from app.routers.reservations import reservation_to_response

NUMBER = 485
START = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)


class ReportedPasswordTests(unittest.IsolatedAsyncioTestCase):
    """Owners and lobby sites change sv_password; the reservation page follows."""

    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        path = Path(self.tempdir.name) / "passwords.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        async with self.sessions() as db:
            db.add(Reservation(
                id=NUMBER, reservation_number=NUMBER, user_id=7,
                location="vultr-fra",
                starts_at=START, ends_at=START + timedelta(hours=4),
                first_map="koth_product_final", current_map="koth_product_final",
                password="Start123", rcon_password="rcon", tv_password="Watch123",
                motd_token="motd", logsecret="log",
                status=ReservationStatus.ACTIVE,
            ))
            await db.commit()

        internal.player_data.clear()
        self.addCleanup(internal.player_data.clear)

        session_patch = patch.object(internal, "async_session_maker", self.sessions)
        session_patch.start()
        self.addCleanup(session_patch.stop)
        key_patch = patch.object(
            internal, "validate_reservation_api_key", AsyncMock(return_value=True)
        )
        key_patch.start()
        self.addCleanup(key_patch.stop)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.tempdir.cleanup()

    async def report(self, **fields):
        body = internal.PlayerUpdateRequest(player_count=1, **fields)
        await internal.update_players(NUMBER, body, x_api_key="key")

    async def passwords(self):
        async with self.sessions() as db:
            reservation = await db.get(Reservation, NUMBER)
            response = reservation_to_response(reservation, include_secrets=True)
        return response.password, response.tv_password

    async def test_a_password_set_on_the_server_replaces_the_shown_one(self):
        await self.report(password="lobby-1334740", tv_password="Watch123")

        self.assertEqual(("lobby-1334740", "Watch123"), await self.passwords())

    async def test_a_new_sourcetv_password_is_shown_too(self):
        await self.report(password="Start123", tv_password="casters")

        self.assertEqual(("Start123", "casters"), await self.passwords())

    async def test_the_longest_password_owners_can_set_is_kept_whole(self):
        password = "p" * 64

        await self.report(password=password)

        self.assertEqual((password, "Watch123"), await self.passwords())

    async def test_empty_and_overlong_values_are_ignored(self):
        await self.report(password="", tv_password="")
        await self.report(password="p" * 65, tv_password="t" * 128)

        self.assertEqual(("Start123", "Watch123"), await self.passwords())

    async def test_older_plugins_leave_the_passwords_alone(self):
        await self.report(map="cp_process_f12")

        self.assertEqual(("Start123", "Watch123"), await self.passwords())

    async def test_a_restarting_server_cannot_restore_the_old_password(self):
        # A restart stores new passwords and waits for the new server. A late
        # report from the old one must not bring its password back.
        async with self.sessions() as db:
            reservation = await db.get(Reservation, NUMBER)
            reservation.password = "Fresh456"
            reservation.tv_password = "Fresh789"
            reservation.status = ReservationStatus.PROVISIONING
            await db.commit()

        await self.report(password="Start123", tv_password="Watch123")

        self.assertEqual(("Fresh456", "Fresh789"), await self.passwords())

    async def test_an_unchanged_password_needs_no_write(self):
        async with self.sessions() as db:
            reservation = await db.get(Reservation, NUMBER)
            self.assertFalse(
                internal._update_persisted_passwords(reservation, "Start123", "Watch123")
            )
            self.assertTrue(
                internal._update_persisted_passwords(reservation, "Start123", "casters")
            )


if __name__ == "__main__":
    unittest.main()
