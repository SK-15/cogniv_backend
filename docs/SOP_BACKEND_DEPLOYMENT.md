# SOP: Where the backend runs, how it deploys, where the logs are

Read this BEFORE debugging anything about "the API", "production", "deployed", "is X live", or "backend is down".

## 1. The one fact that trips everyone up

Production is **NOT Render, NOT AWS, NOT Vercel**. `https://api.cogniv.co.in` is served from a **spare OnePlus Android phone** (Termux, aarch64) on the home LAN, exposed to the internet through a **Cloudflare named tunnel** (`cogniv-api`).

`https://chatbot-apis-deo7.onrender.com` is a legacy Render URL. Ignore it. Some repos/`.env` files still point at it (see section 8).

```
client -> Cloudflare edge -> cloudflared (phone) -> localhost:8080  python run.py (FastAPI)
GitHub Actions -> https://deploy.cogniv.co.in -> cloudflared -> localhost:9000 hook_server.py -> deploy.sh
```

## 2. Access

| Thing | Value |
|---|---|
| SSH (from dev PC, same LAN) | `ssh -p 8022 u0_a617@<phone-ip>` (key login, no password). **Current IP: `192.168.1.6`** (was `.9` until 2026-12-15) |
| App dir on phone | `~/cogniv_backend` (git checkout of `master`) |
| Deploy tooling on phone | `~/cogniv_deploy` |
| Tunnel config | `~/.cloudflared/config.yml` (api.cogniv.co.in -> :8080, deploy.cogniv.co.in -> :9000) |
| Boot script | `~/.termux/boot/start.sh` -> `deploy/phone/start-cogniv.sh` |
| Phone IP | **Changes** (DHCP). If SSH times out, find it: see section 2a. Public `https://api.cogniv.co.in` keeps working regardless of the LAN IP, since it goes through the Cloudflare tunnel |

Always use `ssh -o BatchMode=yes -o ConnectTimeout=10 ...` so a dead phone fails fast instead of hanging.

### 2a. Phone IP changed? Find it

Symptom: `ssh: connect to host 192.168.1.x port 8022: Connection timed out`, while `https://api.cogniv.co.in/health` is still 200 (the app is fine; only your LAN route moved).

```bash
# scan the LAN for the Termux sshd (port 8022); replace 192.168.1 with your subnet (`ip -4 addr | grep "inet 192"`)
for i in $(seq 2 254); do (timeout 1 bash -c "echo >/dev/tcp/192.168.1.$i/8022" 2>/dev/null && echo "open 192.168.1.$i") & done; wait
```

Before trusting a new address, confirm it is the same phone by its host key fingerprint (ssh will otherwise stop with "Host key verification failed", which is correct; do NOT disable host key checking):

```bash
ssh-keyscan -p 8022 -t ecdsa,ed25519 <new-ip> 2>/dev/null | ssh-keygen -lf -
# expected:
#   256 SHA256:5X3t6wC4FPN1FT7H1+aOjus2bdXP85QOJBwW5k4nSE8  (ECDSA)
#   256 SHA256:lhkHw+3yZgkpUzjsGDkMWl1Zy0s5oPOtLSuGzCIX3Uw  (ED25519)
```

If it matches, connect once with `-o StrictHostKeyChecking=accept-new`. If it does not match, it is a different device; stop.

Permanent fix (recommended): give the phone a **DHCP reservation** in the router so its IP stops changing, then update the IP in this file.

### 2b. Set up another machine (or another agent's machine) to check the phone's logs

Prereqs: the new machine is on the same Wi-Fi/LAN as the phone, and someone with access to an already-authorised machine or the phone itself can add its key.

1. **On the new machine**, make a key (skip if it has one):
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/cogniv_phone -C "cogniv-phone-<machine-name>"
   cat ~/.ssh/cogniv_phone.pub        # public key: safe to share; NEVER share the file without .pub
   ```
2. **Authorise the key on the phone.** Either:
   - from an already-authorised machine:
     ```bash
     ssh -p 8022 u0_a617@<phone-ip> 'cat >> ~/.ssh/authorized_keys' < ~/.ssh/cogniv_phone.pub   # run with the NEW key's .pub file
     ```
   - or on the phone in Termux: `echo '<paste public key line>' >> ~/.ssh/authorized_keys` (keep `chmod 600 ~/.ssh/authorized_keys`).
   Password login is not set up; key only. The phone currently has 1 authorised key (the dev PC).
3. **Find the phone's IP** (section 2a) and verify the host key fingerprint (section 2a) before the first connect.
4. **Add an alias** on the new machine, `~/.ssh/config`:
   ```
   Host cogniv-phone
       HostName 192.168.1.6          # update if the IP changes
       Port 8022
       User u0_a617
       IdentityFile ~/.ssh/cogniv_phone
       ServerAliveInterval 15
       ConnectTimeout 10
   ```
5. **Test:** `ssh cogniv-phone 'tail -n 20 ~/cogniv_backend/app.log'`. Then use the commands in section 3 with `S='ssh cogniv-phone'`.
6. **If sshd is not running** on the phone (connection refused): open Termux on the phone and run `sshd`. It starts at boot through Termux:Boot (`~/.termux/boot/start.sh`), but Android can kill Termux; keep battery optimisation off for Termux and Termux:Boot.
7. **Revoke a machine:** remove its line from the phone's `~/.ssh/authorized_keys` (the comment at the end of each line is the machine name).

Not on the same LAN (remote)? SSH to the phone is LAN-only. Use the public API (`/health`) for liveness, or ask the owner; do not expose port 8022 through the tunnel.

## 3. Logs: where to look

| Question | File on phone |
|---|---|
| API request errors, tracebacks, 401/403/500, LLM/Deepgram failures | `~/cogniv_backend/app.log` |
| Tunnel up/down, "Registered tunnel connection", DNS timeouts | `~/cogniv_backend/tunnel.log` |
| Which commit is deployed, deploy/rollback history | `~/cogniv_deploy/deploy.log` |
| Webhook hits from GitHub | `~/cogniv_deploy/hook.log` |
| Boot / Termux:Boot problems | `~/boot.log` |

Quick read-only checks:

```bash
S='ssh -o BatchMode=yes -o ConnectTimeout=10 -p 8022 u0_a617@192.168.1.6'   # update IP if it changed (section 2a)
$S 'tail -n 80 ~/cogniv_backend/app.log'                       # recent API log
$S 'grep -nE "ERROR|WARNING|Traceback| 40[0-9] | 50[0-9] " ~/cogniv_backend/app.log | tail -40'
$S 'tail -n 6 ~/cogniv_deploy/deploy.log'                       # deployed SHA ("OK now at <sha>")
$S 'git -C ~/cogniv_backend log --oneline -1'                   # same, from git
$S 'curl -s localhost:8080/health'                              # app alive locally -> {"ok":true}
$S 'pgrep -af "run.py|cloudflared|hook_server"'                 # processes
$S 'grep -nE "Registered tunnel|ERR|error" ~/cogniv_backend/tunnel.log | tail -15'
curl -s -w " %{http_code}\n" https://api.cogniv.co.in/health   # public path
```

Compare with master: `git fetch && git log --oneline origin/master -1`. Deployed SHA must match.

## 4. Deploy flow

1. Push/merge to **`master`** only. Feature branches (e.g. `launch-hardening`) are NOT deployed.
2. GitHub Actions `.github/workflows/ci.yml` runs tests, then POSTs a signed request to `https://deploy.cogniv.co.in`.
3. `hook_server.py` (port 9000) runs `deploy.sh`: fetch -> fast-forward -> install deps if `requirements.txt` changed -> import smoke test -> restart -> wait for `/health` -> **auto-rollback** on failure.
4. Restart means ~3-10 s of downtime. Docs-only pushes to master still redeploy.
5. Verify: `tail ~/cogniv_deploy/deploy.log` shows `OK now at <sha>`.

A migration (`migrations/*.sql`) is NOT run by deploy. Apply it to the Neon DB manually before deploying code that needs it.

## 5. Diagnose "API is down" (decision tree)

1. `curl -s -w " %{http_code}\n" https://api.cogniv.co.in/health`
   - **200** -> API fine; problem is client/auth/feature. Go to app.log.
   - **530 / Cloudflare error 1033** -> tunnel disconnected. Phone and app are probably fine. Go to step 3.
   - **timeout / 502 / 504** -> check step 2.
2. SSH to the phone. If SSH fails: phone off, Wi-Fi dropped, IP changed, or Termux killed. Ask the user to check the phone (plugged in, Wi-Fi, Termux open, battery optimisation off).
3. On the phone: `curl localhost:8080/health`.
   - OK -> restart `cloudflared` only: `kill -9 $(pgrep -f "cloudflared tunnel run")`. A plain `kill` can hang in graceful shutdown for minutes. The wrapper loop respawns it in ~3 s. Confirm with `tunnel.log` ("Registered tunnel connection" x4) then the public `/health`.
   - Not OK -> `tail app.log`; restart app: `kill $(pgrep -f "^python run.py")` (loop respawns it).
4. Never run a second copy of `run.py` / `cloudflared` by hand; the `while true` wrapper loops own them.

Known recurring cause: `cloudflared` stays alive but loses its edge connection after DNS timeouts. No watchdog exists yet (proposed, not implemented).

## 6. Config & secrets

- App config: `~/cogniv_backend/.env` on the phone (gitignored). The dev PC has its own `.env`; the two are NOT synced. When a key changes, update BOTH, then restart the app.
- Never print, log, commit or paste key values. Compare lengths/prefixes only.
- Do not edit the phone's `.env`, kill processes, or push to `master` without the user's OK (production, outward-facing).
- Known past gotcha: `GENAI_API_KEY` was two keys joined with `#` (invalid). One key per line.
- Setting a key on the phone without printing it: pipe it over SSH to a temp file, merge it into `.env` with a small script, delete the temp file. Back up first (`cp .env .env.bak-<why>`) and delete old backups afterwards: they contain old keys.
- `DEEPGRAM_API_KEY` must have **Member or higher** permission or `/deepgram/token` returns 502 (`POST /v1/auth/grant` -> 403).

## 7. Related components

- Desktop app: `~/Projects/whisperer-v2` (Electron). Default backend `https://api.cogniv.co.in`. Releases are built when a `v*` tag is pushed. A backend fix does not change installed desktop apps.
- Website: `~/Projects/cognive` (Vercel), `cogniv-app` docs.
- DB: Neon Postgres (+ Neon Auth, `neon_auth."user"` holds roles; admin = `role='admin'`).
- Auth: app-issued HS256 JWTs (1 h access, 30 d rotating refresh). Refresh-token **reuse beyond 30 s revokes all of that user's sessions**; shows as `Refresh token reuse for user ...; revoking all sessions` in app.log, then 401s.
- LLM (`modules/llm.py`): **Gemini primary, Kimi (Moonshot) fallback.**
  - Answers use `GEMINI_ANSWER_MODEL` (default `gemini-3.5-flash`, thinking off, ~0.8 s to first word; benchmarked 2026-12-15). OCR uses `gemini-3.8-flash`.
  - If Gemini raises an error **before the first token** (e.g. `429 RESOURCE_EXHAUSTED` quota), the same request is retried on Kimi (`KIMI_MODEL`, default `kimi-k2.6`, thinking disabled, base URL `https://api.moonshot.ai/v1`). Errors after text has started are not retried. Look for `LLM stream_gemini failed before first token ... falling back to stream_kimi` in `app.log`.
  - Keys in `.env` (both phone and dev PC): `GENAI_API_KEY` (one key, no `#`), `KIMI_API_KEY`. Without `KIMI_API_KEY` there is no fallback.
  - The Gemini key currently in use is the one from the Kitab CMS project, so quota/billing is shared with it. The old free-tier key allowed only 20 req/day.
  - Provider requests from old clients (`openai`/`anthropic`) are routed to Gemini (`ENABLED_PROVIDERS`).

## 8. Stale references (still point at Render, not yet changed)

`cognive/session/session.js`, `cognive/.env.example`, `cognive/vercel.json` CSP `connect-src`, `whisperer-v2/.env` `BACKEND_URL`, `cogniv-app` docs. Update the website CSP before moving fully off Render.

## 9. Debugging a user-reported error

1. Get the endpoint + status code + approx time (user's client log).
2. `grep` that path in `app.log` on the phone around that time. The log is the source of truth, not Render/Cloudflare dashboards.
3. Check auth lines for that user id (`Refresh token reuse`, `401`).
4. Check the third-party call (Gemini/Deepgram/Google) failure line that precedes a 5xx.
5. Confirm the deployed SHA contains the fix (section 3/4) before telling the user it's fixed.
