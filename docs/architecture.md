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

### Sandboxing (Phase 2) — implemented in 2.2
`network=none` and `git clone` are incompatible, so cloning is two steps, in two different containers joined only by a
per-scan named volume (`devpilot-scan-<scan_id>`, removed after the scan; leftovers are reaped by label after 30 min):
1. **Cloner** (`infra/docker/clone.sh`) — network on (`devpilot-clone`, icc off). `git clone --depth 1 --single-branch
   --no-tags` with `GIT_ALLOW_PROTOCOL=https`, `http.followRedirects=false`, `core.hooksPath=/dev/null`,
   `submodule.recurse=false`; no LFS in the image. Watchdog (`du` every 10 s, then 30 s), post-clone size / file-count
   checks, symlinks leaving the checkout are deleted. 1 CPU / 512 MB / 5 min.
2. **Analyzer** (`devpilot_analyzer.scan`) — `network=none`, checkout mounted read-only, never follows symlinks, writes
   NDJSON to stdout (64 MB cap). 1 CPU / 1 GB / 10 min.

Both: UID 1000, `cap_drop ALL`, `no-new-privileges`, read-only rootfs, PID limit, `Init=true` (docker-init, no tini).
The whole HostConfig is built from constants in `app/services/sandbox.py`; the GitHub token never enters a container.

The worker has **no** `docker.sock`. It talks to a `docker-socket-proxy` over an internal network; the proxy has an
explicit section allowlist (containers, volumes, info, ping, version; exec/build/images/swarm/secrets/... denied).
Three timeout layers: shell inside the cloner (280 s) < container wait+kill by the worker (300 s / 600 s) < Celery hard
limit (1080 s). The reaper age (30 min) is asserted in tests to exceed the sum of all timeouts plus slack.

**All liveness timestamps come from the database clock** (`clock_timestamp()`), never from Python: API and workers are
different hosts with different clocks. The reaper likewise uses the Docker daemon's own clock.

`SANDBOX_STRICT_HOSTS` (default **1**): the cloner aborts if `host.docker.internal` resolves. Docker Desktop injects that
name everywhere, so it is relaxed ONLY in `infra/docker-compose.override.yml` (dev); a test forbids it in the base file.

**Residual risks (known, accepted for the MVP):**
- The cloner has internet access and, on a flat host network, reach to whatever is next to the Docker host (no egress
  filter). Measured by `tests/sandbox_real/test_egress.py` (strict xfail); plan: `docs/egress-plan.md`. **Do not deploy
  publicly until it is closed.**
- The proxy filters by method and path, not by request body, and creating an exec instance passes (it can never be
  started). Protection against a privileged container rests only on the constant HostConfig in `sandbox.py`.
  Options and recommendation: `docs/adr/0001-docker-api-access-for-the-sandbox.md` (owner decides).
- The proxy itself runs as root inside its image (read-only, all caps dropped, internal network).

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
