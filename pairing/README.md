# Remote pairing service

This Cloudflare Worker serves the phone page and the temporary directory at
`pair.streams.media`. The server and both TV apps must use the same HTTPS origin.
For a different deployment change `SERVICE` in `app/discovery.py` and the
corresponding origin in both TV apps before building them.

Discovery is off by default. In **Settings > Access > Remote discovery**, leave
**Public HTTPS address** blank to register the connected tunnel or specify a
reverse proxy's public HTTPS origin. Enable pairing and save. Open **Link a TV**
to check registration. For an admin browser session, sign in through the public
address or enable **Require sign-in at home** before signing in locally.

## Local checks

From the repo root, run `python -m unittest tests.test_pair_worker` for the offline
Node and SQLite checks CI runs. The end-to-end check below runs outside CI.

From this folder, run `wrangler d1 execute coax-pair --local --file=schema.sql`
and `wrangler dev --local --port 18743`. In another terminal at the repo root run
`python -m unittest pairing.test_flow`. It uses a temporary coax server with test
accounts and redirects the registration requests to the local Worker.

## Deployment

Use a Cloudflare account that controls the domain. Create the D1 database with
`wrangler d1 create coax-pair`. Copy its database ID into a local deployment copy
of wrangler.toml. Choose unused rate limit namespace IDs for the account and
configure the ceilings below for your expected traffic. For a fresh install run
`wrangler d1 execute coax-pair --remote --file=schema.sql`, then `wrangler deploy`.
For an existing deployment, follow the coordinated cutover below instead.

Do not log request bodies, query strings, keys, handles, tickets, proofs, codes,
or issued tokens. The phone QR and sign-in handoff contain a short-lived public
code in their query string, not a ticket or TV secret. The Worker sends
`Cache-Control: no-store` and `Referrer-Policy: no-referrer` on the phone page;
API responses are also no-store. Configure any CDN, reverse proxy, error
tracking and analytics independently to redact queries/bodies, avoid referrer
leakage and honor no-store. Browser history or external logging may still
expose a public code; treat it as sensitive while live.

## Protocol (v2)

All API calls use JSON POST. The server derives a separate registration key from
its persistent secret. The handle is the SHA-256 hex digest of that key. Only
the key can register, update, claim, publish, redeem or remove entries for that
handle.
`GET /api/discovery` reports the saved switch in `enabled` and a live registration
in `active`. Only browser sessions have a non-null `signed_role`. Only a signed-in
admin browser session receives the lookup link in `remember` while discovery is
active. Home network access alone and device tokens leave `remember` empty. Any signed-in viewer can still approve a TV.
The browser saves a handle from the fragment after explicit confirmation. Anyone
with that handle can resolve the server's current HTTPS address. It grants no
account access. The Worker is trusted to route pairing requests.

The TV generates 32 random bytes as lowercase hex and sends the SHA-256 hex
digest of that string to `/start` as `{proof,version:2}`. The response is
`{code,ticket}`. The 40-bit public code is eight uniform Crockford Base32
characters (`0123456789ABCDEFGHJKMNPQRSTVWXYZ`), displayed in groups of four.
The full code and private polling ticket expire after ten minutes. Phone entry
accepts lowercase and a single grouping separator; the API uses canonical
uppercase, ungrouped text only. If `/start` returns HTTP 409, the proof is
already in use or all five attempts to allocate a code failed. Generate a new
secret and retry with its digest. HTTP 429 means capacity is exhausted; wait
before retrying. There is no six-digit fallback.

The phone can open the server's approval page via a saved handle or a manually
entered HTTPS address. A signed-in app or web browser can submit the code directly.
While showing the code, the TV advertises `coax-ABCD1234` (using the actual code)
as a `_coax-pair._tcp` service via Bonjour or Android NSD. Phones read only the
instance name. They never connect to an advertised endpoint. The approval prompt
requires confirmation of all eight characters, the server, account and profile,
and uses Viewer access. The approving client passes the displayed account as
`expected_user` and, when available, `expected_profile` and `expected_profile_id`.
A mismatch with the current identity returns 409 before any claim. Refresh and
confirm again. These fields are preconditions only and cannot select another account. After sign-in, the server claims
once via `/claim` `{key,code,version:2}`, receiving `{proof,remaining}`, where
`remaining` is the positive integer number of seconds left at the directory's
transaction time. The server caps its local approval to that deadline, not a
fresh ten-minute window. It stores approval under the digest, then calls
`/ready` `{key,code,proof,version:2}`. Only `/poll` `{ticket}` returns the target
URI and server ID. The TV confirms the origin, checks the ID and sends the
original secret directly to the server's link/poll endpoint with the prefix
`remote:`. Before issuing a token the server calls `/redeem`
`{key,proof,version:2}`; the directory atomically verifies the live ready session,
matching handle and active registration, then retires it. Neither the TV secret
nor the coax device token ever transits the Worker.

A directory 429 on redemption suspends further redemption attempts for that proof
for 60 seconds, even when the TV polls sooner. The original expiry still applies.
Disabling discovery or changing its configured origin invalidates previous
approvals even if the same address is restored before the next renewal.

The TV can retire its attempt with `/cancel` `{ticket}`, including before claim
or after the target has been revealed. `/cancel` and `/redeem` are competing
atomic writes: whichever succeeds first wins, and the other receives HTTP 410.
A retired session cannot be claimed, readied, polled, or redeemed; its code and
proof remain reserved until the original expiry. Successful redemption does not
revoke an already-issued token. Cancellation during a network failure may not
reach the Worker; the attempt still expires at its original deadline. The TV
must discard its local secret when abandoning an attempt. Lost final redemption
responses fail closed; begin again rather than issue a token without confirmation.

If `/claim` returns 410, the registration has expired and the code is unused.
coax tells the user to retry that code in a few seconds while it renews the
registration. HTTP 429 from `/claim` also leaves the code unused. Respect
`Retry-After` (60 seconds) and retry the same code if still valid. A successful
claim consumes the code even if the response is lost. In that case, restart
pairing on the TV. A retry cannot transfer an outstanding approval to a
different person using the same server.

The server renews a five-minute lease every two minutes and checks for a changed
tunnel every 15 seconds. During a lapse at the same address, `/poll` returns
an empty object for a live ticket and coax returns `pending` for an outstanding
approval. Renewal can resume pairing before expiry. Changing the address or
server ID, or removing registration, retires outstanding directory sessions.
Coax withdraws the old address when a free tunnel restarts or an account tunnel
changes hostname. Only an account tunnel restarting at the same hostname keeps
approvals pending during restart. An expired or retired ticket returns HTTP 410
from `/poll`. Start again on the TV. Disabling discovery requests removal; coax
retries failed removal until the lease expires. A scheduled task deletes expired
records every five minutes. It keeps an expired registration while a claimed
ticket is live so renewal can check the address. The address stays unavailable
during the lapse. D1 retention and infrastructure backups are separate from
active lookup.

## Upgrading an existing deployment (coordinated cutover)

Do not run a mixed public v1/v2 Worker rollout: the old six-digit release would
retain its weaker claim surface and cannot enforce v2 redemption. Stop old
remote pairing traffic (including stale Worker versions/routes) and disable
remote discovery on servers during the cutover. Coordinate the updated Worker,
servers, and clients; old clients must upgrade rather than silently fall back.
Local pairing is unaffected. Test the following steps against a disposable or
local database before making any production changes.

Apply `schema.sql` to D1 before starting the v2 Worker. The additive schema
creates `pairs_v2` and `server_networks`, preserving existing registrations,
legacy attempts and claim budgets. The v2 Worker only reads/writes `pairs_v2`;
old six-digit sessions are retired at cutover and expire on their old schedule.
No data copy or reinterpretation of legacy codes is needed. Existing server
leases remain usable after renewal (subject to matching server identity/address).
The first post-upgrade renewal records the registration network; existing
handles are grandfathered into capacity limits. Do not drop claim-attempt rows
or reset rate-limit namespace IDs in the middle of the cutover.

Fresh installs use only `schema.sql`. The upgrade below applies only to
databases initialized with the interim pairing schema (commit `02122cde`),
where claim_attempts allowed a null bucket. Check `PRAGMA table_info(claim_attempts)`
and skip the upgrade if bucket has `notnull = 1`.

For a nullable bucket, CREATE TABLE IF NOT EXISTS leaves it unchanged. After
all legacy Workers and in-flight requests have stopped, run
`wrangler d1 execute coax-pair --remote --file=upgrade-claims.sql`.
Use `--local` for a development database. This rebuilds only
claim_attempts with a required bucket and replaces the old claim_failures
index. Repeating the upgrade preserves live attempts. A legacy null bucket
uses its attempt ID to retain the handle count without grouping unrelated
networks. Existing IPv6 hashes cannot be regrouped and count toward the handle
and global limits for their remaining lifetime of at most one minute.

Before restoring public traffic, verify the v2-only Worker, all server and
client versions, namespace bindings, expiration/cancellation, and the real
end-to-end test. Remove or block every old public Worker route. If rollback is
needed, keep remote pairing disabled rather than restoring six-digit admission.

## Rate limits and capacity

At each Cloudflare location, `/start`, `/register`, `/resolve`, `/remove`,
`/claim`, `/ready`, `/cancel` and `/redeem` each allow ten requests per minute
per IPv4 address or IPv6 /64. `/start` and `/register` additionally limit each
IPv6 /48 to 60 requests per minute per endpoint. `/poll` separately allows up
to 20 requests per minute per hashed ticket at each location, with a shared
network flood guard of 600 requests per minute per IPv4 or IPv6 /64. This
reduces ordinary interference between TVs on a shared network but is not an
unlimited polling tier. Poll at a conservative cadence and back off on 429.
Deploy LIMIT (1024), POLL_LIMIT (1025), PREFIX_LIMIT (1026) and the new
TICKET_POLL_LIMIT (1027) bindings as shown in wrangler.toml, with account-specific
namespace IDs. Requests over any limit receive HTTP 429 and `Retry-After: 60`.

D1 atomically checks rolling limits before consuming a code. Each registered
handle gets five attempts per minute across networks and renewals. Each
source IPv4 address or IPv6 /48 gets ten per minute across handles and
Cloudflare locations. The global circuit breaker bounds the total admitted
claims across all networks and handles. Successful and failed claims count.
An expired registration or a throttled claim spends no D1 budget. Each row
holds a random ID, handle, SHA-256 digest of the network from CF-Connecting-IP,
and expiry. Missing or malformed connecting IP metadata fails closed. Trust
Cloudflare's authenticated ingress only, not arbitrary proxy-forwarded headers.
Treat network hashes as sensitive because addresses can be guessed; the
existing hash format is retained to avoid resetting live budgets. The scheduled
task removes expired attempts every five minutes.

D1 also atomically bounds outstanding allocations and registrations. The
following are adjustable pilot defaults (positive decimal integers; zero
stops the relevant new admissions, invalid values fail closed):

| Configuration | Default | Scope |
| --- | ---: | --- |
| `MAX_CLAIMS_PER_MINUTE` | 1,000 | Rolling global claim attempts |
| `MAX_NETWORK_PAIRS` | 30 | Unexpired pairs per IPv4 or IPv6 /48 |
| `MAX_ACTIVE_PAIRS` | 10,000 | Unexpired pairs globally |
| `MAX_NETWORK_SERVERS` | 100 | Stored registrations per original IPv4 or IPv6 /48 |
| `MAX_ACTIVE_SERVERS` | 20,000 | Stored registrations globally |

Retired pairs count until their original expiry to prevent create/cancel churn.
Existing registrations can renew at capacity, including after a same-address
lease lapse if their row remains retained. Registration counts include expired
but retained rows (cleanup at most every five minutes under normal operation).
Network allocation is based on initial registration and persists until removal
or cleanup; existing or moved servers can renew without evicting others.
Allocation ceilings stop new starts or registrations, not existing tickets. The claim circuit breaker stops new claims, including issued-but-unclaimed tickets; previously claimed tickets can still be polled, readied, cancelled or redeemed. Tune thresholds based on pilot traffic, D1
storage/latency/429 aggregate metrics (without collecting codes or identifiers)
and shared-network support needs. A distributed attacker can still intentionally
fill the caps and temporarily deny pairing. Registration is open; server origins
are self-reported. Sharing a limit by domain would let someone else's
registration block your server. Always independently check the address shown
on the TV before confirming. This is bounded, opt-in discovery, not verified
ownership of registered domains.
