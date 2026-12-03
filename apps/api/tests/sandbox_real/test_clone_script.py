"""clone.sh inside the REAL cloner image, started with the REAL container spec.

Real git is never used against the network here: a FAKE `git` (a script put first on PATH through a
read-only volume) acts out scenarios, so every outcome is deterministic. It also records its own
arguments and environment, which proves WHICH flags the script really passes.
"""

import time
import uuid

import pytest

from app.services.sandbox import clone_container_kwargs

pytestmark = pytest.mark.docker

URL = "https://github.com/octocat/Hello-World"
SHA = "0123456789abcdef0123456789abcdef01234567"

FAKE_GIT = r"""#!/bin/sh
{
  echo "ARGS: $*"
  echo "ENV GIT_ALLOW_PROTOCOL=${GIT_ALLOW_PROTOCOL:-} GIT_TERMINAL_PROMPT=${GIT_TERMINAL_PROMPT:-} HOME=${HOME:-}"
  env | grep -iE 'token|secret|password' | sed 's/^/LEAK: /'
} >> /work/git-calls.log 2>&1

case "$*" in
  *rev-parse*) echo "0123456789abcdef0123456789abcdef01234567"; exit 0 ;;
  *symbolic-ref*) echo "main"; exit 0 ;;
esac

for dest; do :; done   # the destination is the last argument of `git clone`
case "${FAKE_SCENARIO:-normal}" in
  normal)
    mkdir -p "$dest/.git" "$dest/src"; echo "print(1)" > "$dest/src/a.py"; echo hi > "$dest/README.md" ;;
  empty)
    mkdir -p "$dest/.git" ;;
  auth)
    echo "fatal: could not read Username for 'https://github.com': terminal prompts disabled" >&2; exit 128 ;;
  notfound)
    echo "remote: Repository not found." >&2; echo "fatal: repository 'x' not found" >&2; exit 128 ;;
  netfail)
    echo "fatal: unable to access 'https://github.com/x/': Could not resolve host: github.com" >&2; exit 128 ;;
  hang)
    mkdir -p "$dest/.git"; sleep 600 ;;
  big)
    mkdir -p "$dest/.git"; dd if=/dev/zero of="$dest/big.bin" bs=1024 count=3000 2>/dev/null ;;
  big_and_hang)
    mkdir -p "$dest/.git"; dd if=/dev/zero of="$dest/big.bin" bs=1024 count=3000 2>/dev/null; sleep 600 ;;
  many)
    mkdir -p "$dest/.git" "$dest/d"; i=0; while [ $i -lt 60 ]; do echo x > "$dest/d/f$i"; i=$((i+1)); done ;;
  symlinks)
    mkdir -p "$dest/.git" "$dest/sub"; echo real > "$dest/real.txt"; echo deep > "$dest/sub/deep.txt"
    ln -s real.txt "$dest/link_inside.txt"
    ln -s sub "$dest/link_dir_inside"
    ln -s /etc/passwd "$dest/link_abs_outside"
    ln -s ../../etc/passwd "$dest/link_rel_outside"
    ln -s /etc "$dest/link_dir_outside"
    ln -s /work "$dest/link_to_work"
    ln -s /work/repo "$dest/sub/link_to_root"
    ln -s ../../../etc/shadow "$dest/sub/link_deep_outside" ;;
esac
exit 0
"""


@pytest.fixture
def run_clone(docker_client, settings, scan_id, sandbox_):
    """run_clone(scenario, **env) -> (exit_code, output, volume_name). Always the real spec."""
    sandbox_.create_volume(scan_id)
    bin_volume = f"devpilot-fakebin-{scan_id}"
    docker_client.volumes.create(name=bin_volume, labels={"devpilot.managed": "true"})

    # install the fake git as root in a throw-away helper container (test tooling, not the sandbox)
    helper = docker_client.containers.create(
        image=settings.sandbox_cloner_image, user="root",
        entrypoint=["/bin/sh", "-c", 'printf "%s" "$SCRIPT" > /fakebin/git && chmod 755 /fakebin/git'],
        environment={"SCRIPT": FAKE_GIT}, volumes={bin_volume: {"bind": "/fakebin", "mode": "rw"}},
        network_mode="none", labels={"devpilot.managed": "true"},
    )
    helper.start()
    assert helper.wait()["StatusCode"] == 0
    helper.remove(force=True)

    def run(scenario: str, *, strict: bool = False, extra_hosts=None, **env) -> tuple[int, str]:
        s = settings.model_copy(update={"sandbox_strict_hosts": strict})
        kwargs = clone_container_kwargs(scan_id, URL, s)
        kwargs["name"] = f"devpilot-clone-{scan_id}-{uuid.uuid4().hex[:6]}"
        kwargs["environment"] = {
            **kwargs["environment"],
            "PATH": "/fakebin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "FAKE_SCENARIO": scenario,
            **env,
        }
        kwargs["volumes"] = {**kwargs["volumes"], bin_volume: {"bind": "/fakebin", "mode": "ro"}}
        if extra_hosts:
            kwargs["extra_hosts"] = extra_hosts
        container = docker_client.containers.create(**kwargs)
        try:
            container.start()
            code = container.wait(timeout=120)["StatusCode"]
            return code, container.logs(stdout=True, stderr=True).decode("utf-8", "replace")
        finally:
            container.remove(force=True)

    yield run
    docker_client.volumes.get(bin_volume).remove(force=True)


@pytest.fixture
def read_volume(docker_client, settings, scan_id):
    """read_volume(shell) -> output: inspect the scan volume through a throw-away reader."""

    def read(script: str) -> str:
        c = docker_client.containers.create(
            image=settings.sandbox_cloner_image, entrypoint=["/bin/sh", "-c"], command=[script],
            volumes={f"devpilot-scan-{scan_id}": {"bind": "/work", "mode": "ro"}}, network_mode="none",
        )
        try:
            c.start()
            c.wait(timeout=60)
            return c.logs(stdout=True, stderr=True).decode()
        finally:
            c.remove(force=True)

    return read


# --- outcomes ---------------------------------------------------------------------------------------


def test_successful_clone_writes_the_checkout_and_validated_metadata(run_clone, read_volume):
    code, out = run_clone("normal")
    assert code == 0, out
    listing = read_volume("cd /work && find repo -type f | sort && cat meta.json")
    assert "repo/src/a.py" in listing and "repo/README.md" in listing
    assert f'"commit_sha":"{SHA}"' in listing and '"default_branch":"main"' in listing


@pytest.mark.parametrize(
    "scenario,expected",
    [("auth", 11), ("notfound", 11), ("netfail", 12)],
    ids=["auth-prompt", "not-found", "network-failure"],
)
def test_git_failures_are_classified(run_clone, scenario, expected):
    code, out = run_clone(scenario)
    assert code == expected, out


def test_hung_git_is_killed_by_the_shell_timeout(run_clone):
    started = time.monotonic()
    code, out = run_clone("hang", CLONE_TIMEOUT_S="3")
    assert code == 13, out
    assert time.monotonic() - started < 40  # nowhere near git's 600 s sleep


def test_oversized_checkout_is_caught_after_the_clone(run_clone):
    code, out = run_clone("big", MAX_REPO_KB="1024")
    assert code == 20 and "limit" in out


def test_oversized_checkout_is_caught_WHILE_git_is_still_running(run_clone):
    """The watchdog (du every 10 s), not the post-clone check: git never finishes here."""
    started = time.monotonic()
    code, out = run_clone("big_and_hang", MAX_REPO_KB="1024", CLONE_TIMEOUT_S="120")
    assert code == 20, out
    assert "clone aborted: too_large" in out
    assert 9 <= time.monotonic() - started < 60  # first check at the 10 s tick, long before 120 s


def test_too_many_files(run_clone):
    code, out = run_clone("many", MAX_FILES="20")
    assert code == 21, out


def test_symlinks_that_leave_the_checkout_are_removed_and_inside_ones_kept(run_clone, read_volume):
    code, out = run_clone("symlinks")
    assert code == 0, out
    assert "removed 6 symlinks pointing outside the repository" in out
    left = read_volume("cd /work/repo && find . -path ./.git -prune -o -type l -print | sort")
    assert left.split() == ["./link_dir_inside", "./link_inside.txt"]


def test_empty_repository_still_clones_and_is_left_to_the_analyzer(run_clone):
    code, out = run_clone("empty")
    assert code == 0, out


# --- what git is actually asked to do -----------------------------------------------------------------


def test_git_really_receives_every_protective_flag(run_clone, read_volume):
    code, out = run_clone("normal")
    assert code == 0, out
    log = read_volume("cat /work/git-calls.log")
    clone_line = next(line for line in log.splitlines() if line.startswith("ARGS:") and " clone " in line)

    for flag in ("clone", "--depth 1", "--single-branch", "--no-tags", "-c http.followRedirects=false",
                 "-c protocol.allow=never", "-c protocol.https.allow=always",
                 "-c core.hooksPath=/dev/null", "-c submodule.recurse=false", f"-- {URL} /work/repo"):
        assert flag in clone_line, f"missing {flag!r} in: {clone_line}"
    for forbidden in ("--recurse-submodules", "--mirror", "--no-checkout=false", "lfs"):
        assert forbidden not in clone_line

    assert "GIT_ALLOW_PROTOCOL=https" in log and "GIT_TERMINAL_PROMPT=0" in log
    assert "LEAK:" not in log  # no token/secret/password variable in git's environment


def test_no_git_command_other_than_clone_and_two_read_only_queries_is_run(run_clone, read_volume):
    run_clone("normal")
    log = read_volume("cat /work/git-calls.log").splitlines()
    calls = [ln[6:] for ln in log if ln.startswith("ARGS: ")]
    kinds = []
    for c in calls:
        kinds.append("clone" if " clone " in c else "rev-parse" if "rev-parse" in c else
                     "symbolic-ref" if "symbolic-ref" in c else c)
    assert kinds == ["clone", "rev-parse", "symbolic-ref"]


# --- SANDBOX_STRICT_HOSTS -----------------------------------------------------------------------------


HOST_DOOR = {"host.docker.internal": "host-gateway"}  # makes the name resolve on any Docker host


def test_strict_hosts_aborts_when_the_docker_host_name_resolves(run_clone, read_volume):
    code, out = run_clone("normal", strict=True, extra_hosts=HOST_DOOR)
    assert code == 22 and "sandbox breach attempt" in out
    assert "no such file" in read_volume("cat /work/git-calls.log 2>&1").lower()  # git never ran


def test_strict_hosts_can_be_relaxed_explicitly_for_docker_desktop(run_clone):
    code, out = run_clone("normal", strict=False, extra_hosts=HOST_DOOR)
    assert code == 0, out


def test_a_non_github_url_is_refused_inside_the_container_too(run_clone):
    code, out = run_clone("normal", REPO_URL="https://evil.example/x/y")
    assert code == 12 and "refusing a URL" in out


# --- SANDBOX_STRICT_HOSTS per platform (the Linux CI runner and Docker Desktop differ) -----------------


@pytest.fixture
def daemon_is_docker_desktop(docker_client) -> bool:
    info = docker_client.info()
    desktop = "docker desktop" in info.get("OperatingSystem", "").lower()
    import os

    if os.environ.get("EXPECT_PLAIN_LINUX_DAEMON") == "1":  # set by CI: it must NOT be Desktop
        assert not desktop and info["OSType"] == "linux", info.get("OperatingSystem")
    return desktop


def test_strict_hosts_on_this_daemon_WITHOUT_extra_hosts(run_clone, daemon_is_docker_desktop):
    """The default (strict) setting, no extra_hosts: on a plain Linux daemon `host.docker.internal`
    does not exist, so the clone runs; Docker Desktop injects the name into every container, so
    strict mode refuses there (which is why dev needs the override file)."""
    code, out = run_clone("normal", strict=True)
    if daemon_is_docker_desktop:
        assert code == 22 and "sandbox breach attempt" in out, out
    else:
        assert code == 0, out


def test_strict_hosts_WITH_extra_hosts_is_refused_on_every_daemon(run_clone):
    """A deployment that maps host.docker.internal into the clone container (the usual Linux way:
    `extra_hosts: host.docker.internal:host-gateway`) must be stopped by strict mode."""
    code, out = run_clone("normal", strict=True, extra_hosts=HOST_DOOR)
    assert code == 22 and "sandbox breach attempt" in out, out


def test_relaxed_mode_WITH_extra_hosts_runs_on_every_daemon(run_clone):
    code, out = run_clone("normal", strict=False, extra_hosts=HOST_DOOR)
    assert code == 0, out


def test_the_name_really_resolves_when_mapped_and_really_does_not_when_not(
    docker_client, settings, run_container, daemon_is_docker_desktop
):
    """Ground truth for the three tests above, independent of clone.sh."""
    from app.services.sandbox import clone_container_kwargs

    probe = "getent hosts host.docker.internal >/dev/null 2>&1 && echo resolves || echo absent"
    spec = clone_container_kwargs(uuid.uuid4(), URL, settings)
    spec.pop("volumes")
    _, out = run_container(spec, probe)
    assert out.strip() == ("resolves" if daemon_is_docker_desktop else "absent")
    _, out = run_container({**spec, "extra_hosts": HOST_DOOR}, probe)
    assert out.strip() == "resolves"
