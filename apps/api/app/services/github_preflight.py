"""Best-effort check of a repository through the GitHub API BEFORE spending a container on it.

Runs in the worker (never in a sandbox container; the token never leaves this process). It can only
turn an obviously doomed scan into a fast, readable error. Every failure to ask (rate limit,
network, odd answer) is ignored: the sandbox applies the real limits anyway.

Hardening, each pinned by a test against a real local HTTP server:
* redirects are NEVER followed (urllib would forward the Authorization header to the new location);
* the whole body must arrive within BODY_DEADLINE_S (a per-recv socket timeout alone lets a server
  keep a worker busy by dripping one byte at a time);
* nothing about the token is ever logged.
"""

import json
import logging
import time
import urllib.error
import urllib.request

from app.models import ErrorCode
from app.services.sandbox import MAX_REPO_BYTES, SandboxError

log = logging.getLogger("devpilot.preflight")

API = "https://api.github.com/repos/{owner}/{name}"
REQUEST_TIMEOUT_S = 5
BODY_DEADLINE_S = 10
MAX_BODY_BYTES = 1_000_000


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the 3xx surfaces as an HTTPError and is treated like any failure to ask


_default_opener = urllib.request.build_opener(_NoRedirect).open


def _read_body(resp) -> bytes:
    deadline = time.monotonic() + BODY_DEADLINE_S
    body = b""
    while len(body) < MAX_BODY_BYTES:
        if time.monotonic() > deadline:
            raise TimeoutError("preflight body too slow")
        # read1: whatever has arrived (one recv). read(n) would block until n bytes are there.
        chunk = resp.read1(min(65536, MAX_BODY_BYTES - len(body)))
        if not chunk:
            break
        body += chunk
    return body


def preflight(
    owner: str, name: str, token: str | None, *, opener=_default_opener, api: str = API
) -> None:
    request = urllib.request.Request(
        api.format(owner=owner, name=name),
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "devpilot-preflight",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
    )
    try:
        with opener(request, timeout=REQUEST_TIMEOUT_S) as resp:
            data = json.loads(_read_body(resp))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise SandboxError(ErrorCode.NOT_FOUND_OR_PRIVATE) from exc
        limited = exc.code == 429 or exc.headers.get("X-RateLimit-Remaining") == "0"
        log.info("preflight skipped: HTTP %s%s", exc.code, " (rate limited)" if limited else "")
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
