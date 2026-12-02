"""Sandbox runtime against a fake Docker daemon: timeouts, heartbeats, error mapping, cleanup, reaper.

What Docker does with the specs is NOT tested here (see tests/docker/); this checks OUR logic.
"""

import uuid
from datetime import UTC, datetime

import docker.errors
import pytest
import requests
from tests.fake_docker import FakeClient, FakeClock, FakeDaemon, docker_time

from app.core.config import get_settings
from app.models import ErrorCode
from app.services import sandbox
from app.services.sandbox import (
    ANALYZE_TIMEOUT_S,
    CLONE_TIMEOUT_S,
    HEARTBEAT_EVERY_S,
    REAPER_AGE_S,
    REAPER_MIN_AGE_S,
    Sandbox,
    SandboxError,
    _parse_docker_time,
)
from app.services.scans import StaleScan

URL = "https://github.com/octocat/Hello-World"


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(sandbox, "time", fake)
    return fake


@pytest.fixture
def daemon(clock) -> FakeDaemon:
    return FakeDaemon(clock)


@pytest.fixture
def box(daemon) -> Sandbox:
    return Sandbox(FakeClient(daemon), get_settings())


def ticker():
    calls = []
    return calls, lambda: calls.append(1)


# --- clone ----------------------------------------------------------------------------------------


def test_clone_success_creates_the_spec_starts_and_always_removes(box, daemon):
    scan = uuid.uuid4()
    daemon.plans["clone"] = {"exit": 0}
    box.clone(scan, URL, lambda: None)

    (c,) = daemon.created
    assert c.kwargs == sandbox.clone_container_kwargs(scan, URL, get_settings())
    assert c.started and c.removed and not c.killed


@pytest.mark.parametrize(
    "exit_code,expected",
    [
        (11, ErrorCode.NOT_FOUND_OR_PRIVATE),
        (12, ErrorCode.CLONE_FAILED),
        (13, ErrorCode.TIMEOUT),
        (20, ErrorCode.TOO_LARGE),
        (21, ErrorCode.TOO_MANY_FILES),
        (22, ErrorCode.SANDBOX_UNAVAILABLE),  # "sandbox breach attempt"
        (1, ErrorCode.CLONE_FAILED),
        (137, ErrorCode.CLONE_FAILED),  # OOM-killed
        (-1, ErrorCode.CLONE_FAILED),
    ],
)
def test_clone_exit_codes_map_to_readable_errors(box, daemon, exit_code, expected):
    daemon.plans["clone"] = {"exit": exit_code, "log": b"fatal: something\n"}
    with pytest.raises(SandboxError) as exc:
        box.clone(uuid.uuid4(), URL, lambda: None)
    assert exc.value.code == expected
    assert exc.value.message == sandbox.USER_MESSAGES[expected]
    assert daemon.created[0].removed  # failed or not, the container is gone


def test_clone_that_never_finishes_is_killed_after_the_deadline(box, daemon, clock):
    daemon.plans["clone"] = {"hang": True}
    calls, tick = ticker()
    with pytest.raises(SandboxError) as exc:
        box.clone(uuid.uuid4(), URL, tick)

    assert exc.value.code == ErrorCode.TIMEOUT
    (c,) = daemon.created
    assert c.killed and c.removed
    assert clock.now - 1000.0 == pytest.approx(CLONE_TIMEOUT_S)  # waited exactly the budget, no more
    assert len(calls) == CLONE_TIMEOUT_S // HEARTBEAT_EVERY_S  # a heartbeat on every 30 s wait


def test_wait_is_never_longer_than_the_heartbeat_interval(box, daemon):
    daemon.plans["clone"] = {"wait_ticks": 3}
    seen = []
    orig = box.client.containers.create

    def spy(**kw):
        c = orig(**kw)
        real_wait = c.wait
        c.wait = lambda timeout=None: (seen.append(timeout), real_wait(timeout=timeout))[1]
        return c

    box.client.containers.create = spy
    calls, tick = ticker()
    box.clone(uuid.uuid4(), URL, tick)
    assert len(calls) == 3 and seen and all(t <= HEARTBEAT_EVERY_S for t in seen)


def test_a_superseded_scan_stops_waiting_and_its_container_is_removed(box, daemon):
    daemon.plans["clone"] = {"hang": True}

    def tick():
        raise StaleScan(uuid.uuid4(), uuid.uuid4())

    with pytest.raises(StaleScan):
        box.clone(uuid.uuid4(), URL, tick)
    assert daemon.created[0].removed


@pytest.mark.parametrize("op", ["create", "start"])
@pytest.mark.parametrize(
    "exc",
    [docker.errors.APIError("boom"), docker.errors.ImageNotFound("no image"),
     requests.exceptions.ConnectionError("proxy down")],
    ids=["api-error", "image-missing", "connection"],
)
def test_docker_failures_mean_sandbox_unavailable_not_a_bad_repo(box, daemon, op, exc):
    daemon.fail[op] = exc
    with pytest.raises(SandboxError) as err:
        box.clone(uuid.uuid4(), URL, lambda: None)
    assert err.value.code == ErrorCode.SANDBOX_UNAVAILABLE
    assert all(c.removed for c in daemon.created)


def test_create_volume_labels_it_and_maps_errors(box, daemon):
    scan = uuid.uuid4()
    box.create_volume(scan)
    assert daemon.volumes[f"devpilot-scan-{scan}"].attrs["Labels"]["devpilot.managed"] == "true"
    daemon.fail["volume_create"] = docker.errors.APIError("disk full")
    with pytest.raises(SandboxError) as err:
        box.create_volume(uuid.uuid4())
    assert err.value.code == ErrorCode.SANDBOX_UNAVAILABLE


def test_ping(box, daemon):
    box.ping()
    daemon.fail["ping"] = requests.exceptions.ConnectionError("down")
    with pytest.raises(SandboxError) as err:
        box.ping()
    assert err.value.code == ErrorCode.SANDBOX_UNAVAILABLE


# --- analyze --------------------------------------------------------------------------------------


def nd(*records) -> list[bytes]:
    import json

    return [json.dumps(r).encode() + b"\n" for r in records]


FILE_A = {"type": "file", "path": "a.py", "sha256": "a" * 64, "size": 3, "is_binary": False}
SUMMARY = {"type": "summary", "file_count": 1, "total_bytes": 3, "commit_sha": "c" * 40,
           "default_branch": "main", "warnings": []}


def test_analyze_parses_ndjson_even_when_chunks_split_lines(box, daemon):
    blob = b"".join(nd(FILE_A, SUMMARY))
    daemon.plans["analyze"] = {"exit": 0, "stdout_chunks": [blob[:17], blob[17:90], blob[90:]]}
    result = box.analyze(uuid.uuid4(), lambda: None)
    assert [f.path for f in result.files] == ["a.py"] and result.commit_sha == "c" * 40
    (c,) = daemon.created
    assert c.kwargs["network_mode"] == "none" and c.removed


def test_analyze_limit_error_line_with_exit_2_maps_to_the_code(box, daemon):
    err = {"type": "error", "code": "too_many_files", "message": "x"}
    daemon.plans["analyze"] = {"exit": 2, "stdout_chunks": nd(FILE_A, err)}
    with pytest.raises(SandboxError) as exc:
        box.analyze(uuid.uuid4(), lambda: None)
    assert exc.value.code == ErrorCode.TOO_MANY_FILES


@pytest.mark.parametrize("exit_code", [1, 64, 137])
def test_analyze_crash_is_analyze_failed(box, daemon, exit_code):
    daemon.plans["analyze"] = {"exit": exit_code, "stdout_chunks": [], "log": b"Traceback..."}
    with pytest.raises(SandboxError) as exc:
        box.analyze(uuid.uuid4(), lambda: None)
    assert exc.value.code == ErrorCode.ANALYZE_FAILED
    assert "Traceback" not in exc.value.message


def test_analyze_output_over_the_cap_is_rejected(box, daemon, monkeypatch):
    monkeypatch.setattr(sandbox, "MAX_ANALYZER_OUTPUT_BYTES", 100)
    daemon.plans["analyze"] = {"exit": 0, "stdout_chunks": [b"x" * 60, b"y" * 60]}
    with pytest.raises(SandboxError) as exc:
        box.analyze(uuid.uuid4(), lambda: None)
    assert exc.value.code == ErrorCode.ANALYZE_FAILED


def test_analyze_timeout(box, daemon, clock):
    daemon.plans["analyze"] = {"hang": True}
    with pytest.raises(SandboxError) as exc:
        box.analyze(uuid.uuid4(), lambda: None)
    assert exc.value.code == ErrorCode.TIMEOUT
    assert clock.now - 1000.0 == pytest.approx(ANALYZE_TIMEOUT_S)
    assert daemon.created[0].killed and daemon.created[0].removed


def test_analyze_garbage_output_is_rejected(box, daemon):
    daemon.plans["analyze"] = {"exit": 0, "stdout_chunks": [b"<html>not ndjson</html>\n"]}
    with pytest.raises(SandboxError) as exc:
        box.analyze(uuid.uuid4(), lambda: None)
    assert exc.value.code == ErrorCode.ANALYZE_FAILED


# --- cleanup ----------------------------------------------------------------------------------------


def test_cleanup_removes_this_scans_containers_and_volume_and_nothing_else(box, daemon):
    mine, other = uuid.uuid4(), uuid.uuid4()
    for scan in (mine, other):
        box.create_volume(scan)
        daemon.containers_api.create(
            name=f"c-{scan}", labels={"devpilot.managed": "true", "devpilot.scan_id": str(scan)}
        )
    box.cleanup(mine)
    assert set(daemon.volumes) == {f"devpilot-scan-{other}"}
    assert set(daemon.containers) == {f"c-{other}"}


def test_cleanup_never_raises(box, daemon):
    daemon.containers_api.list = lambda **kw: (_ for _ in ()).throw(RuntimeError("daemon gone"))
    box.cleanup(uuid.uuid4())  # must not raise: it runs in `finally`


# --- reaper -----------------------------------------------------------------------------------------


def seed_leftovers(daemon: FakeDaemon, age_s: int, name: str) -> None:
    daemon.plans["clone"] = {"age_s": age_s}
    daemon.containers_api.create(
        name=name, labels={"devpilot.managed": "true", "devpilot.role": "clone"}
    )
    vol = daemon.volumes_api.create(name=f"vol-{name}", labels={"devpilot.managed": "true"})
    from datetime import timedelta

    vol.attrs["CreatedAt"] = docker_time(daemon.now - timedelta(seconds=age_s), nanos=False)


def test_reaper_removes_old_leftovers_and_spares_young_ones(box, daemon):
    seed_leftovers(daemon, REAPER_AGE_S + 60, "old")
    seed_leftovers(daemon, REAPER_MIN_AGE_S + 30, "mid")  # older than any live scan, younger than TTL
    seed_leftovers(daemon, 60, "fresh")
    daemon.containers_api.create(name="foreign", labels={})  # not ours: untouchable

    result = box.reap(REAPER_AGE_S)
    assert (result.containers, result.volumes) == (1, 1)
    assert set(daemon.containers) == {"mid", "fresh", "foreign"}
    assert set(daemon.volumes) == {"vol-mid", "vol-fresh"}


def test_reaper_skips_a_volume_that_is_still_in_use(box, daemon):
    seed_leftovers(daemon, REAPER_AGE_S + 60, "old")
    daemon.volumes["vol-old"].in_use = True
    result = box.reap()
    assert result.volumes == 0 and "vol-old" in daemon.volumes  # no crash; next round retries


@pytest.mark.parametrize("age", [0, 60, REAPER_MIN_AGE_S - 1, REAPER_MIN_AGE_S])
def test_reaper_refuses_an_age_that_could_hit_a_live_scan(box, age):
    with pytest.raises(ValueError):
        box.reap(age)


def test_a_scan_running_for_its_whole_budget_is_never_reaped(box, daemon):
    """The longest legal scan: clone + analyze at their timeouts, plus the slack."""
    seed_leftovers(daemon, sandbox.CLONE_TIMEOUT_S + sandbox.ANALYZE_TIMEOUT_S + sandbox.REAPER_SLACK_S, "busy")
    assert box.reap(REAPER_AGE_S).containers == 0


def test_reaper_uses_the_daemon_clock_not_the_hosts(box, daemon, monkeypatch):
    import time as real_time

    seed_leftovers(daemon, 60, "fresh")
    monkeypatch.setattr(real_time, "time", lambda: 4_000_000_000)  # host clock decades ahead
    assert box.reap(REAPER_AGE_S).containers == 0


def test_reaper_maps_docker_errors(box, daemon):
    daemon.fail["info"] = requests.exceptions.ConnectionError("down")
    with pytest.raises(SandboxError):
        box.reap()


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-12-02T10:00:00.123456789Z", datetime(2026, 12, 2, 10, 0, 0, 123456, tzinfo=UTC)),
        ("2026-12-02T10:00:00Z", datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)),
        ("2026-12-02T13:00:00.5+03:00", datetime(2026, 12, 2, 10, 0, 0, 500000, tzinfo=UTC)),
        ("2026-12-02T10:00:00.000000000-05:00", datetime(2026, 12, 2, 15, 0, 0, tzinfo=UTC)),
    ],
)
def test_docker_time_parsing(raw, expected):
    assert _parse_docker_time(raw) == expected


def test_docker_time_garbage_is_an_error():
    with pytest.raises(ValueError):
        _parse_docker_time("yesterday")
