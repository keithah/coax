"""Emby on demand: the Jellyfin writer serving Emby (app/emby.py) against a fake Emby, its config block and the
destination model."""

import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from app import config as configmod
from app import emby as embymod
from app import ondemand
from app.providers import catalog, vod as vodcat
from tests.test_jellyfin import EPISODES, FILES, VOD, Store

KEY = "emby-key"


class FakeEmby:
    """Emby's library calls. It reads the key from X-Emby-Token. With `json_only`, a new library must come as a JSON
    body (the query form answers 400). Libraries are renamed by Guid and removed by ItemId, as Emby 4.10 does."""

    def __init__(self, json_only=False):
        self.libraries = []
        self.add({"Name": "Movies", "Locations": ["/media/movies"], "CollectionType": "movies"})
        self.tuners = []
        self.providers = []
        self.programmes = False
        self.types_offered = True        # False: /LiveTv/TunerHosts/Types answers 404 (undiscoverable)
        self.manage_refused = False      # True: livetv POSTs answer 403 ManageLiveTv while /System/Info stays 200
        self.mappings = []               # ChannelMappingOptions audit answer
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
                route = (self.command, url.path)
                with fake.lock:
                    fake.calls.append((self.command, url.path, query, body))
                    if self.headers.get("X-Emby-Token") != KEY:
                        return self._send(401)
                    if route == ("GET", "/System/Info"):
                        return self._send(200, {"ServerName": "Attic", "Version": "4.8.10.0"})
                    if route == ("GET", "/Library/VirtualFolders"):
                        return self._send(200, fake.libraries)
                    if route == ("POST", "/Library/VirtualFolders"):
                        if json_only:
                            if "name" in query:
                                return self._send(400, {"error": "Name is required"})
                            fake.add({"Name": body["Name"], "Locations": list(body["Paths"]),
                                      "CollectionType": body["CollectionType"]})
                        else:
                            fake.add({"Name": query["name"], "Locations": [query["paths"]],
                                      "CollectionType": query["collectionType"]})
                        return self._send(204)
                    # Like Emby 4.10: rename by Guid and remove by ItemId; by name both answer 500.
                    if route == ("POST", "/Library/VirtualFolders/Name"):
                        hit = [l for l in fake.libraries if l.get("Guid") == query.get("id")]
                        if not hit:
                            return self._send(500, {"error": "Unrecognized Guid format."})
                        hit[0]["Name"] = query["newName"]
                        return self._send(204)
                    if route == ("DELETE", "/Library/VirtualFolders"):
                        hit = [l for l in fake.libraries if l.get("ItemId") == query.get("id")]
                        if not hit:
                            return self._send(500, {"error": "Object reference not set to an instance of an object."})
                        fake.libraries.remove(hit[0])
                        return self._send(204)
                    if route == ("POST", "/Library/Refresh"):
                        return self._send(204)
                    if route == ("GET", "/System/Configuration/livetv"):
                        return self._send(200, {"TunerHosts": fake.tuners, "ListingProviders": fake.providers})
                    if route == ("GET", "/LiveTv/TunerHosts/Types"):
                        if not fake.types_offered:
                            return self._send(404)
                        return self._send(200, [{"Type": "m3u-it-works", "Name": "M3U"}])   # deliberately not "m3u"
                    if route == ("POST", "/LiveTv/TunerHosts"):
                        if fake.manage_refused:
                            return self._send(403, {"error": "SecurityException: ManageLiveTv"})
                        if body.get("Id"):
                            fake.tuners = [body if t.get("Id") == body["Id"] else t for t in fake.tuners]
                            return self._send(200, body)
                        fake.next_tuner = getattr(fake, "next_tuner", 0) + 1
                        new = dict(body, Id="tuner-%d" % fake.next_tuner)   # monotonic: a recreated tuner gets a new Id
                        fake.tuners.append(new)
                        return self._send(204)
                    if route == ("POST", "/LiveTv/ListingProviders"):
                        if fake.manage_refused:
                            return self._send(403, {"error": "SecurityException: ManageLiveTv"})
                        if body.get("Id"):
                            fake.providers = [body if p.get("Id") == body["Id"] else p for p in fake.providers]
                            return self._send(200, body)
                        fake.next_guide = getattr(fake, "next_guide", 0) + 1
                        new = dict(body, Id="guide-%d" % fake.next_guide)   # monotonic: a recreated guide gets a new Id
                        fake.providers.append(new)
                        return self._send(204)
                    # LiveTV records are removed by query parameter (DELETE <collection>?id=…),
                    # exactly as Jellyfin/Emby's controllers route it; a path Id 404s.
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
                    if route == ("GET", "/LiveTv/Channels"):
                        return self._send(200, [{"Id": "c1", "Name": "One"}] if fake.programmes else [])
                    if route == ("GET", "/LiveTv/GuideInfo"):
                        return self._send(200, {"StartDate": "2026-12-14T00:00:00Z",
                                                 "EndDate": "2026-12-17T00:00:00Z"} if fake.programmes else {})
                    if route == ("GET", "/LiveTv/ChannelMappingOptions"):
                        return self._send(200, {"TunerChannels": fake.mappings})
                    if route == ("GET", "/Environment/DirectoryContents"):
                        return self._send(200, [{"Name": n, "Path": query["path"] + "/" + n}
                                                for n in sorted(os.listdir(fake.listing))])
                return self._send(404)

            do_GET = do_POST = do_DELETE = _handle

        self.listing = None
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def add(self, lib):
        self.next_id = getattr(self, "next_id", 100) + 1
        lib.update(ItemId=str(self.next_id), Id=str(self.next_id), Guid="%032x" % self.next_id)
        self.libraries.append(lib)

    def names(self):
        return sorted(l["Name"] for l in self.libraries)

    def scans(self):
        return sum(1 for c in self.calls if c[:2] == ("POST", "/Library/Refresh"))


class EmbyTestCase(unittest.TestCase):
    FAKE = {}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = catalog.DATA_DIR
        catalog.DATA_DIR = self.tmp
        self.root = os.path.join(self.tmp, "emby")
        os.makedirs(self.root)
        catalog.atomic_write_json(vodcat.cache_path("p1"), VOD)
        catalog.atomic_write_json(vodcat.cache_path("p1", "-episodes"), EPISODES)
        self.fake = FakeEmby(**self.FAKE)
        self.fake.listing = self.root
        self.cfg = {
            "server": {"base_url": "http://coax:7780"},
            # Jellyfin's choices are there too, and must not leak into Emby
            "jellyfin": {"enabled": True, "url": "http://jf:8096", "api_key": "jf", "folder": "/jellyfin",
                         "jellyfin_folder": "/media/coax"},
            "emby": {"enabled": True, "url": self.fake.url, "api_key": KEY, "folder": self.root,
                     "emby_folder": "/media/coax"},
            "providers": [{"id": "p1", "name": "Prov", "type": "xtream", "enabled": True, "lines": [], "vod": {
                "movies": ["Action", "Crime", "Comedy"], "series": ["Drama"],
                "jellyfin_all": {"movies": ["Crime"], "series": []},
                "emby_all": {"movies": ["Action"], "series": []},
                "emby_picks": {"movies": ["4"], "series": ["s1"]}}}],
        }
        self.sync = embymod.Emby(Store(self.cfg), self.tmp)

    def tearDown(self):
        catalog.DATA_DIR = self.saved
        self.fake.close()
        shutil.rmtree(self.tmp)

    def files(self):
        out = set()
        for here, _dirs, names in os.walk(self.root):
            out.update(os.path.relpath(os.path.join(here, n), self.root) for n in names)
        return out

    def vod(self):
        return self.cfg["providers"][0]["vod"]


class EmbyWriterTests(EmbyTestCase):
    def test_files_libraries_scan_and_its_own_state(self):
        self.sync.sync()
        self.assertEqual(self.sync.state["error"], "")
        self.assertEqual(self.files(), set(FILES))   # Crime's Add all is Jellyfin's, not Emby's
        self.assertEqual(self.fake.names(), ["Movies", "Movies (coax)", "TV Shows"])
        made = [c for c in self.fake.calls if c[:2] == ("POST", "/Library/VirtualFolders")]
        self.assertEqual(sorted((c[2]["name"], c[2]["collectionType"]) for c in made),
                         [("Movies (coax)", "movies"), ("TV Shows", "tvshows")])
        options = made[0][3]["LibraryOptions"]
        for key in ("EnableChapterImageExtraction", "ExtractChapterImagesDuringLibraryScan", "EnableMarkerDetection",
                    "EnableMarkerDetectionDuringLibraryScan", "EnableTrickplayImageExtraction"):
            self.assertIs(options[key], False, key)
        self.assertEqual(self.fake.scans(), 1)
        self.assertTrue(self.sync.state_path.endswith("emby-state.json"))
        status = self.sync.status()
        self.assertEqual((status["reachable"], status["server"], status["files"], status["signed_in"]),
                         (True, {"name": "Attic", "version": "4.8.10.0"}, 8, ""))

    def test_turned_off_removed_and_the_protections(self):
        self.sync.sync()
        os.remove(vodcat.cache_path("p1"))   # a missing catalog removes nothing
        self.sync.sync()
        self.assertEqual((len(self.files()), self.fake.names()), (8, ["Movies", "Movies (coax)", "TV Shows"]))
        catalog.atomic_write_json(vodcat.cache_path("p1"), VOD)
        os.remove(vodcat.cache_path("p1", "-episodes"))   # a show still chosen, nothing to write for now: kept
        self.sync.sync()
        self.assertIn("TV Shows", self.fake.names())
        self.vod().update(emby_all={"movies": [], "series": []}, emby_picks={"movies": [], "series": ["s1"]})
        self.sync.sync()   # no movie chosen any more: the movie files and library go (by its ItemId)
        self.assertEqual(self.fake.names(), ["Movies", "TV Shows"])
        self.assertFalse(any(f.startswith("Movies") for f in self.files()))

    def test_the_old_group_libraries_are_removed_by_their_id(self):
        self.fake.add({"Name": "Action", "Locations": ["/media/coax/Prov - Action"], "CollectionType": "movies"})
        self.sync.state["folders"]["Prov - Action"] = {"provider": "p1", "kind": "movies", "group": "Action"}
        self.sync.state["libraries"]["Action"] = {"folder": "Prov - Action", "path": "/media/coax/Prov - Action",
                                                  "kind": "movies", "provider": "p1", "group": "Action"}
        self.sync.sync()
        self.assertEqual(self.sync.state["error"], "")
        self.assertEqual(self.fake.names(), ["Movies", "Movies (coax)", "TV Shows"])

    def test_remove_all_takes_only_coaxs_libraries_and_files(self):
        self.fake.libraries.append({"Name": "Mine", "Locations": ["/media/elsewhere"], "CollectionType": "movies"})
        self.sync.sync()
        self.cfg["emby"]["enabled"] = False
        self.assertEqual(self.sync.remove_all(), {"libraries": ["Movies (coax)", "TV Shows"], "folder_cleared": True})
        self.assertEqual((self.fake.names(), os.listdir(self.root)), (["Mine", "Movies"], []))

    def test_remove_all_keeps_a_users_strm_folder_and_a_root_folder_is_refused(self):
        own = os.path.join(self.root, "Home Videos", "Trip.strm")
        os.makedirs(os.path.dirname(own))
        with open(own, "w") as handle:
            handle.write("http://my-nas/clips/home-video.mp4\n")
        self.fake.add({"Name": "Home", "Locations": ["/media/coax/Home Videos"], "CollectionType": "homevideos"})
        self.sync.sync()
        self.cfg["emby"]["enabled"] = False
        self.cfg["emby"]["emby_folder"] = "/"
        with self.assertRaises(embymod.JellyfinError):
            self.sync.remove_all()
        self.cfg["emby"]["emby_folder"] = "/media/coax"
        self.assertEqual(self.sync.remove_all(), {"libraries": ["Movies (coax)", "TV Shows"], "folder_cleared": True})
        self.assertEqual((self.fake.names(), os.listdir(self.root)), (["Home", "Movies"], ["Home Videos"]))
        self.assertTrue(os.path.exists(own))

    def test_a_wrong_key_and_an_unmounted_folder_are_reported(self):
        self.cfg["emby"]["api_key"] = "wrong"
        self.sync.sync()
        self.assertIn("Emby refused the API key", self.sync.state["error"])
        self.cfg["emby"]["folder"] = os.path.join(self.tmp, "missing")
        self.sync.sync()
        self.assertIn("EMBY_FOLDER", self.sync.state["error"])

    def test_the_api_key_only(self):
        self.cfg["emby"].update(api_key="", token=KEY)   # no Quick Connect token is ever used
        self.assertFalse(self.sync.status()["reachable"])
        self.assertIn("API key", self.sync.status()["message"])
        with self.assertRaises(embymod.JellyfinError):
            self.sync.quick_connect(self.fake.url)

    def test_a_library_renamed_by_guid_once_its_name_is_free(self):
        self.sync.sync()
        self.assertIn("Movies (coax)", self.fake.names())   # the user's own Movies library holds the name
        self.fake.libraries = [l for l in self.fake.libraries if l["Name"] != "Movies"]
        self.sync.sync()
        self.assertEqual(self.fake.names(), ["Movies", "TV Shows"])
        self.assertEqual(sorted(self.sync.state["libraries"]), ["Movies", "TV Shows"])

    def test_folder_check(self):
        result = self.sync.check_folder()
        self.assertTrue(result["ok"], result)
        self.assertEqual(os.listdir(self.root), [])

    def test_only_emby_changes_start_a_sync(self):
        old = json.loads(json.dumps(self.cfg))
        self.sync._wanted = False
        self.sync.on_config(old, dict(old, jellyfin={"enabled": False}))
        self.assertFalse(self.sync._wanted)
        new = json.loads(json.dumps(old))
        new["providers"][0]["vod"]["emby_picks"]["movies"] = []
        self.sync.on_config(old, new)
        self.assertTrue(self.sync._wanted)


class EmbyJsonBodyTests(EmbyTestCase):
    FAKE = {"json_only": True}

    def test_library_made_from_a_json_body_and_removed_by_its_id(self):
        self.sync.sync()
        self.assertEqual(self.sync.state["error"], "")
        self.assertEqual(self.fake.names(), ["Movies", "Movies (coax)", "TV Shows"])
        body = next(c[3] for c in self.fake.calls if c[:2] == ("POST", "/Library/VirtualFolders") and c[3].get("Name"))
        self.assertEqual((body["Name"], body["Paths"]), ("Movies (coax)", ["/media/coax/Movies"]))
        self.assertIs(body["LibraryOptions"]["EnableChapterImageExtraction"], False)
        self.vod().update(emby_all={"movies": [], "series": []}, emby_picks={"movies": [], "series": ["s1"]})
        self.sync.sync()
        self.assertEqual(self.fake.names(), ["Movies", "TV Shows"])


class EmbyConfigTests(unittest.TestCase):
    def test_an_older_config_gets_emby_switched_off(self):
        cfg = configmod.default_config()
        cfg.pop("emby")
        configmod.fill_defaults(cfg)
        self.assertEqual(cfg["emby"],
                         {"enabled": False, "url": "", "api_key": "", "folder": "/emby", "emby_folder": "/media/coax",
                      "live_enabled": False})
        configmod.validate(cfg)

    def test_validation(self):
        cfg = configmod.default_config()
        configmod.validate(cfg)
        cfg["emby"].update(enabled=True, url="http://emby:8096")
        with self.assertRaisesRegex(configmod.ConfigError, "Emby API key"):
            configmod.validate(cfg)
        cfg["emby"]["api_key"] = "k"
        configmod.validate(cfg)
        for folder in ("/", configmod.DATA_DIR):
            bad = json.loads(json.dumps(cfg))
            bad["emby"]["folder"] = folder
            with self.assertRaises(configmod.ConfigError):
                configmod.validate(bad)

    def test_the_key_is_masked_and_kept(self):
        cfg = configmod.default_config()
        cfg["emby"]["api_key"] = "k-123"
        shown = configmod.mask(cfg)
        self.assertEqual(shown["emby"]["api_key"], configmod.MASK)
        configmod.unmask(shown, cfg)
        self.assertEqual(shown["emby"]["api_key"], "k-123")


class EmbyDestinationTests(unittest.TestCase):
    def test_choices_row_and_draft(self):
        provider = {"id": "p1", "vod": {"movies": ["Action"], "series": [],
                                        "emby_all": {"movies": ["Action"], "series": []},
                                        "emby_picks": {"movies": ["9"], "series": []}}}
        self.assertIn("emby", ondemand.DESTS)
        emby, jellyfin = ondemand.Choices(provider, "emby"), ondemand.Choices(provider, "jellyfin")

        class T:
            kind, id, key, groups, name, year, quality, dup, added = "m", "1", "m:1", ("Action",), "Up", "", "HD", "up", 0
        self.assertEqual((emby.via(T), jellyfin.via(T)), ("all", ""))
        row = ondemand.row("p1", T, jellyfin, set(), {}, {}, None, None, jellyfin, {}, emby, {"m:1": "remove"})
        self.assertEqual((row["emby_via"], row["in_emby"], row["emby_draft"], row["in_jellyfin"]),
                         ("all", True, "remove", False))
        cfg = {"providers": [provider]}
        self.assertEqual(ondemand.apply(cfg, {"p1": {"m:7": "add", "m:9": "remove"}}, "emby"), {"p1": (1, 1)})
        self.assertEqual(provider["vod"]["emby_picks"]["movies"], ["7"])
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        draft = ondemand.Draft(tmp)
        draft.write_dest("emby", {"p1": {"m:1": "add"}}, "now")
        self.assertEqual(ondemand.Draft(tmp).changes("emby"), {"p1": {"m:1": "add"}})
        self.assertEqual(ondemand.Draft(tmp).changes("jellyfin"), {})


from tests.test_server_api import ApiTestCase  # noqa: E402


class EmbyApiTests(ApiTestCase):
    def test_status_sync_check_and_remove(self):
        self.app.emby = None
        status, body, _ = self.request("GET", "/api/emby/status")
        self.assertEqual((status, body["enabled"], body["reachable"]), (200, False, False))
        for path in ("/api/emby/sync", "/api/emby/check", "/api/emby/remove"):
            self.assertEqual(self.request("POST", path)[0], 503, path)

        class Sync:
            asked = removed = 0

            def request(self):
                Sync.asked += 1

            def status(self):
                return {"enabled": True, "reachable": True}

            def remove_all(self):
                Sync.removed += 1
                return {"libraries": ["Action"], "folder_cleared": True}

            def check_folder(self):
                return {"ok": True, "message": "seen"}
        self.app.emby = Sync()
        self.assertEqual(self.request("POST", "/api/emby/sync")[0], 400)   # switched off in Settings
        self.assertEqual(self.request("POST", "/api/emby/remove")[0:2],
                         (200, {"libraries": ["Action"], "folder_cleared": True}))
        self.assertEqual(self.request("POST", "/api/emby/check")[1], {"ok": True, "message": "seen"})
        self.store.update(lambda c: c["emby"].update(enabled=True, url="http://emby:8096", api_key="k"))
        self.assertEqual(self.request("POST", "/api/emby/sync")[0:2], (200, {"requested": True}))
        self.assertEqual(self.request("POST", "/api/emby/remove")[0], 400)   # only while switched off
        self.assertEqual((Sync.asked, Sync.removed), (1, 1))
        status, body, _ = self.request("GET", "/api/config")
        self.assertEqual(body["emby"]["api_key"], configmod.MASK)
        status, body, _ = self.request("GET", "/api/ondemand")
        self.assertEqual((status, body["emby"]), (200, {"enabled": True}))


class EmbyLiveTests(unittest.TestCase):
    """Emby live connector: Type discovery, ValidateListings, ManageLiveTV classification, audit (plan Task 2)."""

    def setUp(self):
        from app import jellyfin as jfmod
        self.jfmod = jfmod
        self.tmp = tempfile.mkdtemp()
        self.fake = FakeEmby()
        self.cfg = {
            "server": {"base_url": "http://coax:7780"},
            "emby": {"enabled": True, "live_enabled": True, "url": self.fake.url, "api_key": KEY,
                     "folder": "/emby", "emby_folder": "/media/coax"},
            "lineups": [{"id": "main", "name": "Main", "channels": [1]}],
            "channels": [],
        }
        self.store = Store(self.cfg)
        self.sync = embymod.Emby(self.store, self.tmp)
        jfmod.GUIDE_POLL_DELAY = 0

    def tearDown(self):
        self.fake.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.jfmod.GUIDE_POLL_DELAY = 1.0

    def test_discovered_tuner_type_and_validate_listing(self):
        self.sync.provision("main")
        self.assertEqual(self.fake.tuners[0]["Type"], "m3u-it-works")   # discovered, not assumed
        posts = [c for c in self.fake.calls if c[:2] == ("POST", "/LiveTv/ListingProviders")]
        self.assertEqual(posts[0][2].get("ValidateListings"), "true")
        self.assertEqual(self.fake.providers[0]["Type"], "xmltv")       # guide Types undiscoverable -> fallback

    def test_undiscoverable_types_fall_back_to_m3u(self):
        self.fake.types_offered = False
        self.sync.provision("main")
        self.assertEqual(self.fake.tuners[0]["Type"], "m3u")

    def test_manage_refused_is_not_a_bad_key_message(self):
        self.fake.manage_refused = True
        with self.assertRaises(embymod.JellyfinError) as cm:
            self.sync.provision("main")
        self.assertIn("ManageLiveTV", str(cm.exception))
        self.assertNotIn("refused the API key", str(cm.exception))
        self.assertEqual(cm.exception.status, 403)

    def test_bad_key_keeps_refused_message(self):
        self.cfg["emby"]["api_key"] = "wrong-key"
        with self.assertRaises(embymod.JellyfinError) as cm:
            self.sync.provision("main")
        self.assertIn("refused the API key", str(cm.exception))

    def test_mapping_audit_recorded_never_written(self):
        self.fake.mappings = [{"Id": "1", "Name": "One", "ProviderChannelId": "coax-1"},
                              {"Id": "2", "Name": "Two", "ProviderChannelId": ""}]
        self.sync.provision("main")
        audit = self.sync.state["livetv"]["main"]["mapping"]
        self.assertEqual(audit["unmapped"], ["Two"])
        writes = [c for c in self.fake.calls if c[0] in ("POST", "PUT", "DELETE") and "ChannelMapping" in c[1]
                  and "Options" not in c[1]]
        self.assertEqual(writes, [])

    def test_no_calls_outside_whitelist(self):
        self.sync.provision("main")
        allowed = ("/System/Configuration/livetv", "/System/Info")
        for _m, path, _q, _b in self.fake.calls:
            self.assertTrue(path.startswith(("/LiveTv/TunerHosts", "/LiveTv/ListingProviders",
                                             "/LiveTv/Channels", "/LiveTv/GuideInfo",
                                             "/LiveTv/ChannelMappingOptions")) or path in allowed, path)

    def test_reprovision_after_tuner_deleted_server_side_creates_real_tuner(self):
        # I1 parity: the inherited _provision must not re-send a phantom recorded Id.
        self.sync.provision("main")
        self.fake.tuners.clear()
        self.sync.provision("main")
        self.assertEqual(len(self.fake.tuners), 1)
        posts = [c[3] for c in self.fake.calls if c[:2] == ("POST", "/LiveTv/TunerHosts")]
        self.assertEqual(posts[-1].get("Id", ""), "")
        self.assertEqual(self.cfg["lineups"][0]["emby"]["tuner_id"], self.fake.tuners[0]["Id"])

    def test_manage_refusal_probe_has_a_bounded_timeout(self):
        # J4: the /System/Info classification probe after a 401/403 must be time-bounded
        # (10s), not the 30s default, so it cannot hold the live request for 60s total.
        seen = []
        original_call = embymod.jellyfinmod.Jellyfin._call

        def recording_call(self, settings, method, path, params=None, body=None, timeout=None):
            seen.append((method, path, timeout))
            return original_call(self, settings, method, path, params=params, body=body,
                                 timeout=timeout if timeout is not None else embymod.jellyfinmod.TIMEOUT)
        self.fake.manage_refused = True
        try:
            embymod.jellyfinmod.Jellyfin._call = recording_call   # both _live_call paths funnel here
            with self.assertRaises(embymod.JellyfinError):
                self.sync.provision("main")
        finally:
            embymod.jellyfinmod.Jellyfin._call = original_call
        probes = [t for m, p, t in seen if (m, p) == ("GET", "/System/Info")]
        self.assertEqual(probes, [10])

    def test_duplicate_avoidance_and_remove_parity(self):
        self.sync.provision("main")
        self.sync.provision("main")
        self.assertEqual(len(self.fake.tuners), 1)
        result = self.sync.remove("main")
        self.assertTrue(result["cleared"])
        self.assertEqual(self.fake.tuners, [])
        self.assertNotIn("emby", self.cfg["lineups"][0])


if __name__ == "__main__":
    unittest.main()
