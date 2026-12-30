"""Tests for app.channels_dvr against a fake Channels DVR server on localhost."""

import errno
import io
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
from urllib.parse import parse_qs, unquote, urlparse

from app import channels_dvr as dvr
from app import config as configmod
from app import dvradmin, dvrmon
from app import server as servermod
from app.guide import events, output


class _RecordedRequest(tuple):
    """A recorded request (method, path, body, User-Agent) carrying the raw body and headers.

    The tuple stays length 4 so existing unpacking (``m, p, b, ua``) keeps working; binary
    and multipart requests are available as ``.raw`` / ``.headers`` (and via
    ``FakeDvr.raw_requests``). ``body`` is parsed JSON for JSON requests, the raw bytes otherwise.
    """


class FakeDvr:
    """Records every request. Sources live in self.sources; /dvr/lineups maps device ids to lineup ids."""

    def __init__(self):
        self.requests = []
        self.sources = {}
        self.lineups = {}
        self.fail = None          # status code to answer every request with
        self.fail_paths = []      # substrings: a request whose path contains one answers 500 (still recorded)
        self.collections = []     # Channel collections
        self.collections_fail = None
        self.device_channels = {}  # device id -> [answer, ...] of /devices/<id>/channels, the last one repeated
        self.device_guide = {}     # device id -> rows of /devices/<id>/guide
        self.jobs = []             # recording jobs: POST /dvr/jobs/new adds one with an ID, DELETE removes it
        self.padding = {"start": "10", "end": "30"}   # GET /dvr's default padding, strings as Channels DVR sends
        self.path = "/mnt/channels-dvr"               # GET /dvr's storage path
        self.last_backup = "2026-12-12T03:00:00Z"     # GET /dvr's last_backup
        self.backups = [{"Name": "backup-2026-12-11.zip", "Time": "2026-12-11T03:00:00Z"},
                        {"Name": "backup-2026-12-12.zip", "Time": "2026-12-12T03:00:00Z"}]
        self.clients = [{"id": "cid-old", "hostname": "Old", "connected": False, "seen_at": 100},
                        {"id": "cid-live", "hostname": "Live", "connected": True, "seen_at": 200}]
        self.client_settings = {"global": {"downloads.path": "/mnt/channels-dvr"},
                                "cid1": {"foo.bar": "baz"},
                                "cid-empty": {}}
        self.trash = [{"Name": "deleted-movie.mp4", "deleted": "2026-12-10T00:00:00Z"}]
        self.missing = [{"id": "missing-1", "path": "/media/missing.mp4"}]
        self.frames = {"detected": [{"id": "frame-1"}], "count": 1}
        self.prune_answer = {"pruned": []}              # PUT /dvr/pruner/deleted's answer; tests set it
        self.up = True                                  # restore state machine: PUT restore/upload sets False, POST /dvr sets True
        self.fail_restore_answer = False                # one-shot: PUT /backups/restore is recorded then its answer dropped
        self.reenable_works = True                      # False: POST /dvr answers but the DVR stays down (still-down tests)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self, method):
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
                    raw = b""                                   # restore-upload body (chunked framing)
                    while True:
                        size = int(self.rfile.readline().strip() or b"0", 16)
                        if not size:
                            self.rfile.readline()               # trailing CRLF after the 0 chunk
                            break
                        raw += self.rfile.read(size)
                        self.rfile.readline()                   # CRLF after each chunk
                else:
                    raw = self.rfile.read(length) if length else b""
                headers = {k: v for k, v in self.headers.items()}
                ctype = (self.headers.get("Content-Type") or "").lower()
                body = None
                if raw:
                    if "application/json" in ctype or "+json" in ctype or not ctype:
                        try:
                            body = json.loads(raw)
                        except ValueError:
                            body = raw
                    else:
                        body = raw
                recorded = _RecordedRequest((method, self.path, body, self.headers.get("User-Agent")))
                recorded.raw = raw
                recorded.headers = headers
                fake.requests.append(recorded)
                status, data = fake.answer(method, self.path, body)
                if getattr(fake, "fail_restore_answer", False) and method == "PUT" \
                        and self.path == "/backups/restore":
                    fake.fail_restore_answer = False    # one-shot: recorded above, now drop the answer
                    self.close_connection = True
                    return
                if isinstance(data, (bytes, bytearray)):
                    payload = bytes(data)
                    resp_ctype = getattr(fake, "binary_content_type", "application/octet-stream")
                else:
                    payload = json.dumps(data).encode()
                    resp_ctype = "application/json"
                self.send_response(status)
                self.send_header("Content-Type", resp_ctype)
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

    @property
    def raw_requests(self):
        """(method, path, raw body, headers) for every recorded request, for binary/multipart routes."""
        return [(r[0], r[1], getattr(r, "raw", b""), getattr(r, "headers", {})) for r in self.requests]

    def answer(self, method, path, body):
        if self.fail:
            return self.fail, {"error": "DVR is unhappy"}
        if any(part in path for part in (getattr(self, "fail_paths", None) or [])):
            return 500, {"error": "forced failure"}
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
            if not getattr(self, "up", True):
                return 503, {"error": "dvr is down"}    # restore bounce: down until POST /dvr re-enables it
            return 200, {"enabled": True, "padding": self.padding, "path": getattr(self, "path", ""),
                         "last_backup": getattr(self, "last_backup", "")}
        if path == "/dvr" and method == "POST":
            if getattr(self, "reenable_works", True):
                self.up = True
                if isinstance(body, dict) and body.get("path"):
                    self.path = body["path"]
            return 200, True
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
        if path == "/dvr/lineups/X-VIRTUAL" and method == "PUT":
            return 200, True
        if path.startswith("/dvr/lineups/") and method == "PUT":
            return 200, {}
        if path == "/dvr/guide?force=true" and method == "PUT":
            return 200, True
        if path == "/dvr/pruner/deleted" and method == "PUT":
            return 200, getattr(self, "prune_answer", {"pruned": []})
        if method == "PUT" and path in ("/dvr/scanner/scan", "/dvr/scanner/imports/prune",
                                        "/dvr/database/reindex", "/dvr/movieinfo/update",
                                        "/dvr/fingerprint", "/dvr/guide", "/dvr/guide/stations",
                                        "/dvr/frames?scope=detected"):
            return 200, True                      # body-less maintenance PUTs answer true
        if method == "DELETE" and path == "/dvr/cache":
            return 200, True
        if method == "GET" and path == "/dvr/clients/info":
            return 200, getattr(self, "clients", [])
        if method == "GET" and path.startswith("/dvr/clients/settings/"):
            cid = unquote(path[len("/dvr/clients/settings/"):].split("/", 1)[0])
            settings = getattr(self, "client_settings", {})
            return 200, settings.get(cid)   # 200 null for an unknown cid, {} for a known all-defaults one
        if method in ("PUT", "DELETE") and path.startswith("/dvr/clients/settings/"):
            return 200, True                # client-setting write (value segment optional: bare PUT and DELETE)
        if method == "PUT" and path.startswith("/dvr/clients/info/") and path.endswith("/alias"):
            return 200, True                # rename: PUT /dvr/clients/info/<cid>/alias {"Alias": ...}
        if method == "DELETE" and path.startswith("/dvr/clients/info/"):
            return 200, True                # remove client
        if method == "POST" and path == "/backups":
            return 200, True
        if method == "PUT" and path == "/backups/restore":
            self.up = False                             # restoring stops the DVR server (the bounce)
            return 200, True
        if method == "POST" and path == "/backups/restore/upload":
            self.up = False
            return 200, True
        if method == "DELETE" and path.startswith("/backups?"):
            name = parse_qs(urlparse(path).query).get("Name", [None])[0]
            self.backups = [b for b in getattr(self, "backups", []) if b.get("Name") != name]
            return 200, True
        if method == "GET" and path.startswith("/backups/download"):
            name = parse_qs(urlparse(path).query).get("name", [None])[0]
            if name is not None and name not in [b.get("Name") for b in getattr(self, "backups", [])]:
                return 404, {"error": "no such backup"}
            return 200, b"PK\x03\x04fake-backup-zip"
        if method == "GET" and (path == "/backups" or path.startswith("/backups?")):
            if "Path" not in parse_qs(urlparse(path).query):
                return 200, []
            return 200, getattr(self, "backups", [])
        if method == "GET" and path.startswith("/dvr/files?"):
            return 200, getattr(self, "trash", [])
        if method == "GET" and path.startswith("/dvr/pruner/deleted"):
            return 200, getattr(self, "missing", [])
        if method == "GET" and path.startswith("/dvr/frames"):
            return 200, getattr(self, "frames", {})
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
        self.enterContext(mock.patch("app.guide.CACHE_DIR", os.path.join(self.tmp, "cache")))
        self.enterContext(mock.patch("app.guide.xmltv.provider_xmltv_url", return_value=""))
        self.store = configmod.ConfigStore(os.path.join(self.tmp, "config.json"))
        configmod.atomic_write(self.store.path, json.dumps(make_config(self.fake.url)).encode())
        self.store.load()
        self._delay = dvr.LOOKUP_DELAY
        dvr.LOOKUP_DELAY = 0

    def tearDown(self):
        dvr.LOOKUP_DELAY = self._delay
        self.fake.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


class DvrAdminReadTests(DvrTestCase):
    """app/dvradmin.py reads: stateless request/response over channels_dvr._call."""

    def cfg(self):
        return self.store.get()

    def test_clients_path_matches_dvrmon(self):
        self.assertEqual(dvradmin.CLIENTS_PATH, "/dvr/clients/info")
        self.assertEqual(dvradmin.CLIENTS_PATH, dvrmon.PATHS["clients"])

    def test_backups_list_uses_database_path_and_stats_false_and_maps_names(self):
        result = dvradmin.backups_list(self.cfg())
        self.assertEqual(result, {
            "backups": [{"name": "backup-2026-12-11.zip", "time": "2026-12-11T03:00:00Z"},
                        {"name": "backup-2026-12-12.zip", "time": "2026-12-12T03:00:00Z"}],
            "path": self.fake.path,
            "last_backup": self.fake.last_backup,
        })
        calls = self.fake.calls()
        self.assertEqual(calls[0], ("GET", "/dvr"))
        self.assertEqual(calls[1][0], "GET")
        self.assertTrue(calls[1][1].startswith("/backups?"), calls)
        qs = parse_qs(urlparse(calls[1][1]).query)
        self.assertEqual(qs["Path"], [self.fake.path.rstrip("/") + "/Database"])
        self.assertEqual(qs["stats"], ["false"])

    def test_backups_list_strips_a_trailing_slash_from_the_dvr_path(self):
        self.fake.path = "/mnt/channels-dvr/"
        result = dvradmin.backups_list(self.cfg())
        self.assertEqual(result["path"], "/mnt/channels-dvr/")
        qs = parse_qs(urlparse(self.fake.calls()[-1][1]).query)
        self.assertEqual(qs["Path"], ["/mnt/channels-dvr/Database"])

    def test_clients_list_sorts_connected_first_then_seen_at_descending(self):
        self.fake.clients = [
            {"id": "stale-new", "seen_at": 9999},                              # missing connected: not connected
            {"id": "conn-old", "connected": True, "seen_at": 100},
            {"id": "conn-new", "connected": True, "seen_at": 300},
            {"id": "stale-old", "connected": False, "seen_at": 200},
            {"id": "stale-mid", "connected": False, "seen_at": 500},
            {"id": "conn-no-seen", "connected": True},                         # seen_at counts as 0
        ]
        result = dvradmin.clients_list(self.cfg())
        self.assertEqual([c["id"] for c in result["clients"]],
                         ["conn-new", "conn-old", "conn-no-seen", "stale-new", "stale-mid", "stale-old"])
        self.assertEqual(result["total"], 6)
        self.assertEqual(self.fake.calls(), [("GET", "/dvr/clients/info")])

    def test_client_settings_global_normal_and_all_defaults(self):
        self.assertEqual(dvradmin.client_settings(self.cfg(), "global"),
                         {"downloads.path": "/mnt/channels-dvr"})
        self.assertEqual(dvradmin.client_settings(self.cfg(), "cid1"), {"foo.bar": "baz"})
        self.assertEqual(dvradmin.client_settings(self.cfg(), "cid-empty"), {})
        self.assertEqual(self.fake.calls(), [
            ("GET", "/dvr/clients/settings/global"),
            ("GET", "/dvr/clients/settings/cid1"),
            ("GET", "/dvr/clients/settings/cid-empty"),
        ])

    def test_client_settings_unknown_cid_raises_404(self):
        with self.assertRaises(dvr.DvrError) as ctx:
            dvradmin.client_settings(self.cfg(), "nope")
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(self.fake.calls(), [("GET", "/dvr/clients/settings/nope")])

    def test_client_settings_rejects_dot_and_slash_cid_segments(self):
        # _cid guards the read path too: a slash or dot-segment cid can never become a
        # path traversal to /dvr/clients (the write paths already rejected these).
        for cid in ("a/b c", "..", "."):
            with self.assertRaises(dvr.DvrError) as ctx:
                dvradmin.client_settings(self.cfg(), cid)
            self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(self.fake.calls(), [])

    def test_client_settings_null_via_injected_call_raises_404(self):
        seen = []

        def call(cfg, method, path, body=None, timeout=None, missing_ok=False):
            seen.append((method, path, missing_ok))
            return None
        with self.assertRaises(dvr.DvrError) as ctx:
            dvradmin.client_settings(self.cfg(), "ghost", call=call)
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(seen, [("GET", "/dvr/clients/settings/ghost", True)])

    def test_trash_missing_and_frames_pass_through_raw(self):
        self.assertEqual(dvradmin.trash_list(self.cfg()), self.fake.trash)
        self.assertEqual(dvradmin.missing_content(self.cfg()), self.fake.missing)
        self.assertEqual(dvradmin.frames_status(self.cfg()), self.fake.frames)
        calls = self.fake.calls()
        trash_qs = parse_qs(urlparse(calls[0][1]).query)
        self.assertEqual(urlparse(calls[0][1]).path, "/dvr/files")
        self.assertEqual(trash_qs["deleted"], ["1"])
        self.assertEqual(trash_qs["raw"], ["false"])
        self.assertEqual(trash_qs["sort"], ["date_deleted"])
        self.assertEqual(trash_qs["limit"], ["100"])
        self.assertEqual(calls[1], ("GET", "/dvr/pruner/deleted?raw=false"))
        self.assertEqual(calls[2], ("GET", "/dvr/frames?scope=detected"))

    def test_every_read_with_the_dvr_switched_off_raises_400_and_records_no_request(self):
        def off(cfg):
            cfg["channels_dvr"]["enabled"] = False
        self.store.update(off)
        cfg = self.cfg()
        reads = [
            lambda: dvradmin.backups_list(cfg),
            lambda: dvradmin.clients_list(cfg),
            lambda: dvradmin.client_settings(cfg, "global"),
            lambda: dvradmin.trash_list(cfg),
            lambda: dvradmin.missing_content(cfg),
            lambda: dvradmin.frames_status(cfg),
        ]
        self.fake.requests.clear()
        for read in reads:
            with self.assertRaises(dvr.DvrError) as ctx:
                read()
            self.assertEqual(ctx.exception.status, 400)
            self.assertIn("switched off", ctx.exception.message)
        self.assertEqual(self.fake.requests, [])

    def test_handler_records_raw_body_and_headers_without_crashing_on_non_json(self):
        payload = b"\x00\x01binary\r\n--not-a-boundary\xff"
        # /backups/restore/upload is a real fake route now (Task 4), so the still-unknown
        # path /no-such-route carries the original raw-record intent.
        req = urllib.request.Request(
            self.fake.url + "/no-such-route", data=payload, method="POST",
            headers={"Content-Type": "multipart/form-data; boundary=X", "X-Test": "yes"})
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(req, timeout=5)
        recorded = self.fake.requests[-1]
        self.assertEqual(recorded.raw, payload)
        self.assertEqual(recorded[2], payload)          # non-JSON body stays raw bytes, never json.loads
        headers = {k.lower(): v for k, v in recorded.headers.items()}
        self.assertIn("multipart/form-data", headers["content-type"])
        self.assertEqual(headers["x-test"], "yes")
        self.assertEqual(self.fake.raw_requests[-1], ("POST", recorded[1], payload, recorded.headers))
        # A malformed JSON body is recorded raw too, not a handler crash.
        req = urllib.request.Request(
            self.fake.url + "/dvr/frames", data=b"{not json", method="POST",
            headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(self.fake.requests[-1].raw, b"{not json")
        self.assertEqual(self.fake.requests[-1][2], b"{not json")

    def test_handler_returns_bytes_answers_raw(self):
        self.fake.answer = lambda method, path, body: (200, b"PK\x03\x04zip")
        with urllib.request.urlopen(self.fake.url + "/backups/download?name=x.zip", timeout=5) as resp:
            self.assertEqual(resp.read(), b"PK\x03\x04zip")
            self.assertIn("application/octet-stream", resp.headers.get("Content-Type", ""))


class DvrAdminMaintenanceTests(DvrTestCase):
    """app/dvradmin.py maintenance: a closed allowlist of body-less PUTs (plus prune-deleted
    with ids), guide-force behind confirm, and DELETE /dvr/guide pinned unreachable."""

    EXPECTED = {
        "scan":          ("PUT", "/dvr/scanner/scan", False),
        "prune-imports": ("PUT", "/dvr/scanner/imports/prune", False),
        "reindex":       ("PUT", "/dvr/database/reindex", False),
        "movieinfo":     ("PUT", "/dvr/movieinfo/update", False),
        "fingerprint":   ("PUT", "/dvr/fingerprint", False),
        "guide-fetch":   ("PUT", "/dvr/guide", False),
        "guide-force":   ("PUT", "/dvr/guide?force=true", True),
        "virtual":       ("PUT", "/dvr/lineups/X-VIRTUAL", False),
        "logos":         ("PUT", "/dvr/guide/stations", False),
        "frames":        ("PUT", "/dvr/frames?scope=detected", False),
        "clear-cache":   ("DELETE", "/dvr/cache", True),
        "prune-deleted": ("PUT", "/dvr/pruner/deleted", False),
    }

    def cfg(self):
        return self.store.get()

    def test_allowlist_is_exactly_the_captured_twelve_actions(self):
        self.assertEqual(dvradmin.MAINTENANCE, self.EXPECTED)
        self.assertEqual(list(dvradmin.MAINTENANCE), list(self.EXPECTED))

    def test_no_delete_guide_entry_exists_in_the_allowlist(self):
        # PIN: DELETE /dvr/guide (delete & recreate database) is excluded in v1.
        self.assertNotIn(("DELETE", "/dvr/guide"), dvradmin.MAINTENANCE.values())
        for method, path, _needs_confirm in dvradmin.MAINTENANCE.values():
            self.assertFalse(method == "DELETE" and path == "/dvr/guide",
                             "DELETE /dvr/guide must never be reachable: %r" % (dvradmin.MAINTENANCE,))
        for action in ("delete-guide", "guide-delete"):
            self.assertNotIn(action, dvradmin.MAINTENANCE)

    def test_each_bodyless_action_issues_exactly_its_captured_call(self):
        for action, (method, path, needs_confirm) in self.EXPECTED.items():
            if action in ("guide-force", "prune-deleted"):
                continue                      # covered separately (confirm / ids)
            with self.subTest(action=action):
                self.fake.requests.clear()
                result = dvradmin.maintenance(self.cfg(), action, confirm=needs_confirm)
                self.assertEqual(result, {"ok": True, "action": action, "result": True})
                self.assertEqual(self.fake.calls(), [(method, path)])
                self.assertIsNone(self.fake.requests[-1][2])     # body-less: no body sent

    def test_clear_cache_requires_explicit_confirmation(self):
        for value in (False, None, 1, "true"):
            with self.assertRaises(dvr.DvrError) as ctx:
                dvradmin.maintenance(self.cfg(), "clear-cache", confirm=value)
            self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(self.fake.requests, [])

    def test_guide_force_with_confirm_issues_its_call(self):
        result = dvradmin.maintenance(self.cfg(), "guide-force", confirm=True)
        self.assertEqual(result, {"ok": True, "action": "guide-force", "result": True})
        self.assertEqual(self.fake.calls(), [("PUT", "/dvr/guide?force=true")])
        self.assertIsNone(self.fake.requests[-1][2])

    def test_guide_force_without_confirm_is_400_with_zero_calls(self):
        for confirm in (False, None, 0, "", 1, "true", "false", [], [True]):
            with self.subTest(confirm=confirm):
                self.fake.requests.clear()
                with self.assertRaises(dvr.DvrError) as ctx:
                    dvradmin.maintenance(self.cfg(), "guide-force", confirm=confirm)
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(self.fake.requests, [])
        self.fake.requests.clear()
        with self.assertRaises(dvr.DvrError) as ctx:
            dvradmin.maintenance(self.cfg(), "guide-force")      # confirm omitted
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(self.fake.requests, [])

    def test_guide_force_uses_refresh_timeout_and_others_use_the_default(self):
        seen = []

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path, body, timeout))
            return True
        dvradmin.maintenance(self.cfg(), "guide-force", confirm=True, call=call)
        dvradmin.maintenance(self.cfg(), "scan", call=call)
        dvradmin.prune_missing(self.cfg(), ["a"], call=call)
        self.assertEqual(seen, [
            ("PUT", "/dvr/guide?force=true", None, dvr.REFRESH_TIMEOUT),
            ("PUT", "/dvr/scanner/scan", None, "__unset__"),       # _call's own default applies
            ("PUT", "/dvr/pruner/deleted", {"ids": ["a"]}, "__unset__"),
        ])
        self.assertEqual(dvr.REFRESH_TIMEOUT, 30)

    def test_unknown_actions_are_400_with_zero_calls_and_no_delete(self):
        for action in ("guide-delete", "delete-guide", "../dvr/guide", "", "SCAN", "guide_force"):
            with self.subTest(action=action):
                self.fake.requests.clear()
                with self.assertRaises(dvr.DvrError) as ctx:
                    dvradmin.maintenance(self.cfg(), action, confirm=True, ids=["a"])
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(self.fake.requests, [])
        self.assertFalse(any(m == "DELETE" for m, _p in self.fake.calls()))

    def test_maintenance_result_is_the_raw_dvr_answer(self):
        def call(cfg, method, path, body=None, timeout=None, missing_ok=False):
            return "started"
        result = dvradmin.maintenance(self.cfg(), "scan", call=call)
        self.assertEqual(result, {"ok": True, "action": "scan", "result": "started"})

    def test_prune_missing_reconciles_against_the_pruned_answer_in_requested_order(self):
        self.fake.prune_answer = {"pruned": ["b"]}
        result = dvradmin.prune_missing(self.cfg(), ["a", "b", "c"])
        self.assertEqual(result, {"requested": ["a", "b", "c"], "pruned": ["b"], "not_pruned": ["a", "c"]})
        self.assertEqual(self.fake.calls(), [("PUT", "/dvr/pruner/deleted")])
        self.assertEqual(self.fake.requests[-1][2], {"ids": ["a", "b", "c"]})

    def test_prune_missing_dedupes_preserving_first_seen_order(self):
        # The DVR answers in its own order and may name ids never requested: both are
        # reconciled back into requested order, extras ignored.
        self.fake.prune_answer = {"pruned": ["c", "x", "b"]}
        result = dvradmin.prune_missing(self.cfg(), ["b", "a", "b", "c", "a"])
        self.assertEqual(result, {"requested": ["b", "a", "c"], "pruned": ["b", "c"], "not_pruned": ["a"]})
        self.assertEqual(self.fake.requests[-1][2], {"ids": ["b", "a", "c"]})

    def test_prune_missing_without_a_pruned_list_reports_everything_not_pruned(self):
        # Documented behaviour: an answer with no usable "pruned" list is treated as
        # pruned == [], so every requested id is reported not_pruned (left alone) —
        # never retried or trashed again.
        for answer in ({}, {"other": ["a"]}, {"pruned": None}, {"pruned": "a"}, True):
            with self.subTest(answer=answer):
                self.fake.prune_answer = answer
                self.fake.requests.clear()
                result = dvradmin.prune_missing(self.cfg(), ["a", "b"])
                self.assertEqual(result, {"requested": ["a", "b"], "pruned": [], "not_pruned": ["a", "b"]})
                self.assertEqual(self.fake.calls(), [("PUT", "/dvr/pruner/deleted")])

    def test_prune_missing_validates_ids_before_any_call(self):
        for ids in (None, [], "a", 123, ("a",), ["a", 1], [""], ["a", ""], ["a", None], [b"a"], [True]):
            with self.subTest(ids=ids):
                self.fake.requests.clear()
                with self.assertRaises(dvr.DvrError) as ctx:
                    dvradmin.prune_missing(self.cfg(), ids)
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(self.fake.requests, [])

    def test_prune_deleted_via_maintenance_routes_to_prune_missing(self):
        self.fake.prune_answer = {"pruned": ["a"]}
        result = dvradmin.maintenance(self.cfg(), "prune-deleted", ids=["a", "b"])
        self.assertEqual(result, {"requested": ["a", "b"], "pruned": ["a"], "not_pruned": ["b"]})
        self.assertEqual(self.fake.calls(), [("PUT", "/dvr/pruner/deleted")])
        self.assertEqual(self.fake.requests[-1][2], {"ids": ["a", "b"]})

    def test_prune_deleted_via_maintenance_without_ids_is_400_with_zero_calls(self):
        for ids in (None, [], "a"):
            with self.subTest(ids=ids):
                self.fake.requests.clear()
                with self.assertRaises(dvr.DvrError) as ctx:
                    dvradmin.maintenance(self.cfg(), "prune-deleted", ids=ids)
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(self.fake.requests, [])

    def test_maintenance_and_prune_with_the_dvr_switched_off_are_400_and_record_no_request(self):
        def off(cfg):
            cfg["channels_dvr"]["enabled"] = False
        self.store.update(off)
        cfg = self.cfg()
        self.fake.requests.clear()
        attempts = [
            lambda: dvradmin.maintenance(cfg, "scan"),
            lambda: dvradmin.maintenance(cfg, "guide-force", confirm=True),
            lambda: dvradmin.maintenance(cfg, "prune-deleted", ids=["a"]),
            lambda: dvradmin.maintenance(cfg, "delete-guide", confirm=True),   # require_on runs first
            lambda: dvradmin.prune_missing(cfg, ["a"]),
        ]
        for attempt in attempts:
            with self.assertRaises(dvr.DvrError) as ctx:
                attempt()
            self.assertEqual(ctx.exception.status, 400)
            self.assertIn("switched off", ctx.exception.message)
        self.assertEqual(self.fake.requests, [])


class DvrAdminClientWriteTests(DvrTestCase):
    """app/dvradmin.py client writes: per-key settings URLs (bare PUT "" vs DELETE None),
    rename via /alias, remove behind confirm, copy/reset loops, sidebar and channel
    collections. Core only — no routes/UI yet; every write is maintainer-gated first."""

    NAV_KEY = "serverside.navigationitems"
    COLLECTIONS_KEY = "serverside.channelcollections"

    def cfg(self):
        return self.store.get()

    def assert400NoCalls(self, fn):
        self.fake.requests.clear()
        with self.assertRaises(dvr.DvrError) as ctx:
            fn()
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(self.fake.requests, [])

    # -- catalog ---------------------------------------------------------------

    def test_catalog_keys_are_the_134_bundle_keys_excluding_the_two_direct_keys(self):
        # Provenance: SETTINGS in app/web/pages/clientSettingsCatalog.js, itself ported from
        # the DVR web-UI bundle clientSettings-VomK4BQP.js (134 expanded keys). The two
        # direct-bound keys are exported constants there, NOT catalog entries.
        self.assertIsInstance(dvradmin.CATALOG_KEYS, frozenset)
        self.assertEqual(len(dvradmin.CATALOG_KEYS), 134)
        self.assertIn("serverside.sourcelist", dvradmin.CATALOG_KEYS)
        self.assertIn("serverside.labelblocklist", dvradmin.CATALOG_KEYS)
        self.assertIn("serverside.labelallowlist", dvradmin.CATALOG_KEYS)
        self.assertEqual(dvradmin.NAVIGATION_ITEMS_KEY, self.NAV_KEY)
        self.assertEqual(dvradmin.CHANNEL_COLLECTIONS_KEY, self.COLLECTIONS_KEY)
        self.assertNotIn(self.NAV_KEY, dvradmin.CATALOG_KEYS)
        self.assertNotIn(self.COLLECTIONS_KEY, dvradmin.CATALOG_KEYS)
        catalog_js = os.path.join(os.path.dirname(__file__), "..",
                                  "app", "web", "pages", "clientSettingsCatalog.js")
        import re
        import io
        with io.open(catalog_js, encoding="utf-8") as fh:
            js_keys = re.findall(r'\{"key": "([^"]+)"', fh.read())
        self.assertEqual(len(js_keys), 134)
        self.assertEqual(set(js_keys), dvradmin.CATALOG_KEYS)   # no drift from the JS catalog

    # -- validators --------------------------------------------------------------

    def test_validators_accept_global_and_boundary_lengths(self):
        self.assertEqual(dvradmin._cid("global"), "global")
        self.assertEqual(dvradmin._cid("x" * 128), "x" * 128)
        self.assertEqual(dvradmin._cid("a..b"), "a..b")          # only bare "." / ".." are refused
        self.assertEqual(dvradmin._key("x" * 200), "x" * 200)
        self.assertEqual(dvradmin._key("foo.bar-baz_qux"), "foo.bar-baz_qux")

    def test_bad_cids_are_400_with_zero_calls(self):
        for cid in ("", ".", "..", "a/b", "a\\b", "a\x00b", "x" * 129, None, 123, ["a"], True):
            with self.subTest(cid=cid):
                self.assert400NoCalls(lambda cid=cid: dvradmin.set_client_setting(
                    self.cfg(), cid, "foo.bar", "v"))

    def test_dot_segment_values_are_400_with_zero_calls(self):
        # A "." / ".." value would travel as a bare dot segment (quote leaves dots
        # unreserved): the path itself would change instead of naming a value.
        for value in (".", ".."):
            with self.subTest(value=value):
                self.assert400NoCalls(lambda value=value: dvradmin.set_client_setting(
                    self.cfg(), "cid1", "foo.bar", value))

    def test_bad_keys_are_400_with_zero_calls(self):
        for key in ("", ".", "..", "a/b", "a b", "a\tb", "a\nb", "a\x01b", "a\x7fb", "x" * 201, None, 123, ["a"]):
            with self.subTest(key=key):
                self.assert400NoCalls(lambda key=key: dvradmin.set_client_setting(
                    self.cfg(), "cid1", key, "v"))

    def test_key_with_query_or_fragment_chars_is_quoted_into_one_segment(self):
        # P1: a key like "a?b" must not be able to inject a query string (or a fragment,
        # or a percent-encoded traversal) into the settings path: with safe="" it lands
        # percent-encoded in its own segment, and the path keeps exactly three segments.
        for key, quoted in (("a?b", "a%3Fb"), ("a#b", "a%23b"), ("a%b", "a%25b"),
                            ("a&b", "a%26b"), ("a..b", "a..b")):
            with self.subTest(key=key):
                self.fake.requests.clear()
                dvradmin.set_client_setting(self.cfg(), "cid1", key, "v")
                calls = self.fake.calls()
                self.assertEqual(calls, [("PUT", "/dvr/clients/settings/cid1/%s/v" % quoted)])
                path = urlparse(calls[0][1]).path
                self.assertEqual(path.split("/"), ["", "dvr", "clients", "settings", "cid1", quoted, "v"])
                self.assertEqual(urlparse(calls[0][1]).query, "")
                self.assertEqual(urlparse(calls[0][1]).fragment, "")
        # ".." and "." as a whole key are rejected outright (above, zero calls); a dotted
        # key only differs from them by carrying real segments, and dots survive quoting.

    # -- set_client_setting ---------------------------------------------------------

    def test_set_client_setting_quotes_value_and_cid_but_not_the_dotted_key(self):
        result = dvradmin.set_client_setting(self.cfg(), "cid1", "foo.bar", "a/b c&d")
        self.assertTrue(result)
        self.assertEqual(self.fake.calls(),
                         [("PUT", "/dvr/clients/settings/cid1/foo.bar/a%2Fb%20c%26d")])
        self.assertIsNone(self.fake.requests[-1][2])     # value travels in the path, no body
        self.fake.requests.clear()
        dvradmin.set_client_setting(self.cfg(), "a b", "foo.bar", "v")
        self.assertEqual(self.fake.calls(),
                         [("PUT", "/dvr/clients/settings/a%20b/foo.bar/v")])

    def test_set_client_setting_empty_value_is_a_bare_put_with_no_trailing_segment(self):
        # The empty-vs-inherit distinction is load-bearing: "" is a bare PUT (path ends at
        # the key, no trailing slash/segment), never a DELETE.
        result = dvradmin.set_client_setting(self.cfg(), "cid1", "foo.bar", "")
        self.assertTrue(result)
        self.assertEqual(self.fake.calls(), [("PUT", "/dvr/clients/settings/cid1/foo.bar")])
        self.assertFalse(self.fake.calls()[0][1].endswith("/"))

    def test_set_client_setting_none_is_delete(self):
        result = dvradmin.set_client_setting(self.cfg(), "cid1", "foo.bar", None)
        self.assertTrue(result)
        self.assertEqual(self.fake.calls(), [("DELETE", "/dvr/clients/settings/cid1/foo.bar")])

    def test_set_client_setting_global_cid_passes(self):
        dvradmin.set_client_setting(self.cfg(), "global", "foo.bar", "v")
        self.assertEqual(self.fake.calls(),
                         [("PUT", "/dvr/clients/settings/global/foo.bar/v")])

    def test_set_client_setting_rejects_non_string_non_none_values(self):
        for value in (0, 1, 1.5, True, False, ["x"], {"x": 1}, b"x"):
            with self.subTest(value=value):
                self.assert400NoCalls(lambda value=value: dvradmin.set_client_setting(
                    self.cfg(), "cid1", "foo.bar", value))

    def test_fail_paths_hook_records_the_call_and_answers_500(self):
        self.fake.fail_paths = ["/foo.bar/"]
        with self.assertRaises(dvr.DvrError) as ctx:
            dvradmin.set_client_setting(self.cfg(), "cid1", "foo.bar", "v")
        self.assertEqual(ctx.exception.status, 502)
        self.assertIn("500", ctx.exception.message)
        self.assertEqual(self.fake.calls(),
                         [("PUT", "/dvr/clients/settings/cid1/foo.bar/v")])   # recorded despite the 500
        self.fake.fail_paths = []
        self.fake.requests.clear()
        dvradmin.set_client_setting(self.cfg(), "cid1", "foo.bar", "v")       # clearing the hook heals it
        self.assertEqual(self.fake.calls(),
                         [("PUT", "/dvr/clients/settings/cid1/foo.bar/v")])

    # -- rename / remove ------------------------------------------------------------

    def test_rename_client_puts_alias_body_to_the_alias_path(self):
        # Corrected Dec 14 shape (bundle-ruled): PUT /dvr/clients/info/<cid>/alias
        # {"Alias": ...} — not a bare PUT to /dvr/clients/info/<cid>.
        result = dvradmin.rename_client(self.cfg(), "cid1", "Living Room")
        self.assertTrue(result)
        self.assertEqual(self.fake.calls(), [("PUT", "/dvr/clients/info/cid1/alias")])
        self.assertEqual(self.fake.requests[-1][2], {"Alias": "Living Room"})

    def test_rename_client_allows_slashes_in_the_alias_because_it_is_a_json_body(self):
        # Documented decision: the alias travels in a JSON body, not a path segment, so
        # unlike _cid it may contain "/" and "\\"; it is still bounded like _cid
        # (non-empty string, at most 128 chars, no NUL/control characters).
        dvradmin.rename_client(self.cfg(), "cid1", "Living / Room \\ TV")
        self.assertEqual(self.fake.requests[-1][2], {"Alias": "Living / Room \\ TV"})

    def test_rename_client_validates_alias_and_cid_before_any_call(self):
        for alias in ("", "   ", None, 123, True, ["x"], "x" * 129, "a\x00b", "a\x01b"):
            with self.subTest(alias=alias):
                self.assert400NoCalls(lambda alias=alias: dvradmin.rename_client(
                    self.cfg(), "cid1", alias))
        for cid in ("", "..", "a/b"):
            with self.subTest(cid=cid):
                self.assert400NoCalls(lambda cid=cid: dvradmin.rename_client(
                    self.cfg(), cid, "Fine"))

    def test_remove_client_requires_confirm_true_exactly(self):
        for confirm in (False, None, 0, "", 1, "true"):
            with self.subTest(confirm=confirm):
                self.assert400NoCalls(lambda confirm=confirm: dvradmin.remove_client(
                    self.cfg(), "cid1", confirm=confirm))
        self.assert400NoCalls(lambda: dvradmin.remove_client(self.cfg(), "cid1"))   # omitted
        self.assert400NoCalls(lambda: dvradmin.remove_client(self.cfg(), "a/b", confirm=True))
        result = dvradmin.remove_client(self.cfg(), "cid1", confirm=True)
        self.assertTrue(result)
        self.assertEqual(self.fake.calls(), [("DELETE", "/dvr/clients/info/cid1")])

    # -- copy -------------------------------------------------------------------------

    def test_copy_settings_applies_sorted_source_keys_to_the_destination(self):
        self.fake.client_settings["src"] = {"z.last": "2", "a.first": "1", "m.mid": "x/y"}
        result = dvradmin.copy_settings(self.cfg(), "src", "dst")
        self.assertEqual(result, {"applied": ["a.first", "m.mid", "z.last"], "failures": []})
        self.assertEqual(self.fake.calls(), [
            ("GET", "/dvr/clients/settings/src"),
            ("PUT", "/dvr/clients/settings/dst/a.first/1"),
            ("PUT", "/dvr/clients/settings/dst/m.mid/x%2Fy"),
            ("PUT", "/dvr/clients/settings/dst/z.last/2"),
        ])

    def test_copy_settings_per_key_failure_is_collected_and_the_rest_apply(self):
        self.fake.client_settings["src"] = {"bad.key": "x", "good.key": "y", "also.key": "z"}
        self.fake.fail_paths = ["/dst/bad.key/"]     # only the dst write for bad.key fails
        result = dvradmin.copy_settings(self.cfg(), "src", "dst")   # never raises for a per-key failure
        self.assertEqual(result["applied"], ["also.key", "good.key"])
        self.assertEqual(len(result["failures"]), 1)
        self.assertEqual(result["failures"][0]["key"], "bad.key")
        self.assertIn("500", result["failures"][0]["error"])
        self.assertEqual(self.fake.calls(), [
            ("GET", "/dvr/clients/settings/src"),
            ("PUT", "/dvr/clients/settings/dst/also.key/z"),
            ("PUT", "/dvr/clients/settings/dst/bad.key/x"),      # attempted (and recorded), collected
            ("PUT", "/dvr/clients/settings/dst/good.key/y"),
        ])

    def test_copy_settings_typed_source_values_are_copied_as_strings(self):
        # The DVR answers typed JSON (bool/number/string); the write path takes strings,
        # so copy converts (true/false, plain decimals) instead of failing every typed key.
        self.fake.client_settings["src"] = {"a.num": 1, "b.str": "x", "c.bool": True, "d.float": 1.5}
        result = dvradmin.copy_settings(self.cfg(), "src", "dst")
        self.assertEqual(result["applied"], ["a.num", "b.str", "c.bool", "d.float"])
        self.assertEqual(result["failures"], [])
        self.assertEqual(self.fake.calls(), [
            ("GET", "/dvr/clients/settings/src"),
            ("PUT", "/dvr/clients/settings/dst/a.num/1"),
            ("PUT", "/dvr/clients/settings/dst/b.str/x"),
            ("PUT", "/dvr/clients/settings/dst/c.bool/true"),
            ("PUT", "/dvr/clients/settings/dst/d.float/1.5"),
        ])

    def test_copy_settings_source_get_failure_raises_and_writes_nothing(self):
        self.fake.client_settings["src"] = {"a.first": "1"}
        self.fake.fail = 500
        with self.assertRaises(dvr.DvrError) as ctx:
            dvradmin.copy_settings(self.cfg(), "src", "dst")
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(self.fake.calls(), [("GET", "/dvr/clients/settings/src")])
        self.fake.fail = None
        self.fake.requests.clear()
        with self.assertRaises(dvr.DvrError) as ctx:      # unknown source client: explicit 404, still no writes
            dvradmin.copy_settings(self.cfg(), "ghost", "dst")
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(self.fake.calls(), [("GET", "/dvr/clients/settings/ghost")])

    def test_copy_settings_validates_both_ids_before_the_get(self):
        self.assert400NoCalls(lambda: dvradmin.copy_settings(self.cfg(), "a/b", "dst"))
        self.assert400NoCalls(lambda: dvradmin.copy_settings(self.cfg(), "src", ".."))
        self.assert400NoCalls(lambda: dvradmin.copy_settings(self.cfg(), "", ""))

    # -- reset --------------------------------------------------------------------------

    def test_reset_settings_deletes_only_catalog_keys_and_reports_exactly_the_two_skipped(self):
        self.fake.client_settings["cid1"] = {
            "serverside.sourcelist": "srcs",              # catalog serverside.* key: reset
            "library.showlibrarytab": "true",             # catalog (deprecated, still catalog): reset
            "serverside.navigationitems": "channels:Home",
            "serverside.channelcollections": "slug1",
            "custom.unknown": "keepme",                   # non-catalog, non-excluded: left alone entirely
            "foo.bar": "baz",                             # non-catalog: left alone entirely
        }
        result = dvradmin.reset_settings(self.cfg(), "cid1")
        # Exactly the plan shape — non-catalog left-alone keys are in none of the three lists.
        self.assertEqual(set(result), {"reset", "skipped", "failures"})
        self.assertEqual(result, {
            "reset": ["library.showlibrarytab", "serverside.sourcelist"],
            "skipped": ["serverside.navigationitems", "serverside.channelcollections"],
            "failures": [],
        })
        self.assertEqual(self.fake.calls(), [
            ("GET", "/dvr/clients/settings/cid1"),
            ("DELETE", "/dvr/clients/settings/cid1/library.showlibrarytab"),
            ("DELETE", "/dvr/clients/settings/cid1/serverside.sourcelist"),
        ])
        deleted = [p for m, p in self.fake.calls() if m == "DELETE"]
        for untouched in ("navigationitems", "channelcollections", "custom.unknown", "foo.bar"):
            self.assertFalse(any(untouched in p for p in deleted), deleted)

    def test_reset_settings_collects_per_key_failures(self):
        self.fake.client_settings["cid1"] = {
            "library.showlibrarytab": "true",
            "serverside.sourcelist": "srcs",
            "serverside.navigationitems": "channels:Home",
        }
        self.fake.fail_paths = ["/serverside.sourcelist"]   # the GET path does not contain it; the DELETE does
        result = dvradmin.reset_settings(self.cfg(), "cid1")   # never raises for a per-key failure
        self.assertEqual(result["reset"], ["library.showlibrarytab"])
        self.assertEqual(result["skipped"], ["serverside.navigationitems"])
        self.assertEqual(len(result["failures"]), 1)
        self.assertEqual(result["failures"][0]["key"], "serverside.sourcelist")
        self.assertIn("500", result["failures"][0]["error"])

    def test_reset_settings_reports_no_skipped_when_the_direct_keys_are_not_set(self):
        self.fake.client_settings["cid1"] = {"library.showlibrarytab": "true",
                                             "custom.unknown": "keepme"}
        result = dvradmin.reset_settings(self.cfg(), "cid1")
        self.assertEqual(result, {"reset": ["library.showlibrarytab"], "skipped": [], "failures": []})

    def test_reset_settings_get_failure_raises_and_bad_cid_is_zero_calls(self):
        self.fake.fail = 500
        with self.assertRaises(dvr.DvrError) as ctx:
            dvradmin.reset_settings(self.cfg(), "cid1")
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(self.fake.calls(), [("GET", "/dvr/clients/settings/cid1")])
        self.fake.fail = None
        self.assert400NoCalls(lambda: dvradmin.reset_settings(self.cfg(), ".."))

    # -- sidebar / channel collections -----------------------------------------------------

    def _written_value(self, path, key):
        prefix = "/dvr/clients/settings/cid1/" + key
        self.assertTrue(path.startswith(prefix + "/"), path)
        return unquote(path[len(prefix) + 1:])

    def test_set_sidebar_joins_items_on_the_navigationitems_key(self):
        result = dvradmin.set_sidebar(self.cfg(), "cid1", ["channels:Home", "channels:On Now"])
        self.assertTrue(result)
        self.assertEqual(self.fake.calls(), [("PUT", "/dvr/clients/settings/cid1/"
                                        "serverside.navigationitems/"
                                        "channels%3AHome%2Cchannels%3AOn%20Now")])
        self.assertEqual(self._written_value(self.fake.calls()[0][1], self.NAV_KEY),
                         "channels:Home,channels:On Now")

    def test_set_sidebar_empty_list_is_a_bare_put_not_a_delete(self):
        dvradmin.set_sidebar(self.cfg(), "cid1", [])
        self.assertEqual(self.fake.calls(),
                         [("PUT", "/dvr/clients/settings/cid1/serverside.navigationitems")])

    def test_set_sidebar_dedupes_preserving_order(self):
        # Documented decision (mirrors channelcollections): duplicates carry no meaning in
        # a comma-joined list, so they are dropped keeping the first occurrence.
        dvradmin.set_sidebar(self.cfg(), "cid1", ["a", "b", "a"])
        self.assertEqual(self._written_value(self.fake.calls()[0][1], self.NAV_KEY), "a,b")

    def test_set_sidebar_validates_before_any_call(self):
        fifteen = ["item%02d" % i for i in range(15)]
        dvradmin.set_sidebar(self.cfg(), "cid1", fifteen)        # exactly 15 passes
        self.assertEqual(self._written_value(self.fake.calls()[0][1], self.NAV_KEY), ",".join(fifteen))
        bad = [
            ["item%02d" % i for i in range(16)],                 # 16 items: over the sidebar maximum
            ["a"] * 16,                                          # raw length counts, before dedupe
            ["a,b"], ["ok", "a,b"],                              # comma is the separator
            "item1,item2", None, ("a",),                         # not a list
            ["a", 1], [""], [None],                              # items must be non-empty strings
        ]
        for items in bad:
            with self.subTest(items=items):
                self.assert400NoCalls(lambda items=items: dvradmin.set_sidebar(
                    self.cfg(), "cid1", items))
        self.assert400NoCalls(lambda: dvradmin.set_sidebar(self.cfg(), "a/b", ["x"]))

    def test_set_channelcollections_joins_deduped_slugs_on_its_key(self):
        result = dvradmin.set_channelcollections(
            self.cfg(), "cid1", ["bbc-one", "news", "bbc-one", "sport"])
        self.assertTrue(result)
        self.assertEqual(self._written_value(self.fake.calls()[0][1], self.COLLECTIONS_KEY),
                         "bbc-one,news,sport")
        self.assertEqual(self.fake.calls()[0][0], "PUT")

    def test_set_channelcollections_empty_list_is_a_bare_put_and_there_is_no_length_cap(self):
        dvradmin.set_channelcollections(self.cfg(), "cid1", [])
        self.assertEqual(self.fake.calls(),
                         [("PUT", "/dvr/clients/settings/cid1/serverside.channelcollections")])
        self.fake.requests.clear()
        slugs = ["slug%02d" % i for i in range(20)]            # unlike the sidebar, no 15 cap here
        dvradmin.set_channelcollections(self.cfg(), "cid1", slugs)
        self.assertEqual(self._written_value(self.fake.calls()[0][1], self.COLLECTIONS_KEY),
                         ",".join(slugs))

    def test_set_channelcollections_validates_before_any_call(self):
        for slugs in (["a,b"], ["ok", "a,b"], "a,b", None, ("a",), ["a", 2], [""], [None]):
            with self.subTest(slugs=slugs):
                self.assert400NoCalls(lambda slugs=slugs: dvradmin.set_channelcollections(
                    self.cfg(), "cid1", slugs))
        self.assert400NoCalls(lambda: dvradmin.set_channelcollections(self.cfg(), "..", ["x"]))

    # -- switched off -------------------------------------------------------------------------

    def test_every_client_write_with_the_dvr_switched_off_is_400_and_records_no_request(self):
        def off(cfg):
            cfg["channels_dvr"]["enabled"] = False
        self.store.update(off)
        cfg = self.cfg()
        attempts = [
            lambda: dvradmin.set_client_setting(cfg, "cid1", "foo.bar", "v"),
            lambda: dvradmin.set_client_setting(cfg, "", "", 123),   # require_on runs first
            lambda: dvradmin.rename_client(cfg, "cid1", "Name"),
            lambda: dvradmin.remove_client(cfg, "cid1", confirm=True),
            lambda: dvradmin.copy_settings(cfg, "global", "cid1"),
            lambda: dvradmin.reset_settings(cfg, "cid1"),
            lambda: dvradmin.set_sidebar(cfg, "cid1", ["x"]),
            lambda: dvradmin.set_channelcollections(cfg, "cid1", ["x"]),
        ]
        for attempt in attempts:
            self.fake.requests.clear()
            with self.assertRaises(dvr.DvrError) as ctx:
                attempt()
            self.assertEqual(ctx.exception.status, 400)
            self.assertIn("switched off", ctx.exception.message)
            self.assertEqual(self.fake.requests, [])


class _FakeClock:
    """A monotonic clock whose sleep() advances it: _wait_up tests run in no real time."""

    def __init__(self, start=100.0):
        self.now = start
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class _TinyStream:
    """A stream that returns at most ``step`` bytes per read however much is asked for,
    recording the requested sizes and total served (multipart chunk-boundary proof)."""

    def __init__(self, data, step=3):
        self._buf = io.BytesIO(data)
        self.step = step
        self.requested = []
        self.served = 0

    def read(self, size=-1):
        self.requested.append(size)
        if size is None or size < 0:
            size = self.step
        chunk = self._buf.read(min(size, self.step))
        self.served += len(chunk)
        return chunk


class DvrAdminBackupTests(DvrTestCase):
    """app/dvradmin.py backup writes (core only): create/delete/download-request shapes,
    _backup_name validation, confirm gates. No routes/download handler yet; the restore
    bounce and upload live in DvrAdminRestoreTests, the parser in DvrAdminMultipartTests."""

    def cfg(self):
        return self.store.get()

    def assert400NoCalls(self, fn):
        self.fake.requests.clear()
        with self.assertRaises(dvr.DvrError) as ctx:
            fn()
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(self.fake.requests, [])

    # -- validator ----------------------------------------------------------------

    def test_backup_name_validator_accepts_plain_and_spaced_names(self):
        for good in ("backup-2026-12-11.zip", "my backup.zip", "a.b.zip", "backup (1).zip"):
            self.assertEqual(dvradmin._backup_name(good), good)

    def test_backup_name_validator_rejects_bad_names_with_400(self):
        for bad in ("", "a/b", "/abs/path.zip", "a..b", "..", "../escape.zip", "a\x00b",
                    ".", None, 123, True, ["x.zip"], b"x.zip",
                    "x.zip\r\nSet-Cookie: evil=1", "a\rb.zip", "a\nb.zip", "a\tb.zip",
                    "a\x01b.zip", "a\x0bb.zip", "a\x1fb.zip", "a\x7fb.zip"):
            with self.subTest(name=bad):
                with self.assertRaises(dvr.DvrError) as ctx:
                    dvradmin._backup_name(bad)
                self.assertEqual(ctx.exception.status, 400)

    def test_bad_backup_names_are_400_with_zero_calls_on_every_entry_point(self):
        for bad in ("", "a/b", "x..y", "a\x00b", None, 123,
                    "x.zip\r\nSet-Cookie: evil=1", "a\tb.zip", "a\x7fb.zip"):
            with self.subTest(name=bad):
                self.assert400NoCalls(lambda bad=bad: dvradmin.backup_delete(
                    self.cfg(), bad, confirm=True))
                self.assert400NoCalls(lambda bad=bad: dvradmin.backup_download_request(
                    self.cfg(), bad))
                self.assert400NoCalls(lambda bad=bad: dvradmin.backup_restore(
                    self.cfg(), bad, confirm=True, poll=0, timeout=0))

    # -- constants ------------------------------------------------------------------

    def test_constants(self):
        self.assertEqual(dvradmin.RESTORE_POLL, 3.0)
        self.assertEqual(dvradmin.RESTORE_TIMEOUT, 300)
        # BACKUP_UPLOAD_MAX: confirm order of magnitude at manual gate (whole-database zips).
        self.assertEqual(dvradmin.BACKUP_UPLOAD_MAX, 2 * 1024 * 1024 * 1024)

    # -- create ---------------------------------------------------------------------

    def test_backup_create_posts_to_slash_backups_with_no_body(self):
        result = dvradmin.backup_create(self.cfg())
        self.assertTrue(result)
        self.assertEqual(self.fake.calls(), [("POST", "/backups")])
        self.assertIsNone(self.fake.requests[-1][2])          # no JSON body
        self.assertEqual(self.fake.requests[-1].raw, b"")     # no body at all

    def test_backup_create_uses_timeout_120_via_injected_call(self):
        seen = []

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path, body, timeout))
            return "created"
        result = dvradmin.backup_create(self.cfg(), call=call)
        self.assertEqual(result, "created")                   # raw DVR answer passthrough
        self.assertEqual(seen, [("POST", "/backups", None, 120)])

    # -- delete --------------------------------------------------------------------

    def test_backup_delete_with_confirm_uses_capital_Name_query(self):
        result = dvradmin.backup_delete(self.cfg(), "backup-2026-12-11.zip", confirm=True)
        self.assertTrue(result)
        self.assertEqual(self.fake.calls(),
                         [("DELETE", "/backups?Name=backup-2026-12-11.zip")])
        self.assertNotIn("backup-2026-12-11.zip",
                         [b["Name"] for b in self.fake.backups])

    def test_backup_delete_urlencodes_the_name(self):
        dvradmin.backup_delete(self.cfg(), "my backup &1.zip", confirm=True)
        path = self.fake.calls()[0][1]
        self.assertTrue(path.startswith("/backups?Name="), path)
        self.assertEqual(parse_qs(urlparse(path).query)["Name"], ["my backup &1.zip"])

    def test_backup_delete_requires_confirm_true_exactly(self):
        for confirm in (False, None, 0, "", 1, "true"):
            with self.subTest(confirm=confirm):
                self.assert400NoCalls(lambda confirm=confirm: dvradmin.backup_delete(
                    self.cfg(), "backup-2026-12-11.zip", confirm=confirm))
        self.assert400NoCalls(lambda: dvradmin.backup_delete(          # omitted
            self.cfg(), "backup-2026-12-11.zip"))

    # -- download request ------------------------------------------------------------

    def test_backup_download_request_builds_lowercase_name_url_and_filename(self):
        url, filename = dvradmin.backup_download_request(self.cfg(), "backup-2026-12-11.zip")
        self.assertEqual(filename, "backup-2026-12-11.zip")
        self.assertEqual(url, self.fake.url + "/backups/download?"
                         + "name=backup-2026-12-11.zip")
        qs = parse_qs(urlparse(url).query)
        self.assertEqual(qs, {"name": ["backup-2026-12-11.zip"]})      # lowercase name only
        self.assertEqual(self.fake.requests, [])                       # builds only, no call

    def test_backup_download_request_urlencodes_the_name(self):
        url, filename = dvradmin.backup_download_request(self.cfg(), "my backup &1.zip")
        self.assertEqual(filename, "my backup &1.zip")
        self.assertEqual(parse_qs(urlparse(url).query), {"name": ["my backup &1.zip"]})
        self.assertIn("my+backup+%261.zip", url)

    # -- switched off ---------------------------------------------------------------

    def test_backup_create_delete_and_download_request_with_the_dvr_off_are_400(self):
        def off(cfg):
            cfg["channels_dvr"]["enabled"] = False
        self.store.update(off)
        cfg = self.cfg()
        attempts = [
            lambda: dvradmin.backup_create(cfg),
            lambda: dvradmin.backup_delete(cfg, "backup-2026-12-11.zip", confirm=True),
            lambda: dvradmin.backup_delete(cfg, "a/b", confirm=False),   # require_on first
            lambda: dvradmin.backup_download_request(cfg, "backup-2026-12-11.zip"),
            lambda: dvradmin.backup_download_request(cfg, ""),           # require_on first
        ]
        for attempt in attempts:
            self.fake.requests.clear()
            with self.assertRaises(dvr.DvrError) as ctx:
                attempt()
            self.assertEqual(ctx.exception.status, 400)
            self.assertIn("switched off", ctx.exception.message)
            self.assertEqual(self.fake.requests, [])


class DvrAdminRestoreTests(DvrTestCase):
    """app/dvradmin.py restore bounce + restore-upload (core only): capture GET /dvr path,
    PUT (an unanswered answer is the expected bounce), _wait_up polling with a re-enable
    POST /dvr {"path": captured} on every failed or disabled poll, still-down never
    raises, _RESTORE_LOCK → 409. Upload streams a multipart body via requests.post to
    /backups/restore/upload, then the same _wait_up tail. No routes/UI yet."""

    PATH = "/mnt/channels-dvr"

    def cfg(self):
        return self.store.get()

    def injected_restore(self, *, fail_polls=1, restore_exc=None, missing_path=False,
                         reenable_exc=None):
        """A recording call: GET /dvr answers the path until the PUT, then fails
        ``fail_polls`` polls before answering again. Returns (seen, call)."""
        seen = []
        state = {"restored": False, "fails_left": fail_polls}

        # Real GET /dvr answers carry enabled (the shape _wait_up requires strictly,
        # and _before_path reads for its bounce evidence).
        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path, body, timeout))
            if method == "GET" and path == "/dvr":
                if not state["restored"]:
                    return {} if missing_path else {"path": self.PATH, "enabled": True}
                if state["fails_left"] > 0:
                    state["fails_left"] -= 1
                    raise dvr.DvrError("dvr is down", 503)
                return {"path": self.PATH, "enabled": True}
            if method == "PUT" and path == "/backups/restore":
                state["restored"] = True
                if restore_exc is not None:
                    raise restore_exc
                return True
            if method == "POST" and path == "/dvr":
                if reenable_exc is not None:
                    raise reenable_exc
                return True
            raise AssertionError("unexpected call %s %s" % (method, path))

        return seen, call

    def assertRestoreLockFree(self):
        acquired = dvradmin._RESTORE_LOCK.acquire(blocking=False)
        try:
            self.assertTrue(acquired, "restore lock leaked")
        finally:
            if acquired:
                dvradmin._RESTORE_LOCK.release()

    # -- injected-call bounce -------------------------------------------------------

    def test_restore_bounce_call_order_and_up_result(self):
        clock = _FakeClock()
        seen, call = self.injected_restore(fail_polls=2)
        result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                         poll=2, timeout=30, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": True, "state": "up", "path": self.PATH})
        self.assertEqual(seen, [
            ("GET", "/dvr", None, "__unset__"),                       # path captured first
            ("PUT", "/backups/restore", {"Name": "b.zip"}, "__unset__"),
            ("GET", "/dvr", None, "__unset__"),                       # first poll: down
            ("POST", "/dvr", {"path": self.PATH}, "__unset__"),       # re-enable after each failed poll
            ("GET", "/dvr", None, "__unset__"),                       # poll: still down
            ("POST", "/dvr", {"path": self.PATH}, "__unset__"),       # retried: the first POST can land early
            ("GET", "/dvr", None, "__unset__"),                       # poll: up
        ])
        self.assertEqual(clock.slept, [2, 2])
        self.assertRestoreLockFree()

    def test_restore_delivered_first_poll_up_without_bounce_is_unconfirmed(self):
        # A delivered PUT whose first poll already reads enabled raced ahead of the bounce
        # it triggered: acceptance needs the observed transition either way, so with the
        # fake never going down the restore stays unconfirmed to the deadline — and no
        # re-enable POST is ever sent to a server that is already up.
        clock = _FakeClock()
        seen, call = self.injected_restore(fail_polls=0)
        result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                         poll=2, timeout=30, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": False, "state": "unconfirmed", "path": self.PATH})
        self.assertFalse(any(m == "POST" for m, _p, _b, _t in seen))
        self.assertRestoreLockFree()

    def test_restore_unanswered_put_is_the_expected_bounce_and_proceeds(self):
        lost = dvr.DvrError("could not reach Channels DVR")
        lost.unanswered = True
        clock = _FakeClock()
        seen, call = self.injected_restore(fail_polls=1, restore_exc=lost)
        result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                         poll=1, timeout=30, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": True, "state": "up", "path": self.PATH})
        self.assertEqual([(m, p) for m, p, _b, _t in seen], [
            ("GET", "/dvr"), ("PUT", "/backups/restore"), ("GET", "/dvr"),
            ("POST", "/dvr"), ("GET", "/dvr")])

    def test_restore_unanswered_put_timed_out_poll_then_up_is_unconfirmed(self):
        # An unanswered PUT, then a poll that times out (transport hiccup, no answer),
        # then enabled polls: the timeout proves no bounce — a hiccup before any
        # transition is not evidence the server went down — so the restore stays
        # unconfirmed to the deadline, never up. (An answered HTTP-error poll or a
        # refused connection would say down; see the bounce test above.)
        lost = dvr.DvrError("could not reach Channels DVR")
        lost.unanswered = True
        clock = _FakeClock()
        seen = []
        polls = {"n": 0}

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path))
            if method == "GET" and path == "/dvr":
                polls["n"] += 1
                if polls["n"] == 1:
                    return {"path": self.PATH, "enabled": True}   # capture, before the PUT
                if polls["n"] == 2:
                    timed_out = dvr.DvrError("could not reach Channels DVR at http://dvr: "
                                             "Read timed out. (read timeout=10)")
                    timed_out.unanswered = True
                    raise timed_out
                return {"path": self.PATH, "enabled": True}
            if method == "PUT" and path == "/backups/restore":
                raise lost
            if method == "POST" and path == "/dvr":
                return True
            raise AssertionError("unexpected call %s %s" % (method, path))

        result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                         poll=1, timeout=3, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": False, "state": "unconfirmed", "path": self.PATH})
        self.assertEqual(seen[:4], [("GET", "/dvr"), ("PUT", "/backups/restore"), ("GET", "/dvr"),
                                    ("POST", "/dvr")])   # the failed poll still tries the re-enable
        self.assertRestoreLockFree()

    def test_restore_unanswered_put_first_poll_up_never_reports_up(self):
        # The PUT's answer was lost: the server may never have gone down (the
        # restore may not have landed at all). An enabled first poll then proves
        # nothing — unconfirmed, never up — and no re-enable POST goes out.
        lost = dvr.DvrError("could not reach Channels DVR")
        lost.unanswered = True
        clock = _FakeClock()
        seen, call = self.injected_restore(fail_polls=0, restore_exc=lost)
        with self.assertLogs("coax.dvr", level="WARNING") as logs:
            result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                             poll=1, timeout=2, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": False, "state": "unconfirmed", "path": self.PATH})
        self.assertTrue(any("unconfirmed" in line for line in logs.output), logs.output)
        self.assertEqual([(m, p) for m, p, _b, _t in seen], [
            ("GET", "/dvr"), ("PUT", "/backups/restore"),
            ("GET", "/dvr"), ("GET", "/dvr"), ("GET", "/dvr")])   # polls only, no POST
        self.assertRestoreLockFree()

    def test_restore_unanswered_put_down_then_up_reports_up(self):
        # Polling continues past the (unconfirming) enabled first poll: once a
        # poll observes the server down and a later one enabled, the bounce is
        # confirmed and up is reported normally.
        lost = dvr.DvrError("could not reach Channels DVR")
        lost.unanswered = True
        clock = _FakeClock()
        seen = []
        polls = {"n": 0}

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path, body))
            if method == "GET" and path == "/dvr":
                polls["n"] += 1
                if polls["n"] == 1:
                    return {"path": self.PATH}                  # capture
                if polls["n"] == 3:                             # observed down
                    raise dvr.DvrError("dvr is down", 503)
                return {"path": self.PATH, "enabled": True}
            if method == "PUT" and path == "/backups/restore":
                raise lost
            if method == "POST" and path == "/dvr":
                return True
            raise AssertionError("unexpected call %s %s" % (method, path))

        with self.assertLogs("coax.dvr", level="WARNING") as logs:
            result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                             poll=1, timeout=30, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": True, "state": "up", "path": self.PATH})
        self.assertTrue(any("unconfirmed" in line for line in logs.output), logs.output)
        self.assertEqual([(m, p) for m, p, _b in seen], [
            ("GET", "/dvr"), ("PUT", "/backups/restore"), ("GET", "/dvr"),
            ("GET", "/dvr"), ("POST", "/dvr"), ("GET", "/dvr")])
        self.assertRestoreLockFree()

    def test_wait_up_shape_matrix_fail_closed(self):
        # Only a dict with enabled literally True is up. {}, 0, "false", None, a
        # list, True, missing enabled, enabled 0/"false"/"true"/1 — all read as
        # not up, each POSTs a re-enable, until the deadline (still-down).
        for shape in ({}, {"enabled": False}, {"enabled": 0}, {"enabled": "false"},
                      {"enabled": "true"}, {"enabled": 1}, {"path": self.PATH},
                      None, 0, "false", True, [], {"enabled": None}):
            with self.subTest(shape=shape):
                clock = _FakeClock()
                polls = []

                def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False,
                         shape=shape):
                    polls.append((method, path))
                    if method == "GET" and path == "/dvr":
                        return shape
                    if method == "POST" and path == "/dvr":
                        return True
                    raise AssertionError("unexpected call %s %s" % (method, path))

                result = dvradmin._wait_up(self.cfg(), self.PATH, call, poll=1, timeout=2,
                                           sleep=clock.sleep, clock=clock)
                self.assertEqual(result, {"ok": False, "state": "still-down", "path": self.PATH})
                self.assertEqual(polls.count(("POST", "/dvr")), 3)      # one per poll

    def test_wait_up_enabled_without_transition_is_unconfirmed(self):
        # An enabled first poll alone is not acceptance — it can race ahead of the
        # bounce a delivered restore just triggered. Without an observed down
        # transition the result is unconfirmed at the deadline, never up, and no
        # re-enable POST goes to a server that is already up.
        clock = _FakeClock()
        seen = []

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path))
            return {"path": self.PATH, "enabled": True}

        result = dvradmin._wait_up(self.cfg(), self.PATH, call, poll=1, timeout=3,
                                   sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": False, "state": "unconfirmed", "path": self.PATH})
        self.assertNotIn(("POST", "/dvr"), seen)

    def test_wait_up_never_up_without_observed_down(self):
        # Direct _wait_up: enabled polls forever and the server never goes down ->
        # unconfirmed at the deadline, with zero re-enable POSTs.
        clock = _FakeClock()
        seen = []

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path))
            if method == "GET" and path == "/dvr":
                return {"path": self.PATH, "enabled": True}
            if method == "POST" and path == "/dvr":
                return True
            raise AssertionError("unexpected call %s %s" % (method, path))

        with self.assertLogs("coax.dvr", level="WARNING"):
            result = dvradmin._wait_up(self.cfg(), self.PATH, call, poll=1, timeout=2,
                                       sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": False, "state": "unconfirmed", "path": self.PATH})
        self.assertNotIn(("POST", "/dvr"), seen)

    def test_wait_up_pre_disabled_server_needs_real_bounce_evidence(self):
        # Disabled before dispatch: staying disabled proves no bounce, so the re-enable
        # POST's own enabled answer afterwards is unconfirmed, never a false up. Real
        # down evidence (a refused connection) still accepts normally.
        for bounce, expected in ((False, "unconfirmed"), (True, "up")):
            with self.subTest(bounce=bounce):
                clock = _FakeClock()
                state = {"enabled": False, "bounced": False}

                def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False,
                         state=state, bounce=bounce):
                    if method == "GET" and path == "/dvr":
                        if bounce and not state["bounced"]:
                            state["bounced"] = True
                            exc = dvr.DvrError("Connection refused", 503)
                            exc.unanswered = True
                            raise exc
                        return {"path": self.PATH, "enabled": state["enabled"]}
                    if method == "POST" and path == "/dvr":
                        state["enabled"] = True
                        return True
                    raise AssertionError("unexpected call %s %s" % (method, path))

                result = dvradmin._wait_up(self.cfg(), self.PATH, call, poll=1, timeout=3,
                                           sleep=clock.sleep, clock=clock, before_enabled=False)
                self.assertEqual(result["state"], expected)
                self.assertEqual(result["path"], self.PATH)

    def test_restore_other_put_errors_propagate_with_no_poll_or_reenable(self):
        for exc in (dvr.DvrError("refused", 502),
                    dvr.DvrError("bad name", 400)):
            with self.subTest(exc=exc.message):
                if exc.message == "bad name":
                    exc.unanswered = False                  # explicitly answered: still propagates
                seen, call = self.injected_restore(restore_exc=exc)
                with self.assertRaises(dvr.DvrError) as ctx:
                    dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                            poll=0, timeout=5, sleep=_FakeClock().sleep,
                                            clock=_FakeClock())
                self.assertIs(ctx.exception, exc)
                self.assertEqual([(m, p) for m, p, _b, _t in seen],
                                 [("GET", "/dvr"), ("PUT", "/backups/restore")])
                self.assertRestoreLockFree()

    def test_restore_missing_path_is_502_before_any_put(self):
        for before in ({}, None, {"path": ""}, {"path": None}, [], {"other": 1}):
            with self.subTest(before=before):
                seen = []

                def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False,
                         before=before):
                    seen.append((method, path, body))
                    return before
                with self.assertRaises(dvr.DvrError) as ctx:
                    dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call)
                self.assertEqual(ctx.exception.status, 502)
                self.assertEqual(seen, [("GET", "/dvr", None)])   # never PUT blind
                self.assertRestoreLockFree()

    def test_restore_confirm_gate_is_400_with_zero_calls(self):
        for confirm in (False, None, 0, "", 1, "true"):
            with self.subTest(confirm=confirm):
                seen, call = self.injected_restore()
                with self.assertRaises(dvr.DvrError) as ctx:
                    dvradmin.backup_restore(self.cfg(), "b.zip", confirm=confirm, call=call)
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(seen, [])
        seen, call = self.injected_restore()
        with self.assertRaises(dvr.DvrError) as ctx:               # omitted confirm
            dvradmin.backup_restore(self.cfg(), "b.zip", call=call)
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(seen, [])

    def test_restore_still_down_never_raises_and_reenables_on_every_failed_poll(self):
        clock = _FakeClock()
        seen, call = self.injected_restore(fail_polls=999)
        result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                         poll=2, timeout=5, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": False, "state": "still-down", "path": self.PATH})
        self.assertEqual(clock.slept, [2, 2, 1])                    # last sleep capped at deadline
        posts = [s for s in seen if s[0] == "POST" and s[1] == "/dvr"]
        self.assertEqual(posts, [("POST", "/dvr", {"path": self.PATH}, "__unset__")] * 4)
        gets = [s for s in seen if s[0] == "GET"]
        self.assertEqual(len(gets), 6)                              # 1 capture + 4 polls (t=0,2,4,5) + final confirming read
        self.assertRestoreLockFree()

    def test_restore_disabled_poll_reenables_and_never_reports_up_while_disabled(self):
        clock = _FakeClock()
        seen = []
        state = {"restored": False, "polls": 0}

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path, body))
            if method == "GET" and path == "/dvr":
                if not state["restored"]:
                    return {"path": self.PATH, "enabled": True}
                state["polls"] += 1
                return {"path": self.PATH, "enabled": state["polls"] >= 2}
            if method == "PUT" and path == "/backups/restore":
                state["restored"] = True
                return True
            if method == "POST" and path == "/dvr":
                return True
            raise AssertionError("unexpected call %s %s" % (method, path))

        result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                         poll=1, timeout=30, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": True, "state": "up", "path": self.PATH})
        self.assertEqual(seen, [
            ("GET", "/dvr", None),                                  # capture: enabled
            ("PUT", "/backups/restore", {"Name": "b.zip"}),
            ("GET", "/dvr", None),                                  # answers, but recording disabled
            ("POST", "/dvr", {"path": self.PATH}),                  # re-enable
            ("GET", "/dvr", None),                                  # enabled now: up
        ])
        self.assertEqual(clock.slept, [1])

    def test_restore_disabled_through_deadline_is_still_down(self):
        clock = _FakeClock()
        state = {"restored": False}

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            if method == "GET" and path == "/dvr":
                # Enabled at capture; after the restore PUT it stays disabled to the deadline.
                return {"path": self.PATH, "enabled": not state["restored"]}
            if method == "PUT":
                state["restored"] = True
                return True
            if method == "POST":
                return True
            raise AssertionError("unexpected call %s %s" % (method, path))

        result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                         poll=1, timeout=2, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": False, "state": "still-down", "path": self.PATH})
        self.assertEqual(len([1 for _ in clock.slept]), 2)

    def test_restore_timeout_zero_is_still_down_after_one_failed_poll(self):
        clock = _FakeClock()
        seen, call = self.injected_restore(fail_polls=999)
        result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                         poll=3, timeout=0, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": False, "state": "still-down", "path": self.PATH})
        self.assertEqual([(m, p) for m, p, _b, _t in seen],
                         [("GET", "/dvr"), ("PUT", "/backups/restore"),
                          ("GET", "/dvr"), ("POST", "/dvr"), ("GET", "/dvr")])   # + final confirming read
        self.assertEqual(clock.slept, [])

    def test_restore_reenable_failure_is_logged_ignored_and_poll_decides(self):
        clock = _FakeClock()
        seen, call = self.injected_restore(fail_polls=1,
                                           reenable_exc=dvr.DvrError("setup refused", 502))
        with self.assertLogs("coax.dvr", level="WARNING") as logs:
            result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                             poll=1, timeout=30, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": True, "state": "up", "path": self.PATH})
        self.assertTrue(any("re-enable" in line for line in logs.output), logs.output)
        self.assertEqual(len([s for s in seen if s[0] == "POST"]), 1)

    def test_restore_poll_raising_non_dvr_error_degrades_to_unconfirmed(self):
        # A poll that raises anything other than DvrError is a failed poll, not a
        # crash: one re-enable POST on the first failed poll, then unconfirmed — an
        # unexpected failure proves no bounce (only answered/refused polls say down).
        seen = []
        captured = {"done": False}

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path, body))
            if method == "GET" and path == "/dvr":
                if not captured["done"]:
                    captured["done"] = True
                    return {"path": self.PATH, "enabled": True}
                raise RuntimeError("poll boom")
            if method == "PUT" and path == "/backups/restore":
                return True
            if method == "POST" and path == "/dvr":
                return True
            raise AssertionError("unexpected call %s %s" % (method, path))

        clock = _FakeClock()
        with self.assertLogs("coax.dvr", level="WARNING") as logs:
            result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call,
                                             poll=1, timeout=0, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": False, "state": "unconfirmed", "path": self.PATH})
        self.assertEqual(seen, [
            ("GET", "/dvr", None),
            ("PUT", "/backups/restore", {"Name": "b.zip"}),
            ("GET", "/dvr", None),
            ("POST", "/dvr", {"path": self.PATH}),
            ("GET", "/dvr", None),   # final confirming read (raises again, swallowed)
        ])
        self.assertTrue(any("poll boom" in line for line in logs.output), logs.output)
        self.assertRestoreLockFree()

    def test_restore_lock_contention_is_409_with_zero_calls(self):
        seen, call = self.injected_restore()
        self.assertTrue(dvradmin._RESTORE_LOCK.acquire(blocking=False))
        try:
            with self.assertRaises(dvr.DvrError) as ctx:
                dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, call=call)
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(seen, [])
        finally:
            dvradmin._RESTORE_LOCK.release()
        self.assertRestoreLockFree()

    # -- FakeDvr HTTP state machine ---------------------------------------------------

    def test_restore_bounce_through_the_fake_dvr(self):
        name = self.fake.backups[0]["Name"]
        result = dvradmin.backup_restore(self.cfg(), name, confirm=True, poll=0, timeout=5)
        self.assertEqual(result, {"ok": True, "state": "up", "path": self.fake.path})
        self.assertEqual(self.fake.calls(), [
            ("GET", "/dvr"),
            ("PUT", "/backups/restore"),
            ("GET", "/dvr"),                                        # down: 503
            ("POST", "/dvr"),
            ("GET", "/dvr"),                                        # up again
        ])
        self.assertEqual(self.fake.requests[1][2], {"Name": name})
        self.assertEqual(self.fake.requests[3][2], {"path": self.fake.path})
        self.assertTrue(self.fake.up)

    def test_restore_still_down_through_the_fake_when_reenable_does_not_work(self):
        self.fake.reenable_works = False
        result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, poll=0, timeout=0)
        self.assertEqual(result, {"ok": False, "state": "still-down", "path": self.fake.path})
        self.assertEqual(self.fake.calls(), [
            ("GET", "/dvr"), ("PUT", "/backups/restore"), ("GET", "/dvr"), ("POST", "/dvr"),
            ("GET", "/dvr")])   # final confirming read after the last POST
        self.assertFalse(self.fake.up)

    def test_restore_dropped_put_answer_through_the_fake_still_proceeds(self):
        self.fake.fail_restore_answer = True                        # PUT recorded, answer dropped
        result = dvradmin.backup_restore(self.cfg(), "b.zip", confirm=True, poll=0, timeout=5)
        self.assertEqual(result, {"ok": True, "state": "up", "path": self.fake.path})
        self.assertFalse(self.fake.fail_restore_answer)             # one-shot consumed
        self.assertEqual(self.fake.calls(), [
            ("GET", "/dvr"), ("PUT", "/backups/restore"), ("GET", "/dvr"),
            ("POST", "/dvr"), ("GET", "/dvr")])

    # -- upload ------------------------------------------------------------------------

    def test_restore_upload_round_trip_through_the_fake_dvr(self):
        payload = b"PK\x03\x04zip\r\n--BOUNDXlookalike mid--BOUNDline\x00\xffbytes"
        fileobj = io.BytesIO(payload)
        result = dvradmin.backup_restore_upload(self.cfg(), fileobj, "my backup.zip",
                                                confirm=True, poll=0, timeout=5)
        self.assertEqual(result, {"ok": True, "state": "up", "path": self.fake.path})
        self.assertEqual(self.fake.calls(), [
            ("GET", "/dvr"),
            ("POST", "/backups/restore/upload"),
            ("GET", "/dvr"),
            ("POST", "/dvr"),
            ("GET", "/dvr"),
        ])
        upload = next(r for r in self.fake.requests if r[1] == "/backups/restore/upload")
        self.assertIn(payload, upload.raw)                          # exact payload bytes upstream
        self.assertIn(b'name="file"', upload.raw)
        self.assertIn(b"my backup.zip", upload.raw)                # filename with spaces
        self.assertIn(b"application/zip", upload.raw)
        self.assertFalse(fileobj.closed)                            # caller keeps ownership

    def test_restore_upload_success_uses_the_same_wait_up_tail(self):
        seen = []
        polls = {"n": 0}

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path, body))
            if method == "GET" and path == "/dvr":
                polls["n"] += 1
                if polls["n"] == 1:
                    return {"path": self.PATH}                    # capture
                if polls["n"] == 2:                                 # first poll after upload: down
                    raise dvr.DvrError("dvr is down", 503)
                return {"path": self.PATH, "enabled": True}
            if method == "POST" and path == "/dvr":
                return True
            raise AssertionError("unexpected call %s %s" % (method, path))

        clock = _FakeClock()
        fileobj = io.BytesIO(b"zipbytes")
        resp = mock.Mock(status_code=200, text="ok")
        with mock.patch.object(dvradmin.requests, "post", return_value=resp) as post:
            result = dvradmin.backup_restore_upload(
                self.cfg(), fileobj, "up.zip", confirm=True, call=call,
                poll=1, timeout=30, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": True, "state": "up", "path": self.PATH})
        self.assertEqual(seen, [
            ("GET", "/dvr", None),                                  # before_path captured first
            ("GET", "/dvr", None),                                  # first poll: down
            ("POST", "/dvr", {"path": self.PATH}),                  # re-enable once
            ("GET", "/dvr", None),                                  # up
        ])
        args, kwargs = post.call_args
        self.assertEqual(args, (self.fake.url + "/backups/restore/upload",))
        self.assertEqual(kwargs["timeout"], (10, 300))
        self.assertNotIn("files", kwargs)                           # never buffered whole in RAM
        sent = b"".join(kwargs["data"])
        self.assertIn(b'name="file"; filename="up.zip"', sent)
        self.assertIn(b"Content-Type: application/zip\r\n\r\nzipbytes\r\n--", sent)
        self.assertTrue(kwargs["headers"]["Content-Type"].startswith("multipart/form-data; boundary="))
        # Single framing: no manual Content-Length (requests sends the generator chunked).
        self.assertNotIn("Content-Length", kwargs["headers"])
        prepped = dvradmin.requests.Request(
            "POST", self.fake.url + "/backups/restore/upload", data=iter([sent]),
            headers=kwargs["headers"]).prepare()
        self.assertNotIn("Content-Length", prepped.headers)
        self.assertEqual(prepped.headers.get("Transfer-Encoding"), "chunked")
        self.assertFalse(fileobj.closed)

    def test_upload_stream_reads_in_bounded_chunks(self):
        class Counting(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.sizes = []

            def read(self, size=-1):
                self.sizes.append(size)
                return super().read(size)

        payload = b"x" * (dvradmin._UPLOAD_CHUNK * 2 + 7)
        fileobj = Counting(payload)
        body, headers = dvradmin._upload_stream(fileobj, "big.zip")
        head = next(body)
        chunks = list(body)
        self.assertEqual(b"".join(chunks), payload + chunks[-1])
        self.assertTrue(fileobj.sizes)   # nonempty: a one-shot whole-archive read fails here
        self.assertTrue(all(0 < s <= dvradmin._UPLOAD_CHUNK for s in fileobj.sizes))
        # Single framing, always chunked: never a manual Content-Length on a generator
        # (requests would prepare BOTH Content-Length and Transfer-Encoding).
        self.assertNotIn("Content-Length", headers)
        prepped = dvradmin.requests.Request(
            "POST", "http://dvr.test/backups/restore/upload", data=iter([b"x"]),
            headers=headers).prepare()
        self.assertNotIn("Content-Length", prepped.headers)
        self.assertEqual(prepped.headers.get("Transfer-Encoding"), "chunked")

    def test_upload_stream_non_seekable_is_chunked(self):
        class Pipe:
            def __init__(self, data):
                self.left = data

            def read(self, size=-1):
                chunk, self.left = self.left[:size], self.left[size:]
                return chunk

        body, headers = dvradmin._upload_stream(Pipe(b"abc"), "pipe.zip")
        self.assertNotIn("Content-Length", headers)                 # single framing, chunked
        self.assertIn(b"abc", b"".join(body))

    def test_restore_upload_confirm_gate_is_400_with_no_call_and_no_post(self):
        for confirm in (False, None, 0, "", 1, "true"):
            with self.subTest(confirm=confirm):
                seen, call = self.injected_restore()
                self.fake.requests.clear()
                with mock.patch.object(dvradmin.requests, "post") as post:
                    with self.assertRaises(dvr.DvrError) as ctx:
                        dvradmin.backup_restore_upload(self.cfg(), io.BytesIO(b"x"), "up.zip",
                                                       confirm=confirm, call=call,
                                                       poll=0, timeout=0)
                    post.assert_not_called()
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(seen, [])
                self.assertEqual(self.fake.requests, [])

    def test_restore_upload_missing_path_is_502_before_any_upload(self):
        seen, call = self.injected_restore(missing_path=True)
        fileobj = io.BytesIO(b"x")
        with mock.patch.object(dvradmin.requests, "post") as post:
            with self.assertRaises(dvr.DvrError) as ctx:
                dvradmin.backup_restore_upload(self.cfg(), fileobj, "up.zip", confirm=True,
                                               call=call, poll=0, timeout=0)
            post.assert_not_called()
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual([(m, p) for m, p, _b, _t in seen], [("GET", "/dvr")])
        self.assertFalse(fileobj.closed)
        self.assertRestoreLockFree()

    def test_restore_upload_non_2xx_is_502_with_truncated_text_and_no_poll(self):
        seen, call = self.injected_restore()
        fileobj = io.BytesIO(b"x")
        resp = mock.Mock(status_code=500, text="A" * 1000 + "TAILSECRET")
        with mock.patch.object(dvradmin.requests, "post", return_value=resp) as post:
            with self.assertRaises(dvr.DvrError) as ctx:
                dvradmin.backup_restore_upload(self.cfg(), fileobj, "my backup.zip",
                                               confirm=True, call=call, poll=0, timeout=0)
        self.assertEqual(ctx.exception.status, 502)
        self.assertIn("A" * 300, ctx.exception.message)
        self.assertNotIn("A" * 301, ctx.exception.message)         # truncated
        self.assertNotIn("TAILSECRET", ctx.exception.message)
        self.assertNotIn("my backup.zip", ctx.exception.message)   # no filename in the error
        self.assertEqual([(m, p) for m, p, _b, _t in seen], [("GET", "/dvr")])
        self.assertEqual(post.call_args[0], (self.fake.url + "/backups/restore/upload",))
        self.assertFalse(fileobj.closed)
        self.assertRestoreLockFree()

    def test_restore_upload_transport_error_up_first_poll_never_reenables(self):
        # The upload may never have landed (transport error before delivery):
        # every poll reads enabled and the server never goes down, so the result
        # is unconfirmed — never a false "up" — and no re-enable POST goes out.
        seen = []
        polls = {"n": 0}

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path, body))
            if method == "GET" and path == "/dvr":
                polls["n"] += 1
                if polls["n"] == 1:
                    return {"path": self.PATH}                    # capture
                return {"path": self.PATH, "enabled": True}
            if method == "POST" and path == "/dvr":
                return True
            raise AssertionError("unexpected call %s %s" % (method, path))

        clock = _FakeClock()
        fileobj = io.BytesIO(b"x")
        with mock.patch.object(dvradmin.requests, "post",
                               side_effect=dvradmin.requests.ConnectionError("boom")), \
                self.assertLogs("coax.dvr", level="WARNING") as logs:
            result = dvradmin.backup_restore_upload(
                self.cfg(), fileobj, "up.zip", confirm=True, call=call,
                poll=1, timeout=2, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": False, "state": "unconfirmed", "path": self.PATH})
        self.assertTrue(any("boom" in line for line in logs.output), logs.output)
        self.assertTrue(any("unconfirmed" in line for line in logs.output), logs.output)
        self.assertEqual(seen, [("GET", "/dvr", None), ("GET", "/dvr", None),
                                ("GET", "/dvr", None), ("GET", "/dvr", None)])
        self.assertFalse(fileobj.closed)
        self.assertRestoreLockFree()

    def test_restore_upload_transport_error_down_then_up_reenables_once(self):
        seen = []
        polls = {"n": 0}

        def call(cfg, method, path, body=None, timeout="__unset__", missing_ok=False):
            seen.append((method, path, body))
            if method == "GET" and path == "/dvr":
                polls["n"] += 1
                if polls["n"] == 1:
                    return {"path": self.PATH}                    # capture
                if polls["n"] == 2:                                 # first poll after upload: down
                    raise dvr.DvrError("dvr is down", 503)
                return {"path": self.PATH, "enabled": True}
            if method == "POST" and path == "/dvr":
                return True
            raise AssertionError("unexpected call %s %s" % (method, path))

        clock = _FakeClock()
        fileobj = io.BytesIO(b"x")
        with mock.patch.object(dvradmin.requests, "post",
                               side_effect=dvradmin.requests.ConnectionError("boom")), \
                self.assertLogs("coax.dvr", level="WARNING"):
            result = dvradmin.backup_restore_upload(
                self.cfg(), fileobj, "up.zip", confirm=True, call=call,
                poll=1, timeout=30, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {"ok": True, "state": "up", "path": self.PATH})
        self.assertEqual(seen, [
            ("GET", "/dvr", None),                                  # before_path captured first
            ("GET", "/dvr", None),                                  # first poll: down
            ("POST", "/dvr", {"path": self.PATH}),                  # re-enable, exactly once
            ("GET", "/dvr", None),                                  # up
        ])
        self.assertFalse(fileobj.closed)
        self.assertRestoreLockFree()

    def test_restore_upload_lock_contention_is_409_with_no_post(self):
        seen, call = self.injected_restore()
        self.assertTrue(dvradmin._RESTORE_LOCK.acquire(blocking=False))
        try:
            with mock.patch.object(dvradmin.requests, "post") as post:
                with self.assertRaises(dvr.DvrError) as ctx:
                    dvradmin.backup_restore_upload(self.cfg(), io.BytesIO(b"x"), "up.zip",
                                                   confirm=True, call=call, poll=0, timeout=0)
                post.assert_not_called()
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(seen, [])
        finally:
            dvradmin._RESTORE_LOCK.release()

    def test_restore_upload_invalid_filename_is_400_with_no_call(self):
        for filename in ("", None, 123, "a\x00b", b"up.zip", "a\r\nb.zip", "a\tb", "a\x01b", "a\x7fb"):
            with self.subTest(filename=filename):
                seen, call = self.injected_restore()
                with mock.patch.object(dvradmin.requests, "post") as post:
                    with self.assertRaises(dvr.DvrError) as ctx:
                        dvradmin.backup_restore_upload(self.cfg(), io.BytesIO(b"x"), filename,
                                                       confirm=True, call=call, poll=0, timeout=0)
                    post.assert_not_called()
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(seen, [])

    # -- switched off ---------------------------------------------------------------------

    def test_restore_and_upload_with_the_dvr_off_are_400_and_touch_nothing(self):
        def off(cfg):
            cfg["channels_dvr"]["enabled"] = False
        self.store.update(off)
        cfg = self.cfg()
        attempts = [
            lambda: dvradmin.backup_restore(cfg, "b.zip", confirm=True, poll=0, timeout=0),
            lambda: dvradmin.backup_restore(cfg, "", confirm=False),      # require_on first
            lambda: dvradmin.backup_restore_upload(cfg, io.BytesIO(b"x"), "up.zip",
                                                   confirm=True, poll=0, timeout=0),
            lambda: dvradmin.backup_restore_upload(cfg, io.BytesIO(b"x"), "",
                                                   confirm=False),          # require_on first
        ]
        with mock.patch.object(dvradmin.requests, "post") as post:
            for attempt in attempts:
                self.fake.requests.clear()
                with self.assertRaises(dvr.DvrError) as ctx:
                    attempt()
                self.assertEqual(ctx.exception.status, 400)
                self.assertIn("switched off", ctx.exception.message)
                self.assertEqual(self.fake.requests, [])
            post.assert_not_called()
        self.assertRestoreLockFree()


class DvrAdminMultipartTests(unittest.TestCase):
    """parse_multipart: streaming boundary parser (256 KiB reads, unresolved tail kept),
    file parts spooled to TemporaryFile, text fields collected, malformed → DvrError 400."""

    BOUNDARY = b"BOUND"

    def build(self, parts, boundary=None, preamble=b"", epilogue=b"", final_crlf=True):
        boundary = self.BOUNDARY if boundary is None else boundary
        out = bytearray(preamble)
        for header_lines, body in parts:
            out += b"--" + boundary + b"\r\n"
            for line in header_lines:
                out += line + b"\r\n"
            out += b"\r\n" + body + b"\r\n"
        out += b"--" + boundary + b"--" + (b"\r\n" if final_crlf else b"") + epilogue
        return bytes(out)

    def assert400(self, fn):
        with self.assertRaises(dvr.DvrError) as ctx:
            fn()
        self.assertEqual(ctx.exception.status, 400)

    def test_round_trip_text_empty_and_binary_file_with_lookalikes(self):
        payload = (b"start--BOUNDmidline\r\n--BOUNDX lookalike\r\n--BOUND\rX second"
                   b"\r\n--BOU short\x00\xffbinary\x01end")
        body = self.build([
            ([b'Content-Disposition: form-data; name="confirm"'], b"true"),
            ([b'Content-Disposition: form-data; name="note"'], b""),
            ([b'Content-Disposition: form-data; name="file"; filename="my backup.zip"'],
             payload),
        ])
        for boundary in (b"BOUND", "BOUND"):                       # bytes and str both normalize
            with self.subTest(boundary=type(boundary).__name__):
                fields, parts = dvradmin.parse_multipart(io.BytesIO(body), len(body), boundary)
                self.assertEqual(fields, {"confirm": "true", "note": ""})
                self.assertEqual(list(parts), ["file"])
                filename, spool = parts["file"]
                self.assertEqual(filename, "my backup.zip")
                self.assertEqual(spool.tell(), 0)                  # rewound for the caller
                self.assertEqual(spool.read(), payload)            # exact, lookalikes preserved
                spool.close()

    def test_filename_with_spaces_and_semicolon_inside_quotes(self):
        body = self.build([
            ([b'Content-Disposition: form-data; name="file"; '
              b'filename="my; backup v2.zip"'], b"data"),
        ])
        _fields, parts = dvradmin.parse_multipart(io.BytesIO(body), len(body), "BOUND")
        filename, spool = parts["file"]
        self.assertEqual(filename, "my; backup v2.zip")
        self.assertEqual(spool.read(), b"data")
        spool.close()

    def test_tiny_reads_still_split_only_on_real_delimiters(self):
        payload = b"aa\r\n--BOUNDXbb--BOUNDcc\r\n--BOUND\rXdd" * 20
        body = self.build([
            ([b'Content-Disposition: form-data; name="confirm"'], b"true"),
            ([b'Content-Disposition: form-data; name="file"; filename="x.zip"'], payload),
        ])
        stream = _TinyStream(body, step=3)                         # delimiter split every way
        fields, parts = dvradmin.parse_multipart(stream, len(body), b"BOUND")
        self.assertEqual(fields, {"confirm": "true"})
        _filename, spool = parts["file"]
        self.assertEqual(spool.read(), payload)
        spool.close()
        self.assertLessEqual(stream.served, len(body))             # never reads past Content-Length
        self.assertTrue(stream.requested)
        self.assertTrue(all(0 < s <= 256 * 1024 for s in stream.requested), stream.requested[:5])

    def test_payload_larger_than_one_read_chunk_spools_exactly(self):
        pattern = b"A" * 997 + b"\r\n--BOUNDX" + b"B" * 13 + b"\r\n--BOUND\rX"
        payload = (pattern * 400)[:300000]
        self.assertGreater(len(payload), 256 * 1024)
        body = self.build([
            ([b'Content-Disposition: form-data; name="file"; filename="big.zip"'], payload),
        ])
        fields, parts = dvradmin.parse_multipart(io.BytesIO(body), len(body), self.BOUNDARY)
        self.assertEqual(fields, {})
        _filename, spool = parts["file"]
        self.assertEqual(spool.read(), payload)
        spool.close()

    def test_preamble_epilogue_and_final_boundary_without_trailing_crlf(self):
        parts = [([b'Content-Disposition: form-data; name="confirm"'], b"true")]
        bodies = [
            self.build(parts, preamble=b"junk preamble\r\n--BOUNDX lookalike\r\n",
                       epilogue=b"epilogue after final"),
            self.build(parts, final_crlf=False),
        ]
        for body in bodies:
            with self.subTest(body=body[:24]):
                fields, _parts = dvradmin.parse_multipart(io.BytesIO(body), len(body), "BOUND")
                self.assertEqual(fields, {"confirm": "true"})

    def test_utf8_text_field_and_empty_file_part(self):
        body = self.build([
            ([b'Content-Disposition: form-data; name="note"'], "héllo ✓".encode("utf-8")),
            ([b'Content-Disposition: form-data; name="file"; filename="empty.zip"'], b""),
        ])
        fields, parts = dvradmin.parse_multipart(io.BytesIO(body), len(body), self.BOUNDARY)
        self.assertEqual(fields, {"note": "héllo ✓"})
        filename, spool = parts["file"]
        self.assertEqual((filename, spool.read()), ("empty.zip", b""))
        spool.close()

    def test_truncated_bodies_are_400(self):
        valid = self.build([
            ([b'Content-Disposition: form-data; name="file"; filename="x.zip"'], b"payload"),
        ])
        cases = [
            (io.BytesIO(valid[:-10]), len(valid)),                 # cut inside the final boundary
            (io.BytesIO(valid[:len(valid) // 2]), len(valid) // 2),  # cut mid-part
            (io.BytesIO(valid[:-20]), len(valid) + 50),             # stream ends (pre-final) before declared length
            (io.BytesIO(valid), len(valid) - 5),                    # declared length cuts the final boundary
            (io.BytesIO(b'--BOUND\r\nContent-Disposition: form-data; name="x"'),
             len(b'--BOUND\r\nContent-Disposition: form-data; name="x"')),  # unterminated headers
            (io.BytesIO(b"--BOUND\r\nContent-Disposition: form-data; name=\"x\"\r\n\r\nbody\r\n"),
             len(b"--BOUND\r\nContent-Disposition: form-data; name=\"x\"\r\n\r\nbody\r\n")),  # no final boundary
            (io.BytesIO(b""), 0),                                   # empty body
        ]
        for stream, length in cases:
            with self.subTest(length=length):
                self.assert400(lambda stream=stream, length=length:
                               dvradmin.parse_multipart(stream, length, b"BOUND"))

    def test_oversized_part_headers_are_400(self):
        body = self.build([
            ([b'Content-Disposition: form-data; name="file"; filename="x.zip"',
              b"X-Pad: " + b"P" * 9000], b"data"),
        ])
        self.assert400(lambda: dvradmin.parse_multipart(io.BytesIO(body), len(body), b"BOUND"))

    def test_text_field_over_64_kib_is_400_and_file_parts_are_unaffected(self):
        body = self.build([
            ([b'Content-Disposition: form-data; name="note"'], b"x" * (64 * 1024 + 1)),
            ([b'Content-Disposition: form-data; name="file"; filename="x.zip"'],
             b"payload"),
        ])
        self.assert400(lambda: dvradmin.parse_multipart(io.BytesIO(body), len(body), b"BOUND"))
        # Exactly at the cap is a valid text field.
        body = self.build([
            ([b'Content-Disposition: form-data; name="note"'], b"x" * (64 * 1024)),
        ])
        fields, _parts = dvradmin.parse_multipart(io.BytesIO(body), len(body), b"BOUND")
        self.assertEqual(fields, {"note": "x" * (64 * 1024)})
        # A file part well over the text cap still spools whole.
        payload = b"y" * (64 * 1024 + 1)
        body = self.build([
            ([b'Content-Disposition: form-data; name="file"; filename="x.zip"'], payload),
        ])
        _fields, parts = dvradmin.parse_multipart(io.BytesIO(body), len(body), b"BOUND")
        _filename, spool = parts["file"]
        self.assertEqual(spool.read(), payload)
        spool.close()

    def test_too_many_parts_is_400(self):
        # The restore-upload carries confirm + file; a flood of tiny distinct
        # parts must not allocate unbounded buffers/spools before any check.
        many = [([f'Content-Disposition: form-data; name="f{i}"'.encode()], b"")
                for i in range(dvradmin._PARTS_MAX + 2)]
        body = self.build(many)
        self.assert400(lambda: dvradmin.parse_multipart(io.BytesIO(body), len(body), b"BOUND"))

    def test_aggregate_text_over_the_cap_is_400(self):
        # Each field fits the per-field cap; together they exceed the aggregate
        # RAM budget for held text fields.
        half = dvradmin._TEXT_TOTAL_MAX // 2 + 1
        body = self.build([
            ([b'Content-Disposition: form-data; name="a"'], b"x" * half),
            ([b'Content-Disposition: form-data; name="b"'], b"y" * half),
        ])
        self.assert400(lambda: dvradmin.parse_multipart(io.BytesIO(body), len(body), b"BOUND"))

    def test_normal_confirm_and_file_upload_still_parses(self):
        body = self.build([
            ([b'Content-Disposition: form-data; name="confirm"'], b"true"),
            ([b'Content-Disposition: form-data; name="file"; filename="x.zip"'], b"PK\x03\x04data"),
        ])
        fields, parts = dvradmin.parse_multipart(io.BytesIO(body), len(body), b"BOUND")
        self.assertEqual(fields, {"confirm": "true"})
        _filename, spool = parts["file"]
        self.assertEqual(spool.read(), b"PK\x03\x04data")
        spool.close()

    def test_part_without_a_name_is_400(self):
        body = self.build([
            ([b'Content-Disposition: form-data; filename="x.zip"'], b"data"),
        ])
        self.assert400(lambda: dvradmin.parse_multipart(io.BytesIO(body), len(body), b"BOUND"))
        body = self.build([([b"Content-Type: text/plain"], b"data")])
        self.assert400(lambda: dvradmin.parse_multipart(io.BytesIO(body), len(body), b"BOUND"))

    def test_invalid_boundary_and_content_length_are_400(self):
        for boundary in ("", b"", None, 123, 1.5):
            with self.subTest(boundary=boundary):
                self.assert400(lambda boundary=boundary:
                               dvradmin.parse_multipart(io.BytesIO(b"x"), 1, boundary))
        for length in (None, -1, "10", True, 1.5):
            with self.subTest(length=length):
                self.assert400(lambda length=length:
                               dvradmin.parse_multipart(io.BytesIO(b"x"), length, b"BOUND"))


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

    def test_a_deleted_provider_stays_deleted(self):
        self.fake.devices = self.DEVICES
        dvr.sync_hdhr_provider(self.store, self.store.get())
        self.store.update(lambda c: c.update(providers=[p for p in c["providers"] if p["id"] != dvr.HDHR_PROVIDER_ID]))
        dvr.sync_hdhr_provider(self.store, self.store.get())
        self.assertFalse(any(p["id"] == dvr.HDHR_PROVIDER_ID for p in self.store.get()["providers"]))

    def test_one_from_before_the_mark_stays_deleted_too(self):
        self.fake.devices = self.DEVICES
        dvr.sync_hdhr_provider(self.store, self.store.get())
        self.store.update(lambda c: c["channels_dvr"].pop("hdhr_made"))
        dvr.sync_hdhr_provider(self.store, self.store.get())     # sees the provider: marks it
        self.store.update(lambda c: c.update(providers=[p for p in c["providers"] if p["id"] != dvr.HDHR_PROVIDER_ID]))
        dvr.sync_hdhr_provider(self.store, self.store.get())
        self.assertFalse(any(p["id"] == dvr.HDHR_PROVIDER_ID for p in self.store.get()["providers"]))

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

    def test_a_split_lineups_hls_start_follows_its_ts_part(self):
        """Numbers counted from a start: the HLS source starts after the MPEG-TS entries, and has to be written
        again when their count changes, or two channels are on one number in Channels DVR."""
        self.split_config()
        syncer = dvr.Syncer(self.store, start=False)
        syncer.add("cable", {"guide": "xmltv", "numbering": "ignore", "start_number": "500"})
        self.assertEqual(self.fake.sources["coaxcablehls"]["start_number"], "501")
        self.store.update(lambda c: c["lineups"][0].__setitem__("channels", [1, 2, 3]))   # one more MPEG-TS channel
        syncer.sync_all()
        self.assertEqual(syncer.baseline["cable"]["numbers"], {"coax-1": "500", "coax-2": "501", "coax-3": "502"})
        self.assertEqual(self.fake.sources["coaxcablehls"]["start_number"], "502")
        marker = len(self.fake.calls())
        self.store.update(lambda c: c["lineups"][0].__setitem__("channels", [1, 3]))
        syncer.sync_all()
        self.assertEqual(self.fake.sources["coaxcablehls"]["start_number"], "501")
        self.assertIn(("POST", "/providers/m3u/sources/coaxcablehls/refresh"), self.fake.calls()[marker:])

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

    def test_recording_the_hls_key_reuses_the_shared_guide(self):
        self.split_config()
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [1]}))
        calls = []
        syncer = dvr.Syncer(self.store, start=False, xmltv_refresh=calls.append)
        for key in ("cable", "sports"):
            syncer.add(key, {"guide": "gracenote_xmltv"})

        def edit(cfg):
            cfg["lineups"][0]["dvr"].pop("hls_key", None)
            cfg["channels"][0]["guide"].update(mode="xmltv", xmltv_id="new.us")
            cfg["channels"][-1]["name"] = "Updated HLS"

        self.store.update(edit)
        calls.clear()
        syncer.sync_all()
        self.assertTrue(syncer.last_result("sports")["ok"])
        self.assertEqual(self.store.get()["lineups"][0]["dvr"]["hls_key"], dvr.device_id("cable", "hls"))
        self.assertEqual(len(calls), 1)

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

        def capture_force():
            owed_at_force.append(set(syncer2._owed))
            return real_force()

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

        def capture_force():
            owed_at_force.append(set(syncer._owed))
            return real_force()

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

    def test_raised_refresh_preserves_disk_reason_without_private_path(self):
        refresh = mock.Mock(side_effect=OSError(errno.ENOSPC, "private detail", "/private/path"))
        syncer = dvr.Syncer(self.store, start=False, xmltv_refresh=refresh)
        syncer.add("cable", {"guide": "xmltv"})
        self.store.update(lambda c: next(l for l in c["lineups"] if l["id"] == "cable")["channels"].append(2))
        with self.assertLogs("coax.dvr", "WARNING") as logs:
            syncer.sync_all(tick=True)
        result = syncer.last_result("cable")
        self.assertFalse(result["ok"])
        for text in (result["error"], str(logs.output)):
            self.assertIn("XMLTV full refresh failed: " + os.strerror(errno.ENOSPC), text)
            self.assertNotIn("private", text)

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
        self.syncer._force_guide = lambda: None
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
        self.syncer.stop()   # The pending Add pass could otherwise retry the failure too.
        self.syncer.thread.join()
        def renumber(cfg):
            cfg["channels"][0]["number"] = "150"
        with mock.patch.object(dvr, "force_guide", side_effect=dvr.DvrError("busy")) as failing, \
                self.assertLogs("coax.dvr", level="WARNING"):
            self.store.update(renumber)
            self.syncer.sync_all()
        self.assertEqual(failing.call_count, 1)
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

    def test_pending_refresh_uses_the_current_dvr_or_waits(self):
        self.syncer.stop()
        self.syncer.thread.join()  # The startup tuner sweep must finish before we mock config reads.
        current = self.store.get()
        current["channels_dvr"]["url"] = "http://new.invalid"
        off = {"channels_dvr": dict(current["channels_dvr"], enabled=False)}
        self.syncer._owed.add("cable")
        with mock.patch.object(dvr, "force_guide") as send, \
                mock.patch.object(self.store, "get", side_effect=[OSError(), off, current]) as read:
            for _ in range(2):
                self.syncer._force_guide()
                send.assert_not_called()
                self.assertEqual(self.syncer._owed, {"cable"})
            self.syncer._force_guide()
            send.assert_called_once_with(current)
            self.assertFalse(self.syncer._owed)
            self.syncer._force_guide()
            self.assertEqual(read.call_count, 3)

    def test_refused_refresh_warns_once_per_streak(self):
        self.stop_background_sync()
        def warnings(*errors):
            with mock.patch.object(dvr, "force_guide", side_effect=errors), \
                    self.assertLogs("coax.dvr", "DEBUG") as logs:
                for _ in errors:
                    self.syncer._owed.add("cable")
                    self.syncer._force_guide()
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

    def stop_background_sync(self):
        # The pass queued by Add may already be running when we install mocks.
        self.syncer.stop()
        self.syncer.thread.join()

    def sync_with_interruption(self, interrupt):
        lock = self.syncer.lock

        def finish_snapshot(*args):
            # Another operation wins the lock between the pass snapshot and the lineup sync.
            self.syncer.lock = lock
            lock.__exit__(*args)
            interrupt()

        with mock.patch.object(self.syncer, "lock") as gate:
            gate.__enter__.side_effect = lock.__enter__
            gate.__exit__.side_effect = finish_snapshot
            self.syncer.sync_all()

    def test_pass_started_before_add_keeps_the_new_numbering(self):
        self.stop_background_sync()

        def add():
            self.syncer.add("cable", {"guide": "gracenote_xmltv", "numbering": "ignore", "start_number": "800"})

        self.sync_with_interruption(add)
        self.assertEqual(self.fake.calls().count(("PUT", "/dvr/guide?force=true")), 1)
        self.assertEqual(self.syncer.baseline["cable"]["numbers"], {"coax-1": "800"})

    def assert_skipped_after_reload(self, edit):
        self.stop_background_sync()

        def interrupt():
            # The pass reads the latest config under the lock even if no baseline changed.
            self.store.update(edit)

        with mock.patch.object(self.syncer, "_sync") as sync:
            self.sync_with_interruption(interrupt)
            sync.assert_not_called()

    def test_reload_pauses_when_dvr_switched_off(self):
        self.assert_skipped_after_reload(lambda cfg: cfg["channels_dvr"].update(enabled=False))
        self.assertIn("cable", self.syncer.baseline)

    def test_reload_skips_deleted_lineup(self):
        self.assert_skipped_after_reload(lambda cfg: cfg["lineups"].clear())

    def test_reload_skips_lineup_removed_from_dvr(self):
        self.assert_skipped_after_reload(lambda cfg: cfg["lineups"][0].update(dvr={}))

    def test_reload_skips_later_unlinked_lineup_with_unchanged_baseline(self):
        self.stop_background_sync()
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [2]}))
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})

        def interrupt():
            self.store.update(lambda cfg: cfg["lineups"][1].update(dvr={}))

        with mock.patch.object(self.syncer, "_sync", return_value={}) as sync:
            self.sync_with_interruption(interrupt)
        self.assertEqual([call.args[1] for call in sync.call_args_list], ["cable"])

    def test_sync_now_reads_config_after_acquiring_lock(self):
        self.stop_background_sync()
        lock = self.syncer.lock

        def acquire():
            self.store.update(lambda cfg: cfg["lineups"].clear())
            return lock.__enter__()

        with mock.patch.object(self.syncer, "lock") as gate:
            gate.__enter__.side_effect = acquire
            gate.__exit__.side_effect = lock.__exit__
            with self.assertRaisesRegex(dvr.DvrError, "unknown lineup cable"):
                self.syncer.sync_now("cable")
        self.assertEqual(self.fake.calls(), [])

    def test_numbers_follow_the_dvr_numbering(self):
        text = ('#EXTM3U\n#EXTINF:-1 channel-id="coax-1" channel-number="101" tvg-chno="101",A\nhttp://x/1\n'
                '#EXTINF:-1 channel-id="coax-2" channel-number="102" tvg-chno="102",B\nhttp://x/2\n')
        self.assertEqual(dvr._numbers(text, None), {"coax-1": "101", "coax-2": "102"})
        self.assertEqual(dvr._numbers(text, 4000), {"coax-1": "4000", "coax-2": "4001"})
        freed = {}
        self.assertFalse(dvr._renumbered({"coax-1": "4000", "coax-2": "4001"}, {"coax-1": "4000"}, freed))
        self.assertEqual(freed, {"4001": "coax-2"})
        self.assertTrue(dvr._renumbered({"coax-1": "4000"}, {"coax-1": "4000", "coax-3": "4001"}, freed))
        self.assertEqual(freed, {})
        # _numbers must NOT learn to read tvg-chno: a line with only tvg-chno (no channel-number) yields empty number
        text_tvg_only = '#EXTM3U\n#EXTINF:-1 channel-id="coax-9" tvg-chno="777",C\nhttp://x/9\n'
        self.assertEqual(dvr._numbers(text_tvg_only, None), {"coax-9": ""})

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

    def test_shared_rebuild_checks_each_lineup_before_downloading(self):
        self.stop_background_sync()
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [1]}))
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})
        before = self.syncer.baseline["sports"]
        self.store.update(lambda cfg: cfg["channels"][0]["guide"].update(mode="xmltv", xmltv_id="new.us"))
        self.fake.requests.clear()
        refresh = mock.Mock(side_effect=[
            {"lineups": {"cable": {"ok": True}, "sports": {"ok": False, "error": "write failed"}}},
            {"lineups": {}},
            {"lineups": {"sports": {"ok": True}}},
        ])
        self.syncer.xmltv_refresh = refresh
        self.syncer.sync_all()
        self.assertEqual(refresh.call_count, 1)
        self.assertTrue(self.syncer.last_result("cable")["ok"])
        self.assertIn("write failed", self.syncer.last_result("sports")["error"])
        self.assertIs(self.syncer.baseline["sports"], before)
        download = ("PUT", "/dvr/lineups/X-coaxsports")
        self.assertNotIn(download, self.fake.calls())
        self.syncer.sync_all()
        self.assertEqual(refresh.call_count, 2)
        self.assertIs(self.syncer.baseline["sports"], before)
        self.assertNotIn(download, self.fake.calls())
        self.syncer.sync_all()
        self.assertEqual(refresh.call_count, 3)
        self.assertIn(download, self.fake.calls())
        self.assertTrue(self.syncer.last_result("sports")["ok"])
        self.assertIsNot(self.syncer.baseline["sports"], before)

    def test_shared_rebuild_exception_keeps_both_baselines(self):
        self.stop_background_sync()
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [1]}))
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})
        before = self.syncer.baseline.copy()
        self.store.update(lambda cfg: cfg["channels"][0]["guide"].update(mode="xmltv", xmltv_id="new.us"))
        self.syncer.xmltv_refresh = mock.Mock(side_effect=OSError("disk full"))
        self.syncer.sync_all()
        self.assertEqual(self.syncer.xmltv_refresh.call_count, 1)
        for key in ("cable", "sports"):
            self.assertFalse(self.syncer.last_result(key)["ok"])
            self.assertIs(self.syncer.baseline[key], before[key])

    def test_shared_events_exception_preserves_both_retries_and_the_safe_reason(self):
        self.stop_background_sync()
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [2]}))
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})
        before = self.syncer.baseline.copy()
        for key in ("cable", "sports"):
            before[key]["games"] = [(5001, 1)]
        self.syncer.events_refresh = mock.Mock(side_effect=OSError(errno.ENOSPC, "private detail", "/private/path"))
        with self.assertLogs("coax.dvr", "WARNING") as logs:
            self.syncer.sync_all()
        self.syncer.events_refresh.assert_called_once()
        self.assertIn("app.channels_dvr.publication_error:", str(logs.output))
        self.assertNotIn("private", str(logs.output))
        for key in ("cable", "sports"):
            result = self.syncer.last_result(key)
            self.assertFalse(result["ok"])
            self.assertIn("XMLTV events refresh failed: " + os.strerror(errno.ENOSPC), result["error"])
            self.assertNotIn("private", result["error"])
            self.assertNotIn("publication_error", result["error"])
            self.assertIs(self.syncer.baseline[key], before[key])

    def test_game_change_can_use_local_rewrite_after_failed_shared_refresh(self):
        self.stop_background_sync()
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [2]}))
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})
        self.syncer.baseline["sports"]["games"] = [(5001, 1)]   # game has ended
        before = self.syncer.baseline["sports"]
        self.store.update(lambda cfg: cfg["channels"][0]["guide"].update(mode="xmltv", xmltv_id="new.us"))
        self.fake.requests.clear()
        failed = {"ok": False, "error": "offline"}
        self.syncer.xmltv_refresh = mock.Mock(side_effect=[
            OSError("offline"), {"lineups": {"cable": failed, "sports": failed}},
        ])
        self.syncer.events_refresh = mock.Mock(side_effect=[
            {"lineups": {"sports": failed}}, {"lineups": {"sports": {"ok": True}}},
        ])
        download = ("PUT", "/dvr/lineups/X-coaxsports")
        self.syncer.sync_all()
        self.assertIs(self.syncer.baseline["sports"], before)
        self.assertNotIn(download, self.fake.calls())
        self.syncer.sync_all()
        self.assertEqual(self.syncer.events_refresh.call_count, 2)
        self.assertFalse(self.syncer.last_result("cable")["ok"])
        self.assertTrue(self.syncer.last_result("sports")["ok"])
        self.assertIn(download, self.fake.calls())
        self.assertIsNot(self.syncer.baseline["sports"], before)

    def test_failed_full_refresh_keeps_earlier_game_publication(self):
        self.stop_background_sync()
        for key, channel in (("middle", 2), ("last", 1)):
            self.store.update(lambda cfg: cfg["lineups"].append(
                {"id": key, "name": key, "guide": "per-channel", "channels": [channel]}))
            self.syncer.add(key, {"guide": "gracenote_xmltv"})
        for key in ("cable", "last"):
            self.syncer.baseline[key]["games"] = [(5001, 1)]
        self.store.update(lambda cfg: cfg["channels"][1]["guide"].update(mode="xmltv", xmltv_id="new.us"))
        self.fake.requests.clear()
        self.syncer.events_refresh = mock.Mock(return_value={
            "lineups": {key: {"ok": True} for key in ("cable", "middle", "last")}})
        self.syncer.xmltv_refresh = mock.Mock(return_value={
            "lineups": {key: {"ok": False} for key in ("middle", "last")}})
        self.syncer.sync_all()
        self.assertEqual(self.syncer.events_refresh.call_count, 1)
        self.assertEqual(self.syncer.xmltv_refresh.call_count, 1)
        self.assertFalse(self.syncer.last_result("middle")["ok"])
        self.assertIn("guide not updated", str(self.syncer.last_result("middle")))
        self.assertTrue(self.syncer.last_result("last")["ok"])
        self.assertIn(("PUT", "/dvr/lineups/X-coaxlast"), self.fake.calls())

    def test_overlapping_sync_reuses_xmltv_only_for_the_same_config(self):
        self.stop_background_sync()
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [2]}))
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})
        sync = self.syncer._sync

        def overlap(cfg, lineup_id, **kwargs):
            result = sync(cfg, lineup_id, **kwargs)
            if lineup_id == "cable":
                # Another sync replaced the second baseline before our pass gets there.
                self.syncer.baseline["sports"] = self.syncer.baseline["sports"].copy()
                if changed:
                    self.store.update(lambda c: c["channels"][1]["guide"].update(xmltv_id="latest.us"))
            return result

        def edit(cfg):
            for channel in cfg["channels"]:
                channel["guide"].update(mode="xmltv", xmltv_id="second.us" if changed else "first.us")

        for changed in (False, True):
            self.xmltv_calls.clear()
            self.store.update(edit)
            first = self.store.get()
            with mock.patch.object(self.syncer, "_sync", overlap):
                self.syncer.sync_all()
            self.assertEqual(len(self.xmltv_calls), 2 if changed else 1)
            self.assertIs(self.xmltv_calls[0], first)
            self.assertIs(self.xmltv_calls[-1], self.store.get())
            self.xmltv_calls.clear()
            self.syncer.sync_all()
            self.assertEqual(self.xmltv_calls, [])

    def test_tuner_limit_update_does_not_repeat_the_shared_guide_download(self):
        self.stop_background_sync()
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [1]}))
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})

        def edit(cfg):
            cfg["lineups"][0]["dvr"]["limit"] = "3"
            cfg["channels"][0]["guide"].update(mode="xmltv", xmltv_id="new.us")

        self.store.update(edit)
        self.syncer.sync_all()
        self.assertEqual(self.store.get()["lineups"][0]["dvr"]["limit"], dvr.TUNERS)
        self.assertTrue(self.syncer.last_result("sports")["ok"])
        self.assertEqual(len(self.xmltv_calls), 1)

    def test_later_rebuild_uses_config_published_by_an_earlier_lineups_sync(self):
        self.stop_background_sync()
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [2]}))
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})
        self.store.update(lambda cfg: cfg["channels"][1]["guide"].update(mode="xmltv", xmltv_id="sports.us"))
        sync = self.syncer._sync

        def overlap(cfg, lineup_id, **kwargs):
            result = sync(cfg, lineup_id, **kwargs)
            if lineup_id == "cable" and not kwargs["force"]:
                self.store.update(lambda c: c["channels"][0]["guide"].update(mode="xmltv", xmltv_id="latest.us"))
                self.syncer.sync_now("cable")
            return result

        with mock.patch.object(self.syncer, "_sync", overlap):
            self.syncer.sync_all()
        self.assertEqual(len(self.xmltv_calls), 2)
        self.assertIs(self.xmltv_calls[-1], self.store.get())

    def test_failed_config_reload_stops_the_pass(self):
        self.stop_background_sync()
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "sports", "name": "Sports", "guide": "per-channel", "channels": [2]}))
        self.syncer.add("sports", {"guide": "gracenote_xmltv"})
        self.fake.requests.clear()
        cfg = self.store.get()
        for completed in ([], ["cable"]):
            reads = [cfg] * (1 + len(completed)) + [OSError("unavailable"), cfg]
            with self.subTest(completed=completed):
                with (mock.patch.object(self.store, "get", side_effect=reads) as read,
                      mock.patch.object(self.syncer, "_sync", return_value={}) as sync,
                      self.assertLogs(dvr.log, "ERROR") as logs):
                    self.syncer.sync_all()
                self.assertEqual(read.call_count, len(completed) + 2)
                self.assertIn("could not reload the config", logs.output[0])
                self.assertEqual([call.args[1] for call in sync.call_args_list], completed)
                self.assertEqual(self.fake.calls(), [])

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

    def test_dvr_admin_read_routes(self):
        status, out = self.call("GET", "/api/dvr/backups")
        self.assertEqual(status, 200, out)
        self.assertEqual(out, {
            "backups": [{"name": "backup-2026-12-11.zip", "time": "2026-12-11T03:00:00Z"},
                        {"name": "backup-2026-12-12.zip", "time": "2026-12-12T03:00:00Z"}],
            "path": self.fake.path,
            "last_backup": self.fake.last_backup,
        })

        status, out = self.call("GET", "/api/dvr/clients")
        self.assertEqual(status, 200, out)
        self.assertEqual([c["id"] for c in out["clients"]], ["cid-live", "cid-old"])
        self.assertEqual(out["total"], 2)

        status, out = self.call("GET", "/api/dvr/clients/global/settings")
        self.assertEqual((status, out), (200, {"downloads.path": "/mnt/channels-dvr"}))
        status, out = self.call("GET", "/api/dvr/clients/cid1/settings")
        self.assertEqual((status, out), (200, {"foo.bar": "baz"}))
        status, out = self.call("GET", "/api/dvr/clients/cid-empty/settings")
        self.assertEqual((status, out), (200, {}))

        status, out = self.call("GET", "/api/dvr/trash")
        self.assertEqual((status, out), (200, self.fake.trash))
        status, out = self.call("GET", "/api/dvr/missing")
        self.assertEqual((status, out), (200, self.fake.missing))
        status, out = self.call("GET", "/api/dvr/frames")
        self.assertEqual((status, out), (200, self.fake.frames))

    def test_dvr_admin_lists_are_empty_when_the_dvr_answers_null(self):
        self.fake.trash = self.fake.missing = self.fake.frames = None
        for path in ("/api/dvr/trash", "/api/dvr/missing", "/api/dvr/frames"):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path), (200, []))

    def test_dvr_admin_client_settings_unknown_client_is_404(self):
        # The DVR answers 200 null for an unknown client; the route surfaces the
        # explicit 404 from app.dvradmin.client_settings, not an empty dict.
        self.fake.requests.clear()
        status, out = self.call("GET", "/api/dvr/clients/nope/settings")
        self.assertEqual(status, 404, out)
        self.assertIn("unknown Channels DVR client nope", out["error"])
        self.assertEqual(self.fake.calls(), [("GET", "/dvr/clients/settings/nope")])

    def test_dvr_admin_client_settings_route_allows_no_slash_traversal(self):
        for path in ("/api/dvr/clients/a/b/settings",
                     "/api/dvr/clients/../settings",
                     "/api/dvr/clients/./settings"):
            self.fake.requests.clear()
            status, out = self.call("GET", path)
            self.assertEqual(status, 404, (path, out))
            self.assertIn("error", out)
            self.assertEqual(self.fake.requests, [], path)

    def test_dvr_admin_read_routes_with_the_dvr_switched_off_are_400_with_no_upstream_calls(self):
        def off(cfg):
            cfg["channels_dvr"]["enabled"] = False
        self.store.update(off)
        self.fake.requests.clear()
        for path in ("/api/dvr/backups", "/api/dvr/clients", "/api/dvr/clients/cid1/settings",
                     "/api/dvr/trash", "/api/dvr/missing", "/api/dvr/frames"):
            status, out = self.call("GET", path)
            self.assertEqual(status, 400, (path, out))
            self.assertIn("switched off", out["error"], path)
        self.assertEqual(self.fake.requests, [])

    def test_dvr_admin_unknown_paths_are_404_json_and_never_proxied(self):
        self.fake.requests.clear()
        for path in ("/api/dvr/proxy/dvr", "/api/dvr/proxy/clients/info",
                     "/api/dvr/backups/nope", "/api/dvr/unknown"):
            status, out = self.call("GET", path)
            self.assertEqual(status, 404, (path, out))
            self.assertIn("error", out, path)
        self.assertEqual(self.fake.requests, [])


if __name__ == "__main__":
    unittest.main()
