"""Periodic sandbox housekeeping (scheduled by beat, executed by the worker)."""

import json
import logging

import redis

from app.core.config import get_settings
from app.services.sandbox import REAPER_AGE_S, Sandbox, SandboxError, make_client
from app.tasks import SANDBOX_HEALTH_KEY, SANDBOX_HEALTH_TTL_S, celery_app

log = logging.getLogger("devpilot.tasks")


def _sandbox() -> Sandbox:
    settings = get_settings()
    return Sandbox(make_client(settings), settings)


def _redis() -> redis.Redis:
    url = get_settings().redis_url
    return redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)


@celery_app.task(name="devpilot.publish_sandbox_health")
def publish_sandbox_health() -> bool:
    """Tell the API whether Docker is reachable from the worker (the API itself has no Docker
    access). The key expires, so a dead worker also reads as 'sandbox not ready'."""
    try:
        _sandbox().ping()
        payload = {"ok": True}
    except SandboxError as exc:
        payload = {"ok": False, "error": exc.message}
    except Exception as exc:
        payload = {"ok": False, "error": f"{type(exc).__name__}"}
    client = _redis()
    try:
        client.set(SANDBOX_HEALTH_KEY, json.dumps(payload), ex=SANDBOX_HEALTH_TTL_S)
    finally:
        client.close()
    return payload["ok"]


@celery_app.task(name="devpilot.reap_sandbox")
def reap_sandbox() -> dict[str, int]:
    """Remove containers/volumes of crashed scans (older than REAPER_AGE_S, see sandbox.py)."""
    result = _sandbox().reap(REAPER_AGE_S)
    if result.containers or result.volumes:
        log.warning("reaper removed %s containers, %s volumes", result.containers, result.volumes)
    return {"containers": result.containers, "volumes": result.volumes}
