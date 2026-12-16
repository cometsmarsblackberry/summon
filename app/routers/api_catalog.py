"""Public choices for the v1 reservation API."""

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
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


router = APIRouter(tags=["catalog"])


class LocationChoice(BaseModel):
    code: str
    name: str
    city: str | None
    country: str | None
    continent: str | None
    reservable: bool
    instant_available: bool
    direct_connect_available: bool
    auto_league_name: str
    ping_url: str | None
    ping_approximate: bool


class LocationCatalog(BaseModel):
    locations: list[LocationChoice]


class MapChoice(BaseModel):
    name: str
    display: str
    in_league_rotation: bool


class MapCatalog(BaseModel):
    maps: list[MapChoice]


class ConfigChoice(BaseModel):
    config_file: str
    league: str | None
    format: str | None


class ConfigCatalog(BaseModel):
    configs: list[ConfigChoice]


@router.get("/locations")
async def list_locations(response: Response, db: AsyncSession = Depends(get_db)) -> LocationCatalog:
    """List enabled locations and latency probes. Capacity is rechecked at booking."""
    snapshot = await get_status_snapshot(db)
    choices = []
    for location in await get_enabled_locations(db):
        # A newly enabled location may be missing until the next status refresh.
        status = snapshot.get(location.code, {})
        reservable = status.get("reservable", False)
        probe = resolve_location_probe(location)
        choices.append(LocationChoice(
            code=location.code,
            name=location.name,
            city=location.city,
            country=location.country,
            continent=location.continent,
            reservable=reservable,
            instant_available=status.get("instant_available", False),
            direct_connect_available=reservable and status.get("direct_connect_available", False),
            auto_league_name=AUTO_LEAGUES[auto_config_league(location.country, location.continent)],
            ping_url=probe.url if probe else None,
            ping_approximate=probe.approximate if probe else False,
        ))
    response.headers["Cache-Control"] = "public, max-age=3"
    return LocationCatalog(locations=choices)


@router.get("/maps")
async def list_maps(db: AsyncSession = Depends(get_db)) -> MapCatalog:
    """Use the map name as first_map when creating a reservation."""
    return MapCatalog(maps=await get_selectable_maps(db))


@router.get("/configs")
async def list_configs() -> ConfigCatalog:
    """List automatic selection and the competitive configs reported by agents."""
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

    choices = [ConfigChoice(config_file=AUTO_CONFIG, league=None, format=None)]
    for name in sorted(reported):
        if name == "summon_reset" or not is_selectable_config_name(name):
            continue
        league, fmt = classify_config(name)
        choices.append(ConfigChoice(config_file=name, league=league, format=fmt))
    return ConfigCatalog(configs=choices)
