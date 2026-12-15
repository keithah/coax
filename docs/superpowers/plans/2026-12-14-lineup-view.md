# Lineup View Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Channels page show the lineup Channels DVR has, with provider order per channel, bulk "use provider first", and a desktop grid.

**Architecture:** A new pure module `app/lineupview.py` builds the view from the playlist functions in `app/guide/output.py` plus a read of Channels DVR's `/devices`; two new routes serve it and apply reviewed stream orders. The page joins it with `/api/channels` by channel id; new rendering lives in pure functions so it can be tested in Node.

**Tech Stack:** Python stdlib server, vanilla ES modules, `unittest` (Node for UI functions).

**Spec:** `docs/superpowers/specs/2026-12-14-lineup-view-design.md` (read it first).

## Global Constraints

- Reordering streams saves the order and never switches a playing stream.
- Auto-match suggestions are held until Save or Discard; nothing applies them.
- No change to tuning, failover, Smart Standby, Auto-match rules, numbering or any output.
- Nothing in Channels DVR is written by this page except through the existing sync.
- No provider is special in code. No new settings. No new dependencies.
- Station matching only: names are never used to match in *Use <provider> first*; only picked groups of switched-on providers.
- Works at phone width. The grid appears only above 900 px. Lists update in place.
- American English, no em dashes. Test data uses made-up channels and providers.
- Commits end with the Co-Authored-By line the session gives.

## Review Focus

1. Channels DVR slow, down or unset: the page still loads, says "not checked", and marks no row as different. (Task 1)
2. A lineup whose DVR source ignores playlist numbers, or a channel with no number: no false "number differs". (Task 1)
3. A preview applied after another device changed the channel, or deleted it: that channel is refused, the rest apply. (Task 2)
4. A channel in two lineups: two rows, one selection, counted once by bulk actions. (Task 3)
5. A stream that is disabled on the channel: stays disabled and is never moved to first by *Use <provider> first*. (Tasks 2, 4)

---

### Task 1: Lineup view read

**Files:**
- Create: `app/lineupview.py`, `tests/test_lineupview.py`
- Modify: `app/channels_dvr.py` (add `devices`), `app/server.py` (route `GET /api/lineupview`, handler `h_lineup_view`)

**Interfaces:**
- Consumes: `output.numbered(cfg, lineup_id)`, `output.tvg_id(ch)`, `output.sends_station(lineup, ch)`, `output.is_game(ch)`, `output.source_only`, `output.listed`, `output.off_providers`, `channels_dvr.device_id(lineup_id)`, `App.with_provider_numbers(cfg)` for lineups sorted by provider, `_picked_catalogs(cfg)`.
- Produces:
  - `channels_dvr.devices(cfg) -> list[dict]`: `GET /devices` with a 10 s timeout; raises `DvrError`.
  - `lineupview.build(cfg, catalogs, devices, numbered_cfg=None) -> dict`; `devices=None` means not checked; `numbered_cfg(cfg, lineup) -> cfg` supplies provider numbers.
  - `GET /api/lineupview` returns:

```json
{"checked": true, "checked_at": 0, "error": "",
 "lineups": [{"id": "main", "name": "", "added": true, "number_note": ""}],
 "rows": [{"key": "main:coax-12", "lineup": "main", "channel": 12, "game": false,
           "number": "40", "name": "", "station": "", "diff": []}],
 "extra": [{"lineup": "main", "id": "", "number": "", "name": ""}],
 "not_sent": {"7": "event"},
 "others": [{"source": "", "number": "", "name": "", "station": ""}],
 "matches": {"12": {"p2": [{"stream_id": "", "name": ""}]}}}
```

`diff` holds `"missing"`, or any of `"number"`, `"name"`, `"station"`. `channel` is null for a game. `not_sent` values: `event`, `off`, `providers_off`, `no_lineup`, `lineups_off` (first that applies, in that order). `number_note` is `""`, `"start number"`, the TV lineup's name (only when its numbers can be read; an unreadable TV lineup gets `""` even when it also has a start number, because a TV lineup takes precedence and then sends coax's own numbers), or `"DVR numbers"` when the DVR source ignores playlist numbers. An `extra` from a split part the lineup no longer serves carries `"retired": "hls"` or `"ts"`; the page reports those apart and offers no Sync for them alone, because Sync reloads only the parts the lineup serves now and can never remove them. `matches` lists, per channel with a station id, only providers the channel has no stream from, in catalog order.

- [ ] **Step 1: Write failing tests** in `tests/test_lineupview.py`, building `cfg` dicts directly:
  - `test_rows_match_the_playlist`: the `channel-id` and `channel-number` values parsed from `output.m3u(cfg, "main")` equal the rows' ids and numbers, in order, with one source-only channel, one disabled channel and one game channel (patch `app.sports.channels.channels`) in the config.
  - `test_not_sent_reasons`: one channel per reason, each asserted.
  - `test_dvr_differences`: devices with one matching entry, one with another `GuideNumber`, one with another `Station`, one absent, one extra, and one non-`M3U-coax*` device; assert `diff`, `extra`, `others`.
  - `test_not_checked`: `devices=None` gives `checked is False` and every `diff == []`.
  - `test_lineup_not_added`: no device for the lineup gives `added is False`, `diff == []`.
  - `test_numbers_not_compared`: `lineup["dvr"]["numbering"] == "ignore"`, and an empty coax number, give no `"number"` diff.
  - `test_station_matches`: a stream in a picked group with the channel's `station_id` matches; same name without the station, an unpicked group, and a switched-off provider do not.
- [ ] **Step 2:** `python3 -m unittest tests.test_lineupview -v`. Expected: import error for `app.lineupview`.
- [ ] **Step 3:** Implement `devices` and `build`.
- [ ] **Step 4:** Add the route. The handler reads devices only when `channels_dvr.enabled` and `url` are set, keeps the answer 30 s, and turns `DvrError` into `checked: false` with `error`. Add `test_route_survives_a_dead_dvr` (URL pointing at a closed port): status 200, `checked` false, rows present.
- [ ] **Step 5:** Run the module's tests; expected PASS.
- [ ] **Step 6:** Commit `feat: read the lineup as Channels DVR has it`.

### Task 2: Apply reviewed stream orders

**Files:**
- Modify: `app/server.py` (route `POST /api/channels/stream-orders`, handler `h_channels_stream_orders`), `app/web/api.js`
- Test: `tests/test_lineupview.py`

**Interfaces:**
- Produces: body `{"items": [{"id": int, "was": [ref], "streams": [ref]}]}` with `ref = {"provider", "stream_id"}`; returns `{"updated": [ids], "stale": [ids]}`. In `api.js`: `lineupView()`, `streamOrders(items)`.

Rules: an item is stale when the channel is gone or its current refs, in order (disabled flags included), differ from `was`. `streams` must contain every current ref exactly once; an existing ref keeps its stored dict (so `disabled` survives); a new ref must be in that provider's catalog and not in an event group, else that item alone is stale. All accepted items are saved in one `store.update`; a save where nothing applies writes nothing.

- [ ] **Step 1: Failing tests:** `test_orders_apply`, `test_stale_and_deleted_channels_are_refused_the_rest_apply`, `test_disabled_flag_survives`, `test_dropping_a_stream_is_refused` (200 with the channel in `stale`, the rest applied), `test_unknown_new_stream_is_refused` (200 with the channel in `stale`, config unchanged for it), `test_hub_is_not_told_to_switch` (a fake hub records no call). Only malformed requests (not a list, a bad ref shape) are HTTP 400.
- [ ] **Step 2:** Run; expected FAIL (404).
- [ ] **Step 3:** Implement the handler and the two `api.js` calls.
- [ ] **Step 4:** Run; expected PASS.
- [ ] **Step 5:** Commit `feat: apply reviewed stream orders`.

### Task 3: The list is the lineup

**Files:**
- Create: `app/web/pages/lineupview.js`, `tests/test_lineupview_page.py`
- Modify: `app/web/pages/channels.js`, `app/web/app.css`

**Interfaces:**
- Consumes: Task 1 payload; `api.lineupView()`.
- Produces in `lineupview.js` (no DOM access, no imports beyond `ui.js`):
  - `tabRows(tab, view, channels, lineupId) -> [{key, channel, row, reason}]`, `tab` one of `dvr`, `events`, `off`, `others`.
  - `tabCounts(view, channels) -> {dvr, events, off, others}`
  - `pillsHtml(channel, providers) -> string`: one pill per stream in order, first marked, disabled and vanished ones marked.
  - `rowBadge(entry, pending) -> string`: the first of DVR differs, guide doubt, stream vanished, no backup, to review.

Behavior (spec "Views of the same page", "A row", "Accuracy"):
- Tabs `In Channels DVR` (default), `Event sources`, `Off / not sent`, `Other tuners`. Existing filters, search and group apply to all but `Other tuners`.
- Sort menu gains **DVR number**, the new default, in the view's order; drag and keyboard reorder only in *Coax order*.
- Row `data-id` stays the channel id; game rows have `data-game` and no checkbox. Selection is by channel id.
- Number input is read-only when the row's lineup has `number_note`, showing the DVR number and the note.
- Header line: last check time, or "Not checked against Channels DVR" with the error; a lineup with `added: false` says so. Differences show a **Sync** button calling the existing `lineupDvrSync`.
- A row click (not on a control) opens the side panel: `openModal` with a `side` class (full screen below 600 px) listing the streams with drag, disable, remove, *Play first*, and buttons opening the existing guide, edit, lineups and backups dialogs. The checkbox selects; Shift ranges stay.
- **+ Add channels** replaces *Show catalog*: the same catalog card, shown as a panel over the list.
- The view reloads wherever the channel list reloads or changes (add, delete, enable, lineup change, save).

- [ ] **Step 1: Failing Node tests** in the style of `tests/test_guide_page.py` (`plain()` the modules, run with `node -`):
  - `test_dvr_tab_keeps_view_order_and_games`
  - `test_channel_in_two_lineups_is_two_rows_one_id` and `tabCounts(...).dvr == 2`
  - `test_event_and_off_tabs_split_by_reason`
  - `test_first_pill_is_marked_and_disabled_stream_shown`
  - `test_badge_priority`
- [ ] **Step 2:** `python3 -m unittest tests.test_lineupview_page -v`; expected FAIL.
- [ ] **Step 3:** Write `lineupview.js`.
- [ ] **Step 4:** Run; expected PASS.
- [ ] **Step 5:** Wire it into `channels.js` per the behavior list; a failed `lineupView()` leaves a toast and the Coax-order list.
- [ ] **Step 6:** `python3 -m unittest discover -s tests` passes. Start the real server with scratch data (AGENTS.md "Layout checks"), screenshot at 390 px and 1300 px, read the screenshots, fix overlaps.
- [ ] **Step 7:** Commit `feat: Channels page lists the lineup Channels DVR has`.

### Task 4: Use provider first, and the grid

**Files:**
- Modify: `app/web/pages/lineupview.js`, `app/web/pages/channels.js`, `app/web/app.css`
- Test: `tests/test_lineupview_page.py`

**Interfaces:**
- Consumes: `view.matches`, `api.streamOrders(items)`.
- Produces:
  - `planUseFirst(providerId, channels, matches) -> {changes: [{id, name, was, streams, from, to, choices}], skipped: [{id, name}]}`. A channel whose enabled stream from the provider is already first appears in neither list. A disabled stream from the provider is not moved; if the provider has no other enabled stream and no station match, the channel is skipped.
  - `gridRowHtml(entry, providers, matches) -> string`

Behavior:
- Selection bar gains **Use provider first ▾** (switched-on providers) and **Auto-match**.
- Preview dialog: one checkbox per change (old first stream, new first), a picker when `choices` has more than one, the skipped names with **Run Auto-match on these**, and **Apply**. Nothing is sent before Apply. Stale ids are reported and the list reloads.
- A **List / Grid** toggle, hidden at 900 px and below (the list shows there whatever was last chosen). Grid columns are switched-on providers; a filled cell saves "first" at once; **+** adds the station match first; the column header runs the same preview.

- [ ] **Step 1: Failing Node tests:** `test_existing_stream_moves_first`, `test_station_match_is_added_first`, `test_no_match_is_skipped`, `test_already_first_is_left_out`, `test_disabled_stream_is_not_moved`, `test_grid_cell_states` (filled, +, dash).
- [ ] **Step 2:** Run; expected FAIL.
- [ ] **Step 3:** Implement the two functions.
- [ ] **Step 4:** Run; expected PASS.
- [ ] **Step 5:** Wire the menu, preview, grid and toggle.
- [ ] **Step 6:** Full suite, then screenshots at 390 px and 1300 px of the preview and grid.
- [ ] **Step 7:** Commit `feat: use a provider first on many channels, grid view`.

### Task 5: Docs

**Files:** Modify `README.md` (Channels section, verify the whole section against the code), `AGENTS.md` (layout: the new files and routes).

- [ ] **Step 1:** Update both; no version wording in the README; made-up channel names.
- [ ] **Step 2:** Commit `docs: the Channels page`.
