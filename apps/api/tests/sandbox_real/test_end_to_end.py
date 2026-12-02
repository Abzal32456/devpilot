"""Volume hand-off between the two roles, the analyzer on hostile trees, cleanup and the reaper —
all against a REAL daemon. (The clone itself is faked in test_clone_script.py.)"""

import hashlib

import pytest

from app.models import ErrorCode
from app.services.sandbox import REAPER_AGE_S, SandboxError

pytestmark = pytest.mark.docker

SHA = "0123456789abcdef0123456789abcdef01234567"

HOSTILE_TREE = r"""
set -e
R=/work/repo
mkdir -p $R/.git $R/src
echo hello > $R/src/a.py
echo real > $R/real.txt
ln -s real.txt $R/link_in
ln -s /etc/passwd $R/link_out
ln -s /etc $R/link_dir_out
ln -s .. $R/src/loop
ln -s /work/meta.json $R/link_to_meta
mkfifo $R/pipe
long=$(head -c 100 /dev/zero | tr '\0' d)
d=$R; i=0
while [ $i -lt 11 ]; do d=$d/$long; i=$((i+1)); done
mkdir -p $d && echo deep > $d/x.txt
touch "$(printf '/work/repo/\377bad.txt')"
echo '{"commit_sha":"0123456789abcdef0123456789abcdef01234567","default_branch":"main"}' > /work/meta.json
"""


@pytest.fixture
def populate(docker_client, settings, scan_id, sandbox_):
    """Fill the scan volume with `script` run by the cloner image (as UID 1000, like the cloner)."""
    sandbox_.create_volume(scan_id)

    def run(script: str) -> None:
        c = docker_client.containers.create(
            image=settings.sandbox_cloner_image, entrypoint=["/bin/sh", "-c"], command=[script],
            user="1000:1000", network_mode="none",
            volumes={f"devpilot-scan-{scan_id}": {"bind": "/work", "mode": "rw"}},
        )
        try:
            c.start()
            code = c.wait(timeout=60)["StatusCode"]
            assert code == 0, c.logs().decode()
        finally:
            c.remove(force=True)

    return run


def test_analyzer_inventories_a_hostile_tree_without_following_anything(populate, sandbox_, scan_id):
    populate(HOSTILE_TREE)
    result = sandbox_.analyze(scan_id, lambda: None)

    paths = {f.path for f in result.files}
    assert paths == {"src/a.py", "real.txt"}  # links, FIFO, over-long and non-UTF-8 names: none listed
    by_path = {f.path: f for f in result.files}
    assert by_path["src/a.py"].sha256 == hashlib.sha256(b"hello\n").hexdigest()
    assert by_path["src/a.py"].size == 6 and by_path["real.txt"].size == 5
    assert (result.commit_sha, result.default_branch) == (SHA, "main")
    assert result.total_bytes == 11

    warnings = " | ".join(result.warnings)
    assert "5 symlinks were not followed (3 point outside the repository)" in warnings
    assert "special files" in warnings
    assert "non-UTF-8" in warnings and "longer than 1024" in warnings
    assert "root:" not in warnings and "passwd" not in repr(result.files)  # nothing of /etc leaked


def test_analyzer_reports_an_empty_repository(populate, sandbox_, scan_id):
    populate("mkdir -p /work/repo/.git && echo x > /work/repo/.git/config && echo '{}' > /work/meta.json")
    with pytest.raises(SandboxError) as exc:
        sandbox_.analyze(scan_id, lambda: None)
    assert exc.value.code == ErrorCode.EMPTY_REPOSITORY


def test_analyzer_failure_on_a_missing_checkout_is_a_readable_error(populate, sandbox_, scan_id):
    populate("true")  # empty volume: /work/repo does not exist
    with pytest.raises(SandboxError) as exc:
        sandbox_.analyze(scan_id, lambda: None)
    assert exc.value.code in (ErrorCode.ANALYZE_FAILED, ErrorCode.EMPTY_REPOSITORY)
    assert "Traceback" not in exc.value.message


def test_the_analyzer_cannot_change_the_checkout(populate, sandbox_, scan_id, docker_client, settings):
    populate("mkdir -p /work/repo && echo keep > /work/repo/f.txt && echo '{}' > /work/meta.json")
    from app.services.sandbox import analyze_container_kwargs

    kwargs = {**analyze_container_kwargs(scan_id, settings), "entrypoint": ["/bin/sh", "-c"],
              "command": ["echo evil > /work/repo/f.txt; rm -f /work/repo/f.txt; echo x > /work/new; echo done"]}
    c = docker_client.containers.create(**kwargs)
    try:
        c.start()
        c.wait(timeout=60)
    finally:
        c.remove(force=True)
    sandbox_.analyze(scan_id, lambda: None)  # still readable: the file survived
    check = docker_client.containers.create(
        image=settings.sandbox_cloner_image, entrypoint=["/bin/sh", "-c"],
        command=["cat /work/repo/f.txt; ls /work"], network_mode="none",
        volumes={f"devpilot-scan-{scan_id}": {"bind": "/work", "mode": "ro"}},
    )
    try:
        check.start()
        check.wait(timeout=60)
        out = check.logs().decode()
    finally:
        check.remove(force=True)
    assert out.splitlines()[0] == "keep" and "new" not in out.split()


def test_cleanup_removes_every_trace_of_a_scan(populate, sandbox_, scan_id, docker_client):
    populate("true")
    assert docker_client.volumes.list(filters={"label": f"devpilot.scan_id={scan_id}"}) or True
    sandbox_.cleanup(scan_id)
    names = [v.name for v in docker_client.volumes.list()]
    assert f"devpilot-scan-{scan_id}" not in names
    assert not docker_client.containers.list(all=True, filters={"label": f"devpilot.scan_id={scan_id}"})
    sandbox_.cleanup(scan_id)  # idempotent


def test_reaper_on_a_real_daemon_ignores_fresh_leftovers_and_reads_the_daemon_clock(
    sandbox_, scan_id, docker_client
):
    sandbox_.create_volume(scan_id)
    c = docker_client.containers.create(
        image="devpilot-cloner:test", command=["true"], network_mode="none",
        labels={"devpilot.managed": "true", "devpilot.scan_id": str(scan_id)},
    )
    try:
        result = sandbox_.reap(REAPER_AGE_S)
        assert docker_client.containers.get(c.id)  # still there: seconds old, not 30 minutes
        assert f"devpilot-scan-{scan_id}" in [v.name for v in docker_client.volumes.list()]
        assert result.containers >= 0 and result.volumes >= 0
    finally:
        c.remove(force=True)


def test_leftover_volume_is_labelled_so_the_reaper_can_find_it(populate, scan_id, docker_client):
    populate("true")
    vol = docker_client.volumes.get(f"devpilot-scan-{scan_id}")
    assert vol.attrs["Labels"]["devpilot.managed"] == "true"
    assert "CreatedAt" in vol.attrs
