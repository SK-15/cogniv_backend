# Cogniv backend: agent notes

## Production deployment (READ FIRST)
Production `https://api.cogniv.co.in` runs on a **spare Android phone (Termux) behind a Cloudflare tunnel**, NOT on Render/AWS/Vercel. Logs are on the phone (`~/cogniv_backend/app.log`, `tunnel.log`, `~/cogniv_deploy/deploy.log`), reached with `ssh -p 8022 u0_a617@<phone-ip>` (IP was 192.168.1.6 on 2026-12-15 and changes; SOP section 2a explains how to find it, 2b how to set up another machine). LLM: Gemini primary (`gemini-3.5-flash`), Kimi fallback on pre-first-token errors. Only `master` pushes deploy (via GitHub Actions -> signed webhook -> `deploy.sh`).

Before investigating any bug, outage, "is it deployed", or log question, follow **`docs/SOP_BACKEND_DEPLOYMENT.md`** (access, log locations, deploy flow, outage decision tree, secrets rules).

Rules:
- Check the phone's `app.log` for errors; do not look at Render dashboards.
- Verify "deployed" by comparing the phone's SHA (`deploy.log`) with `origin/master`.
- Ask before editing the phone's `.env`, restarting processes, or pushing to `master` (production).
- Never print or commit secrets. Run `migrations/*.sql` manually; deploy does not.
- Tests: `.venv/bin/python -m unittest discover -s test_cases`.
