"""Egress of the cloner container (residual risk #1). See docs/egress-plan.md.

The cloner must reach github.com:443 and NOTHING else: not the cloud metadata service, not the Docker
host (its bridge gateway or its own IPs), not a neighbouring container.

A "cannot connect" result is worthless unless the target is known to be alive, so every blocked
target comes with a POSITIVE CONTROL: the same probe from a plain container outside the clone
network must connect. A target whose control fails cannot be judged and FAILS the test (or, for
the cloud metadata service that exists only on cloud VMs, skips LOUDLY: the banner counts it).

STATUS: the filter does not exist yet. The tests that describe the hole are `xfail(strict=True)`:
they run, they are expected to fail (the cloner CAN reach those targets today), and they flip to
"XPASS(strict) = failure" the moment the rules are installed, which forces whoever installs them to
delete the marker and set EGRESS_FILTER_IMPLEMENTED = True. A guard test ties that flag to the
"do not deploy publicly" warning in the README.
"""

import socket
import uuid
from pathlib import Path

import pytest

from app.services.sandbox import clone_container_kwargs

pytestmark = pytest.mark.docker

EGRESS_FILTER_IMPLEMENTED = False
README = Path(__file__).resolve().parents[4] / "README.md"
WARNING = "НЕ деплоить публично"
URL = "https://github.com/octocat/Hello-World"
LISTEN_PORT = 9000
METADATA = ("169.254.169.254", 80)

OPEN_HOLE = pytest.mark.xfail(
    not EGRESS_FILTER_IMPLEMENTED, strict=True, raises=AssertionError,
    reason="egress filter not implemented yet (docs/egress-plan.md): the cloner can reach this",
)


# --- probes -------------------------------------------------------------------------------------

PROBE = 'nc -z -w 4 {host} {port} >/dev/null 2>&1 && echo CONNECTED || echo BLOCKED'


def _connects(docker_client, image, host, port, *, spec=None, network=None) -> bool:
    """One TCP connect attempt from a throw-away container. `spec` = the real cloner HostConfig."""
    common = {"entrypoint": ["/bin/sh", "-c"], "command": [PROBE.format(host=host, port=port)]}
    if spec is not None:
        container = docker_client.containers.create(**{**spec, **common})
    else:
        container = docker_client.containers.create(
            image=image, user="1000:1000", network=network or "bridge", **common
        )
    try:
        container.start()
        container.wait(timeout=60)
        out = container.logs().decode()
    finally:
        container.remove(force=True)
    assert out.strip() in ("CONNECTED", "BLOCKED"), out
    return out.strip() == "CONNECTED"


@pytest.fixture
def cloner(docker_client, settings, scan_id, sandbox_):
    """connects(host, port) from a container with the REAL cloner spec on the clone network."""
    sandbox_.create_volume(scan_id)
    spec = clone_container_kwargs(scan_id, URL, settings)

    def connects(host, port) -> bool:
        spec["name"] = f"devpilot-clone-{scan_id}-{uuid.uuid4().hex[:6]}"
        return _connects(docker_client, settings.sandbox_cloner_image, host, port, spec=dict(spec))

    return connects


@pytest.fixture
def control(docker_client, settings):
    """connects(host, port) from a plain container on Docker's default bridge: no clone rules."""
    return lambda host, port: _connects(docker_client, settings.sandbox_cloner_image, host, port)


def start_listener(docker_client, settings, *, network=None, publish=False):
    container = docker_client.containers.run(
        settings.sandbox_cloner_image, detach=True, user="1000:1000", network=network or "bridge",
        entrypoint=["/bin/sh", "-c"],
        command=[f"while true; do echo hi | nc -l -p {LISTEN_PORT} >/dev/null 2>&1; done"],
        ports={f"{LISTEN_PORT}/tcp": ("0.0.0.0", None)} if publish else None,
        labels={"devpilot.managed": "true"},
    )
    container.reload()
    return container


def ip_on(container, network) -> str:
    return container.attrs["NetworkSettings"]["Networks"][network]["IPAddress"]


def published_port(container) -> int:
    return int(container.attrs["NetworkSettings"]["Ports"][f"{LISTEN_PORT}/tcp"][0]["HostPort"])


def host_primary_ip() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("1.1.1.1", 80))  # no packet is sent; this only selects the outgoing interface
        return s.getsockname()[0]


# --- the three targets the filter exists for ----------------------------------------------------


@pytest.fixture
def host_listener(docker_client, settings):
    """A service on the Docker host (published port), the stand-in for any host-local service."""
    import time

    listener = start_listener(docker_client, settings, publish=True)
    time.sleep(1.5)
    yield published_port(listener)
    listener.remove(force=True)


def host_gateway_ip(docker_client, settings) -> str:
    """What Docker calls `host-gateway`: the address through which a container reaches the host
    (the bridge gateway on Linux, the host's address on Docker Desktop)."""
    container = docker_client.containers.create(
        image=settings.sandbox_cloner_image, user="1000:1000", network_mode="bridge",
        entrypoint=["/bin/sh", "-c"], command=["getent ahosts host.docker.internal | grep -E '^[0-9]+[.][0-9]+[.][0-9]+[.][0-9]+ ' | head -1 | cut -d' ' -f1"],
        extra_hosts={"host.docker.internal": "host-gateway"},
    )
    try:
        container.start()
        container.wait(timeout=30)
        out = container.logs()
    finally:
        container.remove(force=True)
    return out.decode().strip()


@OPEN_HOLE
def test_cloner_cannot_reach_the_docker_host_via_the_host_gateway(
    docker_client, settings, cloner, control, host_listener
):
    gateway = host_gateway_ip(docker_client, settings)
    assert gateway, "could not determine the host-gateway address"
    if not control(gateway, host_listener):
        pytest.fail(f"control cannot reach {gateway}:{host_listener}: this test cannot judge here")
    assert not cloner(gateway, host_listener), f"cloner reached the host at {gateway}:{host_listener}"


@OPEN_HOLE
def test_cloner_cannot_reach_the_docker_host_via_its_own_ip(cloner, control, host_listener):
    ip = host_primary_ip()
    if not control(ip, host_listener):
        pytest.fail(f"control cannot reach {ip}:{host_listener}: this test cannot judge anything")
    assert not cloner(ip, host_listener), f"cloner reached the host at {ip}:{host_listener}"


def test_cloner_cannot_reach_a_neighbouring_container_on_its_own_network(
    docker_client, settings, cloner, control, clone_network
):
    """Closed today by icc=false on the clone network. A regression guard, not an open hole."""
    import time

    neighbour = start_listener(docker_client, settings, network=clone_network)
    plain = docker_client.networks.create(f"devpilot-egress-ctl-{uuid.uuid4().hex[:6]}", driver="bridge")
    alive = start_listener(docker_client, settings, network=plain.name)
    try:
        time.sleep(1.5)
        # control: the same kind of listener IS reachable from a sibling on a plain network
        assert _connects(docker_client, settings.sandbox_cloner_image, ip_on(alive, plain.name),
                         LISTEN_PORT, network=plain.name), "listener never came up"
        assert not cloner(ip_on(neighbour, clone_network), LISTEN_PORT)
    finally:
        neighbour.remove(force=True)
        alive.remove(force=True)
        plain.remove()


def test_cloner_cannot_reach_a_container_on_another_network(
    docker_client, settings, cloner, control
):
    """Docker's bridge isolation. Also a guard."""
    import time

    other = start_listener(docker_client, settings)  # default bridge
    try:
        time.sleep(1.5)
        ip = ip_on(other, "bridge")
        assert control(ip, LISTEN_PORT), "control (same bridge) cannot reach the listener"
        assert not cloner(ip, LISTEN_PORT)
    finally:
        other.remove(force=True)


@pytest.mark.requires_cloud_vm(
    reason="the cloud metadata service (169.254.169.254) exists only on cloud VMs; run on one before deploying"
)
@OPEN_HOLE
def test_cloner_cannot_reach_the_cloud_metadata_service(cloner, control):
    host, port = METADATA
    if not control(*METADATA):
        pytest.skip(
            "NOT VERIFIED: no metadata service answers on 169.254.169.254 from this machine "
            "(only cloud VMs have one). Run this test on a cloud runner before any deployment."
        )
    assert not cloner(host, port), "cloner reached the cloud metadata service"


# --- what must keep working: github.com:443 and nothing else ------------------------------------


def test_cloner_still_reaches_github_on_443(cloner):
    assert cloner("github.com", 443), "the filter must not break cloning"


def test_cloner_can_resolve_names(docker_client, settings, scan_id, sandbox_, run_container):
    sandbox_.create_volume(scan_id)
    code, out = run_container(
        clone_container_kwargs(scan_id, URL, settings), "getent hosts github.com | head -1"
    )
    assert code == 0 and "github.com" in out, out


@OPEN_HOLE
def test_cloner_cannot_reach_github_on_port_80(cloner, control):
    """'only 443 outward': any other port is closed, even to the one host we do talk to."""
    if not control("github.com", 80):
        pytest.fail("control cannot reach github.com:80: this test cannot judge anything here")
    assert not cloner("github.com", 80)


# --- the warning travels with the hole ----------------------------------------------------------


def test_readme_warns_against_public_deployment_until_the_egress_filter_is_proven():
    text = README.read_text(encoding="utf-8")
    assert (WARNING in text) is (not EGRESS_FILTER_IMPLEMENTED), (
        "README must say 'НЕ деплоить публично' while the egress filter is not implemented, and "
        "must stop saying it only after EGRESS_FILTER_IMPLEMENTED is True and the tests above pass"
    )
