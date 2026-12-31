import os
import re
import struct
import unittest
from pathlib import Path

from app.services.mvm_popfile import (
    MAX_ATTRIBUTES_PER_BLOCK,
    MAX_ITEMS_PER_BOT,
    MAX_UPLOAD_BYTES,
    MAX_WARNINGS,
    MAX_WAVES,
    _validate_popfile,
    approved_mvm_maps,
    validate_popfile,
)


MINIMAL_DECOY_POP = """#base robot_standard.pop
#base robot_giant.pop

WaveSchedule
{
    StartingCurrency 1234
    RespawnWaveTime 6
    CanBotsAttackWhileInSpawnRoom no

    Mission
    {
        Objective DestroySentries
        InitialCooldown 20
        Where spawnbot
        BeginAtWave 1
        RunForThisManyWaves 2
        CooldownTime 30
        DesiredCount 1
        TFBot
        {
            Template T_TFBot_SentryBuster
        }
    }

    Wave
    {
        StartWaveOutput
        {
            Target wave_start_relay
            Action Trigger
        }
        DoneOutput
        {
            Target wave_finished_relay
            Action Trigger
        }
        WaveSpawn
        {
            Name "w1_scouts"
            Where spawnbot
            TotalCount 8
            MaxActive 4
            SpawnCount 2
            WaitBeforeStarting 0
            WaitBetweenSpawns 2
            TotalCurrency 200
            TFBot
            {
                Class Scout
                Skill Easy
                Item "TF_WEAPON_SCATTERGUN"
                ItemAttributes
                {
                    ItemName "TF_WEAPON_SCATTERGUN"
                    "fire rate bonus" 0.8
                }
            }
        }
    }
}
"""



def schedule(waves, header=""):
    return f"WaveSchedule {{ {header} {waves} }}"


def wave(body, header=""):
    return schedule(f"Wave {{ {body} }}", header)


def group(robot="Class Scout", fields=""):
    return f"WaveSpawn {{ Where spawnbot TotalCount 1 {fields} TFBot {{ {robot} }} }}"


class PopfileTestCase(unittest.TestCase):
    def accepted(self, raw, *codes, confirm=False, map_name="mvm_decoy", libraries=(), ignore_other=False):
        """Check the warnings, and that the stored file needs no more repairs."""
        raw = raw.encode() if isinstance(raw, str) else raw
        result = validate_popfile(raw, map_name, libraries=libraries)
        self.assertTrue(result.ok, result.errors)
        found = {w.code for w in result.warnings}
        self.assertEqual(found & set(codes) if ignore_other else found, set(codes))
        self.assertEqual(any(w.requires_confirmation for w in result.warnings), confirm, result.warnings)
        again = validate_popfile(result.canonical_bytes, map_name)
        self.assertEqual(again.canonical_bytes, result.canonical_bytes)
        self.assertFalse(any(w.requires_confirmation for w in again.warnings), again.warnings)
        if confirm:
            strict = _validate_popfile(raw, map_name, compatibility=False)
            self.assertNotEqual(strict.canonical_bytes, result.canonical_bytes)
        return result.canonical_text

    def rejected(self, raw, code, *, line=None, map_name="mvm_decoy", libraries=()):
        raw = raw.encode() if isinstance(raw, str) else raw
        result = validate_popfile(raw, map_name, libraries=libraries)
        self.assertFalse(result.ok)
        self.assertIsNone(result.canonical_bytes)
        self.assertIn(code, {e.code for e in result.errors}, result.errors)
        if line is not None:
            self.assertEqual({e.line for e in result.errors if e.code == code}, {line})
        return result


class MvMPopfileValidatorTests(PopfileTestCase):
    def test_approved_maps_include_all_seven_official_maps(self):
        self.assertEqual(
            set(approved_mvm_maps()),
            {
                "mvm_bigrock",
                "mvm_coaltown",
                "mvm_decoy",
                "mvm_ghost_town",
                "mvm_mannhattan",
                "mvm_mannworks",
                "mvm_rottenburg",
            },
        )
        self.rejected(MINIMAL_DECOY_POP, "unsupported_map", map_name="mvm_custom")

    def test_valid_minimal_popfile_canonicalizes_and_round_trips(self):
        self.accepted(MINIMAL_DECOY_POP)
        summary = validate_popfile(MINIMAL_DECOY_POP.encode(), "mvm_decoy").summary
        self.assertEqual(summary.starting_currency, 1234)
        self.assertEqual(summary.wave_count, 1)
        self.assertEqual(summary.wavespawn_count, 1)
        self.assertEqual(summary.total_currency, 1434)

    def test_odd_gameplay_values_are_kept(self):
        for fields in (
            'Health "500000"', 'Name "Ünïcode; name"', 'Tag "any tag"', 'MaxVisionRange "99999"',
            'Attributes "SuppressFire"', 'Skill "Expert"', 'AutoJumpMin "0"',
        ):
            with self.subTest(fields=fields):
                self.assertIn(fields, self.accepted(wave(group(f"Class Scout {fields}"))))
        for attribute in (
            '"damage bonus" "5000"', '"fire rate bonus" "0"', '"fire rate bonus" "-1"',
            '"move speed bonus" "0.001"', '"override footstep sound set" "200"',
            '"set item tint RGB" "99999999"', '"custom name attr" "some text"',
        ):
            with self.subTest(attribute=attribute):
                self.assertIn(attribute, self.accepted(wave(group(
                    f"Class Scout CharacterAttributes {{ {attribute} }}"))))
        output = self.accepted(wave(group(
            'Class Scout Item "Made Up Gun" ItemAttributes { ItemName "Made Up Gun" "made up attribute" 5 }'
        )), "unknown_item", "unknown_attribute")
        self.assertIn('Item "Made Up Gun"', output)
        self.assertIn('"made up attribute" "5"', output)

    def test_unusual_waves_are_kept(self):
        for fields in (
            'WaitBeforeStarting "9000"', 'WaitBetweenSpawns "0"', 'MaxActive "300"',
            'Support "1"', 'Support "Limited"', 'DoneWarningSound "music.mvm_end_wave"', 'RandomSpawn "1"',
        ):
            with self.subTest(fields=fields):
                self.assertIn(fields, self.accepted(wave(group() + group(fields=fields))))
        self.assertIn('TotalCount "9000"', self.accepted(wave(group().replace("TotalCount 1", "TotalCount 9000"))))
        self.accepted(schedule("Wave { " + group() * 60 + " } Wave { " + group() + " }"))
        self.accepted(schedule("Wave { " + group() + " } Wave { " + group(fields="Support 1") + " }"), "endless_wave")
        self.accepted(schedule("Wave { " + group() + " } Wave { }"), "empty_wave")
        # Some missions use a group without robots only for its outputs.
        output = self.accepted(wave(
            "WaveSpawn { Name door StartWaveOutput { Target gate Action Open } }" + group(fields="WaitForAllDead door")
        ), "missing_spawner")
        self.assertIn('Target "gate"', output)
        self.assertIn('WaitForAllDead "door"', output)

    def test_mixed_and_nested_spawners_are_kept(self):
        tank = "Tank { StartingPathTrackNode boss_path_1 }"
        output = self.accepted(wave(
            "WaveSpawn { Where spawnbot TotalCount 4 Squad { ShouldPreserveSquad 1 FormationSize 100 "
            "TFBot { Class Scout } RandomChoice { TFBot { Class Pyro } TFBot { Class Spy } } " + tank + " } }"
        ))
        for text in ("Squad", "RandomChoice", "Tank", 'ShouldPreserveSquad "1"', 'FormationSize "100"'):
            self.assertIn(text, output)
        mission = "Mission { Objective Spy Where spawnbot DesiredCount 2 Squad { TFBot { Class Spy } } }"
        self.assertIn("Squad", self.accepted(schedule(mission + " Wave { " + group() + " }")))

    def test_classes_match_by_prefix_like_tf2(self):
        for name, expected in (("heavyweapon", "Heavy"), ("soldier_buff_giant", "Soldier"), ("DEMOMAN", "Demoman")):
            self.assertIn(f'Class "{expected}"', self.accepted(wave(group(f"Class {name}"))))

    def test_outputs_keep_everything_except_scripts_and_commands(self):
        def output(body):
            return wave(f"StartWaveOutput {{ {body} }} " + group())

        text = self.accepted(output('Target "any entity" Action SetHealth Param "5 5" Delay 2.5'))
        for expected in ('Target "any entity"', 'Action "SetHealth"', 'Param "5 5"', 'Delay "2.5"'):
            self.assertIn(expected, text)
        for body in (
            'Target x Action RunScriptCode Param "SendToServerConsole(`quit`)"',
            'Target x Action runscriptfile Param evil',
            'Target x Action CallScriptFunction Param evil',
            'Target point_servercommand Action Command Param "sv_cheats 1"',
            'Target x Action AddOutput Param "OnUser1 point_servercommand:Command:quit:0:1"',
            'Target x Action RunScriptCode Param "\nfunction a()\n{\n}\n"',
        ):
            with self.subTest(body=body):
                codes = {"output_action_forbidden"} | ({"string_joined"} if "\n" in body else set())
                text = self.accepted(output(body), *codes, confirm=True)
                self.assertNotIn("StartWaveOutput", text)
        self.accepted(output("Action Trigger"), "output_incomplete", confirm=True)

    def test_text_is_read_like_tf2_reads_it(self):
        body = " Wave { " + group() + " } "
        cases = [
            (f"Population {{ {body} }}", None),
            (f"WaveSchedule {{ {body}", "unclosed_block"),
            (f"WaveSchedule {{ {body} }} }} Wave {{ }}", "extra_root"),
            (f"WaveSchedule {{ {body} StartingCurrency }}", "missing_value"),
            (f"WaveSchedule {{ StartingCurrency 5 StartingCurrency 9 {body} }}", "duplicate_key"),
            (f"WaveSchedule {{ StartingCurrency [$X360] 9 {body} }}", "conditional_skipped"),
            (f"WaveSchedule {{ StartingCurrency 9 [$X360] {body} }}", "conditional_skipped"),
            (f"WaveSchedule {{ LuaScript [$SIGSEGV] {{ }} {body} }}", "conditional_skipped"),
            (f'#base robot_giant.pop\n"#base" "Robot_Giant.pop"\nWaveSchedule {{ {body} }}', "duplicate_base"),
            (wave(group('Class Scout Name "two\n lines"')), "string_joined"),
            (wave(group('Class Scout Name "zero\u200bwidth"')), "invisible_character"),
            (wave(group("Class Scout Name caf\u00e9")).encode("cp1252"), "encoding_converted"),
            (wave(group("Class Scout Name caf\u00e9")).encode("utf-16"), None),
        ]
        for raw, code in cases:
            with self.subTest(code=code, raw=raw[:60]):
                raw = raw.encode() if isinstance(raw, str) else raw
                result = validate_popfile(raw, "mvm_decoy")
                self.assertTrue(result.ok, result.errors)
                if code:
                    self.assertIn(code, {w.code for w in result.warnings})
        self.assertIn('StartingCurrency "9"', self.accepted(cases[4][0], "duplicate_key"))
        self.assertIn('Name "two lines"', self.accepted(cases[9][0], "string_joined"))
        self.assertIn('Name "café"', self.accepted(cases[11][0], "encoding_converted"))
        self.assertIn('Name "Bob"', self.accepted(
            wave(group('Class Scout Name \\"Bob\\"')), "escaped_quotes", confirm=True))

    def test_unreadable_and_oversized_files_are_refused(self):
        body = " Wave { " + group() + " } "
        for code, line, raw in (
            ("empty_file", 1, b""),
            ("file_too_large", 1, b" " * (MAX_UPLOAD_BYTES + 1)),
            ("binary_file", 1, b"PK\x03\x04dummy"),
            ("binary_file", 1, b"VBSPdummy"),
            ("nul_byte", 3, b"WaveSchedule\n{\n\x00}\n"),
            ("missing_waveschedule", 1, "// nothing here"),
            ("unexpected_top_level", 2, "\nWaveSchedule 5"),
            ("unexpected_brace", 2, "WaveSchedule {\n{ } }"),
            ("unterminated_string", 2, 'WaveSchedule {\n Name "oops\n Wave { }\n }'),
            ("token_too_long", 1, "WaveSchedule { Name " + "a" * 2000 + body + "}"),
            ("max_depth_exceeded", 1, "WaveSchedule " + "{ a " * 25 + "1" + " }" * 25),
            ("too_many_nodes", 1, "WaveSchedule { " + "a b " * 60_001 + "}"),
            ("no_waves", 1, "WaveSchedule { Wave { } }"),
            ("too_many_waves", 1, schedule(("Wave { " + group() + " } ") * (MAX_WAVES + 1))),
            ("too_many_items", 1, wave(group("Class Scout " + "Item a " * (MAX_ITEMS_PER_BOT + 1)))),
            ("too_many_attributes", 1, wave(group(
                "Class Scout CharacterAttributes { " + "a 1 " * (MAX_ATTRIBUTES_PER_BLOCK + 1) + " }"))),
        ):
            with self.subTest(code=code):
                self.rejected(raw, code, line=line)

    def test_files_cannot_reach_beyond_the_mission(self):
        body = "WaveSchedule { Wave { " + group() + " } }"
        self.rejected('#include "evil.pop"\n' + body, "include_forbidden", line=1)
        for name in ("../secret.pop", "/etc/passwd", "a\\b.pop"):
            self.rejected(f'\n#base "{name}"\n' + body, "invalid_base_path", line=2)
        self.accepted("WaveSchedule { #base evil.pop Wave { " + group() + " } }", "base_position", confirm=True)
        for key in ("PointTemplates", "LuaScript", "PeriodicSpawn", "RandomPlacement", "ExtraSpawnPoint"):
            text = self.accepted(wave(group(), f"{key} {{ OnSpawnOutput {{ }} }}"), "forbidden_feature", confirm=True)
            self.assertNotIn(key, text)

    def test_numbers_must_be_finite_and_readable(self):
        for bad, code in (("NaN", "non_finite_number"), ("-Infinity", "non_finite_number"), ("abc", "invalid_number")):
            self.rejected(MINIMAL_DECOY_POP.replace("WaitBetweenSpawns 2", f"WaitBetweenSpawns {bad}"), code)
            self.rejected(wave(group(), f"StartingCurrency {bad}"), code)
        self.rejected(MINIMAL_DECOY_POP.replace('bonus" 0.8', 'bonus" nan'), "non_finite_number")
        for written, stored in (("10sec", "10"), (".5", "0.5"), ("1e3", "1000"), ("0.0000001", "0.0000001")):
            codes = ["number_normalized"] if written == "10sec" else []
            text = self.accepted(wave(group(fields=f"WaitBetweenSpawns {written}")), *codes)
            self.assertIn(f'WaitBetweenSpawns "{stored}"', text)

    def test_support_zero_is_absent_in_the_file_tf2_reads(self):
        explicit = MINIMAL_DECOY_POP.replace("TotalCount 8", "Support 0 TotalCount 8")
        self.assertEqual(self.accepted(explicit), self.accepted(MINIMAL_DECOY_POP))

    def test_warning_limit_cannot_hide_validation_errors(self):
        robots = " ".join(group(f"Class Scout ClassIcon custom_{i}") for i in range(MAX_WARNINGS + 1))
        result = self.rejected(wave(robots + group(fields="WaitBetweenSpawns nan")), "non_finite_number")
        self.assertEqual(len(result.warnings), MAX_WARNINGS)
        self.assertEqual(result.warnings[-1].code, "warnings_truncated")

    def test_hidden_warnings_ask_for_confirmation_only_when_one_needs_it(self):
        robots = " ".join(group(f"Class Scout ClassIcon custom_{i}") for i in range(MAX_WARNINGS + 1))
        for extra, confirm in (("", False), (group("Class Scout Skill Unknown"), True)):
            result = validate_popfile(wave(robots + extra).encode(), "mvm_decoy")
            self.assertTrue(result.ok, result.errors)
            self.assertEqual(result.warnings[-1].code, "warnings_truncated")
            self.assertEqual([w.requires_confirmation for w in result.warnings], [False] * (MAX_WARNINGS - 1) + [confirm])

    def test_stock_vpk_clean_missions_pass_and_round_trip(self):
        if not os.getenv("TF2_DIR"):
            self.skipTest("Set TF2_DIR to the game's tf directory to test stock missions")
        tf_dir = Path(os.environ["TF2_DIR"])
        vpk_dir = tf_dir / "tf2_misc_dir.vpk"
        if not vpk_dir.is_file():
            self.skipTest("Local TF2 VPK not available")

        def read_cstr(f):
            buf = bytearray()
            while True:
                b = f.read(1)
                if not b or b == b"\x00":
                    return buf.decode("latin1")
                buf += b

        entries = {}
        with vpk_dir.open("rb") as f:
            sig, ver, tree_size = struct.unpack("<III", f.read(12))
            header_size = 12 + (16 if ver == 2 else 0)
            if ver == 2:
                f.read(16)
            while True:
                ext = read_cstr(f)
                if not ext:
                    break
                while True:
                    path = read_cstr(f)
                    if not path:
                        break
                    while True:
                        name = read_cstr(f)
                        if not name:
                            break
                        _crc, preload_bytes, arch_idx, offset, length, _term = struct.unpack(
                            "<IHHIIH", f.read(18)
                        )
                        preload = f.read(preload_bytes)
                        if path == "scripts/population" and name.startswith("mvm_"):
                            entries[name] = (arch_idx, offset, length, preload, header_size + tree_size)

        checked = 0
        for name in sorted(entries):
            arch_idx, offset, length, preload, data_offset = entries[name]
            src = vpk_dir if arch_idx == 0x7FFF else tf_dir / f"tf2_misc_{arch_idx:03d}.vpk"
            with src.open("rb") as af:
                af.seek((data_offset if arch_idx == 0x7FFF else 0) + offset)
                raw = preload + af.read(length)
            m = re.match(r"^(mvm_(?:ghost_town|[a-z0-9]+))", name)
            if m.group(1) not in approved_mvm_maps():
                continue
            with self.subTest(mission=name):
                res = validate_popfile(raw, m.group(1))
                self.assertTrue(res.ok, res.errors)
                self.assertEqual([w for w in res.warnings if w.requires_confirmation], [])
                checked += 1
        self.assertGreaterEqual(checked, 30)


if __name__ == "__main__":
    unittest.main()
