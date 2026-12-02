# DevPilot — architecture decisions

Living document. Each entry: decision, why, and when to revisit.

## Phases

1. **Foundation** — monorepo, infra, health, GitHub login, migrations. *(done)*
2. **Repository Scanner** — `POST /repos`, Celery clone in a sandbox, file index, languages (pygments), manifests.
3. **Architecture Mapper** — tree-sitter (py + ts), graph in DB, SCC cycles (networkx), React Flow, LLM summary.
4. **AI Code Review** — chunking + pgvector, RAG, review prompt, results page.
5. **Polish** — scan history, container limits, logging, README.

## Decisions

### Web → API authentication
Auth.js session cookies are encrypted (JWE) and opaque to FastAPI. The Next.js server therefore signs a separate
5-minute HS256 JWT (`iss=devpilot-web`, `aud=devpilot-api`, `sub=<github id>`) with `AUTH_JWT_SECRET`; FastAPI verifies it
and upserts the user. No Auth.js DB adapter: `users` is the single user table, owned by the API.
*Revisit:* if the API gets non-web clients (CLI, GitHub App) — then move to an OIDC-style issuer or API keys.

### GitHub scope
`read:user user:email` — public repositories only. We do not persist the GitHub access token.
*Revisit in Phase 2:* private repos need `repo` scope or, preferably, a GitHub App with per-repo installation tokens.

### Sandboxing (Phase 2)
`network=none` and `git clone` are incompatible, so cloning is two steps:
1. **Fetch container** — network on, only runs `git clone` (no hooks, no submodules, no LFS), writes to a volume.
2. **Analysis container** — `network=none`, read-only mount, CPU/RAM/pids limits, non-root, no capabilities.

The Celery worker needs to start containers. Mounting `docker.sock` is root-equivalent on the host, so use a
`docker-socket-proxy` that only allows container create/start/stop/remove.

### Python / SQLAlchemy
Python 3.11, SQLAlchemy 2.0 with the **sync** `psycopg` v3 driver in both API (`def` endpoints) and Celery.
One set of models, one session factory. Async can be added to hot paths later if needed.

### LLM and embeddings (Phase 3–4)
`LLMProvider` (OpenAI / Anthropic) for text generation. Anthropic has no embeddings endpoint, so embeddings get a
separate `EmbeddingProvider` (OpenAI, Voyage or local). Embedding dimension is fixed per column, so the vector table
is created in Phase 4 once the provider is chosen.

### Database
Postgres 16 with pgvector (`pgvector/pgvector:pg16`). The `vector` extension is created in migration `0001`.
Constraint names follow a naming convention (`app/db/base.py`) so autogenerate and downgrades stay deterministic.

### Tooling versions
- Next.js 15 (React 19) and Auth.js v5 beta; Tailwind 3 (shadcn-compatible), TypeScript 5 (openapi-typescript needs the
  JS compiler API, so not TS 7).
- Node 22 LTS in Docker and `.nvmrc`; Python 3.11 via uv.
- Dev Postgres is exposed on host port 5433 to avoid clashing with a locally installed Postgres.
