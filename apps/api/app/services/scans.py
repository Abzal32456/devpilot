"""Scan lifecycle: claim -> stage transitions -> persist / fail.

The invariant that makes rescans safe: `repos.scan_id` always names the ONE scan that is allowed
to write. It is set by `claim_scan` (called by the API when it enqueues the task) and every later
write (stage changes, failure, final persist) is guarded by `scan_id == :mine`. A task that lost
the race (its scan was superseded) gets `StaleScan` and writes nothing.
"""

import uuid
from collections.abc import Iterator, Sequence
from datetime import timedelta
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import DateTime, and_, delete, func, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.models import (
    Dependency,
    DepType,
    Ecosystem,
    ErrorCode,
    File,
    LanguageStat,
    Repo,
    RepoStatus,
)

# 8 columns x 2000 rows = 16k bound parameters: well below the Postgres (65535) and SQLite limits.
CHUNK = 2000
# When may a scan that owns the repo be superseded? Only when it looks dead (judged by heartbeat):
# - waiting in the queue: no worker has touched it yet, so allow a long wait. This must equal the
#   Celery `expires` of the task: past it the message is discarded, i.e. the scan really is dead.
QUEUED_STALE_AFTER = timedelta(minutes=60)
# - running (cloning/analyzing): the task beats at every stage change and every <= 30 s while a
#   container runs, so a few missed beats mean the worker died.
RUNNING_STALE_AFTER = timedelta(minutes=5)


class StaleScan(Exception):
    """This scan no longer owns the repo (a newer one was claimed). The caller must stop quietly."""

    def __init__(self, repo_id: uuid.UUID, scan_id: uuid.UUID):
        super().__init__(f"scan {scan_id} no longer owns repo {repo_id}")
        self.repo_id = repo_id
        self.scan_id = scan_id


# --- analyzer output (untrusted) -------------------------------------------------------------


def _safe(value: str) -> str:
    """Reject what Postgres cannot store: NUL bytes and lone surrogates (invalid UTF-8)."""
    if "\x00" in value:
        raise ValueError("NUL character in text")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("text is not valid UTF-8") from exc
    return value


def _text(max_length: int):
    return Annotated[str, Field(max_length=max_length), AfterValidator(_safe)]


class FileRow(BaseModel):
    path: _text(1024)
    sha256: Annotated[str, Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]
    size: int = Field(ge=0)
    loc: int | None = Field(default=None, ge=0)
    language: _text(64) | None = None
    is_binary: bool = False


class DepRow(BaseModel):
    model_config = ConfigDict(use_enum_values=True)

    ecosystem: Ecosystem
    name: _text(512)
    version_spec: _text(512) | None = None
    dep_type: DepType
    manifest_path: _text(1024)


class LangRow(BaseModel):
    language: _text(64)
    file_count: int = Field(ge=0)
    bytes: int = Field(ge=0)
    loc: int = Field(ge=0)


class ScanResult(BaseModel):
    files: list[FileRow] = []
    deps: list[DepRow] = []
    stats: list[LangRow] = []
    commit_sha: _text(40) | None = None
    default_branch: _text(255) | None = None
    warnings: list[_text(500)] = []
    total_bytes: int = Field(default=0, ge=0)


# --- helpers ---------------------------------------------------------------------------------


def _is_pg(db: Session) -> bool:
    return db.get_bind().dialect.name == "postgresql"


def _insert(db: Session, model: type):
    """Dialect-specific INSERT (ON CONFLICT lives there): Postgres in prod, SQLite in tests."""
    return (postgresql.insert if _is_pg(db) else sqlite.insert)(model)


# Every timestamp that decides liveness comes from the DATABASE clock, never from Python. The API
# and the workers run on different hosts whose clocks drift; a heartbeat written with one clock
# and judged with another would make a live scan look dead (or a dead one look alive). One clock,
# one writer-and-judge. Postgres: clock_timestamp() (real "now", unlike now() it does not freeze at
# the start of a long transaction). SQLite (unit tests only): datetime('now').
# tests/test_scans_service.py has an AST test that keeps Python clocks out of this module.


def _db_now(db: Session):
    if _is_pg(db):
        return func.clock_timestamp(type_=DateTime(timezone=True))
    return func.datetime("now", type_=DateTime(timezone=True))


def _db_ago(db: Session, delta: timedelta):
    """The DB clock minus `delta`, as a SQL expression."""
    if _is_pg(db):
        return func.clock_timestamp(type_=DateTime(timezone=True)) - delta
    modifier = f"-{int(delta.total_seconds())} seconds"
    return func.datetime("now", modifier, type_=DateTime(timezone=True))


def _chunks(items: Sequence[Any], size: int = CHUNK) -> Iterator[Sequence[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _lock_current_scan_id(db: Session, repo_id: uuid.UUID) -> uuid.UUID | None:
    """Read repos.scan_id and lock the row until the transaction ends (no-op on SQLite)."""
    return db.scalar(select(Repo.scan_id).where(Repo.id == repo_id).with_for_update())


# --- lifecycle -------------------------------------------------------------------------------


def claim_scan(db: Session, repo_id: uuid.UUID) -> uuid.UUID | None:
    """Atomically take ownership of the repo for a NEW scan. Called by the API before enqueueing.

    Returns the new scan_id (pass it to the Celery task), or None if a live scan owns the repo
    (the API answers 409). Claimable: never scanned (scan_id IS NULL), finished (done/error), or
    dead: queued with no worker pick-up for QUEUED_STALE_AFTER, or running with a heartbeat older
    than RUNNING_STALE_AFTER. How long a scan has been running does not matter, only whether it is
    still beating. One UPDATE, so two concurrent POSTs cannot both win.
    """
    new_scan_id = uuid.uuid4()
    last_alive = func.coalesce(Repo.scan_heartbeat_at, Repo.scan_started_at)
    res = db.execute(
        update(Repo)
        .where(
            Repo.id == repo_id,
            or_(
                Repo.scan_id.is_(None),
                Repo.status.in_([RepoStatus.DONE.value, RepoStatus.ERROR.value]),
                and_(
                    Repo.status == RepoStatus.QUEUED.value,
                    last_alive < _db_ago(db, QUEUED_STALE_AFTER),
                ),
                and_(
                    Repo.status.in_([RepoStatus.CLONING.value, RepoStatus.ANALYZING.value]),
                    last_alive < _db_ago(db, RUNNING_STALE_AFTER),
                ),
            ),
        )
        .values(
            scan_id=new_scan_id,
            status=RepoStatus.QUEUED.value,
            error=None,
            error_code=None,
            scan_started_at=_db_now(db),
            scan_heartbeat_at=_db_now(db),
            scan_finished_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return new_scan_id if res.rowcount == 1 else None


def _live_scan_clause(db: Session, *, running_only: bool = False):
    """SQL condition: the repo's scan is alive (the exact complement of claim_scan's 'dead')."""
    last_alive = func.coalesce(Repo.scan_heartbeat_at, Repo.scan_started_at)
    running = and_(
        Repo.status.in_([RepoStatus.CLONING.value, RepoStatus.ANALYZING.value]),
        last_alive >= _db_ago(db, RUNNING_STALE_AFTER),
    )
    if running_only:
        return running
    queued = and_(
        Repo.status == RepoStatus.QUEUED.value,
        Repo.scan_id.is_not(None),
        last_alive >= _db_ago(db, QUEUED_STALE_AFTER),
    )
    return or_(queued, running)


def count_live_scans(
    db: Session, *, owner_id: uuid.UUID | None = None, running_only: bool = False
) -> int:
    """Live scans (queued or running, with a fresh heartbeat), optionally of one user, or only the
    ones currently inside a sandbox (`running_only`). Dead scans are claimable and never count."""
    query = (
        select(func.count()).select_from(Repo)
        .where(_live_scan_clause(db, running_only=running_only))
    )
    if owner_id is not None:
        query = query.where(Repo.owner_id == owner_id)
    return db.scalar(query) or 0


def is_live(db: Session, repo_id: uuid.UUID) -> bool:
    query = select(func.count()).select_from(Repo).where(Repo.id == repo_id, _live_scan_clause(db))
    return bool(db.scalar(query))


def advance_stage(
    db: Session, repo_id: uuid.UUID, scan_id: uuid.UUID, stage: RepoStatus
) -> None:
    """Move a scan we own to cloning/analyzing and beat. The task calls it BEFORE each container."""
    res = db.execute(
        update(Repo)
        .where(Repo.id == repo_id, Repo.scan_id == scan_id)
        .values(status=stage.value, scan_heartbeat_at=_db_now(db))
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if res.rowcount != 1:
        raise StaleScan(repo_id, scan_id)


def heartbeat(db: Session, repo_id: uuid.UUID, scan_id: uuid.UUID) -> bool:
    """Prove the scan is alive. The task calls it every <= 30 s while it waits on a container.

    Returns False if the scan has been superseded: the task must then kill its containers and stop.
    """
    res = db.execute(
        update(Repo)
        .where(Repo.id == repo_id, Repo.scan_id == scan_id)
        .values(scan_heartbeat_at=_db_now(db))
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return res.rowcount == 1


def fail_scan(
    db: Session, repo_id: uuid.UUID, scan_id: uuid.UUID, code: ErrorCode, message: str
) -> bool:
    """Record a failure of a scan we own. Previous results stay in place. False if superseded."""
    res = db.execute(
        update(Repo)
        .where(Repo.id == repo_id, Repo.scan_id == scan_id)
        .values(
            status=RepoStatus.ERROR.value,
            error_code=code.value,
            error=message,
            scan_finished_at=_db_now(db),
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return res.rowcount == 1


def persist_scan(db: Session, repo_id: uuid.UUID, scan_id: uuid.UUID, result: ScanResult) -> None:
    """Write a finished scan in ONE transaction: insert new rows, then delete the other scans' rows.

    Readers see the old results or the new ones, never an empty or mixed state. Any exception rolls
    everything back, so the previous results survive a failed persist. Idempotent for a retried task
    (same scan_id): the inserts are ON CONFLICT DO NOTHING / DO UPDATE.
    Pass a session with no pending work: this function commits it.
    """
    try:
        # 0. Ownership guard. FOR UPDATE serialises concurrent persists of the same repo.
        if _lock_current_scan_id(db, repo_id) != scan_id:
            raise StaleScan(repo_id, scan_id)

        # 1. Insert the new scan next to the old one (scan_id is part of every unique key).
        files = [{**f.model_dump(), "repo_id": repo_id, "scan_id": scan_id} for f in result.files]
        ins_files = _insert(db, File).on_conflict_do_nothing(
            index_elements=["repo_id", "scan_id", "path"]
        )
        for chunk in _chunks(files):
            db.execute(ins_files, list(chunk))

        deps = [{**d.model_dump(), "repo_id": repo_id, "scan_id": scan_id} for d in result.deps]
        ins_deps = _insert(db, Dependency).on_conflict_do_nothing(
            index_elements=["repo_id", "scan_id", "manifest_path", "dep_type", "name"]
        )
        for chunk in _chunks(deps):
            db.execute(ins_deps, list(chunk))

        # One row per language: Postgres refuses ON CONFLICT DO UPDATE touching a row twice.
        by_language = {s.language: s for s in result.stats}
        stats = [
            {**s.model_dump(), "repo_id": repo_id, "scan_id": scan_id} for s in by_language.values()
        ]
        if stats:
            ins_stats = _insert(db, LanguageStat)
            ins_stats = ins_stats.on_conflict_do_update(
                index_elements=["repo_id", "scan_id", "language"],
                set_={c: getattr(ins_stats.excluded, c) for c in ("file_count", "bytes", "loc")},
            )
            db.execute(ins_stats, stats)

        # 2. Only now drop the previous scans' rows.
        for model in (File, Dependency, LanguageStat):
            db.execute(delete(model).where(model.repo_id == repo_id, model.scan_id != scan_id))

        # 3. Finalise the repo row, again guarded by scan_id. With the lock above this is always 1;
        #    anything else means a broken invariant: fail loudly, never mark the wrong scan 'done'.
        res = db.execute(
            update(Repo)
            .where(Repo.id == repo_id, Repo.scan_id == scan_id)
            .values(
                status=RepoStatus.DONE.value,
                error=None,
                error_code=None,
                commit_sha=result.commit_sha,
                default_branch=result.default_branch,
                warnings=list(result.warnings),
                file_count=len(result.files),
                total_bytes=result.total_bytes,
                scan_finished_at=_db_now(db),
                scanned_at=_db_now(db),
            )
            .execution_options(synchronize_session=False)
        )
        if res.rowcount != 1:
            raise RuntimeError(f"persist_scan finalize: expected 1 row, got {res.rowcount}")
        db.commit()
    except Exception:
        db.rollback()
        raise
