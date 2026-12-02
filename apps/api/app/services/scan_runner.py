"""One scan, start to finish: preflight -> clone container -> analyzer container -> persist.

Plain function over a DB session and a Sandbox, so it is tested with fakes; the Celery task is a
thin wrapper. Every outcome ends in exactly one of: persisted results, a recorded error, or silence
(the scan was superseded and a newer one owns the repo).
"""

import logging
import uuid
from collections.abc import Callable

from sqlalchemy.orm import Session

from app.models import ErrorCode, Repo, RepoStatus
from app.services.sandbox import USER_MESSAGES, Sandbox, SandboxError, parse_github_url
from app.services.scans import (
    StaleScan,
    advance_stage,
    fail_scan,
    heartbeat,
    persist_scan,
)

log = logging.getLogger("devpilot.scan")

Preflight = Callable[[str, str], None]


def run_scan(
    db: Session,
    sandbox: Sandbox,
    repo_id: uuid.UUID,
    scan_id: uuid.UUID,
    *,
    preflight: Preflight | None = None,
    time_limit_exc: type[BaseException] | None = None,
) -> str:
    """Returns 'done' | 'failed' | 'stale'. Never raises for anything that happens to a scan."""

    def tick() -> None:
        if not heartbeat(db, repo_id, scan_id):
            raise StaleScan(repo_id, scan_id)

    try:
        repo = db.get(Repo, repo_id)
        if repo is None:  # deleted while queued
            return "stale"
        url = repo.url

        advance_stage(db, repo_id, scan_id, RepoStatus.CLONING)
        owner, name = parse_github_url(url)
        if preflight is not None:
            preflight(owner, name)
        sandbox.create_volume(scan_id)
        sandbox.clone(scan_id, url, tick)

        advance_stage(db, repo_id, scan_id, RepoStatus.ANALYZING)
        result = sandbox.analyze(scan_id, tick)

        persist_scan(db, repo_id, scan_id, result)
        return "done"
    except StaleScan:
        db.rollback()
        log.info("scan %s of repo %s was superseded; stopping without writing", scan_id, repo_id)
        return "stale"
    except SandboxError as exc:
        db.rollback()
        return _fail(db, repo_id, scan_id, exc.code, exc.message)
    except Exception as exc:
        db.rollback()
        if time_limit_exc is not None and isinstance(exc, time_limit_exc):
            return _fail(db, repo_id, scan_id, ErrorCode.TIMEOUT, None)
        log.exception("scan %s of repo %s crashed", scan_id, repo_id)
        return _fail(db, repo_id, scan_id, ErrorCode.INTERNAL_ERROR, None)
    finally:
        sandbox.cleanup(scan_id)


def _fail(db: Session, repo_id, scan_id, code: ErrorCode, message: str | None) -> str:
    try:
        recorded = fail_scan(db, repo_id, scan_id, code, message or USER_MESSAGES[code])
    except Exception:
        log.exception("could not record failure of scan %s", scan_id)
        return "failed"
    outcome = "recorded" if recorded else "superseded"
    log.info("scan %s failed: %s (%s)", scan_id, code.value, outcome)
    return "failed"
