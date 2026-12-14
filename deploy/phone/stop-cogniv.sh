#!/usr/bin/env bash
# Stop the API, tunnel, deploy hook and catch-up loop. (A running deploy.sh is left to finish.)
APP="$(cd "$(dirname "$0")/../.." && pwd)"
DEPLOY="${DEPLOY:-$HOME/cogniv_deploy}"
stop_loop() {   # pidfile: kill the supervisor loop first so it cannot respawn, then its child
  [ -f "$1" ] || return 0
  local sup; sup=$(cat "$1")
  kill "$sup" 2>/dev/null
  pkill -P "$sup" 2>/dev/null
  rm -f "$1"
}
stop_loop "$APP/server.pid"
stop_loop "$APP/tunnel.pid"
stop_loop "$DEPLOY/hook.pid"
stop_loop "$DEPLOY/catchup.pid"
echo stopped
