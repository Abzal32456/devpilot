"""The REAL docker-socket-proxy, started from the settings in infra/docker-compose.yml (not from a
copy), probed over HTTP and through the Docker SDK exactly like the worker uses it."""

import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import docker
import docker.errors
import pytest
import yaml

from app.services.sandbox import Sandbox

pytestmark = pytest.mark.docker

COMPOSE = yaml.safe_load(
    (Path(__file__).resolve().parents[4] / "infra/docker-compose.yml").read_text(encoding="utf-8")
)
PROXY = COMPOSE["services"]["docker-proxy"]

ALLOWED = [  # reach the daemon: anything but 403
    ("GET", "/_ping"), ("GET", "/version"), ("GET", "/info"), ("GET", "/containers/json"),
    ("GET", "/volumes"), ("POST", "/containers/create"), ("DELETE", "/volumes/no-such-volume"),
]
DENIED = [  # refused by the proxy itself: 403
    ("POST", "/build"), ("POST", "/images/create?fromImage=alpine"), ("POST", "/images/alpine/push"),
    ("GET", "/images/json"), ("POST", "/images/load"), ("DELETE", "/images/alpine"),
    ("POST", "/swarm/init"), ("GET", "/swarm"), ("GET", "/secrets"), ("POST", "/secrets/create"),
    ("GET", "/configs"), ("GET", "/services"), ("GET", "/nodes"), ("GET", "/tasks"),
    ("GET", "/networks"), ("POST", "/networks/create"), ("GET", "/events"), ("GET", "/system/df"),
    ("GET", "/plugins"), ("POST", "/commit?container=x"), ("POST", "/exec/x/start"),
    ("GET", "/exec/x/json"), ("POST", "/auth"), ("GET", "/distribution/alpine/json"),
    ("POST", "/session"),
]


@pytest.fixture(scope="module")
def proxy(docker_client, images):
    docker_client.images.pull(PROXY["image"].rsplit(":", 1)[0], tag=PROXY["image"].rsplit(":", 1)[1])
    command = [c.replace("$$", "$") for c in PROXY["command"]]
    container = docker_client.containers.run(
        PROXY["image"], detach=True, name=f"devpilot-proxy-test-{uuid.uuid4().hex[:6]}",
        entrypoint=PROXY["entrypoint"], command=command,
        environment={k: str(v) for k, v in PROXY["environment"].items()},
        volumes={"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "ro"}},
        read_only=PROXY["read_only"], cap_drop=PROXY["cap_drop"], security_opt=PROXY["security_opt"],
        tmpfs={t: "" for t in PROXY["tmpfs"]}, ports={"2375/tcp": ("127.0.0.1", None)},
    )
    try:
        for _ in range(60):
            container.reload()
            port = (container.ports.get("2375/tcp") or [{}])[0].get("HostPort")
            if port:
                try:
                    if urllib.request.urlopen(f"http://127.0.0.1:{port}/_ping", timeout=2).status == 200:
                        break
                except (urllib.error.URLError, ConnectionError, OSError):
                    pass
            time.sleep(0.5)
        else:
            pytest.fail(f"proxy did not come up: {container.logs().decode()[-1500:]}")
        yield f"http://127.0.0.1:{port}"
    finally:
        container.remove(force=True)


def status(base: str, method: str, path: str) -> int:
    req = urllib.request.Request(base + path, method=method, data=b"{}" if method == "POST" else None,
                                 headers={"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(req, timeout=10).status
    except urllib.error.HTTPError as exc:
        return exc.code


@pytest.mark.parametrize("method,path", ALLOWED)
def test_what_the_worker_needs_is_reachable(proxy, method, path):
    assert status(proxy, method, path) != 403


@pytest.mark.parametrize("method,path", DENIED)
def test_everything_else_is_refused_by_the_proxy(proxy, method, path):
    assert status(proxy, method, path) == 403


def test_the_proxy_container_itself_is_hardened(docker_client, proxy):
    port = proxy.rsplit(":", 1)[1]
    (c,) = [c for c in docker_client.containers.list() if c.name.startswith("devpilot-proxy-test-")
            and any(p.get("HostPort") == port for p in (c.ports.get("2375/tcp") or []))]
    host = c.attrs["HostConfig"]
    assert host["CapDrop"] == ["ALL"] and host["ReadonlyRootfs"] is True and host["Privileged"] is False
    assert host["SecurityOpt"] == ["no-new-privileges:true"]


def test_the_sdk_works_through_the_proxy_the_way_the_worker_uses_it(proxy, settings):
    client = docker.DockerClient(base_url=proxy.replace("http://", "tcp://"), timeout=30)
    box = Sandbox(client, settings)
    box.ping()
    scan = uuid.uuid4()
    box.create_volume(scan)
    try:
        assert f"devpilot-scan-{scan}" in [v.name for v in client.volumes.list()]
        assert "SystemTime" in client.info()  # what the reaper needs
        box.reap()  # runs end to end through the proxy
    finally:
        box.cleanup(scan)
    assert f"devpilot-scan-{scan}" not in [v.name for v in client.volumes.list()]


def test_exec_into_a_container_cannot_be_started_through_the_proxy(proxy, docker_client, settings):
    """Creating an exec instance rides on /containers/{id}/exec (allowed with CONTAINERS=1), but
    starting it is /exec/{id}/start, which EXEC=0 refuses. So no command can ever be run."""
    victim = docker_client.containers.run(
        settings.sandbox_cloner_image, ["sleep", "30"], detach=True, entrypoint="",
        user="1000:1000", network_mode="none", labels={"devpilot.managed": "true"},
    )
    try:
        client = docker.DockerClient(base_url=proxy.replace("http://", "tcp://"), timeout=30)
        with pytest.raises(docker.errors.APIError) as exc:
            client.containers.get(victim.id).exec_run("id")
        assert exc.value.status_code == 403
    finally:
        victim.remove(force=True)


@pytest.mark.parametrize("action", ["pull", "build"])
def test_images_cannot_be_pulled_or_built_through_the_proxy(proxy, action, tmp_path):
    client = docker.DockerClient(base_url=proxy.replace("http://", "tcp://"), timeout=30)
    with pytest.raises(docker.errors.APIError) as exc:
        if action == "pull":
            client.images.pull("alpine", tag="3.20")
        else:
            (tmp_path / "Dockerfile").write_text("FROM scratch\n")
            client.images.build(path=str(tmp_path))
    assert exc.value.status_code == 403


def test_KNOWN_RESIDUAL_RISK_the_proxy_does_not_inspect_request_bodies(proxy, settings):
    """DOCUMENTED, NOT FIXED: the proxy filters by method and path only. A caller that can reach it
    may create a container with ANY HostConfig, including `Privileged: true`. Protection therefore
    rests entirely on sandbox.py building HostConfig from constants (guarded by the golden-spec
    tests and the mutation checks) and on the worker being the only client. If this test starts
    FAILING because creation is refused, the proxy got smarter: update the docs, keep the test."""
    client = docker.DockerClient(base_url=proxy.replace("http://", "tcp://"), timeout=30)
    container = client.containers.create(
        settings.sandbox_cloner_image, command=["true"], privileged=True, network_mode="none",
        labels={"devpilot.managed": "true"},
    )
    try:
        container.reload()
        assert container.attrs["HostConfig"]["Privileged"] is True
    finally:
        container.remove(force=True)
