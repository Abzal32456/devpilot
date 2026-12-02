"""scanner: repos, files, dependencies, language_stats (scan_id-scoped child rows)

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-02
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)
BIGPK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
JSONB_ = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "repos",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("url", sa.String(512), nullable=False),
        sa.Column("gh_owner", sa.String(100), nullable=False),
        sa.Column("gh_name", sa.String(100), nullable=False),
        sa.Column("status", sa.String(16), server_default="queued", nullable=False),
        sa.Column("scan_id", sa.Uuid(), nullable=True),
        sa.Column("error_code", sa.String(40), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("warnings", JSONB_, server_default=sa.text("'[]'"), nullable=False),
        sa.Column("commit_sha", sa.String(40), nullable=True),
        sa.Column("default_branch", sa.String(255), nullable=True),
        sa.Column("file_count", sa.Integer(), nullable=True),
        sa.Column("total_bytes", sa.BigInteger(), nullable=True),
        sa.Column("scan_started_at", TS, nullable=True),
        sa.Column("scan_heartbeat_at", TS, nullable=True),
        sa.Column("scan_finished_at", TS, nullable=True),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", TS, server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repos")),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name=op.f("fk_repos_owner_id_users"), ondelete="CASCADE"
        ),
        sa.UniqueConstraint("owner_id", "url", name=op.f("uq_repos_owner_id")),
        sa.CheckConstraint(
            "status IN ('queued','cloning','analyzing','done','error')",
            name=op.f("ck_repos_status_valid"),
        ),
        sa.CheckConstraint(
            "error_code IS NULL OR error_code IN ('not_found_or_private','too_large',"
            "'too_many_files','empty_repository','sandbox_unavailable','clone_failed',"
            "'analyze_failed','timeout','internal_error')",
            name=op.f("ck_repos_error_code_valid"),
        ),
    )
    op.create_index("ix_repos_owner_id_created_at", "repos", ["owner_id", "created_at"])

    # --- child tables: scan_id is part of every unique key (see app/models/repo.py) ---
    op.create_table(
        "files",
        sa.Column("id", BIGPK, sa.Identity(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("scan_id", sa.Uuid(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("loc", sa.Integer(), nullable=True),
        sa.Column("language", sa.String(64), nullable=True),
        sa.Column("is_binary", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_files")),
        sa.ForeignKeyConstraint(
            ["repo_id"], ["repos.id"], name=op.f("fk_files_repo_id_repos"), ondelete="CASCADE"
        ),
        sa.UniqueConstraint("repo_id", "scan_id", "path", name=op.f("uq_files_repo_id")),
        sa.CheckConstraint("length(path) <= 1024", name=op.f("ck_files_path_len")),
    )
    op.create_index("ix_files_repo_id_path", "files", ["repo_id", "path"])
    # Language-filtered, path-ordered pagination: WHERE repo_id=? AND language=? ORDER BY path.
    op.create_index("ix_files_repo_id_language_path", "files", ["repo_id", "language", "path"])

    op.create_table(
        "dependencies",
        sa.Column("id", BIGPK, sa.Identity(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("scan_id", sa.Uuid(), nullable=False),
        sa.Column("ecosystem", sa.String(16), nullable=False),
        sa.Column("name", sa.String(512), nullable=False),
        sa.Column("version_spec", sa.String(512), nullable=True),
        sa.Column("dep_type", sa.String(16), nullable=False),
        sa.Column("manifest_path", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dependencies")),
        sa.ForeignKeyConstraint(
            ["repo_id"], ["repos.id"], name=op.f("fk_dependencies_repo_id_repos"), ondelete="CASCADE"
        ),
        sa.UniqueConstraint(
            "repo_id", "scan_id", "manifest_path", "dep_type", "name",
            name=op.f("uq_dependencies_repo_id"),
        ),
        sa.CheckConstraint("ecosystem IN ('npm','pypi','go')", name=op.f("ck_dependencies_ecosystem_valid")),
        sa.CheckConstraint(
            "dep_type IN ('runtime','dev','peer','optional')",
            name=op.f("ck_dependencies_dep_type_valid"),
        ),
        sa.CheckConstraint(
            "length(manifest_path) <= 1024", name=op.f("ck_dependencies_manifest_path_len")
        ),
    )
    op.create_index("ix_dependencies_repo_id_ecosystem", "dependencies", ["repo_id", "ecosystem"])

    op.create_table(
        "language_stats",
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("scan_id", sa.Uuid(), nullable=False),
        sa.Column("language", sa.String(64), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("bytes", sa.BigInteger(), nullable=False),
        sa.Column("loc", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("repo_id", "scan_id", "language", name=op.f("pk_language_stats")),
        sa.ForeignKeyConstraint(
            ["repo_id"],
            ["repos.id"],
            name=op.f("fk_language_stats_repo_id_repos"),
            ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    for table in ("language_stats", "dependencies", "files", "repos"):
        op.drop_table(table)
