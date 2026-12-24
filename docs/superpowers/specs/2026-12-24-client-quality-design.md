# Quality limits for coax's apps

The maintainer, Dec 24, 2026: choose the quality of local and remote streaming, by resolution or by bitrate, and never
exceed it; the picture adapts up to the limit; the server sets limits for everybody and users can also choose.

## Rules

- Two places, **home** and **away**. The server decides which a request is, with the rule sign-in already uses.
- A limit is one of: none, a height, or a total bitrate (video, sound and MPEG-TS overhead together).
- The server's limit is a maximum. A device may choose a lower one, never a higher one. Both given: each bound holds.
- No limit: the stream is exactly what it is today, byte for byte. Default everywhere: none.
- **Never exceed.** Averaged over any 10 s of media time the stream's rate is at or under the bitrate, and no picture is
  taller than the height. The rate is of the media: coax may still send what it has buffered faster than real time.
- **Adaptive.** A limited stream steps down when the viewer's connection cannot keep up and back up when it can, at most
  to the limit. One viewer, one engine, one provider connection, one encoder: the running encoder is replaced at a
  keyframe with the output timeline continued, as the 3% refill does. No ladder of parallel encoders.
- A source smaller than the height is never scaled up.
- Channels DVR and every other machine at home without a device token are never limited by the server's home limit.
  Away, every live stream an app or a player opens is, with or without a token. Home and away are the sign-in rule's:
  Tailscale counts as home.
- Not limited: on demand titles, and *Watch* in the browser (its address played in VLC too). Watch makes its own MP4 in a
  second ffmpeg, which copies the engine's picture: one that changes size at a step does not fit into it, and Watch of a
  Channels DVR stream has no engine.
- The 10 s clip that says every line is busy stays 1080p under a height limit (about 310 kbps, so under every bitrate limit).
- DRM streams go from the source to the player, so coax cannot hold them: the app sets its player's own maximums.

## Config and web UI

`quality: {"home": LIMIT, "away": LIMIT}`, LIMIT being null, `{"max_height": n}` or `{"max_kbps": n}`. Settings >
Transcode, "Quality limits for coax's apps": one choice for Home and one for Away. Choices: No limit; 1080p, 720p, 480p;
12, 8, 6, 4, 3, 2, 1 Mbps. Say there that a limited stream is always transcoded, once for each viewer.

## API (/client/v1, additive)

- `GET /client/v1/capabilities` gets `quality`: `{"now": "home"|"away", "home": LIMIT, "away": LIMIT}`. Absent from an older
  server: the app then offers no choice.
- A `ClearStream` gets `limit_url`: the address that takes `max_height` (144 to 2160) and `max_kbps` (500 to 50000) in its
  query, always MPEG-TS, with the same token rules as `url`. Absent when coax cannot hold the stream to a limit.
- `/stream/<uuid>.ts?max_height=..&max_kbps=..`: a value that is not a number in range answers 400. The server's limit
  applies whether or not the query is there.
- A server limit set, lowered or lifted while a stream plays reaches it at once. A limited stream moves in place. An
  unlimited one is respawned into the limit when the codecs and the sound layout stay, and ended when not (the app reconnects).
  An HLS session ends when every player of it is limited; the old `.m3u8` address then answers 404.
- A device the server limits right now gets `kind: ts` for its clear streams, never `hls`, so an older app obeys too.
- `abr` keeps its meaning (coax's own HLS has several qualities) and stays false.

## Steps

From the limit downward: heights 1080, 720, 540, 480, 360 with total bitrates of about 8, 4.5, 2.5, 1.5 and 0.8 Mbps, each
cut to the limit; 30 fps (25 for 25/50 Hz presets) under 3 Mbps. Down soon after the viewer falls behind, up only after a
calm minute, longer after an attempt that failed. Hysteresis as in lesson 30. Only size, frame rate
and bitrates change at a step. The sound's codec, channel layout and sample rate are chosen once, when the connection
starts, and hold for all of it (failover, hand switch, retune and engine respawn too): a change from AC-3 to AAC froze the
player for about 11 s. With the Dolby Digital 5.1 setting on and a limit of 3 Mbps or more (or a height of 720 or more),
AC-3 5.1, its bitrate falling with the steps: 640k, 384k, 192k. Otherwise AAC stereo, 192k falling to 96k.

## Not in this change

A choice per user account on the server, per-channel limits, cellular as a third place, a ladder in coax's own HLS.
