import io
import json
import urllib.error

import pytest

from app.models import ErrorCode
from app.services.github_preflight import preflight
from app.services.sandbox import MAX_REPO_BYTES, SandboxError


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener_returning(payload, seen=None):
    def opener(request, timeout):
        if seen is not None:
            seen.append((request, timeout))
        return Resp(payload if isinstance(payload, bytes) else json.dumps(payload).encode())

    return opener


def opener_raising(exc):
    def opener(request, timeout):
        raise exc

    return opener


def http_error(code):
    return urllib.error.HTTPError("https://api.github.com/x", code, "msg", {}, None)


def test_public_small_repo_passes():
    preflight("o", "r", None, opener=opener_returning({"private": False, "size": 100}))


def test_404_is_not_found_or_private():
    with pytest.raises(SandboxError) as exc:
        preflight("o", "r", None, opener=opener_raising(http_error(404)))
    assert exc.value.code == ErrorCode.NOT_FOUND_OR_PRIVATE


def test_private_repo_visible_through_the_token_is_still_refused():
    with pytest.raises(SandboxError) as exc:
        preflight("o", "r", "tok", opener=opener_returning({"private": True, "size": 1}))
    assert exc.value.code == ErrorCode.NOT_FOUND_OR_PRIVATE


def test_too_large_by_the_api_size_in_kb():
    kb = MAX_REPO_BYTES // 1024
    preflight("o", "r", None, opener=opener_returning({"private": False, "size": kb}))
    with pytest.raises(SandboxError) as exc:
        preflight("o", "r", None, opener=opener_returning({"private": False, "size": kb + 1}))
    assert exc.value.code == ErrorCode.TOO_LARGE


@pytest.mark.parametrize(
    "opener",
    [
        opener_raising(http_error(403)),  # rate limited
        opener_raising(http_error(500)),
        opener_raising(TimeoutError()),
        opener_raising(urllib.error.URLError("dns")),
        opener_returning(b"not json"),
        opener_returning(b"[1, 2]"),
        opener_returning({"size": "huge"}),
    ],
    ids=["403", "500", "timeout", "dns", "bad-json", "list", "odd-size"],
)
def test_best_effort_every_failure_to_ask_is_ignored(opener):
    preflight("o", "r", None, opener=opener)  # no exception: the sandbox enforces limits anyway


def test_token_is_sent_only_in_the_authorization_header_and_only_when_set():
    seen = []
    preflight("octocat", "Hello-World", "ghp_secret", opener=opener_returning({}, seen))
    request, timeout = seen[0]
    assert request.full_url == "https://api.github.com/repos/octocat/Hello-World"
    assert request.get_header("Authorization") == "Bearer ghp_secret" and timeout == 5
    assert "ghp_secret" not in request.full_url

    seen.clear()
    preflight("octocat", "Hello-World", None, opener=opener_returning({}, seen))
    assert seen[0][0].get_header("Authorization") is None
