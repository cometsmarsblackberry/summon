"""Shared catalog listing and short-TTL caching for API v1 and Discord."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.routers.status import get_status_snapshot
from app.services.competitive_configs import (
    AUTO_CONFIG,
    AUTO_LEAGUES,
    auto_config_league,
    classify_config,
    filter_user_selectable,
    is_selectable_config_name,
)
from app.services.location_probes import resolve_location_probe
from app.services.maps import get_selectable_maps
from app.services.orchestrator import get_enabled_locations

_CATALOG_CACHE_TTL_SECONDS = 5.0
_catalog_lock = asyncio.Lock()
_catalog_cache: "CatalogSnapshot | None" = None
_catalog_cache_at: float = 0.0


@dataclass(frozen=True)
class CatalogSnapshot:
    locations: list[dict]
    maps: list[dict]
    configs: list[dict]


async def get_location_choices(db: AsyncSession, *, snapshot: dict | None = None) -> list[dict]:
    """List enabled locations with availability hints and latency probes."""
    if snapshot is None:
        snapshot = await get_status_snapshot(db)
    choices: list[dict] = []
    for location in await get_enabled_locations(db):
        status = snapshot.get(location.code, {})
        reservable = status.get("reservable", False)
        probe = resolve_location_probe(location)
        choices.append({
            "code": location.code,
            "name": location.name,
            "city": location.city,
            "country": location.country,
            "continent": location.continent,
            "reservable": reservable,
            "instant_available": status.get("instant_available", False),
            "direct_connect_available": reservable and status.get("direct_connect_available", False),
            "auto_league_name": AUTO_LEAGUES[auto_config_league(location.country, location.continent)],
            "ping_url": probe.url if probe else None,
            "ping_approximate": probe.approximate if probe else False,
        })
    return choices


def get_config_choices() -> list[dict]:
    """List automatic selection and competitive configs reported by agents."""
    from app.routers.internal import competitive_configs

    # Creation validates against the union of executable configs. Legacy reports
    # with only raw file names are useful only if no executable list is known.
    reported = {
        name for agent in competitive_configs.values()
        for name in agent.get("exec_cfg_files") or []
    }
    if not reported:
        reported = set(filter_user_selectable([
            name for agent in competitive_configs.values()
            for name in agent.get("cfg_files") or []
        ]))

    choices = [{"config_file": AUTO_CONFIG, "league": None, "format": None}]
    for name in sorted(reported):
        if name == "summon_reset" or not is_selectable_config_name(name):
            continue
        league, fmt = classify_config(name)
        choices.append({"config_file": name, "league": league, "format": fmt})
    return choices


async def get_cached_catalog(db: AsyncSession, *, ttl_seconds: float = _CATALOG_CACHE_TTL_SECONDS) -> CatalogSnapshot:
    """Return a short-lived snapshot of locations, maps, and configs for autocomplete."""
    global _catalog_cache, _catalog_cache_at
    now = time.monotonic()
    if _catalog_cache is not None and (now - _catalog_cache_at) < ttl_seconds:
        return _catalog_cache

    async with _catalog_lock:
        now = time.monotonic()
        if _catalog_cache is not None and (now - _catalog_cache_at) < ttl_seconds:
            return _catalog_cache
        locations = await get_location_choices(db)
        maps = await get_selectable_maps(db)
        configs = get_config_choices()
        _catalog_cache = CatalogSnapshot(locations=locations, maps=maps, configs=configs)
        _catalog_cache_at = now
        return _catalog_cache


def clear_catalog_cache() -> None:
    """Reset the in-memory catalog cache (used in tests)."""
    global _catalog_cache, _catalog_cache_at
    _catalog_cache = None
    _catalog_cache_at = 0.0
