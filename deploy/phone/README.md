# Deploying the API to the phone (Termux)

`push to master -> CI tests -> signed webhook -> phone deploys -> health check (auto-rollback)`

| File | Runs on | Purpose |
|---|---|---|
| `.github/workflows/ci.yml` | GitHub | Tests every push/PR; on `master` after green tests, calls the phone's webhook and waits for the result |
| `deploy.sh` | phone | fast-forward to `origin/master`, install deps if `requirements.txt` changed, import smoke test, restart, wait for `/health`, **roll back on failure** |
| `hook_server.py` | phone | HMAC-signed webhook (`POST /deploy`, `GET /status`) exposed at `deploy.cogniv.co.in` through the existing Cloudflare tunnel |
| `start-cogniv.sh` / `stop-cogniv.sh` | phone | API, tunnel, hook and a 10-minute catch-up loop, each under a restart-on-crash loop |
| `install.sh` | phone | copies `deploy.sh` and `hook_server.py` to `~/cogniv_deploy/` (outside the git tree) |
| `tests/test_deploy.sh` | CI / laptop | off-device test of every deploy path and the webhook's security checks |

## Safety properties
- The webhook never executes anything from the request. It only triggers `deploy.sh`, which fetches and deploys the tip of `origin/master` itself. Requests need a valid HMAC over `timestamp.body`, within 5 minutes, and cannot be replayed.
- A commit that fails to import is rejected **before** the running server is touched (no downtime).
- A commit that starts but fails `/health` is rolled back automatically; the bad SHA is remembered and not retried until a newer commit arrives (or `deploy.sh --force`).
- Non-fast-forward (force-pushed) history and locally edited tracked files are refused.
- The 10-minute catch-up loop covers pushes made while the phone was off.

## One-time setup on the phone
1. Read-only **deploy key**: `ssh-keygen -t ed25519 -f ~/.ssh/cogniv_deploy_key -N ""`, add the `.pub` under GitHub repo -> Settings -> Deploy keys (leave "write access" **off**), and add to `~/.ssh/config`:
   ```
   Host github.com-cogniv
     HostName github.com
     User git
     IdentityFile ~/.ssh/cogniv_deploy_key
     IdentitiesOnly yes
   ```
2. Turn `~/cogniv_backend` into a checkout (keeps `.env`, `.venv`, logs - they are untracked/ignored):
   ```
   cd ~/cogniv_backend && git init -q && git remote add origin git@github.com-cogniv:SK-15/cogniv_backend.git \
     && git fetch origin master && git reset --hard origin/master && git branch -M master && git branch -u origin/master
   ```
3. `deploy/phone/install.sh`, then put the shared secret in `~/cogniv_deploy/secret` (`chmod 600`) and add the **same** value as the GitHub Actions secret `DEPLOY_HMAC_SECRET`.
4. Add `hostname: deploy.cogniv.co.in -> http://localhost:9000` to `~/.cloudflared/config.yml` (above the catch-all) and `cloudflared tunnel route dns cogniv-api deploy.cogniv.co.in`.
5. Point `~/.termux/boot/start.sh` at `~/cogniv_backend/deploy/phone/start-cogniv.sh`, then run it once.

## Operating it
- Logs: `~/cogniv_deploy/deploy.log` (what happened), `hook.log`, `state.json` (current state).
- Manual deploy: `~/cogniv_deploy/deploy.sh` (add `--force` to retry a commit that failed).
- Roll back by hand: `git -C ~/cogniv_backend reset --hard <sha>` then restart (or push a revert; that is the normal route).
- Rotate the secret: change `~/cogniv_deploy/secret` and the GitHub secret together, restart `hook_server.py`.
- If Cloudflare's Bot Fight Mode challenges GitHub's runners, add a WAF skip rule for `deploy.cogniv.co.in` + `POST /deploy` + header `X-Deploy-Signature`.
