"""The Channels DVR monitor's API routes and image proxy, against the real HTTP server and a fake Channels DVR serving
tests/fixtures/dvrmon. Device (port 57000) calls are stubbed; nothing leaves 127.0.0.1."""
import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from app import auth
from app import channels_dvr
from app import dvrmon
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
            for method, path in (("GET", "/api/dvr/monitor"), ("GET", "/api/dvr/history"),
                                 ("GET", "/api/dvr/art/logo/1003"), ("POST", "/api/dvr/monitor/stop")):
                self.assertEqual(self.request(method, path, {} if method == "POST" else None)[0], 401, path)
