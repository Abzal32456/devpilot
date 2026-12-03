"""error_code gains 'queue_unavailable'

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ck_repos_error_code_valid"
OLD = (
    "error_code IS NULL OR error_code IN ('not_found_or_private','too_large',"
    "'too_many_files','empty_repository','sandbox_unavailable','clone_failed',"
    "'analyze_failed','timeout','internal_error')"
)
NEW = (
    "error_code IS NULL OR error_code IN ('not_found_or_private','too_large',"
    "'too_many_files','empty_repository','sandbox_unavailable','clone_failed',"
    "'analyze_failed','timeout','queue_unavailable','internal_error')"
)


def upgrade() -> None:
    op.drop_constraint(op.f(NAME), "repos", type_="check")
    op.create_check_constraint(op.f(NAME), "repos", NEW)


def downgrade() -> None:
    op.execute("UPDATE repos SET error_code = 'internal_error' WHERE error_code = 'queue_unavailable'")
    op.drop_constraint(op.f(NAME), "repos", type_="check")
    op.create_check_constraint(op.f(NAME), "repos", OLD)
