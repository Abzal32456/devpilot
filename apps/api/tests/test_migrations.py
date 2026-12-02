"""Integration: applies real migrations to the dev Postgres. Skipped when it is not reachable.

Every data-writing test runs inside a transaction that is rolled back, so the dev DB stays clean.
"""

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.models  # noqa: F401
from app.core.config import get_settings
from app.db.base import Base
from app.models import Dependency, File, LanguageStat, Repo, User

API_DIR = Path(__file__).resolve().parents[1]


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
def pg_engine():
    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_DIR / "migrations"))
    command.upgrade(cfg, "head")
    eng = create_engine(get_settings().database_url)
    yield eng
    eng.dispose()


@pytest.fixture
def pg(pg_engine) -> Iterator[Session]:
    """A session whose work is always rolled back."""
    conn = pg_engine.connect()
    trans = conn.begin()
    # A failed flush (expected in some tests) must only roll back to a savepoint, not our outer trans.
    session = Session(bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        trans.rollback()
        conn.close()


@pytest.fixture
def pg_repo(pg) -> Repo:
    user = User(github_id=uuid.uuid4().int % 10**12, login="it-user")
    pg.add(user)
    pg.flush()
    repo = Repo(owner_id=user.id, url="https://github.com/o/r", gh_owner="o", gh_name="r")
    pg.add(repo)
    pg.flush()
    return repo


def test_upgrade_head_creates_schema(pg_engine):
    names = set(inspect(pg_engine).get_table_names())
    assert {"users", "repos", "files", "dependencies", "language_stats"} <= names
    with pg_engine.connect() as conn:
        ext = conn.execute(text("SELECT extname FROM pg_extension WHERE extname='vector'"))
        assert ext.scalar() == "vector"


def test_models_match_migrations(pg_engine):
    """No drift: autogenerate against the migrated DB must find nothing to do."""
    with pg_engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"compare_type": True})
        assert compare_metadata(ctx, Base.metadata) == []


def test_postgres_length_check_counts_characters(pg, pg_repo):
    scan = uuid.uuid4()
    pg.add(File(repo_id=pg_repo.id, scan_id=scan, path="ж" * 1024, sha256="0" * 64, size=1))
    pg.flush()  # 1024 chars (2048 bytes) is fine
    with pytest.raises(IntegrityError):
        pg.add(File(repo_id=pg_repo.id, scan_id=scan, path="ж" * 1025, sha256="0" * 64, size=1))
        pg.flush()


def test_rescan_replace_with_real_on_conflict(pg, pg_repo):
    """The exact statements the scan task will run, on the real dialect."""
    old, new = uuid.uuid4(), uuid.uuid4()
    paths = ["a.py", "b.py", "c.py"]
    pg.add_all(
        File(repo_id=pg_repo.id, scan_id=old, path=p, sha256="0" * 64, size=1) for p in paths
    )
    pg.add(
        Dependency(repo_id=pg_repo.id, scan_id=old, ecosystem="npm", name="x",
                   dep_type="runtime", manifest_path="package.json")
    )
    pg.add(LanguageStat(repo_id=pg_repo.id, scan_id=old, language="Python", file_count=3, bytes=3, loc=3))
    pg.flush()

    file_rows = [
        {"repo_id": pg_repo.id, "scan_id": new, "path": p, "sha256": "1" * 64, "size": 2, "is_binary": False}
        for p in paths + ["d.py"]
    ]
    dep_rows = [
        {"repo_id": pg_repo.id, "scan_id": new, "ecosystem": "npm", "name": "x",
         "dep_type": "runtime", "manifest_path": "package.json", "version_spec": "^1"}
    ]
    stat_row = {"repo_id": pg_repo.id, "scan_id": new, "language": "Python", "file_count": 4, "bytes": 8, "loc": 8}

    ins_files = postgresql.insert(File).on_conflict_do_nothing(index_elements=["repo_id", "scan_id", "path"])
    ins_deps = postgresql.insert(Dependency).on_conflict_do_nothing(
        constraint="uq_dependencies_repo_id"
    )
    ins_stats = postgresql.insert(LanguageStat)
    ins_stats = ins_stats.on_conflict_do_update(
        index_elements=["repo_id", "scan_id", "language"],
        set_={"file_count": ins_stats.excluded.file_count, "bytes": ins_stats.excluded.bytes,
              "loc": ins_stats.excluded.loc},
    )

    for _ in range(2):  # second pass = a retried task: must be idempotent
        pg.execute(ins_files, file_rows)
        pg.execute(ins_deps, dep_rows)
        pg.execute(ins_stats, [stat_row])

    for model in (File, Dependency, LanguageStat):
        pg.query(model).filter(model.repo_id == pg_repo.id, model.scan_id != new).delete()

    files = pg.scalars(select(File).where(File.repo_id == pg_repo.id).order_by(File.path)).all()
    assert [f.path for f in files] == paths + ["d.py"]
    assert {f.scan_id for f in files} == {new}
    assert pg.scalar(select(func.count()).select_from(Dependency)) >= 1
    stat = pg.scalars(select(LanguageStat).where(LanguageStat.repo_id == pg_repo.id)).one()
    assert (stat.scan_id, stat.file_count) == (new, 4)


def _scan_result(paths, sha):
    from app.services.scans import DepRow, FileRow, LangRow, ScanResult

    return ScanResult(
        files=[FileRow(path=p, sha256=sha * 64, size=5, loc=1, language="Python") for p in paths],
        deps=[DepRow(ecosystem="pypi", name="requests", dep_type="runtime", manifest_path="r.txt")],
        stats=[LangRow(language="Python", file_count=len(paths), bytes=5 * len(paths), loc=len(paths))],
        commit_sha="d" * 40,
        total_bytes=5 * len(paths),
    )


def test_scan_lifecycle_on_postgres(pg, pg_repo):
    """claim -> stages -> persist -> rescan -> persist, with the real FOR UPDATE / ON CONFLICT."""
    from app.models import RepoStatus
    from app.services.scans import StaleScan, advance_stage, claim_scan, persist_scan

    first = claim_scan(pg, pg_repo.id)
    assert first is not None  # first scan of a brand-new repo is claimable
    advance_stage(pg, pg_repo.id, first, RepoStatus.CLONING)
    advance_stage(pg, pg_repo.id, first, RepoStatus.ANALYZING)
    persist_scan(pg, pg_repo.id, first, _scan_result(["a.py", "b.py", "c.py"], "1"))
    persist_scan(pg, pg_repo.id, first, _scan_result(["a.py", "b.py", "c.py"], "1"))  # retry

    second = claim_scan(pg, pg_repo.id)
    assert second is not None and second != first
    persist_scan(pg, pg_repo.id, second, _scan_result(["b.py", "c.py", "d.py"], "2"))

    rows = pg.scalars(select(File).where(File.repo_id == pg_repo.id).order_by(File.path)).all()
    assert [f.path for f in rows] == ["b.py", "c.py", "d.py"]
    assert {f.scan_id for f in rows} == {second}
    repo = pg.get(Repo, pg_repo.id, populate_existing=True)
    assert (repo.status, repo.file_count, repo.scan_id) == ("done", 3, second)

    with pytest.raises(StaleScan):  # the first scan no longer owns the repo
        persist_scan(pg, pg_repo.id, first, _scan_result(["zzz.py"], "3"))
    assert pg.scalar(select(func.count()).select_from(File).where(File.path == "zzz.py")) == 0


def test_cascade_delete_on_postgres(pg, pg_repo):
    scan = uuid.uuid4()
    pg.add(File(repo_id=pg_repo.id, scan_id=scan, path="x", sha256="0" * 64, size=1))
    pg.add(LanguageStat(repo_id=pg_repo.id, scan_id=scan, language="Go", file_count=1, bytes=1, loc=1))
    pg.flush()
    pg.query(User).filter(User.id == pg_repo.owner_id).delete()

    def count(model, column) -> int:
        return pg.scalar(select(func.count()).select_from(model).where(column == pg_repo.id))

    assert count(Repo, Repo.id) == 0
    assert count(File, File.repo_id) == 0
    assert count(LanguageStat, LanguageStat.repo_id) == 0


def test_db_clock_skew_cannot_hijack_a_live_scan_on_postgres(pg, pg_repo, monkeypatch):
    """Real clock_timestamp(): a host clock +10 / -10 min changes nothing about who is alive."""
    import time
    from datetime import datetime, timedelta

    from sqlalchemy import update

    from app.models import RepoStatus
    from app.services import scans

    real_time, real_datetime = time.time, datetime
    skew = {"d": timedelta(0)}

    class Skewed(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime.now(tz) + skew["d"]

    monkeypatch.setattr(scans, "datetime", Skewed, raising=False)
    monkeypatch.setattr(time, "time", lambda: real_time() + skew["d"].total_seconds())

    first = scans.claim_scan(pg, pg_repo.id)
    scans.advance_stage(pg, pg_repo.id, first, RepoStatus.ANALYZING)
    for minutes in (+10, -10):
        skew["d"] = timedelta(minutes=minutes)
        assert scans.claim_scan(pg, pg_repo.id) is None, f"host clock {minutes:+d} min"
        assert scans.heartbeat(pg, pg_repo.id, first) is True

    # and a really dead scan is still taken over, whatever this host's clock says
    pg.execute(
        update(Repo)
        .where(Repo.id == pg_repo.id)
        .values(scan_heartbeat_at=scans._db_ago(pg, scans.RUNNING_STALE_AFTER + timedelta(minutes=1)))
    )
    assert scans.claim_scan(pg, pg_repo.id) not in (None, first)
