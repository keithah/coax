# Coax Apple client: scope and spec

Dec 22, 2026 · @Keith

## Summary

A native Swift app for Apple TV, iPhone, iPad and Mac that plays coax lineups in AVPlayer. Clear channels play from coax’s own HLS output. FairPlay channels play straight from the source’s CDN, with only the certificate and key exchange going through coax to FastChannels.

Decisions already made:

- **Platforms:** tvOS, iOS, iPadOS and macOS in v1, from one SwiftUI codebase, distributed through the App Store.
- **Client family:** the Kodi add-on exists as an MVP. Apple is next, then Android (ExoPlayer), a web TV app shipped in a Chromium-based desktop shell for Windows, Linux and possibly macOS, then Roku. All of them use one client API.
- **Client API:** a new `/client/v1`, with one stream descriptor shared by every client including Kodi.
- **FairPlay:** lives in FastChannels (the `fairplay` branch of `keithah/fastchannels`, to be upstreamed later). coax relays it. Every FastChannels source gets audited for a FairPlay variant.
- **Recording:** coax gets its own recorder, one file per recording. Fan-out in the hub is reopened for client and recorder sessions. A scheduled recording beats a live viewer when lines run out.
- **Remote:** the user’s own Cloudflare tunnel plus a typed address or QR code first. The protocol leaves room for a hosted rendezvous service later.
- **Bitrate:** adaptive (ABR) wherever the source provides a ladder.
- **Roles:** viewer, recorder, manager, admin. A manager cannot delete a channel, delete others’ recordings or touch provider logins.
- **At home:** no sign-in by default, with a profile picker and optional profile PINs, in the manner of Plex Home. A switch makes home devices sign in.
- **Linking:** user name and password on phones and Macs, a PIN shown on screen for TVs.
- **Minimum OS:** tvOS 17, iOS and iPadOS 17, macOS 14.
- **Name:** the app is Coax. All clients, the Kodi add-on included, live together as `coax-clients`.

Most of the server groundwork exists on coax `main`. The new server work is roles, device tokens, PIN linking, a FairPlay relay, HLS for every channel, and the recorder. The recorder is the largest single piece.

## What exists today

Read from `keithah/coax` main (commit 18d6814, Dec 21) and the `fairplay` branches of both repos.

| Area | Already there | Gap for this project |
| --- | --- | --- |
| Accounts | `app/auth.py`: `users.json`, scrypt passwords, 30-day cookie sessions, failed sign-in limit, audit log | No roles. Every account is equal. |
| LAN trust | A LAN, Tailscale or loopback address is the user `local` with full access and no sign-in | Roles mean nothing at home unless the client signs in on the LAN too |
| App passwords | One 16-character TV-friendly password per user, used by the Xtream Codes output | Per user, not per device. No device list, no per-device revoke. |
| Tunnel | `app/tunnel.py` runs cloudflared itself: quick mode (random trycloudflare.com address) or account mode (your hostname) | The client has no way to learn the public address. Quick addresses change on restart. |
| Discovery | `app/mdns.py` advertises `_coax._tcp.local` with TXT `url`, `path=/pvr/v1`, `name`, `version` | Add a stable server id so a client can tell home from away |
| Client API | `/pvr/v1`: lineups, channels with stream descriptors, windowed EPG, capabilities. Read-only, built for the Kodi addon. | No sign-in endpoints for apps, no recordings or timers (`recorder: "none"`) |
| HLS output | `/stream/<uuid>.m3u8` master and variant, for lineups set to direct HLS | Other lineups hand out MPEG-TS, which AVPlayer does not play over plain HTTP |
| FairPlay in FastChannels | Branch `fairplay`, one commit: `/play/<source>/<id>/fairplay.m3u8` (redirect to the source manifest), `/fairplay/certificate`, `/fairplay/license`. Touches Amazon, Disney TVE, HBO Max, Hulu Live and Paramount scrapers. | Opt-in and unmerged. Endpoints have no sign-in and are only reachable on the LAN. |
| FairPlay in coax | Branch `fairplay`: captures certificate, content id and wrapper fields from FC’s preview and emits `fairplay` (`com.apple.fps`) descriptors in `/pvr/v1` | Descriptor URLs point at FastChannels directly, so they fail away from home. The branch looks older than main and needs a rebase. |
| Recorder | An inert `recorder` block in config (padding defaults). Nothing reads it. | Everything: scheduling, capture, storage, playback |
| Hub | One connection, one engine, one provider line slot. No fan-out, by a settled decision in CLAUDE.md. | A recording plus a live viewer on one channel takes two provider slots |

## Architecture

The client talks only to coax. It never talks to FastChannels, a provider or Channels DVR. The one exception is FairPlay video, which the player fetches from the source’s CDN.

| Piece | Where | Responsibility |
| --- | --- | --- |
| Swift client | New repo | Discovery, sign-in and linking, guide, playback, skins, later recordings |
| Client API `/client/v1` | coax, new | Server info, login, PIN linking, device tokens, lineups, channels, EPG, FairPlay relay, later recordings and timers |
| Roles and tokens | coax `app/auth.py` | A role on each user, per-device bearer tokens, a minimum role on every route |
| HLS for every channel | coax hub | An HLS master for any channel the client asks for, whatever the lineup’s setting |
| FairPlay relay | coax, new | Checks the caller’s token and role, then forwards certificate and license calls to FastChannels |
| FairPlay resolve and license | FastChannels `fairplay` branch | Mints the source session, applies the source’s request and response wrapping, keeps source credentials |
| Recorder | coax, new | Timers, rules, capture, storage, playback of recordings |
| Rendezvous | Hosted, later | Maps a server id or PIN to a public address |

**API shape.** `/client/v1` is the one API for every client. It reuses the `app/pvr.py` logic for lineups, channels and EPG, and adds sign-in, linking, profiles, the DRM relay, favorites and later recordings. `/pvr/v1` stays as it is until the Kodi add-on moves over, then becomes an alias. The API is written down as an OpenAPI file with recorded example answers, so each client is tested against the same fixtures.

**Token on media requests.** AVPlayer fetches playlists and segments itself. The client sets the bearer header through `AVURLAsset` HTTP header options, and coax also accepts a short-lived signed query token in the playlist URLs it writes, so segment requests work on AirPlay receivers that drop custom headers.

### One stream descriptor for every client

Each channel carries a `streams` list in order of preference. A client plays the first entry it supports and falls to the next on failure.

- **DRM entries** `name the key system (fairplay or widevine)`, the manifest kind (HLS or DASH) and three URLs: manifest, certificate where the system needs one, and license. All three are coax URLs, so they work away from home and carry the caller’s token.
- **The clear entry** is coax’s own HLS for the channel. It is always last, and it is the only entry for most channels.
- **Kodi’s extra fields** (`wrapper`, `unwrapper`, `req_data`, `content_id`) stay in the descriptor for players that need them. A client that posts the raw key request to the relay ignores them.
- **Backward compatible:** the existing single `stream` field stays and equals the first entry Kodi can play, so the current add-on keeps working.

### The client family

| Client | Player | DRM it can use | State |
| --- | --- | --- | --- |
| Kodi ([coax-pvr](https://github.com/keithah/coax-pvr)) | Kodi’s own, through the `pvr.coax` add-on (C++) | Widevine; FairPlay on Apple devices with Kodi Piers | MVP: lineups, channels, EPG, mDNS discovery, cookie sign-in through the tunnel. Moves from its own repo into the clients repo. |
| Apple | AVPlayer | FairPlay | This spec |
| Android, Android TV, Fire TV | ExoPlayer (Media3) | Widevine | Next |
| Web TV, shipped in a Chromium-based shell | Browser media stack with a JavaScript HLS and DASH player | Widevine. The desktop shell is whichever Chromium build carries Widevine. Electron is not a requirement. Safari has no Widevine and gets the clear stream or the Apple app. | After Android |
| Roku | Roku’s Video node | Widevine | Last |

The DRM rule is two systems only: FairPlay on Apple, Widevine everywhere else. PlayReady is not a target. FastChannels already has a Widevine license proxy, so the relay carries both systems through the same three URLs, and a source needs a FairPlay variant only to reach the Apple client directly.

What this asks of the server work in this spec:

- Nothing in `/client/v1` may assume Apple. Linking, profiles and tokens work the same on a Roku.
- The Kodi add-on today signs in with `POST /api/auth/login` and a cookie, and plays DRM channels from the provider’s manifest directly. It should move to device tokens and the relay URLs when `/client/v1` lands.
- Skins are defined as a data format that any client can read, even though only the Apple client implements them first.

## Playback

### Clear channels

The channel record carries one stream descriptor of kind `hls`. The client hands its URL to AVPlayer. coax tunes a line through the hub exactly as it does for any other tune, so failover, Smart Standby and transcoding apply unchanged.

- The HLS window should be long enough for pause and short rewind. Proposed: 10 minutes.
- The session ends when the client stops fetching. The existing idle reaper releases the line.
- **Adaptive bitrate.** Today coax’s master playlist lists one variant, the one the engine tuned. For a source whose own master has a ladder, coax’s master lists every rung, for the clients and for the direct-HLS lineups that feed Channels DVR alike, and coax runs a variant loop only for the rungs a player actually requests. All rungs of one channel count as one session and one line slot. Rungs come from the same source, so their segments stay aligned and AVPlayer switches cleanly.
- **Single-bitrate sources** (most IPTV panels) get one variant. A transcoded ladder for those is a later item, because it multiplies encoder load.
- **FairPlay channels** play the source’s own master, so they get the source’s ladder with no work in coax.

### FairPlay channels

The descriptor has `drm.type = fairplay` with three coax URLs: manifest, certificate and license.

1. The client creates an `AVURLAsset` for the manifest URL and attaches it to an `AVContentKeySession` with the FairPlay Streaming key system.
2. coax checks the token and redirects the manifest request to FastChannels’ resolved source manifest. Video segments then come from the source CDN directly.
3. The key session’s delegate receives a key request. The client fetches the application certificate from coax and caches it per source.
4. The client asks the key request for the server playback context (SPC) using that certificate and the content id.
5. The client posts the SPC to coax’s license URL. coax forwards it to FastChannels, which adds source credentials and wrapping, calls the source’s license server, unwraps the answer and returns the content key context (CKC).
6. The client hands the CKC to the key request. Playback starts. Renewal repeats steps 4 to 6.

The Apple client reads the same descriptor as Kodi and every later client (see Architecture). It posts the raw key request to the relay, and FastChannels does the per-source wrapping, so the client carries no source-specific code.

### Rules

- **Fallback.** If a FairPlay channel also has a bridged or IPTV stream, a FairPlay failure falls back to coax’s clear HLS for that channel. The client shows which path is playing.
- **Which sources.** Only sources whose scraper sets `fairplay_enabled` qualify. Everything else stays on the bridge.
- **No recording** of FairPlay streams. See Recorder.
- **Real devices only.** FairPlay does not work in the simulator. Every playback test needs an Apple TV, iPhone or Mac.

## Discovery and connection

### At home

The client browses `_coax._tcp` with the Network framework and lists every server found. The TXT record gains two keys: `id` (a stable server id, generated once) and `client=/client/v1`. The apps declare the Bonjour service and a local-network usage message, which tvOS and iOS require.

### Away from home (v1)

- The user runs the existing tunnel in account mode and gets a stable hostname.
- The coax web UI shows that address as text and as a QR code under Settings, Access.
- A phone or Mac scans or types it. A TV gets it from a phone that is already linked (see Linking), or typed by hand.
- `GET /client/v1/server` is open without a token and returns the server id, name, version and sign-in methods. The client uses it to confirm an address is a coax server before showing a sign-in form.

### One server, two addresses

The client stores the LAN address and the public address under one server id. On launch it tries the LAN first with a short timeout, compares the id, and falls back to the public address. Switching networks mid-session re-runs that check.

### Quick tunnels

A quick tunnel’s address changes every time cloudflared restarts, so a saved address goes stale. The client supports it for a trial, and the web UI says plainly that account mode or the later rendezvous service is needed to keep a device linked.

### Rendezvous (later, interface reserved now)

coax registers `{server id, public address}` with a hosted service, signed with a server key. A client resolves a server id, or a PIN, to the current address. Nothing else passes through it: no credentials and no video. Reserving the server id and server key in v1 means adding this later changes no client data.

### Video through Cloudflare

Cloudflare’s [video delivery policy](https://developers.cloudflare.com/fundamentals/reference/policies-compliances/delivering-videos-with-cloudflare/) says Free, Pro and Business plans that serve video without one of its paid video products may have that content redirected. Whether personal tunnel streaming is covered is disputed. Two things lower the exposure: FairPlay video never crosses the tunnel, and Tailscale already counts as local in coax, so it works as a second remote path with no tunnel.

## Accounts, linking and roles

### Roles

Each role includes everything the one before it can do.

| Action | Viewer | Recorder | Manager | Admin |
| --- | --- | --- | --- | --- |
| Watch live, browse the guide, pause and rewind live | Yes | Yes | Yes | Yes |
| Play recordings | No | Yes | Yes | Yes |
| Schedule and cancel recordings, delete own recordings | No | Yes | Yes | Yes |
| See Status and Logs, stop a stream, switch or unblock a feed | No | No | Yes | Yes |
| Edit channels, lineups, guide, sports and settings. Providers too, but never their logins, which a manager cannot see. | No | No | Yes | Yes |
| Create a backup | No | No | Yes | Yes |
| Delete channels, lineups, providers, guide sources, backups | No | No | No | Yes |
| Delete other users’ recordings | No | No | No | Yes |
| Restore a backup | No | No | No | Yes |
| Users, roles, devices, app passwords, audit log | No | No | No | Yes |
| Tunnel and Access settings | No | No | No | Yes |
| Channels DVR admin actions, Plex, Jellyfin and Emby connect or remove | No | No | No | Yes |

“Destructive” is defined as: any DELETE route, bulk delete, restore, anything under users or access, and anything that removes data in another app.

### How roles are enforced

- `users.json` gains a `role` per user. Existing users become admin, so nothing changes for a current install.
- The route table in `server.py` gains a minimum role per route. A route with no role is refused, and a test fails if any route lacks one.
- The last admin cannot be deleted or demoted.
- The web UI hides what the signed-in role cannot do, but the server check is the real one.

### The LAN

Home works the way Plex Home does. By default a device on the LAN needs no sign-in. The client opens on a Who’s watching picker that lists the users, and the chosen profile’s role applies. A user can set a short profile PIN, asked for whenever someone switches to that profile. A linked TV away from home gets the same picker.

A Settings switch, Require sign-in at home, turns this off: home devices then sign in or link exactly as remote ones do. The web UI follows the same switch.

With the switch off, roles at home are a convenience and not a barrier: a profile without a PIN is open to anyone on the LAN, and so is the web UI. An admin who wants roles enforced at home sets PINs on the manager and admin profiles and turns the switch on. Channels DVR, Kodi’s local mode and the tuner outputs keep working without accounts either way.

### Device tokens

Signing in or linking returns a bearer token for that one device. coax stores only its hash, with the device name, user, role cap, created and last-seen times. Settings, Access lists devices and revokes any one of them. The client keeps the token in the Keychain. Changing a password or deleting a user ends that user’s devices.

### Sign-in on phones and Macs

`POST /client/v1/login` with name, password and device name returns a token. The existing failed sign-in limit and audit log apply.

### PIN linking for TVs

1. The TV calls `POST /client/v1/link/start` and gets a device code (secret) and a 6-character user code from the existing TV alphabet, valid for 10 minutes.
2. The TV shows the code and a QR code for `<server>/link`.
3. A signed-in person opens that page, or the Link a TV screen in the phone app, enters the code, names the TV and picks its role. The role can be at most their own.
4. The TV polls `POST /client/v1/link/poll` with its device code and receives its token once approved.

Code entry counts against the failed sign-in limit. Every link, approval and revoke is written to the audit log. The TV must already reach the server for step 1: by mDNS at home, or by an address typed or handed over from the phone app when away. A PIN alone, with no address, needs the rendezvous service.

## Recorder

coax records clear channels itself and serves the recordings as HLS, so the same player plays live and recorded.

### First release

- **Record from the guide:** one airing, or a manual start and end on a channel.
- **Padding:** from the existing `recorder.pad` config block.
- **Capture:** the engine’s output written to one MPEG-TS file per recording, video and audio copied with no extra transcode. TS survives a crash mid-write and can be appended to after a stream drop.
- **Playback:** coax serves that one file as HLS by byte range, from a small index it can rebuild from the file. A recording in progress is playable from the start. Downloading the file itself is also possible.
- **Storage:** a new `/recordings` volume, kept out of `/data` and out of backups. A disk floor stops new recordings before the disk fills.
- **Metadata:** title, episode, description, art and Gracenote ids copied from the guide at schedule time.
- **API:** `/client/v1/timers` and `/client/v1/recordings`. `capabilities.recorder` changes from `none` to `coax`.
- **Ownership:** each timer and recording records who made it. That drives the recorder and admin delete rules.

### Second release

Series rules (new only or all, one channel or any, keep the last N), conflict handling in the UI, and resume position per user. Recordings become the first section of the coming library.

### Tuners and the hub

A recording is one more hub session, so it takes a provider line. With one line, a recording blocks live viewing on any other channel of that provider, and watching the channel being recorded takes a second line.

The fix is fan-out: one engine per channel feeding several readers. CLAUDE.md lists “no fan-out” under settled decisions, because Channels DVR shared its own tuner. That decision is reopened for client and recorder sessions only. The Channels DVR path keeps one connection, one engine, one slot.

When lines run out, a scheduled recording wins over a new live tune, and the viewer is told why.

### Limits

- Channels DVR keeps working beside this. The two recorders do not share timers or files.
- A stream that drops mid-recording follows the existing retry behavior. The gap is marked in the recording.

### DRM channels and saving for later

The goal is to keep DRM content and replay it, the way an offline download works. Three paths exist, and they are not equal.

| Path | What it gives | Limits |
| --- | --- | --- |
| Record the bridged stream | A normal coax recording of a DRM channel, wherever FastChannels has a bridge or capture path for it | Capture quality. Needs the bridge device free at record time. |
| Offline keys on the device | The player downloads the encrypted stream and a persistable key, and replays it on that device. FairPlay and Widevine both have this mode. | Only when the source’s license server grants offline keys, which is the source’s choice per title. Built for on-demand titles, not live channels. Tied to one device, and the key expires. |
| Save the encrypted stream on the server and fetch a key at replay | Nothing reliable | Live keys rotate and licenses are short-lived, so a key request made later is normally refused |

Saving a decrypted copy of a FairPlay or Widevine stream on the server means removing the protection. That is outside this spec.

The first recorder release uses the first path. The source audit records, per source, whether its license server ever grants offline keys, which decides whether the second path is worth building.

## Client app and skins

### Structure

One SwiftUI codebase, Swift 6, four app targets over three local packages.

| Package | Contents |
| --- | --- |
| CoaxKit | API client, models, token storage, discovery, LAN and remote address switching |
| CoaxPlayer | AVPlayer wrapper, FairPlay key session delegate, fallback to the clear stream, Now Playing info, Picture in Picture, AirPlay |
| CoaxUI | Skin engine, guide grid, channel list, player overlays, shared screens |

### Screens

- **Connect:** servers found at home, add by address or QR, sign in, or show a PIN (TV).
- **Live:** full-screen player, channel up and down, number entry, info banner, mini guide, last channel.
- **Guide:** time grid by lineup and group, filter, jump to now, record from an airing (recorder and above).
- **Channels:** list with now and next, favorites stored per user on the server.
- **Recordings:** with the recorder.
- **Settings:** server, device name, skin, playback. Server administration stays in the web UI in v1; managers and admins get a link to it.

### Per platform

- **Apple TV:** focus engine, Siri Remote gestures, Top Shelf with favorite channels later.
- **iPhone and iPad:** Picture in Picture, background audio, AirPlay, Link a TV screen.
- **Mac:** native window, keyboard shortcuts, menu commands.

### Skins

A skin is data, not code. It has three parts:

- **Tokens:** colors, type scale, spacing, corner radius, focus style, motion timing, sounds.
- **Layout choices:** from a fixed set the app implements. Guide style (dense grid, rows with art, list), info banner style (bottom bar, side card, corner chip), channel change (instant, banner first, number overlay), home (straight to live, or a browse screen).
- **Assets:** optional background and icon set.

Skins are JSON bundles. The built-in ones ship in the app; importing a skin file is a later feature.

### Built-in skins, first set

| Working name | Feel |
| --- | --- |
| Cable Box | Dense time grid with channel numbers down the left, number entry, bottom info bar, boots straight into the last channel |
| Stream | Dark, large artwork rows, live preview at the top, minimal overlays |
| Retro Guide | A 1990s scrolling on-screen guide: block type, split screen with video |
| Plain | System fonts and colors, follows light and dark mode |

### Imitating real services

The request was for skins that copy Xfinity and YouTube TV outright. This spec does not include those. A skin here takes after a category, such as a cable-box grid or a modern streaming app, with its own name, artwork and type.

Two reasons. The app ships through the App Store, and review rejects apps that imitate another company’s product. And another service’s name, logo and interface are its trademarks and trade dress, which holds however the app is distributed.

## FairPlay source audit

Every FastChannels source gets checked for a FairPlay variant, starting with the five you use. FastChannels has 67 sources.

| Group | Sources | State |
| --- | --- | --- |
| FairPlay on the `fairplay` branch | Amazon Prime Free, Amazon Sports, Disney TVE, HBO Max, Hulu Live, Paramount | Code exists. Needs a real-device test each. |
| Mention FairPlay on main, not yet wired | Roku, Fubo, FreeCast, SportsNet Pittsburgh, Versant TVE | The scraper already sees FairPlay. Closest to done. |
| Widevine today, FairPlay unknown | About 25 more, among them DirecTV, Sling, Philo, Peacock, ESPN, Fox One, Fox TVE, NBC TVE, CNN, DAZN, Warner TVE, ViX, Spectrum, Frndly, PBS | To audit |
| Clear HLS | Pluto, Tubi, Samsung, Xumo, Plex, LG, Vizio and the other free sources | Nothing needed |

What the audit records per source:

1. Does the service’s Apple app or Safari player get an HLS stream with FairPlay, and what request makes the service return it?
2. Certificate location, license URL, and how the license request and answer are wrapped.
3. Is the session tied to the address that requested it? This decides remote playback.
4. Does the license server ever grant offline keys?
5. How many streams the account allows at once.

The result is one row per source in a tracker, and one scraper change per source that passes. A source that only serves FairPlay to its own app with device attestation is marked not possible and stays on the bridge.

## Phases

Each phase ships something usable and can be stopped after.

| Phase | Delivers | Proves or depends on |
| --- | --- | --- |
| 0. Spikes | Three throwaway tests on real devices: (a) AVPlayer plays one FastChannels FairPlay source on the LAN, (b) AVPlayer plays coax HLS for a channel in a TS lineup, (c) the same FairPlay channel over cellular | Whether FairPlay sessions minted at home play from another network. Decides how much of remote FairPlay is real. |
| 1. Server foundations | `/client/v1` with its OpenAPI file, roles on users and routes, device tokens, profiles and profile PINs, the `streams` descriptor, DRM relay, coax `fairplay` branch rebased on main | Spike results |
| 2. Apple MVP | Discovery, Who’s watching, sign-in, PIN linking, live playback clear and FairPlay with fallback, guide, channel list, Plain skin. Apple TV and iPhone first, iPad and Mac from the same code. | Phase 1 |
| 3. Kodi moves over | `pvr.coax` reads `/client/v1`, uses device tokens and the relay URLs | Phase 1. Proves the API is not Apple-shaped. |
| 4. Remote and ABR | QR onboarding, LAN and remote switching, phone hands an address to a TV, device list in the web UI, multi-rung masters | Tunnel in account mode |
| 5. Skins | Skin format, engine and the remaining built-in skins | Phase 2 screens stable |
| 6. Recorder | Fan-out for client and recorder sessions, capture to one file, timers, recordings API and screens, recorder role goes live | The largest phase. Server work can run beside 4 and 5. |
| Alongside | FairPlay source audit, one source at a time | Runs from phase 0 on |
| Later | Series rules, rendezvous service, library, skin import, transcoded ladder, offline keys if the audit supports them |  |
| After Apple | Android with ExoPlayer, then web TV in a Chromium shell, then Roku | Each is its own spec on the same API |

### Out of scope

- The Android, web and Roku clients themselves. This spec only keeps the API ready for them.
- Widevine or PlayReady playback in the Apple client.
- Server-side copies of DRM streams with the protection removed.
- Skins that copy another service’s interface or branding.
- Browsing coax’s on demand titles (they go to Plex, Jellyfin and Channels DVR today).
- More than one server in the app at once.
- Server administration screens in the app.

## Risks

| Risk | Why it matters | Handling |
| --- | --- | --- |
| App Store review | The app plays third parties’ DRM streams with their certificates, outside their apps. That likely breaks those services’ terms, and review can reject or later remove the app for it. | Accepted. coax serves no DRM channels by default. They appear only when the user adds FastChannels to their own server, so the app as reviewed plays clear streams. TestFlight and a direct Mac build stay as fallbacks if a listing is ever pulled. |
| FairPlay sessions tied to the home address | The source may refuse a manifest or key when the player is on a different network from FastChannels | Spike (c) in phase 0. Fall back to the clear stream through coax. |
| Per-source FairPlay breakage | Each source wraps its license calls differently and changes without notice | All wrapping stays in FastChannels. The client reports which step failed. |
| FairPlay branch never merges upstream | coax would depend on a fork of FastChannels | Keep the relay contract small: manifest, certificate, license |
| Roles at home | With sign-in off at home, any profile without a PIN is open to the LAN | Stated plainly in Settings. PINs and the Require sign-in switch for those who want it enforced. |
| Fan-out | The engines and Smart Standby assume one reader | Client and recorder sessions only. The Channels DVR path is untouched. |
| ABR in the hub | Several variant loops per session is new engine behavior | Only for sources with a ladder. One rung behaves exactly as today. |
| One API for five clients | An Apple-shaped API would cost every later client | Kodi moves to it in phase 3, before more Apple features are built on it |
| Cloudflare and video | Cloudflare may redirect video served on non-video plans | Say so in the README. Tailscale as the alternative. FairPlay video bypasses the tunnel. |
| Quick tunnel addresses change | Linked devices lose the server | Account mode for anything permanent, rendezvous later |
| Size | Four Apple platforms, a recorder, a skin engine and a 67-source audit | Phases above. Apple TV and iPhone lead. |

## Settled late, and what to verify

No question is open. These were settled last:

- **Profiles.** Every device gets the Who’s watching picker with optional profile PINs.
- **Skins.** The first set is Cable Box, Stream, Retro Guide and Plain.
- **DRM recordings.** The first recorder release records the bridged stream. Offline keys are decided after the source audit.
- **Recording storage.** The folder is chosen in the web UI under Settings, from the folders mounted into the container. Changing it does not move existing recordings.
- **Kodi descriptor fields.** The relay takes the raw key request and returns the raw key answer for every client. `wrapper`, `unwrapper` and `req_data` stay in the descriptor as optional fields until Kodi is tested against the relay in phase 3, and are dropped then if Kodi plays without them.
- **Variants for Channels DVR.** Multi-rung masters apply to direct-HLS lineups too.

To verify by test before building on them:

1. Channels DVR accepts a multi-rung master from coax and picks a rung sensibly. If it does not, that path keeps one variant.
2. A FairPlay session minted at home plays from another network (spike c).
3. Kodi’s AVPlayer path plays FairPlay through the relay with no client-side wrapping.
