# Jellyfin + Emby live TV provisioning — implementation plan

> **For-agentic-workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Per-lineup, one-click Jellyfin and Emby live TV in the same shape as Channels DVR today: an Add/Update button on the lineup card, automatic re-sync on config/provider changes, Sync now (per-lineup and per-server), a status line per lineup block and per Settings card, and an explicit Remove that deletes only the tuner/guide objects coax recorded. Coax's numbers and coax's XMLTV are the only guide everywhere; no backend guide data, no backend channel mapping by coax (Jellyfin auto-match; Emby audit-only).

Out of scope (spec-settled): Emby timer/recording writes (read-only mirror), Premiere entitlement probes/warnings, Kodi/Plex/Channels-DVR-admin phases, the DVR engine, any VOD (`.strm`) change, any compose change.

**Architecture:**
- **Connector lives on the existing classes** in `app/jellyfin.py` / `app/emby.py` — one-line justification: live reuses the instance's `_call` transport, `token_of`, state file, `_lock`, and recorded-ID ownership discipline exactly as the VOD libraries do, so a second transport/module would duplicate the ownership rules. Emby overrides only the differing hooks, never the base (mirrors `_library_options`/`_add_library`/`_remove_library` today).
- **One generic push syncer** in new `app/livetv.py` (`LiveSyncer`, one instance per dest, connector injected), shaped exactly like `channels_dvr.Syncer`: `register()`/`on_change` debounce, 300 s tick, in-memory baseline, owed retry, `xmltv.refresh(wait=False)` once per pass.
- **Server** clones the DVR per-lineup handlers (`h_lineup_dvr_status/add/sync` + a new remove) under `/api/lineups/<id>/jellyfin|emby`; Settings gets a global live sync beside the VOD one.
- **UI** clones `dvrBlock` per dest on the Lineups page and extends the generic `SERVER` machinery in `settings.js`; no edit-dialog switches (the DVR block has none either — the block's Add/Remove *is* the opt-in surface).

**Tech Stack:** Python 3.13, stdlib HTTP server, `requests` (already the `Jellyfin._call` transport), vanilla JS, no build step. Tests: `unittest` with fake `ThreadingHTTPServer` backends extending the existing `FakeJellyfin`/`FakeEmby` patterns; UI strings via the `test_ui_pages.py` `run()`/`lineups_fn()` JS-extraction harness; manual Playwright pass (no JS harness in CI).

**Spec:** `docs/superpowers/specs/2026-12-14-multi-backend-live-design.md` — common model, Jellyfin, Emby, and UI sections; Phasing row "1" (`J1–J7`, `E1–E10` gates).

## Phase 0 outputs consumed (assumed present, not built here)

- `LIVE_DESTS`, `lineup_dest_on(cfg, lineup, dest)`, `dest_lineups(cfg, dest)` registry helpers (spec §The common model). `app/livetv.py` re-exports them if Phase 0 placed them in `app/guide/output.py` — one import line adjusts.
- `GET /livetv/<lineup>.m3u` and `GET /livetv/<lineup>.xml` routes (programmes renderer + livetv M3U variant), with cache stamps keyed like `browse._index_stamps`.
- `jellyfin.live_enabled` / `emby.live_enabled` cfg flags with `validate` + `fill_defaults` entries (default off).
- Per-lineup blocks are presence-opt-in; unknown keys already survive round-trips.

## Global Constraints

1. Config changes only through `ConfigStore.update(mutate)`; presence of `lineup["jellyfin"]`/`lineup["emby"]` is the opt-in, content is sync state only. No new secret fields — reuse `url`/`api_key`/`token` (Emby: `api_key` only, its `_token` override). `live_enabled` is not a secret and joins no mask.
2. The shared output spine (`guide/output.py`, `/output/*`) and Channels DVR behavior stay byte-for-byte alone; livetv documents are Phase 0's additive exception.
3. **Ownership:** only ever delete server objects whose IDs coax recorded (lineup block or `*-state.json` `livetv` subkey). Unknown provenance = hands off (a restore lacking blocks never mass-deletes). Never delete a user's other tuners/providers — scope coax's guide to coax's tuner.
4. Switching a live gate off is a **pause**: sync stops, backend objects stay, baselines kept (Channels DVR / Jellyfin VOD precedent). Explicit Remove still works while paused.
5. Every background thread catches its exceptions and never raises out of a pass (Syncer/Jellyfin thread pattern); provisioning never tunes a stream or holds a line.
6. VOD untouched: `Jellyfin.status()` keeps its keys (one additive `live` key), `remove_all()` keeps its library/file-only scope, `on_config` keeps its shape (its `part()` already includes the whole `cfg[DEST]` dict, so `live_enabled`/`url`/key changes already wake it).
7. TDD throughout: failing test first, then the smallest implementation, then the touched suite. Fake-HTTP tests only — no real server, no real network.

## Review Focus

1. **Blank-Id POST retry → duplicate tuner.** A Jellyfin tuner POST with blank `Id` always appends. Mitigation pinned in Task 1: GET-first adoption (recorded Id → Url → FriendlyName), capture the returned/read-back Id and persist it *before* the guide POST and before any retry, and treat a transport failure (`JellyfinError.status is None`, cf. `DvrError.unanswered` in `channels_dvr._call`) as "may have landed" — the next pass adopts by Url, never blind-re-POSTs. Test: fake appends then answers 500; second `provision()` reuses the Id, tuner count stays 1.
2. **Base URL change orphans timers and remints channel ids.** Snapshot includes `base_url` (DVR Syncer precedent); a change re-provisions (upsert by recorded Id rewrites `Url`/`Path`). Timers recorded against reminted Jellyfin channel ids are orphaned server-side — unavoidable, documented in README (Task 6), never silently "fixed".
3. **A competing all-tuners provider shadows coax's scoped XMLTV.** `live_status` surfaces `shadowed` from the livetv config read; the lineup block and Settings card warn. Coax scopes its own provider (`EnableAllTuners: false`, `EnabledTuners: [tuner_id]`) and **never deletes** the competitor. Test seeds an all-tuners provider and asserts `shadowed: true` and zero DELETEs against it in `remove()`.
4. **Emby ManageLiveTV rejection misreported as a bad key.** `Jellyfin._answer` maps every 401/403 to `REFUSED` ("refused the API key"), which would lie for Emby's `AssertUserCanManageLiveTv()` capability refusal. Task 2 pins a live-path-only reclassification (re-probe `GET /System/Info`: reachable ⇒ capability, not key); VOD `_answer` behavior is unchanged.
5. **Overlapping lineups make guide matching ambiguous.** Warn, don't block (spec): `_live_overlap()` feeds both the status (dialog shows it *before* confirming) and the add response; disjoint lineups are silent.
6. **`livetv.xml` may not exist yet when the guide POST validates.** The syncer refreshes once per pass before the first provision; the tuner Id is persisted before the guide POST, so a validation 400 leaves a resumable record, marks the lineup owed, and the next pass completes with the same tuner Id. Test: fake rejects the guide POST until its `xml_ready` flag flips; assert one tuner throughout.

---

## Interface summary (pinned)

**Connector** (`app/jellyfin.py`, class `Jellyfin`; `app/emby.py`, class `Emby` overrides hooks only). `store` is `self.store` from the verified constructor `Jellyfin.__init__(self, store, data_dir, busy=None)`:

```python
def provision(self, lineup_id) -> dict:
    # {"created": bool, "tuner_id": str, "guide_id": str, "name": str,
    #  "url": str, "xmltv_url": str, "programmes_at": str | None}
def remove(self, lineup_id) -> dict:
    # {"removed_tuner": bool, "removed_guide": bool, "cleared": True}
def live_status(self, lineup_id) -> dict:   # never raises for server problems
    # {"in_server": bool, "tuner_id": str, "guide_id": str,
    #  "programmes_at": str | None, "shadowed": bool, "error": str}
```

`status()` is already taken by the VOD status (verified `jellyfin.py:920`), hence `live_status`. Hooks: `_live_tuner_type(self, settings) -> str` (default `"m3u"`), `_live_guide_type(self, settings) -> str` (default `"xmltv"`), `_live_guide_params(self) -> dict` (default `{}`; Emby `{"ValidateListings": "true"}`), `_live_call(self, settings, method, path, params=None, body=None, timeout=TIMEOUT)` (default: `self._call` unchanged; Emby reclassifies).

**State** (`<data>/cache/jellyfin-state.json` / `emby-state.json`, existing `state_path`; `_load()` gains `"livetv"` beside `"folders"`/`"libraries"`):

```python
state["livetv"][lineup_id] = {
    "tuner_id": str, "guide_id": str, "name": str,
    "url": str,          # <base>/livetv/<lineup_id>.m3u as recorded
    "xmltv_url": str,    # <base>/livetv/<lineup_id>.xml as recorded
    "base_url": str, "added_at": iso, "updated_at": iso,
    "programmes_at": iso | None, "shadowed": bool, "error": str,
    # Emby only, record-only audit: "mapping": {"at": iso, "unmapped": [str]}
}
```

**Lineup block** (presence = opt-in, exact field names): `lineup["jellyfin"] = {"tuner_id": …, "guide_id": …, "name": …, "added_at": …}` (same for `"emby"`).

**Syncer** (`app/livetv.py`): `LiveSyncer(store, dest, connector, debounce=3.0, tick_seconds=300, xmltv_refresh=None, snapshot_func=None, start=True)` with `register()`, `on_change(old_cfg, new_cfg)`, `request()`, `stop()`, `busy()`, `sync_all(tick=False)`, `sync_now(lineup_id)`, `add(lineup_id)`, `forget(lineup_id)`, `last_result(lineup_id)`, `summary()`; module `_live_snapshot(cfg, lineup_id)`, `_default_xmltv_refresh(cfg)`, `live_on(cfg, dest)`, `TICK_SECONDS = 300`.

**Routes:** `GET|POST /api/lineups/<id>/jellyfin`, `POST …/jellyfin/sync`, `POST …/jellyfin/remove` (× Emby), plus `POST /api/jellyfin/live/sync`, `POST /api/emby/live/sync` for the Settings button.

---

## Task 1 — Jellyfin live connector (`app/jellyfin.py`)

**Consumes:** Phase 0 livetv routes; `Jellyfin._call(self, settings, method, path, params=None, body=None, timeout=TIMEOUT)` (`jellyfin.py:321`, `TIMEOUT = 30`); `JellyfinError(message, status=None)` (`:74`) — 401/403 → `REFUSED`, other non-2xx → `"<LABEL> answered <code> for <method> <path>: <detail[:200]>"`, transport failure → `status=None`.
**Produces:** `provision` / `remove` / `live_status` above; module helpers `_find_live_lineup(cfg, lineup_id)` (mirror `channels_dvr._find_lineup`: `JellyfinError("unknown lineup %s", 404)`) and `_live_urls(cfg, lineup_id)` (mirror `channels_dvr.output_urls`/`base_url`: raise `JellyfinError(..., 400)` when `server.base_url` unset; URLs are `<base>/livetv/<id>.m3u` / `.xml`).

### TDD steps

1. **Failing tests first** — extend `FakeJellyfin` (`tests/test_jellyfin.py:49`, handler records `(command, path, query, body)` in `fake.calls`, 401s without the key in `Authorization`) with livetv state: `tuners`, `providers` lists; routes `GET /System/Configuration/livetv` → `{"TunerHosts": …, "ListingProviders": …}`, `POST /LiveTv/TunerHosts` (blank Id appends with a fresh Id and answers 204 with *no body*; Id present updates), `POST /LiveTv/ListingProviders`, `DELETE`s (404 unknown id), `GET /LiveTv/Channels`, `GET /LiveTv/GuideInfo` (programmes count behind a `fake.programmes` flag). Extend the test `Store` (`:131`, today only `get()`) with `update(self, mutate): mutate(self.cfg)`. New `JellyfinLiveTests` with cfg `server.base_url`, `jellyfin{live_enabled: True, url: fake.url, api_key: KEY}`, one lineup `{"id": "main", "name": "Main", "channels": […]}`. New module constants `GUIDE_POLL_TRIES`/`GUIDE_POLL_DELAY` (tests set delay 0, mirroring `channels_dvr.LOOKUP_DELAY`).
   Run: `python -m unittest tests.test_jellyfin.JellyfinLiveTests` — expect AttributeError (no `provision`).
2. **Implement `_load()`** gain: `for key in ("folders", "libraries", "livetv")` (`:311`).
3. **Implement `provision(self, lineup_id)`** under `self._lock` (the VOD sync lock, `:293` — state dict/file are shared):
   - `settings = cfg.get(self.DEST) or {}`; guards raising `JellyfinError(msg, 400)`: `live_enabled is not True`, no `url`/`self._token(settings)`, no base URL (message mirrors `_sync`'s at `:532`).
   - `name = "coax " + (lineup.get("name") or lineup_id)` (mirrors `channels_dvr.defaults`).
   - `GET /System/Configuration/livetv` via `_call`; find existing tuner by recorded state/block Id, else `Url == m3u_url` (no display-name fallback: two lineups can share a FriendlyName, so a name match is not ownership — without a recorded Id or the exact Url, create). Payload (spec §Jellyfin step 2): start from the found tuner dict when updating (preserve unknown fields), else `{}`, then set `{"Id": (found tuner Id or ""), "Type": self._live_tuner_type(settings), "Url": m3u_url, "FriendlyName": name, "TunerCount": 0, "AllowStreamSharing": True, "ImportFavoritesOnly": False, "EnableStreamLooping": False}` — a tuner found by Url is updated by its found Id, never re-created blank (a lost create response is adopted by Url on retry, so no duplicate). `POST /LiveTv/TunerHosts` with `timeout=LIBRARY_TIMEOUT` (120, `:64` — server-side validation fetches the M3U). Capture Id: response dict `Id` if present, else re-GET config and match by Url; still blank → raise (never re-POST blank). **Persist `tuner_id` to `state["livetv"]` and the lineup block immediately** (`store.update`, `_save()`), before the guide POST.
   - Guide upsert the same way against `ListingProviders`: find by recorded `guide_id`, else `Path == xml_url`; payload `{"Id": …, "Type": self._live_guide_type(settings), "Path": xml_url, "EnableAllTuners": False, "EnabledTuners": [tuner_id]}` merged over the found provider; `POST /LiveTv/ListingProviders` `params=self._live_guide_params()`, `timeout=LIBRARY_TIMEOUT`. Persist `guide_id` the same way.
   - Poll (bounded, `GUIDE_POLL_TRIES` × `GUIDE_POLL_DELAY`): `GET /LiveTv/Channels` (tolerant list-or-`{"Items": …}` parse, cf. `_libraries` `:362`) and `GET /LiveTv/GuideInfo`; programmes seen → `programmes_at = _iso(time.time())`. Timeout is **not** failure: ids stay saved, `programmes_at=None`, `error=""` (status shows "provisioning…"). Save state, return the pinned dict (`created` = no tuner found in step 1).
   - On `JellyfinError`: record `error` in state (keep any captured Ids), re-raise (syncer marks owed — Task 3).
4. **Implement `remove(self, lineup_id)`** under `_lock`: recorded ids from lineup block, else `state["livetv"]`; neither → return `{"removed_tuner": False, "removed_guide": False, "cleared": False}` with **zero DELETEs**. Else `DELETE /LiveTv/ListingProviders/<quote(guide_id)>` then `DELETE /LiveTv/TunerHosts/<quote(tuner_id)>` (provider first frees the tuner); `JellyfinError` with `status == 404` counts as done (idempotent; `_call` has no `missing_ok`, unlike `channels_dvr._call`). Only after both: `store.update` pops `lineup[DEST]`, pop state entry, `_save()`. A non-404 failure keeps block+state and raises.
5. **Implement `live_status(self, lineup_id)`**: never raises for server problems (mirror `channels_dvr.status`). State entry snapshot under `_lock`; no entry and no block → `in_server: False`. If url+token present, one `GET /System/Configuration/livetv`: `in_server` = recorded tuner Id still listed; `shadowed` = any *other* provider with `EnableAllTuners` true or with this tuner in `EnabledTuners`. Server error → `error=str(exc)`, ids from state. No HTTP when unconfigured.
6. Tests (all vs the fake, asserting exact `fake.calls` payloads): first provision creates exactly one tuner + one scoped provider with the pinned fields and records both Ids in state **and** block; second provision POSTs with the recorded Ids (no blank-Id POST, still one tuner); 204-no-body Id capture via read-back; append-then-500 → retry adopts by Url (count 1); guide POST 400 (fake `xml_ready=False`) → tuner Id already saved, error recorded, retry completes same tuner; unreachable base URL (fake 400 on tuner POST) → nothing recorded as provisioned; `remove()` DELETEs provider-then-tuner with recorded ids only, competitor untouched, second `remove()` after clear makes no calls; `live_status` shadowed true/false; poll timeout → `programmes_at is None`, no exception.
7. Run: `python -m unittest tests.test_jellyfin` (whole file — VOD regression).

**Done when:** tests green; `grep` shows no blank-Id retry path; block/state shapes match the pinned interface.

## Task 2 — Emby live connector (`app/emby.py`)

**Consumes:** Task 1 base methods/hooks; verified Emby deltas — `_token` is `api_key`-only (`emby.py:31`), `REFUSED = "Emby refused the API key (%s); …"`, subclass-override pattern (`_add_library`, `_remove_library`, `_rename_library`).
**Produces:** Emby hook overrides; `state["livetv"][id]["mapping"]` record-only audit. **No** entitlement/Premiere probe, **no** timer/recording writes anywhere (maintainer call: provisioning proceeds; read-back stays only for Id capture).

1. **Failing tests first** — extend `FakeEmby` (`tests/test_emby.py:22`, key via `X-Emby-Token`, records `fake.calls`) with the Task 1 livetv routes plus `GET /LiveTv/TunerHosts/Types` → `[{"Type": "m3u-it-works", "Name": "M3U"}]` (deliberately not `"m3u"`, proving discovery), `GET /LiveTv/ChannelMappingOptions`, and a `manage_refused` flag making livetv POSTs answer 403 `{"error": "SecurityException: ManageLiveTv"}` while `GET /System/Info` stays 200. New `EmbyLiveTests` mirroring Task 1 cfg (`emby{live_enabled: True, …}`).
2. **Implement hooks in `Emby`:** `_live_tuner_type(settings)` — `GET /LiveTv/TunerHosts/Types` via `_call`, tolerant list/`Items` parse, pick the entry whose `Type`/`Name`/`Id` contains `m3u` (case-insensitive) and return its `Type` string; any `JellyfinError`/unparseable → `"m3u"` (probe E1 fallback). `_live_guide_type(settings)` — same discovery against `GET /LiveTv/ListingProviders/Types` if the fake/server answers, else `"xmltv"` (probe E3). `_live_guide_params()` → `{"ValidateListings": "true"}`.
3. **Implement `_live_call` override (Task 4 of Review Focus):** wrap `super()._call`; on `JellyfinError` with `status in (401, 403)`, re-probe `GET /System/Info` with the same settings via `_call` — if that answers, raise `JellyfinError("Emby refused Live TV management for the API key (ManageLiveTV); read calls work, so this is not a bad key — enable Live TV management or use an Emby administrator sign-in (probe E6)", 403)`; if the probe also refuses, re-raise the original (bad key). Wire `provision`/`remove`/`live_status` GETs through `_live_call` only on the Emby subclass path (base `_live_call` is identity).
4. **Premiere:** nothing. No extra endpoints — test asserts the fake's call log contains no path outside the whitelist (`/System/Configuration/livetv`, `/LiveTv/TunerHosts*`, `/LiveTv/ListingProviders*`, `/LiveTv/Channels`, `/LiveTv/GuideInfo`, `/LiveTv/ChannelMappingOptions`, `/System/Info` probe).
5. **Numbers audit (record only):** at the end of Emby `provision` (override seam `_live_after_provision(self, settings, lineup_id)`; base no-op), `GET /LiveTv/ChannelMappingOptions`, store `{"at": _iso(now), "unmapped": [names with no number, first 50]}` in state. Never PUT a mapping. Failure to read → skip silently (audit never fails provisioning).
6. Tests: discovered Type string lands verbatim in the tuner POST; undiscoverable (Types 404) → falls back `"m3u"`; guide POST carries `ValidateListings=true`; ManageLiveTV 403 + Info 200 → message contains `ManageLiveTV` and not `refused the API key`; Info 401 → original refused-key message; audit recorded, no mapping write in call log; duplicate-avoidance and remove parity with Task 1 (shared assertions via the base implementation).
7. Run: `python -m unittest tests.test_emby tests.test_jellyfin`.

**Done when:** tests green; `grep -n "Timer\|Premiere" app/emby.py app/jellyfin.py` shows no write/probe paths added.

## Task 3 — Push syncer (`app/livetv.py`, `app/main.py`, `app/server.py` wiring)

**Consumes:** Phase 0 `dest_lineups`/`lineup_dest_on`; `output.numbered(config, lineup_id)` (`guide/output.py:224`, raises `KeyError` unknown); `xmltv.refresh(config, wait=True)` (`guide/xmltv.py:424`) called as `refresh(cfg, wait=False)`; Task 1/2 connector interface; `channels_dvr.Syncer` shape (`Syncer.__init__/register/on_change/_run/busy/sync_all/_sync_all/_sync/sync_now/add/last_result/_mark_all/mark_synced`, `TICK_SECONDS = 300`, `_default_xmltv_refresh`).
**Produces:** `LiveSyncer` + pinned snapshot; `App.jellyfin_live`/`App.emby_live`; `start_live_sync(store, dest, connector)` in `main.py` beside `start_dvr_sync` (`main.py:69`).

1. **Failing tests first** — new `tests/test_live.py`: `FakeConnector` recording `provision`/`remove` calls (returns canned pinned dicts, optionally raises `JellyfinError("boom")`); `LiveSyncer(store, "jellyfin", fake, start=False, snapshot_func=..., xmltv_refresh=counting_fake)` mirroring `test_dvr.py`'s injected `Syncer(..., xmltv_refresh=..., start=False)` constructions. Store double with `get`/`update`/`listeners`/`path` (Syncer reads `store.path` only for DVR guide state — LiveSyncer must not; owed state is in-memory).
2. **Implement `app/livetv.py`:**
   - `live_on(cfg, dest)`: `((cfg.get(dest) or {}).get("live_enabled")) is True`.
   - `_live_snapshot(cfg, lineup_id)`: rows = `[(str(ch.get("id")), number, name) for ch, number, name in output.numbered(cfg, lineup_id)]` (lazy import inside, cf. `channels_dvr._snapshot`); `rows_hash = sha256(repr(rows).encode()).hexdigest()`; stamps = `(mtime, size)` of the Phase 0 cache files (`cache/xmltv-prog-<id>.xml` per spec; livetv M3U stamp likewise) or `None` when absent; `"base_url"` stripped like `channels_dvr._snapshot`.
   - `class LiveSyncer` mirroring `Syncer` member-for-member: `__init__` sets `_state_lock`, `_wake`, `_due`, `_running`, `baseline`, `results`, `_owed`; `_mark_all(store.get())` in a try/except-log (opted lineups only, via `dest_lineups` + `live_on`). `register()` appends `on_change` to `store.listeners`, returns `self`. `on_change(old_cfg, new_cfg)` sets `_due = monotonic() + debounce`, wakes. `request()` = `on_change(None, None)` with due=now (used by `App.on_refresh` and Sync-live-now; cf. `self.dvr.on_change(None, None)` at `server.py:498`). `_run`: wake-wait `tick_seconds` → `sync_all(tick=True)`; on wake, drain debounce loop exactly as `Syncer._run`. `busy()`, `stop()`, `last_result()` copied in shape.
   - `_sync_all(tick=False)`: cfg via `store.get()`; `if not live_on(cfg, dest): return` (pause — baselines kept, **no deletes**). Opted ids from `dest_lineups`. Lineups in baseline but no longer opted: if the lineup id is **gone from cfg entirely** → `connector.remove(id)` best-effort (log, never raise; ids come from connector state since the block is gone), then pop baseline/owed/results; if the lineup still exists but its block was stripped → pop baseline only, hands off (unknown provenance, DVR precedent). Per opted lineup call `_sync`; each pass tracks `refreshed` so `self.xmltv_refresh(cfg)` runs **at most once**, before the first actual provision in the pass.
   - `_sync(cfg, lineup_id, force=False, tick=False)`: under `self.lock`; `old is None and not force` → remember baseline, return `None` (first sight, DVR mirror). Changed = `force` or snapshot differs (hash/stamps/base_url) or lineup in `_owed`. Unchanged → return `None` with **zero connector calls**. Changed → ensure pass refresh → `connector.provision(lineup_id)`; success: baseline = new, `_owed.discard`, `results[id] = {"at": iso, "ok": True, "error": "", "created": …}`; `JellyfinError`/Exception: `results[id] = {"at": iso, "ok": False, "error": str/exc.message}`, `_owed.add(id)`, baseline untouched. Never raises.
   - `add(lineup_id)`: under lock; `xmltv_refresh` first; `before = baseline.get(id)`; try `connector.provision` → `mark_synced` (baseline = fresh snapshot) → results ok → return provision dict; except: if the block is now present and `before is None`, `baseline[id] = {}` (empty: next pass retries whole, DVR `Syncer.add` mirror), re-raise.
   - `sync_now(lineup_id)`: validate lineup exists (`JellyfinError("unknown lineup %s", 404)` mirror), `_sync(force=True)`, return `last_result` (or the result when non-None, DVR semantics).
   - `forget(lineup_id)`: pops baseline/owed/results (Remove route, Task 4).
   - `summary()`: `{"enabled": live_on(cfg, dest), "lineups": [opted ids], "served": [ids with block], "last_sync": latest results at | None, "error": <first failing result error or "">, "syncing": busy(), "shadowed": any state shadowed}` — no HTTP.
3. **Wire `main.py`:** `start_live_sync(store, dest, connector)` mirroring `start_dvr_sync` (try/import/log/None). After the existing jellyfin/emby loop (`main.py:271`, which already does `store.listeners.append(server.on_config)` + `setattr(app, dest, server.start())`): `app.jellyfin_live = start_live_sync(store, "jellyfin", app.jellyfin) if app.jellyfin else None` (same Emby). Shutdown: stop both syncers beside the `for server in (app.jellyfin, app.emby): server.stop()` block (`:343`).
4. **Wire `server.py`:** `App.__init__` gains `self.jellyfin_live = None` / `self.emby_live = None` beside `:275`. `on_refresh` (`:492`): beside the `self.dvr.on_change(None, None)` block, for each live syncer `try: live.on_change(None, None) except: log` (never break a refresh).
5. Tests: baseline diff → `provision` exactly once, `xmltv_refresh` exactly once per pass even with two changed lineups; unchanged snapshot → zero connector calls and zero refreshes; force (`sync_now`) provisions despite unchanged snapshot; connector raises → result `ok: False`, next `sync_all(tick=True)` retries (owed) even with unchanged snapshot, success clears owed; gate off (`live_enabled` false) → no calls, no removes, baselines kept (flip on → pending change pushes); lineup deleted from cfg → `remove` called once best-effort and a raising `remove` still drops the baseline; block stripped but lineup present → no `remove` call; `add()` partial-failure leaves `{}` baseline so the next pass retries.

**Done when:** tests green; `LiveSyncer` construction copies `Syncer`'s thread/debounce shape with no new thread-per-lineup; a broken connector (raising on every call) never wedges `sync_all`.

## Task 4 — Server routes (`app/server.py`)

**Consumes:** `Handler.ROUTES` DVR entries (`:971`) and handlers `h_lineup_dvr_status/add/sync` (`:4953`), `_dvr()` lazy-create (`:4939`), `_dvr_call` error mapping (`:4946`), `find_lineup`, `_body_object`, `ApiError`/`bad_request`; Task 3 syncer + Task 1 connector.
**Produces:** 10 routes; handler helpers `_live(dest)`, `_live_call(func, *args)`, `_live_overlap(cfg, dest, lineup_id)`; extended `_media_status` with the `live` summary.

1. **Failing tests first** (in `tests/test_live.py`): build `App` over a tmp `ConfigStore`-like double with `app.jellyfin = FakeConnector()`, `app.jellyfin_live = LiveSyncer(store, "jellyfin", fake, start=False, …)` (same pattern `_dvr()` uses for tests), serve via `servermod.make_server(app, "127.0.0.1", 0)` (cf. `main.py:291`), drive with `urllib`. Assert ROUTES regexes compile (`COMPILED`).
2. **ROUTES** after the DVR block: `("GET", r"/api/lineups/([A-Za-z0-9_-]+)/jellyfin", "h_lineup_jellyfin_status")`, POST same → `h_lineup_jellyfin_add`, `POST …/jellyfin/sync` → `h_lineup_jellyfin_sync`, `POST …/jellyfin/remove` → `h_lineup_jellyfin_remove`; Emby ×4; plus `("POST", r"/api/jellyfin/live/sync", "h_jellyfin_live_sync")` and Emby twin (distinct from VOD `h_jellyfin_sync`/`_media_sync`).
3. **Helpers:** `_live(dest)` mirrors `_dvr()`: connector `getattr(self.app, dest)` (None → `ApiError(503, "<Label> live TV is not running")`), syncer `getattr(self.app, dest + "_live")` created `start=False` on first use. `_live_call(func, *args)`: `JellyfinError` → `ApiError(400 if exc.status == 400 else 502, str(exc))` except 401/403 → 400 with the (classified) message preserved; 404 → 404. `_live_overlap(cfg, dest, lineup_id)`: `sorted(set(lineup.channels) ∩ ⋃ dest_lineups(cfg, dest) others' channels, key=str)`.
4. **Handlers** (one dest-generic `_live_status(dest, lineup_id)` etc. + 8 one-line wrappers, mirroring `_media_*`):
   - status: `find_lineup`; out = `{"dest": dest, dest: deepcopy(lineup.get(dest)), "last_sync": syncer.last_result(id), "live_enabled": live_on(cfg, dest), "dest_url_set": bool(settings.url), "base_url_set": bool(server.base_url), "overlap": _live_overlap(...), "in_server": False, "tuner_id": "", "guide_id": "", "programmes_at": None, "shadowed": False, "error": ""}`; if url set + token: `out.update(connector.live_status(id))` (via `_live_call`; `live_status` itself never raises for server problems).
   - add: `find_lineup`; `syncer.add(id)` via `_live_call` (provision's 400 setup errors surface as 400); return `{**result, "overlap": _live_overlap(fresh cfg)}`.
   - sync: clone `h_lineup_dvr_sync` — `find_lineup`, gate check (`ApiError(400, "<Label> live TV is switched off in Settings, Outputs")` when not `live_on`), `result = syncer.sync_now(id)`; `result and not ok` → `ApiError(502, result["error"])`; return result.
   - remove: `find_lineup`; no block and no state id → `bad_request("this lineup is not in <Label> live TV")`; `result = _live_call(connector.remove, id)`; `syncer.forget(id)`; return result. Works while the live gate is off (explicit teardown).
   - global live sync: gate check → `syncer.request()` → `{"requested": True}` (async like `_media_sync`).
5. **`_media_status(dest)`** (`:5279`): after `getattr(self.app, dest).status()`, merge `out["live"] = live.summary()` when the syncer exists else `{"enabled": False, "lineups": [], "served": [], "last_sync": None, "error": "", "syncing": False, "shadowed": False}`. The `app.<dest> is None` fallback dict gains the same `live` default.
6. **Lineup delete hook:** `h_lineup_delete` (`:4931`) — before the mutate, for each dest where the lineup has a block: `try: connector.remove(id) except Exception: log.warning(...)` (best-effort, logged, never blocks the delete; Task 3's pass is the backstop via connector state).
7. Tests: status shape + overlap ids (two lineups sharing channel `2` → `overlap: ["2"]`-valued per cfg id type); add writes block (fake connector) and echoes overlap; add with gate off → 400; sync failure → 502 with the connector message; remove clears block, `forget` ran (subsequent `sync_all` makes no calls), remove-without-block → 400; global live sync → `{"requested": True}` and syncer woken; delete-lineup with a raising connector still returns `{"deleted": id}`; unknown lineup → 404 (existing `find_lineup`).

**Done when:** tests green; `grep -n "h_lineup_jellyfin\|h_lineup_emby" app/server.py` shows symmetric dest-generic handlers; VOD routes untouched.

## Task 5 — UI (`app/web/api.js`, `app/web/pages/settings.js`, `app/web/pages/lineups.js`)

**Consumes:** `dvrBlock` (`lineups.js:230`), `loadDvr` slot/badge painting (`:65`), `dvrModal` (`:416`), `watchCols` (`:214`), `SERVER`/`loadServerStatus`/`syncServer` (`settings.js:691/709/740`), draft init (`:80`), save builder (`:1219`), generic `data-jf`/`data-em` change handlers (`:1093/:1112`); Tasks 3–4 shapes.
**Produces:** api routes/methods below; settings live switches + status lines; lineup live blocks/badges/dialogs.

1. **`api.js`** — routes beside `lineupDvr` (`:102`): `lineupJellyfin: (id) => \`/api/lineups/${enc(id)}/jellyfin\``, `lineupJellyfinSync`, `lineupJellyfinRemove`, Emby twins, `jellyfinLiveSync: () => "/api/jellyfin/live/sync"`, `embyLiveSync`. Methods beside `lineupDvr` (`:325`): `lineupJellyfin(id)` GET 15000, `addLineupToJellyfin(id)` POST `{}` 90000, `syncLineupJellyfin(id)` POST `{}` 90000, `removeLineupJellyfin(id)` POST `{}` 30000 (× Emby); `jellyfinLiveSync: () => post(routes.jellyfinLiveSync(), {})` — names chosen so `serverApi(dest, "LiveSync")` (`api[`${dest}${what}`]`) resolves.
2. **`settings.js` draft:** add `live_enabled: cfg.jellyfin?.live_enabled === true` (× Emby) at `:80`.
3. **Cards** (`:379/:393`): after the VOD `enabled` switch, `<label class="switch"><input type="checkbox" data-jf="live_enabled" …><span>Serve live channels to Jellyfin</span></label>` + faint hint ("Uses the same URL and API key. Add lineups on the Lineups page; switching this off pauses live sync, the tuners stay in Jellyfin."). Card-head gains `<button class="btn btn-sm" data-jflivesync>` beside `data-jfsync` (× Emby `data-emlivesync`).
4. **`loadServerStatus`** (`:709`): when `s.live` present — badge `Live TV: <served.length> of <lineups.length> lineups` (count only when `enabled`, else `Live TV off` badge when lineups exist), `syncing` → existing-style `Syncing live` badge-info pulse, `s.live.error` → bad line under the VOD error, `s.live.shadowed` → warn line: "Another guide provider in {n} covers all tuners and may shadow coax's guide. coax left it alone — scope or remove it in {n}'s dashboard if programs are missing."
5. **Sync-live wiring:** `syncLiveServer(dest)` cloned from `syncServer` (dirty guard, `serverApi(dest, "LiveSync")()`, toast `"{n} live sync started"`, `setTimeout(() => loadServerStatus(dest), 1500)`); click dispatch beside `data-jfsync` handling (`:1135`) for `data-jflivesync`/`data-emlivesync` via `busy(btn, …)`.
6. **Save builder** (`:1226/:1239`): `live_enabled: !!jf.live_enabled` into the sent `jellyfin` object (× Emby). Validation beside the existing `jf.enabled` checks, `warnAt("outputs", …)`: `live_enabled && !jf.url`, and `live_enabled && !jf.api_key && !jfKeySaved() && !jfSignedIn()` → "Connect to Jellyfin first" (Emby: `!keySaved("emby")`); folder checks stay gated on VOD `enabled` only — live needs no folders.
7. **`lineups.js`:** state `let live = { jellyfin: {}, emby: {} };` beside `dvr`/`cols` (`:7`); `loadLive(gen)` after `loadDvr(gen)` in `load()` (`:61`), painting `[data-jellyfin]`/`[data-emby]` slots and `[data-jellyfin-badge]`/`[data-emby-badge]` badges (`In Jellyfin live`/`In Emby live`, `badge-ok`, only when `in_server`) exactly like `loadDvr` (`:65`). `liveBlock(l, dest)` cloned from `dvrBlock`: skeleton → `live_off` faint text ("{Dest} live TV is switched off in Settings…") → `!dest_url_set || !base_url_set` disabled-Add row → error line with dest-specific plain-text mapping → `shadowed` warn paragraph (clone the `guide_refresh_error` warn at `:248`) → provisioning line when `in_server && !programmes_at` → sync text (`Last synced with {Dest} live TV: …` + failed badge) → buttons: Sync now (`data-act="<dest>-sync"`, shown when block exists), Remove (`data-act="<dest>-remove"`, ghost danger, when block exists), primary Add/Update (`data-act="<dest>"`). Card body: two bordered stack divs after `[data-dvr]` (`:286`). Pills row (`:278`): badge spans beside `[data-dvr-badge]`.
8. **`liveModal(l, dest)`** cloned minimal from `dvrModal`: title `Add {l.name} to {Dest} live TV`; body = overlap warn when `status.overlap.length` ("{n} channel(s) — {names via the loaded `channels` list, fallback ids} — are also in another {Dest}-live lineup. {Dest} picks one tuner for guide matching, so some channels may show the wrong programmes there; disjoint lineups are fine."), one explainer line (coax numbers + coax guide; auto-syncs; Remove deletes only coax's tuner/guide in {Dest}); no option fields. Save → `api.addLineupTo<Dest>` → toast (provisioning note when `!programmes_at`) → `load()`. `onClick` (`:312`): `<dest>` → modal; `<dest>-sync` → `busy` + toast + `loadLive`; `<dest>-remove` → `confirmDialog({danger: true, message: "coax deletes the tuner and guide it made in {Dest} for this lineup. Channels in coax stay."})` → api → `load()`. `watchLive(l, dest)` cloned from `watchCols` (2 s poll, max 60, `pageGen` guard): while `in_server && !programmes_at`, repaint slot/badge.
9. **Unit tests** (`tests/test_ui_pages.py`, existing `run()` + `lineups_fn()` extraction, cf. `test_owed_guide_refresh_shows_on_the_lineup_card` `:573`): `liveBlock` renders shadow warning + `data-pop` escaping only when `shadowed`; `live_off` text; provisioning line; settings source assertions: `data-jf="live_enabled"`/`data-em="live_enabled"` present, `live_enabled: !!jf.live_enabled` in the save payload builder, `data-jflivesync` handler wired; api.js route strings present.
10. **Manual Playwright verification** (AGENTS.md; no JS harness in CI — this is the gate, recorded with screenshots): real Jellyfin + Emby with API keys → Settings: toggle *Serve live channels*, Save, reload (persists; VOD switch untouched) → Lineups: blocks resolve from skeleton; Add on a lineup overlapping another opted lineup (dialog warns, names listed) → tuner+guide appear in the server dashboard, channels numbered as in coax, programmes present → rename a channel → appears in the server within ~10 s → *Sync live now* after a forced server-side rename of coax's tuner (drift repaired by upsert, same Id) → seed an all-tuners provider → shadow warning shows, coax provider still scoped → Remove (confirm) deletes only coax's pair → gate off → lineup block says paused, objects remain in the server, Sync-now hidden/absent. Probe gates J1/J3 (Jellyfin) and E1/E3/E6/E7 (Emby) from the spec research notes are confirmed here, not in unit tests.

**Done when:** ui_pages tests green; Playwright checklist passes on both servers; screenshots filed with the PR.

## Task 6 — README + settings reference

**Consumes:** final copy/behavior from Tasks 1–5; spec UI §README.
**Produces:** docs only, no code.

1. TOC: add `Live TV in Jellyfin` / `Live TV in Emby` after the existing Jellyfin/Emby on-demand sections.
2. `## Live TV in Jellyfin`: one-click per-lineup Add from the Lineups page (same URL/API key as on demand; needs an **API key** — Quick Connect user tokens may not manage Live TV); the separate *Serve live channels* switch; what coax makes (one M3U tuner “coax <lineup>”, unlimited tuners + stream sharing, one XMLTV guide scoped to that tuner — coax numbers and coax guide data only, Jellyfin's own guide never used for coax channels); enable Live TV for your Jellyfin users in the dashboard (coax documents, does not do it); overlapping-lineups warning and what to do (split lineups); **Base URL change re-provisions and can orphan existing Jellyfin timers/recordings** — re-check scheduled recordings after changing it; switching the live switch off pauses (objects stay); Remove deletes only coax's tuner+guide.
3. `## Live TV in Emby`: same shape; plus the once-stated licensing fact — “coax provisions tuner and guide with the API key, but Emby only honors timers/recordings with Emby Premiere (single timers are cancelled and series timers not created without it); scheduling stays in Emby's dashboard — coax does not write timers.” No in-product warnings (maintainer call).
4. Settings-reference rows: `jellyfin.live_enabled`, `emby.live_enabled` beside the existing on-demand rows; lineup config note: `lineups[].jellyfin` / `lineups[].emby` blocks `{tuner_id, guide_id, name, added_at}` (presence = opted in). Inline Settings card copy already matches (Task 5 hints).
5. No compose/volume changes this phase — state that explicitly so the README-embedded compose copies stay byte-identical (embeds test unaffected).
6. Run the repo CI test command (`.github/workflows/tests.yml`) — full suite, including docs/embeds tests if present.

**Done when:** README sections + rows landed; full suite green; a fresh reader can provision, recognize the shadow/overlap warnings, and remove cleanly from the docs alone.

---

## Sequencing notes

Tasks 1 → 2 → 3 → 4 → 5 → 6 in order (same change, per spec phasing; Emby rides Jellyfin's). Task 3's syncer is connector-agnostic, so its tests run against the fake from the start. Phase 0 must land first (documents, registry, cfg flags); if any Phase 0 helper name differs from the assumptions above, the adjustment is confined to the import lines in `app/livetv.py` and Task 5's status keys — call it out in the PR description rather than silently adapting.
