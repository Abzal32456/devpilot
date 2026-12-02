"""A fake of the slice of docker.DockerClient that Sandbox uses, plus a fake clock.

Unit tests never talk to Docker; the REAL behaviour is covered by tests/docker/ (marker `docker`).
"""

import itertools
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import requests

DAEMON_NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


def docker_time(dt: datetime, *, nanos: bool = True) -> str:
    """Format like Docker does: RFC3339 with nanoseconds and a Z."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + ("000Z" if nanos else "Z")


class FakeClock:
    """Replaces `time` inside app.services.sandbox. Hanging containers advance it, so a 300 s
    timeout takes no real time."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeContainer:
    def __init__(self, daemon: "FakeDaemon", kwargs: dict):
        self.daemon = daemon
        self.kwargs = kwargs
        self.name = kwargs.get("name", "anon")
        self.labels = kwargs.get("labels", {})
        self.started = self.killed = self.removed = False
        self.waits = 0
        role = self.labels.get("devpilot.role")
        self.plan = daemon.plans.get(role, {})
        created = daemon.now - timedelta(seconds=self.plan.get("age_s", 0))
        self.attrs = {"Created": docker_time(created), "Config": {"Labels": self.labels}}

    def start(self) -> None:
        self.daemon.raise_if("start")
        self.started = True

    def wait(self, timeout=None) -> dict:
        self.waits += 1
        if self.plan.get("hang"):
            self.daemon.clock.advance(timeout or 0)
            self.daemon.on_wait(self)
            raise requests.exceptions.ReadTimeout("fake read timeout")
        if self.plan.get("wait_ticks", 0) >= self.waits:
            self.daemon.clock.advance(timeout or 0)
            self.daemon.on_wait(self)
            raise requests.exceptions.ReadTimeout("fake read timeout")
        return {"StatusCode": self.plan.get("exit", 0)}

    def kill(self) -> None:
        self.killed = True

    def logs(self, stdout=True, stderr=True, stream=False, follow=False, tail="all"):
        if stream:
            return iter(self.plan.get("stdout_chunks", []))
        return self.plan.get("log", b"")

    def remove(self, force=False) -> None:
        self.removed = True
        self.daemon.containers.pop(self.name, None)


class FakeVolume:
    def __init__(self, daemon: "FakeDaemon", name: str, labels: dict, age_s: float = 0):
        self.daemon, self.name = daemon, name
        self.attrs = {
            "Name": name,
            "Labels": labels,
            "CreatedAt": docker_time(daemon.now - timedelta(seconds=age_s), nanos=False),
        }
        self.in_use = False

    def remove(self, force=False) -> None:
        if self.in_use:
            raise RuntimeError("volume is in use")
        self.daemon.volumes.pop(self.name, None)


def _match(labels: dict, filters: dict | None) -> bool:
    if not filters or "label" not in filters:
        return True
    wanted = filters["label"]
    wanted = [wanted] if isinstance(wanted, str) else wanted
    return all(labels.get(k) == v for k, v in (w.split("=", 1) for w in wanted))


class FakeDaemon:
    """Acts as the DockerClient. `plans` maps a role ('clone'/'analyze') to behaviour:
    exit, hang, wait_ticks, stdout_chunks, log, age_s."""

    def __init__(self, clock: FakeClock | None = None):
        self.clock = clock or FakeClock()
        self.now = DAEMON_NOW
        self.plans: dict[str, dict] = {}
        self.containers: dict[str, FakeContainer] = {}
        self.volumes: dict[str, FakeVolume] = {}
        self.created: list[FakeContainer] = []
        self.fail: dict[str, Exception] = {}
        self.on_wait = lambda container: None
        self._ids = itertools.count()
        self.containers_api = SimpleNamespace(create=self._create, list=self._list)
        self.volumes_api = SimpleNamespace(
            create=self._vol_create, get=self._vol_get, list=self._vol_list
        )

    # the Sandbox sees these names
    @property
    def containers_(self):  # pragma: no cover - doc only
        return self.containers_api

    def raise_if(self, op: str) -> None:
        if op in self.fail:
            raise self.fail[op]

    def ping(self) -> bool:
        self.raise_if("ping")
        return True

    def info(self) -> dict:
        self.raise_if("info")
        return {"SystemTime": docker_time(self.now).replace("000Z", "+00:00")}

    def _create(self, **kwargs) -> FakeContainer:
        self.raise_if("create")
        c = FakeContainer(self, kwargs)
        self.containers[c.name] = c
        self.created.append(c)
        return c

    def _list(self, all=False, filters=None) -> list[FakeContainer]:
        return [c for c in list(self.containers.values()) if _match(c.labels, filters)]

    def _vol_create(self, name, labels=None, **_):
        self.raise_if("volume_create")
        self.volumes[name] = FakeVolume(self, name, labels or {})
        return self.volumes[name]

    def _vol_get(self, name) -> FakeVolume:
        return self.volumes[name]

    def _vol_list(self, filters=None) -> list[FakeVolume]:
        return [v for v in list(self.volumes.values()) if _match(v.attrs["Labels"], filters)]


class FakeClient:
    """What `Sandbox(client, settings)` receives: attribute names of docker.DockerClient."""

    def __init__(self, daemon: FakeDaemon):
        self.daemon = daemon
        self.containers = daemon.containers_api
        self.volumes = daemon.volumes_api

    def ping(self):
        return self.daemon.ping()

    def info(self):
        return self.daemon.info()
