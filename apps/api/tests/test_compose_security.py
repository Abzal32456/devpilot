"""Static checks of the deployment files: who may touch the Docker socket, what is privileged,
which networks exist. A regression here is a security regression, so each rule is its own test."""

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
BASE_PATH = REPO_ROOT / "infra/docker-compose.yml"
OVERRIDE_PATH = REPO_ROOT / "infra/docker-compose.override.yml"

BASE = yaml.safe_load(BASE_PATH.read_text(encoding="utf-8"))
OVERRIDE = yaml.safe_load(OVERRIDE_PATH.read_text(encoding="utf-8"))
SERVICES = BASE["services"]

# The proxy allowlist, written out by hand. If someone enables another API section, this fails.
EXPECTED_PROXY_ENV = {
    # allowed
    "CONTAINERS": "1", "VOLUMES": "1", "INFO": "1", "PING": "1", "VERSION": "1",
    "POST": "1", "DELETE": "1",
    # denied
    "EXEC": "0", "BUILD": "0", "IMAGES": "0", "NETWORKS": "0", "SWARM": "0", "SERVICES": "0",
    "TASKS": "0", "NODES": "0", "SECRETS": "0", "CONFIGS": "0", "PLUGINS": "0", "SYSTEM": "0",
    "SESSION": "0", "DISTRIBUTION": "0", "AUTH": "0", "COMMIT": "0", "GRPC": "0", "EVENTS": "0",
}


def env_of(service: dict) -> dict:
    env = service.get("environment", {})
    if isinstance(env, list):
        env = dict(item.split("=", 1) for item in env)
    return {k: str(v) for k, v in env.items()}


def volumes_of(service: dict) -> list[str]:
    return [str(v) for v in service.get("volumes", [])]


def test_proxy_allowlist_is_exactly_this():
    assert env_of(SERVICES["docker-proxy"]) == EXPECTED_PROXY_ENV


def test_proxy_denies_every_dangerous_section():
    env = env_of(SERVICES["docker-proxy"])
    for section in ("EXEC", "BUILD", "IMAGES", "SWARM", "SECRETS", "SYSTEM", "NETWORKS", "PLUGINS",
                    "SERVICES", "TASKS", "NODES", "CONFIGS", "COMMIT", "AUTH", "SESSION"):
        assert env[section] == "0", section


def test_only_the_proxy_mounts_the_docker_socket():
    holders = [name for name, svc in SERVICES.items() if any("docker.sock" in v for v in volumes_of(svc))]
    assert holders == ["docker-proxy"]
    assert "docker.sock" not in OVERRIDE_PATH.read_text(encoding="utf-8")


def test_the_worker_has_no_socket_and_reaches_docker_only_through_the_proxy():
    worker = SERVICES["worker"]
    assert not any("docker" in v and "sock" in v for v in volumes_of(worker))
    assert env_of(worker)["DOCKER_HOST"] == "tcp://docker-proxy:2375"
    assert "docker_proxy" in worker["networks"]


def test_beat_is_not_on_the_proxy_network_and_needs_only_redis():
    beat = SERVICES["beat"]
    assert beat["networks"] if "networks" in beat else True
    assert "docker_proxy" not in beat.get("networks", [])
    assert "DOCKER_HOST" not in env_of(beat)
    assert set(beat["depends_on"]) == {"redis", "migrate"}  # no Docker, no proxy: Redis + schema only
    assert beat["command"][:4] == ["celery", "-A", "app.tasks", "beat"]


def test_nothing_else_is_on_the_proxy_network():
    on_proxy = [n for n, s in SERVICES.items() if "docker_proxy" in s.get("networks", [])]
    assert sorted(on_proxy) == ["docker-proxy", "worker"]
    assert BASE["networks"]["docker_proxy"] == {"internal": True}


def test_clone_network_is_named_and_isolates_containers_from_each_other():
    clone = BASE["networks"]["clone"]
    assert clone["name"] == "devpilot-clone"
    assert clone["driver_opts"]["com.docker.network.bridge.enable_icc"] == "false"
    assert env_of(SERVICES["worker"])["SANDBOX_CLONE_NETWORK"] == "devpilot-clone"


def test_no_privileged_anywhere():
    for name, svc in SERVICES.items():
        assert not svc.get("privileged"), name
        assert "cap_add" not in svc, name
        assert svc.get("pid") != "host" and svc.get("network_mode") != "host", name
        assert not svc.get("devices"), name
    text = BASE_PATH.read_text(encoding="utf-8") + OVERRIDE_PATH.read_text(encoding="utf-8")
    assert "privileged: true" not in text and "--privileged" not in text


def test_no_privileged_flag_anywhere_in_the_code_base():
    offenders = []
    for root in ("apps/api/app", "apps/api/scripts", "infra", "packages/analyzer/src"):
        for path in (REPO_ROOT / root).rglob("*"):
            if path.is_file() and path.suffix in {".py", ".sh", ".yml", ".yaml", ".Dockerfile", ""}:
                for n, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    code = line.split("#", 1)[0]
                    if re.search(r"--privileged|privileged\s*[:=]\s*(true|True)|CAP_SYS_ADMIN", code):
                        offenders.append(f"{path.relative_to(REPO_ROOT)}:{n}")
    assert not offenders, offenders


def test_proxy_is_hardened_and_documented_as_the_root_exception():
    proxy = SERVICES["docker-proxy"]
    assert proxy["read_only"] is True and proxy["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in proxy["security_opt"]
    assert "user" not in proxy  # the documented exception: it runs as root inside the image
    text = BASE_PATH.read_text(encoding="utf-8")
    assert "Documented exception" in text and "NOT by request body" in text.replace("\n# ", " ")


@pytest.mark.parametrize("name", ["sandbox-net", "beat", "docker-proxy"])
def test_long_running_helpers_drop_all_capabilities(name):
    assert SERVICES[name]["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in SERVICES[name]["security_opt"]


def test_sandbox_images_are_built_by_compose_and_the_worker_waits_for_them():
    assert SERVICES["cloner-image"]["image"] == "devpilot-cloner:latest"
    assert SERVICES["analyzer-image"]["image"] == "devpilot-analyzer:latest"
    deps = SERVICES["worker"]["depends_on"]
    for name in ("cloner-image", "analyzer-image"):
        assert deps[name]["condition"] == "service_completed_successfully"
        assert SERVICES[name]["network_mode"] == "none"
    assert env_of(SERVICES["worker"])["SANDBOX_CLONER_IMAGE"] == "devpilot-cloner:latest"
    assert env_of(SERVICES["worker"])["SANDBOX_ANALYZER_IMAGE"] == "devpilot-analyzer:latest"


def test_the_clone_network_exists_because_an_anchor_service_uses_it():
    assert SERVICES["sandbox-net"]["networks"] == ["clone"]


def test_the_github_token_goes_to_the_worker_only():
    holders = [n for n, s in SERVICES.items() if "GITHUB_PREFLIGHT_TOKEN" in env_of(s)]
    assert holders == ["worker"]


# --- SANDBOX_STRICT_HOSTS: fail-safe in the base file, relaxed only in the dev override -----------


def test_base_compose_never_disables_strict_hosts():
    text = BASE_PATH.read_text(encoding="utf-8")
    assert not re.search(r"SANDBOX_STRICT_HOSTS\s*[:=]\s*[\"']?0", text)
    for name, svc in SERVICES.items():
        assert env_of(svc).get("SANDBOX_STRICT_HOSTS", "1") != "0", name
    assert env_of(SERVICES["worker"])["SANDBOX_STRICT_HOSTS"] == "1"


def test_only_the_dev_override_may_relax_strict_hosts_and_only_for_the_worker():
    assert set(OVERRIDE["services"]) == {"worker"}
    assert env_of(OVERRIDE["services"]["worker"]) == {"SANDBOX_STRICT_HOSTS": "0"}
    assert "DEV ONLY" in OVERRIDE_PATH.read_text(encoding="utf-8")


def test_dev_script_uses_the_override_and_a_strict_variant_exists():
    import json

    scripts = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))["scripts"]
    assert "docker-compose.override.yml" in scripts["up:app"]
    assert "override" not in scripts["up:app:strict"]


def test_strict_default_is_also_the_default_in_env_example():
    assert "SANDBOX_STRICT_HOSTS=0" not in (REPO_ROOT / ".env.example").read_text(encoding="utf-8")


def test_worker_concurrency_is_the_sandbox_ceiling_setting():
    """celery -c is what actually caps parallel sandboxes per worker: it must follow the setting."""
    from app.core.config import Settings

    command = SERVICES["worker"]["command"]
    value = command[command.index("-c") + 1]
    assert value == "${SANDBOX_MAX_CONCURRENT:-" + str(Settings().sandbox_max_concurrent) + "}"


# --- migrations run ONCE, in the one-shot `migrate` service -----------------------------------------


def test_migrate_is_a_one_shot_that_waits_for_a_healthy_postgres():
    migrate = SERVICES["migrate"]
    assert migrate["command"] == ["alembic", "upgrade", "head"]
    assert migrate["restart"] == "no"
    assert migrate["depends_on"] == {"postgres": {"condition": "service_healthy"}}
    assert SERVICES["postgres"]["healthcheck"]["test"]  # the condition above needs one
    assert migrate["build"] == SERVICES["api"]["build"]  # the same image as api/worker/beat


@pytest.mark.parametrize("name", ["api", "worker", "beat"])
def test_api_worker_and_beat_wait_for_migrate_to_complete_successfully(name):
    deps = SERVICES[name]["depends_on"]
    assert deps["migrate"] == {"condition": "service_completed_successfully"}


def test_migrate_is_the_only_place_that_runs_alembic_upgrade():
    holders = [n for n, s in SERVICES.items() if "alembic" in " ".join(map(str, s.get("command", [])))
               or "alembic" in " ".join(map(str, s.get("entrypoint", [])))]
    assert holders == ["migrate"]
    dockerfile = (REPO_ROOT / "infra/docker/api.Dockerfile").read_text(encoding="utf-8")
    cmd_lines = [ln for ln in dockerfile.splitlines() if ln.startswith(("CMD", "ENTRYPOINT"))]
    assert cmd_lines and not any("alembic" in ln for ln in cmd_lines)  # no hidden second migration


def test_migrate_is_on_the_default_network_only_and_hardened_like_beat():
    migrate = SERVICES["migrate"]
    assert "networks" not in migrate  # default network; in particular not docker_proxy
    assert "DOCKER_HOST" not in env_of(migrate) and not volumes_of(migrate)
    assert migrate["read_only"] is True and migrate["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in migrate["security_opt"]


def test_the_dev_override_cannot_break_the_migrate_chain():
    for name, svc in OVERRIDE["services"].items():
        assert not {"command", "entrypoint", "depends_on", "profiles"} & set(svc), name
    assert "migrate" not in OVERRIDE["services"]
