"""The GitHub preflight against a REAL local HTTP server (stdlib http.server on 127.0.0.1).

The fake-opener tests in test_github_preflight.py pin the decisions; these pin the behaviour of the
actual urllib stack: rate limits, an unreachable/hanging API, a dripping body, and redirects (which
urllib would follow while forwarding the Authorization header).
"""

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.models import ErrorCode
from app.services import github_preflight
from app.services.github_preflight import preflight
from app.services.sandbox import SandboxError

CANARY = "ghp_CANARY_must_never_leak_0123456789"


class Handler(BaseHTTPRequestHandler):
    log_message = lambda *a, **k: None  # noqa: E731

    def do_GET(self):  # noqa: N802
        server = self.server
        server.requests.append({"path": self.path, "auth": self.headers.get("Authorization")})
        behaviour = server.behaviour
        if behaviour[0] == "json":
            body = json.dumps(behaviour[1]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif behaviour[0] == "status":
            self.send_response(behaviour[1])
            for k, v in behaviour[2].items():
                self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif behaviour[0] == "redirect":
            self.send_response(302)
            self.send_header("Location", behaviour[1])
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif behaviour[0] == "hang":
            time.sleep(behaviour[1])
        elif behaviour[0] == "drip":  # a valid-looking body, one byte every `behaviour[1]` seconds
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            try:
                for _ in range(100000):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(behaviour[1])
            except OSError:
                pass


def start_server() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.requests = []
    server.behaviour = ("json", {})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def api():
    server = start_server()
    yield server, f"http://127.0.0.1:{server.server_port}/repos/{{owner}}/{{name}}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def other():
    """A second host: where a redirect would send the token."""
    server = start_server()
    yield server
    server.shutdown()
    server.server_close()


def test_a_public_repo_over_real_http_passes_and_sends_the_token_as_a_header_only(api):
    server, url = api
    server.behaviour = ("json", {"private": False, "size": 10})
    preflight("o", "r", CANARY, api=url)
    assert server.requests == [{"path": "/repos/o/r", "auth": f"Bearer {CANARY}"}]


def test_404_over_real_http(api):
    server, url = api
    server.behaviour = ("status", 404, {})
    with pytest.raises(SandboxError) as exc:
        preflight("o", "r", None, api=url)
    assert exc.value.code == ErrorCode.NOT_FOUND_OR_PRIVATE


@pytest.mark.parametrize(
    "status,headers",
    [
        (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9999999999"}),
        (429, {"Retry-After": "60"}),
        (403, {}),  # secondary rate limit / abuse detection
        (500, {}),
        (502, {}),
        (503, {"Retry-After": "5"}),
    ],
    ids=["primary-rate-limit", "429", "403-plain", "500", "502", "503"],
)
def test_rate_limit_and_server_errors_never_fail_the_scan(api, caplog, status, headers):
    server, url = api
    server.behaviour = ("status", status, headers)
    with caplog.at_level(logging.INFO, logger="devpilot.preflight"):
        preflight("o", "r", CANARY, api=url)  # returns: the sandbox decides
    assert f"HTTP {status}" in caplog.text
    if headers.get("X-RateLimit-Remaining") == "0" or status == 429:
        assert "rate limited" in caplog.text
    assert CANARY not in caplog.text


def test_unreachable_api_is_ignored(caplog):
    import socket

    with socket.socket() as s:  # a port nobody listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with caplog.at_level(logging.INFO, logger="devpilot.preflight"):
        preflight("o", "r", CANARY, api=f"http://127.0.0.1:{port}/repos/{{owner}}/{{name}}")
    assert "preflight skipped" in caplog.text and CANARY not in caplog.text


def test_a_hanging_api_costs_at_most_the_request_timeout(api, monkeypatch):
    server, url = api
    monkeypatch.setattr(github_preflight, "REQUEST_TIMEOUT_S", 1)
    server.behaviour = ("hang", 4)
    started = time.monotonic()
    preflight("o", "r", None, api=url)
    assert time.monotonic() - started < 3


def test_a_dripping_body_is_cut_off_by_the_total_deadline(api, monkeypatch):
    """Each byte arrives inside the 1 s socket timeout, so only the overall deadline can stop it."""
    server, url = api
    monkeypatch.setattr(github_preflight, "REQUEST_TIMEOUT_S", 1)
    monkeypatch.setattr(github_preflight, "BODY_DEADLINE_S", 2)
    server.behaviour = ("drip", 0.3)
    started = time.monotonic()
    preflight("o", "r", None, api=url)
    assert time.monotonic() - started < 5


def test_redirects_are_not_followed_and_the_token_never_reaches_the_target(api, other):
    server, url = api
    other.behaviour = ("json", {"private": False, "size": 1})
    server.behaviour = ("redirect", f"http://127.0.0.1:{other.server_port}/steal")
    preflight("o", "r", CANARY, api=url)
    assert other.requests == []  # the redirect target was never contacted, so it saw no token


def test_the_control_urllib_default_WOULD_leak_the_token_on_redirect(api, other):
    """Why the no-redirect opener exists: plain urlopen forwards Authorization to the new host."""
    import urllib.request

    server, url = api
    other.behaviour = ("json", {})
    server.behaviour = ("redirect", f"http://127.0.0.1:{other.server_port}/steal")
    preflight("o", "r", CANARY, api=url, opener=urllib.request.urlopen)
    assert other.requests and other.requests[0]["auth"] == f"Bearer {CANARY}"


def test_oversized_api_answer_is_bounded(api):
    server, url = api
    server.behaviour = ("json", {"private": False, "padding": "x" * 2_000_000})
    preflight("o", "r", None, api=url)  # truncated at 1 MB -> bad JSON -> ignored, no exception
