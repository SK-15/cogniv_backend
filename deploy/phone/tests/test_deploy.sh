#!/usr/bin/env bash
# Off-device self-test for deploy.sh and hook_server.py. No network, no phone needed.
#   bash deploy/phone/tests/test_deploy.sh
# Prints PASS/FAIL lines and exits non-zero if anything failed.
set -u
HERE="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"
FAILS=0
HEALTH_PID=""; HOOK_PID=""
cleanup() { [ -n "$HEALTH_PID" ] && kill "$HEALTH_PID" 2>/dev/null; [ -n "$HOOK_PID" ] && kill "$HOOK_PID" 2>/dev/null; rm -rf "$T"; }
trap cleanup EXIT

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
ok()   { echo "  [PASS] $1"; }
bad()  { echo "  [FAIL] $1"; FAILS=$((FAILS + 1)); }
check(){ if eval "$2"; then ok "$1"; else bad "$1  ($2)"; fi; }
freeport() { python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])'; }

# ---------- fixture: bare origin + the "phone" checkout -------------------------------
ORIGIN="$T/origin.git"; APP="$T/app"; DEPLOY="$T/deploy"; mkdir -p "$DEPLOY"
git init -q --bare -b master "$ORIGIN"
git clone -q "$ORIGIN" "$T/dev" 2>/dev/null
( cd "$T/dev" && git checkout -q -b master && echo "flask==1" > requirements.txt && echo v1 > code.txt \
  && git add -A && git commit -qm v1 && git push -q origin master )
git clone -q "$ORIGIN" "$APP"

# fake health endpoint: healthy unless $APP/UNHEALTHY exists (checked per request)
HP=$(freeport)
APP="$APP" python3 - "$HP" > /dev/null 2>&1 <<'PY' &
import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        bad = os.path.exists(os.path.join(os.environ["APP"], "UNHEALTHY"))
        self.send_response(500 if bad else 200); self.end_headers()
        self.wfile.write(b"{}" if bad else b'{"ok":true}')
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY
HEALTH_PID=$!
sleep 0.5

export APP DEPLOY BRANCH=master HEALTH_URL="http://127.0.0.1:$HP/health" HEALTH_TIMEOUT=6
export RESTART_CMD='echo r >> "$DEPLOY/restarts"'
export INSTALL_CMD='echo i >> "$DEPLOY/installs"'
export SMOKE_CMD='test ! -f "$APP/BAD_IMPORT"'
DEPLOY_SH="$HERE/deploy.sh"

push() {   # push <message> <file> <content>  (a commit from "dev")
  ( cd "$T/dev" && echo "$3" > "$2" && git add -A && git commit -qm "$1" && git push -q origin master )
}
count() { [ -f "$1" ] && wc -l < "$1" || echo 0; }
state()  { python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$DEPLOY/state.json" "$1"; }
head_of(){ git -C "$APP" rev-parse HEAD; }

echo "1. nothing to deploy"
"$DEPLOY_SH"; rc=$?
check "exits 0" "[ $rc = 0 ]"
check "state idle" '[ "$(state state)" = idle ]'
check "no restart" '[ "$(count $DEPLOY/restarts)" = 0 ]'

echo "2. good commit"
push "v2" code.txt v2
"$DEPLOY_SH"; rc=$?
check "exits 0" "[ $rc = 0 ]"
check "head moved to origin" '[ "$(head_of)" = "$(git -C $ORIGIN rev-parse master)" ]'
check "restarted once" '[ "$(count $DEPLOY/restarts)" = 1 ]'
check "deps NOT reinstalled (requirements unchanged)" '[ "$(count $DEPLOY/installs)" = 0 ]'
check "state idle/deployed" '[ "$(state state)" = idle ] && [ "$(state detail)" = deployed ]'

echo "3. requirements.txt changed -> dependencies installed"
push "bump dep" requirements.txt "flask==2"
"$DEPLOY_SH"; rc=$?
check "exits 0" "[ $rc = 0 ]"
check "deps installed once" '[ "$(count $DEPLOY/installs)" = 1 ]'

echo "4. commit that fails the import smoke test"
GOOD=$(head_of); R0=$(count "$DEPLOY/restarts")
push "broken import" BAD_IMPORT x
"$DEPLOY_SH"; rc=$?
check "exits non-zero" "[ $rc != 0 ]"
check "still on the previous commit" '[ "$(head_of)" = "$GOOD" ]'
check "NO restart (old version never stopped)" '[ "$(count $DEPLOY/restarts)" = "$R0" ]'
check "state rolled_back" '[ "$(state state)" = rolled_back ]'
check "bad sha remembered" '[ -s $DEPLOY/failed_sha ]'
"$DEPLOY_SH"; rc=$?
check "periodic run skips the known-bad commit (exit 0, no change)" '[ $rc = 0 ] && [ "$(head_of)" = "$GOOD" ]'
"$DEPLOY_SH" --force; rc=$?
check "--force retries it (and rolls back again)" '[ $rc != 0 ] && [ "$(head_of)" = "$GOOD" ]'

echo "5. commit that starts but is unhealthy -> automatic rollback"
( cd "$T/dev" && git rm -q BAD_IMPORT && echo y > UNHEALTHY && git add -A && git commit -qm "unhealthy" && git push -q origin master )
R0=$(count "$DEPLOY/restarts")
"$DEPLOY_SH"; rc=$?
check "exits non-zero" "[ $rc = 1 ]"
check "rolled back to the good commit" '[ "$(head_of)" = "$GOOD" ]'
check "restarted twice (deploy + rollback)" '[ "$(count $DEPLOY/restarts)" = $((R0 + 2)) ]'
check "service healthy again after rollback" '[ "$(curl -s -m 3 $HEALTH_URL)" = "{\"ok\":true}" ]'
check "state rolled_back" '[ "$(state state)" = rolled_back ]'

echo "6. a fixing commit deploys and clears the failure"
( cd "$T/dev" && git rm -q UNHEALTHY && echo fixed > code.txt && git add -A && git commit -qm "fix" && git push -q origin master )
"$DEPLOY_SH"; rc=$?
check "exits 0 and advances" '[ $rc = 0 ] && [ "$(head_of)" = "$(git -C $ORIGIN rev-parse master)" ]'
check "failed_sha cleared" '[ ! -e $DEPLOY/failed_sha ]'

echo "7. force-pushed (non fast-forward) master is refused"
OLDHEAD=$(head_of)
( cd "$T/dev" && git reset -q --hard HEAD~2 && echo diverged > code.txt && git commit -qam diverged && git push -q -f origin master )
"$DEPLOY_SH"; rc=$?
check "refuses and keeps the deployed commit" '[ $rc != 0 ] && [ "$(head_of)" = "$OLDHEAD" ]'
check "reports why" 'state detail | grep -q "not a fast-forward"'
( cd "$APP" && git fetch -q origin && git reset -q --hard origin/master )   # re-sync for the next test

echo "8. locally modified tracked file is never overwritten"
push "v9" code.txt v9
echo "hand edit" >> "$APP/code.txt"
PRE=$(head_of)
"$DEPLOY_SH"; rc=$?
check "refuses" '[ $rc != 0 ] && [ "$(head_of)" = "$PRE" ]'
check "hand edit preserved" 'grep -q "hand edit" "$APP/code.txt"'
git -C "$APP" checkout -q -- code.txt

echo "10. updated deploy tooling in the repo is synced to the runtime dir after a deploy"
mkdir -p "$T/dev/deploy/phone"
echo "# new hook" > "$T/dev/deploy/phone/hook_server.py"; echo "# new deploy" > "$T/dev/deploy/phone/deploy.sh"
( cd "$T/dev" && git rm -q --ignore-unmatch BAD_IMPORT UNHEALTHY && git add -A && git commit -qm "tooling" && git push -q origin master )   # marker files can linger from the force-push in test 7
echo "stale" > "$DEPLOY/hook_server.py"; echo "stale" > "$DEPLOY/deploy.sh"
"$DEPLOY_SH"; rc=$?
check "deploy succeeded" "[ $rc = 0 ]"
check "hook_server.py synced" 'grep -q "new hook" "$DEPLOY/hook_server.py"'
check "deploy.sh synced"      'grep -q "new deploy" "$DEPLOY/deploy.sh"'
check "no leftover .new files" '[ -z "$(ls $DEPLOY/*.new 2>/dev/null)" ]'
git -C "$APP" checkout -q -- . 2>/dev/null
cp "$HERE/deploy.sh" "$DEPLOY/deploy.sh"; cp "$HERE/hook_server.py" "$DEPLOY/hook_server.py"   # restore real ones for the next section

# ---------- hook_server.py ------------------------------------------------------------
echo "9. webhook: signature, replay, input validation, status"
mkdir -p "$T/hook"
SECRET="$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 48)"
printf '%s' "$SECRET" > "$T/hook/secret"
printf '#!/usr/bin/env bash\necho "$@" > "%s/hook/ran"\n' "$T" > "$T/hook/fake_deploy.sh"; chmod +x "$T/hook/fake_deploy.sh"
cp "$DEPLOY/state.json" "$T/hook/state.json"
PORT=$(freeport)
DEPLOY="$T/hook" APP="$APP" DEPLOY_SCRIPT="$T/hook/fake_deploy.sh" HOOK_PORT=$PORT python3 "$HERE/hook_server.py" > "$T/hook/out.log" 2>&1 &
HOOK_PID=$!
for _ in $(seq 1 20); do curl -s "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && break; sleep 0.2; done
URL="http://127.0.0.1:$PORT"
SHA=$(head_of)
sign() { printf '%s.%s' "$1" "$2" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/^.* //'; }
post() {   # post <ts> <sig> <body>  -> http code
  curl -s -o /dev/null -w '%{http_code}' -X POST "$URL/deploy" -H "X-Deploy-Timestamp: $1" -H "X-Deploy-Signature: $2" -d "$3"
}
NOW=$(date +%s); BODY="{\"sha\":\"$SHA\"}"; SIG="sha256=$(sign "$NOW" "$BODY")"
check "wrong signature -> 401"            '[ "$(post $NOW sha256=deadbeef "$BODY")" = 401 ]'
check "right secret, tampered body -> 401" '[ "$(post $NOW "$SIG" "{\"sha\":\"$(printf a%.0s $(seq 40))\"}")" = 401 ]'
OLD=$((NOW - 1000)); check "stale timestamp -> 401" '[ "$(post $OLD "sha256=$(sign $OLD "$BODY")" "$BODY")" = 401 ]'
BADB='{"sha":"; rm -rf /"}'; check "non-hex sha -> 400 (nothing executed)" '[ "$(post $NOW "sha256=$(sign $NOW "$BADB")" "$BADB")" = 400 ]'
check "valid request -> 202" '[ "$(post $NOW "$SIG" "$BODY")" = 202 ]'
sleep 0.5
check "deploy script was started with --force" 'grep -q -- "--force" "$T/hook/ran"'
check "replayed request -> 409" '[ "$(post $NOW "$SIG" "$BODY")" = 409 ]'
check "GET /status rejects a bad sha" '[ "$(curl -s -o /dev/null -w %{http_code} "$URL/status?sha=nope")" = 400 ]'
check "status success when deployed head contains the sha" \
  'curl -s "$URL/status?sha=$SHA" | grep -q "\"result\": \"success\""'
push "not deployed yet" code.txt undeployed; git -C "$APP" fetch -q origin
TGT=$(git -C "$ORIGIN" rev-parse master)      # a newer commit that is NOT deployed
echo "{\"state\":\"deploying\",\"head\":\"$SHA\",\"target\":\"$TGT\",\"detail\":\"restarting\"}" > "$T/hook/state.json"
check "status deploying for the commit being deployed" 'curl -s "$URL/status?sha=$TGT" | grep -q "\"result\": \"deploying\""'
echo "{\"state\":\"rolled_back\",\"head\":\"$SHA\",\"target\":\"$TGT\",\"detail\":\"boom\"}" > "$T/hook/state.json"
check "status rolled_back for the commit that failed" 'curl -s "$URL/status?sha=$TGT" | grep -q "\"result\": \"rolled_back\""'
check "an earlier live commit is still success after a later one rolled back" 'curl -s "$URL/status?sha=$SHA" | grep -q "\"result\": \"success\""'
check "unknown path -> 404" '[ "$(curl -s -o /dev/null -w %{http_code} "$URL/nope")" = 404 ]'

echo
if [ "$FAILS" = 0 ]; then echo "All deploy tests passed."; exit 0; fi
echo "$FAILS deploy test(s) FAILED."; exit 1
