"""Canary in REAL containers: the worker holds a GitHub token; neither role may ever see it."""

import json

import pytest

from app.core.config import get_settings
from app.services.sandbox import analyze_container_kwargs, clone_container_kwargs

pytestmark = pytest.mark.docker

CANARY = "ghp_CANARY_0123456789abcdefghijklmnopqrstuv"
URL = "https://github.com/octocat/Hello-World"


@pytest.fixture
def armed(monkeypatch, settings):
    monkeypatch.setenv("GITHUB_PREFLIGHT_TOKEN", CANARY)
    monkeypatch.setenv("GITHUB_TOKEN", CANARY)
    get_settings.cache_clear()
    armed_settings = get_settings().model_copy(
        update={
            "sandbox_cloner_image": settings.sandbox_cloner_image,
            "sandbox_analyzer_image": settings.sandbox_analyzer_image,
            "sandbox_clone_network": settings.sandbox_clone_network,
        }
    )
    assert armed_settings.github_preflight_token.get_secret_value() == CANARY
    yield armed_settings
    get_settings.cache_clear()


def test_no_role_sees_the_token_in_its_environment_inspect_or_logs(
    docker_client, armed, scan_id, sandbox_, run_container
):
    sandbox_.create_volume(scan_id)
    for spec in (clone_container_kwargs(scan_id, URL, armed), analyze_container_kwargs(scan_id, armed)):
        container = docker_client.containers.create(
            **{**spec, "entrypoint": ["/bin/sh", "-c"], "command": ["sleep 30"]}
        )
        try:
            assert CANARY not in json.dumps(container.attrs["Config"]["Env"] or [])
            assert CANARY not in json.dumps(container.attrs["HostConfig"])
        finally:
            container.remove(force=True)

        code, out = run_container(spec, "env; echo ---; cat /proc/1/environ | tr '\\0' '\\n'; echo ---; cat /proc/self/environ | tr '\\0' '\\n'")
        assert code == 0, out
        assert CANARY not in out
        assert "GITHUB_" not in out and "TOKEN" not in out.upper().replace("GIT_TERMINAL_PROMPT", "")
