"""Reservation admission, scheduling and teardown for the website and API."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTasks

from app.config import get_settings
from app.i18n import t
from app.models.instance import GameMap
from app.models.reservation import EndReason, Reservation, ReservationStatus
from app.models.user import User
from app.services.competitive_configs import (
    AUTO_CONFIG, auto_config_league, is_selectable_config_name,
)
from app.services.failure_messages import public_failure_reason
from app.services.orchestrator import get_enabled_locations
from app.services.rate_limit import (
    CircuitBreakerOpen, DailyHoursExceeded, RateLimitExceeded,
    check_circuit_breaker, check_daily_hours_limit, check_site_rate_limit,
    check_user_rate_limit,
)
from app.services.reservation import (
    create_reservation, end_reservation, get_reservation_by_id, get_user_active_reservation,
)
from app.services.runtime import (
    LocationCapacityError, claim_instant_slot, end_reservation_runtime,
    ensure_location_capacity, provision_reservation_runtime, update_provisioning_reservation,
)
from app.services.settings import get_reservation_settings

logger = logging.getLogger(__name__)
settings = get_settings()
_creation_lock = asyncio.Lock()


class BookingOptions(BaseModel):
    first_map: str = Field("cp_badlands", description="Initial map")
    config_file: str | None = Field(
        None,
        description=(
            "Competitive config to load on startup, or 'auto' to let the server "
            "follow the map and team sizes"
        ),
    )
    enable_direct_connect: bool = Field(
        False,
        description="Allow direct IP connections and the owner's restricted RCON",
    )
    enable_logs_tf_upload: bool = Field(True, description="Upload match logs to logs.tf")
    enable_demos_tf_upload: bool = Field(True, description="Upload SourceTV demos to demos.tf")
    enable_mge_logs_upload: bool = Field(True, description="Upload MGE duel logs to the MGE log site")


class BookingError(Exception):
    """Stable client code and a localized explanation for the website."""

    def __init__(self, status: int, code: str, message: str, headers: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.headers = headers

    @property
    def detail(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True)
class RequestIdentity:
    client_id: str
    key_digest: str
    request_digest: str


async def _replay(
    db: AsyncSession, user_id: int, identity: RequestIdentity,
) -> Reservation | None:
    reservation = await db.scalar(select(Reservation).where(
        Reservation.api_client_id == identity.client_id,
        Reservation.user_id == user_id,
        Reservation.api_idempotency_digest == identity.key_digest,
    ))
    if reservation and reservation.api_request_digest != identity.request_digest:
        raise BookingError(409, "idempotency_conflict", "This key was used for a different request.")
    return reservation


async def _check_eligibility(
    user: User, db: AsyncSession, captcha_token: str | None, *, require_fresh_trust: bool,
) -> None:
    from app.services.captcha import requires_captcha, verify_captcha
    from app.services.steam_trust import check_steam_trust, SteamTrustBlocked, SteamTrustUnavailable

    if user.is_banned:
        raise BookingError(403, "account_forbidden", t("errors.banned"))
    try:
        await check_steam_trust(user, db, require_fresh=require_fresh_trust)
    except SteamTrustUnavailable as exc:
        raise BookingError(
            503, "steam_unavailable", "Could not verify this Steam account. Try again later.",
        ) from exc
    except SteamTrustBlocked as exc:
        raise BookingError(403, "steam_trust", exc.message) from exc

    if await requires_captcha(user, db):
        if not captcha_token:
            raise BookingError(
                428, "captcha_required", t("errors.captcha_required"),
                {"X-Captcha-Required": "true"},
            )
        if not await verify_captcha(captcha_token):
            raise BookingError(400, "captcha_failed", t("errors.captcha_failed"))


async def _check_limits(user: User, db: AsyncSession) -> int:
    """Check all budgets under the creation lock and return allowed hours."""
    try:
        if not user.is_admin:
            await check_circuit_breaker(db)
        await check_user_rate_limit(user.id, db, is_admin=user.is_admin)
        await check_site_rate_limit(db)
    except (RateLimitExceeded, CircuitBreakerOpen) as exc:
        unavailable = isinstance(exc, CircuitBreakerOpen)
        raise BookingError(
            503 if unavailable else 429,
            "circuit_breaker" if unavailable else "rate_limited",
            exc.message, {"Retry-After": str(exc.retry_after_seconds)},
        ) from exc

    existing = await get_user_active_reservation(user, db)
    if existing:
        raise BookingError(
            409, "existing_reservation",
            t("errors.existing_reservation", number=existing.reservation_number),
        )

    hours = (await get_reservation_settings(db))["max_duration_hours"]
    try:
        await check_daily_hours_limit(user.id, db, requested_hours=hours)
    except DailyHoursExceeded as exc:
        raise BookingError(429, "daily_hours", exc.message) from exc
    return hours


def _check_config(config: str | None) -> None:
    if not config or config == AUTO_CONFIG:
        return
    if not is_selectable_config_name(config):
        raise BookingError(400, "invalid_config", t("errors.invalid_config"))
    from app.routers.internal import competitive_configs

    # Agents are authoritative once any executable config list is available.
    reported = {
        cfg for agent in competitive_configs.values()
        for cfg in agent.get("exec_cfg_files") or []
    }
    if reported and config not in reported:
        raise BookingError(400, "config_not_available", t("errors.config_not_available"))


async def book_reservation(
    options: BookingOptions,
    locations: list[str],
    user: User,
    db: AsyncSession,
    background_tasks: BackgroundTasks,
    *,
    identity: RequestIdentity | None = None,
    captcha_token: str | None = None,
) -> Reservation:
    """Book one location in preference order for an authenticated, eligible user."""
    user_id = user.id
    if identity and (previous := await _replay(db, user_id, identity)):
        return previous

    await _check_eligibility(user, db, captcha_token, require_fresh_trust=identity is not None)
    enabled = {loc.code: loc for loc in await get_enabled_locations(db)}
    if not locations or any(code not in enabled for code in locations):
        raise BookingError(400, "invalid_location", t("errors.invalid_location", locations=", ".join(enabled)))
    if not await db.scalar(select(GameMap.name).where(
        GameMap.enabled.is_(True), GameMap.name == options.first_map,
    )):
        raise BookingError(400, "invalid_map", t("errors.invalid_map", map=options.first_map))
    config = (options.config_file or "").strip() or None
    _check_config(config)

    # Browser and integration bookings compete for the same capacity and limits.
    async with _creation_lock:
        if identity and (previous := await _replay(db, user_id, identity)):
            return previous
        hours = None
        failure = None
        for code in locations:
            try:
                capacity = await ensure_location_capacity(code, db)
            except LocationCapacityError as exc:
                failure = BookingError(409, exc.code, str(exc))
                continue
            if options.enable_direct_connect and not capacity.direct_connect_available:
                failure = BookingError(409, "direct_connect_unavailable", t("errors.direct_connect_unavailable"))
                continue

            if hours is None:
                hours = await _check_limits(user, db)
            location = enabled[code]
            try:
                reservation = await create_reservation(
                    user=user, db=db, location=code, duration_hours=hours,
                    first_map=options.first_map,
                    config_file=None if config == AUTO_CONFIG else config,
                    auto_config=config == AUTO_CONFIG,
                    auto_config_league=auto_config_league(location.country, location.continent),
                    enable_direct_connect=options.enable_direct_connect,
                    enable_logs_tf_upload=options.enable_logs_tf_upload,
                    enable_demos_tf_upload=options.enable_demos_tf_upload,
                    enable_mge_logs_upload=options.enable_mge_logs_upload,
                    commit=False,
                )
                if identity:
                    # An Instant claim commits the reservation and lease together.
                    reservation.api_client_id = identity.client_id
                    reservation.api_idempotency_digest = identity.key_digest
                    reservation.api_request_digest = identity.request_digest
                    await db.flush()
                assignment = await claim_instant_slot(reservation, db)
                if assignment is None:
                    if not capacity.cloud_available:
                        # Lost the last slot. No provisioning has been requested.
                        user.reservation_count -= 1
                        await db.delete(reservation)
                        await db.flush()
                        exc = LocationCapacityError(code)
                        failure = BookingError(409, exc.code, str(exc))
                        continue
                    await db.commit()
                    await db.refresh(reservation)
            except IntegrityError:
                # A concurrent worker may have committed the same key.
                await db.rollback()
                if identity and (previous := await _replay(db, user_id, identity)):
                    return previous
                raise

            background_tasks.add_task(
                provision_reservation_background, reservation.id, settings.database_url,
            )
            return reservation

        assert failure is not None
        raise failure


async def end_booking(
    reservation: Reservation, user: User, db: AsyncSession, *, idempotent: bool = False,
) -> None:
    """End an authorized reservation once, even if a retry races the first call."""
    from app.services.timer import cancel_expiry_timer
    from app.routers.internal import clear_player_data

    reason = EndReason.OWNER if reservation.user_id == user.id else EndReason.ADMIN
    allowed = [ReservationStatus.ACTIVE, ReservationStatus.PROVISIONING]
    if idempotent:
        allowed.append(ReservationStatus.PENDING)
    # Only the winner runs teardown. Refresh to see a lease acquired since
    # the caller's ownership lookup, or the terminal state on repeated DELETE.
    result = await db.execute(
        update(Reservation)
        .where(Reservation.id == reservation.id, Reservation.status.in_(allowed))
        .values(
            status=ReservationStatus.ENDED, end_reason=reason,
            ended_at=datetime.now(timezone.utc), cloud_retry_pending=False,
        )
        .execution_options(synchronize_session=False)
    )
    was_active = reservation.status == ReservationStatus.ACTIVE
    await db.refresh(reservation)
    await db.commit()
    if not result.rowcount:
        if idempotent:
            return
        raise BookingError(400, "cannot_end", t("errors.cannot_end_status", status=reservation.status.value))

    cancel_expiry_timer(reservation.id)
    clear_player_data(reservation.reservation_number)
    await end_reservation_runtime(
        reservation, db, was_active=was_active, had_started=reservation.started_at is not None,
    )


async def provision_reservation_background(
    reservation_id: int,
    db_url: str,
):
    """Background task to provision instance for reservation with retry loop.

    Retries up to max_provision_attempts on transient failures (provider 5xx/429,
    unexpected exceptions). Non-retryable errors (4xx) immediately FAIL.
    If the reservation is cancelled (ENDED) during provisioning, the loop exits.
    """
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
    from sqlalchemy.pool import NullPool

    # This engine belongs to one background job. Don't retain idle
    # connections after the attempt or during the retry delay.
    engine = create_async_engine(db_url, poolclass=NullPool)
    async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    while True:
        async with async_session() as db:
            reservation = await get_reservation_by_id(reservation_id, db)
            if not reservation:
                return
            # Exit if reservation moved to a terminal or non-provisionable state
            if reservation.status not in (ReservationStatus.PENDING, ReservationStatus.PROVISIONING):
                return
            # A queued retry can outlive the reservation during the delay
            # or while the backend is offline.
            if (
                reservation.cloud_retry_pending
                and reservation.ends_at <= datetime.now(timezone.utc).replace(tzinfo=None)
            ):
                await end_reservation(reservation, db, end_reason=EndReason.EXPIRED)
                return

            result = await provision_reservation_runtime(reservation, db)
            if result:
                return  # Success

            # Re-read status after provisioning attempt
            await db.refresh(reservation)

            if reservation.status not in (ReservationStatus.PENDING, ReservationStatus.PROVISIONING):
                return

            # Check if max attempts exhausted
            if reservation.provision_attempts >= settings.max_provision_attempts:
                if not await update_provisioning_reservation(
                    reservation, db, status=ReservationStatus.FAILED,
                    failure_reason=public_failure_reason(
                        ReservationStatus.FAILED, reservation.provision_attempts,
                    ),
                ):
                    return
                await db.commit()
                logger.error(f"Reservation #{reservation.reservation_number} exhausted {reservation.provision_attempts} provision attempts")
                return

        # Wait before retrying (outside the DB session)
        logger.info(f"Retrying provisioning for reservation {reservation_id} in 5s (attempt {reservation.provision_attempts})")
        await asyncio.sleep(5)
