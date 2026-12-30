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
        self.assertIn('group-title="Sports Events"', lines[5])
        self.assertNotIn("tvc-guide-stationid", lines[5])
        self.assertTrue(lines[5].endswith(",Home v Away"))
        self.assertEqual(lines[6], "http://coax:7780/stream/game-6000.ts")
        self.assertIn('channel-number="100"', lines[1])

    def test_an_ordinary_channel_in_the_pool_keeps_one_number_as_games_come_and_go(self):
        # It read 6000 with no game live, 6600 while a game held 6000: every change a renumber in Channels DVR.
        cfg = config()
        cfg["sports"]["guide"] = [{"kind": "league", "key": "l/epl"}]
        number = lambda: {str(ch.get("id")): n for ch, n, _ in output.numbered(cfg, "main")}["2"]
        idle = number()
        self.store(n6000=assignment())
        self.assertEqual((idle, number()), ("6600", "6600"))
        cfg["sports"]["guide"] = []                    # nothing followed: no game channels, nothing moves
        self.store()
        self.assertEqual(number(), "6000")

    def test_an_ordinary_channel_on_a_held_game_number_moves(self):
        # Channel 2's own number is 6000 and a live game holds 6000: in the M3U the ordinary channel moves
        # above the pool and the game channel keeps 6000 (Channels DVR keys programs by number, so
        # a shared number files the game on the wrong channel). (Dec 2026 review)
        self.store(n6000=assignment())
        cfg = config()                                 # no start_number: channels keep their own numbers (5, 6000)
        rows = output.numbered(cfg, "main")
        by_id = {str(ch.get("id")): n for ch, n, _name in rows}
        self.assertEqual(by_id["1"], "5")
        self.assertNotEqual(by_id["2"], "6000")
        games = [n for ch, n, _name in rows if output.is_game(ch)]
        self.assertEqual(games, ["6000"])
        numbers = [n for _ch, n, _name in rows if n]
        self.assertEqual(len(numbers), len(set(numbers)))     # no shared number anywhere in the playlist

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
                         [("5", "http://coax:7780/stream/u1.ts"), ("6600", "http://coax:7780/stream/u2.ts"),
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
        self.assertEqual([n for _ch, n, _name in rows], ["6600", "6601", "6000"])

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
        self.assertEqual(streams[1]["num"], 6600)      # the lineup channel on 6000 moves above the pool, the game channel never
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
        # the Upcoming row says when the game starts (countdown and clock), not just the league
        local = datetime.datetime.fromtimestamp(start, events._zone(config())).strftime("%a %b %-d, %-I:%M %p")
        self.assertTrue(soon.findtext("title").startswith("EPL - Home v Away · Starts in "))
        self.assertIn(local, soon.findtext("title"))
        self.assertEqual(soon.findtext("sub-title"), "Home v Away")
        self.assertEqual(soon.findtext("desc"), "Starts %s. The stream opens at the start; until then this channel "
                         "may show nothing. Home v Away, Premier League." % local)
        self.assertEqual(soon.get("stop"), match.get("start"))
        # The game keeps its matchup title. Channels DVR also uses the subtitle in the sports grid.
        self.assertEqual((match.findtext("title"), match.findtext("sub-title")), ("Home v Away", "Home v Away"))
        self.assertEqual(match.findtext("desc"), "Home v Away, Premier League.")
        self.assertEqual([c.text for c in match.findall("category")], ["Sports event", "Soccer"])
        self.assertEqual(match.find("icon").get("src"), "http://logo/home.png")
        stamp = lambda t: time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(t))  # noqa: E731
        self.assertEqual((soon.get("start"), match.get("start"), match.get("stop")),
                         (stamp(start - 24 * H), stamp(start), stamp(start + 3 * H)))
        self.assertEqual(xmltv.game_entries(config(guide="gracenote"), "main"), ([], []))
        # direct_hls on a lineup with no HLS-served channel: no HLS part exists, so it is a plain
        # MPEG-TS source and carries the game channels in that part (only a single all-HLS source,
        # lineup_direct_hls, excludes them: a game channel has no HLS address there)
        direct = config()
        direct["lineups"] = [dict(lu, direct_hls=True) for lu in direct["lineups"]]
        chans, programs = xmltv.game_entries(direct, "main")
        self.assertEqual([c.get("id") for c in chans], ["coax-game-6000"])
        self.assertTrue(programs)

    def test_xmltv_grid_names_each_game_across_sports(self):
        from app.guide import xmltv
        hockey = assignment("espn:1", teams=("Tampa Bay Lightning", "Toronto Maple Leafs"))
        hockey.update(sport="Hockey", league={"name": "National Hockey League"})
        football = assignment("espn:2", teams=("Buffalo Bills", "Philadelphia Eagles"))
        football.update(sport="American Football", league={"name": "National Football League"})
        # A schedule may name both sides in the event title even when one or both team records are missing.
        basketball = assignment("espn:3", teams=("Brooklyn Nets", "Boston Celtics"))
        basketball.update(sport="Basketball", league={"name": "National Basketball Association"},
                          teams=basketball["teams"][:1], name="Brooklyn Nets at Boston Celtics")
        race = assignment("justwatch:4", teams=())
        race.update(sport="Motorsport", league={"name": "Formula 1"}, name="Miami Grand Prix Qualifying")
        self.store(n6019=hockey, n6021=football, n6023=basketball, n6024=race)
        _, programs = xmltv.game_entries(config(), "main")
        self.assertEqual({p.get("channel"): p.findtext("sub-title") for p in programs if p.find("live") is not None},
                         {"coax-game-6019": "Toronto Maple Leafs v Tampa Bay Lightning",
                          "coax-game-6021": "Philadelphia Eagles v Buffalo Bills",
                          "coax-game-6023": "Brooklyn Nets at Boston Celtics",
                          "coax-game-6024": "Miami Grand Prix Qualifying"})

    def test_dvr_snapshot_tracks_sport_and_participants_even_with_a_fixed_title(self):
        from app import channels_dvr
        card = assignment(teams=())
        card["info"] = {"desc": "Ada vs Bea"}

        def snapshot():
            self.store(n6000=card)
            return channels_dvr._snapshot(config(), "main", output.m3u)["games"]

        original = snapshot()
        card["sport"] = "Combat"
        corrected = snapshot()
        self.assertNotEqual(original, corrected)
        card["teams"] = [{"name": "Cal"}, {"name": "Don"}]
        self.assertNotEqual(corrected, snapshot())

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

    def test_whole_card_keeps_its_channel_through_the_late_bouts(self):
        from app.guide import xmltv
        from app.sports import channels
        start = 1797717600   # Dec 19, 2026 22:00 UTC. The main PPV starts at 01:00 UTC.
        during = start + 5 * H + 6 * 60
        cfg = config()
        cfg["sports"]["guide"] = [{"kind": "league", "key": "l/box"}]
        card = {"key": "fight", "sport": "Combat", "league_key": "l/box", "league": {"name": "Boxing"},
                "start": start, "main_start": start + 3 * H, "stop": None, "title": "Devin Haney vs Liam Paro", "teams": [],
                "sources": [{"provider": "p1", "stream_id": "11", "name": "Haney vs. Paro"}]}
        with mock.patch("app.guide.xmltv.refresh_events"):
            first = channels.plan(cfg, start, games=[card])["6000"]
            # A refresh at 03:06 and then a missing schedule must keep the same tune.
            for games in ([card], []):
                plan = channels.plan(cfg, during, games=games)
                self.assertIn("6000", plan)
                self.assertEqual(plan["6000"]["channel_id"], first["channel_id"])
                self.assertEqual(plan["6000"]["streams"], [{"provider": "p1", "stream_id": "11"}])
            with mock.patch("time.time", return_value=during):
                self.assertIn("/stream/game-6000.ts", output.m3u(cfg, "main"))
                _, programs = xmltv.game_entries(cfg, "main")
                self.assertEqual((programs[-1].get("start"), programs[-1].get("stop")),
                                 ("20261219220000 +0000", "20261220050000 +0000"))
            self.assertTrue(channels.find(uuid="game-6000", now=start + 7 * H - 1))
            self.assertFalse(channels.find(uuid="game-6000", now=start + 7 * H))
            self.assertEqual(channels.plan(cfg, start + 7 * H, games=[card]), {})

    def test_xmltv_fight_card_parts_are_programs(self):
        from app.guide import xmltv
        start = int(NOW // 60 * 60) + H
        parts = [{"key": "c:1", "title": "UFC 300: Prelims", "start": start, "stop": None},
                 {"key": "c:2", "title": "UFC 300: Main Card", "start": start + 2 * H, "stop": None}]
        self.store(n6000=assignment("c:1", start=start, teams=(), parts=parts))
        _chans, programs = xmltv.game_entries(config(), "main")
        # Each part keeps its own title in the subtitle so the grid distinguishes the prelims from the main card.
        self.assertEqual([(p.findtext("title"), p.findtext("sub-title"), p.findtext("episode-num")) for p in programs[1:]],
                         [("UFC 300: Prelims", "UFC 300: Prelims", "episode/c:1"),
                          ("UFC 300: Main Card", "UFC 300: Main Card", "episode/c:2")])
        self.assertEqual(programs[1].get("stop"), programs[2].get("start"))

    def test_card_parts_do_not_share_the_lead_fighters(self):
        from app.guide import xmltv
        parts = [{"key": "first", "title": "Prelims: Ada vs Bea", "start": NOW + H},
                 {"key": "second", "title": "Main Card: Cal vs Don", "start": NOW + 2 * H}]
        for order in (parts, parts[::-1]):
            card = assignment("first", teams=("Ada", "Bea"), parts=order)
            self.store(n6000=dict(card, sport="Combat", name="UFC 334"))
            _, programs = xmltv.game_entries(config(), "main")
            self.assertEqual([p.findtext("sub-title") for p in programs[1:]], [p["title"] for p in parts])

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

    def test_game_changes_reach_the_dvr_while_waiting_for_the_first_guide_file(self):
        self.syncer.events_refresh = mock.Mock(return_value={"lineups": {}})
        with mock.patch("app.sports.channels.time.time", return_value=NOW + 4 * H + 1):
            self.syncer.sync_all(tick=True)
        self.syncer.events_refresh.assert_called_once()
        self.assertIn(self.REFRESH, self.fake.calls())
        self.assertTrue(self.syncer.last_result("cable")["ok"])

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

    def test_late_details_download_the_guide_even_when_the_channel_has_not_changed(self):
        first = assignment("espn:1", start=NOW + H)
        second = assignment("espn:2", start=NOW + 2 * H)
        for field, value in (("desc", "World title ladder match."), ("image", "https://img/card.jpg")):
            first.setdefault("info", {})[field] = value
            GameOutputs.store(self, n6000=first, n6001=second)
            self.syncer.sync_all(tick=True)
            self.assertEqual(len(self.events_calls), 1)
            self.assertEqual(self.fake.calls().count(self.DOWNLOAD), 1)
            self.assertNotIn(self.FORCE, self.fake.calls())
            self.events_calls.clear()
            self.fake.requests.clear()
            self.syncer.sync_all(tick=True)
            self.assertEqual(self.fake.calls(), [])

    def test_a_card_part_moving_downloads_the_guide(self):
        def card(main_start):
            return assignment("espn:1", start=NOW + H, teams=(), parts=[
                {"key": "espn:1", "title": "UFC 300: Prelims", "start": NOW + H, "stop": None},
                {"key": "espn:2", "title": "UFC 300: Main Card", "start": main_start, "stop": None}])
        GameOutputs.store(self, n6000=card(NOW + 2 * H), n6001=assignment("espn:3", start=NOW + 2 * H))
        self.syncer.sync_all(tick=True)
        self.fake.requests.clear()
        self.events_calls.clear()
        GameOutputs.store(self, n6000=card(NOW + 2.5 * H), n6001=assignment("espn:3", start=NOW + 2 * H))
        self.syncer.sync_all(tick=True)
        self.assertEqual(len(self.events_calls), 1)
        self.assertIn(self.DOWNLOAD, self.fake.calls())
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)     # an unchanged card is no work
        self.assertEqual(self.fake.calls(), [])

    CHANNELS = ("GET", "/devices/M3U-coaxcable/channels")
    LISTED =[{"ID": "coax-1"}, {"ID": "coax-game-6000"}, {"ID": "coax-game-6001"}]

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


class GameRecord(unittest.TestCase):
    """A held Record request is scheduled in Channels DVR once its game channel has the game's program in the DVR's
    guide, the way Channels DVR's web UI schedules one airing, and retried each pass until it is."""

    NEW = ("POST", "/dvr/jobs/new")
    come = GameDvrSync.come
    LISTED, REFRESH, DOWNLOAD = GameDvrSync.LISTED, GameDvrSync.REFRESH, GameDvrSync.DOWNLOAD

    def setUp(self):
        GameDvrSync.setUp(self)
        from app.sports import record
        self.record = record
        self.start = int(NOW + H)
        # stored as plan() stores it: the part's start is the program's start
        GameOutputs.store(self, n6000=assignment("espn:1", start=self.start),
                          n6001=assignment("espn:2", start=NOW + 2 * H))
        self.fake.requests.clear()
        record.hold({"key": "espn:1", "sport": "Unamerican Football", "start": self.start, "stop": None,
                     "title": ""}, added=True)
        self.guide()

    def airing(self, **more):
        return dict({"Source": "xmltv:coax", "Channel": "6000", "Time": self.start, "Duration": 3 * H,
                     "Title": "Premier League", "ProgramID": "x/1", "SearchScore": 0.1, "Raw": {"xmltv": "<tv/>"}},
                    **more)

    def guide(self, *airings):
        self.fake.device_guide["M3U-coaxcable"] = [
            {"Channel": {"ChannelID": "coax-game-6000", "Number": "6000"}, "Airings": list(airings)}]

    def test_short_delay_leaves_a_running_recording_alone(self):
        self.guide(self.airing())
        self.syncer.sync_all(tick=True)
        later = self.start + 600
        GameOutputs.store(self, n6000=assignment("espn:1", start=later))
        self.guide(self.airing(Time=later))
        with mock.patch("time.time", return_value=self.start + 120):
            self.syncer.sync_all(tick=True)
        self.assertEqual([j["Airing"]["Time"] for j in self.fake.jobs], [self.start])

    def test_postponed_past_a_day_is_recorded_at_the_new_time(self):
        """Postponed three days, the game has no channel until the old time is past: the move shows only then."""
        self.guide(self.airing())
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.record.requests()["espn:1"]["at"], self.start)
        later = self.start + 72 * H
        GameOutputs.store(self, n6000=assignment("espn:1", start=later))
        self.guide(self.airing(Time=later))
        game = {"key": "espn:1", "sport": "Unamerican Football", "start": later, "stop": None, "title": "", "timed": True}
        with mock.patch("time.time", return_value=later - 23 * H), \
                mock.patch("app.sports.index.followed", return_value=[game]):
            self.record.expire(self.store)
            self.syncer.sync_all(tick=True)
            request = self.record.requests()["espn:1"]
        self.assertEqual((request["state"], request["at"]), ("scheduled", later))
        self.assertEqual([j["Airing"]["Time"] for j in self.fake.jobs], [later])

    def test_held_until_the_program_is_in_the_guide_then_scheduled_once(self):
        self.syncer.sync_all(tick=True)                 # no program yet: held, nothing scheduled
        self.assertNotIn(self.NEW, self.fake.calls())
        self.assertEqual(self.record.requests()["espn:1"]["state"], "held")
        # the Upcoming program before the game is never the one recorded
        self.guide(self.airing(Time=self.start - 24 * H, Duration=24 * H, Title="Up next"), self.airing())
        self.syncer.sync_all(tick=True)
        body = [b for m, p, b, _ in self.fake.requests if (m, p) == self.NEW]
        self.assertEqual(body, [{"Name": "Premier League", "Time": self.start - 10, "Duration": 3 * H + 40,
                                 "Channels": ["6000"], "Airing": {k: v for k, v in self.airing().items()
                                                                  if k != "SearchScore"}}])
        held = self.record.requests()["espn:1"]
        self.assertEqual((held["state"], held["job_id"]), ("scheduled", "%d-6000" % (self.start - 10)))
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)                 # scheduled: never asked again
        self.assertEqual(self.fake.calls(), [])

    def test_a_game_that_moves_takes_its_recording_along(self):
        self.guide(self.airing())
        self.syncer.sync_all(tick=True)
        old = self.record.requests()["espn:1"]["job_id"]
        later = self.start + H
        GameOutputs.store(self, n6000=assignment("espn:1", start=later), n6001=assignment("espn:2", start=NOW + 2 * H))
        self.guide(self.airing(Time=later))
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)
        self.assertIn(("DELETE", "/dvr/jobs/%s" % old), self.fake.calls())
        held = self.record.requests()["espn:1"]
        self.assertEqual((held["state"], held["job_id"], held["at"]), ("scheduled", "%d-6000" % (later - 10), later))
        self.assertEqual([j["Airing"]["Time"] for j in self.fake.jobs], [later])
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)                 # settled: nothing asked again
        self.assertEqual(self.fake.calls(), [])

    def test_a_job_the_dvr_already_has_is_kept_and_never_deleted(self):
        self.guide(self.airing())
        self.fake.jobs.append({"ID": "pass-1", "Channels": ["6000"], "Airing": {"Time": self.start}})
        self.syncer.sync_all(tick=True)
        self.assertNotIn(self.NEW, self.fake.calls())
        self.assertEqual(self.record.requests()["espn:1"]["state"], "scheduled")
        self.assertEqual(self.record.requests()["espn:1"]["job_id"], "")
        # nor when the game moves: that job is the user's
        GameOutputs.store(self, n6000=assignment("espn:1", start=self.start + H))
        self.syncer.sync_all(tick=True)
        self.assertNotIn("DELETE", [m for m, _ in self.fake.calls()])

    def test_a_failure_is_stored_logged_once_and_tried_again(self):
        self.guide(self.airing())
        real = self.fake.answer
        self.fake.answer = lambda m, p, b: (500, {"error": "invalid job"}) if p == "/dvr/jobs/new" else real(m, p, b)
        with self.assertLogs("coax.dvr", "DEBUG") as logs:
            self.syncer.sync_all(tick=True)
            self.syncer.sync_all(tick=True)
        self.assertEqual(sum("WARNING" in line and "could not schedule" in line for line in logs.output), 1)
        held = self.record.requests()["espn:1"]
        self.assertEqual(held["state"], "failed")
        self.assertIn("invalid job", held["error"])
        self.fake.answer = real
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.record.requests()["espn:1"]["state"], "scheduled")

    def test_a_job_request_that_got_no_answer_keeps_its_job(self):
        # The POST timed out, but Channels DVR made the job. The next pass found it, took it for one the DVR
        # already had and kept no id: Cancel and a moved game left it in Channels DVR.
        from app import channels_dvr as dvr
        self.guide(self.airing())
        real = dvr._call

        def lost(cfg, method, path, body=None, **kw):
            got = real(cfg, method, path, body, **kw)
            if path == "/dvr/jobs/new":
                err = dvr.DvrError("could not reach Channels DVR: read timed out")
                err.unanswered = True
                raise err
            return got
        with mock.patch.object(dvr, "_call", lost), self.assertLogs("coax.dvr", "WARNING"):
            self.syncer.sync_all(tick=True)
        self.assertEqual((self.record.requests()["espn:1"]["state"], len(self.fake.jobs)), ("failed", 1))
        self.syncer.sync_all(tick=True)
        held = self.record.requests()["espn:1"]
        self.assertEqual((held["state"], held["job_id"]), ("scheduled", "%d-6000" % (self.start - 10)))
        self.assertEqual(len(self.fake.jobs), 1)

    def test_the_minute_check_after_a_new_game_channel_schedules_too(self):
        self.come()
        self.guide(self.airing())
        self.timers[0][1]()
        self.assertIn(self.NEW, self.fake.calls())

    def test_cancelled_while_scheduling_deletes_the_job_it_made(self):
        from app import channels_dvr as dvr
        self.guide(self.airing())
        with mock.patch.object(self.record, "scheduled", return_value=False):
            self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.jobs, [])
        self.assertIn(("DELETE", "/dvr/jobs/%d-6000" % (self.start - 10)), self.fake.calls())
        dvr.unschedule(self.store.get(), "gone")        # a job already gone is done, not an error

    def test_switched_off_channels_dvr_schedules_nothing(self):
        self.guide(self.airing())
        self.store.update(lambda c: c["channels_dvr"].update(enabled=False))
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.calls(), [])


if __name__ == "__main__":
    unittest.main()
