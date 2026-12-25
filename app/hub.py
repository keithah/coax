"""Tune a channel, run its engine, pipe the engine's output to the DVR.

This follows ah4c's model (github.com/sullrich/ah4c; MIT-style license, Copyright 2023
Fancy Bits, LLC; main.go: tune(), copyFlush(),
reader.Close()), which has proven reliable with Channels DVR:

- One DVR connection = one engine process = one provider line slot. Channels DVR
  shares its own tuner across devices, so there is no fan-out or ring buffer here.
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
channel's 10-minute engine status lines are kept in cache/history/<channel id>.jsonl.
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

log = logging.getLogger("coax.hub")

READ_SIZE = 64 * 1024
from app import USER_AGENT
from app.engine import quality
from app.guide import _url_logins
ENGINE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "engine")
RESTART_WINDOW = 600.0     # restarts within this window make the next one wait longer
RESTART_DELAY = 1.0        # first restart delay; doubles per recent restart
BACKOFF_MAX = 15.0
STOP_TIMEOUT = 3.0
STARTUP_GRACE = 15.0      # keepalive within this long of an engine start is startup, not a correction
STALL_TIMEOUT = 25.0       # no bytes at all from an engine that already sent video: frozen
DEAD_TIMEOUT = 90.0        # bytes but no real video for this long: retune
LOST_VIDEO = 10.0          # a session that ends after this long without video from its stuck engine lost the stream
FC_REASON_EVERY = 60.0     # FastChannels' log is asked about one stream at most this often
LINE_COOLDOWN = 5.0        # a line released this recently is used last
VOD_STOP_WAIT = 8.0        # a tune waits this long for a stopped movie's provider connection to be gone (slow panels)
HISTORY_MAX = 1024 * 1024  # per-channel history file is trimmed past this size
WATCH_NO_VIDEO = 20.0      # a browser watch ends after this long without new video (no retunes)

# One MPEG-TS null packet (PID 0x1FFF), the same one the engine sends as keepalive.
NUL_PKT = b"G\x1f\xff\x10" + b"\xff" * 184
REF = re.compile(r"\[ref ([0-9a-f]{8})\]")
_HSX = re.compile(r"(/live/[^/?]+/[^/?]+/[0-9]+)(?:\.ts)?(?=$|\?)")


class NoAddress(ValueError):
    """Switch could not build the target stream's address (FastChannels with no play address, say)."""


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
     lambda m: "Stream is DRM-protected (%s); coax cannot play it" % m.group(1)),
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


def _tc_preset(cfg, provider, limit=None):
    """The transcode preset a session on this provider plays with: the global preset when transcoding
    is on; else "1080p60" (the recommended preset) when the provider has "Transcode on input" on, or the
    session a quality limit; else None (passthrough). One decision, used at tune, at every spawn and on
    the Status card."""
    glob = str((cfg or {}).get("transcode") or "off").strip().lower()
    if glob != "off":
        return glob
    return "1080p60" if limit or (provider or {}).get("transcode_input") is True else None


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
    """Feed preference by provider type: HDHomeRun tuners first, then FastChannels (the DRM
    bridge path — most reliable and the only one carrying subtitle renditions), then IPTV
    (Xtream/M3U). Call sites sort blocked streams and just-failed streams ahead of this;
    within a type the channel's stored stream order decides."""
    t = str((provider or {}).get("type") or "").lower()
    if t in ("hdhomerun", "dvrhdhr"):
        return 0
    if t == "fastchannels":
        return 1
    return 2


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
    config). Only a uuid or id config does not have reads the game channel file. None when neither has it."""
    field, value = ("uuid", uuid) if uuid is not None else ("id", id)
    value = str(value)
    ch = next((c for c in cfg.get("channels") or [] if str(c.get(field)) == value), None)
    if ch is None:
        try:
            from app.sports import channels as games
            ch = games.find(cfg, **{field: value})
        except Exception:  # noqa: BLE001 - an unreadable pool reads as no game channel
            log.exception("hub: could not read the game channels")
    return ch


class Session:
    """One DVR connection: one engine process holding one line slot."""

    def __init__(self, hub, channel_cfg, provider, line, stream, url, client_ip, user_agent):
        self.hub = hub
        self.channel_id = channel_cfg.get("id")
        self.uuid = channel_cfg.get("uuid")
        self.name = channel_cfg.get("name") or str(self.channel_id)
        self.game = channel_cfg.get("game")     # a game channel's game, kept for the Status card after it ends
        self.provider_id = provider.get("id")
        self.provider_name = provider.get("name") or provider.get("id")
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
        self.stuck_free = False     # the engine said the failure it stays on for is not the stream's fault
        self.dead_retunes = 0       # retunes in a row without real video
        self.spawns = 0
        self._pos = 0               # bytes sent mod 188, so injected null packets stay aligned
        self.client_gone = None     # set by the server: callable, True once the DVR closed the connection
        self.had_video = False      # real video has reached the DVR at least once
        self.no_video = 0.0         # seconds the engine has sent none; not the time the DVR takes to read
        self.tc_preset = _tc_preset(hub._config(), provider)   # the preset this session's engine transcodes with (None = passthrough)
        self.transcoded = False     # whether the newest engine transcodes; tc_preset can already be the next one's
        self.limit = None           # (max height, max kbps) of this connection for good, 0 for one not set (limit_to)
        self.viewer = None          # (place, limits asked for) of a /stream client, see limit_by
        self.hls_viewers = {}       # the same of those who read it as HLS: when each last asked
        self.limit_msg = None       # why relimit stopped the engine
        self.quality = None         # with a limit: the step the engine last said it sends, "720p60, 4.5 Mbps"
        self.spawned_at = time.monotonic()
        self.instance = 0           # 0 for the first session of this channel, 1 for a second one, ...
        self.proc = None
        self.closed = False
        self.reading = False       # a thread is inside os.read on proc.stdout
        self.egress_socks = None   # SOCKS address the playing stream leaves by (None = direct)
        # The route decided for `provider_id` at the tune or the last hand switch. `egress_socks` follows an engine
        # failover onto another provider's stream; this stays, so a failover back to this provider uses its own.
        self.home_socks = None
        self.egress_name = "direct"
        self.on_air = False        # True between the tune and the end of the session: a live stream on this route
        self._lock = threading.Lock()  # guards proc and closed

    def limit_by(self, viewer, limit_of):
        """viewer: whose this connection is, limit_of(*viewer): the quality limit it has by the Settings of now (relimit)."""
        with self._lock:
            self.viewer = viewer
            limit = limit_of(*viewer)
            if limit:
                self.limit_to(limit)

    def relimit(self, limit_of):
        """The Settings changed while this plays: hold it to the limit it has now. A limited engine takes another limit as
        it runs, and without one any step. One that sends the stream unlimited is replaced as for a hand switch, unless
        the viewer's decoders would need another codec (a player froze on that): then the connection ends, and the app's
        next one is limited from its start."""
        with self._lock:
            if self.closed or self.viewer is None:
                return
            limit = limit_of(*self.viewer) or (quality.OPEN if self.limit else None)
            if limit == self.limit:
                return
            had, proc = self.limit, self.proc
            end = self.had_video and not self._same_codecs(limit)
            if not end:
                self.limit_to(limit)
                if had and proc is not None and proc.stdin:   # none: an unlimited one that is being replaced
                    try:
                        proc.stdin.write(quality.text(*limit).encode() + b"\n")
                    except OSError:
                        pass     # it just died: the next one starts with the new limit
                elif proc is not None:
                    self.limit_msg = "A quality limit was set in Settings"
        log.info("[%s] the quality limit changed%s", self.name, "; ending the stream, the player's sound or picture "
                 "would change format" if end else "")
        if end:
            self.close()
        elif not had and proc is not None:
            self._kill(proc, close_stdout=False)     # the copy loop starts the next one, on the same line

    def _same_codecs(self, limit):
        """Whether a limited engine's output has the codecs and sound layout this connection has had so far."""
        if self.transcoded:
            return True      # transcoded already: the engine keeps the sound's format over a restart
        dolby = self.hub._config().get("transcode_dolby") is True and quality.surround(limit)
        sound = "Dolby Digital · 48 kHz 5.1" if dolby else "AAC-LC · 48 kHz stereo"
        fmt = self.input_fmt or {}
        if self.input_tracks > 1:
            return False     # passed through they were all there, and the player may be on another than the one left
        return (fmt.get("video") or "").startswith("H.264 ") and ((fmt.get("audio") or "") + " · ").startswith(sound + " · ")

    def limit_to(self, limit):
        """Hold this connection to a quality limit, before its engine starts. It is transcoded then, whatever Settings
        say, and the engine picks the step the viewer can keep up with (app/engine/quality.py)."""
        self.limit = limit
        self.tc_preset = self.tc_preset or _tc_preset({}, None, limit)

    # -- engine process ---------------------------------------------------------

    def _spawn(self):
        cmd = self.hub._engine_command(self.fmt, self.url, self.engine_ua, self.channel_id)
        env = dict(os.environ)
        env["COAX_PORT"] = str(self.hub._port())
        # The transcode decision for this spawn: the global preset, or the tuned provider's
        # "Transcode on input" (1080p60) when the global setting is off. Resolved fresh so a hand
        # switch to another provider re-decides; the engine reads it over the config file's preset.
        cfg_now = self.hub._config()
        prov_now = next((p for p in cfg_now.get("providers") or [] if str(p.get("id")) == str(self.provider_id)), None)
        self.tc_preset = _tc_preset(cfg_now, prov_now or {}, self.limit)
        self.transcoded = bool(self.tc_preset)
        if self.tc_preset:
            env["COAX_TRANSCODE"] = self.tc_preset
        else:
            env.pop("COAX_TRANSCODE", None)
        if self.limit:
            env["COAX_LIMIT"] = quality.text(*self.limit)
        else:
            env.pop("COAX_LIMIT", None)
        # Two DVR connections can run the same channel at once; keep their engine state files
        # apart. The first session keeps the plain names (so files do not pile up in /tmp).
        env["COAX_SESSION"] = "~%d" % self.instance if self.instance else ""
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
        self.fresh = False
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
                    if proc is self.proc:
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

    def _note_format(self, line):
        """The provider's format and the encoder, from the engine's "provider format:" and "transcoding with" lines."""
        m = re.search(r"provider format: (\{.*\})$", line)
        if m:
            try:
                # A later line may carry only the audio (the provider switched format, say a stereo ad): merge it.
                said = json.loads(m.group(1))
                self.input_fmt = dict(self.input_fmt or {}, **{k: str(v) for k, v in said.items() if k in ("video", "audio")})
                if "video" in said:
                    self.input_tracks = _int(said.get("tracks")) or 1
            except ValueError:
                pass
        m = re.search(r"transcoding with (.+)$", line)
        if m:
            self.encoder = m.group(1).strip()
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
                    self.hub._mark_drm(key)
                self.hub._health("problem", self.channel_id, key, kind)
                break
        if "failure is not held against it" in line:
            self.stuck_free = True
        if "no backup stream" in line and "staying on this feed" in line:
            # The engine wants to fail over and has no stream left it can play itself: the hub may have one of the
            # other format (or, for MPEG-TS, on another route), which needs a new engine.
            self.stuck_on = failed = self.cur_key
            # "On this channel": the engine logged no failed line (that line charges a stream), so a switch charges it.
            charge = "on this channel" in line and not self.stuck_free
            self.stuck_free = False
            self.hub._engine_stuck(self, charge)
            self.hub._ask_fastchannels(self, failed)   # the only failure line of a channel without a backup
        m = REF.search(line)
        if m:
            if "switching to stream" in line:
                self.hub._follow(self, m.group(1))
            elif re.search(r"\b(failed|is not answering)\b", line):
                # A failure during the provider's proxy errors is the line's hiccup, and a stream left for short
                # connections still delivers: try it last for a while, but do not count it in Smart Standby.
                self.hub._note_bad(m.group(1), self, charge=not any(
                    p in line for p in ("during provider proxy errors", "after short connections")))
                hit = self.hub._refs.get(m.group(1))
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
            try:
                fd = proc.stdout.fileno()
                while True:
                    try:
                        ready, _, _ = select.select([fd], [], [], 1.0)
                    except (OSError, ValueError):
                        break
                    now = time.monotonic()
                    self.no_video = now - (last_video or started)
                    if not ready:
                        if self._dvr_left():
                            return
                        if last_video is not None and now - last_byte >= STALL_TIMEOUT:
                            why = "frozen"
                            break
                        if now - (last_video or started) >= DEAD_TIMEOUT:
                            why = "dead"
                            break
                        if now - (last_byte or started) >= 2:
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
                    if (last_video is None or now - last_video >= 1.0) and now - last_gone_check >= 1.0:
                        last_gone_check = now
                        if not _has_video(chunk, self._pos) and self._dvr_left():
                            return
                    if (last_video is None or now - last_video >= 1.0) and _has_video(chunk, self._pos):
                        last_video = now
                        self.no_video = 0.0
                        self.had_video = True
                        self.dead_retunes = 0
                    self.bytes_out += len(chunk)
                    self._pos = (self._pos + len(chunk)) % 188
                    yield chunk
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
            if why in ("frozen", "dead"):
                self.hub._health("problem", self.channel_id, self.cur_key, "frozen" if why == "frozen" else "novideo")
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
            elif self.switch_msg or self.limit_msg:
                if self.switch_msg:
                    self.event("failover", self.switch_msg, "warn")
                if self.limit_msg:
                    self.event("speed", self.limit_msg)
                hand = True   # chosen by hand, not a crash: start the new stream at once
            else:
                log.warning("[%s] engine exited (code %s); restarting it on the same line", self.name, code)
                self.event("restart", "Engine stopped (code %s); restarted on the same line" % code, "warn")
            self.switch_msg = self.limit_msg = None      # said, or overtaken by a freeze: never for a later crash
            if self._pos:   # finish the packet the old engine left half-written
                pad = b"\xff" * (188 - self._pos)
                self._pos = 0
                yield pad
            ka = self._keepalive(gap=True)
            if ka:
                yield ka
            end = time.monotonic() + (0 if hand else self._backoff())
            while True:
                left = end - time.monotonic()
                if left <= 0 or self.closed:
                    break
                time.sleep(min(1.0, left))
                if self._dvr_left():
                    return
                ka = self._keepalive(gap=True) if left >= 1.0 and not self.closed else b""
                if ka:
                    yield ka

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
            self.on_air = False        # no longer on a route, so downloads stop following it
            proc, self.proc = self.proc, None
            reading = self.reading
            key = self.cur_key
            lost = self.had_video and self.stuck_on == key and self.no_video >= LOST_VIDEO
        if lost:
            # The stream died and the engine had to stay on it (passthrough): the viewer's next tune tries it last
            # for a while instead of landing on it again. Not counted in Smart Standby.
            with self.hub._lock:
                self.hub._mark_bad_locked(key)
        self._kill(proc, close_stdout=not reading)
        self.hub._release(self)
        log.info("[%s] %s disconnected after %.0fs, %d bytes; line %s / %s released", self.name,
                 self.client_ip, time.time() - self.started_at, self.bytes_out,
                 self.provider_name, self.line_name)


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
                        ready, _, _ = select.select([fd], [], [], min(1.0, WATCH_NO_VIDEO / 4))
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


class VodHold:
    """A line slot held by a VOD play. It sits in Hub._slots beside the Sessions, so tunes, catalog calls and the
    Status page count it like any stream."""

    def __init__(self, provider, line, name, stop):
        self.provider_id = provider.get("id")
        self.line_id = line.get("id")
        self.provider_name = provider.get("name") or self.provider_id
        self.line_name = line.get("name") or self.line_id
        self.line = line
        self.channel_id = None
        self.name = name
        self.stop = stop
        self.egress_socks = None   # the route this play fetches by, pinned at vod_hold time (None = undecided)


class Hub:
    def __init__(self, get_config, stream_url=None, engine_command=None, stream_probe=None):
        self._get_config = get_config
        self._stream_url = stream_url or _default_stream_url
        self._engine_command = engine_command or default_engine_command
        self._probe_stream = stream_probe   # None: app.streamprobe.describe (a stream's format before a Switch)
        self._lock = threading.Lock()   # guards _slots and _sessions (ah4c tunerLock)
        self._slots = {}                # (provider_id, line_id) -> [Session]
        self._sessions = []
        self.port = None                # the port coax listens on; main may set it (else config)
        self.history_dir = None         # default: <data dir>/cache/history
        self._refs = {}                 # engine log ref -> (provider_id, line_id, stream_id)
        self._ref_routes = {}           # engine log ref of a backup URL -> that route, so a failover is followed
        self._bad = {}                  # (provider_id, stream_id) -> [retry after (monotonic), strikes]
        self._released = {}             # (provider_id, line_id) -> monotonic time it was last released
        self.health = None              # app.feedhealth.FeedHealth, set by main
        self._evicting = {}             # provider id -> {owner: monotonic deadline}: tunes freeing a line there
        self._fc_asking = set()         # provider ids whose FastChannels log is being read
        self._fc_asked = {}             # (provider_id, stream_id) -> monotonic time its log was last read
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

    def loop_state(self, channel_id, instance=0):
        """That session instance's latest published state dict (its segment window lives there),
        or {} when its loop has published nothing yet: a file older than the session's engine is the last session's,
        whose segments the new engine may be deleting (a player that came back took their numbers and froze)."""
        try:
            with open(self.loop_state_path(channel_id, instance), encoding="utf-8") as f:
                state = json.load(f)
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

    def _sweep_hls_idle(self):
        now = time.time()
        with self._lock:
            idle = [s for s in self._sessions
                    if not s.closed and getattr(s, "hls_last_seen", None) is not None
                    and now - s.hls_last_seen > self.HLS_IDLE]
        for s in idle:
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _providers(cfg):
        from app.providers import fastchannels
        return {p["id"]: fastchannels.TuneSnapshot(p) if p.get("type") == "fastchannels" else p
                for p in cfg.get("providers") or [] if p.get("id") is not None}

    @staticmethod
    def _candidates(channel_cfg, providers):
        """(stream ref, provider) for each stream the channel can play, in its order."""
        for stream in channel_cfg.get("streams") or []:
            if stream.get("disabled"):
                continue   # disabled by hand: never played, never a backup
            provider = providers.get(stream.get("provider"))
            if provider is not None and stream.get("stream_id") not in (None, ""):
                yield stream, provider

    def _provider_cap(self, provider):
        """The provider-wide tune cap: max_streams, and for an HDHomeRun also its tuner count
        (the catalog's `tuners`, from discover.json; a `tuners` on the provider wins over the
        cached catalog's), whichever is smaller. 0 = no cap."""
        caps = [_int(provider.get("max_streams"))]
        if (provider.get("type") or "").lower() == "hdhomerun":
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

    def streams_on_route(self, socks, egress=None, everything=False):
        """How many live streams and on demand plays leave by this SOCKS address (all of them with `everything`).

        Re-pointing that endpoint would move their exit IP. An on demand play has no route of its own: it uses its
        provider's (`net.proxies_for`), so it counts when that provider's route is this address. The egress probe's
        own line holds are not counted: a tune or this change simply stops them.
        """
        route = str(socks or "").strip().lower()
        with self._lock:
            live = [s for s in self._sessions if not s.closed and s.on_air]
            holds = [h for holders in self._slots.values() for h in holders
                     if isinstance(h, VodHold) and h.name != "egress probe"]
            if everything:
                return len(live) + len(holds)
            count = sum(1 for s in live if route and str(s.egress_socks or "").strip().lower() == route)
            providers = {h.provider_id for h in holds}
            routes = {}
            for pid in providers:
                on_air = self._live_egress_locked(pid)
                routes[pid] = on_air if isinstance(on_air, str) else None
        if route and holds:
            from app import egress as egressmod
            kinds = {str(p.get("id")): p.get("type") for p in self._config().get("providers") or []}
            for pid in providers:
                if routes[pid] is None:
                    routes[pid] = egressmod.endpoint_for(egress or {}, pid,
                                                         kind=kinds.get(str(pid)))[1] or ""
            count += sum(1 for h in holds if str(routes.get(h.provider_id) or "").strip().lower() == route)
        return count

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
        # No live session: a VOD play on this provider pins its route the same way (recorded at vod_hold), so
        # its reconnects and the provider's other requests never leave by a second exit mid-play. (Dec 2026
        # review: holds were invisible here, so a settings save could split one play across two exits.)
        for holders in self._slots.values():
            for hold in holders:
                if isinstance(hold, VodHold) and hold.name != "egress probe" \
                        and str(hold.provider_id) == provider_id and hold.egress_socks is not None:
                    return hold.egress_socks or ""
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
        with self._lock:
            self._mark_bad_locked(key)
        if session is not None and charge:
            self._health("problem", session.channel_id, key, "dead")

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
                said = any(e["text"] == text and time.time() - e["t"] < 3600 for e in list(session.events))
                if reason and not said and not session.closed:
                    session.event("error", text, "warn")
            except Exception as exc:  # noqa: BLE001 - an older FastChannels, or one that is down: nothing to show
                log.debug("FastChannels' log was not read: %s", type(exc).__name__)
            finally:
                with self._lock:
                    self._fc_asking.discard(key[0])
        threading.Thread(target=ask, name="fc-reason", daemon=True).start()

    def _mark_drm(self, key):
        """A stream the engine found DRM-protected: FastChannels keeps the mark, so from the next catalog refresh the
        stream is listed only while a channel uses it and is never turned on in FC (FC itself flags DRM only after its
        audit or with a bridge on). Off the engine's log thread, which drains the engine's stderr: the mark writes the
        provider's state file under its lock, and a slow disk must never hold up the engine's own log writes."""
        provider = self._fastchannels(key)
        if provider is None:
            return
        from app.providers import fastchannels
        seen = fastchannels.unmarks(provider, key[1])   # now, so an Unblock before the thread runs still wins

        def mark():
            try:
                fastchannels.mark_drm(provider, key[1], seen)
            except Exception:  # noqa: BLE001
                log.exception("hub: could not mark stream %s DRM-protected", key)
        threading.Thread(target=mark, name="drm-mark", daemon=True).start()

    def _mark_bad_locked(self, key):
        strikes = (self._bad.get(key) or [0, 0])[1]
        self._bad[key] = [time.monotonic() + min(60 * 2 ** strikes, 600), strikes + 1]

    def _engine_stuck(self, session, charge=False):
        """The engine's failover found no stream it can play itself. With transcoding on (the passthrough plan holds
        only the playing stream), switch to the next usable stream in the channel's order that needs a new engine,
        the way Switch does: old line held until the old engine is dead, the output timeline continued, no backoff.
        Off the log thread: stopping the engine can take seconds while it still writes to that log. charge: the switch
        counts in Smart Standby as a takeover of a dead stream (no failed line from the engine charged it already)."""
        with self._lock:
            # One background switch per session at a time.
            if session.closed or getattr(session, "auto_switching", False):
                return
            session.auto_switching = True

        def run():
            try:
                own, _cfg, plan = self._failover_plan(session.channel_id)
                if own is not session:
                    return
                # The first usable stream in the channel's order: if the engine can play it, the engine still has it
                # (a busy answer or a probe not reached yet is not a failure) and the order holds; wait for it.
                old = (str(session.cur_key[0]), str(session.cur_key[1]))
                retune_refused = False
                for provider, _l, sid, _r, reach, bad, playing in plan:
                    pid = str(provider.get("id"))
                    if playing:
                        if reach or provider.get("type") != "fastchannels":
                            continue
                        # A refreshed bridge can serve the same channel in the other format.
                        if old != (pid, sid):
                            return   # a hand Switch landed after the plan was made
                        why = "Stream %s changed format; restarted its engine" % sid
                    elif bad:
                        continue
                    elif reach:
                        return
                    else:
                        reason = "changed format" if retune_refused else "failed"
                        why = "Stream %s %s; switched to stream %s with a new engine" % (old[1], reason, sid)
                    try:
                        moved = self.switch(session.channel_id, session.instance, pid, sid, why,
                                            session=session, expect_cur=old)
                    except NoAddress:
                        # No address now: tried last for a while, so the next stream in the order (the engine's
                        # own, if it is of its format) is not hidden behind it.
                        log.warning("[%s] stream %s has no address right now; trying the next stream", session.name, sid)
                        with self._lock:
                            self._mark_bad_locked((pid, sid))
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
                            with self._lock:
                                self._mark_bad_locked((pid, sid))
                        continue
                    if not moved:
                        return   # a hand Switch landed meanwhile and owns the session now: charge nothing
                    if playing:
                        if bad:
                            with self._lock:
                                self._bad.pop(old, None)
                        return   # a format change is not a takeover
                    if not retune_refused:
                        with self._lock:
                            if not self._is_bad(*old):
                                self._mark_bad_locked(old)
                        if charge:
                            self._health("problem", session.channel_id, old, "dead")
                    self._health("switched", session.channel_id, old, (pid, sid))   # only a switch that happened
                    return
            except (LookupError, ValueError) as exc:
                log.warning("[%s] could not switch to a backup that needs a new engine: %s", session.name, exc)
            except Exception:  # noqa: BLE001 - a background thread never takes coax down
                log.exception("[%s] switching to a backup that needs a new engine failed", session.name)
            finally:
                session.auto_switching = False
        threading.Thread(target=run, daemon=True, name="coax-xswitch-%s" % session.channel_id).start()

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
        with self._lock:
            # The stream and its route change together, under the lock live_egress reads them with, so no reader
            # ever sees the new provider on the old route.
            session.cur_key = (pid, sid)
            if route is not None:
                session.egress_socks = route or None
                session.egress_name = "direct" if not route else ("live" if pid == session.provider_id else "failover")
            self._bad.pop((pid, sid), None)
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
        for i, st in enumerate((channel or {}).get("streams") or []):
            if st.get("provider") == pid and str(st.get("stream_id")) == sid:
                session.stream_no = i + 1
                break

    def relimit(self, limit_of):
        """Settings changed: every stream playing gets the limit it has now (Session.relimit). An HLS session is the
        source's own video for everyone who reads it: it ends, and gives its line back, once all of them have a limit."""
        now = time.time()
        with self._lock:
            sessions = list(self._sessions)
        for s in sessions:
            if getattr(s, "hls_last_seen", None) is None:
                s.relimit(limit_of)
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
                usable = self._usable_lines([(provider, sid_)])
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

    def _history(self, session, line):
        """Keep the engine's 10-minute status lines per channel (survives restarts)."""
        try:
            folder = self.history_dir
            if folder is None:
                from app import config as configmod
                folder = os.path.join(configmod.DATA_DIR, "cache", "history")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, "%s.jsonl" % re.sub(r"[^0-9A-Za-z_-]", "_", str(session.channel_id)))
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"t": round(time.time()), "channel": session.name,
                                         "line": session.line_name, "status": line}) + "\n")
            if os.path.getsize(path) > HISTORY_MAX:
                with open(path, encoding="utf-8") as handle:
                    rows = handle.readlines()
                with open(path + ".tmp", "w", encoding="utf-8") as handle:
                    handle.writelines(rows[len(rows) // 2:])
                os.replace(path + ".tmp", path)
        except Exception as exc:  # noqa: BLE001 - history is best effort
            log.warning("stream history for channel %s not saved: %s", session.channel_id, exc)

    # -- tune (ah4c tune()) ---------------------------------------------------------

    def open(self, uuid, client_ip, user_agent):
        """Take a line slot for this channel. None means no stream: see tune()."""
        return self.tune(uuid, client_ip, user_agent)[0]

    def tune(self, uuid, client_ip, user_agent):
        """Take a line slot for this channel: (session, False) or (None, full). `full` is True when the channel can
        play but every line its streams could use was taken in this very attempt (the stream limit), False when it
        cannot play (unknown, switched off, no line, no address could be built).

        With every line busy, a browser watch, then a VOD play, on one of the channel's providers gives its line up:
        a tune or a recording always wins over a watch or a movie."""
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
        cands = sorted(streams,
                       key=lambda sp: (self._blocked(channel_cfg.get("id"), sp),
                                       self._is_bad(sp[1].get("id"), sp[0].get("stream_id")),
                                       _provider_rank(sp[1])))
        session, full = self._open(channel_cfg, cands, client_ip, user_agent)
        pids = {p.get("id") for _s, p in cands if p.get("enabled", True)}
        if session is None:
            owner = object()   # this tune's own guard: another tune ending never lifts it
            try:
                # A browser watch gives its line up first, then an on demand play.
                usable = self._usable_lines([(p, s.get("stream_id")) for s, p in cands if p.get("enabled", True)])
                for evict in (self._evict_watch, self._evict_vod):
                    if evict(pids, channel_cfg.get("name"), owner, lines=usable):
                        session, full = self._open(channel_cfg, cands, client_ip, user_agent)
                        if session is not None:
                            break
            finally:
                self._done_evicting(pids, owner)
        if session is None:
            log.warning("[%s] no free line for any stream of this channel", channel_cfg.get("name"))
        return session, full

    def _open(self, channel_cfg, cands, client_ip, user_agent):
        """Take the first free line for the first stream that can use one: (session, False), or (None, full) where
        `full` says every line was busy. A free line whose address cannot be built does not count as busy."""
        egress_settings = self._config().get("egress") or {}
        busy = free = False
        for stream, provider in cands:
            if not provider.get("enabled", True):
                continue
            for line in self._lines(provider, stream.get("stream_id")):
                with self._lock:
                    if not self._free_locked(provider, line):
                        busy = True
                        continue
                    free = True
                    # Reserve before building the URL so a concurrent tune cannot take it.
                    session = Session(self, channel_cfg, provider, line, stream, None, client_ip, user_agent)
                    self._route_locked(session, provider, egress_settings)
                    taken = {s.instance for s in self._sessions if str(s.channel_id) == str(session.channel_id)}
                    session.instance = next(i for i in range(len(taken) + 1) if i not in taken)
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

    def open_watch(self, provider_id, stream_id, name, client_ip, user_agent):
        """Take a free line of this provider for a browser watch of one stream. None when the provider is unknown or
        switched off, or no line is free: a watch never takes a line from anything."""
        cfg = self._config()
        provider = self._providers(cfg).get(provider_id)
        if provider is None or not provider.get("enabled", True):
            return None
        stream = {"provider": provider_id, "stream_id": str(stream_id)}
        egress_settings = cfg.get("egress") or {}
        for line in self._lines(provider, stream_id):
            with self._lock:
                if self._evicting_locked(provider_id):
                    return None   # a tune is freeing a line of this provider: it is not for a watch
                if not self._free_locked(provider, line):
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
        can use, and every line of a provider whose total limit (max_streams) is what is full."""
        keys = set()
        with self._lock:
            for provider, stream_id in pairs:
                pid = provider.get("id")
                keys |= {(pid, l.get("id")) for l in self._lines(provider, stream_id)}
                if self._provider_full_locked(provider, replacing):
                    keys |= {k for k in self._slots if k[0] == pid}
        return keys

    def _evict_watch(self, provider_ids, for_name, owner, skip=None, lines=None):
        """Stop one browser watch holding a line of these providers. True once its engine is dead and its line
        released (WatchSession.stop kills, then releases). A watch already stopping (closed, its engine still dying)
        is waited for first: its line frees by itself, and no playing watch is stopped for nothing. A watch another tune
        is already stopping or waiting for is that tune's line, so it is skipped. A watch on the line `skip`
        ((provider id, line id)) is left alone, and with `lines` (a set of such keys) only a watch on one of those is
        stopped: a bridged stream plays on its bridge line only, so a watch on another line frees nothing for it."""
        with self._lock:
            watches = [s for key, holders in self._slots.items() if key[0] in provider_ids and key != skip
                       and (lines is None or key in lines)
                       for s in holders if isinstance(s, WatchSession) and not s.claimed]
            watch = next((s for s in watches if s.closed), None) or next(iter(watches), None)
            if watch is None:
                return False
            watch.claimed = True
            # The freed line is for the tune: an on demand retry must not grab it meanwhile.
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
        """Keep watches and on demand retries off these providers' lines while `owner` (one tune) frees one. Holds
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

    # -- video on demand (app/vodproxy.py) --------------------------------------------------------------------------

    def vod_hold(self, provider_id, name, stop):
        """Take a line slot for a VOD play, like a tune does. None when every line of the provider is busy.
        `stop` ends the play's provider connection; the hub calls it (then releases) to free the line for a tune."""
        provider = self._providers(self._config()).get(provider_id)
        if provider is None or not provider.get("enabled", True):
            return None
        for line in self._lines(provider):
            with self._lock:
                if self._evicting_locked(provider_id):
                    return None   # a tune is taking a movie's line here: the movie's retry must not grab it back
                if self._free_locked(provider, line):
                    hold = VodHold(provider, line, name, stop)
                    # Pin the route this play will fetch by: a live session's if one is on air for the
                    # provider, else the configured endpoint now. Every reconnect asks live_egress, which
                    # reports this hold, so a later settings save cannot move the play to another exit.
                    on_air = self._live_egress_locked(provider_id)
                    if isinstance(on_air, str):
                        hold.egress_socks = on_air
                    else:
                        try:
                            from app import egress as egressmod
                            hold.egress_socks = egressmod.endpoint_for(
                                self._config().get("egress") or {}, provider_id,
                                kind=provider.get("type"))[1] or ""
                        except Exception:  # noqa: BLE001 - a route guess must never refuse the play its line
                            hold.egress_socks = ""
                    self._hold_locked(hold, (hold.provider_id, hold.line_id))
                    return hold
        return None

    def vod_release(self, hold):
        with self._lock:
            self._drop_locked(hold, (hold.provider_id, hold.line_id))

    def _evict_vod(self, provider_ids, for_name, owner, lines=None):
        """Stop one VOD play holding a line of these providers (of `lines` only, as in _evict_watch). True when a line
        was freed."""
        with self._lock:
            holds = [h for key, holders in self._slots.items() if key[0] in provider_ids
                     and (lines is None or key in lines) for h in holders if isinstance(h, VodHold)]
            if holds:
                self._start_evicting_locked(provider_ids, owner)
        for hold in holds:
            log.info("[%s] every line is busy: stopping VOD %s on %s / %s to free its line", for_name, hold.name,
                     hold.provider_name, hold.line_name)
            try:
                hold.stop()
            except Exception:  # noqa: BLE001
                log.exception("could not stop VOD %s", hold.name)
                self.vod_release(hold)
            # The play gives its line back once its provider connection is gone, from whichever thread sees that
            # (a stop already under way elsewhere, or a connection still opening at a slow panel). Wait for it.
            if not self.released_within([hold], VOD_STOP_WAIT):
                log.warning("[%s] VOD %s still has a provider connection open; its line stays busy", for_name,
                            hold.name)
                self._done_evicting(provider_ids, owner)
                return False
            return True
        return False

    def released_within(self, holds, timeout):
        """Wait up to `timeout` seconds for every one of `holds` (sessions, watches, VOD holds) to give its line slot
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

    def backup_streams(self, channel_id):
        """The streams the channel's engine may fail over to by itself, in order, as (URL, route) pairs.

        The route is the SOCKS address that stream must leave by ("" = direct), decided in this same call and
        returned with its URL: a separate shared map read after the call could be replaced by another request in
        between, and the engine would then get the wrong route, or none.

        An engine plays only its own format, and tsloop reaches every stream by its own tuned route. So the engine
        gets the playing stream plus the streams it can play that rank before the first one it cannot; that one is
        the hub's to switch to (`_engine_stuck`), so the channel's order holds across engines. Returns [] unless
        exactly one session runs the channel."""
        own, _cfg, plan = self._failover_plan(channel_id)
        if own is None:
            return []
        hand, cut = [], False
        for provider, line, stream_id, route, reach, bad, playing in plan:
            if playing and not reach and provider.get("type") == "fastchannels":
                continue   # same channel ID, but a refreshed bridge now requires another engine
            if playing or (reach and not cut):
                hand.append((provider, line, stream_id, route))
            elif not reach and not bad:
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

    def passthrough_locked(self, channel_id):
        """True once the channel's one session plays in passthrough and video has reached the DVR: its engine has
        no backups from then on, the stream it was tuned on included (it may have left it before the first video)."""
        with self._lock:
            mine = [s for s in self._sessions if str(s.channel_id) == str(channel_id)]
        return (len(mine) == 1 and mine[0].had_video and not mine[0].encoder
                and str(self._config().get("transcode") or "off") == "off")

    def _failover_plan(self, channel_id):
        """(session, config, plan): every usable stream of the channel in failover order for its one session, as
        (provider, line, stream id, route, reach, bad, playing). `reach`: the session's engine can play it itself
        (same format; for MPEG-TS also the same route). (None, config, []) unless exactly one session runs it.

        Streams on the running session's provider use the session's own line. A stream on another provider is
        included only if that provider has a free line right now; nothing is reserved, because the engine reads
        this list often (status checks) and a held slot would block other channels. If a failover and a new tune
        race for the same last line, the provider answers busy and the engine moves on. Disabled providers and
        lines are skipped."""
        cfg = self._config()
        channel_cfg = channel_of(cfg, id=channel_id)
        if channel_cfg is None:
            return None, cfg, []
        providers = self._providers(cfg)
        # One snapshot for the format map and the plan.
        snap = list(self._candidates(channel_cfg, providers))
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
            mine = [s for s in self._sessions if str(s.channel_id) == str(channel_id)]
            if len(mine) != 1:
                # None: nothing streams this channel, so nothing may connect for it. More than
                # one (two DVR connections on one channel): the request does not say which
                # engine asks, so any URL could land on the other session's line. Each engine
                # then stays on its own stream.
                return None, cfg, []
            own = mine[0]
            cands = sorted(snap, key=lambda sp: (self._blocked(channel_id, sp),
                                                 self._is_bad(sp[1].get("id"), sp[0].get("stream_id")),
                                                 _provider_rank(sp[1])))
            if any(not self._blocked(channel_id, sp) for sp in cands):
                cands = [sp for sp in cands if not self._blocked(channel_id, sp)]
            playing = (str(own.cur_key[0]), str(own.cur_key[1]))
            # Automatic failover never chooses a 4K/UHD feed, whatever tier would reach it (the engine's
            # own switches and _engine_stuck's cross-engine switch both work from this plan). A 4K feed
            # the user put on the channel by hand still tunes and Switches; while one is playing it stays
            # in the plan (the engine must know where it is) and failover from it goes to a non-4K stream.
            if uhd:
                cands = [sp for sp in cands
                         if (str(sp[1].get("id")), str(sp[0].get("stream_id"))) == playing
                         or (str(sp[1].get("id")), str(sp[0].get("stream_id"))) not in uhd]
            if own.had_video and not own.encoder and str(cfg.get("transcode") or "off") == "off":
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
            if self.health is not None:
                here = grp.get(playing)
                kin = lambda sp: bool(here and here[1]) and \
                    grp.get((str(sp[1].get("id")), str(sp[0].get("stream_id")))) == here   # noqa: E731
                cands.sort(key=lambda sp: (0 if (str(sp[1].get("id")), str(sp[0].get("stream_id"))) == playing else 1,
                                           self._is_bad(sp[1].get("id"), sp[0].get("stream_id")),
                                           _provider_rank(sp[1]), kin(sp), self._rank(channel_id, sp)))
            own_ts = str(getattr(own, "fmt", "") or "").lower() == "ts"
            for stream, provider in cands:
                if not provider.get("enabled", True):
                    continue
                pid = provider.get("id")
                route = self._backup_route_locked(own, provider, cfg)
                sid = stream.get("stream_id")
                key = (str(pid), str(sid))
                # tsloop reaches every stream by its own tuned route; a stream that must leave by another one
                # (a VPN'd backup of a direct tuner, say) needs a new engine, as a stream of the other format does.
                reach = ts.get(key, False) == own_ts and (not own_ts or route == (own.egress_socks or ""))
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
                    replacing = own if key == playing and not reach else None
                    line = next((l for l in lines if l.get("id") in held), None) or \
                        next((l for l in self._lines(provider, sid) if self._free_locked(provider, l, replacing)), None)
                if line is not None:
                    plan.append((provider, line, key[1], route, reach, self._is_bad(pid, key[1]), key == playing))
        return own, cfg, plan

    @staticmethod
    def _live_reserve(s):
        """The engine's reserve from its state file (written every second); None if not fresh."""
        script = "tsloop" if str(s.fmt).lower() == "ts" else "hlsloop"
        name = "%s-%s%s.json" % (script, hashlib.md5(("ch%s" % s.channel_id).encode()).hexdigest(),
                                  "~%d" % s.instance if s.instance else "")
        try:
            path = os.path.join("/tmp", name)
            if time.time() - os.path.getmtime(path) > 5:
                return None
            with open(path, encoding="utf-8") as f:
                res = json.load(f).get("res")
            return int(round(float(res))) if res is not None else None
        except (OSError, ValueError, TypeError):
            return None

    def _stream_no(self, cfg, s):
        """Which enabled stream plays, in the channel's current order (1 = main), for the card's badge. Worked out
        from the stream playing now, so a tune that skipped a blocked main, a drag or a promotion cannot leave
        the badge stale."""
        ch = channel_of(cfg, id=s.channel_id) or {}
        cur = (str(s.cur_key[0]), str(s.cur_key[1])) if s.cur_key else None
        enabled = [(str(r.get("provider")), str(r.get("stream_id"))) for r in ch.get("streams") or []
                   if not r.get("disabled")]
        if cur in enabled:
            return enabled.index(cur) + 1
        return s.stream_no     # tuning (nothing plays yet), or a stream no longer in the channel

    def _feeds_view(self, cfg, s):
        """Every stream of the session's channel for the card: which plays, which is disabled or blocked."""
        try:
            ch = channel_of(cfg, id=s.channel_id) or {}
            providers = self._providers(cfg)
            try:
                from app.providers import catalog as cat
            except Exception:  # noqa: BLE001
                cat = None
            cur = (str(s.cur_key[0]), str(s.cur_key[1])) if s.cur_key else None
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
                            "disabled": bool(ref.get("disabled")), "playing": (pid, sid) == cur, "blocked": bool(blk),
                            "blocked_until": blk["until"] if blk else None, "block_why": blk["why"] if blk else ""})
            return out
        except Exception:  # noqa: BLE001
            log.exception("could not list the streams of channel %s for the Status page", s.channel_id)
            return []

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
               expect_cur=None):
        """Move a playing session to another stream of its channel now (the Switch button).
        session: move only this session (a new DVR connection can take a closed one's instance number)."""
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
                    # A line can be disabled or removed while playing. Reserve a replacement just as
                    # when a FastChannels stream needs a different bridge line on the same provider.
                    own_line = next((l for l in provider.get("lines") or []
                                     if l.get("id") == s.line_id and l.get("enabled", True)), None)
                    same = (provider_id == str(s.provider_id) and own_line is not None
                            and self._line_serves(provider, own_line, stream_id))
                    reuse = False
                    if same:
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
                    raise ValueError("no free line on that stream's provider")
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
            spare, held = None, False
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
                        held = True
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
                    if held:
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
        with self._lock, s._lock:
            if s.closed:
                if not same and not reuse:
                    self._drop_locked(s, new_key)
                raise LookupError("this channel is not playing")
            if expect_cur is not None and (not s.cur_key
                                           or (str(s.cur_key[0]), str(s.cur_key[1]))
                                           != (str(expect_cur[0]), str(expect_cur[1]))):
                # The session moved to another stream since the caller planned this switch
                # (a hand Switch landed meanwhile): leave it where it is (return "" = no move).
                if not same and not reuse:
                    self._drop_locked(s, new_key)
                return ""
            if expect_disabled is not None:
                # Revalidated under the lock on a fresh read: a re-enable that committed after
                # feed_disabled's own check keeps playback where it is (return "" = no move).
                fresh_ch = channel_of(self._config(), id=channel_id)
                if fresh_ch is not None and any(
                        (str(r.get("provider")), str(r.get("stream_id")))
                        == (str(expect_disabled[0]), str(expect_disabled[1]))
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
                    if egressmod.direct_only(provider):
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
            if same:
                # A hand switch within the session's own provider, possibly after a failover onto another one: the
                # new engine leaves by its own provider's route again.
                self._back_home_locked(s)
            s.drop_after_kill.extend(k for k in s.extra_slots if not (reuse and k == new_key))
            s.extra_slots = []
            s.fmt, s.url, s.stream_id = fmt, url, stream_id
            s.cur_key, s.stream_no, s.input_fmt = (provider_id, stream_id), i + 1, {}
            s.fresh = True
            s.switch_msg = msg
            proc = s.proc
        self._remember(url, provider_id, line.get("id"), stream_id)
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
        key = (str(provider_id), str(stream_id))
        cfg = self._config()
        by_id = {str(c.get("id")): c for c in cfg.get("channels") or []}
        if str(channel_id) not in by_id:
            return None
        channel = by_id[str(channel_id)]
        if any((str(r.get("provider")), str(r.get("stream_id"))) == key
               for r in channel.get("streams") or [] if not r.get("disabled")):
            return None   # enabled again since the save that queued this: playback stays where it is
        providers = self._providers(cfg)

        def cur_of(x):
            return (str(x.cur_key[0]), str(x.cur_key[1])) if x.cur_key else None

        def owned(ch):
            """The channel's own enabled streams."""
            return {(str(r.get("provider")), str(r.get("stream_id"))) for r in ch.get("streams") or []
                    if not r.get("disabled")}

        def affected(x):
            return str(x.channel_id) == str(channel_id) and key in (cur_of(x), (str(x.provider_id), str(x.stream_id)))
        with self._lock:
            mine = [x for x in self._sessions if not x.closed and str(x.channel_id) in by_id and affected(x)]
        said = []
        for s in mine:
            ch = by_id[str(s.channel_id)]
            cur = cur_of(s)
            if cur and cur != key and cur in owned(ch):
                target = cur   # tuned to it but already on another stream: restart there so it cannot come back
            else:
                target = self._best_own(ch, providers, (key,))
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
        ranked = sorted(self._candidates(ch, providers),     # own streams only: Switch takes no other
                        key=lambda sp: (self._blocked(ch.get("id"), sp),
                                        self._is_bad(sp[1].get("id"), sp[0].get("stream_id")),
                                        _provider_rank(sp[1])))
        nxt = next(((st, p) for st, p in ranked if p.get("enabled", True)
                    and (str(p.get("id")), str(st.get("stream_id"))) not in skip), None)
        return (str(nxt[1].get("id")), str(nxt[0].get("stream_id"))) if nxt else None

    def status(self):
        now = time.time()
        cfg = self._config()
        with self._lock:
            sessions = list(self._sessions)
        out = []
        for s in sessions:
            up = max(now - s.started_at, 0.001)
            proc = s.proc
            out.append({
                "channel_id": s.channel_id, "uuid": s.uuid, "instance": s.instance, "channel": s.name, "state": "running",
                "provider_id": s.provider_id, "provider": s.provider_name,
                "egress": getattr(s, "egress_name", "direct"),
                "line_id": s.line_id, "line": s.line_name, "stream_id": s.stream_id,
                "uptime": round(now - s.started_at, 1), "bytes": s.bytes_out,
                "bitrate_bps": int(s.bytes_out * 8 / up), "restarts": len(s.restarts),
                "transcode": {"on": bool(s.encoder), "profile": getattr(s, "quality", None) or getattr(s, "tc_preset", None) or (self._config().get("transcode") or "off"),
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
                "clients": [{"ip": s.client_ip, "user_agent": s.user_agent,
                             "connected": round(now - s.started_at, 1), "bytes": s.bytes_out}],
            })
            if getattr(s, "game", None):
                out[-1]["game"] = s.game
            if isinstance(s, WatchSession):
                out[-1]["kind"] = "watch"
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
        for s in sessions:
            s.close()
