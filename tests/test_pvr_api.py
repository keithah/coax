"""Kodi PVR server API (/pvr/v1): auth parity, lineups/channels, EPG, capabilities and stream kinds."""

import http.client
import json
import os
import sys
import threading
import types
import unittest
from unittest import mock

from tests.test_server_api import ApiTestCase
from tests.test_auth_server import remote
from app import config as configmod
from app import server as servermod
from app.guide import index as guide_index
from app.guide import output as real_output

PATHS = ("/pvr/v1/lineups", "/pvr/v1/lineups/main/channels", "/pvr/v1/lineups/main/epg",
         "/pvr/v1/capabilities")


class PvrCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        # ApiTestCase installs a stub app.guide.output; give it the real spine
        # functions so /pvr/v1 numbers/groups cannot drift from the M3U output.
        stub_output = self.stubs["app.guide.output"]
        for name in ("numbered", "grouped", "listed_channels", "listed", "is_game", "tvg_id",
                     "lineup_direct_hls", "_hls_main_url", "games", "carries_games"):
            if hasattr(real_output, name):
                setattr(stub_output, name, getattr(real_output, name))
        # The Guide browser is stubbed per test (programmes seam); {} until then.
        self.app._browser = types.SimpleNamespace(programmes=lambda *a: {})
        self.tunnel_httpd = None

        def seed(cfg):
            cfg["server"]["base_url"] = "http://coax:7780"
        self.store.update(seed)

    def tearDown(self):
        if self.tunnel_httpd:
            self.tunnel_httpd.shutdown()
            self.tunnel_httpd.server_close()
        super().tearDown()

    def raw(self, method, path, body=None, headers=None, port=None):
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=10)
        data = json.dumps(body).encode() if body is not None else None
        hdrs = dict({"Content-Type": "application/json"} if data else {}, **(headers or {}))
        conn.request(method, path, body=data, headers=hdrs)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        payload = json.loads(raw) if res.getheader("Content-Type", "").startswith("application/json") else raw
        return res.status, payload, res

    def login_cookie(self, port=None):
        self.app.users.add("Keith", "s3cret-pass")
        status, _data, res = self.raw("POST", "/api/auth/login", {"name": "Keith", "password": "s3cret-pass"},
                                      port=port)
        self.assertEqual(status, 200)
        return (res.getheader("Set-Cookie") or "").split(";")[0]

    def start_tunnel(self):
        self.tunnel_httpd = servermod.make_server(self.app, "127.0.0.1", 0, tunnel=True)
        threading.Thread(target=self.tunnel_httpd.serve_forever, daemon=True).start()
        return self.tunnel_httpd.server_address[1]


class PvrAuthTests(PvrCase):
    def test_local_gets_200_on_all_four(self):
        for path in PATHS:
            self.assertEqual(self.request("GET", path)[0], 200, path)

    def test_remote_unsigned_is_401_never_a_login_redirect(self):
        with remote():
            for path in PATHS:
                status, data, res = self.request("GET", path)
                self.assertEqual(status, 401, path)
                self.assertNotEqual(status, 302, path)
                self.assertIsNone(res.getheader("Location"), path)
                self.assertIn("error", data, path)

    def test_remote_with_session_cookie_gets_200(self):
        cookie = self.login_cookie()
        with remote():
            for path in PATHS:
                self.assertEqual(self.request("GET", path, headers={"Cookie": cookie})[0], 200, path)

    def test_tunnel_port_unsigned_is_401(self):
        port = self.start_tunnel()
        for path in PATHS:
            status, _data, res = self.raw("GET", path, port=port)
            self.assertEqual(status, 401, path)
            self.assertNotEqual(status, 302, path)
            self.assertIsNone(res.getheader("Location"), path)

    def test_unmatched_pvr_path_is_a_json_404(self):
        status, data, res = self.request("GET", "/pvr/v1/nope")
        self.assertEqual(status, 404)
        self.assertTrue(res.getheader("Content-Type", "").startswith("application/json"))
        self.assertIn("error", data)

    def test_no_open_paths_addition(self):
        for path in PATHS:
            self.assertNotIn(path, servermod.OPEN_PATHS)
        self.assertFalse(any(p.startswith("/pvr") for p in servermod.OPEN_PATHS))
        self.assertFalse(any(p.startswith("/pvr") for p in servermod.OPEN_PREFIXES))
        self.assertFalse(any(p.startswith("/pvr") for p in servermod.XC_PATHS))


if __name__ == "__main__":
    unittest.main()
