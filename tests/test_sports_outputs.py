"""Game channels (app.sports.channels) in the outputs: the M3U, HDHomeRun, Xtream Codes, the lineup XMLTV and the
Channels DVR sync. The stored pool is written directly; the planner has its own tests (test_sports_channels)."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from app import config as configmod
from app import hdhr
from app.guide import output

NOW = time.time()
H = 3600


def assignment(key="espn:1", start=None, teams=("Away", "Home"), parts=None, streams=None):
    start = NOW + H if start is None else start
    return {"game_key": key, "from": start - 24 * H, "end": start + 3 * H, "by": "league",
            "name": "%s v %s" % (teams[1], teams[0]) if teams else "UFC 300", "logo": "http://logo/home.png",
            "league": {"key": "l/epl", "name": "Premier League"}, "sport": "Unamerican Football",
            "teams": [{"key": "t/%s" % t, "name": t, "logo": ""} for t in teams],
            "start": start, "stop": None,
            "parts": parts or [{"key": key, "title": "", "start": start, "stop": None}],
            "streams": streams if streams is not None else [{"provider": "p1", "stream_id": "11"}]}


def config(guide="xmltv", **lineup):
    cfg = configmod.default_config()
    cfg["server"]["base_url"] = "http://coax:7780"
    cfg["providers"] = [{"id": "p1", "name": "P1", "type": "m3u"}]
    for cid, name, number in ((1, "One", "5"), (2, "Two", "6000")):
        ch = configmod.default_channel()
        ch.update({"id": cid, "uuid": "u%d" % cid, "name": name, "number": number, "group": "News",
                   "streams": [{"provider": "p1", "stream_id": str(cid)}]})
        cfg["channels"].append(ch)
    cfg["lineups"] = [dict({"id": "main", "name": "Main", "guide": guide, "channels": [1, 2]}, **lineup)]
    return cfg


class GameOutputs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(configmod, "DATA_DIR", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)

    def store(self, **numbers):
        with open(os.path.join(configmod.DATA_DIR, "sports-channels.json"), "w", encoding="utf-8") as f:
            json.dump({"channels": {n.removeprefix("n"): a for n, a in numbers.items()}, "notified": {}}, f)

    def test_m3u_lists_game_channels_after_the_lineup_with_fixed_ids_and_numbers(self):
        self.store(n6000=assignment(), n6001=assignment("espn:2", start=NOW + 30 * H))   # 6001 not due yet
        cfg = config(start_number=100, guide="both")
        text = output.m3u(cfg, "main")
        lines = text.splitlines()
        self.assertEqual(len(lines), 1 + 2 * 3)
        self.assertIn('channel-id="coax-game-6000" tvg-id="coax-game-6000"', lines[5])
        self.assertIn('channel-number="6000"', lines[5])          # not 102: no start number
        self.assertIn('group-title="Sports"', lines[5])
        self.assertNotIn("tvc-guide-stationid", lines[5])
        self.assertTrue(lines[5].endswith(",Home v Away"))
        self.assertEqual(lines[6], "http://coax:7780/stream/game-6000.ts")
        self.assertIn('channel-number="100"', lines[1])

    def test_game_channel_never_plays_a_tuner_directly(self):
        self.store(n6000=assignment())
        cfg = config()
        cfg["providers"] = [{"id": "p1", "name": "Tuner", "type": "hdhomerun"}]
        self.assertEqual(output.m3u(cfg, "main").splitlines()[-1], "http://coax:7780/stream/game-6000.ts")

    def test_which_lineups_carry_game_channels(self):
        self.store(n6000=assignment())
        for guide, on, listed in (("xmltv", True, True), ("both", True, True), ("per-channel", True, True),
                                  ("gracenote", True, False), ("xmltv", False, False)):
            cfg = config(guide=guide, enabled=on)
            ids = [ch.get("game_number") for ch, _n, _name in output.numbered(cfg, "main")]
            self.assertEqual(6000 in ids, listed, (guide, on))

    def test_game_channel_ends_at_its_end(self):
        self.store(n6000=assignment(start=NOW - 3 * H - 1))    # end passed: hidden with no plan run
        self.assertNotIn("coax-game-6000", output.m3u(config(), "main"))

    def test_collections_leave_game_channels_out(self):
        self.store(n6000=assignment())
        cfg = config()
        self.assertEqual([ch["id"] for ch, _g in output.grouped(cfg, "main")], [1, 2])
        self.assertEqual([ch["id"] for ch in output.listed_channels(cfg, "main")], [1, 2])

    def test_a_sports_failure_keeps_the_playlist(self):
        self.store(n6000=assignment())
        with mock.patch("app.sports.channels.channels", side_effect=RuntimeError("boom")), \
                self.assertLogs("coax.guide.output", "ERROR"):
            self.assertEqual(len(output.numbered(config(), "main")), 2)

    def test_hdhr_keeps_game_numbers_and_moves_a_lineup_channel_off_them(self):
        self.store(n6000=assignment())
        rows = hdhr.lineup_json(config(), "main", "http://coax:7780")
        self.assertEqual([(r["GuideNumber"], r["URL"]) for r in rows],
                         [("5", "http://coax:7780/stream/u1.ts"), ("6001", "http://coax:7780/stream/u2.ts"),
                          ("6000", "http://coax:7780/stream/game-6000.ts")])

    def test_tv_lineup_numbers_skip_the_game_pool(self):
        self.store(n6000=assignment())
        cfg = config(number_lineup="X-1")
        numbers = {"stations": {"s1": "5500"}}     # block_start: 6000, the game pool's first number
        with mock.patch("app.guide.gracenote.lineup_numbers", return_value=numbers), \
                mock.patch("app.guide.gracenote.cached_matcher", return_value=None), \
                mock.patch("app.guide.gracenote.number_for", return_value=""), \
                mock.patch("app.guide.gracenote.number_by_name", return_value=""), \
                mock.patch("app.guide.gracenote.number_near", return_value=""):
            rows = output.numbered(cfg, "main")
        self.assertEqual([n for _ch, n, _name in rows], ["6300", "6301", "6000"])

    def test_xtream_codes_lists_and_finds_game_channels(self):
        from app import xcapi
        self.store(n6000=assignment())
        cfg = config()
        cfg["lineups"].append({"id": "two", "name": "Two", "guide": "xmltv", "channels": [1]})   # listed once
        streams = xcapi.live_streams(cfg)
        game = streams[-1]
        self.assertEqual(len(streams), 3)
        self.assertEqual((game["num"], game["stream_id"], game["epg_channel_id"], game["name"]),
                         (6000, 2_000_006_000, "coax-game-6000", "Home v Away"))
        self.assertEqual(streams[1]["num"], 6001)      # the lineup channel on 6000 moves, the game channel never
        self.assertEqual(xcapi.find(cfg, "2000006000")["uuid"], "game-6000")
        self.assertIsNone(xcapi.find(cfg, "2000006001"))
        self.assertEqual(xcapi.find(cfg, "1")["uuid"], "u1")
        text = xcapi.m3u_plus(cfg, "http://coax:7780", "u", "p")
        self.assertIn('tvg-id="coax-game-6000"', text)
        self.assertIn('tvg-chno="6000"', text)
        self.assertTrue(text.rstrip().endswith("/live/u/p/2000006000.ts"))
        cfg["lineups"] = [dict(lu, guide="gracenote") for lu in cfg["lineups"]]
        self.assertIsNone(xcapi.find(cfg, "2000006000"))       # in no lineup's playlist


if __name__ == "__main__":
    unittest.main()
