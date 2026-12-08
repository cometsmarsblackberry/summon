import base64
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.services import cloud_provider, zenlayer
from app.services.cloud_provider import CloudInstanceData, CloudProviderError
from app.services.zenlayer import ZenlayerClient


def encode(ignition: dict) -> str:
    return base64.b64encode(json.dumps(ignition).encode()).decode()


def decode(user_data: str) -> dict:
    return json.loads(base64.b64decode(user_data))


def instance_item(instance_id="vm-1", ip="198.51.100.7", name="tf2-88",
                  created="2026-12-08T22:11:22Z"):
    return {
        "instanceId": instance_id,
        "instanceName": name,
        "zoneId": "sa-west-1a",
        "instanceType": "z2a.cpu.2",
        "status": "RUNNING" if ip else "DEPLOYING",
        "publicIpAddresses": [ip] if ip else [],
        "createTime": created,
    }


class FakeApi:
    """Answers ZenlayerClient._request calls from canned responses."""

    def __init__(self, **responses):
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, action, params=None):
        self.calls.append((action, params or {}))
        response = self.responses[action]
        if callable(response):
            response = response(params or {})
        if isinstance(response, BaseException):
            raise response
        return response

    def params(self, action):
        return next(params for name, params in self.calls if name == action)


def setup_api(**overrides):
    responses = {
        "DescribeZones": {"zoneSet": [
            {"zoneId": "sa-west-1a", "regionId": "sa-west-1"},
            {"zoneId": "sa-south-2a", "regionId": "sa-south-2"},
        ]},
        "DescribeCustomImages": {"dataSet": [
            {"imageId": "old", "imageName": "fedora-coreos-44.20260901.3.0-openstack",
             "regionIdList": ["sa-west-1"]},
            {"imageId": "new", "imageName": "fedora-coreos-45.20261118.3.1-openstack",
             "regionIdList": ["sa-west-1"]},
            {"imageId": "other", "imageName": "ubuntu-custom", "regionIdList": ["sa-west-1"]},
        ]},
        "DescribeSubnets": {"dataSet": [
            {"subnetId": "subnet-extra", "isDefault": False},
            {"subnetId": "subnet-default", "isDefault": True},
        ]},
        "DescribeSecurityGroups": {"dataSet": [{"securityGroupId": "sg-default"}]},
        "CreateZecInstances": {"instanceIdSet": ["vm-1"]},
        "DescribeInstances": {"dataSet": [instance_item()]},
    }
    responses.update(overrides)
    return FakeApi(**responses)


class SigningTests(unittest.TestCase):
    def test_signature_matches_known_vector(self):
        client = ZenlayerClient("test-id", "test-password")
        headers = client._signed_headers(
            "ReleaseInstances", '{"instanceIds": ["123"]}', 1700000000
        )
        self.assertEqual(headers["X-ZC-Action"], "ReleaseInstances")
        self.assertEqual(headers["X-ZC-Timestamp"], "1700000000")
        self.assertEqual(
            headers["Authorization"],
            "ZC2-HMAC-SHA256 Credential=test-id, SignedHeaders=content-type;host, "
            "Signature=49218c57cd692ed042817d58b36eb85c1be2501ba20891a88220b2cf2d0c1b10",
        )


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def request_with(self, status, body):
        real_client = httpx.AsyncClient

        def handler(request):
            self.request = request
            return httpx.Response(status, json=body)

        with patch.object(
            zenlayer.httpx, "AsyncClient",
            side_effect=lambda: real_client(transport=httpx.MockTransport(handler)),
        ):
            return await ZenlayerClient("id", "pw")._request("DescribeZones", {"a": 1})

    async def test_returns_response_object(self):
        result = await self.request_with(200, {"requestId": "r", "response": {"zoneSet": []}})
        self.assertEqual(result, {"zoneSet": []})
        self.assertEqual(self.request.headers["x-zc-action"], "DescribeZones")
        self.assertEqual(json.loads(self.request.content), {"a": 1})

    async def test_error_keeps_status_and_code(self):
        with self.assertRaises(CloudProviderError) as raised:
            await self.request_with(404, {
                "code": "OPERATION_FAILED_RESOURCE_NOT_FOUND",
                "message": "resource `x` not found",
            })
        self.assertEqual(raised.exception.status_code, 404)
        self.assertIn("OPERATION_FAILED_RESOURCE_NOT_FOUND", str(raised.exception))


class UserDataTests(unittest.TestCase):
    def test_masks_afterburn_ssh_keys_and_keeps_units(self):
        user_data = encode({
            "ignition": {"version": "3.4.0"},
            "systemd": {"units": [{"name": "zincati.service", "mask": True}]},
        })
        units = decode(ZenlayerClient._prepare_user_data(user_data))["systemd"]["units"]
        self.assertEqual(units, [
            {"name": "zincati.service", "mask": True},
            {"name": "afterburn-sshkeys@core.service", "mask": True},
        ])

    def test_mask_is_added_once(self):
        once = ZenlayerClient._prepare_user_data(encode({"ignition": {"version": "3.4.0"}}))
        twice = ZenlayerClient._prepare_user_data(once)
        self.assertEqual(decode(once), decode(twice))

    def test_rejects_user_data_that_is_not_ignition(self):
        with self.assertRaises(CloudProviderError):
            ZenlayerClient._prepare_user_data("not base64 json")


class CreateInstanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_creates_from_newest_fcos_image_on_default_network(self):
        client = ZenlayerClient("id", "pw")
        client._request = setup_api()
        ignition = encode({"ignition": {"version": "3.4.0"}})

        instance = await client.create_instance(
            "sa-west-1a", "Summon #88", ignition, hostname="tf2-88"
        )

        self.assertEqual(instance.id, "vm-1")
        self.assertEqual(instance.main_ip, "198.51.100.7")
        self.assertEqual(client._request.params("DescribeCustomImages")["regionId"], "sa-west-1")
        payload = client._request.params("CreateZecInstances")
        self.assertEqual(payload["zoneId"], "sa-west-1a")
        self.assertEqual(payload["imageId"], "new")
        self.assertEqual(payload["instanceType"], "z2a.cpu.2")
        self.assertEqual(payload["instanceName"], "tf2-88")
        self.assertEqual(payload["subnetId"], "subnet-default")
        self.assertEqual(payload["securityGroupId"], "sg-default")
        self.assertFalse(payload["enableAgent"])
        self.assertNotIn("password", payload)
        self.assertTrue(payload["systemDisk"]["burstingEnabled"])
        self.assertIn(
            {"name": "afterburn-sshkeys@core.service", "mask": True},
            decode(payload["userData"])["systemd"]["units"],
        )

    async def test_plan_overrides_instance_type(self):
        client = ZenlayerClient("id", "pw")
        client._request = setup_api()
        await client.create_instance(
            "sa-west-1a", "tf2-88", encode({}), plan="z2a.cpu.1"
        )
        self.assertEqual(client._request.params("CreateZecInstances")["instanceType"], "z2a.cpu.1")

    async def test_region_without_fcos_image_is_an_error(self):
        client = ZenlayerClient("id", "pw")
        client._request = setup_api(DescribeCustomImages={"dataSet": []})
        with self.assertRaises(CloudProviderError) as raised:
            await client.create_instance("sa-west-1a", "tf2-88", encode({}))
        self.assertIn("fedora-coreos-", str(raised.exception))
        self.assertNotIn("CreateZecInstances", [name for name, _ in client._request.calls])

    async def test_unknown_zone_is_an_error(self):
        client = ZenlayerClient("id", "pw")
        client._request = setup_api()
        with self.assertRaises(CloudProviderError):
            await client.create_instance("xx-nowhere-1a", "tf2-88", encode({}))

    async def test_waits_for_public_ip(self):
        client = ZenlayerClient("id", "pw")
        answers = iter([
            {"dataSet": []},
            {"dataSet": [instance_item(ip="")]},
            {"dataSet": [instance_item()]},
        ])
        client._request = setup_api(DescribeInstances=lambda params: next(answers))
        with patch.object(zenlayer.asyncio, "sleep", AsyncMock()):
            instance = await client.create_instance("sa-west-1a", "tf2-88", encode({}))
        self.assertEqual(instance.main_ip, "198.51.100.7")

    async def test_lost_create_response_recovers_the_instance(self):
        client = ZenlayerClient("id", "pw")
        recent = zenlayer.datetime.now(zenlayer.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        client._request = setup_api(
            CreateZecInstances=httpx.ReadTimeout("timed out"),
            DescribeInstances={"dataSet": [
                instance_item("stale", name="tf2-88", created="2026-01-01T00:00:00Z"),
                instance_item("vm-9", name="tf2-88", created=recent),
            ]},
        )
        with self.assertLogs("app.services.zenlayer", level="WARNING"):
            instance = await client.create_instance(
                "sa-west-1a", "Summon #88", encode({}), hostname="tf2-88"
            )
        self.assertEqual(instance.id, "vm-9")

    async def test_lost_create_response_without_instance_is_retryable(self):
        client = ZenlayerClient("id", "pw")
        client._request = setup_api(
            CreateZecInstances=httpx.ConnectError("refused"),
            DescribeInstances={"dataSet": []},
        )
        with patch.object(zenlayer.asyncio, "sleep", AsyncMock()):
            with self.assertRaises(CloudProviderError) as raised:
                await client.create_instance("sa-west-1a", "tf2-88", encode({}))
        self.assertEqual(raised.exception.status_code, 503)


class InstanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_missing_instance_is_404(self):
        client = ZenlayerClient("id", "pw")
        client._request = setup_api(DescribeInstances={"dataSet": []})
        with self.assertRaises(CloudProviderError) as raised:
            await client.get_instance("vm-gone")
        self.assertEqual(raised.exception.status_code, 404)

    async def test_destroy_releases_instance(self):
        client = ZenlayerClient("id", "pw")
        client._request = setup_api(ReleaseInstances={"instanceIds": []})
        await client.destroy_instance("vm-1", region="sa-west-1a")
        self.assertEqual(client._request.calls, [("ReleaseInstances", {"instanceIds": ["vm-1"]})])

    async def test_list_pages_and_filters_by_name(self):
        client = ZenlayerClient("id", "pw")
        first = [instance_item(f"vm-{n}", name=f"tf2-{n}") for n in range(100)]
        pages = {
            1: {"totalCount": 101, "dataSet": first},
            2: {"totalCount": 101, "dataSet": [instance_item("other", name="manual")]},
        }
        client._request = setup_api(DescribeInstances=lambda params: pages[params["pageNum"]])

        everything = await client.list_instances()
        named = await client.list_instances(label_prefix="tf2-")

        self.assertEqual(len(everything), 101)
        self.assertEqual(len(named), 100)
        self.assertIsInstance(everything[0], CloudInstanceData)
        self.assertEqual(everything[-1].region, "sa-west-1a")


class ClientFactoryTests(unittest.TestCase):
    def test_client_needs_both_key_parts(self):
        settings = zenlayer.settings
        with patch.object(settings, "zenlayer_access_key_id", "id"), \
                patch.object(settings, "zenlayer_access_key_password", ""):
            self.assertIsNone(cloud_provider.get_cloud_client("zenlayer"))
        with patch.object(settings, "zenlayer_access_key_id", "id"), \
                patch.object(settings, "zenlayer_access_key_password", "pw"):
            self.assertIsInstance(cloud_provider.get_cloud_client("zenlayer"), ZenlayerClient)

    def test_instance_name_drops_disallowed_characters(self):
        self.assertEqual(ZenlayerClient._instance_name("Summon #88"), "Summon-88")
        self.assertEqual(ZenlayerClient._instance_name("tf2-88"), "tf2-88")


if __name__ == "__main__":
    unittest.main()
