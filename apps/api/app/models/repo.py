import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# BIGINT identity on Postgres; INTEGER PRIMARY KEY (rowid) on SQLite so unit tests autoincrement.
BigIntPk = BigInteger().with_variant(Integer(), "sqlite")
JsonB = JSON().with_variant(JSONB(), "postgresql")


class RepoStatus(enum.StrEnum):
    QUEUED = "queued"
    CLONING = "cloning"
    ANALYZING = "analyzing"
    DONE = "done"
    ERROR = "error"


class ErrorCode(enum.StrEnum):
    NOT_FOUND_OR_PRIVATE = "not_found_or_private"
    TOO_LARGE = "too_large"
    TOO_MANY_FILES = "too_many_files"
    EMPTY_REPOSITORY = "empty_repository"
    SANDBOX_UNAVAILABLE = "sandbox_unavailable"
    CLONE_FAILED = "clone_failed"
    ANALYZE_FAILED = "analyze_failed"
    TIMEOUT = "timeout"
    QUEUE_UNAVAILABLE = "queue_unavailable"  # the task could not be handed to the broker
    INTERNAL_ERROR = "internal_error"  # catch-all


class Ecosystem(enum.StrEnum):
    NPM = "npm"
    PYPI = "pypi"
    GO = "go"


class DepType(enum.StrEnum):
    RUNTIME = "runtime"
    DEV = "dev"
    PEER = "peer"
    OPTIONAL = "optional"


def _in_list(column: str, values: type[enum.StrEnum]) -> str:
    return f"{column} IN ({','.join(repr(v.value) for v in values)})"


class Repo(Base):
    __tablename__ = "repos"
    __table_args__ = (
        UniqueConstraint("owner_id", "url"),
        CheckConstraint(_in_list("status", RepoStatus), name="status_valid"),
        CheckConstraint(
            "error_code IS NULL OR " + _in_list("error_code", ErrorCode), name="error_code_valid"
        ),
        Index("ix_repos_owner_id_created_at", "owner_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    url: Mapped[str] = mapped_column(String(512), nullable=False)  # https://github.com/<owner>/<name>
    gh_owner: Mapped[str] = mapped_column(String(100), nullable=False)
    gh_name: Mapped[str] = mapped_column(String(100), nullable=False)

    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=RepoStatus.QUEUED.value, server_default="queued"
    )
    # The scan currently in flight / last started. Also names the sandbox volume.
    scan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    error_code: Mapped[str | None] = mapped_column(String(40))
    error: Mapped[str | None] = mapped_column(Text)
    warnings: Mapped[list[Any]] = mapped_column(
        JsonB, nullable=False, default=list, server_default=text("'[]'")
    )

    commit_sha: Mapped[str | None] = mapped_column(String(40))
    default_branch: Mapped[str | None] = mapped_column(String(255))
    file_count: Mapped[int | None] = mapped_column(Integer)
    total_bytes: Mapped[int | None] = mapped_column(BigInteger)

    scan_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Liveness of the scan that owns the repo: set at claim, refreshed on every stage change and
    # periodically while a container runs. A scan may be superseded only when this goes stale.
    scan_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scan_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the results currently stored for this repo were persisted. Set ONLY by persist_scan
    # (DB clock); a failed scan leaves it (and the old results) alone, unlike scan_finished_at.
    scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


# Child tables carry scan_id so a rescan can insert the new rows next to the old ones and then
# delete the old ones in ONE transaction. That only works if scan_id is part of every unique key:
# with UNIQUE (repo_id, path) the new rows would collide with the old ones, be skipped by
# ON CONFLICT DO NOTHING, and then be deleted together with the old ones.


class File(Base):
    __tablename__ = "files"
    __table_args__ = (
        # Leading (repo_id, scan_id) also serves the scan-scoped DELETEs.
        UniqueConstraint("repo_id", "scan_id", "path"),
        CheckConstraint("length(path) <= 1024", name="path_len"),
        # Reads: ordered pagination and lookup by path.
        Index("ix_files_repo_id_path", "repo_id", "path"),
        # Language-filtered, path-ordered pagination (also serves plain language filters).
        Index("ix_files_repo_id_language_path", "repo_id", "language", "path"),
    )

    id: Mapped[int] = mapped_column(BigIntPk, Identity(), primary_key=True)
    repo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repos.id", ondelete="CASCADE"), nullable=False
    )
    scan_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    # COLLATE "C": bytewise, deterministic, independent of the host locale / glibc version.
    # ORDER BY, keyset pagination (`path > :after`), the unique key and every index on `path`
    # share this order; it equals Python's str order and SQLite's BINARY (SQLite has no "C", hence
    # the variant).
    path: Mapped[str] = mapped_column(
        Text().with_variant(Text(collation="C"), "postgresql"), nullable=False
    )
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    loc: Mapped[int | None] = mapped_column(Integer)
    language: Mapped[str | None] = mapped_column(String(64))
    is_binary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )


class Dependency(Base):
    __tablename__ = "dependencies"
    __table_args__ = (
        UniqueConstraint("repo_id", "scan_id", "manifest_path", "dep_type", "name"),
        CheckConstraint(_in_list("ecosystem", Ecosystem), name="ecosystem_valid"),
        CheckConstraint(_in_list("dep_type", DepType), name="dep_type_valid"),
        CheckConstraint("length(manifest_path) <= 1024", name="manifest_path_len"),
        Index("ix_dependencies_repo_id_ecosystem", "repo_id", "ecosystem"),
    )

    id: Mapped[int] = mapped_column(BigIntPk, Identity(), primary_key=True)
    repo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repos.id", ondelete="CASCADE"), nullable=False
    )
    scan_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    ecosystem: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    version_spec: Mapped[str | None] = mapped_column(String(512))  # raw spec, never resolved
    dep_type: Mapped[str] = mapped_column(String(16), nullable=False)
    manifest_path: Mapped[str] = mapped_column(Text, nullable=False)


class LanguageStat(Base):
    __tablename__ = "language_stats"

    repo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repos.id", ondelete="CASCADE"), primary_key=True
    )
    scan_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    language: Mapped[str] = mapped_column(String(64), primary_key=True)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False)
    bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    loc: Mapped[int] = mapped_column(BigInteger, nullable=False)
