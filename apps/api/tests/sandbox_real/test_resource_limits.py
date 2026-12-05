"""Resource limits ENFORCED by the daemon, not just configured: a process that breaks them is killed
(memory) or refused (PIDs), the host stays healthy, and the contrast cases prove the limit is the
cause. Uses the REAL spec of each role; only the entrypoint is replaced."""

import time

import pytest

from app.services.sandbox import (
    PIDS_LIMIT,
    analyze_container_kwargs,
    clone_container_kwargs,
)

pytestmark = pytest.mark.docker

URL = "https://github.com/octocat/Hello-World"


def run_and_inspect(docker_client, spec, script, *, timeout=90):
    """Run `sh -c script` with the real HostConfig; return (exit_code, oom_killed, logs)."""
    container = docker_client.containers.create(
        **{**spec, "entrypoint": ["/bin/sh", "-c"], "command": [script]}
    )
    try:
        container.start()
        code = container.wait(timeout=timeout)["StatusCode"]
        container.reload()
        logs = container.logs(stdout=True, stderr=True).decode("utf-8", "replace")
        return code, container.attrs["State"]["OOMKilled"], logs
    finally:
        container.remove(force=True)


# --- memory --------------------------------------------------------------------------------------

# busybox ash keeps a command substitution in memory: ~800 MB of 'a' held in one shell variable
ALLOCATE_800_MB = 'x=$(head -c 800000000 /dev/zero | tr "\\0" a); echo allocated ${#x}'
ALLOCATE_50_MB = 'x=$(head -c 50000000 /dev/zero | tr "\\0" a); echo allocated ${#x}'


def test_cloner_over_its_512_mb_limit_is_oom_killed(docker_client, scan_id, sandbox_, settings):
    sandbox_.create_volume(scan_id)
    spec = clone_container_kwargs(scan_id, URL, settings)

    code, oom, logs = run_and_inspect(docker_client, spec, ALLOCATE_800_MB)
    assert oom is True, f"expected OOMKilled=true; exit={code} logs={logs[-300:]}"
    assert code == 137, logs
    assert "allocated" not in logs  # it never got to finish

    # contrast: the same script under the limit succeeds, so the limit (not the script) did it
    code, oom, logs = run_and_inspect(docker_client, spec, ALLOCATE_50_MB)
    assert (code, oom) == (0, False) and "allocated 50000000" in logs


def test_analyzer_over_its_1_gib_limit_is_oom_killed(docker_client, scan_id, sandbox_, settings):
    sandbox_.create_volume(scan_id)
    spec = analyze_container_kwargs(scan_id, settings)
    touch = "python -c \"b = bytearray(1536 * 1024 * 1024); b[::4096] = b'x' * len(b[::4096]); print('allocated')\""

    code, oom, logs = run_and_inspect(docker_client, spec, touch)
    assert oom is True and code == 137, f"exit={code} oom={oom} {logs[-300:]}"

    code, oom, logs = run_and_inspect(
        docker_client, spec, "python -c \"b = bytearray(100 * 1024 * 1024); b[::4096] = b'x' * len(b[::4096]); print('allocated')\""
    )
    assert (code, oom) == (0, False) and "allocated" in logs


def test_the_worker_maps_an_oom_killed_analyzer_to_a_readable_error(
    docker_client, scan_id, sandbox_, monkeypatch
):
    """Not just the container dying: Sandbox.analyze turns exit 137 into ANALYZE_FAILED."""
    import app.services.sandbox as sb
    from app.models import ErrorCode
    from app.services.sandbox import SandboxError

    sandbox_.create_volume(scan_id)
    real_spec = sb.analyze_container_kwargs
    hog = ["-c", "b = bytearray(1536 * 1024 * 1024); b[::4096] = b'x' * len(b[::4096])"]
    monkeypatch.setattr(
        sb, "analyze_container_kwargs",
        lambda sid, s: {**real_spec(sid, s), "entrypoint": ["python"], "command": hog},
    )
    with pytest.raises(SandboxError) as exc:
        sandbox_.analyze(scan_id, lambda: None)
    assert exc.value.code == ErrorCode.ANALYZE_FAILED


# --- PIDs ----------------------------------------------------------------------------------------

LIMITED_SPAWN = r"""
echo "pids.max=$(cat /sys/fs/cgroup/pids.max 2>/dev/null || cat /sys/fs/cgroup/pids/pids.max 2>/dev/null)"
i=0
while [ $i -lt 600 ]; do
  sleep 300 &
  i=$((i+1))
done
echo "reached-the-end-without-a-refused-fork"
"""

# the trailing busy loop is a shell builtin: it needs no fork, so PID 1's child stays alive
# the trailing busy loop is a shell builtin: it needs no fork, so PID 1's child stays alive
FORK_BOMB = "while :; do : & done"


def test_a_real_fork_bomb_is_stopped_by_the_pid_limit_and_the_host_stays_alive(
    docker_client, scan_id, sandbox_, settings
):
    sandbox_.create_volume(scan_id)
    spec = clone_container_kwargs(scan_id, URL, settings)
    bomb = docker_client.containers.create(
        **{**spec, "entrypoint": ["/bin/sh", "-c"], "command": [FORK_BOMB]}
    )
    try:
        bomb.start()
        time.sleep(2)
        samples = []
        for _ in range(15):  # processes die and respawn as forks are refused: look at the peak
            stats = bomb.stats(stream=False)["pids_stats"]
            samples.append(stats["current"])
            assert stats["limit"] == PIDS_LIMIT
            if stats["current"] >= 100:
                break
            time.sleep(0.3)
        bomb.reload()
        assert bomb.attrs["State"]["Running"] is True  # still bombing, still contained
        assert max(samples) >= 100, f"the bomb is not really running: {samples}"
        assert max(samples) <= PIDS_LIMIT, f"the limit of {PIDS_LIMIT} did not bind: {samples}"

        # the host and the daemon are fine: ping answers and a fresh container runs normally
        assert docker_client.ping()
        t0 = time.monotonic()
        other = docker_client.containers.create(
            image=settings.sandbox_cloner_image,
            entrypoint=["/bin/sh", "-c"],
            command=["echo alive"],
            user="1000:1000",
            network_mode="none",
        )
        try:
            other.start()
            assert other.wait(timeout=30)["StatusCode"] == 0
            assert b"alive" in other.logs()
        finally:
            other.remove(force=True)
        assert time.monotonic() - t0 < 30

        bomb.kill()
        bomb.remove()  # not forced: it really stopped
    finally:
        bomb.remove(force=True) if _exists(docker_client, bomb.id) else None


def test_forks_beyond_the_limit_are_refused(docker_client, scan_id, sandbox_, settings):
    sandbox_.create_volume(scan_id)
    spec = clone_container_kwargs(scan_id, URL, settings)
    code, oom, logs = run_and_inspect(docker_client, spec, LIMITED_SPAWN)
    assert f"pids.max={PIDS_LIMIT}" in logs
    assert "can't fork" in logs or "Resource temporarily unavailable" in logs, logs
    assert "reached-the-end" not in logs  # 600 sleeps are impossible under a limit of 256
    assert code != 0 and oom is False


def _exists(docker_client, container_id) -> bool:
    import docker.errors

    try:
        docker_client.containers.get(container_id)
        return True
    except docker.errors.NotFound:
        return False
