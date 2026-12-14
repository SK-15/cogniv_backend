#!/usr/bin/env bash
# Deploy the latest origin/$BRANCH on this host.
#
#   fetch -> fast-forward -> (install deps if requirements.txt changed)
#         -> import smoke test (BEFORE restart: a bad commit causes no downtime)
#         -> restart API -> wait for /health
#         -> on any failure: roll back to the previous commit and restart.
#
# Idempotent and safe to run at any time (webhook, boot, periodic catch-up).
# Serialised by a lock, so overlapping deploys queue instead of racing.
#
#   deploy.sh            normal run (skips a commit that already failed here)
#   deploy.sh --force    retry even a commit that previously failed
#
# Everything host-specific is overridable through env vars so the script can be
# tested off-device (see tests/test_deploy.sh).
set -u

APP="${APP:-$HOME/cogniv_backend}"
DEPLOY="${DEPLOY:-$HOME/cogniv_deploy}"
BRANCH="${BRANCH:-master}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8080/health}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-150}"   # a cold start after a dependency change can be slow on a phone
SMOKE_CMD="${SMOKE_CMD:-$APP/.venv/bin/python -c 'import app.main'}"
RESTART_CMD="${RESTART_CMD:-restart_api}"
INSTALL_CMD="${INSTALL_CMD:-install_deps}"

FORCE=0
for a in "$@"; do [ "$a" = "--force" ] && FORCE=1; done

mkdir -p "$DEPLOY"
LOG="$DEPLOY/deploy.log"
STATE="$DEPLOY/state.json"
FAILED_SHA="$DEPLOY/failed_sha"

log() { echo "$(date '+%F %T') $*" >> "$LOG"; }

# write_state <state> <head> <target> <detail>   (atomic; read by hook_server.py)
write_state() {
  local detail
  detail=$(printf '%s' "${4:-}" | tr -d '"\\' | tr '\n' ' ' | cut -c1-200)
  printf '{"state":"%s","head":"%s","target":"%s","detail":"%s","updated":%s}\n' \
    "$1" "$2" "$3" "$detail" "$(date +%s)" > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
}

install_deps() {
  # Termux has no wheels for cryptography/pymupdf: they come from pkg / pypdf instead.
  local req="$DEPLOY/requirements.filtered.txt"
  grep -viE '^(cryptography|pymupdf)==' "$APP/requirements.txt" > "$req"
  (
    . "$APP/.venv/bin/activate"
    export ANDROID_API_LEVEL=30 MATHLIB=m
    pip install -q -r "$req"
  ) >> "$LOG" 2>&1
}

restart_api() {
  # start-cogniv.sh runs the API under a supervisor loop (pid in server.pid) that
  # restarts it 3s after it exits. Stop the python child; the loop brings up the new code.
  local sup child i
  sup=$(cat "$APP/server.pid" 2>/dev/null || true)
  if [ -n "$sup" ] && kill -0 "$sup" 2>/dev/null; then
    child=$(pgrep -P "$sup" -f run.py | head -1)
    if [ -n "$child" ]; then
      kill -TERM "$child" 2>/dev/null
      for i in $(seq 1 20); do kill -0 "$child" 2>/dev/null || break; sleep 1; done
      kill -0 "$child" 2>/dev/null && kill -KILL "$child" 2>/dev/null   # stuck on open streams
    fi
  else
    "$APP/deploy/phone/start-cogniv.sh" >> "$LOG" 2>&1
  fi
}

wait_healthy() {
  local waited=0
  while [ "$waited" -lt "$HEALTH_TIMEOUT" ]; do
    [ "$(curl -s -m 3 "$HEALTH_URL")" = '{"ok":true}' ] && return 0
    sleep 2; waited=$((waited + 2))
  done
  return 1
}

# Keep the runtime copies in $DEPLOY in step with the repo. They live outside the git tree so
# a deploy never rewrites the script that is executing; we write a NEW file and rename it
# (the running bash keeps its old inode). A changed hook_server.py is picked up when its
# supervisor loop restarts it, which we trigger last.
sync_tooling() {
  local f hook_changed=0
  for f in deploy.sh hook_server.py; do
    if [ -f "$APP/deploy/phone/$f" ] && ! cmp -s "$APP/deploy/phone/$f" "$DEPLOY/$f"; then
      cp "$APP/deploy/phone/$f" "$DEPLOY/$f.new" && chmod 700 "$DEPLOY/$f.new" && mv "$DEPLOY/$f.new" "$DEPLOY/$f" \
        && log "updated deploy tooling: $f"
      [ "$f" = hook_server.py ] && hook_changed=1
    fi
  done
  if [ "$hook_changed" = 1 ] && [ -f "$DEPLOY/hook.pid" ]; then
    pkill -TERM -P "$(cat "$DEPLOY/hook.pid")" -f hook_server.py 2>/dev/null || true
  fi
}

# ---- serialise ---------------------------------------------------------------
exec 9>"$DEPLOY/deploy.lock"
flock -w 1800 9 || { log "could not get the deploy lock"; exit 1; }

cd "$APP" || { log "app dir $APP missing"; exit 1; }
OLD=$(git rev-parse HEAD)

fail_early() {   # nothing was changed yet
  log "FAILED: $1"
  write_state failed "$OLD" "${NEW:-$OLD}" "$1"
  exit 1
}

write_state deploying "$OLD" "$OLD" "fetching"
timeout 120 git fetch -q origin "$BRANCH" || fail_early "git fetch failed (network or deploy key?)"
NEW=$(git rev-parse "origin/$BRANCH") || fail_early "cannot resolve origin/$BRANCH"

if [ "$NEW" = "$OLD" ]; then
  write_state idle "$OLD" "$NEW" "up to date"
  exit 0
fi

if [ "$FORCE" != 1 ] && [ -f "$FAILED_SHA" ] && [ "$(cat "$FAILED_SHA")" = "$NEW" ]; then
  log "skip ${NEW:0:8}: it already failed on this host (use --force to retry)"
  write_state failed "$OLD" "$NEW" "previous attempt failed; waiting for a newer commit"
  exit 0
fi

git merge-base --is-ancestor "$OLD" "$NEW" \
  || fail_early "origin/$BRANCH is not a fast-forward of ${OLD:0:8} (force-push?); refusing"
if ! git diff --quiet || ! git diff --cached --quiet; then
  fail_early "tracked files are modified on the host; refusing to overwrite"
fi

REQ_CHANGED=0
git diff --quiet "$OLD" "$NEW" -- requirements.txt || REQ_CHANGED=1
RESTARTED=0

rollback() {
  log "ROLLBACK to ${OLD:0:8}: $1"
  echo "$NEW" > "$FAILED_SHA"
  git reset -q --hard "$OLD"
  [ "$REQ_CHANGED" = 1 ] && { write_state deploying "$OLD" "$NEW" "rolling back dependencies"; eval "$INSTALL_CMD"; }
  if [ "$RESTARTED" = 1 ]; then
    write_state deploying "$OLD" "$NEW" "rolling back: restarting"
    eval "$RESTART_CMD"
    if ! wait_healthy; then
      log "CRITICAL: rollback to ${OLD:0:8} is also unhealthy"
      write_state failed "$OLD" "$NEW" "$1; ROLLBACK ALSO UNHEALTHY - needs manual fix"
      exit 2
    fi
  fi
  write_state rolled_back "$OLD" "$NEW" "$1"
  exit 1
}

log "DEPLOY ${OLD:0:8} -> ${NEW:0:8} (requirements changed: $REQ_CHANGED)"
write_state deploying "$OLD" "$NEW" "merging"
git merge -q --ff-only "$NEW" || rollback "fast-forward merge failed"

if [ "$REQ_CHANGED" = 1 ]; then
  write_state deploying "$OLD" "$NEW" "installing dependencies"
  eval "$INSTALL_CMD" || rollback "dependency install failed"
fi

write_state deploying "$OLD" "$NEW" "smoke test"
eval "$SMOKE_CMD" >> "$LOG" 2>&1 || rollback "import smoke test failed (old version still serving)"

write_state deploying "$OLD" "$NEW" "restarting"
RESTARTED=1
eval "$RESTART_CMD"
wait_healthy || rollback "/health not OK within ${HEALTH_TIMEOUT}s after restart"

rm -f "$FAILED_SHA"
write_state idle "$NEW" "$NEW" "deployed"
log "OK now at ${NEW:0:8}"
sync_tooling
exit 0
