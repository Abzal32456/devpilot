FROM python:3.11-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /repo

# workspace manifests first (layer cache)
COPY pyproject.toml uv.lock .python-version ./
COPY apps/api/pyproject.toml apps/api/pyproject.toml
COPY packages/analyzer/pyproject.toml packages/analyzer/pyproject.toml
COPY apps/api apps/api
COPY packages/analyzer packages/analyzer

RUN uv sync --frozen --no-dev --package devpilot-api

# Not root: API, worker and beat all run as UID 1000 and only read /repo.
RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin app
USER 1000:1000

ENV PATH="/repo/.venv/bin:$PATH"
WORKDIR /repo/apps/api
EXPOSE 8000
# Migrations run on start; fine for a single-instance MVP. (worker/beat override the command.)
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
