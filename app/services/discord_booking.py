"""Core Discord booking lifecycle, message formatting, and background tasks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTasks

from app.config import get_settings
from app.database import async_session_maker
from app.models.discord import (
    DiscordActionToken,
    DiscordBookingDraft,
    DiscordInteractionReceipt,
    DiscordLink,
)
from app.models.instance import EnabledLocation, GameMap
from app.models.reservation import Reservation, ReservationStatus
from app.models.user import User
from app.routers.auth import has_beta_access
from app.services.booking import BookingError, BookingOptions, RequestIdentity, book_reservation
from app.services.booking_views import as_utc, get_safe_sdr_join_details, is_safe_console_password
from app.services.competitive_configs import AUTO_CONFIG
from app.services.discord_client import edit_interaction_response
from app.services.discord_security import (
    ALLOWED_MENTIONS_NONE,
    discord_timestamp,
    escape_discord_markdown,
)
from app.services.end_reasons import public_end_reason
from app.services.failure_messages import public_failure_reason
from app.services.mge_logs import mge_logs_configured
from app.services.reservation import get_user_active_reservation
from app.services.settings import get_reservation_settings

logger = logging.getLogger(__name__)

EPHEMERAL_FLAG = 64
DRAFT_LIFETIME = timedelta(minutes=10)
LINK_TOKEN_LIFETIME = timedelta(minutes=10)
RECEIPT_RETENTION = timedelta(hours=1)
RECENT_TERMINAL_WINDOW = timedelta(hours=1)
STATUS_POLL_INTERVAL_SECONDS = 3.0
STATUS_POLL_MAX_SECONDS = 13 * 60 + 30  # Stop before Discord's 15-minute token expiry

_OPEN_STATUSES = (
    ReservationStatus.PENDING,
    ReservationStatus.PROVISIONING,
    ReservationStatus.ACTIVE,
)
_background_tasks: set[asyncio.Task] = set()


def spawn_background_task(coro) -> asyncio.Task:
    """Track an asyncio task so shutdown cancels it cleanly."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def cancel_background_tasks() -> None:
    """Cancel and await all tracked Discord background tasks."""
    tasks = list(_background_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def discord_client_id(link: DiscordLink) -> str:
    """Return the reservation api_client_id for a Discord link (<= 64 chars)."""
    app_id = get_settings().discord_application_id.strip()
    client_id = f"discord:{app_id}:{link.link_id}"
    if len(client_id) > 64:
        raise ValueError("Discord client_id exceeds 64 characters")
    return client_id


def draft_request_identity(draft: DiscordBookingDraft, link: DiscordLink) -> RequestIdentity:
    """Bind all retries of a confirmed draft revision to one RequestIdentity."""
    canonical = json.dumps(
        {
            "location": draft.location,
            "first_map": draft.first_map,
            "config_file": draft.config_file,
            "uploads_enabled": bool(draft.uploads_enabled),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    key_material = f"draft:{draft.draft_id}:r{draft.revision}"
    return RequestIdentity(
        client_id=discord_client_id(link),
        key_digest=hash_token(key_material),
        request_digest=hash_token(canonical),
    )


def check_discord_user_eligibility(user: User | None) -> tuple[bool, str]:
    """Recheck account status, ban, non-admin pilot rule, and beta access."""
    settings = get_settings()
    if user is None or user.deleted_at is not None:
        return False, "Your linked Summon account is no longer available. Link again with `/summon link`."
    if user.is_banned:
        return False, "Your Summon account is banned from creating or managing reservations through Discord."
    if user.is_admin or user.steam_id in settings.admin_steam_id_list:
        return False, "Admin accounts cannot use Discord booking during the pilot. Please use the website."
    if not has_beta_access(user):
        return False, "Your Summon account does not currently have beta access."
    return True, ""


async def get_active_discord_link(
    discord_user_id: str,
    db: AsyncSession,
) -> tuple[DiscordLink | None, User | None]:
    """Return the verified (link, user) pair for a Discord user, or (None, None)."""
    link = await db.scalar(
        select(DiscordLink).where(DiscordLink.discord_user_id == discord_user_id)
    )
    if link is None:
        return None, None
    user = await db.get(User, link.user_id)
    if user is None or user.deleted_at is not None:
        return None, None
    return link, user


async def create_link_action_token(
    discord_user_id: str,
    guild_id: str,
    db: AsyncSession,
    *,
    purpose: str = "link",
) -> str:
    """Create a short-lived single-use browser token and return the raw URL token."""
    raw = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    db.add(DiscordActionToken(
        token_hash=hash_token(raw),
        discord_user_id=discord_user_id,
        guild_id=guild_id,
        purpose=purpose,
        expires_at=now + LINK_TOKEN_LIFETIME,
    ))
    await db.commit()
    return raw


async def purge_expired_discord_records(db: AsyncSession) -> None:
    """Delete expired drafts, expired action tokens, and old interaction receipts."""
    now = datetime.now(timezone.utc)
    await db.execute(delete(DiscordBookingDraft).where(DiscordBookingDraft.expires_at <= now))
    await db.execute(delete(DiscordActionToken).where(DiscordActionToken.expires_at <= now))
    await db.execute(
        delete(DiscordInteractionReceipt).where(
            DiscordInteractionReceipt.created_at <= now - RECEIPT_RETENTION
        )
    )
    await db.commit()


async def unlink_discord_account(user: User, db: AsyncSession) -> bool:
    """Revoke a user's Discord link, pending action tokens, and active drafts.

    Existing reservations remain intact and manageable on the website.
    """
    link = await db.scalar(select(DiscordLink).where(DiscordLink.user_id == user.id))
    discord_ids: set[str] = set((await db.execute(
        select(DiscordBookingDraft.discord_user_id).where(DiscordBookingDraft.user_id == user.id)
    )).scalars().all())
    if link is not None:
        discord_ids.add(link.discord_user_id)

    if discord_ids:
        await db.execute(
            delete(DiscordActionToken).where(
                DiscordActionToken.discord_user_id.in_(discord_ids)
            )
        )
    await db.execute(
        delete(DiscordBookingDraft).where(DiscordBookingDraft.user_id == user.id)
    )
    deleted_link = False
    if link is not None:
        await db.delete(link)
        deleted_link = True
    await db.commit()
    return deleted_link


async def find_discord_booking_for_link(
    link: DiscordLink,
    user: User,
    db: AsyncSession,
    *,
    include_recent_terminal: bool = False,
) -> Reservation | None:
    """Find this link's open Discord reservation (or a recent terminal one)."""
    cid = discord_client_id(link)
    open_res = await db.scalar(
        select(Reservation)
        .where(
            Reservation.user_id == user.id,
            Reservation.api_client_id == cid,
            Reservation.status.in_(_OPEN_STATUSES),
        )
        .order_by(Reservation.created_at.desc())
        .limit(1)
    )
    if open_res is not None or not include_recent_terminal:
        return open_res

    cutoff = datetime.now(timezone.utc) - RECENT_TERMINAL_WINDOW
    return await db.scalar(
        select(Reservation)
        .where(
            Reservation.user_id == user.id,
            Reservation.api_client_id == cid,
            Reservation.status.in_((
                ReservationStatus.ENDED,
                ReservationStatus.FAILED,
                ReservationStatus.CANCELLED,
                ReservationStatus.NO_SHOW,
            )),
            Reservation.created_at >= cutoff,
        )
        .order_by(Reservation.created_at.desc())
        .limit(1)
    )


async def get_location_label(code: str, db: AsyncSession) -> str:
    loc = await db.get(EnabledLocation, code)
    raw = (loc.city or loc.name) if loc else code
    return escape_discord_markdown(raw, max_length=64)


async def get_map_label(map_name: str, db: AsyncSession) -> str:
    game_map = await db.scalar(select(GameMap).where(GameMap.name == map_name))
    raw = game_map.display_name if game_map and game_map.display_name else map_name
    return escape_discord_markdown(raw, max_length=64)


def summon_base_url() -> str:
    return get_settings().base_url.rstrip("/")


def open_in_summon_url(reservation_id: int | None = None) -> str:
    if reservation_id is not None:
        return f"{summon_base_url()}/discord/reservations/{reservation_id}"
    return f"{summon_base_url()}/"


def _button_row(*buttons: dict) -> list[dict]:
    return [{"type": 1, "components": list(buttons)}]


def _action_button(custom_id: str, label: str, style: int = 2) -> dict:
    return {"type": 2, "style": style, "custom_id": custom_id, "label": label}


def _link_button(url: str, label: str) -> dict:
    return {"type": 2, "style": 5, "url": url, "label": label}


def ephemeral_message(content: str, components: list[dict] | None = None) -> dict:
    data: dict = {
        "content": content,
        "flags": EPHEMERAL_FLAG,
        "allowed_mentions": ALLOWED_MENTIONS_NONE,
    }
    if components is not None:
        data["components"] = components
    else:
        data["components"] = []
    return data


def format_link_prompt(token: str) -> dict:
    url = f"{summon_base_url()}/discord/link/start?{urlencode({'token': token})}"
    return ephemeral_message(
        "**Link your Summon account**\n"
        "Open Summon to sign in with Steam and authorize this Discord account. "
        "After linking, run your command again. You can unlink anytime from your Summon profile.",
        components=_button_row(_link_button(url, "Link account")),
    )


async def format_preview_message(draft: DiscordBookingDraft, db: AsyncSession) -> dict:
    res_settings = await get_reservation_settings(db)
    loc_label = await get_location_label(draft.location, db)
    map_label = await get_map_label(draft.first_map, db)

    if draft.config_file == AUTO_CONFIG:
        config_line = "Automatic config"
    elif draft.config_file:
        config_line = f"Config: {escape_discord_markdown(draft.config_file, max_length=64)}"
    else:
        config_line = "No config on startup"

    targets = "logs.tf, demos.tf and MGE logs" if mge_logs_configured() else "logs.tf and demos.tf"
    upload_line = f"Uploads enabled for {targets}" if draft.uploads_enabled else "Uploads disabled"
    toggle_label = "Turn off uploads" if draft.uploads_enabled else "Turn on uploads"
    expires_unix = int(as_utc(draft.expires_at).timestamp())

    content = (
        f"**{loc_label} · {map_label}**\n"
        f"Start now · Up to {res_settings['max_duration_hours']} hours · "
        f"Ends after {res_settings['auto_end_minutes']} minutes empty\n"
        f"{config_line} · Discord shows Steam Datagram Relay (SDR) addresses only\n"
        f"{upload_line}\n"
        f"Preview expires {discord_timestamp(expires_unix, 'R')}."
    )
    suffix = f"{draft.draft_id}:{draft.revision}"
    return ephemeral_message(
        content,
        components=_button_row(
            _action_button(f"d:bk:{suffix}", "Book server", style=3),
            _action_button(f"d:up:{suffix}", toggle_label, style=2),
            _action_button(f"d:cx:{suffix}", "Cancel", style=2),
        ),
    )


async def format_reservation_status_message(
    reservation: Reservation,
    db: AsyncSession,
    *,
    note: str | None = None,
) -> dict:
    loc_label = await get_location_label(reservation.location, db)
    map_label = await get_map_label(reservation.current_map or reservation.first_map, db)
    summon_url = open_in_summon_url(reservation.id)
    prefix = f"{note}\n" if note else ""

    if reservation.status in (ReservationStatus.PENDING, ReservationStatus.PROVISIONING):
        content = (
            f"{prefix}**#{reservation.reservation_number} · Starting in {loc_label}**\n"
            f"Map: {map_label}\n"
            "You can close this message and return with `/summon status`."
        )
        return ephemeral_message(
            content,
            components=_button_row(
                _action_button(f"d:rf:{reservation.id}", "Refresh", style=2),
                _link_button(summon_url, "Open in Summon"),
                _action_button(f"d:en:{reservation.id}", "Cancel start", style=4),
            ),
        )

    if reservation.status == ReservationStatus.ACTIVE:
        ends_unix = int(as_utc(reservation.ends_at).timestamp())
        join = get_safe_sdr_join_details(reservation)
        if join is None:
            content = (
                f"{prefix}**#{reservation.reservation_number} · Running in {loc_label}**\n"
                f"Map: {map_label} · Ends {discord_timestamp(ends_unix, 't')}\n"
                "Your server is running. Open Summon for connection options."
            )
            return ephemeral_message(
                content,
                components=_button_row(
                    _action_button(f"d:rf:{reservation.id}", "Refresh", style=2),
                    _link_button(summon_url, "Open in Summon"),
                    _action_button(f"d:en:{reservation.id}", "End server", style=4),
                ),
            )
        content = (
            f"{prefix}**#{reservation.reservation_number} · Ready · {loc_label}**\n"
            f"Map: {map_label} · Ends at {discord_timestamp(ends_unix, 't')} your time. "
            "Share the player command only with people joining the game."
        )
        return ephemeral_message(
            content,
            components=_button_row(
                _action_button(f"d:cn:{reservation.id}", "Show connect command", style=1),
                _link_button(summon_url, "Open in Summon"),
                _action_button(f"d:en:{reservation.id}", "End server", style=4),
            ),
        )

    if reservation.status == ReservationStatus.FAILED:
        reason = public_failure_reason(reservation.status, reservation.provision_attempts)
        safe_reason = escape_discord_markdown(reason or "Provisioning failed.", max_length=240)
        return ephemeral_message(
            f"{prefix}**#{reservation.reservation_number} · Failed · {loc_label}**\n{safe_reason}",
            components=_button_row(_link_button(summon_url, "Open in Summon")),
        )

    res_settings = await get_reservation_settings(db)
    reason = public_end_reason(reservation, res_settings["auto_end_minutes"])
    safe_reason = escape_discord_markdown(reason or "This reservation has ended.", max_length=240)
    return ephemeral_message(
        f"{prefix}**#{reservation.reservation_number} · Ended · {loc_label}**\n{safe_reason}",
        components=_button_row(_link_button(summon_url, "Open in Summon")),
    )


async def format_end_confirmation_message(reservation: Reservation, db: AsyncSession) -> dict:
    loc_label = await get_location_label(reservation.location, db)
    map_label = await get_map_label(reservation.current_map or reservation.first_map, db)
    action_word = (
        "Cancel start for"
        if reservation.status in (ReservationStatus.PENDING, ReservationStatus.PROVISIONING)
        else "End"
    )
    confirm_label = (
        "Confirm cancel"
        if reservation.status in (ReservationStatus.PENDING, ReservationStatus.PROVISIONING)
        else "Confirm end"
    )
    return ephemeral_message(
        f"**{action_word} #{reservation.reservation_number}?**\n"
        f"{loc_label} · {map_label}\n"
        "This stops the reservation and releases the server.",
        components=_button_row(
            _action_button(f"d:ec:{reservation.id}", confirm_label, style=4),
            _action_button(f"d:ek:{reservation.id}", "Keep server", style=2),
        ),
    )


def format_connect_command_message(reservation: Reservation) -> dict:
    join = get_safe_sdr_join_details(reservation)
    summon_url = open_in_summon_url(reservation.id)
    if join is None:
        return ephemeral_message(
            "Your server is running. Open Summon for connection options.",
            components=_button_row(_link_button(summon_url, "Open in Summon")),
        )
    if not is_safe_console_password(join.password):
        return ephemeral_message(
            "This server's password cannot be safely formatted as a TF2 console command. "
            "Open Summon to copy the connection details.",
            components=_button_row(_link_button(summon_url, "Open in Summon")),
        )
    command = f"connect {join.address}:{join.port}; password {join.password}"
    return ephemeral_message(
        f"**#{reservation.reservation_number} connect command**\n"
        f"```\n{command}\n```\n"
        "Anyone with this password can join or spectate without delay. "
        "Share it only with people joining the game.",
        components=_button_row(_link_button(summon_url, "Open in Summon")),
    )


def format_captcha_required_message(captcha_token: str) -> dict:
    url = f"{summon_base_url()}/discord/captcha?{urlencode({'token': captcha_token})}"
    return ephemeral_message(
        "**Additional verification required**\n"
        "Complete the check on Summon to confirm this booking. "
        "No slot is held while waiting. You can also check back with `/summon status`.",
        components=_button_row(_link_button(url, "Finish on Summon")),
    )


def format_booking_error_message(exc: BookingError) -> dict:
    if exc.code == "existing_reservation":
        return ephemeral_message(
            "Your Summon account already has an open reservation. "
            "Open Summon to manage it.",
            components=_button_row(_link_button(open_in_summon_url(), "Open in Summon")),
        )
    if exc.code == "location_capacity":
        return ephemeral_message(
            "That location is currently full. Run `/summon book` to pick another location and confirm.",
        )
    if exc.code in ("rate_limited", "circuit_breaker"):
        retry_hint = ""
        if exc.headers and exc.headers.get("Retry-After"):
            try:
                secs = max(1, int(exc.headers["Retry-After"]))
                retry_unix = int(datetime.now(timezone.utc).timestamp()) + secs
                retry_hint = f" Try again around {discord_timestamp(retry_unix, 'R')}."
            except ValueError:
                pass
        safe_msg = escape_discord_markdown(str(exc), max_length=240)
        return ephemeral_message(f"{safe_msg}{retry_hint}")
    safe_msg = escape_discord_markdown(str(exc), max_length=280)
    return ephemeral_message(safe_msg)


async def dispatch_background_tasks(background_tasks: BackgroundTasks) -> None:
    """Explicitly run queued Starlette background tasks once as tracked tasks."""
    tasks = list(background_tasks.tasks)
    background_tasks.tasks.clear()
    for task in tasks:
        spawn_background_task(task())


async def _poll_reservation_updates(
    reservation_id: int,
    application_id: str,
    interaction_token: str,
) -> None:
    """Watch reservation progress in the DB and edit the ephemeral reply until settled."""
    deadline = asyncio.get_running_loop().time() + STATUS_POLL_MAX_SECONDS
    last_signature: tuple | None = None

    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(STATUS_POLL_INTERVAL_SECONDS, remaining))

        async with async_session_maker() as db:
            reservation = await db.get(Reservation, reservation_id)
            if reservation is None:
                return
            has_sdr = get_safe_sdr_join_details(reservation) is not None
            sig = (reservation.status, has_sdr, reservation.current_map, reservation.end_reason)
            if sig != last_signature:
                last_signature = sig
                payload = await format_reservation_status_message(reservation, db)
                await edit_interaction_response(application_id, interaction_token, payload)
            if reservation.status not in (
                ReservationStatus.PENDING,
                ReservationStatus.PROVISIONING,
            ):
                return


async def run_deferred_booking(
    *,
    draft_id: str,
    revision: int,
    discord_user_id: str,
    guild_id: str,
    application_id: str,
    interaction_token: str,
) -> None:
    """Claim a confirmed draft, book via the shared service, and update Discord."""
    background_tasks = BackgroundTasks()
    reservation_id: int | None = None

    try:
        async with async_session_maker() as db:
            link, user = await get_active_discord_link(discord_user_id, db)
            if link is None or user is None:
                raw_token = await create_link_action_token(discord_user_id, guild_id, db)
                await edit_interaction_response(
                    application_id, interaction_token, format_link_prompt(raw_token),
                )
                return

            eligible, reason = check_discord_user_eligibility(user)
            if not eligible:
                await edit_interaction_response(
                    application_id, interaction_token, ephemeral_message(reason),
                )
                return

            now = datetime.now(timezone.utc)
            claim = await db.execute(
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
                .values(state="claiming", updated_at=now)
                .execution_options(synchronize_session=False)
            )
            await db.commit()

            draft = await db.scalar(
                select(DiscordBookingDraft).where(DiscordBookingDraft.draft_id == draft_id)
            )
            if draft is None or draft.link_id != link.link_id or draft.user_id != user.id or draft.guild_id != guild_id:
                await edit_interaction_response(
                    application_id, interaction_token,
                    ephemeral_message("This booking preview is no longer available."),
                )
                return

            if claim.rowcount == 0:
                if draft.reservation_id is not None:
                    res = await db.get(Reservation, draft.reservation_id)
                    if res is not None and res.user_id == user.id and res.api_client_id == discord_client_id(link):
                        payload = await format_reservation_status_message(res, db)
                        await edit_interaction_response(application_id, interaction_token, payload)
                        return
                if draft.state == "captcha_required" and as_utc(draft.expires_at) > now:
                    await edit_interaction_response(
                        application_id, interaction_token,
                        ephemeral_message(
                            "Complete the verification check on Summon to confirm this booking. "
                            "You can check progress with `/summon status`."
                        ),
                    )
                    return
                if as_utc(draft.expires_at) <= now:
                    await edit_interaction_response(
                        application_id, interaction_token,
                        ephemeral_message("This booking preview expired. Run `/summon book` to start again."),
                    )
                    return
                await edit_interaction_response(
                    application_id, interaction_token,
                    ephemeral_message("This preview was updated or already submitted. Use the latest message or `/summon status`."),
                )
                return

            # Reconcile against any open reservation belonging to this link first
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
                )
            except BookingError as exc:
                if exc.code == "captcha_required":
                    raw_captcha_token = secrets.token_urlsafe(32)
                    await db.execute(
                        update(DiscordBookingDraft)
                        .where(DiscordBookingDraft.draft_id == draft_id, DiscordBookingDraft.revision == revision)
                        .values(
                            state="captcha_required",
                            captcha_token_hash=hash_token(raw_captcha_token),
                            updated_at=datetime.now(timezone.utc),
                        )
                    )
                    await db.commit()
                    await edit_interaction_response(
                        application_id,
                        interaction_token,
                        format_captcha_required_message(raw_captcha_token),
                    )
                    return
                if exc.code == "existing_reservation":
                    await db.execute(
                        update(DiscordBookingDraft)
                        .where(DiscordBookingDraft.draft_id == draft_id, DiscordBookingDraft.revision == revision)
                        .values(
                            state="failed",
                            captcha_token_hash=None,
                            updated_at=datetime.now(timezone.utc),
                        )
                    )
                    await db.commit()
                    own_discord = await find_discord_booking_for_link(link, user, db)
                    if own_discord is not None:
                        payload = await format_reservation_status_message(
                            own_discord, db, note="You already have an open Discord booking.",
                        )
                    else:
                        payload = format_booking_error_message(exc)
                    await edit_interaction_response(application_id, interaction_token, payload)
                    return
                await db.execute(
                    update(DiscordBookingDraft)
                    .where(DiscordBookingDraft.draft_id == draft_id, DiscordBookingDraft.revision == revision)
                    .values(
                        state="failed",
                        captcha_token_hash=None,
                        updated_at=datetime.now(timezone.utc),
                    )
                )
                await db.commit()
                await edit_interaction_response(
                    application_id, interaction_token, format_booking_error_message(exc),
                )
                return

            await db.execute(
                update(DiscordBookingDraft)
                .where(DiscordBookingDraft.draft_id == draft_id, DiscordBookingDraft.revision == revision)
                .values(
                    state="booked",
                    reservation_id=reservation.id,
                    captcha_token_hash=None,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            await db.commit()
            reservation_id = reservation.id

            # Dispatch provisioning BEFORE editing Discord so an edit failure never stalls booking.
            await dispatch_background_tasks(background_tasks)

            payload = await format_reservation_status_message(reservation, db)
            await edit_interaction_response(application_id, interaction_token, payload)
    except Exception:
        logger.exception("Deferred Discord booking failed for draft_id=%s", draft_id)
        if background_tasks.tasks:
            await dispatch_background_tasks(background_tasks)
        await edit_interaction_response(
            application_id,
            interaction_token,
            ephemeral_message(
                "Could not complete the booking response. Check `/summon status` before retrying."
            ),
        )
        return

    if reservation_id is not None:
        await _poll_reservation_updates(reservation_id, application_id, interaction_token)
