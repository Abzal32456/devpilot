"""Migrations 0004 (files.path COLLATE "C") and 0005 (repos.scanned_at) on REAL Postgres.

Each test gets its own throw-away database migrated by the real Alembic CLI (a subprocess, because
alembic's env.py reads DATABASE_URL once), so up/down/up sequences cannot disturb the dev database.
Skipped when Postgres is not reachable (the integration banner says so).
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import ErrorCode, Repo, User
from app.services.scans import FileRow, ScanResult, claim_scan, fail_scan, persist_scan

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


def alembic(url: str, *args: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=API_DIR, capture_output=True, text=True,
        env={**os.environ, "DATABASE_URL": url}, timeout=180,
    )
    assert proc.returncode == 0, f"alembic {' '.join(args)} failed:\n{proc.stderr[-1500:]}"


@pytest.fixture
def temp_db():
    name = f"devpilot_mig_{uuid.uuid4().hex[:10]}"
    admin = create_engine(
        make_url(get_settings().database_url).set(database="postgres"), isolation_level="AUTOCOMMIT"
    )
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(get_settings().database_url).set(database=name).render_as_string(False)
    engine = create_engine(url)
    yield url, engine
    engine.dispose()
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


INDEX_COLLATIONS = text("""
    SELECT i.relname AS idx, a.attname AS col, coalesce(c.collname, '-') AS coll
    FROM pg_index x
    JOIN pg_class i ON i.oid = x.indexrelid
    JOIN pg_class t ON t.oid = x.indrelid
    CROSS JOIN LATERAL unnest(x.indkey::int2[], x.indcollation::oid[]) AS k(attnum, coll_oid)
    JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum
    LEFT JOIN pg_collation c ON c.oid = k.coll_oid
    WHERE t.relname = 'files'
""")
COLUMN_COLLATION = text("""
    SELECT coalesce(c.collname, '-') FROM pg_attribute a
    LEFT JOIN pg_collation c ON c.oid = a.attcollation
    WHERE a.attrelid = 'files'::regclass AND a.attname = 'path'
""")


def index_collations(engine) -> dict[tuple[str, str], str]:
    with engine.connect() as conn:
        return {(r.idx, r.col): r.coll for r in conn.execute(INDEX_COLLATIONS)}


def path_collation(engine) -> str:
    with engine.connect() as conn:
        return conn.scalar(COLUMN_COLLATION)


def seed_0003(engine):
    """A done repo with files and an errored repo, in the schema as of 0003."""
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users(id, github_id, login) VALUES (:i, 1, 'u')"),
                     {"i": uuid.UUID(int=1)})
        for rid, status, fin in ((2, "done", "2026-01-02 03:04:05+00"), (3, "error", "2026-02-03 04:05:06+00")):
            conn.execute(text(
                "INSERT INTO repos(id, owner_id, url, gh_owner, gh_name, status, scan_id, scan_finished_at)"
                " VALUES (:i, :o, :u, 'o', :n, :s, :sc, :f)"),
                {"i": uuid.UUID(int=rid), "o": uuid.UUID(int=1), "u": f"https://github.com/o/r{rid}",
                 "n": f"r{rid}", "s": status, "sc": uuid.UUID(int=10 + rid), "f": fin})
        for p in ("b.py", "A.py", "a.py", "é.py"):
            conn.execute(text(
                "INSERT INTO files(repo_id, scan_id, path, sha256, size) VALUES (:r, :s, :p, :h, 1)"),
                {"r": uuid.UUID(int=2), "s": uuid.UUID(int=12), "p": p, "h": "0" * 64})


def test_0004_and_0005_on_a_database_with_data(temp_db):
    url, engine = temp_db
    alembic(url, "upgrade", "0003")
    seed_0003(engine)
    assert path_collation(engine) == "default"  # the database default (en_US.utf8 here)

    alembic(url, "upgrade", "head")

    assert path_collation(engine) == "C"
    got = index_collations(engine)
    assert got[("ix_files_repo_id_path", "path")] == "C"
    assert got[("uq_files_repo_id", "path")] == "C"
    assert got[("ix_files_repo_id_language_path", "path")] == "C"
    assert got[("ix_files_repo_id_language_path", "language")] != "C"  # untouched
    assert set(got) >= {("ix_files_repo_id_path", "path"), ("uq_files_repo_id", "path"),
                        ("ix_files_repo_id_language_path", "path")}

    with engine.connect() as conn:
        paths = [r[0] for r in conn.execute(text("SELECT path FROM files ORDER BY path"))]
        assert paths == ["A.py", "a.py", "b.py", "é.py"]  # rows survived; bytewise order
        scanned = dict(conn.execute(text("SELECT gh_name, scanned_at FROM repos")).all())
        finished = dict(conn.execute(text("SELECT gh_name, scan_finished_at FROM repos")).all())
    assert scanned["r2"] == finished["r2"] and scanned["r2"] is not None  # backfilled: done
    assert scanned["r3"] is None  # errored: unknown


def test_downgrade_to_0003_and_upgrade_head_again(temp_db):
    url, engine = temp_db
    alembic(url, "upgrade", "head")
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users(id, github_id, login) VALUES (:i, 1, 'u')"), {"i": uuid.UUID(int=1)})
        conn.execute(text(
            "INSERT INTO repos(id, owner_id, url, gh_owner, gh_name) VALUES (:i, :o, 'https://github.com/o/r', 'o', 'r')"),
            {"i": uuid.UUID(int=2), "o": uuid.UUID(int=1)})
        conn.execute(text("INSERT INTO files(repo_id, scan_id, path, sha256, size) VALUES (:r, :s, 'x', :h, 1)"),
                     {"r": uuid.UUID(int=2), "s": uuid.UUID(int=3), "h": "0" * 64})

    alembic(url, "downgrade", "0004")  # 0005 down
    with engine.connect() as conn:
        assert not conn.scalar(text(
            "SELECT count(*) FROM information_schema.columns WHERE table_name='repos' AND column_name='scanned_at'"))
    assert path_collation(engine) == "C"

    alembic(url, "downgrade", "0003")  # 0004 down
    assert path_collation(engine) == "default"
    assert index_collations(engine)[("ix_files_repo_id_path", "path")] == "default"
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM files")) == 1  # data survived both downgrades

    alembic(url, "upgrade", "head")
    assert path_collation(engine) == "C"
    assert index_collations(engine)[("uq_files_repo_id", "path")] == "C"


def test_models_and_migrations_agree_after_0004_0005(temp_db):
    """`alembic check`: autogenerate finds no difference between the models and the migrated DB."""
    url, _ = temp_db
    alembic(url, "upgrade", "head")
    alembic(url, "check")


# --- behaviour on real Postgres after the migration ------------------------------------------------

TRICKY = ["A.py", "a.py", "a b.py", "a%b.py", "a-b.py", "a.b", "a/b.py", "a_b.py", "é.py", "e.py",
          "z.py", "Z.py", "_x", "-x", ".x", "😀.py", "日本語/ファイル.py", "ä.py"]


def test_persist_rescan_and_conflicts_with_unicode_and_case(temp_db):
    url, engine = temp_db
    alembic(url, "upgrade", "head")
    with Session(engine) as db:
        user = User(github_id=1, login="u")
        db.add(user)
        db.flush()
        repo = Repo(owner_id=user.id, url="https://github.com/o/r", gh_owner="o", gh_name="r")
        db.add(repo)
        db.commit()
        repo_id = repo.id

        first = claim_scan(db, repo_id)
        rows = [FileRow(path=p, sha256="a" * 64, size=1) for p in TRICKY]
        persist_scan(db, repo_id, first, ScanResult(files=rows, total_bytes=len(rows)))
        persist_scan(db, repo_id, first, ScanResult(files=rows, total_bytes=len(rows)))  # retried task
        stored = [r[0] for r in db.execute(text("SELECT path FROM files WHERE repo_id=:r ORDER BY path"), {"r": repo_id})]
        assert len(stored) == len(TRICKY)  # 'A.py' and 'a.py' are two files; the retry duplicated nothing
        assert stored == sorted(TRICKY, key=lambda p: p.encode("utf-8"))  # SQL order == bytewise order
        first_scanned = db.scalar(text("SELECT scanned_at FROM repos WHERE id=:r"), {"r": repo_id})
        assert first_scanned is not None

        # failed rescan: results and scanned_at stay exactly as they were
        second = claim_scan(db, repo_id)
        fail_scan(db, repo_id, second, ErrorCode.TIMEOUT, "slow")
        assert db.scalar(text("SELECT scanned_at FROM repos WHERE id=:r"), {"r": repo_id}) == first_scanned
        assert db.scalar(text("SELECT count(*) FROM files WHERE repo_id=:r"), {"r": repo_id}) == len(TRICKY)

        # successful rescan with FEWER files replaces the old ones; scanned_at moves forward
        third = claim_scan(db, repo_id)
        fewer = [FileRow(path=p, sha256="b" * 64, size=2) for p in ("A.py", "é.py")]
        persist_scan(db, repo_id, third, ScanResult(files=fewer, total_bytes=4))
        left = [r[0] for r in db.execute(text("SELECT path FROM files WHERE repo_id=:r ORDER BY path"), {"r": repo_id})]
        assert left == ["A.py", "é.py"]
        assert db.scalar(text("SELECT scanned_at FROM repos WHERE id=:r"), {"r": repo_id}) > first_scanned


def test_explain_uses_the_index_without_a_sort_after_the_real_migration(temp_db):
    url, engine = temp_db
    alembic(url, "upgrade", "head")
    repo, scan = uuid.UUID(int=2), uuid.UUID(int=3)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users(id, github_id, login) VALUES (:i, 1, 'u')"), {"i": uuid.UUID(int=1)})
        conn.execute(text("INSERT INTO repos(id, owner_id, url, gh_owner, gh_name) VALUES (:i, :o, 'https://github.com/o/r', 'o', 'r')"),
                     {"i": repo, "o": uuid.UUID(int=1)})
        conn.execute(text(
            "INSERT INTO files(repo_id, scan_id, path, sha256, size) "
            "SELECT :r, :s, 'src/dir' || (i % 300) || '/file' || i || '.py', repeat('0', 64), 10 "
            "FROM generate_series(1, 60000) i"), {"r": repo, "s": scan})
        conn.execute(text("ANALYZE files"))

    queries = {
        "order by": "SELECT path, size, is_binary FROM files WHERE repo_id = :r ORDER BY path LIMIT 101",
        "keyset": "SELECT path, size, is_binary FROM files WHERE repo_id = :r AND path > 'src/dir100/file1000.py' ORDER BY path LIMIT 101",
        "offset": "SELECT path, size, is_binary FROM files WHERE repo_id = :r ORDER BY path LIMIT 101 OFFSET 5000",
    }
    with engine.connect() as conn:
        for name, sql in queries.items():
            plan = "\n".join(r[0] for r in conn.execute(text("EXPLAIN " + sql), {"r": repo}))
            assert "Index Scan using ix_files_repo_id_path" in plan, f"{name}:\n{plan}"
            assert "Sort" not in plan and "Seq Scan" not in plan, f"{name}:\n{plan}"
            if name == "keyset":
                assert "path >" in plan  # the keyset condition is an Index Cond, not a Filter
