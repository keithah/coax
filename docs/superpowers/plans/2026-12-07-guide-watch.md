# Guide Watch Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Watch any live row of the Guide page in the browser: a Watch dialog (reference-screenshot layout) with a
player that can be docked, go full screen, open in its own tab, or open in VLC.

**Architecture:** The server turns a live MPEG-TS source into one long fragmented MP4 response (H.264 copied or
converted, AAC stereo) with ffmpeg (`app/watch.py`). The source is Channels DVR's live stream for Channels DVR rows and
a coax channel's Default feed, or a hub `WatchSession` (the existing engine run with a non-numeric channel id, so it has
no backups and no recording side effects) for provider streams. The page feeds the response to a `<video>` through Media
Source Extensions in plain JavaScript (`app/web/pages/watch.js`).

**Tech Stack:** Python 3.11+ stdlib, ffmpeg/ffprobe (Jellyfin ffmpeg in the image, Homebrew ffmpeg for offline tests),
plain ES modules, MSE / ManagedMediaSource. No new dependency.

**Spec:** `docs/superpowers/specs/2026-12-07-guide-watch-design.md`

## Global Constraints

- Branch `feat/guide-page` (PR 9). One fix or feature per commit, messages in the repo's style ("Guide page: ...").
- Never a second connection on a provider line in use; a watch reserves its line through the hub's `_free_locked`,
  the provider's limits and the one-route-per-provider egress rule, and releases only after its engine is dead.
- A watch never calls `Hub._health`, never writes history or feedhealth, never extends a recording, never evicts an on
  demand play, and is ignored by `backup_streams` and every same-channel count (`instance`, `mine`).
- A tune (`Hub.open`), a line move (`_move_line`) and a hand Switch (`Hub.switch`) stop a watch holding the line they
  need, before an on demand play, kill before release. Failover is the exception (see Ruling below).
- The engine files `app/engine/hlsloop.py` and `app/engine/tsloop.py` are not changed. If a step seems to need it, stop
  and ask the maintainer.
- A watch ends when its response ends, on `POST /api/watch/<id>/stop`, when its engine ends, or after 20 s with no new
  video (`WATCH_NO_VIDEO = 20.0`). No retunes.
- Browser output: fragmented MP4, `-movflags frag_keyframe+empty_moov+default_base_moof`, fragments at most 2 s
  (`-frag_duration 2000000`), AAC stereo 128k 48 kHz, video copied when H.264 else converted via
  `app.plexserver.transcode.detect_hw/attempts/video_args` at most 1080p keeping the frame rate. VLC output
  (`format=ts`): the same with `-f mpegts`.
- Nothing the browser receives or the log prints contains a provider login (`logins.text`, `_redact`).
- UI: American English, no em dashes, works at phone width, light and dark; no JavaScript library.
- Tests: `python -m unittest discover tests` with the pinned requirements on Python 3.13; Node page tests; offline
  end-to-end with local ffmpeg feeds.
- **Live steps** (Task 9) need the maintainer's go and nobody watching; one stream at a time.

**Ruling (plan, against the spec's "TVs and recordings win everywhere"):** a TV's failover cannot take a line from a
watch. The engine connects to a backup before the hub knows (`backup_streams` reserves nothing and is read on every
status check), so stopping a watch there would either stop watches on every status check or race a second connection
onto the line. A line held by a watch therefore stays busy for failover, as any busy line is today: that backup is
skipped while the watch plays. Tune, line move and Switch do stop the watch. Reported to the maintainer.

**Ruling (plan):** a coax channel that is in no Channels DVR lineup plays its main enabled stream only (a watch engine
has no backups: the engines skip backups for a non-numeric channel id). Its other feeds can each be played from the
Feeds list.

## Review Focus

1. A browser that closes the tab without the stop request (no `pagehide` delivery): the response write fails, the watch
   ends within seconds, and the line comes back. Test in Task 3.
2. Two quick Watch clicks in one tab: the first watch is stopped (engine dead) before the second reserves a line, so a
   one-line provider never sees two connections. Test in Task 3.
3. A source with no audio, or with audio that starts late: the browser still gets an audio track and playback starts.
   Test in Task 2.
4. A row key or feed index from the browser that does not exist, belongs to a disabled provider, or a provider switched
   off: 404/409 JSON before any connection is opened. Test in Task 4.
5. A long-running docked player while the grid re-renders, filters change and Prev/Next are used: one `<video>`, one
   fetch, never two streams. Test in Task 6.

---

### Task 1: Hub: `WatchSession` and `open_watch`

**Files:**
- Modify: `app/hub.py`
- Test: `tests/test_hub_watch.py` (create; reuse `tests/fixtures/hub/support.py`)

**Interfaces:**
- Produces: `class WatchSession(Session)` with `watch_id: str`, `reason: str` ("" while playing; "no_video",
  "engine_ended", "taken", "stopped" after); `iter_bytes()` yields engine output and ends on engine exit or
  `WATCH_NO_VIDEO` without video (no restart, no keepalive, no `_health`); `stop(reason="stopped")`.
  `Hub.open_watch(provider_id: str, stream_id: str, name: str, client_ip: str, user_agent: str) -> WatchSession | None`
  (None: unknown or switched-off provider, or no free line; never evicts anything). The engine is started with
  channel id `"w%d" % n` (n from a hub counter). `Hub._evict_watch(provider_ids: set, for_name: str) -> bool` stops one
  watch holding a line of those providers and returns True once its engine is dead and its slot released.
  `Hub.status()` rows for a watch carry `"kind": "watch"` and `"name": "Watch: <name>"`.

- [ ] **Step 1: Write the failing tests**
  - `test_watch_takes_a_free_line_and_close_releases_after_engine_dead`: provider p1 with one line;
    `w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")`, read bytes, `line_status()[0]["used"] == 1`,
    `w.stop()`, engine pid gone before `used == 0`.
  - `test_watch_refused_when_line_busy`: a tune holds p1's only line; `open_watch` returns None and nothing is evicted.
  - `test_tune_stops_a_watch_holding_its_line`: watch on p1's only line, then `h.open("uuid-1", ...)` for a channel on
    p1 returns a session on l1, the watch's `reason == "taken"`, its engine is dead before the tune's engine starts.
  - `test_tune_stops_a_watch_before_a_vod_play`: one line held by a watch, the other by a VOD hold: the watch goes.
  - `test_watch_never_charges_feedhealth`: a fake `_health` records calls; a watch whose engine freezes and ends makes
    no call; `w.reason == "no_video"` after `WATCH_NO_VIDEO` (patched to 0.3 s).
  - `test_watch_ignored_by_backup_streams_and_instances`: a TV session on channel 1 and a watch of one of its
    streams: `backup_streams(1)` is the same as without the watch; a second TV tune of channel 1 gets `instance == 1`
    only from TV sessions.
  - `test_engine_gets_non_numeric_channel_id`: the fake engine command records `"w1"` as its channel id.
  - `test_status_lists_the_watch`: one row with `kind == "watch"`, `name == "Watch: Cat Court"`, provider and line.
- [ ] **Step 2: Run to see them fail:** `python -m unittest tests.test_hub_watch` → errors (`open_watch` missing).
- [ ] **Step 3: Implement** in `app/hub.py`: `WatchSession` overrides `iter_bytes`, `_watch` (keeps encoder and input
  format display, drops health and timeline) and the stall handling; `open_watch` mirrors `_open` for one stream with a
  synthetic channel cfg `{"id": "w%d", "uuid": "", "name": name}`; `_evict_watch` is called in `open` before
  `_evict_vod`, and in `_move_line` and `switch` where they find no free line; `backup_streams` and the
  `instance`/`mine` counts skip `isinstance(s, WatchSession)`.
- [ ] **Step 4: Run:** `python -m unittest tests.test_hub_watch tests.test_hub` → OK.
- [ ] **Step 5: Commit** `Hub: a watch session plays one stream on a free line and gives way to a tune`

### Task 2: Watch pipeline (`app/watch.py`)

**Files:**
- Create: `app/watch.py`
- Test: `tests/test_watch.py` (offline, local ffmpeg; skipped without ffmpeg)

**Interfaces:**
- Produces: `probe(head: bytes) -> dict` (`{"video": "h264"|..., "height": int, "fps": float, "audio": bool}` via
  ffprobe on the bytes; at most `PROBE_BYTES = 2_000_000`); `command(info: dict, hw: str, fmt: str) -> list[str]`
  (`fmt` "mp4" or "ts"; reads `pipe:0`, writes `pipe:1`); `class Pipe` with `__init__(source: Iterable[bytes],
  fmt: str, hw: str)`, `info: dict` (after `start()`), `start() -> None` (buffers up to `PROBE_BYTES` or 3 s, probes,
  starts ffmpeg, a thread feeds the head then the rest), `chunks() -> Iterator[bytes]`, `close() -> None` (kills ffmpeg,
  closes the source; idempotent).
- A source without audio gets `-f lavfi -i anullsrc=r=48000:cl=stereo` mapped as audio with `-shortest`.

- [ ] **Step 1: Write the failing tests** (each builds a 6 s TS with `ffmpeg -f lavfi` into a temp file, feeds it to
  `Pipe` in 64 KB chunks, writes the output, ffprobes it):
  - `test_h264_is_copied_and_audio_is_aac_stereo`: H.264 + AC-3 5.1 in, out: `h264` (same bitstream: `info["video"]
    == "h264"` and the command has `-c:v copy`), `aac` 2 channels 48000 Hz, the output is fragmented MP4 (has `moof`).
  - `test_mpeg2_is_converted_to_h264`: MPEG-2 + MP2 in → `h264` + `aac`, height kept (720).
  - `test_hevc_is_converted`: HEVC in → `h264`.
  - `test_no_audio_gets_a_silent_track`: video only in → an `aac` stream exists.
  - `test_ts_output_for_vlc`: `fmt="ts"` → MPEG-TS with `h264` and `aac`.
  - `test_close_kills_ffmpeg`: `close()` while `chunks()` is being read: ffmpeg's pid is gone within 2 s and the source
    iterator's `close` was called.
  - `test_command_has_no_login`: `command()` given a source never contains a URL (it reads stdin).
- [ ] **Step 2: Run to see them fail:** `python -m unittest tests.test_watch` → ImportError.
- [ ] **Step 3: Implement** `app/watch.py`; conversion uses `transcode.detect_hw(ff)`, `transcode.attempts(plan, hw)`
  first entry, `transcode.video_args(plan, way, False)` with `plan = {"video": "convert", "height": min(height, 1080),
  "bitrate": 6000 if height > 720 else 4000, "fps": fps, "tonemap": False, "source_video": video}`; ffmpeg found like
  `transcode` finds it.
- [ ] **Step 4: Run:** `python -m unittest tests.test_watch` → OK.
- [ ] **Step 5: Commit** `Watch: a live stream repackaged for the browser`

### Task 3: Server: watch registry and endpoints

**Files:**
- Modify: `app/server.py` (routes, `App.watches`)
- Modify: `app/watch.py` (`class Watches`)
- Test: `tests/test_watch_api.py` (create; stub hub and a stub DVR source as in `tests/test_server_api.py`)

**Interfaces:**
- Consumes: `Hub.open_watch`, `WatchSession.stop`, `Pipe` (Tasks 1, 2); `Browser.watch_target` (Task 4; until then a
  stub in the tests).
- Produces: routes
  - `GET /api/watch?row=<key>&feed=<n>&wid=<id>&format=mp4|ts` → long `video/mp4` (or `video/mp2t`) response; JSON
    errors before the first byte: 404 unknown row or feed, 409 cannot play, 503 no line / Channels DVR unreachable.
    `wid` (from the page, `[A-Za-z0-9-]{8,40}`) names the watch; a running watch with the same `wid` is stopped (engine
    dead, line released) before the new one opens.
  - `GET /api/watch/<wid>` → `{"state": "playing"|"ended", "reason": "", "how": "copied"|"converted (GPU)"|...,
    "source": {"video", "height", "fps", "audio"}}`.
  - `POST /api/watch/<wid>/stop` → `{}`; idempotent.
  - `GET /api/watch.m3u?row=<key>&feed=<n>` → `audio/x-mpegurl` attachment `<name>.m3u` with
    `#EXTM3U\n#EXTINF:-1,<name>\n<base_url>/api/watch?row=...&feed=...&format=ts\n`.
  `Watches` keeps `wid -> Watch(pipe, session, reason, started)`, ends entries 60 s after they end.
- Dvr source: `dvr_stream(cfg, device: str, number: str) -> Iterator[bytes]` in `app/watch.py`, `GET
  {dvr}/devices/{device}/channels/{number}/stream.mpg` with a 10 s connect timeout, closed on `close()`. (Path
  confirmed live in Task 9; tests use a stub.)

- [ ] **Step 1: Write the failing tests**
  - `test_watch_streams_until_stop`: stub source of TS bytes; GET streams bytes; `POST .../stop` ends the response and
    `GET /api/watch/<wid>` says `ended`, reason `stopped`.
  - `test_same_wid_replaces_the_old_watch_first`: second GET with the same wid: the first watch's session was stopped
    before `open_watch` was called again (call order recorded by the stub hub).
  - `test_client_gone_ends_the_watch`: the client closes the socket without stop; within 5 s the stub session's
    `stop` was called and its line released.
  - `test_errors_before_first_byte`: unknown row 404, unknown feed 404, `open_watch` None → 503 with "every line" in
    the message, DVR source raising → 503 "Channels DVR".
  - `test_m3u_has_coax_address_only`: body is the three lines, no provider host or login.
  - `test_bad_wid_refused`: `wid=../x` → 400.
- [ ] **Step 2: Run to see them fail:** `python -m unittest tests.test_watch_api`.
- [ ] **Step 3: Implement** routes and `Watches` (writes with `STREAM_CHUNK_TIMEOUT`, `close_connection = True`, the
  `h_stream` socket options).
- [ ] **Step 4: Run:** `python -m unittest tests.test_watch_api tests.test_server_api` → OK.
- [ ] **Step 5: Commit** `Watch: the endpoints that play, stop and describe a watch`

### Task 4: What a row plays: `Browser.watch_target` and feeds

**Files:**
- Modify: `app/guide/browse.py`
- Modify: `app/server.py` (`GET /api/guide/watch?row=` for the dialog's header and feeds)
- Test: `tests/test_guide_browse.py`, `tests/test_guide_api.py`

**Interfaces:**
- Produces: `Browser.feeds(row_key: str) -> list[dict] | None` (None: unknown row). Each feed:
  `{"index": int, "label": str, "detail": str, "kind": "dvr"|"stream", "provider": str, "stream_id": str,
  "device": str, "number": str, "one_line": bool}`.
  - `d:` row: one feed, kind dvr, label "Default", detail "Ch <number>".
  - `c:` row: feed 0 "Default" kind dvr through the first enabled lineup copy Channels DVR has
    (`channels_dvr.device_id(lineup)`, the channel's number there), detail "Ch <number> <Gracenote|XMLTV>",
    `one_line` true when the main stream's provider has one line in total; then one feed per enabled stream of the
    channel on an enabled provider (label provider name, detail stream name). Without a Channels DVR lineup copy, feed
    0 is the main stream (kind stream).
  - `s:` row: one feed, kind stream.
  `Browser.watch_target(row_key: str, index: int) -> dict | None` is `feeds(row_key)[index]` or None.
  `GET /api/guide/watch?row=` → `{"name", "logo", "line": "<source> · <group> · <language>", "feeds": [...]}`.
- No login in any label or detail (`logins.text`).

- [ ] **Step 1: Write the failing tests:** one per row kind with the fields above; a channel on a provider switched
  off has no feed for it; a disabled stream is not a feed; `one_line` true for a provider with one line and
  `max_streams` 1; unknown row → None and 404; a stream name holding a login shows masked.
- [ ] **Step 2: Run to see them fail:** `python -m unittest tests.test_guide_browse tests.test_guide_api -k watch`.
- [ ] **Step 3: Implement** with the rows `_build` already makes (`Row.dvr_sources`, `channel_id`, `provider`,
  `stream_id`) and the config.
- [ ] **Step 4: Run:** `python -m unittest tests.test_guide_browse tests.test_guide_api` → OK.
- [ ] **Step 5: Commit** `Guide page: what each row can play`

### Task 5: Player module (`app/web/pages/watch.js`)

**Files:**
- Create: `app/web/pages/watch.js`
- Modify: `app/web/api.js` (`watch`, `watchState`, `watchStop`, `watchM3u`, `guideWatch` URLs)
- Test: `tests/test_watch_page.py` (Node, fake MediaSource, fake fetch stream)

**Interfaces:**
- Produces: `createPlayer() -> Player` where `Player` has `el` (a container with the `<video>` and its controls),
  `play({row, feed}) -> Promise<void>`, `stop() -> Promise<void>`, `fullscreen()`, `stats() -> object`,
  `onState(fn)` (states "loading", "playing", "ended" with reason text), and one `wid` per player. `feeder(ms,
  mime) -> {push(chunk), end()}`: appends in order, one `appendBuffer` at a time, trims to the last 60 s, jumps to
  `buffered.end - 3` when playback is more than 10 s behind. Mime `video/mp4; codecs="avc1.640028, mp4a.40.2"`, the
  avc1 value read from the `avcC` box of the first chunk when present. `ManagedMediaSource` when `MediaSource` is
  missing. Reason texts: "Every line of <provider> is busy.", "The line was needed for a TV or a recording.",
  "The stream stopped sending video.", "Channels DVR did not answer.", "This browser cannot play video here.".
- `stop()` aborts the fetch and sends `POST /api/watch/<wid>/stop` with `keepalive: true`; a `pagehide` listener
  does the same.
- When `video.play()` is refused (autoplay rules), the player mutes, plays, and shows an "Unmute" button.
- Full screen: `el.requestFullscreen()`, else `video.webkitEnterFullscreen()` (iPhone).

- [ ] **Step 1: Write the failing tests:** chunks appended in order with one append in flight; trim called past 60 s;
  jump when 10 s behind; avc1 string read from a fixture init segment; `play` twice stops the first (fetch aborted,
  stop posted) before the second fetch; error reasons mapped from `GET /api/watch/<wid>`; no `MediaSource` and no
  `ManagedMediaSource` → state "ended" with the browser reason.
- [ ] **Step 2: Run to see them fail:** `python -m unittest tests.test_watch_page`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run:** `python -m unittest tests.test_watch_page` → OK.
- [ ] **Step 5: Commit** `Watch: the browser player`

### Task 6: The Watch dialog, dock, Prev/Next, Watch buttons

**Files:**
- Modify: `app/web/pages/guide.js` (program dialog becomes the Watch dialog; play buttons in `channelHtml` and the now
  and next list; dock)
- Modify: `app/web/app.css`
- Test: `tests/test_guide_page.py`

**Interfaces:**
- Consumes: `createPlayer` (Task 5), `GET /api/guide/watch` (Task 4), the existing `api.guideAiring`.
- Produces: `watchDialog(rowKey, program | null, {play: bool})`; `S.player` (one per page) moved between the dialog
  and `#gdDock` (a fixed box, bottom right, 360 px wide; full width at the bottom at 600 px or less) without
  re-creating the `<video>`; `dockHtml()`; Prev/Next over `S[kept.view]` rows ("3 of 498" from the list's total).
- Layout and texts exactly as the spec's "The Watch dialog" (Prev/Next, header, Now playing card with "Live now",
  Feeds with the playing one marked and the one-line warning under Default: "While this plays, a TV or recording on
  another channel of <provider> may not get a line.", buttons Play here / Full screen / Dock / Open in new tab /
  Open in VLC / Close, player, how-it-plays line, Stats).

- [ ] **Step 1: Write the failing tests:** play button markup per row kind (and none for a row with no feed); dialog
  html has every part in order; Prev/Next index and "n of total"; moving to the dock keeps the same video element
  (`S.player.el` identity) and one fetch; unmount stops the player; the warning only with `one_line`.
- [ ] **Step 2: Run to see them fail:** `python -m unittest tests.test_guide_page -k watch`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run:** `python -m unittest tests.test_guide_page` → OK.
- [ ] **Step 5: Commit** `Guide page: the Watch dialog, the dock and the Watch buttons`

### Task 7: Own tab (`#/watch/<row>`) and Open in VLC

**Files:**
- Modify: `app/web/app.js` (a route not in the sidebar: `watch`, full window, no nav)
- Create: `app/web/pages/watchpage.js`
- Test: `tests/test_watch_page.py`

**Interfaces:**
- Consumes: `createPlayer`, `GET /api/guide/watch`.
- Produces: `#/watch/<encoded row key>?feed=<n>` page: header and player only; plays on open. Open in new tab in the
  dialog stops the dialog's player and opens this address. Open in VLC navigates to `api.watchM3u(row, feed)`.

- [ ] **Step 1: Write the failing tests:** the route parses row and feed; the page plays on mount and stops on unmount;
  the VLC button's address.
- [ ] **Step 2: Run to see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run:** `python -m unittest tests.test_watch_page tests.test_guide_page` → OK.
- [ ] **Step 5: Commit** `Guide page: watch in its own tab or in VLC`

### Task 8: Offline end to end, render, README

**Files:**
- Modify: `README.md` ("## Guide": a Watch paragraph: where each row plays from, lines, the Channels DVR exception,
  VLC, browsers supported)
- Test: offline run (scratch, not committed): real server and hub, the real engine on a local HLS feed and a local TS
  feed (ffmpeg-served), `/api/watch` read with ffprobe; Chromium render.

- [ ] **Step 1: Offline end to end:** real `app.main` on a scratch config with a provider pointing at a local feed
  server; watch a provider stream (HLS and TS feeds, H.264 + AC-3 and MPEG-2 + MP2): ffprobe of 20 s of
  `/api/watch` shows `h264` + `aac` stereo; `POST stop` kills the engine and ffmpeg (pids gone) and frees the line;
  a tune of a channel on the same one-line provider stops a running watch and plays.
- [ ] **Step 2: Render** in Playwright's cached Chromium (no downloads) at 1440 px and iPhone 13, light and dark: dialog
  with the player playing the local feed, dock, Stats, the own-tab page. Read the screenshots; nothing past the
  viewport.
- [ ] **Step 3: README** paragraph; full suite `python -m unittest discover tests` → OK.
- [ ] **Step 4: Commit** `Guide page: README for watching in the browser`

### Task 9: Live check (maintainer's go, nobody watching)

- [ ] **Step 1:** Ask the maintainer for the go. With it, check `/api/status` shows no session and no on demand play.
- [ ] **Step 2:** Confirm Channels DVR's stream path: one `GET {dvr}/devices/<device>/channels/<number>/stream.mpg` for
  an antenna channel, read 5 s, close; ffprobe the bytes. If the path differs, fix `dvr_stream` (new commit with a
  test) before going on.
- [ ] **Step 3:** After a deploy the maintainer approves: watch one Channels DVR channel and one provider stream on an
  idle line in Chrome, then Safari; close; check the line is free in Status.
