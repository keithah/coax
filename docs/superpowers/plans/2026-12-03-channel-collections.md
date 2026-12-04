# Channel Collections Implementation Plan

> **Superseded.** This is the plan the work started from; the code moved on (dict ops, `plan(cfg, dvr_cols, state)`,
> `sync(store, state_path)`, hand entries kept in `mine` collections, Python 3.13). See AGENTS.md and the spec's
> "After review" section for what is built.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the maintainer switch on a lineup's groups so each becomes a Channels DVR Channel Collection that coax keeps current.

**Architecture:** A new module `app/dvr_collections.py` computes, from config plus the DVR's current collections plus a
small state file of entries coax added, the exact create/PUT/DELETE calls, and runs them through
`channels_dvr._call`. `channels_dvr.Syncer` calls it once at the end of every `sync_all` / `sync_now`. The
server adds two routes for the lineup card's new "Channel collections" list; the clash prompt is a 409 the UI answers.

**Tech Stack:** Python 3.11+ stdlib + `requests` (existing), unittest, vanilla JS page modules, Node/jsdom for UI tests.

**Spec:** `docs/superpowers/specs/2026-12-03-channel-collections-design.md`

## Global Constraints

- Never delete or rewrite a collection, or an entry in one, that coax did not create or add. Ownership comes from `dvr_collections[name].slug` + the `added` state, never from a name.
- In a `shared` collection, an entry already present before coax would add it is never claimed (`added` excludes it), so it is never removed.
- Every field of a DVR collection other than `items` is written back exactly as read.
- A collection failure never fails the source sync: it is logged and stored as `collections_error` in the lineup's last result.
- Collection entry for a channel = `coax-<channel id>` (same as the M3U `channel-id`).
- Clash names compare case-insensitively, surrounding spaces trimmed. Separate collection name: `<group> (coax)`.
- Project rules (CLAUDE.md §1): no knobs, one fix per commit, American English, no em dashes in copy, UI checked at phone width, never write to the live DVR except the Task 1 probe the maintainer OKs.

## Review Focus

- Two lineups switch on the same group name: one collection with both lineups' channels; switching it off in one lineup keeps the other lineup's channels.
- The maintainer deletes a `mine` collection in the DVR: next sync recreates it with a new slug, no error loop. Deletes a `shared` one: coax drops its record, no error, no recreate.
- A group switched on in a lineup that is switched off or removed from the DVR: its channels leave the collection (desired is empty), nothing crashes.
- DVR unreachable during sync: source sync result stays `ok`, `collections_error` is set, state file is unchanged so the next run retries.
- Group names with emoji, quotes or slashes ("Sports ⚽", "Kids/Family") round-trip through the API path-free body, config and DVR unchanged.

---

### Task 1: Probe the DVR collections API (maintainer OK required before running)

**Files:**
- Modify: `docs/superpowers/specs/2026-12-03-channel-collections-design.md` (Constraints section: replace "To verify first" with findings)

Ask the maintainer before step 1. Use only a collection named `coax probe` and delete it at the end.

- [ ] **Step 1:** `curl -s -X POST <dvr>/dvr/collections/channels/new -H 'Content-Type: application/json' -d '{"name":"coax probe","items":["coax-1"]}'` and record the response (expect a JSON object with `slug`). If 404, try `PUT /dvr/collections/channels/new` and `POST /dvr/collections/channels`; record which works.
- [ ] **Step 2:** `GET /dvr/collections/channels/<slug>`: confirm `items == ["coax-1"]`.
- [ ] **Step 3:** PUT the full object back with `items: ["coax-1", "coax-999999"]` (a channel the DVR does not have); GET again and record whether the unknown entry is kept. Then PUT with only `{"items": []}` and record whether `name` survives (partial vs full-object PUT) and whether an empty collection is kept.
- [ ] **Step 4:** `DELETE /dvr/collections/channels/<slug>`; GET the list and confirm it is gone.
- [ ] **Step 5:** Write the findings into the spec and adjust Tasks 3 and 4 if any differ from the assumptions (create path, slug field, full-object PUT, unknown ids kept). Commit: `git commit -m "Spec: channel collections API as probed on the DVR"`.

### Task 2: `listed_channels` in output and config fields

**Files:**
- Modify: `app/guide/output.py` (extract the loop in `m3u`)
- Modify: `app/config.py` (`default_config`, `fill_defaults`, `validate`)
- Test: `tests/test_dvr_collections.py` (new), `tests/test_server_config.py`

**Interfaces:**
- Produces: `output.listed_channels(config: dict, lineup_id: str) -> list[dict]`, the channel dicts `m3u()` emits, in M3U order, `[]` for a lineup switched off; raises `KeyError` for an unknown lineup. `m3u()` uses it (no behavior change).
- Produces config: `lineup["collections"]: list[str]` (default `[]`), top level `cfg["dvr_collections"]: dict[str, {"mode": "mine"|"shared", "slug": str, "separate"?: bool}]` (default `{}`; `slug` may be `""` for a `mine` record not yet created).

- [ ] **Step 1: Write the failing tests** `ListedChannelsTest.test_matches_m3u_entries` (ids of `listed_channels` == `channel-id`s parsed from `m3u()` for a lineup with a disabled channel, a channel on a switched-off provider and a channel without uuid), `test_lineup_off_is_empty`; in test_server_config: `test_collections_defaults` (`fill_defaults` gives `[]` and `{}`), `test_collections_validation` (non-list `collections`, non-string entry, duplicate entry, `mode` not in mine/shared, empty `slug` on a `shared` record, non-bool `separate` each raise with a message naming the lineup or group).
- [ ] **Step 2:** `python -m unittest tests.test_dvr_collections tests.test_server_config -v`, expect the new tests to FAIL.
- [ ] **Step 3:** Implement `listed_channels`, rewrite `m3u` to iterate it, add defaults and validation.
- [ ] **Step 4:** Run the same command plus `tests.test_guide_xmltv tests.test_dvr`; expect PASS.
- [ ] **Step 5:** Commit `Lineups: collections field and listed_channels`.

### Task 3: `app/dvr_collections.py`: plan and apply

**Files:**
- Create: `app/dvr_collections.py`
- Test: `tests/test_dvr_collections.py`

**Interfaces:**
- Consumes: `output.listed_channels`, `channels_dvr._call(cfg, method, path, body=None, ...)`, `channels_dvr.DvrError`, `config.atomic_write`.
- Produces:
  - `entry(channel_id) -> str` → `"coax-%s" % channel_id`
  - `desired(cfg) -> dict[str, list[str]]`: group name → entries, over every lineup with `dvr` set and the name in its `collections`, channels from `listed_channels` whose `group` equals the name; order: lineups in config order, then M3U order, no duplicates.
  - `find_clash(dvr_cols: list[dict], name: str) -> dict | None`: the collection whose name matches (case-insensitive, trimmed).
  - `plan(cfg, dvr_cols: list[dict], state: dict) -> tuple[list[tuple], dict, dict]`: returns `(ops, new_state, records)` where each op is `("create", body)`, `("put", slug, body)` or `("delete", slug)`; `state` is `{slug: [entries coax added]}`; `records` is the new `dvr_collections` mapping (dropped `shared` records removed; `mine` records whose slug vanished keep `slug: ""` until the create returns one).
  - `sync(cfg, store, state_path, call=channels_dvr._call) -> dict`: GET list, `plan`, run ops in order, store new slugs and dropped records through `store.update`, write state with `atomic_write`; returns `{"ok": bool, "error": str, "changed": int}`; never raises.
  - `STATE_FILE = "dvr_collections.json"`, placed next to the config file.

Algorithm for `plan` (per name in `records ∪ desired`), the rest of the bodies are the current DVR object with only `items` replaced:

```
cur = dvr collection with record.slug, or None
if name not in desired (no lineup has it on):        # switched off everywhere
    mine   -> delete slug (if cur)
    shared -> put items = cur.items - added (if cur and changed)
    drop record and state[slug]
elif cur is None:
    mine   -> create {"name": record name, "items": desired}; state = desired
    shared -> drop record and state (maintainer deleted theirs; next switch-on asks again)
else:
    added   = state.get(slug, [])
    kept    = [e for e in cur.items if e not in added]
    new_add = desired if mine else [e for e in desired if e not in kept]
    items   = kept + new_add                       # existing order kept, coax's appended
    put if items != cur.items; state[slug] = new_add
```

`mine` record name for create: the group name, or `<group> (coax)` when the record carries `"separate": true` (set by Task 5's clash answer).

- [ ] **Step 1: Write the failing tests** (all against `plan` with literal inputs, plus two against `sync` with a fake `call`):
  - `test_mine_created_then_items_put`: no DVR collection, record `{"mode":"mine","slug":""}` → one `create` with `items == ["coax-1","coax-2"]`.
  - `test_shared_keeps_hand_entries`: cur items `["amc","coax-1"]`, desired `["coax-1","coax-2"]`, state `{}` → put items `["amc","coax-1","coax-2"]`, `state[slug] == ["coax-2"]`.
  - `test_shared_off_removes_only_added`: cur `["amc","coax-1","coax-2"]`, state `["coax-2"]`, group switched off → put `["amc","coax-1"]`, record dropped.
  - `test_shared_channel_leaves_group`: state `["coax-2","coax-3"]`, desired `["coax-2"]` → items lose `coax-3` only.
  - `test_other_fields_untouched`: cur has `keywords`, `categories`, `created_at`; put body equals cur except `items`.
  - `test_no_change_no_put`.
  - `test_mine_off_deletes`, `test_mine_missing_recreated`, `test_shared_missing_dropped`.
  - `test_two_lineups_one_collection` and `test_off_in_one_lineup_keeps_other` (Review Focus 1).
  - `test_lineup_off_empties` (Review Focus 3).
  - `test_find_clash_case_and_space`: `" sports "` matches `"Sports"`; `"Sports ⚽"` does not match `"Sports"`.
  - `test_sync_dvr_down_keeps_state` (fake call raises `DvrError`): returns `ok False`, state file unchanged (Review Focus 4).
  - `test_sync_writes_slug_from_create` (fake call returns `{"slug":"77"}` for create): record slug becomes `"77"`.
  - `test_unicode_names` (Review Focus 5): `"Sports ⚽"` and `"Kids/Family"` survive plan and the state file round trip.
- [ ] **Step 2:** `python -m unittest tests.test_dvr_collections -v`, expect FAIL (module missing).
- [ ] **Step 3:** Implement the module per Interfaces and the algorithm above.
- [ ] **Step 4:** Run the tests again; expect PASS.
- [ ] **Step 5:** Commit `Channel collections: plan and apply against the DVR`.

### Task 4: Syncer runs the collection sync

**Files:**
- Modify: `app/channels_dvr.py` (`Syncer.__init__`, `sync_all`, `sync_now`, module docstring endpoint list)
- Test: `tests/test_dvr.py` (extend `FakeDvr.answer` with `/dvr/collections/channels` GET/POST/PUT/DELETE)

**Interfaces:**
- Consumes: `dvr_collections.sync(cfg, store, state_path, call)`.
- Produces: `Syncer(..., collections_sync=None)` (default calls `dvr_collections.sync` with `state_path = os.path.join(os.path.dirname(store.path), dvr_collections.STATE_FILE)`); after the per-lineup loop in `sync_all` and after `_sync` in `sync_now`, it runs once (skipped when no record and nothing desired) and sets `results[lid]["collections_error"]` (`""` on success) for every lineup with `dvr`.

- [ ] **Step 1: Write the failing tests** `CollectionsSyncTests.test_sync_all_creates_collection` (lineup with `collections: ["News"]`, record mine → FakeDvr gets one POST create after the source refresh), `test_collection_failure_keeps_source_ok` (FakeDvr answers 500 on collections → `last_result` has `ok True` and a non-empty `collections_error`), `test_nothing_switched_on_makes_no_collection_calls`.
- [ ] **Step 2:** `python -m unittest tests.test_dvr -v`, expect the new tests to FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `python -m unittest discover tests`; expect PASS.
- [ ] **Step 5:** Commit `Channels DVR sync: keep channel collections current`.

### Task 5: API for the lineup's groups and the clash prompt

**Files:**
- Modify: `app/server.py` (ROUTES near line 710, handlers next to `h_lineup_dvr_sync`)
- Modify: `app/web/api.js` (routes + calls)
- Test: `tests/test_dvr.py` (server tests already start the app there; follow `test_status_when_missing`)

**Interfaces:**
- `GET /api/lineups/<id>/collections` → `{"groups": [{"name", "count", "on", "mode": "mine"|"shared"|null, "target": "<DVR collection name>"|null}], "error": "<last collections_error>"}`; groups from `listed_channels` plus any switched-on name with 0 channels (renamed groups), sorted by name.
- `POST /api/lineups/<id>/collections` body `{"group": str, "on": bool, "clash": "shared"|"mine"?}`:
  - on, no record: `find_clash` on a fresh GET. Clash and no `clash` → 409 `{"clash": {"name", "items": <count>}}`. `clash == "shared"` → record `{"mode":"shared","slug":<theirs>}`. `"mine"` with a clash → record `{"mode":"mine","slug":"","separate":true}`. No clash → record `mine`. A `mine` record is created right away via `_call` (DVR down → the usual DVR error status).
  - on with record, or off: update the lineup's `collections` only.
  - No explicit sync call: the config change wakes the Syncer, which updates items.
- `POST /api/collections/mode` body `{"group", "mode"}` switches a remembered answer: removes coax's entries from the old target (delete if mine), then sets the new record as above.
- `api.js`: `lineupCollections(id)`, `setLineupCollection(id, body)`, `setCollectionMode(body)`; `setLineupCollection` rejects with the 409 body available as `err.body`.

- [ ] **Step 1: Write the failing tests** `test_collections_list_counts`, `test_switch_on_clash_returns_409`, `test_switch_on_clash_shared_records_their_slug`, `test_switch_on_clash_mine_makes_separate`, `test_switch_on_without_clash_creates`, `test_switch_off_keeps_record_until_sync`, `test_mode_change_moves_entries`, `test_dvr_down_on_switch_on_is_dvr_error`.
- [ ] **Step 2:** Run `python -m unittest tests.test_dvr -v`, expect FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `python -m unittest discover tests`; expect PASS.
- [ ] **Step 5:** Commit `API: lineup groups as Channel collections`.

### Task 6: Lineup card UI

**Files:**
- Modify: `app/web/pages/lineups.js` (`dvrBlock` and the card's click handler), `app/web/app.css` only if existing classes do not cover it
- Test: `tests/test_ui_pages.py` (jsdom against a fake fetch, as the existing cases do)

**Interfaces:**
- Consumes: Task 5's `api.js` calls.
- In `dvrBlock`, when `d.in_dvr`: a "Channel collections" row; collapsed by default to a summary ("3 groups in Channels DVR"), opening a list of groups with count and a switch. A switched-on group shows "In Channels DVR", "Added to your collection 'Sports'" or the error. On 409 the existing confirm dialog asks: title "Sports is already a collection in Channels DVR", primary button "Add to your collection" (default focus), secondary "Make a separate one".
- Groups load after the card, like the DVR status, so a slow DVR never blocks the page.

- [ ] **Step 1: Write the failing tests** `test_collections_list_renders_switches`, `test_clash_dialog_defaults_to_add`, `test_switch_posts_group_and_on` (jsdom, fake fetch).
- [ ] **Step 2:** Run `python -m unittest tests.test_ui_pages -v`, expect FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run again; expect PASS. Then render the Lineups page against a scratch server with Playwright's cached Chromium at phone and desktop width (AGENTS.md "Layout checks") and read the screenshots.
- [ ] **Step 5:** Commit `Lineups page: Channel collections switches`.

### Task 7: Docs

**Files:**
- Modify: `README.md` (Channels DVR section: what the switches do, the clash prompt, that coax only removes what it added), `AGENTS.md` (module list, Syncer flow, state file), `CLAUDE.md` §4 (settled: channel lists not category rules; only coax's own adds), `app/channels_dvr.py` docstring endpoint list (if not done in Task 4)

- [ ] **Step 1:** Write the sections; check each claim against the code.
- [ ] **Step 2:** `python -m unittest tests.test_readme_embeds -v`; expect PASS.
- [ ] **Step 3:** Commit `Docs: Channel collections`.
