"""Manual smoke test of the whole scan pipeline against a REAL public repository.

Run it where the worker runs, so it takes exactly the worker's path (worker -> docker-proxy ->
Docker -> clone container -> analyzer container -> Postgres):

    docker compose -f infra/docker-compose.yml -f infra/docker-compose.override.yml --profile app \
        run --rm worker python scripts/smoke_sandbox.py [https://github.com/octocat/Hello-World]

It creates a throw-away user + repo, runs the scan synchronously, prints the result and deletes
the throw-away rows. Exit code 0 only if the scan ended in `done`.
"""

import logging
import sys
import uuid

from sqlalchemy import delete, select

from app.core.config import get_settings
from app.db.session import get_session_factory
from app.models import File, Repo, User
from app.services.github_preflight import preflight
from app.services.sandbox import Sandbox, make_client, parse_github_url
from app.services.scan_runner import run_scan
from app.services.scans import claim_scan


def main(url: str) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    settings = get_settings()
    owner, name = parse_github_url(url)
    print(f"docker host        : {settings.docker_host or '(local socket)'}")
    print(f"strict hosts check : {settings.sandbox_strict_hosts}")
    print(f"images             : {settings.sandbox_cloner_image}, "
          f"{settings.sandbox_analyzer_image}")

    sandbox = Sandbox(make_client(settings), settings)
    sandbox.ping()
    print("docker ping        : ok (through the proxy)")

    factory = get_session_factory()
    with factory() as db:
        user = User(github_id=10**13 + uuid.uuid4().int % 10**12, login="smoke-test")
        db.add(user)
        db.flush()
        repo = Repo(owner_id=user.id, url=url, gh_owner=owner, gh_name=name)
        db.add(repo)
        db.commit()
        user_id, repo_id = user.id, repo.id
        try:
            scan_id = claim_scan(db, repo_id)
            print(f"scan {scan_id} claimed for {url}")
            outcome = run_scan(
                db, sandbox, repo_id, scan_id, preflight=lambda o, n: preflight(o, n, None)
            )
            db.expire_all()
            repo = db.get(Repo, repo_id)
            print(f"\noutcome            : {outcome}")
            print(f"status / error     : {repo.status} / {repo.error_code} {repo.error or ''}")
            print(f"commit / branch    : {repo.commit_sha} / {repo.default_branch}")
            print(f"files / bytes      : {repo.file_count} / {repo.total_bytes}")
            print(f"warnings           : {repo.warnings}")
            first_files = select(File).where(File.repo_id == repo_id).order_by(File.path).limit(10)
            for f in db.scalars(first_files):
                print(f"  {f.size:>8}  {f.sha256[:12]}  {f.path}")
            managed = {"label": "devpilot.managed=true"}
            leftovers = sandbox.client.containers.list(all=True, filters=managed)
            vols = sandbox.client.volumes.list(filters=managed)
            print(f"sandbox leftovers  : {len(leftovers)} containers, {len(vols)} volumes")
            ok = outcome == "done" and not leftovers and not vols
        finally:
            db.rollback()
            db.execute(delete(User).where(User.id == user_id))  # cascades to repo + children
            db.commit()
    return 0 if ok else 1


if __name__ == "__main__":
    default = "https://github.com/octocat/Hello-World"
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else default))
