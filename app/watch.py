"""Watching a live stream in a browser: MPEG-TS bytes in, one long fragmented MP4 (or MPEG-TS for VLC) out.

ffmpeg reads pipe:0 and writes pipe:1, so no address, and no login, ever reaches its command line or the output.
The picture is copied when it is H.264 and converted otherwise (at most 1080p, the frame rate kept); the sound is
AAC stereo, or silence when the stream has none."""
import json
import logging
import shutil
import subprocess
import threading
import time

from app.plexserver import transcode

log = logging.getLogger("coax.watch")

PROBE_BYTES = 2_000_000
PROBE_SECONDS = 3.0
CHUNK = 65536
MAX_REPLAY = 16_000_000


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


def probe(head):
    """What the first bytes of a stream hold: {"video": codec or None, "height": int, "fps": float, "audio": bool}."""
    info = {"video": None, "height": 0, "fps": 0.0, "audio": False}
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
            info["height"] = int(stream.get("height") or 0)
            info["fps"] = _rate(stream.get("avg_frame_rate")) or _rate(stream.get("r_frame_rate"))
        elif kind == "audio":
            info["audio"] = True
    return info


def _plan(info):
    video = info.get("video")
    height = int(info.get("height") or 0) or 720
    if (video or "").lower() == "h264":
        return {"video": "copy", "tonemap": False, "source_video": video}
    return {"video": "convert", "height": min(height, 1080), "bitrate": 6000 if height > 720 else 4000,
            "fps": info.get("fps") or 25.0, "tonemap": False, "source_video": video}


def attempt_count(info, hw):
    """How many ways there are to run this stream (a GPU way can fail; the CPU is the last)."""
    return len(transcode.attempts(_plan(info), hw))


def command(info, hw, fmt, n=0):
    """The ffmpeg command: stdin to stdout. fmt is "mp4" (the browser) or "ts" (VLC). n picks the way to try."""
    plan = _plan(info)
    ways = transcode.attempts(plan, hw)
    way, tonemap = ways[min(n, len(ways) - 1)]
    pre, out = transcode.video_args(plan, way, tonemap)
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y"] + pre
    cmd += ["-drc_scale:a", "0", "-fflags", "+discardcorrupt", "-probesize", str(PROBE_BYTES), "-analyzeduration", "3000000",
            "-i", "pipe:0"]
    if info.get("audio"):
        cmd += ["-map", "0:v:0", "-map", "0:a:0"]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
    cmd += ["-sn", "-dn", "-map_metadata", "-1"] + out
    cmd += ["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000"]
    if fmt == "ts":
        cmd += ["-f", "mpegts", "pipe:1"]
    else:
        cmd += ["-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "2000000",
                "-f", "mp4", "pipe:1"]
    return cmd


class Pipe:
    """One watch: a byte source in, a browser-ready stream out."""

    def __init__(self, source, fmt, hw):
        self.source = source
        self.fmt = fmt
        self.hw = hw
        self.info = {}
        self.proc = None
        self.feeder = None
        self._it = None
        self._stop = threading.Event()
        self._source_closed = False
        self._got_output = False
        self._sent = []
        self._way = 0
        self._ways = 1
        self._off = threading.Event()
        self._lock = threading.Lock()

    def start(self):
        self._it = iter(self.source)
        head, begun = [], time.monotonic()
        size = 0
        try:
            while size < PROBE_BYTES and time.monotonic() - begun < PROBE_SECONDS and not self._stop.is_set():
                try:
                    data = next(self._it)
                except StopIteration:
                    break
                head.append(data)
                size += len(data)
        except Exception:
            self.close()
            raise
        blob = b"".join(head)
        self.info = probe(blob)
        self._sent = [blob]
        self._ways = attempt_count(self.info, self.hw)
        with self._lock:
            if self._stop.is_set():
                return
            self._launch(0)

    def _launch(self, n):
        self._way = n
        self.proc = subprocess.Popen(command(self.info, self.hw, self.fmt, n), stdin=subprocess.PIPE,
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
            self.feeder.join(5)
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
        for obj in (self.source, self._it):
            closer = getattr(obj, "close", None)
            if closer:
                try:
                    closer()
                except ValueError:
                    return   # the feeder is inside it: it closes the source when it comes back
                except Exception as error:
                    log.debug("watch source close: %s", type(error).__name__)
                with self._lock:
                    self._source_closed = True
                return
