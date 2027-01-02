"""Tune a channel, run its engine, pipe the engine's output to the DVR.

This follows ah4c's model (github.com/sullrich/ah4c; MIT-style license, Copyright 2023
Fancy Bits, LLC; main.go: tune(), copyFlush(),
reader.Close()), which has proven reliable with Channels DVR:

- One playing stream = one engine process = one provider line slot. Unlike ah4c, a stream
  takes more than one viewer (app/share.py): a tune joins one that is already playing.
- tune: under one lock, walk the channel's streams in order and take the first
  provider line with a free slot (max_streams 0 = unlimited). If none, answer 503.
- stream: copy the engine's stdout to the socket, flushing after every chunk.
- close: every path ends in Session.close(), which kills the engine's whole process
  group, reaps it, and only then gives the slot back (so the provider never sees
  two connections on one line). Close is idempotent.

The engine (app/engine) owns all stream logic: reserve, stalls, failover, keepalive,
A/V checks, transcode, viewer buffer. The hub watches the engine from outside and never
gives up while the DVR is connected:

- engine exits: restart it on the same line and slot (it resumes its timeline from its own
  state files; COAX_RESTART=1 tells it to trust that state for up to a minute).
- engine frozen (no bytes at all for STALL_TIMEOUT after video has flowed): kill and restart.
- no real video (only keepalive) for DEAD_TIMEOUT: retune with a fresh engine; every second
  retune in a row moves to another free line of the same provider when there is one.
- between engine processes the hub sends MPEG-TS null packets so the DVR keeps the
  connection (and a recording keeps going). Restarts back off up to BACKOFF_MAX.

Owning the whole pipeline also lets the hub share what one engine learned: streams that
failed recently are tried last (tune order and backup order), a failover onto another
provider's line holds that line's slot, a just-released line is used last, and each
channel's periodic engine status lines are kept in cache/history/<channel id>.jsonl.
Periodic and final recovery totals stay with the channel that started the session.
"""

import collections
import hashlib
import json
import logging
import re
import os
import select
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import weakref
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger("coax.hub")

READ_SIZE = 64 * 1024
from app import USER_AGENT, adbreaks, hlscut, screen as screenmod, share, viewers
from app.engine import quality
from app.guide import _url_logins
ENGINE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "engine")
RESTART_WINDOW = 600.0     # restarts within this window make the next one wait longer
RESTART_DELAY = 1.0        # first restart delay; doubles per recent restart
BACKOFF_MAX = 15.0
STOP_TIMEOUT = 3.0
STARTUP_GRACE = 15.0      # keepalive within this long of an engine start is startup, not a correction
STALL_TIMEOUT = 25.0       # no bytes at all from an engine that already sent video: frozen
LOCKED_AFTER = 30.0        # s of video after a failover: a stream never described is judged from here
SIGNAL_RETRY = 60.0        # s before signal errors are acted on again after no backup sent video
DEAD_TIMEOUT = 90.0        # bytes but no real video for this long: retune
LOST_VIDEO = 10.0          # a session that ends after this long without video from its stuck engine lost the stream
RETURN_SECONDS = 3.0      # sustained program output after an interruption
SCREEN_AFTER = 5.0         # s without video from an engine stuck on its stream before the message is shown
SCREEN_TUNE = 7.0          # the same at a tune with no other stream to wait for: Channels DVR gives up at about 10 s
SCREEN_WHY = 15.0          # a failure counts this long at the tune (a retry can wait 10 s)
SCREEN_RECORDING = 15.0    # the engine gets this long to find out whether Channels DVR records the channel
SCREEN_STUCK = 90.0        # the engine's stuck line counts this long after the last video (its reserve plays on)
SCREEN_CHECK = 45.0        # s between looks for a backup while the message is shown: under _mark_bad_locked's first 60 s
SCREEN_HEAD = 3 << 19      # bytes kept of an engine's first output (its format) ...
SCREEN_TAIL = 1 << 19      # ... and of the newest output (its clock)
MUX_DELAY = 1.4            # s ffmpeg's MPEG-TS muxer adds to the clock the engines keep
FC_REASON_EVERY = 60.0     # FastChannels' log is asked about one stream at most this often
LINE_COOLDOWN = 5.0        # a line released this recently is used last
HOLD_STOP_WAIT = 8.0       # a tune waits this long for a stopped hold's provider connection to be gone (slow panels)
HISTORY_FLUSH_SECONDS = 2.0
HISTORY_WRITERS = 8  # bound retained sessions if storage stalls
HISTORY_MAX = 1024 * 1024  # per-channel history file is trimmed past this size
WATCH_NO_VIDEO = 20.0      # a browser watch ends after this long without new video (no retunes)

# One MPEG-TS null packet (PID 0x1FFF), the same one the engine sends as keepalive.
NUL_PKT = b"G\x1f\xff\x10" + b"\xff" * 184
REF = re.compile(r"\[ref ([0-9a-f]{8})\]")
_HSX = re.compile(r"(/live/[^/?]+/[^/?]+/[0-9]+)(?:\.ts)?(?=$|\?)")


class NoAddress(ValueError):
    """Switch could not build the target stream's address (FastChannels with no play address, say)."""


def _readable(fds, timeout):
    """The descriptors of fds with something to read, or closed, within timeout seconds."""
    poll = select.poll()     # select() refuses a descriptor above 1023, which would read as an engine that ended
    for fd in fds:
        poll.register(fd, select.POLLIN)
    return [fd for fd, _ in poll.poll(timeout * 1000)]


def _has_video(chunk, pos):
    """True if the chunk holds any packet that is not a null packet. pos = bytes already sent mod 188."""
    i = (188 - pos) % 188
    n = len(chunk)
    while i + 3 < n:
        if chunk[i] == 0x47 and ((chunk[i + 1] & 0x1F) << 8 | chunk[i + 2]) != 0x1FFF:
            return True
        i += 188
    return False


# Engine log lines that are a problem with the stream playing now (stream switch lines carry their own ref).
PROBLEMS = [
    (re.compile(r"offline placeholder", re.I), "placeholder"),
    (re.compile(r"stream is DRM-protected \(", re.I), "drm"),
]


REFUSED = "refused with HTTP"     # tsloop: the source answered an error before this engine had any video


def url_refs(url):
    """Short ids the engine logs for a stream URL (raw, and the HLS form hlsloop switches to)."""
    out = set()
    for u in (url, _HSX.sub(r"\1.m3u8", url or "", count=1)):
        if u:
            out.add(hashlib.md5(u.encode("utf-8", "surrogatepass")).hexdigest()[:8])
    return out


def default_engine_command(fmt, url, user_agent, channel_id):
    """hlsloop.py for HLS providers, tsloop.py for raw MPEG-TS providers."""
    script = "tsloop.py" if str(fmt).lower() == "ts" else "hlsloop.py"
    return [sys.executable, "-u", os.path.join(ENGINE_DIR, script), url, user_agent, str(channel_id)]


def _default_stream_url(provider, line, stream_id):
    from app.providers import stream_url  # lazy: no import-time dependency
    return stream_url(provider, line, stream_id)


_REDACT = [
    (re.compile(r"(/(?:live|hls|movie|series|timeshift)/)[^/\s]+/[^/\s]+/"), r"\1********/********/"),
    # The short Xtream form http://host:port/<user>/<pass>/<id>.ts that M3U playlists often use.
    (re.compile(r"(https?://[^/\s]+/)(?!(?:dvr|api|devices|providers|internal|stream|output|tms)/)[^/\s?]+/[^/\s?]+/"
                r"(\d+(?:\.(?:ts|m3u8))?)(?=[\s?'\")]|$)"), r"\1********/********/\2"),
    # TheSportsDB v1 carries the API key in the URL path.
    (re.compile(r"(thesportsdb\.com/api/v1/json/)[^/\s]+/"), r"\1********/"),
    (re.compile(r"((?:username|user|password|pass|pwd|token|api_key|apikey|license_key)=)[^&\s'\")]+", re.I), r"\1********"),
    # Signed session tokens inside URL paths (/play/hls/eyJ.../...): they carry the line id and client IP.
    # Also after = or # (any query key, a fragment); whatever follows it (/index.m3u8, .m3u8, a colon or comma in
    # a log line), the token alone is masked.
    (re.compile(r"(?<=[/=#])eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]+){0,2}(?![A-Za-z0-9_-])"), "********"),
    (re.compile(r"(?<=/)[A-Za-z0-9_-]{48,}(?:\.[A-Za-z0-9_-]{16,}){0,2}(?=[/?\s\x27\")]|$)"), "********"),
    # CDN segment URLs carry a session token as a short query key (?t=..., &s=..., &e=...), and coax's own stream
    # addresses their media token (clientapi.mint).
    (re.compile(r"([?&](?:t|s|e|sig|st|hash|key|auth|session|jwt)=)[^&\s'\")]+"), r"\1********"),
]
_SECRETS = []      # every configured line username and password, longest first (set by Hub._config)
_SECRETS_FROM = [None]


def _learn_secrets(cfg):
    if cfg is _SECRETS_FROM[0]:
        return
    found = set()
    for provider in cfg.get("providers") or []:
        for line in provider.get("lines") or []:
            for key in ("username", "password"):
                value = str((line or {}).get(key) or "")
                if len(value) >= 6:   # shorter values would mask ordinary numbers and words
                    found.add(value)
        for key in ("m3u_url", "xmltv_url"):   # an M3U provider's login can be in its address only
            for value in (v for pair in _url_logins(str(provider.get(key) or "")) for v in pair):
                if len(value) >= 6:
                    found.update((value, urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value)))
    value = str((cfg.get("mail") or {}).get("password") or "")
    if len(value) >= 6:
        found.add(value)
    value = str(cfg.get("thesportsdb_key") or "")
    if len(value) >= 6:   # as for logins; a shorter key is still masked in its URL (the pattern above)
        found.add(value)
    for key in ("api_token", "tunnel_token"):   # the Cloudflare API token and the tunnel's own secret
        value = str((cfg.get("tunnel") or {}).get(key) or "")
        if len(value) >= 6:
            found.add(value)
    # Media-server and egress-endpoint keys (Dec 2026 review): a Jellyfin/Emby api_key or an endpoint's
    # api_key/license_key in a logged URL passed both masks before.
    for dest, keys in (("jellyfin", ("api_key", "token")), ("emby", ("api_key",))):
        for key in keys:
            value = str((cfg.get(dest) or {}).get(key) or "")
            if len(value) >= 6:
                found.add(value)
    for endpoint in (cfg.get("egress") or {}).get("endpoints") or []:
        for key in ("api_key", "license_key"):
            value = str((endpoint or {}).get(key) or "")
            if len(value) >= 6:
                found.add(value)
    _SECRETS[:] = sorted(found, key=len, reverse=True)
    _SECRETS_FROM[0] = cfg


def _redact(text):
    """Hide provider usernames and passwords in log text (stream, API and guide URLs carry them)."""
    for pattern, repl in _REDACT:
        text = pattern.sub(repl, text)
    for secret in list(_SECRETS):
        if secret in text:
            text = text.replace(secret, "********")
    return text


def _r(p):
    return re.compile(p, re.I)


# Engine log line -> (kind, level, plain-English text) for the Status page timeline.
EVENT_RULES = [
    (_r(r"switching to stream (\d+) of (\d+)"), "failover", "warn",
     lambda m: "Switched to stream %s of %s" % (m.group(1), m.group(2))),
    (_r(r"offline placeholder"), "placeholder", "warn", "Provider showed an offline placeholder; avoiding it"),
    (_r(r"stream is DRM-protected \(([^)]*)\)"), "drm", "warn",
     lambda m: "Stream is DRM-protected (%s)" % m.group(1)),
    (_r(r"audio and video are ([\d.]+)s apart"), "avsync", "warn",
     lambda m: "Audio and video %ss apart in this feed; held back" % m.group(1)),
    (_r(r"audio and video back in step"), "avsync", "ok", "Audio and video back in step"),
    (_r(r"provider restarted the channel"), "rejoin", "warn", "Provider restarted the channel; rejoined at live"),
    (_r(r"timeline jumped ([\d.]+)s"), "rejoin", "warn", lambda m: "Timeline jumped %ss; re-synced" % m.group(1)),
    (_r(r"continuing on the new stream timeline seamlessly"), "rejoin", "ok", "Joined the new stream seamlessly"),
    (_r(r"playing 3 percent slower"), "speed", "warn",
     lambda m: "Reserve low; playing 3% slower to rebuild it"),
    (_r(r"back to real speed"), "speed", "ok", "Reserve rebuilt; back to real speed"),
    (_r(r"reserve:? empty"), "reserve", "bad", "Reserve empty; picture now arrives only as fast as the provider sends it"),
    (_r(r"reserve:? refilled to (\d+)s"), "reserve", "ok", lambda m: "Reserve refilled to %ss" % m.group(1)),
    (_r(r"playlist stale (\d+)s"), "stall", "info", lambda m: "Provider playlist stalled %ss; covered by the reserve" % m.group(1)),
    (_r(r"catching up (\d+) segments"), "stall", "info", lambda m: "Caught up %s late segments" % m.group(1)),
    (_r(r"playlist error \(([^)]{0,60})"), "error", "warn", lambda m: "Provider error: %s" % m.group(1)),
    (_r(r"stream error \(([^)]{0,60})"), "error", "warn", lambda m: "Stream error: %s" % m.group(1)),
    (_r(r"(stream|backup stream) (\d+) of (\d+) (failed|is not answering)"), "error", "warn",
     lambda m: "Stream %s of %s %s; skipping it for a while" % (m.group(2), m.group(3), m.group(4))),
    (_r(r"sending keepalive packets"), "keepalive", "warn", "No new video; kept the connection alive"),
    (_r(r"video flowing again after ([\d.]+)s"), "keepalive", "ok", lambda m: "Video back after %ss" % m.group(1)),
    (_r(r"skipped segment"), "stall", "warn", "Skipped a broken segment"),
    (_r(r"lost (\d+) segments that left"), "stall", "warn",
     lambda m: "Lost %s segments the provider dropped before coax got them; timeline kept continuous" % m.group(1)),
    (_r(r"recording: (.+) extended by (\d+)s"), "recording", "ok",
     lambda m: "Recording %s extended by %ss" % (m.group(1)[:40], m.group(2))),
    (_r(r"viewer buffer: (\d+) viewers"), "viewers", "info", lambda m: "%s viewers; new viewer given a head start" % m.group(1)),
    (_r(r"the viewer's connection is slow; now (.+)$"), "speed", "warn",
     lambda m: "The viewer's connection could not keep up; now %s" % m.group(1)),
    (_r(r"the quality limit changed; now (.+)$"), "speed", "info",
     lambda m: "The quality limit changed in Settings; now %s" % m.group(1)),
    (_r(r"the viewer's connection is keeping up; now (.+)$"), "speed", "ok",
     lambda m: "The viewer's connection keeps up; now %s" % m.group(1)),
    (_r(r"transcoding with (.+)$"), "transcode", "info", lambda m: "Transcoding with %s" % m.group(1)),
    (_r(r"resuming after an engine restart"), "restart", "info", "Resumed after an engine restart"),
]


# Logged once at the tune of a game channel whose game has not started: its source may not exist yet (a FastChannels
# event stream answers 503 until the start). The hub's own line, and worded to match nothing in PROBLEMS or
# EVENT_RULES (tests/test_sports_hub.py checks).
GAME_EARLY = "game starts at %s; its stream may not be up yet"


def _clock(cfg, epoch):
    """HH:MM in coax's zone."""
    try:
        import datetime
        from app.guide import events
        return datetime.datetime.fromtimestamp(epoch, events._zone(cfg)).strftime("%H:%M")
    except Exception:  # noqa: BLE001 - the time is only for the log line
        return time.strftime("%H:%M", time.localtime(epoch))


def _is_tuner(provider):
    from app.providers import tuners
    return (provider or {}).get("type") in tuners.TYPES


def _no_antenna(session, provider):
    """An antenna stream for a session playing without transcoding: it is always transcoded, and that change of format
    mid-stream can freeze the player."""
    return bool(session.had_video and not session.tc_preset and _is_tuner(provider))


def _shared_line(provider, line):
    """Whether a line takes another connection while in use: a tuner's, or a FastChannels line that is no DRM bridge."""
    if _is_tuner(provider):
        return True
    from app.providers import fastchannels
    return provider.get("type") == "fastchannels" and not fastchannels.is_bridge(line.get("id"))


def _tc_preset(cfg, provider, limit=None, as_sent=False):
    """The transcode preset a session on this provider plays with: the global preset when transcoding
    is on; else "1080p60" (the recommended preset) when the provider is an antenna tuner (MPEG-2) or has
    "Transcode on input" on, or the session a quality limit; else None (passthrough). as_sent: the player asked for
    the antenna's own MPEG-2. One decision, used at
    tune, at every spawn and on the Status card."""
    glob = str((cfg or {}).get("transcode") or "off").strip().lower()
    if glob != "off":
        return glob
    return "1080p60" if limit or (_is_tuner(provider) and not as_sent) or (provider or {}).get("transcode_input") is True else None


def _is_uhd(provider_id, stream):
    """Check the ref's name and group for 4K/UHD, then the catalog if either field is missing.
    Fail-soft: a name that cannot be read is not 4K, so nothing is ever skipped for want of a lookup.
    The one definition is app.sports.match.is_uhd, shared with the sports matcher."""
    try:
        from app.sports.match import is_uhd
        if is_uhd(stream):
            return True
        if stream.get("name") and stream.get("group"):
            return False
        from app.providers import catalog
        return is_uhd(catalog.find_stream(provider_id, stream.get("stream_id")) or {})
    except Exception:  # noqa: BLE001
        return False


def _group(provider_id, stream):
    """The stream's provider group: the ref's own, else the catalog's. "" when neither says (fail-soft)."""
    try:
        if stream.get("group"):
            return str(stream["group"])
        from app.providers import catalog
        return str((catalog.find_stream(provider_id, stream.get("stream_id")) or {}).get("group") or "")
    except Exception:  # noqa: BLE001
        return ""


def _provider_rank(provider):
    """tuners.rank, which the Channels DVR playlist shares."""
    from app.providers import tuners
    return tuners.rank(provider)


def _stream_rank(channel_cfg, provider):
    from app.providers import tuners
    return tuners.stream_rank(channel_cfg, provider)


def _int(value, default=0):
    if isinstance(value, bool):
        return default
    if isinstance(value, str) and len(value.strip()) > 19:
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def channel_of(cfg, uuid=None, id=None):
    """The channel with this uuid or id: from config, else the live game channel (app/sports/channels.py; never in
    config). Only a uuid or id config does not have reads the game channel file. None when neither has it.
    Its streams are on the path in use (tuners.route): a copy, never to be saved."""
    field, value = ("uuid", uuid) if uuid is not None else ("id", id)
    value = str(value)
    ch = next((c for c in cfg.get("channels") or [] if str(c.get(field)) == value), None)
    if ch is None:
        try:
            from app.sports import channels as games
            ch = games.find(cfg, **{field: value})
        except Exception:  # noqa: BLE001 - an unreadable pool reads as no game channel
            log.exception("hub: could not read the game channels")
    return _routed(cfg, ch)


def _routed(cfg, ch):
    if ch is None or not ch.get("streams"):
        return ch
    from app.providers import tuners
    return dict(ch, streams=tuners.route(cfg, ch["streams"]))


def _enabled(ch):
    """{(provider id, stream id)} of a channel's enabled streams."""
    return {(str(r.get("provider")), str(r.get("stream_id"))) for r in ch.get("streams") or [] if not r.get("disabled")}


class Recovery:
    """Session observations. Only the shared buffer can confirm program output."""

    fields = ("covered_stalls", "covered_seconds", "reserve_exhaustions", "failovers",
              "minimum_reserve_seconds", "recoveries")

    def __init__(self, session):
        self.session = session
        self.owner, self.name = session.channel_id, session.name
        self.id = os.urandom(16).hex()
        self.lock = threading.Lock()
        self.waiting = None
        self.clock = self.pending = self.interval = None
        self.sequence = self.seconds = 0
        self.depleted_at = self.primed = None
        self.totals = dict.fromkeys(self.fields)
        self.sampled_reserve = False
        self.confirmed = session.cur_key
        self.producer = self.playing = self.first_video = None
        self.last = self.since = self.gap = None
        self.empty = self.interrupted = False

    def snapshot(self):
        with self.lock:
            return self.totals.copy()

    def manual(self, key):
        with self.lock:
            self.confirmed = key
            self.pending = self.clock = None
            self.producer = self.playing = self.last = self.gap = None

    def current(self, proc, key, *, filler=False):
        s = self.session
        return ((proc is not None or filler) and proc is s.proc and key == s.cur_key
                and not (s.closed or s.switch_msg))

    def output(self, proc, key, now, video):
        with self.lock:
            if not self.current(proc, key, filler=not video):
                return
            if video and self.waiting and self.waiting[0] is proc:
                return
            if self.producer != (proc, key):
                self.producer = (proc, key)
                self.pending = self.interval = self.depleted_at = None
                # Video must stabilize on one producer. Filler can continue through restart waits.
                self.playing = self.since = None
            if not video:
                self.pending = None
                # Require repeated observations of filler. A slow viewer can stop
                # pulling entirely, so a gap between two reads proves nothing.
                if self.gap is None or self.last is None or now - self.last > share.FRESH:
                    self.gap = now
                elif now - self.gap >= SCREEN_AFTER and self.totals["recoveries"] is not None:
                    self.interrupted = True
                self.last = now
                self.since = None
                return
            if self.since is None or self.last is None or now - self.last > share.FRESH:
                self.since = now
                self.pending = None
            if self.playing is None:
                self.first_video = now
            self.playing = (proc, key)
            self.last, self.gap = now, None
            if self.totals["recoveries"] is None:
                self.totals.update(recoveries=0, failovers=0, reserve_exhaustions=0)
            if now - self.since >= RETURN_SECONDS:
                if self.clock and self.clock[:2] == self.producer:
                    if self.totals["covered_stalls"] is None:
                        self.totals.update(covered_stalls=0, covered_seconds=0.0)
                    if self.pending and now >= self.pending[1]:
                        self._cover(*self.pending)
                        self.pending = None
                if key != self.confirmed:
                    self.totals["failovers"] += 1
                    self.confirmed = key
                if self.interrupted:
                    self.totals["recoveries"] += 1
                    self.interrupted = False

    def _cover(self, start, end):
        # Completed intervals arrive in end-time order on one stderr pipe.
        if self.totals["covered_stalls"] is None:
            self.totals.update(covered_stalls=0, covered_seconds=0.0)
        if self.interval and start < self.interval[1]:
            start = min(start, self.interval[0])
            end = max(end, self.interval[1])
            self.seconds -= self.interval[1] - self.interval[0]
        else:
            self.totals["covered_stalls"] += 1
        self.interval = start, end
        self.seconds += end - start
        self.totals["covered_seconds"] = round(self.seconds, 1)

    def _minimum(self, value):
        low = self.totals["minimum_reserve_seconds"]
        if low is None or value < low:
            self.totals["minimum_reserve_seconds"] = value

    def input_event(self, proc, key, line):
        if line.startswith("@reserve "):
            sample = re.fullmatch(r"@reserve (\d{1,10}) (\d{1,12}\.\d{6}) (\d{1,8}\.\d{3})", line)
            if not sample:
                return
            revision, measured, value = int(sample[1]), float(sample[2]), float(sample[3])
            with self.lock:
                # A beat may carry the preceding second's low. Exclude startup,
                # but keep measuring while the reserve drains during filler.
                if (self.current(proc, key) and self.clock == (proc, key, revision)
                        and self.playing == (proc, key)
                        and self.first_video <= measured <= self.last + share.FRESH):
                    self.sampled_reserve = True
                    self._minimum(value)
            return
        boundary = re.fullmatch(r"@(handoff|output) (\d{1,10})", line)
        if boundary:
            with self.lock:
                if not self.current(proc, key):
                    return
                source = proc, int(boundary[2])
                if boundary[1] == "handoff":
                    # The fetcher changes cur_key before the writer drains
                    # the old queue. Wait for this revision at the output.
                    self.waiting = source
                    self.producer = self.playing = self.pending = self.clock = None
                    # Keep any ongoing filler interval across source attempts.
                    self.since = None
                elif self.waiting == source:
                    self.waiting = None
            return
        if line == "@refilled":
            with self.lock:
                if self.current(proc, key):
                    self.empty = False
            return
        if line == "@primed":
            with self.lock:
                if self.current(proc, key) and self.primed is not proc:
                    self.primed = proc
                    self.empty = False
            return
        m = re.fullmatch(r"@input (\d{1,10}) (\d{1,10}) (\d{1,12}\.\d{6}) (\d{1,12}\.\d{6}) (\d{1,8}\.\d{3})", line)
        if not m:
            return
        revision, seq = int(m[1]), int(m[2])
        start, end, queued = map(float, m.groups()[2:])
        with self.lock:
            if not self.current(proc, key):
                return
            clock = proc, key, revision
            if seq == 1 and start == end:
                if self.clock and self.clock[0] is proc and revision <= self.clock[2]:
                    return
                self.clock, self.sequence = clock, seq
                self.pending = self.interval = None
                return
            if self.clock != clock or seq <= self.sequence:
                return
            self.sequence = seq
            if (self.playing != (proc, key) or self.since is None or self.since > start
                    or end <= start or queued <= 0 or self.empty
                    or (self.depleted_at is not None and self.depleted_at >= start)):
                return
            if not self.sampled_reserve:
                self._minimum(queued)
            # Require a video sample on both sides. A delayed stderr reader
            # may already have the second sample available.
            if self.last >= end and self.last - self.since >= RETURN_SECONDS:
                self._cover(start, end)
            else:
                if self.pending and start < self.pending[1]:
                    start = min(start, self.pending[0])
                self.pending = start, end

    def reserve(self, proc, key, line):
        line = line.removeprefix("[tsloop stream] ")
        if line.startswith("[hlsloop stream] "):
            line = line.removeprefix("[hlsloop stream] ")
            if line.startswith("reserve: empty"):  # low warning, writer confirms depletion
                return
        # Viewer buffer messages project a target after changing the lead.
        if not line.startswith(("status:", "playlist stale ", "reserve empty", "reserve: empty",
                                "reserve back to ", "reserve: refilled to ", "reserve refilled to ")):
            return
        match = re.search(r"\breserve:? (empty\b|(refilled to |back to |down to )?(\d{1,6})s\b)", line)
        if not match:
            return
        with self.lock:
            if not self.current(proc, key) or self.playing != (proc, key):
                return
            value = int(match[3] or 0)
            if match[1] == "empty":
                if not self.empty:
                    self.totals["reserve_exhaustions"] += 1
                self.empty = True
                self.depleted_at = time.monotonic()
                self.pending = None
            elif value and (match[2] in ("refilled to ", "back to ") or "status:" in line):
                self.empty = False
            # Older reports round seconds or omit client lead. Only a confirmed
            # exhaustion can override the writer's more precise observations.
            if not self.sampled_reserve or match[1] == "empty":
                self._minimum(value)


class Session:
    """One playing stream: one engine process holding one line slot, for its viewers (app/share.py)."""

    def __init__(self, hub, channel_cfg, provider, line, stream, url, client_ip, user_agent):
        self.hub = hub
        self.channel_id = channel_cfg.get("id")
        self.uuid = channel_cfg.get("uuid")
        self.name = channel_cfg.get("name") or str(self.channel_id)
        self.game = channel_cfg.get("game")     # a game channel's game, kept for the Status card after it ends
        self.provider_id = provider.get("id")
        self.provider_name = provider.get("name") or provider.get("id")
        self.provider_type = provider.get("type")
        self.line_id = line.get("id")
        self.line_name = line.get("name") or line.get("id")
        self.stream_id = str(stream.get("stream_id"))
        self.fmt = provider.get("format") or "hls"
        self.engine_ua = USER_AGENT
        self.url = url
        self.client_ip = client_ip
        self.user_agent = user_agent
        self.started_at = time.time()
        self.bytes_out = 0
        self.restarts = []          # monotonic times of engine restarts
        self.encoder = None         # "Intel/AMD graphics (VAAPI)", "NVIDIA graphics (NVENC)", "the CPU ..."
        self.slow = False           # engine is playing 3% slower to refill its reserve
        self.slow_since = None
        self.reserve = None         # seconds of reserve from the engine's last status/refill line
        self.reserve_empty = False  # engine says video only arrives as fast as the provider sends it
        self.events = collections.deque(maxlen=60)  # what the engine corrected, newest last
        self.stream_no = 1          # which of the channel's streams is playing (1 = main)
        self.fresh = False          # next engine starts a stream chosen by hand (no stream state carried over)
        self.switch_msg = None      # why the engine is being restarted on another stream
        self.input_tracks = 1       # how many audio tracks it has
        self.input_fmt = {}         # what the provider sends on the stream playing now ("video", "audio")
        self.extra_slots = []       # (provider_id, line_id) held for backups on other providers
        self.drop_after_kill = []   # slots a hand switch gave up; released once the old engine is dead
        self.cur_key = (provider.get("id"), str(stream.get("stream_id")))  # the stream playing now
        self.degraded = False       # last 10-minute status showed repeated failovers or long keepalive
        self.stuck_on = None        # the stream the engine last said it stays on for lack of a backup
        self.drm_mark = None        # the thread that marks a stream found DRM, see Hub._mark_drm
        self.stuck_free = False     # the engine said the failure it stays on for is not the stream's fault
        self.dead_retunes = 0       # retunes in a row without real video
        self.spawns = 0
        self._pos = 0               # bytes sent mod 188, so injected null packets stay aligned
        self.client_gone = None     # set by the server: callable, True once the DVR closed the connection
        self.had_video = False      # real video has reached the DVR at least once
        self.video_proc = None      # the engine whose video did last
        self.locking = False        # when the engine failed over, until the new stream's video is described or has lasted
        self.hand_picked = False    # the stream playing was chosen with Switch: not left for signal errors
        self.signal_wait = 0.0      # monotonic time until which signal errors are not acted on again
        self.stuck_again = None     # (charge, stream, engine) of a stuck-engine call that arrived during a signal check
        self.no_video = 0.0         # seconds the engine has sent none; not the time the DVR takes to read
        self.tc_preset = _tc_preset(hub._config(), provider)   # the preset this session's engine transcodes with (None = passthrough)
        self.as_sent = False        # the player decodes MPEG-2 itself, see play_as_sent
        self.transcoded = False     # whether the newest engine transcodes; tc_preset can already be the next one's
        self.limit = None           # LimitedEngine's (max height, max kbps), 0 for one not set
        self.hls_viewers = {}       # HLS quality-limit request to last request time
        self.hls_devices = {}       # device id to last request for this HLS clock, under the hub lock
        self.quality = None         # with a limit: the step the engine last said it sends, "720p60, 4.5 Mbps"
        self.spawned_at = self.tuned_at = time.monotonic()
        self.instance = 0           # 0 for the first session of this channel, 1 for a second one, ...
        self.engine_was = None      # (channel id, instance) its engine keeps, once another channel took the session over
        self.history_lock = threading.Lock()  # order periodic and final rows across handoffs
        self.recovery = Recovery(self) if type(self) is Session else None
        self.share = share.Share(self)
        self.hls_snapshot = None  # cached while spawn time, engine file identity and shared ad timeline match
        self.proc = None
        self.screen = None          # the message shown in place of the video (app/screen.py)
        self.retune = False         # the message says to tune again (Hub._explain)
        self.screen_failed = False  # it could not be made: null packets, as without it
        self.out_end = None         # where the message ended on the output's clock, for the next engine
        self.head = bytearray()     # the first output of the newest engine with video, and the newest output:
        self.tail = bytearray()     # the format and the clock the message goes on with
        self.why = (0, "", 0.0)     # (how telling, sentence, when) of the newest failure, see screen.reason
        self.clock = None           # the newest timestamp the tail no longer holds
        self.stuck_at = None        # when the engine last said it has no video and no other stream; None once it has
        self.moved_at = 0.0         # when the engine last went to another stream
        self.recording = None       # Channels DVR records this channel: no message, which it would record. None: not known yet
        self.back_at = self.back_since = 0.0    # video again under the message of a failed tune: its last and first time
        self.closed = False
        self.reading = False       # a thread is inside os.read on proc.stdout
        self.egress_socks = None   # SOCKS address the playing stream leaves by (None = direct)
        # The route decided for `provider_id` at the tune or the last hand switch. `egress_socks` follows an engine
        # failover onto another provider's stream; this stays, so a failover back to this provider uses its own.
        self.home_socks = None
        self.egress_name = "direct"
        self.on_air = False        # True between the tune and the end of the session: a live stream on this route
        self._lock = threading.Lock()  # guards proc and closed

    def play_as_sent(self):
        """An app of coax decodes the antenna's MPEG-2 itself: pass it through, before the engine starts. Transcode in
        Settings still wins."""
        self.as_sent = True
        provider = self.hub._providers(self.hub._config()).get(self.provider_id)
        self.tc_preset = _tc_preset(self.hub._config(), provider, None, True)

    @property
    def engine(self):
        """(channel id, instance) its engine runs as: the names of its state files, and what it asks coax about."""
        return self.engine_was or (self.channel_id, self.instance)

    # -- engine process ---------------------------------------------------------

    def _spawn(self):
        cmd = self.hub._engine_command(self.fmt, self.url, self.engine_ua, self.engine[0])
        self.stuck_at = None    # the old engine's word, not the new one's
        env = dict(os.environ)
        env["COAX_PORT"] = str(self.hub._port())
        # The transcode decision for this spawn: the global preset, or the tuned provider's
        # "Transcode on input" (1080p60) when the global setting is off. Resolved fresh so a hand
        # switch to another provider re-decides; the engine reads it over the config file's preset.
        cfg_now = self.hub._config()
        prov_now = next((p for p in cfg_now.get("providers") or [] if str(p.get("id")) == str(self.provider_id)), None)
        env["COAX_FASTCHANNELS"] = "1" if (prov_now or {}).get("type") == "fastchannels" else ""
        preset = _tc_preset(cfg_now, prov_now or {}, self.limit, self.as_sent)
        # A player that has had transcoded video keeps getting it: a format change mid-stream can freeze it.
        self.tc_preset = preset or (self.tc_preset if self.had_video else None)
        self.transcoded = bool(self.tc_preset)
        if not self.transcoded:
            self.encoder = None
        if self.tc_preset:
            env["COAX_TRANSCODE"] = self.tc_preset
        else:
            env.pop("COAX_TRANSCODE", None)
        env.pop("COAX_ADAPT", None)
        env.pop("COAX_NO_AV1", None)
        looks = getattr(self, "hls_last_seen", None) is None and not isinstance(self, (WatchSession, LimitedEngine))   # they convert for themselves
        if looks and not _tc_preset(cfg_now, dict(prov_now or {}, type="")):
            env["COAX_NO_AV1"] = "1"        # too much work to convert, unless Settings say to: not for an antenna or a limit
        if looks and not self.tc_preset and not self.had_video:
            env["COAX_ADAPT"] = "1080p60"   # should the stream turn out to be in a format players cannot decode
        if self.limit:
            env["COAX_LIMIT"] = quality.text(*self.limit)
        else:
            env.pop("COAX_LIMIT", None)
        # Two DVR connections can run the same channel at once; keep their engine state files
        # apart. The first session keeps the plain names (so files do not pile up in /tmp).
        env["COAX_SESSION"] = "~%d" % self.engine[1] if self.engine[1] else ""
        if self.spawns:
            env["COAX_RESTART"] = "1"   # resume from the previous engine's state even if it is a little old
        else:
            env.pop("COAX_RESTART", None)
        if self.fresh:
            env["COAX_NEWSTREAM"] = "1"
        else:
            env.pop("COAX_NEWSTREAM", None)
        # The egress endpoint this stream was tuned on. Kept for the whole life of the session: a provider's
        # session, redirects and cached segments belong to the address the tune happened on, so a measurement
        # never moves a playing stream (app/egress.py decides at tune time).
        proxy = self.egress_socks
        if proxy:
            env["COAX_PROXY"] = proxy
        else:
            env.pop("COAX_PROXY", None)
        # The route of the stream this session tuned, which the engine falls back to even when coax leaves that
        # stream out of its backup list (blocked, say): without it a failback kept the last backup's route.
        env["COAX_HOME_PROXY"] = self.home_socks or ""
        # Opted-in direct-HLS lineup: the loop also stores fetched segments (COAX_SEGSTORE) so
        # the server can answer /stream/<uuid>.m3u8 from them. The store is per session instance
        # (mirroring COAX_SESSION's ~N): two sessions of one channel can tune different feeds, so
        # a shared directory (and its fixed .tmp names) would let them overwrite each other's
        # segments. Store writes are best-effort and never disturb the reserve/lead pacing;
        # without the env the loop behaves exactly as before.
        # Only a session that serves HLS (hub.hls_session marks it): in store mode the engine writes no
        # MPEG-TS, so a /stream/<uuid>.ts tune of the same channel (another lineup, the HDHomeRun or
        # Xtream output) would get no video.
        if getattr(self, "hls_last_seen", None) is not None:
            env["COAX_HLS_SERVE"] = "1"
            env["COAX_SEGSTORE"] = self.hub.segstore_dir(self.uuid, self.instance)
        else:
            env.pop("COAX_HLS_SERVE", None)
            env.pop("COAX_SEGSTORE", None)
        if self.out_end is not None:
            env["COAX_OUT_END"] = "%.3f" % self.out_end
        else:
            env.pop("COAX_OUT_END", None)
        self.fresh = self.locking = False
        self.spawns += 1
        self.spawned_at = time.monotonic()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if self.limit else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True, bufsize=0, env=env)
        self.proc = proc   # before its log reader starts: _pump_stderr only acts on the current process's lines
        threading.Thread(target=self._pump_stderr, args=(proc,), daemon=True,
                         name="coax-log-%s" % self.channel_id).start()
        return proc

    def _pump_stderr(self, proc):
        try:
            for raw in iter(proc.stderr.readline, b""):
                decoded = raw.decode("utf-8", "replace").rstrip()
                if decoded:
                    # Control fields are parsed from the UNMASKED line (CodeRabbit review, PR #43): a learned
                    # secret that happens to be a substring of a control phrase ("stream" in "switching to
                    # stream") must not hide the failover from _watch. Masking applies only to logged/shown text.
                    # A superseded engine's buffered lines must not drive the successor session: only
                    # the still-current process's lines run control actions (the line is still logged).
                    if decoded.startswith(("[hlsloop stream] @", "[tsloop stream] @")):
                        if self.recovery and proc is self.proc:
                            event = decoded.split("] ", 1)[1]
                            if event == "@depleted":
                                self.recovery.reserve(proc, self.cur_key, "reserve empty")
                            else:
                                self.recovery.input_event(proc, self.cur_key, event)
                        continue
                    if proc is self.proc:
                        if self.recovery and "reserve" in decoded:
                            self.recovery.reserve(proc, self.cur_key, decoded)
                        self._watch(decoded)
                    line = _redact(decoded)
                    log.info("[%s] %s", self.name, self.hub._label(decoded, line))
        except Exception:  # noqa: BLE001
            log.exception("[%s] reading the engine's log stopped", self.name)
        finally:
            try:
                proc.stderr.close()
            except Exception:  # noqa: BLE001
                pass

    def event(self, kind, text, level="info"):
        self.events.append({"t": time.time(), "kind": kind, "text": text, "level": level})

    def _readings_start_over(self):
        if self.hub.signals is not None:
            self.hub.signals.restart_of(*self.cur_key)

    def _note_format(self, line):
        """The provider's format and the encoder, from the engine's "provider format:" and "transcoding with" lines."""
        m = re.search(r"provider format: (\{.*\})$", line)
        if m:
            try:
                # A later line may carry only the audio (the provider switched format, say a stereo ad): merge it.
                said = json.loads(m.group(1))
                self.input_fmt = dict(self.input_fmt or {}, **{k: str(v) for k, v in said.items() if k in ("video", "audio")})
                if "video" in said:
                    if self.locking:
                        self._readings_start_over()
                    self.locking = False
                    self.input_tracks = _int(said.get("tracks")) or 1
            except ValueError:
                pass
        m = re.search(r"transcoding with (.+)$", line)
        if m:
            self.encoder = m.group(1).strip()
        if line.endswith("which many players cannot decode; starting again with transcoding"):
            self.tc_preset, self.transcoded = "1080p60", True      # the engine did it itself, before its first video
        m = re.search(r"\] quality: (.+)$", line)
        if m:
            self.quality = m.group(1)

    def _watch(self, line):
        """Pick transcode and real-time state out of the engine's log lines (display only)."""
        for pattern, kind, level, fmt in EVENT_RULES:
            m = pattern.search(line)
            if m:
                try:
                    text = fmt(m) if callable(fmt) else fmt
                except Exception:  # noqa: BLE001
                    text = line
                # The timeline lists corrections only: the transcode state has its own pill, and a short gap
                # while a freshly started engine gets its first video out is startup, not a correction.
                startup = kind == "keepalive" and time.monotonic() - self.spawned_at < STARTUP_GRACE
                if kind != "transcode" and not startup:
                    # `line` is unmasked here (control parsing above); the timeline text is shown and kept, so mask it.
                    self.event(kind, _redact(self.hub._label(line, text)), level)
                if kind == "failover":
                    self.input_fmt = {}
                    self.locking, self.hand_picked = time.monotonic(), False
                    try:
                        self.stream_no = int(m.group(1))
                    except (IndexError, ValueError, TypeError):
                        pass
                break
        for pattern, kind in PROBLEMS:
            if pattern.search(line):
                key = self.cur_key
                if kind == "drm":
                    # Only the stream the engine named, never a guess: an unknown ref (the map is cleared past 5000)
                    # blocks and marks nothing. The engine has already moved off the stream either way.
                    m = REF.search(line)
                    hit = self.hub._refs.get(m.group(1)) if m else None
                    if not hit:
                        break
                    key = (hit[0], hit[2])
                    from app.providers import fastchannels
                    if fastchannels.is_bridge(hit[1]):
                        kind = "bridge_drm"   # what a bridge itself sends is no channel to move to one
                    elif self.hub._mark_drm(key, self):
                        break   # it blocks the stream itself, unless a DRM bridge plays it
                self.hub._health("problem", self.channel_id, key, kind)
                break
        m = re.search(r"\] recording: Channels DVR is (not )?recording this channel$", line)
        if m:
            self.recording = not m.group(1)
        elif self.recording is None and re.search(r"\] viewer buffer: (?:off|waiting|Channels DVR not reachable)", line):
            self.recording = False      # not tuned by the Channels DVR in Settings, or no telling
        said = screenmod.reason(line)
        if said and (said[0] >= self.why[0] or time.monotonic() - self.why[2] > SCREEN_STUCK):
            self.why = said + (time.monotonic(),)
        if "switching to stream" in line:
            self.why, self.moved_at = (0, "", 0.0), time.monotonic()     # that was the stream it left
        if "] provider format: " in line:
            self.why = (0, "", 0.0)     # the stream answers now: an earlier refusal says nothing about it
        if line.endswith("this feed delivers new video, no longer stuck"):
            self.stuck_at = None
        # A tuner refusing before any video is busy, not dead (every tuner in use).
        refused = REFUSED in line
        ref = REF.search(line)
        if "failure is not held against it" in line or (refused and not ref and self.hub._tuner(self.cur_key[0])):
            self.stuck_free = True
        if "no backup stream" in line and "staying on this feed" in line:
            # The engine wants to fail over and has no stream left it can play itself: the hub may have one of the
            # other format (or, for MPEG-TS, on another route), which needs a new engine.
            self.stuck_on = failed = self.cur_key
            if "delivering" not in line:    # not a feed that is only slow
                self.stuck_at = time.monotonic()
            # "On this channel": the engine logged no failed line (that line charges a stream), so a switch charges it.
            charge = "on this channel" in line and not self.stuck_free
            self.stuck_free = False
            self.hub._engine_stuck(self, charge)
            self.hub._ask_fastchannels(self, failed)   # the only failure line of a channel without a backup
        m = ref
        if m:
            if "switching to stream" in line:
                self.hub._follow(self, m.group(1))
            elif re.search(r"\b(failed|is not answering)\b", line):
                # A failure during the provider's proxy errors is the line's hiccup, and a stream left for short
                # connections still delivers: try it last for a while, but do not count it in Smart Standby.
                hit = self.hub._refs.get(m.group(1))
                self.hub._note_bad(m.group(1), self, charge=not any(
                    p in line for p in ("during provider proxy errors", "after short connections", "(AV1 video is not supported)"))
                    and not (refused and hit and self.hub._tuner(hit[0])))
                if hit:
                    self.hub._ask_fastchannels(self, (hit[0], hit[2]))
                if "is not answering" in line and self.stuck_on == self.cur_key:
                    # The engine logs that it stays on its feed once per stall; a backup it was still trying (busy,
                    # or not reached yet) has now failed, so the hub looks again for a stream of the other engine.
                    self.hub._engine_stuck(self)
        if "status: " in line:
            self.hub._history(self, line)
            m = re.search(r"(\d+) (?:switches|failovers), (\d+)s keepalive", line)
            if m:
                self.degraded = int(m.group(1)) >= 2 or int(m.group(2)) >= 30
                if int(m.group(1)) == 0 and int(m.group(2)) < 10:
                    self.hub._health("good", self.channel_id, self.cur_key, 10)
        self._note_format(line)
        if "percent slower" in line:
            self.slow, self.slow_since = True, time.time()
        elif "back to real speed" in line:
            self.slow, self.slow_since = False, None
        if re.search(r"reserve:? empty", line):   # hlsloop says "reserve: empty", tsloop "reserve empty:"
            self.reserve_empty = True
        m = re.search(r"reserve(?::)? (?:refilled to |back to |down to )?(\d+)s", line)
        if m:
            self.reserve = int(m.group(1))
            if "refilled" in line or "back to" in line:
                self.reserve_empty = False
        m = re.search(r"status: .*?reserve (\d+)s", line)
        if m:
            self.reserve = int(m.group(1))
            self.reserve_empty = self.reserve < 2

    @staticmethod
    def _kill(proc, close_stdout=True):
        """Stop the engine and everything it started (ffmpeg), then reap it.

        close_stdout=False when another thread may still be reading the pipe; that
        thread closes it once its read returns (the dead process gives EOF)."""
        if proc is None:
            return
        for sig, wait in ((signal.SIGTERM, STOP_TIMEOUT), (signal.SIGKILL, STOP_TIMEOUT)):
            if proc.poll() is not None:
                break
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                continue
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # leftover children in the group
        except (ProcessLookupError, PermissionError):
            pass
        if close_stdout:
            try:
                proc.stdout.close()
            except Exception:  # noqa: BLE001
                pass

    def _backoff(self):
        now = time.monotonic()
        self.restarts = [t for t in self.restarts if now - t < RESTART_WINDOW]
        self.restarts.append(now)
        return min(RESTART_DELAY * 2 ** (len(self.restarts) - 1), BACKOFF_MAX)

    def _keepalive(self, gap=False):
        """Null packets for the DVR while no engine output is coming (only on a packet boundary, and
        only once video has flowed, so a fresh tune starts exactly as the engine sends it). In the wait
        between engines (gap) always: before video the engines send null packets too, and a silent
        backoff of up to BACKOFF_MAX would pass the DVR's watchdog."""
        if self._pos or not (self.had_video or gap):
            return b""
        return NUL_PKT * 7

    # -- the message on screen ------------------------------------------------------

    def _sent(self, chunk):
        """Counts what goes to the DVR."""
        self.bytes_out += len(chunk)
        self._pos = (self._pos + len(chunk)) % 188
        self.tail += chunk
        if len(self.tail) > 2 * SCREEN_TAIL:
            # Null packets can push the last timestamp out, those of a new engine without video yet too.
            if self.no_video >= SCREEN_AFTER or self.video_proc is not self.proc:
                self.clock = self._clock()
            del self.tail[:-SCREEN_TAIL]
        return chunk

    def _clock(self):
        """The newest timestamp sent, in seconds, or None."""
        end = screenmod.last_pts(self.tail)
        return self.clock if end is None else end

    def _screen_due(self):
        """The engine is stuck on a stream without video, and nothing else is about to play."""
        if (self.no_video < SCREEN_AFTER or self.screen_failed or self.recording or getattr(self, "auto_switching", False)
                or getattr(self, "hls_last_seen", None) is not None):
            return False
        now = time.monotonic()
        if self.recording is None and now - self.tuned_at < SCREEN_RECORDING:
            return False
        if self.stuck_at is not None and self.stuck_on == self.cur_key:
            return now - self.no_video - self.stuck_at < SCREEN_STUCK
        return (not self.had_video and min(self.no_video, now - self.moved_at) >= SCREEN_TUNE
                and self.why[0] >= 2 and now - self.why[2] < SCREEN_WHY and not self.hub._others(self))

    def _screen_why(self):
        return self.why[1] or "The source sent no video."

    def _screen_on(self):
        """Starts the message, on the output's clock and in its format."""
        end = self._clock() or 0.0
        why = self._screen_why()
        title = "This stream stopped" if self.had_video else "Channel failed to tune"
        try:
            shown = screenmod.Screen(title, "%s\n%s\nLooking for a backup source..." % (self.name, why),
                                      end + 0.1, screenmod.format_of(self.head))
        except Exception as exc:  # noqa: BLE001 - the stream goes on without it
            log.warning("[%s] the message could not be shown: %s", self.name, type(exc).__name__)
            self.screen_failed = True
            return
        with self._lock:
            if self.closed:
                shown.stop()
                return
            self.screen, self.retune = shown, False
        log.warning("[%s] no video for %.0fs; showing a message: %s", self.name, self.no_video, why)
        self.event("error", "No video; showing a message on screen: %s" % why, "warn")
        threading.Thread(target=self.hub._explain, args=(self, shown), daemon=True, name="coax-screen-%s" % self.channel_id).start()

    def _screen_off(self):
        """Ends the message. The next engine continues the output's clock from where it ended."""
        with self._lock:
            shown, self.screen = self.screen, None
        if shown is not None:
            shown.stop()
            end = self._clock()
            self.back_at = 0.0
            if end is not None:
                self.out_end = end + 0.1 - MUX_DELAY

    def _screen_read(self):
        """What the message has to send now, b"" for nothing."""
        shown = self.screen
        data = shown.read() if shown is not None else b""
        if data is None:
            if not self.closed and shown is self.screen:
                log.warning("[%s] the message on screen ended by itself", self.name)
                self._screen_off()
                self.screen_failed = True
            return b""
        return self._sent(data) if data else b""

    # -- the copy loop (ah4c copyFlush) -------------------------------------------

    def iter_bytes(self):
        """Yield engine output until the DVR leaves. Never ends on its own while the DVR is connected."""
        while True:
            with self._lock:
                if self.closed:
                    return
                if self.proc is None:
                    try:
                        self.proc = self._spawn()
                    except Exception as exc:  # noqa: BLE001
                        # End the stream; the caller's close() releases the slot.
                        log.error("[%s] cannot start the engine: %s", self.name, exc)
                        return
                proc = self.proc
                self.reading = True
            why = None
            started = time.monotonic()
            last_byte = last_video = None
            last_gone_check = 0.0
            pos = 0             # bytes this engine sent mod 188: not self._pos while the message is shown
            try:
                fd = proc.stdout.fileno()
                while True:
                    shown = self.screen
                    try:
                        ready = _readable([fd] + ([shown.fd] if shown else []), 1.0)
                    except (OSError, ValueError):
                        break
                    now = time.monotonic()
                    self.no_video = now - (last_video or started)
                    if shown is None and fd not in ready and self._screen_due():
                        self._screen_on()
                        shown = self.screen
                        if shown is not None and self._pos:   # finish the packet the engine left half-written
                            yield self._sent(b"\xff" * (188 - self._pos))
                    elif shown is not None and shown.fd in ready:
                        data = self._screen_read()
                        if data:
                            yield data
                    if shown is not None and (self.recording or self.screen is None):
                        # A recording gets the stream whatever its format. A message that ended by itself moved the clock
                        # on, so it takes a new engine too.
                        why = "back"
                        break
                    if fd not in ready:
                        if (shown is None or now - last_gone_check >= 1.0) and self._dvr_left():
                            return
                        if shown is not None and now - last_gone_check >= 1.0:
                            last_gone_check = now
                        if last_video is not None and now - last_byte >= STALL_TIMEOUT:
                            why = "frozen"
                            break
                        if now - (last_video or started) >= DEAD_TIMEOUT:
                            why = "dead"
                            break
                        if shown is None and now - (last_byte or started) >= 2:
                            ka = self._keepalive()
                            if ka:
                                yield ka
                        continue
                    try:
                        chunk = os.read(fd, READ_SIZE)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    last_byte = now
                    if shown is not None:
                        # The message stays until there is video again. That video is not sent: it is on the clock of
                        # before the message, so a new engine sends it again from the message's end. After a failed tune
                        # the player knows only the message's format, and another one can freeze it: the message says
                        # to retune instead.
                        if _has_video(chunk, pos):
                            if self.had_video:
                                why = "back"
                                break
                            if now - self.back_at > SCREEN_AFTER:
                                self.back_since = now
                            last_video = self.back_at = now
                        pos = (pos + len(chunk)) % 188
                        if now - (last_video or started) >= DEAD_TIMEOUT:
                            why = "dead"
                            break
                        continue
                    pos = (pos + len(chunk)) % 188
                    if (last_video is None or now - last_video >= 1.0) and now - last_gone_check >= 1.0:
                        last_gone_check = now
                        if not _has_video(chunk, self._pos) and self._dvr_left():
                            return
                    if (last_video is None or now - last_video >= 1.0) and _has_video(chunk, self._pos):
                        last_video = now
                        self.no_video = 0.0
                        self.had_video = True
                        if self.video_proc is not proc:
                            self._readings_start_over()   # what the tuner said while locking on does not count
                            self.video_proc = proc
                            self.head = bytearray()
                            self.out_end = None
                        if self.locking and now - self.locking >= LOCKED_AFTER:
                            self._readings_start_over()
                            self.locking = False
                        self.dead_retunes = 0
                    if self.video_proc is proc and len(self.head) < SCREEN_HEAD:
                        self.head += chunk
                    due = self._screen_due() and not _has_video(chunk, self._pos)    # video may have waited in the pipe
                    yield self._sent(chunk)
                    if due:
                        self._screen_on()
                        if self.screen is not None and self._pos:
                            yield self._sent(b"\xff" * (188 - self._pos))
                    if now - (last_video or started) >= DEAD_TIMEOUT:
                        why = "dead"
                        break
            finally:
                # Only the reading thread closes the pipe it reads.
                with self._lock:
                    self.reading = False
                try:
                    proc.stdout.close()
                except Exception:  # noqa: BLE001
                    pass
            if why is None:
                try:
                    code = proc.wait(timeout=STOP_TIMEOUT)
                except subprocess.TimeoutExpired:
                    code = "still running, killed"
            with self._lock:
                if self.closed:
                    return
            self._kill(proc)   # the old engine is gone before anything new connects
            with self._lock:
                if self.closed:
                    return
                self.proc = None
            moved = False
            hand = False
            if why == "back" or (self.switch_msg and self.had_video):     # else the message stays, as in the loop above
                self._screen_off()
            if why in ("frozen", "dead"):
                self._charge("frozen" if why == "frozen" else "novideo")
            if why == "frozen":
                log.warning("[%s] engine sent nothing for %.0fs; restarting it on the same line", self.name, STALL_TIMEOUT)
                self.event("restart", "Engine froze for %.0fs; restarted it" % STALL_TIMEOUT, "warn")
            elif why == "dead":
                self.dead_retunes += 1
                if self.dead_retunes % 2 == 0:
                    moved = self.hub._move_line(self)
                if moved:
                    log.warning("[%s] no video for %.0fs; retuning on line %s / %s", self.name, DEAD_TIMEOUT,
                                self.provider_name, self.line_name)
                    self.event("restart", "No video for %.0fs; retuned on %s" % (DEAD_TIMEOUT, self.line_name), "warn")
                else:
                    log.warning("[%s] no video for %.0fs; retuning with a fresh engine", self.name, DEAD_TIMEOUT)
                    self.event("restart", "No video for %.0fs; retuned with a fresh connection" % DEAD_TIMEOUT, "warn")
            elif why == "back" and not self.switch_msg:
                self.reserve, self.reserve_empty = None, False      # the stuck engine's, and it would keep new viewers out
                self.stuck_on = None    # or a new engine slow to start would bring the message back, and so on
                said = "a recording started" if self.recording else "it failed" if self.screen_failed else "video is back"
                if said == "video is back":
                    with self.hub._lock:
                        self.hub._bad.pop(self.hub._path(self.cur_key), None)
                log.info("[%s] %s; ending the message on screen", self.name, said)
                self.event("restart", "The message on screen ended: %s" % said)
                hand = True
            elif self.switch_msg:
                self.event("failover", self.switch_msg, "warn")
                hand = True   # chosen by hand, not a crash: start the new stream at once
            else:
                log.warning("[%s] engine exited (code %s); restarting it on the same line", self.name, code)
                self.event("restart", "Engine stopped (code %s); restarted on the same line" % code, "warn")
            self.switch_msg = None      # said, or overtaken by a freeze: never for a later crash
            if self._pos:   # finish the packet the old engine left half-written
                pad = b"\xff" * (188 - self._pos)
                self._pos = 0
                yield pad
            ka = b"" if self.screen else self._keepalive(gap=True)
            if ka:
                yield ka
            end = time.monotonic() + (0 if hand else self._backoff())
            while True:
                left = end - time.monotonic()
                if left <= 0 or self.closed:
                    break
                shown = self.screen
                if shown is not None:
                    _readable([shown.fd], min(1.0, left))
                    data = self._screen_read()
                    if data:
                        yield data
                        continue
                else:
                    time.sleep(min(1.0, left))
                if self._dvr_left():
                    return
                ka = b"" if self.screen else self._keepalive(gap=True) if left >= 1.0 and not self.closed else b""
                if ka:
                    yield ka

    def _charge(self, kind):
        self.hub._health("problem", self.channel_id, self.cur_key, kind)

    def _dvr_left(self):
        check = self.client_gone
        if check is None:
            return False
        try:
            return bool(check())
        except Exception:  # noqa: BLE001
            return False

    def close(self):
        """Kill the engine, then release the slot. Safe to call more than once."""
        with self._lock:
            if self.closed:
                return
            self.closed = True
            if self.recovery and (self.spawns or self.recovery.last is not None):
                self.hub._final_history(self)
            self.on_air = False        # no longer on a route, so downloads stop following it
            proc, self.proc = self.proc, None
            shown, self.screen = self.screen, None
            reading = self.reading
            key = self.cur_key
            lost = self.had_video and self.stuck_on == key and self.no_video >= LOST_VIDEO
        if lost:
            # The stream died and the engine had to stay on it (passthrough): the viewer's next tune tries it last
            # for a while instead of landing on it again. Not counted in Smart Standby.
            self.hub._keep_bad(key)
        if shown is not None:
            shown.stop()
        self._kill(proc, close_stdout=not reading)
        self.hub._release(self)
        log.info("[%s] %s disconnected after %.0fs, %d bytes%s", self.name, self.client_ip, time.time() - self.started_at,
                 self.bytes_out, "; line %s / %s released" % (self.provider_name, self.line_name) if self.line_id else "")


class LimitedEngine(Session):
    """The engine of one viewer with a quality limit. It reads that viewer's place in the shared stream from coax itself
    (/internal/viewers/<key>) and encodes it again for them alone: no provider connection, no line, and the stream and its
    other viewers never notice. The engine picks the step the viewer can keep up with (app/engine/quality.py).

    Its channel id is not a number, so it asks for no backups and extends no recording: the shared engine does. It is in
    no list of sessions, and what goes wrong with it is never held against a stream."""

    def __init__(self, viewer, limit, sound=None):
        """sound: what its player has had so far, [codec, channels, layout] as the engine names it (go_on)."""
        self.sound = sound
        hub, self.of, self.key = viewer.session.hub, viewer, os.urandom(16).hex()
        super().__init__(hub, {"id": "q" + self.key, "name": "%s, for %s" % (viewer.name, viewer.client_ip)},
                         {"name": "coax", "format": "ts"}, {}, {}, "http://127.0.0.1:%d/internal/viewers/%s" % (
                             hub._port(), self.key), viewer.client_ip, viewer.user_agent)
        self.state = "/tmp/tsloop-%s.json" % hashlib.md5(self.url.encode()).hexdigest()
        self.limit_to(limit)
        hub._limited[self.key] = viewer

    def limit_to(self, limit):
        self.limit = limit
        self.tc_preset = self.tc_preset or _tc_preset({}, None, limit)

    def relimit(self, limit):
        """The Settings changed while this plays: the engine takes another limit as it runs, and without one any step."""
        limit = limit or quality.OPEN
        with self._lock:
            if self.closed or limit == self.limit:
                return
            self.limit_to(limit)
            if self.proc is not None:
                try:
                    self.proc.stdin.write(quality.text(*limit).encode() + b"\n")
                except OSError:
                    pass     # it just died: the next one starts with the new limit
        log.info("[%s] the quality limit changed", self.name)

    def go_on(self, clock):
        """Start as the next engine of a connection that had the stream itself so far, up to this decode time: the player
        goes on with the same clock and the same decoders. Nothing to go on from before the first video."""
        if self.sound is None or clock is None:
            return
        with open(self.state, "w", encoding="utf-8") as f:       # an encoder told `to` starts 2.8 s later, its first frames earlier
            json.dump({"t": time.time(), "src": self.url, "dl": {}, "to": clock - 2.6, "aout": self.sound,
                       "lim": list(self.limit), "q": [0, 60, None]}, f)
        self.spawns = 1

    def _watch(self, line):
        self._note_format(line)
        if "the viewer's connection is" in line or "the quality limit changed" in line:
            for pattern, kind, level, fmt in EVENT_RULES:
                m = pattern.search(line)
                if m:
                    self.of.session.event(kind, "%s: %s" % (self.client_ip, fmt(m)), level)
                    break

    def _charge(self, kind):
        pass

    def _readings_start_over(self):
        pass

    def _screen_due(self):
        return False     # the shared stream shows the message, and it is encoded here like the rest

    def _dvr_left(self):
        return self.of.over() or self.of.gone()

    def close(self):
        super().close()
        self.hub._limited.pop(self.key, None)
        try:
            os.unlink(self.state)
        except OSError:
            pass


class WatchSession(Session):
    """A browser watch of one provider stream: the engine on one free line, with no channel.

    The engine gets a non-numeric channel id ("w1"), so it asks for no backups, extends no recording and checks no
    DVR join. The hub never restarts it, never sends keepalive, and never charges Smart Standby or writes stream
    history for it. It ends when its engine ends, after WATCH_NO_VIDEO without new video, or when it is stopped (by
    its viewer, or by a tune, line move or hand switch that needs its line). `reason` says why: "" while playing,
    then "no_video", "engine_ended", "taken" or "stopped"."""

    def __init__(self, hub, watch_id, name, provider, line, stream, url, client_ip, user_agent):
        super().__init__(hub, {"id": watch_id, "uuid": "", "name": "Watch: %s" % name}, provider, line, stream, url,
                         client_ip, user_agent)
        self.reason = ""
        self.claimed = False   # a tune is stopping it or waiting for it to stop (Hub._evict_watch)

    def _watch(self, line):
        """Only the encoder and the provider's format, for the Status page: no timeline, no health, no history."""
        self._note_format(line)

    def iter_bytes(self):
        """Yield engine output until the engine ends or sends no video for WATCH_NO_VIDEO. Then the watch stops."""
        why = "stopped"
        try:
            with self._lock:
                if self.closed:
                    return
                try:
                    self.proc = self._spawn()
                except Exception as exc:  # noqa: BLE001
                    log.error("[%s] cannot start the engine: %s", self.name, exc)
                    why = "engine_ended"
                    return
                proc = self.proc
                self.reading = True
            started = time.monotonic()
            last_video = None
            try:
                fd = proc.stdout.fileno()
                while True:
                    try:
                        ready = _readable([fd], min(1.0, WATCH_NO_VIDEO / 4))
                    except (OSError, ValueError):
                        why = "engine_ended"
                        break
                    now = time.monotonic()
                    if ready:
                        try:
                            chunk = os.read(fd, READ_SIZE)
                        except OSError:
                            chunk = b""
                        if not chunk:
                            why = "engine_ended"
                            break
                        if _has_video(chunk, self._pos):
                            last_video = now
                            self.had_video = True
                        self.bytes_out += len(chunk)
                        self._pos = (self._pos + len(chunk)) % 188
                        yield chunk
                    if now - (last_video or started) >= WATCH_NO_VIDEO:
                        why = "no_video"
                        break
            finally:
                with self._lock:
                    self.reading = False
                try:
                    proc.stdout.close()
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if why == "no_video":
                log.warning("[%s] no video for %.0fs; watch ended", self.name, WATCH_NO_VIDEO)
            elif why == "engine_ended" and not self.closed:
                log.warning("[%s] engine ended; watch ended", self.name)
            self.stop(why)

    def stop(self, reason="stopped"):
        """End the watch: kill the engine, then release the line. The first reason given is kept."""
        with self._lock:
            if not self.reason:
                self.reason = reason
        self.close()

    def close(self):
        with self._lock:
            if not self.reason:
                self.reason = "stopped"
        super().close()


class LineHold:
    """A line slot held by something that is not a stream (the egress probe). It sits in Hub._slots beside the
    Sessions, so tunes, catalog calls and the Status page count it like any stream."""

    def __init__(self, provider, line, name, stop):
        self.provider_id = provider.get("id")
        self.line_id = line.get("id")
        self.provider_name = provider.get("name") or self.provider_id
        self.line_name = line.get("name") or self.line_id
        self.line = line
        self.channel_id = None
        self.name = name
        self.stop = stop


@dataclass(frozen=True, kw_only=True)
class _BridgePlan:
    until: float
    channel_id: int
    feed: tuple[str, str]
    play: dict | None
    line_id: str
    session_id: int | None = None  # None reserves a new tune.
    pin: tuple[float, object] | None = None
    arrival: bool = True
    guard: Callable | None = None
    unmarked: bool = False


class Hub:
    BRIDGE_PLAN = 5
    BREAK_RETRIES = 60

    def __init__(self, get_config, stream_url=None, engine_command=None, stream_probe=None):
        self._get_config = get_config
        self._stream_url = stream_url or _default_stream_url
        self._engine_command = engine_command or default_engine_command
        self._probe_stream = stream_probe   # None: app.streamprobe.describe (a stream's format before a Switch)
        self._delivers = None               # None: app.streamprobe.delivers (a backup before a signal switch)
        self._lock = threading.Lock()   # guards _slots and _sessions (ah4c tunerLock)
        self._slots = {}                # (provider_id, line_id) -> [Session]
        self._sessions = []
        self._break_retries = {}  # viewer -> (play, last poll, feed, latest date, retries, stalled polls)
        self._bridge_checks = {}  # viewer -> latest check, including checks that yield no plan
        self._bridge_plans = {}  # viewer -> _BridgePlan
        self._arrivals = {}   # short gap between a player's bridge check and its first manifest or tune
        self._hls_ads = {}       # uuid -> (closed at, instance, store id, timeline), for warm restarts
        # [(key, name, provider id, stream id)] playing without a session: protected channels in the apps and recordings
        # of them. Set by server.App; called under _lock, so it never waits for the hub or a disk.
        self.outside = lambda: []
        self.port = None                # the port coax listens on; main may set it (else config)
        self._history_guard = threading.Lock()
        self._history_locks = weakref.WeakValueDictionary()
        self._writers_lock = threading.Lock()
        self._writers = set()
        self.history_dir = None         # default: <data dir>/cache/history
        self._refs = {}                 # engine log ref -> (provider_id, line_id, stream_id)
        self._ref_routes = {}           # engine log ref of a backup URL -> that route, so a failover is followed
        self._bad = {}                  # (provider_id, stream_id) -> [retry after (monotonic), strikes]
        self._released = {}             # (provider_id, line_id) -> monotonic time it was last released
        self.health = None              # app.feedhealth.FeedHealth, set by main
        self.signals = None             # app.tunersignal.Signals, set by main
        self._evicting = {}             # provider id -> {owner: monotonic deadline}: tunes freeing a line there
        self._fc_asking = set()         # provider ids whose FastChannels log is being read
        self._fc_asked = {}             # (provider_id, stream_id) -> monotonic time its log was last read
        self._recorded = viewers.recorded   # (config, channel, client address) -> whether this tune is, or may be,
                                            # Channels DVR's for a recording
        self._cuts = {}                 # channel uuid -> its hlscut.Cut
        self._limited = {}              # LimitedEngine.key -> its share.Viewer: what /internal/viewers/<key> may read
        self._watches = 0               # browser watches opened so far (their engines run as channel "w<n>")
        self._direct_only = frozenset()   # provider ids that never leave by an endpoint (FastChannels, HDHomeRun);
                                          # refreshed by _config, read by _live_egress_locked under _lock

    def _config(self):
        try:
            cfg = self._get_config() or {}
        except Exception:  # noqa: BLE001
            log.exception("hub: could not read config")
            return {}
        try:
            _learn_secrets(cfg)
        except Exception:  # noqa: BLE001
            log.exception("hub: could not read line logins for log masking")
        try:
            from app import egress as egressmod
            self._direct_only = frozenset(str(p.get("id")) for p in cfg.get("providers") or []
                                          if p.get("id") is not None and egressmod.direct_only(p))
        except Exception:  # noqa: BLE001 - the set only ever narrows routing to direct; a stale one is harmless
            pass
        return cfg

    def channel_hls_direct(self, channel_id):
        """True when this channel is HLS-served in some lineup containing it (an opted-in lineup, legacy
        all-HLS or split: guide.output._channel_hls_served): its engine stores fetched segments so coax
        can serve master/variant playlists over them."""
        try:
            cfg = self._config()
            from app.guide import output as _output
            ch = channel_of(cfg, id=channel_id)
            if ch is None:
                return False
            return any(_output._channel_hls_served(cfg, lu, ch)
                       for lu in cfg.get("lineups") or []
                       if str(channel_id) in {str(c) for c in (lu.get("channels") or [])})
        except Exception:  # noqa: BLE001 - a failed check keeps the historical TS path
            return False

    def segstore_dir(self, uuid, instance=0):
        """Directory holding one channel session's stored HLS segments (hlsloop COAX_SEGSTORE):
        <data>/hlsseg/<uuid> for instance 0, <uuid>~<instance> beyond it, mirroring COAX_SESSION."""
        from app import config as configmod
        name = str(uuid) + ("~%d" % int(instance) if int(instance or 0) else "")
        return os.path.join(configmod.DATA_DIR, "hlsseg", name)

    def loop_state_path(self, channel_id, instance=0):
        """The exact state file the loop of one session instance writes (/tmp/hlsloop-<md5>.json
        plus the COAX_SESSION ~N suffix), so serving reads its own session's window only."""
        name = "hlsloop-" + hashlib.md5(("ch" + str(channel_id)).encode()).hexdigest()
        if int(instance or 0):
            name += "~%d" % int(instance)
        return os.path.join("/tmp", name + ".json")

    @staticmethod
    def _snapshot_id(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def loop_state(self, channel_id, instance=0):
        """That session instance's latest published state dict (its segment window lives there),
        or {} when its loop has published nothing yet: a file older than the session's engine is the last session's,
        whose segments the new engine may be deleting (a player that came back took their numbers and froze)."""
        try:
            with open(self.loop_state_path(channel_id, instance), encoding="utf-8") as f:
                state = json.load(f)
                if isinstance(state, dict) and state.get("store_id"):
                    state["_snapshot"] = self._snapshot_id(os.fstat(f.fileno()))
            if not isinstance(state, dict):
                return {}
            with self._lock:
                spawned = next((s.spawned_at for s in self._sessions if not s.closed and s.instance == int(instance or 0)
                                and str(s.channel_id) == str(channel_id)), None)
            if spawned is not None and time.time() - state["t"] > time.monotonic() - spawned:
                return {}
            if not isinstance(state.get("segs"), list):
                state = dict(state, segs=[])   # a corrupt state file degrades to no window
            return state
        except Exception:  # noqa: BLE001
            return {}

    # -- HLS serving sessions (opted-in direct-HLS lineups) -----------------------------------
    # One engine session per channel serves playlist/segment HTTP fetches: the first fetch tunes
    # it (reserve/failover/feedhealth supervision all run as for a TS tune), later fetches reuse
    # it, and it is closed after 30s without a fetch (the line slot goes back; the loop's state
    # file makes the next tune a warm resume). Marked by `hls_last_seen` on the Session; regular
    # TS sessions never carry the attribute and are never swept here. Which instance serves is
    # whichever the tune lands on — per-instance stores/state keep every instance servable.
    HLS_IDLE = 30.0
    HLS_LEFT = 15.0     # idle this long, a serving session gives its place to a tune that finds none

    def _ensure_started(self, session):
        """Spawn the engine now if it has not started (HLS serving has no iter_bytes reader to
        trigger the lazy spawn; the loop must run so its segment store fills), and watch it: in
        store mode the engine writes no TS to stdout, so nothing drains the pipe in the iter_bytes
        sense — a watcher thread waits on the process and closes the session on unexpected exit,
        which frees the slot and lets the next fetch re-tune. No bytes are consumed for output."""
        with session._lock:
            if session.closed or session.proc is not None:
                return
            try:
                session.proc = session._spawn()
            except Exception as exc:  # noqa: BLE001
                log.error("[%s] cannot start the engine: %s", session.name, exc)
                return
            proc = session.proc
        threading.Thread(target=self._watch_hls_engine, args=(session, proc), daemon=True,
                         name="coax-hlswatch-%s" % session.channel_id).start()

    def _watch_hls_engine(self, session, proc):
        """Wait on one HLS engine process: if it exits while its session is still the serving one,
        close the session (slot freed, next fetch re-tunes). A session already closed, or one whose
        engine was superseded (a hand switch started a new proc), is left alone."""
        began = time.monotonic()
        try:
            proc.wait()
        except Exception:  # noqa: BLE001
            return
        with session._lock:
            if session.closed or session.proc is not proc:
                return
            # Killed for a Switch, a Disable or a stuck engine (switch() set `fresh`): there is no copy loop
            # here to start the next engine, so this watcher does. Closing instead undid the switch at the next
            # fetch and charged the stream switched to with a death.
            moved = session.fresh
            if moved:
                session.proc = None
        if moved:
            proc.stdout.close()  # No copy loop owns this pipe in HLS store mode.
            self._ensure_started(session)
            return
        log.warning("[%s] HLS engine exited; closing its serving session so the next fetch re-tunes",
                    session.name)
        # The player asks again within a second or two, and each ask would tune: an engine that dies at once
        # (a dead address) hammered the provider. Wait like any other tune does, doubling to 15 s; never give up.
        with self._lock:
            died = self.__dict__.setdefault("_hls_died", {})
            n = died.get(str(session.uuid), (0, 0.0))[0] + 1 if time.monotonic() - began < 60 else 1
            died[str(session.uuid)] = (n, time.monotonic() + min(15.0, 2.0 ** (n - 1)), session.cur_key)
        try:
            self._health("problem", session.channel_id, session.cur_key, "dead")
        except Exception:  # noqa: BLE001
            pass
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass

    def _start_hls_reaper(self):
        """Start the idle reaper once (lazily, on the first HLS session): tick every ~10s and
        close serving sessions idle past HLS_IDLE, whether or not any HLS request arrives —
        a viewer that walks away must not hold the line slot forever. Daemon: it dies with the
        process; shutdown() sets _hls_reaper_stop so it ends with the Hub."""
        with self._lock:
            if getattr(self, "_hls_reaper", None) is not None:
                return
            self._hls_reaper_stop = threading.Event()
            thread = threading.Thread(target=self._hls_reaper_loop, args=(self._hls_reaper_stop,),
                                      daemon=True, name="coax-hls-reaper")
            self._hls_reaper = thread
            thread.start()

    def _hls_reaper_loop(self, stop):
        while not stop.wait(10.0):
            try:
                self._sweep_hls_idle()
            except Exception:  # noqa: BLE001 - the reaper never dies on one bad sweep
                log.exception("hub: HLS idle sweep failed")

    @staticmethod
    def _hls_servable(session):
        """True when this session's engine can fill a segment store: an opted-in HLS channel
        whose tune landed on a TS-format stream runs tsloop, which never writes segments —
        serving its variant would wait and answer empty playlists for the session's whole
        life. HLS-format sessions (and sessions whose format was never decided) serve;
        ts-format ones do not."""
        return str(getattr(session, "fmt", "") or "").lower() != "ts"

    def hls_session(self, uuid, client_ip="", user_agent=""):
        """The live HLS-serve session for a channel, tuning one when none runs.

        Returns (session, full): session None means the channel cannot play (unknown/disabled/
        no line, or the only session tune could take runs a TS engine that writes no store);
        full True means every line was busy for this attempt (stream limit). Any instance can
        serve — state/store lookups bind to the returned session's instance — so a TS viewer
        already holding instance 0 no longer blocks HLS playback on a free second slot."""
        self._start_hls_reaper()
        self._sweep_hls_idle()
        cfg = self._config()
        channel_cfg = next((c for c in cfg.get("channels") or [] if str(c.get("uuid")) == str(uuid)), None)
        if channel_cfg is None or not channel_cfg.get("enabled", True) \
                or not self.channel_hls_direct(channel_cfg.get("id")):
            return None, False
        with self._lock:
            for s in self._sessions:
                if not s.closed and str(s.channel_id) == str(channel_cfg.get("id")) \
                        and getattr(s, "hls_last_seen", None) is not None:
                    s.hls_last_seen = time.time()
                    found = s
                    break
            else:
                found = None
        if found is not None and self._hls_servable(found):
            self._ensure_started(found)
            return found, False
        # One tune per channel at a time: the master and the variant are asked for within milliseconds, and two
        # first fetches each tuned (two provider connections for one viewer). The second waits, then finds the first's.
        with self._lock:
            gate = self.__dict__.setdefault("_hls_gates", {}).setdefault(str(uuid), threading.Lock())
            wait = self.__dict__.setdefault("_hls_died", {}).get(str(uuid), (0, 0.0))[1] - time.monotonic()
        if wait > 0:
            return None, False      # its engine just died: the player's next ask after the wait tunes again
        with gate:
            with self._lock:
                found = next((s for s in self._sessions if not s.closed and str(s.channel_id) == str(channel_cfg.get("id"))
                              and getattr(s, "hls_last_seen", None) is not None and self._hls_servable(s)), None)
            if found is not None:
                return found, False
            return self._hls_tune(uuid, client_ip, user_agent)

    def _hls_tune(self, uuid, client_ip, user_agent):
        """Tune a serving session (hls_session, under the channel's gate)."""
        session, full = self.tune(uuid, client_ip, user_agent)
        if session is not None and not self._hls_servable(session):
            # The tune's first free line plays a TS stream (the HLS main blocked or bad): its
            # engine writes no store. Hand the slot back and say unavailable (not "full": a
            # retry once the block clears can serve) rather than lending the variant a session
            # that would answer empty playlists forever. The TS viewer's own session is
            # untouched — only this tune.
            log.warning("[%s] HLS serving needs an HLS engine; this tune landed on a TS stream",
                        session.name)
            session.close()
            return None, False
        if session is not None:
            with self._lock:
                deaths = self.__dict__.setdefault("_hls_died", {})
                died = deaths.get(str(uuid))
                if died:    # used once: after this session another stream may have played, which it does not name
                    deaths[str(uuid)] = (died[0], died[1], None)
            if died and died[2] and time.monotonic() - died[1] < 60:
                # The player of the engine that died is still there: go on where that one was, as COAX_RESTART says.
                # Without it an engine started over 4 s later joined a minute back, and the player's clock ran backwards.
                session.spawns = 1
                session.fresh = died[2] != session.cur_key   # another stream: only the window goes on, not the place in it
            # Before the spawn: it is what puts the engine in store mode. After the restart state above: from here on
            # another request finds this session and may start its engine first.
            # Direct HLS serves stored segments. No shared TS output clock can
            # tell us when the player runs out of video or recovers.
            session.recovery = None
            session.hls_last_seen = time.time()
            self._ensure_started(session)
            self._prune_segstore(uuid, getattr(session, "instance", 0))
        return session, full

    def _prune_segstore(self, uuid, keep_instance):
        """Delete segment-store dirs of this channel's instances that have no live session.

        Retunes land on fresh instances (~1, ~2, ...), each with its own store dir; without
        pruning they accumulate forever (the loop only reconciles its own/). Best-effort."""
        import glob as _glob
        import shutil as _shutil
        try:
            from app import config as configmod
            base = os.path.join(configmod.DATA_DIR, "hlsseg")
            with self._lock:
                live = {getattr(s, "instance", 0) for s in self._sessions
                        if not s.closed and str(s.uuid) == str(uuid)}
            live.add(keep_instance)
            for path in _glob.glob(os.path.join(base, "%s*" % uuid)):
                name = os.path.basename(path)
                if name != str(uuid) and not (name.startswith(str(uuid) + "~") and name[len(str(uuid)) + 1:].isdigit()):
                    continue   # a different channel whose uuid merely starts with this one (u1 vs u10)
                suffix = name[len(str(uuid)):] if name.startswith(str(uuid)) else ""
                inst = int(suffix[1:]) if suffix.startswith("~") and suffix[1:].isdigit() else 0
                if inst not in live and os.path.isdir(path):
                    _shutil.rmtree(path, ignore_errors=True)
        except Exception:  # noqa: BLE001 - pruning is hygiene, never fatal
            pass

    def hls_touch(self, uuid):
        """Refresh an HLS session's idle clock (segment fetches); returns the session or None."""
        with self._lock:
            for s in self._sessions:
                if not s.closed and str(s.uuid) == str(uuid) \
                        and getattr(s, "hls_last_seen", None) is not None:
                    s.hls_last_seen = time.time()
                    return s
        return None

    def _sweep_hls_idle(self, idle_for=None, on_full=None):
        """Close the serving sessions nobody asked for in this long (on_full: (provider, stream ref) pairs, only those on
        the full source of one of them). Whether there were any."""
        from app.providers import fcsources
        now, idle_for = time.time(), idle_for or self.HLS_IDLE
        with self._lock:
            cutoff = time.monotonic() - 60
            self._hls_ads = {key: item for key, item in self._hls_ads.items() if item[0] > cutoff}
            left = self._sessions if on_full is None else [
                s for provider, ref in on_full if self._source_full_locked(provider, ref)
                for s in self._on_source_locked(provider, fcsources.of(provider, ref)[0])]
            idle = [s for s in self._sessions
                    if s in left and not s.closed and getattr(s, "hls_last_seen", None) is not None
                    and now - s.hls_last_seen > idle_for]
        for s in idle:
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass
        return bool(idle)

    @staticmethod
    def _providers(cfg):
        from app.providers import fastchannels
        return {p["id"]: fastchannels.TuneSnapshot(p) if p.get("type") == "fastchannels" else p
                for p in cfg.get("providers") or [] if p.get("id") is not None}

    @staticmethod
    def _candidates(channel_cfg, providers):
        """(stream ref, provider) for each stream the channel can play, in its order."""
        from app.providers import fcsources
        for stream in channel_cfg.get("streams") or []:
            if stream.get("disabled"):
                continue   # disabled by hand: never played, never a backup
            provider = providers.get(stream.get("provider"))
            if provider is not None and stream.get("stream_id") not in (None, "") \
                    and not fcsources.refused(provider, stream):
                yield stream, provider

    @staticmethod
    def _in_order(channel_cfg, cands):
        """The candidates before they are ranked: Sling, DirecTV and Fubo in that order (a game channel keeps its own)."""
        from app.providers import fcsources
        return list(cands) if channel_cfg.get("game") is not None else fcsources.in_order(cands)

    @staticmethod
    def _bridge_owner(provider, sid):
        from app.providers import fastchannels
        routes = fastchannels.bridged(provider)
        if sid in routes:
            return getattr(routes, "owners", {}).get(sid, fastchannels.BRIDGE_LINE)
        return None

    @staticmethod
    def _active_line(session, feed):
        # Engine failover keeps the original slot and holds the destination separately.
        return next((line for provider, line in session.extra_slots if provider == feed[0]), session.line_id)

    @classmethod
    def _on_bridge(cls, session, feed):
        from app.providers import fastchannels
        return (session.cur_key == feed and not session.closed and not isinstance(session, WatchSession)
                and getattr(session, "hls_last_seen", None) is None and fastchannels.is_bridge(cls._active_line(session, feed)))

    def _bridges_locked(self, feed):
        return [s for s in self._sessions if self._on_bridge(s, feed)]

    def _bridge_room_locked(self, provider, ref, viewer):
        """Free now, or the exact watch or hold a tune can displace. Checking never stops either."""
        from app.providers import fcsources
        source, _, limit = fcsources.of(provider, ref)
        playing = self._on_source_locked(provider, source, viewer) if limit else []
        used = len(playing) + len(self._outside_on(provider, source, viewer)) if limit else 0
        if limit and used > limit:
            return False, None
        full = limit and used == limit
        pid = provider["id"]
        victim = None
        for line in self._lines(provider, ref["stream_id"]):
            if not full and self._free_locked(provider, line):
                return True, None
            target = pid, line["id"]
            cap = _int(line.get("max_streams"))
            # One eviction must satisfy the line, provider and source limits together.
            for key, holders in self._slots.items():
                if key[0] != pid or (cap > 0 and len(self._slots.get(target, ())) - (key == target) >= cap):
                    continue
                for holder in holders:
                    if isinstance(holder, WatchSession) and not holder.claimed:
                        if full and holder not in playing:
                            continue
                    elif not (key == target and isinstance(holder, LineHold) and not full):
                        continue
                    if not self._provider_full_locked(provider, holder):
                        victim = holder
                        break
                if victim is not None:
                    break
        return victim is not None, victim

    def bridge_retry(self, feed, viewer, play, date, check):
        """Bound fast polls even when a player pauses or the bridge never marks this break."""
        with self._lock:
            if not self._current_check_locked(viewer, check):
                return False
            if not any(not getattr(s, "transcoded", False) and (not s.share or not s.share.ended)
                       for s in self._bridges_locked(feed)):
                return False
            now = time.monotonic()
            self._break_retries = {v: row for v, row in self._break_retries.items() if now - row[1] < 10}
            row = self._break_retries.get(viewer)
            if row and row[0] is play and row[2] == feed:
                latest, count, stalled = row[3:]
                stalled = stalled + 1 if date <= latest else 1
                date = max(date, latest)
            else:
                count, stalled = 0, 1
            self._break_retries[viewer] = (play, now, feed, date, count + 1, stalled)
            return count < self.BREAK_RETRIES and stalled <= 10

    def begin_bridge_check(self, viewer):
        """Invalidate earlier decisions before leaving the lock to inspect the route or picture."""
        with self._lock:
            now = time.monotonic()
            self._bridge_checks = {v: check for v, check in self._bridge_checks.items() if check[0] > now}
            self._bridge_plans = {v: plan for v, plan in self._bridge_plans.items() if plan.until > now and v != viewer}
            self._arrivals.pop(viewer, None)
            check = (now + self.BRIDGE_PLAN, object())
            self._bridge_checks[viewer] = check
            return check

    def _current_check_locked(self, viewer, check):
        return self._bridge_checks.get(viewer) is check and time.monotonic() < check[0]

    def bridge_choice(self, channel, provider, ref, audience, viewer, playing=False, play=None, *, check, can_arrive=None):
        """The arriving viewer starts the shared tune. Existing viewers wait for a joinable picture."""
        from app.providers import fastchannels, fcsources
        sid = str(ref["stream_id"])
        provider = fastchannels.TuneSnapshot(provider)
        line_id = self._bridge_owner(provider, sid)
        if line_id is None or self._blocked(channel["id"], (ref, provider)) \
                or self._is_bad(provider["id"], sid):
            return "direct"
        limit = fcsources.of(provider, ref)[2]
        threshold = 3
        if limit:
            threshold = min(threshold, limit)
        feed = (provider["id"], sid)
        key = (channel["id"], feed)
        with self._lock:
            if not self._current_check_locked(viewer, check):
                return "warming"
            now = time.monotonic()
            self._arrivals = {v: row for v, row in self._arrivals.items() if row[2] > now}
            if not playing and (viewer in audience or (can_arrive and not can_arrive())):
                return "direct"
            # A previous owner still blocks a duplicate tune until its viewers leave.
            active = self._bridges_locked(feed)
            sessions = [s for s in active if self._active_line(s, feed) == line_id]
            for session in sessions:
                if self._takes(session, handoff=playing):
                    if not playing:
                        self._bridge_plans[viewer] = _BridgePlan(
                            until=check[0], channel_id=channel["id"], feed=feed, play=play, line_id=line_id, session_id=id(session))
                    return "ready"
            if playing and sessions:
                return "warming"
            if playing:
                return "direct"
            empty = next((s for s in sessions if self._takes(s, handoff=True)), None)
            if empty is None:
                # Simultaneous tunes can all check before the first manifest. Count each device only once.
                recent = {v: choice for v, (target, choice, _) in self._arrivals.items()
                          if target == key and v != viewer and v not in audience}
                if "start" in recent.values() or any(not s.had_video or s.reserve_empty for s in sessions):
                    return "warming"
                choice = "direct"
                if not active and len(audience) + len(recent) + 1 >= threshold \
                        and self._bridge_room_locked(provider, ref, viewer)[0]:
                    if can_arrive and not can_arrive():
                        return "direct"
                    choice = "start"
                if choice == "start":
                    self._bridge_plans[viewer] = _BridgePlan(
                        until=check[0], channel_id=channel["id"], feed=feed, play=play, line_id=line_id)
                self._arrivals[viewer] = (key, choice, check[0])
                return choice

        # Check the local video outside the tuner lock. A direct player must
        # instead go through bridge_handoff and match its ad break.
        if not empty.share.handoff(check, None, arrival=True):
            return "warming"
        with self._lock:
            if not self._current_check_locked(viewer, check):
                return "warming"
            if can_arrive and not can_arrive():
                return "direct"
            if (empty not in self._sessions or not self._on_bridge(empty, feed)
                    or self._active_line(empty, feed) != line_id or not self._takes(empty, handoff=True)):
                return "warming"
            self._bridge_plans[viewer] = _BridgePlan(
                until=check[0], channel_id=channel["id"], feed=feed, play=play, line_id=line_id, session_id=id(empty), pin=check)
            return "ready"

    def bridge_time(self, channel_id, viewer, position=None, pictures=False, frames=None, catch_up=False, minimum=0, reset=False, *, reply=None):
        """Only the device already reading this shared channel may follow its clock."""
        with self._lock:
            matches = [(s.share, v) for s in self._sessions if s.share for v in s.share.live
                       if v.channel_id == channel_id and v.bridge_viewer == viewer]
        if len(matches) != 1 or matches[0][1].engine is not None:
            return None, False, False, None
        stream, device = matches[0]
        return stream.bridge_reply(device, position, pictures, frames, catch_up, minimum, reset, reply=reply)

    def bridge_handoff(self, channel_id, feed, viewer, left, play=None, *, check, guard=None, provider=None):
        """Check the picture without holding the tuner lock while reading video."""
        owner = self._bridge_owner(provider, feed[1]) if provider is not None else None
        with self._lock:
            if not self._current_check_locked(viewer, check):
                return False
            session = next((s for s in self._bridges_locked(feed)
                            if (provider is None or self._active_line(s, feed) == owner)
                            and self._takes(s, handoff=left is not None)), None)
            line_id = self._active_line(session, feed) if session else None
        if not session or not session.share.handoff(check, left):
            log.debug("[%s] bridge handoff deferred, no matching picture", channel_id)
            return False
        with self._lock:
            if not self._current_check_locked(viewer, check):
                return False
            if (session not in self._sessions or not self._on_bridge(session, feed)
                    or self._active_line(session, feed) != line_id or not self._takes(session, handoff=left is not None)):
                return False
            self._break_retries.pop(viewer, None)
            self._bridge_plans[viewer] = _BridgePlan(
                until=check[0], channel_id=channel_id, feed=feed, play=play, line_id=line_id, session_id=id(session),
                pin=check, arrival=False, guard=guard, unmarked=left is None)
            return True

    def bridge_view(self, uuid, viewer, ip, agent, play=None, *, relay=None):
        """Consume a short-lived decision once. Never let a normal tune substitute another stream."""
        cfg = self._config()
        channel = channel_of(cfg, uuid=uuid)
        with self._lock:
            plan = self._bridge_plans.pop(viewer, None)
            check = self._bridge_checks.get(viewer)
        try:
            return self._tune_bridge(cfg, channel, viewer, ip, agent, play, relay, plan, check)
        finally:
            # The reservation covers the tune. A live session counts on its own.
            if plan and plan.session_id is None:
                with self._lock:
                    if self._bridge_checks.get(viewer) is check:
                        self._arrivals.pop(viewer, None)

    def _tune_bridge(self, cfg, channel, viewer, ip, agent, play, relay, plan, check):
        from app.providers import fastchannels
        from app import pvr

        def refused(reason):
            log.info("Bridge tune refused: %s", reason)
            return None

        if not plan or not channel or not channel.get("enabled", True):
            return refused("missing plan or disabled channel")
        until, cid, feed = plan.until, plan.channel_id, plan.feed
        expected, align, arrival = plan.session_id, plan.pin, plan.arrival
        guard, unmarked = plan.guard, plan.unmarked
        if plan.play is not play or until <= time.monotonic() or channel["id"] != cid:
            return refused("expired plan or different play or channel")
        ref, provider = pvr.primary_feed(cfg, channel)
        if not provider or (provider["id"], str(ref["stream_id"])) != feed:
            return refused("primary feed changed")
        pair = ref, fastchannels.TuneSnapshot(provider)
        if provider.get("type") != "fastchannels" or \
                feed[1] not in fastchannels.bridged(pair[1]) or self._blocked(cid, pair) or self._is_bad(*feed):
            return refused("route unavailable")
        if not fastchannels.line_serves(pair[1], {"id": plan.line_id}, feed[1]):
            return refused("bridge line changed")
        from app.guide import output
        uid = pvr.channel_uid(channel, output)
        match = {"arrival_uid": uid} if arrival else {"handoff": (uid, feed)}

        def eligible():
            return relay is None or relay.eligible(viewer, play, until=until, **match)

        if not eligible():
            return refused("play changed or needs a handoff")

        def current_locked():
            return (check and self._current_check_locked(viewer, check) and time.monotonic() < until
                    and (align is None or align is check))

        def accept(joined):
            if not joined:
                return refused("session or picture changed")

            def switch():
                # The playlist guard may have waited for the ads cache. Take cond
                # last, only for the final checks and in-memory relay retirement.
                with session.share.cond:
                    if (not current_locked() or joined.session is not session
                            or not any(s is session for s in self._sessions) or not self._on_bridge(session, feed)
                            or self._active_line(session, feed) != plan.line_id
                            or session.share.ended or joined.dropped or joined not in session.share.live
                            or not arrival and joined.aligned_end != session.share.end
                            or unmarked and session.share._marked
                            or not arrival and not unmarked and time.monotonic() < session.share._pictures.next_check):
                        return False
                    # A new engine has no video until its first viewer starts reading.
                    if expected is not None and not self._takes(session, handoff=align is not None and joined.aligned_buffered):
                        return False
                    return relay is None or relay.switched(viewer, play, until=until, **match)

            with self._lock:
                if (guard(switch) if guard else switch()):
                    return joined
            joined.close()
            return refused("decision expired or play changed")

        if expected is not None:
            with self._lock:
                session = next((s for s in self._sessions if id(s) == expected), None)
            joined = session and self._join((session, feed), channel, ip, agent, align, arrival=arrival)
            if joined and not joined.join_clock:
                session.share.start_join_clock(joined)
            return accept(joined)

        def start():
            with self._lock:
                if not current_locked():
                    return None, False
            return self._open(channel, [pair], ip, agent, bridge_only=True, replacing=viewer)

        session, full = start()
        if full:
            with self._lock:
                _, victim = self._bridge_room_locked(pair[1], ref, viewer)
            if victim is not None:
                pids, owner = {feed[0]}, object()
                evict = self._evict_watch if isinstance(victim, WatchSession) else self._evict_hold

                def still_needed():
                    return (current_locked() and not self._bridges_locked(feed)
                            and self._bridge_room_locked(pair[1], ref, viewer)[1] is victim and eligible()
                            and current_locked())

                try:
                    if evict(pids, channel.get("name"), owner, lines={victim}, guard=still_needed):
                        session, _ = start()
                finally:
                    self._done_evicting(pids, owner)
        if session is None:
            return refused("feed busy or unavailable")
        return accept(self._first_viewer(session, channel, ip, agent))

    def _source_full_locked(self, provider, stream, but=None):
        """The limit of this stream's source (Providers > Limits) when that many streams play from it, without the
        session (or the key of an app's play) `but`; 0 while it takes another. Counted by what each session plays now,
        on any line, and what plays without one (outside).
        shortcut: two engines failing over by themselves at the same moment can pass it by one; hold a slot per source
        if a service ever refuses that."""
        from app.providers import fcsources
        name, _kind, limit = fcsources.of(provider, stream)
        return limit if limit and len(self._on_source_locked(provider, name, but)
                                      + self._outside_on(provider, name, but)) >= limit else 0

    def _outside_on(self, provider, name, but=None):
        from app.providers import fcsources
        return [row for row in self.outside() if row[0] != but and row[2] == provider.get("id")
                and fcsources.of(provider, {"stream_id": row[3]})[0] == name]

    def claim(self, provider, stream_id, take, but=None):
        """For what plays without a session (outside): take() when the stream's source has room, else False. At once, so
        no tune gets the same place."""
        with self._lock:
            if self._source_full_locked(provider, {"stream_id": stream_id}, but):
                return False
            take()
            return True

    def make_room(self, provider, stream_id, name, but=None):
        """Close what nobody watches any more on this stream's full source, else one browser watch, as a tune does.
        Whether there may be room now."""
        owner, pids, ref = object(), {provider.get("id")}, {"stream_id": stream_id}
        self._sweep_hls_idle(self.HLS_LEFT, on_full=[(provider, ref)])
        try:
            for evict in (self._end_left, self._evict_watch):
                with self._lock:
                    if not self._source_full_locked(provider, ref, but):
                        return True
                stopped = evict(pids, name, owner, lines=self._usable_lines([(provider, stream_id)], but))
            return stopped
        finally:
            self._done_evicting(pids, owner)

    def _on_source_locked(self, provider, name, but=None):
        from app.providers import fcsources
        pid = str(provider.get("id"))
        return [s for s in self._sessions if s is not but and s.cur_key and str(s.cur_key[0]) == pid
                and fcsources.of(provider, {"stream_id": s.cur_key[1]})[0] == name]

    def on_source(self, provider, name):
        """The channels playing from a FastChannels source now, for the Limits page."""
        with self._lock:
            return [s.name for s in self._on_source_locked(provider, name)] \
                + ["%s (%s)" % (row[1], row[0][0] if row[0][0] == "recording" else "coax app")
                   for row in self._outside_on(provider, name)]

    @staticmethod
    def _provider_cap(provider):
        """The provider-wide tune cap: max_streams, and for an HDHomeRun also its tuner count
        (the catalog's `tuners`, from discover.json, or from Channels DVR's devices for its tuners; a
        `tuners` on the provider wins over the cached catalog's), whichever is smaller. 0 = no cap."""
        caps = [_int(provider.get("max_streams"))]
        if (provider.get("type") or "").lower() in ("hdhomerun", "dvrhdhr"):
            tuners = _int(provider.get("tuners"))
            if tuners <= 0:
                from app.providers import catalog
                tuners = _int((catalog.load(provider.get("id")) or {}).get("tuners"))
            if tuners > 0:
                caps.append(tuners)
        caps = [c for c in caps if c > 0]
        return min(caps) if caps else 0

    def _provider_full_locked(self, provider, replacing=None):
        cap = self._provider_cap(provider)
        if not cap:
            return False
        pid = provider.get("id")
        used = sum(len(v) for (p, _), v in self._slots.items() if p == pid)
        # A Switch replaces its own slot on this provider. Keep it held for everyone else until the engine dies.
        if (replacing is not None and replacing.provider_id == pid
                and replacing in self._slots.get((pid, replacing.line_id), ())):
            used -= 1
        return used >= cap

    def _free_locked(self, provider, line, replacing=None):
        limit = _int(line.get("max_streams"))
        if limit > 0 and len(self._slots.get((provider.get("id"), line.get("id")), ())) >= limit:
            return False
        return not self._provider_full_locked(provider, replacing)

    def _port(self):
        port = _int(self.port) or _int((self._config().get("server") or {}).get("port"))
        return port if 0 < port < 65536 else 7780

    def _hold_locked(self, session, key):
        self._slots.setdefault(key, []).append(session)

    def _drop_locked(self, session, key):
        holders = self._slots.get(key, [])
        if session in holders:
            holders.remove(session)
            self._released[key] = time.monotonic()
        if not holders:
            self._slots.pop(key, None)

    def _release(self, session):
        """Give back the session's main slot and every backup slot it holds."""
        with self._lock:
            keys = [(session.provider_id, session.line_id)] + list(session.extra_slots) + list(session.drop_after_kill)
            session.extra_slots = []
            session.drop_after_kill = []
            for key in keys:
                self._drop_locked(session, key)
            if session in self._sessions:
                if session.share.store_id:
                    self._hls_ads[session.uuid] = (time.monotonic(), session.instance, session.share.store_id, session.share.ads)
                self._sessions.remove(session)

    def live_egress(self, provider_id):
        """The SOCKS address a provider's playing stream is using, or None when it has no live stream.

        A provider must not be seen from two addresses at once: the transport session, the redirects and the CDN's
        cache are all keyed to the address the tune used. So while a stream of this provider is on air, plain
        provider requests (guide refreshes, channel updates) follow that stream's route instead of re-deciding from
        the config, which may have been saved since the tune.
        """
        with self._lock:
            return self._live_egress_locked(provider_id)

    def streams_on_route(self, socks, everything=False):
        """How many live streams leave by this SOCKS address (all of them with `everything`).

        Re-pointing that endpoint would move their exit IP. The egress probe's own line holds are not counted: a
        tune or this change simply stops them.
        """
        route = str(socks or "").strip().lower()
        with self._lock:
            live = [s for s in self._sessions if not s.closed and s.on_air]
            if everything:
                return len(live)
            return sum(1 for s in live if route and str(s.egress_socks or "").strip().lower() == route)

    def _live_egress_locked(self, provider_id, exclude=None):
        """`live_egress` for a caller that already holds `self._lock` (ignoring the session `exclude`).

        `_lock` is a plain Lock, not an RLock, so the tuning path - which calls this while holding it - would
        deadlock on itself if it went through `live_egress`.
        """
        from app.providers.net import NO_LIVE

        provider_id = str(provider_id or "")
        if not provider_id:
            return NO_LIVE
        if provider_id in getattr(self, "_direct_only", frozenset()):
            return ""   # FastChannels (and HDHomeRun) never leave by an endpoint: not warp, not a VPN.
                        # Decided here, where every live-route consumer passes, so no caller can re-point
                        # one of these at an exit by reusing a session's route.
        for session in self._sessions:
            if session.closed or not session.on_air or session is exclude:
                continue
            # The provider a session is actually playing from, not the one it tuned on: after a failover onto
            # another provider's stream, `cur_key` is where the traffic goes while `provider_id` still names the
            # provider the tune started with. Reporting the latter would send that provider's guide and panel
            # requests out of an exit it is no longer being played from, and never report one for the stream the
            # viewer is actually watching.
            current = session.cur_key[0] if session.cur_key else session.provider_id
            if str(current) == provider_id:
                return session.egress_socks or ""   # "" is direct, a real route; NO_LIVE means none
        return NO_LIVE

    # -- what the hub learns from engines ------------------------------------------

    def _remember(self, url, provider_id, line_id, stream_id):
        if len(self._refs) > 5000:
            for ref in list(self._refs)[:2500]:   # evict the oldest half, never live sessions' refs wholesale
                self._refs.pop(ref, None)   # two tunes may prune at once
        for ref in url_refs(url):
            self._refs[ref] = (provider_id, line_id, str(stream_id))

    def _is_bad(self, provider_id, stream_id):
        entry = self._bad.get((provider_id, str(stream_id)))
        return bool(entry) and entry[0] > time.monotonic()

    def _note_bad(self, ref, session=None, charge=True):
        """An engine gave up on a stream: try it last everywhere for a while (60 s, doubling to 10 min)."""
        hit = self._refs.get(ref)
        if hit is None:
            return
        key = (hit[0], hit[2])
        marked = self._path(key)
        with self._lock:
            self._mark_bad_locked(marked)
        if session is not None and charge:
            self._health("problem", session.channel_id, key, "dead")

    def _tuner(self, provider_id):
        """Whether this provider is an antenna tuner, direct or through Channels DVR."""
        try:
            return _is_tuner(self._providers(self._config()).get(provider_id))
        except Exception:  # noqa: BLE001 - only decides a charge, never breaks streaming
            log.exception("hub: could not read provider %s", provider_id)
            return False

    def _fastchannels(self, key):
        """The provider of a stream when it is a FastChannels one, else None."""
        try:
            provider = self._providers(self._config()).get(key[0]) if key else None
        except Exception:  # noqa: BLE001 - only marks and explains, never breaks streaming
            log.exception("hub: could not read the provider of stream %s", key)
            return None
        return provider if (provider or {}).get("type") == "fastchannels" else None

    def _ask_fastchannels(self, session, key):
        """A FastChannels stream failed: put the reason in FastChannels' log on the channel's timeline, when its log has a sure
        one. It only explains: nothing waits for it and it charges nothing. Off the engine's log thread, as _mark_drm. A
        stream that fails while this provider's log is being read is not asked about, and may be at its next failure."""
        provider = self._fastchannels(key)
        if provider is None:
            return
        now = time.monotonic()
        with self._lock:
            if key[0] in self._fc_asking or now - self._fc_asked.get(key, -FC_REASON_EVERY) < FC_REASON_EVERY:
                return
            self._fc_asking.add(key[0])
            self._fc_asked[key] = now

        def ask():
            try:
                from app.providers import fastchannels
                reason = fastchannels.failure_reason(provider, key[1])
                text = "Stream %s: %s" % (key[1], reason)   # it can be a backup's
                # A stream that stays down fails each minute: said again only an hour later, or the timeline holds
                # nothing else.
                if reason and session.stuck_on == key:
                    session.why = (9, reason, time.monotonic())
                said = any(e["text"] == text and time.time() - e["t"] < 3600 for e in list(session.events))
                if reason and not said and not session.closed:
                    session.event("error", text, "warn")
            except Exception as exc:  # noqa: BLE001 - an older FastChannels, or one that is down: nothing to show
                log.debug("FastChannels' log was not read: %s", type(exc).__name__)
            finally:
                with self._lock:
                    self._fc_asking.discard(key[0])
        threading.Thread(target=ask, name="fc-reason", daemon=True).start()

    def _mark_drm(self, key, session):
        """A stream the engine found DRM-protected: FastChannels keeps the mark and moves the stream to a DRM bridge that
        lists it (fastchannels.mark_drm); one no bridge plays is blocked. False when the stream is not FastChannels',
        and the caller blocks it. Off the engine's log thread, which drains the engine's stderr: the mark writes the
        provider's state file under its lock, and a slow disk must never hold up the engine's own log writes."""
        provider = self._fastchannels(key)
        if provider is None:
            return False
        from app.providers import fastchannels
        seen = fastchannels.unmarks(provider, key[1])   # now, so an Unblock before the thread runs still wins

        def mark():
            at_bridge = False
            try:
                at_bridge = fastchannels.mark_drm(provider, key[1], seen)
            except Exception:  # noqa: BLE001
                log.exception("hub: could not mark stream %s DRM-protected", key)
            if at_bridge is False:   # None: the user lifted the block meanwhile
                self._health("problem", session.channel_id, key, "drm")
            elif at_bridge:
                session.event("drm", "Stream %s plays through the DRM bridge from now on" % key[1], "ok")
                self._health("lift_drm", key[0], {key[1]})   # another channel may have it blocked
            if at_bridge and session.stuck_on == session.cur_key == key:
                self._engine_stuck(session)   # stuck already for another reason: the engine will not say so again
        session.drm_mark = threading.Thread(target=mark, name="drm-mark", daemon=True)
        session.drm_mark.start()
        return True

    def _mark_bad_locked(self, key):
        strikes = (self._bad.get(key) or [0, 0])[1]
        self._bad[key] = [time.monotonic() + min(60 * 2 ** strikes, 600), strikes + 1]

    def _keep_bad(self, key):
        """Marks a stream that is still dead as failed for at least the next minute, as one failure however long it is."""
        key = self._path(key)
        with self._lock:
            if self._is_bad(*key):
                self._bad[key][0] = max(self._bad[key][0], time.monotonic() + 60)
            else:
                self._mark_bad_locked(key)

    def signal_trouble(self, provider_id, stream_id):
        """The antenna signal of a playing stream has errors (app/tunersignal.py): every session on it is judged."""
        key = (str(provider_id), str(stream_id))
        with self._lock:
            sessions = [s for s in self._sessions if (str(s.cur_key[0]), str(s.cur_key[1])) == key]
        for s in sessions:
            self.signal_bad(s, key)

    def signal_bad(self, session, expect_cur):
        """Move a session off a stream with signal errors, also to one its engine could play itself. True if a switch
        was started (it happens in the background, and only to a usable backup)."""
        key = tuple(map(str, expect_cur))
        proc = session.proc
        # Until this engine has sent this stream's video the tuner may still be locking on. Not input_fmt: its probe
        # can fail for a whole tune.
        if proc is None or session.video_proc is not proc or session.fresh or session.locking \
                or (str(session.cur_key[0]), str(session.cur_key[1])) != key \
                or session.hand_picked or time.monotonic() < session.signal_wait \
                or (session.as_sent and not session.tc_preset):   # MPEG-2 as sent: no backup it could switch to
            return False
        return self._engine_stuck(session, True, bad_key=key)

    def _engine_stuck(self, session, charge=False, bad_key=None):
        """The engine's failover found no stream it can play itself. With transcoding on (the passthrough plan holds
        only the playing stream), switch to the next usable stream in the channel's order that needs a new engine,
        the way Switch does: old line held until the old engine is dead, the output timeline continued, no backoff.
        Off the log thread: stopping the engine can take seconds while it still writes to that log. charge: the switch
        counts in Smart Standby as a takeover of a dead stream (no failed line from the engine charged it already).
        bad_key: the stream with signal errors (signal_bad): leave it for the first usable other one, whether or not the
        engine could play that itself, and only once the other one has sent video. Returns False if a switch is already
        under way."""
        with self._lock:
            # One background switch per session at a time.
            if session.closed or getattr(session, "auto_switching", False):
                if bad_key is None:
                    session.stuck_again = (charge, session.cur_key, session.proc)     # logged once per stall: a signal check must not swallow it
                return False
            session.auto_switching = True
            session.stuck_again = None
            stuck = session.cur_key

        def run():
            moved = ""
            try:
                if session.drm_mark:
                    session.drm_mark.join(10)   # it may be moving this very stream to a DRM bridge, or blocking it
                own, cfg, plan = self._failover_plan(session.engine[0], session)
                if own is not session or session.cur_key != stuck:
                    return   # the engine found a stream meanwhile, or the user switched
                # The first usable stream in the channel's order: if the engine can play it, the engine still has it
                # (a busy answer or a probe not reached yet is not a failure) and the order holds; wait for it.
                old = bad_key or (str(stuck[0]), str(stuck[1]))
                retune_refused = False
                for provider, line, sid, _r, reach, bad, playing in plan:
                    pid = str(provider.get("id"))
                    if not playing and _no_antenna(session, provider):
                        continue    # refused by switch(), and no fault of the stream
                    if bad_key and session.stuck_again:
                        break       # the antenna is dead by now: that does not wait for more backups to be read
                    if bad_key:
                        # The plan keeps blocked streams when all are blocked: a signal switch never takes one.
                        if playing or bad or self._blocked(session.channel_id, ({"stream_id": sid}, provider)):
                            continue
                        why = "The antenna signal had errors; switched to %s" % self._stream_name(pid, sid)
                    elif playing:
                        if provider.get("type") != "fastchannels":
                            continue
                        if reach:
                            if line.get("id") == session.line_id or (provider.get("id"), line.get("id")) in session.extra_slots:
                                continue
                            # The stream itself moved to another line (a DRM bridge), so no backup is due.
                            if session.had_video:
                                if bad:
                                    continue   # the engine tried it there: no answer
                                return   # the engine goes there itself, on its reserve
                        # A refreshed bridge can also serve the same channel in the other format.
                        if old != (pid, sid):
                            return   # a hand Switch landed after the plan was made
                        why = "Stream %s has a new route; restarted its engine" % sid
                    elif bad:
                        continue
                    elif reach:
                        return
                    else:
                        reason = "changed format" if retune_refused else "failed"
                        why = "Stream %s %s; switched to stream %s with a new engine" % (old[1], reason, sid)
                    held, moved = None, ""
                    try:
                        if bad_key:
                            # The antenna keeps playing while the backup proves it sends video.
                            if self._check_cancelled(session, bad_key):
                                return
                            sends, held = self._check_backup(session, cfg, provider, sid)
                            if self._check_cancelled(session, bad_key):
                                return
                            if sends is None:
                                continue        # no line can be read without a second connection on it
                            if not sends:
                                marked = self._path((pid, sid))
                                with self._lock:
                                    self._mark_bad_locked(marked)
                                continue
                            if held == (str(session.provider_id), session.line_id):
                                self._unhold(session, held)     # read on its own line: switch() stays on it
                                held = None
                        moved = self.switch(session.channel_id, session.instance, pid, sid, why,
                                            session=session, expect_cur=old, held=held, keep_picked=bool(bad_key))
                    except NoAddress:
                        # No address now: tried last for a while, so the next stream in the order (the engine's
                        # own, if it is of its format) is not hidden behind it.
                        log.warning("[%s] stream %s has no address right now; trying the next stream", session.name, sid)
                        marked = self._path((pid, sid))
                        with self._lock:
                            self._mark_bad_locked(marked)
                        continue
                    except ValueError as exc:
                        message = str(exc)
                        if "just moved to another line" in message:
                            raise   # session-level: the outer handler logs and stops this pass
                        log.warning("[%s] stream %s cannot serve this session right now (%s); trying the next stream",
                                    session.name, sid, exc)
                        if playing:
                            # A busy replacement bridge or an incompatible direct HLS session can
                            # require a backup without the playing stream itself having failed.
                            retune_refused = True
                        elif "no free line" not in message and "not enabled" not in message:
                            marked = self._path((pid, sid))
                            with self._lock:
                                self._mark_bad_locked(marked)
                        continue
                    finally:
                        if held and not moved:
                            self._unhold(session, held)
                    if not moved:
                        return   # a hand Switch landed meanwhile and owns the session now: charge nothing
                    if playing:
                        if bad:
                            marked = self._path(old)
                            with self._lock:
                                self._bad.pop(marked, None)
                        return   # a format change is not a takeover
                    if not retune_refused:
                        marked = self._path(old)
                        with self._lock:
                            if not self._is_bad(*marked):
                                self._mark_bad_locked(marked)
                        if charge:
                            self._health("problem", session.channel_id, old, "dead")
                    self._health("switched", session.channel_id, old, (pid, sid))   # only a switch that happened
                    return
            except (LookupError, ValueError) as exc:
                log.warning("[%s] could not switch to a backup that needs a new engine: %s", session.name, exc)
            except Exception:  # noqa: BLE001 - a background thread never takes coax down
                log.exception("[%s] switching to a backup that needs a new engine failed", session.name)
            finally:
                if bad_key:
                    session.signal_wait = 0.0 if moved else time.monotonic() + SIGNAL_RETRY
                with self._lock:
                    session.auto_switching = False
                    again, session.stuck_again = session.stuck_again, None
                # Only for what the call was about: never a stream or engine the session got since.
                if bad_key and again and not moved and again[1:] == (session.cur_key, session.proc):
                    self._engine_stuck(session, again[0])
        threading.Thread(target=run, daemon=True, name="coax-xswitch-%s" % session.channel_id).start()
        return True

    @staticmethod
    def _check_cancelled(session, expect_cur):
        """The viewer left, chose a stream, or the session moved by itself during a signal check."""
        return session.closed or session.hand_picked or (str(session.cur_key[0]), str(session.cur_key[1])) != expect_cur

    def _check_backup(self, session, cfg, provider, stream_id, idle=False):
        """(it sends video, the line held for it) of a backup, read on a line no connection is on
        (a tuner's or FastChannels' plain line may be in use: _shared_line). It sends video is
        None if there is no such line (none is held then). idle: never on a login in use, whatever its limit. The caller gives the held line to switch() or back (_unhold)."""
        with self._lock:
            # "No limit" (0) is no proof that a line in use takes a second connection, as for a hand Switch. A tuner
            # and FastChannels' plain line are no panel login: they take one (the tuner count is in _free_locked).
            line = next((l for l in self._lines(provider, stream_id) if self._free_locked(provider, l)
                         and (_int(l.get("max_streams")) > 1 and not idle or _shared_line(provider, l)
                              or not self._slots.get((provider.get("id"), l.get("id"))))), None)
            if line is None:
                return None, None
            route = self._backup_route_locked(session, provider, cfg)
            held = (provider.get("id"), line.get("id"))
            self._hold_locked(session, held)
        try:
            from app import streamprobe
            from app.providers import stream_format
            channel = channel_of(cfg, id=session.channel_id) or {}
            ref = next((r for r in channel.get("streams") or [] if str(r.get("stream_id")) == stream_id
                        and str(r.get("provider")) == str(provider.get("id"))), {"stream_id": stream_id})
            fmt = stream_format(provider, ref) or provider.get("format") or "hls"
            url = self._stream_url(provider, line, stream_id)
            sends = bool(url) and (self._delivers or streamprobe.delivers)(fmt, url, route)
        except Exception as exc:  # noqa: BLE001 - a backup that cannot be read is not one to move to
            log.info("[%s] stream %s showed no video: %s", session.name, stream_id, _redact(str(exc) or type(exc).__name__))
            sends = False
        return sends, held

    def _explain(self, session, shown):
        """Beside the message on screen: finds out whether a backup sends video and says so. The stream is marked as
        failed all the while, so the viewer's next tune starts on that backup."""
        found, said, check = None, None, 0.0
        was, since = session.cur_key, 0.0
        while session.screen is shown:
            try:
                key, now = session.cur_key, time.monotonic()
                if key != was:
                    was, since = key, now       # a Switch or a failover: the new stream gets its time
                    session.back_at = session.back_since = 0.0      # the old one's video
                back = now - session.back_at < 10 and session.back_at - session.back_since >= RETURN_SECONDS     # not one burst
                if back:
                    with self._lock:
                        self._bad.pop(self._path(key), None)
                elif now >= check:
                    if now - since >= SCREEN_WHY:
                        self._keep_bad(key)
                    found = self._any_backup(session)
                    check = time.monotonic() + (SCREEN_CHECK if found is not None else SCREEN_CHECK / 4)
                text = "%s\n%s" % (session.name, "The channel is back.\nRetune this channel to watch it." if back else
                                   "%s\n%s" % (session._screen_why(), {
                                       True: "Retune this channel to switch to its backup stream.",
                                       None: "This channel has a backup stream, but coax cannot check it now. Retune this channel to try it.",
                                       False: "No backup source was found. coax keeps trying."}[found]))
                session.retune = back or found is not False
                if text != said:
                    shown.say(text)
                    said = text
            except Exception:  # noqa: BLE001 - it only explains
                log.exception("[%s] the message on screen was not updated", session.name)
                time.sleep(5)
            time.sleep(0.5)

    def _others(self, session):
        """The channel's other streams a tune would take now, in its order, as (stream, provider)."""
        cfg = self._config()
        channel_cfg = channel_of(cfg, id=session.channel_id) or {}
        playing = self._path(session.cur_key, cfg)
        cands = self._in_order(channel_cfg, self._candidates(channel_cfg, self._providers(cfg)))
        with self._lock:    # the session's own place is free again at the next tune
            cands = [(s, p) for s, p in cands if not self._source_full_locked(p, s, session)]
        return sorted((sp for sp in cands
                       if (str(sp[1].get("id")), str(sp[0].get("stream_id"))) != playing and sp[1].get("enabled", True)
                       and not (channel_cfg.get("game") is not None and _is_uhd(sp[1].get("id"), sp[0]))     # as in tune
                       and not self._blocked(session.channel_id, sp) and not self._is_bad(sp[1].get("id"), sp[0].get("stream_id"))),
                      key=lambda sp: _stream_rank(channel_cfg, sp[1]))

    def _any_backup(self, session):
        """Whether another stream of the channel sends video now: True, False, or None when one is there but every line
        for it is in use. Only in passthrough once video has played, when coax does not go to a backup by itself; else
        the engine and _engine_stuck have tried them, and a check here could be a second connection."""
        if not session.had_video or session.tc_preset:
            return False
        cfg = self._config()
        unknown = False
        for stream, provider in self._others(session):
            if session.closed or session.screen is None:
                break
            sid = str(stream.get("stream_id"))
            with self._lock:
                full = self._source_full_locked(provider, stream)
            if full:        # with the stuck stream itself: reading this one would be one more there
                unknown = True
                continue
            sends, held = self._check_backup(session, cfg, provider, sid, idle=True)
            if held:
                self._unhold(session, held)
            if sends:
                log.info("[%s] backup stream %s sends video", session.name, sid)
                return True
            if sends is None:
                unknown = True
            else:
                self._keep_bad((str(provider.get("id")), sid))
        return None if unknown else False

    def _unhold(self, session, key):
        with self._lock:
            self._drop_locked(session, key)

    @staticmethod
    def _stream_name(provider_id, stream_id):
        try:
            from app.providers import catalog
            name = (catalog.find_stream(provider_id, stream_id) or {}).get("name")
        except Exception:  # noqa: BLE001
            name = None
        return name or "stream %s" % stream_id

    def _label(self, line, text=None):
        """Name the stream by its id, not by its place in the engine's list (that list starts with the playing
        stream and leaves disabled streams out, so "stream 1 of 2" is not the channel's first stream)."""
        text = line if text is None else text
        m = REF.search(line)
        hit = self._refs.get(m.group(1)) if m else None
        if hit is None:
            return text
        return re.sub(r"\b([Ss])tream \d+ of \d+\b", lambda m: "%stream %s" % (m.group(1), hit[2]), text, count=1)

    def unblock(self, channel_id, provider_id, stream_id):
        """Lift a Smart Standby block now (the Unblock button)."""
        key = (str(provider_id), str(stream_id))
        if self.health is None or not self.health.unblock(channel_id, key):
            raise LookupError("that stream is not blocked")
        with self._lock:
            self._bad.pop(key, None)
        log.info("stream %s of channel %s unblocked by hand", key[1], channel_id)
        return True

    def _path(self, key, cfg=None):
        """(provider id, stream id) of the path in use for a stream a session or engine names: a session keeps the
        one it tuned when Channels DVR goes on or off, while the channel's refs, health and marks follow the config."""
        if not key:
            return None
        from app.providers import tuners
        return tuners.keyer(cfg or self._config())({"provider": key[0], "stream_id": key[1]})

    def _blocked(self, channel_id, stream_provider):
        """Feed health blocked this stream (it still plays if every stream of the channel is blocked)."""
        health = self.health
        if health is None:
            return False
        stream, provider = stream_provider
        try:
            return health.is_blocked(channel_id, (str(provider.get("id")), str(stream.get("stream_id"))))
        except Exception:  # noqa: BLE001
            log.exception("feed health: could not read whether a stream is blocked")
            return False

    def _rank(self, channel_id, stream_provider):
        stream, provider = stream_provider
        if self.health is None:
            return (0, 0.0)
        try:
            return self.health.rank(channel_id, (str(provider.get("id")), str(stream.get("stream_id"))))
        except Exception:  # noqa: BLE001
            log.exception("feed health: could not rank a stream")
            return (0, 0.0)

    def _health(self, kind, channel_id, key, *args):
        health = self.health
        if health is None:
            return
        try:
            if kind != "lift_drm":     # its key is a set of FastChannels stream ids
                key = self._path(key)
            if kind == "switched":
                args = (self._path(args[0]),) + args[1:]
            getattr(health, kind)(channel_id, key, *args)
        except Exception:  # noqa: BLE001 - feed health never breaks streaming
            log.exception("feed health %s failed", kind)

    def _follow(self, session, ref):
        """The engine switched streams: hold the line it now uses, and show which stream it is."""
        hit = self._refs.get(ref)
        if hit is None:
            return
        pid, lid, sid = hit
        self._health("switched", session.channel_id, session.cur_key, (pid, sid))
        # The engine re-pointed itself to this stream's route when it switched (it was handed the route with the
        # URL), so the hub follows: live_egress must report where this provider is really reached from now.
        # Only the HLS engine re-points per backup; the MPEG-TS engine keeps its tuned route for every stream, so
        # its session's route does not change with a failover.
        route = self._ref_routes.get(ref) if str(getattr(session, "fmt", "") or "").lower() != "ts" else None
        marked = self._path((pid, sid))
        with self._lock:
            # The stream and its route change together, under the lock live_egress reads them with, so no reader
            # ever sees the new provider on the old route.
            session.cur_key = (pid, sid)
            if route is not None:
                session.egress_socks = route or None
                session.egress_name = "direct" if not route else ("live" if pid == session.provider_id else "failover")
            self._bad.pop(marked, None)
            for key in list(session.extra_slots):
                self._drop_locked(session, key)
            session.extra_slots = []
            # Another provider, or a move between FastChannels tuners (including the plain line). Other lines of
            # the session's own provider share one URL, so a remembered line there says nothing about the slot.
            from app.providers import fastchannels
            other = pid != session.provider_id or (lid != session.line_id and
                                                   any(map(fastchannels.is_bridge, (lid, session.line_id))))
            if other and session in self._sessions:
                self._hold_locked(session, (pid, lid))
                session.extra_slots.append((pid, lid))
            # The engine is now fetching this provider by the session's route, so a probe of it through another
            # exit stops here, as it does at a tune: otherwise the provider sees both addresses until the probe ends.
            try:
                from app import egress as egressmod
                egressmod.yield_to(pid, session.egress_socks)
            except Exception:  # noqa: BLE001 - a probe that is not stopped only costs one request
                pass
        channel = channel_of(self._config(), id=session.channel_id)
        playing = self._path((pid, sid))
        for i, st in enumerate((channel or {}).get("streams") or []):
            if (str(st.get("provider")), str(st.get("stream_id"))) == playing:
                session.stream_no = i + 1
                break

    def relimit(self, limit_of):
        """Settings changed: every viewer gets the limit it has now (share.Viewer.relimit). An HLS session is the
        source's own video for everyone who reads it: it ends, and gives its line back, once all of them have a limit."""
        now = time.time()
        with self._lock:
            sessions = list(self._sessions)
        for s in sessions:
            if getattr(s, "hls_last_seen", None) is None:
                for v in s.share.live:
                    v.relimit(limit_of)
                continue
            with self._lock:
                viewers = [v for v, seen in list(s.hls_viewers.items()) if now - seen <= self.HLS_IDLE]
            if viewers and all(limit_of(*v) for v in viewers):
                log.info("[%s] every player of this HLS stream has a quality limit now; ending it", s.name)
                s.close()

    def busy_lines(self, provider_id):
        """Ids of this provider's lines that hold a stream now (catalog and guide calls avoid them)."""
        with self._lock:
            return {lid for (pid, lid), holders in self._slots.items() if pid == provider_id and holders}

    def _lines(self, provider, stream_id=None):
        """Enabled lines that can play stream_id (any stream when None), a line released in the last LINE_COOLDOWN
        seconds last. Each bridged FastChannels stream uses its assigned tuner only.
        Plain streams use none of the bridge lines."""
        now = time.monotonic()
        lines = [l for l in provider.get("lines") or [] if l.get("enabled", True)
                 and self._line_serves(provider, l, stream_id)]
        return sorted(lines, key=lambda l: now - self._released.get((provider.get("id"), l.get("id")), -1e9)
                      < LINE_COOLDOWN)

    @staticmethod
    def _line_serves(provider, line, stream_id):
        if provider.get("type") != "fastchannels":
            return True
        from app.providers import fastchannels
        return fastchannels.line_serves(provider, line, "" if stream_id is None else stream_id)

    def _move_line(self, session):
        """Move a session to another free line of its provider (fresh login). False if there is none.
        A browser watch holding the other line gives it up."""
        provider = self._providers(self._config()).get(session.provider_id)
        if provider is None:
            return False
        pids = {session.provider_id}
        owner = object()
        evicted = False
        before = None       # (provider, line, address) at the first attempt
        try:
            for attempt in (0, 1):
                with self._lock:
                    if session.closed:
                        return False
                    if not attempt and getattr(session, "fresh", False):
                        return False   # a hand Switch already owns the session: move no reservation under it
                    if attempt:
                        # A Switch during the wait for the watch owns the session's slot and address now: leave them.
                        if (session.provider_id, session.line_id, session.url) != before:
                            return False
                    else:
                        before = (session.provider_id, session.line_id, session.url)
                    old = (session.provider_id, session.line_id)
                    sid_ = session.cur_key[1] if session.cur_key and session.cur_key[0] == session.provider_id \
                        else session.stream_id
                    fmt = session.fmt
                    if provider.get("type") == "fastchannels":
                        from app.providers import stream_format
                        fmt = stream_format(provider, sid_)
                        if fmt == "ts" and getattr(session, "hls_last_seen", None) is not None:
                            return False
                    # This session's own slot must not count against the provider-wide limit when it changes lines.
                    self._drop_locked(session, old)
                    new = next((l for l in self._lines(provider, sid_)
                                if (l.get("id") != session.line_id or fmt != session.fmt)
                                and self._free_locked(provider, l)), None)
                    if new is None:
                        self._hold_locked(session, old)
                    else:
                        self._hold_locked(session, (session.provider_id, new.get("id")))
                        old_line = (session.line_id, session.line_name)
                        session.line_id, session.line_name = new.get("id"), new.get("name") or new.get("id")
                if new is not None:
                    break
                # Only a watch on another line: one sharing this line frees nothing the move can use.
                usable = self._usable_lines([(provider, sid_)], replacing=session)
                if attempt or not self._evict_watch(pids, session.name, owner, skip=old, lines=usable):
                    return False
                evicted = True
                # The provider's lines may have changed during the wait.
                provider = self._providers(self._config()).get(session.provider_id)
                if provider is None:
                    return False
        finally:
            if evicted:
                self._done_evicting(pids, owner)
        try:
            url = self._stream_url(provider, new, sid_)
        except Exception:  # noqa: BLE001
            url = None
        if not url:
            with self._lock:
                self._drop_locked(session, (session.provider_id, session.line_id))
                session.line_id, session.line_name = old_line
                self._hold_locked(session, old)
            return False
        # A hand Switch during the lock-free URL build owns the session now (it changed the
        # address and set fresh, under the session lock): assigning our URL would silently
        # overwrite it and spawn the old stream as if switched to. Leave its state untouched.
        with session._lock:
            if before is None or (session.provider_id, session.url) != (before[0], before[2]) \
                    or getattr(session, "fresh", False):
                return False
            session.url = url
            if fmt != session.fmt:
                session.fmt, session.input_fmt, session.fresh = fmt, {}, True
        self._remember(url, session.provider_id, session.line_id, sid_)
        # The new engine starts on the stream that was playing, so a move to another line never rubber-bands.
        with self._lock:
            for key in list(session.extra_slots):
                self._drop_locked(session, key)
            session.extra_slots = []
            session.cur_key = (session.provider_id, sid_)
            # The new engine plays the session's own provider again, so it leaves by that provider's route, not by
            # a backup route a failover had switched the session to.
            self._back_home_locked(session)
        return True

    def _history_path(self, channel_id):
        folder = self.history_dir
        if folder is None:
            from app import config as configmod
            folder = os.path.join(configmod.DATA_DIR, "cache", "history")
        return os.path.join(folder, "%s.jsonl" % re.sub(r"[^0-9A-Za-z_-]", "_", str(channel_id)))

    def _history_lock(self, channel_id):
        # Only active readers, writers and waiters keep a file lock alive.
        with self._history_guard:
            return self._history_locks.setdefault(self._history_path(channel_id), threading.Lock())

    def recovery_history(self, channel_id):
        latest = {}
        try:
            with self._history_lock(channel_id), open(self._history_path(channel_id), "rb") as handle:
                lines = handle.readlines()
        except FileNotFoundError:
            return []
        for line in lines:
            try:
                row = json.loads(line)
                sid, stamp, complete = row["session_id"], row["t"], row["complete"]
                totals = {k: row["recovery"][k] for k in Recovery.fields}
                if not isinstance(sid, str) or not sid or type(stamp) is not int or type(complete) is not bool:
                    continue
                if any(v is not None and (type(v) not in (int, float) or not 0 <= v < 1e12)
                       for v in totals.values()):
                    continue
                # Writers serialize each session even if the wall clock moves back.
                latest[sid] = dict(t=stamp, complete=complete, recovery=totals)
            except (ValueError, TypeError, KeyError, RecursionError):
                continue
        return sorted(reversed(list(latest.values())), key=lambda row: row["t"], reverse=True)[:20]

    def _final_history(self, session):
        # A close may race shutdown or finish before shutdown lists sessions.
        # Never hold the file lock on the closing thread.
        with self._writers_lock:
            self._writers = {t for t in self._writers if t.is_alive()}
            if len(self._writers) >= HISTORY_WRITERS:
                log.warning("Final stream history for channel %s not saved: all writers busy", session.channel_id)
                return
            worker = threading.Thread(target=self._history, args=(session, None),
                                      name="coax-history", daemon=True)
            try:
                worker.start()
                self._writers.add(worker)
            except RuntimeError:
                log.warning("Could not schedule final stream history")

    def _history(self, session, line):
        """Order periodic and final rows for one session. Log and final history workers write."""
        with session.history_lock:
            if line is None or not session.closed:
                self._append_history(session, line)

    def _append_history(self, session, line):
        try:
            r = session.recovery
            channel_id, name = session.channel_id, session.name
            row = dict(t=round(time.time()), channel=name, line=session.line_name, status=line or "")
            if r:
                if line is not None and channel_id != r.owner:
                    self._write_history(channel_id, row)
                    row["status"] = ""
                channel_id = r.owner
                row.update(channel=r.name, session_id=r.id, complete=line is None, recovery=r.snapshot())
            self._write_history(channel_id, row)
        except Exception as exc:  # noqa: BLE001 - history is best effort
            log.warning("stream history for channel %s not saved: %s", session.channel_id, exc)

    def _write_history(self, channel_id, row):
        """Serialize rotation with appends across sessions sharing a channel file."""
        with self._history_lock(channel_id):
            path = self._history_path(channel_id)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row) + "\n")
            if os.path.getsize(path) > HISTORY_MAX:
                with open(path, "rb") as handle:
                    rows = handle.readlines()
                with open(path + ".tmp", "wb") as handle:
                    handle.writelines(rows[len(rows) // 2:])
                os.replace(path + ".tmp", path)

    # -- tune (ah4c tune()) ---------------------------------------------------------

    def open(self, uuid, client_ip, user_agent):
        """Take a line slot for this channel. None means no stream: see tune()."""
        return self.tune(uuid, client_ip, user_agent)[0]

    def cut(self, uuid, client_ip, user_agent, who):
        """This channel's stream cut into HLS for any player (app/hlscut.py): (hlscut.Cut, False) or (None, full), tuned as
        any viewer's when it does not run. who: whose player asks."""
        with self._lock:
            for key in [k for k, c in self._cuts.items() if c.viewer is None and c.idle() > hlscut.WINDOW]:
                del self._cuts[key]
            found = self._cuts.get(uuid)
            if found is None:
                ch = channel_of(self._config(), uuid=uuid)
                if ch is None or not ch.get("enabled", True):
                    return None, False
                found = self._cuts[uuid] = hlscut.Cut(ch.get("name") or uuid)
            found.touch(who)
        with found.starting:
            if found.viewer is None and not found.stands():
                viewer, full = self.view(uuid, client_ip, user_agent, who=who)
                if viewer is None:
                    return None, full
                found.run(viewer)
        return found, False

    def cut_segment(self, uuid, seq, who):
        """The segment and its timeline, or None when it is gone. Never tunes."""
        found = self._cuts.get(uuid)
        if found is None:
            return None
        found.touch(who)
        data = found.segment(seq)
        return (data, found.ads) if data is not None else None

    def _leave_cuts(self, pids, who):
        """No line is free: end the HLS streams on these providers that only this player read, as it is at another channel
        now, or that nobody has asked for in a while. A player says nothing when it stops. Whether there were any."""
        with self._lock:
            # The provider it was tuned on too: its line is held there through a failover to another one.
            left = [s for s in self._sessions if {s.provider_id, s.cur_key[0]} & pids and s.share.live and all(
                v.cut and (v.cut.idle() > self.HLS_LEFT or who is not None and v.cut.only_for(who)) for v in s.share.live)]
            for s in left:
                with s.share.cond:
                    s.share.ended = True     # nobody joins it from here on
        for s in left:
            log.info("[%s] its HLS player is at another channel or gone; giving its line up", s.name)
            try:
                s.close()
            except Exception:  # noqa: BLE001 - never a reason a tune fails
                log.exception("[%s] could not be closed", s.name)
        return bool(left)

    def view(self, uuid, client_ip, user_agent, as_sent=False, who=None):
        """tune() for a /stream connection: (share.Viewer, False) or (None, full). A stream that is already playing takes it
        in when it can (_join). as_sent: its player decodes MPEG-2 (Session.play_as_sent)."""
        found, full = self.tune(uuid, client_ip, user_agent, join=True, as_sent=as_sent, who=who)
        if found is None or isinstance(found, share.Viewer):
            return found, full
        if as_sent:
            found.play_as_sent()
        channel = channel_of(self._config(), uuid=uuid) or {"id": found.channel_id, "uuid": uuid, "name": found.name}
        return self._first_viewer(found, channel, client_ip, user_agent), False

    def _first_viewer(self, found, channel, client_ip, user_agent):
        viewer = share.Viewer(found, channel, client_ip, user_agent)
        with self._lock:
            found.share.add(viewer)
        found.client_gone = found.share.left
        return viewer

    def limited(self, viewer, limit):
        """The LimitedEngine of this viewer, or None when its player, which has had the stream itself, would get another
        codec or sound layout (a player froze on that)."""
        sound = None
        if viewer.bytes_out and viewer.session.had_video:
            sound = self._sound(viewer.session)
            if sound is None or viewer.session.share.clock(viewer) is None:
                return None
        return LimitedEngine(viewer, limit, sound)

    def _sound(self, s):
        """The sound a session sends, as the engine names it, when an encoder can go on with it and its video; else None."""
        if s.transcoded:
            return (self._engine_state(s) or {}).get("aout")
        fmt = s.input_fmt or {}
        if s.input_tracks > 1 or not (fmt.get("video") or "").startswith("H.264 "):
            return None     # with more tracks the player may be on another than the one left
        return next((out for name, out in (("Dolby Digital · 48 kHz 5.1", ["ac3", 6, "5.1"]), ("AAC-LC · 48 kHz stereo", ["aac", 2, "stereo"]))
                     if ((fmt.get("audio") or "") + " · ").startswith(name + " · ")), None)

    def leave(self, viewer):
        """A viewer's connection is over. The last one closes the session; when nobody of the session's channel is left,
        it is the channel's of the viewer who has been there longest."""
        s, moved = viewer.session, False
        with self._lock:
            known = viewer in s.share.viewers
            last = s.share.remove(viewer)
            left = s.share.live
            if known and not last and all(str(v.channel_id) != str(s.channel_id) for v in left):
                s.engine_was, v, moved = s.engine, left[0], True
                s.instance = self._instance_locked(v.channel_id)
                s.channel_id, s.uuid, s.name, s.game, s.client_ip = v.channel_id, v.uuid, v.name, v.game, v.client_ip
        if last:
            s.close()
            s.share.finish()
        elif known:
            log.info("[%s] %s left the shared stream after %.0fs, %d bytes; %d still on it", viewer.name, viewer.client_ip,
                     time.time() - viewer.started_at, viewer.bytes_out, len(left))
        if moved:
            threading.Thread(target=self._own_stream, args=(s,), daemon=True, name="coax-own-%s" % s.channel_id).start()

    def _own_stream(self, s):
        """A session another channel took over plays a stream that channel does not have (a failover or a Switch while it was
        shared): move it to one of the channel's own."""
        try:
            cfg = self._config()
            ch = channel_of(cfg, id=s.channel_id)
            was = tuple(map(str, s.cur_key))
            cur = self._path(was, cfg)
            if ch is None or cur in _enabled(ch):
                return
            tried, why = set(), "none of its own can play"
            while not s.closed and tuple(map(str, s.cur_key)) == was:     # else a Switch by hand got here first
                target = self._best_own(ch, self._providers(cfg), tried)
                if not target:
                    log.warning("[%s] stays on a stream that is not on this channel: %s", s.name, why)
                    return
                tried.add(target)
                try:
                    self.switch(s.channel_id, s.instance, *target, "Stream %s is not on this channel; switched to stream %s"
                                % (cur[1], target[1]), session=s, expect_cur=was)
                    if str(s.channel_id) != str(ch["id"]):
                        self._own_stream(s)     # that viewer left too meanwhile, and the next channel may not have it
                    return
                except (LookupError, ValueError) as exc:     # its line is taken, or another format in passthrough
                    why = exc
        except Exception:  # noqa: BLE001 - a background thread never takes coax down
            log.exception("[%s] could not go back to a stream of this channel", s.name)

    def _instance_locked(self, channel_id):
        """The first instance number no session uses for this channel, for itself or for its engine's files."""
        taken = {i for s in self._sessions for cid, i in ((s.channel_id, s.instance), s.engine) if str(cid) == str(channel_id)}
        return next(i for i in range(len(taken) + 1) if i not in taken)

    def _engines_locked(self, channel_id, instance=None):
        """The sessions whose engine runs as this channel id; with the engine's instance (it says which it is), at most one."""
        return [s for s in self._sessions if str(s.engine[0]) == str(channel_id) and instance in (None, s.engine[1])]

    def hls_timeline(self, session, state=None):
        """Only the engine knows whether it adopted the old window, including on a quick normal retune."""
        shared = session.share
        if state is None:
            # Segment requests often follow the same playlist. The engine replaces its
            # state atomically. Reuse the binding only while that exact file remains.
            cached = getattr(session, "hls_snapshot", None)
            if cached:
                try:
                    info = os.stat(self.loop_state_path(session.channel_id, session.instance))
                except OSError:
                    pass
                else:
                    if cached == (session.spawned_at, self._snapshot_id(info), shared.ads) and not session.closed:
                        return cached[2]
            state = self.loop_state(session.channel_id, session.instance)
        store_id, at = state.get("store_id"), state.get("t", 0)
        with self._lock:
            if not store_id:
                return shared.ads
            # Once the engine writes monotonic stamps, only delayed legacy reads can lack one.
            stamp = state.get("store_mono")
            if shared.store_mono is None:
                stale = stamp is None and at < shared.store_at
            else:
                stale = stamp is None or stamp < shared.store_mono
            if stale or session.closed:
                return shared.ads if shared.store_id == store_id else adbreaks.Clear()
            shared.store_at, shared.store_mono = at, stamp
            if shared.store_id != store_id:
                saved = self._hls_ads.pop(session.uuid, None)
                if saved and time.monotonic() - saved[0] < 60 and saved[1:3] == (session.instance, store_id):
                    shared.ads.resume(saved[3])
                elif shared.store_id is not None or saved:
                    shared.ads = adbreaks.Clear()
                shared.store_id = store_id
            if state.get("_snapshot"):
                session.hls_snapshot = (session.spawned_at, state["_snapshot"], shared.ads)
            return shared.ads

    def hls_device(self, session, device):
        with self._lock:
            now = time.time()
            session.hls_devices = {key: seen for key, seen in session.hls_devices.items() if now - seen <= self.HLS_IDLE}
            session.hls_devices[device] = now

    def clear_ads(self, channel, stream, at, date, device, pts=False):
        """A recording and a live tune can have different clocks. Prefer the session this device joined. pts: `at` is a time
        stamp of the video also for HLS."""
        with self._lock:
            matches, own = set(), set()
            now = time.time()
            active = []
            for s in self._sessions:
                if s.closed:
                    continue
                if stream == "hls":
                    if getattr(s, "hls_last_seen", None) is not None and str(s.channel_id) == channel:
                        matches.add(s.share.ads)
                        seen = s.hls_devices.get(device)
                        if device and seen is not None and now - seen <= self.HLS_IDLE:
                            active.append((seen, s.share.ads))
                    for v in s.share.live:
                        if str(v.channel_id) == channel and v.cut:
                            matches.add(v.cut.ads)
                            seen = v.cut.seen.get(device)
                            if device and seen is not None and now - seen <= hlscut.IDLE:
                                active.append((seen, v.cut.ads))
                    continue
                for v in s.share.live:
                    if str(v.channel_id) != channel or v.cut:
                        continue
                    if device and v.device == device:
                        # A quality switch can leave both connections alive until the old socket closes.
                        active.append((v.started_at, None if v.engine else s.share))
                    if not v.engine:
                        matches.add(s.share)
        if active:
            latest = max(seen for seen, _ in active)
            own = {timeline for seen, timeline in active if seen == latest}
            if None in own:    # the limited viewer has its own clock and no marks
                return []
        candidates = own or matches
        if len(candidates) != 1:
            return []
        shared = candidates.pop()
        return shared.during(at, date, pts) if stream == "hls" else shared.breaks(at)

    def viewed(self, engine_id, instance=None):
        """The channels behind the one session with this engine, the session's own first; [] when no session or more than
        one fits."""
        with self._lock:
            mine = self._engines_locked(engine_id, instance)
            if len(mine) != 1:
                return []
            return list(dict.fromkeys([mine[0].channel_id] + [v.channel_id for v in mine[0].share.live]))

    @staticmethod
    def _takes(s, *, handoff=False):
        """Whether a playing session can take another viewer (see _playing_for)."""
        now = time.monotonic()
        return bool(not s.closed and s.share and s.share.live and not s.share.ended and s.had_video
                    and getattr(s, "hls_last_seen", None) is None and now - s.share.pulled < share.FRESH
                    and s.no_video < share.FRESH and s.screen is None and not s.locking and not s.switch_msg
                    # Share.handoff and align verify the video buffered after the pinned picture.
                    and (handoff or not s.reserve_empty))

    def _could_play_locked(self, provider, line):
        """Whether a tune gets a slot on this line: it is free, or a browser watch or a line hold would give it up."""
        return self._free_locked(provider, line) or any(
            isinstance(x, (WatchSession, LineHold)) for x in self._slots.get((provider.get("id"), line.get("id")), ()))

    def _playing_for(self, channel_cfg, cands, as_sent=False):
        """(session, its stream) a new viewer of this channel can read, or None: one playing the very stream the tune would pick, so
        nobody gets a lower choice, or for a game channel any stream sure to have the game. Not one
        read as HLS (it has no MPEG-TS output), or one in trouble: a viewer who tunes again to get off a bad
        stream must not land on it again. Nor one with the antenna's own MPEG-2, unless as_sent."""
        from app.providers import tuners
        path = tuners.keyer(self._config())
        for sure in (True, False) if channel_cfg.get("game") is not None else (False,):
            for stream, provider in cands:
                pid, sid = provider.get("id"), stream.get("stream_id")
                if not provider.get("enabled", True) or sure and not (
                        stream.get("sure") and not self._blocked(channel_cfg.get("id"), (stream, provider))
                        and not self._is_bad(pid, sid)):
                    continue
                with self._lock:
                    for s in self._sessions:
                        if s.as_sent and not s.tc_preset and not as_sent and _is_tuner(provider):
                            continue
                        if self._takes(s) and path({"provider": s.cur_key[0],
                                                    "stream_id": s.cur_key[1]}) == (str(pid), str(sid)):
                            return s, s.cur_key
                    if not sure and not self._source_full_locked(provider, stream) \
                            and any(self._could_play_locked(provider, l) for l in self._lines(provider, sid)):
                        return None      # the tune would play this one, and nobody does yet
        return None

    def _end_message(self, channel_cfg):
        """A viewer who tunes again, as the message on screen says to, needs its line, which the others still on the message
        hold. They have no picture, and their next tune joins this one. Not a message that does not say so: it ends by
        itself, and two players on a dead channel would end each other's for ever. True when a line may be free now."""
        with self._lock:
            ending = [s for s in self._sessions if s.screen is not None and s.retune
                      and any(str(v.channel_id) == str(channel_cfg.get("id")) for v in s.share.live)]
        for s in ending:
            log.info("[%s] tuned again: ending the message the other viewers still have", s.name)
            s.close()
        return bool(ending)

    def _join(self, playing, channel_cfg, client_ip, user_agent, align=None, *, arrival=False):
        """A Viewer on what _playing_for found, or None when that ended, moved to another stream or got in trouble since."""
        session, key = playing
        viewer = share.Viewer(session, channel_cfg, client_ip, user_agent)
        viewer.joined = True

        def eligible_locked():
            return (session in self._sessions and session.cur_key == key and not viewer.dropped
                    and self._takes(session, handoff=align is not None))

        with self._lock:
            if not eligible_locked() or not session.share.add(viewer):
                return None
        if align is None and arrival and session.share.handoff(viewer, None, arrival=True, peer_only=True):
            align = viewer
        if align is None:
            # Both scans run outside the hub lock. A failed peer match permits ordinary
            # placement only while the original stream still has its reserve.
            accepted = True
            if arrival:
                with self._lock:
                    accepted = eligible_locked()
            if accepted:
                session.share.place(viewer)
        else:
            accepted = session.share.align(viewer, align)
        if accepted and (arrival or align is not None):
            with self._lock:
                accepted = eligible_locked()
        if not accepted:
            viewer.close()
            return None
        log.info("[%s] %s joined stream %s, already playing for %s", viewer.name, client_ip, session.cur_key[1], session.name)
        return viewer

    def tune(self, uuid, client_ip, user_agent, join=False, as_sent=False, who=None):
        """Take a line slot for this channel: (session, False) or (None, full). `full` is True when the channel can
        play but every line its streams could use was taken in this very attempt (the stream limit), False when it
        cannot play (unknown, switched off, no line, no address could be built).

        With every line busy, a stream whose viewers have all hung up, then a browser watch, then a line hold, on one of the
        channel's providers gives its line up: a tune or a recording always wins over a watch or a probe.

        join: a share.Viewer on a stream already playing can come back instead of a session (view). who: whose player
        this is, see _leave_cuts."""
        cfg = self._config()
        channel_cfg = channel_of(cfg, uuid=uuid)
        if channel_cfg is None or not channel_cfg.get("enabled", True):
            return None, False
        start = (channel_cfg.get("game") or {}).get("start")
        if isinstance(start, (int, float)) and time.time() < start:
            log.info("[%s] %s", channel_cfg.get("name"), GAME_EARLY % _clock(cfg, start))
        providers = self._providers(cfg)
        # Health before preference (CodeRabbit review, PR #48): a just-failed FastChannels feed must not
        # outrank a healthy IPTV one at tune time; the provider rank breaks ties among the healthy.
        streams = self._candidates(channel_cfg, providers)
        if channel_cfg.get("game") is not None:
            # Stored game refs have no names and may predate a catalog change or a new quality rule.
            streams = ((s, p) for s, p in streams if not _is_uhd(p.get("id"), s))
        cands = sorted(self._in_order(channel_cfg, streams),
                       key=lambda sp: (self._blocked(channel_cfg.get("id"), sp),
                                       self._is_bad(sp[1].get("id"), sp[0].get("stream_id")),
                                       _stream_rank(channel_cfg, sp[1])))
        playing = self._playing_for(channel_cfg, cands, as_sent) if join else None
        if playing is not None and not self._recorded(cfg, channel_cfg, client_ip):
            viewer = self._join(playing, channel_cfg, client_ip, user_agent)
            if viewer is not None:
                return viewer, False
        session, full = self._open(channel_cfg, cands, client_ip, user_agent)
        pids = {p.get("id") for _s, p in cands if p.get("enabled", True)}
        if session is None and full and self._sweep_hls_idle(self.HLS_LEFT, on_full=[(p, s) for s, p in cands]):
            session, full = self._open(channel_cfg, cands, client_ip, user_agent)   # a viewer going through channels leaves these
        if session is None and full and self._leave_cuts(pids, who):
            session, full = self._open(channel_cfg, cands, client_ip, user_agent)
        if session is None:
            owner = object()   # this tune's own guard: another tune ending never lifts it
            try:
                # What a player that changed channel left gives its line up first, then a browser watch, then a hold.
                usable = self._usable_lines([(p, s.get("stream_id")) for s, p in cands if p.get("enabled", True)])
                for evict in (self._end_left, self._evict_watch, self._evict_hold):
                    if evict(pids, channel_cfg.get("name"), owner, lines=usable):
                        session, full = self._open(channel_cfg, cands, client_ip, user_agent)
                        if session is not None:
                            break
            finally:
                self._done_evicting(pids, owner)
        if session is None and self._end_message(channel_cfg):
            session, full = self._open(channel_cfg, cands, client_ip, user_agent)
        if session is None and playing is not None:
            session = self._join(playing, channel_cfg, client_ip, user_agent)   # a recording: shared beats none
        if session is None:
            log.warning("[%s] no free line for any stream of this channel", channel_cfg.get("name"))
        return session, full

    def _open(self, channel_cfg, cands, client_ip, user_agent, bridge_only=False, replacing=None):
        """Take the first free line for the first stream that can use one: (session, False), or (None, full) where
        `full` says every line was busy. A free line whose address cannot be built does not count as busy."""
        egress_settings = self._config().get("egress") or {}
        busy = free = False
        for stream, provider in cands:
            if not provider.get("enabled", True):
                continue
            for line in self._lines(provider, stream.get("stream_id")):
                with self._lock:
                    if bridge_only and self._bridges_locked((provider["id"], str(stream["stream_id"]))):
                        return None, False
                    limit = self._source_full_locked(provider, stream, replacing)
                    if limit:
                        log.info("[%s] stream %s is skipped: its service has all %d of its streams playing",
                                 channel_cfg.get("name"), stream.get("stream_id"), limit)
                        busy = True
                        break
                    if not self._free_locked(provider, line):
                        busy = True
                        continue
                    free = True
                    # Reserve before building the URL so a concurrent tune cannot take it.
                    session = Session(self, channel_cfg, provider, line, stream, None, client_ip, user_agent)
                    self._route_locked(session, provider, egress_settings)
                    session.instance = self._instance_locked(session.channel_id)
                    self._hold_locked(session, (provider.get("id"), line.get("id")))
                    self._sessions.append(session)
                    session.on_air = True
                try:
                    session.url = self._stream_url(provider, line, str(stream.get("stream_id")))
                except Exception as exc:  # noqa: BLE001
                    log.warning("[%s] cannot build a URL for stream %s on %s/%s: %s", session.name,
                                stream.get("stream_id"), provider.get("id"), line.get("id"), exc)
                if not session.url:
                    self._release(session)
                    continue  # this line can't serve the stream (pattern, missing stream); try the next
                self._remember(session.url, provider.get("id"), line.get("id"), stream.get("stream_id"))
                try:
                    from app.providers import stream_format
                    session.fmt = stream_format(provider, stream) or session.fmt
                except Exception:  # noqa: BLE001
                    pass
                log.info("[%s] %s tuned stream %s on %s / %s", session.name, client_ip, session.stream_id,
                         session.provider_name, session.line_name)
                return session, False
        return None, busy and not free

    def _route_locked(self, session, provider, egress_settings):
        """Decide the address a new session leaves by, then fixed for its life (app/egress.py). Holds `_lock`.
        Off or unanswered, this is direct."""
        try:
            from app import egress as egressmod
            from app.providers.net import NO_LIVE
            if egressmod.direct_only(provider):
                # FastChannels and HDHomeRun always go direct: no endpoint, warp included, whatever the
                # settings or a live session of this provider say (the live route is forced direct in
                # _live_egress_locked too; this keeps the tune's own decision free of any reuse).
                session.egress_name, session.egress_socks = egressmod.DIRECT, None
                session.home_socks = None
                egressmod.yield_to(provider.get("id"), None)
                return
            # A provider already playing on this coax keeps that route: reaching it from a second
            # address at the same moment is exactly what the one-route-per-provider rule exists to
            # prevent, and a fresh tune has no reason to land on a different exit than the stream
            # beside it. `settings` stays the deciding authority; this only says "the same one".
            route = self._live_egress_locked(provider.get("id"))
            if route != NO_LIVE:
                session.egress_socks = route or None
                session.egress_name = "direct" if not route else "live"
            else:
                name, socks = egressmod.endpoint_for(egress_settings, provider.get("id"), kind=provider.get("type"))
                session.egress_name, session.egress_socks = name, socks
            session.home_socks = session.egress_socks
            # A probe of this provider on another exit stops now, so the panel is not reached from
            # two addresses while the stream starts.
            egressmod.yield_to(provider.get("id"), session.egress_socks)
        except Exception:  # noqa: BLE001 - egress is a preference, never a reason a tune fails
            log.exception("[%s] egress lookup failed; using direct", session.name)

    # -- browser watch (Guide page) ----------------------------------------------------------------------------------

    def refusal(self, provider_id, stream_id):
        """Why no line would help this stream: "never" (fcsources.refused), "full" (its source) or ""."""
        from app.providers import fcsources
        provider = self._providers(self._config()).get(provider_id)
        if fcsources.refused(provider, {"stream_id": stream_id}):
            return "never"
        with self._lock:
            return "full" if self._source_full_locked(provider, {"stream_id": stream_id}) else ""

    def open_watch(self, provider_id, stream_id, name, client_ip, user_agent):
        """Take a free line of this provider for a browser watch of one stream. None when the provider is unknown or
        switched off, or no line is free: a watch never takes a line from anything."""
        cfg = self._config()
        provider = self._providers(cfg).get(provider_id)
        if provider is None or not provider.get("enabled", True):
            return None
        stream = {"provider": provider_id, "stream_id": str(stream_id)}
        if self.refusal(provider_id, stream_id):
            return None
        egress_settings = cfg.get("egress") or {}
        for line in self._lines(provider, stream_id):
            with self._lock:
                if self._evicting_locked(provider_id):
                    return None   # a tune is freeing a line of this provider: it is not for a watch
                if not self._free_locked(provider, line) or self._source_full_locked(provider, stream):
                    continue
                self._watches += 1
                watch = WatchSession(self, "w%d" % self._watches, name, provider, line, stream, None,
                                     client_ip, user_agent)
                self._route_locked(watch, provider, egress_settings)
                self._hold_locked(watch, (provider.get("id"), line.get("id")))
                self._sessions.append(watch)
                watch.on_air = True
            try:
                watch.url = self._stream_url(provider, line, str(stream_id))
            except Exception as exc:  # noqa: BLE001
                log.warning("[%s] cannot build a URL for stream %s on %s/%s: %s", watch.name, stream_id,
                            provider.get("id"), line.get("id"), exc)
            if not watch.url:
                watch.reason = "stopped"
                self._release(watch)
                continue
            self._remember(watch.url, provider.get("id"), line.get("id"), stream_id)
            try:
                from app.providers import stream_format
                watch.fmt = stream_format(provider, stream) or watch.fmt
            except Exception:  # noqa: BLE001
                pass
            log.info("[%s] %s watching stream %s on %s / %s", watch.name, client_ip, watch.stream_id,
                     watch.provider_name, watch.line_name)
            return watch
        return None

    def _usable_lines(self, pairs, replacing=None):
        """{(provider id, line id)} where a freed slot helps these (provider, stream id) pairs: the lines each stream
        can use, and every line of a provider whose total limit (max_streams) is what is full. For a stream whose
        subscription source is full, the streams on that source themselves: another one on its line frees nothing."""
        from app.providers import fcsources
        keys = set()
        with self._lock:
            for provider, stream_id in pairs:
                pid = provider.get("id")
                if self._source_full_locked(provider, {"stream_id": stream_id}, replacing):
                    name = fcsources.of(provider, {"stream_id": stream_id})[0]
                    keys |= set(self._on_source_locked(provider, name))
                    continue
                keys |= {(pid, l.get("id")) for l in self._lines(provider, stream_id)}
                if self._provider_full_locked(provider, replacing):
                    keys |= {k for k in self._slots if k[0] == pid}
        return keys

    def _end_left(self, provider_ids, for_name, owner, lines=None):
        """End the streams on these lines (as in _evict_watch) whose viewers have all hung up. A player that changes channel
        hangs up and tunes at once, but its old stream notices only when it next writes or looks (up to a second). One
        already ending is waited for, engine and all. Always True: one may also have ended since the tune looked."""
        with self._lock:
            held = {s for key, holders in self._slots.items() if key[0] in provider_ids for s in holders
                    if isinstance(s, Session) and not isinstance(s, WatchSession)
                    and (lines is None or key in lines or s in lines)}
        gone = [v for s in held for v in s.share.live if v.gone()]
        if gone or any(s.closed or s.share.ended for s in held):
            with self._lock:
                self._start_evicting_locked(provider_ids, owner)     # the line is for the tune, as in _evict_watch
        for viewer in gone:
            viewer.close()      # only the last one ends the stream (leave)
        ending = [s for s in held if s.closed or s.share.ended]
        if ending:
            log.info("[%s] every line is busy: taking the line of a stream nobody watches any more", for_name)
            if not self.released_within(ending, 2 * STOP_TIMEOUT + 1.0):
                log.warning("[%s] a stream nobody watches any more is still stopping; its line stays busy", for_name)
        return True

    def _evict_watch(self, provider_ids, for_name, owner, skip=None, lines=None, guard=None):
        """Stop one browser watch holding a line of these providers. True once its engine is dead and its line
        released (WatchSession.stop kills, then releases). A watch already stopping (closed, its engine still dying)
        is waited for first: its line frees by itself, and no playing watch is stopped for nothing. A watch another tune
        is already stopping or waiting for is that tune's line, so it is skipped. A watch on the line `skip`
        ((provider id, line id)) is left alone, and with `lines` (a set of such keys, or of watches) only a watch on one
        of those, or one of them, is stopped. A bridge rechecks capacity under the lock before claiming a watch."""
        with self._lock:
            if guard and not guard():
                return False
            watches = [s for key, holders in self._slots.items() if key[0] in provider_ids and key != skip
                       for s in holders if isinstance(s, WatchSession) and not s.claimed
                       and (lines is None or key in lines or s in lines)]
            watch = next((s for s in watches if s.closed), None) or next(iter(watches), None)
            if watch is None:
                return False
            watch.claimed = True
            # The freed line is for the tune: a hold must not grab it meanwhile.
            self._start_evicting_locked(provider_ids, owner)
        if watch.closed:
            log.info("[%s] every line is busy: waiting for %s on %s / %s to stop", for_name, watch.name,
                     watch.provider_name, watch.line_name)
        else:
            log.info("[%s] every line is busy: stopping %s on %s / %s to free its line", for_name, watch.name,
                     watch.provider_name, watch.line_name)
            watch.stop("taken")
        # A stop already under way on another thread returns at once: wait until that one has killed and released.
        if not self.released_within([watch], 2 * STOP_TIMEOUT + 1.0):
            log.warning("[%s] %s is still stopping; its line stays busy", for_name, watch.name)
            with self._lock:
                watch.claimed = False   # a later tune may wait for this same dying watch instead of stopping another
            self._done_evicting(provider_ids, owner)
            return False
        return True

    def _start_evicting_locked(self, provider_ids, owner):
        """Keep watches and holds off these providers' lines while `owner` (one tune) frees one. Holds
        `_lock`. Each tune has its own entry, so one tune finishing never lifts another's; the deadline is a backstop."""
        deadline = time.monotonic() + 10.0
        for pid in provider_ids:
            self._evicting.setdefault(pid, {})[owner] = deadline

    def _evicting_locked(self, provider_id):
        """True while any tune is freeing a line of this provider. Holds `_lock`."""
        now = time.monotonic()
        return any(deadline > now for deadline in (self._evicting.get(provider_id) or {}).values())

    def _done_evicting(self, provider_ids, owner):
        with self._lock:
            for pid in provider_ids:
                owners = self._evicting.get(pid)
                if owners is not None:
                    owners.pop(owner, None)
                    if not owners:
                        self._evicting.pop(pid, None)

    # -- line holds (the egress probe) ------------------------------------------------------------------------------

    def line_hold(self, provider_id, name, stop):
        """Take a line slot without a stream, like a tune does. None when every line of the provider is busy.
        `stop` ends the holder's provider connection; the hub calls it (then releases) to free the line for a tune."""
        provider = self._providers(self._config()).get(provider_id)
        if provider is None or not provider.get("enabled", True):
            return None
        for line in self._lines(provider):
            with self._lock:
                if self._evicting_locked(provider_id):
                    return None   # a tune is taking a line here: it must not be grabbed back
                if self._free_locked(provider, line):
                    hold = LineHold(provider, line, name, stop)
                    self._hold_locked(hold, (hold.provider_id, hold.line_id))
                    return hold
        return None

    def line_release(self, hold):
        with self._lock:
            self._drop_locked(hold, (hold.provider_id, hold.line_id))

    def _evict_hold(self, provider_ids, for_name, owner, lines=None, guard=None):
        """Stop one holder of a line of these providers (of `lines` only, as in _evict_watch). True when a line was
        freed."""
        with self._lock:
            if guard and not guard():
                return False
            holds = [h for key, holders in self._slots.items() if key[0] in provider_ids
                     for h in holders if isinstance(h, LineHold) and (lines is None or key in lines or h in lines)]
            if holds:
                self._start_evicting_locked(provider_ids, owner)
        for hold in holds:
            log.info("[%s] every line is busy: stopping %s on %s / %s to free its line", for_name, hold.name,
                     hold.provider_name, hold.line_name)
            try:
                hold.stop()
            except Exception:  # noqa: BLE001
                log.exception("could not stop %s", hold.name)
                self.line_release(hold)
            # The holder gives its line back once its provider connection is gone, from whichever thread sees that
            # (a stop already under way elsewhere, or a connection still opening at a slow panel). Wait for it.
            if not self.released_within([hold], HOLD_STOP_WAIT):
                log.warning("[%s] %s still has a provider connection open; its line stays busy", for_name, hold.name)
                self._done_evicting(provider_ids, owner)
                return False
            return True
        return False

    def released_within(self, holds, timeout):
        """Wait up to `timeout` seconds for every one of `holds` (sessions, watches, line holds) to give its line slot
        back. True once all have."""
        holds = list(holds)
        deadline = time.monotonic() + timeout
        while any(self.holding(h) for h in holds) and time.monotonic() < deadline:
            time.sleep(0.05)
        return not any(self.holding(h) for h in holds)

    def holding(self, hold):
        """True while `hold` still has its line slot."""
        with self._lock:
            return any(h is hold for h in self._slots.get((hold.provider_id, hold.line_id), []))

    # -- queries --------------------------------------------------------------------

    def _home_route_locked(self, session):
        """The route `session` must use for its own provider right now ("" = direct). Holds `_lock`.

        Its tune-time route, unless that provider is playing in another session by another route meanwhile (an
        automatic pick moved while this session was failed over elsewhere): then that live route, so the provider is
        never reached from two addresses when this session comes back to it.
        """
        from app.providers.net import NO_LIVE

        live = self._live_egress_locked(session.provider_id, exclude=session)
        if live is not NO_LIVE:
            return live or ""
        return getattr(session, "home_socks", None) or ""

    def _back_home_locked(self, session):
        """The session's stream is its own provider's again (a hand switch, a line move): take that route."""
        route = self._home_route_locked(session)
        session.egress_socks = route or None
        session.home_socks = route or None
        if not route:
            session.egress_name = "direct"
        elif session.egress_name in ("direct", "failover"):     # what it was called on the stream it leaves
            session.egress_name = "live"
        try:
            from app import egress as egressmod
            egressmod.yield_to(session.provider_id, session.egress_socks)
        except Exception:  # noqa: BLE001 - a probe that is not stopped only costs one request
            pass

    def _backup_route_locked(self, own, provider, cfg):
        """The SOCKS address a failover onto this provider's stream must leave by ("" = direct). Holds `_lock`.

        The session's own provider: the route it was tuned on. A provider already playing somewhere: that stream's
        route, so it is never reached from a second address. Otherwise the route configured for that provider now.
        """
        from app.providers.net import NO_LIVE

        pid = provider.get("id")
        try:
            from app import egress as egressmod
            fc = egressmod.direct_only(provider)
        except Exception:  # noqa: BLE001
            fc = False
        if fc:
            return ""   # FastChannels is reached direct, always
        if str(pid) == str(own.provider_id):
            return self._home_route_locked(own)
        live = self._live_egress_locked(pid)
        if live is not NO_LIVE:
            return live or ""
        try:
            from app import egress as egressmod
            name, socks = egressmod.endpoint_for(cfg.get("egress"), pid, kind=provider.get("type"))
            return "" if name == egressmod.DIRECT else (socks or "")
        except Exception:  # noqa: BLE001 - a route lookup must never cost a backup stream
            log.exception("backup route lookup failed for provider %s; it will use direct", pid)
            return ""

    def backup_urls(self, channel_id):
        """The URLs of `backup_streams`, in order."""
        return [url for url, _ in self.backup_streams(channel_id)]

    def backup_streams(self, channel_id, instance=None):
        """The streams the channel's engine may fail over to by itself, in order, as (URL, route) pairs.

        The route is the SOCKS address that stream must leave by ("" = direct), decided in this same call and
        returned with its URL: a separate shared map read after the call could be replaced by another request in
        between, and the engine would then get the wrong route, or none.

        An engine plays only its own format, and tsloop reaches every stream by its own tuned route. So the engine
        gets the playing stream plus the streams it can play that rank before the first one it cannot; that one is
        the hub's to switch to (`_engine_stuck`), so the channel's order holds across engines. Returns [] unless
        exactly one session runs the channel, or `instance` says which one asks."""
        own, _cfg, plan = self._failover_plan(channel_id, instance=instance)
        if own is None:
            return []
        hand, cut = [], False
        for provider, line, stream_id, route, reach, bad, playing in plan:
            if playing and not reach and provider.get("type") == "fastchannels":
                continue   # same channel ID, but a refreshed bridge now requires another engine
            if playing or (reach and not cut):
                hand.append((provider, line, stream_id, route))
            elif not reach and not bad and not _no_antenna(own, provider):     # which the hub never switches to
                cut = True
        out = []
        for provider, line, stream_id, route in hand:
            try:
                url = self._stream_url(provider, line, stream_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("backup URL for stream %s on %s failed: %s", stream_id, provider.get("id"), exc)
                continue
            if url:
                self._remember(url, provider.get("id"), line.get("id"), stream_id)
                # The exit THIS stream would leave by (decided under the lock above), sent with every URL: an
                # absent route would leave the engine on whatever route it last used, which after a failover can
                # be another provider's.
                out.append((url, route))
                for ref in url_refs(url):
                    if len(self._ref_routes) > 5000:
                        for old_ref in list(self._ref_routes)[:2500]:
                            self._ref_routes.pop(old_ref, None)
                    self._ref_routes[ref] = route
        return out

    def passthrough_locked(self, channel_id, instance=None):
        """True once the channel's one session plays in passthrough and video has reached the DVR: its engine has
        no backups from then on, the stream it was tuned on included (it may have left it before the first video)."""
        with self._lock:
            mine = self._engines_locked(channel_id, instance)
        return (len(mine) == 1 and mine[0].had_video and not mine[0].tc_preset
                and str(self._config().get("transcode") or "off") == "off")

    def home_full(self, channel_id, instance=None):
        """Whether this engine left the stream it was tuned on and that stream's source is full since: both engines add
        that stream to their backups by themselves unless told not to."""
        providers = self._providers(self._config())
        with self._lock:
            for s in self._engines_locked(channel_id, instance):
                home = next((self._refs[r] for r in url_refs(s.url) if r in self._refs),
                            (s.provider_id, None, s.stream_id))     # _remember forgets the oldest addresses
                if (home[0], home[2]) != s.cur_key \
                        and self._source_full_locked(providers.get(home[0]), {"stream_id": home[2]}, s):
                    return True
        return False

    def _failover_plan(self, channel_id, session=None, instance=None):
        """(session, config, plan): every usable stream of the channel in failover order for its one session, as
        (provider, line, stream id, route, reach, bad, playing). `reach`: the session's engine can play it itself
        (same format; for MPEG-TS also the same route). (None, config, []) unless exactly one session runs it, or `session`
        names one of those that do, or `instance` its engine. channel_id is the one the engine runs as; the streams are
        those of the channel the session is for now. With viewers from other channels too, the streams all of them have come first.

        Streams on the running session's provider use the session's own line. A stream on another provider is
        included only if that provider has a free line right now; nothing is reserved, because the engine reads
        this list often (status checks) and a held slot would block other channels. If a failover and a new tune
        race for the same last line, the provider answers busy and the engine moves on. Disabled providers and
        lines are skipped."""
        cfg = self._config()
        engine_id = channel_id
        with self._lock:
            channel_id, guests = next(((s.channel_id, {v.channel_id for v in s.share.live} - {s.channel_id})
                                       for s in self._engines_locked(engine_id, instance) if session in (None, s)),
                                      (channel_id, ()))
        channel_cfg = channel_of(cfg, id=channel_id)
        if channel_cfg is None:
            return None, cfg, []
        guests = [_enabled(ch) for ch in (channel_of(cfg, id=g) for g in guests) if ch]
        providers = self._providers(cfg)
        # One snapshot for the format map and the plan.
        snap = list(self._candidates(channel_cfg, providers))
        with self._lock:
            tuned = [s.cur_key for s in self._engines_locked(engine_id, instance) if session in (None, s)]
        # A path that changed under a running session: {its stream on the path in use: what the session runs}.
        was = (str(tuned[0][0]), str(tuned[0][1])) if len(tuned) == 1 else None
        now_on = self._path(was, cfg)
        moved = {now_on: was} if was and now_on != was and was[0] in providers else {}
        ts = {}   # outside the lock: the format may need a catalog lookup
        uhd = set()
        grp = {}  # (provider, group) per stream: what a stream of the same source shares with the playing one
        for stream, provider in snap:
            try:
                from app.providers import stream_format
                fmt = stream_format(provider, stream) or provider.get("format") or ""
            except Exception:  # noqa: BLE001
                fmt = provider.get("format") or ""
            key = (str(provider.get("id")), str(stream.get("stream_id")))
            ts[key] = str(fmt).lower() == "ts"
            if _is_uhd(provider.get("id"), stream):
                uhd.add(key)
            grp[key] = (key[0], _group(provider.get("id"), stream))
        plan = []
        with self._lock:
            mine = [s for s in self._engines_locked(engine_id, instance) if session in (None, s)]
            if len(mine) != 1 or str(mine[0].channel_id) != str(channel_id):    # or another channel just took it over
                # None: nothing streams this channel, so nothing may connect for it. More than
                # one, and the request does not say which engine asks: any URL could land on the
                # other session's line. Each engine then stays on its own stream.
                return None, cfg, []
            own = mine[0]
            cands = sorted(self._in_order(channel_cfg, snap),
                           key=lambda sp: (self._blocked(channel_id, sp),
                                           self._is_bad(sp[1].get("id"), sp[0].get("stream_id")),
                                           _stream_rank(channel_cfg, sp[1])))
            if any(not self._blocked(channel_id, sp) for sp in cands):
                cands = [sp for sp in cands if not self._blocked(channel_id, sp)]
            playing = (str(own.cur_key[0]), str(own.cur_key[1]))
            playing = next((on for on, real in moved.items() if real == playing), playing)
            # Automatic failover never chooses a 4K/UHD feed, whatever tier would reach it (the engine's
            # own switches and _engine_stuck's cross-engine switch both work from this plan). A 4K feed
            # the user put on the channel by hand still tunes and Switches; while one is playing it stays
            # in the plan (the engine must know where it is) and failover from it goes to a non-4K stream.
            if uhd:
                cands = [sp for sp in cands
                         if (str(sp[1].get("id")), str(sp[0].get("stream_id"))) == playing
                         or (str(sp[1].get("id")), str(sp[0].get("stream_id"))) not in uhd]
            if own.had_video and not own.tc_preset and str(cfg.get("transcode") or "off") == "off":
                # Passthrough: no automatic failover once video has reached the DVR. A backup can carry other
                # codecs or another frame rate, and a player that set its decoders up for the first stream
                # freezes on it. The engine gets only the stream playing now; Switch on the Status page still
                # moves it by hand. Before the first stream data (had_video: any packet but keepalive) no player
                # has set anything up, so a stream that is dead at the tune fails over like any other.
                cands = [sp for sp in cands if (str(sp[1].get("id")), str(sp[0].get("stream_id"))) == playing]
            # Failover order: a stream that just failed is last, then by provider type (HDHomeRun >
            # FastChannels > IPTV), then by score within the type. The playing stream stays first so
            # the engine knows where it is; the engine tries the rest in this order. Within a provider type the
            # streams of the playing stream's own group (same provider) go after the others, whatever their
            # score: one source's feeds tend to fail together (DAZN UK 08 and 09 dead beside a working DAZN CA).
            # A game channel is the exception to the type, group and score parts: it keeps its stored order.
            if self.health is not None:
                game = channel_cfg.get("game") is not None    # its own order also beats the group and the score
                here = None if game else grp.get(playing)
                rank = (lambda sp: 0) if game else (lambda sp: self._rank(channel_id, sp))
                kin = lambda sp: bool(here and here[1]) and \
                    grp.get((str(sp[1].get("id")), str(sp[0].get("stream_id")))) == here   # noqa: E731
                cands.sort(key=lambda sp: (0 if (str(sp[1].get("id")), str(sp[0].get("stream_id"))) == playing else 1,
                                           self._is_bad(sp[1].get("id"), sp[0].get("stream_id")),
                                           _stream_rank(channel_cfg, sp[1]), kin(sp), rank(sp)))
            if guests:
                def shared(sp):
                    key = (str(sp[1].get("id")), str(sp[0].get("stream_id")))
                    return key != playing, self._is_bad(sp[1].get("id"), key[1]), not all(key in g for g in guests)
                cands.sort(key=shared)
            own_ts = str(getattr(own, "fmt", "") or "").lower() == "ts"
            for stream, provider in cands:
                on = (str(provider.get("id")), str(stream.get("stream_id")))
                real = moved.get(on) if on == playing else None
                if real:
                    provider, stream = providers[real[0]], dict(stream, provider=real[0], stream_id=real[1])
                elif not provider.get("enabled", True):
                    continue
                if on != playing and self._source_full_locked(provider, stream, own):
                    continue
                pid = provider.get("id")
                route = self._backup_route_locked(own, provider, cfg)
                sid = stream.get("stream_id")
                key = (str(pid), str(sid))
                # tsloop reaches every stream by its own tuned route; a stream that must leave by another one
                # (a VPN'd backup of a direct tuner, say) needs a new engine, as a stream of the other format does.
                # What the session runs is within its engine's reach by definition.
                reach = bool(real) or (ts.get(key, False) == own_ts
                                       and (not own_ts or route == (own.egress_socks or ""))
                                       # An antenna needs a transcoding engine: never into a passthrough one.
                                       and (not _is_tuner(provider) or bool(own.tc_preset)))
                lines = [l for l in provider.get("lines") or [] if l.get("enabled", True)
                         and self._line_serves(provider, l, sid)]
                own_line = next((l for l in lines if l.get("id") == own.line_id), None) \
                    if pid == own.provider_id else None
                if pid == own.provider_id and (own_line is not None or provider.get("type") != "fastchannels"):
                    line = own_line
                else:
                    # Another provider, or the other line of a FastChannels provider (its DRM bridge line or back).
                    held = [k[1] for k in own.extra_slots if k[0] == pid]
                    # Only a retune of the playing stream on a new engine replaces its slot. A probe needs a free one.
                    replacing = own if on == playing and not reach else None
                    line = next((l for l in lines if l.get("id") in held), None) or \
                        next((l for l in self._lines(provider, sid) if self._free_locked(provider, l, replacing)), None)
                    if line is None and on == playing and reach and provider.get("type") == "fastchannels":
                        # Moved to another line (a DRM bridge) while the provider's stream limit is full, with this very
                        # session: only a new engine, which gives up its slot first, can take it there.
                        line = next((l for l in self._lines(provider, sid) if self._free_locked(provider, l, own)), None)
                        reach = line is None
                if line is not None:
                    plan.append((provider, line, key[1], route, reach, self._is_bad(*on), on == playing))
        return own, cfg, plan

    @staticmethod
    def _engine_state(s):
        """The engine's state file (written every second); None if not fresh."""
        script = "tsloop" if str(s.fmt).lower() == "ts" else "hlsloop"
        name = "%s-%s%s.json" % (script, hashlib.md5(("ch%s" % s.engine[0]).encode()).hexdigest(),
                                  "~%d" % s.engine[1] if s.engine[1] else "")
        try:
            path = os.path.join("/tmp", name)
            if time.time() - os.path.getmtime(path) > 5:
                return None
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _live_reserve(self, s):
        try:
            return int(round(float((self._engine_state(s) or {})["res"])))
        except (KeyError, ValueError, TypeError):
            return None

    def _stream_no(self, cfg, s):
        """Which enabled stream plays, in the channel's current order (1 = main), for the card's badge. Worked out
        from the stream playing now, so a tune that skipped a blocked main, a drag or a promotion cannot leave
        the badge stale."""
        ch = channel_of(cfg, id=s.channel_id) or {}
        cur = self._path(s.cur_key, cfg)
        enabled = [(str(r.get("provider")), str(r.get("stream_id"))) for r in ch.get("streams") or []
                   if not r.get("disabled")]
        if cur in enabled:
            return enabled.index(cur) + 1
        return s.stream_no     # tuning (nothing plays yet), or a stream no longer in the channel

    def _feeds_view(self, cfg, s):
        """Every stream of the session's channel for the card: which plays, which is disabled or blocked."""
        from app.providers import fcsources
        try:
            ch = channel_of(cfg, id=s.channel_id) or {}
            providers = self._providers(cfg)
            try:
                from app.providers import catalog as cat
            except Exception:  # noqa: BLE001
                cat = None
            cur = self._path(s.cur_key, cfg)
            out = []
            for ref in ch.get("streams") or []:
                pid, sid = str(ref.get("provider")), str(ref.get("stream_id"))
                p = providers.get(pid) or {}
                info = {}
                if cat is not None:
                    try:
                        info = cat.find_stream(pid, sid) or {}
                    except Exception:  # noqa: BLE001
                        info = {}
                blk = None
                if self.health is not None:
                    try:
                        blk = self.health.block_info(s.channel_id, (pid, sid))
                    except Exception:  # noqa: BLE001
                        blk = None
                out.append({"provider": pid, "provider_name": p.get("name") or pid, "stream_id": sid,
                            "name": info.get("name", ""), "group": info.get("group", ""),
                            **fcsources.marks(p, ref),
                            "disabled": bool(ref.get("disabled")), "playing": (pid, sid) == cur, "blocked": bool(blk),
                            "blocked_until": blk["until"] if blk else None, "block_why": blk["why"] if blk else ""})
            return out
        except Exception:  # noqa: BLE001
            log.exception("could not list the streams of channel %s for the Status page", s.channel_id)
            return []

    def stop_viewer(self, viewer_id):
        """Disconnect one response. A later tune, even from the same device, has a different id."""
        with self._lock:
            for s in self._sessions:
                if s.closed:
                    continue
                for v in s.share.live:
                    if viewer_id and v.viewer_id == viewer_id and not v.cut:
                        v.drop()
                        log.info("[%s] disconnected one viewer from the Status page", s.name)
                        return
        raise LookupError("This viewer is no longer connected.")

    def stop(self, channel_id, instance=0):
        """End a playing session now (the Status page's Stop button): its engine goes and its line is released.
        The DVR sees the stream end. Returns the channel's name."""
        with self._lock:
            s = next((x for x in self._sessions
                      if str(x.channel_id) == str(channel_id) and x.instance == int(instance or 0)), None)
        if s is None or s.closed:
            raise LookupError("this channel is not playing")
        log.info("[%s] stopped from the Status page", s.name)
        s.close()
        return s.name

    def switch(self, channel_id, instance, provider_id, stream_id, why=None, *, session=None, expect_disabled=None,
               expect_cur=None, held=None, keep_picked=False):
        """Move a playing session to another stream of its channel now (the Switch button).
        session: move only this session (a new DVR connection can take a closed one's instance number).
        held: a line the caller holds for the session and has read the stream on: the switch takes that line or is refused,
        and the caller gives it back unless the switch happened. keep_picked: do not leave a hand-picked stream."""
        provider_id, stream_id = str(provider_id), str(stream_id)
        cfg = self._config()
        ch = channel_of(cfg, id=channel_id)
        if ch is None:
            raise LookupError("unknown channel")
        refs = ch.get("streams") or []
        i = next((k for k, r in enumerate(refs)
                  if str(r.get("provider")) == provider_id and str(r.get("stream_id")) == stream_id), None)
        if i is None:
            raise LookupError("that stream is not on this channel")
        if refs[i].get("disabled"):
            raise ValueError("that stream is disabled")
        provider = self._providers(cfg).get(provider_id)
        if provider is None or not provider.get("enabled", True):
            raise ValueError("that stream's provider is not enabled")
        from app.providers import fcsources
        if fcsources.refused(provider, refs[i]):
            raise ValueError("Sling plays this channel on one device at a time, so coax never uses it from Sling")
        owner = object()
        evicted = False
        s = None        # the session found at the first attempt
        try:
            for attempt in (0, 1):
                with self._lock:
                    if attempt:
                        # The DVR connection may have left during the wait and a new one taken its instance number.
                        if s.closed or s not in self._sessions:
                            raise LookupError("this channel is not playing")
                    else:
                        s = next((x for x in self._sessions
                                  if str(x.channel_id) == str(channel_id) and x.instance == int(instance or 0)), None)
                        if s is None or s.closed or (session is not None and s is not session):
                            raise LookupError("this channel is not playing")
                    now_on = tuple(map(str, s.cur_key or ()))
                    if (_no_antenna(s, provider) and now_on != (provider_id, stream_id)
                            and expect_cur in (None, now_on)):
                        raise ValueError("Stream %s was not switched to: the antenna is always converted, and this channel "
                                         "started without conversion, so the picture would freeze. Turn Transcode on and "
                                         "tune the channel again" % stream_id)
                    # A line can be disabled or removed while playing. Reserve a replacement just as
                    # when a FastChannels stream needs a different bridge line on the same provider.
                    own_line = next((l for l in provider.get("lines") or []
                                     if l.get("id") == s.line_id and l.get("enabled", True)), None)
                    same = (not held and provider_id == str(s.provider_id) and own_line is not None
                            and self._line_serves(provider, own_line, stream_id))
                    reuse = False
                    crowded = now_on != (provider_id, stream_id) and self._source_full_locked(provider, refs[i], s)
                    if crowded:
                        line = None
                    elif held:
                        line = next((l for l in self._lines(provider, stream_id) if (provider_id, l.get("id")) == held), None)
                        if line is None:
                            raise ValueError("the line that was read is not enabled")
                        reuse = True
                    elif same:
                        line = own_line
                    else:
                        # A line this session already holds for a backup on that provider is free for it to use.
                        line = next((l for l in self._lines(provider, stream_id)
                                     if (provider_id, l.get("id")) in s.extra_slots), None)
                        reuse = line is not None
                        if line is None:
                            line = next((l for l in self._lines(provider, stream_id)
                                         if self._free_locked(provider, l, replacing=s)), None)
                            if line is not None:
                                self._hold_locked(s, (provider_id, line.get("id")))
                if line is not None:
                    break
                # A browser watch on that provider gives its line up, then the switch looks again.
                usable = self._usable_lines([(provider, stream_id)], replacing=s)
                if attempt or not self._evict_watch({provider_id}, s.name, owner, lines=usable):
                    # "no free line" is read by _engine_stuck: a full service is no fault of the stream.
                    raise ValueError("no free line: that service has all %d of its streams playing" % crowded
                                     if crowded else "no free line on that stream's provider")
                evicted = True
        finally:
            if evicted:
                self._done_evicting({provider_id}, owner)
        new_key = (provider_id, line.get("id"))
        try:
            url = self._stream_url(provider, line, stream_id)
        except Exception:  # noqa: BLE001
            url = None
        if not url:
            if not same and not reuse:
                with self._lock:
                    self._drop_locked(s, new_key)
            raise NoAddress("could not build that stream's address")
        try:
            from app.providers import stream_format
            fmt = stream_format(provider, refs[i]) or provider.get("format") or "hls"
        except Exception:  # noqa: BLE001
            fmt = provider.get("format") or "hls"
        if fmt == "ts" and getattr(s, "hls_last_seen", None) is not None:
            # A session Channels DVR reads as HLS has no MPEG-TS output: the engine of such a stream writes no
            # segments, and the player would get nothing until the session was closed.
            if not same and not reuse:
                with self._lock:
                    self._drop_locked(s, new_key)
            raise ValueError("this lineup is sent to Channels DVR as HLS, and that stream only plays as MPEG-TS")
        # With transcoding off a player sets its decoders up for the first stream it receives: another stream with
        # another codec, resolution, frame rate or audio format freezes Channels on the switch until the channel is
        # retuned. Probe the other stream first and stay on the stream playing when it does not match.
        cur = (str(s.cur_key[0]), str(s.cur_key[1])) if s.cur_key else None
        moved = expect_cur is not None and cur != (str(expect_cur[0]), str(expect_cur[1]))
        playing = dict(s.input_fmt or {})   # as it is now: a retune or failover during the probe clears it
        if (not s.closed and not moved and cur != (provider_id, stream_id) and s.had_video and playing
                and not s.tc_preset and not _tc_preset(cfg, provider)):
            from app import streamprobe
            probe = self._probe_stream or streamprobe.describe
            # A probe is a read, and a read never takes a connection from a line in use: the sample goes out on a
            # line of its own. That is the line this switch took when nobody holds it, or a spare line of the
            # provider when the switch keeps the one playing, or the line playing itself when its own limit says it
            # takes another connection (a tune would use it the same way). A line limited to one connection, or
            # with no limit set, is not probed on (a second connection there is a 509 at best, and can drop the
            # stream), and neither is a switch whose line came from stopping a watch: a viewer is never stopped
            # for a test.
            spare, holding = None, False
            if not same and not reuse and not evicted:
                spare = line                     # taken for this switch: nobody is playing on it
            elif same and not evicted:
                with self._lock:
                    spare = next((l for l in self._lines(provider, stream_id)
                                  if str(l.get("id")) != str(s.line_id) and self._free_locked(provider, l)), None)
                    # Only a limit the user set counts: "no limit" (0) is not proof the provider allows two.
                    if spare is None and _int(line.get("max_streams")) > 1 and self._free_locked(provider, line):
                        spare = line
                    if spare is not None:        # held while it is read, so a tune cannot take it meanwhile
                        self._hold_locked(s, (provider_id, spare.get("id")))
                        holding = True
            probe_url = None
            if spare is not None:
                try:
                    probe_url = url if spare is line else self._stream_url(provider, spare, stream_id)
                except Exception:  # noqa: BLE001 - an address that cannot be built is a probe not taken
                    probe_url = None
            if probe_url is None:
                if spare is not None:
                    reason = "its address could not be built"
                elif reuse:
                    reason = "the line it would reuse is in use and no other line is free"
                else:
                    reason = "its line is in use with no room for a second connection, and no other line is free"
                log.info("[%s] switching to stream %s without a format check: %s", s.name, stream_id, reason)
            else:
                target, problem = None, None
                try:
                    with self._lock:
                        route = self._backup_route_locked(s, provider, cfg)
                    target = probe(fmt, probe_url, route)
                except Exception as exc:  # noqa: BLE001 - a probe that failed says nothing about the format
                    err = _redact(str(exc) or type(exc).__name__)
                    problem = "its format could not be read (%s)" % (err if len(err) <= 160 else err[:157] + "...")
                finally:
                    if holding:
                        with self._lock:
                            self._drop_locked(s, (provider_id, spare.get("id")))
                if problem is None and (not isinstance(target, dict)
                                        or not (target.get("video") or target.get("audio"))):
                    problem = "its format could not be read (it described no video or audio)"
                if problem is None and not streamprobe.same(playing, target):
                    # Only a format another stream really sends stops the Switch: a probe that could not read it
                    # (a busy answer while the line plays, a sample ffprobe could not open) still switches, as before.
                    msg = ("Stream %s was not switched to: it sends %s, compared with %s on stream %s; with "
                           "transcoding off the picture would freeze" %
                           (stream_id, streamprobe.text(target), streamprobe.text(playing), s.stream_id))
                    log.info("[%s] stayed on stream %s: %s", s.name, s.stream_id, msg)
                    if not same and not reuse:
                        with self._lock:
                            self._drop_locked(s, new_key)
                    raise ValueError(msg)
                if problem is not None:
                    log.warning("[%s] switching to stream %s without a format check: %s", s.name, stream_id, problem)
        msg = why or "Switched to stream %s by hand" % stream_id
        # The session lock keeps the copy loop from starting an engine on the old address meanwhile: an engine
        # it already started is in s.proc and gets stopped below, a later one starts on the new address.
        off_path = self._path(expect_disabled)   # reads config: never under the locks
        with self._lock, s._lock:
            if s.closed:
                if not same and not reuse:
                    self._drop_locked(s, new_key)
                raise LookupError("this channel is not playing")
            # Again: a tune may have taken the source's last place since the line was picked.
            crowded = tuple(map(str, s.cur_key or ())) != (provider_id, stream_id) and self._source_full_locked(provider, refs[i], s)
            if crowded:
                if not same and not reuse:
                    self._drop_locked(s, new_key)
                raise ValueError("no free line: that service has all %d of its streams playing" % crowded)
            if expect_cur is not None and (not s.cur_key
                                           or (str(s.cur_key[0]), str(s.cur_key[1]))
                                           != (str(expect_cur[0]), str(expect_cur[1]))):
                # The session moved to another stream since the caller planned this switch
                # (a hand Switch landed meanwhile): leave it where it is (return "" = no move).
                if not same and not reuse:
                    self._drop_locked(s, new_key)
                return ""
            if keep_picked and s.hand_picked:
                if not same and not reuse:
                    self._drop_locked(s, new_key)
                return ""
            if expect_disabled is not None:
                # Revalidated under the lock on a fresh read: a re-enable that committed after
                # feed_disabled's own check keeps playback where it is (return "" = no move).
                fresh_ch = channel_of(self._config(), id=channel_id)
                if fresh_ch is not None and any(
                        (str(r.get("provider")), str(r.get("stream_id"))) == off_path
                        and not r.get("disabled") for r in fresh_ch.get("streams") or []):
                    if not same and not reuse:
                        self._drop_locked(s, new_key)
                    return ""
            if same and s.line_id != line.get("id"):
                # A no-video retune moved the session to another line meanwhile: the address was built for the
                # old one. Nothing has changed yet; the user can press Switch again.
                raise ValueError("the channel just moved to another line; try again")
            # The old engine may still be connected on the lines being given up: keep holding them until it
            # is dead (kill before release), so no other tune can open a second connection on them.
            home = same or bool(held) and provider_id == str(s.provider_id)    # read on the session's own route
            if not same:
                s.drop_after_kill.append((s.provider_id, s.line_id))
                s.provider_id, s.provider_name = provider_id, provider.get("name") or provider_id
                s.line_id, s.line_name = line.get("id"), line.get("name") or line.get("id")
                # A switch to another provider changes whose traffic this is, so it needs that provider's own
                # path: keeping the old one would send the new provider out by the exit chosen for the old.
                # Within one provider the address is still fixed for the session's life.
                try:
                    from app import egress as egressmod
                    from app.providers.net import NO_LIVE
                    if home:
                        pass    # its own route again, below
                    elif egressmod.direct_only(provider):
                        # FastChannels and HDHomeRun always go direct, warp included (as at the tune).
                        s.egress_name, s.egress_socks = egressmod.DIRECT, None
                        s.home_socks = None
                        egressmod.yield_to(provider_id, None)
                    else:
                        # If that provider is already playing here, the switch joins its route rather than
                        # deciding a fresh one: otherwise one panel is reached from two addresses at the
                        # same moment, which is the split this setting exists to prevent and which the
                        # initial-tune path already avoids.
                        _route = self._live_egress_locked(provider_id)
                        if _route != NO_LIVE:
                            s.egress_name = "direct" if not _route else "live"
                            s.egress_socks = _route or None
                        else:
                            name, socks = egressmod.endpoint_for(cfg.get("egress"), provider_id,
                                                                 kind=provider.get("type"))
                            s.egress_name, s.egress_socks = name, socks
                        s.home_socks = s.egress_socks
                        egressmod.yield_to(provider_id, s.egress_socks)
                except Exception:  # noqa: BLE001 - a route lookup must never fail a switch
                    log.exception("[%s] egress lookup failed on switch; keeping the current path", s.name)
            if home:
                # A switch within the session's own provider, possibly after a failover onto another one: the
                # new engine leaves by its own provider's route again.
                self._back_home_locked(s)
            # A backup line taken over keeps its one hold; a line the caller held brings its own.
            s.drop_after_kill.extend(k for k in s.extra_slots if not (reuse and k == new_key and not held))
            s.extra_slots = []
            s.fmt, s.url, s.stream_id = fmt, url, stream_id
            s.cur_key, s.stream_no, s.input_fmt = (provider_id, stream_id), i + 1, {}
            s.why = (0, "", 0.0)
            s.fresh = True
            s.hand_picked = why is None     # only the Switch button gives no reason
            s.switch_msg = msg
            if (s.hand_picked or expect_disabled is not None) and s.recovery:
                s.recovery.manual(s.cur_key)
            proc = s.proc
        self._remember(url, provider_id, line.get("id"), stream_id)
        if self.signals is not None and cur:
            self.signals.restart_of(*cur)
        log.info("[%s] %s", s.name, msg)
        if proc is not None:
            s._kill(proc, close_stdout=False)   # the copy loop restarts the engine on the new stream
        with self._lock:
            for key in s.drop_after_kill:
                self._drop_locked(s, key)
            s.drop_after_kill = []
        return msg

    def feed_disabled(self, channel_id, provider_id, stream_id):
        """A stream was disabled: a session of its channel playing it (or tuned to it) moves to an enabled stream at
        once."""
        cfg = self._config()
        key = self._path((provider_id, stream_id), cfg)
        by_id = {str(c.get("id")): c for c in cfg.get("channels") or []}
        if str(channel_id) not in by_id:
            return None
        channel = by_id[str(channel_id)] = _routed(cfg, by_id[str(channel_id)])
        if any((str(r.get("provider")), str(r.get("stream_id"))) == key
               for r in channel.get("streams") or [] if not r.get("disabled")):
            return None   # enabled again since the save that queued this: playback stays where it is
        providers = self._providers(cfg)

        def cur_of(x):
            return self._path(x.cur_key, cfg)

        def affected(x):
            return str(x.channel_id) == str(channel_id) and key in (cur_of(x),
                                                                    self._path((x.provider_id, x.stream_id), cfg))
        with self._lock:
            sessions = list(self._sessions)
        for x in sessions:      # a viewer of this channel on another channel's stream: its reconnect plays an enabled one
            for v in x.share.live:
                if str(v.channel_id) == str(channel_id) != str(x.channel_id) and cur_of(x) == key:
                    v.drop()
        mine = [x for x in sessions if not x.closed and str(x.channel_id) in by_id and affected(x)]
        said = []
        for s in mine:
            ch = by_id[str(s.channel_id)]
            cur = cur_of(s)
            if cur and cur != key and cur in _enabled(ch):
                target = cur   # tuned to it but already on another stream: restart there so it cannot come back
            else:
                antenna = [k for k in _enabled(ch) if _no_antenna(s, providers.get(k[0]))]    # refused by switch()
                with self._lock:
                    full = [(str(p.get("id")), str(st.get("stream_id"))) for st, p in self._candidates(ch, providers)
                            if self._source_full_locked(p, st, s)]
                target = self._best_own(ch, providers, [key] + antenna + full) or self._best_own(ch, providers, (key,))
                if target is None:
                    continue
            try:
                said.append(self.switch(s.channel_id, s.instance, target[0], target[1],
                                        "Stream %s was disabled; switched to stream %s" % (key[1], target[1]),
                                        session=s, expect_disabled=key))
            except LookupError as exc:
                log.warning("[%s] could not leave disabled stream %s: %s", s.name, key[1], exc)
            except ValueError as exc:   # still playing it: the Status card says why
                log.warning("[%s] could not leave disabled stream %s: %s", s.name, key[1], exc)
                said.append("It is still playing: %s" % exc)
        return " ".join(said) or None

    def _best_own(self, ch, providers, skip=()):
        """The channel's own stream a tune would pick, as (provider id, stream id), never one in skip; None if none.
        Unblocked before blocked, then not recently failed, then provider type, then saved order."""
        ranked = sorted(self._in_order(ch, self._candidates(ch, providers)),     # own streams only: Switch takes no other
                        key=lambda sp: (self._blocked(ch.get("id"), sp),
                                        self._is_bad(sp[1].get("id"), sp[0].get("stream_id")),
                                        _stream_rank(ch, sp[1])))
        nxt = next(((st, p) for st, p in ranked if p.get("enabled", True)
                    and (str(p.get("id")), str(st.get("stream_id"))) not in skip), None)
        return (str(nxt[1].get("id")), str(nxt[0].get("stream_id"))) if nxt else None

    def playing(self):
        """(provider id, stream id) of the stream each session plays now."""
        with self._lock:
            return [s.cur_key for s in self._sessions]

    @staticmethod
    def _shown(providers, s):
        """(provider name, type, line name) of what a session plays now: after a Switch or an engine failover
        that is not the provider it tuned on."""
        cur = getattr(s, "cur_key", None)
        p = providers.get(cur[0]) if cur else None
        if p is None:
            return s.provider_name, getattr(s, "provider_type", None), s.line_name
        line = s.line_name
        held = next((k[1] for k in list(s.extra_slots) if k[0] == cur[0]), None)
        if held is not None:
            line = next((l.get("name") or held for l in p.get("lines") or [] if l.get("id") == held), held)
        return p.get("name") or p.get("id"), p.get("type"), line

    def status(self):
        now = time.time()
        cfg = self._config()
        providers = self._providers(cfg)
        with self._lock:
            sessions = list(self._sessions)
        out = []
        for s in sessions:
            name, kind, line = self._shown(providers, s)
            up = max(now - s.started_at, 0.001)
            proc = s.proc
            out.append({
                "channel_id": s.channel_id, "uuid": s.uuid, "instance": s.instance, "channel": s.name, "state": "running",
                "provider_id": s.provider_id, "provider": name,
                "provider_type": kind,
                "egress": getattr(s, "egress_name", "direct"),
                "signal": self.signals.of(*s.cur_key) if self.signals else None,
                "line_id": s.line_id, "line": line, "stream_id": s.stream_id,
                "uptime": round(now - s.started_at, 1), "bytes": s.bytes_out,
                "bitrate_bps": int(s.bytes_out * 8 / up), "restarts": len(s.restarts),
                "transcode": {"on": bool(s.encoder), "profile": getattr(s, "tc_preset", None) or (self._config().get("transcode") or "off"),
                              "encoder": s.encoder},
                "speed": {"slow": s.slow, "since": s.slow_since,
                          "reserve": self._live_reserve(s) if self._live_reserve(s) is not None else s.reserve,
                          "empty": s.reserve_empty},
                "stream_no": self._stream_no(cfg, s),
                "input": s.input_fmt,
                "feeds": self._feeds_view(cfg, s),
                "degraded": s.degraded,
                "events": list(s.events),
                "engine_pid": proc.pid if proc is not None and proc.poll() is None else None,
                "clients": [{"ip": v.client_ip, "user_agent": v.user_agent, "connected": round(now - v.started_at, 1),
                             "bytes": v.bytes_out, "channel_id": v.channel_id, "device_id": getattr(v, "device", None),
                             **({"viewer_id": v.viewer_id, "viewer_user": v.viewer_user, "device": v.viewer_device}
                                if getattr(v, "viewer_id", None) and not v.cut else {}),
                             **({"channel": v.name} if v.channel_id != s.channel_id else {}),
                             **({"output_step": v.engine.quality or ""} if getattr(v, "limit", None) else {}),
                             **({"quality": v.engine.quality} if getattr(v, "limit", None) not in (None, quality.OPEN) and v.engine.quality else {})}
                            for v in s.share.live or [s]],
            })
            if s.recovery and s.recovery.owner == out[-1]["channel_id"]:
                out[-1]["recovery"] = s.recovery.snapshot()
            if getattr(s, "game", None):
                out[-1]["game"] = s.game
            if isinstance(s, WatchSession):
                out[-1]["kind"] = "watch"
                for client in out[-1]["clients"]:
                    client.update(platform=getattr(s, "viewer_platform", "Web"), viewer_user=getattr(s, "viewer_user", "") or "Browser")
        out.sort(key=lambda item: str(item["channel"]))
        return out

    def line_status(self):
        cfg = self._config()
        with self._lock:
            slots = {k: [(s.channel_id, s.name) for s in v] for k, v in self._slots.items()}
        out = []
        for provider in cfg.get("providers") or []:
            for line in provider.get("lines") or []:
                holders = slots.get((provider.get("id"), line.get("id")), [])
                out.append({
                    "provider_id": provider.get("id"), "provider": provider.get("name") or provider.get("id"),
                    "line_id": line.get("id"), "line": line.get("name") or line.get("id"),
                    "used": len(holders), "max": _int(line.get("max_streams")),
                    "channels": [{"id": cid, "name": name} for cid, name in holders],
                })
        return out

    def shutdown(self):
        stop = getattr(self, "_hls_reaper_stop", None)
        if stop is not None:
            stop.set()   # the idle reaper ends with the Hub (its thread is a daemon regardless)
        with self._lock:
            sessions = list(self._sessions)
        for s in [v.engine for v in list(self._limited.values()) if v.engine] + sessions:
            s.close()
        with self._writers_lock:
            writers = list(self._writers)
        # Give all final rows one grace period, even if the volume has stalled.
        deadline = time.monotonic() + HISTORY_FLUSH_SECONDS
        for worker in writers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            worker.join(remaining)
        pending = sum(worker.is_alive() for worker in writers)
        if pending:
            log.warning("Shutdown timed out waiting for final stream history. Pending writes: %d", pending)
