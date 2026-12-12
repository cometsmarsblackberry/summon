"""Upload link model for logs.tf, demos.tf and MGE duel log uploads."""

import enum
from datetime import datetime
from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class UploadType(enum.Enum):
    """Type of upload."""
    LOG = "log"
    DEMO = "demo"
    MGE_LOG = "mge_log"


class UploadLink(Base):
    """Link to a logs.tf or demos.tf upload for a reservation."""

    __tablename__ = "upload_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reservation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("reservations.id"), nullable=False, index=True
    )
    type: Mapped[UploadType] = mapped_column(
        Enum(UploadType), nullable=False
    )
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    url: Mapped[str] = mapped_column(String(256), nullable=False)
    # Short description from the log site, e.g. "Alice 20–15 Bob · Badlands Middle".
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    reservation: Mapped["Reservation"] = relationship("Reservation", back_populates="upload_links")

    def __repr__(self) -> str:
        return f"<UploadLink {self.type.value}:{self.external_id}>"


upload_link_identity = Index(
    "uq_upload_links_reservation_type_external_id",
    UploadLink.reservation_id, UploadLink.type, UploadLink.external_id,
    unique=True,
)
