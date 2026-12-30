"""A quality limit through the real engines and ffmpeg, offline: an engine is replaced by a limited one, which then changes its
encoder in place for a new limit and for a slow viewer. Needs the ffmpeg coax ships (8.1.3): 9 runs the engines' audio graph far too slowly."""
import functools
import glob
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest

from app import config as configmod
from app import hub as hubmod
from app import server
from tests.fixtures.hub.support import channel, config, provider
from tests.test_admarks import packet, section, splice_insert
from tests.test_engine_adapt import ENGINE_DIR

FFMPEG = shutil.which("ffmpeg")
VERSION = subprocess.run([FFMPEG, "-version"], capture_output=True, text=True).stdout if FFMPEG else ""
CLOCK = 5000        # where the provider's timestamps are: far from an encoder's own, which count from 0
SECONDS = 60


class Feed(http.server.SimpleHTTPRequestHandler):
    """The folder over HTTP: a live playlist, or live.ts in real time after a burst of 15 s."""
    begun = 0.0

    def log_message(self, *_args):
        pass

    def do_GET(self):
        path = os.path.join(self.directory, self.path.lstrip("/"))
        live = time.monotonic() - Feed.begun + 15
        if path.endswith(".m3u8"):
            with open(path) as f:
                head, *segments = re.split(r"(?=#EXTINF)", f.read())
            segments = segments[:int(live // 2)]
            first = max(len(segments) - 10, 0)
            body = (head.replace("SEQUENCE:0", "SEQUENCE:%d" % first) + "".join(segments[first:])).replace("#EXT-X-ENDLIST\n", "").encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path.endswith("live.ts"):
            rate = os.path.getsize(path) / SECONDS
            at = int(max(live - 15, 0) * rate) // 188 * 188
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            with open(path, "rb") as f:
                f.seek(at)
                while data := f.read(188 * 100):
                    time.sleep(max(at / rate - (time.monotonic() - Feed.begun + 15), 0))
                    at += len(data)
                    try:
                        self.wfile.write(data)
                    except OSError:
                        return
        else:
            super().do_GET()


class Output:
    """What an engine writes: the times of picture and sound as they come, and the codecs of its program tables."""

    def __init__(self, proc):
        self.proc, self.times, self.sound, self.types, self.log = proc, [], [], set(), []
        self.ads = 0            # pictures marked as an ad's, see admarks.py
        self.kbps = None        # what the viewer's connection carries
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()
        self.log_reader = threading.Thread(target=lambda: self.log.extend(x.decode() for x in proc.stderr), daemon=True)
        self.log_reader.start()

    def read(self):
        while p := self.proc.stdout.read(188):
            if self.kbps:
                time.sleep(188 * 0.008 / self.kbps)
            body = p[4 + (p[4] + 1 if p[3] & 32 else 0):]
            if not p[1] & 64:
                continue
            self.ads += b'{"ad":' in body
            if body[:3] == b"\0\0\1" and 192 <= body[3] <= 239 and body[7] & 128:
                q = body[9:14]
                (self.times if body[3] > 223 else self.sound).append(((q[0] >> 1 & 7) << 30 | q[1] << 22 | q[2] >> 1 << 15 | q[3] << 7 | q[4] >> 1) / 90000)
            elif body[:2] == b"\0\2":       # the program map: each stream's type
                at, end = 13 + ((body[11] & 15) << 8 | body[12]), 4 + ((body[2] & 15) << 8 | body[3]) - 4
                while at < end:
                    self.types.add(body[at])
                    at += 5 + ((body[at + 3] & 15) << 8 | body[at + 4])

    def wait(self, what, seconds=30):
        end = time.monotonic() + seconds
        while not what():
            if time.monotonic() > end or self.proc.poll() is not None:
                raise AssertionError("nothing after %d pictures\n%s" % (len(self.times), "".join(self.log[-12:])))
            time.sleep(0.05)


@unittest.skipUnless("version 8.1.3" in VERSION, "needs ffmpeg 8.1.3 first in PATH: the jellyfin-ffmpeg release the Dockerfile pins, "
                     "from github.com/jellyfin/jellyfin-ffmpeg/releases")
class LimitInTheEnginesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.dir, ignore_errors=True)
        for name in ("ts", "fmp4", "ad"):
            os.mkdir(os.path.join(cls.dir, name))
        made = ["-c:v", "libx264", "-preset", "ultrafast", "-b:v", "1500k", "-g", "60", "-c:a", "aac", "-ac", "2", "-ar", "48000",
                "-output_ts_offset", str(CLOCK), "-t", str(SECONDS)]
        source = [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30", "-f", "lavfi", "-i", "sine=r=48000"]
        hls = ["-f", "hls", "-hls_time", "2", "-hls_list_size", "0"]
        subprocess.run(source + made + ["-f", "mpegts", "live.ts"] + made + hls + ["ts/live.m3u8"] + made + hls +
                       ["-hls_segment_type", "fmp4", "-hls_segment_options", "frag_duration=200000", "fmp4/live.m3u8"], cwd=cls.dir, check=True)
        init, first = (os.path.join(cls.dir, "fmp4", name) for name in ("init.mp4", "live0.m4s"))
        with open(init, "rb") as f:
            head, *rest = re.split(rb"(?=.{4}moof)", f.read(), maxsplit=1, flags=re.S)
        with open(first, "rb") as f:        # with short fragments, ffmpeg puts the first segment's into init.mp4
            rest.append(f.read())
        for path, data in ((init, head), (first, b"".join(rest))):
            with open(path, "wb") as f:
                f.write(data)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Feed, directory=cls.dir))
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d/" % server.server_address[1]
        cls.config = os.path.join(cls.dir, "config.json")
        with open(cls.config, "w") as f:
            json.dump({"transcode": "off", "transcode_dolby": True}, f)

    def engine(self, name, url, **env):
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("COAX_")}, "COAX_CONFIG": self.config, **env}
        proc = subprocess.Popen([sys.executable, str(ENGINE_DIR / (name + ".py")), url, "test"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        out = Output(proc)

        def stop():
            # Output owns both pipes. communicate() would race its readers during shutdown.
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdin.close()
            for thread, pipe in ((out.reader, proc.stdout), (out.log_reader, proc.stderr)):
                thread.join(10)
                self.assertFalse(thread.is_alive(), "engine pipe reader did not stop")
                pipe.close()

        self.addCleanup(stop)
        return out

    def play(self, name, path, limit=None):
        Feed.begun = time.monotonic()
        self.addCleanup(lambda: [os.remove(f) for f in glob.glob("/tmp/%s-*.json" % name) if self.mine(f)])
        first = {"COAX_TRANSCODE": "1080p60", "COAX_LIMIT": limit} if limit else {}
        old = self.engine(name, self.base + path, **first)
        old.wait(lambda: len(old.times) > 90)
        self.assertEqual(old.times[0] > CLOCK, not limit)       # passed through: the provider's own clock
        old.proc.terminate()
        old.proc.wait(10)
        new = self.engine(name, self.base + path, COAX_RESTART="1", COAX_TRANSCODE="1080p60", COAX_LIMIT="0:1000")
        new.wait(lambda: len(new.times) > 60)
        self.assertTrue(-0.1 < min(new.times[:9]) - max(old.times) < 5, (max(old.times), new.times[:3]))   # the same clock goes on
        self.assertEqual(new.types & {0x0F, 0x81}, {0x0F})      # AAC, by this limit: Dolby is set, but it was never sent
        new.proc.stdin.write(b"0:4000\n0:500\n")
        new.proc.stdin.flush()
        new.wait(lambda: any("quality limit changed" in x for x in new.log))
        seen = len(new.times)
        new.wait(lambda: len(new.times) > seen + 150)
        said = [re.sub(r".*quality(:| limit changed; now) ", "", x).strip() for x in new.log if "quality" in x]
        self.assertEqual(list(dict.fromkeys(said)), ["480p30, 1.0 Mbps", "360p30, 0.5 Mbps"])      # the newest limit only
        self.assertEqual(sum("limit changed" in x for x in new.log), 1)
        shown = sorted(new.times)
        self.assertLess(max(b - a for a, b in zip(shown, shown[1:])), 0.2)
        self.assertLess(max(max(new.times[:k + 1]) - t for k, t in enumerate(new.times)), 0.3)     # pictures out of order only as encoded

    def test_a_slow_viewer(self):
        Feed.begun = time.monotonic()
        self.addCleanup(lambda: [os.remove(f) for f in glob.glob("/tmp/hlsloop-*.json") if self.mine(f)])
        out = self.engine("hlsloop", self.base + "ts/live.m3u8", COAX_TRANSCODE="1080p60", COAX_LIMIT="0:1000")
        out.wait(lambda: len(out.times) > 60)
        out.kbps = 400
        out.wait(lambda: any("connection is slow; now 360p30, 0.8 Mbps" in x for x in out.log))
        out.kbps, seen = None, len(out.times)
        out.wait(lambda: len(out.times) > seen + 150)
        shown = sorted(out.times)
        self.assertLess(max(b - a for a, b in zip(shown, shown[1:])), 0.2)

    def mine(self, path):
        with open(path) as f:
            return self.base in f.read()

    def test_hls(self):
        self.play("hlsloop", "ts/live.m3u8")

    def test_fmp4(self):
        """Limited from the start: the hub ends a passthrough one, whose format it cannot know."""
        self.play("hlsloop", "fmp4/live.m3u8", "0:1000")

    def cut(self, path, between=lambda: None):
        """A passthrough engine stopped inside a segment, then another: the seconds of picture and of sound missing between."""
        Feed.begun = time.monotonic()
        state = lambda: [f for f in glob.glob("/tmp/hlsloop-*.json") if self.mine(f)]
        self.addCleanup(lambda: [os.remove(f) for f in state()])

        def part():
            for filename in state():
                with open(filename) as stream:
                    return json.load(stream)["part"]

        size = os.path.getsize(glob.glob(os.path.join(self.dir, os.path.dirname(path), "live5.*"))[0])
        old = self.engine("hlsloop", self.base + path)
        old.wait(lambda: len(old.times) > 60 and (current := part()) and 0.4 < current[1] / size < 0.7)
        old.proc.terminate()
        old.proc.wait(10)
        self.assertTrue(0.3 < part()[1] / size < 0.9)
        time.sleep(0.3)
        between()
        new = self.engine("hlsloop", self.base + path, COAX_RESTART="1")
        new.wait(lambda: len(new.times) > 90 and len(new.sound) > 9)
        self.new = new
        for a, b in ((old.times, new.times), (old.sound, new.sound)):
            self.assertEqual(a + b, sorted(a + b))         # no time ever steps back
        return new.times[0] - old.times[-1], new.sound[0] - old.sound[-1]

    def test_passthrough_cut_inside_a_segment_of_an_ad(self):
        """The tag that opened the break has left the playlist when the second engine starts."""
        plain, ad = (os.path.join(self.dir, "ts", name) for name in ("live.m3u8", "ad.m3u8"))
        with open(plain) as f, open(ad, "w") as out:
            out.write(f.read().replace("#EXTINF", "#EXT-X-CUE-OUT:300\n#EXTINF", 1))
        picture, sound = self.cut("ts/ad.m3u8", lambda: shutil.copy(plain, ad))
        self.assertLess(sound, 0.5)
        self.assertLess(picture, 2.2)
        self.assertGreater(self.new.ads, 1)

    def test_an_ad_that_the_cue_track_of_an_mpegts_stream_announces(self):
        """A cue track is added to the feed; the engine reads it in pieces of any size, and what it writes still decodes."""
        out, sent = bytearray(), 0
        with open(os.path.join(self.dir, "live.ts"), "rb") as f:
            while q := f.read(188):
                if (q[1] & 31) << 8 | q[2] == 0x1000:       # the program map, where ffmpeg puts it
                    table = bytearray(q[5:4 + 3 + ((q[6] & 15) << 8 | q[7]) - 3]) + bytes([0x86, 0xE1, 0x41, 0xF0, 0])
                    table[2] = len(table) + 1
                    table = section(bytes(table))
                    q = q[:4] + b"\0" + table + b"\xff" * (183 - len(table))
                    q += packet(0x141, b"\0" + splice_insert(CLOCK + 1.4 + 4, 300), count=sent & 15)
                    sent += 1
                out += q
        with open(os.path.join(self.dir, "ad", "live.ts"), "wb") as f:
            f.write(out)
        Feed.begun = time.monotonic()
        self.addCleanup(lambda: [os.remove(f) for f in glob.glob("/tmp/tsloop-*.json") if self.mine(f)])
        played = self.engine("tsloop", self.base + "ad/live.ts")
        played.wait(lambda: played.ads > 2 and len(played.times) > 300)
        self.assertEqual(played.times, sorted(played.times))
        self.assertLess(max(b - a for a, b in zip(played.times, played.times[1:])), 0.1)
        self.assertFalse([x for x in played.log if "could not mark" in x])

    def test_passthrough_cut_inside_a_segment_fmp4(self):
        self.assertLess(max(self.cut("fmp4/live.m3u8")), 2.5)       # from the next segment, of 2 s; sound comes in lumps of 0.3 s

    def test_passthrough_cut_inside_a_segment(self):
        # A separate test so cleanup stops the fMP4 engine and removes its state before cut() looks for ours.
        with open(os.path.join(self.dir, "ts", "live0.ts"), "rb") as f, open(os.path.join(self.dir, "ts", "tables.ts"), "wb") as out:
            out.write(f.read(188 * 3))
        with open(os.path.join(self.dir, "ts", "live.m3u8")) as f, open(os.path.join(self.dir, "ts", "map.m3u8"), "w") as out:
            out.write(f.read().replace("#EXTINF", '#EXT-X-MAP:URI="tables.ts"\n#EXTINF', 1))
        picture, sound = self.cut("ts/map.m3u8")        # MPEG-TS goes on where it was, EXT-X-MAP or not
        self.assertLess(sound, 0.5)
        self.assertLess(picture, 2.2)                   # copied from the next keyframe on

    def test_a_limit_set_while_a_shared_stream_plays(self):
        """The whole way: hub, server and both engines. The player's sound and picture go on, on one clock."""
        os.environ["COAX_CONFIG"], before = self.config, os.environ.get("COAX_CONFIG")
        self.addCleanup(lambda: os.environ.update(COAX_CONFIG=before) if before else os.environ.pop("COAX_CONFIG"))
        cfg = config([provider("p1", 1)], [channel(9101, [("p1", "a")])], transcode="off")      # its state files are no other test's
        hub = hubmod.Hub(lambda: cfg, stream_url=lambda *_a: self.base + "ts/live.m3u8")
        self.addCleanup(hub.shutdown)
        web = server.make_server(server.App(configmod.ConfigStore(os.path.join(self.dir, "shared.json")), hub), "127.0.0.1", 0)
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        hub.port = web.server_address[1]
        Feed.begun = time.monotonic()
        viewer, _full = hub.view("uuid-9101", "ip", "ua")
        viewer.limit_by(("home", ()), lambda *_a: None)
        read, write = os.pipe()

        def play():
            with open(write, "wb", 0) as out:
                for chunk in viewer.iter_bytes():
                    out.write(chunk)
        threading.Thread(target=play, daemon=True).start()
        proc = types.SimpleNamespace(stdout=open(read, "rb"), stderr=[], poll=lambda: None)
        out = Output(proc)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(out.reader.join, 10)
        self.addCleanup(viewer.close)
        out.wait(lambda: len(out.times) > 90 and viewer.session.input_fmt)
        shared, had = viewer.session.proc, len(out.times)
        hub.relimit(lambda *_a: (0, 1000))
        out.wait(lambda: viewer.engine and viewer.engine.quality and len(out.times) > had + 150)
        self.assertFalse(viewer.dropped)
        self.assertIs(viewer.session.proc, shared)
        self.assertEqual(out.sound, sorted(out.sound))
        shown = sorted(out.times)
        self.assertLess(max(b - a for a, b in zip(shown, shown[1:])), 0.4)
        self.assertLess(max(max(out.times[:k + 1]) - t for k, t in enumerate(out.times)), 0.3)     # out of order only as encoded

    def test_mpegts(self):
        self.play("tsloop", "live.ts")


if __name__ == "__main__":
    unittest.main()
