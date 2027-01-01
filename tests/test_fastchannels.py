"""FastChannels provider type: plumbing, default line and direct route."""

import json
import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from app import providers
from app import pvr
from app.providers import catalog, fastchannels, net
from app.providers.net import ProviderError
from tests.test_providers_support import FakeProvider, fixture_bytes
from tests.test_server_api import ApiTestCase

FC = {"name": "FC", "type": "fastchannels", "server": "http://fc.local:5523"}


class ProviderTypeTests(ApiTestCase):
    def test_create_fastchannels_provider(self):
        status, data, _ = self.request("POST", "/api/providers", FC)
        self.assertEqual(status, 200, data)
        stored = self.store.get()["providers"][0]
        self.assertEqual(stored["type"], "fastchannels")
        self.assertEqual(stored["server"], "http://fc.local:5523")
        self.assertEqual(len(stored["lines"]), 1)
        self.assertEqual(stored["lines"][0]["max_streams"], 0)

    def test_xtream_switched_to_fastchannels_loses_its_hidden_limits(self):
        status, data, _ = self.request("POST", "/api/providers", {
            "name": "X", "type": "xtream", "server": "http://panel.example", "format": "ts", "max_streams": 2,
            "lines": [{"name": "A", "username": "u", "password": "p", "max_streams": 1},
                      {"name": "B", "username": "v", "password": "q", "max_streams": 1}]})
        self.assertEqual(status, 200, data)
        status, data, _ = self.request("PUT", "/api/providers/%s" % data["id"],
                                       {"type": "fastchannels", "server": "http://fc.local:5523"})
        self.assertEqual(status, 200, data)
        stored = self.store.get()["providers"][0]
        self.assertEqual((stored["max_streams"], stored["format"]), (0, "hls"))
        self.assertEqual([(l["name"], l["max_streams"], l["username"]) for l in stored["lines"]], [("Default", 0, "")])

    def test_fastchannels_line_keeps_its_id_and_has_no_limit(self):
        status, data, _ = self.request("POST", "/api/providers", FC)
        line_id = self.store.get()["providers"][0]["lines"][0]["id"]
        status, data, _ = self.request("PUT", "/api/providers/%s" % data["id"],
                                       {"max_streams": 3, "lines": [{"id": line_id, "name": "Default", "max_streams": 2}]})
        self.assertEqual(status, 200, data)
        stored = self.store.get()["providers"][0]
        self.assertEqual((stored["max_streams"], stored["lines"][0]["id"], stored["lines"][0]["max_streams"]),
                         (0, line_id, 0))

    def test_a_save_of_the_provider_keeps_its_source_limits(self):
        pid = self.request("POST", "/api/providers", FC)[1]["id"]
        status, data, _ = self.request("PUT", "/api/providers/%s/sources" % pid,
                                       {"changes": {"fubo": {"limit": 3}}, "order": ["fubo", "sling", "directv"]})
        self.assertEqual(status, 200, data)
        shown = next(p for p in self.request("GET", "/api/providers")[1]["providers"] if p["id"] == pid)
        self.assertEqual(self.request("PUT", "/api/providers/%s" % pid, dict(shown, name="FC 2"))[0], 200)
        self.assertEqual(self.request("PUT", "/api/providers/%s/groups" % pid, {"groups": ["Fubo TV"]})[0], 200)
        stored = self.store.get()["providers"][0]
        self.assertEqual((stored["name"], stored["groups"], stored["sources"], stored["source_order"]),
                         ("FC 2", ["Fubo TV"], {"fubo": {"limit": 3}}, ["fubo", "sling", "directv"]))

    def test_the_drm_bridge_is_a_second_line_with_its_tune_count(self):
        old_dir, catalog.DATA_DIR = catalog.DATA_DIR, self.dir   # a changed bridge drops its addresses from the state
        self.addCleanup(setattr, catalog, "DATA_DIR", old_dir)
        status, data, _ = self.request("POST", "/api/providers",
                                       dict(FC, bridge="http:/wvb.local:8765/", bridge_tunes=2))
        self.assertEqual(status, 200, data)
        lines = self.store.get()["providers"][0]["lines"]
        self.assertEqual([(l["id"] == "bridge", l["server"], l["max_streams"]) for l in lines],
                         [(False, "", 0), (True, "http://wvb.local:8765", 2)])
        status, data, _ = self.request("PUT", "/api/providers/%s" % data["id"], {"name": "FC2", "lines": lines[:1]})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(self.store.get()["providers"][0]["lines"]), 2, "a save without bridge keeps it")
        status, data, _ = self.request("PUT", "/api/providers/%s" % data["id"], {"bridge": ""})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(self.store.get()["providers"][0]["lines"]), 1, "an empty address removes it")
        for body in ({"bridge": "wvb.local"}, {"bridge": "http://wvb.local", "bridge_tunes": 0}):
            status, data2, _ = self.request("PUT", "/api/providers/%s" % data["id"], body)
            self.assertEqual(status, 400, data2)

    def test_bridge_playlists_round_trip_and_validation(self):
        rows = [{"url": "http://wv/channels.m3u8", "max_streams": 8},
                {"url": "http://fc/feeds/sports/m3u/charon/mixed", "max_streams": 2}]
        status, data, _ = self.request("POST", "/api/providers", dict(FC, bridges=rows))
        self.assertEqual(status, 200, data)
        path = "/api/providers/" + data["id"]
        status, data, _ = self.request("PUT", path, {"name": "Renamed"})
        self.assertEqual(status, 200, data)
        self.assertEqual([(l["id"], fastchannels.playlist_url(l), l["max_streams"])
                          for l in fastchannels.bridge_lines(data)],
                         [("bridge", rows[0]["url"], 8), ("bridge-2", rows[1]["url"], 2)])
        for invalid in (None, ["url"], rows * 2, [{"url": "http://[bad"}],
                        [dict(rows[0], max_streams=True)], [dict(rows[1], max_streams=101)]):
            self.assertEqual(self.request("PUT", path, {"bridges": invalid})[0], 400)

    def test_another_server_drops_the_spare_routes_and_a_new_route_lifts_the_drm_block(self):
        from app.feedhealth import FeedHealth
        old_dir, catalog.DATA_DIR = catalog.DATA_DIR, self.dir
        self.addCleanup(setattr, catalog, "DATA_DIR", old_dir)
        created = self.request("POST", "/api/providers", dict(FC, bridges=[{"url": "http://wv/channels.m3u8"}]))[1]
        pid = created["id"]
        self.addCleanup(fastchannels.forget_bridged, pid)
        health = self.app.health = FeedHealth(self.store, self.dir)
        for sid in ("1", "2"):
            health._rec(5, (pid, sid))["blocks"].append([time.time(), time.time() + 3600, "drm"])
        self.app.on_refresh(created, {"new_bridged": {"1"}})
        self.assertEqual([health.is_blocked(5, (pid, sid)) for sid in ("1", "2")], [False, True])
        fastchannels.publish_routes(pid, {"bridged": {}, "bridge_lines": {}, "bridge_spare": {"3": ["http://wv/c", "bridge"]}})
        self.assertEqual(self.request("PUT", "/api/providers/" + pid, {"server": "http://other.local:5523"})[0], 200)
        self.assertEqual(fastchannels.load_state(pid)["bridge_spare"], {})

    def test_bridge_edits_preserve_ids_routes_and_pending_refresh(self):
        old_dir, catalog.DATA_DIR = catalog.DATA_DIR, self.dir
        self.addCleanup(setattr, catalog, "DATA_DIR", old_dir)
        a = {"url": "http:/wv/channels.m3u8", "max_streams": 8}
        b = {"url": "http://fc/feeds/p/m3u/charon/mixed", "max_streams": 2, "format": "ts"}
        status, created, _ = self.request("POST", "/api/providers", dict(FC, bridges=[a, b]))
        self.assertEqual(status, 200, created)
        pid = created["id"]
        self.addCleanup(fastchannels.forget_bridged, pid)
        path = "/api/providers/" + pid
        self.assertEqual(created["bridges"][0]["url"], "http://wv/channels.m3u8")
        self.assertEqual(created["bridges"][1], b)
        duplicate = {"url": "http://WV:80/channels.m3u8"}
        self.assertEqual(self.request("PUT", path, {"bridges": [a, duplicate]})[0], 400)
        fastchannels.publish_routes(pid, {"bridged": {"1": "http://wv/a", "2": "http://fc/b"},
                                          "bridge_lines": {"1": "bridge", "2": "bridge-2"},
                                          "bridge_spare": {"3": ["http://wv/c", "bridge"], "4": ["http://fc/d", "bridge-2"]}})
        spare = lambda: sorted(fastchannels.load_state(pid)["bridge_spare"])  # noqa: E731

        def edit(rows):
            status, data, _ = self.request("PUT", path, {"bridges": rows})
            self.assertEqual(status, 200, data)
            return data

        hinted = edit([a, dict(b, format="hls")])
        self.assertEqual(fastchannels.bridged(hinted)["2"], "http://fc/b")
        self.assertEqual(providers.stream_format(hinted, {"stream_id": "2"}), "hls")
        moved = edit([dict(b, max_streams=3), duplicate])
        self.assertEqual(providers.stream_format(moved, {"stream_id": "2"}), "ts")
        self.assertEqual([l["id"] for l in moved["lines"][1:]], ["bridge-2", "bridge"])
        self.assertEqual(len(fastchannels.bridged(moved)), 2)
        self.assertEqual(spare(), ["3", "4"])
        self.app.refreshing.add(pid)
        kept = edit([b])
        self.assertIn(pid, self.app.refresh_pending)
        self.assertEqual(kept["lines"][1]["id"], "bridge-2")
        self.assertEqual(spare(), ["4"])                     # the removed bridge's are gone
        fastchannels.forget_bridged(pid)
        self.assertEqual(fastchannels.bridged(kept), {"2": "http://fc/b"})
        added = edit([b, {"url": "http://third/playlist"}])
        self.assertEqual(spare(), ["4"])
        self.assertEqual(added["lines"][2]["id"], "bridge-3")
        edit([b])
        replacement = edit([b, {"url": "http://fourth/playlist"}])
        self.assertEqual(replacement["lines"][2]["id"], "bridge-4")
        self.assertEqual(fastchannels.bridged(added), {"2": "http://fc/b"})
        self.assertEqual(self.request("PUT", path, {"bridges": [dict(b, format="bad")]})[0], 400)
        self.assertEqual(self.request("PUT", path, {"bridges": [a, created["bridges"][0]]})[0], 400)
        self.assertEqual(fastchannels.bridged(edit([a])), {})
        signed = "https://third/playlist/?next=/channel/"
        self.assertEqual(edit([{"url": signed}])["bridges"][0]["url"], signed)
        stub = self.stubs["app.providers.catalog"]
        with patch.object(self.app, "start_refresh") as retry, patch.object(
                stub, "refresh", side_effect=stub.StaleRefresh("stale")):
            self.assertEqual(self.app._refresh(created)["state"], "superseded")
            retry.assert_called_once_with(pid)
            self.assertNotIn(pid, self.app.refresh_pending)
            self.assertNotIn(pid, self.app.refresh_results)
            prior = {"state": "ok", "streams": 42}
            self.app._refresh(created, prior)
            self.assertEqual(self.app.refresh_results[pid], prior)

    def test_legacy_client_preserves_full_playlist_and_tune_limit(self):
        url = "http://fc/feeds/sports/m3u/charon/mixed"
        status, data, _ = self.request("POST", "/api/providers", dict(FC, bridges=[{"url": url, "format": "ts"}]))
        self.assertEqual(status, 200, data)
        for body in ({"bridge_tunes": 3}, {"bridge": url}):
            status, data, _ = self.request("PUT", "/api/providers/" + data["id"], body)
            self.assertEqual(status, 200, data)
            self.assertEqual(data["bridges"], [{"url": url, "format": "ts", "max_streams": 3}])
            self.assertEqual(data["lines"][1]["id"], "bridge")

    def test_disabled_bridge_keeps_its_identity_through_provider_edits(self):
        rows = [{"url": "http://wv/channels.m3u8"}, {"url": "http://fc/feed/"}]
        status, data, _ = self.request("POST", "/api/providers", dict(FC, bridges=rows))
        self.assertEqual(status, 200, data)
        self.store.update(lambda cfg: cfg["providers"][0]["lines"][1].update(enabled=False))
        for edit in ({"name": "Renamed"}, {"bridge_tunes": 3}, {"bridges": rows[::-1]}):
            status, data, _ = self.request("PUT", "/api/providers/" + data["id"], edit)
            self.assertEqual(status, 200, data)
            self.assertEqual({l["id"]: l.get("enabled", True) for l in fastchannels.bridge_lines(data)},
                             {"bridge": False, "bridge-2": True})
        self.assertEqual([row["url"] for row in data["bridges"]], [row["url"] for row in rows[::-1]])

    def test_legacy_replace_then_remove_keeps_second_tuner(self):
        old_dir, catalog.DATA_DIR = catalog.DATA_DIR, self.dir
        self.addCleanup(setattr, catalog, "DATA_DIR", old_dir)
        rows = [{"url": "http://wv/channels.m3u8"}, {"url": "http://fc/feed/", "max_streams": 2}]
        status, data, _ = self.request("POST", "/api/providers", dict(FC, bridges=rows))
        self.assertEqual(status, 200, data)
        pid = data["id"]
        self.addCleanup(fastchannels.forget_bridged, pid)
        for address in ("http://replacement", ""):
            status, data, _ = self.request("PUT", "/api/providers/" + pid, {"bridge": address})
            self.assertEqual(status, 200, data)
            self.assertEqual(data["lines"][-1]["id"], "bridge-2")
            self.assertEqual(data["bridges"][-1]["url"], "http://fc/feed/")
            self.assertEqual(len(data["bridges"]), 2 if address else 1)
            if address:
                self.assertEqual(data["bridges"][0]["url"], address + "/channels.m3u8")

    def test_legacy_editor_targets_bridge_id_after_reorder_and_removal(self):
        old_dir, catalog.DATA_DIR = catalog.DATA_DIR, self.dir
        self.addCleanup(setattr, catalog, "DATA_DIR", old_dir)
        a = {"url": "http://wv/channels.m3u8", "max_streams": 2, "format": "auto"}
        b = {"url": "http://fc/feed/", "max_streams": 4, "format": "ts"}
        status, data, _ = self.request("POST", "/api/providers", dict(FC, bridges=[a, b]))
        self.assertEqual(status, 200, data)
        self.addCleanup(fastchannels.forget_bridged, data["id"])
        path = "/api/providers/" + data["id"]

        def edit(**changes):
            status, result, _ = self.request("PUT", path, changes)
            self.assertEqual(status, 200, result)
            return result

        moved = edit(bridges=[b, a])
        tuned = edit(lines=moved["lines"], bridge=a["url"], bridge_tunes=3)
        self.assertEqual(tuned["bridges"], [b, dict(a, max_streams=3)])
        self.assertEqual([l["id"] for l in tuned["lines"][1:]], ["bridge-2", "bridge"])
        removed = edit(lines=tuned["lines"], bridge="", bridge_tunes=1)
        self.assertEqual(removed["bridges"], [b])
        renamed = edit(lines=removed["lines"], name="Renamed", bridge="", bridge_tunes=1)
        self.assertEqual(renamed["bridges"], [b])
        self.assertEqual(renamed["lines"][1]["id"], "bridge-2")
        added = edit(lines=renamed["lines"], bridge="http://new", bridge_tunes=2)
        self.assertEqual(added["bridges"], [b, dict(a, url="http://new/channels.m3u8")])
        self.assertEqual([l["id"] for l in added["lines"][1:]], ["bridge-2", "bridge-3"])

    def test_new_fastchannels_provider_is_direct(self):
        status, data, _ = self.request("POST", "/api/providers", FC)
        self.assertEqual(status, 200, data)
        self.assertEqual(self.store.get()["egress"]["assignments"][data["id"]], "direct")

    def test_existing_assignment_kept_on_update(self):
        status, data, _ = self.request("POST", "/api/providers", FC)
        self.assertEqual(status, 200, data)
        pid = data["id"]

        def mutate(cfg):
            cfg["egress"]["endpoints"].append({"id": "e1", "kind": "gluetun", "name": "E", "socks": "127.0.0.1:1080",
                                               "enabled": True, "strikes": 0, "cooldown_until": 0})
            cfg["egress"]["assignments"][pid] = "e1"
        self.store.update(mutate)
        status, data, _ = self.request("PUT", "/api/providers/%s" % pid, {"name": "FC2"})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.store.get()["egress"]["assignments"][pid], "e1")


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeProvider()
        self.tmp = tempfile.mkdtemp()
        self._data_dir = catalog.DATA_DIR
        catalog.DATA_DIR = self.tmp
        self._sleep = net.sleep
        net.sleep = lambda seconds: None
        self.provider = {"id": "p9", "type": "fastchannels", "server": self.fake.url + "/", "groups": [],
                         "lines": [{"id": "l1", "username": "", "password": "", "max_streams": 0}]}
        self.serve_pages()
        self.fake.json("/api/sources", "fc_sources.json")

    def tearDown(self):
        catalog.DATA_DIR = self._data_dir
        net.sleep = self._sleep
        self.fake.close()
        shutil.rmtree(self.tmp)

    def serve_pages(self):
        ok = {"Content-Type": "application/json"}
        self.fake.set("/api/channels", (200, ok, fixture_bytes("fc_channels_p1.json")),
                      (200, ok, fixture_bytes("fc_channels_p2.json")))

    def streams(self):
        return {s["name"]: s for s in self.catalog()["streams"]}

    def catalog(self):
        self.serve_pages()   # the fake answers its pages in order, so every read starts them again
        return fastchannels.fetch_catalog(self.provider)

    def id_named(self, name):
        for page in ("fc_channels_p1.json", "fc_channels_p2.json"):
            for ch in json.loads(fixture_bytes(page))["channels"]:
                if ch["name"] == name:
                    return str(ch["id"])

    def test_reads_every_page(self):
        self.serve_pages()
        self.assertEqual(len(fastchannels.list_channels(self.provider)), 8)

    def test_filter(self):
        names = set(self.streams())
        self.assertEqual(names, {"A&E", "Cooking Channel", "12 News Beaumont TX", "CBS Sports Champions League"})

    def test_sources_failure_falls_back_to_source_name(self):
        self.fake.set("/api/sources", (500, {}, b"boom"))
        with self.assertLogs("coax.providers", "WARNING") as logs:
            streams = self.streams()
        self.assertIn("FastChannels sources", "\n".join(logs.output))
        self.assertEqual(set(streams), {"A&E", "Cooking Channel", "12 News Beaumont TX", "CBS Sports Champions League"})
        channels = {c["name"]: c for p in ("fc_channels_p1.json", "fc_channels_p2.json")
                    for c in json.loads(fixture_bytes(p))["channels"]}
        self.assertEqual(streams["A&E"]["group"], channels["A&E"]["source_name"])

    def test_sources_failure_keeps_the_group_a_stream_had(self):
        good = self.catalog()
        catalog.atomic_write_json(catalog.cache_path("p9"), good)
        self.fake.set("/api/sources", (500, {}, b"boom"))
        with self.assertLogs("coax.providers", "WARNING"):
            again = self.catalog()
        self.assertEqual([s["group"] for s in again["streams"]], [s["group"] for s in good["streams"]])
        self.assertEqual(again["groups"], good["groups"])
        short = {c["source_name"] for p in ("fc_channels_p1.json", "fc_channels_p2.json")
                 for c in json.loads(fixture_bytes(p))["channels"]}
        self.assertFalse(short & set(again["groups"]))      # the display names, not the sources' short ones

    def test_in_use_kept_with_state(self):
        fastchannels.save_state("p9", {"in_use": [self.id_named("Comics Unleashed")]})
        streams = self.streams()
        self.assertEqual(streams["Comics Unleashed"]["fc_state"], "inactive")
        self.assertEqual(streams["A&E"]["fc_state"], "")

    def test_in_use_states(self):
        ids = [self.id_named(n) for n in ("CBS Sports Champions League", "Bravo (East)", "&TV", "20/20")]
        fastchannels.save_state("p9", {"in_use": ids})
        streams = self.streams()
        self.assertEqual(streams["CBS Sports Champions League"]["fc_state"], "")   # still in FC's review: offered
        self.assertEqual(streams["Bravo (East)"]["fc_state"], "DRM, no bridge")   # DRM says more than DASH
        self.assertEqual(streams["&TV"]["fc_state"], "DRM via bridge")
        self.assertEqual(streams["20/20"]["fc_state"], "duplicate")

    def test_drm_channels_are_marked(self):
        # FastChannels' audit: "DRM" or "DRM:<type>" without a bridge for the source, requires_drm_bridge with one.
        pages = [json.loads(fixture_bytes(p)) for p in ("fc_channels_p1.json", "fc_channels_p2.json")]
        marks = {"Bravo (East)": {"is_active": False, "disable_reason": "DRM:Widevine"},
                 "Comics Unleashed": {"is_active": False, "disable_reason": "DRM"},
                 "&TV": {"requires_drm_bridge": True}}
        for page in pages:
            for ch in page["channels"]:
                ch.update(marks.get(ch["name"], {}))
        self.serve_pages = lambda: self.fake.set("/api/channels", *[(200, {"Content-Type": "application/json"},
                                                                       json.dumps(p).encode()) for p in pages])
        fastchannels.save_state("p9", {"in_use": [self.id_named(n) for n in marks]})
        streams = self.streams()
        self.assertEqual(streams["Bravo (East)"]["fc_state"], "DRM, no bridge")
        self.assertEqual(streams["Comics Unleashed"]["fc_state"], "DRM, no bridge")
        self.assertEqual(streams["&TV"]["fc_state"], "DRM via bridge")

    def test_not_approved_states_are_filtered(self):
        page = json.loads(fixture_bytes("fc_channels_p1.json"))
        for ch in page["channels"]:
            if ch["name"] == "Cooking Channel":
                ch["review_state"] = "rejected"
        ok = {"Content-Type": "application/json"}
        def serve():
            self.fake.set("/api/channels", (200, ok, json.dumps(page).encode()),
                          (200, ok, fixture_bytes("fc_channels_p2.json")))
        serve()
        self.assertNotIn("Cooking Channel", {s["name"] for s in fastchannels.fetch_catalog(self.provider)["streams"]})
        fastchannels.save_state("p9", {"in_use": [self.id_named("Cooking Channel")]})
        serve()
        kept = {s["name"]: s for s in fastchannels.fetch_catalog(self.provider)["streams"]}
        self.assertEqual(kept["Cooking Channel"]["fc_state"], "not approved")

    def test_groups_are_source_display_names(self):
        self.assertEqual(self.streams()["A&E"]["group"], "A+E Networks TVE")
        self.assertIn("A+E Networks TVE", self.catalog()["groups"])

    def test_station_and_resolved_fields(self):
        aetv = self.streams()["A&E"]
        self.assertEqual(aetv["station_id"], "51529")
        self.assertEqual(aetv["stream_id"], "2709")
        self.assertEqual(aetv["format"], "hls")
        self.assertEqual(aetv["url"], "")
        self.assertEqual(aetv["tvg_id"], "")
        fastchannels.save_state("p9", {"resolved": {"2709": {"play_url": "/play/aenetworks_tve/aetv.m3u8",
                                                             "xmltv_id": "aenetworks_tve.aetv"}}})
        aetv = self.streams()["A&E"]
        self.assertEqual(aetv["url"], self.fake.url + "/play/aenetworks_tve/aetv.m3u8")
        self.assertEqual(aetv["tvg_id"], "aenetworks_tve.aetv")
        self.assertTrue(aetv["logo"].startswith(self.fake.url + "/logos/"))

    def serve_feed(self, numbers):
        """FC's native feed, with the channels named in `numbers` ({name: number}) given those numbers in the
        listing."""
        pages = [json.loads(fixture_bytes(p)) for p in ("fc_channels_p1.json", "fc_channels_p2.json")]
        for page in pages:
            for ch in page["channels"]:
                if ch["name"] in numbers:
                    ch["number"] = numbers[ch["name"]]
        ok = {"Content-Type": "application/json"}
        self.serve_pages = lambda: self.fake.set("/api/channels", *[(200, ok, json.dumps(p).encode()) for p in pages])
        self.fake.set(fastchannels.GUIDE + "/m3u",
                      (200, {"Content-Type": "application/x-mpegurl"}, fixture_bytes("fc_m3u.m3u")))

    def test_xmltv_id_from_the_feed_before_any_resolve(self):
        # FC's XMLTV covers the channels in its feed; an unused channel has no resolved id, the feed has it by number.
        self.serve_feed({"12 News Beaumont TX": 5001})
        self.assertEqual(self.streams()["12 News Beaumont TX"]["tvg_id"],
                         "localnow.4E1C5BF2-27C3-4D8F-A9B1-2D0E35C1A8F3")

    def test_feed_entry_with_another_name_is_not_taken(self):
        # A renumber between the two reads must not give a channel another one's guide.
        self.serve_feed({"12 News Beaumont TX": 5002})
        self.assertEqual(self.streams()["12 News Beaumont TX"]["tvg_id"], "")

    def test_resolved_xmltv_id_wins_over_the_feed(self):
        self.serve_feed({"12 News Beaumont TX": 5001})
        sid = self.id_named("12 News Beaumont TX")
        fastchannels.save_state("p9", {"resolved": {sid: {"play_url": "/play/localnow/x.m3u8",
                                                           "xmltv_id": "localnow.x"}}})
        self.assertEqual(self.streams()["12 News Beaumont TX"]["tvg_id"], "localnow.x")

    def test_native_feed_and_guide(self):
        self.serve_feed({"12 News Beaumont TX": 5001})
        self.streams()
        self.assertFalse(fastchannels.load_state("p9")["plain_guide"])
        self.assertEqual(providers.xmltv_url(self.provider), self.fake.url + "/feeds/default/native/epg.xml")

    def test_plain_feed_and_guide_while_native_output_is_off(self):
        # FC answers 404 for the native feed while its native output is switched off.
        self.fake.set("/m3u", (200, {"Content-Type": "application/x-mpegurl"}, fixture_bytes("fc_m3u.m3u")))
        self.serve_feed({"12 News Beaumont TX": 5001})
        self.fake.set(fastchannels.GUIDE + "/m3u", (404, {}, b"not found"))
        self.assertEqual(self.streams()["12 News Beaumont TX"]["tvg_id"],
                         "localnow.4E1C5BF2-27C3-4D8F-A9B1-2D0E35C1A8F3")
        self.assertTrue(fastchannels.load_state("p9")["plain_guide"])
        self.assertEqual(providers.xmltv_url(self.provider), self.fake.url + "/epg.xml")

    def test_feed_failure_keeps_the_catalog(self):
        self.fake.set(fastchannels.GUIDE + "/m3u", (500, {}, b"boom"))
        with self.assertLogs("coax.providers", "WARNING") as logs:
            streams = self.streams()
        self.assertIn("FastChannels feed", "\n".join(logs.output))
        self.assertEqual(set(streams), {"A&E", "Cooking Channel", "12 News Beaumont TX", "CBS Sports Champions League"})

    def test_state_roundtrip_and_default(self):
        self.assertEqual(fastchannels.load_state("p9")["resolved"], {})
        fastchannels.save_state("p9", {"owned": ["1"]})
        self.assertEqual(fastchannels.load_state("p9")["owned"], ["1"])
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "cache", "fastchannels-p9.json")))

    def test_refresh_keeps_catalog_on_empty_answer(self):
        self.serve_pages()
        catalog.refresh(self.provider)
        self.fake.set("/api/channels", (200, {}, json.dumps({"channels": [], "page": 1, "pages": 1,
                                                             "total": 0}).encode()))
        with self.assertRaises(ProviderError):
            catalog.refresh(self.provider)
        self.assertEqual(len(catalog.load("p9")["streams"]), 4)

    # -- DRM bridge line --------------------------------------------------------------------------------------------

    def with_bridge(self, playlist, tunes=1):
        """&TV (FC's requires_drm_bridge channel) gets number 5099; the provider gets a bridge line at the fake."""
        pages = [json.loads(fixture_bytes(p)) for p in ("fc_channels_p1.json", "fc_channels_p2.json")]
        for page in pages:
            for ch in page["channels"]:
                if ch["name"] == "&TV":
                    ch["number"] = 5099
        self.serve_pages = lambda: self.fake.set("/api/channels", *[(200, {"Content-Type": "application/json"},
                                                                       json.dumps(p).encode()) for p in pages])
        self.provider["lines"].append({"id": "bridge", "server": self.fake.url + "/wvb/", "username": "",
                                       "password": "", "max_streams": tunes})
        if playlist is not None:
            self.fake.set("/wvb/channels.m3u8", (200, {}, playlist.encode()))
        self.addCleanup(fastchannels.forget_bridged, "p9")

    BRIDGE_M3U = ('#EXTM3U\n#EXTINF:-1 channel-id="s:tv" channel-number="5099" tvg-chno="5099" tvg-id="s.andtv" '
                  'tvg-name="&TV",&TV\nhttp://wvb.local:8765/fc/s/tv/playlist.m3u8\n')

    def test_bridge_with_provider_number_and_charon_transport(self):
        self.with_bridge(self.BRIDGE_M3U.replace("5099", "305.1").replace(
            "http://wvb.local:8765/fc/s/tv/playlist.m3u8", "http://fc/play/charon/42.ts?src=s"))
        self.serve_pages()
        channels = list(fastchannels.list_channels(self.provider))
        tv = next(ch for ch in channels if ch["name"] == "&TV")
        tv.update(provider_number="305.1", number_pinned=False)
        with patch.object(fastchannels, "list_channels", return_value=channels):
            self.assertEqual(self.streams()["&TV"]["format"], "ts")
            tv["number_pinned"] = True
            self.assertNotIn("&TV", self.streams())

    def test_plain_channel_keeps_hls_for_numeric_and_ts_preview_paths(self):
        for path in ("/play/source/2709", "/preview/2709.ts"):
            fastchannels.save_state("p9", {"resolved": {"2709": {"play_url": path}}})
            stream = self.streams()["A&E"]
            self.assertTrue(stream["url"].endswith(path))
            self.assertEqual(providers.stream_format(self.provider, stream), "hls")

    def test_numeric_bridge_path_without_extension_defaults_to_hls(self):
        body = self.BRIDGE_M3U.replace("http://wvb.local:8765/fc/s/tv/playlist.m3u8",
                                      "http://remote/play/sports/42?src=s")
        self.with_bridge(body)
        line = self.provider["lines"][-1]
        for hint, expected in (("auto", "hls"), ("ts", "ts")):
            line["bridge_format"] = hint
            stream = self.streams()["&TV"]
            self.assertEqual(stream["format"], expected)
            self.assertEqual(providers.stream_format(self.provider, stream), expected)

    def test_signed_bridge_failure_omits_url_from_logs_and_errors(self):
        self.with_bridge(None)
        self.provider["lines"][-1].update(playlist=True, server="https://example.org/private-path?sig=private-key")
        error = net.requests.ConnectionError("failed /private-path?sig=private-key")
        with patch.object(net.requests, "get", side_effect=error), self.assertLogs("coax.providers") as logs:
            *_, message = fastchannels._routes(self.provider, [], fastchannels.load_state("p9"), {})
        self.assertIn("ConnectionError", message)
        self.assertNotIn("private-", message + "".join(logs.output))

    def test_invalid_legacy_address_does_not_block_healthy_tuner(self):
        self.with_bridge(self.BRIDGE_M3U)
        self.provider["lines"].insert(1, {"id": "bridge-2", "server": "http://[bad"})
        with self.assertLogs("coax.providers", "WARNING"):
            result = self.catalog()
        self.assertIn("invalid playlist address", result["bridge_error"])
        self.assertEqual(result["bridged"], 1)
        self.assertIn("&TV", [s["name"] for s in result["streams"]])

    def test_auto_prefers_hls_on_numeric_and_live_paths(self):
        self.with_bridge(self.BRIDGE_M3U)
        for path in ("play/pluto/2709", "live/u/p/2709", "live/u/p/2709.ts", "live/u/p/2709.m3u8"):
            body = self.BRIDGE_M3U.replace("fc/s/tv/playlist.m3u8", path)
            self.fake.set("/wvb/channels.m3u8", (200, {}, body.encode()))
            line = self.provider["lines"][-1]
            line["bridge_format"] = "auto"
            self.assertEqual(self.streams()["&TV"]["format"], "hls")
            line["bridge_format"] = "ts"
            self.assertEqual(self.streams()["&TV"]["format"], "hls" if path.endswith(".m3u8") else "ts")

    def test_generic_playlist_numeric_path_format_and_invalid_port(self):
        body = self.BRIDGE_M3U.replace("http://wvb.local:8765/fc/s/tv/playlist.m3u8",
                                      "http://remote/play/sports/99999.ts")
        self.with_bridge(body)
        line = self.provider["lines"][-1]
        line.update(playlist=True, server=self.fake.url + "/wvb/channels.m3u8")
        self.assertEqual(self.streams()["&TV"]["format"], "ts")
        self.fake.set("/wvb/channels.m3u8", (200, {}, body.replace("99999.ts", "live").encode()))
        line["bridge_format"] = "ts"
        self.assertEqual(self.streams()["&TV"]["format"], "ts")
        self.fake.set("/wvb/channels.m3u8", (200, {}, self.BRIDGE_M3U.encode()))
        self.assertEqual(self.streams()["&TV"]["format"], "hls")
        self.fake.set("/wvb/channels.m3u8", (200, {}, body.encode()))
        line["bridge_format"] = "hls"
        self.assertEqual(self.streams()["&TV"]["format"], "hls")
        self.fake.set("/wvb/channels.m3u8", (200, {}, body.replace("remote/", "remote:bad/").encode()))
        self.assertNotIn("&TV", self.streams())

    def test_dropped_guide_body_retries_and_preserves_playback(self):
        self.with_bridge(self.BRIDGE_M3U)
        read = fastchannels.read_body

        def interrupt(response, deadline, label, limit):
            if label == "FastChannels feed":
                raise fastchannels.requests.ConnectionError("dropped")
            return read(response, deadline, label, limit)

        self.fake.set(fastchannels.GUIDE + "/m3u", (200, {}, b"#EXTM3U\n"))
        with patch.object(fastchannels, "read_body", side_effect=interrupt) as reads:
            tv = self.streams()["&TV"]
        self.assertEqual(sum(call.args[2] == "FastChannels feed" for call in reads.call_args_list), 2)
        self.assertEqual(tv["fc_tvg"], "")
        self.assertIn("playlist.m3u8", tv["url"])

    def test_default_port_feed_uses_channel_id_only_on_matching_origin(self):
        entry = dict(num="", name="Sports", tvg_name="Sports", tvg_id="", url="/play/charon/42.ts")
        for scheme, port in (("http", 80), ("https", 443)):
            line = dict(playlist=True, server=f"{scheme}://FC:{port}/feeds/p/m3u/charon/mixed")
            args = (line, [entry], {"42": {"name": "Sports"}}, {})
            self.assertEqual(len(list(fastchannels._bridge_matches(*args, f"{scheme}://fc"))), 1)
            self.assertFalse(list(fastchannels._bridge_matches(*args, f"{scheme}://fc:8080")))

    def test_catalog_and_routes_keep_previous_values_on_write_failure(self):
        self.with_bridge(self.BRIDGE_M3U)
        self.serve_pages()
        catalog.refresh(self.provider)
        previous = catalog.load("p9")
        routes = dict(fastchannels.bridged(self.provider))
        self.fake.set("/wvb/channels.m3u8", (200, {}, self.BRIDGE_M3U.replace("playlist", "new").encode()))
        write = catalog.atomic_write_json
        for target in (catalog.cache_path("p9"), fastchannels.state_path("p9")):
            def fail(path, data):
                if path == target:
                    self.assertEqual(fastchannels.bridged(self.provider), routes)
                    raise OSError("disk unavailable")
                write(path, data)
            self.serve_pages()
            fastchannels.forget_bridged("p9")
            with patch.object(catalog, "atomic_write_json", side_effect=fail), self.assertRaises(OSError):
                catalog.refresh(self.provider)
            self.assertEqual(catalog.load("p9"), previous)
            self.assertEqual(fastchannels.load_state("p9")["bridged"], routes)
            self.assertEqual(fastchannels.bridged(self.provider), routes)

    def test_late_refresh_cannot_publish_old_routes_or_catalog(self):
        self.with_bridge(self.BRIDGE_M3U)
        plain, bridge = self.provider["lines"]
        for lines in ([plain], [plain, dict(bridge, enabled=False)]):
            self.serve_pages()
            current = dict(self.provider, lines=lines)
            with self.assertRaisesRegex(ProviderError, "settings changed"):
                catalog.refresh(self.provider, get_config=lambda: {"providers": [current]})
        self.assertIsNone(catalog.load("p9"))
        self.assertEqual(fastchannels.load_state("p9")["bridged"], {})
        self.serve_pages()
        catalog.refresh(self.provider, get_config=lambda: {"providers": [self.provider]})
        self.assertTrue(fastchannels.load_state("p9")["bridged"])

    def test_enabled_bridge_wins_when_disabled_bridge_lists_the_same_channel(self):
        self.with_bridge(self.BRIDGE_M3U)
        disabled = self.provider["lines"][1]
        disabled["enabled"] = False
        active = dict(id="bridge-2", server=self.fake.url + "/second", playlist=True)
        self.provider["lines"].append(active)
        self.fake.set("/second", (200, {}, self.BRIDGE_M3U.replace("playlist", "second").encode()))
        with patch.object(fastchannels, "bridge_entries", wraps=fastchannels.bridge_entries) as read:
            tv = self.streams()["&TV"]
            read.assert_called_once_with(self.provider, active)
        self.assertIn("second.m3u8", tv["url"])
        self.assertTrue(fastchannels.line_serves(self.provider, active, tv["stream_id"]))
        self.assertFalse(fastchannels.line_serves(self.provider, disabled, tv["stream_id"]))

    def test_disabled_bridge_routes_are_hidden_and_never_used_during_an_outage(self):
        self.with_bridge(self.BRIDGE_M3U)
        self.streams()
        plain, bridge = self.provider["lines"]
        other = dict(id="bridge-2", server=self.fake.url + "/down", playlist=True)
        changed = dict(self.provider, lines=[plain, dict(bridge, enabled=False), other])
        self.assertEqual(fastchannels.bridged(changed), {})
        fastchannels.forget_bridged("p9")
        self.assertEqual(fastchannels.bridged(changed), {})
        self.fake.set("/wvb/channels.m3u8", (500, {}, b"down"))
        self.fake.set("/down", (500, {}, b"down"))
        self.serve_pages()
        with self.assertLogs("coax.providers", "WARNING"):
            result = fastchannels.fetch_catalog(changed, save=False)
        self.assertNotIn("&TV", [s["name"] for s in result["streams"]])
        fastchannels.retain_routes(self.provider, changed)
        self.assertEqual(fastchannels.load_state("p9")["bridged"], {})

    def test_feed_id_without_number_and_independent_refresh(self):
        self.with_bridge(self.BRIDGE_M3U)
        path = "/feeds/sports/m3u/charon/mixed"
        second = dict(id="bridge-2", server=self.fake.url + path, playlist=True, max_streams=2)
        self.provider["lines"].append(second)
        body = b'#EXTM3U\n#EXTINF:-1 tvg-name="Sports",Sports\n/play/charon/999.ts?src=abc\n'
        self.fake.set(path, (200, {}, body))
        self.serve_pages()
        channels = fastchannels.list_channels(self.provider)
        tv = next(c for c in channels if c["name"] == "&TV")
        channels.append(dict(tv, id=999, name="Sports", source_name="abc", number=9000))
        with patch.object(fastchannels, "list_channels", return_value=channels):
            streams = self.streams()
            self.assertEqual(streams["Sports"]["format"], "ts")
            self.assertEqual(streams["Sports"]["url"], self.fake.url + "/play/charon/999.ts?src=abc")
            fastchannels.forget_bridged("p9")
            self.assertTrue(fastchannels.line_serves(self.provider, second, 999))
            self.assertFalse(fastchannels.line_serves(self.provider, second, tv["id"]))
            self.fake.set(path, (500, {}, b"down"))
            self.fake.set("/wvb/channels.m3u8", (200, {}, self.BRIDGE_M3U.replace("playlist", "new").encode()))
            with self.assertLogs("coax.providers", "WARNING"):
                refreshed = self.streams()
            self.assertIn("new.m3u8", refreshed["&TV"]["url"])
            self.assertEqual(refreshed["Sports"]["url"], streams["Sports"]["url"])
            fastchannels.forget_bridged("p9")
            self.assertTrue(fastchannels.line_serves(self.provider, second, 999))
            self.assertFalse(fastchannels.line_serves(self.provider, self.provider["lines"][1], 999))
            self.fake.set(path, (200, {}, body.replace(b"src=abc", b"src=other")))
            self.assertNotIn("Sports", self.streams())

    def test_shared_alternate_number_cannot_steal_a_stream(self):
        self.with_bridge(self.BRIDGE_M3U)
        self.serve_pages()
        channels = fastchannels.list_channels(self.provider)
        tv = next(c for c in channels if c["name"] == "&TV")
        channels.append(dict(tv, id=999, number=3000, provider_number="5099"))
        with patch.object(fastchannels, "list_channels", return_value=channels):
            self.assertEqual(self.streams()["&TV"]["stream_id"], str(tv["id"]))
            self.assertNotIn("999", fastchannels.bridged(self.provider))
            tv.update(number=2222, provider_number="5099")
            self.assertNotIn("&TV", self.streams())
            tv.update(pinned_chno="5099")
            self.assertEqual(self.streams()["&TV"]["stream_id"], str(tv["id"]))

    def test_a_bridged_channel_the_bridge_lists_plays_there(self):
        self.with_bridge(self.BRIDGE_M3U)
        tv = self.streams()["&TV"]
        self.assertEqual((tv["fc_state"], tv["url"], tv["tvg_id"]),
                         ("", "http://wvb.local:8765/fc/s/tv/playlist.m3u8", "s.andtv"))
        sid, bridge, plain = tv["stream_id"], self.provider["lines"][1], self.provider["lines"][0]
        self.assertEqual(fastchannels.stream_url(self.provider, sid, bridge), tv["url"])
        with self.assertRaises(ProviderError):
            fastchannels.stream_url(self.provider, sid, plain)        # never on FC's plain route
        with self.assertRaises(ProviderError):
            fastchannels.stream_url(self.provider, self.streams()["A&E"]["stream_id"], bridge)
        self.assertEqual(fastchannels.load_state("p9")["bridged"], {sid: tv["url"]})

    def test_an_unflagged_channel_the_bridge_lists_moves_there_once_found_drm(self):
        # FC misses some of Fubo's DRM, and the bridge lists Fubo's clear channels too: only the engine can tell.
        self.with_bridge(None)
        self.serve_pages()
        ae = next(c for c in fastchannels.list_channels(self.provider) if c["name"] == "A&E")
        sid, url = str(ae["id"]), "http://wvb.local:8765/fc/fubo/1/playlist.m3u8"
        listed = '#EXTM3U\n#EXTINF:-1 tvg-chno="%s" tvg-name="A&E",A&E\n%s\n' % (ae["number"], url)
        self.fake.set("/wvb/channels.m3u8", (200, {}, listed.encode()))
        self.assertNotEqual(self.streams()["A&E"]["url"], url)            # not known as DRM: the plain route
        self.assertNotIn(sid, fastchannels.bridged(self.provider))
        self.assertTrue(fastchannels.mark_drm(self.provider, sid))
        self.assertEqual(fastchannels.stream_url(self.provider, sid, self.provider["lines"][1]), url)   # at once
        self.assertEqual(fastchannels.load_state("p9")["bridge_spare"], {})
        ae = self.streams()["A&E"]                                        # and after the next refresh
        self.assertEqual((ae["url"], ae["fc_state"]), (url, ""))
        self.serve_pages()
        with patch.object(fastchannels, "list_channels", return_value=[   # FC flags it itself later, with no bridge
                dict(c, disable_reason="DRM:FairPlay") if str(c["id"]) == sid else c
                for c in fastchannels.list_channels(self.provider)]):
            self.assertEqual(self.streams()["A&E"]["url"], url)
            state = fastchannels.load_state("p9")
            marks, state["drm"] = state["drm"], {}
            fastchannels.save_state("p9", state)
            self.assertEqual(self.streams()["A&E"]["url"], url)           # also once coax's own mark lapsed
            fastchannels.save_state("p9", dict(fastchannels.load_state("p9"), drm=marks))
        # A refresh names the streams new at a bridge, once (their DRM blocks are lifted then).
        fastchannels.publish_routes("p9", {"bridged": {}, "bridge_lines": {}, "bridge_spare": {}})
        for new in ({sid}, None):
            self.serve_pages()
            self.assertEqual(catalog.refresh(self.provider).get("new_bridged"), new)
        # A refresh that read the marks before this one was set keeps the route: published after it, or its rows read before.
        fastchannels.publish_routes("p9", {"bridged": {}, "bridge_lines": {}, "bridge_spare": {sid: [url, "bridge"]},
                                           "plain_guide": True})
        self.assertEqual(fastchannels.bridged(self.provider), {sid: url})
        self.assertIs(fastchannels.load_state("p9")["plain_guide"], True)     # what else the refresh found is kept
        self.assertEqual(fastchannels.load_state("p9")["bridge_spare"], {})
        self.serve_pages()
        with patch.object(fastchannels, "list_channels", return_value=[
                {k: v for k, v in c.items() if k != "disable_reason"} if str(c["id"]) == sid else c
                for c in fastchannels.list_channels(self.provider)]):
            self.assertEqual(self.streams()["A&E"]["url"], url)
        self.assertEqual(fastchannels.bridged(self.provider), {sid: url})
        # Unblock (of any block) does not send it back to the address that is DRM.
        self.assertFalse(fastchannels.unmark_drm(self.provider, sid))
        self.assertEqual(self.streams()["A&E"]["url"], url)
        # Once the mark lapses it is spare again; a bridge that stops answering keeps the spare addresses too.
        state = fastchannels.load_state("p9")
        state["drm"][sid] -= fastchannels.DRM_FOR + 1
        fastchannels.save_state("p9", state)
        self.streams()
        for answer in ((404, {}, b""), (200, {}, b"#EXTM3U\n")):
            self.fake.set("/wvb/channels.m3u8", answer)
            with self.assertLogs("coax.providers", "WARNING"):
                self.streams()
            self.assertEqual(fastchannels.load_state("p9")["bridge_spare"], {sid: [url, "bridge"]})
        # Without the bridge there is nothing to move to.
        self.provider["lines"][1]["enabled"] = False
        self.assertFalse(fastchannels.mark_drm(self.provider, sid))

    def test_a_bridged_channel_takes_fcs_own_guide_id_before_the_bridges(self):
        self.with_bridge(self.BRIDGE_M3U)
        self.fake.set(fastchannels.GUIDE + "/m3u", (200, {}, b'#EXTM3U\n#EXTINF:-1 tvg-chno="5099" tvg-id="fc.andtv" '
                                                           b'tvg-name="&TV",&TV\nhttp://fc/x.m3u8\n'))
        self.assertEqual(self.streams()["&TV"]["tvg_id"], "fc.andtv")   # the guide is FC's
        self.assertEqual(self.streams()["&TV"]["fc_tvg"], "fc.andtv")

    def test_a_bom_prefixed_feed_playlist_still_names_the_guide(self):
        # A UTF-8 BOM ahead of #EXTM3U used to fail feed_ids' guard (feed-down), withholding
        # every fc_tvg; the playlist parses fine either way.
        self.with_bridge(self.BRIDGE_M3U)
        self.fake.set(fastchannels.GUIDE + "/m3u", (200, {}, b'\xef\xbb\xbf#EXTM3U\n#EXTINF:-1 tvg-chno="5099" '
                                                                b'tvg-id="fc.andtv" tvg-name="&TV",&TV\nhttp://fc/x.m3u8\n'))
        self.assertEqual(self.streams()["&TV"]["fc_tvg"], "fc.andtv")

    def test_feed_outage_withholds_the_preview_guide_id_from_fc_tvg(self):
        # While FC's XMLTV feed itself is unreadable, a preview-resolved id must not be
        # saved as fc_tvg: absent-from-feed and feed-down look alike there, and saving
        # the preview id would poison the guide fill permanently (it never re-reads).
        self.with_bridge(self.BRIDGE_M3U)
        sid = self.id_named("&TV")
        fastchannels.save_state("p9", {"resolved": {sid: {"play_url": "/play/tv.m3u8",
                                                           "xmltv_id": "preview.tv"}}})
        self.fake.set(fastchannels.GUIDE + "/m3u", (500, {}, b"boom"))
        tv = self.streams()["&TV"]
        self.assertEqual(tv["fc_tvg"], "")
        self.assertEqual(tv["tvg_id"], "preview.tv")   # identity still resolves; only the guide save waits

    def test_a_readable_feed_omitting_a_bridged_channel_withholds_the_preview_id(self):
        # The feed answers but does not list this channel: the preview-built id names no
        # programme source in FC's XMLTV, so it stays the identity (tvg_id) and is never
        # saved as the guide (fc_tvg) — a later feed listing fills the real id instead.
        self.with_bridge(self.BRIDGE_M3U)
        sid = self.id_named("&TV")
        fastchannels.save_state("p9", {"resolved": {sid: {"play_url": "/play/tv.m3u8",
                                                           "xmltv_id": "preview.tv"}}})
        self.fake.set(fastchannels.GUIDE + "/m3u", (200, {}, b'#EXTM3U\n#EXTINF:-1 tvg-chno="1" '
                                                                b'tvg-id="fc.other" tvg-name="Other",Other\nhttp://fc/y.m3u8\n'))
        tv = self.streams()["&TV"]
        self.assertEqual(tv["fc_tvg"], "")
        self.assertEqual(tv["tvg_id"], "preview.tv")

    def test_a_bridged_channel_only_the_bridge_names_has_no_fc_guide_id(self):
        self.with_bridge(self.BRIDGE_M3U)
        tv = self.streams()["&TV"]
        self.assertEqual((tv["tvg_id"], tv["fc_tvg"]), ("s.andtv", ""))   # shown, never saved as the guide

    # -- Kodi handoff: captured preview DRM fields reach the catalog only on bridged streams ------------------------

    def bridged_with_capture(self, extra):
        self.with_bridge(self.BRIDGE_M3U)
        sid = self.id_named("&TV")
        entry = {"play_url": "/play/fubo/tv.m3u8", "preview_url": "/preview/fubo/tv.m3u8",
                 "xmltv_id": "fubo.tv"}
        entry.update(extra)
        fastchannels.save_state("p9", {"resolved": {sid: entry}})
        return self.streams()["&TV"]

    def test_bridged_with_captured_license_carries_a_drm_block_but_plays_at_the_bridge(self):
        tv = self.bridged_with_capture({"license_url": "https://lic.example/tv",
                                        "custom_headers": {"X-H": "1"}})
        self.assertEqual(tv["url"], "http://wvb.local:8765/fc/s/tv/playlist.m3u8")   # hub/bridge route unchanged
        self.assertEqual(tv["drm"], {"manifest_url": self.fake.url + "/preview/fubo/tv.m3u8",
                                     "license_url": "https://lic.example/tv",
                                     "license_headers": {"X-H": "1"}})
        self.assertIsNone(pvr._complete_drm(tv))     # no verified type anywhere: still incomplete

    def test_bridged_with_an_injected_type_is_complete_for_pvr(self):
        # Wiring proof only: no FC sample carries a type, so production never reaches this shape today.
        tv = self.bridged_with_capture({"license_url": "https://lic.example/tv",
                                        "license_type": "widevine", "custom_headers": {"X-H": "1"}})
        self.assertEqual(pvr._complete_drm(tv), (self.fake.url + "/preview/fubo/tv.m3u8", {
            "type": "widevine", "key_system": "com.widevine.alpha", "license_url": "https://lic.example/tv"}))

    def test_an_unpaired_capture_with_an_injected_type_emits_no_drm_block(self):
        # resolve() records drm_unfetchable when the manifest does not pair anonymously; even if a type is
        # ever captured for such a channel, the catalog must carry no drm block, so pvr never
        # offers a DRM manifest coax never verified.
        tv = self.bridged_with_capture({"license_url": "https://lic.example/tv",
                                        "license_type": "widevine", "drm_unfetchable": True})
        self.assertNotIn("drm", tv)
        self.assertIsNone(pvr._complete_drm(tv))

    def test_bridged_without_capture_is_unchanged(self):
        self.with_bridge(self.BRIDGE_M3U)
        tv = self.streams()["&TV"]
        self.assertNotIn("drm", tv)
        self.assertEqual(set(tv), {"stream_id", "name", "group", "logo", "num", "tvg_id", "station_id",
                                   "url", "format", "fc_state", "fc_tvg", "bridge_tvg"})
        self.assertEqual(tv["bridge_tvg"], "s.andtv")   # the bridge's own id, for hint repair

    def test_a_verified_capture_on_a_non_bridged_channel_is_carried(self):
        # Non-bridged channels are resolved every pass too; a manifest-verified capture
        # (license_url plus a derived type) can emit direct DRM without the bridge.
        sid = self.id_named("A&E")
        fastchannels.save_state("p9", {"resolved": {sid: {"play_url": "/play/ae.m3u8", "xmltv_id": "ae.tv",
                                        "license_url": "https://lic.example/ae", "license_type": "widevine"}}})
        ae = self.streams()["A&E"]
        self.assertEqual(ae["drm"]["license_type"], "widevine")
        self.assertEqual(ae["drm"]["license_url"], "https://lic.example/ae")

    def test_an_old_state_file_shape_loads_and_adds_no_drm(self):
        self.with_bridge(self.BRIDGE_M3U)
        sid = self.id_named("&TV")
        path = fastchannels.state_path("p9")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"resolved": {sid: {"play_url": "/play/fubo/tv.m3u8", "xmltv_id": "fubo.tv"}},
                       "owned": [], "in_use": [], "sync": {}, "provider": "p9", "server": self.fake.url,
                       "plain_guide": False, "drm": {}, "bridged": {}}, handle)
        self.assertEqual(fastchannels.load_state("p9")["resolved"][sid],
                         {"play_url": "/play/fubo/tv.m3u8", "xmltv_id": "fubo.tv"})
        self.assertNotIn("drm", self.streams()["&TV"])

    def test_full_playlist_resolves_root_absolute_stream_from_origin(self):
        self.with_bridge(self.BRIDGE_M3U.replace("http://wvb.local:8765/", "/"))
        self.provider["lines"][-1].update(playlist=True, server=self.fake.url + "/wvb/channels.m3u8")
        self.assertEqual(self.streams()["&TV"]["url"], self.fake.url + "/fc/s/tv/playlist.m3u8")

    def test_bridge_relative_stream_after_playlist_redirect(self):
        self.with_bridge(None)
        body = self.BRIDGE_M3U.replace("http://wvb.local:8765/", "")
        self.fake.set("/guide/", (200, {}, body.encode()))
        self.fake.set("/wvb/channels.m3u8", (302, {"Location": "/guide/"}, b""))
        self.assertEqual(self.streams()["&TV"]["url"], self.fake.url + "/wvb/fc/s/tv/playlist.m3u8")
        self.fake.set("/guide", (302, {"Location": "/guide/"}, b""))
        self.provider["lines"][-1].update(playlist=True, server=self.fake.url + "/guide")
        self.assertEqual(self.streams()["&TV"]["url"], self.fake.url + "/guide/fc/s/tv/playlist.m3u8")

    def test_a_relative_bridge_address_is_joined_to_the_bridge(self):
        self.with_bridge(self.BRIDGE_M3U.replace("http://wvb.local:8765/", "/"))
        self.assertEqual(self.streams()["&TV"]["url"], self.fake.url + "/wvb/fc/s/tv/playlist.m3u8")

    def test_a_bridge_entry_with_another_name_at_the_number_is_not_taken(self):
        self.with_bridge(self.BRIDGE_M3U.replace('tvg-name="&TV",&TV', 'tvg-name="Other",Other'))
        self.assertNotIn("&TV", self.streams())
        fastchannels.save_state("p9", {"in_use": [self.id_named("&TV")]})
        self.assertEqual(self.streams()["&TV"]["fc_state"], "not on the DRM bridge")

    def test_a_bridge_that_does_not_answer_keeps_its_last_list(self):
        self.with_bridge(self.BRIDGE_M3U)
        url = self.streams()["&TV"]["url"]
        self.fake.set("/wvb/channels.m3u8", (500, {}, b"down"))
        with self.assertLogs("coax.providers", "WARNING") as logs:
            self.assertEqual(self.streams()["&TV"]["url"], url)
        self.assertIn("DRM bridge", "\n".join(logs.output))
        result = providers.test_connection(self.provider)
        self.assertFalse(result["ok"])
        self.assertIn("DRM bridge did not", result["error"])

    def test_a_bridge_page_that_is_no_playlist_or_lists_nothing_keeps_its_last_list(self):
        self.with_bridge(self.BRIDGE_M3U)
        url = self.streams()["&TV"]["url"]
        for body in (b"<html>Bad gateway</html>", b"#EXTM3U\n",
                     b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=123456\nloading.m3u8\n",
                     b"#EXTM3U\n#EXTINF:5,\nsegment.ts\n"):
            self.fake.set("/wvb/channels.m3u8", (200, {}, body))
            with self.assertLogs("coax.providers", "WARNING"):
                self.assertEqual(self.streams()["&TV"]["url"], url)
            self.assertEqual(len(fastchannels.load_state("p9")["bridged"]), 1)

    def test_a_bridge_that_never_listed_anything_may_list_nothing(self):
        self.with_bridge("#EXTM3U\n")
        self.assertNotIn("&TV", self.streams())
        self.assertEqual(fastchannels.load_state("p9")["bridged"], {})

    def test_connection_counts_the_bridge_and_changes_no_state(self):
        self.with_bridge(self.BRIDGE_M3U)
        self.serve_pages()
        self.assertEqual(providers.test_connection(self.provider), {"ok": True, "streams": 5, "bridged": 1})
        self.assertEqual(fastchannels.load_state("p9")["bridged"], {})

    def test_connection_counts(self):
        self.serve_pages()
        self.assertEqual(providers.test_connection(self.provider), {"ok": True, "streams": 4})
        self.fake.set("/api/channels", (401, {}, b"no"))
        result = providers.test_connection(self.provider)
        self.assertFalse(result["ok"])
        self.assertIn("without a sign-in", result["error"])

    def test_send_patch_is_single_attempt(self):
        self.fake.set("/api/x", (200, {}, b"{}"))
        resp = net.send("PATCH", self.fake.url + "/api/x", self.provider, json_body={"a": 1})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r for r in self.fake.requests if r.get("method") == "PATCH"],
                         [{"method": "PATCH", "key": "/api/x", "body": {"a": 1}}])


class ResolveTests(unittest.TestCase):
    PATH = "/api/channels/2709/preview"

    def setUp(self):
        self.fake = FakeProvider()
        self.tmp = tempfile.mkdtemp()
        self._data_dir = catalog.DATA_DIR
        catalog.DATA_DIR = self.tmp
        self._sleep = net.sleep
        net.sleep = lambda seconds: None
        self.provider = {"id": "p9", "type": "fastchannels", "server": self.fake.url + "/", "groups": [],
                         "lines": [{"id": "l1", "username": "", "password": "", "max_streams": 0}]}
        self.line = self.provider["lines"][0]
        fastchannels._down.clear()
        self.addCleanup(fastchannels._down.clear)

    def tearDown(self):
        catalog.DATA_DIR = self._data_dir
        net.sleep = self._sleep
        self.fake.close()
        shutil.rmtree(self.tmp)

    def previews(self):
        return [r for r in self.fake.requests if r["key"] == self.PATH]

    def test_resolve_stores_play_url_and_xmltv_id(self):
        self.fake.json(self.PATH, "fc_preview_aetv.json")
        got = fastchannels.resolve(self.provider, "2709")
        want = {"play_url": "/play/aenetworks_tve/aetv.m3u8", "xmltv_id": "aenetworks_tve.aetv",
                "preview_url": "/play/aenetworks_tve/aetv.m3u8"}
        self.assertIsInstance(got.pop("captured_at"), float)   # stamped: fcsync refreshes it when stale
        self.assertEqual(got, want)
        stored = fastchannels.load_state("p9")["resolved"]["2709"]
        self.assertIsInstance(stored.pop("captured_at"), float)
        self.assertEqual(stored, want)
        self.assertEqual(self.previews()[0]["query"], {"detect": "0", "fairplay": "1"})

    # -- Kodi handoff capture (Plan A Task 5): raw preview fields, never a guessed type ----------------------------

    DRM_M3U8 = ('#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="https://lic.example/x",KEYID=0x1\n'
                '#EXTINF:6,\n/seg/x.ts\n')
    FP_M3U8 = ('#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,'
               'URI="skd://asset-1",KEYFORMAT="com.apple.streamingkeydelivery"\n'
               '#EXTINF:6,\n/seg/x.ts\n')
    FAIRPLAY = {"server_certificate": "Q0VSVA==", "server_certificate_url": "https://lic.example/cert",
                "content_id": "asset-1", "req_data": "UkVR", "wrapper": "cbcs", "unwrapper": "custom",
                "unwrapper_params": {"path_data": "cGF0aA=="}}
    WV_M3U8 = ('#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,'
               'URI="data:text/plain;base64,AAAA",'
               'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"\n'
               '#EXTINF:6,\n/seg/x.ts\n')

    def serve_preview(self, channel=None, **top):
        body = {"play_url": "/play/drm/x.m3u8", "preview_url": "/preview/drm/x.m3u8",
                "channel": {"source_name": "drm_src", "source_channel_id": "x1",
                            "requires_drm_bridge": True, "license_url": "https://lic.example/x"}}
        body["channel"].update(channel or {})
        body.update(top)
        self.fake.set(self.PATH, (200, {"Content-Type": "application/json"}, json.dumps(body).encode()))

    def serve_manifest(self, body=None, status=200):
        self.fake.set("/preview/drm/x.m3u8", (status, {}, (self.DRM_M3U8 if body is None else body).encode()))

    def manifest_requests(self):
        return [r for r in self.fake.requests if r["key"] == "/preview/drm/x.m3u8"]

    def test_resolve_captures_license_and_manifest_candidates_when_paired(self):
        self.serve_preview(channel={"custom_headers": {"X-H": "1"}})
        self.serve_manifest()
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["license_url"], "https://lic.example/x")
        self.assertEqual((got["play_url"], got["preview_url"]), ("/play/drm/x.m3u8", "/preview/drm/x.m3u8"))
        self.assertEqual(got["custom_headers"], {"X-H": "1"})
        self.assertNotIn("drm_unfetchable", got)          # the manifest answered anonymously with SAMPLE-AES
        self.assertNotIn("license_type", got)             # never derived from the manifest or the license
        self.assertEqual(fastchannels.load_state("p9")["resolved"]["2709"], got)
        self.assertEqual(len(self.manifest_requests()), 1)

    def test_resolve_derives_widevine_from_a_widevine_keyformat(self):
        self.serve_preview()
        self.serve_manifest(body=self.WV_M3U8)
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["license_type"], "widevine")
        self.assertNotIn("drm_unfetchable", got)
        block = fastchannels._catalog_drm(self.fake.url, got)
        self.assertEqual((block["license_type"], block["license_url"]),
                         ("widevine", "https://lic.example/x"))

    def test_resolve_derives_fairplay_only_with_a_certificate(self):
        self.serve_preview()
        self.serve_manifest(body=self.FP_M3U8)
        self.assertNotIn("license_type", fastchannels.resolve(self.provider, "2709"))
        for cert in ("server_certificate", "server_certificate_url"):
            self.serve_preview(channel={cert: self.FAIRPLAY[cert]})
            got = fastchannels.resolve(self.provider, "2709")
            self.assertEqual((got["license_type"], got[cert]), ("fairplay", self.FAIRPLAY[cert]))

    def test_fairplay_fields_reach_the_catalog_and_survive_a_transient_check(self):
        self.serve_preview(channel=self.FAIRPLAY)
        self.serve_manifest(body=self.FP_M3U8)
        fastchannels.resolve(self.provider, "2709")
        with fastchannels.state_lock("p9"):
            state = fastchannels.load_state("p9")
            state["resolved"]["2709"]["widevine"] = {"license_url": "/w"}
            fastchannels.save_state("p9", state)
        with patch.object(fastchannels, "_manifest_paired",
                               return_value=(fastchannels._TRANSIENT, set(), "hls", False)):
            self.serve_preview()        # the later preview names no FairPlay field at all
            got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["widevine"], {"license_url": "/w"})   # what is beside it survives too
        block = fastchannels._catalog_drm(self.fake.url, got)
        self.assertEqual(block["license_type"], "fairplay")
        self.assertEqual({k: block.get(k) for k in self.FAIRPLAY}, self.FAIRPLAY)

    def test_a_widevine_block_never_carries_the_fairplay_certificate(self):
        # Kodi reads server_certificate beside Widevine as the Widevine service certificate.
        self.serve_preview(channel=self.FAIRPLAY)
        self.serve_manifest(body=self.WV_M3U8 + self.FP_M3U8)
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["server_certificate"], "Q0VSVA==")
        block = fastchannels._catalog_drm(self.fake.url, got)
        self.assertEqual(block["license_type"], "widevine")
        self.assertFalse(set(block) & set(self.FAIRPLAY))

    def serve_both(self, *second, channel_id="x1"):
        """FC as it answers for a source with both systems: fairplay=1 puts FairPlay's addresses in Widevine's place."""
        def answer(preview, license_url, **channel):
            return 200, {"Content-Type": "application/json"}, json.dumps({
                "play_url": "/play/bridge/x.ts", "preview_url": preview,
                "channel": dict({"source_name": "drm_src", "source_channel_id": channel_id, "license_url": license_url},
                                **channel)}).encode()
        self.fake.set(self.PATH, answer("/play/src/x/fairplay.m3u8", "/play/src/fairplay/license", license_type="fairplay",
                                        **self.FAIRPLAY),
                      *(second or (answer("/preview/drm/x.m3u8", "/play/src/license", custom_headers={"X-H": "1"}),)))
        self.fake.set("/play/src/x/fairplay.m3u8", (200, {}, self.FP_M3U8.encode()))
        self.serve_manifest(body=self.WV_M3U8)

    def test_a_source_with_both_systems_keeps_both(self):
        self.serve_both()
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual((got["license_type"], got["preview_url"], got["license_url"]),
                         ("fairplay", "/play/src/x/fairplay.m3u8", "/play/src/fairplay/license"))
        self.assertTrue(fastchannels.widevine_known(got))
        self.assertLessEqual(got["widevine"].pop("rewind_at"), got["widevine_at"])
        self.assertEqual(got["widevine"], {"license_type": "widevine", "preview_url": "/preview/drm/x.m3u8",
                                           "license_url": "/play/src/license", "custom_headers": {"X-H": "1"},
                                           "manifest_own": True, "rewind_seconds": 0})
        self.assertEqual([r["query"] for r in self.previews()], [{"detect": "0", "fairplay": "1"}, {"detect": "0"}])
        self.assertEqual([r for r in self.fake.requests if r["key"] == "/play/bridge/x.ts"], [])   # never starts a play

    def history_media(self, header):
        return header + "#EXTINF:6,\nsegment.ts\n" * (120 - header.count("#EXTINF:"))

    def serve_history(self, status=200, finished=False):
        master = self.WV_M3U8.split("#EXTINF")[0].replace("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")
        self.serve_manifest(body=master + "#EXT-X-STREAM-INF:BANDWIDTH=800000\n/preview/drm/v.m3u8\n")
        media = self.history_media("#EXTM3U\n")
        if finished:
            media += "#EXT-X-ENDLIST\n"
        self.fake.set("/preview/drm/v.m3u8", (status, {}, media.encode() if status == 200 else b""))

    def test_companion_near_threshold_uses_only_its_own_previous_window(self):
        for previous, want in (({}, 0), ({"license_type": "widevine", "rewind_seconds": 720}, 596)):
            state = fastchannels.load_state("p9")
            state["resolved"]["2709"] = dict(self.FAIRPLAY, xmltv_id="drm_src.x1", license_type="fairplay",
                                             rewind_seconds=720, widevine=previous, widevine_at=time.time()-8*86400)
            fastchannels.save_state("p9", state)
            self.serve_both()
            self.serve_history()
            self.fake.set("/preview/drm/v.m3u8", (200, {}, b"#EXTM3U\n#EXTINF:596,\nx.ts\n"))
            got = fastchannels.resolve(self.provider, "2709")
            self.assertEqual(got["widevine"]["rewind_seconds"], want)

    def test_optional_variant_cannot_change_the_master_key_system(self):
        self.serve_preview(channel=self.FAIRPLAY)
        master = self.FP_M3U8.split("#EXTINF")[0].replace("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")
        self.serve_manifest(body=master + "#EXT-X-STREAM-INF:BANDWIDTH=800000\n/preview/drm/v.m3u8\n")
        self.fake.set("/preview/drm/v.m3u8", (200, {}, self.history_media(self.WV_M3U8).encode()))
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["license_type"], "fairplay")
        self.assertEqual(got["rewind_seconds"], 720)

    def test_primary_window_survives_one_failed_weekly_capture(self):
        self.serve_preview()
        self.serve_history()
        first = fastchannels.resolve(self.provider, "2709")
        self.serve_history(503)
        with patch.object(fastchannels, "time", wraps=time) as clock:
            clock.time.return_value = first["captured_at"] + 8*86400
            got = fastchannels.resolve(self.provider, "2709", sync_entry=first)
            self.assertEqual(got["rewind_at"], first["rewind_at"])
            self.assertEqual(fastchannels.rewind_seconds({}, self.provider, got, "widevine"), 720)
            clock.time.return_value = first["rewind_at"] + fastchannels.PREVIEW_HISTORY_FOR
            self.assertIsNone(fastchannels.rewind_seconds({}, self.provider, got, "widevine"))

    def test_variant_failure_preserves_widevine_history_beside_fairplay(self):
        self.serve_both()
        self.serve_history()
        initial = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(initial["widevine"]["rewind_seconds"], 720)
        self.age_widevine()
        with fastchannels.state_lock("p9"):
            state = fastchannels.load_state("p9")
            aged = initial["widevine"]["rewind_at"] - fastchannels.WIDEVINE_FOR
            state["resolved"]["2709"]["widevine"]["rewind_at"] = aged
            fastchannels.save_state("p9", state)
        self.serve_both()
        self.serve_history(503)
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["widevine"]["rewind_seconds"], 720)
        self.assertEqual(got["widevine"]["rewind_at"], aged)
        self.assertEqual(fastchannels.rewind_seconds({}, self.provider, got, "widevine"), 720)
        with patch.object(fastchannels, "time", wraps=time) as clock:
            clock.time.return_value = aged + fastchannels.PREVIEW_HISTORY_FOR
            self.assertIsNone(fastchannels.rewind_seconds({}, self.provider, got, "widevine"))
        self.assertEqual(got["rewind_seconds"], 0)
        self.assertTrue(fastchannels.widevine_known(got))
        self.assertNotIn("rewind_retry_at", got["widevine"])
        self.assertFalse(fastchannels.widevine_known(got, now=got["widevine_at"] + fastchannels.WIDEVINE_FOR))
        self.serve_both()
        self.fake.requests.clear()
        with patch.object(fastchannels, "time", wraps=time) as clock:
            clock.time.return_value = time.time() + 3601
            again = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(again["widevine_at"], got["widevine_at"])
        self.assertEqual([r["query"] for r in self.previews()], [{"detect": "0", "fairplay": "1"}])

    def test_history_requires_the_same_preview_and_system_and_no_new_measurement(self):
        captured = time.time()
        prior = dict(preview_url="/old", license_type="widevine", rewind_seconds=720)
        matching = dict(preview_url="/old", license_type="widevine")
        fastchannels._keep_history(matching, prior, captured)
        self.assertEqual(matching, dict(prior, rewind_at=captured))
        for change in (dict(preview_url="/new"), dict(license_type="fairplay"), dict(rewind_seconds=0)):
            fresh = dict(preview_url="/old", license_type="widevine")
            fresh.update(change)
            expected = fresh.copy()
            fastchannels._keep_history(fresh, prior, captured)
            self.assertEqual(fresh, expected)

    def test_static_dash_and_short_early_start(self):
        fields = {}
        fastchannels._preview_history(fields, '<MPD type="static" timeShiftBufferDepth="PT4H"/>', "dash", 100)
        self.assertEqual(fields["rewind_seconds"], 0)
        fastchannels._preview_history(fields, "#EXTM3U\n#EXT-X-START:TIME-OFFSET=0\n#EXTINF:60,\nx.ts", "hls", 200)
        self.assertEqual(fields["rewind_seconds"], 60)

        fastchannels._preview_history(fields, "#EXTM3U\n#EXT-X-START:TIME-OFFSET=-6\n#EXTINF:60,\nx.ts", "hls", 300)
        self.assertEqual(fields["rewind_seconds"], 0)

    def test_dash_window_does_not_apply_to_fairplay(self):
        entry = dict(xmltv_id="src.x", manifest_kind="dash", rewind_seconds=720)
        self.assertIsNone(fastchannels.rewind_seconds({}, self.provider, entry, "fairplay"))
        self.assertEqual(fastchannels.rewind_seconds({}, self.provider, entry, "widevine"), 720)

    def test_channel_estimates_are_isolated_by_full_source_name(self):
        fastchannels.mark_rewind(self.provider, {"xmltv_id": "src free.x"}, 700)
        fastchannels.mark_rewind(self.provider, {"xmltv_id": "src.x"}, 3600)
        state = fastchannels.load_state("p9")
        self.assertEqual(fastchannels.rewind_seconds(state, self.provider, {"xmltv_id": "src.y"}, "fairplay"), 3600)

        self.assertEqual(fastchannels.rewind_seconds(state, self.provider, {"xmltv_id": "src free.y"}, "fairplay"), 700)

    def test_unknown_depth_only_sets_the_fairplay_mark(self):
        fastchannels.mark_rewind(self.provider, {"xmltv_id": "src.x"})
        state = fastchannels.load_state("p9")
        self.assertTrue(state["rewind"])
        self.assertEqual(state["rewind_seconds"], {})

    def test_unchanged_manifest_reuses_authorization_snapshot(self):
        entry = {"xmltv_id": "src.x"}
        fastchannels.mark_rewind(self.provider, entry, 3600, "widevine")
        state = fastchannels.load_state("p9")
        with patch.object(fastchannels, "load_state", side_effect=AssertionError("read twice")):
            fastchannels.mark_rewind(self.provider, entry, 3601, "widevine", snapshot=state)

    def test_short_playlist_polls_share_the_authorization_read_and_coalesce_writes(self):
        entry = {"xmltv_id": "src.x"}
        for system in ("fairplay", "widevine"):
            with self.subTest(system=system), patch.object(fastchannels, "time", wraps=time) as clock:
                now = time.time()
                clock.time.return_value = now
                fastchannels.mark_rewind(self.provider, entry, 3600, system)
                snapshot = fastchannels.load_state("p9")
                with patch.object(fastchannels, "load_state", wraps=fastchannels.load_state) as load, \
                        patch.object(fastchannels, "save_state", wraps=fastchannels.save_state) as save:
                    for age, change in ((5, 10), (10, 0), (15, 10), (20, 20), (30, 30), (50, 50), (61, 10)):
                        clock.time.return_value = now + age
                        fastchannels.mark_rewind(self.provider, entry, 3600 + change, system, snapshot=snapshot)
                    load.assert_not_called()
                    save.assert_not_called()
                    fastchannels.mark_rewind(self.provider, entry, 3660, system, snapshot=snapshot)
                    self.assertEqual((load.call_count, save.call_count), (1, 1))
                    fastchannels.mark_rewind(self.provider, entry, 0, system, snapshot=snapshot)
                    self.assertEqual(save.call_count, 2)

    def test_playlist_jitter_at_ten_minutes_does_not_toggle_replay(self):
        entry = {"xmltv_id": "src.x"}
        with patch.object(fastchannels, "save_state", wraps=fastchannels.save_state) as save:
            for seconds in (602, 596, 602, 596, 602, 596):
                snapshot = fastchannels.load_state("p9")
                depth = fastchannels.playback_depth(snapshot, self.provider, entry, "fairplay", seconds, False)
                fastchannels.mark_rewind(self.provider, entry, depth, snapshot=snapshot)
            self.assertEqual(save.call_count, 1)
            self.assertEqual(fastchannels.playback_depth(snapshot, self.provider, entry, "fairplay", 580, False), 0)
            self.assertEqual(fastchannels.playback_depth(snapshot, self.provider, entry, "widevine", 596, False), 0)

    def test_play_between_preview_read_and_capture_wins(self):
        now = time.time()
        entry = {"xmltv_id": "src.x", "captured_at": now+200}
        fastchannels._preview_history(entry, '<MPD type="dynamic" timeShiftBufferDepth="PT1H"/>', "dash", now)
        source = "widevine " + fastchannels.rewind_mark(self.provider, entry)
        played = {"at": now+100, "seconds": 900}
        state = {"rewind_seconds": {fastchannels._channel_prefix(source) + "src.x": played}}
        self.assertEqual(fastchannels.rewind_seconds(state, self.provider, entry, "widevine"), 900)
        played["at"] = now-10
        self.assertEqual(fastchannels.rewind_seconds(state, self.provider, entry, "widevine"), 3600)

    def test_source_estimate_tracks_recovery_and_ignores_jitter(self):
        for name, seconds, estimate in (("x", 1200, 1200), ("x", 1203, 1200), ("y", 800, 800),
                                        ("y", 1500, 1200), ("x", 0, 1500), ("y", 0, None)):
            fastchannels.mark_rewind(self.provider, {"xmltv_id": "src."+name}, seconds)
            state = fastchannels.load_state("p9")
            self.assertEqual(fastchannels.rewind_seconds(state, self.provider, {"xmltv_id": "src.z"}, "fairplay"),
                             estimate)

    def test_concurrent_viewer_cannot_hide_a_recovered_window(self):
        entry = {"xmltv_id": "src.x"}
        fastchannels.mark_rewind(self.provider, entry, 3600, "widevine")
        pending = fastchannels.load_state("p9")
        fastchannels.mark_rewind(self.provider, entry, 0, "widevine")
        fastchannels.mark_rewind(self.provider, entry, 3600, "widevine", snapshot=pending)
        state = fastchannels.load_state("p9")
        self.assertEqual(fastchannels.rewind_seconds(state, self.provider, entry, "widevine"), 3600)

    def test_bad_widevine_cache_is_discarded_and_retried(self):
        entry = {"widevine": True, "widevine_at": time.time(), "rewind_seconds": 720}
        self.assertFalse(fastchannels.widevine_known(entry))
        with fastchannels.state_lock("p9"):
            fastchannels.save_state("p9", {"resolved": {"2709": entry}})
        restored = fastchannels.load_state("p9")["resolved"]["2709"]
        self.assertEqual(restored, {"rewind_seconds": 720})
        self.assertFalse(fastchannels.widevine_known(restored))

    def test_bad_cache_rows_never_override_or_poison_a_measurement(self):
        entry = {"xmltv_id": "src.x"}
        source = "fairplay " + fastchannels.rewind_mark(self.provider, entry)
        state = fastchannels.load_state("p9")
        depths = state["rewind_seconds"]
        for invalid in (-1, True, 86401, "900", None, {}):
            depths[source] = invalid
            depths[fastchannels._channel_prefix(source) + "src.x"] = {"at": 100, "seconds": invalid}
            self.assertIsNone(fastchannels.rewind_seconds(state, self.provider, entry, "fairplay"))
            with fastchannels.state_lock("p9"):
                fastchannels.save_state("p9", state)
            if invalid is not None:
                fastchannels.mark_rewind(self.provider, entry, invalid)
            self.assertFalse(fastchannels.load_state("p9")["rewind"])
        for row in ({"seconds": 600}, {"at": "bad", "seconds": 700}, {"at": 1}, "bad"):
            depths[fastchannels._channel_prefix(source) + "src.x"] = row
            self.assertIsNone(fastchannels.rewind_seconds(state, self.provider, entry, "fairplay"))
        depths[fastchannels._channel_prefix(source) + "src.y"] = {"at": time.time(), "seconds": "bad"}
        with fastchannels.state_lock("p9"):
            fastchannels.save_state("p9", state)
        fastchannels.mark_rewind(self.provider, entry, 900)
        self.assertEqual(fastchannels.load_state("p9")["rewind_seconds"][source], 900)

    def test_no_widevine_beside_fairplay_is_remembered(self):
        for body in (self.FP_M3U8, "#EXTM3U\n#EXTINF:6,\n/seg/x.ts\n"):
            self.serve_both()
            self.serve_manifest(body=body)
            got = fastchannels.resolve(self.provider, "2709")
            self.assertEqual((got["license_type"], got["widevine"]), ("fairplay", {}))
            for days, asked in ((0, 1), (1, 2)):   # remembered for a day
                self.age_widevine(days * 86400)
                self.serve_both()
                self.fake.requests.clear()
                fastchannels.resolve(self.provider, "2709")
                self.assertEqual(len(self.previews()), asked, days)
            self.age_widevine()
        self.serve_preview()   # no FairPlay: FC is asked once
        self.serve_manifest(body=self.WV_M3U8)
        self.fake.requests.clear()
        self.assertNotIn("widevine", fastchannels.resolve(self.provider, "2709"))
        self.assertEqual(len(self.previews()), 1)

    def age_widevine(self, by=fastchannels.WIDEVINE_FOR):
        with fastchannels.state_lock("p9"):
            state = fastchannels.load_state("p9")
            state["resolved"]["2709"]["widevine_at"] -= by
            fastchannels.save_state("p9", state)

    def test_what_is_no_widevine_stream(self):
        def answer(channel=None, **top):
            self.serve_preview(channel=channel, **top)
            return self.fake.routes[self.PATH][0]
        for second in ((404, {}, b""), answer({"license_type": "fairplay"}), answer({"license_url": None}), answer(preview_url=None)):
            self.serve_both(second)
            got = fastchannels.resolve(self.provider, "2709")
            self.assertEqual((got["license_type"], got["widevine"]), ("fairplay", {}))
            self.assertTrue(fastchannels.widevine_known(got))
            self.age_widevine()

    @patch("app.providers.net.sleep", new=lambda seconds: None)
    def test_no_answer_about_widevine_keeps_what_was_known(self):
        self.serve_both((503, {}, b""))
        self.assertNotIn("widevine", fastchannels.resolve(self.provider, "2709"))
        self.serve_both()
        known = fastchannels.resolve(self.provider, "2709")
        self.fake.requests.clear()
        self.serve_both()
        self.assertEqual(fastchannels.resolve(self.provider, "2709")["widevine"], known["widevine"])
        self.assertEqual(len(self.previews()), 1)   # known: not asked again
        self.age_widevine()
        self.serve_both((503, {}, b""))
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["widevine"], known["widevine"])
        self.assertFalse(fastchannels.widevine_known(got))   # kept, and asked for again
        self.serve_both()
        with patch.object(fastchannels, "_widevine_beside", side_effect=AssertionError("a tune waits for it")):
            got = fastchannels.resolve(self.provider, "2709", deadline=time.monotonic() + 3)
        self.assertEqual(got["widevine"], known["widevine"])

    def test_a_tune_during_a_sync_keeps_the_widevine_the_sync_found(self):
        paired = fastchannels._manifest_paired
        def sync_meanwhile(*args):
            with fastchannels.state_lock("p9"):
                state = fastchannels.load_state("p9")
                state["resolved"]["2709"] = {"xmltv_id": "drm_src.x1", "widevine": {"license_url": "/new"}, "widevine_at": time.time()}
                fastchannels.save_state("p9", state)
            return paired(*args)
        self.serve_both()
        with patch.object(fastchannels, "_manifest_paired", side_effect=sync_meanwhile):
            got = fastchannels.resolve(self.provider, "2709", deadline=time.monotonic() + 3)
        self.assertEqual((got["license_type"], got["widevine"]), ("fairplay", {"license_url": "/new"}))
        self.assertEqual(fastchannels.load_state("p9")["resolved"]["2709"], got)

    def test_widevine_is_kept_whatever_the_fairplay_check_says(self):
        # FC names FairPlay for every channel of a source and answers 503 for one that has none.
        from app import pvr
        for status in (503, 404):
            for _ in range(2):   # and through the next check
                self.serve_both()
                self.fake.set("/play/src/x/fairplay.m3u8", (status, {}, b""))
                with patch("app.providers.net.sleep"):
                    got = fastchannels.resolve(self.provider, "2709")
                self.assertEqual(got["widevine"]["license_url"], "/play/src/license", status)
                self.assertEqual(list(pvr.relay_drm(self.provider, got)), ["widevine"], status)

    def test_identity_change_drops_transient_capture_and_companion(self):
        self.serve_both()
        self.serve_history()
        initial = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(initial["widevine"]["rewind_seconds"], 720)
        self.serve_both(channel_id="next")
        self.fake.set("/play/src/x/fairplay.m3u8", (503, {}, b""))
        got = fastchannels.resolve(self.provider, "2709", deadline=time.monotonic()+3)
        self.assertNotEqual(got["xmltv_id"], initial["xmltv_id"])
        self.assertNotIn("rewind_seconds", got)
        self.assertNotIn("widevine", got)
        self.assertNotIn("captured_at", got)

    def test_steady_plays_renew_an_unchanged_depth(self):
        entry = {"xmltv_id": "src.x"}
        with patch.object(fastchannels, "time", wraps=time) as clock:
            for day in range(9):
                clock.time.return_value = 100 + day * 86400
                snapshot = fastchannels.load_state("p9")
                if day:
                    self.assertEqual(fastchannels.rewind_seconds(snapshot, self.provider, entry, "widevine"), 900)
                fastchannels.mark_rewind(self.provider, entry, 900, "widevine", snapshot=snapshot)
            clock.time.return_value += fastchannels.REWIND_FOR
            self.assertFalse(fastchannels.load_state("p9")["rewind_seconds"])

    def test_expired_preview_is_not_carried_across_variant_failures(self):
        fresh = {"preview_url": "/same"}
        prior = dict(fresh, rewind_seconds=720, rewind_at=time.time()-fastchannels.PREVIEW_HISTORY_FOR)
        fastchannels._keep_history(fresh, prior, time.time())
        self.assertNotIn("rewind_seconds", fresh)
        self.assertIsNone(fastchannels.rewind_seconds({}, self.provider, prior, "widevine"))

    def test_expired_channel_no_longer_limits_source_estimate(self):
        with patch.object(fastchannels, "time", wraps=time) as clock:
            clock.time.return_value = 100
            fastchannels.mark_rewind(self.provider, {"xmltv_id": "src.old"}, 720)
            clock.time.return_value = 200
            fastchannels.mark_rewind(self.provider, {"xmltv_id": "src.new"}, 3600)
            clock.time.return_value = 150 + fastchannels.REWIND_FOR
            state = fastchannels.load_state("p9")
            self.assertEqual(fastchannels.rewind_seconds(state, self.provider, {"xmltv_id": "src.x"}, "fairplay"),
                             3600)
            clock.time.return_value += 100
            self.assertFalse(fastchannels.load_state("p9")["rewind_seconds"])

    def test_first_tune_defers_history_then_sync_reuses_recent_measurement(self):
        from app import fcsync
        self.serve_preview()
        self.serve_history()
        tuned = fastchannels.resolve(self.provider, "2709", deadline=time.monotonic()+3)
        self.assertFalse(fcsync._captured(tuned))
        self.assertNotIn("rewind_seconds", tuned)
        fresh = fastchannels.resolve(self.provider, "2709", sync_entry=tuned)
        self.assertEqual(fresh["rewind_seconds"], 720)
        self.assertTrue(fcsync._captured(fresh))
        self.fake.requests.clear()
        again = fastchannels.resolve(self.provider, "2709", sync_entry=fresh)
        self.assertEqual(again["rewind_at"], fresh["rewind_at"])
        self.assertFalse(any(r["key"] == "/preview/drm/v.m3u8" for r in self.fake.requests))
        stale = dict(fresh, rewind_at=time.time()-fastchannels.HISTORY_RETRY)
        fastchannels.resolve(self.provider, "2709", sync_entry=stale)
        self.assertTrue(any(r["key"] == "/preview/drm/v.m3u8" for r in self.fake.requests))

    def test_recent_sync_does_not_skip_a_variant_after_an_identity_change(self):
        self.serve_preview()
        self.serve_history()
        first = fastchannels.resolve(self.provider, "2709")
        for key, value in (("xmltv_id", "other.id"), ("license_type", "fairplay"), ("preview_url", "/other")):
            self.fake.requests.clear()
            fastchannels.resolve(self.provider, "2709", sync_entry=dict(first, **{key: value}))
            self.assertTrue(any(r["key"] == "/preview/drm/v.m3u8" for r in self.fake.requests), key)

    def test_first_play_and_later_sync_share_the_threshold_with_the_same_channel_only(self):
        self.serve_preview(channel={"license_type": " Widevine "})
        self.serve_history()
        def measure(seconds):
            media = f"#EXTM3U\n#EXTINF:{seconds},\nsegment.ts\n"
            self.fake.set("/preview/drm/v.m3u8", (200, {}, media.encode()))
            return fastchannels.resolve(self.provider, "2709")
        first = measure(602)
        self.assertEqual(first["rewind_seconds"], 602)
        self.fake.requests.clear()
        legacy = dict(first, license_type="Widevine")
        reused = fastchannels.resolve(self.provider, "2709", sync_entry=legacy)
        self.assertEqual(reused["rewind_at"], first["rewind_at"])
        self.assertFalse(any(r["key"] == "/preview/drm/v.m3u8" for r in self.fake.requests))
        depth = fastchannels.playback_depth({}, self.provider, first, "widevine", 596, False)
        self.assertEqual(depth, 596)
        self.assertEqual(measure(596)["rewind_seconds"], 596)
        fastchannels.mark_rewind(self.provider, first, 602, "widevine")
        state = fastchannels.load_state("p9")
        other = {"xmltv_id": first["xmltv_id"].split(".")[0] + ".other"}
        self.assertEqual(fastchannels.playback_depth(state, self.provider, other, "widevine", 596, False), 0)
        self.assertEqual(measure(596)["rewind_seconds"], 596)
        self.assertEqual(measure(570)["rewind_seconds"], 0)

    def test_long_sync_variant_and_permanent_size_limit(self):
        self.serve_preview()
        self.serve_history()
        media = b"#EXTM3U\n" + (b"#EXTINF:6,\n" + b"x"*1024 + b".ts\n") * 1100
        self.fake.set("/preview/drm/v.m3u8", (200, {}, media))
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["rewind_seconds"], 6600)
        with patch.object(fastchannels, "SYNC_MANIFEST_CAP", 1024):
            got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["rewind_seconds"], 6600)
        self.assertFalse(fastchannels.history_retry_due(got, time.time()+fastchannels.HISTORY_RETRY+1))
        self.assertTrue(fastchannels.history_retry_due(got, time.time()+fastchannels.WIDEVINE_FOR+1))
        self.fake.requests.clear()
        fastchannels.resolve(self.provider, "2709", sync_entry=got)
        self.assertFalse(any(r["key"] == "/preview/drm/v.m3u8" for r in self.fake.requests))

    def test_sync_keeps_the_snapshot_when_a_tune_moves_the_preview(self):
        self.serve_preview()
        self.serve_history()
        first = fastchannels.resolve(self.provider, "2709")
        with fastchannels.state_lock("p9"):
            state = fastchannels.load_state("p9")
            state["resolved"]["2709"]["preview_url"] = "/changed"
            fastchannels.save_state("p9", state)
        self.fake.requests.clear()
        again = fastchannels.resolve(self.provider, "2709", sync_entry=first)
        self.assertEqual(again["rewind_seconds"], 720)
        self.assertEqual(again["rewind_at"], first["rewind_at"])
        self.assertFalse(any(r["key"] == "/preview/drm/v.m3u8" for r in self.fake.requests))

    def test_tune_drops_history_when_the_xmltv_id_changes(self):
        self.serve_preview()
        self.serve_history()
        initial = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(initial["rewind_seconds"], 720)
        self.serve_preview(channel={"source_channel_id": "new"})
        tuned = fastchannels.resolve(self.provider, "2709", deadline=time.monotonic()+3)
        self.assertNotEqual(initial["xmltv_id"], tuned["xmltv_id"])
        self.assertNotIn("rewind_seconds", tuned)
        self.assertNotIn("rewind_at", tuned)

    def test_session_key_still_reads_history_and_finished_playlist_overrides_source(self):
        self.serve_preview()
        self.serve_history()
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got.get("rewind_seconds"), 720)
        self.fake.requests.clear()
        tuned = fastchannels.resolve(self.provider, "2709", deadline=time.monotonic()+3)
        self.assertEqual(tuned["rewind_seconds"], 720)
        self.assertFalse(any(r["key"] == "/preview/drm/v.m3u8" for r in self.fake.requests))
        for status in (404, 503):
            self.serve_history(status)
            got = fastchannels.resolve(self.provider, "2709")
            self.assertEqual(got.get("rewind_seconds"), 720)
            self.assertTrue(got["license_url"])
            self.assertEqual(fastchannels.history_retry_due(got, time.time()+fastchannels.HISTORY_RETRY+1),
                             status == 503)
        tuned = fastchannels.resolve(self.provider, "2709", deadline=time.monotonic()+3)
        self.assertEqual(tuned["rewind_retry_at"], got["rewind_retry_at"])
        other = {"xmltv_id": got["xmltv_id"].partition(".")[0] + ".other"}
        fastchannels.mark_rewind(self.provider, other, 3600, "widevine")
        fastchannels.mark_rewind(self.provider, other, 1800, "fairplay")
        self.serve_history(finished=True)
        got = fastchannels.resolve(self.provider, "2709")
        state = fastchannels.load_state("p9")
        self.assertNotIn("rewind_retry_at", got)
        self.assertEqual(fastchannels.rewind_seconds(state, self.provider, got, "widevine"), 0)
        unplayed = {"xmltv_id": other["xmltv_id"] + "2"}
        self.assertEqual(fastchannels.rewind_seconds(state, self.provider, unplayed, "widevine"), 3600)
        self.assertEqual(fastchannels.rewind_seconds(state, self.provider, unplayed, "fairplay"), 1800)

    def test_resolve_follows_an_hls_master_to_its_first_variant(self):
        self.serve_preview()
        self.serve_manifest(body="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\n/preview/drm/v.m3u8\n")
        self.fake.set("/preview/drm/v.m3u8", (200, {}, self.WV_M3U8.encode()))
        for deadline in (None, time.monotonic()+3):
            self.fake.requests.clear()
            got = fastchannels.resolve(self.provider, "2709", deadline=deadline)
            self.assertEqual(got["license_type"], "widevine")
            self.assertTrue(any(r["key"] == "/preview/drm/v.m3u8" for r in self.fake.requests))

    def test_the_variant_read_carries_the_cookies_the_master_set(self):
        # Fubo's CDN names its access token in a cookie on the master and refuses a variant without it, as a
        # player keeps cookies between the two.
        self.serve_preview()
        self.fake.set("/preview/drm/x.m3u8", (200, {"Set-Cookie": "hdnts=abc; Path=/"},
                                              b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\n/preview/drm/v.m3u8\n"))
        self.fake.set("/preview/drm/v.m3u8", (200, {}, self.WV_M3U8.encode()))
        fastchannels.resolve(self.provider, "2709")
        variant = [r for r in self.fake.requests if r["key"] == "/preview/drm/v.m3u8"]
        self.assertEqual([r["headers"].get("Cookie") for r in variant], ["hdnts=abc"])

    def test_a_cookie_the_master_deletes_after_a_redirect_is_not_sent(self):
        self.serve_preview()
        self.fake.set("/preview/drm/x.m3u8", (302, {"Set-Cookie": "hdnts=abc; Path=/",
                                                    "Location": "/preview/drm/y.m3u8"}, b""))
        self.fake.set("/preview/drm/y.m3u8", (200, {"Set-Cookie": "hdnts=; Max-Age=0; Path=/"},
                                              b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\n/preview/drm/v.m3u8\n"))
        self.fake.set("/preview/drm/v.m3u8", (200, {}, self.WV_M3U8.encode()))
        fastchannels.resolve(self.provider, "2709")
        variant = [r for r in self.fake.requests if r["key"] == "/preview/drm/v.m3u8"]
        self.assertEqual([r["headers"].get("Cookie") for r in variant], [None])

    def test_pairing_learns_history_without_an_extra_request(self):
        self.serve_preview()
        self.serve_manifest(body=self.history_media(self.WV_M3U8))
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got.get("rewind_seconds"), 720)
        self.assertEqual(len(self.manifest_requests()), 1)
        self.serve_preview(preview_url="/preview/drm/x.mpd")
        self.fake.set("/preview/drm/x.mpd", (200, {}, b'<?xml version="1.0" encoding="UTF-8"?>'
                                                     b'<MPD type="dynamic" timeShiftBufferDepth="PT4H">'
                                                     b'<ContentProtection schemeIdUri="widevine"/></MPD>'))
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(fastchannels.rewind_seconds({}, self.provider, got, "widevine"), 14400)

    def test_resolve_captures_dash_widevine_mpd(self):
        for uuid in ("edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",
                     "EDEF8BA9-79D6-4ACE-A3C8-27DCD51D21ED"):   # Fubo uses uppercase
            self.serve_preview(preview_url="/preview/drm/x.mpd")
            mpd = ('<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011">'
                   '<ContentProtection schemeIdUri="urn:uuid:%s"/>'
                   '</MPD>' % uuid)
            self.fake.set("/preview/drm/x.mpd", (200, {}, mpd.encode()))
            got = fastchannels.resolve(self.provider, "2709")
            self.assertEqual((got.get("manifest_kind"), got.get("license_type")), ("dash", "widevine"))
            block = fastchannels._catalog_drm(self.fake.url, got)
            self.assertEqual((block["manifest_kind"], block["license_type"]), ("dash", "widevine"))

    def test_resolve_records_drm_unfetchable_when_the_manifest_does_not_pair(self):
        self.serve_preview()
        for status, body in ((404, "not found"), (200, "#EXTM3U\n#EXTINF:6,\n/seg/x.ts\n")):
            with self.subTest(status=status, body=body[:12]):
                self.serve_manifest(body=body, status=status)
                got = fastchannels.resolve(self.provider, "2709")
                self.assertTrue(got["drm_unfetchable"])   # no anonymous DRM playlist: record it, guess nothing
                self.assertEqual(got["license_url"], "https://lic.example/x")
                self.assertNotIn("license_type", got)

    def test_resolve_leaves_the_entry_uncaptured_on_a_transient_manifest_failure(self):
        # A timeout/connection/5xx manifest check never reached a definite answer: resolve must NOT record
        # drm_unfetchable and must leave the entry uncaptured (play address and guide id only), so fcsync's
        # _captured() is False and the next reconcile retries the pairing.
        self.serve_preview()
        self.fake.set("/preview/drm/x.m3u8", (500, {}, b"boom"))   # retryable status, exhausted by net.get
        got = fastchannels.resolve(self.provider, "2709")
        self.assertNotIn("drm_unfetchable", got)
        self.assertNotIn("license_url", got)      # uncaptured: none of the captured keys is present
        self.assertNotIn("preview_url", got)
        self.assertEqual((got["play_url"], got["xmltv_id"]), ("/play/drm/x.m3u8", "drm_src.x1"))
        from app import fcsync
        self.assertFalse(fcsync._captured(got))
        self.assertEqual(fastchannels.load_state("p9")["resolved"]["2709"], got)

    def test_transient_failure_after_a_capture_preserves_the_captured_fields(self):
        # D3: a channel re-resolved (its play address moved) whose pairing check now
        # fails transiently must keep the capture a previous pass proved out -- fresh
        # play_url/xmltv_id, earlier preview/license/headers and rewind depth -- so the catalog keeps
        # emitting the DRM block instead of losing a working handoff to one flaky read.
        self.serve_preview(channel={"custom_headers": {"X-H": "1"}})
        self.serve_manifest(body=self.history_media(self.WV_M3U8))
        self.assertEqual(fastchannels.resolve(self.provider, "2709")["license_url"],
                         "https://lic.example/x")
        # The play address moves and the manifest check now fails transiently (5xx).
        self.serve_preview(channel={}, play_url="/play/drm/y.m3u8")
        self.fake.set("/preview/drm/x.m3u8", (500, {}, b"boom"))
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["rewind_seconds"], 720)
        self.assertEqual(got["play_url"], "/play/drm/y.m3u8")   # the fresh address stands
        self.assertEqual(got["xmltv_id"], "drm_src.x1")
        self.assertEqual(got["preview_url"], "/preview/drm/x.m3u8")        # prior capture carried over
        self.assertEqual(got["license_url"], "https://lic.example/x")
        self.assertEqual(got["custom_headers"], {"X-H": "1"})
        self.assertNotIn("drm_unfetchable", got)                # transient still records no definite mark
        from app import fcsync
        self.assertTrue(fcsync._captured(got))                  # (a capture exists: no retry storm)
        self.assertEqual(fastchannels.load_state("p9")["resolved"]["2709"], got)
        # And the catalog still emits a DRM block off the preserved capture.
        block = fastchannels._catalog_drm(self.fake.url, got)
        self.assertEqual(block["license_url"], "https://lic.example/x")
        self.assertEqual(block["manifest_url"], self.fake.url + "/preview/drm/x.m3u8")
        self.assertEqual(block["license_headers"], {"X-H": "1"})

    def test_transient_after_the_manifest_moves_drops_the_stale_capture(self):
        # The prior capture paired against the play address itself (no preview_url). The play
        # address moves and the check fails transiently: the old license was proved against
        # the old manifest, so it must not ride beside the fresh play_url — the entry drops
        # to uncaptured (fresh play only) and the next reconcile retries the pairing.
        self.serve_preview(preview_url=None)
        self.fake.set("/play/drm/x.m3u8", (200, {}, self.DRM_M3U8.encode()))
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["license_url"], "https://lic.example/x")
        self.assertNotIn("preview_url", got)
        self.serve_preview(preview_url=None, play_url="/play/drm/y.m3u8")
        self.fake.set("/play/drm/y.m3u8", (500, {}, b"boom"))
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(got["play_url"], "/play/drm/y.m3u8")
        self.assertNotIn("license_url", got)
        self.assertNotIn("preview_url", got)
        from app import fcsync
        self.assertFalse(fcsync._captured(got))

    def test_catalog_drm_resolves_a_bare_relative_manifest_like_the_probe(self):
        block = fastchannels._catalog_drm(self.fake.url, {"preview_url": "streams/live.m3u8",
                                                           "license_url": "https://lic.example/x",
                                                           "license_type": "widevine"})
        self.assertEqual(block["manifest_url"], self.fake.url + "/streams/live.m3u8")
        block = fastchannels._catalog_drm(self.fake.url, {"preview_url": "https://cdn.example/a.m3u8",
                                                           "license_url": "https://lic.example/x",
                                                           "license_type": "widevine"})
        self.assertEqual(block["manifest_url"], "https://cdn.example/a.m3u8")   # absolute: as supplied

    def test_transient_same_manifest_rotated_license_is_not_promoted(self):
        # A paired capture; then the same manifest with a rotated license and a transient
        # probe failure: neither license set is kept — the prior was proved against the
        # old license URL and the fresh one was never probed — so the entry is dropped
        # to uncaptured and the next pass retries instead of promoting either unverified.
        self.serve_preview(channel={"custom_headers": {"X-H": "1"}})
        self.serve_manifest()
        self.assertEqual(fastchannels.resolve(self.provider, "2709")["license_url"],
                         "https://lic.example/x")
        self.serve_preview(channel={"license_url": "https://lic.example/y"})
        self.fake.set("/preview/drm/x.m3u8", (500, {}, b"boom"))
        got = fastchannels.resolve(self.provider, "2709")
        self.assertNotIn("license_url", got)
        self.assertNotIn("preview_url", got)
        self.assertNotIn("custom_headers", got)
        from app import fcsync
        self.assertFalse(fcsync._captured(got))

    def test_transient_never_paired_prior_entry_proves_nothing(self):
        # A prior entry carrying only a preview candidate was never paired: a transient
        # probe must not merge the fresh license into it and manufacture a durable
        # capture — the entry stays uncaptured (play + xmltv id only) for a retry.
        with fastchannels.state_lock("p9"):
            state = fastchannels.load_state("p9")
            state["resolved"]["2709"] = {"play_url": "/play/drm/x.m3u8",
                                          "preview_url": "/preview/drm/x.m3u8",
                                          "xmltv_id": "drm_src.x1"}
            fastchannels.save_state("p9", state)
        self.serve_preview()
        self.fake.set("/preview/drm/x.m3u8", (500, {}, b"boom"))
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual((got["play_url"], got["xmltv_id"]), ("/play/drm/x.m3u8", "drm_src.x1"))
        self.assertNotIn("license_url", got)
        self.assertNotIn("preview_url", got)
        from app import fcsync
        self.assertFalse(fcsync._captured(got))

    def test_resolve_records_drm_unfetchable_on_a_definite_404_and_stays_captured(self):
        # A definite HTTP 404 is a final answer: drm_unfetchable is recorded and _captured() counts the
        # entry as captured, so the next reconcile does not retry it.
        self.serve_preview()
        self.serve_manifest(status=404)
        got = fastchannels.resolve(self.provider, "2709")
        self.assertTrue(got["drm_unfetchable"])
        self.assertEqual(got["license_url"], "https://lic.example/x")
        from app import fcsync
        self.assertTrue(fcsync._captured(got))

    def test_resolve_captures_a_type_field_raw_when_a_preview_carries_one(self):
        # No captured FC sample carries a type field (Task 5 probe): if one ever does, it is kept raw for
        # app.pvr to validate, never mapped or invented here.
        self.serve_preview(channel={"license_type": "widevine"})
        self.serve_manifest()
        self.assertEqual(fastchannels.resolve(self.provider, "2709")["license_type"], "widevine")

    def test_resolve_without_a_license_url_fetches_no_manifest_and_captures_no_drm_fields(self):
        self.serve_preview(channel={"license_url": None, "requires_drm_bridge": False})
        got = fastchannels.resolve(self.provider, "2709")
        self.assertEqual(set(got), {"play_url", "xmltv_id", "preview_url", "captured_at"})
        self.assertEqual(self.manifest_requests(), [])    # clear channels pay no pairing read

    def test_resolve_waits_for_state_lock(self):
        """resolve() and the syncer's reconcile both rewrite the state file: one at a time."""
        import threading
        self.fake.json(self.PATH, "fc_preview_aetv.json")
        self.assertIs(fastchannels.state_lock("p9"), fastchannels.state_lock("p9"))
        self.assertIsNot(fastchannels.state_lock("p9"), fastchannels.state_lock("p8"))
        done = threading.Event()
        with fastchannels.state_lock("p9"):
            worker = threading.Thread(target=lambda: (fastchannels.resolve(self.provider, "2709"), done.set()))
            worker.start()
            self.assertFalse(done.wait(0.5))           # FC answered, but the write waits for the lock
            state = fastchannels.load_state("p9")
            state["owned"] = ["2728"]
            fastchannels.save_state("p9", state)
        self.assertTrue(done.wait(5))
        worker.join(5)
        state = fastchannels.load_state("p9")
        self.assertEqual(state["owned"], ["2728"])     # the other writer's change survives
        self.assertIn("2709", state["resolved"])

    def test_stream_url_uses_resolved(self):
        fastchannels.save_state("p9", {"resolved": {"2709": {"play_url": "/play/a/b.m3u8", "xmltv_id": "a.b"}}})
        self.assertEqual(providers.stream_url(self.provider, self.line, "2709"), self.fake.url + "/play/a/b.m3u8")
        self.assertEqual(self.fake.requests, [])

    def test_stream_url_resolves_when_missing(self):
        self.fake.json(self.PATH, "fc_preview_aetv.json")
        url = providers.stream_url(self.provider, self.line, "2709")
        self.assertEqual(url, self.fake.url + "/play/aenetworks_tve/aetv.m3u8")
        self.assertEqual(len(self.previews()), 1)

    def test_stream_url_raises_when_fc_down(self):
        self.fake.set(self.PATH, (500, {}, b"boom"))
        with self.assertRaises(ProviderError):
            providers.stream_url(self.provider, self.line, "2709")

    def test_stream_url_waits_on_fc_only_briefly(self):
        """A tune or backup lookup of an unresolved channel never holds the engine's 5 s read of its backups."""
        import time
        self.fake.json(self.PATH, "fc_preview_aetv.json")
        self.fake.delays[self.PATH] = 6
        started = time.monotonic()
        with self.assertRaises(ProviderError):
            providers.stream_url(self.provider, self.line, "2709")
        self.assertLess(time.monotonic() - started, fastchannels.TUNE_DEADLINE + 1)

    def test_stream_url_leaves_a_down_fc_alone_for_a_while(self):
        self.fake.set(self.PATH, (500, {}, b"boom"))
        with self.assertRaises(ProviderError):
            providers.stream_url(self.provider, self.line, "2709")
        asked = len(self.fake.requests)
        with self.assertRaises(ProviderError):
            providers.stream_url(self.provider, self.line, "2728")
        self.assertEqual(len(self.fake.requests), asked)         # the second stream did not ask FC again
        fastchannels._down["p9"] = 0                           # the pause is over
        self.fake.json(self.PATH, "fc_preview_aetv.json")
        self.assertTrue(providers.stream_url(self.provider, self.line, "2709").endswith("/aetv.m3u8"))

    def test_one_channel_fc_does_not_have_leaves_the_others_asked(self):
        self.fake.set(self.PATH, (404, {}, b"gone"))
        with self.assertRaises(ProviderError):
            providers.stream_url(self.provider, self.line, "2709")
        self.assertEqual(fastchannels._down, {})

    def test_service_errors_pause_uncached_tunes(self):
        for status in (401, 403, 408, 429):
            fastchannels._down.clear()
            self.fake.set(self.PATH, (status, {}, b"unavailable"))
            with self.assertRaises(ProviderError):
                providers.stream_url(self.provider, self.line, "2709")
            self.assertIn(str(self.provider["id"]), fastchannels._down, status)

    def test_stream_url_raises_without_play_url(self):
        self.fake.set(self.PATH, (200, {"Content-Type": "application/json"}, b'{"channel": {}}'))
        with self.assertRaises(ProviderError):
            providers.stream_url(self.provider, self.line, "2709")

    def test_xmltv_url(self):
        provider = dict(self.provider, server="http://fc/")
        self.assertEqual(providers.xmltv_url(provider), "http://fc/feeds/default/native/epg.xml")

    def test_stream_format_is_hls(self):
        self.assertEqual(providers.stream_format(self.provider, {"stream_id": "2709", "format": "hls", "url": ""}),
                         "hls")
        self.assertEqual(providers.stream_format(self.provider, {"stream_id": "2709", "url": ""}), "hls")
        self.assertEqual(providers.stream_format(self.provider, {"url": "http://fc/preview/2709.ts"}), "hls")
        # A bridge playlist can mix HLS and Charon's MPEG-TS entries.
        self.assertEqual(providers.stream_format(self.provider, {"stream_id": "2709", "format": "ts", "url": ""}),
                         "ts")
        self.assertEqual(providers.stream_format(self.provider,
                                                 {"url": "http://fc:5523/play/charon/2709.ts?src=a&scid=1"}),
                         "ts")


class OrderTests(ApiTestCase):
    """Auto-match pairs by Gracenote station and puts FastChannels ahead of IPTV; hand order is kept."""

    def providers(self):
        self.request("POST", "/api/providers", FC)
        iptv = self.add_provider()
        return "p1", iptv["id"]

    def channel(self, streams, guide=None):
        body = {"name": "A&E", "streams": streams}
        status, ch, _ = self.request("POST", "/api/channels", body)
        self.assertEqual(status, 200, ch)
        if guide:
            self.store.update(lambda cfg: cfg["channels"][0]["guide"].update(guide))
        return ch["id"]

    def ids(self):
        return [(s["provider"], s["stream_id"]) for s in self.store.get()["channels"][0]["streams"]]

    def test_station_match_suggested(self):
        from app import backups
        channel = {"name": "Something Else", "streams": [{"provider": "p2", "stream_id": "1"}],
                   "guide": {"mode": "gracenote", "station_id": "12345"}}
        catalogs = {"p1": {"streams": [
            {"stream_id": "2709", "name": "A&E", "station_id": "12345"},
            {"stream_id": "9", "name": "Other", "station_id": "999"},
            {"stream_id": "8", "name": "No Station", "station_id": ""}]}}
        got = backups.suggest(channel, catalogs)
        self.assertEqual([(g["provider"], g["stream_id"], g["reason"], g["sure"], g["score"]) for g in got],
                         [("p1", "2709", "same Gracenote station", True, backups._score("same call sign X", None, backups.describe("A&E")["q"]))])
        channel["guide"]["station_id"] = ""
        self.assertEqual([g for g in backups.suggest(channel, catalogs) if g["reason"] == "same Gracenote station"], [])

    def test_by_priority_helper(self):
        from app import backups
        rank = {"hd": 0, "fc": 1, "ip": 2}
        ref = lambda p, i: {"provider": p, "stream_id": i}
        added = lambda *refs: {(r["provider"], r["stream_id"]) for r in refs}
        # A local match goes ahead of everything, an FC one between local and IPTV.
        streams = [ref("ip", "1"), ref("fc", "2"), ref("hd", "3")]
        self.assertEqual(backups.by_priority(streams, rank, added(ref("fc", "2"), ref("hd", "3"))),
                         [ref("hd", "3"), ref("fc", "2"), ref("ip", "1")])
        # Existing refs keep a hand order; an added ref of equal or lower priority goes after them.
        streams = [ref("ip", "1"), ref("fc", "2"), ref("ip", "4")]
        self.assertEqual(backups.by_priority(streams, rank, added(ref("ip", "4"))), streams)
        # A provider missing from the rank sorts last.
        streams = [ref("zz", "9"), ref("ip", "1")]
        self.assertEqual(backups.by_priority(streams, rank, added(ref("ip", "1"))), [ref("ip", "1"), ref("zz", "9")])

    def test_apply_follows_provider_priority(self):
        fc, iptv = self.providers()
        status, r, _ = self.request("POST", "/api/providers/reorder", {"ids": [iptv, fc]})
        self.assertEqual((status, r), (200, {"order": [iptv, fc]}))
        cid = self.channel([{"provider": fc, "stream_id": "2709"}])
        status, r, _ = self.request("POST", "/api/channels/apply", {"channels": [
            {"id": cid, "add_streams": [{"provider": iptv, "stream_id": "1"}]}]})
        self.assertEqual(status, 200, r)
        self.assertEqual(self.ids(), [(iptv, "1"), (fc, "2709")])

    def test_provider_reorder_validates(self):
        fc, iptv = self.providers()
        self.assertEqual(self.request("POST", "/api/providers/reorder", {"ids": [fc, fc]})[0], 400)
        self.assertEqual(self.request("POST", "/api/providers/reorder", {"ids": ["nope"]})[0], 404)
        # A partial list reorders only those listed, in the places they hold.
        self.assertEqual(self.request("POST", "/api/providers/reorder", {"ids": [fc]})[1], {"order": [fc, iptv]})

    def test_apply_inserts_fc_ahead_of_iptv(self):
        fc, iptv = self.providers()
        cid = self.channel([{"provider": iptv, "stream_id": "1"}])
        status, r, _ = self.request("POST", "/api/channels/apply", {"channels": [
            {"id": cid, "add_streams": [{"provider": fc, "stream_id": "2709"}]}]})
        self.assertEqual(status, 200, r)
        self.assertEqual(self.ids(), [(fc, "2709"), (iptv, "1")])

    def test_apply_puts_the_channels_own_fastchannels_group_first(self):
        from app.providers import catalog
        fc, iptv = self.providers()
        streams = ([{"stream_id": "f-acc", "name": "ACC Network", "group": "Fubo TV"},
                    {"stream_id": "d-acc", "name": "ACC Network", "group": "DirecTV"},
                    {"stream_id": "e-acc", "name": "ACC Network", "group": "ESPN"}]
                   + [{"stream_id": "f%d" % i, "name": "Filler %d" % i, "group": "Fubo TV"} for i in range(4)]
                   + [{"stream_id": "d%d" % i, "name": "Filler %d" % i, "group": "DirecTV"} for i in range(2)])
        os.makedirs(os.path.dirname(catalog.cache_path(fc)), exist_ok=True)
        with open(catalog.cache_path(fc), "w", encoding="utf-8") as f:
            json.dump({"groups": ["DirecTV", "ESPN", "Fubo TV"], "streams": streams}, f)
        self.store.update(lambda cfg: cfg["providers"][0].update(groups=["Fubo TV", "DirecTV", "ESPN"]))
        cid = self.channel([{"provider": iptv, "stream_id": "1"}])
        status, r, _ = self.request("POST", "/api/channels/apply", {"channels": [{"id": cid, "add_streams": [
            {"provider": fc, "stream_id": sid} for sid in ("d-acc", "f-acc", "e-acc")]}]})
        self.assertEqual(status, 200, r)
        # ESPN is the smallest group with the channel; the others follow the order of the selected groups.
        self.assertEqual(self.ids(), [(fc, "e-acc"), (fc, "f-acc"), (fc, "d-acc"), (iptv, "1")])
        # A FastChannels stream the channel already had moves too, a disabled one and other providers' do not.
        self.store.update(lambda cfg: cfg["channels"][0].update(streams=[
            {"provider": fc, "stream_id": "d-acc", "disabled": True}, {"provider": fc, "stream_id": "f-acc"},
            {"provider": iptv, "stream_id": "1"}]))
        status, r, _ = self.request("POST", "/api/channels/apply", {"channels": [{"id": cid, "add_streams": [
            {"provider": fc, "stream_id": "e-acc"}]}]})
        self.assertEqual(status, 200, r)
        self.assertEqual(self.ids(), [(fc, "d-acc"), (fc, "e-acc"), (fc, "f-acc"), (iptv, "1")])
        # The Groups dialog lists the selected groups first, in that order.
        status, r, _ = self.request("GET", "/api/providers/%s/groups" % fc)
        self.assertEqual([g["name"] for g in r["groups"]], ["Fubo TV", "DirecTV", "ESPN"])

    def test_apply_appends_iptv_after_fc(self):
        fc, iptv = self.providers()
        cid = self.channel([{"provider": fc, "stream_id": "2709"}])
        status, r, _ = self.request("POST", "/api/channels/apply", {"channels": [
            {"id": cid, "add_streams": [{"provider": iptv, "stream_id": "1"}]}]})
        self.assertEqual(status, 200, r)
        self.assertEqual(self.ids(), [(fc, "2709"), (iptv, "1")])

    def test_hand_order_kept(self):
        fc, iptv = self.providers()
        cid = self.channel([{"provider": fc, "stream_id": "2709"}, {"provider": iptv, "stream_id": "1"}])
        status, r, _ = self.request("POST", "/api/channels/%s/streams" % cid, {"mode": "order", "streams": [
            {"provider": iptv, "stream_id": "1"}, {"provider": fc, "stream_id": "2709"}]})
        self.assertEqual(status, 200, r)
        self.assertEqual(self.ids(), [(iptv, "1"), (fc, "2709")])

    def test_apply_keeps_hand_order_and_appends_new_iptv(self):
        # Only the streams being added are sorted FC first: a hand order [iptv_a, fc] stays, iptv_b goes last.
        fc, iptv = self.providers()
        cid = self.channel([{"provider": iptv, "stream_id": "1"}, {"provider": fc, "stream_id": "2709"}])
        status, r, _ = self.request("POST", "/api/channels/apply", {"channels": [
            {"id": cid, "add_streams": [{"provider": iptv, "stream_id": "2"}]}]})
        self.assertEqual(status, 200, r)
        self.assertEqual(self.ids(), [(iptv, "1"), (fc, "2709"), (iptv, "2")])

    def test_new_channel_from_fc_gets_station(self):
        from app import server
        fields = server.channel_fields_from_stream("p1", {"stream_id": "2709", "name": "A&E", "tvg_id": "a.b",
                                                         "station_id": "12345"})
        self.assertEqual(fields["guide"], {"mode": "gracenote", "station_id": "12345", "xmltv_id": "",
                                           "xmltv_provider": ""})
        plain = server.channel_fields_from_stream("p2", {"stream_id": "1", "name": "CNN", "tvg_id": "cnn.us"})
        self.assertEqual(plain["guide"]["xmltv_id"], "cnn.us")
        # A bridged FC stream: the hint is fc_tvg (the feed's id), never a preview-resolved
        # tvg-id the feed does not name — and empty fc_tvg (feed down) seeds no hint at all.
        bridged = server.channel_fields_from_stream("p9", {"stream_id": "77", "name": "&TV",
                                                           "tvg_id": "preview.tv", "fc_tvg": "fc.andtv"})
        self.assertEqual(bridged["guide"]["xmltv_id"], "fc.andtv")
        down = server.channel_fields_from_stream("p9", {"stream_id": "77", "name": "&TV",
                                                        "tvg_id": "preview.tv", "fc_tvg": ""})
        self.assertEqual(down["guide"]["xmltv_id"], "")


class DrmMarkTests(unittest.TestCase):
    """A channel coax's engine found DRM-protected reads as FC's own DRM flag until the mark lapses or is cleared."""
    PATH = ResolveTests.PATH
    setUp, tearDown, previews = ResolveTests.setUp, ResolveTests.tearDown, ResolveTests.previews

    def channels(self, *ids):
        body = {"pages": 1, "channels": [{"id": i, "name": "ch%d" % i, "is_active": True, "review_state": "approved",
                                          "stream_type": "hls"} for i in ids]}
        self.fake.set("/api/channels", (200, {"Content-Type": "application/json"}, json.dumps(body).encode()))

    def test_marked_channel_leaves_catalog_at_the_next_refresh(self):
        self.channels(1, 2, 3)
        state = fastchannels.load_state("p9")
        state["in_use"] = ["2"]
        fastchannels.save_state("p9", state)
        fastchannels.mark_drm(self.provider, "1")
        fastchannels.mark_drm(self.provider, "2")
        fastchannels.mark_drm(self.provider, "2")      # once only
        self.assertEqual(sorted(fastchannels.load_state("p9")["drm"]), ["1", "2"])
        with self.assertLogs("coax.providers", "WARNING"):     # this fake has no sources or feed: names only
            streams = {s["stream_id"]: s for s in fastchannels.fetch_catalog(self.provider)["streams"]}
        self.assertNotIn("1", streams)                          # unused: left out
        self.assertEqual(streams["2"]["fc_state"], "DRM, no bridge")   # used: listed with the reason
        self.assertEqual(streams["3"]["fc_state"], "")

    def test_list_channels_reads_the_mark_as_fc_drm(self):
        self.channels(1, 2)
        fastchannels.mark_drm(self.provider, "1")
        got = {str(c["id"]): c for c in fastchannels.list_channels(self.provider)}
        self.assertEqual(fastchannels.drm(got["1"]), "no bridge")
        self.assertEqual(fastchannels.channel_state(got["1"]), "DRM, no bridge")
        self.assertEqual(fastchannels.channel_state(got["2"]), "")

    def test_mark_lapses_after_a_week_and_unmark_clears_it(self):
        self.channels(1, 2)
        fastchannels.mark_drm(self.provider, "1")
        fastchannels.mark_drm(self.provider, "2")
        state = fastchannels.load_state("p9")
        state["drm"]["1"] -= fastchannels.DRM_FOR + 1
        fastchannels.save_state("p9", state)
        self.assertTrue(fastchannels.unmark_drm(self.provider, "2"))
        self.assertFalse(fastchannels.unmark_drm(self.provider, "2"))
        self.assertEqual([fastchannels.channel_state(c) for c in fastchannels.list_channels(self.provider)], ["", ""])
        fastchannels.mark_drm(self.provider, "1")               # still DRM at its next tune: marked again
        self.assertEqual(fastchannels.drm_marks(fastchannels.load_state("p9")), {"1"})

    def test_a_late_mark_loses_to_an_unblock_and_to_another_server(self):
        self.channels(1, 2)
        seen = fastchannels.unmarks(self.provider, "1")          # the engine found it DRM
        fastchannels.unmark_drm(self.provider, "1")              # the user unblocked before the mark was written
        self.assertIsNone(fastchannels.mark_drm(self.provider, "1", seen))   # no "no bridge plays it": not blocked again
        self.assertEqual(fastchannels.drm_marks(fastchannels.load_state("p9")), set())
        fastchannels.mark_drm(self.provider, "1", fastchannels.unmarks(self.provider, "1"))   # found again: kept
        self.assertEqual(fastchannels.drm_marks(fastchannels.load_state("p9")), {"1"})
        seen = fastchannels.unmarks(self.provider, "2")          # found on the old server
        fastchannels.new_server("p9")                            # the provider was pointed at another server
        fastchannels.mark_drm(self.provider, "2", seen)
        self.assertNotIn("2", fastchannels.drm_marks(fastchannels.load_state("p9")))
        fastchannels.mark_drm(self.provider, "2", fastchannels.unmarks(self.provider, "2"))   # found on the new one
        self.assertIn("2", fastchannels.drm_marks(fastchannels.load_state("p9")))

    def test_a_resolve_begun_before_a_server_change_keeps_nothing(self):
        self.fake.json(self.PATH, "fc_preview_aetv.json")
        gen = fastchannels.resets("p9")
        with fastchannels.state_lock("p9"):
            fastchannels.new_server("p9")
        fastchannels.resolve(self.provider, "2709", gen=gen)
        self.assertNotIn("2709", fastchannels.load_state("p9")["resolved"])
        fastchannels.resolve(self.provider, "2709", gen=fastchannels.resets("p9"))
        self.assertIn("2709", fastchannels.load_state("p9")["resolved"])

    def test_a_marked_channel_still_resolves(self):
        """Playing it is the engine's and Smart Standby's call: a mark never refuses an address (it logged on every
        backup-list read)."""
        self.fake.json(self.PATH, "fc_preview_aetv.json")
        fastchannels.mark_drm(self.provider, "2709")
        self.assertTrue(fastchannels.stream_url(self.provider, "2709").endswith("/play/aenetworks_tve/aetv.m3u8"))


if __name__ == "__main__":
    unittest.main()
