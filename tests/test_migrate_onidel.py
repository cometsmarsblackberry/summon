import unittest
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import database
from app.models import CloudInstance, EnabledLocation, InstantHost, LocationProvider, Provider
from app.services.orchestrator import seed_default_providers


class OnidelMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        patcher = patch.object(database, "engine", engine)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sessions = async_sessionmaker(engine)

        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        async with self.sessions.begin() as db:
            db.add_all([
                Provider(code="onidel", name="Onidel", billing_model="hourly"),
                Provider(code="vultr", name="Vultr", billing_model="hourly"),
            ])
            await db.flush()
            db.add(EnabledLocation(
                code="sydney",
                name="Sydney",
                provider="onidel",
                provider_region="Sydney",
                instance_plan="onidel-plan",
                region_instance_limit=4,
            ))
            await db.flush()
            db.add_all([
                LocationProvider(
                    location_code="sydney", provider_code="onidel", provider_region="Sydney"
                ),
                LocationProvider(
                    location_code="sydney", provider_code="vultr", provider_region="syd"
                ),
                InstantHost(id=1, name="Sydney host", location="sydney"),
            ])

    async def test_upgrade_removes_onidel_and_preserves_other_runtimes(self):
        async with self.sessions.begin() as db:
            db.add(CloudInstance(
                id="vultr-vm",
                instance_id="vultr-agent",
                location="sydney",
                provider_code="vultr",
                auth_token="test-token",
            ))

        await database.create_tables()
        async with self.sessions() as db:
            await seed_default_providers(db)
        await database.create_tables()

        async with self.sessions() as db:
            self.assertIsNone(await db.get(Provider, "onidel"))
            self.assertIsNotNone(await db.get(Provider, "vultr"))
            self.assertIsNotNone(await db.get(CloudInstance, "vultr-vm"))
            self.assertEqual("sydney", (await db.get(InstantHost, 1)).location)
            location = await db.get(EnabledLocation, "sydney")
            self.assertTrue(location.enabled)
            self.assertIsNone(location.provider)
            self.assertIsNone(location.provider_region)
            self.assertIsNone(location.instance_plan)
            self.assertIsNone(location.region_instance_limit)
            self.assertEqual(
                [("vultr", "syd")],
                (await db.execute(
                    select(LocationProvider.provider_code, LocationProvider.provider_region)
                )).all(),
            )

    async def test_upgrade_refuses_to_orphan_explicit_and_legacy_onidel_vms(self):
        for provider_code in ("onidel", None):
            with self.subTest(provider_code=provider_code):
                async with self.sessions.begin() as db:
                    db.add(CloudInstance(
                        id="onidel-vm",
                        instance_id="onidel-agent",
                        location="sydney",
                        provider_code=provider_code,
                        auth_token="test-token",
                    ))

                with self.assertRaisesRegex(RuntimeError, "Onidel VMs are still tracked"):
                    await database.create_tables()

                async with self.sessions.begin() as db:
                    instance = await db.get(CloudInstance, "onidel-vm")
                    self.assertIsNotNone(instance)
                    self.assertEqual("onidel", (await db.get(EnabledLocation, "sydney")).provider)
                    await db.delete(instance)
