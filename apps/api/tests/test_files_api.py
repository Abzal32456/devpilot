"""GET /api/repos/{id}/files: fields, paging (offset and keyset), order, totals, permissions.

SQLite here (BINARY collation == bytewise == Python str order of UTF-8 for the paths used); the real
Postgres order (COLLATE "C") is checked in test_files_api_postgres.py.
"""

import uuid

import pytest
from sqlalchemy import func, select

from app.api.deps import get_enqueue
from app.main import app
from app.models import ErrorCode, File, Repo
from app.services.scans import FileRow, ScanResult, fail_scan, persist_scan

TRICKY = [
    "A.py", "a.py", "a b.py", "a%b.py", "a-b.py", "a.b", "a/b.py", "a_b.py", "é.py", "e.py",
    "z.py", "Z.py", "_x", "-x", ".x", "😀.py", "日本語/ファイル.py", "ä.py", "a b/c", "a  b",
]


def bytewise(paths):
    return sorted(paths, key=lambda p: p.encode("utf-8"))


def auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _enqueue():
    app.dependency_overrides[get_enqueue] = lambda: lambda repo_id, scan_id: None


@pytest.fixture
def alice(make_token):
    return auth(make_token(sub="1001", login="alice"))


@pytest.fixture
def bob(make_token):
    return auth(make_token(sub="1002", login="bob"))


def new_repo(client, headers, name="Hello"):
    r = client.post("/api/repos", json={"url": f"https://github.com/octocat/{name}"}, headers=headers)
    assert r.status_code == 202, r.text
    return r.json()["id"]


def scan_id_of(db, repo_id):
    db.expire_all()
    return db.get(Repo, uuid.UUID(repo_id)).scan_id


def store(db, repo_id, paths, commit="c" * 40, binary=()):
    """Persist a successful scan of `paths` for the repo's currently claimed scan."""
    rows = [
        FileRow(path=p, sha256="a" * 64, size=len(p), loc=3, language="Python", is_binary=p in binary)
        for p in paths
    ]
    persist_scan(
        db, uuid.UUID(repo_id), scan_id_of(db, repo_id),
        ScanResult(files=rows, total_bytes=len(rows), commit_sha=commit),
    )


def rescan(client, headers, repo_id):
    r = client.post(f"/api/repos/{repo_id}/scan", headers=headers)
    assert r.status_code == 202, r.text


def seeded(client, db, headers, paths, **kw):
    repo_id = new_repo(client, headers)
    store(db, repo_id, paths, **kw)
    return repo_id


def get(client, headers, repo_id, **params):
    return client.get(f"/api/repos/{repo_id}/files", params=params, headers=headers)


def pages_by_offset(client, headers, repo_id, limit):
    got, offset = [], 0
    while True:
        body = get(client, headers, repo_id, limit=limit, offset=offset).json()
        got.append([i["path"] for i in body["items"]])
        if body["next_after_path"] is None:
            return got
        offset += limit


def pages_by_cursor(client, headers, repo_id, limit):
    got, after = [], None
    while True:
        params = {"limit": limit, **({"after_path": after} if after is not None else {})}
        body = get(client, headers, repo_id, **params).json()
        got.append([i["path"] for i in body["items"]])
        after = body["next_after_path"]
        if after is None:
            return got


# --- shape ---------------------------------------------------------------------------------------


def test_response_has_exactly_the_agreed_fields(client, db, alice):
    repo_id = seeded(client, db, alice, ["a.py", "b.bin"], binary={"b.bin"})
    r = get(client, alice, repo_id)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {
        "items", "limit", "total", "next_after_path", "scan_status", "commit_sha", "scanned_at"
    }
    assert body["items"] == [
        {"path": "a.py", "size": 4, "is_binary": False},
        {"path": "b.bin", "size": 5, "is_binary": True},
    ]  # no sha256 / language / loc
    assert body["limit"] == 100 and body["total"] == 2 and body["next_after_path"] is None
    assert body["scan_status"] == "done" and body["commit_sha"] == "c" * 40
    assert body["scanned_at"] is not None


def test_openapi_does_not_expose_sha256_language_or_loc(client):
    schema = client.get("/openapi.json").json()["components"]["schemas"]
    assert set(schema["FileOut"]["properties"]) == {"path", "size", "is_binary"}
    params = {
        p["name"]: p for p in client.get("/openapi.json").json()["paths"]["/api/repos/{repo_id}/files"]["get"]["parameters"]
    }
    assert {"repo_id", "limit", "offset", "after_path"} <= set(params)
    assert params["limit"]["schema"]["maximum"] == 500 and params["limit"]["schema"]["minimum"] == 1


def test_never_scanned_repo_is_200_with_nothing(client, alice):
    repo_id = new_repo(client, alice)
    r = get(client, alice, repo_id)
    assert r.status_code == 200
    body = r.json()
    assert body["items"] == [] and body["total"] == 0 and body["next_after_path"] is None
    assert body["scan_status"] == "queued" and body["commit_sha"] is None and body["scanned_at"] is None


# --- paging and order ----------------------------------------------------------------------------


@pytest.mark.parametrize("limit", [1, 2, 3, 7, 20, 21, 100])
def test_offset_and_keyset_pages_match_bytewise_order_without_gaps_or_duplicates(
    client, db, alice, limit
):
    repo_id = seeded(client, db, alice, TRICKY)
    expected = bytewise(TRICKY)
    by_offset = pages_by_offset(client, alice, repo_id, limit)
    by_cursor = pages_by_cursor(client, alice, repo_id, limit)
    assert by_offset == by_cursor  # byte for byte, page for page
    flat = [p for page in by_offset for p in page]
    assert flat == expected  # no gap, no duplicate, bytewise order
    assert all(len(page) == limit for page in by_offset[:-1])


@pytest.mark.parametrize(("count", "limit"), [(300, 100), (200, 100), (100, 100), (5, 5), (6, 3), (7, 3)])
def test_last_page_is_marked_correctly_when_count_is_a_multiple_of_limit(
    client, db, alice, count, limit
):
    paths = [f"f{i:04d}.py" for i in range(count)]
    repo_id = seeded(client, db, alice, paths)
    expected_pages = -(-count // limit)
    for pages in (pages_by_offset(client, alice, repo_id, limit),
                  pages_by_cursor(client, alice, repo_id, limit)):
        assert len(pages) == expected_pages  # never an extra empty page
        assert all(pages)  # ...and no page is empty
        assert [p for page in pages for p in page] == paths


def test_next_after_path_is_the_last_returned_path_also_in_offset_mode(client, db, alice):
    repo_id = seeded(client, db, alice, ["a", "b", "c", "d"])
    body = get(client, alice, repo_id, limit=2, offset=1).json()
    assert [i["path"] for i in body["items"]] == ["b", "c"]
    assert body["next_after_path"] == "c"
    assert get(client, alice, repo_id, limit=2, after_path="c").json()["items"] == [
        {"path": "d", "size": 1, "is_binary": False}
    ]


def test_offset_past_the_end_is_an_empty_last_page(client, db, alice):
    repo_id = seeded(client, db, alice, ["a", "b"])
    body = get(client, alice, repo_id, offset=50).json()
    assert body["items"] == [] and body["next_after_path"] is None and body["total"] == 2


def test_keyset_is_strictly_after_the_cursor_and_the_cursor_need_not_exist(client, db, alice):
    repo_id = seeded(client, db, alice, ["a", "c", "e"])
    assert [i["path"] for i in get(client, alice, repo_id, after_path="a").json()["items"]] == ["c", "e"]
    assert [i["path"] for i in get(client, alice, repo_id, after_path="b").json()["items"]] == ["c", "e"]
    assert get(client, alice, repo_id, after_path="e").json()["items"] == []
    assert get(client, alice, repo_id, after_path="").json()["items"]  # '' is a valid cursor: all rows


# --- validation (unified error format) -----------------------------------------------------------


def error(r, status, code=None):
    assert r.status_code == status, r.text
    body = r.json()
    assert set(body) == {"error"} and body["error"]["message"]
    if code:
        assert body["error"]["code"] == code
    return body["error"]


@pytest.mark.parametrize("limit", [0, -1, 501, 10_000])
def test_limit_is_1_to_500(client, db, alice, limit):
    repo_id = seeded(client, db, alice, ["a"])
    error(get(client, alice, repo_id, limit=limit), 422)


def test_limit_500_is_allowed_and_default_is_100(client, db, alice):
    paths = [f"f{i:03d}" for i in range(150)]
    repo_id = seeded(client, db, alice, paths)
    assert len(get(client, alice, repo_id).json()["items"]) == 100
    assert len(get(client, alice, repo_id, limit=500).json()["items"]) == 150


def test_offset_10000_is_allowed_and_10001_is_422_with_a_hint(client, db, alice):
    repo_id = seeded(client, db, alice, ["a"])
    assert get(client, alice, repo_id, offset=10_000).status_code == 200
    err = error(get(client, alice, repo_id, offset=10_001), 422, "offset_too_large")
    assert "after_path" in err["message"]
    error(get(client, alice, repo_id, offset=-1), 422)


@pytest.mark.parametrize("offset", [0, 1])
def test_offset_together_with_after_path_is_422_even_for_offset_zero(client, db, alice, offset):
    repo_id = seeded(client, db, alice, ["a", "b"])
    error(get(client, alice, repo_id, offset=offset, after_path="a"), 422, "offset_with_after_path")


def test_after_path_with_nul_or_too_long_is_422_not_a_500(client, db, alice):
    repo_id = seeded(client, db, alice, ["a"])
    error(get(client, alice, repo_id, after_path="a\x00b"), 422, "invalid_after_path")
    error(get(client, alice, repo_id, after_path="x" * 1025), 422, "invalid_after_path")
    assert get(client, alice, repo_id, after_path="x" * 1024).status_code == 200


def test_repo_id_must_be_a_uuid(client, alice):
    error(client.get("/api/repos/not-a-uuid/files", headers=alice), 422)


# --- permissions ---------------------------------------------------------------------------------


def test_requires_a_token(client, db, alice):
    repo_id = seeded(client, db, alice, ["a"])
    assert client.get(f"/api/repos/{repo_id}/files").status_code == 401


def test_someone_elses_repo_is_404_and_looks_like_a_missing_one(client, db, alice, bob):
    repo_id = seeded(client, db, alice, ["a"])
    foreign = error(get(client, bob, repo_id), 404, "not_found")
    missing = error(get(client, bob, uuid.uuid4()), 404, "not_found")
    assert foreign == missing  # same body: no way to tell "exists but not yours" from "no such repo"


def test_deleted_repo_is_404(client, db, alice):
    repo_id = seeded(client, db, alice, ["a"])
    repo = db.get(Repo, uuid.UUID(repo_id))
    repo.status = "done"
    db.commit()
    assert client.delete(f"/api/repos/{repo_id}", headers=alice).status_code == 204
    error(get(client, alice, repo_id), 404, "not_found")


# --- total == real COUNT(*), and what is shown during/after rescans ------------------------------


def real_count(db, repo_id):
    db.expire_all()
    return db.scalar(select(func.count()).select_from(File).where(File.repo_id == uuid.UUID(repo_id)))


def test_total_equals_count_after_persist_after_smaller_rescan_and_after_failed_rescan(
    client, db, alice
):
    repo_id = seeded(client, db, alice, TRICKY, commit="1" * 40)
    first = get(client, alice, repo_id).json()
    assert first["total"] == real_count(db, repo_id) == len(TRICKY)

    # failed rescan: the previous results (and their commit/scanned_at) stay; status says error
    rescan(client, alice, repo_id)
    mid = get(client, alice, repo_id).json()
    assert mid["scan_status"] == "queued"  # a rescan is running, last results are still served
    assert mid["total"] == len(TRICKY) and mid["commit_sha"] == "1" * 40
    assert [i["path"] for i in mid["items"]] == bytewise(TRICKY)[:100]
    fail_scan(db, uuid.UUID(repo_id), scan_id_of(db, repo_id), ErrorCode.TIMEOUT, "slow")
    failed = get(client, alice, repo_id).json()
    assert failed["scan_status"] == "error"
    assert failed["total"] == real_count(db, repo_id) == len(TRICKY)
    assert failed["commit_sha"] == "1" * 40 and failed["scanned_at"] == first["scanned_at"]
    assert [i["path"] for i in failed["items"]] == [i["path"] for i in first["items"]]

    # successful rescan with FEWER files: old rows are gone, total follows the real count
    rescan(client, alice, repo_id)
    store(db, repo_id, ["A.py", "é.py", "z.py"], commit="2" * 40)
    after = get(client, alice, repo_id).json()
    assert after["total"] == real_count(db, repo_id) == 3
    assert [i["path"] for i in after["items"]] == bytewise(["A.py", "é.py", "z.py"])
    assert after["commit_sha"] == "2" * 40 and after["scan_status"] == "done"
    assert after["scanned_at"] >= first["scanned_at"]
    assert after["next_after_path"] is None


def test_files_of_other_repos_never_mix_in(client, db, alice, bob):
    a = seeded(client, db, alice, ["a1", "a2"])
    b = seeded(client, db, bob, ["b1"])
    assert [i["path"] for i in get(client, alice, a).json()["items"]] == ["a1", "a2"]
    assert [i["path"] for i in get(client, bob, b).json()["items"]] == ["b1"]
