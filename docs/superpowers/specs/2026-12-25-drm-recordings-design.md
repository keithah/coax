# Recordings of protected channels: design

Dec 25, 2026. Server side only: recording, storing and playing back a protected channel. It plugs into the recorder
of the clients design (`2026-12-22-coax-clients-design.md`, "Recorder"): the same `/recordings` volume, recorder
role, ownership, disk floor and `/client/v1/timers` and `/client/v1/recordings`. Scheduling and the apps' screens are
that design's.

It replaces two lines of that design, on the maintainer's word (Dec 25): "The first recorder release records the
bridged stream" and "No recording of FairPlay streams". Protected channels are recorded encrypted, with no bridge.

## Why

coax plays protected (DRM) FastChannels channels on its own apps through the relay (`app/drmrelay.py`,
`/client/v1/drm`): the app gets the source's encrypted stream, its certificate and a license, and the device
decrypts. The maintainer wants the same channels recordable, by coax alone: no Channels DVR, no decrypting bridge in
FastChannels. A recording should play on the household's devices, including starting on one and resuming on another.

## Goals

- Record a protected channel from now until a given time, for a signed-in user.
- Keep the recording encrypted exactly as the source sent it. coax never holds clear video and never holds a key.
- Play it back on coax's own apps with a license fetched at playback through the relay.
- Remember where each user stopped, so playback resumes on another device.
- Tell the user plainly when a recording cannot play on the device in their hand, and why.

## Not in this design

- Scheduling: picking an airing in the guide, series rules, padding, conflicts.
- The apps' recordings screens. This design fixes only what `/client/v1` answers.
- Recording clear (unprotected) channels: the clients design's recorder does that, from the engine's output.
- Channels whose manifest FastChannels serves itself (`manifest_own`): the relay leaves them out, and so does this.
- Channels DVR, Plex, Kodi through anything but `/client/v1`.

## Must never happen

- coax decrypting, or storing a key or a license. That would be a bridge under another name.
- A second stream opened on a source account for one recording.
- A recording silently unplayable: every recording states which devices can play it.
- A viewer's live stream cut or slowed by a recording.

## What was measured (Dec 25, home FastChannels, throwaway scripts in `~/src/coax-drm-keycheck`)

- Saved Disney and ESPN segments, still encrypted, played in Chrome with a Widevine license fetched 1 h and 6 h
  later through FastChannels' license proxy. Nothing was decrypted by the test.
- Disney still licensed a key 6 to 10 h after it left the live stream. A made-up key was refused
  (`channel-key.not-found`), so the grant is real.
- One saved copy of Disney's FairPlay stream (fMP4, `cbcs`) played with Widevine in Chrome, with FairPlay in Safari on
  a Mac and with FairPlay in Safari on an iPhone XR. One file, both systems.
- Twelve of fourteen sources kept one key for 8 h. Disney changed once. ESPN shows two keys that both stay valid,
  which looks like two parallel copies of the stream (an inference).
- Disney and ESPN playlists keep about 4 h of segments.
- Paramount+ and Amazon Prime Free send FairPlay as MPEG-TS, which Widevine cannot play: no single copy serves both.
  HBO Max is undecided. ESPN and Fubo have no FairPlay stream yet; the maintainer plans to add FairPlay to every
  source in FastChannels.
- A player needs a playlist that lists only its own key: Chrome's player refused one listing all four systems.
- Disney's FairPlay server wants the content ID without the `skd://` prefix.

Not measured: a license for a key older than about 10 h, any Apple TV, any source but Disney and ESPN in the
saved-segment test, sources that send DASH only.

## Approaches

1. **Decrypt while recording, store clear video.** Plays everywhere, forever. Rejected by the maintainer: it is a
   bridge, and clear copies of protected video do not belong in a public project.
2. **Offline licenses on the device.** Stays inside the DRM rules, but the recording lives on one device. Fails the
   resume case.
3. **Store encrypted, license at playback.** Chosen. Sub-choice, which copy to store when a source has no copy that
   serves both systems:
   - both copies: every device plays it, at double the disk and two streams on the account;
   - Widevine only: smallest, Apple devices never play recordings;
   - follow the most-used device of whoever set the recording: no question asked, sometimes wrong;
   - **ask when the recording is set, with a saved default.** Chosen by the maintainer.

## The design

### Which copy is recorded

Each source offers one, two or three kinds of copy. coax records exactly one, picked in this order:

1. A copy that serves both systems (Disney's `cbcs` fMP4 today): recorded without asking.
2. Otherwise, in a household that has used both Apple and other devices, the app asks when the recording is set:
   *"Do you plan on playing this back on Apple devices?"* Yes records the FairPlay copy, no records the Widevine
   copy. The answer can be saved as that user's default, and then the question is not asked again.
3. A household that has only ever used one family gets that family's copy, unasked.
4. A source with one kind of copy gets that copy, and the recording says which devices it plays on.

"Used" needs a small new record: the relay's note of a play (user, device, system) lives in memory for two minutes
and a device has no platform field, so the system is stored per user at each license answer (my call). History
starts empty: until a household has any, rule 2 applies and the question is asked. The default is a per-user
setting, a deliberate exception to the no-knobs rule, asked for by the maintainer. (Builder's call: where the
default is shown in Settings.)

A recording belongs to the signed-in user who set it, or at home without sign-in to the profile picked on the
device. Setting, playing and deleting follow the clients design's role table (recorder and above).

The answer cannot be changed after the recording: a stored copy cannot be converted without decrypting it.

### Recording

- One recording is one reader on the source. This is new code: coax reads no protected segment today, the relay
  only redirects the player. The recorder asks FastChannels for the channel's play address (the FairPlay one for a
  FairPlay or shared copy), follows it to the source's playlist and fetches from there. The Dec 25 scripts did this
  for Disney and ESPN with plain requests; other sources may need the headers FastChannels reports. It takes no coax
  engine and no provider line, like a relay play.
- The shared copy is the source's FairPlay playlist: Disney's lists FairPlay, Widevine and PlayReady keys on the
  same segments.
- It saves every segment and init segment as received, every quality level's video and all audio (my call: disk is
  cheaper than a recording stuck at one bitrate; the builder may cap it at the top two levels if the size is a
  problem), plus the key lines and init data each segment was under, verbatim.
- It never gives up while the airing lasts. A gap is refilled from the source's own window (about 4 h on Disney and
  ESPN) and marked as a discontinuity if it cannot be.
- Files live in the clients design's `/recordings` volume (folder chosen in Settings, out of `/data` and out of
  backups, with its disk floor), one folder per recording, with a `recording.json` (owner, channel, provider and
  FastChannels stream id, times, copy kind, systems it plays on, key IDs, state). JSON and files, no database. The
  layout allows more than one copy per recording, so a second copy can be added later without a migration.
- Deleting follows the clients design. No automatic expiry in this design.

### Playback

- `/client/v1` lists a user's recordings with, for each, the systems it plays on, so an app can grey out one its
  device cannot play and say why.
- For a play, coax serves a finished (VOD) playlist built for the asking device's system: only that system's key
  lines, the saved segments from coax's own disk.
- Segment requests carry the `t=` media token (`clientapi.mint`), made to last the recording's length plus the
  usual six hours (my call).
- The license goes through the relay as for a live play, with the source's current sign-in and the recording's own
  key ID. It is looked up by the provider and stream id kept in `recording.json`, not by a listed channel, so a
  renamed or unlisted channel still plays; a channel gone from FastChannels cannot be licensed and says so. The app's player does the rest. Source quirks that belong to the player (Disney's content ID) are told to
  the app in the play answer, not hidden in coax.
- If the source refuses the license, the recording is marked "the source no longer licenses this" with the date, and
  stays listed. Only a refusal by the source counts (a 4xx on two plays), never a timeout or an outage; the relay
  answers 424 for both today and has to tell them apart (my call). coax cannot test this itself: only a device can
  make a license request.
- The resume position is stored per user and recording, written by the app as it plays, read by any of the user's
  devices. Position is time into the recording, so it carries across copies.

### Sources that send DASH only

Most sources send Widevine as DASH. The recorder must save DASH segments and serve a static manifest, or FastChannels
must offer the same stream as HLS. Which one is the builder's call per source; the playback answer tells the app
which form it is getting.

## Order of work

1. Disney: one copy, both systems, HLS. Everything above except the question and DASH.
2. Sources with HLS and one system (ESPN): the "plays on" label.
3. The record-time question and its default, for sources with two separate copies.
4. DASH-only sources.

## Testing

- Offline: a local feed with real encrypted fixtures (the saved Disney and ESPN segments), the recorder, the playlist
  builder per system, gaps and refills, the copy choice rules.
- On devices, each stated as run or not: Chrome, an iPhone, an Apple TV, an Android TV. Play a recording made the same
  day, a day old and a week old; resume from a phone on a TV.

## Open risks

- **How long a source keeps licensing an old key is unknown past 10 h.** If it is days, recordings are short-lived.
  The week-old test in step 1 answers it for Disney before anything else is built on it.
- No Apple TV test yet; tvOS needs a native player.
- A recording uses a stream on the source account for its whole length. Sources with a low stream limit may refuse
  a live play while one records.
- ESPN's two-keys-in-parallel reading is an inference.
