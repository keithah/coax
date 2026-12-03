import datetime
import json
import os
import tempfile
import unittest
from unittest import mock

from app import guide
from app.guide import events, schedule

BOARDS = os.path.join(os.path.dirname(__file__), "fixtures", "guide", "espn-scoreboards.json")
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 3, 15, 0, tzinfo=UTC)


def board_source(fail=False):
    with open(BOARDS, encoding="utf-8") as f:
        data = json.load(f)
    calls = []

    def get_json(url):
        calls.append(url)
        if fail:
            raise OSError("ESPN not reachable")
        path = url.split("/sports/", 1)[1].split("/scoreboard", 1)[0]
        return data.get(path, {"events": []})
    return get_json, calls


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for patch in (mock.patch.object(guide, "CACHE_DIR", self.tmp.name),
                      mock.patch.object(events, "clock", lambda: self.now)):
            patch.start()
            self.addCleanup(patch.stop)
        self.now = NOW
        schedule._failed.clear()
        self.addCleanup(schedule._failed.clear)

    def test_espn_games_parsed(self):
        get_json, calls = board_source()
        games = schedule.espn_games("soccer/eng.1", "20261203", get_json=get_json)
        self.assertEqual(len(calls), 1)
        self.assertIn("soccer/eng.1/scoreboard?dates=20261203", calls[0])
        first = games[0]
        self.assertEqual(first, {
            "id": "740001", "league": "Premier League", "name": "Arsenal at Chelsea",
            "start": datetime.datetime(2026, 12, 3, 19, 30, tzinfo=UTC), "stop": None,
            "teams": ["Arsenal", "Chelsea"], "home_logo": "https://a.espncdn.com/i/teamlogos/soccer/500/740001.png",
            "place": "Stamford Bridge, London", "source": "espn"})
        self.assertEqual(len(games), 2)

    def test_cached_within_hour_no_request(self):
        get_json, calls = board_source()
        schedule.espn_games("soccer/eng.1", "20261203", get_json=get_json)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "espn-board-soccer-eng.1-20261203.json")))
        self.now = NOW + datetime.timedelta(minutes=59)
        again = schedule.espn_games("soccer/eng.1", "20261203", get_json=get_json)
        self.assertEqual(len(calls), 1)
        self.assertEqual(again[0]["start"], datetime.datetime(2026, 12, 3, 19, 30, tzinfo=UTC))
        self.now = NOW + datetime.timedelta(hours=1, minutes=1)
        schedule.espn_games("soccer/eng.1", "20261203", get_json=get_json)
        self.assertEqual(len(calls), 2)

    def test_espn_down_uses_cache(self):
        get_json, _ = board_source()
        schedule.espn_games("soccer/eng.1", "20261203", get_json=get_json)
        self.now = NOW + datetime.timedelta(days=2)
        down, calls = board_source(fail=True)
        with self.assertLogs("coax.guide.schedule", "WARNING") as logs:
            games = schedule.espn_games("soccer/eng.1", "20261203", get_json=down)
        self.assertEqual(len(calls), 1)
        self.assertEqual([g["id"] for g in games], ["740001", "740002"])
        self.assertEqual(len(logs.records), 1)

    def test_espn_down_no_cache_is_none(self):
        down, _ = board_source(fail=True)
        with self.assertLogs("coax.guide.schedule", "WARNING"):
            self.assertIsNone(schedule.espn_games("soccer/eng.1", "20261203", get_json=down))

    def test_failure_not_retried_for_ten_minutes(self):
        down, calls = board_source(fail=True)
        with self.assertLogs("coax.guide.schedule", "WARNING"):
            self.assertIsNone(schedule.espn_games("soccer/eng.1", "20261203", get_json=down))
        self.now = NOW + datetime.timedelta(minutes=9)
        self.assertIsNone(schedule.espn_games("soccer/eng.1", "20261203", get_json=down))
        self.assertEqual(len(calls), 1)
        self.now = NOW + datetime.timedelta(minutes=11)
        get_json, calls = board_source()
        self.assertEqual(len(schedule.espn_games("soccer/eng.1", "20261203", get_json=get_json)), 2)
        self.assertEqual(len(calls), 1)

    def test_cached_reads_no_network(self):
        self.assertIsNone(schedule.cached_games("soccer/eng.1", "20261203"))
        self.assertIsNone(schedule.cached_teams("soccer/eng.1"))
        get_json, _ = board_source()
        schedule.espn_games("soccer/eng.1", "20261203", get_json=get_json)
        self.now = NOW + datetime.timedelta(days=3)    # stale: still read, never refreshed
        with mock.patch.object(events, "_espn_json", side_effect=AssertionError("network")):
            self.assertEqual(len(schedule.cached_games("soccer/eng.1", "20261203")), 2)

    def test_refresh_fetches_tagged_team_leagues(self):
        cfg = {"providers": [
            {"id": "p1", "groups": ["EPL", "NBA"], "event_groups": {
                "EPL": {"kind": "teams", "league": "soccer/eng.1"},
                "NBA": {"kind": "teams", "league": "basketball/nba"},     # not selected below
                "PPV": {"kind": "slots", "zone": "UTC"}}},
            {"id": "p2", "enabled": False, "groups": ["X"], "event_groups": {"X": {"kind": "teams",
                                                                                  "league": "hockey/nhl"}}}]}
        cfg["providers"][0]["groups"] = ["EPL", "PPV"]
        get_json, calls = board_source()
        teams = {"sports": [{"leagues": [{"teams": [{"team": {"displayName": "Arsenal"}}]}]}]}
        schedule.refresh(cfg, get_json=lambda url: teams if "/teams" in url else get_json(url))
        self.assertEqual(sorted(c.split("dates=")[1][:8] for c in calls), ["20261202", "20261203", "20261204"])
        self.assertTrue(all("soccer/eng.1/" in c for c in calls))
        self.assertEqual(schedule.cached_teams("soccer/eng.1")[0]["name"], "Arsenal")

    TWO_LEAGUES = {"providers": [{"id": "p1", "groups": ["EPL", "NBA"], "event_groups": {
        "EPL": {"kind": "teams", "league": "soccer/eng.1"}, "NBA": {"kind": "teams", "league": "basketball/nba"}}}]}

    def test_refresh_stops_after_first_connection_error(self):
        down, calls = board_source(fail=True)
        with self.assertLogs("coax.guide.schedule", "WARNING") as logs:
            schedule.refresh(self.TWO_LEAGUES, get_json=down)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len([r for r in logs.records if "skipped" in r.getMessage()]), 1)

    def test_refresh_stops_at_the_deadline(self):
        get_json, calls = board_source()
        clock = [0.0]

        def slow(url):
            clock[0] += 25     # each answer takes 25 s
            return get_json(url)
        fake_time = mock.Mock(monotonic=lambda: clock[0])
        with mock.patch.object(schedule, "time", fake_time), \
                self.assertLogs("coax.guide.schedule", "WARNING") as logs:
            schedule.refresh(self.TWO_LEAGUES, get_json=slow)
        self.assertEqual(len(calls), 3)     # 0 s, 25 s, 50 s; the fourth would start at 75 s, past 60 s
        self.assertEqual(len([r for r in logs.records if "skipped" in r.getMessage()]), 1)

    def test_team_list_failure_backs_off(self):
        get_json, _ = board_source()
        team_calls = []

        def teams_down(url):
            if "/teams" in url:
                team_calls.append(url)
                raise OSError("ESPN not reachable")
            return get_json(url)
        cfg = {"providers": [{"id": "p1", "groups": ["EPL"],
                              "event_groups": {"EPL": {"kind": "teams", "league": "soccer/eng.1"}}}]}
        with self.assertLogs("coax.guide", "WARNING"):
            schedule.refresh(cfg, get_json=teams_down)
        self.assertEqual(len(team_calls), 1)
        self.now = NOW + datetime.timedelta(minutes=9)
        schedule.refresh(cfg, get_json=teams_down)
        self.assertEqual(len(team_calls), 1)
        self.now = NOW + datetime.timedelta(minutes=11)
        with self.assertLogs("coax.guide", "WARNING"):
            schedule.refresh(cfg, get_json=teams_down)
        self.assertEqual(len(team_calls), 2)

    def test_leagues_and_dispatch(self):
        self.assertEqual(set(schedule.ESPN_LEAGUES), set(events.ESPN_BOARDS))
        self.assertEqual(schedule.ESPN_LEAGUES["soccer/eng.1"], "Premier League")
        self.assertEqual(schedule.ESPN_LEAGUES["football/nfl"], "NFL")
        self.assertIsNone(schedule.team_games({}, "curling/nowhere", "20261203"))
        get_json, _ = board_source()
        with mock.patch.object(events, "_espn_json", get_json):
            self.assertEqual(len(schedule.team_games({}, "soccer/eng.1", "20261203")), 2)

    def test_existing_espn_game_lookup_unchanged(self):
        from tests import test_guide_events as t
        get_json, _ = t.fake_boards()
        self.now = t.NOW.astimezone(UTC)
        g = events.Espn(get_json=get_json).game(t.parse("ESPN+ 110: Georgia Southern vs. Kentucky @ Oct 30 7:00PM ET"))
        self.assertEqual((g["league"], g["name"], g["genre"]), ("NCAA Men's Soccer", "Georgia Southern at Kentucky", "Soccer"))
        self.assertEqual(g["teams"], [("Kentucky", ""), ("Georgia Southern", "")])


if __name__ == "__main__":
    unittest.main()
