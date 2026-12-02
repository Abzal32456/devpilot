import json

import pytest

from app.api.routes import health as health_routes
from app.core import health as core_health


def test_health_ok(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def patch_checks(monkeypatch, *, database=None, redis=None, sandbox=None):
    def fn(exc):
        def check():
            if exc:
                raise exc

        return check

    monkeypatch.setattr(health_routes, "check_database", fn(database))
    monkeypatch.setattr(health_routes, "check_redis", fn(redis))
    monkeypatch.setattr(health_routes, "check_sandbox", fn(sandbox))


def test_ready_ok_when_everything_is_up(client, monkeypatch):
    patch_checks(monkeypatch)
    r = client.get("/health/ready")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "checks": {"database": "ok", "redis": "ok", "sandbox": "ok"},
    }


def test_docker_down_is_degraded_but_still_200(client, monkeypatch):
    """The API serves existing results without Docker; only new scans fail."""
    patch_checks(monkeypatch, sandbox=RuntimeError("no worker heartbeat"))
    r = client.get("/health/ready")
    assert r.status_code == 200
    assert r.json()["status"] == "degraded"
    assert r.json()["checks"] == {
        "database": "ok", "redis": "ok", "sandbox": "error: no worker heartbeat",
    }


@pytest.mark.parametrize("down", ["database", "redis"])
def test_a_dependency_down_is_503_unavailable(client, monkeypatch, down):
    patch_checks(monkeypatch, **{down: ConnectionError("nope")})
    r = client.get("/health/ready")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "unavailable"
    assert body["checks"][down] == "error: ConnectionError"
    assert body["checks"]["sandbox"] == "unknown"  # not even asked: Redis may be what is down


# --- check_sandbox reads the worker's heartbeat from Redis ---------------------------------------


class FakeRedisClient:
    def __init__(self, value):
        self.value = value

    def get(self, key):
        assert key == "devpilot:sandbox:health"
        return self.value

    def close(self):
        pass


def with_heartbeat(monkeypatch, value):
    monkeypatch.setattr(
        core_health.redis.Redis, "from_url", staticmethod(lambda *a, **k: FakeRedisClient(value))
    )


def test_check_sandbox_ok_with_a_fresh_ok_heartbeat(monkeypatch):
    with_heartbeat(monkeypatch, json.dumps({"ok": True}))
    core_health.check_sandbox()


def test_check_sandbox_fails_when_the_worker_stopped_publishing(monkeypatch):
    with_heartbeat(monkeypatch, None)  # key expired: no live worker
    with pytest.raises(RuntimeError, match="no worker heartbeat"):
        core_health.check_sandbox()


def test_check_sandbox_fails_with_the_workers_reason_when_docker_is_down(monkeypatch):
    with_heartbeat(monkeypatch, json.dumps({"ok": False, "error": "sandbox unavailable"}))
    with pytest.raises(RuntimeError, match="sandbox unavailable"):
        core_health.check_sandbox()
