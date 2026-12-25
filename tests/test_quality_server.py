"""Which requests a quality limit holds (app/server.py), what the hub gives the engine, and the config."""
import contextlib
import json
import unittest
from unittest import mock

from app import config as configmod
from app import hub as hubmod
from app import streamprobe
from app.engine import fmtprobe
from tests.fixtures.hub.support import EngineCommand, Reader, channel, config, fake_stream_url, provider, wait_for
from tests.test_auth_server import remote
from tests.test_client_api import MediaTokenTests as _MediaTokenCase
from tests.test_server_api import StubSession

HD, LOW = {"max_height": 720}, {"max_kbps": 2000}


class LimitedStreamTests(_MediaTokenCase):
    """/stream, /live and the channel list, with the server's limits set. u1 is an HLS channel."""
    def setUp(self):
        super().setUp()
        self.limits = []     # what each tune was held to
        case = self

        class Session(StubSession):
            def iter_bytes(self):
                case.limits.append(self.limit)
                yield b"G" * 188
        self.hub.tune = lambda uuid, *a: (Session([], self.hub), False)

    def limit(self, home=None, away=None):
        self.store.update(lambda cfg: cfg.update(quality={"home": home, "away": away}))

    def held(self, path, token=None):
        """What a play of this address is held to, or the status it is refused with."""
        self.limits.clear()
        status = self.get(path, token)[0]
        return self.limits[0] if status == 200 else status

    def test_who_is_held_to_the_servers_limit(self):
        self.limit(home=HD, away=LOW)
        minted = "/stream/u1.ts?t=" + self.mint()
        self.assertIsNone(self.held("/stream/u1.ts"))                       # Channels DVR
        self.assertIsNone(self.held("/live/a/b/9.ts"))                      # an IPTV app at home
        self.assertIsNone(self.held(minted[:-9]))                           # no valid token: any machine
        self.assertEqual(self.held("/stream/u1.ts", self.token), (720, 0))  # one of coax's apps
        self.assertEqual(self.held(minted), (720, 0))
        self.store.update(lambda cfg: cfg.update(access={"require_signin_at_home": True}))
        self.assertIsNone(self.held("/stream/u1.ts"))
        with remote():
            self.assertEqual(self.held("/stream/u1.ts", self.token), (0, 2000))
            self.assertEqual(self.held(minted), (0, 2000))
            self.assertEqual(self.held("/stream/u1.ts"), 401)
        # An IPTV app away: Xtream Codes goes through the tunnel only, with the account's app password.
        port, app = self.start_tunnel(), self.app.users.new_app_password("Sam")
        self.limits.clear()
        self.assertEqual(self.raw("GET", "/live/Sam/%s/9.ts" % app, port=port)[0], 200)
        self.assertEqual(self.limits, [(0, 2000)])
        self.limit()
        with remote():
            self.assertIsNone(self.held("/stream/u1.ts", self.token))

    def test_the_address_can_only_lower_it(self):
        url = "/stream/u1.ts"
        self.assertEqual(self.held(url + "?max_height=480"), (480, 0))      # no token needed at home
        self.assertEqual(self.held(url + "?max_kbps=500&max_height=2160"), (2160, 500))
        self.limit(home=HD, away=LOW)
        for query, want in (("max_height=1080", (720, 0)), ("max_height=480", (480, 0)), ("max_kbps=3000", (720, 3000))):
            self.assertEqual(self.held(url + "?" + query, self.token), want)
        with remote():
            for query, want in (("max_kbps=50000", (0, 2000)), ("max_kbps=1500", (0, 1500)), ("max_height=360", (360, 2000))):
                self.assertEqual(self.held(url + "?" + query, self.token), want)

    def test_a_saved_limit_reaches_the_streams_playing(self):
        with mock.patch.object(self.hub, "relimit") as relimit:
            self.assertEqual(self.request("PUT", "/api/config", {"quality": {"home": HD, "away": None}})[0], 200)
        limit_of, = relimit.call_args[0]
        self.assertEqual((limit_of("home", (0, 0)), limit_of("away", (0, 0)), limit_of(None, (0, 0))), ((720, 0), None, None))
        self.assertEqual((limit_of("home", (480, 900)), limit_of("home", (1080, 0)), limit_of(None, (0, 900))),
                         ((480, 900), (720, 0), (0, 900)))     # never above what the address asked for

    def test_a_bad_value_takes_no_line(self):
        self.hub.tune = mock.Mock(side_effect=AssertionError("tuned"))
        for query in ("max_height=", "max_height=143", "max_height=2161", "max_height=720p", "max_height=72.5", "max_kbps=499",
                      "max_kbps=50001", "max_kbps=-1", "max_kbps=x&max_height=720"):
            for path in ("/stream/u1.ts", "/stream/u1.m3u8"):
                self.assertEqual(self.get(path + "?" + query)[0], 400, query)

    def test_no_hls_while_a_limit_applies(self):
        """The HLS form is the source's own video from the engine's store: nothing can hold it."""
        _master, _variant, found = self.follow("/stream/u1.m3u8?t=" + self.mint())
        paths = ["/stream/u1.m3u8?t=" + self.mint(), *found, "/stream/u1/media/%s.m3u8?t=%s" % ("0" * 32, self.mint())]
        self.limit(home=HD)
        for path in paths:
            self.assertEqual(self.get(path)[0], 404, path)
        self.assertIn("/stream/u1.ts", self.get(paths[0])[1])
        self.assertEqual(self.get("/stream/u1.m3u8")[0], 200)               # Channels DVR
        self.assertEqual(self.get("/stream/u1.m3u8?max_kbps=3000")[0], 404)
        self.limit(away=HD)
        self.assertEqual(self.get(paths[0])[0], 200)
        with remote():
            for path in paths:
                self.assertEqual(self.get(path)[0], 404, path)

    def test_a_limited_device_is_told_mpeg_ts(self):
        def told(token=None):
            row = self.ask("GET", "/lineups/hls/channels", token)[1][0]["streams"][0]
            self.assertEqual(row["limit_url"], "http://coax:7780/stream/u1.ts")
            return row["kind"], row["url"]
        self.store.update(lambda cfg: cfg["lineups"].append({"id": "hls", "name": "HLS", "guide": "per-channel",
                                                             "channels": [cfg["channels"][0]["id"]], "direct_hls": True}))
        hls, ts = ("hls", "http://coax:7780/stream/u1.m3u8"), ("ts", "http://coax:7780/stream/u1.ts")
        self.assertEqual(told(self.token), hls)
        self.limit(home=HD)
        self.assertEqual((told(self.token), told()), (ts, hls))
        self.limit(away=HD)
        self.assertEqual(told(self.token), hls)
        with remote():
            self.assertEqual(told(self.token), ts)

    def test_capabilities_say_where_the_app_is(self):
        self.limit(home=HD, away=LOW)
        for place, name in ((contextlib.nullcontext, "home"), (remote, "away")):
            with place():
                self.assertEqual(self.ask("GET", "/capabilities", self.token)[1]["quality"],
                                 {"now": name, "home": HD, "away": LOW})


for _name in dir(_MediaTokenCase):     # only its setup and helpers
    if _name.startswith("test_") and _name not in vars(LimitedStreamTests):
        setattr(LimitedStreamTests, _name, None)
del _MediaTokenCase


class ConfigTests(unittest.TestCase):
    def test_values(self):
        cfg = configmod.default_config()
        self.assertEqual(cfg["quality"], {"home": None, "away": None})
        for good in ({"max_height": 144}, {"max_height": 2160}, {"max_kbps": 500}, {"max_kbps": 50000}, None):
            configmod.validate(dict(cfg, quality={"home": good, "away": None}))
        for bad in ({}, {"max_height": 143}, {"max_kbps": 50001}, {"max_kbps": True}, {"max_kbps": "3000"}, {"max_height": 720.0},
                    {"max_height": 720, "max_kbps": 3000}, {"height": 720}, 720, False):
            with self.assertRaises(configmod.ConfigError):
                configmod.validate(dict(cfg, quality={"home": None, "away": bad}))


class HubLimitTests(unittest.TestCase):
    def setUp(self):
        hubmod.RESTART_DELAY = 0.05

    def play(self, limit, **kw):
        """(hub, session, its reader, [the environment of every engine it starts]) of a channel with two streams."""
        cfg = config([provider("p1", 2)], [channel(1, [("p1", "a"), ("p1", "b")])], **kw)
        hub = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())
        envs, popen = [], hubmod.subprocess.Popen

        def start(*args, **kwargs):
            envs.append(kwargs["env"])
            return popen(*args, **kwargs)
        patch = mock.patch.object(hubmod.subprocess, "Popen", start)
        patch.start()
        self.addCleanup(patch.stop)
        s = hub.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        if limit:
            s.limit_to(limit)
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: r.bytes > 188 * 50))
        return hub, s, r, envs

    def test_nothing_without_a_limit(self):
        with mock.patch.dict(hubmod.os.environ, {"COAX_LIMIT": "480:0"}):
            _hub, s, _r, envs = self.play(None, transcode="off")
        self.assertFalse({"COAX_LIMIT", "COAX_TRANSCODE"} & set(envs[0]))
        self.assertIsNone(s.tc_preset)

    def test_a_limit_transcodes_and_outlives_every_engine(self):
        hub, s, r, envs = self.play((720, 3000), transcode="off")
        hub.switch(1, 0, "p1", "b")                      # a hand switch: no format check, the format stays
        self.assertTrue(wait_for(lambda: len(envs) == 2))
        self.assertTrue(wait_for(lambda: s.proc is not None and s.proc.poll() is None))
        s._kill(s.proc, close_stdout=False)              # and a crash
        self.assertTrue(wait_for(lambda: len(envs) == 3))
        self.assertEqual([(e["COAX_LIMIT"], e["COAX_TRANSCODE"], e.get("COAX_RESTART")) for e in envs],
                         [("720:3000", "1080p60", None), ("720:3000", "1080p60", "1"), ("720:3000", "1080p60", "1")])

    def test_the_preset_of_settings_stays(self):
        _hub, _s, _r, envs = self.play((0, 3000), transcode="720p50")
        self.assertEqual(envs[0]["COAX_TRANSCODE"], "720p50")

    def test_the_engines_lines(self):
        hub, s, _r, _envs = self.play((0, 8000), transcode="off")
        health = mock.patch.object(hub, "_health", side_effect=AssertionError("a step is not the stream's fault"))
        with health:
            for name in ("hlsloop", "tsloop"):
                s._watch("[%s stream] quality: 1080p60, 8.0 Mbps" % name)
                self.assertEqual(hub.status()[0]["transcode"]["profile"], "1080p60, 8.0 Mbps")
                s._watch("[%s stream] restarting remuxer: the viewer's connection is slow; now 480p30, 1.5 Mbps" % name)
                self.assertEqual(s.events[-1]["text"], "The viewer's connection could not keep up; now 480p30, 1.5 Mbps")
                s._watch("[%s stream] restarting remuxer: the viewer's connection is keeping up; now 540p30, 2.5 Mbps" % name)
                self.assertEqual((s.events[-1]["kind"], s.events[-1]["level"]), ("speed", "ok"))
        self.assertFalse(s.slow)


class LimitByTests(unittest.TestCase):
    """Session.limit_by itself, as h_stream calls it between the tune and the first byte."""
    def test_the_viewer_is_known_before_its_engine_starts(self):
        cfg = config([provider("p1", 2)], [channel(1, [("p1", "a")])], transcode="off")
        for limits, limit, preset in (({"home": (720, 0)}, (720, 0), "1080p60"), ({}, None, None)):
            hub = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())
            s = hub.open("uuid-1", "ip", "ua")
            self.addCleanup(s.close)
            asked = []

            def limit_of(place, own):
                asked.append((place, own, s._lock.locked()))      # a save cannot come between the look and the use
                return limits.get(place)
            s.limit_by(("home", (0, 900)), limit_of)
            self.assertEqual((s.limit, s.tc_preset, s.viewer), (limit, preset, ("home", (0, 900))))
            self.assertEqual(asked, [("home", (0, 900), True)])
            limits["home"] = (480, 0)
            hub.relimit(limit_of)                                 # before the first engine: it only has to start with it
            self.assertEqual((s.limit, s.spawns, s.limit_msg), ((480, 0), 0, None))


class RelimitTests(HubLimitTests):
    """Settings change while a stream plays."""
    AAC = {"video": "H.264 · 1280x720 · 59.94 fps · 4.1 Mbps", "audio": "AAC-LC · 48 kHz stereo · 128 kbps"}

    def play(self, limit, viewer=("home", (0, 0)), **kw):
        hub, s, r, envs = super().play(None, **kw)
        self.server = limit
        s.viewer = viewer
        s.input_fmt = dict(self.AAC)
        return hub, s, r, envs

    def limit(self, hub, limit):
        self.server = limit
        # The places as App.limit_of has them: Channels DVR and other machines at home have none.
        hub.relimit(lambda place, asked: self.server if place else None)

    def test_an_unlimited_stream_gets_a_limited_engine(self):
        for preset in ("off", "1080p60"):
            hub, s, r, envs = self.play(None, transcode=preset)
            old, lines = s.proc, hub.line_status()
            self.limit(hub, (0, 2000))
            self.assertIsNotNone(old.poll())                              # dead before the next one starts
            self.assertTrue(wait_for(lambda: len(envs) == 2))
            self.assertEqual((envs[1]["COAX_LIMIT"], envs[1]["COAX_TRANSCODE"], envs[1]["COAX_RESTART"],
                              envs[1].get("COAX_NEWSTREAM")), ("0:2000", "1080p60", "1", None))
            self.assertEqual(hub.line_status(), lines)
            self.assertFalse(r.finished.is_set())
            self.assertEqual((s.restarts, s.events[-1]["kind"]), ([], "speed"))    # not a crash

    def test_it_ends_when_the_player_would_get_other_codecs(self):
        dolby = {"audio": "Dolby Digital · 48 kHz 5.1 · 384 kbps"}
        for change, limit, extra, ends in (
                (dolby, (0, 2000), {}, True), (dolby, (0, 4000), {"transcode_dolby": True}, False),
                ({}, (0, 4000), {"transcode_dolby": True}, True), ({}, (0, 2000), {"transcode_dolby": True}, False),
                ({"video": "HEVC · 1280x720"}, (0, 2000), {}, True), ({"audio": "AAC-LC · 48 kHz 5.1"}, (0, 2000), {}, True),
                ({"audio": "HE-AAC · 48 kHz stereo"}, (0, 2000), {}, True), ({"audio": ""}, (0, 2000), {}, True)):
            hub, s, r, envs = self.play(None, transcode="off")
            hub._config().update(extra)
            s.input_fmt.update(change)
            self.limit(hub, limit)
            self.assertEqual(s.closed, ends, (change, limit))
            if ends:
                self.assertTrue(r.finished.wait(5))
                self.assertEqual(len(envs), 1)
                self.assertFalse(hub.busy_lines("p1"))                    # the app's next connection gets the line
            else:
                self.assertTrue(wait_for(lambda: len(envs) == 2))         # before the next stream is counted

    def test_it_ends_when_the_player_has_a_choice_of_tracks(self):
        """Passthrough sends every audio track, a limited engine one."""
        video = {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720, "avg_frame_rate": "60/1"}
        audio = {"codec_type": "audio", "codec_name": "aac", "profile": "LC", "sample_rate": "48000", "channels": 2}
        said = [fmtprobe.summarize([video] + [audio] * n, 10 ** 6, 2.0) for n in (1, 2)]
        self.assertTrue(streamprobe.same(*said))                 # what a Switch compares is as it was
        for lines, preset, ends in (([1], "off", False), ([2], "off", True), ([2], "1080p60", False), ([2, 1], "off", False)):
            hub, s, _r, _envs = self.play(None, transcode=preset)
            for n in lines:
                s._watch("[hlsloop stream] provider format: " + json.dumps(said[n - 1]))
            s._watch('[hlsloop stream] provider format: {"audio": "%s"}' % said[0]["audio"])     # the sound alone: the count stays
            self.limit(hub, (0, 2000))
            self.assertEqual(s.closed, ends, (lines, preset))

    def test_a_limited_engine_is_told(self):
        hub, s, r, envs = self.play((720, 0), transcode="off")
        self.limit(hub, (720, 0))
        self.assertTrue(wait_for(lambda: len(envs) == 2 and s.proc is not None))
        proc, told = s.proc, []
        with mock.patch.object(proc, "stdin", mock.Mock(write=told.append)):
            for limit in ((480, 0), (480, 0), (0, 5000), None, None, (0, 900)):
                self.limit(hub, limit)
        self.assertEqual(told, [b"480:0\n", b"0:5000\n", b"2160:0\n", b"0:900\n"])
        self.assertIs(s.proc, proc)
        s._kill(proc, close_stdout=False)
        self.assertTrue(wait_for(lambda: len(envs) == 3))
        self.assertEqual(envs[2]["COAX_LIMIT"], "0:900")

    def test_a_message_never_outlives_its_engine(self):
        """A freeze found first: the next crash is a crash, not a change by hand."""
        with mock.patch.object(hubmod, "STALL_TIMEOUT", 0.5):
            cfg = config([provider("p1", 1)], [channel(1, [("p1", "a")])])
            hub = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand("--freeze-after", "0.2"))
            s = hub.open("uuid-1", "ip", "ua")
            self.addCleanup(s.close)
            Reader(s).start()
            self.assertTrue(wait_for(lambda: s.had_video))
            s.limit_msg = s.switch_msg = "by hand"
            self.assertTrue(wait_for(lambda: s.spawns == 2))
        self.assertEqual((s.limit_msg, s.switch_msg, len(s.restarts)), (None, None, 1))

    def test_two_saves_at_once(self):
        """The second finds the unlimited engine still there, dying: only its successor can take a limit."""
        hub, s, _r, envs = self.play(None, transcode="off")
        with mock.patch.object(s, "_kill"):
            self.limit(hub, (0, 4000))
            self.limit(hub, (0, 2000))
        s._kill(s.proc, close_stdout=False)
        self.assertTrue(wait_for(lambda: len(envs) == 2))
        self.assertEqual(envs[1]["COAX_LIMIT"], "0:2000")

    def test_a_second_save_is_judged_by_what_the_player_has(self):
        """5.1 so far: the first limit keeps it, the second, before the new engine is there, would not."""
        for second, ends in (((0, 2000), True), ((0, 5000), False), (None, False)):
            for gone in (False, True):
                hub, s, _r, envs = self.play(None, transcode="off")
                hub._config()["transcode_dolby"] = True
                s.input_fmt["audio"] = "Dolby Digital · 48 kHz 5.1 · 384 kbps"
                with mock.patch.object(s, "_kill"):
                    self.limit(hub, (0, 4000))
                    self.assertFalse(s.closed)
                    proc = s.proc
                    s.proc = None if gone else proc        # between two engines
                    self.limit(hub, second)
                    s.proc = proc
                self.assertEqual(s.closed, ends, (second, gone))
                s._kill(proc, close_stdout=False)

    def test_channels_dvr_is_left_alone(self):
        hub, s, _r, envs = self.play(None, viewer=(None, (0, 0)), transcode="off")
        proc = s.proc
        self.limit(hub, (720, 0))
        self.assertIs(s.proc, proc)
        self.assertIsNone(proc.poll())

    def test_an_hls_stream_ends_when_everyone_who_reads_it_is_limited(self):
        now = hubmod.time.time()
        for viewers, ends in (({("home", (0, 0)): now}, True), ({("home", (0, 0)): now, (None, (0, 0)): now}, False),
                              ({("home", (0, 0)): now, (None, (0, 0)): now - 60}, True), ({}, False)):
            hub, s, _r, _envs = self.play(None, transcode="off")
            s.hls_last_seen, s.hls_viewers = now, viewers
            self.limit(hub, (720, 0))
            self.assertEqual(s.closed, ends, viewers)


for _name in dir(HubLimitTests):
    if _name.startswith("test_"):
        setattr(RelimitTests, _name, None)


if __name__ == "__main__":
    unittest.main()
