import random
import time
import unittest

from app.services.mvm_popfile import approved_mvm_maps, validate_popfile
from tests.test_mvm_popfile import MINIMAL_DECOY_POP


class MvMPopfileFuzzTests(unittest.TestCase):
    def _run_corpus(self, iterations: int, seed: int = 20261229) -> None:
        rng = random.Random(seed)
        maps = approved_mvm_maps()
        base_bytes = MINIMAL_DECOY_POP.encode("utf-8")
        tokens = [
            "WaveSchedule", "Wave", "WaveSpawn", "TFBot", "Squad", "RandomChoice",
            "Tank", "Templates", "Mission", "CharacterAttributes", "ItemAttributes",
            "EventChangeAttributes", "StartWaveOutput", "DoneOutput", "Target",
            "Action", "Param", "Delay", "Template", "Class", "Skill", "Health",
            "TotalCount", "MaxActive", "SpawnCount", "Support", "Where",
            "#base", "#include", "robot_standard.pop", "{", "}", '"', "//", "\\",
            "[$SIGSEGV]", "NaN", "Inf", "-inf", "0x41", "999999999999", ";", "*",
            "\n", "\r", "\t", "\x00", "\u202e", "\ufeff", "point_servercommand",
            "RunScriptCode", "LuaScript", "PointTemplates",
        ]
        max_single_ms = 0.0

        for i in range(iterations):
            kind = i % 5
            map_name = rng.choice(maps)
            if kind == 0:
                # Mutate valid popfile bytes
                buf = bytearray(base_bytes)
                for _ in range(rng.randint(1, 8)):
                    if not buf:
                        break
                    op = rng.randint(0, 3)
                    pos = rng.randint(0, len(buf) - 1)
                    if op == 0:
                        buf[pos] = rng.randint(0, 255)
                    elif op == 1:
                        buf.insert(pos, rng.randint(0, 255))
                    elif op == 2:
                        del buf[pos]
                    else:
                        ins = rng.choice(tokens).encode("utf-8")
                        buf[pos:pos] = ins
                payload = bytes(buf)
            elif kind == 1:
                # Random token soup
                parts = [rng.choice(tokens) for _ in range(rng.randint(1, 80))]
                payload = " ".join(parts).encode("utf-8", errors="replace")
            elif kind == 2:
                # Pure random bytes
                payload = rng.randbytes(rng.randint(0, 512))
            elif kind == 3:
                # Structural bombs: deep nesting, giant tokens, repeated keys
                sub = i % 4
                if sub == 0:
                    d = rng.randint(1, 40)
                    payload = ("WaveSchedule " + "{ k " * d + "1" + " }" * d).encode("utf-8")
                elif sub == 1:
                    payload = (f'WaveSchedule {{ Name "{"A" * rng.randint(200, 1000)}" }}').encode("utf-8")
                elif sub == 2:
                    n = rng.randint(50, 200)
                    payload = ("WaveSchedule { " + "Wave { } " * n + "}").encode("utf-8")
                else:
                    n = rng.randint(10, 60)
                    tmpls = " ".join(
                        f"T{j} {{ Template T{(j + 1) % n} }}" for j in range(n)
                    )
                    payload = (
                        f"WaveSchedule {{ Templates {{ {tmpls} }} "
                        "Wave { WaveSpawn { Where spawnbot TotalCount 1 SpawnCount 1 TFBot { Template T0 } } } }"
                    ).encode("utf-8")
            else:
                # Injection & template override attempts
                inj = rng.choice([
                    '"fire rate bonus" NaN',
                    '"fire rate bonus" -999',
                    'StartingCurrency "1; quit"',
                    'Name "foo\nbar"',
                    'Action "CallScriptFunction"',
                    'Target "game_round_win"\nAction "RoundWin"\nParam "2"',
                    '#base "../../etc/passwd"',
                ])
                payload = MINIMAL_DECOY_POP.replace("RespawnWaveTime 6", inj).encode("utf-8")

            t0 = time.perf_counter()
            res = validate_popfile(payload, map_name)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if elapsed_ms > max_single_ms:
                max_single_ms = elapsed_ms
            self.assertLess(elapsed_ms, 500.0, f"Slow validation ({elapsed_ms:.1f}ms) on iteration {i}")

            if res.ok:
                self.assertIsNotNone(res.canonical_bytes)
                res2 = validate_popfile(res.canonical_bytes, map_name)
                self.assertTrue(res2.ok, f"Canonical output failed re-validation at iter {i}: {res2.errors}")
                self.assertEqual(res2.canonical_bytes, res.canonical_bytes)
            else:
                self.assertTrue(res.errors, f"Rejection missing errors at iter {i}")
                for err in res.errors:
                    self.assertGreaterEqual(err.line, 1)

    def test_adversarial_and_mutation_fuzz_500_iterations(self):
        self._run_corpus(500)


if __name__ == "__main__":
    unittest.main()
