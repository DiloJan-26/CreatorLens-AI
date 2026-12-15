"""Add job execution authority and isolate owned vector publications.

Drain old writers before using the new authority fields. Legacy jobs receive
generation zero and no dates. Downgrade removes authority and publication
namespace metadata, so restore compatible index links or rebuild after downgrade.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261210_0015"
down_revision = "20261115_0014"
branch_labels = None
depends_on = None

ACTIVE = sa.text("status NOT IN ('READY', 'PARTIAL_READY', 'FAILED')")


def upgrade():
    op.add_column("ingestion_jobs", sa.Column("execution_generation", sa.BigInteger(), server_default="0", nullable=False))
    op.add_column("ingestion_jobs", sa.Column("lease_expires_at", sa.DateTime(timezone=True)))
    op.add_column("ingestion_jobs", sa.Column("execution_deadline_at", sa.DateTime(timezone=True)))
    with op.batch_alter_table("ingestion_jobs") as batch:
        batch.create_check_constraint("ingestion_execution_generation_nonnegative", "execution_generation >= 0")
        batch.create_check_constraint(
            "ingestion_lease_within_deadline",
            "lease_expires_at IS NULL OR (execution_deadline_at IS NOT NULL AND lease_expires_at <= execution_deadline_at)",
        )
    op.create_index("ix_ingestion_jobs_active_lease", "ingestion_jobs", ["lease_expires_at"],
                    postgresql_where=ACTIVE, sqlite_where=ACTIVE)
    op.add_column("evidence_chunks", sa.Column("publication_id", sa.String(36)))


def downgrade():
    # Older readers cannot validate namespaced points. Keep chunks and staged
    # Qdrant data for a verified rebuild using the earlier publication contract.
    op.execute("UPDATE evidence_chunks SET qdrant_point_id = NULL WHERE publication_id IS NOT NULL")
    op.drop_column("evidence_chunks", "publication_id")
    op.drop_index("ix_ingestion_jobs_active_lease", table_name="ingestion_jobs")
    with op.batch_alter_table("ingestion_jobs") as batch:
        batch.drop_constraint("ingestion_lease_within_deadline", type_="check")
        batch.drop_constraint("ingestion_execution_generation_nonnegative", type_="check")
        batch.drop_column("execution_deadline_at")
        batch.drop_column("lease_expires_at")
        batch.drop_column("execution_generation")
