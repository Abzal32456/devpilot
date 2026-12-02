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
