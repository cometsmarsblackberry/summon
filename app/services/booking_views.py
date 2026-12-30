"""Shared safe status and SDR join helpers for API v1 and Discord."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import IPv4Address

from app.models.reservation import Reservation, ReservationStatus

_SAFE_CONSOLE_PASSWORD_CHARS = frozenset(
    chr(c)
    for c in range(0x21, 0x7F)
    if chr(c) not in {'"', "'", ";", "\\", "`", "$", "<", ">", "|"}
)


@dataclass(frozen=True)
class SafeJoinDetails:
    address: str
    port: int
    password: str
    sourcetv_port: int | None = None
    sourcetv_password: str | None = None


def as_utc(value: datetime) -> datetime:
    """Normalize SQLite naive UTC datetimes to timezone-aware UTC."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def is_sdr_address(address: str | None) -> bool:
    """Return True only for strict Steam FakeIP addresses in 169.254.0.0/16."""
    if not address:
        return False
    try:
        return IPv4Address(address).is_link_local
    except ValueError:
        return False


def is_safe_console_password(password: str | None) -> bool:
    """Return True when password can be safely embedded in a TF2 console command."""
    if not password or len(password) > 64:
        return False
    return all(ch in _SAFE_CONSOLE_PASSWORD_CHARS for ch in password)


def get_safe_sdr_join_details(
    reservation: Reservation,
    *,
    now: datetime | None = None,
) -> SafeJoinDetails | None:
    """Return verified live SDR join details, or None if not safely joinable."""
    current = as_utc(now) if now is not None else datetime.now(timezone.utc)
    if (
        reservation.status != ReservationStatus.ACTIVE
        or reservation.ended_at is not None
        or as_utc(reservation.ends_at) <= current
        or not is_sdr_address(reservation.sdr_ip)
        or not 1 <= (reservation.sdr_port or 0) <= 65535
        or not reservation.password
    ):
        return None
    tv_port = None
    tv_password = None
    if 1 <= (reservation.sdr_tv_port or 0) <= 65535 and reservation.tv_password:
        tv_port = reservation.sdr_tv_port
        tv_password = reservation.tv_password
    return SafeJoinDetails(
        address=reservation.sdr_ip,
        port=reservation.sdr_port,
        password=reservation.password,
        sourcetv_port=tv_port,
        sourcetv_password=tv_password,
    )
