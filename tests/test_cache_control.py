import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.routers import pages
from app.static_assets import static_asset_url


class CacheControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_stable_static_asset_is_revalidated(self):
        response = self.client.get("/static/css/styles.css")

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            "no-cache, max-age=0, must-revalidate",
            response.headers["cache-control"],
        )

    def test_fingerprinted_static_asset_is_immutable(self):
        asset_url = static_asset_url("css/styles.css")

        self.assertRegex(
            asset_url,
            r"^/static/v-[0-9a-f]{64}/css/styles\.css$",
        )

        response = self.client.get(asset_url)
        stable_response = self.client.get("/static/css/styles.css")

        self.assertEqual(200, response.status_code)
        self.assertEqual(stable_response.content, response.content)
        self.assertEqual(
            "public, max-age=31536000, immutable",
            response.headers["cache-control"],
        )

    def test_stale_fingerprint_is_not_served_or_cached(self):
        asset_url = static_asset_url("css/styles.css")
        fingerprint = asset_url.split("/", 4)[2].removeprefix("v-")
        stale_fingerprint = (
            ("0" if fingerprint[0] != "0" else "1") + fingerprint[1:]
        )
        stale_url = asset_url.replace(fingerprint, stale_fingerprint, 1)

        response = self.client.get(stale_url)

        self.assertEqual(404, response.status_code)
        self.assertEqual("no-store", response.headers["cache-control"])

    def test_missing_static_asset_is_not_cacheable(self):
        response = self.client.get("/static/does-not-exist")

        self.assertEqual(404, response.status_code)
        self.assertEqual("no-store", response.headers["cache-control"])

    def test_mutable_bootstrap_assets_are_not_cacheable(self):
        # Fall back to a fixture when Docker hasn't built the agent.
        directory = self.enterContext(tempfile.TemporaryDirectory())
        (Path(directory) / "tf2-agent").write_bytes(b"test agent binary")
        static = next(
            route.app for route in app.routes if getattr(route, "name", None) == "static"
        )
        self.enterContext(patch.object(
            static, "all_directories", [*static.all_directories, directory],
        ))

        for path in ("/static/install-instant-host.sh", "/static/tf2-agent"):
            with self.subTest(path=path):
                response = self.client.head(path)

                self.assertEqual(200, response.status_code)
                self.assertEqual("no-store", response.headers["cache-control"])

    def test_crawler_files_are_cacheable(self):
        for path in ("/robots.txt", "/sitemap.xml"):
            with self.subTest(path=path):
                response = self.client.get(path)

                self.assertEqual(200, response.status_code)
                self.assertEqual(
                    "public, max-age=3600",
                    response.headers["cache-control"],
                )

    def test_only_a_configured_favicon_is_cacheable(self):
        icon = "https://example.com/icon.svg"
        for url, status, cache_control in (
            (icon, 302, "public, max-age=86400"),
            ("", 404, "no-store"),
        ):
            with self.subTest(url=url), patch.object(
                pages.settings, "favicon_url", url
            ):
                response = self.client.get("/favicon.ico", follow_redirects=False)

                self.assertEqual(status, response.status_code)
                self.assertEqual(cache_control, response.headers["cache-control"])


if __name__ == "__main__":
    unittest.main()
