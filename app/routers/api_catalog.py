"""Public choices for the v1 reservation API."""

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.routers.status import get_status_snapshot
from app.services.catalog import get_config_choices, get_location_choices
from app.services.maps import get_selectable_maps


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
    choices = [LocationChoice(**item) for item in await get_location_choices(db, snapshot=snapshot)]
    response.headers["Cache-Control"] = "public, max-age=3"
    return LocationCatalog(locations=choices)


@router.get("/maps")
async def list_maps(db: AsyncSession = Depends(get_db)) -> MapCatalog:
    """Use the map name as first_map when creating a reservation."""
    return MapCatalog(maps=await get_selectable_maps(db))


@router.get("/configs")
async def list_configs() -> ConfigCatalog:
    """List automatic selection and the competitive configs reported by agents."""
    return ConfigCatalog(configs=[ConfigChoice(**item) for item in get_config_choices()])
