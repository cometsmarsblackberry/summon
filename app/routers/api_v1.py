"""Public discovery and private integration routes for Summon API v1."""

import hashlib
import json
from datetime import datetime, timezone
from functools import lru_cache
from ipaddress import IPv4Address
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response
from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.reservation import Reservation, ReservationStatus
from app.routers import api_catalog
from app.services.api_auth import ApiPrincipal, require_scope
from app.services.booking import (
    BookingError, BookingOptions, RequestIdentity, book_reservation, end_booking,
)
from app.services.failure_messages import public_failure_reason

PREFIX = "/api/v1"
router = APIRouter(prefix=PREFIX)
router.include_router(api_catalog.router)


class ReservationRequest(BookingOptions):
    model_config = ConfigDict(extra="forbid", strict=True)

    locations: list[Annotated[str, Field(min_length=1, max_length=32)]] = Field(
        min_length=1, max_length=16,
        description="Acceptable location codes, most preferred first.",
    )

    @field_validator("locations")
    @classmethod
    def unique_locations(cls, codes: list[str]) -> list[str]:
        if len(set(codes)) != len(codes):
            raise ValueError("Provide each location only once.")
        return codes


class ReservationInfo(BaseModel):
    id: int
    status_url: str
    status: ReservationStatus
    location: str
    starts_at: datetime
    ends_at: datetime
    first_map: str
    config_file: str | None
    auto_config: bool
    failure_reason: str | None


class SourceTVInfo(BaseModel):
    address: str
    port: int
    password: str


class JoinInfo(BaseModel):
    address: str
    port: int
    password: str
    sourcetv: SourceTVInfo | None = Field(description=(
        "How to watch on SourceTV. Null until the server "
        "reports its SourceTV port."
    ))


def _utc(value: datetime) -> datetime:
    # SQLite returns naive values even when we stored aware UTC datetimes.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _is_sdr_address(address: str | None) -> bool:
    # Both runtimes can store the host's public fallback address in sdr_ip.
    # Only Steam FakeIPs in 169.254.0.0/16 may be shared through this API.
    if not address:
        return False
    try:
        return IPv4Address(address).is_link_local
    except ValueError:
        return False


def _info(reservation: Reservation) -> ReservationInfo:
    # The website's owner response includes credentials. Build an explicit
    # status view here, including on creation and on idempotent replays.
    return ReservationInfo(
        id=reservation.id, status_url=f"{PREFIX}/reservations/{reservation.id}",
        status=reservation.status, location=reservation.location,
        starts_at=_utc(reservation.starts_at), ends_at=_utc(reservation.ends_at),
        first_map=reservation.first_map, config_file=reservation.config_file,
        auto_config=reservation.auto_config,
        failure_reason=public_failure_reason(reservation.status, reservation.provision_attempts),
    )


async def _owned_reservation(
    reservation_id: int, principal: ApiPrincipal, db: AsyncSession,
) -> Reservation:
    reservation = await db.scalar(select(Reservation).where(
        Reservation.id == reservation_id,
        Reservation.api_client_id == principal.client_id,
        Reservation.user_id == principal.user.id,
    ))
    if reservation is None:
        raise HTTPException(404, detail={
            "code": "reservation_not_found", "message": "Reservation not found.",
        })
    return reservation


@router.post("/reservations", status_code=202, tags=["reservations"])
async def create_booking(
    body: ReservationRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    idempotency_key: Annotated[str, Header(
        alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$",
    )],
    principal: ApiPrincipal = Depends(require_scope("create")),
    db: AsyncSession = Depends(get_db),
) -> ReservationInfo:
    """Reserve now. Retry the identical request with the same key after a timeout.

    If all requested locations are full, the response is HTTP 409 with code
    `capacity`. A temporary failure to refresh required Steam data returns
    HTTP 503 with code `steam_unavailable`.
    """
    if len(request.headers.getlist("idempotency-key")) != 1:
        raise HTTPException(400, detail={
            "code": "invalid_key", "message": "Supply one Idempotency-Key header.",
        })
    canonical = json.dumps(body.model_dump(), sort_keys=True, separators=(",", ":"))
    identity = RequestIdentity(
        client_id=principal.client_id,
        key_digest=hashlib.sha256(idempotency_key.encode()).hexdigest(),
        request_digest=hashlib.sha256(canonical.encode()).hexdigest(),
    )
    try:
        reservation = await book_reservation(
            body, body.locations, principal.user, db, background_tasks, identity=identity,
        )
    except BookingError as exc:
        detail = exc.detail
        if exc.code == "existing_reservation":
            # The other booking may belong to a different integration.
            detail["message"] = "This account already has an open reservation."
        elif exc.code == "location_capacity":
            detail = {"code": "capacity", "message": "No server is available in these locations."}
        raise HTTPException(exc.status, detail=detail, headers=exc.headers) from exc
    info = _info(reservation)
    response.headers["Location"] = info.status_url
    return info


@router.get("/reservations/{reservation_id}", tags=["reservations"])
async def booking_status(
    reservation_id: int,
    principal: ApiPrincipal = Depends(require_scope("read")),
    db: AsyncSession = Depends(get_db),
) -> ReservationInfo:
    """Poll a booking created by this client for this account."""
    return _info(await _owned_reservation(reservation_id, principal, db))


@router.get("/reservations/{reservation_id}/join", tags=["reservations"])
async def booking_join(
    reservation_id: int,
    principal: ApiPrincipal = Depends(require_scope("join")),
    db: AsyncSession = Depends(get_db),
) -> JoinInfo:
    """Return player and SourceTV connection details over Steam Datagram Relay.

    Without a relay address this returns HTTP 409 with code `not_joinable`,
    even when direct connections are enabled on the server.

    The player password lets anyone in, including as an undelayed spectator, so
    give it only to the players. SourceTV runs behind tv_delay and can be shown
    to spectators.
    """
    reservation = await _owned_reservation(reservation_id, principal, db)
    if (
        reservation.status != ReservationStatus.ACTIVE
        or reservation.ended_at is not None
        or _utc(reservation.ends_at) <= datetime.now(timezone.utc)
        or not _is_sdr_address(reservation.sdr_ip)
        or not 1 <= (reservation.sdr_port or 0) <= 65535
        or not reservation.password
    ):
        raise HTTPException(409, detail={
            "code": "not_joinable", "message": "The server is not available to join.",
        })
    sourcetv = None
    if 1 <= (reservation.sdr_tv_port or 0) <= 65535 and reservation.tv_password:
        sourcetv = SourceTVInfo(
            address=reservation.sdr_ip, port=reservation.sdr_tv_port,
            password=reservation.tv_password,
        )
    return JoinInfo(
        address=reservation.sdr_ip, port=reservation.sdr_port, password=reservation.password,
        sourcetv=sourcetv,
    )


@router.delete("/reservations/{reservation_id}", tags=["reservations"])
async def cancel_booking(
    reservation_id: int,
    principal: ApiPrincipal = Depends(require_scope("end")),
    db: AsyncSession = Depends(get_db),
) -> ReservationInfo:
    """Cancel a pending start or end the reservation. Repeating this is safe."""
    reservation = await _owned_reservation(reservation_id, principal, db)
    await end_booking(reservation, principal.user, db, idempotent=True)
    return _info(reservation)


@router.get("/openapi.json", include_in_schema=False)
@lru_cache(maxsize=1)
def integration_schema() -> dict:
    """Keep operator, agent and website routes out of the integration schema."""
    return get_openapi(title="Summon API", version="1.0.0", routes=router.routes)
