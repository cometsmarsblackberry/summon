"""Initial agent deadlines on fresh cloud VMs."""

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import WebSocketDisconnect
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.models import (
    CloudInstance, EnabledLocation, EndReason, Provider, Reservation,
    ReservationStatus, RuntimeKind,
)
from app.routers import internal
from app.services import booking
from app.services import orchestrator
from app.services.cloud_provider import CloudInstanceData, CloudProviderError

TEST_LOCATION = "test-location"
TEST_REGION = "test-region"


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class CloudAgentTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.url = f"sqlite+aiosqlite:///{Path(directory.name) / 'timeout.db'}"
        self.engine = create_async_engine(self.url)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        now = utcnow()
        async with self.sessions() as db:
            db.add(Provider(code="vultr", name="Vultr"))
            db.add(EnabledLocation(code=TEST_LOCATION, name="Test City",
                                   provider="vultr", provider_region=TEST_REGION))
            db.add(Reservation(
                id=1, reservation_number=900_001, location=TEST_LOCATION, instance_id="vm1",
                starts_at=now, ends_at=now + timedelta(minutes=45),
                password="pass", rcon_password="rcon", tv_password="tv",
                motd_token="motd", logsecret="log", provision_attempts=1,
                status=ReservationStatus.PROVISIONING,
            ))
            await db.commit()
            db.add(CloudInstance(
                id="vm1", instance_id="agent1", auth_token="secret", location=TEST_LOCATION,
                provider_code="vultr", provider_region=TEST_REGION, status="active",
                current_reservation_id=1, ip_address="192.0.2.1",
                created_at=now - timedelta(minutes=4), agent_connect_deadline=now,
            ))
            await db.commit()

        self.client = SimpleNamespace(destroy_instance=AsyncMock(), create_instance=AsyncMock())
        self.enterContext(patch.object(orchestrator, "get_cloud_client", return_value=self.client))
        self.enterContext(patch.object(internal, "async_session_maker", self.sessions))
        self.enterContext(patch.object(internal.settings, "database_url", self.url))
        self.real_retry = internal.retry_provision_after_boot_failure
        self.retry = self.enterContext(patch.object(
            internal, "retry_provision_after_boot_failure", new_callable=AsyncMock,
        ))

    async def connect(self, token="secret", on_accept=None):
        socket = SimpleNamespace(
            headers={"authorization": f"Bearer {token}"},
            accept=AsyncMock(side_effect=on_accept), close=AsyncMock(),
            receive_json=AsyncMock(side_effect=WebSocketDisconnect()),
            send_json=AsyncMock(),
        )
        await internal.agent_websocket(socket, "agent1")
        return socket

    async def test_timeout_once_then_fresh_deadline_on_replacement(self):
        # Exercise the actual retry worker, including reopening the database.
        self.client.create_instance.return_value = CloudInstanceData(
            id="vm2", region=TEST_REGION, plan="test", status="pending",
            main_ip="0.0.0.0", power_status="running", date_created=utcnow().isoformat(),
        )
        with (patch.object(orchestrator, "generate_ignition_config", return_value="ignition"),
              patch.object(internal, "retry_provision_after_boot_failure", self.real_retry),
              patch.object(internal, "asyncio", wraps=asyncio) as clock):
            clock.sleep = AsyncMock()
            before = utcnow()
            self.assertEqual(1, await internal.fail_stalled_cloud_starts())
            await asyncio.gather(*internal.cloud_retry_tasks)
            clock.sleep.assert_awaited_once_with(5)
            self.assertEqual(0, await internal.fail_stalled_cloud_starts())

        self.client.destroy_instance.assert_awaited_once_with("vm1", region=TEST_REGION)
        self.client.create_instance.assert_awaited_once()
        async with self.sessions() as db:
            r = await db.get(Reservation, 1)
            self.assertEqual(2, r.provision_attempts)
            self.assertFalse(r.cloud_retry_pending)
            self.assertEqual("vm2", r.instance_id)
            self.assertIsNone(await db.get(CloudInstance, "vm1"))
            vm = await db.get(CloudInstance, "vm2")
            self.assertEqual(1, vm.current_reservation_id)
            self.assertNotEqual("agent1", vm.instance_id)
            self.assertGreaterEqual(vm.agent_connect_deadline, before + timedelta(minutes=4))
            self.assertLessEqual(vm.agent_connect_deadline, utcnow() + timedelta(minutes=4))

    async def test_authenticated_connection_permanently_disarms_deadline(self):
        socket = await self.connect()
        socket.send_json.assert_awaited_once()
        self.assertNotIn("agent1", internal.connected_agents)
        async with self.sessions() as db:
            self.assertIsNone((await db.get(CloudInstance, "vm1")).agent_connect_deadline)
        # Simulate the deadline monitor having selected this VM before connect.
        self.assertFalse(await internal.handle_boot_failed(
            "agent1", "late timeout", connect_timeout=True,
        ))
        self.assertEqual(0, await internal.fail_stalled_cloud_starts())
        self.client.destroy_instance.assert_not_awaited()
        self.retry.assert_not_awaited()

    async def test_invalid_token_does_not_disarm_deadline(self):
        socket = await self.connect(token="wrong")
        socket.accept.assert_not_awaited()
        self.assertEqual(1, await internal.fail_stalled_cloud_starts())
        await asyncio.sleep(0)
        self.retry.assert_awaited_once_with(1)

    async def test_timeout_during_handshake_blocks_stale_configuration(self):
        socket = await self.connect(on_accept=internal.fail_stalled_cloud_starts)
        socket.close.assert_awaited_once()
        socket.send_json.assert_not_awaited()
        self.assertNotIn("agent1", internal.connected_agents)
        await asyncio.sleep(0)
        self.retry.assert_awaited_once_with(1)

    async def test_overlapping_checks_only_retire_once(self):
        counts = await asyncio.gather(
            internal.fail_stalled_cloud_starts(), internal.fail_stalled_cloud_starts(),
        )
        await asyncio.sleep(0)
        self.assertEqual(1, sum(counts))
        self.client.destroy_instance.assert_awaited_once()
        self.retry.assert_awaited_once_with(1)

    async def test_stale_timeout_rolls_back_claim_if_reservation_moved(self):
        async with self.sessions() as db:
            (await db.get(Reservation, 1)).instance_id = "vm2"
            await db.commit()
        self.assertFalse(await internal.handle_boot_failed(
            "agent1", "late timeout", connect_timeout=True,
        ))
        async with self.sessions() as db:
            vm = await db.get(CloudInstance, "vm1")
            self.assertEqual("secret", vm.auth_token)
            self.assertEqual(1, vm.current_reservation_id)
        self.client.destroy_instance.assert_not_called()
        self.retry.assert_not_called()

    async def test_timeout_ignores_other_reservations_and_states(self):
        async with self.sessions() as db:
            vm = await db.get(CloudInstance, "vm1")
            r = await db.get(Reservation, 1)
            for obj, attr, value in (
                (vm, "agent_connect_deadline", utcnow() + timedelta(seconds=30)),
                (vm, "agent_connect_deadline", None),
                (vm, "current_reservation_id", None),
                (vm, "is_available", True),
                (r, "status", ReservationStatus.ENDED),
                (r, "status", ReservationStatus.ACTIVE),
                (r, "runtime_kind", RuntimeKind.INSTANT),
                (r, "started_at", utcnow()),
                (r, "instance_id", "different-vm"),
            ):
                with self.subTest(attr=attr, value=value):
                    previous = getattr(obj, attr)
                    setattr(obj, attr, value)
                    await db.commit()
                    self.assertEqual(0, await internal.fail_stalled_cloud_starts())
                    setattr(obj, attr, previous)
        self.retry.assert_not_awaited()
        self.client.destroy_instance.assert_not_awaited()

    async def test_final_attempt_fails_without_retry(self):
        async with self.sessions() as db:
            (await db.get(Reservation, 1)).provision_attempts = internal.settings.max_provision_attempts
            await db.commit()
        self.assertEqual(1, await internal.fail_stalled_cloud_starts())
        async with self.sessions() as db:
            r = await db.get(Reservation, 1)
            self.assertEqual(ReservationStatus.FAILED, r.status)
            self.assertTrue(r.failure_reason)
            self.assertIsNone(await db.get(CloudInstance, "vm1"))
        self.retry.assert_not_called()

    async def test_owner_can_cancel_during_retry_delay(self):
        from app.services.reservation import end_reservation

        await internal.fail_stalled_cloud_starts()
        async with self.sessions() as db:
            r = await db.get(Reservation, 1)
            self.assertTrue(r.cloud_retry_pending)
            await end_reservation(r, db, end_reason=EndReason.OWNER)
        await booking.provision_reservation_background(1, self.url)
        self.client.create_instance.assert_not_called()
        async with self.sessions() as db:
            r = await db.get(Reservation, 1)
            self.assertFalse(r.cloud_retry_pending)
            self.assertEqual(ReservationStatus.ENDED, r.status)
            self.assertEqual(EndReason.OWNER, r.end_reason)

    async def test_restart_recovers_a_retry_interrupted_after_retirement(self):
        from app import main

        await internal.fail_stalled_cloud_starts()
        async with self.sessions() as db:
            self.assertTrue((await db.get(Reservation, 1)).cloud_retry_pending)
        # Startup should resume the saved retry without touching the network.
        with (patch.object(main, "async_session_maker", self.sessions),
              patch.object(database, "engine", self.engine),
              patch.object(database, "async_session_maker", self.sessions),
              patch.object(main.status, "schedule_vultr_account_refresh"),
              patch("app.services.timer.restore_expiry_timers", AsyncMock()),
              patch("app.services.server_liveness.check_active_servers", AsyncMock()),
              patch.object(booking, "provision_reservation_background", AsyncMock()) as start):
            async with main.lifespan(main.app):
                await asyncio.sleep(0)
                start.assert_awaited_once_with(1, self.url)

    async def test_retry_expired_during_downtime(self):
        await internal.fail_stalled_cloud_starts()
        async with self.sessions() as db:
            (await db.get(Reservation, 1)).ends_at = utcnow()
            await db.commit()
        await booking.provision_reservation_background(1, self.url)
        self.client.create_instance.assert_not_called()
        async with self.sessions() as db:
            r = await db.get(Reservation, 1)
            self.assertEqual(ReservationStatus.ENDED, r.status)
            self.assertEqual(EndReason.EXPIRED, r.end_reason)

    async def test_provider_sync_cannot_orphan_a_waiting_reservation(self):
        self.client.list_instances = AsyncMock(return_value=[])
        self.client.get_instance = AsyncMock(side_effect=CloudProviderError("gone", 404))
        self.client.destroy_instance.side_effect = CloudProviderError("gone", 404)
        with patch.object(database, "async_session_maker", self.sessions):
            self.assertEqual(0, await orchestrator.sync_cloud_instances())
        self.assertEqual(1, await internal.fail_stalled_cloud_starts())
        await asyncio.sleep(0)
        self.retry.assert_awaited_once_with(1)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(CloudInstance, "vm1"))

    async def test_expired_reservation_is_ended_instead_of_retried(self):
        async with self.sessions() as db:
            (await db.get(Reservation, 1)).ends_at = utcnow()
            await db.commit()
        await internal.fail_stalled_cloud_starts()
        async with self.sessions() as db:
            r = await db.get(Reservation, 1)
            self.assertEqual(ReservationStatus.ENDED, r.status)
            self.assertEqual(EndReason.EXPIRED, r.end_reason)
        self.retry.assert_not_called()

    async def test_failed_delete_keeps_revoked_vm_for_cleanup_on_actual_provider(self):
        async with self.sessions() as db:
            vm = await db.get(CloudInstance, "vm1")
            vm.provider_code, vm.provider_region = "gcore", "152"
            await db.commit()
        self.client.destroy_instance.side_effect = CloudProviderError("unavailable", 503)
        self.assertEqual(1, await internal.fail_stalled_cloud_starts())
        orchestrator.get_cloud_client.assert_called_with("gcore")
        self.client.destroy_instance.assert_awaited_once_with("vm1", region="152")
        socket = await self.connect()
        socket.accept.assert_not_awaited()
        async with self.sessions() as db:
            vm = await db.get(CloudInstance, "vm1")
            self.assertIsNone(vm.current_reservation_id)
            self.assertFalse(vm.is_available)
        self.client.destroy_instance.side_effect = None
        with patch.object(database, "async_session_maker", self.sessions):
            self.assertEqual(1, await orchestrator.cleanup_expired_instances())
        self.retry.assert_awaited_once_with(1)

    async def test_upgrade_does_not_arm_legacy_instances(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("ALTER TABLE cloud_instances DROP COLUMN agent_connect_deadline"))
            await conn.execute(text("ALTER TABLE reservations DROP COLUMN cloud_retry_pending"))
        with patch.object(database, "engine", self.engine):
            await database.create_tables()
            await database.create_tables()
        self.assertEqual(0, await internal.fail_stalled_cloud_starts())
        async with self.sessions() as db:
            self.assertIsNone((await db.get(CloudInstance, "vm1")).agent_connect_deadline)
            self.assertFalse((await db.get(Reservation, 1)).cloud_retry_pending)
