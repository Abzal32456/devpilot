"""GET /api/repos/{id}/files on REAL Postgres, on a database built by the real migrations.

The point: the endpoint's order must be bytewise (COLLATE "C", migration 0004) and must not depend on
the server's locale (the compose DB is en_US.utf8, where 'a' < 'B' and punctuation is ignored).
Pages by offset and by after_path must equal Python's UTF-8 byte order, with no gap or duplicate.
"""

import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from tests.test_files_api import TRICKY, bytewise
from tests.test_migrations_0004_0005 import (  # noqa: F401  (temp_db is a fixture)
    _postgres_reachable,
    alembic,
    temp_db,
)

from app.api.deps import get_enqueue
from app.db.session import get_db
from app.main import app
from app.models import Repo
from app.services.scans import FileRow, ScanResult, claim_scan, persist_scan

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _postgres_reachable(), reason="Postgres is not reachable"),
]


@pytest.fixture
def pg_client(temp_db, make_token) -> Iterator[tuple[TestClient, Session, dict, Repo]]:  # noqa: F811
    url, engine = temp_db
    alembic(url, "upgrade", "head")
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def _get_db():
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_enqueue] = lambda: lambda repo_id, scan_id: None
    headers = {"Authorization": f"Bearer {make_token(sub='1001', login='alice')}"}
    with TestClient(app) as client, factory() as db:
        client.get("/api/me", headers=headers)  # creates the user
        user = db.scalar(text("SELECT id FROM users WHERE github_id = 1001"))
        repo = Repo(owner_id=user, url="https://github.com/o/r", gh_owner="o", gh_name="r")
        db.add(repo)
        db.commit()
        yield client, db, headers, repo
    app.dependency_overrides.clear()


def seed(db, repo, paths):
    scan = claim_scan(db, repo.id)
    rows = [FileRow(path=p, sha256="a" * 64, size=1) for p in paths]
    persist_scan(db, repo.id, scan, ScanResult(files=rows, total_bytes=len(rows)))


def fetch_all(client, headers, repo_id, limit, mode):
    pages, offset, after = [], 0, None
    while True:
        params = {"limit": limit}
        if mode == "offset":
            params["offset"] = offset
        elif after is not None:
            params["after_path"] = after
        body = client.get(f"/api/repos/{repo_id}/files", params=params, headers=headers).json()
        pages.append([i["path"] for i in body["items"]])
        if body["next_after_path"] is None:
            return pages, body
        offset, after = offset + limit, body["next_after_path"]


def test_server_locale_is_not_bytewise_so_this_test_is_meaningful(pg_client):
    """On the compose DB (en_US.utf8) a locale-ordered query differs from byte order; the endpoint must not."""
    client, db, headers, repo = pg_client
    seed(db, repo, TRICKY)
    linguistic = [r[0] for r in db.execute(text(
        'SELECT path FROM files WHERE repo_id = :r ORDER BY path COLLATE "default"'), {"r": repo.id})]
    if linguistic == bytewise(TRICKY):
        pytest.skip("this server's default collation is already bytewise (C/POSIX): nothing to contrast")
    pages, _ = fetch_all(client, headers, repo.id, 500, "offset")
    assert pages[0] == bytewise(TRICKY) != linguistic


@pytest.mark.parametrize("limit", [1, 3, 5, 20])
def test_endpoint_pages_equal_python_byte_order_by_offset_and_by_cursor(pg_client, limit):
    client, db, headers, repo = pg_client
    seed(db, repo, TRICKY)
    by_offset, last = fetch_all(client, headers, repo.id, limit, "offset")
    by_cursor, _ = fetch_all(client, headers, repo.id, limit, "cursor")
    assert by_offset == by_cursor
    assert [p for page in by_offset for p in page] == bytewise(TRICKY)  # no gaps, no duplicates
    assert last["total"] == len(TRICKY)


@pytest.mark.parametrize(("count", "limit"), [(300, 100), (200, 100), (101, 100)])
def test_multiples_of_limit_have_no_extra_empty_page(pg_client, count, limit):
    client, db, headers, repo = pg_client
    paths = [f"d{i % 7}/f{i:04d}.py" for i in range(count)]
    seed(db, repo, paths)
    for mode in ("offset", "cursor"):
        pages, _ = fetch_all(client, headers, repo.id, limit, mode)
        assert len(pages) == -(-count // limit) and all(pages)
        assert [p for page in pages for p in page] == bytewise(paths)


def test_other_users_get_404_on_postgres_too(pg_client, make_token):
    client, db, headers, repo = pg_client
    seed(db, repo, ["a"])
    bob = {"Authorization": f"Bearer {make_token(sub='1002', login='bob')}"}
    r = client.get(f"/api/repos/{repo.id}/files", headers=bob)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    assert client.get(f"/api/repos/{uuid.uuid4()}/files", headers=bob).status_code == 404
