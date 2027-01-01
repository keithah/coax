"""Continuity of one HTTP response, from a local provider to the tuner client."""

import array
import errno
import http.client
import http.server
import itertools
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from time import monotonic, sleep
from unittest import mock

from app import config as settings
from app import hub, server, share
from tests.fixtures.hub.support import (
    EngineCommand,
    channel,
    config,
    fake_stream_url,
    provider,
)
from tests.test_quality_ffmpeg import VERSION

extended = unittest.skipUnless(os.getenv("COAX_TEST_EXTENDED") == "1", "set COAX_TEST_EXTENDED=1 for long outages")


def generate(folder, source):
    # At the middle scan line, 16 luma cells encode a sync bit, source and 14-bit frame number.
    bars = ["drawbox=x=0:y=0:w=20:h=ih:color=white:t=fill"]
    if source == "b":
        bars.append("drawbox=x=20:y=0:w=20:h=ih:color=white:t=fill")
    for bit in range(14):
        bars.append(f"drawbox=x={40 + 20 * bit}:y=0:w=20:h=ih:color=white:t=fill:enable='bitand(n,{1 << bit})'")
    # A 60 ms sync tone, then twelve 30 ms slots starting at 80 ms.
    # The low ten bits identify the second (0..599), the high bit identifies the feed.
    # Bit 11 is always set. The 15 ms end tone rules out words cut to silence.
    code = f"(2048+floor(t)+{1024 if source == 'b' else 0})"
    slot = "(mod(n,48000)-3840)"
    tone = f"if(between({slot},0,17279),if(lt(mod({slot},1440),720),bitand({code},pow(2,floor({slot}/1440))),0),0)"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=320x180:r=25",
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc=exprs='if(lt(mod(n,48000),2880)+{tone},sin(2*PI*880*t),0)':s=48000",
            "-vf",
            ",".join(bars),
            "-t",
            "600",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-threads",
            "2",
            "-g",
            "50",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-output_ts_offset",
            "5000",
            "-f",
            "hls",
            "-hls_time",
            "2",
            "-hls_list_size",
            "0",
            source + ".m3u8",
        ],
        cwd=folder,
        check=True,
        timeout=90,
    )


class FeedServer(http.server.ThreadingHTTPServer):
    # server_close joins these readers before the class removes the segments.
    daemon_threads = False

    def __init__(self, folder, handler=None):
        super().__init__(("127.0.0.1", 0), handler or LocalFeed)
        self.folder = folder
        self.floor = 0
        self.held = False
        self.down = set()
        self.paused = False
        self.start = monotonic()
        self.stopping = threading.Event()

    def shutdown(self):
        self.stopping.set()
        super().shutdown()


class LocalFeed(http.server.BaseHTTPRequestHandler):
    timeout = 5  # Bound a blocked socket write during teardown.

    def log_message(self, *_):
        pass

    def do_GET(self):
        try:
            self.serve()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve(self):
        fixture = self.server
        name = self.path[1:]
        source = name[:1]
        if source not in ("a", "b") or not (
            name in (source + ".ts", source + ".m3u8") or name.endswith(".ts") and name[1:-3].isdigit()
        ):
            self.send_error(404)
            return
        while fixture.paused:
            if fixture.stopping.wait(0.05):
                return
        if source in fixture.down:
            self.send_error(500)
            return
        if fixture.held:
            # Both playlists initially end at segment 14. Only B advances.
            fixture.start = monotonic()
            fixture.held = source == "a"
        end = int((monotonic() - fixture.start) // 2) + 15
        first = max(end - 15, fixture.floor if source == "b" else 0, 3 if fixture.held else 0)
        if name.endswith(".m3u8"):
            body = f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:{first}\n"
            body += "".join(f"#EXTINF:2.0,\n{source}{i}.ts\n" for i in range(first, end))
            data = body.encode()
        elif name == source + ".ts":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            i = first
            while not fixture.stopping.is_set() and source not in fixture.down and i < 300:
                if fixture.paused or i >= 15 + (monotonic() - fixture.start) / 2:
                    fixture.stopping.wait(0.05)
                    continue
                self.wfile.write((fixture.folder / f"{source}{i}.ts").read_bytes())
                i += 1
            return
        else:
            data = (fixture.folder / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Capture:
    def __init__(self, port, number, path):
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=180)
        self.conn.request("GET", f"/stream/uuid-{number}.ts")
        self.socket = self.conn.sock
        self.body = self.conn.getresponse()
        if self.body.status != 200:
            raise AssertionError(self.body.status)
        self.size = self.nulls = self.pictures = 0
        self.path = path
        self.stopping = threading.Event()
        self.error = None
        self.worker = threading.Thread(target=self.read, daemon=True)
        self.worker.start()

    def read(self):
        try:
            self.capture()
        except Exception as exc:
            self.error = exc

    def capture(self):
        pending = b""
        with self.path.open("wb", buffering=0) as out, self.path.with_suffix(".csv").open("w") as times:
            while not self.stopping.is_set():
                try:
                    data = self.body.read1(65536)
                except ConnectionResetError:
                    if self.stopping.is_set():
                        return
                    raise
                if not data:
                    if self.stopping.is_set():
                        return
                    raise EOFError(f"viewer disconnected at {self.size}")
                out.write(data)
                self.size += len(data)
                pending += data
                end = len(pending) // 188 * 188
                for i in range(0, end, 188):
                    p = pending[i : i + 188]
                    if p[0] != 71:
                        raise AssertionError(f"sync lost at {self.size - len(pending) + i}")
                    self.nulls += (p[1] & 31, p[2]) == (31, 255)
                    if p[1] & 64:
                        off = 4 + (p[4] + 1 if p[3] & 32 else 0)
                        self.pictures += p[off : off + 4] == b"\0\0\1\xe0"
                pending = pending[end:]
                print(monotonic(), self.size, self.nulls, self.pictures, sep=",", file=times)

    def close(self):
        if self.stopping.is_set():
            return
        self.stopping.set()
        try:
            if self.worker.is_alive():
                try:
                    self.socket.shutdown(socket.SHUT_RDWR)
                except OSError as exc:
                    # HTTPResponse can close the last socket reference on EOF.
                    if exc.errno not in (errno.ENOTCONN, errno.EBADF):
                        raise
        finally:
            self.worker.join()
            try:
                self.body.close()
            finally:
                self.conn.close()
        if self.error is not None:
            raise self.error


@unittest.skipUnless("version 8.1.3" in VERSION, "requires pinned FFmpeg")
class Tuner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.folder)
        for source in "ab":
            generate(cls.folder, source)

    def listen(self, web):
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        return web.server_port

    def mark(self, stage):
        s = self.session
        record = {
            "stage": stage,
            "time": monotonic(),
            "source": s.cur_key,
            "process": s.proc and s.proc.pid,
            "reserve": self.h._live_reserve(s),
            "pictures": self.client.pictures,
            "recovery": s.recovery.snapshot(),
            "size": self.client.size,
            "nulls": self.client.nulls,
            "silence": s.no_video,
            "screen": bool(s.screen),
            "segment": int((monotonic() - self.feed.start) // 2) + 15,
            "events": [(e["t"], e["kind"]) for e in list(s.events)],
        }
        with (self.work / "manifest.jsonl").open("a") as f:
            print(json.dumps(record), file=f)
        return record

    def wait(self, stage, condition, seconds=120):
        until = monotonic() + seconds
        while not condition():
            if monotonic() >= until or not self.client.worker.is_alive():
                self.fail((self.work, self.mark(stage + " failed")))
            sleep(0.1)
        self.assertTrue(self.client.worker.is_alive())
        self.mark(stage)

    def tune(self, fmt, preset="off", backup=False, *, held=False):
        self.work = Path(tempfile.mkdtemp(prefix=f"continuity-{fmt}-{preset}-", dir=os.getenv("COAX_TEST_OUTPUT")))
        feed = self.feed = FeedServer(self.folder)
        if held:
            feed.held = True
        base = f"http://127.0.0.1:{self.listen(feed)}/"
        self.number = 9400 + (fmt == "ts") + 2 * backup + 4 * (preset != "off")
        refs = [("p1", "a"), ("p2", "b")][: 1 + backup]
        cfg = config([provider(p, 1, fmt=fmt) for p, _ in refs], [channel(self.number, refs)], transcode=preset)
        path = self.work / "config.json"
        path.write_text(json.dumps(cfg))
        self.enterContext(mock.patch.dict(os.environ, COAX_CONFIG=str(path)))
        self.h = hub.Hub(lambda: cfg, stream_url=lambda p, l, key: base + key + (".ts" if fmt == "ts" else ".m3u8"))
        self.addCleanup(self.h.shutdown)
        self.h.port = self.listen(server.make_server(server.App(settings.ConfigStore(str(path)), self.h), "127.0.0.1", 0))
        self.client = Capture(self.h.port, self.number, self.work / "viewer.ts")
        self.addCleanup(self.client.close)
        (self.session,) = self.h._sessions
        self.wait("control", lambda: self.client.pictures >= 160 and (self.h._live_reserve(self.session) or 0) >= 4, 40)

    def repeat(self, fmt):
        self.tune(fmt)
        s = self.session
        for _ in range(2):
            self.feed.down.add("a")
            self.mark("offline")
            self.wait("message", lambda: s.screen and s.no_video >= hub.SCREEN_AFTER)
            n = self.client.pictures
            self.wait("showing", lambda n=n: self.client.pictures >= n + 75)
            self.feed.down.clear()
            self.mark("online")
            self.wait("resuming", lambda: not s.screen and s.no_video < 1)
            n = self.client.pictures
            self.wait("stable", lambda n=n: self.client.pictures >= n + 200 and not s.screen)
        second = Capture(self.h.port, self.number, self.work / "second.ts")
        self.addCleanup(second.close)
        self.wait("shared", lambda: second.pictures >= 40 and len(self.h.status()[0]["clients"]) == 2, 12)
        second.close()
        n = self.client.pictures
        self.wait("alone", lambda: self.client.pictures >= n + 60 and len(self.h.status()[0]["clients"]) == 1, 12)
        self.finish()

    @extended
    def test_repeat_ts(self):
        self.repeat("ts")

    @extended
    def test_repeat_hls(self):
        self.repeat("hls")

    @extended
    def test_recording(self):
        self.tune("ts")
        s = self.session
        s._watch("[tsloop x] recording: Channels DVR is recording this channel")
        self.feed.down.add("a")
        self.mark("offline")
        self.wait("recording stalled", lambda: s.stuck_at and s.no_video > hub.SCREEN_AFTER + 1)
        self.assertTrue(s.recording)
        self.assertIsNone(s.screen)
        self.feed.down.clear()
        self.mark("online")
        n = self.client.pictures
        self.wait("stable", lambda: self.client.pictures >= n + 200)
        self.finish()

    def takeover(self, fmt, preset, *, full_window=False):
        self.tune(fmt, preset, True)
        s = self.session
        process = s.proc
        self.feed.paused = True
        self.mark("pause")
        n = self.client.pictures
        self.wait("covered", lambda: self.client.pictures >= n + 20, 4)
        self.feed.paused = False
        self.assertIs(s.proc, process)
        self.assertEqual(s.transcoded, preset != "off")
        self.assertFalse(s.screen)
        self.assertEqual(s.cur_key, ("p1", "a"))
        self.feed.down.add("a")
        fault = self.mark("offline")
        if not full_window and not os.environ.get("COAX_TEST_OVERLAP"):
            self.feed.floor = fault["segment"]
            self.wait("backup published", lambda: int((monotonic() - self.feed.start) // 2) + 15 > self.feed.floor, 4)
        self.assertEqual(fault["recovery"]["failovers"], 0)
        if preset == "off":
            self.h.switch(self.number, 0, "p2", "b")
        self.wait("backup", lambda: s.cur_key == ("p2", "b"))
        n = self.client.pictures
        earliest = monotonic() + hub.RETURN_SECONDS
        self.wait("stable", lambda: self.client.pictures >= n + 400 and monotonic() >= earliest)
        # Buffered pictures can arrive before sustained output confirms an automatic move.
        if preset != "off":
            self.wait("confirmed", lambda: s.recovery.snapshot()["failovers"] >= 1, 30)
        self.assertEqual(self.h.status()[0]["recovery"]["failovers"], int(preset != "off"))
        self.finish()

    def test_switch_hls(self):
        self.takeover("hls", "off")

    def test_switch_held_window_hls(self):
        self.tune("hls", "off", True, held=True)
        self.wait("drained", lambda: self.client.pictures >= 571, 20)
        self.mark("offline")
        self.feed.down.add("a")
        self.h.switch(self.number, 0, "p2", "b")
        self.wait("backup", lambda: self.session.cur_key == ("p2", "b"))
        n = self.client.pictures
        self.wait("stable", lambda: self.client.pictures >= n + 400)
        self.client.close()
        inspect_capture(self.work)
        shutil.rmtree(self.work)

    def test_switch_ts(self):
        self.takeover("ts", "off")

    @unittest.skipIf(os.getenv("COAX_TEST_OVERLAP"), "test_switch_hls already uses the full window")
    def test_switch_full_window_hls(self):
        self.takeover("hls", "off", full_window=True)

    @unittest.skipIf(os.getenv("COAX_TEST_OVERLAP"), "test_switch_ts already uses the full window")
    def test_switch_full_window_ts(self):
        self.takeover("ts", "off", full_window=True)

    @extended
    def test_auto_hls(self):
        self.takeover("hls", "720p25")

    @extended
    def test_auto_ts(self):
        self.takeover("ts", "720p25")

    def finish(self):
        # These synthetic tuners all produce a sustained stream and fill the reserve.
        # Real sessions without that evidence must still report unknowns.
        self.wait("measured", lambda: None not in self.session.recovery.snapshot().values(), 10)
        totals = self.h.status()[0]["recovery"]
        self.assertEqual(set(totals), set(hub.Recovery.fields))
        self.assertTrue(all(value >= 0 for value in totals.values()), totals)
        # Automatic cross-provider failover retains the home slot for failback.
        expected = 2 if self.session.transcoded and self.session.cur_key[0] == "p2" else 1
        self.assertEqual(sum(line["used"] for line in self.h.line_status()), expected)
        proc = self.session.proc
        self.client.close()
        until = monotonic() + 10
        while self.h._sessions and monotonic() < until:
            sleep(0.1)
        self.assertFalse(self.h._sessions)
        self.assertIsNotNone(proc.poll())
        self.assertFalse(any(line["used"] for line in self.h.line_status()))
        with self.subTest(capture=str(self.work)):
            inspect_capture(self.work)
            shutil.rmtree(self.work)


def unwrapped(ticks):
    wrap = 1 << 33
    prev = None
    for tick in ticks:
        if prev is not None:
            tick = prev + (tick - prev + wrap // 2) % wrap - wrap // 2
            if tick < prev:
                raise AssertionError(f"backwards clock {prev} -> {tick}")
        yield tick
        prev = tick


def check_sequence(kind, run, last_dts):
    for i, ((a, t), (b, u)) in enumerate(itertools.pairwise(run)):
        # At disconnect a reference picture can precede its intervening B frames on the wire.
        # Only the final decoded pairs beyond the last DTS are outside this response's decode window.
        # Up to two references can arrive early. Bound the entire gap to four frame periods.
        if kind == "b" and i >= len(run) - 3 and t >= last_dts and b - a > 1:
            tail = run[i:]
            if tail[-1][0] - a <= 4 and all(
                y > x and end - start == (y - x) * 3600
                for (x, start), (y, end) in itertools.pairwise(tail)
            ):
                return
        if b - a not in (0, 1) or u - t > 7200:
            raise AssertionError(("sequence or clock gap", kind, i, a, b, t, u))
        if i >= 25 and b == run[i - 25][0]:
            raise AssertionError(("frozen sequence", kind, b))


def check_handoff(previous, first):
    if first <= previous:
        raise AssertionError(f"replayed sequence {previous} -> {first}")


def continuous_marker(sound, frames, index, samples):
    # Raw PCM concatenates the two sides of a timestamp gap at a switch.
    # Never decode the tail of a word from the next feed.
    while samples > frames[index]["nb_samples"]:
        count = frames[index]["nb_samples"]
        if sound[index + 1] - sound[index] != count * 90000 / 48000:
            return False
        samples -= count
        index += 1
    return True


def audio_markers(pcm, sound, frames):
    pulses = {}
    pos = resume = 0
    for index, (tick, frame) in enumerate(zip(sound, frames)):
        end = pos + frame["nb_samples"]
        if pos >= resume:
            start = next((i for i in range(pos, end) if abs(pcm[i]) > 4000), None)
            if start is not None and start + 21120 <= len(pcm):
                # Sample the middle of each tone, away from AAC edge noise.
                def loud(offset):
                    return any(abs(v) > 4000 for v in pcm[start + offset - 120 : start + offset + 120])

                if (
                    loud(1200) and loud(2400) and not loud(3360)
                    and continuous_marker(sound, frames, index, start - pos + 21120)
                    and loud(20040) and not any(loud(4920 + bit * 1440) for bit in range(12))
                ):
                    code = sum(loud(4200 + bit * 1440) << bit for bit in range(11))
                    key = ("b" if code & 1024 else "a", code & 1023)
                    pulses.setdefault(key, []).append(tick + (start - pos) * 90000 / 48000)
                    resume = start + 21120
        pos = end
    return pulses, pos


def pulse_offsets(kind, run, pulses):
    offsets = []
    for seq, tick in run[25:-25]:
        if seq % 25 == 0:
            key = (kind, seq // 25)
            matches = pulses.get(key, [])
            if len(matches) != 1:
                raise AssertionError(("missing or duplicate audio marker", key, matches))
            offsets.append(round((matches[0] - tick) * 48000 / 90000))
    return offsets


def check_drift(control, offsets):
    # 25 fps at 48 kHz, plus one AAC access unit.
    if max(abs(v - control) for v in offsets) > 48000 // 25 + 1024:
        raise AssertionError(("pulse drift in samples", control, offsets))


def inspect_capture(folder):
    path = folder / "viewer.ts"

    def read(*args):
        with (folder / "decoder.log").open("ab") as errors:
            return subprocess.check_output(args, stderr=errors, timeout=60)

    probe = json.loads(
        read(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "packet=stream_index,dts:frame=stream_index,pts,nb_samples",
            "-of",
            "json",
            str(path),
        )
    )
    frames = [[], []]
    clocks = [[], []]
    for item in probe["packets_and_frames"]:
        index = item["stream_index"]
        if item["type"] == "packet":
            if "dts" in item:
                clocks[index].append(item["dts"])
        else:
            frames[index].append(item)
    for name, track in zip(("video", "audio"), clocks):
        if not track:
            raise AssertionError(f"missing {name} decode timestamps")
        try:
            track[:] = unwrapped(track)
        except AssertionError as exc:
            raise AssertionError(f"{name} DTS {exc}") from exc
    video, sound = [list(unwrapped(f["pts"] for f in track)) for track in frames]
    bars = read(
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(path),
        "-vf",
        "scale=16:1:flags=neighbor,format=gray",
        "-fps_mode",
        "passthrough",
        "-f",
        "rawvideo",
        "-",
    )
    pcm = array.array("h", read("ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-f", "s16le", "-"))
    pulses, pos = audio_markers(pcm, sound, frames[1])
    if len(pcm) != pos or len(bars) != len(video) * 16:
        raise AssertionError(("decode length", pos, len(pcm), len(video), len(bars)))
    runs = []
    for i, tick in enumerate(video):
        cells = bars[i * 16 : i * 16 + 16]
        kind = "screen" if cells[0] < 128 else "b" if cells[1] > 128 else "a"
        seq = sum((value > 128) << k for k, value in enumerate(cells[2:]))
        if not runs or kind != runs[-1][0]:
            runs.append((kind, []))
        runs[-1][1].append((seq, tick))
    manifest = [json.loads(row) for row in (folder / "manifest.jsonl").read_text().splitlines()]
    stages = [row["stage"] for row in manifest]
    recording = "recording stalled" in stages
    expected = ["a", "b"] if "backup" in stages else ["a"] if recording else ["a", "screen", "a", "screen", "a"]
    if [kind for kind, run in runs] != expected:
        raise AssertionError(("source order", [(k, len(r)) for k, r in runs]))
    if recording:
        # The recorded channel has no visible boundary. Split using provider time.
        run = runs[0][1]
        boundary = max(range(1, len(run)), key=lambda i: run[i][0] - run[i - 1][0])
        runs = [("a", run[:boundary]), ("a", run[boundary:])]
    faults = iter(row for row in manifest if row["stage"] == "offline")
    restores = iter(row for row in manifest if row["stage"] in ("online", "backup"))
    previous = control = None
    for kind, run in runs:
        if len(run) < 50:
            raise AssertionError(("short run", kind, len(run)))
        if kind == "screen":
            continue
        first, last = run[0][0], run[-1][0]
        if previous is not None:
            fault, restore = next(faults), next(restores)
            check_handoff(previous, first)
            # A published segment spans 50 frames. A reconnect may consume the current segment.
            if "backup" in stages and fault["pictures"] > len(runs[0][1]) + 1:
                raise AssertionError("primary ended before injected failure")
            if previous > (fault["segment"] + 1) * 50 or first > (restore["segment"] + 1) * 50:
                raise AssertionError(("gap outside outage", previous, first, fault, restore))
        previous = last
        check_sequence(kind, run, clocks[0][-1])
        offsets = pulse_offsets(kind, run, pulses)
        if len(offsets) < 2:
            raise AssertionError(("missing pulse anchors", kind, len(run)))
        if control is None:
            control = offsets[0]
        with (folder / "offsets.jsonl").open("a") as f:
            print(json.dumps({"source": kind, "first": first, "last": last, "samples": offsets}), file=f)
        check_drift(control, offsets)


class PacketLog:
    """The fake producer writes a fresh packet counter after each restart."""

    def __init__(self, channel_id):
        self.channel_id = channel_id
        self.producer = self.number = None
        self.pending = b""

    def accept(self, data):
        data = self.pending + data
        end = len(data) // 188 * 188
        for i in range(0, end, 188):
            packet = data[i : i + 188]
            if packet[:4] == b"G\x1f\xff\x10":
                continue
            number = int.from_bytes(packet[1:5], "big")
            source, producer = packet[5:7]
            if packet[0] != 71 or source != self.channel_id:
                raise AssertionError("foreign packet")
            if self.producer is not None:
                if producer < self.producer:
                    raise AssertionError("retired producer")
                if producer == self.producer and number != self.number + 1:
                    raise AssertionError("repeated or missing packet")
            self.producer, self.number = producer, number
        self.pending = data[end:]


class Fast(unittest.TestCase):
    def test_audio_marker_splice(self):
        # A/3 with two set bits. The same samples across a gap are not a word.
        word = [6000] * 2880 + [0] * 960 + ([6000] * 720 + [0] * 720) * 2 + [0] * (48000 - 6720)
        # A cut to silence can erase every high bit without a timestamp gap.
        truncated = word.copy()
        word[19680:20400] = [6000] * 720
        frames = [{"nb_samples": 960}] * 100
        sound = [i * 1800 for i in range(100)]
        run = [(seq, seq * 3600) for seq in range(50, 101)]
        pulses, _ = audio_markers(word + truncated, sound, frames)
        self.assertEqual(pulses, {("a", 3): [0]})
        pulses, _ = audio_markers(word * 2, sound, frames)
        with self.assertRaisesRegex(AssertionError, "duplicate audio marker"):
            pulse_offsets("a", run, pulses)
        for i in range(55, 100):
            sound[i] += 36000
        pulses, _ = audio_markers(word * 2, sound, frames)
        self.assertEqual(pulses, {("a", 3): [0]})
        with self.assertRaisesRegex(AssertionError, "missing"):
            pulse_offsets("b", run, pulses)
        # A splice with continuous timestamps can still overwrite a quiet half-slot.
        word[4920] = 6000
        pulses, _ = audio_markers(word, sound[:50], frames[:50])
        with self.assertRaisesRegex(AssertionError, "missing"):
            pulse_offsets("a", run, pulses)

    def test_audio_takeover_drift(self):
        run = [(seq, seq * 3600) for seq in range(125)]
        for shift in (-48000, -2945, -2944, 2944, 2945, 48000):
            with self.subTest(shift=shift):
                pulses = {("b", second): [second * 90000 + shift * 90000 / 48000] for second in range(5)}
                offsets = pulse_offsets("b", run, pulses)
                self.assertEqual(offsets, [shift] * 3)
                if abs(shift) <= 2944:
                    check_drift(0, offsets)
                else:
                    with self.assertRaisesRegex(AssertionError, "pulse drift"):
                        check_drift(0, offsets)

    def test_takeover_regressions(self):
        with self.assertRaisesRegex(AssertionError, "backwards clock"):
            list(unwrapped([2951520, 2950080]))
        for previous, first in ((676, 50), (399, 350), (399, 399)):
            with self.subTest(previous=previous, first=first), self.assertRaisesRegex(AssertionError, "replayed sequence"):
                check_handoff(previous, first)

    def test_truncated_backup(self):
        check_sequence("b", [(10, 0), (12, 7200), (14, 14400)], 0)
        check_sequence("b", [(10, 3600), (12, 10800)], 0)

    def test_sequence_gaps(self):
        for kind, run, dts in (
            ("a", [(10, 0), (12, 7200)], 0),
            ("b", [(10, 0), (12, 7200), (14, 14400)], 3600),
            ("b", [(10, 0), (12, 7200), (13, 10800), (14, 14400)], 0),
            ("b", [(10, 0), (12, 7200), (14, 14401)], 0),
            ("b", [(10, 0), (12, 7200), (13, 14400)], 0),
            ("b", [(10, 0), (12, 7200), (15, 18000)], 0),
        ):
            with self.subTest(kind=kind, run=run, dts=dts), self.assertRaisesRegex(AssertionError, "sequence or clock gap"):
                check_sequence(kind, run, dts)

    def viewer(self, read):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.object(http.client, "HTTPConnection") as connection:
            body = connection.return_value.getresponse.return_value
            body.status = 200
            body.read1.side_effect = read
            viewer = Capture(1, 1, folder / "viewer.ts")
        self.addCleanup(viewer.close)
        return viewer

    def test_capture_shutdown_reset(self):
        reading = threading.Event()
        shutdown = threading.Event()

        def reset(size):
            reading.set()
            if not shutdown.wait(3):
                raise TimeoutError
            raise ConnectionResetError

        viewer = self.viewer(reset)
        viewer.socket.shutdown.side_effect = lambda how: shutdown.set()
        self.assertTrue(reading.wait(3))
        viewer.close()
        viewer.close()
        self.assertFalse(viewer.worker.is_alive())
        viewer.socket.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        viewer.body.close.assert_called_once()
        viewer.conn.close.assert_called_once()

    def test_capture_shutdown_eof(self):
        for code in (None, errno.ENOTCONN, errno.EBADF, errno.EIO):
            with self.subTest(code=code):
                reading = threading.Event()
                shutdown = threading.Event()

                def eof(size):
                    reading.set()
                    if not shutdown.wait(3):
                        raise TimeoutError
                    return b""

                def stop(how):
                    shutdown.set()
                    if code is not None:
                        raise OSError(code, os.strerror(code))

                viewer = self.viewer(eof)
                viewer.socket.shutdown.side_effect = stop
                self.assertTrue(reading.wait(3))
                if code == errno.EIO:
                    with self.assertRaises(OSError) as caught:
                        viewer.close()
                    self.assertEqual(caught.exception.errno, code)
                else:
                    viewer.close()
                self.assertIsNone(viewer.error)
                self.assertFalse(viewer.worker.is_alive())
                viewer.socket.shutdown.assert_called_once_with(socket.SHUT_RDWR)
                viewer.body.close.assert_called_once()
                viewer.conn.close.assert_called_once()

    def test_capture_reader_errors(self):
        for read, error in (([b""], EOFError), (ConnectionResetError(), ConnectionResetError),
                            ([bytes(188)], AssertionError)):
            with self.subTest(error=error):
                viewer = self.viewer(read)
                viewer.worker.join(3)
                self.assertFalse(viewer.worker.is_alive())
                with self.assertRaises(error):
                    viewer.close()
                viewer.close()
                viewer.body.close.assert_called_once()
                viewer.conn.close.assert_called_once()

    def test_feed_shutdown(self):
        paused = threading.Event()
        readers = []

        class Reader(LocalFeed):
            def serve(self):
                readers.append(threading.current_thread())
                if self.server.paused:
                    paused.set()
                super().serve()

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for i in range(16):
            (folder / f"b{i}.ts").write_bytes(b"x")
        stream = self.enterContext(socket.socket())
        playlist = self.enterContext(socket.socket())
        with FeedServer(folder, Reader) as feed:
            listener = threading.Thread(target=feed.serve_forever, args=(0.02,))
            listener.start()
            try:
                stream.settimeout(3)
                stream.connect(feed.server_address)
                stream.sendall(b"GET /b.ts HTTP/1.0\r\n\r\n")
                response = http.client.HTTPResponse(stream)
                response.begin()
                self.assertEqual(response.read(15), b"x" * 15)
                feed.paused = True
                playlist.connect(feed.server_address)
                playlist.sendall(b"GET /a.m3u8 HTTP/1.0\r\n\r\n")
                self.assertTrue(paused.wait(3))
            finally:
                feed.shutdown()
                listener.join()
        self.assertEqual(len(readers), 2)
        self.assertFalse(any(reader.is_alive() for reader in readers))
        response.close()

    def test_clocks(self):
        end = 1 << 33
        # I P B in decode order. Only decoded presentation times should be sorted.
        packets = [(end - 2, end - 1), (end - 1, 1), (0, 0)]
        self.assertEqual(list(unwrapped(d for d, p in packets)), [end - 2, end - 1, end])
        self.assertEqual(list(unwrapped(packets[i][1] for i in (0, 2, 1))), [end - 1, end, end + 1])
        with self.assertRaisesRegex(AssertionError, "backwards"):
            list(unwrapped([end - 1, 1, 0]))

    def test_screen_boundaries(self):
        # Keep the stalled engine's report fresh, then move beyond its validity.
        stalled = mock.Mock(
            recording=False,
            screen_failed=False,
            no_video=hub.SCREEN_AFTER,
            stuck_at=100,
            stuck_on=("p1", "a"),
            cur_key=("p1", "a"),
            had_video=True,
            hls_last_seen=None,
            auto_switching=False,
        )
        with mock.patch.object(hub, "time") as clock:
            clock.monotonic.return_value = 100 + stalled.no_video
            self.assertTrue(hub.Session._screen_due(stalled))
            stalled.hls_last_seen = 100
            self.assertFalse(hub.Session._screen_due(stalled))
            stalled.hls_last_seen, stalled.recording = None, True
            self.assertFalse(hub.Session._screen_due(stalled))
            stalled.recording = False
            clock.monotonic.return_value += hub.SCREEN_STUCK + 1
            self.assertFalse(hub.Session._screen_due(stalled))

    def test_injections(self):
        def packet(n, producer=1, source=1):
            return bytes([71, 0, 0, 0, n, source, producer]) + bytes(181)

        log = PacketLog(1)
        data = packet(1) + packet(2) + packet(0, 2)
        for i in range(0, len(data), 13):
            log.accept(data[i : i + 13])
        for bad in (packet(0, 2), packet(2, 2), packet(3), packet(1, 2, 3)):
            with self.assertRaises(AssertionError):
                log.accept(bad)

    def test_shared_readers(self):
        cmd = EngineCommand("--rate", str(188 * 4000), "--odd-writes")
        counts = {1: 0, 2: 0}

        def marked(fmt, url, ua, number):
            number = int(number)
            counts[number] += 1
            return cmd(fmt, url, ua, number) + ["--marker", str(number * 256 + counts[number])]

        cfg = config([provider("p1", 2)], [channel(i, [("p1", str(i))]) for i in counts])
        h = hub.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=marked)
        self.addCleanup(h.shutdown)
        self.enterContext(mock.patch.object(share, "MAX_BYTES", 188 * 2400))

        def viewer(n):
            v, _ = h.view(f"uuid-{n}", "ip", "ua")
            self.addCleanup(v.close)
            return v

        readers = [viewer(1), viewer(2)]
        logs = [PacketLog(n) for n in counts]
        streams = [reader.iter_bytes() for reader in readers]
        for log, stream in zip(logs, streams):
            log.accept(next(stream))
        slow = viewer(1)
        self.assertIs(slow.session, readers[0].session)
        next(slow.iter_bytes())
        for reader in readers:
            reader.session.proc.kill()
        until = monotonic() + 15
        while not slow.dropped or any(log.producer != 2 or log.number < 4000 for log in logs):
            self.assertLess(monotonic(), until)
            for log, stream in zip(logs, streams):
                log.accept(next(stream))
        slow.close()
        for reader, log, stream in zip(readers, logs, streams):
            self.assertFalse(reader.dropped or reader.session.closed)
            self.assertFalse(h._is_bad(*reader.session.cur_key))
            log.accept(next(stream))
