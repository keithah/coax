# FastChannels provider: design

Date: 2026-12-03. Branch: `feat/fastchannels`, based on `feat/egress-vpn-ui` (PR #2, fac8b66), because
production already runs the egress build (`egress-88f7d08`) and FC's routing depends on it. *(My call.)*

## Intent

FastChannels (FC, kineticman/FastChannels v6.2.5, running at `http://192.168.1.60:5523`) aggregates TVE and
FAST sources (A+E, AMC, Discovery, FOX, ESPN, DirecTV, Local Now, C-SPAN...). Its streams have **no slot
limit**; the IPTV providers in coax have few slots. When a channel exists in both, the maintainer wants one channel in
Channels DVR, playing FC first, with the IPTV stream only as the backup, so IPTV slots stay free.

The maintainer also wants **all channel management in coax**: FC becomes a headless backend (its UI is only for source
logins and scrape settings), and FC's own Channels DVR source goes away. "Less stuff to maintain in multiple
places."

## Goals

1. A new provider type, `fastchannels`, added on the Providers page with just FC's address.
2. Its catalog is FC's **whole** channel list (from the API, not FC's enabled-only M3U), grouped by FC source,
   browsable and pickable like any provider's catalog. FC-only channels (Local Now, C-SPAN, TVE channels the
   IPTV provider lacks) become normal coax channels.
3. Auto-match pairs FC and IPTV streams of the same channel (Gracenote ID first) with **FC as the main stream**.
4. **Sync:** coax turns a channel on in FC when a coax channel starts using it, and off when no coax channel
   uses it any more, so FC scrapes its guide; coax reads that guide.
5. **FC stays first:** Smart Standby never permanently moves an FC main stream below an IPTV stream.

## Non-goals

- FC event/sports channels (ESPN events, NFL, "FOX Sports: no current listing") in the event-groups feature
  (`feat/event-groups`). They come in as ordinary channels; event handling is a later change.
- Managing FC sources, logins, scrape schedules, feeds or channel numbers from coax.
- Channels FC plays only through a bridge (`requires_drm_bridge`, PrismCast/ah4c), and DASH channels
  (`playback_mode`/`stream_type` `dash`, e.g. NBC TVE): coax's engines are HLS/TS only. Hidden from the catalog.
- FC VOD.
- Automatically removing FC's source from Channels DVR (a documented manual step).

## Anti-goals (failure even if it "works")

- coax turning off an FC channel the maintainer turned on by hand.
- IPTV quietly becoming the main stream of FC channels after an FC hiccup, eating slots for days.
- FC streams routed through the VPN (TVE tokens are tied to FC's sign-in and IP).
- An Auto-match suggestion applied without review (CLAUDE.md: suggestions are a holding pattern).

## What exists today (grounding)

- **coax:** a channel has an ordered `streams` list, each `{provider, stream_id, disabled?}`; failover walks it
  in order (`app/hub.py` `_candidates`). A slot is taken only on the provider actually playing; a backup on
  another provider holds no slot until the engine switches to it (`Hub._follow`, `extra_slots`). Provider types
  are `xtream` and `m3u` (`app/providers/__init__.py` `_kind`, `catalog.fetch`). Feed health / Smart Standby is
  `app/feedhealth.py` (block 12 h / 24 h / 3 d; on a block the saved order changes once and never moves back).
  Auto-match backups: `app/backups.py`. Guide: one source per channel, Gracenote station **or** XMLTV id.
- **FC API (observed, unauthenticated on this install):**
  - `GET /api/channels?per_page=2000` → `{channels, page, pages, total}`; 1,173 channels. Useful fields: `id`,
    `name`, `source_name`, `slug`, `stream_url`, `stream_type`, `gracenote_id` (525 have one), `is_enabled`,
    `is_active` (595 inactive), `is_duplicate`, `review_state` (`approved`/`pending`), `disable_reason`,
    `requires_drm_bridge`, `category`, `language`, `country`, `logo_display_url`, `description`.
  - `GET /api/channels/<id>/preview?detect=0` → `play_url` (e.g. `/play/aenetworks_tve/aetv.m3u8`),
    `channel.playback_mode`, `channel.source_display_name`. **The play URL cannot be derived from
    `stream_url`** (localnow `localnow://<uuid>?slug=…` → `/play/localnow/<uuid>.m3u8`; fox_tve differs
    entirely), so it is always taken from here.
  - `GET /play/<source>/<x>.m3u8` → 302 to the upstream CDN (DAI, Uplynk). **Works for channels that are off
    in FC** (verified: Cooking Channel). 503 + `Retry-After` + `X-FastChannels-Error` when the source has nothing
    live.
  - `PATCH /api/channels/<id>` JSON `{"is_enabled": true|false}` (what FC's own toggle sends).
  - `GET /epg.xml`: XMLTV for **enabled** channels only; XMLTV channel id = `<source>.<key>` as in the M3U's
    `tvg-id`. `/m3u/gracenote` carries `tvc-guide-stationid`.
  - `GET /api/sources`: source list with display names and counts.

## Approaches considered

- **A. FC as a plain M3U provider** (point coax's `m3u` type at FC's feed). Zero code, but only enabled
  channels are visible and you pick channels twice (FC, then coax). Rejected: two places to manage.
- **B. Read-only `fastchannels` type** (whole catalog from the API, Gracenote for Auto-match). FC channels
  without a Gracenote ID have no guide, because FC builds XMLTV only for enabled channels.
- **C. B plus sync (chosen by the maintainer).** coax turns FC channels on/off as coax channels use them, and reads FC's
  XMLTV. FC becomes headless. Cost: coax writes to another app through an undocumented API that FC updates
  could change.

## Design

### Provider

- Type `fastchannels`; fields: name, `url` (FC base URL, typed by the user, verified by a test call to
  `/api/channels?per_page=1`). One implicit line, unlimited streams (`max_streams` 0). Test connection reports
  "reachable" and the channel count (FC has no version endpoint).
- If FC answers 401 (an FC with sign-in turned on), the provider shows an error saying coax needs FC without a
  sign-in. *(Builder's call whether to add FC credentials later; not needed for this install.)*
- Route: **direct**. FC's `/play` is a 302 to the CDN (`dai.google.com`, `*.amdvids.com`, Uplynk), so the
  playlist and segments are fetched by coax itself, through whatever route its egress gives this provider.
  US TVE CDNs may geo-check, and the sign-in is FC's at home, so a new `fastchannels` provider gets an explicit
  `direct` assignment in `egress.assignments` (PR #2 honors an explicit per-provider choice in every mode,
  `app/egress.py` `route_for`). The user can still change it on Settings. *(My call.)*

### Catalog

- Fetch `/api/channels` (all pages). Keep channels with `is_active`, `review_state == "approved"`, not
  `is_duplicate`, not `requires_drm_bridge`, `stream_type` not `dash`. Everything else is left out of the
  catalog (not shown as unavailable).
- Group = FC source, shown by display name (from `/api/sources` or `source_display_name`).
- Catalog stream: `stream_id` = FC `id` (string), name, logo (absolute URL from `logo_display_url`), category,
  `gracenote` = `gracenote_id`, `fc_disabled_reason`
  = `disable_reason` (shown on the stream row as a warning).
- Refresh on the normal provider scheduler.
- **A stream coax already uses that stops passing the filter** (FC marks it inactive, pending, duplicate, or
  DRM): kept on the channel and still tuned, never disabled or dropped by coax; the stream row shows FC's
  state as a warning. If it really can't play, normal failover and Smart Standby handle it (FC-first block
  rules below). Sync keeps it on in FC like any desired channel. A channel FC deletes outright is handled
  like a stream that vanished from an IPTV catalog (existing behavior). *(My call: a brief FC flip must not
  quietly turn a channel IPTV-only.)*

### Stream URL

- On first use of an FC stream (added to a channel), coax calls `/preview?detect=0` and stores `play_url` and
  the XMLTV id (`<source_name>.<source_channel_id>`; `source_channel_id` is only in `/preview`, not the list
  API) on the catalog entry/cache. `stream_url()` for `fastchannels` returns `<base><play_url>`. If the cached path
  404s at tune, refetch `play_url` once and retry. *(Exact caching location is the builder's call.)*
- Format is HLS. The engine must follow the 302 to the CDN; a 503 from FC counts as a dead stream (normal
  failover to the IPTV backup).

### Sync (turning channels on/off in FC)

- coax keeps, per FC provider, the set of FC channel ids **it** turned on (`owned`), persisted with the
  provider's state.
- **Desired** = FC ids referenced by any coax channel's non-disabled stream on this provider.
- Reconcile after every config save that touches channels or streams, and after each catalog refresh:
  - desired and off in FC → `PATCH is_enabled:true`, add to `owned`;
  - in `owned`, not desired → `PATCH is_enabled:false`, remove from `owned`;
  - desired and already on in FC (turned on by the maintainer) → leave, **not** added to `owned`;
  - in `owned`, desired, but turned off in FC since (FC auto-disabled it, or by hand) → turn back on once per
    reconcile and log/bell it with FC's `disable_reason`. *(My call: FC is headless now.)*
- Failures never block a save; they are retried on the next reconcile and shown on the provider card.

### Guide

- The provider's XMLTV URL is `<base>/epg.xml` (FC's Default feed is in "split" mode: `epg.xml` holds only enabled
  channels without a Gracenote ID; the others are matched by station). Channels with a Gracenote ID get the station (Auto-match /
  existing one-guide rule); others get the FC XMLTV id. A newly turned-on channel has no guide until FC's next
  scrape; the guide refresh after that picks it up.

### Auto-match and FC first

- Matching FC ↔ IPTV: same Gracenote station first (FC `gracenote_id` vs the coax channel's station / IPTV
  stream's station), then coax's existing name rules (`backups.find_backups`).
- When a suggestion would put an FC stream on a channel that has IPTV streams, the suggested order puts the FC
  stream **first**. A new channel created from an FC stream has it as main. Suggestions stay in To review.
- the maintainer's hand order always wins: dragging IPTV above FC is respected.

### Smart Standby: FC stays first

- In `feedhealth`, an FC stream that is the channel's main stream is **never moved down** when blocked and never
  displaced by a promotion. While blocked, tuning skips it (existing behavior), so the IPTV backup plays; when
  the block ends, FC is tried first again. The block lengths (12 h / 24 h / 3 d) are unchanged.
- The bell entry for such a block says FC is paused until <time> and the backup plays meanwhile (no "X is now
  the main stream").
- Mid-playback: a failover to IPTV stays on IPTV for that viewing (switching is a last resort); the next tune
  starts on FC.

### Migration (documented, manual)

1. Add the FC provider, pick channels/groups, review Auto-match.
2. Push the lineup to Channels DVR.
3. Remove FC's own source from Channels DVR (FC's Default feed now also carries the channels coax turned on,
   so leaving it would duplicate them).

## Testing

- Offline unit tests with recorded FC fixtures (`/api/channels` page, `/preview`, `/epg.xml` excerpt): catalog
  filtering and grouping, stream URL from `play_url`, reconcile cases above (including "turned on by the maintainer" and
  "auto-disabled by FC"), feedhealth "FC stays first", Auto-match order.
- Live check against the FC at :5523 on an idle line: one TVE channel (A&E), one Local Now channel, failover
  to an IPTV backup on a 503, and the guide appearing after FC's scrape.

## Left to the builder

- Module layout (`app/providers/fastchannels.py` expected), where `play_url` and `owned` are stored, how the
  provider card shows sync errors, and pagination details.
