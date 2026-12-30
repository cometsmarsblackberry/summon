"""FastAPI application entry point."""

import ipaddress
import logging
import os
import re
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import StarletteHTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import get_settings
from app.database import create_tables, async_session_maker
from app.models.instance import LocationProvider  # noqa: F401 — registers table with Base
from app.models.discord import (  # noqa: F401 — registers tables with Base
    DiscordActionToken,
    DiscordBookingDraft,
    DiscordInteractionReceipt,
    DiscordLink,
)
from app.models.setting import SiteSetting  # noqa: F401 — registers table with Base
from app.models.steam_trust_snapshot import SteamTrustSnapshot  # noqa: F401 — registers table with Base
from app.models.trivia import TriviaFact  # noqa: F401 — registers table with Base
from app.models.upload_link import UploadLink  # noqa: F401 — registers table with Base
from app.models.mvm_mission import MvMMissionRevision  # noqa: F401 — registers table with Base
from app.services import log_upload
from app.services.orchestrator import seed_default_locations
from app.static_assets import (
    FingerprintedStaticFiles,
    MUTABLE_STATIC_ASSET_PATHS,
    STABLE_STATIC_CACHE_CONTROL,
    STATIC_ROOT,
    static_asset_url,
)
from app.routers import api_v1, auth, reservations, status, internal, admin, pages, ping, motd, feedback, discord
from app.seo import (
    PublicUrlMiddleware,
    alternate_links,
    is_indexable_path,
    localized_path,
    split_locale_prefix,
)
from app.i18n import (
    get_locale,
    set_current_locale,
    make_translate_func,
    SUPPORTED_LOCALES,
    LOCALE_NAMES,
    LOCALE_COOKIE,
    DEFAULT_LOCALE,
)


settings = get_settings()

# Configure logging
_log_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_log_level = getattr(logging, settings.log_level.upper(), logging.INFO)

_WEBHOOK_URL_RE = re.compile(r"(/api/v\d+)?/webhooks/[^/\s\"']+/[^/\s\"'?]+")
_SENSITIVE_QUERY_RE = re.compile(r"([?&](?:token|code|access_token|refresh_token)=)[^&\s\"']+")


class _SecretRedactingFilter(logging.Filter):
    """Scrub Discord webhook/interaction tokens and OAuth codes from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            return True
        scrubbed = _WEBHOOK_URL_RE.sub(r"\1/webhooks/[REDACTED]/[REDACTED]", rendered)
        scrubbed = _SENSITIVE_QUERY_RE.sub(r"\1[REDACTED]", scrubbed)
        if scrubbed != rendered:
            record.msg = scrubbed
            record.args = ()
        return True


logging.basicConfig(
    level=_log_level,
    format=_log_format,
)

# httpx/httpcore log full request URLs at INFO, which would expose Discord
# interaction and webhook tokens.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_redacting_filter = _SecretRedactingFilter()
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_redacting_filter)

# Add rotating file handler
os.makedirs(settings.log_dir, exist_ok=True)
_file_handler = RotatingFileHandler(
    os.path.join(settings.log_dir, "app.log"),
    maxBytes=settings.log_max_bytes,
    backupCount=settings.log_backup_count,
)
_file_handler.setLevel(_log_level)
_file_handler.setFormatter(logging.Formatter(_log_format))
_file_handler.addFilter(_redacting_filter)
logging.getLogger().addHandler(_file_handler)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events."""
    import asyncio
    
    # Startup
    logger.info("Starting %s...", settings.site_name)
    
    # Create database tables
    await create_tables()
    logger.info("Database tables created")
    
    # Seed default providers (must run before locations due to FK)
    async with async_session_maker() as db:
        from app.services.orchestrator import seed_default_providers
        await seed_default_providers(db)
    
    # Seed default locations and maps
    async with async_session_maker() as db:
        await seed_default_locations(db)
        from app.services.orchestrator import seed_default_maps
        await seed_default_maps(db)

    # Seed location_providers from existing locations (one-time migration)
    async with async_session_maker() as db:
        from app.services.provider_priority import seed_location_providers
        await seed_location_providers(db)
    
    # Restore per-reservation expiry timers
    from app.services.timer import restore_expiry_timers
    await restore_expiry_timers()

    # A process can stop between committing a reservation and dispatching its
    # background task, or between retiring a failed VM (or falling back from
    # Instant) and starting its replacement. Resume pending work and expire
    # stale undispatched starts safely.
    from app.models.instant import InstantAssignment
    from app.models.reservation import EndReason, Reservation, ReservationStatus, RuntimeKind
    from app.services.booking import provision_reservation_background
    from app.services.booking_views import as_utc
    from app.services.reservation import end_reservation
    from datetime import datetime, timezone
    from sqlalchemy import select
    fallback_recovery_tasks: set[asyncio.Task] = set()
    now_utc = datetime.now(timezone.utc)
    fallback_ids: list[int] = []
    expired_pending_count = 0
    async with async_session_maker() as db:
        fallback_rows = await db.execute(
            select(Reservation)
            .outerjoin(
                InstantAssignment,
                InstantAssignment.reservation_id == Reservation.id,
            )
            .where(
                (
                    (Reservation.runtime_kind == RuntimeKind.CLOUD)
                    & Reservation.instance_id.is_(None)
                    & (
                        InstantAssignment.id.is_not(None)
                        | Reservation.cloud_retry_pending.is_(True)
                        | (Reservation.status == ReservationStatus.PENDING)
                    )
                )
                | (
                    (Reservation.runtime_kind == RuntimeKind.INSTANT)
                    & (Reservation.status == ReservationStatus.PENDING)
                    & InstantAssignment.closed_at.is_(None)
                    & (InstantAssignment.state == "claimed")
                ),
                Reservation.status.in_((
                    ReservationStatus.PENDING,
                    ReservationStatus.PROVISIONING,
                )),
            )
            .distinct()
        )
        for reservation in fallback_rows.scalars().all():
            if as_utc(reservation.ends_at) <= now_utc:
                await end_reservation(reservation, db, end_reason=EndReason.EXPIRED)
                expired_pending_count += 1
            else:
                fallback_ids.append(reservation.id)
    for reservation_id in fallback_ids:
        task = asyncio.create_task(provision_reservation_background(
            reservation_id, settings.database_url
        ))
        fallback_recovery_tasks.add(task)
        task.add_done_callback(fallback_recovery_tasks.discard)
    if expired_pending_count:
        logger.info("Expired %s stale pending reservation(s) on startup", expired_pending_count)
    if fallback_ids:
        logger.info(
            "Resumed %s interrupted cloud fallback(s), pending start(s), or boot retries",
            len(fallback_ids),
        )

    logger.info(f"Cloud provider configured: {settings.cloud_configured}")
    logger.info(f"Steam API configured: {settings.steam_configured}")
    logger.info("Beta mode: %s", settings.beta_mode)
    if settings.allow_legacy_internal_api_key:
        logger.warning(
            "Legacy INTERNAL_API_KEY fallback is enabled. "
            "Any leaked global plugin key can affect every reservation."
        )
    if settings.allow_legacy_agent_query_token:
        logger.warning(
            "Legacy agent query-string auth is enabled. "
            "Agent tokens may appear in URLs and intermediary logs."
        )
    if settings.beta_mode and not settings.admin_steam_id_list:
        if settings.beta_allowlist_steam_id_list:
            logger.warning(
                "BETA_MODE=true but ADMIN_STEAM_IDS is empty. "
                "Allowlisted users can reserve, but no one can access /admin."
            )
        else:
            logger.warning(
                "BETA_MODE=true but both ADMIN_STEAM_IDS and "
                "BETA_ALLOWLIST_STEAM_IDS are empty. No one will be able to "
                "reserve or access /admin until a SteamID is configured."
            )

    # Warm account-wide capacity data in the background. Public requests use
    # cached/local state and never wait for the cloud provider API.
    status.schedule_vultr_account_refresh()
    
    # Start background task for instance cleanup and sync
    async def cleanup_loop():
        from app.services.orchestrator import cleanup_expired_instances, sync_cloud_instances
        from app.models.reservation import EndReason, Reservation, ReservationStatus
        from app.routers.internal import clear_player_data
        from app.services import server_liveness
        from app.services.runtime import end_reservation_runtime
        from sqlalchemy import select
        from datetime import datetime, timedelta, timezone

        from app.services.settings import get_reservation_settings

        sync_counter = 0
        while True:
            try:
                destroyed = await cleanup_expired_instances()
                if destroyed > 0:
                    logger.info(f"Cleanup: destroyed {destroyed} expired instances")

                # Start the empty timer for game servers that stopped
                # responding, so the auto-end below covers them too.
                try:
                    await server_liveness.check_active_servers()
                except Exception:
                    logger.exception("Game server liveness check failed")

                # Auto-end empty reservations
                try:
                    async with async_session_maker() as settings_db:
                        res_settings = await get_reservation_settings(settings_db)
                    auto_end_minutes = res_settings["auto_end_minutes"]
                    cutoff = datetime.now(timezone.utc) - timedelta(minutes=auto_end_minutes)
                    async with async_session_maker() as db:
                        result = await db.execute(
                            select(Reservation).where(
                                Reservation.status == ReservationStatus.ACTIVE,
                                Reservation.empty_since != None,
                                Reservation.empty_since <= cutoff,
                            )
                        )
                        empty_reservations = list(result.scalars().all())

                        for reservation in empty_reservations:
                            end_reason = server_liveness.auto_end_reason(
                                reservation.reservation_number
                            )
                            logger.info(
                                f"Auto-ending reservation #{reservation.reservation_number} "
                                + (
                                    "(game server not responding; empty timer of "
                                    f"{auto_end_minutes} minutes ran out)"
                                    if end_reason == EndReason.UNRESPONSIVE
                                    else f"(empty for {auto_end_minutes}+ minutes)"
                                )
                            )
                            reservation.status = ReservationStatus.ENDED
                            reservation.ended_at = datetime.now(timezone.utc)
                            reservation.end_reason = end_reason
                            clear_player_data(reservation.reservation_number)
                            from app.services.timer import cancel_expiry_timer
                            cancel_expiry_timer(reservation.id)

                            await end_reservation_runtime(
                                reservation,
                                db,
                                was_active=True,
                                had_started=reservation.started_at is not None,
                            )

                        if empty_reservations:
                            await db.commit()

                except Exception as e:
                    logger.error(f"Auto-end error: {e}")

                # Sync with cloud providers every 5 minutes (every 5 iterations)
                sync_counter += 1
                if sync_counter >= 5:
                    sync_counter = 0
                    removed = await sync_cloud_instances()
                    if removed > 0:
                        logger.info(f"Sync: removed {removed} orphaned instance records")
            except Exception as e:
                logger.error(f"Cleanup error: {e}")
            await asyncio.sleep(60)  # Run every minute
    
    cleanup_task = asyncio.create_task(cleanup_loop())

    async def cloud_agent_deadline_loop():
        # Provider deletion can be slow. Keep it independent of Instant
        # heartbeats and the less frequent billing cleanup loop.
        while True:
            try:
                await internal.fail_stalled_cloud_starts()
            except Exception:
                logger.exception("Cloud agent connection deadline check failed")
            await asyncio.sleep(10)

    cloud_agent_task = asyncio.create_task(cloud_agent_deadline_loop())

    async def instant_heartbeat_loop():
        """Persist the 30-second offline transition and the Instant start deadline
        independently of cloud cleanup."""
        from app.models.instant import InstantHost
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import select

        while True:
            try:
                cutoff = datetime.now(timezone.utc) - timedelta(
                    seconds=settings.instant_host_offline_seconds
                )
                async with async_session_maker() as db:
                    result = await db.execute(select(InstantHost).where(
                        InstantHost.deleted_at.is_(None),
                        InstantHost.last_heartbeat_at.is_not(None),
                        InstantHost.last_heartbeat_at < cutoff,
                        InstantHost.health_status != "offline",
                    ))
                    stale_hosts = list(result.scalars().all())
                    for host in stale_hosts:
                        host.health_status = "offline"
                    if stale_hosts:
                        await db.commit()
                        logger.warning(
                            "instant_event=heartbeat_loss hosts=%s host_ids=%s",
                            len(stale_hosts),
                            ",".join(str(host.id) for host in stale_hosts),
                        )
            except Exception:
                logger.exception("Instant heartbeat monitor failed")
            try:
                from app.routers.internal import fail_stalled_instant_starts
                await fail_stalled_instant_starts()
            except Exception:
                logger.exception("Instant start deadline check failed")
            await asyncio.sleep(10)

    instant_heartbeat_task = asyncio.create_task(instant_heartbeat_loop())
    
    yield
    
    # Shutdown
    from app.services.discord_booking import cancel_background_tasks as cancel_discord_tasks
    from app.services.timer import cancel_all_expiry_timers
    cancel_all_expiry_timers()
    await cancel_discord_tasks()
    for task in fallback_recovery_tasks:
        task.cancel()
    if fallback_recovery_tasks:
        await asyncio.gather(*fallback_recovery_tasks, return_exceptions=True)
    cloud_agent_task.cancel()
    await asyncio.gather(cloud_agent_task, return_exceptions=True)
    await log_upload.cancel_all()
    retries = list(internal.cloud_retry_tasks)
    for task in retries:
        task.cancel()
    await asyncio.gather(*retries, return_exceptions=True)
    instant_heartbeat_task.cancel()
    try:
        await instant_heartbeat_task
    except asyncio.CancelledError:
        pass
    cleanup_task.cancel()
    try:
        await cleanup_task
    except asyncio.CancelledError:
        pass
    await status.stop_vultr_account_refresh()
    logger.info("Shutting down %s...", settings.site_name)


app = FastAPI(
    title=settings.site_name,
    description="On-demand TF2 server reservation system",
    version="0.9.2",
    lifespan=lifespan,
    # PublicUrlMiddleware removes trailing slashes with a relative redirect.
    # Starlette's version uses the Host header, which can name a proxy origin.
    redirect_slashes=False,
    docs_url="/docs" if settings.api_docs_enabled else None,
    redoc_url="/redoc" if settings.api_docs_enabled else None,
    openapi_url="/openapi.json" if settings.api_docs_enabled else None,
)

# Mount static files
app.mount(
    "/static",
    FingerprintedStaticFiles(directory=STATIC_ROOT),
    name="static",
)

# Include routers
app.include_router(api_v1.router)
app.include_router(auth.router)
app.include_router(pages.router)
app.include_router(reservations.router)
app.include_router(reservations.captcha_router)
app.include_router(status.router)
app.include_router(internal.router)
app.include_router(admin.router)
app.include_router(ping.router)
app.include_router(feedback.router)
app.include_router(motd.router)
app.include_router(discord.router)

_templates = Jinja2Templates(directory="templates")


# --- i18n middleware ---

class LocaleMiddleware(BaseHTTPMiddleware):
    """Set request.state.locale from cookie / Accept-Language header."""

    async def dispatch(self, request: Request, call_next):
        locale = get_locale(request)
        request.state.locale = locale
        set_current_locale(locale)
        response = await call_next(request)
        # Unprefixed pages pick their language from these request headers.
        if (
            getattr(request.state, "url_locale", None) is None
            and response.headers.get("content-type", "").startswith("text/html")
        ):
            response.headers.add_vary_header("Accept-Language")
            response.headers.add_vary_header("Cookie")
        return response


class CacheControlMiddleware(BaseHTTPMiddleware):
    """Revalidate stable assets and never cache dynamic responses or errors."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if "cache-control" not in response.headers:
            is_static_response = (
                request.url.path.startswith("/static/")
                and (
                    200 <= response.status_code < 300
                    or response.status_code == 304
                )
            )
            logical_path = request.url.path.removeprefix("/static/")
            if (
                is_static_response
                and logical_path not in MUTABLE_STATIC_ASSET_PATHS
            ):
                response.headers["Cache-Control"] = STABLE_STATIC_CACHE_CONTROL
            else:
                response.headers["Cache-Control"] = "no-store"
        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Apply a baseline set of browser hardening headers."""

    _CSP = (
        "default-src 'self'; "
        "base-uri 'self'; "
        "object-src 'none'; "
        "frame-ancestors 'none'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' "
        "https://js.hcaptcha.com https://hcaptcha.com https://*.hcaptcha.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.bunny.net https://hcaptcha.com https://*.hcaptcha.com; "
        "img-src 'self' data: https:; "
        "font-src 'self' data: https://fonts.bunny.net; "
        "connect-src 'self' https://api.hcaptcha.com https://hcaptcha.com https://*.hcaptcha.com; "
        "frame-src https://hcaptcha.com https://*.hcaptcha.com; "
        "form-action 'self' https://steamcommunity.com"
    )
    _CSP_SKIP_PREFIXES = ("/docs", "/redoc", "/openapi.json", "/static", "/motd")

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), geolocation=(), microphone=()",
        )

        if settings.base_url.startswith("https://"):
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )

        if not request.url.path.startswith(self._CSP_SKIP_PREFIXES):
            response.headers.setdefault("Content-Security-Policy", self._CSP)

        return response


class TrustedProxyHeadersMiddleware(BaseHTTPMiddleware):
    """Apply forwarded client IP headers only when the immediate peer is trusted."""

    def __init__(self, app: FastAPI, trusted_cidrs: list[str]):
        super().__init__(app)
        self._trusted_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for cidr in trusted_cidrs:
            try:
                self._trusted_networks.append(ipaddress.ip_network(cidr, strict=False))
            except ValueError:
                logger.warning("Ignoring invalid trusted proxy CIDR: %s", cidr)

    @staticmethod
    def _parse_ip(value: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
        if not value:
            return None
        try:
            return ipaddress.ip_address(value.strip())
        except ValueError:
            return None

    def _peer_is_trusted(self, host: str | None) -> bool:
        peer = self._parse_ip(host)
        return peer is not None and any(peer in network for network in self._trusted_networks)

    def _forwarded_client_ip(self, request: Request) -> str | None:
        forwarded_for = request.headers.get("x-forwarded-for")
        if forwarded_for:
            candidate = forwarded_for.split(",")[0].strip()
            if self._parse_ip(candidate):
                return candidate

        real_ip = request.headers.get("x-real-ip")
        if real_ip and self._parse_ip(real_ip):
            return real_ip.strip()

        return None

    async def dispatch(self, request: Request, call_next):
        client = request.client
        if client and self._peer_is_trusted(client.host):
            forwarded_ip = self._forwarded_client_ip(request)
            if forwarded_ip:
                request.scope["client"] = (forwarded_ip, client.port)

        return await call_next(request)


app.add_middleware(LocaleMiddleware)
# Outside LocaleMiddleware so the URL locale is known before get_locale, and
# inside the header middlewares so its redirects get the same headers.
app.add_middleware(PublicUrlMiddleware)
app.add_middleware(CacheControlMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    TrustedProxyHeadersMiddleware,
    trusted_cidrs=settings.trusted_proxy_cidr_list,
)


# Register i18n helpers as Jinja2 globals on every Templates instance used in the app
def _install_i18n_globals(templates: Jinja2Templates) -> None:
    """Add _(), get_locale, SUPPORTED_LOCALES, LOCALE_NAMES to a Jinja2 env."""
    env = templates.env

    # We use a Jinja2 context function so `_()` is request-aware
    from jinja2 import pass_context

    @pass_context
    def _translate(context, key: str, **kwargs):
        request = context.get("request")
        if request:
            locale = getattr(request.state, "locale", DEFAULT_LOCALE)
        else:
            locale = DEFAULT_LOCALE
        from app.i18n import translate
        return translate(key, locale, **kwargs)

    env.globals["_"] = _translate

    @pass_context
    def _lurl(context, path: str) -> str:
        """Link to ``path`` in the URL language of the current page."""
        request = context.get("request")
        url_locale = getattr(request.state, "url_locale", None) if request else None
        return localized_path(path, url_locale)

    @pass_context
    def _canonical_url(context) -> str:
        request = context.get("request")
        path = request.url.path if request else "/"
        return settings.base_url.rstrip("/") + _lurl(context, path)

    env.globals["lurl"] = _lurl
    env.globals["canonical_url"] = _canonical_url
    env.globals["alternate_links"] = alternate_links
    env.globals["is_indexable_path"] = is_indexable_path
    env.globals["SUPPORTED_LOCALES"] = SUPPORTED_LOCALES
    env.globals["LOCALE_NAMES"] = LOCALE_NAMES
    env.globals["DEFAULT_LOCALE"] = DEFAULT_LOCALE

    # Branding globals
    env.globals["site_name"] = settings.site_name
    env.globals["source_url"] = settings.source_url
    # MGE duel log uploads get their own toggle, named after the site and
    # linking to it, so people can look at the site before uploading there.
    from app.services.mge_logs import mge_logs_base_url, mge_logs_configured, mge_logs_site_label
    env.globals["mge_logs_enabled"] = mge_logs_configured()
    env.globals["mge_logs_label"] = mge_logs_site_label()
    env.globals["mge_logs_site_url"] = mge_logs_base_url()
    env.globals["base_url"] = settings.base_url
    env.globals["logo_url"] = settings.logo_url
    env.globals["favicon_url"] = settings.favicon_url
    env.globals["og_image_url"] = settings.og_image_url
    env.globals["discord_url"] = settings.discord_url
    env.globals["steam_group_url"] = settings.steam_group_url
    env.globals["contact_email"] = settings.contact_email
    env.globals["rules_url"] = settings.rules_url
    env.globals["login_image_url"] = settings.login_image_url
    env.globals["login_image_wide_url"] = settings.login_image_wide_url
    env.globals["privacy_available"] = Path("templates/privacy.html").exists()
    env.globals["static_asset"] = static_asset_url


# Install on all Jinja2Templates instances used across the app
_install_i18n_globals(_templates)
_install_i18n_globals(pages.templates)
_install_i18n_globals(admin.templates)
_install_i18n_globals(motd.templates)
_install_i18n_globals(discord.templates)


# --- Language switcher endpoint ---

@app.post("/set-language")
async def set_language(request: Request):
    """Set the language preference cookie."""
    from urllib.parse import urlparse

    form = await request.form()
    lang = str(form.get("lang", DEFAULT_LOCALE))
    if lang not in SUPPORTED_LOCALES:
        lang = DEFAULT_LOCALE

    # Only follow the Referer path when it belongs to the same origin;
    # otherwise an attacker-controlled Referer could redirect externally.
    redirect_to = "/"
    referer = request.headers.get("referer")
    if referer:
        parsed = urlparse(referer)
        base_parsed = urlparse(settings.base_url)
        if parsed.netloc == "" or parsed.netloc == base_parsed.netloc:
            # A single leading slash: "//host" would be protocol-relative.
            redirect_to = "/" + parsed.path.lstrip("/\\")
            # From a localized URL, go to the same page in the new language.
            url_locale, path = split_locale_prefix(redirect_to)
            if url_locale is not None and is_indexable_path(path):
                redirect_to = localized_path(path, lang)
            if parsed.query:
                redirect_to += f"?{parsed.query}"

    response = RedirectResponse(url=redirect_to, status_code=303)
    response.set_cookie(
        key=LOCALE_COOKIE,
        value=lang,
        max_age=60 * 60 * 24 * 365,  # 1 year
        httponly=False,
        samesite="lax",
    )
    return response


@app.exception_handler(404)
async def not_found_handler(request: Request, exc: StarletteHTTPException):
    """Custom 404 page."""
    if request.url.path.startswith(api_v1.PREFIX + "/"):
        return await http_exception_handler(request, exc)

    from app.routers.auth import get_current_user
    from app.database import async_session_maker

    async with async_session_maker() as db:
        user = await get_current_user(request, db)

    return _templates.TemplateResponse(
        request,
        "404.html",
        {"user": user},
        status_code=404,
    )


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "cloud_configured": settings.cloud_configured,
        "steam_configured": settings.steam_configured,
    }
