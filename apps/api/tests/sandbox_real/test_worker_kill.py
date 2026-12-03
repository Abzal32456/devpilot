"""kill -9 of a REAL Celery worker in the middle of a REAL scan.

Real: the worker process (`celery -A app.tasks worker`), Redis, a throw-away Postgres database
migrated with Alembic, the Docker daemon, the sandbox code, claim/heartbeat/reaper logic.
Test double: the cloner IMAGE (`devpilot-cloner:test` plus a `git` that hangs after creating the
checkout directory), so the scan is reliably "in the clone stage" for as long as the test needs.

What the test establishes, in order:
1. mid-scan the worker is the only thing keeping the scan alive: it has a running clone container
   and a scan volume; the DB says `cloning`;
2. after SIGKILL nothing runs `finally`: the container and the volume are LEFT BEHIND (this is the
   honest answer to "what remains after kill -9"; they are removed by the reaper, not at once);
3. the dead scan is not hijacked while its heartbeat is fresh, and IS taken over once the heartbeat
   is stale (RUNNING_STALE_AFTER) - the API's next POST /scan gets a new scan_id;
4. the reaper (daemon clock) then removes the container and the volume: nothing is left.
"""

import os
import signal
import subprocess
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
import redis as redis_lib
from celery import Celery
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from tests.real_docker_helpers import ClockShiftedClient

from app.core.config import get_settings
from app.models import Repo, User
from app.services.sandbox import REAPER_AGE_S, Sandbox, _parse_docker_time, volume_name
from app.services.scans import RUNNING_STALE_AFTER, claim_scan

pytestmark = pytest.mark.docker

API_DIR = Path(__file__).resolve().parents[2]
HANG_TAG = "devpilot-cloner:hang-test"
REDIS_DB = 14  # never the dev queue (db 0)

HANGING_GIT = """#!/bin/sh
case "$*" in
  *rev-parse*) echo 0123456789abcdef0123456789abcdef01234567; exit 0 ;;
  *symbolic-ref*) echo main; exit 0 ;;
esac
for dest; do :; done
mkdir -p "$dest/.git"
sleep 600
"""


def _admin_engine():
    url = make_url(get_settings().database_url).set(database="postgres")
    return create_engine(url, isolation_level="AUTOCOMMIT")


@pytest.fixture
def temp_database():
    """A migrated, throw-away database on the dev Postgres server. Fails loudly if unreachable."""
    name = f"devpilot_killtest_{uuid.uuid4().hex[:10]}"
    admin = _admin_engine()
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    except Exception as exc:
        pytest.fail(f"Postgres is not reachable for the worker-kill test: {type(exc).__name__}: {exc}",
                    pytrace=False)
    url = make_url(get_settings().database_url).set(database=name).render_as_string(hide_password=False)
    env = {**os.environ, "DATABASE_URL": url}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=API_DIR, env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-1500:]
    yield url
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture
def redis_url():
    url = make_url(get_settings().redis_url).set(database=str(REDIS_DB)).render_as_string()
    client = redis_lib.Redis.from_url(url, socket_connect_timeout=3)
    try:
        client.flushdb()
    except Exception as exc:
        pytest.fail(f"Redis is not reachable for the worker-kill test: {exc}", pytrace=False)
    yield url
    client.flushdb()
    client.close()


@pytest.fixture
def hanging_cloner_image(docker_client, images, tmp_path):
    (tmp_path / "git").write_text(HANGING_GIT, newline="\n")
    (tmp_path / "Dockerfile").write_text(
        "FROM devpilot-cloner:test\nUSER root\nCOPY git /usr/local/bin/git\n"
        "RUN chmod 755 /usr/local/bin/git\nUSER 1000:1000\n", newline="\n",
    )
    docker_client.images.build(path=str(tmp_path), tag=HANG_TAG, rm=True)
    return HANG_TAG


@pytest.fixture
def worker(temp_database, redis_url, hanging_cloner_image, clone_network, tmp_path):

    env = {
        **{k: v for k, v in os.environ.items() if k not in ("DOCKER_HOST",)},
        "DATABASE_URL": temp_database,
        "REDIS_URL": redis_url,
        "AUTH_JWT_SECRET": "x" * 40,
        "SANDBOX_CLONER_IMAGE": hanging_cloner_image,
        "SANDBOX_ANALYZER_IMAGE": "devpilot-analyzer:test",
        "SANDBOX_CLONE_NETWORK": clone_network,
        "SANDBOX_STRICT_HOSTS": "0",  # Docker Desktop resolves host.docker.internal; not under test
        "GITHUB_PREFLIGHT_TOKEN": "",
    }
    log_path = tmp_path / "worker.log"
    log_file = open(log_path, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "celery", "-A", "app.tasks", "worker", "-P", "solo", "-c", "1",
         "-l", "info", "--without-gossip", "--without-mingle", "--without-heartbeat"],
        cwd=API_DIR, env=env, stdout=log_file, stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if b" ready." in log_path.read_bytes():
                break
            if proc.poll() is not None:
                pytest.fail(f"worker exited early:\n{log_path.read_text(errors='replace')[-2000:]}",
                            pytrace=False)
            time.sleep(0.5)
        else:
            pytest.fail(f"worker never became ready:\n{log_path.read_text(errors='replace')[-2000:]}",
                        pytrace=False)
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=30)
        log_file.close()


def _wait(predicate, what, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.5)
    pytest.fail(f"timed out waiting for {what}", pytrace=False)


def test_kill_9_of_the_worker_mid_scan(
    docker_client, settings, temp_database, redis_url, worker
):
    engine = create_engine(temp_database)
    with Session(engine) as db:
        user = User(github_id=uuid.uuid4().int % 10**12, login="kill-test")
        db.add(user)
        db.flush()
        repo = Repo(owner_id=user.id, url="https://github.com/octocat/Hello-World",
                    gh_owner="octocat", gh_name="Hello-World")
        db.add(repo)
        db.commit()
        repo_id = repo.id
        scan_id = claim_scan(db, repo_id)
        assert scan_id is not None

    producer = Celery("test-producer", broker=redis_url)
    producer.send_task("devpilot.scan_repository", args=[str(repo_id), str(scan_id)])

    # --- 1. the scan is really running inside the worker ---------------------------------------
    def clone_container():
        found = docker_client.containers.list(filters={"label": f"devpilot.scan_id={scan_id}",
                                                       "status": "running"})
        return found[0] if found else None

    container = _wait(clone_container, "the clone container to start")
    assert container.labels["devpilot.role"] == "clone"
    with Session(engine) as db:
        row = db.get(Repo, repo_id)
        assert (row.status, row.scan_id) == ("cloning", scan_id)
    assert docker_client.volumes.get(volume_name(scan_id))

    # --- 2. kill -9 ----------------------------------------------------------------------------
    pid = worker.pid
    if sys.platform == "win32":
        worker.kill()  # TerminateProcess: no handlers, no finally blocks, like SIGKILL
    else:
        os.kill(pid, signal.SIGKILL)
    assert worker.wait(timeout=30) != 0

    time.sleep(2)
    with Session(engine) as db:
        row = db.get(Repo, repo_id)
        frozen = row.scan_heartbeat_at
        assert (row.status, row.error) == ("cloning", None)  # nobody recorded anything
    time.sleep(2)
    with Session(engine) as db:
        assert db.get(Repo, repo_id).scan_heartbeat_at == frozen  # and nobody is beating

    # What the kill left behind: documented, deliberate. Cleanup is the reaper's job.
    assert docker_client.containers.get(container.id).status in ("running", "exited")
    assert docker_client.volumes.get(volume_name(scan_id))

    # --- 3. takeover: not while the heartbeat is fresh, yes once it is stale -------------------
    with Session(engine) as db:
        assert claim_scan(db, repo_id) is None, "a scan with a fresh heartbeat must not be hijacked"
        db.execute(text(
            "UPDATE repos SET scan_heartbeat_at = clock_timestamp() - :age WHERE id = :id"
        ), {"age": RUNNING_STALE_AFTER + timedelta(minutes=1), "id": repo_id})
        db.commit()
        new_scan = claim_scan(db, repo_id)
        assert new_scan is not None and new_scan != scan_id
        row = db.get(Repo, repo_id)
        db.refresh(row)
        assert (row.status, row.scan_id, row.error) == ("queued", new_scan, None)

    # --- 4. the reaper removes what the dead worker left ---------------------------------------
    created = _parse_docker_time(docker_client.containers.get(container.id).attrs["Created"])
    later = created + timedelta(seconds=REAPER_AGE_S + 60)
    prefixes = (f"devpilot-clone-{scan_id}", volume_name(scan_id))
    result = Sandbox(ClockShiftedClient(docker_client, later, *prefixes), settings).reap(REAPER_AGE_S)
    assert result.containers == 1 and result.volumes == 1, result

    assert not docker_client.containers.list(
        all=True, filters={"label": f"devpilot.scan_id={scan_id}"})
    assert not docker_client.volumes.list(filters={"name": volume_name(scan_id)})
    engine.dispose()
