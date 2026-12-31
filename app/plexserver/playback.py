"""Playback support for the Plex facade: media facts, play queues and the watched state.

Media facts. A Plex app decides whether it can Direct Play from the codecs, size and tracks the server reports.
The provider's catalog only knows a title's container (and sometimes its length), so coax runs ffprobe on its own
/vod/ address the first time a title's details are opened or it is played, and keeps the answer on disk
(<data>/cache/plex-facts.json) for good: a file's codecs do not change. Never for list pages (a probe reads the
start and the index of the file through the provider). One probe at a time: each holds a provider line while it
runs, and a line is given back as soon as ffprobe exits (vodproxy.Plays.stop_idle), not 8 seconds later, so the
viewer's own play that follows a decision can take it on a one-line provider. A failed probe is tried again after
RETRY_AFTER, not on every request.

Watched state lives in <data>/cache/plex-viewstate.json: the resume point, the play count and the last viewing,
by ratingKey, from the apps' timeline, scrobble and unscrobble calls. One state for everyone who can see Coax (as
for WonkVOD); Plex's own per-user state belongs to its real libraries.
"""

import collections
import hashlib
import json
import logging
import subprocess
import threading
import time

from app import config as configmod

log = logging.getLogger("coax.plex")

PROBE_TIMEOUT = 60
PROBE_WAIT = 20.0            # a decision waits at most this long for its turn at the one probe (see ensure)
SAVE_EVERY = 60.0            # watched-state and facts saves: whole dict rewritten (fsync), at most once a minute
                             # from progress reports; terminal transitions save at once (see ViewState.timeline)
RETRY_AFTER = 60.0           # a read that failed is not tried again for this long (a busy line is soon free again)
PLAY_WAIT = 8.0              # a play queue waits this long for a title's facts
WATCHED_AT = 0.9          # Plex counts a title watched past 90%
QUEUE_LIMIT = 500

PLEX_CODECS = {"dts": "dca", "subrip": "srt", "hdmv_pgs_subtitle": "pgs", "dvd_subtitle": "vobsub",
               "webvtt": "vtt"}


class ProbeError(Exception):
    pass


def ffprobe(url, timeout=PROBE_TIMEOUT):
    """ffprobe's JSON for a URL. Raises ProbeError."""
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", url]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise ProbeError("ffprobe took longer than %d s" % timeout) from None
    except OSError as exc:
        raise ProbeError("ffprobe could not run: %s" % exc) from None
    if proc.returncode != 0:
        lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ProbeError("ffprobe failed: %s" % (lines[-1] if lines else "exit %d" % proc.returncode))
    try:
        return json.loads(proc.stdout.decode("utf-8", "replace"))
    except ValueError:
        raise ProbeError("ffprobe answered something that is not JSON") from None


def part_key(info):
    """The facts cache key of a part: its title at its provider, so it survives library rebuilds."""
    return "%s:%s:%s" % (info.get("provider_id"), info.get("kind"), info.get("item_id"))


def _stable_id(text):
    return int(hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()[:12], 16) % 10 ** 12 + 10 ** 12


def _num(value, kind=int):
    try:
        return kind(float(value)) if kind is int else kind(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _clean_stream(s):
    """One facts stream dict with scalar fields typed as plan() trusts them (str codecs,
    finite bounded numbers): a corrupt kept entry drops the bad field, never crashes play."""
    s = dict(s)
    for k in ("codec", "pixelFormat", "type", "codec_type", "colorTrc", "profile", "videoCodec",
              "container", "audioCodec", "videoProfile", "audioProfile", "videoResolution", "videoFrameRate",
              "colorSpace", "colorPrimaries", "chromaLocation", "language", "languageCode", "title",
              "audioChannelLayout", "displayTitle", "streamIdentifier", "layout",
              "pixel_format", "color_space", "color_trc", "color_primaries", "channel_layout"):
        if k in s:
            if isinstance(s[k], str):
                s[k] = s[k].strip()
            else:
                del s[k]
    for k in ("default", "selected", "forced", "DOVIPresent"):
        if k in s and not isinstance(s[k], bool):
            del s[k]
    for k in ("height", "width", "bitrate", "frameRate", "bitDepth", "bit_depth", "index", "id", "channels",
              "sampleRate", "samplingRate", "sample_rate", "sampling_rate", "duration_ms", "level",
              "codedWidth", "codedHeight", "streamType", "duration", "size"):
        if k in s:
            v = s[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not (abs(v) < 10 ** 12) \
                    or (k == "index" and not (0 <= v < 10 ** 9)):
                del s[k]
    for k in ("frame_rate", "fps", "r_frame_rate"):   # str (incl. "30000/1001") or finite number, never bool/container
        if k in s:
            v = s[k]
            if isinstance(v, str):
                s[k] = v.strip()
            elif isinstance(v, bool) or not isinstance(v, (int, float)) or not (abs(v) < 10 ** 12):
                del s[k]
    return s


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _clean_view_entry(entry):
    """One watch-state entry with numeric fields safe-inted (a corrupt kept file must not
    crash timeline/scrobble on every report)."""
    entry = dict(entry)
    for k in ("viewOffset", "viewCount", "lastViewedAt"):
        if k in entry:
            entry[k] = max(_safe_int(entry[k]), 0)
    return entry


def _frame_rate(text):
    try:
        top, _, bottom = str(text or "").partition("/")
        value = float(top) / float(bottom or 1)
    except (ValueError, ZeroDivisionError):
        return None
    return round(value, 3) if value > 0 else None


def _rate_label(rate):
    """Plex's videoFrameRate label."""
    if not rate:
        return None
    for low, high, label in ((23, 24.5, "24p"), (24.5, 25.5, "PAL"), (29, 30.5, "NTSC"), (49, 50.5, "50p"),
                             (59, 60.5, "60p")):
        if low < rate <= high:
            return label
    return "%gp" % round(rate)


def _resolution(width, height):
    if not width or not height:
        return None
    if width >= 3200 or height >= 1800:
        return "4k"
    for edge, label in ((1000, "1080"), (700, "720"), (560, "576"), (400, "480")):
        if height >= edge or width >= edge * 16 // 9:
            return label
    return "sd"


def _container(fmt, ext):
    name = (fmt or "").lower()
    ext = (ext or "").lower()
    if "matroska" in name:
        return "webm" if ext == "webm" else "mkv"
    if "mp4" in name or "mov" in name:
        return ext if ext in ("mov", "m4v") else "mp4"
    if "mpegts" in name:
        return "mpegts"
    if name.startswith("avi"):
        return "avi"
    return ext or name.split(",")[0] or None


def facts_from_probe(data, info):
    """ffprobe's JSON as Plex-shaped facts: the flat Media fields and ready Stream entries (Part.Stream).

    {"container", "duration" (ms), "bitrate" (kbps), "size", "videoCodec", "videoProfile", "width", "height",
     "aspectRatio", "videoResolution", "videoFrameRate", "audioCodec", "audioChannels", "audioProfile",
     "streams": [Plex Stream dicts], "probedAt"}; fields ffprobe did not report are left out.
    """
    fmt = data.get("format") or {}
    key = part_key(info)
    out = {"container": _container(fmt.get("format_name"), info.get("ext")), "probedAt": int(time.time())}
    duration = _num(fmt.get("duration"), float)
    if duration and duration > 0:
        out["duration"] = int(duration * 1000)
    bitrate = _num(fmt.get("bit_rate"))
    if bitrate:
        out["bitrate"] = bitrate // 1000
    size = _num(fmt.get("size"))
    if size:
        out["size"] = size
    streams = []
    default_audio = None
    for raw in data.get("streams") or []:
        kind = raw.get("codec_type")
        disposition = raw.get("disposition") or {}
        tags = raw.get("tags") or {}
        if kind == "video" and disposition.get("attached_pic"):
            continue   # cover art inside the file, not a picture track
        stream_type = {"video": 1, "audio": 2, "subtitle": 3}.get(kind)
        if stream_type is None:
            continue
        index = _num(raw.get("index"))
        codec = (raw.get("codec_name") or "").lower()
        codec = PLEX_CODECS.get(codec, codec)
        language = (tags.get("language") or "").strip().lower()
        title = (tags.get("title") or "").strip()
        stream = {"id": _stable_id("%s:%s" % (key, index)), "streamType": stream_type, "index": index,
                  "codec": codec, "streamIdentifier": str((index or 0) + 1),
                  "default": bool(disposition.get("default"))}
        if language and language != "und":
            stream["languageCode"] = language
        if title:
            stream["title"] = title
        if raw.get("profile"):
            stream["profile"] = str(raw["profile"]).lower()
        if stream_type == 1:
            width, height = _num(raw.get("width")), _num(raw.get("height"))
            rate = _frame_rate(raw.get("avg_frame_rate")) or _frame_rate(raw.get("r_frame_rate"))
            stream.update({k: v for k, v in (
                ("width", width), ("height", height), ("codedWidth", _num(raw.get("coded_width"))),
                ("codedHeight", _num(raw.get("coded_height"))), ("frameRate", rate),
                ("level", _num(raw.get("level"))), ("bitDepth", _num(raw.get("bits_per_raw_sample"))),
                ("pixelFormat", raw.get("pix_fmt")), ("colorSpace", raw.get("color_space")),
                ("colorTrc", raw.get("color_transfer")), ("colorPrimaries", raw.get("color_primaries")),
                ("chromaLocation", raw.get("chroma_location"))) if v not in (None, "", "unknown")})
            if any("dovi" in str(s.get("side_data_type", "")).lower() or "dolby vision" in
                   str(s.get("side_data_type", "")).lower() for s in raw.get("side_data_list") or []):
                stream["DOVIPresent"] = True
            label = codec.upper() + (" (%sp)" % height if height else "")
            stream["displayTitle"] = stream["extendedDisplayTitle"] = label
            if "videoCodec" not in out:
                out.update({k: v for k, v in (
                    ("videoCodec", codec), ("videoProfile", stream.get("profile")), ("width", width),
                    ("height", height), ("videoResolution", _resolution(width, height)),
                    ("videoFrameRate", _rate_label(rate)),
                    ("aspectRatio", round(width / height, 2) if width and height else None)) if v})
        elif stream_type == 2:
            channels = _num(raw.get("channels"))
            stream.update({k: v for k, v in (
                ("channels", channels), ("samplingRate", _num(raw.get("sample_rate"))),
                ("bitrate", (_num(raw.get("bit_rate")) or 0) // 1000 or None),
                ("audioChannelLayout", raw.get("channel_layout"))) if v})
            layout = {1: "Mono", 2: "Stereo", 6: "5.1", 8: "7.1"}.get(channels, "%s ch" % channels if channels else "")
            label = " ".join(x for x in (title or language.upper(), "(%s %s)" % (codec.upper(), layout)) if x)
            stream["displayTitle"] = stream["extendedDisplayTitle"] = label.strip()
            if default_audio is None or (stream["default"] and not default_audio["default"]):
                default_audio = stream
        else:
            if disposition.get("forced"):
                stream["forced"] = True
            label = title or language.upper() or "Subtitle"
            stream["displayTitle"] = stream["extendedDisplayTitle"] = "%s (%s)" % (label, codec.upper())
        streams.append(stream)
    if default_audio is not None:
        default_audio["selected"] = True
        out.update({k: v for k, v in (("audioCodec", default_audio["codec"]),
                                      ("audioChannels", default_audio.get("channels")),
                                      ("audioProfile", default_audio.get("profile"))) if v})
    out["streams"] = streams
    return out


class Facts:
    """Probed media facts by part, on disk. get() never probes; ensure() does, at most one at a time."""

    def __init__(self, path, prober=ffprobe, url_for=None, resolve=None, after=None, clock=time.monotonic):
        self.path = path
        self.prober = prober          # prober(url, timeout) -> ffprobe JSON; tests pass a fake
        self.url_for = url_for        # url_for(part info) -> the address to probe (coax's own /vod/)
        self.resolve = resolve        # resolve(part id) -> part info (PlexLibrary.part)
        self.after = after            # after(part info): runs once the probe is done (gives the line back)
        self.clock = clock
        self._lock = threading.Lock()         # the cache
        self._probe = threading.Lock()        # one probe at a time
        self._failed = {}                     # key -> when the last probe failed
        self._background = False
        self._saved = 0.0                     # last facts save (throttled like ViewState's, see SAVE_EVERY)
        self._flush_pending = False           # a deferred throttled write is scheduled
        self._data = self._read()

    def prune(self, keep):
        """Drop probed facts for parts no longer in the library (keep: part ids as strings)."""
        with self._lock:
            before = len(self._data)
            self._data = {k: v for k, v in self._data.items() if str(k) in keep}
            self._failed = {k: v for k, v in self._failed.items() if str(k) in keep}
            dropped = before - len(self._data)
        if dropped:
            with self._lock:
                self._save_locked()

    def _read(self):
        try:
            with open(self.path, "rb") as handle:
                data = json.loads(handle.read() or b"{}")
            if not isinstance(data, dict):
                return {}
            # Normalize entries: one corrupt facts entry must not crash library rendering
            # for every title (streams lists hold dicts only, as the prober writes them).
            out = {}
            for key, entry in data.items():
                if not isinstance(entry, dict):
                    continue
                entry = _clean_stream(entry)   # top-level scalars too (container/duration/...): consumers trust their types
                for field in ("streams", "video", "audio", "subtitles", "subtitle"):
                    if field in entry:
                        vals = entry[field]
                        entry[field] = [_clean_stream(s) for s in vals if isinstance(s, dict)] \
                            if isinstance(vals, list) else []
                out[key] = entry
            return out
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning("Plex: could not read the media facts (%s); probing again as titles are opened", exc)
            return {}

    def _info(self, part):
        """A part id or a part dict (PlexLibrary.part's answer) as a part dict, or None."""
        if isinstance(part, dict):
            if part.get("provider_id") is not None and part.get("item_id") is not None:
                return part
            part = part.get("id")
        if part is None or self.resolve is None:
            return None
        try:
            return self.resolve(int(part))
        except (TypeError, ValueError):
            return None

    def seconds(self, provider_id, kind, item_id):
        """A title's length in seconds from its probed facts ("m" or "e" for kind), or None when not probed yet."""
        with self._lock:
            known = self._data.get("%s:%s:%s" % (provider_id, kind, item_id)) or {}
        duration = known.get("duration")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and 0 < duration < 10 ** 12:
            return duration / 1000.0
        ms = known.get("duration_ms")   # the alias the library also accepts (milliseconds, as duration)
        return ms / 1000.0 if isinstance(ms, (int, float)) and not isinstance(ms, bool) \
            and 0 < ms < 10 ** 15 else None

    def get(self, part):
        info = self._info(part)
        if info is None:
            return None
        with self._lock:
            return self._data.get(part_key(info))

    def ensure(self, part, wait=True):
        """The facts for a part, probing it first if needed. wait=False starts the probe in the background (when
        none is running) and answers what is known now."""
        info = self._info(part)
        if info is None:
            return None
        key = part_key(info)
        with self._lock:
            known = self._data.get(key)
            failed = self._failed.get(key)
            if known is not None or (failed is not None and self.clock() - failed < RETRY_AFTER):
                return known
            if not wait:
                if self._background:
                    return None
                self._background = True
        if not wait:
            try:
                threading.Thread(target=self._run_background, args=(info,), name="plex-probe", daemon=True).start()
            except RuntimeError:
                with self._lock:
                    self._background = False   # thread never started: do not wedge background probing forever
                log.warning("Plex: could not start the background facts probe; it will retry on a later read")
            return None
        # Bounded wait for the one-probe lock (Dec 2026 review): unbounded, one title's 60 s probe (or a queue
        # of them) stalled decisions for unrelated titles and piled up handler threads. Past the bound the
        # caller decides without facts, as read_before_play already does for the play queue.
        return self._run(info, timeout=PROBE_WAIT)

    def read_before_play(self, part, timeout=PLAY_WAIT):
        """A title is about to play: wait for its facts, up to `timeout` (a provider that takes longer must not hold up
        the app, whose own decision then waits as it always did). Plex apps choose between playing the file and asking
        for a conversion from what the play queue says about it, so it has to say."""
        info = self._info(part)
        if info is None:
            return None
        key = part_key(info)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            known = self.ensure(part, wait=False)   # again each time: another title's read may be running first
            if known is not None:
                return known
            with self._lock:
                failed = self._failed.get(key)
                if failed is not None and self.clock() - failed < RETRY_AFTER:
                    return None
            time.sleep(0.05)
        return None

    def _run_background(self, info):
        try:
            self._run(info)
        finally:
            with self._lock:
                self._background = False

    def _run(self, info, timeout=None):
        key = part_key(info)
        acquired = self._probe.acquire() if timeout is None else self._probe.acquire(timeout=timeout)
        if not acquired:
            with self._lock:
                return self._data.get(key)   # another title's probe is running: answer what is known (maybe nothing)
        try:
            return self._probe_locked(info, key)
        finally:
            self._probe.release()

    def _probe_locked(self, info, key):
        """The probe itself, with _probe held by _run. Returns the facts (or what is known)."""
        with self._lock:   # probed while this one waited its turn
            if key in self._data:
                return self._data[key]
            failed = self._failed.get(key)
            if failed is not None and self.clock() - failed < RETRY_AFTER:
                return None   # a probe just failed for this title: respect the retry backoff
        started = time.monotonic()
        try:
            facts = facts_from_probe(self.prober(self.url_for(info), PROBE_TIMEOUT), info)
        except Exception as exc:  # noqa: BLE001 - an unreadable title still plays; Plex just knows less
            log.warning("Plex: could not read the media facts of %s: %s", info.get("title") or key, exc)
            with self._lock:
                self._failed[key] = self.clock()
            return None
        finally:
            if self.after is not None:
                try:
                    self.after(info)
                except Exception:  # noqa: BLE001
                    log.exception("Plex: could not give the probe's line back")
        log.debug("Plex: read the media facts of %s in %.1f s (%s, %s)", info.get("title") or key,
                 time.monotonic() - started, facts.get("videoCodec") or "no video",
                 facts.get("audioCodec") or "no audio")
        with self._lock:
            self._data[key] = facts
            self._failed.pop(key, None)
            self._save_locked()
        return facts

    def _save_locked(self):
        """Write the facts dict unless the last save was within SAVE_EVERY (throttled whole-dict save, Dec 2026
        review). A throttled write is deferred, not dropped: one timer writes it when the minute is up, so a
        burst's last probes still reach disk without a shutdown flush (RevEngine review). Caller holds _lock."""
        now = self.clock()
        if now - self._saved < SAVE_EVERY:
            if not self._flush_pending:
                self._flush_pending = True
                try:
                    timer = threading.Timer(max(SAVE_EVERY - (now - self._saved), 0.1), self._flush_deferred)
                    timer.daemon = True
                    timer.start()
                except RuntimeError:
                    self._flush_pending = False   # deferred save never scheduled: retry on the next probe
                    log.warning("Plex: could not schedule the deferred facts save; it will retry on a later probe")
            return
        self._saved = now
        self._flush_pending = False
        payload = json.dumps(self._data, separators=(",", ":")).encode("utf-8")
        try:
            configmod.atomic_write(self.path, payload, mode=0o644)
        except OSError as exc:
            log.warning("Plex: could not save the media facts: %s", exc)

    def _flush_deferred(self):
        with self._lock:
            self._flush_pending = False
            self._saved = 0.0
            self._save_locked()

    def flush(self):
        """Write whatever the save throttle held back (service shutdown)."""
        with self._lock:
            self._saved = 0.0
            self._save_locked()


class ViewState:
    """Resume points and play counts by ratingKey, on disk."""

    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        self._lock = threading.Lock()
        self._data = {}
        self._saved = 0.0
        try:
            with open(path, "rb") as handle:
                data = json.loads(handle.read() or b"{}")
            if isinstance(data, dict):
                self._data = {str(k): _clean_view_entry(v) for k, v in data.items()
                              if isinstance(v, dict)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning("Plex: could not read the watched state (%s); starting without it", exc)

    def get(self, rating_key):
        """{"viewOffset": ms, "viewCount": n, "lastViewedAt": unix seconds}, only the fields that are set."""
        with self._lock:
            entry = self._data.get(str(rating_key)) or {}
            return {k: entry[k] for k in ("viewOffset", "viewCount", "lastViewedAt") if entry.get(k)}

    def reload(self):
        """Read the file again (a backup was restored into it)."""
        fresh = ViewState(self.path, self.clock)
        with self._lock:
            self._data = fresh._data

    def restore(self, blob):
        """Take a backup's state: the file and what is in memory change together, so a progress report arriving
        meanwhile cannot write the old state back over it."""
        data = json.loads(blob or b"{}")
        if not isinstance(data, dict):
            raise ValueError("not a watch state")
        with self._lock:
            self._data = {str(k): _clean_view_entry(v) for k, v in data.items()
                          if isinstance(v, dict)}
            self._save(force=True)

    def forget_place(self, rating_key):
        """Drop a title's resume point (Remove from Continue Watching, or an app starting over); watched stays."""
        with self._lock:
            entry = self._data.get(str(rating_key))
            if entry and entry.pop("viewOffset", None) is not None:
                entry["finished"] = False
                self._save(force=True)

    def items(self):
        """Every title's state, {rating key: state}: Continue Watching and the watched counts of shows read it."""
        with self._lock:
            return {k: dict(v) for k, v in self._data.items()}

    def _save(self, force=False):
        # Throttled (Dec 2026 review): every progress report rewrote and fsynced the whole dict, which grows
        # with the library. A crash loses at most SAVE_EVERY seconds of resume points; finished/stopped force,
        # and flush() at shutdown writes whatever the throttle held back.
        now = self.clock()
        if not force and now - self._saved < SAVE_EVERY:
            return
        self._saved = now
        payload = json.dumps(self._data, separators=(",", ":")).encode("utf-8")
        try:
            configmod.atomic_write(self.path, payload, mode=0o644)
        except OSError as exc:
            log.warning("Plex: could not save the watched state: %s", exc)

    def flush(self):
        """Write whatever the save throttle held back (service shutdown)."""
        with self._lock:
            self._save(force=True)

    def timeline(self, rating_key, state, offset, duration=None):
        """A player's progress report (every few seconds while it plays, once when it stops)."""
        if not rating_key or offset is None:
            return
        key = str(rating_key)
        offset = min(max(_safe_int(offset), 0), 10 ** 15)
        try:
            duration = int(duration) if duration else 0
        except (TypeError, ValueError, OverflowError):
            duration = 0
        duration = min(max(duration, 0), 10 ** 12)   # WATCHED_AT * duration must stay float-safe
        with self._lock:
            entry = self._data.setdefault(key, {})
            if duration > 0 and offset >= WATCHED_AT * duration:
                if not entry.get("finished"):   # counted once per viewing, not on every report past 90%
                    entry.update(viewCount=_safe_int(entry.get("viewCount")) + 1, lastViewedAt=int(self.clock()),
                                 finished=True)
                    entry.pop("viewOffset", None)
                    self._save(force=True)   # the view count is the fact that must survive a crash
                    return
                entry.pop("viewOffset", None)
            elif offset > 0 and state in ("playing", "paused", "stopped", "buffering", None):
                entry.update(viewOffset=offset, lastViewedAt=int(self.clock()), finished=False)
            else:
                return
            self._save(force=state == "stopped")   # a stopped report is the last word: keep its resume point

    def scrobble(self, *rating_keys):
        """Marked watched by hand (or by the app at its end): one title, or every episode of a show, in one save."""
        if not rating_keys:
            return
        with self._lock:
            for key in rating_keys:
                entry = self._data.setdefault(str(key), {})
                entry.update(viewCount=_safe_int(entry.get("viewCount")) + 1, lastViewedAt=int(self.clock()),
                             finished=True)
                entry.pop("viewOffset", None)
            self._save(force=True)

    def unscrobble(self, *rating_keys):
        with self._lock:
            dropped = [self._data.pop(str(key), None) for key in rating_keys]
            if any(d is not None for d in dropped):
                self._save(force=True)


class PlayQueues:
    """Play queues in memory: one title each (Coax plays what was picked; the app asks for the next episode)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._queues = collections.OrderedDict()
        self._next = 1000

    def allocate(self):
        """The next queue id, without storing a queue: the id space for facade-visible
        livetv queue ids, so a sidecar-issued queue (translated onto one of these) and a
        local VOD queue can never collide — they draw from the same counter."""
        with self._lock:
            self._next += 1
            return self._next

    def create(self, selected_key, context_key):
        queue_id = self.allocate()
        with self._lock:
            self._queues[queue_id] = (str(selected_key), str(context_key or selected_key))
            while len(self._queues) > QUEUE_LIMIT:
                self._queues.popitem(last=False)
            return queue_id

    def get(self, queue_id):
        with self._lock:
            return self._queues.get(queue_id)

    def forget(self, queue_id):
        with self._lock:
            self._queues.pop(queue_id, None)
