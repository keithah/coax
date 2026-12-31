# CLAUDE.md: how to work on coax, and what we learned building it

Read this before changing anything. It is the working summary of the project: the project rules, the settled
decisions, and the lessons that cost real time to learn. Most rules here exist because a mistake was made once.

- **How the code works today:** [AGENTS.md](AGENTS.md) (layout, request flow, hub, engines, Smart Standby, tests,
  release, invariants).
- **The full record:** [HISTORY.md](HISTORY.md), the original CLAUDE.md (about 390 KB, Oct 19 to Oct 28, 2026,
  through 1.0.5-4). "HISTORY 4.7" below means section 4.7 there. Read the relevant section before reopening any
  topic it covers.
- **The user guide:** [README.md](README.md).

The provider used for all testing is called "the provider": a typical Xtream Codes panel, three lines with one
connection each, HLS with 10 s segments and about a 60 s playlist window, served from Amsterdam. Its domain
names, IP addresses and all credentials are never written into this public repo.

Contents:
1. [Project rules](#1-project-rules)
2. [Environment](#2-environment)
3. [How coax came to be](#3-how-coax-came-to-be)
4. [Settled decisions: do not reopen](#4-settled-decisions-do-not-reopen)
5. [Lessons, by topic](#5-lessons-by-topic)
6. [Facts and numbers](#6-facts-and-numbers)
7. [Release history](#7-release-history)
8. [Open items](#8-open-items)

---

## 1. Project rules

These rules come from the original author (GitHub `mackid1993`).
Each rule below was stated,
usually after a mistake.

### Scope
- **Do only what was asked.** Propose anything else first and build it on an explicit go. An unrequested
  "Run Auto-match first" empty state had to be reverted.
- **One change at a time**, so results stay readable. Three simultaneous changes (sticky sessions, a new
  address, a VPN change) once made the results unreadable.
- **No spaghetti:** no sidecar tools, no extra layers. **No patching other people's apps.**
- **Fix, do not label.** "That's not a known limitation. That's something you have to fix."
- **Fix forward, do not roll back.** Never roll back or deploy without the maintainer's go-ahead. Do not revert
  releases the maintainer has confirmed are good.
- **Never give up on a stream.** coax retries forever while the DVR is connected. Proposals to give up after N
  seconds, turn off tuner sharing, turn off transcoding, or disable a core feature were all rejected.
- **No knobs.** coax is an appliance: hard-code sensible behavior (user agent, prefix cleanup, Smart Standby).
- **General, not personal.** It must work for any provider, HLS or MPEG-TS, and on low-power hosts. Build for
  the masses: most users have ONE line (one login, one connection) per provider. Nothing may depend on extra
  lines; an extra line can only be an optional bonus on top of something that already works with one.
- **HLS first.** MPEG-TS is used only when HLS is not possible. Nothing may force TS where HLS can play.
- **Gracenote station IDs in the M3U are a hard requirement. Channels DVR is the platform.** Do not suggest
  another player. Channels DVR stays the default platform; Kodi, Jellyfin and others are supported through the guide
  output on the Settings Guide tab (Dec 8, 2026). coax also serves its own client apps through `/client/v1` (Dec 22,
  2026); Channels DVR stays the default and never needs an account. The Kodi add-on (repo coax-pvr) uses `/client/v1`
  like every coax app, and its own `/pvr/v1` is gone (Dec 22, 2026).
- **When porting, keep every feature and every piece of documented research**, but improve rather than copy
  blindly.

### Testing
- **Proportionate testing.** No million tests, no syntax check for a one-line text change, no overnight runs
  unless asked ("If you do it right, there should be no need for overnight runs"). Long soaks mostly measure
  the provider; each live test has one specific job.
- **Think first, then one test.** Derive the math, get a review, run one confirming test. Hours were lost to
  loops of 5-minute guess-and-test.
- **Simulate rather than wait.** Reproduce from logs and fixtures, offline, instead of waiting for a live repro.
  Offline end-to-end runs (real hub, real engine, local ffmpeg feeds) are the standard for engine changes.
- **Verify UI bugs in Node** (jsdom against a fake fetch) before and after the fix.
- **Read results before tearing anything down.** Runs were lost to containers that expired first.
- **Reviewers: fresh, read-only, time-capped.** Review rounds hit diminishing returns fast; act on observed
  evidence ("we are finding bugs that don't exist").
- **Render UI changes before shipping.** Real server with scratch data, Playwright's cached Chromium at phone
  and desktop size, screenshots read (AGENTS.md "Layout checks"). Do not download browsers for it; a WebKit
  download was removed for that reason.
- **Never build a Status or card change after only a syntax check.** Run the changed function against the live
  config or a test.

### The live system
- **Never restart or deploy coax while someone is watching or testing, without asking.** A restart cuts the
  stream and wipes finished, unsaved Auto-match results (it happened twice).
- **Never block the stream a viewer is watching for a test.** Force a switch with reorder plus retune, then
  restore the channel order and any blocks. Live candidates are tried one change at a time, each run
  offline for a few seconds on real data of that feed first.
- **Never open a second connection on a provider line in use.** One connection per line; a second returns 509
  and can kill the stream. Probes use an idle line, or none. Live tests: one test stream on the whole account,
  only when no one else is using the account.
- **Never touch the host's network, DVR or other services beyond reading** unless asked.
- **Back up `config.json` before any rebuild or config edit.**
- **Believe the symptom.** What the viewer sees on screen is data. The Apple TV, the Mac app, Wi-Fi, the LAN and
  "the provider" were each blamed wrongly at some point. Measure; do not argue.
- **Credentials never go into chat.** Mask logs, URLs and rows before printing. Never paste secrets into
  configs through chat (the display masks them and breaks the file); write files directly.
- **Never kill by name or text pattern on a live host** (`pkill -f` matched the agent's own shell, and once the
  profile's log text, killing a live stream). Use PIDs.

### Communication
- Concise, technical, no hedging, no hype, no em dashes, American English everywhere.
- Give a status when work runs long, but do not stop to ask permission once the maintainer has said go.
- **No time estimates.**
- Say exactly what was tested and what was not. Never claim a test that was not run. Never call something a
  "known issue" that was only seen in a simulation. Separate realistic risk from theoretical.
- Forum posts and changelogs: in the maintainer's voice, brief, no AI speak, no invented history, nested one level
  under a bold version-and-date bullet. Only when the maintainer asks for one: small follow-up builds (UI fixes and
  the like) get no changelog entry.

### Repo and releases
- **README:** plain English, no versioning language, no list of fixes. Explain features, settings and the
  research behind them (keep "Why 3%"). Describe the one-click Add to Channels DVR and the automatic sync.
  Transcoding is highly recommended (always on unless "running on a potato"). Do not imply coax depends on
  provider keyframes. HLS is strongly preferred, stated near the top. Verify a whole section against the code
  when a single row is reported wrong. Keep the Fancy Bits / Channels DVR non-affiliation notice at the top and
  the ah4c credit (README and file headers). The HLS box says "source", not "provider" (final, after going
  back and forth). Explain the daily cleanup transparently.
- **Install docs:** no `curl` downloads. Compose files and `.env` examples are embedded in collapsed
  `<details>` blocks and must match the repo files.
- **Compose files follow ah4c's style:** no editing needed; every setting is `${VAR:-default}` with a comment;
  runs with an empty `.env`; GPU by variables (`GPU_DEVICE`, `DOCKER_RUNTIME`), never commented blocks; required
  values use `${VAR:?message}` (`LAN_SUBNETS`, `VPN_SERVICE_PROVIDER`). `.env` examples: commented, one setting
  per block, values only for what must be there, never one platform's path, never one user's own VPN setup.
- **VPN compose:** Gluetun unpinned, configured by environment variables only. It must offer VPN DNS
  (`DNS_UPSTREAM_RESOLVER_TYPE=plain` plus `DNS_UPSTREAM_PLAIN_ADDRESSES` with the port, `IP:53`). DNS filters
  (`BLOCK_*`) default off in the compose and are left out of the `.env` example. When a compose variable is
  renamed, note it in the release so existing `.env` files (the production server's included) are updated.
- Screenshots use made-up channels (Raccoon Network HD, Cat Courtroom...). No Unraid labels in repo compose files.
- Issues and pull requests are accepted (Dec 26, 2026; before that neither was); see CONTRIBUTING.md. Forks welcome
  (MIT). Rare updates are deliberate.
- **Images:** published only by manual dispatch (`gh workflow run image.yml -f version=X -f tag=latest`),
  amd64 and arm64. The maintainer names versions: a feature gets a new number, a fix build is
  `<version>-<YYYYMMDD>-<n>` (n counts that day's builds from 1; Dec 10, 2026).
  Every build is stamped: `scripts/stamp-version.sh <version>` writes `app/VERSION` (gitignored; CI runs it
  with the version input, else `<tag>-<commit>`), the UI shows it at the bottom of the sidebar, `/api/version`
  returns it and the startup log line includes it. Local builds: `scripts/build-image.sh <version>`.
- **Commits:** one fix per commit, so a change can be traced or reverted on its own. After pushing a split
  series, confirm the pushed tree is byte-identical to what was tested.

---

## 2. Environment

| Host | Role |
| --- | --- |
| The production server (Unraid, i7-12700K with iGPU, RTX 4060) | Channels DVR (:8089), coax (:7780, Compose Manager project `coax`), `coax-gluetun` |
| The development machine (Mac mini) | git work in `~/src/coax`; scratch outside the repo |
| A Mac (MacBook Pro) | builds and offline tests (has ffmpeg, Colima) |
| An Apple TV | main viewing client |

- The Channels DVR Mac app is the iPad app; the Mac shows as "iPad" in `/dvr/activity`.
  Mac "output drops" come from 120 Hz ProMotion against 59.94 fps, not from the stream.
- coax data on the production server: `/mnt/user/appdata/coax/data/`. Deploy: back up config, then in the Compose Manager
  project folder pull and `up -d --no-deps coax` with both `compose.yaml` and `compose.override.yaml`.
- Prefer a real build to hot-copying files into the container ("Don't swap out a file").
- The production server's containers stop at 3:00 AM Sunday for backup; `/tmp` in a container does not survive it.
- Gluetun: static WireGuard exit, env vars only, not pinned. After Gluetun is recreated, recreate every
  container on its network. Inside its namespace use `127.0.0.1`, never `localhost`. Custom WireGuard needs an
  endpoint IP (not a hostname), an IPv4 address, the preshared key if used, and `FIREWALL_OUTBOUND_SUBNETS` set
  to the LAN, or nothing reaches Channels DVR.
- Overnight or long monitors run next to coax on the production server (a monitor on the development machine got "No route to host"), read-only.

---

## 3. How coax came to be

Short version; HISTORY section 3 has the detail.

1. **Oct 19 to 20.** The provider's streams dropped every 30 to 50 minutes in Channels DVR. Causes found: second
   connections opened by other tools on the same account (a Dispatcharr web player, account saves), then real provider
   closes that exhausted Dispatcharr's 3 hard-coded retries. HLS input beat MPEG-TS because segments can be
   retried. A Gracenote station ID matcher was built (its rules live on in `app/guide/gracenote.py`).
2. **Oct 20 to 22.** m3u-editor tried and dropped (no pre-buffer). The provider delivers at 1.00x real time on
   every route: stalls are the provider not publishing on time, not bandwidth. A Streamlink loop plus a
   persistent ffmpeg remuxer gave the first real cushion.
3. **Oct 23 to 27.** An inline Python Dispatcharr stream profile ("hlsloop", later "tsloop" for MPEG-TS) grew
   into the engine coax uses today: resume at the next unsent segment, catch up at full speed, in-process
   failover to backup streams with continuous timestamps, a hidden reserve paced by video timestamps, a head
   start for each joining Channels device, null-packet keepalive, recording extension, transcoding with the
   whole chain on the GPU, and the 3% refill. A separate backup streams app added failover feeds in bulk.
4. **Why coax.** As a Dispatcharr subprocess the profile could only see a URL and stdout: no clients, no lines,
   no other channels, no state, and Dispatcharr's chunking, log filtering and launch behavior in the way. The
   decision was to own the whole stack.
5. **Oct 27 to 28: coax.** Built by eight parallel agents, then hardened release by release (section 7).
   The engines were ported nearly verbatim so the proven track record carried over; the hub follows ah4c.

---

## 4. Settled decisions: do not reopen

Each was decided after real evidence. Reopen only with new evidence and the maintainer's go.

- **No sound-against-picture detection.** coax does not detect or block for sound off its picture. Every
  method failed: a single-feed onset method read +/-3 s of noise; a two-feed comparison judged against the
  failing stream and blocked a good backup (its "second reading" used the same bad reference). ML (SyncNet,
  Synchformer) was rejected. Out-of-sync feeds are the provider's (they play the same in VLC) and are disabled
  by hand with Switch and Disable on the Status card. (HISTORY 4.7, 4.8)
- **ffmpeg probe stays at 1 MB / 1 s.** The 5 s probe and `-muxdelay 0 -muxpreload 0` of 1.0.4 were believed to
  fix an HE-AAC lip-sync bug; the feed was out of sync at the provider and both were removed. (HISTORY 4.6, 4.7)
- **Transcode audio:** `aresample=async=1:min_hard_comp=0.1` per input (plus `asetpts=PTS*x,atempo` in a refill,
  with video `setpts=PTS*x`, both from 0), no `first_pts`, never `async=1000` (it stretched audio 5 s off on a
  healthy feed). Output fixed per DVR connection by the user's setting (Dolby Digital 5.1 640k, or AAC stereo
  192k). Never an encoder restart or filter rebuild for an audio change (restarts show on screen; no gaps are
  acceptable): the audio feeder (aslots) gives ffmpeg one input per exact format, so 5.1/stereo ads,
  codec switches, track moves and dropouts only move the audio between inputs. A rebuild in a multi-input graph
  dropped 0.13 s at random (7 of 15 runs); with fixed-format inputs, 0 of 30. `-drop_changed:a` is gone.
  `-dts_delta_threshold 86400`: ffmpeg never rewrites timestamps after a jump; the engine continues the
  timeline itself. `FfmpegArgsTest`, `TranscodeAudioTest` and `tests/test_audio_slots.py` pin these.
- **Passthrough is called passthrough** (`-c copy -copyts`). Do not rename it to "remux".
- **Transcoding is the right tool** for a fixed output format across feeds and for the 3% refill. Every
  passthrough alternative failed: a new MPEG-TS program at a switch froze the Apple TV permanently; dropping
  frames stuttered; declaring 59.94 fixed only the label; forcing a reconnect left audio off; ranking feeds
  at tune time caused 509s; stretching timestamps in passthrough dropped frames. A hybrid (passthrough until a
  switch) would bring back the mid-stream format change. The chain is GPU end to end (about 10% of one core
  for 1080p60 on VAAPI).
- **The 3% refill:** restart the encoder at the two edges with the speed fixed from the first frame, wait for a
  keyframe, correct the audio lead. Never live speed commands (`atempo` loses about 20 ms per command; a
  motion-following rate put audio 10 s off). Never change pitch, never let audio lead early. "Why 3%" stays in
  the README. (HISTORY 3.7, A.6, A.7)
- **Hub = ah4c model, with shared streams:** one playing stream, one engine, one line slot, kill then release. Until
  Dec 27, 2026 every connection had its own engine ("no fan-out"); reversed on the maintainer's go after two viewers
  held two connections to one source stream for hours, on NFL Network and on that game's channel. Now a tune joins a
  stream that is already playing when it is the one the tune would pick (for a game channel: any stream sure to have
  the game), whoever opened it: Channels DVR, an app, Plex. A recording gets its own stream while a line is free. Not
  shared: a direct-HLS lineup's HLS and MPEG-TS viewers of one channel (HLS cut from the shared stream is, Dec 27), a browser watch, a protected (DRM)
  play. A quality limit is the viewer's, never the stream's (the maintainer, Dec 27): the shared stream comes from the
  provider once and unlimited, and coax encodes it again for that viewer alone.
- **Auto-match suggestions are a holding pattern, never approval.** Checked suggestions are kept (on the server,
  across reloads, devices and restarts) until Save or Discard; nothing applies them for you. The old autosave
  that applied checked items was removed (it approved checked items instead of just keeping them
  for review). Everything reviewable shows under **To review**.
- **A channel's guide is one source: a Gracenote station or an XMLTV id, never both.** Picking one clears the
  other, Auto-match's station replaces the XMLTV id, and `config.one_guide` drops the XMLTV id beside a station
  on every load and save (1.0.6-6; 143 channels of the test lineup had both). Lineup-level "Both" (station, XMLTV
  for the channels without one) is unaffected.
- **Reordering streams never switches.** Dragging a stream on the Status card (or reordering in the stream
  editor) only saves the order (main stream at the next tune, tiebreak in the score-ranked failover list); switching is the deliberate **Switch** button.
- **On demand: available, Add all, hand-picks.** The Providers page only makes groups available (so a user can keep
  adult and foreign groups out of the catalog); nothing goes to Channels DVR until a title is hand-picked and saved
  or its group has Add all. Add all means every title, now and later: no hand-picking or single removal inside it,
  turning it on absorbs the group's picks, turning it off removes the whole group (confirm first, with the count).
  Add all groups keep the old dedupe (one copy, labeled with both groups). Groups are Channels DVR labels on the
  titles, not collections (1.0.9-1: big collections opened slowly; old ones are deleted on the first sync). Hand-picked copies may be duplicates on
  purpose (a smaller copy for a slow connection): tag them, never block them. "Maximum quality" was proposed and
  rejected. No database: JSON and memory. Hand-picks go ahead of any Add all backlog. A pick deleted in Channels DVR
  is dropped, never re-added. Every title stays listed in Movies and TV Shows (Channels DVR search only finds
  titles there).
- **The guide index is SQLite** (Dec 6): one file per guide source in `/data/cache` (`guide-<source>.db`), for the Guide page's
  search over every provider's whole guide. It can always be rebuilt and is in no backup. On demand stays JSON and memory.
- **Channel collections are channel lists, not category rules** (Dec 3). coax writes `coax-<id>` entries into the
  collection; a `categories` rule would pull in other sources' channels. In any collection, the maintainer's (the
  default answer when a name already exists) or coax's own, coax only ever removes entries it added; coax channels
  put there by hand are never claimed, and a collection coax made is deleted only when nothing of the user's is in
  it. A collection whose name changed since coax linked it (renamed, or another Channels DVR) is never touched.
- **On demand goes to Plex first** (Oct 31): coax serves a virtual Plex server ("Coax", WonkVOD's design,
  MIT, credited in the README and THIRD_PARTY_NOTICES.md) with identity, certificate and access checks from the
  `coax-plex` sidecar (official `plexinc/pms-docker`, never patched) and its two control libraries *Coax Movies*
  and *Coax TV Shows*. Channels DVR stays possible but slowed to a crawl at 92,000 movies (every movie request
  walks its library): every Channels on demand description says large libraries slow it badly and points to
  Plex. Each title and each group's Add all has its own Channels and Plex choice (`plex_all`, `plex_picks`).
- **On demand rules name no player** (it has to work for everybody; Nov 2). They go by how a player reads and what the
  app reports. One provider connection per play, and a player's new title never opens beside its old one, not even to measure.
- **On demand lines:** stop report at once, reported pause or converter or probe 8 s after the reads end, else 45 s. 8 s for
  everyone was tried: the line blinked through normal playback and a one-line provider could lose it in the gap. A pause
  cannot be seen over HTTP, so it cannot be instant without a report.
- **Browsing reads no file** (scrolling opened a line per episode). The file is read at the play queue, and that read must stay:
  without it Plex for Apple TV asks for a conversion of every first play.
- **Always convert old formats** (off by default, Plex only: Jellyfin and Emby convert for themselves) lists what is left alone, H.264,
  HEVC, AV1, VP9, VVC in MKV, WebM, MP4, M4V, MOV, TS, MPG; everything else converts, MPEG-2 included. MPG stays on the list:
  Channels DVR records H.264 in it. A failure cannot be caught and recovered from, so the choice is made up front. A deliberate
  exception to the no-knobs rule.
- **Event groups carry a per-group tag and time zone** (Dec 3). A provider group is marked as event slots by the user, with the
  zone its names are written in, because a bare time such as "10:30am" cannot say its clock and a wrong guess puts a recording
  hours off. A deliberate exception to the no-knobs rule. Everything else is fixed: slots are listed only with an event today or
  airing now, hiding never edits config (the one config edit is the channels switching to XMLTV when a group is tagged), and a
  channel is always Gracenote or XMLTV.
- **Slot and team channels are never listed; a game is a game channel** (Dec 11, replacing Dec 8's "A game is
  listed once, on the kind Settings picks"). A channel in an event group is a source only: it is in no output (M3U,
  XMLTV, HDHomeRun, Xtream Codes, channel collections, the DVR sync), whatever its event is doing, and keeps its
  number reserved so no other channel moves. It stays in config and on the Channels page (*Source only*), and a tune
  of its address still plays. A game appears only as a game channel (6000 to 6299) when its league or team is in the
  guide. Settings > Sports schedules > *Games on team and event channels* and the collapse behind it are removed
  (an old config's `events.prefer` is ignored). The lending of streams between slot and team channels was removed
  with D1 (Dec 12, 2026): a slot or team channel tuned by hand plays only its own streams.
- **The UI works on a phone** (quick fixes are often made from a phone).
  Check every page and dialog at phone width before shipping a UI change.
- **Tuner sharing stays on.** A joining Channels device starts at the newest byte; coax gives each join a 5 s
  head start from the reserve.
- **Recordings:** never alter the stream for a recording (a flush made live viewers jump 60 s). Extend the
  Channels job instead: measured delay plus 45 s, at most 3 minutes, on top of the user's padding, once,
  stored on disk.
- **Smart Standby rules:** the user picks the streams, coax picks the order. Act only on real trouble; what
  the reserve absorbs is ignored. Block for long periods (12 h, 24 h, 3 days), never delete. Only a proven
  stream (10 clean minutes) becomes main. Move once, never rubber-band. Notifications go to the bell with Undo.
- **Provider priority is the order of the Providers page** (Dec 9; game channels excepted, Dec 26, 2026). A game
  channel plays the user's own channels that list the game, lowest number first, then the other sources (those
  confirmed to have the game before network-name guesses, Dec 27, 2026; the Sports page's sources too), and tunes and fails over in that stored
  order. A game that is on keeps its first stream (while it is still matched or listed, or is a tuner). Elsewhere Auto-match saves backups in the Providers order (your own
  order still wins), and a main stream from the channel's top-priority provider is never moved below a
  lower-priority provider's stream; only a proven stream of the same provider may take its place.
- **Antenna: Channels DVR plays its own tuner; everyone else plays through coax** (Dec 26, 2026, replacing Dec 9's
  "transcoding decides the route"). A tuner Channels DVR has, when it is the stream the hub would tune, goes to it as
  its own address, so a coax restart should not touch it, and there is no failover there (accepted). Checked
  live Dec 26: Channels DVR plays and records its own address from a playlist, connecting to itself for it, so its
  activity lists one connection more than there are viewers (`dvrmon._drop_own`). Through coax the antenna is always transcoded from MPEG-2,
  whatever Transcode says, and can fail over. Still no passthrough switch from MPEG-2 to H.264 mid-stream (it can
  freeze the player). Exception (Dec 27, 2026): coax's own apps decode MPEG-2 where they can (`source_url`,
  `?as_sent=1`, while Transcode is off) and take the converted stream only when that fails; no failover there.
- **coax never answers the HDHomeRun search of the Channels DVR set in Settings** (Dec 9): it has coax by M3U, and a
  tuner source would list every channel twice.
- **A renumber is fixed with a whole-guide refresh, never by removing and re-adding the source** (Dec 9). Channels
  DVR files guide programs by channel number, and only `PUT /dvr/guide?force=true` repairs it (measured on production
  Dec 8); a re-added source loses favorites, hidden channels and manual mappings.
- **Event slots and fight cards** (Dec 9): a fight card's early prelims, prelims, main card and a multiview are
  separate programs, never one listing; a game stays listed an hour past its expected end; in a slot group a bare
  slot number (`EVENT 26`, `PPV 07`, `[PPV EVENT 37]`; padded, a plain label, or the group's own slot label) is idle.
- **Auto-match does not trust provider tvg-ids or FAST look-alikes on their own** (Dec 9, from live lineups): a
  shared tvg-id is sure only when the names agree, and streams in a FAST service's group (Pluto, Tubi, Samsung, Plex,
  Peacock Live ...) are backups only through the channel's Gracenote station or call sign.
- **Switching is a last resort:** stay on a slow or briefly stalled feed to keep the viewer's place; switch on a
  placeholder, a dead feed (before the reserve runs out), a stuck download, audio and video timestamps more
  than 3 s apart, or a feed that stays far below real time for minutes (HLS below 0.75x while the reserve
  drains, TS below 0.85x with the reserve nearly empty, 5 minutes). An HTTP 410 switches at once, whatever the
  reserve (Dec 20, 2026: the provider says the stream is gone; the one trigger that does not wait). Antenna signal errors are one more trigger
  (Dec 26, 2026): errors only, never strength or quality, only to a backup checked to send video, and never off a
  stream picked with Switch.
- **Auto-match:** backups come only from the provider's selected groups (searching the whole catalog once
  matched a Polish Comedy Central), and the Gracenote region (Settings > Auto-match region) decides which
  stations are trusted. Unmatched channels stay listed ("Everything has to be matched").
- **Settings live in coax's config, typed by the user.** No environment variables for app settings (Dispatcharr
  once wiped them with `su -`), no auto-discovery of Channels DVR, and no guessing of coax's own Base URL
  (required, verified via `/healthz`; the request-Host fallback was removed).
- **User agent hard-coded** to `TiviMate/5.1.6 (Android 12)`. Prefix cleanup always on.
- **Version pinning:** coax pins everything (base image digest, Debian snapshot, pip hashes, Jellyfin ffmpeg by
  checksum, action SHAs); Gluetun is not pinned (security fixes).

---

## 5. Lessons, by topic

### Process and judgment
1. Believe the symptom; measure before explaining. The screen is data.
2. Verify a claim against code, docs or a test before stating it. Mark inferences as inferences.
3. Trace every setting to the code that reads it before recommending it (six m3u-editor retry variables only
   applied to its TS path).
4. Test the provider directly before claiming its behavior; never generalize from another provider.
5. **Before changing ffmpeg for a desync, play the provider URL in VLC on an idle line.** It settles "feed or
   coax" in minutes; skipping it cost six releases (1.0.4-2 to 1.0.4-7).
6. One good run does not prove a fix for an intermittent problem (a 40-minute in-sync run was coincidence).
7. When different fixes give the identical number, suspect the measurement (a 3.36x "burst" was a sim artifact).
8. A stream keeps the code it started with; check which build a running stream is on before diagnosing.
9. Check concurrent test traffic before saying "not us" (a test agent's streams caused 509s on a live stream).
10. Read crash reports and logs before blaming code, hardware or the network.
11. Agents drop requirements; verify their output against the original request. Steering messages to agents that
    already finished are lost. Long-writing agents must write incrementally to files.
12. A fresh, adversarial, read-only review with the history's settled decisions in its brief finds real bugs
    (the 1.0.6 review found a 509 window, a dead handoff rule and a timestamp jump on every hand switch).

### Live safety
13. Never two connections on one line. A read must never reserve a resource. Release a slot only after the
    engine on it is dead.
14. Never restart, deploy or roll back while someone is watching, without asking.
15. Never kill by name or text pattern on a live host; use PIDs.
16. Tests run in throwaway containers or offline, limited in CPU and count; no frequent `docker top`/`exec`, no
    large captures on the production server; read and copy results before removing anything.
17. Never print logs, URLs or rows that can contain credentials.

### Streaming engine
18. Many providers do not mark keyframes or start segments on them; never depend on it. When no keyframe is
    found, start at a packet that has timestamps.
19. Providers resend overlap after a TS reconnect; dedupe whole PES units, not packets.
20. A failover clock measures delivered video, not playlist movement. HTTP 200 is not proof of video.
21. Rejoin a backup only as deep as the outage, accumulated across hops.
22. Pace output by video timestamps, not bytes. With a GPU encoder, pace on its output, and keep feeding it
    while its output is silent (it holds seconds).
23. A joining Channels device starts at the newest byte: give each join a head start; never lower the lead by
    pausing output.
24. Keepalive must be gated on real liveness (writer and fetch loop), or it hides a wedged process.
25. Restarting an encoder at a switch or refill waits for a keyframe and corrects the audio lead.
26. Every switch, restart or hand switch must continue the output timeline (`-output_ts_offset`) from where the
    output actually ended, a partly sent segment included. A new remuxer without it jumps the clock (1.0.5-4
    jumped about 5,000 s on a hand switch in passthrough).
27. A process restarted on a new stream must not inherit the old stream's failure clock, stuck flag or player
    lead. A new DVR connection has no player lead.
28. Every download needs an overall deadline, not just a read timeout; a trickling provider otherwise holds the
    fetch loop while the reserve drains. Always close responses so no connection lingers.
29. Detection windows delay recovery detection; count them in timing margins (HLS refill waits 75 s, TS 60 s).
30. Use hysteresis or a minimum dwell on threshold logic; the HLS reserve is a sawtooth by segment size.
31. A guard that restarts something must not restart it forever, and its own kills must not be read as a
    different failure (1.0.5-4's silent-audio guard restarted every 15 s on a feed without audio and switched
    decode to the CPU).
32. A counter that an exception path resets must not be reset by the exception it counts (the TS
    short-connection handoff never fired).
33. An ended playlist after proxy errors is usually a hiccup; wait on the reserve. Only a minute of it, outside
    proxy errors, counts as an offline placeholder.
34. A line-wide error burst (407 proxy errors) is the line's fault, not the stream's; do not charge the stream.
35. Never alter the stream for a recording; extend the Channels job (idempotent, capped, keeps the user's
    padding, stored on disk, written before the PUT).
36. Keep the provider's timestamps through jumps and give audio and video one clock, or a dropout becomes a
    permanent offset.
37. Run every candidate ffmpeg command offline for a few seconds on real data of that feed before it reaches a
    live server (`-map 0:a:0` with a short probe crash-looped a live stream).
38. After any live code patch, check for undefined names (`pyflakes`); a removed helper crashed a live stream.

### On demand
53. Reconnects do not slow the provider (98, 40, 178 Mbps straight after 25 in a row); it goes silent by itself for 5 to 30 s. The
    "provider slows down" theory hid a scheduling bug: a 34 s piece was playback waiting behind small reads.
54. Replay the player's real requests, in order, against the fake provider. A made-up player passed tests that the real trace failed.
55. A rule shaped to one symptom ("small reads") misses the next: a 4 MB piece of the old episode took a second line.
56. A reported symptom may be a word away from what was meant: "old episode opening" was a connection, not a picture. Ask once.
57. A new test must fail on the old code. Several timing tests passed on both until replaced with direct ones.
58. A restart guard that checks for running plays misses a play pressed a second ago: announce a restart before doing it mid-testing.
59. A playlist with no end shows LIVE and cannot seek in an app that was only handed an address; the whole title up front can.

### Hub, Smart Standby and logs
39. Engine log wording is an API to the hub: `PROBLEMS` and the timeline patterns match any line containing the
    phrase. Grep them before adding or rewording a log line (an informational line once blocked a good stream
    for 24 h).
40. A comparison is only as good as its reference; a second reading against the same reference is not
    independent. A check that cannot tell good from bad is removed, not tuned. One noisy reading never blocks.
41. A test that blocks a stream looks exactly like a real fault; one failure must not block.
42. A disabled stream never plays, backs up or becomes main; a channel with one enabled stream is never blocked.
43. Check that the object you call a method on has it (`Hub._kill` did not exist; 1.0.5-2).
44. Never let a broad `except` return empty data or swallow an error silently; log it. Never reuse a variable
    for a different kind of value (1.0.5-4's empty stream list).

### Config, providers and UI
45. Server validation ignores unknown fields rather than rejecting a whole save.
46. Saves add to the server's current state; never send a stale full list.
47. Keep unsaved user work somewhere that survives a reload or restart; never tell the user to relaunch
    something that holds unsaved work.
48. Update UI cards in place; rebuilding on each poll flashes.
49. Check how a host launches a subprocess before relying on its environment.
50. Provider API calls (catalog, guide, Test) use an idle line; an empty provider answer never replaces a good
    catalog; stream ids must survive reorders and renames, and channels follow renamed ids.
51. The DVR sync must compare exactly what the DVR downloads, or changes slip through (provider renumbering).
52. Keep the README accurate and complete; review it against the code after changes.

---

## 6. Facts and numbers

- **The provider:** 10 s HLS segments (EXTINF matches real duration), about a 60 s playlist, no
  `EXT-X-PROGRAM-DATE-TIME`, no broadcast clock in the stream. Delivery 1.00x with dips; segment downloads
  about 10x real time; publish gaps 6 to 15 s. TS connect burst about 20 s then real time; TS reconnect overlap
  5 to 21 s. Errors seen: 403, 406, 407, 500, 509, 522. Offline placeholder: an `#EXT-X-ENDLIST` playlist (HLS),
  a redirect to `black.*` (TS). Frequent channel restarts with timeline jumps. "4K" streams are 1080p. Feeds of
  one channel differ in frame rate and resolution. About 55,900 streams, 10,246 with a tvg-id.
- **Channels DVR:** tuner sharing `dvr.tuner-sharing` (stays on); joiners attach at the write head; about a 6 s
  watchdog; "901 Tuner Unreachable" after 20 s; `/dvr/activity` lists live streams and recordings separately;
  `PUT /dvr/jobs/{id}` with a new end time works on a running job; custom M3U sources at
  `/providers/m3u/sources/<key>`; loads the first 750 channels of a custom source; uses mpv. Guide programs are
  filed by channel number: after a renumber only `PUT /dvr/guide?force=true` fixes them (a source reload and the
  lineup's guide download do not; measured Dec 8). Its own HDHomeRun search is never answered by coax.
  It holds only about 6 s of an HLS source and plays at the newest segment of the playlist (`tuner.hls.buffer_seconds`
  in `/dvr/activity`, 5.2 to 7.4 over a minute of a live direct-HLS stream, Dec 13, 2026). Recordings by hand:
  `POST /dvr/jobs/new` answers the job (`ID` `<time>-ch<number>`), `DELETE /dvr/jobs/<id>` answers 200, then 404 for
  a job already gone, and the same airing or another can be made again at once (checked on production Dec 13).
- **Event lookups:** slot names starting 6 h back (`RESOLVE_BACK`) to 48 h ahead (`RESOLVE_AHEAD`), after each
  pass that is not the 5-minute tick; a miss is asked again after 2 h (`RESOLVE_RETRY`); one team and a time match
  within 30 min (`CLOCK_NEAR`); a Gracenote airing and an ESPN game within 1 h are one game (`AIRING_NEAR`);
  listed 1 h past the expected end (`OVERTIME`). `LENT_CHECK` (the minute check of a borrowed stream) was removed
  with lending (D1, Dec 12, 2026).
- **HDHomeRun:** discovery on UDP 65001 and SSDP UDP 1900 (Linux only, through the discovery compose files);
  TunerCount sums each provider switched on (its line limits, capped by its total stream limit), 10 when a
  provider has no limit at all (FastChannels always). As a provider: `/lineup.json`,
  plays from `:5004/auto/v<channel>`, DRM channels left out; coax holds no more tunes than its `TunerCount`.
- **Antenna signal** (the maintainer's tuner and DVR, Dec 26, 2026): one channel ran 63 to 81% signal quality with
  100% symbol quality, so low quality is not trouble; another averaged 99% symbol quality with a moment at 0%. The
  DVR's `signal.count` rose by 2 or 3 between reads 5 s apart, so an unchanged answer is stale. Starting thresholds,
  never seen against real trouble: symbol under 90 three readings running, 0 twice, or recent errors 20+ twice.
- **coax engine constants:** HLS reserve about 56 s plus a 4 s player lead; TS reserve about 20 s, lead 3 s;
  5 s head start per joining device; keepalive after 2 s (HLS) / 3 s (TS); no new video 60 s hands off (sooner
  near an empty reserve); A/V timestamp hold 3 s; refill 3% below half reserve (after 75 s HLS / 60 s TS, not
  within 90 s of a tune or switch, edges 60 s apart) until three quarters; recording extension delay + 45 s,
  max 3 min.
- **coax hub constants:** frozen engine 25 s; no video 90 s retunes (every second retune moves line); backoff
  doubling to 15 s, none for a hand switch; line cooldown 5 s; null packets only on 188-byte boundaries after
  video.
- **Smart Standby:** placeholder blocks at once; `dead` blocks on the 3rd confirmed takeover within 6 h;
  `frozen`/`novideo` rank only; blocks 12 h / 24 h / 3 days within a week; proven = 10 clean minutes.
- **ffmpeg (1.0.6):** input `-dts_delta_threshold 86400 -fflags +discardcorrupt -probesize 1000000
  -analyzeduration 1000000` (tsloop in transcode too since Dec 12, 2026: its 5 MB / 3 s probe is gone; not yet run on a real TS feed), transcode `-drc_scale:a 0` (1.0.7-11); passthrough `-map 0:v? -map 0:a? -c copy
  -copyts`; transcode `-i pipe:0 -map 0:v:0? -map 0:i:<best audio PID>?`, audio
  `aresample=async=1:min_hard_comp=0.1`, 48 kHz, AC-3 5.1 640k with the Dolby setting, else AAC stereo 192k, fixed per DVR connection (1.0.7-4); output `-output_ts_offset ... -f mpegts`.
  Presets `1080p60` (6M), `1080p30`/`720p60` (4.5M), `720p30` (3M), plus 50 Hz variants. Jellyfin ffmpeg 8.1.3.
- **Performance:** one 1080p60 VAAPI transcode about 10% of one core for the container; engine memory about
  78 MB. Overnight runs at 0% buffering on both the old profile and coax.
- **Dispatcharr baseline (history):** 25.5 h with 388 catch-ups, 57 playlist retries, 11 switches.
- **The test lineup:** 247 channels, 207 Gracenote stations; Gracenote region US <zip>. Bravo: main `45446`,
  backups `174571`, `2151823` (11 to 12 s sound ahead). Comedy Central HE-AAC backup `2151800` is out of sync at
  the provider and disabled. Real stream ids never go in the README.
- **Tests:** 2,668 on Dec 9, 2026 (353 after the audio inputs in 1.0.7-4), about 8.5 minutes on the development machine.

---

## 7. Release history

- **1.0.0** (Oct 27): first public release.
- **1.0.1** never give up: frozen and no-video recovery, null packets between engines, backoff without limit,
  resume across restarts, history and the Unsteady badge. **-1** HLS hint. **-2** daily cleanup. **-3** encoder
  restart at a switch (did not fix Bravo; the cause was the feed).
- **1.0.2 to 1.0.2-9** Smart Standby (scores, long blocks, promotion of proven streams, the bell).
- **1.0.3** backend and UI bug round. **-1** full `.tar.gz` backups. **-3** ffmpeg keeps provider timestamps
  through jumps (`-dts_delta_threshold 86400`).
- **1.0.4** HE-AAC "fix" (5 s probe, zero mux delay) that fixed nothing, transcode audio filter, ended-playlist
  wait, chromaprint sync check. **-1 to -7** sync check fixes, then six engine guesses at a desync that was in
  the feed.
- **1.0.5** Switch and Disable on the Status card; 1.0.4 probe and mux changes removed. **-2** Switch and Disable
  stop the playing engine. **-3** sync check removed, Blocked pill, stream ids in logs. **-4** stream list back.
- **1.0.6** (Oct 28) from a fresh adversarial review, one commit per fix:
  - silent-audio guard: once, then backoff; never for a feed without sound; its kills never disable GPU decode;
  - Switch and Disable: old line held until the old engine is dead; output timeline continues in passthrough on
    both engines; no crash backoff; backup line reused;
  - MPEG-TS: short-connection handoff works; keep-feeding for GPU encoders; no crash on a splice without a
    detectable keyframe; correct reserve figure; redirect ticket only right away;
  - HLS: overall download deadlines, master playlist hop limit, AES key cache bound, state file at most 5
    times a second; ended-playlist minute keeps counting while no backup answers;
  - 407 proxy errors are not charged to a stream;
  - providers: idle line for API calls, empty answers ignored, stable M3U ids, renamed ids followed, per-stream
    format; logs mask the short Xtream form and every configured login;
  - Smart Standby ignores disabled streams; DVR sync pushes provider renumbering and ignores disabled
    channels; the backup check no longer opens every archive every 30 s.
  Tested offline on a Mac (real hub and engines, local HLS and TS feeds). Checked live on the production server afterwards:
  full VAAPI chain, ~10% of one core, no false guard restarts.
- **1.0.6-1** (Oct 28) from a second adversarial audit of 1.0.6:
  - HLS first: 1.0.6 had started playing M3U `/live/...ts` streams as MPEG-TS even with the provider on HLS;
    now only a stream with no HLS form (or a provider set to MPEG-TS) uses TS;
  - TS short-connection handoff no longer waits 5 s on a channel without a working backup and no longer
    counts against the stream;
  - a hand Switch back to the tuned stream plays it (the engine had resumed its last failover stream);
  - M3U ids that change with a rotating URL token are still followed; disabled streams keep their places in
    Smart Standby reorders; the silent-audio guard judges each stream on its own; logins are masked from
    startup; Switch refuses cleanly if a retune just moved the channel's line;
  - HLS continues the output timeline over lost video (a skipped segment, or an outage longer than the
    playlist) instead of a freeze with silence; a busy answer to a backup probe no longer marks the backup;
  - build version stamped into the image, shown in the sidebar and the startup log.
  Short-form Xtream
  addresses (`/<user>/<pass>/<id>` without `/live/`) still play as MPEG-TS: they have no known HLS form, and
  guessing one could break streams that only look like that pattern.
- **1.0.6-2** (Oct 28) phones: the sidebar fits the visible screen; the public IP (flag and country name) and
  the version move to a bar above the page at 900 px or less.
- **1.0.6-3** (Oct 29) phones: the sidebar is fixed (sticky moved at the end of a scroll); Providers buttons,
  Settings (transcode help, region, backups, XMLTV sources), filters, stream rows and every dialog fit the
  screen. Status card: drag streams into a new order (saved with the streams endpoint's `order` mode, never
  switches). Checked by rendering every page and dialog at iPhone size against the real server.
- **1.0.6-4** (Oct 29) Status page no longer jumps up when a card's corrections list was scrolled and the page
  sits at the bottom (the list's scroll was restored before it was reopened, forcing a layout of a shorter page).
- **1.0.6-5** (Oct 29) Channels page: Auto-match suggestions are held on the server until Save or Discard (the
  autosave that applied checked items is gone); To review shows every channel with suggestions; filters and
  counters agree (No backups counts playable backups only, Unmatched guide excludes left as is); selection is
  pruned to visible rows; Save clears only what it applied; auto-number follows the order shown. From an audit
  plus three review rounds; tested against the real server with a fake Xtream panel in Chromium.
- **1.0.6-6** (Oct 29) a channel's guide is one source: the per-channel "both" mode is gone, the Guide dialog
  clears the XMLTV id when a station is picked (and the other way around), Auto-match no longer turns an XMLTV
  channel into "both", and stored "both" channels become Gracenote at load with the XMLTV id dropped.
- **1.0.6-7** (Oct 29) from a targeted audit (six read-only agents, every finding reproduced), one commit per
  fix: Gracenote is the default (new channels start as Gracenote with the provider tvg-id as an Auto-match hint;
  a channel set to XMLTV stays XMLTV); provider Total stream limit saved; Guide and Streams dialogs keep held
  suggestions and fetch fresh streams; lineup M3U follows coax order and the page's A to Z; provider-sorted
  lineups keep their numbers through promotions (`number_stream`); a provider without an XMLTV URL no longer
  freezes a lineup's guide; Settings XMLTV sources get fresh ids and refresh the guide at once; provider ids are
  never reused (`next_provider_id`) and a delete drops its held suggestions; renamed M3U ids carry Smart
  Standby state and held suggestions; empty Xtream categories are a failed refresh; Status card Disable avoids
  blocked streams, badge and focus fixed, Undo refuses over a newer order, Unblock clears confirmed deaths;
  Auto-match backups only from picked groups. Then two fresh reviews (Python, UI) and a confirmation pass; their
  findings fixed (Status page scroll jump from refocus, legacy "both" without a station keeps XMLTV, M3U query ids
  from identity keys only, Xtream empty categories refused only over a catalog with named groups, A to Z key
  matching the browser's ICU order, verified against Node on the test lineup's 208 names). Deploying it renumbers 15
  channels of the test A to Z IPTV provider lineup in Channels DVR, to match the Channels page.
- **1.0.6-8** (Oct 29) on/off switches on provider and lineup cards. A provider switched off is not refreshed,
  tuned, guide-downloaded or offered as a backup; channels whose every stream is on it leave the playlists (a
  playing stream keeps going until the next tune). A lineup switched off serves an empty playlist, so Channels
  DVR drops its channels; they come back with the same numbers.
- **1.0.6-9** (Oct 29) Channels page hides a provider switched off: its catalog streams, its pickers and every
  channel whose streams are all on it.
- **1.0.6-10** (Oct 29) lineups switched off are hidden on the Channels page and never get new channels (their
  members are kept); with every lineup off, new channels go into a new lineup.
- **1.0.7** (Oct 30) transcode keeps surround audio (the track with the most channels, 5.1 stays 5.1, AAC 384k).
  Switched off means hidden: the Channels page and Status counts leave out channels that are only on providers or
  only in lineups switched off; Status lists no lines (unless still holding a stream) or refreshes of a provider
  switched off.
- **1.0.7-1** (Oct 30) transcode sends Dolby Digital (AC-3 640k, re-encoded so the refill and gap correction still
  work) when the provider sends Dolby, else AAC 384k. Quieter logs: decoder noise and keepalive at tune start,
  routine playlist gaps and normal catch-ups are no longer logged as problems. Checked offline on both engines
  (Dolby from the first byte; AAC to Dolby mid-stream with a continuous timeline).
- **1.0.7-2, -3** (Oct 30) audio layout changes no longer freeze; Dolby channels always send 5.1,
  stereo ads in the front left and right; quieter logs; CDN session tokens masked.
- **1.0.7-4** (Oct 30) audio rebuilt so a transcode never restarts or drops sound for an audio change: one
  ffmpeg input per exact audio format (aslots), the provider's track cut into frames and routed to its input,
  silence elsewhere. Settings > Transcode: "Always send Dolby Digital 5.1 (640 kbps)" (else AAC stereo 192k) and
  "Audio language" (all 482 ISO 639-2 languages, most spoken first). Track choice: preferred language, else the
  main track's, never audio description when there is another, sticky through stereo ads. Refill timestamps
  scaled from 0, so a 5.1/stereo switch during a refill no longer puts the sound ahead (it did, 1.2 s at 40 s in).
  MPEG-TS engine no longer crashes on every reconnect (`QUIET` clash from 1.0.7-2). Tested offline, each case
  repeated, gaps counted: 5.1/stereo flips (Dolby, AAC), Dolby to AAC on one track, a six-codec chain (E-AC-3,
  MP2, HE-AAC, AC-3, AAC, DTS), no audio, late audio, a 30 s dropout, two languages, audio description, an empty
  second track, an encoder starting mid-stream, a PTS wrap, a two-packet PMT, the refill, stereo with the setting
  off; end to end with the real hub on HLS and MPEG-TS (with a reconnect). GPU paths not tested (no GPU on
  the test Mac); live test on the production server pending. After the review: 7 always-open inputs plus formats the stream shows (CPU
  about a third of 17), AAC stereo back to 192k, slot inputs at `min_hard_comp=0.01` (sync within about 10 ms of
  a direct transcode, codec switches included; was up to a frame off), fMP4 HLS passes through, ID3 and split
  packets resynced, no backward timestamps from the video-clock fill, E-AC-3 dependents kept, exact 44.1 kHz
  silence durations. PCM fallback for rare formats written but off (its PCM reached the mix late offline).
- **1.0.7-6** (Oct 30) stereo upmixed to 5.1 when the output is Dolby 5.1 (stereo and mono inputs mixed apart,
  then `surround=chl_out=5.1`): a receiver's upmixer (Neural:X) never engaged on ads, since coax always sends 5.1, so ads
  played quietly from the front pair only. From three parallel audits: a failover to a backup with another codec
  family starved the encoder (the feeder kept the old stream's tracks), an encoder rebuilt before its first byte
  lost the restart's timeline offset, audio 1.2 s or more off its video stayed silent, audio description could
  win over the main track, the video-clock silence overwrote unsent audio, long ID3 tags lost a chunk; all fixed.
  A codec family with no open input now asks for a keyframe restart instead of feeding another decoder.
- **1.0.7-7** (Oct 30) fix of a 1.0.7-6 regression: the feeder's audio clock counted every forward step between
  video timestamps, and B-frames (nearly all broadcast H.264) made it run about 1.65x fast: after a 5 s audio
  dropout the sound came back 3.5 s late, after a 20 s one never. Now it advances only past the newest video
  timestamp, and a provider clock jump shared by the pictures is followed.
- **1.0.7-8** (Oct 30) the stereo upmix (`surround`) holds back 2048 samples: trimmed (`atrim=start_sample=2048`,
  window and overlap named), so ads are no longer 43 ms late with a jump at each 5.1/stereo switch. Sync measured
  back on a direct transcode's numbers (AAC -12 ms, AC-3 +5 ms, +0 ms after a switch).
- **1.0.7-9** (Oct 30) the upmix no longer generates an LFE channel (`lfe=0`): at about 29 dB down plus the
  receiver's +10 dB LFE gain it drove the subwoofer hot on ads (heard as clipping). Nothing clipped digitally
  (upmix peaks 3 dB under the source; loudness about 2 dB under the stereo).
- **1.0.7-10** (Oct 30) PCM fallback on: formats with no open input are decoded by a helper ffmpeg to 5.1 SMPTE
  302M PCM on a fixed input (no restart). It had left 10 s holes offline: other inputs were not moved along
  during PCM, `-fflags nobuffer` dropped the helper's probed frames, a 32 KB probe delayed its start 0.8 s, and
  its tail was sent after the next audio. Paced like the engine, rare formats (AC-3 3.0, 44.1 kHz) and a six-codec
  chain now play with no gaps and no restarts; an unpaced burst at the switch can still leave about 0.3 s. Also: an
  E-AC-3 parser crash on short buffers, ID3 in encoder planning, and the From provider line follows the audio.
- **1.0.7-11** (Oct 30) Dolby decoded at the provider's own levels (`-drc_scale:a 0`, engines and the PCM helper).
  ffmpeg's AC-3/E-AC-3 decoder applies the stream's dynamic range compression by default; on real Dolby audio it moved
  the level between +2 and -5 dB over 75 s, heard as shows going quiet and coming back (ads, already
  compressed, barely moved). A receiver decoding the provider's Dolby directly does not do that.
- **1.0.7-12** (Oct 30) Public IP shows the city and state or province (from ipinfo) under the address, and on the
  Status card.
- **1.0.7-13** (Oct 30) from three adversarial audits (feeder, HLS/TS parity, everything else): PCM fallback helper
  sends 16-bit like the silent PCM frames (24-bit made ffmpeg rebuild its audio graph at each switch, 0.1-0.2 s holes,
  and a stream starting in a rare format killed the encoder); a helper whose track stops is ended (its input starved,
  audio up to 4.5 s behind); a format the helper cannot decode rests 30 s as silence (it stalled the writer 1 s per
  chunk); frame marks bounded; Gracenote station language only a tiebreak (it multiplied scores: exact-name Spanish
  stations at 60%, other regions' own feeds lowered); Settings shows a language saved as es/ger/SPA; From provider no
  longer shows "0 kHz 0 ch". Parity audit: every audio change is on both engines (TS runs: reconnects with 3 to 17 s
  overlap, 25 s outage, flips with Dolby on and off, wrap, refill, six-codec chain).
- **1.0.7-14** (Oct 30) codec switches lose no sound: the feeder's video-clock silence trails the picture by 3 s (was
  0.5 s; audio arriving 1.4 s behind its video at a switch was skipped as overlap, about 1 s per switch), and the
  MPEG-TS reader sends held audio ahead of a program table (a table switching the codec reached the feeder before
  the old codec's last PES, 0.2 s lost). The 1.0.7-4/-10 "no gaps" chain results were wrong: check_out.py sees only
  timestamps; use silencedetect. Six-codec chain now silent-free on HLS and TS; dropout, late audio, sync and a TS
  17 s replay rechecked.

- **1.0.9** (Oct 31) the On demand page: Groups with Add all switches, a Catalog of every title in the available
  groups and the Content of everything in Channels DVR (Add all titles greyed and locked), quality tags, In
  Channels / Pending / Duplicate tags, search that ignores case, accents and a leading article and matches the
  year, Shift ranges and select all matching across pages, and unsaved adds and removes kept on the server with
  the Channels page's autosave (now one shared module, `autosave.js`). Hand-picks reach Channels DVR first (a
  running Add all import yields), a picked show brings its episodes, picks deleted in Channels DVR stay deleted,
  making a group unavailable takes its titles away. 1.0.8 configs become Add all for every picked group. Status
  shows a card per on demand play. Channels page: Shift-click ranges, row clicks and "Select all that match" in the catalog
  (one shared `selection.js` for every list).

- **1.1.1** (Nov 2) on demand, for every player, with no player named in the code. Native Player (via Strimr: a deep link,
  so no pause reports, only Strimr's stop) reads closed ranges in parallel, about 34 MB every 30 s and about 1 MB a second across
  the file for the first 70 s, and resumes reads of the title before when it comes back to the screen. Small reads and playback
  take turns (`_pick`). A closed read away from byte 0 of a title with no play waits `STRAY_WAIT`, takes no line, and is refused 410
  once the same player is on another title (a large piece of a title really played is a refill). Line: stop report at once, reported
  pause or a converter or a probe 8 s after the reads end (`LINGER`), else 45 s (`LINGER_READING`, under 45 s it blinked and a
  one-line provider could lose the line in the gap), with a read left open giving its line back and taking it again. 5 s stall
  reconnect, per-play memory limit, TLS close detection. The title's file is read at POST /playQueues: since browsing reads no file,
  Plex for Apple TV otherwise asks directPlay=0 and every first play converts. Switch `plex.convert_old_formats` (off): the page and
  README list what is left alone, everything else converts. Apps handed only an address get a finished HLS video (`whole_playlist`:
  no LIVE badge, seeks by segment). Conversions read at 2x after a 30 s burst, decode on the CPU and encode on the GPU for what it
  cannot decode, and the converted audio is AAC stereo. Tested on the Apple TV (Native Player, Plex app); not Infuse, Plezy, Plozz,
  NVENC or interlaced MPEG-2. Measured, not assumed: reconnects do not slow the provider; it does go silent for 5 to 30 s.

- **1.2** (Dec 9) from parallel side sessions working off an IPTV setup guide,
  Teamarr's event channels and a Dispatcharr parity study (PRs 13 to 19, 23):
  - event channels: a fight card's early prelims, prelims, main card and multiview are separate programs; slot names
    are looked up against Gracenote, then ESPN, 6 h back to 48 h ahead, after each pass that is not the 5-minute tick,
    and a match names the channel after the game; a game on a team channel and a slot is listed once (Settings >
    Sports schedules, Team by default), the others lend their streams as backups (never written to config), shown on
    the Status card as *From* their channel, and a viewer is moved home when the slot moves on (`check_lent`, ranked
    like a tune, sharing a guard with the stuck-engine switch); bare and bracketed slot numbers are idle; a game stays
    listed an hour past its end;
  - outputs: an Xtream Codes server (`xcapi.py`; any login at home, an account's app password from outside) and an
    HDHomeRun tuner per lineup for Plex (`hdhr.py`, UDP 65001 and SSDP), found on its own through
    `docker-compose.discovery.yml` / `docker-compose.vpn-discovery.yml` (listen-only macvlan card on the LAN broadcast
    address); the Channels DVR in Settings is never answered;
  - providers: provider priority (the Providers page order) for Auto-match and Smart Standby; HDHomeRun as a provider
    (direct URL with transcoding off, played and failed over with it on); failover across engines with transcoding
    (`_engine_stuck`; the output clock carries over and HLS joins at the viewer's depth); deinterlacing one frame per
    field on 50/59.94 presets;
  - Channels DVR: a whole-guide refresh (`PUT /dvr/guide?force=true`) after a renumber, owed and retried across
    restarts (`dvr_guide.json`), with a warning on the lineup card while it fails;
  - Plex: guide data from Plex for channels without programs (needs only a Plex sign-in), Connect to Plex as the one
    sign-in, Disconnect and reconnect fixes, a refused claim pointing to `PLEX_CLAIM`;
  - Auto-match: retired Gracenote records never offered, tvg-ids checked against names, FAST look-alikes by station
    only, Channel/Network/TV filler weak, call signs searched first and tied to the named network.
  Tested offline and by the full suite (each PR); none of it run live on the production server.
- **1.2.1 to 1.2.4** (Dec 10) FastChannels DRM channels and the DRM bridge line (PRs 25, 29); a lineup can take a TV
  provider's real channel numbers, in blocks, applied at output and never written to the channel (PRs 28, 30).
- **1.2.4-20261210-1, -2** (Dec 10) the Providers Groups dialog suggests event slot and team groups from the stream
  names (a Use button, the zone only when the names state one; `events.suggest_group`); held Auto-match suggestions
  of event channels are dropped; the Channels page shows the number a TV lineup gives a channel (*DVR 38*).
- **1.2.5** (Dec 11) a UFC slot's guide description lists the card from ESPN's scoreboard (`events.fight_card`: main
  event, bouts with weight classes, venue; card parts read from the bouts' shared start times, a title fight
  inferred from a belt holder's five-round bout, neither given by ESPN). With transcoding off, a stream that is dead
  at the tune fails over (the passthrough no-failover rule starts at the first video, `had_video`): found when 8
  FastChannels channels answering HTTP 500 sat on keepalive beside a working IPTV backup. Event slots never read
  "No event scheduled" (nothing after an event, an untimed name for `FILLER_HOURS`, no program for an idle slot)
  and *Up next* carries the event's description, artwork and genres. A TV lineup's numbers are the HD feed's
  (CNN 1111, not 56, on Xfinity; `gracenote._hd_first`): this renumbers a lineup on deploy. Tested offline only.

---

## 8. Open items

- On a test DVR, favorite a channel in a split lineup and change its main stream from HLS to MPEG-TS.
  Check whether favorites, hidden flags and manual mappings survive the move between sources.

- Client API (`/client/v1`, roles, devices, linking, DRM relay), Dec 22: tested offline only. Not run:
  - on the production server, with a real client app, on a real TV, or against a real FastChannels;
  - the relay with a real Widevine or FairPlay license, and the `t=` HLS addresses on an AirPlay receiver;
  - Require sign-in at home beside a real Channels DVR, and a sign-in or a link through a real Cloudflare Tunnel.
- Kodi through `/client/v1`: the add-on still has to be moved to it (the installed one only knows the old routes), so
  nothing was run in a real Kodi, Widevine through the relay included.
- Client API limits: a channel no lineup serves as HLS goes to apps as MPEG-TS only, which AVPlayer cannot play; the
  recorder role adds only starting recordings of protected channels, and stopping and deleting its own (a viewer plays
  them); *Open in VLC* gets 401 with Require sign-in at home on.
- Recordings of protected channels (step 1): run on production Dec 27 (`RECORDINGS_FOLDER` set there, the
  entrypoint gave the empty folder to coax). 10 minutes of one protected channel of the home FastChannels (eight
  quality levels, two audio tracks) ended done, 610 s on every track, no gaps, 1.5 GB (about 9 GB an hour). Played
  through coax's own routes from a test page, while recording and after: Chrome (Widevine) and Safari on a Mac
  (FairPlay, certificate and license through coax, the content ID made by the page from the key address), each
  resuming at the position the other saved. Safari's picture was not looked at (its frame counter read 20 to 45
  frames a play while the position moved in real time). Found there: one request at a time took about 0.8 s a
  segment, so segments were saved at 86% of real time and the recording ended 127 s late; tracks are now saved four
  at a time (`WORKERS`). With that, a second 10 minutes of the same channel ended 10 s after its end time with no
  gaps; its start, with the check of all ten tracks, took 4.3 s; its tracks hold 600 to 610 s each, and it was not
  played. Not run:
  - a play on the iPhone XR or an Apple TV (the Apple app has no recordings screen), or in any coax app;
  - resuming from the phone on another device;
  - playing it again a day and a week later. The week-old play is the gate for a release: nobody has played a
    protected recording made through coax that is older than a few minutes (saved segments of two sources played
    with fresh Widevine licenses about 24 hours later, outside coax);
  - a recording longer than 10 minutes, or two at once;
  - a FairPlay-only recording (Dec 27, MPEG-TS SAMPLE-AES included), from a real source or on an Apple device: made-up
    segments only;
  - a recording of a separate Widevine DASH copy on production, in a coax app or on an Android device, or its license
    more than a few minutes old. Run Dec 27 on the development machine with this recorder and its client routes: about
    4 minutes each of a Sling and a Fubo channel, all levels, no gaps, and 10 minutes of Fubo over an ad break. Each
    played in Chrome (Shaka, 9 s at several places, one while recording): 30 frames a second, none dropped, sound
    decoded, no error or stall, the change from protected to clear and back included. Whether sound and picture are
    in step was not looked at. The manifest reader read 11 of 12 real sources; ViX, which lists its segments
    (`SegmentList`), is refused. Such a recording does not play on Apple devices. The fixes from three reviews came
    after those recordings: run offline, and the reader once more on 10 real manifests, not recorded or played again.
    Known limit: a source that states only the length of its segments and keeps few of them, seen by a coax whose clock
    is 14 s or more behind, can stop saving after one missing segment (each missing one is held 300 s);
  Added for client apps (Dec 27), tested offline only: not run on production, with no client app and with no real
  source. Every user lists and plays every recording (an account's limits still apply to other users' recordings);
  starting needs the recorder role, stop and delete are for the owner or an admin; a recording keeps the program and
  its title, and has the length of what was saved; without an end it ends at the program's end plus the pad after it
  (`recorder.pad.post`), at most 12 hours ahead; one reader per stream and one recording per program; a stop keeps the
  recording; a play answer has the addresses a player needs. One test runs two shows back to back from start to
  delete, on the real server and store against a made-up source with a fake clock; it makes the recorder's polls by
  hand, so no reader thread runs in it.
  Needs FastChannels: its FairPlay license proxy answers 502 for every source failure, so a FairPlay refusal is never
  marked; a source whose FairPlay server wants the content ID without `skd://` needs `fairplay_content_id` sent.
  To settle before a release:
  - tracks can start a segment apart (each starts at its own newest three). Seen Dec 28: a Fubo recording played its sound
    4 s late in Chrome (Shaka). Playlists now say when they start (`EXT-X-PROGRAM-DATE-TIME`), which put a Fubo
    recording started that way on purpose in step in Chrome, by the timestamps in its segments. Not run in ExoPlayer, in Kodi or on an Apple device. A plain
    HLS source has to send the tag: 9 of 9 that answered did. A recording saved from one before this has no times;
  - a play in Chrome of a recording still being made can stop for good at the newest segment with Shaka 5.3.10 (Dec 28: 4 of
    4 started in the recording's first seconds, 3 of 14 before that), with and without the tag. The player asks for no more
    segments. With Shaka 5.4.0 it was 0 of 4: the web client needs that version;
  - every track's playlist is checked at the start (Dec 26), so one more request per quality level and audio track
    before a recording begins, and one track that does not answer refuses the start. A source that goes to one key
    system for good after the start gives a recording that ends done with only its first segments, the one sign being
    a log line;
  - the client API document does not list the full disk among the reasons a start is refused;
  - `capabilities` and every recordings route stat the recordings folder on each request, so a recordings share that
    hangs holds up every app's start;
  - a playlist coax cannot read for 300 s ends the recording for good, and several missing segments in a row are held
    300 s each;
  - a stalled track asks FastChannels for the manifest again every 60 s until the end.
  Known limits:
  - a gap is marked per track, so one in only the audio or only the video of separate tracks can put them out of line
    on some players, when the source gives no start times. With them the other track's playlist time is kept (`EXT-X-GAP`)
    and lengths end where the next period starts (`hls._lengths`): Dec 28 in Chrome, a lost 4 s sound segment and breaks of
    Fubo and CNN stayed in step, by the timestamps in the segments. A player passes over the time where one is missing.
    `EXT-X-GAP` was not run in ExoPlayer, in Kodi or on an Apple device. While recording, a track more than 20 s behind
    (`hls.SETTLED`) that then fills a hole changes a playlist already loaded;
  - the FairPlay content ID header is never sent until `fastchannels.resolve` keeps the field;
  - a key group with both systems and a third key line keeps that line as sent, an https key address included;
  - an unreadable FastChannels state answers 410;
  - with sign-in at home off, a request at home without a device token is an admin and can record, list, play and
    delete every recording;
  - a recording that ends before another on its reader has what it would have alone (Dec 28): a segment missing at its
    end is a gap in it, also when the segment comes late and the longer recording gets it. Its last segments are then
    read a second time for the longer one, and reading them for it (four tracks at a time) delays the reader's next
    poll: while others go on it stops 10 s in (`AHEAD`), plus the requests then open (20 s each at most), and takes
    what it has by then. Never timed on a real source;
  - a start of the same program while a recording is past its end with segments still to save extends it, and the
    tracks that were done can have a gap there.
- Channels DVR admin buttons (Dec 28, 2026), Settings > Outputs, admins only: run as page tests against a fake fetch, and
  rendered at phone and desktop width against a server with scratch data and made-up answers, every confirm dialog
  opened and refused, one maintenance button and one rename clicked through. NO action was run against a real Channels
  DVR; the maintainer clicks each once on his own before a release:
  - maintenance: scan, prune-imports, reindex, movieinfo, fingerprint, guide-fetch, guide-force, virtual, logos,
    frames, clear-cache, prune-deleted (it sends every listed missing item, with no picking);
  - clients: rename, remove, set one setting, set it empty, back to default, copy from another client and from global,
    reset, sidebar, channel collections;
  - backups: create, delete, restore, restore from a file, and the three answers of a restore (up, still down, not
    confirmed).
  Known limits: *Backup made* is said when Channels DVR answers, which was never timed against the zip being done; a
  setting's value is typed as text, whatever its type.
- Favorites and notifications (`/client/v1/favorites`, `/client/v1/notifications`, the bell's messages), Dec 28: tested
  offline only, and no client uses either yet. Not run:
  - with a real client;
  - with a real recording ending;
  - on the production server or a real phone;
  - a manager's view of the bell in a browser, or problem-report cards beside the new entries.
  Known limits:
  - at home, apps and browsers without a sign-in are one person: they share favorites and read marks, everyone there
    sees stream alerts, and anyone can send a message;
  - Channels DVR tunes and signed-out players at the same address share a viewer identity;
  - a backup restored on a server that has accounts brings back no favorites;
  - an app's alert can be 30 s late;
  - dismissed and expired notes stay in the file until their audience's limit pushes them out;
  - up to 50 notes of a deleted profile stay in the file;
  - an admin who dismissed or cleared a message has no *Delete for everyone* for it any more (another admin has);
  - the channel picked for a message shows only as a button in apps, not in the web bell;
  - the web picker can offer a channel the server refuses (one a TV lineup alone leaves out);
  - a recording from before owners were stored by id, its owner a name, can alert a newer account of that name;
  - after going back to an earlier version, every manager sees every profile's recording alerts and all messages, and
    read marks are shared again;
  - a restore during a recording can lose its alert;
  - an account whose grants cut a channel still gets the alert of a recording it started in a browser at home, though
    its list does not show that recording.
- What coax's apps report about their plays (`POST /client/v1/playing`, `app/playing.py`), Dec 27: run offline only (the
  suite, the Status page rendered at phone and desktop width with made-up plays, and one app on a computer against a
  server with scratch data: a play, its 30 s report, pause, a channel change, leaving). Not run:
  - on the production server, on a phone or a TV, or in a real Kodi;
  - with a protected channel or a recording really playing.
  Known limits:
  - an app sends only what its player measures: MPEG-TS plays have no bitrate, network speed or delay behind live;
  - an app that ends without its last report stays on Status for up to 90 s;
  - an app from before this is shown as before: a protected play until 2 minutes after its last key request.
- Users, profiles and grants (the Users page), Dec 26: tested offline only: the suite, and the Users page rendered and clicked through in
  headless Chromium at phone and desktop width against a server with scratch data. Not run:
  - the installed Apple app and Kodi add-on against a profile picker that lists one user's profiles;
  - the migration on the production server's real files;
  - the Users page on a real phone and in the dark theme;
  - unblock, PIN removal and app password revoke clicks in a browser;
  - the Guide page rendered for a filtered viewer;
  - a restore on a real server;
  - a restore of an old-shape backup while a migration is pending;
  - resume points kept under the default user's earlier id after a restore;
  - pyflakes (not installed in the venv, never run on this work).
  Known limits, accepted:
  - the `/output` playlists and guides list every channel name to anyone who reads them, a filtered viewer included;
  - deleting every account and then restoring a backup brings those accounts back, and the pre-restore backup does
    not remove them again;
  - at home without a sign-in grants are not a lock, and with Require sign-in at home off the link page at home
    always puts a TV on the default user;
  - a cut on an admin's own profile applies to them;
  - a filtered viewer loses the Guide page's provider search;
  - a switched device the migration moved back needs a re-link to regain its role;
  - until their owners are moved, non-admins cannot stop or delete their older recordings, and a limited account
    may not see them.
  - a restore that takes a lineup away drops its grants, and restoring the newer backup does not bring them back;
  - lowering the default user to viewer lets a viewer TV on it change its profiles and PINs (its role then equals
    the account's);
  - a restore signs out the default user's browser sessions and the devices on its other profiles;
  - the owner pass runs at every start, and a damaged `recording.json` logs an error each time;
  - a tick taken back cancels even when another admin saved the same change meanwhile.
- Invite links, the welcome page and the mail server, Dec 27: tested offline only: the suite's invite, welcome, mail,
  Users page and role modules, and the new screens rendered in headless Chromium at phone and desktop width against a
  server with scratch data, with one invite accepted in a second browser context at each size. No mail was sent from
  the rendered server. Not run:
  - a real mail server;
  - a real phone;
  - the installed Apple app, Android app or Kodi add-on typing a code from the welcome page;
  - an invite accepted through a real Cloudflare Tunnel;
  - the dark theme;
  - a discarded phone tab restoring the invite;
  - the Mail card's warning that mail has not passed a test, the Share button, and a long name beside both row buttons (never
    rendered);
  - pyflakes.
  Known limits:
  - the Android and Kodi sections are hidden until `app/web/applinks.js` has an address for them;
  - a holder of a valid link can test which account names exist: a taken name is refused, not counted as a failed
    try, and keeps the invite;
  - invites are not in backups;
  - mailed six-digit codes are in memory, so a restart clears them and their limits;
  - a link holds the address of when it was made, so a free tunnel's restart breaks links already sent;
  - after a mail setting change, or with a failing test, no new codes are sent while *Verify email on invites* is on,
    so invites with an address cannot be accepted until a test passes (a code sent earlier works until it runs out);
  - the welcome page makes an app password but cannot revoke one, and nothing in the web UI links back to it;
  - at home with sign-in off, a browser that lost its session cannot get back to the welcome page: the sign-in page
    sends it on to the web UI;
  - a mail password shorter than 6 characters is not redacted from the log, as with provider logins.
- https at home (`app/homehttps.py`, `app/acme.py`), Dec 28: run offline: the suite, and the whole service against Pebble
  (Let's Encrypt's own test server) with a made-up Cloudflare. Run once on a Mac against Let's Encrypt's staging server
  and the real Cloudflare: record, certificate, a TLS request, removal, nothing left behind. The arm64 image on a Mac, against
  Pebble: plain, with 90 s certificates (two renewals under one playing stream, no packet lost), and behind Gluetun with a
  WireGuard server of its own (record and certificate through the VPN, a play, a restart). On the production server (amd64)
  with a certificate of Let's Encrypt's production server: an antenna channel as sent, in MPEG-2, for a minute each in Safari
  on the iPhone XR and in the app on an Apple TV. Not run:
  - a renewal on the production server;
  - a router with DNS rebind protection.
  Known limits:
  - a name looked up before it exists stays unknown to the home's DNS server for up to half an hour;
  - IPv4 only, and the address follows the Base URL: a wrong one there points the name at the wrong place;
  - `http` logos do not show on an https page;
  - with sign-in at home on, a browser signed in at `https://<name>:7782` may not keep a sign-in at `http://<name>:7780` (same
    name, one Secure cookie; from browser rules, not tried);
  - the compose files publish 7782 for everybody, and it cannot be another port;
  - switched off while Cloudflare cannot be reached, the record stays until a later try; with a token that may not
    delete it, for good (the card says so).
- Antenna routing, signal and game order (Dec 26, 2026). Run on production Dec 27, one channel, from the server
  itself: 50 s through Channels DVR from coax's own playlist with a coax restart partway, no gap; and through coax,
  MPEG-2 to 1080p60 H.264, 42 s on the CPU (about three cores) with no gap, and 32 s on VAAPI (the log showed no
  problem; the output was not checked). Not run:
  - against real signal trouble, or on a real TV or phone;
  - several antenna channels transcoding at once;
  - whether `signal.count` keeps rising with no lock (if not, a
    total loss gives no switch through the DVR; the frozen-engine path still applies), and its answer when all tuners
    are busy;
  - NVENC, and a player across the switch.
- The GPU recheck (`app/engine/gpu.py`, Dec 27, 2026) was tested with a faked check only, not with a GPU that really
  disappears. On the production server the GPU device belonged to root only until Dec 27, so everything transcoded
  there before that ran on the CPU.
- Antenna known limits:
  - a tuner stream that answers an HTTP error before video is never charged to Smart Standby, a channel that always
    fails that way included;
  - a block or score is kept under the path in use, so it lapses when the path changes;
  - a one-connection line the session itself still holds is not checked before a signal switch; a tune wanting the
    line being checked can be refused for up to 10 s;
  - the direct-to-DVR routing starts once the direct tuner's catalog has been read (at startup for one saved without
    its device id);
  - idle per-channel figures are read only from a directly added tuner; the 7-day history only while coax plays.
- FastChannels source limits (Dec 27, 2026): tested offline only, never against a real service's limit. TVE sources that
  share a TV provider's login are counted one by one; what each network allows is still to be found out. A TVE stream
  opened with Sling credentials counts as one of Sling's own, which coax does not add up. An app's
  protected play counts until the app reports its end (`/client/v1/playing`), the device plays something else, or 4
  hours without a report (an app that does not report, or ended without saying so). A restart of coax forgets it, and a
  report does not bring it back. Not tried with a real app. Two FastChannels providers using the same account
  have separate counts for that account.
- Event groups: when ESPN answers but does not know a team, TheSportsDB is not asked (it only fills a league and day ESPN does not answer).
- Ad marks (`app/engine/admarks.py`), Dec 27: run offline only (both real engines on local HLS and MPEG-TS feeds with made-up
  cues, and a restart inside a segment of an ad with ffmpeg 8.1.3). Not run: on a real channel through a real break. Known
  limits:
  - tuned in the middle of a break whose cue has passed, a channel looks as if it had no ad until the next one;
  - a transcoded stream has no marks (the encoder drops them), so nothing is known of its ads;
  - no marks for HEVC, MPEG-2 or fMP4 HLS, nor for a picture that does not begin its PES packet;
  - an announced length over 30 minutes is taken for a program, and a cue more than 2 minutes ahead for another clock's;
  - a channel that announces nothing has marks only where its captions fall silent (next item). Ads with captions of their
    own (NFL Network: 106 s of them before its announced slot) are not found: that takes their wording, not built, as only one
    such break was recorded. Transcription is not built. The Xtream provider was not measured;
  - a cue can be a break the provider fills with its own programs, or an ad that is not announced.
- Ads by silent captions (`app/engine/captions.py`), Dec 28: measured on recorded captions only (Disney's and ESPN's channels,
  NCAA, NFL Network, overnight), and both real engines run on made-up captions. ESPNews and
  ABC7 Chicago, 7.1 hours besides their ads: 27 s muted that were no announced ads; of 3,900 s of announced ads, 3,250 s muted. A film
  on FXX: three mutes of 1 to 4 s in music scenes. Not run: on a player through a real break. Known limits:
  - a break of ads with and without captions is muted in parts (FXX);
  - the mute begins 8 s into the silence after words that lead to a break, else 30 s into it, and ends with the next caption,
    which on a live program comes 5 to 11 s after its sound;
  - a program that is quiet for over 30 s (8 s after such words) is muted until its next caption, 5 minutes at most;
  - H.264 with CEA-608 only: nothing is read of CEA-708 alone, WebVTT or TTML, nor in protected streams that go to a player as they are.
- Captions from coax's own apps (`app/captionlog.py`, Settings > Access > Collect captions, off by default), Dec 28: run offline
  only (the suite). Known limits:
  - nothing reads back what was kept;
  - an app has to be built for it. The switch decides what is kept: of a protected channel an app also sends its captions with the
    switch off, to `/client/v1/ads`, which holds the last words in memory for the play and writes nothing down;
  - switched off, the days already kept stay in `captions` until they are 14 days old.
- Clear channels in `POST /client/v1/ads` use the timestamps in the MPEG-TS coax sends, or program dates
  on HLS, or on HLS the video's timestamps for a player that knows them (`pts`). A channel with separate audio tracks has no dates, so a
  player that goes by them has no ads there. Tested offline. A quality conversion loses the marks. The server reads the shared buffer on demand and can miss breaks after a gap.
- Ads of protected channels (`app/adbreaks.py`, `POST /client/v1/ads`), Dec 28: the playlist reading was run on production's real
  sources (read only, outside coax's own process); the route only offline, with no app. Announced in the HLS that a FairPlay
  player gets: DirecTV, Fubo, Disney, ESPN, Versant, Peacock, Tennis, 156 of 183 protected channels; not Sling, HBO Max, NBC (once) or CNN.
  Checked against DirecTV's plain subtitles: on Discovery breaks of 180 and 315 s began and ended within about 5 s of the program's words.
  Known limits:
  - some channels announce only a part of a break (the 60 s a distributor sells), and the rest of it is heard;
  - ESPN's ads by day have captions (53 minutes without a silence over 32 s), so there only the announcement finds them;
  - DASH is not read: Peacock's cues were 12 s off its own HLS. A Widevine player has only the captions there, HLS sources aside;
  - during AirPlay the Apple app does not ask, since hidden captions cannot be read then: only what was announced before is muted;
  - after a restart of coax a play has only its captions until its next start;
  - a source that names no time of day, or a player that does not know it, has only the captions.
- Ads by their words, Dec 28: not in coax, measured on recorded captions only. A word model trained on podcast ads, as it is, told FXX's
  and NFL Network's captioned ads from FXX's film at AUC 0.87 and from news and sport at 0.94 (20 s of captions, 1.0 is perfect). With the
  silence and ad phrases beside it, 69 to 79% of the hand-labelled breaks was muted, where silence alone had 16%. In 9.7 hours of
  news and sport, mutes in no break went from 58 s to about 255 s, so it waits for recordings it was not tuned on. The thresholds
  were picked on these same recordings.
- Widevine through WARP (HLS and DASH; `drmrelay.warp_playlist`, `drmrelay.warp_mpd`), Dec 28: tested offline only (the
  suite's relay modules with made-up playlists and manifests). Not run:
  - a real Widevine source through WARP, or a real WARP endpoint;
  - ExoPlayer, Shaka or Kodi playing it;
  - a `$Time$` template or a live DASH manifest from a real source;
  - a source's real clock;
  - a manifest FastChannels serves itself.
  Known limits:
  - an `http-head` clock uses coax's time. A failed read uses the last known offset or zero;
  - a static manifest's file not asked for 900 s is forgotten (FastChannels sources are live);
  - a Widevine DASH manifest that keeps parts at another address (`xlink`), or a `SegmentList` or `SegmentBase` address
    above a `BaseURL`, is refused;
  - Kodi follows the server's order.
- Shared streams (`app/share.py`), Dec 27: run offline only (real server, hub and engines on local HLS and MPEG-TS feeds:
  a join, the first viewer leaving, an engine killed after that, a Switch, a stalled viewer). Not run: against a real
  Channels DVR, on a player, or a real recording. Known limits:
  - two tunes in the same instant are two streams (the first has no video yet);
  - an MPEG-TS viewer does not join a stream of a direct-HLS lineup, nor the other way round. Any other clear stream can be
    had as HLS from the shared one (`hls_url`, `app/hlscut.py`, below);
  - two of the user's own channels airing one game on different source streams, each picked by hand, are two streams;
  - a Switch moves everyone on the stream, a recording included (one others joined, one that started on a channel already
    shared, or one that found no free line);
  - a limited viewer costs an encode of their own, with Transcode on a second one; with Transcode off the shared stream
    passes through, so it does not fail over once video has flowed, for a limited viewer either;
  - the limited viewer's engine (Dec 27) was run with ffmpeg 8.1.3 on a Mac, on the CPU only: no GPU, no player;
  - in passthrough a viewer who is left on a stream its channel does not have stays there when the formats differ.
- HLS cut from the shared stream (`app/hlscut.py`), Dec 27: run with the web player in Safari on the iPhone XR, AirPlay to an
  Apple TV included, on made-up MPEG-TS feeds. Not run: on production, against a real provider, away from home, or a
  failover while it plays. Known limits:
  - a source with keyframes 10 s apart starts late: a segment is as long as that;
  - only H.264 pictures (415 else); Safari refuses MP2 sound too, and its player goes on with MPEG-TS;
  - two players without a device token, on one login at one address, count as one: with every line taken, the other's channel
    change can end this one's stream;
  - a player that stopped holds its line for 30 s, 15 s when a tune finds none free, and not at all for its own next channel.
- Direct-HLS lineups (`direct_hls`), Dec 13 fixes: the paced window and its reserve were run offline only (real
  engine, a local 4 s HLS feed, a 24 s feed pause), never on a Channels DVR. Not tested on a player: the
  `EXT-X-DISCONTINUITY` at a failover, a Switch on a serving session, and how Channels DVR takes a window that
  starts three target durations long. A Switch onto a stream that only plays as MPEG-TS is refused on a serving
  session; a failover onto one inside the engine is not handled.
- Plex: after the 20 s wait for another title's probe, a decision is made without the file's facts (direct play is
  tried; a conversion is refused as "not read yet" while heavy conversion is off). Waiting longer was the old
  behavior that stalled unrelated titles; left as it is.
- A moved game's recording (the job deleted and made again) ran against the fake DVR and, by hand, as the same two
  calls on production; the syncer itself was not run live.
- The transcode audio filter has not had a 10+ minute live watch on a healthy HE-AAC feed.
- Engine switch triggers were audited Dec 28, 2026 against "no switch while the reserve is healthy and the feed still
  delivers" (26 triggers, read from the code, none run): only HTTP 410 switches with a healthy reserve, by decision
  (section 4). The old "5 playlist retries, about 18 s" rule is no longer in the code. Not run: a 410 on one segment
  followed by a good playlist with 50 s in reserve, to see whether reading the playlist again would have kept the
  stream; that run is what would reopen the decision.
- A health check at tune time, every ~30 minutes and on failover: discussed, deferred. If built, it must decide
  in seconds at tune time; multi-minute measurement runs were rejected.
- `desync` entries in `feedhealth` `TEXT`/`RANK_W` and `verified()` have no producer; harmless.
- A long, untouched coax run to compare with the Dispatcharr baseline.
- 1.0.6 GPU paths (VAAPI/NVENC keep-feeding in tsloop, the GPU-decode fallback) to be confirmed on the production server.
- On demand, not tested on a device: Infuse, Plezy, Plozz, NVENC, interlaced MPEG-2 in a conversion. Native Player gets its own Plex
  support soon (per its developer): retest then.
- Converted audio is AAC stereo, so the old formats switch loses surround.
- `plexserver/server.py` `_background_sync` has no caller since browsing stopped reading files.
- Dec 9 batch, nothing run live on the production server yet. Not tested:
  - HDHomeRun as a provider on real hardware, ATSC 3.0 tuners, and failover gap timing on the Linux server. An HLS
    to MPEG-TS failover still drops the HLS reserve (the viewer skips forward); building HDHomeRun as HLS waits on
    that measurement.
  - The VAAPI and NVENC deinterlace paths (one frame per field).
  - HDHomeRun discovery (the README's "Not tested yet" list): Plex actually adding coax, an app on Windows, networks
    with IGMP snooping, older Docker versions, Unraid's Compose Manager and Portainer, and a Channels DVR on another
    machine being ignored.
  - Still proposals in `docs/research/teamarr-events.md`: the Groups dialog's zone hint, D1 group detection, E3 combat lengths, P3, P4.
  - Auto-match's Dec 9 rules on a live lineup (dry run over 1,439 real names only).
