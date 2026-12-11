from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ExtractionReceipt(Base):
    __tablename__ = "extraction_receipts"
    __table_args__ = (
        CheckConstraint("slot IN ('content_1', 'content_2')", name="extraction_receipt_content_slot"),
        CheckConstraint("execution_generation > 0", name="extraction_receipt_positive_generation"),
    )

    job_id: Mapped[str] = mapped_column(ForeignKey("ingestion_jobs.id", ondelete="CASCADE"), primary_key=True)
    slot: Mapped[str] = mapped_column(String(32), primary_key=True)
    reservation_id: Mapped[str] = mapped_column(ForeignKey("analysis_reservations.id", ondelete="CASCADE"), nullable=False)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("metadata_snapshots.id", ondelete="CASCADE"), nullable=False)
    execution_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    reused_cache: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
