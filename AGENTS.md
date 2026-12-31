# AGENTS.md: how coax works

A map of coax for anyone changing it. Read [CLAUDE.md](CLAUDE.md) first for the project rules, the settled
decisions and the mistakes not to repeat; [HISTORY.md](HISTORY.md) holds the full record behind it.
The README is the user guide; this file is the engineering guide.

## What coax is

A self-hosted Docker appliance that sits between IPTV providers (Xtream Codes or M3U, plus FastChannels and
HDHomeRun tuners) and Channels DVR. It gives Channels DVR one steady MPEG-TS tuner stream per channel, M3U lineups
with Gracenote station IDs, and XMLTV. The same lineups also go out as an Xtream Codes server for IPTV apps and as
HDHomeRun tuners for Plex Live TV (and Emby or Jellyfin set up that way), and `/client/v1` serves coax's own apps and the Kodi add-on.
It hides provider stalls with a reserve, fails over between streams, confirms a backup answers before switching,
and keeps each channel's streams in their most stable order (Smart Standby). It does not judge a feed's sound
against its picture; feeds that are out of sync are disabled by hand.

Stack: Python 3.13, stdlib HTTP server, `requests`, `cryptography` (AES HLS), Jellyfin ffmpeg 8.1.3, vanilla JS
web UI with no build step. All state is one folder, `/data`. Runs as uid 1000. Images for amd64 and arm64.

See the [playback, guide and web regression checks](docs/playback-guide-regression.md) for focused verification.

## Layout

```
app/
  main.py            entry: load config, start hub, feed health, DVR sync, guide index timer, sports index timer
                     (start_sports), tuner signal reader, backups, cleanup, scheduler, HTTP
  config.py          /data/config.json: defaults, migration, validation, atomic writes, ConfigStore.update(mutate)
  server.py          HTTP: /stream, /output (M3U, XMLTV), /internal (engines), /api (UI), /client/v1 (coax's own
                     apps), static web UI
  auth.py            users (accounts, profiles, grants, the default user), sessions, device tokens, TV links,
                     failed sign-in limits, and migrate() for the files from before users had ids; see "Remote access"
  access.py          what a user and profile may list and play, and a device's role; pure functions, no I/O
  clientapi.py       /client/v1 answers: server id and key (server.json), capabilities, the t= media token; see
                     "Client API"
  pvr.py             the lineups, channels (with every way to play each) and EPG /client/v1 answers with
  renditions.py      a direct HLS channel's separate audio and subtitle tracks, read through coax for a signed-in device
  playing.py         /client/v1/playing: what coax's own apps say they play, and how well, for Status
  adbreaks.py        /client/v1/ads: breaks from clear video marks or a protected playlist and captions
  captionlog.py      /client/v1/captions: captions of what coax's own apps play, kept to build the search for ads on
  drmrelay.py        /client/v1/drm: a FastChannels channel's manifest, certificate and keys for coax's own apps
  recordings/        recordings of protected channels (/client/v1/recordings), saved encrypted; see "Client API"
    hls.py           reads a source playlist and builds coax's own for one key system; no I/O
    store.py         one folder per recording: recording.json, <track>.jsonl rows, segment files, positions.json
    recorder.py      one thread per recorded stream saves the source's segments as sent; Recorders starts, stops, resumes
  hub.py             one playing stream = one Session = one engine process = one line slot; recovery
  hlscut.py          a playing stream as HLS for players that take nothing else (hls_url): one more Viewer, cut at keyframes, in memory
  share.py           the viewers of one Session: every /stream connection is a Viewer reading its short buffer
  feedhealth.py      Smart Standby: problems, blocks, ranking, promotion, the bell (notifications)
  channels_dvr.py    one-click Add to Channels DVR per lineup; debounced automatic source and guide sync;
                     devices() reads GET /devices for the lineup view
  dvr_collections.py lineup groups as Channels DVR Channel collections, synced at the end of each Syncer pass
  dvrmon.py          Channels DVR monitoring: what every client plays, recordings, coming up, tuners, disk, and the
                     DVR page's year of history (dvr-history.jsonl); see "Channels DVR monitoring" below
  tunersignal.py     antenna signal figures of the tuners coax plays (/dvr/activity or the tuner's /status.json), the
                     idle ones from /lineup.json, 7 days of history (cache/tuner-signal.json)
  lineupview.py      the Channels page view: what each switched-on lineup sends to Channels DVR (from
                     output.numbered, game channels included) beside what Channels DVR reports
                     (/devices), with not-sent reasons and, where a catalog gives station ids
                     (FastChannels today), station matches; read-only. A split lineup checks each
                     channel against its part's source (channels_dvr._parts)
  backups.py         backup stream suggestions (name, call sign, tvg-id matching across selected groups). A shared
                     tvg-id is sure only when `names_agree` (a shared word, or a rename keeping the first two
                     letters with a SequenceMatcher ratio of 0.5 or more); `filler_only` names ("NFL Channel"/"NFL Network") are weak (`SCORE_FILLER_ONLY`);
                     streams in a `FAST` group (Pluto, Tubi, Samsung, Plex, Peacock Live ...) are backups only by
                     Gracenote station or call sign (`by_call`), never by name or tvg-id, also on the Guide page (`browse`)
  snapshots.py       backups of /data as .tar.gz (daily, manual, restore); old .json backups still restore
  cleanup.py         daily removal of stale engine files, orphaned caches and guide indexes
  logos.py           channel logos kept in cache/logos and served at /logo; a station's for a channel without one; the rewind mark (assets/rewind-badge.png, scripts/make_rewind_badge.py)
  names.py           strips provider prefixes (US|, [US], NFL| ...) from names; always on
  screen.py          the message shown in place of the video when a channel fails
  streamprobe.py     probes another stream's format before a Switch with transcoding off (one HLS segment or a
                     short MPEG-TS sample through fmtprobe); a different codec, resolution, frame rate or
                     audio format is refused so the picture does not freeze. `delivers()` is the stricter check of a
                     backup before a signal switch (10 s: a picture size read, fMP4 and AES-128
                     understood, placeholders and DRM fail)
  reports.py         problem reports apps sent, kept in data/reports until a manager marks them posted or an admin discards them
  invites.py         invite links, /data/invites.json; see "Remote access"
  mail.py            the mail server of Settings > Access (config key mail): send, and digest/ready for "a test passed
                     with these settings"
  report.py          Report a problem (web/report.js): the log and the page's words for a public GitHub issue, with
                     logins, header, cookie and key values, addresses, IPs, the names of devices and every provider's name but FastChannels and
                     HDHomeRun hidden (a name or login of "coax" alone is not matched as private)
  jellyfin.py, emby.py  Jellyfin and Emby live TV and on demand libraries: sign-in (Jellyfin Quick Connect), API calls, state files
  livetv.py          adds, syncs and removes each lineup's tuner and guide in Jellyfin and Emby
  plexserver/connect.py  the plex.tv sign-in (PIN flow) for guide data and the optional Plex server
  netguard.py        fetches from public addresses only (DRM relay, recorder, watch, VOD)
  ffvideo.py         ffmpeg video filter and encoder helpers (watch.py and plexserver/transcode.py)
  vod.py             video on demand: items created through Channels DVR's API, TMDB matching, labels
  vodproxy.py        /vod/... passthrough for those files: one provider connection per play, a hub line slot
  plexserver/        coax's own Plex server (port 32499) for on demand titles sent to Plex (WonkVOD design, MIT)
  tz.py              time zone (Settings, else TZ, else UTC)
  xcapi.py           Xtream Codes output: player_api.php (live only), get.php, xmltv.php (the lineups' guides merged,
                     each channel once), /live/<u>/<p>/<id>.ts. Every lineup switched on, first lineup wins. Login:
                     anything on the home network (an account's app
                     password there means that user's grants, any other login the default user's); remotely an account's app password (users.json "app", SHA-256
                     of a 16-character random password, auth.Users.new_app_password/check_app; never the account
                     password, which would sit in every app URL; FailLimit on failures, audit login_failed and
                     watch). POST/DELETE /api/users/<name>/app-password
  hdhr.py            HDHomeRun emulation per lineup: /hdhr/<lineup>/discover.json, lineup.json, lineup_status.json,
                     device.xml (the first lineup switched on also at the root); TunerCount from the provider line
                     limits and an antenna's tuners (10 when any is unlimited). Answers SiliconDust's UDP discovery
                     on 65001 (one reply per lineup switched on, LAN only, valid HDHomeRun device ids) and SSDP M-SEARCH on 1900
                     (upnp:rootdevice, MediaServer:1 or the lineup's uuid; never unprompted NOTIFY). Never
                     answers the Channels DVR set in Settings (`dvr_addresses`, resolved at most every 5 minutes):
                     it has coax by M3U, so a tuner source would list every channel twice. On the DVR's own machine
                     its search arrives from Docker's gateway address, so that address is not answered there
                     either (`_from_dvr`). A taken port leaves
                     coax running without that listener. Found on its own only with docker-compose.discovery.yml
                     or docker-compose.vpn-discovery.yml (listen-only macvlan card at the LAN broadcast address)
  mdns.py            `_coax._tcp.local` by mDNS/DNS-SD: one responder on UDP 5353 (IPv4, and IPv6 answered with
                     the same records) answering the service, instance, host and service-enumeration queries with
                     the Base URL in TXT `url` (the address Settings says reaches coax: a card's own address is
                     unreachable on Docker's bridge), `client=/client/v1` and the server id in `id`
                     (server.json), so LAN apps (the Kodi add-on, coax's own) find coax and know it again.
                     Answers go unicast to the querier, as the SSDP listener's do. Like the tuner listeners, it
                     needs one of the discovery compose files
  engine/
    hlsloop.py       stream engine for HLS input (one process per Session)
    tsloop.py        stream engine for MPEG-TS input
    provider_error.py  both engines omit source addresses from request errors while keeping the HTTP status
    admarks.py       ads a channel announces (HLS cue tags, EXT-X-DATERANGE, the SCTE 35 track of MPEG-TS) as an SEI message on
                     each keyframe of the ad, `{"ad": id, "left": seconds to the break's end}`, for coax's players. The DRM bridge writes the
                     same message (the UUID and the two keys are a contract; a marked picture is not marked again). A keyframe
                     without one is in no ad that anybody knows of. H.264 in MPEG-TS only, and a transcode drops the marks
    captions.py      for admarks: ads that nobody announced, by the CEA-608 captions falling silent, sooner after words such as
                     "we'll be right back". What the channel or the bridge announces goes first. Never an end time
    gpu.py           which encoder: VAAPI, NVENC or the CPU, and when to check again
    quality.py       quality limits: the steps under a limit, and Viewer, which picks one from the writes to the viewer
    unusual.py       formats players cannot decode (DTS, LATM, VC-1 ...): with Transcode off the hub gives the engine
                     COAX_ADAPT until the first video; the engine reads the first bytes and starts itself again (exec) with
                     COAX_TRANSCODE. AV1 is a failed stream instead (Unsupported) while
                     COAX_NO_AV1 is set (Settings do not transcode): the engine never opens it again. The hub reads its log line and keeps the session transcoded
    fmtprobe.py      reads the provider's format (codecs, resolution, frame rate, bitrates) for the Status card
  guide/
    gracenote.py     station search and matching through Channels DVR's Gracenote data; region lineup index.
                     `retired` records (DNU, placeholders) never match; `kind_rank` puts Streaming after a real
                     channel and Network last. `name_callsign`: an explicit call sign is sure, a bare K/W word
                     beside a network name (and a tvg-id's) only a hint that a station takes when `fits` (the name names
                     no network, or the station's `AFFILIATE` is the named one) and no station has the exact name; searched first
    xmltv.py         download, parse and merge XMLTV sources; picker ids (every display name kept).
                     After zap2it and Plex, _fill_empty_stations fills only declared empty Gracenote stations
                     from the same DVR index and only from airings with a unique EP or MV id.
                     dvrguide tracks missing stations by lineup, including before DVR setup and across
                     server changes. Only the current DVR index can fill them. When a later index read supplies
                     identified airings for any of them, Timer requests a full provider XMLTV refresh.
                     A failed lineup keeps its previous gaps until its new guide reaches disk.
                     An unrelated index update does not trigger another download.
    events.py        airings read from event channel names ("NHL 01: A vs. B @ 30 Oct 06:00 PM ET"), from epg3r
    output.py        M3U per lineup
    index.py         Guide page: one SQLite file per guide source (Writer, Reader), and the Sink the XMLTV parse feeds
    dvrguide.py      Guide page: reads the Channels DVR guide; Timer, the thread that keeps its indexes and rows fresh
    eventindex.py    Guide page: the "events" index, the airings in the names of every provider stream
    match.py         Guide page: filler titles, the station a stream may borrow, whether two airings are one (pure)
    browse.py        Guide page: the rows, the grid, the airings and the choices when a stream is added
    plexguide.py     Plex's guide service (epg.provider.plex.tv): a station's days kept in the cache folder, the
                     plex_guide fill, a Plex lineup as a guide source (xmltv_sources entry with plex.lineup), the
                     kept Plex sign-in (cache/plex-account.json, 0600, in no backup) and which token the guide uses
    plexmatch.py     a channel's Plex station: candidates by call sign and name, kept only when its shows agree
    plexjob.py       after a guide refresh, finds each channel's Plex station (cache/plexmatch.json) while
                     plex_guide is on; guide.plex_key on a channel is a station set by hand and wins
    zap2it.py        Gracenote's free listings grid by station id, stored per lineup, filled in the background
    plexaccount.py   Connect to Plex, the one Plex sign-in: keeps the token for the guide and, where coax serves
                     the Coax server, sets it up (App._plex_setup); works without PLEX=1
  sports/            Sports page: the sports index (cache/sports.db) of today and the next 7 days. taxonomy.py
                     (fixed sport labels, source sport and league names onto them), sources.py (ESPN and
                     TheSportsDB days as normalized games), justwatch.py (JustWatch Sports, per country),
                     index.py (refresh, merge into canonical leagues, teams and games; tree, league, team,
                     games, search). airs.py: which of the user's own channels list a game (Channels DVR guide and
                     XMLTV, two-team games), whose streams lead its game channel (channels.py;
                     then confirmed sources, then network-name guesses)
                     and which have the game or something else on (own_shows): match.find puts the first ahead
                     and drops the others when only the network matched. match._names_game reads a program: this game, two others, or not settled
  providers/         xtream.py, m3u.py (streaming parser), catalog.py (cache), scheduler.py, net.py,
                     tuners.py (one path per antenna tuner channel: through Channels DVR while it is on and has it,
                     else direct; `route`, `keyer`, `dvr_url`, `all_off`, `unique`),
                     fclog.py (the reason for a failed channel in FastChannels' log, as a fixed sentence),
                     vod.py (movie and series lists, episodes, title cleanup, M3U VOD split), hdhomerun.py (a
                     tuner's /lineup.json, DRM channels left out, one group), dvrhdhr.py (the same tuner read
                     through Channels DVR /devices, played via DVR stream.mpg; auto-provisioned id dvr-hdhr by
                     channels_dvr.sync_hdhr_provider). The order of config `providers`
                     is the provider priority (Auto-match order, Smart Standby's top-priority main)
  web/               index.html, app.js (shell, router, bell, IP pill), api.js (every route), ui.js, state.js,
                     login.html/login.js, link.html/link.js (a TV's code is typed there; vendor/qrcode.mjs draws its QR code),
                     invite.html/invite.js (accept an invite), welcome.html/welcome.js (every way to watch), applinks.js (the
                     app download addresses APPLE_APP_URL, ANDROID_APP_URL and KODI_ADDON_URL; an empty one hides its section),
                     popover.js, app.css, pages/{channels,guide,sports,ondemand,status,lineups,users,providers,settings,logs}.js,
                     pages/lineupview.js (the Channels page lineup-view helpers, including planUseFirst and
                     gridRowHtml; channels.js imports it, it is not a page), pages/watch.js (the browser player),
                     pages/watchpage.js (the Watch tab)
tests/               unittest suite (fake engine in tests/fixtures/hub/fake_engine.py)
docs/client-api/     openapi.yaml, the contract of /client/v1; its recorded answers are tests/fixtures/clientapi
reference/           the original matcher and backup scripts from channels-dvr-iptv-tools (ported, not used)
scripts/make_logo.py brand asset generator
.github/workflows/   tests.yml (on push), image.yml (manual dispatch only: version + tag, amd64 + arm64)
```

## Data

`/data/config.json` (mode 0600, holds passwords) is the only source of truth for settings. Keys: `server`
(port, base_url), `channels_dvr.url`, `transcode` (`off` or a preset like `1080p60`), `providers` (each with
`lines`, `groups`, `tv_only_groups`, `format` hls|ts, `max_streams`, `enabled`), `channels` (id, uuid, number, name, group, logo, enabled,
`streams` = ordered list of `{provider, stream_id}`, optionally `"disabled": true`, `guide` =
mode gracenote|xmltv|none, station_id, xmltv_id, ...; one source only: `config.one_guide` keeps the station and
drops the XMLTV id beside it, on every load and save; new channels start as gracenote with the provider tvg-id
as an Auto-match hint; a stored "both" in XMLTV-only lineups becomes xmltv), `lineups`
(id, name, guide source, channel ids, sort, start_number, enabled, DVR options), `xmltv_sources`, `gracenote.regions`,
`backups`, `timezone`, `access` (`require_signin_at_home` false, `home_device_admin` true, `collect_captions` false; saved by an admin only, kept through a restore; `home_device_admin` has no switch and is read only when the default user is first made (`auth.migrate` at startup or a restore, `Users.default()` after), as its first role, and ignored after), `plex` (`enabled` false, `port` 32499, `identity_dir` `/plex-identity`, `identity_url` ""
and required when enabled; `PUT /api/config` merges it like `server`; an old `kodi` key is dropped at load and on a save), `autosave_minutes` (unused since the held
suggestions replaced autosave),
`thesportsdb_key` (masked like the Jellyfin key), `sports.game_limit` (100: the game channels one local day of
coax's time zone may hold, `guide.limit`; the Sports page's box calls `POST /api/sports/limit`), per provider `event_groups` (group name -> `{kind: slots, zone}` or
`{kind: teams, league}`, cleaned by `config.normalize_event_groups` on every load and save. The Groups dialog
requires a zone from `config.SLOT_ZONES` for new slot groups. Older configs default to Eastern.
A tag is keyed by the catalog group's name, so a provider that renames
a group makes its channels ordinary again), `cache/event-names.json` (`<provider>/<stream_id>` -> `{name, day, at}`: the
day and moment a slot's exact name first appeared, written by `events.seen` and after each refresh by
`events.record_names`; a bare time already over at `at` whose next start is within `ROLL_HOURS` is the next day's),
`next_provider_id` (provider ids are never reused), and per channel `number_stream` (the stream whose provider
number orders a provider-sorted lineup; it stays while that stream is on the channel). Held suggestions are
changed server-side only through `App.edit_held` (bumps `rev`, so an open page takes the new copy).

A provider's `tv_only_groups` lists catalog group names independently of its selected `groups`. A restriction
follows the channel's first enabled stream on an enabled provider in saved order (`events.main_ref`).
Selecting a TV lineup waits up to five seconds for the region index after reading its numbers. If still building,
the save returns 503 without changing the lineup. A retry joins the same build for that DVR and region list.
If the build fails, saves can use station numbers alone for five minutes before trying the index again.
Each lineup's `number_lineup` determines carriage by station, call sign or name (`output.tv_only_exclusions`).
Without a TV lineup, restricted channels stay out. Event sources still reserve their numbers and supply games.
If the catalog or stream disappears, use its last known group from `cache/tv-groups.json`. On startup,
config changes and provider refresh, `output.remember_tv_groups` tracks streams on providers with
restrictions. Clearing the last flag stops tracking new refs. Existing groups are kept only as long
as the stream is configured. A stream with no known group stays ordinary. The editable channel group
never decides this.

When a TV-only group edit changes a lineup's membership, request a full XMLTV refresh after the save
unless Channels DVR sync already rebuilds it. Manual provider refresh compares TV exclusions before
and after the download for lineups without a syncer rebuilding XMLTV. Scheduled catalog refreshes
already run the guide refresh. An events-only rewrite cannot restore ordinary programmes.

Always change config through `ConfigStore.update(mutate)`: it deep-copies, validates, writes atomically and calls
listeners (time zone, DVR sync). Never write the file directly.

Other files: `users.json` (a list of users: `id`, `name`, `hash`, `role`, `email`, `app`, `default`, `blocked`,
`grants` `{lineups: "all" or ids, add, cut}` and `profiles` `[{id, name, owner, pin, pin_digits, role, cut, favorites}]`;
passwords and PINs as scrypt hashes; the default user has no `hash`), 0600 and in backups. `invites.json` (below, "Invites"), `sessions.json` and
`devices.json` (sessions and device tokens as SHA-256; `user` and `linked_by` are user ids, a device's `profile` a
profile id) and `server.json` (this server's id and signing key, `clientapi.identity`; a new one makes every app see
another server), all 0600 and never in backups. `auth.migrate` (`main.migrate_users`, before the server listens,
when a user lacks an id or there is no default user) writes `users.json.bak`, `devices.json.bak` and
`sessions.json.bak` once, and `users-migrating.json` (the ids and the name to id map), which stays for good:
`main.reown_recordings` moves recording owners at every start (a share mounted later can still hold names), and
until theirs are moved,
non-admins cannot delete their older recordings. A restore takes the backup's `users.json` only on a server
with no account (`snapshots._restore_users`), then migrates it, all or nothing.
Also `audit.jsonl` (+ `.1`, `app/audit.py`, not in backups), `tv/` (static files the owner put there, served to anybody; not in backups), `config.json.bak` (previous), `backups/`, `notifications.json` (bell and apps' notifications), `dvr_collections.json` (the
Channel collection entries coax added, by slug; in backups), `dvr_guide.json` (lineups owed a whole Channels DVR
guide refresh, numbers channels left, source-clash refused parts and their held numbers, `channels_dvr.Syncer`; not in backups: a restore's config change is seen
as a renumber anyway, and refused parts are re-judged against the restored config), `cache/` (catalogs, XMLTV,
`guide-<source>.db`, `sports.db`, Gracenote index, `feedhealth.json`, `history/<channel>.jsonl`, recording job files). Engines write state files in
`/tmp` (`hlsloop-<md5>.json`, rewritten at most 5 times a second while playing). `dvr-history.jsonl` (finished
Channels DVR sessions, a year, `app/dvrmon.py`; in backups) and `cache/dvr-open.json` (its open sessions, closed at
their last-seen time on the next start).

## Request flow

1. Channels DVR reads `/output/m3u/<lineup>.m3u` (stream URLs `/stream/<uuid>.ts`, Gracenote ids, logos) and
   `/output/xmltv/<lineup>.xml`. A channel (game channels included) whose stream the hub would tune (enabled, by
   `tuners.stream_rank`, blocks ignored so the address stays put) is a tuner
   Channels DVR has is never HLS-served and gets the DVR's own `stream.mpg` address there instead (`output.direct_url`, `tuners.dvr_url`),
   whatever Transcode says. Every other output, `/livetv/<lineup>.m3u` included, keeps coax's address.
2. A tune hits `/stream/<uuid>.ts` (`server.h_stream`). `Hub.tune()` picks the channel's streams in order
   (`Hub._candidates` skips disabled refs; blocked streams last), takes the first line with a free slot
   (per-line and provider-wide limits; a line released in the last 5 s is used last; a FastChannels channel the
   provider's DRM bridge plays uses only its assigned line). Each playlist has a stable line ID
   (`bridge`, `bridge-2`, etc.) and a separate tune limit. Plain channels use the default line.
   `Hub._lines(provider, stream_id)` and `fastchannels.line_serves` enforce this at tune, Switch and
   `_move_line`. A FastChannels source (its group) also has a limit of its own, bridge lines included
   (`providers/fcsources.py`: known sources, sign-in kind, `LIMITS` 2 direct and 4 TVE, the provider's `sources` and `source_order` from
   Providers > Limits). `Hub._source_full_locked` counts sessions by the stream playing (`cur_key`) and is checked in
   `_open`, `_playing_for`, `_failover_plan`, `_others`, `_any_backup`, `switch`, `feed_disabled` and `open_watch`; two failovers at the same moment can pass a
   limit by one. `Hub.home_full` keeps an engine from adding the stream it was tuned on back by itself (`only` in
   `/internal/channels/<id>/streams`). `fcsources.in_order` lets Sling, DirecTV and Fubo trade places before the stable sorts, never on a game
   channel, and `fcsources.refused` drops Sling's one-device channels. A stream's source is its group in the cached
   catalog (in no backup), so until the first refresh after a restore or a cleared cache there is no limit and no
   Sling refusal. What plays without a session counts through
   `Hub.outside`, set by `server.App`: `Relay.held()` (an app's protected play, from its manifest request until the
   device plays something else or `HELD_FOR`, 4 h: players ask for a key once, so there is no later sign of life; lost on
   a restart) and `Recorders.active()`. A protected play starts on the first stream whose source is not full and whose
   key fields are those the channel list gave, else 409; a new recorded stream is the main one, or the next while its source is full (a start that joins a
   recorded stream takes no place).
   Both take their place with `Hub.claim` (check and take at once) and may end a stream whose viewers have all hung up, then
   stop a browser watch, for it (`Hub.make_room`); a
   play belongs to the device, whatever its profile (`Relay.viewer`). `output.main_ref` is the main stream in this order.
   A bridge or coax itself (`engine/admarks.py`) may mark ads in the video (an SEI message, *Ad marks* in `docs/client-api/openapi.yaml`): a passthrough must
   keep the SEI messages of the video, or the players cannot mute.
   A failover onto or off a bridge, including between bridges, holds the destination slot once reported.
   The hub starts playback and returns a `Session`
   (`Hub.open()` returns just that). With every line busy, it first ends the streams whose viewers have all hung up
   (`Hub._end_left`: a player changing channel tunes before its old stream has noticed, always so in Kodi) and waits until
   their engines are dead, then stops a browser watch, then a line hold. With none, the same attempt says whether every line was taken: then the DVR gets `app/assets/stream-limit.ts` (10 s,
   "We've reached our stream limit", paced, then the stream ends); an unknown or disabled channel gets 503.
   Every coax source tells Channels DVR it has `channels_dvr.TUNERS` (6) tuners; older sources are rewritten once.
3. `Session.iter_bytes()` spawns the engine (`hlsloop.py` or `tsloop.py <url> <ua> <channel_id>`, environment
   `COAX_PORT`, `COAX_SESSION`, `COAX_RESTART`, `COAX_NEWSTREAM` after a hand switch) and copies its stdout to the
   socket, flushing every chunk.
4. The engine logs to stderr. `Session._watch` parses those lines into the Status timeline, the speed/transcode
   pills, history, and Smart Standby signals.
   When a FastChannels stream fails, `Hub._ask_fastchannels` adds the reason from FC's log in a thread of its own (once a
   minute per stream, one read at a time per provider): `fastchannels.failure_reason` reads `/api/logs` and
   `providers/fclog.py` picks the line and turns it into a sentence of its table. It charges, blocks and delays
   nothing. FC masks only its debug lines, so nothing of its log or of a source's `last_error` is kept, logged or
   shown: only a fixed sentence of `fclog.py`, with at most an HTTP status in it.
5. The engine calls back into coax on 127.0.0.1 only: `/internal/channels/<id>/streams` (failover list, from
   `Hub.backup_urls`: playing stream first, then by Smart Standby rank, disabled streams never, blocked streams
   left out while any other remains; `server.fallback_stream_urls` also skips disabled streams) and
   `/internal/channels/<id>` (uuid for the DVR viewer buffer; `shared`: the uuids of the other channels whose viewers
   read this stream). The id is the one the engine started for; `Hub.viewed` says which channel it plays for now.
6. Other clients tune the same way: Xtream Codes apps through `/live/<user>/<pass>/<channel id>.ts`
   (`server.h_xc_live` -> `h_stream`), HDHomeRun clients (Plex) through the lineup's `/stream/<uuid>.ts`.
7. When the last viewer disconnects, `Session.close()` kills the engine's whole process group, reaps it, then releases the slot.

## The hub (app/hub.py)

Follows ah4c (one engine, one line slot, kill then release), except that a stream takes more than one viewer since
Dec 27, 2026 (`share.py`). It never ends a stream on its own while a viewer is connected:
- **Sharing.** `h_stream` asks `Hub.view`, which gives a `share.Viewer`. `_playing_for` finds a session to join: one
  playing the very stream this tune would pick, or for a game channel any stream marked `sure` (one of the user's own
  channels lists the game, or the match has evidence) that is not blocked. Never a session
  read as HLS, one in trouble or showing the message on screen (`_takes`), or a browser watch, and never the antenna's
  own MPEG-2 (`Session.play_as_sent`) unless this player asked for that too. A channel Channels DVR is due to record now
  (`viewers.recorded`, asked only when there is something to join) tunes its own stream and shares only when no line
  is free.
- **A quality limit is the viewer's, not the session's.** A limited `share.Viewer` has a `LimitedEngine` beside it: `tsloop.py`
  with `COAX_LIMIT`, reading that viewer's place in the shared stream (`Viewer.tap`) from `/internal/viewers/<key>` (loopback
  only). It has no line, no backups (its channel id is not a number) and no reserve of its own (`RES` 0), is in no list of
  sessions, and charges nothing to a stream. It ends with its viewer or with the shared stream.
- There is no pump thread: the viewer that has read everything pulls the next chunk out of `Session.iter_bytes`. One
  viewer alone holds the engine back as before; with others, one `share.MAX_BYTES` behind is dropped alone. A joiner
  starts at a keyframe at least `share.START` seconds back in the buffer, with the PAT and PMT sent first.
- `Hub.leave`: the last viewer closes the session. When nobody of the session's channel is left, the channel of the
  viewer there longest takes the session over (`channel_id`, `uuid`, `name`, `instance` change), and a stream that
  channel does not have is switched to one it has. `Session.engine` keeps the first (channel id, instance): the engine's
  state files and its questions to coax go by it (the `X-Coax-Session` header says which instance asks). `_failover_plan` puts the streams every viewer's channel has first.
- Engine exits: restart on the same line, resuming from its state file (`COAX_RESTART=1` trusts it for 60 s).
- Frozen (no bytes for 25 s after video flowed): kill and restart.
- No real video for 90 s (only null packets): retune; every second retune moves to another free line of the
  provider (`_move_line`, which drops backup slots and keeps the stream that is playing).
- Between engines the hub sends MPEG-TS null packets (only after video has flowed, only on a 188-byte boundary)
  so the DVR keeps the connection. Backoff doubles to 15 s.
- **Message on screen** (`screen.py`, `Session._screen_on`): an engine stuck on its stream ("staying on this feed") and
  `SCREEN_AFTER` (5 s) without video: the hub sends a picture with the reason instead of null packets, made by ffmpeg in
  the format of the engine's first output (`head`; 1080p H.264 and AAC when nothing played yet) and on its clock (the
  newest timestamp in `tail`). The engine keeps trying underneath. Its first video ends the message: a new engine
  starts with `COAX_OUT_END` and goes on from the message's end. `Hub._explain` looks for a backup on a free line when
  passthrough does not fail over by itself, and keeps the stream marked failed, so a retune lands on the backup.
  Before any video it comes after `SCREEN_TUNE` (7 s) already when no other stream is left (`_others`), and it stays: when
  there is video the text says to retune, since the player only knows the message's format. None while Channels DVR
  records the channel, nor for the first `SCREEN_RECORDING` (15 s) while that is not known (the engines' `recording: Channels DVR is recording this channel` line, read by `_watch`).
  The message never counts as video (`had_video`, `no_video`). The reasons are fixed sentences (`screen.reason`, or the
  one from FastChannels' log), never the engine's line. Not on a session that serves HLS, nor in a browser watch.
  All viewers of the stream see it (a limited one through its own engine). One who tunes again gets the line even while
  others are still on the message, if it says to tune again (`Session.retune`, `Hub._end_message`).
- While idle it checks whether the DVR closed the socket (`client_gone`, set by the server), so a slot is never
  held for a client that left.
- Engine log lines carry `[ref xxxxxxxx]` (md5 of the stream URL). The hub maps refs back to (provider, line,
  stream) to follow switches (`_follow`: holds another provider's line in `extra_slots`) and mark failures
  (`_note_bad`). `_label` rewrites the engine's `stream N of M` (a position in its working list, which starts
  with the playing stream and omits disabled streams) to `stream <id>` in logged lines and timeline text; a
  failover reads "Switched to stream <id>".
- Status for the UI: `Hub.status()` (live reserve read from the engine state file; `feeds` per session from
  `_feeds_view` lists every stream of the channel with playing, disabled, `blocked`, `blocked_until`,
  `block_why`), `line_status()`. `_feeds_view` logs any failure with `log.exception` before returning `[]`
  (1.0.5-4: a reused variable once emptied the list silently); `FeedsViewTest` covers it.
- **Unblock.** `POST /api/channels/<id>/unblock {provider, stream_id}` -> `Hub.unblock` ->
  `FeedHealth.unblock` (ends the blocks, clears strikes, persists) and clears `hub._bad` for the stream;
  LookupError if it is not blocked.
- **Switch and Disable (manual).** `POST /api/channels/<id>/switch {instance, provider, stream_id}` calls
  `Hub.switch(channel_id, instance, provider, stream_id)`: it updates the session (`url`, `fmt`, `cur_key`,
  `stream_no`, and the line and slots when the provider changes) under the hub lock and the session lock (so
  the copy loop cannot start an engine on the old address meanwhile), sets `fresh`, then stops the engine with
  the session's `_kill` (the hub has no `_kill`; calling it was the 1.0.5-2 bug). Slots it gives up go to
  `drop_after_kill` and are released only after that kill (kill before release; `_release` drops them too).
  A line the session already holds for a backup on the target provider is reused. The copy loop respawns
  the engine at once (no crash backoff) with `COAX_NEWSTREAM=1`: both engines keep the output clock and
  continue the timeline from where the old engine's output ended (`pend`; hlsloop's `oend` includes a
  partly sent segment, tsloop restores `qend` from the old `prim`), and drop the old stream's segment state,
  failure clock (`rg`) and stuck flag (`rstk`). A fresh DVR connection (no `COAX_RESTART`) may resume the
  position from a state file under 4 s old but never its player lead, head start or stuck flag. `POST /api/channels/<id>/feed {provider, stream_id, disabled}` sets or clears `disabled` on
  the ref (400 if it would leave no enabled stream) and calls `Hub.feed_disabled`, which switches
  any session playing that stream to the next enabled candidate at once.
- **Credentials in logs.** `app/main.py` `_Redact` is a logging filter on the console and the Logs page buffer;
  it runs `hub._redact`, which masks usernames and passwords in URL paths (including the short
  `/<user>/<pass>/<id>.ts` form) and queries, and every configured login of 6+ characters, on a line or in an M3U or XMLTV address
  (`_learn_secrets`, refreshed from `Hub._config`). Every log record goes through it.
- **Proxy errors.** Both engines note the last HTTP 407 (`PXE`, a response hook). A stream that fails, or a
  backup that does not answer, within 30 s of one is logged "... during provider proxy errors": the hub still
  tries it last for a while (`_bad`) but does not report `dead` to Smart Standby, since the whole line hiccuped.
  An engine with no backup it can play logs "no backup stream on this channel" and no failed line; the hub's
  engine switch then reports `dead` before `switched` itself, unless the engine first logged "this feed's
  failure is not held against it" (proxy errors, or TS short connections).
- **Switching engines** (`_failover_plan`, `backup_urls`, `_engine_stuck`). An engine plays only its own format,
  and tsloop reaches every stream by its own tuned route. `_failover_plan` lists the channel's candidates
  with `reach` (same format; for TS also the same route); `backup_urls`
  gives the engine the playing stream plus the reachable ones ranked before the first it cannot reach, so the
  channel's order holds across engines. A tuner stream is reachable only by a transcoding engine
  (`own.tc_preset`). A game channel is sorted by its stored order, not provider type, group or score
  (`_stream_rank`); blocked and failed streams still go last. When the engine logs "no backup stream ... staying on this feed" (or a
  backup it was still trying then stops answering), `_engine_stuck`, transcoding only, marks the old stream bad
  and switches to that first unreachable stream the way Switch does (old line held until the engine is dead,
  `COAX_NEWSTREAM`, no backoff); a stream with no address (`NoAddress`) is marked bad and the next is tried. It
  charges `dead` only when no failed line already did, then `switched`. One switch at a time (`auto_switching`);
  a stuck call that arrives during a signal check is replayed if that check moves nothing.
- **Antenna paths** (`providers/tuners.py`). Config is never edited to change a tuner's path. Saved refs stay as the
  user has them; routed refs (`tuners.route`, a copy) are what tune, failover, health, marks and Switch key on
  (`hub.channel_of`, `Hub._path`; a session keeps the ref it tuned if Channels DVR goes on or off under it).
  `events.main_ref` picks by the routed path but returns the saved ref, so its provider group tags apply, and channel
  numbers read saved refs. A routed pair is disabled only when every saved ref of it is. A direct provider is routed
  only once its catalog holds a `device_id`, and not while it is switched off. A saved
  tuner catalog without one is read once at each start, also with refresh off (`scheduler._unnamed_due`).
- **`tc_preset` is the one transcoding flag** (the plan, `passthrough_locked`). `_tc_preset`: the global preset,
  else `1080p60` for a tuner, `transcode_input` or a quality limit. A session that has sent transcoded video keeps
  transcoding after any switch. A tuner that refuses with an HTTP error before any video (tsloop's "refused with
  HTTP") is not charged to Smart Standby.
- **Signal** (`tunersignal.py`, its own thread, every 5 s for the tuner streams coax plays; it reads
  `/dvr/activity` itself). Bad: symbol quality under 90 three times running, 0 twice, or the DVR's
  `recent_signal_err_pct` 20 or more twice; strength and quality never count. `Hub.signal_bad` acts only once the
  playing stream has sent video, never on a hand-picked stream. `_engine_stuck(bad_key=)` takes the first enabled,
  unblocked, not recently failed other stream that `streamprobe.delivers` shows video from, read on a line with no connection (or
  `max_streams` 2 or more with room; a tuner or a plain FastChannels line may be in use), held and handed to `switch`. Then `dead` and `switched` are reported. With no
  such backup it stays and waits `SIGNAL_RETRY` (60 s). Each session of a channel is judged on its own.
- **Catalog and guide calls** (`player_api.php`, `xmltv.php`, Test) use an idle line: `xtream.first_line` asks
  `Hub.busy_lines` (wired in `main.py` through `xtream.BUSY_LINES`) and takes the last idle enabled line, the
  first line only when all are busy.
- **Catalog refresh.** An empty answer never replaces a catalog that had streams. M3U stream ids skip an id
  two entries could both claim; `catalog.diff` maps a vanished id to a new one by identical URL, or by the URL
  without token and credential parts when that URL is unique in both the whole old and the whole new catalog, and `App._apply_renamed` points
  channel refs at the new id.
- **Engine log wording is an API.** `PROBLEMS` in `hub.py` (for example `r"offline placeholder"` ->
  `placeholder`, an instant block) matches any engine line containing the phrase, informational or not, and
  so do the Status timeline patterns. Grep them before adding or rewording an engine log line; an
  informational line once blocked a good stream for 24 h.

### Direct HLS lineups (hub.hls_session, hlsloop's segment store, server h_stream_master / _variant / _seg)

A lineup with `"direct_hls": true`, transcoding off and an HLS main stream on every channel
(`output.lineup_direct_hls`) is handed to Channels DVR as an HLS source: its M3U lists `/stream/<uuid>.m3u8`,
coax's own master playlist over one variant, served from the engine's segment store (`<data>/hlsseg/<uuid>`,
`~<instance>` beyond the first). Such a lineup lists no game channels (`output.carries_games`).

- **One session serves.** The first playlist fetch tunes (`hub.hls_session`), later fetches reuse the session, and
  30 s without a fetch closes it. `hls_last_seen` on the Session marks it, and only a marked session's engine gets
  `COAX_HLS_SERVE` / `COAX_SEGSTORE`: in store mode the engine writes no MPEG-TS, so a `.ts` tune of the same
  channel (another lineup, the HDHomeRun or Xtream output) must run a normal engine. A HEAD on these routes
  answers without a tune.
- **The window is paced.** The fetch loop holds each segment on disk (`store_hold`, `q<n>.ts`); the writer moves
  it into the served window (`store_publish`, `<outseq>.ts`, coax's own contiguous numbers) while the window is
  less than `store_lead()` ahead of real time (three target durations, at least 6 s). What is held is the reserve,
  so the reserve figure and the switching rules mean what they mean for MPEG-TS. Channels DVR holds about 6 s
  and plays at the newest segment: a window that advanced at fetch speed had no reserve.
- **Output numbers never go back.** A player only takes a segment numbered past the one it has, so an engine that
  resumes no window starts at the clock (`store_reconcile`), never at 0, and `hub.loop_state` ignores a state file
  older than the session's engine (the last session's window).
- **A break is a discontinuity.** A segment of another stream, or after a break the source marks (an ad), is stored as
  `[outseq, duration, breaks]`; the first after an engine restart on the same stream is not (`ssrc`).
  `output.variant_playlist` writes that many `EXT-X-DISCONTINUITY` before it and `EXT-X-DISCONTINUITY-SEQUENCE` from the
  state's `dseq` (breaks that left the window).
- **The video and a relayed track count the same breaks.** Kodi pairs them by that number, and froze or crashed when they
  differed. `store_breaks` numbers the segments as the source does. A source can count from 0 again in each session, so
  the track comes from the master playlist the engine plays (state `mst`: its lines, its address, what to add to its
  numbers; `server._tracks`), and `renditions.playlist` starts it at the video's `dseq`. It drops
  `EXT-X-PROGRAM-DATE-TIME`, which the video beside an audio track never has (`Handler._hls_query`), and Kodi's never by leaving out `ads=1`, and a `METHOD=NONE` key line where no segment has a key, and puts
  the key before leading breaks (Kodi keeps one encryption state for all tracks and copies it from part to part). Not
  covered: the source's own addresses (an unsigned machine at home), a source that marks breaks without
  `EXT-X-DISCONTINUITY-SEQUENCE`, and a failover to another stream.
- **With separate audio both lists cover the same sections**, or Kodi waits for good. The video's starts where the
  source's own does (`store_first`, state `from`, `output.served_window`; three segments at least, the files stay), and
  the track never lists a section the video has not reached (state `sx`).
- **Nothing reads the engine's output**, so `_watch_hls_engine` waits on the process: an exit after a Switch
  (`fresh`) starts the next engine, any other exit closes the session and a later fetch tunes again, after a wait
  that doubles to 15 s while engines die within a minute (`_hls_died`; the player asks every second or two). That
  tune's engine gets `COAX_RESTART`, so it goes on where the dead one was.
- **One tune per channel at a time** (`_hls_gates`): the master and the variant are asked for together, and the
  second fetch waits for the first's session. A Switch to a stream that only plays as MPEG-TS is refused.
- The upstream master is read only for its `EXT-X-MEDIA` lines, through `providers.net.get` (user agent, route,
  deadline). Stores of channels not played for a day are removed by the daily cleanup.

## The engines (app/engine/)

Single-file programs ported from the Dispatcharr stream profiles; they keep that style (short names, globals,
threads). `hlsloop.py` is the recommended path.

- **Reserve:** HLS joins about 60 s behind live and sends about 4 s ahead to the DVR; MPEG-TS has about 20 s from
  the provider's connect burst. Output is paced by video timestamps.
- **Remuxer / transcoder:** one ffmpeg reads the engine's queue on stdin and writes MPEG-TS to stdout, in both
  modes (ffmpeg is always in the chain). `remux()` restarts it with `-output_ts_offset` so the output timeline
  is continuous across switches, provider restarts and jumps. The command is built in `ffcmd()` (same shape in
  both engines). **Passthrough** (that is its name; do not rename it to "remux") is `-c copy -copyts`, no GPU.
  Transcoding: whole chain on the GPU (VAAPI `-hwaccel vaapi`, `deinterlace_vaapi`,
  `scale_vaapi`, `h264_vaapi`; NVIDIA CUDA decode, `bwdif_cuda`, `scale_cuda`, `h264_nvenc`), falling back to CPU
  decode (`GPUDEC`) if GPU decode fails. `gpu.py` finds the GPU, for both engines and `watch.py`: checked again every
  15 minutes (when a stream starts) if there ever was one, else only when coax starts (`startup()` in `main`).
  Audio goes through `aslots.Feeder` (in `put()`): it rewrites the PMT so
  the provider's audio tracks are replaced by fixed inputs, one per exact decoded format (`aslots.SLOTS`:
  AC-3 2.0/5.1/1.0/5.0, E-AC-3 2.0/5.1, AAC LC 2.0 48/44.1 kHz, 5.1, mono, HE-AAC 48/44.1, HE-AAC v2, MPEG audio
  2.0/mono, LATM, DTS 5.1; PIDs 0x1FC0+), cuts the chosen track into frames (`aframes.frame`) and sends each to
  the input of its format with its own PTS, and fills every other input with silent frames on the same clock
  (on the video clock when no audio plays). A new encoder gets `Feeder.psi()` first and every input starts at the
  chunk's earliest timestamp (the probe always finds them; ffmpeg's start time is unchanged). Each encoder opens `CORE` (7 inputs: AC-3 2.0/5.1, E-AC-3 2.0/5.1, AAC 2.0 48/44.1 kHz, HE-AAC) plus any format the stream listed or showed (`Feeder.plan()`, called by `ffcmd`); before an encoder's first byte `put()` asks `wants_more()` and rebuilds it (invisible) if the first chunk shows more. A format with no open input goes to its family's first input (one filter rebuild, about 0.13 s); the PCM fallback decoder (`Helper`, `PCM_FALLBACK`) is written but off: offline its PCM reached the mix late. fMP4 HLS bypasses the feeder (`bypass`, plain `-af aresample`). Slot inputs use `min_hard_comp=0.01` (silence comes in whole frames; 0.1 left real audio up to a frame off the picture). ffmpeg mixes the inputs (`amix=normalize=0`) into `AOUT`: AC-3 5.1 640k with `transcode_dolby`, else AAC stereo 192k, fixed per DVR connection (state file `aout`). Track choice (`Feeder._choose`): `audio_language` (ISO
  639-2, `languages.json`), else the first-listed track's language (untagged counts as it); audio description
  and similar extra tracks only if nothing else; only tracks delivering in the last second; most channels, then
  Dolby; sticky (a stereo ad never trades the 5.1 track away; another track replaces it only after carrying
  surround for several checks). Rules that keep ffmpeg's timeline sane: never send a PTS that goes back on an
  input (overlap is skipped, a frame far from the picture clock is dropped as stale, a real clock restart resets
  every input), and a codec switch only drops the half-cut buffer. With the feeder the engine's own
  "stream layout changed" restart ignores audio-only changes (hlsloop `tsig`).
- **ffmpeg flags** (pinned by `FfmpegArgsTest` and `TranscodeAudioTest` in `tests/test_engine_adapt.py`):
  - Probe: the base `-probesize 1000000 -analyzeduration 1000000` on both engines, transcode included (tsloop's
    extra 5 MB / 3 s for transcode was removed Dec 12, 2026). The
    1.0.4 5 s probe and `-muxdelay 0 -muxpreload 0` were removed in 1.0.5: they were believed to fix an HE-AAC
    lip-sync problem, but that feed was out of sync at the provider itself (see HISTORY.md 4.7). The test
    asserts no `-muxpreload` in `ffcmd()`. The restart timestamp shift (`tsfix.py`) and the keyframe-start
    filter are gone too.
  - `-dts_delta_threshold 86400`: never let ffmpeg rewrite timestamps after a jump (a 10 s audio dropout
    became a permanent offset); the engine continues the timeline itself.
  - Transcode audio `aresample=async=1:min_hard_comp=0.1` (plus `asetpts=PTS*x,atempo` in a refill): corrects
    only real gaps above 0.1 s. Never `async=1000`, which stretches audio to fit timestamps (5 s off offline). No
    `first_pts`: when an audio parameter change makes ffmpeg rebuild the filter, `first_pts=0` inserts silence.
    In a refill both video (`setpts=PTS*x`) and audio (`asetpts=PTS*x` before `atempo`) scale timestamps from 0,
    not from `STARTPTS`: a rebuilt audio filter (5.1 to stereo at an ad) would otherwise restart its stretch and
    run ahead of the picture by 3% of the encoder's age.
  - No `-drop_changed:a` since 1.0.7-4: every audio input has one fixed format (aslots), so ffmpeg never
    rebuilds an audio filter; a rebuild in a multi-input graph could drop a fraction of a second. Guard: `silent(pid, b)` in both engines; if a transcode encoder
    sends video but no audio for 10 s, at least 15 s after it started, it is killed so it restarts with the
    new format. At most once per encoder, then again only after 1, 2, 4 ... 10 minutes while sound stays
    missing; never for a feed that has had no sound since the engine started. Its kills are kept in `SK`, so
    `remux()` never mistakes them for a GPU decoding failure (which would move decode to the CPU for good).
  - Any change here: run the candidate command for a few seconds offline on real data of the affected feed
    before it reaches a live server (`-map 0:a:0` with a short probe crash-looped a live stream).
- **Quality limits** (`quality.py`): `server._limit()` takes the lower of Settings' `quality.home`/`quality.away` and the
  address's `max_height`/`max_kbps` (home: only with a device token; away: everyone; 400 before any line is taken) and
  `Viewer.limit_by` holds that connection to it. The hub passes `COAX_LIMIT="<height>:<kbps>"` (0: not set) to the
  viewer's own engine only (`LimitedEngine`, see The hub), transcoded at `1080p60` when Settings have no preset. Without a limit the variable is absent and the
  engine's commands are what they were (a hash in `tests/test_quality_engine.py` pins them all).
  - `STEPS` are the rungs under the limit; `kbps` is the whole stream, and `video_kbps` takes out sound, MPEG-TS and rate
    control overshoot. The audio codec, layout and rate (`AOUT`) are chosen once per connection: a player froze 11 s on a
    change. `qset()` puts the step into `ffcmd()`.
  - `pump()` times each write to the hub against the output's own timestamps and tells `Viewer`. Writes that wait while the
    video falls behind are a slow connection; waits that together bring under 200 kbps are one pause, and the longest pause
    never counts. Only the step that failed last and the better ones wait longer than a minute, and only a
    calm minute there ends that (`failed`). The writer sees `VIEWER.step` change (`qstep`) and restarts the encoder at the next keyframe, as the refill does. `h_stream` gives a
    limited viewer's socket a small send buffer, or seconds of video would hide a slow link.
  - A saved Settings change goes to every viewer (`App.relimit`, `share.Viewer.relimit`, each with the place and address
    limits it was opened with). A limited engine reads the new limit from its stdin (`quality.listen`) and steps to it; a
    lifted limit is `quality.OPEN` until the next tune. A viewer who had no limit gets a `LimitedEngine` in the middle of the
    stream: `go_on` writes it a state file with the clock and sound the player has had, and it starts at the last keyframe
    already sent (a few seconds again, never a wait). Only that connection ends instead when the player would get another
    codec or sound layout, or had a choice of audio tracks (`Hub._sound`).
    An HLS session ends once all its viewers are limited.
  - The step survives an engine restart in the state file (`q`: step, wait, failed step; only with the same limit); a new connection starts at the top.
  - HLS (`/stream/<uuid>.m3u8` and everything under it) is the source's own video, so a limited request gets 404 and the
    client API lists the channel as `ts`.
  - Not limited: *Watch* (`watch.py` copies the picture into one MP4, whose size cannot change at a step) and on demand.
  - Captions in the picture pass every step. `deinterlace_vaapi` at one frame per field doubles them, so a limited stream
    drops the second copy (`sidedata`).
- **Provider format:** `fmtprobe.py` reads the incoming stream once per stream and the engine logs
  `provider format: {json}`; the hub turns it into the card's "From provider" line. With transcoding off a
  Switch probes the other stream's format first (`streamprobe.py`) and keeps playing when it differs from the
  stream playing now; a probe that cannot read it still switches. The sample is a read, so it goes out on a line
  of its own: the line the switch took when nobody holds it, or a spare line of the provider when the switch keeps
  the one playing (held for the read and given back), else the line playing when its `max_streams` is 2 or more
  with room. A line of one connection, or with no limit set, is not probed on (a second
  connection on the line playing is a 509 at best, and can drop the stream), and neither is a switch whose line
  came from stopping a watch: a viewer is never stopped for a test.
- **Encoder restarts** (refill edges and stream switches with transcoding on) wait for the next keyframe
  (`kfo`, `iskey` reads H.264/HEVC NAL units itself; providers often do not mark keyframes) and correct the
  audio lead (`avlead`, `eofs`), so audio and video start together.
- **Refill:** below half reserve for 75 s (HLS) or 60 s (TS), outside the first 90 s and at least 60 s after the
  last edge, play 3% slower (video `setpts`, audio `atempo`) until three quarters full. `rstep()`.
- **Downloads (hlsloop):** every playlist, probe and segment is read through `grab()`, with an overall deadline
  (segments `max(3 * tgt, 30)` s, playlists 30 s, probes 6 s) and a 2 MB cap on playlists, and the response is
  always closed. A trickling provider then fails into the normal retry and failover path instead of holding
  the fetch loop, and a `.ts` URL where a playlist was expected is refused. A master playlist chain is
  followed at most 3 hops.
- **Keepalive:** null packets when no video for 2 s (HLS) or 3 s (TS); stopped on purpose when the fetch loop is
  stuck so the hub restarts the engine.
- **Failover:** `handoff(why)` takes `feeds()` (coax's order), skips streams marked bad (`fbad`, 60 s doubling to
  10 min), probes candidates (confirms they answer) and switches, joining the backup at the outage depth. A probe
  that gets a busy answer (429/503/509, `BZ`) does not mark the backup (up to three rounds in a row, `BZN`):
  the next backup is tried, and if only busy answers came back the next round is in about 5 s, not 30. hlsloop continues the output timeline (`pend`, `plost`) over video lost on the same stream: a skipped
  broken segment, or segments that left the playlist during an outage ("lost N segments ...").
  No new video for 60 s hands off, sooner when the reserve is nearly empty (HLS about three segments and at least
  `STALL_MIN`, 12 s, since a DRM bridge starts with 2 s segments and then publishes every 6 to 10 s; TS about 8 s).
  Before the first video there is no reserve to wait on: a 404 hands off at once, another HTTP error after `COLDT`
  (10 s), an empty playlist after `COLDV` (8 s, a DRM bridge whose source fails); not on a serving session.
  A session that ends after `LOST_VIDEO` (10 s) without video from an engine stuck on its stream (passthrough)
  marks that stream failed, so the next tune starts on another; Smart Standby does not count it.
  Slow feed: HLS below 0.75x while the reserve drains, TS below 0.85x with the reserve nearly empty, for 5 minutes.
- **A/V hold:** a feed whose own audio/video timestamps are more than 3 s apart (`pts0` / `PSK` in hlsloop)
  keeps playing up to 30 s while the engine tries the next stream, then switches; tsloop passes such a stream
  over at connect. There is
  no A/V timestamp monitor in the engines (one was tried in 1.0.4 debugging and removed: timestamps were
  consistent while the picture and sound on the TV were not).
- **Ended playlist (HLS, `PHG = [first_seen, logged]`):** a playlist with `#EXT-X-ENDLIST` (often right after
  407 proxy errors) does not switch while the reserve (`Qs[0] + wlead`) is above 15 s and the loop is not
  stalled; the engine polls every 2 s and logs "provider sent an ended playlist; staying on this stream while
  the reserve lasts". When the reserve runs low it hands off: "provider is serving an offline placeholder"
  (blocks the stream) only if the ended playlist persisted 60 s, else "provider sent an ended playlist and the
  reserve ran low" (moves playback, blocks nothing). `PHG` is reset only by a normal playlist or an actual
  switch, so while no backup answers the minute keeps counting. TS detects the placeholder by a redirect to
  `black.*`.
- **TS short connections:** a connection that ends with under 15 s of video and under 60 s long counts in
  `short`; a longer connection or any other error resets it. Three in a row with reserve plus lead at 15 s or less hand off with
  `charge=False` (logged "failed after short connections", so the hub tries the stream last for a while but
  does not count it in Smart Standby) and reconnect at once, switched or not.
- **Stream format (HLS first):** `providers.stream_format` picks the engine. A `.m3u8` address is always HLS;
  an Xtream `/live/<u>/<p>/<id>` address (`.ts` or no extension) is HLS unless the provider is set to `ts`
  (hlsloop's `HSX` and `hub._HSX` rewrite it to `<id>.m3u8`); any other `.ts` address, and the short Xtream
  form `/<u>/<p>/<id>` without `/live/` or an extension, is TS (no HLS form); anything else follows the
  provider's setting. FastChannels direct streams stay on HLS. Bridge playlists use the catalog's
  per-stream format. Numeric paths default to HLS, and Auto uses MPEG-TS for explicit .ts paths
  without an HLS form. An extensionless TS bridge needs a format hint.
- **Hand switch state:** on `COAX_NEWSTREAM` both engines also clear `rcur`, so the stream the hub chose plays,
  not the old engine's last failover stream. After a switch from the other engine, `newer()` reads that engine's
  state file (`XJ`, if it wrote last within `RSW`): only the output clock, audio format, player lead and the
  viewer's depth carry over. hlsloop then joins only as deep as the viewer was behind (`xgap`: the TS engine's
  unsent reserve plus the time since it wrote), not the whole playlist. TS taking over from HLS starts at the
  live edge (the HLS reserve is lost; measured live timing still open).
- **Deinterlacing:** `bwdif`/`bwdif_cuda` `deint=interlaced`, `deinterlace_vaapi auto=1`; one frame per field
  (`send_field`, VAAPI `rate=field`) when the preset is above 40 fps (50, 59.94), else one per frame. Decided by
  the preset, since the source rate is unknown when the command is built. The silent-audio guard's "has had sound" flag resets on every
  stream switch.
- **TS transcode pacing:** like hlsloop, while the encoder's output has been silent for 0.7 s (`OWT`) the
  writer keeps feeding it (within the lead cap), because a GPU encoder holds a few seconds.
- **Viewer buffer:** polls Channels DVR `/dvr/activity`; a joining device gets a 5 s head start. It covers every channel
  whose viewers read the stream, recordings included; another channel's first device joined in coax and gets none.
- **Recordings:** extends coax recordings in Channels DVR by the delay plus 45 s (max 3 min); job files in
  `cache/*-jobs-<channel>.json`, read by both engines (one extension per job across an engine switch).
- **10-minute status line:** `status: ... reserve Ns ...; last 10 min: N playlist retries, N catch-ups,
  N switches, Ns keepalive`. The hub saves it to history and uses it for credit and the Unsteady badge.

### Sound off its picture: not detected

coax has no content sync check (removed in 1.0.5-3, with `avcheck.py` and all `sync*`, `scan*`, `TRUST`,
`SCANBAD`, `SYNCBAD` engine code and `hub._desync`). The two-feed method compared a new stream with the stream
that was failing and blocked a good backup; its "second reading" used the same reference, so it was not
independent. A single-feed onset method gave +/-3 s of noise; ML was rejected. Feeds that are off are the
provider's (they play the same in VLC) and are disabled by hand on the Status card. Do not add a
detector back without the maintainer's go.

## Smart Standby (app/feedhealth.py)

Keeps each channel's saved stream order stable and good, acting only on real trouble.

- `problem(ch, key, kind)`: `placeholder` blocks at once (`INSTANT`; HLS emits it only after a 60 s ended
  playlist, TS on a `black.*` redirect); `desync` is also in `INSTANT`, `TEXT` and `RANK_W` but nothing
  produces it since 1.0.5-3; `drm` (hlsloop `drm_key`: most segments of a playlist read have a key that is not
  plain AES-128; logged once per stream with its ref, and the hub blames only a ref it knows) blocks at once. On
  FastChannels the hub first calls `fastchannels.mark_drm` off the log thread: a stream a DRM bridge lists though FC does
  not flag it (`bridge_spare` in the state) moves to that bridge and is not blocked. The mark lasts a week, and `_forgive`
  (Unblock or Undo of a live block) clears it unless the stream is at a bridge; a refresh that first finds a bridge route
  (`new_bridged`) ends the stream's `drm` block (`lift_drm`), and so does the mark's own move; DRM a bridge itself sends blocks as `bridge_drm`, which neither ends; `list_channels` reports it as FC's own DRM flag;
  `handoff` leaves out streams found DRM in the last `DRM_REST` (10 min) on every path (`not_drm`, `drms`); `frozen`/`novideo` (the hub's own restarts) are recorded
  for ranking only and never block on their own (since 1.0.4-1); `dead` (a stream failed and another took over,
  confirmed by `switched()`) blocks on the 3rd within 6 hours. Absorbed problems (stalls, keepalive) are never
  blocking. tsloop short connections hand off only when reserve plus lead is 15 s or less and never report
  `placeholder`. A channel with fewer than two enabled streams is never blocked (disabled streams do not
  count), and a disabled stream never becomes main or is promoted. When `_fix_order` rearranges a channel,
  disabled streams keep their places and "main" means the first enabled stream.
- Blocks: 12 h, 24 h, 3 days within a week. Never deleted. `is_blocked()` is used by the hub at tune time and
  in the failover list. If all streams are blocked, the least bad still plays. `block_info(ch, key)` returns
  `{until, kind, why}` (why = `TEXT`) for the card; `unblock(ch, key)` lifts it by hand.
- On a block, `_fix_order` moves the stream last; if it was main, the proven stream with the most clean playback
  becomes main. Proven = 10+ clean minutes (`good`, credited every 10 clean minutes); `verified` (a passed sync
  check) has had no producer since 1.0.5-3. An unproven stream never becomes main.
- After trouble and a switch, `_try_promote` moves the stream that proves stable ahead of the troubled one
  (main if needed). No other code moves the order back.
- Provider priority (`_top_main`): a main stream whose provider ranks highest among the channel's enabled
  streams (first in config `providers`), with at least one stream from a lower-ranked provider, is never moved
  below a lower-priority provider's stream. Only a proven stream of its own provider may replace it, and it then
  stays right behind. Channels with one provider are unaffected; the FastChannels rule takes precedence.
- `rank()` = (blocked, weighted fading problems minus clean minutes). Used by `backup_urls`.
- Every change goes to the bell (`notifications.json`) with Undo (restores the old order and lifts the
  block; refuses with 409 if the channel's streams changed), dismiss and clear. Messages are plain English with
  the provider's name.
- The same file holds every notification. A note's `to` is `"managers"` (the default, and every older note), `"all"`
  (an admin's message) or `{"profile": id}` (a recording's end). `read_by` and `gone_for` hold profile ids (a record
  from before ids goes by its user's id): read, dismiss and clear act for the caller's profile only, Undo for everyone.
  An old `read: true` is read by all. A damaged entry (no string `id` and `kind`, no finite `t`, or `read_by` or
  `gone_for` not a list) is dropped when the file is loaded, and counted in the log. Kept per audience: 200 for managers (`MAX_NOTES`), 50 messages and 50 per
  profile (`MAX_OTHER_NOTES`). A message is hidden after 7 days (`MESSAGE_FOR`).

## Channels DVR integration (app/channels_dvr.py)

`add_or_update` creates or updates the lineup's custom M3U source (`PUT /providers/m3u/sources/<key>`), refreshes
it and downloads the guide. `Syncer` listens to config changes and to provider refreshes (`App.on_refresh`
calls `on_change`), debounces 3 s, and refreshes every added lineup's source when its M3U text changed (and the
guide when enabled channels or guide ids changed). The M3U it compares is `App.lineup_m3u`, the same text the
DVR downloads, so a provider renumbering a lineup sorted by provider number is pushed too. Disabled channels
are not in the M3U and do not count as members. Sources must never need a manual Refresh in Channels DVR.
Lineup source keys are unique across lineups (`channels_dvr.source_clash`/`source_clashes`/`part_source_clash`),
with two scopes: lineup creation (an automatic id takes the next suffix), lineup edit and membership changes
refuse any clash in the all-part set that `source_clashes` finds; the per-part rule applies only to sync
part writes and the lineup view — a lineup's TS part owns a shared key against another's HLS part and only
the HLS writer is refused. A refused part is recorded in the sync result (its other parts still land) and
retried — rewritten, reloaded, guide downloaded — once the clash clears.
`config.validate` deliberately does not check,
so an existing colliding config still loads and its edits save unless they create a new clash.
`devices()` is read only for the Channels page lineup view (`GET /api/lineupview`); the page's Sync button
reuses the existing per-lineup sync and changes nothing in Channels DVR by itself.
Channels DVR files guide programs under the channel number: after a renumber a Gracenote channel shows nothing
(its programs land on whoever took its old number) and neither a source reload nor the lineup's guide download
fixes it; only `PUT /dvr/guide?force=true` does (measured on production, Dec 8, 2026). So the snapshot keeps
each channel's DVR number (`_numbers`: the M3U `channel-number`, or the playlist place when the source's numbering
is `ignore`), and a pass in which a channel moved or a number got another channel (`_renumbered`; an empty or shared
number belongs to nobody) ends with one `force_guide` after every source is reloaded (Sync now too). Only a pass
that also finished its guide download counts, so a failed pass retries whole. A failed refresh is owed
(`_owed`) and retried at the next pass; it never fails the sync. With `ignore` numbering a hidden event slot
leaves the M3U and shifts the places after it, so slots coming and going also refresh (coax numbering keeps their
place). A number its channel left is remembered (`_freed`, one map for every lineup, since DVR numbers are one
space) until the next full refresh, so another channel taking it in a later pass or another lineup counts too.
Lineups owed a refresh (`_owed`), `_freed`, refused parts (`_refused`) and their last applied numbers
(`_held_numbers`, recorded in the same save as the refusal) are kept in `/data/dvr_guide.json`, so a restart keeps them; a pass
with anything owed pays it, and `guide_forced` in each owed lineup's result says whether it went through. The retry
pass that lands a refused part sees its held move and force-refreshes the guide after reloading — only when that
part's guide download actually started (an empty answer keeps it owed without re-firing the refresh every tick).
Strip-equal lineup ids resolve deterministically per part (the earlier lineup in the config owns the shared
TS and HLS keys); a successful Add clears both refused and held records. While a
refresh is owed after a failure, `guide_refresh_error` (lineup DVR status) carries the DVR's answer (a fixed note after a
restart) and the lineup card
warns that renumbered channels may show the wrong programs. Each lineup also checks the other lineups' last numbers, so a number moving between
lineups in one pass counts whichever is synced first.
Never remove and re-add a source for this: it loses favorites, hidden channels and manual mappings.
The snapshot also holds `events.fingerprint` (the event id and start, no filler, of each channel with no guide whose
stream name is an event; no slot or team channel, they are in no output), so a provider refresh that gives such a
channel a new event does the full `xmltv.refresh` (once per pass, whatever the number of lineups) and downloads the
guide, except on a tick whose only difference is such an entry (a dated name aging out): that waits for the next
config change. The syncer ticks every 300 s (`TICK_SECONDS`) with no change, so game channels that start or end
move in and out of the M3U. A change of the game channels alone (`games`) rewrites just their part of the XMLTV
(`xmltv.refresh_events`, once per pass, no provider download) and then downloads the guide. The snapshot takes
`listed` from `output.listed_channels`. This excludes event sources and applies TV lineup restrictions.

Channel collections (app/dvr_collections.py): `lineup["collections"]` lists the groups a lineup switches on;
`cfg["dvr_collections"]` maps each group name to `{"mode": "mine"|"shared", "slug", "separate"?, "name"}` (`name`: the DVR collection's name when coax linked it). After every
`sync_all` / `sync_now` the Syncer calls `dvr_collections.sync` once: GET `/dvr/collections/channels`, `plan()`
computes the calls, then POST `/new`, PUT `{"items": [...]}` (PUT merges, so other fields are never sent) or
DELETE. Entries are `coax-<channel id>` from `output.listed_channels` (exactly what the lineup M3U lists). Ownership
is by slug plus `data/dvr_collections.json` ({slug: [entries coax added]}), never by name: in a shared collection
coax removes only what it added and never claims an entry that was already there. A failure is the lineup's
`last_sync.collections_error`; the source sync is unaffected. The first switch-on of a name the DVR already has
answers 409 `{clash: {name, items}}` (`POST /api/lineups/<id>/collections`); the UI asks and posts again with
`clash: "shared"|"mine"`. `POST /api/collections/mode` moves a group between the user's collection and coax's own. Dropping a record (the user's collection is gone, or no lineup in the DVR switches the group on) also takes the group out of every lineup's `collections`. An empty or broken collection list while records exist is an error: nothing is changed that pass. Collections have their own `Syncer.collections_lock`, so a switch never waits for a source sync. Safety rules: a slug whose collection now has another name (renamed, or another Channels DVR) is forgotten with no DVR call; a collection coax made is deleted only while every entry is coax's, otherwise coax PUTs its own entries out; a deleted coax collection is made again only if no collection of the user's has its name; a list that is not a list of objects with slugs is an error; a create whose answer is lost is found again by listing (`create()`); a PUT that fails keeps claimed only the entries a fresh GET shows landed. Switch-on accepts only the lineup's groups, and deletes a collection it made if the config save fails. `Syncer.busy()` counts background passes and Sync now.

## Channels DVR monitoring (app/dvrmon.py)

Channels DVR connects to itself for a playlist channel at its own tuner address (`output.direct_url`) and lists that as one more
viewer: `Monitor._drop_own` leaves it out (Status and history) and gives its signal to the plays it feeds. `tuner_of`
(`main.dvr_tuner_of`) says which playlist channels those are.

Status shows one card per coax session and puts the DVR's live plays of that channel on it (`joinPlays` in
status.js): `h_dvrmon_get` adds `coax_id` from `viewers.channel_of` (the number-to-channel map `dvr_watchers`
reads), and each viewer row carries the play's badges and Stop. A play of a tuner source joins the session playing
that tuner channel. Plays that are no coax session get a card per channel (`groupPlays`). `_viewer_plays` drops the
`6-stream-` connections that are the DVR's or coax's own, and `_dvr_plays_itself` keeps the DVR's viewers off a coax
session of a channel (game channels included) the DVR plays from its tuner. Each tuner play carries the activity's `tuner.signal`.

`main.start_dvrmon` runs `dvrmon.Monitor` while `channels_dvr.url` is set: every 10 s it reads `GET /dvr` (the
`activity` map: live, file playback, web player and `0-job-<id>` recording lines; `disk`) and `/dvr/activity` (stream
details), plus cached `/dvr/clients/info` (60 s), `/devices` (5 min, tuners), `/dvr/guide/channels` (10 min, names and
logos), `/api/v1/jobs` and `/dvr/jobs` (60 s, Coming up and the series-pass `RuleID`), and `/devices/ANY/guide/now`
(60 s, only while Status is open or something plays live). Session identity is the activity key; a key gone for two
reads closes the session into `dvr-history.jsonl` (sessions under 10 s are dropped; pruned past 365 days). A non-JSON
answer is a failed read and a failed pass never ends the thread.

Port 57000 (the Channels app on a device): `GET /api/status` for real position and pause, only while Status is open
(`touch()`), only for private IPv4 addresses, 60 s backoff per address; Stop is `POST /api/stop` after a status probe.
A client's `local_ip` counts only when `seen_from` is "local" (a client away from home reports its own home LAN
address). No redirects are followed. Job actions: Stop (`DELETE /dvr/jobs/<id>`, a job recording now by the activity,
padding included), Skip/Unskip (`PUT .../skip|unskip`, series pass only), Cancel (`DELETE`, one-time and not started).
Routes `/api/dvr/monitor`, `/api/dvr/monitor/stop`, `/api/dvr/jobs/<op>`, `/api/dvr/history` and the image proxy
`/api/dvr/art/(logo|file|airing|job)/<id>` (the URL comes from the monitor's own reads, never the browser; images only,
2 MB, 10-minute memory cache). Tracearr (AGPL) was studied for the endpoints; no code was taken from it.

## Event channels (app/guide/events.py)

Ported from epg3r (Jon Maddox, https://github.com/maddox/epg3r; credited in the README). A channel with no guide of
its own in a lineup (`guide_source` is "", or "xmltv" and the provider's XMLTV wrote no program for it this
refresh: `_LineupWriter.covered`; a new channel's tvg-id hint is the guide in a both or xmltv lineup; a
gracenote-only lineup takes no XMLTV) whose first enabled stream's current catalog name parses (`parse`) gets
entries in the lineup XMLTV (`xmltv._add_events` -> `entries`): hourly "start on both coasts" rows with a countdown (`_NOT_A_PROGRAM` knows their titles) from the hour it was built, the
airing, then nothing (no filler after an event or on an idle slot; a team channel reads *No game today*). Names read: a slot label first (`NHL 01:`, `NFL | 02 -`, `US (Peacock 002) |`)
or last (`... | US: ESPN+ PPV 13`), then a date, a time and a zone at the end. Not read: a time with no day, a time
with no zone, a `start: ... stop:` window, a date more than 30 days away; anything else is not an event channel and
gets nothing. The airing: league title and genre from `LEAGUES` (else the event's name), live, new, "Sports event"
and "Sports", `episode-num` `episode/<sha1 of league or label, day in coax's zone, sorted sides, DISTINCT notes>`:
Channels DVR honors an episode-num value starting with `episode/` as the identity, so feeds of one game share one
listing and one recording. Notes that name a feed (Broadcast, In-Arena, a network) do not split it; a language,
women's/men's or game N do.

`Guide` (one per `xmltv.refresh`, shared by every lineup) reads Channels DVR's own Gracenote guide:
`GET /dvr/guide/airings/<series id>` for the `SERIES` ids (checked against Channels DVR; NHL is 191278), only when
an event channel with two sides is matched, and never `/devices/ANY/guide` (12 to 45 MB). Nothing here reads
`/devices/<device id>/guide` either: `dvrguide.read` is its one reader, in the background every 4 hours for the Guide
page, one device and one day at a time. Only `Source == "tms"`
airings (coax's own XMLTV comes back as `xmltv:coax`), no alt casts. `match`: same two teams (`_same_team` levels, tried in turn by
`_hits`: the same words, then every word of one in the other with initials such as NY or KC, then a word of 5+
letters at least 90% alike), at the name's time within 2 h, or for an `undated` name (a time of day, no date: "1pm Ravens at
Bills") at that time of day within 30 min in a US zone in the next 8 days; one program only (live airing first;
two live programs: no match); a language note never matches. A match takes Gracenote's title, EventTitle, summary,
image and times, keeps coax's own `episode/` id and gets no team ids (the game is already on a real channel; a team
pass could record it twice if Channels DVR does not merge the two). A dated game with no match keeps the name's
airing and gets `<team-id system="tms">` for both sides when each resolves to exactly one team among the guide's
games of that league (`team_ids`; `Guide.teams` remembers every name and id seen in
`cache/gracenote-teams.json`, so a team stays known after its games leave the guide). An undated name with no match gets nothing. The DVR down or no URL: names only,
one warning per rebuild. `events.clock` is the one clock (tests freeze it). `Espn` gives the picture of an airing Gracenote did not supply: the home team's logo
(after "at"/"@", else the first side; the other side when that one is ambiguous) from ESPN's public team list
(`ESPN_TEAMS`, read only when such a game needs one, kept 7 days in `cache/espn-teams-<path>.json`, the old copy
used when ESPN does not answer), else the league's logo. `Espn.game`: a dated two-team event in a slot of no known
league that Gracenote did not match is looked up on ESPN's scoreboards (`ESPN_BOARDS`, about 35, for the event's
day in Eastern time, once per day per rebuild, only for starts from 6 h ago to 3 days ahead; a board answering an
HTTP error is skipped, ESPN unreachable or `LOOKUP_SECONDS` (60 s, also the cap on the Channels DVR reads) spent
stops the lookups for the rebuild): same two teams
within 2 h on exactly one scoreboard; it takes ESPN's league name as title, the matchup, the venue and the home
logo, and keeps coax's own `episode/` id. Airings from a name or ESPN start `START_PAD` (15 min) before the listed time
(Gracenote's keep their own); every airing carries `<video><quality>HDTV</quality></video>`. No series-id is ever
written (a league series id on slot games could make an existing
pass record every one of them).

### Event groups, slots (app/guide/events.py, server.h_provider_groups_save)

**Never listed (Dec 11).** A channel in an event group, slot or team, is a source only: its games reach the outputs
as game channels (app/sports, 6000 to 6499). `output.source_only(config, ch)` (`events.event_group`, a failed lookup
means an ordinary channel) is the one check: `output._entries` leaves the channel out (M3U, `numbered`, `grouped`,
`listed_channels`, so HDHomeRun, Xtream Codes, channel collections and the Settings Guide counts), `xmltv._add_events`
drops its `<channel>` and programs, and `channels_dvr._snapshot` leaves it out of its members and drops its
`fingerprint` entries. Its place is still counted (`_entries` position, `_real_numbers` over `listing`), so a lineup
with a start number or a TV lineup gives every other channel the number it had. A tune of its uuid still plays
(`hub.channel_of` reads config) and so does an Xtream play of its id (`xcapi.find`). The Channels page tags it
*Source only*. It lists on the Channels page's *Event sources* tab.
Removed with it: `events.collapse`, `events.prefer`, `config.events.prefer` (an old
config's `events` entry is left alone and read by nothing; a Settings PUT drops the key) and its Settings control,
the snapshot's collapse, the Guide tab's *Event slots* row, and the slot and team part of the
events-only XMLTV rebuild. Lending (a slot or team channel tuned by hand taking the streams of the other channels
with its game as backups: `events.borrowed`, `lent_moved`, `channel_game`, `slot_game`, `team_game`, the hub's
`check_lent`, `_lent_gone`, `_return_home`, `LENT_CHECK` and the Status card's *From* rows) was removed with D1
(Dec 12, 2026): a slot or team channel tuned by hand plays only its own streams. Kept for the Guide page and the "events" index (`browse`, `eventindex`): `lineup_events`,
`stream_airing`, `channel_airing`, `resolve`, fight cards. `events.entries` still builds a slot or team channel's
elements (it also keeps `cache/event-team-airings.json`, which `team_state` reads) and `xmltv._add_events` leaves
them out; `_real_numbers` still numbers a source only channel in the block (it goes over `listing`).

A provider's `event_groups` tag makes the group's channels slot channels (`events.event_group`: main stream's catalog
group is tagged and selected; no catalog, or a renamed group, means an ordinary channel). Saving the Groups dialog
(`PUT .../groups`; `event_groups` is a change set, a tag per changed group and `null` to remove one, merged into the
saved tags; `?dry_run=1` returns `switch_to_xmltv`, the count losing a station) sets guide mode xmltv and drops
the station (`one_guide`); `channel_fields_from_stream(event=True)` starts new channels as xmltv. Auto-match skips event
channels (the channels list marks them `event`, the UI shows "XMLTV · event" and does not count them as unmatched).
`GET`/`PUT /api/providers/<id>/sources` is the Limits page (`{changes: {source: {kind, limit} or null}, order}`, merged).
`GET .../groups` adds `suggested` (`{kind: slots, zone, why}` or `{kind: teams, league, why}`) to an untagged group
whose stream names look like one (`events.suggest_group`: `SUGGEST_MIN` streams, `SUGGEST_SHARE` of the names slots,
under `SUGGEST_LINEAR` 24/7, two names saying an event or "no event"; teams need the league in the group's name and
`SUGGEST_TEAMS` names that are one team each). It is never saved: the dialog's Use button fills the tag in, `zone` is
set only when the names state one after a time, and the dialog refuses a slots tag without a zone. Suggestions held
by Auto-match for a channel that is an event channel now are dropped by the Channels page (`settleHeld`).
`slot_state(config, ch, now)` is the one reading of a slot (the Guide page, lookups): `parse(..., group_zone=, day=)` reads bare 12 and
24 hour times, dates with no zone and the start of a `start:` window in the group's zone (a name's own zone wins; DST
gaps take fold 0); the day of a bare time is `seen_day` for that exact name. Visible: an event starting today in
coax's zone or airing now (a resolved game's own start and stop, else `LEAGUES` hours or `GENERIC_HOURS`), an untimed or unreadable name. Hidden: idle (`PLACEHOLDER`,
which includes `24/7`, also as the whole name in a slot group; and in a slot group `BARE_SLOT`, a label and number
alone, also inside square brackets ("[PPV EVENT 37]"), when the number is padded ("PPV 07"), the label says nothing ("EVENT 26"), or the label is the group's slot
label (`slot_labels`: five or more streams numbered 1 to 99) and the number has at most two digits ("ESPN+ 12");
"UFC 323" stays an event), ended (`OVERTIME`, 1 h, past the
end; team channels the same, by Gracenote's airing when a guide build matched it: `entries` keeps the matched
start and stop in `cache/event-team-airings.json`, read by `team_aired` in `_team`), later day, no catalog name. `entries` fills the hour after an airing's stop with its
title and no episode-num. `output._entries` counts a source only channel's position (all sort modes) and lists it
as an ordinary channel if the event code raises (logged). XMLTV: event-group channels never take provider
programs (`_is_event_channel`) and get no element of coax's either (`_add_events`). A gracenote-only lineup gets no
event XMLTV. `xmltv.refresh_events` reads existing lineup files back and rewrites only the game channels (a failure
keeps the old file); elements an older file has for a slot or team channel are dropped. The "events" index reads
with `Espn(offline=True)`: `Espn.game` reads the scoreboard days a full rebuild kept in
`cache/espn-days.json` (days before yesterday dropped), and team logos come from the kept team lists whatever their age.

Resolving (`events.resolve`, run by `channels_dvr.Syncer._sync_all` at the end of every pass that is not the
five-minute tick, after the push (a provider refresh calls `on_change`, so its names are looked up on the pass it starts,
so the "events" index has the answers), and by `xmltv._refresh` after `schedule.refresh` with the
rebuild's `Guide`, whose `Espn` reads 2-hour-old scoreboard days from disk): `_lookups` reads every stream in a selected slot group from the
catalog and keeps the names `parse` reads as an `event` starting from `RESOLVE_BACK` (6 h) ago to `RESOLVE_AHEAD` (48 h)
ahead (one or two sides), or `untimed` with two sides; language notes are skipped. `_find` takes exactly one game:
Gracenote airings (`Guide.games`, the league's series when the label names one; one program, a single live match
wins over replays; ESPN's id and place only when ESPN's game starts within `AIRING_NEAR`, 1 h, of that airing),
else ESPN boards (`Espn._day` for the start's Eastern day, or the window's days for an untimed name; the label's
league board only when `ESPN_PATHS` has it). Two sides must both match within `MATCH_HOURS`, one side within
`CLOCK_NEAR` (30 min), an untimed name anywhere in the window. Answers go to `cache/event-resolved.json` keyed
`<provider>/<stream_id>` with the exact name and the start it was read at (`when`; a zone correction asks again):
a hit is kept until the name changes or leaves the window, a miss is
retried after `RESOLVE_RETRY` (2 h); a name looked up while ESPN or Channels DVR did not answer (`Espn._down`,
`Guide.incomplete`) is not stored, so the next pass asks again. `_slot` drops a cached game whose `when` differs from
the name's start until the next lookup. The online `Espn(fresh=RESOLVE_RETRY)` reads a scoreboard day stamped in
`cache/espn-days-at.json` within that time from `espn-days.json` instead of ESPN. `_slot` attaches
`resolved_game(...)` (cache only) as `state["resolved"]`; `entries` and `stream_airing` then build the airing with
`game_airing` (Gracenote's title and times, else the `LEAGUES` title or ESPN's league, `START_PAD`, league length,
venue and the kickoff in coax's zone in the description; the id is `game_key(game_id, notes)`). `game_id` is ESPN's
(`espn:<id>`, looked up on the boards even when Gracenote matched) else `gracenote:<program>`; `_team_airing` builds
a team channel's game the same way (`team_game_id`, Gracenote overlay through `Guide.match`), so one game is one
listing on team and slot channels. A resolved slot's title is `state["title"]`
("<league or label>: <game name>"), and `state["game"]` is its game key. `DISTINCT`
includes card parts (early prelims, prelims, main card, multiview).

UFC cards (`fight_card`, called by `entries` and `stream_airing` for an event or untimed name saying "UFC", in
the name or the slot label): `board_games` keeps every bout of an `mma` event as `card` (`_card`: fighters by
ESPN's `order`, weight class from `type.abbreviation`, the bout's `date`, and `title` for a five-round bout at
the weight of a `Belt` accolade one fighter holds), plain values that pass through `espn-days.json`, so
`Espn(offline=True)` gives the same text. It reads `Espn._day` for `_espn_days` (the days `_espn_find` uses; a day
whose kept copy is `RESOLVE_RETRY` old is read from ESPN again on the full rebuild), an event only from `RESOLVE_BACK` ago to `ESPN_AHEAD_DAYS` ahead. The card is the one
with the name's number, else one with a fighter's last name in the name, else (a name with no fighters) the only card; a numbered name
never takes another card. A numbered name whose days have no such card also looks in the kept days up to
`ESPN_AHEAD_DAYS` on (a weigh-in the day before; no request). `Sportsdb` / `event_blurb`: for an event or untimed
name with no league and no card, whose airing says only its name, TheSportsDB's description, picture and venue
(`guide.sportsdb`, key from config, offline with the ESPN reader): `searchevents.php` by name and by the leading
words up to a number, then `eventsday.php?s=Fighting`; a listing fits within 36 h and when one name's words are
all in the other's; `SPORTSDB_NAMES` new names per rebuild, misses retried after `SPORTSDB_RETRY`, kept in
`cache/sportsdb-events.json`. Then `Whofights` (`guide.whofights`): the whole WhoFights list (`WHOFIGHTS`, no key) in one
request when the kept copy (`cache/whofights-events.json`) is older than `WHOFIGHTS_FRESH`, matched the same way;
it gives the full name, promotion and venue, no picture. Before it, `Sherdog` (`guide.sherdog`): the upcoming section of
`sherdog.com/events` (regexes `_SHERDOG_ROW`, `_SHERDOG_BOUT`, `_SHERDOG_WEIGHT` over its schema.org markup), then
the matched card's page for its bouts, `SHERDOG_PAGES` pages per rebuild, kept in `cache/sherdog-events.json`.
`tests/__init__.py` replaces `events._page`, so no test reads a web page. `_Site` is the shared reader for a
streaming service's pages (a kept list, then the schema.org `SportsEvent` of each event page a name fits, `_ld_event`);
`Trillertv` (`guide.trillertv`, `/schedule/` rows, the description after the last check mark) is the first. `Floracing` (`guide.floracing`, asked last) lists events from the
site's sitemap (names from the address, no dates, daily) and takes the date, venue and picture from the event page. The scoreboard has no segment field: bouts of a segment share a start time, two times
are prelims and main card, three add early prelims (`CARD_PARTS`). The text replaces the airing's description
(the name's notes are appended) and lists `CARD_ALSO` (5) bouts after the first.

### Event groups, teams (app/guide/schedule.py, events.team_state)

A tag `{"kind": "teams", "league": id}` (league is an ESPN path such as `football/nfl`, or `tsdb:<idLeague>`; the
config drops a teams tag with no league) makes each channel in the group a team channel. `GET /api/event-leagues`
lists the choices (ESPN always, `tsdb:` ones only with `thesportsdb_key`); the Groups dialog loads it once per
open and the Event select is Off / Slots / Teams. `events.team_state(config, ch, now, memo)`: the channel's own
name (else its stream's) is matched to exactly one team of the league's cached team list; no list means the one
team whose side appears in the window's games. Listed: a game today in coax's zone that has not ended, a game
airing now, an unknown or ambiguous team (`unknown_team`), a league with no cached schedule for today
(`source_down`). Hidden: a known team with no game today. That `visible` field no longer decides any output (a team
channel is never listed).

`schedule.py` holds the sources. ESPN scoreboards are cached per league and day in `cache/espn-board-<league>-<day>.json`
(Eastern days: yesterday, today, tomorrow), team lists in `cache/espn-teams-*.json` (TheSportsDB's too, under
`tsdb:<id>`); a cached copy is used whatever its age when the source fails, and a failed league/day is not asked again
for `FAIL_SECONDS`. TheSportsDB fills a league/day ESPN cannot answer and supplies `tsdb:` leagues. Only
`schedule.refresh`, called from `xmltv._refresh` (the full guide refresh: every `GUIDE_REFRESH_HOURS` = 12, or after a
provider refresh), reaches the network. Everything else uses
`schedule.cached_games` / `cached_teams` only. The key is never logged. Not done: asking TheSportsDB when ESPN
answers but lacks a team.

## Guide page (app/guide/browse.py, index.py, match.py, dvrguide.py, eventindex.py)

Design: `docs/superpowers/specs/2026-12-06-guide-page-design.md`. It reads the config, the cached catalogs and the index
files, and makes no request of its own. Only `dvrguide.read` does, to Channels DVR.

**Indexes.** One SQLite file per source, `cache/guide-<source>.db`: `dvr`, `events`, `xmltv-<provider or XMLTV source id>`.
A `Writer` builds a temporary file and renames it over the old one; a `Reader` opens it read-only and immutable, one per
request. No WAL (appdata can be a FUSE or network file system). Programs are kept from 3 h ago to 14 days ahead
(`KEEP_BEFORE`, `KEEP_AHEAD`), descriptions to 400 characters. `search` (FTS5) has title and subtitle, and the description only
without a subtitle; it is contentless (`content=''`): only its rowid can be read, the text is in `program`. `ends` has the
last stop of each channel, so `covered()` never reads the programs. A write without any program keeps the old file, except
for `events` when no stream failed and for `dvr` when no channel is enabled. The files are not in backups; `cleanup.py` removes `guide-xmltv-*` of deleted sources.

| Source | Filled | When |
| --- | --- | --- |
| `xmltv-<id>` | `index.Sink`, from the parse of `xmltv._fetch_and_parse`: the same download, every id in it | each `xmltv.refresh`, unless the file is under 4 h old (`FRESH_SECONDS`) and this process indexed the same guide last (`_guide_of`: the address, without the query of one made from the lines, which has the idle line's login; a restart indexes again) |
| `dvr` | `dvrguide.read`: `/devices`, `/dvr/collections/channels`, then `/devices/<id>/guide`, one device and one day at a time | `Timer`, every 4 h; 15 min after a failure or while the copy has no program; at once for another DVR address (the file has a hash of it, `Reader.origin`; a copy of another server is never shown, `dvrguide.stamp`) |
| `events` | `eventindex.rebuild`: `events.stream_airing` for every stream of the providers switched on, and `events.channel_airing` for each team channel (`c:<channel id>`: its own name says the team, as in the lineup XMLTV), cached files only | `Timer`, at startup, every hour, after a provider refresh (`wake_events`), after a config change it reads (`eventindex.inputs`) and when a guide refresh cached a new schedule (`eventindex.schedules`); `wake_events` and a config change also between two days of a `dvr` read |

A sink never raises: its first error is logged and noted (`index.note`, shown on the page) and the lineup's guide goes on as
if there were no index. `xmltv.refresh` commits the sinks (which builds the SQL and search indexes) only after the lineup
files are in place and `_refresh_lock` is free, so event updates and the next refresh do not wait for it, and not for a source
that failed. `index.commit_all` builds one at a time; a refresh meanwhile reads no guide again that is being built with programs (`_waiting`),
and of two guides of one source the newer stays. If that build fails, the old index stays until the next refresh. Until then
each source's temporary file stays open. The Channels DVR sync does not wait for the builds (`refresh(wait=False)`, a thread).
An index is given up when less than 500 MB of the volume is free (`RESERVE`), with every other sink of that refresh ("not
enough disk space"), to keep room for the downloads and lineup files. That is checked at the start and at each batch of
programs, not while the SQL and search indexes are built: a finished index can leave less than that free.

**Rows.** `Browser` builds all rows at once and keeps them until the config, a catalog or an index file changes
(`_inputs`), or a channel's last program ends (checked at most once a minute, on a request). `Timer` calls
`Browser.prepare` at every check (60 s): once a request has built rows in this process, it builds them again when an index
file is new (at least hourly, after the `events` rebuild), so the next request does not wait. Before that it does nothing:
the first request after a start builds them. A config change is built by the next request, unless it switches on a source
that already has an index. Keys:
`c:<channel id>`, `d:<device>/<id>`, `s:<provider>/<stream id>`. Order: coax and DVR channels by number, then streams by
provider, group and name.

- A coax channel in Channels DVR is one row (`channels_dvr.device_id` tells coax's own sources). Hidden there: no row, and its
  streams do not come back as rows.
- A channel that is only in lineups switched off (`config.lineups_off`, also for Status) is the same on the
  Guide page: no row, no backup target, and its streams stay `added`. On the Channels page it lists on
  *Off / not sent* (`lineups_off`) once the lineup view is read, and is hidden by the no-view fallback.
- The Guide hides a TV-only channel from rows and backup targets unless one of its enabled lineups
  carries it (`output.hidden_tv_only_ids`). This also applies to slot and team channels, which always
  stay out of playlists.
- A stream on an enabled channel (`state` `added`) is a row only with its provider as the source. On disabled channels only
  it is `off`, with Turn on.
- Programs, the first that has any: DVR channel: its own, then a matched station. Coax channel: its DVR guide, then a
  station by id, its XMLTV id, its event entry, then (only when it is in the DVR) a station matched by name. Stream: XMLTV by
  tvg-id, event entry, matched station. In an event group: the event entry only, a team channel's own.
- coax's own event entry read back from Channels DVR is never shown as the DVR's guide (`_coax_programs`), except for
  an undated name ("1pm Ravens at Bills"), which has no event entry: in the place of one, the copy's one program that
  has not ended, while it is still the game Gracenote places for the name (`events.placed`, as `Guide.match`).

**Matching a station** (`match.Stations.find`): the same station id (`how` `id`), else exactly one station with the same call
sign or name (`how` `name`, labeled "matched by name" everywhere). Never a similar name, a shared guide id, a bare network
name, another feed (East, West), or a name or group marked with a country outside the Auto-match regions. ALT, ALTERNATE and
LIVE are part of the name here (`_OWN_FEED`), unlike in `backups.describe`. A group's country is read at its start (all
in a bracket there, "[US/UK] Sports"), else at its end and in brackets (`_group_marks`). Filler never enters
an index, except Gracenote's own titles: "No event scheduled", or a title that is the channel's own name without an episode
name (`match.is_filler_keys`; the channel's name or a time is none, so a channel with a single show keeps its guide).

**Airings pages.** `Browser.airings` reads `FIRST_HITS` programs of each source, then three times as many (at most `MAX_HITS`)
until the page is full of entries that start at least four `START_SLACK` (ten with several regions) before the first program left out: those are the
same, in the same place, however much is read. So "total" grows while one scrolls, and "more" says it is not all. After an
action the list can have changed anywhere, so the page asks for the next airings from three times `START_SLACK` before the
start of its last one (`since`): the programs of one entry are within that. It knows what it has by each place's own program (`start`, `said`), not by the one shown,
and leaves out an airing only when every place is on screen (`isThere`): a place can go from one entry to another.
A place that only `_Airings.fill` added has no `said`: entries of two pages can share it.

**Merging airings** (`match.same_airing`, `browse._Airings`). Two programs are one entry only when they start within 5 minutes
and have the same Gracenote program id (`EP`, `MV` only), or the same title and the same episode or matchup, or the same
title on the same station or channel key with nothing that says they differ (two program ids do, also through a third
program without one, and with several Auto-match regions the countries two names are marked with; a name without a mark
goes with a marked one, unless it can be that of two countries). Different episodes, parts or games never share an entry, also on one station. Rows that share a guide id can be different stations: another program brings in only the rows
of its own station, unless the two programs say the same. The result never depends on the order of rows, sources or starts.
This holds for all content, not only games: a duplicate entry is acceptable, a wrong place is not.

**Routes** (`server.py`, "the Guide page"): `GET /api/guide` (filters, ages), `/api/guide/grid`, `/api/guide/airings`,
`/api/guide/airing` (`row`, `start`, `title`, `subtitle`: one entry with every place), `/api/guide/add` and
`/api/guide/backup-targets` (`provider`, `stream_id`); `POST /api/guide/add` makes the channel, only with a guide from
the GET's `choices`, and answers 409 with the channel when the stream is on one. Add as backup and Turn
on use the channel routes. At most 200 rows or airings, 6 hours and 20 places per heading in one answer; Airings reads at
most 5,000 programs of a source for a search (`more`: the list ends early), the grid search has no limit.

Invariants: no stream, probe or provider line from this page, and no new provider request. The DVR guide is read on its own
timer only, never for a search, a page view, an added channel or a guide refresh. Stream URLs and logins never reach an
index, a log or an answer (`guide.Logins` in every Writer, which leaves out a channel key with one and its programs, and `_Views`; `index.error_text` for errors, which have no address
at all). An index problem never stops or changes a lineup's guide.

### Watching in the browser (app/watch.py, hub.WatchSession, pages/watch.js, pages/watchpage.js)

The Guide page's Watch dialog, its dock and the Watch tab play a row's feed in the browser. A provider stream plays
through `Hub.open_watch`: a `WatchSession` takes a free line only (it never evicts), gets a non-numeric channel id
("w1") so the engine asks for no backups, extends no recording and checks no DVR join, and is never restarted,
kept alive, charged to Smart Standby or written to history. It ends when its engine ends, after `WATCH_NO_VIDEO`
(20 s) without new video, or when it is stopped. A coax channel's Default feed plays through Channels DVR, which tunes
coax's `/stream` like a TV (so it holds a line as a tune does). `app/watch.py` pipes the MPEG-TS through ffmpeg
(`pipe:0` to `pipe:1`, so no address or login reaches its command line) into one fragmented MP4 for the page, or
MPEG-TS for VLC.

Line order: a DVR tune, a recording, a line move or a hand switch that needs a line stops a watch first
(`Hub._evict_watch`, reason "taken"), then an on demand play (`_evict_vod`). A watch waits up to 3 s for another watch
of its provider that is stopping.

Routes: `GET /api/watch` (`row`, the feed by what it is, `provider` and `stream_id` or `device` and `number`, found
among the row's feeds as they are now and `cannot_play` when gone; `wid`, `format`, `seq`: the stream; a bare `feed`
position is only an older playlist's), `GET /api/watch.m3u` (a playlist for VLC, no login, from the Base URL), `GET /api/watch/<wid>` (state, reason, how it plays), `POST /api/watch/<wid>/stop`
(`seq`: a stop or GET with a lower number than the watch's is ignored, and a stop that arrives while its GET waits
for a line ends it with 409). The page's player (`createPlayer` in pages/watch.js) feeds MediaSource (or
ManagedMediaSource), takes the codec from the init segment's avcC box, keeps the last minute, and stops its watch at
coax on every exit.

## Sports page (app/sports/, pages/sports.js)

Read-only. `main.start_sports` refreshes the index in its own thread 60 s after start, then every hour (never on a
request). A refresh reads only what is due (today and tomorrow hourly, later days about every 6 h), keeps each
source's answers, and builds `cache/sports.db` again in a temporary file renamed over the old one. A source that fails
or answers with nothing keeps its previous rows; TheSportsDB is `off` without `thesportsdb_key`. The file can always
be rebuilt and is in no backup. TheSportsDB's country is a game's venue, so each TheSportsDB league id takes one country for all its
games (`_sportsdb_countries`): the one ESPN files the same games in (kept across builds in meta `filed`, so a build
without ESPN's copy keeps it), else its name's, else that of more than 60% of its games (`MOST`), else
International. A league or team key that stops being one (a move to another country, a merge) leads to its key now:
each build compares its leagues and teams with the last build's by source id, and the alias table (source `key`)
keeps every old key, chains followed to the end, loops dropped (`index.canonical`).

**Routes** (`server.py`): `GET /api/sports` (`{status: {state: ready|building, refreshed_at, sources}, sports: tree}`;
no file yet answers `building` and an empty tree), `/api/sports/league?key=`, `/api/sports/team?key=` (404 for an
unknown key), `/api/sports/search?q=` (leagues and teams whose names hold q as whole words or a word's start, case and
accents ignored, plus every league and team of a country q names, `index.countries_named`, given back as
`countries`; 50 of each). `day`, `browse` and `search` take `offseason=1`: sports and leagues with no games in the 14
days are listed too (games 0); without it only those with games, pinned ones included. The index files every league
of ESPN's league list (`fns["espn_leagues"]`, `_build(known=)`) as a league with no games under the key its games
will have, so `league`, `exists` and a guide follow work in its off-season. `POST /api/sports/pin` takes `{sport,
pinned}` or `{kind: league|team, key, pinned}` (`sports.favorites`, keys resolved like guide follows); `day` puts
pinned leagues first and lists pinned clubs' games in `clubs`, and league, team, browse and search rows carry
`pinned`. The page follows `#/sports`, `#/sports/browse` and `#/sports/browse?league=<key>|team=<key>` (`reroute`). The page's
filter, `sports.filter` (`config.sports_filter`: per dimension sports, regions, countries, leagues, teams a mode
all|only|never and items; leagues and teams by key, resolved through `index.canonical`), is applied by
`app.sports.pagefilter.Filter` to `day` (games, counts, sport list), `browse` and `search` (not with `all=1`, the
menu's pickers), never to the guide or to a league's or team's own route. `GET /api/sports/filter` answers it with
the sports, regions and countries (`index.countries`, `regions.region`) and the picked keys' names;
`POST /api/sports/filter` {dimension, mode, items} saves one dimension. `POST /api/sports/limit` `{limit}` saves
`sports.game_limit` (1 to 300, the game channels one local day may hold; `guide.limit`), re-plans and answers
`{limit, counter}`. Every game
goes through `server.sports_game`: listed fields only, each stream source cut to provider, provider_kind, name and why.
Stream ids, URLs and credentials never reach the browser.

## Video on demand (app/vod.py, app/vodproxy.py, app/providers/vod.py)

- **Catalog.** Xtream: get_vod_categories/get_vod_streams/get_series_categories/get_series into
  `cache/vod-<pid>.json` plus a small `vod-<pid>-groups.json` summary the Providers dialog reads. The Library
  never keeps the full list in memory (137k movies parse to about 200 MB); the On demand page keeps a slim index
  (`app/ondemand.py`, below). Episodes come from one get_series_info per series in Add all groups and per
  hand-picked show, cached by `last_modified` in `vod-<pid>-episodes.json`, paced, five failures in a row end the run, an
  empty answer is a failure (panels answer empty when they throttle). M3U: `m3u_split` moves video files and
  `/movie/` `/series/` addresses out of the channel catalog; `S01E02`/`1x02` names are episodes.
- **Preview.** `POST /api/ondemand/preview` {provider, add_all: {kind, group, on}} or {provider, available:
  {movies, series}} answers `leaving` and `joining` (titles, movies, shows, episodes where known, shows not read yet),
  copy by copy (`ondemand.difference`); every Add all and Providers confirm shows these numbers. Episode counts:
  `ondemand.Episodes` (Xtream episode cache, M3U catalog; one per positive season and episode).
- **Removals yield.** `_drop_missing` and `remove()` delete in `REMOVE_BATCH` (500) batches and raise `_Preempted`
  when any provider has new picks; new hand-picks are created first in `_publish`, before the full Stream File
  rewrite and the removals.
- **Choices.** `provider.vod`: `movies`/`series` = groups made AVAILABLE on the Providers page (catalog only,
  nothing goes to Channels DVR for that); `all` = Add all groups (every title, now and later); `picks` = hand-picked
  title ids (`movies` ids, `series` ids). `config.fill_defaults` turns a vod without `all` (written before the On
  demand page) into Add all for every available group, so an upgrade changes nothing; `library` is ignored.
  Helpers in `app/vod.py`: `selected`, `add_all`, `picks`, `materialize` (writes the implied `all` out before any
  edit), `quality` (DV/4K/HD from the provider's labels, else HD).
- **Plex choices.** Beside `all`/`picks`, `plex_all` (groups) and `plex_picks` (title ids) say what coax's Plex
  server lists; a title is in Plex when its group is in `plex_all` or its id in `plex_picks`, available groups
  only. No implied default (an older config sends nothing to Plex). Helpers `vodlib.plex_all`/`plex_picks` (sets;
  `app/plexserver/library.py` reads them). Nothing is imported for Plex, so the Channels DVR `Library` never reads
  them, and a Plex change never calls `request()`. `ondemand.Choices(provider, dest)` reads either destination;
  `tidy`, `apply`, `set_add_all` take `dest`; `apply_availability` prunes both. Channels DVR slows down badly with
  tens of thousands of titles (every movie request walks its library): Plex is the recommended destination for
  big groups, and every Channels on demand description says so.
- **Plex server (`app/plexserver/`).** `library.py` makes two sections, Movies (`MOVIES_SECTION` 100) and TV Shows
  (`SHOWS_SECTION` 101), of every provider's titles; a title's groups are Genre tags (`tags`, cleaned names), so the
  `/genre` menu and filter list them. One title per title, language and tier (`vodcat._title_key` plus
  `copy_language` plus `copy_tier`, order `TIERS` hd, 4k, dv): tiers are separate titles with their own watched
  state, so the owner picks by title; a 4K title's Media is titled 4K (4K Dolby Vision, `DOVIPresent` on DV).
  A better duplicate of one title, language and tier replaces the file but keeps the oldest copy's ratingKey
  (`first_id`), and left-out copies' keys and parts map to the title in `by_key`. Timeline and scrobble store
  view state under the title's own ratingKey, and
  Continue Watching reads only those. The sidecar's control
  libraries are the keys, matched by title only ("Coax Movies" grants every movie section, "Coax TV Shows"
  every show section, `auth.grant_of`; never by positional section id); the
  facade asks the library for each section's kind. `connect.py` is Settings' Connect button: a plex.tv PIN under
  the install id in `<data>/cache/plex-client-id`, then (user token, not kept by this class) claim, FriendlyName
  "Coax", the missing control libraries. The button runs `app.guide.plexaccount.Account`, a Connector that keeps
  the token for the guide first and then calls this setup where coax serves a Plex server; Disconnect forgets the
  token, and a sidecar marked disconnected gives the guide no token (`plexguide.sidecar_token`). The marker
  (`<data>/cache/plex-disconnected`) holds the machine id, and a second line `listed` when Disconnect ran without
  the Plex server and so could not delete the device on plex.tv: a later Disconnect with the server deletes it (a
  refused token means it was removed by hand), and Connect claims a marked machine again unless it is `listed`
  and plex.tv still lists it.
  `metadata.py` matches every Plex title on metadata.provider.plex.tv with the sidecar's
  own token (TMDB id, else title and year; 4 at once, backoff on 429/5xx, a miss retried after 7 days) into
  `<data>/cache/plex-metadata.json`; the library merges it (pictures as `/photo/coax/poster|backdrop/<key>`, so apps
  refetch) and asks for what apps open first. Episodes keep provider data. `/api/plex/status` adds `connected`,
  `sections` and `metadata`. `COAX_PLEX_VOD_BASE` and `COAX_PLEX_DEBUG` are test-only.
- **Plan.** `plan()` files Add all groups first exactly as before (one copy stands for a title two of them list,
  labeled with both groups), then hand-picks of available groups. A pick an Add all group already carries is the
  group's. A pick of another copy of a title already planned is a second copy, folder `<Title (year)> - <group>`
  (numbered if needed), labeled with its own group. `Plan.picked` (paths and show ids created first),
  `present` (`m:<id>`/`s:<id>` -> path or group id), `picked_keys`, `folders` (show id -> episode path prefix).
- **Order and preemption.** `_publish` creates hand-picks first, then the rest with `preemptible=True`:
  `request(pid, urgent=True)` (Save, Add all off, a Providers save) puts the provider in `_urgent`; a running
  `_create` or episode loop of ANY provider stops between items and raises `_Preempted`, `sync` requeues it (not an
  error, no `last_sync`), and `run_once` starts over with urgent providers first. Picked shows
  sort first and their episode lists are read before the publish. `_note_present` records `present` (keys in
  Channels DVR) and `where` (pick key -> path or show folder) in vod-state.
- **Deletions.** `_respect_deletions` (each sync, before planning, at most `DELETION_CHECKS` 300 picks in turn):
  a pick whose DVR file reads `Deleted` or 404, or a picked show whose `GET /dvr/groups/<id>` reads `Deleted` or
  404 (never judged by its episodes: deleting each episode after watching keeps the show), leaves `vod.picks` and
  the state (never re-added; picking it again adds it afresh). Unknown answers keep the pick, and when most picks
  checked are gone at once (3 or more, over half) nothing is dropped: that is another DVR, not deletions. Add all
  titles keep the old rule (the state keeps their id, so coax never re-creates them).
- **Places.** `plan(keep=where)`: picks already in Channels DVR keep their path or show folder and are placed
  first, so picking another copy never moves the one that is there. Copy names trim the title to 120 bytes so the
  group and a number always fit.
- **Library.** `Library.sync` writes one `.strm` per title under `/imports/Movies/.coax/<pid>/` and
  `/imports/TV/.coax/<pid>/<Show>/Season NN/` holding `<base_url>/vod/<pid>/<m|e>/<id>.<ext>` (never the
  provider's URL). The dot matters: Channels DVR's scanner skips any folder starting with `.` (`shouldSkipDir`),
  so it never imports them (it takes about 2 s a title, serially). coax creates each item itself with the
  undocumented restore call `POST /dvr/files` (one File JSON; `?multi=1` takes an array but answers only `true`):
  `ImportPath` `Imports/Movies|TV`, `Path` relative to it, `GroupID` = `ImportGroup` (`movies`, or the show's
  group id `coax-<pid>-<series id>`, which the first episode creates), `VideoURL`, `CreatedAt`, `VisibilityMode`,
  and an `Airing` that must have `Source`, `Title`, `Time`, `Duration` and `Channel` (else 400 `invalid file`).
  No lookup runs in the call. A new show's first episode goes alone, then `PUT /dvr/groups/<id>` names it (Name,
  Summary, Image, FanArt, Genres, ReleaseYear, ReleaseDate, Categories). `cache/vod-state.json` keeps
  `files` (path -> DVR id), `groups`, `hidden`, `hidden_shows`, `todo`, `retry`, `present`, `where` and `src`
  (path -> the provider title it plays, `m/<id>.<ext>`: a path that comes to play another title gets a new item;
  a 1.0.8 state without it is never recreated). The files must stay: the
  DVR's import prune deletes an item whose file is missing, and `DELETE /dvr/files/<id>` removes the file too.
  Removed titles: `DELETE` then `PUT .../permanently_delete` per item, `DELETE /dvr/groups/<id>` per show, never
  a DVR-wide prune. Every write to Channels DVR (POST/PUT/DELETE) waits in `WriteGate` (2 at once, at most 4;
  a write over 12 s or a 503 halves it and rests 15 s): more at once only queue there and stall the apps. An add
  with no answer goes to `state["uncertain"]`; `_adopt()` reads the ids handed out since and takes in a match by
  path, never adding it twice. Labels: `plan()` gives each title `meta["labels"]` ("Provider · Group" for every group it is
  in; an episode, its show's), sent as the item's top-level `Labels` on create. `_labels()` updates the rest with
  GET then PUT of the whole item to `/dvr/files/<id>` (a partial body fails), adding and removing only the labels
  coax set (`state["labels"]`, file id -> list), so the user's stay. Query them in a Smart Rule as
  `labels="Provider · Group"` (quoted). No collections or Personal Section: `_drop_collections()` deletes the ones
  an earlier version made (by the ids in `state["collections"]`/`state["section"]`) on the first sync; a 20,000-title
  collection opened slowly. The earlier scanned layout (`Movies/coax/<pid>`,
  `TV/coax/<pid>`) is taken out once (`_migrate`: its items found by path in `/api/v1/movies|episodes`).
- **TMDB matching.** A `vod-match` thread works through `todo` (`MATCH_WORKERS` 4 at once, shows first): a movie
  with the provider's TMDB id gets `PUT /dvr/files/<id>/matches/tmdb/movies/<tmdb>`; without one, `GET
  /dvr/files/<id>/matches/tmdb/movies` (searches the item's title and year; `?q=` is a raw query) and
  `best_match` (same name, year within one). A show: `GET /dvr/groups/<id>/matches/tmdb?q=<name>`, then `PUT
  /dvr/groups/<id>/matches/tmdb/<tmdb>` with the search result as the body (`{"id": N}` at least; no body is
  400), which fills every episode; the group's own Summary/Image come from the result via `PUT /dvr/groups/<id>`.
  A match is about 1 to 2 s of the DVR's own lookups; an error retries after 10 minutes, "no match" is final.
  Runs on Save and every `refresh_hours`; a provider switched off pauses.
  Order within a sync: movies and shows with cached episodes are published first,
  then episode lists newest `last_modified` first in batches (`BATCH_SERIES` 300 or `BATCH_SECONDS` 600, each
  published at once) within `EPISODE_BUDGET` (30 min); series left over set `continue_at` (15 min, or 1 h after
  throttling) so the next sync comes before the daily refresh.
- **Playback.** `Plays` keys a play by (client IP, provider, title), takes a hub slot (`Hub.vod_hold`, a `VodHold` in
  `_slots`), and passes bytes through untouched. Nothing in it names a player: every rule goes by the shape of the
  reads and what the app reports. One fetcher thread per play (`_fetch`) holds the one provider connection and moves it,
  closing the old one first, between `Want`s (one per request):
  - `_pick`: small reads (under `SMALL_PIECE`) and playback take turns when both wait (`SMALL_SLICE` 1 s, `BIG_SLICE` 4 s).
    Bytes go to every want at the connection's position. A want's bytes are limited (`PIECE_HOLD`, `AHEAD`), the play's
    too (`PLAY_HOLD`, the stalest unread want given up). The first 8 MB (`HEAD`) is kept and a want takes from it.
  - Strays: a closed read away from byte 0 of a title with no play is `stray`. It waits `STRAY_WAIT` (4 s) with no line
    and no connection, joins a play of the title that begins, and is refused `STRAY_STATUS` (410) once the same player
    (address and User-Agent) plays another title (`_elsewhere`) or its viewer backed out (`_backed_out`). A large piece of
    a title really played with no stop report is a refill (`_refill`). A fresh open first ends that player's strays,
    connection closed, and rests its other titles (`_leave_others`, `Play.rest`).
  - The line (`Play.keeps_line_for`): a stop report ends the named title at once (`stopped_title`, `stop_idle(files=)`,
    `Transcoder.stop_titles`); 8 s (`LINGER`) when the app reported a pause (`app_paused`), when coax's converter reads
    it, or at most a probe's worth was read; else 45 s (`LINGER_READING`, longer than a player's refill gap). A read left open
    gives its line back too (`Play.park`) and the next bytes take one (`_take_line`).
  - The provider: a connection silent for `STALL_READ` (5 s) is cut and reopened at the same byte, uncounted as a failure;
    failures are cleared only by bytes delivered; busy answers retried 10 s and logged at info. Only explicit ranges go
    upstream (some CDNs answer 500 to `bytes=-N`). A closed read near the end fetches what it asks; a read to the end of
    the file fetches and keeps the last 4 MB (`TAIL`).
  - `_player_gone` ends a want its player closed (over TLS, anything readable is the close).
  `Hub.open` stops a VOD play (2.5 s at most) when every line is busy: tunes and recordings win. `Plays.status()` feeds
  `/api/status` `vod_plays` (one Status card per play holding a line, not coax's own reads; a conversion shows its encoder).
  `vodproxy.py`'s constants carry the reasons.
- **Plex first plays and conversions (`app/plexserver/`).** Browsing reads no file. `h_queue_create` reads a title's facts
  (`Facts.read_before_play`, 8 s at most, failures retried after 60 s), because Plex for Apple TV asks for a conversion of a
  file the queue says nothing about. `plex.convert_old_formats` (off by default): `transcode.old_format` converts anything not
  in `LEFT_ALONE_VIDEO` and `LEFT_ALONE_CONTAINERS`, listed on the Settings page and in the README: the decision says convert and
  `_steered` points `Part.key` at the conversion. Such an app gets a whole-title HLS video (`wholeTitle=1`, `whole_playlist`,
  `_whole_segment`, forced keyframes every `SEGMENT`, no LIVE badge, idle `WHOLE_IDLE` 45 s). An app's own conversions are
  growing playlists and it seeks with a new start. Every conversion reads at 2x after a 30 s burst (`READ_RATE`, `READ_BURST`),
  tries the GPU end to end, then CPU decode with GPU encode (`*_upload`, first for anything but H.264 or HEVC), then the CPU. An HLS run after an
  earlier one carries on its clock (`run_at`), and one that died or ended well short of the title starts again at the next request.
- **On demand page API (app/ondemand.py, server `h_ondemand*`).** `Catalogs`: per provider a list of slotted
  `Title`s (kind, id, name, year, groups interned, quality, search text, added, hash of the plan's file name for
  duplicates) newest first, rebuilt when `vod-<pid>.json` changes (mtime, size), one build at a time per provider
  (172k titles: about 3 s, 81 MB). Search: NFKD without accents, lower case, no punctuation, no leading
  The/A/An, every word must appear in "title year". `GET /api/ondemand` (groups with counts, Add all, picked, in
  Channels; library status), `GET /api/ondemand/titles` (`view` catalog|content, `kind`, `provider`, `group`,
  `q`, `filter` duplicates|pending|picked|add_all|draft|chosen|not_added|in_channels (duplicates counted across every provider, a title's copies together A to Z), `offset`, `limit` <= 500, `keys=1` for
  select all matching: Add all titles are never selectable), `GET/PUT /api/ondemand/draft` (`/data/ondemand-
  draft.json`, `rev`, 409 on a stale rev, `tidy` drops changes the provider no longer allows, with notes; answers
  carry `duplicates`), `POST /api/ondemand/save` (applies adds/removes to `vod.picks`, clears the draft, `request(
  urgent=True)`), `POST /api/ondemand/add-all` (applies at once after the page's confirm; on absorbs the group's
  picks; drops unsaved changes inside the group). The Providers save (`PUT /api/providers/<id>/vod`) sets
  availability only and prunes `all` and `picks` (and `plex_all`, `plex_picks`) of groups made unavailable.
  Destinations: the draft file holds `pending` (Channels DVR) and `plex` (same shape); `PUT` without `plex` keeps
  the stored Plex changes; Save applies both (answer adds `plex_added`, `plex_removed`) and requests a Channels DVR
  sync only for `pending`. `add-all` and `preview`'s `add_all` take `dest` (`channels` default, or `plex`). Rows
  carry `plex_via`, `in_plex`, `plex_pick`, `plex_draft`; the frame's groups carry `plex_all`, `plex_picked`,
  `in_plex`, and the frame has `plex.enabled`. The Content view lists titles chosen for either; filters `picked`,
  `add_all`, `draft`, `chosen`, `not_added` cover both, `in_plex` is Plex's, the rest are Channels DVR's.
  `keys=1&dest=channels,plex` skips only titles every listed destination carries by Add all (`dest` defaults to
  channels, the old answer).
  Jellyfin is the third destination, the same way: `jellyfin_all`/`jellyfin_picks` (helpers
  `vodlib.jellyfin_all`/`jellyfin_picks`), draft key `jellyfin` (`ondemand.DRAFT_KEYS`; `Draft.write_dest`), Save
  answers `jellyfin_added`/`jellyfin_removed` and calls `app.jellyfin.request()`, `dest` `jellyfin` on add-all and
  preview, rows `jellyfin_via`/`in_jellyfin`/`jellyfin_pick`/`jellyfin_draft`, groups `jellyfin_all`/
  `jellyfin_picked`/`in_jellyfin`, frame `jellyfin.enabled`, filter `in_jellyfin`. `ondemand.DESTS`, `_FIELDS`,
  `_READERS` and `LABELS` list every destination; a new one is added there.
- **Jellyfin (app/jellyfin.py).** Config `jellyfin` {enabled, url, api_key (masked like line passwords), folder
  (coax's mount, `/jellyfin`), jellyfin_folder (the same folder in Jellyfin, `/media/coax`)}. One thread: a sync on
  `request()` (Save, add-all, `POST /api/jellyfin/sync`, `on_refresh`, the config listener `on_config`), when a
  provider's `vod-<pid>.json` changes, at `continue_at`, and daily. `plan()`: per kind, every title with a Jellyfin Add
  all group or picked from an available group, `Movies/<Title (Year)>/<Title (Year)> - <1080p|4K|4K Dolby
  Vision>.strm` (by `copy_tier`: versions of one title) and `TV Shows/<Show (Year)>/Season NN/<Show (Year)> -
  SxxEyy.strm` (one copy per show: HD, else 4K, else DV); a `copy_language` other than the provider's most common
  one adds ` - <LANG>` to the title. `merge()` joins the providers' plans: another provider's movie of the same name
  is one more version (`(<pid>)` after the label), its show of the same name is left out. Folder names `Movies`/`TV
  Shows` (`(coax)` when taken); per-group folders and libraries of the older layout (state entries with a `group`)
  are removed once their provider is read. `.strm` files of a provider not read in the sync (switched off, list
  missing) are kept (`owner()`: the COAX_STRM shape, `<base>/vod/<pid>/<m|e>/<id>.<ext>`, whatever base the file carries).
  Episodes: `episodes_for` cache first, then `BATCH_SERIES` batches within `EPISODE_BUDGET`, skipped while the
  Channels DVR `Library.running` has that provider (`busy`); left-overs set `continue_at`. Libraries: `GET/POST/
  DELETE /Library/VirtualFolders` with `X-Emby-Token` (and the `Authorization: MediaBrowser Token=` form), made
  with chapter images and trickplay off, `POST /Library/Refresh` at most every `REFRESH_EVERY` (300 s; a tick does
  only the scan when that is all that is owed). `cache/jellyfin-state.json` keeps `folders` and `libraries` coax
  made; only those are removed (libraries only while every path is under jellyfin_folder; a library of the user's
  that already reads a folder is left to them), and only `.strm` files inside them. A provider switched off keeps
  its files; Jellyfin switched off is a pause. `GET /api/jellyfin/status`: enabled, reachable (`/System/Info`,
  cached 30 s), server, libraries, files, last_sync, error, running, series_left, scan_due.
- **Episode cache is shared.** The Channels DVR sync, Plex and Jellyfin read episode lists into the same
  `vod-<pid>-episodes.json`: `episodes_for` merges what it read into the file under a lock and drops only series
  outside `keep` (the Channels DVR sync passes the provider's whole series list), so no caller drops another's.

## Remote access (app/auth.py, app/audit.py, server.Handler._dispatch)

- Two listeners on one `App`: 7780 (`server.port`) and `TUNNEL_PORT` 7781 (`make_server(..., tunnel=True)`, started
  by `main` on 127.0.0.1; a bind failure there is logged and the main port still serves). 7781 is for the built-in
  cloudflared only and never published.
- `Handler._identify` runs first in `_dispatch`. On 7780 a request is local when `auth.is_local_ip` of the socket
  address is true (loopback, RFC 1918, link-local, fc00::/7, fe80::/10, 100.64.0.0/10 for Tailscale) and it has no
  `X-Forwarded-For` or `X-Real-IP` (a proxy in front): a header can only take trust away. Every 7781 request is remote.
  In this order: a bearer token is that device's account (a bad one is 401, never local or the cookie); a valid `t=`
  on a `/stream` address, or a recording's playlist or file, is its device's account as a viewer; a local request is user `local`, an admin, with no
  cookie check (`self.trusted`); else the `coax_session` cookie. Without any of them: 401 (API and app paths) or a 302
  to `/login.html?next=` (page loads), except `OPEN_PATHS` / `OPEN_PREFIXES` (the sign-in page, its CSS, fonts and
  brand, `/healthz`, `/logo` (a channel's logo from coax's copy: it fetches only an address coax knows as a logo, and runs ffmpeg once for the rewind mark), `/tv`, `/api/auth/*`, `/invite.html`, `/invite.js`, `/api/invite/*`, and `/client/v1` server, login, link/start, link/poll) and the Xtream Codes paths.
- `/tv/` (`_serve_page`) serves static files the owner put into `<data folder>/tv`, to anybody without a sign-in; coax ships none, and without
  the folder it is a 404. Only files that resolve inside that folder: a name that starts with a dot, `..` in any form, and a link
  that leads out are 404. The folder itself may be no link either. Static files go out in pieces, never whole in memory (`_send_static`).
- `access.require_signin_at_home` (`_home_signs_in`) drops the local step for the web UI, `/api` and `/client`, never for
  `MACHINE_PREFIXES` (`/internal`, `/stream`, `/output`, `/livetv`, `/vod`, `/hdhr`), Xtream Codes or the
  HDHomeRun root. It does nothing while there is no account, and cannot be turned on then; a
  `users.json` that cannot be read refuses instead (`Users.none_made`), and sign-ins, link starts and new accounts answer 503. *Open in VLC* plays
  `/api/watch`, so it stops working with it.
- Roles (`auth.ROLES`): viewer, recorder (a viewer plus starting, stopping and deleting recordings of protected channels), manager, admin. The fourth column of
  `ROUTES` is the least role, `open`, or `machine` (any account; an Xtream Codes login is checked by its handler).
  `_check_role` runs before the handler, for HEAD too; a route without a role is refused with 500, and
  `tests/test_roles.py` fails. An account without a stored role is an admin (it is from before roles); an unknown role
  has no access. The first account must be an admin, and the last admin (not counting the default user and blocked ones) cannot be demoted or blocked, or deleted while there are other accounts. The last account can be deleted with the tunnel off.
- Below admin, `hide_logins` / `shown_source` take the logins out of every provider and guide source (addresses keep
  their host only) and `keep_logins` / `_keep_for_admin` put the stored ones back on a save, refusing a new address, line or
  provider (coax would send the stored login there) and any delete. `hide_text_logins` does the same for the names,
  groups and logos of `/api/catalog/streams`, `/api/channels` and `/api/config` (an M3U entry without a name is named by
  its URL), with `keep_text_logins` for a save; every other JSON answer with such names goes through `Handler._named`
  (tests/test_roles.py, `NamedTests`: add a new route there). Group pickers keep a group's real name, which a save is by.
  Playlists for players (`/output`, `/livetv`, `/hdhr`, Xtream Codes) carry the real names whoever asks. `egress` is the
  admin's too, its three POST routes included: a provider request, login and all, goes through its endpoints.
- On 7781, `Handler.parse_request` replaces `client_address` with `CF-Connecting-IP` when it is a valid address,
  so Status viewers, Watch, on demand plays and the audit all see the visitor. `/internal/` is refused on 7781, and to a
  request that is not home's without a sign-in (a signed-in visitor through a proxy on coax's own host).
- Sessions survive a restart (`sessions.json`), last 30 days from last use, and end on logout, password change, role
  change, block or account delete; the last four also end its devices and the links it approved (`Handler._sign_out`; `Links.approve` asks again, under its lock, whether the approver is signed in) (`Users.login` makes the session under the users lock only if the hash is still the one checked).
  `GET /api/auth/me` re-sends the cookie, so it too lasts 30 days from the last visit. `FailLimit`: 10 failed
  sign-ins per client in 15 minutes (an IPv6 /64 is one client, every try counted before the check, a right one given back), then 429.
  Unknown names still run scrypt, and `login_failed` records a name only when it is a real account. `_cookie`
  splits the header by hand (SimpleCookie stops at another site's JSON cookie). `server.port` may not be 7781, and
  main starts no tunnel when 7781 cannot be bound.
- Audit (`audit.record`): `login`, `login_failed` (`pin` for a wrong PIN), `logout`, `device_added`, `device_revoked`,
  `link_started`, `link_approved`, `link_failed`, `invite_accepted`, `invite_failed` (a wrong or ended invite link),
  `invite_code_failed` (a wrong mailed code), `change` (every routed POST/PUT/DELETE except `AUTH_EVENTS` and DRM
  key requests, written in `_dispatch`'s `finally` with the status `send_response` saw) and `watch` (`h_watch`, after
  the first chunk, and Xtream Codes plays from outside). What coax's own apps play is not in it. Never a body, query string, cookie,
  header, link code or device code. `GET /api/audit` adds `host` for local rows.
- UI: `login.html`/`login.js` (plain fetch; `safeNext` keeps only same-site paths), `api.js` sends any non-auth
  401 to the sign-in page, the sidebar shows the user and Sign out when signed in, `can(role)` and
  `data-need` hide what the role cannot do (the server refuses it anyway), the Users page (`pages/users.js`, admin)
  manages accounts, roles, grants, profiles, PINs, app passwords, Block and each user's devices, Settings > Access
  keeps the sign-in switch, the device list and the tunnel, Logs > Audit lists the log.
- **Grants** (`app/access.py`): `channels` / `may_play` / `lineup_ids` / `role`. A manager or admin on the main
  profile, or `lineups: "all"` with nothing cut, is unfiltered; a profile's cut holds under any role and a cut only
  removes. Source-only event channels are not shared with a filtered user, and game channels go by their lineup
  (`Handler._shared`). Enforced for every signed-in list and play: the client API, `t=` media addresses, the DRM and
  recording routes (`_hidden_recording`), Xtream Codes, and the viewer web routes (`/api/watch*`, `/api/guide*`, `/livetv`; a cookie
  acts as the main profile). A filtered user below manager also gets no provider or Channels DVR rows on the Guide
  page (`_guide_keep`). Not filtered: requests at home without a sign-in, `/output`,
  HDHomeRun. Xtream Codes at home is open without a login but filtered, by the default user's grants or those of the
  app password's user. A refused play is 403. A route that lists or plays channels calls `_need_channel`, `_need_stream`,
  `_allowed` or `_shared`.
- **Invites** (`app/invites.py`, `app.invites`): `invites.json` (0600, not in backups) is keyed by the SHA-256 of the
  code, which is never stored. Row: `id` (12 hex, kept when the code is replaced), `made_by` (user id), `created`,
  `expires`, `name_hint`, `email`, `role`, `grants`. One use, 7 days, at most 50 waiting; expired rows are dropped as
  the file is read. Admin routes: `GET`, `POST /api/invites` (needs an admin account and a link address; takes whole
  grant lists only; answers `{invite, link, home_only, invites}`, the link built on the connected tunnel's address,
  else the Base URL), `DELETE /api/invites/<id>`, `POST /api/invites/<id>/email` (mail ready and the row has an
  address; `recode` stores a fresh code only after the mail server took the message, expiry unchanged). Open routes:
  `POST /api/invite/look`, `code` and `accept` (`code`, `name`, `password`, `email_code`; signs the browser in and
  answers `{next: "/welcome.html"}`). A wrong link or mail code counts with `app.fails`; a refused name or password
  is refunded and keeps the invite. So does any other failure before the account is written (`atomic_write` raises
  only when it wrote nothing). A mailed code is forgotten when its invite is used, revoked, expired or dropped with
  its maker. An invite dies when its maker is deleted, blocked or no longer an admin (the
  default user, an at-home maker, never ends one), and also when no admin account exists; both are checked again when
  the link is opened (look, code and accept). A lineup leaves grants in an order that depends on the path: deleting it
  (`h_lineup_delete`) takes it from users' grants, then invites', before the config write; the config listener
  (`_lineup_grants`, any swap that makes or removes a lineup, a restore's included) takes invites' first, then users';
  a restore that brought back `users.json` then takes ids the config lacks from users', then invites'. `GET /api/welcome` (any account) answers `{name, xtream_user, web_player}`.
- **Invite locks:** `Invites.lock`, then `Users.lock`, never the other way (`take` runs `Users.add` under the invite's
  lock and puts the invite back if the callback raises, so it must not raise once the account is written; it must not
  call back into `Invites` except `check_email_code`, which has its own
  `codes_lock`). No mail is sent while a lock is held. Mail codes are in memory only.
- **Mail:** config key `mail` (`host`, `port`, `user`, `password`, `sender`, `tested`, `verify_invites`) is admin-only:
  it is in `ADMIN_SETTINGS`, left out of a manager's config, its `password` and `tested` masked, its password redacted
  from problem reports, and from logs when it has 6 or more characters. `POST /api/mail/test` (admin) stores `tested`,
  a digest of the settings it sent with, or clears it, and leaves it alone when the settings changed meanwhile. A save
  that changes `host`, `port` or `user` without a newly typed password clears the password (`config.mail_moved`, also
  where `unmask` would restore the mask). A save that changes a setting clears `tested` and leaves `verify_invites` as
  it was (`_save_mail`), and turning the switch on needs a passed test. `mail.ready` is a passed test with the settings
  as they are. With the switch on and mail not ready no code is sent, so an invite with an address is accepted only
  with a code sent earlier that is still good. An email address is one recipient everywhere (`Users._check_email`:
  no spaces and none of `,;:<>()"`), and `mail.send` names that one address as the envelope recipient.
- **The welcome page's account:** at home without a sign-in a request is the default user, so `/api/welcome`,
  `POST`/`DELETE /client/v1/me/app-password` and `POST /client/v1/link/approve` with `own: true` act for the session
  cookie's account instead (`Handler._cookie_account`, `_as_cookie_account`; a device keeps to its token). With `own`
  and no such account the approve is a 401, never a link to the default user.
- **Users web API** (admin unless noted): `GET /api/users` answers `{users, apps, accounts}`, `accounts` being each
  user with grants, profiles, device count and last use, never a hash. `POST /api/users`; `PUT /api/users/<id>` saves
  any of `name`, `role`, `grants`, `blocked`, `password` (role, password and block sign the user out, though not the default
  user's home devices on a new role). `grants` also takes
  `cut_add`, `cut_remove`, `add_add` and `add_remove`, and a profile `cut_add` and `cut_remove` (channel ids), applied
  to what is stored; with one of them a `grants` key left out stays, without any `lineups` is required and `add` and
  `cut` left out are emptied;
  `DELETE /api/users/<id>`; `PUT .../role`; `PUT`, `DELETE .../pin` (the main profile's; a viewer for its own);
  `POST`, `DELETE .../app-password`; `POST .../profiles`, `PUT`, `DELETE .../profiles/<pid>`;
  `GET /api/devices?user=<id>` (with each device's profile name; a user for itself). A name is taken wherever an id is.
- cloudflared is in the image (Dockerfile, pinned by version and SHA-256 per architecture, `cloudflared --version`
  in the smoke run); no compose service. coax starts it itself (Settings > Access > Tunnel).
- `app/tunnel.py` `Tunnel` (`app.tunnel`, a config listener): config key `tunnel` (`mode` off/free/account,
  `api_token`, `hostname`, and Connect's `account_id`, `zone_id`, `tunnel_id`, `tunnel_token`, `dns_record_id`).
  Free runs `cloudflared tunnel --no-autoupdate --url http://127.0.0.1:7781` and reads the trycloudflare.com address
  from its output; account runs `tunnel --no-autoupdate run` with `TUNNEL_TOKEN` in the child's env only. Own process
  group, killed by PID (whole group) before any restart or mode change, backoff 5 s doubling to 60 s, `HOME` a temp
  dir. `GET`/`PUT /api/tunnel` (refuses on while no account exists; a new hostname clears Connect's fields);
  `PUT /api/config` drops `tunnel`. `api_token` and `tunnel_token` are masked in GET and redacted from logs.
- `app/cloudflare.py` (account mode, stdlib HTTP, `API` overridable for tests): `test(token, hostname)` only reads
  (zone by longest suffix, token verify, tunnel and DNS read access, a record in the way); `connect(token, hostname,
  saved)` reuses the saved tunnel, else one named `coax-<hostname>` (dashes doubled, dots as dashes), else creates
  it; sets ingress hostname -> `http://127.0.0.1:7781` plus `http_status:404`; adds a proxied CNAME to `<id>.cfargotunnel.com` (`dns`: created,
  exists, updated when coax's own record (`dns_record_id`) still names a replaced tunnel, conflict when another
  record is there (never changed), manual when DNS cannot be edited or the domain cannot be seen, with the record).
  `ConfigStore.replace` (restore) keeps the stored `tunnel`.
  `POST /api/tunnel/test` (the mask means the saved token) and `POST /api/tunnel/connect` (saves mode account).

## https at home (app/homehttps.py, app/acme.py, server.HTTPS_PORT)

- A third listener on the same `App`: `HTTPS_PORT` 7782 over TLS, there only while a certificate counts. It is
  `make_server(..., tls=context)` with `tunnel=False`, so `Handler._identify` judges a request as on 7780, never as on 7781.
  `server.port` may not be 7782. The port is fixed and published as it is (as 65001): the card's address and its
  check need it, and coax cannot see a remapped one.
- The handshake runs in the connection's own thread with a timeout, so a slow client blocks nobody. `TLSConnection` turns
  TLS's end-of-connection errors into `BrokenPipeError`, which every stream path already handles, and answers
  `closed_by_peer` for `_client_gone` (TLS has no `MSG_PEEK`), under a lock with `send`, as other threads ask it (share.py).
  `shutdown_request` says goodbye in TLS: strict clients take an answer without a length for cut off otherwise. The session cookie gets `Secure` there.
- `_xc_base` on that port is `https://<name>:<port asked>`, else 7782: a page at https may not load `http`. The name comes
  from the config, never from the Host header. The Base URL is not touched.
- `HomeHTTPS` (`app.home_https`, a config listener) is one thread: serve the saved certificate, then DNS record,
  certificate, port, every 12 h. Renewal at two thirds of the certificate's own life (`use_tls` with a new context:
  new connections only, streams go on). A failure waits 1 h doubling to 12 h, kept in `retry.json` over restarts, because Let's
  Encrypt limits failed checks; a config change or `PUT /api/home-https` tries at once.
- Config key `home_https`: `hostname` ("" is off) and the record coax made (`zone_id`, `record_id`, `record_name`,
  `record_address`). It uses `tunnel.api_token`, whatever the tunnel's mode. `PUT /api/config` drops it and a restore keeps the
  stored one. Files in `/data/https` (0600, in no backup): `account.pem`, `<name>.pem` (chain and key in one, so they always
  match), `retry.json`. They stay when it is switched off, so on and off again asks for no new certificate.
- The address is the Base URL's host, resolved, and must be private IPv4 (`lan_address`): a container cannot see the LAN address.
- `cloudflare.point_home` and `forget_home` change or delete a record only when its id is the saved one and its content is what
  coax last wrote (an id lost on the way is found again by the record's comment, `RECORD_NOTE`). Any other A, AAAA or CNAME there is an error; one that is already right is used, never owned.
  `txt_record` adds its own TXT, or takes over one a cut-off try left (same value), and deletes it by id. An old record the token
  may not delete is given up with a `note` on the card, so it cannot block the new name.
- `app/acme.py` is ACME (RFC 8555) for one name by dns-01, ES256, on `requests` and `cryptography`. `DIRECTORY` is Let's
  Encrypt's production server; use its staging server or [Pebble](https://github.com/letsencrypt/pebble) for tests.
  `tests/test_home_https.py` has a small fake one.

## Client API (/client/v1: app/clientapi.py, app/drmrelay.py, auth.Devices, auth.Links)

- `docs/client-api/openapi.yaml` is the contract and `tests/fixtures/clientapi` its recorded answers: change both with a
  route. Only add fields. The Kodi add-on (repo coax-pvr) uses it too; `app/pvr.py` makes its lineups, channels and
  EPG. Every error below `/client/` is JSON, a 401 included;
  the DRM routes answer a redirect or raw bytes.
- A device token comes from `login` (cap: the account's role, on the main profile), a link (cap: the role picked at the approval, up to the
  approver's own) or, at home without a sign-in, `profiles/select` (cap: the default
  user's role, `_home_cap`). New direct home tokens carry `home` and follow explicit admin role edits.
  Linked TVs and older unmarked devices keep their stored ceilings. devices.json and sessions.json hold user ids,
  and a device the id of its open profile (None: the owner one; a device whose profile was deleted is 401). A blocked user's token is 401, its cookie
  signed out. Blocking or deleting a user removes its devices, so its `t=` then counts as none (at home the stream
  plays as for any machine); `_media_device`'s 403 is only the fallback for a device that survived. Its rights are the lowest of the
  account's role, the profile's ceiling and the cap (`access.role`; a profile other than the main one is at most a recorder,
  `auth.profile_role`), on every request. While the PIN its profile was opened with is still that profile's, the cap
  alone is lifted (up to `top` when set); the account's role and the profile's ceiling still hold
  (`Devices.set_profile`'s `pin`, `Handler._device_role`). A linked TV opens the approver's profile (the default user's main one at home without a sign-in,
  whatever the body names). A TV linked by a device a PIN lifted gets that device's
  cap and PIN mark, and the picked role as its `top` while the PIN holds. It ends with a logout, a revoke or `_sign_out` of its account or of the
  one that signed it in (`linked_by`, which a TV takes from the device that approved it; none on devices stored before
  it was kept); one unused for 180 days is refused (`Devices.lookup`) and dropped at the next start. A user has at most `DEVICE_MAX` (50): the next one
  ends the one used longest ago (`Devices.create`).
- A PIN is 4 to 8 digits, at least `auth.LONG_PIN` for a manager or an admin: checked when it is set and when the role is raised
  (`pin_digits` in users.json; one of unknown length counts as short).
- Profiles in `/client/v1` belong to the signed-in user: `GET /client/v1/profiles` lists its own (`id`, `name`, `role`,
  `pin`, `owner`), the default user's at home without a token; `profiles/select` takes `id` or `name` (another
  user's is 404). Every user has a main (`owner`) profile. Only from it, and by a request that may change the account,
  do `POST`, `PUT`, `DELETE /client/v1/profiles[/<id>]` change profiles (`POST` takes `name`; `PUT` takes `name`, `pin`,
  `role` ceiling and `cut`, or `cut_add` and `cut_remove`); the
  main one takes no ceiling and cannot be deleted. Deleting a profile revokes its devices. A profile with a PIN
  always needs it. `/me` has `user_id`, `profile` and `profile_id`; the select answer has `profile` and
  `profile_id`. A device may change the account's PIN and devices (`_need_full_account`) only on the main profile
  at the account's full role, and then only if it is an admin's, was signed in by that account, or holds the PIN
  lift. Refusals are 403, since 401 means the token is gone.
- The default user (`Users.default`, `default: true`, named "default", no password, never blocked or deleted) is who
  a tokenless home request picks profiles as, gets the TVs linked at home without a sign-in, and is any Xtream Codes
  login at home that is no app password. Its role is the cap of a device made that way (`_home_cap`). A tokenless
  request otherwise keeps admin at home and is not filtered.
- An account changes its own email (`PUT /client/v1/me`, contact only) and password (`PUT /client/v1/me/password`) under the
  same rule, and never at home without a sign-in (`_need_profile`); `/me` has `email` only where it may, which is how an app knows
  to offer both. A new password keeps the caller signed in and signs every other session and device out, before it is saved
  and again after. A wrong current one is 403 and counts with the failed sign-ins (`app.fails`).
- Links (`auth.Links`) are in memory, 10 minutes, single use, 3 waiting per address and 200 in all; the user code is typed at `/link.html`
  (or filled in from `?code=`, which the sign-in redirect keeps; its QR code holds that address only; unsigned at home it
  preselects no role and asks for the default user's PIN when its main profile has one; no page of coax can be framed, `_serve_static`), the
  device code collects the token. A wrong user code counts with the failed sign-ins (`app.fails`), PINs
  (`app.pin_fails`, by address, by the account a device came from and by profile id) and link starts (`app.link_starts`) have limits of their own.
- `pvr.stream_descs` makes a channel's `streams`, in the order of the channel's streams, the main one first: coax's
  clear stream (`hls` when `hub.channel_hls_direct`, else `ts`) at the place of the first one coax can play, FairPlay and
  Widevine each at the place of the first FastChannels stream that has it, before the clear one of the same (bridged)
  stream (only what `drmrelay.addresses` accepts, so the
  relay answers every address named). The address does not name the stream, so `Relay.source` keeps the one a play started
  with (in memory, 24 hours after its last question): keys of another stream fit nothing. An encrypted
  channel nothing can play has `[]`. The channel list never names the source's addresses or headers; `/client/v1`
  uses the tunnel's address when asked through it.
- `t=` (`clientapi.mint`): `/stream/<uuid>.m3u8?t=1` with a device token answers playlists whose variant, init and segment
  addresses carry a token signed with server.json's key: one channel, viewer, 6 hours, while the device exists.
  One in use when it ends goes on until it is unused for `MEDIA_GAP` (`MediaUses`, in memory).
  `hub._REDACT` masks it. One that is not valid counts as none. `/client/v1/channels/<uid>/media-token` gives the same
  token before a play, for HLS and MPEG-TS (Kodi: a header would also go to the source's own audio addresses).
  Those addresses can have the provider's login in them and be out of reach away from home, so `h_stream_master` names
  them only for a machine at home without a sign-in (Channels DVR). Everyone else, an admin too, gets
  `/stream/<uuid>/media/<name>` (`renditions.py`): coax reads the track's playlist, segments and keys over the provider's
  route when the player asks, with every address in them renamed. A name is keyed with server.json's key, the same after
  a restart, good for its channel only, and forgotten 15 minutes after its last use (a playlist's, after the last use of its stream; a protected play's playlists after 4 hours, so a paused play resumes). Only the tags in `TAGS` are passed on,
  the content type goes by the name's ending, never by the source's, and a provider on the internet cannot name an address
  at home (`_checked`, at each redirect, on the address as requests asks for it): coax is open there. A source is at home only when all its addresses are. Over a proxy a name is
  not looked up, so only an address in numbers is caught. A name keeps the provider it came from, so a reorder does not
  change its route. The served video is behind the source by the reserve (`store_behind`, "behind" in the engine's state),
  and a track's playlist is held back as far (`Names._hold_back`): at the source's newest the sound started 36 s ahead of
  the picture. A track is read beside the engine's own connection and not counted on the line, as when players read it themselves, and has no reserve of its own: when the source stops, the picture goes on and the sound does not. Channels DVR reads the source's own track, not held back. The tracks are the main stream's, also after a failover.
- With a usable WARP endpoint (`egress.warp_socks`) a DRM entry, FairPlay or Widevine, HLS or DASH, has a twin, at home too (Tailscale
  counts as home, and an app keeps the list it read there), after the direct one, or before it for a viewer known to be in another country
  than the endpoint (`_abroad`: `CF-IPCountry` on the tunnel, else `viewers.describe`, which knows an address only after its first list), `/<system>/warp/manifest`: `drmrelay.warp_playlist` renames every web address in the source's playlists
  (`renditions.Names`, under `drm/<uid>`) and coax reads them through WARP, never another way. Its playlists
  are sent gzipped to a player that takes it (ESPN lists 4 hours of video). Key lines (`skd://`, Widevine's `data:`) stay as the source sent them; certificate
  and license are the direct entry's. FastChannels stays direct everywhere else (`egress.direct_only`).
  Each DASH play gets fresh names and a separate cookie jar. Names stay stable across refreshes of that play.
  The latest manifest and its files stay available while the play is active. Older files expire after 15 minutes idle.
  A DASH manifest is coax's own copy (`drmrelay.warp_mpd`, served at a `.mpd` name): every address in it is coax's, resolved, beside the manifest's own like a playlist's
  (a device can reach coax at another address than the Base URL) and with the `t=`
  (a file beside another loses that one's query), and only a local timing or single-file `BaseURL` remains.
  A template (`$Number$`, `$Time$`) names files coax cannot list, so the source's address up to its first `$` is named once
  (`<name>.dir`) and the player's rest is read under it (`DRM_WARP_UNDER`, `drmrelay.under`: nothing with `..`, and
  `_checked` at each redirect as for any name). A template over a `BaseURL` is written out again below it; a
  still-inherited `SegmentList` or `SegmentBase` address over one, and `xlink:href`, are refused. `ContentProtection` is the source's to
  the letter, namespace prefixes included (players look for `cenc:pssh` by that name). An HTTP `UTCTiming` becomes a `direct` one (ExoPlayer takes a clock's address as it is, so one beside the manifest would not do) with the source's time: coax asks an `http-xsdate` or `http-iso` clock through WARP once in 10 minutes (`Relay.ahead`, `CLOCK_KEPT`) and sends its own time plus the difference, its own time for `http-head` or a missing address. A failed read keeps the last offset or zero and retries after a minute (`CLOCK_FAILED`); `Location` is taken out and followed by coax (`Names.move`: the player's `.mpd` name stands for it from then on); `PatchLocation`, `ContentSteering` and `Metrics` are dropped. A quality limit leaves out the
  pictures above it. A manifest FastChannels serves itself (`manifest_own`) is asked from FastChannels directly each
  time; it is served only when all it names is complete and at the source (`_stands_alone`), so its segments go through WARP.
- A live stream whose playlist says to start in the past (`EXT-X-START` with a positive offset; Sling's RedZone and NFL
  Network, up to 155 minutes back, Dec 27, 2026) is not redirected to: AVPlayer obeys and the viewer is not live. The
  direct manifest is then coax's `/fairplay/live/<name>` (`drmrelay.starts_early`): playlists only, read the provider's
  usual way, without the tag (the WARP ones lose it too), segments named at the source. A master `EXT-X-START` does not
  override the media playlist's in AVPlayer (tried on a Mac). A source that sets a cookie on the probe stays redirected.
  Each such play marks its source (the `xmltv_id` before the first ".") in the FastChannels state (`rewind`), and every
  FairPlay entry of that source, direct and WARP, then says `drm.rewind`. So does a direct play whose live playlist
  holds 10 minutes or more (`drmrelay.KEEPS`; ESPN keeps 4 hours and starts at live). Learned only there: no probe of its own.
- The DRM relay asks only the provider's own server, for a channel some lineup lists, and follows no redirect; a license
  request carries the stored `license_headers` (else `custom_headers`), which no app is told; the
  manifest is a 302 to a public address, never a private one (with `as=json` the address in a 200). A DASH manifest FastChannels serves itself (NBC, CNN, HLN) is
  passed on at `manifest.mpd` (its `t=` is minted for `drm/<uid>`), only when every address in it is complete, public and
  not FastChannels' (`drmrelay._stands_alone`). An HLS one (`manifest_own`, found when the channel is resolved) is not
  relayed, so its DRM streams are not named either. Errors name the step and the status, never the answer.
  FastChannels' preview with `fairplay=1` puts FairPlay's manifest and license in the place of Widevine's, so a source with
  FairPlay is asked again without it (`fastchannels._widevine_beside`, in a sync, never in a tune, once in 7 days, or a day when it had none) and the
  Widevine stream is kept under `widevine` in its entry: both are named, FairPlay first, unless FastChannels serves that
  manifest itself as HLS (`manifest_own`; by its code Amazon's and Hulu's Widevine). This does not wait for FairPlay's own
  manifest check: FastChannels names FairPlay for a whole source, and answers 503 for a channel that has none.
  No engine and no line: `Relay.plays` keeps a Status row for 2 minutes after the last manifest or key, for an app that
  reports nothing: a report takes that row away (`Relay.reported`), keeps the play counted toward its source's limit
  (`Relay.held`) and gives the place back when it says the play is over.
- `POST /client/v1/playing` (`app/playing.py`, `server.h_client_playing`): an app's report of its play every `playing.EVERY`
  seconds (`capabilities.playing`) and at each change, in CMCD version 2 names. In memory only, gone 90 seconds after the last
  one (`PLAY_FOR`); an ended play stays unlisted that long, so a late report does not bring it back. A wrong figure is dropped,
  never the report. `playing.join` puts the play of a clear channel on the viewer its device opened, else on one at its address
  (`clients[].app`), or adds a viewer to the channel's session (HLS players share one); protected ones and recordings are rows of `drm_plays`. The program
  is read from the guide after the answer went out, once per program. Reports are no change in the audit and never move a stream.
- `POST /client/v1/ads` (`app/adbreaks.py`, `server.h_client_ads`): the ads in what an app plays, on the player's clock, asked
  every `adbreaks.EVERY` seconds. Clear streams share a bounded timeline in `Share.ads`. MPEG-TS uses the outgoing
  picture timestamps. A repeated or earlier keyframe starts a new clock. Other pictures may reorder by up to
  one second. Keep up to four earlier clocks for 60 seconds for buffered MPEG-TS viewers.
  A finite HLS segment keeps every run. A jump longer than the segment or ten seconds starts another run. The newest matching clock wins.
  Direct and cut HLS use program dates only when requested with `ads=1`, signed or unsigned
  to align each player's clock. A channel with audio tracks of its own gets `ads=marks` instead: no dates, the marks are still read.
  A player that knows the video's timestamps on HLS asks for `ads=marks` itself and sends `pts` (`Clear._near`). Cut HLS keeps its timeline in `Cut.ads`.
  Direct HLS keeps the previous timeline for 60 seconds in `Hub._hls_ads`. Only the same instance with the
  same engine `store_id` can reuse it. The engine keeps that id when it adopts a nonempty window. Across gaps,
  estimate up to 240 missing segments at the window's average duration. Keep published dates if a late window
  does not fit. The newest device request selects between direct and cut HLS.
  Separate HLS clocks at the published discontinuity, after the reserve drains. Cut segments keep the stream
  they began on. Timestamp queries use only the run containing that position. Date queries retain earlier marks.
  The video of a protected channel never passes through coax, but its playlist is plain text:
  `h_client_drm_manifest` tells `Ads.sent` which address the player got, and coax reads the same one (the master once, then its first
  version) at most every `EVERY - 1` seconds per viewer, none for a clear stream. `admarks.Marks` reads the tags, `of_hls` makes times of day of them, and the app's `date` puts them on its
  own clock. Beside that `Talk` is `captions.Quiet` for lines a player read. Nothing is kept, except the captions while an admin collects them.
- `POST /client/v1/captions` (`app/captionlog.py`, `server.h_client_captions`): what an app reads of a channel's captions,
  shown or not, every `captionlog.EVERY` seconds. For building the search for ads: nothing reads them back yet. Only while
  an admin has `access.collect_captions` on (Settings > Access > Collect captions, off by default; `capabilities.captions`). One JSONL file a day (UTC) in `captions` in the data folder, with the
  channel, the time and the text, never a user, device or address; 10 MB a day, 14 days, older ones dropped by the daily cleanup (`app/cleanup.py`).
- The log has one line for each step of a protected play (`_drm_step`: manifest, certificate, license), with the channel,
  or the id of the recording, the viewer's address and app (`_log_viewer`: the name and kind the device signed in with, else
  its User-Agent), and why one failed. A report leaves out the device's name. A name goes in without a URL or a login
  (`_log_name`; "unnamed channel" when nothing is left). A request turned down before its stream is looked for has no line
  (no such channel or recording, a key system the recording lacks, a broken request). What a player asks for every few seconds
  (a DASH `manifest update`, a playlist or segment of the `stream` through WARP) is logged only when it fails, the same
  failure at most once a minute (`Relay.is_news`).

- Favorites and notifications belong to a profile (`Handler._me`). At home without a sign-in that is the main profile
  of the browser's session account, else of the default user; the role stays the request's. Both routes are viewer
  and up.
- `GET`/`POST /client/v1/favorites`: channel uids on the profile in users.json, at most `auth.MAX_IDS`. `POST`
  takes `add` and `remove`, never a whole list, and skips an added uid that is no config channel (game channels
  included). A star is no change for the audit log. `capabilities.favorites`. Of a damaged list only the strings of
  digits are read, and a change repairs it.
- `/client/v1/notifications` (list, `read`, `clear`, `<id>/dismiss`, and `<id>/undo` for managers): managers' notes
  need the manager role, a profile's note its profile (and is hidden from a filtered request while the channel is cut
  from it, as `_hidden_recording` does). `title`, `text` and `actions` are made per request (`clientapi.notification`;
  `actions` are not stored): `undo`, and `channel` only for a profile that may play it. A message's text is not passed
  through `_named`. Marks are not in the audit log, the web bell's (`/api/notifications`) included. `capabilities.notifications` is the seconds between asks
  (`NOTES_EVERY`).
- `POST /api/notifications` (admin) sends a message: at most `MESSAGE_MAX` 280 characters, optionally a channel a
  switched-on lineup lists, no game channel. A text with nothing visible (only Unicode C and Z) is refused. The audit log has the channel, not the text. `DELETE
  /api/notifications/<id>` removes a message for everyone.
- `Recorders.ended` (`App._recording_ended`) notes how a recording ended to each profile that started it
  (`profiles` in recording.json, a joining start adds its own; without any, the owner's main one): `recording_stopped`, which pops up, when it stopped with a
  reason or saved under 90% of its time, else `recording_done`. One stopped by hand says nothing.

### Recordings of protected channels (app/recordings/)

- Start (`POST /client/v1/recordings`, `server.h_client_recordings_start`): the channel's streams from FastChannels
  (`pvr.drm_sources`; the main stream must be one of them), an end at most 12 hours ahead (`RECORD_AHEAD`); without `end`, the end
  of the program on now plus `recorder.pad.post`, capped there, and 400 when the guide has none. The program's EPG row is
  kept in `recording.json` (`program`), and `duration` (the longest video track's row durations) is added when it ends. A disk already under `store.FLOOR` (5 GB free) is
  refused before the source is asked. `recorder.source_copy` says what a stream can be a copy for (`hls.COPIES`). It asks
  the relay for the FairPlay play address and reads every track's playlist (each quality
  level, and each audio track with a playlist of its own): `shared` when the entry has a Widevine license
  address too and every protected segment has both a FairPlay and a Widevine key on fMP4. Else `widevine` when the entry's
  Widevine stream is a DASH one that can be read (`_apart`, `_dash_copy`), not for Apple devices. One that does not answer, or that FastChannels was not asked about yet (no `widevine` in the entry; `{}` is none), is refused, not recorded for Apple devices. Else `fairplay` when
  every protected segment has a FairPlay key (MPEG-TS SAMPLE-AES included; saved as `.ts`, packed audio as `.aac`, Apple devices only).
  Streams whose stored fields allow `shared` are tried first, then those with a DASH Widevine stream, then FairPlay alone
  (`recorder.reach`), until one has a copy, answers and has room (`TRY_NEXT`); the answer is `copy` in
  `recording.json`, and every recording on one reader has the same. A quality level needs at least one protected segment, and a playlist that lists nothing yet
  is no copy. Else 409 with the reason. A stream that is being
  recorded is not asked for again, whoever starts: the same program (the same channel, on any service, and equal `program.start` or both without one) is the
  recording there is, with the later of the two ends and its owner (200, not 201), and another program or channel is a new recording
  on the running reader. Only a new reader asks `claim` (`Hub.claim`) for a place on the source, or is refused with
  `SOURCE_FULL`; `resume_all` asks nothing. Two starts at once for one stream or one channel wait for each other.
  `Recorders.active()` has one entry for each stream read or being started.
- One reader per recorded stream (`Recorders._running`, by provider and stream id) feeds every recording of it
  (`_Reader.members`). Each recording has its own folder, rows and `recording.json`: a segment is fetched once, written for the
  first and hard-linked into the others (`Store.link`, a copy where the disk has no hard links). One that joins gets the reader's track
  list and target durations when it is made, the init segments, and on every track the segments that end after it joined. Each ends at its own `end`,
  a stop or a delete (one that ends before the others, while a missing segment holds up a track, takes what is listed from
  before its end right then, as it would alone, `_tail`: it does not wait, and while others go on it stops reading `AHEAD` in); the reader ends with its last one. A full disk or a playlist that cannot be read ends them all. A
  segment whose key lines differ from the recording's last one on that track sets `rotating`. Lock order:
  `Recorders._lock`, the reader's lock, the store's.
- The reader's thread (`_Reader.poll_once`, every 4 s) reads each track's playlist and saves new segments and init
  segments with their key lines, four tracks at a time (`WORKERS`; one request at a time fell behind a real source), starting with the newest 3 and going on by media sequence number. A missing segment
  and a window that moved past what is saved become a discontinuity. So does a protected segment that arrives later
  without the keys its copy needs (`hls.plays`): it is not fetched and its key lines are not written; clear segments
  are saved. It asks FastChannels for fresh addresses when a playlist fails or nothing is new for 60 s. A recording ends at
  its `end` (`done`), on a stop (`POST <id>/stop`: `done`, `end` moved to now but never later, files kept; one that is over
  is answered unchanged), on a delete, or `stopped` with a reason (the disk under `store.FLOOR`, 5 GB free; a playlist that
  cannot be read). `main.resume_recordings` goes on after a restart.
- A row's `at` is when its segment starts by the source's clock (`EXT-X-PROGRAM-DATE-TIME` of a playlist, counted on from
  its first one; the timeline of a manifest). Every playlist of a recording gives that of its first segment, and players line
  sound up with picture by it, since tracks can start a segment apart. When one track has none at the start, none is kept (`_Reader.timed`).
  At a discontinuity a player goes by the lengths before it, so those follow `at` too (`hls._lengths`): within `HOLE` a
  segment is as long as the time to the next one; of more than that, what another track has is an `EXT-X-GAP` and what none
  has is left out. Nothing listed may change while recording, so the newest segment is left out, and what follows a hole is
  until the other tracks are past it (or for `SETTLED` seconds of segments).
- A `widevine` copy is read by `app/recordings/dash.py`, which gives a manifest as the tracks and segments `hls` gives of
  a playlist, so saving and playing are the same code; what a player gets is HLS with `SAMPLE-AES-CTR` (`cenc`) or `SAMPLE-AES` (`cbcs`) key lines made from
  the manifest's Widevine data, or the init segment's when it has none (`with_pssh`). One manifest a poll serves
  all tracks; one FastChannels serves itself is asked of it each time. Tracks are those of the newest protected period, one
  codec for sound (AAC first); in any other period (an ad break) each takes the nearest level (`_same`), and every
  period change is a discontinuity. DASH counts segments anew per period, so coax numbers them by when they start
  (`first_number`); a row keeps that time (`at`), so a restart goes on at the next segment, and when the source's own clock was 0
  (`zero`), so a new period after one is still a discontinuity. An older manifest from a cache changes no numbers for `BEHIND_FOR`. A manifest that
  is no manifest, lists nothing or nothing protected (an ad break) is no answer at a start. Refused: `SegmentList`,
  `SegmentBase`, open-ended timelines, encryption other than `cenc` and `cbcs`.
- The folder is `recorder.root` (default `/recordings`, the compose mount `RECORDINGS_FOLDER`; no UI sets it). Not a
  writable folder: recording is off (`capabilities.recordings` false) and the routes answer 503 or 409.
  `recorder.pad.post` is the pad after a program. `recorder.keep_days` and `max_gb` (Settings > General >
  Recordings, admin only, 0 for no limit) delete the oldest finished recordings (`Store.prune`: by age, then by size,
  a file two recordings share counted once), after each recording (a background `Recorders.prune` worker) and in the daily cleanup.
  Old settings and backups without `recorder.retention_version` start with both limits off.
  A discard removes the requested recording before pruning. A folder whose ID differs from its metadata is skipped.
  Daily cleanup uses the same recording worker as a completed recording. A .played marker renewed at most once
  per minute preserves playback protection across restarts. Each playback request protects the recording from automatic
  deletion for another four hours, also renewed when a player saves its position. If a new recording is immediately pruned, its owners get a removal notice.
  There is no `enabled` (the folder decides) and no pad before (a recording starts when asked for); an old config
  keeps those keys unread. Not in backups.
- Playback: `GET <id>/play` names, per playable key system (FairPlay first), the master, certificate and license
  addresses with the position and length; then `<system>/master.m3u8`, track playlists and files. `hls.media` lists only that system's key lines and
  has `#EXT-X-ENDLIST` once the recording is over. With a device token the addresses carry a `t=` of the recording's
  own kind (`clientapi.RECORDING`), good for the recording's length plus 6 hours; the master takes it too, and writes
  the one it was asked with, so a `t=` never renews itself. It does not reach `play`, the certificate or the license.
  The resume position is stored per user.
  The master leaves out a quality level with nothing saved, and a track playlist's target duration is the source's as
  first read (`Store.set_target`), so it does not change under a player.
- License and certificate (`<system>/license`, `fairplay/certificate`) go through the relay with the FastChannels entry
  of the recorded provider and stream id, listed or not. Gone from FastChannels is 410, and the message says so; a
  provider that is switched off gets the same answer. A 4xx from the license relay is noted; two refusals (from two
  users, or more than `ONE_PLAY`, 120 s, apart) make `unlicensed_since`, and a later license clears it.
- Owner: the user's id, the default user's for a request at home with no sign-in and no token. Recordings are household-wide:
  viewer and up lists and plays all of them (`_hidden_recording`: a channel cut from the open profile stays hidden, and an
  account's limits hide other users' recordings of channels it may not play, 404), starting, stopping and deleting need
  recorder, a stop or a delete is for the owner or an admin, and a manager or above also gets the owner's name.

## Web UI (app/web)

No framework, no build. `app.js` routes `#/<page>` and lazy-imports `pages/*.js`; each page exports
`mount(el)` and `unmount()`. `api.js` holds every route. Patterns to keep:
- `autosave.js`: the one autosave for unsaved work kept on the server (`newDraft`, `keepOnServer`): skip when the
  server has this copy, one request in flight with a queued resend, retry every 5 s with one warning, a 409 goes to
  the page to take the server copy. The Channels page (suggestions) and the On demand page (adds and removes) both
  use it; never copy it into a page.
- `selection.js`: the one row-selection behavior for every list (Channels table and catalog, On demand panes):
  a click on a row (not a control: `isRowClick`) or its checkbox toggles it, Shift-click a range from the last
  row clicked by key (`rangeKeys`), Space/Enter on a focused row. `keyToggle` (Space/Enter, Shift kept), `refocus`, `setPageBox`
  (partial state), `SELECT_ALL_LABEL`; a click that ends a drag (to copy text) is not a row click. Never copy it into
  a page. Exception: on the Channels table a plain row click opens the side panel; its checkbox toggles and
  Shift-click ranges by row key through `lineupview.rangeIds`, so a channel's row in another lineup never
  stretches the range.
- On demand page (`pages/ondemand.js`): the Catalog (wider) holds the Groups list (Add all switches with confirms
  that give title counts) on its left; Catalog and Content
  panes paged by the server (100 a page), selection Maps per pane keyed `provider|key` (Shift ranges skip locked
  Add all rows), the sticky draft bar (`#odDraft`), status line polled every 15 s (lists reload when the In
  Channels count moves). Panes are CSS containers: narrow panes wrap rows (470 px) and drop First/Last (380 px).
  Destinations: `S.pending` (Channels DVR) and `S.plexPending`, sent together (`draftText`); the Channels and
  Plex boxes in both pane footers (`S.dests`, `localStorage` `coax.ondemand.dests`; first default Plex when
  `plex.enabled`, else Channels) decide where Add and Remove act; Undo clears both. A row is locked only when Add
  all carries it to both. Each group has two Add all switches (`data-dest`); the Plex confirm gives counts, no time
  estimate. A Channels Add all or selection of `LARGE` (5,000) titles or more shows the slows-down-badly warning.
- Guide page (`pages/guide.js`): grid and Airings from the same filters, 50 at a time while scrolling. An answer to an older
  request is dropped (`turns`), and a failed request keeps the old list, marked. At 900 px or less (`S.narrow`) the grid is a now
  and next list and the page scrolls instead of the box. Times are in coax's zone, never the browser's. After an action only
  the stream's own row is drawn again, wherever it shows (`updateRow`), and no list is asked for; a list asked for before
  the action is asked for again when it comes (`S.acted`). The grid is one Tab stop with
  arrow keys. Search and filters stay while the browser page is open (`kept`).
- Settings page Plex card: `plex.enabled`, `identity_url` (required when on), `identity_dir`, `port` (not coax's
  own), and a status line from `GET /api/plex/status` (`running`, `cert_ok`, `claimed`, `sections_ok`, `message`;
  a 404 reads "not available in this build").
- Channels page state `S`. Unsaved Auto-match suggestions (`S.pending`, checks included) are a holding area
  kept on the server: `GET/PUT /api/suggestions` (`/data/suggestions.json`, a `rev` counter, 409 on a stale
  rev, after which the page takes the server copy). `saveDraft()` runs from `renderFrame`/`refreshPendingBar`
  with one request in flight. The server never applies them; only Save does, with `/api/channels/apply` using
  `add_streams` (append to the server's current list, never a stale full list), and Save removes only what it
  applied. A finished job is applied once (`job_id` in the suggestions file); the last finished job is kept in
  `/data/automatch.json` across restarts. There is no autosave that applies anything (checks are a
  holding pattern, not approval); `autosave_minutes` in old configs is ignored.
- Channels page lineup view (`pages/lineupview.js`: `tabRows`, `tabCounts`, `tabChannels`, `tabWith`,
  `rangeIds`, `numberClashes`, `pillsHtml`, `rowBadge`, `liveBackups` (distinct playable feeds after
  the first, shared by the badge, the *No backups* filter and the counter); pure, no DOM): tabs *In Channels DVR* (default),
  *Event sources*, *Off / not sent*, *Other tuners*; a channel in two lineups is two rows (`data-key`
  `lineup:coax-id`, `data-id` stays the channel id) counted once by `tabChannels` and bulk actions.
  `S.view` (`undefined` until read, `null` when the read failed), `S.tab`, and default sort `dvr` live in
  `channels.js`; `loadView()` reads `GET /api/lineupview` apart from `reload()` and runs after reloads,
  after add, delete, enable, number, stream, lineup, edit and guide saves, channel reorders and the
  header Sync, with two 6 s rechecks after each read settles, continuing (capped at depth 10) while
  push-resolvable differences remain. After the rechecks it follows on a 300 s timer (the syncer's
  tick), paused while the tab is hidden and refreshing the moment the tab is shown again; an unchecked
  read (the DVR read failed) never replaces a checked view, arming one 6 s recheck instead. A follow
  that finds channels added, deleted, enabled-state-changed or renamed elsewhere refreshes the channel
  list through a quiet `reload()`, once per mismatch set, and refreshes the channel records themselves
  (stream order, playability) after applying its view. `GET /api/lineupview`
  (`h_lineup_view`): builds with `lineupview.build` from `output.numbered` (game channels included; a lineup
  whose DVR source ignores playlist numbers shows the DVR-assigned number, its `dvr.start_number` plus the
  channel's place in its own part source, and no number diff),
  `not_sent` in event, off, providers_off, no_lineup, lineups_off, tv_only order. `tv_only_by_lineup` maps
  each enabled lineup with TV exclusions to its excluded channel ids, including channels sent elsewhere.
  A numbering failure still gives those exclusions when `output.listed_channels` succeeds.
  `matches` comes only from picked groups on enabled providers the channel has no stream from
  (only a catalog that gives station
  ids can match: FastChannels today; the xtream, m3u and hdhomerun catalogs carry `tvg_id`, not a Gracenote
  station id; streams FastChannels marks unplayable and event-group streams never match); reads
  `channels_dvr.devices` only when the DVR output is on and keeps the answer 30 s in
  `App.dvr_devices` (a failed read for 3 s, half the page's 6 s recheck, so concurrent requests share
  it instead of queueing fresh reads under the lock; a malformed `/devices` answer is an error, never an empty source; the sync drops the
  cached answer whenever any part of a push lands (including a partial split push and a failed Add that
  may have written, via `Syncer(on_pushed=…)` to `App.drop_dvr_devices`, generation-guarded
  so an in-flight read cannot re-cache a pre-push answer; the cached entry carries the generation it was
  read at and only counts while that generation is current, which closes the check-then-store race against
  the lock-free drop). A split lineup
  (`channels_dvr._parts`) is one lineup: each channel is compared with the
  DVR device of its part (an HLS channel with `M3U-coax<id>hls`, a game or TS channel with the TS source),
  `added` needs every part, and a stale part source of a switched-off lineup is an extra of that lineup
  (the build's `owners` map: only DeviceIDs coax produces for a configured lineup are claimed, so a deleted
  lineup's source or a user's own `coaxbackup` source reads as another tuner). The header counts a
  switched-off lineup's extras as differences with a line naming it, but offers it no Sync. A failed read leaves the Coax order list (sort falls
  back to manual, the DVR number option goes). Rows redraw through `paintRows`, which keeps a typed number,
  focus and caret and holds the redraw during a row drag. Row click opens `sidePanel` (streams saved at once, a reorder never a switch; Guide, edit,
  lineups and Add backup reuse the existing dialogs); **+ Add channels** is the catalog as a modal `cat-panel` over
  the list (the page behind it inert while it is open). `POST /api/channels/stream-orders` (`h_channels_stream_orders`, `api.streamOrders`): saves
  reviewed orders in one update, refuses a channel whose current refs (flags included) differ from `was`
  as stale (the rest apply), requires every current stream exactly once (a duplicated key is stale too),
  keeps the stored ref so `disabled` survives (a stored duplicate pair expands to every copy, enabled
  first and disabled copies kept behind it: a reorder never deletes a stored stream), and refuses alone
  (stale, never a batch-wide failure) a
  channel whose order drops a current stream, adds one no longer in its provider catalog (a catalog it
  cannot read refuses its new streams the same way), adds one whose group became an event group since the
  preview, adds one FastChannels now marks unplayable (`fc_state`; stored streams may still reorder, but
  promoting one such stream to the head is refused the same way), adds
  one whose station is not the channel's guide station any more, whose group stopped being picked, or
  whose provider was switched off since the preview; an all-stale
  save writes nothing, and an order identical to the stored one applies nothing. `PUT /api/channels/<id>` takes an optional `was_streams` compare-and-swap (409 when
  the stored streams moved since the caller read them), which both whole-list callers send: the side panel
  with each edit, and the Streams dialog against the list as opened (its 409 keeps the draft, refuses Save,
  and offers Load current streams, which alone resets the base). The
  panel itself applies each edit by stream identity (with its duplicate occurrence, captured disabled
  flag and copies count, refused when they no longer name the same copy) to a fresh read, and a reorder never tells
  the hub to switch; disabling or removing a stream's last enabled copy through this route does move a
  session playing it (`hub.feed_disabled`, as the dedicated Disable route does), and a compare-and-swap
  whole-list save that would leave a previously playable channel with no enabled stream is refused (400,
  as Disable does; the keep-one refusal applies with or without a base (the CAS check itself needs one,
  so a base-free replayed draft still applies its streams when they keep one enabled)).
  The Use provider first preview and the grid cells
  call it now (`api.streamOrders`); see below.
- Use provider first (`planUseFirst` in pages/lineupview.js) and the provider grid (`gridRowHtml`):
  selection bar select over switched-on providers, options *Use provider first* and *Use <provider> first*,
  beside Auto-match; preview dialog with one checkbox per change (old first stream, new first), a picker when
  choices remain, skipped names with Run Auto-match on these, and Apply through
  `POST /api/channels/stream-orders` (`api.streamOrders`), stale ids reported and the list reloaded; nothing
  is sent before Apply. Step 1 moves the provider's first playable stream on the channel to the top. Step 2,
  a station match from the provider's picked groups, works only where the provider's catalog gives station ids
  (FastChannels today; xtream, m3u and hdhomerun catalogs carry `tvg_id`, not a Gracenote station id), so for
  other providers only streams the channel already has move and channels with neither are listed as skipped /
  no match. Names never match here. A disabled stream is never chosen to play first or re-enabled, and keeps
  its flag. Grid toggle hidden at 900 px and below (the list shows there whatever was last chosen); a filled
  cell click makes that stream first at once (an already-first cell reports it and saves nothing), **+** adds
  the station match first where one exists (so only for a provider whose catalog gives station ids), and the
  column header runs the same preview on the selection. A grid row under *To review* carries its guide
  suggestion and backup checks under the name cell (`reviewControlsHtml`), so review works in Grid too.
- Filters: *To review* = channels with unsaved suggestions (guide or backups), the counter counts the same;
  *Unmatched guide* = no saved guide and not left as is; *No backups* = no playable backup (disabled,
  vanished, provider-off and duplicate-copy streams do not count: `liveBackups` counts distinct feeds). Counters and scope use the current tab plus lineup and group (Other
  tuners holds no coax channel and ignores filters and search); a *To review* click jumps, when the
  current tab has none in scope, to the tab that holds the suggestions in the chosen lineup. Filters whose
  rows are gone fall back to All; the
  selection is pruned to visible rows; drag handles show only in Coax order and not on Other tuners.
- Status cards are keyed per session (`uuid~instance`) and updated in place (rebuilding flashes). The tune
  card lists `feeds` (Playing now / Disabled badges, Switch button, Disable checkbox, hover popover for
  cut-off text; a blocked stream shows a purple dashed `Blocked · 23h 12m` pill with the reason on hover that
  unblocks on click) and a corrections list that keeps its scroll position. The Channels stream editor and
  backup chips show disabled streams too.
- Status card reorder: each feed row has a grip (`data-feed-drag`, pointer events with capture, Alt+arrow
  keys). Dragging moves the row in the DOM only; a poll skips the card being dragged (`fdrag.card`). On release
  the order is saved with `POST /api/channels/<id>/streams` mode `order`, which sorts the channel's current
  streams by the given refs (flags kept, unlisted streams keep their order after them, unknown refs ignored),
  so a stale list can never add or drop a stream. A reorder never switches the playing stream: the order sets the
  main stream for the next tune and breaks ties in the score-ranked failover list (`backup_urls`). Switching stays the deliberate **Switch** button (a settled decision).
- Layout: the sidebar is `position: fixed` (sticky moved at the end of a scroll on phones) and `.shell` pads
  for it. At 900 px or less the sidebar is icon-only and `app.js` moves the IP pill (with the country name) and
  the version into `#mobileBar` above the page; at 600 px or less cards, rows and dialogs restack (the phone
  block at the end of the responsive rules). Avoid fixed `grid-template-columns` in inline styles: use a class
  with a phone override (`.line-row.region-row`, `.bk-row`, `.xs-row`), or rely on the rule that collapses
  inline-styled `.grid`s to one `minmax(0, 1fr)` column. Grid tracks that must shrink use `minmax(0, 1fr)`,
  not `1fr`.
- Popovers via `data-pop` / `data-pop-sub`. Mono inputs disable ligatures (the `http://` slash bug).
- The bell polls `/api/notifications` every 15 s. Admins also get *Send a message* in it and *Delete for everyone* on
  messages.

## Build, test, release

- Tests: on the development machine, `cd ~/src/coax && .venv/bin/python -m unittest discover tests` (2,668 on Dec 9, 2026, about 8.5 minutes on the development machine).
- A change to a Status or card function is run against the live config (or a test that exercises it) before a
  build; a syntax check is not enough.
- UI checks: The development machine has no Node. Copy `app/web` to a machine with Node and drive the real page modules with
  jsdom against a fake `fetch` (set `"type": "module"` in a package.json next to them; stub `scrollTo`,
  `location`, `CSS.escape`).
- Layout checks (a Mac): run the real server (`COAX_CONFIG=<scratch>/config.json python -m app.main`) with
  made-up channels and a small fake Xtream panel, then render every page and dialog with Playwright's
  Chromium at `devices["iPhone 13"]` and at desktop size, flag elements past their card or the viewport, and
  look at the screenshots. Mock `/api/status` with `page.route` to get a session card without playing a stream.
  Use the Playwright already in the cache; do not download browsers.
- Image: `Dockerfile` (python:3.13-slim-trixie by digest, Debian snapshot, Jellyfin ffmpeg pinned by SHA-256; the
  build fails without `h264_vaapi`, `h264_nvenc` and the VAAPI/CUDA filters).
- Release: `gh workflow run image.yml -f version=X -f tag=latest`; it tests, smoke-runs the image, then pushes
  `ghcr.io/<owner>/<repo>:X` and `:latest` (amd64 and arm64, each smoke-tested on its own runner). The smoke run includes `scripts/check-ffmpeg-errors.py`
  against the image's ffmpeg: the GPU decoding fallback (`gpufail`) reads ffmpeg's messages, so an ffmpeg
  upgrade that rewords an audio failure fails the build (update `AUDERR`/`GPUERR` and `GpuFallbackTest`).
- Compose: `docker-compose.yml` and `docker-compose.vpn.yml` need no editing; every setting is a
  `${VAR:-default}` read from `.env` (`TAG`, `CONTAINER_NAME`, `HOST_PORT`, `HOST_DIR` (coax appends `/data`), `TZ`, `GPU_DEVICE`,
  `DOCKER_RUNTIME`, plus the common Gluetun values; `LAN_SUBNETS` and `VPN_SERVICE_PROVIDER` are required). The README embeds these files and the
  `.env` examples verbatim in collapsed blocks (`tests/test_readme_embeds.py`); change them together. `docker-compose.yml`
  also puts coax on an `egress` network it creates (`EGRESS_NETWORK`, default `coax-egress`, subnet picked by Docker);
  `docker-compose.endpoints.yml` (Gluetun and WARP SOCKS sidecars for Settings > VPN and WARP, `.env.endpoints.example`)
  joins it as external, so coax must be up first. coax never starts or stops those sidecars. The `coax-plex` identity container
  (`plexinc/pms-docker`, hostname Coax, admin `PLEX_IDENTITY_PORT` 33400, optional `ADVERTISE_IP`
  override, `ALLOWED_NETWORKS` set to the private ranges: an unclaimed PMS answers "Not authorized" to
  anything outside its own network, Docker NAT included, so Connect to Plex could not reach it; Plex also lets anyone on an allowed network in with any token, so Connect clears `allowedNetworks` and `auth.Authorizer` checks a made-up canary token every minute, clears it again if it gets in, and fails closed (503) if it still does) is off by default
  (`deploy: replicas: ${PLEX:-0}`, no profile; `PLEX=1` starts it), so an empty `.env` still starts coax alone; in
  the VPN file it is on its own network, never `network_mode: service:gluetun`; its
  `${HOST_DIR:-.}/coax-plex/config` is mounted read-only into coax at `/plex-identity`. Port 32499 is
  published on coax (or on gluetun, with `FIREWALL_INPUT_PORTS=7780,7782,32499,65001`), 7782 for https at home and UDP 65001 for HDHomeRun discovery.
  `docker-compose.discovery.yml` and `docker-compose.vpn-discovery.yml` (Linux only, named with `COMPOSE_FILE` in
  `.env`) add a listen-only macvlan card on `DISCOVERY_PARENT` whose only address is `DISCOVERY_BROADCAST`/32
  (`arp_ignore=8`, no announce, `rp_filter=2`), so broadcast and SSDP searches reach coax; the VPN file puts it on
  gluetun and opens UDP 1900 and 65001 off `tun0` through Gluetun's `/iptables/post-rules.txt`. Both are embedded
  in the README too.
- Deploy on the production server (only when the maintainer agrees): back up `config.json`, then in
  `/boot/config/plugins/compose.manager/projects/coax`: `docker compose -p coax -f compose.yaml -f
  compose.override.yaml pull coax && ... up -d --no-deps coax`.
- Testing a failover live: block one stream inside the coax network namespace with an iptables string match on
  `/<stream_id>` (REJECT tcp-reset), always remove it afterwards, and never test on a channel someone is
  watching without asking. Prefer reorder plus retune for forced tests; never block the stream a viewer is
  watching; restore channel order and blocks afterwards; back up `config.json` first.
- A/V sync work: first play the provider URL directly in a separate player (VLC) on an idle line. If it is
  out of sync there, the feed is bad and coax is not the cause; Disable it. Only then touch ffmpeg. The
  viewer's eyes on the TV are the ground truth, not timestamps. Iterate with live candidates
  watched one change at a time, each run offline for a few seconds on real feed data first. After a live
  hot-swap of engine code, check for undefined names before the next tune.

## Invariants

- Channels DVR never needs an account: `MACHINE_PREFIXES` and Xtream Codes keep their rules at home, whatever
  `access.require_signin_at_home` says.
- Every route names its role. A device token is checked before home's trust: a viewer's device is a viewer at home too.
- Never log or return a password, PIN, hash, token, device code, cookie, request body or query string. The one
  exception is answering whoever a secret was made for (a token, a link's device code, a `t=`, an app password).
- An account below admin never receives a provider login, masked or not, and its save cannot change one.
- The DRM relay never fetches an address taken from a request.
- The recorder never decrypts, and stores no key or license.
- No source playlist or segment address is written to disk or logged (the key lines of a saved segment are stored
  verbatim, their URI included).
- One reader, so one stream on the source, per recorded stream, however many recordings it feeds; never an engine or a
  provider line.
- A recording's media token is signed with a key of its own.
- The recorder's give-up limits count clock time, never polls: a segment that does not come is skipped after 300 s
  (`HOLD`; after the end of the reader's last recording it is skipped at once, and the track gives up 300 s after the later of the end
  and the last save), a playlist that cannot be read stops the recording after 300 s (`UNREADABLE_FOR`). A source that does not
  answer is retried until the end.
- The recorder fetches the source's addresses, redirects included, from public addresses only.
- One playing stream, one engine, one slot, however many viewers. Kill the engine before releasing the slot.
- Never two connections on one provider line beyond its limit. Probes use other lines or the DVR's shared tuner;
  the exceptions are the Switch format probe and the backup check before a signal switch, which may take a free
  connection on a line in use when that line's `max_streams` is 2 or more (never with a limit of 1, no limit set, or
  no room).
- Config is never edited to change a tuner's path.
- coax does not judge sound against picture; an out-of-sync feed is disabled by hand.
- Never promote an unchecked stream; never move the order without real trouble; never rubber-band.
- Never delete a user's stream; block it.
- A main stream from the channel's top-priority provider is never moved below a lower-priority provider's stream.
- Borrowed event streams are never written into a channel's config.
- coax never answers the HDHomeRun search of the Channels DVR set in Settings. While that DVR's host has
  never resolved, discovery answers nobody (fail closed, logged once) rather than risk answering it. With both on
  one machine, a search from the Docker gateway of any of coax's networks counts as the DVR's.
- Never remove and re-add a Channels DVR source to fix its guide (it loses favorites, hidden channels and
  mappings); `PUT /dvr/guide?force=true` after a renumber.
- A disabled stream is never tuned, used as a backup or promoted; at least one stream of a channel stays
  enabled.
- Config changes only through `ConfigStore.update`.
- Every exception in background threads is caught; coax never crashes from feed health, history, cleanup or sync.
- One noisy reading never blocks.
- A broad `except` never returns empty data silently; it logs.
- Informational engine log lines never contain hub trigger phrases.
- Passthrough is called passthrough.
- A desync is checked against the provider directly (another player) before any ffmpeg change.
