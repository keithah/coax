# Built-in Tunnel Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** coax runs cloudflared itself: Free (quick tunnel) or the user's Cloudflare account (Test, Connect, DNS).
**Architecture:** `app/tunnel.py` supervises one cloudflared process from config `tunnel`; `app/cloudflare.py` is a
small urllib client for the API; server routes `GET/PUT /api/tunnel`, `POST /api/tunnel/test`, `POST /api/tunnel/connect`.
**Tech Stack:** Python stdlib, cloudflared 2026.11.2 binary in the image.
**Spec:** `docs/superpowers/specs/2026-12-08-remote-access-design.md` (Addendum).

## Global Constraints
- No new Python dependency; no env-var settings; secrets masked in GET and logs; tunnel token only in the child's env.
- 7781 bound to 127.0.0.1. Backoff 5 s doubling to 60 s. Tunnel name `coax-<hostname with dots as dashes>`.
- One commit per task; offline tests against a fake Cloudflare API and a fake cloudflared script.

## Review Focus
1. Switching mode while cloudflared runs: the old process is gone (by PID, whole group) before the new one starts.
2. A save that sends the mask for `api_token` keeps the saved token; a changed hostname clears what Connect stored.
3. cloudflared missing from PATH (running outside the image): a clear error state, no crash loop in the log.
4. Connect run twice: reuses the tunnel and the record, creates nothing new.
5. A token that can edit tunnels but not DNS: tunnel connected, DNS shown as a manual record.

### Task 1: Image and compose
Files: `Dockerfile`, `docker-compose.yml`, `docker-compose.vpn.yml`, `.env.example`, `.env.vpn.example`, `README.md`,
`AGENTS.md`, `app/main.py` (7781 on 127.0.0.1), `.github/workflows/image.yml` (smoke: `cloudflared --version`).
- [ ] Download both binaries, record SHA-256, add the pinned install step; check it in a throwaway container.
- [ ] Remove the compose service and `.env` blocks; resync README embeds; `tests.test_readme_embeds` OK. Commit.

### Task 2: Free mode
Files: create `app/tunnel.py`, `tests/test_tunnel.py`; modify `app/config.py` (mask, validation), `app/hub.py`
(`_learn_secrets`), `app/server.py` (routes, App.tunnel), `app/main.py` (start/stop), `app/web/pages/settings.js`.
Interfaces: `Tunnel(store, binary="cloudflared")`: `.apply()`, `.stop()`, `.status() -> {mode, state, url, error, hostname}`.
- [ ] Tests (fake cloudflared script): url parsed and state `connected`; stop kills the group; restart after exit;
  account mode passes `TUNNEL_TOKEN` in env, not argv; missing binary -> state `error`, one log line.
- [ ] Route tests: PUT free with no accounts -> 400; GET masks `api_token`/`tunnel_token`; mask keeps saved token.
- [ ] Implement; Settings card (mode, address, state); commit.

### Task 3: Account mode
Files: create `app/cloudflare.py`, `tests/test_cloudflare.py`; modify `app/server.py`, `settings.js`, README.
Interfaces: `cloudflare.test(token, hostname) -> dict`, `cloudflare.connect(token, hostname, saved) -> dict`.
- [ ] Fake API tests: test finds zone/account and reports access; connect creates tunnel + config + CNAME; second
  connect reuses both; other record -> `dns: conflict`, untouched; DNS 403 -> `dns: manual` with the record.
- [ ] Implement; card: token, hostname, Test, Connect, results; README section; render phone + desktop; commit.
