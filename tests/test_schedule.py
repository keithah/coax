import datetime
import json
import os
import tempfile
import unittest
from unittest import mock

from app import guide
from app.guide import events, schedule

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "guide")
BOARDS = os.path.join(FIXTURES, "espn-scoreboards.json")
KEY = "k3y-Secret-77"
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


def tsdb_source(fail=False):
    """A fake TheSportsDB (and ESPN: ESPN's answers are fail-able separately) over the recorded answers."""
    def load(name):
        with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
            return json.load(f)
    answers = {"all_leagues.php": load("thesportsdb-leagues.json"), "eventsday.php": load("thesportsdb-eventsday.json"),
               "search_all_teams.php": load("thesportsdb-teams.json")}
    calls = []

    def get_json(url):
        calls.append(url)
        if fail:
            raise OSError("TheSportsDB not reachable: " + url)
        return answers[url.split("/json/", 1)[1].split("/", 1)[1].split("?", 1)[0]]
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
                "NBA": {"kind": "teams", "league": "soccer/aus.1"},     # not selected below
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
        "EPL": {"kind": "teams", "league": "soccer/eng.1"}, "NBA": {"kind": "teams", "league": "soccer/aus.1"}}}]}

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

    def test_leagues(self):
        self.assertEqual(set(schedule.ESPN_LEAGUES), set(events.ESPN_BOARDS))
        self.assertEqual(schedule.ESPN_LEAGUES["soccer/eng.1"], "Premier League")
        self.assertEqual(schedule.ESPN_LEAGUES["football/nfl"], "NFL")
        get_json, _ = board_source()
        self.assertEqual(len(schedule.espn_games("soccer/eng.1", "20261203", get_json)), 2)

    def test_existing_espn_game_lookup_unchanged(self):
        from tests import test_guide_events as t
        get_json, _ = t.fake_boards()
        self.now = t.NOW.astimezone(UTC)
        g = events.Espn(get_json=get_json).game(t.parse("ESPN+ 110: Georgia Southern vs. Kentucky @ Oct 30 7:00PM ET"))
        self.assertEqual((g["league"], g["name"], g["genre"]), ("NCAA Men's Soccer", "Georgia Southern at Kentucky", "Soccer"))
        self.assertEqual(g["teams"], [("Kentucky", ""), ("Georgia Southern", "")])

    TSDB_CFG = {"thesportsdb_key": KEY, "providers": [{"id": "p1", "groups": ["EPL", "X"], "event_groups": {
        "EPL": {"kind": "teams", "league": "soccer/eng.1"}, "X": {"kind": "teams", "league": "tsdb:4328"}}}]}

    def test_sportsdb_games_parsed(self):
        get_json, calls = tsdb_source()
        games = schedule.sportsdb_games(KEY, "4328", "20261206", get_json=get_json)
        self.assertEqual(calls, ["https://www.thesportsdb.com/api/v1/json/%s/eventsday.php?d=2026-12-06&l=4328" % KEY])
        self.assertEqual(games, [{
            "id": "tsdb-2494131", "league": "English Premier League", "name": "Sunderland at Newcastle United",
            "start": datetime.datetime(2026, 12, 6, 14, 0, tzinfo=UTC), "stop": None,
            "teams": ["Sunderland", "Newcastle United"],
            "home_logo": "https://r2.thesportsdb.com/images/media/team/badge/kwaz8w1793219401.png",
            "place": "St James Park", "source": "thesportsdb"}])
        self.assertEqual(schedule.cached_games("tsdb:4328", "20261206"), games)
        schedule.sportsdb_games(KEY, "4328", "20261206", get_json=get_json)
        self.assertEqual(len(calls), 1)    # fresh in the cache

    def test_sportsdb_leagues_cached_seven_days(self):
        get_json, calls = tsdb_source()
        leagues = schedule.sportsdb_leagues(KEY, get_json=get_json)
        self.assertEqual(leagues["4328"], "English Premier League")
        self.now = NOW + datetime.timedelta(days=6)
        schedule.sportsdb_leagues(KEY, get_json=get_json)
        self.assertEqual(len(calls), 1)
        self.now = NOW + datetime.timedelta(days=8)
        schedule.sportsdb_leagues(KEY, get_json=get_json)
        self.assertEqual(len(calls), 2)
        self.now = NOW + datetime.timedelta(days=20)
        down, _ = tsdb_source(fail=True)
        with self.assertLogs("coax.guide.schedule", "WARNING"):
            self.assertEqual(schedule.sportsdb_leagues(KEY, get_json=down), leagues)    # the old copy

    def test_refresh_fetches_tsdb_league_games_and_teams(self):
        get_json, calls = tsdb_source()
        espn, _ = board_source()
        cfg = {"thesportsdb_key": KEY, "providers": [{"id": "p1", "groups": ["X"], "event_groups": {
            "X": {"kind": "teams", "league": "tsdb:4328"}}}]}
        schedule.refresh(cfg, get_json=lambda url: get_json(url) if "thesportsdb" in url else espn(url))
        self.assertEqual(sorted(c.split("d=")[1][:10] for c in calls if "eventsday" in c),
                         ["2026-12-02", "2026-12-03", "2026-12-04"])
        self.assertEqual(schedule.cached_teams("tsdb:4328"), [{"name": "Arsenal", "abbreviation": "ARS",
            "logo": "https://r2.thesportsdb.com/images/media/team/badge/uyhbfe1612467038.png"}])
        self.assertEqual(schedule.cached_games("tsdb:4328", "20261203")[0]["source"], "thesportsdb")
        n = len(calls)
        schedule.refresh(cfg, get_json=lambda url: get_json(url))     # everything fresh: nothing asked
        self.assertEqual(len(calls), n)

    def test_fallback_only_with_key(self):
        down, _ = board_source(fail=True)
        tsdb, calls = tsdb_source()
        cfg = {"providers": [{"id": "p1", "groups": ["EPL"], "event_groups": {
            "EPL": {"kind": "teams", "league": "soccer/eng.1"}}}]}
        fetch = lambda url: tsdb(url) if "thesportsdb" in url else down(url)    # noqa: E731
        with self.assertLogs("coax.guide.schedule", "WARNING"):
            schedule.refresh(cfg, get_json=fetch)
        self.assertEqual(calls, [])
        self.assertIsNone(schedule.cached_games("soccer/eng.1", "20261203"))
        schedule._failed.clear()
        with self.assertLogs("coax.guide.schedule", "WARNING"):
            schedule.refresh(dict(cfg, thesportsdb_key=KEY), get_json=fetch)
        games = schedule.cached_games("soccer/eng.1", "20261203")
        self.assertEqual(games[0]["source"], "thesportsdb")
        self.assertTrue(any("eventsday" in c and "l=4328" in c for c in calls))    # "Premier League" -> 4328

    def test_fallback_keeps_asking_espn(self):
        down, _ = board_source(fail=True)
        tsdb, _ = tsdb_source()
        cfg = dict(self.TSDB_CFG, providers=[self.TSDB_CFG["providers"][0]])
        cfg["providers"][0] = dict(cfg["providers"][0], groups=["EPL"])
        with self.assertLogs("coax.guide.schedule", "WARNING"):
            schedule.refresh(cfg, get_json=lambda url: tsdb(url) if "thesportsdb" in url else down(url))
        self.now = NOW + datetime.timedelta(minutes=11)    # ESPN's backoff is over and the filled copy is stale
        up, calls = board_source()
        schedule.refresh(cfg, get_json=lambda url: tsdb(url) if "thesportsdb" in url else up(url))
        self.assertEqual(schedule.cached_games("soccer/eng.1", "20261203")[0]["source"], "espn")

    def test_filled_copy_refreshed_while_espn_down(self):
        # TheSportsDB first has no game today, then adds one: the empty filled copy must not stick while ESPN is down.
        down, _ = board_source(fail=True)
        tsdb, _ = tsdb_source()
        today = {"events": []}

        def fetch(url):
            if "thesportsdb" not in url:
                return down(url)
            if "eventsday" in url and "d=2026-12-03" in url:
                return today
            return tsdb(url)
        cfg = {"thesportsdb_key": KEY, "providers": [{"id": "p1", "groups": ["EPL"], "event_groups": {
            "EPL": {"kind": "teams", "league": "soccer/eng.1"}}}]}
        with self.assertLogs("coax.guide.schedule", "WARNING"):
            schedule.refresh(cfg, get_json=fetch)
        self.assertEqual(schedule.cached_games("soccer/eng.1", "20261203"), [])
        today = {"events": [dict(e, strTimestamp="2026-12-03T20:00:00")
                            for e in tsdb("x/json/k/eventsday.php")["events"]]}
        self.now = NOW + datetime.timedelta(minutes=61)    # ESPN's backoff and TheSportsDB's cached day both over
        with self.assertLogs("coax.guide.schedule", "WARNING"):
            schedule.refresh(cfg, get_json=fetch)
        games = schedule.cached_games("soccer/eng.1", "20261203")
        self.assertEqual([(g["source"], g["start"]) for g in games],
                         [("thesportsdb", datetime.datetime(2026, 12, 3, 20, tzinfo=UTC))])

    def test_fallback_never_overwrites_cached_espn(self):
        up, _ = board_source()
        cfg = {"thesportsdb_key": KEY, "providers": [{"id": "p1", "groups": ["A", "B"], "event_groups": {
            "A": {"kind": "teams", "league": "soccer/eng.1"}, "B": {"kind": "teams", "league": "soccer/aus.1"}}}]}
        for league in ("soccer/eng.1", "soccer/aus.1"):
            for day in schedule.days_around(NOW):
                schedule.espn_games(league, day, up)
        self.now = NOW + datetime.timedelta(hours=2)    # stale: ESPN is asked again
        schedule._failed.clear()
        down, calls = board_source(fail=True)
        tsdb, _ = tsdb_source()
        with self.assertLogs("coax.guide.schedule", "WARNING"):
            schedule.refresh(cfg, get_json=lambda url: tsdb(url) if "thesportsdb" in url else down(url))
        self.assertEqual(len(calls), 1)    # ESPN stopped at the first error
        for league in ("soccer/eng.1", "soccer/aus.1"):
            for day in schedule.days_around(NOW):
                games = schedule.cached_games(league, day)
                self.assertTrue(games and all(g["source"] == "espn" for g in games), (league, day))

    def test_a_skipped_request_leaves_no_backoff(self):
        class Stopped:
            def __call__(self, url):
                raise schedule._Stop()
        self.assertEqual(schedule.sportsdb_leagues(KEY, get_json=Stopped()), {})
        self.assertIsNone(schedule.sportsdb_games(KEY, "4328", "20261206", get_json=Stopped()))
        self.assertEqual(schedule._failed, {})
        tsdb, calls = tsdb_source()
        self.assertEqual(schedule.sportsdb_leagues(KEY, get_json=tsdb)["4328"], "English Premier League")
        self.assertEqual(len(schedule.sportsdb_games(KEY, "4328", "20261206", get_json=tsdb)), 1)
        # the deadline: nothing asked, nothing marked failed, the next refresh tries again
        schedule._failed.clear()
        clock = iter([0.0] + [999.0] * 50)
        fake_time = mock.Mock(monotonic=lambda: next(clock))
        cfg = dict(self.TSDB_CFG)
        with mock.patch.object(schedule, "time", fake_time), self.assertLogs("coax.guide.schedule", "WARNING"):
            schedule.refresh(cfg, get_json=lambda url: self.fail("asked " + url))
        self.assertEqual({k for k in schedule._failed if k[1] != "teams"}, set())
        self.assertFalse([k for k in schedule._failed if k[1] == "teams"])

    def test_sportsdb_match(self):
        leagues = {"1": "English Premier League", "2": "Scottish Premier League", "3": "NFL"}
        self.assertEqual(schedule.sportsdb_match("Premier League", leagues), "1")    # by alias
        self.assertEqual(schedule.sportsdb_match("NFL", leagues), "3")
        self.assertIsNone(schedule.sportsdb_match("Premier Division", leagues))
        self.assertIsNone(schedule.sportsdb_match("Premier League", {"2": "Scottish Premier League",
                                                                    "4": "Welsh Premier League"}))    # ambiguous

    def test_tsdb_down_does_not_block_espn_and_stops_once(self):
        espn, calls = board_source()
        tsdb, tcalls = tsdb_source(fail=True)
        with self.assertLogs("coax.guide.schedule", "WARNING") as logs:
            schedule.refresh(self.TSDB_CFG, get_json=lambda url: tsdb(url) if "thesportsdb" in url else espn(url))
        self.assertEqual(len(calls), 4)     # three scoreboards and the team list
        self.assertEqual(len(tcalls), 1)
        self.assertEqual(len([r for r in logs.records if "skipped" in r.getMessage()]), 1)

    def test_tsdb_league_fetched_only_with_key(self):
        tsdb, calls = tsdb_source()
        cfg = {"providers": [{"id": "p1", "groups": ["X"], "event_groups": {
            "X": {"kind": "teams", "league": "tsdb:4328"}}}]}
        schedule.refresh(cfg, get_json=tsdb)
        self.assertEqual(calls, [])
        self.assertIsNone(schedule.cached_games("tsdb:4328", "20261203"))
        schedule.refresh(dict(cfg, thesportsdb_key=KEY), get_json=tsdb)
        self.assertEqual(len([c for c in calls if "eventsday" in c]), 3)

    def test_key_never_logged(self):
        down, _ = tsdb_source(fail=True)
        espn_down, _ = board_source(fail=True)
        import logging
        records = []

        class Grab(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage() + " " + (logging.Formatter().formatException(record.exc_info)
                                                           if record.exc_info else ""))
        handler = Grab()
        logging.getLogger("coax").addHandler(handler)
        self.addCleanup(logging.getLogger("coax").removeHandler, handler)
        logging.getLogger("coax").setLevel(logging.DEBUG)
        schedule.sportsdb_leagues(KEY, get_json=down)
        schedule.sportsdb_games(KEY, "4328", "20261206", get_json=down)
        schedule.refresh(self.TSDB_CFG, get_json=lambda url: down(url) if "thesportsdb" in url else espn_down(url))
        self.assertTrue(records)
        self.assertFalse([r for r in records if KEY in r], records)

    def test_hub_redacts_the_key(self):
        from app import hub
        cfg = {"thesportsdb_key": KEY, "providers": []}
        hub._SECRETS_FROM[0] = None
        hub._learn_secrets(cfg)
        self.addCleanup(lambda: (hub._SECRETS.clear(), hub._SECRETS_FROM.__setitem__(0, None)))
        text = hub._redact("GET https://www.thesportsdb.com/api/v1/json/%s/all_leagues.php failed; key %s" % (KEY, KEY))
        self.assertNotIn(KEY, text)
        self.assertNotIn(KEY, hub._redact("https://www.thesportsdb.com/api/v1/json/abc/eventsday.php"))


    def test_hub_does_not_mask_numbers_with_a_short_key(self):
        from app import hub
        hub._SECRETS_FROM[0] = None
        hub._learn_secrets({"thesportsdb_key": "1234", "providers": []})
        self.addCleanup(lambda: (hub._SECRETS.clear(), hub._SECRETS_FROM.__setitem__(0, None)))
        self.assertIn("stream 12345", hub._redact("stream 12345"))     # an ordinary number stays readable
        self.assertNotIn("1234", hub._redact("https://www.thesportsdb.com/api/v1/json/1234/all_leagues.php"))

if __name__ == "__main__":
    unittest.main()


class SportsdbGateTest(unittest.TestCase):
    """Every TheSportsDB request shares one gate: spaced SPORTSDB_GAP apart, and refused by every caller for
    SPORTSDB_COOL after a 429 (the free key's lock-out after a burst made each caller's reads fail in turn)."""

    def setUp(self):
        self.t, self.slept, self.urls = 1000.0, [], []
        schedule._sportsdb_next = schedule._sportsdb_cool = 0.0

    def tearDown(self):
        schedule._sportsdb_next = schedule._sportsdb_cool = 0.0

    def _sleep(self, s):
        self.slept.append(round(s, 2))
        self.t += s

    def _get(self, url):
        return schedule._sportsdb_get(url, sleep=self._sleep, now=lambda: self.t)

    def test_spaced_then_cooled_after_429(self):
        import urllib.error

        def answer(url, timeout):
            self.urls.append(url)
            if url == "busy":
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
            return {"ok": url}
        with mock.patch.object(events, "_espn_json", side_effect=answer):
            self.assertEqual(self._get("a"), {"ok": "a"})
            self.assertEqual(self._get("b"), {"ok": "b"})
            self.assertEqual(self.slept, [schedule.SPORTSDB_GAP])    # the second waited its turn
            with self.assertRaises(urllib.error.HTTPError):
                self._get("busy")
            with self.assertRaises(schedule.SportsdbBusy):
                self._get("c")                                       # refused without a request
            self.assertEqual(self.urls, ["a", "b", "busy"])
            self.t += schedule.SPORTSDB_COOL
            self.assertEqual(self._get("d"), {"ok": "d"})

    def test_premium_key_is_spaced_closer(self):
        with mock.patch.object(events, "_espn_json", return_value={}):
            self._get(schedule._sportsdb_url("123", "eventsday.php?d=2026-12-12"))
            self._get(schedule._sportsdb_url("premium1", "eventsday.php?d=2026-12-12"))
            self._get(schedule._sportsdb_url("premium1", "eventsday.php?d=2026-12-13"))
        self.assertEqual(self.slept, [schedule.SPORTSDB_GAP, schedule.SPORTSDB_PREMIUM_GAP])

    def test_default_fetch_uses_the_gate(self):
        self.assertIs(schedule._sportsdb_fetch(None), schedule._sportsdb_get)

    def test_retry_after_sets_the_cool_down(self):
        import urllib.error

        def busy(url, timeout):
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "300"}, None)
        with mock.patch.object(events, "_espn_json", side_effect=busy):
            with self.assertRaises(urllib.error.HTTPError):
                self._get("busy")
        with self.assertRaises(schedule.SportsdbBusy):
            self._get("c")
        self.t += schedule.SPORTSDB_COOL          # the default cool-down is not enough...
        with self.assertRaises(schedule.SportsdbBusy):
            self._get("c")                          # ...the server's 300 s is
        self.t += 300 - schedule.SPORTSDB_COOL
        with mock.patch.object(events, "_espn_json", return_value={"ok": True}):
            self.assertEqual(self._get("c"), {"ok": True})
