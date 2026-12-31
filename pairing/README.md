# Remote pairing service

This Cloudflare Worker serves the phone page and the temporary directory at
`pair.streams.media`. The server and both TV apps must use the same HTTPS origin.
The server reads `COAX_PAIR_SERVICE` at startup. For a different deployment change
`PAIR_SERVICE` in Android and `pairingService` in Swift before building the clients.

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
While discovery is active, coax returns the lookup link in `GET /api/discovery`
only to a signed-in admin browser session. Home network access alone leaves
`remember` empty. Any signed-in viewer can still approve a TV.
The browser saves a handle from the fragment after explicit confirmation. Anyone
with that handle can resolve the server's current HTTPS address. It grants no
account access. The Worker is trusted to route pairing requests.

The TV generates 32 random bytes as lowercase hex and sends the SHA-256 hex
digest of that string to /start. The public six-digit code and private polling
ticket expire after ten minutes. The phone can open the server's approval page via a saved handle or a manually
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
registration. A successful claim consumes the code even if the response is
lost. In that case, restart pairing on the TV. A retry cannot transfer an
outstanding approval to a different person using the same server.

The server renews a five-minute lease every two minutes and checks for a changed
tunnel every 15 seconds. Disabling discovery requests removal. Failed removal
leaves the lease to expire. A scheduled task deletes expired records every five
minutes. D1 retention and any infrastructure backups are separate from active lookup.
