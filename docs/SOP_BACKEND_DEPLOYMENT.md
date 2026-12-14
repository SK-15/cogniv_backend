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
| SSH (from dev PC, same LAN) | `ssh -p 8022 u0_a617@192.168.1.9` (key login, no password) |
| App dir on phone | `~/cogniv_backend` (git checkout of `master`) |
| Deploy tooling on phone | `~/cogniv_deploy` |
| Tunnel config | `~/.cloudflared/config.yml` (api.cogniv.co.in -> :8080, deploy.cogniv.co.in -> :9000) |
| Boot script | `~/.termux/boot/start.sh` -> `deploy/phone/start-cogniv.sh` |
| Phone IP | 192.168.1.9 can change; if SSH times out check the router / phone Wi-Fi first |

Always use `ssh -o BatchMode=yes -o ConnectTimeout=10 ...` so a dead phone fails fast instead of hanging.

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
S='ssh -o BatchMode=yes -o ConnectTimeout=10 -p 8022 u0_a617@192.168.1.9'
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
- `DEEPGRAM_API_KEY` must have **Member or higher** permission or `/deepgram/token` returns 502 (`POST /v1/auth/grant` -> 403).

## 7. Related components

- Desktop app: `~/Projects/whisperer-v2` (Electron). Default backend `https://api.cogniv.co.in`. Releases are built when a `v*` tag is pushed. A backend fix does not change installed desktop apps.
- Website: `~/Projects/cognive` (Vercel), `cogniv-app` docs.
- DB: Neon Postgres (+ Neon Auth, `neon_auth."user"` holds roles; admin = `role='admin'`).
- Auth: app-issued HS256 JWTs (1 h access, 30 d rotating refresh). Refresh-token **reuse beyond 30 s revokes all of that user's sessions**; shows as `Refresh token reuse for user ...; revoking all sessions` in app.log, then 401s.
- LLM: Gemini only (`modules/llm.py` `ENABLED_PROVIDERS`). Free-tier key = 20 req/day, then 429.

## 8. Stale references (still point at Render, not yet changed)

`cognive/session/session.js`, `cognive/.env.example`, `cognive/vercel.json` CSP `connect-src`, `whisperer-v2/.env` `BACKEND_URL`, `cogniv-app` docs. Update the website CSP before moving fully off Render.

## 9. Debugging a user-reported error

1. Get the endpoint + status code + approx time (user's client log).
2. `grep` that path in `app.log` on the phone around that time. The log is the source of truth, not Render/Cloudflare dashboards.
3. Check auth lines for that user id (`Refresh token reuse`, `401`).
4. Check the third-party call (Gemini/Deepgram/Google) failure line that precedes a 5xx.
5. Confirm the deployed SHA contains the fix (section 3/4) before telling the user it's fixed.
