"""Reservation business logic."""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, func
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.reservation import Reservation, ReservationStatus
from app.models.instant import InstantAssignment, InstantSlot
from app.models.user import User
from app.utils.passwords import generate_motd_token, generate_password, generate_logsecret


logger = logging.getLogger(__name__)


async def get_next_reservation_number(db: AsyncSession) -> int:
    """Get the next sequential reservation number."""
    result = await db.execute(
        select(func.max(Reservation.reservation_number))
    )
    max_number = result.scalar_one_or_none()
    return (max_number or 0) + 1


async def create_reservation(
    user: User,
    location: str,
    duration_hours: int,
    first_map: str,
    db: AsyncSession,
    starts_at: Optional[datetime] = None,
    enable_direct_connect: bool = False,
    config_file: str | None = None,
    auto_config: bool = False,
    auto_config_league: str | None = None,
    enable_logs_tf_upload: bool = True,
    enable_demos_tf_upload: bool = True,
    enable_mge_logs_upload: bool = True,
    commit: bool = True,
) -> Reservation:
    """Create a new reservation.

    Args:
        user: Reservation owner
        location: Location code (e.g., 'santiago', 'seoul')
        duration_hours: Duration in hours (1-4)
        first_map: Initial map to load
        db: Database session
        starts_at: Optional scheduled start time (default: now)
        enable_direct_connect: Publish the server's address, and give the
            owner restricted RCON on it
        auto_config: Let the plugin pick the config; config_file is ignored
        auto_config_league: The region's league for Auto, an AUTO_LEAGUES key

    Returns:
        Created reservation
    """
    # Validate duration
    from app.services.settings import get_reservation_settings
    res_settings = await get_reservation_settings(db)
    max_hours = res_settings["max_duration_hours"]
    if duration_hours < 1 or duration_hours > max_hours:
        raise ValueError(f"Duration must be 1-{max_hours} hours")
    
    # Set times
    if starts_at is None:
        starts_at = datetime.now(timezone.utc)
    ends_at = starts_at + timedelta(hours=duration_hours, seconds=-15)
    
    # Get next reservation number
    reservation_number = await get_next_reservation_number(db)
    
    # Generate credentials
    reservation = Reservation(
        reservation_number=reservation_number,
        user_id=user.id,
        location=location,
        starts_at=starts_at,
        ends_at=ends_at,
        password=generate_password(8),
        rcon_password=generate_password(12),
        tv_password=generate_password(8),
        first_map=first_map,
        config_file=None if auto_config else config_file,
        auto_config=auto_config,
        auto_config_league=auto_config_league,
        auto_end=True,
        enable_direct_connect=enable_direct_connect,
        enable_rcon=enable_direct_connect,
        # Lobby sites ask for the password once, so it survives restarts.
        # Anyone who can reach the server can try it, but the gateway locks
        # out repeated failures, so its 12-character minimum is plenty.
        owner_rcon_password=generate_password(12) if enable_direct_connect else None,
        enable_logs_tf_upload=enable_logs_tf_upload,
        enable_demos_tf_upload=enable_demos_tf_upload,
        enable_mge_logs_upload=enable_mge_logs_upload,
        motd_token=generate_motd_token(),
        logsecret=generate_logsecret(32),
        plugin_api_key=generate_logsecret(32),
        status=ReservationStatus.PENDING,
    )
    
    db.add(reservation)
    
    # Increment user reservation count
    user.reservation_count += 1
    
    if commit:
        await db.commit()
        await db.refresh(reservation)
    else:
        # Reservation creation and runtime-capacity leasing share one request
        # transaction. Flush obtains the FK identity without leaving a pending
        # row behind if the final atomic Instant claim loses a race.
        await db.flush()
    
    logger.info(
        f"Created reservation #{reservation_number} for user {user.steam_id} "
        f"at {location}"
    )
    
    return reservation


async def end_reservation(
    reservation: Reservation,
    db: AsyncSession,
    status: ReservationStatus = ReservationStatus.ENDED,
    end_reason: str | None = None,
) -> None:
    """End a reservation.
    
    Args:
        reservation: Reservation to end
        db: Database session
        status: Final status (ENDED, CANCELLED, NO_SHOW)
        end_reason: Why it ended (an EndReason value)
    """
    if not reservation.can_be_ended:
        raise ValueError(f"Cannot end reservation in status {reservation.status}")
    
    reservation.status = status
    reservation.cloud_retry_pending = False
    reservation.ended_at = datetime.now(timezone.utc)
    reservation.end_reason = end_reason
    await db.commit()
    
    logger.info(
        f"Ended reservation #{reservation.reservation_number} with status {status.value}"
    )


async def get_user_active_reservation(
    user: User,
    db: AsyncSession,
) -> Optional[Reservation]:
    """Get user's current active reservation, if any."""
    result = await db.execute(
        select(Reservation)
        .where(Reservation.user_id == user.id)
        .where(Reservation.status.in_([
            ReservationStatus.PENDING,
            ReservationStatus.PROVISIONING,
            ReservationStatus.ACTIVE,
        ]))
    )
    return result.scalar_one_or_none()


async def get_reservation_by_id(
    reservation_id: int,
    db: AsyncSession,
) -> Optional[Reservation]:
    """Get reservation by ID."""
    result = await db.execute(
        select(Reservation).where(Reservation.id == reservation_id)
    )
    return result.scalar_one_or_none()


async def get_reservation_by_number(
    reservation_number: int,
    db: AsyncSession,
) -> Optional[Reservation]:
    """Get reservation by number."""
    result = await db.execute(
        select(Reservation).where(Reservation.reservation_number == reservation_number)
    )
    return result.scalar_one_or_none()


async def get_user_reservations(
    user: User,
    db: AsyncSession,
    limit: int = 20,
) -> list[Reservation]:
    """Get user's recent reservations."""
    result = await db.execute(
        select(Reservation)
        .where(Reservation.user_id == user.id)
        .options(
            selectinload(Reservation.instant_assignments)
            .selectinload(InstantAssignment.slot)
            .selectinload(InstantSlot.host)
        )
        .order_by(Reservation.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def get_user_recent_locations(
    user: User,
    db: AsyncSession,
) -> list[str]:
    """Get the location codes the user has reserved, most recently used first."""
    result = await db.execute(
        select(Reservation.location)
        .where(Reservation.user_id == user.id)
        .group_by(Reservation.location)
        .order_by(func.max(Reservation.created_at).desc())
    )
    return list(result.scalars().all())
