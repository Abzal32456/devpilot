"""Races between concurrent POSTs on REAL Postgres (separate connections, real threads, committed
rows). Limits are checked under one advisory lock, so N simultaneous requests may not slip past a
limit that only some of them fit under. Skipped when Postgres is not reachable (integration banner)."""

import threading
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select, text, update
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_enqueue
from app.core.config import get_settings
from app.db.session import get_db
from app.main import app
from app.models import Repo, User

API_DIR = Path(__file__).resolve().parents[1]
THREADS = 8
ROUNDS = 5


def _postgres_reachable() -> bool:
    try:
        eng = create_engine(get_settings().database_url, connect_args={"connect_timeout": 2})
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        eng.dispose()
        return True
    except Exception:
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _postgres_reachable(), reason="Postgres is not reachable"),
]


@pytest.fixture(scope="module")
def pg_factory():
    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_DIR / "migrations"))
    command.upgrade(cfg, "head")
    engine = create_engine(get_settings().database_url, pool_size=THREADS + 2)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def world(pg_factory, make_token, monkeypatch):
    """(users, enqueued, post). Real DB behind the API; enqueue only records."""
    enqueued, users = [], []
    lock = threading.Lock()

    def get_real_db():
        with pg_factory() as session:
            yield session

    def enqueue(repo_id, scan_id):
        with lock:
            enqueued.append((repo_id, scan_id))

    app.dependency_overrides[get_db] = get_real_db
    app.dependency_overrides[get_enqueue] = lambda: enqueue

    def set_limits(**kw):
        base = get_settings()
        app.dependency_overrides[get_settings] = lambda: base.model_copy(update=kw)

    def new_user() -> dict:
        n = uuid.uuid4().int % 10**12
        users.append(n)
        return {"Authorization": f"Bearer {make_token(sub=str(n), login=f'race{n}')}"}

    def post(headers, name):
        with TestClient(app) as c:  # one client per thread
            return c.post(
                "/api/repos", json={"url": f"https://github.com/race/{name}"}, headers=headers
            )

    yield new_user, set_limits, post, enqueued
    app.dependency_overrides.clear()
    with pg_factory() as db:
        db.execute(delete(User).where(User.github_id.in_(users)))
        db.commit()


def blast(post, headers, names):
    barrier = threading.Barrier(len(names))

    def go(name):
        barrier.wait()
        return post(headers, name)

    with ThreadPoolExecutor(len(names)) as pool:
        return list(pool.map(go, names))


def repo_rows(pg_factory, headers_user_login_prefix="race"):
    with pg_factory() as db:
        return db.scalar(select(func.count()).select_from(Repo).join(User).where(
            User.login.like(f"{headers_user_login_prefix}%")))


def test_concurrent_posts_cannot_exceed_the_active_scan_limit(pg_factory, world):
    new_user, set_limits, post, enqueued = world
    set_limits(max_active_scans_per_user=2, max_repos_per_user=100, sandbox_max_concurrent=100)
    for _ in range(ROUNDS):
        before = len(enqueued)
        headers = new_user()
        results = blast(post, headers, [f"r{uuid.uuid4().hex[:8]}" for _ in range(THREADS)])
        codes = Counter(r.status_code for r in results)
        assert codes == {202: 2, 429: THREADS - 2}, codes
        assert {r.json()["error"]["code"] for r in results if r.status_code == 429} == {
            "too_many_active_scans"}
        assert len(enqueued) - before == 2
    # refused requests left no repository behind: exactly 2 per user
    with pg_factory() as db:
        per_user = db.execute(select(func.count()).select_from(Repo).join(User).where(
            User.login.like("race%")).group_by(User.id)).scalars().all()
    assert set(per_user) == {2}


def test_concurrent_posts_cannot_exceed_the_repo_limit(pg_factory, world):
    new_user, set_limits, post, enqueued = world
    set_limits(max_repos_per_user=3, max_active_scans_per_user=100, sandbox_max_concurrent=100)
    for _ in range(ROUNDS):
        headers = new_user()
        results = blast(post, headers, [f"r{uuid.uuid4().hex[:8]}" for _ in range(THREADS)])
        codes = Counter(r.status_code for r in results)
        assert codes == {202: 3, 429: THREADS - 3}, codes
        assert {r.json()["error"]["code"] for r in results if r.status_code == 429} == {
            "repo_limit_reached"}


def test_two_simultaneous_posts_of_one_new_url_start_exactly_one_scan(pg_factory, world):
    new_user, set_limits, post, enqueued = world
    set_limits(max_repos_per_user=100, max_active_scans_per_user=100, sandbox_max_concurrent=100)
    for _ in range(ROUNDS * 2):
        before = len(enqueued)
        headers, name = new_user(), f"same{uuid.uuid4().hex[:8]}"
        results = blast(post, headers, [name, name])
        assert sorted(r.status_code for r in results) == [202, 409], [r.text for r in results]
        assert len(enqueued) - before == 1
        ids = {r.json().get("id") for r in results if r.status_code == 202}
        with pg_factory() as db:
            assert db.scalar(select(func.count()).select_from(Repo).where(
                Repo.id.in_([uuid.UUID(i) for i in ids]))) == 1


def test_many_simultaneous_posts_of_one_finished_repo_start_one_rescan(pg_factory, world):
    new_user, set_limits, post, enqueued = world
    set_limits(max_repos_per_user=100, max_active_scans_per_user=100, sandbox_max_concurrent=100)
    headers, name = new_user(), "rescan-me"
    first = post(headers, name)
    assert first.status_code == 202
    with pg_factory() as db:
        db.execute(update(Repo).where(Repo.id == uuid.UUID(first.json()["id"])).values(status="done"))
        db.commit()
    before = len(enqueued)
    results = blast(post, headers, [name] * THREADS)
    assert Counter(r.status_code for r in results) == {202: 1, 409: THREADS - 1}
    assert len(enqueued) - before == 1
