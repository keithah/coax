"""Game channels (app.sports.channels) in the outputs: the M3U, HDHomeRun, Xtream Codes, the lineup XMLTV and the
Channels DVR sync. The stored pool is written directly; the planner has its own tests (test_sports_channels)."""

import datetime
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from app import config as configmod
from app import hdhr
from app.guide import events, output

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
            # each stored game carries its own numeric channel id (channels.FIRST_ID up), as plan() writes it
            json.dump({"channels": {n.removeprefix("n"): {"channel_id": 900000000 + i, **a}
                                    for i, (n, a) in enumerate(numbers.items())}, "notified": {}}, f)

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

    def test_xmltv_upcoming_then_the_game(self):
        from app.guide import xmltv
        start = int(NOW // 60 * 60) + H
        self.store(n6000=assignment(start=start))
        chans, programs = xmltv.game_entries(config(), "main")
        self.assertEqual([(c.get("id"), c.findtext("display-name"), c.find("icon").get("src")) for c in chans],
                         [("coax-game-6000", "Home v Away", "http://logo/home.png")])
        soon, match = programs
        self.assertEqual({p.get("channel") for p in programs}, {"coax-game-6000"})
        self.assertEqual((soon.findtext("title"), soon.findtext("sub-title")), ("Premier League", "Home v Away"))
        local = datetime.datetime.fromtimestamp(start, events._zone(config())).strftime("%a %b %-d, %-I:%M %p")
        self.assertEqual(soon.findtext("desc"), "Starts %s. The stream opens at the start; until then this channel "
                         "may show nothing. Home v Away, Premier League." % local)
        self.assertEqual(soon.get("stop"), match.get("start"))
        self.assertEqual((match.findtext("title"), match.findtext("sub-title")), ("Premier League", "Home v Away"))
        self.assertEqual([c.text for c in match.findall("category")], ["Sports event", "Soccer"])
        self.assertEqual(match.find("icon").get("src"), "http://logo/home.png")
        stamp = lambda t: time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(t))  # noqa: E731
        self.assertEqual((soon.get("start"), match.get("start"), match.get("stop")),
                         (stamp(start - 24 * H), stamp(start), stamp(start + 3 * H)))
        self.assertEqual(xmltv.game_entries(config(guide="gracenote"), "main"), ([], []))

    def test_full_refresh_writes_the_game_channels(self):
        from tests.test_guide_xmltv import XmltvTestBase, make_config
        from app.guide import xmltv
        self.store(n6000=assignment())
        base = XmltvTestBase("run")
        base.setUp()
        self.addCleanup(base.doCleanups)
        base.run_refresh(base.default_mapping(), make_config())
        with open(xmltv.guide_path("main"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn('<channel id="coax-game-6000">', text)
        self.assertEqual(text.count('channel="coax-game-6000"'), 2)

    def test_xmltv_fight_card_parts_are_programs(self):
        from app.guide import xmltv
        start = int(NOW // 60 * 60) + H
        parts = [{"key": "c:1", "title": "UFC 300: Prelims", "start": start, "stop": None},
                 {"key": "c:2", "title": "UFC 300: Main Card", "start": start + 2 * H, "stop": None}]
        self.store(n6000=assignment("c:1", start=start, teams=(), parts=parts))
        _chans, programs = xmltv.game_entries(config(), "main")
        self.assertEqual([(p.findtext("sub-title"), p.findtext("episode-num")) for p in programs[1:]],
                         [("UFC 300: Prelims", "episode/c:1"), ("UFC 300: Main Card", "episode/c:2")])
        self.assertEqual(programs[1].get("stop"), programs[2].get("start"))

    def test_events_rewrite_replaces_the_game_channels(self):
        from app import guide
        from app.guide import xmltv
        with tempfile.TemporaryDirectory() as cache, mock.patch.object(guide, "CACHE_DIR", cache):
            path = xmltv.guide_path("main")
            with open(path, "w", encoding="utf-8") as f:
                f.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv><channel id="coax-1"/>'
                        '<channel id="coax-game-6001"/><programme channel="coax-game-6001" start="x" stop="y"/>'
                        '<programme channel="coax-1" start="x" stop="y"/></tv>\n')
            self.store(n6000=assignment())
            self.assertTrue(xmltv.refresh_events(config())["lineups"]["main"]["ok"])
            with open(path, encoding="utf-8") as f:
                text = f.read()
        self.assertNotIn("coax-game-6001", text)
        self.assertIn('<channel id="coax-1" />', text)
        self.assertEqual(text.count('channel="coax-game-6000"'), 2)


class GameDvrSync(unittest.TestCase):
    """A game channel coming or going reloads the DVR source and downloads the lineup's rewritten guide, the tick
    included, and never asks for a whole-guide refresh."""

    REFRESH = ("POST", "/providers/m3u/sources/coaxcable/refresh")
    FORCE = ("PUT", "/dvr/guide?force=true")
    DOWNLOAD = ("PUT", "/dvr/lineups/X-coaxcable")

    def setUp(self):
        from app import channels_dvr as dvr
        from tests.test_dvr import FakeDvr, make_config
        self.fake = FakeDvr()
        self.addCleanup(self.fake.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.timers = []     # (delay, function) of each check the syncer set for later; never run by a clock here
        timer = lambda delay, fn: self.timers.append((delay, fn)) or mock.Mock()
        for patch in (mock.patch.object(configmod, "DATA_DIR", tmp.name), mock.patch.object(dvr, "LOOKUP_DELAY", 0),
                      mock.patch.object(dvr.threading, "Timer", timer)):
            patch.start()
            self.addCleanup(patch.stop)
        self.store = configmod.ConfigStore(os.path.join(tmp.name, "config.json"))
        cfg = make_config(self.fake.url)
        cfg["lineups"][0]["dvr"] = {"numbering": "ignore", "start_number": "1"}   # place numbers move: still no refresh
        configmod.atomic_write(self.store.path, json.dumps(cfg).encode())
        self.store.load()
        self.events_calls = []
        self.syncer = dvr.Syncer(self.store, xmltv_refresh=lambda c: None, events_refresh=self.events_calls.append,
                                 start=False, resolve=lambda c: None, collections_sync=lambda s: {"ok": True})
        GameOutputs.store(self, n6000=assignment("espn:1", start=NOW + H), n6001=assignment("espn:2", start=NOW + 2 * H))
        self.syncer.add("cable", {"guide": "gracenote_xmltv"})
        self.fake.requests.clear()

    def test_a_game_channel_ending_on_the_tick(self):
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.calls(), [])        # nothing changed
        with mock.patch("app.sports.channels.time.time", return_value=NOW + 4 * H + 1):   # 6000 ended, no plan run
            self.syncer.sync_all(tick=True)
        calls = self.fake.calls()
        self.assertIn(self.REFRESH, calls)
        self.assertIn(self.DOWNLOAD, calls)
        self.assertNotIn(self.FORCE, calls)
        self.assertEqual(len(self.events_calls), 1)

    def test_a_game_channel_coming(self):
        GameOutputs.store(self, n6000=assignment("espn:1", start=NOW + H), n6001=assignment("espn:2", start=NOW + 2 * H),
                          n6002=assignment("espn:3", start=NOW + 3 * H))
        self.syncer.sync_all(tick=True)
        calls = self.fake.calls()
        self.assertIn(self.REFRESH, calls)
        self.assertIn(self.DOWNLOAD, calls)
        self.assertNotIn(self.FORCE, calls)

    CHANNELS = ("GET", "/devices/M3U-coaxcable/channels")
    LISTED = [{"ID": "coax-1"}, {"ID": "coax-game-6000"}, {"ID": "coax-game-6001"}]

    def come(self):
        """A third game channel comes; the XMLTV rewrite is recorded among the DVR's requests."""
        self.syncer.events_refresh = lambda c: self.fake.requests.append(("XMLTV", "", None, None))
        GameOutputs.store(self, n6000=assignment("espn:1", start=NOW + H), n6001=assignment("espn:2", start=NOW + 2 * H),
                          n6002=assignment("espn:3", start=NOW + 3 * H))
        self.syncer.sync_all()
        calls = self.fake.calls()
        self.fake.requests.clear()
        return calls

    def test_the_guide_is_written_then_the_source_reloaded_and_known_before_the_download(self):
        # the reload answers before Channels DVR has the new channel: the download waits until it lists it
        self.fake.device_channels["M3U-coaxcable"] = [self.LISTED, self.LISTED + [{"ID": "coax-game-6002"}]]
        self.assertEqual(self.come(), [("XMLTV", ""), self.REFRESH, self.CHANNELS, self.CHANNELS,
                                       ("GET", "/dvr/lineups"), self.DOWNLOAD])

    def test_a_dvr_that_never_lists_the_channel_still_gets_the_download(self):
        self.fake.device_channels["M3U-coaxcable"] = [self.LISTED]
        calls = self.come()
        self.assertEqual(calls.count(self.CHANNELS), 5)
        self.assertEqual(calls[-1], self.DOWNLOAD)

    def guide_calls(self):
        return [c for c in self.fake.calls() if c[1].startswith("/devices/M3U-coaxcable/guide?")]

    def test_programs_still_missing_at_the_next_tick_are_downloaded_once_more_and_only_once(self):
        self.come()
        airing = [{"Source": "xmltv", "Time": NOW, "Title": "EFL"}]
        self.fake.device_guide["M3U-coaxcable"] = [
            {"Channel": {"ChannelID": "coax-game-6000"}, "Airings": airing},
            {"Channel": {"ChannelID": "coax-game-6002"}, "Airings": [{"Source": "placeholder", "Time": NOW}]}]
        self.syncer.sync_all()                       # not the tick: nothing is asked yet
        self.assertEqual(self.fake.calls(), [])
        self.syncer.sync_all(tick=True)
        self.assertEqual(len(self.guide_calls()), 1)
        self.assertEqual(self.fake.calls()[-1], self.DOWNLOAD)
        self.assertNotIn(self.REFRESH, self.fake.calls())
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)              # still missing: never asked again
        self.assertEqual(self.fake.calls(), [])

    def test_programs_missing_a_minute_later_are_downloaded_once_more_before_the_tick(self):
        self.come()
        self.assertEqual([delay for delay, _fn in self.timers], [60])
        self.fake.device_guide["M3U-coaxcable"] = [
            {"Channel": {"ChannelID": "coax-game-6002"}, "Airings": [{"Source": "placeholder", "Time": NOW}]}]
        self.timers[0][1]()                          # the minute is up
        self.assertEqual(self.fake.calls()[-1], self.DOWNLOAD)
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)              # the tick has nothing left to check
        self.assertEqual(self.fake.calls(), [])

    def test_programs_there_at_the_next_tick_ask_nothing_more(self):
        self.come()
        self.fake.device_guide["M3U-coaxcable"] = [
            {"Channel": {"ChannelID": "coax-game-6002"}, "Airings": [{"Source": "xmltv", "Time": NOW, "Title": "EFL"}]}]
        self.syncer.sync_all(tick=True)
        self.assertEqual(len(self.guide_calls()), 1)
        self.assertNotIn(self.DOWNLOAD, self.fake.calls())


if __name__ == "__main__":
    unittest.main()
