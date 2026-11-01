"""The Plex facade's converter: decisions, the ffmpeg command for each case, start.m3u8 and start.mpd with a fake
ffmpeg that writes segment files, segments, ping, stop, the idle kill, one ffmpeg per session and the token and
grant checks of every new route."""

import http.client
import json
import os
import shutil
import ssl
import stat
import sys
import tempfile
import time
import unittest
import urllib.parse
from types import SimpleNamespace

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
                         [("vaapi", True), ("vaapi", False), ("cpu", True), ("cpu", False)])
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

    def test_a_paused_player_holds_no_ffmpeg_and_plays_on_where_it_is(self):
        resp, _ = self.request("/video/:/transcode/universal/start.mpd?path=%s&session=pz1&protocol=dash" % PATH)
        self.assertEqual(resp.status, 200)
        tx = self.service.transcoder
        s = tx.get("pz1")
        os.makedirs(s.dir, exist_ok=True)
        with open(os.path.join(s.dir, "chunk-0-00001.m4s"), "wb") as f:
            f.write(b"made")
        before = len(self.runs())
        self.request("/:/timeline?ratingKey=303&key=%2Flibrary%2Fmetadata%2F303&state=paused&time=1000&duration=9000")
        self.assertTrue(s.paused)
        self.assertIsNone(s.proc)                         # no ffmpeg: no provider line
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
        first = [r for r in self.runs() if "h1" in r["args"][-1]][-1]
        self.assertIn("http://127.0.0.1:7780/vod/p1/e/77.mp4", first["args"])
        # a seek: a new start at the offset replaces the old ffmpeg, which is gone first
        resp, _ = self.request("/video/:/transcode/universal/start.m3u8?path=%s&session=h1&offset=600" % PATH)
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.request("/video/:/transcode/universal/session/h1/base/00000.ts")[0].status, 200)
        runs = [r for r in self.runs() if "h1" in r["args"][-1]]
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
        session = self.service.transcoder.get("i1")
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
