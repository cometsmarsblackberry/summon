"""Discord /summon HTTP interactions endpoint and account-linking/captcha web routes."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.i18n import t
from app.models.discord import (
    DiscordActionToken,
    DiscordBookingDraft,
    DiscordInteractionReceipt,
    DiscordLink,
)
from app.models.instance import EnabledLocation, GameMap
from app.models.reservation import Reservation, ReservationStatus
from app.models.user import User
from app.routers.auth import get_current_user, require_user_allow_banned
from app.services.booking import BookingError, BookingOptions, book_reservation, end_booking
from app.services.booking_views import as_utc
from app.services.catalog import get_cached_catalog
from app.services.competitive_configs import AUTO_CONFIG, is_selectable_config_name
from app.services.csrf import generate_csrf_token, verify_csrf_token
from app.services.discord_booking import (
    DRAFT_LIFETIME,
    check_discord_user_eligibility,
    create_link_action_token,
    discord_client_id,
    draft_request_identity,
    ephemeral_message,
    find_discord_booking_for_link,
    format_booking_error_message,
    format_connect_command_message,
    format_end_confirmation_message,
    format_link_prompt,
    format_preview_message,
    format_reservation_status_message,
    get_active_discord_link,
    hash_token,
    open_in_summon_url,
    purge_expired_discord_records,
    run_deferred_booking,
    spawn_background_task,
    unlink_discord_account,
)
from app.services.discord_client import DiscordAPIError, exchange_oauth_code, fetch_oauth_user
from app.services.discord_security import (
    DiscordRateLimiter,
    escape_discord_markdown,
    is_valid_snowflake,
    sanitize_discord_text,
    verify_discord_signature,
)
from app.services.mge_logs import mge_logs_configured
from app.services.reservation import get_user_active_reservation

logger = logging.getLogger(__name__)
router = APIRouter(tags=["discord"])
templates = Jinja2Templates(directory="templates")

# Discord interaction types
_INTERACTION_PING = 1
_INTERACTION_COMMAND = 2
_INTERACTION_COMPONENT = 3
_INTERACTION_AUTOCOMPLETE = 4

# Discord response types
_RESPONSE_PONG = 1
_RESPONSE_MESSAGE = 4
_RESPONSE_DEFERRED_MESSAGE = 5
_RESPONSE_UPDATE_MESSAGE = 7
_RESPONSE_AUTOCOMPLETE = 8

_MAX_INTERACTION_BODY_BYTES = 256 * 1024  # 256 KiB
_OAUTH_STATE_COOKIE = "discord_oauth_state"
_OAUTH_STATE_MAX_AGE = 600  # 10 minutes
_CONFIRM_TOKEN_MAX_AGE = 600
_CONSUMED_OAUTH_NONCES_MAX = 10_000
_consumed_oauth_nonces: OrderedDict[str, float] = OrderedDict()
_PURGE_INTERVAL_SECONDS = 60.0
_last_purge_at: float = 0.0

_rate_limiter = DiscordRateLimiter()
_TOKEN_PARAM_RE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
_DRAFT_BUTTON_RE = re.compile(r"^d:(bk|up|cx):([A-Za-z0-9_-]{16,32}):([1-9][0-9]{0,5})$")
_RESERVATION_BUTTON_RE = re.compile(r"^d:(rf|cn|en|ec|ek):([1-9][0-9]{0,18})$")
_OPEN_STATUSES = (
    ReservationStatus.PENDING,
    ReservationStatus.PROVISIONING,
    ReservationStatus.ACTIVE,
)


def reset_discord_runtime_state() -> None:
    """Clear in-memory rate-limit and OAuth replay state (used in tests)."""
    global _last_purge_at
    _rate_limiter.clear()
    _consumed_oauth_nonces.clear()
    _last_purge_at = 0.0


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes | None:
    """Read request body incrementally, returning None if it exceeds max_bytes."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _oauth_state_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt="discord-oauth-state")


def _link_confirm_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt="discord-link-confirm")


def _discord_callback_url() -> str:
    return f"{get_settings().base_url.rstrip('/')}/discord/link/callback"


def _mark_oauth_nonce_used(nonce: str) -> bool:
    import time

    now = time.time()
    cutoff = now - _OAUTH_STATE_MAX_AGE - 60
    while _consumed_oauth_nonces:
        oldest_key, oldest_ts = next(iter(_consumed_oauth_nonces.items()))
        if oldest_ts >= cutoff:
            break
        _consumed_oauth_nonces.popitem(last=False)
    if nonce in _consumed_oauth_nonces:
        return False
    if len(_consumed_oauth_nonces) >= _CONSUMED_OAUTH_NONCES_MAX:
        _consumed_oauth_nonces.popitem(last=False)
    _consumed_oauth_nonces[nonce] = now
    return True


def _require_discord_configured_for_web() -> None:
    settings = get_settings()
    if not settings.discord_booking_enabled:
        raise HTTPException(status_code=404, detail="Not found")
    if not settings.discord_booking_configured:
        raise HTTPException(status_code=503, detail="Discord booking is not configured")


def _extract_subcommand(data: dict) -> tuple[str | None, dict[str, object]]:
    options = data.get("options")
    if not isinstance(options, list) or not options:
        return None, {}
    sub = options[0]
    if not isinstance(sub, dict) or sub.get("type") != 1:
        return None, {}
    name = sub.get("name")
    if not isinstance(name, str):
        return None, {}
    values: dict[str, object] = {}
    for opt in sub.get("options") or []:
        if isinstance(opt, dict) and isinstance(opt.get("name"), str):
            values[opt["name"]] = opt.get("value")
    return name, values


def _extract_focused_option(data: dict) -> tuple[str | None, str]:
    options = data.get("options")
    if not isinstance(options, list) or not options:
        return None, ""
    sub = options[0]
    if not isinstance(sub, dict) or sub.get("type") != 1:
        return None, ""
    for opt in sub.get("options") or []:
        if isinstance(opt, dict) and opt.get("focused") is True:
            name = opt.get("name")
            value = opt.get("value")
            if isinstance(name, str):
                return name, str(value or "")[:64]
    return None, ""


async def _handle_autocomplete(data: dict, db: AsyncSession) -> JSONResponse:
    field_name, query = _extract_focused_option(data)
    query_lower = query.strip().lower()
    catalog = await get_cached_catalog(db)
    choices: list[dict[str, str]] = []

    if field_name == "location":
        for loc in catalog.locations:
            code = loc["code"]
            city = loc.get("city") or ""
            name = loc.get("name") or ""
            haystack = f"{code} {city} {name}".lower()
            if query_lower and query_lower not in haystack:
                continue
            status_hint = "available" if loc.get("reservable") else "full"
            label_base = f"{city} ({code})" if city else name or code
            label = sanitize_discord_text(f"{label_base} — {status_hint}", max_length=100)
            choices.append({"name": label, "value": code})
            if len(choices) >= 25:
                break
    elif field_name == "map":
        for item in catalog.maps:
            map_name = item["name"]
            display = item.get("display") or map_name
            haystack = f"{map_name} {display}".lower()
            if query_lower and query_lower not in haystack:
                continue
            label = sanitize_discord_text(
                f"{display} ({map_name})" if display.lower() != map_name.lower() else map_name,
                max_length=100,
            )
            choices.append({"name": label, "value": map_name})
            if len(choices) >= 25:
                break
    elif field_name == "config":
        for item in catalog.configs:
            cfg = item["config_file"]
            league = item.get("league") or ""
            fmt = item.get("format") or ""
            haystack = f"{cfg} {league} {fmt}".lower()
            if query_lower and query_lower not in haystack:
                continue
            if cfg == AUTO_CONFIG:
                label = "Auto (match map & team sizes)"
            else:
                suffix = f" ({league} {fmt})".strip() if league or fmt else ""
                label = sanitize_discord_text(f"{cfg} {suffix}".strip(), max_length=100)
            choices.append({"name": label, "value": cfg})
            if len(choices) >= 25:
                break

    return JSONResponse({"type": _RESPONSE_AUTOCOMPLETE, "data": {"choices": choices}})


def _msg_response(payload: dict, *, update_message: bool = False) -> JSONResponse:
    return JSONResponse({
        "type": _RESPONSE_UPDATE_MESSAGE if update_message else _RESPONSE_MESSAGE,
        "data": payload,
    })


async def _validate_book_options(
    raw_location: object,
    raw_map: object,
    raw_config: object,
    db: AsyncSession,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Revalidate canonical location, map, and config values against DB & agents."""
    location = str(raw_location or "").strip()
    map_name = str(raw_map or "").strip()
    config = str(raw_config or "").strip() or None

    loc_row = await db.scalar(
        select(EnabledLocation).where(
            EnabledLocation.code == location,
            EnabledLocation.enabled.is_(True),
        )
    )
    if loc_row is None:
        return None, None, None, "That location is not available. Choose an enabled location from the list."

    map_row = await db.scalar(
        select(GameMap.name).where(
            GameMap.name == map_name,
            GameMap.enabled.is_(True),
        )
    )
    if map_row is None:
        return None, None, None, "That map is not available. Choose an enabled map from the list."

    if config is not None and config != AUTO_CONFIG:
        if not is_selectable_config_name(config):
            return None, None, None, "That config name is not allowed."
        from app.routers.internal import competitive_configs

        reported = {
            cfg for agent in competitive_configs.values()
            for cfg in agent.get("exec_cfg_files") or []
        }
        if reported and config not in reported:
            return None, None, None, "That config is not currently available."

    return location, map_name, config, None


async def _handle_command(
    payload: dict,
    discord_user_id: str,
    guild_id: str,
    db: AsyncSession,
) -> JSONResponse:
    data = payload.get("data") or {}
    if data.get("name") != "summon":
        return _msg_response(ephemeral_message("Unknown command."))

    subcommand, options = _extract_subcommand(data)
    if subcommand == "link":
        existing_link, existing_user = await get_active_discord_link(discord_user_id, db)
        if existing_link is not None and existing_user is not None:
            return _msg_response(ephemeral_message(
                "This Discord account is already linked to a Summon account. "
                "To switch accounts, unlink it first from your Summon profile.",
                components=[{"type": 1, "components": [
                    {"type": 2, "style": 5, "url": f"{get_settings().base_url.rstrip('/')}/profile", "label": "Open profile"},
                ]}],
            ))
        token = await create_link_action_token(discord_user_id, guild_id, db)
        return _msg_response(format_link_prompt(token))

    link, user = await get_active_discord_link(discord_user_id, db)
    if link is None or user is None:
        token = await create_link_action_token(discord_user_id, guild_id, db)
        return _msg_response(format_link_prompt(token))

    eligible, reason = check_discord_user_eligibility(user)
    if not eligible:
        return _msg_response(ephemeral_message(reason))

    if subcommand == "book":
        existing_discord = await find_discord_booking_for_link(link, user, db)
        if existing_discord is not None:
            return _msg_response(await format_reservation_status_message(
                existing_discord, db, note="You already have an open Discord booking.",
            ))
        other_open = await get_user_active_reservation(user, db)
        if other_open is not None:
            return _msg_response(ephemeral_message(
                "Your Summon account already has an open reservation. Open Summon to manage it.",
                components=[{"type": 1, "components": [
                    {"type": 2, "style": 5, "url": open_in_summon_url(), "label": "Open in Summon"},
                ]}],
            ))

        location, map_name, config, error = await _validate_book_options(
            options.get("location"), options.get("map"), options.get("config"), db,
        )
        if error:
            return _msg_response(ephemeral_message(escape_discord_markdown(error, max_length=240)))

        now = datetime.now(timezone.utc)
        draft = DiscordBookingDraft(
            draft_id=secrets.token_urlsafe(16),
            link_id=link.link_id,
            user_id=user.id,
            discord_user_id=discord_user_id,
            guild_id=guild_id,
            location=location,
            first_map=map_name,
            config_file=config,
            uploads_enabled=True,
            revision=1,
            state="preview",
            expires_at=now + DRAFT_LIFETIME,
        )
        db.add(draft)
        await db.commit()
        await db.refresh(draft)
        return _msg_response(await format_preview_message(draft, db))

    if subcommand == "status":
        booking = await find_discord_booking_for_link(link, user, db, include_recent_terminal=True)
        if booking is not None:
            return _msg_response(await format_reservation_status_message(booking, db))
        other_open = await get_user_active_reservation(user, db)
        if other_open is not None:
            return _msg_response(ephemeral_message(
                "Your Summon account has an open reservation created outside Discord. "
                "Open Summon to view or manage it.",
                components=[{"type": 1, "components": [
                    {"type": 2, "style": 5, "url": open_in_summon_url(), "label": "Open in Summon"},
                ]}],
            ))
        return _msg_response(ephemeral_message(
            "You have no active Discord booking. Start one with `/summon book`."
        ))

    if subcommand == "end":
        booking = await find_discord_booking_for_link(link, user, db)
        if booking is None:
            other_open = await get_user_active_reservation(user, db)
            if other_open is not None:
                return _msg_response(ephemeral_message(
                    "Your open reservation was created outside Discord. Open Summon to end it.",
                    components=[{"type": 1, "components": [
                        {"type": 2, "style": 5, "url": open_in_summon_url(), "label": "Open in Summon"},
                    ]}],
                ))
            return _msg_response(ephemeral_message("You have no active Discord booking to end."))
        return _msg_response(await format_end_confirmation_message(booking, db))

    return _msg_response(ephemeral_message("Unknown `/summon` subcommand."))


async def _owned_discord_reservation(
    reservation_id: int,
    link: DiscordLink,
    user: User,
    db: AsyncSession,
) -> Reservation | None:
    cid = discord_client_id(link)
    return await db.scalar(
        select(Reservation).where(
            Reservation.id == reservation_id,
            Reservation.user_id == user.id,
            Reservation.api_client_id == cid,
        )
    )


async def _handle_component(
    payload: dict,
    discord_user_id: str,
    guild_id: str,
    db: AsyncSession,
) -> JSONResponse:
    data = payload.get("data") or {}
    custom_id = data.get("custom_id")
    if not isinstance(custom_id, str):
        return _msg_response(ephemeral_message("Invalid action."))

    link, user = await get_active_discord_link(discord_user_id, db)
    if link is None or user is None:
        token = await create_link_action_token(discord_user_id, guild_id, db)
        return _msg_response(format_link_prompt(token))

    eligible, reason = check_discord_user_eligibility(user)
    if not eligible:
        return _msg_response(ephemeral_message(reason))

    draft_match = _DRAFT_BUTTON_RE.fullmatch(custom_id)
    if draft_match:
        action, draft_id, raw_revision = draft_match.groups()
        revision = int(raw_revision)
        now = datetime.now(timezone.utc)

        if action == "bk":
            interaction_token = payload.get("token")
            if not isinstance(interaction_token, str) or not interaction_token:
                return _msg_response(ephemeral_message("Invalid interaction token."))
            # Quick ownership/state pre-check before deferring so cross-owner clicks fail fast
            draft = await db.scalar(
                select(DiscordBookingDraft).where(
                    DiscordBookingDraft.draft_id == draft_id,
                    DiscordBookingDraft.link_id == link.link_id,
                    DiscordBookingDraft.user_id == user.id,
                    DiscordBookingDraft.discord_user_id == discord_user_id,
                    DiscordBookingDraft.guild_id == guild_id,
                )
            )
            if draft is None:
                return _msg_response(ephemeral_message("This booking preview is not available."))
            if draft.revision != revision or draft.state != "preview":
                return _msg_response(ephemeral_message(
                    "This preview was updated or already submitted. Use the latest message or `/summon status`."
                ))
            if as_utc(draft.expires_at) <= now:
                return _msg_response(ephemeral_message(
                    "This booking preview expired. Run `/summon book` to start again."
                ))

            settings = get_settings()
            spawn_background_task(run_deferred_booking(
                draft_id=draft_id,
                revision=revision,
                discord_user_id=discord_user_id,
                guild_id=guild_id,
                application_id=settings.discord_application_id.strip(),
                interaction_token=interaction_token,
            ))
            return JSONResponse({
                "type": _RESPONSE_DEFERRED_MESSAGE,
                "data": {"flags": 64},
            })

        if action == "up":
            res = await db.execute(
                update(DiscordBookingDraft)
                .where(
                    DiscordBookingDraft.draft_id == draft_id,
                    DiscordBookingDraft.revision == revision,
                    DiscordBookingDraft.link_id == link.link_id,
                    DiscordBookingDraft.user_id == user.id,
                    DiscordBookingDraft.discord_user_id == discord_user_id,
                    DiscordBookingDraft.guild_id == guild_id,
                    DiscordBookingDraft.state == "preview",
                    DiscordBookingDraft.expires_at > now,
                )
                .values(
                    uploads_enabled=~DiscordBookingDraft.uploads_enabled,
                    revision=revision + 1,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            if res.rowcount == 0:
                return _msg_response(ephemeral_message(
                    "This preview expired or was already updated. Run `/summon book` to start again."
                ))
            updated = await db.scalar(
                select(DiscordBookingDraft).where(DiscordBookingDraft.draft_id == draft_id)
            )
            if updated is None:
                return _msg_response(ephemeral_message("This booking preview is not available."))
            return _msg_response(await format_preview_message(updated, db), update_message=True)

        if action == "cx":
            res = await db.execute(
                update(DiscordBookingDraft)
                .where(
                    DiscordBookingDraft.draft_id == draft_id,
                    DiscordBookingDraft.revision == revision,
                    DiscordBookingDraft.link_id == link.link_id,
                    DiscordBookingDraft.user_id == user.id,
                    DiscordBookingDraft.discord_user_id == discord_user_id,
                    DiscordBookingDraft.guild_id == guild_id,
                    DiscordBookingDraft.state == "preview",
                )
                .values(state="cancelled", updated_at=now)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            if res.rowcount == 0:
                return _msg_response(ephemeral_message(
                    "This preview is no longer active. Check `/summon status`."
                ))
            return _msg_response(
                ephemeral_message("Booking cancelled. No quota was used.", components=[]),
                update_message=True,
            )

    res_match = _RESERVATION_BUTTON_RE.fullmatch(custom_id)
    if res_match:
        action, raw_id = res_match.groups()
        reservation_id = int(raw_id)
        reservation = await _owned_discord_reservation(reservation_id, link, user, db)
        if reservation is None:
            return _msg_response(ephemeral_message("Reservation not found."))

        if action == "rf":
            return _msg_response(
                await format_reservation_status_message(reservation, db),
                update_message=True,
            )

        if action == "cn":
            return _msg_response(format_connect_command_message(reservation))

        if action == "en":
            if reservation.status not in _OPEN_STATUSES:
                return _msg_response(
                    await format_reservation_status_message(reservation, db),
                    update_message=True,
                )
            return _msg_response(await format_end_confirmation_message(reservation, db))

        if action == "ek":
            return _msg_response(
                await format_reservation_status_message(reservation, db),
                update_message=True,
            )

        if action == "ec":
            await end_booking(reservation, user, db, idempotent=True)
            return _msg_response(
                await format_reservation_status_message(reservation, db),
                update_message=True,
            )

    return _msg_response(ephemeral_message("This button is no longer valid."))


@router.post("/discord/interactions")
async def discord_interactions(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Receive and verify Discord HTTP interactions."""
    settings = get_settings()
    if not settings.discord_booking_enabled:
        return Response(status_code=404)
    if not settings.discord_booking_configured:
        return Response(status_code=503)

    # Read body with a hard ceiling to avoid oversized payload attacks.
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > _MAX_INTERACTION_BODY_BYTES:
                return Response(status_code=413)
        except ValueError:
            return Response(status_code=400)

    raw_body = await _read_bounded_body(request, _MAX_INTERACTION_BODY_BYTES)
    if raw_body is None:
        return Response(status_code=413)

    # Reject missing or duplicated signature headers.
    sig_headers = request.headers.getlist("x-signature-ed25519")
    ts_headers = request.headers.getlist("x-signature-timestamp")
    if len(sig_headers) != 1 or len(ts_headers) != 1:
        return Response(status_code=401)

    if not verify_discord_signature(
        raw_body,
        sig_headers[0],
        ts_headers[0],
        settings.discord_public_key.strip(),
    ):
        return Response(status_code=401)

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return Response(status_code=400)

    if not isinstance(payload, dict):
        return Response(status_code=400)

    # Verify application_id matches before answering even PING requests.
    app_id = payload.get("application_id")
    if not isinstance(app_id, str) or not hmac.compare_digest(app_id, settings.discord_application_id.strip()):
        return Response(status_code=401)

    interaction_type = payload.get("type")
    if interaction_type == _INTERACTION_PING:
        return JSONResponse({"type": _RESPONSE_PONG})

    # Reject DMs, bots, and unapproved guilds before persisting receipts.
    guild_id = payload.get("guild_id")
    member = payload.get("member")
    member_user = member.get("user") if isinstance(member, dict) else None
    discord_user_id = member_user.get("id") if isinstance(member_user, dict) else None
    if (
        not is_valid_snowflake(guild_id)
        or guild_id not in settings.discord_allowed_guild_id_set
        or not is_valid_snowflake(discord_user_id)
        or member_user.get("bot") is True
    ):
        return JSONResponse({"error": "guild_not_allowed"}, status_code=403)

    # Deduplicate signed deliveries by interaction ID.
    interaction_id = payload.get("id")
    if not is_valid_snowflake(interaction_id):
        return Response(status_code=400)

    db.add(DiscordInteractionReceipt(interaction_id=interaction_id))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return JSONResponse({"error": "duplicate_interaction"}, status_code=409)

    # Opportunistically purge expired drafts, tokens, and old receipts (throttled).
    global _last_purge_at
    if interaction_type != _INTERACTION_AUTOCOMPLETE:
        now_mono = time.monotonic()
        if now_mono - _last_purge_at >= _PURGE_INTERVAL_SECONDS:
            _last_purge_at = now_mono
            await purge_expired_discord_records(db)

    # Throttle repeated requests per user and per guild.
    if interaction_type == _INTERACTION_AUTOCOMPLETE:
        if (
            not _rate_limiter.allow(f"ac:u:{discord_user_id}", limit=30, window_seconds=10.0)
            or not _rate_limiter.allow(f"ac:g:{guild_id}", limit=120, window_seconds=10.0)
        ):
            return JSONResponse({"type": _RESPONSE_AUTOCOMPLETE, "data": {"choices": []}})
        return await _handle_autocomplete(payload.get("data") or {}, db)

    if (
        not _rate_limiter.allow(f"cmd:u:{discord_user_id}", limit=10, window_seconds=10.0)
        or not _rate_limiter.allow(f"cmd:g:{guild_id}", limit=60, window_seconds=10.0)
    ):
        return _msg_response(ephemeral_message("Slow down — please wait a few seconds and try again."))

    if interaction_type == _INTERACTION_COMMAND:
        return await _handle_command(payload, discord_user_id, guild_id, db)

    if interaction_type == _INTERACTION_COMPONENT:
        return await _handle_component(payload, discord_user_id, guild_id, db)

    return _msg_response(ephemeral_message("Unsupported interaction type."))


@router.get("/discord/link/start")
async def discord_link_start(
    request: Request,
    token: str = "",
    db: AsyncSession = Depends(get_db),
):
    """Begin Discord OAuth2 identify flow for a signed-in Summon user."""
    _require_discord_configured_for_web()
    if not _TOKEN_PARAM_RE.fullmatch(token):
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": await get_current_user(request, db), "heading": t("discord.link_invalid_title"), "message": t("discord.link_invalid_body")},
            status_code=400,
        )

    user = await get_current_user(request, db)
    if user is None:
        next_path = f"/discord/link/start?token={token}"
        return RedirectResponse(url=f"/login?{urlencode({'next': next_path})}", status_code=302)

    eligible, reason = check_discord_user_eligibility(user)
    if not eligible:
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_ineligible_title"), "message": reason},
            status_code=403,
        )

    now = datetime.now(timezone.utc)
    action_token = await db.scalar(
        select(DiscordActionToken).where(
            DiscordActionToken.token_hash == hash_token(token),
            DiscordActionToken.purpose == "link",
            DiscordActionToken.consumed_at.is_(None),
            DiscordActionToken.expires_at > now,
        )
    )
    if action_token is None:
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_invalid_title"), "message": t("discord.link_expired_body")},
            status_code=400,
        )

    conflict = await db.scalar(
        select(DiscordLink).where(
            (DiscordLink.user_id == user.id)
            | (DiscordLink.discord_user_id == action_token.discord_user_id)
        )
    )
    if conflict is not None:
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_conflict_title"), "message": t("discord.link_conflict_body")},
            status_code=409,
        )

    settings = get_settings()
    state = _oauth_state_serializer().dumps({
        "nonce": secrets.token_urlsafe(24),
        "uid": user.id,
        "sid": user.steam_id,
        "th": action_token.token_hash,
    })
    authorize_url = (
        f"{settings.discord_oauth_authorize_url.rstrip('/')}?"
        + urlencode({
            "client_id": settings.discord_application_id.strip(),
            "redirect_uri": _discord_callback_url(),
            "response_type": "code",
            "scope": "identify",
            "state": state,
        })
    )
    response = RedirectResponse(url=authorize_url, status_code=302)
    response.headers["Referrer-Policy"] = "no-referrer"
    response.set_cookie(
        key=_OAUTH_STATE_COOKIE,
        value=state,
        httponly=True,
        secure=settings.base_url.startswith("https"),
        max_age=_OAUTH_STATE_MAX_AGE,
        samesite="lax",
    )
    return response


@router.get("/discord/link/callback")
async def discord_link_callback(
    request: Request,
    code: str = "",
    state: str = "",
    db: AsyncSession = Depends(get_db),
):
    """Validate Discord OAuth2 callback and show explicit account confirmation."""
    _require_discord_configured_for_web()
    user = await get_current_user(request, db)
    if user is None:
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": None, "heading": t("discord.link_invalid_title"), "message": t("discord.link_login_required")},
            status_code=401,
        )

    cookie_state = request.cookies.get(_OAUTH_STATE_COOKIE)
    if not cookie_state or not state or not hmac.compare_digest(cookie_state, state):
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_invalid_title"), "message": t("discord.link_state_failed")},
            status_code=400,
        )

    try:
        state_data = _oauth_state_serializer().loads(cookie_state, max_age=_OAUTH_STATE_MAX_AGE)
    except (BadSignature, SignatureExpired, Exception):
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_invalid_title"), "message": t("discord.link_state_failed")},
            status_code=400,
        )

    if (
        not isinstance(state_data, dict)
        or state_data.get("uid") != user.id
        or not isinstance(state_data.get("sid"), str)
        or not hmac.compare_digest(state_data["sid"], user.steam_id)
        or not isinstance(state_data.get("nonce"), str)
        or not _mark_oauth_nonce_used(state_data["nonce"])
    ):
        response = templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_invalid_title"), "message": t("discord.link_state_failed")},
            status_code=400,
        )
        response.delete_cookie(_OAUTH_STATE_COOKIE)
        return response

    eligible, reason = check_discord_user_eligibility(user)
    if not eligible:
        response = templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_ineligible_title"), "message": reason},
            status_code=403,
        )
        response.delete_cookie(_OAUTH_STATE_COOKIE)
        return response

    token_hash = state_data.get("th")
    now = datetime.now(timezone.utc)
    action_token = await db.scalar(
        select(DiscordActionToken).where(
            DiscordActionToken.token_hash == token_hash,
            DiscordActionToken.purpose == "link",
            DiscordActionToken.consumed_at.is_(None),
            DiscordActionToken.expires_at > now,
        )
    )
    if action_token is None or not code:
        response = templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_invalid_title"), "message": t("discord.link_expired_body")},
            status_code=400,
        )
        response.delete_cookie(_OAUTH_STATE_COOKIE)
        return response

    try:
        token_payload = await exchange_oauth_code(code, _discord_callback_url())
        access_token = token_payload["access_token"]
        # Discard all OAuth tokens immediately after reading /users/@me.
        try:
            me = await fetch_oauth_user(access_token)
        finally:
            token_payload.clear()
            del access_token
    except DiscordAPIError:
        response = templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_failed_title"), "message": t("discord.link_oauth_failed")},
            status_code=502,
        )
        response.delete_cookie(_OAUTH_STATE_COOKIE)
        return response

    oauth_discord_id = me.get("id")
    if not is_valid_snowflake(oauth_discord_id) or not hmac.compare_digest(
        oauth_discord_id, action_token.discord_user_id
    ):
        response = templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_mismatch_title"), "message": t("discord.link_mismatch_body")},
            status_code=403,
        )
        response.delete_cookie(_OAUTH_STATE_COOKIE)
        return response

    discord_username = sanitize_discord_text(me.get("global_name") or me.get("username"), max_length=64) or oauth_discord_id
    confirm_token = _link_confirm_serializer().dumps({
        "uid": user.id,
        "sid": user.steam_id,
        "th": action_token.token_hash,
        "did": oauth_discord_id,
        "dun": discord_username,
    })
    response = templates.TemplateResponse(
        request,
        "discord_link.html",
        {
            "user": user,
            "discord_user_id": oauth_discord_id,
            "discord_username": discord_username,
            "confirm_token": confirm_token,
            "csrf_token": generate_csrf_token(user, "discord-link-confirm"),
        },
        headers={"Referrer-Policy": "no-referrer"},
    )
    response.delete_cookie(_OAUTH_STATE_COOKIE)
    return response


@router.post("/discord/link/confirm")
async def discord_link_confirm(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Persist the verified 1:1 link after explicit user confirmation."""
    _require_discord_configured_for_web()
    user = await get_current_user(request, db)
    if user is None:
        raise HTTPException(status_code=401, detail=t("errors.not_authenticated"))

    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    confirm_token = str(form.get("confirm_token") or "")
    if not verify_csrf_token(csrf_token, user, "discord-link-confirm", request):
        raise HTTPException(status_code=403, detail=t("discord.csrf_failed"))

    eligible, reason = check_discord_user_eligibility(user)
    if not eligible:
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_ineligible_title"), "message": reason},
            status_code=403,
        )

    try:
        data = _link_confirm_serializer().loads(confirm_token, max_age=_CONFIRM_TOKEN_MAX_AGE)
    except (BadSignature, SignatureExpired, Exception):
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_invalid_title"), "message": t("discord.link_expired_body")},
            status_code=400,
        )

    if (
        not isinstance(data, dict)
        or data.get("uid") != user.id
        or not isinstance(data.get("sid"), str)
        or not hmac.compare_digest(data["sid"], user.steam_id)
        or not is_valid_snowflake(data.get("did"))
        or not isinstance(data.get("th"), str)
    ):
        raise HTTPException(status_code=400, detail=t("discord.link_invalid_body"))

    now = datetime.now(timezone.utc)
    consumed = await db.execute(
        update(DiscordActionToken)
        .where(
            DiscordActionToken.token_hash == data["th"],
            DiscordActionToken.discord_user_id == data["did"],
            DiscordActionToken.purpose == "link",
            DiscordActionToken.consumed_at.is_(None),
            DiscordActionToken.expires_at > now,
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    if consumed.rowcount == 0:
        await db.rollback()
        await db.refresh(user)
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_invalid_title"), "message": t("discord.link_expired_body")},
            status_code=400,
        )

    link = DiscordLink(
        link_id=secrets.token_urlsafe(12)[:16],
        discord_user_id=data["did"],
        discord_username=sanitize_discord_text(data.get("dun"), max_length=64) or None,
        user_id=user.id,
    )
    db.add(link)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        await db.refresh(user)
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_conflict_title"), "message": t("discord.link_conflict_body")},
            status_code=409,
        )

    return templates.TemplateResponse(
        request, "discord_message.html",
        {
            "user": user,
            "heading": t("discord.link_success_title"),
            "message": t("discord.link_success_body"),
            "show_profile_link": True,
        },
    )


@router.get("/discord/captcha")
async def discord_captcha_page(
    request: Request,
    token: str = "",
    db: AsyncSession = Depends(get_db),
):
    """Render the hCaptcha completion page for a pending Discord booking draft.

    Opening this URL never creates a reservation.
    """
    _require_discord_configured_for_web()
    if not _TOKEN_PARAM_RE.fullmatch(token):
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": await get_current_user(request, db), "heading": t("discord.captcha_invalid_title"), "message": t("discord.captcha_invalid_body")},
            status_code=400,
        )

    user = await get_current_user(request, db)
    if user is None:
        next_path = f"/discord/captcha?token={token}"
        return RedirectResponse(url=f"/login?{urlencode({'next': next_path})}", status_code=302)

    eligible, reason = check_discord_user_eligibility(user)
    if not eligible:
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_ineligible_title"), "message": reason},
            status_code=403,
        )

    now = datetime.now(timezone.utc)
    draft = await db.scalar(
        select(DiscordBookingDraft).where(
            DiscordBookingDraft.captcha_token_hash == hash_token(token),
            DiscordBookingDraft.user_id == user.id,
        )
    )
    if draft is None or draft.state != "captcha_required" or as_utc(draft.expires_at) <= now:
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.captcha_invalid_title"), "message": t("discord.captcha_expired_body")},
            status_code=404 if draft is None else 400,
        )

    link = await db.scalar(select(DiscordLink).where(DiscordLink.link_id == draft.link_id, DiscordLink.user_id == user.id))
    if link is None:
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.captcha_invalid_title"), "message": t("discord.captcha_expired_body")},
            status_code=403,
        )

    loc = await db.get(EnabledLocation, draft.location)
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "discord_captcha.html",
        {
            "user": user,
            "token": token,
            "csrf_token": generate_csrf_token(user, "discord-captcha"),
            "location_label": (loc.city or loc.name) if loc else draft.location,
            "map_name": draft.first_map,
            "config_label": draft.config_file or "",
            "uploads_enabled": draft.uploads_enabled,
            "hcaptcha_site_key": settings.hcaptcha_site_key if settings.hcaptcha_configured else "",
            "error": None,
        },
        headers={"Referrer-Policy": "no-referrer"},
    )


@router.post("/discord/captcha")
async def discord_captcha_submit(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Complete a captcha-gated Discord booking draft via CSRF-protected POST."""
    _require_discord_configured_for_web()
    user = await get_current_user(request, db)
    if user is None:
        raise HTTPException(status_code=401, detail=t("errors.not_authenticated"))

    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    token = str(form.get("token") or "")
    captcha_response = str(form.get("h-captcha-response") or form.get("captcha_token") or "").strip()

    if not verify_csrf_token(csrf_token, user, "discord-captcha", request):
        raise HTTPException(status_code=403, detail=t("discord.csrf_failed"))
    if not _TOKEN_PARAM_RE.fullmatch(token):
        raise HTTPException(status_code=400, detail=t("discord.captcha_invalid_body"))

    eligible, reason = check_discord_user_eligibility(user)
    if not eligible:
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.link_ineligible_title"), "message": reason},
            status_code=403,
        )

    now = datetime.now(timezone.utc)
    token_hash = hash_token(token)
    draft = await db.scalar(
        select(DiscordBookingDraft).where(
            DiscordBookingDraft.captcha_token_hash == token_hash,
            DiscordBookingDraft.user_id == user.id,
        )
    )
    if draft is None or as_utc(draft.expires_at) <= now:
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.captcha_invalid_title"), "message": t("discord.captcha_expired_body")},
            status_code=404 if draft is None else 400,
        )

    if draft.reservation_id is not None:
        return RedirectResponse(url=f"/reservations/{draft.reservation_id}", status_code=303)

    claim = await db.execute(
        update(DiscordBookingDraft)
        .where(
            DiscordBookingDraft.id == draft.id,
            DiscordBookingDraft.user_id == user.id,
            DiscordBookingDraft.state == "captcha_required",
            DiscordBookingDraft.expires_at > now,
        )
        .values(state="claiming", updated_at=now)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    if claim.rowcount == 0:
        await db.refresh(draft)
        if draft.reservation_id is not None:
            return RedirectResponse(url=f"/reservations/{draft.reservation_id}", status_code=303)
        raise HTTPException(status_code=409, detail=t("discord.captcha_expired_body"))

    link = await db.scalar(select(DiscordLink).where(DiscordLink.link_id == draft.link_id, DiscordLink.user_id == user.id))
    if link is None:
        await db.execute(
            update(DiscordBookingDraft)
            .where(DiscordBookingDraft.id == draft.id)
            .values(state="failed", captcha_token_hash=None, updated_at=datetime.now(timezone.utc))
        )
        await db.commit()
        raise HTTPException(status_code=403, detail=t("discord.captcha_expired_body"))

    identity = draft_request_identity(draft, link)
    options = BookingOptions(
        first_map=draft.first_map,
        config_file=draft.config_file,
        enable_direct_connect=False,
        enable_logs_tf_upload=draft.uploads_enabled,
        enable_demos_tf_upload=draft.uploads_enabled,
        enable_mge_logs_upload=draft.uploads_enabled and mge_logs_configured(),
    )
    try:
        reservation = await book_reservation(
            options,
            [draft.location],
            user,
            db,
            background_tasks,
            identity=identity,
            captcha_token=captcha_response or None,
        )
    except BookingError as exc:
        if exc.code in ("captcha_required", "captcha_failed"):
            await db.execute(
                update(DiscordBookingDraft)
                .where(DiscordBookingDraft.id == draft.id)
                .values(state="captcha_required", updated_at=datetime.now(timezone.utc))
            )
            await db.commit()
            loc = await db.get(EnabledLocation, draft.location)
            settings = get_settings()
            return templates.TemplateResponse(
                request,
                "discord_captcha.html",
                {
                    "user": user,
                    "token": token,
                    "csrf_token": generate_csrf_token(user, "discord-captcha"),
                    "location_label": (loc.city or loc.name) if loc else draft.location,
                    "map_name": draft.first_map,
                    "config_label": draft.config_file or "",
                    "uploads_enabled": draft.uploads_enabled,
                    "hcaptcha_site_key": settings.hcaptcha_site_key if settings.hcaptcha_configured else "",
                    "error": str(exc),
                },
                status_code=400 if exc.code == "captcha_failed" else 428,
            )
        await db.execute(
            update(DiscordBookingDraft)
            .where(DiscordBookingDraft.id == draft.id)
            .values(state="failed", captcha_token_hash=None, updated_at=datetime.now(timezone.utc))
        )
        await db.commit()
        return templates.TemplateResponse(
            request, "discord_message.html",
            {"user": user, "heading": t("discord.captcha_failed_title"), "message": str(exc)},
            status_code=exc.status,
        )

    await db.execute(
        update(DiscordBookingDraft)
        .where(DiscordBookingDraft.id == draft.id)
        .values(
            state="booked",
            reservation_id=reservation.id,
            captcha_token_hash=None,
            updated_at=datetime.now(timezone.utc),
        )
    )
    await db.commit()
    return RedirectResponse(url=f"/reservations/{reservation.id}", status_code=303)


@router.get("/discord/reservations/{reservation_id}")
async def discord_open_reservation(
    reservation_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Resume through Steam login and land on /reservations/{id}."""
    if reservation_id <= 0 or reservation_id >= 2**63:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))
    target = f"/reservations/{reservation_id}"
    user = await get_current_user(request, db)
    if user is None:
        return RedirectResponse(url=f"/login?{urlencode({'next': target})}", status_code=302)
    return RedirectResponse(url=target, status_code=302)


@router.post("/discord/unlink")
async def discord_unlink(
    request: Request,
    user: User = Depends(require_user_allow_banned),
    db: AsyncSession = Depends(get_db),
):
    """Unlink Discord from the user's Summon account even when booking is disabled."""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Invalid JSON") from None
        csrf_token = str((body or {}).get("csrf_token") or "") if isinstance(body, dict) else ""
        wants_json = True
    else:
        form = await request.form()
        csrf_token = str(form.get("csrf_token") or "")
        wants_json = False

    if not verify_csrf_token(csrf_token, user, "discord-unlink", request):
        raise HTTPException(status_code=403, detail=t("discord.csrf_failed"))

    unlinked = await unlink_discord_account(user, db)
    if wants_json:
        return JSONResponse({"unlinked": unlinked})
    return RedirectResponse(url="/profile", status_code=303)
