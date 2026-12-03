import time
from collections.abc import Iterator

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models import Repo, User


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(eng, "connect")
    def _enable_sqlite_fks(dbapi_conn, _record):
        # SQLite ignores FOREIGN KEY / ON DELETE CASCADE unless asked to enforce them.
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def db(engine) -> Iterator[Session]:
    with sessionmaker(bind=engine, expire_on_commit=False)() as session:
        yield session


@pytest.fixture
def repo(db) -> Repo:
    """A user's freshly created repo: status queued, never scanned (scan_id NULL)."""
    user = User(github_id=1, login="octocat")
    db.add(user)
    db.flush()
    r = Repo(
        owner_id=user.id, url="https://github.com/octocat/hello", gh_owner="octocat", gh_name="hello"
    )
    db.add(r)
    db.commit()
    return r


@pytest.fixture
def client(engine) -> Iterator[TestClient]:
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def _get_db() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def make_token():
    """Factory mimicking the token the Next.js server mints. Override any claim by keyword."""

    def _make(secret: str | None = None, **claims) -> str:
        settings = get_settings()
        now = int(time.time())
        payload = {
            "sub": "12345",
            "login": "octocat",
            "name": "The Octocat",
            "email": "octo@example.com",
            "picture": "https://avatars.githubusercontent.com/u/12345",
            "iss": settings.auth_jwt_issuer,
            "aud": settings.auth_jwt_audience,
            "iat": now,
            "exp": now + 300,
        }
        payload.update(claims)
        return jwt.encode(payload, secret or settings.auth_jwt_secret, algorithm="HS256")

    return _make


@pytest.fixture(autouse=True)
def _record_cloud_vm_marker(request):
    """Put the marker and its reason into the JUnit report: the CI skip gate reads it there."""
    marker = request.node.get_closest_marker("requires_cloud_vm")
    if marker is not None:
        reason = marker.kwargs.get("reason")
        assert reason, "requires_cloud_vm needs an explicit reason=..."
        request.node.user_properties.append(("requires_cloud_vm", reason))


# --- skips must be LOUD ----------------------------------------------------------------------------
# A docker-marked test that does not run proves nothing about the sandbox. Without a reachable
# Docker daemon those tests FAIL (see the `docker_client` fixture in tests/sandbox_real/conftest.py); only
# ALLOW_SKIP_DOCKER=1 turns that into a skip, and then this banner says the phase is unverified.


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    stats = terminalreporter.stats
    docker_skipped = [r for r in stats.get("skipped", []) if "docker" in r.keywords]
    docker_ran = [
        r for key in ("passed", "failed") for r in stats.get(key, [])
        if "docker" in r.keywords and r.when == "call"
    ]
    pg_skipped = [r for r in stats.get("skipped", []) if "integration" in r.keywords]
    tr = terminalreporter
    cloud_only = [r for r in docker_skipped if "requires_cloud_vm" in r.keywords]
    for r in cloud_only:
        tr.write_line(f"requires_cloud_vm (skipped, NOT VERIFIED here): {r.nodeid}", yellow=True, bold=True)
    if docker_skipped:
        tr.section("DOCKER TESTS WERE SKIPPED", red=True, bold=True)
        tr.write_line(f"docker-тесты: {len(docker_skipped)} пропущено ({len(docker_skipped)} docker tests SKIPPED), {len(docker_ran)} выполнено", red=True, bold=True)
        tr.write_line("The sandbox is UNVERIFIED: its container isolation was not checked against a real daemon.", red=True)
    elif docker_ran:
        tr.write_line(f"docker-тесты: {len(docker_ran)} выполнено, 0 пропущено (docker tests: {len(docker_ran)} ran, 0 skipped)", green=True)
    else:
        tr.write_line("docker-тесты: not selected in this run (UNVERIFIED unless run separately)", yellow=True)
    if pg_skipped:
        tr.write_line(f"integration-тесты (Postgres): {len(pg_skipped)} пропущено", yellow=True)
