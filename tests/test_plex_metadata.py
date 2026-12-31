"""Plex's details for coax's titles: matching on Plex's metadata service (a fake session answering with real,
trimmed answers), the store on disk, the queue, the backoff, and the details merged into the library's answers."""

import json
import os
import shutil
import tempfile
import unittest

from app.plexserver import metadata as metamod
from app.plexserver.library import PlexLibrary
from app.providers import vod as vodcat
from tests.test_plex_library import EPISODES, VOD, provider

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "plexmeta")


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as handle:
        return json.load(handle)


class Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self.body = body

    def json(self):
        return self.body

    def close(self):
        pass


class FakeService:
    """metadata.provider.plex.tv: Heat by TMDB id or by title and year, Breaking Bad by title, nothing else."""

    def __init__(self):
        self.calls = []
        self.status = 200
        self.trust_env = True

    def get(self, url, params=None, headers=None, timeout=None):
        path = url.split("metadata.provider.plex.tv", 1)[-1] if "plex.tv" in url else url
        self.calls.append((path, dict(params or {}), (headers or {}).get("X-Plex-Token")))
        if self.status != 200:
            return Resp(self.status)
        params = params or {}
        if path == "/library/metadata/matches":
            if params.get("guid") == "tmdb://949" or (params.get("title") == "Heat" and params.get("type") == 1):
                return Resp(200, fixture("match_movie.json"))
            if params.get("title") == "Breaking Bad" and params.get("type") == 2:
                return Resp(200, fixture("match_show.json"))
            return Resp(200, fixture("match_none.json"))
        if path == "/library/metadata/5d7768285af944001f1f708d":
            return Resp(200, fixture("match_movie.json"))
        return Resp(404)


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "cache", "plex-metadata.json")
        self.service = FakeService()
        self.clock = Clock()
        self.sync = self.make()

    def make(self):
        return metamod.MetadataSync(self.path, lambda: "server-token", session=self.service, clock=self.clock,
                                    service="https://metadata.provider.plex.tv", pause=0)


class ExtractTests(Case):
    def test_fields_kept_from_a_real_answer(self):
        fields = metamod.extract(fixture("match_movie.json")["MediaContainer"]["Metadata"][0])
        self.assertEqual(fields["thumb"], "https://image.tmdb.org/t/p/original/ypdRrjalnHFQQsKGqxaMc7HDNGS.jpg")
        self.assertTrue(fields["art"].startswith("https://metadata-static.plex.tv/"))
        self.assertEqual((fields["contentRating"], fields["rating"], fields["audienceRating"]), ("R", 8.4, 9.4))
        self.assertEqual(fields["audienceRatingImage"], "rottentomatoes://image.rating.upright")
        self.assertEqual((fields["studio"], fields["tagline"]), ("Warner Bros. Pictures", "A Los Angeles crime saga."))
        self.assertEqual((fields["originallyAvailableAt"], fields["year"], fields["duration"]),
                         ("1995-12-15", 1995, 10200000))
        self.assertEqual(fields["Genre"], ["Action", "Crime"])
        self.assertEqual(fields["Role"][0], {"tag": "Al Pacino", "role": "Lt. Vincent Hanna",
                                             "thumb": "https://metadata-static.plex.tv/a/people/"
                                                      "a535b193d04e5b04b59c3fdcc23bbff5.jpg"})
        self.assertNotIn("thumb", fields["Role"][2])   # Plex has no photo of him
        self.assertEqual(fields["Director"][0]["tag"], "Michael Mann")
        self.assertEqual(fields["Guid"], ["imdb://tt0113277", "tmdb://949", "tvdb://1305"])

    def test_keys_and_best_match(self):
        self.assertEqual(metamod.key_for("movie", "Heat", 1995, "949"), "movie|tmdb:949")
        self.assertEqual(metamod.key_for("show", "  Breaking   Bad ", 2008, ""), "show|t:breaking bad|2008")
        self.assertEqual(metamod.key_for("movie", "Heat", 0, "0"), "movie|t:heat|")
        found = fixture("match_movie.json")["MediaContainer"]["Metadata"]
        self.assertIsNotNone(metamod.best(found, "movie", 1996))   # a year either side
        self.assertIsNone(metamod.best(found, "movie", 2020))      # a remake's year: no answer
        self.assertIsNone(metamod.best(found, "show", 0))


class SyncTests(Case):
    def catalog(self):
        return {metamod.key_for("movie", "Heat", 1995, "949"): {"kind": "movie", "title": "Heat", "year": 1995,
                                                               "tmdb": "949"},
                metamod.key_for("show", "Breaking Bad", 2008): {"kind": "show", "title": "Breaking Bad",
                                                                "year": 2008, "tmdb": ""},
                metamod.key_for("movie", "Nothing Here", 2001): {"kind": "movie", "title": "Nothing Here",
                                                                 "year": 2001, "tmdb": ""}}

    def test_matches_by_tmdb_then_by_title_and_remembers_misses(self):
        self.sync.set_catalog(self.catalog())
        self.assertEqual(self.sync.run_batch("server-token"), 3)
        self.assertEqual(self.sync.get("movie|tmdb:949")["studio"], "Warner Bros. Pictures")
        self.assertEqual(self.sync.get("show|t:breaking bad|2008")["contentRating"], "TV-MA")
        self.assertIsNone(self.sync.get("movie|t:nothing here|2001"))
        asked = [(p, q) for p, q, _t in self.service.calls]
        self.assertIn(("/library/metadata/matches", {"type": 1, "guid": "tmdb://949"}), asked)
        self.assertIn(("/library/metadata/matches", {"type": 2, "title": "Breaking Bad", "year": 2008}), asked)
        self.assertTrue(all(t == "server-token" for _p, _q, t in self.service.calls))
        self.assertEqual(self.sync.status(), {"total": 3, "done": 3, "matched": 2, "running": False})
        # nothing is due again until the miss is a week old
        self.service.calls.clear()
        self.sync.set_catalog(self.catalog())
        self.assertEqual(self.sync.run_batch("server-token"), 0)
        self.clock.now += metamod.RETRY_NONE + 1
        self.sync.set_catalog(self.catalog())
        self.assertEqual(self.sync.run_batch("server-token"), 1)

    def test_a_catalog_that_could_not_be_read_keeps_the_stored_details(self):
        self.sync.set_catalog(self.catalog())
        self.sync.run_batch("server-token")
        self.sync.set_catalog({}, prune=False)
        self.assertEqual(self.sync.get("movie|tmdb:949")["studio"], "Warner Bros. Pictures")
        self.sync.set_catalog({})   # read and empty: gone for good
        self.assertIsNone(self.sync.get("movie|tmdb:949"))

    def test_store_survives_a_restart(self):
        self.sync.set_catalog(self.catalog())
        self.sync.run_batch("server-token")
        self.sync.save(force=True)
        self.assertFalse(os.path.exists(self.path + ".tmp"))
        again = self.make()
        self.assertEqual(again.get("movie|tmdb:949")["studio"], "Warner Bros. Pictures")
        again.set_catalog(self.catalog())
        self.assertEqual(again.status()["done"], 3)

    def test_titles_on_screen_jump_the_queue(self):
        catalog = {metamod.key_for("movie", "T%d" % n, 2000): {"kind": "movie", "title": "T%d" % n, "year": 2000,
                                                               "tmdb": ""} for n in range(10)}
        catalog.update(self.catalog())
        self.sync.set_catalog(catalog)
        self.sync.want(["show|t:breaking bad|2008", "unknown|key"])
        self.sync.run_batch("server-token")
        self.assertEqual(self.service.calls[0][1].get("title"), "Breaking Bad")

    def test_busy_service_backs_off_without_marking_titles(self):
        self.sync.set_catalog(self.catalog())
        self.service.status = 429
        with self.assertRaises(metamod.Busy):
            self.sync.run_batch("server-token")
        self.assertEqual(self.sync.status()["done"], 0)
        self.service.status = 200
        self.assertEqual(self.sync.run_batch("server-token"), 3)   # asked again first
        self.assertEqual(self.sync.status()["matched"], 2)

    def test_short_match_fetches_the_detail(self):
        short = fixture("match_movie.json")
        entry = short["MediaContainer"]["Metadata"][0]
        for name in ("Genre", "Role", "Director"):
            entry.pop(name)
        original = self.service.get

        def get(url, params=None, headers=None, timeout=None):
            if url.endswith("/matches"):
                self.service.calls.append(("/library/metadata/matches", dict(params), None))
                return Resp(200, short)
            return original(url, params, headers, timeout)
        self.service.get = get
        fields = self.sync.lookup({"kind": "movie", "title": "Heat", "year": 1995, "tmdb": ""}, "t")
        self.assertEqual(fields["Role"][0]["tag"], "Al Pacino")
        self.assertIn(("/library/metadata/5d7768285af944001f1f708d", {}, "t"), self.service.calls)


class MergeTests(unittest.TestCase):
    """The library with the details store: Plex's details in the answers, the provider's where Plex has none."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.saved = (vodcat.catalog.DATA_DIR, vodcat.EPISODE_PAUSE, vodcat.xtream.get_series_episodes)
        self.addCleanup(self.restore)
        vodcat.catalog.DATA_DIR = self.tmp
        vodcat.EPISODE_PAUSE = 0
        vodcat.xtream.get_series_episodes = lambda prov, sid: [dict(e) for e in EPISODES.get(sid, [])]
        vodcat.save("p2", VOD)
        self.config = {"providers": [provider()]}
        self.service = FakeService()
        self.sync = metamod.MetadataSync(os.path.join(self.tmp, "cache", "plex-metadata.json"), lambda: "tok",
                                         session=self.service, pause=0)
        self.lib = PlexLibrary(lambda: self.config, lambda: "", details=self.sync)

    def restore(self):
        vodcat.catalog.DATA_DIR, vodcat.EPISODE_PAUSE, vodcat.xtream.get_series_episodes = self.saved

    def sid(self, group):
        """The library of a group's titles: TV Shows for the series group, else Movies."""
        title = "TV Shows" if group == "Drama" else "Movies"
        return next(d["key"] for d in self.lib.sections()["MediaContainer"]["Directory"] if d["title"] == title)

    def listed(self, group, title):
        items = self.lib.section_all(self.sid(group), 0, 50)["MediaContainer"]["Metadata"]
        return next(i for i in items if i["title"] == title)

    def test_catalog_is_handed_over_and_details_merge(self):
        self.lib.sections()
        self.assertEqual(self.sync.status()["total"], 5)   # Up, Heat, Amélie, Breaking Bad, Lost
        heat = self.listed("Action", "Heat")
        self.assertNotIn("thumb", heat)   # no picture known yet: none is advertised
        self.assertNotIn("duration", heat)
        while self.sync.run_batch("tok"):
            pass
        heat = self.listed("Action", "Heat")
        self.assertEqual(heat["thumb"], "/photo/coax/poster/%s" % heat["ratingKey"])
        self.assertEqual(heat["art"], "/photo/coax/backdrop/%s" % heat["ratingKey"])
        self.assertEqual((heat["contentRating"], heat["audienceRating"], heat["duration"]), ("R", 9.4, 10200000))
        self.assertTrue(heat["summary"].startswith("Neil McCauley"))
        self.assertEqual([g["tag"] for g in heat["Genre"]], ["Action", "Crime"])
        self.assertNotIn("Role", heat)   # cast only in the details
        detail = self.lib.metadata(heat["ratingKey"])["MediaContainer"]["Metadata"][0]
        self.assertEqual((detail["studio"], detail["tagline"]), ("Warner Bros. Pictures", "A Los Angeles crime saga."))
        self.assertEqual(detail["Role"][0]["tag"], "Al Pacino")
        self.assertIsInstance(detail["Role"][0]["id"], int)
        self.assertEqual(detail["Director"][0]["tag"], "Michael Mann")
        self.assertIn({"id": "imdb://tt0113277"}, detail["Guid"])
        self.assertEqual(self.lib.image_url(heat["ratingKey"], "poster"),
                         "https://image.tmdb.org/t/p/original/ypdRrjalnHFQQsKGqxaMc7HDNGS.jpg")
        up = self.listed("Action", "Up")   # no match: the provider's own data
        self.assertEqual((up["summary"], up["thumb"]), ("Balloons.", "/photo/coax/thumb/%s" % up["ratingKey"]))
        crime = self.lib.section_all(self.sid("Action"), None, None, filters={"genre": "crime"})
        self.assertEqual([m["title"] for m in crime["MediaContainer"]["Metadata"]], ["Heat"])

    def test_shows_carry_plex_pictures_and_episodes_keep_provider_data(self):
        self.lib.sections()
        while self.sync.run_batch("tok"):
            pass
        show = self.listed("Drama", "Breaking Bad")
        self.assertEqual(show["thumb"], "/photo/coax/poster/%s" % show["ratingKey"])
        self.assertEqual(show["contentRating"], "TV-MA")
        season = self.lib.metadata(show["ratingKey"], children=True)["MediaContainer"]["Metadata"][0]
        self.assertEqual(season["thumb"], "/photo/coax/poster/%s" % season["ratingKey"])
        episode = self.lib.metadata(season["ratingKey"], children=True)["MediaContainer"]["Metadata"][0]
        self.assertEqual((episode["title"], episode["summary"]), ("Pilot", ""))
        self.assertEqual(episode["grandparentThumb"], show["thumb"])
        self.assertEqual(self.lib.image_url(season["ratingKey"], "poster"),
                         "https://image.tmdb.org/t/p/original/anFx9aTOOYqgS3v7x3R84Kz67ly.jpg")
        self.assertEqual(self.lib.image_url(episode["ratingKey"], "backdrop"),
                         "https://image.tmdb.org/t/p/original/tsRy63Mu5cu8etL1X7ZLyf7UP1M.jpg")

    def test_opening_a_title_asks_for_it_first(self):
        self.lib.sections()
        lost = self.listed("Drama", "Lost")
        self.sync._front.clear()
        self.sync._in_front.clear()
        self.lib.metadata(lost["ratingKey"])
        self.sync.run_batch("tok")
        self.assertEqual(self.service.calls[0][1].get("title"), "Lost")


if __name__ == "__main__":
    unittest.main()
