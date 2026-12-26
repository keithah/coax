# Recordings of protected channels, step 1 (one HLS copy, both systems) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A recorder-role user can record a protected FastChannels channel whose HLS stream serves FairPlay and
Widevine from one copy (Disney today), and play it back on coax's apps with a license fetched at playback.

**Architecture:** A new `app/recordings/` package: a pure HLS reader and playlist builder, a file store, and one
reader thread per recording that saves the source's encrypted segments unchanged. `/client/v1/recordings` lists,
starts, deletes and serves them; licenses go through the existing relay, looked up by the provider and stream id
kept with the recording. coax decrypts nothing and stores no key.

**Tech Stack:** Python standard library, `app.providers.net` for outgoing requests, `unittest` with the fake
FastChannels of `tests/test_providers_support.py`. No new dependency.

**Spec:** `docs/superpowers/specs/2026-12-25-drm-recordings-design.md` (and, for roles, storage and API names,
`docs/superpowers/specs/2026-12-22-coax-clients-design.md`, "Recorder").

This plan is step 1 of the spec's "Order of work". Steps 2 (one-system sources and the "plays on" label in apps),
3 (the record-time question and its default) and 4 (DASH-only sources) each get their own plan. Scheduling
(`/client/v1/timers`) is the clients design's.

## Global Constraints

- coax never decrypts, and never writes a key, a license or a key request to disk or to a log.
- One recording opens one stream on the source. Never a second.
- No real source bytes, host names, channel ids or tokens in the repo or its tests: fixtures are made-up bytes and
  literal IPs, as in `tests/test_drm_relay.py`.
- Source addresses carry signed tokens: log them only through the existing masking, and never store a full source
  address in `recording.json` (the file name is enough).
- JSON and files, no database. Writes that must survive a crash use `atomic_write`.
- No new setting beyond `recorder.root` (already in `config.default_recorder()`). No environment variables.
- A recording never takes an engine or a provider line, and never touches a live play.
- Roles: listing, starting, playing and deleting need `recorder`; deleting another user's recording needs `admin`.
- One change per commit. American English, no em dashes, in code comments and docs.
- Tests: `.venv/bin/python -m unittest tests.<module>`; the full suite before the last task is called done.

## Review Focus

1. The server restarts mid-recording: on start, every recording in state `recording` whose end is still ahead
   resumes; the gap is refilled from the source's window or marked. (Task 3)
2. The source changes its key mid-recording: the new key lines are kept with the segments after them, and playback
   lists both. (Tasks 1, 3)
3. The disk reaches the floor mid-recording: the recording stops with state `stopped` and a reason, keeps what it
   has, and stays playable. (Task 3)
4. A segment name in a file request tries to leave the recording's folder (`../`, absolute, encoded): 404, nothing
   read. (Task 5)
5. A playback paused for longer than the media token's life: the next playlist request with the device token gets a
   fresh `t=`; segments with the old one get 401, not a hang. (Task 5)

---

### Task 1: HLS reading and playlist building

**Files:**
- Create: `app/recordings/__init__.py` (empty), `app/recordings/hls.py`
- Test: `tests/test_recordings_hls.py`

**Interfaces (Produces):**
- `FAIRPLAY = "fairplay"`, `WIDEVINE = "widevine"`
- `tracks(master_text: str, base: str) -> list[dict]`: one per `EXT-X-STREAM-INF` and per `EXT-X-MEDIA` with a URI:
  `{"id": "v0"|"a0"..., "kind": "video"|"audio", "line": <the tag line, URI attribute removed for audio>, "url": <absolute>}`.
  A media playlist given as the master yields one track `v0` with `line` `""`.
- `segments(media_text: str, base: str) -> list[dict]`: `{"url", "duration": float, "keys": tuple[str, ...] (the
  `EXT-X-KEY` lines in force, verbatim), "map": <absolute url or "">, "discontinuity": bool}`. A new `EXT-X-KEY`
  group after a segment replaces the group before it.
- `systems(keys: tuple[str, ...], fmp4: bool) -> set[str]`: FairPlay for `KEYFORMAT="com.apple.streamingkeydelivery"`;
  Widevine for `KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"` only when `fmp4` (Widevine cannot play
  MPEG-TS SAMPLE-AES).
- `key_ids(init: bytes) -> list[str]`: the `tenc` default key id of an fMP4 init segment as hex (16 bytes at
  `tenc` + 12), `[]` when there is none.
- `master(track_rows: list[dict], address: Callable[[str], str]) -> str` and
  `media(rows: list[dict], system: str, ended: bool, address: Callable[[str], str]) -> str`: playlists for one
  system. `media` writes only that system's key lines, `EXT-X-MAP` when it changes, `EXT-X-DISCONTINUITY` where
  marked, `EXT-X-PLAYLIST-TYPE:VOD` and `EXT-X-ENDLIST` when `ended`, else `EVENT`. `rows` are the store's (Task 2).

- [ ] **Step 1: Write the failing tests.** `tests/test_recordings_hls.py`, made-up playlists:
  - `test_tracks_reads_variants_and_audio`: a master with two `STREAM-INF` and one audio `EXT-X-MEDIA` gives ids
    `v0`, `v1`, `a0` with absolute urls.
  - `test_segments_carry_the_keys_in_force`: three segments, a second key group before the third; the first two
    carry group one, the third only group two.
  - `test_systems`: four key lines (FairPlay, Widevine, PlayReady, `PRMNAGRA`) with `fmp4=True` give
    `{"fairplay", "widevine"}`; the same with `fmp4=False` give `{"fairplay"}`.
  - `test_media_lists_only_the_asked_system`: built for `"widevine"`, the text has the Widevine key line and not
    the string `streamingkeydelivery`; with `ended=False` it has no `EXT-X-ENDLIST`.
  - `test_key_change_is_kept`: rows under two key groups give two key lines in order, each before its segments.
  - `test_key_ids`: `b"xxxx" + b"tenc" + bytes(8) + b"\x11" * 16` gives `["11" * 16]`; bytes without `tenc` give `[]`.
- [ ] **Step 2:** Run `.venv/bin/python -m unittest tests.test_recordings_hls`. Expected: import error.
- [ ] **Step 3:** Implement `app/recordings/hls.py` to the interfaces above. Line-based parsing, `urljoin` for
  addresses; no HLS library.
- [ ] **Step 4:** Run the tests. Expected: pass.
- [ ] **Step 5:** Commit: `Recordings: read HLS playlists and build one per key system`.

### Task 2: The store

**Files:**
- Create: `app/recordings/store.py`
- Modify: `app/config.py` (`default_recorder()`: `"root": "/recordings"`; drop the word "inert" from its comments)
- Test: `tests/test_recordings_store.py`

**Interfaces (Produces):**
- `FLOOR = 5 << 30` (bytes free below which nothing new is written; my value, the clients design names no number).
- `class Store(root: str)`:
  - `usable() -> bool` (the folder exists and is writable).
  - `create(owner: str, channel: dict, provider_id: str, stream_id: str, start: float, end: float, copy: str) -> dict`
    writes `<root>/<id>/recording.json` and returns it: `{"id" (uuid4 hex), "owner", "channel": {"uid", "name"},
    "provider", "stream", "start", "end", "copy" ("shared"), "systems": [], "key_ids": [], "state": "recording",
    "reason": "", "refused": [], "tracks": []}`.
  - `get(id) -> dict | None`, `all() -> list[dict]` (newest first), `update(id, **fields) -> dict`, `delete(id)`.
  - `add_track(id, track: dict)` (id, kind, line), `append(id, track_id, row: dict)` appends one JSON line to
    `<id>/<track_id>.jsonl`: `{"file", "duration", "keys": [...], "map": <file or "">, "discontinuity": bool}`.
  - `rows(id, track_id) -> list[dict]`, `path(id, name: str) -> str | None` (None unless `name` matches
    `^[a-z0-9-]+\.(mp4|m4s|ts|aac)$` and the file is inside the recording's folder).
  - `write(id, name, body: bytes)`; raises `Full` when free space is under `FLOOR`.
  - `position(id, user) -> float`, `set_position(id, user, seconds: float)` in `<id>/positions.json`.

- [ ] **Step 1: Write the failing tests** in a temp folder: create then `get` round-trips; `append` then `rows`
  keeps order across a new `Store` on the same root; `path(id, "../recording.json")`, `path(id, "/etc/passwd")`
  and `path(id, "a%2f..%2fb.mp4")` are `None`; `write` raises `Full` when `shutil.disk_usage` is patched to
  `FLOOR - 1` free; `set_position` for two users keeps both; `delete` removes the folder.
- [ ] **Step 2:** Run `tests.test_recordings_store`. Expected: import error.
- [ ] **Step 3:** Implement. `recording.json` and `positions.json` through `atomic_write`; `.jsonl` by append.
- [ ] **Step 4:** Run the tests and `tests.test_config`. Expected: pass.
- [ ] **Step 5:** Commit: `Recordings: a file store, one folder per recording`.

### Task 3: The recorder

**Files:**
- Create: `app/recordings/recorder.py`
- Test: `tests/test_recordings_recorder.py`

**Interfaces:**
- Consumes: `hls.tracks/segments/systems/key_ids`, `Store`, `drmrelay.addresses(provider, entry, system)`,
  `Relay.manifest(provider, found)`, `net.send(...)` as `drmrelay._ask` uses it.
- Produces:
  - `shared_copy(provider, entry, fetch) -> str | None`: the source playlist address when the FairPlay manifest's
    first media playlist carries both systems on fMP4 segments, else `None`.
  - `class Recorders(store, relay, config_get)`: `start(owner, channel, provider, entry, stream_id, end) -> dict`
    (raises `Refused(reason)` when there is no shared copy, the store is not usable, or the same owner already
    records that stream now), `stop(id)`, `resume_all()`, `close()`.
  - `POLL = 4.0` seconds between playlist reads.

**Behavior the tests pin:**
- Each poll reads every track's media playlist and saves segments not yet saved, oldest first, with their init
  segments, under names `<track>-<n>.mp4` and `<track>-init-<sha1[:8]>.mp4`.
- The first poll starts at the newest three segments.
- A failed playlist or segment request is retried at the next poll; a segment that has left the source's window is
  recorded as `discontinuity` on the next saved one. Nothing ends the recording before `end` except `stop`,
  `Full` (state `stopped`, reason `"the recordings disk is full"`) or the stream no longer being listed in
  FastChannels (state `stopped`, reason `"the channel is gone from FastChannels"`).
- At `end`: state `done`. `systems` and `key_ids` in `recording.json` are the union seen.
- A playlist address that stops answering (signed address expired) is asked for again through `relay.manifest`.
- `resume_all()` restarts every `recording` whose `end` is ahead and marks the others `done`.

- [ ] **Step 1: Write the failing tests** against a fake source (`http.server` on 127.0.0.1 serving a made-up
  master, a sliding media playlist and byte segments; time advanced by patching `time`): one test per behavior
  bullet above, named `test_<bullet in five words>`, plus `test_key_change_mid_recording` (Review Focus 2),
  `test_resume_after_restart` (1) and `test_disk_full_stops_and_keeps` (3).
- [ ] **Step 2:** Run `tests.test_recordings_recorder`. Expected: import error.
- [ ] **Step 3:** Implement: one daemon thread per recording, stopped by an `Event`; overall deadline on every
  request (`net.send(..., deadline=)`), responses always closed.
- [ ] **Step 4:** Run the tests. Expected: pass. Run `pyflakes app/recordings`.
- [ ] **Step 5:** Commit: `Recordings: save a protected channel's encrypted segments as sent`.

### Task 4: Start, list, delete and resume position in `/client/v1`

**Files:**
- Modify: `app/server.py` (route table near line 1424, handlers beside `h_client_drm_manifest`; `App` start-up:
  build `Store(cfg["recorder"]["root"])` and `Recorders`, call `resume_all()`), `app/clientapi.py`
  (`capabilities`: `recordings` true when the store is usable), `docs/client-api/openapi.yaml`,
  `tests/fixtures/clientapi/*` (recorded answers)
- Test: `tests/test_recordings_api.py` (subclass `RelayCase`'s bases, as `tests/test_drm_relay.py` does)

**Interfaces (Produces), all role `recorder`:**
- `GET /client/v1/recordings` -> `{"recordings": [{"id", "channel": {"uid", "name"}, "start", "end", "state",
  "reason", "systems", "playable": {"fairplay": bool, "widevine": bool}, "unlicensed_since": <time or null>,
  "position": <seconds for the asking user>, "mine": bool}]}`. A recorder sees their own; an admin sees all.
- `POST /client/v1/recordings` body `{"channel": <uid>, "end": <unix time>}` -> 201 with the recording; 404 unknown
  channel; 409 with the `Refused` reason. `end` at most 12 h ahead (400 otherwise; my value). The owner is the
  signed-in user's id, or at home without sign-in the profile picked on the device.
- `DELETE /client/v1/recordings/<id>` -> 204; stops it first; 403 for another user's unless admin.
- `PUT /client/v1/recordings/<id>/position` body `{"position": <seconds>}` -> 204.

- [ ] **Step 1: Write the failing tests:** a viewer gets 403 on each route; a recorder starts one on the fake
  shared-copy channel and sees it listed with `playable` both true once a segment is saved; a second `POST` for the
  same channel by the same user gets 409; a channel with only a DASH Widevine entry gets 409 with
  `"this channel has no copy that plays on every device yet"`; another recorder's `DELETE` gets 403, an admin's
  204; `position` set on one device token is read back on another of the same user.
- [ ] **Step 2:** Run `tests.test_recordings_api`. Expected: 404s.
- [ ] **Step 3:** Implement the handlers and the start-up wiring; write the OpenAPI entries and regenerate the
  recorded answers the way `tests/test_client_api.py` checks them.
- [ ] **Step 4:** Run `tests.test_recordings_api tests.test_client_api tests.test_drm_relay`. Expected: pass.
- [ ] **Step 5:** Commit: `Client API: start, list and delete recordings of protected channels`.

### Task 5: Playback: playlists, segments and the license

**Files:**
- Modify: `app/server.py`, `app/clientapi.py` (`mint(key, device_id, channel, life=MEDIA_FOR)`),
  `app/drmrelay.py` (`RelayError.status`: FastChannels' HTTP status, `0` when it did not answer),
  `docs/client-api/openapi.yaml`
- Test: `tests/test_recordings_playback.py`

**Interfaces (Produces):**
- `GET /client/v1/recordings/<id>/(fairplay|widevine)/master.m3u8` (device token) -> the master for that system,
  every address in it carrying a `t=` minted for the recording id with `life = (end - start) + MEDIA_FOR`.
  404 when the recording does not play on that system.
- `GET /client/v1/recordings/<id>/(fairplay|widevine)/<track>.m3u8?t=` and
  `GET /client/v1/recordings/<id>/files/<name>?t=` (media token or device token). Files with `Range` support
  through the existing `_send_file`.
- `GET /client/v1/recordings/<id>/fairplay/certificate` and
  `POST /client/v1/recordings/<id>/(fairplay|widevine)/license`: as the channel routes, but the provider and entry
  come from `recording["provider"]` and `recording["stream"]` in the FastChannels state. 410 with
  `"this channel is gone from FastChannels, so its recordings cannot get a key"` when the entry is missing.
- The refusal mark: a license `RelayError` with `400 <= status < 500` is appended to `recording["refused"]` (time
  and user, at most one per play); with two entries the list answer's `unlicensed_since` is the first. A `status`
  of `0` or `5xx` marks nothing.
- The play answer's master route also returns header `X-Coax-Fairplay-Content-Id` with the entry's
  `fairplay_content_id` when FastChannels sends one (it does not yet; see "Needs FastChannels").

- [ ] **Step 1: Write the failing tests:** the Widevine master and media playlists hold no FairPlay key line and
  the reverse; an in-progress recording's media playlist has no `EXT-X-ENDLIST`; a file request with
  `../recording.json` (plain and percent-encoded) is 404 (Review Focus 4); a file request with an expired `t=` is
  401 and a fresh master request with the device token returns a new working one (5); the license route posts the
  key request bytes unchanged to the fake FastChannels and returns its body; a fake 403 from FastChannels on two
  plays sets `unlicensed_since`, a fake 500 or a closed socket does not; a recording whose stream was removed from
  the FastChannels state answers 410.
- [ ] **Step 2:** Run `tests.test_recordings_playback`. Expected: 404s.
- [ ] **Step 3:** Implement. Share the license handler's body with `h_client_drm_license` (one helper taking
  provider, entry and system), so the two routes cannot drift.
- [ ] **Step 4:** Run `tests.test_recordings_playback tests.test_drm_relay tests.test_client_api`, then the full
  suite. Expected: pass.
- [ ] **Step 5:** Commit: `Client API: play a recording with a license fetched at playback`.

### Task 6: Docs and the device checks

**Files:**
- Modify: `AGENTS.md` (layout and request flow: `app/recordings/`), `README.md` (a short "Recordings of protected
  channels" section: what is stored, that it stays encrypted, which devices play it, that it needs the source to
  keep licensing it), `CLAUDE.md` section 8 (the not-run list below)

- [ ] **Step 1:** Write the three doc changes.
- [ ] **Step 2: Offline end to end:** real server with scratch data and the fake source, start a recording, play
  its Widevine master with `ffprobe` (it must list the segments; it cannot decrypt). Record what was run.
- [ ] **Step 3: Device checks, each recorded as run or not run** (they need the maintainer's go, the home
  FastChannels and nobody watching the source): record 10 minutes of the Disney channel; play it the same day in
  Chrome (Widevine), on the iPhone XR and on an Apple TV (FairPlay); resume from the phone on another device; play
  it again a day and a week later.
- [ ] **Step 4:** Commit: `Docs: recordings of protected channels`.

## Needs FastChannels (not in this plan)

- The FairPlay license proxy answers 502 for every source failure, so a refusal cannot be told from an outage
  through it. Until it passes the source's status on, the refusal mark only works for sources whose proxy does.
- Disney's FairPlay server wants the content ID without `skd://`. An app needs to be told per source
  (`fairplay_content_id`); coax passes the field on when FastChannels sends it and hard-codes no source.

## Gate before this ships

The spec's open risk: nobody has played a protected recording older than about 10 hours. Task 6's week-old play is
the gate for a release, not for writing the code.
