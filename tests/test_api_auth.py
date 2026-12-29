import hashlib
import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
from fastapi import Depends, FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.database import get_db
from app.models.user import User
from app.routers import auth
from app.services import api_auth
from app.services.api_auth import ApiPrincipal, require_scope


STEAM_ID = "76561198000000001"
OTHER_ID = "76561198000000002"
TOKEN = "test-integration-secret"
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
BEARER = {"Authorization": f"Bearer {TOKEN}"}
CLIENT = {
    "client_id": "discord-bot",
    "steam_id": STEAM_ID,
    "token_sha256": DIGEST,
    "scopes": ["read"],
}


class ApiClientSettingsTests(unittest.TestCase):
    def test_api_is_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual("[]", Settings(_env_file=None).api_clients)

    def test_api_clients_env_is_read_but_omitted_from_settings_output(self):
        raw = json.dumps([CLIENT])
        with patch.dict(os.environ, {"API_CLIENTS": raw}):
            settings = Settings(_env_file=None)
        self.assertEqual(raw, settings.api_clients)
        self.assertNotIn(DIGEST, repr(settings))
        self.assertNotIn("api_clients", settings.model_dump())


class ApiAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.multiple(
            api_auth.settings,
            api_clients=json.dumps([CLIENT]),
            admin_steam_ids="",
            beta_mode=True,
            beta_allowlist_steam_ids=STEAM_ID,
        ))
        self.addCleanup(api_auth._configured_clients.cache_clear)
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(User.__table__.create)
        self.sessions = async_sessionmaker(engine)
        async with self.sessions() as db:
            db.add_all([
                User(id=1, steam_id=STEAM_ID, display_name="Owner"),
                User(id=2, steam_id=OTHER_ID, display_name="Other"),
            ])
            await db.commit()

        async def test_db():
            async with self.sessions() as db:
                yield db

        self.app = FastAPI()
        self.app.dependency_overrides[get_db] = test_db

        @self.app.get("/identity")
        async def identity(principal: ApiPrincipal = Depends(require_scope("read"))):
            return {
                "client_id": principal.client_id,
                "owner": principal.user.id,
                "scopes": sorted(principal.scopes),
            }

        self.http = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="https://test"
        ))

    def assert_error(self, response, status, code):
        self.assertEqual(status, response.status_code, response.text)
        self.assertEqual(code, response.json()["detail"]["code"])
        for sensitive in (TOKEN, DIGEST, STEAM_ID):
            self.assertNotIn(sensitive, response.text)

    async def test_openapi_declares_bearer_auth(self):
        schema = self.app.openapi()
        self.assertEqual("bearer", schema["components"]["securitySchemes"]["HTTPBearer"]["scheme"])
        self.assertEqual([{"HTTPBearer": []}], schema["paths"]["/identity"]["get"]["security"])

    async def test_token_binds_client_and_owner_despite_browser_session_and_query(self):
        self.http.cookies.set("session", auth._session_serializer().dumps(
            {"user_id": 2, "steam_id": OTHER_ID}
        ))
        response = await self.http.get(
            "/identity", headers=BEARER, params={"steam_id": OTHER_ID, "client_id": "other"}
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual({"client_id": "discord-bot", "owner": 1, "scopes": ["read"]}, response.json())

    async def test_rejects_missing_invalid_and_ambiguous_authorization(self):
        self.http.cookies.set("session", auth._session_serializer().dumps(
            {"user_id": 1, "steam_id": STEAM_ID}
        ))
        for headers in [
            {}, {"X-API-Key": TOKEN}, {"Authorization": f"Basic {TOKEN}"},
            {"Authorization": "Bearer "}, {"Authorization": "Bearer wrong"},
            {"Authorization": f"Bearer {DIGEST}"}, list(BEARER.items()) * 2,
        ]:
            with self.subTest(headers=headers):
                response = await self.http.get("/identity", headers=headers, params={"api_key": TOKEN})
                self.assert_error(response, 401, "invalid_token")
                self.assertEqual("Bearer", response.headers["WWW-Authenticate"])

    async def test_scopes_are_explicit_and_never_merged_between_clients(self):
        for scopes in [None, [], ["join", "create", "end"]]:
            client = CLIENT.copy()
            if scopes is None:
                del client["scopes"]
            else:
                client["scopes"] = scopes
            other = dict(CLIENT, client_id="pugs", token_sha256="b" * 64)
            api_auth.settings.api_clients = json.dumps([client, other])
            self.assert_error(await self.http.get("/identity", headers=BEARER), 403, "insufficient_scope")

    async def test_empty_configuration_disables_integration_access(self):
        api_auth.settings.api_clients = "[]"
        self.assert_error(await self.http.get("/identity", headers=BEARER), 503, "api_unavailable")

    async def test_invalid_configuration_disables_all_clients_without_logging_secrets(self):
        with self.assertLogs(api_auth.logger, level="ERROR") as records:
            for raw in [
                "{", json.dumps(CLIENT), json.dumps([dict(CLIENT, token=TOKEN)]),
                json.dumps([dict(CLIENT, token_sha256=TOKEN)]),
                json.dumps([dict(CLIENT, steam_id=int(STEAM_ID))]),
                json.dumps([dict(CLIENT, steam_id="123")]),
                json.dumps([dict(CLIENT, client_id="has spaces")]),
                json.dumps([dict(CLIENT, scopes=["admin"])]),
                json.dumps([CLIENT, dict(CLIENT, client_id="pugs")]),
                json.dumps([CLIENT, dict(CLIENT, token_sha256="b" * 64)]),
            ]:
                api_auth.settings.api_clients = raw
                self.assert_error(await self.http.get("/identity", headers=BEARER), 503, "api_unavailable")
        for sensitive in (TOKEN, DIGEST, STEAM_ID):
            self.assertNotIn(sensitive, str(records.output))

    async def test_beta_and_admin_membership_are_rechecked(self):
        api_auth.settings.beta_allowlist_steam_ids = OTHER_ID
        self.assert_error(await self.http.get("/identity", headers=BEARER), 403, "account_forbidden")
        api_auth.settings.beta_mode = False
        self.assertEqual(200, (await self.http.get("/identity", headers=BEARER)).status_code)
        api_auth.settings.admin_steam_ids = STEAM_ID
        self.assert_error(await self.http.get("/identity", headers=BEARER), 403, "account_forbidden")

    async def test_banned_deleted_missing_and_admin_accounts_are_denied(self):
        for state in ["is_banned", "is_admin", "deleted_at", "reused_id"]:
            async with self.sessions() as db:
                user = await db.get(User, 1)
                user.is_banned = state == "is_banned"
                user.is_admin = state == "is_admin"
                user.deleted_at = datetime.now(timezone.utc) if state == "deleted_at" else None
                if state == "reused_id":
                    user.steam_id = "76561198000000003"
                    api_auth.settings.beta_mode = False
                await db.commit()
            with self.subTest(state=state):
                self.assert_error(await self.http.get("/identity", headers=BEARER), 403, "account_forbidden")

    async def test_database_failure_does_not_expose_account_details(self):
        async with self.sessions() as db:
            conn = await db.connection()
            await conn.run_sync(User.__table__.drop)
            await db.commit()
        self.assert_error(await self.http.get("/identity", headers=BEARER), 503, "api_unavailable")
