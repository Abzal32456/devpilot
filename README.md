# DevPilot

AI platform for analysing GitHub repositories: scanner, architecture mapper, AI code review.

> **Status:** Phase 1 (Foundation) — monorepo, infra, FastAPI health, GitHub login, migrations.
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

## How auth works

1. The browser signs in through Auth.js (GitHub OAuth, scope `read:user user:email`, JWT session cookie).
2. Server components call FastAPI through `apps/web/lib/api.ts`, which mints a **5-minute HS256 token**
   (`sub` = GitHub id) signed with `AUTH_JWT_SECRET`.
3. FastAPI verifies it (`app/core/security.py`) and upserts the row in `users` on first sight.

The browser never talks to the API directly and never sees the API token.
