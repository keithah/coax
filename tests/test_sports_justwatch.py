"""app.sports.justwatch against recorded answers (tests/fixtures/sports/justwatch-*, trimmed from live JustWatch
answers of Dec 11, 2026 for Dec 12 in Spain; the site page is cut to its hreflang links). No network."""

import copy
import datetime
import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

from app import guide
from app.guide import events, schedule
from app.sports import index, justwatch, sources
from app.sports.guide import session

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "sports")
NOW = datetime.datetime(2026, 12, 11, 18, 0, tzinfo=datetime.timezone.utc)


def load(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read() if name.endswith(".html") else json.load(f)


class Fake:
    """post_json: the day page, or the one-competition answer when the filter names a competition."""
    def __init__(self, pages=None, fail=False):
        self.pages = pages or [load("justwatch-es-20261212.json")]
        self.fail, self.asked = fail, []

    def __call__(self, url, body):
        self.asked.append(body["variables"])
        if self.fail:
            raise urllib.error.URLError("down")
        if body["variables"]["filter"].get("competitionIds"):
            return load("justwatch-es-20261212-ncaa.json")
        return self.pages[min(len(self.asked) - 1, len(self.pages) - 1)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for patch in (mock.patch.object(guide, "CACHE_DIR", self.tmp.name),
                      mock.patch.object(events, "clock", lambda: NOW),
                      mock.patch.dict(schedule._failed, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)


class DayTest(Base):
    def test_day(self):
        fake = Fake()
        games = justwatch.day("es", "20261212", fake)
        self.assertEqual(len(fake.asked), 2)
        first, whole = fake.asked
        self.assertEqual(first["country"], "ES")
        self.assertEqual(first["filter"]["startAt"], {"from": "2026-12-12T05:00:00Z", "to": "2026-12-13T05:00:00Z"})
        self.assertLessEqual(first["first"] * first["bucketSize"] * 680 + 100, 350000)
        # NCAA has 347 games on the day and only 3 in the page: asked again on its own
        self.assertEqual((whole["filter"]["competitionIds"], whole["first"], whole["bucketSize"]),
                         (["scn-bkb-44650965"], 1, 347))
        self.assertEqual(len(games), 4 + 3 + 4)
        betis = next(g for g in games if g["id"] == "se-foo-54955895")
        self.assertEqual(betis, {
            "source": "justwatch", "id": "se-foo-54955895", "sport": "Unamerican Football", "country": "",
            "league": "LaLiga", "league_id": "scn-foo-2164036", "kind": "league",
            "start": int(datetime.datetime(2026, 12, 12, 20, tzinfo=datetime.timezone.utc).timestamp()),
            "stop": None, "title": "Real Betis Seville vs Racing Santander",
            "teams": [betis["teams"][0], betis["teams"][1]],
            "broadcasts": [{"country": "ES", "name": "DAZN", "kind": "streaming"},
                           {"country": "ES", "name": "Movistar Plus+ Deportes", "kind": "streaming"}]})
        self.assertEqual([t["name"] for t in betis["teams"]], ["Racing Santander", "Real Betis Seville"])
        self.assertTrue(betis["teams"][1]["logo"].startswith("https://images.justwatch.com/icon/"))
        self.assertNotIn("{", betis["teams"][1]["logo"])
        self.assertEqual({g["sport"] for g in games}, {"Basketball", "Unamerican Football"})

    def test_college_leagues_are_american(self):
        page = load("justwatch-es-20261212.json")
        comp = page["data"]["sportEventBucketsV2"]["edges"][0]["key"]["competition"]
        e = page["data"]["sportEventBucketsV2"]["edges"][0]["node"]["edges"][0]["node"]
        for name, country in (("NCAA Regular Season", "United States"), ("FBS Post Season", "United States"),
                              ("LaLiga", ""), ("Copa del Rey", "")):
            got = justwatch._game(e, dict(comp, content=dict(comp["content"], name=name)), "ES")
            self.assertEqual(got["country"], country, name)

    def test_every_sport_type_has_a_label(self):
        # JustWatch's SportType enum: the site's own bundle (Dec 12, 2026), every other name refused by the server
        for sport in ("AMERICAN_FOOTBALL", "BASEBALL", "BASKETBALL", "CRICKET", "ESPORTS_CSGO", "ESPORTS_DOTA2",
                      "ESPORTS_LOL", "FOOTBALL", "FORMULA_RACING", "ICE_HOCKEY", "NASCAR", "RUGBY", "TENNIS"):
            self.assertIn(sport, justwatch.SPORTS)
        page = load("justwatch-es-20261212.json")
        comp = page["data"]["sportEventBucketsV2"]["edges"][0]["key"]["competition"]
        e = page["data"]["sportEventBucketsV2"]["edges"][0]["node"]["edges"][0]["node"]
        self.assertEqual(justwatch._game(dict(e, sport="ESPORTS_LOL"), comp, "ES")["sport"], "Esports")

    def test_tv_and_skipped(self):
        page = load("justwatch-es-20261212.json")
        edges = page["data"]["sportEventBucketsV2"]["edges"]
        milan = edges[1]["node"]["edges"][0]["node"]
        milan["offers"][0]["monetizationType"] = "LINEAR_FREE"
        edges[1]["node"]["edges"][1]["node"]["content"]["status"] = "POSTPONED"
        games = justwatch.day("ES", "20261212", Fake([page]))
        self.assertEqual(next(g for g in games if g["id"] == milan["id"])["broadcasts"],
                         [{"country": "ES", "name": "DAZN", "kind": "tv"}])
        self.assertEqual(len(games), 10)

    def test_pages(self):
        one = load("justwatch-es-20261212.json")
        one["data"]["sportEventBucketsV2"]["pageInfo"] = {"endCursor": "Mw==", "hasNextPage": True}
        two = copy.deepcopy(load("justwatch-es-20261212.json"))
        two["data"]["sportEventBucketsV2"]["edges"] = two["data"]["sportEventBucketsV2"]["edges"][2:]
        fake = Fake([one, two])
        games = justwatch.day("ES", "20261212", fake)
        pages = [v for v in fake.asked if not v["filter"].get("competitionIds")]
        self.assertEqual([v.get("after") for v in pages], [None, "Mw=="])
        self.assertEqual(len(games), 11)     # the repeated LaLiga games are kept once

    def test_fail_soft(self):
        refused = {"errors": [{"message": "operation has complexity 373000100, which exceeds the limit of 350000"}],
                   "data": None}
        fake = Fake([refused])
        with self.assertLogs("coax.sports.justwatch", "WARNING") as logs:
            self.assertIsNone(justwatch.day("ES", "20261212", fake))
        self.assertIn("complexity", logs.output[0])
        self.assertIsNone(justwatch.day("ES", "20261212", fake))   # backed off: not asked again
        self.assertEqual(len(fake.asked), 1)
        down = Fake(fail=True)
        with self.assertLogs("coax.sports.justwatch", "WARNING"):
            self.assertIsNone(justwatch.day("US", "20261212", down))
        self.assertIsNotNone(justwatch.day("GB", "20261212", Fake()))

    def test_http_status_is_logged_and_429_stops_every_country(self):
        def refuse(code):
            def post(url, body):
                asked.append(body["variables"]["country"])
                raise urllib.error.HTTPError(url, code, "refused", {}, None)
            return post
        asked = []
        with self.assertLogs("coax.sports.justwatch", "WARNING") as logs:
            self.assertIsNone(justwatch.day("ES", "20261223", refuse(503)))
        self.assertIn("HTTP 503", logs.output[0])
        self.assertNotIn("http", logs.output[0].replace("HTTP 503", ""))     # never the address
        self.assertIsNotNone(justwatch.day("GB", "20261212", Fake()))        # one refused day stops no other
        with self.assertLogs("coax.sports.justwatch", "WARNING") as logs:
            self.assertIsNone(justwatch.day("US", "20261223", refuse(429)))
        self.assertIn("HTTP 429", logs.output[0])
        self.assertEqual(justwatch.sources.why["justwatch"], "HTTP 429")
        fake = Fake()
        self.assertIsNone(justwatch.day("GB", "20261212", fake))    # too many requests: nobody asks for a while
        self.assertEqual(fake.asked, [])
        with mock.patch.object(events, "clock", lambda: NOW + datetime.timedelta(seconds=schedule.FAIL_SECONDS)):
            self.assertIsNotNone(justwatch.day("GB", "20261212", fake))


class CountriesTest(Base):
    def test_countries(self):
        found = justwatch.countries(lambda url: load("justwatch-site.html"))
        self.assertEqual(len(found), 26)
        self.assertIn("GB", found)
        self.assertNotIn("UK", found)
        self.assertEqual(found, sorted(found))

        def down(url):
            raise urllib.error.URLError("down")
        self.assertEqual(justwatch.countries(down), found)     # kept in the cache

    def test_countries_down(self):
        def down(url):
            raise urllib.error.URLError("down")
        with self.assertLogs("coax.sports.justwatch", "WARNING"):
            self.assertIsNone(justwatch.countries(down))


class RacingTest(Base):
    """Racing is MultiStepSportEvent: the steps of a weekend, each with its own start and offers. The fixtures are
    live answers of Dec 11, 2026 (US): the day of May 2 cut to its racing and one football game, and Formula 1's
    Abu Dhabi weekend."""

    def test_steps_are_games(self):
        games = justwatch.day("US", "20260502", Fake([load("justwatch-us-20260502.json")]))
        racing = [g for g in games if g["sport"] == "Motorsport"]
        self.assertEqual([(g["id"], g["league"], g["title"], session(g), g["start"]) for g in racing], [
            ("se-for-53252173", "Formula 1", "Miami Grand Prix 2026 Sprint", "sprint", 1777737600),
            ("se-for-53252170", "Formula 1", "Miami Grand Prix 2026 Qualifying", "qualifying", 1777752000),
            # the step a day before its race, named like the race: the qualifying
            ("se-nas-52859892", "NASCAR Cup Series",
             "NASCAR Cup Series at Texas Würth 400 presented by LIQUI MOLY Qualifying", "qualifying", 1777743600),
            # the weekend listed beside its race (se-nas-52860065, no offers) is not a second game
            ("se-nas-52860067", "NASCAR O'Reilly Auto Parts Series",
             "NASCAR O'Reilly Auto Parts Series at Texas Andy's Frozen Custard 340", "race", 1777750200)])
        self.assertEqual({(tuple(g["teams"]), g["country"]) for g in racing}, {((), "")})
        self.assertEqual((racing[0]["stop"], racing[0]["league_id"]), (1777741200, "scn-for-1422294"))
        self.assertEqual(racing[0]["broadcasts"], [
            {"country": "US", "name": "F1 on Apple TV", "kind": "streaming"},
            {"country": "US", "name": "Apple TV Amazon Channel", "kind": "streaming"}])
        self.assertEqual(len(games), 5)     # the football game is still read
        self.assertIn("... on MultiStepSportEvent", justwatch.QUERY)     # not sent without it: the fixture has it

    def test_every_step_name_has_its_session(self):
        rows = load("justwatch-us-20261204-f1.json")["data"]["sportEventBucketsV2"]["edges"][0]
        games = [justwatch._game(x["node"], rows["key"]["competition"], "US") for x in rows["node"]["edges"]]
        self.assertEqual([(g["title"], session(g)) for g in games], [
            ("Abu Dhabi Grand Prix 2026 Practice 1", "practice"), ("Abu Dhabi Grand Prix 2026 Practice 2", "practice"),
            ("Abu Dhabi Grand Prix 2026 Practice 3", "practice"), ("Abu Dhabi Grand Prix 2026 Qualifying", "qualifying"),
            ("Abu Dhabi Grand Prix 2026 Race", "race")])

    def test_a_weekend_without_steps_is_one_game(self):
        page = load("justwatch-us-20260502.json")
        oreilly = page["data"]["sportEventBucketsV2"]["edges"][-1]["node"]
        oreilly["edges"], oreilly["totalCount"] = oreilly["edges"][:1], 1
        games = justwatch.day("US", "20260502", Fake([page]))
        self.assertEqual([g["title"] for g in games if "O'Reilly" in g["league"]],
                         ["NASCAR O'Reilly Auto Parts Series at Texas"])

    def test_sessions_merge_with_espn_and_thesportsdb(self):
        def keys(now, *answers):
            raw = {(a[0]["source"], "", "d"): (now, a) for a in answers}
            return [(g["key"], [m["source"] for m in g["sources_of"]], [b["name"] for b in g["broadcasts"]])
                    for g in index._build(raw, now)["games"] if g["league"]["name"] == "Formula 1"]
        with open(os.path.join(FIX, "racing-f1-20260501.json"), encoding="utf-8") as f:
            espn = sources._espn_games(json.load(f)["events"][0], "racing", {
                "sport": "racing", "slug": "f1", "id": "2030", "name": "Formula 1", "country": "", "kind": "league"})
        jw = justwatch.day("US", "20260502", Fake([load("justwatch-us-20260502.json")]))
        apple = ["Apple TV", "F1 on Apple TV", "Apple TV Amazon Channel"]
        self.assertEqual(keys(1777600000, espn, jw), [
            ("espn:401839053", ["espn"], ["Apple TV"]), ("espn:401839054", ["espn"], ["Apple TV"]),     # FP1, shootout
            ("espn:401839055", ["espn", "justwatch"], apple),       # the sprint, not the shootout the day before
            ("espn:401839056", ["espn", "justwatch"], apple), ("espn:401839057", ["espn"], ["Apple TV"])])
        jw = justwatch.day("US", "20261205", Fake([load("justwatch-us-20261204-f1.json")]))
        with open(os.path.join(FIX, "sportsdb-eventsday-2026-12-05-motorsport.json"), encoding="utf-8") as f:
            tsdb = [sources._sportsdb_game(e) for e in json.load(f)["events"]]
        self.assertEqual(keys(1796400000, jw, tsdb), [
            ("justwatch:se-for-56676809", ["justwatch", "thesportsdb"], ["F1 on Apple TV"]),
            ("justwatch:se-for-56676812", ["justwatch", "thesportsdb"], ["F1 on Apple TV"])])


if __name__ == "__main__":
    unittest.main()
