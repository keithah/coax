# Client API Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give coax one client API, `/client/v1`, that every client (Apple, Kodi, Android, web, Roku) can use: roles
on accounts and routes, per-device tokens, Plex Home style profiles, PIN linking for TVs, one `streams` descriptor per
channel, and a DRM relay in front of FastChannels.

**Architecture:** Roles, devices, profile PINs and link codes extend `app/auth.py`. Every entry in
`Handler.ROUTES` gains a minimum role, checked once in `Handler._dispatch`. `_identify` learns a bearer token beside
the session cookie. A new `app/clientapi.py` holds the pure logic behind thin `h_client_*` handlers, reusing
`app/pvr.py` for lineups, channels and EPG. A new `app/drmrelay.py` forwards manifest, certificate and license calls
to FastChannels using only addresses coax already resolved for that channel.

**Tech Stack:** Python 3.13 stdlib (`hashlib`, `hmac`, `secrets`), `requests` through `app/providers/net.py`, plain
ES modules in `app/web`.

**Spec:** "Coax Apple client: scope and spec" (Dec 22, 2026). Export it to
`docs/superpowers/specs/2026-12-22-coax-clients-design.md` before Task 1.

**Written against:** `keithah/coax` main at `18d6814`, the `fairplay` branch at `a111993`, and
`keithah/fastchannels` `fairplay` at `f5295c4`.

## Global Constraints

- No new Python dependency.
- `config.json` gains one key only: `access.require_signin_at_home` (default `false`). Everything else new lives in
  `/data/users.json`, `/data/devices.json` and `/data/server.json`, mode 0600, atomic writes, never in a backup.
- Never log or return a password, PIN, hash, token, device code, cookie, request body or query string. `_Redact`
  must also mask the `t=` media token (Task 10).
- Unchanged for machines on the LAN: `/stream`, `/output`, `/hdhr`, `/livetv`, `/vod`, `/pvr/v1` and the Xtream
  Codes paths keep today's rules whatever `require_signin_at_home` says. Channels DVR must never need an account.
- `/pvr/v1` answers stay byte-compatible for the current `pvr.coax` add-on. New fields are additive only.
- An install with no accounts behaves exactly as today.
- Existing accounts become `admin`. The last admin can never be deleted or demoted.
- The relay never fetches an address taken from a request. It uses only what `fastchannels.resolve` stored for the
  channel.
- Tests: `.venv/bin/python -m unittest discover tests`. One commit per task; American English, no em dashes.
- Per CLAUDE.md: back up `config.json` before any live test, never restart coax while someone is watching.

## Review Focus

1. A local request with no cookie and no token on 7780 still acts as `local` with full access when
   `require_signin_at_home` is false. (Task 2 test.)
2. A bearer token wins over LAN trust: a viewer token sent from a LAN address is a viewer, never `local`. (Task 4.)
3. Every route has a role. A route added later without one fails a test, and an unannotated route is refused at
   run time. (Task 2.)
4. A manager never receives a provider line's user name or password, masked or not, and a manager's save cannot
   change one. (Task 3.)
5. Role changes, password changes and deletes end that user's sessions and device tokens at once. (Tasks 1, 4.)
6. Profile switching cannot raise a device above what its linker could grant unless the target profile's PIN is
   entered. (Task 6.)
7. Link codes: single use, 10 minutes, approval counts against the failed sign-in limit, the device code never
   appears in the audit log. (Task 7.)
8. The relay refuses a channel the caller's lineup does not offer, and never follows a redirect to a private
   address. (Task 9.)

## File Map

| File | Change |
| --- | --- |
| `app/auth.py` | Roles, `Devices`, profile PINs, `Links` |
| `app/server.py` | Role column on `ROUTES`, bearer in `_identify`, `h_client_*` and `h_drm_*` handlers, masking by role |
| `app/clientapi.py` | New. Server info, profiles, `streams` descriptor, channel and EPG answers |
| `app/drmrelay.py` | New. Manifest, certificate, license forwarding |
| `app/pvr.py` | `stream_descs()` returning the ordered list; `stream_desc()` keeps its answer |
| `app/providers/fastchannels.py` | From the `fairplay` branch: capture FairPlay fields |
| `app/mdns.py` | TXT gains `id` and `client` |
| `app/config.py` | `access.require_signin_at_home` default and validation |
| `app/web/pages/settings.js`, `app/web/api.js` | Roles, devices, PINs, the home sign-in switch |
| `app/web/link.html`, `app/web/link.js` | New. The page a TV's QR code opens |
| `docs/client-api/openapi.yaml` | New. The contract every client builds against |
| `tests/test_roles.py`, `tests/test_devices.py`, `tests/test_client_api.py`, `tests/test_link.py`, `tests/test_drm_relay.py` | New |
| `tests/fixtures/clientapi/*.json` | New. Recorded answers shared with the client repos |

---

### Task 0: Rebase the `fairplay` branch

The branch predates recent main work: its diff against main removes the Kodi output switch (`pvr.enabled`),
`_game_drm` and `tests/test_streamprobe.py`. Those removals are drift, not intent.

- [ ] Rebase `fairplay` onto main. Keep from it only: the FairPlay fields in `fastchannels.resolve`
      (`server_certificate`, `server_certificate_url`, `content_id`, `req_data`, `wrapper`, `unwrapper`,
      `unwrapper_params`), `"fairplay": "com.apple.fps"` in `pvr.KEY_SYSTEMS`, the certificate rule in
      `_complete_drm`, and the `fairplay=1` preview parameter.
- [ ] Restore everything the old base dropped. `git diff main...fairplay --stat` should list only
      `app/providers/fastchannels.py`, `app/pvr.py`, their tests and the README section.
- [ ] Full suite passes. Commit, then merge to main before Task 8.

### Task 1: Roles on accounts (`app/auth.py`)

**Files:** Modify `app/auth.py`, `tests/test_auth.py`. Create `tests/test_roles.py`.

**Interfaces:**

```python
ROLES = ("viewer", "recorder", "manager", "admin")          # ascending
def role_at_least(role, minimum): ...                        # unknown role is below viewer

class Users:
    def role(self, name): ...                                # stored role; a user with none is "admin"
    def detail(self): ...                                    # [{"name", "role", "app": bool, "pin": bool}]
    def add(self, name, password, role="admin"): ...
    def set_role(self, name, role): ...                      # ValueError when it would leave no admin
    def delete(self, name): ...                              # same guard
```

- [ ] Write failing tests: a legacy `users.json` entry with no `role` reads as admin; `set_role` to each role;
      unknown role rejected; demoting or deleting the last admin raises; `detail()` never includes a hash.
- [ ] Implement. `list()` keeps returning names only, since many callers use it.
- [ ] Run tests, commit.

### Task 2: A minimum role on every route (`app/server.py`)

**Files:** Modify `app/server.py`. Create tests in `tests/test_roles.py`.

- [ ] `ROUTES` entries become `(method, regex, handler, role)`. `role` is one of `ROLES`, or `"open"` (no identity
      needed, today's `OPEN_PATHS`), or `"machine"` (today's LAN rules for `/stream`, `/output`, `/hdhr`, `/livetv`,
      `/vod`, `/pvr/v1`, Xtream Codes, `/internal`).
- [ ] `_identify` sets `self.role`: `local` is `admin`; a signed-in user gets `users.role(name)`.
- [ ] In `_dispatch`, after the route matches and before the handler runs: refuse with 403 `"your account cannot
      do this"` when `role_at_least(self.role, route_role)` is false. A route with no role is refused with 500 and
      logged, so a missing annotation cannot ship silently.
- [ ] Assign roles by these rules, then adjust the exceptions listed under them:

| Rule | Role |
| --- | --- |
| `GET /api/guide*`, `GET /api/watch*`, `POST /api/watch/*/stop` (own play), `GET /api/auth/me`, `GET /api/version`, `GET /api/languages` | viewer |
| Any other `GET /api/*` | manager |
| `POST` and `PUT` under `/api/*` that edit channels, lineups, guide, sports, providers, settings, suggestions, notifications, automatch, egress tests, status stop, switch, feed, unblock, `POST /api/backups` | manager |
| Every `DELETE`; `bulk-delete`; backup restore and delete; `/api/users*`; `/api/tunnel*`; `/api/access*`; `/api/dvr*` admin actions; Plex, Jellyfin and Emby connect, disconnect, remove; `/api/audit*`; `GET /api/log/download` | admin |

- [ ] Tests: one table-driven test walks `ROUTES` and asserts every entry has a valid role; one asserts each row of
      the spec's role table against a real server with a user of each role; one asserts a no-accounts install and a
      `local` request behave as before.
- [ ] `GET /api/auth/me` adds `"role"`. The web UI reads it in Task 3.
- [ ] Run tests, commit.

### Task 3: Provider logins and the web UI by role

**Files:** Modify `app/server.py`, `app/config.py`, `app/web/api.js`, `app/web/app.js`,
`app/web/pages/settings.js`, `app/web/pages/providers.js`. Tests in `tests/test_roles.py`, `tests/test_ui_pages.py`.

- [ ] For a caller below admin, `GET /api/config`, `GET /api/providers` and `GET /api/providers/<id>` omit each
      line's `username` and `password` entirely and add `"logins_hidden": true`.
- [ ] For a caller below admin, `PUT /api/config`, `PUT /api/providers/<id>` and `POST /api/providers` keep stored
      line logins whatever the body holds, and refuse a new provider or a new line (403): both need a login.
- [ ] `_redact_logins` in text answers (test connection messages) already masks; confirm it runs for managers.
- [ ] Web UI: hide pages and buttons the role cannot use (viewer sees Guide and Watch; recorder the same until the
      recorder ships; manager everything except Access and delete buttons). The server check stays the real one.
- [ ] Settings, Access, Accounts: a role picker per account, disabled on the last admin.
      `PUT /api/users/<name>/role {role}` (admin) calls `users.set_role`, then `sessions.end_user` and
      `devices.end_user`.
- [ ] Node jsdom test for the hidden controls, per CLAUDE.md "Verify UI bugs in Node". Render at phone and desktop
      size before commit.

### Task 4: Device tokens (`app/auth.py`, `_identify`)

**Files:** Modify `app/auth.py`, `app/server.py`. Create `tests/test_devices.py`.

**Interfaces:**

```python
class Devices:                                   # /data/devices.json
    def create(self, user, name, kind, cap): ... # -> (device_id, token). kind: "app" | "tv" | "home". cap: a role
    def lookup(self, token): ...                 # -> {"id","user","name","kind","cap"} or None; touches "used"
    def list(self, user=None): ...               # never a token or hash
    def set_user(self, device_id, user): ...     # profile switch
    def rename(self, device_id, name): ...
    def revoke(self, device_id): ...
    def end_user(self, name): ...
```

Tokens are `secrets.token_urlsafe(32)`, stored as SHA-256 like sessions. No expiry; `used` is touched at most once
a minute. A device unused for 180 days is dropped at load.

- [ ] `_identify`: when the request carries `Authorization: Bearer <token>`, look it up first, on either port. A
      valid token sets `self.user`, `self.role = min(users.role(user), device cap)`, `self.device`, and leaves
      `self.via` as it was. An invalid token is 401 at once, never a fall back to `local`.
- [ ] Bearer requests skip `_refuse_cross_site` (a browser page cannot set that header cross-site without a
      preflight coax never grants).
- [ ] `users.set_password`, `delete` and `set_role` callers also call `devices.end_user`.
- [ ] `GET /api/devices` (admin: all; others: own), `DELETE /api/devices/<id>`, `PUT /api/devices/<id>` (rename).
- [ ] Audit events: `device_added`, `device_revoked`, with device name and kind, never the token.
- [ ] Tests for Review Focus 2 and 5. Commit.

### Task 5: `/client/v1` foundation

**Files:** Create `app/clientapi.py`, `tests/test_client_api.py`, `docs/client-api/openapi.yaml`. Modify
`app/server.py`.

| Route | Role | Answer |
| --- | --- | --- |
| `GET /client/v1/server` | open | `{id, name, version, api: 1, accounts: bool, signin_at_home: bool, link: true, remote_url}` |
| `POST /client/v1/login {name, password, device_name, kind}` | open | `{token, device_id, user, role}` |
| `POST /client/v1/logout` | viewer | Revokes the calling device |
| `GET /client/v1/me` | viewer | `{user, role, device: {id, name, kind}, home: bool}` |

- [ ] `server.json` in `/data`: `{"id": uuid4, "key": 32 random bytes b64}` made once at start. `id` is public;
      `key` signs media tokens (Task 10) and is reserved for the later rendezvous service.
- [ ] `remote_url` is the tunnel's current address when the tunnel runs, else `""`.
- [ ] `login` reuses `FailLimit` and the `login` / `login_failed` audit events with `via_client: true`.
- [ ] Add `/client/v1/server` and `/client/v1/login` to the open set; unsigned requests to other `/client/` paths
      get 401 JSON, never a redirect (same branch `/pvr/` uses in `_dispatch`).
- [ ] Start `openapi.yaml` with these four routes. Each later task adds its routes to it in the same commit.
- [ ] Save each tested answer as `tests/fixtures/clientapi/<name>.json`; a test asserts the live answer has exactly
      the fixture's keys. The client repos copy these fixtures.

### Task 6: Profiles and the home rule

**Files:** Modify `app/auth.py`, `app/config.py`, `app/server.py`, `app/clientapi.py`, `app/web/pages/settings.js`.
Tests in `tests/test_client_api.py`.

- [ ] `Users.set_pin(name, pin)` / `clear_pin(name)` / `check_pin(name, pin)`. A PIN is 4 to 8 digits, stored with
      scrypt like a password. `PUT /api/users/<name>/pin` and `DELETE` are admin, or the user themself.
- [ ] `access.require_signin_at_home` in config, default false, with a Settings, Access switch (admin). Turning it
      on with no accounts is refused, as the tunnel is.
- [ ] `GET /client/v1/profiles` returns `[{name, role, pin: bool}]`. Allowed for a device token, or for an
      unsigned local request when the switch is off. Otherwise 401.
- [ ] `POST /client/v1/profiles/select {name, pin?, device_name?, kind?}`:
  - Unsigned local request, switch off: creates a `home` device for that profile with `cap = admin` and returns
    its token. PIN required when the profile has one.
  - Device token: `devices.set_user`. PIN required when the profile has one. With no PIN, allowed only when the
    profile's role is at most the device's `cap`.
  - Wrong PIN counts against `FailLimit` keyed by device id and address.
- [ ] When the switch is on, an unsigned local request to `/api/*`, `/client/v1/*` (except the open ones) and the
      web UI is treated as remote: 401 or the login redirect. Machine routes are untouched.
- [ ] Tests for Review Focus 1 and 6, and that Channels DVR style requests (`/stream`, `/output`) still work with
      the switch on. Commit.

### Task 7: PIN linking

**Files:** Modify `app/auth.py`, `app/server.py`. Create `app/web/link.html`, `app/web/link.js`,
`tests/test_link.py`.

**Interfaces:**

```python
class Links:                                     # in memory only; a restart drops pending links
    def start(self, name, kind): ...             # -> {"device_code", "user_code", "expires_in": 600, "interval": 3}
    def approve(self, user_code, user, cap): ... # -> True; single use
    def poll(self, device_code): ...             # -> "pending" | "expired" | (user, cap, name, kind)
```

`user_code` is 6 characters from `APP_ALPHABET`; `device_code` is `token_urlsafe(32)`. At most 20 pending links.

| Route | Role | Notes |
| --- | --- | --- |
| `POST /client/v1/link/start {device_name, kind}` | open | Limited per address |
| `POST /client/v1/link/poll {device_code}` | open | Returns `{status}` or `{token, device_id, user, role}` once, then forgets the link |
| `POST /client/v1/link/approve {user_code, role?}` | viewer | `role` at most the approver's own; default their own. Wrong code counts against `FailLimit` |
| `GET /link.html` | page | Signed-in page with one code field and a role picker |

- [ ] Poll faster than `interval` returns `slow_down` and does not extend anything.
- [ ] Audit `link_started`, `link_approved` (device name, approver, role), `link_failed`. Never either code.
- [ ] Tests for Review Focus 7. Commit.

### Task 8: The `streams` descriptor and the read routes

**Files:** Modify `app/pvr.py`, `app/clientapi.py`, `app/server.py`. Tests in `tests/test_pvr_api.py`,
`tests/test_client_api.py`.

- [ ] `pvr.stream_descs(cfg, lineup_id, ch, base_url, ...)` returns the ordered list:
  1. One entry per key system the channel's merged stream completes (`fairplay`, `widevine`), each
     `{kind: "hls"|"dash", drm: {type, key_system, manifest_url, certificate_url?, license_url}, is_realtime}` with
     the three URLs pointing at the relay (Task 9). Optional Kodi fields ride along unchanged.
  2. The clear entry last: `{kind: "hls", url: <base>/stream/<uuid>.m3u8}` when the hub can serve HLS for the
     channel (`hub.channel_hls_direct`), else `{kind: "ts", url: <base>/stream/<uuid>.ts}`.
- [ ] `pvr.stream_desc` keeps returning exactly what it returns today. `/pvr/v1` channel records gain `streams`
      beside `stream`, additive.
- [ ] `/client/v1/lineups`, `/client/v1/lineups/<id>/channels`, `/client/v1/lineups/<id>/epg`,
      `/client/v1/capabilities` (viewer): the pvr answers with `streams`, without the flat `stream_url`, and with
      `capabilities` adding `{roles: true, profiles: true, link: true, hls_everywhere: false, abr: false}`.
- [ ] A channel whose only stream is DRM and whose key systems the relay cannot complete is listed with
      `streams: []` and `"playable": false`, so a client can gray it out.
- [ ] Fixtures for one clear HLS channel, one TS channel, one FairPlay channel, one Widevine channel. Commit.

### Task 9: The DRM relay (`app/drmrelay.py`)

**Files:** Create `app/drmrelay.py`, `tests/test_drm_relay.py`. Modify `app/server.py`.

| Route | Role | Behavior |
| --- | --- | --- |
| `GET /client/v1/drm/<channel uid>/<system>/manifest` | viewer | Asks FastChannels for the channel's DRM manifest without following its redirect, answers 302 to that address |
| `GET /client/v1/drm/<channel uid>/fairplay/certificate` | viewer | Bytes from FastChannels' certificate endpoint, cached 1 hour per source |
| `POST /client/v1/drm/<channel uid>/<system>/license` | viewer | Raw body, at most 128 KB, forwarded to FastChannels' license endpoint; the raw answer returned |

- [ ] Resolve the channel from the uid through `pvr`, then its provider and `fastchannels.load_state` entry. Build
      the FastChannels address from the provider's `server` and the stored fields only.
- [ ] All calls go through `app/providers/net.py` on the direct route, with a 20 s deadline, the answer closed.
- [ ] Errors map to 502 with a short text naming the step (`manifest`, `certificate`, `license`) and FastChannels'
      status, so a client can show which step failed. Never the upstream body.
- [ ] Status page: a relay play shows as a row with the user, device and channel, marked "direct (DRM)". It holds
      no line slot. A license call refreshes the row; the row expires 2 minutes after the last one.
- [ ] Tests with a fake FastChannels: happy path for both systems, oversized body 413, unknown channel 404,
      FastChannels down 502, Review Focus 8. Commit.
- [ ] Live check (maintainer): one FairPlay source and one Widevine source through the relay on the LAN, using
      `curl` for the certificate and a real device for the license.

### Task 10: Media tokens for playlists and segments

Players fetch playlists and segments themselves, and some (AirPlay receivers, Roku) cannot send a header.

**Files:** Modify `app/server.py`, `app/guide/output.py`, `app/main.py`. Tests in `tests/test_client_api.py`.

- [ ] `mint(device_id, uuid)` returns `base64url(device_id | uuid | expiry | HMAC-SHA256(server key))`, valid 6
      hours.
- [ ] `GET /stream/<uuid>.m3u8` with a bearer token and `?t=1` answers a master whose variant URI carries `t=`;
      the variant playlist's segment and init URIs carry it too.
- [ ] `_identify` accepts `t=` only on `/stream/<uuid>...` paths, only for that uuid, and only while the device
      still exists. It grants viewer for that request.
- [ ] `_Redact` masks `t=` values. Test that a logged request line holds no token.
- [ ] Commit.

### Task 11: mDNS

- [ ] `app/mdns.py`: TXT becomes `{"url", "path": "/pvr/v1", "client": "/client/v1", "id": <server id>, "name",
      "version": "1"}`. `tests/test_mdns.py` updated. The current Kodi add-on ignores unknown keys; confirm in
      `coax-pvr` `src/core/Mdns.cpp` before commit.

### Task 12: Web UI for devices, PINs and linking

- [ ] Settings, Access gains: Devices (name, kind, user, last used, Revoke), a PIN control per account, the Require
      sign-in at home switch with one sentence on what it does and does not protect, and a Link a TV button that
      opens `/link.html`.
- [ ] The tunnel card shows the remote address as text and as a QR code. A QR encoder must be vendored under
      `app/web/vendor/` with its license in `THIRD_PARTY_NOTICES.md`; propose the library to the maintainer before
      adding it.
- [ ] Render at phone and desktop size, read the screenshots, commit.

### Task 13: Docs

- [ ] README: a "Client apps" section (what `/client/v1` is, roles, profiles, linking, the home switch) in plain
      English with no versioning language. AGENTS.md: the new modules, files in `/data`, and the invariants from
      Global Constraints. CLAUDE.md: amend "Channels DVR is the platform" to say coax now also serves its own
      clients, and note that "no fan-out" is reopened for client and recorder sessions only.

---

## Not in this plan

- **Clear HLS for every channel.** Today `hub.hls_session` refuses a channel unless
  `channel_hls_direct` is true, which excludes MPEG-TS sources and any channel with transcoding on. Until that
  changes, the clear entry for those channels is `kind: "ts"`, which AVPlayer cannot play. This needs its own short
  spec after spike (b): segmenting the engine's TS output into the existing segment store is the likely shape.
  It blocks the Apple MVP for TS lineups, not this API.
- **Multi-rung masters (ABR)**, fan-out, the recorder, the rendezvous service.
- **Moving `pvr.coax` to `/client/v1`.** Phase 3, after this plan is merged.

## Order and dependencies

Tasks 0 to 4 are sequential. Task 5 needs 4. Tasks 6 and 7 need 5 and are independent of each other. Task 8 needs
0. Task 9 needs 8. Task 10 needs 4 and 5. Tasks 11 to 13 can go any time after 7.
