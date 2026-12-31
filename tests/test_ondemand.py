"""The On demand page: Add all and hand-picks in the plan, the catalog search, the draft, Save and Add all."""

import os
import shutil
import tempfile
import unittest

os.environ.setdefault("PLEX", "1")   # these tests run with Plex on (PlexOffTests switch it off)
from app import config as configmod
from app import ondemand
from app import vod as vodlib
from app.providers import vod as vodcat

VOD = {
    "movies": [
        {"id": "1", "name": "EN - Up (2009)", "ext": "mkv", "groups": ["Action"], "added": 300},
        {"id": "2", "name": "4K: Up (2009)", "ext": "mkv", "groups": ["4K"], "added": 200},
        {"id": "3", "name": "Heat (1995)", "ext": "mp4", "groups": ["Action"], "added": 100},
        {"id": "4", "name": "Amélie (2001)", "ext": "mp4", "groups": ["Comedy"], "added": 400},
        {"id": "5", "name": "The Thing (1982)", "ext": "mp4", "groups": ["Hidden"], "added": 50},
    ],
    "series": [{"id": "s1", "name": "Breaking Bad (2008)", "groups": ["Drama"], "modified": 10},
               {"id": "s2", "name": "Lost (2004)", "groups": ["Drama"], "modified": 20}],
}
EPISODES = {"s1": [{"id": "e1", "season": 1, "episode": 1, "ext": "mkv"}],
            "s2": [{"id": "e9", "season": 1, "episode": 1, "ext": "mkv"}]}


def provider(**vod):
    base = {"movies": ["Action", "4K", "Comedy"], "series": ["Drama"]}
    base.update(vod)
    return {"id": "p2", "name": "Second", "type": "xtream", "lines": [], "vod": base}


class FakeCatalogs:
    """ondemand.Catalogs over a fixed list (no cache files)."""

    def __init__(self, vod):
        self.vod = vod

    def get(self, pid):
        titles = []
        for m in self.vod["movies"]:
            name, year = vodcat.title_year(m["name"], m.get("year"))
            titles.append(ondemand.Title("m", m, name, year, m.get("added") or 0))
        for s in self.vod["series"]:
            name, year = vodcat.title_year(s["name"], s.get("year") or "")
            titles.append(ondemand.Title("s", s, name, year, s.get("modified") or 0))
        titles.sort(key=lambda t: -ondemand._num(t.added))
        return titles, {t.key: t for t in titles}


class DestTests(unittest.TestCase):
    def test_channels_dvr_takes_titles_unless_switched_off(self):
        self.assertTrue(ondemand.dest_on({}, "channels"))
        self.assertTrue(ondemand.dest_on({"channels_dvr": {"url": ""}}, "channels"))
        self.assertFalse(ondemand.dest_on({"channels_dvr": {"url": "http://x:8089", "enabled": False}}, "channels"))


class ChoiceTests(unittest.TestCase):
    def test_older_config_counts_every_available_group_as_add_all(self):
        p = provider()
        self.assertEqual(vodlib.add_all(p), (["Action", "4K", "Comedy"], ["Drama"]))
        self.assertEqual(vodlib.picks(p), (set(), set()))
        vod = vodlib.materialize(dict(p["vod"], library={"movies": []}))
        self.assertEqual(vod["all"], {"movies": ["Action", "4K", "Comedy"], "series": ["Drama"]})
        self.assertNotIn("library", vod)

    def test_add_all_never_reaches_beyond_the_available_groups(self):
        p = provider(all={"movies": ["Action", "Gone"], "series": []})
        self.assertEqual(vodlib.add_all(p), (["Action"], []))

    def test_quality_from_the_providers_labels(self):
        self.assertEqual(vodlib.quality("4K: Up (2009)"), "4K")
        self.assertEqual(vodlib.quality("Up", ["Movies | Dolby Vision"]), "DV")
        self.assertEqual(vodlib.quality("Up [UHD]"), "4K")
        self.assertEqual(vodlib.quality("Up (2009)", ["Action"]), "HD")
        self.assertEqual(vodlib.quality("Dvorak"), "HD")   # a word that starts with DV is no label


class PlanTests(unittest.TestCase):
    def files(self, p):
        return vodlib.plan(p, VOD, EPISODES, "http://coax")

    def test_add_all_works_as_before_and_one_copy_stands_for_a_title(self):
        pl = self.files(provider())
        movies = sorted(r for r in pl.files if r.startswith("Movies/"))
        self.assertEqual(movies, ["Movies/.coax/p2/Amélie (2001)/Amélie (2001).strm",
                                  "Movies/.coax/p2/Heat (1995)/Heat (1995).strm",
                                  "Movies/.coax/p2/Up (2009)/Up (2009).strm"])
        self.assertEqual(pl.picked, set())
        self.assertEqual(pl.present["m:2"], pl.present["m:1"])   # the 4K copy is filed as the one Up

    def test_a_hand_pick_only_brings_that_title_into_its_groups_collection(self):
        p = provider(all={"movies": [], "series": []}, picks={"movies": ["3"], "series": ["s2"]})
        pl = self.files(p)
        self.assertEqual(sorted(pl.files), ["Movies/.coax/p2/Heat (1995)/Heat (1995).strm",
                                            "TV/.coax/p2/Lost (2004)/Season 01/Lost (2004) - S01E01.strm"])
        self.assertEqual(pl.members[("movies", "Action")], ["Movies/.coax/p2/Heat (1995)/Heat (1995).strm"])
        self.assertEqual(pl.members[("series", "Drama")], ["coax-p2-s2"])
        self.assertEqual(pl.picked, set(pl.files) | {"coax-p2-s2"})
        self.assertEqual(pl.picked_keys, {"m:3", "s:s2"})

    def test_a_pick_from_a_group_that_is_not_available_is_ignored(self):
        p = provider(all={"movies": [], "series": []}, picks={"movies": ["5"], "series": []})
        self.assertEqual(self.files(p).files, {})

    def test_a_pick_inside_an_add_all_group_is_that_groups(self):
        p = provider(all={"movies": ["Action"], "series": []}, picks={"movies": ["3"], "series": []})
        pl = self.files(p)
        self.assertEqual(pl.picked, set())
        self.assertEqual(len([r for r in pl.files if "Heat" in r]), 1)

    def test_picking_another_copy_of_a_title_adds_it_beside_the_first(self):
        p = provider(all={"movies": ["Action"], "series": []}, picks={"movies": ["2"], "series": []})
        pl = self.files(p)
        ups = sorted(r for r in pl.files if "Up (2009)" in r)
        self.assertEqual(ups, ["Movies/.coax/p2/Up (2009) - 4K/Up (2009) - 4K.strm",
                               "Movies/.coax/p2/Up (2009)/Up (2009).strm"])
        self.assertEqual(pl.files[ups[0]], "http://coax/vod/p2/m/2.mkv\n")
        self.assertEqual(pl.meta[ups[0]]["title"], "Up (4K)")   # Channels DVR shows it apart from the HD copy
        self.assertEqual(pl.members[("movies", "4K")], [ups[0]])
        self.assertIn(ups[0], pl.picked)


class PlanCopyTests(unittest.TestCase):
    def test_three_copies_of_a_very_long_title_get_names(self):
        long = "\u5f71" * 60 + " (2001)"
        vod = {"movies": [{"id": str(i), "name": long, "groups": ["G%d" % i]} for i in range(4)], "series": []}
        p = {"id": "p2", "name": "P", "vod": {"movies": ["G0", "G1", "G2", "G3"], "series": [],
                                             "all": {"movies": [], "series": []},
                                             "picks": {"movies": ["0", "1", "2", "3"], "series": []}}}
        pl = vodlib.plan(p, vod, {}, "http://coax")
        self.assertEqual(len(pl.files), 4)
        self.assertEqual(len({r.lower() for r in pl.files}), 4)

    def test_a_pick_already_in_channels_keeps_its_place_when_another_copy_is_picked(self):
        p = provider(all={"movies": [], "series": []}, picks={"movies": ["2"], "series": []})
        first = vodlib.plan(p, VOD, EPISODES, "http://coax")
        spot = first.present["m:2"]
        self.assertEqual(spot, "Movies/.coax/p2/Up (2009)/Up (2009).strm")
        p["vod"]["picks"]["movies"] = ["1", "2"]   # copy 1 comes first in the list
        again = vodlib.plan(p, VOD, EPISODES, "http://coax", keep={"m:2": spot})
        self.assertEqual(again.present["m:2"], spot)
        self.assertEqual(again.present["m:1"], "Movies/.coax/p2/Up (2009) - Action/Up (2009) - Action.strm")


class KeptPickTests(unittest.TestCase):
    """A hand-pick that is already in Channels DVR, then Add all for a group with another copy of the same title."""
    VOD = {"movies": [{"id": "1", "name": "Heat (1995)", "groups": ["A"]},
                      {"id": "2", "name": "Heat (1995)", "groups": ["B"]},
                      {"id": "3", "name": "Heat (1995)", "groups": ["C"]}],
           "series": [{"id": "10", "name": "Foo (2020)", "groups": ["A"]},
                      {"id": "20", "name": "Foo (2020)", "groups": ["B"]},
                      {"id": "30", "name": "Foo (2020)", "groups": ["C"]}]}
    EPS = {"10": [{"id": "101", "season": 1, "episode": 1}], "20": [{"id": "201", "season": 1, "episode": 1}],
           "30": [{"id": "301", "season": 1, "episode": 1}]}

    def provider(self, all_groups):
        return {"id": "p1", "name": "P", "vod": {"movies": ["A", "B", "C"], "series": ["A", "B", "C"],
                                                "all": {"movies": all_groups, "series": all_groups},
                                                "picks": {"movies": ["1"], "series": ["10"]}}}

    def test_add_all_copies_get_their_own_place_beside_the_pick_and_still_dedupe(self):
        first = vodlib.plan(self.provider([]), self.VOD, self.EPS, "http://coax")
        keep = {"m:1": first.present["m:1"], "s:10": first.folders["coax-p1-10"]}
        pl = vodlib.plan(self.provider(["B", "C"]), self.VOD, self.EPS, "http://coax", keep=keep)
        self.assertEqual(pl.present["m:1"], "Movies/.coax/p1/Heat (1995)/Heat (1995).strm")
        self.assertEqual(pl.present["m:2"], "Movies/.coax/p1/Heat (1995) - B/Heat (1995) - B.strm")
        self.assertEqual(pl.present["m:3"], pl.present["m:2"])   # two Add all groups: one copy, as before
        self.assertEqual(pl.members[("movies", "C")], [pl.present["m:2"]])
        self.assertEqual(pl.present["s:20"], "coax-p1-20")
        self.assertEqual(pl.present["s:30"], "coax-p1-20")
        self.assertEqual(pl.members[("series", "B")], ["coax-p1-20"])
        self.assertIn("TV/.coax/p1/Foo (2020) - B/Season 01/Foo (2020) - B - S01E01.strm", pl.files)

    def test_a_renamed_title_does_not_keep_the_old_place(self):
        vod = {"movies": [{"id": "1", "name": "Heat (1996)", "groups": ["A"]}], "series": []}
        pl = vodlib.plan(self.provider([]), vod, {}, "http://coax",
                         keep={"m:1": "Movies/.coax/p1/Heat (1995)/Heat (1995).strm"})
        self.assertEqual(pl.present["m:1"], "Movies/.coax/p1/Heat (1996)/Heat (1996).strm")


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.titles, self.by_key = FakeCatalogs(VOD).get("p2")

    def find(self, text, kind="", group=""):
        words = ondemand.query_words(text)
        return [t.key for t in self.titles if ondemand.matches(t, kind, group, words)]

    def test_case_accents_articles_and_year(self):
        self.assertEqual(self.find("AMELIE"), ["m:4"])
        self.assertEqual(self.find("heat 1995"), ["m:3"])
        self.assertEqual(self.find("the thing"), ["m:5"])
        self.assertEqual(self.find("thing"), ["m:5"])
        self.assertEqual(self.find("heat 1996"), [])
        self.assertEqual(self.find("", kind="s"), ["s:s2", "s:s1"])   # newest first
        self.assertEqual(self.find("up", group="4K"), ["m:2"])

    def test_rows_tag_their_state(self):
        p = provider(all={"movies": ["Action"], "series": []}, picks={"movies": ["2", "4"], "series": []})
        choices = ondemand.Choices(p)
        counts = ondemand.wanted_counts(self.titles, choices)
        present = {"m:1", "m:3", "m:4"}
        row = {k: ondemand.row("p2", self.by_key[k], choices, present, counts, {})
               for k in ("m:1", "m:2", "m:3", "m:4", "s:s1")}
        self.assertEqual((row["m:1"]["via"], row["m:1"]["in_channels"], row["m:1"]["duplicate"]), ("all", True, True))
        self.assertEqual((row["m:2"]["via"], row["m:2"]["pending"], row["m:2"]["quality"]), ("pick", True, "4K"))
        self.assertTrue(row["m:2"]["duplicate"])
        self.assertEqual((row["m:3"]["duplicate"], row["m:4"]["via"], row["m:4"]["in_channels"]), (False, "pick", True))
        self.assertEqual((row["s:s1"]["via"], row["s:s1"]["in_channels"]), ("", False))

    def test_an_unsaved_add_of_another_copy_is_tagged_duplicate(self):
        p = provider(all={"movies": ["Action"], "series": []})
        choices = ondemand.Choices(p)
        extra = [self.by_key["m:2"]]
        counts = ondemand.wanted_counts(self.titles, choices, extra)
        r = ondemand.row("p2", self.by_key["m:2"], choices, set(), counts, {"m:2": "add"})
        self.assertEqual((r["draft"], r["duplicate"]), ("add", True))


class TwoProviderTests(unittest.TestCase):
    def test_the_same_title_from_two_providers_is_a_duplicate(self):
        cats = FakeCatalogs(VOD)
        a = ondemand.Choices(provider(all={"movies": ["Action"], "series": []}))
        b = ondemand.Choices(dict(provider(all={"movies": [], "series": []}, picks={"movies": ["2"], "series": []}),
                                  id="p3"))
        titles = cats.get("p2")[0]
        total = {}
        for choices in (a, b):
            for dup, n in ondemand.wanted_counts(titles, choices).items():
                total[dup] = total.get(dup, 0) + n
        up = cats.get("p2")[1]["m:1"].dup
        self.assertEqual(total[up], 2)


class PreviewTests(unittest.TestCase):
    def test_the_copy_that_leaves_is_the_one_counted(self):
        vod = {"movies": [], "series": [{"id": "a", "name": "Bar (2001)", "groups": ["K1"], "modified": 9},
                                        {"id": "b", "name": "Bar (2001)", "groups": ["K2"], "modified": 1}]}
        titles = FakeCatalogs(vod).get("p2")[0]
        p = {"id": "p2", "vod": {"movies": [], "series": ["K1", "K2"], "all": {"movies": [], "series": []},
                                 "picks": {"movies": [], "series": ["a", "b"]}}}
        before = ondemand.Choices(p)
        p2 = {"id": "p2", "vod": dict(p["vod"], series=["K1"])}
        d = ondemand.difference(titles, before, ondemand.Choices(p2), {"a": 100, "b": 7})
        self.assertEqual((d["leaving"]["shows"], d["leaving"]["episodes"]), (1, 7))

    def test_m3u_episode_counts_come_from_the_catalog(self):
        import json
        import tempfile
        tmp = tempfile.mkdtemp()
        orig = vodcat.cache_path
        vodcat.cache_path = lambda pid, suffix="": os.path.join(tmp, "vod-%s%s.json" % (pid, suffix))
        try:
            with open(vodcat.cache_path("p9"), "w") as handle:
                json.dump({"episodes": {"s1": [{"season": 1, "episode": 1}, {"season": 1, "episode": 1},
                                               {"season": 1, "episode": 2}, {"season": 1, "episode": 0}]}}, handle)
            self.assertEqual(ondemand.Episodes().counts("p9", m3u=True), {"s1": 2})
            self.assertEqual(ondemand.Episodes().counts("p9"), {})
        finally:
            vodcat.cache_path = orig
            shutil.rmtree(tmp)


class DraftRuleTests(unittest.TestCase):
    def setUp(self):
        self.cats = FakeCatalogs(VOD)

    def test_tidy_drops_what_can_no_longer_be_saved_and_says_so(self):
        cfg = {"providers": [provider(all={"movies": ["Action"], "series": []}, picks={"movies": ["4"], "series": []})]}
        pending = {"p2": {"m:2": "add", "m:3": "add", "m:404": "add", "m:5": "add", "m:4": "remove", "m:2x": "add"},
                   "gone": {"m:1": "add"}}
        kept, notes = ondemand.tidy(pending, cfg, self.cats)
        self.assertEqual(kept, {"p2": {"m:2": "add", "m:4": "remove"}})
        self.assertEqual(len(notes), 3)
        self.assertTrue(notes[0].startswith("3 unsaved changes were dropped: the provider no longer offers"))
        self.assertTrue(notes[1].startswith("1 unsaved change was dropped: its group is no longer available"))

    def test_apply_writes_hand_picks(self):
        cfg = {"providers": [provider(all={"movies": [], "series": []}, picks={"movies": ["4"], "series": []})]}
        result = ondemand.apply(cfg, {"p2": {"m:3": "add", "m:4": "remove", "s:s1": "add"}})
        self.assertEqual(result, {"p2": (2, 1)})
        self.assertEqual(cfg["providers"][0]["vod"]["picks"], {"movies": ["3"], "series": ["s1"]})

    def test_add_all_takes_in_the_groups_picks_and_off_takes_the_group_out(self):
        cfg = {"providers": [provider(all={"movies": [], "series": []}, picks={"movies": ["3", "4"], "series": []})]}
        titles = self.cats.get("p2")[0]
        ondemand.set_add_all(cfg, "p2", "m", "Action", True, titles)
        vod = cfg["providers"][0]["vod"]
        self.assertEqual((vod["all"]["movies"], vod["picks"]["movies"]), (["Action"], ["4"]))
        vod["picks"]["movies"].append("3")   # a pick that slipped into the group meanwhile
        ondemand.set_add_all(cfg, "p2", "m", "Action", False, titles)
        self.assertEqual((vod["all"]["movies"], vod["picks"]["movies"]), ([], ["4"]))
        pl = vodlib.plan(cfg["providers"][0], VOD, EPISODES, "http://coax")
        self.assertEqual([r for r in pl.files if "Heat" in r], [])   # Heat's pick went with Add all
        with self.assertRaises(ValueError):
            ondemand.set_add_all(cfg, "p2", "m", "Hidden", True, titles)

    def test_old_config_switching_one_group_off_keeps_the_others(self):
        cfg = {"providers": [provider()]}
        ondemand.set_add_all(cfg, "p2", "m", "Comedy", False, self.cats.get("p2")[0])
        self.assertEqual(cfg["providers"][0]["vod"]["all"], {"movies": ["Action", "4K"], "series": ["Drama"]})

    def test_validation(self):
        self.assertTrue(ondemand.valid_pending({"p2": {"m:1": "add", "s:x_2": "remove"}}))
        for bad in ([], {"p2": {"x:1": "add"}}, {"p2": {"m:1": "keep"}}, {"p/2": {}}, {"p2": []}):
            self.assertFalse(ondemand.valid_pending(bad), bad)


class CatalogCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.orig = vodcat.cache_path
        vodcat.cache_path = lambda pid, suffix="": os.path.join(self.tmp, "vod-%s%s.json" % (pid, suffix))

    def tearDown(self):
        vodcat.cache_path = self.orig
        shutil.rmtree(self.tmp)

    def test_read_once_and_again_when_the_list_changes(self):
        import json
        cats = ondemand.Catalogs()
        self.assertEqual(cats.get("p2")[0], [])
        with open(vodcat.cache_path("p2"), "w") as handle:
            json.dump(VOD, handle)
        titles, by_key = cats.get("p2")
        self.assertEqual(len(titles), 7)
        self.assertIs(cats.get("p2")[0], titles)   # in memory, not read again
        with open(vodcat.cache_path("p2"), "w") as handle:
            json.dump({"movies": VOD["movies"][:1], "series": []}, handle)
        os.utime(vodcat.cache_path("p2"), (1, 1))
        self.assertEqual([t.key for t in cats.get("p2")[0]], ["m:1"])
        self.assertEqual(by_key["m:4"].name, "Amélie")


class LibraryPickTests(unittest.TestCase):
    """The library with a fake Channels DVR: picks first, a long import yields to new picks, deleted picks stay out."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.imports = os.path.join(self.tmp, "Imports")
        for sub in ("Movies", "TV", "Videos"):
            os.makedirs(os.path.join(self.imports, sub))
        self.orig = vodcat.load, vodcat.episodes_for
        vodcat.load = lambda pid: dict(VOD, fetched_at=vodcat.catalog.now_iso())
        vodcat.episodes_for = lambda provider, series, **kw: {s["id"]: EPISODES.get(s["id"], []) for s in series}
        self.files, self.deleted, self.calls, self.deleted_shows = {}, set(), [], set()
        self.cfg = {"server": {"base_url": "http://coax:7780"}, "channels_dvr": {"url": "http://dvr:8089"},
                    "providers": [provider(all={"movies": ["Action", "Comedy"], "series": []},
                                           picks={"movies": ["2"], "series": ["s2"]})]}
        test = self

        class Store:
            def get(self):
                return test.cfg

            def update(self, mutate):
                mutate(test.cfg)

        self.lib = vodlib.Library(Store(), self.tmp, imports_dir=self.imports, dvr_call=self.dvr)

    def tearDown(self):
        vodcat.load, vodcat.episodes_for = self.orig
        shutil.rmtree(self.tmp)

    def dvr(self, cfg, method, path, body=None):
        self.calls.append((method, path))
        if method == "POST" and path == "/dvr/files":
            fid = str(100 + len(self.files))
            self.files[fid] = body
            if self.on_post:
                self.on_post(body)
            return dict(body, ID=fid)
        if method == "GET" and path.startswith("/dvr/files/") and (self.unknown is True or
                                                                   path.rsplit("/", 1)[1] in (self.unknown or ())):
            from app import channels_dvr
            raise channels_dvr.DvrError("Channels DVR answered 404 for GET %s: not found" % path)
        if method == "GET" and path.startswith("/dvr/files/"):
            fid = path.rsplit("/", 1)[1]
            return dict(self.files.get(fid) or {}, Deleted=fid in self.deleted)
        if method == "GET" and path.startswith("/dvr/groups/") and path.count("/") == 3:
            if path.split("/")[3] in self.deleted_shows:
                from app import channels_dvr
                raise channels_dvr.DvrError("Channels DVR answered 404 for GET %s: not found" % path)
            return {"ID": path.split("/")[3]}
        if method == "GET" and path.endswith("/files") and path.startswith("/dvr/groups/"):
            gid = path.split("/")[3]
            return [dict(b, ID=f, Deleted=f in self.deleted) for f, b in self.files.items() if b.get("GroupID") == gid]
        if path in ("/dvr/collections/content", "/dvr/custom_sections"):
            return []
        if method == "POST" and path.endswith("/new"):
            return {"ID": "9"}
        if "/matches/tmdb" in path:
            return []
        return {}

    on_post = None
    unknown = False

    def paths(self):
        return [b["Path"] for b in self.files.values()]

    def test_picks_go_first_and_the_page_learns_what_is_in_channels(self):
        self.lib.sync("p2")
        self.assertEqual(self.lib.state["p2"].get("error"), "")
        order = self.paths()
        self.assertEqual(order[0], ".coax/p2/Up (2009) - 4K/Up (2009) - 4K.strm")   # the hand-pick before Add all
        self.assertIn(".coax/p2/Lost (2004)/Season 01/Lost (2004) - S01E01.strm", order)
        self.assertNotIn("Breaking Bad", " ".join(order))
        self.assertEqual(self.lib.present("p2"), {"m:1", "m:2", "m:3", "m:4", "s:s2"})
        status = self.lib.status("p2")
        self.assertNotIn("present", status)

    def test_a_long_add_all_import_yields_to_new_picks(self):
        self.cfg["providers"][0]["vod"]["picks"] = {"movies": [], "series": []}
        seen = []

        def on_post(body):
            seen.append(body["Path"])
            if len(seen) == 1:   # a pick is saved while the Add all import runs
                self.cfg["providers"][0]["vod"]["picks"] = {"movies": ["2"], "series": []}
                self.lib.request("p2", urgent=True)
        self.on_post = on_post
        vodlib_create = vodlib.CREATE_WORKERS
        vodlib.CREATE_WORKERS = 1
        try:
            with self.assertRaises(vodlib._Preempted):
                self.lib._sync("p2")
            self.assertEqual(len(seen), 1)            # the import stopped after the title in flight
            self.lib._sync("p2")                      # the run that follows at once
        finally:
            vodlib.CREATE_WORKERS = vodlib_create
        self.assertEqual(seen[1], ".coax/p2/Up (2009) - 4K/Up (2009) - 4K.strm")   # the pick went next
        self.assertEqual(len(seen), 4)

    def test_a_pick_deleted_in_channels_is_dropped_not_added_back(self):
        self.lib.sync("p2")
        mine = next(f for f, b in self.files.items() if "Up (2009) - 4K" in b["Path"])
        lost = [f for f, b in self.files.items() if b.get("GroupID") == "coax-p2-s2"]
        self.deleted.update([mine] + lost)
        self.deleted_shows.add("coax-p2-s2")
        posted = len(self.files)
        self.lib.sync("p2")
        self.assertEqual(self.cfg["providers"][0]["vod"]["picks"], {"movies": [], "series": []})
        self.assertEqual(len(self.files), posted)   # nothing added back
        self.assertFalse(os.path.exists(os.path.join(self.imports, "Movies/.coax/p2/Up (2009) - 4K")))
        self.assertEqual(self.lib.present("p2"), {"m:1", "m:3", "m:4"})
        # picking it again later adds it afresh
        self.cfg["providers"][0]["vod"]["picks"] = {"movies": ["2"], "series": []}
        self.lib.sync("p2")
        self.assertEqual(len(self.files), posted + 1)

    def test_an_add_all_title_deleted_in_channels_keeps_the_old_behavior(self):
        self.lib.sync("p2")
        heat = next(f for f, b in self.files.items() if "Heat" in b["Path"])
        self.deleted.add(heat)
        posted = len(self.files)
        self.lib.sync("p2")
        self.assertEqual(len(self.files), posted)
        self.assertEqual(vodlib.add_all(self.cfg["providers"][0])[0], ["Action", "Comedy"])

    def test_a_provider_whose_list_was_never_read_is_due(self):
        p = self.cfg["providers"][0]
        orig = vodcat.cache_path
        vodcat.cache_path = lambda pid, suffix="": os.path.join(self.tmp, "missing.json")
        try:
            p["refresh_hours"] = 0   # refreshed by hand only: still read once, the page needs the titles
            self.assertTrue(self.lib._due(p))
            self.lib.state["p2"] = {"last_try": __import__("time").time()}
            self.assertFalse(self.lib._due(p))   # a failed try waits ten minutes
            self.lib.state.pop("p2")
            p["enabled"] = False
            self.assertFalse(self.lib._due(p))
        finally:
            vodcat.cache_path = orig

    def test_a_show_whose_episodes_were_all_deleted_after_watching_stays_picked(self):
        self.lib.sync("p2")
        self.deleted.update(f for f, b in self.files.items() if b.get("GroupID") == "coax-p2-s2")
        self.lib.sync("p2")
        self.assertEqual(self.cfg["providers"][0]["vod"]["picks"]["series"], ["s2"])

    def test_most_picks_gone_at_once_is_a_different_dvr_not_deletions(self):
        p = self.cfg["providers"][0]
        p["vod"]["all"] = {"movies": [], "series": []}
        p["vod"]["picks"] = {"movies": ["1", "3", "4"], "series": ["s2"]}
        self.lib.sync("p2")
        self.unknown = True   # another Channels DVR: it has never heard of any of them
        self.deleted_shows.add("coax-p2-s2")
        self.lib.sync("p2")
        self.assertEqual(p["vod"]["picks"], {"movies": ["1", "3", "4"], "series": ["s2"]})

    def test_another_providers_new_picks_stop_a_running_import(self):
        self.cfg["providers"][0]["vod"]["picks"] = {"movies": [], "series": []}
        seen = []

        def on_post(body):
            seen.append(body["Path"])
            self.lib._urgent.add("p9")
        self.on_post = on_post
        create = vodlib.CREATE_WORKERS
        vodlib.CREATE_WORKERS = 1
        try:
            with self.assertRaises(vodlib._Preempted):
                self.lib._sync("p2")
        finally:
            vodlib.CREATE_WORKERS = create
        self.assertEqual(len(seen), 1)

    def test_a_path_that_now_plays_another_title_is_a_new_item(self):
        self.lib.sync("p2")
        rel = "Movies/.coax/p2/Up (2009)/Up (2009).strm"
        old = self.lib.state["p2"]["files"][rel]
        self.lib.state["p2"]["src"][rel] = "m/999.mkv"   # as if another copy had lived there
        self.lib.sync("p2")
        new = self.lib.state["p2"]["files"][rel]
        self.assertNotEqual(new, old)
        self.assertIn(("DELETE", "/dvr/files/%s" % old), self.calls)
        self.assertTrue(os.path.isfile(os.path.join(self.imports, rel)))   # the new item's file is there
        self.assertEqual(self.lib.state["p2"]["src"][rel], "m/1.mkv")

    def test_a_changed_path_whose_old_item_will_not_go_waits(self):
        self.lib.sync("p2")
        rel = "Movies/.coax/p2/Up (2009)/Up (2009).strm"
        old = self.lib.state["p2"]["files"][rel]
        self.lib.state["p2"]["src"][rel] = "m/999.mkv"
        real = self.dvr

        def failing(cfg, method, path, body=None):
            if method == "DELETE" and path == "/dvr/files/%s" % old:
                from app import channels_dvr
                raise channels_dvr.DvrError("Channels DVR answered 500 for DELETE")
            return real(cfg, method, path, body)
        self.lib._dvr_call = failing
        self.lib.sync("p2")
        self.assertEqual(self.lib.state["p2"]["files"][rel], old)   # never two items for one path
        self.lib._dvr_call = real
        self.lib.sync("p2")
        self.assertNotEqual(self.lib.state["p2"]["files"][rel], old)

    def test_a_pick_deleted_then_another_copy_picked_settles_at_once(self):
        p = self.cfg["providers"][0]
        p["vod"]["all"] = {"movies": [], "series": []}
        p["vod"]["picks"] = {"movies": ["2"], "series": []}
        self.lib.sync("p2")
        self.deleted.update(self.files)
        self.lib.sync("p2")
        p["vod"]["picks"] = {"movies": ["1"], "series": []}   # the other copy of Up, same path
        self.lib.sync("p2")
        made = len(self.files)
        deletes = len([c for c in self.calls if c[0] == "DELETE"])
        self.lib.sync("p2")
        self.assertEqual((len(self.files), len([c for c in self.calls if c[0] == "DELETE"])), (made, deletes))

    def test_picks_gone_from_an_emptied_trash_are_still_respected(self):
        p = self.cfg["providers"][0]
        p["vod"]["all"] = {"movies": ["Comedy"], "series": []}
        p["vod"]["picks"] = {"movies": ["1", "2", "3"], "series": []}
        self.lib.sync("p2")
        amelie = next(f for f, b in self.files.items() if "Am" in b["Path"])
        self.unknown = {f for f in self.files if f != amelie}   # the picks are gone for good, the Add all title is not
        self.lib.sync("p2")
        self.assertEqual(p["vod"]["picks"]["movies"], [])

    def test_only_hand_picks_all_unknown_are_kept(self):
        # nothing of coax's that is not a pick to tell this DVR from another one: keep the picks
        p = self.cfg["providers"][0]
        p["vod"]["all"] = {"movies": [], "series": []}
        p["vod"]["picks"] = {"movies": ["1", "2", "3"], "series": []}
        self.lib.sync("p2")
        self.unknown = True
        self.lib.sync("p2")
        self.assertEqual(p["vod"]["picks"]["movies"], ["1", "2", "3"])

    def test_another_dvr_with_items_of_the_same_ids_does_not_drop_picks(self):
        p = self.cfg["providers"][0]
        p["vod"]["all"] = {"movies": ["Comedy"], "series": []}
        p["vod"]["picks"] = {"movies": ["1", "2", "3"], "series": []}
        self.lib.sync("p2")
        amelie = next(f for f, b in self.files.items() if "Am" in b["Path"])
        self.files[amelie] = dict(self.files[amelie], Path="Recordings/Someone else's show.mpg")   # same id, not ours
        self.unknown = {f for f in self.files if f != amelie}
        self.lib.sync("p2")
        self.assertEqual(p["vod"]["picks"]["movies"], ["1", "2", "3"])

    def test_a_changed_path_whose_old_item_is_already_gone_moves_on(self):
        self.lib.sync("p2")
        rel = "Movies/.coax/p2/Up (2009)/Up (2009).strm"
        old = self.lib.state["p2"]["files"][rel]
        self.lib.state["p2"]["src"][rel] = "m/999.mkv"
        real = self.dvr

        def gone(cfg, method, path, body=None):
            if path.startswith("/dvr/files/%s" % old) and method in ("DELETE", "PUT"):
                from app import channels_dvr
                raise channels_dvr.DvrError("Channels DVR answered 404 for %s %s: not found" % (method, path))
            return real(cfg, method, path, body)
        self.lib._dvr_call = gone
        self.lib.sync("p2")
        self.assertNotEqual(self.lib.state["p2"]["files"][rel], old)

    def test_a_long_removal_yields_to_new_picks(self):
        self.lib.sync("p2")
        p = self.cfg["providers"][0]
        p["vod"]["all"] = {"movies": [], "series": []}   # Action and Comedy leave: 3 movies to remove
        old = vodlib.REMOVE_BATCH
        vodlib.REMOVE_BATCH = 1
        real = self.dvr
        seen = []

        def dvr(cfg, method, path, body=None):
            if method == "DELETE" and path.startswith("/dvr/files/"):
                seen.append(path)
                if len(seen) == 1:
                    self.lib._urgent.add("p2")   # a pick is saved while the removal runs
            return real(cfg, method, path, body)
        self.lib._dvr_call = dvr
        try:
            with self.assertRaises(vodlib._Preempted):
                self.lib._sync("p2")
            self.assertEqual(len(seen), 1)   # stopped after the first batch
            self.lib._sync("p2")             # carries on
        finally:
            vodlib.REMOVE_BATCH = old
            self.lib._dvr_call = real
        self.assertEqual(len(seen), 3)

    def test_picks_are_made_before_the_rewrite_and_the_removals(self):
        self.lib.sync("p2")
        p = self.cfg["providers"][0]
        p["vod"]["all"] = {"movies": [], "series": []}
        p["vod"]["picks"] = {"movies": [], "series": ["s1"]}   # a show not in Channels DVR yet
        order = []
        real = self.dvr

        def dvr(cfg, method, path, body=None):
            if method == "POST" and path == "/dvr/files":
                order.append("create")
            if method == "DELETE" and path.startswith("/dvr/files/"):
                order.append("delete")
            return real(cfg, method, path, body)
        self.lib._dvr_call = dvr
        self.lib._sync("p2")
        self.lib._dvr_call = real
        self.assertEqual(order[0], "create")
        self.assertIn("delete", order)

    def test_removing_a_whole_provider_yields_to_new_picks(self):
        self.lib.sync("p2")
        total = len(self.lib.state["p2"]["files"])
        self.cfg["providers"][0]["vod"].update(all={"movies": [], "series": []}, picks={"movies": [], "series": []})
        old = vodlib.REMOVE_BATCH
        vodlib.REMOVE_BATCH = 1
        real = self.dvr
        seen = []

        def dvr(cfg, method, path, body=None):
            if method == "DELETE" and path.startswith("/dvr/files/"):
                seen.append(path)
                if len(seen) == 1:
                    self.lib._urgent.add("p7")   # another provider's pick arrives during the removal
            return real(cfg, method, path, body)
        self.lib._dvr_call = dvr
        try:
            with self.assertRaises(vodlib._Preempted):
                self.lib._sync("p2")
            self.assertEqual(len(seen), 1)
            self.lib._urgent.clear()
            self.lib._sync("p2")
        finally:
            vodlib.REMOVE_BATCH = old
            self.lib._dvr_call = real
        self.assertEqual(len(seen), total)   # every item once, none twice
        self.assertNotIn("p2", self.lib.state)

    def test_titles_that_will_not_delete_are_reported_and_retried_later(self):
        self.lib.sync("p2")
        p = self.cfg["providers"][0]
        p["vod"].update(all={"movies": [], "series": []}, picks={"movies": [], "series": []})
        stuck = sorted(self.lib.state["p2"]["files"].values())[0]
        real = self.dvr

        def dvr(cfg, method, path, body=None):
            if method == "DELETE" and path == "/dvr/files/%s" % stuck:
                from app import channels_dvr
                raise channels_dvr.DvrError("Channels DVR answered 500 for DELETE %s: busy" % path)
            return real(cfg, method, path, body)
        self.lib._dvr_call = dvr
        self.lib.sync("p2")
        st = self.lib.state["p2"]
        self.assertEqual(list(st["files"].values()), [stuck])   # every other title went
        self.assertIn("could not be removed", st["error"])
        self.assertEqual(st["present"], [])
        self.assertFalse(self.lib._due(p))   # not again every minute
        st["last_try"] -= 601
        self.lib._dvr_call = real
        self.assertTrue(self.lib._due(p))
        self.lib.sync("p2")
        self.assertNotIn("p2", self.lib.state)

    def test_a_switched_off_provider_with_nothing_chosen_is_not_retried_every_minute(self):
        self.lib.sync("p2")
        p = self.cfg["providers"][0]
        p["vod"].update(all={"movies": [], "series": []}, picks={"movies": [], "series": []})
        p["enabled"] = False
        p["refresh_hours"] = 0
        self.assertFalse(self.lib._due(p))

    def test_a_switched_off_provider_with_a_backlog_is_not_due(self):
        import time as _t
        p = self.cfg["providers"][0]
        self.lib.state["p2"] = {"continue_at": _t.time() - 5, "files": {"x": "1"}, "present": []}
        self.assertTrue(self.lib._due(p))
        p["enabled"] = False
        self.assertFalse(self.lib._due(p))

    def test_an_urgent_mark_of_a_deleted_provider_is_forgotten(self):
        self.lib._urgent.add("gone")
        self.lib.run_once()
        self.assertEqual(self.lib._urgent, set())

    def test_a_failing_sync_with_a_backlog_waits_ten_minutes(self):
        p = self.cfg["providers"][0]
        import time as _t
        self.lib.state["p2"] = {"continue_at": _t.time() - 5, "last_try": _t.time(), "files": {"x": "1"}, "present": []}
        self.assertFalse(self.lib._due(p))
        self.lib.state["p2"]["last_try"] = _t.time() - 601
        self.assertTrue(self.lib._due(p))

    def test_titles_the_user_deleted_are_not_mistaken_for_another_dvr(self):
        p = self.cfg["providers"][0]
        p["vod"]["all"] = {"movies": [], "series": []}
        p["vod"]["picks"] = {"movies": ["1", "3", "4"], "series": ["s2"]}
        self.lib.sync("p2")
        self.deleted.update(f for f, b in self.files.items() if b.get("GroupID") == "movies")   # in the trash
        self.lib.sync("p2")
        self.assertEqual(p["vod"]["picks"], {"movies": [], "series": ["s2"]})

    def test_nothing_chosen_clears_the_library_but_keeps_the_catalog(self):
        self.lib.sync("p2")
        self.cfg["providers"][0]["vod"].update(all={"movies": [], "series": []}, picks={"movies": [], "series": []})
        self.lib.sync("p2")
        self.assertFalse(os.path.exists(os.path.join(self.imports, "Movies", ".coax", "p2")))
        self.assertEqual(self.lib.present("p2"), set())


class FakeLibrary:
    def __init__(self):
        self.requests = []
        self.in_dvr = set()

    def present(self, pid):
        return set(self.in_dvr)

    def status(self, pid):
        return {"running": None}

    def request(self, pid=None, urgent=False):
        self.requests.append((pid, urgent))


from tests.test_server_api import ApiTestCase  # noqa: E402


class OnDemandApiTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.add_provider()
        self.app.ondemand_titles = FakeCatalogs(VOD)
        self.app.vod = self.lib = FakeLibrary()

        def mutate(cfg):
            cfg["providers"][0]["vod"] = {"movies": ["Action", "4K", "Comedy"], "series": ["Drama"]}   # 1.0.8
        self.store.update(mutate)

    def vod(self):
        return self.store.get()["providers"][0]["vod"]

    def test_frame_counts_and_an_upgrade_keeps_every_group_whole(self):
        status, body, _ = self.request("GET", "/api/ondemand")
        self.assertEqual(status, 200, body)
        p = body["providers"][0]
        self.assertEqual([(g["name"], g["count"], g["add_all"]) for g in p["groups"]["movies"]],
                         [("Action", 2, True), ("4K", 1, True), ("Comedy", 1, True)])
        self.assertEqual((body["pace"]["episodes"], body["movies_in_channels"]), (110, 0))

    def test_catalog_and_content_pages(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": ["Action"], "series": []},
                                                                      picks={"movies": ["4"], "series": []}))
        self.lib.in_dvr = {"m:1", "m:3"}
        status, body, _ = self.request("GET", "/api/ondemand/titles?view=catalog&limit=2")
        self.assertEqual((status, body["total"], len(body["items"])), (200, 6, 2))   # Hidden's title is not offered
        status, body, _ = self.request("GET", "/api/ondemand/titles?view=content")
        self.assertEqual([(i["key"], i["via"], i["in_channels"], i["pending"]) for i in body["items"]],
                         [("m:4", "pick", False, True), ("m:1", "all", True, False), ("m:3", "all", True, False)])
        status, body, _ = self.request("GET", "/api/ondemand/titles?view=content&filter=pending")
        self.assertEqual([i["key"] for i in body["items"]], ["m:4"])
        status, body, _ = self.request("GET", "/api/ondemand/titles?view=catalog&filter=not_added")
        self.assertEqual(sorted(i["key"] for i in body["items"]), ["m:2", "s:s1", "s:s2"])
        status, body, _ = self.request("GET", "/api/ondemand/titles?view=catalog&filter=chosen")
        self.assertEqual(sorted(i["key"] for i in body["items"]), ["m:1", "m:3", "m:4"])
        status, body, _ = self.request("GET", "/api/ondemand/titles?view=catalog&q=heat+1995")
        self.assertEqual([i["key"] for i in body["items"]], ["m:3"])
        status, body, _ = self.request("GET", "/api/ondemand/titles?view=content&keys=1")
        self.assertEqual(body["keys"], [{"provider": "p1", "key": "m:4", "via": "pick", "draft": ""}])   # Add all titles are never selectable
        for bad in ("view=x", "kind=x", "filter=x", "limit=0"):
            self.assertEqual(self.request("GET", "/api/ondemand/titles?" + bad)[0], 400, bad)

    def test_draft_is_kept_until_save_and_a_stale_page_cannot_overwrite_it(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": [], "series": []}))
        status, d, _ = self.request("GET", "/api/ondemand/draft")
        self.assertEqual((status, d["pending"], d["notes"]), (200, {}, []))
        status, put, _ = self.request("PUT", "/api/ondemand/draft",
                                      {"rev": d["rev"], "pending": {"p1": {"m:3": "add", "s:s2": "add"}}})
        self.assertEqual(status, 200, put)
        self.assertEqual(self.request("PUT", "/api/ondemand/draft", {"rev": d["rev"], "pending": {}})[0], 409)
        self.assertEqual(self.vod()["picks"], {"movies": [], "series": []})   # nothing applied before Save
        self.assertEqual(self.lib.requests, [])
        status, body, _ = self.request("GET", "/api/ondemand/titles?view=content")
        self.assertEqual([(i["key"], i["draft"]) for i in body["items"]], [("m:3", "add"), ("s:s2", "add")])   # newest first
        # a reload (or another device) gets the same draft back
        again = ondemand.Draft(self.store.data_dir)
        self.assertEqual(again.data["pending"], {"p1": {"m:3": "add", "s:s2": "add"}})
        self.assertEqual(self.request("POST", "/api/ondemand/save", {"rev": d["rev"]})[0], 409)
        status, saved, _ = self.request("POST", "/api/ondemand/save", {"rev": put["rev"]})
        self.assertEqual((status, saved["added"], saved["removed"]), (200, 2, 0), saved)
        self.assertEqual(self.vod()["picks"], {"movies": ["3"], "series": ["s2"]})
        self.assertEqual(self.lib.requests, [("p1", True)])   # hand-picks go ahead of any Add all import
        self.assertEqual(self.request("GET", "/api/ondemand/draft")[1]["pending"], {})

    def test_a_draft_title_the_provider_dropped_is_dropped_with_a_note(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": [], "series": []}))
        rev = self.request("GET", "/api/ondemand/draft")[1]["rev"]
        self.request("PUT", "/api/ondemand/draft", {"rev": rev, "pending": {"p1": {"m:3": "add", "m:77": "add"}}})
        status, d, _ = self.request("GET", "/api/ondemand/draft")
        self.assertEqual(d["pending"], {"p1": {"m:3": "add"}})
        self.assertEqual(d["notes"], ["1 unsaved change was dropped: the provider no longer offers that title."])

    def test_add_all_switch_and_unsaved_changes_inside_it(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": [], "series": []},
                                                                      picks={"movies": ["3"], "series": []}))
        rev = self.request("GET", "/api/ondemand/draft")[1]["rev"]
        self.request("PUT", "/api/ondemand/draft", {"rev": rev, "pending": {"p1": {"m:1": "add", "m:4": "add"}}})
        status, body, _ = self.request("POST", "/api/ondemand/add-all",
                                       {"provider": "p1", "kind": "movies", "group": "Action", "on": True})
        self.assertEqual((status, body["dropped"]), (200, 1), body)
        self.assertEqual((self.vod()["all"]["movies"], self.vod()["picks"]["movies"]), (["Action"], []))
        self.assertEqual(self.request("GET", "/api/ondemand/draft")[1]["pending"], {"p1": {"m:4": "add"}})
        self.assertEqual(self.lib.requests[-1], ("p1", False))   # on: nothing to stop
        self.request("POST", "/api/ondemand/add-all", {"provider": "p1", "kind": "movies", "group": "Action", "on": False})
        self.assertEqual(self.lib.requests[-1], ("p1", True))    # off: a running import stops adding it
        status, body, _ = self.request("POST", "/api/ondemand/add-all",
                                       {"provider": "p1", "kind": "movies", "group": "Nope", "on": True})
        self.assertEqual(status, 400)
        self.assertEqual(self.request("POST", "/api/ondemand/add-all", {"provider": "p1"})[0], 400)

    def test_making_a_group_unavailable_takes_its_add_all_and_picks_away(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": ["Action"], "series": ["Drama"]},
                                                                      picks={"movies": ["4"], "series": []}))
        from unittest import mock
        with mock.patch.object(vodcat, "summary", lambda pid: {}):
            status, body, _ = self.request("PUT", "/api/providers/p1/vod", {"movies": ["Action"], "series": []})
            self.assertEqual(status, 200, body)
            self.request("PUT", "/api/providers/p1/vod", {"movies": ["Action", "Comedy"], "series": []})
        vod = self.vod()
        self.assertEqual((vod["movies"], vod["all"], vod["picks"]),
                         (["Action", "Comedy"], {"movies": ["Action"], "series": []}, {"movies": [], "series": []}))
        # a pick whose title the provider left out for now is kept
        self.store.update(lambda c: c["providers"][0]["vod"]["picks"].update(movies=["404"]))
        with mock.patch.object(vodcat, "summary", lambda pid: {}):
            self.request("PUT", "/api/providers/p1/vod", {"movies": ["Action", "Comedy"], "series": []})
        self.assertEqual(self.vod()["picks"]["movies"], ["404"])
        # a group made available adds nothing by itself
        self.assertEqual(self.vod()["all"]["movies"], ["Action"])

    def test_preview_counts_what_really_leaves_and_joins(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": ["Action", "4K"], "series": []},
                                                                      picks={"movies": ["4"], "series": ["s2"]}))
        self.app.ondemand_episodes.counts = lambda pid, m3u=False: {"s2": 7}
        st, d, _ = self.request("POST", "/api/ondemand/preview",
                             {"provider": "p1", "add_all": {"kind": "movies", "group": "4K", "on": False}})
        # Up's 4K copy is the same title Action carries: nothing leaves
        self.assertEqual((st, d["leaving"]["titles"]), (200, 0), d)
        st, d, _ = self.request("POST", "/api/ondemand/preview",
                             {"provider": "p1", "add_all": {"kind": "movies", "group": "Action", "on": False}})
        self.assertEqual((d["leaving"]["movies"], d["leaving"]["titles"]), (1, 1))   # Heat (Up stays through 4K)
        st, d, _ = self.request("POST", "/api/ondemand/preview",
                             {"provider": "p1", "add_all": {"kind": "series", "group": "Drama", "on": True}})
        # Breaking Bad joins (its episode list not read yet); Lost was picked and only becomes the group's
        self.assertEqual((d["joining"]["shows"], d["joining"]["episodes"], d["joining"]["shows_unread"]), (1, 0, 1))
        self.assertEqual(d["leaving"]["titles"], 0)
        st, d, _ = self.request("POST", "/api/ondemand/preview",
                             {"provider": "p1", "available": {"movies": ["Action"], "series": []}})
        self.assertEqual((d["leaving"]["movies"], d["leaving"]["shows"]), (1, 1))   # Amelie and Lost; Up stays
        self.assertEqual(self.request("POST", "/api/ondemand/preview", {"provider": "p1"})[0], 400)

    def test_preview_counts_a_pick_folded_into_an_add_all_copy_as_leaving(self):
        # Up: copy 1 in Action (Add all), copy 2 in 4K hand-picked. Add all on for 4K folds copy 2 into the one copy.
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": ["Action"], "series": []},
                                                                      picks={"movies": ["2"], "series": []}))
        st, d, _ = self.request("POST", "/api/ondemand/preview",
                                {"provider": "p1", "add_all": {"kind": "movies", "group": "4K", "on": True}})
        self.assertEqual((d["leaving"]["titles"], d["joining"]["titles"]), (1, 0))

    def test_in_channels_filter_and_duplicates_together(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": ["Action"], "series": []},
                                                                      picks={"movies": ["2"], "series": []}))
        self.lib.in_dvr = {"m:1"}
        st, body, _ = self.request("GET", "/api/ondemand/titles?view=catalog&filter=in_channels")
        self.assertEqual([i["key"] for i in body["items"]], ["m:1"])
        st, body, _ = self.request("GET", "/api/ondemand/titles?view=content&filter=duplicates")
        self.assertEqual([(i["key"], i["quality"]) for i in body["items"]], [("m:2", "4K"), ("m:1", "HD")])

    def test_a_draft_change_in_a_group_made_unavailable_says_so(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": [], "series": []}))
        rev = self.request("GET", "/api/ondemand/draft")[1]["rev"]
        self.request("PUT", "/api/ondemand/draft", {"rev": rev, "pending": {"p1": {"m:4": "add"}}})
        self.store.update(lambda c: c["providers"][0]["vod"].update(movies=["Action", "4K"]))
        notes = self.request("GET", "/api/ondemand/draft")[1]["notes"]
        self.assertEqual(notes, ["1 unsaved change was dropped: its group is no longer available (Providers page)."])

    def test_status_page_lists_video_on_demand_plays(self):
        class Plays:
            def status(self):
                import time
                return [{"provider_id": "p1", "provider_name": "Provider A", "line_id": "l1", "line_name": "Line 1",
                         "client_ip": "10.0.0.5", "name": "Heat (1995)", "kind": "movie",
                         "started": time.time() - 65, "sent": 5000000, "streaming": True}]
        self.app.vod_plays = Plays()
        status, body, _ = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        play = body["vod_plays"][0]
        self.assertEqual((play["name"], play["line_name"]), ("Heat (1995)", "Line 1"))
        self.assertGreaterEqual(play["seconds"], 64)
        self.assertNotIn("started", play)

    def test_status_stop_names_the_viewer_to_the_plex_conversions(self):
        calls = []

        class Transcoder:
            def stop_reading(self, fragment, viewer):
                calls.append((fragment, viewer))
                return 1

        class Plex:
            transcoder = Transcoder()

        class Plays:
            def stop_title(self, *args):
                calls.append(args)
                return 1
        self.app.plex, self.app.vod_plays = Plex(), Plays()
        status, body, _ = self.request("POST", "/api/status/stop", {"type": "vod", "client_ip": "10.0.0.5",
                                                                    "provider_id": "p1", "kind": "movie", "item_id": "7"})
        self.assertEqual(status, 200, body)
        self.assertEqual(calls, [("/vod/p1/m/7.", "10.0.0.5"), ("10.0.0.5", "p1", "movie", "7")])

    # ---------------------------------------------------------------- Plex as a destination
    def test_plex_helpers_only_count_available_groups_and_an_upgrade_sends_nothing_to_plex(self):
        p = self.store.get()["providers"][0]
        self.assertEqual((vodlib.plex_all(p), vodlib.plex_picks(p)), ((set(), set()), (set(), set())))
        p = {"vod": {"movies": ["Action"], "series": [], "plex_all": {"movies": ["Action", "Gone"], "series": ["X"]},
                     "plex_picks": {"movies": [3], "series": ["s1"]}}}
        self.assertEqual(vodlib.plex_all(p), ({"Action"}, set()))
        self.assertEqual(vodlib.plex_picks(p), ({"3"}, {"s1"}))
        vod = vodlib.materialize({"movies": ["Action"], "series": []})
        self.assertEqual((vod["plex_all"], vod["plex_picks"]),
                         ({"movies": [], "series": []}, {"movies": [], "series": []}))

    def test_plex_draft_saves_plex_picks_and_leaves_channels_alone(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": ["Action"], "series": []}))
        rev = self.request("GET", "/api/ondemand/draft")[1]["rev"]
        # Heat (Action, Add all to Channels DVR) can still go to Plex; Amelie to both
        status, put, _ = self.request("PUT", "/api/ondemand/draft", {
            "rev": rev, "pending": {"p1": {"m:4": "add"}}, "plex": {"p1": {"m:3": "add", "m:4": "add"}}})
        self.assertEqual(status, 200, put)
        d = self.request("GET", "/api/ondemand/draft")[1]
        self.assertEqual((d["pending"], d["plex"]), ({"p1": {"m:4": "add"}}, {"p1": {"m:3": "add", "m:4": "add"}}))
        # a page that only sends Channels DVR changes keeps the Plex ones
        put = self.request("PUT", "/api/ondemand/draft", {"rev": d["rev"], "pending": {"p1": {"m:4": "add"}}})[1]
        status, saved, _ = self.request("POST", "/api/ondemand/save", {"rev": put["rev"]})
        self.assertEqual((status, saved["added"], saved["plex_added"]), (200, 1, 2), saved)
        vod = self.vod()
        self.assertEqual((vod["picks"]["movies"], sorted(vod["plex_picks"]["movies"])), (["4"], ["3", "4"]))
        self.assertEqual(self.lib.requests, [("p1", True)])   # only Channels DVR has an import to run
        d = self.request("GET", "/api/ondemand/draft")[1]
        self.assertEqual((d["pending"], d["plex"]), ({}, {}))
        status, body, _ = self.request("GET", "/api/ondemand/titles?view=content&kind=movies")
        rows = {i["key"]: (i["via"], i["in_plex"], i["plex_pick"]) for i in body["items"]}
        self.assertEqual(rows, {"m:1": ("all", False, False), "m:3": ("all", True, True), "m:4": ("pick", True, True)})
        st, body, _ = self.request("GET", "/api/ondemand/titles?view=catalog&filter=in_plex")
        self.assertEqual(sorted(i["key"] for i in body["items"]), ["m:3", "m:4"])
        # a Plex remove takes the title out of Plex only
        rev = self.request("GET", "/api/ondemand/draft")[1]["rev"]
        rev = self.request("PUT", "/api/ondemand/draft", {"rev": rev, "pending": {}, "plex": {"p1": {"m:4": "remove"}}})[1]["rev"]
        saved = self.request("POST", "/api/ondemand/save", {"rev": rev})[1]
        self.assertEqual((saved["removed"], saved["plex_removed"]), (0, 1))
        self.assertEqual((self.vod()["picks"]["movies"], self.vod()["plex_picks"]["movies"]), (["4"], ["3"]))
        bad = self.request("PUT", "/api/ondemand/draft", {"rev": saved["rev"], "pending": {}, "plex": {"p1": {"m:4": "x"}}})
        self.assertEqual(bad[0], 400)

    def test_plex_add_all_is_its_own_switch(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": [], "series": []},
                                                                      picks={"movies": ["3"], "series": []},
                                                                      plex_picks={"movies": ["1"], "series": []}))
        rev = self.request("GET", "/api/ondemand/draft")[1]["rev"]
        self.request("PUT", "/api/ondemand/draft", {"rev": rev, "pending": {"p1": {"m:1": "add"}},
                                                    "plex": {"p1": {"m:3": "add", "m:4": "add"}}})
        st, d, _ = self.request("POST", "/api/ondemand/preview", {
            "provider": "p1", "add_all": {"kind": "movies", "group": "Action", "on": True, "dest": "plex"}})
        self.assertEqual((st, d["joining"]["titles"], d["leaving"]["titles"]), (200, 1, 0), d)   # Heat joins Plex
        status, body, _ = self.request("POST", "/api/ondemand/add-all", {
            "provider": "p1", "kind": "movies", "group": "Action", "on": True, "dest": "plex"})
        self.assertEqual((status, body["dropped"]), (200, 1), body)   # the Plex add of Heat
        vod = self.vod()
        self.assertEqual((vod["plex_all"]["movies"], vod["plex_picks"]["movies"]), (["Action"], []))
        self.assertEqual((vod["all"]["movies"], vod["picks"]["movies"]), ([], ["3"]))   # Channels DVR untouched
        d = self.request("GET", "/api/ondemand/draft")[1]
        self.assertEqual((d["pending"], d["plex"]), ({"p1": {"m:1": "add"}}, {"p1": {"m:4": "add"}}))
        self.assertEqual(self.lib.requests, [])   # nothing for the Channels DVR import to do
        frame = self.request("GET", "/api/ondemand")[1]
        action = frame["providers"][0]["groups"]["movies"][0]
        self.assertEqual((action["add_all"], action["plex_all"], action["in_plex"]), (False, True, 2))
        self.assertEqual(frame["plex"], {"enabled": False, "available": True})
        # select all: Plex's Add all titles are not selectable for Plex, still are for Channels DVR
        keys = self.request("GET", "/api/ondemand/titles?view=catalog&kind=movies&group=Action&keys=1&dest=plex")[1]
        self.assertEqual(keys["keys"], [])
        keys = self.request("GET", "/api/ondemand/titles?view=catalog&kind=movies&group=Action&keys=1")[1]
        self.assertEqual(sorted(k["key"] for k in keys["keys"]), ["m:1", "m:3"])
        self.assertEqual(self.request("POST", "/api/ondemand/add-all", {
            "provider": "p1", "kind": "movies", "group": "Action", "on": True, "dest": "tv"})[0], 400)
        # making the group unavailable takes Plex's Add all and picks away too
        from unittest import mock
        self.store.update(lambda c: c["providers"][0]["vod"]["plex_picks"].update(movies=["4"]))
        with mock.patch.object(vodcat, "summary", lambda pid: {}):
            self.request("PUT", "/api/providers/p1/vod", {"movies": ["4K"], "series": ["Drama"]})
        self.assertEqual((self.vod()["plex_all"]["movies"], self.vod()["plex_picks"]["movies"]), ([], []))

    # ---------------------------------------------------------------- Jellyfin as a destination
    def test_jellyfin_draft_save_add_all_and_filters_leave_the_others_alone(self):
        class Sync:
            requests = 0

            def request(self):
                Sync.requests += 1
        self.app.jellyfin = Sync()
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": ["Action"], "series": []}))
        self.store.update(lambda c: c["jellyfin"].update(enabled=True, url="http://jellyfin.test:8096", api_key="k"))
        p =self.store.get()["providers"][0]
        self.assertEqual((vodlib.jellyfin_all(p), vodlib.jellyfin_picks(p)), ((set(), set()), (set(), set())))
        rev = self.request("GET", "/api/ondemand/draft")[1]["rev"]
        status, put, _ = self.request("PUT", "/api/ondemand/draft", {
            "rev": rev, "pending": {}, "plex": {"p1": {"m:3": "add"}}, "jellyfin": {"p1": {"m:4": "add", "s:s1": "add"}}})
        self.assertEqual(status, 200, put)
        d = self.request("GET", "/api/ondemand/draft")[1]
        self.assertEqual((d["plex"], d["jellyfin"]), ({"p1": {"m:3": "add"}}, {"p1": {"m:4": "add", "s:s1": "add"}}))
        st, body, _ = self.request("GET", "/api/ondemand/titles?view=content&filter=draft")
        self.assertEqual(sorted((i["key"], i["jellyfin_draft"]) for i in body["items"]),
                         [("m:3", ""), ("m:4", "add"), ("s:s1", "add")])
        # a page that sends only Channels DVR and Plex changes keeps the Jellyfin ones
        put = self.request("PUT", "/api/ondemand/draft", {"rev": d["rev"], "pending": {}, "plex": {"p1": {"m:3": "add"}}})[1]
        status, saved, _ = self.request("POST", "/api/ondemand/save", {"rev": put["rev"]})
        self.assertEqual((status, saved["added"], saved["plex_added"], saved["jellyfin_added"]), (200, 0, 1, 2), saved)
        vod = self.vod()
        self.assertEqual((vod["jellyfin_picks"], vod["plex_picks"]["movies"], vod["picks"]["movies"]),
                         ({"movies": ["4"], "series": ["s1"]}, ["3"], []))
        self.assertEqual((self.lib.requests, Sync.requests), ([], 1))   # no Channels DVR import, one Jellyfin sync
        self.assertEqual(self.request("GET", "/api/ondemand/draft")[1]["jellyfin"], {})
        st, body, _ = self.request("GET", "/api/ondemand/titles?view=catalog&filter=in_jellyfin")
        rows = {i["key"]: (i["in_jellyfin"], i["jellyfin_pick"], i["jellyfin_via"]) for i in body["items"]}
        self.assertEqual(rows, {"m:4": (True, True, "pick"), "s:s1": (True, True, "pick")})
        st, body, _ = self.request("GET", "/api/ondemand/titles?view=catalog&filter=picked")
        self.assertEqual(sorted(i["key"] for i in body["items"]), ["m:3", "m:4", "s:s1"])   # every destination
        # Add all to Jellyfin: its own switch, its picks inside the group fold in, the others untouched
        st, pv, _ = self.request("POST", "/api/ondemand/preview", {
            "provider": "p1", "add_all": {"kind": "series", "group": "Drama", "on": True, "dest": "jellyfin"}})
        self.assertEqual((st, pv["joining"]["shows"]), (200, 1), pv)   # Lost joins; Breaking Bad was picked
        status, body, _ = self.request("POST", "/api/ondemand/add-all", {
            "provider": "p1", "kind": "series", "group": "Drama", "on": True, "dest": "jellyfin"})
        self.assertEqual(status, 200, body)
        vod = self.vod()
        self.assertEqual((vod["jellyfin_all"], vod["jellyfin_picks"]["series"]),
                         ({"movies": [], "series": ["Drama"]}, []))
        self.assertEqual((vod["all"]["series"], vod["plex_all"]["series"], Sync.requests), ([], [], 2))
        frame = self.request("GET", "/api/ondemand")[1]
        drama = frame["providers"][0]["groups"]["series"][0]
        self.assertEqual((drama["jellyfin_all"], drama["in_jellyfin"], drama["jellyfin_picked"], drama["add_all"]),
                         (True, 2, 0, False))
        comedy = frame["providers"][0]["groups"]["movies"][2]
        self.assertEqual((comedy["jellyfin_picked"], comedy["in_jellyfin"]), (1, 1))
        self.assertEqual(frame["jellyfin"], {"enabled": True})
        keys =self.request("GET", "/api/ondemand/titles?view=catalog&kind=series&keys=1&dest=jellyfin")[1]
        self.assertEqual(keys["keys"], [])   # Jellyfin's Add all titles are not selectable for Jellyfin
        keys = self.request("GET", "/api/ondemand/titles?view=catalog&kind=series&keys=1&dest=channels,jellyfin")[1]
        self.assertEqual(sorted(k["key"] for k in keys["keys"]), ["s:s1", "s:s2"])
        self.assertEqual(keys["keys"][0]["jellyfin_via"], "all")
        bad = self.request("PUT", "/api/ondemand/draft", {"rev": 99, "pending": {}, "jellyfin": {"p1": {"m:4": "x"}}})
        self.assertEqual(bad[0], 400)

    def test_jellyfin_switched_off_chooses_nothing_and_its_changes_wait(self):
        self.store.update(lambda c: c["providers"][0]["vod"].update(all={"movies": [], "series": []},
                                                                    jellyfin_all={"movies": ["Action"], "series": []}))
        self.assertFalse(self.store.get()["jellyfin"]["enabled"])
        body = self.request("GET", "/api/ondemand/titles?view=content")[1]
        self.assertEqual(body["items"], [])   # Jellyfin's Add all is not shown as anywhere while it is off
        body = self.request("GET", "/api/ondemand/titles?view=catalog&filter=not_added")[1]
        self.assertEqual(sorted(i["key"] for i in body["items"]), ["m:1", "m:2", "m:3", "m:4", "s:s1", "s:s2"])
        action = self.request("GET", "/api/ondemand")[1]["providers"][0]["groups"]["movies"][0]
        self.assertFalse(action["jellyfin_all"])
        for path, body in (("/api/ondemand/add-all", {"provider": "p1", "kind": "movies", "group": "Action",
                                                      "on": False, "dest": "jellyfin"}),
                           ("/api/ondemand/preview", {"provider": "p1", "add_all": {
                               "kind": "movies", "group": "Action", "on": False, "dest": "jellyfin"}})):
            self.assertEqual(self.request("POST", path, body)[0], 400, path)
        # changes made while it was on wait untouched, and are not applied by a Save
        rev = self.request("GET", "/api/ondemand/draft")[1]["rev"]
        self.app.ondemand_draft.write({}, "now", jellyfin={"p1": {"m:4": "add"}})
        d = self.request("GET", "/api/ondemand/draft")[1]
        self.assertEqual(d["jellyfin"], {})
        put = self.request("PUT", "/api/ondemand/draft", {"rev": d["rev"], "pending": {}, "jellyfin": {}})[1]
        status, saved, _ = self.request("POST", "/api/ondemand/save", {"rev": put["rev"]})
        self.assertEqual((status, saved["jellyfin_added"]), (200, 0), saved)
        self.assertEqual(self.vod()["jellyfin_picks"]["movies"], [])
        self.assertEqual(self.app.ondemand_draft.changes("jellyfin"), {"p1": {"m:4": "add"}})
        self.assertGreater(put["rev"], rev)

    def test_jellyfin_settings_are_kept_and_the_api_key_is_masked(self):
        cfg = self.store.get()
        self.assertEqual(cfg["jellyfin"], {"enabled": False, "url": "", "api_key": "", "token": "", "user": "",
                                           "folder": "/jellyfin", "jellyfin_folder": "/media/coax", "live_enabled": False})
        self.assertEqual(self.request("PUT", "/api/config", {"jellyfin": {"enabled": True}})[0], 400)   # url, key
        status, body, _ = self.request("PUT", "/api/config", {"jellyfin": {
            "enabled": True, "url": "http://10.0.0.9:8096/", "api_key": "abc123", "jellyfin_folder": "/media/coax/"}})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["jellyfin"]["api_key"], "********")
        self.assertEqual(self.request("GET", "/api/config")[1]["jellyfin"]["api_key"], "********")
        # the page sends the masked key back with other changes: the stored key stays
        status, body, _ = self.request("PUT", "/api/config", {"jellyfin": dict(body["jellyfin"], folder="/jf")})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.store.get()["jellyfin"], {"enabled": True, "url": "http://10.0.0.9:8096",
                                                        "api_key": "abc123", "token": "", "user": "", "folder": "/jf",
                                                        "jellyfin_folder": "/media/coax", "live_enabled": False})
        self.request("PUT", "/api/config", {"timezone": ""})   # a save without jellyfin keeps it
        self.assertEqual(self.store.get()["jellyfin"]["api_key"], "abc123")
        self.assertEqual(self.request("PUT", "/api/config", {"jellyfin": {"folder": "/"}})[0], 400)

    def test_plex_settings_are_kept_by_a_settings_save(self):
        cfg = self.store.get()
        self.assertEqual(cfg["plex"], {"enabled": False, "port": 32499, "identity_dir": "/plex-identity",
                                       "identity_url": "", "live_enabled": False, "convert": True, "convert_heavy": False,
                                       "convert_old_formats": False})
        status, body, _ = self.request("PUT", "/api/config", {"plex": {"identity_url": "http://10.0.0.9:33400/"}})
        self.assertEqual(status, 200, body)
        status, body, _ = self.request("PUT", "/api/config", {"plex": {"enabled": True}})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.store.get()["plex"], {"enabled": True, "port": 32499, "identity_dir": "/plex-identity",
                                                    "identity_url": "http://10.0.0.9:33400", "live_enabled": False, "convert": True, "convert_heavy": False,
                                       "convert_old_formats": False})
        status, body, _ = self.request("PUT", "/api/config", {"timezone": ""})   # a save without plex keeps it
        self.assertTrue(self.store.get()["plex"]["enabled"])
        self.assertEqual(self.request("PUT", "/api/config", {"plex": {"identity_url": ""}})[0], 400)   # required when on
        self.assertEqual(self.request("PUT", "/api/config", {"plex": {"port": 7780}})[0], 400)


class PlexOffTests(OnDemandApiTests.__bases__[0]):
    """PLEX not set (or 0): Plex never shows. The page learns it from the config and the frame, a save never changes
    the hidden Plex settings, and nothing can be chosen for Plex."""

    def setUp(self):
        self.saved_env = os.environ.get("PLEX")
        os.environ["PLEX"] = "0"
        super().setUp()
        self.add_provider()
        self.app.ondemand_titles = FakeCatalogs(VOD)
        self.app.vod = FakeLibrary()
        self.store.update(lambda c: c["providers"][0].__setitem__("vod", {
            "movies": ["Action"], "series": [], "plex_all": {"movies": ["Action"], "series": []},
            "plex_picks": {"movies": ["4"], "series": []}}))
        self.store.update(lambda c: c["plex"].update(enabled=True, identity_url="http://10.0.0.9:33400"))

    def tearDown(self):
        super().tearDown()
        if self.saved_env is None:
            os.environ.pop("PLEX", None)
        else:
            os.environ["PLEX"] = self.saved_env

    def test_values_that_switch_plex_on(self):
        for value, on in (("1", True), (" 1 ", True), ("0", False), ("", False), ("true", False), ("on", False)):
            os.environ["PLEX"] = value
            self.assertIs(configmod.plex_available(), on, value)
        del os.environ["PLEX"]
        self.assertFalse(configmod.plex_available())

    def test_page_hides_plex_and_saves_keep_its_settings(self):
        status, cfg, _ = self.request("GET", "/api/config")
        self.assertEqual((status, cfg["plex_available"]), (200, False))
        status, cfg, _ = self.request("PUT", "/api/config", {"plex": {"enabled": False, "identity_url": ""},
                                                             "plex_available": True, "timezone": ""})
        self.assertEqual((status, cfg["plex_available"]), (200, False), cfg)
        self.assertEqual((self.store.get()["plex"]["enabled"], self.store.get()["plex"]["identity_url"]),
                         (True, "http://10.0.0.9:33400"))   # kept for when PLEX=1
        frame = self.request("GET", "/api/ondemand")[1]
        self.assertEqual(frame["plex"], {"enabled": False, "available": False})
        status, body, _ = self.request("GET", "/api/plex/status")
        self.assertEqual((status, body["available"], body["running"]), (200, False, False))

    def test_unsaved_plex_changes_wait_while_plex_is_off(self):
        os.environ["PLEX"] = "1"
        rev = self.request("GET", "/api/ondemand/draft")[1]["rev"]
        st, body, _ = self.request("PUT", "/api/ondemand/draft", {"rev": rev, "pending": {},
                                                                  "plex": {"p1": {"m:1": "add", "m:4": "remove"}}})
        self.assertEqual(st, 200, body)
        os.environ["PLEX"] = "0"
        draft = self.request("GET", "/api/ondemand/draft")[1]
        self.assertEqual(draft["plex"], {})   # hidden from the page
        st, body, _ = self.request("POST", "/api/ondemand/save", {"rev": draft["rev"]})
        self.assertEqual((st, body["plex_added"], body["plex_removed"]), (200, 0, 0), body)
        vod = self.store.get()["providers"][0]["vod"]
        self.assertEqual(vod["plex_picks"]["movies"], ["4"])   # nothing applied
        self.assertEqual(self.app.ondemand_draft.changes("plex"), {"p1": {"m:1": "add", "m:4": "remove"}})   # kept

    def test_nothing_is_chosen_for_plex(self):
        content = self.request("GET", "/api/ondemand/titles?view=content")[1]
        self.assertEqual([i for i in content["items"] if i.get("plex_via")], [])   # Plex's choices are not shown
        for path, body in (("/api/ondemand/add-all", {"provider": "p1", "kind": "movies", "group": "Action",
                                                      "on": False, "dest": "plex"}),
                           ("/api/ondemand/preview", {"provider": "p1", "add_all": {
                               "kind": "movies", "group": "Action", "on": False, "dest": "plex"}})):
            self.assertEqual(self.request("POST", path, body)[0], 400, path)
        self.assertEqual(self.request("GET", "/api/ondemand/titles?view=catalog&keys=1&dest=plex")[0], 400)
        rev = self.request("GET", "/api/ondemand/draft")[1]["rev"]
        status, body, _ = self.request("PUT", "/api/ondemand/draft", {"rev": rev, "pending": {},
                                                                      "plex": {"p1": {"m:1": "add"}}})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.request("GET", "/api/ondemand/draft")[1]["plex"], {})   # not taken
        vod = self.store.get()["providers"][0]["vod"]
        self.assertEqual((vod["plex_all"]["movies"], vod["plex_picks"]["movies"]), (["Action"], ["4"]))   # kept


if __name__ == "__main__":
    unittest.main()
