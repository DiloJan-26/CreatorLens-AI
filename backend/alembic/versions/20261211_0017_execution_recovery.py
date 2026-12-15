"""Persist dispatch eligibility and the original extraction generation."""

from alembic import op
import sqlalchemy as sa


revision = "20261211_0017"
down_revision = "20261211_0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("dispatch_outbox", sa.Column("next_attempt_at", sa.DateTime(timezone=True)))
    op.create_index("ix_dispatch_outbox_due", "dispatch_outbox", ["state", "next_attempt_at", "created_at"])
    with op.batch_alter_table("ingestion_jobs") as batch:
        batch.add_column(sa.Column("extraction_generation", sa.BigInteger()))
        batch.create_check_constraint(
            "extraction_generation_within_execution",
            "extraction_generation IS NULL OR (extraction_generation > 0 AND extraction_generation <= execution_generation)",
        )


def downgrade() -> None:
    op.execute("UPDATE dispatch_outbox SET state = 'pending' WHERE state IN ('publishing', 'uncertain')")
    with op.batch_alter_table("ingestion_jobs") as batch:
        batch.drop_constraint("extraction_generation_within_execution", type_="check")
        batch.drop_column("extraction_generation")
    op.drop_index("ix_dispatch_outbox_due", table_name="dispatch_outbox")
    op.drop_column("dispatch_outbox", "next_attempt_at")
