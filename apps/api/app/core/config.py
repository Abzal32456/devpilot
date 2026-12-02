from functools import lru_cache
from pathlib import Path

from pydantic import model_validator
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
