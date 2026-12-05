"""POST/GET/DELETE /api/repos: behaviour, limits, error format. SQLite + a recording enqueue."""

import uuid

import pytest
from sqlalchemy import func, select, update

from app.api.deps import get_enqueue
from app.core.config import Settings, get_settings
from app.main import app
from app.models import ErrorCode, Repo, RepoStatus, User
from app.services import scans
from app.services.scans import RUNNING_STALE_AFTER

URL = "https://github.com/octocat/Hello-World"


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def enqueued():
    return []


@pytest.fixture
def enqueue_ok(enqueued):
    app.dependency_overrides[get_enqueue] = lambda: lambda repo_id, scan_id: enqueued.append(
        (repo_id, scan_id)
    )


@pytest.fixture
def limits():
    """limits(max_repos_per_user=.., ...) overrides the settings the API sees."""

    def set_(**kw):
        base = get_settings()
        app.dependency_overrides[get_settings] = lambda: base.model_copy(update=kw)

    return set_


@pytest.fixture
def alice(make_token):
    return auth(make_token(sub="1001", login="alice"))


@pytest.fixture
def bob(make_token):
    return auth(make_token(sub="1002", login="bob"))


def post_repo(client, headers, name="Hello-World", owner="octocat", url=None):
    return client.post("/api/repos", json={"url": url if url is not None else f"https://github.com/{owner}/{name}"},
                       headers=headers)


def finish(db, repo_id, status=RepoStatus.DONE):
    repo_id = uuid.UUID(str(repo_id))
    db.execute(update(Repo).where(Repo.id == repo_id).values(status=status.value))
    db.commit()


def age_heartbeat(db, repo_id):
    repo_id = uuid.UUID(str(repo_id))
    db.execute(update(Repo).where(Repo.id == repo_id).values(
        scan_heartbeat_at=scans._db_ago(db, RUNNING_STALE_AFTER + scans.timedelta(minutes=1)),
        scan_started_at=scans._db_ago(db, RUNNING_STALE_AFTER + scans.timedelta(minutes=1)),
        status="cloning"))
    db.commit()


# --- settings -----------------------------------------------------------------------------------


def test_limits_default_and_are_settings(monkeypatch):
    s = Settings()
    assert (s.max_repos_per_user, s.max_active_scans_per_user, s.sandbox_max_concurrent) == (20, 2, 2)
    monkeypatch.setenv("MAX_REPOS_PER_USER", "5")
    monkeypatch.setenv("SANDBOX_MAX_CONCURRENT", "4")
    s = Settings()
    assert s.max_repos_per_user == 5 and s.sandbox_max_concurrent == 4
    with pytest.raises(ValueError):
        Settings(max_active_scans_per_user=0)


# --- create -------------------------------------------------------------------------------------


def test_create_returns_202_and_enqueues_exactly_that_scan(client, db, alice, enqueue_ok, enqueued):
    r = post_repo(client, alice)
    assert r.status_code == 202, r.text
    body = r.json()
    assert (body["status"], body["gh_owner"], body["gh_name"], body["url"]) == (
        "queued", "octocat", "Hello-World", URL)
    assert body["scan_id"] and body["error"] is None and body["file_count"] is None
    assert enqueued == [(uuid.UUID(body["id"]), uuid.UUID(body["scan_id"]))]
    assert db.scalar(select(func.count()).select_from(Repo)) == 1


@pytest.mark.parametrize("bad", [
    "http://github.com/o/r", "https://gitlab.com/o/r", "https://github.com/o", "https://github.com/o/r/extra",
    "https://github.com/o/r?x=1", "https://user@github.com/o/r", "git@github.com:o/r.git", "", "javascript:alert(1)",
    "https://github.com/../r", "https://github.com:8443/o/r",
])
def test_invalid_urls_are_422_and_create_nothing(client, db, alice, enqueue_ok, enqueued, bad):
    r = post_repo(client, alice, url=bad)
    assert r.status_code == 422
    assert r.json()["error"]["code"] in ("invalid_repo_url", "validation_error")
    assert db.scalar(select(func.count()).select_from(Repo)) == 0 and enqueued == []


def test_missing_body_is_a_validation_error_with_field_details(client, alice, enqueue_ok):
    r = client.post("/api/repos", json={}, headers=alice)
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "validation_error" and err["details"][0]["field"] == "body.url"


def test_the_same_repo_in_other_spellings_is_one_repo_and_a_rescan(client, db, alice, enqueue_ok, enqueued):
    first = post_repo(client, alice).json()
    finish(db, first["id"])
    for spelling in (URL + ".git", URL + "/", URL.upper().replace("HTTPS", "https").replace("GITHUB.COM", "github.com")):
        r = post_repo(client, alice, url=spelling)
        assert r.status_code == 202, (spelling, r.text)
        assert r.json()["id"] == first["id"]  # same row
        finish(db, first["id"])
    assert db.scalar(select(func.count()).select_from(Repo)) == 1
    assert len(enqueued) == 4 and len({s for _, s in enqueued}) == 4  # a fresh scan_id each time


def test_posting_the_same_url_while_its_scan_is_live_is_409_like_the_scan_endpoint(client, alice, enqueue_ok, enqueued):
    first = post_repo(client, alice).json()
    again = post_repo(client, alice)
    scan = client.post(f"/api/repos/{first['id']}/scan", headers=alice)
    assert again.status_code == scan.status_code == 409
    assert again.json() == scan.json() == {
        "error": {"code": "scan_in_progress", "message": "A scan of this repository is already running."}}
    assert len(enqueued) == 1


def test_posting_the_same_url_behaves_exactly_like_post_scan_when_not_live(client, db, alice, enqueue_ok, enqueued):
    repo = post_repo(client, alice).json()
    finish(db, repo["id"], RepoStatus.ERROR)
    via_post = post_repo(client, alice)
    finish(db, repo["id"], RepoStatus.ERROR)
    via_scan = client.post(f"/api/repos/{repo['id']}/scan", headers=alice)
    assert via_post.status_code == via_scan.status_code == 202
    keys = lambda b: {k: b[k] for k in ("id", "url", "status", "error", "error_code")}  # noqa: E731
    assert keys(via_post.json()) == keys(via_scan.json())
    assert via_post.json()["scan_id"] != via_scan.json()["scan_id"]


def test_the_same_url_of_two_users_is_two_repos(client, db, alice, bob, enqueue_ok):
    a, b = post_repo(client, alice).json(), post_repo(client, bob).json()
    assert a["id"] != b["id"]


# --- read / ownership ---------------------------------------------------------------------------


def test_list_and_read_are_scoped_to_the_owner(client, alice, bob, enqueue_ok):
    mine = post_repo(client, alice).json()
    post_repo(client, bob, name="other")
    listed = client.get("/api/repos", headers=alice).json()["items"]
    assert [r["id"] for r in listed] == [mine["id"]]
    assert client.get(f"/api/repos/{mine['id']}", headers=alice).json()["id"] == mine["id"]

    stolen = client.get(f"/api/repos/{mine['id']}", headers=bob)
    missing = client.get(f"/api/repos/{uuid.uuid4()}", headers=bob)
    assert stolen.status_code == missing.status_code == 404
    assert stolen.json() == missing.json()  # indistinguishable from a repo that does not exist


def test_other_users_repos_cannot_be_rescanned_or_deleted(client, alice, bob, enqueue_ok, enqueued):
    mine = post_repo(client, alice).json()
    assert client.post(f"/api/repos/{mine['id']}/scan", headers=bob).status_code == 404
    assert client.delete(f"/api/repos/{mine['id']}", headers=bob).status_code == 404
    assert len(enqueued) == 1


def test_a_failed_scan_is_visible_with_its_readable_error(client, db, alice, enqueue_ok):
    repo = post_repo(client, alice).json()
    scan_id = uuid.UUID(repo["scan_id"])
    scans.fail_scan(db, uuid.UUID(repo["id"]), scan_id, ErrorCode.TOO_LARGE, "The repository is too large.")
    body = client.get(f"/api/repos/{repo['id']}", headers=alice).json()
    assert (body["status"], body["error_code"], body["error"]) == ("error", "too_large", "The repository is too large.")


def test_repo_exposes_scanned_at_null_until_a_scan_has_stored_results(client, db, alice, enqueue_ok):
    """The web UI keys its file list on (commit_sha, scanned_at): the field must be in the repo payload."""
    repo = post_repo(client, alice).json()
    assert "scanned_at" in repo and repo["scanned_at"] is None
    scans.fail_scan(db, uuid.UUID(repo["id"]), uuid.UUID(repo["scan_id"]), ErrorCode.TOO_LARGE, "Too large.")
    body = client.get(f"/api/repos/{repo['id']}", headers=alice).json()
    assert body["scanned_at"] is None  # a failed first scan stored nothing


# --- delete -------------------------------------------------------------------------------------


def test_delete_removes_the_repo_and_frees_a_slot(client, db, alice, enqueue_ok, limits):
    limits(max_repos_per_user=1)
    repo = post_repo(client, alice).json()
    finish(db, repo["id"])
    assert post_repo(client, alice, name="second").status_code == 429
    assert client.delete(f"/api/repos/{repo['id']}", headers=alice).status_code == 204
    assert client.get(f"/api/repos/{repo['id']}", headers=alice).status_code == 404
    assert post_repo(client, alice, name="second").status_code == 202


def test_delete_during_a_live_scan_is_409(client, alice, enqueue_ok):
    repo = post_repo(client, alice).json()
    r = client.delete(f"/api/repos/{repo['id']}", headers=alice)
    assert r.status_code == 409 and r.json()["error"]["code"] == "scan_in_progress"
    assert client.get(f"/api/repos/{repo['id']}", headers=alice).status_code == 200


# --- limits -------------------------------------------------------------------------------------


def test_repo_limit_blocks_new_repos_but_not_rescans(client, db, alice, enqueue_ok, limits, enqueued):
    limits(max_repos_per_user=2, max_active_scans_per_user=10)
    ids = []
    for n in range(2):
        r = post_repo(client, alice, name=f"r{n}")
        assert r.status_code == 202
        ids.append(r.json()["id"])
        finish(db, ids[-1])
    over = post_repo(client, alice, name="r2")
    assert over.status_code == 429 and over.json()["error"]["code"] == "repo_limit_reached"
    assert db.scalar(select(func.count()).select_from(Repo)) == 2  # the refused one was not kept
    assert post_repo(client, alice, name="r0").status_code == 202  # rescan of an existing one


def test_another_users_repos_do_not_count_against_my_limit(client, db, alice, bob, enqueue_ok, limits):
    limits(max_repos_per_user=1)
    assert post_repo(client, bob).status_code == 202
    assert post_repo(client, alice).status_code == 202


def test_active_scan_limit_per_user(client, db, alice, bob, enqueue_ok, limits, enqueued):
    limits(max_active_scans_per_user=2, sandbox_max_concurrent=99)
    first = post_repo(client, alice, name="a").json()
    post_repo(client, alice, name="b")
    refused = post_repo(client, alice, name="c")
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "too_many_active_scans"
    assert refused.headers["retry-after"]
    assert db.scalar(select(func.count()).select_from(Repo).where(Repo.gh_name == "c")) == 0
    assert len(enqueued) == 2
    assert post_repo(client, bob, name="x").status_code == 202  # not shared between users

    finish(db, first["id"])  # a slot frees up when a scan ends
    assert post_repo(client, alice, name="c").status_code == 202


def test_a_dead_scan_does_not_occupy_a_slot(client, db, alice, enqueue_ok, limits):
    limits(max_active_scans_per_user=1, sandbox_max_concurrent=99)
    first = post_repo(client, alice, name="a").json()
    assert post_repo(client, alice, name="b").status_code == 429
    age_heartbeat(db, uuid.UUID(first["id"]))  # the worker died
    assert post_repo(client, alice, name="b").status_code == 202


def test_global_sandbox_ceiling_counts_running_scans_only(client, db, alice, bob, enqueue_ok, limits):
    limits(sandbox_max_concurrent=1, max_active_scans_per_user=5)
    bobs = post_repo(client, bob).json()
    assert post_repo(client, alice, name="q").status_code == 202  # bob is only queued: no sandbox yet
    scans.advance_stage(db, uuid.UUID(bobs["id"]), uuid.UUID(bobs["scan_id"]), RepoStatus.CLONING)

    busy = post_repo(client, alice, name="late")
    assert busy.status_code == 429 and busy.json()["error"]["code"] == "sandbox_busy"
    assert busy.headers["retry-after"]
    scans.advance_stage(db, uuid.UUID(bobs["id"]), uuid.UUID(bobs["scan_id"]), RepoStatus.ANALYZING)
    assert post_repo(client, alice, name="late").status_code == 429  # analyzing is a sandbox too
    finish(db, bobs["id"])
    assert post_repo(client, alice, name="late").status_code == 202


# --- queue failure ------------------------------------------------------------------------------


def broken(exc):
    def enqueue(repo_id, scan_id):
        raise exc

    app.dependency_overrides[get_enqueue] = lambda: enqueue


def test_queue_failure_is_503_and_the_scan_is_failed_at_once(client, db, alice):
    broken(ConnectionError("redis down"))
    r = post_repo(client, alice)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "queue_unavailable" and r.headers["retry-after"]
    assert "redis" not in r.text.lower()  # no internals in the message
    repo = db.scalar(select(Repo))
    assert (repo.status, repo.error_code, repo.scan_finished_at is not None) == ("error", "queue_unavailable", True)

    # and the repo is not stuck: with a working queue the next POST goes through
    app.dependency_overrides[get_enqueue] = lambda: lambda r_, s_: None
    again = post_repo(client, alice)
    assert again.status_code == 202 and again.json()["id"] == str(repo.id)


def test_queue_failure_on_rescan_is_503_too(client, db, alice, enqueue_ok):
    repo = post_repo(client, alice).json()
    finish(db, repo["id"])
    broken(OSError("boom"))
    r = client.post(f"/api/repos/{repo['id']}/scan", headers=alice)
    assert r.status_code == 503
    db.expire_all()
    assert db.get(Repo, uuid.UUID(repo["id"])).error_code == "queue_unavailable"


def test_a_really_unreachable_broker_gives_503_quickly(client, db, alice, monkeypatch):
    """The real enqueue_scan against a Redis port where nothing listens (no mocks of Celery)."""
    import socket
    import time

    from app.tasks import celery_app, scan_tasks

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(celery_app.conf, "broker_url", f"redis://127.0.0.1:{port}/0")
    monkeypatch.setattr(celery_app, "_pool", None, raising=False)
    app.dependency_overrides[get_enqueue] = lambda: scan_tasks.enqueue_scan

    started = time.monotonic()
    r = post_repo(client, alice)
    assert r.status_code == 503, r.text
    assert time.monotonic() - started < 15
    assert db.scalar(select(Repo.error_code)) == "queue_unavailable"


# --- ONE error format ---------------------------------------------------------------------------


def error_routes():
    for path, ops in app.openapi()["paths"].items():
        if path.startswith("/health"):  # probes report component status, not API errors
            continue
        for method, op in ops.items():
            yield path, method, op


def test_every_declared_error_response_uses_the_one_schema():
    seen = 0
    for path, method, op in error_routes():
        responses = op["responses"]
        assert "401" in responses and "422" in responses, (method, path)
        for code, resp in responses.items():
            if code.startswith(("4", "5")):
                ref = resp["content"]["application/json"]["schema"]["$ref"]
                assert ref.endswith("/ErrorResponse"), (method, path, code, ref)
                seen += 1
    assert seen >= 20


def test_runtime_errors_all_have_the_same_shape(client, alice, enqueue_ok):
    cases = [
        client.get("/api/me"),                                    # 401
        client.get("/api/repos"),                                 # 401
        client.get("/api/nope", headers=alice),                   # 404 unknown route
        client.patch("/api/repos", headers=alice),                # 405
        client.get("/api/repos/not-a-uuid", headers=alice),       # 422
        client.get(f"/api/repos/{uuid.uuid4()}", headers=alice),  # 404 repo
        client.post("/api/repos", json={"url": "x"}, headers=alice),  # 422 url
    ]
    for r in cases:
        body = r.json()
        assert set(body) == {"error"} and {"code", "message"} <= set(body["error"]), (r.url, body)
        assert "Traceback" not in r.text and "detail" not in body
    assert [r.status_code for r in cases] == [401, 401, 404, 405, 422, 404, 422]
    assert cases[0].headers["www-authenticate"] == "Bearer"


def test_health_keeps_its_probe_body(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_users_table_still_filled_by_the_auth_chain(client, db, alice):
    client.get("/api/me", headers=alice)
    assert db.scalar(select(func.count()).select_from(User)) == 1
