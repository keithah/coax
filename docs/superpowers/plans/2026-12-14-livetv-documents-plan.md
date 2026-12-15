# Phase 0 Implementation Plan — Livetv Documents + `tvg-chno`

> **For-agentic-workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship the Phase 0 documents every later backend consumes: `tvg-chno` in the shared M3U, a windowed `Browser.programmes` core, the programmes renderer behind `/livetv/<lineup>.xml` + `/livetv/<lineup>.m3u`, and the dest-registry/config groundwork — with the shared output spine behaviorally unchanged except the additive `tvg-chno`.

**Architecture:** `app/guide/output.py` gains one additive attribute; `app/guide/browse.py` gains a windowed core over the existing Guide-page rows and `index.Reader`; a new `app/guide/livetv.py` renders `/livetv/<lineup>.xml` from that core (shells for every listed channel, no filler), cached atomically and served stale-while-revalidate by two new server routes cloned from the `/output/*` handlers. Config groundwork adds per-lineup dest blocks (presence = opt-in, mirroring `lineup["dvr"]`) and distinct `live_enabled` gates, validated but never used to drive sync in this phase.

**Tech Stack:** Python stdlib only (`sqlite3` indexes via `app/guide/index.Reader`, `xml.etree.ElementTree`, `shutil.disk_usage`), `unittest` (repo convention: no web in tests, see `tests/__init__.py`). No new dependencies, no new network reads.

**Spec:** `../specs/2026-12-14-multi-backend-live-design.md` — sections "Constraints (settled decisions from this repo)", "Shared output tweak — `tvg-chno` (audited Dec 14)", "Livetv documents (Phase 0 — the programmes renderer and the livetv M3U)".

## Global Constraints

- Config changes only through `ConfigStore.update` (`app/config.py`); presence of a per-lineup block is the opt-in (`lineup["dvr"]` today). Unknown keys survive round-trips unvalidated — new blocks need `validate` entries but no migration.
- The output spine (`app/guide/output.py`: `_entries`, `numbered`, `row_numbers`, `grouped`, `listed_channels`) does not move. Today's lineup XMLTV and Channels DVR's gracenote/xmltv/both modes stay byte-for-byte alone. Exactly two additive exceptions: `tvg-chno` in the shared M3U, and the separate `/livetv/*` documents.
- `channels_dvr._numbers` (`app/channels_dvr.py:363`) must NOT learn to read `tvg-chno`. XC's own renderer emitting `tvg-chno` is untouched.
- No filler programmes in livetv documents. Gracenote's "No event scheduled" rows (kept deliberately in the `dvr` index) are filtered at read time for dvr-sourced programmes via `match.is_filler_keys` (`app/guide/match.py:55`; placeholders at `match.py:22`). Gaps stay gaps.
- All provider/index text written to XML is scrubbed with `xmltv._xml_text` (`app/guide/xmltv.py:40`) — one control character makes strict .NET parsers reject the whole file.
- Indexes only: no new network reads (Guide-page invariant). Renderer lives outside `xmltv.refresh`; its failure must never stall the load-bearing lineup files. Every background thread catches its exceptions (precedent: `dvrguide.Timer._try`).
- Atomic writes (tmp file + fsync + rename) for the renderer cache, mirroring `xmltv._atomic_replace`. Disk floor mirrors `index.RESERVE` (500 MB, `app/guide/index.py:38`): below it, serve existing cache and log.
- No new credential fields in Phase 0; existing blocks (`jellyfin`, `emby`, `plex`, `channels_dvr`) are reused. `live_enabled` booleans are non-secret; nothing joins `mask`/`unmask`.
- Lineup ids in file paths always go through `guide.check_id` (`app/guide/__init__.py:29`), as `xmltv.guide_path` does; a bad id on a route answers the empty guide, never a 500 (precedent: `h_output_xmltv`).
- Tests: `cd ~/src/coax && .venv/bin/python -m unittest tests.test_<module> -v`; full suite at the end via `.venv/bin/python -m unittest discover tests`.

## Review Focus

1. A listed channel with no programme source anywhere gets a `<channel>` shell only — never a missing channel, never filler. A channel hidden in the DVR but listed in the M3U (dropped from `Browser` rows by `_coax_rows`) likewise gets a shell, not absence.
2. Gracenote "No event scheduled" rows present in the `dvr` index are filtered out of `Browser.programmes`; the window shows a gap, not a placeholder programme.
3. Control characters (`\x00-\x1f`, `\ufffe`, `\uffff`) in provider titles/descriptions/names/logos are scrubbed; the emitted file still parses with `ElementTree.fromstring`.
4. Empty channel number ⇒ no `tvg-chno` attribute at all (absence = "auto-assign me"). The DVR ignore-numbering interaction is a manual live gate (Task 1, step 6); code-side, `_numbers` behavior is pinned unchanged in both modes.
5. Every URL in `/livetv/<lineup>.m3u` is `{base_url}/stream/<uuid>.ts` — no tuner-direct, no `.m3u8` segment-store masters. First-ever livetv XML generation is synchronous; regeneration is stale-while-revalidate, single-flight per lineup.

---

## Task 1: `tvg-chno` in `output.m3u` (additive, number-only)

**Files:**
- Modify: `app/guide/output.py` — `m3u(config, lineup_id)` at line 403 (attrs list at ~line 424).
- Modify: `tests/test_guide_xmltv.py` — `OutputTests.test_m3u_entries` exact strings (lines ~574–582).
- Modify: `tests/test_dvr.py` — `SyncerTests.test_numbers_follow_the_dvr_numbering` (line ~911).

**Interfaces:**
- Consumes: `output.numbered(config, lineup_id) -> [(channel, number_str, name)]` (line 224); `output.tvg_id(ch)` (line ~263); `output.sends_station(lineup, ch)` (conditional-attr precedent to mirror).
- Produces: in every `#EXTINF` line, `tvg-chno="<number>"` immediately after `channel-number="<number>"`, present **iff** `number` is non-empty. `channel-number` emission itself is unchanged (still emitted, possibly `""`).

- [ ] **Step 1 — Update the pinned exact strings (red).** In `test_m3u_entries`, change the two full-line assertions to:
  ```python
  '#EXTINF:-1 channel-id="coax-1" tvg-id="coax-1" tvg-name="CNN \'Live\'" '
  'tvg-logo="http://logo/cnn.png" group-title="News" channel-number="101" tvg-chno="101",CNN \'Live\''
  ```
  and the ESPN line to `... channel-number="102" tvg-chno="102" tvc-guide-stationid="10179",ESPN`. Strengthen the BBC assertion to an exact full line including `channel-number="104" tvg-chno="104" tvc-guide-stationid="50000",BBC One`.
- [ ] **Step 2 — Add unnumbered + start_number cases (red).** New tests in `OutputTests`:
  - `test_m3u_unnumbered_channel_has_no_tvg_chno`: set channel 1's `number` to `""` (no lineup start number); assert its line contains no `tvg-chno` and no `channel-number="101"`; numbered channels still carry both attrs with equal values.
  - `test_m3u_start_number_fills_tvg_chno`: set `lineups[0]["start_number"] = 5000` on `make_config()`; assert first listed channel (id 2, position 1) has `channel-number="5000" tvg-chno="5000"` and channel 1 (position 2) has `"5001"` in both.
- [ ] **Step 3 — Add TV-lineup numbers case (red).** `test_m3u_tv_lineup_numbers_fill_tvg_chno`: give the lineup `number_lineup="X1"`; `mock.patch.object(gracenote, "lineup_numbers", return_value={"stations": {"10179": "205"}})` and `mock.patch.object(gracenote, "cached_matcher", return_value=None)` (patch points verified in `_real_numbers`, `output.py` ~lines 330–345; `number_for` hits by station id so the matcher is unused). Assert ESPN's line has `channel-number="205" tvg-chno="205"`.
- [ ] **Step 4 — Add game-channel + pool-bump case (red).** `test_m3u_game_channel_and_bumped_channel_numbers`: `mock.patch("app.sports.channels.channels", return_value=[{"game_number": 6000, "name": "Game", "uuid": "uuid-game", "logo": "", "group": "", "streams": []}])` (patch point verified in `output.games`); set channel 1's config `number` to `"6000"`. Assert: game line has `tvg-id="coax-game-6000"`, `channel-number="6000" tvg-chno="6000"`, URL `…/stream/uuid-game.ts`; channel 1's line has `channel-number="6300" tvg-chno="6300"` (bumped above the 6000–6299 pool per `_claim_pool` docstring/`app.sports.guide.LAST`).
- [ ] **Step 5 — Implement (green).** In `m3u()`, after appending `("channel-number", number)` to `attrs`, append `("tvg-chno", number)` iff `number` is non-empty. Nothing else changes: `numbered`, `_claim_pool`, `direct_url`, `lineup_direct_hls` untouched.
- [ ] **Step 6 — Pin `_numbers` unchanged (red→green by construction).** In `test_numbers_follow_the_dvr_numbering`, add `tvg-chno="101"` / `tvg-chno="102"` after each `channel-number` in the fixture text; both existing assertions stay byte-identical: `_numbers(text, None) == {"coax-1": "101", "coax-2": "102"}` and `_numbers(text, 4000) == {"coax-1": "4000", "coax-2": "4001"}`. Add one assertion proving non-learning: a line with only `tvg-chno="777"` (no `channel-number`) yields `{"coax-9": ""}`.
- [ ] **Step 7 — Run.** `.venv/bin/python -m unittest tests.test_guide_xmltv.OutputTests tests.test_dvr.SyncerTests.test_numbers_follow_the_dvr_numbering -v` — all pass. Then full `tests.test_guide_xmltv` + `tests.test_dvr` (the DVR sync compares M3U text; expect only the intended `tvg-chno` diffs).
- [ ] **Step 8 — Manual live gate (not automated, blocks rollout not commit).** Register a coax lineup in real Channels DVR with `numbering="ignore"`, start 5000; refresh; confirm numbers still show 5000+place. If DVR honors `tvg-chno` over ignore, record the finding and suppress `tvg-chno` for DVR-served ignore-mode lineups as the one per-dest exception (follow-up, not Phase 0 code).
- [ ] **Step 9 — Commit.** `git add app/guide/output.py tests/test_guide_xmltv.py tests/test_dvr.py && git commit -m "guide output: add tvg-chno beside channel-number when numbered"`.

## Task 2: `Browser.programmes(lineup_id, start, stop)` windowed core

**Files:**
- Modify: `app/guide/browse.py` — new method on `Browser` (class at line 90), near `prepare()` (line 368).
- Modify: `tests/test_guide_browse.py` — follow `GuideCase` fixtures (`self.browser = Browser(lambda: self.config, CatalogCache(tmp.name), now=…)`, `self.write(source, programs, channels)`, `self.dvr(channels, covered)`, `NOW = 1796587200`, `HOUR`).

**Interfaces:**
- Consumes: `Browser._all_rows()` (rows carry `.kind`, `.channel_id`, `.source`, `.channel`, `.how`, `.name` — `Row` dataclass line 38); `output.listed_channels(config, lineup_id)`; `index.Reader.programs(channels, start, stop)` via existing `_read(source, what, now=None)` helper (line 1106); `match.is_filler_keys(title, keys, subtitle="")` and `match.name_keys(names)`; `self._get_config()`, `self._now()`.
- Produces: `Browser.programmes(self, lineup_id, start, stop) -> {int_coax_channel_id: [index.Program, ...]}` — channels with a programme source and ≥1 programme overlapping `[start, stop)`. Raises `KeyError` for unknown lineup (propagated from `listed_channels`, matching `numbered`). Game channels are **not** keys (renderer handles them via `game_entries`). Later phases rely on this exact name/signature (Kodi `/pvr/v1` EPG consumes the same core).

- [ ] **Step 1 — Failing tests (red).** New `ProgrammesCoreTest(GuideCase)`:
  - `test_programmes_intersects_rows_with_listed_channels`: channels 1 (in lineup "main") and 2 (only in "other"); both have coax rows with sources. `browser.programmes("main", NOW-600, NOW+3600)` keys == `{1}` only.
  - `test_programmes_batches_reader_per_source`: two channels sourced from the same `(source, channel)` index entry (e.g. name-matched DVR station) — patch `index.Reader.programs` with `autospec` counting calls (precedent at `test_guide_browse.py` ~line 983); assert exactly one call per distinct `(source, channel)` group, with overlapping window args `(start, stop)`.
  - `test_programmes_filters_dvr_filler`: write a `dvr` index (via `self.dvr(...)` + `self.write("dvr", …)`) whose channel has programmes titled `"No event scheduled"` and the channel's own name with empty subtitle, plus one real episode. Assert `Reader.programs` raw sees the filler (file keeps it) but `Browser.programmes` returns only the real episode — a gap, no filler. Assert a non-dvr-sourced (xmltv) channel's programmes are returned unfiltered by this pass.
  - `test_programmes_missing_index_gives_no_entry`: channel whose source index file is absent/damaged (`self.damage(source)` precedent) → absent from dict, no exception.
  - `test_programmes_unknown_lineup_raises`: `assertRaises(KeyError)`.
- [ ] **Step 2 — Run (red).** `.venv/bin/python -m unittest tests.test_guide_browse.ProgrammesCoreTest -v` — `AttributeError: programmes`.
- [ ] **Step 3 — Implement.** Algorithm (pinned): `listed = {ch["id"] for ch in output.listed_channels(cfg, lineup_id)}`; take `_all_rows()` where `kind == "coax"` and `channel_id in listed` and `row.source` and `row.channel` non-empty; group channel ids by `(row.source, row.channel)`; per group call `_read(source, lambda r: r.programs([channel], start, stop), now=int(self._now()))` once; `None` (no usable index) ⇒ group contributes nothing. For `source == "dvr"` groups, drop programmes where `match.is_filler_keys(p.title, match.name_keys([row.name, ch_name]), p.subtitle)` (keys computed once per row; `ch_name` from config). Return `{channel_id: [Program…]}` (Reader already returns start order per channel).
- [ ] **Step 4 — Run (green).** `.venv/bin/python -m unittest tests.test_guide_browse -v` — full module green (rows/grid/airings behavior unchanged).
- [ ] **Step 5 — Commit.** `git add app/guide/browse.py tests/test_guide_browse.py && git commit -m "guide browse: windowed Browser.programmes core over rows and indexes"`.

## Task 3: `app/guide/livetv.py` programmes renderer

**Files:**
- Create: `app/guide/livetv.py`.
- Create: `tests/test_guide_livetv.py` — stub-browser tests (renderer takes `browser` by duck type: a stub with `programmes(lineup_id, start, stop)`), `guide.CACHE_DIR` patched to a tmp cache (`mock.patch.object(guide, "CACHE_DIR", …)` precedent in `GuideCase.setUp`).

**Interfaces:**
- Consumes: `output.listed_channels(cfg, lineup_id)`, `output.numbered(cfg, lineup_id)`, `output.is_game(ch)`, `output.find_lineup(cfg, lineup_id)` (dict or `None`), `output.tvg_id(ch)`; `xmltv._xml_text(value)`; `xmltv.game_entries(cfg, lineup_id, now=None) -> (channel_elems, programme_elems)`; `output.xmltv_path(lineup_id)` (= `xmltv.guide_path`, today's cached file, for fallback copy); `browse._index_stamps(cfg)`; `index.RESERVE`; `guide.cache_dir()`, `guide.check_id(value, what)`; `Browser.programmes` (Task 2).
- Produces (later phases/routes rely on these names):
  - `RENDERER_VERSION = 1`, `HORIZON_SECONDS = 3 * 86400`
  - `prog_path(lineup_id) -> str` — `os.path.join(guide.cache_dir(), f"livetv-prog-{guide.check_id(lineup_id, 'lineup id')}.xml")` (raises `ValueError` on bad id, like `guide_path`)
  - `generate(lineup_id, cfg, browser, now=None) -> str | None` — writes `prog_path` atomically; returns the path, or existing path/`None` under the disk guard or on failure (never raises to caller)

- [ ] **Step 1 — Shell-only + source-all-channels test (red).** `test_shell_only_for_sourceless_channel`: cfg with listed channels 1 (stub browser returns one programme) and 2 (stub returns nothing); assert parsed XML has `<channel id="coax-1">` and `<channel id="coax-2">` with scrubbed display-name/icon from config, `<programme channel="coax-1">` present, zero programmes for `coax-2`, and no filler text anywhere. (Config channels carry no `desc` field — `default_channel()` verified — so shells are display-name + icon only; pin that omission.)
- [ ] **Step 2 — Programme shape + timestamps test (red).** `test_programme_shape_and_stamps`: one `Program(channel="x", start=T, stop=T+3600, title=…, subtitle=…, desc=…, image=…, program_id="EP000123", episode="2.5")`; assert `start`/`stop` attrs match `^\d{14} \+0000$` and equal `time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(ts))` (plexguide `_stamp` precedent, `plexguide.py:288`); assert child order `title, sub-title, desc, icon, episode-num(xmltv_ns)="1.4.", episode-num(onscreen)="S02E05", episode-num(dd_progid)="EP000123"`; assert a `program_id="SH000123"` yields no `dd_progid`, and `episode=".5"` yields `xmltv_ns=".4."` + `onscreen="E05"`, `episode=""` yields neither.
- [ ] **Step 3 — Scrubbing test (red).** `test_control_characters_scrubbed_file_still_parses`: title `"Bad\x01Name\ufffe"`, desc with `\x0b`, channel name/logo likewise; `ET.fromstring` on the file succeeds, no `\x01`/`\x0b`/`\ufffe` in any text/attr, `BadName` present.
- [ ] **Step 4 — Horizon test (red).** `test_window_is_minus_3h_plus_3d`: stub browser records `(start, stop)`; with `now=NOW` assert `start == NOW-10800` and `stop == NOW + HORIZON_SECONDS`.
- [ ] **Step 5 — Fallback-copy test (red).** `test_fallback_copies_sourceless_from_todays_file`: write `xmltv-<lineup>.xml` (via `output.xmltv_path`) containing one in-window `<programme channel="coax-2">` and one for `coax-1`; stub browser gives programmes only for channel 1. Assert output contains coax-2's copied programme verbatim (same attrs/text) and coax-1's from-today programme is NOT duplicated — fallback applies only when the core returned nothing for that channel. Parsing is streaming (`ET.iterparse(..., events=("end",))`, `elem.clear()`; precedent `xmltv._rewrite_events`), keeping only programmes overlapping the window.
- [ ] **Step 6 — Game entries verbatim test (red).** `test_game_entries_verbatim`: `mock.patch.object(xmltv, "game_entries", …)` (livetv calls it as `xmltv.game_entries(cfg, lineup_id, now=now)`) returning one channel elem `coax-game-6000` + one programme elem; assert both appear byte-for-byte (modulo tail newline) and no duplicate shell is emitted from `listed_channels`. Gracenote-lineup parity: with `guide="gracenote"` lineup, `output.numbered` lists no games and renderer emits none (assert via real `numbered` + stubbed `game_entries` returning `([], [])`).
- [ ] **Step 7 — Disk-guard test (red).** `test_disk_guard_serves_existing_cache`: pre-write `prog_path` with marker content; `mock.patch.object(shutil, "disk_usage", return_value=Usage(total=10**12, free=index.RESERVE-1, files=0))` (livetv checks `shutil.disk_usage(guide.cache_dir())` against `index.RESERVE`, `total` falsy ⇒ no guard). Assert `generate` returns the path, content unchanged. Repeat with no existing file ⇒ returns `None`, no file created.
- [ ] **Step 8 — Implement `generate`.** Skeleton pinned, bodies straightforward: resolve `now`; `window = (now-3*3600, now+HORIZON_SECONDS)`; `found = browser.programmes(lineup_id, *window)`; write to `tempfile.mkstemp(dir=cache_dir, prefix=".tmp-livetv-")`: header `<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax">\n`; for each `output.listed_channels` shell (`_xml_text` name/icon — mirroring `_add_channel` precedent `xmltv.py:608`, but built locally since the writer/list machinery is refresh-specific); then programmes per channel from `found` (serialize per Step 2 rules; skip `p.stop` falsy); fallback-copy per Step 5 for listed channels absent from `found`; then `xmltv.game_entries` elems verbatim (`ET.tostring(elem, encoding="unicode")`, precedent `_add_games`); `</tv>\n`; flush+fsync+`os.replace` (precedent `xmltv._atomic_replace`); on any exception: unlink tmp, log, return existing `prog_path` if present else `None`. Disk guard checked before writing.
- [ ] **Step 9 — Run (green).** `.venv/bin/python -m unittest tests.test_guide_livetv -v`.
- [ ] **Step 10 — Commit.** `git add app/guide/livetv.py tests/test_guide_livetv.py && git commit -m "guide livetv: programmes XMLTV renderer with shells, fallback copy, disk guard"`.

## Task 4: Routes `/livetv/<lineup>.xml|m3u`, livetv M3U flag, Timer prepare hook

**Files:**
- Modify: `app/guide/livetv.py` — add `ensure()` / `prepare_lineups()` / single-flight state.
- Modify: `app/guide/output.py` — `m3u(config, lineup_id, livetv=False)` flag (chosen shape: keyword flag on existing signature; decided here because `m3u` is the one renderer both documents share).
- Modify: `app/server.py` — `ROUTES` (line ~845, add after `/output/xmltv/…`), handlers beside `h_output_xmltv` (line ~1471) / `h_output_m3u` (~1463), `App.lineup_m3u(self, cfg, lineup_id)` (line ~485) gains pass-through flag.
- Modify: `app/main.py` — prepare lambda at `start_guide(store, lambda: app.browser.prepare())` (line ~259).
- Test: `tests/test_server_api.py` (harness at ~line 820: `self.request("GET", …)`, cache under `self.dir/cache`), `tests/test_guide_livetv.py`.

**Interfaces:**
- Consumes: `livetv.prog_path`, `livetv.generate` (Task 3); `App.browser` property (`server.py` ~line 345, lazily makes `Browser(store.get, catalogs)`); `find_lineup` guard as in `h_output_xmltv` (404 unknown); `dvrguide.Timer(store, prepare=…)` — `tick()` calls the prepare slot every `CHECK_SECONDS=60` (`dvrguide.py:25,265`).
- Produces:
  - `livetv.ensure(lineup_id, cfg, browser, now=None) -> str | None` — marks lineup "ever requested"; first-ever generation synchronous; key-changed regeneration single-flight in a daemon thread, stale file served meanwhile; never raises.
  - `livetv.prepare_lineups(cfg, browser, now=None) -> None` — regenerates (synchronously, in the Timer thread) only ever-requested lineups whose cache key changed.
  - Routes: `GET /livetv/([A-Za-z0-9_-]+)\.xml → h_livetv_xmltv`, `GET /livetv/([A-Za-z0-9_-]+)\.m3u → h_livetv_m3u`.
  - `output.m3u(config, lineup_id, livetv=False)`; `App.lineup_m3u(cfg, lineup_id, livetv=False)` pass-through (DVR sync calls without the flag ⇒ unchanged text).

- [ ] **Step 1 — livetv M3U flag tests (red).** In `test_guide_livetv.py` (or OutputTests): `test_m3u_livetv_variant_always_coax_ts` — config with an HDHomeRun-main channel (tuner-direct in shared M3U via `direct_url`) and `direct_hls` lineup optics: shared `m3u(cfg, lu)` shows tuner URL / `.m3u8`; `m3u(cfg, lu, livetv=True)` shows only `{base}/stream/<uuid>.ts` for every entry, same order/numbers/`tvg-chno` as shared. Implementation pinned: when `livetv=True`, skip both the `direct_hls` branch and `direct_url` fallback. (Emby title-prefix dual-encode is NOT in Phase 0 — gated on live probe E7 in Phase 1.)
- [ ] **Step 2 — `ensure` semantics tests (red).** `test_ensure_first_generation_is_synchronous` (no file ⇒ `ensure` returns path with content present) and `test_ensure_regenerates_on_stamp_change` (generate v1 via stub browser; rewrite an index file so `browse._index_stamps(cfg)` changes — different-sized programme via `index.Writer` — and stub returns v2; call `ensure`; assert returned path immediately serves v1, then poll ≤5s until file shows v2; assert a second concurrent `ensure` during regen starts no second generation — stub counts `programmes` calls with a blocking `Event`). Cache key pinned: `(RENDERER_VERSION, sorted(_index_stamps(cfg).items()), sha256(json of lineup dict + its channel dicts' id/name/logo/uuid/guide/streams/enabled + enabled provider ids + sports guide))`, held in module state per lineup. Known limitation (accepted): the key carries no clock, so a programme entering the 3-day horizon with unchanged inputs waits for the next stamp change — hourly guide-index rebuilds bound the staleness.
- [ ] **Step 3 — Route tests (red).** In `test_server_api.py` style: write `cache/livetv-prog-kids-tv.xml`, `GET /livetv/kids-tv.xml` ⇒ 200 body equals file; `GET /livetv/nope.xml` ⇒ 404; with `mock.patch.object(livetv, "generate", side_effect=OSError)` and no file ⇒ 200 `b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax"></tv>\n'`; `GET /livetv/kids-tv.m3u` ⇒ 200, every stream line ends `/stream/<uuid>.ts`, no `.m3u8`, contains `tvg-chno`.
- [ ] **Step 4 — Implement `ensure`/`prepare_lineups`.** Module state: `_requested: set`, `_built_key: dict`, `_inflight: dict[lineup, Lock]`, one guard lock. `ensure`: add to `_requested`; compute key; path missing ⇒ `generate` inline (inflight lock held), record key, return result; key current ⇒ return path; else try-lock non-blocking — acquired ⇒ spawn daemon thread (`generate`, log-and-swallow exceptions) and return stale path; not acquired ⇒ return stale path. `prepare_lineups`: for each requested lineup, if key changed/missing, `generate` synchronously under the inflight lock (Timer thread may block; request threads only ever take the non-blocking path).
- [ ] **Step 5 — Implement routes (clone `h_output_xmltv`).** `h_livetv_xmltv`: cfg + `find_lineup` guard; `path = livetv.prog_path(lineup_id)` (`ValueError` ⇒ `path=None`); call `livetv.ensure(lineup_id, cfg, self.app.browser)` (lazy module, precedent `lazy("app.guide.output")`); open-first streaming identical to `h_output_xmltv` (open before headers, `Content-Length` from `fstat`, 256 KiB chunks, HEAD sends headers only); no handle ⇒ empty `<tv/>` body above. `h_livetv_m3u`: like `h_output_m3u` (409 when `base_url` unset) but `self.app.lineup_m3u(cfg, lineup_id, livetv=True)`.
- [ ] **Step 6 — Timer prepare hook.** In `app/main.py`, replace the lambda with a small local function that calls `app.browser.prepare()` then `importlib.import_module("app.guide.livetv").prepare_lineups(app.store.get(), app.browser)` (lazy import inside the function, matching `start_guide`'s own lazy Timer import; every exception already swallowed by `Timer._try`). Unit-pin `prepare_lineups` in `test_guide_livetv.py`: unrequested lineup never generated; requested + stamp-changed ⇒ regenerated.
- [ ] **Step 7 — Run.** `.venv/bin/python -m unittest tests.test_guide_livetv tests.test_server_api -v`.
- [ ] **Step 8 — Commit.** `git add app/guide/livetv.py app/guide/output.py app/server.py app/main.py tests/test_guide_livetv.py tests/test_server_api.py && git commit -m "livetv routes: programmes XML + coax-only M3U variant, stale-while-revalidate, timer prepare"`.

## Task 5: Config/registry groundwork — `LIVE_DESTS`, dest helpers, `live_enabled`

**Files:**
- Modify: `app/guide/livetv.py` — registry helpers live here (chosen over `output.py`: every new livetv surface — renderer, `ensure`, routes' backing — already lives in this module, and the spine stays untouched; later top-level syncer phases can re-export from here).
- Modify: `app/config.py` — `default_config()` blocks (`plex`/`jellyfin`/`emby`), `validate()` (lineup loop ~line 700s; plex/jellyfin/emby block checks). `fill_defaults` needs **no** new code: existing `_fill(cfg[dest], default_config()[dest])` loops for `plex`, `jellyfin`, `emby` pick up new keys automatically (verified).
- Test: `tests/test_config.py` (precedent: `ProviderTranscodeInputTest` helper at line ~12), `tests/test_guide_livetv.py`.

**Interfaces:**
- Consumes: `output.find_lineup(cfg, lineup_id)`; config blocks `channels_dvr{enabled}`, `plex{enabled}`, `jellyfin{enabled}`, `emby{enabled}`.
- Produces (Phase 1+ rely on these):
  - `LIVE_DESTS = ("channels-dvr", "plex", "jellyfin", "emby", "kodi")`
  - `DEST_BLOCKS = {"channels-dvr": "dvr", "plex": "plex", "jellyfin": "jellyfin", "emby": "emby", "kodi": "kodi"}`
  - `lineup_dest_on(cfg, lineup, dest) -> bool` — `lineup` is a lineup dict or id (resolved via `find_lineup`); True iff block key present in the lineup dict **and** global gate on: `channels-dvr` → `channels_dvr.enabled` (default True); `plex` → `plex.enabled and plex.live_enabled`; `jellyfin`/`emby` likewise; `kodi` → gate always True (no server credential in v1). Unknown dest ⇒ False.
  - `dest_lineups(cfg, dest) -> [lineup_dict, …]` in config order.
  - Config keys: `plex.live_enabled`, `jellyfin.live_enabled`, `emby.live_enabled` (default `False` — assumption stated: live serving must not be force-enabled by enabling VOD; Phase 1 UI flips it).

- [ ] **Step 1 — Config validation tests (red).** New `LiveDestConfigTest` in `tests/test_config.py`, helper mirroring `ProviderTranscodeInputTest.cfg(...)` over `fill_defaults(default_config())`:
  - `test_lineup_dest_block_must_be_object`: for each of `plex/jellyfin/emby/kodi`, set `lineup[key] = "x"` ⇒ `validate` raises `ConfigError` matching `lineup <id>: <key> must be an object`; set `{}` ⇒ passes. Absent keys stay absent after `fill_defaults` + `validate` (presence is the opt-in; pin `"plex" not in lineup`). No `setdefault` for dest blocks anywhere (contrast `lineup["dvr"]` check at validate: `_require(isinstance(lineup.get("dvr", {}), dict), …)` — mirror that pattern, add no fill).
  - `test_live_enabled_defaults_and_validation`: `fill_defaults({})`-built cfg has `live_enabled is False` in all three blocks; `jellyfin.live_enabled = "yes"` ⇒ `ConfigError` `jellyfin.live_enabled must be true or false` (likewise emby/plex).
- [ ] **Step 2 — Helper gating tests (red).** In `tests/test_guide_livetv.py`: `test_lineup_dest_on_gates`: block present + `jellyfin.enabled=True, live_enabled=False` ⇒ False; flip `live_enabled=True` ⇒ True; `channels_dvr.enabled=False` + `dvr` block ⇒ False; kodi block alone ⇒ True; no block ⇒ False for every dest; unknown dest ⇒ False. `test_dest_lineups_filters_and_orders`: two lineups, one gated on ⇒ returns only it, config order.
- [ ] **Step 3 — Run (red).** `.venv/bin/python -m unittest tests.test_config.LiveDestConfigTest tests.test_guide_livetv -v`.
- [ ] **Step 4 — Implement.** `default_config()`: add `"live_enabled": False` to `plex`, `jellyfin`, `emby` dicts. `validate()`:plex block — `_require(isinstance(plex.get("live_enabled", False), bool), "plex.live_enabled must be true or false")` beside existing `convert` checks; jellyfin/emby — same beside their `enabled` checks. Lineup loop — after the `dvr` isinstance check: `_require(isinstance(lineup.get(key, {}), dict), "lineup %s: %s must be an object" % (lid, key))` for `key in ("plex", "jellyfin", "emby", "kodi")`. Helpers in `app/guide/livetv.py` per Produces above (`_dest_gate_on(cfg, dest)` private).
- [ ] **Step 5 — Run (green).** `.venv/bin/python -m unittest tests.test_config tests.test_guide_livetv -v`.
- [ ] **Step 6 — Commit.** `git add app/config.py app/guide/livetv.py tests/test_config.py tests/test_guide_livetv.py && git commit -m "config+livetv: LIVE_DESTS registry, per-lineup dest blocks, live_enabled gates"`.

## Phase 0 exit checks

- [ ] Full suite: `.venv/bin/python -m unittest discover tests` green (expected diffs confined to Task 1's exact strings).
- [ ] `git diff` audit: `app/guide/xmltv.py`, `app/channels_dvr.py`, XC renderer untouched; `output.numbered/_claim_pool/row_numbers` untouched.
- [ ] Manual (spec Phase 0 gate): DVR ignore-numbering live test (Task 1 Step 8); add `/livetv/<lineup>.m3u` + `/livetv/<lineup>.xml` to a real Jellyfin by hand and confirm channels render with coax numbers and no tuner-direct URLs.
