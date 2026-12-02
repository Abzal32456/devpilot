"""Constraint-level tests for the scanner schema. Run on SQLite, so they only use portable features
(CHECK, UNIQUE, NOT NULL, FK + ON DELETE CASCADE with the PRAGMA enabled in conftest)."""

import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.dialects import sqlite
from sqlalchemy.exc import IntegrityError

from app.models import Dependency, ErrorCode, File, LanguageStat, Repo, RepoStatus, User


def _count(db, model, **where) -> int:
    stmt = select(func.count()).select_from(model)
    for col, value in where.items():
        stmt = stmt.where(getattr(model, col) == value)
    return db.scalar(stmt)


def _file(repo, scan_id, path="src/a.py", **kw) -> File:
    return File(repo_id=repo.id, scan_id=scan_id, path=path, sha256="0" * 64, size=1, **kw)


def test_repo_defaults(repo):
    assert repo.status == RepoStatus.QUEUED
    assert repo.warnings == []
    assert repo.scan_id is None and repo.error is None and repo.error_code is None


def test_repo_url_unique_per_owner(db, repo):
    db.add(Repo(owner_id=repo.owner_id, url=repo.url, gh_owner="octocat", gh_name="hello"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_repo_status_check(db, repo):
    repo.status = "exploded"
    with pytest.raises(IntegrityError):
        db.commit()


@pytest.mark.parametrize("code", list(ErrorCode))
def test_every_error_code_is_accepted(db, repo, code):
    repo.error_code = code.value
    db.commit()


def test_unknown_error_code_rejected(db, repo):
    repo.error_code = "weird"
    with pytest.raises(IntegrityError):
        db.commit()


def test_path_length_check_uses_portable_length(db, repo):
    scan = uuid.uuid4()
    db.add(_file(repo, scan, path="a" * 1024))  # exactly at the limit: ok
    db.commit()
    db.add(_file(repo, scan, path="b" * 1025))
    with pytest.raises(IntegrityError):
        db.commit()


def test_path_length_counts_characters_not_bytes(db, repo):
    db.add(_file(repo, uuid.uuid4(), path="ж" * 1024))  # 2048 bytes in UTF-8, 1024 characters
    db.commit()


def test_scan_id_is_required_on_children(db, repo):
    db.add(File(repo_id=repo.id, scan_id=None, path="x", sha256="0" * 64, size=1))
    with pytest.raises(IntegrityError):
        db.commit()


def test_same_path_in_a_new_scan_does_not_conflict(db, repo):
    """The regression the scan_id design exists for: a rescan re-inserts the same paths."""
    old, new = uuid.uuid4(), uuid.uuid4()
    db.add(_file(repo, old, path="src/a.py"))
    db.commit()
    db.add(_file(repo, new, path="src/a.py"))
    db.commit()
    assert _count(db, File, repo_id=repo.id) == 2


def test_duplicate_path_within_one_scan_is_rejected(db, repo):
    scan = uuid.uuid4()
    db.add(_file(repo, scan))
    db.commit()
    db.add(_file(repo, scan))
    with pytest.raises(IntegrityError):
        db.commit()


def test_rescan_replace_keeps_every_file(db, repo):
    """insert new scan with ON CONFLICT DO NOTHING, then delete the other scans: nothing is lost."""
    old, new = uuid.uuid4(), uuid.uuid4()
    paths = ["a.py", "b.py", "c.py"]
    db.add_all([_file(repo, old, path=p) for p in paths])
    db.commit()

    rows = [
        {"repo_id": repo.id, "scan_id": new, "path": p, "sha256": "1" * 64, "size": 2, "is_binary": False}
        for p in paths + ["d.py"]
    ]
    stmt = sqlite.insert(File).on_conflict_do_nothing(index_elements=["repo_id", "scan_id", "path"])
    db.execute(stmt, rows)
    db.execute(stmt, rows)  # a retried task inserting the same scan again is a no-op
    db.query(File).filter(File.repo_id == repo.id, File.scan_id != new).delete()
    db.commit()

    left = db.scalars(select(File).where(File.repo_id == repo.id).order_by(File.path)).all()
    assert [f.path for f in left] == paths + ["d.py"]
    assert {f.scan_id for f in left} == {new}


def test_dependency_unique_and_checks(db, repo):
    scan = uuid.uuid4()

    def dep(**kw):
        base = dict(
            repo_id=repo.id, scan_id=scan, ecosystem="npm", name="left-pad",
            dep_type="runtime", manifest_path="package.json",
        )
        return Dependency(**{**base, **kw})

    db.add(dep())
    db.commit()
    db.add(dep(scan_id=uuid.uuid4()))  # other scan: fine
    db.commit()
    db.add(dep(dep_type="dev"))  # other type: fine
    db.commit()

    db.add(dep())  # duplicate within the scan
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    db.add(dep(ecosystem="cargo", name="x"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    db.add(dep(dep_type="build", name="y"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_language_stats_pk_includes_scan(db, repo):
    old, new = uuid.uuid4(), uuid.uuid4()
    db.add_all(
        [
            LanguageStat(repo_id=repo.id, scan_id=old, language="Python", file_count=1, bytes=1, loc=1),
            LanguageStat(repo_id=repo.id, scan_id=new, language="Python", file_count=2, bytes=2, loc=2),
        ]
    )
    db.commit()
    db.add(LanguageStat(repo_id=repo.id, scan_id=new, language="Python", file_count=3, bytes=3, loc=3))
    with pytest.raises(IntegrityError):
        db.commit()


def test_deleting_a_repo_cascades_to_children(db, repo):
    scan = uuid.uuid4()
    db.add(_file(repo, scan))
    db.add(
        Dependency(
            repo_id=repo.id, scan_id=scan, ecosystem="go", name="x", dep_type="runtime",
            manifest_path="go.mod",
        )
    )
    db.add(LanguageStat(repo_id=repo.id, scan_id=scan, language="Go", file_count=1, bytes=1, loc=1))
    db.commit()

    db.query(Repo).filter(Repo.id == repo.id).delete()
    db.commit()
    for model in (File, Dependency, LanguageStat):
        assert _count(db, model) == 0


def test_deleting_a_user_cascades_to_repos_and_children(db, repo):
    db.add(_file(repo, uuid.uuid4()))
    db.commit()
    db.query(User).filter(User.id == repo.owner_id).delete()
    db.commit()
    assert _count(db, Repo) == 0 and _count(db, File) == 0
    assert db.scalar(select(func.count()).select_from(User)) == 0
