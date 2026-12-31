"""Opt-in integration test using a local tf2-summon image and an mvm_decoy BSP.

Set TF2_SUMMON_TEST_IMAGE, TF2_DIR (the game's tf directory) and
SUMMON_TEST_SMX (compiled summon.smx) to run with
python -m unittest tests.test_mvm_plugin.
"""

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class MissionBackend(BaseHTTPRequestHandler):
    """Run on loopback inside the test container."""

    def reply(self, body, content_type="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if "/mvm-mission/" in self.path:
            self.reply(Path("/test/mission.pop").read_bytes(), "application/octet-stream")
        else:
            self.reply(b'{"maps":["mvm_decoy"]}')

    def do_POST(self):
        report = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/players"):
            fields = {k: v for k, v in report.items() if k.startswith("mvm_")}
            Path("/tmp/heartbeat.tmp").write_text(json.dumps(fields))
            Path("/tmp/heartbeat.tmp").replace("/tmp/heartbeat")
        self.reply(Path("/test/reply.json").read_bytes())


@unittest.skipUnless(
    all(os.getenv(key) for key in ("TF2_SUMMON_TEST_IMAGE", "TF2_DIR", "SUMMON_TEST_SMX")),
    "requires a local TF2 image, map and compiled plugin",
)
class MvMPluginTests(unittest.TestCase):
    def docker(self, *args, check=True):
        return subprocess.run(
            ["docker", *args], check=check, capture_output=True, text=True, timeout=30
        ).stdout

    def rcon(self, command, check=True):
        return self.docker(
            "exec", self.container, "sh", "-c",
            'exec ./rcon -H 127.0.0.1 -p 27015 -P "$RCON_PASSWORD" "$1"',
            "sh", command, check=check,
        )

    def setUp(self):
        from app.services.mvm_popfile import validate_popfile
        from tests.test_mvm_popfile import MINIMAL_DECOY_POP

        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dir.chmod(0o755)
        shutil.copyfile(__file__, self.dir / "backend.py")
        self.pop = validate_popfile(MINIMAL_DECOY_POP.encode(), "mvm_decoy").canonical_bytes
        (self.dir / "mission.pop").write_bytes(self.pop)
        (self.dir / "reply.json").write_text('{"success":true}')
        self.container = "summon-mvm-" + secrets.token_hex(6)
        tf = "/home/tf2/server/tf"
        smx = Path(os.environ["SUMMON_TEST_SMX"]).resolve(strict=True)
        bsp = (Path(os.environ["TF2_DIR"]) / "maps/mvm_decoy.bsp").resolve(strict=True)
        self.docker(
            "run", "--rm", "--pull=never", "--network=none", "--no-healthcheck",
            "--name", self.container, "-d", "--memory=2g", "--cpus=2",
            "-e", "ENABLE_FAKE_IP=0", "-e", "RCON_PASSWORD=" + secrets.token_hex(16),
            "-e", "SUMMON_START_MAP=mvm_decoy", "-v", f"{self.dir}:/test:ro",
            "-v", f"{smx}:{tf}/addons/sourcemod/plugins/summon.smx:ro",
            "-v", f"{bsp}:{tf}/maps/mvm_decoy.bsp:ro",
            "--entrypoint", "bash", os.environ["TF2_SUMMON_TEST_IMAGE"], "-c",
            "python3 /test/backend.py --serve & exec ./entrypoint.sh +sv_pure 2 +maxplayers 32 "
            "+map mvm_decoy +sv_lan 1 +sv_hibernate_when_empty 0",
        )
        self.addCleanup(self.docker, "stop", "-t", "7", self.container, check=False)
        for _ in range(60):
            if "running" in self.rcon("sm plugins info summon", check=False).lower():
                break
            time.sleep(1)
        else:
            self.fail("Summon plugin did not start")
        self.rcon(
            'sm_reserve_number 77; sm_reserve_backend_url "http://127.0.0.1:8888"; '
            'sm_reserve_api_key test; sm_reserve_owner 76561198000000001; '
            f'sm_reserve_ends_at {int(time.time()) + 3600}; '
            'sv_allow_point_servercommand official; tf_mvm_max_invaders 20; '
            'tf_bot_add 1 soldier red easy'
        )

    def command(self, seq, action, **fields):
        directive = {
            "seq": seq, "action": action, "revision_id": f"{seq:016x}", "map": "mvm_decoy",
            "sha256": hashlib.sha256(self.pop).hexdigest(), "size_bytes": len(self.pop),
            **fields,
        }
        tmp = self.dir / "reply.tmp"
        tmp.write_text(json.dumps({"success": True, "mvm_mission": directive}))
        tmp.replace(self.dir / "reply.json")
        self.rcon("sm_summon_mvm_sync")

    def wait_for(self, seq, status, popfile=None):
        for _ in range(40):
            time.sleep(0.5)
            raw = self.docker("exec", self.container, "cat", "/tmp/heartbeat", check=False)
            report = json.loads(raw or "{}")
            if (
                report.get("mvm_ack_seq") == seq and report.get("mvm_custom_status") == status
                and (popfile is None or report.get("mvm_popfile") == popfile)
            ):
                return report
        self.fail(f"Expected {seq} {status}, last heartbeat was {report}")

    def wait_for_message(self, message):
        for _ in range(20):
            log = self.docker("logs", self.container)
            if "[summon] " + message in log:
                return
            time.sleep(0.5)
        lines = [line for line in log.splitlines() if "ustom mission" in line]
        self.fail(f"Expected {message!r}, got {lines}")

    def wait_for_player_title(self, expected):
        """Wait for the file name that players' games turn into the mission title."""
        for _ in range(20):
            reply = self.rcon(
                'script printl("shown=" + NetProps.GetPropString(Entities.FindByClassname('
                'null, "tf_objective_resource"), "m_iszMvMPopfileName") + "=")'
            )
            if f"shown={expected}=" in reply:
                return
            time.sleep(0.5)
        self.fail(f"Expected {expected!r}, got {reply!r}")

    def switch_to_unexpected_file(self, playing):
        # TF2 only switches to a file that exists.
        folder = "tf/scripts/population/mvm_decoy_summon_"
        self.docker(
            "exec", self.container, "cp", f"{folder}{playing:016x}.pop", f"{folder}{'f' * 16}.pop"
        )
        self.rcon(f"tf_mvm_popfile mvm_decoy_summon_{'f' * 16}")

    def check_guard(self, active, cheats_guarded=False):
        result = self.rcon("sm_summon_rcon_command 76561198000000001 tf_bot_quota")
        self.assertIn("ERROR custom_mission_restricted" if active else "RESULT OK", result)
        invaders = 22 if active else 20
        self.assertIn(f'"tf_mvm_max_invaders" = "{invaders}"', self.rcon("tf_mvm_max_invaders"))
        point_commands = "disallow" if active or cheats_guarded else "official"
        self.assertIn(
            f'"sv_allow_point_servercommand" = "{point_commands}"',
            self.rcon("sv_allow_point_servercommand"),
        )
        files = self.docker(
            "exec", self.container, "find", "tf/scripts/population", "-name", "*_summon_*.pop"
        )
        self.assertEqual(bool(files.strip()), active)

    def test_repaired_mission_loads_without_the_companion_file(self):
        from app.services.mvm_popfile import validate_popfile

        mission = b"""#base custom_robots.pop
        WaveSchedule {
            Wave {
                WaveSpawn { Where spawnbot TotalCount 4 TFBot { Template Runner } }
                WaveSpawn { TotalCount 5 WaitBeforeStarting 10s Squad { Tank { Health 10000 } } }
            }
        }"""
        library = b"WaveSchedule { Templates { Runner { Class Scout ClassIcon custom_runner } } }"
        result = validate_popfile(mission, "mvm_decoy", libraries=[("custom_robots.pop", library)])
        self.assertTrue(result.ok, result.errors)
        self.pop = result.canonical_bytes
        self.assertNotIn(b"#base", self.pop)
        (self.dir / "mission.pop").write_bytes(self.pop)
        self.command(1, "load")
        self.wait_for(1, "active")
        self.check_guard(True)
        self.command(2, "restore")
        self.wait_for(2, "stock")
        self.check_guard(False)

    def test_restore_and_in_game_mission_switch(self):
        self.command(1, "load")
        self.wait_for(1, "active")
        self.check_guard(True)
        self.command(2, "restore")
        self.assertEqual(self.wait_for(2, "stock")["mvm_popfile"], "mvm_decoy")
        self.check_guard(False)

        self.command(3, "replace")
        self.wait_for(3, "active")
        self.check_guard(True)
        self.rcon("sm_mission advanced")
        stock = self.wait_for(3, "stock")
        self.assertEqual(stock["mvm_popfile"], "mvm_decoy_advanced")
        self.assertNotIn("mvm_custom_revision", stock)
        self.check_guard(False)

    def test_messages_name_the_mission(self):
        self.command(1, "load", name="playing 100%s")
        self.wait_for(1, "active")
        self.wait_for_message("Loaded custom mission: playing 100%s (1 wave).")
        # A failed load names the mission that failed, not the one still playing.
        self.command(2, "load", name="other", map="mvm_coaltown")
        self.wait_for(2, "failed", f"mvm_decoy_summon_{1:016x}")
        self.wait_for_message("Custom mission error (other): Server map does not match")
        self.switch_to_unexpected_file(1)
        self.wait_for(2, "quarantined", "mvm_decoy")
        self.wait_for_message("Custom mission quarantined: playing 100%s (TF2 ")

        # Older backends send no name.
        self.command(3, "load")
        self.wait_for(3, "active")
        self.wait_for_message("Loaded custom mission (1 wave).")
        self.command(4, "load", sha256="0" * 64)
        self.wait_for(4, "failed")
        self.wait_for_message("Custom mission error: Downloaded mission SHA-256")
        # Names too long for a chat line are cut between characters.
        self.command(5, "load", name="ミ" * 100)
        self.wait_for(5, "active")
        self.wait_for_message("Loaded custom mission: " + "ミ" * 21 + " (1 wave).")

    def test_players_see_the_mission_name_instead_of_the_file_id(self):
        first, second = (f"mvm_decoy_summon_{seq:016x}" for seq in (1, 2))
        self.command(1, "load", name="Foo_v1.2 100%s")
        # The backend is still told which file it is.
        self.wait_for(1, "active", first)
        self.wait_for_player_title("mvm_Foo_v1.2 100%s.pop")
        # Loading the same file again makes TF2 send the real path again.
        self.command(2, "load", name="Foo_v1.2 100%s", revision_id=f"{1:016x}")
        self.wait_for(2, "active", first)
        self.wait_for_player_title("mvm_Foo_v1.2 100%s.pop")
        # A replacement has the same name but is a different file.
        self.command(3, "replace", name="Foo_v1.2 100%s", revision_id=f"{2:016x}")
        self.wait_for(3, "active", second)
        self.wait_for_player_title("mvm_Foo_v1.2 100%s.pop")

        # An upload can be named after a stock mission. Switching to that one
        # must still end the custom mission.
        self.command(4, "load", name="decoy_advanced")
        self.wait_for(4, "active")
        self.wait_for_player_title("mvm_decoy_advanced.pop")
        self.rcon("sm_mission advanced")
        self.wait_for(4, "stock", "mvm_decoy_advanced")
        self.wait_for_player_title("scripts/population/mvm_decoy_advanced.pop")
        self.check_guard(False)

        # Older backends send no name.
        self.command(5, "load")
        playing = f"mvm_decoy_summon_{5:016x}"
        self.wait_for(5, "active", playing)
        self.wait_for_player_title(f"scripts/population/{playing}.pop")
        self.command(6, "restore")
        self.wait_for(6, "stock", "mvm_decoy")
        self.wait_for_player_title("scripts/population/mvm_decoy.pop")

    def test_failed_load_keeps_track_of_the_mission_still_playing(self):
        playing = f"mvm_decoy_summon_{1:016x}"
        self.command(1, "load")
        self.wait_for(1, "active")
        self.command(2, "load", map="mvm_coaltown")
        self.assertNotIn("mvm_custom_revision", self.wait_for(2, "failed", playing))
        # A bad download is no quarantine, which would end the mission being played.
        for seq, fields in enumerate(
            ({"sha256": "0" * 64}, {"size_bytes": len(self.pop) - 1}, {"sha256": "0"}), 3
        ):
            self.command(seq, "load", **fields)
            report = self.wait_for(seq, "failed", playing)
            self.assertEqual(report["mvm_custom_revision"], f"{seq:016x}")
        self.check_guard(True)

        self.switch_to_unexpected_file(1)
        report = self.wait_for(5, "quarantined", "mvm_decoy")
        self.assertEqual(report["mvm_custom_revision"], f"{1:016x}")
        self.assertIn("unexpected", report["mvm_custom_error"])
        self.check_guard(False)

    def test_mission_starts_after_a_later_one_failed_to_load(self):
        # TF2 counts no waves until somebody has joined.
        self.rcon("tf_bot_quota 0; tf_bot_kick all; changelevel mvm_decoy")
        time.sleep(15)
        self.command(1, "load")
        self.assertEqual(self.wait_for(1, "selected")["mvm_max_waves"], 0)
        self.command(2, "load", map="mvm_coaltown")
        self.wait_for(2, "failed")
        self.rcon("tf_bot_add 1 soldier red easy")
        report = self.wait_for(2, "active")
        self.assertEqual(report["mvm_custom_revision"], f"{1:016x}")
        self.assertNotIn("mvm_custom_error", report)
        self.check_guard(True)

    def test_quarantine_releases_only_the_mission_guard(self):
        self.command(1, "load")
        self.wait_for(1, "active")
        self.rcon("sv_cheats 1; sv_cheats 0")
        # Simulate the engine selecting a file but finding no playable waves.
        self.pop = b"WaveSchedule { StartingCurrency 100 }\n"
        (self.dir / "mission.pop").write_bytes(self.pop)
        self.command(2, "replace")
        report = self.wait_for(2, "quarantined", "mvm_decoy")
        self.assertIn("mvm_custom_error", report)
        self.check_guard(False, cheats_guarded=True)
        self.command(3, "restore")
        self.assertNotIn("mvm_custom_error", self.wait_for(3, "stock"))
        self.check_guard(False, cheats_guarded=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve"]:
        HTTPServer(("127.0.0.1", 8888), MissionBackend).serve_forever()
    else:
        unittest.main()
