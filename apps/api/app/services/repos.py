"""Repositories of a user: submit a URL, rescan, delete, and the limits that guard them.

Every POST that may start a scan goes through `start_scan`, in this order:

1. the repo already has a LIVE scan            -> 409 scan_in_progress
2. the user has too many repositories (create) -> 429 repo_limit_reached
3. the user has too many live scans            -> 429 too_many_active_scans
4. too many sandboxes are running right now    -> 429 sandbox_busy
5. claim_scan (atomic) -> enqueue; if the broker refuses, the scan is failed at once with
   `queue_unavailable` and the caller answers 503 (never a 202 for a scan that will never run).

Checks 1-4 and the claim happen under ONE Postgres advisory lock, so two concurrent POSTs cannot
both pass a limit that only one of them fits under. (SQLite, used by unit tests, has no lock and no
concurrency.) The lock is released by claim_scan's commit or by the rollback of a refusal.
"""

import logging
import uuid
from collections.abc import Callable

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ApiError
from app.models import ErrorCode, File, Repo, User
from app.services.sandbox import USER_MESSAGES, InvalidRepoUrl, canonical_url, parse_github_url
from app.services.scans import claim_scan, count_live_scans, fail_scan, is_live

log = logging.getLogger("devpilot.repos")

LIMITS_LOCK_KEY = 0x44504C494D  # "DPLIM": any constant, shared by all API processes
RETRY_AFTER_S = "30"

Enqueue = Callable[[uuid.UUID, uuid.UUID], None]


def not_found() -> ApiError:
    return ApiError(404, "not_found", "Repository not found.")


def _lock_limits(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LIMITS_LOCK_KEY})


def get_owned(db: Session, user: User, repo_id: uuid.UUID) -> Repo:
    repo = db.scalar(select(Repo).where(Repo.id == repo_id, Repo.owner_id == user.id))
    if repo is None:  # someone else's repo looks exactly like a missing one
        raise not_found()
    return repo


def list_owned(db: Session, user: User) -> list[Repo]:
    return list(
        db.scalars(select(Repo).where(Repo.owner_id == user.id).order_by(Repo.created_at.desc()))
    )


def _find_by_url(db: Session, user: User, owner: str, name: str) -> Repo | None:
    return db.scalar(
        select(Repo).where(
            Repo.owner_id == user.id,
            func.lower(Repo.gh_owner) == owner.lower(),
            func.lower(Repo.gh_name) == name.lower(),
        )
    )


def submit_url(db: Session, user: User, url: str, settings: Settings, enqueue: Enqueue) -> Repo:
    """POST /api/repos. An existing repo of the same user is treated as a rescan."""
    try:
        owner, name = parse_github_url(url)
    except InvalidRepoUrl as exc:
        raise ApiError(422, "invalid_repo_url", str(exc)) from exc

    try:
        _lock_limits(db)
        repo = _find_by_url(db, user, owner, name)
        if repo is None:
            owned = db.scalar(
                select(func.count()).select_from(Repo).where(Repo.owner_id == user.id)
            )
            if (owned or 0) >= settings.max_repos_per_user:
                raise ApiError(
                    429, "repo_limit_reached",
                    f"You can have at most {settings.max_repos_per_user} repositories. "
                    "Delete one to add another.",
                )
            repo = Repo(
                owner_id=user.id, url=canonical_url(owner, name), gh_owner=owner, gh_name=name
            )
            db.add(repo)
            db.flush()
        return _start_locked(db, repo, settings, enqueue)
    except IntegrityError:  # lost a create race on SQLite-like setups: the row exists now
        db.rollback()
        repo = _find_by_url(db, user, owner, name)
        if repo is None:
            raise
        return start_scan(db, repo, settings, enqueue)
    except ApiError:
        db.rollback()  # discards an unflushed new repo and releases the advisory lock
        raise


def start_scan(db: Session, repo: Repo, settings: Settings, enqueue: Enqueue) -> Repo:
    """POST /api/repos/{id}/scan (the repo was already loaded for its owner)."""
    try:
        _lock_limits(db)
        return _start_locked(db, repo, settings, enqueue)
    except ApiError:
        db.rollback()
        raise


def _start_locked(db: Session, repo: Repo, settings: Settings, enqueue: Enqueue) -> Repo:
    repo_id, owner_id = repo.id, repo.owner_id
    if is_live(db, repo_id):
        raise ApiError(409, "scan_in_progress", "A scan of this repository is already running.")
    if count_live_scans(db, owner_id=owner_id) >= settings.max_active_scans_per_user:
        raise ApiError(
            429, "too_many_active_scans",
            f"You already have {settings.max_active_scans_per_user} scans in progress. "
            "Wait for one to finish.",
            headers={"Retry-After": RETRY_AFTER_S},
        )
    if count_live_scans(db, running_only=True) >= settings.sandbox_max_concurrent:
        raise ApiError(
            429, "sandbox_busy", "The analysis sandbox is busy right now. Try again in a minute.",
            headers={"Retry-After": RETRY_AFTER_S},
        )

    scan_id = claim_scan(db, repo_id)  # commits (and so releases the advisory lock)
    if scan_id is None:  # lost the claim to someone who got in between: same answer as (1)
        raise ApiError(409, "scan_in_progress", "A scan of this repository is already running.")
    try:
        enqueue(repo_id, scan_id)
    except Exception as exc:
        log.error("could not enqueue scan %s: %s", scan_id, type(exc).__name__)
        message = USER_MESSAGES[ErrorCode.QUEUE_UNAVAILABLE]
        fail_scan(db, repo_id, scan_id, ErrorCode.QUEUE_UNAVAILABLE, message)
        raise ApiError(
            503, "queue_unavailable", message,
            headers={"Retry-After": RETRY_AFTER_S},
        ) from exc
    db.refresh(repo)
    return repo


MAX_FILES_LIMIT = 500
DEFAULT_FILES_LIMIT = 100
MAX_OFFSET = 10_000
MAX_PATH_LEN = 1024


class FilesQueryError(ApiError):
    def __init__(self, code: str, message: str):
        super().__init__(422, code, message)


def validate_files_query(limit: int, offset: int | None, after_path: str | None) -> None:
    if not 1 <= limit <= MAX_FILES_LIMIT:
        raise FilesQueryError("invalid_limit", f"limit must be between 1 and {MAX_FILES_LIMIT}.")
    if offset is not None and after_path is not None:
        raise FilesQueryError(
            "offset_with_after_path", "Use either offset or after_path, not both."
        )
    if offset is not None and not 0 <= offset <= MAX_OFFSET:
        raise FilesQueryError(
            "offset_too_large",
            f"offset must be between 0 and {MAX_OFFSET}. To page deeper, pass the "
            "next_after_path of the previous page as after_path.",
        )
    if after_path is not None and (len(after_path) > MAX_PATH_LEN or "\x00" in after_path):
        raise FilesQueryError("invalid_after_path", "after_path is not a valid file path.")


def list_files(
    db: Session, repo: Repo, *, limit: int, offset: int | None, after_path: str | None
) -> tuple[list[File], str | None]:
    """One page of the repo's files ordered by path (COLLATE "C" = bytewise, see migration 0004).

    Reads `limit + 1` rows: the extra row only proves another page exists, so `next_after_path` is
    None exactly on the real last page (also when the count is a multiple of `limit`). The rows are
    always those of the last SUCCESSFUL scan: persist_scan swaps them in one transaction, a failed
    or running rescan never touches them.
    """
    validate_files_query(limit, offset, after_path)
    query = (
        select(File.path, File.size, File.is_binary)
        .where(File.repo_id == repo.id)
        .order_by(File.path)
        .limit(limit + 1)
    )
    if after_path is not None:
        query = query.where(File.path > after_path)
    elif offset:
        query = query.offset(offset)
    rows = db.execute(query).all()
    page = rows[:limit]
    next_after = page[-1].path if len(rows) > limit else None
    return page, next_after


def delete_repo(db: Session, repo: Repo) -> None:
    if is_live(db, repo.id):
        raise ApiError(409, "scan_in_progress", "Wait for the running scan to finish first.")
    db.delete(repo)
    db.commit()
