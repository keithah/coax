# Plex Live TV (HDHR emulation) — Implementation Plan

> **For-agentic-workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Coax provisions Plex Live TV & DVR per lineup on the identity sidecar PMS — HDHR device registered by URI, DVR created with coax's XMLTV as the only guide, replacing (after import) any existing Plex-guide DVR — and the coax 32499 facade surfaces it to apps via a merged `/media/providers` answer.

**Architecture:** Spike-first (Task S1 with kill criteria), then three independent-after-spike builds: facade surfacing in `app/plexserver/server.py` (provider merge + livetv carve-outs + Location rewrite; `/livetv/*` already passes through to the sidecar with the client's token — no token translation), a connector `app/plexlive.py` mirroring `channels_dvr` (`provision`/`status`/`remove`, import-before-replace with recorded provenance), and a thin syncer + routes in `app/server.py`/`app/main.py` mirroring `h_lineup_dvr_*`. Recordings volume + library is a gated Task 5.

**Tech Stack:** Python 3.13 stdlib + `requests` (existing transport in `plexserver/connect.py` to mirror), `unittest` with fake sidecar/PMS HTTP servers (existing `tests/test_plex_server.py` patterns), vanilla JS UI cloned from `dvrBlock`.

**Spec:** `docs/superpowers/specs/2026-12-14-multi-backend-live-design.md` — Plex section (ll.319–410), facade surfacing (ll.370–393), spike list (ll.395–404), phasing Phase 2 gate (l.634).
**Phase 0 assumed complete:** `/livetv/<lineup>.xml` programmes renderer, dest registry, `lineup["plex"]` block presence = opt-in, `cfg.plex.live_enabled`. Tasks below verify these seams exist (`grep`) before consuming them; any missing seam is a Phase 0 defect, not Plex-phase work.
**Spike output:** `docs/superpowers/plans/2026-12-14-plex-live-spike-notes.md` (created by S1, §S1.6 template). Later tasks are branched on its decision table — the branch text is written *before* the spike so implementation is mechanical afterwards.
**Status:** Spike-first draft. No production code until S1 returns GO (see kill criteria).

## Verified code seams (checked Dec 14 against the working tree)

| Claim used below | Citation |
|---|---|
| Facade `ROUTES`: `/media/providers` owned (l.391), owns `/video/:/transcode/universal/*` (ll.437–442), `/playQueues` (ll.443–445); unmatched → `_passthrough` (l.528) | `app/plexserver/server.py:388–458` |
| `h_providers` answers library provider only — the hard blocker | `app/plexserver/server.py:728–760` |
| `_passthrough`: forwards client `X-Plex-*` headers + body, `allow_redirects=False`, streams; header set via `RETURN_HEADERS` which **includes `Location`** (l.95) but forwards it **verbatim** — no host rewrite today | `server.py:1609–1653`, ll.92–99 |
| Owned queue/decision handlers resolve titles through the coax library only (`_key_of` → `_item` → `_playable`, 404 otherwise) — livetv URIs die here today | `server.py:1446–1494`, `1052–1062`, ll.333 |
| `COAX_PLEX_DEBUG`: logs path/status + whitelisted query keys (`path,directPlay,…,uri,key`), tokens excluded; also TLS failures | `server.py:26`, `600–607`, `1696` |
| `tls.read_identity(dir)` → `Identity.online_token` from `PlexOnlineToken`, stays in-object, never logged | `app/plexserver/tls.py:41–71` |
| Kept account-token fallback exists: `plexguide.account_token()` / `save_account()`; Connect saves it via `plexaccount.finish` | `app/guide/plexguide.py:114–139`, `app/guide/plexaccount.py:30–31` |
| `_call`-style transport to mirror: `Connector._request` (status→`ConnectError`/`Refused`, token never logged), `_headers`, `advertise()` token choice (sidecar token default), library creation `POST /library/sections?name&type&agent&scanner&language&location` | `app/plexserver/connect.py:185–189, 272–284, 352–380` |
| `customConnections` = `http://<Base-URL host>:<plex.port>` PUT to sidecar `/:/prefs` | `connect.py:11, 371–380`; `advertised()` ll.71–96 |
| HDHR: `device_id()` stable per lineup (crc32 `coax-<id>` + validate digit); `discover()` reports **global** `tuner_count(config)` for every lineup; `lineup_json()` GuideNumber = coax number, URL always `/stream/<uuid>.ts` | `app/hdhr.py:23–77` |
| Shapes to mirror: `channels_dvr.status(cfg, lineup_id) -> {in_dvr, source, error}` (never raises for DVR problems), `add_or_update(store, lineup_id, opts)` saves block via `store.update` **before** reload (crash-retry precedent), `Syncer` + `Syncer.add` under lock, `last_result()` | `app/channels_dvr.py:401–460, 570, 1036–1067` |
| Route/handler pattern: `GET\|POST /api/lineups/<id>/dvr`, `POST …/dvr/sync`; status handler shape incl. `dvr_off` degrade | `app/server.py:971–973, 4953–4973, 5091–5099` |
| `GET /api/plex/status` = `PlexService.status()` + `account`; `status()` built at `server.py:2106–2136` | `app/server.py:982, 5182–5194`; `app/plexserver/server.py:2106` |
| `cfg.plex` today: `{enabled, port:32499, identity_dir, identity_url, convert…}` — **no `live_enabled` yet**, no secret fields (tokens live outside config) | `app/config.py:95–102` |
| Sidecar wiring in `main`: `start_plex()` builds `PlexService`, appends `service.on_config` listener, stashes `app.plex` | `app/main.py:150–173, 267` |
| `coax-plex` compose: port `33400:32400` (admin), volumes only `/config` + `/control-media:ro`, `replicas: ${PLEX:-0}`, no profiles | `docker-compose.yml:36–54` |
| Test patterns: fake `Sidecar` HTTP server recording hashed-token hits, facade suite over HTTPS, `test_plex_off_by_default_without_profiles` slices the `coax-plex` block up to `restart:` | `tests/test_plex_server.py:70–127, 442ff`; `tests/test_readme_embeds.py:23–48` |
| UI patterns: `dvrBlock(l)` per-lineup block, Plex Settings card gated on `plex_available`, `api.js` per-lineup endpoints | `app/web/pages/lineups.js:230, 286`; `app/web/pages/settings.js:1212`; `app/web/api.js:100–105` |

## Pinned interfaces (produced by this plan)

```python
# app/plexlive.py — connector (Task 3)
def status(cfg, lineup_id) -> dict          # {"in_plex": bool, "device": dict|None,
                                            #  "dvr": dict|None, "provisioning": bool, "error": str}
def provision(store, lineup_id, opts=None) -> dict
    # opts: {"replace_existing": bool}
    # -> {"device_id", "dvr_id", "created": bool, "replaced": bool,
    #     "provisioning": bool, "error": str}   # provisioning=True on channelmap timeout (owed, not failed)
def remove(store, lineup_id) -> dict        # {"removed": bool, "error": str}; recorded IDs only

# app/plexlive.py — syncer (Task 4), mirrors channels_dvr.Syncer surface used by routes
class PlexLiveSyncer:
    def on_change(...); def sync_now(lineup_id) -> dict; def add(lineup_id, opts) -> dict
    def last_result(lineup_id) -> dict|None; def busy() -> bool; def stop()
```

```json
// lineup["plex"] — exact schema, written only via ConfigStore.update
{"device_id": "1A2B3C4D",
 "device_uri": "device://tv.plex.grabbers.hdhomerun/1A2B3C4D",
 "dvr_id": "7",
 "lineup_uri": "lineup://tv.plex.providers.epg.xmltv/<enc(base/livetv/<id>.xml)>#<enc(name)>",
 "imported_prefs": {"<spike-captured key>": "<value>", "_dropped": ["passes/schedules"]},
 "recordings_library": "<section key>",
 "added_at": "2026-12-14T12:00:00Z"}
```
`imported_prefs` / `recordings_library` present only when the spike proved them capturable. **No token anywhere in the block** (tokens are read live, `tls.read_identity` → kept account token fallback, never persisted — spec secrets constraint; `tls.py` discipline).

**Consumes (Phase 0):** `/livetv/<lineup>.xml`; `/hdhr/<lineup>/` routes + `hdhr.device_id()/lineup_json()`; `output.numbered()` GuideNumbers; `cfg.server.base_url`; `cfg.plex.{identity_url, identity_dir, port, live_enabled}`.

**Routes produced (Task 4):** `GET|POST /api/lineups/<id>/plex`, `POST …/plex/sync`, `POST …/plex/remove`; `GET /api/plex/status` gains `"live": {...}` (additive only).

## Review-focus risks → where each is killed or handled

| Risk | Spike step | Handling task |
|---|---|---|
| Client provider cache ignores merged providers | S1-D (K1) | Task 2 merge; `_answer` already sends `Cache-Control: no-cache` (`server.py:626`) |
| Absolute sidecar URLs in playlists beyond `Location` rewrite | S1-D (K2) | Task 2 rewrites `Location` only; body rewriting is out of scope unless spike finds a bounded form |
| Partial channelmap PUT silently drops rows | S1-B | Task 3: exactly one complete-set PUT per activation; test asserts payload == full `lineup_json` set |
| Deleting a DVR coax didn't create (provenance) | S1-C | Task 3 guard: delete only recorded `dvr_id`, or foreign DVR **only** after import capture **and** `replace_existing=True`; test asserts no DELETE otherwise |
| Two lineups, same GuideNumbers, collide in clients | S1-E | Task 3 branch decided by spike (offset per DVR vs single-lineup v1); UI warn copy in Task 6 |
| Recordings orphaned after replace | S1-C | Task 5 gated on capturability; confirm copy in Task 6 lists recorded losses |

## Global constraints

- All config writes via `ConfigStore.update`; presence of `lineup["plex"]` is the opt-in; `validate`/`fill_defaults` entries for `plex.live_enabled` (bool — no `mask`/`unmask` entry, no new secret fields anywhere).
- One DVR connection = one engine = one slot; provisioning never tunes a stream or holds a line.
- Every background thread catches its exceptions (syncer thread pattern); a broken Plex sidecar never wedges coax.
- No token translation in the facade (spec l.381): the sidecar authorizes the client's own token. Non-Home `allowTuners=0` clamp is documented parity, not fixed.
- Recordings browsing through the facade's owned section routes is **separate later scope** (spec ll.391–393) — live-watch first.

---

## S1. Spike — verify on the real sidecar, then through the facade (HARD GATE)

**Files:** create `docs/superpowers/plans/2026-12-14-plex-live-spike-notes.md` (§S1.6). Any prototype patch to `server.py` is throwaway: reverted before Task 2, never committed as-is.

### S1.0 Prerequisites (record in notes, tokens never recorded)

```bash
# env (values from the running install, NOT pasted into notes/chat):
SIDECAR=http://<host>:33400            # docker-compose.yml:43 identity/admin port
FACADE=https://<facade-host>:32499      # cfg.plex.port; curl -k for spike only (sidecar cert)
COAX=http://<host>:7780                 # cfg.server.base_url (must be the LAN address apps use)
LINEUP=<one opted-in test lineup id, small>
HDHR=$COAX/hdhr/$LINEUP                 # app/hdhr.py:64 discover() URL shape
XMLTV=$COAX/livetv/$LINEUP.xml          # Phase 0 document
# sidecar admin token into env only, printed nowhere:
SIDECAR_TOKEN=$(python3 -c 'import sys; sys.path.insert(0,"."); \
  from app.plexserver.tls import read_identity; \
  print(read_identity("<cfg.plex.identity_dir>").online_token)')
# baseline sanity: Phase 0 surfaces answer
curl -s $HDHR/discover.json; curl -s $HDHR/lineup.json | head -c 400
curl -s -o /dev/null -w '%{http_code}\n' $XMLTV
```
Also: coax started with `COAX_PLEX_DEBUG=1` (facade log = `server.py:605`). Owner Plex account + one real client (Plex Web + one native app) available for S1-D.

### S1.1 Sidecar-direct inventory (before touching anything)

```bash
H="-H X-Plex-Token:$SIDECAR_TOKEN"
curl -s $H $SIDECAR/media/providers            # note every MediaProvider identifier present/absent
curl -s $H $SIDECAR/media/grabbers/devices     # baseline devices (names/URIs only)
curl -s $H $SIDECAR/livetv/dvrs                # baseline DVRs: id? lineup URI? (onconnect vs xmltv?)
curl -s $H $SIDECAR/library/sections           # baseline sections incl. any recordings library keys
```
**Expected:** `/media/providers` on the sidecar *does* include the livetv provider entries the facade withholds (this is the S1-D merge source). Record XML vs JSON: repeat one call with `Accept: application/json` and note which the sidecar honours — Task 3's `_call` Accept header follows this.

### S1.2 Provision one lineup directly on the sidecar (33400, bypassing the facade)

```bash
# 1. register the grabber device by URI (spec sequence step 2)
curl -s -X POST $H "$SIDECAR/media/grabbers/tv.plex.grabbers.hdhomerun/devices?uri=$HDHR"
#    RECORD: exact response keys (DeviceID? device key? device:// URI?) and status.
# 2. create the DVR with coax XMLTV as guide (spec step 4)
#    Encode the WHOLE lineup= value (scheme, XMLTV URL, "#", name) as one query value:
#    a raw "#" would start the URL fragment, which is never sent to the server, so the
#    name would silently never arrive.
LINEUP_URI="lineup://tv.plex.providers.epg.xmltv/$XMLTV#coax $LINEUP"
ENC_LINEUP=$(python3 -c 'import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1],safe=""))' "$LINEUP_URI")
curl -s -X POST $H "$SIDECAR/livetv/dvrs?language=eng&device=<device from step 1>&lineup=$ENC_LINEUP"
#    RECORD: if `device=<DeviceID>` is rejected, retry with the device key/URI from step 1;
#    notes must state the ONE form that worked (Task 3 hardcodes it).
# 3. reload + poll for mappings (spec step 5; apps take 30–120 s)
curl -s -X POST $H "$SIDECAR/livetv/dvrs/<dvr_id>/reloadGuide"
#    Poll GET /livetv/epg/channelmap?... — capture the EXACT query from Plex Web
#    (host:33400 → Settings → Live TV & DVR, browser devtools Network) before polling;
#    poll every 5 s, timestamp first non-empty mapping + total wait.
# 4. ONE complete-set channelmap PUT (spec step 6, full-replacement semantics)
#    channelsEnabled = ALL GuideNumbers from $HDHR/lineup.json;
#    channelMappingByKey[GuideNumber] = channelKey from the poll (deviceIdentifier = GuideNumber).
#    RECORD the exact parameter encoding that returned 200 (form body vs query — per notes).
# 5. prefs: GET /livetv/dvrs/<id>/prefs first, record EVERY key name+value (non-secret);
#    then PUT one key at a time to learn accepted names (padding, defaults, guide cadence).
```
**Verify in Plex Web at `host:33400`:** Guide tab lists the lineup's channels, displayed numbers == coax GuideNumbers, tune one channel end-to-end (coax hub shows the `/stream/<uuid>.ts` session). Note grid ordering for `coax-99` vs `coax-100` XMLTV ids (spec ll.360–363 wart).

### S1.3 Existing-DVR import capturability (the import-first question)

Do this **before** any delete in S1.2's environment; if the test sidecar has no pre-existing DVR, create one through Plex Web (Settings → Live TV & DVR → own guide/`epg.onconnect`) purely as spike fodder, on a sacrificial server if the maintainer prefers.

```bash
curl -s $H $SIDECAR/livetv/dvrs/<old_id>/prefs        # every key (padding etc.) — capturable?
curl -s $H $SIDECAR/media/grabbers/devices           # old device/lineup wiring
curl -s $H $SIDECAR/library/sections                 # which section is the recordings library?
# recordings association: look in prefs + DVR object for a recordings-library key/path field;
# also probe GET /media/subscriptions* (spec l.380 fallthrough) for passes/schedules:
curl -s $H "$SIDECAR/media/subscriptions"            # record answer shape (passes capturable?)
```
Then the destructive half (spike server only): note the recordings section key + one existing recording's ratingKey; delete the old DVR (record exact method/path that worked, e.g. `DELETE /livetv/dvrs/<id>`), recreate per S1.2, and observe: **(a)** does the recordings section key survive? **(b)** does the new DVR's prefs point at the same library (or accept a PUT setting it)? **(c)** is the old recording still listed/playable? **(d)** do passes/schedules exist anywhere capturable? Anything not capturable is by definition "knowingly dropped" and goes into confirm copy (Task 6).

### S1.4 Facade: provider merge + real client (the kill-criteria step)

1. Throwaway prototype: patch `h_providers` (`server.py:728`) to also fetch `$SIDECAR/media/providers` with the **client's** token (`authmod.token_of(headers, query)`) and append its `MediaProvider` entries after coax's library provider (dedupe by `identifier`). If XML→dict conversion loses nested `Feature` elements the client needs, merge at the XML string level instead — record which worked.
2. Real client, signed in as **owner**, connected via **plex.tv discovery** to the facade (32499) — not typed at 33400. Open Live TV: tab present? Guide numbers right? Tune succeeds?
3. If the tab is absent: sign out/in, restart app, re-check; check plex.tv device entry/`allowTuners` for the server. Distinguish *client dropped the merged provider* (kill K1) from *entitlement/cache* (fixable, record fix).
4. `COAX_PLEX_DEBUG` capture during tune: classify every path as owned-route vs passthrough, and specifically whether `/playQueues` or `/video/:/transcode/universal/*` fire for livetv and 404 (decides Task 2 carve-out scope).
5. Absolute-URL hunt: capture one livetv playlist response through the facade (`curl -k $FACADE/...` m3u8) and one redirect (`curl -si`): grep for `33400`, the sidecar container IP/hostname, `http://` segment URLs. `Location`-only = rewrite suffices (Task 2). Absolute URLs **in playlist/body** = kill K2.

### S1.5 No-Pass behaviour, two lineups, ordering

- **No Plex Pass** (account/server without entitlement): does DVR creation succeed? Does live tune work? Does recording refuse? Record status codes/messages verbatim → decides whether Task 5 recordings may be offered at all, and status copy.
- **Two lineups, overlapping GuideNumbers** (e.g. both expose `1001`…): provision the second per S1.2; complete PUT on both DVRs; observe Plex Web + client guide: duplicate numbers shown, collapsed, or offset per DVR? Record → Task 3 branch (offset / warn-and-allow / block second lineup).
- **XMLTV-id ordering:** if the test lineup has ≥100 channels, record whether `coax-100` sorts before `coax-99` in the grid → accept vs Plex-facing id-sorted XMLTV variant (builder decision, spec l.363).
- **TunerCount honesty:** note `hdhr.discover()` reports the global sum (`hdhr.py:69`); if two devices over-commit visibly, Task 3.5 may include the per-lineup count fix.

### S1.6 Output + decision table + kill criteria

`docs/superpowers/plans/2026-12-14-plex-live-spike-notes.md` sections: env (redacted), endpoint log (method/path/status/interesting keys), prefs key table, import-capturability verdicts, facade/client observations, debug-log classification, **filled decision table**, **GO / NO-GO** line.

| # | Question | If YES → | If NO → |
|---|---|---|---|
| D1 | Sidecar-direct provision + tune works (S1.2)? | Tasks 2–4 as written | **STOP** — sequence invalid, rethink before any build |
| D2 | Merged provider surfaces Live TV on real client (S1.4)? | Task 2 merge as written | **KILL (K1)** if cache/entitlement cleared and still ignored |
| D3 | Playlists carry no absolute sidecar URLs beyond `Location` (S1.4)? | Task 2 `Location` rewrite only | **KILL (K2)** — facade approach needs redesign |
| D4 | Recordings library association capturable/reusable (S1.3)? | Task 3 import reuses it; Task 5 GO | Recordings dropped-on-replace; Task 5 descoped to volume-only; confirm copy says so |
| D5 | Passes/schedules capturable (S1.3)? | Import them | Listed in `_dropped` + confirm copy |
| D6 | Two lineups' GuideNumbers coexist (S1.5)? | Multi-lineup v1 | Single-lineup-per-server v1 (descope, not kill): Task 3 blocks/ warns per recorded behaviour |
| D7 | Live tune needs no Pass (S1.5)? | Offer live-watch to all | Gate live offers on entitlement surfaced in status |
| D8 | Recording needs Pass (S1.5)? | Task 5 gated on entitlement read-back | Recordings offered without Pass check |

**Kill criteria (any one = NO-GO for Tasks 2–6, notes become the deliverable):**
- **K1** Client ignores the merged `/media/providers` after cache-clear + plex.tv-discovery entitlement check (spec l.402).
- **K2** PMS emits absolute sidecar URLs inside playlists/bodies that `Location` rewriting cannot fix (spec ll.403–404).
- **K3** `reloadGuide`+channelmap never populates from `/livetv/<lineup>.xml`, or the complete-set PUT is rejected in its only accepted encoding.

**Spike done when:** notes file carries the filled table + GO/NO-GO, prototype patch reverted, baseline sidecar state restored or deliberately left documented.

---

## Task 1 — (reserved; S1 spike above is Task 0 of the build)

Numbering follows the brief: S1 spike, then build tasks 2–6.

## Task 2 — Facade surfacing (TDD)

**Files:** `app/plexserver/server.py` (`h_providers` ll.728–760, owned handlers, `_passthrough` ll.1609–1653), `tests/test_plex_server.py`.
**Depends on:** S1 GO, D2/D3 verdicts, S1.4 debug classification (carve-out scope).

- [ ] **Red — provider merge.** Extend the fake `SidecarHandler` (`tests/test_plex_server.py:70–103`) with `/media/providers` returning livetv entries (identifier, types, Feature children). Test: `GET /media/providers` through the facade returns `[library, …sidecar entries…]` — library first (existing test at l.541 asserts `[0]`; keep it), sidecar entries verbatim incl. nested Features, deduped if the sidecar also returns `com.plexapp.plugins.library`. Assert the sidecar was asked with the **client's** token (hits already record token hash — extend pattern, l.88). Sidecar down/401 → still 200 with library-only + warning log (degrade, never 503 the whole answer — assumption recorded; flip if S1.4 shows clients require completeness).
- [ ] **Green.** In `h_providers`: fetch `identity_url()/media/providers` via `service.http` with the client token and the request's Accept; merge parsed `MediaProvider` dicts (preserve unknown attrs/children) after coax's; failures degrade per test.
- [ ] **Red — livetv carve-outs.** Tests: `POST /playQueues?uri=device://tv.plex.grabbers.hdhomerun/…` and `h_decision`/`h_transcode_*` with livetv `path`/`uri` hit the fake sidecar (passthrough echo, l.103 pattern) instead of 404 from `_item/_playable`; non-livetv requests unchanged (existing suite green). Scope = exactly the routes S1.4 observed firing; unobserved routes get the same one-line guard only if free.
- [ ] **Green.** Helper `_is_livetv_ref(value)`: unquoted `uri`/`key`/`path` containing `livetv`, `device://`, `tv.plex.providers.epg.` or `tv.plex.grabbers.hdhomerun`. At the top of `h_queue_create` (ll.1446), `h_decision` (l.1060), `h_transcode_start/ping/stop` (ll.1289–1393): if livetv → `return self._passthrough(self.command)` (body/raw_query already captured, `server.py:508–514`). No other owned-route behaviour changes.
- [ ] **Red — `Location` rewrite.** Fake sidecar answers 302 `Location: <sidecar-url>/livetv/…`; assert facade response `Location` authority == incoming `Host`, path/query preserved; relative `Location` and foreign hosts untouched.
- [ ] **Green.** In `_passthrough` header loop (ll.1635–1637): when key is `Location` and the absolute URL's `(scheme, host, port)` equals `identity_url()`'s, substitute the request `Host` (scheme from the spike-observed client transport). SSRF guard at ll.1614–1616 unchanged.

**Verify:** `python3 -m unittest tests.test_plex_server` green (new + existing); manual: S1.4 client flow re-run against the real merge.

## Task 3 — Connector `app/plexlive.py`

**Placement justification:** top-level beside `app/channels_dvr.py`, because its public surface (`provision(store, lineup_id)`, `status(cfg, lineup_id)`) mirrors the Channels DVR module the syncer/routes already speak. `app/plexserver/` is the facade listener + account Connect flow — livetv provisioning is a per-lineup sync concern, not a serving concern; the only import needed from it is `tls.read_identity` (no cycle: `plexlive → plexserver.tls` only). Rejected: `plexserver/live.py` (couples syncer lifecycle to the listener service).

**Files:** create `app/plexlive.py`, `tests/test_plexlive.py` (fake PMS modelled on `SidecarHandler`, recording `(method, path, params, token-present)`).

**Transport:** `_call(method, path, params=None, body=None)` modelled on `connect.Connector._request` (`connect.py:272–284`): `X-Plex-Token` header from `_token()` = `tls.read_identity(identity_dir).online_token` first, fallback `plexguide.account_token()` (kept token, `plexguide.py:118`), neither → `PlexLiveError("Connect to Plex first…")`; `Accept` per S1.1 verdict; timeout 15 s except the channelmap poll (deadline below); errors → `PlexLiveError(message)` with `.message` like `DvrError`, never containing the token. Base = `cfg.plex.identity_url` validated exactly like `PlexService.identity_url()` (`server.py:1768–1770`).

**`provision(store, lineup_id, opts)` — sequence (spec ll.329–356, branched by spike):**

1. Gates: `cfg.plex.live_enabled`, `identity_url` set, token present, `base_url` set — clean `PlexLiveError` per miss (status strings mirror `channels_dvr.require_on` style).
2. **Reconcile:** `GET /media/grabbers/devices` + `GET /livetv/dvrs`. Match recorded `device_id` (`device://tv.plex.grabbers.hdhomerun/<id>`) else match lineup URI == `<base>/hdhr/<lineup_id>` (shape `hdhr.py:64`). Match recorded `dvr_id` (or DVR bound to that device). Capture returned IDs **before** any retry (duplicate-device hazard).
3. **Import-before-replace + provenance guard:** if a DVR exists that is not recorded in *this* lineup's block:
   - recorded in *another* lineup's block → server-wide single-guide conflict: follow S1 D6 verdict (block with error naming the owning lineup, or replace after confirm) — pinned by test.
   - foreign/`epg.onconnect` → require `opts.replace_existing is True` (route sets it only after UI confirm, Task 6); else `PlexLiveError`, **zero DELETEs**. With confirm: `GET /livetv/dvrs/<id>` → its `Setting` elements → `imported_prefs` (the `/prefs` GET is 404 per spike notes; readable prefs live on the DVR object itself); recordings-library key per S1 D4 → `recordings_library`; uncapturable pieces (passes/schedules unless D5) → `imported_prefs["_dropped"]`. **Persist the captured `imported_prefs` (incl. `_dropped`) and the recordings-library key to `lineup["plex"]` state via `store.update` BEFORE any DELETE** — an import held only in memory dies with the crash that follows the delete, and the old DVR is already gone. **If the import GETs fail (or the persist fails), abort before any DELETE.** Only then `DELETE /livetv/dvrs/<old>` (method per S1.3) and device deletion only if its URI is coax's HDHR URL or spike-proved safe.
4. **Device:** `POST /media/grabbers/tv.plex.grabbers.hdhomerun/devices?uri=<base>/hdhr/<id>` if missing; save `{device_id, device_uri, lineup_uri, added_at}` via `store.update` **immediately** (precedent `channels_dvr.py:441–448`) so a crash mid-provision reconciles next pass.
5. **DVR:** `POST /livetv/dvrs?language=eng&device=<form from S1.2>&lineup=<ENC(whole lineup URI incl. "#"+name)>` — URL-encode the entire `lineup://tv.plex.providers.epg.xmltv/<base/livetv/<id>.xml>#<name>` value as one query value (a raw `#` starts the URL fragment and never reaches the server, per S1.2); save `dvr_id` immediately.
6. **Activate:** `POST /livetv/dvrs/<id>/reloadGuide`; poll channelmap (query per S1.2, interval/deadline as module constants, `sleep`/clock injectable like `connect.Connector` l.169) until mappings appear or deadline → return `provisioning: True` (syncer owes a retry; **not** an error). Then **exactly one** complete-set PUT: `channelsEnabled` = every GuideNumber from `hdhr.lineup_json(cfg, lineup_id, base)`, `channelMappingByKey[gn]=channelKey` for each — if the poll lacks any `gn`, stay provisioning, **never partial-PUT** (grep-auditable: one PUT call site in the module).
7. **Prefs:** `PUT /livetv/dvrs/<id>/prefs` with only S1-captured key names: imported values first (user's padding/defaults survive), then coax defaults for the rest; recordings-library key per D4. No captured keys → skip step entirely.

**`status(cfg, lineup_id)`:** mirror `channels_dvr.status` (ll.401–410): read-only `GET`s, `{in_plex, device, dvr, provisioning, error}`, never raises for PMS problems; `provisioning` from syncer-owed state is layered by Task 4's handler, connector reports device/DVR presence only.

**`remove(store, lineup_id)`:** delete recorded `dvr_id` then recorded device (method per S1.3; if unverified, DVR-only + documented). Clear `lineup["plex"]` via `store.update` **only on success**; failure leaves the block for retry and returns the error. Foreign objects: never touched (test).

**Tests (fake PMS asserts sequence + payloads):** happy-path order device→DVR→reload→poll→**one** complete PUT→prefs; lineup-URI encoding; PUT payload == full `lineup_json` set; poll-timeout → no PUT + `provisioning`; provenance (no DELETE: foreign DVR w/o flag / import-failure; DELETE only after import GETs, order asserted); reconcile (existing device → no duplicate POST); token preference sidecar>kept>error + token absent from saved block and error strings; `remove` recorded-IDs-only. **Verify:** `python3 -m unittest tests.test_plexlive`.

## Task 4 — Syncer, routes, main wiring, status

**Files:** `app/plexlive.py` (syncer), `app/server.py` (routes ll.971–973 area + handlers near l.4953, `h_plex_status` l.5182), `app/main.py` (`start_plex` ll.150–173), `app/config.py` (l.98 block), tests above + `tests/test_plex_server.py` status test.

1. **Config:** verify/add `fill_defaults` + `validate` for `plex.live_enabled` (default `False`, bool coercion like siblings); if Phase 0 already landed it, this step is grep-verified no-op.
2. **`PlexLiveSyncer`** (in `plexlive.py`, deliberately thinner than `channels_dvr.Syncer` — no collections, no whole-guide owed file): 3 s-debounced `on_change` listener + 300 s tick + in-memory baseline per lineup = `(tuple((uuid, number) for numbered rows), livetv-xml stamp, base_url, device_uri)`; change → `provision()`; failure → owed set + `results[lineup] = {at, ok, error}`; success → `mark_synced`-equivalent. `xmltv.refresh(cfg, wait=False)` at most once per pass (spec l.132). Thread body catches all (`log.exception`), lock around provision/add like `Syncer.add` (l.1036). `stop()` for shutdown beside `app.plex.stop()` (`main.py:341`).
3. **Main wiring:** construct beside `app.dvr`, `store.listeners.append(syncer.on_change)`, stash `app.plex_live` (spec ll.133–134); construct only when `plex_available()`, but the thread itself no-ops while `live_enabled` is off (gate-off = pause, objects stay — spec ll.144–146). `App.on_refresh` requests a sync beside the existing Jellyfin/Emby/dvr ones.
4. **Routes** mirroring `h_lineup_dvr_*`: `GET /api/lineups/<id>/plex` → `{plex: deepcopy(block), last_sync, live_enabled, in_plex, device, dvr, provisioning, replace_needed, error}` (foreign-DVR detection from connector `status` drives the UI confirm; `live_enabled=False` degrades like `dvr_off` l.4962); `POST …/plex` → `syncer.add` (body `{replace_existing: bool}`; handler **refuses** replace when `replace_needed` and flag isn't `True` — second layer behind Task 3's guard); `POST …/plex/sync` → `sync_now` (`502` on `ok:False` like l.5097); `POST …/plex/remove` → `syncer.remove` → connector `remove`.
5. **Lineup delete path:** before deleting a lineup, best-effort `plex_live` remove for its block (logged, never blocks the delete — spec ll.142–144: unknown provenance = hands off, no mass-delete on restore).
6. **`/api/plex/status`:** `PlexService.status()` (or the handler, builder's pick — handler preferred, keeps facade service untouched) adds `"live": {enabled, lineups_served, provisioning: [ids], errors: {id: msg}}` from `app.plex_live` or zeros when absent. Existing keys unchanged.

**Tests:** syncer baseline/owed with fake connector + fake clock; route tests (status shape, replace-refusal, remove clears block, gate-off pause); status `live` extension present/absent. **Verify:** `python3 -m unittest tests.test_plexlive tests.test_plex_server`.

## Task 5 — Recordings volume + library (gated on S1 D4/D7/D8)

**Gate:** only if S1 = GO **and** recordings are capturable/reusable (D4) or the maintainer accepts volume-only. If D4 = NO: ship the volume + library creation anyway **only** if D8 allows recording; confirm copy (Task 6) must state recordings orphan on replace. If recording needs Pass and none is present (D8): library still created, status/UI must not promise recording works.

**Files:** `docker-compose.yml` (coax-plex volumes ll.51–53), `README.md` (embed + `## Live TV in Plex`), `app/plexlive.py` (ensure-library), tests.

1. **Compose:** add writable volume to `coax-plex` only: `- ${HOST_DIR:-.}/coax-plex/recordings:/recordings` (no `:ro`; coax service needs no mount — the sidecar serves recordings; facade browsing is later scope). Keep `replicas: ${PLEX:-0}`, no `profiles:` (embed test ll.35–44 slices to `restart:` — volume lines sit above it, fine).
2. **Library ensure** (in connector, called from `provision` before prefs step): mirror `connect._libraries` (ll.352–367) — `GET /library/sections`; if title `Coax Recordings` absent, `POST /library/sections` with the **spike-confirmed** creation params (name/type/agent/scanner/location=`/recordings`; do not invent — S1.3/UI-recorded values fill this). Record section key in `lineup["plex"]["recordings_library"]`; on replace with D4 import, reuse the captured key instead of creating anew. If S1 shows PMS auto-creates the recordings library on DVR creation, this step collapses to capture-only.
3. **README embed sync:** replace the embedded `docker-compose.yml` block verbatim (test ll.24–33), add the Live TV section + Settings-row for `plex.live_enabled` and the recordings volume env/host-dir note (spec ll.624–626).

**Tests:** `tests/test_readme_embeds.py` green (embed match + plex-off assertions intact); connector test: ensure-library creates once, reuses by title/key, import key wins. **Verify:** `python3 -m unittest tests.test_readme_embeds tests.test_plexlive`; manual (gated): record a short programme on the sidecar, replace DVR via coax Add, recording still listed/playable at `host:33400`.

## Task 6 — UI

**Files:** `app/web/api.js`, `app/web/pages/lineups.js`, `app/web/pages/settings.js`, (+ `app/web/pages/settings.html` only if the switch markup lives there — builder greps `plex_available` card, `settings.js:1212`).

1. **Settings → Plex card:** *Serve live channels to Plex* switch bound to `cfg.plex.live_enabled`, independent of the VOD `plex.enabled` switch (spec ll.606–609; exact visibility vs `plex_available` per S1 — fallback: card visible when available, switch always sendable). Live status line from `GET /api/plex/status` `.live` (lineups served, provisioning, last error) + *Sync live now* button (calls `POST …/plex/sync` per opted-in lineup; per-lineup errors surface on lineup cards).
2. **Lineup card:** clone `dvrBlock` (l.230) → `plexBlock(l)` in a `data-plex` slot beside the DVR block (pattern l.286): skeleton → *Add to Plex* / *Update* + *Sync now* + *Remove* (confirm; only when block present) + last-sync/error lines; badge *In Plex Live TV* beside *In Channels DVR*; *provisioning* badge while owed.
3. **Add-dialog replace confirm:** when status `replace_needed`, `confirm()` copy: **"This replaces Plex's DVR and guide on this server; your recordings stay"** (spec l.345) — amended by spike `_dropped` list when non-empty (e.g. "Plex passes/schedules will be lost: …") and by D4=NO (recordings warning instead of "stay"). Confirm → POST `{replace_existing: true}`; cancel → no request. Live-TV switch group shown only for dests enabled in Settings (spec ll.614–615); absent block = not opted in, HDHR/Xtream pull surfaces unaffected.
4. **api.js:** `lineupPlex`, `lineupPlexSync`, `lineupPlexRemove` beside `lineupDvr*` (ll.102–103).

**Manual verification (checklist in PR/notes):** owner client via plex.tv discovery shows Live TV tab + guide numbers + tune through facade (32499); second lineup per D6 verdict; gate off → sync pauses, sidecar objects remain; Remove → DVR/device gone on sidecar, other DVRs untouched; foreign DVR Add without confirm → refused in UI **and** API; recording survives replace (if Task 5 gated in). No JS unit harness exists in repo — python suites + this checklist are the gate (existing pattern).

---

## Execution order & verification

`S1 (GO/NO-GO) → Task 2 (facade) ∥ Task 3 (connector) → Task 4 (syncer/routes) → Task 5 (gated) → Task 6 (UI)`. Tasks 2 and 3 are independent builds off the same spike notes; Task 4 consumes Task 3's pinned signatures; Task 6 consumes Task 4's routes.

```bash
python3 -m unittest tests.test_plex_server tests.test_plexlive tests.test_readme_embeds
python3 -m unittest discover -s tests        # full suite before merge
```

**Assumptions stated:** Phase 0 seams exist as spec'd (verified by grep in Tasks 3–4, step 0); merge-degrade behaviour in Task 2.1; `provisioning` (not error) on channelmap timeout in Task 3.6; recordings-library creation params come from S1, not this plan, wherever PMS behaviour was not observable from code.
