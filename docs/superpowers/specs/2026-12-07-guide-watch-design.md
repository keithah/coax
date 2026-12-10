# Guide page: Watch in the browser

Date: 2026-12-07. Builds on the Guide page (`2026-12-06-guide-page-design.md`) and its filters
(`2026-12-07-guide-groups-filter-design.md`).

## Why

The maintainer wants to watch from the Guide page itself, for two jobs:

- **a quick check:** what a channel or a provider stream looks like right now, before adding it, adding it as a backup,
  or tuning it on a TV;
- **real watching:** sit and watch a program on the computer (or phone), full screen.

## Goals

- A **Watch** button on every row of the grid and the now and next list, and in the program details dialog, for any row
  that can play (a coax channel, a Channels DVR channel, a provider stream).
- Watch opens a **player dialog** over the page. From the dialog the player can be **docked**: it becomes a small
  player in a corner that keeps playing while the guide is scrolled, searched and filtered. A docked player can be
  opened back into the dialog. Both have a **full screen** button. One player at a time: Watch on another row
  replaces what plays.
- Plays in current Chrome, Edge, Firefox and Safari on a computer, and Safari on iPhone and iPad (iOS 17.1 or later).
- Closing the player (dialog or dock), leaving the page or closing the tab ends the stream at once and gives back what
  it held.

## Non-goals

- Recording, pausing live TV beyond the browser's own buffer, seeking back, picture in picture, casting.
- Watching on demand titles (Movies, TV Shows): only the Guide's live rows.
- Watching from other pages (Channels, Status). Later, if wanted.
- More than one player at a time.

## Anti-goals (a failure even if it plays)

- A second connection on a provider line in use (CLAUDE.md: never; a 509 can kill a TV's stream).
- A browser watch through coax that keeps a TV or a recording from getting a line (see "Lines"; a coax channel watched
  through Channels DVR is the one accepted exception).
- Any change to what Channels DVR or a TV receives: lineup M3U, XMLTV, the `/stream/<uuid>.ts` output, its audio
  setting, Smart Standby state, recording extensions.
- A watch that keeps running after the player is gone (a closed tab must not hold a line).
- A JavaScript library, CDN or build step (vendor policy, `app/web/vendor/README.md`).
- Logins in anything the browser receives or the log prints.

## Approaches (picked: 1)

1. **coax repackages, the page plays it with Media Source Extensions (picked).** coax runs ffmpeg on the live source
   and sends one long HTTP response of fragmented MP4 (H.264 video, AAC stereo audio). The page reads it with
   `fetch` and appends the fragments to a `SourceBuffer` (`ManagedMediaSource` on iPhone), about a hundred lines of
   plain JavaScript. Same behavior in every browser, no library, and tuner sharing for channels that are already
   in Channels DVR.
2. coax writes HLS (playlist and segments) and the page uses native HLS. Safari plays it; Firefox would need hls.js,
   a library the project does not ship; coax would keep a segment folder per viewer.
3. Hand off to Channels DVR's own player for its channels, coax only for streams not added. Two different
   experiences, and no Channels DVR web player address was verified.

## Design

### Where each row plays from

| Row | Source coax reads | Takes a provider line |
|---|---|---|
| Channels DVR channel (`d:<device>/<id>`) | Channels DVR's live stream of that channel | No (an antenna or TV Everywhere tuner of Channels DVR) |
| coax channel (`c:<id>`) | Channels DVR's live stream of the coax channel, from the coax lineup's source | Only as a normal Channels DVR tune; shared with a TV already on it |
| Provider stream (`s:<provider>/<stream id>`), added or not | coax's own engine on that one stream | Yes, a free line only |

- **Channels DVR live stream:** the device's channel stream (`/devices/<device>/channels/<number>/stream.mpg`). The
  builder confirms the exact path and its query options against the Channels DVR API before relying on it; opening it
  takes a Channels DVR tuner, so the check is done when nobody is watching, one stream, and closed right away.
- A coax channel that is in no lineup Channels DVR has (or Channels DVR is not configured) plays through coax's own
  engine like a provider stream, with the channel's streams in order (its normal failover).
- **Provider streams:** a new hub path opens one engine on that one stream with no channel: `Hub.open_watch(provider,
  stream_id, ...)`. It reserves a line the same way a tune does (`_free_locked`, the provider's limits, the egress
  route rule, kill before release). It never charges or reads Smart Standby, never writes stream history, never
  extends a recording, never evicts an on demand play. The Status page lists it as a session named
  "Watch: <stream name>" with the line it holds.

### Lines

- No free line: Watch answers 503, and the player says every line of that provider is busy. Nothing is opened.
- **A TV or a recording wins.** When a Channels DVR tune finds every line busy and one is held by a browser watch on
  that provider, the watch is stopped to free the line, as on demand plays are today (`_evict_vod`); a watch goes
  first, before an on demand play. The player says the line was needed for a TV or a recording.
- A browser watch of a coax channel's Default feed through Channels DVR is a Channels DVR tune like any other: it is
  not evicted by coax (coax cannot tell it apart), and it shares the tuner with a TV on the same channel. **Accepted by
  the maintainer (2026-12-07):** while it plays, a TV or recording on another channel of the same provider can find
  no free line and fail. The Watch dialog says so under the Default feed when that provider has one line. Playing one
  of the channel's own feeds instead goes through coax and does give way.

### The stream to the browser

- Endpoint: `GET /api/watch?row=<row key>` answers `video/mp4` as one long response, `Cache-Control: no-store`.
  Errors before the first byte are JSON with a clear message (404 unknown row, 409 a row that cannot play, 503 no line
  or Channels DVR unreachable).
- ffmpeg reads the source as MPEG-TS on stdin and writes fragmented MP4 to stdout:
  `-movflags frag_keyframe+empty_moov+default_base_moof`, a fragment at most every 2 s.
- **Video:** copied when it is H.264 (coax's own transcode output always is), and HEVC Main or Main 10 up to 1080p (tagged `hvc1`) when the page
  sends `hevc=1` (its browser says it plays HEVC; if it then fails, the page plays again without it). Anything else
  (MPEG-2 from an antenna, HEVC otherwise) is converted with the encoder the on demand conversion uses (`app/plexserver/transcode.py`: GPU when there is
  one, else CPU), at most 1080p, keeping the frame rate.
- **Audio:** always AAC stereo 128k, 48 kHz, whatever the source (Dolby 5.1 included); the first audio track in the
  user's audio language when there are several, like the engine's choice. No sound in the source: a silent track,
  so the browser's player does not stall waiting for one.
- One ffmpeg per watch. When the response ends (the browser closed it, or the write fails), ffmpeg and the source are
  stopped and the line released, kill before release.

### The Watch dialog (layout from the maintainer's reference screenshot, 2026-12-07)

The program details dialog becomes the Watch dialog: everything about the row and its program, with the player in it.
Top to bottom:

1. **Prev / Next** buttons and "3 of 498": step through the rows of the list the dialog was opened from (the grid's or
   the now and next list's rows, in their order, with the current filters and search), without closing. Stepping
   stops what plays and loads the next row's details; it does not start playing by itself unless something was
   playing (then the next row plays).
2. **Header:** the channel logo, its name, and a line with where it is from: the source (coax, the Channels DVR source
   name, or the provider), the group, and the language when known.
3. **Now playing** card: a "Live now" badge, the program title, its times, the season and episode when the guide has
   them, and the program image. A row with no guide says so.
4. **Feeds:** what can be played for this row, one line each, the one playing marked. For a coax channel: "Default"
   (the channel through Channels DVR, as a TV gets it: "Ch <number>" and its guide kind) and then each of its enabled
   streams (provider, stream name, quality), each playable on its own through coax (takes a line). For a Channels DVR
   channel: its one feed. For a provider stream: that stream.
5. **Buttons:** *Play here* (plays in the dialog), *Full screen* (plays and goes full screen), *Dock* (moves the
   player to the corner, see below), *Open in new tab* (the player alone in a new browser tab, see below), *Open in
   VLC* (see below), *Close*.
6. **The player**, under the buttons: video with play/pause, volume and mute.
7. A line under the player saying how it plays ("Repackaged for the browser by coax", "Converted from MPEG-2 on the
   GPU") and a **Stats** button that shows resolution, frame rate, video and audio codec of the source, bitrate,
   buffer length and dropped frames, updated each second while open.

**Open in new tab:** a page `#/watch/<row key>` with only the player and its header (no sidebar), full window, same
MSE player; it plays on its own and the dialog's player stops (one stream per viewer: the tab takes over).

**Open in VLC:** downloads a one-line `.m3u` (`<channel name>.m3u`) that points at coax's watch address for this row
in MPEG-TS (`/api/watch?row=<key>&format=ts`: the same pipeline with an MPEG-TS output, video copied as for the browser,
AAC stereo), which VLC (or any player set to open `.m3u` files) plays. The address carries no provider login: it is
coax's. It holds a line like any watch while VLC plays.

### The player (page)

- `app/web/pages/watch.js`, a module the Guide page and the `#/watch/...` page import; no library.
- A `<video>` element fed by MSE: `MediaSource` (or `ManagedMediaSource` when `MediaSource` is missing) with
  `video/mp4; codecs="avc1.640028, mp4a.40.2"` (the codec string from the init segment where it differs). Reads the
  response with `fetch` and appends in order; trims the buffer to the last 60 s; when playback falls more than 10 s
  behind the newest data (a stall), jumps to near the live edge.
- Starts muted when the browser refuses sound without a click (autoplay rules), with an unmute button.
- Controls: play/pause, mute and volume, full screen (the Fullscreen API on the player element; `webkitEnterFullscreen`
  on the video on iPhone), dock, close. While docked: open back into the dialog, full screen, close.
- **Dialog:** the page's own `openModal`, laid out as in "The Watch dialog" above.
- **Dock:** a fixed corner box (bottom right, about 360 px wide on a computer; full width at the bottom on a phone),
  above the page and below dialogs. Moving between dialog and dock moves the same `<video>` element, so playback
  never restarts.
- Leaving the Guide page closes the player (unmount), which ends the stream.
- Errors shown in the player, in plain words: busy lines, a line taken back for a TV, Channels DVR unreachable, a
  source that stopped, a browser without MSE.

### Watch button

- In the grid, a small play button in the channel cell (beside the existing add buttons) and in the now and next list:
  it opens the Watch dialog for that row and starts playing. Clicking a program opens the same dialog without playing
  (as today's details); for a program that is not on now, the Now playing card shows that program with its own times
  and the player plays what is on now.
- Not shown for a row with nothing to play from (a Channels DVR channel whose device is gone).

## Testing

- **Offline end to end** (the standard for engine changes): real hub and engine on local ffmpeg feeds (HLS and TS),
  H.264 and MPEG-2 and HEVC sources, 5.1 and stereo and no audio: the `/api/watch` answer plays (ffprobe reads it as
  fragmented MP4 with H.264 and AAC stereo), and closing the request kills ffmpeg and frees the line.
- **Hub tests:** a watch takes a free line only; refuses with every line busy; is stopped when a tune needs its line;
  never touches feedhealth, history or recordings; a closed request releases after the engine is dead.
- **Server tests:** the endpoint's errors, no login in any answer or log line.
- **Page tests (Node):** button markup per row kind, the MSE feeder's ordering and trimming against fake chunks, dock and
  dialog keep one video element, close aborts the fetch.
- **Render** in Chromium at phone and desktop size, light and dark: dialog, dock, full screen button.
- **Live, with the maintainer's go and nobody watching:** one Channels DVR channel and one provider stream on an idle
  line, in Chrome and Safari; a TV tune taking the line back from a browser watch.

## Calls made after the builder check (the designer's, can be corrected)

- **One watch per browser tab.** Each player gets a watch id. Watch again in the same tab stops the old watch (kill
  before release) before opening the new one. Closing sends `POST /api/watch/<id>/stop` (with `keepalive`), so the
  line comes back at once and does not wait for a failed write. Watches from other tabs or devices are independent
  and each needs its own free line.
- **No engine changes.** A coax watch runs the existing engine (hlsloop or tsloop) under a watch id (`w<n>`) that the
  internal API answers: `/internal/channels/w<n>/streams` gives the watch's fixed stream list (one stream, or a coax
  channel's enabled streams in saved order) and `/internal/channels/w<n>` gives no uuid, so recording extension and
  the Channels DVR join check do nothing. If an engine cannot run that way without a change, stop and ask.
- **A watch is invisible to Smart Standby.** No log line of a watch reaches feedhealth or history; `backup_streams`
  and every same-channel count ignore watch sessions, so a TV's failover never changes because of a watch.
- **TVs and recordings win everywhere they need a line:** a tune, a failover to a backup, a line move and a hand
  Switch. A line held by a watch counts as free for them; the hub stops the watch (kill before release) when a TV
  session takes that line.
- **A watch does not retune.** The engine's own reserve and reconnects still work inside it; when it delivers no new
  video for 20 s, or its engine ends, the watch ends. The player reads why from `GET /api/watch/<id>` (reason: no
  line, taken for a TV or recording, source stopped, Channels DVR unreachable).

## Left to the builder

The exact Channels DVR stream path and options (confirmed as above); buffer sizes within the numbers given; button
icons and dock styling in the page's existing look; how the MSE codec string is read from the init segment.
