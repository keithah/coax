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
from app.sports import justwatch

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
        self.assertLessEqual(first["first"] * first["bucketSize"] * 373 + 100, 350000)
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


if __name__ == "__main__":
    unittest.main()
