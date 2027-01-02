"""The Channels DVR monitor's API routes and image proxy, against the real HTTP server and a fake Channels DVR serving
tests/fixtures/dvrmon. Device (port 57000) calls are stubbed; nothing leaves 127.0.0.1."""
import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from app import auth
from app import server as servermod
from app import channels_dvr
from app import dvrmon
from app import hdhr  # noqa: F401 - loaded before ApiTestCase puts its stub providers in sys.modules
from app import viewers
from tests.test_dvrmon import NOW, PATHS, fixture
from tests.test_server_api import ApiTestCase

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 100


class FakeDvr:
    """Answers the fixture paths as JSON, a few image paths as bytes, and records every request."""

    def __init__(self):
        self.requests = []
        self.data = {p: fixture(f) for p, f in PATHS.items()}
        self.images = {"/dvr/uploads/12/content": ("image/png", PNG), "/dvr/files/5940/preview.jpg": ("image/jpeg", PNG),
                       "/logo.svg": ("image/svg+xml", b"<svg/>"), "/big.png": ("image/png", b"x" * (3 * 1024 * 1024))}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self, method):
                fake.requests.append((method, self.path))
                if self.path in fake.images:
                    ctype, payload = fake.images[self.path]
                    status = 200
                elif method == "PUT" and self.path == "/dvr/clients/info/a1/alias":
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    fake.data["/dvr/clients/info"][0]["alias"] = body["Alias"]
                    ctype, payload, status = "application/json", b"{}", 200
                elif method == "GET" and self.path in fake.data:
                    ctype, payload, status = "application/json", json.dumps(fake.data[self.path]).encode(), 200
                elif method in ("PUT", "DELETE") and self.path.startswith("/dvr/jobs/"):
                    ctype, payload, status = "application/json", b"{}", 200
                else:
                    ctype, payload, status = "text/plain", b"not found", 404
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self._handle("GET")

            def do_PUT(self):
                self._handle("PUT")

            def do_DELETE(self):
                self._handle("DELETE")

            def log_message(self, *args):
                pass

        class Server(HTTPServer):
            def server_bind(self):
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class DvrMonitorRoutes(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeDvr()
        self.addCleanup(self.fake.close)
        self.store.update(lambda cfg: cfg.setdefault("channels_dvr", {}).__setitem__("url", self.fake.url))
        self.device_posts = []
        self.mon = dvrmon.Monitor(
            self.dir, lambda m, p: channels_dvr._call(self.store.get(), m, p, timeout=5),
            device_get=lambda ip, path, timeout: {"status": "playing", "channel": {"number": "2.1"}},
            device_post=lambda ip, path, timeout: self.device_posts.append((ip, path)), clock=lambda: NOW)
        self.app.dvrmon = self.mon
        self.mon.touch()
        self.mon.poll()

    def test_provider_answer_has_the_signal_figures_of_a_tuner(self):
        self.store.update(lambda cfg: cfg.setdefault("providers", []).append(
            {"id": "t1", "type": "hdhomerun", "name": "Antenna", "server": "http://127.0.0.1:1",
             "lines": [{"id": "l1", "name": "Tuner", "max_streams": 0}]}))
        self.app.signals = mock.Mock(provider=lambda pid: {"2.1": {"strength": 100, "quality": 73}})
        status, data, _ = self.request("GET", "/api/providers/t1")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["signal"], {"2.1": {"strength": 100, "quality": 73}})
        self.app.signals = None
        self.assertNotIn("signal", self.request("GET", "/api/providers/t1")[1])

    def test_monitor_snapshot_touches(self):
        self.mon._touched = float("-inf")
        status, data, _ = self.request("GET", "/api/dvr/monitor")
        self.assertEqual(status, 200, data)
        self.assertTrue(data["enabled"])
        self.assertTrue(data["now_playing"])
        self.assertEqual(self.mon._touched, NOW)

    def test_monitor_names_the_coax_channel_behind_a_live_play(self):
        plays = [{"kind": "live", "device_id": "M3U-coax", "channel": "427"},
                 {"kind": "live", "device_id": "other", "channel": "427"}]
        maps = {"M3U-coax": {"427": 12}}
        with mock.patch.object(self.app.dvrmon, "snapshot", return_value={"now_playing": plays}), \
                mock.patch.dict(viewers._dvr, maps=maps):
            body = self.request("GET", "/api/dvr/monitor")[1]
        self.assertEqual([p.get("coax_id") for p in body["now_playing"]], [12, None])

    def test_four_viewers_join_a_split_source_before_the_watcher_cache_is_ready(self):
        device = "M3U-coaxmainhls"
        self.fake.data["/devices"].append({"DeviceID": device, "Channels": [{"GuideNumber": "1111", "ID": "coax-12"}]})
        self.mon._cache.pop("devices")
        streams = []
        for i, source in enumerate([device] * 4 + ["M3U-other"]):
            key = f"7-ch1111-d{source}-session{i}"
            text = f"Watching ch1111 CNN from Room {i}"
            streams.append({"key": key, "activity": text, "kind": "live", "channel": "1111",
                            "tuner": {"device_id": source, "channel": "1111"}})
        self.fake.data["/dvr/activity"]["streams"] = streams
        self.fake.data["/dvr"]["activity"] = {s["key"]: s["activity"] for s in streams}
        self.mon.poll()
        place = {"org": "Example ISP", "city": "Portland"}
        with mock.patch.dict(viewers._dvr, maps={}), mock.patch.object(viewers, "describe", return_value={"location": place}):
            plays = self.request("GET", "/api/dvr/monitor")[1]["now_playing"]
        self.assertEqual([p.get("coax_id") for p in plays], [12, 12, 12, 12, None])
        self.assertTrue(all(p["location"] == place for p in plays))

    def test_coax_and_dvr_connections_to_the_stream_address_are_not_viewers(self):
        self.store.update(lambda cfg: (
            cfg.setdefault("server", {}).__setitem__("base_url", "http://192.168.1.20:7780"),
            cfg.setdefault("channels_dvr", {}).__setitem__("url", "http://192.168.1.10:8089"),
            cfg.setdefault("providers", []).append({"id": "d1", "type": "dvrhdhr", "name": "DVR tuners",
                                                    "server": "http://192.168.1.10:8089",
                                                    "lines": [{"id": "l1", "name": "Tuner", "max_streams": 0}]})))

        def shown(keys, playing=()):
            plays = [{"kind": "live", "key": k} for k in keys]
            self.app.hub = mock.Mock(playing=lambda: list(playing))
            with mock.patch.object(self.app.dvrmon, "snapshot", return_value={"now_playing": plays}):
                return [p["key"] for p in self.request("GET", "/api/dvr/monitor")[1]["now_playing"]]

        key = "6-stream-107AD491-11.1-%s"
        coax, dvr, other, gateway = (key % ip for ip in ("192.168.1.20", "192.168.1.10", "192.168.1.55", "172.18.0.1"))
        app = "3-stream-107AD491-11.1-192.168.1.20"   # a Channels app, not a plain connection
        on = [("d1", "107AD491/11.1")]
        self.assertEqual(shown([coax, dvr, other, app]), [other, app])
        self.assertEqual(shown([gateway], on), [])
        self.assertEqual(shown([gateway, other], on), [other])
        self.assertEqual(shown([coax, other], on), [other])              # coax's is already out: nothing more
        self.assertEqual(shown([other]), [other])                        # nothing plays through coax
        self.assertEqual(shown([other], [("d1", "107AD491/2.1")]), [other])
        self.assertEqual(shown([other], [("x", "107AD491/11.1")]), [other])

    def viewer_keys(self, keys, playing, base="http://192.168.1.20:7780", url="http://192.168.1.10:8089",
                    toward="172.18.0.2", gateways=("172.18.0.1",)):
        self.store.update(lambda cfg: (
            cfg.setdefault("server", {}).__setitem__("base_url", base),
            cfg.setdefault("channels_dvr", {}).__setitem__("url", url),
            cfg.__setitem__("providers", [{"id": "d1", "type": "dvrhdhr", "name": "DVR tuners", "server": url,
                                           "lines": [{"id": "l1", "name": "Tuner", "max_streams": 0}]}])))
        self.app.hub = mock.Mock(playing=lambda: list(playing))
        plays = [{"kind": "live", "key": "6-stream-107AD491-11.1-" + ip} for ip in keys]
        with mock.patch.object(servermod, "address_toward", lambda ip: ip if ip == "127.0.0.1" else toward), \
                mock.patch.object(hdhr, "_gateways", lambda: set(gateways)), \
                mock.patch.object(self.app.dvrmon, "snapshot", return_value={"now_playing": plays}):
            body = self.request("GET", "/api/dvr/monitor")[1]
        return [p["key"].rsplit("-", 1)[1] for p in body["now_playing"]]

    def test_which_connection_is_coaxs_does_not_depend_on_the_order(self):
        on = [("d1", "107AD491/11.1")]
        other, gateway, own, dvr = "192.168.1.55", "172.18.0.1", "172.18.0.2", "192.168.1.10"
        for keys in ([other, gateway], [gateway, other]):
            self.assertEqual(self.viewer_keys(keys, on), [other], keys)
        for keys in ([other, own], [own, other], [gateway, own]):     # coax's container address beats a gateway
            self.assertEqual(self.viewer_keys(keys, on), [k for k in keys if k != own], keys)
        self.assertEqual(self.viewer_keys([own], []), [])
        self.assertEqual(self.viewer_keys([other], on), [])           # nothing matches: one, so the count is right
        # the DVR's own connection is left out without using up coax's one
        for keys in ([dvr, gateway], [gateway, dvr], ["127.0.0.1", gateway]):
            self.assertEqual(self.viewer_keys(keys, on), [], keys)
        # loopback is the DVR's, not coax's, unless the DVR is set at loopback and the two share it
        self.assertEqual(self.viewer_keys(["127.0.0.1", other], on), [])
        self.assertEqual(self.viewer_keys(["127.0.0.1", other], on, url="http://127.0.0.1:8089"), [other])
        # coax and the DVR on one address (host network): that one is coax's
        self.assertEqual(self.viewer_keys([dvr, other], on, toward=dvr), [other])

    def test_an_unresolved_base_url_is_not_reported_as_the_dvr(self):
        with mock.patch.object(hdhr.log, "warning") as warned:
            self.viewer_keys(["192.168.1.55"], [], base="http://coax.invalid:7780")
        warned.assert_not_called()

    def test_a_real_read_joins_its_coax_play_and_names_the_viewer_the_same(self):
        maps = {"M3U-coaxmain": {"63": 12}}   # what viewers.dvr_read builds from the source's channel list
        with mock.patch.dict(viewers._dvr, maps=maps):
            plays = self.request("GET", "/api/dvr/monitor")[1]["now_playing"]
        joined = [p for p in plays if p.get("coax_id") == 12]
        # The page matches a play to the Status card's watcher by name, so both readers must agree on it.
        streams = [s for s in fixture(PATHS["/dvr/activity"])["streams"]]
        named = viewers.watchers_from(streams, fixture(PATHS["/dvr/clients/info"]), maps)
        self.assertEqual([p["client"] for p in joined], [w["name"] for w in named[12]])

    def test_stop_uses_the_monitors_address(self):
        status, data, _ = self.request("POST", "/api/dvr/monitor/stop", {"key": "no-such-key"})
        self.assertEqual(status, 404, data)
        status, data, _ = self.request("POST", "/api/dvr/monitor/stop", {"key": 5})
        self.assertEqual(status, 400, data)
        playing = next(p for p in self.request("GET", "/api/dvr/monitor")[1]["now_playing"] if p["stoppable"])
        status, data, _ = self.request("POST", "/api/dvr/monitor/stop", {"key": playing["key"], "ip": "10.9.9.9"})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.device_posts, [(playing["ip"], "/api/stop")])

    def test_job_actions(self):
        status, data, _ = self.request("POST", "/api/dvr/jobs/cancel", {"id": "1797130800-ch2.1"})
        self.assertEqual(status, 200, data)
        self.assertIn(("DELETE", "/dvr/jobs/1797130800-ch2.1"), self.fake.requests)
        status, data, _ = self.request("POST", "/api/dvr/jobs/skip", {"id": "1797130800-ch2.1"})
        self.assertEqual(status, 409, data)
        status, data, _ = self.request("POST", "/api/dvr/jobs/stop", {"id": "../../dvr"})
        self.assertEqual(status, 400, data)
        status, _, _ = self.request("POST", "/api/dvr/jobs/delete", {"id": "1797130800-ch2.1"})
        self.assertEqual(status, 404)

    def test_device_alias_keeps_the_original_history_and_live_identity(self):
        path = "/api/dvr/clients/rename"
        device = "Den Streamer"
        for client in (device, "Other"):
            self.mon._write(dict(client=client, started=NOW - 4000, ended=NOW - 400, watched_s=3600, title="News"))
        for bad in (None, [], "x" * 129, "two\nlines"):
            self.assertEqual(self.request("POST", path, {"cid": "a1", "alias": bad})[0], 400)
        self.assertEqual(self.request("POST", path, {"cid": "a1", "alias": "Living room TV"})[0], 200)
        self.assertEqual(self.fake.data["/dvr/clients/info"][0]["alias"], "Living room TV")
        history = self.request("GET", "/api/dvr/history?device=Den%20Streamer&q=living")[1]
        self.assertEqual((history["stats"]["hours"], history["total"]), (1, 1))
        self.assertEqual(history["sessions"][0]["client"], device)
        self.assertEqual(history["stats"]["average_seconds"], 3600)
        monitor = self.request("GET", "/api/dvr/monitor")[1]
        play, = [p for p in monitor["now_playing"] if p.get("client") == device]
        self.assertEqual((play["client"], play["alias"]), (device, "Living room TV"))
        self.assertEqual(history["aliases"][device], "Living room TV")
        self.assertEqual(history["cid"], "a1")
        self.fake.data["/dvr/clients/info"].append({"hostname": device, "id": "other"})
        self.mon._cache.pop("clients")
        self.mon.poll()
        self.assertNotIn("cid", self.request("GET", "/api/dvr/history?device=Den%20Streamer")[1])

    def test_coax_clear_stream_controls_survive_refresh_and_link_to_live_stats(self):
        from tests.web_browser import chromium

        device, _ = self.app.devices.create(self.app.users.default()["id"], "Room 1", "tv", "viewer")
        client = dict(viewer_id="one", viewer_user="Sam", ip="192.168.1.2", location={"org": "Example ISP"},
                      app=dict(coax_device=device, device="Room 1", channel="Sports", height=720, stream="ts"))
        session = dict(channel_id=5555, channel="Sports", provider="Panel", clients=[client], feeds=[], bytes=0)

        def status(route):
            session["bytes"] += 1000000
            route.fulfill(json=dict(sessions=[session], lines=[], refresh={}, channels=dict(total=1, enabled=1)))

        with mock.patch.object(viewers, "describe", return_value={}), chromium() as browser:
            page = browser.new_page()
            page.set_default_timeout(15000)
            page.route("**/api/network*", lambda r: r.fulfill(json={}))
            page.route("**/api/status", status)
            page.goto("http://127.0.0.1:%d/#/status" % self.port)
            page.locator(".stream-details > summary").click()
            link = 'a[href="#/dvr?coax=' + device + '"]'
            for selector in (".stream-details > summary", '[data-viewer="one"]', link):
                control = page.locator(selector)
                control.focus()
                previous = control.element_handle()
                previous.wait_for_element_state("hidden")
                page.wait_for_selector(selector + ":focus")
                self.assertTrue(page.locator(".stream-details").evaluate("el => el.open"))
            page.locator(link).click()
            page.wait_for_selector('#dvrLive h2:has-text("Sports")')
            live = page.locator("#dvrLive").text_content()
            for detail in ("Example ISP", "192.168.1.2", "720p", "ts"):
                self.assertIn(detail, live)

    def test_open_a_live_device_rename_and_return_to_status(self):
        from tests.web_browser import chromium

        with mock.patch.object(viewers, "describe", return_value={}), chromium() as browser:
            page = browser.new_page()
            page.set_default_timeout(15000)
            page.route("**/api/network*", lambda r: r.fulfill(json={}))
            page.route("**/api/status", lambda r: r.fulfill(json={"sessions": [], "lines": [], "refresh": {},
                                                                   "channels": {"total": 0, "enabled": 0}}))
            page.goto("http://127.0.0.1:%d/#/status" % self.port)
            page.locator("a.dvr-device-link", has_text="Den Streamer").first.click()
            page.wait_for_selector("#dvrLive h2")
            page.wait_for_selector("#dvrRename:enabled")
            self.assertIn("device=Den%20Streamer", page.url)
            self.assertEqual(page.locator("#dvrCount").text_content(), "0 sessions")
            page.locator("#dvrRename").click()
            page.route("**/api/dvr/clients/rename*", lambda r: r.fulfill(status=409, json={"error": "Name conflict"}), times=1)
            page.locator("[name=alias]").fill("First try")
            page.locator("[name=alias]").press("Enter")
            page.wait_for_selector('#dvrRenameForm [role=alert]:not(:empty)')
            page.wait_for_selector('button[form=dvrRenameForm]:enabled')
            self.assertEqual(page.locator("[name=alias]").input_value(), "First try")
            page.locator("[name=alias]").fill("Room 1 & TV")
            page.locator("[name=alias]").press("Enter")
            page.wait_for_selector('#dvrTitle:has-text("Room 1 & TV")')
            page.locator("#dvrQ").fill("Evening news")
            page.locator("#dvrDev").select_option("")
            page.wait_for_selector("#dvrDev:focus")
            self.assertEqual(page.locator("#dvrQ").input_value(), "Evening news")
            page.go_back()
            page.wait_for_selector("#dvrLive h2")
            self.assertEqual(page.locator("#dvrQ").input_value(), "Evening news")
            page.go_back()
            page.locator("a.dvr-device-link", has_text="Room 1 & TV").first.wait_for()

    def test_history(self):
        status, data, _ = self.request("GET", "/api/dvr/history?days=30&limit=10")
        self.assertEqual(status, 200, data)
        self.assertEqual(set(data), {"sessions", "total", "stats", "devices"})
        status, data, _ = self.request("GET", "/api/dvr/history?days=week")
        self.assertEqual(status, 400, data)

    def test_art_relative_logo_is_fetched_from_the_dvr_and_cached(self):
        status, body, res = self.request("GET", "/api/dvr/art/logo/1003")
        self.assertEqual((status, body, res.getheader("Content-Type")), (200, PNG, "image/png"))
        self.assertIn("max-age=600", res.getheader("Cache-Control"))
        fetches = len([r for r in self.fake.requests if r[1] == "/dvr/uploads/12/content"])
        self.assertEqual(self.request("GET", "/api/dvr/art/logo/1003")[0], 200)
        self.assertEqual(len([r for r in self.fake.requests if r[1] == "/dvr/uploads/12/content"]), fetches)
        status, body, _ = self.request("GET", "/api/dvr/art/file/5940")
        self.assertEqual((status, body), (200, PNG))

    def test_art_refuses_unknown_bad_and_unsafe(self):
        for path in ("/api/dvr/art/logo/999", "/api/dvr/art/file/abc", "/api/dvr/art/logo/..",
                     "/api/dvr/art/job/1797112800-ch63", "/api/dvr/art/other/1"):
            self.assertEqual(self.request("GET", path)[0], 404, path)
        channels = self.fake.data["/dvr/guide/channels"]
        channels["63"]["Image"] = self.fake.url + "/logo.svg"
        channels["2.1"]["Image"] = self.fake.url + "/big.png"
        channels["1003"]["Image"] = "file:///etc/passwd"
        self.mon._cache.pop("channels", None)
        self.mon.poll()
        self.assertEqual(self.request("GET", "/api/dvr/art/logo/63")[0], 404)
        self.assertEqual(self.request("GET", "/api/dvr/art/logo/2.1")[0], 502)
        self.assertEqual(self.request("GET", "/api/dvr/art/logo/1003")[0], 404)

    def test_routes_need_sign_in(self):
        with mock.patch.object(auth, "is_local_ip", return_value=False):
            for method, path in (("GET", "/api/dvr/monitor"), ("GET", "/api/dvr/history"), ("POST", "/api/dvr/clients/rename"),
                                 ("GET", "/api/dvr/art/logo/1003"), ("POST", "/api/dvr/monitor/stop")):
                self.assertEqual(self.request(method, path, {} if method == "POST" else None)[0], 401, path)
