# ADR 0001 — How the worker gets to Docker

- **Status:** ACCEPTED (2026-12-03) — option **A** for local development; recommendation **C is a
  mandatory condition before any PUBLIC deployment**. Work on C and on the egress rules is frozen
  until a deployment decision is made.
- **Date:** 2026-12-03
- **Relates to:** residual risk #2 in `docs/architecture.md`, `docs/egress-plan.md`

## Context

The scan worker must start containers (cloner, analyzer) and delete them. Today it does so through
`tecnativa/docker-socket-proxy` (the only service that mounts `docker.sock`), which filters by HTTP
method and path against an explicit allowlist (`CONTAINERS, VOLUMES, INFO, PING, VERSION, POST,
DELETE`; `EXEC, IMAGES, NETWORKS, ...` denied; tested against the real proxy).

**The gap.** The proxy does not look at request bodies. `POST /containers/create` is allowed, so
anything that can talk to the proxy can create `{"HostConfig": {"Privileged": true, "Binds":
["/:/host"]}}` and own the host. `test_proxy.py::test_KNOWN_RESIDUAL_RISK_...` demonstrates it. The
only thing standing in the way is that `sandbox.py` builds HostConfig from constants and that the
worker is the only client.

**Why the worker is the realistic attacker.** It is the component that parses data produced by
untrusted code (the analyzer's NDJSON, later LLM output and file contents), uses Celery/Redis
deserialization paths, and has the DB credentials. A bug there turns "worker compromised" into
"host compromised" *because* it can speak arbitrary Docker API.

Drivers: remove "worker compromise ⇒ host root"; keep Linux-server and Docker-Desktop-dev both
working; small operational surface; testable in CI; do not block the egress plan.

## Options

### A. Keep as is (single client, constant HostConfig) — *current*
- Pro: nothing to build; fully tested at the level of "what the worker asks for".
- Con: the property "the worker cannot ask for a privileged container" is a convention, not an
  enforced control. Any code execution inside the worker is host root.
- Cost: 0. Acceptable only for a private, single-tenant, non-public deployment.

### B. Proxy (or daemon plugin) that filters request bodies
Either a custom allowlisting HTTP proxy that parses `containers/create` and rejects any HostConfig
that deviates from the two known shapes, or an OPA/authz plugin loaded into `dockerd`.
- Pro: keeps the Docker API as the interface; enforcement outside the worker.
- Con: Docker's request schema is large and versioned (defaults, aliases, `--mount` vs `Binds`,
  case variants); a deny-list is bypassable, so it must be a strict *equality allowlist* of the
  entire HostConfig, which means re-implementing `sandbox.py` constants a second time. The authz
  plugin variant is configured on the host's `dockerd` (outside compose, absent on Docker
  Desktop), and OPA policy tests are a new discipline for the team.
- Cost: medium-high; fragile across Docker versions.

### C. A narrow `sandbox-runner` service instead of the Docker API — **recommended**
A small internal service owns `docker.sock`. It exposes a *domain* API, not Docker's:
`POST /scans/{scan_id}/clone {url}`, `POST /scans/{scan_id}/analyze`, `DELETE /scans/{scan_id}`,
`POST /reap`, `GET /health`. The spec builders (`clone_container_kwargs`, `analyze_container_kwargs`)
and the wait/kill/timeout logic move into it; the worker no longer imports `docker` or sees a
socket, a proxy or an allowlist.
- Pro: a compromised worker can only say "clone this validated GitHub URL for scan X" — it cannot
  name an image, a mount, a capability or a network. The runner validates `scan_id` (UUID) and the
  URL with the existing `parse_github_url`; its input surface is four fixed-shape requests. The
  existing golden/real-container tests move with the code; the proxy and its allowlist test
  disappear. Works unchanged on Linux and Docker Desktop.
- Con: one more service to build and run (~300 lines + tests); the runner is still root-equivalent,
  so its code must stay tiny and must never parse repository content (it relays the analyzer's
  stdout bytes with the existing 64 MiB cap and the worker still validates them).
- Cost: medium (≈ 1–2 days incl. moving tests and compose/CI changes). Reuses most of what exists.

### D. Rootless Docker/Podman, or gVisor for the sandbox containers
Two different things, often conflated:
- *Rootless daemon*: a stolen socket yields an unprivileged user instead of host root.
  Con: networking is slirp4netns/pasta, `DOCKER-USER` + `INPUT` egress rules do not apply the same
  way (conflicts with `docs/egress-plan.md`), slower I/O, cgroup limits need delegation.
- *gVisor (`runsc`) runtime* for the cloner/analyzer: protects against **container escape via
  kernel bugs** when running hostile repositories. It does nothing about a compromised worker
  creating a privileged container, and `runsc` network/`host-gateway` behaviour must be re-tested.
- Cost: medium-high operational; valuable as *defence in depth*, not as the fix for this gap.

## Recommendation

1. **Adopt C** as the fix for residual risk #2. It is the only option that makes "the worker cannot
   obtain a privileged container" a property of the architecture rather than of a code convention,
   and it is cheaper and less fragile than B.
2. **Stay on A until C ships**, and keep the README "do not deploy publicly" in force (it is already
   required by the egress risk).
3. **Treat gVisor (D) as a later hardening step** for running hostile code, after C and the egress
   filter; revisit rootless only if the egress design is redone for it.

## Decision

Accepted by the owner on 2026-12-03:

1. **A (keep as is)** while the project runs locally / privately.
2. **C (`sandbox-runner`) must exist before any PUBLIC deployment.** It is a deployment gate, listed
   in the README next to "НЕ деплоить публично".
3. C, the egress rules (`docs/egress-plan.md`) and gVisor are **frozen** until the owner decides to
   deploy; they are not started and their documents are not extended before that.

Whatever is chosen later, the invariant tests stay: no `docker.sock` in the worker, only one
service mounts it, the HostConfig of each role is asserted against an independent reference in
real containers.
