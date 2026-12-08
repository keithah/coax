# FastChannels Provider Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `fastchannels` provider type whose whole FC catalog is pickable in coax, which turns the FC channels coax uses on and off in FC, reads FC's guide, and keeps FC streams first ahead of IPTV backups.

**Architecture:** A new provider module (`app/providers/fastchannels.py`) talks to FC's JSON API and keeps a small per-provider state file (resolved play URLs, XMLTV ids, which channels coax turned on, which are in use). A config-listener syncer (`app/fcsync.py`, same debounce pattern as `channels_dvr.Syncer`) does the turning on and off. Auto-match, channel creation and Smart Standby learn one rule: an FC stream goes first and stays first.

**Tech Stack:** Python 3 stdlib + `requests` (already used), unittest, vanilla JS UI (`app/web/pages/*.js`).

**Spec:** `docs/superpowers/specs/2026-12-03-fastchannels-provider-design.md`

## Global Constraints

- Branch `feat/fastchannels`, based on `feat/egress-vpn-ui` (PR #2). Never rebase onto `main` without asking.
- Provider type string: `"fastchannels"`. UI label: "FastChannels".
- FC endpoints used: `GET /api/channels?page=N&per_page=500`, `GET /api/sources`, `GET /api/channels/<id>/preview?detect=0`, `PATCH /api/channels/<id>` with JSON `{"is_enabled": bool}`, guide `<base>/epg.xml`. No other FC writes.
- Catalog filter: keep `is_active` true, `review_state == "approved"`, `is_duplicate` false, `requires_drm_bridge` false, `stream_type != "dash"`; **except** ids in use by a coax channel are always kept.
- Never turn off an FC channel coax did not turn on (`owned`).
- New `fastchannels` provider gets `egress.assignments[<id>] = "direct"`.
- coax rules (CLAUDE.md): no knobs, one fix per commit, American English, no em dashes in UI copy, UI checked at phone and desktop width before shipping, credentials never logged.
- Tests: `python3 -m unittest tests.<module> -v` from the repo root.

## Review Focus

1. **FC down or slow during a save:** a config save must never wait on or fail because of FC; reconcile errors show on the provider card and retry on the next reconcile. (Test in Task 4.)
2. **A channel the maintainer turned on in FC by hand:** never turned off by coax, even after a coax channel used it and then stopped. (Test in Task 4.)
3. **FC flips a used channel to inactive/pending/DRM:** stream stays in the catalog with an `fc_state` warning and keeps playing; it is never dropped. (Test in Task 2.)
4. **FC's API pages:** a catalog with more than one page is read completely; an empty answer never replaces a good catalog (existing `catalog.refresh` guard). (Test in Task 2.)
5. **Smart Standby blocks an FC main stream:** order unchanged, IPTV plays during the block, FC first again after it. (Test in Task 6.)

---

### Task 1: Provider type plumbing

**Files:**
- Modify: `app/config.py:29` (`PROVIDER_TYPES`), `app/config.py:431` (message)
- Modify: `app/server.py:1220-1240` (provider create/update normalization), `app/server.py` `h_providers_create`
- Test: `tests/test_fastchannels.py` (new)

**Interfaces:**
- Produces: providers with `type == "fastchannels"`, base URL in `provider["server"]` (passed through `fix_url`), one default line `max_streams 0`; `cfg["egress"]["assignments"][pid] == "direct"` after create.

- [ ] **Step 1: Write failing tests** in `tests/test_fastchannels.py` class `ProviderTypeTests`, using the existing server test harness pattern from `tests/test_server_api.py`:
  - `test_create_fastchannels_provider`: POST `/api/providers` `{"name":"FC","type":"fastchannels","server":"http://fc.local:5523"}` → 200; stored provider has `type == "fastchannels"`, `server == "http://fc.local:5523"`, `len(lines) == 1`, `lines[0]["max_streams"] == 0`.
  - `test_new_fastchannels_provider_is_direct`: after the create, `cfg["egress"]["assignments"][pid] == "direct"`.
  - `test_existing_assignment_kept_on_update`: set assignment to an endpoint id, PUT the provider, assignment unchanged.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_fastchannels -v` → FAIL (type rejected).
- [ ] **Step 3: Implement**: add `"fastchannels"` to `PROVIDER_TYPES` (message "type must be xtream, m3u or fastchannels"); in provider normalization treat `fastchannels` like `m3u` for the default line; in `h_providers_create`'s mutate, set the direct assignment only on create.
- [ ] **Step 4: Run tests** → PASS; also `python3 -m unittest tests.test_server_config tests.test_egress` → PASS.
- [ ] **Step 5: Commit** `feat(fastchannels): provider type, default line, direct route`

### Task 2: FC client, state file and catalog

**Files:**
- Create: `app/providers/fastchannels.py`
- Modify: `app/providers/catalog.py:101-109` (`fetch`), `app/providers/__init__.py` (`test_connection`)
- Modify: `app/providers/net.py` (add `send`)
- Create: `tests/fixtures/providers/fc_channels_p1.json`, `fc_channels_p2.json`, `fc_sources.json`, `fc_preview_aetv.json` (trimmed from the live FC: A&E, Cooking Channel off, a Local Now channel, one inactive, one pending, one DASH, one bridge; two pages)
- Modify: `tests/test_providers_support.py` (FakeProvider: `do_PATCH` recording `{"method","key","body"}` in `requests`)
- Test: `tests/test_fastchannels.py`

**Interfaces:**
- Produces:
  - `net.send(method: str, url: str, provider: dict, json_body=None, label="request", deadline=None) -> requests.Response` (no retries for writes; same redaction and `proxies_for` as `get`).
  - `fastchannels.base(provider) -> str` (server without trailing `/`).
  - `fastchannels.load_state(provider_id) -> dict` and `save_state(provider_id, state)`; file `<data>/cache/fastchannels-<id>.json`; shape `{"resolved": {fc_id: {"play_url": str, "xmltv_id": str}}, "owned": [fc_id], "in_use": [fc_id], "sync": {"at": iso, "error": str, "enabled": int, "disabled": int}}`. Atomic via `catalog.atomic_write_json`.
  - `fastchannels.list_channels(provider) -> list[dict]` (all pages).
  - `fastchannels.fetch_catalog(provider) -> {"groups": [...], "streams": [...]}`; stream dict: `stream_id` (str FC id), `name`, `group` (source display name), `logo` (absolute), `num` (FC number or ""), `tvg_id` (resolved xmltv id or ""), `station_id` (FC `gracenote_id` or ""), `url` (resolved absolute play URL or ""), `format: "hls"`, `fc_state` ("" or a short reason: "inactive", "pending review", "duplicate", "needs a bridge", "DASH", or FC's `disable_reason`).
  - `fastchannels.test_connection(provider) -> {"ok": True, "streams": n}` or raises `ProviderError`.

- [ ] **Step 1: Write failing tests** (`CatalogTests`, FakeProvider serving the fixtures):
  - `test_reads_every_page`: two pages → all fixture channels counted before filtering.
  - `test_filter`: inactive, pending, duplicate, DASH and bridge channels absent; A&E and Cooking Channel present.
  - `test_in_use_kept_with_state`: state `in_use` contains the inactive fixture's id → present with `fc_state == "inactive"`.
  - `test_groups_are_source_display_names`: A&E's `group == "A+E Networks TVE"`.
  - `test_station_and_resolved_fields`: A&E `station_id == "51529"`; with `resolved` set in state, `url == base + "/play/aenetworks_tve/aetv.m3u8"` and `tvg_id == "aenetworks_tve.aetv"`.
  - `test_refresh_keeps_catalog_on_empty_answer`: second fetch returns zero channels → `catalog.refresh` raises, old cache kept.
  - `test_connection_counts`: `providers.test_connection` → `{"ok": True, "streams": <kept count>}`; 401 → `{"ok": False, "error": ...}` mentioning that coax needs FC without a sign-in.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_fastchannels -v` → FAIL.
- [ ] **Step 3: Implement** the module and the `catalog.fetch` / `test_connection` branches. Loop pages until `page >= pages`. Source display names from `/api/sources` (`display_name`, fall back to `name`).
- [ ] **Step 4: Run tests** → PASS; `python3 -m unittest tests.test_providers_m3u tests.test_providers_catalog` → PASS.
- [ ] **Step 5: Commit** `feat(fastchannels): catalog from FC's API`

### Task 3: Play URL resolution, stream URL and guide URL

**Files:**
- Modify: `app/providers/fastchannels.py`, `app/providers/__init__.py` (`stream_url`, `xmltv_url`, `stream_format`)
- Test: `tests/test_fastchannels.py`

**Interfaces:**
- Consumes: Task 2 state helpers.
- Produces:
  - `fastchannels.resolve(provider, fc_id: str) -> {"play_url": str, "xmltv_id": str}`: GET `/preview?detect=0`, `xmltv_id = "<source_name>.<source_channel_id>"` (`channel.source_channel_id`; empty if missing), stored in `state["resolved"]`.
  - `providers.stream_url(provider, line, stream_id)` for `fastchannels`: `base + resolved play_url`; resolves on the spot if missing; raises `ProviderError` if FC can't answer.
  - `providers.xmltv_url(provider)` for `fastchannels`: `base + "/epg.xml"`.
- Plan-level call (deviates from the spec's "refetch on 404 at tune"): play URLs of in-use channels are re-resolved on every reconcile (Task 4), so the tune path never has to retry. The engine already treats a 404/503 as a dead stream and fails over.

- [ ] **Step 1: Write failing tests** (`ResolveTests`):
  - `test_resolve_stores_play_url_and_xmltv_id` (fixture `fc_preview_aetv.json`).
  - `test_stream_url_uses_resolved`: no network call when resolved.
  - `test_stream_url_resolves_when_missing`: one preview request, then URL returned.
  - `test_stream_url_raises_when_fc_down`: FakeProvider 500 → `ProviderError`.
  - `test_xmltv_url`: `http://fc/epg.xml`.
  - `test_stream_format_is_hls`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(fastchannels): play URLs and guide URL`

### Task 4: Sync (turn channels on and off in FC)

**Files:**
- Create: `app/fcsync.py`
- Modify: `app/main.py` (create the syncer, `store.listeners.append(syncer.on_change)`, start/stop with the app), `app/server.py:384` (`on_refresh`: call `syncer.wake()` for fastchannels providers), `app/server.py:1201` (`_provider_view`: add `fc_sync` from state)
- Test: `tests/test_fcsync.py`

**Interfaces:**
- Consumes: `net.send`, `fastchannels.load_state/save_state/list_channels/resolve`.
- Produces:
  - `fcsync.desired(cfg, provider_id) -> set[str]`: FC ids of non-disabled stream refs on this provider in any channel (disabled channels included: their streams are still configured).
  - `fcsync.plan(desired: set, fc_enabled: dict[str,bool], owned: set) -> {"enable": set, "disable": set, "owned": set}`: pure.
    - desired & off → enable, add to owned;
    - desired & on & not owned → nothing (the maintainer's);
    - owned & not desired → disable (only if FC still has it on), remove from owned;
    - owned & desired & off (FC turned it off) → enable again, and log a warning naming the channel and FC's `disable_reason`.
  - `fcsync.reconcile(provider, cfg) -> dict` (the `sync` record): list FC channels, `plan`, PATCH each change, re-resolve every desired id, write `in_use = desired`, save state. Never raises; errors go in `sync["error"]`.
  - `class FcSync(store, debounce=5)`: `on_change(old_cfg, new_cfg)`, `wake()`, `start()`, `stop()`; one thread, reconciles every `fastchannels` provider that is switched on, on change and every 6 hours.

- [ ] **Step 1: Write failing tests**:
  - `PlanTests` (pure): each of the four rules above, plus `test_hand_enabled_never_disabled` (desired then not desired, never owned → no disable).
  - `ReconcileTests` (FakeProvider): `test_patches_and_records_owned` (PATCH body `{"is_enabled": true}` for Cooking Channel; owned contains it); `test_fc_down_records_error` (500 on list → `sync["error"]` set, state `owned` unchanged, no exception); `test_in_use_written`.
  - `SyncerTests`: `test_save_never_waits_on_fc`: `store.update` with FC hanging (FakeProvider sleeping handler) returns in under 1 s.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_fcsync -v` → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(fastchannels): turn FC channels on and off as coax uses them`

### Task 5: Auto-match and new channels put FC first

**Files:**
- Modify: `app/backups.py:159-200` (`suggest`), `app/server.py:582` (`channel_fields_from_stream`), `app/server.py:2770-2782` (`h_channels_apply` add_streams)
- Test: `tests/test_fastchannels.py` (`OrderTests`), existing `tests/test_backup_groups.py` stays green

**Interfaces:**
- Consumes: catalog stream `station_id` (Task 2).
- Produces:
  - `suggest()`: a catalog stream whose `station_id` equals the channel's `guide.station_id` (non-empty) is suggested with reason `"same Gracenote station"`, `sure=True`, score `SCORE_CALL_SIGN` (add the branch to `_score`). Existing name/tvg rules unchanged.
  - `fc_first(streams: list, provider_types: dict[str,str]) -> list` in `app/backups.py`: stable reorder that moves refs on `fastchannels` providers ahead of the first non-FC ref only when they are being added (used by apply, not by hand reorders).
  - `channel_fields_from_stream`: when the stream has `station_id`, guide is `{"mode":"gracenote","station_id": station_id, "xmltv_id": "", "xmltv_provider": ""}`.

- [ ] **Step 1: Write failing tests**: `test_station_match_suggested`; `test_apply_inserts_fc_ahead_of_iptv` (channel `[iptv]`, add `[fc]` → `[fc, iptv]`); `test_apply_appends_iptv_after_fc` (channel `[fc]`, add `[iptv]` → `[fc, iptv]`); `test_hand_order_kept` (PUT streams `[iptv, fc]` via the streams endpoint `order` mode → saved as given); `test_new_channel_from_fc_gets_station`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** this file plus `tests.test_backup_groups tests.test_server_api` → PASS.
- [ ] **Step 5: Commit** `feat(fastchannels): Auto-match pairs by Gracenote station, FC first`

### Task 6: Smart Standby keeps FC first

**Files:**
- Modify: `app/feedhealth.py` (`_fix_order` around line 350, `_try_promote` line 248, the block note text)
- Test: `tests/test_feedhealth.py` (new class `FcFirstTests`)

**Interfaces:**
- Produces: `FeedHealth._fc_main(cfg, ch) -> tuple | None`: the key of the channel's first non-disabled stream if its provider's type is `fastchannels`.

- [ ] **Step 1: Write failing tests**:
  - `test_blocked_fc_main_keeps_order`: channel `[fc, iptv]`, block fc (`dead` 3 times) → saved order still `[fc, iptv]`; `is_blocked` true; bell note text contains "is paused until" and "the backup plays meanwhile", and not "is now the main stream".
  - `test_no_promotion_over_fc_main`: pending switch fc→iptv, iptv proven → order unchanged.
  - `test_iptv_main_unchanged_behavior`: channel `[iptv1, iptv2]` behaves exactly as before (existing assertions).
  - `test_fc_first_after_block_expires`: after `blocked_until`, the hub candidate order (`Hub._candidates` plus blocked skip) starts with fc.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_feedhealth -v` → FAIL. **Step 3: Implement.** Note text: `"%s had trouble and is paused until %s; the backup plays meanwhile. coax goes back to it after that."` **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(fastchannels): Smart Standby never moves an FC main stream down`

### Task 7: UI and README

**Files:**
- Modify: `app/web/pages/providers.js` (type segment, field, card badge, sync line), `app/web/pages/channels.js` (stream row warning from `fc_state`), `app/server.py` catalog/stream views pass `fc_state` through, `README.md` (FastChannels section incl. migration steps)
- Test: `tests/test_ui_pages.py` (jsdom pattern already used there)

**Interfaces:**
- Consumes: `_provider_view(...)["fc_sync"] = {"at","error","enabled","disabled","owned"}`; stream `fc_state`.

- [ ] **Step 1: Write failing UI tests**: providers dialog shows a third segment `data-type="fastchannels"` labeled "FastChannels" with one URL field (`#fServer`, placeholder `http://host:5523`) and no lines editor; card badge "FastChannels"; card shows `fc_sync.error` as a warning line and "N channels turned on in FastChannels" otherwise; a stream with `fc_state` shows a warning pill with that text.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_ui_pages -v` → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Render check** per AGENTS.md "Layout checks": real server with scratch data (one FC provider pointed at a FakeProvider), Providers page and dialog, Channels stream editor, at phone and desktop width; read the screenshots.
- [ ] **Step 6: README**: a FastChannels section in plain English: what it is for (unlimited TVE/FAST streams first, IPTV as backup), adding the provider, that coax turns channels on in FastChannels by itself and never turns off ones you turned on, the direct route, and the migration steps (add, pick, review Auto-match, push, then remove FastChannels' own source from Channels DVR).
- [ ] **Step 7: Commit** UI and README as two commits.

### Task 8: Full suite and live check

- [ ] **Step 1:** `python3 -m unittest discover -s tests` → all pass (report the count).
- [ ] **Step 2:** Build a scratch image (`scripts/build-image.sh fastchannels-test`) and run it as a throwaway container with a copy of production config, never the production container. Add the FC provider at `http://192.168.1.60:5523`; check: catalog count matches the filter (about 578 today), adding A&E turns nothing on (already on by hand) and adding Cooking Channel turns it on in FC; removing Cooking Channel turns it off; A&E and one Local Now channel play from an idle tune; an FC stream with an IPTV backup fails over when FC answers 503; guide shows for the Local Now channel after FC's next scrape. Ask before any IPTV test stream if someone may be watching.
- [ ] **Step 3:** Report exactly what was and was not tested.
