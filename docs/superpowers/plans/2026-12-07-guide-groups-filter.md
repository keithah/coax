# Guide groups, quality and channel column Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** On the Guide page, filter rows by ticked groups (remembered in the browser), filter by quality (4K, FHD, HD,
SD) instead of the HD toggle, and drag the channel column wider.

**Architecture:** Row filtering stays on the server (`Browser.rows` in `app/guide/browse.py`), since the grid and
Airings page there. `Filters` gains `groups` (a frozenset of group keys) and `quality` (replacing `hd`); `info()` lists
the groups and qualities the bar offers. The page (`app/web/pages/guide.js`) keeps the ticked keys and the column
width in `localStorage` and sends `groups` as a JSON array in the query.

**Tech Stack:** Python 3.11+ stdlib, plain ES modules, no build step. Tests: `unittest`; page tests run the real
`guide.js` in Node (`tests/test_guide_page.py`).

**Spec:** `docs/superpowers/specs/2026-12-07-guide-groups-filter-design.md`

## Global Constraints

- Branch `feat/guide-page` (PR 9). One fix or feature per commit; commit messages in the repo's style ("Guide page: ...").
- No new dependencies, no new settings, no provider request from the page, no change to lineup M3U or XMLTV output.
- `localStorage` reads and writes inside try/catch; the page works without it. Keys: `coax.guide.groups`,
  `coax.guide.channelWidth`.
- Channel column: 160 px to 480 px, default 236 px, arrow keys move 16 px, double-click resets.
- Group keys: `c:<group>` for a coax channel's group, `p:<provider id>:<group>` for a provider stream's group.
  A row without a group (every Channels DVR row, a coax channel with an empty group) never passes a group filter.
- Quality from `backups.describe(name)["q"]`: 2 is `4k`, 0 `fhd`, 1 `hd`, 5 `sd`; anything else is unknown. Channels
  DVR's flag wins when it gives one, as `_is_hd` does: flag False is `sd`; flag True is the name's level when that is
  `4k` or `fhd`, else `hd`. So `quality in ("4k", "fhd", "hd")` always equals `row.hd`.
- Quality filter is "at least" for 4K, FHD, HD: `4k` keeps 4k; `fhd` keeps fhd and 4k; `hd` keeps every row with
  `row.hd` (unchanged meaning). `sd` keeps only sd.
- UI text: American English, no em dashes. Every page and dialog checked at phone width before shipping.
- Tests run with `.venv`-equivalent Python 3.13 and the pinned requirements:
  `python -m unittest discover tests` (all must pass; Node page tests run since `node` is installed).

## Review Focus

1. A remembered group key that no longer exists (group renamed, provider removed or switched off): dropped at load,
   never hides everything silently. Test in Task 3.
2. A coax group and a provider group with the same name ("Sports"): ticking one never brings in the other. Test in Task 1.
3. A group name with a comma, quote, colon or emoji ("PPV: 1, 2", "Sports ⚽") round-trips through the query and
   `localStorage`. Tests in Task 1 (server parse) and Task 3 (page).
4. Source set to one provider while groups of another are ticked: the picker lists only that provider's groups plus
   coax groups, and the ticked keys of the other provider stay remembered but are not sent. Test in Task 3.
5. A malformed `groups` query (not JSON, not a list, non-strings): 400 with a clear message, not a 500. Test in Task 1.

---

### Task 1: Server: group keys, `Filters.groups`, groups in `info()`

**Files:**
- Modify: `app/guide/browse.py` (`Filters`, `Browser.rows`, `Browser.info`, new `group_key`)
- Modify: `app/server.py` (`_guide_filters`, about line 2580)
- Test: `tests/test_guide_browse.py`, `tests/test_guide_api.py`

**Interfaces:**
- Produces: `group_key(row: Row) -> str` ("" when the row has no group);
  `Filters.groups: frozenset = frozenset()`;
  `info()["groups"]`: list of `{"key": str, "name": str, "provider": str, "picked": bool}` with `provider` "" for coax
  groups, coax groups first (sorted by `output._name_key`), then providers in config order, each provider's groups in
  catalog row order. Coax groups are those of coax rows; provider groups are those of every stream row (picked or not).
- Query: `groups` is a JSON array of strings; absent or `""` means no group filter.

- [ ] **Step 1: Write the failing tests** in `tests/test_guide_browse.py` (use the file's `catalog`, `stream`,
  `channel`, `dvr` helpers and `keys(**filters)`):
  - `test_groups_filter_keeps_only_ticked_groups`: provider p1 picked groups `["Sports", "News"]`, streams
    `s:p1/1` in Sports and `s:p1/2` in News; coax channel 7 in group "Sports"; a Channels DVR row `d:A/1`.
    `keys(groups=frozenset({"p:p1:Sports"}))` == `["s:p1/1"]`; `keys(groups=frozenset({"c:Sports"}))` == `["c:7"]`;
    both keys give `["c:7", "s:p1/1"]`.
  - `test_groups_filter_with_unknown_key_keeps_nothing`: `keys(groups=frozenset({"p:p9:Nope"}))` == `[]`.
  - `test_info_lists_groups`: with the config above plus an unpicked group "Kids" in p1's catalog,
    `info()["groups"]` == `[{"key": "c:Sports", "name": "Sports", "provider": "", "picked": True},
    {"key": "p:p1:News", ...picked True}, {"key": "p:p1:Sports", ...True}, {"key": "p:p1:Kids", "name": "Kids",
    "provider": "p1", "picked": False}]` in the order the rows come.
  In `tests/test_guide_api.py`:
  - `test_groups_query`: `GET /api/guide/grid?groups=["p:p1:PPV: 1, 2"]` (URL-encoded) keeps only that group's row.
  - `test_groups_query_refused_when_malformed`: `groups=nope` and `groups={"a":1}` and `groups=[1]` answer 400 with an
    error containing "groups".

- [ ] **Step 2: Run them to see them fail**
  Run: `python -m unittest tests.test_guide_browse tests.test_guide_api -k groups`
  Expected: FAIL (`Filters` has no `groups`, no `groups` in info).

- [ ] **Step 3: Implement**
  - `group_key(row)` in `browse.py`: `"c:" + row.group` for kind coax, `"p:%s:%s" % (row.provider, row.group)` for
    stream, else ""; "" when `row.group` is empty.
  - `Browser.rows`: after the existing checks, `if filters.groups and group_key(row) not in filters.groups: continue`.
  - `info()`: add `"groups"` from `self._all_rows()` (dedupe by key, keep first-seen order within each part).
  - `server._guide_filters`: parse `q.get("groups")` with `json.loads`; must be a list of strings, else
    `bad_request("groups must be a JSON list of group keys")`; pass `groups=frozenset(...)`.

- [ ] **Step 4: Run the tests to see them pass** (same command). Expected: OK.

- [ ] **Step 5: Commit** `Guide page: rows can be kept to the groups ticked`

### Task 2: Server: quality instead of HD

**Files:**
- Modify: `app/guide/browse.py` (`Row.quality`, `_is_hd` callers, `Filters.quality` replaces `hd`, `rows`, `info`)
- Modify: `app/server.py` (`_guide_filters`: `quality` param; drop `hd`)
- Test: `tests/test_guide_browse.py` (rewrite `test_hd_by_name`), `tests/test_guide_api.py` (line ~154 `hd=1`)

**Interfaces:**
- Produces: `Row.quality: str` in `{"4k", "fhd", "hd", "sd", ""}`; `Filters.quality: str = ""`;
  `info()["has"]["qualities"]`: the levels present among rows, in the order `["4k", "fhd", "hd", "sd"]`
  (`"hd"` present when any `row.hd`); `info()["has"]["hd"]` removed.
- Query: `quality` one of `4k|fhd|hd|sd` or empty; anything else 400.

- [ ] **Step 1: Write the failing tests**: rename `test_hd_by_name` to `test_quality` with the same fixture and assert:
  `keys(quality="hd")` == the old `keys(hd=True)` list `["d:A/1", "d:A/3", "c:8", "c:7", "s:p1/1", "s:p1/2", "s:p1/3"]`;
  `keys(quality="4k")` == `["s:p1/3"]`; `keys(quality="fhd")` == `["s:p1/1", "s:p1/3"]`;
  `keys(quality="sd")` == `["d:A/2", "s:p1/5"]` (the flag-False row and the SD name).
  `info()["has"]["qualities"]` == `["4k", "fhd", "hd", "sd"]`. In `test_guide_api.py` change `hd=1` to `quality=hd`
  with the same expected keys, and add `quality=8k` answers 400.

- [ ] **Step 2: Run to see them fail**: `python -m unittest tests.test_guide_browse tests.test_guide_api -k quality`.

- [ ] **Step 3: Implement**: compute `quality` beside `hd` in the three row builders (name first, then the Channels
  DVR flag); filter per the Global Constraints rule; `info()` per the interface.

- [ ] **Step 4: Run the whole guide suite**: `python -m unittest tests.test_guide_browse tests.test_guide_api`. OK.

- [ ] **Step 5: Commit** `Guide page: a quality filter in place of HD`

### Task 3: Page: Groups dialog, remembered in the browser

**Files:**
- Modify: `app/web/pages/guide.js` (`kept`, `filterValues`, `dropGoneFilters`, `filtersHtml`, clicks, Clear,
  `filtered`)
- Modify: `app/web/app.css` (only if the reused `.group-list`/`.group-item`/`.gpick` classes need a Guide tweak)
- Test: `tests/test_guide_page.py`

**Interfaces:**
- Consumes: `info().groups` and the `groups` query from Task 1.
- Produces: `kept.groups: string[]` (all ticked keys, loaded from `coax.guide.groups` at module load);
  `sentGroups(): string[]` (the ticked keys offered under the current source and "Include groups I haven't picked");
  `filterValues().groups` is `JSON.stringify(sentGroups())` or `""` when empty.

- [ ] **Step 1: Write the failing tests** in `tests/test_guide_page.py` (use `run_js`; set `S.info.groups` and stub
  `localStorage` as a plain object with getItem/setItem in the script):
  - `test_groups_in_query`: `kept.groups = ["c:Sports ⚽", "p:p1:PPV: 1, 2"]`, info lists both;
    `query().groups` parses back to the same list.
  - `test_gone_groups_dropped`: a kept key not in `info.groups` is gone after `dropGoneFilters()`, and
    `localStorage` is rewritten without it.
  - `test_groups_follow_source`: kept `["p:p1:A", "p:p2:B", "c:C"]`, `kept.source = "provider:p1"` gives
    `sentGroups()` == `["p:p1:A", "c:C"]` and `kept.groups` still has all three.
  - `test_unpicked_groups_only_with_all_groups`: a kept key of a group with `picked: false` is sent only while
    `kept.allGroups` is true.
  - `test_clear_clears_groups`: the Clear action empties `kept.groups` and the stored value.
  - `test_storage_failure`: `localStorage.getItem` throwing leaves `kept.groups` as `[]` and the page loads.

- [ ] **Step 2: Run to see them fail**: `python -m unittest tests.test_guide_page -k groups`.

- [ ] **Step 3: Implement**
  - A "Groups" button in `filtersHtml` (label `Groups` or `Groups (n)` with n = `sentGroups().length`), shown when
    `info.groups` is not empty; `aria-pressed` true when n > 0.
  - Clicking it opens `openModal` modeled on `groupsModal` in `app/web/pages/providers.js:325`: title "Groups",
    a search box, Select all / Select none (over the visible list), the list grouped under "Your channels" and each
    provider's name (only the providers the current source allows; unpicked groups only with "Include groups I
    haven't picked"), and Cancel / Apply in the foot. Apply writes `kept.groups` (keeping ticked keys the dialog did
    not show), saves to `localStorage`, closes and calls `search()`.
  - `filtered()` counts `sentGroups().length`; page Clear empties `kept.groups` and the stored value.

- [ ] **Step 4: Run to see them pass** (same command), then `python -m unittest tests.test_guide_page`. OK.

- [ ] **Step 5: Commit** `Guide page: pick the groups to show, remembered in this browser`

### Task 4: Page: Quality select

**Files:**
- Modify: `app/web/pages/guide.js` (`kept.hd` becomes `kept.quality`, `filterValues`, `dropGoneFilters`,
  `filtersHtml`, Clear, `filtered`)
- Test: `tests/test_guide_page.py` (`test_query` expectation changes `hd: 1` to `quality: "hd"`)

**Interfaces:**
- Consumes: `info().has.qualities` and the `quality` query from Task 2.
- Produces: `kept.quality: "" | "4k" | "fhd" | "hd" | "sd"`.

- [ ] **Step 1: Write the failing test**: update `test_query` (`kept.quality = "fhd"` gives `quality: "fhd"`, no
  `hd` key) and add `test_gone_quality_dropped` (a kept level not in `has.qualities` becomes "").
- [ ] **Step 2: Run to see it fail**: `python -m unittest tests.test_guide_page -k "query or quality"`.
- [ ] **Step 3: Implement**: a `<select data-filter="quality" aria-label="Quality">` with "Any quality", then
  "4K", "FHD or better", "HD or better", "SD" for the levels present; shown when `has.qualities` is not empty;
  replaces the HD toggle.
- [ ] **Step 4: Run**: `python -m unittest tests.test_guide_page`. OK.
- [ ] **Step 5: Commit** `Guide page: the quality menu`

### Task 5: Page: drag the channel column

**Files:**
- Modify: `app/web/pages/guide.js` (grid head markup at about line 921: a handle in `.gd-corner`; pointer and key
  handlers; apply the width on render)
- Modify: `app/web/app.css` (`.gd-corner` gets `position: sticky` already; add `.gd-resize` handle styles; the handle
  is hidden at 900 px or less)
- Test: `tests/test_guide_page.py`

**Interfaces:**
- Produces: `channelWidth(px: number) -> number` (clamps to 160..480 and rounds); `setChannelWidth(px)` sets
  `--gd-channel` on `.gd-card` and saves `coax.guide.channelWidth`; read at page open (default 236).

- [ ] **Step 1: Write the failing tests**: `test_channel_width_clamped` (`channelWidth(100)` 160, `channelWidth(999)`
  480, `channelWidth(250.6)` 251); `test_channel_width_saved_and_read` (set 300, reopen state, it reads 300; a stored
  "abc" reads 236); `test_channel_width_keys` (ArrowRight on the handle from 236 gives 252, ArrowLeft 220, a
  double-click gives 236).
- [ ] **Step 2: Run to see them fail**: `python -m unittest tests.test_guide_page -k channel_width`.
- [ ] **Step 3: Implement**: the handle is a `<div class="gd-resize" role="separator" aria-orientation="vertical"
  aria-label="Channel column width" aria-valuemin="160" aria-valuemax="480" aria-valuenow="..." tabindex="0">`;
  pointerdown captures the pointer and moves the width with the pointer; pointerup saves. `aria-hidden` on the head
  must not hide the handle: move the handle out of the `aria-hidden` head or drop `aria-hidden` there and keep the
  time labels `aria-hidden`.
- [ ] **Step 4: Run**: `python -m unittest tests.test_guide_page`. OK.
- [ ] **Step 5: Commit** `Guide page: the channel column can be dragged wider`

### Task 6: README, render check, full suite

**Files:**
- Modify: `README.md` "## Guide" (the paragraph that starts "**Grid** lists the channels"): filters by source, groups
  (remembered in this browser), Channels DVR collections and favorites, and quality (by name, or Channels DVR's flag);
  the channel column can be dragged wider.

- [ ] **Step 1: Update the README paragraph** in plain English, no versioning language.
- [ ] **Step 2: Full suite**: `python -m unittest discover tests`. Expected: OK, about 1935 tests.
- [ ] **Step 3: Render check** per AGENTS.md "Layout checks": real server with made-up channels and a fake Xtream
  panel, Playwright's cached Chromium (no downloads), at `devices["iPhone 13"]` and 1440 px, light and dark: the bar
  with Groups and Quality, the Groups dialog (long group names, 200 groups), the grid with the column dragged to 160
  and 480. Read the screenshots; nothing past its card or the viewport.
- [ ] **Step 4: Commit** `Guide page: README for groups, quality and the channel column`
