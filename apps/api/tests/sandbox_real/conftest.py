"""Fixtures for tests that run REAL containers. Never skipped silently:

* no reachable Docker daemon -> the tests FAIL, unless ALLOW_SKIP_DOCKER=1 (then they skip and the
  terminal summary says so in a banner; the phase counts as unverified);
* images are built from the real Dockerfiles with the real build context.
"""

import os
import subprocess
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.services.sandbox import Sandbox

REPO_ROOT = Path(__file__).resolve().parents[4]
CLONER_TAG = "devpilot-cloner:test"
ANALYZER_TAG = "devpilot-analyzer:test"
NETWORK = "devpilot-clone-test"
PROXY_IMAGE = "tecnativa/docker-socket-proxy:0.3.0"


@pytest.fixture(scope="session")
def docker_client():
    try:
        import docker

        client = docker.from_env(timeout=120)
        client.ping()
    except Exception as exc:
        if os.environ.get("ALLOW_SKIP_DOCKER") == "1":
            pytest.skip(f"docker daemon unreachable ({type(exc).__name__}); ALLOW_SKIP_DOCKER=1")
        pytest.fail(
            f"Docker daemon is not reachable ({type(exc).__name__}: {exc}). These tests verify the "
            "sandbox against a real daemon; start Docker, or set ALLOW_SKIP_DOCKER=1 to skip them "
            "(the phase then stays UNVERIFIED).",
            pytrace=False,
        )
    yield client
    client.close()


def _build(tag: str, dockerfile: str) -> None:
    proc = subprocess.run(
        ["docker", "build", "-q", "-f", f"infra/docker/{dockerfile}", "-t", tag, "."],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=900,
    )
    assert proc.returncode == 0, f"docker build {dockerfile} failed:\n{proc.stderr[-2000:]}"


@pytest.fixture(scope="session")
def images(docker_client):
    _build(CLONER_TAG, "cloner.Dockerfile")
    _build(ANALYZER_TAG, "analyzer.Dockerfile")


@pytest.fixture(scope="session")
def clone_network(docker_client):
    for net in docker_client.networks.list(names=[NETWORK]):
        net.remove()
    net = docker_client.networks.create(
        NETWORK, driver="bridge", options={"com.docker.network.bridge.enable_icc": "false"}
    )
    yield NETWORK
    net.remove()


@pytest.fixture
def settings(images, clone_network):
    return get_settings().model_copy(
        update={
            "sandbox_cloner_image": CLONER_TAG,
            "sandbox_analyzer_image": ANALYZER_TAG,
            "sandbox_clone_network": clone_network,
            "sandbox_strict_hosts": True,
            "docker_host": None,
        }
    )


@pytest.fixture
def sandbox_(docker_client, settings) -> Sandbox:
    return Sandbox(docker_client, settings)


@pytest.fixture
def scan_id(docker_client, sandbox_) -> Iterator[uuid.UUID]:
    """A scan id whose containers and volume are removed whatever the test did."""
    sid = uuid.uuid4()
    yield sid
    sandbox_.cleanup(sid)


@pytest.fixture
def run_container(docker_client) -> Callable:
    """run_container(kwargs, script, timeout=60) -> (exit_code, output): the REAL spec with the
    entrypoint replaced by `sh -c <script>`; the HostConfig is untouched."""

    def run(kwargs: dict, script: str, *, timeout: int = 60, **overrides) -> tuple[int, str]:
        spec = {**kwargs, "entrypoint": ["/bin/sh", "-c"], "command": [script], **overrides}
        container = docker_client.containers.create(**spec)
        try:
            container.start()
            code = container.wait(timeout=timeout)["StatusCode"]
            return code, container.logs(stdout=True, stderr=True).decode("utf-8", "replace")
        finally:
            container.remove(force=True)

    return run
