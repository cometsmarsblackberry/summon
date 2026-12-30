"""Instance orchestration - manages cloud instance lifecycle."""

import asyncio
import base64
import hashlib
import json
import logging
import math
import weakref
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Optional
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.instance import CloudCreationAttempt, CloudInstance, EnabledLocation, LocationProvider, Provider
from app.models.reservation import EndReason, Reservation, ReservationStatus
from app.services.cloud_provider import (
    CloudCreationUncertain, CloudProviderError, default_instance_plan, get_cloud_client,
)
from app.services.cloud_creation import (
    AGENT_CONNECT_TIMEOUT, reconcile_creation_attempt, record_created_instance,
)
from app.services.competitive_configs import startup_config_file
from app.services.failure_messages import public_failure_reason
from app.services.mge_logs import mge_logs_upload_url
from app.services.provider_priority import (
    get_providers_for_location,
    is_provider_suspended,
    record_provider_failure,
    record_provider_success,
)
from app.services.runtime import update_provisioning_reservation


logger = logging.getLogger(__name__)
settings = get_settings()
_AGENT_BINARY_PATH = Path(__file__).resolve().parents[2] / "static" / "tf2-agent"

# A handover extends billing to the new reservation's end; stay clear of the
# cleanup that destroys servers in the last minutes of their billing hour.
HANDOVER_BILLING_MARGIN = timedelta(minutes=5)

# Not worth keeping a server for less than this: the cleanup deletes it in the
# last two minutes of its billing hour, and it first has to upload its logs.
WARM_POOL_MIN_TIME = timedelta(minutes=3)

_cloud_instance_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


def cloud_instance_lock(cloud_id: str) -> asyncio.Lock:
    """Serialize handing over a booting server with its readiness and failure handling."""
    lock = _cloud_instance_locks.get(cloud_id)
    if lock is None:
        lock = asyncio.Lock()
        _cloud_instance_locks[cloud_id] = lock
    return lock


def next_billing_boundary(created_at: datetime, now: datetime) -> datetime:
    """Return when the hourly billing period running at `now` ends (UTC-aware)."""
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    elapsed_hours = (now - created_at).total_seconds() / 3600
    return created_at + timedelta(hours=max(1, math.ceil(elapsed_hours)))


def can_join_warm_pool(instance: CloudInstance, now: datetime) -> bool:
    """Whether enough of the billing hour is left to keep the server for reuse."""
    return bool(
        instance.created_at
        and next_billing_boundary(instance.created_at, now) > now + WARM_POOL_MIN_TIME
    )


async def get_admin_steam_ids(db: AsyncSession) -> list[str]:
    """Admin Steam IDs (Steam2 format) for the server's SM_ADMINS."""
    from app.models.user import User
    from app.utils.steam import steamid64_to_steamid2
    result = await db.execute(select(User.steam_id).where(User.is_admin == True))
    return [steamid64_to_steamid2(row[0]) for row in result.all()]


@lru_cache(maxsize=1)
def _agent_binary_sha256() -> str:
    """Return the embedded agent digest used to bypass stale CDN objects."""
    try:
        return hashlib.sha256(_AGENT_BINARY_PATH.read_bytes()).hexdigest()
    except OSError as exc:
        raise CloudProviderError(
            "TF2 agent binary is missing from the web image"
        ) from exc


async def is_hourly_billing(location_code: str, db: AsyncSession) -> bool:
    """Check if a location uses hourly billing by looking up its provider."""
    loc_result = await db.execute(
        select(EnabledLocation).where(EnabledLocation.code == location_code)
    )
    loc = loc_result.scalar_one_or_none()
    if not loc:
        return False
    provider_result = await db.execute(
        select(Provider).where(Provider.code == loc.provider)
    )
    provider = provider_result.scalar_one_or_none()
    return provider is not None and provider.billing_model == "hourly"


def generate_ignition_config(
    instance_id: str,
    auth_token: str,
    reservation: Reservation,
    owner_steam_id: str = "",
    owner_name: str = "",
    location_city: str = "",
    container_image: str = "",
    fastdl_url: str = "",
) -> str:
    """Generate Ignition config for Fedora CoreOS instance.

    This config only contains bootstrap credentials (backend URL, auth token,
    instance ID). All sensitive reservation config (passwords, API keys) is
    sent via the authenticated WebSocket after the agent connects.

    Returns:
        Base64-encoded Ignition JSON config
    """
    # Construct WebSocket URL
    base_host = settings.base_url.replace('http://', '').replace('https://', '')
    ws_protocol = "wss" if settings.base_url.startswith("https") else "ws"
    ws_url = f"{ws_protocol}://{base_host}/internal/ws/agent/{instance_id}"

    # Fingerprint the URL so a CDN cannot serve an older agent (or a cached
    # not-found response) after the web image changes.
    agent_url = (
        f"{settings.base_url}/static/tf2-agent"
        f"?sha256={_agent_binary_sha256()}"
    )

    ignition_config = {
        "ignition": {
            "version": "3.4.0"
        },
        **({"passwd": {
            "users": [
                {
                    "name": "core",
                    "sshAuthorizedKeys": [settings.ssh_pubkey]
                }
            ]
        }} if settings.ssh_pubkey else {}),
        "systemd": {
            "units": [
                {
                    "name": "tf2-agent.service",
                    "enabled": True,
                    "contents": f"""[Unit]
Description=TF2 Server Agent
After=network-online.target user@1000.service
Wants=network-online.target
Requires=user@1000.service
StartLimitIntervalSec=0

[Service]
Type=simple
User=core
Environment=XDG_RUNTIME_DIR=/run/user/1000
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus
	Environment=AGENT_MODE=cloud
	Environment=BACKEND_URL={ws_url}
	Environment=AUTH_TOKEN={auth_token}
	Environment=INSTANCE_ID={instance_id}
	Environment=RESERVATION_ID={reservation.id}
	Environment=HEARTBEAT_INTERVAL_SEC={settings.agent_heartbeat_interval_sec}
	ExecStartPre=/usr/bin/loginctl enable-linger core
	ExecStartPre=/usr/bin/curl --fail --location --retry 5 --retry-connrefused --retry-delay 5 --output /home/core/tf2-agent.download {agent_url}
	ExecStartPre=/usr/bin/chmod 0755 /home/core/tf2-agent.download
	ExecStartPre=/usr/bin/mv /home/core/tf2-agent.download /home/core/tf2-agent
	ExecStartPre=/usr/bin/chcon -t bin_t /home/core/tf2-agent
	ExecStart=/home/core/tf2-agent
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""
                },
                {
                    "name": "zincati.service",
                    "mask": True,
                },
                # Disposable game servers never install firmware updates; the
                # refresh only wakes fwupd and takes CPU and memory from SRCDS.
                {
                    "name": "fwupd-refresh.timer",
                    "mask": True,
                },
                {
                    "name": "create-swap.service",
                    "enabled": True,
                    "contents": """[Unit]
Description=Create and enable swap file
After=local-fs.target
Before=tf2-agent.service

[Service]
Type=oneshot
ExecStart=/bin/bash -c 'if [ ! -f /var/swapfile ]; then fallocate -l 2G /var/swapfile && chmod 600 /var/swapfile && mkswap /var/swapfile && swapon /var/swapfile; else swapon /var/swapfile 2>/dev/null || true; fi'
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""
                },
                # Bring SMT siblings online when the hypervisor exposes
                # vCPUs as sibling threads and the guest has disabled them.
                {
                    "name": "enable-smt.service",
                    "enabled": True,
                    "contents": """[Unit]
Description=Bring vCPUs parked by mitigations=auto,nosmt online
Before=tf2-agent.service

[Service]
Type=oneshot
ExecStart=/bin/bash -c 'if grep -qsx off /sys/devices/system/cpu/smt/control; then echo on > /sys/devices/system/cpu/smt/control; fi'
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""
                }
            ]
        },
        "storage": {
            "files": [
                {
                    "path": "/etc/sysctl.d/99-swappiness.conf",
                    "contents": {
                        "source": "data:,vm.swappiness%3D10%0Avm.dirty_ratio%3D10%0Avm.dirty_background_ratio%3D5%0Anet.core.rmem_max%3D4194304%0Anet.core.wmem_max%3D4194304%0Anet.core.rmem_default%3D262144%0Anet.core.wmem_default%3D262144%0Anet.core.netdev_max_backlog%3D2000%0A"
                    },
                    "mode": 0o644,
                }
            ]
        },
    }

    # Return base64 encoded JSON
    return base64.b64encode(json.dumps(ignition_config).encode()).decode()


def reservation_motd_url(motd_token: str) -> str:
    """Return the in-game MOTD page URL for a reservation's MOTD token."""
    return f"{settings.base_url}/motd/{motd_token}"


def build_reservation_config(
    reservation: Reservation,
    owner_steam_id: str = "",
    owner_name: str = "",
    location_city: str = "",
    container_image: str = "",
    fastdl_url: str = "",
    auth_token: str = "",
    instance_id: str = "",
    admin_steam_ids: list[str] | None = None,
) -> dict:
    """Build the full reservation config dict sent to agents via WebSocket.

    This includes the reservation credentials omitted from the Ignition
    bootstrap config.
    """
    return {
        "reservation_id": reservation.id,
        "reservation_number": reservation.reservation_number,
        "location": reservation.location,
        "location_city": location_city,
        "password": reservation.password,
        "rcon_password": reservation.rcon_password,
        "tv_password": reservation.tv_password,
        "first_map": reservation.first_map,
        "config_file": startup_config_file(reservation),
        "logsecret": reservation.logsecret,
        "owner_steam_id": owner_steam_id,
        "owner_name": owner_name,
        "ends_at": int(reservation.ends_at.timestamp()),
        "backend_url": settings.base_url,
        "internal_api_key": reservation.plugin_api_key,
        "enable_direct_connect": reservation.enable_direct_connect,
        "enable_rcon": bool(
            getattr(reservation, "enable_rcon", False)
            and getattr(reservation, "owner_rcon_password", None)
        ),
        "owner_rcon_password": getattr(reservation, "owner_rcon_password", None) or "",
        "enable_logs_tf_upload": reservation.enable_logs_tf_upload,
        "enable_demos_tf_upload": reservation.enable_demos_tf_upload,
        "enable_mge_logs_upload": bool(getattr(reservation, "enable_mge_logs_upload", True)),
        "container_image": container_image,
        "demos_tf_apikey": settings.demos_tf_apikey,
        "logs_tf_apikey": settings.logs_tf_apikey,
        # Empty unless both MGE_LOGS_URL and MGE_LOGS_APIKEY are set.
        "mge_logs_upload_url": mge_logs_upload_url(),
        "mge_logs_apikey": settings.mge_logs_apikey.strip() if mge_logs_upload_url() else "",
        "server_settings": {
            "fastdl_url": fastdl_url or settings.fastdl_url,
            "hostname_format": settings.tf2_hostname_format.replace("{site_name}", settings.site_name),
        },
        "auth_token": auth_token,
        "instance_id": instance_id,
        "motd_url": reservation_motd_url(reservation.motd_token),
        "admin_steam_ids": admin_steam_ids or [],
        "s3_config": {
            "endpoint": settings.s3_endpoint,
            "access_key": settings.s3_access_key,
            "secret_key": settings.s3_secret_key,
            "bucket": settings.s3_bucket,
            "region": settings.s3_region,
        },
    }


async def _fail_provisioning(reservation: Reservation, db: AsyncSession) -> None:
    await update_provisioning_reservation(
        reservation, db, status=ReservationStatus.FAILED,
        failure_reason=public_failure_reason(ReservationStatus.FAILED, reservation.provision_attempts),
    )
    await db.commit()


async def provision_instance_for_reservation(
    reservation: Reservation,
    db: AsyncSession,
) -> Optional[CloudInstance]:
    """Create a cloud instance for a reservation.

    Tries providers in priority order (from LocationProvider table).
    For each provider, first checks the warm pool, then tries creating new.
    On API failure, records the failure and falls back to the next provider.

    Args:
        reservation: The reservation needing an instance
        db: Database session

    Returns:
        CloudInstance if successful, None if all providers failed
    """
    # An uncertain POST must be reconciled before *any* retry or provider
    # failover. This database guard also survives process restarts.
    pending = (await db.execute(select(CloudCreationAttempt).where(
        CloudCreationAttempt.reservation_id == reservation.id
    ))).scalar_one_or_none()
    if pending:
        client = get_cloud_client("vultr")
        if client:
            return await reconcile_creation_attempt(pending, client, db)
        logger.error("Vultr unavailable for unresolved creation attempt %s", pending.id)
        return None

    existing = (await db.execute(select(CloudInstance).where(
        CloudInstance.current_reservation_id == reservation.id
    ))).scalar_one_or_none()
    if existing:
        return existing

    # Look up location metadata
    loc_result = await db.execute(
        select(EnabledLocation).where(EnabledLocation.code == reservation.location)
    )
    loc_record = loc_result.scalar_one_or_none()
    if not loc_record:
        logger.error(
            "Location '%s' is not configured correctly for reservation #%s",
            reservation.location,
            reservation.reservation_number,
        )
        await _fail_provisioning(reservation, db)
        return None

    # Get ordered providers for this location
    location_providers = await get_providers_for_location(reservation.location, db)

    # Fallback: if no LocationProvider entries exist, use legacy EnabledLocation fields
    if not location_providers and loc_record.provider and loc_record.provider_region:
        logger.warning(f"No location_providers for '{reservation.location}', using legacy EnabledLocation fields")
        location_providers = [LocationProvider(
            location_code=reservation.location,
            provider_code=loc_record.provider,
            provider_region=loc_record.provider_region,
            priority=0,
            enabled=True,
            instance_plan=loc_record.instance_plan,
            region_instance_limit=loc_record.region_instance_limit,
        )]

    if not location_providers:
        logger.error(
            "No providers configured for reservation #%s at location '%s'",
            reservation.reservation_number,
            reservation.location,
        )
        await _fail_provisioning(reservation, db)
        return None

    # Load shared data needed across all provider attempts
    from app.models.user import User
    user_result = await db.execute(
        select(User).where(User.id == reservation.user_id)
    )
    owner_user = user_result.scalar_one_or_none()
    owner_steam_id = owner_user.steam_id if owner_user else ""
    owner_name = owner_user.display_name if owner_user else ""
    location_city = loc_record.city if loc_record.city else reservation.location

    from app.services.settings import get_container_image, get_fastdl_url
    fastdl_url = await get_fastdl_url(db)
    container_image = await get_container_image(db)

    # Update reservation status and increment attempt counter
    if not await update_provisioning_reservation(
        reservation, db, status=ReservationStatus.PROVISIONING,
        cloud_retry_pending=False, provision_attempts=Reservation.provision_attempts + 1,
    ):
        return None
    await db.commit()

    # Generate auth token and instance ID for this attempt
    from app.utils.passwords import generate_logsecret
    auth_token = generate_logsecret(32)

    import time
    unique_suffix = hex(int(time.time()))[2:]
    instance_id = f"tf2-{reservation.reservation_number}-{unique_suffix}"

    # Keep logging safe if a failed database commit expires ORM attributes.
    reservation_number = reservation.reservation_number
    # Try each provider in priority order
    last_error: Optional[Exception] = None
    all_suspended = True

    for loc_provider in location_providers:
        provider_code = loc_provider.provider_code
        provider_region = loc_provider.provider_region

        # Skip suspended providers (but track if ALL are suspended)
        if is_provider_suspended(reservation.location, provider_code):
            logger.info(f"Skipping suspended provider {provider_code} for {reservation.location}")
            continue
        all_suspended = False

        client = get_cloud_client(provider_code)
        if not client:
            logger.warning(f"Provider '{provider_code}' not configured (no API key?), skipping")
            continue

        from app.models.instance import Provider
        provider_result = await db.execute(
            select(Provider).where(Provider.code == provider_code)
        )
        provider_record = provider_result.scalar_one_or_none()

        # Check warm pool for this specific provider. A warm or booting
        # agent was downloaded when its server was created, so it may be too
        # old to run the RCON gateway.
        require_rcon = bool(getattr(reservation, "enable_rcon", False))
        warm_instance = await get_warm_instance(
            reservation.location, db, provider_code=provider_code, require_rcon=require_rcon,
        )
        if warm_instance:
            result = await _reuse_warm_instance(
                warm_instance, reservation, client, loc_provider,
                auth_token, instance_id, location_city, container_image,
                owner_steam_id, owner_name, fastdl_url, db,
            )
            if result:
                record_provider_success(reservation.location, provider_code)
                return result

        # Then a server still booting for a reservation cancelled before it
        # was ready: it is further along than a new one would be.
        booting_instance = await get_booting_instance(
            reservation.location, db, provider_code=provider_code, require_rcon=require_rcon,
        )
        if booting_instance:
            result = None
            async with cloud_instance_lock(booting_instance.id):
                # Recheck under the lock: it may have become ready or failed meanwhile.
                booting_instance = await get_booting_instance(
                    reservation.location, db, provider_code=provider_code,
                    cloud_id=booting_instance.id, require_rcon=require_rcon,
                )
                if booting_instance:
                    logger.info(
                        "Handing booting instance %s (%s) to reservation #%s",
                        booting_instance.id, booting_instance.instance_id, reservation_number,
                    )
                    result = await _reuse_warm_instance(
                        booting_instance, reservation, client, loc_provider,
                        auth_token, instance_id, location_city, container_image,
                        owner_steam_id, owner_name, fastdl_url, db,
                    )
            if result:
                record_provider_success(reservation.location, provider_code)
                return result

        # No warm or booting instance — create a new one with this provider
        # A previous provider call or the pool lookup may have outlived the booking.
        await db.refresh(reservation, attribute_names=["status"])
        if reservation.status != ReservationStatus.PROVISIONING:
            return None
        try:
            result = await _create_new_instance(
                reservation, client, loc_provider, provider_record,
                auth_token, instance_id, location_city, container_image,
                owner_steam_id, owner_name, fastdl_url, db,
            )
            if result:
                record_provider_success(reservation.location, provider_code)
                return result
        except CloudCreationUncertain:
            logger.warning(
                "Creation outcome unknown for reservation #%s; reconciling before any retry",
                reservation_number,
            )
            return None
        except CloudProviderError as e:
            logger.error(f"Provider {provider_code} failed for {reservation.location}: {e}")
            record_provider_failure(reservation.location, provider_code)
            last_error = e
            # Continue to next provider regardless of error type —
            # a 4xx from Vultr might succeed on Gcore
            continue
        except Exception as e:
            logger.exception(f"Unexpected error with provider {provider_code}: {e}")
            record_provider_failure(reservation.location, provider_code)
            last_error = e
            continue

    # All providers exhausted
    if all_suspended:
        # All providers are suspended — leave as PROVISIONING so caller retries
        # (suspensions expire, so a retry after some time may succeed)
        logger.warning(f"All providers suspended for {reservation.location}, will retry")
        return None

    if last_error and isinstance(last_error, CloudProviderError):
        is_retryable = last_error.status_code >= 500 or last_error.status_code == 429
        if not is_retryable and len(location_providers) == 1:
            # Single provider with non-retryable error — fail immediately
            await _fail_provisioning(reservation, db)
            return None

    # Leave as PROVISIONING for caller to retry (transient failure or multi-provider)
    return None


async def _reuse_warm_instance(
    warm_instance: CloudInstance,
    reservation: Reservation,
    client,
    loc_provider: LocationProvider,
    auth_token: str,
    instance_id: str,
    location_city: str,
    container_image: str,
    owner_steam_id: str,
    owner_name: str,
    fastdl_url: str,
    db: AsyncSession,
) -> Optional[CloudInstance]:
    """Reuse a warm pool instance for a new reservation.

    Returns None without changing anything if another reservation claimed the
    instance after it was looked up.
    """
    logger.info(f"Reusing warm pool instance {warm_instance.id} ({loc_provider.provider_code}) for {reservation.location}")

    old_agent_id = warm_instance.instance_id

    new_billing_end = reservation.ends_at + timedelta(minutes=5)
    if new_billing_end.tzinfo is not None:
        new_billing_end = new_billing_end.replace(tzinfo=None)

    # Provisioning tasks run concurrently, so claim the instance only if it is
    # still as it was found. Every claim gives it a new agent ID, so a claim in
    # between always changes at least that.
    previous_reservation_id = warm_instance.current_reservation_id
    claim = await db.execute(
        update(CloudInstance)
        .where(
            CloudInstance.id == warm_instance.id,
            CloudInstance.instance_id == old_agent_id,
            CloudInstance.is_available == warm_instance.is_available,
            select(Reservation.id).where(
                Reservation.id == reservation.id,
                Reservation.status == ReservationStatus.PROVISIONING,
            ).exists(),
            CloudInstance.current_reservation_id.is_(None)
            if previous_reservation_id is None
            else CloudInstance.current_reservation_id == previous_reservation_id,
        )
        .values(
            is_available=False,
            available_since=None,
            current_reservation_id=reservation.id,
            auth_token=auth_token,
            instance_id=instance_id,
            agent_connect_deadline=None,
            billing_hour_ends_at=new_billing_end,
        )
        .execution_options(synchronize_session=False)
    )
    if claim.rowcount != 1:
        logger.info(
            "Instance %s was claimed by another reservation; not reusing it for #%s",
            warm_instance.id, reservation.reservation_number,
        )
        return None

    reservation.instance_id = warm_instance.id
    await db.commit()
    await db.refresh(warm_instance)

    # Manage Gcore security groups for direct connect and RCON
    from app.services.gcore import GcoreClient, DIRECT_CONNECT_SG_NAME, RCON_SG_NAME
    if isinstance(client, GcoreClient):
        region_id = int(loc_provider.provider_region)
        if reservation.enable_direct_connect:
            await client.ensure_direct_connect_security_group(region_id)
            await client.add_security_group_to_instance(
                warm_instance.id, region_id, DIRECT_CONNECT_SG_NAME
            )
        else:
            await client.remove_security_group_from_instance(
                warm_instance.id, region_id, DIRECT_CONNECT_SG_NAME
            )
        if getattr(reservation, "enable_rcon", False):
            await client.ensure_rcon_security_group(region_id)
            await client.add_security_group_to_instance(
                warm_instance.id, region_id, RCON_SG_NAME
            )
        else:
            await client.remove_security_group_from_instance(
                warm_instance.id, region_id, RCON_SG_NAME
            )

    reconfigure_data = build_reservation_config(
        reservation=reservation,
        owner_steam_id=owner_steam_id,
        owner_name=owner_name,
        location_city=location_city,
        container_image=container_image,
        fastdl_url=fastdl_url,
        auth_token=auth_token,
        instance_id=instance_id,
        admin_steam_ids=await get_admin_steam_ids(db),
    )

    from app.routers.internal import send_reconfigure_command, connected_agents, reassign_agent_instance_id
    if old_agent_id and old_agent_id in connected_agents:
        await send_reconfigure_command(old_agent_id, reconfigure_data)
        logger.info(f"Sent reconfigure command to agent {old_agent_id}")
        if reassign_agent_instance_id(old_agent_id, instance_id):
            logger.info(f"Reassigned agent: {old_agent_id} -> {instance_id}")
        else:
            logger.warning(f"Failed to reassign agent {old_agent_id} -> {instance_id}")
    else:
        logger.warning(f"No connected agent found for warm instance {warm_instance.id}, agent may reconnect")

    logger.info(f"Reused warm pool instance {warm_instance.id} for reservation #{reservation.reservation_number}")
    return warm_instance


async def _create_new_instance(
    reservation: Reservation,
    client,
    loc_provider: LocationProvider,
    provider_record,
    auth_token: str,
    instance_id: str,
    location_city: str,
    container_image: str,
    owner_steam_id: str,
    owner_name: str,
    fastdl_url: str,
    db: AsyncSession,
) -> Optional[CloudInstance]:
    """Create a brand new cloud instance with the given provider.

    Raises CloudProviderError or Exception on failure (caller handles fallback).
    """
    label = f"{settings.site_name} #{reservation.reservation_number}"
    provider_plan = provider_record.instance_plan if provider_record else None

    create_kwargs: dict = dict(
        region=loc_provider.provider_region,
        label=label,
        user_data=generate_ignition_config(
            instance_id=instance_id,
            auth_token=auth_token,
            reservation=reservation,
            owner_steam_id=owner_steam_id,
            owner_name=owner_name,
            location_city=location_city,
            container_image=container_image,
            fastdl_url=fastdl_url,
        ),
        hostname=f"tf2-{reservation.reservation_number}",
        plan=loc_provider.instance_plan or provider_plan or None,
    )

    from app.services.gcore import GcoreClient
    if isinstance(client, GcoreClient) and reservation.enable_direct_connect:
        region_id = int(loc_provider.provider_region)
        security_groups = [await client.ensure_direct_connect_security_group(region_id)]
        if getattr(reservation, "enable_rcon", False):
            security_groups.append(await client.ensure_rcon_security_group(region_id))
        create_kwargs["security_groups"] = security_groups

    if loc_provider.provider_code == "vultr":
        attempt = CloudCreationAttempt(
            id=f"summon-create-{uuid4().hex}",
            reservation_id=reservation.id,
            instance_id=instance_id,
            auth_token=auth_token,
            region=loc_provider.provider_region,
        )
        db.add(attempt)
        try:
            await db.commit()  # Persist ownership *before* the network side effect.
        except Exception as exc:
            # A concurrent worker may already own this reservation's intent.
            # Do not bypass that guard by falling back to another provider.
            await db.rollback()
            raise CloudCreationUncertain("Unable to claim Vultr creation attempt") from exc
        create_kwargs["creation_key"] = attempt.id
        try:
            cloud_instance_data = await client.create_instance(**create_kwargs)
        except CloudCreationUncertain:
            raise  # Keep intent; neither retry nor fail over.
        except Exception:
            # VultrClient wraps every uncertain POST outcome. Other failures
            # here are preflight failures or definitive provider rejections.
            await db.delete(attempt)
            await db.commit()
            raise
        try:
            return await record_created_instance(attempt, cloud_instance_data, db)
        except Exception as exc:
            await db.rollback()
            raise CloudCreationUncertain("Unable to persist created Vultr instance") from exc

    cloud_instance_data = await client.create_instance(**create_kwargs)

    now = datetime.now(timezone.utc).replace(tzinfo=None)

    cloud_instance = CloudInstance(
        id=cloud_instance_data.id,
        instance_id=instance_id,
        location=reservation.location,
        provider_code=loc_provider.provider_code,
        provider_region=loc_provider.provider_region,
        shape=cloud_instance_data.plan,
        ip_address=cloud_instance_data.main_ip if cloud_instance_data.main_ip and cloud_instance_data.main_ip != "0.0.0.0" else None,
        status=cloud_instance_data.status,
        auth_token=auth_token,
        current_reservation_id=reservation.id,
        agent_connect_deadline=now + AGENT_CONNECT_TIMEOUT,
        billing_hour_ends_at=now + timedelta(hours=1),
    )
    db.add(cloud_instance)
    reservation.instance_id = cloud_instance_data.id
    await db.commit()

    logger.info(
        f"Provisioned new instance {cloud_instance_data.id} via {loc_provider.provider_code} "
        f"for reservation #{reservation.reservation_number}"
    )
    return cloud_instance


async def destroy_instance(instance_id: str, db: AsyncSession) -> bool:
    """Destroy a cloud instance.

    Args:
        instance_id: Cloud provider instance ID (CloudInstance.id)
        db: Database session

    Returns:
        True if destroyed successfully
    """
    # Look up instance to determine its provider
    result = await db.execute(
        select(CloudInstance).where(CloudInstance.id == instance_id)
    )
    instance = result.scalar_one_or_none()

    # Determine provider from the instance record, falling back to location lookup
    provider_code = "vultr"  # fallback default
    provider_region = None
    if instance:
        if instance.provider_code:
            provider_code = instance.provider_code
            provider_region = instance.provider_region
        else:
            # Legacy instance without provider_code — look up from location
            loc_result = await db.execute(
                select(EnabledLocation).where(EnabledLocation.code == instance.location)
            )
            loc = loc_result.scalar_one_or_none()
            if loc:
                provider_code = loc.provider
                provider_region = loc.provider_region

    client = get_cloud_client(provider_code)
    if not client:
        logger.error(f"Cloud provider '{provider_code}' not configured, cannot destroy instance")
        return False

    try:
        await client.destroy_instance(instance_id, region=provider_region)
        logger.info(f"Destroyed instance {instance_id}")

    except CloudProviderError as e:
        if e.status_code == 404:
            # Instance already deleted on provider - proceed with DB cleanup
            logger.info(f"Instance {instance_id} already deleted (404), cleaning up database")
        else:
            logger.error(f"Failed to destroy instance {instance_id}: {e}")
            return False

    # Remove from database and update any associated reservation
    if instance:
        # Find and update any active reservations associated with this instance
        # (There may be multiple due to warm pool reuse, but only one should be ACTIVE)
        reservation_result = await db.execute(
            select(Reservation)
            .where(Reservation.instance_id == instance_id)
            .where(Reservation.status == ReservationStatus.ACTIVE)
        )
        for reservation in reservation_result.scalars().all():
            reservation.status = ReservationStatus.ENDED
            reservation.ended_at = datetime.now(timezone.utc)
            reservation.end_reason = EndReason.SERVER_REMOVED
            from app.services.timer import cancel_expiry_timer
            cancel_expiry_timer(reservation.id)
            logger.info(f"Marked reservation #{reservation.reservation_number} as ended (instance destroyed)")

        await db.delete(instance)
        await db.commit()

    return True


async def get_enabled_locations(db: AsyncSession) -> list[EnabledLocation]:
    """Get enabled locations, including locations served only by Instant hosts."""
    result = await db.execute(
        select(EnabledLocation)
        .where(EnabledLocation.enabled == True)
        .order_by(EnabledLocation.display_order)
    )
    return list(result.scalars().all())


async def seed_default_locations(db: AsyncSession) -> None:
    """Seed default locations, adding any missing ones."""
    default_locations = []

    existing = await db.execute(select(EnabledLocation.code))
    existing_codes = {row[0] for row in existing.all()}

    added = []
    for location in default_locations:
        if location.code not in existing_codes:
            db.add(location)
            added.append(location.code)

    if added:
        await db.commit()
        logger.info(f"Seeded locations: {', '.join(added)}")


async def seed_default_providers(db: AsyncSession) -> None:
    """Seed default providers, adding any missing ones."""
    from app.models.instance import Provider

    default_providers = [
        Provider(code="vultr", name="Vultr", billing_model="hourly", enabled=True, display_order=1),
        Provider(code="gcore", name="Gcore", billing_model="per_second", enabled=False, display_order=2),
        Provider(code="zenlayer", name="Zenlayer", billing_model="per_second", enabled=False, display_order=4),
    ]
    for provider in default_providers:
        provider.instance_plan = default_instance_plan(provider.code)

    existing = await db.execute(select(Provider.code))
    existing_codes = {row[0] for row in existing.all()}

    added = []
    for provider in default_providers:
        if provider.code not in existing_codes:
            db.add(provider)
            added.append(provider.code)

    if added:
        await db.commit()
        logger.info(f"Seeded providers: {', '.join(added)}")

async def seed_default_maps(db: AsyncSession):
    """Seed the default map pool if none exist."""
    from app.models.instance import GameMap
    from sqlalchemy import func

    result = await db.execute(select(func.count(GameMap.id)))
    if result.scalar_one() > 0:
        return  # Maps already exist

    default_maps = [
        GameMap(name="cp_badlands", display_name="cp_badlands", enabled=True, display_order=1),
    ]

    for map_entry in default_maps:
        db.add(map_entry)

    await db.commit()
    logger.info("Seeded default maps")


async def release_to_warm_pool(instance_id: str, db: AsyncSession) -> bool:
    """Release an instance to the warm pool instead of destroying it.

    Args:
        instance_id: Cloud provider instance UUID
        db: Database session

    Returns:
        True if released successfully
    """
    result = await db.execute(
        select(CloudInstance).where(CloudInstance.id == instance_id)
    )
    instance = result.scalar_one_or_none()

    if not instance:
        logger.warning(f"Instance {instance_id} not found, cannot release to warm pool")
        return False

    # Recalculate the real billing hour boundary from creation time.
    # During reservations, billing_hour_ends_at gets extended to protect
    # the active session — but on release we need the actual billing boundary.
    now = datetime.now(timezone.utc)
    if instance.created_at:
        # Hourly providers bill in 1-hour increments from creation time.
        billing_end = next_billing_boundary(instance.created_at, now)
        instance.billing_hour_ends_at = billing_end.replace(tzinfo=None)  # naive for DB

        if not can_join_warm_pool(instance, now):
            logger.info(f"Instance {instance_id} billing hour is almost over, destroying instead of warming")
            await db.commit()
            return await destroy_instance(instance_id, db)

        logger.info(f"Instance {instance_id} next billing boundary: {billing_end} ({int((billing_end - now).total_seconds() / 60)}min left)")
    else:
        # No creation time — can't calculate boundary, destroy to be safe
        logger.warning(f"Instance {instance_id} has no created_at, destroying")
        return await destroy_instance(instance_id, db)

    # Send stop command to agent to clean up container
    from app.routers.internal import send_container_stop
    agent_instance_id = instance.instance_id  # The ID the agent uses
    stop_sent = await send_container_stop(agent_instance_id)
    if stop_sent:
        logger.info(f"Sent stop command to agent {agent_instance_id}")
    else:
        logger.warning(f"Could not send stop to agent {agent_instance_id} (not connected?)")

    # Mark as available. A reservation cancelled during boot never went
    # through the normal ready transition, so its instance can still say
    # "pending" here even though its server came up.
    instance.status = "active"
    instance.is_available = True
    instance.available_since = datetime.now(timezone.utc)
    instance.current_reservation_id = None
    await db.commit()

    logger.info(f"Released instance {instance_id} to warm pool (expires {instance.billing_hour_ends_at})")
    return True


async def end_cancelled_boot_billing(reservation: Reservation, db: AsyncSession) -> None:
    """Stop extending billing for a server whose reservation ended before it was ready.

    While a reservation runs, billing_hour_ends_at is extended to its end. A
    server cancelled during boot is released to the warm pool once ready or
    handed to another reservation; if neither happens (e.g. a pull that never
    finishes), the cleanup safety net destroys it at the end of this billing
    hour instead of at the cancelled reservation's end.
    """
    async with cloud_instance_lock(reservation.instance_id):
        result = await db.execute(
            select(CloudInstance)
            .where(CloudInstance.id == reservation.instance_id)
            .execution_options(populate_existing=True)
        )
        instance = result.scalar_one_or_none()
        if not instance or instance.current_reservation_id != reservation.id or not instance.created_at:
            return
        billing_end = next_billing_boundary(instance.created_at, datetime.now(timezone.utc))
        instance.billing_hour_ends_at = billing_end.replace(tzinfo=None)  # naive for DB
        await db.commit()
        logger.info(
            f"Instance {instance.id} still booting for cancelled reservation "
            f"#{reservation.reservation_number}, billing ends {billing_end}"
        )


async def get_booting_instance(
    location: str,
    db: AsyncSession,
    provider_code: Optional[str] = None,
    cloud_id: Optional[str] = None,
    require_rcon: bool = False,
) -> Optional[CloudInstance]:
    """Get a server still booting for a reservation cancelled before it was ready.

    Only servers whose agent can switch its boot to another reservation and
    whose image pull is visibly progressing qualify; a stalled server is left
    to fail instead of being handed on.

    Args:
        location: Location code
        db: Database session
        provider_code: If set, only return instances from this provider
        cloud_id: If set, only consider this instance
        require_rcon: Only return an instance whose agent runs the RCON gateway

    Returns:
        Booting CloudInstance or None
    """
    from app.routers.internal import RCON_GATEWAY_FEATURE, agent_has_feature, boot_handover_ready

    query = (
        select(CloudInstance)
        .join(Reservation, CloudInstance.current_reservation_id == Reservation.id)
        .where(CloudInstance.location == location)
        .where(CloudInstance.is_available == False)
        .where(Reservation.status == ReservationStatus.ENDED)
        .where(Reservation.started_at == None)
        .where(CloudInstance.billing_hour_ends_at > datetime.utcnow() + HANDOVER_BILLING_MARGIN)
        .order_by(CloudInstance.created_at)
        .execution_options(populate_existing=True)
    )
    if provider_code:
        query = query.where(CloudInstance.provider_code == provider_code)
    if cloud_id:
        query = query.where(CloudInstance.id == cloud_id)

    for instance in (await db.execute(query)).scalars():
        if require_rcon and not agent_has_feature(instance.instance_id, RCON_GATEWAY_FEATURE):
            continue
        if boot_handover_ready(instance.instance_id):
            return instance
    return None


async def get_warm_instance(
    location: str,
    db: AsyncSession,
    provider_code: Optional[str] = None,
    require_rcon: bool = False,
) -> Optional[CloudInstance]:
    """Get an available warm instance in the specified location.

    Args:
        location: Location code
        db: Database session
        provider_code: If set, only return instances from this provider
        require_rcon: Only return an instance whose agent runs the RCON gateway

    Returns:
        Available CloudInstance or None
    """
    # Use naive datetime for SQLite compatibility
    now = datetime.utcnow()

    query = (
        select(CloudInstance)
        .where(CloudInstance.location == location)
        .where(CloudInstance.is_available == True)
        .where(CloudInstance.billing_hour_ends_at > now)
    )
    if provider_code:
        query = query.where(CloudInstance.provider_code == provider_code)

    query = query.order_by(CloudInstance.billing_hour_ends_at.desc())
    if not require_rcon:
        result = await db.execute(query.limit(1))
        return result.scalar_one_or_none()

    from app.routers.internal import RCON_GATEWAY_FEATURE, agent_has_feature
    for instance in (await db.execute(query)).scalars():
        if agent_has_feature(instance.instance_id, RCON_GATEWAY_FEATURE):
            return instance
    return None


async def cleanup_expired_instances() -> int:
    """Destroy all instances whose billing hour is about to expire.

    Should be called periodically (e.g., every minute).

    Returns:
        Number of instances destroyed
    """
    from app.database import async_session_maker
    from app.services import log_upload
    from datetime import timedelta

    # Expiring warm instances and failed boots whose provider deletion
    # needs retrying. Failed boots are detached and their token is revoked.
    cutoff = datetime.utcnow() + timedelta(minutes=2)
    destroyed = 0

    async with async_session_maker() as db:
        result = await db.execute(
            select(CloudInstance)
            .where(CloudInstance.billing_hour_ends_at < cutoff)
            .where(CloudInstance.billing_hour_ends_at != None)
            .where(
                CloudInstance.is_available.is_(True)
                | (CloudInstance.current_reservation_id.is_(None) & (CloudInstance.auth_token == ""))
            )
        )

        for instance in result.scalars().all():
            logger.info("Destroying expired or retired instance %s", instance.id)
            if await destroy_instance(instance.id, db):
                destroyed += 1

        # Safety net: destroy non-available instances linked to ENDED reservations
        # whose billing hour is expiring. Catches instances where the agent never
        # connected after a cancellation during provisioning.
        safety_result = await db.execute(
            select(CloudInstance)
            .join(Reservation, Reservation.instance_id == CloudInstance.id)
            .where(CloudInstance.is_available == False)
            .where(Reservation.status == ReservationStatus.ENDED)
            .where(CloudInstance.billing_hour_ends_at < cutoff)
            .where(CloudInstance.billing_hour_ends_at != None)
        )
        for instance in safety_result.scalars().all():
            if log_upload.is_waiting(instance.id):
                continue
            logger.info(f"Safety-net: destroying stuck instance {instance.id} (reservation ENDED, billing expiring)")
            if await destroy_instance(instance.id, db):
                destroyed += 1

    return destroyed


async def sync_cloud_instances() -> int:
    """Sync database instances with cloud providers - remove records for deleted instances.

    Should be called periodically (e.g., every 5 minutes).

    Returns:
        Number of orphaned records removed
    """
    from app.database import async_session_maker

    removed = 0
    updated = 0

    async with async_session_maker() as db:
        # Get all instances from database
        result = await db.execute(select(CloudInstance))
        db_instances = list(result.scalars().all())

        # Group DB instances by provider.
        # Prefer instance.provider_code; fall back to location lookup for legacy records.
        loc_result = await db.execute(select(EnabledLocation))
        location_provider_map = {loc.code: loc.provider for loc in loc_result.scalars().all()}

        by_provider: dict[str, list[CloudInstance]] = {}
        for inst in db_instances:
            prov = inst.provider_code or location_provider_map.get(inst.location, "vultr")
            by_provider.setdefault(prov, []).append(inst)

        # Scan Vultr even when the local inventory is empty: that is exactly
        # what happens when a timed-out create leaves an untracked VM behind.
        if get_cloud_client("vultr"):
            by_provider.setdefault("vultr", [])

        # Sync each provider
        for provider_code, instances in by_provider.items():
            client = get_cloud_client(provider_code)
            if not client:
                logger.warning(f"Cloud provider '{provider_code}' not configured, skipping sync")
                continue

            try:
                cloud_instances = await client.list_instances()
                cloud_by_id = {inst.id: inst for inst in cloud_instances}
            except Exception as e:
                logger.error(f"Failed to list instances from {provider_code}: {e}")
                continue

            if provider_code == "vultr":
                attempts = list((await db.execute(select(CloudCreationAttempt))).scalars())
                pending_tags = {attempt.id for attempt in attempts}
                for attempt in attempts:
                    # Let the foreground POST finish before attempting recovery.
                    if attempt.created_at > datetime.utcnow() - timedelta(minutes=1):
                        continue
                    await reconcile_creation_attempt(attempt, client, db, cloud_instances)

                # Refresh after network I/O; another provisioning task may have
                # registered a VM while the provider list was in flight.
                tracked_ids = set((await db.execute(select(CloudInstance.id))).scalars())
                for cloud in cloud_instances:
                    if (cloud.id not in tracked_ids
                            and cloud.label.startswith(f"{settings.site_name} #")
                            and not pending_tags.intersection(cloud.tags)):
                        logger.warning(
                            "Untracked Vultr instance %s (%s, region=%s); manual review required",
                            cloud.id, cloud.label, cloud.region,
                        )

            # Find orphaned records (in DB but not in provider)
            for instance in instances:
                cloud_inst = cloud_by_id.get(instance.id)
                if not cloud_inst:
                    # Provider list endpoints can be temporarily incomplete even
                    # when they return HTTP 200. Confirm the individual instance
                    # is gone before dropping our only local lifecycle record.
                    try:
                        cloud_inst = await client.get_instance(instance.id)
                    except CloudProviderError as exc:
                        if exc.status_code == 404:
                            # The deadline check needs the VM-to-reservation
                            # link to retry a VM that vanished before login.
                            if instance.agent_connect_deadline is not None:
                                waiting = await db.scalar(
                                    select(Reservation.id).where(
                                        Reservation.id == instance.current_reservation_id,
                                        Reservation.instance_id == instance.id,
                                        Reservation.status == ReservationStatus.PROVISIONING,
                                    )
                                )
                                if waiting is not None:
                                    logger.warning(
                                        "Missing VM %s still awaiting its agent, retaining for timeout",
                                        instance.id,
                                    )
                                    continue
                            logger.warning(
                                "Instance %s missing from %s list and confirmed "
                                "deleted by direct lookup; removing from database",
                                instance.id,
                                provider_code,
                            )
                            await db.delete(instance)
                            removed += 1
                        else:
                            logger.warning(
                                "Instance %s missing from %s list, but direct "
                                "lookup failed (%s); preserving database record",
                                instance.id,
                                provider_code,
                                exc,
                            )
                        continue
                    except Exception as exc:
                        logger.warning(
                            "Instance %s missing from %s list, but direct lookup "
                            "failed (%s); preserving database record",
                            instance.id,
                            provider_code,
                            exc,
                        )
                        continue

                    logger.warning(
                        "Instance %s missing from %s list, but direct lookup "
                        "succeeded; preserving database record",
                        instance.id,
                        provider_code,
                    )

                # Refresh IP/status in DB (some providers return main_ip empty during create)
                provider_ip = (cloud_inst.main_ip or "").strip()
                if provider_ip and provider_ip != "0.0.0.0":
                    if not instance.ip_address or instance.ip_address == "0.0.0.0":
                        instance.ip_address = provider_ip
                        updated += 1

                if cloud_inst.status and instance.status != cloud_inst.status:
                    instance.status = cloud_inst.status

        if removed > 0 or updated > 0:
            await db.commit()
            if removed > 0:
                logger.info(f"Removed {removed} orphaned instance records")
            if updated > 0:
                logger.info(f"Updated {updated} instance IP/status fields")

    return removed
