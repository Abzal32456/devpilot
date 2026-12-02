"""REAL containers of each role: what Docker actually applied (inspect) and what the process inside
can actually do. The reference below is written by hand and is independent of sandbox.py."""

import time
import uuid

import pytest

from app.services.sandbox import (
    analyze_container_kwargs,
    clone_container_kwargs,
)

pytestmark = pytest.mark.docker

NETWORK = "devpilot-clone-test"  # created by the clone_network fixture
URL = "https://github.com/octocat/Hello-World"
MIB = 1024 * 1024

COMMON_HOSTCONFIG = {
    "CapDrop": ["ALL"],
    "CapAdd": None,
    "ReadonlyRootfs": True,
    "Init": True,
    "SecurityOpt": ["no-new-privileges:true"],
    "Privileged": False,
    "NanoCpus": 1_000_000_000,
    "PidsLimit": 256,
    "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"},
    "PidMode": "",
    "UsernsMode": "",
    "Devices": None,
}

REFERENCE = {
    "clone": {
        **COMMON_HOSTCONFIG,
        "NetworkMode": NETWORK,
        "Memory": 512 * MIB,
        "MemorySwap": 512 * MIB,
        "mount_mode": "rw",
    },
    "analyze": {
        **COMMON_HOSTCONFIG,
        "NetworkMode": "none",
        "Memory": 1024 * MIB,
        "MemorySwap": 1024 * MIB,
        "mount_mode": "ro",
    },
}


def spec_for(role, scan_id, settings):
    if role == "clone":
        return clone_container_kwargs(scan_id, URL, settings)
    return analyze_container_kwargs(scan_id, settings)


@pytest.fixture(params=["clone", "analyze"])
def role(request):
    return request.param


@pytest.fixture
def role_spec(role, scan_id, sandbox_, settings):
    sandbox_.create_volume(scan_id)
    return role, spec_for(role, scan_id, settings)


def test_real_hostconfig_matches_the_reference(docker_client, role_spec, scan_id):
    role, spec = role_spec
    ref = REFERENCE[role]
    container = docker_client.containers.create(
        **{**spec, "entrypoint": ["/bin/sh", "-c"], "command": ["sleep 60"]}
    )
    try:
        container.start()
        container.reload()
        inspect = container.attrs
        host = inspect["HostConfig"]

        for key, expected in ref.items():
            if key == "mount_mode":
                continue
            assert host[key] == expected, f"{role}: HostConfig.{key} = {host[key]!r}, want {expected!r}"
        assert inspect["Config"]["User"] == "1000:1000"
        assert inspect["State"]["Running"] is True

        # the checkout volume: the right one, mounted at /work, rw for cloner / ro for analyzer
        mounts = [m for m in inspect["Mounts"] if m["Destination"] == "/work"]
        assert len(mounts) == 1
        assert mounts[0]["Name"] == f"devpilot-scan-{scan_id}" and mounts[0]["Type"] == "volume"
        assert mounts[0]["RW"] is (ref["mount_mode"] == "rw")
        assert len(inspect["Mounts"]) == 1  # nothing else: no docker.sock, no host path

        assert not host.get("Binds") or all("docker.sock" not in b for b in host["Binds"])
        assert host["ExtraHosts"] in (None, [])
        assert host["PublishAllPorts"] is False and not host.get("PortBindings")
        assert host["CapAdd"] is None and not host.get("Devices")
        labels = inspect["Config"]["Labels"]
        assert labels["devpilot.managed"] == "true" and labels["devpilot.role"] == role
    finally:
        container.remove(force=True)


def test_pid1_is_docker_init_and_sigterm_reaches_the_child(docker_client, role_spec):
    """Init=true: PID 1 is Docker's own docker-init (no tini in the image). A plain `sleep` as
    PID 1 ignores SIGTERM and would need a SIGKILL after the grace period; behind an init it dies
    at once."""
    role, spec = role_spec
    container = docker_client.containers.create(
        **{**spec, "entrypoint": ["/bin/sh", "-c"], "command": ["sleep 1000 & sleep 1000 & wait"]}
    )
    try:
        container.start()
        time.sleep(1)
        # PID 1's command line, read with the host's `docker top` (the image has no `ps`)
        top = container.top(ps_args="-eo pid,args")
        rows = {int(r[0]): r[1] for r in top["Processes"]}
        pid1 = min(rows)  # host PIDs: the lowest in this container is its PID 1
        assert "docker-init" in rows[pid1], f"{role}: PID 1 is {rows[pid1]!r}"

        started = time.monotonic()
        container.stop(timeout=20)
        took = time.monotonic() - started
        container.reload()
        assert took < 8, f"{role}: stop took {took:.1f}s: SIGTERM was not forwarded"
        assert container.attrs["State"]["ExitCode"] in (0, 143)  # not 137 (SIGKILL after timeout)
    finally:
        container.remove(force=True)


def test_kill_leaves_no_process_behind(docker_client, role_spec):
    role, spec = role_spec
    container = docker_client.containers.create(
        **{**spec, "entrypoint": ["/bin/sh", "-c"], "command": ["sleep 1000 & sleep 1000 & wait"]}
    )
    try:
        container.start()
        time.sleep(1)
        container.kill()
        container.reload()
        assert container.attrs["State"]["Running"] is False
        container.remove()  # without force: succeeds only if it is really stopped
    except Exception:
        container.remove(force=True)
        raise


# What the process inside can actually do. (`id`, `touch`, `grep`, `cat` exist in both images.)
PROBE = r"""
echo "uid=$(id -u) gid=$(id -g)"
echo "capeff=$(grep CapEff /proc/self/status | awk '{print $2}')"
echo "nonewprivs=$(grep NoNewPrivs /proc/self/status | awk '{print $2}')"
(touch /rootfs-probe 2>/dev/null && echo "rootfs=writable") || echo "rootfs=readonly"
(touch /tmp/ok 2>/dev/null && echo "tmp=writable") || echo "tmp=readonly"
cp /bin/true /tmp/true 2>/dev/null; chmod +x /tmp/true 2>/dev/null
(/tmp/true 2>/dev/null && echo "tmp_exec=allowed") || echo "tmp_exec=denied"
(touch /work/probe 2>/dev/null && echo "work=writable") || echo "work=readonly"
echo "ifaces=$(awk -F: 'NR>2 {gsub(/ /,"",$1); printf "%s,", $1}' /proc/net/dev)"
"""


def parse(output: str) -> dict:
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def test_what_the_process_can_really_do(role_spec, run_container):
    role, spec = role_spec
    code, out = run_container(spec, PROBE)
    seen = parse(out)
    assert code == 0, out
    assert out.splitlines()[0] == "uid=1000 gid=1000"
    assert seen["capeff"] == "0000000000000000"  # not a single capability
    assert seen["nonewprivs"] == "1"
    assert seen["rootfs"] == "readonly"
    assert seen["tmp"] == "writable" and seen["tmp_exec"] == "denied"  # noexec tmpfs
    assert seen["work"] == ("writable" if role == "clone" else "readonly")
    if role == "analyze":
        assert seen["ifaces"] == "lo,"  # no network device at all besides loopback
    else:
        assert "eth0" in seen["ifaces"]


def test_analyzer_cannot_open_any_connection(scan_id, sandbox_, settings, run_container):
    sandbox_.create_volume(scan_id)
    spec = analyze_container_kwargs(scan_id, settings)
    script = (
        "python - <<'PY'\n"
        "import socket\n"
        "for host in ('1.1.1.1', '8.8.8.8', '192.168.65.254', '172.17.0.1'):\n"
        "    s = socket.socket(); s.settimeout(3)\n"
        "    try:\n"
        "        s.connect((host, 53)); print('CONNECTED', host)\n"
        "    except OSError as e:\n"
        "        print('blocked', host, type(e).__name__)\n"
        "    finally:\n"
        "        s.close()\n"
        "try:\n"
        "    print('DNS', socket.gethostbyname('github.com'))\n"
        "except OSError as e:\n"
        "    print('dns blocked', type(e).__name__)\n"
        "PY"
    )
    code, out = run_container(spec, script)
    assert "CONNECTED" not in out and "DNS " not in out.replace("dns blocked", ""), out
    assert out.count("blocked") >= 5


def test_the_two_roles_never_share_a_container_or_network_and_only_a_volume(scan_id, settings):
    clone = clone_container_kwargs(scan_id, URL, settings)
    analyze = analyze_container_kwargs(scan_id, settings)
    assert clone["name"] != analyze["name"] and clone["image"] != analyze["image"]
    assert clone["network_mode"] != "none" and analyze["network_mode"] == "none"
    assert list(clone["volumes"]) == list(analyze["volumes"]) == [f"devpilot-scan-{scan_id}"]
    other = uuid.uuid4()
    assert list(clone_container_kwargs(other, URL, settings)["volumes"]) != list(clone["volumes"])
