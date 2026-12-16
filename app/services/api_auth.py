"""Bearer credentials for pre-approved integrations acting for one Steam user."""

import hashlib
import hmac
import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models.user import User
from app.routers.auth import has_beta_access

settings = get_settings()
logger = logging.getLogger(__name__)
_bearer = HTTPBearer(auto_error=False)
Scope = Literal["create", "read", "join", "end"]


@dataclass(frozen=True)
class ApiPrincipal:
    client_id: str
    user: User
    scopes: frozenset[Scope]


class _Client(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    client_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    steam_id: str = Field(pattern=r"^[0-9]{17}$")
    scopes: frozenset[Scope] = frozenset()


_clients = TypeAdapter(tuple[_Client, ...])


@lru_cache(maxsize=1)
def _configured_clients(raw: str) -> tuple[_Client, ...]:
    """Reject the entire list if a token or client identity is ambiguous."""
    try:
        clients = _clients.validate_json(raw)
    except ValidationError:
        # Validation errors can include the operator's original input.
        logger.error("Invalid API_CLIENTS configuration, disabling integration access")
        return ()
    if (
        len({c.client_id for c in clients}) != len(clients)
        or len({c.token_sha256 for c in clients}) != len(clients)
    ):
        logger.error("Duplicate client ID or token in API_CLIENTS, disabling integration access")
        return ()
    return clients


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={"code": "api_unavailable", "message": "Integration access is unavailable."},
    )


def require_scope(scope: Scope):
    """Authenticate the integration and recheck its configured owner on every request."""
    async def authorize(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
        db: AsyncSession = Depends(get_db),
    ) -> ApiPrincipal:
        clients = _configured_clients(settings.api_clients)
        if not clients:
            raise _unavailable()

        client = None
        if (
            credentials is not None
            and len(request.headers.getlist("authorization")) == 1
            and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", credentials.credentials)
        ):
            digest = hashlib.sha256(credentials.credentials.encode("ascii")).hexdigest()
            for candidate in clients:
                if hmac.compare_digest(candidate.token_sha256, digest):
                    client = candidate
        if client is None:
            raise HTTPException(
                status_code=401,
                detail={"code": "invalid_token", "message": "A valid bearer token is required."},
                headers={"WWW-Authenticate": "Bearer"},
            )
        if scope not in client.scopes:
            raise HTTPException(
                status_code=403,
                detail={"code": "insufficient_scope", "message": "This operation is not permitted."},
            )

        try:
            result = await db.execute(select(User).where(User.steam_id == client.steam_id))
            user = result.scalar_one_or_none()
        except SQLAlchemyError:
            raise _unavailable() from None

        # Admin membership can change before the browser updates the database.
        # Deny either form so downstream code never grants an admin exemption.
        if (
            user is None
            or user.deleted_at is not None
            or user.is_banned
            or user.is_admin
            or user.steam_id in settings.admin_steam_id_list
            or not has_beta_access(user)
        ):
            raise HTTPException(
                status_code=403,
                detail={"code": "account_forbidden", "message": "This account cannot use the API."},
            )
        return ApiPrincipal(client.client_id, user, client.scopes)

    return authorize
