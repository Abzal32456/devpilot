from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# apps/api/app/core/config.py -> repo root
REPO_ROOT = Path(__file__).resolve().parents[4]

DEV_JWT_SECRET = "dev-only-insecure-secret-change-me-0123456789"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: str = "development"

    database_url: str = "postgresql+psycopg://devpilot:devpilot@localhost:5433/devpilot"
    redis_url: str = "redis://localhost:6379/0"

    # Shared HS256 secret with the Next.js server (it signs, we verify).
    auth_jwt_secret: str = DEV_JWT_SECRET
    auth_jwt_issuer: str = "devpilot-web"
    auth_jwt_audience: str = "devpilot-api"

    cors_origins: list[str] = ["http://localhost:3000"]

    # Optional GitHub token used ONLY by the worker's best-effort repo-size preflight (higher API
    # rate limit). Empty -> unauthenticated. Never passed into sandbox containers.
    github_preflight_token: SecretStr | None = None

    # --- sandbox (Docker is reached ONLY through the docker-socket-proxy; never a raw socket) ---
    docker_host: str | None = None  # e.g. tcp://docker-proxy:2375 inside compose
    sandbox_cloner_image: str = "devpilot-cloner:latest"
    sandbox_analyzer_image: str = "devpilot-analyzer:latest"
    sandbox_clone_network: str = "devpilot-clone"
    # FAIL-SAFE DEFAULT. The clone container aborts if `host.docker.internal` resolves (that name
    # is the door to services on the Docker host). Docker Desktop injects it into every container,
    # so on a dev machine it must be switched off, and ONLY in infra/docker-compose.override.yml.
    sandbox_strict_hosts: bool = True

    # --- limits (Phase 2.3) ---
    max_repos_per_user: int = Field(default=20, ge=1)
    max_active_scans_per_user: int = Field(default=2, ge=1)  # queued + running, live ones only
    # Parallel sandboxes: the worker runs at most this many scans at once (celery -c, see compose)
    # and POST /api/repos answers 429 while this many scans are already RUNNING.
    sandbox_max_concurrent: int = Field(default=2, ge=1)

    @field_validator("github_preflight_token", mode="before")
    @classmethod
    def _blank_token_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _reject_dev_secret_outside_dev(self) -> "Settings":
        if self.environment != "development" and self.auth_jwt_secret == DEV_JWT_SECRET:
            raise ValueError("AUTH_JWT_SECRET must be set when ENVIRONMENT != development")
        if len(self.auth_jwt_secret) < 32:
            raise ValueError("AUTH_JWT_SECRET must be at least 32 characters")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
