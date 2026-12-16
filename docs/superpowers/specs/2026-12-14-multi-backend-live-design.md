# Multi-backend live TV: coax owns every output — design

Date: 2026-12-14. Status: design, pre-plan.

## Intent

Coax becomes the management tool for live TV on every backend it serves: Channels DVR
(today), Plex, Jellyfin, Emby, and Kodi. Per lineup, coax auto-provisions the backend's
tuner/source and guide, keeps them in sync as the lineup changes, and surfaces playback
and recording state back in coax. Coax controls channel numbers and the guide everywhere:
**no backend uses its own guide data for coax lineups.** Where a backend already has a
DVR/guide of its own in the way (today: an existing Plex DVR), coax replaces it — that is
a feature of the provisioning, with a confirm, not a silent act.

Live TV only in this design. VOD destinations (Channels DVR/Plex/Jellyfin/Emby `.strm`
libraries) are untouched and keep working beside the live backends.

## Goals

1. Per-lineup provisioning from coax for Plex, Jellyfin and Emby live TV, in the same
   shape as Channels DVR today (Add button, automatic sync, Sync now, status on the
   lineup card).
2. Our own Kodi PVR binary addon (`pvr.coax`): live channels, EPG and channel groups in
   a first release; coax is the management tool, Kodi is the player. **Not** IPTV Simple.
3. Coax-managed Channels DVR administration beyond sources/collections/monitoring:
   client settings, maintenance actions, DVR backups/list/download/restore — as far as
   each is actually automatable against the real server.
4. Seams (not the engine) for two later phases: coax's own DVR recording engine, and
   handing DRM-capable streams (FastChannels today, an ATSC 3.0 tuner later) to Kodi's
   `inputstream.adaptive` instead of the MPEG-TS handoff, so Kodi can play them itself.

## Non-goals

- Coax's own DVR recording engine in v1. Backends record themselves (Channels jobs,
  Plex/Jellyfin/Emby DVRs over coax tuners). The engine is a designed later phase.
- Kodi recordings/timers in the addon's first release (capabilities off; stubs return
  empty). Arrives with the coax DVR engine.
- DRM handoff to Kodi in v1. Designed seam only (see Kodi section).
- tvOS/iOS Kodi support. Kodi ships no binary PVR addons there; nothing to build.
- Managing backends' users, accounts or client apps (e.g. Jellyfin per-user Live TV
  enablement stays a Jellyfin-dashboard step; coax documents it).
- Channels DVR Favorites (per-device only, not server-visible — impossible by design).

## Constraints (settled decisions from this repo)

- Config changes only through `ConfigStore.update`; presence of a per-lineup block is the
  opt-in (`lineup["dvr"]` today). Unknown keys survive round-trips unvalidated — new
  blocks need `validate` entries but no migration.
- The output spine is shared: `guide/output.py` (`_entries`, `numbered`,
  `row_numbers`, `grouped`, `listed_channels`), per-lineup cached XMLTV files,
  `/output/m3u/<lineup>.m3u`, `/output/xmltv/<lineup>.xml`, hub `/stream/<uuid>.ts`.
  Two additive exceptions, both because the shared documents do not fit the new
  backends (found by the builder check + probes, Dec 14):
  1. **Programmes.** Today's lineup XMLTV carries programmes only for xmltv-sourced
     channels (plus FastChannels/zap2it/Plex/event fills); a Gracenote-guided channel
     often has no `<channel>` element at all and Channels DVR fills its guide from
     `tvc-guide-stationid`. New backends must not use their own guide data, so they
     need programmes in coax's XMLTV. A separate renderer (below) builds
     `/livetv/<lineup>.xml` from the guide indexes; today's file and Channels DVR's
     load-bearing gracenote/xmltv/both modes stay byte-for-byte alone.
  2. **URLs.** The shared M3U emits tuner-direct URLs (HDHomeRun-main channels,
     transcoding off) and `/stream/<uuid>.m3u8` segment-store masters (direct-HLS
     lineups). Jellyfin/Emby must never consume those — they bypass the hub (no
     failover, no line accounting). They get a livetv M3U variant that always points
     at coax's `/stream/<uuid>.ts` (or the hub-served `.m3u8` — builder decides from
     the probe), rendered by the same `output` machinery with a flag.
  Backends own their drift; the spine's existing behavior does not move.
- `channels_dvr.Syncer` internals (snapshot/owed/collections coupling), `dvr_collections`
  ownership rules, `plexserver` facade/sidecar identity, `hdhr` framing, `xcapi` merge,
  Jellyfin VOD `.strm` planning: not refactored.
- One DVR connection = one engine = one slot; kill before release. Provisioning code
  never tunes a stream or holds a line.
- Secrets: new config fields join `mask`/`unmask` or they leak. Backend credentials
  already in config (Jellyfin/Emby API keys, Plex sidecar token) are reused, never
  duplicated into new fields.
- Every background thread catches its exceptions; a broken backend never wedges coax
  (the Syncer/Jellyfin thread pattern).

## Approaches considered

**A — Deep integrations, phased by effort (chosen).** Phase 0 builds the livetv
documents every backend consumes (programmes renderer + livetv M3U + `tvg-chno`),
then a generic push-syncer modeled on `channels_dvr.Syncer`; Jellyfin/Emby live
first (one change, shared transport), then the Plex spike-gated phase, then the Kodi
addon as its own track, then Channels DVR admin (endpoints already captured live).
V1: backends record themselves; coax provisions and manages. DVR-engine and
Kodi-adaptive seams designed in now, built later.

**B — Coax DVR engine first.** Build `RecordSession`/scheduler/storage before any
backend work, then every backend plays coax recordings. Rejected: it delays live TV on
three backends behind the single biggest chunk, and provisioning for live+guide is
needed either way, so it saves nothing.

**C — Shallow only.** Polish M3U/XMLTV/HDHR docs, manual setup per backend, IPTV Simple
for Kodi. Rejected: against the maintainer's direction (coax manages everything; own
Kodi client).

## The common model

### Per-lineup opt-in blocks

Mirror `lineup["dvr"]` exactly — presence is opt-in, content is sync state only:

- `lineup["plex"]`, `lineup["jellyfin"]`, `lineup["emby"]`, `lineup["kodi"]` — each
  `{"id"/"name": <assigned on the backend>, "added_at": …}` as the backend needs.
  `lineup["dvr"]` keeps its name and shape.
- A small registry beside the output spine (`app/guide/output.py` or a new
  `app/livetv.py`): `LIVE_DESTS = ("channels-dvr", "plex", "jellyfin", "emby", "kodi")`,
  `lineup_dest_on(cfg, lineup, dest)` = global gate AND block present,
  `dest_lineups(cfg, dest)`.
- Pull surfaces stay implicit and ungated exactly as today: HDHR emulation, Xtream
  Codes, raw `/output/*`. Push destinations (Channels DVR, Jellyfin/Emby live, Kodi
  PVR API) are the managed ones. If HDHR gating is ever wanted it is a one-line filter
  in `hdhr.enabled_lineups()` — not now.

### Global gates

Existing config blocks, reused: `channels_dvr{url,enabled}`, `plex{...}` (sidecar
token via `tls.read_identity` / kept account token), `jellyfin{enabled,url,api_key,
token,user,...}`, `emby{enabled,url,api_key,...}`. New live serves need their own
on/off distinct from VOD where the product wants it (e.g. `jellyfin.live_enabled`,
`emby.live_enabled`, `plex.live_enabled`): serving live must not force-enable a VOD
destination or vice versa. `validate` + `fill_defaults` entries follow the existing
blocks. Kodi needs no server credential in v1 (LAN model, below).

### The push syncer

One generic syncer shaped like `channels_dvr.Syncer` (new `app/livetv.py`, or per-dest
modules calling a shared helper — builder's call, see Decisions): config-change
listener debounced ~3 s, 300 s tick, in-memory baseline per (dest, lineup) = output
rows (`output.numbered()` + livetv XMLTV/M3U cache stamps + base URL), owed-retry on
failure, calls `xmltv.refresh(cfg, wait=False)` at most once per pass. Per-dest
connector functions do the actual provisioning (below). `main.py` constructs syncers
beside `app.dvr`, registers `on_config` listeners, stashes `app.<dest>_live`;
`App.on_refresh` requests syncs beside the existing Jellyfin/Emby ones. Routes mirror
`h_lineup_dvr_*`: `GET|POST /api/lineups/<id>/<dest>`, `POST …/<dest>/sync`, plus
`POST …/<dest>/remove` (teardown, below).

**Teardown (builder-check gap, now settled):** every push dest gets an explicit
Remove action (route + button, confirm) that deletes coax's backend objects using
IDs recorded in the lineup block/state, then clears the block. Deleting the lineup
itself leaves backend objects orphaned-but-recorded if the block is gone — no, the
lineup delete path must call the connector's remove first (best-effort, logged);
a restore that lacks the blocks must never mass-delete (unknown provenance = hands
off). Switching a global live gate off is a **pause** (sync stops, backend objects
stay), matching the Channels DVR / Jellyfin VOD precedent; unplanned drift is
repaired by the next sync, not by a deletion watchdog — except Plex, where the
spike may keep a reconcile step scoped to devices coax itself registered (recorded
DeviceIDs only).

### Shared output tweak — `tvg-chno` (audited Dec 14)

Add `tvg-chno="<coax channel number>"` to `#EXTINF` lines in `output.m3u`, **only when
the number is non-empty, immediately after `channel-number`** (mirrors the conditional
`tvc-guide-stationid` pattern; absence = "auto-assign me"). Jellyfin reads `tvg-chno`
first (10.10/10.11 source-confirmed); coax today offers it no numeric form at all.
Audit verdicts: Channels DVR unaffected in normal numbering (identical value);
**live gate before rollout** — a DVR source with `numbering="ignore"` + start 5000
must still shows 5000+place numbers after refresh (if DVR honors `tvg-chno` over
*ignore*, suppress the attribute for DVR-served lineups in ignore mode — the one
per-dest exception). One test file needs its exact-string assertions updated
(`tests/test_guide_xmltv.py`); `channels_dvr._numbers` must NOT learn to read
`tvg-chno`. XC already emits `tvg-chno` from its own renderer — untouched.

Emby: public source does **not** read `tvg-chno` (parser precedence: numeric title
prefix → numeric `tvg-id` → `channel-id` → URL filename) though Emby docs claim
support. Dual-encode on the Emby-served livetv M3U: `tvg-chno` **and** title prefix
`<number>. ` (both parsers strip the prefix; Jellyfin takes `tvg-chno`). The title
prefix lives only in the livetv M3U variant (next section), never the shared one —
and only if the live Emby probe (E7) confirms the need; if current Emby honors
`tvg-chno`, skip the prefix.

### Livetv documents (Phase 0 — the programmes renderer and the livetv M3U)

New module `app/guide/livetv.py`, deliberately outside `xmltv.refresh` (its failure
must never stall the load-bearing lineup files). Two documents, both served by the
main server beside `/output/*`:

**`/livetv/<lineup>.xml` — programmes XMLTV.** Generated from the Guide-page indexes,
not from provider downloads:
- Source: `Browser` programme picking (DVR copy → station by id → channel XMLTV id
  → event entry → FastChannels-for-station → name-matched station when in DVR),
  read through `index.Reader.programs` batched per source. A new windowed core
  (`Browser.programmes(lineup_id, start, stop)`) serves both this renderer and Kodi's
  `/pvr/v1` EPG — Kodi asks the indexes directly, never parses this file.
- Every listed channel gets a `<channel>` shell (name/logo from config) plus its
  programmes; a channel with no source anywhere gets the shell only — **no filler**
  (backends treat filler as recordable programmes; the renderer also filters
  Gracenote's own "No event scheduled" rows that the `dvr` index deliberately keeps).
  Channels dropped from `Browser` rows because they're hidden in the DVR (but listed
  in the M3U) get shells in v1; direct picking is a later refinement.
- Fallback for sourceless channels: copy that channel's programmes from today's
  cached lineup XMLTV if present (inherits zap2it/Plex-guide/event fills for free).
  Game channels (`coax-game-<n>`) emit their existing `xmltv.game_entries` elements
  verbatim — with the inherited constraint that gracenote lineups list no game
  channels in the M3U, so none in XMLTV either (parity; a gracenote-lineup game
  listing is a separate, already-open question).
- Shape: `<programme start="20261214120000 +0000" ... channel="coax-42">` with
  title/sub-title/desc/icon and episode systems reconstructed from the index
  (`onscreen` S01E04, `xmltv_ns`, `dd_progid` when EP/MV). **Fidelity ceiling is the
  index schema:** categories/rating/live/new/non-EP progids were dropped at ingest —
  Jellyfin genre filtering starts empty until a schema extension (later phase,
  `_OLD_FIELDS`-style compat). All text XML-scrubbed (`xmltv._xml_text` — one control
  character would make strict .NET parsers reject the whole file).
- Horizon: `[now−3h, now+3d)` default (≈20–25 MB / ~48k programmes for 500 channels;
  14 d would be ~100 MB). A named constant, raised after measuring real backend
  parse times.
- Cache: `cache/livetv-prog-<lineup>.xml`, atomic tmp+rename, keyed by the browse
  `_index_stamps` tuple + config identity + renderer version. Stale-while-revalidate
  on request (single-flight per lineup; old file served meanwhile; synchronous only
  on first-ever generation); the guide Timer's existing 60 s prepare slot regenerates
  eagerly for lineups ever requested. Inner refresh cadence is inherited — DVR index
  4 h, provider XMLTV 12 h, events 1 h — no new network reads (Guide-page invariant).
  Disk floor mirrors `index.RESERVE` (500 MB): below it, serve existing cache, log.

**`/livetv/<lineup>.m3u`** — the M3U variant for Jellyfin/Emby (and the honest
baseline their syncers watch): same `output` rows/groups/numbers as the shared M3U,
but every URL is a coax URL — no tuner-direct, no direct-HLS segment-store masters
(plain `/stream/<uuid>.ts`; builder confirms against the probe whether Jellyfin
takes the hub `.m3u8` form cleanly — default TS). Title-prefix numbering applied
only in this variant, only for Emby if probe E7 demands it.

Plex consumes the HDHR emulation (URLs already always `/stream/<uuid>.ts` there) plus
this XMLTV. Kodi consumes neither document (JSON API below) but shares the windowed
programmes core.

## Per-backend design

### Jellyfin (first)

Coax already manages Jellyfin VOD over API key (`app/jellyfin.py`): thread, state file
`cache/jellyfin-state.json`, `on_config`, `_call` transport. Live TV extends the same
class/module — same credential, same ownership discipline (record server-issued IDs in
state; only ever delete what coax recorded).

Provisioning per opted-in lineup (verified against 10.11.2 source Dec 14; field sets
identical 10.10→10.11 except one added bool):

1. `GET /System/Configuration/livetv` — read tuners/providers; find coax's by recorded
   Id, else by Url/Path/FriendlyName. Never blind-POST: blank Id always appends a
   duplicate (the retry hazard — capture returned Id before any retry).
2. `POST /LiveTv/TunerHosts` `{"Id": <recorded?>, "Type":"m3u", "Url": "<base>/livetv/<lineup>.m3u", "FriendlyName":"coax <lineup>", "TunerCount":0, "AllowStreamSharing":true, "ImportFavoritesOnly":false, "EnableStreamLooping":false, ...}`.
   Save validates by fetching the M3U — unreachable Base URL fails the POST (good
   built-in check). Record returned Id.
3. `POST /LiveTv/ListingProviders` `{"Id": <recorded?>, "Type":"xmltv", "Path": "<base>/livetv/<lineup>.xml", "EnableAllTuners":false, "EnabledTuners":[<tunerId>]}`.
   Scoped to coax's tuner so it never competes; do **not** delete a user's other
   providers — scope ours off, leave theirs. (If a competing provider covers all
   tuners, Jellyfin takes the first that yields programs; scoping ours plus leaving
   theirs all-tuners can still shadow — surface this in status, don't silently delete.)
4. No channel-mapping calls: `tvg-id="coax-<id>"` == XMLTV `<channel id>`, Jellyfin's
   auto-match hits at the TunerChannelId step.

Auth verdict (source-traced, high confidence): the API key gets an Administrator role
claim **and** `UserPermissionHandler` short-circuits `LiveTvAccess`/`LiveTvManagement`
for API keys — so provisioning **and timer/recording management** all pass with the
key alone. (A Quick Connect *user* token is the weaker path; prefer the API key for
live calls, or verify J7 if the token path is used.) `POST /System/Configuration/livetv`
is a confirmed full-object replace — the dedicated TunerHosts/ListingProviders POSTs
are always preferred; the config POST only for recording paths/padding, GET→merge→POST.

`TunerCount:0` (unlimited) so Jellyfin DirectPlays `/stream/<uuid>.ts` instead of
remuxing, and `AllowStreamSharing:true` lets concurrent viewers share one upstream
pull. Saves via the dedicated endpoints auto-queue RefreshGuide (no manual trigger
needed; raw-config POSTs do not queue — one more reason to avoid them). Provisioning
polls `GET /LiveTv/Channels`/`GuideInfo` until programs appear, showing
"provisioning…" meanwhile. Removal: DELETE provider then tuner (both idempotent),
only recorded IDs.

Recording: Jellyfin's own DVR; status mirror = tuner/guide presence, `GuideInfo`
horizon, active timers/recordings (all readable with the key).

Failure modes: Base URL change remints Jellyfin channel ids (MD5 of tuner URL) and
orphans timers/recordings — treat Base URL change as re-provision (snapshot includes
it, like the DVR Syncer). **Multiple lineups per Jellyfin server:** overlapping
membership makes `TunerChannelId` guide-matching ambiguous (Jellyfin picks one
tuner channel). v1 rule: **warn, don't block** — the Add dialog notes overlapping
channels with another Jellyfin-opted lineup; disjoint lineups work. (Hard-limiting
was considered and rejected: overlapping lineups are normal in coax.)

### Emby (with Jellyfin — same change, subclass)

`app/emby.py` already subclasses `app.jellyfin.Jellyfin` for VOD; live goes in the
`Emby` subclass (or a sibling connector reusing its transport), never the Jellyfin
base — Emby's Live TV surface differs where it matters (no public 4.8–4.10 source
exists; verdicts below are legacy-source-traced + forum-corroborated, each with a
named live probe — checklist E1–E10 in the research notes):

- Same upsert-by-Id POSTs (`/LiveTv/TunerHosts`, `/LiveTv/ListingProviders?ValidateListings=true`),
  JSON-body DTOs, state discovery via `GET /System/Configuration/livetv`. Capture
  returned Ids. **Discover, don't assume:** the M3U tuner `Type` string and the xmltv
  provider wire `Type` are closed-source — read them from
  `GET /LiveTv/TunerHosts/Types` and from a dashboard-created provider read-back (E1/E3)
  before hardcoding.
- Auth split (the load-bearing difference): provisioning POSTs/DELETEs and all GETs
  are plain `[Authenticated]` — API key expected to pass. But timer create/update/
  delete, series-timer writes, recording delete and tuner reset call
  `AssertUserCanManageLiveTv()`, which resolves a *user* from the session; an API key
  has none → `SecurityException` (source-traced; forum-confirmed on 4.9.0.40 beta,
  staff-acknowledged, possibly fixed later — probe E6 settles it for the target
  build). Coax stays API-key-only: **Emby DVR management is read-only from coax**
  (mirror timers/recordings), writes stay in Emby's dashboard until/unless the
  maintainer asks for Emby user sign-in. The connector must distinguish this
  rejection from a bad key (coax's generic "refused the API key" message would lie).
- Premiere gate: provisioning likely works without Premiere, but single timers are
  cancelled at fire time and series timers silently no-op (HTTP 200, nothing created)
  without it. **Maintainer call (Dec 14): don't bother warning.** No entitlement
  probe, no UI warnings — provisioning proceeds and read-back verification stays only
  where it prevents duplicates/orphans (captured IDs), not as a user-facing health
  claim. If Emby recordings silently don't happen without Premiere, that's an Emby
  licensing fact the user owns; the README states it once.
- Numbers: dual-encode per the output-tweak section (`tvg-chno` + livetv-M3U title
  prefix if E7 proves the parser needs it); audit via
  `GET /LiveTv/ChannelMappingOptions` after provisioning.
- Built-in `emby` guide provider: scope coax's XMLTV to coax's tuner; delete the
  built-in provider only under an explicit "coax owns the guide" opt-in (it may serve
  a user's OTA tuner). Default: scope, don't delete.
- Same multi-lineup overlap warning as Jellyfin.

### Plex (HDHR emulation, spike-gated)

Path: coax's existing per-lineup HDHR emulation (`/hdhr/<lineup>/`, GuideNumber from
coax numbering) registered headlessly on the identity sidecar PMS, DVR created with
coax's XMLTV as the guide. Precedent: Threadfin/IPTV Tunerr do exactly this against
PMS 1.43.x APIs. Token: sidecar admin token coax already holds (`PlexOnlineToken` via
`tls.read_identity`, or the kept account token).

Provisioning sequence per opted-in lineup (from research, to re-verify in the spike):

1. Reconcile (discovery/repair only): `GET /media/grabbers/devices` + `GET /livetv/dvrs`;
   match recorded IDs and repair drift for opted-in lineups. A missing opt-in block is
   never by itself grounds to delete a device or DVR: ownership is exactly what a missing
   block leaves unproven, and an unrecorded DVR may be the user's own Plex DVR (the
   import-first case in step 3), so reconcile never deletes on that evidence. Deletion
   happens only on explicit removal (ownership checked against recorded IDs) or a
   confirmed replacement (step 3, import captured first).
2. `POST /media/grabbers/tv.plex.grabbers.hdhomerun/devices?uri=<base>/hdhr/<lineup>`
   → device key + `device://tv.plex.grabbers.hdhomerun/<DeviceID>`.
3. **Replace existing Plex DVR — import first, then replace (maintainer requirement):**
   Plex allows one guide source server-wide. If an existing DVR uses Plex's own guide
   (`epg.onconnect`), coax's provisioning must **import whatever Plex already built**
   before swapping: capture the old DVR's prefs (`GET /livetv/dvrs/{id}/prefs` —
   padding, defaults), its device/lineup wiring, and — the valuable part — its
   recordings: re-point/reuse the recordings library + volume so files already
   recorded stay visible and playable under the new DVR instead of orphaning. (Plex
   has no DVR "zip export" of schedules; the spike verifies exactly which pieces are
   capturable via API — prefs are documented, recordings-library association is the
   question to answer. Anything not capturable is recorded in `lineup["plex"]` state
   as knowingly dropped, with the confirm copy saying so.) Then delete + recreate
   with XMLTV — gated by an explicit confirm in the Add dialog ("This replaces
   Plex's DVR and guide on this server; your recordings stay") and recorded in
   `lineup["plex"]` state so coax only ever removes what it replaced/made. Never
   delete a DVR coax didn't create or replace without that recorded provenance.
4. `POST /livetv/dvrs?language=eng&device=<uuid>&lineup=lineup://tv.plex.providers.epg.xmltv/<enc(livetv-xmltv-url)>#<enc(name)>` (the programmes renderer document, `/livetv/<lineup>.xml` — never today's DVR file: Gracenote channels would arrive programme-less).
5. `POST /livetv/dvrs/{id}/reloadGuide`; poll `GET /livetv/epg/channelmap?...` until
   mappings appear (apps take 30–120 s).
6. One `PUT …/devices/{key}/channelmap` with the **complete** set
   (`channelsEnabled` all GuideNumbers + `channelMappingByKey[GuideNumber]=channelKey`).
   Full-replacement semantics: partial PUTs silently drop rows. This PUT is also the
   activation step.
7. `PUT /livetv/dvrs/{id}/prefs` for recording defaults once pref key names are
   captured live (guide refresh cadence, padding, resolution prefer-original).

Guide numbers: with XMLTV, coax's `GuideNumber` is the tuner-side number Plex binds
(`deviceIdentifier`); pairs are explicit ChannelMappings, so numbers are coax's. Known
wart: Plex orders the guide grid by XMLTV channel id; ids `coax-<n>` sort
lexicographically (`coax-100` before `coax-99`). Mitigation options (builder, spike
decides): accept it; or a Plex-facing XMLTV variant whose ids sort in number order
(Plex-facing only — the shared XMLTV keeps `coax-<id>` for every other consumer).

`TunerCount` is reported identically by every HDHR lineup device today (global sum);
multiple lineups × 10 over-commits Plex recordings against real provider lines. Spike
decides: per-lineup count in `hdhr.py` (each device reports honestly) — likely a small
`hdhr` change, flagged here because it touches the existing emulation.

**Facade surfacing (probed Dec 14 — settled design, spike now verifies):** apps
connect to coax's 32499 facade, which already presents the sidecar's identity
(machine id, cert) and already passes unmatched paths through to the sidecar with the
client's own token (`_passthrough`). The one hard blocker: facade `h_providers`
answers `/media/providers` with the library provider only, so apps never learn a
Live TV provider exists. Fix, in order:

1. Merge the sidecar's `/media/providers` entries (fetched with the client's token)
   into `h_providers`, keeping coax's library provider — without this apps never
   look for Live TV.
2. `/livetv/*`, `/media/grabbers/*`, `/tv.plex.providers.epg.*:*`,
   `/media/subscriptions*` already fall through — no change. Owner/Home tokens are
   authorized by the sidecar directly: **no token translation** (playback is HLS
   from "the server connection" the client already has; it cannot tell facade from
   PMS). Non-Home shared users get `allowTuners=0` from plex.tv — parity with a
   stock PMS; elevation (substituting the sidecar admin token on livetv paths,
   Tunerr-style) is deferred unless non-Home Live TV sharing becomes a requirement.
3. Carve-outs where owned routes collide: `/playQueues` and
   `/video/:/transcode/universal/*` must pass livetv-session URIs through instead
   of 404ing (spike decides if the client flow even fires them); rewrite absolute
   `Location` headers that point at the sidecar back to the facade host.
4. Recordings visibility through the facade's owned section routes is a **separate
   later scope** (needs the recordings volume below + section design) — live-watch
   first.

**The spike (still a hard gate before the Plex phase is planned, now a verification
list):** provision directly on the sidecar → confirm guide/tune in Plex Web at
`host:33400`; through the facade confirm `/media/providers` merge makes the Live TV
tab appear on a real client (owner account, plex.tv discovery); GuideNumber display
+ XMLTV-id ordering in the grid; two lineups reusing GuideNumbers (offset per DVR if
clients collide); DVR pref key names; no-Plex-Pass behaviour (live-watch needs no
Pass, recording does — check entitlement before offering recordings); owned-route
collisions observed in `COAX_PLEX_DEBUG` logs. Kill criteria: client ignores merged
provider (cache/entitlement checked at plex.tv) or PMS emits absolute sidecar URLs
in playlists beyond Location rewriting.

Recording: Plex writes recordings itself; needs a recordings library on the sidecar
backed by a **new writable volume** in the `coax-plex` compose service (today only
`/config` + read-only `/control-media`). Compose change rides along with the Plex
phase. Live-TV visibility for shared (non-Home) users is clamped by plex.tv
(`allowTuners`) — a sharing limitation to document, not fix.

### Kodi (own PVR binary addon)

A C++ `kodi::addon::CInstancePVRClient` addon (`pvr.coax`), modeled on `pvr.hdhomerun`
(minimal backend client) and `pvr.emby`'s architecture split: Kodi-independent
HTTP/JSON core (unit-testable) + thin Kodi adapter; JSON via vendored header-only
`nlohmann/json`; no other native deps. Separate addon repo (own license decision:
GPL-2.0-or-later is the Kodi-repo convention vs coax's MIT — maintainer call, flagged
below). One addon **instance** = one coax lineup (per-instance settings since Kodi 20):
`server_url`, `lineup_id`, (later) token, stream-format choice.

**v1 capabilities:** `SupportsTV`, `SupportsEPG`, `SupportsChannelGroups` only.
Recordings/timers/providers/scan/settings flags off; `GetRecordings`/`GetTimers`
stubs return empty so enabling them later is a flag flip, not a rewrite.
Streaming model: **Kodi-handled** — `GetChannelStreamProperties` returns
`PVR_STREAM_PROPERTY_STREAMURL` = coax's `/stream/<uuid>.ts` + `ISREALTIMESTREAM=true`;
Kodi plays it; addon never touches media bytes. Direct-HLS lineups (`.m3u8`) are a
v1.1 experiment (coax's HLS serving semantics were built around Channels DVR polling).

**Coax server side: a small read-only `/pvr/v1/` JSON namespace** in the existing
server (no sidecar):

| Endpoint | Source |
|---|---|
| `GET /pvr/v1/lineups` | config lineups |
| `GET /pvr/v1/lineups/{id}/channels` → `[{uid, number, name, logo, group, stream_url}]` | `output.numbered()` + `output.grouped()` (numbers/groups identical to the M3U); `number` keeps string form (`"2.1"`, `"6001"`, `""`) |
| `GET /pvr/v1/lineups/{id}/epg?channel=&start=&end=` | windowed programmes core (indexes directly — never parses the livetv XMLTV file) |

Each channel record carries a typed `stream` object (flat `stream_url` kept as a v1
mirror): v1 always `{"kind":"ts","url":"<base>/stream/<uuid>.ts","is_realtime":true}`.

Invariants: `uid` = coax's stable integer channel `id` (game channels get a reserved
synthetic range) — never positional, Kodi keys its PVR DB on it. Stream URL always the
coax URL (never the M3U's tuner-direct exception — that bypasses coax failover).
Auth v1: LAN/Tailscale model only, same as `/stream` + `/output` today; remote access
via app-passwords is deferred. Refresh: Kodi pulls on its own schedule; optional v1.1
`?rev=`/ETag + `TriggerChannelUpdate` polling.

**Adaptive/DRM seam (designed now, built later — corrected by probe).** Kodi-handled
PVR fully supports `inputstream.adaptive` (IA) purely via stream properties
(iptvsimple-proven): addon returns URL + `inputstream`/`mimetype`/header props, Kodi
core instantiates IA, no addon demuxing. Two later steps, kept distinct:

1. **Clear HLS, and DRM-direct for Kodi (the FastChannels case).** Flow today: FC
   sends its DRM channels to a bridge (apiTuner), which decrypts and serves a clear
   per-channel HLS master (`<bridge>/fc/s/tv/playlist.m3u8` shape, no credentials);
   coax tunes that through the hub on the bridge line. **Maintainer correction
   (Dec 14): when the client is Kodi, Kodi can handle the DRM URL directly**
   (inputstream.adaptive + Widevine) — no bridge decryption needed. Two sub-paths:
   - *Clear HLS via coax:* `{"kind":"hls","url":…}` pointing at coax's own
     hub-served `.m3u8` master (bridge tune limits stay hub-enforced; multi-audio/
     subtitles preserved; engine bypassed).
   - *DRM-direct:* coax hands Kodi the provider/apiTuner **original DRM manifest
     URL + license data**, Kodi/IA plays it itself. Tradeoff, now explicit: those
     plays bypass hub line accounting, failover and the stream-limit slate, and are
     invisible in coax Status. Accepted only as a deliberate, recorded decision
     (Plan A D-A1 in the Kodi plan) — and gated on data: coax's FC catalog today
     stores only the bridge clear URL, so the DRM manifest/license fields must
     first be surfaced by a probe of the FC/apiTuner data (Task 5 in the Kodi
     plan). Until both the data and the decision exist, `drm{}` is never emitted
     and capabilities report `drm:false`.
2. **True DRM (an ATSC 3.0-style encrypted source, later still).** Reserve the
   `drm` block — `{"type":"widevine","license_url":…,"license_headers":{...},
   "key_system":"com.widevine.alpha",...}` — translated by a version-aware property
   renderer in the addon core (Omega: `license_type`/`license_key` (+1024-char
   truncation workaround via short coax-proxied license URLs); Piers:
   `inputstream.adaptive.drm` JSON; never emit removed `manifest_type`). License
   default: Kodi/IA fetches directly; coax hosts a transparent license endpoint
   (short URL, token validated by coax, challenge forwarded verbatim) when secrets
   or truncation demand it. Widevine CDM on desktop platforms is an InputStream
   Helper client prerequisite — document, don't solve.

v1 ships the `StreamDesc`/`DrmDesc` types in the Kodi-independent core, tolerant
parsing (unknown kind → plain-URL TS fallback), and an `extra_properties` verbatim
escape hatch — every future IA knob then needs no wire change. No HLS/DRM URLs are
served in v1.

**Repo/license (maintainer call, Dec 14):** separate repository (`pvr.coax`, e.g.
keithah/coax-pvr), GPL-2.0-or-later per Kodi convention — official-repo eligibility
is worth more than license symmetry with MIT coax.

**Distribution:** self-hosted GitHub Releases zips per (Kodi major × platform) for v1
(Windows x86_64, macOS arm64+x86_64, Linux x86_64/aarch64, Android aarch64; branches
per Kodi major — PVR API jumps 8.2.0 Omega → 9.2.0 Piers, addon version major tracks
Kodi major). Optional `xbmc.python.repository` wrapper later. Official Kodi repo
(any) is a later phase: Team Kodi Jenkins then owns builds; submission is discretionary
and slow — don't gate v1 on it. Watch early: macOS unsigned-dylib loading, Windows AV
false positives on self-hosted zips.

### Channels DVR admin expansion (probe-led)

Already done in coax (do not rebuild): source add/update + auto-sync + renumber
force-guide, collections (mine/shared/import-all), job stop/skip/unskip/cancel, device
Stop, full monitoring mirror, VOD library files/groups/labels.

Captured live from `.10:8089`'s web UI bundles on Dec 14 (read-only probe; reads
confirmed live, writes bundle-exact — each write still gets one maintainer-clicked
verification before it ships enabled). The web UI is now the ground truth:

**Backups** (list/create/download/delete/restore all exist):
- List: `GET /backups?Path=<dvr.path>/Database&stats=false` → `[{Name, Time}]`
  (path from `GET /dvr` `.path`; without `Path` answers `[]`). Last backup also in
  `GET /dvr` → `last_backup`.
- Back Up Now: `POST /backups` (no body).
- Download: `GET /backups/download[?name=<Name>]` (plain anchor; GET-only route).
- Delete backup: `DELETE /backups?Name=<Name>`.
- Restore: `PUT /backups/restore {"Name":…}` — replaces library+settings, **stops
  the server, does not auto-restart** (user re-enables in Settings>General; the
  setup-flow variant `{"Path":…,"Name":…}` then `POST /dvr {"path":…}` tries to
  re-enable). Restore-from-file: `POST /backups/restore/upload` multipart `file`=zip.
  Destructive: confirm + coax re-polls `GET /dvr` afterwards.

**Maintenance** (body-less PUTs; completion polled via `GET /dvr` → `.activity`):
scan personal media `PUT /dvr/scanner/scan`; prune removed media
`PUT /dvr/scanner/imports/prune`; missing content list
`GET /dvr/pruner/deleted?raw=false` (live-confirmed) + trash
`PUT /dvr/pruner/deleted {"ids":[…]}` (moves to Trash; response `{pruned:[…]}` —
ids not pruned = file reappeared); reindex search `PUT /dvr/database/reindex`
(the 2017 `regenerate` guess is dead); movie info `PUT /dvr/movieinfo/update`;
audio fingerprints `PUT /dvr/fingerprint`; fetch guide updates `PUT /dvr/guide`;
re-download entire guide `PUT /dvr/guide?force=true` (confirm — discards cached
guide); virtual channels `PUT /dvr/lineups/X-VIRTUAL`; station logos
`PUT /dvr/guide/stations`; commercials reprocess `PUT /dvr/frames?scope=detected`
(status `GET` twin live-confirmed); clear streaming cache `DELETE /dvr/cache`.
**Excluded in v1:** `DELETE /dvr/guide` (delete & recreate database — highest risk
on the page; revisit only behind a danger confirm if ever).

**Trash:** list `GET /dvr/files?deleted=1&raw=false&sort=date_deleted&limit=5000`
(live-confirmed); empty `PUT /dvr/trash/empty`; restore-all `PUT /dvr/trash/restore`
(bundle-inferred — verify with one click); per-file undelete/permanently_delete
routes exist for the Trash page.

**Client settings** (per-key URL writes, not JSON):
- Registry: `GET /dvr/clients/info` (live: 366 entries incl. stale — coax UI
  defaults to connected/recent-first), `GET …/info/{cid}` (200 `null` for unknown —
  handle explicitly), rename `PUT …/info/{cid}/alias {"Alias":…}`,
  remove `DELETE …/info/{cid}` (confirm; last of the writes).
- Settings: `GET /dvr/clients/settings/{cid|global}` → flat `{dotted.key: "value"}`
  (absent = app default; per-client absent = inherit global). Set:
  `PUT /dvr/clients/settings/{cid}/{key}/{urlencoded value}` — value `""` is a
  **bare PUT** (no trailing segment), `null` is DELETE (restore inheritance); the
  empty-vs-delete distinction is load-bearing, mirror the bundle exactly.
- Copy-from and reset-all are client-side loops over those primitives (no endpoint);
  reset excludes sidebar/collections keys (check the bundle's filter when building).
- Sidebar nav = key `serverside.navigationitems` (comma-joined, max 15); channel
  collections per client = `serverside.channelcollections` (comma-joined slugs).
  The 89-setting catalog (keys/defaults/platforms) gets ported from the bundle
  (`clientSettings-*.js`) rather than invented.
- `GET /settings` (7,535 keys live) stays a read model only — no whole-dump writes.

**Collections rules — settled:** the web UI's own save sends items-only bodies
(rule fields attach only when the user edits rules), and automatic membership never
lands in `items` (several live collections are 100% rule-derived with `items: []`).
Coax's `PUT {"items":[…]}` is correct as-is; guardrail forever: never send rule
fields unless editing rules, then send all five normalized. One sacrificial live
toggle on a rule-bearing collection verifies before this phase ships.

Build order within the phase: read surfaces (backups list, clients list/settings,
trash, missing content, frames status) → maintenance PUTs (guide-fetch first,
prunes last, `?force=true` confirmed) → client-settings writes (rename → settings →
copy/reset loops → remove client) → backups writes (create → download →
delete/restore behind confirms + bounce handling). Server-settings writes (storage
paths etc.) deferred: read-mostly in the Outputs card, writes only after a further
probe. Favorites: document as not manageable (per-device by design).

## Coax DVR engine (later phase — seams only in v1)

Designed, not built, in this work. Shape (from research, grounded in hub code):

- `RecordSession(Session)` beside `WatchSession`/`VodHold` in `app/hub.py`: same
  engine processes, file sink instead of socket; inherit restart/failover/health/
  Smart Standby/line accounting. New env `COAX_RECORD=1` suppresses the engines'
  Channels-DVR-specific threads (job extension, viewer head start). Filter keepalive
  null packets + half-packet padding from the file. Persist `cache/recordings.json`
  (atomic tmp+rename) with resume-after-restart reconciliation.
- Capture raw TS to `.part`, finalize with copy-remux to MKV (near-zero CPU, all
  codecs/subtitles, native in every backend). If remux fails, keep `.ts`.
- Storage under a configurable `recordings.root` (default `/data/recordings`, expected
  to move to its own volume): Jellyfin-style `<Show>/Season NN/...` naming via existing
  `vod.safe_name`; never in snapshots/backups. Disk-reserve discipline mirroring guide
  indexes (500 MB reserve precedent, stricter for recordings: hard floor → finalize
  partial + refuse new starts + bell notification).
- Scheduler thread reading the cached guide indexes (`guide/index.Reader`): timers
  keyed by channel **uuid** (renumber-proof) + program identity hierarchy
  (event `episode/<key>` > dd_progid EP > season/episode > title+start flagged weak).
  Padding per timer/pass; conflict projection against provider line limits; admission
  at start with retries, never silent cancel.
- Playback by backend when it lands: Jellyfin/Emby folder library (best fit), Kodi PVR
  recordings, Plex section in coax's facade, Channels DVR import via existing VOD
  machinery (ownership-tracked; DVR DELETE destroys files — never route coax recordings
  through it unowned).

**v1 seams shipped now:** `recorder{enabled:false, root:"", max_gb:0, keep_days:0,
pad:{pre:60,post:120}}` config block ( inert), `GET /api/recordings/capabilities` →
`{recorder:"none", live_only:true}`, timer-record schema stored only if/when created
(`channel_uuid`, `start`, `stop`, identity, pad, source), Kodi addon capability stubs,
`/pvr/v1` channel record's `stream` object typed for the later DRM form. Per-lineup
`record_owner: backend|coax` documented now, default `backend`.

## UI

Follow existing patterns exactly (Settings cards with status lines; per-lineup blocks
cloned from `dvrBlock`; `generic SERVER` dest machinery in `settings.js`):

- **Settings → Outputs:** per backend card exists or extends — Jellyfin/Emby gain a
  *Serve live channels* switch + live status line (reachable, lineups served, last
  sync, error) + *Sync live now* beside VOD *Sync now*; Plex card gains *Serve live
  channels to Plex* (outside the `plex_available` gate — HDHR live needs no sidecar
  serve, though provisioning talks to the sidecar; builder resolves the exact gating
  from the spike) + live status via extended `GET /api/plex/status`. Channels DVR
  card gains Backups + Maintenance + Clients sections (probe-gated, above). Kodi: no
  card, no credentials — per-lineup opt-in only, surfaced in Guide→*For other players*.
- **Lineups:** destination badges beside *In Channels DVR*; per-dest block cloned from
  `dvrBlock` (skeleton → Add/Update button + Sync now + last-sync/error lines);
  edit dialog gains a "Live TV" switch group shown only for dests enabled in Settings.
  Plex Add dialog carries the replace-existing-DVR confirm. Legacy rule: absent block
  = not opted in (HDHR/Xtream pull surfaces unaffected).
- **Status:** per-backend monitor snapshot mirroring `h_dvrmon_get`
  (`GET /api/<dest>/monitor`, 503 when not running), plays stamped `coax_id` and joined
  into session cards (`joinPlays` pattern), leftover plays as own cards badged by
  backend, one hidden-until-enabled sidebar card cloned from `#dvrCard` per backend
  (Recording now / Coming up only where the backend exposes timers; Kodi gets nothing —
  its plays are plain coax sessions already). Job actions mirror
  `POST /api/dvr/jobs/<op>` per backend with per-app ask/done copy.
- **README:** TOC + `## Live TV in <backend>` per backend + Settings-reference rows;
  inline card copy matches. (Embeds test: compose changes — the Plex recordings
  volume — must land in README-embedded compose files together.)

## Phasing

| Phase | Scope | Gate |
|---|---|---|
| 0 | Livetv documents + shared spine: programmes renderer (`/livetv/<lineup>.xml`, windowed core, cache), livetv M3U variant, `tvg-chno` in shared M3U, dest registry, config blocks/validation, UI patterns | **DVR ignore-mode live test** for `tvg-chno`; manual Jellyfin add of `/livetv/...` URLs proves the documents |
| 1 | Jellyfin + Emby live provisioning (+ verify-by-readback, status lines); Emby read-only DVR mirror | live checklists J1–J7 (settled by source; confirm J1/J3) and E1–E10 (tuner Type strings, `tvg-chno`, Premiere, ManageLiveTV) |
| 2 | Plex HDHR provisioning incl. replace-existing-DVR, facade provider merge, recordings volume | **spike verification list** (sidecar-direct first, then facade + real client) |
| 3 | Kodi addon v1 (C++ client + `/pvr/v1` server API + self-hosted zips) | addon repo/license call; clean-machine load test |
| 4 | Channels DVR admin (backups/maintenance/clients/trash) | endpoints captured at `.10:8089` Dec 14; each write gets one maintainer-clicked verification before shipping enabled |
| 5 | Coax DVR engine + Kodi recordings/timers; Kodi clear-HLS kind, then true DRM | separate design when v1 seams prove out |

Phase 0 precedes 1–3 (all three consume its documents/core). 1, 3 and 4 are mutually
independent after 0. 2 cannot start building until its spike verifies.

## Risks

- **Plex facade surfacing** was the largest unknown; the Dec 14 probe settled the
  mechanism (provider merge + passthrough) — remaining risk is client behaviour
  (provider caching, absolute URLs in playlists), which the spike's kill criteria
  cover. Recordings-through-facade remains a separate later scope.
- **Emby silent Premiere no-ops** make "provisioned" a lie unless read-back verified.
- **Guide shadowing** on Jellyfin/Emby (all-tuners provider beating coax's scoped one):
  status must show it; never silently delete others' providers.
- **Base URL changes** remint backend channel ids (Jellyfin/Emby) and orphan timers:
  snapshot includes base_url; re-provision on change (Syncer precedent).
- **Kodi ABI churn** per major (8.2.0 → 9.2.0): keep the Kodi-independent core so
  ports stay small; budget a port per Kodi release.
- **Channels DVR private APIs** are reverse-engineered everywhere in coax already;
  admin writes (restore, storage paths) are the highest blast radius — probe, confirm,
  gate destructive ones behind explicit confirms.
- **Line exhaustion** is unchanged by this design (backends pull coax streams exactly
  like Channels DVR today; tuner counts are beliefs, provider caps are truth).

## Decisions left to the builder

- `app/livetv.py` shared push-syncer vs per-dest modules with a common helper.
- Emby title-prefix in the livetv M3U (only if probe E7 proves `tvg-chno` ignored).
- Plex XMLTV-id ordering mitigation (accept vs Plex-facing variant) — from the spike.
- Per-lineup HDHR `TunerCount` honesty fix in `hdhr.py` — from the spike.
- Renderer horizon knob raise (3 d default) after measuring real backend parse times.
- Kodi addon repo placement + license — settled Dec 14: separate repo, GPL-2.0-or-later.

## Open questions for the maintainer

Settled Dec 14:

1. Kodi addon: separate repo, GPL-2.0-or-later. ✔
2. Plex replace-existing-DVR: import what Plex built first (prefs + recordings
   library/volume reuse — spike verifies what's capturable), then replace. ✔
3. Emby Premiere: no warnings, no entitlement probe. Provision and move on. ✔
