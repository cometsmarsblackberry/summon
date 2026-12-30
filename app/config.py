"""Application configuration using pydantic-settings."""

import re
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""
    
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )
    
    # Database - use absolute path for Docker volume mount
    database_url: str = "sqlite+aiosqlite:////data/reserve.db"
    
    # Security
    secret_key: str = "change-me-to-a-random-secret-key"
    
    # Cloud Providers
    vultr_api_key: str = ""
    gcore_api_key: str = ""
    gcore_project_id: int = 0
    zenlayer_access_key_id: str = ""
    zenlayer_access_key_password: str = ""
    
    # Steam
    steam_api_key: str = ""
    
    # hCaptcha (optional)
    hcaptcha_site_key: str = ""
    hcaptcha_secret_key: str = ""

    # Discord webhook notified of new feedback (optional)
    discord_feedback_webhook_url: str = ""

    # Discord /summon booking pilot (disabled by default; separate from feedback webhook)
    discord_booking_enabled: bool = False
    discord_application_id: str = ""
    discord_public_key: str = ""
    discord_client_secret: str = Field(default="", repr=False, exclude=True)
    discord_allowed_guild_ids: str = ""
    discord_api_base_url: str = "https://discord.com/api/v10"
    discord_oauth_authorize_url: str = "https://discord.com/oauth2/authorize"
    
    # Base URL for callbacks
    base_url: str = "http://localhost:8000"

    # API docs exposure. Defaults to enabled on localhost and disabled elsewhere.
    expose_api_docs: bool | None = None

    # Private reservation API. Validate the JSON in api_auth so bad integration
    # configuration disables API access without taking down the website.
    api_clients: str = Field(default="[]", repr=False, exclude=True)
    
    # Admin Steam IDs (comma-separated)
    admin_steam_ids: str = ""
    
    # Beta mode - only admins and allowlisted users can use the site
    beta_mode: bool = True

    # Non-admin Steam IDs allowed to use the site while beta mode is enabled
    beta_allowlist_steam_ids: str = ""

    # Reverse proxy handling
    trusted_proxy_cidrs: str = "127.0.0.1/32,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
    
    # Branding
    site_name: str = "Summon"
    source_url: str = "https://github.com/cometsmarsblackberry/summon"
    logo_url: str = ""
    favicon_url: str = ""
    og_image_url: str = ""
    discord_url: str = ""
    steam_group_url: str = ""
    contact_email: str = ""
    rules_url: str = ""
    login_image_url: str = ""
    login_image_wide_url: str = ""
    custom_config_prefixes: str = ""

    # TF2 Server settings
    fastdl_url: str = "https://fastdl.serveme.tf/"
    # TF2 container image for cloud servers and Instant hosts alike. Fallback
    # default; administrators can change it from the admin settings.
    container_image: str = "ghcr.io/cometsmarsblackberry/tf2-summon/i386:nightly"
    tf2_hostname_format: str = "{site_name} #{number} | {location_city}"

    # Agent heartbeat interval (system stats update frequency)
    agent_heartbeat_interval_sec: int = 10

    # Enable operator-owned Instant hosts through the environment or admin settings.
    instant_hosts_enabled: bool = False
    instant_host_offline_seconds: int = 30
    # How long a host stays out of scheduling after a host-level start failure
    # (Podman, disk, image, ...). Administrators can clear it sooner.
    instant_host_quarantine_seconds: int = 600
    # An Instant start that has not reported ready this long after its slot was
    # claimed is abandoned and the reservation moves to another host or to
    # cloud.
    instant_start_timeout_seconds: int = 180
    instant_protocol_min: int = 1
    instant_protocol_max: int = 1
    agent_version: str = "0.2.12"
    
    # Reservation defaults
    max_duration_hours: int = 4  # Max reservation duration in hours
    auto_end_minutes: int = 30  # Auto-end server after this many minutes empty

    # Rate limiting
    rate_limit_per_user_hour: int = 3  # Max reservations per user per hour
    rate_limit_admin_per_hour: int = 10  # Max reservations per admin per hour (more lax)
    rate_limit_failed_multiplier: int = 2  # Failed reservations count as N towards limit
    rate_limit_site_provisioning_max: int = 10  # Max concurrent provisioning reservations
    rate_limit_per_user_day: int = 10
    rate_limit_admin_per_day: int = 50
    rate_limit_sitewide_per_hour: int = 30
    rate_limit_sitewide_per_day: int = 150
    daily_hours_limit: int = 12  # Max reservation hours per user per day (0 = disabled)

    # Provisioning retry
    max_provision_attempts: int = 3

    # Circuit breaker - halt provisioning when too many failures occur
    circuit_breaker_window_minutes: int = 15  # Look at failures in this window
    circuit_breaker_threshold: int = 5  # Trip after this many failures in the window
    circuit_breaker_cooldown_minutes: int = 10  # Stay tripped until this long after last failure
    
    # Internal API key for plugin→backend communication
    internal_api_key: str = ""
    allow_legacy_internal_api_key: bool = False
    allow_legacy_agent_query_token: bool = False

    # TF2 API keys (passed through to container for log/demo uploads)
    demos_tf_apikey: str = ""
    logs_tf_apikey: str = ""

    # Base URL and upload key for the MGE duel log site (summon-logs).
    # Set both to make the MGE upload toggle available on reservations.
    mge_logs_url: str = ""
    mge_logs_apikey: str = ""

    # IPinfo token for geolocation (optional — ping submissions work without it)
    ipinfo_token: str = ""

    # SSH public key for debugging access to cloud instances (optional)
    ssh_pubkey: str = ""

    # S3-compatible storage for server logs (optional)
    s3_endpoint: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_bucket: str = ""
    s3_region: str = ""

    # Custom MvM missions
    mvm_missions_dir: str = ""
    mvm_custom_missions_allow_instant: bool = False

    # Logging
    log_dir: str = "/data/logs"
    log_level: str = "INFO"
    log_max_bytes: int = 10 * 1024 * 1024  # 10 MB per log file
    log_backup_count: int = 5  # Keep 5 rotated files
    
    @property
    def admin_steam_id_list(self) -> list[str]:
        """Get list of admin Steam IDs."""
        return [sid.strip() for sid in self.admin_steam_ids.split(",") if sid.strip()]

    @property
    def beta_allowlist_steam_id_list(self) -> list[str]:
        """Get list of non-admin Steam IDs allowed during beta mode."""
        return [
            sid.strip()
            for sid in self.beta_allowlist_steam_ids.split(",")
            if sid.strip()
        ]

    @property
    def trusted_proxy_cidr_list(self) -> list[str]:
        """Get list of trusted reverse-proxy CIDRs."""
        return [cidr.strip() for cidr in self.trusted_proxy_cidrs.split(",") if cidr.strip()]
    
    @property
    def hcaptcha_configured(self) -> bool:
        """Check if hCaptcha is configured."""
        return bool(self.hcaptcha_site_key) and bool(self.hcaptcha_secret_key)

    @property
    def discord_feedback_webhook_configured(self) -> bool:
        """Check if the feedback Discord webhook is configured."""
        return bool(self.discord_feedback_webhook_url)

    @property
    def discord_allowed_guild_id_set(self) -> frozenset[str]:
        """Parse comma-separated Discord guild snowflakes allowed for the pilot."""
        guilds = set()
        for item in self.discord_allowed_guild_ids.split(","):
            guild_id = item.strip()
            if _SNOWFLAKE_RE.fullmatch(guild_id):
                guilds.add(guild_id)
        return frozenset(guilds)

    @property
    def discord_booking_configured(self) -> bool:
        """Check if the Discord booking pilot is enabled and validly configured."""
        return bool(
            self.discord_booking_enabled
            and _SNOWFLAKE_RE.fullmatch(self.discord_application_id.strip())
            and _ED25519_PUBKEY_HEX_RE.fullmatch(self.discord_public_key.strip())
            and self.discord_client_secret.strip()
            and self.discord_allowed_guild_id_set
        )

    @property
    def vultr_configured(self) -> bool:
        """Check if Vultr API is configured."""
        return bool(self.vultr_api_key)

    @property
    def gcore_configured(self) -> bool:
        """Check if Gcore API is configured."""
        return bool(self.gcore_api_key) and bool(self.gcore_project_id)

    @property
    def zenlayer_configured(self) -> bool:
        """Check if Zenlayer API is configured."""
        return bool(self.zenlayer_access_key_id) and bool(self.zenlayer_access_key_password)

    @property
    def cloud_configured(self) -> bool:
        """Check if any cloud provider is configured."""
        return (
            self.vultr_configured
            or self.gcore_configured
            or self.zenlayer_configured
        )
    
    @property
    def steam_configured(self) -> bool:
        """Check if Steam API is configured."""
        return bool(self.steam_api_key)

    @property
    def api_docs_enabled(self) -> bool:
        """Return whether FastAPI docs should be exposed."""
        if self.expose_api_docs is not None:
            return self.expose_api_docs
        return self.base_url.startswith("http://localhost")


_DEFAULT_SECRET_KEY = "change-me-to-a-random-secret-key"
_SNOWFLAKE_RE = re.compile(r"^[0-9]{17,20}$")
_ED25519_PUBKEY_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    s = Settings()
    if s.secret_key == _DEFAULT_SECRET_KEY:
        import warnings
        warnings.warn(
            "SECURITY: Running with the default SECRET_KEY. "
            "Set a random SECRET_KEY in your .env file. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\"",
            stacklevel=2,
        )
        # In production (non-localhost base_url), refuse to start
        if not s.base_url.startswith("http://localhost"):
            raise SystemExit(
                "FATAL: Refusing to start with default SECRET_KEY in production. "
                "Set SECRET_KEY in your .env file."
            )
    return s
