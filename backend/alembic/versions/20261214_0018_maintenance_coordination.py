"""Coordinate opportunistic maintenance across the API and workers."""

from alembic import op
import sqlalchemy as sa


revision = "20261214_0018"
down_revision = "20261211_0017"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_ingestion_jobs_active_recovery", "ingestion_jobs", "status NOT IN ('READY', 'PARTIAL_READY', 'FAILED')"),
    ("ix_provider_operations_pending_recovery", "provider_operations", "state IN ('admitted', 'running')"),
    ("ix_analysis_reservations_held_recovery", "analysis_reservations",
     "state IN ('reserved','processing','needs_reconciliation')"),
)


def upgrade() -> None:
    op.create_table(
        "maintenance_claims",
        sa.Column("scope", sa.String(48), primary_key=True),
        sa.Column("token", sa.String(36)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("next_allowed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cursors", sa.JSON(), nullable=False),
        sa.CheckConstraint(
            "(token IS NULL AND lease_until IS NULL) OR (token IS NOT NULL AND lease_until IS NOT NULL)",
            name="maintenance_claim_has_lease",
        ),
    )
    for name, table, predicate in INDEXES:
        op.create_index(name, table, ["id"], postgresql_where=sa.text(predicate), sqlite_where=sa.text(predicate))


def downgrade() -> None:
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
    op.drop_table("maintenance_claims")
