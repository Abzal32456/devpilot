import redis
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import get_engine


def check_database() -> None:
    with get_engine().connect() as conn:
        conn.execute(text("SELECT 1"))


def check_redis() -> None:
    client = redis.Redis.from_url(
        get_settings().redis_url, socket_connect_timeout=2, socket_timeout=2
    )
    try:
        client.ping()
    finally:
        client.close()


def check_sandbox() -> None:
    """The API has no Docker access. The worker publishes its view of Docker to Redis every 30 s
    (key expires after 90 s), so a missing key means no worker is alive either."""
    import json

    client = redis.Redis.from_url(
        get_settings().redis_url, socket_connect_timeout=2, socket_timeout=2
    )
    try:
        raw = client.get("devpilot:sandbox:health")
    finally:
        client.close()
    if raw is None:
        raise RuntimeError("no worker heartbeat")
    state = json.loads(raw)
    if not state.get("ok"):
        raise RuntimeError(state.get("error") or "docker unreachable")
