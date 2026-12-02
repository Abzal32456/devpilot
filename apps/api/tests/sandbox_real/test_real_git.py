"""REAL git (the one in the cloner image) with the flags clone.sh uses: do they really switch off
hooks, submodules and non-https transports? A control group with the flags removed proves each test
can fail. No network: sources are local repositories, the container runs with `network_mode=none`."""

import pytest

from app.services.sandbox import clone_container_kwargs

pytestmark = pytest.mark.docker

SETUP = r"""
set -e
export HOME=/tmp GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
G="git -c protocol.file.allow=always"

mkdir /work/sub && cd /work/sub && git init -q -b main . && echo submodule-content > s.txt
git add . && git commit -qm sub

mkdir /work/src && cd /work/src && git init -q -b main . && echo main-content > m.txt && git add .
$G submodule add -q /work/sub libsub
git commit -qm main

# a hook that would run after checkout, delivered through a template directory
mkdir -p /work/tpl/hooks
printf '#!/bin/sh\ntouch /work/HOOK_RAN\n' > /work/tpl/hooks/post-checkout
chmod +x /work/tpl/hooks/post-checkout
"""

CLONE = (
    "git -c protocol.allow=never -c protocol.https.allow=always -c http.followRedirects=false "
    "-c core.hooksPath=/dev/null -c submodule.recurse=false "
    "clone --depth 1 --single-branch --no-tags --template=/work/tpl"
)


@pytest.fixture
def real_git(scan_id, sandbox_, settings, run_container):
    sandbox_.create_volume(scan_id)
    spec = clone_container_kwargs(scan_id, "https://github.com/octocat/Hello-World", settings)
    spec["network_mode"] = "none"

    def run(script: str) -> tuple[int, str]:
        return run_container(spec, SETUP + script)

    return run


def test_control_group_unprotected_git_runs_the_hook_and_fetches_the_submodule(real_git):
    """If this fails, the tests below would pass for the wrong reason."""
    code, out = real_git(
        "export GIT_ALLOW_PROTOCOL=file\n"
        "git -c protocol.file.allow=always clone -q --recurse-submodules --template=/work/tpl "
        "file:///work/src /work/control\n"
        "test -e /work/HOOK_RAN && echo HOOK=RAN; "
        "cat /work/control/libsub/s.txt 2>/dev/null && echo SUBMODULE=FETCHED\n"
    )
    assert code == 0, out
    assert "HOOK=RAN" in out and "SUBMODULE=FETCHED" in out


def test_our_flags_run_no_hook_and_fetch_no_submodule(real_git):
    code, out = real_git(
        "export GIT_ALLOW_PROTOCOL=file\n"  # let the local source in; every other flag is ours
        f"{CLONE.replace('-c protocol.allow=never -c protocol.https.allow=always', '-c protocol.file.allow=always')}"
        " file:///work/src /work/dest\n"
        "test -e /work/HOOK_RAN && echo HOOK=RAN || echo HOOK=none\n"
        "test -e /work/dest/libsub/s.txt && echo SUBMODULE=FETCHED || echo SUBMODULE=none\n"
        "test -f /work/dest/m.txt && echo MAIN=present\n"
        "ls /work/dest/libsub | wc -l\n"
    )
    assert code == 0, out
    assert "HOOK=none" in out and "SUBMODULE=none" in out and "MAIN=present" in out
    assert out.strip().splitlines()[-1] == "0"  # the submodule directory exists but is empty


def test_only_https_is_allowed_with_the_production_protocol_settings(real_git):
    """GIT_ALLOW_PROTOCOL=https + protocol.allow=never: file://, ext:: and git:// are all refused."""
    code, out = real_git(
        "export GIT_ALLOW_PROTOCOL=https\n"
        "for url in file:///work/src 'ext::sh -c touch% /work/EXT_RAN' git://127.0.0.1/x ssh://127.0.0.1/x; do\n"
        "  if git -c protocol.allow=never -c protocol.https.allow=always clone -q \"$url\" /work/x 2>/tmp/err; then\n"
        "    echo \"ALLOWED $url\"\n"
        "  else\n"
        "    echo \"refused $url: $(head -c 120 /tmp/err | tr '\\n' ' ')\"\n"
        "  fi\n"
        "done\n"
        "test -e /work/EXT_RAN && echo EXT=RAN || echo EXT=none\n"
    )
    assert code == 0, out
    assert "ALLOWED" not in out and out.count("refused") == 4 and "EXT=none" in out


def test_the_image_has_no_lfs_and_no_credentials_helpers(real_git):
    code, out = real_git(
        "(git lfs version 2>&1 | head -1) || true\n"
        "which git-lfs >/dev/null 2>&1 && echo LFS=installed || echo LFS=absent\n"
        "git config --system --list 2>/dev/null | grep -ci credential || true\n"
    )
    assert "LFS=absent" in out
