"""Repairs, for missions TF2 would load incompletely or leave stuck, and template files."""

from unittest.mock import patch

from app.services.mvm_popfile import MAX_INVADERS, MAX_LIBRARIES, MAX_LIVE_TANKS, MAX_UPLOAD_BYTES
from tests.test_mvm_popfile import MINIMAL_DECOY_POP, PopfileTestCase, group, schedule, wave


TANK = "Tank { StartingPathTrackNode boss_path_1 }"


class PopfileRepairTests(PopfileTestCase):
    def test_robots_lose_only_the_fields_tf2_would_choke_on(self):
        for field, code in (
            ("Skil Hard", "unknown_key"),
            ("CustomBlock { a b }", "unknown_block"),
            ("Skill Impossible", "invalid_skill"),
            ("Attributes Unknown", "unknown_bot_attribute"),
            ("WeaponRestrictions Unknown", "invalid_weapon_restriction"),
            ("BehaviorModifiers Unknown", "invalid_behavior_modifier"),
            ("Template Missing", "unresolved_template"),
            ("Item { a b }", "unexpected_block"),
            ("ItemAttributes 5", "expected_block"),
            ('ItemAttributes { "damage bonus" 2 }', "missing_itemname"),
        ):
            with self.subTest(field=field):
                text = self.accepted(wave(group(f"Class Scout Health 300 {field}")), code, confirm=True)
                self.assertEqual(text, self.accepted(wave(group("Class Scout Health 300"))))

    def test_robots_without_a_class_are_omitted(self):
        text = self.accepted(wave(group() + group("Class Unknown")),
                             "invalid_class", "missing_class", "missing_spawner", confirm=True)
        self.assertEqual(text.count("TFBot"), 1)
        squad = "WaveSpawn { Where spawnbot TotalCount 1 Squad { %s } }"
        for spawner in (squad % "TFBot { Name x }", squad % "", (squad % "").replace("Squad", "RandomChoice")):
            text = self.accepted(wave(group() + spawner), "missing_spawner", confirm=True, ignore_other=True)
            self.assertNotIn("Squad", text)
            self.assertNotIn("RandomChoice", text)

    def test_custom_icons_fall_back_to_stock(self):
        for name in ("heavy_steelfist", "scout_bat", "soldier_burstfire", "demoknight_samurai"):
            text = self.accepted(wave(group(f"Class Scout ClassIcon {name.upper()}_GIANT")),
                                 "class_icon_replaced")
            self.assertIn(f'ClassIcon "{name}"', text)
        self.accepted(wave(group("Class Sniper ClassIcon Sniper_bow_multi")))
        for name in ("scout_bat_giant_more", "../folder/icon", "x" * 65):
            text = self.accepted(wave(group(f"Class Scout ClassIcon {name}")), "class_icon_fallback")
            self.assertNotIn("ClassIcon", text)

    def test_known_misspellings_are_corrected(self):
        text = self.accepted(wave(group("Class Demoman Item tf_weapon_granadelauncher")), "item_replaced")
        self.assertIn('Item "TF_WEAPON_GRENADELAUNCHER"', text)
        text = self.accepted(wave(group(
            'Class Heavy CharacterAttributes { "minigun spinup rate increased" 2 }')), "attribute_renamed", confirm=True)
        self.assertIn('"minigun spinup time increased" "2"', text)

    def test_attributes_keep_the_last_value_and_one_limit(self):
        text = self.accepted(wave(group(
            'Class Scout CharacterAttributes { "damage bonus" 2 "damage bonus" 3 }')), "attribute_overridden")
        self.assertEqual(text.count("damage bonus"), 1)
        self.assertIn('"damage bonus" "3"', text)
        text = self.accepted(wave(group(
            'Class Scout CharacterAttributes { "bullets per shot bonus" 9999999 }')), "attribute_adjusted", confirm=True)
        self.assertIn('"bullets per shot bonus" "1000"', text)
        text = self.accepted(wave(group(
            f'Class Scout CharacterAttributes {{ "damage bonus" {"9" * 60} }}')), "attribute_adjusted")
        self.assertIn(f'"damage bonus" "1{"0" * 30}"', text)

    def test_counts_that_never_spawn_are_raised_or_lowered(self):
        text = self.accepted(wave(group(fields="SpawnCount 8 MaxActive 3")), "spawn_exceeds_max_active", confirm=True)
        self.assertIn('MaxActive "8"', text)
        text = self.accepted(wave(group(fields="SpawnCount 50")), "out_of_range", confirm=True)
        self.assertIn(f'SpawnCount "{MAX_INVADERS}"', text)
        text = self.accepted(wave(group(fields="MaxActive 0")), "out_of_range", confirm=True)
        self.assertIn('MaxActive "1"', text)
        self.assertIn('TotalCount "1"', self.accepted(wave("WaveSpawn { Where spawnbot TFBot { Class Scout } }")))
        squad = "Squad { " + "TFBot { Class Scout } " * 3 + "}"
        self.accepted(wave(f"WaveSpawn {{ Where spawnbot TotalCount 4 SpawnCount 1 MaxActive 2 {squad} }}"))
        big = "Squad { " + "TFBot { Class Scout } " * (MAX_INVADERS + 1) + "}"
        self.rejected(wave(f"WaveSpawn {{ Where spawnbot TotalCount 23 {big} }}"), "squad_too_large")

    def test_spawn_points_come_from_the_map(self):
        raw = wave(group())
        text = self.accepted(raw.replace("spawnbot", "spawnbot Where not_here"), "invalid_spawn")
        self.assertEqual(text, self.accepted(raw))
        self.assertEqual(self.accepted(raw.replace("spawnbot", "not_here"), "invalid_spawn", confirm=True), text)
        self.assertEqual(self.accepted(raw.replace("Where spawnbot", ""), "missing_where", confirm=True), text)
        self.assertIn('Where "Behind"', self.accepted(raw.replace("spawnbot", "behind")))
        text = self.accepted(raw.replace("spawnbot", "spawnbot_mission_sniper"), "invalid_spawn",
                             confirm=True, map_name="mvm_mannhattan")
        self.assertIn('Where "spawnbot_mission_sniper0"', text)

    def test_waits_that_never_end_are_removed(self):
        def waits(first, second, support=""):
            return wave(group(fields=f"Name a {first}") + group(fields=f"Name b {second} {support}"))

        for key in ("WaitForAllSpawned", "WaitForAllDead"):
            with self.subTest(key=key):
                self.assertIn(f'{key} "B"', self.accepted(waits(f"{key} B", "")))
                self.assertIn(f'{key} "B"', self.accepted(waits(f"{key} B", "", "Support Limited")))
                self.assertIn(f'{key} "gone"', self.accepted(waits(f"{key} gone", ""), "unmatched_wait"))
                text = self.accepted(waits(f"{key} b", "", "Support 1"), "dependency_on_infinite_support", confirm=True)
                self.assertNotIn(key, text)
                self.assertNotIn(key, self.accepted(waits(f"{key} a", ""), "wavespawn_cycle", confirm=True))
                # The group listed first goes first.
                text = self.accepted(waits(f"{key} b", f"{key} a"), "wavespawn_cycle", confirm=True)
                self.assertNotIn(f'{key} "b"', text)
                self.assertIn(f'{key} "a"', text)
        # Every group of a name must finish, and support alone never blocks a wave.
        self.accepted(wave(group(fields="Name a") + group(fields="Name a Support 1") + group(fields="WaitForAllDead a")),
                      "dependency_on_infinite_support", confirm=True)
        self.accepted(wave(group() + group(fields="Name s Support 1 WaitForAllDead s")))
        chain = "".join(group(fields=f"Name g{i} WaitForAllDead g{i + 1}") for i in range(3000))
        self.accepted(wave(chain + group(fields="Name g3000")))

    def test_tanks_always_get_a_route(self):
        text = self.accepted(wave("WaveSpawn { TotalCount 1 Tank { Health 10 } }"), "missing_tank_path")
        self.assertIn('StartingPathTrackNode "boss_path_1"', text)
        text = self.accepted(wave("WaveSpawn { TotalCount 1 Tank { StartingPathTrackNode wrong } }"),
                             "invalid_tank_path", confirm=True)
        self.assertIn('StartingPathTrackNode "boss_path_1"', text)
        text = self.accepted(wave(group() + "WaveSpawn { TotalCount 1 " + TANK + " }"), "tank_not_supported_on_map",
                             "missing_spawner", confirm=True, map_name="mvm_mannhattan")
        self.assertNotIn("Tank", text)
        self.accepted(wave(f"WaveSpawn {{ TotalCount 20 SpawnCount 5 {TANK} }}"))
        text = self.accepted(wave(f"WaveSpawn {{ TotalCount 500 {TANK} }}"), "tank_max_active_exceeded", confirm=True)
        self.assertIn(f'MaxActive "{MAX_LIVE_TANKS}"', text)

    def test_wave_relays_are_translated_only_in_their_own_event(self):
        raw = wave("DoneOutput { Target wave_finished_relay Action trigger } " + group())
        text = self.accepted(raw, "wave_relay_replaced", map_name="mvm_mannhattan")
        self.assertIn('Target "wave_finished_reset_spawns"', text)
        for kept in (raw.replace("DoneOutput", "StartWaveOutput"), raw.replace("finished", "other")):
            self.accepted(kept, map_name="mvm_mannhattan")
        # Ghost Town has two start relays. The other one swaps in the Wave 666 bomb.
        raw = wave("StartWaveOutput { Target wave_start_relay Action Trigger } " + group())
        for target in ("wave_start_relay", "wave_start_relay_666"):
            text = self.accepted(raw.replace("wave_start_relay", target), map_name="mvm_ghost_town")
            self.assertIn(f'Target "{target}"', text)
        text = self.accepted(raw.replace("wave_start_relay", "wave_start_relay_classic"),
                             "wave_relay_replaced", map_name="mvm_ghost_town")
        self.assertIn('Target "wave_start_relay"', text)

    def test_missions_that_cannot_run_are_omitted(self):
        def change(old, new):
            return MINIMAL_DECOY_POP.replace(old, new)

        for raw, codes, confirm in (
            (change("BeginAtWave 1", "BeginAtWave 2"), ["inactive_mission_removed"], False),
            (change("Objective DestroySentries", "Objective Unknown"), ["invalid_objective"], True),
            (change("Objective DestroySentries", ""), ["invalid_objective"], True),
            (change("T_TFBot_SentryBuster", "Missing"), ["unresolved_template", "missing_class", "missing_tfbot"], True),
        ):
            with self.subTest(codes=codes):
                self.assertNotIn("Mission", self.accepted(raw, *codes, confirm=confirm))
        for value in ("0", "4", "999999"):
            self.assertIn(f'CooldownTime "{value}"', self.accepted(change("CooldownTime 30", f"CooldownTime {value}")))
        mission = "Mission { Objective Spy TFBot { Class Spy } }"
        text = self.accepted(schedule(mission + "Wave { " + group() + " }"), "mission_spawn_added", confirm=True)
        self.assertIn('Where "spawnbot_mission_spy"', text)

    def test_header_values(self):
        for header, stored in (
            ("StartingCurrency 99999", 'StartingCurrency "30000"'), ("RespawnWaveTime -1", None),
            ("AddSentryBusterWhenDamageDealtExceeds -5", 'AddSentryBusterWhenDamageDealtExceeds "0"'),
        ):
            code = "out_of_range" if stored else "respawn_default"
            text = self.accepted(wave(group(), header), code, confirm=True)
            self.assertIn(stored or "WaveSchedule", text)
        for header, stored in (
            ("Advanced 3", 'Advanced "1"'), ("FixedRespawnWaveTime yes", 'FixedRespawnWaveTime "1"'),
            ("EventPopfile halloween", 'EventPopfile "Halloween"'),
            ("CanBotsAttackWhileInSpawnRoom false", 'CanBotsAttackWhileInSpawnRoom "no"'),
        ):
            self.assertIn(stored, self.accepted(wave(group(), header)))


class PopfileTemplateTests(PopfileTestCase):
    def mission(self, *bases, templates="", robot="Template Runner"):
        return "".join(f"#base {b}\n" for b in bases) + wave(group(robot), templates and f"Templates {{ {templates} }}")

    @staticmethod
    def library(templates, before="", after=""):
        return f"{before}\nWaveSchedule {{ Templates {{ {templates} }} {after} }}".encode()

    def test_only_used_templates_are_kept(self):
        text = self.accepted(self.mission(
            templates="Runner { Template Parent } Parent { Class Scout } Unused { Class Medic Skill Bogus }"))
        self.assertIn('Template "Parent"', text)
        self.assertNotIn("Unused", text)
        self.assertIn('Class "Pyro"', self.accepted(
            self.mission(templates="Runner { Class Pyro } runner { Class Spy }"), "duplicate_template"))

    def test_templates_that_crash_tf2_are_refused(self):
        self.rejected(self.mission(templates="Runner { Template B } B { Template Runner }"), "template_cycle")
        deep = " ".join(f"T{i} {{ Template T{i + 1} }}" for i in range(20)) + " T20 { Class Scout }"
        self.rejected(self.mission(templates=deep, robot="Template T0"), "template_depth_exceeded")
        # Using the end of the chain first must not hide its length.
        self.rejected(wave(group("Template T10") + group("Template T0"), f"Templates {{ {deep} }}"),
                      "template_depth_exceeded")
        with patch("app.services.mvm_popfile.MAX_EXPANDED_NODES", 1):
            self.rejected(self.mission(templates="Runner { Class Scout }"), "expansion_budget_exceeded")

    def test_companions_are_merged_into_one_file(self):
        raw = self.mission("robot_standard.pop", "Bots.pop", "more.pop", robot="Template Runner")
        bots = self.library("Runner { Template Parent Health 5 } Unused { Class Medic }")
        more = self.library("Parent { Class Scout } Runner { Class Spy Health 9 Name Late }")
        text = self.accepted(raw, "templates_imported", libraries=[("bots.pop", bots), ("MORE.pop", more)])
        self.assertIn("#base robot_standard.pop", text)
        self.assertEqual(text.count("#base"), 1)
        # The first file that defines a field wins.
        self.assertIn('Health "5"', text)
        self.assertIn('Name "Late"', text)
        self.assertNotIn("Unused", text)
        self.rejected(raw, "base_not_allowed")
        self.rejected(raw, "base_not_allowed", line=3, libraries=[("bots.pop", bots)])

    def test_companions_can_use_other_companions_and_stock_files(self):
        raw = self.mission("bots.pop")
        bots = self.library("Runner { Template T_TFBot_SentryBuster }", before="#base robot_giant.pop\n#base more.pop")
        more = self.library("Runner { Name Nested }", before="#base bots.pop")
        text = self.accepted(raw, "templates_imported", libraries=[("bots.pop", bots), ("more.pop", more)])
        self.assertIn("#base robot_giant.pop", text)
        self.assertIn('Name "Nested"', text)

    def test_mission_templates_win_over_companions(self):
        raw = self.mission("bots.pop", templates="Runner { Class Heavy }")
        text = self.accepted(raw, libraries=[("bots.pop", self.library("Runner { Class Scout Health 7 }"))])
        self.assertIn('Class "Heavy"', text)
        self.assertIn('Health "7"', text)

    def test_unneeded_files_do_not_block_an_upload(self):
        raw = self.mission("gone.pop", robot="Class Scout")
        self.accepted(raw, "unused_base")
        self.accepted(raw, "unused_base", "unused_library", libraries=[("other.pop", self.library(""))])
        self.accepted(self.mission("robot_giant.pop", robot="Class Scout"), "stock_library_ignored",
                      libraries=[("robot_giant.pop", b"changed copy")])

    def test_companions_follow_the_same_rules(self):
        raw = self.mission("bots.pop")
        good = "Runner { Class Scout }"
        for data, code in (
            (self.library(good, before="#include file.pop"), "include_forbidden"),
            (self.library("Runner { Template Runner }"), "template_cycle"),
            (self.library('Runner { Class Scout CharacterAttributes { "damage bonus" NaN } }'), "non_finite_number"),
            (b"PK\x03\x04", "binary_file"),
            (self.library(good).ljust(MAX_UPLOAD_BYTES), "file_too_large"),
        ):
            with self.subTest(code=code):
                self.rejected(raw, code, libraries=[("bots.pop", data)])
        for name in ("../bots.pop", "/bots.pop", "bots.zip", "a\\b.pop"):
            self.rejected(raw, "invalid_library_name", libraries=[(name, self.library(good))])
        many = [(f"bots{i}.pop", self.library(good)) for i in range(MAX_LIBRARIES + 1)]
        self.rejected(raw, "too_many_libraries", libraries=many)
        text = self.accepted(raw, "library_content_ignored", "templates_imported", confirm=True,
                             libraries=[("bots.pop", self.library(good, after="Wave { }"))])
        self.assertEqual(text.count("\tWave\n"), 1)

    def test_messages_name_the_template_file(self):
        result = self.rejected(self.mission("bots.pop"), "non_finite_number", line=3,
                               libraries=[("bots.pop", b"WaveSchedule { Templates { Runner {\nClass Scout\nHealth nan } } }")])
        self.assertTrue(result.errors[0].message.startswith("bots.pop: "), result.errors)
