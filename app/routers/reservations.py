"""Reservation API endpoints."""

import asyncio
import logging
import math
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.config import get_settings
from app.database import get_db
from app.models.reservation import Reservation, ReservationStatus, RuntimeKind
from app.models.instant import InstantAssignment, InstantSlot
from app.models.user import User
from app.routers.auth import require_user
from app.services.reservation import (
    get_reservation_by_id,
    get_user_reservations,
)
from app.services.booking import BookingError, BookingOptions, book_reservation, end_booking
from app.services.competitive_configs import (
    AUTO_CONFIG,
    auto_config_command,
    reservation_auto_config_league,
    startup_config_file,
)
from app.services.runtime import (
    awaited_rcon_reservation_runtime,
    configure_uploads_runtime,
    get_runtime_competitive_configs,
    get_runtime_stats,
    is_instant_reservation,
    rcon_reservation_runtime,
    restart_reservation_runtime,
    update_provisioning_reservation,
)
from app.i18n import t
from app.services.failure_messages import public_failure_reason
from app.services.mvm_missions import MAX_MISSIONS_PER_RESERVATION
from app.services.mvm_popfile import MAX_LIBRARIES, MAX_UPLOAD_BYTES
from app.utils.maps import is_valid_map_name


router = APIRouter(prefix="/api/reservations", tags=["reservations"])
captcha_router = APIRouter(prefix="/api/captcha", tags=["captcha"])
logger = logging.getLogger(__name__)
settings = get_settings()

_CFG_FILE_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_STEAM_ID64_RE = re.compile(r"^[0-9]{17}$")
_owner_command_state_lock = asyncio.Lock()
_owner_command_reservations: set[int] = set()


@captcha_router.get("/check")
async def check_captcha_required(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Check if the current user needs captcha for their next reservation."""
    from app.services.captcha import requires_captcha
    needed = await requires_captcha(user, db)
    return {
        "required": needed,
        "site_key": settings.hcaptcha_site_key if needed else None,
    }


class CreateReservationRequest(BookingOptions):
    """Request body for creating a reservation."""
    location: str = Field(..., description="Location code (e.g., 'santiago', 'seoul')")
    captcha_token: str | None = Field(None, description="hCaptcha response token")


class OwnerCommandRequest(BaseModel):
    command: str


class ReservationResponse(BaseModel):
    """Reservation details response."""
    id: int
    reservation_number: int
    location: str
    status: str
    runtime_kind: str = "cloud"
    starts_at: datetime
    ends_at: datetime
    first_map: str
    current_map: Optional[str] = None
    # Only set by the single reservation endpoint while the server is active.
    map_download_url: Optional[str] = None
    config_file: Optional[str] = None
    # The server picks the config: config_file is the one it loaded last.
    auto_config: bool = False
    created_at: datetime
    # Connection details (only for owner when active)
    password: Optional[str] = None
    # NOTE: Intentionally excluded from API responses to avoid exposing RCON creds.
    # Re-enable by uncommenting this field and the assignment in reservation_to_response().
    # rcon_password: Optional[str] = None
    tv_password: Optional[str] = None
    sdr_ip: Optional[str] = None
    sdr_port: Optional[int] = None
    sdr_tv_port: Optional[int] = None
    # Direct connect
    enable_direct_connect: bool = False
    # Restricted RCON on the direct address and game port, over TCP. The
    # password is the gateway's own, never the server's rcon_password.
    enable_rcon: bool = False
    owner_rcon_password: Optional[str] = None
    enable_logs_tf_upload: bool = True
    enable_demos_tf_upload: bool = True
    enable_mge_logs_upload: bool = True
    ip_address: Optional[str] = None
    direct_ip: Optional[str] = None
    direct_port: Optional[int] = None
    direct_tv_port: Optional[int] = None
    # Instant control-plane health. A disconnected host never triggers a
    # duplicate cloud server; the lease remains active for reconciliation.
    control_degraded: bool = False
    runtime_health: Optional[str] = None
    # Boot progress (during provisioning)
    boot_progress: Optional[dict] = None
    # Failure details
    failure_reason: Optional[str] = None

    class Config:
        from_attributes = True


def reservation_to_response(
    reservation: Reservation,
    include_secrets: bool = False,
    cloud_instance = None,  # Optional CloudInstance for boot progress lookup
) -> ReservationResponse:
    """Convert reservation model to response."""
    response = ReservationResponse(
        id=reservation.id,
        reservation_number=reservation.reservation_number,
        location=reservation.location,
        status=reservation.status.value,
        runtime_kind=(
            reservation.runtime_kind.value
            if isinstance(getattr(reservation, "runtime_kind", None), RuntimeKind)
            else str(getattr(reservation, "runtime_kind", "cloud") or "cloud").lower()
        ),
        starts_at=reservation.starts_at,
        ends_at=reservation.ends_at,
        first_map=reservation.first_map,
        current_map=reservation.current_map,
        config_file=reservation.config_file,
        auto_config=bool(getattr(reservation, "auto_config", False)),
        created_at=reservation.created_at,
        enable_direct_connect=reservation.enable_direct_connect,
        enable_rcon=bool(getattr(reservation, "enable_rcon", False)),
        enable_logs_tf_upload=reservation.enable_logs_tf_upload,
        enable_demos_tf_upload=reservation.enable_demos_tf_upload,
        enable_mge_logs_upload=bool(getattr(reservation, "enable_mge_logs_upload", True)),
        failure_reason=public_failure_reason(
            reservation.status,
            reservation.provision_attempts,
            reservation.failure_reason,
        ),
    )

    # Include secrets and connection details for owner only
    if include_secrets:
        response.password = reservation.password
        # NOTE: Intentionally excluded from API responses to avoid exposing RCON creds.
        # Re-enable by uncommenting this line and the ReservationResponse field.
        # response.rcon_password = reservation.rcon_password
        response.tv_password = reservation.tv_password
        if response.enable_rcon:
            response.owner_rcon_password = getattr(reservation, "owner_rcon_password", None)
        response.sdr_ip = reservation.sdr_ip
        response.sdr_port = reservation.sdr_port
        response.sdr_tv_port = reservation.sdr_tv_port
        response.direct_ip = getattr(reservation, "direct_ip", None)
        response.direct_port = getattr(reservation, "direct_port", None)
        response.direct_tv_port = getattr(reservation, "direct_tv_port", None)
        if response.direct_ip:
            response.ip_address = response.direct_ip
        elif (
            reservation.enable_direct_connect
            and cloud_instance
            # A reused instance's address belongs to its current reservation.
            and cloud_instance.current_reservation_id == reservation.id
        ):
            ip = cloud_instance.ip_address
            if ip and ip != "0.0.0.0":
                response.ip_address = ip
                response.direct_ip = ip
                response.direct_port = 27015
                response.direct_tv_port = 27020
    
    # Include boot progress during provisioning
    if reservation.status == ReservationStatus.PROVISIONING and cloud_instance:
        from app.routers.internal import get_boot_progress
        progress = get_boot_progress(cloud_instance.instance_id)
        if progress:
            response.boot_progress = progress
    elif reservation.status == ReservationStatus.PROVISIONING and is_instant_reservation(reservation):
        assignments = reservation.__dict__.get("instant_assignments") or []
        active = next((item for item in reversed(assignments) if item.closed_at is None), None)
        if active:
            from app.routers.internal import get_instant_boot_progress
            response.boot_progress = get_instant_boot_progress(active.id)

    if is_instant_reservation(reservation):
        assignments = reservation.__dict__.get("instant_assignments") or []
        active = next((item for item in reversed(assignments) if item.closed_at is None), None)
        if active:
            response.runtime_health = active.state
            slot = active.__dict__.get("slot")
            host = slot.__dict__.get("host") if slot else None
            if host is not None:
                from app.services.instant_hosts import host_is_online
                response.control_degraded = (
                    not host_is_online(host)
                    or active.state == "degraded"
                    or host.health_status in {"offline", "quarantined", "incompatible", "unavailable"}
                )
    
    return response


def _user_can_access_reservation(user: User, reservation: Reservation) -> bool:
    """Return True when the viewer owns the reservation or is an admin."""
    return reservation.user_id == user.id or user.is_admin


def _require_reservation_access_or_404(user: User, reservation: Reservation) -> None:
    """Hide reservation existence from authenticated non-owners."""
    if not _user_can_access_reservation(user, reservation):
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))


@router.post("", response_model=ReservationResponse)
async def create_reservation_endpoint(
    request: CreateReservationRequest,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new server reservation."""
    try:
        reservation = await book_reservation(
            request, [request.location], user, db, background_tasks,
            captcha_token=request.captcha_token,
        )
    except BookingError as exc:
        # Keep the existing browser API's error shapes and status codes.
        raise HTTPException(
            status_code=400 if exc.code == "existing_reservation" else exc.status,
            detail=exc.detail if exc.code == "location_capacity" else str(exc),
            headers=exc.headers,
        ) from exc
    return reservation_to_response(reservation, include_secrets=True)


@router.get("/configs")
async def get_competitive_configs():
    """List competitive configs reported by connected agents."""
    from app.routers.internal import competitive_configs as cfg_cache
    from app.services.competitive_configs import group_for_ui

    # Aggregate reported lists so the creation form is not tied to whichever
    # connected agent happens to be visited first.
    if cfg_cache:
        cfg_files = sorted({
            cfg
            for item in cfg_cache.values()
            for cfg in (item.get("cfg_files") or [])
        })
        latest = max(
            cfg_cache.values(),
            key=lambda item: item.get("updated_at") or "",
        )
        grouped = group_for_ui(cfg_files)
        if grouped:
            return {
                "available": True,
                "configs": grouped,
                "updated_at": latest.get("updated_at"),
            }
    return {
        "available": False,
        "configs": {},
        "message": t("home.config_unavailable"),
    }


@router.get("/mine", response_model=list[ReservationResponse])
async def get_my_reservations(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Get current user's reservations."""
    reservations = await get_user_reservations(user, db)
    return [reservation_to_response(r, include_secrets=True) for r in reservations]


@router.get("/{reservation_id}", response_model=ReservationResponse)
async def get_reservation(
    reservation_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Get reservation details."""
    from sqlalchemy.orm import selectinload
    from app.models.instance import CloudInstance
    
    # Fetch reservation with cloud_instance relationship
    result = await db.execute(
        select(Reservation)
        .where(Reservation.id == reservation_id)
        .options(
            selectinload(Reservation.cloud_instance),
            selectinload(Reservation.instant_assignments)
            .selectinload(InstantAssignment.slot)
            .selectinload(InstantSlot.host),
        )
    )
    reservation = result.scalar_one_or_none()
    
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    if not _user_can_access_reservation(user, reservation):
        # Return 404 to avoid turning reservation IDs into an enumeration oracle.
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    # Include secrets only for the reservation owner or an admin.
    include_secrets = _user_can_access_reservation(user, reservation)
    response = reservation_to_response(
        reservation, 
        include_secrets=include_secrets,
        cloud_instance=reservation.cloud_instance,
    )
    # The status page polls this to follow map changes made in game.
    if reservation.status == ReservationStatus.ACTIVE:
        from app.services.maps import get_map_download_url
        response.map_download_url = await get_map_download_url(
            reservation.current_map or reservation.first_map, db
        )
    return response


@router.get("/{reservation_id}/players")
async def get_reservation_players(
    reservation_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Get current player list for an active reservation."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    _require_reservation_access_or_404(user, reservation)

    from app.routers.internal import get_player_data
    from app.services.server_liveness import unresponsive_since
    data = get_player_data(reservation.reservation_number)
    stopped_at = (
        unresponsive_since(reservation.reservation_number)
        if reservation.status == ReservationStatus.ACTIVE
        else None
    )

    return {
        "players": data["players"] if data else [],
        "player_count": data["player_count"] if data else 0,
        "updated_at": data["updated_at"] if data else None,
        "empty_since": reservation.empty_since.isoformat() if reservation.empty_since else None,
        # Whether the empty timer counts from a command of the owner's RCON
        # tools instead of from when the last player left.
        "empty_timer_reset_by_rcon": bool(
            reservation.empty_since and data and data.get("empty_timer_reset_by_rcon")
        ),
        # Set while the game server has stopped responding: when it last reported.
        "unresponsive_since": stopped_at.isoformat() if stopped_at else None,
    }


def _active_command_reservation_or_error(
    user: User, reservation: Reservation | None
) -> Reservation:
    if reservation is None:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))
    _require_reservation_access_or_404(user, reservation)
    if reservation.status != ReservationStatus.ACTIVE:
        raise HTTPException(status_code=400, detail=t("errors.server_not_active"))
    return reservation


@router.get("/{reservation_id}/commands")
async def get_reservation_commands(
    reservation_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the shared owner command allowlist for one active server."""
    reservation = _active_command_reservation_or_error(
        user, await get_reservation_by_id(reservation_id, db)
    )
    try:
        from app.services.owner_commands import (
            OWNER_CONFIG_COMMAND,
            get_owner_commands,
        )
        commands = get_owner_commands()
    except Exception:
        logger.exception(
            "Owner command interface unavailable reservation=%s actor=%s",
            reservation.id,
            user.steam_id,
        )
        raise HTTPException(
            status_code=503,
            detail=t("errors.command_interface_unavailable"),
        )
    # Suggest exec too; the console accepts it for loading configs.
    return {"commands": list(dict.fromkeys((*commands, OWNER_CONFIG_COMMAND)))}


@router.post("/{reservation_id}/commands")
async def run_reservation_command(
    reservation_id: int,
    body: OwnerCommandRequest,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Run one allowlisted command through the SourceMod plugin."""
    reservation = _active_command_reservation_or_error(
        user, await get_reservation_by_id(reservation_id, db)
    )
    from app.services.owner_commands import (
        OwnerCommandAllowlistError,
        OwnerCommandValidationError,
        get_owner_commands,
        parse_plugin_command_result,
        redact_owner_command,
        truncate_command_output,
        validate_owner_command_line,
    )

    try:
        commands = get_owner_commands()
        command = validate_owner_command_line(body.command, commands)
    except OwnerCommandValidationError as exc:
        validation_key = {
            "empty_command": "errors.command_empty",
            "command_too_long": "errors.command_too_long",
            "unsafe_command": "errors.command_unsafe",
            "invalid_command_name": "errors.command_invalid_name",
            "invalid_command": "errors.command_invalid_name",
            "command_not_allowed": "errors.command_not_allowed",
            "invalid_arguments": "errors.invalid_map_name",
            "invalid_config": "errors.invalid_config",
            "invalid_tv_delay": "errors.command_invalid_tv_delay",
        }.get(exc.code, "errors.command_failed")
        logger.warning(
            "Owner command rejected reservation=%s actor=%s command=%r outcome=%s",
            reservation.id,
            user.steam_id,
            redact_owner_command(body.command),
            exc.code,
        )
        raise HTTPException(
            status_code=400,
            detail={"code": exc.code, "message": t(validation_key)},
        )
    except OwnerCommandAllowlistError:
        logger.exception(
            "Owner command unavailable reservation=%s actor=%s command=%r outcome=allowlist_unavailable",
            reservation.id,
            user.steam_id,
            redact_owner_command(body.command),
        )
        raise HTTPException(
            status_code=503,
            detail=t("errors.command_interface_unavailable"),
        )

    actor_steam_id = str(user.steam_id or "")
    if _STEAM_ID64_RE.fullmatch(actor_steam_id) is None:
        logger.error(
            "Owner command unavailable reservation=%s actor=%r command=%r outcome=invalid_actor",
            reservation.id,
            actor_steam_id,
            redact_owner_command(command),
        )
        raise HTTPException(
            status_code=503,
            detail=t("errors.command_interface_unavailable"),
        )

    async with _owner_command_state_lock:
        if reservation.id in _owner_command_reservations:
            logger.warning(
                "Owner command rejected reservation=%s actor=%s command=%r outcome=in_progress",
                reservation.id,
                actor_steam_id,
                redact_owner_command(command),
            )
            raise HTTPException(
                status_code=409,
                detail=t("errors.command_in_progress"),
            )
        _owner_command_reservations.add(reservation.id)

    outcome = "unknown"
    try:
        wrapped = f"sm_summon_owner_command {actor_steam_id} {command}"
        transport = await awaited_rcon_reservation_runtime(
            reservation, db, wrapped, timeout=12.0
        )
        if transport.get("error"):
            outcome = "agent_error"
            logger.error(
                "Owner command agent failure reservation=%s actor=%s command=%r error=%r",
                reservation.id,
                actor_steam_id,
                redact_owner_command(command),
                truncate_command_output(transport.get("error")),
            )
            raise HTTPException(
                status_code=502,
                detail=t("errors.command_transport_failed"),
            )

        plugin_result = parse_plugin_command_result(transport.get("output"))
        if plugin_result is None:
            outcome = "interface_unavailable"
            raise HTTPException(
                status_code=503,
                detail=t("errors.command_interface_unavailable"),
            )

        outcome = "ok" if plugin_result.ok else (plugin_result.error_code or "error")
        return {
            "command": command,
            "ok": plugin_result.ok,
            "output": plugin_result.output,
            "error_code": plugin_result.error_code,
        }
    except HTTPException:
        raise
    except Exception as exc:
        from app.routers.internal import RconRequestTimeout, RconRequestUnavailable
        if isinstance(exc, RconRequestTimeout):
            outcome = "timeout"
            raise HTTPException(
                status_code=504, detail=t("errors.command_timed_out")
            ) from exc
        if isinstance(exc, RconRequestUnavailable):
            outcome = "transport_unavailable"
            raise HTTPException(
                status_code=503, detail=t("errors.agent_not_connected")
            ) from exc
        outcome = "backend_error"
        logger.exception(
            "Owner command failed reservation=%s actor=%s command=%r",
            reservation.id,
            actor_steam_id,
            redact_owner_command(command),
        )
        raise HTTPException(
            status_code=500, detail=t("errors.command_failed")
        ) from exc
    finally:
        async with _owner_command_state_lock:
            _owner_command_reservations.discard(reservation.id)
        logger.info(
            "Owner command reservation=%s actor=%s command=%r outcome=%s",
            reservation.id,
            actor_steam_id,
            redact_owner_command(command),
            outcome,
        )


@router.get("/{reservation_id}/configs")
async def get_reservation_configs(
    reservation_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Get competitive configs available on this reservation's server (reported by the agent)."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    _require_reservation_access_or_404(user, reservation)

    cache = await get_runtime_competitive_configs(reservation, db)
    if not cache or not cache.get("cfg_files"):
        return {
            "available": False,
            "configs": {},
            "message": t("status.config_unavailable"),
        }

    from app.services.competitive_configs import group_for_ui
    return {
        "available": True,
        "configs": group_for_ui(cache["cfg_files"]),
        "updated_at": cache.get("updated_at"),
        "container_image": cache.get("container_image"),
    }


@router.get("/{reservation_id}/stats")
async def get_reservation_stats(
    reservation_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Get runtime-scoped stats for an active reservation's server."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))
    _require_reservation_access_or_404(user, reservation)

    if reservation.status not in (ReservationStatus.PROVISIONING, ReservationStatus.ACTIVE):
        return {"stats": None}

    stats = await get_runtime_stats(reservation, db)
    provider_name = "Instant host" if is_instant_reservation(reservation) else None
    if not provider_name:
        from app.models.instance import EnabledLocation, Provider
        provider_result = await db.execute(
            select(Provider.name)
            .join(EnabledLocation, EnabledLocation.provider == Provider.code)
            .where(EnabledLocation.code == reservation.location)
        )
        provider_name = provider_result.scalar_one_or_none()
    return {"stats": stats, "provider_name": provider_name}


@router.post("/{reservation_id}/end")
async def end_reservation_endpoint(
    reservation_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """End a reservation early."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))
    
    _require_reservation_access_or_404(user, reservation)
    
    try:
        await end_booking(reservation, user, db)
    except BookingError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    return {"message": t("status.reservation_ended"), "status": reservation.status.value}


@router.post("/{reservation_id}/restart")
async def restart_reservation_endpoint(
    reservation_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Restart the game server for an active reservation."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    _require_reservation_access_or_404(user, reservation)

    if reservation.status != ReservationStatus.ACTIVE:
        raise HTTPException(
            status_code=400,
            detail=t("errors.cannot_restart_status", status=reservation.status.value)
        )

    from app.routers.internal import clear_player_data
    from app.services.orchestrator import reservation_motd_url
    from app.utils.passwords import generate_motd_token, generate_password

    clear_player_data(reservation.reservation_number)
    # Do not dirty the reservation before the runtime accepts the command:
    # Instant command bookkeeping uses its own commit, and a disconnected host
    # must not leave new passwords or a provisioning status persisted.
    password = generate_password(8)
    rcon_password = generate_password(12)
    tv_password = generate_password(8)
    # The MOTD page shows the passwords to anyone with its link, which every
    # player who joined received, so the link changes with them.
    motd_token = generate_motd_token()

    if not await restart_reservation_runtime(reservation, db, {
        "password": password,
        "rcon_password": rcon_password,
        "tv_password": tv_password,
        "motd_url": reservation_motd_url(motd_token),
        "config_file": startup_config_file(reservation),
        "enable_logs_tf_upload": reservation.enable_logs_tf_upload,
        "enable_demos_tf_upload": reservation.enable_demos_tf_upload,
        "enable_mge_logs_upload": reservation.enable_mge_logs_upload,
    }):
        raise HTTPException(status_code=503, detail=t("errors.agent_not_connected"))
    # A cancellation can commit while the agent accepts the restart.
    if not await update_provisioning_reservation(
        reservation, db, allow_active=True,
        password=password, rcon_password=rcon_password, tv_password=tv_password,
        motd_token=motd_token, status=ReservationStatus.PROVISIONING, empty_since=None,
    ):
        raise HTTPException(
            status_code=400,
            detail=t("errors.cannot_restart_status", status=reservation.status.value),
        )
    await db.commit()

    return {"message": t("status.restart_initiated")}


def _steamid64_to_steamid3(steamid64: str) -> str:
    """Convert SteamID64 to SteamID3 format for SourceMod targeting."""
    try:
        account_id = int(steamid64) - 76561197960265728
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail=t("errors.invalid_steam_id"))
    if account_id < 0:
        raise HTTPException(status_code=400, detail=t("errors.invalid_steam_id_2"))
    return f"[U:1:{account_id}]"


class ExecConfigRequest(BaseModel):
    cfg_file: str = Field(..., description="Config identifier (e.g., 'rgl_6s_5cp_match_pro')")


@router.post("/{reservation_id}/config")
async def exec_competitive_config(
    reservation_id: int,
    body: ExecConfigRequest,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Execute a competitive config on the game server."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    _require_reservation_access_or_404(user, reservation)

    if reservation.status != ReservationStatus.ACTIVE:
        raise HTTPException(status_code=400, detail=t("errors.server_not_active"))

    cfg_file = (body.cfg_file or "").strip()
    if cfg_file == AUTO_CONFIG:
        return await _enable_auto_config(reservation, db)
    if not _CFG_FILE_RE.fullmatch(cfg_file):
        raise HTTPException(status_code=400, detail=t("errors.invalid_config"))
    from app.services.competitive_configs import ALLOWED_PREFIXES
    allowed_prefixes = list(ALLOWED_PREFIXES)
    if settings.custom_config_prefixes:
        allowed_prefixes.extend(
            p.strip() for p in settings.custom_config_prefixes.split(",") if p.strip()
        )
    if cfg_file != "summon_reset" and not cfg_file.startswith(tuple(allowed_prefixes)):
        raise HTTPException(status_code=400, detail=t("errors.unknown_config"))

    # If we have a server-reported list, validate against it to avoid drift.
    cache = await get_runtime_competitive_configs(reservation, db)
    if cache and cache.get("exec_cfg_files") and cfg_file != "summon_reset":
        if cfg_file not in set(cache["exec_cfg_files"]):
            raise HTTPException(
                status_code=400,
                detail=t("errors.config_not_available"),
            )

    if not await rcon_reservation_runtime(reservation, db, f"sm_config {cfg_file}"):
        raise HTTPException(status_code=503, detail=t("errors.agent_not_connected"))

    reservation.config_file = None if cfg_file == "summon_reset" else cfg_file
    # The plugin turns Auto off for any other config too, and reports it.
    reservation.auto_config = False
    await db.commit()

    logger.info(
        f"Executed config {cfg_file} on reservation #{reservation.reservation_number}"
    )
    return {
        "message": t("status.config_loaded", config=cfg_file),
        "cfg_file": cfg_file,
    }


async def _enable_auto_config(reservation: Reservation, db: AsyncSession) -> dict:
    league = await reservation_auto_config_league(reservation, db)
    if not await rcon_reservation_runtime(
        reservation, db, f"sm_config {auto_config_command(league)}"
    ):
        raise HTTPException(status_code=503, detail=t("errors.agent_not_connected"))

    # config_file follows once the plugin reports the config Auto loaded.
    reservation.auto_config = True
    await db.commit()

    logger.info(f"Turned on Auto config on reservation #{reservation.reservation_number}")
    return {
        "message": t("status.auto_config_loaded"),
        "cfg_file": AUTO_CONFIG,
    }


class ChangeLevelRequest(BaseModel):
    map_name: str = Field(..., description="Map to change to (e.g., 'cp_process_f12')")


@router.post("/{reservation_id}/changelevel")
async def change_level(
    reservation_id: int,
    body: ChangeLevelRequest,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Change the map on an active reservation's server."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    _require_reservation_access_or_404(user, reservation)

    if reservation.status != ReservationStatus.ACTIVE:
        raise HTTPException(status_code=400, detail=t("errors.server_not_active"))

    map_name = (body.map_name or "").strip()
    if not is_valid_map_name(map_name):
        raise HTTPException(status_code=400, detail=t("errors.invalid_map_name"))

    # Validate against enabled maps
    from app.models.instance import GameMap
    map_result = await db.execute(
        select(GameMap.name).where(GameMap.enabled == True)
    )
    valid_maps = {row[0] for row in map_result}
    if map_name not in valid_maps:
        raise HTTPException(
            status_code=400,
            detail=t("errors.invalid_map", map=map_name)
        )

    if not await rcon_reservation_runtime(reservation, db, f"changelevel {map_name}"):
        raise HTTPException(status_code=503, detail=t("errors.agent_not_connected"))

    # Show the new map while it loads. The plugin reports the real map on map
    # start and every ten seconds, which corrects this if the change fails.
    reservation.current_map = map_name
    await db.commit()

    logger.info(
        f"Changelevel to {map_name} on reservation #{reservation.reservation_number}"
    )
    return {
        "message": t("status.map_changing", map=map_name),
        "map_name": map_name,
    }


class UploadSettingsRequest(BaseModel):
    enable_logs_tf_upload: bool
    enable_demos_tf_upload: bool
    # Optional so a page loaded before this setting existed keeps working.
    enable_mge_logs_upload: bool | None = None


@router.patch("/{reservation_id}/upload-settings")
async def update_upload_settings(
    reservation_id: int,
    body: UploadSettingsRequest,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Update logs.tf, demos.tf and MGE duel log uploads on a running reservation."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    _require_reservation_access_or_404(user, reservation)

    if reservation.status != ReservationStatus.ACTIVE:
        raise HTTPException(status_code=400, detail=t("errors.server_not_active"))

    mge_logs = (
        reservation.enable_mge_logs_upload
        if body.enable_mge_logs_upload is None
        else body.enable_mge_logs_upload
    )
    if not await configure_uploads_runtime(
        reservation,
        db,
        logs_tf=body.enable_logs_tf_upload,
        demos_tf=body.enable_demos_tf_upload,
        mge_logs=mge_logs,
    ):
        raise HTTPException(status_code=503, detail=t("errors.agent_not_connected"))

    reservation.enable_logs_tf_upload = body.enable_logs_tf_upload
    reservation.enable_demos_tf_upload = body.enable_demos_tf_upload
    reservation.enable_mge_logs_upload = mge_logs
    await db.commit()

    return {
        "message": t("status.upload_settings_saved"),
        "enable_logs_tf_upload": reservation.enable_logs_tf_upload,
        "enable_demos_tf_upload": reservation.enable_demos_tf_upload,
        "enable_mge_logs_upload": reservation.enable_mge_logs_upload,
    }


@router.get("/{reservation_id}/maps")
async def get_reservation_maps(
    reservation_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Get available maps for an active reservation."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    _require_reservation_access_or_404(user, reservation)

    from app.services.maps import get_selectable_maps
    return {"maps": await get_selectable_maps(db)}


@router.get("/{reservation_id}/uploads")
async def get_reservation_uploads(
    reservation_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Get logs.tf, demos.tf and MGE duel log links for a reservation."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    if not _user_can_access_reservation(user, reservation):
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    from app.models.upload_link import UploadLink
    result = await db.execute(
        select(UploadLink)
        .where(UploadLink.reservation_id == reservation_id)
        .order_by(UploadLink.created_at)
    )
    links = result.scalars().all()

    return {
        "uploads": [
            {
                "type": link.type.value,
                "external_id": link.external_id,
                "url": link.url,
                "title": link.title,
                "created_at": link.created_at.isoformat() if link.created_at else None,
            }
            for link in links
        ]
    }


class KickPlayerRequest(BaseModel):
    steam_id: str


@router.post("/{reservation_id}/kick")
async def kick_player(
    reservation_id: int,
    body: KickPlayerRequest,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Kick a player from the server."""
    reservation = await get_reservation_by_id(reservation_id, db)
    if not reservation:
        raise HTTPException(status_code=404, detail=t("errors.reservation_not_found"))

    _require_reservation_access_or_404(user, reservation)

    if reservation.status != ReservationStatus.ACTIVE:
        raise HTTPException(status_code=400, detail=t("errors.server_not_active"))

    # Validate player is actually on the server
    from app.routers.internal import get_player_data
    data = get_player_data(reservation.reservation_number)
    if data:
        player_ids = [p["steam_id"] for p in data.get("players", [])]
        if body.steam_id not in player_ids:
            raise HTTPException(status_code=400, detail=t("errors.player_not_found"))

    steamid3 = _steamid64_to_steamid3(body.steam_id)

    command = f'sm_kick "#{steamid3}" Kicked by reservation owner'
    if not await rcon_reservation_runtime(reservation, db, command):
        raise HTTPException(status_code=503, detail=t("errors.agent_not_connected"))

    logger.info(f"Kick sent for {body.steam_id} from reservation #{reservation.reservation_number}")
    return {"message": t("status.kick_sent")}


# ============================================================================
# Custom MvM Missions (owner upload, validate, load, replace, restore, remove)
# ============================================================================


def _require_same_origin_csrf(request: Request) -> None:
    """Reject cross-site state-changing requests on custom MvM endpoints."""
    sec_fetch = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch == "cross-site":
        raise HTTPException(status_code=403, detail="Cross-site request rejected.")
    if request.headers.get("x-requested-with") != "Summon":
        raise HTTPException(status_code=403, detail="Missing CSRF confirmation header.")
    allowed_hosts = {urlsplit(settings.base_url).netloc.lower()}
    req_host = (request.url.netloc or "").lower()
    if req_host:
        allowed_hosts.add(req_host)
    origin = request.headers.get("origin")
    if origin:
        origin_host = urlsplit(origin).netloc.lower()
        if not origin_host or origin_host not in allowed_hosts:
            raise HTTPException(status_code=403, detail="Origin mismatch.")
    else:
        referer = request.headers.get("referer")
        if referer:
            ref_host = urlsplit(referer).netloc.lower()
            if not ref_host or ref_host not in allowed_hosts:
                raise HTTPException(status_code=403, detail="Referer mismatch.")


def _require_mvm_mission_runtime(reservation: Reservation) -> None:
    if is_instant_reservation(reservation) and not settings.mvm_custom_missions_allow_instant:
        raise HTTPException(
            status_code=400,
            detail="Custom MvM missions are currently available only on disposable cloud reservations.",
        )


def _effective_mvm_map(reservation: Reservation) -> str:
    from app.services.mvm_missions import get_mission_state
    state = get_mission_state(reservation.reservation_number)
    if state and state.reported_map:
        return state.reported_map.strip().lower()
    return (reservation.current_map or reservation.first_map or "").strip().lower()


def _revision_to_dict(rev) -> dict:
    return {
        "revision_id": rev.revision_id,
        "map_name": rev.map_name,
        "display_label": rev.display_label,
        "sha256": rev.sha256,
        "size_bytes": rev.size_bytes,
        "wave_count": rev.wave_count,
        "wavespawn_count": rev.wavespawn_count,
        "tank_count": rev.tank_count,
        "warnings": rev.warnings or [],
        "requires_confirmation": rev.requires_confirmation,
        "status": rev.status,
        "failure_reason": rev.failure_reason,
        "created_at": rev.created_at.isoformat() if rev.created_at else None,
        "selected_at": rev.selected_at.isoformat() if rev.selected_at else None,
        "applied_at": rev.applied_at.isoformat() if rev.applied_at else None,
    }


class MvMMissionActionRequest(BaseModel):
    revision_id: str = Field(..., min_length=16, max_length=16)
    accept_compatibility_fixes: bool = Field(
        False, strict=True,
        description="Set to true after reviewing warnings when the revision requires confirmation.",
    )


@router.get("/{reservation_id}/mvm-mission")
async def get_mvm_mission_status(
    reservation_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Return custom MvM mission eligibility, revisions, and live confirmation state."""
    reservation = _active_command_reservation_or_error(
        user, await get_reservation_by_id(reservation_id, db)
    )
    from app.models.mvm_mission import MvMMissionRevision
    from app.services.mvm_missions import (
        cooldown_remaining,
        current_revisions,
        get_mission_state,
    )
    from app.services.mvm_popfile import approved_mvm_maps, get_map_profile_info, is_approved_mvm_map

    runtime_allowed = (
        not is_instant_reservation(reservation) or settings.mvm_custom_missions_allow_instant
    )
    state = get_mission_state(reservation.reservation_number)
    real_map = _effective_mvm_map(reservation)
    map_eligible = is_approved_mvm_map(real_map)

    result = await db.execute(
        select(MvMMissionRevision)
        .where(MvMMissionRevision.reservation_id == reservation.id)
    )
    revisions = current_revisions(reservation.reservation_number, result.scalars().all())

    live_status = "stock"
    if state and state.mvm_custom_status:
        live_status = state.mvm_custom_status
    elif state and state.action in ("load", "replace"):
        live_status = "selected"

    return {
        "eligible": runtime_allowed and map_eligible,
        "runtime_allowed": runtime_allowed,
        "map_eligible": map_eligible,
        "approved_maps": list(approved_mvm_maps()),
        "current_map": real_map,
        "map_profile": get_map_profile_info(real_map) if map_eligible else None,
        "cooldown_remaining": round(cooldown_remaining(reservation.reservation_number), 1),
        "live": {
            "status": live_status,
            "mvm_mode": state.mvm_mode if state else None,
            "popfile": state.mvm_popfile if state else None,
            "wave": state.mvm_wave if state else None,
            "max_waves": state.mvm_max_waves if state else None,
            "between_waves": state.mvm_between_waves if state else None,
            "custom_revision": state.mvm_custom_revision if state else None,
            "desired_revision": state.revision_id if state else None,
            "desired_action": state.action if state else None,
            "error": state.mvm_custom_error if state else None,
            "updated_at": state.updated_at if state else None,
        },
        "revisions": [_revision_to_dict(rev) for rev in revisions],
    }


_mvm_validation_lock = asyncio.Lock()


async def _read_mvm_upload(request: Request) -> tuple[str, bytes, list[tuple[str, bytes]]]:
    # FastAPI's File dependency would parse and spool the entire form before
    # authentication. Bound the raw body first, including chunked requests.
    body_limit = MAX_UPLOAD_BYTES + 16384  # Multipart headers and boundaries.
    length = request.headers.get("content-length")
    if length is not None:
        try:
            size = int(length)
        except ValueError:
            raise HTTPException(400, "Invalid Content-Length.") from None
        if size < 0:
            raise HTTPException(400, "Invalid Content-Length.")
        if size > body_limit:
            raise HTTPException(413, "Mission upload request is too large.")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, "Expected a multipart file upload.")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > body_limit:
            raise HTTPException(413, "Mission upload request is too large.")
        body.extend(chunk)

    async def bounded_body():
        yield bytes(body)
        yield b""

    try:
        form = await MultiPartParser(
            request.headers, bounded_body(), max_files=1 + MAX_LIBRARIES, max_fields=0
        ).parse()
    except (MultiPartException, ValueError):
        raise HTTPException(400, "Invalid multipart mission upload.") from None
    try:
        if len(form.getlist("file")) > 1 or set(form) - {"file", "templates"}:
            raise HTTPException(400, "Expected one mission and its template files.")
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise HTTPException(422, "A mission file is required.")
        raw = await file.read(MAX_UPLOAD_BYTES + 1)
        libraries = [
            (part.filename or "", await part.read(MAX_UPLOAD_BYTES + 1))
            for part in form.getlist("templates") if isinstance(part, UploadFile)
        ]
        if len(raw) + sum(len(data) for _, data in libraries) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"Combined popfiles exceed the {MAX_UPLOAD_BYTES} byte upload limit.")
        return (file.filename or "").strip(), raw, libraries
    finally:
        await form.close()


@router.post(
    "/{reservation_id}/mvm-mission/upload",
    # The body is read explicitly after authorization, so declare the form
    # here for OpenAPI clients.
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {
                            "file": {"type": "string", "format": "binary"},
                            "templates": {
                                "type": "array",
                                "maxItems": MAX_LIBRARIES,
                                "items": {"type": "string", "format": "binary"},
                                "description": "Optional .pop template files referenced by #base",
                            },
                        },
                    }
                }
            },
        }
    },
)
async def upload_mvm_mission(
    reservation_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload, repair where needed, and privately store one mission.

    A file named after a supported map is checked for that map, so missions can
    be uploaded before the server changes to it. Any other name uses the current
    map. Uploading a name again replaces that mission.
    """
    _require_same_origin_csrf(request)
    reservation = _active_command_reservation_or_error(
        user, await get_reservation_by_id(reservation_id, db)
    )
    _require_mvm_mission_runtime(reservation)

    from app.models.mvm_mission import MvMMissionRevision
    from app.services.mvm_missions import (
        current_revisions,
        delete_revision_bytes,
        generate_revision_id,
        mission_key,
        sanitize_display_label,
        store_revision_bytes,
    )
    from app.services.mvm_popfile import is_approved_mvm_map, map_from_filename, validate_popfile

    filename, raw_bytes, libraries = await _read_mvm_upload(request)
    if not filename.lower().endswith(".pop"):
        return JSONResponse(
            status_code=422,
            content={
                "ok": False,
                "errors": [
                    {
                        "line": 1,
                        "wave": None,
                        "field": "file",
                        "code": "invalid_extension",
                        "message": "Only .pop mission files are accepted.",
                    }
                ],
                "warnings": [],
            },
        )

    mission_map = map_from_filename(filename) or _effective_mvm_map(reservation)
    if not is_approved_mvm_map(mission_map):
        raise HTTPException(
            status_code=400,
            detail=f"Custom MvM missions are not enabled for map '{mission_map}'.",
        )

    # Large missions take a while. Keep other requests responsive meanwhile.
    async with _mvm_validation_lock:
        validation = await asyncio.to_thread(validate_popfile, raw_bytes, mission_map, libraries=libraries)
    warnings = [warning.to_dict() for warning in validation.warnings]
    if not validation.ok or validation.canonical_bytes is None or validation.summary is None:
        return JSONResponse(
            status_code=422,
            content={
                "ok": False,
                "errors": [err.to_dict() for err in validation.errors],
                "warnings": warnings,
                "missing_templates": validation.missing_templates,
            },
        )

    revision_id = generate_revision_id()
    display_label = sanitize_display_label(filename)

    rev = MvMMissionRevision(
        reservation_id=reservation.id,
        revision_id=revision_id,
        map_name=mission_map,
        display_label=display_label,
        sha256=validation.summary.sha256,
        size_bytes=validation.summary.size_bytes,
        wave_count=validation.summary.wave_count,
        wavespawn_count=validation.summary.wavespawn_count,
        tank_count=validation.summary.tank_count,
        warnings=warnings,
        status="uploaded",
    )
    db.add(rev)
    # Count after acquiring SQLite's write lock so simultaneous uploads
    # cannot both claim the last slot. Only committed revisions count.
    await db.flush()
    revisions = (await db.scalars(
        select(MvMMissionRevision).where(MvMMissionRevision.reservation_id == reservation.id)
    )).all()
    if len({mission_key(revision) for revision in revisions}) > MAX_MISSIONS_PER_RESERVATION:
        await db.rollback()
        raise HTTPException(
            429,
            f"A reservation can hold up to {MAX_MISSIONS_PER_RESERVATION} missions."
            " Remove one to upload another.",
        )
    current = current_revisions(reservation.reservation_number, revisions)
    replaced = [revision.revision_id for revision in revisions if revision not in current]
    await db.execute(
        delete(MvMMissionRevision).where(MvMMissionRevision.revision_id.in_(replaced))
    )
    store_revision_bytes(reservation_id, revision_id, validation.canonical_bytes)
    try:
        await db.commit()
    except Exception:
        delete_revision_bytes(reservation_id, revision_id)
        raise
    for replaced_id in replaced:
        delete_revision_bytes(reservation_id, replaced_id)
    await db.refresh(rev)

    logger.info(
        "Uploaded validated MvM mission reservation=%s actor=%s map=%s revision=%s bytes=%s waves=%s",
        reservation.reservation_number,
        user.steam_id,
        mission_map,
        revision_id,
        rev.size_bytes,
        rev.wave_count,
    )
    return {
        "ok": True,
        "revision": _revision_to_dict(rev),
        "summary": validation.summary.to_dict(),
        "warnings": warnings,
    }


async def _apply_mvm_mission_action(
    reservation_id: int,
    request: Request,
    body: MvMMissionActionRequest,
    *,
    action: str,
    user: User,
    db: AsyncSession,
) -> dict:
    _require_same_origin_csrf(request)
    reservation = _active_command_reservation_or_error(
        user, await get_reservation_by_id(reservation_id, db)
    )
    _require_mvm_mission_runtime(reservation)

    from app.models.mvm_mission import MvMMissionRevision
    from app.services.mvm_missions import (
        cooldown_remaining,
        is_valid_revision_id,
        mission_name,
        read_revision_bytes,
        set_desired_action,
    )

    rem = cooldown_remaining(reservation.reservation_number)
    if rem > 0.0:
        raise HTTPException(
            status_code=429,
            detail=f"Please wait {math.ceil(rem)}s before changing missions again.",
            headers={"Retry-After": str(math.ceil(rem))},
        )

    if not is_valid_revision_id(body.revision_id):
        raise HTTPException(status_code=400, detail="Invalid revision ID.")

    result = await db.execute(
        select(MvMMissionRevision).where(
            MvMMissionRevision.reservation_id == reservation.id,
            MvMMissionRevision.revision_id == body.revision_id,
        )
    )
    rev = result.scalar_one_or_none()
    if rev is None:
        raise HTTPException(status_code=404, detail="Mission revision not found.")
    if rev.status == "quarantined":
        raise HTTPException(
            status_code=409,
            detail="This revision was quarantined after a failed load or runtime violation.",
        )
    if rev.requires_confirmation and not body.accept_compatibility_fixes:
        raise HTTPException(
            status_code=409,
            detail="Review and accept the compatibility changes before loading this mission.",
        )

    real_map = _effective_mvm_map(reservation)
    if rev.map_name != real_map:
        raise HTTPException(
            status_code=409,
            detail=f"This mission is for {rev.map_name}, but the server is on {real_map}.",
        )

    if read_revision_bytes(reservation.id, rev.revision_id) is None:
        raise HTTPException(status_code=404, detail="Stored mission file is unavailable.")

    # A quarantine or removal may have arrived after the initial read.
    selected = await db.execute(
        update(MvMMissionRevision)
        .where(MvMMissionRevision.id == rev.id, MvMMissionRevision.status != "quarantined")
        .values(status="selected", selected_at=datetime.now(timezone.utc), failure_reason=None)
    )
    if not selected.rowcount:
        raise HTTPException(409, "This mission is no longer available.")
    state = await set_desired_action(
        db, reservation,
        action=action,
        map_name=real_map,
        revision_id=rev.revision_id,
        name=mission_name(rev.display_label, rev.map_name),
        sha256=rev.sha256,
        size_bytes=rev.size_bytes,
    )
    state.mvm_custom_status = "selected"
    state.mvm_custom_error = None

    await rcon_reservation_runtime(reservation, db, "sm_summon_mvm_sync")
    logger.info(
        "MvM mission %s requested reservation=%s actor=%s map=%s revision=%s seq=%s",
        action,
        reservation.reservation_number,
        user.steam_id,
        real_map,
        rev.revision_id,
        state.seq,
    )
    return {
        "ok": True,
        "status": "selected",
        "action": action,
        "revision": _revision_to_dict(rev),
        "seq": state.seq,
    }


@router.post("/{reservation_id}/mvm-mission/load")
async def load_mvm_mission(
    reservation_id: int,
    request: Request,
    body: MvMMissionActionRequest,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Select a validated custom MvM mission to load between waves."""
    return await _apply_mvm_mission_action(
        reservation_id, request, body, action="load", user=user, db=db
    )


@router.post("/{reservation_id}/mvm-mission/replace")
async def replace_mvm_mission(
    reservation_id: int,
    request: Request,
    body: MvMMissionActionRequest,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Replace the running mission with a validated revision and restart waves."""
    return await _apply_mvm_mission_action(
        reservation_id, request, body, action="replace", user=user, db=db
    )


@router.post("/{reservation_id}/mvm-mission/restore")
async def restore_stock_mvm_mission(
    reservation_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Restore the current MvM map's stock mission and delete staged custom files."""
    _require_same_origin_csrf(request)
    reservation = _active_command_reservation_or_error(
        user, await get_reservation_by_id(reservation_id, db)
    )
    _require_mvm_mission_runtime(reservation)

    from app.services.mvm_missions import cooldown_remaining, set_desired_action

    rem = cooldown_remaining(reservation.reservation_number)
    if rem > 0.0:
        raise HTTPException(
            status_code=429,
            detail=f"Please wait {math.ceil(rem)}s before changing missions again.",
            headers={"Retry-After": str(math.ceil(rem))},
        )

    real_map = _effective_mvm_map(reservation)
    state = await set_desired_action(
        db, reservation,
        action="restore",
        map_name=real_map,
    )

    await rcon_reservation_runtime(reservation, db, "sm_summon_mvm_sync")
    logger.info(
        "MvM stock restore requested reservation=%s actor=%s map=%s seq=%s",
        reservation.reservation_number,
        user.steam_id,
        real_map,
        state.seq,
    )
    return {
        "ok": True,
        "status": "restoring",
        "action": "restore",
        "map_name": real_map,
        "seq": state.seq,
    }


@router.delete("/{reservation_id}/mvm-mission/{revision_id}")
async def remove_mvm_mission(
    reservation_id: int,
    revision_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    """Remove an uploaded mission that the server is not using."""
    _require_same_origin_csrf(request)
    reservation = _active_command_reservation_or_error(
        user, await get_reservation_by_id(reservation_id, db)
    )

    from app.models.mvm_mission import MvMMissionRevision
    from app.services.mvm_missions import delete_revision_bytes, mission_key, revisions_in_use

    revisions = (await db.scalars(
        select(MvMMissionRevision).where(MvMMissionRevision.reservation_id == reservation.id)
    )).all()
    rev = next((revision for revision in revisions if revision.revision_id == revision_id), None)
    if rev is None:
        raise HTTPException(status_code=404, detail="Mission revision not found.")
    used = revisions_in_use(reservation.reservation_number, revisions)
    if revision_id in used:
        raise HTTPException(
            status_code=409, detail="Switch the server to another mission before removing this one."
        )

    # Take replaced uploads of the mission along, or the last one would reappear.
    removed = [
        revision.revision_id for revision in revisions
        if mission_key(revision) == mission_key(rev) and revision.revision_id not in used
    ]
    await db.execute(
        delete(MvMMissionRevision).where(MvMMissionRevision.revision_id.in_(removed))
    )
    await db.commit()
    for removed_id in removed:
        delete_revision_bytes(reservation.id, removed_id)

    logger.info(
        "Removed MvM mission reservation=%s actor=%s map=%s revision=%s",
        reservation.reservation_number, user.steam_id, rev.map_name, revision_id,
    )
    return {"ok": True}
