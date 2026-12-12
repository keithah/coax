"""Game channels in the hub: tuned by their uuid, played and failed over in their stored order, nothing borrowed,
never in config, and a game that ends never cuts a stream that is playing."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from app import config as configmod
from app import hub as hubmod
from app.sports import channels as games
from tests.fixtures.hub.support import EngineCommand, channel, config, fake_stream_url, provider

H = 3600
GAME = "900000005"


def make(cfg):
    return hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())


class Pool(unittest.TestCase):
    """A temporary data folder with one stored game channel, 6000."""

    def setUp(self):
        hubmod.RESTART_DELAY = 0.05
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(configmod, "DATA_DIR", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)
        self.cfg = config([provider("p1", 0), provider("p2", 1)], [channel(1, [("p1", "x")])])

    def store(self, streams=(("p1", "a"), ("p2", "b")), end=None):
        now = time.time()
        a = {"game_key": "espn:401", "channel_id": int(GAME), "from": now - H, "end": now + H if end is None else end, "by": "league",
             "name": "Wrexham v Bolton", "logo": "", "league": {"key": "l/efl", "name": "EFL Championship"},
             "sport": "Soccer", "teams": [{"key": "t/b", "name": "Bolton"}, {"key": "t/w", "name": "Wrexham"}],
             "start": now - 600, "stop": None, "parts": [{"key": "espn:401", "title": "", "start": now - 600}],
             "streams": [{"provider": p, "stream_id": s} for p, s in streams]}
        with open(os.path.join(configmod.DATA_DIR, games.FILE), "w", encoding="utf-8") as f:
            json.dump({"channels": {"6000": a}, "notified": {}, "next_id": int(GAME) + 1}, f)


class GameChannelHubTest(Pool):

    def test_game_channel_tunes_and_fails_over_in_its_stored_order(self):
        self.store()
        h = make(self.cfg)
        s, full = h.tune("game-6000", "ip", "ua")
        self.assertFalse(full)
        self.addCleanup(s.close)
        self.assertEqual((s.channel_id, s.provider_id, s.stream_id), (GAME, "p1", "a"))
        self.assertEqual(h.backup_urls(GAME), ["fake://p1/l1/a", "fake://p2/l1/b"])
        st = h.status()[0]
        self.assertEqual(st["game"]["league"]["name"], "EFL Championship")
        self.assertEqual([f["stream_id"] for f in st["feeds"]], ["a", "b"])
        self.assertEqual(st["stream_no"], 1)

    def test_a_tune_before_the_start_says_so_once_in_words_no_rule_matches(self):
        self.store()
        h = make(self.cfg)
        with self.assertNoLogs("coax.hub", "WARNING"), self.assertLogs("coax.hub", "INFO") as logs:
            s, _ = h.tune("game-6000", "ip", "ua")      # started 10 minutes ago: nothing said
            s.close()
        self.assertFalse([m for m in logs.output if "game starts at" in m])
        start = time.time() + 600
        with open(games.path(), encoding="utf-8") as f:
            data = json.load(f)
        data["channels"]["6000"]["start"] = start
        with open(games.path(), "w", encoding="utf-8") as f:
            json.dump(data, f)
        with self.assertLogs("coax.hub", "INFO") as logs:
            s, _ = h.tune("game-6000", "ip", "ua")
            s.close()
        line = "[Wrexham v Bolton] game starts at %s; its stream may not be up yet" % hubmod._clock(self.cfg, start)
        self.assertEqual([r.getMessage() for r in logs.records if "game starts at" in r.getMessage()], [line])
        self.assertRegex(line, r"game starts at \d\d:\d\d; ")
        self.assertFalse([p.pattern for p, _ in hubmod.PROBLEMS if p.search(line)]
                         + [r[0].pattern for r in hubmod.EVENT_RULES if r[0].search(line)])

    def test_game_channel_borrows_nothing(self):
        self.store()
        h = make(self.cfg)
        with mock.patch("app.guide.events.borrowed", side_effect=AssertionError("asked")):
            s, _ = h.tune("game-6000", "ip", "ua")
            self.addCleanup(s.close)
            self.assertEqual(len(h.backup_urls(GAME)), 2)
            h.status()
            h.check_lent(s)

    def test_switch_moves_a_game_channel_to_another_of_its_streams(self):
        self.store()
        h = make(self.cfg)
        s, _ = h.tune("game-6000", "ip", "ua")
        self.addCleanup(s.close)
        h.switch(GAME, 0, "p2", "b")
        self.assertEqual((s.provider_id, s.stream_id), ("p2", "b"))
        with self.assertRaises(LookupError):
            h.switch(GAME, 0, "p1", "x")      # channel 1's stream, not this game's

    def test_ended_or_unknown_game_fails_at_once(self):
        self.store(end=time.time() - 1)
        h = make(self.cfg)
        self.assertEqual(h.tune("game-6000", "ip", "ua"), (None, False))
        self.assertEqual(h.tune("game-6001", "ip", "ua"), (None, False))

    def test_game_without_streams_is_a_channel_with_nothing_to_play(self):
        self.store(streams=())
        self.assertEqual(make(self.cfg).tune("game-6000", "ip", "ua"), (None, False))

    def test_a_game_that_ends_mid_stream_keeps_playing_until_the_viewer_leaves(self):
        self.store()
        h = make(self.cfg)
        s, _ = h.tune("game-6000", "ip", "ua")
        self.addCleanup(s.close)
        self.store(end=time.time() - 1)
        st = h.status()
        self.assertEqual(len(st), 1)
        self.assertFalse(s.closed)
        self.assertEqual(st[0]["game"]["league"]["name"], "EFL Championship")
        self.assertEqual(st[0]["feeds"], [])
        self.assertEqual(h.backup_urls(GAME), [])
        h.check_lent(s)
        self.assertFalse(s.closed)
        self.assertEqual(h.tune("game-6000", "ip", "ua"), (None, False))   # the next tune fails

    def test_config_channel_never_reads_the_game_pool(self):
        self.store()
        h = make(self.cfg)
        with mock.patch.object(games, "find", side_effect=AssertionError("read")):
            s = h.open("uuid-1", "ip", "ua")
            self.addCleanup(s.close)
            h.status()
            self.assertEqual(hubmod.channel_of(self.cfg, id=1)["uuid"], "uuid-1")
        self.assertIsNone(hubmod.channel_of(self.cfg, uuid="uuid-9"))
        self.assertIsNone(hubmod.channel_of(self.cfg, id=7))
        self.assertEqual(hubmod.channel_of(self.cfg, id=int(GAME))["uuid"], "game-6000")


class Writes:
    """A config store that counts writes: a game channel never causes one."""

    def __init__(self, cfg):
        self.cfg, self.writes = cfg, 0

    def get(self):
        return self.cfg

    def update(self, mutate):
        self.writes += 1
        return mutate(self.cfg)


class GameChannelStandbyTest(Pool):
    def health(self):
        from app import feedhealth
        st = Writes(self.cfg)
        return st, feedhealth.FeedHealth(st, configmod.DATA_DIR)

    def test_block_applies_under_the_game_id_with_no_config_write(self):
        self.store()
        st, health = self.health()
        now = time.time()
        health.problem(GAME, ("p1", "a"), "placeholder", now=now)
        self.assertTrue(health.is_blocked(GAME, ("p1", "a"), now))
        self.assertFalse(health.is_blocked("900000006", ("p1", "a"), now))
        note = health.list()["items"][0]
        self.assertEqual((note["channel_id"], note["kind"], note["undo"]), (GAME, "blocked", None))
        self.assertEqual(note["channel"], "Wrexham v Bolton")
        self.assertEqual(st.writes, 0)

    def test_one_stream_game_is_never_blocked(self):
        self.store(streams=(("p1", "a"),))
        _st, health = self.health()
        now = time.time()
        health.problem(GAME, ("p1", "a"), "placeholder", now=now)
        self.assertFalse(health.is_blocked(GAME, ("p1", "a"), now))

    def test_never_promoted(self):
        self.store()
        st, health = self.health()
        now = time.time()
        health.problem(GAME, ("p1", "a"), "dead", now=now)
        health.switched(GAME, ("p1", "a"), ("p2", "b"), now=now + 1)
        health.good(GAME, ("p2", "b"), 15, now=now + 900)
        health.verified(GAME, ("p2", "b"), now=now + 901)
        self.assertEqual(st.writes, 0)
        self.assertEqual(health.list()["items"], [])


class GameChannelRoutesTest(Pool):
    """Switch and Unblock reach the hub with a game channel's id, Disable is refused, the engine routes find it."""

    def setUp(self):
        super().setUp()
        from tests import test_server_api as api
        harness = api.ApiTestCase("run")
        harness.setUp()
        self.addCleanup(harness.tearDown)
        self.api = harness
        calls = self.calls = []

        class Hub(api.StubHub):
            def switch(self, cid, inst, pid, sid):
                calls.append(("switch", cid, inst, pid, sid))
                return "ok"

            def unblock(self, cid, pid, sid):
                calls.append(("unblock", cid, pid, sid))
        harness.app.hub = Hub(harness.store.get)

    def test_switch_and_unblock_take_a_game_id(self):
        body = {"instance": 0, "provider": "p1", "stream_id": "a"}
        for path in ("/api/channels/%s/switch" % GAME, "/api/channels/%s/unblock" % GAME):
            status, data, _ = self.api.request("POST", path, body)
            self.assertEqual(status, 200, data)
        self.assertEqual(self.calls, [("switch", int(GAME), 0, "p1", "a"), ("unblock", int(GAME), "p1", "a")])

    def test_disable_is_refused_for_a_game_channel(self):
        self.store()
        status, _, _ = self.api.request("POST", "/api/channels/%s/feed" % GAME,
                                        {"provider": "p1", "stream_id": "a", "disabled": True})
        self.assertEqual(status, 404)

    def test_engine_routes_resolve_a_game_channel(self):
        # What hlsloop/tsloop ask by channel id: its backups, and its uuid (resume state, recording extension).
        self.store()
        status, data, _ = self.api.request("GET", "/internal/channels/%s" % GAME)
        self.assertEqual((status, data["uuid"], data["number"]), (200, "game-6000", "6000"))
        status, data, _ = self.api.request("GET", "/internal/channels/%s/streams" % GAME)
        self.assertEqual((status, data), (200, [{"url": "http://backup/%s" % GAME}]))
        self.store(end=time.time() - 1)
        status, _, _ = self.api.request("GET", "/internal/channels/%s" % GAME)
        self.assertEqual(status, 404)

class GameChannelCardTest(unittest.TestCase):
    """The Status card of a game channel: its game, the source playing, the count; no drag, no Disable."""

    def test_card(self):
        import re
        from tests.test_ui_pages import NODE, run, source
        if not NODE:
            self.skipTest("node is not installed")
        js = source("status.js")
        fns = "".join(re.search(r"^function %s\(.*?^}\n" % n, js, re.S | re.M).group(0) for n in ("gameHtml", "feedsHtml"))
        stubs = "const esc = (s) => String(s); const icon = () => ''; const timeLeft = () => '';"
        feeds = [{"provider": "p1", "provider_name": "Fast", "stream_id": "a", "name": "US: CBS", "playing": True},
                 {"provider": "p2", "provider_name": "IPTV", "stream_id": "b", "name": "EVENT 07"}]
        game = {"start": 1, "league": {"name": "NFL"}, "teams": []}
        x = {"channel_id": GAME, "game": game, "feeds": feeds}
        plain = {"channel_id": 1, "feeds": feeds}
        ended = {"channel_id": GAME, "game": game, "feeds": []}
        got = run(stubs + fns + "console.log(JSON.stringify([%s].map((x) => [gameHtml(x), feedsHtml(x)])))"
                  % ", ".join(json.dumps(v) for v in (x, plain, ended)))
        self.assertIn("NFL · Started ", got[0][0])
        self.assertIn("2 sources", got[0][0])
        self.assertIn("Playing US: CBS · Fast", got[0][0])
        self.assertNotIn("data-feed-off", got[0][1])
        self.assertNotIn("data-feed-drag", got[0][1])
        self.assertIn("data-feed-switch", got[0][1])
        self.assertEqual(got[1][0], "")
        self.assertIn("data-feed-off", got[1][1])
        self.assertIn("data-feed-drag", got[1][1])
        self.assertIn("Game over", got[2][0])


if __name__ == "__main__":
    unittest.main()
