"""Tests for app.channels_dvr against a fake Channels DVR server on localhost."""

import json
import os as _os

_os.environ.setdefault("COAX_SKIP_URL_CHECK", "1")
import os
import shutil
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer

from app import channels_dvr as dvr
from app import config as configmod
from app import server as servermod
from app.guide import events, output


class FakeDvr:
    """Records every request. Sources live in self.sources; /dvr/lineups maps device ids to lineup ids."""

    def __init__(self):
        self.requests = []
        self.sources = {}
        self.lineups = {}
        self.fail = None          # status code to answer every request with
        self.collections = []     # Channel collections
        self.collections_fail = None
        self.device_channels = {}  # device id -> [answer, ...] of /devices/<id>/channels, the last one repeated
        self.device_guide = {}     # device id -> rows of /devices/<id>/guide
        self.jobs = []             # recording jobs: POST /dvr/jobs/new adds one with an ID, DELETE removes it
        self.padding = {"start": "10", "end": "30"}   # GET /dvr's default padding, strings as Channels DVR sends
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                fake.requests.append((method, self.path, body, self.headers.get("User-Agent")))
                status, data = fake.answer(method, self.path, body)
                payload = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self._handle("GET")

            def do_PUT(self):
                self._handle("PUT")

            def do_POST(self):
                self._handle("POST")

            def do_DELETE(self):
                self._handle("DELETE")

            def log_message(self, *args):
                pass

        class Server(HTTPServer):
            def server_bind(self):
                # Skip HTTPServer's getfqdn, which can stall for many seconds on macOS.
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def answer(self, method, path, body):
        if self.fail:
            return self.fail, {"error": "DVR is unhappy"}
        if method == "GET" and path == "/devices":
            return 200, getattr(self, "devices", [])
        prefix = "/providers/m3u/sources/"
        if path.startswith(prefix):
            rest = path[len(prefix):]
            if rest.endswith("/refresh") and method == "POST":
                return 200, {}
            if method == "PUT":
                self.sources[rest] = body
                # The DVR makes a lineup for the new source.
                self.lineups.setdefault("M3U-" + rest, "X-" + rest)
                return 200, body
            if method == "GET":
                if rest in self.sources:
                    return 200, self.sources[rest]
                return 404, {"error": "not found"}
        if path.startswith("/dvr/collections/channels"):
            if self.collections_fail:
                return self.collections_fail, {"error": "collections are unhappy"}
            if path == "/dvr/collections/channels" and method == "GET":
                return 200, self.collections
            if path.endswith("/new") and method == "POST":
                made = dict(body, slug=str(100 + len(self.collections)))
                self.collections.append(made)
                return 200, made
            slug = path.rsplit("/", 1)[1]
            for c in self.collections:
                if c["slug"] == slug:
                    if method == "GET":
                        return 200, c
                    if method == "PUT":
                        c.update(body)
                        return 200, c
                    if method == "DELETE":
                        self.collections.remove(c)
                        return 200, True
            return 404, False
        if path.startswith("/devices/") and method == "GET":
            device, _, what = path[len("/devices/"):].partition("/")
            if what == "channels" and device in self.device_channels:
                answers = self.device_channels[device]
                return 200, answers.pop(0) if len(answers) > 1 else answers[0]
            if what.startswith("guide?") and device in self.device_guide:
                return 200, self.device_guide[device]
        if path == "/dvr" and method == "GET":
            return 200, {"padding": self.padding}
        if path == "/dvr/jobs" and method == "GET":
            return 200, self.jobs
        if path == "/dvr/jobs/new" and method == "POST":
            job = dict(body, ID="%d-%s" % (body["Time"], body["Channels"][0]))
            self.jobs.append(job)
            return 200, job
        if path.startswith("/dvr/jobs/") and method == "DELETE":
            gone = [j for j in self.jobs if j["ID"] == path.rsplit("/", 1)[1]]
            if not gone:
                return 404, {"error": "not found"}
            self.jobs.remove(gone[0])
            return 200, True
        if path == "/dvr/lineups" and method == "GET":
            return 200, self.lineups
        if path.startswith("/dvr/lineups/") and method == "PUT":
            return 200, {}
        if path == "/dvr/guide?force=true" and method == "PUT":
            return 200, True
        return 404, {"error": "no route"}

    def calls(self):
        """(method, path) pairs, ignoring status reads."""
        return [(m, p) for m, p, _b, _ua in self.requests]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def make_config(dvr_url):
    cfg = configmod.default_config()
    cfg["server"]["base_url"] = "http://coax.test:7780"
    cfg["channels_dvr"]["url"] = dvr_url
    cfg["providers"] = [dict(configmod.default_provider(), id="p1", name="One", server="http://p1.test",
                             max_streams=3,
                             lines=[dict(configmod.default_line(), id="l1", username="u", password="pw",
                                         max_streams=2),
                                    dict(configmod.default_line(), id="l2", username="v", password="pw",
                                         max_streams=2)])]
    cfg["channels"] = [
        dict(configmod.default_channel(), id=1, uuid="u-1", number="101", name="CNN",
             streams=[{"provider": "p1", "stream_id": "1"}],
             guide={"mode": "both", "station_id": "10142", "xmltv_id": "cnn.us", "xmltv_provider": ""}),
        dict(configmod.default_channel(), id=2, uuid="u-2", number="102", name="ESPN",
             streams=[{"provider": "p1", "stream_id": "2"}],
             guide={"mode": "none", "station_id": "", "xmltv_id": "", "xmltv_provider": ""}),
    ]
    cfg["next_channel_id"] = 3
    cfg["lineups"] = [{"id": "cable", "name": "Cable", "guide": "per-channel", "channels": [1]}]
    return cfg


class DvrTestCase(unittest.TestCase):
    def setUp(self):
        self.fake = FakeDvr()
        self.tmp = tempfile.mkdtemp()
        self.store = configmod.ConfigStore(os.path.join(self.tmp, "config.json"))
        configmod.atomic_write(self.store.path, json.dumps(make_config(self.fake.url)).encode())
        self.store.load()
        self._delay = dvr.LOOKUP_DELAY
        dvr.LOOKUP_DELAY = 0

    def tearDown(self):
        dvr.LOOKUP_DELAY = self._delay
        self.fake.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


class HdhrSweepTests(DvrTestCase):
    DEVICES = [{"DeviceID": "107AD491", "FriendlyName": "HDHomeRun QUATRO", "FirmwareName": "hdhomerun5_atsc",
                "IPAddress": "192.168.1.184", "TunerCount": 4,
                "Channels": [{"GuideNumber": "2.1", "GuideName": "KTVU-HD", "Enabled": 1},
                             {"GuideNumber": "2.2", "GuideName": "FOXWX", "Hidden": 1, "Enabled": 0}]}]

    def test_creates_managed_provider_from_dvr_devices(self):
        self.fake.devices = self.DEVICES
        dvr.sync_hdhr_provider(self.store, self.store.get())
        p = next(p for p in self.store.get()["providers"] if p["id"] == dvr.HDHR_PROVIDER_ID)
        self.assertEqual((p["type"], p["server"], p["format"], p["groups"], len(p["lines"])),
                         ("dvrhdhr", self.fake.url, "ts", ["HDHomeRun"], 1))
        n = len(self.store.get()["providers"])
        dvr.sync_hdhr_provider(self.store, self.store.get())   # idempotent
        self.assertEqual(len(self.store.get()["providers"]), n)

    def test_no_tuners_no_provider(self):
        self.fake.devices = []
        dvr.sync_hdhr_provider(self.store, self.store.get())
        self.assertFalse(any(p["id"] == dvr.HDHR_PROVIDER_ID for p in self.store.get()["providers"]))

    def test_dvr_error_never_raises(self):
        self.fake.fail = 500
        dvr.sync_hdhr_provider(self.store, self.store.get())

    def test_follows_the_dvr_url(self):
        self.fake.devices = self.DEVICES
        dvr.sync_hdhr_provider(self.store, self.store.get())
        # the DVR URL changed in Settings: the stored provider still points at the old address, the
        # live DVR (fake) answers /devices at the current one
        def stale(c):
            next(p for p in c["providers"] if p["id"] == dvr.HDHR_PROVIDER_ID)["server"] = "http://old-dvr:8089"
        self.store.update(stale)
        dvr.sync_hdhr_provider(self.store, self.store.get())
        p = next(p for p in self.store.get()["providers"] if p["id"] == dvr.HDHR_PROVIDER_ID)
        self.assertEqual(p["server"], self.fake.url)


class AddTests(DvrTestCase):
    def add(self, **opts):
        return dvr.add_or_update(self.store, "cable", opts)

    def test_source_key(self):
        self.assertEqual(dvr.source_key("my-cable_1"), "coaxmycable1")
        self.assertEqual(dvr.source_key("my-cable_1", "hls"), "coaxmycable1hls")

    def split_config(self):
        """make_config plus a bridge-HLS channel in the cable lineup, with direct_hls on (split)."""
        cfg = make_config(self.fake.url)
        cfg["providers"].append(dict(configmod.default_provider(), id="fc", name="FastChannels", type="fastchannels",
                                     server="http://fc.test:5523",
                                     lines=[dict(configmod.default_line(), id="l1", name="Default", max_streams=0)]))
        cfg["channels"].append(
            dict(configmod.default_channel(), id=3, uuid="u-3", number="103", name="Bridge One",
                 streams=[{"provider": "fc", "stream_id": "x1", "format": "hls",
                           "url": "http://192.168.1.60:8765/fc/hbomax/channel-x/playlist.m3u8"}],
                 guide={"mode": "none", "station_id": "", "xmltv_id": "", "xmltv_provider": ""}))
        cfg["lineups"][0]["channels"] = [1, 3]
        cfg["lineups"][0]["direct_hls"] = True
        configmod.atomic_write(self.store.path, json.dumps(cfg).encode())
        self.store.load()

    def test_split_lineup_adds_both_sources(self):
        self.split_config()
        result = self.add(guide="xmltv")
        ts = self.fake.sources["coaxcable"]
        hls = self.fake.sources["coaxcablehls"]
        self.assertEqual((ts["type"], ts["url"]), ("MPEG-TS", "http://coax.test:7780/output/m3u/cable.m3u"))
        self.assertEqual((hls["type"], hls["url"]),
                         ("HLS", "http://coax.test:7780/output/m3u/cable-hls.m3u"))
        self.assertEqual(hls["name"], "coax Cable (HLS)")
        self.assertEqual(result["hls"]["key"], "coaxcablehls")
        calls = self.fake.calls()
        self.assertIn(("POST", "/providers/m3u/sources/coaxcablehls/refresh"), calls)
        self.assertIn(("PUT", "/dvr/lineups/X-coaxcablehls"), calls)

    def test_a_split_lineup_does_not_overwrite_a_colliding_lineup_source(self):
        # Rounds 30-31: cable-hls (TS) already holds coaxcablehls; when cable later becomes
        # split, its HLS part would PUT to the same key. The write is refused, source untouched.
        self.split_config()
        self.store.update(lambda c: c["lineups"][0].update(channels=[1]))   # TS-only for now: not split

        def add_lineup(c):
            c["lineups"].append({"id": "cable-hls", "name": "Cable HLS", "guide": "per-channel",
                                 "channels": [1], "enabled": True})
        self.store.update(add_lineup)
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable-hls", {"guide": "xmltv"})
        before = dict(self.fake.sources["coaxcablehls"])
        self.assertIn("cable-hls", before["url"])
        self.store.update(lambda c: c["lineups"][0].update(channels=[1, 3]))   # cable becomes split
        with self.assertRaises(dvr.DvrError) as raised:
            syncer.add("cable", {"guide": "xmltv"})
        self.assertIn("share Channels DVR source", raised.exception.message)
        # Round 33: refused before any write: 400 (a coax setup problem), guide unchanged, no TS source.
        self.assertEqual(raised.exception.status, 400)
        self.assertEqual(next(l for l in self.store.get()["lineups"] if l["id"] == "cable").get("guide"),
                         "per-channel")
        self.assertNotIn("coaxcable", self.fake.sources)
        self.assertEqual(self.fake.sources["coaxcablehls"]["url"], before["url"])

    def test_sync_refuses_the_colliding_part_without_touching_the_other_source(self):
        # Round 32: driven through sync_all (not Add): cable becomes split after cable-hls
        # already owns coaxcablehls; its TS part still lands, the HLS write is refused.
        self.split_config()
        self.store.update(lambda c: c["lineups"][0].update(channels=[1]))   # cable TS-only for now

        def add_lineup(c):
            c["lineups"].append({"id": "cable-hls", "name": "Cable HLS", "guide": "per-channel",
                                 "channels": [1], "enabled": True})
        self.store.update(add_lineup)
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable-hls", {"guide": "xmltv"})
        syncer.add("cable", {"guide": "xmltv"})
        before = dict(self.fake.sources["coaxcablehls"])
        marker = len(self.fake.calls())
        self.store.update(lambda c: c["lineups"][0].update(channels=[1, 3]))   # cable becomes split
        syncer.sync_all(tick=True)
        result = syncer.last_result("cable")
        self.assertFalse(result["ok"])
        self.assertIn("share Channels DVR source", result["error"])
        self.assertEqual(self.fake.sources["coaxcablehls"]["url"], before["url"])
        calls_after = self.fake.calls()[marker:]
        self.assertIn(("PUT", "/providers/m3u/sources/coaxcable"), calls_after)   # TS part landed...
        self.assertIn(("POST", "/providers/m3u/sources/coaxcable/refresh"), calls_after)   # ...and was reloaded
        self.assertNotIn(("PUT", "/providers/m3u/sources/coaxcablehls"), calls_after)
        marker2 = len(self.fake.calls())
        syncer.sync_all(tick=True)   # the refusal recorded, baseline advanced: no re-PUT next pass
        self.assertNotIn(("PUT", "/providers/m3u/sources/coaxcable"), self.fake.calls()[marker2:])
        # Rounds 34-37: once the clash clears (owner lineup deleted), the refused part is
        # rewritten and reloaded — even across a Syncer restart (the record persists in the
        # guide-state file) — and a guide download that fails keeps it owed for the next pass.
        syncer2 = dvr.Syncer(self.store, start=False)
        self.store.update(lambda c: c.update(lineups=[l for l in c["lineups"] if l["id"] != "cable-hls"]))
        marker3 = len(self.fake.calls())
        guide_calls = []

        def flaky_guide(*a, **k):
            guide_calls.append(k.get("stations"))
            return "" if len(guide_calls) == 1 else True   # first retry: DVR has no lineup for it yet

        with mock.patch.object(dvr, "download_guide", side_effect=flaky_guide):
            syncer2.sync_all(tick=True)
            # Round 40: an empty guide answer keeps the part owed (marker + held numbers stay).
            self.assertIn("hls", syncer2._refused.get("cable", set()))
            marker_mid = len(self.fake.calls())
            syncer2.sync_all(tick=True)
        self.assertTrue(any(guide_calls))   # the retry downloads with stations=True
        # Round 38: the retry pass re-PUTs and re-reloads the part (not just the guide download).
        calls_second = self.fake.calls()[marker_mid:]
        self.assertIn(("PUT", "/providers/m3u/sources/coaxcablehls"), calls_second)
        self.assertIn(("POST", "/providers/m3u/sources/coaxcablehls/refresh"), calls_second)
        result = syncer2.last_result("cable")
        self.assertTrue(result["ok"])
        self.assertEqual(len(guide_calls), 2)
        self.assertIn(("PUT", "/providers/m3u/sources/coaxcablehls"), self.fake.calls()[marker3:])
        self.assertIn(("POST", "/providers/m3u/sources/coaxcablehls/refresh"), self.fake.calls()[marker3:])
        # Rewritten as cable's HLS part (its TS url would read MPEG-TS, and is a
        # different string only by coincidence of naming, so type is the discriminating check).
        self.assertEqual(self.fake.sources["coaxcablehls"]["type"], "HLS")

    def test_sync_refuses_a_colliding_ts_part_and_its_guide_download(self):
        # Round 34: "cable" and "ca-ble" strip to the same TS source key. With both previously
        # synced, a channel change on cable refuses its TS reload and guide download (no write
        # to the shared key), and the result does not claim a reload happened.
        self.split_config()
        self.store.update(lambda c: c["lineups"][0].update(channels=[1]))
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable", {"guide": "xmltv"})   # cable synced before the collision existed

        def add_lineup(c):
            c["lineups"].insert(0, {"id": "ca-ble", "name": "Ca Ble", "guide": "per-channel",
                                    "channels": [1], "enabled": True})   # earlier in cfg: it owns the shared TS key
        self.store.update(add_lineup)
        syncer.mark_synced("ca-ble")
        marker = len(self.fake.calls())

        def break_cable(c):
            ch = next(x for x in c["channels"] if x["id"] == 1)
            ch["name"] = "Cable One Renamed"
            ch["guide"]["station_id"] = "999"
        self.store.update(break_cable)
        syncer.sync_all(tick=True)
        result = syncer.last_result("cable")
        self.assertFalse(result["ok"])
        self.assertIn("share Channels DVR source", result["error"])
        self.assertFalse(result.get("refreshed"))
        calls_after = self.fake.calls()[marker:]
        self.assertNotIn(("POST", "/providers/m3u/sources/coaxcable/refresh"), calls_after)
        self.assertFalse(any(path.startswith("/dvr/lineups/") for _m, path in calls_after))
        # Round 36: once the clash clears (ca-ble deleted), cable's refused TS part is written,
        # reloaded and its skipped guide downloaded on the next pass.
        self.store.update(lambda c: c.update(lineups=[l for l in c["lineups"] if l["id"] != "ca-ble"]))
        marker2 = len(self.fake.calls())
        syncer.sync_all(tick=True)
        self.assertTrue(syncer.last_result("cable")["ok"])
        calls2 = self.fake.calls()[marker2:]
        self.assertIn(("PUT", "/providers/m3u/sources/coaxcable"), calls2)
        self.assertIn(("POST", "/providers/m3u/sources/coaxcable/refresh"), calls2)
        self.assertTrue(any(path.startswith("/dvr/lineups/") and "coaxcable" in path
                            for _m, path in calls2))

    def test_automatic_sync_records_the_hls_key_it_writes(self):
        # Round 43: a split lineup added before hls_key existed records it when automatic
        # sync next writes/reloads the HLS part (the view's retired-part claim needs it).
        self.split_config()
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable", {"guide": "xmltv"})
        self.store.update(lambda c: next(l for l in c["lineups"] if l["id"] == "cable")["dvr"].pop("hls_key", None))
        syncer.mark_synced("cable")
        self.store.update(lambda c: next(x for x in c["channels"] if x["id"] == 3).update(name="Bridge Renamed"))
        syncer.sync_all(tick=True)
        self.assertEqual(next(l for l in self.store.get()["lineups"] if l["id"] == "cable")["dvr"].get("hls_key"),
                         "M3U-coaxcablehls")

    def test_held_renumber_survives_a_part_migration_and_restart(self):
        # Round 45: channel 3 migrates HLS->TS while renumbering 103->104, and cable's TS
        # part is refused (earlier ca-ble owns the shared key). The held record selects the
        # channel by its NEW part with its OLD number; after a restart, clearing the clash
        # lands the retry and force-refreshes the guide for the held move.
        self.split_config()
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable", {"guide": "xmltv"})   # split, synced: coax-3 = 103 on the HLS part

        def add_lineup(c):
            c["lineups"].insert(0, {"id": "ca-ble", "name": "Ca Ble", "guide": "per-channel",
                                    "channels": [1], "enabled": True,
                                    "dvr": {"key": "coaxcable", "name": "Ca Ble", "limit": "6",
                                            "numbering": "", "start_number": "", "logos": ""}})
        self.store.update(add_lineup)
        syncer.mark_synced("ca-ble")

        def migrate(c):
            ch = next(x for x in c["channels"] if x["id"] == 3)
            ch["streams"] = [{"provider": "p1", "stream_id": "3"}]   # now a TS stream
            ch["number"] = "104"
        self.store.update(migrate)
        marker = len(self.fake.calls())
        syncer.sync_all(tick=True)
        self.assertIn("ts", syncer._refused.get("cable", set()))
        self.assertEqual(syncer._held_numbers["cable"]["ts"].get("coax-3"), "103")
        self.assertNotIn(("PUT", "/dvr/guide?force=true"), self.fake.calls()[marker:])
        syncer2 = dvr.Syncer(self.store, start=False)   # restart: held record reloads
        self.assertEqual(syncer2._held_numbers["cable"]["ts"].get("coax-3"), "103")
        self.store.update(lambda c: c.update(lineups=[l for l in c["lineups"] if l["id"] != "ca-ble"]))
        marker = len(self.fake.calls())
        syncer2.sync_all(tick=True)
        self.assertTrue(syncer2.last_result("cable")["ok"])
        self.assertIn(("PUT", "/dvr/guide?force=true"), self.fake.calls()[marker:])
        self.assertNotIn("cable", syncer2._held_numbers)

    def test_channel_migrating_into_an_already_refused_part_is_held(self):
        # Round 46: cable's TS part is refused on one pass (held: coax-1 only); channel 3 then
        # migrates HLS->TS and renumbers while still refused. Its old number is held on that
        # later pass (its old part was applied), so the retry force-refreshes the guide.
        self.split_config()
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable", {"guide": "xmltv"})

        def add_lineup(c):
            c["lineups"].insert(0, {"id": "ca-ble", "name": "Ca Ble", "guide": "per-channel",
                                    "channels": [1], "enabled": True,
                                    "dvr": {"key": "coaxcable", "name": "Ca Ble", "limit": "6",
                                            "numbering": "", "start_number": "", "logos": ""}})
        self.store.update(add_lineup)
        syncer.mark_synced("ca-ble")
        self.store.update(lambda c: next(x for x in c["channels"] if x["id"] == 1).update(name="CNN Renamed"))
        syncer.sync_all(tick=True)
        self.assertEqual(syncer._held_numbers["cable"]["ts"], {"coax-1": "101"})

        def migrate(c):
            ch = next(x for x in c["channels"] if x["id"] == 3)
            ch["streams"] = [{"provider": "p1", "stream_id": "3"}]   # HLS -> TS
            ch["number"] = "104"
        self.store.update(migrate)
        syncer.sync_all(tick=True)
        self.assertIn("ts", syncer._refused.get("cable", set()))
        self.assertEqual(syncer._held_numbers["cable"]["ts"].get("coax-3"), "103")
        self.store.update(lambda c: c.update(lineups=[l for l in c["lineups"] if l["id"] != "ca-ble"]))
        marker = len(self.fake.calls())
        syncer.sync_all(tick=True)
        self.assertTrue(syncer.last_result("cable")["ok"])
        self.assertIn(("PUT", "/dvr/guide?force=true"), self.fake.calls()[marker:])

    def test_refreshed_reports_a_completed_ts_refresh_when_hls_fails(self):
        # Round 46: the public refreshed flag counts completed refreshes even when a later
        # part fails (it is recomputed where the result is stored, after the except blocks).
        self.split_config()
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable", {"guide": "xmltv"})
        syncer.mark_synced("cable")
        self.store.update(lambda c: next(x for x in c["channels"] if x["id"] == 3).update(name="Bridge Renamed"))

        real_refresh = dvr.refresh_source

        def flaky_hls(cfg, lineup_id, part="ts"):
            if part == "hls":
                raise dvr.DvrError("hls refresh timed out")
            return real_refresh(cfg, lineup_id, part)

        with mock.patch.object(dvr, "refresh_source", side_effect=flaky_hls):
            syncer.sync_all(tick=True)
        result = syncer.last_result("cable")
        self.assertFalse(result["ok"])
        self.assertTrue(result.get("refreshed"))   # the TS reload completed

    def test_a_timed_out_refresh_counts_as_attempted_not_completed(self):
        # Round 45: a refresh whose response is lost still invalidates cached DVR state
        # (the push hook fires) but the public refreshed flag counts only completed refreshes.
        pushed = []
        syncer = dvr.Syncer(self.store, start=False, on_pushed=lambda: pushed.append(1))
        syncer.add("cable", {"guide": "xmltv"})
        syncer.mark_synced("cable")
        pushed.clear()
        self.store.update(lambda c: next(x for x in c["channels"] if x["id"] == 1).update(name="CNN Renamed"))
        with mock.patch.object(dvr, "refresh_source", side_effect=dvr.DvrError("refresh timed out")):
            syncer.sync_all(tick=True)
        self.assertTrue(pushed)   # attempted: the cached Devices answer is dropped
        result = syncer.last_result("cable")
        self.assertFalse(result["ok"])
        self.assertFalse(result.get("refreshed"))   # not completed: not reported as refreshed
        self.assertNotIn("_attempted_ts", result)   # internal flags never reach the stored result

    def test_strip_equal_split_lineups_resolve_the_hls_key_by_config_order(self):
        # Round 42: two split lineups whose ids strip to the same key ("ca-ble"/"cable")
        # share both part keys; the earlier lineup keeps TS and HLS, the later is refused
        # on both — never both refused (the HLS part must land for the owner).
        self.split_config()
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable", {"guide": "xmltv"})   # cable synced split before the collision existed

        def add_lineup(c):
            c["lineups"].insert(0, {"id": "ca-ble", "name": "Ca Ble", "guide": "per-channel",
                                    "channels": [1, 3], "enabled": True, "direct_hls": True,
                                    "dvr": {"key": "coaxcable", "name": "Ca Ble", "limit": "6",
                                            "numbering": "", "start_number": "", "logos": ""}})
        self.store.update(add_lineup)
        cfg = self.store.get()
        ca_ble = next(l for l in cfg["lineups"] if l["id"] == "ca-ble")
        cable = next(l for l in cfg["lineups"] if l["id"] == "cable")
        self.assertIsNone(dvr.part_source_clash(cfg, ca_ble, "hls"))
        self.assertIsNone(dvr.part_source_clash(cfg, ca_ble, "ts"))
        self.assertEqual(dvr.part_source_clash(cfg, cable, "hls"), ("coaxcablehls", "ca-ble"))
        self.assertEqual(dvr.part_source_clash(cfg, cable, "ts"), ("coaxcable", "ca-ble"))
        syncer.mark_synced("ca-ble")
        self.store.update(lambda c: next(x for x in c["channels"] if x["id"] == 3).update(name="Bridge Renamed"))
        syncer.sync_all(tick=True)
        self.assertTrue(syncer.last_result("ca-ble")["ok"])   # the owner's HLS part lands...
        self.assertNotIn("ca-ble", syncer._refused)
        self.assertFalse(syncer.last_result("cable")["ok"])   # ...the later lineup is refused both parts
        self.assertEqual(syncer._refused.get("cable"), {"ts", "hls"})

    def test_refused_state_file_loads_legacy_and_malformed_forms(self):
        # Rounds 37/40: a pre-upgrade guide-state file (no refused/held_numbers keys) loads as
        # empty, non-list values are dropped and unknown part names filtered — never a crash.
        path = os.path.join(os.path.dirname(self.store.path), dvr.GUIDE_STATE_FILE)
        for content, want, want_held in (
                ({"owed": [], "freed": {}}, {}, {}),
                ({"owed": [], "freed": {}, "refused": {"cable": ["hls", "bogus"], "gone": "hls", "also": [1]},
                  "held_numbers": {"cable": {"hls": {"coax-3": "103"}, "bogus": {"coax-1": "1"}},
                                   "x": {"ts": {"coax-1": 104}}, "bad": [1]}},
                 {"cable": {"hls"}}, {"cable": {"hls": {"coax-3": "103"}}, "x": {"ts": {"coax-1": "104"}}})):
            with open(path, "w", encoding="utf-8") as f:
                json.dump(content, f)
            syncer = dvr.Syncer(self.store, start=False)
            self.assertEqual(syncer._refused, want)
            self.assertEqual(syncer._held_numbers, want_held)

    def test_refused_part_renumber_is_held_until_the_retry_forces_the_guide(self):
        # Round 39: cable starts split and synced (its HLS number 103 applied). A blocker
        # lineup then owns its HLS source key; renumbering the HLS channel while refused does
        # not look applied however many ticks pass; when the clash clears the retry writes and
        # reloads the part and the renumber force-refreshes the guide.
        self.split_config()
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable", {"guide": "xmltv"})   # both parts land; baseline numbers include coax-3=103
        self.assertEqual(syncer.baseline["cable"]["numbers"].get("coax-3"), "103")

        def add_lineup(c):
            c["lineups"].append({"id": "cable-hls", "name": "Cable HLS", "guide": "per-channel",
                                 "channels": [1], "enabled": True})
        self.store.update(add_lineup)
        syncer.add("cable-hls", {"guide": "xmltv"})   # TS owner may register over cable's HLS part
        self.store.update(lambda c: next(x for x in c["channels"] if x["id"] == 3).update(number="104"))
        refused_marker = len(self.fake.calls())
        syncer.sync_all(tick=True)
        self.assertIn("hls", syncer._refused.get("cable", set()))
        # Round 44: a renumber inside the refused part never reached the DVR, so this pass
        # must not force a whole-guide refresh for it.
        self.assertNotIn(("PUT", "/dvr/guide?force=true"), self.fake.calls()[refused_marker:])
        # Round 42: the held number is persisted with the refusal itself, so a restart in
        # between cannot lose the renumber the retry must force-refresh the guide for.
        with open(os.path.join(os.path.dirname(self.store.path), dvr.GUIDE_STATE_FILE), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["held_numbers"]["cable"]["hls"].get("coax-3"), "103")
        marker = len(self.fake.calls())
        syncer.sync_all(tick=True)   # another tick while still clashed: still not applied, and no writes at all
        self.assertFalse(any(m in ("PUT", "POST", "DELETE") for m, _p in self.fake.calls()[marker:]))
        self.assertEqual(syncer._held_numbers["cable"]["hls"].get("coax-3"), "103")   # held at last applied
        # Round 44: a renumber in the part that DID apply (TS channel 1) still forces the
        # refresh on a partly-refused pass.
        self.store.update(lambda c: next(x for x in c["channels"] if x["id"] == 1).update(number="102"))
        applied_marker = len(self.fake.calls())
        syncer.sync_all(tick=True)
        self.assertIn("hls", syncer._refused.get("cable", set()))
        self.assertIn(("PUT", "/dvr/guide?force=true"), self.fake.calls()[applied_marker:])
        syncer2 = dvr.Syncer(self.store, start=False)   # restart: refused + held reload from the guide-state file
        self.assertEqual(syncer2._held_numbers["cable"]["hls"].get("coax-3"), "103")
        self.store.update(lambda c: c.update(lineups=[l for l in c["lineups"] if l["id"] != "cable-hls"]))
        marker = len(self.fake.calls())
        # Round 42: an empty guide answer on the retry keeps the part owed but must not
        # re-fire a whole-guide refresh; the pass that actually starts the download does.
        # Round 43: the refresh is owed in the persisted state before _force_guide runs,
        # so a restart between the recovery save and the refresh cannot drop it.
        owed_at_force = []
        real_force = syncer2._force_guide

        def capture_force(cfg, renumbered):
            owed_at_force.append(set(syncer2._owed))
            return real_force(cfg, renumbered)

        with mock.patch.object(dvr, "download_guide", side_effect=["", True]) as _dl, \
                mock.patch.object(syncer2, "_force_guide", capture_force):
            syncer2.sync_all(tick=True)
            self.assertIn("hls", syncer2._refused.get("cable", set()))
            self.assertNotIn(("PUT", "/dvr/guide?force=true"), self.fake.calls()[marker:])
            syncer2.sync_all(tick=True)
        self.assertTrue(any("cable" in owed for owed in owed_at_force))
        self.assertTrue(syncer2.last_result("cable")["ok"])
        self.assertEqual(syncer2.baseline["cable"]["numbers"].get("coax-3"), "104")
        self.assertIn(("PUT", "/providers/m3u/sources/coaxcablehls"), self.fake.calls()[marker:])
        self.assertIn(("PUT", "/dvr/guide?force=true"), self.fake.calls()[marker:])
        self.assertNotIn("cable", syncer2._held_numbers)

    def test_successful_add_clears_refused_and_held_records(self):
        # Round 42: an Add that writes every part clears both retry records (in memory and
        # on disk), even when a refused record existed alongside the held numbers.
        self.split_config()
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable", {"guide": "xmltv"})

        def add_lineup(c):
            c["lineups"].append({"id": "cable-hls", "name": "Cable HLS", "guide": "per-channel",
                                 "channels": [1], "enabled": True})
        self.store.update(add_lineup)
        syncer.add("cable-hls", {"guide": "xmltv"})
        self.store.update(lambda c: next(x for x in c["channels"] if x["id"] == 3).update(number="104"))
        syncer.sync_all(tick=True)
        self.assertIn("hls", syncer._refused.get("cable", set()))
        self.assertEqual(syncer._held_numbers["cable"]["hls"].get("coax-3"), "103")
        self.store.update(lambda c: c.update(lineups=[l for l in c["lineups"] if l["id"] != "cable-hls"]))
        marker = len(self.fake.calls())
        # Round 45: the refresh obligation is in _owed (persisted) before _force_guide runs,
        # so a restart between clearing the records and forcing cannot lose it.
        owed_at_force = []
        real_force = syncer._force_guide

        def capture_force(cfg, renumbered):
            owed_at_force.append(set(syncer._owed))
            return real_force(cfg, renumbered)

        with mock.patch.object(syncer, "_force_guide", capture_force):
            syncer.add("cable", {"guide": "xmltv"})
        self.assertTrue(any("cable" in owed for owed in owed_at_force))
        # Round 43: the held renumber (103 applied, 104 requested while refused) still
        # forces the whole-guide refresh, even though the baseline already shows 104.
        self.assertIn(("PUT", "/dvr/guide?force=true"), self.fake.calls()[marker:])
        self.assertNotIn("cable", syncer._refused)
        self.assertNotIn("cable", syncer._held_numbers)
        with open(os.path.join(os.path.dirname(self.store.path), dvr.GUIDE_STATE_FILE), encoding="utf-8") as f:
            state = json.load(f)
        self.assertNotIn("cable", state.get("refused") or {})
        self.assertNotIn("cable", state.get("held_numbers") or {})

    def test_refused_records_prune_when_parts_or_lineups_go(self):
        # Round 39: a refused part the lineup no longer serves is dropped (and persisted dropped),
        # as is a refused record for a lineup deleted while coax was down.
        self.split_config()
        self.store.update(lambda c: c["lineups"][0].update(channels=[1]))

        def add_lineup(c):
            c["lineups"].append({"id": "cable-hls", "name": "Cable HLS", "guide": "per-channel",
                                 "channels": [1], "enabled": True})
        self.store.update(add_lineup)
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable-hls", {"guide": "xmltv"})
        syncer.add("cable", {"guide": "xmltv"})
        self.store.update(lambda c: c["lineups"][0].update(channels=[1, 3]))   # split: hls refused
        syncer.sync_all(tick=True)
        self.assertIn("hls", syncer._refused.get("cable", set()))
        self.store.update(lambda c: c["lineups"][0].update(channels=[1]))   # stops splitting
        syncer.sync_all(tick=True)
        self.assertNotIn("hls", syncer._refused.get("cable", set()))
        syncer._refused["ghost"] = {"ts"}
        syncer._save_guide_state()
        syncer.sync_all(tick=True)
        self.assertNotIn("ghost", syncer._refused)
        with open(os.path.join(os.path.dirname(self.store.path), dvr.GUIDE_STATE_FILE), encoding="utf-8") as f:
            self.assertNotIn("ghost", json.load(f).get("refused") or {})

    def test_split_sync_refreshes_and_downloads_the_hls_part_alone(self):
        self.split_config()
        self.add(guide="xmltv")
        self.fake.requests.clear()
        syncer = dvr.Syncer(self.store, start=False)
        syncer.mark_synced("cable")
        self.fake.requests.clear()

        def rename(c):
            for ch in c["channels"]:
                if ch["id"] == 3:
                    ch["name"] = "Bridge Renamed"
        self.store.update(rename)
        syncer.sync_all()
        calls = self.fake.calls()
        self.assertIn(("POST", "/providers/m3u/sources/coaxcablehls/refresh"), calls)
        self.assertIn(("PUT", "/dvr/lineups/X-coaxcablehls"), calls)

    def test_a_partly_failed_split_push_still_fires_on_pushed(self):
        # The TS part refreshed before the HLS refresh failed: that part's change reached the DVR,
        # so the push hook must fire even though the pass reports failure.
        self.split_config()
        self.add(guide="xmltv")
        syncer = dvr.Syncer(self.store, start=False)
        syncer.mark_synced("cable")
        self.fake.requests.clear()
        pushed = []
        syncer.on_pushed = lambda: pushed.append(1)

        attempted = []
        pushed_at_hls = []

        def refresh(cfg, lineup_id, part="ts"):
            attempted.append(part)   # Round 23: both parts attempted, TS first
            if part == "hls":
                pushed_at_hls.append(len(pushed))   # Round 28: the TS hook fired before HLS starts
                err = dvr.DvrError("hls reload failed")
                err.unanswered = True   # as _call sets it when the transport fails after sending
                raise err

        def rename(c):
            for ch in c["channels"]:
                if ch["id"] == 3:
                    ch["name"] = "Bridge Renamed"
        self.store.update(rename)
        with mock.patch.object(dvr, "refresh_source", side_effect=refresh):
            syncer.sync_all(tick=True)
        self.assertEqual(attempted, ["ts", "hls"])
        self.assertEqual(pushed_at_hls, [1])
        self.assertEqual(pushed, [1, 1])   # Round 25: per-request (TS refresh) plus per-lineup fires
        result = syncer.last_result("cable")
        self.assertFalse(result["ok"])
        # Round 15: the per-part flags that let _did_push see the partial push are internal to
        # the pass; the stored result keeps the public shape (pushed == [1] above is the proof
        # _did_push still saw the TS part land).
        self.assertNotIn("refreshed_ts", result)
        self.assertNotIn("refreshed_hls", result)

    def test_a_lost_source_put_response_still_fires_on_pushed(self):
        # Round 23: a source PUT whose response is lost may have landed at the DVR: the attempt
        # flag is recorded before the PUT, so the push hook fires even though the pass fails.
        self.split_config()
        self.add(guide="xmltv")
        syncer = dvr.Syncer(self.store, start=False)
        syncer.mark_synced("cable")
        self.fake.requests.clear()
        pushed = []
        syncer.on_pushed = lambda: pushed.append(1)
        real_call = dvr._call

        reached = []

        def lost_put(cfg, method, path, body=None, timeout=None, missing_ok=False):
            if method == "PUT" and "/providers/m3u/sources/" in path:
                reached.append(path)   # Round 28: the request reached the DVR; only the reply was lost
                err = dvr.DvrError("response lost", 502)
                err.unanswered = True   # as _call sets it on a transport failure
                raise err
            return real_call(cfg, method, path, body,
                             timeout=timeout if timeout else dvr.TIMEOUT, missing_ok=missing_ok)

        def retag(c):
            for lineup in c["lineups"]:
                if lineup["id"] == "cable":
                    lineup["guide"] = "gracenote"   # a settings change: the next pass rewrites the source

        self.store.update(retag)   # a settings change: the next pass rewrites the source
        with mock.patch.object(dvr, "_call", side_effect=lost_put):
            syncer.sync_all(tick=True)
        self.assertEqual(len(reached), 1)
        self.assertEqual(pushed, [1])
        self.assertFalse(syncer.last_result("cable")["ok"])
        self.assertNotIn("_source_write", syncer.last_result("cable"))

    def test_tuner_count_is_always_six(self):
        # The lines allow 4 and the provider 3: coax enforces those itself, so the DVR may tune 6.
        self.add(guide="gracenote", limit="2")
        self.assertEqual(self.fake.sources["coaxcable"]["limit"], "6")
        self.assertEqual(self.store.get()["lineups"][0]["dvr"]["limit"], "6")

    def test_gracenote_only_payload(self):
        result = self.add(guide="gracenote")
        body = self.fake.sources["coaxcable"]
        self.assertEqual(body["guide_preference"], "gracenote")
        self.assertEqual(body["xmltv_url"], "")
        self.assertEqual(body["url"], "http://coax.test:7780/output/m3u/cable.m3u")
        self.assertEqual(body["type"], "MPEG-TS")
        self.assertEqual(body["source"], "URL")
        self.assertEqual(body["limit"], "6")
        self.assertEqual(body["name"], "coax Cable")
        self.assertEqual(body["logos"], "guide")
        self.assertTrue(all(isinstance(v, str) for v in body.values()))
        self.assertTrue(result["created"])
        self.assertEqual(self.store.get()["lineups"][0]["guide"], "gracenote")

    def test_xmltv_only_payload(self):
        self.add(guide="xmltv")
        body = self.fake.sources["coaxcable"]
        self.assertEqual(body["guide_preference"], "xmltv")
        self.assertEqual(body["xmltv_url"], "http://coax.test:7780/output/xmltv/cable.xml")
        self.assertEqual(self.store.get()["lineups"][0]["guide"], "xmltv")
        # An xmltv lineup never sends station ids.
        self.assertNotIn("tvc-guide-stationid", output.m3u(self.store.get(), "cable"))

    def test_gracenote_with_xmltv_fallback_payload(self):
        self.add(guide="gracenote_xmltv", numbering="ignore", start_number="5000", logos="", name="My cable",
                 limit="")
        body = self.fake.sources["coaxcable"]
        self.assertEqual(body["guide_preference"], "gracenote")
        self.assertEqual(body["xmltv_url"], "http://coax.test:7780/output/xmltv/cable.xml")
        self.assertEqual((body["numbering"], body["start_number"], body["logos"], body["name"], body["limit"]),
                         ("ignore", "5000", "", "My cable", "6"))
        lineup = self.store.get()["lineups"][0]
        self.assertEqual(lineup["guide"], "both")
        self.assertEqual(lineup["dvr"]["key"], "coaxcable")
        self.assertEqual(lineup["dvr"]["start_number"], "5000")
        self.assertTrue(lineup["dvr"]["added_at"])
        self.assertIn('tvc-guide-stationid="10142"', output.m3u(self.store.get(), "cable"))

    def test_stations_beside_xmltv_also_refresh_the_dvrs_station_lineup(self):
        self.fake.lineups["M3U-coaxcable"] = "XMLTV-coaxcable"      # how the DVR lists a source with an XMLTV guide
        self.add(guide="gracenote_xmltv")
        puts = [c for c in self.fake.calls() if c[0] == "PUT" and c[1].startswith("/dvr/lineups/")]
        self.assertEqual(puts, [("PUT", "/dvr/lineups/XMLTV-coaxcable"), ("PUT", "/dvr/lineups/X-M3U")])
        before = len(self.fake.calls())
        dvr.download_guide(self.store.get(), "cable", stations=False)                        # event slots only
        self.assertNotIn(("PUT", "/dvr/lineups/X-M3U"), self.fake.calls()[before:])

    def test_failed_xmltv_rebuild_fails_the_pass_and_keeps_the_baseline(self):
        # Round 47: a rebuild reporting ok=False (old file kept) fails the pass whole instead
        # of downloading the stale guide as success and advancing the baseline past the update.
        syncer = dvr.Syncer(self.store, start=False,
                            xmltv_refresh=lambda cfg: {"lineups": {"cable": {"ok": False, "error": "boom"}}})
        syncer.add("cable", {"guide": "xmltv"})
        before_m3u = syncer.baseline["cable"]["m3u"]
        self.store.update(lambda c: next(l for l in c["lineups"] if l["id"] == "cable")["channels"].append(2))
        syncer.sync_all(tick=True)
        result = syncer.last_result("cable")
        self.assertFalse(result["ok"])
        self.assertIn("boom", result["error"])
        self.assertEqual(syncer.baseline["cable"]["m3u"], before_m3u)   # unchanged: retried next pass

    def test_add_guide_download_failure_is_not_marked_synced(self):
        # Round 47: a DvrError from the guide download on Add propagates (source already saved);
        # the baseline stays behind so the next pass retries instead of believing the guide landed.
        syncer = dvr.Syncer(self.store, start=False)
        with mock.patch.object(dvr, "download_guide", side_effect=dvr.DvrError("guide boom")):
            with self.assertRaises(dvr.DvrError):
                syncer.add("cable", {"guide": "xmltv"})
        self.assertEqual(syncer.baseline.get("cable"), {})

    def test_a_renumber_whose_guide_download_failed_still_owes_the_refresh(self):
        # The new start number is saved and in the DVR before the guide download fails: the whole-guide
        # refresh is owed on disk, since a restart would build the baseline from the saved numbers.
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable", {"guide": "xmltv", "numbering": "ignore", "start_number": "500"})
        syncer._owed.clear()
        with mock.patch.object(dvr, "download_guide", side_effect=dvr.DvrError("guide boom")):
            with self.assertRaises(dvr.DvrError):
                syncer.add("cable", {"guide": "xmltv", "numbering": "ignore", "start_number": "700"})
        self.assertEqual(syncer._owed, set())   # not paid by this process: the retried pass sends it
        self.assertIn("cable", dvr.Syncer(self.store, start=False)._owed)   # a restart finds it on disk

    def test_request_sequence_and_user_agent(self):
        result = self.add(guide="gracenote")
        calls = self.fake.calls()
        self.assertEqual(calls, [
            ("GET", "/providers/m3u/sources/coaxcable"),
            ("PUT", "/providers/m3u/sources/coaxcable"),
            ("POST", "/providers/m3u/sources/coaxcable/refresh"),
            ("GET", "/dvr/lineups"),
            ("PUT", "/dvr/lineups/X-coaxcable"),
        ])
        self.assertTrue(all(ua == "coax" for *_rest, ua in self.fake.requests))
        self.assertTrue(result["guide_started"])
        self.assertEqual(dvr.status(self.store.get(), "cable")["in_dvr"], True)
        # Second time it is an update.
        self.assertFalse(self.add(guide="gracenote")["created"])

    def test_missing_guide_lineup_is_not_an_error(self):
        original = self.fake.answer

        def no_lineups(method, path, body):
            if path == "/dvr/lineups":
                return 200, {}
            return original(method, path, body)
        self.fake.answer = no_lineups
        result = self.add(guide="gracenote")
        self.assertFalse(result["guide_started"])
        self.assertEqual(self.fake.calls().count(("GET", "/dvr/lineups")), dvr.LOOKUP_TRIES)

    def test_dvr_error_and_missing_settings(self):
        self.fake.fail = 500
        with self.assertRaises(dvr.DvrError) as ctx:
            self.add(guide="gracenote")
        self.assertEqual(ctx.exception.status, 502)
        self.assertIn("DVR is unhappy", ctx.exception.message)
        self.assertNotIn("dvr", self.store.get()["lineups"][0])

        def no_base(cfg):
            cfg["server"]["base_url"] = ""
        self.store.update(no_base)
        with self.assertRaises(dvr.DvrError) as ctx:
            self.add(guide="gracenote")
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("base URL", ctx.exception.message)

    def test_status_when_missing(self):
        st = dvr.status(self.store.get(), "cable")
        self.assertEqual((st["in_dvr"], st["source"], st["error"]), (False, None, ""))
        self.fake.fail = 500
        self.assertFalse(dvr.status(self.store.get(), "cable")["in_dvr"])


class SyncerTests(DvrTestCase):
    def setUp(self):
        super().setUp()
        self.xmltv_calls = []
        self.events_calls = []
        self.syncer = dvr.Syncer(self.store, debounce=0.2, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append).register()
        self.syncer.add("cable", {"guide": "gracenote_xmltv"})
        self.fake.requests.clear()

    def tearDown(self):
        self.syncer.stop()
        super().tearDown()

    def wait_idle(self):
        """Wait out the debounce and the sync itself."""
        time.sleep(0.5)
        with self.syncer.lock:
            pass

    def test_add_does_not_trigger_a_second_sync(self):
        self.wait_idle()
        self.assertEqual(self.fake.calls(), [])

    def test_on_pushed_fires_on_add_and_sync_now(self):
        pushed = []
        self.syncer.on_pushed = lambda: pushed.append(1)
        self.syncer.add("cable", {"guide": "gracenote_xmltv"})
        self.assertEqual(pushed, [1])          # an Add pushes a source
        self.syncer.sync_now("cable")
        # Round 25: per-request fire (the refresh) plus Sync now's own fire.
        self.assertEqual(pushed, [1, 1, 1])

    def test_on_pushed_fires_for_a_pushing_pass_only(self):
        # The lineup view drops its /devices cache when the sync pushes; a pass that pushed nothing
        # (the tick, an unrelated change) must not fire it again.
        pushed = []
        self.syncer.on_pushed = lambda: pushed.append(1)
        self.store.update(lambda cfg: cfg["channels"][0].update(name="CNN HD"))
        # wait_idle's fixed sleep can miss the debounced pass on a slow host: poll instead.
        # busy() covers the debounce wait and the pass itself; the lock check is wait_idle's.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and (not pushed or self.syncer.busy()):
            time.sleep(0.01)
        with self.syncer.lock:
            pass
        # Round 25: the refresh fires per request, then the pass fires per lineup.
        self.assertEqual(pushed, [1, 1])
        self.syncer._sync_all(tick=True)     # nothing changed since
        self.assertEqual(pushed, [1, 1])

    def test_sync_now_without_a_push_does_not_fire_the_hook(self):
        # RevEngine10: sync_now fires on_pushed only when _sync pushed (see _did_push).
        # A {} result pushes nothing, so the hook must stay silent.
        pushed = []
        self.syncer.on_pushed = lambda: pushed.append(1)
        self.syncer._sync = lambda cfg, lineup_id, force=False, **_kw: {}
        self.syncer._force_guide = lambda cfg, renumbered: None
        self.syncer._collections = lambda lineups: None
        self.syncer.sync_now("cable")
        self.assertEqual(pushed, [])

    def test_did_push_reads_each_parts_verdict(self):
        self.assertFalse(dvr.Syncer._did_push({}))
        self.assertFalse(dvr.Syncer._did_push({"ok": False}))
        self.assertFalse(dvr.Syncer._did_push(None))
        self.assertTrue(dvr.Syncer._did_push({"refreshed": True}))
        self.assertTrue(dvr.Syncer._did_push({"refreshed_ts": True}))
        self.assertTrue(dvr.Syncer._did_push({"refreshed_hls": True}))
        self.assertTrue(dvr.Syncer._did_push({"source_updated": True}))
        self.assertTrue(dvr.Syncer._did_push({"_source_write": True}))   # Round 23: attempted PUT, response lost

    def test_channel_change_refreshes_source_only(self):
        def rename(cfg):
            cfg["channels"][0]["name"] = "CNN HD"
        self.store.update(rename)
        self.store.update(rename)    # two quick changes, one sync
        self.wait_idle()
        self.assertEqual(self.fake.calls(), [("POST", "/providers/m3u/sources/coaxcable/refresh")])
        self.assertEqual(self.xmltv_calls, [])
        self.assertTrue(self.syncer.last_result("cable")["ok"])

    def test_switched_off_channels_dvr_is_not_synced_and_catches_up_when_on_again(self):
        def switch(on):
            def mutate(cfg):
                cfg["channels_dvr"]["enabled"] = on
            return mutate
        def rename(cfg):
            cfg["channels"][0]["name"] = "CNN HD"
        self.store.update(switch(False))
        self.store.update(rename)
        self.wait_idle()
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.calls(), [])
        with self.assertRaises(dvr.DvrError) as err:
            dvr.add_or_update(self.store, "cable", {"guide": "gracenote"})
        self.assertIn("switched off", err.exception.message)
        self.store.update(switch(True))
        self.wait_idle()
        self.assertIn(("POST", "/providers/m3u/sources/coaxcable/refresh"), self.fake.calls())

    def test_source_from_before_the_fixed_count_is_rewritten_once(self):
        def old_source(cfg):
            cfg["lineups"][0]["dvr"]["limit"] = "3"
        self.store.update(old_source)
        self.wait_idle()
        self.assertEqual(self.fake.calls(), [("GET", "/providers/m3u/sources/coaxcable"),
                                             ("PUT", "/providers/m3u/sources/coaxcable"),
                                             ("POST", "/providers/m3u/sources/coaxcable/refresh")])
        self.assertEqual(self.fake.sources["coaxcable"]["limit"], "6")
        self.assertEqual(self.store.get()["lineups"][0]["dvr"]["limit"], "6")
        self.assertEqual(self.xmltv_calls, [])
        self.fake.requests.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls(), [])

    def test_source_type_flip_rewrites_the_source(self):
        """Enabling direct-HLS (or transcoding) flips the DVR source type with only a
        playlist change: the source must be PUT, not merely refreshed."""
        bridge = "http://192.168.1.60:8765/fc/hbomax/channel-x/playlist.m3u8"

        def to_bridge(cfg):
            cfg["transcode"] = "off"
            cfg["providers"][0]["type"] = "fastchannels"
            cfg["channels"][0]["streams"] = [{"provider": "p1", "stream_id": "1",
                                              "format": "hls", "url": bridge}]
            cfg["lineups"][0]["direct_hls"] = True
        self.store.update(to_bridge)
        self.wait_idle()
        self.assertIn(("PUT", "/providers/m3u/sources/coaxcable"), self.fake.calls())
        self.assertEqual(self.fake.sources["coaxcable"]["type"], "HLS")

        self.fake.requests.clear()

        def back_to_ts(cfg):
            cfg["lineups"][0]["direct_hls"] = False
        self.store.update(back_to_ts)
        self.wait_idle()
        self.assertIn(("PUT", "/providers/m3u/sources/coaxcable"), self.fake.calls())
        self.assertEqual(self.fake.sources["coaxcable"]["type"], "MPEG-TS")
        self.assertTrue(self.syncer.last_result("cable")["source_updated"])

    def test_source_rewrite_with_a_failed_reload_is_tried_again(self):
        """The count is stored as done only once the source was reloaded, so a failed reload is retried."""
        self.syncer.stop()
        def old_source(cfg):
            cfg["lineups"][0]["dvr"]["limit"] = "3"
        self.store.update(old_source)
        self.syncer = dvr.Syncer(self.store, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append, start=False)
        with mock.patch.object(dvr, "refresh_source", side_effect=dvr.DvrError("reload failed")):
            self.syncer.sync_all(tick=True)
        self.assertEqual(self.store.get()["lineups"][0]["dvr"]["limit"], "3")
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.calls()[-2:], [("PUT", "/providers/m3u/sources/coaxcable"),
                                                  ("POST", "/providers/m3u/sources/coaxcable/refresh")])
        self.assertEqual(self.store.get()["lineups"][0]["dvr"]["limit"], "6")

    def test_source_from_before_the_fixed_count_is_rewritten_at_the_first_tick(self):
        # An upgrade: the stored count is old when coax starts, so no config change comes; the tick rewrites it.
        self.syncer.stop()
        def old_source(cfg):
            cfg["lineups"][0]["dvr"]["limit"] = "3"
        self.store.update(old_source)
        self.fake.sources["coaxcable"]["limit"] = "3"
        self.syncer = dvr.Syncer(self.store, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append, start=False)
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)
        self.assertIn(("PUT", "/providers/m3u/sources/coaxcable"), self.fake.calls())
        self.assertEqual(self.fake.sources["coaxcable"]["limit"], "6")
        self.assertEqual(self.store.get()["lineups"][0]["dvr"]["limit"], "6")

    def test_source_deleted_in_channels_dvr_is_not_added_back_by_the_rewrite(self):
        del self.fake.sources["coaxcable"]
        def old_source(cfg):
            cfg["lineups"][0]["dvr"]["limit"] = "3"
        self.store.update(old_source)
        self.wait_idle()
        self.assertEqual(self.fake.calls(), [("GET", "/providers/m3u/sources/coaxcable")])
        self.assertNotIn("coaxcable", self.fake.sources)
        self.assertEqual(self.store.get()["lineups"][0]["dvr"]["limit"], "6")

    def test_new_channel_refreshes_and_downloads_guide(self):
        def add_channel(cfg):
            cfg["lineups"][0]["channels"].append(2)
        self.store.update(add_channel)
        self.wait_idle()
        self.assertEqual(self.fake.calls(), [
            ("POST", "/providers/m3u/sources/coaxcable/refresh"),
            ("GET", "/dvr/lineups"),
            ("PUT", "/dvr/lineups/X-coaxcable"),
            ("PUT", "/dvr/lineups/X-M3U"),            # both lineup: the stations' programs are kept there
        ])
        self.assertEqual(len(self.xmltv_calls), 1)   # both lineup: XMLTV rebuilt first
        self.assertTrue(self.syncer.last_result("cable")["guide_started"])

    def test_renumber_refreshes_the_whole_dvr_guide_once(self):
        """Channels DVR files programs by number: a renumber needs the full guide refresh, after the reload."""
        def renumber(cfg):
            cfg["channels"][0]["number"] = "150"
        self.store.update(renumber)
        self.wait_idle()
        self.assertEqual(self.fake.calls(), [("POST", "/providers/m3u/sources/coaxcable/refresh"),
                                             ("PUT", "/dvr/guide?force=true")])
        self.assertTrue(self.syncer.last_result("cable")["guide_forced"])

    def test_number_taken_by_another_channel_refreshes_the_dvr_guide(self):
        """The old programs stay on the number, so a new channel on a number another channel left needs it too."""
        def take_over(cfg):
            cfg["lineups"][0]["channels"] = [2]
            cfg["channels"][1]["number"] = "101"
        self.store.update(take_over)
        self.wait_idle()
        self.assertIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())

    def test_number_freed_then_taken_in_a_later_pass_refreshes_the_dvr_guide(self):
        def leave(cfg):
            cfg["lineups"][0]["channels"] = []
        self.store.update(leave)
        self.wait_idle()
        self.assertNotIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())
        self.fake.requests.clear()
        def come_back(cfg):                   # the same channel back on its number: nothing to fix
            cfg["lineups"][0]["channels"] = [1]
        self.store.update(come_back)
        self.wait_idle()
        self.assertNotIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())
        self.store.update(leave)
        self.wait_idle()
        self.fake.requests.clear()
        def take(cfg):
            cfg["lineups"][0]["channels"] = [2]
            cfg["channels"][1]["number"] = "101"
        self.store.update(take)
        self.wait_idle()
        self.assertEqual(self.fake.calls()[-1], ("PUT", "/dvr/guide?force=true"))
        self.fake.requests.clear()
        self.store.update(leave)              # channel 2 leaves 101 and channel 1 takes it back: a takeover
        self.wait_idle()
        self.store.update(come_back)
        self.wait_idle()
        self.assertEqual(self.fake.calls().count(("PUT", "/dvr/guide?force=true")), 1)
        self.fake.requests.clear()
        self.store.update(leave)              # that refresh cleared what was freed: channel 1 back on 101 is quiet
        self.wait_idle()
        self.store.update(come_back)
        self.wait_idle()
        self.assertNotIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())

    def test_unnumbered_or_shared_numbers_never_refresh_the_dvr_guide(self):
        def two_unnumbered(cfg):
            cfg["lineups"][0]["channels"] = [1, 2]
            cfg["channels"][0]["number"] = ""
            cfg["channels"][1]["number"] = ""
        self.store.update(two_unnumbered)
        self.wait_idle()
        for number in ("", "101"):
            self.fake.requests.clear()
            def rename(cfg, number=number):
                cfg["channels"][0]["number"] = cfg["channels"][1]["number"] = number
                cfg["channels"][0]["name"] += "!"
            self.store.update(rename)
            self.wait_idle()
            forced = self.fake.calls().count(("PUT", "/dvr/guide?force=true"))
            self.assertEqual(forced, 0 if number == "" else 1)    # moving onto 101 is a renumber, once
        self.fake.requests.clear()
        def rename_again(cfg):
            cfg["channels"][0]["name"] += "!"
        self.store.update(rename_again)       # both on 101 now: a rename alone is no renumber
        self.wait_idle()
        self.assertEqual(self.fake.calls(), [("POST", "/providers/m3u/sources/coaxcable/refresh")])

    def test_failed_guide_download_does_not_refresh_the_dvr_guide(self):
        """The pass is retried whole, so the global refresh waits for the pass that succeeds."""
        def renumber(cfg):
            cfg["channels"][0]["number"] = "150"
            cfg["channels"][0]["guide"]["station_id"] = "10143"    # guide change: a lineup download too
        with mock.patch.object(dvr, "download_guide", side_effect=dvr.DvrError("down")):
            self.store.update(renumber)
            self.wait_idle()
        self.assertNotIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.calls()[-1], ("PUT", "/dvr/guide?force=true"))

    def test_failed_guide_refresh_after_a_renumber_is_tried_again(self):
        def renumber(cfg):
            cfg["channels"][0]["number"] = "150"
        with mock.patch.object(dvr, "force_guide", side_effect=dvr.DvrError("busy")) as failing, \
                self.assertLogs("coax.dvr", level="WARNING"):
            self.store.update(renumber)
            self.wait_idle()
        self.assertEqual(failing.call_count, 1)
        self.syncer.stop()
        def rename(cfg):
            cfg["channels"][0]["name"] = "CNN HD"
        self.store.update(rename)
        with mock.patch.object(dvr, "force_guide", side_effect=dvr.DvrError("busy")), \
                self.assertNoLogs("coax.dvr", level="WARNING"):
            self.syncer.sync_all()               # a rename pass, still failing: retried, not warned again
        self.assertTrue(self.syncer.last_result("cable")["ok"])
        self.assertFalse(self.syncer.last_result("cable")["guide_forced"])   # still owed after a new result
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)          # nothing else changed: only the owed refresh
        self.assertEqual(self.fake.calls(), [("PUT", "/dvr/guide?force=true")])
        self.assertTrue(self.syncer.last_result("cable")["guide_forced"])
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.calls(), [])

    def test_ignore_numbering_counts_places_from_the_dvr_start_number(self):
        def ignore(cfg):
            cfg["lineups"][0]["dvr"].update(numbering="ignore", start_number="500")
            cfg["lineups"][0]["channels"] = [1, 2]
        self.store.update(ignore)
        self.wait_idle()
        self.assertEqual(self.syncer.baseline["cable"]["numbers"], {"coax-1": "500", "coax-2": "501"})
        self.fake.requests.clear()
        def first_leaves(cfg):                # the DVR moves channel 2 up to 500
            cfg["lineups"][0]["channels"] = [2]
        self.store.update(first_leaves)
        self.wait_idle()
        self.assertIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())

    def test_sync_now_refreshes_the_dvr_guide_after_a_renumber_and_pays_an_owed_one(self):
        self.syncer.stop()
        def renumber(cfg, number="150"):
            cfg["channels"][0]["number"] = number
        self.store.update(renumber)
        self.fake.requests.clear()
        self.syncer.sync_now("cable")
        self.assertEqual(self.fake.calls()[-1], ("PUT", "/dvr/guide?force=true"))
        self.store.update(lambda cfg: renumber(cfg, "151"))
        with mock.patch.object(dvr, "force_guide", side_effect=dvr.DvrError("busy")):
            self.assertFalse(self.syncer.sync_now("cable")["guide_forced"])
        self.fake.requests.clear()
        result = self.syncer.sync_now("cable")         # nothing moved since: only the owed refresh
        self.assertEqual(self.fake.calls()[-1], ("PUT", "/dvr/guide?force=true"))
        self.assertTrue(result["guide_forced"])

    def test_owed_refresh_and_freed_numbers_survive_a_restart(self):
        self.syncer.stop()
        def renumber(cfg):
            cfg["channels"][0]["number"] = "150"
        self.store.update(renumber)
        with mock.patch.object(dvr, "force_guide", side_effect=dvr.DvrError("down")):
            self.syncer.sync_all()
        self.syncer = dvr.Syncer(self.store, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append, start=False)
        self.assertNotEqual(self.syncer.guide_refresh_error("cable"), "")    # the card still warns after the restart
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.calls(), [("PUT", "/dvr/guide?force=true")])
        self.assertEqual(self.syncer.guide_refresh_error("cable"), "")
        def leave(cfg):
            cfg["lineups"][0]["channels"] = []
        self.store.update(leave)
        self.syncer.sync_all()                 # 150 freed
        self.syncer = dvr.Syncer(self.store, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append, start=False)
        def take(cfg):
            cfg["lineups"][0]["channels"] = [2]
            cfg["channels"][1]["number"] = "150"
        self.store.update(take)
        self.fake.requests.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls()[-1], ("PUT", "/dvr/guide?force=true"))

    def test_number_freed_in_one_lineup_and_taken_in_another_refreshes_the_dvr_guide(self):
        self.syncer.stop()
        def second_lineup(cfg):
            cfg["lineups"].append({"id": "news", "name": "News", "guide": "per-channel", "channels": [],
                                   "dvr": dict(cfg["lineups"][0]["dvr"], key="coaxnews", name="News")})
        self.store.update(second_lineup)
        self.syncer = dvr.Syncer(self.store, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append, start=False)
        def leave(cfg):
            cfg["lineups"][0]["channels"] = []
        self.store.update(leave)
        self.syncer.sync_all()                 # 101 freed in cable
        def take(cfg):
            cfg["lineups"][1]["channels"] = [2]
            cfg["channels"][1]["number"] = "101"
        self.store.update(take)
        self.fake.requests.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls()[-1], ("PUT", "/dvr/guide?force=true"))

    def test_number_moving_between_lineups_in_one_pass_refreshes_whichever_lineup_syncs_first(self):
        self.syncer.stop()
        def second_lineup(cfg):              # news first in the pass, so it takes 101 before cable frees it
            cfg["lineups"].insert(0, {"id": "news", "name": "News", "guide": "per-channel", "channels": [],
                                      "dvr": dict(cfg["lineups"][0]["dvr"], key="coaxnews", name="News")})
        self.store.update(second_lineup)
        self.syncer = dvr.Syncer(self.store, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append, start=False)
        def swap(cfg):
            cfg["lineups"][1]["channels"] = []
            cfg["lineups"][0]["channels"] = [2]
            cfg["channels"][1]["number"] = "101"
        self.store.update(swap)
        self.fake.requests.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls()[-1], ("PUT", "/dvr/guide?force=true"))

    def test_new_source_on_a_number_another_lineup_has_refreshes_the_dvr_guide(self):
        def news(cfg):
            cfg["lineups"].append({"id": "news", "name": "News", "guide": "per-channel", "channels": [2]})
            cfg["channels"][1]["number"] = "101"          # cable's CNN has 101
        self.store.update(news)
        self.wait_idle()
        self.fake.requests.clear()
        self.syncer.add("news", {"guide": "gracenote_xmltv"})
        self.assertEqual(self.fake.calls()[-1], ("PUT", "/dvr/guide?force=true"))

    def test_channel_in_two_lineups_keeps_both_numbers(self):
        # CNN is 101 in cable and 201 in news: a third lineup's channel on 101 lands on CNN's old programs.
        self.syncer.stop()
        syncer = dvr.Syncer(self.store, start=False)
        def moved(was, now, sports=None):
            syncer._freed = {}
            syncer.baseline = {"cable": {"numbers": {"coax-1": "101"}}, "news": {"numbers": {"coax-1": "201"}}}
            if sports is not None:
                syncer.baseline["sports"] = {"numbers": sports}
            with syncer.lock:
                return syncer._moved("sports", was, now)
        self.assertTrue(moved({}, {"coax-3": "101"}))
        self.assertFalse(moved({}, {"coax-3": "301"}))
        # sports holds CNN too (at 301): its 101 in cable still counts.
        self.assertTrue(moved({"coax-1": "301"}, {"coax-1": "301", "coax-3": "101"}, {"coax-1": "301"}))
        self.assertFalse(moved({"coax-1": "301"}, {"coax-1": "301"}, {"coax-1": "301"}))

    def test_failed_playlist_keeps_the_last_numbers(self):
        good = self.syncer.m3u_func
        def broken(cfg, lineup_id):
            raise RuntimeError("boom")
        self.syncer.m3u_func = broken
        def touch(cfg):
            cfg["channels"][0]["name"] = "CNN East"
        self.store.update(touch)
        self.wait_idle()                     # a pass with no playlist: its numbers are unknown, not gone
        self.syncer.m3u_func = good
        def renumber(cfg):
            cfg["channels"][0]["number"] = "150"
        self.store.update(renumber)
        self.fake.requests.clear()
        self.wait_idle()
        self.assertIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())

    def test_number_of_a_lineup_removed_from_the_dvr_is_freed(self):
        self.syncer.stop()
        def second_lineup(cfg):
            cfg["lineups"].append({"id": "news", "name": "News", "guide": "per-channel", "channels": [2],
                                   "dvr": dict(cfg["lineups"][0]["dvr"], key="coaxnews", name="News")})
        self.store.update(second_lineup)
        self.syncer = dvr.Syncer(self.store, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append, start=False)
        def drop_cable(cfg):
            del cfg["lineups"][0]["dvr"]
        self.store.update(drop_cable)
        self.syncer.sync_all()                 # cable's 101 freed with its source
        def take(cfg):                         # a new channel on 101; news's own channel keeps its number
            cfg["channels"].append(dict(cfg["channels"][1], id=3, uuid="u-3", number="101", name="BBC"))
            cfg["next_channel_id"] = 4
            cfg["lineups"][1]["channels"].append(3)
        self.store.update(take)
        self.fake.requests.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls()[-1], ("PUT", "/dvr/guide?force=true"))

    def test_unreadable_guide_state_starts_empty(self):
        self.syncer.stop()
        for bad in ('{"owed": 5}', "[1, 2]", "not json", '{"freed": [1]}', '{"owed": "cable"}',
                    '{"freed": {"101": null}}'):
            with open(os.path.join(self.tmp, dvr.GUIDE_STATE_FILE), "w") as f:
                f.write(bad)
            with self.assertLogs("coax.dvr", level="ERROR"):
                syncer = dvr.Syncer(self.store, start=False)
            self.assertEqual((syncer._owed, syncer._freed), (set(), {}))

    def test_two_lineups_renumbered_in_one_pass_get_one_refresh_after_both_reloads(self):
        self.syncer.stop()
        def second_lineup(cfg):
            cfg["lineups"].append({"id": "news", "name": "News", "guide": "per-channel", "channels": [2],
                                   "dvr": dict(cfg["lineups"][0]["dvr"], key="coaxnews", name="News")})
        self.store.update(second_lineup)
        self.syncer = dvr.Syncer(self.store, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append, start=False)
        def renumber_both(cfg):
            cfg["channels"][0]["number"] = "150"
            cfg["channels"][1]["number"] = "151"
        self.store.update(renumber_both)
        self.fake.requests.clear()
        self.syncer.sync_all()
        calls = self.fake.calls()
        self.assertEqual(calls.count(("PUT", "/dvr/guide?force=true")), 1)
        self.assertEqual(calls[-1], ("PUT", "/dvr/guide?force=true"))
        self.assertIn(("POST", "/providers/m3u/sources/coaxnews/refresh"), calls)

    def test_failed_refresh_on_add_is_owed(self):
        with mock.patch.object(dvr, "force_guide", side_effect=dvr.DvrError("busy")):
            self.syncer.add("cable", {"guide": "gracenote_xmltv", "numbering": "ignore", "start_number": "700"})
        self.assertFalse(self.syncer.last_result("cable")["guide_forced"])
        self.assertEqual(self.syncer.guide_refresh_error("cable"), "busy")
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.calls(), [("PUT", "/dvr/guide?force=true")])
        self.assertTrue(self.syncer.last_result("cable")["guide_forced"])
        self.assertEqual(self.syncer.guide_refresh_error("cable"), "")

    def test_refused_refresh_warns_once_per_streak(self):
        self.syncer.stop()
        def warnings(*errors):
            with mock.patch.object(dvr, "force_guide", side_effect=errors), \
                    self.assertLogs("coax.dvr", "DEBUG") as logs:
                for _ in errors:
                    self.syncer._force_guide(self.store.get(), ["cable"])
            return [r for r in logs.records if r.levelname == "WARNING"]
        self.assertEqual(len(warnings(dvr.DvrError(""), dvr.DvrError("busy"))), 1)
        self.assertEqual(self.syncer.guide_refresh_error("cable"), "busy")
        self.assertEqual(len(warnings(None, dvr.DvrError("busy"))), 1)    # a success starts a new streak
        self.assertEqual(self.syncer.guide_refresh_error("cable"), "busy")

    def test_failed_playlist_at_startup_is_not_reloaded_again(self):
        self.syncer.stop()
        broken = lambda cfg, lineup_id: 1 / 0
        self.syncer = dvr.Syncer(self.store, m3u_func=broken, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append, start=False)
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.calls(), [])     # the same broken playlist: nothing changed

    def test_mark_synced_with_a_failed_playlist_keeps_the_last_numbers(self):
        before = self.syncer.baseline["cable"]["numbers"]
        self.assertTrue(before)
        self.syncer.m3u_func, good = (lambda cfg, lineup_id: 1 / 0), self.syncer.m3u_func
        self.syncer.mark_synced("cable")
        self.syncer.m3u_func = good
        self.assertEqual(self.syncer.baseline["cable"]["numbers"], before)

    def test_add_failing_after_the_source_put_refreshes_after_the_next_reload(self):
        # The source carries the new numbering before the reload: the next pass reloads it, then refreshes the guide.
        opts = {"guide": "gracenote_xmltv", "numbering": "ignore", "start_number": "700"}
        with mock.patch.object(dvr, "refresh_source", side_effect=dvr.DvrError("busy")):
            with self.assertRaises(dvr.DvrError):
                self.syncer.add("cable", opts)
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)
        calls = self.fake.calls()
        self.assertLess(calls.index(("POST", "/providers/m3u/sources/coaxcable/refresh")),
                        calls.index(("PUT", "/dvr/guide?force=true")))
        self.fake.requests.clear()
        with mock.patch.object(dvr, "_call", side_effect=dvr.DvrError("down")):     # nothing reached the DVR
            with self.assertRaises(dvr.DvrError):
                self.syncer.add("cable", dict(opts, start_number="800"))
        self.syncer.sync_all(tick=True)
        self.assertNotIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())

    def test_first_add_failing_after_the_source_put_is_reloaded_next_pass(self):
        def news(cfg):
            cfg["lineups"].append({"id": "news", "name": "News", "guide": "per-channel", "channels": [2]})
            cfg["channels"][1]["number"] = "101"          # cable's CNN has 101
        self.store.update(news)
        self.wait_idle()
        with mock.patch.object(dvr, "refresh_source", side_effect=dvr.DvrError("busy")):
            with self.assertRaises(dvr.DvrError):
                self.syncer.add("news", {"guide": "gracenote_xmltv"})
        self.fake.requests.clear()
        self.syncer.sync_all(tick=True)
        calls = self.fake.calls()
        self.assertLess(calls.index(("POST", "/providers/m3u/sources/coaxnews/refresh")),
                        calls.index(("PUT", "/dvr/guide?force=true")))

    def test_a_failed_add_still_fires_on_pushed_when_the_lineup_is_added(self):
        # The Add may have written the source before failing: an added lineup's cached Devices
        # answer is stale either way, so the push hook fires and the error still propagates.
        pushed = []
        self.syncer.on_pushed = lambda: pushed.append(1)
        with mock.patch.object(dvr, "add_or_update", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.syncer.add("cable", {"guide": "gracenote_xmltv"})
        self.assertEqual(pushed, [1])

    def test_a_failed_add_fires_on_pushed_even_before_its_settings_are_saved(self):
        # Round 13: an Add that fails before saving its dvr settings (a source PUT answered, then a
        # later step raised) still changed Channels DVR, and the lineup has no dvr settings yet for
        # the old guard to see: the cache drop is unconditional on the failure path.
        def strip_dvr(cfg):
            for lineup in cfg["lineups"]:
                if lineup["id"] == "cable":
                    lineup.pop("dvr", None)
        self.store.update(strip_dvr)
        pushed = []
        self.syncer.on_pushed = lambda: pushed.append(1)
        with mock.patch.object(dvr, "add_or_update", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.syncer.add("cable", {"guide": "gracenote_xmltv"})
        self.assertEqual(pushed, [1])

    def test_a_hook_failure_never_fails_the_add(self):
        # Round 22: _fire_pushed swallows hook exceptions (the cache drop only), so an Add that
        # pushed still succeeds when the hook itself raises.
        syncer = dvr.Syncer(self.store, start=False)
        syncer.on_pushed = lambda: (_ for _ in ()).throw(RuntimeError("hook boom"))
        syncer.add("cable", {"guide": "gracenote_xmltv"})
        self.assertTrue(syncer.last_result("cable")["ok"])

    def test_a_failed_ts_refresh_still_fires_on_pushed(self):
        # Round 22: the TS refresh flag is recorded before the call, so a refresh that times out
        # (but may have landed at the DVR) still drops the devices cache via the push hook.
        self.syncer.stop()   # Round 29: only the explicit pass below may call the refresh stub
        AddTests.split_config(self)
        AddTests.add(self, guide="xmltv")
        syncer = dvr.Syncer(self.store, start=False)
        syncer.mark_synced("cable")
        self.fake.requests.clear()
        pushed = []
        syncer.on_pushed = lambda: pushed.append(1)

        attempted = []

        def refresh(cfg, lineup_id, part="ts"):
            attempted.append(part)   # Round 23: only TS attempted, the failure stops the pass there
            err = dvr.DvrError("ts reload timed out")
            err.unanswered = True   # Round 29: the transport failure this case is about
            raise err

        def rename(c):
            for ch in c["channels"]:
                if ch["id"] == 3:
                    ch["name"] = "Bridge Renamed"
        self.store.update(rename)
        with mock.patch.object(dvr, "refresh_source", side_effect=refresh):
            syncer.sync_all(tick=True)
        self.assertEqual(attempted, ["ts"])
        self.assertEqual(pushed, [1])
        self.assertFalse(syncer.last_result("cable")["ok"])

    def test_failed_add_keeps_its_own_error_when_the_lineup_is_gone(self):
        def gone(store, lineup_id, opts):
            store.update(lambda cfg: cfg["lineups"].clear())
            raise dvr.DvrError("source refused", 502)
        with mock.patch.object(dvr, "add_or_update", side_effect=gone):
            with self.assertRaisesRegex(dvr.DvrError, "source refused"):
                self.syncer.add("cable", {"guide": "gracenote_xmltv"})

    def test_failed_guide_state_write_is_tried_again(self):
        self.syncer.stop()
        syncer = dvr.Syncer(self.store, xmltv_refresh=self.xmltv_calls.append,
                            events_refresh=self.events_calls.append, start=False)
        def renumber(cfg):
            cfg["channels"][0]["number"] = "150"
        self.store.update(renumber)
        with mock.patch.object(dvr, "force_guide", side_effect=dvr.DvrError("busy")), \
                mock.patch("app.config.atomic_write", side_effect=OSError("read-only")):
            syncer.sync_all()                             # owed, but not written
        self.assertFalse(os.path.exists(syncer._guide_state_path))
        with mock.patch.object(dvr, "force_guide", side_effect=dvr.DvrError("busy")):
            syncer.sync_all(tick=True)                    # nothing new: the same state, written this time
        with open(syncer._guide_state_path) as f:
            self.assertEqual(json.load(f)["owed"], ["cable"])

    def test_new_dvr_numbering_on_add_refreshes_the_dvr_guide(self):
        self.syncer.add("cable", {"guide": "gracenote_xmltv", "numbering": "ignore", "start_number": "700"})
        self.assertIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())
        self.fake.requests.clear()
        self.syncer.add("cable", {"guide": "gracenote_xmltv", "numbering": "ignore", "start_number": "700"})
        self.assertNotIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())
        self.syncer.add("cable", {"guide": "gracenote_xmltv", "numbering": "ignore", "start_number": "800"})
        self.assertIn(("PUT", "/dvr/guide?force=true"), self.fake.calls())    # only the start number moved
        self.fake.requests.clear()
        self.syncer.add("cable", {"guide": "gracenote_xmltv", "numbering": "", "start_number": ""})
        self.syncer.add("cable", {"guide": "gracenote_xmltv", "numbering": "ignore", "start_number": "101"})
        self.assertEqual(self.fake.calls().count(("PUT", "/dvr/guide?force=true")), 1)   # 101 both ways: one move

    def test_numbers_follow_the_dvr_numbering(self):
        text = ('#EXTM3U\n#EXTINF:-1 channel-id="coax-1" channel-number="101",A\nhttp://x/1\n'
                '#EXTINF:-1 channel-id="coax-2" channel-number="102",B\nhttp://x/2\n')
        self.assertEqual(dvr._numbers(text, None), {"coax-1": "101", "coax-2": "102"})
        self.assertEqual(dvr._numbers(text, 4000), {"coax-1": "4000", "coax-2": "4001"})
        freed = {}
        self.assertFalse(dvr._renumbered({"coax-1": "4000", "coax-2": "4001"}, {"coax-1": "4000"}, freed))
        self.assertEqual(freed, {"4001": "coax-2"})
        self.assertTrue(dvr._renumbered({"coax-1": "4000"}, {"coax-1": "4000", "coax-3": "4001"}, freed))
        self.assertEqual(freed, {})

    def switch_on_news(self, cfg):
        cfg["channels"][0]["group"] = "News"
        cfg["lineups"][0]["collections"] = ["News"]
        cfg["dvr_collections"] = {"News": {"mode": "mine", "slug": ""}}

    def test_switched_on_group_becomes_a_collection(self):
        self.store.update(self.switch_on_news)
        self.wait_idle()
        self.wait_idle()
        self.assertIn(("POST", "/dvr/collections/channels/new"), self.fake.calls())
        self.assertEqual([(c["name"], c["items"]) for c in self.fake.collections], [("News", ["coax-1"])])
        self.assertEqual(self.store.get()["dvr_collections"]["News"]["slug"], "100")
        self.assertEqual(self.syncer.last_result("cable")["collections_error"], "")

    def test_collection_failure_keeps_source_ok(self):
        self.fake.collections_fail = 500
        def change(cfg):
            self.switch_on_news(cfg)
            cfg["channels"][0]["name"] = "CNN HD"
        self.store.update(change)
        self.wait_idle()
        result = self.syncer.last_result("cable")
        self.assertTrue(result["ok"])
        self.assertTrue(result["refreshed"])
        self.assertIn("500", result["collections_error"])

    def test_nothing_switched_on_makes_no_collection_calls(self):
        def rename(cfg):
            cfg["channels"][0]["name"] = "CNN HD"
        self.store.update(rename)
        self.wait_idle()
        self.assertFalse([c for c in self.fake.calls() if "collections" in c[1]])

    def test_adding_a_disabled_channel_does_nothing(self):
        def add_disabled(cfg):
            cfg["channels"][1]["enabled"] = False
            cfg["lineups"][0]["channels"].append(2)
        self.store.update(add_disabled)
        self.wait_idle()
        self.assertEqual(self.fake.calls(), [])
        self.assertEqual(self.xmltv_calls, [])

    def test_guide_id_change_downloads_guide(self):
        def new_station(cfg):
            cfg["channels"][0]["guide"].update(mode="xmltv", xmltv_id="cnn2.us")
        self.store.update(new_station)
        self.wait_idle()
        self.assertIn(("PUT", "/dvr/lineups/X-coaxcable"), self.fake.calls())

    def test_new_event_on_a_slot_downloads_guide(self):
        def second_lineup(cfg):
            cfg["lineups"].append({"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [1]})
        self.store.update(second_lineup)
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})
        self.wait_idle()
        self.fake.requests.clear()
        self.xmltv_calls.clear()
        # An untagged event channel (a no-guide channel named like an event): only a full rebuild writes it.
        with mock.patch.object(events, "fingerprint",
                               lambda cfg, lineup_id: [(1, "event", "abc", "2026-10-30", "")]):
            self.syncer.on_change(None, None)     # what a provider refresh does
            self.wait_idle()
        calls = self.fake.calls()
        self.assertIn(("PUT", "/dvr/lineups/X-coaxcable"), calls)
        self.assertIn(("PUT", "/dvr/lineups/X-coaxsports"), calls)
        self.assertIn(("PUT", "/dvr/lineups/X-M3U"), calls)          # a full rebuild: the stations' programs too
        self.assertEqual(len(self.xmltv_calls), 1)   # one rebuild for both lineups
        self.assertEqual(self.events_calls, [])

    def test_unrelated_change_does_nothing(self):
        def unrelated(cfg):
            cfg["transcode"] = "720p30"
            cfg["channels"][1]["name"] = "ESPN 2"     # channel 2 is not in the lineup
        self.store.update(unrelated)
        self.wait_idle()
        self.assertEqual(self.fake.calls(), [])

    def test_errors_do_not_raise(self):
        self.fake.fail = 500

        def rename(cfg):
            cfg["channels"][0]["name"] = "CNN HD"
        self.store.update(rename)
        self.wait_idle()
        result = self.syncer.last_result("cable")
        self.assertFalse(result["ok"])
        self.assertIn("DVR is unhappy", result["error"])
        # The DVR is back: the pending change is pushed on the next sync.
        self.fake.fail = None
        self.fake.requests.clear()
        self.syncer.sync_all()
        self.assertIn(("POST", "/providers/m3u/sources/coaxcable/refresh"), self.fake.calls())

    def test_sync_now(self):
        result = self.syncer.sync_now("cable")
        self.assertTrue(result["ok"] and result["refreshed"] and result["guide_started"])
        self.assertEqual(self.fake.calls()[0], ("POST", "/providers/m3u/sources/coaxcable/refresh"))

    def test_failing_listener_does_not_break_config(self):
        self.store.listeners.insert(0, lambda old, new: 1 / 0)

        def rename(cfg):
            cfg["channels"][0]["name"] = "CNN HD"
        self.store.update(rename)
        self.assertEqual(self.store.get()["channels"][0]["name"], "CNN HD")


class TickTests(DvrTestCase):
    """The five-minute pass with no config change: quiet when nothing moved, and never a full rebuild for an event
    entry that only moved with the clock. (The game channels' events-only rebuild: tests/test_sports_outputs.py.)"""

    REFRESH = ("POST", "/providers/m3u/sources/coaxcable/refresh")

    def setUp(self):
        super().setUp()
        self.entries = [(1, "event", "k", "", "")]     # what the fake fingerprint says of the lineups
        self.xmltv_calls, self.events_calls = [], []

        def add_lineup(cfg):
            cfg["lineups"][0]["channels"].append(2)
            cfg["lineups"].append({"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [1, 2]})
        self.store.update(add_lineup)
        patch = mock.patch.object(events, "fingerprint", lambda cfg, lid: list(self.entries))
        patch.start()
        self.addCleanup(patch.stop)
        self.syncer = dvr.Syncer(self.store, debounce=0.2, xmltv_refresh=self.xmltv_calls.append,
                                 events_refresh=self.events_calls.append, start=False)
        self.syncer.add("cable", {"guide": "gracenote_xmltv"})
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})
        self.fake.requests.clear()

    def test_slot_names_are_looked_up_only_on_a_change_pass(self):
        resolved = []
        self.syncer.resolve = resolved.append
        self.syncer.sync_all(tick=True)
        self.assertEqual(resolved, [])          # the tick: no name can be new
        self.syncer.sync_all()
        self.assertEqual(len(resolved), 1)      # after a provider refresh or a config change

    def test_slot_names_are_looked_up_after_the_push(self):
        seen = []
        self.syncer.resolve = lambda cfg: seen.append(len(self.xmltv_calls))
        self.entries = [(1, "event", "new", "", "")]
        self.syncer.sync_all()
        self.assertEqual(seen, [1])             # the change reached Channels DVR before the lookup

    def test_tick_quiet_when_nothing_changed(self):
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls(), [])
        self.assertEqual(self.events_calls + self.xmltv_calls, [])

    def test_guide_field_change_still_full_refresh(self):
        def new_station(cfg):
            cfg["channels"][0]["guide"].update(mode="xmltv", xmltv_id="cnn2.us")
        self.store.update(new_station)
        self.syncer.sync_all()
        self.assertEqual(len(self.xmltv_calls), 1)
        self.assertEqual(self.events_calls, [])

    def test_tick_leaves_an_event_change_for_the_next_config_change(self):
        # A channel's dated name aged out: the tick does not start a full rebuild (it downloads every provider's
        # XMLTV); the next config-change sync still sees the difference and does.
        self.entries = [(1, "event", "old", "", "")]
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.fake.calls(), [])
        self.assertEqual(self.xmltv_calls + self.events_calls, [])
        self.syncer.sync_all()
        self.assertIn(self.REFRESH, self.fake.calls())
        self.assertEqual(len(self.xmltv_calls), 1)      # one full rebuild for both lineups
        self.assertEqual(self.events_calls, [])

    def test_run_ticks_without_a_wake(self):
        def rename(cfg):
            cfg["channels"][0]["name"] = "CNN HD"       # a playlist change no wake announced
        with mock.patch.object(dvr, "TICK_SECONDS", 0.05):
            syncer = dvr.Syncer(self.store, debounce=0.2, xmltv_refresh=self.xmltv_calls.append,
                                events_refresh=self.events_calls.append, start=False)
            syncer.baseline = self.syncer.baseline
            self.store.update(rename)
            thread = threading.Thread(target=syncer._run, daemon=True)
            thread.start()
            time.sleep(0.5)
            syncer.stop()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertIn(self.REFRESH, self.fake.calls())


class CollectionStatusTests(DvrTestCase):
    def test_collection_error_makes_no_source_sync_time(self):
        syncer = dvr.Syncer(self.store, start=False, collections_sync=lambda store: {"ok": False, "error": "boom"})
        syncer._collections(["cable"])
        self.assertIsNone(syncer.last_result("cable"))       # no "Last synced" time from a collections pass
        self.assertEqual(syncer.collections_error("cable"), "boom")

    def test_busy_from_due_to_done(self):
        seen = []
        syncer = dvr.Syncer(self.store, debounce=0.05, collections_sync=lambda store: seen.append(syncer.busy()) or {"ok": True})
        try:
            syncer.on_change(None, None)
            for _ in range(100):
                if seen:
                    break
                self.assertTrue(syncer.busy())        # never a false gap between the debounce and the pass
                time.sleep(0.01)
            self.assertEqual(seen, [True])
        finally:
            syncer.stop()

    def test_busy_while_a_sync_is_due(self):
        syncer = dvr.Syncer(self.store, start=False)
        self.assertFalse(syncer.busy())
        syncer.on_change(None, None)
        self.assertTrue(syncer.busy())


class RouteTests(DvrTestCase):
    def setUp(self):
        super().setUp()
        self.app = servermod.App(self.store, None, servermod.RingLogHandler(50))
        self.httpd = servermod.make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read())

    def test_add_status_and_sync(self):
        status, st = self.call("GET", "/api/lineups/cable/dvr")
        self.assertEqual(status, 200)
        self.assertFalse(st["in_dvr"])
        self.assertEqual(st["defaults"]["guide"], "gracenote_xmltv")
        self.assertEqual(st["defaults"]["limit"], "6")
        status, result = self.call("POST", "/api/lineups/cable/dvr", {"guide": "xmltv"})
        self.assertEqual(status, 200, result)
        self.assertTrue(result["created"])
        status, st = self.call("GET", "/api/lineups/cable/dvr")
        self.assertTrue(st["in_dvr"])
        self.assertTrue(st["last_sync"]["ok"])
        self.assertEqual(st["guide_refresh_error"], "")
        status, result = self.call("POST", "/api/lineups/cable/dvr/sync", {})
        self.assertEqual(status, 200)
        self.assertTrue(result["refreshed"])

    def raw(self, path):
        with urllib.request.urlopen(self.base + path, timeout=20) as resp:
            return resp.status, resp.read().decode()

    def test_split_lineup_output_parts(self):
        # /output/m3u/<id>.m3u is the MPEG-TS part, /output/m3u/<id>-hls.m3u the HLS part, of one
        # split lineup; a lineup id that merely ends in -hls keeps its own playlist when unsplit.
        cfg = make_config(self.fake.url)
        cfg["providers"].append(dict(configmod.default_provider(), id="fc", name="FastChannels", type="fastchannels",
                                     server="http://fc.test:5523",
                                     lines=[dict(configmod.default_line(), id="l1", name="Default", max_streams=0)]))
        cfg["channels"].append(
            dict(configmod.default_channel(), id=3, uuid="u-3", number="103", name="Bridge One",
                 streams=[{"provider": "fc", "stream_id": "x1", "format": "hls",
                           "url": "http://192.168.1.60:8765/fc/hbomax/channel-x/playlist.m3u8"}],
                 guide={"mode": "none", "station_id": "", "xmltv_id": "", "xmltv_provider": ""}))
        cfg["lineups"][0]["channels"] = [1, 3]
        cfg["lineups"][0]["direct_hls"] = True
        configmod.atomic_write(self.store.path, json.dumps(cfg).encode())
        self.store.load()
        status, ts_text = self.raw("/output/m3u/cable.m3u")
        self.assertEqual(status, 200)
        self.assertIn("/stream/u-1.ts", ts_text)
        self.assertNotIn("u-3", ts_text)
        status, hls_text = self.raw("/output/m3u/cable-hls.m3u")
        self.assertEqual(status, 200)
        self.assertIn("/stream/u-3.m3u8", hls_text)
        self.assertNotIn("u-1", hls_text)

    def in_dvr(self, groups=("News",)):
        def mutate(cfg):
            cfg["lineups"][0]["dvr"] = {"added_at": "x"}
            cfg["lineups"][0]["channels"] = [1, 2]
            cfg["channels"][0]["group"] = "News"
            cfg["channels"][1]["group"] = "Sports"
        self.store.update(mutate)

    def test_collections_list_counts(self):
        self.in_dvr()
        def renamed(cfg):
            cfg["lineups"][0]["collections"] = ["Old name"]
            cfg["dvr_collections"] = {"Old name": {"mode": "mine", "slug": "7"}}
        self.store.update(renamed)
        status, out = self.call("GET", "/api/lineups/cable/collections")
        self.assertEqual(status, 200, out)
        self.assertIs(out["syncing"], False)
        self.assertEqual([(g["name"], g["count"], g["on"], g["mode"]) for g in out["groups"]],
                         [("News", 1, False, None), ("Old name", 0, True, "mine"), ("Sports", 1, False, None)])

    def test_switch_on_needs_lineup_in_dvr(self):
        status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True})
        self.assertEqual(status, 400)

    def test_switch_on_clash_returns_409(self):
        self.in_dvr()
        self.fake.collections = [{"slug": "4", "name": "news", "items": ["fnc", "cnn"]}]
        status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True})
        self.assertEqual(status, 409, out)
        self.assertEqual(out["clash"], {"name": "news", "items": 2})
        self.assertEqual(self.store.get()["lineups"][0]["collections"], [])

    def test_switch_on_clash_shared_records_their_slug(self):
        self.in_dvr()
        self.fake.collections = [{"slug": "4", "name": "News", "items": ["fnc"]}]
        status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True, "clash": "shared"})
        self.assertEqual(status, 200, out)
        cfg = self.store.get()
        self.assertEqual(cfg["dvr_collections"]["News"], {"mode": "shared", "slug": "4", "name": "News"})
        self.assertEqual(cfg["lineups"][0]["collections"], ["News"])
        self.assertEqual(self.fake.collections[0]["items"], ["fnc"])     # items come with the sync, not here

    def test_switch_on_clash_mine_makes_separate(self):
        self.in_dvr()
        self.fake.collections = [{"slug": "4", "name": "News", "items": ["fnc"]}]
        status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True, "clash": "mine"})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.fake.collections[1]["name"], "News (coax)")
        self.assertEqual(self.store.get()["dvr_collections"]["News"],
                         {"mode": "mine", "slug": self.fake.collections[1]["slug"], "separate": True,
                          "name": "News (coax)"})

    def test_switch_on_without_clash_creates(self):
        self.in_dvr()
        status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True})
        self.assertEqual(status, 200, out)
        self.assertEqual([c["name"] for c in self.fake.collections], ["News"])
        self.assertEqual(self.store.get()["dvr_collections"]["News"]["mode"], "mine")

    def test_switch_on_known_group_asks_nothing(self):
        self.in_dvr()
        def known(cfg):
            cfg["dvr_collections"] = {"News": {"mode": "shared", "slug": "4"}}
        self.store.update(known)
        self.fake.collections = [{"slug": "4", "name": "News", "items": []}]
        status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True})
        self.assertEqual(status, 200, out)
        self.assertNotIn(("GET", "/dvr/collections/channels"), self.fake.calls())

    def test_switch_off_keeps_record_until_sync(self):
        self.in_dvr()
        self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True})
        status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": False})
        self.assertEqual(status, 200, out)
        cfg = self.store.get()
        self.assertEqual(cfg["lineups"][0]["collections"], [])
        self.assertIn("News", cfg["dvr_collections"])

    def test_mode_change_moves_entries(self):
        self.in_dvr()
        def shared(cfg):
            cfg["lineups"][0]["collections"] = ["News"]
            cfg["dvr_collections"] = {"News": {"mode": "shared", "slug": "4"}}
        self.store.update(shared)
        self.fake.collections = [{"slug": "4", "name": "News", "items": ["fnc", "coax-1"]}]
        state = os.path.join(self.tmp, "dvr_collections.json")
        configmod.atomic_write(state, json.dumps({"4": ["coax-1"]}).encode())
        status, out = self.call("POST", "/api/collections/mode", {"group": "News", "mode": "mine"})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.fake.collections[0]["items"], ["fnc"])
        self.assertEqual(self.fake.collections[1]["name"], "News (coax)")
        self.assertEqual(self.store.get()["dvr_collections"]["News"]["mode"], "mine")
        with open(state) as f:
            self.assertNotIn("4", json.load(f))

    def test_switch_on_waits_for_the_syncer(self):
        self.in_dvr()
        self.call("GET", "/api/lineups/cable/collections")      # makes the syncer
        syncer = self.app.dvr
        done = []
        with syncer.collections_lock:
            t = threading.Thread(target=lambda: done.append(
                self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True})))
            t.start()
            time.sleep(0.4)
            self.assertEqual(done, [])
        t.join(10)
        self.assertEqual(done[0][0], 200)

    def test_switch_does_not_wait_for_a_source_sync(self):
        self.in_dvr()
        self.call("GET", "/api/lineups/cable/collections")
        with self.app.dvr.lock:                       # a long source refresh or guide download in progress
            status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True})
        self.assertEqual(status, 200, out)

    def test_switch_on_refuses_a_group_the_lineup_does_not_have(self):
        self.in_dvr()
        status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "Nope", "on": True})
        self.assertEqual(status, 400, out)
        self.assertFalse([c for c in self.fake.calls() if c[0] == "POST"])
        self.assertEqual(self.store.get()["dvr_collections"], {})

    def test_switch_on_takes_back_a_collection_it_could_not_record(self):
        self.in_dvr()
        real = self.store.update
        def failing(mutate):
            if "find_lineup" in mutate.__code__.co_names and "target" in mutate.__code__.co_varnames:
                raise configmod.ConfigError("lineup deleted meanwhile")
            return real(mutate)
        self.store.update = failing
        status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True})
        self.store.update = real
        self.assertEqual(status, 400, out)
        self.assertEqual(self.fake.collections, [])                    # made, then deleted again
        self.assertIn("DELETE", [c[0] for c in self.fake.calls()])

    def test_collections_list_says_when_another_lineup_keeps_a_group(self):
        self.in_dvr()
        def two(cfg):
            cfg["lineups"].append({"id": "b", "name": "B", "guide": "per-channel", "channels": [1],
                                   "dvr": {"x": 1}, "collections": ["News"]})
            cfg["dvr_collections"] = {"News": {"mode": "mine", "slug": "7", "separate": True,
                                               "name": "News (coax)"}}
        self.store.update(two)
        status, out = self.call("GET", "/api/lineups/cable/collections")
        news = next(g for g in out["groups"] if g["name"] == "News")
        self.assertEqual((news["on"], news["elsewhere"], news["separate"], news["target"]),
                         (False, True, True, "News (coax)"))

    def test_busy_while_sync_now_runs(self):
        self.in_dvr()
        self.call("GET", "/api/lineups/cable/collections")
        syncer = self.app.dvr
        seen = []
        syncer.collections_sync = lambda store: (seen.append(syncer.busy()), {"ok": True})[1]
        syncer.sync_now("cable")
        self.assertEqual(seen, [True])
        self.assertFalse(syncer.busy())

    def test_dvr_down_on_switch_on_is_dvr_error(self):
        self.in_dvr()
        self.fake.collections_fail = 500
        status, out = self.call("POST", "/api/lineups/cable/collections", {"group": "News", "on": True})
        self.assertEqual(status, 502)
        self.assertEqual(self.store.get()["lineups"][0]["collections"], [])

    def test_errors(self):
        status, err = self.call("POST", "/api/lineups/cable/dvr", {"guide": "bogus"})
        self.assertEqual(status, 400)
        self.fake.fail = 500
        status, err = self.call("POST", "/api/lineups/cable/dvr", {"guide": "xmltv"})
        self.assertEqual(status, 502)
        self.assertIn("DVR is unhappy", err["error"])

        def no_dvr(cfg):
            cfg["channels_dvr"]["url"] = ""
        self.store.update(no_dvr)
        status, err = self.call("POST", "/api/lineups/cable/dvr", {"guide": "xmltv"})
        self.assertEqual(status, 400)
        self.assertIn("Channels DVR URL", err["error"])
        status, st = self.call("GET", "/api/lineups/cable/dvr")
        self.assertEqual((status, st["dvr_url_set"]), (200, False))
        self.assertEqual(self.call("GET", "/api/lineups/nope/dvr")[0], 404)


if __name__ == "__main__":
    unittest.main()
