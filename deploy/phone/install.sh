#!/usr/bin/env bash
# One-time (and idempotent) install of the deploy tooling on the phone. Run from the repo checkout:
#   ~/cogniv_backend/deploy/phone/install.sh
# Copies deploy.sh / hook_server.py into ~/cogniv_deploy (outside the git tree, so a deploy
# can never overwrite the script that is running it). Re-run after changing them.
set -eu
SRC="$(cd "$(dirname "$0")" && pwd)"
DEPLOY="${DEPLOY:-$HOME/cogniv_deploy}"
mkdir -p "$DEPLOY"
# Only touch the package manager if something is actually missing (pkg can block on prompts).
missing=0; for c in flock curl git python; do command -v "$c" >/dev/null 2>&1 || missing=1; done
if [ "$missing" = 1 ] && command -v pkg >/dev/null 2>&1; then pkg install -y util-linux curl git openssh python; fi
for f in deploy.sh hook_server.py; do
  cp "$SRC/$f" "$DEPLOY/$f.new" && chmod 700 "$DEPLOY/$f.new" && mv "$DEPLOY/$f.new" "$DEPLOY/$f"
done
chmod +x "$SRC"/*.sh
if [ ! -s "$DEPLOY/secret" ]; then
  echo "NOTE: put the shared HMAC secret (>=32 chars) in $DEPLOY/secret (chmod 600), then run start-cogniv.sh"
fi
echo "installed into $DEPLOY"
