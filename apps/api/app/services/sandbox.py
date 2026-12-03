"""Docker sandbox: where untrusted repositories are cloned and inspected.

The security of Phase 2 lives here, so everything that matters is a CONSTANT in this file (no
configuration can weaken it, except the one documented dev switch SANDBOX_STRICT_HOSTS):

* clone and analysis run in DIFFERENT containers; a per-scan named volume carries the checkout from
  one to the other (rw for the cloner, read-only for the analyzer) and is deleted afterwards;
* cloner: has network (it must reach github.com) but git runs with hooks, submodules, LFS and every
  non-https protocol switched off; limits 1 CPU / 512 MB / 5 min;
* analyzer: `network_mode=none`, read-only mount, limits 1 CPU / 1 GB / 10 min;
* both: non-root UID 1000, all capabilities dropped, no-new-privileges, read-only root filesystem,
  PID limit, `init` (docker-init reaps zombies and forwards signals; no tini needed);
* the worker talks to Docker only through the docker-socket-proxy. The proxy filters by method and
  path, NOT by request body, so protection against a privileged container rests on THIS file
  building HostConfig from constants. Nothing user-controlled reaches it except the repo URL, which
  is validated by `parse_github_url` and passed as an environment variable.
"""

import contextlib
import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from app.core.config import Settings
from app.models import ErrorCode
from app.services.scans import FileRow, ScanResult

log = logging.getLogger("devpilot.sandbox")

# --- limits ----------------------------------------------------------------------------------

CLONE_TIMEOUT_S = 300  # clone container, enforced by the worker (wait + kill)
ANALYZE_TIMEOUT_S = 600  # analyzer container, same
CLONE_SHELL_TIMEOUT_S = 280  # inside clone.sh: fires first, so the script can report cleanly
HEARTBEAT_EVERY_S = 30  # scan heartbeat while a container runs (scans.RUNNING_STALE_AFTER = 5 min)
SCAN_TASK_SLACK_S = 180  # Celery hard limit = both timeouts + this
SCAN_TASK_TIME_LIMIT_S = CLONE_TIMEOUT_S + ANALYZE_TIMEOUT_S + SCAN_TASK_SLACK_S
SCAN_TASK_SOFT_TIME_LIMIT_S = SCAN_TASK_TIME_LIMIT_S - 60

# The reaper may only remove what no live scan can still be using: strictly older than the longest
# possible scan (all timeouts + slack for startup/cleanup). Asserted in tests.
REAPER_SLACK_S = 120
REAPER_MIN_AGE_S = CLONE_TIMEOUT_S + ANALYZE_TIMEOUT_S + REAPER_SLACK_S
REAPER_AGE_S = 30 * 60

MAX_REPO_BYTES = 200 * 1024 * 1024
MAX_FILES = 20_000
MAX_ANALYZER_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_WARNING_LEN = 500

# --- container constants ---------------------------------------------------------------------

SANDBOX_UID = "1000:1000"
MANAGED_LABEL = "devpilot.managed"
VOLUME_PREFIX = "devpilot-scan-"
WORKDIR = "/work"
REPO_DIR = f"{WORKDIR}/repo"
META_FILE = f"{WORKDIR}/meta.json"
TMPFS = {"/tmp": "rw,noexec,nosuid,size=64m"}
PIDS_LIMIT = 256
ROLE_CLONE = "clone"
ROLE_ANALYZE = "analyze"

# clone.sh exit codes -> what went wrong
EXIT_NOT_FOUND = 11
EXIT_CLONE_FAILED = 12
EXIT_TIMEOUT = 13
EXIT_TOO_LARGE = 20
EXIT_TOO_MANY_FILES = 21
EXIT_BREACH = 22

USER_MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.NOT_FOUND_OR_PRIVATE: (
        "Repository not found or it is private. Only public GitHub repositories can be scanned."
    ),
    ErrorCode.TOO_LARGE: (
        f"The repository is too large (limit {MAX_REPO_BYTES // 1024 // 1024} MiB)."
    ),
    ErrorCode.TOO_MANY_FILES: f"The repository has too many files (limit {MAX_FILES}).",
    ErrorCode.EMPTY_REPOSITORY: "The repository is empty.",
    ErrorCode.SANDBOX_UNAVAILABLE: "The analysis sandbox is unavailable. Try again later.",
    ErrorCode.CLONE_FAILED: "Cloning failed. GitHub may be unavailable; try again later.",
    ErrorCode.ANALYZE_FAILED: "The repository could not be analyzed.",
    ErrorCode.TIMEOUT: "The scan took too long and was stopped.",
    ErrorCode.QUEUE_UNAVAILABLE: "The scan queue is unavailable. Try again later.",
    ErrorCode.INTERNAL_ERROR: "Internal error. Try again later.",
}


class SandboxError(Exception):
    """A scan failed for a reason the user can be told about; `message` is safe to store/show."""

    def __init__(self, code: ErrorCode, message: str | None = None):
        super().__init__(message or USER_MESSAGES[code])
        self.code = code
        self.message = message or USER_MESSAGES[code]


# --- repository URL (the ONLY user-controlled value that reaches a container) ------------------


class InvalidRepoUrl(ValueError):
    pass


_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}"
_NAME = r"[A-Za-z0-9._-]{1,100}"
_URL_RE = re.compile(rf"^https://github\.com/(?P<owner>{_OWNER})/(?P<name>{_NAME})/?$")


def parse_github_url(url: str) -> tuple[str, str]:
    """Strictly validate `https://github.com/<owner>/<name>[.git][/]` and return (owner, name).

    Anything else (other hosts, ports, userinfo, query, fragment, extra path, other schemes,
    whitespace/control characters, `.`/`..`) is refused, so the clone cannot be aimed at an
    internal address or turned into an option for git.
    """
    if not isinstance(url, str) or len(url) > 300 or not url.isascii() or not url.isprintable():
        raise InvalidRepoUrl("not a valid GitHub repository URL")
    match = _URL_RE.match(url)
    if not match:
        raise InvalidRepoUrl("only https://github.com/<owner>/<name> URLs are supported")
    owner, name = match["owner"], match["name"]
    if name.endswith(".git"):
        name = name[: -len(".git")]
    if not name or name in {".", ".."} or name.startswith("-") or name.endswith(".git"):
        raise InvalidRepoUrl("invalid repository name")
    return owner, name


def canonical_url(owner: str, name: str) -> str:
    return f"https://github.com/{owner}/{name}"


# --- container specs: HostConfig from constants ------------------------------------------------


def volume_name(scan_id: Any) -> str:
    return f"{VOLUME_PREFIX}{scan_id}"


def _labels(scan_id: Any, role: str) -> dict[str, str]:
    return {MANAGED_LABEL: "true", "devpilot.scan_id": str(scan_id), "devpilot.role": role}


def clone_container_kwargs(scan_id: Any, repo_url: str, settings: Settings) -> dict[str, Any]:
    """`containers.create(**kwargs)` for the cloner. Never carries a secret (no GitHub token)."""
    owner, name = parse_github_url(repo_url)
    return {
        "image": settings.sandbox_cloner_image,
        "name": f"devpilot-clone-{scan_id}",
        "entrypoint": ["/usr/local/bin/clone.sh"],
        "environment": {
            "REPO_URL": canonical_url(owner, name),
            "SCAN_ID": str(scan_id),
            "MAX_REPO_KB": str(MAX_REPO_BYTES // 1024),
            "MAX_FILES": str(MAX_FILES),
            "CLONE_TIMEOUT_S": str(CLONE_SHELL_TIMEOUT_S),
            "SANDBOX_STRICT_HOSTS": "1" if settings.sandbox_strict_hosts else "0",
        },
        "user": SANDBOX_UID,
        "network_mode": settings.sandbox_clone_network,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "init": True,
        "mem_limit": "512m",
        "memswap_limit": "512m",  # == mem_limit: no swap
        "nano_cpus": 1_000_000_000,
        "pids_limit": PIDS_LIMIT,
        "tmpfs": dict(TMPFS),
        "volumes": {volume_name(scan_id): {"bind": WORKDIR, "mode": "rw"}},
        "labels": _labels(scan_id, ROLE_CLONE),
    }


def analyze_container_kwargs(scan_id: Any, settings: Settings) -> dict[str, Any]:
    """`containers.create(**kwargs)` for the analyzer: no network at all, checkout read-only."""
    return {
        "image": settings.sandbox_analyzer_image,
        "name": f"devpilot-analyze-{scan_id}",
        "entrypoint": ["python", "-m", "devpilot_analyzer.scan"],
        "command": [REPO_DIR, META_FILE],
        "user": SANDBOX_UID,
        "network_mode": "none",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "init": True,
        "mem_limit": "1g",
        "memswap_limit": "1g",
        "nano_cpus": 1_000_000_000,
        "pids_limit": PIDS_LIMIT,
        "tmpfs": dict(TMPFS),
        "volumes": {volume_name(scan_id): {"bind": WORKDIR, "mode": "ro"}},
        "labels": _labels(scan_id, ROLE_ANALYZE),
    }


# --- analyzer output -> ScanResult ---------------------------------------------------------------

_ERROR_CODE_MAP = {
    "too_large": ErrorCode.TOO_LARGE,
    "too_many_files": ErrorCode.TOO_MANY_FILES,
    "empty_repository": ErrorCode.EMPTY_REPOSITORY,
}


def parse_analysis(lines: list[bytes]) -> ScanResult:
    """NDJSON from the analyzer (untrusted!) -> a validated ScanResult, or SandboxError."""
    files: list[FileRow] = []
    summary: dict[str, Any] | None = None
    try:
        for raw in lines:
            record = json.loads(raw)
            kind = record.get("type")
            if kind == "file":
                files.append(
                    FileRow(
                        path=record["path"],
                        sha256=record["sha256"],
                        size=record["size"],
                        is_binary=bool(record.get("is_binary", False)),
                    )
                )
            elif kind == "summary":
                summary = record
            elif kind == "error":
                code = _ERROR_CODE_MAP.get(record.get("code"), ErrorCode.ANALYZE_FAILED)
                raise SandboxError(code)
            else:
                raise ValueError(f"unknown record type {kind!r}")
        if summary is None:
            raise ValueError("no summary line")
        return ScanResult(
            files=files,
            commit_sha=summary.get("commit_sha"),
            default_branch=summary.get("default_branch"),
            warnings=[str(w)[:MAX_WARNING_LEN] for w in summary.get("warnings", [])][:20],
            total_bytes=sum(f.size for f in files),
        )
    except SandboxError:
        raise
    except Exception as exc:  # malformed JSON, schema violations, ...
        log.warning("analyzer output rejected: %s: %s", type(exc).__name__, str(exc)[:200])
        raise SandboxError(ErrorCode.ANALYZE_FAILED) from exc


# --- runtime -----------------------------------------------------------------------------------


class DockerClientLike(Protocol):  # the slice of docker.DockerClient we use (fakes implement it)
    containers: Any
    volumes: Any

    def ping(self) -> bool: ...
    def info(self) -> dict[str, Any]: ...


def make_client(settings: Settings):
    import docker

    if settings.docker_host:
        return docker.DockerClient(base_url=settings.docker_host, timeout=60)
    return docker.from_env(timeout=60)


@contextlib.contextmanager
def _docker_errors() -> Iterator[None]:
    """Any Docker/transport failure means the sandbox is unavailable, not that the repo is bad."""
    import docker.errors
    import requests

    try:
        yield
    except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
        log.error("docker error: %s: %s", type(exc).__name__, str(exc)[:300])
        raise SandboxError(ErrorCode.SANDBOX_UNAVAILABLE) from exc


def _parse_docker_time(value: str) -> datetime:
    """Docker's RFC3339 with nanoseconds ('2026-12-02T10:00:00.123456789Z') -> aware datetime."""
    value = value.strip()
    match = re.match(r"^(.*?)(\.\d+)?(Z|[+-]\d\d:\d\d)$", value)
    if not match:
        raise ValueError(f"unparseable docker time {value!r}")
    base, frac, tz = match.groups()
    frac = (frac or "")[:7]  # keep microseconds
    tz = "+00:00" if tz == "Z" else tz
    return datetime.fromisoformat(f"{base}{frac}{tz}").astimezone(UTC)


@dataclass
class ReapResult:
    containers: int = 0
    volumes: int = 0


class Sandbox:
    def __init__(self, client: DockerClientLike, settings: Settings):
        self.client = client
        self.settings = settings

    # -- health / setup --
    def ping(self) -> None:
        with _docker_errors():
            if not self.client.ping():
                raise SandboxError(ErrorCode.SANDBOX_UNAVAILABLE)

    def create_volume(self, scan_id: Any) -> None:
        with _docker_errors():
            self.client.volumes.create(name=volume_name(scan_id), labels=_labels(scan_id, "volume"))

    # -- running a container with a deadline, a heartbeat and guaranteed cleanup --
    def _run(
        self,
        kwargs: dict[str, Any],
        timeout_s: int,
        tick: Callable[[], None],
        on_exit: Callable[[Any, int], Any],
    ) -> Any:
        import requests

        with _docker_errors():
            container = self.client.containers.create(**kwargs)
        try:
            with _docker_errors():
                container.start()
                deadline = time.monotonic() + timeout_s  # local elapsed time: monotonic
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        with contextlib.suppress(Exception):
                            container.kill()
                        raise SandboxError(ErrorCode.TIMEOUT)
                    try:
                        status = container.wait(timeout=min(HEARTBEAT_EVERY_S, remaining))
                        break
                    except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
                        tick()  # still running: prove we are alive (raises StaleScan if superseded)
                return on_exit(container, int(status.get("StatusCode", -1)))
        finally:
            with contextlib.suppress(Exception):
                container.remove(force=True)  # also kills it if we are bailing out

    # -- the two roles --
    def clone(self, scan_id: Any, repo_url: str, tick: Callable[[], None]) -> None:
        kwargs = clone_container_kwargs(scan_id, repo_url, self.settings)

        def on_exit(container, code: int) -> None:
            if code == 0:
                return
            tail = container.logs(stdout=True, stderr=True, tail=20).decode("utf-8", "replace")
            log.warning("clone of scan %s exited %s: %s", scan_id, code, tail[-1500:])
            mapping = {
                EXIT_NOT_FOUND: ErrorCode.NOT_FOUND_OR_PRIVATE,
                EXIT_TOO_LARGE: ErrorCode.TOO_LARGE,
                EXIT_TOO_MANY_FILES: ErrorCode.TOO_MANY_FILES,
                EXIT_TIMEOUT: ErrorCode.TIMEOUT,
                EXIT_BREACH: ErrorCode.SANDBOX_UNAVAILABLE,
            }
            raise SandboxError(mapping.get(code, ErrorCode.CLONE_FAILED))

        self._run(kwargs, CLONE_TIMEOUT_S, tick, on_exit)

    def analyze(self, scan_id: Any, tick: Callable[[], None]) -> ScanResult:
        kwargs = analyze_container_kwargs(scan_id, self.settings)

        def on_exit(container, code: int) -> ScanResult:
            lines: list[bytes] = []
            buf, total = b"", 0
            for chunk in container.logs(stdout=True, stderr=False, stream=True, follow=False):
                total += len(chunk)
                if total > MAX_ANALYZER_OUTPUT_BYTES:
                    raise SandboxError(ErrorCode.ANALYZE_FAILED)
                buf += chunk
                *done, buf = buf.split(b"\n")
                lines.extend(done)
            if buf.strip():
                lines.append(buf)
            lines = [line for line in lines if line.strip()]
            if code not in (0, 2):  # 2 = analyzer reported a limit as an error line
                tail = container.logs(stdout=False, stderr=True, tail=20).decode("utf-8", "replace")
                log.warning("analyzer of scan %s exited %s: %s", scan_id, code, tail[-1500:])
                raise SandboxError(ErrorCode.ANALYZE_FAILED)  # 137 = OOM kill ends up here too
            return parse_analysis(lines)

        return self._run(kwargs, ANALYZE_TIMEOUT_S, tick, on_exit)

    # -- cleanup --
    def cleanup(self, scan_id: Any) -> None:
        """Remove everything of one scan. Never raises: it runs in `finally`."""
        try:
            for c in self.client.containers.list(
                all=True, filters={"label": f"devpilot.scan_id={scan_id}"}
            ):
                with contextlib.suppress(Exception):
                    c.remove(force=True)
            with contextlib.suppress(Exception):
                self.client.volumes.get(volume_name(scan_id)).remove(force=True)
        except Exception as exc:
            log.warning("cleanup of scan %s failed: %s", scan_id, type(exc).__name__)

    def reap(self, max_age_s: int = REAPER_AGE_S) -> ReapResult:
        """Remove sandbox leftovers (worker crash, hard Celery kill) older than `max_age_s`.

        Ages are computed entirely with the Docker daemon's clock (container/volume creation time vs
        the daemon's own SystemTime), never with this host's clock.
        """
        if max_age_s <= REAPER_MIN_AGE_S:
            raise ValueError("reaper age must exceed the sum of all scan timeouts plus slack")
        result = ReapResult()
        with _docker_errors():
            now = _parse_docker_time(self.client.info()["SystemTime"])
            managed = {"label": f"{MANAGED_LABEL}=true"}
            for c in self.client.containers.list(all=True, filters=managed):
                created = _parse_docker_time(c.attrs["Created"])
                if (now - created).total_seconds() > max_age_s:
                    with contextlib.suppress(Exception):
                        c.remove(force=True)
                        result.containers += 1
            for v in self.client.volumes.list(filters=managed):
                created = _parse_docker_time(v.attrs["CreatedAt"])
                if (now - created).total_seconds() > max_age_s:
                    with contextlib.suppress(Exception):  # in use -> refused, try next round
                        v.remove(force=True)
                        result.volumes += 1
        return result
