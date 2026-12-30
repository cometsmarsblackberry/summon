"""Database setup and session management."""

from pathlib import Path
from sqlalchemy import MetaData, event, inspect, text
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


class Base(DeclarativeBase):
    """Base class for all database models."""
    pass


settings = get_settings()

# Ensure data directory exists for SQLite
if settings.database_url.startswith("sqlite"):
    db_path = settings.database_url.split("///")[-1]
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

engine = create_async_engine(
    settings.database_url,
    echo=False,
)


if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite(dbapi_connection, _connection_record) -> None:
        """Tune every pooled SQLite connection for concurrent web traffic."""
        cursor = dbapi_connection.cursor()
        try:
            # WAL lets readers continue while player/status updates are written.
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=10000")
            cursor.execute("PRAGMA wal_autocheckpoint=1000")
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.execute("PRAGMA cache_size=-20000")  # 20 MiB per connection
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

async_session_maker = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def create_tables():
    """Create all database tables and run lightweight migrations.

    SQLite cannot relax a NOT NULL constraint in place.  Existing databases
    therefore need one table rebuild for Instant-only locations. Foreign-key
    checks are disabled only around that single transaction and are verified
    immediately afterwards.
    """
    # Database helpers and migration scripts may call this without importing
    # the web application first. Import the model package here so every
    # Declarative model is registered on Base.metadata before create_all.
    import app.models  # noqa: F401

    if settings.database_url.startswith("sqlite"):
        async with engine.connect() as conn:
            await conn.execute(text("PRAGMA foreign_keys=OFF"))
            await conn.commit()
            try:
                async with conn.begin():
                    await _create_and_migrate(conn)
            finally:
                await conn.execute(text("PRAGMA foreign_keys=ON"))
                await conn.commit()

            violations = (await conn.execute(text("PRAGMA foreign_key_check"))).all()
            if violations:
                raise RuntimeError(f"Database migration left foreign-key violations: {violations}")
        return

    async with engine.begin() as conn:
        await _create_and_migrate(conn)


async def _create_and_migrate(conn) -> None:
    """Run create_all and all additive/rebuild migrations in one transaction."""
    await conn.run_sync(Base.metadata.create_all)
    # Add columns that create_all won't add to existing tables
    await _migrate_add_column(conn, "game_maps", "in_league_rotation", "BOOLEAN DEFAULT 0")
    await _migrate_add_column(conn, "enabled_locations", "region_instance_limit", "INTEGER")
    await _migrate_add_column(conn, "enabled_locations", "subdivision", "VARCHAR(16)")
    # Steam trust fields on users
    await _migrate_add_column(conn, "users", "steam_account_created_at", "DATETIME")
    await _migrate_add_column(conn, "users", "tf2_playtime_hours", "INTEGER")
    await _migrate_add_column(conn, "users", "owns_tf2", "BOOLEAN")
    await _migrate_add_column(conn, "users", "has_vac_ban", "BOOLEAN")
    await _migrate_add_column(conn, "users", "profile_public", "BOOLEAN")
    await _migrate_add_column(conn, "users", "steam_data_updated_at", "DATETIME")
    await _migrate_add_column(conn, "reservations", "api_client_id", "VARCHAR(64)")
    await _migrate_add_column(conn, "reservations", "api_idempotency_digest", "VARCHAR(64)")
    await _migrate_add_column(conn, "reservations", "api_request_digest", "VARCHAR(64)")
    await _migrate_add_column(conn, "reservations", "provision_attempts", "INTEGER DEFAULT 0")
    await _migrate_add_column(conn, "reservations", "cloud_retry_pending", "BOOLEAN NOT NULL DEFAULT 0")
    await _migrate_add_column(conn, "reservations", "enable_direct_connect", "BOOLEAN DEFAULT 0")
    await _migrate_add_column(conn, "reservations", "enable_rcon", "BOOLEAN DEFAULT 0")
    await _migrate_add_column(conn, "reservations", "owner_rcon_password", "VARCHAR(32)")
    await _migrate_add_column(conn, "reservations", "config_file", "VARCHAR(64)")
    await _migrate_add_column(conn, "reservations", "auto_config", "BOOLEAN DEFAULT 0")
    await _migrate_add_column(conn, "reservations", "auto_config_league", "VARCHAR(16)")
    await _migrate_add_column(conn, "reservations", "enable_logs_tf_upload", "BOOLEAN DEFAULT 1")
    await _migrate_add_column(conn, "reservations", "enable_demos_tf_upload", "BOOLEAN DEFAULT 1")
    await _migrate_add_column(conn, "reservations", "enable_mge_logs_upload", "BOOLEAN DEFAULT 1")
    await _migrate_add_column(conn, "upload_links", "title", "VARCHAR(200)")
    await _migrate_upload_link_identity(conn)
    await _migrate_add_column(conn, "users", "ban_reason", "VARCHAR(255)")
    await _migrate_add_column(conn, "reservations", "plugin_api_key", "VARCHAR(64) DEFAULT ''")
    await _migrate_add_column(conn, "reservations", "mvm_mission_seq", "INTEGER NOT NULL DEFAULT 0")
    await _migrate_add_column(conn, "mvm_mission_revisions", "warnings", "JSON")
    await _migrate_add_column(conn, "users", "deleted_at", "DATETIME")
    # Provider priority: track which provider created each instance
    await _migrate_add_column(conn, "cloud_instances", "provider_code", "VARCHAR(32)")
    await _migrate_add_column(conn, "cloud_instances", "provider_region", "VARCHAR(32)")
    # Existing VMs may already have connected before this version started.
    await _migrate_add_column(conn, "cloud_instances", "agent_connect_deadline", "DATETIME")
    # Track actual end time for accurate daily hours calculation
    await _migrate_add_column(conn, "reservations", "ended_at", "DATETIME")
    # Why the reservation ended, shown on its page afterwards
    await _migrate_add_column(conn, "reservations", "end_reason", "VARCHAR(32)")
    # MOTD access token (unguessable URL)
    await _migrate_add_column(conn, "reservations", "motd_token", "VARCHAR(64) DEFAULT ''")
    # Add runtime-neutral connection fields, defaulting existing rows to cloud.
    await _migrate_add_column(
        conn, "reservations", "runtime_kind", "VARCHAR(16) NOT NULL DEFAULT 'cloud'"
    )
    await _migrate_add_column(conn, "reservations", "direct_ip", "VARCHAR(15)")
    await _migrate_add_column(conn, "reservations", "direct_port", "INTEGER")
    await _migrate_add_column(conn, "reservations", "direct_tv_port", "INTEGER")
    await conn.execute(text(
        "UPDATE reservations SET runtime_kind = 'cloud' "
        "WHERE runtime_kind IS NULL OR runtime_kind = ''"
    ))

    await _migrate_add_column(conn, "enabled_locations", "ping_url", "VARCHAR(512)")
    await _migrate_add_column(
        conn, "instant_hosts", "update_auto_drained", "BOOLEAN NOT NULL DEFAULT 0"
    )
    await _migrate_add_column(conn, "instant_hosts", "quarantined_until", "DATETIME")
    await _migrate_add_column(conn, "instant_hosts", "quarantine_reason", "TEXT")
    await _migrate_add_column(
        conn, "instant_hosts", "sdr_only", "BOOLEAN NOT NULL DEFAULT 0"
    )
    await _migrate_drop_column(conn, "game_maps", "is_default")
    await _migrate_enabled_locations_nullable(conn)
    await _migrate_instant_hosts_public_ipv4_nullable(conn)
    await _migrate_shared_container_image(conn)
    await _migrate_remove_onidel(conn)
    await _backfill_motd_tokens(conn)
    await _correct_sdr_source_tv_ports(conn)
    await _migrate_create_indexes(conn)


# Tables and columns that are allowed in migrations (prevents SQL injection)
_ALLOWED_TABLES = frozenset({
    "game_maps", "users", "reservations", "cloud_instances",
    "enabled_locations", "providers", "site_settings", "ping_submissions",
    "steam_trust_snapshots", "upload_links", "location_providers",
    "trivia_facts",
    "instant_hosts", "instant_slots", "instant_assignments",
    "mvm_mission_revisions",
})


async def _migrate_add_column(conn, table: str, column: str, column_def: str):
    """Add a column to an existing table if it doesn't exist (SQLite-safe)."""
    import re
    from sqlalchemy import text

    # Validate inputs against allowlist to prevent SQL injection
    if table not in _ALLOWED_TABLES:
        raise ValueError(f"Table '{table}' not in migration allowlist")
    if not re.match(r'^[a-z_][a-z0-9_]*$', column):
        raise ValueError(f"Invalid column name: '{column}'")
    if not re.match(r"^[A-Za-z0-9_ ()']+$", column_def):
        raise ValueError(f"Invalid column definition: '{column_def}'")

    result = await conn.execute(text(f"PRAGMA table_info({table})"))
    columns = [row[1] for row in result]
    if column not in columns:
        await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {column_def}"))



async def _migrate_drop_column(conn, table: str, column: str) -> None:
    """Drop a column the models no longer map, if it still exists."""
    import re

    if table not in _ALLOWED_TABLES:
        raise ValueError(f"Table '{table}' not in migration allowlist")
    if not re.match(r'^[a-z_][a-z0-9_]*$', column):
        raise ValueError(f"Invalid column name: '{column}'")

    columns = await conn.run_sync(
        lambda sync_conn: {c["name"] for c in inspect(sync_conn).get_columns(table)}
    )
    if column in columns:
        await conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))


async def _migrate_shared_container_image(conn) -> None:
    """Fold the per-provider and per-Instant-host images into one site setting.

    Prefer an explicitly saved Instant image, then the first nonempty provider
    image ordered by enabled status and display order.
    """
    existing = (await conn.execute(text(
        "SELECT value FROM site_settings WHERE key = 'container_image'"
    ))).scalar_one_or_none()
    if existing is None:
        image = (await conn.execute(text(
            "SELECT value FROM site_settings WHERE key = 'instant_container_image'"
        ))).scalar_one_or_none()
        provider_columns = await conn.run_sync(
            lambda sync_conn: {c["name"] for c in inspect(sync_conn).get_columns("providers")}
        )
        if not image and "container_image" in provider_columns:
            image = (await conn.execute(text(
                "SELECT container_image FROM providers WHERE container_image != '' "
                "ORDER BY enabled DESC, display_order LIMIT 1"
            ))).scalar_one_or_none()
        if image:
            await conn.execute(text(
                "INSERT INTO site_settings (key, value) VALUES ('container_image', :value)"
            ), {"value": image})
    await conn.execute(text(
        "DELETE FROM site_settings WHERE key = 'instant_container_image'"
    ))
    await _migrate_drop_column(conn, "providers", "container_image")
    await _migrate_drop_column(conn, "instant_hosts", "desired_image")


async def _backfill_motd_tokens(conn):
    """Generate motd_token for any reservations that don't have one."""
    import secrets
    from sqlalchemy import text

    rows = await conn.execute(
        text("SELECT id FROM reservations WHERE motd_token = '' OR motd_token IS NULL")
    )
    for (row_id,) in rows:
        token = secrets.token_urlsafe(32)
        await conn.execute(
            text("UPDATE reservations SET motd_token = :token WHERE id = :id"),
            {"token": token, "id": row_id},
        )


async def _correct_sdr_source_tv_ports(conn) -> None:
    """Repair SDR SourceTV ports persisted from TF2's misleading status output."""
    columns = await conn.run_sync(
        lambda sync_conn: {
            column["name"]
            for column in inspect(sync_conn).get_columns("reservations")
        }
    )
    required = {"sdr_ip", "sdr_port", "sdr_tv_port"}
    if not required.issubset(columns):
        return

    await conn.execute(text(
        "UPDATE reservations SET sdr_tv_port = sdr_port + 1 "
        "WHERE sdr_ip LIKE '169.254.%' AND sdr_port BETWEEN 1 AND 65534 "
        "AND (sdr_tv_port IS NULL OR sdr_tv_port != sdr_port + 1)"
    ))


async def _migrate_upload_link_identity(conn) -> None:
    """Collapse duplicate callbacks before enforcing one link per upload."""
    from app.models.upload_link import upload_link_identity

    indexes = await conn.run_sync(lambda sync: inspect(sync).get_indexes("upload_links"))
    if any(index["name"] == upload_link_identity.name and index["unique"] for index in indexes):
        return

    # Prefer the first report with a title if a concurrent summary fetch failed.
    await conn.execute(text("""
        DELETE FROM upload_links WHERE id NOT IN (
            SELECT COALESCE(MIN(CASE WHEN title IS NOT NULL THEN id END), MIN(id))
            FROM upload_links GROUP BY reservation_id, type, external_id
        )
    """))
    await conn.execute(CreateIndex(upload_link_identity, if_not_exists=True))


async def _migrate_create_indexes(conn) -> None:
    """Create indexes used by rate-limit and historical-stat queries."""
    for statement in (
        "CREATE INDEX IF NOT EXISTS ix_reservations_created_at ON reservations (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_reservations_user_created_at ON reservations (user_id, created_at)",
        "CREATE INDEX IF NOT EXISTS ix_reservations_status_created_at ON reservations (status, created_at)",
        "CREATE INDEX IF NOT EXISTS ix_reservations_runtime_kind ON reservations (runtime_kind)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_reservations_api_request "
        "ON reservations (api_client_id, user_id, api_idempotency_digest)",
    ):
        await conn.execute(text(statement))


async def _migrate_enabled_locations_nullable(conn) -> None:
    """Relax legacy cloud mapping columns for Instant-only locations.

    This is intentionally a data-preserving SQLite table rebuild. IDs (the
    location codes) and every existing value are copied verbatim. It runs in
    the surrounding startup transaction, so an interrupted migration leaves
    the original schema intact.
    """
    if not settings.database_url.startswith("sqlite"):
        return

    info = (await conn.execute(text("PRAGMA table_info(enabled_locations)"))).all()
    by_name = {row[1]: row for row in info}
    if not by_name:
        return
    if not by_name.get("provider", (None,) * 4)[3] and not by_name.get(
        "provider_region", (None,) * 4
    )[3]:
        return

    await conn.execute(text("DROP TABLE IF EXISTS enabled_locations__instant_migration"))
    await conn.execute(text("""
        CREATE TABLE enabled_locations__instant_migration (
            code VARCHAR(32) NOT NULL PRIMARY KEY,
            name VARCHAR(64) NOT NULL,
            provider VARCHAR(32) REFERENCES providers (code),
            provider_region VARCHAR(32),
            vultr_region VARCHAR(32),
            billing_model VARCHAR(32),
            city VARCHAR(64),
            country VARCHAR(64),
            continent VARCHAR(32),
            subdivision VARCHAR(64),
            recommended BOOLEAN,
            enabled BOOLEAN,
            display_order INTEGER,
            instance_plan VARCHAR(32),
            region_instance_limit INTEGER,
            ping_url VARCHAR(512)
        )
    """))

    ordered_columns = [
        "code", "name", "provider", "provider_region", "vultr_region",
        "billing_model", "city", "country", "continent", "subdivision",
        "recommended", "enabled", "display_order", "instance_plan",
        "region_instance_limit", "ping_url",
    ]
    columns = [column for column in ordered_columns if column in by_name]
    joined = ", ".join(columns)
    await conn.execute(text(
        f"INSERT INTO enabled_locations__instant_migration ({joined}) "
        f"SELECT {joined} FROM enabled_locations"
    ))
    await conn.execute(text("DROP TABLE enabled_locations"))
    await conn.execute(text(
        "ALTER TABLE enabled_locations__instant_migration RENAME TO enabled_locations"
    ))


async def _migrate_remove_onidel(conn) -> None:
    """Detach retired Onidel mappings after its VMs have been drained."""
    instance_id = (await conn.execute(text("""
        SELECT instance.id
        FROM cloud_instances AS instance
        LEFT JOIN enabled_locations AS location ON location.code = instance.location
        WHERE COALESCE(NULLIF(instance.provider_code, ''), location.provider) = 'onidel'
        LIMIT 1
    """))).scalar_one_or_none()
    if instance_id is not None:
        raise RuntimeError(
            "Onidel VMs are still tracked in the database. Start the previous "
            "Summon version and drain and delete all Onidel VMs before upgrading."
        )

    await conn.execute(text("DELETE FROM location_providers WHERE provider_code = 'onidel'"))
    await conn.execute(text("""
        UPDATE enabled_locations
        SET provider = NULL, provider_region = NULL, vultr_region = NULL,
            instance_plan = NULL, region_instance_limit = NULL
        WHERE provider = 'onidel'
    """))
    await conn.execute(text("DELETE FROM providers WHERE code = 'onidel'"))


async def _migrate_instant_hosts_public_ipv4_nullable(conn) -> None:
    """Allow pending Instant hosts to learn their IPv4 during enrollment."""
    dialect = conn.dialect.name
    if dialect == "postgresql":
        await conn.execute(text(
            "ALTER TABLE instant_hosts ALTER COLUMN public_ipv4 DROP NOT NULL"
        ))
        return
    if dialect != "sqlite":
        return

    info = (await conn.execute(text("PRAGMA table_info(instant_hosts)"))).all()
    by_name = {row[1]: row for row in info}
    if not by_name or not by_name.get("public_ipv4", (None,) * 4)[3]:
        return

    from app.models.instance import EnabledLocation
    from app.models.instant import InstantHost

    temporary_name = "instant_hosts__ipv4_migration"
    await conn.execute(text(f"DROP TABLE IF EXISTS {temporary_name}"))
    migration_metadata = MetaData()
    # Include the referenced table in the temporary metadata so SQLAlchemy can
    # compile the foreign key without creating or modifying that table.
    EnabledLocation.__table__.to_metadata(migration_metadata)
    migration_table = InstantHost.__table__.to_metadata(
        migration_metadata, name=temporary_name
    )
    create_sql = str(CreateTable(migration_table).compile(dialect=conn.dialect))
    await conn.execute(text(create_sql))

    target_columns = [column.name for column in InstantHost.__table__.columns]
    copied_columns = [column for column in target_columns if column in by_name]
    joined = ", ".join(copied_columns)
    await conn.execute(text(
        f"INSERT INTO {temporary_name} ({joined}) SELECT {joined} FROM instant_hosts"
    ))
    await conn.execute(text("DROP TABLE instant_hosts"))
    await conn.execute(text(
        f"ALTER TABLE {temporary_name} RENAME TO instant_hosts"
    ))
    for index in InstantHost.__table__.indexes:
        create_index_sql = str(CreateIndex(index).compile(dialect=conn.dialect))
        await conn.execute(text(create_index_sql))


async def get_db() -> AsyncSession:
    """Dependency for getting database sessions."""
    async with async_session_maker() as session:
        try:
            yield session
        finally:
            await session.close()
