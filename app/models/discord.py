"""Models for the Discord /summon booking pilot."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class DiscordLink(Base):
    """One-to-one verified link between a Discord user and a Summon Steam user.

    No Discord OAuth access or refresh tokens are stored.
    """

    __tablename__ = "discord_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    link_id: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    discord_user_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    discord_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), unique=True, nullable=False, index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False,
    )


class DiscordActionToken(Base):
    """Short-lived single-use browser token issued from a signed Discord interaction."""

    __tablename__ = "discord_action_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    discord_user_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    guild_id: Mapped[str] = mapped_column(String(32), nullable=False)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False,
    )


class DiscordBookingDraft(Base):
    """Short-lived reservation preview/confirmation draft for Discord bookings."""

    __tablename__ = "discord_booking_drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    link_id: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True,
    )
    discord_user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    guild_id: Mapped[str] = mapped_column(String(32), nullable=False)
    location: Mapped[str] = mapped_column(String(32), nullable=False)
    first_map: Mapped[str] = mapped_column(String(64), nullable=False)
    config_file: Mapped[str | None] = mapped_column(String(64), nullable=True)
    uploads_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    state: Mapped[str] = mapped_column(String(24), default="preview", nullable=False)
    captcha_token_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    reservation_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("reservations.id"), nullable=True,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False,
    )


class DiscordInteractionReceipt(Base):
    """Deduplication receipt for signed Discord interaction deliveries."""

    __tablename__ = "discord_interaction_receipts"

    interaction_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, index=True,
    )
