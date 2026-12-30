"""Steam OpenID authentication."""

import asyncio
import hmac
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.database import get_db
from app.i18n import t
from app.models.user import User
from app.services.steam_http import create_steam_async_client


logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth"])
settings = get_settings()

# Steam OpenID constants
OPENID_NS = "http://specs.openid.net/auth/2.0"
STEAM_OPENID_URL = "https://steamcommunity.com/openid/login"
STEAM_API_URL = "https://api.steampowered.com"
STEAM_CLAIMED_ID_RE = re.compile(r"https://steamcommunity\.com/openid/id/(\d{17})")
# Steam signs these fields; the checks on the assertion rely on each of them.
OPENID_REQUIRED_SIGNED_FIELDS = frozenset({
    "op_endpoint", "claimed_id", "identity", "return_to", "response_nonce", "assoc_handle",
})
LOGIN_STATE_COOKIE = "steam_login_state"
LOGIN_STATE_MAX_AGE = 60 * 10  # 10 minutes
# Steam nonces begin with their UTC issue time. A response older than the login
# state it answers cannot complete a login, so nonces are only remembered (and
# accepted) for that long, plus some clock skew.
OPENID_NONCE_MAX_AGE = timedelta(seconds=LOGIN_STATE_MAX_AGE)
OPENID_NONCE_CLOCK_SKEW = timedelta(minutes=5)
OPENID_NONCE_MAX_SIZE = 50_000  # Hard cap to prevent memory exhaustion under attack
_used_openid_nonces: dict[str, datetime] = {}
STEAM_OPENID_VERIFY_ATTEMPTS = 3
STEAM_OPENID_TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0)


def _login_state_serializer():
    """Serializer for Steam login state tokens."""
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(settings.secret_key, salt="steam-login-state")


def _session_serializer():
    """Serializer for signed session cookies."""
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(settings.secret_key, salt="session")


_SAFE_LOGIN_NEXT_PATTERNS = (
    re.compile(r"^/discord/link/start\?token=[A-Za-z0-9_-]{20,128}$"),
    re.compile(r"^/discord/captcha\?token=[A-Za-z0-9_-]{20,128}$"),
    re.compile(r"^/reservations/[1-9][0-9]{0,18}$"),
    re.compile(r"^/profile$"),
)


def _safe_login_next(path: str | None) -> str:
    """Return path only if it matches an exact safe post-login destination."""
    if not path or not isinstance(path, str):
        return "/"
    for pattern in _SAFE_LOGIN_NEXT_PATTERNS:
        if pattern.fullmatch(path):
            return path
    return "/"


def _build_login_state(next_path: str | None = None) -> str:
    """Generate a short-lived signed login state token."""
    payload = {"nonce": secrets.token_urlsafe(32)}
    safe_next = _safe_login_next(next_path)
    if safe_next != "/":
        payload["next"] = safe_next
    return _login_state_serializer().dumps(payload)


def _site_name_filename_prefix() -> str:
    """Return a filename-safe prefix derived from the configured site name."""
    prefix = re.sub(r"[^a-z0-9]+", "_", settings.site_name.lower()).strip("_")
    return prefix or "site"


def _load_login_state(cookie_state: str | None, query_state: str | None) -> dict | None:
    """Validate and return the signed login state payload, or None."""
    if not cookie_state or not query_state:
        return None
    if not hmac.compare_digest(cookie_state, query_state):
        return None

    try:
        data = _login_state_serializer().loads(cookie_state, max_age=LOGIN_STATE_MAX_AGE)
    except Exception:
        return None

    return data if isinstance(data, dict) else None


def _validate_login_state(cookie_state: str | None, query_state: str | None) -> bool:
    """Validate the signed login state echoed back on the callback."""
    return _load_login_state(cookie_state, query_state) is not None


def _openid_nonce_issued_at(nonce: str) -> datetime | None:
    """Return the issue time an OpenID 2.0 response nonce starts with."""
    try:
        return datetime.strptime(nonce[:20], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _consume_openid_nonce(params: dict) -> bool:
    """Return True only once for each recent OpenID response nonce."""
    nonce = params.get("openid.response_nonce")
    if not nonce:
        return False
    issued_at = _openid_nonce_issued_at(nonce)
    if issued_at is None:
        return False

    now = datetime.now(timezone.utc)
    cutoff = now - OPENID_NONCE_MAX_AGE - OPENID_NONCE_CLOCK_SKEW
    if not cutoff <= issued_at <= now + OPENID_NONCE_CLOCK_SKEW:
        return False

    # Nonces issued before the cutoff are rejected above, so they no longer
    # need to be remembered.
    stale = [key for key, seen_issued_at in _used_openid_nonces.items() if seen_issued_at < cutoff]
    for key in stale:
        _used_openid_nonces.pop(key, None)

    if nonce in _used_openid_nonces:
        return False

    # Hard cap: reject if dict has grown too large (e.g. under sustained attack)
    if len(_used_openid_nonces) >= OPENID_NONCE_MAX_SIZE:
        logger.warning("OpenID nonce store at capacity (%d), rejecting", OPENID_NONCE_MAX_SIZE)
        return False

    _used_openid_nonces[nonce] = issued_at
    return True


def _login_return_url(state: str) -> str:
    """Return the callback URL Steam is asked to send a login back to."""
    return f"{settings.base_url}/auth/callback?{urlencode({'state': state})}"


def _asserted_steam_id(params: dict, state: str) -> Optional[str]:
    """Return the SteamID in a positive assertion issued for this login.

    Steam's check_authentication only proves that Steam signed a response, not
    which site it was issued to. Without these checks, a response produced by
    signing in to any other site that uses Steam login could be replayed here
    to sign in as that user (OpenID 2.0 section 11).
    """
    if params.get("openid.ns") != OPENID_NS or params.get("openid.mode") != "id_res":
        return None
    if params.get("openid.op_endpoint") != STEAM_OPENID_URL:
        return None

    signed = set((params.get("openid.signed") or "").split(","))
    if not OPENID_REQUIRED_SIGNED_FIELDS <= signed:
        return None

    return_to = urlsplit(params.get("openid.return_to") or "")
    expected = urlsplit(_login_return_url(state))
    if (
        (return_to.scheme, return_to.netloc.lower(), return_to.path)
        != (expected.scheme, expected.netloc.lower(), expected.path)
        or parse_qs(return_to.query, keep_blank_values=True) != {"state": [state]}
        or return_to.fragment
    ):
        return None

    claimed_id = params.get("openid.claimed_id") or ""
    if claimed_id != params.get("openid.identity"):
        return None
    match = STEAM_CLAIMED_ID_RE.fullmatch(claimed_id)
    return match.group(1) if match else None


def get_steam_login_url(return_url: str) -> str:
    """Generate Steam OpenID login URL."""
    params = {
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.mode": "checkid_setup",
        "openid.return_to": return_url,
        "openid.realm": settings.base_url,
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
    }
    return f"{STEAM_OPENID_URL}?{urlencode(params)}"


async def verify_steam_login(params: dict, state: str) -> Optional[str]:
    """Verify Steam OpenID response and extract Steam ID.

    Returns:
        Steam ID (64-bit) as string, or None if verification fails
    """
    steam_id = _asserted_steam_id(params, state)
    if steam_id is None:
        logger.warning("Steam OpenID assertion was not issued for this login")
        return None

    # Change mode to check_authentication
    validation_params = {
        key: value
        for key, value in params.items()
        if key.startswith("openid.")
    }
    validation_params["openid.mode"] = "check_authentication"

    response: httpx.Response | None = None
    for attempt in range(1, STEAM_OPENID_VERIFY_ATTEMPTS + 1):
        try:
            async with create_steam_async_client(timeout=STEAM_OPENID_TIMEOUT) as client:
                response = await client.post(STEAM_OPENID_URL, data=validation_params)
            break
        except (httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
            logger.warning(
                "Steam OpenID verification attempt %s/%s timed out: %r",
                attempt,
                STEAM_OPENID_VERIFY_ATTEMPTS,
                exc,
            )
        except httpx.NetworkError as exc:
            logger.warning(
                "Steam OpenID verification attempt %s/%s network error: %r",
                attempt,
                STEAM_OPENID_VERIFY_ATTEMPTS,
                exc,
            )

        if attempt < STEAM_OPENID_VERIFY_ATTEMPTS:
            await asyncio.sleep(0.75 * attempt)

    if response is None:
        logger.error(
            "Steam OpenID verification failed after %s attempts",
            STEAM_OPENID_VERIFY_ATTEMPTS,
        )
        return None

    if response.status_code != 200:
        logger.warning(
            "Steam verify response status=%s body=%s",
            response.status_code,
            response.text.strip(),
        )
        return None

    if "is_valid:true" not in response.text:
        logger.warning("Steam verify response: %s", response.text.strip())
        return None

    return steam_id


async def get_steam_player_info(steam_id: str) -> dict:
    """Fetch player info from Steam API.
    
    Returns:
        Dict with personaname, avatarfull, etc.
    """
    if not settings.steam_configured:
        return {
            "personaname": f"User {steam_id[-4:]}",
            "avatarfull": "",
        }
    
    url = f"{STEAM_API_URL}/ISteamUser/GetPlayerSummaries/v0002/"
    params = {
        "key": settings.steam_api_key,
        "steamids": steam_id,
    }
    
    async with create_steam_async_client(timeout=10.0) as client:
        response = await client.get(url, params=params)
        data = response.json()
    
    players = data.get("response", {}).get("players", [])
    if not players:
        return {
            "personaname": f"User {steam_id[-4:]}",
            "avatarfull": "",
        }
    
    return players[0]


@router.get("/login")
async def login(next: Optional[str] = None):
    """Redirect to Steam OpenID login."""
    state = _build_login_state(next)
    steam_url = get_steam_login_url(_login_return_url(state))
    redirect = RedirectResponse(url=steam_url)
    redirect.set_cookie(
        key=LOGIN_STATE_COOKIE,
        value=state,
        httponly=True,
        secure=settings.base_url.startswith("https"),
        max_age=LOGIN_STATE_MAX_AGE,
        samesite="lax",
    )
    return redirect


@router.get("/auth/callback")
async def auth_callback(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Handle Steam OpenID callback."""
    params = dict(request.query_params)

    cookie_state = request.cookies.get(LOGIN_STATE_COOKIE)
    query_state = params.get("state")
    state_payload = _load_login_state(cookie_state, query_state)
    if state_payload is None:
        logger.warning(
            "Login state validation failed: cookie_present=%s query_present=%s",
            cookie_state is not None,
            query_state is not None,
        )
        raise HTTPException(status_code=400, detail=t("errors.auth_failed"))
    next_url = _safe_login_next(state_payload.get("next"))

    steam_id = await verify_steam_login(params, query_state)
    if not steam_id:
        logger.warning("Steam OpenID verification failed")
        raise HTTPException(status_code=400, detail=t("errors.auth_failed"))
    if not _consume_openid_nonce(params):
        logger.warning("OpenID nonce replay detected")
        raise HTTPException(status_code=400, detail=t("errors.auth_failed"))

    logger.info("Steam login verified: steam_id=%s admin=%s", steam_id, steam_id in settings.admin_steam_id_list)
    
    # Get or create user
    result = await db.execute(
        select(User).where(User.steam_id == steam_id)
    )
    user = result.scalar_one_or_none()
    
    if user is None:
        # Fetch player info from Steam
        player_info = await get_steam_player_info(steam_id)

        # Check if this Steam ID should be admin
        is_admin = steam_id in settings.admin_steam_id_list

        user = User(
            steam_id=steam_id,
            display_name=player_info.get("personaname", f"User {steam_id[-4:]}"),
            avatar_url=player_info.get("avatarfull", ""),
            is_admin=is_admin,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
    elif user.deleted_at is not None:
        # Deleted account skeleton — don't restore data or create session
        return RedirectResponse(url="/", status_code=302)
    else:
        # Update last login and potentially refresh profile info
        player_info = await get_steam_player_info(steam_id)
        user.display_name = player_info.get("personaname", user.display_name)
        user.avatar_url = player_info.get("avatarfull", user.avatar_url)
        # Also update admin status in case config changed
        user.is_admin = steam_id in settings.admin_steam_id_list
        await db.commit()
    
    # Update Steam trust data if stale or missing
    try:
        from app.services.settings import get_steam_trust_settings
        from app.services.steam_trust import steam_trust_needs_refresh, update_user_steam_trust

        trust_settings = await get_steam_trust_settings(db)
        if steam_trust_needs_refresh(user, trust_settings):
            await update_user_steam_trust(user, player_info, db, trust_settings)
    except Exception:
        logger.warning("Failed to update Steam trust data for %s", user.steam_id, exc_info=True)

    # Set session cookie (signed + time-limited cookie approach)
    session_token = _session_serializer().dumps({"user_id": user.id, "steam_id": steam_id})
    
    redirect = RedirectResponse(url=next_url, status_code=302)
    redirect.set_cookie(
        key="session",
        value=session_token,
        httponly=True,
        secure=settings.base_url.startswith("https"),
        max_age=60 * 60 * 24 * 7,  # 7 days
        samesite="lax",
    )
    redirect.delete_cookie(LOGIN_STATE_COOKIE)
    return redirect


@router.post("/logout")
async def logout():
    """Clear session and redirect to home."""
    response = RedirectResponse(url="/", status_code=302)
    response.delete_cookie("session")
    response.delete_cookie(LOGIN_STATE_COOKIE)
    return response


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Optional[User]:
    """Get current user from session cookie.
    
    Returns None if not logged in (doesn't raise exception).
    """
    session_cookie = request.cookies.get("session")
    if not session_cookie:
        return None
    
    try:
        data = _session_serializer().loads(session_cookie, max_age=60 * 60 * 24 * 7)  # 7 days
        user_id = data.get("user_id")
        steam_id = data.get("steam_id")
    except Exception:
        return None

    if not user_id or not steam_id:
        return None

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    # SQLite gives a deleted account's ID to the next signup, so a session is
    # valid only for the Steam account it was issued to.
    if user is None or user.deleted_at is not None or user.steam_id != steam_id:
        return None

    # Admin status is configured via env (`ADMIN_STEAM_IDS`) and can change while a user
    # still has a valid session cookie. Sync it here so existing sessions/users start
    # working immediately without requiring an explicit logout/login cycle.
    desired_is_admin = user.steam_id in settings.admin_steam_id_list
    if user.is_admin != desired_is_admin:
        user.is_admin = desired_is_admin
        await db.commit()

    return user


def has_beta_access(user: Optional[User]) -> bool:
    """Return whether a user may use the site under the current beta settings."""
    if not settings.beta_mode:
        return True
    if user is None:
        return False
    return user.is_admin or user.steam_id in settings.beta_allowlist_steam_id_list


async def require_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Require authenticated user, raise 401 if not logged in."""
    user = await get_current_user(request, db)
    if user is None:
        raise HTTPException(status_code=401, detail=t("errors.not_authenticated"))
    if user.is_banned:
        raise HTTPException(status_code=403, detail=t("errors.account_banned"))
    if not has_beta_access(user):
        raise HTTPException(
            status_code=403,
            detail=t("home.beta_notice_discord" if settings.discord_url else "home.beta_notice"),
        )
    return user


async def require_user_allow_banned(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Require authenticated user, allow banned users through."""
    user = await get_current_user(request, db)
    if user is None:
        raise HTTPException(status_code=401, detail=t("errors.not_authenticated"))
    if not has_beta_access(user):
        raise HTTPException(
            status_code=403,
            detail=t("home.beta_notice_discord" if settings.discord_url else "home.beta_notice"),
        )
    return user


async def require_admin(
    user: User = Depends(require_user),
) -> User:
    """Require admin user."""
    if not user.is_admin:
        raise HTTPException(status_code=403, detail=t("errors.admin_required"))
    return user


@router.get("/api/account/export")
async def export_account_data(
    user: User = Depends(require_user_allow_banned),
    db: AsyncSession = Depends(get_db),
):
    """Export all personal data for the current user (GDPR Art. 20)."""
    from app.models.discord import DiscordLink
    from app.models.feedback import Feedback
    from app.models.reservation import Reservation
    from app.models.steam_trust_snapshot import SteamTrustSnapshot
    from app.models.upload_link import UploadLink

    discord_link = await db.scalar(
        select(DiscordLink).where(DiscordLink.user_id == user.id)
    )

    # Reservations with upload links
    result = await db.execute(
        select(Reservation)
        .where(Reservation.user_id == user.id)
        .options(selectinload(Reservation.upload_links))
        .order_by(Reservation.created_at.desc())
    )
    reservations = result.scalars().all()

    # Steam trust snapshots
    result = await db.execute(
        select(SteamTrustSnapshot)
        .where(SteamTrustSnapshot.user_id == user.id)
        .order_by(SteamTrustSnapshot.fetched_at.desc())
    )
    snapshots = result.scalars().all()

    # Feedback the user has written
    result = await db.execute(
        select(Feedback)
        .where(Feedback.user_id == user.id)
        .options(selectinload(Feedback.reservation))
        .order_by(Feedback.created_at.desc())
    )
    feedback = result.scalars().all()

    def fmt_dt(dt: datetime | None) -> str | None:
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()

    data = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "user": {
            "steam_id": user.steam_id,
            "display_name": user.display_name,
            "avatar_url": user.avatar_url,
            "is_banned": user.is_banned,
            "ban_reason": user.ban_reason,
            "reservation_count": user.reservation_count,
            "created_at": fmt_dt(user.created_at),
            "last_login_at": fmt_dt(user.last_login_at),
            "steam_account_created_at": fmt_dt(user.steam_account_created_at),
            "tf2_playtime_hours": user.tf2_playtime_hours,
            "owns_tf2": user.owns_tf2,
            "has_vac_ban": user.has_vac_ban,
            "profile_public": user.profile_public,
            "steam_data_updated_at": fmt_dt(user.steam_data_updated_at),
        },
        "reservations": [
            {
                "reservation_number": r.reservation_number,
                "location": r.location,
                "status": r.status.value,
                "runtime_kind": getattr(r.runtime_kind, "value", r.runtime_kind),
                "first_map": r.first_map,
                "starts_at": fmt_dt(r.starts_at),
                "ends_at": fmt_dt(r.ends_at),
                "started_at": fmt_dt(r.started_at),
                "created_at": fmt_dt(r.created_at),
                "upload_links": [
                    {
                        "type": link.type.value,
                        "url": link.url,
                        "created_at": fmt_dt(link.created_at),
                    }
                    for link in r.upload_links
                ],
            }
            for r in reservations
        ],
        "steam_trust_snapshots": [
            {
                "fetched_at": fmt_dt(s.fetched_at),
                "source": s.source,
                "steam_account_created_at": fmt_dt(s.steam_account_created_at),
                "tf2_playtime_hours": s.tf2_playtime_hours,
                "owns_tf2": s.owns_tf2,
                "has_vac_ban": s.has_vac_ban,
                "profile_public": s.profile_public,
            }
            for s in snapshots
        ],
        "feedback": [
            {
                "category": f.category,
                "message": f.message,
                "status": f.status,
                "created_at": fmt_dt(f.created_at),
                "reservation_number": f.reservation.reservation_number if f.reservation else None,
            }
            for f in feedback
        ],
        "discord_link": (
            {
                "discord_user_id": discord_link.discord_user_id,
                "discord_username": discord_link.discord_username,
                "created_at": fmt_dt(discord_link.created_at),
            }
            if discord_link is not None
            else None
        ),
    }
    export_filename = f"{_site_name_filename_prefix()}_data_{user.steam_id}.json"

    return JSONResponse(
        content=data,
        headers={
            "Content-Disposition": f'attachment; filename="{export_filename}"',
        },
    )


@router.delete("/api/account")
async def delete_account(
    user: User = Depends(require_user_allow_banned),
    db: AsyncSession = Depends(get_db),
):
    """Delete the current user's account.

    Banned users keep a skeleton record so the ban persists.
    """
    from app.models.discord import DiscordActionToken, DiscordBookingDraft, DiscordLink
    from app.models.feedback import Feedback
    from app.models.reservation import EndReason, Reservation, ReservationStatus
    from app.models.steam_trust_snapshot import SteamTrustSnapshot

    # End any active/provisioning reservations first
    active_statuses = (ReservationStatus.ACTIVE, ReservationStatus.PROVISIONING, ReservationStatus.PENDING)
    result = await db.execute(
        select(Reservation).where(
            Reservation.user_id == user.id,
            Reservation.status.in_(active_statuses),
        )
    )
    active_reservations = result.scalars().all()
    for reservation in active_reservations:
        reservation.status = ReservationStatus.ENDED
        reservation.ended_at = datetime.now(timezone.utc)
        reservation.end_reason = EndReason.ACCOUNT_DELETED
        try:
            from app.services.runtime import end_reservation_runtime
            await end_reservation_runtime(
                reservation,
                db,
                was_active=reservation.started_at is not None,
                had_started=reservation.started_at is not None,
            )
        except Exception:
            logger.warning("Failed to clean up runtime for reservation %s", reservation.id, exc_info=True)

        from app.services.timer import cancel_expiry_timer
        cancel_expiry_timer(reservation.id)

    # Delete steam trust snapshots
    from sqlalchemy import delete as sql_delete
    await db.execute(sql_delete(SteamTrustSnapshot).where(SteamTrustSnapshot.user_id == user.id))

    # Delete feedback (user-authored text)
    await db.execute(sql_delete(Feedback).where(Feedback.user_id == user.id))

    # Delete Discord links, pending drafts and action tokens on both deletion paths
    discord_link = await db.scalar(select(DiscordLink).where(DiscordLink.user_id == user.id))
    draft_discord_ids = set((await db.execute(
        select(DiscordBookingDraft.discord_user_id).where(DiscordBookingDraft.user_id == user.id)
    )).scalars().all())
    if discord_link is not None:
        draft_discord_ids.add(discord_link.discord_user_id)
    if draft_discord_ids:
        await db.execute(
            sql_delete(DiscordActionToken).where(
                DiscordActionToken.discord_user_id.in_(draft_discord_ids)
            )
        )
    await db.execute(sql_delete(DiscordBookingDraft).where(DiscordBookingDraft.user_id == user.id))
    await db.execute(sql_delete(DiscordLink).where(DiscordLink.user_id == user.id))

    # Anonymize reservations by severing the user link
    from sqlalchemy import update as sql_update
    await db.execute(
        sql_update(Reservation)
        .where(Reservation.user_id == user.id)
        .values(user_id=None, api_client_id=None, api_idempotency_digest=None, api_request_digest=None)
    )

    if user.is_banned:
        # Keep skeleton record so ban persists
        user.display_name = f"Deleted User {user.steam_id[-4:]}"
        user.avatar_url = ""
        user.api_key_hash = None
        user.api_key_hint = None
        user.steam_account_created_at = None
        user.tf2_playtime_hours = None
        user.owns_tf2 = None
        user.has_vac_ban = None
        user.profile_public = None
        user.steam_data_updated_at = None
        user.deleted_at = datetime.now(timezone.utc)
    else:
        await db.delete(user)

    await db.commit()

    # Clear session
    response = Response(status_code=200)
    response.delete_cookie("session")
    return response
