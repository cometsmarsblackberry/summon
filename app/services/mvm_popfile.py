"""Parser, compatibility pass and canonical serializer for vanilla TF2 MvM .pop files.

Missions run on servers made for one reservation, so odd gameplay values are the
author's business. The rules follow what TF2 itself does with a popfile:
- What TF2 reads or safely skips is kept, including unknown items and attributes.
- What TF2 drops, or what would leave a wave stuck, is repaired with a warning.
- What reaches beyond the mission is refused: script and console inputs, #include,
  and #base files that are neither stock nor uploaded with the mission.
- Template cycles, which crash TF2, and input large enough to occupy the web
  service are refused.
Serialized output must pass a second validation unchanged with repairs disabled.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.services.mvm_popfile_compat import (
    ATTRIBUTE_ALIASES, ATTRIBUTE_MAXIMUMS, CLASS_ICON_ALIASES, item_alias,
)


DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "mvm"

ALLOWED_BASES = ("robot_standard.pop", "robot_giant.pop", "robot_gatebot.pop")
ALLOWED_BASES_SET = frozenset(ALLOWED_BASES)

MAX_UPLOAD_BYTES = 1024 * 1024  # Keep in sync with the plugin's MVM_MAX_POPFILE_BYTES.
MAX_LIBRARIES = 8
MAX_DEPTH = 16
MAX_PARSED_NODES = 60_000
MAX_EXPANDED_NODES = 400_000
MAX_TOKEN_LEN = 1024
MAX_PARAM_LEN = 64 * 1024  # Scripts. They are removed, but should not hide other problems.
_LIBRARY_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}\.pop", re.ASCII | re.I)
MAX_WAVES = 256
MAX_TEMPLATE_DEPTH = 16
MAX_ITEMS_PER_BOT = 64
MAX_ATTRIBUTES_PER_BLOCK = 128
MAX_ERRORS = 100
MAX_WARNINGS = 100

MAX_INVADERS = 22  # The plugin locks tf_mvm_max_invaders to this.
MAX_TOTAL_COUNT = 100_000  # TF2 loops over the count of squads while loading.
MAX_LIVE_TANKS = 32
TF2_DEFAULT_MAX_ACTIVE = 999
MAX_CURRENCY = 30_000  # TF2 caps a player's credits here.
MAX_GROUP_CURRENCY = 1_000_000
MAX_HEALTH = 1_000_000_000
MAX_TANK_SPEED = 20_000.0
MAX_SECONDS = 1_000_000.0
MAX_WAVE_RUN = 99_999  # TF2's own default for RunForThisManyWaves.
MAX_RESPAWN_WAVE_TIME = 600.0
MAX_SENTRY_BUSTER_THRESHOLD = 1_000_000_000
MAX_VISION_RANGE = 1_000_000.0
MIN_SCALE = 0.05
MAX_SCALE = 10.0
MAX_FORMATION_SIZE = 10_000.0
# Larger values overflow the 32-bit floats TF2 stores them in.
MAX_ATTRIBUTE_VALUE = 1e30
MAX_NAME_LEN = 64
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

_NUMBER_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?")
# KeyValues reads these spellings as floats, and TF2 does not expect them.
_NON_FINITE_RE = re.compile(r"[+-]?(?:nan(?:\(.*\))?|inf(?:inity)?)", re.I)
_CONDITIONAL_RE = re.compile(r"\[!?\$[A-Za-z0-9_]+\]")
_ESCAPED_QUOTES_RE = re.compile(r'\\"([^"\\\n]*)\\"')
_PLAIN_KEY_RE = re.compile(r"[A-Za-z0-9_.]+")
_TOKEN_RE = re.compile(
    r'(?P<space>[ \t\r\n]+)|(?P<comment>//[^\n]*)|(?P<brace>[{}])|"(?P<string>[^"]*)"'
    r'|(?P<bare>(?:(?!//)[^ \t\r\n{}"])+)|(?P<quote>")'
)

# Where also accepts places relative to the bomb.
_RELATIVE_LOCATIONS = {"ahead": "Ahead", "behind": "Behind", "anywhere": "Anywhere"}

_CLASS_NAMES = ("Scout", "Sniper", "Soldier", "Demoman", "Medic", "Heavy", "Pyro", "Spy", "Engineer")

UNSUPPORTED_FEATURES = frozenset({
    "isendless",  # The plugin needs a wave count to follow a mission.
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
WAVESPAWN_SCALAR_SINGLE.update(_WARNING_SOUNDS)
WAVESPAWN_SCALAR_MULTI = {
    "where": "Where",
}
WAVESPAWN_BLOCK_SINGLE = {
    "startwaveoutput": "StartWaveOutput",
    "doneoutput": "DoneOutput",
    "firstspawnoutput": "FirstSpawnOutput",
    "lastspawnoutput": "LastSpawnOutput",
}
SPAWNER_BLOCKS = {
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
TFBOT_BLOCK_MULTI = {
    "itemattributes": "ItemAttributes",
    "characterattributes": "CharacterAttributes",
    "eventchangeattributes": "EventChangeAttributes",
}
_EVENT_FIELDS = frozenset({
    "skill", "weaponrestrictions", "behaviormodifiers", "maxvisionrange", "item", "attributes", "tag",
    "itemattributes", "characterattributes",
})
EVENT_SCALAR_SINGLE = {k: v for k, v in TFBOT_SCALAR_SINGLE.items() if k in _EVENT_FIELDS}
EVENT_SCALAR_MULTI = {k: v for k, v in TFBOT_SCALAR_MULTI.items() if k in _EVENT_FIELDS}
EVENT_BLOCK_MULTI = {k: v for k, v in TFBOT_BLOCK_MULTI.items() if k in _EVENT_FIELDS}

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
    "shouldpreservesquad": "ShouldPreserveSquad",
}
OUTPUT_SCALAR_SINGLE = {
    "target": "Target",
    "action": "Action",
    "param": "Param",
    "delay": "Delay",
}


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
    # Names of #base files the mission needs and the upload did not include.
    missing_templates: list[str] = field(default_factory=list)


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
        self.missing_templates: list[str] = []
        self.compatibility = compatibility
        self.expanded_nodes = 0
        self.source = ""  # The template file being read, for messages about its lines.
        self._reported: set[tuple[str, str, str]] = set()

    def tolerate(
        self,
        line: int,
        code: str,
        message: str,
        *,
        field: str,
        wave: int | None = None,
        confirm: bool = True,
    ) -> None:
        """Report input the caller drops or changes. Canonical text never needs it.

        Ask for confirmation unless TF2 would do the same with the original, the
        change is only visible on the HUD, or it names the map's own wave relay.
        """
        if not self.compatibility:
            self.add(line, code, message, wave=wave, field=field)
        elif (code, field, message) not in self._reported:
            self._reported.add((code, field, message))
            self.warn(line, code, message, field=field, wave=wave, requires_confirmation=confirm)

    def note(self, line: int, code: str, message: str, *, field: str, wave: int | None = None) -> None:
        """Mention something kept as uploaded."""
        if self.compatibility:
            self.tolerate(line, code, message, field=field, wave=wave, confirm=False)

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
        if self.source:
            message = f"{self.source}: {message}"
        # Keep warning volume independent of the error budget.
        if len(self.warnings) < MAX_WARNINGS:
            self.warnings.append(
                PopfileWarning(line, wave, field, code, message, requires_confirmation)
            )
            return
        last = self.warnings[-1]
        if last.code != "warnings_truncated" or requires_confirmation > last.requires_confirmation:
            self.warnings[-1] = PopfileWarning(
                last.line, None, None, "warnings_truncated", "Additional compatibility changes are not shown.",
                requires_confirmation=last.requires_confirmation or requires_confirmation,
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
        if self.source:
            message = f"{self.source}: {message}"
        error = PopfileError(line=max(1, int(line)), wave=wave, field=field, code=code, message=message)
        if len(self.items) < MAX_ERRORS and error not in self.items:
            self.items.append(error)

    def __bool__(self) -> bool:
        return bool(self.items)


@dataclass(frozen=True)
class _Catalog:
    items_map: dict[str, str]
    attrs_map: dict[str, str]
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
    return _Catalog(
        items_map=_ci_map(raw["items"]),
        attrs_map=_ci_map(raw["attributes"]),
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


def map_from_filename(filename: str) -> str | None:
    """Return the approved map a mission is named after, as in mvm_decoy_advanced.pop."""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for map_name in _load_map_profiles():
        if name.startswith(map_name) and not name[len(map_name):len(map_name) + 1].isalnum():
            return map_name
    return None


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


def _decode(raw: bytes, errors: _Diagnostics) -> str | None:
    if not raw:
        errors.add(1, "empty_file", "The uploaded popfile is empty.")
        return None
    if len(raw) > MAX_UPLOAD_BYTES:
        errors.add(1, "file_too_large", f"Popfile exceeds the {MAX_UPLOAD_BYTES} byte limit.")
        return None
    if raw.startswith(_BINARY_MAGICS):
        errors.add(1, "binary_file", "Binary or archive files are not allowed; upload a plain text .pop file.")
        return None
    try:
        if raw.startswith(b"\xff\xfe"):  # TF2 converts these too.
            text = raw.decode("utf-16")
        elif b"\x00" in raw:
            line = raw[:raw.index(b"\x00")].count(b"\n") + 1
            errors.add(line, "nul_byte", "NUL bytes are not allowed in a popfile.")
            return None
        else:
            text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        if raw.startswith(b"\xff\xfe"):
            errors.add(1, "invalid_encoding", "Popfile is not valid UTF-16 text.")
            return None
        # Older editors saved accented names in the Windows code page.
        text = raw.decode("cp1252", errors="replace")
        errors.tolerate(raw[:exc.start].count(b"\n") + 1, "encoding_converted",
                        "Converted the file from Windows-1252 to UTF-8.", field="file", confirm=False)

    hidden = {
        ch for ch in set(text)
        if ch not in "\n\r\t" and unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp")
    }
    if hidden:
        first = min(text.index(ch) for ch in hidden)
        errors.tolerate(text.count("\n", 0, first) + 1, "invisible_character",
                        "Removed invisible or directional characters.", field="file", confirm=False)
        text = text.translate({ord(ch): None for ch in hidden})
    return text


def _tokenize(text: str, errors: _Diagnostics) -> list[_Token]:
    tokens: list[_Token] = []
    line = 1
    if escaped := _ESCAPED_QUOTES_RE.search(text):
        errors.tolerate(text.count("\n", 0, escaped.start()) + 1, "escaped_quotes",
                        'Changed \\" to plain quotes. TF2 cannot read escaped quotes in popfiles.', field="file")
        text = _ESCAPED_QUOTES_RE.sub(r'"\1"', text)
    for match in _TOKEN_RE.finditer(text):
        kind = match.lastgroup
        value = match[0]
        start = line
        if kind in ("space", "string"):
            line += value.count("\n")
        if kind in ("space", "comment"):
            continue
        # Only scripts span many lines. Elsewhere it means a quote is missing.
        is_param = bool(tokens) and tokens[-1].value.lower() == "param"
        if kind == "quote" or (kind == "string" and line - start > 1 and not is_param):
            errors.add(start, "unterminated_string", "Quoted string is missing its closing quote.")
            raise _ParseAbort()
        if kind == "string":
            value = match["string"]
            if "\n" in value:
                errors.tolerate(start, "string_joined", "Joined a name that was split over two lines.",
                                field="file", confirm=False)
                value = re.sub(r"[ \t\r]*\n[ \t\r]*", " ", value)
            value = value.replace("\r", " ")
        limit = MAX_PARAM_LEN if is_param else MAX_TOKEN_LEN
        if len(value) > limit:
            errors.add(start, "token_too_long", f"String exceeds {limit} characters.")
            raise _ParseAbort()
        tokens.append(_Token(value, start, kind == "string"))
        if len(tokens) > MAX_PARSED_NODES * 4:
            errors.add(start, "too_many_nodes", f"Popfile exceeds {MAX_PARSED_NODES} entries.")
            raise _ParseAbort()
    return tokens


def _conditional(value: str) -> bool:
    """Evaluate a KeyValues conditional like TF2's Linux server."""
    low = value.lower()
    for name, applies in (
        ("$deck", False), ("$x360", False), ("$win32", True), ("$windows", False),
        ("$osx", False), ("$linux", True), ("$posix", True),
    ):
        if name in low:
            return applies != low.startswith("[!")
    return False


def _parse_tokens(tokens: list[_Token], errors: _Diagnostics) -> tuple[list[tuple[str, int]], _Node | None]:
    """Return #base references and the first block, the only one TF2 reads."""
    bases: list[tuple[str, int]] = []
    idx = 0
    n = len(tokens)
    node_count = 0

    def brace(value: str) -> bool:
        return idx < n and not tokens[idx].quoted and tokens[idx].value == value

    def conditional() -> bool:
        nonlocal idx
        if idx < n and not tokens[idx].quoted and _CONDITIONAL_RE.fullmatch(tokens[idx].value):
            idx += 1
            return _conditional(tokens[idx - 1].value)
        return True

    while idx < n and tokens[idx].value.startswith("#"):
        tok = tokens[idx]
        directive = tok.value.lower()
        if directive == "#include":
            errors.add(tok.line, "include_forbidden",
                       "#include is not allowed. Use #base for template files.", field="#include")
            raise _ParseAbort()
        if directive != "#base":
            errors.add(tok.line, "directive_forbidden", f"Preprocessor directive {tok.value!r} is not allowed.")
            raise _ParseAbort()
        idx += 1
        if idx >= n or brace("{") or brace("}"):
            errors.add(tok.line, "malformed_base", "#base requires a template filename.")
            raise _ParseAbort()
        name = tokens[idx].value.lower()
        idx += 1
        if "/" in name or "\\" in name or ".." in name:
            errors.add(tok.line, "invalid_base_path",
                       f"Invalid #base path {name!r}; use a filename without folders.", field="#base")
            raise _ParseAbort()
        if name in (known for known, _ in bases):
            errors.tolerate(tok.line, "duplicate_base", f"Ignored a repeated #base {name!r}.",
                            field="#base", confirm=False)
            continue
        bases.append((name, tok.line))

    def parse_block(opened: _Token, depth: int) -> list[_Node]:
        nonlocal idx, node_count
        if depth > MAX_DEPTH:
            errors.add(opened.line, "max_depth_exceeded", f"Nesting depth exceeds the limit of {MAX_DEPTH}.")
            raise _ParseAbort()
        nodes: list[_Node] = []
        while True:
            if idx >= n:
                errors.tolerate(opened.line, "unclosed_block",
                                f"Closed {opened.value!r} at the end of the file. A '}}' is missing.",
                                field=opened.value, confirm=False)
                return nodes
            if brace("}"):
                idx += 1
                return nodes
            key = tokens[idx]
            if brace("{"):
                errors.add(key.line, "unexpected_brace", "Unexpected '{' without a key name.")
                raise _ParseAbort()
            idx += 1
            keep = conditional()
            if idx >= n or brace("}"):
                errors.tolerate(key.line, "missing_value", f"Ignored {key.value!r}, which has no value.",
                                field=key.value, confirm=False)
                continue
            node_count += 1
            if node_count > MAX_PARSED_NODES:
                errors.add(key.line, "too_many_nodes", f"Popfile exceeds {MAX_PARSED_NODES} entries.")
                raise _ParseAbort()
            if brace("{"):
                idx += 1
                node = _Node(key.value, parse_block(key, depth + 1), key.line)
            else:
                node = _Node(key.value, tokens[idx].value, key.line)
                idx += 1
                keep = conditional() and keep
            if not keep:
                errors.tolerate(key.line, "conditional_skipped",
                                f"Ignored {key.value!r}, which is not meant for this kind of server.",
                                field=key.value, confirm=False)
            elif not key.quoted and key.value.startswith("#"):
                errors.tolerate(key.line, "base_position",
                                f"Ignored {key.value!r} inside a block. #base must come first in the file.",
                                field=key.value)
            else:
                nodes.append(node)

    if idx >= n:
        return bases, None
    root = tokens[idx]
    idx += 1
    conditional()
    if not brace("{"):
        errors.add(root.line, "unexpected_top_level", f"Expected a WaveSchedule block, found {root.value!r}.")
        raise _ParseAbort()
    idx += 1
    node = _Node(root.value, parse_block(root, 1), root.line)
    if idx < n:
        errors.tolerate(tokens[idx].line, "extra_root",
                        "Ignored everything after the first block, as TF2 does. Check for an extra '}'.",
                        field=tokens[idx].value)
    return bases, node


def _templates_of(root: _Node) -> _Node | None:
    return next((n for n in root.value if n.is_block and n.key.lower() == "templates"), None)


@lru_cache(maxsize=1)
def _load_trusted_bases() -> dict[str, dict[str, _Node]]:
    manifest = json.loads((DATA_DIR / "manifest.json").read_text(encoding="utf-8"))
    result: dict[str, dict[str, _Node]] = {}
    for base_name in ALLOWED_BASES:
        raw = (DATA_DIR / base_name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest["bases"][base_name]["sha256"]:
            raise RuntimeError(f"Trusted template file {base_name} failed SHA-256 verification")
        errs = _Diagnostics()
        _, root = _parse_tokens(_tokenize(raw.decode("utf-8"), errs), errs)
        templates = _templates_of(root) if root else None
        if errs or templates is None:
            raise RuntimeError(f"Failed to parse trusted base template file {base_name}")
        result[base_name] = {t.key.lower(): t for t in templates.value if t.is_block}
    return result


def _format_number(value: float) -> str:
    if abs(value) < 1e15 and value == int(value):
        return str(int(value))
    text = f"{value:.9g}"
    return format(Decimal(text), "f") if "e" in text else text


def _number(
    node: _Node,
    lo: float,
    hi: float,
    errors: _Diagnostics,
    *,
    wave: int | None = None,
    whole: bool = False,
    confirm: bool = True,
) -> str | None:
    """Read a number like TF2 does, then move it into the supported range."""
    field_name, raw = node.key, str(node.value).strip()
    if _NON_FINITE_RE.fullmatch(raw):
        errors.add(node.line, "non_finite_number", f"{field_name} must be a finite number (got {raw!r}).",
                   wave=wave, field=field_name)
        return None
    match = _NUMBER_RE.match(raw)
    if match is None:
        errors.add(node.line, "invalid_number", f"{field_name} must be a number (got {raw!r}).",
                   wave=wave, field=field_name)
        return None
    # float() may return infinity here. The range below removes it.
    number = float(match[0])
    if whole and math.isfinite(number):
        number = int(number)
    if match.end() != len(raw):
        errors.tolerate(node.line, "number_normalized", f"Read {field_name} {raw!r} as {match[0]}.",
                        field=field_name, wave=wave, confirm=False)
    if not lo <= number <= hi:
        number = min(max(number, lo), hi)
        errors.tolerate(node.line, "out_of_range", f"Changed {field_name} from {raw} to {_format_number(number)}.",
                        field=field_name, wave=wave, confirm=confirm)
    return _format_number(number)


def _text(node: _Node, limit: int, errors: _Diagnostics, *, wave: int | None = None) -> str | None:
    value = str(node.value).strip()
    if not value:
        errors.tolerate(node.line, "empty_text", f"Ignored an empty {node.key}.",
                        field=node.key, wave=wave, confirm=False)
        return None
    if len(value) > limit:
        errors.tolerate(node.line, "text_shortened", f"Shortened {node.key} to {limit} characters.",
                        field=node.key, wave=wave, confirm=False)
        value = value[:limit].rstrip()
    return value


def _choice(
    node: _Node, choices: dict[str, str], code: str, errors: _Diagnostics, *, wave: int | None = None,
) -> str | None:
    value = choices.get(str(node.value).strip().lower())
    if value is None:
        errors.tolerate(node.line, code, f"Ignored {node.key} {node.value!r}, which TF2 does not support.",
                        field=node.key, wave=wave)
    return value


def _select_fields(
    nodes: list[_Node],
    *,
    context: str,
    errors: _Diagnostics,
    scalar_single: dict[str, str] | None = None,
    scalar_multi: dict[str, str] | None = None,
    block_single: dict[str, str] | None = None,
    block_multi: dict[str, str] | None = None,
    wave: int | None = None,
) -> list[_Node]:
    """Keep the fields TF2 reads here, under their canonical names."""
    scalar_single, scalar_multi = scalar_single or {}, scalar_multi or {}
    block_single, block_multi = block_single or {}, block_multi or {}
    out: list[_Node | None] = []
    position: dict[str, int] = {}
    for node in nodes:
        key = node.key.lower()
        single, multi = (block_single, block_multi) if node.is_block else (scalar_single, scalar_multi)
        other = {**scalar_single, **scalar_multi} if node.is_block else {**block_single, **block_multi}
        name = single.get(key) or multi.get(key)
        if name is None:
            if key in other:
                code = "unexpected_block" if node.is_block else "expected_block"
                message = f"Ignored {node.key} in {context}: it must be a {'single value' if node.is_block else 'block'}."
            elif key in UNSUPPORTED_FEATURES:
                code = "forbidden_feature"
                message = (f"Ignored {node.key} in {context}. Summon's servers do not support it, "
                           "so the mission may not play as designed.")
            else:
                code = "unknown_block" if node.is_block else "unknown_key"
                message = f"Ignored {node.key!r}, which TF2 does not support in {context}."
            errors.tolerate(node.line, code, message, field=node.key, wave=wave)
            continue
        if key in single and key in position:
            # TF2 uses the last value, but looks templates up by their first.
            first = key in ("template", "templates")
            errors.tolerate(node.line, "duplicate_block" if node.is_block else "duplicate_key",
                            f"{name} appears more than once in {context}. Used the {'first' if first else 'last'} one.",
                            field=name, wave=wave, confirm=False)
            if first:
                continue
            out[position[key]] = None
        position[key] = len(out)
        out.append(_Node(name, node.value, node.line))
    return [node for node in out if node is not None]


def _count_nodes(nodes: list[_Node]) -> int:
    total = 0
    stack = list(nodes)
    while stack:
        node = stack.pop()
        total += 1
        if node.is_block:
            stack.extend(node.value)
    return total


@dataclass
class _Context:
    catalog: _Catalog
    profile: _MapProfile
    templates: _Templates
    errors: _Diagnostics
    # #base files the mission names but the upload lacks: name -> line
    missing_bases: dict[str, int]


class _Templates:
    """Robot templates in the order TF2 looks them up, cleaned when a robot uses them."""

    def __init__(self, stock: list[dict[str, _Node]], sources: dict[str, str]):
        self._stock = stock
        self._sources = sources  # Template -> uploaded file it came from
        self._local: dict[str, _Node] = {}
        self._cleaned: dict[str, _Node] = {}
        self._known: dict[str, tuple[int, bool, int]] = {}

    def __contains__(self, name: str) -> bool:
        key = name.lower()
        return key in self._local or any(key in group for group in self._stock)

    def define(self, node: _Node) -> bool:
        return self._local.setdefault(node.key.lower(), node) is node

    def _definitions(self, key: str, ctx: _Context) -> list[_Node]:
        # TF2 merges same-named templates from #base files into the mission's.
        found = [group[key] for group in self._stock if key in group]
        if key in self._local:
            if key not in self._cleaned:
                node = self._local[key]
                ctx.errors.source = self._sources.get(key, "")
                self._cleaned[key] = _Node(node.key, _clean_robot(node.value, ctx, wave=None), node.line)
                ctx.errors.source = ""
            found.insert(0, self._cleaned[key])
        return found

    def expand(self, name: str, ctx: _Context, line: int, stack: tuple[str, ...] = ()) -> tuple[int, bool, int]:
        """Return the number of inherited entries, whether they set a class, and the levels."""
        key = name.lower()
        known = self._known.get(key)
        if known is not None and len(stack) + known[2] <= MAX_TEMPLATE_DEPTH:
            return known
        if known is not None or key in stack or len(stack) >= MAX_TEMPLATE_DEPTH:
            # TF2 follows these until it crashes.
            ctx.errors.add(line, "template_cycle" if key in stack else "template_depth_exceeded",
                           f"Template {name!r} inherits from itself." if key in stack
                           else f"Template {name!r} exceeds {MAX_TEMPLATE_DEPTH} levels of inheritance.",
                           field="Template")
            self._known[key] = (0, True, 0)
            return 0, True, 0
        size, has_class, levels, parent = 0, False, 1, None
        for definition in self._definitions(key, ctx):
            size += _count_nodes(definition.value)
            for node in definition.value:
                if node.key.lower() == "class":
                    has_class = True
                elif node.key.lower() == "template" and parent is None:
                    parent = node.value
        if parent is not None:
            inherited = self.expand(parent, ctx, line, (*stack, key))
            size, has_class, levels = size + inherited[0], has_class or inherited[1], 1 + inherited[2]
        self._known[key] = (size, has_class, levels)
        return size, has_class, levels

    def used_by(self, nodes: list[_Node], ctx: _Context) -> list[_Node]:
        """Return the mission's own templates these blocks need, in file order."""
        used: set[str] = set()
        pending = list(nodes)
        while pending:
            node = pending.pop()
            if node.is_block:
                pending.extend(node.value)
            elif node.key.lower() == "template" and node.value.lower() not in used:
                used.add(node.value.lower())
                pending.extend(self._definitions(node.value.lower(), ctx))
        return [self._cleaned[key] for key in self._local if key in used]


def _clean_output(node: _Node, ctx: _Context, *, wave: int | None) -> _Node | None:
    errors, profile = ctx.errors, ctx.profile
    fields = _select_fields(node.value, context=node.key, scalar_single=OUTPUT_SCALAR_SINGLE,
                            errors=errors, wave=wave)
    values = {f.key: str(f.value).strip() for f in fields}
    target, action = values.get("Target", ""), values.get("Action", "")
    if not target or not action:
        errors.tolerate(node.line, "output_incomplete", f"Ignored {node.key} without a Target and an Action.",
                        field=node.key, wave=wave)
        return None
    low = action.lower()
    # Scripts and console commands act on the server and its players rather
    # than on the map. AddOutput can attach either to any entity.
    if ("script" in low or "command" in low or low == "addoutput"
            or len(values.get("Param", "")) > MAX_TOKEN_LEN):
        errors.tolerate(node.line, "output_action_forbidden",
                        f"Removed the {action} action from {node.key}. Summon does not run scripts or console "
                        "commands from missions, so this mission may not play as designed.",
                        field=node.key, wave=wave)
        return None
    event = node.key.lower()
    canonical = profile.allowed_outputs_map.get((event, target.lower(), low))
    if canonical is None and low == "trigger" and errors.compatibility:
        # Only translate known wave lifecycle relays in their original event.
        replacement = None
        if event == "startwaveoutput" and target.lower() in ("wave_start_relay", "wave_start_relay_classic"):
            replacement = profile.default_start_relay
        elif event == "doneoutput" and target.lower() == "wave_finished_relay":
            replacement = profile.default_done_relay
        if replacement:
            errors.tolerate(node.line, "wave_relay_replaced",
                            f"Changed {node.key} from {target!r} to {replacement!r}, which this map has.",
                            field=node.key, wave=wave, confirm=False)
            target, action = replacement, "Trigger"
    if canonical is not None:
        _, target, action = canonical
    out = [_Node("Target", target, node.line), _Node("Action", action, node.line)]
    for f in fields:
        if f.key == "Param":
            out.append(_Node("Param", str(f.value), f.line))
        elif f.key == "Delay" and (delay := _number(f, 0, MAX_SECONDS, errors, wave=wave)) is not None:
            out.append(_Node("Delay", delay, f.line))
    return _Node(node.key, out, node.line)


def _clean_attributes(node: _Node, ctx: _Context, *, wave: int | None) -> _Node | None:
    errors, catalog = ctx.errors, ctx.catalog
    for_item = node.key == "ItemAttributes"
    if len(node.value) > MAX_ATTRIBUTES_PER_BLOCK:
        errors.add(node.line, "too_many_attributes",
                   f"{node.key} cannot contain more than {MAX_ATTRIBUTES_PER_BLOCK} entries.",
                   wave=wave, field=node.key)
        return None
    out: dict[str, _Node] = {}
    for child in node.value:
        key = child.key.lower()
        if child.is_block:
            errors.tolerate(child.line, "unexpected_block", f"Ignored block {child.key!r} in {node.key}.",
                            field=child.key, wave=wave)
            continue
        if for_item and key == "itemname":
            out[key] = _Node("ItemName", _clean_item(child, ctx, wave=wave), child.line)
            continue
        alias = ATTRIBUTE_ALIASES.get(key)
        if alias:
            errors.tolerate(child.line, "attribute_renamed", f"Changed {child.key} to {alias}.",
                            field=child.key, wave=wave)
            key = alias
        name = catalog.attrs_map.get(key)
        if name is None:
            # TF2 skips attributes it does not know.
            errors.note(child.line, "unknown_attribute", f"TF2 may ignore the unknown attribute {child.key!r}.",
                        field=child.key, wave=wave)
            name = child.key
        value = str(child.value).strip()
        if _NON_FINITE_RE.fullmatch(value):
            errors.add(child.line, "non_finite_number", f"{name} must be a finite number (got {value!r}).",
                       wave=wave, field=name)
            continue
        if _NUMBER_RE.fullmatch(value):
            number = float(value)
            finite = max(-MAX_ATTRIBUTE_VALUE, min(number, MAX_ATTRIBUTE_VALUE))
            limited = min(finite, ATTRIBUTE_MAXIMUMS.get(key, finite))
            if limited != number:
                errors.tolerate(child.line, "attribute_adjusted",
                                f"Changed {name} from {value[:32]} to {_format_number(limited)}.",
                                field=name, wave=wave, confirm=limited != finite)
                value = _format_number(limited)
        previous = out.pop(name.lower(), None)
        if previous is not None and previous.value != value:
            errors.tolerate(child.line, "attribute_overridden",
                            f"Used the last {name!r} value {value} instead of {previous.value}.",
                            field=name, wave=wave, confirm=False)
        out[name.lower()] = _Node(name, value, child.line)
    if for_item and "itemname" not in out:
        errors.tolerate(node.line, "missing_itemname", "Ignored ItemAttributes without an ItemName.",
                        field="ItemName", wave=wave)
        return None
    return _Node(node.key, list(out.values()), node.line)


def _clean_item(node: _Node, ctx: _Context, *, wave: int | None) -> str:
    value = str(node.value).strip()
    name = ctx.catalog.items_map.get(value.lower())
    if name is None and ctx.errors.compatibility:
        name = item_alias(value, ctx.catalog.items_map)
        if name is not None:
            ctx.errors.tolerate(node.line, "item_replaced", f"Changed {node.key} from {value!r} to {name!r}.",
                                field=node.key, wave=wave, confirm=False)
        else:
            # TF2 skips items it does not know.
            ctx.errors.note(node.line, "unknown_item", f"TF2 may ignore the unknown item {value!r}.",
                            field=node.key, wave=wave)
    return name or value


def _clean_robot(nodes: list[_Node], ctx: _Context, *, wave: int | None, event: bool = False) -> list[_Node]:
    """Clean one TFBot, template, or EventChangeAttributes entry."""
    errors, catalog = ctx.errors, ctx.catalog
    out: list[_Node] = []
    items = 0
    for node in _select_fields(
        nodes, context="EventChangeAttributes" if event else "TFBot",
        scalar_single=EVENT_SCALAR_SINGLE if event else TFBOT_SCALAR_SINGLE,
        scalar_multi=EVENT_SCALAR_MULTI if event else TFBOT_SCALAR_MULTI,
        block_multi=EVENT_BLOCK_MULTI if event else TFBOT_BLOCK_MULTI,
        errors=errors, wave=wave,
    ):
        key, value = node.key, node.value
        if key in ("ItemAttributes", "CharacterAttributes"):
            block = _clean_attributes(node, ctx, wave=wave)
            if block is not None:
                out.append(block)
            continue
        if key == "EventChangeAttributes":
            changes: dict[str, _Node] = {}
            for change in node.value:
                name = catalog.event_change_keys_map.get(change.key.lower(), change.key)
                if not change.is_block:
                    errors.tolerate(change.line, "expected_block", f"Ignored {change.key!r} in {key}: it must be a block.",
                                    field=change.key, wave=wave)
                elif name.lower() in changes:
                    errors.tolerate(change.line, "duplicate_block", f"Ignored a second {name!r} in {key}.",
                                    field=name, wave=wave, confirm=False)
                else:
                    body = _clean_robot(change.value, ctx, wave=wave, event=True)
                    changes[name.lower()] = _Node(name, body, change.line)
            out.append(_Node(key, list(changes.values()), node.line))
            continue

        cleaned: str | None
        if key == "Template":
            cleaned = value.strip()
            if cleaned not in ctx.templates:
                errors.missing_templates = list(ctx.missing_bases)
                for base, line in ctx.missing_bases.items():
                    errors.add(line, "base_not_allowed",
                               f"This mission needs templates from {base!r}. Upload that file with it.", field="#base")
                if not ctx.missing_bases:
                    errors.tolerate(node.line, "unresolved_template", f"Ignored the undefined template {cleaned!r}.",
                                    field=key, wave=wave)
                continue
        elif key == "Class":
            # TF2 compares only the start, so "Heavyweapon" and "soldier_giant" work.
            name = value.strip().lower()
            cleaned = catalog.classes_map.get(name) or next(
                (known for known in _CLASS_NAMES if name.startswith(known.lower())), None)
            if cleaned is None:
                errors.tolerate(node.line, "invalid_class", f"Ignored Class {value!r}, which TF2 does not have.",
                                field=key, wave=wave)
        elif key == "ClassIcon":
            icon = value.strip().lower()
            if errors.compatibility and icon in CLASS_ICON_ALIASES:
                icon = CLASS_ICON_ALIASES[icon]
                errors.tolerate(node.line, "class_icon_replaced",
                                f"Replaced ClassIcon {value!r} with {icon!r}. HUD entries may merge.",
                                field=key, wave=wave, confirm=False)
            cleaned = catalog.class_icons_map.get(icon)
            if cleaned is None:
                errors.tolerate(node.line, "class_icon_fallback",
                                f"Omitted custom ClassIcon {value!r}. The stock or inherited HUD icon will be used.",
                                field=key, wave=wave, confirm=False)
        elif key == "Health":
            cleaned = _number(node, 0, MAX_HEALTH, errors, wave=wave, whole=True)
        elif key == "Scale":
            # TF2 uses the default size for -1.
            cleaned = None if value.strip() == "-1" else _number(node, MIN_SCALE, MAX_SCALE, errors, wave=wave)
        elif key == "Skill":
            cleaned = _choice(node, catalog.skills_map, "invalid_skill", errors, wave=wave)
        elif key == "WeaponRestrictions":
            cleaned = _choice(node, catalog.weapon_restrictions_map, "invalid_weapon_restriction", errors, wave=wave)
        elif key == "BehaviorModifiers":
            cleaned = _choice(node, catalog.behavior_modifiers_map, "invalid_behavior_modifier", errors, wave=wave)
        elif key == "Attributes":
            cleaned = _choice(node, catalog.bot_attributes_map, "unknown_bot_attribute", errors, wave=wave)
        elif key == "MaxVisionRange":
            cleaned = _number(node, -1, MAX_VISION_RANGE, errors, wave=wave)
        elif key in ("AutoJumpMin", "AutoJumpMax"):
            cleaned = _number(node, 0, MAX_SECONDS, errors, wave=wave)
        elif key == "Item":
            items += 1
            if items > MAX_ITEMS_PER_BOT:
                errors.add(node.line, "too_many_items", f"TFBot cannot have more than {MAX_ITEMS_PER_BOT} items.",
                           wave=wave, field=key)
                break
            cleaned = _clean_item(node, ctx, wave=wave)
        elif key == "TeleportWhere":
            cleaned = ctx.profile.spawns_map.get(value.strip().lower())
            if cleaned is None:
                errors.tolerate(node.line, "invalid_spawn", f"Ignored TeleportWhere {value!r}, which is not on this map.",
                                field=key, wave=wave, confirm=False)
        else:  # Name and Tag
            cleaned = _text(node, MAX_NAME_LEN, errors, wave=wave)
        if cleaned is not None:
            out.append(_Node(key, cleaned, node.line))
    return out


def _clean_tank(node: _Node, ctx: _Context, *, wave: int | None) -> _Node | None:
    errors, profile = ctx.errors, ctx.profile
    paths = profile.tank_paths_map
    if not paths:
        errors.tolerate(node.line, "tank_not_supported_on_map",
                        f"Omitted a tank. {profile.map_name} has no tank route.", field="Tank", wave=wave)
        return None
    out: list[_Node] = []
    route: str | None = None
    for child in _select_fields(node.value, context="Tank", scalar_single=TANK_SCALAR_SINGLE,
                                block_single=TANK_BLOCK_SINGLE, errors=errors, wave=wave):
        if child.is_block:
            output = _clean_output(child, ctx, wave=wave)
            if output is not None:
                out.append(output)
            continue
        cleaned: str | None
        if child.key == "Name":
            cleaned = _text(child, MAX_NAME_LEN, errors, wave=wave)
        elif child.key == "Health":
            cleaned = _number(child, 1, MAX_HEALTH, errors, wave=wave, whole=True)
        elif child.key == "Speed":
            cleaned = _number(child, 0, MAX_TANK_SPEED, errors, wave=wave)
        elif child.key == "Skin":
            cleaned = _number(child, 0, 255, errors, wave=wave, whole=True)
        else:
            wanted = child.value.strip().lower()
            cleaned = route = paths.get(wanted)
            if route is None:
                # Common route names used by editors for the A/B lanes.
                known = {
                    ("mvm_mannworks", "tank_path_b_1"): "boss_path2_1",
                }.get((profile.map_name, wanted))
                cleaned = route = paths.get(known) if known else _default_tank_path(profile)
                errors.tolerate(child.line, "invalid_tank_path",
                                f"Changed the tank route from {child.value!r} to {route!r}, which this map has.",
                                field=child.key, wave=wave)
        if cleaned is not None:
            out.append(_Node(child.key, cleaned, child.line))
    if route is None:
        route = _default_tank_path(profile)
        errors.tolerate(node.line, "missing_tank_path", f"Selected the map's default tank route {route!r}.",
                        field="StartingPathTrackNode", wave=wave, confirm=False)
        out.append(_Node("StartingPathTrackNode", route, node.line))
    return _Node("Tank", out, node.line)


def _default_tank_path(profile: _MapProfile) -> str:
    return profile.default_tank_path or next(iter(profile.tank_paths_map.values()))


@dataclass
class _Spawner:
    node: _Node
    size: int = 0  # Robots in one group
    tanks: int = 0


def _clean_spawner(node: _Node, ctx: _Context, *, wave: int | None) -> _Spawner | None:
    """Clean a TFBot, Tank, Squad or RandomChoice. Omit it if TF2 could not spawn it."""
    errors = ctx.errors
    if node.key == "Tank":
        tank = _clean_tank(node, ctx, wave=wave)
        return _Spawner(tank, tanks=1) if tank else None
    if node.key == "TFBot":
        fields = _clean_robot(node.value, ctx, wave=wave)
        size, has_class = len(fields), any(f.key == "Class" for f in fields)
        template = next((f for f in fields if f.key == "Template"), None)
        if template is not None:
            inherited = ctx.templates.expand(template.value, ctx, template.line)
            size, has_class = size + inherited[0], has_class or inherited[1]
        errors.expanded_nodes += size
        if errors.expanded_nodes > MAX_EXPANDED_NODES:
            errors.add(node.line, "expansion_budget_exceeded",
                       f"Popfile exceeds {MAX_EXPANDED_NODES} entries once its templates are applied.", wave=wave)
        if not has_class:
            errors.tolerate(node.line, "missing_class", "Omitted a robot without a class.", field="Class", wave=wave)
            return None
        return _Spawner(_Node("TFBot", fields, node.line), size=1)

    squad = node.key == "Squad"
    out: list[_Node] = []
    members: list[_Spawner] = []
    for child in _select_fields(node.value, context=node.key, scalar_single=SQUAD_SCALAR_SINGLE if squad else None,
                                block_multi=SPAWNER_BLOCKS, errors=errors, wave=wave):
        if child.is_block:
            member = _clean_spawner(child, ctx, wave=wave)
            if member is not None:
                members.append(member)
                out.append(member.node)
        elif child.key == "FormationSize":
            size = _number(child, -1, MAX_FORMATION_SIZE, errors, wave=wave)
            if size is not None:
                out.append(_Node(child.key, size, child.line))
        else:
            out.append(_Node(child.key, _switch(child), child.line))
    if not members:
        # TF2 picks from an empty RandomChoice and crashes.
        errors.tolerate(node.line, "empty_squad" if squad else "empty_randomchoice",
                        f"Omitted a {node.key} without robots or tanks.", field=node.key, wave=wave)
        return None
    combine = sum if squad else max
    result = _Spawner(_Node(node.key, out, node.line),
                      combine(m.size for m in members), combine(m.tanks for m in members))
    if squad and len(members) > MAX_INVADERS:
        errors.add(node.line, "squad_too_large",
                   f"A squad of {len(members)} can never spawn. The limit is {MAX_INVADERS} robots.",
                   wave=wave, field="Squad")
    return result


def _clean_sound(node: _Node, errors: _Diagnostics, *, wave: int | None) -> str | None:
    value = str(node.value).strip()
    if not value or len(value) > 128 or ".." in value:
        errors.tolerate(node.line, "invalid_sound", f"Ignored {node.key} {value[:64]!r}.",
                        field=node.key, wave=wave, confirm=False)
        return None
    return value


def _clean_locations(nodes: list[_Node], ctx: _Context, *, line: int, wave: int | None) -> list[_Node]:
    """Keep the spawn points this map has. Without any, TF2 never spawns the group."""
    spawns = ctx.profile.spawns_map
    out, unknown = [], []
    for node in nodes:
        value = str(node.value).strip()
        name = spawns.get(value.lower()) or _RELATIVE_LOCATIONS.get(value.lower())
        if name is None:
            unknown.append((node, value))
        else:
            out.append(_Node("Where", name, node.line))
    for node, value in unknown if out else unknown[1:]:
        ctx.errors.tolerate(node.line, "invalid_spawn", f"Ignored Where {value!r}, which is not on this map.",
                            field="Where", wave=wave, confirm=False)
    if not out:
        wanted = unknown[0][1].lower() if unknown else "spawnbot"
        name = next((spawns[key] for key in sorted(spawns) if key.startswith(wanted)), spawns["spawnbot"])
        if unknown:
            ctx.errors.tolerate(unknown[0][0].line, "invalid_spawn",
                                f"Changed Where from {unknown[0][1]!r} to {name!r}, which this map has.",
                                field="Where", wave=wave)
        else:
            ctx.errors.tolerate(line, "missing_where", f"Selected the spawn {name!r} for a group without Where.",
                                field="Where", wave=wave)
        out.append(_Node("Where", name, line))
    return out


@dataclass
class _Group:
    """A cleaned WaveSpawn, as needed for the checks on a whole wave."""

    node: _Node
    name: str
    support: str  # "", "1" or "Limited"
    spawner: _Spawner | None
    total_count: int
    currency: int

    def waits(self) -> list[_Node]:
        return [n for n in self.node.value if n.key in ("WaitForAllDead", "WaitForAllSpawned")]


def _clean_group(node: _Node, ctx: _Context, *, wave: int) -> _Group:
    errors = ctx.errors
    fields = _select_fields(node.value, context="WaveSpawn", scalar_single=WAVESPAWN_SCALAR_SINGLE,
                            scalar_multi=WAVESPAWN_SCALAR_MULTI, block_single=WAVESPAWN_BLOCK_SINGLE,
                            block_multi=SPAWNER_BLOCKS, errors=errors, wave=wave)
    spawner_names = SPAWNER_BLOCKS.values()
    spawners = [n for n in fields if n.key in spawner_names]
    for extra in spawners[:-1]:
        # TF2 uses the last one.
        errors.tolerate(extra.line, "multiple_spawners",
                        f"Ignored an extra {extra.key}. A WaveSpawn has one spawner, and TF2 uses the last.",
                        field=extra.key, wave=wave, confirm=False)
    spawner = _clean_spawner(spawners[-1], ctx, wave=wave) if spawners else None
    if spawner is None:
        # TF2 runs the outputs of such a group and finishes it at once.
        errors.note(node.line, "missing_spawner", "A WaveSpawn has no robots or tanks. Only its outputs will run.",
                    field="WaveSpawn", wave=wave)

    out: dict[str, _Node] = {}
    for child in fields:
        key = child.key
        if key in spawner_names or key in WAVESPAWN_SCALAR_MULTI.values():
            continue
        cleaned: str | None
        if child.is_block:
            output = _clean_output(child, ctx, wave=wave)
            if output is not None:
                out[key] = output
            continue
        if key in ("Name", "WaitForAllDead", "WaitForAllSpawned"):
            # Names link groups, so never shorten them.
            cleaned = child.value.strip() or None
        elif key == "TotalCount":
            cleaned = _number(child, 1, MAX_TOTAL_COUNT, errors, wave=wave, whole=True)
        elif key == "SpawnCount":
            cleaned = _number(child, 1, MAX_INVADERS, errors, wave=wave, whole=True)
        elif key == "MaxActive":
            cleaned = _number(child, 1, TF2_DEFAULT_MAX_ACTIVE, errors, wave=wave, whole=True)
        elif key == "TotalCurrency":
            cleaned = _number(child, 0, MAX_GROUP_CURRENCY, errors, wave=wave, whole=True)
        elif key.startswith("WaitBe"):
            cleaned = _number(child, 0, MAX_SECONDS, errors, wave=wave)
        elif key == "RandomSpawn":
            cleaned = _switch(child)
        elif key == "Support":
            value = child.value.strip().lower()
            # TF2 enables support for any value, but nobody writes 0 to ask for it.
            cleaned = None if value == "0" else "Limited" if value == "limited" else "1"
        else:
            cleaned = _clean_sound(child, errors, wave=wave)
        if cleaned is not None:
            out[key] = _Node(key, cleaned, child.line)

    def number(key: str, default: int) -> int:
        return int(out[key].value) if key in out else default

    batch = number("SpawnCount", 1)
    active = number("MaxActive", TF2_DEFAULT_MAX_ACTIVE)
    total = number("TotalCount", 1)
    if spawner is not None:
        if "TotalCount" not in out:
            # TF2 spawns one batch.
            out["TotalCount"] = _Node("TotalCount", "1", node.line)
        if batch > active:
            errors.tolerate(out["MaxActive"].line, "spawn_exceeds_max_active",
                            f"Raised MaxActive from {active} to SpawnCount {batch}. "
                            "TF2 would never spawn this group.", field="MaxActive", wave=wave)
            active = batch
            out["MaxActive"].value = str(batch)
        if spawner.tanks and min(total, active) > MAX_LIVE_TANKS:
            errors.tolerate(node.line, "tank_max_active_exceeded",
                            f"Limited this group to {MAX_LIVE_TANKS} tanks at a time.", field="MaxActive", wave=wave)
            out["MaxActive"] = _Node("MaxActive", str(MAX_LIVE_TANKS), node.line)

    body = list(out.values())
    locations = [n for n in fields if n.key == "Where"]
    if spawner is not None and (locations or spawner.node.key != "Tank"):
        body.extend(_clean_locations(locations, ctx, line=node.line, wave=wave))
    if spawner is not None:
        # TF2 forgets the spawner when an unknown key follows it. Keep it last.
        body.append(spawner.node)
    return _Group(
        node=_Node("WaveSpawn", body, node.line),
        name=out["Name"].value.lower() if "Name" in out else "",
        support=out["Support"].value if "Support" in out else "",
        spawner=spawner,
        total_count=total if spawner is not None else 0,
        currency=number("TotalCurrency", 0),
    )


def _switch(node: _Node) -> str:
    """Read a boolean like KeyValues, which only knows numbers."""
    match = _NUMBER_RE.match(str(node.value).strip())
    return "1" if match and int(float(match[0])) else "0"


def _clean_waits(groups: list[_Group], errors: _Diagnostics, *, wave: int) -> None:
    """Remove waits that could never end. TF2 would leave the wave stuck."""
    by_name: dict[str, list[_Group]] = {}
    for group in groups:
        by_name.setdefault(group.name, []).append(group)
    for group in groups:
        for wait in group.waits():
            if wait.value.lower() not in by_name:
                errors.note(wait.line, "unmatched_wait",
                            f"{wait.key} {wait.value!r} matches no group in this wave, so TF2 ignores it.",
                            field=wait.key, wave=wave)

    # Names whose groups all finish. False also marks names still being visited.
    finishes: dict[str, bool] = {}
    for start in reversed(by_name):
        if start in finishes:
            continue
        finishes[start] = False
        stack = [(start, [(g, w) for g in by_name[start] for w in g.waits()], [])]
        while stack:
            name, pending, blocked = stack[-1]
            if not pending:
                # Unlimited support spawns until everything else is dead.
                finishes[name] = not blocked and not any(g.support == "1" for g in by_name[name])
                stack.pop()
                continue
            group, wait = pending[-1]
            target = wait.value.lower()
            if target in by_name and target not in finishes:
                finishes[target] = False
                stack.append((target, [(g, w) for g in by_name[target] for w in g.waits()], []))
                continue
            pending.pop()
            if finishes.get(target, True):
                continue
            if group.support:
                # The wave can end without this group.
                blocked.append(group)
                continue
            endless = any(g.support == "1" for g in by_name[target])
            errors.tolerate(
                wait.line, "dependency_on_infinite_support" if endless else "wavespawn_cycle",
                f"Removed {wait.key} {wait.value!r}, because "
                + ("that support group never finishes." if endless else "those groups wait for each other."),
                field=wait.key, wave=wave,
            )
            group.node.value = [n for n in group.node.value if n is not wait]


def _clean_wave(node: _Node, ctx: _Context, *, wave: int) -> tuple[_Node, list[_Group]]:
    errors = ctx.errors
    header: list[_Node] = []
    groups: list[_Group] = []
    for child in _select_fields(node.value, context="Wave", scalar_single=WAVE_SCALAR_SINGLE,
                                block_single=WAVE_BLOCK_SINGLE, block_multi=WAVE_BLOCK_MULTI,
                                errors=errors, wave=wave):
        cleaned: str | None
        if child.key == "WaveSpawn":
            groups.append(_clean_group(child, ctx, wave=wave))
            continue
        if child.is_block:
            output = _clean_output(child, ctx, wave=wave)
            if output is not None:
                header.append(output)
            continue
        if child.key == "WaitWhenDone":
            cleaned = _number(child, 0, MAX_SECONDS, errors, wave=wave)
        elif child.key == "Checkpoint":
            # TF2 no longer uses this.
            cleaned = "Yes" if child.value.strip().lower() in ("yes", "1", "true") else "No"
        elif child.key == "Sound":
            cleaned = _clean_sound(child, errors, wave=wave)
        else:
            cleaned = _text(child, MAX_DESCRIPTION_LEN, errors, wave=wave)
        if cleaned is not None:
            header.append(_Node(child.key, cleaned, child.line))
    if not any(g.spawner and not g.support for g in groups):
        errors.note(node.line, "endless_wave" if groups else "empty_wave",
                    "This wave has nothing the players must destroy, so it ends as soon as it starts.",
                    field="Wave", wave=wave)
    _clean_waits(groups, errors, wave=wave)
    return _Node("Wave", [*header, *(g.node for g in groups)], node.line), groups


def _clean_mission(node: _Node, ctx: _Context, *, wave_count: int) -> _Node | None:
    errors, spawns = ctx.errors, ctx.profile.spawns_map
    fields = _select_fields(node.value, context="Mission", scalar_single=MISSION_SCALAR_SINGLE,
                            scalar_multi=MISSION_SCALAR_MULTI, block_multi=SPAWNER_BLOCKS, errors=errors)
    out: list[_Node] = []
    objective: str | None = None
    for child in fields:
        cleaned: str | None
        if child.is_block or child.key == "Where":
            continue
        if child.key == "Objective":
            cleaned = objective = ctx.catalog.mission_objectives_map.get(child.value.strip().lower())
        elif child.key == "BeginAtWave":
            cleaned = _number(child, 1, 100_000, errors, whole=True)
            if cleaned is not None and int(cleaned) > wave_count:
                errors.tolerate(child.line, "inactive_mission_removed",
                                f"Omitted a Mission that starts at wave {cleaned}. The last wave is {wave_count}.",
                                field=child.key, confirm=False)
                return None
        elif child.key == "RunForThisManyWaves":
            cleaned = _number(child, 0, MAX_WAVE_RUN, errors, whole=True, confirm=False)
        elif child.key == "DesiredCount":
            cleaned = _number(child, 0, MAX_INVADERS, errors, whole=True)
        else:
            cleaned = _number(child, 0, MAX_SECONDS, errors)
        if cleaned is not None:
            out.append(_Node(child.key, cleaned, child.line))
    if objective is None:
        # TF2 refuses the whole file for an invalid objective.
        errors.tolerate(node.line, "invalid_objective", "Omitted a Mission without a valid Objective.",
                        field="Objective")
        return None
    spawners = [n for n in fields if n.is_block]
    spawner = _clean_spawner(spawners[-1], ctx, wave=None) if spawners else None
    if spawner is None or spawner.tanks:
        errors.tolerate(node.line, "missing_tfbot", f"Omitted a {objective} Mission without robots.", field="TFBot")
        return None
    locations = [n for n in fields if n.key == "Where"]
    if not locations:
        name = spawns.get(f"spawnbot_mission_{objective.lower()}", spawns["spawnbot"])
        errors.tolerate(node.line, "mission_spawn_added", f"Selected the spawn {name!r} for a {objective} Mission.",
                        field="Where")
        locations = [_Node("Where", name, node.line)]
    out.extend(_clean_locations(locations, ctx, line=node.line, wave=None))
    out.append(spawner.node)
    return _Node("Mission", out, node.line)


def _serialize_nodes(nodes: list[_Node], indent: int = 0) -> list[str]:
    pad = "\t" * indent
    lines: list[str] = []
    for node in nodes:
        key = node.key if _PLAIN_KEY_RE.fullmatch(node.key) else f'"{node.key}"'
        if node.is_block:
            lines += (f"{pad}{key}", f"{pad}{{")
            lines += _serialize_nodes(node.value, indent + 1)
            lines.append(f"{pad}}}")
        else:
            # Always quote values to eliminate ambiguity when TF2 reads KeyValues.
            lines.append(f'{pad}{key} "{node.value}"')
    return lines


def _merge(nodes: list[_Node], extra: list[_Node]) -> list[_Node]:
    """Merge a #base block like KeyValues: existing keys win, blocks merge."""
    merged = list(nodes)
    position: dict[str, int] = {}
    for i, node in enumerate(merged):
        position.setdefault(node.key.lower(), i)
    for node in extra:
        key = node.key.lower()
        if key not in position:
            position[key] = len(merged)
            merged.append(node)
            continue
        current = merged[position[key]]
        if current.is_block and node.is_block:
            merged[position[key]] = _Node(current.key, _merge(current.value, node.value), current.line)
    return merged


class _Libraries:
    """Resolve #base files from the upload in memory. Never open an uploaded name."""

    def __init__(self, files: dict[str, str], errors: _Diagnostics):
        self.files = files
        self.errors = errors
        self.stock: list[str] = []
        self.missing: dict[str, int] = {}
        self.sources: dict[str, str] = {}  # Template -> uploaded file it came from
        self.used: set[str] = set()
        self._nodes = 0

    def resolve(self, bases: list[tuple[str, int]], own: list[_Node], source: str = "") -> list[_Node]:
        """Merge the templates of these #base files into a file's own."""
        merged = own
        for name, line in bases:
            if name in ALLOWED_BASES_SET:
                if name not in self.stock:
                    self.stock.append(name)
            elif name not in self.files:
                self.missing.setdefault(name, 1 if source else line)
            elif name not in self.used:
                self.used.add(name)
                earlier = list(self.stock)
                templates = self._load(name)
                for base in reversed(earlier):
                    # The first file that defines a field wins.
                    stock = _load_trusted_bases()[base]
                    templates = [
                        _Node(n.key, _merge(stock[n.key.lower()].value, n.value), n.line)
                        if n.key.lower() in stock else n
                        for n in templates
                    ]
                known = {n.key.lower() for n in merged}
                for node in templates:
                    if node.key.lower() not in known:
                        self.sources.setdefault(node.key.lower(), name)
                merged = _merge(merged, templates)
        return merged

    def _load(self, name: str) -> list[_Node]:
        errors = self.errors
        errors.source = name
        bases, root = _parse_tokens(_tokenize(self.files[name], errors), errors)
        if root is None:
            errors.source = ""
            return []
        self._nodes += _count_nodes(root.value)
        if self._nodes > MAX_PARSED_NODES:
            errors.add(1, "too_many_nodes", f"The template files exceed {MAX_PARSED_NODES} entries.")
            raise _ParseAbort()
        templates = _templates_of(root)
        for extra in root.value:
            if extra is not templates:
                errors.tolerate(extra.line, "library_content_ignored",
                                f"Ignored {extra.key}. Only Templates are used from this file.", field="#base")
        errors.source = ""
        return self.resolve(bases, [n for n in templates.value if n.is_block] if templates else [], name)


def _decode_libraries(
    libraries: Sequence[tuple[str, bytes]], errors: _Diagnostics,
) -> dict[str, str]:
    files: dict[str, str] = {}
    if len(libraries) > MAX_LIBRARIES:
        errors.add(1, "too_many_libraries", f"Upload at most {MAX_LIBRARIES} template files.", field="#base")
        return files
    for name, raw in libraries:
        key = name.lower()
        if key in ALLOWED_BASES_SET:
            errors.tolerate(1, "stock_library_ignored", f"Used TF2's own {key} instead of the uploaded copy.",
                            field="#base", confirm=False)
        elif not _LIBRARY_NAME.fullmatch(name) or key in files:
            errors.add(1, "invalid_library_name",
                       f"Template file {name[:96]!r} needs its own .pop filename without folders or spaces.",
                       field="#base")
        else:
            errors.source = name
            text = _decode(raw, errors)
            errors.source = ""
            if text is not None:
                files[key] = text
    return files


def validate_popfile(
    raw_bytes: bytes, map_name: str, *, libraries: Sequence[tuple[str, bytes]] = (),
) -> PopfileValidationResult:
    """Validate a raw .pop file, and the #base files uploaded with it, for an official MvM map."""
    result = _validate_popfile(raw_bytes, map_name, compatibility=True, libraries=libraries)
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
    raw_bytes: bytes, map_name: str, *, compatibility: bool, libraries: Sequence[tuple[str, bytes]] = (),
) -> PopfileValidationResult:
    errors = _Diagnostics(compatibility=compatibility)
    profile = _load_map_profiles().get((map_name or "").strip().lower())
    if profile is None:
        errors.add(1, "unsupported_map", f"Custom MvM missions are not enabled for map {map_name!r}.", field="map")
    elif len(raw_bytes) + sum(len(raw) for _, raw in libraries) > MAX_UPLOAD_BYTES:
        errors.add(1, "file_too_large", f"The upload exceeds the {MAX_UPLOAD_BYTES} byte limit.")
    if errors:
        return PopfileValidationResult(ok=False, errors=errors.items)
    try:
        canonical, summary = _clean_popfile(raw_bytes, profile, libraries, errors)
    except _ParseAbort:
        canonical, summary = None, None
    if errors or canonical is None:
        return PopfileValidationResult(
            ok=False, errors=errors.items, warnings=errors.warnings,
            missing_templates=errors.missing_templates,
        )
    return PopfileValidationResult(
        ok=True,
        errors=[],
        canonical_text=canonical,
        canonical_bytes=canonical.encode("utf-8"),
        summary=summary,
        warnings=errors.warnings,
    )


def _clean_header(node: _Node, errors: _Diagnostics) -> str | None:
    """Clean one of the single values at the top of a WaveSchedule."""
    key, value = node.key, str(node.value).strip()
    if key == "StartingCurrency":
        return _number(node, 0, MAX_CURRENCY, errors, whole=True)
    if key == "RespawnWaveTime":
        if value.startswith("-"):
            errors.tolerate(node.line, "respawn_default", "Used the map's default respawn time.", field=key)
            return None
        return _number(node, 0, MAX_RESPAWN_WAVE_TIME, errors)
    if key in ("FixedRespawnWaveTime", "Advanced"):
        return "1"  # TF2 enables these for any value.
    if key == "CanBotsAttackWhileInSpawnRoom":
        return "no" if value.lower() in ("no", "false") else "yes"
    if key == "EventPopfile":
        # TF2 treats every other value as no event.
        return "Halloween" if value.lower() == "halloween" else None
    return _number(node, 0, MAX_SENTRY_BUSTER_THRESHOLD, errors, whole=True)


def _clean_popfile(
    raw_bytes: bytes, profile: _MapProfile, libraries: Sequence[tuple[str, bytes]], errors: _Diagnostics,
) -> tuple[str | None, PopfileSummary | None]:
    text = _decode(raw_bytes, errors)
    files = _decode_libraries(libraries, errors)
    if text is None or errors:
        return None, None
    bases, root = _parse_tokens(_tokenize(text, errors), errors)
    if root is None:
        errors.add(1, "missing_waveschedule", "Popfile must contain a WaveSchedule block.")
        return None, None

    templates_node = _templates_of(root)
    own = [n for n in templates_node.value if n.is_block] if templates_node else []
    loaded = _Libraries(files, errors)
    definitions = loaded.resolve(bases, own)
    if errors:
        return None, None

    stock = [_load_trusted_bases()[name] for name in loaded.stock]
    templates = _Templates(stock, loaded.sources)
    ctx = _Context(_load_catalog(), profile, templates, errors, loaded.missing)
    for node in definitions:
        # TF2 finds the first definition of a name.
        if not templates.define(node):
            errors.tolerate(node.line, "duplicate_template", f"Ignored a second template {node.key!r}.",
                            field=node.key, confirm=False)

    fields = _select_fields(root.value, context="WaveSchedule", scalar_single=WAVESCHEDULE_SCALAR_SINGLE,
                            block_single=WAVESCHEDULE_BLOCK_SINGLE, block_multi=WAVESCHEDULE_BLOCK_MULTI,
                            errors=errors)
    header: list[_Node] = []
    for node in fields:
        if not node.is_block and (value := _clean_header(node, errors)) is not None:
            header.append(_Node(node.key, value, node.line))
    wave_nodes = [n for n in fields if n.key == "Wave"]
    if len(wave_nodes) > MAX_WAVES:
        errors.add(wave_nodes[MAX_WAVES].line, "too_many_waves", f"Popfile exceeds the limit of {MAX_WAVES} waves.")
        return None, None

    missions = [
        mission for node in fields if node.key == "Mission"
        if (mission := _clean_mission(node, ctx, wave_count=len(wave_nodes))) is not None
    ]
    waves: list[_Node] = []
    groups: list[_Group] = []
    for number, node in enumerate(wave_nodes, start=1):
        wave, wave_groups = _clean_wave(node, ctx, wave=number)
        waves.append(wave)
        groups.extend(wave_groups)
    if not any(g.spawner for g in groups):
        errors.add(root.line, "no_waves", "Popfile must contain at least one Wave with robots or tanks.")
    if errors:
        return None, None

    used = templates.used_by([*missions, *waves], ctx)
    imported = sum(1 for node in used if node.key.lower() in loaded.sources)
    if imported:
        errors.warn(1, "templates_imported",
                    f"Added {imported} templates from the uploaded template files.", field="#base")
    for name, line in loaded.missing.items():
        errors.note(line, "unused_base", f"Ignored #base {name!r}. The mission works without that file.",
                    field="#base")

    for name in files.keys() - loaded.used:
        errors.note(1, "unused_library", f"Ignored {name!r}. The mission has no #base line for it.", field="#base")

    children = [*header, *([_Node("Templates", used, 1)] if used else []), *missions, *waves]
    lines = [f"#base {name}" for name in loaded.stock]
    lines += _serialize_nodes([_Node("WaveSchedule", children, 1)])
    canonical = "\n".join(lines) + "\n"
    size = len(canonical.encode("utf-8"))
    if size > MAX_UPLOAD_BYTES:
        errors.add(1, "canonical_too_large", f"The cleaned popfile exceeds {MAX_UPLOAD_BYTES} bytes.")
        return None, None
    starting = next((int(n.value) for n in header if n.key == "StartingCurrency"), 0)
    return canonical, PopfileSummary(
        map_name=profile.map_name,
        wave_count=len(waves),
        wavespawn_count=len(groups),
        tank_count=sum(g.total_count for g in groups if g.spawner and g.spawner.node.key == "Tank"),
        starting_currency=starting,
        total_currency=starting + sum(g.currency for g in groups),
        size_bytes=size,
        sha256=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    )
