from typing import Literal

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.health import check_database, check_redis, check_sandbox

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok"]


class ReadyResponse(BaseModel):
    status: Literal["ok", "degraded", "unavailable"]
    checks: dict[str, str]


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    """Liveness: the process is up."""
    return HealthResponse(status="ok")


@router.get(
    "/health/ready",
    response_model=ReadyResponse,
    responses={503: {"model": ReadyResponse}},
)
def ready() -> JSONResponse:
    """Readiness.

    * 503 `unavailable`: Postgres or Redis is down, the API cannot serve requests.
    * 200 `degraded`: the API works, but the sandbox (Docker, seen through the worker's heartbeat
      in Redis) is not ready: users can browse existing results, new scans will fail.
    * 200 `ok`: everything is up.
    """
    checks: dict[str, str] = {}
    for name, check in (("database", check_database), ("redis", check_redis)):
        try:
            check()
            checks[name] = "ok"
        except Exception as exc:  # report any failure, never crash the probe
            checks[name] = f"error: {type(exc).__name__}"
    if all(v == "ok" for v in checks.values()):
        try:
            check_sandbox()
            checks["sandbox"] = "ok"
        except Exception as exc:
            checks["sandbox"] = f"error: {exc}"
        status = "ok" if checks["sandbox"] == "ok" else "degraded"
        return JSONResponse(status_code=200, content={"status": status, "checks": checks})
    checks.setdefault("sandbox", "unknown")
    return JSONResponse(status_code=503, content={"status": "unavailable", "checks": checks})
