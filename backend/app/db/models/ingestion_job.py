from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


ACTIVE_JOB_PREDICATE = text(
    "status NOT IN ('READY', 'PARTIAL_READY', 'FAILED')"
)


class IngestionJob(Base):
    __tablename__ = "ingestion_jobs"
    __table_args__ = (
        CheckConstraint("execution_generation >= 0", name="ingestion_execution_generation_nonnegative"),
        CheckConstraint(
            "extraction_generation IS NULL OR (extraction_generation > 0 AND extraction_generation <= execution_generation)",
            name="extraction_generation_within_execution",
        ),
        CheckConstraint(
            "lease_expires_at IS NULL OR (execution_deadline_at IS NOT NULL AND lease_expires_at <= execution_deadline_at)",
            name="ingestion_lease_within_deadline",
        ),
        Index(
            "ix_ingestion_jobs_active_lease", "lease_expires_at",
            postgresql_where=ACTIVE_JOB_PREDICATE, sqlite_where=ACTIVE_JOB_PREDICATE,
        ),
        Index("ix_ingestion_jobs_active_recovery", "id",
              postgresql_where=ACTIVE_JOB_PREDICATE, sqlite_where=ACTIVE_JOB_PREDICATE),
        Index(
            "uq_ingestion_jobs_active_project",
            "project_id",
            unique=True,
            postgresql_where=ACTIVE_JOB_PREDICATE,
            sqlite_where=ACTIVE_JOB_PREDICATE,
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    celery_task_id: Mapped[str | None] = mapped_column(
        String(128),
        unique=True,
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    execution_generation: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    extraction_generation: Mapped[int | None] = mapped_column(BigInteger)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    execution_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    index_publication_digest: Mapped[str | None] = mapped_column(String(64))

