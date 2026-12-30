"""Stateless signed CSRF tokens bound to the authenticated Summon user."""

from __future__ import annotations

import hmac
import secrets
from urllib.parse import urlsplit

from fastapi import Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import get_settings
from app.models.user import User

DEFAULT_CSRF_MAX_AGE = 1800  # 30 minutes


def _csrf_serializer(purpose: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt=f"csrf:{purpose}")


def generate_csrf_token(user: User, purpose: str) -> str:
    """Create a signed CSRF token bound to one user, Steam ID, and form purpose."""
    return _csrf_serializer(purpose).dumps({
        "uid": user.id,
        "sid": user.steam_id,
        "nonce": secrets.token_urlsafe(16),
    })


def _origin_matches_base_url(request: Request) -> bool:
    """Check Origin (or Referer fallback) against BASE_URL when provided."""
    base = urlsplit(get_settings().base_url)
    expected = (base.scheme.lower(), base.netloc.lower())
    origin = request.headers.get("origin")
    if origin:
        if origin == "null":
            return False
        parsed = urlsplit(origin)
        return (parsed.scheme.lower(), parsed.netloc.lower()) == expected
    referer = request.headers.get("referer")
    if referer:
        parsed = urlsplit(referer)
        return (parsed.scheme.lower(), parsed.netloc.lower()) == expected
    return True


def verify_csrf_token(
    token: str | None,
    user: User,
    purpose: str,
    request: Request | None = None,
    *,
    max_age: int = DEFAULT_CSRF_MAX_AGE,
) -> bool:
    """Validate a CSRF token and optional same-origin browser headers."""
    if not token:
        return False
    if request is not None and not _origin_matches_base_url(request):
        return False
    try:
        payload = _csrf_serializer(purpose).loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired, Exception):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("uid") != user.id:
        return False
    sid = payload.get("sid")
    if not isinstance(sid, str) or not hmac.compare_digest(sid, user.steam_id):
        return False
    return True
