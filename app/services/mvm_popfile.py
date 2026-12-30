"""Strict parser, validator, and canonical serializer for vanilla TF2 MvM .pop files.

Every uploaded popfile is treated as hostile input.
- Bounded upload size, nesting depth, token length, and pre/post-expansion node counts.
- Strict UTF-8 text hygiene (no NUL, no control/BiDi chars, no binary/archive headers).
- Strict KeyValues parser with 1-based line numbers. No #include, conditionals,
  extra roots, ambiguous escapes or duplicate single-value keys in emitted files.
- Only pinned stock #base files reach TF2. A separately supplied template
  library is parsed as untrusted text and inlined before validation.
- Template inheritance checked for unresolved names, cycles, depth, expansion budget,
  and re-validated after expansion.
- Map I/O outputs checked against reviewed per-map allowlists with no Param or Delay.
- Spawn locations, tank paths, items, attributes, icons, counts, waits, and wave
  dependency DAGs strictly validated.
- Compatibility changes produce warnings. Serialized output must pass a second
  validation unchanged with compatibility fixes disabled.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.services.mvm_popfile_compat import OPTIONAL_COSMETICS, prepare_bot


DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "mvm"

ALLOWED_BASES = ("robot_standard.pop", "robot_giant.pop", "robot_gatebot.pop")
ALLOWED_BASES_SET = frozenset(ALLOWED_BASES)

MAX_UPLOAD_BYTES = 256 * 1024  # 256 KiB
MAX_DEPTH = 16
MAX_PARSED_NODES = 20_000
MAX_EXPANDED_NODES = 100_000
MAX_TOKEN_LEN = 256
_LIBRARY_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}\.pop", re.ASCII | re.I)
MAX_WAVES = 32
MAX_WAVESPAWNS_PER_WAVE = 64
MAX_WAVESPAWNS_PER_FILE = 256
MAX_MISSIONS = 64
MAX_TEMPLATE_DEPTH = 8
MAX_TEMPLATES = 512
MAX_ITEMS_PER_BOT = 16
MAX_ATTRIBUTES_PER_BLOCK = 64
MAX_ERRORS = 100
MAX_WARNINGS = 100

MAX_INVADERS = 22
MAX_UNPACED_COUNT = 512
MAX_TOTAL_COUNT_PER_WAVESPAWN = 1024
MAX_TOTAL_COUNT_PER_WAVE = 2048
MAX_TANKS_PER_WAVE = 12
MAX_LIVE_TANKS = 4
TF2_DEFAULT_MAX_ACTIVE = 999
MAX_CURRENCY = 30_000
MAX_HEALTH = 3_000_000
MAX_TANK_SPEED = 300.0
MAX_WAIT_SECONDS = 300.0
MAX_START_DELAY = 600.0
MAX_SUPPORT_SECONDS = 1200  # Keep in sync with the plugin's wave deadline.
MAX_MISSION_COOLDOWN_SECONDS = 1_000_000.0
MIN_SUPPORT_WAIT_SECONDS = 1.0
MAX_WAIT_WHEN_DONE = 120.0
MAX_RESPAWN_WAVE_TIME = 30.0
MAX_SENTRY_BUSTER_DAMAGE = 1_000_000_000
MAX_SENTRY_BUSTER_KILLS = 1_000_000
MAX_VISION_RANGE = 6000.0
MIN_VISION_RANGE = 100.0
MAX_SCALE = 3.0
MIN_SCALE = 0.2
MAX_AUTO_JUMP = 60.0
MIN_AUTO_JUMP = 0.5
MAX_FORMATION_SIZE = 1000.0
MAX_SAFE_TEXT_LEN = 64
MAX_DESCRIPTION_LEN = 128

_BINARY_MAGICS = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"\x1f\x8b",
    b"BZh",
    b"VBSP",
    b"VTF\x00",
    b"\x89PNG",
    b"\x7fELF",
    b"MZ",
    b"Rar!",
    b"7z\xbc\xaf",
    b"\xfd7zXZ",
)

_NUMBER_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")
_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_.\- ]{1,64}$")
_GROUP_NAME_RE = re.compile(r"[A-Za-z0-9_.&!\- ]{1,64}")
_SAFE_TEMPLATE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_SAFE_SOUND_RE = re.compile(r"^[A-Za-z0-9_./\-]{1,128}$")
_CONDITIONAL_RE = re.compile(r"^\[!?\$[A-Za-z0-9_]+\]$")
_SAFE_NAME_ASCII_RE = re.compile(r"^[\x20-\x7e]{1,64}$")
_SAFE_DESC_ASCII_RE = re.compile(r"^[\x20-\x7e]{1,128}$")

# Map only these exact custom HUD names to icons shipped with TF2.
CLASS_ICON_ALIASES = {
    "heavy_steelfist_giant": "heavy_steelfist",
    "scout_bat_giant": "scout_bat",
    "soldier_burstfire_giant": "soldier_burstfire",
    "demoknight_samurai_giant": "demoknight_samurai",
}

OUTPUT_EVENTS = frozenset({
    "initwaveoutput",
    "startwaveoutput",
    "doneoutput",
    "firstspawnoutput",
    "lastspawnoutput",
    "onkilledoutput",
    "onbombdroppedoutput",
})

EVENT_CANONICAL = {
    "initwaveoutput": "InitWaveOutput",
    "startwaveoutput": "StartWaveOutput",
    "doneoutput": "DoneOutput",
    "firstspawnoutput": "FirstSpawnOutput",
    "lastspawnoutput": "LastSpawnOutput",
    "onkilledoutput": "OnKilledOutput",
    "onbombdroppedoutput": "OnBombDroppedOutput",
}

DANGEROUS_KEYS = frozenset({
    "periodicspawn",
    "randomplacement",
    "mob",
    "pointtemplates",
    "luascript",
    "lua",
    "extraspawnpoint",
    "customweapon",
    "extratankpath",
    "playerattributes",
    "playermodel",
    "spawntemplate",
    "explanation",
    "disableupgrades",
    "allowbotextrause",
    "nofail",
    "forceholdup",
    "addtemplate",
    "eventpopfiledata",
})

# Context schema definitions:
# - scalar_single: key_lower -> canonical_name (must appear at most once per block)
# - scalar_multi: key_lower -> canonical_name (may repeat, preserving order)
# - block_single: key_lower -> canonical_name (must appear at most once per block)
# - block_multi: key_lower -> canonical_name (may repeat, preserving order)

WAVESCHEDULE_SCALAR_SINGLE = {
    "startingcurrency": "StartingCurrency",
    "respawnwavetime": "RespawnWaveTime",
    "fixedrespawnwavetime": "FixedRespawnWaveTime",
    "canbotsattackwhileinspawnroom": "CanBotsAttackWhileInSpawnRoom",
    "eventpopfile": "EventPopfile",
    "advanced": "Advanced",
    "addsentrybusterwhendamagedealtexceeds": "AddSentryBusterWhenDamageDealtExceeds",
    "addsentrybusterwhenkillcountexceeds": "AddSentryBusterWhenKillCountExceeds",
}
WAVESCHEDULE_BLOCK_SINGLE = {
    "templates": "Templates",
}
WAVESCHEDULE_BLOCK_MULTI = {
    "mission": "Mission",
    "wave": "Wave",
}

WAVE_SCALAR_SINGLE = {
    "waitwhendone": "WaitWhenDone",
    "checkpoint": "Checkpoint",
    "sound": "Sound",
    "description": "Description",
}
WAVE_BLOCK_SINGLE = {
    "initwaveoutput": "InitWaveOutput",
    "startwaveoutput": "StartWaveOutput",
    "doneoutput": "DoneOutput",
}
WAVE_BLOCK_MULTI = {
    "wavespawn": "WaveSpawn",
}

WAVESPAWN_SCALAR_SINGLE = {
    "name": "Name",
    "waitforalldead": "WaitForAllDead",
    "waitforallspawned": "WaitForAllSpawned",
    "totalcount": "TotalCount",
    "maxactive": "MaxActive",
    "spawncount": "SpawnCount",
    "waitbeforestarting": "WaitBeforeStarting",
    "waitbetweenspawns": "WaitBetweenSpawns",
    "waitbetweenspawnsafterdeath": "WaitBetweenSpawnsAfterDeath",
    "totalcurrency": "TotalCurrency",
    "randomspawn": "RandomSpawn",
    "support": "Support",
}
_WARNING_SOUNDS = {
    name.lower(): name for name in (
        "StartWaveWarningSound", "FirstSpawnWarningSound", "LastSpawnWarningSound", "DoneWarningSound",
    )
}
WAVESPAWN_SCALAR_MULTI = {
    "where": "Where",
}
WAVESPAWN_BLOCK_SINGLE = {
    "firstspawnoutput": "FirstSpawnOutput",
    "lastspawnoutput": "LastSpawnOutput",
}
WAVESPAWN_BLOCK_MULTI = {
    "tfbot": "TFBot",
    "squad": "Squad",
    "randomchoice": "RandomChoice",
    "tank": "Tank",
}

MISSION_SCALAR_SINGLE = {
    "objective": "Objective",
    "initialcooldown": "InitialCooldown",
    "cooldowntime": "CooldownTime",
    "beginatwave": "BeginAtWave",
    "runforthismanywaves": "RunForThisManyWaves",
    "desiredcount": "DesiredCount",
}
MISSION_SCALAR_MULTI = {
    "where": "Where",
}
MISSION_BLOCK_MULTI = {
    "tfbot": "TFBot",
}

TFBOT_SCALAR_SINGLE = {
    "template": "Template",
    "class": "Class",
    "classicon": "ClassIcon",
    "name": "Name",
    "health": "Health",
    "scale": "Scale",
    "skill": "Skill",
    "weaponrestrictions": "WeaponRestrictions",
    "behaviormodifiers": "BehaviorModifiers",
    "maxvisionrange": "MaxVisionRange",
    "autojumpmin": "AutoJumpMin",
    "autojumpmax": "AutoJumpMax",
}
TFBOT_SCALAR_MULTI = {
    "item": "Item",
    "attributes": "Attributes",
    "tag": "Tag",
    "teleportwhere": "TeleportWhere",
}
TFBOT_BLOCK_SINGLE = {
    "characterattributes": "CharacterAttributes",
    "eventchangeattributes": "EventChangeAttributes",
}
TFBOT_BLOCK_MULTI = {
    "itemattributes": "ItemAttributes",
}

TANK_SCALAR_SINGLE = {
    "name": "Name",
    "health": "Health",
    "speed": "Speed",
    "skin": "Skin",
    "startingpathtracknode": "StartingPathTrackNode",
}
TANK_BLOCK_SINGLE = {
    "onkilledoutput": "OnKilledOutput",
    "onbombdroppedoutput": "OnBombDroppedOutput",
}

SQUAD_SCALAR_SINGLE = {
    "formationsize": "FormationSize",
}
SQUAD_BLOCK_MULTI = {
    "tfbot": "TFBot",
}

RANDOMCHOICE_BLOCK_MULTI = {
    "tfbot": "TFBot",
    "squad": "Squad",
}

OUTPUT_SCALAR_SINGLE = {
    "target": "Target",
    "action": "Action",
}

ALLOWED_SOUNDS = frozenset({
    "announcer.incomingmob",
    "announcer.mvm_wave_start",
    "announcer.mvm_final_wave_start",
    "announcer.mvm_final_wave_end",
    "announcer.mvm_wave_end",
    "misc/halloween/merasmus_appear.wav",
    "music/mvm_start_wave.wav",
    "music/mvm_start_last_wave.wav",
    "music/mvm_start_mid_wave.wav",
    "music/mvm_start_tank_wave.wav",
    "music/mvm_end_wave.wav",
    "music/mvm_end_last_wave.wav",
    "music/mvm_end_mid_wave.wav",
    "music/mvm_end_tank_wave.wav",
    "music/mvm_lost_wave.wav",
    "mvm/giant_heavy/giant_heavy_entrance.wav",
    "mvm/mvm_warning.wav",
    "mvm/mvm_wave_start.wav",
    "mvm/mvm_wave_end.wav",
    "vo/mvm_wave_start01.mp3",
    "vo/mvm_wave_start02.mp3",
    "vo/mvm_wave_start03.mp3",
    "vo/mvm_wave_start04.mp3",
    "vo/mvm_wave_start05.mp3",
    "vo/mvm_wave_start06.mp3",
    "vo/mvm_wave_start07.mp3",
    "vo/mvm_wave_start08.mp3",
    "vo/mvm_wave_start09.mp3",
    "vo/mvm_wave_start10.mp3",
    "vo/mvm_wave_start11.mp3",
    "vo/mvm_wave_start12.mp3",
    "vo/mvm_final_wave_start01.mp3",
    "vo/mvm_final_wave_start02.mp3",
    "vo/mvm_final_wave_start03.mp3",
    "vo/mvm_final_wave_start04.mp3",
    "vo/mvm_final_wave_start05.mp3",
    "vo/mvm_final_wave_start06.mp3",
    "vo/mvm_final_wave_start07.mp3",
    "vo/mvm_final_wave_start08.mp3",
    "vo/mvm_final_wave_start09.mp3",
    "vo/mvm_final_wave_start10.mp3",
    "vo/mvm_final_wave_start11.mp3",
    "vo/mvm_final_wave_start12.mp3",
})


@dataclass(frozen=True)
class PopfileIssue:
    line: int
    wave: int | None
    field: str | None
    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "line": self.line,
            "wave": self.wave,
            "field": self.field,
            "code": self.code,
            "message": self.message,
        }


class PopfileError(PopfileIssue):
    """A validation failure that prevents upload."""


@dataclass(frozen=True)
class PopfileWarning(PopfileIssue):
    requires_confirmation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {**super().to_dict(), "requires_confirmation": self.requires_confirmation}


@dataclass(frozen=True)
class PopfileSummary:
    map_name: str
    wave_count: int
    wavespawn_count: int
    tank_count: int
    starting_currency: int
    total_currency: int
    size_bytes: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "map_name": self.map_name,
            "wave_count": self.wave_count,
            "wavespawn_count": self.wavespawn_count,
            "tank_count": self.tank_count,
            "starting_currency": self.starting_currency,
            "total_currency": self.total_currency,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class PopfileValidationResult:
    ok: bool
    errors: list[PopfileError]
    canonical_text: str | None = None
    canonical_bytes: bytes | None = None
    summary: PopfileSummary | None = None
    warnings: list[PopfileWarning] = field(default_factory=list)


@dataclass
class _Token:
    value: str
    line: int
    quoted: bool


@dataclass
class _Node:
    key: str
    value: str | list["_Node"]
    line: int

    @property
    def is_block(self) -> bool:
        return isinstance(self.value, list)


class _ParseAbort(Exception):
    """Raised when input is too malformed or large to continue safely."""


class _Diagnostics:
    def __init__(self, *, compatibility: bool = False):
        self.items: list[PopfileError] = []
        self.warnings: list[PopfileWarning] = []
        self.compatibility = compatibility
        self.expanded_nodes = 0

    def check_expansion(self, nodes: list[_Node], line: int, wave: int | None = None) -> bool:
        """Charge templates, missions and wave spawns to one expansion budget."""
        self.expanded_nodes += _count_nodes(nodes)
        if self.expanded_nodes <= MAX_EXPANDED_NODES:
            return True
        self.add(line, "expansion_budget_exceeded",
                 f"Popfile exceeds the post-expansion limit of {MAX_EXPANDED_NODES} nodes.", wave=wave)
        return False

    def repair(self, node: _Node, code: str, message: str, wave: int | None) -> None:
        self.warn(node.line, code, message, field=node.key, wave=wave, requires_confirmation=True)

    def replace(self, node: _Node, value: str, code: str, wave: int | None) -> None:
        self.repair(node, code, f"Changed {node.key} from {node.value!r} to {value!r}.", wave)
        node.value = value

    def warn(
        self,
        line: int,
        code: str,
        message: str,
        *,
        field: str,
        wave: int | None = None,
        requires_confirmation: bool = False,
    ) -> None:
        # Keep warning volume independent of the error budget.
        if len(self.warnings) < MAX_WARNINGS:
            self.warnings.append(
                PopfileWarning(line, wave, field, code, message, requires_confirmation)
            )
        elif self.warnings[-1].code != "warnings_truncated":
            self.warnings[-1] = PopfileWarning(
                self.warnings[-1].line, None, None, "warnings_truncated",
                "Additional compatibility changes are not shown.", requires_confirmation=True,
            )

    def add(
        self,
        line: int,
        code: str,
        message: str,
        *,
        wave: int | None = None,
        field: str | None = None,
    ) -> None:
        if len(self.items) < MAX_ERRORS:
            self.items.append(
                PopfileError(
                    line=max(1, int(line)),
                    wave=wave,
                    field=field,
                    code=code,
                    message=message,
                )
            )

    def __bool__(self) -> bool:
        return bool(self.items)

    @property
    def full(self) -> bool:
        return len(self.items) >= MAX_ERRORS


@dataclass(frozen=True)
class _Catalog:
    items_map: dict[str, str]
    attrs_map: dict[str, str]
    attr_bounds: dict[str, tuple[float, float]]
    default_attr_bounds: tuple[float, float]
    classes_map: dict[str, str]
    skills_map: dict[str, str]
    weapon_restrictions_map: dict[str, str]
    bot_attributes_map: dict[str, str]
    behavior_modifiers_map: dict[str, str]
    mission_objectives_map: dict[str, str]
    event_change_keys_map: dict[str, str]
    class_icons_map: dict[str, str]


@dataclass(frozen=True)
class _MapProfile:
    map_name: str
    stock_popfile: str
    spawns_map: dict[str, str]
    tank_paths_map: dict[str, str]
    default_tank_path: str | None
    allowed_outputs_map: dict[tuple[str, str, str], tuple[str, str, str]]
    default_start_relay: str
    default_done_relay: str


def _ci_map(values: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for v in values:
        kl = v.lower()
        if kl not in out:
            out[kl] = v
    return out


@lru_cache(maxsize=1)
def _load_catalog() -> _Catalog:
    raw = json.loads((DATA_DIR / "tf2_catalog.json").read_text(encoding="utf-8"))
    bounds = {
        k.lower(): (float(v[0]), float(v[1]))
        for k, v in raw["attribute_bounds"].items()
    }
    default_b = raw["default_attribute_bounds"]
    return _Catalog(
        items_map=_ci_map(raw["items"]),
        attrs_map=_ci_map(raw["attributes"]),
        attr_bounds=bounds,
        default_attr_bounds=(float(default_b[0]), float(default_b[1])),
        classes_map=_ci_map(raw["classes"]),
        skills_map=_ci_map(raw["skills"]),
        weapon_restrictions_map=_ci_map(raw["weapon_restrictions"]),
        bot_attributes_map=_ci_map(raw["bot_attributes"]),
        behavior_modifiers_map=_ci_map(raw["behavior_modifiers"]),
        mission_objectives_map=_ci_map(raw["mission_objectives"]),
        event_change_keys_map=_ci_map(raw["event_change_keys"]),
        class_icons_map=_ci_map(raw["class_icons"]),
    )


@lru_cache(maxsize=1)
def _load_map_profiles() -> dict[str, _MapProfile]:
    raw = json.loads((DATA_DIR / "map_profiles.json").read_text(encoding="utf-8"))
    profiles: dict[str, _MapProfile] = {}
    for map_name, entry in raw.items():
        outputs_map: dict[tuple[str, str, str], tuple[str, str, str]] = {}
        for out in entry["allowed_outputs"]:
            ev, tgt, act = out["event"], out["target"], out["action"]
            outputs_map[(ev.lower(), tgt.lower(), act.lower())] = (ev, tgt, act)
        profiles[map_name] = _MapProfile(
            map_name=map_name,
            stock_popfile=entry["stock_popfile"],
            spawns_map=_ci_map(entry["spawns"]),
            tank_paths_map=_ci_map(entry["tank_paths"]),
            default_tank_path=entry.get("default_tank_path"),
            allowed_outputs_map=outputs_map,
            default_start_relay=entry["default_start_relay"],
            default_done_relay=entry["default_done_relay"],
        )
    return profiles


def approved_mvm_maps() -> tuple[str, ...]:
    """Return sorted list of approved official MvM map names."""
    return tuple(sorted(_load_map_profiles().keys()))


def is_approved_mvm_map(map_name: str | None) -> bool:
    if not map_name:
        return False
    return map_name.strip().lower() in _load_map_profiles()


def get_map_profile_info(map_name: str) -> dict[str, Any] | None:
    profile = _load_map_profiles().get(map_name.strip().lower())
    if profile is None:
        return None
    return {
        "map_name": profile.map_name,
        "stock_popfile": profile.stock_popfile,
        "spawns": sorted(profile.spawns_map.values()),
        "tank_paths": sorted(profile.tank_paths_map.values()),
        "default_start_relay": profile.default_start_relay,
        "default_done_relay": profile.default_done_relay,
    }


def _check_text_hygiene(raw: bytes, errors: _Diagnostics) -> str | None:
    if not raw:
        errors.add(1, "empty_file", "The uploaded popfile is empty.")
        return None
    if len(raw) > MAX_UPLOAD_BYTES:
        errors.add(
            1,
            "file_too_large",
            f"Popfile exceeds the {MAX_UPLOAD_BYTES} byte limit.",
        )
        return None
    for magic in _BINARY_MAGICS:
        if raw.startswith(magic):
            errors.add(
                1,
                "binary_file",
                "Binary or archive files are not allowed; upload a plain UTF-8 .pop file.",
            )
            return None
    if b"\x00" in raw:
        nul_idx = raw.index(b"\x00")
        line = raw[:nul_idx].count(b"\n") + 1
        errors.add(line, "nul_byte", "NUL bytes are not allowed in a popfile.")
        return None
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        line = raw[: exc.start].count(b"\n") + 1
        errors.add(line, "invalid_utf8", "Popfile must be valid UTF-8 text.")
        return None
    if text.startswith("\ufeff"):
        text = text[1:]

    line = 1
    for ch in text:
        if ch == "\n":
            line += 1
            continue
        if ch in ("\r", "\t"):
            continue
        cat = unicodedata.category(ch)
        if cat == "Cc":
            errors.add(
                line,
                "control_character",
                f"Control character U+{ord(ch):04X} is not allowed.",
            )
            if errors.full:
                return None
        elif cat == "Cf":
            errors.add(
                line,
                "invisible_character",
                f"Invisible or directional format character U+{ord(ch):04X} is not allowed.",
            )
            if errors.full:
                return None
    if errors:
        return None
    return text


def _tokenize(text: str, errors: _Diagnostics, *, allow_internal: bool = False) -> list[_Token]:
    tokens: list[_Token] = []
    i = 0
    n = len(text)
    line = 1
    max_tokens = MAX_PARSED_NODES * 4
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch in (" ", "\t", "\r"):
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch in ("{", "}"):
            tokens.append(_Token(ch, line, False))
            i += 1
        elif ch == '"':
            start_line = line
            i += 1
            buf: list[str] = []
            while i < n:
                c = text[i]
                if c == '"':
                    i += 1
                    break
                if c in ("\n", "\r"):
                    errors.add(
                        start_line,
                        "unterminated_string",
                        "Quoted string cannot span multiple lines or is missing a closing quote.",
                    )
                    raise _ParseAbort()
                if c == "\\":
                    errors.add(
                        start_line,
                        "escape_forbidden",
                        "Backslash escape sequences are not allowed in quoted strings.",
                    )
                    raise _ParseAbort()
                buf.append(c)
                if len(buf) > MAX_TOKEN_LEN:
                    errors.add(
                        start_line,
                        "token_too_long",
                        f"String token exceeds {MAX_TOKEN_LEN} characters.",
                    )
                    raise _ParseAbort()
                i += 1
            else:
                errors.add(
                    start_line,
                    "unterminated_string",
                    "Unterminated quoted string at end of file.",
                )
                raise _ParseAbort()
            tokens.append(_Token("".join(buf), start_line, True))
        else:
            start_line = line
            start = i
            while i < n and text[i] not in (" ", "\t", "\r", "\n", "{", "}", '"'):
                if text[i] == "/" and i + 1 < n and text[i + 1] == "/":
                    break
                if not allow_internal and text[i] == "\\":
                    errors.add(
                        start_line,
                        "backslash_forbidden",
                        "Backslashes are not allowed in popfile tokens.",
                    )
                    raise _ParseAbort()
                i += 1
                if i - start > MAX_TOKEN_LEN:
                    errors.add(
                        start_line,
                        "token_too_long",
                        f"Token exceeds {MAX_TOKEN_LEN} characters.",
                    )
                    raise _ParseAbort()
            val = text[start:i]
            if not allow_internal and _CONDITIONAL_RE.match(val):
                errors.add(
                    start_line,
                    "conditional_forbidden",
                    f"Conditional expression {val!r} is not allowed.",
                )
                raise _ParseAbort()
            tokens.append(_Token(val, start_line, False))

        if len(tokens) > max_tokens:
            errors.add(
                line,
                "too_many_nodes",
                f"Popfile exceeds the maximum node budget ({MAX_PARSED_NODES}).",
            )
            raise _ParseAbort()
    return tokens


def _parse_tokens(
    tokens: list[_Token],
    errors: _Diagnostics,
    *,
    allow_base: bool = True,
    library_name: str | None = None,
) -> tuple[list[tuple[str, int]], list[_Node]]:
    bases: list[tuple[str, int]] = []
    seen_bases: set[str] = set()
    idx = 0
    n = len(tokens)
    node_count = 0

    # Top-level directives (#base) must precede the root block
    while idx < n:
        tok = tokens[idx]
        low = tok.value.lower()
        if not tok.quoted and low == "#include":
            errors.add(
                tok.line,
                "include_forbidden",
                "#include directives are forbidden; only approved #base template files are allowed.",
                field="#include",
            )
            raise _ParseAbort()
        if not tok.quoted and low == "#base":
            if not allow_base:
                errors.add(tok.line, "base_forbidden", "#base is not allowed inside template files.")
                raise _ParseAbort()
            if idx + 1 >= n or tokens[idx + 1].value in ("{", "}"):
                errors.add(tok.line, "malformed_base", "#base requires a quoted template filename.")
                raise _ParseAbort()
            base_tok = tokens[idx + 1]
            base_val = base_tok.value
            base_low = base_val.lower()
            if "/" in base_val or "\\" in base_val or ".." in base_val:
                errors.add(
                    base_tok.line,
                    "invalid_base_path",
                    f"Invalid #base path {base_val!r}; paths are not allowed.",
                    field="#base",
                )
                raise _ParseAbort()
            if base_low not in ALLOWED_BASES_SET and base_low != library_name:
                errors.add(
                    base_tok.line,
                    "base_not_allowed",
                    f"Supply {base_val!r} as a separate template file. Only stock #base files are installed.",
                    field="#base",
                )
                raise _ParseAbort()
            if base_low in seen_bases:
                errors.add(
                    base_tok.line,
                    "duplicate_base",
                    f"Duplicate #base directive for {base_val!r}.",
                    field="#base",
                )
                raise _ParseAbort()
            seen_bases.add(base_low)
            bases.append((base_low, tok.line))
            idx += 2
            continue
        if not tok.quoted and tok.value.startswith("#"):
            errors.add(
                tok.line,
                "directive_forbidden",
                f"Preprocessor directive {tok.value!r} is not allowed.",
            )
            raise _ParseAbort()
        break

    def parse_block(depth: int) -> list[_Node]:
        nonlocal idx, node_count
        if depth > MAX_DEPTH:
            line = tokens[idx].line if idx < n else (tokens[-1].line if tokens else 1)
            errors.add(
                line,
                "max_depth_exceeded",
                f"Nesting depth exceeds the limit of {MAX_DEPTH}.",
            )
            raise _ParseAbort()
        nodes: list[_Node] = []
        while idx < n:
            tok = tokens[idx]
            if not tok.quoted and tok.value == "}":
                return nodes
            if not tok.quoted and tok.value == "{":
                errors.add(tok.line, "unexpected_brace", "Unexpected '{' without a key name.")
                raise _ParseAbort()
            low = tok.value.lower()
            if not tok.quoted and low == "#include":
                errors.add(tok.line, "include_forbidden", "#include directives are forbidden.")
                raise _ParseAbort()
            if not tok.quoted and low == "#base":
                errors.add(
                    tok.line,
                    "base_position",
                    "#base directives are only allowed at the top of the file before WaveSchedule.",
                )
                raise _ParseAbort()
            if not tok.quoted and tok.value.startswith("#"):
                errors.add(
                    tok.line,
                    "directive_forbidden",
                    f"Directive {tok.value!r} is not allowed.",
                )
                raise _ParseAbort()
            key_tok = tok
            idx += 1
            if idx >= n:
                errors.add(
                    key_tok.line,
                    "missing_value",
                    f"Key {key_tok.value!r} has no value or block.",
                    field=key_tok.value,
                )
                raise _ParseAbort()
            val_tok = tokens[idx]
            if not val_tok.quoted and val_tok.value == "}":
                errors.add(
                    key_tok.line,
                    "missing_value",
                    f"Key {key_tok.value!r} is missing its value before '}}'.",
                    field=key_tok.value,
                )
                raise _ParseAbort()
            if not val_tok.quoted and val_tok.value == "{":
                idx += 1
                node_count += 1
                if node_count > MAX_PARSED_NODES:
                    errors.add(
                        key_tok.line,
                        "too_many_nodes",
                        f"Popfile exceeds {MAX_PARSED_NODES} parsed nodes.",
                    )
                    raise _ParseAbort()
                children = parse_block(depth + 1)
                if idx >= n or tokens[idx].quoted or tokens[idx].value != "}":
                    errors.add(
                        key_tok.line,
                        "unclosed_block",
                        f"Block {key_tok.value!r} is missing its closing '}}'.",
                        field=key_tok.value,
                    )
                    raise _ParseAbort()
                idx += 1
                nodes.append(_Node(key_tok.value, children, key_tok.line))
            else:
                if not val_tok.quoted and _CONDITIONAL_RE.match(val_tok.value):
                    errors.add(
                        val_tok.line,
                        "conditional_forbidden",
                        f"Conditional expression {val_tok.value!r} is not allowed.",
                    )
                    raise _ParseAbort()
                idx += 1
                node_count += 1
                if node_count > MAX_PARSED_NODES:
                    errors.add(
                        key_tok.line,
                        "too_many_nodes",
                        f"Popfile exceeds {MAX_PARSED_NODES} parsed nodes.",
                    )
                    raise _ParseAbort()
                nodes.append(_Node(key_tok.value, val_tok.value, key_tok.line))
        return nodes

    roots: list[_Node] = []
    while idx < n:
        tok = tokens[idx]
        if not tok.quoted and tok.value == "}":
            errors.add(tok.line, "unexpected_brace", "Unexpected closing '}' at top level.")
            raise _ParseAbort()
        if not tok.quoted and tok.value == "{":
            errors.add(tok.line, "unexpected_brace", "Unexpected '{' at top level.")
            raise _ParseAbort()
        if not tok.quoted and tok.value.lower() == "#include":
            errors.add(tok.line, "include_forbidden", "#include directives are forbidden.")
            raise _ParseAbort()
        if not tok.quoted and tok.value.lower() == "#base":
            errors.add(
                tok.line,
                "base_position",
                "#base directives must appear before WaveSchedule.",
            )
            raise _ParseAbort()
        if idx + 1 >= n or tokens[idx + 1].quoted or tokens[idx + 1].value != "{":
            errors.add(
                tok.line,
                "unexpected_top_level",
                f"Expected a single WaveSchedule block at top level, found {tok.value!r}.",
            )
            raise _ParseAbort()
        root_tok = tok
        idx += 2
        node_count += 1
        if node_count > MAX_PARSED_NODES:
            errors.add(root_tok.line, "too_many_nodes", f"Popfile exceeds {MAX_PARSED_NODES} parsed nodes.")
            raise _ParseAbort()
        children = parse_block(1)
        if idx >= n or tokens[idx].quoted or tokens[idx].value != "}":
            errors.add(
                root_tok.line,
                "unclosed_block",
                f"Top-level block {root_tok.value!r} is missing its closing '}}'.",
            )
            raise _ParseAbort()
        idx += 1
        roots.append(_Node(root_tok.value, children, root_tok.line))

    return bases, roots


@lru_cache(maxsize=1)
def _load_trusted_bases() -> dict[str, dict[str, _Node]]:
    manifest = json.loads((DATA_DIR / "manifest.json").read_text(encoding="utf-8"))
    result: dict[str, dict[str, _Node]] = {}
    for base_name in ALLOWED_BASES:
        info = manifest["bases"][base_name]
        raw = (DATA_DIR / base_name).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != info["sha256"]:
            raise RuntimeError(f"Trusted template file {base_name} failed SHA-256 verification")
        text = raw.decode("utf-8")
        errs = _Diagnostics()
        tokens = _tokenize(text, errs, allow_internal=True)
        _, roots = _parse_tokens(tokens, errs, allow_base=False)
        if errs or len(roots) != 1 or not roots[0].is_block:
            raise RuntimeError(f"Failed to parse trusted base template file {base_name}")
        templates: dict[str, _Node] = {}
        assert isinstance(roots[0].value, list)
        for child in roots[0].value:
            if child.key.lower() == "templates" and isinstance(child.value, list):
                for tmpl in child.value:
                    if tmpl.is_block:
                        templates[tmpl.key.lower()] = tmpl
        result[base_name] = templates
    return result


def _parse_int(
    value: str,
    line: int,
    field: str,
    lo: int,
    hi: int,
    errors: _Diagnostics,
    *,
    wave: int | None = None,
) -> int | None:
    if value.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        errors.add(
            line,
            "non_finite_number",
            f"{field} must be a finite whole number (got {value!r}).",
            wave=wave,
            field=field,
        )
        return None
    if not _INT_RE.fullmatch(value):
        errors.add(
            line,
            "invalid_integer",
            f"{field} must be a whole number (got {value!r}).",
            wave=wave,
            field=field,
        )
        return None
    n = int(value)
    if n < lo or n > hi:
        errors.add(
            line,
            "out_of_range",
            f"{field} must be between {lo} and {hi} (got {n}).",
            wave=wave,
            field=field,
        )
        return None
    return n


def _parse_float(
    value: str,
    line: int,
    field: str,
    lo: float,
    hi: float,
    errors: _Diagnostics,
    *,
    wave: int | None = None,
) -> float | None:
    low = value.lower()
    if low in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        errors.add(
            line,
            "non_finite_number",
            f"{field} must be a finite number (got {value!r}).",
            wave=wave,
            field=field,
        )
        return None
    if not _NUMBER_RE.fullmatch(value):
        errors.add(
            line,
            "invalid_number",
            f"{field} must be a finite decimal number (got {value!r}).",
            wave=wave,
            field=field,
        )
        return None
    val = float(value)
    if not math.isfinite(val):
        errors.add(
            line,
            "non_finite_number",
            f"{field} must be a finite number (got {value!r}).",
            wave=wave,
            field=field,
        )
        return None
    if val < lo or val > hi:
        errors.add(
            line,
            "out_of_range",
            f"{field} must be between {lo:g} and {hi:g} (got {value}).",
            wave=wave,
            field=field,
        )
        return None
    return val


def _format_float(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return f"{value:g}"


def _format_support(val: str) -> str:
    if val.lower() == "limited":
        return "Limited"
    return val


def _validate_structure_keys(
    nodes: list[_Node],
    *,
    context: str,
    scalar_single: dict[str, str],
    scalar_multi: dict[str, str],
    block_single: dict[str, str],
    block_multi: dict[str, str],
    errors: _Diagnostics,
    wave: int | None = None,
    allow_output_error_detail: bool = False,
) -> bool:
    seen_single_scalars: dict[str, int] = {}
    seen_single_blocks: dict[str, int] = {}
    ok = True
    for node in nodes:
        kl = node.key.lower()
        if node.is_block:
            if kl in block_single:
                if kl in seen_single_blocks:
                    errors.add(
                        node.line,
                        "duplicate_block",
                        f"Duplicate {block_single[kl]} block in {context} (first at line {seen_single_blocks[kl]}).",
                        wave=wave,
                        field=block_single[kl],
                    )
                    ok = False
                seen_single_blocks[kl] = node.line
            elif kl in block_multi:
                continue
            elif kl in scalar_single or kl in scalar_multi:
                errors.add(
                    node.line,
                    "unexpected_block",
                    f"{node.key} must be a single value, not a block, inside {context}.",
                    wave=wave,
                    field=node.key,
                )
                ok = False
            elif kl in DANGEROUS_KEYS:
                errors.add(
                    node.line,
                    "forbidden_feature",
                    f"{node.key} is not permitted in Summon custom MvM missions.",
                    wave=wave,
                    field=node.key,
                )
                ok = False
            else:
                errors.add(
                    node.line,
                    "unknown_block",
                    f"Unknown block {node.key!r} inside {context}.",
                    wave=wave,
                    field=node.key,
                )
                ok = False
        else:
            if kl in scalar_single:
                if kl in seen_single_scalars:
                    errors.add(
                        node.line,
                        "duplicate_key",
                        f"Duplicate key {scalar_single[kl]} in {context} (first at line {seen_single_scalars[kl]}).",
                        wave=wave,
                        field=scalar_single[kl],
                    )
                    ok = False
                seen_single_scalars[kl] = node.line
            elif kl in scalar_multi:
                continue
            elif kl in block_single or kl in block_multi:
                errors.add(
                    node.line,
                    "expected_block",
                    f"{node.key} must be a block inside {context}.",
                    wave=wave,
                    field=node.key,
                )
                ok = False
            elif allow_output_error_detail and kl in ("param", "delay"):
                errors.add(
                    node.line,
                    "output_param_or_delay_forbidden",
                    f"{node.key} is forbidden in map entity outputs.",
                    wave=wave,
                    field=node.key,
                )
                ok = False
            elif kl in DANGEROUS_KEYS:
                errors.add(
                    node.line,
                    "forbidden_feature",
                    f"{node.key} is not permitted in Summon custom MvM missions.",
                    wave=wave,
                    field=node.key,
                )
                ok = False
            else:
                errors.add(
                    node.line,
                    "unknown_key",
                    f"Unknown key {node.key!r} inside {context}.",
                    wave=wave,
                    field=node.key,
                )
                ok = False
    return ok


def _validate_output_block(
    node: _Node,
    map_profile: _MapProfile,
    errors: _Diagnostics,
    *,
    wave: int | None = None,
) -> _Node | None:
    assert isinstance(node.value, list)
    event_low = node.key.lower()
    event_name = EVENT_CANONICAL[event_low]
    if not _validate_structure_keys(
        node.value,
        context=event_name,
        scalar_single=OUTPUT_SCALAR_SINGLE,
        scalar_multi={},
        block_single={},
        block_multi={},
        errors=errors,
        wave=wave,
        allow_output_error_detail=True,
    ):
        return None
    kv = {c.key.lower(): c for c in node.value if not c.is_block}
    target_node = kv.get("target")
    action_node = kv.get("action")
    if target_node is None:
        errors.add(node.line, "output_missing_target", f"{event_name} requires Target.", wave=wave, field="Target")
        return None
    if action_node is None:
        errors.add(node.line, "output_missing_action", f"{event_name} requires Action.", wave=wave, field="Action")
        return None
    target = str(target_node.value).strip()
    action = str(action_node.value).strip()
    if "*" in target or "?" in target:
        errors.add(
            target_node.line,
            "output_wildcard_forbidden",
            f"Wildcard target {target!r} is forbidden in {event_name}.",
            wave=wave,
            field="Target",
        )
        return None
    if "script" in action.lower() or action.lower() in ("addoutput", "kill", "command"):
        errors.add(
            action_node.line,
            "output_action_forbidden",
            f"Entity action {action!r} is forbidden in {event_name}.",
            wave=wave,
            field="Action",
        )
        return None
    key = (event_low, target.lower(), action.lower())
    canonical = map_profile.allowed_outputs_map.get(key)
    if canonical is None and errors.compatibility and action.lower() == "trigger":
        # Only translate known wave lifecycle relays in their original event.
        # The replacement must itself be an approved tuple on this map.
        replacement = None
        if event_low == "startwaveoutput" and target.lower() in ("wave_start_relay", "wave_start_relay_classic"):
            replacement = map_profile.default_start_relay
        elif event_low == "doneoutput" and target.lower() == "wave_finished_relay":
            replacement = map_profile.default_done_relay
        elif map_profile.map_name == "mvm_mannworks" and key in {
            ("firstspawnoutput", "boss_spawn_relay", "trigger"),
            ("onkilledoutput", "boss_dead_relay", "trigger"),
        }:
            errors.repair(node, "absent_relay_removed", f"Omitted {event_name} for missing Mannworks relay {target!r}.", wave)
            return None
        if replacement:
            canonical = map_profile.allowed_outputs_map.get((event_low, replacement.lower(), "trigger"))
            if canonical:
                errors.repair(node, "wave_relay_replaced",
                              f"Changed {event_name} from {target!r} to {replacement!r}. Map behavior may change.", wave)
    if canonical is None:
        errors.add(
            target_node.line,
            "output_not_allowed",
            (
                f"Output ({event_name}, Target={target!r}, Action={action!r}) "
                f"is not approved for map {map_profile.map_name}."
            ),
            wave=wave,
            field=event_name,
        )
        return None
    ce, ct, ca = canonical
    return _Node(
        ce,
        [
            _Node("Target", ct, target_node.line),
            _Node("Action", ca, action_node.line),
        ],
        node.line,
    )


def _validate_attributes_block(
    node: _Node,
    context: str,
    catalog: _Catalog,
    errors: _Diagnostics,
    *,
    wave: int | None = None,
    is_item_attrs: bool = False,
    from_trusted_base: bool = False,
    expanded: bool = False,
) -> _Node | None:
    assert isinstance(node.value, list)
    if len(node.value) > MAX_ATTRIBUTES_PER_BLOCK:
        errors.add(
            node.line,
            "too_many_attributes",
            f"{context} cannot contain more than {MAX_ATTRIBUTES_PER_BLOCK} entries.",
            wave=wave,
            field=context,
        )
        return None
    out_children: list[_Node] = []
    seen_keys: dict[str, int] = {}
    has_itemname = False
    for child in node.value:
        if child.is_block:
            errors.add(
                child.line,
                "unexpected_block",
                f"Nested block {child.key!r} is not allowed inside {context}.",
                wave=wave,
                field=child.key,
            )
            continue
        kl = child.key.lower()
        if kl in seen_keys and not (errors.compatibility and kl in catalog.attr_bounds):
            errors.add(
                child.line,
                "duplicate_key",
                f"Duplicate attribute {child.key!r} in {context} (first at line {seen_keys[kl]}).",
                wave=wave,
                field=child.key,
            )
            continue
        seen_keys[kl] = child.line
        val_str = str(child.value)
        if is_item_attrs and kl == "itemname":
            has_itemname = True
            canon_item = catalog.items_map.get(val_str.lower())
            if canon_item is None:
                errors.add(
                    child.line,
                    "unknown_item",
                    f"Unknown TF2 item {val_str!r} in ItemAttributes.",
                    wave=wave,
                    field="ItemName",
                )
                continue
            out_children.append(_Node("ItemName", canon_item, child.line))
            continue

        canon_attr = catalog.attrs_map.get(kl)
        if canon_attr is None:
            errors.add(
                child.line,
                "unknown_attribute",
                f"Unknown or unsupported TF2 attribute {child.key!r}.",
                wave=wave,
                field=child.key,
            )
            continue
        if (errors.compatibility and kl == "override footstep sound set" and val_str.isascii()
                and val_str.isdigit() and 10 < int(val_str) <= 255):
            if not expanded:
                errors.repair(child, "footstep_override_removed",
                              f"Omitted unsupported footstep sound set {val_str}.", wave)
            continue
        # Packed paint colors and stock Halloween footprint IDs are integers.
        if kl in ("set item tint rgb", "set item tint rgb 2") and val_str.isascii() and val_str.isdigit():
            color = _parse_int(val_str, child.line, canon_attr, 0, 0xFFFFFF, errors, wave=wave)
            if color is not None:
                out_children.append(_Node(canon_attr, str(color), child.line))
            continue
        if kl == "spell: set halloween footstep type" and val_str in {
            "8421376", "3100495", "5322826", "13595446", "8208497",
        }:
            out_children.append(_Node(canon_attr, val_str, child.line))
            continue
        if kl == "attach particle effect" and val_str in ("701", "702"):
            out_children.append(_Node(canon_attr, val_str, child.line))
            continue
        bounds = catalog.attr_bounds.get(kl, catalog.default_attr_bounds)
        if from_trusted_base and kl == "move speed bonus" and val_str == "8":
            # Valve's Major League Scout inherits this value from robot_giant.
            bounds = (8, 8)
        num = _parse_float(
            val_str,
            child.line,
            canon_attr,
            bounds[0],
            bounds[1],
            errors,
            wave=wave,
        )
        if num is None:
            continue
        out_children.append(_Node(canon_attr, _format_float(num), child.line))

    if errors.compatibility and len(out_children) > 1:
        # TF2 replaces a previous numeric attribute with the same definition.
        # Validate every value first, including entries that get superseded.
        effective = {}
        for entry in out_children:
            key = entry.key.lower()
            if key in effective and not expanded:
                errors.repair(entry, "attribute_overridden",
                              f"Used the last {entry.key!r} value {entry.value} instead of {effective[key].value}.", wave)
            effective[key] = entry
        out_children = list(effective.values())
    if is_item_attrs and not has_itemname:
        errors.add(
            node.line,
            "missing_itemname",
            "ItemAttributes block requires an ItemName key.",
            wave=wave,
            field="ItemName",
        )
        return None
    return _Node(context, out_children, node.line)


def _validate_tfbot_fields(
    nodes: list[_Node],
    catalog: _Catalog,
    map_profile: _MapProfile,
    errors: _Diagnostics,
    *,
    wave: int | None = None,
    expanded: bool = False,
    in_event_change: bool = False,
    from_trusted_base: bool = False,
    check_required_class: bool = False,
) -> list[_Node]:
    if errors.compatibility and check_required_class and not expanded and not in_event_change:
        prepare_bot(nodes, catalog, errors, wave)
    if not from_trusted_base:
        _validate_structure_keys(
            nodes,
            context="EventChangeAttributes" if in_event_change else "TFBot",
            scalar_single=TFBOT_SCALAR_SINGLE,
            scalar_multi=TFBOT_SCALAR_MULTI,
            block_single={"characterattributes": "CharacterAttributes"} if in_event_change else TFBOT_BLOCK_SINGLE,
            block_multi=TFBOT_BLOCK_MULTI,
            errors=errors,
            wave=wave,
        )
    out: list[_Node] = []
    item_count = 0
    has_class = False
    has_template = False
    auto_jump_min: float | None = None
    auto_jump_max: float | None = None
    auto_jump_line = 1

    for node in nodes:
        kl = node.key.lower()
        if node.is_block:
            assert isinstance(node.value, list)
            if kl == "characterattributes":
                res = _validate_attributes_block(
                    node,
                    "CharacterAttributes",
                    catalog,
                    errors,
                    wave=wave,
                    is_item_attrs=False,
                    from_trusted_base=from_trusted_base,
                    expanded=expanded,
                )
                if res is not None:
                    out.append(res)
            elif kl == "itemattributes":
                res = _validate_attributes_block(
                    node,
                    "ItemAttributes",
                    catalog,
                    errors,
                    wave=wave,
                    is_item_attrs=True,
                    from_trusted_base=from_trusted_base,
                    expanded=expanded,
                )
                if res is not None:
                    out.append(res)
            elif kl == "eventchangeattributes" and not in_event_change:
                ev_children: list[_Node] = []
                seen_ev: dict[str, int] = {}
                for ev in node.value:
                    evl = ev.key.lower()
                    if not ev.is_block:
                        errors.add(
                            ev.line,
                            "expected_block",
                            f"EventChangeAttributes entry {ev.key!r} must be a block.",
                            wave=wave,
                            field=ev.key,
                        )
                        continue
                    canon_ev = catalog.event_change_keys_map.get(evl)
                    if canon_ev is None:
                        errors.add(
                            ev.line,
                            "unknown_event_change_key",
                            f"Unsupported EventChangeAttributes key {ev.key!r}.",
                            wave=wave,
                            field=ev.key,
                        )
                        continue
                    if evl in seen_ev:
                        errors.add(
                            ev.line,
                            "duplicate_block",
                            f"Duplicate EventChangeAttributes block {canon_ev} (first at line {seen_ev[evl]}).",
                            wave=wave,
                            field=canon_ev,
                        )
                        continue
                    seen_ev[evl] = ev.line
                    assert isinstance(ev.value, list)
                    ev_body = _validate_tfbot_fields(
                        ev.value,
                        catalog,
                        map_profile,
                        errors,
                        wave=wave,
                        expanded=expanded,
                        in_event_change=True,
                        from_trusted_base=from_trusted_base,
                        check_required_class=False,
                    )
                    ev_children.append(_Node(canon_ev, ev_body, ev.line))
                out.append(_Node("EventChangeAttributes", ev_children, node.line))
            continue

        val = str(node.value)
        if kl == "template":
            has_template = True
            if expanded or in_event_change:
                errors.add(
                    node.line,
                    "template_forbidden_here",
                    "Template cannot be specified inside this block.",
                    wave=wave,
                    field="Template",
                )
                continue
            if not _SAFE_TEMPLATE_NAME_RE.fullmatch(val):
                errors.add(
                    node.line,
                    "invalid_template_name",
                    f"Invalid template name {val!r}.",
                    wave=wave,
                    field="Template",
                )
                continue
            out.append(_Node("Template", val, node.line))
        elif kl == "class":
            has_class = True
            canon = catalog.classes_map.get(val.lower())
            if canon is None:
                errors.add(
                    node.line,
                    "invalid_class",
                    f"Unknown TF2 class {val!r}.",
                    wave=wave,
                    field="Class",
                )
                continue
            out.append(_Node("Class", canon, node.line))
        elif kl == "classicon":
            icon = val.lower()
            if errors.compatibility and val.isascii() and icon in CLASS_ICON_ALIASES:
                icon = CLASS_ICON_ALIASES[icon]
                # Report the source field once, even if a template is used many times.
                if not expanded:
                    errors.warn(
                        node.line, "class_icon_replaced",
                        f"Replaced ClassIcon {val!r} with {icon!r}. HUD entries may merge.",
                        field="ClassIcon", wave=wave, requires_confirmation=True,
                    )
            canon = catalog.class_icons_map.get(icon)
            if canon is None:
                if errors.compatibility and re.fullmatch(r"[a-zA-Z0-9_]{1,64}", val):
                    if not expanded:
                        errors.repair(node, "class_icon_fallback",
                                      f"Omitted custom ClassIcon {val!r}. The stock or inherited HUD icon will be used.", wave)
                    continue
                errors.add(
                    node.line,
                    "unknown_class_icon",
                    f"Unsupported ClassIcon {val!r}.",
                    wave=wave,
                    field="ClassIcon",
                )
                continue
            out.append(_Node("ClassIcon", canon, node.line))
        elif kl == "name":
            if not _SAFE_NAME_ASCII_RE.fullmatch(val):
                errors.add(
                    node.line,
                    "invalid_name",
                    f"Name must be 1-{MAX_SAFE_TEXT_LEN} printable ASCII characters.",
                    wave=wave,
                    field="Name",
                )
                continue
            out.append(_Node("Name", val, node.line))
        elif kl == "health":
            n = _parse_int(val, node.line, "Health", 1, MAX_HEALTH, errors, wave=wave)
            if n is not None:
                out.append(_Node("Health", str(n), node.line))
        elif kl == "scale":
            f = _parse_float(val, node.line, "Scale", MIN_SCALE, MAX_SCALE, errors, wave=wave)
            if f is not None:
                out.append(_Node("Scale", _format_float(f), node.line))
        elif kl == "skill":
            canon = catalog.skills_map.get(val.lower())
            if canon is None:
                errors.add(
                    node.line,
                    "invalid_skill",
                    f"Skill must be one of Easy, Normal, Hard, Expert (got {val!r}).",
                    wave=wave,
                    field="Skill",
                )
                continue
            out.append(_Node("Skill", canon, node.line))
        elif kl == "weaponrestrictions":
            canon = catalog.weapon_restrictions_map.get(val.lower())
            if canon is None:
                errors.add(
                    node.line,
                    "invalid_weapon_restriction",
                    f"WeaponRestrictions must be PrimaryOnly, SecondaryOnly, or MeleeOnly (got {val!r}).",
                    wave=wave,
                    field="WeaponRestrictions",
                )
                continue
            out.append(_Node("WeaponRestrictions", canon, node.line))
        elif kl == "behaviormodifiers":
            canon = catalog.behavior_modifiers_map.get(val.lower())
            if canon is None:
                errors.add(
                    node.line,
                    "invalid_behavior_modifier",
                    f"Unsupported BehaviorModifiers value {val!r}.",
                    wave=wave,
                    field="BehaviorModifiers",
                )
                continue
            out.append(_Node("BehaviorModifiers", canon, node.line))
        elif kl == "maxvisionrange":
            f = _parse_float(
                val, node.line, "MaxVisionRange", MIN_VISION_RANGE, MAX_VISION_RANGE, errors, wave=wave
            )
            if f is not None:
                out.append(_Node("MaxVisionRange", _format_float(f), node.line))
        elif kl == "autojumpmin":
            auto_jump_line = node.line
            f = _parse_float(val, node.line, "AutoJumpMin", MIN_AUTO_JUMP, MAX_AUTO_JUMP, errors, wave=wave)
            if f is not None:
                auto_jump_min = f
                out.append(_Node("AutoJumpMin", _format_float(f), node.line))
        elif kl == "autojumpmax":
            auto_jump_line = node.line
            f = _parse_float(val, node.line, "AutoJumpMax", MIN_AUTO_JUMP, MAX_AUTO_JUMP, errors, wave=wave)
            if f is not None:
                auto_jump_max = f
                out.append(_Node("AutoJumpMax", _format_float(f), node.line))
        elif kl == "item":
            item_count += 1
            if item_count > MAX_ITEMS_PER_BOT:
                errors.add(
                    node.line,
                    "too_many_items",
                    f"TFBot cannot specify more than {MAX_ITEMS_PER_BOT} items.",
                    wave=wave,
                    field="Item",
                )
                continue
            canon = catalog.items_map.get(val.lower())
            if canon is None:
                if errors.compatibility and val.lower() in OPTIONAL_COSMETICS:
                    if not expanded:
                        errors.repair(node, "cosmetic_removed", f"Omitted unsupported cosmetic {val!r}.", wave)
                    continue
                errors.add(
                    node.line,
                    "unknown_item",
                    f"Unknown TF2 item {val!r}.",
                    wave=wave,
                    field="Item",
                )
                continue
            out.append(_Node("Item", canon, node.line))
        elif kl == "attributes":
            canon = catalog.bot_attributes_map.get(val.lower())
            if canon is None:
                errors.add(
                    node.line,
                    "unknown_bot_attribute",
                    f"Unsupported TFBot Attributes value {val!r}.",
                    wave=wave,
                    field="Attributes",
                )
                continue
            out.append(_Node("Attributes", canon, node.line))
        elif kl == "tag":
            if not _SAFE_IDENT_RE.fullmatch(val):
                errors.add(
                    node.line,
                    "invalid_tag",
                    f"Invalid Tag {val!r}.",
                    wave=wave,
                    field="Tag",
                )
                continue
            out.append(_Node("Tag", val, node.line))
        elif kl == "teleportwhere":
            canon_spawn = map_profile.spawns_map.get(val.lower())
            if canon_spawn is None:
                errors.add(
                    node.line,
                    "invalid_spawn",
                    f"TeleportWhere {val!r} is not a valid spawn on {map_profile.map_name}.",
                    wave=wave,
                    field="TeleportWhere",
                )
                continue
            out.append(_Node("TeleportWhere", canon_spawn, node.line))

    if auto_jump_min is not None and auto_jump_max is not None and auto_jump_min > auto_jump_max:
        errors.add(
            auto_jump_line,
            "invalid_auto_jump_range",
            "AutoJumpMin must be less than or equal to AutoJumpMax.",
            wave=wave,
            field="AutoJumpMin",
        )
    if check_required_class and not has_class and not has_template:
        errors.add(
            nodes[0].line if nodes else 1,
            "missing_class",
            "TFBot requires either Class or Template.",
            wave=wave,
            field="Class",
        )
    return out


def _count_nodes(nodes: list[_Node]) -> int:
    total = 0
    stack = list(nodes)
    while stack:
        node = stack.pop()
        total += 1
        if isinstance(node.value, list):
            stack.extend(node.value)
    return total


def _merge_template_nodes(base_nodes: list[_Node], override_nodes: list[_Node]) -> list[_Node]:
    """Merge a template's effective fields with a TFBot's overrides (single keys override)."""
    single_keys = set(TFBOT_SCALAR_SINGLE) | set(TFBOT_BLOCK_SINGLE)
    single_keys.discard("template")
    override_singles = {
        n.key.lower() for n in override_nodes if n.key.lower() in single_keys
    }
    merged: list[_Node] = []
    for node in base_nodes:
        kl = node.key.lower()
        if kl == "template":
            continue
        if kl in override_singles:
            continue
        merged.append(node)
    for node in override_nodes:
        if node.key.lower() == "template":
            continue
        merged.append(node)
    return merged


def _resolve_template_expansion(
    tfbot_nodes: list[_Node],
    all_templates: dict[str, tuple[_Node, bool]],
    errors: _Diagnostics,
    *,
    line: int,
    wave: int | None,
    stack: tuple[str, ...] = (),
) -> tuple[list[_Node], bool]:
    """Recursively expand Template references, detecting cycles & depth."""
    tmpl_node = next((n for n in tfbot_nodes if not n.is_block and n.key.lower() == "template"), None)
    if tmpl_node is None:
        return tfbot_nodes, False
    tmpl_name = str(tmpl_node.value)
    tmpl_key = tmpl_name.lower()
    if tmpl_key in stack:
        errors.add(
            tmpl_node.line,
            "template_cycle",
            f"Circular template inheritance involving {tmpl_name!r}.",
            wave=wave,
            field="Template",
        )
        return tfbot_nodes, False
    if len(stack) >= MAX_TEMPLATE_DEPTH:
        errors.add(
            tmpl_node.line,
            "template_depth_exceeded",
            f"Template inheritance exceeds max depth of {MAX_TEMPLATE_DEPTH}.",
            wave=wave,
            field="Template",
        )
        return tfbot_nodes, False
    entry = all_templates.get(tmpl_key)
    if entry is None:
        errors.add(
            tmpl_node.line,
            "unresolved_template",
            f"Template {tmpl_name!r} is not defined or its #base file was not included.",
            wave=wave,
            field="Template",
        )
        return tfbot_nodes, False
    base_node, is_trusted = entry
    assert isinstance(base_node.value, list)
    base_expanded, base_trusted = _resolve_template_expansion(
        base_node.value,
        all_templates,
        errors,
        line=base_node.line,
        wave=wave,
        stack=stack + (tmpl_key,),
    )
    has_nested_tmpl = any(not n.is_block and n.key.lower() == "template" for n in base_node.value)
    effective_trusted = is_trusted and (base_trusted if has_nested_tmpl else True)
    return _merge_template_nodes(base_expanded, tfbot_nodes), effective_trusted


def _validate_tank_block(
    node: _Node,
    map_profile: _MapProfile,
    errors: _Diagnostics,
    *,
    wave: int,
) -> _Node | None:
    assert isinstance(node.value, list)
    _validate_structure_keys(
        node.value,
        context="Tank",
        scalar_single=TANK_SCALAR_SINGLE,
        scalar_multi={},
        block_single=TANK_BLOCK_SINGLE,
        block_multi={},
        errors=errors,
        wave=wave,
    )
    out: list[_Node] = []
    has_path = False
    for child in node.value:
        kl = child.key.lower()
        if child.is_block:
            if kl in ("onkilledoutput", "onbombdroppedoutput"):
                res = _validate_output_block(child, map_profile, errors, wave=wave)
                if res is not None:
                    out.append(res)
            continue
        val = str(child.value)
        if kl == "name":
            if not _SAFE_NAME_ASCII_RE.fullmatch(val):
                errors.add(
                    child.line,
                    "invalid_name",
                    f"Tank Name must be 1-{MAX_SAFE_TEXT_LEN} printable ASCII characters.",
                    wave=wave,
                    field="Name",
                )
                continue
            out.append(_Node("Name", val, child.line))
        elif kl == "health":
            n = _parse_int(val, child.line, "Health", 1, MAX_HEALTH, errors, wave=wave)
            if n is not None:
                out.append(_Node("Health", str(n), child.line))
        elif kl == "speed":
            if errors.compatibility and _NUMBER_RE.fullmatch(val) and MAX_TANK_SPEED < float(val) <= 500:
                val = _format_float(MAX_TANK_SPEED)
                errors.replace(child, val, "tank_speed_adjusted", wave)
            f = _parse_float(val, child.line, "Speed", 1.0, MAX_TANK_SPEED, errors, wave=wave)
            if f is not None:
                out.append(_Node("Speed", _format_float(f), child.line))
        elif kl == "skin":
            n = _parse_int(val, child.line, "Skin", 0, 1, errors, wave=wave)
            if n is not None:
                out.append(_Node("Skin", str(n), child.line))
        elif kl == "startingpathtracknode":
            has_path = True
            if not map_profile.tank_paths_map:
                errors.add(
                    child.line,
                    "tank_not_supported_on_map",
                    f"Tanks are not supported on {map_profile.map_name} (no tank path nodes).",
                    wave=wave,
                    field="StartingPathTrackNode",
                )
                continue
            canon_path = map_profile.tank_paths_map.get(val.lower())
            if not canon_path and errors.compatibility:
                # Common route names used by editors for the A/B lanes.
                route = {
                    ("mvm_bigrock", "tank_path_a_1"): "boss_path_1",
                    ("mvm_coaltown", "tank_path_a_1"): "boss_path_1",
                    ("mvm_mannworks", "tank_path_a_1"): "boss_path_1",
                    ("mvm_mannworks", "tank_path_b_1"): "boss_path2_1",
                }.get((map_profile.map_name, val.lower()))
                if route:
                    canon_path = map_profile.tank_paths_map.get(route)
                    if canon_path:
                        errors.replace(child, canon_path, "tank_route_replaced", wave)
            if canon_path is None:
                errors.add(
                    child.line,
                    "invalid_tank_path",
                    f"StartingPathTrackNode {val!r} is not approved for {map_profile.map_name}.",
                    wave=wave,
                    field="StartingPathTrackNode",
                )
                continue
            out.append(_Node("StartingPathTrackNode", canon_path, child.line))
    if not has_path and errors.compatibility and map_profile.default_tank_path in map_profile.tank_paths_map:
        path = map_profile.default_tank_path
        out.append(_Node("StartingPathTrackNode", path, node.line))
        errors.repair(node, "tank_route_added", f"Selected the map's default tank route {path!r}.", wave)
    elif not has_path:
        errors.add(
            node.line,
            "missing_tank_path",
            "Tank requires StartingPathTrackNode.",
            wave=wave,
            field="StartingPathTrackNode",
        )
    return _Node("Tank", out, node.line)


@dataclass
class _WaveSpawnInfo:
    name: str | None
    line: int
    total_count: int
    max_active: int | None
    spawn_count: int
    support_mode: str  # "0", "1", "limited"
    is_tank: bool
    wait_for_all_dead: str | None
    wait_for_all_spawned: str | None
    wait_between_spawns: float
    wait_between_spawns_after_death: float
    total_currency: int


def _single_robot_spawner(node: _Node) -> bool:
    if node.key.lower() == "tfbot":
        return True
    if node.key.lower() != "randomchoice" or not node.value:
        return False
    return all(
        option.is_block and (
            option.key.lower() == "tfbot"
            or (option.key.lower() == "squad" and len(option.value) == 1
                and option.value[0].is_block and option.value[0].key.lower() == "tfbot")
        )
        for option in node.value
    )


def _fit_support_budget(
    fields: dict[str, _Node], errors: _Diagnostics, wave: int,
) -> None:
    """Bound accounting for unlimited robot support without making it finite."""
    count = fields.get("totalcount")
    wait = fields.get("waitbetweenspawns")
    batch = fields.get("spawncount")
    if not (count and wait and batch and "maxactive" in fields
            and _INT_RE.fullmatch(count.value) and _INT_RE.fullmatch(batch.value)
            and _NUMBER_RE.fullmatch(wait.value)):
        return
    raw_count = int(count.value)
    if not (MAX_TOTAL_COUNT_PER_WAVESPAWN < raw_count <= 10_000
            and 1 <= int(batch.value) <= MAX_INVADERS and 1 <= float(wait.value) <= MAX_SUPPORT_SECONDS):
        return
    # TF2 keeps spawning Support 1 until the objectives finish. TotalCount
    # controls currency distribution. Budget one initial batch plus enough
    # batches for the entire watchdog interval, ignoring all start delays.
    budget = (1 + math.ceil(MAX_SUPPORT_SECONDS / float(wait.value))) * int(batch.value)
    if budget > MAX_TOTAL_COUNT_PER_WAVESPAWN:
        return
    errors.replace(count, str(budget), "support_count_adjusted", wave)
    currency = fields.get("totalcurrency")
    if currency and _INT_RE.fullmatch(currency.value) and 0 < int(currency.value) <= 1_000_000:
        adjusted = int(currency.value) * budget // raw_count
        errors.replace(currency, str(adjusted), "support_currency_adjusted", wave)


def _validate_wavespawn_block(
    node: _Node,
    catalog: _Catalog,
    map_profile: _MapProfile,
    all_templates: dict[str, tuple[_Node, bool]],
    errors: _Diagnostics,
    *,
    wave: int,
    wave_spawn_names: set[str],
) -> tuple[_Node | None, _WaveSpawnInfo]:
    assert isinstance(node.value, list)
    _validate_structure_keys(
        node.value,
        context="WaveSpawn",
        scalar_single={**WAVESPAWN_SCALAR_SINGLE, **_WARNING_SOUNDS} if errors.compatibility else WAVESPAWN_SCALAR_SINGLE,
        scalar_multi=WAVESPAWN_SCALAR_MULTI,
        block_single=WAVESPAWN_BLOCK_SINGLE,
        block_multi=WAVESPAWN_BLOCK_MULTI,
        errors=errors,
        wave=wave,
    )
    out: list[_Node] = []
    name: str | None = None
    total_count: int | None = None
    max_active: int | None = None
    spawn_count: int | None = None
    total_currency = 0
    support_mode = "0"
    wait_before = 0.0
    wait_between = 0.0
    wait_after_death = 0.0
    wait_between_idx: int | None = None
    wait_after_death_idx: int | None = None
    wait_dead: str | None = None
    wait_spawned: str | None = None
    spawner_nodes: list[_Node] = []
    has_tank = False
    has_bot = False
    min_squad_size = 0
    max_squad_size = 0
    where_count = 0

    def validate_one_tfbot(bot_node: _Node) -> _Node | None:
        assert isinstance(bot_node.value, list)
        canon_local = _validate_tfbot_fields(
            bot_node.value,
            catalog,
            map_profile,
            errors,
            wave=wave,
            check_required_class=True,
        )
        # Expand templates to verify effective values and budget
        expanded, all_trusted = _resolve_template_expansion(
            bot_node.value,
            all_templates,
            errors,
            line=bot_node.line,
            wave=wave,
        )
        if not errors.check_expansion(expanded, bot_node.line, wave):
            return None
        _validate_tfbot_fields(
            expanded,
            catalog,
            map_profile,
            errors,
            wave=wave,
            expanded=True,
            from_trusted_base=all_trusted,
            check_required_class=True,
        )
        return _Node("TFBot", canon_local, bot_node.line)

    def validate_one_squad(sq_node: _Node) -> tuple[_Node | None, int]:
        assert isinstance(sq_node.value, list)
        _validate_structure_keys(
            sq_node.value,
            context="Squad",
            scalar_single=SQUAD_SCALAR_SINGLE,
            scalar_multi={},
            block_single={},
            block_multi=SQUAD_BLOCK_MULTI,
            errors=errors,
            wave=wave,
        )
        sq_out: list[_Node] = []
        bot_count = 0
        for sc in sq_node.value:
            skl = sc.key.lower()
            if sc.is_block and skl == "tfbot":
                bot_count += 1
                res = validate_one_tfbot(sc)
                if res is not None:
                    sq_out.append(res)
            elif not sc.is_block and skl == "formationsize":
                f = _parse_float(
                    str(sc.value), sc.line, "FormationSize", 0.0, MAX_FORMATION_SIZE, errors, wave=wave
                )
                if f is not None:
                    sq_out.append(_Node("FormationSize", _format_float(f), sc.line))
        if bot_count == 0:
            errors.add(
                sq_node.line,
                "empty_squad",
                "Squad must contain at least one TFBot.",
                wave=wave,
                field="Squad",
            )
        elif bot_count > MAX_INVADERS:
            errors.add(
                sq_node.line,
                "squad_too_large",
                f"Squad size ({bot_count}) exceeds the 22-robot limit.",
                wave=wave,
                field="Squad",
            )
        return _Node("Squad", sq_out, sq_node.line), bot_count

    fields = {n.key.lower(): n for n in node.value if not n.is_block}
    unlimited = "support" in fields and fields["support"].value == "1"
    finite_tank = False
    if errors.compatibility:
        spawners = [n for n in node.value if n.is_block and n.key.lower() in WAVESPAWN_BLOCK_MULTI]
        if unlimited and len(spawners) == 1 and _single_robot_spawner(spawners[0]):
            _fit_support_budget(fields, errors, wave)
        if len(spawners) == 1 and spawners[0].key.lower() == "squad":
            squad = spawners[0]
            if (len(squad.value) == 1 and squad.value[0].is_block and squad.value[0].key.lower() == "tank"
                    and not any(n.key.lower() == "support" for n in node.value)):
                # Process the member as a real tank, including map I/O,
                # route checks and the wave's full concurrency budget.
                node.value[node.value.index(squad)] = squad.value[0]
                errors.repair(squad, "tank_squad_unwrapped",
                              "Replaced a single-tank Squad with its Tank. Spawn timing may change.", wave)
        finite_tank = "support" not in fields and any(n.key.lower() == "tank" for n in node.value)

    for child in node.value:
        kl = child.key.lower()
        if child.is_block:
            assert isinstance(child.value, list)
            if kl in ("firstspawnoutput", "lastspawnoutput"):
                res = _validate_output_block(child, map_profile, errors, wave=wave)
                if res is not None:
                    out.append(res)
            elif kl == "tank":
                has_tank = True
                res = _validate_tank_block(child, map_profile, errors, wave=wave)
                if res is not None:
                    spawner_nodes.append(res)
            elif kl == "tfbot":
                has_bot = True
                res = validate_one_tfbot(child)
                if res is not None:
                    spawner_nodes.append(res)
            elif kl == "squad":
                has_bot = True
                res, sq_size = validate_one_squad(child)
                if sq_size > max_squad_size:
                    max_squad_size = sq_size
                if min_squad_size == 0 or sq_size < min_squad_size:
                    min_squad_size = sq_size
                if res is not None:
                    spawner_nodes.append(res)
            elif kl == "randomchoice":
                _validate_structure_keys(
                    child.value,
                    context="RandomChoice",
                    scalar_single={},
                    scalar_multi={},
                    block_single={},
                    block_multi=RANDOMCHOICE_BLOCK_MULTI,
                    errors=errors,
                    wave=wave,
                )
                rc_out: list[_Node] = []
                for rc in child.value:
                    rkl = rc.key.lower()
                    if not rc.is_block:
                        continue
                    if rkl == "tfbot":
                        has_bot = True
                        res = validate_one_tfbot(rc)
                        if res is not None:
                            rc_out.append(res)
                    elif rkl == "squad":
                        has_bot = True
                        res, sq_size = validate_one_squad(rc)
                        if sq_size > max_squad_size:
                            max_squad_size = sq_size
                        if res is not None:
                            rc_out.append(res)
                if not rc_out:
                    errors.add(
                        child.line,
                        "empty_randomchoice",
                        "RandomChoice must contain at least one valid TFBot or Squad branch.",
                        wave=wave,
                        field="RandomChoice",
                    )
                spawner_nodes.append(_Node("RandomChoice", rc_out, child.line))
            continue

        val = str(child.value)
        if kl == "name":
            if not _GROUP_NAME_RE.fullmatch(val):
                errors.add(
                    child.line,
                    "invalid_name",
                    f"WaveSpawn Name {val!r} contains disallowed characters.",
                    wave=wave,
                    field="Name",
                )
                continue
            name = val
            out.append(_Node("Name", val, child.line))
        elif kl in ("waitforalldead", "waitforallspawned"):
            field_name = WAVESPAWN_SCALAR_SINGLE[kl]
            if not _GROUP_NAME_RE.fullmatch(val):
                errors.add(child.line, "invalid_name", f"Invalid {field_name} target {val!r}.", wave=wave, field=field_name)
                continue
            # TF2 waits only for matching groups in the current wave. Never
            # guess a replacement or include a missing edge in overlap checks.
            if errors.compatibility and val.lower() not in wave_spawn_names:
                errors.warn(
                    child.line, "unmatched_wait_removed",
                    f"Removed {field_name} {val!r}. No group in this wave has that name. Groups may overlap.",
                    field=field_name, wave=wave, requires_confirmation=True,
                )
                continue
            if kl == "waitforalldead":
                wait_dead = val
            else:
                wait_spawned = val
            out.append(_Node(field_name, val, child.line))
        elif kl in _WARNING_SOUNDS and errors.compatibility:
            if not _SAFE_SOUND_RE.fullmatch(val) or ".." in val or val.startswith("/"):
                errors.add(child.line, "invalid_sound", "Invalid WaveSpawn warning sound.", wave=wave, field=child.key)
            else:
                errors.repair(child, "warning_sound_removed", f"Omitted {child.key} {val!r}.", wave)
        elif kl == "totalcount":
            n = _parse_int(val, child.line, "TotalCount", 1, MAX_TOTAL_COUNT_PER_WAVESPAWN, errors, wave=wave)
            if n is not None:
                total_count = n
                out.append(_Node("TotalCount", str(n), child.line))
        elif kl == "maxactive":
            if errors.compatibility and "support" not in fields and _INT_RE.fullmatch(val):
                maximum = MAX_LIVE_TANKS if finite_tank else MAX_INVADERS
                if maximum < int(val) <= 128:
                    val = str(maximum)
                    errors.replace(child, val, "active_limit_adjusted", wave)
            n = _parse_int(val, child.line, "MaxActive", 1, MAX_INVADERS, errors, wave=wave)
            if n is not None:
                max_active = n
                out.append(_Node("MaxActive", str(n), child.line))
        elif kl == "spawncount":
            n = _parse_int(val, child.line, "SpawnCount", 1, MAX_INVADERS, errors, wave=wave)
            if n is not None:
                spawn_count = n
                out.append(_Node("SpawnCount", str(n), child.line))
        elif kl == "totalcurrency":
            if errors.compatibility and _INT_RE.fullmatch(val) and MAX_CURRENCY < int(val) <= 1_000_000:
                val = str(MAX_CURRENCY)
                errors.replace(child, val, "currency_adjusted", wave)
            n = _parse_int(val, child.line, "TotalCurrency", 0, MAX_CURRENCY, errors, wave=wave)
            if n is not None:
                total_currency = n
                out.append(_Node("TotalCurrency", str(n), child.line))
        elif kl == "waitbeforestarting":
            if errors.compatibility and val.endswith("s") and _NUMBER_RE.fullmatch(val[:-1]):
                val = val[:-1]
                errors.replace(child, val, "seconds_normalized", wave)
            f = _parse_float(val, child.line, "WaitBeforeStarting", 0.0,
                             MAX_SUPPORT_SECONDS if unlimited else MAX_START_DELAY, errors, wave=wave)
            if f is not None:
                wait_before = f
                out.append(_Node("WaitBeforeStarting", _format_float(f), child.line))
        elif kl == "waitbetweenspawns":
            f = _parse_float(val, child.line, "WaitBetweenSpawns", 0.0,
                             MAX_SUPPORT_SECONDS if unlimited else MAX_WAIT_SECONDS, errors, wave=wave)
            if f is not None:
                wait_between = f
                wait_between_idx = len(out)
                out.append(_Node("WaitBetweenSpawns", _format_float(f), child.line))
        elif kl == "waitbetweenspawnsafterdeath":
            f = _parse_float(val, child.line, "WaitBetweenSpawnsAfterDeath", 0.0, MAX_WAIT_SECONDS, errors, wave=wave)
            if f is not None:
                wait_after_death = f
                wait_after_death_idx = len(out)
                out.append(_Node("WaitBetweenSpawnsAfterDeath", _format_float(f), child.line))
        elif kl == "randomspawn":
            if val not in ("0", "1"):
                errors.add(child.line, "invalid_bool", "RandomSpawn must be 0 or 1.", wave=wave, field="RandomSpawn")
                continue
            out.append(_Node("RandomSpawn", val, child.line))
        elif kl == "support":
            low = val.lower()
            if low not in ("0", "1", "limited"):
                errors.add(
                    child.line,
                    "invalid_support",
                    f"Support must be 0, 1, or Limited (got {val!r}).",
                    wave=wave,
                    field="Support",
                )
                continue
            # TF2 enables support whenever the key is present, even for "0".
            if low != "0":
                support_mode = low
                out.append(_Node("Support", _format_support(val), child.line))
        elif kl == "where":
            where_count += 1
            canon_spawn = map_profile.spawns_map.get(val.lower())
            if canon_spawn is None:
                errors.add(
                    child.line,
                    "invalid_spawn",
                    f"Where {val!r} is not a valid spawn on {map_profile.map_name}.",
                    wave=wave,
                    field="Where",
                )
                continue
            out.append(_Node("Where", canon_spawn, child.line))

    if len(spawner_nodes) == 0:
        errors.add(
            node.line,
            "missing_spawner",
            "WaveSpawn must contain a TFBot, Squad, RandomChoice, or Tank.",
            wave=wave,
            field="WaveSpawn",
        )
    elif len(spawner_nodes) > 1:
        errors.add(
            node.line,
            "multiple_spawners",
            "WaveSpawn may contain only one spawner block (TFBot, Squad, RandomChoice, or Tank).",
            wave=wave,
            field="WaveSpawn",
        )
    if has_tank and has_bot:
        errors.add(
            node.line,
            "mixed_spawners",
            "WaveSpawn cannot mix Tank and TFBot spawners.",
            wave=wave,
            field="WaveSpawn",
        )
    if has_bot and where_count == 0:
        errors.add(
            node.line,
            "missing_where",
            "Robot WaveSpawn requires at least one Where spawn location.",
            wave=wave,
            field="Where",
        )
    if total_count is None and not any(n.key.lower() == "totalcount" for n in node.value):
        errors.add(
            node.line,
            "missing_total_count",
            "WaveSpawn requires TotalCount.",
            wave=wave,
            field="TotalCount",
        )
    eff_total = total_count or 0
    eff_spawn = spawn_count if spawn_count is not None else 1

    if has_tank:
        if eff_total > MAX_TANKS_PER_WAVE:
            errors.add(
                node.line,
                "too_many_tanks",
                f"Tank WaveSpawn TotalCount ({eff_total}) exceeds the per-wave limit of {MAX_TANKS_PER_WAVE}.",
                wave=wave,
                field="TotalCount",
            )
        if eff_spawn > MAX_LIVE_TANKS:
            errors.add(
                node.line,
                "tank_spawn_count_exceeded",
                f"Tank SpawnCount ({eff_spawn}) exceeds the live tank limit of {MAX_LIVE_TANKS}.",
                wave=wave,
                field="SpawnCount",
            )
        if max_active is not None and max_active > MAX_LIVE_TANKS:
            errors.add(
                node.line,
                "tank_max_active_exceeded",
                f"Tank MaxActive ({max_active}) exceeds the live tank limit of {MAX_LIVE_TANKS}.",
                wave=wave,
                field="MaxActive",
            )

    if (errors.compatibility and has_bot and not has_tank and max_active is not None
            and spawn_count is not None and len(spawner_nodes) == 1
            and not any(child.key.lower() == "support" for child in node.value)):
        if (max_squad_size == 0 and spawn_count > max_active
                and eff_total % max_active == 0):
            errors.replace(next(n for n in out if n.key == "SpawnCount"), str(max_active),
                           "batch_size_reduced", wave)
            spawn_count = eff_spawn = max_active
        elif (spawner_nodes[0].key == "Squad" and 1 < spawn_count < max_squad_size <= MAX_INVADERS
              and eff_total >= spawn_count and eff_total % spawn_count == 0):
            # A fixed Squad always creates its entire roster. Match the batch
            # and round to whole squads without adding another full batch.
            size = max_squad_size
            rounded = max(size, eff_total // size * size)
            for entry in out:
                adjusted = {"SpawnCount": size, "TotalCount": rounded,
                            "MaxActive": max(max_active, size)}.get(entry.key)
                if adjusted is not None and str(adjusted) != entry.value:
                    errors.replace(entry, str(adjusted), "squad_count_adjusted", wave)
            spawn_count = eff_spawn = size
            max_active = max(max_active, size)
            eff_total = rounded
    if max_active is not None and spawn_count is not None and spawn_count > max_active:
        errors.add(
            node.line,
            "spawn_exceeds_max_active",
            f"SpawnCount ({spawn_count}) must not exceed MaxActive ({max_active}).",
            wave=wave,
            field="SpawnCount",
        )
    if (
        errors.compatibility
        and spawn_count == 1
        and len(spawner_nodes) == 1
        and spawner_nodes[0].key == "Squad"
        and max_active is not None
        and 1 < max_squad_size <= max_active
        and total_count is not None
        and total_count % max_squad_size == 0
        and not any(child.key.lower() == "support" for child in node.value)
    ):
        # Reserve a whole fixed squad without raising MaxActive or TotalCount.
        spawn_node = next(n for n in out if n.key == "SpawnCount")
        spawn_count = eff_spawn = max_squad_size
        spawn_node.value = str(spawn_count)
        errors.warn(
            spawn_node.line, "squad_spawn_count_adjusted",
            f"Changed SpawnCount from 1 to {spawn_count} to fit the squad. Spawn timing may change.",
            field="SpawnCount", wave=wave, requires_confirmation=True,
        )
    if max_squad_size > 0:
        if spawn_count is not None and spawn_count < max_squad_size:
            errors.add(
                node.line,
                "spawn_smaller_than_squad",
                f"SpawnCount ({spawn_count}) must be at least the Squad size ({max_squad_size}).",
                wave=wave,
                field="SpawnCount",
            )
        if max_active is not None and max_squad_size > max_active:
            errors.add(
                node.line,
                "squad_exceeds_max_active",
                f"Squad size ({max_squad_size}) exceeds MaxActive ({max_active}).",
                wave=wave,
                field="MaxActive",
            )

    if has_bot and eff_total > MAX_UNPACED_COUNT:
        # Leave headroom under the plugin's aggregate limit of 80 spawns
        # per 10 seconds. Other groups can be active at the same time.
        interval = math.ceil(max(eff_spawn, max_squad_size) / 6)
        if max_active is None or (wait_between_idx is not None and wait_after_death_idx is not None):
            errors.add(node.line, "large_group_limits",
                       "Large groups require MaxActive and at most one spawn interval.", wave=wave)
        elif max(wait_between, wait_after_death) < interval:
            if not errors.compatibility:
                errors.add(node.line, "large_group_interval",
                           f"This group requires a spawn interval of at least {interval} seconds.", wave=wave)
            elif wait_after_death_idx is not None:
                errors.replace(out[wait_after_death_idx], str(interval), "robot_pacing_adjusted", wave)
                wait_after_death = interval
            else:
                if wait_between_idx is None:
                    out.append(_Node("WaitBetweenSpawns", str(interval), node.line))
                    errors.repair(node, "robot_pacing_adjusted",
                                  f"Added a {interval} second interval between robot batches.", wave)
                else:
                    errors.replace(out[wait_between_idx], str(interval), "robot_pacing_adjusted", wave)
                wait_between = interval

    if support_mode == "1" and wait_between < MIN_SUPPORT_WAIT_SECONDS and wait_after_death < MIN_SUPPORT_WAIT_SECONDS:
        if errors.compatibility and not has_tank and max_active is not None:
            errors.repair(node, "support_wait_adjusted",
                          f"Set the support spawn interval to {MIN_SUPPORT_WAIT_SECONDS:g} second.", wave)
            min_wait_str = _format_float(MIN_SUPPORT_WAIT_SECONDS)
            if wait_between_idx is not None:
                out[wait_between_idx] = _Node("WaitBetweenSpawns", min_wait_str, out[wait_between_idx].line)
                wait_between = MIN_SUPPORT_WAIT_SECONDS
            if wait_after_death_idx is not None:
                out[wait_after_death_idx] = _Node("WaitBetweenSpawnsAfterDeath", min_wait_str, out[wait_after_death_idx].line)
                wait_after_death = MIN_SUPPORT_WAIT_SECONDS
            if wait_between_idx is None and wait_after_death_idx is None:
                out.append(_Node("WaitBetweenSpawns", min_wait_str, node.line))
                wait_between = MIN_SUPPORT_WAIT_SECONDS
        else:
            errors.add(
                node.line,
                "support_missing_wait",
                "Non-limited Support 1 WaveSpawn requires WaitBetweenSpawns >= 1 or WaitBetweenSpawnsAfterDeath >= 1.",
                wave=wave,
                field="Support",
            )

    out.extend(spawner_nodes)
    info = _WaveSpawnInfo(
        name=name,
        line=node.line,
        total_count=eff_total,
        max_active=max_active,
        spawn_count=eff_spawn,
        support_mode=support_mode,
        is_tank=has_tank,
        wait_for_all_dead=wait_dead,
        wait_for_all_spawned=wait_spawned,
        wait_between_spawns=wait_between,
        wait_between_spawns_after_death=wait_after_death,
        total_currency=total_currency,
    )
    return _Node("WaveSpawn", out, node.line), info


def _validate_wave_dependencies(
    infos: list[_WaveSpawnInfo],
    errors: _Diagnostics,
    *,
    wave: int,
) -> None:
    by_name: dict[str, list[_WaveSpawnInfo]] = {}
    for info in infos:
        if info.name is not None:
            by_name.setdefault(info.name.lower(), []).append(info)

    # Check unresolved and support-target dependencies
    edges: dict[str, set[str]] = {}
    for info in infos:
        src = info.name.lower() if info.name else None
        for dep_field, dep_name in (
            ("WaitForAllDead", info.wait_for_all_dead),
            ("WaitForAllSpawned", info.wait_for_all_spawned),
        ):
            if not dep_name:
                continue
            dep_low = dep_name.lower()
            targets = by_name.get(dep_low)
            if not targets:
                errors.add(
                    info.line,
                    "unresolved_wavespawn_dependency",
                    f"{dep_field} references unknown WaveSpawn {dep_name!r} in wave {wave}.",
                    wave=wave,
                    field=dep_field,
                )
                continue
            if any(t.support_mode == "1" for t in targets):
                errors.add(
                    info.line,
                    "dependency_on_infinite_support",
                    f"{dep_field} cannot wait on non-limited Support 1 WaveSpawn {dep_name!r}.",
                    wave=wave,
                    field=dep_field,
                )
                continue
            if src is not None:
                if src == dep_low:
                    errors.add(
                        info.line,
                        "wavespawn_cycle",
                        f"WaveSpawn {info.name!r} cannot depend on itself via {dep_field}.",
                        wave=wave,
                        field=dep_field,
                    )
                edges.setdefault(src, set()).add(dep_low)

    # Detect cycles via DFS
    color: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    reported: set[str] = set()

    def dfs(u: str) -> None:
        color[u] = 1
        for v in edges.get(u, ()):
            st = color.get(v, 0)
            if st == 1 and u not in reported:
                reported.add(u)
                target_info = by_name[u][0]
                errors.add(
                    target_info.line,
                    "wavespawn_cycle",
                    f"Circular WaveSpawn dependency involving {target_info.name!r} in wave {wave}.",
                    wave=wave,
                    field="WaitForAllDead",
                )
            elif st == 0:
                dfs(v)
        color[u] = 2

    for name_low in list(edges):
        if color.get(name_low, 0) == 0:
            dfs(name_low)


def _exceeds_live_tanks(infos: list[_WaveSpawnInfo]) -> bool:
    tanks = [i for i in infos if i.is_tank]
    if not tanks:
        return False
    by_name: dict[str, list[_WaveSpawnInfo]] = {}
    for info in infos:
        if info.name:
            by_name.setdefault(info.name.lower(), []).append(info)

    def dead_before(tank: _WaveSpawnInfo) -> set[str]:
        # Both waits inherit the prerequisites of earlier groups, including
        # robots. Only WaitForAllDead guarantees the group itself is gone.
        dead: set[str] = set()
        visited: set[str] = set()
        pending = [tank]
        while pending:
            spawn = pending.pop()
            if spawn.wait_for_all_dead:
                dead.add(spawn.wait_for_all_dead.lower())
            for name in (spawn.wait_for_all_dead, spawn.wait_for_all_spawned):
                if name and name.lower() not in visited:
                    visited.add(name.lower())
                    pending.extend(by_name.get(name.lower(), ()))
        return dead

    tank_ids = list(range(len(tanks)))
    ancestors = [dead_before(t) for t in tanks]
    # SpawnCount is the batch size. Without MaxActive, TF2 can keep every
    # batch alive at once. Unlimited support can even outlive TotalCount.
    caps = []
    for tank in tanks:
        cap = tank.max_active or TF2_DEFAULT_MAX_ACTIVE
        if tank.support_mode != "1":
            cap = min(cap, tank.total_count)
        caps.append(cap)

    def can_overlap(a: int, b: int) -> bool:
        na = tanks[a].name.lower() if tanks[a].name else None
        nb = tanks[b].name.lower() if tanks[b].name else None
        if na and na in ancestors[b]:
            return False
        if nb and nb in ancestors[a]:
            return False
        return True

    # Conservative bound: greedy/exact peak for up to 12 tank WaveSpawns
    best = 0
    if len(tanks) <= 12:
        def search(idx: int, chosen: list[int], total: int) -> None:
            nonlocal best
            if total > best:
                best = total
            if best > MAX_LIVE_TANKS or idx >= len(tank_ids):
                return
            rem = sum(caps[idx:])
            if total + rem <= best:
                return
            if all(can_overlap(idx, c) for c in chosen):
                chosen.append(idx)
                search(idx + 1, chosen, total + caps[idx])
                chosen.pop()
            search(idx + 1, chosen, total)

        search(0, [], 0)
    else:
        best = sum(caps)

    return best > MAX_LIVE_TANKS


def _pace_tanks(
    infos: list[_WaveSpawnInfo], wave_out: list[_Node], errors: _Diagnostics, wave: int,
) -> None:
    """Reduce concurrent finite, single-tank batches without deleting tanks."""
    spawns = [n for n in wave_out if n.key == "WaveSpawn"]
    groups = [(i, n) for i, n in zip(infos, spawns, strict=True) if i.is_tank]
    if any(i.support_mode != "0" or i.spawn_count != 1 for i, _ in groups):
        return
    if len(groups) <= MAX_LIVE_TANKS:
        # Give every group a slot. Distribute the rest without exceeding its
        # original capacity. Assume all groups can be alive together.
        caps = [min(i.max_active or MAX_LIVE_TANKS, i.total_count) for i, _ in groups]
        while sum(caps) > MAX_LIVE_TANKS:
            caps[caps.index(max(caps))] -= 1
        for (info, spawn), cap in zip(groups, caps, strict=True):
            if cap >= min(info.max_active or info.total_count, info.total_count):
                continue
            limit = next((n for n in spawn.value if n.key == "MaxActive"), None)
            if limit:
                errors.replace(limit, str(cap), "tank_pacing_adjusted", wave)
            else:
                spawn.value.insert(0, _Node("MaxActive", str(cap), spawn.line))
                errors.repair(spawn, "tank_pacing_adjusted",
                              f"Limited this group to {cap} live tanks. Later tanks may be delayed.", wave)
            info.max_active = cap
        return

    # Stagger one-shot groups with a common prerequisite. Never rename a
    # group targeted by another spawn or replace an existing dependency.
    referenced = {ref.lower() for info in infos
                  for ref in (info.wait_for_all_dead, info.wait_for_all_spawned) if ref}
    if (any(i.total_count != 1 or i.wait_for_all_dead or (i.name and i.name.lower() in referenced)
            for i, _ in groups)
            or len({i.wait_for_all_spawned for i, _ in groups}) != 1):
        return
    existing = {i.name.lower() for i in infos if i.name}
    names = [f"SummonTank_{i + 1}" for i in range(len(groups) - MAX_LIVE_TANKS)]
    if any(name.lower() in existing for name in names):
        return
    for index, name in enumerate(names):
        previous, first = groups[index]
        later, second = groups[index + MAX_LIVE_TANKS]
        previous.name = later.wait_for_all_dead = name
        label = next((n for n in first.value if n.key == "Name"), None)
        if label:
            errors.replace(label, name, "tank_group_named", wave)
        else:
            first.value.insert(0, _Node("Name", name, first.line))
        second.value.insert(0, _Node("WaitForAllDead", name, second.line))
        errors.repair(second, "tank_pacing_adjusted",
                      f"Delayed this tank until the tank on line {first.line} dies.", wave)


def _check_live_tank_bound(
    infos: list[_WaveSpawnInfo], wave_out: list[_Node], errors: _Diagnostics, *, wave: int,
) -> None:
    if not _exceeds_live_tanks(infos):
        return
    if errors.compatibility and not errors:
        _pace_tanks(infos, wave_out, errors, wave)
        _validate_wave_dependencies(infos, errors, wave=wave)
    if _exceeds_live_tanks(infos):
        errors.add(
            next(i.line for i in infos if i.is_tank),
            "live_tank_limit_exceeded",
            (
                f"Wave {wave} may exceed the limit of {MAX_LIVE_TANKS} concurrent tanks. "
                "Serialize tank groups with WaitForAllDead."
            ),
            wave=wave,
            field="Tank",
        )


def _validate_mission_block(
    node: _Node,
    catalog: _Catalog,
    map_profile: _MapProfile,
    all_templates: dict[str, tuple[_Node, bool]],
    errors: _Diagnostics,
    *,
    wave_count: int,
) -> _Node | None:
    assert isinstance(node.value, list)
    _validate_structure_keys(
        node.value,
        context="Mission",
        scalar_single=MISSION_SCALAR_SINGLE,
        scalar_multi=MISSION_SCALAR_MULTI,
        block_single={},
        block_multi=MISSION_BLOCK_MULTI,
        errors=errors,
    )
    out: list[_Node] = []
    has_obj = False
    has_where = False
    has_bot = False
    begin_wave: int | None = None
    run_waves: int | None = None
    for child in node.value:
        kl = child.key.lower()
        if child.is_block and kl == "tfbot":
            has_bot = True
            assert isinstance(child.value, list)
            canon_local = _validate_tfbot_fields(
                child.value,
                catalog,
                map_profile,
                errors,
                check_required_class=True,
            )
            expanded, all_trusted = _resolve_template_expansion(
                child.value,
                all_templates,
                errors,
                line=child.line,
                wave=None,
            )
            if not errors.check_expansion(expanded, child.line):
                return None
            _validate_tfbot_fields(
                expanded,
                catalog,
                map_profile,
                errors,
                expanded=True,
                from_trusted_base=all_trusted,
                check_required_class=True,
            )
            out.append(_Node("TFBot", canon_local, child.line))
            continue
        val = str(child.value)
        if kl == "objective":
            has_obj = True
            canon = catalog.mission_objectives_map.get(val.lower())
            if canon is None:
                errors.add(
                    child.line,
                    "invalid_objective",
                    f"Unknown Mission Objective {val!r}.",
                    field="Objective",
                )
                continue
            out.append(_Node("Objective", canon, child.line))
        elif kl == "initialcooldown":
            f = _parse_float(val, child.line, "InitialCooldown", 0.0, MAX_MISSION_COOLDOWN_SECONDS, errors)
            if f is not None:
                out.append(_Node("InitialCooldown", _format_float(f), child.line))
        elif kl == "cooldowntime":
            if errors.compatibility and _NUMBER_RE.fullmatch(val) and 1 <= float(val) < 5:
                val = "5"
                errors.replace(child, val, "mission_cooldown_adjusted", None)
            f = _parse_float(val, child.line, "CooldownTime", 5.0, MAX_MISSION_COOLDOWN_SECONDS, errors)
            if f is not None:
                out.append(_Node("CooldownTime", _format_float(f), child.line))
        elif kl == "beginatwave":
            last_start = min(MAX_WAVES, wave_count + 1) if errors.compatibility else wave_count
            n = _parse_int(val, child.line, "BeginAtWave", 1, max(1, last_start), errors)
            if n is not None:
                begin_wave = n
                out.append(_Node("BeginAtWave", str(n), child.line))
        elif kl == "runforthismanywaves":
            n = _parse_int(val, child.line, "RunForThisManyWaves", 1, MAX_WAVES, errors)
            if n is not None:
                run_waves = n
                out.append(_Node("RunForThisManyWaves", str(n), child.line))
        elif kl == "desiredcount":
            n = _parse_int(val, child.line, "DesiredCount", 1, MAX_INVADERS, errors)
            if n is not None:
                out.append(_Node("DesiredCount", str(n), child.line))
        elif kl == "where":
            has_where = True
            canon_spawn = map_profile.spawns_map.get(val.lower())
            if (not canon_spawn and errors.compatibility and val.lower() == "spawnbot_mission_sentry_buster"
                    and map_profile.map_name == "mvm_mannworks"):
                canon_spawn = map_profile.spawns_map.get("spawnbot")
                if canon_spawn:
                    errors.replace(child, canon_spawn, "mission_spawn_replaced", None)
            if canon_spawn is None:
                errors.add(
                    child.line,
                    "invalid_spawn",
                    f"Mission Where {val!r} is not a valid spawn on {map_profile.map_name}.",
                    field="Where",
                )
                continue
            out.append(_Node("Where", canon_spawn, child.line))
    if not has_obj:
        errors.add(node.line, "missing_objective", "Mission block requires Objective.", field="Objective")
    if not has_where and errors.compatibility:
        objective = next((n.value for n in out if n.key == "Objective"), None)
        proposed = {"Spy": "spawnbot_mission_spy", "Sniper": "spawnbot_mission_sniper"}.get(objective)
        if proposed and proposed in map_profile.spawns_map:
            out.insert(0, _Node("Where", map_profile.spawns_map[proposed], node.line))
            errors.repair(node, "mission_spawn_added", f"Selected the map's {objective} spawn {proposed!r}.", None)
            has_where = True
    if not has_where:
        errors.add(node.line, "missing_where", "Mission block requires at least one Where spawn.", field="Where")
    if not has_bot:
        errors.add(node.line, "missing_tfbot", "Mission block requires a TFBot.", field="TFBot")
    # Validate the entire block, including expansion, before considering omission.
    if begin_wave is not None and begin_wave > wave_count:
        start = next(n for n in out if n.key == "BeginAtWave")
        if errors.compatibility and begin_wave == wave_count + 1 and run_waves == 1:
            errors.warn(
                start.line, "inactive_mission_removed",
                f"Omitted a one-wave Mission starting at wave {begin_wave}. The last wave is {wave_count}.",
                field="BeginAtWave",
            )
            return None
        errors.add(
            start.line, "out_of_range",
            f"BeginAtWave must be between 1 and {wave_count} (got {begin_wave}).",
            field="BeginAtWave",
        )
    return _Node("Mission", out, node.line)


def _needs_quoting(value: str) -> bool:
    if not value:
        return True
    return any(ch in value for ch in (" ", "\t", "{", "}", '"', "/", "#"))


def _quote(value: str) -> str:
    return f'"{value}"'


def _serialize_nodes(nodes: list[_Node], indent: int = 0) -> list[str]:
    pad = "\t" * indent
    lines: list[str] = []
    for node in nodes:
        key_text = _quote(node.key) if _needs_quoting(node.key) else node.key
        if node.is_block:
            assert isinstance(node.value, list)
            lines.append(f"{pad}{key_text}")
            lines.append(f"{pad}{{")
            lines.extend(_serialize_nodes(node.value, indent + 1))
            lines.append(f"{pad}}}")
        else:
            val = str(node.value)
            # Always quote values to eliminate ambiguity when TF2 reads KeyValues.
            lines.append(f"{pad}{key_text} {_quote(val)}")
    return lines


def _serialize_canonical(bases: list[str], root: _Node) -> str:
    out: list[str] = []
    for b in bases:
        out.append(f"#base {b}")
    if bases:
        out.append("")
    out.extend(_serialize_nodes([root], indent=0))
    return "\n".join(out) + "\n"


def _import_templates(
    root: _Node,
    bases: list[tuple[str, int]],
    library: tuple[str, bytes],
    errors: _Diagnostics,
) -> None:
    """Resolve a single explicit companion in memory. Never open an uploaded name."""
    name, raw = library
    reference = next((b for b in bases if b[0] == name.lower()), None)
    if reference is None:
        errors.add(1, "unused_library", f"The mission does not reference {name!r}.", field="#base")
        return
    bases.remove(reference)
    text = _check_text_hygiene(raw, errors)
    if text is None:
        return
    _, roots = _parse_tokens(_tokenize(text, errors), errors, allow_base=False)
    if (len(roots) != 1 or roots[0].key.lower() not in ("waveschedule", "population")
            or len(roots[0].value) != 1 or roots[0].value[0].key.lower() != "templates"
            or not roots[0].value[0].is_block):
        errors.add(1, "invalid_library", "A template file must contain only WaveSchedule { Templates { … } }.")
        return
    if _count_nodes([root, *roots]) > MAX_PARSED_NODES:
        errors.add(1, "too_many_nodes", "Mission and template file exceed the combined node limit.")
        return
    templates = roots[0].value[0]
    local = next((n for n in root.value if n.is_block and n.key.lower() == "templates"), None)
    if len(templates.value) + (len(local.value) if local else 0) > MAX_TEMPLATES:
        errors.add(templates.line, "too_many_templates", "Too many templates across both files.")
        return
    reserved = {key for base, _ in bases for key in _load_trusted_bases()[base]}
    if local:
        reserved.update(n.key.lower() for n in local.value)
    definitions = {}
    for node in templates.value:
        key = node.key.lower()
        if not node.is_block or not _SAFE_TEMPLATE_NAME_RE.fullmatch(node.key):
            errors.add(node.line, "invalid_template_name", f"Invalid template in {name}: {node.key!r}.")
            return
        if key in reserved or key in definitions:
            errors.add(node.line, "duplicate_template", f"Template {node.key!r} in {name} conflicts with another definition.")
            return
        definitions[key] = node

    # Copy only reachable definitions. They receive the same untrusted schema,
    # inheritance, cycle and expansion checks as the mission's own templates.
    pending = [root]
    needed: set[str] = set()
    while pending:
        node = pending.pop()
        if node.is_block:
            pending.extend(node.value)
        elif node.key.lower() == "template":
            key = node.value.lower()
            if key in definitions and key not in needed:
                needed.add(key)
                pending.append(definitions[key])
    if not needed:
        errors.add(reference[1], "unused_library", f"No templates from {name!r} are referenced.", field="#base")
        return
    imported = [node for key, node in definitions.items() if key in needed]
    if local:
        local.value.extend(imported)
    else:
        root.value.insert(0, _Node("Templates", imported, templates.line))
    errors.warn(reference[1], "templates_imported",
                f"Imported {len(imported)} templates from {name}. Template line numbers refer to their source file.",
                field="#base", requires_confirmation=True)


def validate_popfile(
    raw_bytes: bytes, map_name: str, *, library: tuple[str, bytes] | None = None,
) -> PopfileValidationResult:
    """Validate an uploaded raw .pop file against a target official MvM map."""
    result = _validate_popfile(raw_bytes, map_name, compatibility=True, library=library)
    if not result.ok:
        return result

    # Only store output accepted unchanged with all compatibility fixes disabled.
    assert result.canonical_bytes is not None
    strict = _validate_popfile(result.canonical_bytes, map_name, compatibility=False)
    if not strict.ok or strict.canonical_bytes != result.canonical_bytes:
        return PopfileValidationResult(
            ok=False,
            errors=[PopfileError(
                1, None, "file", "canonical_validation_failed",
                "The canonical mission did not pass strict revalidation.",
            )],
            warnings=result.warnings,
        )
    return result


def _validate_popfile(
    raw_bytes: bytes, map_name: str, *, compatibility: bool, library: tuple[str, bytes] | None = None,
) -> PopfileValidationResult:
    errors = _Diagnostics(compatibility=compatibility)
    profiles = _load_map_profiles()
    map_key = (map_name or "").strip().lower()
    map_profile = profiles.get(map_key)
    if map_profile is None:
        errors.add(
            1,
            "unsupported_map",
            f"Custom MvM missions are not enabled for map {map_name!r}.",
            field="map",
        )
        return PopfileValidationResult(ok=False, errors=errors.items)

    if library is not None:
        name, raw = library
        if not compatibility or not _LIBRARY_NAME.fullmatch(name) or name.lower() in ALLOWED_BASES_SET:
            errors.add(1, "invalid_library_name", "Supply a non-stock .pop filename without a path.", field="#base")
        if len(raw_bytes) + len(raw) > MAX_UPLOAD_BYTES:
            errors.add(1, "file_too_large", "Mission and template file exceed the combined upload limit.")
        if errors:
            return PopfileValidationResult(ok=False, errors=errors.items)
    text = _check_text_hygiene(raw_bytes, errors)
    if text is None:
        return PopfileValidationResult(ok=False, errors=errors.items)

    try:
        tokens = _tokenize(text, errors, allow_internal=False)
        bases_with_lines, roots = _parse_tokens(
            tokens, errors, library_name=library[0].lower() if library else None,
        )
        if library and len(roots) == 1:
            _import_templates(roots[0], bases_with_lines, library, errors)
            if errors:
                return PopfileValidationResult(ok=False, errors=errors.items)
    except _ParseAbort:
        return PopfileValidationResult(ok=False, errors=errors.items)

    if not roots:
        errors.add(1, "missing_waveschedule", "Popfile must contain a WaveSchedule root block.")
        return PopfileValidationResult(ok=False, errors=errors.items)
    if len(roots) > 1:
        errors.add(
            roots[1].line,
            "extra_root",
            f"Popfile must have exactly one WaveSchedule root block (found extra {roots[1].key!r}).",
        )
        return PopfileValidationResult(ok=False, errors=errors.items)
    root = roots[0]
    if compatibility and root.key.lower() == "population":
        errors.warn(
            root.line, "population_root_normalized",
            "Changed the population root to WaveSchedule.", field="WaveSchedule",
        )
    elif root.key.lower() != "waveschedule":
        errors.add(
            root.line,
            "invalid_root",
            f"Root block must be WaveSchedule (found {root.key!r}).",
        )
        return PopfileValidationResult(ok=False, errors=errors.items)
    assert isinstance(root.value, list)

    catalog = _load_catalog()
    trusted_bases = _load_trusted_bases()
    all_templates: dict[str, tuple[_Node, bool]] = {}
    canonical_bases: list[str] = []
    for base_name, _ in bases_with_lines:
        canonical_bases.append(base_name)
        for tkey, tnode in trusted_bases[base_name].items():
            # Preserve exact trusted definition; later bases override like TF2.
            all_templates[tkey] = (tnode, True)

    _validate_structure_keys(
        root.value,
        context="WaveSchedule",
        scalar_single=WAVESCHEDULE_SCALAR_SINGLE,
        scalar_multi={},
        block_single=WAVESCHEDULE_BLOCK_SINGLE,
        block_multi=WAVESCHEDULE_BLOCK_MULTI,
        errors=errors,
    )

    # First pass: collect in-file Templates so waves/missions can reference them
    in_file_templates_node: _Node | None = None
    wave_nodes: list[_Node] = []
    mission_nodes: list[_Node] = []
    ws_out_header: list[_Node] = []
    starting_currency = 0

    for child in root.value:
        kl = child.key.lower()
        if child.is_block:
            if kl == "templates":
                in_file_templates_node = child
            elif kl == "wave":
                wave_nodes.append(child)
            elif kl == "mission":
                mission_nodes.append(child)
            continue
        val = str(child.value)
        if kl == "startingcurrency":
            n = _parse_int(val, child.line, "StartingCurrency", 0, MAX_CURRENCY, errors)
            if n is not None:
                starting_currency = n
                ws_out_header.append(_Node("StartingCurrency", str(n), child.line))
        elif kl == "respawnwavetime":
            if compatibility and val == "-1":
                errors.repair(child, "respawn_default", "Used the map's default respawn time.", None)
                continue
            f = _parse_float(val, child.line, "RespawnWaveTime", 0.0, MAX_RESPAWN_WAVE_TIME, errors)
            if f is not None:
                ws_out_header.append(_Node("RespawnWaveTime", _format_float(f), child.line))
        elif kl == "fixedrespawnwavetime":
            low = val.lower()
            if low in ("0", "1"):
                norm_val = low
            elif low == "yes":
                norm_val = "1"
            elif low == "no":
                norm_val = "0"
            else:
                errors.add(child.line, "invalid_bool", "FixedRespawnWaveTime must be 0, 1, yes, or no.", field="FixedRespawnWaveTime")
                continue
            ws_out_header.append(_Node("FixedRespawnWaveTime", norm_val, child.line))
        elif kl == "canbotsattackwhileinspawnroom":
            low = val.lower()
            if low not in ("no", "yes"):
                errors.add(
                    child.line,
                    "invalid_yes_no",
                    "CanBotsAttackWhileInSpawnRoom must be 'no' or 'yes'.",
                    field="CanBotsAttackWhileInSpawnRoom",
                )
                continue
            ws_out_header.append(_Node("CanBotsAttackWhileInSpawnRoom", low, child.line))
        elif kl == "eventpopfile":
            if val.lower() != "halloween":
                errors.add(
                    child.line,
                    "invalid_event_popfile",
                    f"Unsupported EventPopfile value {val!r} (only 'Halloween' is allowed).",
                    field="EventPopfile",
                )
                continue
            ws_out_header.append(_Node("EventPopfile", "Halloween", child.line))
        elif kl == "advanced":
            # TF2 treats Advanced as a presence flag.
            if compatibility and val == "3":
                errors.warn(
                    child.line, "advanced_normalized",
                    "Changed Advanced from 3 to 1.", field="Advanced",
                )
                val = "1"
            if val not in ("0", "1"):
                errors.add(child.line, "invalid_bool", "Advanced must be 0 or 1.", field="Advanced")
                continue
            ws_out_header.append(_Node("Advanced", val, child.line))
        elif kl == "addsentrybusterwhendamagedealtexceeds":
            n = _parse_int(val, child.line, "AddSentryBusterWhenDamageDealtExceeds", 0, MAX_SENTRY_BUSTER_DAMAGE, errors)
            if n is not None:
                ws_out_header.append(_Node("AddSentryBusterWhenDamageDealtExceeds", str(n), child.line))
        elif kl == "addsentrybusterwhenkillcountexceeds":
            n = _parse_int(val, child.line, "AddSentryBusterWhenKillCountExceeds", 0, MAX_SENTRY_BUSTER_KILLS, errors)
            if n is not None:
                ws_out_header.append(_Node("AddSentryBusterWhenKillCountExceeds", str(n), child.line))

    if len(wave_nodes) == 0:
        errors.add(root.line, "no_waves", "WaveSchedule must contain at least one Wave block.")
    elif len(wave_nodes) > MAX_WAVES:
        errors.add(
            wave_nodes[MAX_WAVES].line,
            "too_many_waves",
            f"Popfile exceeds the limit of {MAX_WAVES} waves.",
        )
    if len(mission_nodes) > MAX_MISSIONS:
        errors.add(
            mission_nodes[MAX_MISSIONS].line,
            "too_many_missions",
            f"Popfile exceeds the limit of {MAX_MISSIONS} Mission blocks.",
        )

    # Register & validate in-file templates
    canon_templates_node: _Node | None = None
    if in_file_templates_node is not None and isinstance(in_file_templates_node.value, list):
        if len(in_file_templates_node.value) > MAX_TEMPLATES:
            errors.add(
                in_file_templates_node.line,
                "too_many_templates",
                f"Templates block exceeds the limit of {MAX_TEMPLATES} definitions.",
            )
        seen_in_file: dict[str, int] = {}
        tmpl_out_list: list[_Node] = []
        for tnode in in_file_templates_node.value:
            if not tnode.is_block:
                errors.add(
                    tnode.line,
                    "expected_block",
                    f"Template entry {tnode.key!r} must be a block.",
                    field=tnode.key,
                )
                continue
            if not _SAFE_TEMPLATE_NAME_RE.fullmatch(tnode.key):
                errors.add(
                    tnode.line,
                    "invalid_template_name",
                    f"Invalid template name {tnode.key!r}.",
                    field=tnode.key,
                )
                continue
            tlow = tnode.key.lower()
            if tlow in seen_in_file:
                errors.add(
                    tnode.line,
                    "duplicate_template",
                    f"Duplicate template {tnode.key!r} (first at line {seen_in_file[tlow]}).",
                    field=tnode.key,
                )
                continue
            seen_in_file[tlow] = tnode.line
            all_templates[tlow] = (tnode, False)
        # Normalize all source definitions before a forward reference can
        # expand one. Never mutate the cached stock definitions.
        if compatibility:
            for tnode in in_file_templates_node.value:
                if tnode.is_block:
                    prepare_bot(tnode.value, catalog, errors, None)
        # Validate each in-file template both raw and expanded
        for tnode in in_file_templates_node.value:
            if not tnode.is_block or not _SAFE_TEMPLATE_NAME_RE.fullmatch(tnode.key):
                continue
            if seen_in_file.get(tnode.key.lower()) != tnode.line:
                continue
            assert isinstance(tnode.value, list)
            canon_body = _validate_tfbot_fields(
                tnode.value,
                catalog,
                map_profile,
                errors,
                check_required_class=False,
            )
            expanded_body, _ = _resolve_template_expansion(
                tnode.value,
                all_templates,
                errors,
                line=tnode.line,
                wave=None,
                stack=(tnode.key.lower(),),
            )
            if not errors.check_expansion(expanded_body, tnode.line):
                return PopfileValidationResult(ok=False, errors=errors.items, warnings=errors.warnings)
            _validate_tfbot_fields(
                expanded_body,
                catalog,
                map_profile,
                errors,
                expanded=True,
                check_required_class=False,
            )
            tmpl_out_list.append(_Node(tnode.key, canon_body, tnode.line))
        canon_templates_node = _Node("Templates", tmpl_out_list, in_file_templates_node.line)

    wave_count = len(wave_nodes)

    # Validate Missions
    canon_missions: list[_Node] = []
    for mnode in mission_nodes[:MAX_MISSIONS]:
        res = _validate_mission_block(
            mnode,
            catalog,
            map_profile,
            all_templates,
            errors,
            wave_count=wave_count,
        )
        if res is not None:
            canon_missions.append(res)

    # Validate Waves
    canon_waves: list[_Node] = []
    total_wavespawns = 0
    total_tanks = 0
    total_currency = starting_currency
    for w_idx, wnode in enumerate(wave_nodes[:MAX_WAVES], start=1):
        assert isinstance(wnode.value, list)
        _validate_structure_keys(
            wnode.value,
            context=f"Wave {w_idx}",
            scalar_single=WAVE_SCALAR_SINGLE,
            scalar_multi={},
            block_single=WAVE_BLOCK_SINGLE,
            block_multi=WAVE_BLOCK_MULTI,
            errors=errors,
            wave=w_idx,
        )
        wave_out: list[_Node] = []
        ws_infos: list[_WaveSpawnInfo] = []
        # Forward references and repeated names are valid.
        wave_spawn_names = {
            str(name.value).lower()
            for group in wnode.value
            if group.key.lower() == "wavespawn" and isinstance(group.value, list)
            for name in group.value
            if name.key.lower() == "name" and not name.is_block
        }
        ws_in_wave = 0
        wave_total_count = 0
        wave_tank_count = 0
        wave_currency = 0

        for child in wnode.value:
            kl = child.key.lower()
            if child.is_block:
                if kl in ("initwaveoutput", "startwaveoutput", "doneoutput"):
                    res = _validate_output_block(child, map_profile, errors, wave=w_idx)
                    if res is not None:
                        wave_out.append(res)
                elif kl == "wavespawn":
                    ws_in_wave += 1
                    total_wavespawns += 1
                    if ws_in_wave > MAX_WAVESPAWNS_PER_WAVE:
                        errors.add(
                            child.line,
                            "too_many_wavespawns_in_wave",
                            f"Wave {w_idx} exceeds {MAX_WAVESPAWNS_PER_WAVE} WaveSpawn blocks.",
                            wave=w_idx,
                        )
                        continue
                    if total_wavespawns > MAX_WAVESPAWNS_PER_FILE:
                        errors.add(
                            child.line,
                            "too_many_wavespawns",
                            f"Popfile exceeds {MAX_WAVESPAWNS_PER_FILE} total WaveSpawn blocks.",
                            wave=w_idx,
                        )
                        continue
                    res, info = _validate_wavespawn_block(
                        child,
                        catalog,
                        map_profile,
                        all_templates,
                        errors,
                        wave=w_idx,
                        wave_spawn_names=wave_spawn_names,
                    )
                    ws_infos.append(info)
                    wave_total_count += info.total_count
                    wave_currency += info.total_currency
                    if info.is_tank:
                        wave_tank_count += info.total_count
                        total_tanks += info.total_count
                    if res is not None:
                        wave_out.append(res)
                continue

            val = str(child.value)
            if kl == "waitwhendone":
                f = _parse_float(val, child.line, "WaitWhenDone", 0.0, MAX_WAIT_WHEN_DONE, errors, wave=w_idx)
                if f is not None:
                    wave_out.append(_Node("WaitWhenDone", _format_float(f), child.line))
            elif kl == "checkpoint":
                low = val.lower()
                if low not in ("yes", "no"):
                    errors.add(child.line, "invalid_yes_no", "Checkpoint must be 'yes' or 'no'.", wave=w_idx, field="Checkpoint")
                    continue
                wave_out.append(_Node("Checkpoint", low, child.line))
            elif kl == "sound":
                if compatibility and val.lower() == "halloween_boss_summoned_fx":
                    errors.repair(child, "warning_sound_removed", f"Omitted unsupported Wave Sound {val!r}.", w_idx)
                    continue
                if val.lower() not in ALLOWED_SOUNDS or not _SAFE_SOUND_RE.fullmatch(val):
                    errors.add(
                        child.line,
                        "invalid_sound",
                        f"Wave Sound {val!r} is not in the approved sound list.",
                        wave=w_idx,
                        field="Sound",
                    )
                    continue
                wave_out.append(_Node("Sound", val, child.line))
            elif kl == "description":
                if not _SAFE_DESC_ASCII_RE.fullmatch(val):
                    errors.add(
                        child.line,
                        "invalid_description",
                        f"Wave Description must be 1-{MAX_DESCRIPTION_LEN} printable ASCII characters.",
                        wave=w_idx,
                        field="Description",
                    )
                    continue
                wave_out.append(_Node("Description", val, child.line))

        if not ws_infos:
            errors.add(wnode.line, "empty_wave", f"Wave {w_idx} must contain at least one WaveSpawn.", wave=w_idx)
        elif not any(info.support_mode == "0" for info in ws_infos):
            errors.add(
                wnode.line,
                "endless_wave",
                f"Wave {w_idx} must contain at least one finite non-support WaveSpawn objective.",
                wave=w_idx,
            )
        if wave_total_count > MAX_TOTAL_COUNT_PER_WAVE:
            errors.add(
                wnode.line,
                "wave_total_count_exceeded",
                f"Wave {w_idx} declared total ({wave_total_count}) exceeds {MAX_TOTAL_COUNT_PER_WAVE}.",
                wave=w_idx,
            )
        if wave_tank_count > MAX_TANKS_PER_WAVE:
            errors.add(
                wnode.line,
                "too_many_tanks",
                f"Wave {w_idx} declares {wave_tank_count} tanks, exceeding the limit of {MAX_TANKS_PER_WAVE}.",
                wave=w_idx,
            )
        if wave_currency > MAX_CURRENCY:
            errors.add(
                wnode.line,
                "wave_currency_exceeded",
                f"Wave {w_idx} total currency ({wave_currency}) exceeds {MAX_CURRENCY}.",
                wave=w_idx,
            )
        total_currency += wave_currency
        _validate_wave_dependencies(ws_infos, errors, wave=w_idx)
        _check_live_tank_bound(ws_infos, wave_out, errors, wave=w_idx)
        canon_waves.append(_Node("Wave", wave_out, wnode.line))

    if errors:
        return PopfileValidationResult(ok=False, errors=errors.items, warnings=errors.warnings)

    ws_children: list[_Node] = list(ws_out_header)
    if canon_templates_node is not None:
        ws_children.append(canon_templates_node)
    ws_children.extend(canon_missions)
    ws_children.extend(canon_waves)
    canon_root = _Node("WaveSchedule", ws_children, 1)
    canon_text = _serialize_canonical(canonical_bases, canon_root)
    canon_bytes = canon_text.encode("utf-8")
    if len(canon_bytes) > MAX_UPLOAD_BYTES:
        errors.add(
            1,
            "canonical_too_large",
            f"Canonical popfile exceeds {MAX_UPLOAD_BYTES} bytes.",
        )
        return PopfileValidationResult(ok=False, errors=errors.items, warnings=errors.warnings)

    summary = PopfileSummary(
        map_name=map_profile.map_name,
        wave_count=len(canon_waves),
        wavespawn_count=total_wavespawns,
        tank_count=total_tanks,
        starting_currency=starting_currency,
        total_currency=total_currency,
        size_bytes=len(canon_bytes),
        sha256=hashlib.sha256(canon_bytes).hexdigest(),
    )
    return PopfileValidationResult(
        ok=True,
        errors=[],
        canonical_text=canon_text,
        canonical_bytes=canon_bytes,
        summary=summary,
        warnings=errors.warnings,
    )
