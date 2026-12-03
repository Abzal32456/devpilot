"""The scan pipeline (preflight -> clone -> analyze -> persist) with a fake sandbox, on SQLite."""

import uuid

import pytest
from sqlalchemy import func, select, update

from app.models import ErrorCode, File, Repo
from app.services import scans
from app.services.sandbox import USER_MESSAGES, SandboxError
from app.services.scan_runner import run_scan
from app.services.scans import (
    RUNNING_STALE_AFTER,
    FileRow,
    ScanResult,
    claim_scan,
    persist_scan,
)


class FakeSandbox:
    def __init__(self, db=None, repo_id=None):
        self.calls: list[str] = []
        self.seen_status: dict[str, str] = {}
        self.clone_exc: BaseException | None = None
        self.analyze_exc: BaseException | None = None
        self.volume_exc: BaseException | None = None
        self.result = ScanResult(
            files=[FileRow(path="a.py", sha256="a" * 64, size=3)],
            commit_sha="c" * 40, default_branch="main", total_bytes=3, warnings=["note"],
        )
        self.on_clone = None
        self._db, self._repo_id = db, repo_id

    def _status(self) -> str:
        self._db.expire_all()
        return self._db.get(Repo, self._repo_id).status

    def create_volume(self, scan_id):
        self.calls.append("volume")
        if self.volume_exc:
            raise self.volume_exc

    def clone(self, scan_id, url, tick):
        self.calls.append("clone")
        self.seen_status["clone"] = self._status()
        self.seen_url = url
        if self.on_clone:
            self.on_clone(tick)
        if self.clone_exc:
            raise self.clone_exc

    def analyze(self, scan_id, tick):
        self.calls.append("analyze")
        self.seen_status["analyze"] = self._status()
        if self.analyze_exc:
            raise self.analyze_exc
        return self.result

    def cleanup(self, scan_id):
        self.calls.append("cleanup")


@pytest.fixture
def started(db, repo):
    scan_id = claim_scan(db, repo.id)
    return scan_id, FakeSandbox(db, repo.id)


def state(db, repo) -> Repo:
    db.expire_all()
    return db.get(Repo, repo.id)


def test_happy_path(db, repo, started):
    scan_id, box = started
    assert run_scan(db, box, repo.id, scan_id) == "done"

    assert box.calls == ["volume", "clone", "analyze", "cleanup"]
    assert box.seen_status == {"clone": "cloning", "analyze": "analyzing"}
    assert box.seen_url == repo.url
    r = state(db, repo)
    assert (r.status, r.file_count, r.commit_sha, r.default_branch) == ("done", 1, "c" * 40, "main")
    assert r.warnings == ["note"] and r.error is None


@pytest.mark.parametrize("code", list(ErrorCode))
@pytest.mark.parametrize("stage", ["clone", "analyze"])
def test_every_error_code_ends_as_a_readable_error_on_the_repo(db, repo, started, code, stage):
    scan_id, box = started
    setattr(box, f"{stage}_exc", SandboxError(code))
    assert run_scan(db, box, repo.id, scan_id) == "failed"

    r = state(db, repo)
    assert (r.status, r.error_code, r.error) == ("error", code.value, USER_MESSAGES[code])
    assert r.scan_finished_at is not None
    assert box.calls[-1] == "cleanup"


def test_a_failed_rescan_keeps_the_previous_results(db, repo):
    first = claim_scan(db, repo.id)
    persist_scan(db, repo.id, first, ScanResult(files=[FileRow(path="old.py", sha256="b" * 64, size=1)]))
    second = claim_scan(db, repo.id)
    box = FakeSandbox(db, repo.id)
    box.clone_exc = SandboxError(ErrorCode.TIMEOUT)
    run_scan(db, box, repo.id, second)
    assert list(db.scalars(select(File.path))) == ["old.py"]
    assert state(db, repo).status == "error"


def test_unexpected_exceptions_become_internal_error_without_leaking_details(db, repo, started):
    scan_id, box = started
    box.clone_exc = RuntimeError("password=hunter2 at /srv/secret/path.py line 42")
    assert run_scan(db, box, repo.id, scan_id) == "failed"
    r = state(db, repo)
    assert r.error_code == "internal_error" and r.error == USER_MESSAGES[ErrorCode.INTERNAL_ERROR]
    assert "hunter2" not in r.error and "Traceback" not in r.error and "/srv" not in r.error


def test_celery_soft_time_limit_is_recorded_as_a_timeout(db, repo, started):
    from celery.exceptions import SoftTimeLimitExceeded

    scan_id, box = started
    box.analyze_exc = SoftTimeLimitExceeded()
    assert run_scan(db, box, repo.id, scan_id, time_limit_exc=SoftTimeLimitExceeded) == "failed"
    assert state(db, repo).error_code == "timeout"
    assert box.calls[-1] == "cleanup"


def test_a_task_whose_scan_was_superseded_writes_nothing(db, repo):
    old = claim_scan(db, repo.id)
    db.execute(update(Repo).where(Repo.id == repo.id).values(
        scan_heartbeat_at=scans._db_ago(db, RUNNING_STALE_AFTER + scans.timedelta(minutes=1)),
        status="cloning"))
    db.commit()
    new = claim_scan(db, repo.id)
    box = FakeSandbox(db, repo.id)

    assert run_scan(db, box, repo.id, old) == "stale"
    assert box.calls == ["cleanup"]  # never touched Docker, still cleans (idempotent) up
    r = state(db, repo)
    assert (r.scan_id, r.status, r.error) == (new, "queued", None)


def test_superseded_while_running_stops_at_the_next_heartbeat(db, repo, started):
    scan_id, box = started

    def supersede_then_tick(tick):
        # the repo is taken over while the clone container is running
        db.execute(update(Repo).where(Repo.id == repo.id).values(scan_id=uuid.uuid4(), status="queued"))
        db.commit()
        tick()

    box.on_clone = supersede_then_tick
    assert run_scan(db, box, repo.id, scan_id) == "stale"
    assert "analyze" not in box.calls and box.calls[-1] == "cleanup"
    r = state(db, repo)
    assert r.status == "queued" and r.error is None  # the new owner's state is untouched


def test_tick_beats_the_heartbeat(db, repo, started):
    scan_id, box = started
    before = {}

    def check(tick):
        scans_age = scans._db_ago(db, RUNNING_STALE_AFTER)
        db.execute(update(Repo).where(Repo.id == repo.id).values(scan_heartbeat_at=scans_age))
        db.commit()
        before["hb"] = state(db, repo).scan_heartbeat_at
        tick()
        before["after"] = state(db, repo).scan_heartbeat_at

    box.on_clone = check
    run_scan(db, box, repo.id, scan_id)
    assert before["after"] > before["hb"]


def test_preflight_failure_never_reaches_docker(db, repo, started):
    scan_id, box = started

    def preflight(owner, name):
        assert (owner, name) == ("octocat", "hello")
        raise SandboxError(ErrorCode.NOT_FOUND_OR_PRIVATE)

    assert run_scan(db, box, repo.id, scan_id, preflight=preflight) == "failed"
    assert box.calls == ["cleanup"]
    assert state(db, repo).error_code == "not_found_or_private"


def test_sandbox_unavailable_at_volume_creation(db, repo, started):
    scan_id, box = started
    box.volume_exc = SandboxError(ErrorCode.SANDBOX_UNAVAILABLE)
    run_scan(db, box, repo.id, scan_id)
    assert state(db, repo).error_code == "sandbox_unavailable"
    assert "clone" not in box.calls


def test_a_stored_url_that_no_longer_validates_is_refused_before_docker(db, repo, started):
    scan_id, box = started
    db.execute(update(Repo).where(Repo.id == repo.id).values(url="https://evil.example/x/y"))
    db.commit()
    assert run_scan(db, box, repo.id, scan_id) == "failed"
    assert box.calls == ["cleanup"]
    assert state(db, repo).error_code == "internal_error"


def test_a_repo_deleted_while_queued_is_a_quiet_no_op(db, repo, started):
    scan_id, box = started
    db.delete(db.get(Repo, repo.id))
    db.commit()
    assert run_scan(db, box, repo.id, scan_id) == "stale"
    assert box.calls == ["cleanup"]


def test_persist_failure_is_an_internal_error_and_keeps_old_results(db, repo):
    first = claim_scan(db, repo.id)
    persist_scan(db, repo.id, first, ScanResult(files=[FileRow(path="old.py", sha256="b" * 64, size=1)]))
    second = claim_scan(db, repo.id)
    box = FakeSandbox(db, repo.id)
    box.result = ScanResult.model_construct(  # bypasses validation: the DB CHECK must still hold
        files=[FileRow.model_construct(path="p" * 2000, sha256="a" * 64, size=1, loc=None,
                                       language=None, is_binary=False)],
        deps=[], stats=[], commit_sha=None, default_branch=None, warnings=[], total_bytes=1,
    )
    assert run_scan(db, box, repo.id, second) == "failed"
    assert state(db, repo).error_code == "internal_error"
    assert list(db.scalars(select(File.path))) == ["old.py"]
    assert db.scalar(select(func.count()).select_from(File)) == 1


def test_failing_to_record_a_failure_does_not_raise_and_still_cleans_up(db, repo, started, monkeypatch):
    from app.services import scan_runner

    scan_id, box = started
    box.clone_exc = SandboxError(ErrorCode.TIMEOUT)

    def boom(*a, **k):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(scan_runner, "fail_scan", boom)
    assert run_scan(db, box, repo.id, scan_id) == "failed"
    assert box.calls[-1] == "cleanup"
