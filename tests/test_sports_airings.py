"""app.sports.airings: a game channel takes its Gracenote airing's description and picture from the guides coax
keeps (the Channels DVR guide index here), through plugins.ENRICHERS, into the stored plan and the lineup XMLTV."""

import shutil
import tempfile
import time
import unittest
from unittest import mock

from app import config as configmod
from app import guide
from app.guide import dvrguide, index
from app.sports import airings, channels, plugins, sources
from app.sports import index as sports_index

NOW = 1797012000    # Fri Dec 11, 2026 18:00 UTC
H = 3600
DVR = {"channels_dvr": {"url": "http://dvr:8089"}, "gracenote": {"guide": "channels_dvr"}}


def game(key="espn:1", start=NOW + 2 * H, teams=("Buffalo Bills", "Kansas City Chiefs")):
    return {"key": key, "sport": "American Football", "league_key": "l/nfl", "league": {"key": "l/nfl", "name": "NFL"},
            "start": start, "stop": None, "title": "%s at %s" % teams,
            "teams": [{"key": "t/%d" % i, "name": t, "logo": "http://logo/%d" % i} for i, t in enumerate(teams)],
            "sources": [{"provider": "p1", "stream_id": "11", "name": "x", "provider_kind": "iptv"}]}


class GracenoteAiringsTest(unittest.TestCase):
    def setUp(self):
        self.cache = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.cache)
        old, guide.CACHE_DIR = guide.CACHE_DIR, self.cache
        self.addCleanup(setattr, guide, "CACHE_DIR", old)
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        p = mock.patch.object(configmod, "DATA_DIR", data.name)
        p.start()
        self.addCleanup(p.stop)

    def write(self, programs, config=DVR):
        with index.Writer(dvrguide.SOURCE, now=NOW, origin=dvrguide._origin(config)) as w:
            for cid in ("c1", "c2", "c3"):
                w.channel(cid, {"id": cid, "name": cid})
            for p in programs:
                w.program(*p)
            w.commit()

    def airings(self):
        start = NOW + 2 * H
        return [
            # coax's own game channel coming back through Channels DVR: no Gracenote id, never taken
            ("c3", start, start + 3 * H, "NFL", "Kansas City Chiefs v Buffalo Bills", "Ours, not Gracenote's.",
             "http://ours.png", ""),
            # one team only, and two hours off: neither is the game
            ("c2", start, start + 3 * H, "NFL Football", "Bills at Jets", "Wrong game.", "http://jets.png", "EP1"),
            ("c2", start + 2 * H, start + 5 * H, "NFL Football", "Bills at Chiefs", "Too late.", "http://late.png",
             "EP2"),
            ("c1", start, start + 3 * H, "NFL Football", "Buffalo Bills at Kansas City Chiefs",
             "From Arrowhead Stadium.", "http://gracenote/nfl.jpg", "EP3")]

    def test_finds_the_gracenote_airing_by_both_teams_and_time(self):
        self.write(self.airings())
        self.assertEqual(airings.find(DVR, [game()]), {"espn:1": {
            "desc": "From Arrowhead Stadium.", "image": "http://gracenote/nfl.jpg", "program_id": "EP3",
            "guide": "dvr"}})

    def test_off_unless_a_gracenote_guide_is_selected(self):
        self.write(self.airings())
        off = dict(DVR, gracenote={"guide": ""})
        self.assertFalse(plugins.Gracenote().enabled(off))
        self.assertEqual(plugins.enrich(off, [game()]), {})

    def test_a_race_needs_the_series_and_session_and_can_take_art_from_a_second_airing(self):
        start = NOW + 2 * H
        race = dict(game(), teams=[], title="Miami Grand Prix Qualifying", league={"name": "Formula 1"})
        self.write([("c1", start, start + H, "Formula 1", race["title"], "Grid positions.", "", "EP1"),
                    ("c2", start, start + H, "Formula 1", race["title"], "", "https://img/session.jpg", "EP2"),
                    ("c3", start, start + H, "Formula 2", race["title"], "Another series.", "https://img/x", "EP3")])
        self.assertEqual(plugins.enrich(DVR, [race])[race["key"]], {
            "desc": "Grid positions.", "image": "https://img/session.jpg", "program_id": "EP1"})
        self.assertEqual(plugins.enrich(DVR, [dict(race, title="Miami Grand Prix")]), {})

    def test_another_servers_copy_is_not_read(self):
        self.write(self.airings(), config=dict(DVR, channels_dvr={"url": "http://other:8089"}))
        self.assertEqual(airings.find(DVR, [game()]), {})

    def test_plan_stores_it_and_the_guide_shows_it_once(self):
        self.write(self.airings())
        follows = dict(DVR, sports={"guide": [{"kind": "league", "key": "l/nfl"}]}, providers=[{"id": "p1"}])
        with mock.patch("app.guide.xmltv.refresh_events") as refresh:
            out = channels.plan(follows, NOW, games=[game()])
            channels.plan(follows, NOW + 60, games=[game()])        # the same airing: nothing changed
        self.assertEqual(refresh.call_count, 1)
        (a,) = out.values()
        self.assertEqual(a["info"], {"desc": "From Arrowhead Stadium.", "image": "http://gracenote/nfl.jpg",
                                     "program_id": "EP3"})
        from app.guide import xmltv
        cfg = configmod.default_config()
        cfg["lineups"] = [{"id": "main", "name": "Main", "guide": "xmltv", "channels": []}]
        with mock.patch("time.time", return_value=NOW + 60):
            chans, programs = xmltv.game_entries(cfg, "main", now=NOW + 60)
        self.assertEqual(chans[0].find("icon").get("src"), "http://logo/1")      # the channel keeps the team logo
        game_prog = programs[-1]
        self.assertTrue(game_prog.findtext("desc").endswith("From Arrowhead Stadium."))
        self.assertEqual(game_prog.find("icon").get("src"), "http://gracenote/nfl.jpg")
        self.assertNotIn("EP3", "".join(e.text or "" for e in game_prog.iter()))   # the Gracenote id stays ours

    def test_boxing_and_mma_fighters_reach_the_grid_without_team_records(self):
        from app.guide import xmltv
        from tests.test_event_fight_card import bout
        date = "2026-12-11T20:00Z"
        boxing = {"id": "81", "name": "Championship Boxing", "date": date,
                  "competitions": [bout(date, "Heavyweight", "Leo Lynx", "Sam Shrew")]}
        mma = {"id": "82", "name": "Fight Night", "date": date,
               "competitions": [bout(date, "Flyweight", "Ada Ant", "Bea Bee"),
                                bout(date, "Lightweight", "Oz Otter", "Bo Badger")]}
        named = {"idEvent": "83", "strSport": "Fighting", "strLeague": "Boxing",
                 "strEvent": "Hal Heron vs. Stu Stoat", "strTimestamp": date}
        cfg = configmod.default_config()
        cfg["thesportsdb_key"] = "k"
        cfg["lineups"] = [{"id": "main", "name": "Main", "guide": "xmltv", "channels": []}]
        boards = [sources._espn_game(boxing, "boxing", None), sources._espn_game(mma, "mma", None)]
        fns = {"espn": lambda day: boards if day == "20261211" else [],
               "sportsdb": lambda key, day: [sources._sportsdb_game(named)] if day == "20261211" else []}
        sports_index.refresh(cfg, now=NOW, sources=fns, sleep=lambda s: None)
        leagues = {g["league_key"] for g in sports_index.games(NOW, NOW + 3 * H)}
        cfg["sports"]["guide"] = [{"kind": "league", "key": key} for key in sorted(leagues)]
        with mock.patch("app.guide.xmltv.refresh_events"):
            channels.plan(cfg, NOW)
        _, programs = xmltv.game_entries(cfg, "main", now=NOW)
        self.assertEqual({p.findtext("title"): p.findtext("sub-title") for p in programs if p.find("live") is not None},
                         {"Championship Boxing": "Leo Lynx vs. Sam Shrew", "Fight Night": "Oz Otter vs. Bo Badger",
                          "Hal Heron vs. Stu Stoat": "Hal Heron vs. Stu Stoat"})
        upcoming = [p for p in programs if p.find("live") is None]
        self.assertCountEqual([p.findtext("sub-title") for p in upcoming],
                              ["Leo Lynx vs. Sam Shrew", "Oz Otter vs. Bo Badger", "Hal Heron vs. Stu Stoat"])
        for p in upcoming:
            self.assertTrue(p.findtext("title").startswith(p.findtext("sub-title") + " · Starts in "))

    def test_ppv_from_the_day_schedule_reaches_both_programs_and_the_sports_panel(self):
        from app import server
        from app.guide import xmltv
        row = {"idEvent": "1234", "strSport": "Fighting", "strLeague": "AEW", "strEvent": "Worlds End",
               "strTimestamp": "2026-12-11T20:00:00", "strVenue": "Arena", "strCity": "Minneapolis, MN",
               "strDescriptionEN": "Classic Semi Final Match\r\n??? vs. ???\r\n\r\n" * 8
                                   + "World Title Ladder Match (vacant)\r\nOtter vs. Badger",
               "strThumb": "https://img/card.jpg"}
        cfg = configmod.default_config()
        cfg["thesportsdb_key"] = "k"
        cfg["providers"] = [{"id": "p1"}]
        cfg["lineups"] = [{"id": "main", "name": "Main", "guide": "xmltv", "channels": []}]
        fns = {"sportsdb": lambda key, day: [sources._sportsdb_game(row)] if day == "20261211" else [],
               "match": lambda config, games: {g["key"]: game()["sources"] for g in games}}
        sports_index.refresh(cfg, now=NOW, sources=fns, sleep=lambda s: None)
        (g,) = sports_index.games(NOW, NOW + 3 * H)
        cfg["sports"]["guide"] = [{"kind": "league", "key": g["league_key"]}]
        with mock.patch("app.guide.xmltv.refresh_events"):
            (stored,) = channels.plan(cfg, NOW).values()
        desc = stored["info"]["desc"]
        self.assertIn("Otter vs. Badger", desc)
        self.assertIn("World Title Ladder Match (vacant)", desc)
        self.assertIn("Arena, Minneapolis, MN", desc)
        self.assertNotIn("???", desc)
        self.assertEqual(server.sports_game(g)["desc"], desc)
        self.assertEqual(server.sports_game(g)["image"], row["strThumb"])
        channels_xml, programs = xmltv.game_entries(cfg, "main", now=NOW)
        self.assertEqual(channels_xml[0].find("icon").get("src"), "https://img/card.jpg")
        self.assertEqual(programs[-1].findtext("desc"), desc)
        self.assertEqual(len(programs), 2)
        for p in programs:
            self.assertIn(desc, p.findtext("desc"))
            self.assertEqual(p.find("icon").get("src"), "https://img/card.jpg")
        self.assertEqual(programs[-1].findtext("episode-num"), "episode/thesportsdb:1234")
        with mock.patch("app.guide.xmltv.refresh_events"):
            (held,) = channels.plan(cfg, NOW + 2 * H, games=[]).values()
        self.assertEqual(held["info"], stored["info"])
        self.assertEqual(held["logo"], stored["logo"])

    def test_schedule_fills_only_missing_gracenote_fields(self):
        self.write(self.airings())
        g = dict(game(), details={"desc": "Other summary.", "image": "https://img/other.jpg"})
        self.assertEqual(plugins.enrich(DVR, [g])[g["key"]], {
            "desc": "From Arrowhead Stadium.", "image": "http://gracenote/nfl.jpg", "program_id": "EP3"})
        self.assertEqual(plugins.enrich({}, [g])[g["key"]], g["details"])

    def test_a_league_badge_is_only_a_fallback_for_a_show_without_its_own_art(self):
        from app.guide import xmltv
        badge = "https://img/series.png"
        row = {"idEvent": "117", "strSport": "Fighting", "strEvent": "Friday Fights", "strLeague": "Boxing",
               "strLeagueBadge": badge, "strTimestamp": "2026-12-11T20:00:00"}
        cfg = configmod.default_config()
        cfg["thesportsdb_key"] = "k"
        cfg["lineups"] = [{"id": "main", "name": "Main", "guide": "xmltv", "channels": []}]
        cfg["sports"]["guide"] = [{"kind": "game", "key": "thesportsdb:117"}]
        fns = {"sportsdb": lambda key, day: [sources._sportsdb_game(row)] if day == "20261211" else []}
        for now, picture in ((NOW, ""), (NOW + H, "https://img/tonight.jpg")):
            row["strThumb"] = picture
            sports_index.refresh(cfg, now=now, sources=fns, sleep=lambda s: None)
            self.assertEqual(sports_index.games(now, now + 3 * H)[0]["details"]["image"], picture)
            channels.plan(cfg, now)
            chans, programs = xmltv.game_entries(cfg, "main", now=now)
            self.assertEqual({e.find("icon").get("src") for e in chans + programs}, {picture or badge})


if __name__ == "__main__":
    unittest.main()
