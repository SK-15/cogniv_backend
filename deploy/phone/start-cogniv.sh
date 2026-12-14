#!/usr/bin/env bash
# Start (or confirm running) everything on the phone, each under a restart-on-crash loop:
#   api       uvicorn on :8080                       (pid: $APP/server.pid)
#   tunnel    cloudflared -> api./deploy.cogniv.co.in (pid: $APP/tunnel.pid)
#   hook      signed deploy webhook on :9000          (pid: $DEPLOY/hook.pid)
#   catch-up  deploy.sh every 10 min (covers pushes made while the phone was off)
# Idempotent: only starts what is not already running.
APP="$(cd "$(dirname "$0")/../.." && pwd)"
DEPLOY="${DEPLOY:-$HOME/cogniv_deploy}"
cd "$APP" || exit 1
mkdir -p "$DEPLOY"
export PYTHONUNBUFFERED=1

alive() { [ -f "$1" ] && kill -0 "$(cat "$1")" 2>/dev/null; }

if alive server.pid; then echo "api already running"; else
  . .venv/bin/activate
  setsid nohup bash -c 'echo $$ > server.pid; while true; do python run.py; echo "[exit $?] restarting in 3s"; sleep 3; done' >> app.log 2>&1 < /dev/null &
  echo "api started"
fi

if alive tunnel.pid; then echo "tunnel already running"; else
  setsid nohup bash -c 'echo $$ > tunnel.pid; while true; do cloudflared tunnel run cogniv-api; echo "[tunnel exit $?] restarting in 5s"; sleep 5; done' >> tunnel.log 2>&1 < /dev/null &
  echo "tunnel started"
fi

if [ -f "$DEPLOY/secret" ] && [ -f "$DEPLOY/hook_server.py" ]; then
  if alive "$DEPLOY/hook.pid"; then echo "hook already running"; else
    setsid nohup bash -c 'echo $$ > "'"$DEPLOY"'/hook.pid"; while true; do python "'"$DEPLOY"'/hook_server.py"; echo "[hook exit $?] restarting in 3s"; sleep 3; done' >> "$DEPLOY/hook.log" 2>&1 < /dev/null &
    echo "hook started"
  fi
  if alive "$DEPLOY/catchup.pid"; then echo "catch-up already running"; else
    setsid nohup bash -c 'echo $$ > "'"$DEPLOY"'/catchup.pid"; sleep 90; while true; do "'"$DEPLOY"'/deploy.sh" >/dev/null 2>&1; sleep 600; done' >> "$DEPLOY/catchup.log" 2>&1 < /dev/null &
    echo "catch-up started"
  fi
else
  echo "deploy hook not installed (no $DEPLOY/secret or hook_server.py) - skipping hook + catch-up"
fi
