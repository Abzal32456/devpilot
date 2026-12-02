"""The sandbox contract, pinned: container specs (golden), URL validation, limits, clone.sh, images.

These are the unit-level guards for "what we ask Docker to create". Whether Docker really applies
it is checked against a real daemon in tests/docker/.
"""

import json
import re
import uuid
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.models import ErrorCode
from app.services import sandbox
from app.services.sandbox import (
    InvalidRepoUrl,
    SandboxError,
    analyze_container_kwargs,
    clone_container_kwargs,
    parse_analysis,
    parse_github_url,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SCAN = uuid.UUID("11111111-2222-3333-4444-555555555555")
VOL = f"devpilot-scan-{SCAN}"


@pytest.fixture
def settings():
    return get_settings().model_copy(
        update={
            "sandbox_cloner_image": "devpilot-cloner:latest",
            "sandbox_analyzer_image": "devpilot-analyzer:latest",
            "sandbox_clone_network": "devpilot-clone",
            "sandbox_strict_hosts": True,
        }
    )


# --- golden specs: every security-relevant field written out by hand ------------------------

COMMON = {
    "user": "1000:1000",
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges:true"],
    "read_only": True,
    "init": True,
    "nano_cpus": 1_000_000_000,
    "pids_limit": 256,
    "tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"},
}


def test_clone_container_spec_is_exactly_this(settings):
    assert clone_container_kwargs(SCAN, "https://github.com/octocat/Hello-World", settings) == {
        **COMMON,
        "image": "devpilot-cloner:latest",
        "name": f"devpilot-clone-{SCAN}",
        "entrypoint": ["/usr/local/bin/clone.sh"],
        "environment": {
            "REPO_URL": "https://github.com/octocat/Hello-World",
            "SCAN_ID": str(SCAN),
            "MAX_REPO_KB": "204800",
            "MAX_FILES": "20000",
            "CLONE_TIMEOUT_S": "280",
            "SANDBOX_STRICT_HOSTS": "1",
        },
        "network_mode": "devpilot-clone",
        "mem_limit": "512m",
        "memswap_limit": "512m",
        "volumes": {VOL: {"bind": "/work", "mode": "rw"}},
        "labels": {
            "devpilot.managed": "true",
            "devpilot.scan_id": str(SCAN),
            "devpilot.role": "clone",
        },
    }


def test_analyze_container_spec_is_exactly_this(settings):
    assert analyze_container_kwargs(SCAN, settings) == {
        **COMMON,
        "image": "devpilot-analyzer:latest",
        "name": f"devpilot-analyze-{SCAN}",
        "entrypoint": ["python", "-m", "devpilot_analyzer.scan"],
        "command": ["/work/repo", "/work/meta.json"],
        "network_mode": "none",
        "mem_limit": "1g",
        "memswap_limit": "1g",
        "volumes": {VOL: {"bind": "/work", "mode": "ro"}},
        "labels": {
            "devpilot.managed": "true",
            "devpilot.scan_id": str(SCAN),
            "devpilot.role": "analyze",
        },
    }


@pytest.mark.parametrize("role", ["clone", "analyze"])
def test_specs_never_contain_anything_that_widens_the_sandbox(settings, role):
    kw = (
        clone_container_kwargs(SCAN, "https://github.com/o/r", settings)
        if role == "clone"
        else analyze_container_kwargs(SCAN, settings)
    )
    forbidden = {
        "privileged", "cap_add", "devices", "pid_mode", "ipc_mode", "userns_mode", "cgroupns",
        "extra_hosts", "dns", "ports", "mounts", "volumes_from", "sysctls", "security_opt_unconfined",
    }
    assert not forbidden & set(kw)
    assert "unconfined" not in json.dumps(kw)
    assert "docker.sock" not in json.dumps(kw)


def test_no_secret_reaches_the_clone_container(settings):
    settings = settings.model_copy(update={"github_preflight_token": "ghp_TOPSECRETTOKEN"})
    env = clone_container_kwargs(SCAN, "https://github.com/o/r", settings)["environment"]
    blob = json.dumps(env).lower()
    assert "ghp_" not in blob and "token" not in blob and "secret" not in blob
    assert "jwt" not in blob and "password" not in blob
    assert set(env) == {
        "REPO_URL", "SCAN_ID", "MAX_REPO_KB", "MAX_FILES", "CLONE_TIMEOUT_S", "SANDBOX_STRICT_HOSTS",
    }


@pytest.mark.parametrize("strict,expected", [(True, "1"), (False, "0")])
def test_strict_hosts_is_passed_through(settings, strict, expected):
    s = settings.model_copy(update={"sandbox_strict_hosts": strict})
    env = clone_container_kwargs(SCAN, "https://github.com/o/r", s)["environment"]
    assert env["SANDBOX_STRICT_HOSTS"] == expected


def test_strict_hosts_defaults_to_on_without_any_environment(monkeypatch):
    """Fail-safe: nothing configured -> the check is ON."""
    from app.core.config import Settings

    monkeypatch.delenv("SANDBOX_STRICT_HOSTS", raising=False)
    assert Settings(_env_file=None).sandbox_strict_hosts is True


def test_repo_url_in_spec_is_canonicalised_and_validated(settings):
    kw = clone_container_kwargs(SCAN, "https://github.com/octocat/Hello-World.git/", settings)
    assert kw["environment"]["REPO_URL"] == "https://github.com/octocat/Hello-World"
    with pytest.raises(InvalidRepoUrl):
        clone_container_kwargs(SCAN, "https://evil.example/x/y", settings)


# --- URL validation table -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/octocat/Hello-World", ("octocat", "Hello-World")),
        ("https://github.com/octocat/Hello-World/", ("octocat", "Hello-World")),
        ("https://github.com/octocat/Hello-World.git", ("octocat", "Hello-World")),
        ("https://github.com/a/b", ("a", "b")),
        ("https://github.com/a-b/.github", ("a-b", ".github")),
        ("https://github.com/user123/my_repo.js", ("user123", "my_repo.js")),
    ],
)
def test_valid_github_urls(url, expected):
    assert parse_github_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/o/r",  # not https
        "HTTPS://github.com/o/r",
        "https://GitHub.com/o/r",
        "https://github.com.evil.com/o/r",
        "https://evil.com/github.com/o/r",
        "https://github.com@evil.com/o/r",
        "https://user:pw@github.com/o/r",
        "https://github.com:443/o/r",
        "https://github.com:8080/o/r",
        "https://127.0.0.1/o/r",
        "https://localhost/o/r",
        "https://169.254.169.254/latest/meta-data",
        "https://host.docker.internal/o/r",
        "git://github.com/o/r",
        "ssh://git@github.com/o/r",
        "git@github.com:o/r.git",
        "file:///etc/passwd",
        "ext::sh -c id",
        "-u./evil",
        "--upload-pack=evil",
        "https://github.com/o",  # no repo
        "https://github.com/o/r/tree/main",  # extra path
        "https://github.com/o/r?x=1",
        "https://github.com/o/r#frag",
        "https://github.com/o/r r",
        "https://github.com/o/r\n",
        "https://github.com/o/r\x00",
        "https://github.com//r",
        "https://github.com/o/..",
        "https://github.com/o/.",
        "https://github.com/-o/r",  # owner cannot start with a dash
        "https://github.com/o-/r",  # ... or end with one
        "https://github.com/o--p/r",
        "https://github.com/o/-r",
        "https://github.com/o/r.git.git",
        "https://github.com/" + "a" * 40 + "/r",  # owner too long
        "https://github.com/o/" + "r" * 101,  # name too long
        "https://github.com/о/r",  # Cyrillic 'о'
        "https://github.com/o/r%2f..",
        "",
        " https://github.com/o/r",
    ],
)
def test_invalid_urls_are_refused(url):
    with pytest.raises(InvalidRepoUrl):
        parse_github_url(url)


def test_non_string_url_is_refused():
    with pytest.raises(InvalidRepoUrl):
        parse_github_url(None)  # type: ignore[arg-type]


# --- limits / timeouts ------------------------------------------------------------------------------


def test_timeouts_and_resource_limits_match_the_spec():
    assert sandbox.CLONE_TIMEOUT_S == 300 and sandbox.ANALYZE_TIMEOUT_S == 600
    assert sandbox.CLONE_SHELL_TIMEOUT_S < sandbox.CLONE_TIMEOUT_S  # layer 1 fires first
    assert sandbox.SCAN_TASK_TIME_LIMIT_S > sandbox.CLONE_TIMEOUT_S + sandbox.ANALYZE_TIMEOUT_S
    assert sandbox.SCAN_TASK_SOFT_TIME_LIMIT_S < sandbox.SCAN_TASK_TIME_LIMIT_S
    assert sandbox.HEARTBEAT_EVERY_S <= 30


def test_reaper_age_is_strictly_above_the_sum_of_all_timeouts():
    total = sandbox.CLONE_TIMEOUT_S + sandbox.ANALYZE_TIMEOUT_S + sandbox.REAPER_SLACK_S
    assert sandbox.REAPER_MIN_AGE_S == total == 1020
    assert sandbox.REAPER_AGE_S == 30 * 60
    assert sandbox.REAPER_AGE_S > sandbox.REAPER_MIN_AGE_S
    # ... and above the longest a Celery task may live, which already includes both timeouts
    assert sandbox.REAPER_AGE_S > sandbox.SCAN_TASK_TIME_LIMIT_S


def test_scan_heartbeat_interval_fits_the_takeover_threshold():
    from app.services.scans import RUNNING_STALE_AFTER

    assert sandbox.HEARTBEAT_EVERY_S * 3 <= RUNNING_STALE_AFTER.total_seconds()


def test_limits_agree_between_cloner_and_analyzer():
    from devpilot_analyzer import scan as analyzer

    assert analyzer.MAX_FILES == sandbox.MAX_FILES
    assert analyzer.MAX_TOTAL_BYTES == sandbox.MAX_REPO_BYTES
    assert analyzer.MAX_OUTPUT_BYTES == sandbox.MAX_ANALYZER_OUTPUT_BYTES == 64 * 1024 * 1024


def test_every_error_code_has_a_readable_message():
    assert set(sandbox.USER_MESSAGES) == set(ErrorCode)
    for message in sandbox.USER_MESSAGES.values():
        assert message and "Traceback" not in message and "\n" not in message


# --- clone.sh: the flags are the security (text test; real git is exercised in tests/docker) -------

CLONE_SH = (REPO_ROOT / "infra/docker/clone.sh").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "needle",
    [
        "export GIT_ALLOW_PROTOCOL=https",
        "-c http.followRedirects=false",
        "-c protocol.allow=never",
        "-c protocol.https.allow=always",
        "-c core.hooksPath=/dev/null",
        "-c submodule.recurse=false",
        "clone --depth 1 --single-branch --no-tags --",
        "export GIT_TERMINAL_PROMPT=0",
        "export GIT_CONFIG_NOSYSTEM=1",
        "sandbox breach attempt",
        "getent hosts host.docker.internal",
        'SANDBOX_STRICT_HOSTS" != "0"',
        "du -sk",
        "-type l",  # symlink check
        "readlink -f",
    ],
)
def test_clone_sh_contains_the_required_protections(needle):
    assert needle in CLONE_SH


@pytest.mark.parametrize(
    "needle",
    ["--recurse-submodules", "submodule update", "submodule init", "git lfs", "lfs pull", "hook run",
     "--no-verify", "eval ", "sudo", "--mirror"],
)
def test_clone_sh_never_contains_dangerous_commands(needle):
    code = "\n".join(line for line in CLONE_SH.splitlines() if not line.lstrip().startswith("#"))
    assert needle not in code


def test_clone_sh_watchdog_intervals():
    """du every 10 s during the first minute, every 30 s afterwards."""
    assert "next_check=10" in CLONE_SH
    assert re.search(r'-lt 60 \]; then next_check=\$\(\(elapsed \+ 10\)\); else next_check=\$\(\(elapsed \+ 30\)\)', CLONE_SH)


def test_clone_sh_strict_hosts_check_precedes_any_network_use():
    assert CLONE_SH.index("getent hosts") < CLONE_SH.index("git \\")


# --- images -----------------------------------------------------------------------------------------


def dockerfile(name: str) -> str:
    """Instructions only (comments may legitimately say 'no tini')."""
    raw = (REPO_ROOT / f"infra/docker/{name}.Dockerfile").read_text(encoding="utf-8")
    return "\n".join(ln for ln in raw.splitlines() if not ln.lstrip().startswith("#"))


@pytest.mark.parametrize("name", ["cloner", "analyzer", "api"])
def test_dockerfiles_run_as_uid_1000_without_tini(name):
    text = dockerfile(name)
    assert re.search(r"^USER 1000:1000$", text, re.M)
    assert "tini" not in text.lower()
    assert "--privileged" not in text


def test_cloner_image_has_no_lfs_and_analyzer_image_has_no_git():
    assert "lfs" not in dockerfile("cloner").lower()
    assert "git" not in dockerfile("analyzer").lower()


# --- analyzer output parsing (untrusted input) -----------------------------------------------------


def line(**kw) -> bytes:
    return json.dumps(kw).encode()


def good_lines():
    return [
        line(type="file", path="a.py", sha256="a" * 64, size=3, is_binary=False),
        line(type="file", path="b.bin", sha256="b" * 64, size=5, is_binary=True),
        line(type="summary", file_count=2, total_bytes=8, commit_sha="c" * 40,
             default_branch="main", warnings=["w"]),
    ]


def test_parse_analysis_builds_a_scan_result():
    r = parse_analysis(good_lines())
    assert [f.path for f in r.files] == ["a.py", "b.bin"] and r.files[1].is_binary
    assert (r.commit_sha, r.default_branch, r.warnings, r.total_bytes) == ("c" * 40, "main", ["w"], 8)


@pytest.mark.parametrize(
    "code,expected",
    [("too_large", ErrorCode.TOO_LARGE), ("too_many_files", ErrorCode.TOO_MANY_FILES),
     ("empty_repository", ErrorCode.EMPTY_REPOSITORY), ("whatever", ErrorCode.ANALYZE_FAILED)],
)
def test_parse_analysis_maps_error_lines(code, expected):
    with pytest.raises(SandboxError) as exc:
        parse_analysis([line(type="error", code=code, message="x")])
    assert exc.value.code == expected


@pytest.mark.parametrize(
    "lines",
    [
        [],  # no summary
        [b"not json"],
        [line(type="file", path="a\x00b", sha256="a" * 64, size=1), line(type="summary")],  # NUL
        [line(type="file", path="a", sha256="nothex", size=1), line(type="summary")],
        [line(type="file", path="a", sha256="a" * 64, size=-1), line(type="summary")],
        [line(type="file", path="p" * 1025, sha256="a" * 64, size=1), line(type="summary")],
        [line(type="file", sha256="a" * 64, size=1), line(type="summary")],  # missing path
        [line(type="weird"), line(type="summary")],
        [line(type="summary", commit_sha="x" * 41)],  # too long for the column
    ],
)
def test_parse_analysis_rejects_malformed_output(lines):
    with pytest.raises(SandboxError) as exc:
        parse_analysis(lines)
    assert exc.value.code == ErrorCode.ANALYZE_FAILED
