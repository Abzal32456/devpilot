"""repos.scanned_at: the time the STORED results were persisted. Only persist_scan sets it."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import update

from app.models import ErrorCode, Repo
from app.services import scans
from app.services.scans import FileRow, ScanResult, claim_scan, fail_scan, persist_scan

LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)


def result(*paths):
    return ScanResult(files=[FileRow(path=p, sha256="a" * 64, size=1) for p in paths], total_bytes=len(paths))


def scanned_at(db, repo):
    db.expire_all()
    value = db.get(Repo, repo.id).scanned_at
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


def test_a_new_repo_has_no_scanned_at(db, repo):
    assert scanned_at(db, repo) is None
    claim_scan(db, repo.id)
    assert scanned_at(db, repo) is None  # claiming/queueing is not a result


def test_persist_sets_it_and_stage_changes_do_not(db, repo):
    scan = claim_scan(db, repo.id)
    scans.advance_stage(db, repo.id, scan, scans.RepoStatus.CLONING)
    scans.heartbeat(db, repo.id, scan)
    assert scanned_at(db, repo) is None
    persist_scan(db, repo.id, scan, result("a.py"))
    assert scanned_at(db, repo) is not None


def test_a_failed_rescan_leaves_scanned_at_alone_and_a_successful_one_moves_it(db, repo):
    first = claim_scan(db, repo.id)
    persist_scan(db, repo.id, first, result("a.py", "b.py"))
    # pin it to a known past value so equality/inequality cannot be a clock-resolution accident
    db.execute(update(Repo).where(Repo.id == repo.id).values(scanned_at=LONG_AGO))
    db.commit()

    second = claim_scan(db, repo.id)
    fail_scan(db, repo.id, second, ErrorCode.TIMEOUT, "too slow")
    assert scanned_at(db, repo) == LONG_AGO  # failure: untouched
    assert db.get(Repo, repo.id).scan_finished_at is not None  # (scan_finished_at, unlike it, moves)

    third = claim_scan(db, repo.id)
    persist_scan(db, repo.id, third, result("a.py"))
    assert scanned_at(db, repo) > LONG_AGO + timedelta(days=365)


def test_a_superseded_persist_does_not_touch_it(db, repo):
    import pytest

    scan = claim_scan(db, repo.id)
    db.execute(update(Repo).where(Repo.id == repo.id).values(scan_id=uuid.uuid4()))
    db.commit()
    with pytest.raises(scans.StaleScan):
        persist_scan(db, repo.id, scan, result("x.py"))
    assert scanned_at(db, repo) is None
