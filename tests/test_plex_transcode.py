"""The Plex facade's converter: decisions, the ffmpeg command for each case, start.m3u8 and start.mpd with a fake
ffmpeg that writes segment files, segments, ping, stop, the idle kill, one ffmpeg per session and the token and
grant checks of every new route."""

import http.client
import json
import os
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from types import SimpleNamespace
from unittest import mock

from app import vodproxy
from app.plexserver import playback
from app.plexserver import server as plexserver
from app.plexserver import transcode
from tests.fake_plex_library import FakePlexLibrary
from tests.test_plex_server import PROBE, FakePlays, Sidecar, free_port, write_identity

FAKE_FFMPEG = r'''#!%s
import json, os, sys, time
args = sys.argv[1:]
with open(os.environ.get("FAKE_FFMPEG_LOG", "/dev/null"), "a") as log:
    log.write(json.dumps({"pid": os.getpid(), "args": args}) + "\n")
out = args[-1]
folder = os.path.dirname(out)
fmt = args[args.index("-f", args.index("-i")) + 1] if "-f" in args[args.index("-i"):] else "hls"
if fmt == "hls":
    for n in range(2):
        open(os.path.join(folder, "%%05d.ts" %% n), "wb").write(b"TS%%d" %% n)
    open(out, "w").write("#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\n00000.ts\n#EXTINF:4.0,\n00001.ts\n")
else:
    for rep in ("0", "1"):
        open(os.path.join(folder, "init-%%s.m4s" %% rep), "wb").write(b"INIT" + rep.encode())
        for n in (1, 2):
            open(os.path.join(folder, "chunk-%%s-%%05d.m4s" %% (rep, n)), "wb").write(b"SEG%%s%%d" %% (rep.encode(), n))
    open(out, "w").write('<MPD><Period><AdaptationSet><Representation id="0"><SegmentTemplate '
                         'initialization="init-$RepresentationID$.m4s" media="chunk-$RepresentationID$-$Number%%05d$.m4s"'
                         '/></Representation></AdaptationSet></Period></MPD>')
time.sleep(60)
''' % sys.executable

PATH = urllib.parse.quote("/library/metadata/303", safe="")
MOVIE = urllib.parse.quote("/library/metadata/101", safe="")


def facts():
    return playback.facts_from_probe(PROBE, {"provider_id": "p1", "kind": "e", "item_id": "77", "ext": "mp4"})


def h264_facts():
    data = json.loads(json.dumps(PROBE))
    data["streams"][0].update(codec_name="h264", profile="High", width=1920, height=1080, pix_fmt="yuv420p")
    data["format"]["bit_rate"] = "6000000"
    return playback.facts_from_probe(data, {"provider_id": "p1", "kind": "e", "item_id": "77", "ext": "mkv"})


class AudioTrackPlanTest(unittest.TestCase):
    def test_the_track_is_found_by_its_place_in_the_file(self):
        facts = {"streams": [{"streamType": 1, "index": 0, "codec": "h264", "height": 1080},
                             {"streamType": 2, "index": 1, "id": 11, "codec": "eac3", "channels": 6},
                             {"streamType": 2, "index": 2, "id": 12, "codec": "eac3", "channels": 6}]}
        plan = transcode.plan(facts, {"audioIndex": 2}, {})
        self.assertEqual(plan["audio_index"], 2)
        self.assertEqual(transcode.plan(facts, {}, {})["audio_index"], 1)


class BrowserTest(unittest.TestCase):
    MKV = {"container": "mkv", "videoCodec": "h264", "audioCodec": "flac"}

    def test_every_browser_converts_mkv_and_apps_play_it(self):
        mac_vivaldi = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
        for fields in ({"X-Plex-Product": "Plex Web", "X-Plex-Platform": "Vivaldi"},
                       {"X-Plex-Platform": "Vivaldi"}, {"X-Plex-Product": "Plex Web"},
                       {"User-Agent": mac_vivaldi}, {"X-Plex-Platform": "Google Chrome"}):
            self.assertFalse(transcode.can_direct_play({}, fields, self.MKV), fields)
        for fields in ({"X-Plex-Product": "Plex for Apple TV", "X-Plex-Platform": "tvOS", "User-Agent": "Plex/8.4 tvOS"},
                       {"X-Plex-Product": "Plex HTPC", "User-Agent": mac_vivaldi},
                       {"X-Plex-Product": "Plex for Mac", "User-Agent": mac_vivaldi + " Electron/30"}):
            self.assertTrue(transcode.can_direct_play({}, fields, self.MKV), fields)
        self.assertTrue(transcode.can_direct_play({}, {"X-Plex-Product": "Plex Web"},
                                                  {"container": "mp4", "videoCodec": "h264", "audioCodec": "aac"}))


class PlanTest(unittest.TestCase):
    def test_copy_h264_and_convert_dts_to_aac(self):
        the_plan = transcode.plan(h264_facts(), {"audioStreamID": str(h264_facts()["streams"][1]["id"])}, {})
        self.assertEqual((the_plan["video"], the_plan["audio"]), ("copy", "aac"))
        cmd = transcode.build_command("ffmpeg", "http://127.0.0.1:7780/vod/p1/e/77.mkv", "192.168.1.9", "/t",
                                      the_plan, "hls", 0, "copy", False)
        self.assertIn("-c:v", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a") + 1:cmd.index("-c:a") + 5], ["aac", "-b:a", "192k", "-ac"])
        self.assertEqual(cmd[cmd.index("-map") + 1], "0:0")
        self.assertEqual(cmd[cmd.index("-map", cmd.index("-map") + 1) + 1], "0:1")   # the asked track (DTS)
        self.assertIn("X-Coax-Viewer: 192.168.1.9\r\n", cmd)
        self.assertEqual(cmd[cmd.index("-i") + 1], "http://127.0.0.1:7780/vod/p1/e/77.mkv")
        self.assertEqual(cmd[-1], "/t/index.m3u8")
        self.assertEqual(transcode.describe(the_plan, "copy"), "copy video, AAC audio")

    def test_copy_aac_and_ac3_when_taken(self):
        data = json.loads(json.dumps(PROBE))
        data["streams"][0].update(codec_name="h264", height=1080, width=1920, pix_fmt="yuv420p")
        data["streams"][2]["codec_name"] = "ac3"
        f = playback.facts_from_probe(data, {"provider_id": "p", "kind": "m", "item_id": "1"})
        self.assertEqual(transcode.plan(f, {}, {})["audio"], "aac")
        extra = {"X-Plex-Client-Profile-Extra": "add-transcode-target(type=videoProfile&videoCodec=h264&audioCodec=aac,ac3)"}
        self.assertEqual(transcode.plan(f, {}, extra)["audio"], "copy")
        self.assertEqual(transcode.plan(f, {"directStreamAudio": "0"}, extra)["audio"], "aac")

    def test_hevc_copied_only_when_the_app_takes_it(self):
        self.assertEqual(transcode.plan(facts(), {}, {})["video"], "transcode")
        extra = {"X-Plex-Client-Profile-Extra": "append-transcode-target-codec(type=videoProfile&videoCodec=hevc)"}
        self.assertEqual(transcode.plan(facts(), {}, extra)["video"], "copy")

    def test_heavy_means_re_encoding_4k_or_hdr(self):
        self.assertTrue(transcode.plan(facts(), {}, {})["heavy"])          # 4K HDR HEVC re-encoded
        extra = {"X-Plex-Client-Profile-Extra": "append-transcode-target-codec(type=videoProfile&videoCodec=hevc)"}
        self.assertFalse(transcode.plan(facts(), {}, extra)["heavy"])      # copied: light
        self.assertFalse(transcode.plan(h264_facts(), {"directStream": "0"}, {})["heavy"])   # 1080p SDR

    def test_resolution_and_bitrate_force_a_conversion(self):
        f = h264_facts()
        self.assertEqual(transcode.plan(f, {"videoResolution": "1280x720"}, {})["video"], "transcode")
        the_plan = transcode.plan(f, {"maxVideoBitrate": "3000"}, {})
        self.assertEqual((the_plan["video"], the_plan["bitrate"]), ("transcode", 3000))
        self.assertEqual(transcode.plan(f, {"directStream": "0"}, {})["video"], "transcode")

    def test_gpu_and_cpu_commands_with_tone_mapping_fallbacks(self):
        data = json.loads(json.dumps(PROBE))
        data["streams"][0]["color_transfer"] = "smpte2084"
        f = playback.facts_from_probe(data, {"provider_id": "p", "kind": "m", "item_id": "1"})
        the_plan = transcode.plan(f, {"videoResolution": "1280x720"}, {})
        self.assertTrue(the_plan["tonemap"])
        self.assertEqual(transcode.attempts(the_plan, "vaapi"),
                         [("vaapi", True), ("vaapi", False), ("vaapi_upload", False), ("cpu", True), ("cpu", False)])
        cmd = transcode.build_command("ff", "u", "1.2.3.4", "/t", the_plan, "dash", 125.5, "vaapi", True)
        self.assertEqual(cmd[cmd.index("-hwaccel") + 1], "vaapi")
        self.assertIn("tonemap_vaapi", cmd[cmd.index("-vf") + 1])
        self.assertIn("scale_vaapi=w=-2:h=720", cmd[cmd.index("-vf") + 1])
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "h264_vaapi")
        self.assertEqual(cmd[cmd.index("-ss") + 1], "125.500")
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))
        self.assertEqual(cmd[-1], "/t/manifest.mpd")
        self.assertEqual(transcode.describe(the_plan, "vaapi"), "GPU H.264 720p SDR, AAC audio")
        nv = transcode.build_command("ff", "u", "1.2.3.4", "/t", the_plan, "hls", 0, "nvenc", False)
        self.assertEqual(nv[nv.index("-c:v") + 1], "h264_nvenc")
        self.assertNotIn("tonemap", nv[nv.index("-vf") + 1])
        cpu = transcode.build_command("ff", "u", "1.2.3.4", "/t", the_plan, "hls", 0, "cpu", False)
        self.assertEqual(cpu[cpu.index("-c:v") + 1:cpu.index("-c:v") + 4], ["libx264", "-preset", "veryfast"])
        self.assertNotIn("-hwaccel", cpu)
        self.assertEqual(transcode.attempts(transcode.plan(h264_facts(), {}, {}), "vaapi"), [("copy", False)])

    def test_direct_play_for_apps_that_can(self):
        mkv = {"container": "mkv", "videoCodec": "hevc", "audioCodec": "eac3"}
        self.assertTrue(transcode.can_direct_play({}, {"X-Plex-Platform": "tvOS"}, mkv))
        self.assertFalse(transcode.can_direct_play({"directPlay": "0"}, {"X-Plex-Platform": "tvOS"}, mkv))
        self.assertFalse(transcode.can_direct_play({}, {"X-Plex-Product": "Plex Web", "X-Plex-Platform": "Chrome"}, mkv))
        mp4 = {"container": "mp4", "videoCodec": "h264", "audioCodec": "aac"}
        self.assertTrue(transcode.can_direct_play({}, {"X-Plex-Platform": "Chrome"}, mp4))


class ViewerTest(unittest.TestCase):
    def test_viewer_header_only_from_this_machine(self):
        def handler(ip, header):
            return SimpleNamespace(client_address=(ip, 1), headers={vodproxy.VIEWER_HEADER: header} if header else {})
        self.assertEqual(vodproxy.viewer_of(handler("127.0.0.1", "192.168.1.9")), "192.168.1.9")
        self.assertEqual(vodproxy.viewer_of(handler("192.168.1.5", "192.168.1.9")), "192.168.1.5")
        self.assertEqual(vodproxy.viewer_of(handler("127.0.0.1", "not an ip")), "127.0.0.1")
        self.assertEqual(vodproxy.viewer_of(handler("127.0.0.1", None)), "127.0.0.1")


class FakeProc:
    """An ffmpeg run in memory: it ends when finish() is called, or on SIGTERM after term_delay seconds."""

    def __init__(self, cmd, term_delay=0.0):
        self.args = cmd
        self.returncode = None
        self.term_delay = term_delay
        self._done = threading.Event()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def communicate(self):
        self._done.wait()
        return b"", b""

    def finish(self, code):
        if self.returncode is None:
            self.returncode = code
            self._done.set()

    def send_signal(self, _sig):
        if self.term_delay:
            threading.Timer(self.term_delay, self.finish, (-15,)).start()
        else:
            self.finish(-15)

    def kill(self):
        self.finish(-9)


def put(path, data):
    with open(path, "wb") as handle:
        handle.write(data)


def write_hls(cmd, count):
    """What ffmpeg's HLS writer leaves after `count` segments from its -start_number."""
    folder, first = os.path.dirname(cmd[-1]), int(cmd[cmd.index("-start_number") + 1])
    entries = ""
    for n in range(first, first + count):
        put(os.path.join(folder, "%05d.ts" % n), b"TS%d" % n)
        entries += "#EXTINF:4.000000,\n%05d.ts\n" % n
    put(cmd[-1], ("#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:%d\n%s#EXT-X-ENDLIST\n"
                  % (first, entries)).encode())


class SessionTest(unittest.TestCase):
    """Conversion sessions with an ffmpeg in memory: starts, pauses, revives, dead runs and which app is which."""

    IP = "192.168.1.9"

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.procs = []
        self.term_delay = 0.0
        self.tx = transcode.Transcoder(os.path.join(self.root, "tx"), ffmpeg="ff", hw="cpu", popen=self.popen)
        self.plan = transcode.plan(h264_facts(), {"directStream": "0"}, {})

    def tearDown(self):
        self.tx.stop_all()
        shutil.rmtree(self.root, True)

    def test_a_late_end_leaves_the_folder_of_the_session_starting_again(self):
        # The old ffmpeg outlived the stop's short wait and the same session id started again: between the new
        # folder being made and the session being registered, the old end removed it.
        root = os.path.join(self.tx.root, "s1")
        old = transcode.Session("s1", root, "hls", "T", "tv", "1.2.3.4", "movie", {}, 7200000, "c")
        os.makedirs(root)
        self.tx._starting["s1"] = [threading.Lock(), 1]     # a start of this id is under way
        self.tx._end(old)
        self.assertTrue(os.path.isdir(root))
        self.tx._starting.pop("s1")
        self.tx._end(old)                       # nobody has the id: the folder goes
        self.assertFalse(os.path.isdir(root))

    def popen(self, cmd, **_kw):
        proc = FakeProc(cmd, self.term_delay)
        self.procs.append(proc)
        return proc

    def start(self, sid="s1", protocol="hls", offset=0, client_id=None, title="T"):
        return self.tx.start(sid, "http://127.0.0.1:7780/vod/p1/m/1.mkv", self.IP, self.plan, protocol, offset, title,
                             "App", "movie", 7200000, client_id=client_id)

    def alive(self):
        return [p for p in self.procs if p.returncode is None]

    @staticmethod
    def arg(proc, name):
        return proc.args[proc.args.index(name) + 1] if name in proc.args else None

    def test_overlapping_starts_leave_one_ffmpeg(self):
        self.start(offset=0)
        self.term_delay = 1.0   # the old ffmpeg takes a moment to go
        threads = [threading.Thread(target=self.start, kwargs={"offset": 600}) for _ in range(2)]
        threads[0].start()
        time.sleep(0.2)
        threads[1].start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(len(self.alive()), 1)
        self.assertIs(self.tx.get("s1").proc, self.alive()[0])
        self.tx.stop_all()
        time.sleep(1.2)
        self.assertEqual(self.alive(), [])

    def test_a_dash_run_that_died_mid_title_is_started_again(self):
        s = self.start(protocol="dash")
        for n in (1, 2, 3):
            put(os.path.join(s.dir, "chunk-0-%05d.m4s" % n), b"x")
        s.proc.finish(1)   # the provider dropped
        time.sleep(0.1)
        def new_run_writes():
            put(os.path.join(s.dir, "chunk-0-00001.m4s"), b"y")
            self.procs[-1].finish(0)
        threading.Timer(0.3, new_run_writes).start()
        self.assertEqual(self.tx.dash_segment(s, "0", 4), os.path.join(s.dir, "chunk-0-00001.m4s"))
        self.assertEqual(len(self.procs), 2)
        self.assertEqual((s.base, self.arg(self.procs[-1], "-ss")), (4, "12.000"))

    def test_an_hls_run_that_died_mid_title_goes_on_after_its_last_segment(self):
        s = self.start()
        write_hls(s.proc.args, 3)
        s.proc.finish(1)
        time.sleep(0.1)
        body = self.tx.hls_index(s).decode()
        self.assertEqual(len(self.procs), 2)
        self.assertEqual((self.arg(self.procs[-1], "-ss"), self.arg(self.procs[-1], "-start_number")), ("12.000", "3"))
        self.assertIn("00002.ts", body)
        self.assertNotIn("#EXT-X-ENDLIST", body)

    def test_a_paused_hls_player_holds_no_ffmpeg_and_goes_on_where_it_was(self):
        s = self.start(offset=100)
        write_hls(s.proc.args, 3)
        first = s.proc
        self.assertEqual(self.tx.pause_viewer(self.IP), 1)
        self.assertIsNotNone(first.returncode)
        self.assertEqual(self.alive(), [])                       # no ffmpeg: no line
        paused = self.tx.hls_index(s).decode()
        self.assertIn("00002.ts", paused)
        self.assertNotIn("#EXT-X-ENDLIST", paused)               # not the end of the title
        self.assertEqual(len(self.procs), 1)                     # a playlist read while paused starts nothing
        self.tx.resume_viewer(self.IP)
        run = self.procs[-1]
        self.assertEqual((self.arg(run, "-ss"), self.arg(run, "-start_number")), ("112.000", "3"))
        write_hls(run.args, 2)
        body = self.tx.hls_index(s).decode()
        self.assertEqual([n for n in body.split() if n.endswith(".ts")], ["%05d.ts" % n for n in range(5)])
        self.assertEqual(body.count("#EXT-X-DISCONTINUITY"), 1)
        self.assertLess(body.index("00002.ts"), body.index("#EXT-X-DISCONTINUITY"))
        self.assertLess(body.index("#EXT-X-DISCONTINUITY"), body.index("00003.ts"))
        self.assertEqual(self.tx.hls_segment(s, "00001.ts"), os.path.join(s.dir, "00001.ts"))

    def test_a_paused_hls_player_asking_for_the_next_segment_plays_on(self):
        s = self.start()
        write_hls(s.proc.args, 2)
        self.tx.pause_viewer(self.IP)
        threading.Timer(0.3, lambda: write_hls(self.procs[-1].args, 1)).start()
        self.assertEqual(self.tx.hls_segment(s, "00002.ts"), os.path.join(s.dir, "00002.ts"))
        self.assertEqual(self.arg(self.procs[-1], "-start_number"), "2")

    def test_a_revived_conversion_goes_on_where_it_was(self):
        s = self.start()
        write_hls(s.proc.args, 4)
        s.last -= 10 * self.tx.idle
        self.tx.sweep()
        self.assertIsNone(self.tx.get("s1"))
        again = self.tx.revive("s1", self.IP)
        run = self.procs[-1]
        self.assertEqual((self.arg(run, "-ss"), self.arg(run, "-start_number")), ("16.000", "4"))
        write_hls(run.args, 1)
        self.assertIn("00004.ts", self.tx.hls_index(again).decode())
        d = self.start("d1", protocol="dash")
        d.last -= 10 * self.tx.idle
        self.tx.sweep()
        again = self.tx.revive("d1", self.IP, number=154)
        self.assertEqual((again.base, self.arg(self.procs[-1], "-ss")), (154, "612.000"))

    def test_a_revive_can_be_refused(self):
        s = self.start(protocol="dash")
        s.last -= 10 * self.tx.idle
        self.tx.sweep()
        self.assertIsNone(self.tx.revive("s1", self.IP, allowed=lambda args: False))
        self.assertEqual(len(self.procs), 1)
        self.assertIsNotNone(self.tx.revive("s1", self.IP))   # still there for an allowed request

    def test_two_apps_at_one_address_are_apart(self):
        a = self.start("a", client_id="app-a")
        b = self.start("b", client_id="app-b")   # the same title on another app at the same address
        self.assertFalse(a.ended)
        self.assertEqual(self.tx.pause_viewer(self.IP, "app-a"), 1)
        self.assertTrue(a.paused)
        self.assertFalse(b.paused)
        self.assertEqual(self.tx.stop_viewer(self.IP, "app-a"), 1)
        self.assertIsNotNone(self.tx.get("b"))
        self.assertEqual(self.tx.stop_viewer(self.IP, self.IP), 1)   # no identifier: every app there

    def test_the_status_stop_ends_only_the_chosen_viewers_conversion(self):
        self.start("a")
        self.tx.start("b", "http://127.0.0.1:7780/vod/p1/m/1.mkv", "192.168.1.10", self.plan, "hls", 0, "T", "App",
                      "movie", 7200000)
        self.assertEqual(self.tx.stop_reading("/vod/p1/m/1.", self.IP), 1)
        self.assertIsNone(self.tx.get("a"))
        self.assertFalse(self.tx.get("b").ended)   # the same title, another viewer
        self.assertEqual(self.tx.stop_reading("/vod/p1/m/2.", "192.168.1.10"), 0)
        self.assertEqual(self.tx.stop_reading("/vod/p1/m/1.", "192.168.1.10"), 1)

    def test_a_fallback_waits_for_a_jump_and_leaves_its_run_alone(self):
        self.tx = transcode.Transcoder(os.path.join(self.root, "tx2"), ffmpeg="ff", hw="vaapi", popen=self.popen)
        s = self.start(protocol="dash")
        first = s.proc
        with s.moving:   # a jump is underway
            first.finish(1)
            time.sleep(0.3)
            self.assertEqual(len(self.procs), 1)   # the fallback waits for it
            s.proc = self.popen(["the jump's run"])
        time.sleep(0.3)
        self.assertEqual(len(self.procs), 2)       # and then leaves the new run alone


class TranscodeFacadeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sidecar = Sidecar()
        cls.root = tempfile.mkdtemp()
        write_identity(os.path.join(cls.root, "identity"))
        cls.port = free_port()
        cls.cfg = {"server": {"port": 7780},
                   "plex": {"enabled": True, "port": cls.port, "identity_dir": os.path.join(cls.root, "identity"),
                            "identity_url": cls.sidecar.url, "convert_heavy": True}}   # the test title is 4K HDR
        cls.fake = os.path.join(cls.root, "ffmpeg")
        with open(cls.fake, "w") as handle:
            handle.write(FAKE_FFMPEG)
        os.chmod(cls.fake, os.stat(cls.fake).st_mode | stat.S_IEXEC)
        cls.log = os.path.join(cls.root, "ffmpeg.log")
        os.environ["FAKE_FFMPEG_LOG"] = cls.log
        cls.service = plexserver.PlexService(lambda: cls.cfg, os.path.join(cls.root, "data"), plays=FakePlays(),
                                             prober=lambda url, timeout: PROBE, host="127.0.0.1")
        cls.service.transcoder = transcode.Transcoder(os.path.join(cls.root, "tx"), ffmpeg=cls.fake, hw="vaapi")
        cls.service.library = FakePlexLibrary(lambda: cls.cfg, lambda: "", facts=cls.service.facts.get,
                                              view_state=cls.service.views)
        cls.service.reconcile()
        cls.ctx = ssl.create_default_context()
        cls.ctx.check_hostname = False
        cls.ctx.verify_mode = ssl.CERT_NONE

    @classmethod
    def tearDownClass(cls):
        cls.service.stop()
        cls.sidecar.shutdown()
        cls.sidecar.server_close()
        os.environ.pop("FAKE_FFMPEG_LOG", None)
        shutil.rmtree(cls.root, True)

    def request(self, path, token="good", accept="application/json"):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ctx, timeout=40)
        headers = {"Accept": accept}
        if token:
            headers["X-Plex-Token"] = token
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp, body

    def runs(self):
        try:
            with open(self.log) as handle:
                return [json.loads(line) for line in handle if line.strip()]
        except FileNotFoundError:
            return []

    @staticmethod
    def alive(pid):
        try:
            with open("/proc/%d/stat" % pid) as handle:
                return handle.read().split()[2] != "Z"
        except OSError:
            return False

    def test_an_hls_run_going_on_after_an_earlier_one_carries_on_its_clock(self):
        the_plan = {"video": "copy", "audio": "copy", "height": 720, "bitrate": 4000, "tonemap": False,
                    "source_video": "h264", "source_audio": "aac"}
        first = transcode.build_command("ff", "u", "1.2.3.4", "/t", the_plan, "hls", 0, "cpu", False)
        self.assertNotIn("-output_ts_offset", first)
        seek = transcode.build_command("ff", "u", "1.2.3.4", "/t", the_plan, "hls", 300.0, "cpu", False)
        self.assertNotIn("-output_ts_offset", seek)     # a seek's playlist starts over
        on = transcode.build_command("ff", "u", "1.2.3.4", "/t", the_plan, "hls", 316.0, "cpu", False, 4, run_at=16.0)
        self.assertEqual(on[on.index("-output_ts_offset") + 1], "16.000")

    def _ended_run(self, code):
        class Done:
            returncode = code

            def poll(self):
                return code
        session = transcode.Session("s", tempfile.mkdtemp(), "hls", "T", "tv", "1.2.3.4", "movie", {}, 7200000, "c")
        self.addCleanup(shutil.rmtree, session.root, True)
        os.makedirs(session.dir, exist_ok=True)
        session.proc = Done()
        return session

    def test_a_run_refused_after_a_pause_is_started_again(self):
        # A tune took the only line during the pause: the run after it fails before it writes anything.
        session = self._ended_run(1)
        self.assertFalse(transcode.Transcoder._failed(session))            # nothing made at all: not this
        session.made = [(4.0, "00000.ts", False)]
        self.assertTrue(transcode.Transcoder._failed(session))

    def test_a_clean_end_well_short_of_the_title_is_a_lost_read_and_goes_on(self):
        session = self._ended_run(0)
        with open(os.path.join(session.dir, "index.m3u8"), "w") as handle:
            handle.write("#EXTM3U\n#EXTINF:4.0,\n00000.ts\n#EXT-X-ENDLIST\n")
        self.assertTrue(transcode.Transcoder._failed(session))
        session.hls_time = 7190.0                                          # the real end of a 2 hour title
        self.assertFalse(transcode.Transcoder._failed(session))
        session.hls_time, session.dry_restarts = 0.0, transcode.DRY_RESTARTS   # the length was wrong: it stops trying
        self.assertFalse(transcode.Transcoder._failed(session))

    def test_a_title_whose_file_could_not_be_read_yet_converts_with_its_sound(self):
        the_plan = transcode.plan({}, {}, {})
        self.assertEqual(the_plan["audio"], "aac")
        cmd = transcode.build_command("ff", "u", "1.2.3.4", "/t", the_plan, "hls", 0, "cpu", False)
        self.assertIn("0:a:0?", cmd)                                       # and no failure for a title with no audio

    def test_a_whole_title_playlist_is_a_finished_video_that_can_be_seeked(self):
        session = transcode.Session("s", tempfile.mkdtemp(), "hls", "T", "tv", "1.2.3.4", "movie", {}, 10000, "c")
        self.addCleanup(shutil.rmtree, session.root, True)
        body = transcode.whole_playlist(session).decode()
        self.assertIn("#EXT-X-PLAYLIST-TYPE:VOD", body)
        self.assertIn("#EXT-X-ENDLIST", body)
        self.assertEqual(body.count("#EXTINF"), 3)                 # 4 s, 4 s, 2 s
        self.assertIn("#EXTINF:2.000000,\n00002.ts", body)

    def test_a_format_the_gpu_cannot_decode_still_encodes_on_it(self):
        old = {"video": "transcode", "tonemap": False, "source_video": "mpeg4", "height": 432, "bitrate": 3000, "audio": "aac"}
        self.assertEqual(transcode.attempts(old, "vaapi"), [("vaapi_upload", False), ("vaapi", False), ("cpu", False)])
        modern = dict(old, source_video="h264")
        self.assertEqual(transcode.attempts(modern, "vaapi"), [("vaapi", False), ("vaapi_upload", False), ("cpu", False)])
        self.assertEqual(transcode.attempts(old, None), [("cpu", False)])
        cmd = transcode.build_command("ff", "u", "1.2.3.4", "/t", old, "hls", 0, "vaapi_upload", False)
        self.assertNotIn("-hwaccel", cmd)                          # decoded on the CPU
        self.assertIn("h264_vaapi", cmd)                           # encoded on the GPU
        self.assertIn("hwupload", cmd[cmd.index("-vf") + 1])

    def test_a_conversion_is_paced_once_it_is_ahead_so_it_does_not_run_flat_out(self):
        the_plan = {"video": "transcode", "tonemap": False, "source_video": "mpeg4", "height": 432, "bitrate": 1500, "audio": "aac"}
        cmd = transcode.build_command("ff", "u", "1.2.3.4", "/t", the_plan, "hls", 300.0, "vaapi_upload", False)
        self.assertLess(cmd.index("-readrate"), cmd.index("-i"))   # an input option

    def test_a_whole_title_session_is_not_idle_between_a_buffering_players_reads(self):
        self.assertGreater(transcode.WHOLE_IDLE, 30.0)   # it asks about every 30 s

    def test_old_format_rule(self):
        for media, old in (({"container": "avi", "videoCodec": "mpeg4"}, True), ({"container": "avi", "videoCodec": "h264"}, True),
                           ({"container": "mkv", "videoCodec": "mpeg4"}, True), ({"container": "mkv", "videoCodec": "vc1"}, True),
                           ({"container": "mkv", "videoCodec": "h264"}, False), ({"container": "mp4", "videoCodec": "hevc"}, False),
                           ({"container": "mkv", "videoCodec": "av1"}, False), ({"container": "webm", "videoCodec": "vp9"}, False),
                           ({"container": "mkv", "videoCodec": "vp8"}, True), ({"container": "mkv", "videoCodec": "vvc"}, False),
                           ({"container": "mpegts", "videoCodec": "h264"}, False), ({"container": "m2ts", "videoCodec": "hevc"}, False),
                           ({"container": "wmv", "videoCodec": "h264"}, True), ({"container": "mpeg", "videoCodec": "mpeg2video"}, True),
                           ({"container": "mpg", "videoCodec": "h264"}, False), ({"container": "mpg", "videoCodec": "hevc"}, False),
                           ({"container": "mpg", "videoCodec": "mpeg2video"}, True), ({"container": "mpg"}, False),
                           ({"container": "avi"}, True), ({"container": "mkv"}, False), ({}, False)):
            self.assertEqual(transcode.old_format(media), old, media)

    def test_old_formats_are_converted_for_every_app_only_when_opted_in(self):
        facts = self.service.facts
        old = dict(PROBE, format=dict(PROBE["format"], format_name="avi"),
                   streams=[dict(s, codec_name="mpeg4", width=576, height=432, pix_fmt="yuv420p")
                            if s.get("codec_type") == "video" else s for s in PROBE["streams"]])
        saved = facts.prober
        facts.prober = lambda url, timeout: old

        def clear():
            with facts._lock:
                facts._data.clear()
                facts._failed.clear()
        self.addCleanup(lambda: (setattr(facts, "prober", saved), clear(), self.cfg["plex"].pop("convert_old_formats", None)))
        clear()
        queue = "/playQueues?type=video&key=%2Flibrary%2Fmetadata%2F303"

        def part():
            conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ctx, timeout=40)
            conn.request("POST", queue, headers={"Accept": "application/json", "X-Plex-Token": "good"})
            body = conn.getresponse().read()
            conn.close()
            return json.loads(body)["MediaContainer"]["Metadata"][0]["Media"][0]["Part"][0]["key"]

        def decision():
            body = self.request("/video/:/transcode/universal/decision?path=%s&session=o1&directPlay=1" % PATH)[1]
            return json.loads(body)["MediaContainer"]["generalDecisionCode"]
        self.assertIn("/library/parts/", part())                   # off by default: as it is
        self.assertEqual(decision(), 1000)
        self.cfg["plex"]["convert_old_formats"] = True
        steered = part()
        self.assertIn("/video/:/transcode/universal/start.m3u8?", steered)
        self.assertEqual(decision(), 1001)                         # an app that asks is told the same
        resp, body = self.request(steered)
        self.assertEqual(resp.status, 200, body)                   # and the address plays
        self.assertIn(b"#EXTM3U", body)
        self.service.transcoder.stop_viewer("127.0.0.1")

    def test_decision_direct_play_or_conversion(self):
        resp, body = self.request("/video/:/transcode/universal/decision?path=%s&session=d1" % PATH)
        self.assertEqual(json.loads(body)["MediaContainer"]["generalDecisionCode"], 1000)
        resp, body = self.request("/video/:/transcode/universal/decision?path=%s&session=d1&directPlay=0"
                                  "&protocol=dash&videoResolution=1280x720" % PATH)
        box = json.loads(body)["MediaContainer"]
        self.assertEqual(box["generalDecisionCode"], 1001)
        self.assertEqual(box["TranscodeSession"]["videoDecision"], "transcode")
        self.assertEqual(box["TranscodeSession"]["audioDecision"], "transcode")
        part = box["Metadata"][0]["Media"][0]["Part"][0]
        self.assertEqual(part["decision"], "transcode")
        self.assertEqual({s["streamType"]: s["decision"] for s in part["Stream"]}, {1: "transcode", 2: "transcode"})
        resp, body = self.request("/video/:/transcode/universal/decision?path=%s&X-Plex-Product=Plex%%20Web"
                                  "&X-Plex-Platform=Chrome" % PATH)
        self.assertEqual(json.loads(body)["MediaContainer"]["generalDecisionCode"], 1001)
        resp, body = self.request("/video/:/transcode/universal/decision?path=%s&directPlay=0" % PATH,
                                  accept="application/xml")
        self.assertIn(b'generalDecisionCode="1001"', body)
        self.assertIn(b"<TranscodeSession", body)

    def test_4k_hdr_conversion_off_says_so_and_starts_nothing(self):
        self.cfg["plex"]["convert_heavy"] = False
        try:
            before = len(self.runs())
            resp, body = self.request("/video/:/transcode/universal/decision?path=%s&session=k1&directPlay=0" % PATH)
            box = json.loads(body)["MediaContainer"]
            self.assertEqual(box["generalDecisionCode"], 2000)
            self.assertIn("off in coax Settings", box["generalDecisionText"])
            resp, _ = self.request("/video/:/transcode/universal/start.m3u8?path=%s&session=k1" % PATH)
            self.assertEqual(resp.status, 403)
            self.assertEqual(len(self.runs()), before)   # no ffmpeg
            # direct play is never affected
            resp, body = self.request("/video/:/transcode/universal/decision?path=%s&session=k1" % PATH)
            self.assertEqual(json.loads(body)["MediaContainer"]["generalDecisionCode"], 1000)
        finally:
            self.cfg["plex"]["convert_heavy"] = True

    def test_a_title_not_read_yet_is_not_called_4k(self):
        # The read of the file failed or is still waiting: with heavy conversion off the start refuses, and the
        # decision says the same, as "not read yet", never "this title is 4K".
        from unittest import mock
        self.cfg["plex"]["convert_heavy"] = False
        try:
            before = len(self.runs())
            with mock.patch.object(self.service.facts, "ensure", return_value=None), \
                    mock.patch.object(self.service.facts, "get", return_value=None):
                resp, body = self.request("/video/:/transcode/universal/decision?path=%s&session=u1&directPlay=0" % PATH)
                box = json.loads(body)["MediaContainer"]
                self.assertEqual(box["generalDecisionCode"], 2000)
                self.assertIn("could not read", box["generalDecisionText"])
                self.assertNotIn("This title is 4K", box["generalDecisionText"])
                resp, body = self.request("/video/:/transcode/universal/start.m3u8?path=%s&session=u1" % PATH)
                self.assertEqual(resp.status, 403)
                self.assertNotIn(b"This title is 4K", body)
            self.assertEqual(len(self.runs()), before)   # no ffmpeg
        finally:
            self.cfg["plex"]["convert_heavy"] = True

    def test_a_dash_decision_plans_like_start_mpd(self):
        # the app takes HEVC, so HLS would copy the 4K picture; DASH always converts it, and that is heavy
        extra = urllib.parse.quote("append-transcode-target-codec(type=videoProfile&videoCodec=hevc)")
        self.cfg["plex"]["convert_heavy"] = False
        try:
            box = json.loads(self.request("/video/:/transcode/universal/decision?path=%s&session=k2&directPlay=0"
                                          "&protocol=dash&X-Plex-Client-Profile-Extra=%s" % (PATH, extra))[1])
            self.assertEqual(box["MediaContainer"]["generalDecisionCode"], 2000)
        finally:
            self.cfg["plex"]["convert_heavy"] = True
        box = json.loads(self.request("/video/:/transcode/universal/decision?path=%s&session=k2&directPlay=0"
                                      "&protocol=dash&X-Plex-Client-Profile-Extra=%s" % (PATH, extra))[1])
        self.assertEqual(box["MediaContainer"]["TranscodeSession"]["videoDecision"], "transcode")

    def test_a_revive_checks_the_token_and_settings_first(self):
        resp, _ = self.request("/video/:/transcode/universal/start.mpd?path=%s&session=rv2&protocol=dash" % PATH)
        self.assertEqual(resp.status, 200)
        tx = self.service.transcoder
        tx.get("rv2").last -= 10 * tx.idle
        tx.sweep()
        before = len(self.runs())
        segment = "/video/:/transcode/universal/session/rv2/base/chunk-0-00005.m4s"
        self.assertEqual(self.request(segment, token="stranger")[0].status, 401)
        self.cfg["plex"]["convert"] = False
        try:
            self.assertEqual(self.request(segment)[0].status, 404)
        finally:
            self.cfg["plex"]["convert"] = True
        time.sleep(0.3)
        self.assertEqual(len(self.runs()), before)   # nothing started
        self.assertIsNone(tx.get("rv2"))

    def test_a_timeline_pauses_and_stops_only_its_own_app(self):
        tx = self.service.transcoder
        for sid, app in (("ca", "app-a"), ("cb", "app-b")):
            self.request("/video/:/transcode/universal/start.mpd?path=%s&session=%s&protocol=dash"
                         "&X-Plex-Client-Identifier=%s" % (PATH, sid, app))
        a, b = tx.get("ca"), tx.get("cb")
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)   # the same title on another app at this address keeps going
        self.assertEqual(a.client_id, "app-a")
        for s in (a, b):
            tx.wait_for(s, "manifest.mpd", os.path.isfile, timeout=10)
        self.request("/:/timeline?ratingKey=303&state=paused&time=1000&duration=9000&X-Plex-Client-Identifier=app-a")
        self.assertTrue(a.paused)
        self.assertFalse(b.paused)
        self.request("/:/timeline?ratingKey=303&state=stopped&time=1000&duration=9000&X-Plex-Client-Identifier=app-a")
        self.assertIsNone(tx.get("ca"))
        self.assertIsNotNone(tx.get("cb"))
        tx.stop("cb")
        time.sleep(0.3)

    def test_a_pause_however_long_never_ends_the_direct_play_and_names_only_its_title(self):
        stopped, paused, plays, library = [], [], self.service.plays, self.service.library
        plays.stop_viewer = lambda viewer, files=None: stopped.append((viewer, files))
        self.addCleanup(delattr, plays, "stop_viewer")
        saved = plays.app_paused
        plays.app_paused = lambda viewer, files, paused=True: paused_reports.append((viewer, files, paused))
        self.addCleanup(setattr, plays, "app_paused", saved)
        paused_reports = paused
        self.service._paused.clear()

        class Clock:   # the Plex server's clock, a minute further on at every look: a long pause
            at = time.monotonic()

            def __getattr__(self, name):
                return getattr(time, name)

            def monotonic(self):
                Clock.at += 60.0
                return Clock.at
        with mock.patch.object(plexserver, "time", Clock()):
            for _ in range(3):   # report after report, as an app does for as long as it stays paused
                self.request("/:/timeline?ratingKey=303&state=paused&time=1000&duration=9000")
        self.assertEqual(stopped, [])
        self.assertEqual(paused.pop(), ("127.0.0.1", [("p1", "e", "77")], True))
        one = library._media
        library._media = lambda _part: one(201) + one(401)   # two versions: a timeline does not say which one plays
        self.addCleanup(delattr, library, "_media")
        self.request("/:/timeline?ratingKey=303&state=paused&time=1000&duration=9000")
        self.assertEqual(paused.pop(), ("127.0.0.1", [("p1", "m", "42"), ("p1", "e", "77")], True))
        self.request("/:/timeline?ratingKey=303&state=playing&time=2000&duration=9000")
        self.assertEqual(paused.pop()[2], False)
        self.assertEqual(stopped, [])

    def test_a_moment_s_pause_keeps_the_direct_play_connection(self):
        stopped, plays = [], self.service.plays
        plays.stop_viewer = lambda viewer, files=None: stopped.append((viewer, files))
        self.addCleanup(delattr, plays, "stop_viewer")
        self.service._paused.clear()
        self.request("/:/timeline?ratingKey=303&state=paused&time=1000&duration=9000")   # changing subtitles
        self.request("/:/timeline?ratingKey=303&state=playing&time=2000&duration=9000")
        self.assertEqual(stopped, [])
        self.assertEqual(self.service._paused, {})

    def test_the_server_says_it_can_convert_where_plex_web_looks(self):
        # Plex Web reads these from its connection test (/media/providers) and from /; without them it refuses to
        # play anything it cannot direct play, without asking the server
        for path in ("/", "/media/providers"):
            box = json.loads(self.request(path)[1])["MediaContainer"]
            self.assertIs(box["transcoderVideo"], True, path)
            self.assertIs(box["transcoderAudio"], True, path)
            self.assertIn("20000", box["transcoderVideoBitrates"], path)
            self.assertEqual(box["streamingBrainVersion"], 2, path)

    def test_the_manifest_read_again_does_not_restart_the_conversion(self):
        before = len(self.runs())
        for _ in range(3):   # a player re-reads a stream's manifest every few seconds
            resp, _ = self.request("/video/:/transcode/universal/start.mpd?path=%s&session=r1&protocol=dash" % PATH)
            self.assertEqual(resp.status, 200)
        deadline = time.monotonic() + 5   # the manifest answers at once; ffmpeg starts beside it (slower on some machines)
        while not [r for r in self.runs()[before:] if "r1" in r["args"][-1]] and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(len([r for r in self.runs()[before:] if "r1" in r["args"][-1]]), 1)
        resp, _ = self.request("/video/:/transcode/universal/start.mpd?path=%s&session=r1&protocol=dash&offset=300" % PATH)
        deadline = time.monotonic() + 5   # the manifest answers at once; ffmpeg starts beside it
        while len([r for r in self.runs()[before:] if "r1" in r["args"][-1]]) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(len([r for r in self.runs()[before:] if "r1" in r["args"][-1]]), 2)   # a seek restarts

    def test_an_idle_ended_conversion_comes_back_on_the_players_next_request(self):
        resp, _ = self.request("/video/:/transcode/universal/start.mpd?path=%s&session=rv1&protocol=dash" % PATH)
        self.assertEqual(resp.status, 200)
        tx = self.service.transcoder
        tx.get("rv1").last -= 10 * tx.idle
        tx.sweep()
        self.assertIsNone(tx.get("rv1"))
        again = tx.revive("rv1", "127.0.0.1")
        self.assertIsNotNone(again)
        self.assertIs(tx.get("rv1"), again)
        self.assertIsNone(tx.revive("rv1", "10.9.9.9"))   # someone else: nothing
        tx.stop("rv1")
        time.sleep(0.3)

    def test_a_timeline_keeps_a_full_buffered_player_from_going_idle(self):
        resp, _ = self.request("/video/:/transcode/universal/start.mpd?path=%s&session=tl1&protocol=dash" % PATH)
        tx = self.service.transcoder
        tx.get("tl1").last -= 10 * tx.idle
        self.request("/:/timeline?ratingKey=303&key=%2Flibrary%2Fmetadata%2F303&state=playing&time=5000&duration=9000")
        tx.sweep()
        self.assertIsNotNone(tx.get("tl1"))
        tx.stop("tl1")
        time.sleep(0.3)

    def test_a_session_id_of_dots_never_leaves_the_conversion_folder(self):
        self.assertNotIn(".", transcode.session_id("../.."))
        tx = self.service.transcoder
        for sid in ("..", "."):
            s = tx.start(sid, "http://127.0.0.1:9/x", "1.2.3.4", transcode.plan(h264_facts(), {"directStream": "0"}, {}),
                         "dash", 0, "T", "C", "movie", 1000)
            self.assertEqual(os.path.dirname(s.root), tx.root)
            tx.stop(s.id)
        self.assertTrue(os.path.isdir(os.path.dirname(tx.root)))

    def test_a_paused_player_holds_no_ffmpeg_and_plays_on_where_it_is(self):
        resp, _ = self.request("/video/:/transcode/universal/start.mpd?path=%s&session=pz1&protocol=dash" % PATH)
        self.assertEqual(resp.status, 200)
        tx = self.service.transcoder
        s = tx.get("pz1")
        self.assertIsNotNone(tx.wait_for(s, "manifest.mpd", os.path.isfile, timeout=10))   # pieces 1 and 2 made
        before = len(self.runs())
        self.request("/:/timeline?ratingKey=303&key=%2Flibrary%2Fmetadata%2F303&state=paused&time=1000&duration=9000")
        self.assertTrue(s.paused)
        self.assertIsNone(s.proc)                         # no ffmpeg: no provider line
        # the piece ffmpeg was writing when it was stopped is short: it goes, so playing on makes it whole
        self.assertFalse(os.path.exists(os.path.join(s.dir, "chunk-0-00002.m4s")))
        self.assertFalse(os.path.exists(os.path.join(s.dir, "chunk-1-00002.m4s")))
        self.assertEqual(tx.dash_segment(s, "0", 1), os.path.join(s.dir, "chunk-0-00001.m4s"))   # made: served
        self.assertEqual(len(self.runs()), before)        # without starting anything
        tx.dash_segment(s, "0", 500)                      # not made: the conversion starts again there
        self.assertFalse(s.paused)
        self.assertEqual(s.base, 500)
        tx.stop("pz1")
        time.sleep(0.3)

    def test_a_stopped_player_ends_its_conversion_at_once(self):
        resp, _ = self.request("/video/:/transcode/universal/start.mpd?path=%s&session=st1&protocol=dash" % PATH)
        self.assertEqual(resp.status, 200)
        self.assertIsNotNone(self.service.transcoder.get("st1"))
        self.request("/:/timeline?ratingKey=%s&key=%%2Flibrary%%2Fmetadata%%2F%s&state=stopped&time=0&duration=1000"
                     % ("303", "303"))
        self.assertIsNone(self.service.transcoder.get("st1"))

    def test_dash_pieces_carry_their_place_in_the_title(self):
        cmd = transcode.build_command("ffmpeg", "http://x/1.mkv", "1.2.3.4", "/t", transcode.plan(h264_facts(), {
            "directStream": "0"}, {}), "dash", 80, "cpu", False)
        self.assertEqual(cmd[cmd.index("-format_options") + 1], "movflags=+frag_discont")
        self.assertEqual(cmd[cmd.index("-output_ts_offset") + 1], "80.000")

    def test_converting_switched_off(self):
        self.cfg["plex"]["convert"] = False
        try:
            before = len(self.runs())
            box = json.loads(self.request("/media/providers")[1])["MediaContainer"]
            self.assertIs(box["transcoderVideo"], False)   # Plex Web explains it on its own
            box = json.loads(self.request("/video/:/transcode/universal/decision?path=%s&session=c1&directPlay=0"
                                          % PATH)[1])["MediaContainer"]
            self.assertEqual(box["generalDecisionCode"], 2000)
            self.assertIn("switched off", box["generalDecisionText"])
            self.assertEqual(self.request("/video/:/transcode/universal/start.mpd?path=%s&session=c1" % PATH)[0].status,
                             403)
            self.assertEqual(len(self.runs()), before)
            box = json.loads(self.request("/video/:/transcode/universal/decision?path=%s&session=c1" % PATH)[1])
            self.assertEqual(box["MediaContainer"]["generalDecisionCode"], 1000)   # direct play untouched
        finally:
            self.cfg["plex"]["convert"] = True

    def test_hls_start_segments_and_one_ffmpeg_per_session(self):
        resp, body = self.request("/video/:/transcode/universal/start.m3u8?path=%s&session=h1&protocol=hls" % PATH)
        self.assertEqual(resp.status, 200, body)
        self.assertIn(b"session/h1/base/index.m3u8", body)
        resp, body = self.request("/video/:/transcode/universal/session/h1/base/index.m3u8")
        self.assertEqual(resp.status, 200)
        self.assertIn(b"00000.ts", body)
        resp, body = self.request("/video/:/transcode/universal/session/h1/base/00001.ts", token=None)
        self.assertEqual((resp.status, body), (200, b"TS1"))   # no token: the address that started it
        h1 = os.sep + "h1" + os.sep   # the session's folder: a bare "h1" also matches a temp folder's random name
        first = [r for r in self.runs() if h1 in r["args"][-1]][-1]
        self.assertIn("http://127.0.0.1:7780/vod/p1/e/77.mp4", first["args"])
        # a seek: a new start at the offset replaces the old ffmpeg, which is gone first
        resp, _ = self.request("/video/:/transcode/universal/start.m3u8?path=%s&session=h1&offset=600" % PATH)
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.request("/video/:/transcode/universal/session/h1/base/00000.ts")[0].status, 200)
        runs = [r for r in self.runs() if h1 in r["args"][-1]]
        self.assertEqual(len(runs), 2)
        self.assertFalse(self.alive(first["pid"]))
        self.assertIn("600.000", runs[-1]["args"])
        self.assertEqual(self.service.transcoder.count(), 1)
        self.assertEqual(self.request("/video/:/transcode/universal/stop?session=h1")[0].status, 200)
        self.assertIsNone(self.service.transcoder.get("h1"))
        time.sleep(0.2)
        self.assertFalse(self.alive(runs[-1]["pid"]))
        self.assertEqual(self.request("/video/:/transcode/universal/session/h1/base/00000.ts")[0].status, 404)

    def test_dash_manifest_and_segments(self):
        resp, body = self.request("/video/:/transcode/universal/start.mpd?path=%s&session=m1&protocol=dash"
                                  "&directPlay=0" % MOVIE)
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(resp.getheader("Content-Type"), "application/dash+xml")
        self.assertIn(b'initialization="session/m1/base/init-$RepresentationID$.m4s"', body)
        self.assertIn(b'media="session/m1/base/chunk-', body)
        self.assertEqual(self.request("/video/:/transcode/universal/session/m1/base/init-0.m4s")[1], b"INIT0")
        self.assertEqual(self.request("/video/:/transcode/universal/session/m1/base/chunk-1-00001.m4s")[1], b"SEG11")
        self.service.transcoder.stop("m1")

    def test_ping_keeps_and_idle_kills(self):
        self.request("/video/:/transcode/universal/start.m3u8?path=%s&session=i1" % PATH)
        tx = self.service.transcoder
        session = tx.get("i1")
        # the janitor's own sweep, once a second, must not find the aged session before the ping arrives
        with mock.patch.object(tx, "sweep", lambda: None):
            session.last -= 50
            self.assertEqual(self.request("/video/:/transcode/universal/ping?session=i1")[0].status, 200)
        self.service.transcoder.sweep()
        self.assertIsNotNone(self.service.transcoder.get("i1"))
        session.last -= 61
        self.service.transcoder.sweep()
        self.assertIsNone(self.service.transcoder.get("i1"))
        self.assertTrue(session.ended)

    def test_tokens_and_grants_on_every_new_route(self):
        for path in ("/video/:/transcode/universal/start.m3u8?path=%s&session=a1" % PATH,
                     "/video/:/transcode/universal/start.mpd?path=%s&session=a1" % PATH,
                     "/video/:/transcode/universal/ping?session=a1", "/video/:/transcode/universal/stop?session=a1"):
            self.assertEqual(self.request(path, token=None)[0].status, 401, path)
            self.assertEqual(self.request(path, token="stranger")[0].status, 401, path)
        # an episode for a movies-only client
        self.assertEqual(self.request("/video/:/transcode/universal/start.m3u8?path=%s&session=a1" % PATH,
                                      token="movies")[0].status, 404)
        self.assertIsNone(self.service.transcoder.get("a1"))
        self.request("/video/:/transcode/universal/start.m3u8?path=%s&session=a2" % PATH)
        segment = "/video/:/transcode/universal/session/a2/base/00000.ts"
        self.assertEqual(self.request(segment, token="movies")[0].status, 404)
        self.assertEqual(self.request(segment, token="stranger")[0].status, 401)
        self.service.transcoder.get("a2").viewer = "192.0.2.1"   # another app's session, asked without a token
        self.assertEqual(self.request(segment, token=None)[0].status, 401)
        self.service.transcoder.stop("a2")

    def test_root_says_it_converts(self):
        box = json.loads(self.request("/")[1])["MediaContainer"]
        self.assertTrue(box["transcoderVideo"])


if __name__ == "__main__":
    unittest.main()
