"""The virtual Plex catalog: what is in it, stable ids, paging, sorting, search, shows opened lazily, parts, XML."""

import os
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET

from app.plexserver import library as lib
from app.plexserver.library import PlexLibrary, to_xml
from app.providers import vod as vodcat

VOD = {
    "movie_groups": ["Action", "Comedy", "Hidden"],
    "series_groups": ["Drama"],
    "movies": [
        {"id": "1", "name": "EN - Up (2009)", "ext": "mkv", "groups": ["Action"], "added": 300,
         "logo": "http://img.example/up.jpg", "plot": "Balloons.", "genre": "Animation, Family", "tmdb": "14160"},
        {"id": "3", "name": "Heat (1995)", "ext": "mp4", "groups": ["Action"], "added": 100},
        {"id": "4", "name": "Amélie (2001)", "ext": "mp4", "groups": ["Comedy"], "added": 400},
        {"id": "5", "name": "The Thing (1982)", "ext": "mp4", "groups": ["Comedy"], "added": 50},
        {"id": "6", "name": "Secret (2020)", "ext": "mp4", "groups": ["Hidden"], "added": 999},
    ],
    "series": [{"id": "s1", "name": "Breaking Bad (2008)", "groups": ["Drama"], "modified": 10,
                "logo": "http://img.example/bb.jpg", "backdrop": "http://img.example/bb-wide.jpg"},
               {"id": "s2", "name": "Lost (2004)", "groups": ["Drama"], "modified": 20}],
}
EPISODES = {
    "s1": [{"id": "e1", "season": 1, "episode": 1, "title": "Breaking Bad - S01E01 - Pilot", "ext": "mkv",
            "secs": 3480, "air": "2008-01-20"},
           {"id": "e2", "season": 1, "episode": 2, "title": "Cat's in the Bag", "ext": "mkv"},
           {"id": "e3", "season": 2, "episode": 1, "title": "Seven Thirty-Seven", "ext": "mkv"}],
    "s2": [{"id": "e9", "season": 1, "episode": 1, "title": "Pilot", "ext": "mp4"}],
}


def provider(**vod):
    base = {"movies": ["Action", "Comedy"], "series": ["Drama"],
            "plex_all": {"movies": ["Action"], "series": ["Drama"]},
            "plex_picks": {"movies": ["4", "6"], "series": []}}
    base.update(vod)
    return {"id": "p2", "name": "Second", "type": "xtream", "lines": [], "vod": base}


class FakeViewState:
    def __init__(self, states=None):
        self.states = dict(states or {})

    def get(self, key):
        return self.states.get(str(key))

    def items(self):
        return dict(self.states)


class LibraryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (vodcat.catalog.DATA_DIR, vodcat.EPISODE_PAUSE, vodcat.xtream.get_series_episodes)
        vodcat.catalog.DATA_DIR = self.tmp
        vodcat.EPISODE_PAUSE = 0
        self.calls = []

        def fake_episodes(prov, series_id):
            self.calls.append(series_id)
            return [dict(e) for e in EPISODES.get(series_id, [])]
        vodcat.xtream.get_series_episodes = fake_episodes
        vodcat.save("p2", {k: v for k, v in VOD.items()})
        self.config = {"providers": [provider()]}
        self.facts = {}
        self.view = FakeViewState()
        self.lib = PlexLibrary(lambda: self.config, lambda: "http://coax.lan:7780/",
                               facts=lambda part: self.facts.get(part["id"]), view_state=self.view)

    def tearDown(self):
        vodcat.catalog.DATA_DIR, vodcat.EPISODE_PAUSE, vodcat.xtream.get_series_episodes = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sid(self, title):
        return int(next(d["key"] for d in self.lib.sections()["MediaContainer"]["Directory"] if d["title"] == title))

    def movies(self, group=None, **kw):
        """The Movies library, or its titles of one group (a Genre tag)."""
        if group:
            kw["filters"] = dict(kw.get("filters") or {}, genre=group)
        return self.lib.section_all(self.sid("Movies"), None, None, **kw)["MediaContainer"]["Metadata"]

    def every_movie(self):
        return self.movies()

    def titles(self, items):
        return [m["title"] for m in items]

    def show_key(self, name):
        return next(s["ratingKey"] for s in self.lib.section_all(self.sid("TV Shows"), None, None)["MediaContainer"]
                    ["Metadata"] if s["title"] == name)


class SelectionTests(LibraryCase):
    def test_plex_add_all_and_picks_from_available_groups(self):
        # Action is Add all; Amélie is a pick from an available group; Secret is a pick from a group that is not
        # available, so it stays out; The Thing is neither.
        self.assertEqual(sorted(self.titles(self.every_movie())), ["Amélie", "Heat", "Up"])
        shows = self.lib.section_all(self.sid("TV Shows"), None, None)["MediaContainer"]["Metadata"]
        self.assertEqual(sorted(self.titles(shows)), ["Breaking Bad", "Lost"])

    def test_provider_switched_off_leaves(self):
        self.config["providers"][0]["enabled"] = False
        self.lib.refresh()
        self.assertEqual([(s["title"], s["count"]) for s in self.lib.section_list()], [("Movies", 0), ("TV Shows", 0)])

    def test_choice_change_is_seen_on_refresh(self):
        self.config["providers"][0]["vod"]["plex_picks"] = {"movies": ["5"], "series": []}
        self.lib.refresh()
        self.assertEqual(sorted(self.titles(self.every_movie())), ["Heat", "The Thing", "Up"])
        self.assertEqual(self.titles(self.movies("Comedy")), ["The Thing"])

    def test_no_plex_choices_means_nothing(self):
        p = provider()
        del p["vod"]["plex_all"], p["vod"]["plex_picks"]
        self.config["providers"] = [p]
        self.lib.refresh()
        self.assertEqual(self.every_movie(), [])


class SectionTests(LibraryCase):
    def test_two_libraries_movies_and_tv_shows(self):
        dirs = self.lib.sections()["MediaContainer"]["Directory"]
        self.assertEqual([(d["type"], d["title"], d["key"]) for d in dirs],
                         [("movie", "Movies", str(lib.MOVIES_SECTION)), ("show", "TV Shows", str(lib.SHOWS_SECTION))])
        self.assertEqual(self.lib.section_list(),
                         [{"id": lib.MOVIES_SECTION, "title": "Movies", "type": "movie", "count": 3},
                          {"id": lib.SHOWS_SECTION, "title": "TV Shows", "type": "show", "count": 2}])
        self.assertIsNone(self.lib.section_all(1, 0, 10))   # the sidecar's control libraries are not ours
        self.assertIsNone(self.lib.section(2))

    def test_groups_are_genre_tags_and_the_genre_menu(self):
        up = next(m for m in self.movies() if m["title"] == "Up")
        self.assertEqual([g["tag"] for g in up["Genre"]], ["Animation", "Family", "Action"])
        self.assertEqual(self.titles(self.movies("Comedy")), ["Amélie"])   # a pick carries its group
        self.assertEqual(sorted(self.titles(self.movies("Action"))), ["Heat", "Up"])
        menu = {d["title"]: d["size"] for d in self.lib.genres(lib.MOVIES_SECTION)["MediaContainer"]["Directory"]}
        self.assertEqual(menu, {"Action": 2, "Animation": 1, "Comedy": 1, "Family": 1})
        shows = {d["title"] for d in self.lib.genres(lib.SHOWS_SECTION)["MediaContainer"]["Directory"]}
        self.assertEqual(shows, {"Drama"})

    def test_group_tags_drop_the_prefix_and_never_repeat_a_genre(self):
        vodcat.save("p2", dict(VOD, movie_groups=VOD["movie_groups"] + ["EN| Kids"], movies=VOD["movies"] + [
            {"id": "60", "name": "Coco (2017)", "groups": ["EN| Kids", "Action"], "genre": "action, Family"}]))
        self.config["providers"][0]["vod"].update(movies=["Action", "Comedy", "EN| Kids"],
                                                  plex_all={"movies": ["Action", "EN| Kids"], "series": ["Drama"]})
        self.lib.refresh()
        coco = next(m for m in self.movies() if m["title"] == "Coco")
        self.assertEqual([g["tag"] for g in coco["Genre"]], ["action", "Family", "Kids"])
        self.assertEqual(self.titles(self.movies("Kids")), ["Coco"])

    def test_a_title_in_two_groups_is_listed_once_with_both_tags(self):
        vod = dict(VOD, movies=[dict(VOD["movies"][0], groups=["Action", "Comedy"])] + VOD["movies"][1:])
        vodcat.save("p2", vod)
        self.config["providers"][0]["vod"]["plex_picks"]["movies"].append("1")
        self.lib.refresh()   # a hand-pick is tagged with every available group it is in
        self.assertEqual(self.titles(self.movies()).count("Up"), 1)
        self.assertIn("Up", self.titles(self.movies("Comedy")))
        up = next(m for m in self.movies() if m["title"] == "Up")
        self.assertEqual(up["librarySectionID"], lib.MOVIES_SECTION)

    def test_several_providers_share_the_two_libraries(self):
        vodcat.save("p3", {"movie_groups": ["Action"], "series_groups": [], "series": [],
                           "movies": [{"id": "7", "name": "Ran (1985)", "groups": ["Action"]}]})
        self.config["providers"].append({"id": "p3", "name": "Other", "type": "xtream",
                                         "vod": {"movies": ["Action"], "plex_all": {"movies": ["Action"]}}})
        self.lib.refresh()
        self.assertEqual([d["title"] for d in self.lib.sections()["MediaContainer"]["Directory"]],
                         ["Movies", "TV Shows"])
        self.assertEqual(sorted(self.titles(self.movies("Action"))), ["Heat", "Ran", "Up"])

    def test_section_rows_keep_to_their_library(self):
        # a show never appears in a movie library's rows, nor a movie in the TV library's
        for sid, kind in ((lib.MOVIES_SECTION, "movie"), (lib.SHOWS_SECTION, "show")):
            for hub in self.lib.hubs(sid)["MediaContainer"]["Hub"]:
                self.assertTrue(all(m["type"] in (kind, "episode") for m in hub.get("Metadata") or []))
            recent = self.lib.section_all(sid, 0, 50, sort="addedAt:desc")["MediaContainer"]["Metadata"]
            self.assertTrue(recent and all(m["type"] == kind for m in recent))

    def test_search_and_hubs_span_every_library(self):
        hubs = {h["type"]: h for h in self.lib.search("e")["MediaContainer"]["Hub"]}
        self.assertEqual(sorted(self.titles(hubs["movie"]["Metadata"])), ["Amélie", "Heat"])
        home = self.lib.hubs()["MediaContainer"]["Hub"]
        self.assertEqual(home[1]["key"], "/hubs/home/recentlyAdded?type=1")
        page = self.lib.recently_added(1, 0, 2)["MediaContainer"]
        self.assertEqual((self.titles(page["Metadata"]), page["totalSize"]), (["Amélie", "Up"], 3))
        shows = self.lib.section_search(self.sid("TV Shows"), "heat")["MediaContainer"]
        self.assertEqual(shows["size"], 0)   # a library's search keeps to that library


class VersionTests(LibraryCase):
    def setUp(self):
        super().setUp()
        movies = VOD["movies"] + [
            {"id": "41", "name": "4K: Amélie (2001)", "ext": "mkv", "groups": ["Action"], "added": 500},
            {"id": "42", "name": "4KDV: Amélie (2001)", "ext": "mkv", "groups": ["Action"], "added": 600},
            {"id": "43", "name": "FR: Amélie (2001)", "ext": "mkv", "groups": ["Action"], "added": 700}]
        series = VOD["series"] + [{"id": "s9", "name": "4K: Lost (2004)", "groups": ["Drama"], "modified": 30}]
        vodcat.save("p2", dict(VOD, movies=movies, series=series))
        self.lib.refresh()

    def amelie(self):
        return [m for m in self.movies() if "Amélie" in m["title"]]

    def test_one_title_per_language_with_a_media_per_tier(self):
        found = self.amelie()
        self.assertEqual(sorted(m["title"] for m in found), ["Amélie", "FR: Amélie"])   # a language is its own title
        merged = next(m for m in found if len(m["Media"]) > 1)
        self.assertEqual(merged["ratingKey"], str(lib.stable_id(lib.NS_MOVIE, "p2", "m", "4")))   # the HD copy's
        self.assertEqual([(m["title"], m["videoResolution"]) for m in merged["Media"]],
                         [("HD", "1080"), ("4K", "4k"), ("4K Dolby Vision", "4k")])
        self.assertTrue(merged["Media"][2]["DOVIPresent"])
        parts = [m["Part"][0]["id"] for m in merged["Media"]]
        self.assertEqual(parts, [lib.stable_id(lib.NS_PART, "p2", "m", i) for i in ("4", "41", "42")])
        self.assertEqual(sorted(g["tag"] for g in merged["Genre"]), ["Action", "Comedy"])
        self.assertFalse(any("4K" in m["title"] for m in self.movies()))   # no tier prefixes in titles

    def test_each_part_plays_its_own_copy(self):
        for item_id in ("4", "41", "42"):
            info = self.lib.part(lib.stable_id(lib.NS_PART, "p2", "m", item_id))
            self.assertEqual(info["item_id"], item_id)
            self.assertTrue(info["url"].endswith("/vod/p2/m/%s.%s" % (item_id, "mp4" if item_id == "4" else "mkv")))
            self.assertEqual(info["rating_key"], str(lib.stable_id(lib.NS_MOVIE, "p2", "m", "4")))

    def test_old_keys_of_the_other_copies_answer_the_merged_title(self):
        hd = str(lib.stable_id(lib.NS_MOVIE, "p2", "m", "4"))
        for item_id in ("41", "42"):
            old = lib.stable_id(lib.NS_MOVIE, "p2", "m", item_id)
            doc = self.lib.metadata(str(old))["MediaContainer"]["Metadata"][0]
            self.assertEqual((doc["ratingKey"], len(doc["Media"])), (hd, 3))

    def test_continue_watching_lists_the_title_once_under_its_own_key(self):
        hd, old = (str(lib.stable_id(lib.NS_MOVIE, "p2", "m", i)) for i in ("4", "41"))
        self.view.states[old] = {"viewOffset": 5000, "lastViewedAt": 20}   # kept before the copies were merged
        self.assertEqual(self.lib.continue_watching(), [])
        self.view.states[hd] = {"viewOffset": 9000, "lastViewedAt": 10}
        rows = self.lib.continue_watching(lib.MOVIES_SECTION)
        self.assertEqual([(r["ratingKey"], r["viewOffset"]) for r in rows], [(hd, 9000)])

    def test_a_copy_in_one_tier_only_is_a_plain_title(self):
        vodcat.save("p2", dict(VOD, movies=VOD["movies"] + [
            {"id": "50", "name": "4KDV: Dune (2021)", "ext": "mkv", "groups": ["Action"], "added": 800}]))
        self.lib.refresh()
        dune = next(m for m in self.movies() if m["year"] == 2021)
        self.assertEqual((dune["title"], dune["ratingKey"]), ("Dune", str(lib.stable_id(lib.NS_MOVIE, "p2", "m", "50"))))
        self.assertEqual(len(dune["Media"]), 1)
        self.assertNotIn("title", dune["Media"][0])   # nothing to tell apart

    def test_a_show_takes_its_best_tiers_episodes_and_answers_to_the_other_key(self):
        lost = [s for s in self.lib.section_all(lib.SHOWS_SECTION, None, None)["MediaContainer"]["Metadata"]
                if s["title"] == "Lost"]
        self.assertEqual([s["ratingKey"] for s in lost], [str(lib.stable_id(lib.NS_SHOW, "p2", "s", "s2"))])
        old = lib.stable_id(lib.NS_SHOW, "p2", "s", "s9")
        self.assertEqual(self.lib.metadata(str(old))["MediaContainer"]["Metadata"][0]["ratingKey"], lost[0]["ratingKey"])
        seasons = self.lib.metadata(lost[0]["ratingKey"], children=True)["MediaContainer"]
        self.assertEqual(seasons["leafCount"], 1)
        self.assertEqual(self.calls, ["s2"])   # the HD copy's episode list


class IdTests(LibraryCase):
    def test_ids_are_stable_across_instances_and_namespaced(self):
        first = {m["title"]: (m["ratingKey"], m["Media"][0]["Part"][0]["id"]) for m in self.movies()}
        again = PlexLibrary(lambda: self.config, lambda: "")
        second = {m["title"]: (m["ratingKey"], m["Media"][0]["Part"][0]["id"])
                  for m in again.section_all(self.sid("Movies"), None, None)["MediaContainer"]["Metadata"]}
        self.assertEqual(first, second)
        for key, part in first.values():
            self.assertEqual(len(key), 15)
            self.assertTrue(key.startswith("1"))
            self.assertTrue(str(part).startswith("6"))
            self.assertLess(int(key), 2 ** 53)
        self.assertEqual(lib.stable_id(lib.NS_MOVIE, "p2", "m", "1"), int(first["Up"][0]))


class PagingSortTests(LibraryCase):
    def test_paging_reports_total_and_offset(self):
        action = self.sid("Movies")
        page = self.lib.section_all(action, 1, 1, sort="titleSort")["MediaContainer"]
        self.assertEqual((page["size"], page["totalSize"], page["offset"]), (1, 3, 1))
        self.assertEqual(self.titles(page["Metadata"]), ["Heat"])
        past = self.lib.section_all(action, 10, 5)["MediaContainer"]
        self.assertEqual((past["size"], past["totalSize"], past["offset"]), (0, 3, 3))
        whole = self.lib.section_all(action, None, None)["MediaContainer"]
        self.assertNotIn("totalSize", whole)
        self.assertEqual(self.lib.section_all(action, "0", "1")["MediaContainer"]["size"], 1)
        self.assertNotIn("totalSize", self.lib.section_all(action, "-1", "x")["MediaContainer"])

    def test_sorts(self):
        self.config["providers"][0]["vod"]["plex_all"]["movies"] = ["Action", "Comedy"]
        self.lib.refresh()
        self.assertEqual(self.titles(self.movies("Comedy", sort="addedAt:desc")), ["Amélie", "The Thing"])
        self.assertEqual(self.titles(self.movies("Comedy", sort="titleSort")), ["Amélie", "The Thing"])
        self.assertEqual(self.titles(self.movies("Comedy", sort="titleSort:desc")), ["The Thing", "Amélie"])
        self.assertEqual(self.titles(self.movies("Comedy", sort="year")), ["The Thing", "Amélie"])
        self.assertEqual(self.titles(self.movies("Action", sort="year:desc")), ["Up", "Heat"])

    def test_title_sort_drops_the_article_and_letters_count(self):
        self.config["providers"][0]["vod"]["plex_picks"] = {"movies": ["5"], "series": []}
        self.lib.refresh()
        self.config["providers"][0]["vod"]["plex_picks"] = {"movies": ["4", "5"], "series": []}
        self.lib.refresh()
        thing = next(m for m in self.movies("Comedy") if m["title"] == "The Thing")
        self.assertEqual(thing["titleSort"], "Thing")
        self.assertEqual(self.titles(self.movies("Comedy", sort="titleSort")), ["Amélie", "The Thing"])
        letters = self.lib.first_characters(self.sid("Movies"))["MediaContainer"]["Directory"]
        self.assertEqual([(d["key"], d["size"]) for d in letters], [("A", 1), ("H", 1), ("T", 1), ("U", 1)])

    def test_filters(self):
        self.assertEqual(self.titles(self.movies(filters={"genre": "animation"})), ["Up"])
        gid = str(lib.genre_id("Family"))
        self.assertEqual(self.titles(self.movies(filters={"genre": gid})), ["Up"])
        self.assertEqual(self.titles(self.movies(filters={"year": "1995"})), ["Heat"])
        up = next(m for m in self.movies() if m["title"] == "Up")
        self.view.states[up["ratingKey"]] = {"viewCount": 1}
        self.assertNotIn("Up", self.titles(self.movies(filters={"unwatched": "1"})))
        meta = self.lib.section_all(self.sid("Movies"), 0, 1, filters={"includeMeta": "1"})["MediaContainer"]["Meta"]
        self.assertEqual(meta["Type"][0]["Sort"][0]["key"], "titleSort")


class ShapeTests(LibraryCase):
    def test_section_menu(self):
        drama = self.sid("TV Shows")
        box = self.lib.section(drama)["MediaContainer"]
        self.assertEqual((box["librarySectionID"], box["title1"]), (drama, "TV Shows"))
        self.assertIsNone(self.lib.section(9))

    def test_movie_detail_without_facts_still_lists_media(self):
        up = next(m for m in self.movies() if m["title"] == "Up")
        detail = self.lib.metadata(up["ratingKey"])["MediaContainer"]
        self.assertEqual(detail["librarySectionID"], self.sid("Movies"))
        movie = detail["Metadata"][0]
        self.assertEqual((movie["type"], movie["year"], movie["summary"]), ("movie", 2009, "Balloons."))
        self.assertEqual(movie["thumb"], "/photo/coax/thumb/%s" % up["ratingKey"])
        self.assertEqual(movie["Guid"], [{"id": "tmdb://14160"}])
        part = movie["Media"][0]["Part"][0]
        self.assertEqual(part["key"], "/library/parts/%d/file.mkv" % part["id"])
        self.assertEqual(part["container"], "mkv")
        self.assertNotIn("Stream", part)

    def test_facts_fill_media_and_streams(self):
        up = next(m for m in self.movies() if m["title"] == "Up")
        pid = up["Media"][0]["Part"][0]["id"]
        self.facts[pid] = {"container": "mkv", "duration": 5_760_000, "bitrate": 8000, "size": 123,
                           "video": [{"index": 0, "codec": "h264", "profile": "High", "width": 1920, "height": 1080,
                                      "frame_rate": "24000/1001"}],
                           "audio": [{"index": 1, "codec": "eac3", "channels": 6, "sample_rate": 48000,
                                      "language": "eng", "default": True}],
                           "subtitles": [{"index": 2, "codec": "subrip", "language": "eng"}]}
        movie = self.lib.metadata(up["ratingKey"])["MediaContainer"]["Metadata"][0]
        media = movie["Media"][0]
        self.assertEqual((media["videoCodec"], media["audioCodec"], media["audioChannels"]), ("h264", "eac3", 6))
        self.assertEqual((media["videoResolution"], media["videoFrameRate"], movie["duration"]),
                         ("1080", "24p", 5_760_000))
        streams = media["Part"][0]["Stream"]
        self.assertEqual([s["streamType"] for s in streams], [1, 2, 3])
        self.assertEqual(streams[2]["codec"], "srt")
        self.assertTrue(streams[1]["selected"])
        listed = next(m for m in self.movies() if m["title"] == "Up")
        self.assertNotIn("Stream", listed["Media"][0]["Part"][0])   # streams only in the detail
        self.assertEqual(listed["Media"][0]["videoCodec"], "h264")

    def test_unknown_keys(self):
        self.assertIsNone(self.lib.metadata("123"))
        self.assertIsNone(self.lib.metadata("abc"))
        self.assertIsNone(self.lib.part("999999999999999"))


class ShowTests(LibraryCase):
    def test_lists_never_fetch_episodes(self):
        self.lib.section_all(self.sid("TV Shows"), 0, 50)
        self.lib.hubs()
        self.lib.search("breaking")
        self.assertEqual(self.calls, [])

    def test_children_fetch_one_show_once(self):
        key = self.show_key("Breaking Bad")
        seasons = self.lib.metadata(key, children=True)["MediaContainer"]
        self.assertEqual(self.calls, ["s1"])
        self.assertEqual([(s["title"], s["index"], s["leafCount"]) for s in seasons["Metadata"]],
                         [("Season 1", 1, 2), ("Season 2", 1 + 1, 1)])
        self.assertEqual(seasons["Metadata"][0]["parentRatingKey"], key)
        episodes = self.lib.metadata(seasons["Metadata"][0]["ratingKey"], children=True)["MediaContainer"]
        first = episodes["Metadata"][0]
        self.assertEqual((first["title"], first["index"], first["parentIndex"]), ("Pilot", 1, 1))
        self.assertEqual((first["grandparentTitle"], first["grandparentRatingKey"]), ("Breaking Bad", key))
        self.assertEqual((first["duration"], first["originallyAvailableAt"]), (3_480_000, "2008-01-20"))
        self.lib.metadata(key, children=True)
        self.assertEqual(self.calls, ["s1"])   # cached
        show = self.lib.metadata(key)["MediaContainer"]["Metadata"][0]
        self.assertEqual((show["childCount"], show["leafCount"], show["viewedLeafCount"]), (2, 3, 0))

    def test_all_leaves_paged(self):
        key = self.show_key("Breaking Bad")
        page = self.lib.grandchildren(key, 1, 2)["MediaContainer"]
        self.assertEqual((page["size"], page["totalSize"], page["offset"]), (2, 3, 1))
        self.assertEqual(self.titles(page["Metadata"]), ["Cat's in the Bag", "Seven Thirty-Seven"])
        self.assertIsNone(self.lib.grandchildren("1", 0, 10))

    def test_episode_found_after_restart_without_the_provider(self):
        key = self.show_key("Breaking Bad")
        episode = self.lib.metadata(key, children=True)["MediaContainer"]["Metadata"][0]
        ep_key = self.lib.metadata(episode["ratingKey"], children=True)["MediaContainer"]["Metadata"][0]["ratingKey"]
        self.calls.clear()
        fresh = PlexLibrary(lambda: self.config, lambda: "")
        found = fresh.metadata(ep_key)["MediaContainer"]["Metadata"][0]
        self.assertEqual((found["type"], found["title"]), ("episode", "Pilot"))
        self.assertEqual(self.calls, [])   # read from the episode cache on disk
        part_id = found["Media"][0]["Part"][0]["id"]
        self.assertEqual(fresh.part(part_id)["item_id"], "e1")

    def test_unknown_episode_key_notes_ids_only_and_once_per_catalog(self):
        for name in ("Breaking Bad", "Lost"):   # both shows' lists in the episode cache on disk
            self.lib.metadata(self.show_key(name), children=True)
        fresh = PlexLibrary(lambda: self.config, lambda: "")
        built, reads = [], []
        real_episodes, real_for = lib.Episodes, vodcat.episodes_for
        lib.Episodes = lambda *a, **kw: (built.append(1), real_episodes(*a, **kw))[1]
        vodcat.episodes_for = lambda *a, **kw: (reads.append(1), real_for(*a, **kw))[1]
        try:
            stale = lib.stable_id(lib.NS_EPISODE, "p2", "e", "gone")   # a resume point of a show taken out
            self.assertIsNone(fresh._lookup(stale))
            self.assertEqual((built, len(reads)), ([], 1))   # ids noted, no titles and plots built
            self.assertEqual(len(fresh._where), 2 * 4 + 3)   # 4 episodes (episode + part ids), 3 seasons
            fresh.refresh()   # a config save that left this provider as it was
            self.assertIsNone(fresh._lookup(stale))
            self.assertEqual(len(reads), 1)   # not read again
        finally:
            lib.Episodes, vodcat.episodes_for = real_episodes, real_for
        self.config["providers"][0]["vod"]["plex_all"] = {"movies": ["Action"], "series": []}
        fresh.refresh()
        self.assertEqual((fresh._where, fresh._leaves, fresh._scanned), ({}, {}, {}))   # nothing left of the shows

    def test_episode_part(self):
        key = self.show_key("Lost")
        season = self.lib.metadata(key, children=True)["MediaContainer"]["Metadata"][0]
        episode = self.lib.metadata(season["ratingKey"], children=True)["MediaContainer"]["Metadata"][0]
        part = self.lib.part(episode["Media"][0]["Part"][0]["id"])
        self.assertEqual({k: part[k] for k in ("provider_id", "kind", "item_id", "ext", "title", "url")},
                         {"provider_id": "p2", "kind": "e", "item_id": "e9", "ext": "mp4", "title": "Lost S01E01",
                          "url": "http://coax.lan:7780/vod/p2/e/e9.mp4"})

    def test_all_episodes_lists_only_what_is_cached(self):
        self.lib.metadata(self.show_key("Lost"), children=True)
        page = self.lib.section_all(self.sid("TV Shows"), 0, 10, type_=4)["MediaContainer"]
        self.assertEqual(self.titles(page["Metadata"]), ["Pilot"])
        self.assertEqual(self.calls, ["s2"])

    def test_m3u_show_needs_no_fetch(self):
        m3u = {"movie_groups": [], "series_groups": ["Shows"], "movies": [],
               "series": [{"id": "sx", "name": "Show", "groups": ["Shows"]}],
               "episodes": {"sx": [{"id": "ex", "season": 1, "episode": 3, "title": "Show S01E03", "ext": "mkv"}]}}
        vodcat.save("m1", m3u)
        self.config["providers"].append({"id": "m1", "type": "m3u",
                                         "vod": {"series": ["Shows"], "plex_all": {"series": ["Shows"]}}})
        self.lib.refresh()
        key = self.show_key("Show")   # two providers, one TV Shows library
        season = self.lib.metadata(key, children=True)["MediaContainer"]["Metadata"][0]
        episode = self.lib.metadata(season["ratingKey"], children=True)["MediaContainer"]["Metadata"][0]
        self.assertEqual((episode["index"], episode["title"]), (3, "Episode 3"))
        self.assertEqual(self.calls, [])


class SearchHubTests(LibraryCase):
    def test_search_ignores_case_accents_and_article(self):
        hubs = {h["type"]: h for h in self.lib.search("AMELIE")["MediaContainer"]["Hub"]}
        self.assertEqual(self.titles(hubs["movie"]["Metadata"]), ["Amélie"])
        self.assertEqual(hubs["show"]["size"], 0)
        self.assertEqual(self.titles(self.lib.search("the heat")["MediaContainer"]["Hub"][0]["Metadata"]), ["Heat"])
        self.assertEqual(self.titles(self.lib.search("bad")["MediaContainer"]["Hub"][1]["Metadata"]),
                         ["Breaking Bad"])
        self.assertEqual(self.lib.search("")["MediaContainer"]["Hub"][0]["size"], 0)

    def test_search_drops_episodes_of_shows_taken_out(self):
        def episode_hits():
            return self.titles(self.lib.search("pilot")["MediaContainer"]["Hub"][2].get("Metadata") or [])
        self.lib.metadata(self.show_key("Breaking Bad"), children=True)
        self.assertEqual(episode_hits(), ["Pilot"])
        self.config["providers"][0]["vod"]["plex_all"] = {"movies": ["Action"], "series": []}
        self.lib.refresh()
        self.assertEqual(episode_hits(), [])
        self.config["providers"][0]["vod"]["plex_all"] = {"movies": ["Action"], "series": ["Drama"]}
        self.lib.refresh()
        self.lib.metadata(self.show_key("Breaking Bad"), children=True)
        self.config["providers"][0]["enabled"] = False
        self.lib.refresh()
        self.assertEqual(episode_hits(), [])

    def test_search_ranks_whole_title_first(self):
        self.config["providers"][0]["vod"]["plex_picks"] = {"movies": ["4", "9"], "series": []}
        VOD2 = dict(VOD, movies=VOD["movies"] + [{"id": "9", "name": "Heat Wave (2011)", "groups": ["Comedy"]}])
        vodcat.save("p2", VOD2)
        self.lib.refresh()
        self.assertEqual(self.titles(self.lib.search("heat")["MediaContainer"]["Hub"][0]["Metadata"]),
                         ["Heat", "Heat Wave"])
        self.assertEqual(self.lib.section_search(self.sid("Movies"), "wave")["MediaContainer"]["size"], 1)
        universal = self.lib.universal_search("heat")["MediaContainer"]["SearchResult"]
        self.assertEqual(universal[0]["Metadata"]["title"], "Heat")

    def test_hubs(self):
        home = self.lib.hubs()["MediaContainer"]["Hub"]
        self.assertEqual([h["hubIdentifier"] for h in home],
                         ["home.continue", "home.movies.recent", "home.television.recent"])
        self.assertEqual(self.titles(home[1]["Metadata"]), ["Amélie", "Up", "Heat"])
        self.assertEqual(self.titles(home[2]["Metadata"]), ["Lost", "Breaking Bad"])
        action = self.sid("Movies")
        section = self.lib.hubs(action)["MediaContainer"]
        self.assertEqual([h["hubIdentifier"] for h in section["Hub"]],
                         ["movie.inprogress.%d" % action, "movie.recentlyadded.%d" % action])
        self.assertEqual(self.titles(section["Hub"][1]["Metadata"]), ["Amélie", "Up", "Heat"])
        self.assertIsNone(self.lib.hubs(7))

    def test_continue_watching_from_view_state(self):
        heat = next(m for m in self.movies() if m["title"] == "Heat")
        up = next(m for m in self.movies() if m["title"] == "Up")
        self.view.states[heat["ratingKey"]] = {"viewOffset": 60000, "lastViewedAt": 200}
        self.view.states[up["ratingKey"]] = {"viewOffset": 1000, "lastViewedAt": 300}
        self.view.states["999"] = {"viewOffset": 5}
        hub = self.lib.hubs()["MediaContainer"]["Hub"][0]
        self.assertEqual(self.titles(hub["Metadata"]), ["Up", "Heat"])
        self.assertEqual(hub["Metadata"][1]["viewOffset"], 60000)
        self.assertEqual(self.lib.hubs(self.sid("TV Shows"))["MediaContainer"]["Hub"][0]["size"], 0)
        self.assertEqual(self.lib.hubs(self.sid("Movies"))["MediaContainer"]["Hub"][0]["size"], 2)


class ImageXmlTests(LibraryCase):
    def test_image_url(self):
        up = next(m for m in self.movies() if m["title"] == "Up")
        self.assertEqual(self.lib.image_url(up["ratingKey"], "thumb"), "http://img.example/up.jpg")
        self.assertEqual(self.lib.image_url(up["ratingKey"], "art"), "http://img.example/up.jpg")
        heat = next(m for m in self.movies() if m["title"] == "Heat")
        self.assertIsNone(self.lib.image_url(heat["ratingKey"], "thumb"))
        key = self.show_key("Breaking Bad")
        self.assertEqual(self.lib.image_url(key, "art"), "http://img.example/bb-wide.jpg")
        season = self.lib.metadata(key, children=True)["MediaContainer"]["Metadata"][0]
        episode = self.lib.metadata(season["ratingKey"], children=True)["MediaContainer"]["Metadata"][0]
        self.assertEqual(self.lib.image_url(episode["ratingKey"], "thumb"), "http://img.example/bb-wide.jpg")

    def test_a_title_without_a_picture_advertises_none(self):
        heat = next(m for m in self.movies() if m["title"] == "Heat")   # the provider gave no picture
        self.assertNotIn("thumb", heat)
        self.assertNotIn("art", heat)
        up = next(m for m in self.movies() if m["title"] == "Up")
        self.assertEqual(up["thumb"], "/photo/coax/thumb/" + up["ratingKey"])

    def test_xml_is_well_formed_and_named_like_pms(self):
        self.facts[next(m for m in self.movies() if m["title"] == "Up")["Media"][0]["Part"][0]["id"]] = {
            "video": [{"codec": "h264", "width": 1280, "height": 720}]}
        root = ET.fromstring(to_xml(self.lib.section_all(self.sid("Movies"), 0, 10)))
        self.assertEqual(root.tag, "MediaContainer")
        self.assertEqual(root.get("totalSize"), "3")
        self.assertEqual(root.get("librarySectionTitle"), "Movies")
        videos = root.findall("Video")
        self.assertEqual(len(videos), 3)
        self.assertIsNotNone(videos[0].find("Media/Part"))
        self.assertEqual(root.get("allowSync"), "0")
        shows = ET.fromstring(to_xml(self.lib.section_all(self.sid("TV Shows"), None, None)))
        self.assertEqual([d.get("title") for d in shows.findall("Directory")], ["Breaking Bad", "Lost"])
        hubs = ET.fromstring(to_xml(self.lib.hubs()))
        self.assertEqual(len(hubs.findall("Hub")), 3)
        self.assertEqual(len(hubs.findall("Hub/Video")), 3)
        results = ET.fromstring(to_xml(self.lib.universal_search("up")))
        self.assertEqual(results.find("SearchResult/Video").get("title"), "Up")

    def test_xml_drops_characters_xml_cannot_hold(self):
        out = to_xml({"MediaContainer": {"size": 1, "Metadata": [{"type": "movie", "title": "A\x00B\x1fC & <D>"}]}})
        self.assertEqual(ET.fromstring(out).find("Video").get("title"), "ABC & <D>")


if __name__ == "__main__":
    unittest.main()
