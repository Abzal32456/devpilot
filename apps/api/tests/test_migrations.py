"""Integration: applies real migrations to the dev Postgres. Skipped when it is not reachable."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app.core.config import get_settings

API_DIR = Path(__file__).resolve().parents[1]


def _postgres_reachable() -> bool:
    try:
        eng = create_engine(get_settings().database_url, connect_args={"connect_timeout": 2})
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        eng.dispose()
        return True
    except Exception:
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _postgres_reachable(), reason="Postgres is not reachable"),
]


def test_upgrade_head_creates_schema():
    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_DIR / "migrations"))
    command.upgrade(cfg, "head")

    eng = create_engine(get_settings().database_url)
    try:
        assert "users" in inspect(eng).get_table_names()
        with eng.connect() as conn:
            ext = conn.execute(text("SELECT extname FROM pg_extension WHERE extname='vector'"))
            assert ext.scalar() == "vector"
    finally:
        eng.dispose()
