"""repos.scanned_at: when the stored results were persisted (set only by persist_scan)

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-03

scan_finished_at is overwritten by failures too, so it cannot say how old the stored results are.
Backfill: scan_finished_at for repos whose last scan succeeded (status 'done'); everything else
stays NULL (their last scan failed, the time of the older success is unknown).
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("repos", sa.Column("scanned_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE repos SET scanned_at = scan_finished_at WHERE status = 'done'")


def downgrade() -> None:
    op.drop_column("repos", "scanned_at")
