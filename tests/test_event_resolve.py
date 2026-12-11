"""Tests for events.resolve: slot names looked up against real schedules, cached, and used in the guide (no
network: Channels DVR and ESPN are fakes)."""

import datetime
import os
import tempfile
import unittest
from unittest import mock

from app import guide
from app.guide import events
from app.providers import catalog

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 13, 18, 0, tzinfo=UTC)          # Sunday 1 PM Eastern
KICKOFF = datetime.datetime(2026, 12, 14, 1, 0, tzinfo=UTC)       # Sunday 8 PM Eastern, 5 PM Pacific

BOARD = {"leagues": [{"name": "National Football League"}], "events": [{
    "id": "401", "name": "San Francisco 49ers at Seattle Seahawks", "date": "2026-12-14T01:00Z",
    "competitions": [{"competitors": [
        {"homeAway": "home", "team": {"displayName": "Seattle Seahawks", "logo": "http://logo/sea.png"}},
        {"homeAway": "away", "team": {"displayName": "San Francisco 49ers"}}],
        "venue": {"fullName": "Lumen Field", "address": {"city": "Seattle", "state": "WA"}}}]}]}

AIRING = {"Source": "tms", "ProgramID": "EP0001", "Time": int(KICKOFF.timestamp()), "Duration": 3 * 3600 + 1800,
          "Title": "NFL Football", "EventTitle": "San Francisco 49ers at Seattle Seahawks",
          "FullSummary": "Division rivals meet.", "Image": "http://gn/img.jpg", "Tags": ["Live", "New"],
          "Genres": ["Football"], "Categories": ["Sports event"],
          "Raw": {"program": {"teams": [{"name": "San Francisco 49ers", "teamBrandId": "1"},
                                        {"name": "Seattle Seahawks", "teamBrandId": "2"}]}}}

STREAMS = {}


def setUpModule():
    global _TMP, _PATCHES
    _TMP = tempfile.TemporaryDirectory()
    _PATCHES = [mock.patch.object(guide, "CACHE_DIR", _TMP.name),
                mock.patch.object(catalog, "load", lambda pid: {"streams": list(STREAMS.values())}),
                mock.patch.object(catalog, "find_stream", lambda pid, sid: STREAMS.get(str(sid)))]
    for patcher in _PATCHES:
        patcher.start()


def tearDownModule():
    for patcher in _PATCHES:
        patcher.stop()
    _TMP.cleanup()


def at(when):
    return mock.patch.object(events, "clock", lambda: when)


def boards():
    calls = []

    def get_json(url):
        calls.append(url)
        return BOARD if "/football/nfl/" in url and "20261213" in url else {}
    return get_json, calls


def dvr(airings):
    calls = []

    def get_json(url):
        calls.append(url)
        return {"airings": airings} if url.endswith("/191277") else {"airings": []}
    return get_json, calls


def config(dvr_url=""):
    return {"timezone": "America/Los_Angeles", "channels_dvr": {"url": dvr_url},
            "providers": [{"id": "p1", "name": "One", "groups": ["Events"],
                           "event_groups": {"Events": {"kind": "slots", "zone": "America/New_York"}}}],
            "channels": [{"id": 1, "uuid": "u1", "name": "Slot", "streams": [{"provider": "p1", "stream_id": "10"}],
                          "guide": {"mode": "xmltv", "station_id": "", "xmltv_id": ""}}],
            "lineups": [{"id": "main", "name": "Main", "channels": [1]}]}


def slot(name, sid="10"):
    STREAMS[sid] = {"stream_id": sid, "name": name, "group": "Events"}


class Base(unittest.TestCase):
    def setUp(self):
        STREAMS.clear()
        for f in ("event-resolved.json", "espn-days.json", "espn-days-at.json", "event-names.json"):
            path = os.path.join(guide.cache_dir(), f)
            if os.path.exists(path):
                os.remove(path)
        events._resolved_memo.update(stamp=None, data={})
        clock = at(NOW)       # the fixture's games are in Dec 2026: a real clock would make them stale later
        clock.start()
        self.addCleanup(clock.stop)

    def run_resolve(self, when=NOW, dvr_airings=None):
        get_json, calls = boards()
        cfg = config("http://dvr.test:8089" if dvr_airings is not None else "")
        g_json, g_calls = dvr(dvr_airings or [])
        with at(when):
            g = events.Guide(cfg, get_json=g_json, now=when, espn=events.Espn(get_json=get_json,
                                                                               fresh=events.RESOLVE_RETRY))
            found = events.resolve(cfg, now=when, guide=g)
        return found, calls, g_calls


class ResolveTests(Base):
    def test_untimed_name_resolves_on_espn(self):
        slot("NFL 03: 49ers vs Seahawks")
        found, calls, _ = self.run_resolve()
        self.assertEqual(found, 1)
        game = events.resolved_game("p1", "10", "NFL 03: 49ers vs Seahawks")
        self.assertEqual((game["source"], game["id"], game["start"], game["place"]),
                         ("espn", "401", KICKOFF, "Lumen Field, Seattle, WA"))

    def test_resolved_name_is_not_asked_again(self):
        slot("NFL 03: 49ers vs Seahawks")
        self.run_resolve()
        found, calls, _ = self.run_resolve(NOW + datetime.timedelta(minutes=5))
        self.assertEqual((found, calls), (0, []))

    def test_miss_is_retried_after_two_hours(self):
        slot("PPV 01: Raccoons vs Possums")
        self.assertEqual(self.run_resolve()[0], 0)
        self.assertIsNone(events.resolved_game("p1", "10", "PPV 01: Raccoons vs Possums"))
        self.assertEqual(self.run_resolve(NOW + datetime.timedelta(hours=1))[1], [])     # not due yet
        self.assertTrue(self.run_resolve(NOW + datetime.timedelta(hours=3))[1])          # due, boards stale

    def test_kept_scoreboard_day_is_read_from_disk(self):
        slot("PPV 01: Raccoons vs Possums", "10")
        self.run_resolve()
        slot("NFL 03: 49ers vs Seahawks", "11")
        found, calls, _ = self.run_resolve(NOW + datetime.timedelta(minutes=5))
        self.assertEqual(found, 1)
        self.assertFalse([u for u in calls if "20261213" in u])     # that day's boards came from disk

    def test_renamed_slot_is_asked_again(self):
        slot("NFL 03: 49ers vs Seahawks")
        self.run_resolve()
        slot("NFL 03: Raccoons vs Possums")
        self.run_resolve(NOW + datetime.timedelta(minutes=5))
        self.assertIsNone(events.resolved_game("p1", "10", "NFL 03: 49ers vs Seahawks"))
        self.assertIsNone(events.resolved_game("p1", "10", "NFL 03: Raccoons vs Possums"))

    def test_bare_time_in_the_group_zone(self):
        slot("NFL 03: 49ers at Seahawks 8pm")       # the group's names are on Eastern time
        self.assertEqual(self.run_resolve()[0], 1)

    def test_one_team_and_its_time(self):
        slot("NFL 04: Seahawks 8:00 PM ET")
        self.assertEqual(self.run_resolve()[0], 1)
        slot("NFL 04: Seahawks 3:00 PM ET")
        self.assertEqual(self.run_resolve(NOW + datetime.timedelta(minutes=5))[0], 0)

    def test_outside_48_hours_is_not_looked_up(self):
        slot("NFL 03: 49ers at Seahawks Dec 17 8:00 PM ET")
        found, calls, _ = self.run_resolve()
        self.assertEqual((found, calls), (0, []))

    def test_gracenote_first(self):
        slot("NFL 03: 49ers vs Seahawks")
        found, calls, g_calls = self.run_resolve(dvr_airings=[AIRING])
        game = events.resolved_game("p1", "10", "NFL 03: 49ers vs Seahawks")
        # Gracenote's listing, and ESPN's id for the game, so a team channel's copy of it shares one listing.
        self.assertEqual((found, game["source"], game["id"], game["game_id"], game["place"]),
                         (1, "gracenote", "EP0001", "espn:401", "Lumen Field, Seattle, WA"))

    def test_untimed_name_left_up_after_its_game_is_looked_up_again(self):
        slot("NFL 03: 49ers vs Seahawks")
        self.run_resolve()
        later = NOW + datetime.timedelta(days=3)
        with at(later):
            self.assertIsNone(events.resolved_game("p1", "10", "NFL 03: 49ers vs Seahawks"))   # not the old game
        _found, calls, _ = self.run_resolve(later)
        self.assertTrue(calls)

    def test_gracenote_only_match_gets_espns_id_later(self):
        # ESPN was down when the Channels DVR guide matched: the next pass after two hours asks ESPN again.
        slot("NFL 03: 49ers vs Seahawks")
        cfg = config("http://dvr.test:8089")
        g_json, _ = dvr([AIRING])

        def down(url):
            raise OSError("timed out")
        with at(NOW), self.assertLogs("coax.guide.events", "WARNING"):
            events.resolve(cfg, now=NOW, guide=events.Guide(cfg, get_json=g_json, now=NOW,
                                                            espn=events.Espn(get_json=down, fresh=events.RESOLVE_RETRY)))
        self.assertTrue(events.resolved_game("p1", "10", "NFL 03: 49ers vs Seahawks")["game_id"].startswith("gracenote:"))
        self.run_resolve(NOW + datetime.timedelta(hours=1), dvr_airings=[AIRING])
        self.assertTrue(events.resolved_game("p1", "10", "NFL 03: 49ers vs Seahawks")["game_id"].startswith("gracenote:"))
        self.assertEqual(self.run_resolve(NOW + datetime.timedelta(hours=3), dvr_airings=[AIRING])[0], 1)
        self.assertEqual(events.resolved_game("p1", "10", "NFL 03: 49ers vs Seahawks")["game_id"], "espn:401")

    def test_gracenote_only_match_asked_again_is_not_counted_again(self):
        slot("NFL 03: 49ers vs Seahawks")
        cfg = config("http://dvr.test:8089")
        g_json, _ = dvr([AIRING])

        def down(url):
            raise OSError("timed out")
        for hours in (0, 3):
            when = NOW + datetime.timedelta(hours=hours)
            with at(when), self.assertLogs("coax.guide.events", "WARNING"):
                found = events.resolve(cfg, now=when, guide=events.Guide(
                    cfg, get_json=g_json, now=when, espn=events.Espn(get_json=down, fresh=events.RESOLVE_RETRY)))
            self.assertEqual(found, 1 if hours == 0 else 0)

    def test_resolved_answers_are_read_back_whatever_the_files_stamp(self):
        slot("NFL 03: 49ers vs Seahawks")
        path = events._resolved_path()
        from app.providers import catalog
        catalog.atomic_write_json(path, {"p1/10": {"name": "NFL 03: 49ers vs Seahawks", "at": "x", "game": None}})
        st = os.stat(path)
        events._read_resolved()
        self.run_resolve()                                          # writes the answer
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertIsNotNone(events.resolved_game("p1", "10", "NFL 03: 49ers vs Seahawks"))

    def resolve_with(self, airings, when=NOW, zone="America/New_York"):
        get_json, _calls = boards()
        cfg = config("http://dvr.test:8089")
        cfg["providers"][0]["event_groups"]["Events"]["zone"] = zone
        g_json, _ = dvr(airings)
        with at(when):
            events.resolve(cfg, now=when, guide=events.Guide(
                cfg, get_json=g_json, now=when, espn=events.Espn(get_json=get_json, fresh=events.RESOLVE_RETRY)))
        return cfg

    def test_espn_id_only_for_the_same_airing(self):
        # The Gracenote airing (5 PM Eastern) and ESPN's game (8 PM) are both near a 6:30 PM name, but are not one game.
        early = dict(AIRING, ProgramID="EP0002", Time=int((KICKOFF - datetime.timedelta(hours=3)).timestamp()))
        slot("NFL 03: 6:30pm 49ers vs Seahawks")
        self.resolve_with([early])
        game = events.resolved_game("p1", "10", "NFL 03: 6:30pm 49ers vs Seahawks")
        self.assertEqual((game["game_id"], game["place"]), ("gracenote:EP0002", ""))

    def test_live_airing_wins_over_a_replay_of_another_game(self):
        replay = dict(AIRING, ProgramID="EP0003", Tags=[], Time=int((NOW + datetime.timedelta(hours=1)).timestamp()))
        slot("NFL 03: 49ers vs Seahawks")
        self.resolve_with([AIRING, replay])
        game = events.resolved_game("p1", "10", "NFL 03: 49ers vs Seahawks")
        self.assertEqual((game["source"], game["id"], game["game_id"]), ("gracenote", "EP0001", "espn:401"))

    def test_a_live_exact_team_wins_over_a_live_longer_name(self):
        def game(pid, a, b):
            return dict(AIRING, ProgramID=pid, EventTitle="%s at %s" % (a, b),
                        Raw={"program": {"teams": [{"name": a}, {"name": b}]}})
        slot("NFL 03: 8pm Kansas")
        self.resolve_with([game("EP0004", "Kansas", "Duke"), game("EP0005", "Kansas State", "Baylor")])
        game_ = events.resolved_game("p1", "10", "NFL 03: 8pm Kansas")
        self.assertEqual(game_ and game_["id"], "EP0004")

    def test_correcting_the_groups_zone_asks_again(self):
        slot("NFL 03: 8pm 49ers vs Seahawks")
        self.resolve_with([])
        self.assertIsNotNone(events.resolved_game("p1", "10", "NFL 03: 8pm 49ers vs Seahawks"))
        self.resolve_with([], zone="America/Los_Angeles")           # 8 PM Pacific: three hours after the game
        self.assertIsNone(events.resolved_game("p1", "10", "NFL 03: 8pm 49ers vs Seahawks"))

    def test_slot_listed_while_its_resolved_airing_runs(self):
        # Gracenote airs it 9 PM to 12:30 AM Eastern; the name says 8 PM (NFL length 3.5 h would end at 11:30 PM).
        late = dict(AIRING, Time=int((KICKOFF + datetime.timedelta(hours=1)).timestamp()))
        slot("NFL 03: 8pm 49ers vs Seahawks")
        cfg = self.resolve_with([late])
        with at(NOW):
            events.slot_state(cfg, cfg["channels"][0], NOW)              # the lineup reads it today: its day is kept
        when = KICKOFF + datetime.timedelta(hours=5, minutes=15)         # 1:15 AM Eastern, in the overtime hour
        with at(when):
            self.assertTrue(events.slot_state(cfg, cfg["channels"][0], when)["visible"])

    def test_a_lookup_espn_never_answered_is_not_a_miss(self):
        slot("NFL 03: 49ers vs Seahawks")
        cfg = config()

        def down(url):
            raise OSError("timed out")
        with at(NOW), self.assertLogs("coax.guide.events", "WARNING"):
            events.resolve(cfg, now=NOW, guide=events.Guide(cfg, now=NOW, espn=events.Espn(get_json=down,
                                                                                         fresh=events.RESOLVE_RETRY)))
        soon = NOW + datetime.timedelta(minutes=10)          # well inside RESOLVE_RETRY
        found, calls, _ = self.run_resolve(soon)
        self.assertTrue(calls)                               # asked again
        self.assertIsNotNone(events.resolved_game("p1", "10", "NFL 03: 49ers vs Seahawks"))

    def test_a_game_read_at_another_start_is_not_used_before_the_next_lookup(self):
        slot("NFL 03: 8pm 49ers vs Seahawks")
        cfg = self.resolve_with([])
        cfg["providers"][0]["event_groups"]["Events"]["zone"] = "America/Los_Angeles"   # corrected, not looked up yet
        with at(NOW):
            self.assertIsNone(events.slot_state(cfg, cfg["channels"][0], NOW)["resolved"])

    def test_an_untimed_slot_lets_go_of_its_game_after_the_game(self):
        slot("NFL 03: 49ers vs Seahawks")
        cfg = self.resolve_with([AIRING])
        over = KICKOFF + datetime.timedelta(hours=3, minutes=30) + events.OVERTIME
        with at(over):
            state = events.slot_state(cfg, cfg["channels"][0], over)
        self.assertEqual((state["visible"], state["game"], state["title"], state["resolved"]), (True, "", "", None))

    def test_a_soccer_game_found_on_espn_runs_soccers_length(self):
        # A "PPV" label names no league; ESPN's soccer board gives the game, so it runs 2 h like a team channel's.
        kickoff = NOW + datetime.timedelta(hours=2)
        soccer = {"id": "77", "league": "Premier League", "name": "Chelsea at Arsenal", "start": kickoff,
                  "teams": [("Chelsea", ""), ("Arsenal", "")], "sides": ["Chelsea", "Arsenal"], "logo": "", "place": "",
                  "genre": "Soccer", "path": "soccer/eng.1"}
        guide_ = events.Guide({}, now=NOW, espn=events.Espn(offline=True))
        guide_.espn._day = lambda day: [soccer]
        p = events.parse("PPV 01: 3pm Chelsea vs Arsenal", events.zoneinfo.ZoneInfo("America/New_York"), NOW,
                         group_zone=events.zoneinfo.ZoneInfo("America/New_York"))
        game = events._find(p, p["sides"], guide_, NOW)
        self.assertEqual(game["stop"] - game["start"], datetime.timedelta(hours=events.SOCCER_HOURS))
        # A scoreboard day kept before boards carried their path: the label's league decides.
        guide_.espn._day = lambda day: [{k: v for k, v in soccer.items() if k != "path"}]
        p = events.parse("NFL 01: 3pm Chelsea vs Arsenal", events.zoneinfo.ZoneInfo("America/New_York"), NOW,
                         group_zone=events.zoneinfo.ZoneInfo("America/New_York"))
        game = events._find(p, p["sides"], guide_, NOW)
        self.assertEqual(game["stop"] - game["start"], datetime.timedelta(hours=events.LEAGUES["NFL"][2]))

    def test_fingerprint_follows_espns_id_arriving(self):
        slot("NFL 03: 49ers vs Seahawks")
        cfg = config("http://dvr.test:8089")
        g_json, _ = dvr([AIRING])

        def down(url):
            raise OSError("timed out")
        with at(NOW), self.assertLogs("coax.guide.events", "WARNING"):
            events.resolve(cfg, now=NOW, guide=events.Guide(cfg, get_json=g_json, now=NOW,
                                                            espn=events.Espn(get_json=down, fresh=events.RESOLVE_RETRY)))
        with at(NOW):
            before = events.fingerprint(cfg, "main")
        later = NOW + datetime.timedelta(hours=3)
        self.run_resolve(later, dvr_airings=[AIRING])
        with at(later):
            self.assertNotEqual(events.fingerprint(cfg, "main"), before)

    def test_guide_entry_uses_the_resolved_game(self):
        slot("NFL 03: 49ers vs Seahawks")
        cfg = config()
        with at(NOW):
            before = events.fingerprint(cfg, "main")
            _chans, progs = events.entries(cfg, "main", NOW, guide=events.Guide(cfg, espn=events.Espn(offline=True)))
            self.assertEqual(progs[0].findtext("title"), "49ers vs Seahawks")     # the name alone, today
        self.run_resolve()
        with at(NOW):
            self.assertNotEqual(events.fingerprint(cfg, "main"), before)        # the sync rewrites the guide
            _chans, progs = events.entries(cfg, "main", NOW, guide=events.Guide(cfg, espn=events.Espn(offline=True)))
        game = [p for p in progs if p.findtext("sub-title") and not events._NOT_A_PROGRAM.match(p.findtext("title"))]
        self.assertEqual(len(game), 1)
        self.assertEqual((game[0].findtext("title"), game[0].findtext("sub-title"), game[0].get("start")),
                         ("NFL Football", "San Francisco 49ers at Seattle Seahawks", "20261214004500 +0000"))
        self.assertIn("Lumen Field", game[0].findtext("desc"))
        self.assertTrue(game[0].findtext("episode-num").startswith("episode/"))


class SharedAiringTests(Base):
    """A game on a team channel and on a slot shows one guide entry and is one listing."""

    def slot_airing(self):
        slot("NFL 03: 49ers vs Seahawks")
        self.run_resolve()
        cfg = config()
        with at(NOW):
            _chans, progs = events.entries(cfg, "main", NOW, guide=events.Guide(cfg, espn=events.Espn(offline=True)))
        return _chans, [p for p in progs if p.findtext("sub-title") and not events._NOT_A_PROGRAM.match(p.findtext("title"))][0]

    def test_team_channel_and_slot_share_the_entry(self):
        _chans, slot_prog = self.slot_airing()
        g = {"id": "401", "teams": ["San Francisco 49ers", "Seattle Seahawks"], "start": KICKOFF,
             "place": "Lumen Field, Seattle, WA", "home_logo": "http://logo/sea.png"}
        team = {"game": g, "league": "football/nfl", "end": KICKOFF + datetime.timedelta(hours=3.5)}
        airing = events._team_airing(team, events.Guide({}, espn=events.Espn(offline=True)),
                                     events.zoneinfo.ZoneInfo("America/Los_Angeles"), "")
        self.assertEqual((airing["title"], airing["name"], airing["desc"], "episode/" + airing["key"]),
                         (slot_prog.findtext("title"), slot_prog.findtext("sub-title"), slot_prog.findtext("desc"),
                          slot_prog.findtext("episode-num")))

    def test_description_gives_place_and_local_kickoff(self):
        _chans, prog = self.slot_airing()
        self.assertEqual(prog.findtext("desc"),
                         "San Francisco 49ers at Seattle Seahawks. At Lumen Field, Seattle, WA. Sun Dec 13, 5:00 PM PST.")

    def test_slot_is_named_after_its_game(self):
        chans, _prog = self.slot_airing()
        self.assertEqual(chans[0].findtext("display-name"), "NFL: San Francisco 49ers at Seattle Seahawks")
        from app.guide import output
        cfg = config()
        cfg["server"] = {"base_url": "http://coax.test"}
        with at(NOW):
            text = output.m3u(cfg, "main")
        self.assertIn('tvg-name="NFL: San Francisco 49ers at Seattle Seahawks"', text)


if __name__ == "__main__":
    unittest.main()
