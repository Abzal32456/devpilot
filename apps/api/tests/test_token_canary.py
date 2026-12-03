"""Canary: a recognisable GitHub token is configured in the worker; it must appear NOWHERE a
sandbox container, a stored error, a log line or a Celery message could carry it."""

import json
import logging
import urllib.error
import uuid

import pytest
from tests.test_scan_runner import FakeSandbox

from app.core.config import get_settings
from app.models import Repo
from app.services.github_preflight import preflight
from app.services.sandbox import SandboxError, analyze_container_kwargs, clone_container_kwargs
from app.services.scan_runner import run_scan
from app.services.scans import claim_scan
from app.tasks import scan_tasks

CANARY = "ghp_CANARY_0123456789abcdefghijklmnopqrstuv"
URL = "https://github.com/octocat/Hello-World"


@pytest.fixture
def canary_settings(monkeypatch):
    monkeypatch.setenv("GITHUB_PREFLIGHT_TOKEN", CANARY)
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.github_preflight_token.get_secret_value() == CANARY  # the canary is armed
    yield settings
    get_settings.cache_clear()


def test_container_specs_never_contain_the_token(canary_settings):
    sid = uuid.uuid4()
    for spec in (clone_container_kwargs(sid, URL, canary_settings),
                 analyze_container_kwargs(sid, canary_settings)):
        assert CANARY not in json.dumps(spec, default=str)
        assert not any("TOKEN" in k.upper() for k in spec.get("environment", {}))


def test_the_settings_repr_hides_the_token(canary_settings):
    assert CANARY not in repr(canary_settings) and CANARY not in str(canary_settings)


def test_the_celery_message_carries_ids_only(canary_settings, monkeypatch):
    sent = {}
    monkeypatch.setattr(scan_tasks.scan_repository, "apply_async", lambda **kw: sent.update(kw))
    scan_tasks.enqueue_scan(uuid.uuid4(), uuid.uuid4())
    assert CANARY not in json.dumps(sent, default=str)


def test_token_only_reaches_preflight_and_never_the_sandbox(canary_settings, monkeypatch, db, repo):
    seen = {}
    monkeypatch.setattr(scan_tasks, "get_session_factory", lambda: lambda: _Ctx(db))
    monkeypatch.setattr(scan_tasks, "make_client", lambda s: "client")
    monkeypatch.setattr(scan_tasks, "preflight", lambda o, n, t: seen.update(preflight_token=t))
    box = FakeSandbox(db, repo.id)
    monkeypatch.setattr(scan_tasks, "Sandbox", lambda client, settings: box)
    scan_id = claim_scan(db, repo.id)
    scan_tasks.scan_repository.run(str(repo.id), str(scan_id))
    assert seen["preflight_token"] == CANARY  # it is used for the one thing it exists for
    assert box.calls[:2] == ["volume", "clone"]
    assert CANARY not in repr(box.seen_url)


def test_token_never_lands_in_the_repo_row_or_logs_when_a_scan_fails(
    canary_settings, db, repo, caplog
):
    scan_id = claim_scan(db, repo.id)
    box = FakeSandbox(db, repo.id)

    def hostile_opener(request, timeout):  # an exception whose text carries the token
        raise urllib.error.URLError(f"cannot reach host with Authorization: Bearer {CANARY}")

    def real_preflight(owner, name):
        preflight(owner, name, CANARY, opener=hostile_opener)

    with caplog.at_level(logging.DEBUG):
        run_scan(db, box, repo.id, scan_id, preflight=real_preflight)
    db.expire_all()
    row = db.get(Repo, repo.id)
    assert CANARY not in " ".join(str(v) for v in (row.error, row.error_code, row.warnings))
    # preflight swallows the exception and logs only its type, so the token text goes nowhere.
    assert "URLError" in caplog.text
    assert CANARY not in caplog.text


def test_sandbox_error_messages_are_fixed_strings(canary_settings):
    from app.services.sandbox import USER_MESSAGES

    assert all(CANARY not in m for m in USER_MESSAGES.values())
    with pytest.raises(SandboxError):
        raise SandboxError(next(iter(USER_MESSAGES)))


class _Ctx:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, *a):
        return False
