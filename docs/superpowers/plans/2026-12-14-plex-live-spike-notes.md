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
  form) → PMS **400** here (with `transcodeProfile` among the keys — see the solved note below), as do form-body, JSON-body and nested encodings from a
  bare token client: every key and no params alike. **PUT solved 2026-12-15**:
  the poison was `transcodeProfile` — a DVR *attribute* (it sits on the `Dvr`
  element), not a writable pref; PMS log: `Invalid preference 'transcodeProfile'
  referenced.` (a lone-key PUT instead logged `EPG[xmltv]: comskipMethod
  preference not found`). PUT of every read-back `Setting` **except**
  `transcodeProfile`, same values, → 200 (bare token and web-client headers
  alike), and the following GET showed values unchanged. Task 3: send the
  captured ids minus `transcodeProfile`.
- **Tune verified (2026-12-15, prod-idle window)**: with prod at zero sessions
  (the spike shares the prod provider account/lines, so this waited for idle),
  `POST /livetv/dvrs/<key>/channels/coax-1/tune` with `X-Plex-Session-Identifier`
  → 200: `MediaSubscription` (type 4, the live session) + `MediaGrabOperation`
  `status=inprogress`, a `Video` at `/livetv/sessions/<uuid>` whose `Part` key is
  the relative playlist path `/livetv/sessions/<uuid>/<session>/index.m3u8?...`.
  The spike hub showed the session (`/stream/<uuid>.ts` playing through coax).
  The playlist **body** was captured 2026-12-15 (see Playlist capture below);
  no absolute sidecar URL appeared anywhere in the tune response — the
  only absolute URLs were https image thumbs. Stopping works via
  `DELETE /media/subscriptions/<session-key>` per the web bundle; in the event
  the session had already ended on its own (idle timeout) when cleanup ran.
  Guide/tune in Plex Web still not viewed through the facade (see S1.4 manual
  test — the client reached the sidecar directly).

### Playlist capture + decision requirement (2026-12-15, prod-idle window)

- A direct GET of the tune Part `index.m3u8` 404s until a transcode decision
  registers the session: PMS log `Failed to find SRM session <id>` (invented
  session id, no decision) and `Session <id> doesn't allow direct play` (after
  a *transcode* dash decision). The real-client sequence (from the PMS log of
  the 2026-12-14 web playback): tune POST with `X-Plex-Session-Identifier` →
  `GET /video/:/transcode/universal/decision?...&protocol=dash&directPlay=0`
  → `start.mpd` → the PMS transcoder itself fetches the grabber HLS playlist
  and `.ts` segments on loopback (206s).
- The decision 400s from a bare-token client and returns 200 with ordinary
  Plex Web client headers (`X-Plex-Product/Platform/Provides/Version/Device`
  etc.); its `resourceSession` is the tune's session identifier.
- With `protocol=hls&directPlay=1` the decision answers `Direct play OK` and
  the Part key then serves 200. **Captured playlist**: `#EXTM3U`,
  `#EXT-X-VERSION:4`, `#EXT-X-TARGETDURATION:3`, `#EXT-X-MEDIA-SEQUENCE:0`,
  segment lines are bare relative names (`00000.ts`, `00001.ts`, …) — no
  absolute hosts at all (no `33400`, LAN IP or `http(s)://`). The DASH
  `start.mpd` is likewise relative (`session/<id>/$RepresentationID$/$Number$.m4s`);
  the only absolute strings are XML namespace/schema URIs. D3 = YES.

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
  pref names a library — the association is **not capturable through the APIs
  probed** (section creation by API was proven later, S1.3b/c; the association
  itself remains uncapturable). No
  recordings existed on this clean-slate sidecar, so "old recording still playable"
  was not observable. Recordings dropped-on-replace must be assumed (Task 5/6 copy).
- Passes/schedules: `GET /media/subscriptions` → 200 `size=0` throughout. Endpoint
  and shape exist; there were no objects to capture (D5 stays open for objects).

## S1.3b recording schedule attempt (2026-12-15, prod-idle window; write rejected as tried here — solved in S1.3c below)

Call forms below are from the sidecar's Plex Web bundle (research), then executed
on the spike sidecar only.

- Recordings library section **can** be created by API (D4 refinement):
  `POST /library/sections?type=show&name=Coax Recordings&agent=tv.plex.agents.series&scanner=Plex TV Series&language=en-US&location=<recordings-dir>`
  → 201, section key 1. The pairing matters: agent `tv.plex.agents.series` (from
  `GET /system/agents`), scanner display name `Plex TV Series`, language `en-US`
  (bare `en` is invalid; the legacy agent/scanner pair is gone). Task 5 should
  use exactly this form (with the compose recordings volume path as location).
- Template step verified: `GET /media/subscriptions/template?guid=<airing-guid>`
  (guid from a watchnow `Video`) → 200 with a `selected` template (`type=1`)
  whose `Setting`s mirror the DVR prefs (`startOffsetMinutes`, `endOffsetMinutes`,
  `minVideoQuality`, `recordPartials`, …, plus hidden `oneShot=true`) and an
  opaque `parameters` string (1201 chars here) meant to be round-tripped verbatim.
- Schedule write **rejected**: `POST /media/subscriptions?<prefs>&<parameters>&type=1&targetLibrarySectionID=1&includeGrabs=1`
  → PMS 400 in every encoding tried (query bare-token, drop-empty-settings,
  `lineupChannel` filled, full web-client headers, form body). No grab was
  created (`/media/subscriptions/scheduled` stayed empty, no file appeared).
  This is the same 400 pattern as the DVR prefs PUT and `GET /library/sections/prefs`
  on this PMS build from API clients: several write/prefs endpoints reject
  bare-token automation while reads work. Recording therefore stays **unverified**
  as a write (D8 open below); the read/template half is proven. Cancel forms from
  the bundle for when a schedule does exist: `DELETE /media/subscriptions/<key>`
  (whole rule), `DELETE <grab.key>` verbatim (one grab; whether it halts an
  in-progress grab is undetermined from the bundle).

### S1.3c schedule write solved (2026-12-15, prod-idle window)

- Bundle flow (player save + template saga): parse the template's opaque
  `parameters` string back into its flat `hints[…]`/`params[…]` pairs, then
  `POST /media/subscriptions?{parsed params}&type=<template type>&targetLibrarySectionID=<section>&prefs[<setting>]=<template value>`
  (the saga sets `oneShot=false`; the player flow appends the parameters
  string *verbatim* after the `prefs[…]` pairs — never as a named
  `parameters=` parameter, which PMS rejects with `Missing required query
  parameter hints`). Web-client headers sent throughout.
- The test airing is a movie, and a movie cannot go into the show-type
  recordings section: PMS `Subscription: Movies can only be recorded into
  movie libraries.` A temporary movie section created with
  `type=movie&agent=tv.plex.agents.movie&scanner=Plex Movie&language=en-US&location=<dir>`
  → 201 (the legacy `com.plexapp.agents.none` agent is rejected with
  `'agent' is missing or invalid / new scanner needs to be paired with new agent`).
- Result → **200**, a `MediaSubscription` (key 8; target section and location
  echoed back); `GET /media/subscriptions` lists it and
  `GET /media/subscriptions/scheduled` shows the `MediaGrabOperation`. The
  grab started (spike hub session, disconnected 7 s later when cleanup ran).
  Cleanup: `DELETE /media/subscriptions/8` → 200, temp movie section deleted
  → 200; final state back to size=0 subscriptions and the single show
  recordings section. **Schedule creation + scheduled grab are proven;
  recording completion and file playback are not** (deleted in flight).
  Task 5: movie airings need a movie-type recordings section.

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
  the route is passthrough either way). The exact grid form was later found in the
  bundle: `GET /<provider>/grid?channelGridKey=<channel id>&date=<yyyy-MM-dd>`
  where the key is a `Channel` id from `GET /<provider>/lineups/dvr/channels`
  (`gridKey == id == vcn` there). Game channels return their airings that way;
  regular channels return size 0 (the sidecar generates grid airings only for
  game/event channels; regulars show "Unknown Airing" in watchnow). No absolute
  sidecar URLs seen in any response captured (grid, watchnow, providers, tune);
  the livetv playlist body was captured 2026-12-15 (see Playlist capture).
- Reverted exactly per B5: original file restored into the spike container, spike
  instance restarted, `/media/providers` re-verified library-only (size=1). The
  patch was saved outside the repo and never committed. Prod untouched.
- **Real client not run**: the plex.tv-discovery client check (Live TV tab on an
  owner client through the facade) needs the maintainer's signed-in client. D2
  stays UNKNOWN until then; the merge shape it depends on is verified.
- Re-applied for a manual-connection client test (2026-12-15), then reverted again:
  the maintainer's client found the **sidecar directly via LAN discovery** (the
  facade logs show no client requests, and the sidecar does not appear in the
  account's plex.tv server list), so the manual-connection route through the
  facade was never exercised — the app/device and whether it allows a manual
  server address are still unanswered. Prototype restored out again afterwards:
  file hash matches the saved original, merge fetch absent, spike healthy, and
  `/media/providers` through the facade re-verified at size=1. D2 stays UNKNOWN;
  the discovery-bypass risk applies to any client that can see the sidecar.
- **Manual Plex Web test (2026-12-15)**: prototype re-applied (curl-verified
  merged `/media/providers` size=2, JSON+XML, through the facade) and the
  maintainer opened the facade's `https://<spike-host>:32599` in Plex Web: Live TV tab
  present, guide numbers right, ESPN played. **But the facade logs show the
  client made only `GET /` (401), `GET /favicon.ico` and
  `GET /web` (302) requests to the facade** — the PMS log shows that same
  client hitting the *sidecar* directly for everything else (`/media/providers`
  ×4, `/grid` ×15, channels, tune, `start.mpd` ×21, DASH session segments).
  Mechanism found and verified: the facade forwards the sidecar's `Location`
  **verbatim** (`GET /web` through the facade → `302 Location:
  http://<sidecar-address>/web/index.html`), so the browser landed on the
  sidecar origin and never used the facade again. This is exactly Task 2's
  planned `Location` rewrite; whether a client whose origin *stays* on the
  facade then also stays there (vs. picking a sidecar connection from
  `/identity`) is untested. D2 therefore stays UNKNOWN — the facade route is
  still not exercised end-to-end by a real client; retest after Task 2.
  Playback observation: the launch "pause" was startup buffering — PMS
  timeline for the session: `playing` 04:33:19Z → `buffering` 04:33:19.7Z →
  `playing` 04:33:24Z, progress advancing every 10 s to 85 s when stopped,
  while the DASH transcode warmed up (`start.mpd` polling, first segments).
  Prototype reverted again afterwards: hash matches the saved original,
  facade `/media/providers` re-verified size=1, zero sessions on spike/prod,
  prod untouched.
- **Task 2 retest (2026-12-15) — D2 = YES**: with Task 2 deployed to the spike
  (provider merge + Location rewrite + livetv carve-outs), the maintainer retried the
  manual Plex Web connection: tab present, guide numbers right. First attempt failed
  "Could not tune channel (No activity)": facade logs showed the tune POST 200 and the
  grabber running on the spike hub, but no decision request followed — the passthrough
  dropped the `X-Plex-Activity` response header Plex Web waits on (it was not in
  `RETURN_HEADERS`). Fixed by forwarding all `X-Plex-*` response headers (unit-tested),
  redeployed, and verified live (facade tune returns the activity header; the test
  subscription was deleted). Retry: playing, after the usual transcode-startup pause.
  Facade debug logs show the client fetching `start.mpd`, DASH session segments and
  livetv timelines through the facade (all 200); the PMS log shows zero direct client
  segment hits in the window. Task 2 `server.py` reverted afterwards: hash matches the
  saved original, facade `/media/providers` re-verified size=1, zero sessions on
  spike/prod, prod untouched.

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
- XMLTV-id ordering (`coax-100` vs `coax-99`): grid is per-channel (one airing
  list per `channelGridKey`), so it encodes no cross-channel order. Document order
  in `/lineups/dvr/channels` and `/watchnow/all` here is numeric ascending, but
  every same-prefix group is equal-width, so numeric vs lexicographic order is
  indistinguishable on this lineup — still open, needs a 99/100-style pair.
- TunerCount: both devices report the global sum (10) — wart confirmed again.
- Pass status (B4, answered 2026-12-15 by read-back): the owner account's
  subscription is active (comped plan) with livetv/dvr features present — the
  account **has Plex Pass**, stated categorically. Behaviour on a non-Pass account
  remains untested (no non-Pass account available), so D7/D8 stay UNKNOWN for
  non-Pass users; with-Pass operation is the verified configuration.

## Decision table D1–D8 (filled from spike evidence so far)

| # | Question | Verdict |
|---|---|---|
| D1 | Sidecar-direct provision + tune works (S1.2)? | YES — provision, channelmap PUT and tune verified (tune in a prod-idle window; spike hub session confirmed) |
| D2 | Merged provider surfaces Live TV on real client (S1.4)? | YES — Task 2 deployed to the spike: manual Plex Web through the facade shows the Live TV tab with correct guide numbers and plays (after the usual transcode-startup pause); facade logs show providers/grid/tune/decision/start.mpd/segments/timeline all served through the facade, PMS log shows no direct client segment hits. First attempt exposed the missing `X-Plex-Activity` forwarding, fixed and retested |
| D3 | No absolute sidecar URLs beyond Location (S1.4)? | YES — HLS playlist captured with bare relative segment names only; DASH `start.mpd` relative SegmentTemplate; no sidecar/LAN absolute URLs in tune/decision/start/grid/watchnow/provider bodies (XML namespace URIs excepted) |
| D4 | Recordings library capturable/reusable (S1.3)? | NO association via probed APIs — section creation works for both types (show + `tv.plex.agents.movie`/`Plex Movie`, S1.3b/c), but no DVR association is capturable; assume dropped-on-replace |
| D5 | Passes/schedules capturable (S1.3)? | PARTIAL YES — our created subscription listed by `GET /media/subscriptions` and `/scheduled` and deleted cleanly (S1.3c); capture of pre-existing user passes uses the same endpoints (objects we created only) |
| D6 | Two lineups' GuideNumbers coexist (S1.5)? | PARTIAL YES — two DVRs coexisted and mapped at PMS level (1 shared number); client collision behaviour unverified |
| D7 | Live tune needs no Plex Pass (S1.5)? | UNKNOWN for non-Pass — owner account verified Pass (comped, active) by read-back 2026-12-15 |
| D8 | Recording needs Plex Pass (S1.5)? | UNKNOWN for non-Pass — Pass verified on the account, and with it the schedule write is proven (200, scheduled grab; S1.3c). Recording completion/file playback unverified (deleted in flight) |

Kill criteria: K3 not triggered (channelmap in ~5 s, PUT 200). K2 cleared (D3 YES, playlist captured). K1 cleared (D2 YES through the facade after Task 2; the earlier bypass was the verbatim `/web` Location, rewritten by Task 2).
GO/NO-GO: **GO** for Tasks 2–4 as written (exact call forms proven, tune verified, D2 cleared on a real client through the facade). Prefs PUT (minus `transcodeProfile`) and the recording
schedule POST are now proven writes (S1.2/S1.3c); recordings are still dropped-on-replace (D4 association).
Task 5 can create the recordings sections with the proven forms in S1.3b (show) and S1.3c (movie).
