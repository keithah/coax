# Plex Live spike notes (S1)

Date: 2026-12-14 · Branch: `feat/dvr-hdhr-provider`
Spike host (private LAN); spike instances only (the spike coax instance and the spike Plex sidecar).
Production instance/sources untouched throughout (verified by container ID/StartedAt/config mtime).
Tokens/identity values never recorded here.

## Env (redacted booleans/statuses only)

| Check | State |
|---|---|
| E1 Phase 0 build (`/livetv/*`) | YES — spike image (an older build, pre-dating the livetv fixes) serves 200 + 36 programmes (livetv routes unaffected by those fixes) |
| E2 Sidecar up | YES — spike Plex sidecar healthy, `GET /identity` 200 |
| E3 Sidecar claimed | YES — `claimed=1`; `PlexOnlineToken` present (value never printed); `Preferences.xml` present |
| E4 `plex.enabled` + identity | Config YES; facade was DOWN (no 32499 listener) until `PLEX=1` recreate (below) |
| E5 `plex.live_enabled` | YES `true` |
| E6 Sacrificial lineup opted in | YES after fix — the sacrificial test lineup (15 members, start 5000) now has a `plex: {}` block; the production and other lineups have none |
| E7 Base reachable from sidecar | YES via the LAN (container-IP/name path fails: disjoint docker networks; base_url uses the LAN so provisioning works) |
| E9 `COAX_PLEX_DEBUG=1` | YES in spike env |
| Facade | After fix: `GET /api/plex/status` → `enabled=true, running=true, port=32499, claimed=true, connected=true, cert_ok=true, sections_ok=false` (sidecar has 0 sections yet). Log: `Plex: serving Coax on port 32499`. Caveat: `/plex-control` not mounted in spike (control videos cannot be made) — follow-up decision |

### Facade-down root cause + fix (spike only)

`PLEX` env var unset in the spike coax instance → `config.plex_available()` false →
`start_plex` never called (`app/main.py` gate), no listener, silently by design.
Fix applied with maintainer approval 2026-12-14: recreated the spike coax instance identical
(image/ports/mounts/network/restart) plus `PLEX=1`; the previous instance was kept stopped as
a rollback. Spike config backed up before opt-in (host-side backup, unnamed). Opt-in added via
ConfigStore-backed `PUT /api/config` (never direct file edit).

## S1.0 prerequisites (spike surfaces, GET-only)

- `GET /livetv/<test-lineup>.xml` → 200, 22 `<channel>`, **36 `<programme>`** (not the empty shell)
- `GET /livetv/<test-lineup>.m3u` → 200, 22 entries
- `GET /hdhr/<test-lineup>/discover.json` → 200, `TunerCount=10` (global-sum wart confirmed), DeviceID present, FriendlyName names the spike test device
- `GET /hdhr/<test-lineup>/lineup.json` → 200, 22 entries (GuideNumbers incl. 1205, 1206, 402, 5000, 6000…)

## S1.1 sidecar-direct inventory (GET-only, token in env only)

| Endpoint | Status | Result (names/counts only) |
|---|---|---|
| `GET /identity` | 200 | `claimed=1` |
| `GET /media/providers` | 200 XML + 200 JSON | 1 provider: `com.plexapp.plugins.library` only; sidecar honours `Accept: application/json` |
| `GET /media/grabbers/devices` | 200 | `size=0`, 0 devices — clean slate |
| `GET /livetv/dvrs` | 200 | `size=0`, 0 DVRs |
| `GET /library/sections` | 200 | `size=0`, 0 sections (no recordings library yet) |
| `GET /media/subscriptions` | 200 | `size=0` (no passes/schedules baseline) |

No existing-DVR import source exists on this sidecar (S1.3 needs a throwaway DVR created first, maintainer decision B6).

## S1.2 sidecar-direct provisioning (maintainer go-ahead given; spike only)

Exact call forms below were read from the sidecar's own Plex Web bundle
(`GET /web/js/main-*`), then executed with the sidecar admin token (env only).

- `POST /media/grabbers/tv.plex.grabbers.hdhomerun/devices?uri=<hdhr-base>` → 200.
  Device element: `key=1`, `uuid=device://tv.plex.grabbers.hdhomerun/<DeviceID>`,
  `uri` echoes the HDHR base, `tuners=10` (global-sum wart again), `status=alive`.
- `POST /livetv/dvrs?language=eng&device=<uuid>&lineup=<ENC>` → 200 on the first
  form tried: `device=` is the device element's `uuid` attribute (not the bare
  DeviceID, not the numeric key). `ENC` is the WHOLE lineup value URL-encoded as
  one query value: `lineup://tv.plex.providers.epg.xmltv/<ENC(xmltv-url)>#<ENC(name)>`
  (raw `#` never reaches PMS). DVR element: `key=2`, `lineupTitle` arrived intact,
  `epgIdentifier=tv.plex.providers.epg.xmltv:2`. Task 3 hardcodes this form.
- `POST /livetv/dvrs/<key>/reloadGuide` → 200 (empty body).
- Channelmap poll (exact query from the bundle):
  `GET /livetv/epg/channelmap?device=<device-uuid>&lineup=<lineup-uuid>` →
  mappings on the **first poll (~5 s)**: `channelKey` (XMLTV channel id),
  `deviceIdentifier` (= GuideNumber), `lineupIdentifier`, `favorite`. 25 mappings
  at first provision (30 after the spike lineup grew).
- One complete-set PUT (the activation step), query params per the bundle:
  `PUT /media/grabbers/devices/<deviceKey>/channelmap?channelsEnabled=<every
  GuideNumber, comma-joined>&channelMappingByKey[<gn>]=<channelKey>&channelMapping[<gn>]=<lineupIdentifier>`
  → 200. Re-GET shows the full set. K3 not triggered.
- Prefs: `GET /livetv/dvrs/<key>/prefs` → **404**. The full pref set is readable as
  `Setting` elements on `GET /livetv/dvrs/<key>` (ids: `transcodeProfile` on the DVR
  element, then `minVideoQuality`, `replaceLowerQuality`, `recordPartials`,
  `startOffsetMinutes`, `endOffsetMinutes`, `useUmp`, `postprocessingScript`,
  `comskipEnabled`, `comskipMethod`, `ButlerTaskRefreshEpgGuides`,
  `mediaProviderEpgXmltvGuideRefreshStartTime` (default 2 = 2–3 am),
  `xmltvCustomRefreshInHours` (24), `kidsCategories`, `newsCategories`,
  `sportsCategories`). `PUT /livetv/dvrs/<key>/prefs?<id>=<value>` (the bundle's
  form) → PMS **400** here, as do form-body, JSON-body and nested encodings from a
  bare token client: every key and no params alike. PUT acceptance unresolved
  (likely needs web-client headers); reads for import are proven — Task 3 must not
  assume the PUT works without re-verifying.
- **Tune not attempted**: the spike instance shares the production provider
  account/lines, and prod had live sessions during the run, so no test tune was
  opened (one-connection-per-line rule). Guide/tune in Plex Web also not viewed
  (no browser session). D1's tune half stays open.

## S1.3 import capturability (throwaway DVR created above; spike only)

- Capture before delete: prefs via `GET /livetv/dvrs/<key>` (above), device wiring
  via `GET /media/grabbers/devices`, sections, subscriptions — all capturable.
- `DELETE /livetv/dvrs/<key>` → 200 (empty). The grabber device **survives** DVR
  deletion. Recreate per S1.2 → 200, new key (keys are not reused), channelmap
  repopulates immediately, prefs back at defaults (no distinctive PUT was possible,
  see the 400 above, so reset-vs-preserve for user-changed prefs is inferred, not
  observed end-to-end).
- Recordings library: `/library/sections` stayed `size=0` before, during and after
  create/delete/recreate. No recordings section is created by DVR creation, and no
  pref names a library — the association is **not capturable or creatable through
  the APIs probed** (the Plex Web section-creation flow was not exercised). No
  recordings existed on this clean-slate sidecar, so "old recording still playable"
  was not observable. Recordings dropped-on-replace must be assumed (Task 5/6 copy).
- Passes/schedules: `GET /media/subscriptions` → 200 `size=0` throughout. Endpoint
  and shape exist; there were no objects to capture (D5 stays open for objects).

## S1.4 facade merge prototype (spike only, reverted per B5)

- Throwaway patch to `h_providers` only: fetch the sidecar's `/media/providers`
  with the **client's** token (`Accept: application/json`), append entries after
  coax's library provider, dedupe by `identifier`, degrade to library-only on any
  failure. Dict merge (not XML graft): the facade's existing renderers reproduced
  the livetv `Feature`/`Directory` nesting faithfully in both JSON and XML.
- Verified through the facade (owner token, spike instance): `/media/providers`
  size grew 1 → 3 (library + one `tv.plex.providers.epg.xmltv:<key>` per DVR),
  livetv Features intact (`/grid`, `/sections`, `/collections`, `/watchnow` guide
  directory). Existing plexserver tests stayed green unmodified.
- Passthrough: `GET /tv.plex.providers.epg.xmltv:<key>/grid` through the facade →
  200 empty `MediaContainer` at probe params (same before and after the prototype;
  the route is passthrough either way). No absolute sidecar URLs seen in any
  response captured; no livetv **playlist** was captured (needs a tune/client).
- Reverted exactly per B5: original file restored into the spike container, spike
  instance restarted, `/media/providers` re-verified library-only (size=1). The
  patch was saved outside the repo and never committed. Prod untouched.
- **Real client not run**: the plex.tv-discovery client check (Live TV tab on an
  owner client through the facade) needs the maintainer's signed-in client. D2
  stays UNKNOWN until then; the merge shape it depends on is verified.

## S1.5 two lineups, ordering, no-Pass

- Second DVR (a second test lineup, own HDHR device, own XMLTV) created **alongside**
  the first: both listed at once, both channelmaps populate (30 each). The two
  lineups share exactly one GuideNumber. PMS-level coexistence: YES. Client-side
  collision behaviour (duplicate/collapsed/offset) unverified without a client.
- Cleanup caveat (observed, then repaired 2026-12-15): deleting the second DVR timed
  out client-side (>60 s), then deleting its device returned 200 — after which
  `GET /livetv/dvrs` consistently timed out (>180 s) while `/media/providers` still
  advertised both DVRs. Order matters: delete the DVR (confirmed) before its
  device. Repair, with maintainer go-ahead: restart of the spike sidecar alone
  cleared the hang (list answered instantly), the second DVR then deleted in the
  correct order (200), and providers returned to library + the one spiketest DVR.
  End state: clean single-DVR spike sidecar. A prefs PUT retry with full web-client
  headers still returned 400 (value unchanged), so that finding stands.
- XMLTV-id ordering (`coax-100` vs `coax-99`): not observable (grid probes returned
  the empty container above) — still open.
- TunerCount: both devices report the global sum (10) — wart confirmed again.
- Pass status (B4, answered 2026-12-15 by read-back): the owner account's
  subscription is active (comped plan) with livetv/dvr features present — the
  account **has Plex Pass**, stated categorically. Behaviour on a non-Pass account
  remains untested (no non-Pass account available), so D7/D8 stay UNKNOWN for
  non-Pass users; with-Pass operation is the verified configuration.

## Decision table D1–D8 (filled from spike evidence so far)

| # | Question | Verdict |
|---|---|---|
| D1 | Sidecar-direct provision + tune works (S1.2)? | PARTIAL — provision + complete-set PUT verified end-to-end (S1.2); tune not attempted (prod sessions active, shared lines) |
| D2 | Merged provider surfaces Live TV on real client (S1.4)? | UNKNOWN — merge verified through the facade (JSON+XML, Features intact, reverted); real client not run (needs maintainer client) |
| D3 | No absolute sidecar URLs beyond Location (S1.4)? | UNKNOWN — no livetv playlist captured; grid/provider responses carried none |
| D4 | Recordings library capturable/reusable (S1.3)? | NO via probed APIs — no section created/associated at any lifecycle point; assume dropped-on-replace |
| D5 | Passes/schedules capturable (S1.3)? | UNKNOWN — endpoint exists (`size=0`); no objects existed to capture |
| D6 | Two lineups' GuideNumbers coexist (S1.5)? | PARTIAL YES — two DVRs coexisted and mapped at PMS level (1 shared number); client collision behaviour unverified |
| D7 | Live tune needs no Plex Pass (S1.5)? | UNKNOWN for non-Pass — owner account verified Pass (comped, active) by read-back 2026-12-15 |
| D8 | Recording needs Plex Pass (S1.5)? | UNKNOWN for non-Pass — same read-back; recording itself not exercised |

Kill criteria: K3 not triggered (channelmap in ~5 s, PUT 200). K1/K2 untested (no real client/playlist yet).
GO/NO-GO: **conditional GO** for Tasks 2–4 as written (exact call forms proven), gated on the real-client
S1.4 check (D2) and a tune (D1) before anything ships. Task 3 must treat prefs PUT as unverified (400
observed) and recordings as dropped-on-replace (D4).
