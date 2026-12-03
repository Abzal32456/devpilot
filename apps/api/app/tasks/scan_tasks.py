"""The scan task and the one place that enqueues it."""

import uuid

from celery.exceptions import SoftTimeLimitExceeded

from app.core.config import get_settings
from app.db.session import get_session_factory
from app.services.github_preflight import preflight
from app.services.sandbox import (
    SCAN_TASK_SOFT_TIME_LIMIT_S,
    SCAN_TASK_TIME_LIMIT_S,
    Sandbox,
    make_client,
)
from app.services.scan_runner import run_scan
from app.services.scans import QUEUED_STALE_AFTER
from app.tasks import celery_app

TASK_NAME = "devpilot.scan_repository"


@celery_app.task(
    name=TASK_NAME,
    time_limit=SCAN_TASK_TIME_LIMIT_S,
    soft_time_limit=SCAN_TASK_SOFT_TIME_LIMIT_S,
)
def scan_repository(repo_id: str, scan_id: str) -> str:
    settings = get_settings()
    token = settings.github_preflight_token
    secret = token.get_secret_value() if token else None
    sandbox = Sandbox(make_client(settings), settings)
    with get_session_factory()() as db:
        return run_scan(
            db,
            sandbox,
            uuid.UUID(repo_id),
            uuid.UUID(scan_id),
            preflight=lambda owner, name: preflight(owner, name, secret),
            time_limit_exc=SoftTimeLimitExceeded,
        )


def enqueue_scan(repo_id: uuid.UUID, scan_id: uuid.UUID) -> None:
    """Publish the task. `expires` equals the queued-takeover threshold of claim_scan: a message
    older than that is discarded by the worker, i.e. exactly when the scan counts as dead."""
    scan_repository.apply_async(
        args=[str(repo_id), str(scan_id)],
        expires=QUEUED_STALE_AFTER.total_seconds(),
        retry=True,
        retry_policy={"max_retries": 1, "interval_start": 0, "interval_step": 0.2},
    )
