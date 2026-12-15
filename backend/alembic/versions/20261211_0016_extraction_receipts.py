"""Bind owned ingestion to atomically persisted source evidence."""

from alembic import op
import sqlalchemy as sa


revision = "20261211_0016"
down_revision = "20261210_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ingestion_jobs", sa.Column("index_publication_digest", sa.String(64)))
    op.create_table(
        "extraction_receipts",
        sa.Column("job_id", sa.String(36), sa.ForeignKey("ingestion_jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("slot", sa.String(32), primary_key=True),
        sa.Column("reservation_id", sa.String(36), sa.ForeignKey("analysis_reservations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("snapshot_id", sa.String(36), sa.ForeignKey("metadata_snapshots.id", ondelete="CASCADE"), nullable=False),
        sa.Column("execution_generation", sa.BigInteger, nullable=False),
        sa.Column("source_fingerprint", sa.String(64), nullable=False),
        sa.Column("reused_cache", sa.Boolean, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("slot IN ('content_1', 'content_2')", name="extraction_receipt_content_slot"),
        sa.CheckConstraint("execution_generation > 0", name="extraction_receipt_positive_generation"),
    )


def downgrade() -> None:
    op.drop_table("extraction_receipts")
    op.drop_column("ingestion_jobs", "index_publication_digest")
