"""A detached provisioning worker may hold a reservation from before DELETE."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    CloudCreationAttempt, CloudInstance, EnabledLocation, EndReason, InstantAssignment,
    InstantHost, InstantSlot, LocationProvider, Provider, Reservation, ReservationStatus,
    SiteSetting,
)
from app.services import orchestrator, runtime
from app.services.cloud_provider import CloudProviderError


class ProvisioningCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        engine = create_async_engine(f"sqlite+aiosqlite:///{Path(directory) / 'race.db'}")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.worker = await self.enterAsyncContext(self.sessions())
        now = datetime.now(timezone.utc)
        self.reservation = Reservation(
            id=1, reservation_number=1, location="fra", status=ReservationStatus.PENDING,
            starts_at=now, ends_at=now + timedelta(hours=1),
            password="pw", rcon_password="rcon", tv_password="tv", motd_token="token",
            logsecret="log",
        )
        self.worker.add_all([
            self.reservation,
            Provider(code="vultr", name="Vultr"),
            EnabledLocation(code="fra", name="Frankfurt", provider="vultr", provider_region="fra"),
            LocationProvider(location_code="fra", provider_code="vultr", provider_region="fra"),
            SiteSetting(key="instant_hosts_enabled", value="true"),
            InstantHost(
                name="host", location="fra", public_ipv4="203.0.113.1", enabled=True,
                credential_hash="enrolled", last_heartbeat_at=now, health_status="ready",
                protocol_min=1, protocol_max=1, ready_image_digest="sha256:prepared",
                image_status="ready",
                slots=[InstantSlot(slot_index=0, game_port=27015, tv_port=27020)],
            ),
        ])
        await self.worker.commit()

    async def cancel(self):
        async with self.sessions() as owner:
            reservation = await owner.get(Reservation, 1)
            reservation.status = ReservationStatus.ENDED
            reservation.end_reason = EndReason.OWNER
            reservation.ended_at = datetime.now(timezone.utc)
            await owner.commit()

    async def assert_ended(self):
        async with self.sessions() as reader:
            reservation = await reader.get(Reservation, 1)
            self.assertEqual(ReservationStatus.ENDED, reservation.status)
            self.assertEqual(EndReason.OWNER, reservation.end_reason)
            self.assertIsNone(reservation.failure_reason)
            self.assertIsNone(reservation.instance_id)
            self.assertIsNone(await reader.scalar(select(InstantAssignment.id)))
            self.assertIsNone(await reader.scalar(select(CloudCreationAttempt.id)))
        self.assertEqual(ReservationStatus.ENDED, self.reservation.status)

    async def test_cancel_before_instant_claim_leaves_slot_free(self):
        self.assertEqual(1, await runtime.count_available_instant_slots("fra", self.worker))
        await self.cancel()
        self.assertIsNone(await runtime.claim_instant_slot(self.reservation, self.worker))
        await self.worker.commit()
        await self.assert_ended()
        self.assertEqual(1, await runtime.count_available_instant_slots("fra", self.worker))

    async def test_cancel_while_deciding_cloud_fallback(self):
        await self.cancel()
        for capacity in (1, 0):
            with self.subTest(capacity=capacity), patch.object(
                runtime, "_cloud_capacity", AsyncMock(return_value=(capacity, False))
            ):
                self.assertFalse(await runtime._prepare_cloud_fallback(self.reservation, self.worker))
                await self.worker.commit()
                await self.assert_ended()

    async def test_cancel_before_cloud_attempt_does_not_contact_provider(self):
        await self.cancel()
        with patch.object(orchestrator, "get_cloud_client") as provider:
            await orchestrator.provision_instance_for_reservation(self.reservation, self.worker)
            provider.assert_not_called()
        await self.assert_ended()
        self.assertEqual(0, self.reservation.provision_attempts)

    async def test_cancel_during_warm_pool_lookup_prevents_reuse_or_create(self):
        warm = CloudInstance(
            id="vm", instance_id="agent", location="fra", provider_code="vultr",
            provider_region="fra", auth_token="secret", status="active", is_available=True,
        )
        self.worker.add(warm)
        await self.worker.commit()

        async def lookup(*args, **kwargs):
            await self.cancel()
            return warm

        with (
            patch.object(orchestrator, "is_provider_suspended", return_value=False),
            patch.object(orchestrator, "get_cloud_client", return_value=AsyncMock()),
            patch.object(orchestrator, "get_warm_instance", side_effect=lookup),
            patch.object(orchestrator, "_create_new_instance", AsyncMock()) as create,
        ):
            result = await orchestrator.provision_instance_for_reservation(self.reservation, self.worker)
        self.assertIsNone(result)
        create.assert_not_awaited()
        await self.worker.commit()
        await self.assert_ended()
        await self.worker.refresh(warm)
        self.assertTrue(warm.is_available)
        self.assertIsNone(warm.current_reservation_id)

    async def test_provider_rejection_after_cancel_preserves_end_reason(self):
        async def reject(**kwargs):
            await self.cancel()
            raise CloudProviderError("rejected", 400)

        client = AsyncMock()
        client.create_instance.side_effect = reject
        with (
            patch.object(orchestrator, "get_cloud_client", return_value=client),
            patch.object(orchestrator, "is_provider_suspended", return_value=False),
            patch.object(orchestrator, "record_provider_failure"),
            patch.object(orchestrator, "generate_ignition_config", return_value="ignition"),
        ):
            await orchestrator.provision_instance_for_reservation(self.reservation, self.worker)
        client.create_instance.assert_awaited_once()
        await self.assert_ended()
