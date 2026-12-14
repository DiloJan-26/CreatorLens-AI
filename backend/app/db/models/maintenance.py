"""Durable coordination for opportunistic maintenance passes."""

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class MaintenanceClaim(Base):
    __tablename__ = "maintenance_claims"
    __table_args__ = (CheckConstraint(
        "(token IS NULL AND lease_until IS NULL) OR (token IS NOT NULL AND lease_until IS NOT NULL)",
        name="maintenance_claim_has_lease",
    ),)

    scope: Mapped[str] = mapped_column(String(48), primary_key=True)
    token: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_allowed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cursors: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False)
