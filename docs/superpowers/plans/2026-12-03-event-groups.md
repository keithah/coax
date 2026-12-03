# Event Groups Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a provider group be tagged as an event group (slots or teams) so its channels are XMLTV channels
with coax-written airings and appear in the lineup M3U only when they have an event today or one airing now.

**Architecture:** One helper in `app/guide/events.py` decides whether a channel is an event channel and whether it
is visible now; the M3U writer, the XMLTV writer, the DVR syncer and Auto-match all call it, so they never
disagree. Hiding is computed at output time, never written to config. Team channels get their games from a
schedule source (`app/guide/schedule.py`: ESPN scoreboards, optional TheSportsDB).

**Tech Stack:** Python 3.13 stdlib + `requests` (no new dependencies: `requirements.txt` is hash-pinned),
`unittest`, vanilla JS web UI with no build step.

**Spec:** `docs/superpowers/specs/2026-12-03-event-groups-design.md`

## Global Constraints

- Read `CLAUDE.md` and `AGENTS.md` first. Project rules apply: no em dashes, American English, concise.
- One change per commit; run `python -m unittest discover tests` before each commit (about a minute).
- Config is changed only through `ConfigStore.update(mutate)`; validation ignores unknown fields.
- Every channel is Gracenote or XMLTV. There is no third guide mode.
- Hiding never edits config. The only config edit is the guide mode change when the user tags a group.
- A non-event channel is never hidden and its M3U line never changes.
- Default slot zone `America/New_York`. Slot zone choices: `America/New_York`, `America/Chicago`,
  `America/Denver`, `America/Los_Angeles`, `Europe/London`, `Europe/Berlin`, `UTC`.
- Event end: start + `LEAGUES[league][2]` hours, else `GENERIC_HOURS` (3.0); a matched game's own stop wins.
- Sync tick: every 300 s. It reads cached catalogs and cached lineup XMLTV files only; it never downloads
  provider XMLTV.
- `thesportsdb_key` is a config value typed in Settings, stored in config.json, masked in the UI and logs.
- UI works at phone width; render-check every changed dialog at phone and desktop size (AGENTS.md "Layout
  checks").
- Never print credentials, stream URLs or provider hosts in logs or test output.

## Review Focus

1. **Provider renames or drops a tagged group.** The tag key no longer matches; those channels become ordinary
   channels again (visible, XMLTV mode kept) and nothing crashes. Test in Task 2.
2. **Lineup sorted by provider number or A to Z with a start number.** Hidden slots still keep every other
   slot's number in all three sort modes. Test in Task 6.
3. **A bare time on a DST change day** (`2am` on the fall-back Sunday). It resolves to one instant (fold 0) and
   never raises. Test in Task 4.
4. **Catalog missing for a provider** (fresh install, failed first refresh). Event channels on it are hidden for
   slots (no name) and shown for teams (name is the channel's own); no exception escapes `m3u`. Test in Task 6
   (slots) and Task 13 (teams).
5. **Two lineups share an event channel.** Both M3Us agree on visibility and the events-only XMLTV rebuild
   rewrites both files. Test in Task 8.

---

## Stage 1: slot groups

### Task 1: Config keys

**Files:**
- Modify: `app/config.py` (`default_config`, `default_provider`, `fill_defaults`, `validate`, `mask`, `unmask`)
- Test: `tests/test_server_config.py`

**Interfaces:**
- Produces: `provider["event_groups"]: dict[str, dict]` where each value is
  `{"kind": "slots", "zone": str}` or `{"kind": "teams", "league": str}`; `cfg["thesportsdb_key"]: str`;
  `config.SLOT_ZONES: tuple[str, ...]` (the seven zones above, default first);
  `config.normalize_event_groups(value) -> dict` (drops malformed entries, fills `kind` "slots" and the default
  zone, replaces an unknown zone with the default and logs it; teams without `league` are dropped).

- [ ] **Step 1: Write failing tests** in a new `EventGroupsConfigTest` class:
  `test_defaults` (`default_provider()["event_groups"] == {}`, `default_config()["thesportsdb_key"] == ""`),
  `test_normalize_fills_kind_and_zone` (`{"A": {}}` -> `{"A": {"kind": "slots", "zone": "America/New_York"}}`),
  `test_normalize_bad_zone_falls_back` (`{"A": {"zone": "Mars/Base"}}` -> default zone),
  `test_normalize_teams_without_league_dropped`, `test_fill_defaults_runs_normalize`,
  `test_mask_hides_thesportsdb_key` (`mask(cfg)["thesportsdb_key"] == MASK`; empty stays empty),
  `test_unmask_keeps_stored_key` (a save carrying MASK keeps the stored key).
- [ ] **Step 2: Run** `python -m unittest tests.test_server_config -v`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** the keys and `normalize_event_groups`; `fill_defaults` calls it per provider;
  `validate` only requires `event_groups` to be a dict and `thesportsdb_key` a string (normalization already ran);
  `mask` and `unmask` treat `thesportsdb_key` like the Jellyfin API key.
- [ ] **Step 4: Run** the same command. Expected: PASS, and the full suite still passes.
- [ ] **Step 5: Commit** `Config: event groups and TheSportsDB key`.

### Task 2: Which channels are event channels

**Files:**
- Modify: `app/guide/events.py` (new section "Event groups")
- Test: `tests/test_event_groups.py` (new; copy the `setUpModule` patching pattern from
  `tests/test_guide_events.py` so no test reaches the network or `/data`)

**Interfaces:**
- Consumes: Task 1 config keys; `catalog.find_stream(provider_id, stream_id) -> dict | None` (has `"group"`,
  `"name"`); `output.off_providers(config)`.
- Produces:
  - `events.main_ref(config, ch) -> dict | None`: first stream ref not disabled and not on a provider switched off
    (the same rule `lineup_events` uses today; refactor `lineup_events` to call it).
  - `events.event_group(config, ch) -> dict | None`: the main stream's provider's `event_groups[group]` when that
    group is tagged **and** selected in `provider["groups"]`, else None. Returned dict is the normalized tag plus
    `"provider"` and `"stream_id"`.

- [ ] **Step 1: Write failing tests**: `test_untagged_group_is_none`, `test_tagged_slot_group`
  (returns kind "slots" and the zone), `test_tag_on_unselected_group_is_none`,
  `test_main_stream_decides` (second stream in a tagged group, first not: None),
  `test_disabled_first_stream_skipped`, `test_group_renamed_by_provider_is_none` (Review Focus 1: catalog group
  no longer equals the tag key: None, no exception), `test_no_catalog_is_none`.
- [ ] **Step 2: Run** `python -m unittest tests.test_event_groups -v`. Expected: FAIL (no attribute).
- [ ] **Step 3: Implement** `main_ref` and `event_group`; `lineup_events` uses `main_ref`.
- [ ] **Step 4: Run** the new tests and `tests.test_guide_events`. Expected: PASS.
- [ ] **Step 5: Commit** `Events: event group lookup for a channel`.

### Task 3: Groups API and the XMLTV mode switch

**Files:**
- Modify: `app/server.py` (`h_provider_groups`, `h_provider_groups_save`, `channel_fields_from_stream` and its
  callers at the `new_channel` sites), `app/web/api.js` (`setGroups`)
- Test: `tests/test_server_api.py`

**Interfaces:**
- Consumes: `events.event_group`, `config.one_guide`.
- Produces:
  - `GET /api/providers/<id>/groups`: each group gains `"event": null | {"kind", "zone"?, "league"?}`.
  - `PUT /api/providers/<id>/groups` body `{"groups": [...], "event_groups": {...}}`. Query `?dry_run=1`
    returns `{"switch_to_xmltv": n}` (channels that would lose a station) and saves nothing.
    A real save stores both keys and, inside the same `store.update`, sets every channel whose
    `event_group` is now non-None to `guide.mode = "xmltv"` and runs `one_guide` (station dropped).
    A channel whose group is untagged is not changed. Response adds `"switched_to_xmltv": n`.
  - `channel_fields_from_stream(provider_id, stream, event=False)`: with `event=True` the guide is
    `{"mode": "xmltv", "station_id": "", "xmltv_id": tvg_id, ...}`. Callers pass
    `event=bool(provider.get("event_groups", {}).get(stream.get("group")))`.
  - `api.setGroups(id, groups, eventGroups, {dryRun})`.

- [ ] **Step 1: Write failing tests**: `test_get_groups_reports_event_tag`,
  `test_save_stores_event_groups`, `test_dry_run_counts_and_saves_nothing` (two channels with stations in the
  group: `switch_to_xmltv == 2`, config unchanged), `test_save_switches_channels_to_xmltv`
  (mode "xmltv", `station_id == ""`), `test_untag_changes_no_channel`,
  `test_auto_add_from_event_group_starts_xmltv`.
- [ ] **Step 2: Run** `python -m unittest tests.test_server_api -v`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** as specified. Log one line per save: provider id, tagged count, switched count.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `Groups API: event groups, channels switch to XMLTV`.

### Task 4: Reading slot names with a group zone

**Files:**
- Modify: `app/guide/events.py` (`parse`, `_undated`, `_when`)
- Test: `tests/test_guide_events.py` (new class `GroupZoneParseTests`)

**Interfaces:**
- Consumes: nothing new.
- Produces: `events.parse(name, zone, now, group_zone=None, day=None)`.
  - `group_zone` (a `ZoneInfo`) is given only for slot event groups. Without it, behavior is unchanged
    (every existing test passes untouched).
  - With it: a bare time (`10:30am Snowball Derby Five Flags`) returns kind `"event"` with `start` at that time
    on `day` (a `datetime.date`, default `now`'s date in `group_zone`) in `group_zone`; a date and time with no
    zone is read in `group_zone`; a name's own zone wins; a `start: ... stop:` window yields kind `"event"` with
    the window's start in `group_zone` (stop ignored); a slot name that is not idle and carries no time returns
    kind `"untimed"` with `label`, `slot`, `league`, `event` (the rest of the name), `notes`.
  - `key` for these events uses the existing `_identity`.

- [ ] **Step 1: Write failing tests** (names from the real provider):
  `test_bare_time_is_day_in_group_zone` (`"LIVE EVENT 01 - 10:30am Snowball Derby Five Flags"`, day
  2026-12-03, NY: start `2026-12-03 10:30 America/New_York`, event `"Snowball Derby Five Flags"`),
  `test_bare_time_pacific_zone`, `test_date_without_zone_uses_group_zone`, `test_own_zone_wins`
  (`... @ 3 Dec 06:00 PM PT` with NY group: 6 pm Pacific), `test_window_start_read`,
  `test_untimed_slot` (`"NFL Game Pass 03: MNF Field Pass with The Pat McAfee Show"` -> kind "untimed",
  label "NFL Game Pass", slot "03"), `test_idle_still_idle` (`"LIVE EVENT 07 - NO EVENT"`),
  `test_dst_fall_back_bare_time` (Review Focus 3: `"LIVE EVENT 01 - 1:30am X"` on 2026-11-01 NY gives fold 0,
  no exception), `test_no_group_zone_unchanged` (the Snowball name without `group_zone` returns None as today).
- [ ] **Step 2: Run** `python -m unittest tests.test_guide_events -v`. Expected: new tests FAIL, old ones PASS.
- [ ] **Step 3: Implement**. Thread `group_zone` and `day` through; do not change any path taken when
  `group_zone` is None.
- [ ] **Step 4: Run** the tests. Expected: all PASS.
- [ ] **Step 5: Commit** `Events: read slot names in an event group's zone`.

### Task 5: First-seen day per slot name

**Files:**
- Modify: `app/guide/events.py`, `app/server.py` (`App.on_refresh`)
- Test: `tests/test_event_groups.py`

**Interfaces:**
- Produces:
  - `events.seen_day(provider_id, stream_id, name, zone) -> datetime.date`: the day (in `zone`) this exact name
    was first recorded for this stream; records today when unseen. Stored in `cache/event-names.json` as
    `{"<provider>/<stream_id>": {"name": str, "day": "YYYY-MM-DD"}}`, written atomically, one entry per stream
    (a new name replaces the old entry).
  - `events.record_names(config, provider_id)`: called from `App.on_refresh` after a catalog refresh; records
    every stream in that provider's tagged slot groups (so the first-seen day is the refresh that brought it).
  - Task 6 passes `day=seen_day(...)` to `parse` for slot channels.

- [ ] **Step 1: Write failing tests**: `test_new_name_records_today`,
  `test_same_name_keeps_old_day` (record on 12-02, ask on 12-03: 12-02), `test_changed_name_gets_new_day`,
  `test_record_names_only_tagged_slot_groups`, `test_corrupt_file_starts_fresh` (logs, no exception).
- [ ] **Step 2: Run** `python -m unittest tests.test_event_groups -v`. Expected: FAIL.
- [ ] **Step 3: Implement**. Cache path via `guide.cache_dir()`. Guard file access with a module lock.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `Events: remember the day each slot name first appeared`.

### Task 6: Shown or hidden in the M3U

**Files:**
- Modify: `app/guide/events.py`, `app/guide/output.py` (`m3u`)
- Test: `tests/test_event_groups.py`

**Interfaces:**
- Consumes: `event_group`, `main_ref`, `parse(..., group_zone, day)`, `seen_day`.
- Produces:
  - `events.slot_state(config, ch, now=None) -> dict | None`: None for a non-event channel; else
    `{"visible": bool, "label": str, "parsed": dict | None, "end": datetime | None}`. Rules (spec table):
    idle no; ended no; starts today in coax's zone (`_zone(config)`) or airing now yes; later day no; untimed yes;
    name the parser rejects yes; no catalog name no.
  - `events.visible(config, ch, now=None) -> bool`: True for non-event channels, else `slot_state["visible"]`.
    Task 13 extends it for teams.
  - `output.m3u` skips channels where `visible` is False **after** counting their `position`, so numbers stay
    stable. For a slot channel the `#EXTINF` title and `tvg-name` are `"<label> <slot>"` (e.g.
    `"NFL Game Pass 01"`, `"LIVE EVENT 03"`); when there is no label, the channel name.

- [ ] **Step 1: Write failing tests** with `events.clock` frozen at 2026-12-03 12:00 NY:
  `test_idle_hidden`, `test_event_today_shown`, `test_ended_hidden` (8am NFL: ends 11:30am, hidden at noon),
  `test_airing_past_midnight_shown` (11pm yesterday PPV at 1am), `test_tomorrow_hidden`, `test_untimed_shown`,
  `test_unreadable_name_shown`, `test_stale_name_hidden` (same "8pm UFC" name first seen 12-02: hidden on
  12-03), `test_regular_channel_never_hidden`, `test_m3u_name_is_slot_label`,
  `test_numbers_stable_with_hidden_neighbors` (start number 8300, slots 1..4, slot 2 hidden: slots 3 and 4 keep
  8302 and 8303) for each of manual, provider and alpha sort (Review Focus 2),
  `test_missing_catalog_hides_slot_and_does_not_raise` (Review Focus 4).
- [ ] **Step 2: Run** `python -m unittest tests.test_event_groups -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `slot_state`, `visible`, and the `m3u` changes. Keep `m3u`'s output byte-identical
  for lineups with no event channels (existing `test_sort` and DVR tests must pass untouched).
- [ ] **Step 4: Run** the new tests and the full suite. Expected: PASS.
- [ ] **Step 5: Commit** `M3U: event slots listed only on event days`.

### Task 7: XMLTV for event channels

**Files:**
- Modify: `app/guide/xmltv.py` (`build_plan`, `_add_events`, new `refresh_events`), `app/guide/events.py`
  (`lineup_events`, `entries`, `fingerprint`)
- Test: `tests/test_guide_xmltv.py`, `tests/test_event_groups.py`

**Interfaces:**
- Consumes: `slot_state`.
- Produces:
  - `build_plan` skips event channels (their provider XMLTV programs are never requested).
  - `lineup_events` includes every slot channel in the lineup regardless of `covered` and of visibility, and
    parses it with `group_zone` and `day`. Untagged channels follow today's rules.
  - `entries`: an untimed slot gets one program titled with its `event` text from the rebuild hour for 3 h, then
    *No event scheduled* to `FILLER_HOURS`. The `<display-name>` of a slot channel is its slot label.
  - `fingerprint` includes `slot_state["visible"]` per channel, so a visibility change triggers a guide refresh.
  - `xmltv.refresh_events(config) -> dict`: for each lineup with an existing file at `guide_path(lineup_id)`,
    stream-parse it (`ET.iterparse`), drop `<channel>` and `<programme>` elements of that lineup's event channels
    (`coax-<id>`), append fresh `events.entries(...)`, write atomically under `_refresh_lock`. Lineups without a
    file are skipped. No network except what `events.Guide` already does. Returns
    `{"lineups": {id: {"ok": bool, "programmes": n}}}`.

- [ ] **Step 1: Write failing tests**: `test_build_plan_skips_event_channels`,
  `test_provider_programs_not_written_for_slot` (fixture `provider1.xml` has programs for the slot's tvg-id;
  output has only coax's airing), `test_hidden_slot_still_in_xmltv`, `test_untimed_filler`,
  `test_refresh_events_replaces_only_event_elements` (non-event channel programs byte-identical before and after),
  `test_refresh_events_without_file_skips`.
- [ ] **Step 2: Run** `python -m unittest tests.test_guide_xmltv tests.test_event_groups -v`. Expected: FAIL.
- [ ] **Step 3: Implement**.
- [ ] **Step 4: Run** the tests and full suite. Expected: PASS.
- [ ] **Step 5: Commit** `XMLTV: event channels take coax's airing; events-only rebuild`.

### Task 8: Syncer tick

**Files:**
- Modify: `app/channels_dvr.py` (`_snapshot`, `Syncer.__init__`, `Syncer._run`, `Syncer._sync`)
- Test: `tests/test_dvr.py`

**Interfaces:**
- Consumes: `events.visible`, `events.fingerprint`, `xmltv.refresh_events`.
- Produces:
  - `TICK_SECONDS = 300`. `_run` waits with `self._wake.wait(TICK_SECONDS)`; a timeout runs `sync_all()`.
  - `Syncer(..., events_refresh=None)`; default calls `xmltv.refresh_events`.
  - `_snapshot["channels"]` counts only channels that are listed **and** `visible`.
  - In `_sync`: when the only changes are `events` and/or visible members (no settings, no `guide_fields`
    change), rebuild with `events_refresh` (once per pass, shared `rebuilt` list) instead of `xmltv_refresh`;
    otherwise behave as today. Source refresh and guide download as today.

- [ ] **Step 1: Write failing tests** (frozen `events.clock`, fake `m3u_func`/`xmltv_refresh`/`events_refresh`
  recorders like the existing tests): `test_tick_pushes_when_event_ends`, `test_tick_quiet_when_nothing_changed`
  (no DVR call), `test_visibility_change_uses_events_refresh_not_full`,
  `test_guide_field_change_still_full_refresh`, `test_two_lineups_one_events_rebuild` (Review Focus 5: both
  lineups refreshed, `events_refresh` called once).
- [ ] **Step 2: Run** `python -m unittest tests.test_dvr -v`. Expected: FAIL.
- [ ] **Step 3: Implement**.
- [ ] **Step 4: Run** the tests and full suite. Expected: PASS.
- [ ] **Step 5: Commit** `DVR sync: five-minute tick for event channels`.

### Task 9: Auto-match and the Channels page

**Files:**
- Modify: `app/server.py` (`_automatch_compute`, the channel list API that feeds `channels.js`),
  `app/web/pages/channels.js` (guide label and `unmatched`)
- Test: `tests/test_automatch_job.py`, `tests/test_ui_pages.py`

**Interfaces:**
- Consumes: `events.event_group`.
- Produces:
  - Auto-match: an event channel gets `guide=[]`, `guide_status="event"`, `backups=[]` and is never sent to
    `gracenote.bulk_suggest` or `backups.suggest`. Hand-added backups are untouched.
  - The channel list API adds `"event": true` to event channels.
  - `channels.js`: an event channel's guide cell reads "XMLTV · event"; `unmatched(c)` is false for it.

- [ ] **Step 1: Write failing tests**: `test_automatch_skips_event_channels` (bulk_suggest and suggest receive no
  event channel; result status "event"), `test_channel_list_marks_event`, and a jsdom check in
  `test_ui_pages` that an event channel is not counted by the Unmatched filter.
- [ ] **Step 2: Run** `python -m unittest tests.test_automatch_job tests.test_ui_pages -v`. Expected: FAIL.
- [ ] **Step 3: Implement**.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `Auto-match: event channels get no station or backups`.

### Task 10: Groups dialog, slots

**Files:**
- Modify: `app/web/pages/providers.js` (`groupsModal`), `app/web/app.css`
- Test: `tests/test_ui_pages.py` (jsdom), render check per AGENTS.md "Layout checks"

**Interfaces:**
- Consumes: Task 3 API.
- Produces: each selected group row shows an Event control (Off / Slots); Slots shows a zone select with the
  seven `SLOT_ZONES` labeled Eastern, Central, Mountain, Pacific, UK, Central Europe, UTC. Save first calls
  `setGroups(..., {dryRun: true})`; when `switch_to_xmltv > 0` it confirms with
  "N channels will switch to XMLTV and lose their Gracenote station." then saves. When an event group's provider
  has `refresh_hours` > 4 (or 0), a hint under the control reads "Event names update when the provider
  refreshes; every 4 hours or less keeps slots current." Controls wrap under the name at phone width.

- [ ] **Step 1: Write failing jsdom tests**: `test_groups_dialog_sends_event_groups`,
  `test_groups_dialog_confirms_station_loss`, `test_event_control_hidden_for_unselected_group`.
- [ ] **Step 2: Run** `python -m unittest tests.test_ui_pages -v`. Expected: FAIL.
- [ ] **Step 3: Implement** with existing switch and select components.
- [ ] **Step 4: Run** the tests, then render the dialog at phone and desktop width against a real server with
  scratch data and read the screenshots. Expected: PASS, nothing overflows.
- [ ] **Step 5: Commit** `Providers: tag a group as event slots`.

### Task 11: Stage 1 docs

**Files:**
- Modify: `README.md` (Event channels: new "Event groups" subsection; "Names coax does not read" notes the
  event group exception; lineup advice: main lineup on Both, Events lineup on Both or XMLTV numbered high),
  `AGENTS.md` (Event channels, Channels DVR integration, Data), `CLAUDE.md` (section 4: per-group tag and zone are
  a deliberate exception to "no knobs"; section 8 if anything is left open)
- Test: `tests/test_readme_embeds.py` still passes

- [ ] **Step 1:** Write the docs against the code as built (verify each sentence against the code).
- [ ] **Step 2: Run** `python -m unittest discover tests`. Expected: PASS.
- [ ] **Step 3: Commit** `Docs: event groups (slots)`.

---

## Stage 2: team groups

### Task 12: Schedule sources, ESPN

**Files:**
- Create: `app/guide/schedule.py`
- Modify: `app/guide/events.py` (`Espn` reuses the shared day loader; no behavior change for existing lookups)
- Test: `tests/test_schedule.py` (new; fixture `tests/fixtures/guide/espn-scoreboards.json` extended with an
  `soccer/eng.1` day)

**Interfaces:**
- Produces:
  - Game dict: `{"id": str, "league": str, "name": str, "start": datetime (UTC), "stop": datetime | None,
    "teams": [str, str] (away, home), "home_logo": str, "place": str, "source": "espn" | "thesportsdb"}`.
  - `schedule.ESPN_LEAGUES: dict[str, str]`: scoreboard path -> readable name, built from `events.ESPN_BOARDS`
    (e.g. `"soccer/eng.1": "Premier League"`, `"football/nfl": "NFL"`, `"basketball/nba": "NBA"`).
  - `schedule.espn_games(league, day, get_json=None) -> list[dict] | None`: one scoreboard request for
    `league` and `day` (`YYYYMMDD`, Eastern), cached in `cache/espn-board-<league>-<day>.json`, refreshed at most
    hourly; returns the cached copy when ESPN fails; None when there is neither.
  - `schedule.team_games(config, league, day) -> list[dict] | None`: source dispatch (ESPN now; Task 14 adds
    TheSportsDB).

- [ ] **Step 1: Write failing tests**: `test_espn_games_parsed`, `test_cached_within_hour_no_request`,
  `test_espn_down_uses_cache`, `test_espn_down_no_cache_is_none`, `test_existing_espn_game_lookup_unchanged`.
- [ ] **Step 2: Run** `python -m unittest tests.test_schedule -v`. Expected: FAIL.
- [ ] **Step 3: Implement**.
- [ ] **Step 4: Run** the tests and `tests.test_guide_events`. Expected: PASS.
- [ ] **Step 5: Commit** `Schedule: ESPN scoreboards per league and day`.

### Task 13: Team channels

**Files:**
- Modify: `app/guide/events.py` (`visible`, `lineup_events`, `entries`, `fingerprint`), `app/guide/output.py`
  only if needed
- Test: `tests/test_event_groups.py`

**Interfaces:**
- Consumes: `schedule.team_games`, `_same_team`, `_hits`, `LEAGUES`.
- Produces:
  - `events.team_state(config, ch, now=None) -> dict | None`: None for non-team channels; else
    `{"visible": bool, "game": dict | None, "status": "game" | "none" | "unknown_team" | "source_down"}`.
    Looks up today and tomorrow (Eastern days) for the group's league, matches the channel's name (cleaned) to
    exactly one side of one game with `_hits`. Visible when a game starts today in coax's zone and has not ended,
    or is airing now; `unknown_team` and `source_down` are visible with no game.
  - `visible` covers teams. Team channels keep their own M3U name.
  - `entries` for a team channel with a game: airing titled with the league (`LEAGUES` title or the source's
    league name), sub-title `"<away> at <home>"`, desc with the venue, icon the home logo, live and new,
    categories as slot airings, `episode/` key from `_identity(league, "", day, "<away> at <home>", [])` so the
    home and away team channels share one listing. Otherwise *No game today* filler.

- [ ] **Step 1: Write failing tests**: `test_team_plays_today_shown`, `test_team_idle_hidden`,
  `test_team_game_ended_hidden`, `test_unknown_team_shown_no_guide`, `test_source_down_shown`,
  `test_home_and_away_share_episode_id`, `test_missing_catalog_team_shown` (Review Focus 4),
  `test_womens_team_not_matched_to_mens_board` (an "Arsenal Women" channel on `soccer/eng.1` is
  `unknown_team`).
- [ ] **Step 2: Run** `python -m unittest tests.test_event_groups -v`. Expected: FAIL.
- [ ] **Step 3: Implement**.
- [ ] **Step 4: Run** the tests and the full suite. Expected: PASS.
- [ ] **Step 5: Commit** `Events: team channels listed on game days`.

### Task 14: TheSportsDB source and Settings key

**Files:**
- Modify: `app/guide/schedule.py`, `app/server.py` (new `GET /api/event-leagues`), `app/web/pages/settings.js`,
  `app/web/api.js`
- Test: `tests/test_schedule.py`, `tests/test_server_api.py`

**Interfaces:**
- Produces:
  - `schedule.sportsdb_games(key, league_id, day) -> list[dict] | None`, `schedule.sportsdb_leagues(key) ->
    dict[str, str]` (league id -> name), both cached like ESPN (leagues for 7 days).
  - `team_games`: league values starting with `"tsdb:"` use TheSportsDB; an ESPN league falls back to
    TheSportsDB (by name match from `sportsdb_leagues`) when `espn_games` returns None or the team is unknown on
    ESPN, only when a key is set.
  - `GET /api/event-leagues` -> `[{"id": "soccer/eng.1", "name": "Premier League", "source": "espn"}, ...]`
    plus `{"id": "tsdb:<id>", ...}` entries when a key is set.
  - Settings: a "TheSportsDB API key" field (password input, masked), saved through `PUT /api/config`.

- [ ] **Step 1: Confirm endpoints before coding.** With TheSportsDB's public test key, read the v1 docs and call
  the league list and events-by-day endpoints once each; record the exact URLs and the fields used in
  `schedule.py`'s docstring. Do not use v2 (premium). If events-by-day needs a league name rather than an id,
  store the name in the `tsdb:` value.
- [ ] **Step 2: Write failing tests** from the recorded answers (trimmed into a fixture):
  `test_sportsdb_games_parsed`, `test_fallback_only_with_key`, `test_event_leagues_lists_tsdb_with_key`,
  `test_key_never_logged` (capture logs during a failing request; the key does not appear).
- [ ] **Step 3: Run** `python -m unittest tests.test_schedule tests.test_server_api -v`. Expected: FAIL.
- [ ] **Step 4: Implement**.
- [ ] **Step 5: Run** the tests. Expected: PASS.
- [ ] **Step 6: Commit** `Schedule: optional TheSportsDB with a Settings key`.

### Task 15: Groups dialog teams, and stage 2 docs

**Files:**
- Modify: `app/web/pages/providers.js`, `app/web/pages/settings.js` (render check), `README.md`, `AGENTS.md`
- Test: `tests/test_ui_pages.py`, render check

**Interfaces:**
- Consumes: `GET /api/event-leagues`, Task 3 API with `{"kind": "teams", "league": id}`.
- Produces: the Event control gains *Teams*, which shows a league select from `/api/event-leagues`. README:
  team groups, the league picker, ESPN as the default source (unofficial, last copy kept), the optional
  TheSportsDB key, and that an unmatched team or a source that is down shows the channel without a guide.

- [ ] **Step 1: Write failing jsdom tests**: `test_teams_kind_sends_league`, `test_teams_requires_league`.
- [ ] **Step 2: Run** `python -m unittest tests.test_ui_pages -v`. Expected: FAIL.
- [ ] **Step 3: Implement**, then render the Groups dialog and Settings at phone and desktop width and read the
  screenshots.
- [ ] **Step 4: Write the docs** against the code as built.
- [ ] **Step 5: Run** `python -m unittest discover tests`. Expected: PASS.
- [ ] **Step 6: Commit** `Providers: team event groups; docs`.
