"""Custom MvM mission revision model."""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MvMMissionRevision(Base):
    """Validated custom vanilla MvM .pop revision scoped to one reservation."""

    __tablename__ = "mvm_mission_revisions"
    __table_args__ = (
        Index("ix_mvm_mission_revisions_res_created", "reservation_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reservation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("reservations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    revision_id: Mapped[str] = mapped_column(
        String(32), unique=True, nullable=False, index=True
    )
    map_name: Mapped[str] = mapped_column(String(64), nullable=False)
    display_label: Mapped[str] = mapped_column(String(128), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    wave_count: Mapped[int] = mapped_column(Integer, nullable=False)
    wavespawn_count: Mapped[int] = mapped_column(Integer, nullable=False)
    tank_count: Mapped[int] = mapped_column(Integer, nullable=False)
    warnings: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    # uploaded | selected | applied | restored | failed | quarantined
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="uploaded")
    failure_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    selected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @property
    def requires_confirmation(self) -> bool:
        return any(warning.get("requires_confirmation") for warning in self.warnings or [])
