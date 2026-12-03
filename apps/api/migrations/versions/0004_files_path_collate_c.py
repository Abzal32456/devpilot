"""files.path COLLATE "C": one deterministic, locale-independent order

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03

The default collation (en_US.utf8 in the compose Postgres) orders linguistically (emoji first,
punctuation ignored) and changes with the host's glibc. Listing files page by page needs ORDER BY
and `path > :after` to agree on ONE stable order. ALTER ... TYPE rebuilds every index that contains
`path` (pk is untouched): ix_files_repo_id_path, uq_files_repo_id, ix_files_repo_id_language_path.
It rewrites the table, so on a large table run it in a maintenance window.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "files", "path", existing_type=sa.Text(), type_=sa.Text(collation="C"), existing_nullable=False
    )


def downgrade() -> None:
    op.alter_column(
        "files", "path", existing_type=sa.Text(collation="C"), type_=sa.Text(collation="default"),
        existing_nullable=False,
    )
