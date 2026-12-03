# DevPilot

AI platform for analysing GitHub repositories: scanner, architecture mapper, AI code review.

> **Status:** Phase 2 (Repository Scanner) in progress — sandboxed clone + scan, `/api/repos` endpoints,
> file listing (`GET /api/repos/{id}/files`). No UI for repositories yet.
> Roadmap and decisions: [docs/architecture.md](docs/architecture.md).

> ## ⛔ НЕ деплоить публично
>
> Контейнер-клонировщик пока не имеет egress-фильтра: из него достижимы внутренняя сеть хоста и
> (в облаке) metadata-сервис `169.254.169.254`. Скан чужих репозиториев на публичном сервере до
> закрытия этого риска небезопасен. План и тесты: [docs/egress-plan.md](docs/egress-plan.md),
> `apps/api/tests/sandbox_real/test_egress.py`. Предупреждение убирается только вместе с
> `EGRESS_FILTER_IMPLEMENTED = True` в этом тесте (это проверяется тестом).
>
> Второе условие публичного деплоя: узкий `sandbox-runner` вместо Docker API у воркера
> ([ADR 0001](docs/adr/0001-docker-api-access-for-the-sandbox.md), вариант C, Accepted как обязательное
> условие). До решения о деплое egress-правила и runner заморожены.

## Layout

```
apps/api              FastAPI + SQLAlchemy + Alembic
apps/web              Next.js 15 (App Router), Tailwind, shadcn/ui, Auth.js
packages/analyzer     Python library (tree-sitter, graph, static analysis) — stub until Phase 3
packages/shared-types TypeScript types generated from the API's OpenAPI schema
infra                 docker-compose + Dockerfiles
```

## Prerequisites

Docker, Node 22+, [pnpm 9](https://pnpm.io), [uv](https://docs.astral.sh/uv/) (it installs Python 3.11 for you: `uv python install 3.11`).

## Quick start

```powershell
Copy-Item .env.example .env        # then fill in the values (see below)
pnpm install
uv sync
pnpm dev:infra                     # Postgres (pgvector) on :5433, Redis on :6379
pnpm migrate                       # Alembic: upgrade head
pnpm dev:api                       # http://localhost:8000/docs
pnpm dev:web                       # http://localhost:3000
```

### `.env`

| Variable | What |
| --- | --- |
| `AUTH_GITHUB_ID`, `AUTH_GITHUB_SECRET` | GitHub OAuth App. Homepage `http://localhost:3000`, callback `http://localhost:3000/api/auth/callback/github` |
| `AUTH_SECRET` | Auth.js session encryption key (`openssl rand -base64 32`) |
| `AUTH_JWT_SECRET` | Secret shared by web (signs) and api (verifies), ≥ 32 chars |

Postgres is published on **5433** (not 5432) so it does not clash with a local Postgres. Override with `POSTGRES_PORT`
and update `DATABASE_URL` accordingly.

## Everyday commands

| Command | Does |
| --- | --- |
| `pnpm test:api` | pytest (the migration test needs `pnpm dev:infra`; it is skipped otherwise) |
| `pnpm test:web` | vitest |
| `pnpm typecheck` | `tsc --noEmit` for the web app |
| `pnpm migration:new "message"` | Alembic autogenerate a revision |
| `pnpm gen:types` | Re-export OpenAPI and regenerate `packages/shared-types` — run after changing API schemas |
| `pnpm up:app` | Whole stack in containers (needs a filled `.env`); dev: merges `docker-compose.override.yml` (relaxes `SANDBOX_STRICT_HOSTS`) |
| `pnpm up:app:strict` | Same, base compose only: on Docker Desktop clones abort with "sandbox breach attempt" (by design) |
| `pnpm smoke:sandbox` | Real scan of `octocat/Hello-World` through worker -> docker-proxy -> sandbox containers |
| `pnpm test:docker` | Only the tests that run REAL containers (they fail, not skip, without Docker; `ALLOW_SKIP_DOCKER=1` skips and prints a banner) |

## CI

`.github/workflows/ci.yml` (GitHub Actions) has four jobs; **a red run means the phase is not closed**.
Docker tests may not be skipped in CI: the gate `scripts/ci_assert_no_skips.py` fails the job on any skip,
except tests marked `requires_cloud_vm(reason=...)`, which it lists as NOT VERIFIED.

Run the same checks locally, one after another (never two pytest runs in parallel: they share a Docker network):

```powershell
pnpm dev:infra                                   # Postgres + Redis, needed by the integration tests
uv sync --frozen
uv run ruff check apps packages
uv run pytest -m "not docker" --junitxml=junit-unit.xml
uv run python scripts/ci_assert_no_skips.py junit-unit.xml --min-tests 300
uv run pytest -m docker apps/api/tests/sandbox_real -v --junitxml=junit-docker.xml
uv run python scripts/ci_assert_no_skips.py junit-docker.xml --min-tests 90
pnpm typecheck; pnpm test:web
```

On Windows/Docker Desktop one docker test is skipped by design (`requires_cloud_vm`: the cloud metadata
service can only be tested on a cloud VM) and a few analyzer tests skip (symlinks/mkfifo/long paths); on
Linux CI only the `requires_cloud_vm` one may skip. After changing API schemas run `pnpm gen:types`
(`tests/test_openapi_types_drift.py` fails on stale types).

## API (Phase 2)

All routes need `Authorization: Bearer <5-min JWT>`; errors always look like
`{"error": {"code": "...", "message": "..."}}`. Interactive docs: `http://localhost:8000/docs`.

| Route | Does |
| --- | --- |
| `GET /api/me` | current user |
| `POST /api/repos` `{url}` | add a GitHub repo and queue a scan (202) |
| `GET /api/repos`, `GET /api/repos/{id}` | list / one |
| `POST /api/repos/{id}/scan` | rescan (202; 409 if one is running) |
| `GET /api/repos/{id}/files?limit&offset&after_path` | files of the last successful scan, ordered by path (bytewise); `limit` 1..500 (default 100), `offset` 0..10000 **or** `after_path` (keyset cursor = previous `next_after_path`), not both |
| `DELETE /api/repos/{id}` | delete (204) |

## Before the first `git push`

- `.env` is git-ignored and was never committed (the whole history was scanned: only placeholders, test values
  and the dev-only default `DEV_JWT_SECRET`, which the API refuses outside `ENVIRONMENT=development`).
- Commits carry the author name/e-mail from `git config`: check `git log --format='%an <%ae>' | sort -u`
  and use your GitHub no-reply address if the e-mail must not be public.
- Do not deploy publicly (see the notice at the top).

## How auth works

1. The browser signs in through Auth.js (GitHub OAuth, scope `read:user user:email`, JWT session cookie).
2. Server components call FastAPI through `apps/web/lib/api.ts`, which mints a **5-minute HS256 token**
   (`sub` = GitHub id) signed with `AUTH_JWT_SECRET`.
3. FastAPI verifies it (`app/core/security.py`) and upserts the row in `users` on first sight.

The browser never talks to the API directly and never sees the API token.
