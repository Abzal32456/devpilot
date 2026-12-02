"""Real races on real Postgres: separate connections in separate threads.

Unlike the other integration tests these COMMIT (threads cannot see each other's uncommitted work),
so the fixture creates a uniquely named user + repo and deletes the user afterwards (FK cascade
removes everything else). Skipped when Postgres is not reachable.
"""

import random
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import DateTime, create_engine, delete, func, select, text, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Dependency, File, LanguageStat, Repo, RepoStatus, User
from app.services.scans import (
    RUNNING_STALE_AFTER,
    DepRow,
    FileRow,
    LangRow,
    ScanResult,
    StaleScan,
    claim_scan,
    persist_scan,
)

API_DIR = Path(__file__).resolve().parents[1]
ROUNDS = 25
THREADS = 8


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
def engine():
    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_DIR / "migrations"))
    command.upgrade(cfg, "head")
    eng = create_engine(get_settings().database_url, pool_size=THREADS + 2)
    yield eng
    eng.dispose()


@pytest.fixture
def repo_id(engine) -> Iterator[uuid.UUID]:
    with Session(engine) as s:
        user = User(github_id=10**12 + uuid.uuid4().int % 10**12, login="race-test")
        s.add(user)
        s.flush()
        repo = Repo(
            owner_id=user.id,
            url=f"https://github.com/race/{uuid.uuid4().hex[:10]}",
            gh_owner="race",
            gh_name="test",
        )
        s.add(repo)
        s.commit()
        user_id, rid = user.id, repo.id
    try:
        yield rid
    finally:
        with Session(engine) as s:
            s.execute(delete(User).where(User.id == user_id))  # cascades to repo and children
            s.commit()


def run_in_threads(engine, calls: list[Callable[[Session], object]], *, jitter: float = 0.0):
    """Run each call on its OWN connection, released together by a barrier. Returns
    [("ok", value) | ("err", exception)] in call order."""
    barrier = threading.Barrier(len(calls))

    def run(call):
        with Session(engine, expire_on_commit=False) as s:
            barrier.wait(timeout=10)
            if jitter:
                time.sleep(random.uniform(0, jitter))
            try:
                return ("ok", call(s))
            except Exception as exc:
                return ("err", exc)

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(run, calls))


def set_repo(engine, repo_id, **values):
    with Session(engine) as s:
        s.execute(update(Repo).where(Repo.id == repo_id).values(**values))
        s.commit()


def read_repo(engine, repo_id) -> Repo:
    with Session(engine, expire_on_commit=False) as s:
        return s.get(Repo, repo_id)


def count_rows(engine, model, **where) -> int:
    with Session(engine) as s:
        stmt = select(func.count()).select_from(model)
        for col, value in where.items():
            stmt = stmt.where(getattr(model, col) == value)
        return s.scalar(stmt)


def big_result(n_files=400) -> ScanResult:
    return ScanResult(
        files=[
            FileRow(path=f"d{i % 20}/f{i}.py", sha256="a" * 64, size=3, loc=1, language="Python")
            for i in range(n_files)
        ],
        deps=[DepRow(ecosystem="npm", name="x", dep_type="runtime", manifest_path="package.json")],
        stats=[LangRow(language="Python", file_count=n_files, bytes=3 * n_files, loc=n_files)],
        total_bytes=3 * n_files,
    )


def test_parallel_claims_have_exactly_one_winner(engine, repo_id):
    for round_no in range(ROUNDS):
        if round_no:  # round 0 starts from a brand-new repo (scan_id IS NULL), later ones from 'done'
            set_repo(engine, repo_id, status=RepoStatus.DONE.value)
        results = run_in_threads(engine, [lambda s: claim_scan(s, repo_id)] * THREADS)

        assert all(kind == "ok" for kind, _ in results), results
        winners = [value for _, value in results if value is not None]
        assert len(winners) == 1, f"round {round_no}: winners={winners}"
        repo = read_repo(engine, repo_id)
        assert repo.scan_id == winners[0] and repo.status == "queued"


def db_clock_ago(delta: timedelta = timedelta(0)):
    """Heartbeat values come from the DATABASE clock, like the service's own (see scans._db_now)."""
    return func.clock_timestamp(type_=DateTime(timezone=True)) - delta


def stale_looking_scan(engine, repo_id) -> uuid.UUID:
    """A running scan whose last heartbeat is older than the threshold: claimable on paper."""
    scan_id = uuid.uuid4()
    set_repo(
        engine,
        repo_id,
        scan_id=scan_id,
        status=RepoStatus.ANALYZING.value,
        scan_heartbeat_at=db_clock_ago(RUNNING_STALE_AFTER + timedelta(minutes=1)),
    )
    return scan_id


def claim_behind_a_row_lock(engine, repo_id, uncommitted_change: dict):
    """A writer has updated the repo row but not committed. A claim started now matches the
    committed (stale-looking) version, so it must WAIT for the writer and then re-check its WHERE
    against what the writer committed. Returns the claim's result after the writer commits."""
    holder = Session(engine)
    pool = ThreadPoolExecutor(1)
    try:
        holder.execute(update(Repo).where(Repo.id == repo_id).values(**uncommitted_change))
        future = pool.submit(lambda: run_in_threads(engine, [lambda s: claim_scan(s, repo_id)])[0])
        with pytest.raises(FutureTimeout):
            future.result(timeout=1.0)  # still blocked behind the writer's row lock
        holder.commit()
        return future.result(timeout=10)
    finally:
        holder.close()  # releases the lock even if an assertion above failed
        pool.shutdown(wait=True)


def test_claim_waits_for_a_finishing_scan_then_takes_the_finished_repo(engine, repo_id):
    old = stale_looking_scan(engine, repo_id)
    kind, new = claim_behind_a_row_lock(engine, repo_id, {"status": RepoStatus.DONE.value})
    assert kind == "ok" and new is not None and new != old
    assert read_repo(engine, repo_id).scan_id == new


def test_claim_waits_for_a_heartbeat_and_then_does_not_steal_the_live_scan(engine, repo_id):
    """The scan looked dead, but its heartbeat commits while the claim is waiting: the claim must
    re-check against the fresh heartbeat and back off. This is the whole point of the heartbeat."""
    old = stale_looking_scan(engine, repo_id)
    kind, result = claim_behind_a_row_lock(
        engine, repo_id, {"scan_heartbeat_at": db_clock_ago()}
    )
    assert (kind, result) == ("ok", None)
    repo = read_repo(engine, repo_id)
    assert (repo.scan_id, repo.status) == (old, "analyzing")


def test_claim_vs_persist_race_keeps_the_data_consistent(engine, repo_id, capfd):
    """Scan A looks dead (stale heartbeat) but its worker is alive and persisting at the very moment
    a new POST takes the repo over. Either order is legal; a mixed state is not."""
    outcomes: Counter[str] = Counter()
    result = big_result()

    for _ in range(ROUNDS):
        scan_a = uuid.uuid4()
        with Session(engine) as s:  # clean slate for the round
            for model in (File, Dependency, LanguageStat):
                s.execute(delete(model).where(model.repo_id == repo_id))
            s.commit()
        set_repo(
            engine,
            repo_id,
            scan_id=scan_a,
            status=RepoStatus.ANALYZING.value,
            scan_heartbeat_at=db_clock_ago(RUNNING_STALE_AFTER + timedelta(minutes=1)),
            file_count=None,
        )

        persist_r, claim_r = run_in_threads(
            engine,
            [
                lambda s, scan=scan_a: persist_scan(s, repo_id, scan, result),
                lambda s: claim_scan(s, repo_id),
            ],
            jitter=0.03,
        )

        # the takeover always succeeds: either A already finished, or A's heartbeat is stale
        assert claim_r[0] == "ok" and claim_r[1] is not None, claim_r
        scan_b = claim_r[1]

        repo = read_repo(engine, repo_id)
        a_rows = count_rows(engine, File, repo_id=repo_id, scan_id=scan_a)
        assert (repo.scan_id, repo.status) == (scan_b, "queued")

        if persist_r[0] == "ok":  # persist first: A's results are complete and still there
            outcomes["persist_first"] += 1
            assert a_rows == len(result.files)
            assert repo.file_count == len(result.files)
            assert count_rows(engine, Dependency, repo_id=repo_id, scan_id=scan_a) == 1
            assert count_rows(engine, LanguageStat, repo_id=repo_id, scan_id=scan_a) == 1
        else:  # claim first: A was shut out and wrote NOTHING
            assert isinstance(persist_r[1], StaleScan), persist_r
            outcomes["claim_first"] += 1
            assert a_rows == 0
            assert repo.file_count is None
            assert count_rows(engine, Dependency, repo_id=repo_id) == 0

    with capfd.disabled():
        print(f"\nclaim-vs-persist outcomes over {ROUNDS} rounds: {dict(outcomes)}")


def test_two_scans_persisting_at_once_cannot_destroy_each_other(engine, repo_id):
    """B owns the repo; the superseded A persists concurrently. A must be shut out and B's rows
    must survive A's `DELETE ... scan_id != A`."""
    result = big_result(200)
    for _ in range(ROUNDS):
        scan_a, scan_b = uuid.uuid4(), uuid.uuid4()
        with Session(engine) as s:
            for model in (File, Dependency, LanguageStat):
                s.execute(delete(model).where(model.repo_id == repo_id))
            s.commit()
        set_repo(engine, repo_id, scan_id=scan_b, status=RepoStatus.ANALYZING.value)

        a, b = run_in_threads(
            engine,
            [
                lambda s, scan=scan_a: persist_scan(s, repo_id, scan, result),
                lambda s, scan=scan_b: persist_scan(s, repo_id, scan, result),
            ],
            jitter=0.02,
        )

        assert isinstance(a[1], StaleScan) and a[0] == "err", a
        assert b[0] == "ok", b
        assert count_rows(engine, File, repo_id=repo_id, scan_id=scan_b) == len(result.files)
        assert count_rows(engine, File, repo_id=repo_id, scan_id=scan_a) == 0
        assert read_repo(engine, repo_id).status == "done"
