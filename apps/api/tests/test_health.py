from app.api.routes import health as health_routes


def test_health_ok(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_ready_ok_when_dependencies_up(client, monkeypatch):
    monkeypatch.setattr(health_routes, "check_database", lambda: None)
    monkeypatch.setattr(health_routes, "check_redis", lambda: None)
    r = client.get("/health/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "checks": {"database": "ok", "redis": "ok"}}


def test_ready_503_when_a_dependency_is_down(client, monkeypatch):
    def boom():
        raise ConnectionError("nope")

    monkeypatch.setattr(health_routes, "check_database", lambda: None)
    monkeypatch.setattr(health_routes, "check_redis", boom)
    r = client.get("/health/ready")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "degraded"
    assert body["checks"] == {"database": "ok", "redis": "error: ConnectionError"}
