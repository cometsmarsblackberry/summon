"""Keep an ended reservation's cloud server until its logs are uploaded.

The agent copies the logs out of the game server's container and uploads them
once it is told that the reservation ended. That takes several seconds, and
deleting the server any sooner loses them.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import CloudInstance, Reservation


logger = logging.getLogger(__name__)

# How long to wait for an agent that never reports, such as one from before
# agents reported at all. An upload normally takes about 15 seconds.
UPLOAD_TIME_LIMIT = timedelta(seconds=60)
# Hourly providers bill another hour from the boundary on, so the server has
# to be deleted before it.
BILLING_MARGIN = timedelta(seconds=5)

# (agent instance_id, reservation number) -> the agent's report
_reports: dict[tuple[str, int], asyncio.Future] = {}
# CloudInstance.id -> the task that deletes the server after the upload
_deletions: dict[str, asyncio.Task] = {}


def is_configured() -> bool:
    """Whether agents get S3 storage to upload logs to."""
    settings = get_settings()
    return bool(
        settings.s3_endpoint
        and settings.s3_access_key
        and settings.s3_secret_key
        and settings.s3_bucket
    )


def is_waiting(cloud_id: str) -> bool:
    """Whether a server is only kept until its logs are uploaded."""
    return cloud_id in _deletions


def seconds_to_upload(instance: CloudInstance, now: datetime, *, hourly: bool) -> int:
    """How long the server can stay for its logs without costing another hour."""
    limit = UPLOAD_TIME_LIMIT
    if hourly and instance.created_at:
        from app.services.orchestrator import next_billing_boundary

        boundary = next_billing_boundary(instance.created_at, now)
        limit = min(limit, boundary - BILLING_MARGIN - now)
    return max(int(limit.total_seconds()), 0)


async def end_and_delete(
    reservation: Reservation,
    instance: CloudInstance,
    db: AsyncSession,
    *,
    hourly: bool,
) -> bool:
    """End the reservation on its server, then delete the server.

    Returns once the agent knows. A background task waits for the logs and
    deletes the server.
    """
    from app.routers.internal import send_to_agent
    from app.services.orchestrator import destroy_instance

    if is_waiting(instance.id):
        return True

    # Not every caller has saved the end yet, and deleting the server marks
    # reservations that still look active as cut short.
    await db.commit()

    now = datetime.now(timezone.utc)
    seconds = seconds_to_upload(instance, now, hourly=hourly) if is_configured() else 0
    key = (instance.instance_id, reservation.reservation_number)
    report = asyncio.get_running_loop().create_future()
    _reports[key] = report

    told = await send_to_agent(instance.instance_id, {
        "type": "reservation.end",
        "reservation_number": reservation.reservation_number,
        "delete_in_seconds": seconds,
    })
    if not told or seconds == 0:
        _reports.pop(key, None)
        return await destroy_instance(instance.id, db)

    task = asyncio.create_task(_delete_after_report(key, report, instance.id, seconds))
    _deletions[instance.id] = task
    task.add_done_callback(lambda _: _deletions.pop(instance.id, None))

    # If the app stops during the wait, the cleanup loop deletes the server.
    instance.billing_hour_ends_at = now.replace(tzinfo=None)  # naive for DB
    await db.commit()
    return True


def record_report(instance_id: str, data: dict) -> None:
    """Handle an agent's report that it is done with a reservation."""
    number = data.get("reservation_number")
    if not isinstance(number, int):
        return
    if data.get("error"):
        logger.warning(
            "Agent %s could not upload the logs of reservation #%s: %.300s",
            instance_id, number, data["error"],
        )
    report = _reports.get((instance_id, number))
    if report is not None and not report.done():
        report.set_result(None)


async def _delete_after_report(
    key: tuple[str, int], report: asyncio.Future, cloud_id: str, seconds: int,
) -> None:
    from app.database import async_session_maker
    from app.services.orchestrator import destroy_instance

    instance_id, number = key
    try:
        try:
            await asyncio.wait_for(report, seconds)
        except asyncio.TimeoutError:
            logger.warning(
                "Agent %s did not report on the logs of reservation #%s within %ss",
                instance_id, number, seconds,
            )
        async with async_session_maker() as db:
            # An admin may have deleted it meanwhile.
            if await db.get(CloudInstance, cloud_id) is not None:
                await destroy_instance(cloud_id, db)
    except Exception:
        logger.exception("Failed to delete %s, leaving it for cleanup", cloud_id)
    finally:
        _reports.pop(key, None)


async def cancel_all() -> None:
    """Stop waiting (used during shutdown)."""
    tasks = list(_deletions.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
