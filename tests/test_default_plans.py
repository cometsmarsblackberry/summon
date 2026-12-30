import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models.instance import Provider
from app.models.reservation import Reservation  # noqa: F401 - registers relationship
from app.models.upload_link import UploadLink  # noqa: F401 - registers relationship
from app.routers.admin import CreateProviderRequest, create_provider
from app.services.cloud_provider import CloudInstanceData, default_instance_plan
from app.services.gcore import GCORE_FALLBACK_FLAVORS, GcoreClient
from app.services.orchestrator import seed_default_providers
from app.services.vultr import VultrClient
from scripts.migrate import _import_providers


DEFAULT_PLANS = {
    "vultr": "vhp-2c-2gb-amd",
    "gcore": "g2-cpu-2-2",
    "zenlayer": "z2a.cpu.2",
}


class DefaultPlanTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def _plans(self):
        async with self.sessions() as db:
            return dict((await db.execute(
                select(Provider.code, Provider.instance_plan)
            )).tuples().all())

    async def test_new_install_gets_each_providers_own_plan(self):
        async with self.sessions() as db:
            await seed_default_providers(db)
        self.assertEqual(await self._plans(), DEFAULT_PLANS)

    async def test_seeding_keeps_saved_plans(self):
        async with self.sessions() as db:
            db.add_all([
                Provider(code="vultr", name="Vultr", instance_plan="vhf-1c-1gb"),
                Provider(code="gcore", name="Gcore", instance_plan="g1-standard-1-2"),
            ])
            await db.commit()
            await seed_default_providers(db)
        self.assertEqual(await self._plans(), {
            "vultr": "vhf-1c-1gb",
            "gcore": "g1-standard-1-2",
            "zenlayer": "z2a.cpu.2",
        })

    async def test_provider_created_by_an_admin_gets_its_own_plan(self):
        async with self.sessions() as db:
            for code in (*DEFAULT_PLANS, "other"):
                await create_provider(
                    CreateProviderRequest(code=code, name=code),
                    user=SimpleNamespace(is_admin=True), db=db,
                )
        self.assertEqual(await self._plans(), {**DEFAULT_PLANS, "other": ""})

    def test_unknown_provider_has_no_default(self):
        self.assertEqual(default_instance_plan("other"), "")

    def test_gcore_default_is_the_first_fallback(self):
        self.assertEqual(default_instance_plan("gcore"), GCORE_FALLBACK_FLAVORS[0])

    def test_import_without_a_plan_does_not_invent_one(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        conn.execute(
            "CREATE TABLE providers (code TEXT PRIMARY KEY, name TEXT, "
            "billing_model TEXT, instance_plan TEXT NOT NULL, "
            "instance_limit INTEGER, enabled BOOLEAN, display_order INTEGER)"
        )
        record = {"code": "gcore", "name": "Gcore"}
        for mode in ("skip", "update"):
            with self.subTest(mode=mode):
                _import_providers(conn, [record], mode)
                row = conn.execute("SELECT instance_plan FROM providers").fetchone()
                self.assertEqual(row["instance_plan"], "")

    async def test_clients_use_the_default_without_a_plan(self):
        vultr = VultrClient("test")
        vultr.get_fcos_id = AsyncMock(return_value=123)
        vultr._request = AsyncMock(return_value={"instance": {
            "id": "vm-1", "region": "fra", "plan": "", "status": "pending",
            "date_created": "",
        }})
        await vultr.create_instance("fra", "Summon #88", "ignition")
        self.assertEqual(
            vultr._request.await_args.kwargs["json"]["plan"], DEFAULT_PLANS["vultr"]
        )

        gcore = GcoreClient("test", 1)
        gcore._get_fcos_image_id = AsyncMock(return_value="fcos-image")
        gcore._get_boot_volume_type = AsyncMock(return_value="standard")
        gcore._request = AsyncMock(return_value={"tasks": ["task-1"]})
        gcore._wait_for_task = AsyncMock(
            return_value={"created_resources": {"instances": ["vm-1"]}}
        )
        gcore.get_instance = AsyncMock(return_value=CloudInstanceData(
            id="vm-1", region="152", plan="", main_ip="", status="",
            power_status="", date_created="",
        ))
        await gcore.create_instance("152", "Summon #88", "ignition")
        self.assertEqual(
            gcore._request.await_args.kwargs["json"]["flavor"], DEFAULT_PLANS["gcore"]
        )


if __name__ == "__main__":
    unittest.main()
