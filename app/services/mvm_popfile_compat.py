"""Bounded conversions of community robot definitions to vanilla popfile fields.

Only the original, untrusted syntax tree is edited. Every emitted value must
still pass the catalog, structure, inheritance and strict round-trip checks.
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.mvm_popfile import _Catalog, _Diagnostics, _Node


_ITEM_ALIASES = {
    "tf_weapon_granadelauncher": "TF_WEAPON_GRENADELAUNCHER",
    "tf_weapon_submachinegun_sniper": "TF_WEAPON_SMG",
    "the fed fightin' fedora": "The Fed-Fightin' Fedora",
    "soviet stich-up": "Soviet Stitch-Up",
    "the robro 3000": "Pet Robro",
}

# Cosmetic display names with no matching schema item. Never drop an
# ItemAttributes block or guess the replacement for an unknown weapon.
OPTIONAL_COSMETICS = frozenset({
    "gentle manne's service medal", "killer's kabuto",
})

# Maximum *input* for an acknowledged reduction to the catalog ceiling.
# Do not clamp arbitrary attributes: some are identifiers or enum values.
_REDUCIBLE = {
    "aiming movespeed increased": 20,
    "airblast pushback scale": 50_000,
    "blast dmg to self increased": 200,
    "blast radius increased": 500,
    "bullets per shot bonus": 20,
    "charge recharge rate increased": 1_000,
    "charge time increased": 100,
    "clip size bonus": 100,
    "clip size upgrade atomic": 500,
    "damage bonus": 1_000,
    "dmg bonus vs buildings": 100,
    "dmg taken from bullets reduced": 100,
    "engy building health bonus": 50,
    "bleeding duration": 60,
    "head scale": 10,
    "heal on kill": 125_000,
    "heal rate bonus": 1_000,
    "increased jump height": 10,
    "melee range multiplier": 10,
    "move speed bonus": 10,
    "mult airblast refire time": 100,
    "overheal bonus": 1_000,
    "projectile penetration heavy": 20,
}
_BOOLEAN_FLAGS = frozenset({
    "can overload", "auto fires full clip", "cancel falling damage",
    "overheal decay disabled", "damage causes airblast",
})
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")


def _item_alias(value: str, catalog: _Catalog) -> str | None:
    key = value.lower()
    if not value.isascii() or key in catalog.items_map:
        return None
    candidate = _ITEM_ALIASES.get(key)
    if candidate is None:
        candidate = key[4:] if key.startswith("the ") else "the " + key
    return catalog.items_map.get(candidate.lower())


def _attribute_repair(key: str, value: str, catalog: _Catalog) -> str | None:
    if key not in catalog.attr_bounds or not _DECIMAL.fullmatch(value):
        return None
    number = float(value)
    lo, hi = catalog.attr_bounds[key]
    if not math.isfinite(number) or lo <= number <= hi:
        return None
    if key in _REDUCIBLE and hi < number <= _REDUCIBLE[key]:
        return f"{hi:g}"
    if key in _BOOLEAN_FLAGS and number in (-1, 2):
        return "1"
    if key == "fire rate bonus" and -1 <= number <= 0:
        # Keep a positive firing interval even on burst-fire robots.
        return "0.1"
    if key == "bullets per shot bonus" and number == 0:
        return "1"
    if key == "weapon spread bonus" and number == -1:
        return "0"
    if key in ("move speed penalty", "blast radius decreased") and 0.001 <= number < lo:
        return f"{lo:g}"
    return None


def _repair_attributes(block: _Node, catalog: _Catalog, errors: _Diagnostics, wave: int | None) -> None:
    for attr in block.value:
        if attr.is_block:
            continue
        key = attr.key.lower()
        if key == "use large smoke explosion" and _DECIMAL.fullmatch(attr.value) and 1 < float(attr.value) <= 2:
            errors.replace(attr, "1", "attribute_adjusted", wave)
            continue
        if key == "itemname" and block.key.lower() == "itemattributes":
            new = _item_alias(attr.value, catalog)
        elif key == "minigun spinup rate increased":
            errors.repair(attr, "attribute_renamed",
                          "Changed minigun spinup rate increased to minigun spinup time increased.", wave)
            attr.key = "minigun spinup time increased"
            continue
        else:
            new = _attribute_repair(key, attr.value, catalog)
        if new is not None:
            errors.replace(attr, new, "attribute_adjusted", wave)


def prepare_bot(nodes: list[_Node], catalog: _Catalog, errors: _Diagnostics, wave: int | None) -> None:
    """Visit each source field once, before expanding any template references."""
    for node in nodes:
        key = node.key.lower()
        if node.is_block:
            if key in ("itemattributes", "characterattributes"):
                _repair_attributes(node, catalog, errors, wave)
            elif key == "eventchangeattributes":
                for event in node.value:
                    if event.is_block:
                        prepare_bot(event.value, catalog, errors, wave)
        elif key == "item":
            alias = _item_alias(node.value, catalog)
            if alias is not None:
                errors.replace(node, alias, "item_replaced", wave)
        elif key in ("autojumpmin", "autojumpmax") and node.value == "0":
            errors.replace(node, "0.5", "jump_interval_adjusted", wave)
        elif key == "scale" and _DECIMAL.fullmatch(node.value) and 0.05 <= float(node.value) < 0.2:
            errors.replace(node, "0.2", "scale_adjusted", wave)
        elif key == "maxvisionrange" and _DECIMAL.fullmatch(node.value) and 1 <= float(node.value) < 100:
            errors.replace(node, "100", "vision_range_adjusted", wave)
