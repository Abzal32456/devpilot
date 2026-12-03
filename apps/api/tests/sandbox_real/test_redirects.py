"""`http.followRedirects=false`, proven with the REAL clone.sh and REAL git.

A TLS server on a throw-away network answers git's first request (the ref advertisement) with a
302 to another location. `github.com` is mapped to that server with extra_hosts so the real script's
URL check (https://github.com/<owner>/<name>) passes; git's certificate check is relaxed with
GIT_SSL_NO_VERIFY (test-only environment, not part of the flags under test).

* the CONTROL (plain `git clone`, git's defaults) FOLLOWS the redirect: the server sees a request
  for the redirect target;
* the real clone.sh does NOT: the server sees exactly one request, clone.sh exits 12.
"""

import datetime
import ipaddress
import time
import uuid

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from app.services.sandbox import clone_container_kwargs

pytestmark = pytest.mark.docker

URL = "https://github.com/octocat/Hello-World"
NETWORK = "devpilot-redirect-test"

SERVER = r"""
import http.server, os, ssl, sys

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        print("REQ", self.path, flush=True)
        if self.path.startswith("/octocat/Hello-World/info/refs"):
            self.send_response(302)
            self.send_header("Location", "https://github.com/redirected/Hello-World/info/refs?service=git-upload-pack")
        else:
            self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

open("/tmp/c.pem", "w").write(os.environ["CERT"]); open("/tmp/k.pem", "w").write(os.environ["KEY"])
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain("/tmp/c.pem", "/tmp/k.pem")
srv = http.server.ThreadingHTTPServer(("0.0.0.0", 443), H)
srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
print("READY", flush=True)
srv.serve_forever()
"""


def self_signed() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "github.com")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("github.com")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    return (
        cert.public_bytes(serialization.Encoding.PEM).decode(),
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ).decode(),
    )


@pytest.fixture
def redirect_server(docker_client, settings):
    """(server_ip, requests) on a plain bridge network (icc on: the real clone network forbids
    container-to-container traffic, which is exactly what this test must not be limited by)."""
    for net in docker_client.networks.list(names=[NETWORK]):
        net.remove()
    net = docker_client.networks.create(NETWORK, driver="bridge")
    cert, key = self_signed()
    server = docker_client.containers.create(
        image=settings.sandbox_analyzer_image,  # python:3.11-slim based
        entrypoint=["python", "-c", SERVER], user="root", network=NETWORK,
        environment={"CERT": cert, "KEY": key}, labels={"devpilot.managed": "true"},
    )
    try:
        server.start()
        for _ in range(60):
            if "READY" in server.logs().decode():
                break
            time.sleep(0.5)
        else:
            pytest.fail(f"test TLS server did not start: {server.logs().decode()}")
        server.reload()
        ip = server.attrs["NetworkSettings"]["Networks"][NETWORK]["IPAddress"]

        def requests() -> list[str]:
            return [ln.split(" ", 1)[1] for ln in server.logs().decode().splitlines()
                    if ln.startswith("REQ ")]

        yield ip, requests
    finally:
        server.remove(force=True)
        net.remove()


def run_to_completion(docker_client, **spec) -> tuple[int, str]:
    container = docker_client.containers.create(**spec)
    try:
        container.start()
        code = container.wait(timeout=120)["StatusCode"]
        return code, container.logs(stdout=True, stderr=True).decode("utf-8", "replace")
    finally:
        container.remove(force=True)


def test_plain_git_follows_the_redirect_so_the_server_can_tell_the_difference(
    docker_client, settings, redirect_server
):
    ip, requests = redirect_server
    run_to_completion(
        docker_client, image=settings.sandbox_cloner_image,
        entrypoint=["/bin/sh", "-c"], command=[f"git clone --depth 1 -- {URL} /tmp/x; true"],
        user="1000:1000", network=NETWORK, extra_hosts={"github.com": ip},
        environment={"GIT_SSL_NO_VERIFY": "1", "HOME": "/tmp", "GIT_TERMINAL_PROMPT": "0"},
    )
    assert any(p.startswith("/redirected/") for p in requests()), requests()


def test_the_real_clone_script_does_not_follow_the_redirect(
    docker_client, settings, scan_id, sandbox_, redirect_server
):
    ip, requests = redirect_server
    sandbox_.create_volume(scan_id)
    spec = clone_container_kwargs(
        scan_id, URL, settings.model_copy(update={"sandbox_strict_hosts": False})
    )
    spec["name"] = f"devpilot-clone-{scan_id}-{uuid.uuid4().hex[:6]}"
    spec["network_mode"] = NETWORK
    spec["extra_hosts"] = {"github.com": ip}
    spec["environment"] = {**spec["environment"], "GIT_SSL_NO_VERIFY": "1"}

    code, out = run_to_completion(docker_client, **spec)

    seen = requests()
    assert code == 12, out  # a failed clone, not a success and not "not found"
    assert seen and all(p.startswith("/octocat/") for p in seen), seen
    assert not any("redirected" in p for p in seen), f"git followed the redirect: {seen}"
    assert len([p for p in seen if "info/refs" in p]) == 1
    assert ipaddress.ip_address(ip)  # the mapped address is real
