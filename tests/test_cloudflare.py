"""Account mode: Test and Connect against a fake Cloudflare API."""
import json
import re
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from app import cloudflare
from app import config as configmod
from tests.test_server_api import ApiTestCase

TOKEN = "cf-api-token-1"


class FakeCloudflare:
    """Just enough of api.cloudflare.com/client/v4 for Test and Connect."""

    def __init__(self):
        self.zones = [{"id": "zone1", "name": "example.com", "account": {"id": "acc1", "name": "Home"}}]
        self.tunnels = {}       # id -> {"id", "name", "deleted_at", "config"}
        self.records = []       # {"id", "type", "name", "content", "proxied"}
        self.dns_forbidden = False
        self.zone_hidden = False   # a token with tunnel rights but no zone rights
        self.calls = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, result=None, errors=None):
                body = json.dumps({"success": status < 400, "result": result,
                                   "errors": errors or [], "messages": []}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _route(self, method):
                path, _, query = self.path.partition("?")
                q = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.calls.append((method, path, q, body))
                if self.headers.get("Authorization") != "Bearer " + TOKEN:
                    return self._send(401, errors=[{"code": 1000, "message": "Invalid API Token"}])
                path = path[len("/client/v4"):]
                if path == "/user/tokens/verify":
                    return self._send(200, {"id": "tok", "status": "active"})
                if path == "/zones":
                    if fake.zone_hidden:
                        return self._send(200, [])
                    return self._send(200, [z for z in fake.zones if z["name"] == q.get("name")])
                if path == "/accounts":
                    return self._send(200, [{"id": "acc1", "name": "Home"}])
                m = re.fullmatch(r"/zones/zone1/dns_records/([^/]+)", path)
                if m and method == "PATCH":
                    rec = next(r for r in fake.records if r["id"] == m.group(1))
                    rec.update(body)
                    return self._send(200, rec)
                m = re.fullmatch(r"/accounts/acc1/cfd_tunnel(?:/([^/]+))?(/token|/configurations)?", path)
                if m:
                    tid, sub = m.groups()
                    if method == "POST" and not tid:
                        t = {"id": str(uuid.uuid4()), "name": body["name"], "deleted_at": None, "config": None}
                        fake.tunnels[t["id"]] = t
                        return self._send(200, dict(t, token="tun-token-" + t["id"][:8]))
                    if method == "GET" and not tid:
                        found = [t for t in fake.tunnels.values()
                                 if (not q.get("name") or t["name"] == q["name"])
                                 and not (q.get("is_deleted") == "false" and t["deleted_at"])]
                        return self._send(200, found)
                    t = fake.tunnels.get(tid)
                    if t is None:
                        return self._send(404, errors=[{"code": 1003, "message": "Tunnel not found"}])
                    if sub == "/token":
                        return self._send(200, "tun-token-" + tid[:8])
                    if sub == "/configurations" and method == "PUT":
                        t["config"] = body["config"]
                        return self._send(200, {"tunnel_id": tid, "config": body["config"]})
                    return self._send(200, t)
                if path == "/zones/zone1/dns_records":
                    if fake.dns_forbidden:
                        return self._send(403, errors=[{"code": 10000, "message": "Authentication error"}])
                    if method == "GET":
                        return self._send(200, [r for r in fake.records if r["name"] == q.get("name")])
                    record = dict(body, id="rec%d" % (len(fake.records) + 1))
                    fake.records.append(record)
                    return self._send(200, record)
                return self._send(404, errors=[{"code": 7003, "message": "No route"}])

            def do_GET(self):
                self._route("GET")

            def do_POST(self):
                self._route("POST")

            def do_PUT(self):
                self._route("PUT")

            def do_PATCH(self):
                self._route("PATCH")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d/client/v4" % self.httpd.server_address[1]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class CloudflareTests(unittest.TestCase):
    def setUp(self):
        self.cf = FakeCloudflare()
        self.api = mock.patch.object(cloudflare, "API", self.cf.base)
        self.api.start()

    def tearDown(self):
        self.api.stop()
        self.cf.close()

    def test_test_finds_zone_and_reports_access(self):
        out = cloudflare.test(TOKEN, "coax.example.com")
        self.assertTrue(out["ok"], out)
        self.assertEqual((out["zone"], out["account"]), ("example.com", "Home"))
        self.assertTrue(out["tunnels"])
        self.assertTrue(out["dns"])
        self.assertFalse(any(c[0] != "GET" for c in self.cf.calls), "Test only reads")

    def test_test_never_claims_edit_access(self):
        out = cloudflare.test(TOKEN, "coax.example.com")   # listing tunnels only proves Read; Connect needs Edit
        self.assertNotIn("can manage tunnels", out["message"])
        self.assertIn("Edit", out["message"])

    def test_distinct_hostnames_get_distinct_tunnels(self):
        self.assertNotEqual(cloudflare.tunnel_name("a.b.example.com"), cloudflare.tunnel_name("a-b.example.com"))
        self.assertNotEqual(cloudflare.tunnel_name("a--b.example.com"), cloudflare.tunnel_name("a-b.example.com"))
        self.assertEqual(cloudflare.tunnel_name("coax.example.com"), "coax-coax-example-com")

    def test_test_bad_token_and_unknown_zone(self):
        self.assertFalse(cloudflare.test("wrong", "coax.example.com")["ok"])
        out = cloudflare.test(TOKEN, "coax.other.org")
        self.assertFalse(out["ok"])
        self.assertIn("other.org", out["message"])

    def test_connect_creates_tunnel_config_and_record(self):
        out = cloudflare.connect(TOKEN, "coax.example.com", {})
        self.assertEqual(len(self.cf.tunnels), 1)
        tunnel = next(iter(self.cf.tunnels.values()))
        self.assertEqual(tunnel["name"], "coax-coax-example-com")
        self.assertEqual(tunnel["config"]["ingress"], [
            {"hostname": "coax.example.com", "service": "http://127.0.0.1:7781", "originRequest": {}},
            {"service": "http_status:404"}])
        self.assertEqual(self.cf.records, [{"type": "CNAME", "name": "coax.example.com", "proxied": True,
                                            "content": tunnel["id"] + ".cfargotunnel.com", "id": "rec1"}])
        self.assertEqual(out["dns"], "created")
        self.assertEqual((out["account_id"], out["zone_id"], out["tunnel_id"], out["dns_record_id"]),
                         ("acc1", "zone1", tunnel["id"], "rec1"))
        self.assertEqual(out["tunnel_token"], "tun-token-" + tunnel["id"][:8])

    def test_connect_twice_reuses_tunnel_and_record(self):
        first = cloudflare.connect(TOKEN, "coax.example.com", {})
        again = cloudflare.connect(TOKEN, "coax.example.com", first)
        self.assertEqual(len(self.cf.tunnels), 1)
        self.assertEqual(len(self.cf.records), 1)
        self.assertEqual(again["tunnel_id"], first["tunnel_id"])
        self.assertEqual(again["dns"], "exists")
        fresh = cloudflare.connect(TOKEN, "coax.example.com", {})   # nothing saved: found by name
        self.assertEqual(fresh["tunnel_id"], first["tunnel_id"])
        self.assertEqual(len(self.cf.tunnels), 1)

    def test_other_record_is_never_changed(self):
        self.cf.records.append({"id": "mine", "type": "A", "name": "coax.example.com", "content": "203.0.113.9",
                                "proxied": False})
        out = cloudflare.connect(TOKEN, "coax.example.com", {})
        self.assertEqual(out["dns"], "conflict")
        self.assertEqual(self.cf.records, [{"id": "mine", "type": "A", "name": "coax.example.com",
                                            "content": "203.0.113.9", "proxied": False}])
        self.assertIn("203.0.113.9", out["message"])
        self.assertEqual(out["dns_record_id"], "")

    def test_no_dns_permission_gives_manual_record(self):
        self.cf.dns_forbidden = True
        out = cloudflare.connect(TOKEN, "coax.example.com", {})
        self.assertEqual(out["dns"], "manual")
        tid = next(iter(self.cf.tunnels))
        self.assertEqual(out["record"], {"type": "CNAME", "name": "coax.example.com",
                                         "content": tid + ".cfargotunnel.com", "proxied": True})
        self.assertTrue(out["tunnel_token"])   # the tunnel itself still works

    def test_tunnel_only_token_connects_with_manual_record(self):
        self.cf.zone_hidden = True
        out = cloudflare.connect(TOKEN, "coax.example.com", {})
        self.assertEqual(len(self.cf.tunnels), 1)
        self.assertEqual(out["dns"], "manual")
        self.assertEqual(out["account_id"], "acc1")
        self.assertTrue(out["tunnel_token"])
        self.assertEqual(self.cf.records, [])

    def test_own_record_follows_a_replaced_tunnel(self):
        first = cloudflare.connect(TOKEN, "coax.example.com", {})
        self.cf.tunnels[first["tunnel_id"]]["deleted_at"] = "2026-12-08T00:00:00Z"   # deleted in the dashboard
        again = cloudflare.connect(TOKEN, "coax.example.com", first)
        self.assertNotEqual(again["tunnel_id"], first["tunnel_id"])
        self.assertEqual(again["dns"], "updated")
        self.assertEqual(len(self.cf.records), 1)
        self.assertEqual(self.cf.records[0]["content"], again["tunnel_id"] + ".cfargotunnel.com")

    def test_apex_hostname_finds_its_zone(self):
        self.assertEqual(cloudflare.test(TOKEN, "example.com")["zone"], "example.com")


class CloudflareApiTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.cf = FakeCloudflare()
        self.api = mock.patch.object(cloudflare, "API", self.cf.base)
        self.api.start()

    def tearDown(self):
        self.api.stop()
        self.cf.close()
        super().tearDown()

    def test_connect_route_saves_and_masks(self):
        self.assertEqual(self.request("POST", "/api/tunnel/connect",
                                      {"api_token": TOKEN, "hostname": "coax.example.com"})[0], 400)  # no account
        self.app.users.add("helper", "longpassword")
        status, data, _ = self.request("POST", "/api/tunnel/connect",
                                       {"api_token": TOKEN, "hostname": "Coax.Example.com"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["dns"], "created")
        self.assertNotIn(TOKEN, json.dumps(data))
        self.assertNotIn("tun-token-", json.dumps(data))
        saved = self.store.get()["tunnel"]
        self.assertEqual((saved["mode"], saved["hostname"], saved["api_token"]), ("account", "coax.example.com", TOKEN))
        self.assertTrue(saved["tunnel_token"].startswith("tun-token-"))
        # Test with the mask uses the saved token
        status, data, _ = self.request("POST", "/api/tunnel/test",
                                       {"api_token": configmod.MASK, "hostname": "coax.example.com"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"], data)

    def test_connect_failure_is_an_error_not_a_save(self):
        self.app.users.add("helper", "longpassword")
        status, data, _ = self.request("POST", "/api/tunnel/connect",
                                       {"api_token": "wrong", "hostname": "coax.example.com"})
        self.assertEqual(status, 400, data)
        self.assertEqual(self.store.get()["tunnel"]["mode"], "off")


if __name__ == "__main__":
    unittest.main()
