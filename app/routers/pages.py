"""Page rendering endpoints."""

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.i18n import SUPPORTED_LOCALES
from app.models.user import User
from app.routers.auth import (
    get_current_user,
    has_beta_access,
    require_user,
    require_user_allow_banned,
)
from app.services.competitive_configs import AUTO_LEAGUES
from app.services.end_reasons import public_end_reason
from app.services.orchestrator import get_enabled_locations
from app.services.reservation import (
    get_user_reservations,
    get_user_recent_locations,
    get_user_active_reservation,
    get_reservation_by_id,
)
from app.routers.status import get_status_snapshot
from app.seo import INDEXABLE_PATHS, absolute_url, alternate_links, localized_path


# Static mapping: Vultr provider region → Looking Glass hostname slug
VULTR_PING_SLUGS = {
    "scl": "scl-cl",     "icn": "sel-kor",    "jnb": "jnb-za",
    "blr": "blr-in",     "del": "del-in",     "bom": "bom-in",
    "tlv": "tlv-il",     "itm": "osk-jp",     "nrt": "hnd-jp",
    "sgp": "sgp",        "mel": "mel-au",     "syd": "syd-au",
    "ams": "ams-nl",     "fra": "fra-de",     "lhr": "lon-gb",
    "man": "man-uk",     "mad": "mad-es",     "cdg": "par-fr",
    "sto": "sto-se",     "waw": "waw-pl",     "atl": "ga-us",
    "ord": "il-us",      "dfw": "tx-us",      "lax": "lax-ca-us",
    "mia": "fl-us",      "ewr": "nj-us",      "sea": "wa-us",
    "sjc": "sjo-ca-us",  "yto": "tor-ca",     "mex": "mex-mx",
    "hnl": "hon-hi-us",
    "sao": "sao-br",
}

# Static mapping: Gcore region ID → speedtest hostname prefix
# URLs: https://{prefix}-speedtest.tools.gcore.com/speedtest-backend/empty.php
GCORE_PING_SLUGS = {
    "26": "am3",        # Amsterdam
    "180": "fr5",       # Frankfurt
    "104": "thn2",      # London
    "196": "thn2",      # London-2
    "100": "pa5",       # Paris
    "80": "wa2",        # Warsaw
    "18": "sg1",        # Singapore
    "30": "cc1",        # Tokyo
    "46": "kal",        # Almaty
    "50": "tii",        # Istanbul
    "64": "hk2",        # Hong Kong
    "68": "min4",       # Chicago → Minneapolis (nearest)
    "84": "jp1",        # Johannesburg
    "88": "sy4",        # Sydney
    "92": "sp3",        # São Paulo
    "108": "ww",        # Mumbai
    "116": "eti",       # Dubai
    "124": "sp3",       # São Paulo-2
    "128": "speedtest-dta",  # Baku (unique hostname format)
    "140": "kx",        # Incheon / Seoul
    "14": "ny2",        # Manassas → New York (nearest)
    "34": "la2",        # Santa Clara → Los Angeles (nearest)
}


# Gcore regions whose speedtest server is in a nearby city, not the same city.
GCORE_APPROXIMATE_REGIONS = {"68", "14", "34"}  # Chicago, Manassas, Santa Clara

# How many of the user's previously reserved locations the home page lists first.
RECENT_LOCATIONS_LIMIT = 3


def _ping_url(provider: str | None, provider_region: str | None) -> str | None:
    """Build the full ping base URL for a location, or None if unavailable."""
    if provider == "vultr":
        slug = VULTR_PING_SLUGS.get(provider_region)
        if slug:
            return f"https://{slug}-ping.vultr.com/p"
    elif provider == "gcore":
        prefix = GCORE_PING_SLUGS.get(provider_region)
        if prefix:
            if prefix == "speedtest-dta":
                return "https://speedtest-dta.gcore.com/speedtest-backend/empty.php"
            return f"https://{prefix}-speedtest.tools.gcore.com/speedtest-backend/empty.php"
    return None


def _ping_approximate(provider: str | None, provider_region: str | None) -> bool:
    """Return True if the ping server is in a nearby city, not co-located."""
    return provider == "gcore" and provider_region in GCORE_APPROXIMATE_REGIONS

router = APIRouter(tags=["pages"])
templates = Jinja2Templates(directory="templates")
settings = get_settings()


# Public files that are the same for every visitor and rarely change.
_CRAWLER_FILE_HEADERS = {"Cache-Control": "public, max-age=3600"}
_FAVICON_HEADERS = {"Cache-Control": "public, max-age=86400"}


@router.get("/robots.txt", response_class=HTMLResponse)
async def robots_txt():
    """Serve robots.txt for search engine crawlers."""
    from fastapi.responses import PlainTextResponse

    content = (
        f"User-agent: *\n"
        f"Allow: /\n"
        f"Disallow: /admin\n"
        f"Disallow: /api/\n"
        f"Disallow: /auth/\n"
        f"Disallow: /feedback\n"
        f"Disallow: /internal/\n"
        f"Disallow: /login\n"
        f"Disallow: /motd/\n"
        f"Disallow: /my-reservations\n"
        f"Disallow: /profile\n"
        f"Disallow: /reservations/\n"
        f"\n"
        f"Sitemap: {settings.base_url}/sitemap.xml\n"
    )
    return PlainTextResponse(
        content, media_type="text/plain", headers=_CRAWLER_FILE_HEADERS
    )


@router.get("/sitemap.xml", response_class=HTMLResponse)
async def sitemap_xml():
    """Serve sitemap.xml for search engine crawlers.

    Lists every language of each indexable page, with hreflang alternates.
    lastmod is left out: the pages have no meaningful modification date.
    """
    from xml.sax.saxutils import quoteattr, escape
    from fastapi.responses import Response

    entries = []
    for path in INDEXABLE_PATHS:
        alternates = "".join(
            f"    <xhtml:link rel=\"alternate\" hreflang={quoteattr(hreflang)} "
            f"href={quoteattr(href)}/>\n"
            for hreflang, href in alternate_links(path)
        )
        for locale in SUPPORTED_LOCALES:
            loc = escape(absolute_url(localized_path(path, locale)))
            entries.append(f"  <url>\n    <loc>{loc}</loc>\n{alternates}  </url>\n")

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:xhtml="http://www.w3.org/1999/xhtml">\n'
        f"{''.join(entries)}"
        "</urlset>\n"
    )
    return Response(
        content=xml, media_type="application/xml", headers=_CRAWLER_FILE_HEADERS
    )


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Point browsers and crawlers that ask for /favicon.ico at the icon."""
    from fastapi.responses import RedirectResponse, Response

    if settings.favicon_url:
        return RedirectResponse(
            url=settings.favicon_url, status_code=302, headers=_FAVICON_HEADERS
        )
    return Response(status_code=404)


@router.get("/", response_class=HTMLResponse)
async def home(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Home page."""
    user = await get_current_user(request, db)
    locations = await get_enabled_locations(db)

    # Beta mode check
    beta_locked = not has_beta_access(user)

    # Check for existing active reservation (to show notice instead of form)
    active_reservation = None
    recent_locations = []
    if user and not beta_locked:
        active_reservation = await get_user_active_reservation(user, db)
        enabled_codes = {loc.code for loc in locations}
        recent_locations = [
            code for code in await get_user_recent_locations(user, db)
            if code in enabled_codes
        ][:RECENT_LOCATIONS_LIMIT]

    # Fetch enabled maps for the reservation form
    from app.services.maps import get_selectable_maps
    maps = await get_selectable_maps(db)

    location_cities = {loc.code: loc.city or loc.code for loc in locations}

    from app.services.settings import get_reservation_settings
    res_settings = await get_reservation_settings(db)

    # Pre-fetch status so the client doesn't need a separate /api/status call
    initial_status = await get_status_snapshot(db)

    return templates.TemplateResponse(
        request,
        "home.html",
        {
            "user": user,
            "locations": locations,
            "maps": maps,
            "active_reservation": active_reservation,
            "cloud_configured": (
                settings.cloud_configured
                or any(item.get("instant_available") for item in initial_status.values())
                or getattr(request.app.state, "preview_reservation_form", False)
            ),
            "beta_mode": settings.beta_mode,
            "beta_locked": beta_locked,
            "ping_urls": {loc.code: url for loc in locations
                         if (url := (loc.ping_url or _ping_url(loc.provider, loc.provider_region)))},
            "approximate_pings": [loc.code for loc in locations
                                  if _ping_approximate(loc.provider, loc.provider_region)],
            "location_cities": location_cities,
            "recent_locations": recent_locations,
            "reservation_settings": res_settings,
            "hcaptcha_site_key": settings.hcaptcha_site_key if settings.hcaptcha_configured else "",
            "initial_status": initial_status,
        }
    )


@router.get("/reserve", response_class=HTMLResponse)
async def reserve_page(request: Request):
    """Redirect legacy reserve page to home."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/", status_code=301)


@router.get("/reservations/{reservation_id}", response_class=HTMLResponse)
async def reservation_status_page(
    request: Request,
    reservation_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Reservation status page."""
    user = await get_current_user(request, db)
    reservation = await get_reservation_by_id(reservation_id, db)

    if not reservation:
        return templates.TemplateResponse(
            request,
            "404.html",
            {"user": user},
            status_code=404,
        )

    # Check if user is owner (or admin)
    is_owner = user and (user.id == reservation.user_id or user.is_admin)
    if not is_owner:
        return templates.TemplateResponse(
            request,
            "404.html",
            {"user": user},
            status_code=404,
        )

    # For admins viewing another user's reservation, load the owner info
    owner_name = None
    if user.is_admin and reservation.user_id != user.id:
        from sqlalchemy.orm import selectinload
        await db.refresh(reservation, attribute_names=["user"])
        if reservation.user:
            owner_name = reservation.user.display_name

    # Look up location city name for display
    from app.models.instance import EnabledLocation
    loc_result = await db.execute(
        select(EnabledLocation).where(EnabledLocation.code == reservation.location)
    )
    loc_record = loc_result.scalar_one_or_none()
    location_display = loc_record.city if loc_record and loc_record.city else reservation.location

    from app.services.maps import get_map_download_url
    map_download_url = await get_map_download_url(
        reservation.current_map or reservation.first_map, db
    )

    from app.services.settings import get_reservation_settings
    reservation_settings = await get_reservation_settings(db)

    # How long the first start has been running, counted on the server so a
    # reload or a wrong client clock does not change when the page says it is
    # slow. A restart puts an active reservation back into provisioning, so
    # only reservations that never started count.
    start_wait_seconds = None
    if reservation.started_at is None:
        starts_at = reservation.starts_at
        if starts_at.tzinfo is None:
            starts_at = starts_at.replace(tzinfo=timezone.utc)
        start_wait_seconds = max(
            0, int((datetime.now(timezone.utc) - starts_at).total_seconds())
        )

    return templates.TemplateResponse(
        request,
        "status.html",
        {
            "user": user,
            "reservation": reservation,
            "is_owner": is_owner,
            "owner_name": owner_name,
            "location_display": location_display,
            "map_download_url": map_download_url,
            "auto_league_name": AUTO_LEAGUES.get(getattr(reservation, "auto_config_league", None) or ""),
            "reservation_settings": reservation_settings,
            "start_wait_seconds": start_wait_seconds,
            "end_reason_message": public_end_reason(
                reservation, reservation_settings["auto_end_minutes"]
            ),
        }
    )


@router.get("/my-reservations", response_class=HTMLResponse)
async def my_reservations_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """User's reservation history page."""
    user = await get_current_user(request, db)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url="/login", status_code=302)

    reservations = await get_user_reservations(user, db)

    # Build location code → city name map for display
    from app.models.instance import EnabledLocation
    loc_result = await db.execute(select(EnabledLocation))
    location_cities = {
        loc.code: loc.city or loc.code
        for loc in loc_result.scalars().all()
    }

    return templates.TemplateResponse(
        request,
        "my_reservations.html",
        {
            "user": user,
            "reservations": reservations,
            "location_cities": location_cities,
        }
    )


@router.get("/about", response_class=HTMLResponse)
async def about_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """About page."""
    from app.services.settings import get_reservation_settings
    user = await get_current_user(request, db)
    res_settings = await get_reservation_settings(db)
    return templates.TemplateResponse(
        request,
        "about.html",
        {
            "user": user,
            "reservation_settings": res_settings,
        }
    )


@router.get("/stats", response_class=HTMLResponse)
async def stats_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Stats page."""
    user = await get_current_user(request, db)
    return templates.TemplateResponse(
        request,
        "stats.html",
        {
            "user": user,
        }
    )


@router.get("/maps", response_class=HTMLResponse)
async def maps_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Public page listing the enabled maps with FastDL download links."""
    user = await get_current_user(request, db)

    from app.models.instance import GameMap
    from app.services.settings import get_fastdl_url

    result = await db.execute(
        select(GameMap)
        .where(GameMap.enabled == True)
        .order_by(func.lower(GameMap.name), GameMap.name)
    )
    listed_maps = result.scalars().all()

    fastdl = await get_fastdl_url(db)
    if not fastdl.endswith("/"):
        fastdl += "/"
    if fastdl.endswith("maps/"):
        fastdl = fastdl[:-5]  # strip trailing maps/ to avoid duplication

    maps_data = [
        {"name": m.name, "download_url": f"{fastdl}maps/{m.name}.bsp"}
        for m in listed_maps
    ]

    return templates.TemplateResponse(
        request,
        "maps.html",
        {
            "user": user,
            "maps": maps_data,
        }
    )


@router.get("/bans", response_class=HTMLResponse)
async def bans_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Public bans page."""
    user = await get_current_user(request, db)
    from app.models.user import User as UserModel
    result = await db.execute(
        select(UserModel).where(UserModel.is_banned == True)
    )
    banned_users = result.scalars().all()
    bans = [
        {
            "steam_id": u.steam_id,
            "display_name": u.display_name,
            "reason": u.ban_reason,
        }
        for u in banned_users
    ]
    return templates.TemplateResponse(
        request,
        "bans.html",
        {"user": user, "bans": bans},
    )


def _parse_reservation_id(value: str | None) -> int | None:
    """Return a usable reservation ID from a query value, or None."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if 0 < parsed < 2**63 else None


@router.get("/feedback", response_class=HTMLResponse)
async def feedback_page(
    request: Request,
    reservation: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """Feedback form for problem reports and suggestions."""
    from app.services.feedback import FEEDBACK_CATEGORIES, MAX_MESSAGE_LENGTH

    user = await get_current_user(request, db)
    can_submit = user is not None and not user.is_banned and has_beta_access(user)

    reservation_options = []
    preselected_id = None
    if can_submit:
        reservations = await get_user_reservations(user, db)
        requested_id = _parse_reservation_id(reservation)
        if requested_id is not None:
            if not any(r.id == requested_id for r in reservations):
                # Shortcuts can point at reservations older than the recent list.
                requested = await get_reservation_by_id(requested_id, db)
                if requested and requested.user_id == user.id:
                    reservations.append(requested)
            if any(r.id == requested_id for r in reservations):
                preselected_id = requested_id

        from app.models.instance import EnabledLocation
        loc_result = await db.execute(select(EnabledLocation))
        location_cities = {
            loc.code: loc.city or loc.code
            for loc in loc_result.scalars().all()
        }
        reservation_options = [
            {
                "id": r.id,
                "reservation_number": r.reservation_number,
                "city": location_cities.get(r.location, r.location),
                "created_at": r.created_at,
            }
            for r in reservations
        ]

    return templates.TemplateResponse(
        request,
        "feedback.html",
        {
            "user": user,
            "can_submit": can_submit,
            "reservations": reservation_options,
            "preselected_id": preselected_id,
            "categories": FEEDBACK_CATEGORIES,
            "max_length": MAX_MESSAGE_LENGTH,
        }
    )


from pathlib import Path as _Path

if _Path("templates/privacy.html").exists():
    @router.get("/privacy", response_class=HTMLResponse)
    async def privacy_page(
        request: Request,
        db: AsyncSession = Depends(get_db),
    ):
        """Privacy policy page."""
        user = await get_current_user(request, db)
        return templates.TemplateResponse(
            request,
            "privacy.html",
            {
                "user": user,
            }
        )


@router.get("/ping", response_class=HTMLResponse)
async def ping_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Ping test page — measure latency to each server location."""
    user = await get_current_user(request, db)
    locations = await get_enabled_locations(db)

    ping_locations = []
    for loc in locations:
        url = loc.ping_url or _ping_url(loc.provider, loc.provider_region)
        if url and (loc.ping_url or not _ping_approximate(loc.provider, loc.provider_region)):
            ping_locations.append({
                "code": loc.code,
                "name": loc.name,
                "city": loc.city or "",
                "country": loc.country or "",
                "continent": loc.continent or "",
                "ping_url": url,
            })

    return templates.TemplateResponse(
        request,
        "ping.html",
        {
            "user": user,
            "locations": ping_locations,
        }
    )


@router.get("/profile", response_class=HTMLResponse)
async def profile_page(
    request: Request,
    user: User = Depends(require_user_allow_banned),
    db: AsyncSession = Depends(get_db),
):
    """User profile page."""
    from datetime import datetime, timezone
    from app.services.rate_limit import get_user_reservation_counts
    from app.services.settings import get_rate_limit_settings, get_steam_trust_settings
    from app.services.reservation import get_user_active_reservation

    from app.services.rate_limit import get_user_daily_hours

    active_reservation = await get_user_active_reservation(user, db)
    hourly_total, _ = await get_user_reservation_counts(user.id, db, hours=1)
    daily_total, _ = await get_user_reservation_counts(user.id, db, hours=24)
    daily_hours_used = await get_user_daily_hours(user.id, db)
    rate_limits = await get_rate_limit_settings(db)
    steam_trust = await get_steam_trust_settings(db)

    # Compute account age in days
    age_days = None
    if user.steam_account_created_at is not None:
        created = user.steam_account_created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        age_days = (datetime.now(timezone.utc) - created).days

    return templates.TemplateResponse(
        request,
        "profile.html",
        {
            "user": user,
            "active_reservation": active_reservation,
            "hourly_count": hourly_total,
            "daily_count": daily_total,
            "daily_hours_used": round(daily_hours_used, 1),
            "rate_limits": rate_limits,
            "steam_trust": steam_trust,
            "age_days": age_days,
        }
    )
