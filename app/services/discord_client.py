"""Minimal async HTTP client for Discord OAuth2 and interaction followups.

Never logs OAuth codes, client secrets, access/refresh tokens, interaction
tokens, or full webhook URLs.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from app.config import get_settings
from app.services.discord_security import ALLOWED_MENTIONS_NONE

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0)
_MAX_EDIT_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 5.0


class DiscordAPIError(Exception):
    """Sanitized Discord API error safe for logging without secrets."""

    def __init__(self, status_code: int | None = None, message: str = "Discord API request failed"):
        super().__init__(message)
        self.status_code = status_code


def _api_base() -> str:
    return get_settings().discord_api_base_url.rstrip("/")


def _retry_delay(response: httpx.Response) -> float:
    header = response.headers.get("retry-after")
    if header:
        try:
            return max(0.0, min(float(header), _MAX_RETRY_AFTER_SECONDS))
        except ValueError:
            pass
    try:
        data = response.json()
        if isinstance(data, dict) and data.get("retry_after") is not None:
            return max(0.0, min(float(data["retry_after"]), _MAX_RETRY_AFTER_SECONDS))
    except (ValueError, TypeError):
        pass
    return 1.0


async def exchange_oauth_code(code: str, redirect_uri: str) -> dict:
    """Exchange a Discord OAuth2 authorization code for a token payload."""
    settings = get_settings()
    url = f"{_api_base()}/oauth2/token"
    data = {
        "client_id": settings.discord_application_id.strip(),
        "client_secret": settings.discord_client_secret.strip(),
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
    }
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            response = await client.post(
                url,
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
    except httpx.HTTPError as exc:
        logger.warning("Discord OAuth token exchange failed: %s", type(exc).__name__)
        raise DiscordAPIError(message="Discord OAuth exchange failed") from None

    if response.status_code != 200:
        logger.warning("Discord OAuth token exchange returned HTTP %s", response.status_code)
        raise DiscordAPIError(status_code=response.status_code, message="Discord OAuth exchange rejected")

    try:
        payload = response.json()
    except ValueError:
        logger.warning("Discord OAuth token exchange returned invalid JSON")
        raise DiscordAPIError(message="Invalid Discord OAuth response") from None

    if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str):
        raise DiscordAPIError(message="Invalid Discord OAuth token response")
    return payload


async def fetch_oauth_user(access_token: str) -> dict:
    """Fetch the authenticated Discord user profile from /users/@me."""
    url = f"{_api_base()}/users/@me"
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            response = await client.get(
                url,
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.HTTPError as exc:
        logger.warning("Discord user lookup failed: %s", type(exc).__name__)
        raise DiscordAPIError(message="Discord user lookup failed") from None

    if response.status_code != 200:
        logger.warning("Discord user lookup returned HTTP %s", response.status_code)
        raise DiscordAPIError(status_code=response.status_code, message="Discord user lookup rejected")

    try:
        payload = response.json()
    except ValueError:
        logger.warning("Discord user lookup returned invalid JSON")
        raise DiscordAPIError(message="Invalid Discord user response") from None

    if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
        raise DiscordAPIError(message="Invalid Discord user payload")
    return payload


async def edit_interaction_response(
    application_id: str,
    interaction_token: str,
    payload: dict,
) -> bool:
    """PATCH the original ephemeral interaction response, honoring HTTP 429 retries."""
    safe_payload = dict(payload)
    safe_payload.setdefault("allowed_mentions", ALLOWED_MENTIONS_NONE)
    url = f"{_api_base()}/webhooks/{application_id}/{interaction_token}/messages/@original"

    for attempt in range(1, _MAX_EDIT_ATTEMPTS + 1):
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
                response = await client.patch(url, json=safe_payload)
        except httpx.HTTPError as exc:
            logger.warning(
                "Discord interaction edit failed (attempt %d/%d): %s",
                attempt,
                _MAX_EDIT_ATTEMPTS,
                type(exc).__name__,
            )
            if attempt >= _MAX_EDIT_ATTEMPTS:
                return False
            await asyncio.sleep(0.5 * attempt)
            continue

        if 200 <= response.status_code < 300:
            return True

        if response.status_code == 429 and attempt < _MAX_EDIT_ATTEMPTS:
            delay = _retry_delay(response)
            logger.info("Discord interaction edit rate-limited; retrying in %.2fs", delay)
            await asyncio.sleep(delay)
            continue

        logger.warning("Discord interaction edit returned HTTP %s", response.status_code)
        return False

    return False
