import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.services import orchestrator


class AgentBootstrapTests(unittest.TestCase):
    AGENT_BYTES = b"test agent binary"

    def _ignition_units(self) -> dict[str, dict]:
        # Docker builds the agent. Exercise the real digest calculation on a fixture.
        agent = Path(self.enterContext(tempfile.TemporaryDirectory())) / "tf2-agent"
        agent.write_bytes(self.AGENT_BYTES)
        self.enterContext(patch.object(orchestrator, "_AGENT_BINARY_PATH", agent))
        orchestrator._agent_binary_sha256.cache_clear()
        self.addCleanup(orchestrator._agent_binary_sha256.cache_clear)

        encoded = orchestrator.generate_ignition_config(
            instance_id="instance-id",
            auth_token="auth-token",
            reservation=SimpleNamespace(id=42),
        )
        ignition = json.loads(base64.b64decode(encoded))
        return {unit["name"]: unit for unit in ignition["systemd"]["units"]}

    def test_fcos_download_fails_on_http_errors_and_retries_indefinitely(self):
        agent_unit = self._ignition_units()["tf2-agent.service"]["contents"]

        digest = hashlib.sha256(self.AGENT_BYTES).hexdigest()
        self.assertIn("StartLimitIntervalSec=0", agent_unit)
        self.assertIn("Environment=AGENT_MODE=cloud", agent_unit)
        self.assertIn("/usr/bin/curl --fail --location", agent_unit)
        self.assertIn("--retry 5 --retry-connrefused --retry-delay 5", agent_unit)
        self.assertIn("--output /home/core/tf2-agent.download", agent_unit)
        self.assertIn(f"/static/tf2-agent?sha256={digest}", agent_unit)
        self.assertIn("/usr/bin/mv /home/core/tf2-agent.download /home/core/tf2-agent", agent_unit)

    def test_fcos_brings_parked_smt_siblings_online_before_the_agent(self):
        unit = self._ignition_units()["enable-smt.service"]

        self.assertTrue(unit["enabled"])
        self.assertIn("Before=tf2-agent.service", unit["contents"])
        self.assertIn("Type=oneshot", unit["contents"])
        # Only a soft "off" can be re-enabled; forceoff and notsupported are left alone.
        self.assertIn("grep -qsx off /sys/devices/system/cpu/smt/control", unit["contents"])
        self.assertIn("echo on > /sys/devices/system/cpu/smt/control", unit["contents"])

    def test_fcos_masks_background_update_services(self):
        units = self._ignition_units()

        for name in ("zincati.service", "fwupd-refresh.timer"):
            self.assertIs(units[name].get("mask"), True, name)

    def test_instant_host_installer_explains_checksum_failure(self):
        script = Path("static/install-instant-host.sh").read_text()

        self.assertIn("if ! printf '%s  %s\\n'", script)
        self.assertIn("Agent download failed integrity verification.", script)
        self.assertIn("Expected SHA-256:", script)
        self.assertIn("Downloaded SHA-256:", script)
        self.assertIn("The agent service was not created.", script)
        self.assertIn("request a new enrollment token", script)

    def test_instant_host_installer_accepts_automatic_bootstrap_values(self):
        script = Path("static/install-instant-host.sh").read_text()
        template = Path("templates/admin/index.html").read_text()

        self.assertIn('ENROLLMENT_TOKEN="${ENROLLMENT_TOKEN:-}"', script)
        self.assertIn("curl --ipv4 --fail", script)
        self.assertIn('"hostname":"%s"', script)
        self.assertIn("data.install_command", template)
        self.assertIn("Copy install command", template)
        self.assertNotIn('x-model="instantHostForm.name"', template)
        self.assertNotIn('x-model="instantHostForm.public_ipv4"', template)

    def test_instant_host_installer_requires_pasta_network_helper(self):
        script = Path("static/install-instant-host.sh").read_text()

        self.assertIn("podman passt uidmap", script)
        self.assertIn("command -v pasta", script)
        self.assertIn("requires the pasta executable", script)

    def test_instant_host_installer_never_follows_agent_paths_as_root(self):
        script = Path("static/install-instant-host.sh").read_text()

        # Downloads are staged and verified in root's own directory, and the
        # agent account writes its files, so links it planted are harmless.
        self.assertIn('--output "$STAGING_DIR/tf2-agent"', script)
        self.assertIn('write_agent_file "$STATE_DIR/bin/tf2-agent" 0755', script)
        self.assertIn('write_agent_file "$STATE_DIR/credential" 0600', script)
        self.assertIn('run_as_agent install -d -m 0700 "$STATE_DIR/slots" "$STATE_DIR/bin"', script)
        self.assertNotIn('chown "$SERVICE_USER:$SERVICE_USER" "$STATE_DIR', script)
        self.assertNotIn('>"$STATE_DIR/', script)

    def test_instant_host_card_resolves_location_display_name(self):
        template = Path("templates/admin/index.html").read_text()

        self.assertIn("locationName(code)", template)
        self.assertIn('x-text="locationName(host.location)"', template)
        self.assertIn(':title="host.location"', template)


if __name__ == "__main__":
    unittest.main()
