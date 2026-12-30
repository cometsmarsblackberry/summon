import unittest
from unittest.mock import patch

from app.services.mvm_popfile import (
    MAX_ATTRIBUTES_PER_BLOCK, MAX_ITEMS_PER_BOT, MAX_UPLOAD_BYTES,
    _validate_popfile, validate_popfile,
)


def wave(body):
    return b"WaveSchedule { Wave { " + body + b" } }"


def robots(fields):
    return wave(b"WaveSpawn { Where spawnbot TotalCount 1 TFBot { " + fields + b" } }")


class PopfileCompatibilityTests(unittest.TestCase):
    def repaired(self, raw, *, library=None, map_name="mvm_decoy"):
        result = validate_popfile(raw, map_name, library=library)
        self.assertTrue(result.ok, result.errors)
        self.assertTrue(any(w.requires_confirmation for w in result.warnings))
        clean = _validate_popfile(result.canonical_bytes, map_name, compatibility=False)
        self.assertTrue(clean.ok, clean.errors)
        self.assertEqual(clean.canonical_bytes, result.canonical_bytes)
        self.assertEqual(clean.warnings, [])
        return result.canonical_bytes

    def rejected(self, raw, code, *, library=None, map_name="mvm_decoy"):
        result = validate_popfile(raw, map_name, library=library)
        self.assertFalse(result.ok)
        self.assertIsNone(result.canonical_bytes)
        self.assertIn(code, {e.code for e in result.errors}, result.errors)

    def test_companion_only_imports_referenced_templates_transitively(self):
        raw = b"#base robot_standard.pop\n#base Bots.pop\n" + robots(b"Template Runner")
        library = b"""WaveSchedule { Templates {
            Runner { Template Parent } Parent { Class Scout } Unused { Class Medic }
        } }"""
        output = self.repaired(raw, library=("bots.pop", library))
        self.assertIn(b"#base robot_standard.pop", output)
        self.assertNotIn(b"bots.pop", output.lower())
        self.assertIn(b'Template "Parent"', output)
        self.assertIn(b'Class "Scout"', output)
        self.assertNotIn(b"Unused", output)
        self.rejected(raw, "base_not_allowed")
        self.rejected(raw, "base_not_allowed", library=("missing.pop", library))
        for name in ("../bots.pop", "/bots.pop", "bots.zip", "robot_standard.pop", "a\\b.pop"):
            self.rejected(raw, "invalid_library_name", library=(name, library))
        self.rejected(raw, "file_too_large", library=("bots.pop", library.ljust(MAX_UPLOAD_BYTES)))

    def test_library_has_no_directives_trust_or_extra_roots(self):
        raw = b"#base bots.pop\n" + robots(b"Template Runner")
        lib = b"WaveSchedule { Templates { Runner { Class Scout } } }"
        for bad, code in [
            (b"#include file.pop\n" + lib, "include_forbidden"),
            (b"#base robot_standard.pop\n" + lib, "base_forbidden"),
            (lib + b" WaveSchedule {}", "invalid_library"),
            (lib.replace(b"Templates", b"Wave {} Templates"), "invalid_library"),
            (lib.replace(b"Runner", b"Runner {} runner"), "duplicate_template"),
            (lib.replace(b"Class Scout", b"Template Runner"), "template_cycle"),
            (lib.replace(b"Class Scout", b"Template Unknown"), "unresolved_template"),
            (lib.replace(b"Class Scout", b"Class Scout LuaScript abc"), "forbidden_feature"),
            (lib.replace(b"Class Scout", b"Class Scout CharacterAttributes { \"damage bonus\" NaN }"),
             "non_finite_number"),
        ]:
            with self.subTest(code=code):
                self.rejected(raw, code, library=("bots.pop", bad))
        collision = raw.replace(b"WaveSchedule {", b"WaveSchedule { Templates { Runner { Class Heavyweapons } }")
        self.rejected(collision, "duplicate_template", library=("bots.pop", lib))

    def test_repairs_count_source_fields_and_all_template_expansions(self):
        self.rejected(robots(b'Class Scout ' + b'Item "Killer\'s Kabuto" ' * (MAX_ITEMS_PER_BOT + 1)),
                      "too_many_items")
        self.rejected(robots(b'Class Scout CharacterAttributes { ' +
                             b'"override footstep sound set" 11 ' * (MAX_ATTRIBUTES_PER_BLOCK + 1) + b'}'),
                      "too_many_attributes")
        raw = b"#base bots.pop\n" + robots(b"Template Runner")
        library = b"WaveSchedule { Templates { Runner { Class Scout } } }"
        with patch("app.services.mvm_popfile.MAX_EXPANDED_NODES", 1):
            self.rejected(raw, "expansion_budget_exceeded", library=("bots.pop", library))

    def test_repeated_template_only_warns_once_per_source_change(self):
        raw = b"""WaveSchedule {
            Templates { Runner { Class Scout CharacterAttributes {
                "damage bonus" 2 "damage bonus" 3 "override footstep sound set" 11
            } } }
            Wave { WaveSpawn { Where spawnbot TotalCount 2 Squad {
                TFBot { Template Runner } TFBot { Template Runner }
            } } }
        }"""
        result = validate_popfile(raw, "mvm_decoy")
        self.assertTrue(result.ok, result.errors)
        self.assertCountEqual([w.code for w in result.warnings],
                              ["attribute_overridden", "footstep_override_removed"])
        self.assertEqual(result.canonical_bytes.count(b'"damage bonus"'), 1)

    def test_singleton_tank_squad_always_uses_tank_checks(self):
        raw = wave(b"WaveSpawn { TotalCount 1 Squad { Tank { Health 500000 } } }")
        output = self.repaired(raw)
        self.assertNotIn(b"Squad", output)
        self.assertIn(b'StartingPathTrackNode "boss_path_1"', output)
        self.rejected(raw, "missing_tank_path", map_name="mvm_mannhattan")
        self.rejected(raw.replace(b"Health", b"StartingPathTrackNode wrong Health"), "invalid_tank_path")
        self.rejected(raw.replace(b"Health", b"OnKilledOutput { Target boss_dead_relay Action Command } Health"),
                      "output_action_forbidden")
        self.rejected(raw.replace(b"Health", b"OnKilledOutput { Target boss_dead_relay Action Trigger Param x } Health"),
                      "output_param_or_delay_forbidden")
        self.rejected(raw.replace(b"TotalCount 1", b"TotalCount 13"), "too_many_tanks")
        self.rejected(raw.replace(b"Tank", b"TFBot { Class Scout } Tank"), "unknown_block")
        self.rejected(raw.replace(b"Squad", b"Support 1 Squad"), "unknown_block")

    def test_tank_pacing_never_removes_an_existing_dependency(self):
        spawn = b"WaveSpawn { TotalCount 1 Tank { StartingPathTrackNode boss_path_1 } }"
        output = self.repaired(wave(spawn * 6))
        self.assertEqual(output.count(b"WaitForAllDead"), 2)
        self.assertEqual(output.count(b"StartingPathTrackNode"), 6)
        target = spawn.replace(b"TotalCount", b"Name first TotalCount")
        waiter = b"WaveSpawn { Where spawnbot WaitForAllDead first TotalCount 1 TFBot { Class Soldier } }"
        self.rejected(wave(target + spawn * 4 + waiter), "live_tank_limit_exceeded")
        self.rejected(wave(spawn.replace(b"TotalCount 1", b"TotalCount 6 SpawnCount 2")), "live_tank_limit_exceeded")
        self.rejected(wave(spawn.replace(b"TotalCount 1", b"TotalCount 5 SpawnCount 5")), "tank_spawn_count_exceeded")

    def test_finite_squad_and_batch_repairs(self):
        raw = wave(b"WaveSpawn { Where spawnbot TotalCount 8 MaxActive 2 SpawnCount 2 Squad { "
                   + b"TFBot { Class Soldier } " * 3 + b"} }")
        output = self.repaired(raw)
        self.assertIn(b'SpawnCount "3"', output)
        self.assertIn(b'MaxActive "3"', output)
        self.assertIn(b'TotalCount "6"', output)
        self.rejected(raw.replace(b"Squad", b"Support Limited Squad"), "squad_exceeds_max_active")
        self.rejected(raw.replace(b"SpawnCount 2", b"SpawnCount 50"), "out_of_range")

    def test_unlimited_robot_support_accounting_stays_bounded(self):
        goal = b"WaveSpawn { Where spawnbot TotalCount 1 TFBot { Class Scout } }"
        support = (b"WaveSpawn { Where spawnbot Support 1 TotalCount 10000 MaxActive 3 SpawnCount 2 "
                   b"WaitBetweenSpawns 10 TotalCurrency 20000 TFBot { Class Scout } }")
        output = self.repaired(wave(goal + support))
        self.assertIn(b'Support "1"', output)
        self.assertIn(b'TotalCount "242"', output)
        self.assertIn(b'TotalCurrency "484"', output)
        self.rejected(wave(support), "endless_wave")
        for changed in (support.replace(b"Support 1", b"Support Limited"),
                        support.replace(b"10000", b"10001"), support.replace(b"MaxActive 3", b""),
                        support.replace(b"WaitBetweenSpawns 10", b"WaitBetweenSpawns 0")):
            self.rejected(wave(goal + changed), "out_of_range")

    def test_large_groups_require_explicit_limits_and_bounded_pacing(self):
        group = (b"WaveSpawn { Where spawnbot TotalCount 1000 MaxActive 22 SpawnCount 11 "
                 b"WaitBetweenSpawns 0 TFBot { Class Soldier } }")
        for key in (b"WaitBetweenSpawns", b"WaitBetweenSpawnsAfterDeath"):
            raw = wave(group.replace(b"WaitBetweenSpawns", key))
            self.assertIn(key + b' "2"', self.repaired(raw))
            strict = _validate_popfile(raw, "mvm_decoy", compatibility=False)
            self.assertIn("large_group_interval", [e.code for e in strict.errors])
        self.assertIn(b'WaitBetweenSpawns "2"', self.repaired(wave(group.replace(b"WaitBetweenSpawns 0", b""))))
        self.rejected(wave(group.replace(b"MaxActive 22", b"")), "large_group_limits")
        self.rejected(wave(group.replace(b"1000", b"1025")), "out_of_range")
        self.rejected(wave(group * 3), "wave_total_count_exceeded")

    def test_output_translation_is_event_and_action_specific(self):
        raw = b"WaveSchedule { Wave { DoneOutput { Target wave_finished_relay Action Trigger } " \
              b"WaveSpawn { Where spawnbot TotalCount 1 TFBot { Class Scout } } } }"
        output = self.repaired(raw, map_name="mvm_mannhattan")
        self.assertIn(b'Action "Trigger"', output)
        self.assertIn(b'Target "wave_finished_reset_spawns"', output)
        for original, new, code in [
            (b"Trigger", b"Command", "output_action_forbidden"),
            (b"Trigger", b"Trigger Delay 0", "output_param_or_delay_forbidden"),
            (b"DoneOutput", b"StartWaveOutput", "output_not_allowed"),
            (b"wave_finished_relay", b"other_relay", "output_not_allowed"),
        ]:
            self.rejected(raw.replace(original, new), code, map_name="mvm_mannhattan")

    def test_attribute_repairs_preserve_validation_of_all_values(self):
        raw = robots(b'Class Soldier Attributes DisableDodge CharacterAttributes { '
                     b'"damage bonus" 30 "damage bonus" 50 "fire rate bonus" -1 '
                     b'"set item tint RGB" 16777215 "SPELL: set Halloween footstep type" 13595446 }')
        output = self.repaired(raw)
        self.assertIn(b'"fire rate bonus" "0.1"', output)
        self.assertEqual(output.count(b'"damage bonus"'), 1)
        self.assertIn(b'"damage bonus" "50"', output)
        for before, after, code in [
            (b" 30 ", b" nan ", "non_finite_number"),
            (b" 30 ", b" 9999999 ", "out_of_range"),
            (b"-1 ", b"-999 ", "out_of_range"),
            (b"16777215", b"16777216", "out_of_range"),
            (b"13595446", b"13595447", "out_of_range"),
            (b"DisableDodge", b"Unknown", "unknown_bot_attribute"),
        ]:
            self.rejected(raw.replace(before, after), code)
