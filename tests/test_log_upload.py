"""An ended reservation's cloud server is deleted only after its log upload."""

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.models import (
    CloudInstance, EnabledLocation, EndReason, Provider, Reservation, ReservationStatus,
)
from app.routers import internal
from app.services import log_upload, orchestrator
from app.services.runtime import end_reservation_runtime

NUMBER = 900_001


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class LogUploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        engine = create_async_engine(f"sqlite+aiosqlite:///{Path(directory.name) / 'logs.db'}")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        now = utcnow()
        async with self.sessions() as db:
            db.add(Provider(code="vultr", name="Vultr", billing_model="hourly"))
            db.add(Provider(code="gcore", name="Gcore", billing_model="per_second"))
            for provider in ("vultr", "gcore"):
                db.add(EnabledLocation(code=f"{provider}-x", name="X", provider=provider,
                                       provider_region="1"))
            db.add(Reservation(
                id=1, reservation_number=NUMBER, location="vultr-x", instance_id="vm1",
                starts_at=now - timedelta(hours=1), started_at=now - timedelta(minutes=55),
                ends_at=now, password="pass", rcon_password="rcon", tv_password="tv",
                motd_token="motd", logsecret="log", status=ReservationStatus.ACTIVE,
            ))
            await db.commit()
            db.add(CloudInstance(
                id="vm1", instance_id="agent1", auth_token="secret", location="vultr-x",
                provider_code="vultr", provider_region="1", status="active",
                current_reservation_id=1, is_available=False,
                # 20 seconds of this billing hour are left.
                created_at=now - timedelta(hours=1) + timedelta(seconds=20),
                billing_hour_ends_at=now,
            ))
            await db.commit()

        self.client = SimpleNamespace(destroy_instance=AsyncMock())
        self.agent = SimpleNamespace(send_json=AsyncMock())
        for patcher in (
            patch.object(database, "async_session_maker", self.sessions),
            patch.object(orchestrator, "get_cloud_client", return_value=self.client),
            patch.dict(internal.connected_agents, {"agent1": self.agent}, clear=True),
            patch.object(log_upload, "is_configured", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addAsyncCleanup(log_upload.cancel_all)

    async def use_per_second_server(self):
        async with self.sessions() as db:
            (await db.get(Reservation, 1)).location = "gcore-x"
            vm = await db.get(CloudInstance, "vm1")
            vm.location, vm.provider_code = "gcore-x", "gcore"
            await db.commit()

    async def end(self, *, commit=True, **kwargs):
        """End the reservation the way its callers do; some commit only later."""
        async with self.sessions() as db:
            reservation = await db.get(Reservation, 1)
            reservation.status = ReservationStatus.ENDED
            reservation.end_reason = EndReason.EXPIRED
            if commit:
                await db.commit()
            return await end_reservation_runtime(reservation, db, **kwargs)

    async def report(self, **data):
        await internal.handle_agent_message("agent1", {
            "type": "reservation.ended", "reservation_number": NUMBER, **data,
        })

    async def finish(self):
        await asyncio.wait_for(asyncio.gather(*log_upload._deletions.values()), 5)

    async def test_expired_server_is_deleted_after_the_report(self):
        self.assertTrue(await self.end(at_expiry=True))
        message = self.agent.send_json.await_args.args[0]
        self.assertEqual("reservation.end", message["type"])
        self.assertEqual(NUMBER, message["reservation_number"])
        # The billing hour ends in 20 seconds, less the margin.
        self.assertIn(message["delete_in_seconds"], (13, 14, 15))

        # The cleanup loop would otherwise delete it now.
        self.assertEqual(0, await orchestrator.cleanup_expired_instances())
        self.client.destroy_instance.assert_not_awaited()

        await self.report()
        await self.finish()
        self.client.destroy_instance.assert_awaited_once_with("vm1", region="1")
        async with self.sessions() as db:
            self.assertIsNone(await db.get(CloudInstance, "vm1"))
            reservation = await db.get(Reservation, 1)
            self.assertEqual(ReservationStatus.ENDED, reservation.status)
            self.assertEqual(EndReason.EXPIRED, reservation.end_reason)

    async def test_per_second_server_gets_the_full_time_whenever_it_ends(self):
        await self.use_per_second_server()
        self.assertTrue(await self.end(commit=False))
        self.assertEqual(60, self.agent.send_json.await_args.args[0]["delete_in_seconds"])
        self.client.destroy_instance.assert_not_awaited()
        # A failed upload must not keep the server either.
        with self.assertLogs(log_upload.logger, "WARNING") as logs:
            await self.report(error="upload to S3: timeout")
        self.assertIn("upload to S3: timeout", logs.output[0])
        await self.finish()
        self.client.destroy_instance.assert_awaited_once()
        async with self.sessions() as db:
            self.assertEqual(EndReason.EXPIRED, (await db.get(Reservation, 1)).end_reason)

    async def test_silent_agent_only_delays_the_deletion(self):
        with patch.object(log_upload, "seconds_to_upload", return_value=0.05):
            await self.end(at_expiry=True)
        await self.report(reservation_number=NUMBER + 1)
        await self.report(reservation_number=[NUMBER])
        self.assertTrue(log_upload.is_waiting("vm1"))
        with self.assertLogs(log_upload.logger, "WARNING"):
            await self.finish()
        self.client.destroy_instance.assert_awaited_once()

    async def test_deleted_at_once_when_no_logs_can_come(self):
        internal.connected_agents.clear()
        self.assertTrue(await self.end(at_expiry=True))
        self.client.destroy_instance.assert_awaited_once()
        self.assertFalse(log_upload.is_waiting("vm1"))

    async def test_deleted_at_once_without_log_storage(self):
        log_upload.is_configured.return_value = False
        self.assertTrue(await self.end(at_expiry=True))
        self.agent.send_json.assert_awaited_once()
        self.client.destroy_instance.assert_awaited_once()

    async def test_restart_during_the_wait_leaves_the_server_to_the_cleanup(self):
        await self.use_per_second_server()
        async with self.sessions() as db:
            (await db.get(CloudInstance, "vm1")).billing_hour_ends_at = utcnow() + timedelta(hours=1)
            await db.commit()
        await self.end()
        await log_upload.cancel_all()
        self.client.destroy_instance.assert_not_awaited()
        self.assertEqual(1, await orchestrator.cleanup_expired_instances())
        self.client.destroy_instance.assert_awaited_once()

    async def test_server_with_time_left_joins_the_warm_pool(self):
        async with self.sessions() as db:
            (await db.get(CloudInstance, "vm1")).created_at = utcnow() - timedelta(minutes=30)
            await db.commit()
        self.assertTrue(await self.end())
        self.assertNotIn("delete_in_seconds", self.agent.send_json.await_args_list[0].args[0])
        async with self.sessions() as db:
            self.assertTrue((await db.get(CloudInstance, "vm1")).is_available)
        self.client.destroy_instance.assert_not_awaited()

    def test_time_limit_never_reaches_the_next_billed_hour(self):
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        for created, hourly, expected in (
            (datetime(2026, 1, 1, 8, 0, 17), True, 12),
            (datetime(2026, 1, 1, 8, 30, 0), True, 60),
            (datetime(2026, 1, 1, 8, 0, 2), True, 0),
            (datetime(2026, 1, 1, 8, 0, 2), False, 60),
        ):
            with self.subTest(created=created, hourly=hourly):
                self.assertEqual(expected, log_upload.seconds_to_upload(
                    SimpleNamespace(created_at=created), now, hourly=hourly))


if __name__ == "__main__":
    unittest.main()
