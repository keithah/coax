# Channels DVR admin expansion Implementation Plan

> **For-agentic-workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Expose the already-probed Channels DVR admin surface in coax, in spec order — read surfaces → maintenance PUTs → client-settings writes → backup writes — behind a new stateless `app/dvradmin.py`, coax JSON routes under `/api/dvr/*`, and sections in the Settings → Outputs Channels DVR card. Every write is individually maintainer-verified once against `.10` (Channels DVR at `:8089`) before the UI enables it.

**Architecture:** New module `app/dvradmin.py` holds all DVR admin logic (reads, maintenance allowlist, client writes, backup writes + restore bounce handling) as functions taking `cfg` and an injectable `call`. `app/server.py` gains thin handlers mirroring `h_dvrmon_*`, plus two deliberate exceptions to the JSON handler pattern: backup download streams bytes and backup restore-upload accepts multipart. The web UI adds helpers in `app/web/api.js` and admin sections inside the existing Outputs DVR card in `app/web/pages/settings.js`; the tuning applies to no config draft and saves nothing through Settings save.

**Tech Stack:** Python 3.13 stdlib (`Dockerfile:6-7`, `python:3.13-slim-trixie 3.13.18`), existing `requests` via `channels_dvr._call`, plain ES modules, `unittest` against the fake DVR in `tests/test_dvr.py`. No new dependency; `cgi` is gone in 3.13, so multipart uses a minimal stdlib-only boundary parser (Task 4).

**Spec:** `docs/superpowers/specs/2026-12-14-multi-backend-live-design.md`, “Channels DVR admin expansion (probe-led)” (lines 489–563). All endpoint shapes below are the Dec 14 live/bundle captures from that section; reads were live-confirmed, writes are bundle-exact and each gets the manual verification step in its task.

## Global Constraints

- Consume, never fork, the existing DVR call layer (exact signatures in Interfaces). Every `dvradmin` function calls `require_on(cfg)` first; DVR failures surface as `DvrError` with its status passed through (400 = coax setup/validation/confirm, 502 = DVR side).
- No generic proxy: there is no `/api/dvr/proxy/<path>` route and no route that forwards a browser-supplied DVR path. Maintenance actions are a closed allowlist; backup names are validated; the restore re-enable path always comes from a pre-restore `GET /dvr` on the same DVR, never from the browser.
- `{confirm: true}` for restore/delete/upload and `guide-force` is enforced server-side in `dvradmin` (raising `DvrError(..., 400)`), not only by a UI dialog. A missing/wrong confirm makes no DVR call.
- `DELETE /dvr/guide` is excluded (spec lines 524–525) and pinned unreachable by test (Task 2). The existing `channels_dvr.force_guide()` (`PUT /dvr/guide?force=true`) is untouched — it is not this excluded DELETE.
- One commit per task, repo style (`DVR admin: …`). Offline tests only (`FakeDvr`); `.10` manual steps are maintainer gates, not CI.
- Admin UI state is never part of the Settings draft/save (`settings.js` `save()` at `app/web/pages/settings.js:1203` writes config only). Admin buttons are `type="button"` and fetch independently; a failed admin read shows a per-section callout, never breaks the config form.
- Client ids, setting keys, values, and backup names from the browser are untrusted data: every path segment is `urllib.parse.quote(..., safe="")`-built, every query via `urlencode`, types/lengths validated before any DVR call (mirroring `h_dvrmon_stop`’s key check, `app/server.py:3455-3457`).

## Review Focus

1. **Restore bounce:** `PUT /backups/restore` stops the Channels DVR server and leaves it disabled (spec lines 506–510). Review the re-enable sequence (capture `path` → PUT → tolerate the dropped answer → setup-variant `POST /dvr {"path": …}` → poll `GET /dvr` until back), the bounded `still-down` outcome, and the UI copy that tells the user to re-enable manually in DVR Settings → General instead of claiming success.
2. **Empty-string PUT vs DELETE inversion:** setting value `""` is a bare PUT with no value segment; value `null` is DELETE (restore inheritance) (spec lines 539–541). Review that `""` is never sent as DELETE and `null` is never sent as a bare PUT, in code and in the pinned URL-shape tests; the UI labels “Set empty” and “Restore default/inherit” as separate actions.
3. **Prune trashing wrong ids:** `PUT /dvr/pruner/deleted {"ids": […]}` → `{pruned: […]}`; ids not in `pruned` are files that reappeared and must be reported, not retried or trashed again (spec lines 514–517). Review list→confirm→send→reconcile (`pruned` / `not_pruned`) and that only ids from the just-listed missing-content read can be sent.
4. **366 stale clients:** `/dvr/clients/info` returned 366 entries including stale ones live (spec lines 533–535). Review connected/recent-first ordering, the collapsed “not connected” group in the UI, and search-across-all behaviour so the default view stays usable.
5. **`DELETE /dvr/guide` exposure:** highest-risk endpoint on the DVR page, excluded in v1 (spec lines 524–525). Review the allowlist scan test and route test pinning it unreachable by any action name.

## Interfaces

### Consumes (verified against code)

```python
# app/channels_dvr.py:218, 37-38
_call(cfg, method, path, body=None, timeout=TIMEOUT=10, missing_ok=False)
#   -> parsed JSON, or text, or None for 404 when missing_ok; raises DvrError
#   a request that got no answer raises DvrError with .unanswered = True (:223-225) — restore relies on this
DvrError(message, status=502)   # app/channels_dvr.py:57-62; .message and .status attributes
require_on(cfg) -> url          # app/channels_dvr.py:141-145 (dvr_url(cfg) :128-132; is_on(cfg) :135-138)
REFRESH_TIMEOUT = 30            # app/channels_dvr.py:38 — long PUTs (guide-force)
```

- `app/dvrmon.py:40` — `PATHS["clients"] == "/dvr/clients/info"` (the admin clients list reads the same endpoint; `dvradmin` defines its own constant and a test pins equality). `Monitor`’s injected `dvr(method, path)` (`app/dvrmon.py:269`, `lambda m, p: channels_dvr._call(cfg(), m, p, timeout=5)`) is **not** reused: it has no body and a fixed 5 s timeout. `dvradmin` calls `_call(cfg, …)` directly. `Monitor.job_action(job_id, op)` (`app/dvrmon.py:450`) is the behavioural model for allowlist+validate-then-call, not a code dependency.
- `app/dvr_collections.py` — the `call=None` injection pattern (`call = call or channels_dvr._call` in `sync`/`new_record`); `dvradmin` functions take `call=None` the same way. Its PUT guardrail is Task 6’s subject: docstring `app/dvr_collections.py:14,17` and bodies `{"items": items}` at `:203,218,279,441`.
- `app/server.py:917-921` — DVR routes table (`h_dvrmon_get/stop/job/history/art`); `:3433-3440` `_dvrmon()` helper (lazy import, `MonitorError → ApiError`); `:3461-3466` `h_dvrmon_job(op)` (the `/api/dvr/jobs/<op>` style client writes mirror); `:222-225` in `app/web/api.js` are the `dvrMonitor/dvrStopPlayback/dvrJob/dvrHistory` helpers to sit beside.
- `app/server.py:45` `MAX_BODY = 16 MiB`; `:1237-1260` `_body()`/`_body_object()` are JSON-only; `:1201-1204` the dispatch gate rejects non-`application/json` bodies with 415. Multipart (Task 4) needs one exact-route exemption there. `:3493-3520` `_dvr_art_fetch` is the *buffering* pattern to explicitly not copy for backup download (it accumulates the whole body under `ART_MAX`); `:1219-1224` `_send_bytes` chunking and `:1700` `shutil.copyfileobj` are the streaming precedents; `:1502` `_stream_socket()` raises the socket timeout for streaming handlers.
- `tests/test_dvr.py:25-155` `FakeDvr` (records `(method, path, body, UA)` at `:46`, `answer(method, path, body)` dispatch, `calls()` at `:149-151`); `DvrTestCase` at `:181-194`; `RouteTests` HTTP harness at `:1138-1160`. All new tests extend `FakeDvr.answer()` and add classes in this file — no second fake.

### Produces — `app/dvradmin.py`

```python
# reads (Task 1)
backups_list(cfg, call=None)      # -> {"backups": [{"name","time"}], "path", "last_backup"}
clients_list(cfg, call=None)      # -> {"clients": [raw…connected/recent-first], "total": int}
client_settings(cfg, cid, call=None)  # -> flat {dotted.key: "value"}; cid may be "global"
trash_list(cfg, call=None)        # -> raw list passthrough
missing_content(cfg, call=None)   # -> raw list passthrough
frames_status(cfg, call=None)     # -> raw passthrough

# maintenance (Task 2)
MAINTENANCE                       # action -> (method, path, needs_confirm)
maintenance(cfg, action, confirm=False, ids=None, call=None)
prune_missing(cfg, ids, call=None)  # -> {"requested": [..], "pruned": [..], "not_pruned": [..]}

# client writes (Task 3)
set_client_setting(cfg, cid, key, value, call=None)  # value str; "" = bare PUT; None = DELETE
rename_client(cfg, cid, alias, call=None)
remove_client(cfg, cid, confirm=False, call=None)
copy_settings(cfg, src, dst, call=None)    # -> {"applied": [keys], "failures": [{"key","error"}]}
reset_settings(cfg, cid, call=None)        # -> {"reset": [keys], "skipped": [keys], "failures": […]}
set_sidebar(cfg, cid, items, call=None)            # items: list[str], ≤ 15
set_channelcollections(cfg, cid, slugs, call=None) # slugs: list[str]

# backups (Task 4)
backup_create(cfg, call=None)
backup_delete(cfg, name, confirm=False, call=None)
backup_restore(cfg, name, confirm=False, call=None, poll=RESTORE_POLL, timeout=RESTORE_TIMEOUT)
backup_restore_upload(cfg, fileobj, filename, confirm=False, call=None, poll=…, timeout=…)
backup_download_request(cfg, name)  # -> (url, headers) for the server streaming handler; raises DvrError
parse_multipart(stream, content_length, boundary)   # -> (fields: dict, parts: dict[name -> (filename, TemporaryFile)])
```

An injected `call` must accept the full `_call` signature including `timeout=`/`missing_ok=` keywords.

### Produces — routes (`app/server.py`, beside `:917-921`; handlers `h_dvradm_*` after `h_dvrmon_art`, via a `_dvradm()` helper mirroring `_dvrmon()` at `:3433-3440` but mapping `DvrError → ApiError(exc.status, exc.message)`)

| Route | Handler | Returns |
| --- | --- | --- |
| `GET /api/dvr/backups` | `h_dvradm_backups` | `backups_list()` |
| `GET /api/dvr/clients` | `h_dvradm_clients` | `clients_list()` |
| `GET /api/dvr/clients/<cid>/settings` | `h_dvradm_client_settings(cid)` | flat dict |
| `GET /api/dvr/trash` | `h_dvradm_trash` | raw list |
| `GET /api/dvr/missing` | `h_dvradm_missing` | raw list |
| `GET /api/dvr/frames` | `h_dvradm_frames` | raw |
| `POST /api/dvr/maintenance/<action>` | `h_dvradm_maintenance(action)` | `{"ok", "action", "result"}` or prune reconcile |
| `POST /api/dvr/clients/(rename\|remove\|setting\|copy\|reset\|sidebar\|channelcollections)` | `h_dvradm_client_op(op)` | per-op dict |
| `POST /api/dvr/backups/create` | `h_dvradm_backup_create` | `{"ok": true}` |
| `GET /api/dvr/backups/download?name=` | `h_dvradm_backup_download` | streamed zip (non-JSON, returns `None`) |
| `POST /api/dvr/backups/delete` | `h_dvradm_backup_delete` | `{"ok": true}` |
| `POST /api/dvr/backups/restore` | `h_dvradm_backup_restore` | `{"ok", "state": "up"\|"still-down", …}` |
| `POST /api/dvr/backups/restore/upload` | `h_dvradm_backup_upload` | same shape, multipart in |

### Task 1: `app/dvradmin.py` reads

**Files:** Create `app/dvradmin.py`; Modify `app/server.py` (routes + `h_dvradm_*` reads + `_dvradm` helper), `app/web/api.js` (read helpers after `dvrHistory`, `app/web/api.js:225`); Test `tests/test_dvr.py` (`FakeDvr` branches + `DvrAdminReadTests`, `RouteTests` additions).

New module, justified in one line (also the module docstring’s first paragraph): `channels_dvr.py` owns source sync state (Syncer baselines/locks) and `dvrmon.py` owns the 10 s polling monitor with a 2-arg injected callable — admin is stateless request/response over `_call(cfg, …)`, so it gets its own module instead of tangling either lifecycle.

- [ ] Extend `FakeDvr.answer()` (`tests/test_dvr.py:80-147`) with admin read branches: `GET /dvr` (add `path`/`last_backup` to the existing `:127-128` answer), `GET /backups?Path=…&stats=false`, `GET /dvr/clients/info`, `GET /dvr/clients/settings/<cid>`, `GET /dvr/files?deleted=1…`, `GET /dvr/pruner/deleted?raw=false`, `GET /dvr/frames?scope=detected`. Extend `FakeDvr.Handler._handle` minimally for Task 4’s binary/multipart routes now (record raw body/headers; JSON otherwise) so later tasks don’t revisit it.
- [ ] Write failing tests first (`DvrAdminReadTests(DvrTestCase)`): backups uses `Path=<dvr.path>/Database` + `stats=false` (assert via `parse_qs` on the recorded path) and maps `[{Name,Time}]` → `[{name,time}]` plus `last_backup`; clients sorts connected-first then `seen_at` descending (missing `connected` counts as not connected) and reports `total`; `client_settings("global")` and a normal cid return the flat dict, a `null` answer for an unknown cid raises `DvrError` 404 explicitly (an all-defaults known client returns `{}`); trash/missing/frames pass through raw; every function with the DVR switched off raises the `require_on` 400 and records no request.
- [ ] Implement `app/dvradmin.py` reads: `require_on(cfg)` first in each; path building only via `quote(seg, safe="")` / `urlencode`; `backups_list` does `GET /dvr` → `path.rstrip("/") + "/Database"`; `CLIENTS_PATH` constant pinned by test to `dvrmon.PATHS["clients"]`. No caching — admin reads are on-demand per click (the monitor keeps its own cache; do not read through it).
- [ ] Routes + handlers in `app/server.py`; helpers `dvrBackups/dvrClients/dvrClientSettings/dvrTrash/dvrMissing/dvrFrames` in `app/web/api.js` mirroring `dvrHistory` (`app/web/api.js:222-225`, long timeouts like `lineupDvr`’s 15 s).
- [ ] Run `python3 -m unittest tests.test_dvr` — new classes green, existing classes untouched.
- Manual verification: none (reads were live-confirmed Dec 14, spec lines 495–497; the maintainer spot-checks the raw routes against `.10` during Task 5’s UI pass).

### Task 2: Maintenance allowlist + prune reconcile

**Files:** Modify `app/dvradmin.py`, `app/server.py` (`POST /api/dvr/maintenance/<action>`), `app/web/api.js` (`dvrMaintenance`); Test `tests/test_dvr.py`.

- [ ] Failing tests first: each allowlist action issues exactly its captured `(method, path)` and nothing else (assert `fake.calls()`); `guide-force` without `confirm=True` raises 400 with zero recorded requests; unknown actions (`guide-delete`, `delete-guide`, `../dvr/guide`, `""`) raise 400 with zero requests; **pin the exclusion**: scan `MAINTENANCE.values()` asserting no `("DELETE", "/dvr/guide")` entry exists, and a route-level `POST /api/dvr/maintenance/delete-guide` answers 400 with no `DELETE` recorded by the fake; `prune_missing` with ids `[a,b,c]` and fake answer `{"pruned": ["b"]}` returns `pruned=[b]`, `not_pruned=[a,c]` (order preserved); empty/non-list/non-string ids → 400, no call; dedupe preserves first-seen order.
- [ ] Implement the allowlist exactly as captured (spec lines 512–523), in spec build order (guide-fetch first, prunes last):

  ```python
  MAINTENANCE = {
      "scan":          ("PUT", "/dvr/scanner/scan", False),
      "prune-imports": ("PUT", "/dvr/scanner/imports/prune", False),
      "reindex":       ("PUT", "/dvr/database/reindex", False),
      "movieinfo":     ("PUT", "/dvr/movieinfo/update", False),
      "fingerprint":   ("PUT", "/dvr/fingerprint", False),
      "guide-fetch":   ("PUT", "/dvr/guide", False),
      "guide-force":   ("PUT", "/dvr/guide?force=true", True),   # confirm: discards cached guide
      "virtual":       ("PUT", "/dvr/lineups/X-VIRTUAL", False),
      "logos":         ("PUT", "/dvr/guide/stations", False),
      "frames":        ("PUT", "/dvr/frames?scope=detected", False),
      "clear-cache":   ("DELETE", "/dvr/cache", False),
      "prune-deleted": ("PUT", "/dvr/pruner/deleted", False),    # special: needs ids, see prune_missing
  }
  ```

  `maintenance()` looks up the closed dict (unknown → `DvrError` 400, no call), enforces `confirm` where flagged, uses `timeout=REFRESH_TIMEOUT` for `guide-force`, and returns `{"ok": True, "action": …, "result": <raw>}` (raw may be `true`/text — `_call`’s passthrough). Completion is *not* tracked: v1 returns on accept and the UI copy says “started — watch DVR activity/Status”, per spec line 512 (`GET /dvr` `.activity` polling stays display-only via the existing monitor). `prune_missing()` is the only body-bearing entry.
- [ ] Route `POST /api/dvr/maintenance/([a-z-]+)` → `h_dvradm_maintenance(action)` reading `{confirm, ids}` via `_body_object()`; `api.js` helper `dvrMaintenance(action, body = {})`.
- [ ] Run `python3 -m unittest tests.test_dvr`.
- [ ] **Manual verify once against `.10` with maintainer (gate before Task 5 enables any button):** trigger `guide-fetch` the bundle’s way (maintainer clicks Fetch Guide Updates in DVR web UI, then the same via coax route; match in DVR activity), then one sacrificial missing-content item through list → coax `prune-deleted`, confirming it lands in DVR Trash and a “reappeared file” case reports `not_pruned`. Other actions stay button-less until clicked through here once each — record which were verified in the commit/PR description; unverified actions get no UI in Task 5.

### Task 3: Client writes

**Files:** Modify `app/dvradmin.py`, `app/server.py` (one regex route, `h_dvradm_client_op(op)`, mirroring `h_dvrmon_job` at `app/server.py:3461-3466`), `app/web/api.js`; Test `tests/test_dvr.py` (+ `FakeDvr.fail_paths` substring hook for per-key failures).

- [x] Build-time check DONE (Dec 14 re-capture, bundles byte-identical to the first probe): the reset filter is **structural** — the DVR UI's reset deletes only keys present in its catalog; `serverside.navigationitems` and `serverside.channelcollections` are skipped because they are non-catalog direct-bound controls, NOT because of a `serverside.` prefix rule. Other `serverside.*` keys (`sourcelist`, `labelblocklist`, `labelallowlist`) ARE catalog keys and ARE reset. Implement reset exactly so: delete every currently-set **catalog** key; skip exactly those two keys (narrow constants, not a prefix). Record in commit message.
- [ ] Failing tests pinning exact URL shapes from `FakeDvr.requests` (`tests/test_dvr.py:46,149-151`):
  - `set_client_setting(cfg, "cid1", "foo.bar", "a/b c&d")` → `PUT /dvr/clients/settings/cid1/foo.bar/a%2Fb%20c%26d` (value `quote(..., safe="")`; key dotted segment raw; cid quoted);
  - value `""` → `PUT /dvr/clients/settings/cid1/foo.bar` — bare PUT, **no trailing slash/segment**;
  - value `None` → `DELETE /dvr/clients/settings/cid1/foo.bar`;
  - non-string/non-None value (`int`, `bool`, list), key containing `/`, empty cid → `DvrError` 400, zero recorded requests;
  - `rename_client` → `PUT /dvr/clients/info/<cid>/alias {"Alias": alias}` (bundle-ruled Dec 14: `ClientPlatformIcon-C58PeM--.js` rename mutation uses `/alias`; the earlier `PUT …/info/<cid>` shape in this plan was wrong — spec was right); `remove_client` without confirm → 400/no call, with confirm → `DELETE /dvr/clients/info/<cid>`;
  - `copy_settings` with one key forced to fail (`fail_paths`) still applies the rest and returns `applied` + `failures: [{key, error}]` (allSettled semantics — never raises for a per-key failure; only a failed source GET raises);
  - `reset_settings` DELETEs catalog keys (incl. catalog `serverside.*` keys like `serverside.sourcelist`), reports exactly `serverside.navigationitems` + `serverside.channelcollections` in `skipped` with no DELETE recorded for them, collects per-key failures likewise;
  - `set_sidebar` with 16 items → 400/no call; 2 items → value `"item1,item2"` on key `serverside.navigationitems`; empty list → bare-PUT `""` (still not DELETE); item containing `,` → 400. `set_channelcollections` same shape on `serverside.channelcollections`, slugs deduped in order.
- [ ] Implement in `app/dvradmin.py`: validators `_cid` (non-empty, ≤128, no `/\`/`\0`, not `.`/`..`; `"global"` passes), `_key` (non-empty, ≤200, no `/` or whitespace/control), `_backup_name` is Task 4. `set_client_setting`: `value is None` → DELETE; `value == ""` → PUT with path ending at the key (build the bare path explicitly — never `path + "/" + quote("")`); else PUT `…/<key>/<quote(value, safe="")>`. Loops (`copy_settings` over `sorted(source_settings)`, `reset_settings` over the client’s current keys) catch `DvrError` per key and continue.
- [ ] Route `POST /api/dvr/clients/(rename|remove|setting|copy|reset|sidebar|channelcollections)` → one handler dispatching on `op` (the `/api/dvr/jobs/<op>` style). `setting` body must distinguish *absent* `value` from `null`: require `"value" in body` (and `"key" in body`) else 400 — `body.get("value")` alone would conflate missing with DELETE. Helpers in `api.js`: `dvrRenameClient`, `dvrRemoveClient`, `dvrSetClientSetting(cid, key, value)` (`JSON.stringify` keeps `null` vs `""` distinct), `dvrCopyClientSettings`, `dvrResetClientSettings`, `dvrSetSidebar`, `dvrSetChannelCollections`.
- [ ] Run `python3 -m unittest tests.test_dvr`.
- [ ] **Manual verify once against `.10` with maintainer (gate):** on the maintainer’s own client — rename, set one harmless cosmetic setting, set it empty (confirm in the Channels app it shows empty, not inherited), restore inheritance (DELETE), copy global→client, reset (confirm sidebar survives reset), sidebar ≤15 round-trip; remove-client is verified **last**, on a stale sacrificial client only. No client-write button ships in Task 5 for anything not verified here.

### Task 4: Backups writes (create / download / delete / restore / upload)

**Files:** Modify `app/dvradmin.py`, `app/server.py` (streaming download handler, multipart exemption + handler), `app/web/api.js`; Test `tests/test_dvr.py` (fake raw/multipart recording from Task 1; parser unit tests with synthetic bodies).

- [ ] Failing tests first:
  - create → `POST /backups` no body; delete without confirm → 400/no call, with confirm → `DELETE /backups?` + `urlencode({"Name": name})` (capital `Name`, per spec line 505); names with `/`, `..`, empty → 400/no call.
  - download (route test through real coax server + fake): response bytes equal the fake’s zip bytes streamed in chunks, `Content-Disposition: attachment` carries the name, and the handler never holds the whole body (assert via a fake `iter_content`-style generator in the unit test for `backup_download_request` + server test with a >256 KiB body proving chunked writes complete). Unknown name (fake 404) → coax 502 JSON, not a partial file.
  - restore bounce (fake state machine: `PUT /backups/restore` sets `up=False` and drops/answers 200; `GET /dvr` → 503 while down; `POST /dvr` sets `up=True`): assert call order `GET /dvr` (path captured) → `PUT /backups/restore {"Name": …}` → `POST /dvr {"path": <captured>}` → poll `GET /dvr` until up, result `{"ok": true, "state": "up"}`; variant where the PUT answer is lost (`_call` raises `unanswered` `DvrError`) still proceeds to re-enable; variant where the DVR never comes up (small injected `timeout`/`poll=0`) returns `{"ok": false, "state": "still-down", "path": …}` and never raises; a second concurrent restore → 409 (module lock).
  - upload: multipart round-trip — coax test client posts a real `multipart/form-data` body (field `file`, filename with spaces, binary payload containing `\r\n--<boundary>X` and boundary bytes mid-line) → fake records upstream `POST /backups/restore/upload` whose body contains the exact payload bytes and filename; missing `confirm=true` field → 400 and fake sees nothing; `Content-Length` over the cap → 413; `parse_multipart` unit tests cover those payloads plus empty text fields and a truncated body → `DvrError`/parse error, no partial upstream call.
- [ ] Implement `backup_create` (`POST /backups`, `timeout=120`), `backup_delete`, and `backup_download_request(cfg, name) -> (url, filename)` where `url = dvr_url(cfg) + "/backups/download?" + urlencode({"name": name})` (lowercase `name`, spec line 504). Server handler `h_dvradm_backup_download`: `_stream_socket()` first, `requests.get(url, stream=True, timeout=(10, 120), allow_redirects=False)` lazily imported (the `_dvr_art_fetch` import style, `app/server.py:3499`), non-200 → `ApiError(502, …)` before any body byte, else headers (`application/zip` or DVR’s type, `Content-Disposition`, `Cache-Control: no-store`, `Content-Length` only if the DVR sent one) then `iter_content(256*1024)` → `wfile.write`+`flush`, `BrokenPipeError`/`ConnectionResetError` logged at debug and swallowed. Explicitly not `_dvr_art_fetch`/`_send_bytes`: both buffer the full body (art caps at `ART_MAX`).
- [ ] Restore: `backup_restore` (and the shared tail of `backup_restore_upload`) under a module-level `_RESTORE_LOCK` (non-blocking acquire → `DvrError(…, 409)`):
  1. `before = _call(GET /dvr)`; `before_path = before["path"]` (missing → `DvrError` 502, before any PUT — never PUT blind);
  2. `PUT /backups/restore {"Name": name}` — an `unanswered` `DvrError` is the expected bounce, proceed; any other `DvrError` propagates (restore refused, server presumed still up);
  3. `_wait_up(...)`: poll `GET /dvr` every `RESTORE_POLL = 3.0` s up to `RESTORE_TIMEOUT = 300` s (injectable `poll`/`timeout`/`sleep`/`clock` for tests); on the first failed poll, post the re-enable **once**: `POST /dvr {"path": before_path}` (the setup-flow variant, spec lines 507–509 — justified because plain restore leaves the server stopped/disabled, and this is the bundle’s own re-enable flow; the path is the captured one, never user input). Poll result, not the POST’s answer, decides `up` vs `still-down`.

  UI copy (Task 5) for `still-down`: “Channels DVR has not come back yet. Open Channels DVR → Settings → General and turn the server back on (its folder was `<path>`).” Route returns HTTP 200 with `ok: false` — a bounce that may still complete is not a 502.
- [ ] Upload: server handler for `POST /api/dvr/backups/restore/upload` — exempt exactly this route from the JSON content-type gate (`app/server.py:1201-1204`); require `Content-Length` (missing → 400; chunked unsupported), cap `BACKUP_UPLOAD_MAX = 2 GiB` (413 beyond — confirm the order of magnitude with the maintainer at the manual gate; backups are whole-database zips). `parse_multipart` in `dvradmin`: boundary from the `Content-Type` header (unquote, missing → `DvrError` 400); stream-read in 256 KiB chunks keeping an unresolved tail of `len(boundary) + 4` bytes, splitting only on `\r\n--<boundary>` followed by `\r\n` or `--`; part headers capped at 8 KiB; file parts spool to `tempfile.TemporaryFile()` (payload never fully in RAM), text fields collected (`confirm` must be `"true"` before any upstream call). Then `backup_restore_upload`: capture `before_path`, then POST the spool STREAMING via `_upload_stream` (a generator framing one `file` part, `requests.post(..., data=body, timeout=(10, 300))`) — never `files={...}`/a whole-body bytes copy, which would buffer a near-2 GiB backup in RAM despite the plan's streaming requirement — not `_call` (JSON) — non-2xx → `DvrError` 502 with truncated text; success → same `_wait_up` tail as restore. Close spools in `finally`. There is no existing multipart handling in `server.py` (no `boundary`/`multipart` matches) and stdlib `cgi` was removed in 3.13 — hence the minimal parser, unit-tested above.
- [ ] Routes + `api.js`: `dvrBackupCreate`, `dvrBackupDownloadURL(name)` (plain anchor href, GET-only route), `dvrBackupDelete`, `dvrBackupRestore` (long timeout, cf. `dvrMonitor`’s `{timeout: 10000}` style at `app/web/api.js:222` — restore needs `{timeout: 330000}`), `dvrBackupUpload(formData)` via `fetch` mirroring `post()`’s `{error}` → throw behaviour.
- [ ] Run `python3 -m unittest tests.test_dvr`.
- [ ] **Manual verify once against `.10` with maintainer (gate, planned window — restore bounces the DVR):** Back Up Now → download the new backup through coax (zip opens) → delete a scratch backup → restore the test backup and watch the bounce + re-enable (or the still-down copy path) → restore-from-file round-trip of the downloaded zip. Backups UI already shipped for create/download may stay; delete/restore/upload buttons enable in Task 5 only for steps passed here.

### Task 5: UI — Outputs DVR card sections + Trash

**Files:** Modify `app/web/pages/settings.js` (Outputs DVR card at `:351-354`), `app/web/api.js` (Task 1–4 helpers), Create `app/web/pages/clientSettingsCatalog.js`; Test: Node-run web page test alongside the existing page tests (catalog assertions) + `tests/test_dvr.py` route tests already cover the API. `app/web/pages/dvr.js` (viewing-history page, `:1-26`) is **unchanged** — admin lives with the Outputs card; the DVR page stays history.

- [ ] Catalog provenance first: if the Dec 14 capture is gone, re-capture from `.10:8089` — fetch the DVR web UI index, load its JS assets, extract `clientSettings-*.js`, and port the setting definitions (keys/defaults/platforms and whatever label/type fields the bundle actually carries — record the bundle’s field names verbatim in the module comment; do not invent fields) into `clientSettingsCatalog.js` as `SETTINGS = [{key, …}]`, plus the `serverside.navigationitems` option ids if the bundle carries them. Test asserts: unique keys, count equals the captured count (**134** — re-verified Dec 14 against the live bundle; the earlier “89” was a miscount: literal `{key:` in the catalog array = 88, expanded = 134, non-deprecated = 118. Assert 134 and note the discrepancy in the test comment), and `serverside.navigationitems`/`serverside.channelcollections` are handled by the editor’s dedicated controls. The server never enforces the catalog (DVR is source of truth; catalog is UI guidance) — state this in the module comment.
- [ ] Restructure the Outputs DVR card (`settings.js:351-354`) from switch+URL into stacked sections, each fetching independently on first render of the Outputs tab (plus its own Refresh), failures as per-section callouts (`confirmDialog`/`toastError` already imported at `settings.js:3`):
  - **Backups:** last-backup line (`last_backup`), table `Name | Time | Download | Delete | Restore`; Back Up Now button; Restore-from-file file input; restore/delete/upload behind confirm dialogs whose copy states the bounce explicitly (“Restoring replaces the DVR library and settings, restarts Channels DVR, and can take a few minutes…”), then result callout from `{ok, state}`. Download is a plain `<a href={dvrBackupDownloadURL(name)} download>`.
  - **Maintenance:** one button per *verified* allowlist action (Task 2 gate); `guide-force` and prune are danger confirms (`confirmDialog`); Missing content list with per-item checkboxes feeding prune (count in the confirm), result rendered from `{pruned, not_pruned}` (“N moved to Trash · M are back on disk, left alone”); Frames status line from `GET /api/dvr/frames`.
  - **Clients:** search box + list defaulting to connected/recent-first (server order), not-connected rows inside a collapsed `<details>` (“Not connected (N) — show”) with search expanding across all; row click opens the editor inline: rename field, danger Remove (confirm, only if Task 3 verified), settings editor grouped from the catalog showing current vs global/default with **distinct** “Set” / “Set empty” (bare PUT) / “Restore default (inherit)” (DELETE) actions per setting, Copy-from (source select incl. `global`; failures listed), Reset (danger confirm; copy notes sidebar/collections are kept), Sidebar editor (checklist from the bundle's builtin ids — **16**: `channels:Home, channels:On Now, channels:Guide, channels:On Later, channels:Up Next, channels:TV Shows, channels:Movies, channels:Videos, channels:Collections, channels:Playlists, channels:Recordings, channels:News, channels:Sports, channels:Kids, channels:Schedule, channels:Search` — plus personal-section ids appended dynamically; ≤15 enforced client- *and* server-side), Channel collections slug list editor.
  - **Trash:** read-only section listing `GET /api/dvr/trash` (name + deleted date, count). Empty/restore-all/per-file actions are **deferred** — spec lines 528–530 mark restore-all bundle-inferred/unverified and no task above builds them; note as follow-up, ship no buttons.
- [ ] Type="button" everywhere; nothing reads/writes the Settings `draft` or `save()`. Client names use the registry fields already rendered by the monitor (`hostname`, `device`, `platform`, `connected`, `seen_at` — cf. `dvrmon.match_client`, `app/dvrmon.py:194-200`).
- [ ] Run `python3 -m unittest tests.test_dvr` and the web page tests.
- [ ] Manual verification (visual, with maintainer on `.10`): Outputs tab renders all sections; 366-client list defaults collapsed/stale-last and search finds a stale client; every confirm dialog’s copy proofread (restore bounce, empty-vs-inherit, prune counts); buttons for unverified actions are absent; Settings Save still round-trips config untouched by admin actions.

### Task 6: Collections guardrail verification (manual, no code change expected)

**Files:** none. `app/dvr_collections.py` keeps sending `PUT {"items": […]}` only (`:14,17,203,218,279,441`); rule fields are never sent unless editing rules (spec lines 550–555).

- [ ] On `.10`, pick a rule-bearing collection (one with `keywords`/`categories`/`genres` and `items: []` or mixed). Snapshot `GET /dvr/collections/channels/<slug>` to scratchpad JSON.
- [ ] Toggle one curated item on that collection via coax (switch a group/channel on/off in the lineup collection UI and let the syncer pass run — the sacrificial toggle, spec lines 554–555).
- [ ] Re-GET the collection; assert every rule field is byte-identical to the snapshot and only `items` changed. Toggle back to restore.
- [ ] Confirm the existing `FakeDvr` collections tests in `tests/test_dvr.py` pin PUT bodies to `{"items": …}` only; if that assertion is missing, file it as a follow-up — do not expand this plan’s scope to fix it here.

## Risks / open questions for the maintainer

- Restore re-enable: whether the setup-variant `POST /dvr {"path": …}` truly restarts a stopped server on this DVR build is exactly what Task 4’s manual gate must prove; the `still-down` path and copy exist for the “does not” answer.
- `BACKUP_UPLOAD_MAX` (2 GiB starting point) vs real backup sizes on `.10` — confirm at the Task 4 gate.
- Reset filter is structural (catalog keys only; exclusions exactly the two named keys) — pinned by the Dec 14 re-capture; no remaining hedge.
- Catalog count is 134 (not 89 — earlier figure was a miscount of the same bundle). Task 5 test asserts 134.
