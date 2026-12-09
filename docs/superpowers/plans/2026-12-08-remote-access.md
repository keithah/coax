# Remote Access Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cloudflare Tunnel support, user name and password sign-in for every non-local request, and an audit log.

**Architecture:** A second `CoaxHTTPServer` on 7781 (tunnel, always remote) beside 7780 (local decided by connecting
IP only). One gate in `Handler._dispatch` checks a session cookie for remote requests. Accounts, sessions and the
rate limit live in a new `app/auth.py`; the audit log in a new `app/audit.py`. On the tunnel port the handler
replaces `client_address` with `CF-Connecting-IP` once, so every existing caller records the real address.

**Tech Stack:** Python 3.13 stdlib (`hashlib.scrypt`, `secrets`, `hmac`, `ipaddress`), plain ES modules in
`app/web`, Docker Compose.

**Spec:** `docs/superpowers/specs/2026-12-08-remote-access-design.md`

## Global Constraints

- No new Python dependency.
- No knobs. Hard-coded: `TUNNEL_PORT = 7781`, `SESSION_DAYS = 30`, `TOUCH_EVERY = 60` s, `FAIL_LIMIT = 10`,
  `FAIL_WINDOW = 900` s, `AUDIT_MAX = 5 * 1024 * 1024`, scrypt n=2**14 r=8 p=1, salt 16 bytes, token 32 bytes,
  minimum password 8 characters.
- Local ranges: 127.0.0.0/8, ::1, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, fc00::/7, fe80::/10,
  100.64.0.0/10; IPv4-mapped IPv6 unwrapped first.
- `config.json` untouched. `users.json`, `sessions.json` mode 0600, atomic writes. None of the three new files in backups.
- Never log or return a password, hash, token, cookie, request body or query string.
- Local behavior unchanged: no cookie check for a local request on 7780.
- Tests: `.venv/bin/python -m unittest discover tests`. One commit per task; American English, no em dashes.

## Review Focus

1. A local request carrying a stale or bogus `coax_session` cookie: must still act as `local`, never 401. (Task 3 test.)
2. `X-Forwarded-For` / `CF-Connecting-IP` sent to 7780 from a public address: must stay remote. (Task 3 test.)
3. Tunnel request with no `CF-Connecting-IP` header (misconfigured proxy): stays remote, audit records cloudflared's
   address. (Task 3 test.)
4. Session of a deleted account or after a password change: next request 401. (Task 1 and Task 3 tests.)
5. A Watch play through the tunnel: the `<video>` GET carries the cookie and plays; the audit gets one `watch` entry
   with the real IP. (Task 3 test for the entry; Task 6 live check for playback.)

---

### Task 1: Accounts, sessions, rate limit (`app/auth.py`)

**Files:**
- Create: `app/auth.py`
- Test: `tests/test_auth.py`

**Interfaces (Produces):**
- `is_local_ip(ip: str) -> bool`
- `hash_password(pw: str) -> str` (`scrypt$16384$8$1$<salt b64>$<key b64>`), `verify_password(pw: str, stored: str) -> bool`
- `class Users(data_dir)`: `.list() -> [str]`, `.add(name, pw)`, `.set_password(name, pw)`, `.delete(name)`,
  `.check(name, pw) -> str | None` (returns the stored name, runs scrypt on a dummy hash for an unknown name),
  `.empty() -> bool`. Raises `ValueError` with a user-facing message (duplicate name, short password, unknown name).
- `class Sessions(data_dir)`: `.create(user) -> token`, `.user_for(token) -> str | None` (expired or unknown is None;
  touches last-used at most once per `TOUCH_EVERY`), `.end(token)`, `.end_user(name)`. Stores `sha256(token)` only.
- `class FailLimit()`: `.blocked(ip) -> bool`, `.failed(ip)`, `.clear(ip)`.

- [ ] **Step 1: Write failing tests** in `tests/test_auth.py`:
  `test_local_ranges` (each range above True; `8.8.8.8`, `100.128.0.1`, `2001:4860::1` False; `::ffff:192.168.1.5`
  True; `"garbage"` False), `test_hash_roundtrip` (verify True on right, False on wrong, hash starts `scrypt$16384$8$1$`),
  `test_users_file_mode_and_no_plain_password` (file mode 0600, password text not in file), `test_users_rules`
  (duplicate name case-insensitive raises, 7-char password raises), `test_session_expiry` (patch `time.time` past 30
  days → `user_for` None), `test_session_survives_reload` (new `Sessions(dir)` finds the token; raw token not in file),
  `test_end_user_ends_sessions`, `test_fail_limit` (10 failures → blocked; after 900 s → not blocked).
- [ ] **Step 2: Run** `.venv/bin/python -m unittest tests.test_auth -v`. Expected: ImportError.
- [ ] **Step 3: Implement `app/auth.py`.** A lock per store; write with tmp file plus `os.replace`, `os.chmod 0600`.
- [ ] **Step 4: Run** the same command. Expected: all pass.
- [ ] **Step 5: Commit** `Auth: accounts, sessions and a sign-in rate limit`.

### Task 2: Audit log (`app/audit.py`)

**Files:** Create `app/audit.py`; Test `tests/test_audit_log.py`

**Interfaces (Produces):** `record(data_dir, event: str, user: str, ip: str, via: str, **fields)` (adds `at`; drops any
`?query` from a `path` field; trims `name` to 64; rotates to `audit.jsonl.1` past `AUDIT_MAX`; never raises, logs
instead), `read(data_dir, limit=500) -> [dict]` newest first, reading `.1` too when needed.

- [ ] **Step 1: Failing tests:** `test_record_and_read_newest_first`, `test_path_query_dropped`
  (`path="/api/x?password=p"` → stored `/api/x`, `"password=p"` not in file), `test_rotation` (patch `AUDIT_MAX` small,
  write past it, `.1` exists, `read` returns entries from both).
- [ ] **Step 2: Run** `.venv/bin/python -m unittest tests.test_audit_log -v`. Expected: ImportError.
- [ ] **Step 3: Implement.** One module lock; append a line per call.
- [ ] **Step 4: Run.** Expected: pass.
- [ ] **Step 5: Commit** `Audit: an append-only log of sign-ins, changes and Watch plays`.

### Task 3: The gate, the tunnel listener and the auth API (`app/server.py`, `app/main.py`)

**Files:** Modify `app/server.py` (`Handler._dispatch` ~847, `CoaxHTTPServer` ~4010, `make_server` ~4036, ROUTES ~702,
`h_watch` ~2674, `App`), `app/main.py` ~226. Test `tests/test_auth_server.py` (start real servers the way
`tests/test_server_api.py` does).

**Interfaces:**
- Consumes: Task 1 and Task 2.
- Produces: `make_server(app, host="", port=7780, tunnel=False)`; `CoaxHTTPServer.tunnel: bool`;
  `App.users`, `App.sessions`, `App.fails` built from the store's data dir; `Handler.user` (`"local"` or the name)
  and `Handler.via` (`local` | `remote` | `tunnel`) set in `_dispatch`. Routes: `POST /api/auth/login` `{name, password}`
  → `{user}` + `Set-Cookie`; `POST /api/auth/logout`; `GET /api/auth/me` → `{user, local, accounts: bool}`;
  `GET /api/users` → `{users: [name]}`; `POST /api/users` `{name, password}`; `PUT /api/users/<name>` `{password}`;
  `DELETE /api/users/<name>`; `GET /api/audit?limit=` → `{entries: [...]}` with `host` added for `via=local` from
  `viewers.describe`.

- [ ] **Step 1: Failing tests:**
  - `test_local_never_checked`: 127.0.0.1 GET `/api/config` with cookie `coax_session=bogus` → 200.
  - `test_remote_needs_session`: patch `auth.is_local_ip` to return False; `/api/config` → 401 JSON; `/` → 302 to
    `/login.html`; `/healthz`, `/login.html` → 200; with no accounts, login → 403 "add an account from Settings on your
    LAN"; after adding one, login → 200 and the cookie opens `/api/config`.
  - `test_forwarding_headers_ignored_on_7780`: is_local_ip patched False, `X-Forwarded-For: 192.168.1.2` → still 401.
  - `test_tunnel_port_always_remote`: a `tunnel=True` server, request from 127.0.0.1 → 401; `/internal/channels/1`
    → 403 even with a session; `CF-Connecting-IP: 203.0.113.9` login failure → audit entry `ip == "203.0.113.9"`,
    `via == "tunnel"`; no header → entry with 127.0.0.1.
  - `test_cookie_flags`: 7780 cookie has `HttpOnly`, `SameSite=Lax`, no `Secure`; tunnel cookie has `Secure`.
  - `test_rate_limit`: 10 bad logins → 11th 429 even with the right password.
  - `test_password_change_ends_sessions`: PUT `/api/users/<name>` → old cookie 401.
  - `test_change_audited_without_body`: a local PUT `/api/config` → audit `change` entry, method, path, status,
    `user == "local"`, and no field holds the body's text.
  - `test_users_never_in_config_or_backup`: `GET /api/config` and `snapshots.create` output contain no `scrypt$`.
  - `test_watch_audited`: stub the watch start path; one `watch` entry with the channel name.
- [ ] **Step 2: Run** `.venv/bin/python -m unittest tests.test_auth_server -v`. Expected: failures.
- [ ] **Step 3: Implement.**
  - In `Handler`, right after headers are parsed (override `parse_request`, call super, then act), on a tunnel server
    set `self.client_address = (cf_ip, port)` when `CF-Connecting-IP` is a valid address.
  - In `_dispatch`, before route matching: `via` = `tunnel` if tunnel server, else `local` if `auth.is_local_ip(socket ip)`,
    else `remote`. Local → `user = "local"`. Otherwise allow the open list (`/healthz`, `/login.html`, `/app.css`,
    `/brand/`, `/login.js`, `POST /api/auth/login`), else need `sessions.user_for(cookie)` or raise 401 (page loads:
    302 to `/login.html?next=<path>`). `/internal/` on a tunnel server → 403.
  - After a POST/PUT/DELETE that matched a route, `audit.record("change", ...)` with the final status (wrap the
    dispatch so the status is known, including ApiError statuses). Login and logout record their own events.
  - `h_watch`: one `audit.record("watch", ..., channel=<name>)` when a play starts.
  - `main.py`: start a second `make_server(app, "", servermod.TUNNEL_PORT, tunnel=True)` in a thread; an `OSError` there
    logs and continues (the main port must still serve). Shut both down on a signal.
- [ ] **Step 4: Run** the new tests, then the full suite. Expected: all pass.
- [ ] **Step 5: Commit** `Remote access: sign-in for every non-local request, a tunnel port, audit of changes`.

### Task 4: Sign-in page and the 401 redirect (`app/web`)

**Files:** Create `app/web/login.html`, `app/web/login.js`; Modify `app/web/api.js` (`request`, ~110),
`app/web/app.js` (sidebar foot), `app/web/app.css`.

**Interfaces:** Consumes `/api/auth/login`, `/api/auth/me`, `/api/auth/logout`.

- [ ] **Step 1:** In `api.js` `request`, a 401 sets `location.href = "/login.html?next=" + encodeURIComponent(location.pathname + location.hash)`.
- [ ] **Step 2:** `login.html` + `login.js`: brand mark, name, password, Sign in, error line; with
  `accounts: false` from `/api/auth/me` it shows "No accounts yet. Add one in Settings > Access from your home network."
  On success go to `next` if it starts with `/` and not `//`, else `/`.
- [ ] **Step 3:** Sidebar foot: when `/api/auth/me` says `local: false`, show the user name and a Sign out link.
- [ ] **Step 4:** jsdom check against a fake fetch: a 401 from any page sets the redirect; login posts and follows `next`;
  `next=//evil.com` goes to `/`.
- [ ] **Step 5: Commit** `Sign-in page; a signed-out page goes to it`.

### Task 5: Settings > Access and the Audit tab

**Files:** Modify `app/web/pages/settings.js`, `app/web/pages/logs.js`, `app/web/app.css`.

- [ ] **Step 1:** Settings > Access card: account list, Add (name, password, confirm), Change password, Delete
  (confirm, naming the account). Uses the existing dialog helpers in `settings.js`. Short help line: LAN and Tailscale
  never sign in; everyone else does, through the tunnel or otherwise.
- [ ] **Step 2:** Logs page: tabs Log | Audit. Audit table: time, user, from (host or IP), event, details
  (method and path, status, channel). Newest first, 500 rows.
- [ ] **Step 3:** jsdom check of both; then render every new page and dialog at `iPhone 13` and desktop with the cached
  Playwright Chromium against a scratch server, and read the screenshots.
- [ ] **Step 4: Commit** `Settings > Access for accounts; Logs > Audit`.

### Task 6: Compose, `.env` examples, README

> **Superseded.** coax runs cloudflared itself (Settings > Access > Tunnel, `app/tunnel.py`); no compose service
> is added. A separate cloudflared container could not reach 7781 anyway: coax binds it to loopback.

**Files:** Modify `docker-compose.yml`, `docker-compose.vpn.yml`, `.env.example` and `.env.vpn.example` (whichever
exist for these two files), `README.md`; Test `tests/test_readme_embeds.py` (existing).

- [ ] **Step 1:** Add the `cloudflared` service to both compose files per the spec (`cloudflare/cloudflared:latest`,
  unpinned with a comment why; `deploy.replicas: ${TUNNEL:-0}`; `command: tunnel --no-autoupdate run`;
  `TUNNEL_TOKEN=${CLOUDFLARE_TUNNEL_TOKEN:-}`; base file on the default network, target `http://coax:7781`; VPN file
  `network_mode: service:gluetun`, target `http://127.0.0.1:7781`). 7781 published nowhere.
- [ ] **Step 2:** `.env` example blocks for `TUNNEL` and `CLOUDFLARE_TUNNEL_TOKEN`; README "Remote access" section
  (tunnel setup with the dashboard's public hostname, LAN and Tailscale pass, accounts, the audit log, do not
  port-forward 7780, the Cloudflare video terms note); update the embedded `<details>` copies.
- [ ] **Step 3: Run** `.venv/bin/python -m unittest tests.test_readme_embeds -v` and `docker compose -f <file> config`
  with an empty `.env` for both files. Expected: pass, and both render.
- [ ] **Step 4: Commit** `Cloudflare Tunnel in the compose files; README Remote access`.
- [ ] **Step 5 (only with the maintainer's go):** one live run through a real tunnel: sign in, one save, one remote
  Watch, check the audit entries and that the cookie reached the video request.
