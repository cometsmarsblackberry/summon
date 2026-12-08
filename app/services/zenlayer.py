"""Zenlayer Elastic Compute (ZEC) API client for cloud instance management."""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from app.config import get_settings
from app.services.cloud_provider import (
    CloudProvider,
    CloudInstanceData,
    CloudProviderError,
)


logger = logging.getLogger(__name__)

settings = get_settings()

ZENLAYER_API_HOST = "console.zenlayer.com"
ZENLAYER_API_URL = f"https://{ZENLAYER_API_HOST}/api/v2/zec"
ZENLAYER_API_VERSION = "2025-09-01"
ZENLAYER_SIGNATURE_METHOD = "ZC2-HMAC-SHA256"

# Default instance type: 2 vCPU, 4 GB
ZENLAYER_INSTANCE_TYPE = "z2a.cpu.2"

# Zenlayer has no public Fedora CoreOS image. Import the "openstack" platform
# image into each region with the ImportImage API (osDistro "Generic"). The
# source must be the decompressed qcow2 at a public URL that serves Range
# requests without redirects; Zenlayer can't read the published .xz file.
# Images can't be copied across countries. The newest available custom image
# whose name starts with this prefix is used.
ZENLAYER_FCOS_IMAGE_PREFIX = "fedora-coreos-"

ZENLAYER_BOOT_DISK_GB = 20
ZENLAYER_BOOT_DISK_CATEGORY = "Standard NVMe SSD"

# Public IPv4 with outbound traffic billed per GB
ZENLAYER_NETWORK_LINE = "PremiumBGP"

# Zenlayer's metadata service answers the EC2-style SSH key path with 501.
# Afterburn retries it for about 50 seconds while holding back user sessions,
# which tf2-agent.service needs. SSH keys come from Ignition instead.
AFTERBURN_SSHKEYS_UNIT = "afterburn-sshkeys@core.service"

# Wait after creation for the public IPv4 to be assigned
IP_WAIT_TIMEOUT = 30  # seconds
IP_POLL_INTERVAL = 3  # seconds

PAGE_SIZE = 100


class ZenlayerClient(CloudProvider):
    """Zenlayer Elastic Compute API client."""

    def __init__(self, access_key_id: str, access_key_password: str):
        self.access_key_id = access_key_id
        self.access_key_password = access_key_password
        self._zone_regions: dict[str, str] = {}

    def _signed_headers(self, action: str, body: str, timestamp: int) -> dict:
        """Build ZC2-HMAC-SHA256 signed request headers."""
        content_type = "application/json"
        canonical_request = "\n".join([
            "POST",
            "/",
            "",
            f"content-type:{content_type}\nhost:{ZENLAYER_API_HOST}\n",
            "content-type;host",
            hashlib.sha256(body.encode()).hexdigest(),
        ])
        string_to_sign = "\n".join([
            ZENLAYER_SIGNATURE_METHOD,
            str(timestamp),
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ])
        signature = hmac.new(
            self.access_key_password.encode(), string_to_sign.encode(), hashlib.sha256
        ).hexdigest()
        return {
            "Content-Type": content_type,
            "Host": ZENLAYER_API_HOST,
            "X-ZC-Service": "zec",
            "X-ZC-Version": ZENLAYER_API_VERSION,
            "X-ZC-Action": action,
            "X-ZC-Timestamp": str(timestamp),
            "X-ZC-Signature-Method": ZENLAYER_SIGNATURE_METHOD,
            "Authorization": (
                f"{ZENLAYER_SIGNATURE_METHOD} Credential={self.access_key_id}, "
                f"SignedHeaders=content-type;host, Signature={signature}"
            ),
        }

    async def _request(self, action: str, params: Optional[dict] = None) -> dict:
        """Call a ZEC API action and return its response object."""
        body = json.dumps(params or {})
        headers = self._signed_headers(action, body, int(time.time()))

        async with httpx.AsyncClient() as client:
            response = await client.post(
                ZENLAYER_API_URL, content=body, headers=headers, timeout=30.0,
            )

        try:
            data = response.json()
        except ValueError:
            data = {}

        if response.status_code >= 400 or ("code" in data and "response" not in data):
            code = data.get("code", "")
            message = data.get("message") or response.text
            raise CloudProviderError(
                f"{code}: {message}" if code else message,
                response.status_code if response.status_code >= 400 else 400,
            )

        return data.get("response", {})

    async def _region_of_zone(self, zone_id: str) -> str:
        """Map a zone ID (e.g. "sa-west-1a") to its region ID ("sa-west-1")."""
        if not self._zone_regions:
            data = await self._request("DescribeZones")
            self._zone_regions = {
                zone["zoneId"]: zone["regionId"]
                for zone in data.get("zoneSet") or []
                if zone.get("zoneId") and zone.get("regionId")
            }
        region_id = self._zone_regions.get(zone_id)
        if not region_id:
            raise CloudProviderError(f"Unknown Zenlayer zone {zone_id}", status_code=400)
        return region_id

    async def _get_fcos_image_id(self, region_id: str) -> str:
        """Find the newest imported Fedora CoreOS image in a region."""
        data = await self._request("DescribeCustomImages", {
            "regionId": region_id,
            "imageStatus": "AVAILABLE",
            "pageSize": PAGE_SIZE,
        })
        images = [
            image for image in data.get("dataSet") or []
            if (image.get("imageName") or "").startswith(ZENLAYER_FCOS_IMAGE_PREFIX)
            and region_id in (image.get("regionIdList") or [region_id])
        ]
        if not images:
            raise CloudProviderError(
                f"No Fedora CoreOS image in Zenlayer region {region_id}; "
                f"import one named {ZENLAYER_FCOS_IMAGE_PREFIX}<version>",
                status_code=400,
            )
        # Names carry the FCOS version, e.g. fedora-coreos-45.20261118.3.1-openstack
        return max(images, key=lambda image: image["imageName"])["imageId"]

    async def _get_default_subnet_id(self, region_id: str) -> str:
        """Find the default VPC subnet in a region."""
        data = await self._request("DescribeSubnets", {
            "regionId": region_id,
            "pageSize": PAGE_SIZE,
        })
        subnets = data.get("dataSet") or []
        for subnet in subnets:
            if subnet.get("isDefault"):
                return subnet["subnetId"]
        if subnets:
            return subnets[0]["subnetId"]
        raise CloudProviderError(
            f"No subnet in Zenlayer region {region_id}", status_code=400
        )

    async def _get_default_security_group_id(self) -> Optional[str]:
        """Find the account's default security group, if any."""
        data = await self._request("DescribeSecurityGroups", {"isDefault": True})
        groups = data.get("dataSet") or []
        return groups[0]["securityGroupId"] if groups else None

    @staticmethod
    def _prepare_user_data(user_data: str) -> str:
        """Mask Afterburn's SSH key fetch in a base64-encoded Ignition config."""
        try:
            ignition = json.loads(base64.b64decode(user_data))
        except (ValueError, TypeError) as e:
            raise CloudProviderError(
                f"Failed to decode Ignition config from user_data: {e}"
            ) from e

        units = ignition.setdefault("systemd", {}).setdefault("units", [])
        if not any(unit.get("name") == AFTERBURN_SSHKEYS_UNIT for unit in units):
            units.append({"name": AFTERBURN_SSHKEYS_UNIT, "mask": True})
        return base64.b64encode(json.dumps(ignition).encode()).decode()

    @staticmethod
    def _instance_name(name: str) -> str:
        """Reduce a label to the characters instance names allow."""
        return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")[:64] or "summon"

    async def create_instance(
        self,
        region: str,
        label: str,
        user_data: str,
        hostname: Optional[str] = None,
        plan: Optional[str] = None,
    ) -> CloudInstanceData:
        """Create a new instance on Zenlayer.

        Args:
            region: Zenlayer zone ID (e.g. "sa-west-1a")
            label: Instance label
            user_data: Ignition config (base64 encoded JSON)
            hostname: Optional hostname (used as instance name if provided)
            plan: Optional instance type override
        """
        zone_id = region
        region_id = await self._region_of_zone(zone_id)
        image_id, subnet_id, security_group_id = await asyncio.gather(
            self._get_fcos_image_id(region_id),
            self._get_default_subnet_id(region_id),
            self._get_default_security_group_id(),
        )
        name = self._instance_name(hostname or label)

        payload = {
            "zoneId": zone_id,
            "imageId": image_id,
            "instanceType": plan or ZENLAYER_INSTANCE_TYPE,
            "instanceName": name,
            "instanceCount": 1,
            "systemDisk": {
                "diskSize": ZENLAYER_BOOT_DISK_GB,
                "diskCategory": ZENLAYER_BOOT_DISK_CATEGORY,
                "burstingEnabled": True,
            },
            "subnetId": subnet_id,
            "internetChargeType": "ByTrafficPackage",
            "trafficPackageSize": 0,
            "networkLineType": ZENLAYER_NETWORK_LINE,
            # Imported "Generic" images can't run Zenlayer's guest agent.
            "enableAgent": False,
            "userData": self._prepare_user_data(user_data),
        }
        if security_group_id:
            payload["securityGroupId"] = security_group_id

        logger.info(f"Creating Zenlayer instance {name} in {zone_id} from image {image_id}")
        requested_at = datetime.now(timezone.utc)
        try:
            data = await self._request("CreateZecInstances", payload)
        except httpx.TransportError as e:
            # The request may have reached Zenlayer. Look for the instance
            # rather than leave a billed server nobody tracks.
            instance = await self._find_created_instance(zone_id, name, requested_at)
            if instance:
                logger.warning(
                    f"Zenlayer create request for {name} failed ({e!r}) but "
                    f"instance {instance.id} exists; using it"
                )
                return await self._wait_for_public_ip(instance.id)
            raise CloudProviderError(
                f"Zenlayer create request failed: {e!r}", status_code=503
            ) from e

        instance_ids = data.get("instanceIdSet") or []
        if not instance_ids:
            raise CloudProviderError("No instance ID returned from instance creation")
        return await self._wait_for_public_ip(instance_ids[0])

    async def _find_created_instance(
        self, zone_id: str, name: str, requested_at: datetime,
    ) -> Optional[CloudInstanceData]:
        """Find an instance created for a request whose response was lost."""
        earliest = requested_at - timedelta(minutes=2)
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(IP_POLL_INTERVAL)
            try:
                data = await self._request("DescribeInstances", {
                    "zoneId": zone_id, "name": name, "pageSize": PAGE_SIZE,
                })
            except (CloudProviderError, httpx.TransportError):
                continue
            for item in data.get("dataSet") or []:
                created = _parse_time(item.get("createTime"))
                if item.get("instanceName") == name and created and created >= earliest:
                    return self._to_instance_data(item)
        return None

    async def _wait_for_public_ip(self, instance_id: str) -> CloudInstanceData:
        """Return instance details once its public IPv4 is assigned.

        Gives up after IP_WAIT_TIMEOUT and returns the details without an IP;
        the instance sync fills it in later.
        """
        deadline = time.monotonic() + IP_WAIT_TIMEOUT
        instance = None
        while True:
            try:
                instance = await self.get_instance(instance_id)
                if instance.main_ip:
                    return instance
            except CloudProviderError as e:
                # A just-created instance can be missing from the list briefly.
                if e.status_code != 404:
                    raise
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(IP_POLL_INTERVAL)

        if instance is None:
            raise CloudProviderError(
                f"Created Zenlayer instance {instance_id} not found", status_code=404
            )
        logger.warning(f"Zenlayer instance {instance_id} has no public IP yet")
        return instance

    async def get_instance(self, instance_id: str) -> CloudInstanceData:
        """Get instance details by ID."""
        data = await self._request("DescribeInstances", {"instanceIds": [instance_id]})
        for item in data.get("dataSet") or []:
            if item.get("instanceId") == instance_id:
                return self._to_instance_data(item)
        raise CloudProviderError(f"Instance {instance_id} not found", status_code=404)

    async def destroy_instance(self, instance_id: str, region: Optional[str] = None) -> None:
        """Release an instance. Its boot disk and public IP are released with it."""
        await self._request("ReleaseInstances", {"instanceIds": [instance_id]})

    async def list_instances(self, label_prefix: Optional[str] = None) -> list[CloudInstanceData]:
        """List all instances, optionally filtered by name prefix."""
        instances = []
        page = 1
        while True:
            data = await self._request("DescribeInstances", {
                "pageNum": page, "pageSize": PAGE_SIZE,
            })
            items = data.get("dataSet") or []
            for item in items:
                if label_prefix and not (item.get("instanceName") or "").startswith(label_prefix):
                    continue
                instances.append(self._to_instance_data(item))
            if len(items) < PAGE_SIZE or page * PAGE_SIZE >= (data.get("totalCount") or 0):
                return instances
            page += 1

    @staticmethod
    def _to_instance_data(item: dict) -> CloudInstanceData:
        """Convert a DescribeInstances entry to provider-agnostic data."""
        public_ips = item.get("publicIpAddresses") or []
        status = item.get("status", "")
        return CloudInstanceData(
            id=item["instanceId"],
            region=item.get("zoneId", ""),
            plan=item.get("instanceType", ""),
            main_ip=public_ips[0] if public_ips else "",
            status=status,
            power_status=status,
            date_created=item.get("createTime", ""),
            label=item.get("instanceName", ""),
        )


def _parse_time(value: Optional[str]) -> Optional[datetime]:
    """Parse a Zenlayer timestamp such as 2026-12-08T22:11:22Z."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def get_zenlayer_client() -> Optional[ZenlayerClient]:
    """Get Zenlayer client if an access key is configured."""
    if not settings.zenlayer_configured:
        return None
    return ZenlayerClient(
        settings.zenlayer_access_key_id, settings.zenlayer_access_key_password
    )
