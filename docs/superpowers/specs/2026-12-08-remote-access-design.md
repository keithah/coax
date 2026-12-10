# Remote access: Cloudflare Tunnel, sign-in, audit log

## Intent

The maintainer wants coax reachable from outside the house through a Cloudflare Tunnel, so that other people can
help maintain it and watch from anywhere. Anyone on the LAN or on Tailscale keeps working exactly as today, with no
sign-in. Everyone else must sign in with a user name and password. Every sign-in, every change and every Watch play
is written to an audit log with who did it and from where. Requests from the LAN or Tailscale are logged as the
automatic user `local`.

## Goals

- Cloudflare Tunnel support in the compose files, off by default, started by a token in `.env`.
- Remote requests must sign in. Local requests (LAN, Tailscale, loopback) never do.
- Several accounts, all with full access (everyone who signs in is a maintainer).
- Remote Watch works: a signed-in browser plays Watch through the tunnel.
- An audit log of sign-ins, failed sign-ins, sign-outs, changes and Watch plays, viewable in the UI.

## Non-goals

- No roles and no viewer-only accounts.
- No 2FA, OAuth, email password reset or Cloudflare Access.
- No sign-in for app traffic: Channels DVR, M3U/XMLTV, `/stream/` and `/vod/` stay unauthenticated on the LAN.
  Through the tunnel they need a session, so apps cannot use them there (accepted).
- The Plex port (32499) is a separate server and is out of scope.

## Anti-goals (a failure even if it works)

- Any change for a local user: the DVR, a LAN app or a LAN browser being asked to sign in.
- A request header deciding that a request is local.
- A password, password hash, session token or request body reaching a log, the audit log or the browser.

## Constraints

- No new Python dependency (pip is hash-pinned). Use `hashlib.scrypt`, `secrets` and `hmac`.
- No knobs: the tunnel port, session lifetime, rate limit and audit size are hard-coded.
- `config.json` is not changed by this feature. Back up `config.json` before any live test.
- UI works at phone width and is rendered before shipping (AGENTS.md "Layout checks").
- One fix per commit. Compose style follows ah4c (`${VAR:-default}` with a comment, runs with an empty `.env`).

## Approaches

1. **One port, judged by forwarding headers.** A request is local if its address is private and it has no
   `CF-Connecting-IP` or `X-Forwarded-For`. Rejected: the maintainer wants the decision made by connecting IP only.
2. **Two ports, judged by connecting IP (picked).** 7780 stays as is, and a request there is local only if its
   connecting IP is private. A second listener, the tunnel port, is used only by cloudflared, and every request on
   it counts as remote. No header ever decides local. This is the maintainer's pick ("2 diff ports thats fine",
   "check by connecting ip").
3. **Cloudflare Access in front.** Rejected: the maintainer asked for user name and password inside coax.

## Design

### Who is local

- **Port 7780:** local when the connecting IP (IPv4-mapped IPv6 unwrapped) is in 127.0.0.0/8, ::1, 10.0.0.0/8,
  172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, fc00::/7, fe80::/10, or 100.64.0.0/10 (Tailscale, CGNAT).
  Everything else is remote. A Tailscale subnet router rewrites the source to its LAN address, which is still local.
- **Tunnel port 7781:** always remote. Hard-coded, listens inside the container only, never published in a
  compose file. The real client IP for the audit and the rate limit is `CF-Connecting-IP` here. It listens on
  loopback, so only processes in coax's own network namespace (cloudflared, and in the VPN compose anything sharing
  Gluetun's) can reach it; any of them could set `CF-Connecting-IP` and change the address in the audit and the rate
  limit. It cannot skip sign-in: every request on this port needs a session.
- **Caveat (README):** do not port-forward 7780 to the internet. Docker normally keeps the public source IP (gated),
  but a host whose Docker NAT shows its own gateway address would make the internet look local. Use the tunnel or
  Tailscale.

### What a remote request may reach without a session

`GET /healthz`, the sign-in page and the static files it needs, and `POST /api/auth/login`. Everything else returns
401: JSON for `/api/`, and a redirect to the sign-in page for page loads. `/internal/` keeps its loopback-only check
on 7780 and is refused outright on 7781 (in the VPN compose cloudflared connects from 127.0.0.1).

Everywhere coax records a client address (Watch, Status viewers, on demand plays, the audit log), a tunnel request
uses the `CF-Connecting-IP` address, not cloudflared's.

A signed-in remote user has full access, backup downloads included (they hold provider logins unmasked).

### Accounts

- Stored in `/data/users.json` (mode 0600, written atomically), not in `config.json`: `[{name, hash}]`, where
  `hash` is `scrypt$n$r$p$salt$key` (n=2^14, r=8, p=1, 16-byte salt). Names are unique and case-insensitive.
  Passwords are at least 8 characters. *(Builder's call, from the review: `config.json` goes unmasked into every
  backup and its download, and a restore would silently bring back deleted accounts or old passwords. A separate
  file stays out of backups, and a restore never touches accounts.)*
- Managed in Settings > Access, by any local or signed-in user: list, add, change password, delete.
- While no account exists, remote requests (both ports) get only the sign-in page, which says to add an account
  from Settings on the LAN. That also answers how the first account is made.
- Deleting or changing an account's password ends that account's sessions.

### Sessions

- On sign-in, a 32-byte random token is set as cookie `coax_session`: `HttpOnly`, `SameSite=Lax`, `Path=/`, and
  `Secure` on the tunnel port only (7780 is plain HTTP).
- Kept in `/data/sessions.json` (mode 0600) as SHA-256 of the token, plus user, created time and last-used time,
  so a deploy does not sign everyone out. Lifetime 30 days, extended on use. Last-used is written at most once a
  minute per session.
- A local request ignores the cookie and acts as `local`.
- `POST /api/auth/logout` ends the session. `GET /api/auth/me` returns `{user, local}` for the UI.

### Sign-in protection

- 10 failed sign-ins per real IP in 15 minutes → 429 for the rest of the window. In-memory.
- A wrong user name still runs scrypt against a dummy hash, so timing does not reveal names. Compare with
  `hmac.compare_digest`.
- `_refuse_cross_site` stays as it is for every POST/PUT/DELETE. **Verify** that cloudflared passes the public
  `Host` (it does unless `httpHostHeader` is set). Otherwise `_own_origin` fails and remote saves return 403.

### Audit log

- `/data/audit.jsonl`, one JSON object per line: `at` (ISO time), `user` (`local` or an account name), `ip`
  (the real IP), `via` (`local`, `remote` or `tunnel`), `event`, and for changes `method`, `path` (no query string)
  and `status`.
- Events: `login`, `login_failed` (with the attempted name, trimmed to 64 characters), `logout`, `change` (every
  POST/PUT/DELETE that reaches a route, from local and remote alike, sign-in and sign-out excluded since they have
  their own events), and `watch` (a Watch play starting, with the channel name).
- Never a request body, query string, cookie or header value.
- When it passes 5 MB it is rotated to `audit.jsonl.1` (one old file kept). Not in backups.
- Viewed on the Logs page under an Audit tab: newest first, `GET /api/audit?limit=500`, with local entries showing
  the host name from `viewers.describe`.

### Cloudflare Tunnel (compose)

- New service `cloudflared` in `docker-compose.yml` and `docker-compose.vpn.yml`, image `cloudflare/cloudflared`,
  not pinned (security fixes, like Gluetun; note in the release). `deploy.replicas: ${TUNNEL:-0}`, command
  `tunnel --no-autoupdate run`, token from `TUNNEL_TOKEN=${CLOUDFLARE_TUNNEL_TOKEN:-}`.
- Base compose: the public hostname in the Cloudflare dashboard points at `http://coax:7781`.
- VPN compose: coax runs with `network_mode: service:gluetun`, so cloudflared also uses `network_mode:
  service:gluetun` and points at `http://127.0.0.1:7781` (no Gluetun firewall change needed; its own traffic goes
  through the VPN). Builder's call to change if testing shows a problem.
- `.env` examples get `TUNNEL` and `CLOUDFLARE_TUNNEL_TOKEN` blocks. The README's embedded `<details>` copies are
  updated to match.
- README gets a "Remote access" section covering the tunnel setup, LAN and Tailscale passing without sign-in,
  accounts, the audit log, the port-forward caveat, and that Cloudflare's terms let it limit video served through
  its network (remote Watch is at the user's own risk; Tailscale avoids that).

### UI

- A sign-in page (`login.html`, plain, with the coax brand), shown at phone and desktop width.
- `api.js`: a 401 sends the browser to the sign-in page, keeping the current hash to come back to.
- Sidebar: when signed in remotely, the user name and a Sign out link. Nothing for local users.
- Settings > Access: the account list and its dialogs.
- Logs page: an Audit tab.

## Left to the builder

- Code layout (a new `app/auth.py` is expected), test layout, and exact UI wording.
- Whether the second listener reuses `CoaxHTTPServer` with a flag (expected).

## Tests (proportionate)

- Unit: the local-IP rule (each range, a public address, IPv4-mapped), scrypt round trip, session expiry,
  rate limit, masked config, audit never holding a body or a query string.
- Server: a remote request is 401 without a session and 200 with one; the tunnel port is always remote; a local
  request never sees a cookie check; `/internal/` stays loopback-only.
- UI: sign-in, a 401 redirect, Settings > Access and the Audit tab in Node (jsdom) and rendered at phone and
  desktop size.
- Live: one confirming run through a real tunnel (sign-in, a save, a remote Watch), only with the maintainer's go.

## Addendum (approved Dec 8): coax runs the tunnel itself

Supersedes the `cloudflared` compose service above. The token is a setting typed in the UI, and coax never starts or
stops other containers, so cloudflared is bundled in the image (pinned by SHA-256 per arch, 2026.11.2) and run by coax.

- Port 7781 listens on 127.0.0.1 only: cloudflared runs in coax's own network namespace.
- Settings > Access, Tunnel card, mode `off` | `free` | `account` (config key `tunnel`: `mode`, `api_token`,
  `hostname`, plus what Connect stores: `account_id`, `zone_id`, `tunnel_id`, `tunnel_token`, `dns_record_id`).
  `api_token` and `tunnel_token` are masked in `GET` and in logs; a save that sends the mask keeps the saved value.
  The tunnel token reaches cloudflared only as `TUNNEL_TOKEN` in its environment.
- Free: `cloudflared tunnel --no-autoupdate --url http://127.0.0.1:7781`; the `trycloudflare.com` address is read from
  its output and shown. Cloudflare: "for testing and development", 200 requests in flight, no uptime guarantee.
- Account: Test (read-only: token valid, the hostname's zone and account, whether tunnels and DNS can be read) and
  Connect (create or reuse the tunnel, ingress hostname -> `http://127.0.0.1:7781` plus `http_status:404`, then a
  proxied CNAME to `<tunnel id>.cfargotunnel.com` when the token may edit DNS, else the exact record to add by hand;
  an existing record pointing elsewhere is never changed). Permissions: Account > Cloudflare Tunnel > Edit,
  Zone > DNS > Edit.
- The tunnel cannot be switched on while no account exists. cloudflared runs in its own process group, restarts with
  backoff (5 s doubling to 60 s), and is stopped by PID when switched off or when coax stops.
- Left out (not asked): a Disconnect that deletes the tunnel and record coax created; their ids are stored for it.

## Addendum (Dec 8): app passwords for Xtream Codes

Asked for by the maintainer after the Xtream Codes output: IPTV apps away from home. This narrows two lines above.
"No viewer-only accounts" still holds: an app password belongs to an account, and is not a sign-in. "Apps cannot use
them there" still holds for M3U, XMLTV, `/stream/`, `/vod/` and HDHomeRun.

- One app password per account: 16 random characters (no 0/o/1/l/i), shown once, stored as SHA-256 in
  `users.json` (`app`). `POST`/`DELETE /api/users/<name>/app-password` (signed in, like every `/api/`).
- Accepted only on the four Xtream Codes routes, only through the tunnel (port 7780 from outside gets 401, since its
  stream addresses would be the LAN Base URL). The account's own password never works there: an app puts its
  password in every stream URL and saved playlist.
- Its own FailLimit (`xc_fails`), so an app retrying an old one never locks the web sign-in. Audit: `login_failed`
  and `watch` (after the tune got a line) with `via_app`, shown as "IPTV app" in Logs > Audit.
- Kept on a password change (TV apps keep working); Revoke or a new one ends it. A channel already playing runs until
  it is closed, like any `/stream/`.
