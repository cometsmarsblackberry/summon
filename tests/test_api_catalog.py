import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.database import Base, get_db
from app.models.instance import EnabledLocation, GameMap, Provider
from app.routers import api_catalog, internal
from app.services.competitive_configs import is_selectable_config_name


class PublicCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all,
                tables=[Provider.__table__, EnabledLocation.__table__, GameMap.__table__],
            )
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def test_db():
            async with self.sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(api_catalog.router, prefix="/api/v1")
        app.dependency_overrides[get_db] = test_db
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_public_locations_merge_cached_availability_and_resolved_probes(self):
        async with self.sessions() as db:
            db.add_all([
                Provider(code="gcore", name="Gcore"),
                Provider(code="vultr", name="Vultr"),
            ])
            await db.flush()
            db.add_all([
                EnabledLocation(code="fra", name="Frankfurt", provider="vultr",
                                provider_region="fra", instance_plan="private-plan"),
                EnabledLocation(code="chi", name="Chicago", provider="gcore",
                                provider_region="68", country="United States"),
                EnabledLocation(code="sc", name="Santa Clara", provider="gcore",
                                provider_region="34", ping_url="https://probe.test/p"),
                EnabledLocation(code="new", name="New location"),
                EnabledLocation(code="off", name="Disabled location", enabled=False),
            ])
            await db.commit()
        snapshot = {
            "fra": {"reservable": True, "instant": True, "instant_available": False,
                    "direct_connect_available": True, "available": 9},
            "chi": {"reservable": True, "instant_available": True,
                    "direct_connect_available": False},
            "sc": {"reservable": False, "direct_connect_available": True},
            "off": {"reservable": True},
        }
        with patch.object(api_catalog, "get_status_snapshot", return_value=snapshot):
            response = await self.client.get("/api/v1/locations")
        self.assertEqual(200, response.status_code)
        self.assertIn("public", response.headers["cache-control"])
        choices = {loc["code"]: loc for loc in response.json()["locations"]}
        self.assertEqual({"fra", "chi", "sc", "new"}, set(choices))
        self.assertEqual({
            "code": "fra", "name": "Frankfurt", "city": None, "country": None,
            "continent": None, "reservable": True, "instant_available": False,
            "direct_connect_available": True, "auto_league_name": "ETF2L",
            "ping_url": "https://fra-de-ping.vultr.com/p", "ping_approximate": False,
        }, choices["fra"])
        self.assertTrue(choices["chi"]["ping_approximate"])
        self.assertIn("min4-speedtest", choices["chi"]["ping_url"])
        self.assertEqual("RGL", choices["chi"]["auto_league_name"])
        self.assertTrue(choices["chi"]["instant_available"])
        self.assertFalse(choices["chi"]["direct_connect_available"])
        self.assertEqual("https://probe.test/p", choices["sc"]["ping_url"])
        self.assertFalse(choices["sc"]["ping_approximate"])
        self.assertFalse(choices["sc"]["direct_connect_available"])
        self.assertFalse(choices["new"]["reservable"])
        self.assertIsNone(choices["new"]["ping_url"])

    async def test_public_maps_use_the_enabled_map_picker_order(self):
        async with self.sessions() as db:
            db.add_all([
                GameMap(name="cp_badlands", display_name="Badlands"),
                GameMap(name="cp_process_f12", display_name="Process", in_league_rotation=True),
                GameMap(name="cp_disabled", display_name="Disabled", enabled=False),
            ])
            await db.commit()
        response = await self.client.get("/api/v1/maps")
        self.assertEqual(200, response.status_code)
        self.assertEqual({"maps": [
            {"name": "cp_process_f12", "display": "Process", "in_league_rotation": True},
            {"name": "cp_badlands", "display": "Badlands", "in_league_rotation": False},
        ]}, response.json())

    async def test_automatic_config_is_available_before_agents_report(self):
        with patch.dict(internal.competitive_configs, {}, clear=True):
            response = await self.client.get("/api/v1/configs")
        self.assertEqual(200, response.status_code)
        self.assertEqual({"configs": [
            {"config_file": "auto", "league": None, "format": None},
        ]}, response.json())

    async def test_configs_include_only_selectable_reported_names(self):
        reports = {
            "agent-one": {
                "container_image": "private-image",
                "exec_cfg_files": ["summon_reset", "etf2l_6v6_5cp", "rgl_bad.cfg"],
            },
            "agent-two": {"exec_cfg_files": ["etf2l_6v6_5cp", "1v1mge", "unknown"]},
            "legacy": {"cfg_files": ["2v2mge"]},
        }
        with patch.dict(internal.competitive_configs, reports, clear=True):
            response = await self.client.get("/api/v1/configs")
        self.assertEqual(200, response.status_code)
        self.assertEqual({"configs": [
            {"config_file": "auto", "league": None, "format": None},
            {"config_file": "1v1mge", "league": "MGE", "format": "1v1"},
            {"config_file": "etf2l_6v6_5cp", "league": "ETF2L", "format": "6v6"},
        ]}, response.json())

    async def test_raw_config_reports_exclude_base_configs(self):
        reports = {"legacy": {"cfg_files": ["rgl_6s_base", "rgl_6s_scrim", "server"]}}
        with patch.dict(internal.competitive_configs, reports, clear=True):
            response = await self.client.get("/api/v1/configs")
        self.assertEqual(["auto", "rgl_6s_scrim"], [
            item["config_file"] for item in response.json()["configs"]
        ])

    def test_selectable_config_names_respect_configured_prefixes_and_syntax(self):
        with patch.object(get_settings(), "custom_config_prefixes", "league_, local_, ,"):
            self.assertTrue(is_selectable_config_name("local_scrim"))
            self.assertTrue(is_selectable_config_name("etf2l_6v6_5cp"))
            self.assertFalse(is_selectable_config_name("other_scrim"))
            self.assertFalse(is_selectable_config_name("league_foo/bar"))
            self.assertFalse(is_selectable_config_name("local_" + "a" * 59))
