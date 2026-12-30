import os
import re
import struct
import unittest
from pathlib import Path

from app.services.mvm_popfile import (
    MAX_MISSION_COOLDOWN_SECONDS,
    MAX_SENTRY_BUSTER_DAMAGE,
    MAX_SENTRY_BUSTER_KILLS,
    MAX_UPLOAD_BYTES,
    MAX_WARNINGS,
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


class MvMPopfileValidatorTests(unittest.TestCase):
    def assert_repair(self, raw, warning, strict_error, *, map_name="mvm_decoy"):
        strict = _validate_popfile(raw, map_name, compatibility=False)
        self.assertIn(strict_error, [e.code for e in strict.errors], strict)
        repaired = validate_popfile(raw, map_name)
        self.assertTrue(repaired.ok, repaired.errors)
        self.assertIn(warning, [w.code for w in repaired.warnings if w.requires_confirmation])
        clean = _validate_popfile(repaired.canonical_bytes, map_name, compatibility=False)
        self.assertTrue(clean.ok, clean.errors)
        self.assertEqual(clean.canonical_bytes, repaired.canonical_bytes)
        self.assertFalse(clean.warnings)
        return repaired.canonical_bytes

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

    def test_valid_minimal_popfile_canonicalizes_and_round_trips(self):
        res = validate_popfile(MINIMAL_DECOY_POP.encode("utf-8"), "mvm_decoy")
        self.assertTrue(res.ok, res.errors)
        self.assertIsNotNone(res.summary)
        self.assertEqual(res.summary.starting_currency, 1234)
        self.assertEqual(res.summary.wave_count, 1)
        self.assertEqual(res.summary.wavespawn_count, 1)
        self.assertEqual(res.summary.total_currency, 1434)

        res2 = validate_popfile(res.canonical_bytes, "mvm_decoy")
        self.assertTrue(res2.ok, res2.errors)
        self.assertEqual(res2.canonical_bytes, res.canonical_bytes)

    def test_population_and_advanced_aliases_preserve_strict_validation(self):
        raw = MINIMAL_DECOY_POP.replace("WaveSchedule", "PoPuLaTiOn").replace(
            "StartingCurrency", "Advanced 3\n    StartingCurrency"
        )
        result = validate_popfile(raw.encode(), "mvm_decoy")
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(
            [(w.code, w.line, w.requires_confirmation) for w in result.warnings],
            [("population_root_normalized", 4, False), ("advanced_normalized", 6, False)],
        )
        self.assertIn(b'Advanced "1"', result.canonical_bytes)
        self.assertIn(b"WaveSchedule", result.canonical_bytes)
        again = validate_popfile(result.canonical_bytes, "mvm_decoy")
        self.assertEqual(again.warnings, [])
        self.assertEqual(again.canonical_bytes, result.canonical_bytes)
        for bad, code in [
            (raw + "WaveSchedule {}", "extra_root"),
            (raw.replace("PoPuLaTiOn", "Other"), "invalid_root"),
            (raw.replace("Advanced 3", "Advanced 2"), "invalid_bool"),
            (raw.replace("Advanced 3", "Advanced 3 Advanced 0"), "duplicate_key"),
            (raw.replace("Action Trigger", "Action RunScriptCode"), "output_action_forbidden"),
            (raw.replace("WaitBeforeStarting 0", "WaitBeforeStarting 10sec"), "invalid_number"),
        ]:
            res = validate_popfile(bad.encode(), "mvm_decoy")
            self.assertIn(code, [e.code for e in res.errors])
            self.assertIsNone(res.canonical_bytes)

    def test_only_exact_icon_aliases_are_replaced_once_per_source(self):
        raw = """WaveSchedule {
            Templates { Fast { Class Scout ClassIcon ICON } }
            Wave {
                WaveSpawn { Where spawnbot TotalCount 1 TFBot { Template Fast } }
                WaveSpawn { Where spawnbot TotalCount 1 TFBot { Template Fast } }
            }
        }"""
        for name in ("heavy_steelfist", "scout_bat", "soldier_burstfire", "demoknight_samurai"):
            result = validate_popfile(raw.replace("ICON", name.upper() + "_GIANT").encode(), "mvm_decoy")
            self.assertTrue(result.ok, result.errors)
            self.assertEqual(len(result.warnings), 1)
            warning = result.warnings[0]
            self.assertEqual((warning.code, warning.line, warning.wave), ("class_icon_replaced", 2, None))
            self.assertTrue(warning.requires_confirmation)
            self.assertIn(f'ClassIcon "{name}"', result.canonical_text)
        stock = validate_popfile(raw.replace("ICON", "Sniper_bow_multi").encode(), "mvm_decoy")
        self.assertTrue(stock.ok, stock.errors)
        self.assertFalse(stock.warnings)
        for custom in ("other_giant", "scout_bat_giant_more"):
            output = self.assert_repair(raw.replace("ICON", custom).encode(),
                                        "class_icon_fallback", "unknown_class_icon")
            self.assertNotIn(b"ClassIcon", output)
        for bad in ("../scout_bat_giant", "folder/icon", "name.vmt", "x" * 65):
            rejected = validate_popfile(raw.replace("ICON", bad).encode(), "mvm_decoy")
            self.assertIn("unknown_class_icon", [e.code for e in rejected.errors])

    def test_only_valid_single_wave_mission_after_last_wave_is_omitted(self):
        raw = MINIMAL_DECOY_POP.replace("BeginAtWave 1", "BeginAtWave 2").replace(
            "RunForThisManyWaves 2", "RunForThisManyWaves 1"
        )
        result = validate_popfile(raw.encode(), "mvm_decoy")
        self.assertTrue(result.ok, result.errors)
        self.assertNotIn(b"Mission", result.canonical_bytes)
        self.assertEqual([w.code for w in result.warnings], ["inactive_mission_removed"])
        for bad, code in [
            (raw.replace("BeginAtWave 2", "BeginAtWave 3"), "out_of_range"),
            (raw.replace("RunForThisManyWaves 1", "RunForThisManyWaves 2"), "out_of_range"),
            (raw.replace("RunForThisManyWaves 1", ""), "out_of_range"),
            (raw.replace("T_TFBot_SentryBuster", "Missing"), "unresolved_template"),
            (raw.replace("Objective DestroySentries", "Objective Unknown"), "invalid_objective"),
        ]:
            res = validate_popfile(bad.encode(), "mvm_decoy")
            self.assertIn(code, [e.code for e in res.errors])
            self.assertIsNone(res.canonical_bytes)

    def test_unmatched_spawn_wait_never_drops_valid_or_unsafe_dependencies(self):
        raw = b"""WaveSchedule { Wave {
            WaveSpawn { Name a Where spawnbot TotalCount 1
                WaitForAllSpawned missing TFBot { Class Soldier } }
            WaveSpawn { Name b Where spawnbot TotalCount 1 TFBot { Class Scout } }
        } }"""
        result = validate_popfile(raw, "mvm_decoy")
        self.assertTrue(result.ok, result.errors)
        self.assertNotIn(b"WaitForAllSpawned", result.canonical_bytes)
        warning, = result.warnings
        self.assertEqual((warning.code, warning.line, warning.wave), ("unmatched_wait_removed", 3, 1))
        self.assertTrue(warning.requires_confirmation)
        forward = raw.replace(b"missing", b"B")
        valid = validate_popfile(forward, "mvm_decoy")
        self.assertIn(b'WaitForAllSpawned "B"', valid.canonical_bytes)
        self.assertEqual(valid.warnings, [])
        death = raw.replace(b"WaitForAllSpawned", b"WaitForAllDead")
        output = self.assert_repair(death, "unmatched_wait_removed", "unresolved_wavespawn_dependency")
        self.assertNotIn(b"WaitForAllDead", output)
        valid = validate_popfile(death.replace(b"missing", b"B"), "mvm_decoy")
        self.assertIn(b'WaitForAllDead "B"', valid.canonical_bytes)
        self.assertEqual(valid.warnings, [])
        for bad, code in [
            (raw.replace(b"missing", b"a"), "wavespawn_cycle"),
            (raw.replace(b"missing", b"bad/name"), "invalid_name"),
            (death.replace(b"missing", b"bad/name"), "invalid_name"),
            (death.replace(b"missing", b"a"), "wavespawn_cycle"),
            (forward.replace(b"Name b", b"Name b Support 1 WaitBetweenSpawns 2"),
             "dependency_on_infinite_support"),
            (forward.replace(b"Name b", b"Name b WaitForAllSpawned a"), "wavespawn_cycle"),
            (raw.replace(b"TotalCount 1", b"TotalCount 6 SpawnCount 2").replace(
                b"TFBot { Class Soldier }", b"Tank { StartingPathTrackNode boss_path_a1 }"
            ), "live_tank_limit_exceeded"),
        ]:
            res = validate_popfile(bad, "mvm_decoy")
            self.assertIn(code, [e.code for e in res.errors])

    def test_squad_repair_requires_whole_batches_and_existing_capacity(self):
        squad = b"Squad { TFBot { Class Scout } TFBot { Class Soldier } }"
        raw = (b"WaveSchedule { Wave { WaveSpawn { Where spawnbot TotalCount 4 "
               b"MaxActive 3 SpawnCount 1 " + squad + b" } } }")
        result = validate_popfile(raw, "mvm_decoy")
        self.assertTrue(result.ok, result.errors)
        self.assertEqual([w.code for w in result.warnings], ["squad_spawn_count_adjusted"])
        self.assertTrue(result.warnings[0].requires_confirmation)
        self.assertEqual(result.canonical_bytes, validate_popfile(
            raw.replace(b"SpawnCount 1", b"SpawnCount 2"), "mvm_decoy"
        ).canonical_bytes)
        for bad in [
            raw.replace(b"TotalCount 4", b"TotalCount 3"),
            raw.replace(b"MaxActive 3", b"MaxActive 1"),
            raw.replace(b"MaxActive 3", b""),
            raw.replace(squad, b"RandomChoice { " + squad + b" }"),
            raw.replace(squad, b"Support Limited " + squad),
        ]:
            res = validate_popfile(bad, "mvm_decoy")
            self.assertIn("spawn_smaller_than_squad", [e.code for e in res.errors])

    def test_warning_limit_cannot_hide_validation_errors(self):
        templates = " ".join(
            f"T{i} {{ Class Scout ClassIcon scout_bat_giant }}" for i in range(MAX_WARNINGS + 1)
        )
        raw = MINIMAL_DECOY_POP.replace("StartingCurrency", f"Templates {{ {templates} }} StartingCurrency")
        res = validate_popfile(raw.replace("TotalCount 8", "TotalCount 0").encode(), "mvm_decoy")
        self.assertIn("out_of_range", [e.code for e in res.errors])
        self.assertEqual(len(res.warnings), MAX_WARNINGS)
        self.assertEqual(res.warnings[-1].code, "warnings_truncated")
        self.assertTrue(res.warnings[-1].requires_confirmation)

    def test_rejects_binary_nul_invalid_utf8_and_bidi_chars(self):
        for name, raw, expected_code in [
            ("empty", b"", "empty_file"),
            ("oversized", b" " * (MAX_UPLOAD_BYTES + 1), "file_too_large"),
            ("zip_magic", b"PK\x03\x04dummy", "binary_file"),
            ("bsp_magic", b"VBSPdummy", "binary_file"),
            ("nul_byte", b"WaveSchedule\n{\n\x00}\n", "nul_byte"),
            ("bad_utf8", b"WaveSchedule { \xff }", "invalid_utf8"),
            ("bidi_rtl", "WaveSchedule { // \u202e\n}".encode("utf-8"), "invisible_character"),
            ("ctrl_bell", b"WaveSchedule { // \x07\n}", "control_character"),
        ]:
            with self.subTest(case=name):
                res = validate_popfile(raw, "mvm_decoy")
                self.assertFalse(res.ok)
                self.assertEqual(res.errors[0].code, expected_code)

    def test_rejects_include_and_bad_base_directives_with_line_numbers(self):
        cases = [
            ('#include "evil.pop"\nWaveSchedule {}', 1, "include_forbidden"),
            ('\n#base "../secret.pop"\nWaveSchedule {}', 2, "invalid_base_path"),
            ('\n\n#base "custom_bots.pop"\nWaveSchedule {}', 3, "base_not_allowed"),
            ('#base robot_standard.pop\n#base robot_standard.pop\nWaveSchedule {}', 2, "duplicate_base"),
            ('WaveSchedule\n{\n#base robot_standard.pop\n}', 3, "base_position"),
        ]
        for text, expected_line, expected_code in cases:
            with self.subTest(code=expected_code):
                res = validate_popfile(text.encode("utf-8"), "mvm_decoy")
                self.assertFalse(res.ok)
                self.assertEqual(res.errors[0].code, expected_code)
                self.assertEqual(res.errors[0].line, expected_line)

    def test_rejects_conditionals_escapes_extra_roots_and_duplicate_keys(self):
        res = validate_popfile(b"WaveSchedule\n{\n\tStartingCurrency [$SIGSEGV] 500\n}", "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertEqual(res.errors[0].code, "conditional_forbidden")
        self.assertEqual(res.errors[0].line, 3)

        res = validate_popfile(b'WaveSchedule\n{\n\tStartingCurrency "1\\"2"\n}', "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertEqual(res.errors[0].code, "escape_forbidden")
        self.assertEqual(res.errors[0].line, 3)

        res = validate_popfile(b"WaveSchedule {}\nExtraRoot {}", "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertEqual(res.errors[0].code, "extra_root")
        self.assertEqual(res.errors[0].line, 2)

        dup = MINIMAL_DECOY_POP.replace(
            "StartingCurrency 1234",
            "StartingCurrency 1234\n    StartingCurrency 9999",
        )
        res = validate_popfile(dup.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertTrue(any(e.code == "duplicate_key" and e.line == 7 for e in res.errors), res.errors)

    def test_rejects_dangerous_outputs_wildcards_params_delays_and_scripts(self):
        cases = [
            (
                'Target "wave_start_relay"\nAction Trigger',
                'Target "point_servercommand"\nAction Command\nParam "sv_cheats 1"',
                "output_param_or_delay_forbidden",
            ),
            (
                'Target wave_start_relay\n            Action Trigger',
                'Target wave_start_relay\n            Action Trigger\n            Delay 5',
                "output_param_or_delay_forbidden",
            ),
            (
                'Target wave_start_relay\n            Action Trigger',
                'Target "*"\n            Action Kill',
                "output_wildcard_forbidden",
            ),
            (
                'Target wave_start_relay\n            Action Trigger',
                'Target wave_start_relay\n            Action RunScriptCode',
                "output_action_forbidden",
            ),
            (
                'Target wave_start_relay\n            Action Trigger',
                'Target boss_deploy_relay\n            Action Trigger',
                "output_not_allowed",
            ),
        ]
        for old, new, code in cases:
            text = MINIMAL_DECOY_POP.replace(old, new) if old in MINIMAL_DECOY_POP else MINIMAL_DECOY_POP.replace(
                "Target wave_start_relay\n            Action Trigger", new
            )
            res = validate_popfile(text.encode("utf-8"), "mvm_decoy")
            self.assertFalse(res.ok, f"Expected failure for {code}")
            self.assertTrue(any(e.code == code for e in res.errors), res.errors)

    def test_rejects_template_cycle_and_unresolved_template(self):
        cycle = """WaveSchedule
{
    Templates
    {
        T_A { Template T_B }
        T_B { Template T_A }
    }
    Wave
    {
        WaveSpawn
        {
            Where spawnbot
            TotalCount 1
            SpawnCount 1
            TFBot { Template T_A }
        }
    }
}
"""
        res = validate_popfile(cycle.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertTrue(any(e.code == "template_cycle" for e in res.errors), res.errors)

        unresolved = MINIMAL_DECOY_POP.replace("T_TFBot_SentryBuster", "T_DoesNotExist")
        res = validate_popfile(unresolved.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertTrue(any(e.code == "unresolved_template" for e in res.errors), res.errors)

    def test_rejects_non_finite_numbers_and_bad_bounds(self):
        for bad_val, expected_code in [
            ("NaN", "non_finite_number"),
            ("Inf", "non_finite_number"),
            ("-Infinity", "non_finite_number"),
            ("0x10", "invalid_number"),
            ("1_0", "invalid_number"),
            ("999", "out_of_range"),
        ]:
            text = MINIMAL_DECOY_POP.replace("WaitBetweenSpawns 2", f"WaitBetweenSpawns {bad_val}")
            res = validate_popfile(text.encode("utf-8"), "mvm_decoy")
            self.assertFalse(res.ok, bad_val)
            self.assertTrue(any(e.code == expected_code for e in res.errors), (bad_val, res.errors))

    def test_rejects_wavespawn_dependency_cycle_and_endless_wave(self):
        cycle_wave = """WaveSchedule
{
    Wave
    {
        WaveSpawn
        {
            Name "a"
            WaitForAllDead "b"
            Where spawnbot
            TotalCount 1
            SpawnCount 1
            TFBot { Class Scout Skill Easy }
        }
        WaveSpawn
        {
            Name "b"
            WaitForAllDead "a"
            Where spawnbot
            TotalCount 1
            SpawnCount 1
            TFBot { Class Scout Skill Easy }
        }
    }
}
"""
        res = validate_popfile(cycle_wave.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertTrue(any(e.code == "wavespawn_cycle" and e.wave == 1 for e in res.errors), res.errors)

        endless = """WaveSchedule
{
    Wave
    {
        WaveSpawn
        {
            Where spawnbot
            TotalCount 10
            MaxActive 2
            SpawnCount 1
            WaitBetweenSpawns 5
            Support 1
            TFBot { Class Scout Skill Easy }
        }
    }
}
"""
        res = validate_popfile(endless.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertTrue(any(e.code == "endless_wave" and e.wave == 1 for e in res.errors), res.errors)

    def test_support_zero_is_absent_in_the_file_tf2_reads(self):
        finite = validate_popfile(MINIMAL_DECOY_POP.encode(), "mvm_decoy")
        explicit = MINIMAL_DECOY_POP.replace("TotalCount 8", "Support 0 TotalCount 8")
        result = validate_popfile(explicit.encode(), "mvm_decoy")
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.canonical_bytes, finite.canonical_bytes)
        self.assertNotIn(b"Support", result.canonical_bytes)

    def test_dependency_waits_for_every_spawn_with_the_same_name(self):
        mission = b"""WaveSchedule { Wave {
            WaveSpawn { Name a Where spawnbot TotalCount 1 TFBot { Class Soldier } }
            WaveSpawn { Name a Where spawnbot TotalCount 1 Support 1
                        WaitBetweenSpawns 2 TFBot { Class Scout } }
            WaveSpawn { WaitForAllDead a Where spawnbot TotalCount 1 TFBot { Class Pyro } }
        } }"""
        result = validate_popfile(mission, "mvm_decoy")
        self.assertIn("dependency_on_infinite_support", [e.code for e in result.errors])
        limited = validate_popfile(mission.replace(b"Support 1", b"Support Limited"), "mvm_decoy")
        self.assertTrue(limited.ok, limited.errors)
        self.assertIn(b'Support "Limited"', limited.canonical_bytes)

    def test_tank_batches_can_overlap_without_max_active(self):
        mission = b"""WaveSchedule { Wave {
            WaveSpawn { TotalCount 5 SpawnCount 1 WaitBetweenSpawns 1
                        Tank { Health 10000 Speed 75 StartingPathTrackNode boss_path_a1 } }
        } }"""
        output = self.assert_repair(mission, "tank_pacing_adjusted", "live_tank_limit_exceeded")
        self.assertIn(b'MaxActive "4"', output)
        capped = validate_popfile(mission.replace(b"SpawnCount", b"MaxActive 4 SpawnCount"), "mvm_decoy")
        self.assertTrue(capped.ok, capped.errors)
        self.assertEqual(capped.summary.tank_count, 5)

    def test_tank_dependencies_through_robot_groups(self):
        mission = b"""WaveSchedule { Wave {
            WaveSpawn { Name a TotalCount 3 Tank { StartingPathTrackNode boss_path_a1 } }
            WaveSpawn { Name b WaitForAllDead a Where spawnbot TotalCount 1 TFBot { Class Scout } }
            WaveSpawn { WaitForAllSpawned b TotalCount 4 Tank { StartingPathTrackNode boss_path_a1 } }
        } }"""
        serialized = validate_popfile(mission, "mvm_decoy")
        self.assertTrue(serialized.ok, serialized.errors)
        output = self.assert_repair(mission.replace(b"WaitForAllDead", b"WaitForAllSpawned"),
                                    "tank_pacing_adjusted", "live_tank_limit_exceeded")
        self.assertEqual(output.count(b'MaxActive "2"'), 2)

    def test_unlimited_support_tanks_need_a_live_cap(self):
        mission = b"""WaveSchedule { Wave {
            WaveSpawn { Where spawnbot TotalCount 1 TFBot { Class Scout } }
            WaveSpawn { TotalCount 1 Support 1 WaitBetweenSpawns 2
                        Tank { StartingPathTrackNode boss_path_a1 } }
        } }"""
        result = validate_popfile(mission, "mvm_decoy")
        self.assertIn("live_tank_limit_exceeded", [e.code for e in result.errors])
        capped = validate_popfile(mission.replace(b"Support", b"MaxActive 2 Support"), "mvm_decoy")
        self.assertTrue(capped.ok, capped.errors)

    def test_sentry_buster_threshold_keys(self):
        for dmg, kills in (("999999", "999"), ("0", "0")):
            pop = MINIMAL_DECOY_POP.replace(
                "CanBotsAttackWhileInSpawnRoom no",
                (
                    "CanBotsAttackWhileInSpawnRoom no\n"
                    f"    AddSentryBusterWhenDamageDealtExceeds {dmg}\n"
                    f"    AddSentryBusterWhenKillCountExceeds {kills}"
                ),
            )
            res = validate_popfile(pop.encode("utf-8"), "mvm_decoy")
            self.assertTrue(res.ok, res.errors)
            self.assertIn(f'AddSentryBusterWhenDamageDealtExceeds "{dmg}"'.encode(), res.canonical_bytes)
            self.assertIn(f'AddSentryBusterWhenKillCountExceeds "{kills}"'.encode(), res.canonical_bytes)
            res2 = validate_popfile(res.canonical_bytes, "mvm_decoy")
            self.assertTrue(res2.ok, res2.errors)
            self.assertEqual(res2.canonical_bytes, res.canonical_bytes)

        bad_cases = [
            ("AddSentryBusterWhenDamageDealtExceeds", "-1", "out_of_range"),
            ("AddSentryBusterWhenDamageDealtExceeds", str(MAX_SENTRY_BUSTER_DAMAGE + 1), "out_of_range"),
            ("AddSentryBusterWhenDamageDealtExceeds", "abc", "invalid_integer"),
            ("AddSentryBusterWhenKillCountExceeds", "-1", "out_of_range"),
            ("AddSentryBusterWhenKillCountExceeds", str(MAX_SENTRY_BUSTER_KILLS + 1), "out_of_range"),
            ("AddSentryBusterWhenKillCountExceeds", "1.5", "invalid_integer"),
        ]
        for key, bad_val, expected_code in bad_cases:
            pop = MINIMAL_DECOY_POP.replace(
                "CanBotsAttackWhileInSpawnRoom no",
                f"CanBotsAttackWhileInSpawnRoom no\n    {key} {bad_val}",
            )
            res = validate_popfile(pop.encode("utf-8"), "mvm_decoy")
            self.assertFalse(res.ok, (key, bad_val))
            self.assertTrue(
                any(e.code == expected_code and e.field == key for e in res.errors),
                (key, bad_val, res.errors),
            )

    def test_mission_cooldown_bounds_allow_suppression_values(self):
        for val in ("1000", "9000", "999999"):
            pop = (
                MINIMAL_DECOY_POP
                .replace("InitialCooldown 20", f"InitialCooldown {val}")
                .replace("CooldownTime 30", f"CooldownTime {val}")
            )
            res = validate_popfile(pop.encode("utf-8"), "mvm_decoy")
            self.assertTrue(res.ok, (val, res.errors))
            self.assertIn(f'InitialCooldown "{val}"'.encode(), res.canonical_bytes)
            self.assertIn(f'CooldownTime "{val}"'.encode(), res.canonical_bytes)
            res2 = validate_popfile(res.canonical_bytes, "mvm_decoy")
            self.assertTrue(res2.ok, res2.errors)
            self.assertEqual(res2.canonical_bytes, res.canonical_bytes)

        too_low = MINIMAL_DECOY_POP.replace("CooldownTime 30", "CooldownTime 4")
        output = self.assert_repair(too_low.encode(), "mission_cooldown_adjusted", "out_of_range")
        self.assertIn(b'CooldownTime "5"', output)
        for bad in ("0", "-1", "nan", "0.1"):
            raw = MINIMAL_DECOY_POP.replace("CooldownTime 30", f"CooldownTime {bad}")
            self.assertFalse(validate_popfile(raw.encode(), "mvm_decoy").ok)

        too_high_val = str(int(MAX_MISSION_COOLDOWN_SECONDS) + 1)
        for key, orig in (("InitialCooldown", "InitialCooldown 20"), ("CooldownTime", "CooldownTime 30")):
            res_hi = validate_popfile(
                MINIMAL_DECOY_POP.replace(orig, f"{key} {too_high_val}").encode("utf-8"),
                "mvm_decoy",
            )
            self.assertFalse(res_hi.ok, key)
            self.assertTrue(any(e.code == "out_of_range" and e.field == key for e in res_hi.errors), res_hi.errors)

        ws_wait_hi = MINIMAL_DECOY_POP.replace("WaitBetweenSpawns 2", "WaitBetweenSpawns 301")
        res_ws = validate_popfile(ws_wait_hi.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res_ws.ok)
        self.assertTrue(any(e.code == "out_of_range" and e.field == "WaitBetweenSpawns" for e in res_ws.errors), res_ws.errors)

    def test_support_one_wait_clamping_and_rejection(self):
        base = """WaveSchedule { Wave {
            WaveSpawn { Where spawnbot TotalCount 1 TFBot { Class Scout } }
            WaveSpawn { %s }
        } }"""

        # Robot Support 1 with MaxActive and WaitBetweenSpawns 0 -> clamped to 1
        r1 = validate_popfile(
            (base % "Where spawnbot TotalCount 10 MaxActive 4 SpawnCount 1 WaitBetweenSpawns 0 Support 1 TFBot { Class Scout }").encode(),
            "mvm_decoy",
        )
        self.assertTrue(r1.ok, r1.errors)
        self.assertIn(b'WaitBetweenSpawns "1"', r1.canonical_bytes)
        self.assertIn("support_wait_adjusted", [w.code for w in r1.warnings if w.requires_confirmation])
        self.assertEqual(validate_popfile(r1.canonical_bytes, "mvm_decoy").canonical_bytes, r1.canonical_bytes)

        # Robot Support 1 with MaxActive and omitted wait keys -> inserts WaitBetweenSpawns "1"
        r2 = validate_popfile(
            (base % "Where spawnbot TotalCount 10 MaxActive 4 SpawnCount 1 Support 1 TFBot { Class Scout }").encode(),
            "mvm_decoy",
        )
        self.assertTrue(r2.ok, r2.errors)
        self.assertIn(b'WaitBetweenSpawns "1"', r2.canonical_bytes)
        self.assertEqual(validate_popfile(r2.canonical_bytes, "mvm_decoy").canonical_bytes, r2.canonical_bytes)

        # Robot Support 1 with MaxActive and both WaitBetweenSpawns 0 & WaitBetweenSpawnsAfterDeath 0 -> both clamped
        r3 = validate_popfile(
            (base % "Where spawnbot TotalCount 10 MaxActive 4 SpawnCount 1 WaitBetweenSpawns 0 WaitBetweenSpawnsAfterDeath 0 Support 1 TFBot { Class Scout }").encode(),
            "mvm_decoy",
        )
        self.assertTrue(r3.ok, r3.errors)
        self.assertIn(b'WaitBetweenSpawns "1"', r3.canonical_bytes)
        self.assertIn(b'WaitBetweenSpawnsAfterDeath "1"', r3.canonical_bytes)
        self.assertEqual(validate_popfile(r3.canonical_bytes, "mvm_decoy").canonical_bytes, r3.canonical_bytes)

        # Robot Support 1 WITHOUT MaxActive and wait < 1 -> still rejected
        r4 = validate_popfile(
            (base % "Where spawnbot TotalCount 10 SpawnCount 1 WaitBetweenSpawns 0 Support 1 TFBot { Class Scout }").encode(),
            "mvm_decoy",
        )
        self.assertFalse(r4.ok)
        self.assertIn("support_missing_wait", [e.code for e in r4.errors])

        # Tank Support 1 (even with MaxActive 2) and wait < 1 -> still rejected
        r5 = validate_popfile(
            (base % "TotalCount 1 MaxActive 2 SpawnCount 1 WaitBetweenSpawns 0 Support 1 Tank { StartingPathTrackNode boss_path_a1 }").encode(),
            "mvm_decoy",
        )
        self.assertFalse(r5.ok)
        self.assertIn("support_missing_wait", [e.code for e in r5.errors])

    def test_rejects_forbidden_sigsegv_and_lua_blocks(self):
        for key in ("PointTemplates", "LuaScript", "PeriodicSpawn", "RandomPlacement", "ExtraSpawnPoint"):
            text = MINIMAL_DECOY_POP.replace(
                "CanBotsAttackWhileInSpawnRoom no",
                f"CanBotsAttackWhileInSpawnRoom no\n    {key} {{ }}",
            )
            res = validate_popfile(text.encode("utf-8"), "mvm_decoy")
            self.assertFalse(res.ok, key)
            self.assertTrue(any(e.code == "forbidden_feature" for e in res.errors), (key, res.errors))

    def test_rejects_tank_on_mannhattan_and_excess_live_tanks(self):
        tank_pop = """WaveSchedule
{
    Wave
    {
        WaveSpawn
        {
            TotalCount 1
            SpawnCount 1
            Tank
            {
                Health 10000
                Speed 75
                StartingPathTrackNode boss_path_a1
            }
        }
    }
}
"""
        res = validate_popfile(tank_pop.encode("utf-8"), "mvm_decoy")
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.summary.tank_count, 1)

        res_mh = validate_popfile(tank_pop.encode("utf-8"), "mvm_mannhattan")
        self.assertFalse(res_mh.ok)
        self.assertTrue(any(e.code == "tank_not_supported_on_map" for e in res_mh.errors), res_mh.errors)

        too_many_live = tank_pop.replace("TotalCount 1\n            SpawnCount 1", "TotalCount 5\n            SpawnCount 5")
        res_live = validate_popfile(too_many_live.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res_live.ok)
        self.assertTrue(any(e.code == "tank_spawn_count_exceeded" for e in res_live.errors), res_live.errors)

    def test_rejects_unknown_item_and_attribute_and_bad_spawn(self):
        bad_spawn = MINIMAL_DECOY_POP.replace("Where spawnbot", "Where spawnbot_fake_99", 1)
        res = validate_popfile(bad_spawn.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertTrue(any(e.code == "invalid_spawn" for e in res.errors), res.errors)

        bad_item = MINIMAL_DECOY_POP.replace("TF_WEAPON_SCATTERGUN", "Evil Custom Gun")
        res = validate_popfile(bad_item.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertTrue(any(e.code == "unknown_item" for e in res.errors), res.errors)

        bad_attr = MINIMAL_DECOY_POP.replace('"fire rate bonus" 0.8', '"totally_fake_attr" 1')
        res = validate_popfile(bad_attr.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertTrue(any(e.code == "unknown_attribute" for e in res.errors), res.errors)

    def test_rejects_excessive_nesting_depth(self):
        deep = "WaveSchedule " + "{ a " * 25 + "1" + " }" * 25
        res = validate_popfile(deep.encode("utf-8"), "mvm_decoy")
        self.assertFalse(res.ok)
        self.assertEqual(res.errors[0].code, "max_depth_exceeded")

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

        checked_pass = 0
        for name in sorted(entries):
            arch_idx, offset, length, preload, data_offset = entries[name]
            src = vpk_dir if arch_idx == 0x7FFF else tf_dir / f"tf2_misc_{arch_idx:03d}.vpk"
            with src.open("rb") as af:
                af.seek((data_offset if arch_idx == 0x7FFF else 0) + offset)
                raw = preload + af.read(length)
            m = re.match(r"^(mvm_(?:ghost_town|[a-z0-9]+))", name)
            res = validate_popfile(raw, m.group(1))
            if res.ok:
                checked_pass += 1
                res2 = validate_popfile(res.canonical_bytes, m.group(1))
                self.assertTrue(res2.ok, f"Round-trip failed for {name}: {res2.errors}")
                self.assertEqual(res2.canonical_bytes, res.canonical_bytes)
        self.assertGreaterEqual(checked_pass, 30)


if __name__ == "__main__":
    unittest.main()
