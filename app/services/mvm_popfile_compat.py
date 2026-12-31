"""Known spellings and values that community missions use and TF2 does not accept."""

from __future__ import annotations


_ITEM_ALIASES = {
    "tf_weapon_granadelauncher": "TF_WEAPON_GRENADELAUNCHER",
    "tf_weapon_submachinegun_sniper": "TF_WEAPON_SMG",
    "the fed fightin' fedora": "The Fed-Fightin' Fedora",
    "soviet stich-up": "Soviet Stitch-Up",
    "the robro 3000": "Pet Robro",
}

ATTRIBUTE_ALIASES = {
    "minigun spinup rate increased": "minigun spinup time increased",
}

# The server traces every bullet, so a huge count would freeze it.
ATTRIBUTE_MAXIMUMS = {
    "bullets per shot bonus": 1000.0,
}

# Map only these exact custom HUD names to icons shipped with TF2.
CLASS_ICON_ALIASES = {
    "heavy_steelfist_giant": "heavy_steelfist",
    "scout_bat_giant": "scout_bat",
    "soldier_burstfire_giant": "soldier_burstfire",
    "demoknight_samurai_giant": "demoknight_samurai",
}


def item_alias(value: str, items_map: dict[str, str]) -> str | None:
    """Return the schema name for a known misspelling or a missing/extra "The"."""
    key = value.lower()
    if key in items_map:
        return None
    candidate = _ITEM_ALIASES.get(key)
    if candidate is None:
        candidate = key[4:] if key.startswith("the ") else "the " + key
    return items_map.get(candidate.lower())
