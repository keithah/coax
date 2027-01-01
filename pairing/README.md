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
of wrangler.toml. Choose unused rate limit namespace IDs for the account. With that
configuration, run `wrangler d1 execute coax-pair --remote --file=schema.sql`,
then `wrangler deploy`. Keep request bodies and query strings out of logs.
The QR query contains a short-lived code. Do not cache any responses.

## Protocol

All API calls use JSON POST. The server derives a separate registration key from
its persistent secret. The handle is the SHA-256 hex digest of that key. Only
the key can register, update, claim, publish or remove entries for that handle.
`GET /api/discovery` reports the saved switch in `enabled` and a live registration
in `active`. Only browser sessions have a non-null `signed_role`. Only a signed-in
admin browser session receives the lookup link in `remember` while discovery is
active. Home network access alone and device tokens leave `remember` empty. Any signed-in viewer can still approve a TV.
The browser saves a handle from the fragment after explicit confirmation. Anyone
with that handle can resolve the server's current HTTPS address. It grants no
account access. The Worker is trusted to route pairing requests.

The TV generates 32 random bytes as lowercase hex and sends the SHA-256 hex
digest of that string to /start. The public six-digit code and private polling
ticket expire after ten minutes. If /start returns HTTP 409, the proof is
already in use or all five attempts to allocate a code failed. Generate a new
secret and retry with its digest.

The phone can open the server's approval page via a saved handle or a manually
entered HTTPS address. A signed-in app or web browser can submit the code directly.
While showing the code, the TV advertises `coax-123456` (using the actual digits)
as a `_coax-pair._tcp` service via Bonjour or Android NSD. Phones read only the
instance name. They never connect to an advertised endpoint. The approval prompt
requires confirmation and uses viewer access. After sign-in, the server claims the code once,
stores approval under the digest, then calls /ready. Only /poll with the ticket
returns the target URI and server ID. The TV confirms the origin, checks the ID
and sends the original secret directly to the server's link/poll endpoint with
the prefix `remote:`. The server consumes the approval on the first successful
exchange. The Worker never receives the TV secret or coax device token.

If /claim returns 410, the registration has expired and the code is unused.
coax tells the user to retry that code in a few seconds while it renews the
registration. HTTP 429 from /claim also leaves the code unused. Wait one minute
and retry the same code if still valid. A successful claim consumes the code even if the response is
lost. In that case, restart pairing on the TV. A retry cannot transfer an
outstanding approval to a different person using the same server.

The server renews a five-minute lease every two minutes and checks for a changed
tunnel every 15 seconds. During a lapse at the same address, /poll returns
an empty object for a live ticket and coax returns `pending` for an outstanding
approval. Renewal can resume pairing before expiry. Changing or removing the
address cancels outstanding approvals. coax withdraws the old address when
a free tunnel restarts or an account tunnel changes hostname. Only an account
tunnel restarting at the same hostname keeps approvals pending during restart.
An expired ticket returns HTTP 410
from /poll. Start again on the TV. Disabling discovery requests removal.
coax retries failed removal until the lease expires. A scheduled task deletes expired records every five
minutes. It keeps an expired registration while a claimed ticket is live so
renewal can check the address. The address stays unavailable during the lapse.
D1 retention and any infrastructure backups are separate from active lookup.

## Upgrading an existing deployment

Apply `schema.sql` to D1 before deploying the
updated Worker. It adds the claim_attempts table and indexes and preserves
existing registrations and tickets.

Fresh installs use only `schema.sql`. The upgrade below applies only to
databases initialized with the interim pairing schema (commit `02122cde`),
where claim_attempts allowed a null bucket. Check `PRAGMA table_info(claim_attempts)`
and skip the upgrade if bucket has `notnull = 1`.

For a nullable bucket, CREATE TABLE IF NOT EXISTS leaves it unchanged.
Deploy the new Worker with `wrangler deploy` while
the column is still nullable. Wait until all traffic uses the new version
and requests to the old version have finished. Older Workers may still
write null buckets and cannot run after the upgrade. Then run
`wrangler d1 execute coax-pair --remote --file=upgrade-claims.sql`.
Use `--local` for a development database. This rebuilds only
claim_attempts with a required bucket and replaces the old claim_failures
index. Repeating the upgrade preserves live attempts. A legacy null bucket
uses its attempt ID to retain the handle count without grouping unrelated
networks. Existing IPv6 hashes cannot be regrouped and count only toward
the handle limit for their remaining lifetime of at most one minute.

## Rate limits

At each Cloudflare location, /start, /register, /resolve, /remove, /claim
and /ready each allow ten requests per minute per IPv4 address or IPv6 /64.
The /poll limit is 120 requests per minute per IPv4 address or IPv6 /64,
shared by all TVs on that network.

Only /start and /register also limit each IPv6 /48 to 60 requests per
minute per endpoint. One busy /64 can use only ten of those
requests. Deploy the separate PREFIX_LIMIT binding (namespace 1026)
alongside LIMIT (1024) and POLL_LIMIT (1025) as shown in wrangler.toml.
Requests over any limit receive HTTP 429.

D1 checks two rolling limits before consuming a code. Each registered
handle gets five attempts per minute across networks and renewals. Each
source IPv4 address or IPv6 /48 gets ten per minute across handles and
Cloudflare locations. The edge still groups IPv6 by /64. Successful and failed
claims count. An expired registration or a throttled claim spends no D1
budget. Each row holds a random ID, handle, SHA-256 digest of the network
from CF-Connecting-IP and expiry. Treat network hashes as sensitive because
addresses can be guessed. The scheduled task removes all expired
attempts every five minutes.

Registration is open and server addresses are self-reported. Sharing a
limit by address would let another registration block your server. Servers
sharing an outbound network can still delay each other. Someone with many
networks and registrations can make more guesses and may claim a live code.
Always check the address on the TV before confirming.
