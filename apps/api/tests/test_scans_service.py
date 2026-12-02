"""Scan lifecycle (claim -> stage -> persist/fail) on SQLite. Real-dialect ON CONFLICT is covered
in test_migrations.py against Postgres."""

import ast
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update

from app.models import Dependency, ErrorCode, File, LanguageStat, Repo, RepoStatus
from app.services import scans
from app.services.scans import (
    QUEUED_STALE_AFTER,
    RUNNING_STALE_AFTER,
    DepRow,
    FileRow,
    LangRow,
    ScanResult,
    StaleScan,
    advance_stage,
    claim_scan,
    fail_scan,
    heartbeat,
    persist_scan,
)

MIN = timedelta(minutes=1)


def age(db, repo, delta: timedelta, *, heartbeat_only: bool = False) -> None:
    """Make the scan look `delta` old, on the DATABASE clock (the one the service judges by)."""
    stamp = scans._db_ago(db, delta)
    values = {"scan_heartbeat_at": stamp}
    if not heartbeat_only:
        values["scan_started_at"] = stamp
    db.execute(update(Repo).where(Repo.id == repo.id).values(**values))
    db.commit()


def dead_scan_then_new_claim(db, repo):
    """A queued scan nobody picked up for longer than the queue TTL, then a takeover by a new POST."""
    old = claim_scan(db, repo.id)
    age(db, repo, QUEUED_STALE_AFTER + MIN)
    new = claim_scan(db, repo.id)
    assert old is not None and new is not None
    return old, new


def result(paths, *, deps=(("left-pad", "runtime"),), langs=(("Python", 1),), sha="a") -> ScanResult:
    return ScanResult(
        files=[FileRow(path=p, sha256=sha * 64, size=10, loc=2, language="Python") for p in paths],
        deps=[
            DepRow(ecosystem="npm", name=n, version_spec="^1", dep_type=t, manifest_path="package.json")
            for n, t in deps
        ],
        stats=[LangRow(language=lang, file_count=c, bytes=10 * c, loc=2 * c) for lang, c in langs],
        commit_sha="c" * 40,
        default_branch="main",
        warnings=["w1"],
        total_bytes=10 * len(paths),
    )


def count(db, model, **where) -> int:
    stmt = select(func.count()).select_from(model)
    for col, value in where.items():
        stmt = stmt.where(getattr(model, col) == value)
    return db.scalar(stmt)


def paths_of(db, repo) -> list[str]:
    return list(db.scalars(select(File.path).where(File.repo_id == repo.id).order_by(File.path)))


def reload(db, repo) -> Repo:
    db.expire_all()
    return db.get(Repo, repo.id)


# --- claim -----------------------------------------------------------------------------------


def test_first_scan_of_a_new_repo_can_be_claimed(db, repo):
    assert repo.scan_id is None and repo.status == RepoStatus.QUEUED
    scan_id = claim_scan(db, repo.id)
    assert scan_id is not None
    r = reload(db, repo)
    assert (r.scan_id, r.status, r.scan_started_at is not None) == (scan_id, "queued", True)


def test_claim_is_refused_while_a_fresh_scan_is_in_flight(db, repo):
    first = claim_scan(db, repo.id)
    assert claim_scan(db, repo.id) is None  # -> API answers 409
    assert reload(db, repo).scan_id == first


def test_queued_scan_in_a_clogged_queue_is_not_stolen(db, repo):
    """The reported defect: a long wait in the queue must not make a live scan claimable."""
    first = claim_scan(db, repo.id)
    age(db, repo, QUEUED_STALE_AFTER - 5 * MIN)  # waiting ~55 min
    assert claim_scan(db, repo.id) is None
    assert reload(db, repo).scan_id == first


def test_queued_scan_past_the_queue_ttl_is_dead_and_claimable(db, repo):
    first = claim_scan(db, repo.id)
    age(db, repo, QUEUED_STALE_AFTER + MIN)
    second = claim_scan(db, repo.id)
    assert second is not None and second != first


def test_running_scan_with_a_fresh_heartbeat_is_never_stolen_however_old(db, repo):
    first = claim_scan(db, repo.id)
    age(db, repo, timedelta(hours=3))  # started 3 h ago
    advance_stage(db, repo.id, first, RepoStatus.CLONING)  # but it is beating
    assert claim_scan(db, repo.id) is None
    assert reload(db, repo).scan_id == first


@pytest.mark.parametrize("stage", [RepoStatus.CLONING, RepoStatus.ANALYZING])
def test_running_scan_with_a_stale_heartbeat_is_dead_and_claimable(db, repo, stage):
    first = claim_scan(db, repo.id)
    advance_stage(db, repo.id, first, stage)
    age(db, repo, RUNNING_STALE_AFTER + MIN, heartbeat_only=True)
    second = claim_scan(db, repo.id)
    assert second is not None and second != first
    # the dead scan, if its worker wakes up later, is shut out everywhere
    assert heartbeat(db, repo.id, first) is False
    with pytest.raises(StaleScan):
        advance_stage(db, repo.id, first, RepoStatus.ANALYZING)
    with pytest.raises(StaleScan):
        persist_scan(db, repo.id, first, result(["x.py"]))


def test_advance_stage_beats(db, repo):
    first = claim_scan(db, repo.id)
    age(db, repo, 10 * MIN)
    before = reload(db, repo).scan_heartbeat_at
    advance_stage(db, repo.id, first, RepoStatus.CLONING)
    assert reload(db, repo).scan_heartbeat_at > before


def test_heartbeat_keeps_a_scan_alive(db, repo):
    first = claim_scan(db, repo.id)
    advance_stage(db, repo.id, first, RepoStatus.ANALYZING)
    age(db, repo, RUNNING_STALE_AFTER + MIN, heartbeat_only=True)
    assert heartbeat(db, repo.id, first) is True  # worker is alive after all
    assert claim_scan(db, repo.id) is None


def test_heartbeat_by_a_superseded_scan_returns_false_and_changes_nothing(db, repo):
    old, new = dead_scan_then_new_claim(db, repo)
    before = reload(db, repo).scan_heartbeat_at
    assert heartbeat(db, repo.id, old) is False
    assert reload(db, repo).scan_heartbeat_at == before
    assert reload(db, repo).scan_id == new


@pytest.mark.parametrize("status", [RepoStatus.DONE, RepoStatus.ERROR])
def test_claim_allowed_after_a_finished_scan(db, repo, status):
    first = claim_scan(db, repo.id)
    repo = reload(db, repo)
    repo.status = status.value
    db.commit()
    second = claim_scan(db, repo.id)
    assert second is not None and second != first


def test_claim_clears_previous_error(db, repo):
    first = claim_scan(db, repo.id)
    fail_scan(db, repo.id, first, ErrorCode.TIMEOUT, "too slow")
    claim_scan(db, repo.id)
    r = reload(db, repo)
    assert (r.status, r.error, r.error_code) == ("queued", None, None)


# --- the DB clock is the only clock ---------------------------------------------------------


@pytest.fixture
def host_clock(monkeypatch):
    """Lets a test move THIS host's clock: datetime.now()/utcnow() as seen by the scans module and
    time.time(). `set(minutes)` can be called repeatedly to model API and worker hosts that disagree."""
    real_datetime, real_time = datetime, time.time
    state = {"skew": timedelta(0)}

    class SkewedDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime.now(tz) + state["skew"]

        @classmethod
        def utcnow(cls):
            return real_datetime.utcnow() + state["skew"]

    # raising=False: once the module has no `datetime` name this is a no-op, which is the point
    monkeypatch.setattr(scans, "datetime", SkewedDatetime, raising=False)
    monkeypatch.setattr(time, "time", lambda: real_time() + state["skew"].total_seconds())

    def set_skew(minutes: int) -> None:
        state["skew"] = timedelta(minutes=minutes)

    return set_skew


@pytest.mark.parametrize(
    ("heartbeat_host", "claim_host"),
    [(0, +10), (0, -10), (-10, 0), (+10, 0), (-10, +10)],
    ids=["claimer+10", "claimer-10", "worker-10", "worker+10", "worker-10/claimer+10"],
)
def test_host_clock_skew_does_not_make_a_live_scan_claimable(
    db, repo, host_clock, heartbeat_host, claim_host
):
    """Worker and API disagree by up to 20 minutes about the time. The scan IS beating, so no
    takeover: all timestamps are from the database clock, the hosts' clocks are irrelevant."""
    host_clock(heartbeat_host)
    first = claim_scan(db, repo.id)
    advance_stage(db, repo.id, first, RepoStatus.ANALYZING)
    assert heartbeat(db, repo.id, first) is True

    host_clock(claim_host)
    assert claim_scan(db, repo.id) is None
    assert reload(db, repo).scan_id == first


@pytest.mark.parametrize("claim_host", [+10, -10])
def test_host_clock_skew_does_not_keep_a_dead_scan_alive(db, repo, host_clock, claim_host):
    first = claim_scan(db, repo.id)
    advance_stage(db, repo.id, first, RepoStatus.ANALYZING)
    age(db, repo, RUNNING_STALE_AFTER + MIN, heartbeat_only=True)
    host_clock(claim_host)
    assert claim_scan(db, repo.id) not in (None, first)


def test_scans_module_never_reads_a_python_clock():
    """Structural guard behind the tests above: no datetime.now()/time.time() in scans.py at all."""
    tree = ast.parse(Path(scans.__file__).read_text(encoding="utf-8"))
    clock_calls = {"now", "utcnow", "today", "time", "monotonic", "time_ns", "perf_counter"}
    offenders = [
        f"line {n.lineno}: {ast.unparse(n.func)}"
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr in clock_calls
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id in {"datetime", "date", "time"}
    ]
    imports_time = any(
        isinstance(n, ast.Import) and any(a.name == "time" for a in n.names) for n in ast.walk(tree)
    )
    assert not offenders and not imports_time, offenders


# --- stage / fail ----------------------------------------------------------------------------


def test_advance_stage_moves_the_owned_scan(db, repo):
    scan_id = claim_scan(db, repo.id)
    advance_stage(db, repo.id, scan_id, RepoStatus.CLONING)
    assert reload(db, repo).status == "cloning"
    advance_stage(db, repo.id, scan_id, RepoStatus.ANALYZING)
    assert reload(db, repo).status == "analyzing"


def test_advance_stage_by_a_superseded_scan_raises_and_changes_nothing(db, repo):
    old, new = dead_scan_then_new_claim(db, repo)
    with pytest.raises(StaleScan):
        advance_stage(db, repo.id, old, RepoStatus.CLONING)
    r = reload(db, repo)
    assert (r.scan_id, r.status) == (new, "queued")


def test_fail_scan_records_error_and_keeps_previous_results(db, repo):
    first = claim_scan(db, repo.id)
    persist_scan(db, repo.id, first, result(["a.py", "b.py"]))
    second = claim_scan(db, repo.id)

    assert fail_scan(db, repo.id, second, ErrorCode.TOO_LARGE, "Repository is too large.") is True
    r = reload(db, repo)
    assert (r.status, r.error_code, r.error) == ("error", "too_large", "Repository is too large.")
    assert r.scan_finished_at is not None
    assert paths_of(db, repo) == ["a.py", "b.py"]  # last good results are still served


def test_fail_scan_by_a_superseded_scan_is_ignored(db, repo):
    old, new = dead_scan_then_new_claim(db, repo)
    assert fail_scan(db, repo.id, old, ErrorCode.TIMEOUT, "late failure") is False
    r = reload(db, repo)
    assert (r.scan_id, r.status, r.error) == (new, "queued", None)


# --- persist ---------------------------------------------------------------------------------


def test_first_scan_flow_end_to_end_never_hits_stale_guard(db, repo):
    scan_id = claim_scan(db, repo.id)
    advance_stage(db, repo.id, scan_id, RepoStatus.CLONING)
    advance_stage(db, repo.id, scan_id, RepoStatus.ANALYZING)
    persist_scan(db, repo.id, scan_id, result(["src/a.py", "src/b.py"]))

    r = reload(db, repo)
    assert (r.status, r.file_count, r.total_bytes) == ("done", 2, 20)
    assert (r.commit_sha, r.default_branch, r.warnings) == ("c" * 40, "main", ["w1"])
    assert r.scan_finished_at is not None and r.error is None
    assert paths_of(db, repo) == ["src/a.py", "src/b.py"]
    assert count(db, Dependency, repo_id=repo.id) == 1
    assert count(db, LanguageStat, repo_id=repo.id) == 1


def test_rescan_replaces_everything_and_loses_nothing(db, repo):
    first = claim_scan(db, repo.id)
    persist_scan(
        db, repo.id, first,
        result(["a.py", "b.py", "c.py"], deps=[("old-dep", "runtime"), ("keep", "dev")],
               langs=[("Python", 3), ("Go", 1)]),
    )
    second = claim_scan(db, repo.id)
    persist_scan(
        db, repo.id, second,
        result(["b.py", "c.py", "d.py"], deps=[("keep", "dev"), ("new-dep", "runtime")],
               langs=[("Python", 3)], sha="b"),
    )

    assert paths_of(db, repo) == ["b.py", "c.py", "d.py"]  # b, c survived the rescan
    rows = db.scalars(select(File).where(File.repo_id == repo.id)).all()
    assert {f.scan_id for f in rows} == {second} and {f.sha256 for f in rows} == {"b" * 64}
    assert {(d.name, d.dep_type) for d in db.scalars(select(Dependency))} == {
        ("keep", "dev"), ("new-dep", "runtime"),
    }
    assert [s.language for s in db.scalars(select(LanguageStat))] == ["Python"]  # Go is gone
    assert reload(db, repo).file_count == 3


def test_persist_by_a_superseded_scan_writes_nothing(db, repo):
    old, new = dead_scan_then_new_claim(db, repo)
    with pytest.raises(StaleScan):
        persist_scan(db, repo.id, old, result(["x.py"]))
    assert count(db, File) == 0 and count(db, Dependency) == 0
    r = reload(db, repo)
    assert (r.scan_id, r.status) == (new, "queued")


def test_persist_is_idempotent_for_a_retried_task(db, repo):
    scan_id = claim_scan(db, repo.id)
    res = result(["a.py", "b.py"])
    persist_scan(db, repo.id, scan_id, res)
    persist_scan(db, repo.id, scan_id, res)
    assert paths_of(db, repo) == ["a.py", "b.py"]
    assert count(db, Dependency) == 1 and count(db, LanguageStat) == 1


def test_finalize_rowcount_mismatch_fails_loudly_and_rolls_back(db, repo, monkeypatch):
    """If the guard were ever bypassed, the final UPDATE matches 0 rows: raise, never mark 'done'."""
    old_scan = claim_scan(db, repo.id)
    persist_scan(db, repo.id, old_scan, result(["old.py"]))
    owner = claim_scan(db, repo.id)  # somebody else owns the repo now
    intruder = uuid.uuid4()

    # Simulate a broken invariant: the guard wrongly lets the intruder through.
    monkeypatch.setattr(scans, "_lock_current_scan_id", lambda _db, _repo_id: intruder)
    with pytest.raises(RuntimeError, match=r"expected 1 row, got 0"):
        persist_scan(db, repo.id, intruder, result(["evil.py"]))

    assert paths_of(db, repo) == ["old.py"]  # nothing of the intruder's insert survived
    assert count(db, File, scan_id=intruder) == 0
    r = reload(db, repo)
    assert (r.scan_id, r.status) == (owner, "queued")  # not marked done


def test_failed_persist_rolls_back_and_keeps_previous_results(db, repo):
    first = claim_scan(db, repo.id)
    persist_scan(db, repo.id, first, result(["good.py"]))
    second = claim_scan(db, repo.id)

    bad = result(["new.py"])
    # model_construct skips validation: a row the DB's CHECK constraint must still reject.
    bad.files.append(FileRow.model_construct(path="p" * 1025, sha256="a" * 64, size=1, loc=None,
                                             language=None, is_binary=False))
    with pytest.raises(Exception, match="path_len|CHECK"):
        persist_scan(db, repo.id, second, bad)

    assert paths_of(db, repo) == ["good.py"]
    r = reload(db, repo)
    assert (r.scan_id, r.status) == (second, "queued")


def test_duplicate_language_rows_are_collapsed(db, repo):
    scan_id = claim_scan(db, repo.id)
    persist_scan(db, repo.id, scan_id, result(["a.py"], langs=[("Python", 1), ("Python", 5)]))
    stat = db.scalars(select(LanguageStat)).one()
    assert stat.file_count == 5  # last one wins; one row, so Postgres' ON CONFLICT is safe


def test_large_result_is_written_in_chunks(db, repo):
    scan_id = claim_scan(db, repo.id)
    n = scans.CHUNK * 2 + 500
    persist_scan(db, repo.id, scan_id, result([f"dir/f{i}.py" for i in range(n)]))
    assert count(db, File, repo_id=repo.id) == n
    assert reload(db, repo).file_count == n


# --- untrusted input validation --------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["a\x00b.py", "bad\ud800.py", "p" * 1025],
    ids=["nul", "lone-surrogate", "too-long"],
)
def test_file_row_rejects_unstorable_paths(path):
    with pytest.raises(ValidationError):
        FileRow(path=path, sha256="a" * 64, size=1)


def test_file_row_rejects_bad_sha_and_negative_size():
    with pytest.raises(ValidationError):
        FileRow(path="a", sha256="xyz", size=1)
    with pytest.raises(ValidationError):
        FileRow(path="a", sha256="a" * 64, size=-1)


def test_dep_row_rejects_unknown_ecosystem_and_type():
    with pytest.raises(ValidationError):
        DepRow(ecosystem="cargo", name="x", dep_type="runtime", manifest_path="m")
    with pytest.raises(ValidationError):
        DepRow(ecosystem="npm", name="x", dep_type="build", manifest_path="m")


def test_valid_unicode_paths_pass():
    assert FileRow(path="docs/Привет 世界.md", sha256="a" * 64, size=1).path.endswith(".md")
