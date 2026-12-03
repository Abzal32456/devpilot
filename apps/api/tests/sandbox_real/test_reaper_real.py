"""The reaper against a REAL daemon: real containers and volumes carrying the managed label, real
Docker timestamps, real remove calls.

Age is simulated the only way a test can without waiting 30 minutes: the reaper measures everything
with the DAEMON's clock (`info()["SystemTime"]` against each object's creation time), so the client
handed to it reports a SystemTime chosen relative to the objects' real creation times. Everything
else (listing by label, parsing Docker's nanosecond timestamps, removal of a running container, of
a volume that was mounted) is the real thing.
"""

import time
import uuid
from datetime import timedelta

import pytest
from tests.real_docker_helpers import ClockShiftedClient

from app.services.sandbox import (
    REAPER_AGE_S,
    Sandbox,
    _parse_docker_time,
)

pytestmark = pytest.mark.docker

LABEL = {"devpilot.managed": "true"}


def make_container(docker_client, settings, name, labels, *, running):
    return docker_client.containers.create(
        image=settings.sandbox_cloner_image, name=name, labels=labels, network_mode="none",
        entrypoint=["/bin/sh", "-c"], command=["sleep 600" if running else "true"], user="1000:1000",
    )


def exists(getter, name) -> bool:
    import docker.errors

    try:
        getter.get(name)
        return True
    except docker.errors.NotFound:
        return False


@pytest.fixture
def aged_world(docker_client, settings):
    """OLD objects, then (4+ s later) FRESH ones, plus an old object the reaper must never touch."""
    tag = uuid.uuid4().hex[:8]
    names = {k: f"devpilot-reap-{tag}-{k}" for k in
             ("old_run", "old_exit", "fresh", "foreign", "old_unlabelled")}
    made = {"containers": [], "volumes": []}

    def container(key, labels, running):
        c = make_container(docker_client, settings, names[key], labels, running=running)
        c.start()
        made["containers"].append(c)
        return c

    def volume(key, labels):
        v = docker_client.volumes.create(name=names[key] + "-vol", labels=labels)
        made["volumes"].append(v)
        return v

    old_labels = {**LABEL, "devpilot.scan_id": str(uuid.uuid4()), "devpilot.role": "clone"}
    container("old_run", old_labels, running=True)          # a hung clone of a dead worker
    container("old_exit", old_labels, running=False)        # an exited one
    volume("old_run", old_labels)
    container("foreign", {"owner": "somebody-else"}, running=True)   # not ours: no managed label
    docker_client.volumes.create(name=names["foreign"] + "-vol", labels={"owner": "somebody-else"})
    time.sleep(4)  # the age gap between old and fresh
    container("fresh", {**LABEL, "devpilot.scan_id": str(uuid.uuid4())}, running=True)
    volume("fresh", LABEL)

    docker_client.containers.get(names["old_run"]).reload()
    old_created = _parse_docker_time(docker_client.containers.get(names["old_run"]).attrs["Created"])
    fresh_created = _parse_docker_time(docker_client.containers.get(names["fresh"]).attrs["Created"])
    gap = (fresh_created - old_created).total_seconds()
    assert gap >= 3, gap
    # "now" lies exactly in the middle of the gap, REAPER_AGE_S after it: the old objects are
    # REAPER_AGE_S + gap/2 old, the fresh ones REAPER_AGE_S - gap/2.
    fake_now = old_created + timedelta(seconds=gap / 2 + REAPER_AGE_S)
    yield names, fake_now, f"devpilot-reap-{tag}"
    for c in docker_client.containers.list(all=True):
        if c.name.startswith(f"devpilot-reap-{tag}"):
            c.remove(force=True)
    for v in docker_client.volumes.list():
        if v.name.startswith(f"devpilot-reap-{tag}"):
            v.remove(force=True)


def test_reaper_removes_the_old_labelled_and_leaves_fresh_and_foreign_objects(
    docker_client, settings, aged_world
):
    names, fake_now, prefix = aged_world
    box = Sandbox(ClockShiftedClient(docker_client, fake_now, prefix), settings)

    result = box.reap(REAPER_AGE_S)

    c, v = docker_client.containers, docker_client.volumes
    assert not exists(c, names["old_run"]), "an old RUNNING container must be killed and removed"
    assert not exists(c, names["old_exit"])
    assert not exists(v, names["old_run"] + "-vol")
    assert exists(c, names["fresh"]) and exists(v, names["fresh"] + "-vol"), "fresh must survive"
    assert exists(c, names["foreign"]) and exists(v, names["foreign"] + "-vol"), "foreign must survive"
    assert result.containers >= 2 and result.volumes >= 1


def test_reaper_with_the_real_clock_touches_nothing_that_was_just_created(
    docker_client, settings, aged_world
):
    names, _, _ = aged_world
    Sandbox(docker_client, settings).reap(REAPER_AGE_S)  # the daemon's real "now": all are seconds old
    for key in ("old_run", "old_exit", "fresh"):
        assert exists(docker_client.containers, names[key]), key
    assert exists(docker_client.volumes, names["old_run"] + "-vol")


def test_reaper_refuses_an_age_that_could_hit_a_live_scan(docker_client, settings):
    with pytest.raises(ValueError):
        Sandbox(docker_client, settings).reap(300 + 600)
