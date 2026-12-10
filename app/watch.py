"""Watching a live stream in a browser: MPEG-TS bytes in, one long fragmented MP4 (or MPEG-TS for VLC) out.

ffmpeg reads pipe:0 and writes pipe:1, so no address, and no login, ever reaches its command line or the output.
The picture is copied when it is H.264 (or HEVC to a browser that says it plays HEVC) and converted otherwise (at most 1080p, the frame rate kept); the sound is
AAC stereo from the track in Settings' Audio language (as the engines choose), or silence when the stream has none."""
import http.client
import importlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid

from app.plexserver import transcode

log = logging.getLogger("coax.watch")

PROBE_BYTES = 2_000_000
PROBE_SECONDS = 3.0
CHUNK = 65536
MAX_REPLAY = 16_000_000
ENDED_KEEP = 60.0           # an ended watch is still described this long, then forgotten
DVR_CONNECT_TIMEOUT = 10.0
DVR_READ_TIMEOUT = 20.0     # the hub's WATCH_NO_VIDEO: a Channels DVR stream that stalls this long ends the watch
RELEASE_WAIT = 7.0          # how long a replaced watch may take to kill its engine and release its line
STOPPED_KEEP = 256          # play numbers of stops kept, the oldest dropped first
STOPPING_WAIT = 3.0         # how long a new watch waits for another watch of its provider that is stopping
WID = re.compile(r"^[A-Za-z0-9-]{8,40}$")


def _ffmpeg():
    return shutil.which("ffmpeg") or "/usr/local/bin/ffmpeg"


def _ffprobe():
    return shutil.which("ffprobe") or "/usr/local/bin/ffprobe"


def _rate(text):
    try:
        top, _, bottom = (text or "").partition("/")
        value = float(top) / float(bottom or 1)
        return value if 1 <= value <= 120 else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


# ffprobe's dispositions of an extra track (the engines' "not main": audio description, hearing impaired, commentary).
# ffprobe misses what the engine's aslots.describe also reads: ATSC AC-3 bsmod, DVB component type, supplementary audio.
EXTRA = ("visual_impaired", "hearing_impaired", "comment", "descriptions")


def _canon(code):
    """A language tag as the engines read it (aslots.canon: "spa" for "es" or "esp", "" for "und"). The engine modules
    import each other by bare name (they run as scripts from app/engine), so that folder goes at the end of the path.
    If the module cannot load, the tag is compared as written (lowercased, "und" as untagged): a watch still plays."""
    try:
        try:
            aslots = importlib.import_module("aslots")
        except ImportError:
            engine = os.path.join(os.path.dirname(os.path.abspath(__file__)), "engine")
            if engine not in sys.path:
                sys.path.append(engine)
            aslots = importlib.import_module("aslots")
        return aslots.canon(code)
    except Exception as e:
        log.warning("watch: the engine's language codes could not load (%s); tags are compared as written",
                    type(e).__name__)
        text = (code or "").strip().lower()
        return "" if text == "und" else text


def audio_track(tracks, language):
    """Which audio track plays (its number among the audio tracks), like the engines' choice (aslots _group and
    _choose): the tracks in the preferred language, else those in the main track's language (untagged counts as it),
    else all; an extra track (audio description...) only when there is nothing else. In the group, the most channels
    win, then Dolby, then the earlier track. tracks: [{"lang", "main", "channels", "codec"}] in stream order."""
    if not tracks:
        return 0
    candidates = [i for i, t in enumerate(tracks) if t.get("main", True)] or list(range(len(tracks)))
    langs = {i: _canon(tracks[i].get("lang")) for i in candidates}
    want = _canon(language)
    main_lang = langs[candidates[0]]
    for group in ([i for i in candidates if want and langs[i] == want],
                  [i for i in candidates if langs[i] in ("", main_lang)]):
        if group:
            break
    else:
        group = candidates
    return max(group, key=lambda i: (int(tracks[i].get("channels") or 0), tracks[i].get("codec") in ("ac3", "eac3"), -i))


def probe(head):
    """What the first bytes of a stream hold: {"video": codec or None, "height": int, "fps": float, "audio": bool,
    "audio_tracks": [{"lang", "main", "channels", "codec"}] in stream order}."""
    info = {"video": None, "height": 0, "fps": 0.0, "audio": False, "audio_tracks": []}
    try:
        result = subprocess.run([_ffprobe(), "-v", "error", "-probesize", str(PROBE_BYTES), "-analyzeduration",
                                 "3000000", "-show_streams", "-of", "json", "-i", "pipe:0"],
                                input=head[:PROBE_BYTES], capture_output=True, timeout=20)
        found = json.loads(result.stdout or b"{}").get("streams", [])
    except (OSError, subprocess.SubprocessError, ValueError):
        return info
    for stream in found:
        kind = stream.get("codec_type")
        if kind == "video" and info["video"] is None:
            info["video"] = stream.get("codec_name")
            info["profile"] = stream.get("profile") or ""
            info["height"] = int(stream.get("height") or 0)
            info["fps"] = _rate(stream.get("avg_frame_rate")) or _rate(stream.get("r_frame_rate"))
        elif kind == "audio":
            info["audio"] = True
            disposition = stream.get("disposition") or {}
            info["audio_tracks"].append({"lang": str((stream.get("tags") or {}).get("language") or ""),
                                         "main": not any(disposition.get(k) for k in EXTRA),
                                         "channels": int(stream.get("channels") or 0),
                                         "codec": str(stream.get("codec_name") or "")})
    return info


def _plan(info):
    video = info.get("video")
    height = int(info.get("height") or 0) or 720
    # HEVC only as the page asked the browser: Main or Main 10, a known height up to 1080p (level 4.1).
    if (video or "").lower() == "h264" or ((video or "").lower() == "hevc" and info.get("browser_hevc")
                                           and info.get("profile") in ("Main", "Main 10") and 0 < int(info.get("height") or 0) <= 1080):
        return {"video": "copy", "tonemap": False, "source_video": video}
    return {"video": "convert", "height": min(height, 1080), "bitrate": 6000 if height > 720 else 4000,
            "fps": info.get("fps") or 25.0, "tonemap": False, "source_video": video}


def attempts(info, hw):
    """The ways to run this stream, in order (a GPU way can fail; the CPU is the last). An HEVC copy that ffmpeg cannot
    make is followed by the ways to convert it."""
    ways = transcode.attempts(_plan(info), hw)
    if info.get("browser_hevc") and ways == [("copy", False)] and (info.get("video") or "").lower() == "hevc":
        ways += transcode.attempts(_plan(dict(info, browser_hevc=False)), hw)
    return ways


def command(info, hw, fmt, n=0, ways=None):
    """The ffmpeg command: stdin to stdout. fmt is "mp4" (the browser) or "ts" (VLC). n picks the way to try, from
    `ways` (attempts(info, hw) when not given)."""
    if ways is None:
        ways = attempts(info, hw)
    way, tonemap = ways[min(n, len(ways) - 1)]
    plan = _plan(info if way == "copy" else dict(info, browser_hevc=False))
    pre, out = transcode.video_args(plan, way, tonemap)
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y"] + pre
    cmd += ["-drc_scale:a", "0", "-fflags", "+discardcorrupt", "-probesize", str(PROBE_BYTES), "-analyzeduration", "3000000",
            "-i", "pipe:0"]
    if info.get("audio"):
        cmd += ["-map", "0:v:0", "-map", "0:a:%d" % int(info.get("audio_index") or 0)]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
    cmd += ["-sn", "-dn", "-map_metadata", "-1"] + out
    if way == "copy" and (info.get("video") or "").lower() == "hevc":
        cmd += ["-tag:v", "hvc1"]   # Safari plays hvc1 only; ffmpeg would write hev1
    cmd += ["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000"]
    if fmt == "ts":
        cmd += ["-f", "mpegts", "pipe:1"]
    else:
        cmd += ["-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "2000000",
                "-f", "mp4", "pipe:1"]
    return cmd


class Pipe:
    """One watch: a byte source in, a browser-ready stream out."""

    def __init__(self, source, fmt, hw, language="", hevc=False):
        self.source = source
        self.hevc = hevc and fmt == "mp4"   # the page said its browser plays HEVC in MP4
        self.fmt = fmt
        self.hw = hw
        self.language = language     # Settings' Audio language ("" for the main track's)
        self.info = {}
        self.proc = None
        self.feeder = None
        self._it = None
        self._stop = threading.Event()
        self._source_closed = False
        self._got_output = False
        self._sent = []
        self._way = 0
        self._attempts = []
        self._ways = 1
        self._off = threading.Event()
        self._lock = threading.Lock()

    def start(self):
        from app.hub import _has_video
        self._it = iter(self.source)
        head, begun = [], None
        size = skipped = 0
        try:
            # The window starts at the first real packet: an engine can take seconds to send it, and one chunk read
            # alone misses the frame rate, or the program tables and the sound. The null packets the hub sends while
            # a source starts (a DRM bridge answers "starting" for a while) are left out: a window of them alone
            # finds no picture and no sound, and the watch would convert on the CPU with silence.
            while size < PROBE_BYTES and (begun is None or time.monotonic() - begun < PROBE_SECONDS) \
                    and not self._stop.is_set():
                try:
                    data = next(self._it)
                except StopIteration:
                    break
                if begun is None and not _has_video(data, skipped % 188):
                    skipped += len(data)
                    continue
                if begun is None:
                    begun = time.monotonic()
                head.append(data)
                size += len(data)
        except Exception:
            self.close()
            raise
        if self._stop.is_set():
            self._close_source()   # close() could not while this thread was inside the source
            return
        blob = b"".join(head)
        info = probe(blob)
        info["audio_index"] = audio_track(info.get("audio_tracks") or [], self.language)
        info["browser_hevc"] = self.hevc
        self._attempts = attempts(info, self.hw)   # before info: how() reads both once info is set
        self.info = info
        self._sent = [blob]
        self._ways = len(self._attempts)
        with self._lock:
            stopped = self._stop.is_set()
            if not stopped:
                self._launch(0)
        if stopped:
            self._close_source()

    def how(self):
        """How the picture is made: "copied", "converted (GPU)" or "converted (CPU)"; "" before the probe."""
        if not self.info:
            return ""
        ways = self._attempts
        way = ways[min(self._way, len(ways) - 1)][0]
        if way == "copy":
            return "copied"
        return "converted (CPU)" if way == "cpu" else "converted (GPU)"

    def _launch(self, n):
        self._way = n
        self.proc = subprocess.Popen(command(self.info, self.hw, self.fmt, n, self._attempts), stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._off = threading.Event()
        self.feeder = threading.Thread(target=self._feed, args=(self.proc, self._off, list(self._sent)), daemon=True)
        self.feeder.start()

    def _feed(self, proc, off, replay):
        try:
            for data in replay:
                proc.stdin.write(data)
            proc.stdin.flush()
            while not self._stop.is_set() and not off.is_set():
                try:
                    data = next(self._it)
                except StopIteration:
                    break
                if self._stop.is_set():
                    break
                if not self._got_output and sum(map(len, self._sent)) < MAX_REPLAY:
                    self._sent.append(data)   # kept until ffmpeg shows output, for another try
                if off.is_set():
                    break
                proc.stdin.write(data)
                proc.stdin.flush()
        except (OSError, ValueError):
            pass
        except Exception as error:
            log.warning("watch source ended: %s", type(error).__name__)
        finally:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass
            if self._stop.is_set():
                self._close_source()   # a generator can only be closed from the thread running it

    def chunks(self):
        while True:
            proc = self.proc
            if proc is None:
                return
            try:
                data = proc.stdout.read1(CHUNK)
            except (OSError, ValueError):
                data = b""
            if data:
                if not self._got_output:
                    self._got_output = True
                    self._sent = []
                yield data
                continue
            code = proc.wait()
            if self._got_output or self._stop.is_set() or code == 0 or self._way + 1 >= self._ways:
                return
            log.warning("watch ffmpeg way %d exited with %s before any output; trying the next", self._way, code)
            self._off.set()
            # The feeder may be inside a slow read of the source: the next way waits for it rather than give up. The
            # read ends on its own (the hub's and Channels DVR's no-video limits) or on a stop.
            while self.feeder.is_alive() and not self._stop.is_set():
                self.feeder.join(0.5)
            with self._lock:
                if self._stop.is_set() or self.feeder.is_alive():
                    return
                self._launch(self._way + 1)

    def close(self):
        with self._lock:
            already = self._stop.is_set()
            self._stop.set()
            proc = self.proc
        if already:
            return
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            for handle in (proc.stdin, proc.stdout):
                try:
                    handle.close()
                except (OSError, ValueError):
                    pass
        self._close_source()

    def _close_source(self):
        with self._lock:
            if self._source_closed:
                return
        # Every source is its own iterator (a generator, DvrStream), so closing it closes the one the feeder reads.
        closer = getattr(self.source, "close", None)
        if closer:
            try:
                closer()
            except ValueError:
                return   # the feeder is inside it: it closes the source when it comes back
            except Exception as error:
                log.debug("watch source close: %s", type(error).__name__)
            with self._lock:
                self._source_closed = True


class DvrUnavailable(Exception):
    """Channels DVR did not answer, or would not give the stream."""


class DvrStream:
    """A Channels DVR channel's stream, read in chunks. Connected when made (so an unreachable DVR fails before the
    first byte); `reason` says why it ended by itself: "no_video" (nothing for DVR_READ_TIMEOUT) or "engine_ended"."""

    def __init__(self, url):
        parts = urllib.parse.urlsplit(url)
        kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        self.reason = ""
        self._closed = False
        self._conn = kind(parts.hostname, parts.port, timeout=DVR_CONNECT_TIMEOUT)
        self._sock = None
        self._resp = None
        path = parts.path + ("?" + parts.query if parts.query else "")
        try:
            self._conn.connect()
            self._sock = self._conn.sock
            self._sock.settimeout(DVR_READ_TIMEOUT)
            self._conn.request("GET", path, headers={"User-Agent": "coax"})
            self._resp = self._conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            self.close()
            raise DvrUnavailable(type(exc).__name__) from None
        if self._resp.status != 200:
            status = self._resp.status
            self.close()
            raise DvrUnavailable("HTTP %d" % status)

    def __iter__(self):
        return self

    def __next__(self):
        if self._closed:
            raise StopIteration
        why = "engine_ended"
        try:
            data = self._resp.read1(CHUNK)
        except TimeoutError:
            data, why = b"", "no_video"
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            data = b""
        if data:
            return data
        if not self._closed:
            self.reason = self.reason or why
            if why == "no_video":
                log.warning("watch: Channels DVR sent nothing for %.0fs; watch ended", DVR_READ_TIMEOUT)
        self.close()
        raise StopIteration

    def close(self):
        """Safe from any thread and more than once: a read in progress on another thread returns at once."""
        self._closed = True
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for handle in (self._resp, self._conn):
            if handle is not None:
                try:
                    handle.close()
                except Exception:  # noqa: BLE001
                    pass


def dvr_stream(cfg, device, number):
    """GET {dvr}/devices/{device}/channels/{number}/stream.mpg. Raises DvrUnavailable when it does not answer."""
    from app import channels_dvr
    try:
        base = channels_dvr.dvr_url(cfg)
    except Exception:  # noqa: BLE001 - no Channels DVR URL set
        raise DvrUnavailable("no Channels DVR URL") from None
    url = "%s/devices/%s/channels/%s/stream.mpg" % (base, urllib.parse.quote(str(device), safe=""),
                                                    urllib.parse.quote(str(number), safe=""))
    return DvrStream(url)


class Refused(Exception):
    """A watch that cannot start: an HTTP status, a message and a reason code for the page."""

    def __init__(self, status, message, reason):
        super().__init__(message)
        self.status, self.message, self.reason = status, message, reason


class Watch:
    """One watch: its pipe, its hub session (None for a Channels DVR watch) and its source, until it ends."""

    def __init__(self, wid, kind, seq=None):
        self.wid = wid
        self.kind = kind
        self.seq = seq              # the page's play number (None from VLC)
        self.pipe = None
        self.session = None
        self.source = None
        self.started = time.time()
        self.ended = None           # time.monotonic() when it ended
        self.done = threading.Event()
        # Clear while its Channels DVR request is out and not yet in the watch's hands: nothing can close it then.
        self.settled = threading.Event()
        self.settled.set()
        self._reason = ""
        self._lock = threading.Lock()

    @property
    def reason(self):
        return self._reason if self.ended is not None else ""

    def attach(self, session=None, source=None, pipe=None):
        """Give the watch what it now holds. False (and all of it stopped) when the watch already ended."""
        with self._lock:
            if self.ended is None:
                self.session = session or self.session
                self.source = source if source is not None else self.source
                self.pipe = pipe or self.pipe
                return True
        _stop(pipe, session, source, "stopped")
        return False

    def end(self, reason=None):
        """Stop everything: ffmpeg and the source, then the hub session (which kills its engine, then releases its
        line). reason None means it ended by itself: the session's or source's own reason is kept. Idempotent."""
        with self._lock:
            if self.ended is None:
                own = (self.session.reason if self.session is not None else "") or \
                    getattr(self.source, "reason", "") or ""
                self._reason = own or reason or "engine_ended"
                self.ended = time.monotonic()
            pipe, session, source = self.pipe, self.session, self.source
        _stop(pipe, session, source, self._reason)
        self.done.set()

    def describe(self):
        info = getattr(self.pipe, "info", None) or {}
        how = ""
        if self.pipe is not None:
            try:
                how = self.pipe.how()
            except Exception:  # noqa: BLE001
                how = ""
        return {"state": "ended" if self.ended is not None else "playing", "reason": self.reason, "how": how,
                "source": {"video": info.get("video"), "height": info.get("height") or 0,
                           "fps": info.get("fps") or 0, "audio": bool(info.get("audio"))}}


def _stop(pipe, session, source, reason):
    if pipe is not None:
        try:
            pipe.close()
        except Exception:  # noqa: BLE001
            log.exception("watch: closing the pipe")
    elif source is not None and hasattr(source, "close"):
        try:
            source.close()
        except Exception:  # noqa: BLE001
            pass
    if session is not None:
        try:
            session.stop(reason)
        except Exception:  # noqa: BLE001
            log.exception("watch: stopping the session")


class Watches:
    """Every browser watch by its id (`wid`, from the page). One wid plays one thing: a new watch with the id of a
    running one stops that one first, engine dead and line released, before it takes a line."""

    def __init__(self, get_hub, get_config, hw=None):
        self.get_hub = get_hub
        self.get_config = get_config
        self.hw = hw                    # "vaapi", "nvenc" or "cpu"; found on first use
        self.make_pipe = Pipe
        self.dvr_source = dvr_stream
        self._watches = {}
        self._seqs = {}                 # wid: the highest play number a GET of it brought
        self._stopped = {}              # wid: the highest play number a stop of it brought (at most STOPPED_KEEP)
        self._lock = threading.Lock()   # guards _watches, _seqs and _stopped
        self._opening = threading.Lock()  # one open at a time: stop the old, then take a line

    @staticmethod
    def new_id():
        return uuid.uuid4().hex

    def _hw(self):
        if self.hw is None:
            try:
                self.hw = transcode.detect_hw(_ffmpeg())
            except Exception:  # noqa: BLE001
                self.hw = "cpu"
        return self.hw

    def _prune(self):
        now = time.monotonic()
        with self._lock:
            for wid in [w for w, watch in self._watches.items()
                        if watch.ended is not None and now - watch.ended > ENDED_KEEP]:
                del self._watches[wid]
                self._seqs.pop(wid, None)
                # Its stops stay (STOPPED_KEEP bounds them): one may be for the next play of the wid, not yet here.

    def get(self, wid):
        self._prune()
        with self._lock:
            return self._watches.get(wid)

    def status(self, wid):
        watch = self.get(wid)
        return watch.describe() if watch is not None else None

    def stop(self, wid, reason="stopped", seq=None):
        """Stop the watch with this id. A stop with a play number lower than the watch's is a late one of an earlier
        play of the same player: it is ignored."""
        if seq is not None:
            # Kept even before its GET came: a stop can overtake the GET of its own play, which then opens nothing.
            with self._lock:
                self._stopped[wid] = max(seq, self._stopped.pop(wid, seq))
                while len(self._stopped) > STOPPED_KEEP:
                    del self._stopped[next(iter(self._stopped))]
        watch = self.get(wid)
        if watch is not None:
            if seq is not None and watch.seq is not None and seq < watch.seq:
                return watch
            watch.end(reason)
        return watch

    def _replace(self, wid):
        """Stop the running watch with this id and wait until its line is back."""
        old = self.stop(wid)
        # Its Channels DVR request may still wait for an answer: never send a second one beside it.
        if old is not None and not old.settled.wait(DVR_CONNECT_TIMEOUT + DVR_READ_TIMEOUT):
            log.warning("watch: the replaced watch's Channels DVR request has not ended")
        session = old.session if old is not None else None
        hub = self.get_hub()
        if session is None or hub is None:
            return
        if not hub.released_within([session], RELEASE_WAIT):
            log.warning("watch: the replaced watch is still stopping; its line stays busy")

    def _stopping(self, hub, provider_id):
        """Sessions of this provider's watches that are stopping: ended (or ending) with the line still held, or
        ended in the last STOPPING_WAIT seconds. A new tab of the same player has another wid, so _replace misses
        them."""
        now = time.monotonic()
        with self._lock:
            found = [(w, w.session) for w in self._watches.values()
                     if w.session is not None and str(w.session.provider_id) == str(provider_id)]
        out = []
        for watch, session in found:
            held = bool(hub.holding(session))
            ending = watch.ended is not None or session.closed or bool(session.reason)
            if (ending and held) or (watch.ended is not None and now - watch.ended <= STOPPING_WAIT):
                out.append(session)
        return out

    def play(self, wid, target, name, fmt, client_ip, user_agent, seq=None, hevc=False):
        """Start a watch of one feed and return it with its pipe started. Raises Refused before any byte. seq is the
        page's play number: a GET with a lower one than this wid already had, or with one already stopped, arrived
        late and opens nothing. hevc: the page's browser plays HEVC, so an HEVC feed is copied."""
        kind = target.get("kind")
        if kind == "stream" and not (target.get("provider") and target.get("stream_id") not in (None, "")):
            kind = None
        if kind == "dvr" and not (target.get("device") and target.get("number") not in (None, "")):
            kind = None
        if kind not in ("stream", "dvr"):
            raise Refused(409, "this row has nothing coax can play", "cannot_play")
        with self._opening:
            if seq is not None:
                with self._lock:
                    if seq < self._seqs.get(wid, seq) or seq <= self._stopped.get(wid, -1):
                        raise Refused(409, "this watch was stopped", "stopped")
                    self._seqs[wid] = seq
            try:
                self._replace(wid)
                watch = Watch(wid, kind, seq)
                if kind == "dvr":
                    watch.settled.clear()     # before it is listed: a replacement waits for its request
                if kind == "stream":
                    hub = self.get_hub()
                    if hub is None:
                        raise Refused(503, "the stream hub is not running", "no_line")
                    session = hub.open_watch(target["provider"], str(target["stream_id"]), name, client_ip,
                                             user_agent)
                    if session is None:
                        # Another watch of this provider is stopping (its engine dies before its line is released):
                        # wait for the release, then ask once more. Never while its line is held.
                        stopping = self._stopping(hub, target["provider"])
                        if stopping and hub.released_within(stopping, STOPPING_WAIT):
                            session = hub.open_watch(target["provider"], str(target["stream_id"]), name, client_ip,
                                                     user_agent)
                    if session is None:
                        raise Refused(503, "every line of this provider is busy", "no_line")
                    watch.session = session
            except Refused:
                with self._lock:
                    if wid not in self._watches:
                        self._seqs.pop(wid, None)     # nothing of this wid is kept: neither is its play number
                raise
            self._prune()
            with self._lock:
                self._watches[wid] = watch
                # Its stop can come while it waits for a line above: that stop found only the old watch.
                stopped = seq is not None and seq <= self._stopped.get(wid, -1)
            if stopped:
                watch.settled.set()       # its Channels DVR request is never sent
                watch.end("stopped")
                raise Refused(409, "this watch was stopped", "stopped")
        try:
            if kind == "dvr":
                try:
                    source = self.dvr_source(self.get_config(), target["device"], str(target["number"]))
                    attached = watch.attach(source=source)    # an ended watch closes it here
                except DvrUnavailable as exc:
                    log.warning("watch: Channels DVR did not answer (%s)", exc)
                    watch.end("dvr")
                    raise Refused(503, "Channels DVR did not answer", "dvr") from None
                finally:
                    watch.settled.set()
                if not attached:
                    raise Refused(409, "this watch was stopped", "stopped")
            else:
                source = watch.session.iter_bytes()
            language = str((self.get_config() or {}).get("audio_language") or "")
            pipe = self.make_pipe(source, fmt, self._hw(), language=language, hevc=hevc)
            if not watch.attach(source=source, pipe=pipe):
                raise Refused(409, "this watch was stopped", "stopped")
            pipe.start()
        except Refused:
            watch.end("stopped")
            raise
        except BaseException as exc:
            log.warning("watch: could not start: %s", type(exc).__name__)
            watch.end("dvr" if kind == "dvr" else "engine_ended")
            if isinstance(exc, Exception):
                if kind == "dvr":
                    raise Refused(503, "Channels DVR did not answer", "dvr") from None
                raise Refused(503, "the stream did not start", "engine_ended") from None
            raise
        return watch
