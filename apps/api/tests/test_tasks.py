"""Celery wiring: the app, the periodic tasks, the scan task and the one enqueue point."""

import json
import uuid

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from pydantic import SecretStr

from app.core.config import get_settings
from app.services import sandbox
from app.services.sandbox import REAPER_AGE_S, ReapResult, SandboxError
from app.services.scans import QUEUED_STALE_AFTER
from app.tasks import (
    SANDBOX_HEALTH_KEY,
    SANDBOX_HEALTH_TTL_S,
    celery_app,
    sandbox_tasks,
    scan_tasks,
)


def test_all_tasks_are_registered_under_stable_names():
    assert {"devpilot.scan_repository", "devpilot.publish_sandbox_health", "devpilot.reap_sandbox"} <= set(
        celery_app.tasks
    )


def test_beat_schedule_points_at_registered_tasks_and_expires_stale_messages():
    schedule = celery_app.conf.beat_schedule
    assert {e["task"] for e in schedule.values()} == {
        "devpilot.publish_sandbox_health", "devpilot.reap_sandbox",
    }
    assert all(e["task"] in celery_app.tasks for e in schedule.values())
    for entry in schedule.values():  # a backlog of periodic messages must not pile up
        assert entry["options"]["expires"] == entry["schedule"]
    assert schedule["publish-sandbox-health"]["schedule"] * 3 <= SANDBOX_HEALTH_TTL_S


def test_celery_is_configured_for_safe_redelivery_and_json_only():
    conf = celery_app.conf
    assert conf.broker_url == get_settings().redis_url
    assert conf.task_acks_late is True and conf.worker_prefetch_multiplier == 1
    assert conf.task_serializer == "json" and list(conf.accept_content) == ["json"]


def test_scan_task_limits_are_the_three_layer_budget():
    task = celery_app.tasks[scan_tasks.TASK_NAME]
    assert task.time_limit == sandbox.SCAN_TASK_TIME_LIMIT_S
    assert task.soft_time_limit == sandbox.SCAN_TASK_SOFT_TIME_LIMIT_S
    assert task.time_limit > sandbox.CLONE_TIMEOUT_S + sandbox.ANALYZE_TIMEOUT_S


def test_enqueue_scan_publishes_ids_as_strings_with_expiry_equal_to_the_takeover_threshold(
    monkeypatch,
):
    sent = {}
    monkeypatch.setattr(
        scan_tasks.scan_repository, "apply_async", lambda **kw: sent.update(kw)
    )
    repo_id, scan_id = uuid.uuid4(), uuid.uuid4()
    scan_tasks.enqueue_scan(repo_id, scan_id)
    assert sent["args"] == [str(repo_id), str(scan_id)]
    assert sent["expires"] == QUEUED_STALE_AFTER.total_seconds()
    assert sent["retry"] is True and sent["retry_policy"]["max_retries"] == 1  # fail fast


def test_scan_task_wires_session_sandbox_token_and_time_limit(monkeypatch):
    captured = {}
    monkeypatch.setattr(scan_tasks, "make_client", lambda s: "client")

    class Factory:
        def __call__(self):
            from contextlib import nullcontext

            return nullcontext("session")

    monkeypatch.setattr(scan_tasks, "get_session_factory", lambda: Factory())
    monkeypatch.setattr(
        scan_tasks, "run_scan", lambda db, box, repo_id, scan_id, **kw: captured.update(
            db=db, box=box, repo_id=repo_id, scan_id=scan_id, **kw) or "done",
    )
    seen_preflight = []
    monkeypatch.setattr(scan_tasks, "preflight", lambda o, n, t: seen_preflight.append((o, n, t)))
    monkeypatch.setattr(
        scan_tasks, "get_settings",
        lambda: get_settings().model_copy(update={"github_preflight_token": SecretStr("tok123")}),
    )

    r, s = uuid.uuid4(), uuid.uuid4()
    assert scan_tasks.scan_repository.run(str(r), str(s)) == "done"
    assert (captured["db"], captured["repo_id"], captured["scan_id"]) == ("session", r, s)
    assert captured["box"].client == "client"
    assert captured["time_limit_exc"] is SoftTimeLimitExceeded
    captured["preflight"]("octocat", "hello")
    assert seen_preflight == [("octocat", "hello", "tok123")]  # token stays in the worker process


# --- periodic tasks -----------------------------------------------------------------------------


class FakeRedis:
    def __init__(self):
        self.store: dict = {}
        self.closed = False

    def set(self, key, value, ex=None):
        self.store[key] = (value, ex)

    def close(self):
        self.closed = True


@pytest.fixture
def fake_redis(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(sandbox_tasks, "_redis", lambda: r)
    return r


def test_health_heartbeat_published_when_docker_is_reachable(monkeypatch, fake_redis):
    class Box:
        def ping(self):
            pass

    monkeypatch.setattr(sandbox_tasks, "_sandbox", lambda: Box())
    assert sandbox_tasks.publish_sandbox_health() is True
    value, ttl = fake_redis.store[SANDBOX_HEALTH_KEY]
    assert json.loads(value) == {"ok": True} and ttl == SANDBOX_HEALTH_TTL_S and fake_redis.closed


@pytest.mark.parametrize(
    "exc,expected_error",
    [
        (SandboxError(sandbox.ErrorCode.SANDBOX_UNAVAILABLE), "The analysis sandbox is unavailable. Try again later."),
        (ConnectionError("x"), "ConnectionError"),
    ],
)
def test_health_heartbeat_reports_docker_down_instead_of_crashing(monkeypatch, fake_redis, exc, expected_error):
    class Box:
        def ping(self):
            raise exc

    monkeypatch.setattr(sandbox_tasks, "_sandbox", lambda: Box())
    assert sandbox_tasks.publish_sandbox_health() is False
    assert json.loads(fake_redis.store[SANDBOX_HEALTH_KEY][0]) == {"ok": False, "error": expected_error}


def test_health_heartbeat_survives_a_broken_client_factory(monkeypatch, fake_redis):
    def boom():
        raise ValueError("bad DOCKER_HOST")

    monkeypatch.setattr(sandbox_tasks, "_sandbox", boom)
    assert sandbox_tasks.publish_sandbox_health() is False
    assert json.loads(fake_redis.store[SANDBOX_HEALTH_KEY][0])["ok"] is False


def test_reap_task_uses_the_reaper_age_constant(monkeypatch):
    seen = []

    class Box:
        def reap(self, age):
            seen.append(age)
            return ReapResult(containers=2, volumes=1)

    monkeypatch.setattr(sandbox_tasks, "_sandbox", lambda: Box())
    assert sandbox_tasks.reap_sandbox() == {"containers": 2, "volumes": 1}
    assert seen == [REAPER_AGE_S]
