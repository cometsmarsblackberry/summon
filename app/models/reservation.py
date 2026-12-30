"""Reservation model for server bookings."""

import enum
from datetime import datetime
from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class ReservationStatus(enum.Enum):
    """Reservation lifecycle states."""
    PENDING = "pending"           # Just created, waiting to provision
    PROVISIONING = "provisioning" # Instance being created
    ACTIVE = "active"             # Server running and ready
    ENDING = "ending"             # Graceful shutdown in progress
    ENDED = "ended"               # Successfully completed
    FAILED = "failed"             # Provisioning failed
    CANCELLED = "cancelled"       # User cancelled before start
    NO_SHOW = "no_show"           # Ended due to no players joining


class EndReason:
    """Why a reservation ended, stored in Reservation.end_reason.

    Plain strings rather than a database enum so new reasons need no
    migration. Reservations that ended before this was recorded have none.
    """

    OWNER = "owner"                      # Ended on the website by its owner
    OWNER_IN_GAME = "owner_in_game"      # Ended with !end on the server
    ADMIN = "admin"                      # Ended on the website by an admin
    EXPIRED = "expired"                  # Reached its scheduled end time
    EMPTY = "empty"                      # Server stayed empty too long
    UNRESPONSIVE = "unresponsive"        # Server stopped responding too long
    SERVER_REMOVED = "server_removed"    # Its server was destroyed under it
    ACCOUNT_DELETED = "account_deleted"  # Owner deleted their account


class RuntimeKind(enum.Enum):
    """Runtime backing a reservation."""

    CLOUD = "cloud"
    INSTANT = "instant"


class Reservation(Base):
    """Server reservation record."""
    
    __tablename__ = "reservations"
    __table_args__ = (
        Index("ix_reservations_created_at", "created_at"),
        Index("ix_reservations_user_created_at", "user_id", "created_at"),
        Index("ix_reservations_status_created_at", "status", "created_at"),
        Index(
            "uq_reservations_api_request", "api_client_id", "user_id",
            "api_idempotency_digest", unique=True,
        ),
    )
    
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reservation_number: Mapped[int] = mapped_column(
        Integer, unique=True, nullable=False, index=True
    )
    
    # Owner (nullable: set to NULL on account deletion to anonymize)
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, index=True
    )

    # Null for browser bookings. The request identity survives retries and
    # token rotation without storing the caller's raw idempotency key.
    api_client_id: Mapped[str | None] = mapped_column(String(64))
    api_idempotency_digest: Mapped[str | None] = mapped_column(String(64))
    api_request_digest: Mapped[str | None] = mapped_column(String(64))
    
    # Location
    location: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    
    # Cloud instance (nullable until provisioned)
    instance_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Runtime selection. Existing rows are migrated to cloud. Instant
    # reservations deliberately leave instance_id unset and are linked through
    # their active InstantAssignment instead.
    runtime_kind: Mapped[RuntimeKind] = mapped_column(
        Enum(
            RuntimeKind,
            values_callable=lambda values: [value.value for value in values],
            native_enum=False,
        ),
        default=RuntimeKind.CLOUD,
        nullable=False,
        index=True,
    )
    
    # Timing
    starts_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    
    # Credentials (auto-generated). The plugin reports the server and SourceTV
    # passwords when they change on the server, so those two hold the server's
    # current values. Owners may set up to 64 characters. SQLite does not
    # enforce the lengths, so existing databases need no migration.
    password: Mapped[str] = mapped_column(String(64), nullable=False)
    rcon_password: Mapped[str] = mapped_column(String(16), nullable=False)
    tv_password: Mapped[str] = mapped_column(String(64), nullable=False)
    
    # Server config
    first_map: Mapped[str] = mapped_column(String(64), nullable=False, default="cp_badlands")
    server_config_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    whitelist_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The config the server last reported loading, or the one to load at
    # startup.
    config_file: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # With Auto, the plugin picks and loads configs itself, and reports
    # whether Auto is still on. auto_config_league is the region's league,
    # an AUTO_LEAGUES key, kept for every reservation so Auto can be turned
    # on later.
    auto_config: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_config_league: Mapped[str | None] = mapped_column(String(16), nullable=True)
    auto_end: Mapped[bool] = mapped_column(Boolean, default=True)
    enable_direct_connect: Mapped[bool] = mapped_column(Boolean, default=False)
    # Restricted RCON for the owner's remote tools, such as lobby sites. Every
    # direct-connect reservation has it, and only those: RCON is TCP, which
    # SDR does not carry. The agent's gateway checks owner_rcon_password;
    # rcon_password above stays private.
    enable_rcon: Mapped[bool] = mapped_column(Boolean, default=False)
    owner_rcon_password: Mapped[str | None] = mapped_column(String(32), nullable=True)
    enable_logs_tf_upload: Mapped[bool] = mapped_column(Boolean, default=True)
    enable_demos_tf_upload: Mapped[bool] = mapped_column(Boolean, default=True)
    # MGE duel logs, uploaded to the site set by MGE_LOGS_URL.
    enable_mge_logs_upload: Mapped[bool] = mapped_column(Boolean, default=True)

    # Per-reservation API key for plugin→backend communication
    plugin_api_key: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # Commands must remain newer than those seen by a running game server
    # across web process restarts, including commands still in flight.
    mvm_mission_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # MOTD page access token (unguessable URL)
    motd_token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)

    # For logs.tf integration
    logsecret: Mapped[str] = mapped_column(String(32), nullable=False)
    
    # Status
    status: Mapped[ReservationStatus] = mapped_column(
        Enum(ReservationStatus), default=ReservationStatus.PENDING, nullable=False, index=True
    )
    failure_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    provision_attempts: Mapped[int] = mapped_column(Integer, default=0)
    # A failed VM has been retired, but its replacement attempt hasn't begun.
    cloud_retry_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    
    # SDR (Steam Datagram Relay) connection info - what players connect to
    sdr_ip: Mapped[str | None] = mapped_column(String(15), nullable=True)
    sdr_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sdr_tv_port: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Infrastructure-neutral direct connection details. Cloud reservations
    # normally use 27015/27020; Instant slots use their generated host ports.
    direct_ip: Mapped[str | None] = mapped_column(String(15), nullable=True)
    direct_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    direct_tv_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    
    # Current map (updated during heartbeat)
    current_map: Mapped[str | None] = mapped_column(String(64), nullable=True)
    
    # Server actually started (when status changed to ACTIVE)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # When the reservation actually ended (early end, expiry, auto-end, etc.)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Why it ended (an EndReason value); shown to the owner afterwards
    end_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    
    # Player tracking
    player_joined: Mapped[bool] = mapped_column(Boolean, default=False)
    peak_player_count: Mapped[int] = mapped_column(Integer, default=0)
    empty_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    
    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    
    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="reservations")
    cloud_instance: Mapped["CloudInstance"] = relationship(
        "CloudInstance",
        primaryjoin="Reservation.instance_id == foreign(CloudInstance.id)",
        uselist=False,
        viewonly=True,
    )
    upload_links: Mapped[list["UploadLink"]] = relationship(
        "UploadLink", back_populates="reservation", order_by="UploadLink.created_at"
    )
    instant_assignments: Mapped[list["InstantAssignment"]] = relationship(
        "InstantAssignment",
        back_populates="reservation",
        order_by="InstantAssignment.generation",
    )
    
    def __repr__(self) -> str:
        return f"<Reservation #{self.reservation_number} @ {self.location}>"
    
    @property
    def is_active(self) -> bool:
        """Check if reservation is currently active."""
        return self.status == ReservationStatus.ACTIVE
    
    @property
    def can_be_ended(self) -> bool:
        """Check if reservation can be ended by user."""
        return self.status in (ReservationStatus.ACTIVE, ReservationStatus.PROVISIONING)
