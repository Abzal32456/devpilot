#!/bin/sh
# Clone container entrypoint. Runs as UID 1000 with every capability dropped and a read-only root.
# It HAS network access (it must reach github.com) and clones UNTRUSTED data, so:
#   * only https, no redirects, no hooks, no submodules, no LFS, no tags, depth 1;
#   * size and file-count watchdog while git runs, post-clone checks afterwards;
#   * symlinks that leave the checkout are deleted.
# Nothing here executes anything from the repository. Exit codes are mapped in app/services/sandbox.py.
set -u

log() { echo "clone: $*" >&2; }

REPO_URL="${REPO_URL:?REPO_URL is required}"
MAX_REPO_KB="${MAX_REPO_KB:-204800}"
MAX_FILES="${MAX_FILES:-20000}"
CLONE_TIMEOUT_S="${CLONE_TIMEOUT_S:-280}"
SANDBOX_STRICT_HOSTS="${SANDBOX_STRICT_HOSTS:-1}"

WORK=/work
DEST="$WORK/repo"

# --- 1. the container must not be able to name the Docker host -------------------------------
# `host.docker.internal` is the door to services on the host. On Docker Desktop it exists in every
# container, so a dev override may set SANDBOX_STRICT_HOSTS=0; production keeps the default (1).
if [ "$SANDBOX_STRICT_HOSTS" != "0" ]; then
  if getent hosts host.docker.internal >/dev/null 2>&1; then
    log "sandbox breach attempt: host.docker.internal resolves inside the clone container"
    exit 22
  fi
fi

# --- 2. the URL again (the worker validated it; the last line of defence) ------------------
if ! echo "$REPO_URL" | grep -Eq '^https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$'; then
  log "refusing a URL that is not https://github.com/<owner>/<name>"
  exit 12
fi

# --- 3. clone ---------------------------------------------------------------------------------
export HOME=/tmp
export GIT_TERMINAL_PROMPT=0
export GIT_ALLOW_PROTOCOL=https
export GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_GLOBAL=/dev/null

rm -rf "$DEST" "$WORK/meta.json" /tmp/clone.err

git \
  -c protocol.allow=never \
  -c protocol.https.allow=always \
  -c http.followRedirects=false \
  -c core.hooksPath=/dev/null \
  -c submodule.recurse=false \
  -c core.symlinks=true \
  -c advice.detachedHead=false \
  clone --depth 1 --single-branch --no-tags -- "$REPO_URL" "$DEST" 2>/tmp/clone.err &
GIT_PID=$!

# Watchdog: size every 10 s during the first minute, then every 30 s; shell-level timeout.
elapsed=0
next_check=10
verdict=""
while kill -0 "$GIT_PID" 2>/dev/null; do
  sleep 1
  elapsed=$((elapsed + 1))
  if [ "$elapsed" -ge "$CLONE_TIMEOUT_S" ]; then
    verdict="timeout"
    break
  fi
  if [ "$elapsed" -ge "$next_check" ]; then
    size_kb=$(du -sk "$DEST" 2>/dev/null | cut -f1)
    if [ "${size_kb:-0}" -gt "$MAX_REPO_KB" ]; then
      verdict="too_large"
      break
    fi
    if [ "$elapsed" -lt 60 ]; then next_check=$((elapsed + 10)); else next_check=$((elapsed + 30)); fi
  fi
done

if [ -n "$verdict" ]; then
  kill -9 "$GIT_PID" 2>/dev/null
  pkill -9 git 2>/dev/null
  wait "$GIT_PID" 2>/dev/null
  log "clone aborted: $verdict after ${elapsed}s"
  if [ "$verdict" = "timeout" ]; then exit 13; fi
  exit 20
fi

wait "$GIT_PID"
rc=$?
if [ "$rc" -ne 0 ]; then
  tail -n 5 /tmp/clone.err >&2
  if grep -qiE "repository not found|not found|could not read username|authentication failed|terminal prompts disabled" /tmp/clone.err; then
    exit 11
  fi
  exit 12
fi

# --- 4. post-clone checks -------------------------------------------------------------------
cd "$WORK" || exit 12

size_kb=$(du -sk repo | cut -f1)
if [ "${size_kb:-0}" -gt "$MAX_REPO_KB" ]; then
  log "repository is ${size_kb} KB, limit ${MAX_REPO_KB} KB"
  exit 20
fi

entries=$(find repo -path repo/.git -prune -o -print | wc -l)
if [ "$entries" -gt "$MAX_FILES" ]; then
  log "repository has ${entries} entries, limit ${MAX_FILES}"
  exit 21
fi

# Symlinks that resolve outside the checkout are removed (the analyzer would skip them anyway).
removed=$(find repo -path repo/.git -prune -o -type l -exec sh -c '
  for l; do
    t=$(readlink -f -- "$l" 2>/dev/null || true)
    case "$t" in
      /work/repo/*) ;;
      *) rm -f -- "$l" && echo x ;;
    esac
  done' sh {} + | wc -l)
if [ "$removed" -gt 0 ]; then log "removed ${removed} symlinks pointing outside the repository"; fi

# --- 5. metadata for the analyzer (only values that pass a strict pattern) -------------------
sha=$(git -C repo rev-parse HEAD 2>/dev/null)
branch=$(git -C repo symbolic-ref --short -q HEAD 2>/dev/null)
meta="{"
if echo "$sha" | grep -Eq '^[0-9a-f]{40}$'; then meta="$meta\"commit_sha\":\"$sha\","; fi
if echo "$branch" | grep -Eq '^[A-Za-z0-9._/@+-]{1,255}$'; then meta="$meta\"default_branch\":\"$branch\","; fi
meta="${meta%,}}"
printf '%s' "$meta" > "$WORK/meta.json"

log "done: ${size_kb} KB, ${entries} entries"
exit 0
