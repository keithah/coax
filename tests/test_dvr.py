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
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self, method):
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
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
            return 200, {"padding": self.padding, "path": getattr(self, "path", ""),
                         "last_backup": getattr(self, "last_backup", "")}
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

    def test_client_settings_quotes_the_cid_segment(self):
        self.fake.client_settings["a/b c"] = {"x": "y"}
        self.assertEqual(dvradmin.client_settings(self.cfg(), "a/b c"), {"x": "y"})
        self.assertEqual(self.fake.calls(), [("GET", "/dvr/clients/settings/a%2Fb%20c")])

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
        self.assertEqual(trash_qs["limit"], ["5000"])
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
        req = urllib.request.Request(
            self.fake.url + "/backups/restore/upload", data=payload, method="POST",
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
        "clear-cache":   ("DELETE", "/dvr/cache", False),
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
                result = dvradmin.maintenance(self.cfg(), action)
                self.assertEqual(result, {"ok": True, "action": action, "result": True})
                self.assertEqual(self.fake.calls(), [(method, path)])
                self.assertIsNone(self.fake.requests[-1][2])     # body-less: no body sent

    def test_guide_force_with_confirm_issues_its_call(self):
        result = dvradmin.maintenance(self.cfg(), "guide-force", confirm=True)
        self.assertEqual(result, {"ok": True, "action": "guide-force", "result": True})
        self.assertEqual(self.fake.calls(), [("PUT", "/dvr/guide?force=true")])
        self.assertIsNone(self.fake.requests[-1][2])

    def test_guide_force_without_confirm_is_400_with_zero_calls(self):
        for confirm in (False, None, 0, ""):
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

    def test_bad_keys_are_400_with_zero_calls(self):
        for key in ("", "a/b", "a b", "a\tb", "a\nb", "a\x01b", "a\x7fb", "x" * 201, None, 123, ["a"]):
            with self.subTest(key=key):
                self.assert400NoCalls(lambda key=key: dvradmin.set_client_setting(
                    self.cfg(), "cid1", key, "v"))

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

    def test_copy_settings_non_string_source_value_is_a_per_key_failure(self):
        self.fake.client_settings["src"] = {"a.num": 1, "b.str": "x"}
        result = dvradmin.copy_settings(self.cfg(), "src", "dst")
        self.assertEqual(result["applied"], ["b.str"])
        self.assertEqual([f["key"] for f in result["failures"]], ["a.num"])
        self.assertIn("string", result["failures"][0]["error"])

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
