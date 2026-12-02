"""Best-effort check of a repository through the GitHub API BEFORE spending a container on it.

Runs in the worker (never in a sandbox container; the token never leaves this process). It can only
turn an obviously doomed scan into a fast, readable error. Every failure to ask (rate limit,
network, odd answer) is ignored: the sandbox applies the real limits anyway.
"""

import json
import logging
import urllib.error
import urllib.request

from app.models import ErrorCode
from app.services.sandbox import MAX_REPO_BYTES, SandboxError

log = logging.getLogger("devpilot.preflight")

API = "https://api.github.com/repos/{owner}/{name}"


def preflight(owner: str, name: str, token: str | None, *, opener=urllib.request.urlopen) -> None:
    request = urllib.request.Request(
        API.format(owner=owner, name=name),
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "devpilot-preflight",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
    )
    try:
        with opener(request, timeout=5) as resp:
            data = json.loads(resp.read(1_000_000))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise SandboxError(ErrorCode.NOT_FOUND_OR_PRIVATE) from exc
        log.info("preflight skipped: HTTP %s", exc.code)
        return
    except Exception as exc:  # network down, bad JSON, ...: not our business
        log.info("preflight skipped: %s", type(exc).__name__)
        return

    if not isinstance(data, dict):
        return
    if data.get("private") is True:
        raise SandboxError(ErrorCode.NOT_FOUND_OR_PRIVATE)
    size_kb = data.get("size")
    if isinstance(size_kb, int) and size_kb * 1024 > MAX_REPO_BYTES:
        raise SandboxError(ErrorCode.TOO_LARGE)
