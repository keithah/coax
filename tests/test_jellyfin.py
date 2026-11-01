"""Jellyfin on demand: the .strm files per group, the libraries made and removed through a fake Jellyfin, the scan."""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from app import jellyfin as jf
from app.providers import catalog, vod as vodcat

KEY = "secret-key"

VOD = {
    "movies": [
        {"id": "1", "name": "EN - Up (2009)", "ext": "mkv", "groups": ["Action"]},
        {"id": "2", "name": "4K: Up (2009)", "ext": "mkv", "groups": ["Action"]},       # another copy, same group
        {"id": "3", "name": "Heat (1995)", "ext": "mp4", "groups": ["Action", "Crime"]},
        {"id": "4", "name": "Amélie (2001)", "ext": "mp4", "groups": ["Comedy"]},
        {"id": "5", "name": "The Thing (1982)", "ext": "mp4", "groups": ["Comedy"]},
    ],
    "series": [{"id": "s1", "name": "Breaking Bad (2008)", "groups": ["Drama"], "modified": 10},
               {"id": "s2", "name": "Lost (2004)", "groups": ["Drama"], "modified": 20}],
}
EPISODES = {"s1": {"modified": 10, "episodes": [{"id": "e1", "season": 1, "episode": 1, "ext": "mkv"},
                                                {"id": "e2", "season": 1, "episode": 2, "ext": "mkv"},
                                                {"id": "e2b", "season": 1, "episode": 2, "ext": "mkv"}]}}


class FakeJellyfin:
    """Jellyfin's library calls, enough to follow what coax asks of it."""

    def __init__(self):
        self.libraries = [{"Name": "Movies", "Locations": ["/media/movies"], "CollectionType": "movies"}]
        self.calls = []
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body=None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"null") if length else None
                with fake.lock:
                    fake.calls.append((self.command, url.path, query, body))
                    # Jellyfin 12 reads only the Authorization header's Token (X-Emby-Token alone answers 401)
                    if 'Token="%s"' % KEY not in (self.headers.get("Authorization") or ""):
                        return self._send(401)
                    if (self.command, url.path) == ("GET", "/System/Info"):
                        return self._send(200, {"ServerName": "Den", "Version": "10.10.7"})
                    if (self.command, url.path) == ("GET", "/Library/VirtualFolders"):
                        return self._send(200, fake.libraries)
                    if (self.command, url.path) == ("POST", "/Library/VirtualFolders"):
                        fake.libraries.append({"Name": query["name"], "Locations": [query["paths"]],
                                               "CollectionType": query["collectionType"]})
                        return self._send(204)
                    if (self.command, url.path) == ("POST", "/Library/VirtualFolders/Name"):
                        for lib in fake.libraries:
                            if lib["Name"] == query["name"]:
                                lib["Name"] = query["newName"]
                        return self._send(204)
                    if (self.command, url.path) == ("DELETE", "/Library/VirtualFolders"):
                        fake.libraries = [l for l in fake.libraries if l["Name"] != query["name"]]
                        return self._send(204)
                    if (self.command, url.path) == ("POST", "/Library/VirtualFolders/Paths"):
                        for lib in fake.libraries:
                            if lib["Name"] == body["Name"]:
                                lib["Locations"].append(body["PathInfo"]["Path"])
                        return self._send(204)
                    if (self.command, url.path) == ("DELETE", "/Library/VirtualFolders/Paths"):
                        for lib in fake.libraries:
                            if lib["Name"] == query["name"]:
                                lib["Locations"].remove(query["path"])
                        return self._send(204)
                    if (self.command, url.path) == ("POST", "/Library/Refresh"):
                        return self._send(204)
                return self._send(404)

            do_GET = do_POST = do_DELETE = _handle

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def made(self):
        return [(c[2]["name"], c[2]["collectionType"], c[2]["paths"]) for c in self.calls
                if c[:2] == ("POST", "/Library/VirtualFolders")]

    def removed(self):
        return [c[2]["name"] for c in self.calls if c[:2] == ("DELETE", "/Library/VirtualFolders")]

    def scans(self):
        return sum(1 for c in self.calls if c[:2] == ("POST", "/Library/Refresh"))


class Store:
    def __init__(self, cfg):
        self.cfg = cfg

    def get(self):
        return self.cfg


class JellyfinTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = catalog.DATA_DIR
        catalog.DATA_DIR = self.tmp
        self.root = os.path.join(self.tmp, "jellyfin")
        os.makedirs(self.root)
        catalog.atomic_write_json(vodcat.cache_path("p1"), VOD)
        catalog.atomic_write_json(vodcat.cache_path("p1", "-episodes"), EPISODES)
        self.fake = FakeJellyfin()
        self.cfg = {
            "server": {"base_url": "http://coax:7780"},
            "jellyfin": {"enabled": True, "url": self.fake.url, "api_key": KEY, "folder": self.root,
                         "jellyfin_folder": "/media/coax"},
            "providers": [{"id": "p1", "name": "Prov", "type": "xtream", "enabled": True, "lines": [], "vod": {
                "movies": ["Action", "Crime", "Comedy"], "series": ["Drama"],
                "jellyfin_all": {"movies": ["Action"], "series": []},
                "jellyfin_picks": {"movies": ["4"], "series": ["s1"]}}}],
        }
        self.sync = jf.Jellyfin(Store(self.cfg), self.tmp)

    def tearDown(self):
        catalog.DATA_DIR = self.saved
        self.fake.close()
        shutil.rmtree(self.tmp)

    def files(self):
        out = {}
        for here, _dirs, names in os.walk(self.root):
            for name in names:
                full = os.path.join(here, name)
                with open(full, encoding="utf-8") as handle:
                    out[os.path.relpath(full, self.root)] = handle.read()
        return out

    def vod(self):
        return self.cfg["providers"][0]["vod"]


class WriterTests(JellyfinTestCase):
    def test_files_per_group_libraries_and_one_scan(self):
        self.sync.sync()
        self.assertEqual(self.sync.state["error"], "")
        self.assertEqual(self.files(), {
            "Prov - Action/Up (2009)/Up (2009).strm": "http://coax:7780/vod/p1/m/1.mkv\n",
            "Prov - Action/Up (2009)/Up (2009) - 4K.strm": "http://coax:7780/vod/p1/m/2.mkv\n",   # a version
            "Prov - Action/Heat (1995)/Heat (1995).strm": "http://coax:7780/vod/p1/m/3.mp4\n",
            "Prov - Comedy/Amélie (2001)/Amélie (2001).strm": "http://coax:7780/vod/p1/m/4.mp4\n",   # its pick
            "Prov - Drama/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E01.strm":
                "http://coax:7780/vod/p1/e/e1.mkv\n",
            "Prov - Drama/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E02.strm":
                "http://coax:7780/vod/p1/e/e2.mkv\n",
        })   # Crime has nothing chosen for Jellyfin (Heat is there through Action's Add all)
        self.assertEqual(sorted(self.fake.made()), [
            ("Action", "movies", "/media/coax/Prov - Action"),   # one provider: the group's own name
            ("Comedy", "movies", "/media/coax/Prov - Comedy"),
            ("Drama", "tvshows", "/media/coax/Prov - Drama")])
        options = next(c[3] for c in self.fake.calls if c[:2] == ("POST", "/Library/VirtualFolders"))["LibraryOptions"]
        self.assertFalse(options["EnableTrickplayImageExtraction"] or options["EnableChapterImageExtraction"]
                         or options["ExtractChapterImagesDuringLibraryScan"])
        self.assertEqual(self.fake.scans(), 1)
        status = self.sync.status()
        self.assertEqual((status["enabled"], status["reachable"], status["server"], status["files"]),
                         (True, True, {"name": "Den", "version": "10.10.7"}, 6))
        self.assertEqual([(l["name"], l["kind"], l["titles"]) for l in status["libraries"]],
                         [("Action", "movies", 2), ("Comedy", "movies", 1), ("Drama", "series", 1)])
        # nothing changed: nothing made again, no scan
        self.sync.sync()
        self.assertEqual((len(self.fake.made()), self.fake.scans()), (3, 1))

    def test_a_group_turned_off_loses_its_files_and_library_and_the_scan_waits_its_turn(self):
        self.sync.sync()
        stray = os.path.join(self.root, "Prov - Action", "Heat (1995)", "poster.jpg")
        with open(stray, "w") as handle:
            handle.write("x")   # not coax's: left alone
        with open(os.path.join(self.root, "notes.txt"), "w") as handle:
            handle.write("x")
        self.vod()["jellyfin_all"]["movies"] = []
        self.vod()["jellyfin_picks"]["movies"] = ["5"]   # Amélie leaves, The Thing joins Comedy
        self.sync.sync()
        self.assertEqual(sorted(f for f in self.files() if not f.startswith("Prov - Drama")), [
            "Prov - Action/Heat (1995)/poster.jpg", "Prov - Comedy/The Thing (1982)/The Thing (1982).strm",
            "notes.txt"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "Prov - Action", "Up (2009)")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "Prov - Comedy", "Amélie (2001)")))
        self.assertEqual(self.fake.removed(), ["Action"])
        self.assertEqual([l["Name"] for l in self.fake.libraries], ["Movies", "Comedy", "Drama"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "Prov - Action", "Up (2009)")))
        self.assertEqual(self.fake.scans(), 1)            # a scan a moment ago: this one waits...
        self.assertTrue(self.sync.status()["scan_due"])
        self.assertEqual(self.sync._due(), "scan")
        self.sync.state["last_refresh"] -= jf.REFRESH_EVERY
        self.sync.run_once()                              # ...for a later tick, without a full sync
        self.assertEqual((self.fake.scans(), self.sync.state["refresh_due"]), (2, False))

    def test_never_touches_the_users_libraries(self):
        self.fake.libraries.append({"Name": "Action", "Locations": ["/media/elsewhere"],
                                    "CollectionType": "movies"})
        self.fake.libraries.append({"Name": "My Drama", "Locations": ["/media/coax/Prov - Drama"],
                                    "CollectionType": "tvshows"})
        self.sync.sync()
        self.assertEqual(sorted(n for n, _k, _p in self.fake.made()), ["Action (Movies)", "Comedy"])
        # every group off: only coax's own libraries go
        self.vod().update(jellyfin_all={"movies": [], "series": []}, jellyfin_picks={"movies": [], "series": []})
        self.sync.sync()
        self.assertEqual(sorted(self.fake.removed()), ["Action (Movies)", "Comedy"])
        self.assertEqual(sorted(l["Name"] for l in self.fake.libraries), ["Action", "Movies", "My Drama"])
        self.assertEqual(self.files(), {})

    def test_a_library_pointed_elsewhere_by_the_user_is_theirs(self):
        self.sync.sync()
        lib = next(l for l in self.fake.libraries if l["Name"] == "Comedy")
        lib["Locations"].append("/media/movies")
        self.vod()["jellyfin_picks"]["movies"] = []
        self.sync.sync()
        self.assertEqual(self.fake.removed(), [])
        self.assertNotIn("Comedy", self.sync.state["libraries"])

    def test_a_paused_provider_keeps_its_folders_a_deleted_one_loses_them(self):
        self.sync.sync()
        self.cfg["providers"][0]["enabled"] = False
        self.sync.sync()
        self.assertEqual(len(self.files()), 6)
        self.assertEqual(self.fake.removed(), [])
        self.cfg["providers"] = []
        self.sync.sync()
        self.assertEqual((self.files(), sorted(self.fake.removed())),
                         ({}, ["Action", "Comedy", "Drama"]))
        self.assertEqual(os.listdir(self.root), [])

    def test_a_missing_or_empty_catalog_removes_nothing(self):
        self.sync.sync()
        os.remove(vodcat.cache_path("p1"))
        self.sync.sync()
        self.assertEqual((len(self.files()), self.fake.removed()), (6, []))
        catalog.atomic_write_json(vodcat.cache_path("p1"), {"movies": [], "series": []})
        self.sync.sync()
        self.assertEqual((len(self.files()), self.fake.removed()), (6, []))

    def test_a_group_still_on_but_empty_for_now_keeps_its_folder_and_library(self):
        self.sync.sync()
        before = len(self.files())
        # the series group's episode lists vanish (cache deleted): it has nothing to write for now
        os.remove(vodcat.cache_path("p1", "-episodes"))
        self.sync.sync()
        self.assertEqual(self.fake.removed(), [])
        self.assertEqual(len(self.files()), before)

    def test_switched_off_is_a_pause_and_problems_are_reported(self):
        self.cfg["jellyfin"]["enabled"] = False
        self.sync.sync()
        self.assertEqual((self.files(), self.fake.calls), ({}, []))
        self.assertEqual(self.sync._due(), "")
        self.cfg["jellyfin"].update(enabled=True, api_key="wrong")
        self.sync.sync()
        self.assertIn("refused the sign-in or API key", self.sync.state["error"])
        self.assertEqual(len(self.files()), 6)   # the files are written before Jellyfin is asked anything
        status = self.sync.status()
        self.assertFalse(status["reachable"])
        self.assertIn("refused the sign-in or API key", status["message"])
        self.assertEqual(self.sync._due(), "")   # failed a moment ago: not again every tick
        self.cfg["jellyfin"]["folder"] = os.path.join(self.tmp, "missing")
        self.sync.sync()
        self.assertIn("not mounted", self.sync.state["error"])
        self.cfg["server"]["base_url"] = ""
        self.sync.sync()
        self.assertIn("Base URL", self.sync.state["error"])

    def test_two_groups_with_one_name_get_their_own_folders(self):
        self.vod()["series"] = ["Drama", "Action"]
        catalog.atomic_write_json(vodcat.cache_path("p1"), dict(VOD, series=VOD["series"] + [
            {"id": "s3", "name": "24 (2001)", "groups": ["Action"], "modified": 5}]))
        catalog.atomic_write_json(vodcat.cache_path("p1", "-episodes"), dict(EPISODES, s3={
            "modified": 5, "episodes": [{"id": "e7", "season": 1, "episode": 1}]}))
        self.vod()["jellyfin_all"]["series"] = ["Action"]
        self.sync.sync()
        self.assertIn("Prov - Action (TV Shows)/24 (2001)/Season 01/24 (2001) - S01E01.strm", self.files())
        # Jellyfin keeps one library per name: the series group of the same name gets its type after it
        self.assertIn(("Action", "movies", "/media/coax/Prov - Action"), self.fake.made())
        self.assertIn(("Action (TV Shows)", "tvshows", "/media/coax/Prov - Action (TV Shows)"), self.fake.made())

    def test_remove_all_takes_only_coaxs_libraries_and_files(self):
        self.fake.libraries.append({"Name": "Mixed", "Locations": ["/media/coax/x", "/media/movies"],
                                    "CollectionType": "movies"})
        self.fake.libraries.append({"Name": "Lookalike", "Locations": ["/media/coaxial"], "CollectionType": "movies"})
        self.sync.sync()
        self.cfg["jellyfin"]["enabled"] = False
        result = self.sync.remove_all()
        self.assertEqual(result, {"libraries": ["Action", "Comedy", "Drama"], "folder_cleared": True})
        self.assertEqual(sorted(l["Name"] for l in self.fake.libraries), ["Lookalike", "Mixed", "Movies"])
        self.assertEqual((os.listdir(self.root), self.sync.state["libraries"], self.sync.state["folders"]),
                         ([], {}, {}))

    def test_remove_all_in_a_shared_folder_keeps_the_users_libraries_and_files(self):
        os.makedirs(os.path.join(self.root, "movies", "Heat (1995)"))
        own = os.path.join(self.root, "movies", "Heat (1995)", "Heat (1995).mkv")
        for path in (own, os.path.join(self.root, "notes.txt")):
            with open(path, "w") as fh:
                fh.write("x")
        self.fake.libraries.append({"Name": "My Movies", "Locations": ["/media/coax/movies"], "CollectionType": "movies"})
        self.sync.sync()
        self.cfg["jellyfin"]["enabled"] = False
        result = self.sync.remove_all()
        self.assertEqual(result, {"libraries": ["Action", "Comedy", "Drama"], "folder_cleared": True})
        self.assertIn("My Movies", [l["Name"] for l in self.fake.libraries])
        self.assertEqual(sorted(os.listdir(self.root)), ["movies", "notes.txt"])
        self.assertTrue(os.path.exists(own))

    def test_remove_all_finds_coaxs_libraries_when_its_record_is_lost(self):
        self.sync.sync()
        self.sync.state.update(libraries={}, folders={})
        self.cfg["jellyfin"]["enabled"] = False
        self.assertEqual(self.sync.remove_all()["libraries"], ["Action", "Comedy", "Drama"])
        self.assertEqual(os.listdir(self.root), [])

    def test_library_names_carry_the_provider_only_with_two_providers(self):
        self.sync.sync()
        catalog.atomic_write_json(vodcat.cache_path("p2"), VOD)
        catalog.atomic_write_json(vodcat.cache_path("p2", "-episodes"), EPISODES)
        self.cfg["providers"].append({"id": "p2", "name": "Second", "type": "xtream", "enabled": True, "lines": [],
                                      "vod": {"movies": ["Comedy"], "series": [],
                                              "jellyfin_all": {"movies": ["Comedy"], "series": []}}})
        self.sync.sync()
        names = sorted(l["Name"] for l in self.fake.libraries)
        self.assertEqual(names, ["Movies", "Prov · Action", "Prov · Comedy", "Prov · Drama", "Second · Comedy"])
        renames = [c[2] for c in self.fake.calls if c[:2] == ("POST", "/Library/VirtualFolders/Name")]
        self.assertEqual(sorted((r["name"], r["newName"]) for r in renames),
                         [("Action", "Prov · Action"), ("Comedy", "Prov · Comedy"), ("Drama", "Prov · Drama")])
        self.cfg["providers"].pop()   # back to one provider: back to the plain names
        self.sync.sync()
        self.assertEqual(sorted(l["Name"] for l in self.fake.libraries), ["Action", "Comedy", "Drama", "Movies"])

    def test_a_group_keeps_its_folder_when_a_lookalike_group_is_made_available(self):
        self.sync.sync()
        # "EN | Action" cleans to "Action" too; made available (not chosen for Jellyfin) and listed first
        self.vod()["movies"] = ["EN | Action", "Action", "Crime", "Comedy"]
        catalog.atomic_write_json(vodcat.cache_path("p1"), dict(VOD, movies=VOD["movies"] + [
            {"id": "6", "name": "Ronin (1998)", "ext": "mp4", "groups": ["Action", "EN | Action"]}]))
        self.sync.sync()
        self.assertIn("Prov - Action/Ronin (1998)/Ronin (1998).strm", self.files())
        self.assertEqual(sorted(self.sync.state["folders"]), ["Prov - Action", "Prov - Comedy", "Prov - Drama"])
        self.assertEqual(sorted(l["Name"] for l in self.fake.libraries), ["Action", "Comedy", "Drama", "Movies"])
        self.assertEqual((len(self.fake.made()), self.fake.removed()), (3, []))
        # chosen later, the lookalike gets a folder of its own; the first group keeps its name
        self.vod()["jellyfin_all"]["movies"] = ["Action", "EN | Action"]
        self.sync.sync()
        self.assertEqual(self.sync.state["folders"]["Prov - Action"]["group"], "Action")
        self.assertEqual(self.sync.state["folders"]["Prov - Action (Movies)"]["group"], "EN | Action")

    def test_a_deleted_providers_folder_is_never_handed_to_another_of_the_same_name(self):
        catalog.atomic_write_json(vodcat.cache_path("p2"), VOD)
        catalog.atomic_write_json(vodcat.cache_path("p2", "-episodes"), EPISODES)
        self.cfg["providers"].append({"id": "p2", "name": "Prov", "type": "xtream", "enabled": True, "lines": [],
                                      "vod": {"movies": ["Action"], "series": [],
                                              "jellyfin_all": {"movies": ["Action"], "series": []}}})
        self.sync.sync()
        self.assertEqual(self.sync.state["folders"]["Prov - Action (Movies)"]["provider"], "p2")
        self.cfg["providers"].pop(0)
        self.sync.sync()
        # the deleted provider's folder and library go; the other provider's stay where they were (renamed only)
        self.assertEqual(sorted(self.fake.removed()), ["Prov · Action", "Prov · Comedy", "Prov · Drama"])
        self.assertEqual([(k, v["provider"]) for k, v in self.sync.state["folders"].items()],
                         [("Prov - Action (Movies)", "p2")])
        self.assertEqual([(l["Name"], l["Locations"]) for l in self.fake.libraries if l["Name"] != "Movies"],
                         [("Action", ["/media/coax/Prov - Action (Movies)"])])
        self.assertEqual(sorted(self.files()), ["Prov - Action (Movies)/Heat (1995)/Heat (1995).strm",
                                                "Prov - Action (Movies)/Up (2009)/Up (2009) - 4K.strm",
                                                "Prov - Action (Movies)/Up (2009)/Up (2009).strm"])

    def test_libraries_follow_a_changed_folder_and_still_go_when_turned_off(self):
        self.sync.sync()
        self.cfg["jellyfin"]["jellyfin_folder"] = "/data/coax"
        self.sync.sync()
        self.assertEqual(sorted((l["Name"], tuple(l["Locations"])) for l in self.fake.libraries), [
            ("Action", ("/data/coax/Prov - Action",)), ("Comedy", ("/data/coax/Prov - Comedy",)),
            ("Drama", ("/data/coax/Prov - Drama",)), ("Movies", ("/media/movies",))])
        self.assertEqual(len(self.fake.made()), 3)   # moved, never made again
        # moved back and turned off in one save: the library at coax's own path still goes
        self.cfg["jellyfin"]["jellyfin_folder"] = "/media/coax"
        self.vod()["jellyfin_picks"]["movies"] = []
        self.sync.sync()
        self.assertEqual(self.fake.removed(), ["Comedy"])


class EpisodeTests(JellyfinTestCase):
    def setUp(self):
        super().setUp()
        self.saved_xtream = (vodcat.xtream.get_series_episodes, vodcat.EPISODE_PAUSE)
        vodcat.EPISODE_PAUSE = 0
        self.asked = []

        def answer(provider, sid):
            self.asked.append(sid)
            return [{"id": sid + "-1", "season": 2, "episode": 3, "ext": "mp4"}]
        vodcat.xtream.get_series_episodes = answer
        self.vod()["jellyfin_all"]["series"] = ["Drama"]   # Lost's episodes were never read

    def tearDown(self):
        vodcat.xtream.get_series_episodes, vodcat.EPISODE_PAUSE = self.saved_xtream
        super().tearDown()

    def test_episode_lists_wait_for_the_channels_dvr_sync_then_are_read(self):
        busy = [True]
        self.sync.busy = lambda pid: busy[0]
        self.sync.sync()
        self.assertEqual(self.asked, [])   # the Channels DVR sync is reading this provider's: never two readers
        self.assertEqual(self.sync.state["series_left"], 1)
        self.assertNotIn("Prov - Drama/Lost (2004)/Season 02/Lost (2004) - S02E03.strm", self.files())
        self.assertIn("Prov - Drama/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E01.strm", self.files())
        self.assertEqual(self.sync._due(), "")
        self.sync.state["continue_at"] = time.time() - 1
        self.assertEqual(self.sync._due(), "sync")
        busy[0] = False
        self.sync.sync()
        self.assertEqual(self.asked, ["s2"])
        self.assertIn("Prov - Drama/Lost (2004)/Season 02/Lost (2004) - S02E03.strm", self.files())
        self.assertNotIn("continue_at", self.sync.state)
        # the shared cache kept Breaking Bad's list (the Channels DVR sync's) beside Lost's
        self.assertEqual(sorted(vodcat._load_json(vodcat.cache_path("p1", "-episodes"))), ["s1", "s2"])

    def test_a_new_movie_and_series_list_starts_a_sync(self):
        self.sync.sync()
        self.assertEqual(self.sync._due(), "")
        catalog.atomic_write_json(vodcat.cache_path("p1"), dict(VOD, movies=VOD["movies"][:1]))
        self.assertEqual(self.sync._due(), "sync")
        self.sync.run_once()
        self.assertFalse(any(f.startswith("Prov - Action/Heat") for f in self.files()))


class ConfigListenerTests(unittest.TestCase):
    def test_only_jellyfin_relevant_changes_start_a_sync(self):
        sync = jf.Jellyfin(Store({}), tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, os.path.dirname(os.path.dirname(sync.state_path)), True)
        old = {"jellyfin": {"enabled": True}, "providers": [{"id": "p1", "vod": {"jellyfin_all": {}}}]}
        sync.on_config(old, dict(old, timezone="UTC"))
        self.assertFalse(sync._wanted)
        sync.on_config(old, dict(old, providers=[{"id": "p1", "vod": {"jellyfin_all": {"movies": ["A"]}}}]))
        self.assertTrue(sync._wanted)


from tests.test_server_api import ApiTestCase  # noqa: E402


class JellyfinApiTests(ApiTestCase):
    def test_status_and_sync_now(self):
        status, body, _ = self.request("GET", "/api/jellyfin/status")
        self.assertEqual((status, body["enabled"], body["reachable"]), (200, False, False))
        self.assertEqual(self.request("POST", "/api/jellyfin/sync")[0], 503)

        class Sync:
            asked = 0

            def request(self):
                Sync.asked += 1

            def status(self):
                return {"enabled": True, "reachable": True}
        self.app.jellyfin = Sync()
        self.assertEqual(self.request("POST", "/api/jellyfin/sync")[0], 400)   # switched off in Settings
        self.store.update(lambda c: c["jellyfin"].update(enabled=True, url="http://jf:8096", api_key="k"))
        status, body, _ = self.request("POST", "/api/jellyfin/sync")
        self.assertEqual((status, body, Sync.asked), (200, {"requested": True}, 1))
        self.assertEqual(self.request("GET", "/api/jellyfin/status")[1], {"enabled": True, "reachable": True})

    def test_remove_only_while_switched_off(self):
        self.app.jellyfin = None
        self.assertEqual(self.request("POST", "/api/jellyfin/remove")[0], 503)

        class Sync:
            removed = 0

            def remove_all(self):
                Sync.removed += 1
                return {"libraries": ["Action"], "folder_cleared": True}
        self.app.jellyfin = Sync()
        self.store.update(lambda c: c["jellyfin"].update(enabled=True, url="http://jf:8096", api_key="k"))
        self.assertEqual((self.request("POST", "/api/jellyfin/remove")[0], Sync.removed), (400, 0))
        self.store.update(lambda c: c["jellyfin"].update(enabled=False))
        status, body, _ = self.request("POST", "/api/jellyfin/remove")
        self.assertEqual((status, body, Sync.removed), (200, {"libraries": ["Action"], "folder_cleared": True}, 1))


if __name__ == "__main__":
    unittest.main()
