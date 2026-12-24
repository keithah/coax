"""Which requests a quality limit holds (app/server.py), what the hub gives the engine, and the config."""
import contextlib
import unittest
from unittest import mock

from app import config as configmod
from app import hub as hubmod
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
            limit = None

            def limit_to(self, limit):
                self.limit = limit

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


if __name__ == "__main__":
    unittest.main()
