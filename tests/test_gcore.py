import unittest
from unittest.mock import AsyncMock

import httpx

from app.services.cloud_provider import CloudInstanceData, CloudProviderError
from app.services.gcore import GCORE_FALLBACK_FLAVORS, GcoreClient


def region_request(volume_types):
    async def request(method, endpoint, **kwargs):
        if endpoint.startswith("/regions/"):
            return {"id": 152, "available_volume_types": volume_types}
        if method == "POST" and endpoint.startswith("/instances/"):
            return {"tasks": ["task-1"]}
        raise AssertionError(f"unexpected request {method} {endpoint}")
    return request


class BootVolumeTypeTests(unittest.IsolatedAsyncioTestCase):
    async def test_prefers_high_iops_then_standard(self):
        cases = [
            (["standard", "ssd_hiiops", "ssd_lowlatency"], "ssd_hiiops"),
            (["ssd_hiiops", "standard"], "ssd_hiiops"),
            (["ssd_lowlatency", "standard"], "standard"),
            (["standard"], "standard"),
            (["cold", "ultra"], "standard"),
            (None, "standard"),
        ]
        for volume_types, expected in cases:
            with self.subTest(volume_types=volume_types):
                client = GcoreClient("test", 1)
                client._request = AsyncMock(side_effect=region_request(volume_types))
                self.assertEqual(await client._get_boot_volume_type(152), expected)
                client._request.assert_awaited_once_with("GET", "/regions/152")

    async def test_region_lookup_failure_falls_back_to_standard(self):
        client = GcoreClient("test", 1)
        client._request = AsyncMock(side_effect=CloudProviderError("unavailable", 503))
        with self.assertLogs("app.services.gcore", level="WARNING"):
            self.assertEqual(await client._get_boot_volume_type(152), "standard")

    async def test_create_instance_uses_region_boot_volume_type(self):
        client = GcoreClient("test", 1)
        client._request = AsyncMock(side_effect=region_request(["ssd_hiiops", "standard"]))
        client._get_fcos_image_id = AsyncMock(return_value="fcos-image")
        client._wait_for_task = AsyncMock(
            return_value={"created_resources": {"instances": ["vm-1"]}}
        )
        client.get_instance = AsyncMock(return_value=CloudInstanceData(
            id="vm-1", region="152", plan="g2-cpu-2-2", main_ip="192.0.2.1",
            status="ACTIVE", power_status="active", date_created="",
        ))

        await client.create_instance("152", "Summon #88", "ignition", plan="g2-cpu-2-2")

        post = next(c for c in client._request.await_args_list if c.args[0] == "POST")
        self.assertEqual(post.args[1], "/instances/1/152")
        self.assertEqual(post.kwargs["json"]["volumes"], [{
            "source": "image",
            "image_id": "fcos-image",
            "size": 20,
            "boot_index": 0,
            "type_name": "ssd_hiiops",
        }])


class FallbackFlavorTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, *, flavors, responses):
        """Build a client for one region.

        flavors maps each listed flavor to whether it is disabled, or is an
        exception to raise. responses maps a flavor to the error its create
        request raises; any other flavor is accepted.
        """
        async def request(method, endpoint, **kwargs):
            if endpoint.startswith("/regions/"):
                return {"id": 50, "available_volume_types": ["standard"]}
            if endpoint == "/flavors/1/50":
                if isinstance(flavors, Exception):
                    raise flavors
                return {"results": [
                    {"flavor_name": name, "disabled": disabled}
                    for name, disabled in flavors.items()
                ]}
            if method == "POST" and endpoint == "/instances/1/50":
                error = responses.get(kwargs["json"]["flavor"])
                if error:
                    raise error
                return {"tasks": ["task-1"]}
            raise AssertionError(f"unexpected request {method} {endpoint}")

        client = GcoreClient("test", 1)
        client._request = AsyncMock(side_effect=request)
        client._get_fcos_image_id = AsyncMock(return_value="fcos-image")
        client._wait_for_task = AsyncMock(
            return_value={"created_resources": {"instances": ["vm-1"]}}
        )
        client.get_instance = AsyncMock(return_value=CloudInstanceData(
            id="vm-1", region="50", plan="", main_ip="192.0.2.1",
            status="ACTIVE", power_status="active", date_created="",
        ))
        return client

    async def _create(self, client, plan="g0-standard-2-4"):
        return await client.create_instance(
            "50", "Summon #88", "ignition", hostname="tf2-88", plan=plan,
            security_groups=["sg-1"],
        )

    @staticmethod
    def _creates(client):
        return [
            c.kwargs["json"] for c in client._request.await_args_list
            if c.args[0] == "POST"
        ]

    @staticmethod
    def _read_flavors(client):
        return any(
            c.args[1].startswith("/flavors/") for c in client._request.await_args_list
        )

    async def test_accepted_flavor_needs_no_lookup(self):
        client = self._client(flavors={}, responses={})
        await self._create(client)
        self.assertEqual([p["flavor"] for p in self._creates(client)], ["g0-standard-2-4"])
        self.assertFalse(self._read_flavors(client))

    async def test_rejected_flavor_uses_first_enabled_fallback(self):
        for status, message in [
            (400, "The capacity is not sufficient for the request."),
            (403, "The region 50 has reached the limit of flavor g0-standard-2-4"),
            (404, "Flavor not found"),
        ]:
            with self.subTest(status=status):
                client = self._client(
                    flavors={
                        "g0-standard-2-4": True,
                        "g1-cpu-2-2": False,
                        "g2-cpu-2-2": True,
                        "g3a-cpu-2-2": False,
                        "g2-memory-8-64": False,
                    },
                    responses={"g0-standard-2-4": CloudProviderError(message, status)},
                )
                with self.assertLogs("app.services.gcore", level="WARNING") as logs:
                    instance = await self._create(client)

                self.assertEqual(instance.id, "vm-1")
                creates = self._creates(client)
                self.assertEqual(
                    [p["flavor"] for p in creates], ["g0-standard-2-4", "g3a-cpu-2-2"]
                )
                # Only the flavor differs between the two requests.
                self.assertEqual(
                    {**creates[0], "flavor": None}, {**creates[1], "flavor": None}
                )
                self.assertEqual(creates[1]["security_groups"], [{"id": "sg-1"}])
                self.assertEqual(len(logs.output), 1)
                for text in ("region 50", "g0-standard-2-4", message, "using g3a-cpu-2-2"):
                    self.assertIn(text, logs.output[0])

    async def test_rejected_fallback_moves_to_the_next(self):
        client = self._client(
            flavors={"g2-cpu-2-2": False, "g3a-cpu-2-2": False, "g1-cpu-2-2": False},
            responses={
                "g0-standard-2-4": CloudProviderError("disabled", 403),
                "g2-cpu-2-2": CloudProviderError("no capacity", 400),
            },
        )
        with self.assertLogs("app.services.gcore", level="WARNING"):
            await self._create(client)
        self.assertEqual(
            [p["flavor"] for p in self._creates(client)],
            ["g0-standard-2-4", "g2-cpu-2-2", "g3a-cpu-2-2"],
        )

    async def test_original_rejection_is_raised_when_every_flavor_is_rejected(self):
        original = CloudProviderError("The capacity is not sufficient for the request.", 400)
        client = self._client(
            flavors={name: False for name in GCORE_FALLBACK_FLAVORS},
            responses={
                **{name: CloudProviderError("no capacity", 400) for name in GCORE_FALLBACK_FLAVORS},
                "g2-cpu-2-2": original,
            },
        )
        with (
            self.assertLogs("app.services.gcore", level="WARNING"),
            self.assertRaises(CloudProviderError) as raised,
        ):
            await self._create(client, plan="g2-cpu-2-2")
        self.assertIs(raised.exception, original)
        # The requested flavor is itself in the list and is not sent twice.
        self.assertEqual(
            [p["flavor"] for p in self._creates(client)], list(GCORE_FALLBACK_FLAVORS)
        )

    async def test_original_rejection_is_raised_without_usable_fallback(self):
        cases = [
            {"g0-standard-2-4": False, "g2-cpu-2-2": True},
            {},
            CloudProviderError("unavailable", 503),
            httpx.ConnectTimeout("timed out"),
        ]
        for flavors in cases:
            with self.subTest(flavors=flavors):
                original = CloudProviderError("no capacity", 400)
                client = self._client(
                    flavors=flavors, responses={"g0-standard-2-4": original}
                )
                with self.assertRaises(CloudProviderError) as raised:
                    await self._create(client)
                self.assertIs(raised.exception, original)
                self.assertEqual(len(self._creates(client)), 1)

    async def test_other_failures_do_not_try_another_flavor(self):
        # After a server error or timeout the instance may exist, and another
        # flavor cannot fix a bad key or a rate limit.
        for error in [
            CloudProviderError("unauthorized", 401),
            CloudProviderError("slow down", 429),
            CloudProviderError("bad gateway", 502),
            httpx.ReadTimeout("timed out"),
        ]:
            with self.subTest(error=error):
                client = self._client(
                    flavors={"g2-cpu-2-2": False},
                    responses={"g0-standard-2-4": error},
                )
                with self.assertRaises(type(error)) as raised:
                    await self._create(client)
                self.assertIs(raised.exception, error)
                self.assertEqual(len(self._creates(client)), 1)
                self.assertFalse(self._read_flavors(client))

    async def test_uncertain_fallback_outcome_stops_the_search(self):
        for error in [
            CloudProviderError("bad gateway", 502), httpx.ReadTimeout("timed out"),
        ]:
            with self.subTest(error=error):
                client = self._client(
                    flavors={"g2-cpu-2-2": False, "g3a-cpu-2-2": False},
                    responses={
                        "g0-standard-2-4": CloudProviderError("no capacity", 400),
                        "g2-cpu-2-2": error,
                    },
                )
                with self.assertRaises(type(error)) as raised:
                    await self._create(client)
                self.assertIs(raised.exception, error)
                self.assertEqual(
                    [p["flavor"] for p in self._creates(client)],
                    ["g0-standard-2-4", "g2-cpu-2-2"],
                )


if __name__ == "__main__":
    unittest.main()
