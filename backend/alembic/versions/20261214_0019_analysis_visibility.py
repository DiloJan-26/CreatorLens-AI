"""Persist owner visibility for individual analysis reservations."""

from alembic import op
import sqlalchemy as sa


revision = "20261214_0019"
down_revision = "20261214_0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("analysis_reservations", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("analysis_reservations", "archived_at")
