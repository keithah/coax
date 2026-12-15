"""Jellyfin on demand: the .strm files in Movies and TV Shows, the libraries made and removed through a fake Jellyfin,
the scan."""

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
        {"id": "2", "name": "4K: Up (2009)", "ext": "mkv", "groups": ["Action"]},       # another copy: a version
        {"id": "6", "name": "4KDV: Up (2009)", "ext": "mkv", "groups": ["Action"]},     # and another
        {"id": "7", "name": "FR - Up (2009)", "ext": "mkv", "groups": ["Action"]},      # another language: a title
        {"id": "3", "name": "EN - Heat (1995)", "ext": "mp4", "groups": ["Action", "Crime"]},
        {"id": "4", "name": "EN - Amélie (2001)", "ext": "mp4", "groups": ["Comedy"]},
        {"id": "5", "name": "EN - The Thing (1982)", "ext": "mp4", "groups": ["Comedy"]},
    ],
    "series": [{"id": "s1", "name": "Breaking Bad (2008)", "groups": ["Drama"], "modified": 10},
               {"id": "s2", "name": "Lost (2004)", "groups": ["Drama"], "modified": 20}],
}
EPISODES = {"s1": {"modified": 10, "episodes": [{"id": "e1", "season": 1, "episode": 1, "ext": "mkv"},
                                                {"id": "e2", "season": 1, "episode": 2, "ext": "mkv"},
                                                {"id": "e2b", "season": 1, "episode": 2, "ext": "mkv"}]}}
FILES = {
    "Movies/Up (2009)/Up (2009).strm": "http://coax:7780/vod/p1/m/1.mkv\n",
    "Movies/Up (2009) [4K]/Up (2009) [4K].strm": "http://coax:7780/vod/p1/m/2.mkv\n",
    "Movies/Up (2009) [4K Dolby Vision]/Up (2009) [4K Dolby Vision].strm": "http://coax:7780/vod/p1/m/6.mkv\n",
    "Movies/Up (2009) - FR/Up (2009) - FR.strm": "http://coax:7780/vod/p1/m/7.mkv\n",
    "Movies/Heat (1995)/Heat (1995).strm": "http://coax:7780/vod/p1/m/3.mp4\n",
    "Movies/Amélie (2001)/Amélie (2001).strm": "http://coax:7780/vod/p1/m/4.mp4\n",   # its pick
    "TV Shows/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E01.strm": "http://coax:7780/vod/p1/e/e1.mkv\n",
    "TV Shows/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E02.strm": "http://coax:7780/vod/p1/e/e2.mkv\n",
}
# The user's own "Movies" library (FakeJellyfin) holds the name: coax's movie library is "Movies (coax)".
LIBRARIES = [("Movies (coax)", "movies", "/media/coax/Movies"), ("TV Shows", "tvshows", "/media/coax/TV Shows")]


class FakeJellyfin:
    """Jellyfin's library calls, enough to follow what coax asks of it."""

    def __init__(self):
        self.libraries = [{"Name": "Movies", "Locations": ["/media/movies"], "CollectionType": "movies"}]
        self.tuners = []          # livetv TunerHosts (dicts as Jellyfin stores them)
        self.providers = []       # livetv ListingProviders
        self.programmes = False   # GET /LiveTv/Channels answers with programmes?
        self.xml_ready = True     # False: listing-provider POSTs answer 400 (guide not ready yet)
        self.tuner_fail_once = False  # append the tuner, then answer 500 once (lost-answer hazard)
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
                    if (self.command, url.path) == ("GET", "/System/Configuration/livetv"):
                        return self._send(200, {"TunerHosts": fake.tuners, "ListingProviders": fake.providers})
                    if (self.command, url.path) == ("POST", "/LiveTv/TunerHosts"):
                        if body.get("Id"):
                            fake.tuners = [body if t.get("Id") == body["Id"] else t for t in fake.tuners]
                            return self._send(200, body)
                        fake.next_tuner = getattr(fake, "next_tuner", 0) + 1
                        new = dict(body, Id="tuner-%d" % fake.next_tuner)   # monotonic: a recreated tuner gets a new Id
                        fake.tuners.append(new)
                        if fake.tuner_fail_once:
                            fake.tuner_fail_once = False
                            return self._send(500, {"error": "boom"})
                        return self._send(204)   # Jellyfin creation answers no body: coax must read the Id back
                    if (self.command, url.path) == ("POST", "/LiveTv/ListingProviders"):
                        if not fake.xml_ready:
                            return self._send(400, {"error": "guide not ready"})
                        if body.get("Id"):
                            fake.providers = [body if p.get("Id") == body["Id"] else p for p in fake.providers]
                            return self._send(200, body)
                        fake.next_guide = getattr(fake, "next_guide", 0) + 1
                        new = dict(body, Id="guide-%d" % fake.next_guide)   # monotonic: a recreated guide gets a new Id
                        fake.providers.append(new)
                        return self._send(204)
                    # Jellyfin/Emby delete live-TV records with DELETE <collection>?id=<Id>:
                    # the Id-suffixed path form 404s (and must not be accepted by the fake).
                    if (self.command, url.path) == ("DELETE", "/LiveTv/TunerHosts"):
                        tid = query.get("id")
                        if tid not in [t.get("Id") for t in fake.tuners]:
                            return self._send(404)
                        fake.tuners = [t for t in fake.tuners if t.get("Id") != tid]
                        return self._send(204)
                    if (self.command, url.path) == ("DELETE", "/LiveTv/ListingProviders"):
                        gid = query.get("id")
                        if gid not in [p.get("Id") for p in fake.providers]:
                            return self._send(404)
                        fake.providers = [p for p in fake.providers if p.get("Id") != gid]
                        return self._send(204)
                    if (self.command, url.path) == ("GET", "/LiveTv/Channels"):
                        return self._send(200, [{"Id": "c1", "Name": "One"}] if fake.programmes else [])
                    if (self.command, url.path) == ("GET", "/LiveTv/GuideInfo"):
                        return self._send(200, {"StartDate": "2026-12-14T00:00:00Z",
                                                 "EndDate": "2026-12-17T00:00:00Z"} if fake.programmes else {})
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

    def update(self, mutate):
        mutate(self.cfg)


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

    def add_second_provider(self, vod=None, pid="p2", name="Second"):
        catalog.atomic_write_json(vodcat.cache_path(pid), VOD)
        catalog.atomic_write_json(vodcat.cache_path(pid, "-episodes"), EPISODES)
        self.cfg["providers"].append({"id": pid, "name": name, "type": "xtream", "enabled": True, "lines": [],
                                      "vod": vod or {"movies": ["Comedy"], "series": [],
                                                     "jellyfin_all": {"movies": ["Comedy"], "series": []}}})


class WriterTests(JellyfinTestCase):
    def test_two_libraries_versions_and_one_scan(self):
        self.sync.sync()
        self.assertEqual(self.sync.state["error"], "")
        # Crime has nothing chosen for Jellyfin (Heat is there once, through Action's Add all)
        self.assertEqual(self.files(), FILES)
        self.assertEqual(sorted(self.fake.made()), LIBRARIES)
        options = next(c[3] for c in self.fake.calls if c[:2] == ("POST", "/Library/VirtualFolders"))["LibraryOptions"]
        self.assertFalse(options["EnableTrickplayImageExtraction"] or options["EnableChapterImageExtraction"]
                         or options["ExtractChapterImagesDuringLibraryScan"])
        self.assertEqual(self.fake.scans(), 1)
        status = self.sync.status()
        self.assertEqual((status["enabled"], status["reachable"], status["server"], status["files"]),
                         (True, True, {"name": "Den", "version": "10.10.7"}, 8))
        self.assertEqual([(l["name"], l["kind"], l["titles"]) for l in status["libraries"]],
                         [("Movies (coax)", "movies", 6), ("TV Shows", "series", 1)])
        # nothing changed: nothing made again, no scan
        self.sync.sync()
        self.assertEqual((len(self.fake.made()), self.fake.scans()), (2, 1))

    def test_a_group_turned_off_loses_its_files_and_the_scan_waits_its_turn(self):
        self.sync.sync()
        stray = os.path.join(self.root, "Movies", "Heat (1995)", "poster.jpg")
        with open(stray, "w") as handle:
            handle.write("x")   # not coax's: left alone
        with open(os.path.join(self.root, "notes.txt"), "w") as handle:
            handle.write("x")
        self.vod()["jellyfin_all"]["movies"] = []
        self.vod()["jellyfin_picks"]["movies"] = ["5"]   # Amélie leaves, The Thing joins
        self.sync.sync()
        self.assertEqual(sorted(f for f in self.files() if not f.startswith("TV Shows")), [
            "Movies/Heat (1995)/poster.jpg", "Movies/The Thing (1982)/The Thing (1982).strm", "notes.txt"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "Movies", "Up (2009)")))
        self.assertEqual(self.fake.removed(), [])   # the library stays
        self.assertEqual(self.fake.scans(), 1)            # a scan a moment ago: this one waits...
        self.assertTrue(self.sync.status()["scan_due"])
        self.assertEqual(self.sync._due(), "scan")
        self.sync.state["last_refresh"] -= jf.REFRESH_EVERY
        self.sync.run_once()                              # ...for a later tick, without a full sync
        self.assertEqual((self.fake.scans(), self.sync.state["refresh_due"]), (2, False))

    def test_never_touches_the_users_libraries(self):
        self.fake.libraries.append({"Name": "TV Shows", "Locations": ["/media/elsewhere"], "CollectionType": "tvshows"})
        self.fake.libraries.append({"Name": "My Movies", "Locations": ["/media/coax/Movies"],
                                    "CollectionType": "movies"})
        self.sync.sync()
        self.assertEqual(self.fake.made(), [("TV Shows (coax)", "tvshows", "/media/coax/TV Shows")])
        # nothing chosen any more: only coax's own library goes
        self.vod().update(jellyfin_all={"movies": [], "series": []}, jellyfin_picks={"movies": [], "series": []})
        self.sync.sync()
        self.assertEqual(self.fake.removed(), ["TV Shows (coax)"])
        self.assertEqual(sorted(l["Name"] for l in self.fake.libraries), ["Movies", "My Movies", "TV Shows"])
        self.assertEqual(self.files(), {})

    def test_a_library_pointed_elsewhere_by_the_user_is_theirs(self):
        self.sync.sync()
        lib = next(l for l in self.fake.libraries if l["Name"] == "Movies (coax)")
        lib["Locations"].append("/media/movies")
        self.vod().update(jellyfin_all={"movies": [], "series": []}, jellyfin_picks={"movies": [], "series": ["s1"]})
        self.sync.sync()
        self.assertEqual(self.fake.removed(), [])
        self.assertNotIn("Movies (coax)", self.sync.state["libraries"])

    def test_a_paused_provider_keeps_its_files_a_deleted_one_loses_them(self):
        self.sync.sync()
        self.cfg["providers"][0]["enabled"] = False
        self.sync.sync()
        self.assertEqual(len(self.files()), 8)
        self.assertEqual(self.fake.removed(), [])
        self.cfg["providers"] = []
        self.sync.sync()
        self.assertEqual((self.files(), sorted(self.fake.removed())), ({}, ["Movies (coax)", "TV Shows"]))
        self.assertEqual(os.listdir(self.root), [])

    def test_a_missing_or_empty_catalog_removes_nothing(self):
        self.sync.sync()
        os.remove(vodcat.cache_path("p1"))
        self.sync.sync()
        self.assertEqual((len(self.files()), self.fake.removed()), (8, []))
        catalog.atomic_write_json(vodcat.cache_path("p1"), {"movies": [], "series": []})
        self.sync.sync()
        self.assertEqual((len(self.files()), self.fake.removed()), (8, []))

    def test_still_chosen_but_empty_for_now_keeps_its_folder_and_library(self):
        self.sync.sync()
        before = len(self.files())
        # the shows' episode lists vanish (cache deleted): TV Shows has nothing to write for now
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
        self.assertEqual(len(self.files()), 8)   # the files are written before Jellyfin is asked anything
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

    def test_a_title_in_two_chosen_groups_is_there_once(self):
        self.vod()["jellyfin_all"]["movies"] = ["Action", "Crime"]
        self.sync.sync()
        self.assertEqual([f for f in self.files() if "Heat" in f], ["Movies/Heat (1995)/Heat (1995).strm"])

    def test_the_old_group_folders_and_libraries_go_and_only_those(self):
        # what coax made before: a folder and a library per group, recorded in its state
        old = os.path.join(self.root, "Prov - Action", "Up (2009)")
        os.makedirs(old)
        with open(os.path.join(old, "Up (2009).strm"), "w") as handle:
            handle.write("http://coax:7780/vod/p1/m/1.mkv\n")
        with open(os.path.join(old, "poster.jpg"), "w") as handle:
            handle.write("x")   # not coax's: stays
        self.sync.state["folders"]["Prov - Action"] = {"provider": "p1", "kind": "movies", "group": "Action"}
        self.sync.state["libraries"]["Action"] = {"folder": "Prov - Action", "path": "/media/coax/Prov - Action",
                                                  "kind": "movies", "provider": "p1", "group": "Action"}
        self.fake.libraries.append({"Name": "Action", "Locations": ["/media/coax/Prov - Action"],
                                    "CollectionType": "movies"})
        self.fake.libraries.append({"Name": "Kids", "Locations": ["/media/coax/Prov - Kids"],
                                    "CollectionType": "movies"})   # never coax's record: the user's
        self.sync.sync()
        self.assertEqual(self.fake.removed(), ["Action"])
        self.assertEqual(sorted(l["Name"] for l in self.fake.libraries),
                         ["Kids", "Movies", "Movies (coax)", "TV Shows"])
        self.assertEqual({f: c for f, c in self.files().items() if f.endswith(".strm")}, FILES)
        self.assertTrue(os.path.exists(os.path.join(old, "poster.jpg")))
        self.assertEqual(sorted(self.sync.state["folders"]), ["Movies", "TV Shows"])

    def test_an_old_group_folder_of_a_paused_provider_stays_until_it_is_back(self):
        self.sync.state["folders"]["Prov - Action"] = {"provider": "p1", "kind": "movies", "group": "Action"}
        os.makedirs(os.path.join(self.root, "Prov - Action", "Up (2009)"))
        with open(os.path.join(self.root, "Prov - Action", "Up (2009)", "Up (2009).strm"), "w") as handle:
            handle.write("http://coax:7780/vod/p1/m/1.mkv\n")
        self.cfg["providers"][0]["enabled"] = False
        self.sync.sync()
        self.assertIn("Prov - Action", self.sync.state["folders"])
        self.cfg["providers"][0]["enabled"] = True
        self.sync.sync()
        self.assertNotIn("Prov - Action", self.sync.state["folders"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "Prov - Action")))

    def test_an_old_group_library_named_tv_shows_hands_its_name_over(self):
        # a group called "TV Shows" had a library of that name; while its provider is off it stays, and coax's new
        # one waits under another name, renamed once the old one is gone
        self.add_second_provider()
        self.sync.state["folders"]["Second - TV Shows"] = {"provider": "p2", "kind": "series", "group": "TV Shows"}
        self.sync.state["libraries"]["TV Shows"] = {"folder": "Second - TV Shows", "kind": "series",
                                                    "path": "/media/coax/Second - TV Shows", "provider": "p2",
                                                    "group": "TV Shows"}
        self.fake.libraries.append({"Name": "TV Shows", "Locations": ["/media/coax/Second - TV Shows"],
                                    "CollectionType": "tvshows"})
        self.cfg["providers"][1]["enabled"] = False
        self.sync.sync()
        names = {l["Name"]: l["Locations"] for l in self.fake.libraries}
        self.assertEqual((names["TV Shows"], names["TV Shows (coax)"]),
                         (["/media/coax/Second - TV Shows"], ["/media/coax/TV Shows"]))
        self.cfg["providers"][1]["enabled"] = True
        self.sync.sync()
        self.assertEqual(self.fake.removed(), ["TV Shows"])
        names = {l["Name"]: l["Locations"] for l in self.fake.libraries}
        self.assertEqual(names.get("TV Shows"), ["/media/coax/TV Shows"])
        self.assertNotIn("TV Shows (coax)", names)
        self.assertEqual(sorted(self.sync.state["libraries"]), ["Movies (coax)", "TV Shows"])

    def test_remove_all_takes_only_coaxs_libraries_and_files(self):
        self.fake.libraries.append({"Name": "Mixed", "Locations": ["/media/coax/x", "/media/movies"],
                                    "CollectionType": "movies"})
        self.fake.libraries.append({"Name": "Lookalike", "Locations": ["/media/coaxial"], "CollectionType": "movies"})
        self.sync.sync()
        self.cfg["jellyfin"]["enabled"] = False
        result = self.sync.remove_all()
        self.assertEqual(result, {"libraries": ["Movies (coax)", "TV Shows"], "folder_cleared": True})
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
        # the user's "movies" folder is theirs, whatever the file system's case: coax writes beside it
        self.assertIn(("Movies (coax)", "movies", "/media/coax/Movies (coax)"), self.fake.made())
        self.cfg["jellyfin"]["enabled"] = False
        result = self.sync.remove_all()
        self.assertEqual(result, {"libraries": ["Movies (coax)", "TV Shows"], "folder_cleared": True})
        self.assertIn("My Movies", [l["Name"] for l in self.fake.libraries])
        self.assertEqual(sorted(os.listdir(self.root)), ["movies", "notes.txt"])
        self.assertTrue(os.path.exists(own))

    def test_remove_all_finds_coaxs_libraries_when_its_record_is_lost(self):
        self.sync.sync()
        self.sync.state.update(libraries={}, folders={})
        self.cfg["jellyfin"]["enabled"] = False
        self.assertEqual(self.sync.remove_all()["libraries"], ["Movies (coax)", "TV Shows"])
        self.assertEqual(os.listdir(self.root), [])

    def users_strm(self, *where):
        full = os.path.join(self.root, *where)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as handle:
            handle.write("http://my-nas/clips/home-video.mp4\n")
        return full

    def test_remove_all_keeps_a_users_strm_folder_and_its_library(self):
        own = self.users_strm("Home Videos", "Trip.strm")
        self.fake.libraries.append({"Name": "Home", "Locations": ["/media/coax/Home Videos"],
                                    "CollectionType": "homevideos"})
        self.sync.sync()
        self.cfg["jellyfin"]["enabled"] = False
        self.assertEqual(self.sync.remove_all(), {"libraries": ["Movies (coax)", "TV Shows"], "folder_cleared": True})
        self.assertIn("Home", [l["Name"] for l in self.fake.libraries])
        self.assertTrue(os.path.exists(own))
        self.assertFalse(os.path.exists(os.path.join(self.root, "TV Shows")))

    def test_remove_all_keeps_a_users_strm_beside_coaxs_files(self):
        self.sync.sync()
        beside = self.users_strm("Movies", "Trip", "Trip.strm")
        self.cfg["jellyfin"]["enabled"] = False
        self.assertTrue(self.sync.remove_all()["folder_cleared"])
        self.assertTrue(os.path.exists(beside))
        self.assertFalse(os.path.exists(os.path.join(self.root, "Movies", "Heat (1995)")))

    def test_remove_all_keeps_the_users_library_on_coaxs_folder_and_on_a_folder_of_their_own(self):
        self.fake.libraries.append({"Name": "My Movies", "Locations": ["/media/coax/Movies"], "CollectionType": "movies"})
        self.sync.sync()
        # the user's own folder, added to a library coax recorded: that library is not only coax's any more
        lib = next(l for l in self.fake.libraries if l["Name"] == "TV Shows")
        lib["Locations"].append("/media/coax/Their Shows")
        self.cfg["jellyfin"]["enabled"] = False
        self.assertEqual(self.sync.remove_all()["libraries"], [])
        self.assertEqual(sorted(l["Name"] for l in self.fake.libraries), ["Movies", "My Movies", "TV Shows"])

    def test_remove_all_with_a_lost_record_goes_by_what_the_files_hold_and_coaxs_names(self):
        self.sync.sync()
        own = self.users_strm("Home Videos", "Trip.strm")
        self.fake.libraries.append({"Name": "Home", "Locations": ["/media/coax/Home Videos"],
                                    "CollectionType": "homevideos"})
        self.fake.libraries.append({"Name": "My Shows", "Locations": ["/media/coax/TV Shows"],
                                    "CollectionType": "tvshows"})
        self.sync.state.update(libraries={}, folders={})
        self.cfg["jellyfin"]["enabled"] = False
        self.assertEqual(self.sync.remove_all(), {"libraries": ["Movies (coax)", "TV Shows"], "folder_cleared": True})
        self.assertEqual(sorted(l["Name"] for l in self.fake.libraries), ["Home", "Movies", "My Shows"])
        self.assertTrue(os.path.exists(own))
        self.assertEqual(os.listdir(self.root), ["Home Videos"])

    def test_a_paused_providers_file_is_never_overwritten_by_another(self):
        self.add_second_provider()
        self.vod()["jellyfin_all"]["movies"] = []
        self.vod()["jellyfin_picks"] = {"movies": [], "series": ["s1"]}
        self.sync.sync()
        thing = "Movies/The Thing (1982)/The Thing (1982).strm"
        self.assertEqual(self.files()[thing], "http://coax:7780/vod/p2/m/5.mp4\n")
        self.cfg["providers"][1]["enabled"] = False
        self.vod()["jellyfin_picks"]["movies"] = ["5"]   # the first provider now wants the same title
        self.sync.sync()
        self.assertEqual(self.files()[thing], "http://coax:7780/vod/p2/m/5.mp4\n")
        self.assertEqual(self.files()["Movies/The Thing (1982)/The Thing (1982) - p1.strm"],
                         "http://coax:7780/vod/p1/m/5.mp4\n")
        # back on: the first provider leads again, and both copies are there once
        self.cfg["providers"][1]["enabled"] = True
        self.sync.sync()
        self.assertEqual({f: c for f, c in self.files().items() if "The Thing" in f}, {
            thing: "http://coax:7780/vod/p1/m/5.mp4\n",
            "Movies/The Thing (1982)/The Thing (1982) - p2.strm": "http://coax:7780/vod/p2/m/5.mp4\n"})

    def test_an_unread_providers_show_is_never_overwritten_by_another(self):
        self.vod().update(jellyfin_all={"movies": [], "series": []}, jellyfin_picks={"movies": ["4"], "series": []})
        self.add_second_provider({"movies": [], "series": ["Drama"], "jellyfin_all": {"movies": [], "series": ["Drama"]}})
        self.sync.sync()
        episode = "TV Shows/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E01.strm"
        self.assertEqual(self.files()[episode], "http://coax:7780/vod/p2/e/e1.mkv\n")
        os.remove(vodcat.cache_path("p2"))   # unread now
        self.vod()["jellyfin_picks"]["series"] = ["s1"]
        self.sync.sync()
        self.assertEqual(self.files()[episode], "http://coax:7780/vod/p2/e/e1.mkv\n")

    def test_one_empty_list_protects_only_that_kind(self):
        self.sync.sync()
        catalog.atomic_write_json(vodcat.cache_path("p1"), dict(VOD, series=[]))
        self.sync.sync()
        self.assertEqual(self.fake.removed(), [])
        self.assertEqual(self.files(), FILES)
        # the empty list holds even with another provider publishing the same kind
        self.add_second_provider({"movies": [], "series": ["Drama"],
                                  "jellyfin_picks": {"movies": [], "series": ["s2"]}})
        catalog.atomic_write_json(vodcat.cache_path("p2", "-episodes"),
                                  {"s2": {"modified": 20, "episodes": [{"id": "e9", "season": 1, "episode": 1}]}})
        self.sync.sync()
        self.assertEqual({f: c for f, c in self.files().items() if f in FILES}, FILES)
        self.assertIn("TV Shows/Lost (2004)/Season 01/Lost (2004) - S01E01.strm", self.files())
        # the movie list is read: its titles still follow it
        self.vod()["jellyfin_all"]["movies"] = []
        self.sync.sync()
        self.assertNotIn("Movies/Heat (1995)/Heat (1995).strm", self.files())
        self.assertIn("TV Shows/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E01.strm", self.files())

    def test_an_empty_list_keeps_a_group_folder_of_that_kind(self):
        self.sync.state["folders"]["Prov - Drama"] = {"provider": "p1", "kind": "series", "group": "Drama"}
        old = self.users_strm("Prov - Drama", "Lost", "Lost.strm")
        catalog.atomic_write_json(vodcat.cache_path("p1"), dict(VOD, series=[]))
        self.sync.sync()
        self.assertIn("Prov - Drama", self.sync.state["folders"])
        self.assertTrue(os.path.exists(old))

    def test_an_empty_or_root_server_folder_is_refused(self):
        self.sync.sync()
        self.fake.libraries.append({"Name": "Elsewhere", "Locations": ["/mnt/elsewhere"], "CollectionType": "movies"})
        self.sync.state["libraries"]["Elsewhere"] = {"folder": "gone", "path": "/old", "kind": "movies"}
        before = self.files()
        for value in ("", "/", "//", "  ", None):
            self.cfg["jellyfin"]["jellyfin_folder"] = value
            self.sync.sync()
            self.assertIn("not empty or /", self.sync.state["error"])
            self.assertFalse(self.sync.check_folder()["ok"])
            with self.assertRaises(jf.JellyfinError):
                self.sync.remove_all()
        self.assertEqual((self.fake.removed(), self.files()), ([], before))
        self.assertFalse([c for c in self.fake.calls if c[1] == "/Environment/DirectoryContents"])

    def test_two_providers_share_the_two_libraries(self):
        self.sync.sync()
        self.add_second_provider()
        self.sync.sync()
        self.assertEqual(sorted(l["Name"] for l in self.fake.libraries), ["Movies", "Movies (coax)", "TV Shows"])
        self.assertEqual(len(self.fake.made()), 2)
        # the second provider's copy of a title already there is one more version of it
        self.assertEqual(self.files()["Movies/Amélie (2001)/Amélie (2001) - p2.strm"],
                         "http://coax:7780/vod/p2/m/4.mp4\n")
        self.assertIn("Movies/The Thing (1982)/The Thing (1982).strm", self.files())
        self.assertEqual(self.sync.status()["libraries"][0]["titles"], 7)   # Up, Up [4K], Up [4K Dolby Vision], ...

    def test_a_paused_providers_files_stay_in_the_shared_folder_a_deleted_ones_go(self):
        self.add_second_provider()
        self.sync.sync()
        thing = "Movies/The Thing (1982)/The Thing (1982).strm"
        self.cfg["providers"][1]["enabled"] = False
        self.vod()["jellyfin_all"]["movies"] = []   # the first provider's change...
        self.sync.sync()
        self.assertIn(thing, self.files())          # ...never takes the paused provider's files
        self.assertNotIn("Movies/Heat (1995)/Heat (1995).strm", self.files())
        self.cfg["providers"].pop()
        self.sync.sync()
        self.assertNotIn(thing, self.files())
        self.assertEqual(self.fake.removed(), [])

    def test_libraries_follow_a_changed_folder_and_still_go_when_turned_off(self):
        self.sync.sync()
        self.cfg["jellyfin"]["jellyfin_folder"] = "/data/coax"
        self.sync.sync()
        self.assertEqual(sorted((l["Name"], tuple(l["Locations"])) for l in self.fake.libraries), [
            ("Movies", ("/media/movies",)), ("Movies (coax)", ("/data/coax/Movies",)),
            ("TV Shows", ("/data/coax/TV Shows",))])
        self.assertEqual(len(self.fake.made()), 2)   # moved, never made again
        # moved back and turned off in one save: the library at coax's own path still goes
        self.cfg["jellyfin"]["jellyfin_folder"] = "/media/coax"
        self.vod().update(jellyfin_all={"movies": [], "series": []}, jellyfin_picks={"movies": [], "series": ["s1"]})
        self.sync.sync()
        self.assertEqual(self.fake.removed(), ["Movies (coax)"])


class PlanTests(unittest.TestCase):
    PROVIDER = {"id": "p1", "vod": {"movies": ["Movies"], "series": ["Shows"],
                                    "jellyfin_all": {"movies": ["Movies"], "series": ["Shows"]}}}

    def test_a_show_is_its_best_tier_and_other_languages_are_titles_of_their_own(self):
        vod = {"movies": [], "series": [
            {"id": "a", "name": "4K: Dark (2017)", "groups": ["Shows"]},
            {"id": "b", "name": "EN - Dark (2017)", "groups": ["Shows"]},
            {"id": "c", "name": "DE - Dark (2017)", "groups": ["Shows"]},
            {"id": "d", "name": "4KDV: Lupin (2021)", "groups": ["Shows"]},
            {"id": "e", "name": "EN - Lupin (2021)", "groups": ["Shows"]},
            {"id": "g", "name": "EN - Ozark (2017)", "groups": ["Shows"]},
        ]}   # most copies carry EN: it is the main language, and copies with no tag are in it
        episodes = {sid: [{"id": sid + "1", "season": 1, "episode": 1}] for sid in "abcdg"}   # e not read yet
        out = jf.plan(self.PROVIDER, vod, episodes, "http://coax")["series"]
        self.assertEqual(sorted(out["files"]), [
            "Dark (2017) - DE/Season 01/Dark (2017) - DE - S01E01.strm",
            "Dark (2017) [4K]/Season 01/Dark (2017) [4K] - S01E01.strm",   # a 4K copy is a show of its own
            "Dark (2017)/Season 01/Dark (2017) - S01E01.strm",
            "Lupin (2021) [4K Dolby Vision]/Season 01/Lupin (2021) [4K Dolby Vision] - S01E01.strm",
            "Ozark (2017)/Season 01/Ozark (2017) - S01E01.strm"])
        self.assertIn("/e/b1.mp4", out["files"]["Dark (2017)/Season 01/Dark (2017) - S01E01.strm"])   # the HD copy
        self.assertEqual((out["titles"], out["waiting"]), (5, 1))   # the HD Lupin waits for its episodes

    def test_untagged_copies_are_the_main_language(self):
        vod = {"movies": [{"id": "1", "name": "Heat (1995)", "groups": ["Movies"]},
                          {"id": "2", "name": "4K: Heat (1995)", "groups": ["Movies"]},
                          {"id": "3", "name": "EN - Heat (1995)", "groups": ["Movies"]}], "series": []}
        out = jf.plan(self.PROVIDER, vod, {}, "http://coax")["movies"]
        self.assertEqual(sorted(out["files"]), ["Heat (1995) - EN/Heat (1995) - EN.strm",
                                                "Heat (1995) [4K]/Heat (1995) [4K].strm",
                                                "Heat (1995)/Heat (1995).strm"])

    def test_a_language_tag_in_front_moves_after_the_name(self):
        vod = {"movies": [{"id": "1", "name": "Heat (1995)", "groups": ["Movies"]},
                          {"id": "2", "name": "Up (2009)", "groups": ["Movies"]},
                          {"id": "3", "name": "FR: Heat (1995)", "groups": ["Movies"]},
                          {"id": "4", "name": "Up - The Short", "groups": ["Movies"]}], "series": []}
        out = jf.plan(self.PROVIDER, vod, {}, "http://coax")["movies"]
        self.assertEqual(sorted(out["files"]), [
            "Heat (1995) - FR/Heat (1995) - FR.strm",
            "Heat (1995)/Heat (1995).strm",
            "Up (2009)/Up (2009).strm",
            "Up - The Short/Up - The Short.strm"])   # "Up" is a word of the title, not a language

    def test_the_main_language_comes_from_the_whole_list_not_the_picks(self):
        provider = {"id": "p1", "vod": {"movies": ["Movies", "FR | Movies"], "series": [],
                                        "jellyfin_picks": {"movies": ["3"], "series": []}}}
        vod = {"movies": [{"id": "1", "name": "Heat (1995)", "groups": ["Movies"]},
                          {"id": "2", "name": "Up (2009)", "groups": ["Movies"]},
                          {"id": "3", "name": "Amelie (2001)", "groups": ["FR | Movies"]}], "series": []}
        out = jf.plan(provider, vod, {}, "http://coax")["movies"]
        self.assertEqual(sorted(out["files"]), ["Amelie (2001) - FR/Amelie (2001) - FR.strm"])

    def test_merge_keeps_the_first_providers_show_of_a_name(self):
        one = {"series": {"files": {"Dark/Season 01/Dark - S01E01.strm": "x/vod/p1/e/1.mp4\n"}, "titles": 1,
                          "waiting": 0}}
        two = {"series": {"files": {"Dark/Season 01/Dark - S01E01.strm": "x/vod/p2/e/9.mp4\n"}, "titles": 1,
                          "waiting": 1}}
        out = jf.merge({"p1": one, "p2": two})["series"]
        self.assertEqual((out["files"], out["titles"], out["waiting"]),
                         ({"Dark/Season 01/Dark - S01E01.strm": "x/vod/p1/e/1.mp4\n"}, 1, 1))


class MergeNameTests(unittest.TestCase):
    @staticmethod
    def movies(files):
        return {"movies": {"files": files, "titles": 1, "waiting": 0}}

    def test_a_copys_number_and_a_provider_id_never_land_on_one_file(self):
        one = self.movies({"Up/Up.strm": "x/vod/p1/m/1.mp4\n", "Up/Up - 2.strm": "x/vod/p1/m/2.mp4\n"})
        two = self.movies({"Up/Up.strm": "x/vod/2/m/9.mp4\n"})
        self.assertEqual(jf.merge({"p1": one, "2": two})["movies"]["files"], {
            "Up/Up.strm": "x/vod/p1/m/1.mp4\n", "Up/Up - 2.strm": "x/vod/p1/m/2.mp4\n",
            "Up/Up - 2 2.strm": "x/vod/2/m/9.mp4\n"})

    def test_names_differing_only_by_case_are_one_file(self):
        one = self.movies({"Up/Up.strm": "x/vod/p1/m/1.mp4\n", "Up/Up - P2.strm": "x/vod/p1/m/2.mp4\n"})
        two = self.movies({"Up/Up.strm": "x/vod/p2/m/9.mp4\n"})
        files = jf.merge({"p1": one, "p2": two})["movies"]["files"]
        self.assertEqual(len({f.lower() for f in files}), 3)
        self.assertEqual(files["Up/Up - p2 2.strm"], "x/vod/p2/m/9.mp4\n")

    def test_a_kept_file_is_never_landed_on(self):
        one = self.movies({"Up/Up.strm": "x/vod/p1/m/1.mp4\n"})
        kept = {"movies": {"up/up.strm": "p9", "up/up - p1.strm": "p9"}}
        self.assertEqual(jf.merge({"p1": one}, kept)["movies"]["files"], {"Up/Up - p1 2.strm": "x/vod/p1/m/1.mp4\n"})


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
        self.assertNotIn("TV Shows/Lost (2004)/Season 02/Lost (2004) - S02E03.strm", self.files())
        self.assertIn("TV Shows/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E01.strm", self.files())
        self.assertEqual(self.sync._due(), "")
        self.sync.state["continue_at"] = time.time() - 1
        self.assertEqual(self.sync._due(), "sync")
        busy[0] = False
        self.sync.sync()
        self.assertEqual(self.asked, ["s2"])
        self.assertIn("TV Shows/Lost (2004)/Season 02/Lost (2004) - S02E03.strm", self.files())
        self.assertIn("Movies/Heat (1995)/Heat (1995).strm", self.files())   # an episode batch keeps movies
        self.assertNotIn("continue_at", self.sync.state)
        # the shared cache kept Breaking Bad's list (the Channels DVR sync's) beside Lost's
        self.assertEqual(sorted(vodcat._load_json(vodcat.cache_path("p1", "-episodes"))), ["s1", "s2"])

    def test_a_new_movie_and_series_list_starts_a_sync(self):
        self.sync.sync()
        self.assertEqual(self.sync._due(), "")
        catalog.atomic_write_json(vodcat.cache_path("p1"), dict(VOD, movies=VOD["movies"][:1]))
        self.assertEqual(self.sync._due(), "sync")
        self.sync.run_once()
        self.assertFalse(any(f.startswith("Movies/Heat") for f in self.files()))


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
        self.assertEqual(self.request("GET", "/api/jellyfin/status")[1],
                         {"enabled": True, "reachable": True,
                          "live": {"enabled": False, "lineups": [], "served": [], "last_sync": None,
                                   "error": "", "syncing": False, "shadowed": False}})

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


class JellyfinLiveTests(unittest.TestCase):
    """Live TV provisioning: tuner/guide upserts with recorded-Id ownership (plan Task 1)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fake = FakeJellyfin()
        self.cfg = {
            "server": {"base_url": "http://coax:7780"},
            "jellyfin": {"enabled": True, "live_enabled": True, "url": self.fake.url, "api_key": KEY,
                         "token": "", "user": "", "folder": "/jellyfin", "jellyfin_folder": "/media/coax"},
            "lineups": [{"id": "main", "name": "Main", "channels": [1]}],
            "channels": [],
        }
        self.store = Store(self.cfg)
        self.sync = jf.Jellyfin(self.store, self.tmp)
        jf.GUIDE_POLL_DELAY = 0

    def tearDown(self):
        self.fake.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        jf.GUIDE_POLL_DELAY = 1.0

    def tuner_posts(self):
        return [c[3] for c in self.fake.calls if c[:2] == ("POST", "/LiveTv/TunerHosts")]

    def test_provision_creates_one_tuner_and_scoped_guide(self):
        self.fake.programmes = True
        result = self.sync.provision("main")
        self.assertEqual(len(self.fake.tuners), 1)
        tuner = self.fake.tuners[0]
        self.assertEqual(tuner["Type"], "m3u")
        self.assertEqual(tuner["Url"], "http://coax:7780/livetv/main.m3u")
        self.assertEqual(tuner["FriendlyName"], "coax Main")
        self.assertEqual(tuner["TunerCount"], 0)
        self.assertTrue(tuner["AllowStreamSharing"])
        self.assertEqual(len(self.fake.providers), 1)
        guide = self.fake.providers[0]
        self.assertEqual(guide["Type"], "xmltv")
        self.assertEqual(guide["Path"], "http://coax:7780/livetv/main.xml")
        self.assertFalse(guide["EnableAllTuners"])
        self.assertEqual(guide["EnabledTuners"], [tuner["Id"]])
        # Ids recorded in the lineup block and in state; result mirrors them.
        block = self.cfg["lineups"][0]["jellyfin"]
        self.assertEqual(block["tuner_id"], tuner["Id"])
        self.assertEqual(block["guide_id"], guide["Id"])
        self.assertEqual(result["tuner_id"], tuner["Id"])
        self.assertIsNotNone(result["programmes_at"])
        self.assertEqual(self.sync.state["livetv"]["main"]["tuner_id"], tuner["Id"])

    def test_second_provision_reuses_ids_no_blank_post(self):
        self.sync.provision("main")
        self.sync.provision("main")
        self.assertEqual(len(self.fake.tuners), 1)
        self.assertEqual(len(self.fake.providers), 1)
        posts = self.tuner_posts()
        self.assertEqual(posts[0].get("Id", ""), "")            # first: create
        self.assertEqual(posts[1]["Id"], self.fake.tuners[0]["Id"])  # second: update by recorded Id

    def test_lost_answer_adopts_by_url_not_duplicate(self):
        self.fake.tuner_fail_once = True
        with self.assertRaises(jf.JellyfinError):
            self.sync.provision("main")      # tuner appended, answer 500: error surfaces, no ids recorded
        block = self.cfg["lineups"][0].get("jellyfin") or {}
        self.assertFalse(block.get("tuner_id"))  # attempted Urls pre-saved for adoption; no id recorded yet
        self.sync.provision("main")          # retry adopts the appended tuner by Url
        self.assertEqual(len(self.fake.tuners), 1)
        self.assertEqual(self.cfg["lineups"][0]["jellyfin"]["tuner_id"], self.fake.tuners[0]["Id"])

    def test_guide_failure_keeps_tuner_recorded_and_retry_completes(self):
        self.fake.xml_ready = False
        with self.assertRaises(jf.JellyfinError):
            self.sync.provision("main")
        block = self.cfg["lineups"][0]["jellyfin"]
        self.assertEqual(block["tuner_id"], self.fake.tuners[0]["Id"])   # saved before the guide POST
        self.assertIn("guide not ready", self.sync.state["livetv"]["main"]["error"])
        self.fake.xml_ready = True
        self.sync.provision("main")
        self.assertEqual(len(self.fake.tuners), 1)
        self.assertEqual(len(self.fake.providers), 1)

    def test_poll_timeout_is_not_failure(self):
        result = self.sync.provision("main")   # fake.programmes False: poll exhausts, ids still saved
        self.assertIsNone(result["programmes_at"])
        self.assertEqual(self.cfg["lineups"][0]["jellyfin"]["tuner_id"], self.fake.tuners[0]["Id"])

    def test_remove_deletes_recorded_only(self):
        self.fake.providers.append({"Id": "user-guide", "Type": "xmltv", "Path": "http://user/guide.xml"})
        self.sync.provision("main")
        result = self.sync.remove("main")
        self.assertTrue(result["removed_tuner"] and result["removed_guide"])
        self.assertEqual(self.fake.tuners, [])
        self.assertEqual([p["Id"] for p in self.fake.providers], ["user-guide"])   # competitor untouched
        self.assertNotIn("jellyfin", self.cfg["lineups"][0])
        self.assertNotIn("main", self.sync.state.get("livetv", {}))
        calls = len(self.fake.calls)
        self.assertFalse(self.sync.remove("main")["cleared"])       # second remove: no calls at all
        self.assertEqual(len(self.fake.calls), calls)

    def test_reprovision_after_tuner_deleted_server_side_creates_real_tuner(self):
        # I1: recorded Id must not be re-sent when GET-first finds nothing by Id/Url/Name.
        self.sync.provision("main")
        self.fake.tuners.clear()                       # server-side deletion
        posts_before = len(self.tuner_posts())
        result = self.sync.provision("main")
        self.assertEqual(len(self.fake.tuners), 1)     # exactly one real tuner
        self.assertEqual(self.fake.tuners[0]["Url"], "http://coax:7780/livetv/main.m3u")
        posts = self.tuner_posts()
        self.assertEqual(len(posts), posts_before + 1)
        self.assertEqual(posts[-1].get("Id", ""), "")  # create, not the phantom recorded Id
        self.assertEqual(result["tuner_id"], self.fake.tuners[0]["Id"])
        self.assertEqual(self.cfg["lineups"][0]["jellyfin"]["tuner_id"], self.fake.tuners[0]["Id"])
        self.assertTrue(self.sync.live_status("main")["in_server"])

    def test_reprovision_after_guide_deleted_server_side_creates_real_guide(self):
        # I1 twin for the guide.
        self.sync.provision("main")
        self.fake.providers.clear()
        self.sync.provision("main")
        self.assertEqual(len(self.fake.providers), 1)
        self.assertEqual(self.fake.providers[0]["Path"], "http://coax:7780/livetv/main.xml")
        guide_posts = [c[3] for c in self.fake.calls if c[:2] == ("POST", "/LiveTv/ListingProviders")]
        self.assertEqual(guide_posts[-1].get("Id", ""), "")
        self.assertEqual(self.cfg["lineups"][0]["jellyfin"]["guide_id"], self.fake.providers[0]["Id"])
        self.assertEqual(self.fake.providers[0]["EnabledTuners"], [self.fake.tuners[0]["Id"]])

    def test_remove_empty_block_clears_without_deletes(self):
        # M3: a block with no recorded Ids still clears (zero DELETEs), cleared=True.
        self.cfg["lineups"][0]["jellyfin"] = {}
        self.sync.state["livetv"]["main"] = {"error": "leftover"}
        calls = len(self.fake.calls)
        result = self.sync.remove("main")
        self.assertEqual(result, {"removed_tuner": False, "removed_guide": False, "cleared": True})
        # One adoption read (GET livetv config, hunting an unrecorded lost-response
        # create by Url/Path) — and no DELETEs, since nothing was ever committed.
        new_calls = self.fake.calls[calls:]
        self.assertEqual(len(new_calls), 1)
        self.assertFalse([c for c in new_calls if c[0] == "DELETE"])
        self.assertNotIn("jellyfin", self.cfg["lineups"][0])
        self.assertNotIn("main", self.sync.state.get("livetv", {}))

    def test_name_only_adoption_requires_a_recorded_name(self):
        # M7: a user's tuner that merely shares the FriendlyName is not adopted (and never deleted).
        self.fake.tuners.append({"Id": "user-tuner", "Type": "m3u", "Url": "http://user/other.m3u",
                                 "FriendlyName": "coax Main"})
        self.sync.provision("main")
        self.assertEqual(len(self.fake.tuners), 2)
        self.assertEqual(self.cfg["lineups"][0]["jellyfin"]["tuner_id"], self.fake.tuners[1]["Id"])
        self.sync.remove("main")
        self.assertEqual([t["Id"] for t in self.fake.tuners], ["user-tuner"])

    def test_a_recorded_name_does_not_adopt_another_lineups_tuner(self):
        # Two lineups can both be named "News" (both "coax News"): a recorded name is not
        # proof of ownership, so provisioning creates a tuner instead of rewriting that one.
        self.fake.tuners.append({"Id": "other-tuner", "Type": "m3u", "Url": "http://coax:7780/livetv/other.m3u",
                                 "FriendlyName": "coax News"})
        self.cfg["lineups"][0]["jellyfin"] = {"name": "coax News"}
        result = self.sync.provision("main")
        self.assertEqual(len(self.fake.tuners), 2)
        self.assertNotEqual(result["tuner_id"], "other-tuner")
        self.assertEqual(self.fake.tuners[0]["Url"], "http://coax:7780/livetv/other.m3u")  # untouched
        self.sync.remove("main")
        self.assertEqual([t["Id"] for t in self.fake.tuners], ["other-tuner"])

    def test_recorded_ids_from_another_destination_url_are_not_ownership(self):
        # The Jellyfin URL changed: the old server's Ids may collide on the new server.
        self.fake.tuners.append({"Id": "tuner-9", "Type": "m3u", "Url": "http://elsewhere/gone.m3u",
                                 "FriendlyName": "Other"})
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "tuner-9", "dest_url": "http://old:8096"}
        self.sync.state["livetv"]["main"] = {"tuner_id": "tuner-9", "dest_url": "http://old:8096"}
        result = self.sync.provision("main")
        self.assertEqual(len(self.fake.tuners), 2)                 # created, not the colliding Id
        self.assertNotEqual(result["tuner_id"], "tuner-9")
        self.assertEqual(self.fake.tuners[0]["Id"], "tuner-9")      # never rewritten
        self.assertEqual(self.cfg["lineups"][0]["jellyfin"]["dest_url"], self.fake.url)
        self.sync.remove("main")                                    # deletes only the new one
        self.assertEqual([t["Id"] for t in self.fake.tuners], ["tuner-9"])

    def test_live_status_ignores_ids_from_another_destination_url(self):
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "tuner-9", "dest_url": "http://old:8096"}
        self.sync.state["livetv"]["main"] = {"tuner_id": "tuner-9", "dest_url": "http://old:8096"}
        status = self.sync.live_status("main")
        self.assertEqual((status["tuner_id"], status["guide_id"]), ("", ""))
        self.assertFalse(status["in_server"])

    def test_live_status_own_guide_with_unknown_id_does_not_shadow_and_persists(self):
        # M5: own guide (Path = recorded xmltv_url) with no recorded guide Id is not a shadower;
        # the shadowed flag is persisted to the state file for summary().
        self.sync.provision("main")
        del self.cfg["lineups"][0]["jellyfin"]["guide_id"]
        self.sync.state["livetv"]["main"].pop("guide_id", None)
        st = self.sync.live_status("main")
        self.assertFalse(st["shadowed"])

        def saved_shadowed():
            with open(self.sync.state_path, encoding="utf-8") as handle:
                return json.load(handle)["livetv"]["main"]["shadowed"]

        self.assertEqual(saved_shadowed(), False)
        self.fake.providers.append({"Id": "other", "Type": "xmltv", "EnableAllTuners": True})
        self.assertTrue(self.sync.live_status("main")["shadowed"])
        self.assertEqual(saved_shadowed(), True)

    def test_live_status_recreated_own_guide_with_new_id_does_not_shadow(self):
        # M5 residual: recorded guide_id is stale and our own guide was recreated server-side
        # under a new Id (same Path). The Path match alone proves it is coax's guide, so it
        # must not false-positive as a shadower just because its Id differs from the record.
        self.sync.provision("main")
        recreated = self.fake.providers[0]
        self.assertEqual(recreated["Path"], self.sync.state["livetv"]["main"]["xmltv_url"])
        recreated["Id"] = "recreated-guide-id"
        self.assertNotEqual(recreated["Id"], self.sync.state["livetv"]["main"]["guide_id"])
        self.assertFalse(self.sync.live_status("main")["shadowed"])
        # A different provider still shadows (the skip is the Path match, not a blanket pass).
        recreated["Path"] = "http://user/other.xml"
        self.assertTrue(self.sync.live_status("main")["shadowed"])

    def test_legacy_record_without_dest_url_is_distrusted_once_a_url_is_configured(self):
        # J1: a record made before dest_url was stamped carries no destination. With a URL
        # configured now it cannot prove ownership on the current server: remove sends no
        # DELETE for it there, and provision creates a fresh tuner rather than reusing it.
        self.fake.tuners.append({"Id": "tuner-9", "Type": "m3u", "Url": "http://elsewhere/gone.m3u",
                                 "FriendlyName": "Other"})
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "tuner-9", "guide_id": "guide-9"}
        self.sync.state["livetv"]["main"] = {"tuner_id": "tuner-9", "guide_id": "guide-9"}   # no dest_url
        result = self.sync.remove("main")
        self.assertEqual(result, {"removed_tuner": False, "removed_guide": False, "cleared": True})
        self.assertEqual([t["Id"] for t in self.fake.tuners], ["tuner-9"])   # untouched on this server
        self.assertFalse([c for c in self.fake.calls if c[0] == "DELETE"])
        # fresh provision on this server, unpolluted by the legacy record
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "tuner-9", "guide_id": "guide-9"}
        self.sync.state["livetv"]["main"] = {"tuner_id": "tuner-9", "guide_id": "guide-9"}
        provisioned = self.sync.provision("main")
        self.assertEqual(len(self.fake.tuners), 2)
        self.assertNotEqual(provisioned["tuner_id"], "tuner-9")
        self.assertEqual(self.fake.tuners[0]["Url"], "http://elsewhere/gone.m3u")   # never rewritten

    def test_recorded_prefers_the_state_record_of_the_current_destination(self):
        # The state save landed for the new destination but its config mirror failed:
        # the block still carries the previous destination's ids. The recorded pair is
        # the state record whole (ids + its dest_url), never the block's ids under it —
        # Remove must delete the tuner this server actually holds.
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "old-tuner", "guide_id": "old-guide",
                                              "dest_url": "http://elsewhere:8096"}
        self.sync.state["livetv"]["main"] = {"tuner_id": "new-tuner", "guide_id": "new-guide",
                                             "dest_url": self.fake.url}
        self.assertEqual(self.sync._live_recorded(self.cfg, "main"), ("new-tuner", "new-guide"))

    def test_legacy_record_is_trusted_while_no_url_is_configured(self):
        # J1's fresh-install guard: no URL configured (no identity) keeps the old trust.
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "tuner-9", "guide_id": "guide-9"}
        self.sync.state["livetv"]["main"] = {"tuner_id": "tuner-9", "guide_id": "guide-9"}
        cfg = dict(self.cfg, jellyfin=dict(self.cfg["jellyfin"], url=""))
        self.assertEqual(self.sync._live_recorded(cfg, "main"), ("tuner-9", "guide-9"))

    def test_mid_flight_url_change_records_under_the_captured_destination(self):
        # J2: settings captured A when the request started; the store moves to B mid-flight.
        # The saves must still stamp A, the server actually talked to.
        captured = self.fake.url
        original_save = self.sync._live_save
        flipped = []
        inner = self.cfg["jellyfin"]

        def flipped_save(lineup_id, **fields):
            if not flipped:
                flipped.append(True)
                self.cfg["jellyfin"] = dict(inner, url="http://moved:8096")   # B lands during the request
            return original_save(lineup_id, **fields)
        self.sync._live_save = flipped_save
        try:
            self.sync.provision("main")
        finally:
            self.sync._live_save = original_save
        for where in (self.cfg["lineups"][0]["jellyfin"], self.sync.state["livetv"]["main"]):
            self.assertEqual(where["dest_url"], captured)
            self.assertNotEqual(where["dest_url"], "http://moved:8096")

    def test_tuner_recreate_keeps_guide_id_until_the_guide_save_lands(self):
        # J3 revised: the tuner is deleted server-side and recreated with a new Id; the old
        # guide_id stays recorded until the guide save repopulates it — clearing it in the
        # tuner save would lose the only reference to the old guide if the guide update then
        # fails (retry adopts it by Id/path; Remove in the window can still delete it).
        self.sync.provision("main")
        old = dict(self.cfg["lineups"][0]["jellyfin"])
        clears = []
        original_save = self.sync._live_save

        def watching_save(lineup_id, **fields):
            clears.append(dict(fields))
            return original_save(lineup_id, **fields)
        self.fake.tuners.clear()                 # deleted server-side: recreated next provision
        self.fake.xml_ready = False              # and now the guide cannot be saved
        self.sync._live_save = watching_save
        try:
            with self.assertRaises(jf.JellyfinError):
                self.sync.provision("main")
        finally:
            self.sync._live_save = original_save
        self.assertNotEqual(self.fake.tuners[0]["Id"], old["tuner_id"])
        tuner_save = next(f for f in clears if f.get("tuner_id"))
        self.assertEqual(tuner_save.get("guide_id"), old["guide_id"])   # seeded retention until the guide save lands
        for where in (self.cfg["lineups"][0]["jellyfin"], self.sync.state["livetv"]["main"]):
            self.assertEqual(where["tuner_id"], self.fake.tuners[0]["Id"])
            self.assertEqual(where.get("guide_id"), old["guide_id"])   # still references the adoptable guide
        # the final guide save repopulates it once the guide can be saved
        self.fake.xml_ready = True
        result = self.sync.provision("main")
        self.assertEqual(result["guide_id"], self.fake.providers[0]["Id"])
        self.assertEqual(self.cfg["lineups"][0]["jellyfin"]["guide_id"], self.fake.providers[0]["Id"])

    def test_live_status_and_shadowed(self):
        self.assertFalse(self.sync.live_status("main")["in_server"])
        self.sync.provision("main")
        st = self.sync.live_status("main")
        self.assertTrue(st["in_server"])
        self.assertFalse(st["shadowed"])
        self.fake.providers.append({"Id": "other", "Type": "xmltv", "EnableAllTuners": True})
        self.assertTrue(self.sync.live_status("main")["shadowed"])

    def test_live_status_persists_shadowed_only_when_it_changes(self):
        # live_status runs on every Settings poll; rewriting the state file each time
        # for an unchanged flag is pure churn. Persist only on an actual change.
        self.sync.provision("main")
        self.assertFalse(self.sync.live_status("main")["shadowed"])   # settles the persisted flag
        saves = []
        orig_save = self.sync._save

        def counting_save():
            saves.append(1)
            orig_save()

        self.sync._save = counting_save
        try:
            self.assertFalse(self.sync.live_status("main")["shadowed"])
            self.assertFalse(self.sync.live_status("main")["shadowed"])
            self.assertEqual(saves, [])
            self.fake.providers.append({"Id": "other", "Type": "xmltv", "EnableAllTuners": True})
            self.assertTrue(self.sync.live_status("main")["shadowed"])
            self.assertEqual(len(saves), 1)
            self.assertTrue(self.sync.live_status("main")["shadowed"])
            self.assertEqual(len(saves), 1)                            # unchanged again: no rewrite
        finally:
            self.sync._save = orig_save

    def test_guards(self):
        self.cfg["jellyfin"]["live_enabled"] = False
        with self.assertRaises(jf.JellyfinError) as cm:
            self.sync.provision("main")
        self.assertEqual(cm.exception.status, 400)
        self.cfg["jellyfin"]["live_enabled"] = True
        with self.assertRaises(jf.JellyfinError) as cm:
            self.sync.provision("nope")
        self.assertEqual(cm.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
