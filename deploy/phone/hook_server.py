#!/usr/bin/env python3
"""Signed deploy webhook for the phone (stdlib only).

Listens on 127.0.0.1 and is exposed to GitHub Actions through the Cloudflare tunnel
(deploy.cogniv.co.in -> this port).

    POST /deploy            body {"sha": "<40 hex>"}  -> runs deploy.sh, replies 202
    GET  /status?sha=<sha>  -> {"result": pending|deploying|success|failed|rolled_back}
    GET  /healthz           -> ok

Security model: the request only *triggers* deploy.sh, which always deploys the tip of
origin/<branch> after fetching it itself. Nothing from the request is ever executed or
interpolated into a command, so the worst a valid caller can do is redeploy master.
Requests must carry an HMAC-SHA256 over "<timestamp>.<body>" with the shared secret, be
within 5 minutes of now, and cannot be replayed.
"""
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

APP = os.environ.get("APP", os.path.expanduser("~/cogniv_backend"))
DEPLOY = os.environ.get("DEPLOY", os.path.expanduser("~/cogniv_deploy"))
DEPLOY_SCRIPT = os.environ.get("DEPLOY_SCRIPT", os.path.join(DEPLOY, "deploy.sh"))
HOST = os.environ.get("HOOK_HOST", "127.0.0.1")
PORT = int(os.environ.get("HOOK_PORT", "9000"))
MAX_SKEW_S = 300
MAX_BODY = 4096
MIN_SPAWN_GAP_S = 5
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

with open(os.path.join(DEPLOY, "secret"), "rb") as f:
    SECRET = f.read().strip()
if len(SECRET) < 32:
    sys.exit("refusing to start: deploy secret must be at least 32 characters")

_seen: dict[str, float] = {}      # signature -> expiry (replay protection)
_lock = threading.Lock()
_last_spawn = 0.0


def log(msg: str) -> None:
    print(f"{time.strftime('%F %T')} {msg}", flush=True)


def read_state() -> dict:
    try:
        with open(os.path.join(DEPLOY, "state.json")) as f:
            return json.load(f)
    except Exception:
        return {"state": "idle", "head": "", "target": "", "detail": ""}


def is_ancestor(sha: str, of: str) -> bool:
    if not (sha and of):
        return False
    r = subprocess.run(["git", "-C", APP, "merge-base", "--is-ancestor", sha, of],
                       capture_output=True, timeout=15)
    return r.returncode == 0


def status_for(sha: str) -> dict:
    st = read_state()
    state, head, target = st.get("state"), st.get("head", ""), st.get("target", "")
    if is_ancestor(sha, head):
        result = "success"          # the running commit already contains it (even if a LATER deploy failed)
    elif state == "deploying":
        result = "deploying"
    elif state in ("failed", "rolled_back") and (target == sha or is_ancestor(sha, target)):
        result = state
    else:
        result = "pending"          # accepted, deploy.sh has not picked it up yet
    return {"sha": sha, "result": result, "detail": st.get("detail", "")}


class Handler(BaseHTTPRequestHandler):
    server_version = "cogniv-deploy"

    def log_message(self, fmt, *args):           # route access logs through log()
        log("%s %s" % (self.headers.get("CF-Connecting-IP", self.client_address[0]), fmt % args))

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/healthz":
            return self._send(200, {"ok": True})
        if u.path == "/status":
            sha = (parse_qs(u.query).get("sha") or [""])[0]
            if not SHA_RE.match(sha):
                return self._send(400, {"error": "sha must be 40 lowercase hex chars"})
            return self._send(200, status_for(sha))
        self._send(404, {"error": "not found"})

    def do_POST(self):
        global _last_spawn
        if urlparse(self.path).path != "/deploy":
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send(400, {"error": "bad length"})
        if length <= 0 or length > MAX_BODY:
            return self._send(413, {"error": "bad body size"})
        body = self.rfile.read(length)

        try:
            ts = int(self.headers.get("X-Deploy-Timestamp", ""))
        except ValueError:
            return self._send(401, {"error": "bad timestamp"})
        if abs(time.time() - ts) > MAX_SKEW_S:
            return self._send(401, {"error": "timestamp outside allowed window"})

        sig = self.headers.get("X-Deploy-Signature", "")
        expected = "sha256=" + hmac.new(SECRET, f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            log("REJECTED: bad signature")
            return self._send(401, {"error": "bad signature"})

        try:
            sha = json.loads(body).get("sha", "")
        except Exception:
            return self._send(400, {"error": "bad json"})
        if not isinstance(sha, str) or not SHA_RE.match(sha):
            return self._send(400, {"error": "sha must be 40 lowercase hex chars"})

        now = time.time()
        with _lock:
            for k in [k for k, exp in _seen.items() if exp < now]:
                del _seen[k]
            if sig in _seen:
                return self._send(409, {"error": "replayed request"})
            if now - _last_spawn < MIN_SPAWN_GAP_S:
                return self._send(429, {"error": "slow down"})
            _seen[sig] = now + 2 * MAX_SKEW_S
            _last_spawn = now

        out = open(os.path.join(DEPLOY, "deploy.out"), "ab")
        subprocess.Popen([DEPLOY_SCRIPT, "--force"], stdout=out, stderr=out,
                         stdin=subprocess.DEVNULL, start_new_session=True)
        log(f"ACCEPTED deploy for {sha[:8]}")
        self._send(202, {"accepted": True, "sha": sha})


if __name__ == "__main__":
    log(f"listening on {HOST}:{PORT}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
