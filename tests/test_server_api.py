"""HTTP tests for app.server with stub providers, guide and hub modules (no network beyond localhost)."""

import datetime
import fcntl
import http.client
import json
import os as _os

_os.environ.setdefault("COAX_SKIP_URL_CHECK", "1")
import os
import resource
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock

mock = unittest.mock

from app import config as configmod
from app import dvradmin as dvradminmod
from app import hub as hubmod
from app import server as servermod
from app.channels_dvr import DvrError
# Imported before any test puts its stub catalog in sys.modules: schedule takes atomic_write_json from the real one.
from app.guide import schedule
from app.guide import output as real_output
from app.providers import catalog as real_catalog, tuners  # noqa: F401 - loaded before make_stubs hides the package
from app import hdhr  # noqa: F401 - the same
from app.guide.gracenote import explicit_callsign as _real_explicit_callsign

STUB_NAMES = ("app.providers.catalog", "app.providers.scheduler", "app.guide.output", "app.guide.gracenote",
              "app.guide.xmltv", "app.providers", "app.backups")


def make_stubs(data_dir):
    catalog = types.ModuleType("app.providers.catalog")
    catalog.StaleRefresh = type("StaleRefresh", (Exception,), {})
    catalog.publication_lock = threading.RLock()
    catalog.refresh_calls = []

    def path(pid):
        return os.path.join(data_dir, "cache", "catalog-%s.json" % pid)

    def load(pid):
        try:
            with open(path(pid)) as handle:
                return json.load(handle)
        except OSError:
            return None

    def refresh(provider):
        catalog.refresh_calls.append(provider["id"])
        if getattr(catalog, "fail", False):
            raise RuntimeError("provider down")
        data = catalog.next_catalog
        os.makedirs(os.path.dirname(path(provider["id"])), exist_ok=True)
        with open(path(provider["id"]), "w") as handle:
            json.dump(data, handle)
        return data

    def stream_url(provider, line, stream_id):
        return "%s/live/%s/%s/%s.ts" % (provider["server"], line["username"], line["password"], stream_id)

    def find_stream(pid, stream_id):
        data = load(pid) or {}
        return next((st for st in data.get("streams") or [] if str(st.get("stream_id")) == str(stream_id)), None)

    catalog.load, catalog.refresh, catalog.stream_url = load, refresh, stream_url
    catalog.refresh_timestamp = real_catalog.refresh_timestamp
    catalog.cache_path = path
    catalog.find_stream = find_stream

    providers_pkg = types.ModuleType("app.providers")
    providers_pkg.__path__ = []
    providers_pkg.stream_url = stream_url
    providers_pkg.catalog = catalog

    def test_connection(provider):
        return {"ok": provider["lines"][0]["password"] == "secret", "message": "tested"}
    providers_pkg.test_connection = test_connection

    output = types.ModuleType("app.guide.output")
    # Check group edits against the fixture catalog even when running this module on its own.
    output.in_tv_only_group = real_output.in_tv_only_group
    output.listed_channels = real_output.listed_channels
    output.games = real_output.games
    output.remember_tv_groups = real_output.remember_tv_groups
    output.direct_url = real_output.direct_url
    output.m3u = lambda cfg, lineup, *a, **k: "#EXTM3U\n" + "".join(
        "#EXTINF:-1,%s\n%s/stream/%s.ts\n" % (c["name"], cfg["server"]["base_url"], c["uuid"])
        for c in cfg["channels"] if c["id"] in next(l for l in cfg["lineups"] if l["id"] == lineup)["channels"])
    output.off_providers = lambda cfg: {str(p.get("id")) for p in cfg.get("providers") or []
                                         if p.get("enabled", True) is False}
    output.xmltv_path = lambda lineup: os.path.join(data_dir, "cache", "xmltv-%s.xml" % lineup)
    output.find_lineup = lambda cfg, lid: next((l for l in cfg.get("lineups") or [] if l.get("id") == lid), None)

    gracenote = types.ModuleType("app.guide.gracenote")
    gracenote.calls = []

    def search(cdvr, query):
        gracenote.calls.append((cdvr, query))
        return [{"station_id": "10149", "name": query, "call_sign": "CC"}]

    def suggest(name, cdvr_url=None):
        return [{"station_id": "1", "name": name, "confidence": 0.9, "cdvr": cdvr_url}]
    def bulk_suggest(channels, cdvr_url="", countries=None):
        return [{"status": "matched", "reason": "", "best": None, "channel_id": c["id"],
                 "candidates": [{"station_id": "10149", "name": c["name"], "confidence": 0.95}]} for c in channels]
    gracenote.search, gracenote.suggest, gracenote.bulk_suggest = search, suggest, bulk_suggest
    # match.py (behind backups.suggest) also reads gracenote.explicit_callsign: delegate to the real one, or
    # that path AttributeErrors whenever this stub is installed before match is first imported.
    gracenote.explicit_callsign = _real_explicit_callsign

    xmltv = types.ModuleType("app.guide.xmltv")   # no helper: server falls back to the cache file
    scheduler = types.ModuleType("app.providers.scheduler")
    scheduler.last_results = lambda: {}
    return {"app.providers.catalog": catalog, "app.providers": providers_pkg, "app.guide.output": output,
            "app.guide.gracenote": gracenote, "app.guide.xmltv": xmltv, "app.providers.scheduler": scheduler}


class StubSession:
    def __init__(self, chunks, hub):
        self.chunks, self.hub, self.closed = chunks, hub, False
        self.limit, self.hls_viewers = None, {}

    def limit_by(self, viewer, limit_of):
        self.limit = limit_of(*viewer)

    def iter_bytes(self):
        for chunk in self.chunks:
            if self.closed:
                return
            yield chunk
            time.sleep(0.01)

    def close(self):
        self.closed = True
        self.hub.closed.append(self)


class StubHub:
    def __init__(self, get_config):
        self.get_config = get_config
        self.closed, self._limited = [], {}
        self.chunks = [b"G" * 188 * 10] * 5

    at_limit = False

    def relimit(self, limit_of):
        pass

    def refusal(self, provider_id, stream_id):
        return ""

    def claim(self, provider, stream_id, take, but=None):
        take()
        return True

    def tune(self, uuid, ip, ua):
        for channel in self.get_config()["channels"]:
            if channel["uuid"] == uuid and channel["enabled"]:
                return (None, True) if self.at_limit else (StubSession(self.chunks, self), False)
        return None, False

    def view(self, uuid, ip, ua, as_sent=False, who=None):
        return self.tune(uuid, ip, ua)

    def open(self, uuid, ip, ua):
        return self.tune(uuid, ip, ua)[0]

    def channel_hls_direct(self, channel_id):
        return hubmod.Hub.channel_hls_direct(types.SimpleNamespace(_config=self.get_config), channel_id)

    def backup_urls(self, channel_id):
        return ["http://backup/%d" % channel_id]

    def status(self):
        return [{"channel_id": 1, "channel": "One", "provider_id": "p1", "line_id": "l1",
                 "clients": [{"ip": "x"}]}]


CATALOG = {"fetched_at": "2026-01-01T00:00:00Z", "groups": ["US| NEWS", "US| SPORTS"], "streams": [
    {"stream_id": "1", "name": "CNN HD", "group": "US| NEWS", "logo": "", "tvg_id": "cnn.us"},
    {"stream_id": "2", "name": "FOX News", "group": "US| NEWS", "logo": "", "tvg_id": ""},
    {"stream_id": "3", "name": "ESPN", "group": "US| SPORTS", "logo": "", "tvg_id": ""},
]}


class ApiSetupCleanupTests(unittest.TestCase):
    def test_subclass_setup_timeout_restores_real_modules_and_stops_server(self):
        class Interrupted(ApiTestCase):
            def setUp(self):
                super().setUp()
                raise TimeoutError("provider setup timed out")

            def runTest(self):
                self.fail("setup should have failed")

        before = {name: sys.modules.get(name) for name in STUB_NAMES}
        case = Interrupted()
        result = case.run()
        self.assertEqual(len(result.errors), 1)
        self.assertIn("provider setup timed out", result.errors[0][1])
        for name, module in before.items():
            self.assertIs(sys.modules.get(name), module, name)
        self.assertFalse(case.thread.is_alive())
        self.assertEqual(case.httpd.fileno(), -1)
        self.assertFalse(os.path.exists(case.dir))


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        # A subclass can time out in setUp after installing the stubs. tearDown never runs then.
        self.dir = tempfile.mkdtemp()
        self.addCleanup(self._remove_api_dir)
        self.saved_modules = {n: sys.modules.get(n) for n in STUB_NAMES}
        self.stubs = make_stubs(self.dir)
        self.addCleanup(self._restore_api_modules)
        sys.modules.update(self.stubs)
        self.stubs["app.providers.catalog"].next_catalog = CATALOG
        self.store = configmod.ConfigStore(os.path.join(self.dir, "config.json"))
        self.store.load()
        self.hub = StubHub(self.store.get)
        self.app = servermod.App(self.store, self.hub, servermod.RingLogHandler(50))
        self.app.recorders.store.root = os.path.join(self.dir, "recordings")   # not there, and never the machine's own
        self.httpd = servermod.make_server(self.app, "127.0.0.1", 0)
        self.addCleanup(self.httpd.server_close)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.httpd.shutdown)

    def _restore_api_modules(self):
        for name, module in self.saved_modules.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def _remove_api_dir(self):
        # A change is audited after its answer is sent, and daemon handler threads are not joined: a handler can
        # still be writing its audit line here, so retry until it is done.
        for attempt in range(50):
            try:
                shutil.rmtree(self.dir)
                break
            except OSError:
                if attempt == 49:
                    raise
                time.sleep(0.05)

    def request(self, method, path, body=None, headers=None, timeout=10):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers=dict({"Content-Type": "application/json"}, **(headers or {})))
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        ctype = response.getheader("Content-Type", "")
        payload = json.loads(raw) if ctype.startswith("application/json") else raw
        return response.status, payload, response

    def automatch(self, ids):
        """Auto-match through the background job endpoints (the synchronous route was removed in the Dec 2026
        review: it bypassed the job's single-flight guard). Returns (status, result) like request()."""
        status, job, _ = self.request("POST", "/api/automatch/start", {"ids": ids})
        if status != 200:
            return status, job
        for _ in range(200):
            status, job, _ = self.request("GET", "/api/automatch/job?result=1")
            if job["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual(job["state"], "done", job)
        return 200, job["result"]

    def add_provider(self, **extra):
        body = {"name": "Provider A", "type": "xtream", "server": "http://host:80/",
                "lines": [{"username": "u", "password": "secret", "max_streams": 2}]}
        body.update(extra)
        status, data, _ = self.request("POST", "/api/providers", body)
        self.assertEqual(status, 200, data)
        return data

    def refreshed_provider(self):
        provider = self.add_provider()
        status, result, _ = self.request("POST", "/api/providers/%s/refresh?wait=1" % provider["id"])
        self.assertEqual(status, 200, result)
        self.assertTrue(result["ok"], result)
        status, _, _ = self.request("PUT", "/api/providers/p1/groups", {"groups": ["US| NEWS"]})
        self.assertEqual(status, 200)
        return provider


class EventGroupRoutes(ApiTestCase):
    TAG = {"US| NEWS": {"kind": "slots", "zone": "America/Chicago"}}

    def setUp(self):
        super().setUp()
        self.refreshed_provider()

        def mutate(cfg):
            for sid in ("1", "2"):
                ch = configmod.new_channel(cfg, {"name": "Ch %s" % sid, "streams": [
                    {"provider": "p1", "stream_id": sid}],
                    "guide": {"mode": "gracenote", "station_id": "10%s" % sid, "xmltv_id": ""}})
                ch["number"] = sid
                cfg["channels"].append(ch)
        self.store.update(mutate)

    def guides(self):
        return [(c["guide"]["mode"], c["guide"].get("station_id")) for c in self.store.get()["channels"]]

    def put_groups(self, groups=("US| NEWS",), tags=None, query="", tv_only=None, tv_changes=None):
        body = {"groups": list(groups)}
        if tags is not None:
            body["event_groups"] = tags
        if tv_only is not None:
            body["tv_only_groups"] = tv_only
        if tv_changes is not None:
            body["tv_only_changes"] = tv_changes
        return self.request("PUT", "/api/providers/p1/groups" + query, body)

    def test_get_groups_reports_event_tag(self):
        self.put_groups(tags=self.TAG)
        status, groups, _ = self.request("GET", "/api/providers/p1/groups")
        self.assertEqual(status, 200)
        by_name = {g["name"]: g["event"] for g in groups["groups"]}
        self.assertEqual(by_name, {"US| NEWS": {"kind": "slots", "zone": "America/Chicago"}, "US| SPORTS": None})

    def test_get_groups_lists_tag_on_group_gone_from_catalog(self):
        tag = {"kind": "slots", "zone": "America/Chicago"}
        self.put_groups(tags={"US| NEWS": tag, "US| GONE": tag})
        status, groups, _ = self.request("GET", "/api/providers/p1/groups")
        self.assertEqual(status, 200)
        gone = [g for g in groups["groups"] if g["name"] == "US| GONE"]
        self.assertEqual(gone, [{"name": "US| GONE", "count": 0, "selected": False, "event": tag,
                                 "tv_only": False}])

    def test_save_stores_event_groups(self):
        status, out, _ = self.put_groups(tags={"US| NEWS": {"kind": "teams", "league": "nfl"}, "": {}})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.store.get()["providers"][0]["event_groups"],
                         {"US| NEWS": {"kind": "teams", "league": "nfl"}})

    def test_tv_only_groups_save_and_show_in_get(self):
        status, out, _ = self.put_groups(tv_only=["US| SPORTS", "US| SPORTS", ""])
        self.assertEqual(status, 200, out)
        self.assertEqual(self.store.get()["providers"][0]["tv_only_groups"], ["US| SPORTS"])
        by_name = {g["name"]: g["tv_only"] for g in self.request("GET", "/api/providers/p1/groups")[1]["groups"]}
        self.assertEqual(by_name, {"US| NEWS": False, "US| SPORTS": True})
        status, out, _ = self.put_groups(tv_only=["US| NEWS", "US| NEWS"])
        self.assertEqual(status, 200, out)
        self.assertEqual(self.store.get()["providers"][0]["tv_only_groups"], ["US| NEWS"])
        status, out, _ = self.put_groups(tv_only="US| NEWS")
        self.assertEqual(status, 400, out)
        status, out, _ = self.put_groups(tv_only=[1])
        self.assertEqual(status, 400, out)

    def test_tv_only_group_changes_keep_other_dialog_edits(self):
        self.put_groups(tv_only=["US| GONE"])
        # A second dialog marks Sports while the first is editing News and clearing a vanished group.
        self.assertEqual(self.put_groups(tv_changes={"US| SPORTS": True})[0], 200)
        changes = {"US| NEWS": True, "US| GONE": False}
        self.assertEqual(self.put_groups(tv_changes=changes, query="?dry_run=1")[0], 200)
        self.assertCountEqual(self.store.get()["providers"][0]["tv_only_groups"], ["US| GONE", "US| SPORTS"])
        self.assertEqual(self.put_groups(tv_changes=changes)[0], 200)
        self.assertCountEqual(self.store.get()["providers"][0]["tv_only_groups"], ["US| NEWS", "US| SPORTS"])

    def test_omitting_tv_only_group_changes_preserves_flags(self):
        self.put_groups(tv_only=["US| NEWS"])
        self.assertEqual(self.put_groups(groups=())[0], 200)
        self.assertEqual(self.store.get()["providers"][0]["tv_only_groups"], ["US| NEWS"])

    def test_invalid_tv_only_group_changes_are_refused(self):
        self.put_groups(tv_only=["US| NEWS"])
        for changes in (None, [], {" ": True}, {"US| NEWS": 0}, {"US| NEWS": "false"}):
            with self.subTest(changes=changes):
                body = {"groups": [], "tv_only_changes": changes}
                self.assertEqual(self.request("PUT", "/api/providers/p1/groups", body)[0], 400)
        self.assertEqual(self.put_groups(tv_only=[], tv_changes={"US| NEWS": False})[0], 400)
        self.assertEqual(self.store.get()["providers"][0]["tv_only_groups"], ["US| NEWS"])

    def test_groups_carry_a_suggestion_only_while_untagged(self):
        cat = {"fetched_at": "2026-01-01T00:00:00Z", "groups": ["Raccoon Pass", "US| NEWS"], "streams": [
            {"stream_id": str(10 + i), "name": "Raccoon Pass %02d: %s" % (i, "NO EVENT" if i > 2 else
             "Otters vs. Badgers @ 9 Dec 08:15 PM ET"), "group": "Raccoon Pass"} for i in range(1, 7)] + CATALOG["streams"][:2]}
        self.stubs["app.providers.catalog"].next_catalog = cat
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        events = servermod.lazy("app.guide.events")
        day = datetime.datetime(2026, 12, 9, 18, 0, tzinfo=datetime.timezone.utc)      # the names say "9 Dec"
        with unittest.mock.patch.object(events, "clock", return_value=day):
            by = {g["name"]: g for g in self.request("GET", "/api/providers/p1/groups")[1]["groups"]}
        self.assertEqual((by["Raccoon Pass"]["suggested"]["kind"], by["Raccoon Pass"]["suggested"]["zone"]),
                         ("slots", "America/New_York"))          # the names say ET
        self.assertNotIn("suggested", by["US| NEWS"])
        self.put_groups(groups=("Raccoon Pass",), tags={"Raccoon Pass": {"kind": "slots", "zone": "America/Chicago"}})
        by = {g["name"]: g for g in self.request("GET", "/api/providers/p1/groups")[1]["groups"]}
        self.assertNotIn("suggested", by["Raccoon Pass"])        # tagged: the user's choice stands

    def test_dry_run_counts_and_saves_nothing(self):
        before = self.store.get()
        status, out, _ = self.put_groups(tags=self.TAG, query="?dry_run=1")
        self.assertEqual((status, out), (200, {"switch_to_xmltv": 2}))
        self.assertEqual(self.store.get(), before)

    def test_tag_on_unselected_group_kept_without_effect(self):
        status, out, _ = self.put_groups(groups=("US| SPORTS",), tags=self.TAG, query="?dry_run=1")
        self.assertEqual((status, out), (200, {"switch_to_xmltv": 0}))
        status, out, _ = self.put_groups(groups=("US| SPORTS",), tags=self.TAG)
        self.assertEqual((status, out["switched_to_xmltv"]), (200, 0))
        self.assertEqual(self.store.get()["providers"][0]["event_groups"], self.TAG)
        self.assertEqual(self.guides(), [("gracenote", "101"), ("gracenote", "102")])

    def test_save_switches_channels_to_xmltv(self):
        status, out, _ = self.put_groups(tags=self.TAG)
        self.assertEqual(status, 200, out)
        self.assertEqual(out["switched_to_xmltv"], 2)
        self.assertEqual(self.guides(), [("xmltv", ""), ("xmltv", "")])

    def test_untag_changes_no_channel(self):
        self.put_groups(tags=self.TAG)
        status, out, _ = self.put_groups(tags={"US| NEWS": None})
        self.assertEqual(status, 200, out)
        self.assertEqual(out["switched_to_xmltv"], 0)
        self.assertEqual(self.guides(), [("xmltv", ""), ("xmltv", "")])

    def test_tags_are_merged_not_replaced(self):
        # Two dialogs: one saved NEWS as slots, the other (opened earlier) changes only SPORTS.
        self.put_groups(tags=self.TAG)
        status, out, _ = self.put_groups(tags={"US| SPORTS": {"kind": "teams", "league": "nfl"}})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.store.get()["providers"][0]["event_groups"],
                         {"US| NEWS": {"kind": "slots", "zone": "America/Chicago"},
                          "US| SPORTS": {"kind": "teams", "league": "nfl"}})
        self.put_groups(tags={"US| NEWS": None})
        self.assertEqual(self.store.get()["providers"][0]["event_groups"],
                         {"US| SPORTS": {"kind": "teams", "league": "nfl"}})

    def test_tagging_without_a_catalog_is_refused(self):
        self.put_groups(tags=self.TAG)
        with unittest.mock.patch.object(self.app.catalogs, "get", return_value=None):
            status, out, _ = self.put_groups(tags={"US| SPORTS": {"kind": "slots"}})
            self.assertEqual(status, 400, out)
            self.assertIn("Refresh the provider first", out["error"])
            status, out, _ = self.put_groups(tags={"US| NEWS": None})   # removing a tag needs no catalog
            self.assertEqual(status, 200, out)
        self.assertEqual(self.store.get()["providers"][0]["event_groups"], {})

    def test_untagged_group_channels_keep_station(self):
        self.put_groups(tags={"US| SPORTS": {"kind": "slots"}})
        self.assertEqual(self.guides(), [("gracenote", "101"), ("gracenote", "102")])

    def test_auto_add_from_event_group_starts_xmltv(self):
        self.put_groups(tags=self.TAG)
        self.app._auto_add("p1", [{"stream_id": "9", "name": "Game", "group": "US| NEWS", "tvg_id": "g.9"},
                                  {"stream_id": "8", "name": "Other", "group": "US| SPORTS", "tvg_id": ""}])
        added = {c["name"]: c["guide"] for c in self.store.get()["channels"]}
        self.assertEqual((added["Game"]["mode"], added["Game"]["station_id"], added["Game"]["xmltv_id"]),
                         ("xmltv", "", "g.9"))
        self.assertEqual(added["Other"]["mode"], "gracenote")


class BasicRoutes(ApiTestCase):
    def test_healthz_and_unknown_routes(self):
        status, body, _ = self.request("GET", "/healthz")
        self.assertEqual((status, body), (200, b"ok"))
        status, body, _ = self.request("GET", "/api/nope")
        self.assertEqual(status, 404)
        self.assertIn("error", body)
        status, body, _ = self.request("DELETE", "/api/config")
        self.assertEqual(status, 405)

    def test_unexpected_error_answers_without_its_text(self):
        leak = "http://host/live/someuser/somepass/1.ts"

        def boom(handler):
            raise RuntimeError("failed to open " + leak)
        with unittest.mock.patch.object(servermod.Handler, "h_version", boom), \
                self.assertLogs("coax.server", "ERROR") as logged:
            status, body, _ = self.request("GET", "/api/version")
        self.assertEqual((status, body), (500, {"error": "internal error"}))
        self.assertIn("failed to open", "\n".join(logged.output))

    def test_version_is_the_stamped_one(self):
        import app
        status, body, _ = self.request("GET", "/api/version")
        self.assertEqual((status, body), (200, {"version": app.VERSION}))

    def test_static_files(self):
        web = servermod.WEB_DIR
        created = []
        index = os.path.join(web, "index.html")
        if not os.path.exists(index):
            os.makedirs(web, exist_ok=True)
            with open(index, "w") as handle:
                handle.write("<html></html>")
            created.append(index)
        try:
            status, body, response = self.request("GET", "/")
            self.assertEqual(status, 200)
            self.assertEqual(response.getheader("Content-Type"), "text/html; charset=utf-8")
            self.assertEqual(response.getheader("Cache-Control"), "no-cache")
            etag = response.getheader("ETag")
            status, _, _ = self.request("GET", "/index.html", headers={"If-None-Match": etag})
            self.assertEqual(status, 304)
            status, _, _ = self.request("GET", "/../../etc/passwd")
            self.assertEqual(status, 404)
            status, _, _ = self.request("GET", "/%2e%2e/config.py")
            self.assertEqual(status, 404)
        finally:
            for path in created:
                os.unlink(path)

    def test_bad_json_is_400(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("PUT", "/api/config", body=b"{bad", headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 400)
        self.assertIn("not valid JSON", json.loads(response.read())["error"])
        conn.close()


class ConfigRoutes(ApiTestCase):
    def test_get_put_masks_and_validates(self):
        self.add_provider()
        status, cfg, _ = self.request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(cfg["providers"][0]["lines"][0]["password"], "********")
        status, cfg, _ = self.request("PUT", "/api/config", {"server": {"base_url": "http://10.0.0.2:7780"},
                                                            "transcode": "720p30"})
        self.assertEqual(status, 200, cfg)
        self.assertEqual(cfg["server"]["port"], 7780)
        self.assertEqual(cfg["server"]["base_url"], "http://10.0.0.2:7780")
        self.assertEqual(self.store.get()["providers"][0]["lines"][0]["password"], "secret")
        status, err, _ = self.request("PUT", "/api/config", {"transcode": "8k"})
        self.assertEqual(status, 400)
        self.assertIn("transcode", err["error"])
        status, err, _ = self.request("PUT", "/api/config", {"server": {"port": "x"}})
        self.assertEqual(status, 400)

    def test_the_old_kodi_switch_is_ignored(self):
        # A page open since before the setting went still sends it, with any value: never an error, never saved.
        for value in ({"enabled": False}, {"enabled": "off"}, "x"):
            status, cfg, _ = self.request("PUT", "/api/config", {"kodi": value, "transcode": "720p30"})
            self.assertEqual((status, "kodi" in cfg, cfg["transcode"]), (200, False, "720p30"), value)
        self.assertNotIn("kodi", self.store.get())

    def _seed(self):
        from app import egress as egressmod

        def put(cfg):
            cfg["egress"] = egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "a:1080", "strikes": 3,
                                                              "cooldown_until": 9e9}],
                "automatic": {"p1": "a"},
                "scores": {"p1": {"a": {"score": 0.2}}},
            }
        self.store.update(put)

    def _save(self, socks):
        status, cfg, _ = self.request("GET", "/api/config")
        row = dict(cfg["egress"]["endpoints"][0], socks=socks, strikes=0, cooldown_until=0.0)  # as the page loaded it
        status, _, _ = self.request("PUT", "/api/config", {"egress": dict(cfg["egress"], endpoints=[row])})
        self.assertEqual(status, 200)
        return self.store.get()["egress"]

    def test_an_unrelated_save_keeps_the_cooldown_a_round_set(self):
        self._seed()
        egress = self._save("a:1080")
        self.assertEqual(egress["endpoints"][0]["strikes"], 3)
        self.assertEqual(egress["endpoints"][0]["cooldown_until"], 9e9)
        self.assertEqual(egress["scores"]["p1"]["a"]["score"], 0.2)

    def test_a_new_socks_address_drops_the_old_listeners_evidence(self):
        self._seed()
        egress = self._save("b:1080")
        self.assertEqual(egress["endpoints"][0]["strikes"], 0)
        self.assertNotIn("a", egress["scores"].get("p1", {}))
        self.assertNotIn("p1", egress["automatic"])


class EventLeagueRoutes(ApiTestCase):
    def test_event_leagues_lists_tsdb_with_key(self):
        status, leagues, _ = self.request("GET", "/api/event-leagues")
        self.assertEqual(status, 200)
        self.assertIn({"id": "soccer/eng.1", "name": "Premier League", "source": "espn"}, leagues)
        self.assertFalse([x for x in leagues if x["source"] != "espn"])
        self.store.update(lambda cfg: cfg.update(thesportsdb_key="k3y-Secret-77"))
        seen = []

        def fake(key, get_json=None):
            seen.append(key)
            return {"4331": "German Bundesliga", "4328": "English Premier League"}
        with unittest.mock.patch.object(schedule, "sportsdb_leagues", fake):
            status, leagues, _ = self.request("GET", "/api/event-leagues")
        self.assertEqual(seen, ["k3y-Secret-77"])
        self.assertEqual([x for x in leagues if x["source"] == "thesportsdb"], [
            {"id": "tsdb:4328", "name": "English Premier League", "source": "thesportsdb"},
            {"id": "tsdb:4331", "name": "German Bundesliga", "source": "thesportsdb"}])
        self.assertNotIn("k3y-Secret-77", json.dumps(leagues))

    def test_key_is_masked_and_kept_on_save(self):
        self.request("PUT", "/api/config", {"thesportsdb_key": "k3y-Secret-77"})
        self.assertEqual(self.store.get()["thesportsdb_key"], "k3y-Secret-77")
        status, cfg, _ = self.request("GET", "/api/config")
        self.assertEqual(cfg["thesportsdb_key"], "********")
        self.request("PUT", "/api/config", {"thesportsdb_key": "********", "transcode": "720p30"})
        self.assertEqual(self.store.get()["thesportsdb_key"], "k3y-Secret-77")


class ProviderRoutes(ApiTestCase):
    def test_crud_and_masking(self):
        provider = self.add_provider()
        self.assertEqual(provider["id"], "p1")
        self.assertEqual(provider["server"], "http://host:80")
        self.assertEqual(provider["lines"][0]["id"], "l1")
        self.assertEqual(provider["lines"][0]["password"], "********")
        provider["name"] = "Renamed"
        provider["lines"].append({"username": "u2", "password": "pw2", "max_streams": 1})
        status, updated, _ = self.request("PUT", "/api/providers/p1", provider)
        self.assertEqual(status, 200, updated)
        stored = self.store.get()["providers"][0]
        self.assertEqual([l["password"] for l in stored["lines"]], ["secret", "pw2"])
        self.assertEqual(stored["lines"][1]["id"], "l2")
        status, listing, _ = self.request("GET", "/api/providers")
        self.assertEqual(listing["providers"][0]["name"], "Renamed")
        status, err, _ = self.request("POST", "/api/providers", {"name": "", "type": "xtream"})
        self.assertEqual(status, 400)
        status, err, _ = self.request("POST", "/api/providers", {"name": "M", "type": "m3u", "m3u_url": "ftp://x"})
        self.assertEqual(status, 400)
        self.assertIn("http", err["error"])
        status, m3u, _ = self.request("POST", "/api/providers", {"name": "M", "type": "m3u",
                                                               "m3u_url": "http://x/p.m3u"})
        self.assertEqual(status, 200, m3u)
        self.assertEqual(m3u["lines"][0]["max_streams"], 0)
        status, _, _ = self.request("DELETE", "/api/providers/p2")
        self.assertEqual(status, 200)
        status, _, _ = self.request("GET", "/api/providers/p2")
        self.assertEqual(status, 404)

    def test_test_connection(self):
        self.add_provider()
        status, result, _ = self.request("POST", "/api/providers/p1/test")
        self.assertEqual((status, result["ok"]), (200, True))
        status, result, _ = self.request("POST", "/api/providers/test", {
            "id": "p1", "name": "Provider A", "type": "xtream", "server": "http://host",
            "lines": [{"id": "l1", "username": "u", "password": "********"}]})
        self.assertTrue(result["ok"], result)

    def test_a_second_test_while_one_runs_is_refused_and_released(self):
        # One Test at a time per provider (RevEngine review): parked handler threads on the same slow
        # download must not multiply; the slot frees afterwards, exception included.
        self.add_provider()
        entered, release = threading.Event(), threading.Event()

        def slow(provider):
            entered.set()
            release.wait(10)
            return {"ok": True, "message": "connected"}
        with unittest.mock.patch.object(servermod, "test_provider", slow):
            out = []
            t = threading.Thread(target=lambda: out.append(self.request("POST", "/api/providers/p1/test")), daemon=True)
            t.start()
            self.assertTrue(entered.wait(10))
            status, result, _ = self.request("POST", "/api/providers/p1/test")
            self.assertEqual((status, result["ok"]), (200, False))
            self.assertIn("already running", result["message"])
            release.set()
            t.join(10)
            self.assertEqual(out[0][1]["ok"], True)
        status, result, _ = self.request("POST", "/api/providers/p1/test")   # released: runs again
        self.assertEqual((status, result["ok"]), (200, True))

    def test_refresh_status_orders_results_within_a_second(self):
        self.refreshed_provider()
        manual = self.app.refresh_status()["p1"]["at"]
        self.assertRegex(manual, r"\.\d{6}\+00:00$")
        when = datetime.datetime.fromisoformat(manual)
        for delta in (-1, 1):
            at = (when + datetime.timedelta(microseconds=delta)).isoformat(timespec="microseconds")
            self.stubs["app.providers.scheduler"].last_results = lambda: {"p1": {"at": at}}
            self.assertEqual(self.app.refresh_status()["p1"]["at"], at if delta > 0 else manual)

    def test_refresh_groups_and_catalog(self):
        self.refreshed_provider()
        status, groups, _ = self.request("GET", "/api/providers/p1/groups")
        self.assertEqual(status, 200)
        self.assertEqual(groups["groups"], [{"name": "US| NEWS", "count": 2, "selected": True,
                                             "event": None, "tv_only": False},
                                            {"name": "US| SPORTS", "count": 1, "selected": False,
                                             "event": None, "tv_only": False}])
        status, page, _ = self.request("GET", "/api/catalog/streams")
        self.assertEqual(page["total"], 2)
        status, page, _ = self.request("GET", "/api/catalog/streams?q=cnn&provider=p1")
        self.assertEqual([i["stream_id"] for i in page["items"]], ["1"])
        status, page, _ = self.request("GET", "/api/catalog/streams?all_groups=1&group=US%7C%20SPORTS")
        self.assertEqual([i["name"] for i in page["items"]], ["ESPN"])
        status, page, _ = self.request("GET", "/api/catalog/streams?limit=1&offset=1")
        self.assertEqual((page["total"], len(page["items"])), (2, 1))
        status, err, _ = self.request("GET", "/api/catalog/streams?limit=abc")
        self.assertEqual(status, 400)

    def test_fc_state_reaches_catalog_rows_and_channel_streams(self):
        self.add_provider()
        self.stubs["app.providers.catalog"].next_catalog = {"groups": ["US| NEWS"], "streams": [
            {"stream_id": "1", "name": "A&E", "group": "US| NEWS", "fc_state": "pending review"},
            {"stream_id": "2", "name": "Fine", "group": "US| NEWS", "fc_state": ""}]}
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        self.request("PUT", "/api/providers/p1/groups", {"groups": ["US| NEWS"]})
        status, page, _ = self.request("GET", "/api/catalog/streams")
        self.assertEqual({i["stream_id"]: i["fc_state"] for i in page["items"]}, {"1": "pending review", "2": ""})
        self.request("POST", "/api/channels/bulk-add", {"streams": [{"provider": "p1", "stream_id": "1"}]})
        status, chans, _ = self.request("GET", "/api/channels")
        rows = chans["channels"] if isinstance(chans, dict) else chans
        self.assertEqual(rows[0]["streams"][0]["fc_state"], "pending review")

    def test_the_limits_page_reads_and_saves_the_sources(self):
        self.add_provider()
        self.stubs["app.providers.catalog"].next_catalog = {"groups": ["Fubo TV", "ESPN", "Plex"], "streams": [
            {"stream_id": "1", "name": "CNN", "group": "Fubo TV"}, {"stream_id": "2", "name": "ESPN", "group": "ESPN"},
            {"stream_id": "3", "name": "Cat Courtroom", "group": "Plex"}]}
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        self.request("PUT", "/api/providers/p1/groups", {"groups": ["Fubo TV"]})
        self.store.update(lambda cfg: cfg["providers"][0].update(type="fastchannels"))
        url = "/api/providers/p1/sources"
        self.app.hub = mock.Mock(on_source=lambda provider, name: ["Raccoon News"] if name == "fubo" else [])

        def rows(d):
            return {s["key"]: (s["kind"], s["limit"], s["changed"], s["selected"]) for s in d["sources"]}
        status, got, _ = self.request("GET", url)
        self.assertEqual((status, got["order"]), (200, ["sling", "directv", "fubo"]))
        self.assertEqual({s["key"]: s["playing"] for s in got["sources"]}, {"fubo": ["Raccoon News"], "espn": [], "plex": []})
        self.assertEqual(rows(got), {"fubo": ("direct", 2, False, True), "espn": ("tve", 4, False, False),
                                     "plex": ("", 0, False, False)})
        self.request("PUT", url, {"changes": {"fubo": {"limit": 3}}})
        status, got, _ = self.request("PUT", url, {"changes": {"plex": {"kind": "tve"}, "Fubo TV": {"kind": "tve"}},
                                                   "order": ["fubo", "sling", "directv"]})
        self.assertEqual((status, got["order"]), (200, ["fubo", "sling", "directv"]))
        self.assertEqual(rows(got), {"fubo": ("tve", 3, True, True), "espn": ("tve", 4, False, False),
                                     "plex": ("tve", 4, True, False)})
        status, got, _ = self.request("PUT", url, {"changes": {"fubo": None}})
        self.assertEqual(rows(got)["fubo"], ("direct", 2, False, True))
        self.assertEqual(rows(got)["plex"], ("tve", 4, True, False))
        for bad in ({"changes": {"fubo": {"limit": -1}}}, {"changes": {"fubo": {"limit": "2"}}}, {"changes": {"fubo": {"limit": 101}}},
                    {"changes": {"fubo": {"kind": "x"}}}, {"changes": {"fubo": {}}}, {"changes": {"fubo": {"a": 1}}},
                    {"changes": []}, {"order": ["fubo"]}, {"order": [1, 2, 3]}):
            self.assertEqual(self.request("PUT", url, bad)[0], 400, bad)
        self.assertEqual(self.request("GET", url)[1]["order"], ["fubo", "sling", "directv"])

    def test_only_fastchannels_has_sources(self):
        self.add_provider()
        self.assertEqual(self.request("GET", "/api/providers/p1/sources")[0], 400)
        self.assertEqual(self.request("PUT", "/api/providers/p1/sources", {"changes": {"fubo": {"limit": 1}}})[0], 400)

    def test_manual_refresh_clears_invalid_address_count(self):
        self.refreshed_provider()
        catalog = self.stubs["app.providers.catalog"]
        route = "/api/providers/p1/refresh?wait=1"
        with unittest.mock.patch.object(self.app, "on_refresh") as hook:
            hook.return_value = 0
            catalog.next_catalog = dict(CATALOG, skipped_invalid=3)
            self.assertEqual(self.request("POST", route)[1]["skipped_invalid"], 3)
            self.assertEqual(hook.call_args.args[1]["skipped_invalid"], 3)
            catalog.fail = True
            self.assertFalse(self.request("POST", route)[1]["ok"])
            hook.assert_called_once()
            catalog.fail = False
            catalog.next_catalog = CATALOG
            self.assertNotIn("skipped_invalid", self.request("POST", route)[1])

    def test_refresh_failure_and_vanished(self):
        self.refreshed_provider()
        catalog = self.stubs["app.providers.catalog"]
        catalog.next_catalog = {"groups": CATALOG["groups"], "streams": CATALOG["streams"][1:] + [
            {"stream_id": "9", "name": "New", "group": "US| NEWS"}]}
        status, result, _ = self.request("POST", "/api/providers/p1/refresh?wait=1")
        self.assertEqual(result["vanished"], ["1"])
        self.assertEqual(result["added"], 1)
        catalog.fail = True
        status, result, _ = self.request("POST", "/api/providers/p1/refresh?wait=1")
        self.assertFalse(result["ok"])
        self.assertIn("provider down", result["error"])
        status, st, _ = self.request("GET", "/api/status")
        self.assertEqual(st["refresh"]["p1"]["state"], "error")
        # the old catalog still serves
        status, page, _ = self.request("GET", "/api/catalog/streams")
        self.assertEqual(page["total"], 2)

    def test_auto_add(self):
        provider = self.add_provider(auto_add=True)
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        self.request("PUT", "/api/providers/p1/groups", {"groups": ["US| NEWS"]})
        self.stubs["app.providers.catalog"].next_catalog = {"groups": [], "streams": CATALOG["streams"] + [
            {"stream_id": "9", "name": "New", "group": "US| NEWS"}]}
        status, result, _ = self.request("POST", "/api/providers/p1/refresh?wait=1")
        self.assertEqual(result["auto_added"], 1)
        channel = self.store.get()["channels"][0]
        self.assertEqual((channel["name"], channel["enabled"]), ("New", False))

    def test_refresh_asks_the_dvr_sync_to_compare(self):
        calls = []
        self.app.dvr = types.SimpleNamespace(on_change=lambda old, new: calls.append(1))
        provider = self.refreshed_provider()   # first download: nothing to compare yet
        self.request("POST", "/api/providers/%s/refresh?wait=1" % provider["id"])
        self.assertEqual(calls, [1])

    def test_lineup_m3u_uses_provider_numbers_for_provider_sorted_lineups(self):
        self.refreshed_provider()
        self.request("POST", "/api/channels/bulk-add", {"streams": [{"provider": "p1", "stream_id": "1"}]})
        seen = []
        out = sys.modules["app.guide.output"]
        real, out.m3u = out.m3u, lambda cfg, lineup, *a, **k: seen.append([c.get("_pnum") for c in cfg["channels"]]) or ""
        try:
            cfg = self.store.get()
            self.app.lineup_m3u(cfg, cfg["lineups"][0]["id"])
            self.assertEqual(seen, [[None]])
            self.store.update(lambda c: c["lineups"][0].update(sort="provider"))
            cfg = self.store.get()
            self.app.lineup_m3u(cfg, cfg["lineups"][0]["id"])
            self.assertIsNotNone(seen[1][0])
        finally:
            out.m3u = real

    def test_renamed_stream_ids_carry_over_to_channels(self):
        self.refreshed_provider()
        self.request("POST", "/api/channels/bulk-add", {"streams": [{"provider": "p1", "stream_id": "1"}]})
        self.assertEqual(self.app._apply_renamed("p1", {"1": "77", "5": "6"}), 1)
        self.assertEqual(self.store.get()["channels"][0]["streams"], [{"provider": "p1", "stream_id": "77"}])
        self.assertEqual(self.app._apply_renamed("p1", {"5": "6"}), 0)

    def test_delete_provider_in_use(self):
        self.refreshed_provider()
        self.request("POST", "/api/channels/bulk-add", {"streams": [{"provider": "p1", "stream_id": "1"}]})
        status, err, _ = self.request("DELETE", "/api/providers/p1")
        self.assertEqual(status, 409)
        status, result, _ = self.request("DELETE", "/api/providers/p1?force=1")
        self.assertEqual((status, result["channels_detached"]), (200, 1))
        self.assertEqual(self.store.get()["channels"][0]["streams"], [])


class ChannelRoutes(ApiTestCase):
    def test_list_gives_the_number_a_tv_lineup_shows_a_channel_under(self):
        self.refreshed_provider()
        refs = [{"provider": "p1", "stream_id": "1"}, {"provider": "p1", "stream_id": "2"}]
        self.request("POST", "/api/channels/bulk-add", {"streams": refs, "start_number": 101})

        def mutate(c):
            c["lineups"][0].update(number_lineup="USA-CA04487-X", number_lineup_name="Raccoon Cable")
        self.store.update(mutate)
        ch = self.store.get()["channels"][0]
        output = servermod.lazy("app.guide.output")
        with unittest.mock.patch.object(output, "numbered", return_value=[(ch, "38", ch["name"])], create=True):
            views = {v["id"]: v for v in self.request("GET", "/api/channels")[1]["channels"]}
        self.assertEqual((views[ch["id"]]["tv_number"], views[ch["id"]]["tv_lineup"]), ("38", "Raccoon Cable"))
        self.assertTrue(all("tv_number" not in v for i, v in views.items() if i != ch["id"]))

    def test_bulk_add_crud_and_flags(self):
        self.refreshed_provider()
        refs = [{"provider": "p1", "stream_id": "1"}, {"provider": "p1", "stream_id": "2"}]
        status, result, _ = self.request("POST", "/api/channels/bulk-add", {"streams": refs, "start_number": 101})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["created"], [1, 2])
        status, again, _ = self.request("POST", "/api/channels/bulk-add", {"streams": refs[:1]})
        self.assertEqual((again["created"], len(again["skipped"])), ([], 1))
        status, listing, _ = self.request("GET", "/api/channels")
        channels = listing["channels"]
        self.assertEqual([c["number"] for c in channels], ["101", "102"])
        self.assertEqual(channels[0]["guide"]["xmltv_id"], "cnn.us")
        self.assertEqual(channels[0]["lineups"], ["main"])
        self.assertEqual(channels[0]["streams"][0]["name"], "CNN HD")
        self.assertFalse(channels[0]["streams"][0]["missing"])
        # attach a backup that vanished from the catalog: flagged, not deleted
        status, ch, _ = self.request("POST", "/api/channels/1/streams",
                                     {"streams": [{"provider": "p1", "stream_id": "77"}, refs[0]]})
        self.assertEqual(len(ch["streams"]), 2)
        self.assertTrue(ch["streams"][1]["missing"])
        self.assertEqual(ch["missing_streams"], 1)
        # order mode reorders what is there: a stale or unknown ref changes nothing else, flags stay
        self.app.store.update(lambda cfg: cfg["channels"][0]["streams"][0].update(disabled=True))
        status, ch, _ = self.request("POST", "/api/channels/1/streams",
                                     {"mode": "order", "streams": [{"provider": "p1", "stream_id": "77"},
                                                                   {"provider": "p1", "stream_id": "99"}]})
        self.assertEqual(status, 200, ch)
        self.assertEqual([(s["stream_id"], bool(s.get("disabled"))) for s in ch["streams"]], [("77", False), ("1", True)])
        status, ch, _ = self.request("PUT", "/api/channels/1", {"name": "CNN", "enabled": False,
                                                              "guide": {"mode": "gracenote", "station_id": "5"}})
        self.assertEqual((ch["name"], ch["enabled"], ch["guide"]["mode"]), ("CNN", False, "gracenote"))
        self.assertEqual(ch["guide"]["xmltv_id"], "")   # a station replaces the XMLTV id
        status, err, _ = self.request("PUT", "/api/channels/1", {"number": "abc"})
        self.assertEqual(status, 400)
        status, err, _ = self.request("PUT", "/api/channels/1", {"guide": {"mode": "magic"}})
        self.assertEqual(status, 400)
        status, err, _ = self.request("POST", "/api/channels/bulk-add",
                                      {"streams": [{"provider": "zz", "stream_id": "1"}]})
        self.assertEqual(status, 404)
        status, _, _ = self.request("DELETE", "/api/channels/2")
        self.assertEqual(status, 200)
        status, created, _ = self.request("POST", "/api/channels", {"name": "Manual", "streams": refs[1:]})
        self.assertEqual(created["id"], 3)   # id 2 is never reused
        self.assertEqual(self.store.get()["lineups"][0]["channels"], [1, 3])

    def test_reorder_auto_number_bulk_update(self):
        for name in ("A", "B", "C"):
            self.request("POST", "/api/channels", {"name": name})
        status, result, _ = self.request("POST", "/api/channels/reorder", {"ids": [3, 1, 2]})
        self.assertEqual(result["order"], [3, 1, 2])
        self.assertEqual(self.store.get()["lineups"][0]["channels"], [3, 1, 2])
        status, result, _ = self.request("POST", "/api/channels/auto-number", {"start": 500, "step": 10})
        self.assertEqual(result["numbers"], {"3": "500", "1": "510", "2": "520"})
        status, result, _ = self.request("POST", "/api/channels/auto-number", {"start": 1, "step": 1, "ids": [2, 3, 1]})
        self.assertEqual(result["numbers"], {"2": "1", "3": "2", "1": "3"})   # in the order sent
        status, _, _ = self.request("POST", "/api/channels/bulk-update", {"ids": [1, 2], "set": {"enabled": False}})
        self.assertEqual(status, 200)
        self.assertEqual([c["enabled"] for c in self.store.get()["channels"]], [True, False, False])
        status, err, _ = self.request("POST", "/api/channels/bulk-update", {"ids": [1], "set": {"id": 9}})
        self.assertEqual(status, 400)
        status, err, _ = self.request("POST", "/api/channels/reorder", {"ids": [1, 1]})
        self.assertEqual(status, 400)
        status, _, _ = self.request("POST", "/api/channels/bulk-delete", {"ids": [1, 2]})
        self.assertEqual([c["id"] for c in self.store.get()["channels"]], [3])


class GuideAndLineupRoutes(ApiTestCase):
    def test_gracenote_proxy(self):
        status, err, _ = self.request("GET", "/api/gracenote/search?q=cnn")
        self.assertEqual(status, 400)
        self.assertIn("Channels DVR", err["error"])
        self.request("PUT", "/api/config", {"channels_dvr": {"url": "http://dvr:8089/"}})
        status, result, _ = self.request("GET", "/api/gracenote/search?q=cnn")
        self.assertEqual(result["results"][0]["station_id"], "10149")
        self.assertEqual(self.stubs["app.guide.gracenote"].calls[-1], ("http://dvr:8089", "cnn"))
        self.request("POST", "/api/channels", {"name": "CNN"})
        status, result, _ = self.request("GET", "/api/gracenote/suggest?channel=1&countries=USA:10001")
        self.assertEqual(result["result"][0]["cdvr"], "http://dvr:8089")
        status, err, _ = self.request("GET", "/api/gracenote/suggest?channel=1&countries=US")
        self.assertEqual(status, 400)
        status, result, _ = self.request("POST", "/api/gracenote/bulk-suggest", {"ids": [1]})
        self.assertEqual(result["results"]["1"]["candidates"][0]["name"], "CNN")

    def test_slow_station_index_does_not_block_or_partially_save_a_lineup(self):
        gn = self.stubs["app.guide.gracenote"]
        release = threading.Event()
        gn.fetch_numbers = lambda *_: {}
        gn.regions_of = lambda cfg: [("US", "90210")]
        def unavailable(*_):
            release.wait(10)
            raise OSError("offline")
        gn.lineup_index = unittest.mock.Mock(side_effect=unavailable)
        self.request("PUT", "/api/config", {"channels_dvr": {"url": "http://dvr:8089/"}})
        try:
            with unittest.mock.patch.object(servermod, "NUMBER_INDEX_WAIT", 0.05):
                for _ in range(2):
                    status, err, _ = self.request("POST", "/api/lineups", {"name": "Cable", "number_lineup": "USA-X"})
                    self.assertEqual(status, 503)
                    self.assertIn("still building", err["error"])
                worker = next(iter(self.app.number_indexes.values()))
        finally:
            release.set()
        worker.join(2)
        status, result, _ = self.request("POST", "/api/lineups", {"name": "Cable", "number_lineup": "USA-X"})
        self.assertEqual((status, result.get("number_lineup")), (200, "USA-X"))
        gn.lineup_index.assert_called_once()

    def test_lineup_real_numbers_fetched_once_outside_unchanged_edits(self):
        gn = self.stubs["app.guide.gracenote"]
        fetched = []

        def fetch_numbers(cdvr, lid):
            fetched.append(lid)
            if gn.down:
                raise OSError("DVR down")
        gn.fetch_numbers, gn.down = fetch_numbers, False
        indexed = []

        def lineup_index(cdvr, regions):   # the station index the numbers by name need: read with the numbers
            indexed.append(regions)
            raise OSError("never fails the save")
        gn.lineup_index, gn.regions_of = lineup_index, lambda cfg: [("US", "90210")]
        self.request("PUT", "/api/config", {"channels_dvr": {"url": "http://dvr:8089/"}})
        status, err, _ = self.request("POST", "/api/lineups", {"name": "Cable", "number_lineup": "bad id!"})
        self.assertEqual(status, 400, err)
        status, lineup, _ = self.request("POST", "/api/lineups", {"name": "Cable", "number_lineup": "USA-CA04487-X"})
        self.assertEqual((status, lineup["number_lineup"], fetched), (200, "USA-CA04487-X", ["USA-CA04487-X"]))
        gn.down = True   # an unchanged pick is not fetched again: a rename works with the DVR down
        status, lineup, _ = self.request("PUT", "/api/lineups/cable", {"name": "Xfinity", "number_lineup": "USA-CA04487-X"})
        self.assertEqual((status, lineup["name"], len(fetched)), (200, "Xfinity", 1))
        self.assertEqual(indexed, [[("US", "90210")]])
        status, err, _ = self.request("PUT", "/api/lineups/cable", {"number_lineup": "USA-DITV807-X"})
        self.assertEqual(status, 400, err)    # a new pick the DVR cannot answer fails the save
        self.assertIn("could not read the channel numbers", err["error"])
        status, lineup, _ = self.request("PUT", "/api/lineups/cable", {"number_lineup": ""})
        self.assertEqual((status, lineup["number_lineup"]), (200, ""))

    def test_xmltv_ids(self):
        self.add_provider()
        os.makedirs(os.path.join(self.dir, "cache"), exist_ok=True)
        with open(os.path.join(self.dir, "cache", "xmltv-ids-p1.json"), "w") as handle:
            json.dump([{"id": "cnn.us", "name": "CNN"}, {"id": "fox.us", "names": ["FOX"]}], handle)
        status, result, _ = self.request("GET", "/api/xmltv/ids?provider=p1&q=fox")
        self.assertEqual(result["items"], [{"id": "fox.us", "name": "FOX"}])
        status, _, _ = self.request("GET", "/api/xmltv/ids")
        self.assertEqual(status, 400)

    def test_lineups_and_outputs(self):
        self.request("PUT", "/api/config", {"server": {"base_url": "http://coax:7780"}})
        self.request("POST", "/api/channels", {"name": "One"})
        status, lineup, _ = self.request("POST", "/api/lineups", {"name": "Kids TV"})
        self.assertEqual((status, lineup["id"]), (200, "kids-tv"))
        status, lineup, _ = self.request("PUT", "/api/lineups/kids-tv", {"channels": [1]})
        self.assertEqual(lineup["channels"], [1])
        status, err, _ = self.request("PUT", "/api/lineups/kids-tv", {"channels": [99]})
        self.assertEqual(status, 400)
        status, body, response = self.request("GET", "/output/m3u/kids-tv.m3u")
        self.assertEqual(status, 200)
        uuid = self.store.get()["channels"][0]["uuid"]
        self.assertIn(("http://coax:7780/stream/%s.ts" % uuid).encode(), body)
        status, body, _ = self.request("GET", "/output/xmltv/kids-tv.xml")
        self.assertIn(b"<tv", body)
        os.makedirs(os.path.join(self.dir, "cache"), exist_ok=True)
        with open(os.path.join(self.dir, "cache", "xmltv-kids-tv.xml"), "wb") as handle:
            handle.write(b"<tv><channel id='coax-1'/></tv>")
        status, body, _ = self.request("GET", "/output/xmltv/kids-tv.xml")
        self.assertEqual(body, b"<tv><channel id='coax-1'/></tv>")
        status, _, _ = self.request("GET", "/output/m3u/nope.m3u")
        self.assertEqual(status, 404)
        status, _, _ = self.request("DELETE", "/api/lineups/kids-tv")
        self.assertEqual(status, 200)
        status, listing, _ = self.request("GET", "/api/lineups")
        self.assertEqual([l["id"] for l in listing["lineups"]], ["main"])


class OneScreenSetup(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.refreshed_provider()
        self.request("POST", "/api/channels/bulk-add", {"streams": [{"provider": "p1", "stream_id": "1"},
                                                                  {"provider": "p1", "stream_id": "2"}]})

    def test_automatch_without_backups_module(self):
        sys.modules["app.backups"] = None   # import raises ImportError
        status, result = self.automatch([1, 2])
        self.assertEqual(status, 200, result)
        self.assertEqual(result["1"]["guide"][0]["station_id"], "10149")
        self.assertEqual(result["2"]["backups"], [])
        # An unknown channel id fails the job (the synchronous route answered 404; the job reports it as its error)
        status, job, _ = self.request("POST", "/api/automatch/start", {"ids": [99]})
        self.assertEqual(status, 200, job)
        for _ in range(200):
            status, job, _ = self.request("GET", "/api/automatch/job")
            if job["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual((job["state"], job["error"]), ("error", "unknown channel 99"))

    def test_automatch_with_backups_module(self):
        backups = types.ModuleType("app.backups")
        seen = {}

        def suggest(channel, catalogs):
            seen["providers"] = sorted(catalogs)
            return [{"provider": "p1", "stream_id": "3", "name": "ESPN", "score": 0.5, "reason": "test"}]
        backups.suggest = suggest
        sys.modules["app.backups"] = backups
        status, result = self.automatch([1])
        self.assertEqual(result["1"]["backups"][0]["stream_id"], "3")
        self.assertEqual(seen["providers"], ["p1"])

    def _event_one(self):
        """Channel 1 counts as an event channel; channel 2 is ordinary."""
        from unittest import mock
        from app.guide import events
        return mock.patch.object(events, "event_group", lambda cfg, ch: {"kind": "slots"} if ch["id"] == 1 else None)

    def test_automatch_skips_event_channels(self):
        from unittest import mock
        backups = types.ModuleType("app.backups")
        suggested = []
        backups.suggest = lambda channel, catalogs: suggested.append(channel["id"]) or [
            {"provider": "p1", "stream_id": "3", "name": "ESPN", "score": 0.5, "reason": "t"}]
        sys.modules["app.backups"] = backups
        gracenote = sys.modules["app.guide.gracenote"]
        real, sent = gracenote.bulk_suggest, []

        def spy(channels, cdvr_url="", countries=None):
            sent.extend(c["id"] for c in channels)
            return real(channels, cdvr_url=cdvr_url, countries=countries)
        with self._event_one(), mock.patch.object(gracenote, "bulk_suggest", spy):
            status, result = self.automatch([1, 2])
        self.assertEqual(status, 200, result)
        self.assertEqual(sent, [2])
        self.assertEqual(suggested, [2])
        self.assertEqual((result["1"]["guide"], result["1"]["guide_status"], result["1"]["backups"]), ([], "event", []))
        self.assertEqual(result["2"]["guide"][0]["station_id"], "10149")
        self.assertEqual(result["2"]["backups"][0]["stream_id"], "3")

    def test_automatch_job_completes_with_event_channels(self):
        with self._event_one():
            status, job, _ = self.request("POST", "/api/automatch/start", {"ids": [1, 2]})
            for _ in range(100):
                status, job, _ = self.request("GET", "/api/automatch/job?result=1")
                if job["state"] != "running":
                    break
                time.sleep(0.05)
        self.assertEqual((job["state"], job["done"], job["total"]), ("done", 4, 4))
        self.assertEqual(job["result"]["1"]["guide_status"], "event")

    def test_automatch_event_lookup_failure_is_ordinary(self):
        from unittest import mock
        from app.guide import events
        with mock.patch.object(events, "event_group", side_effect=RuntimeError("boom")):
            status, result = self.automatch([1])
        self.assertEqual(status, 200, result)
        self.assertEqual(result["1"]["guide"][0]["station_id"], "10149")

    def test_channel_list_marks_event(self):
        with self._event_one():
            status, listing, _ = self.request("GET", "/api/channels")
        self.assertEqual(status, 200, listing)
        by_id = {c["id"]: c for c in listing["channels"]}
        self.assertIs(by_id[1].get("event"), True)
        self.assertNotIn("event", by_id[2])

    def test_unsaved_suggestions_are_kept_not_applied(self):
        status, d, _ = self.request("GET", "/api/suggestions")
        self.assertEqual((status, d["rev"], d["pending"]), (200, 0, {}))
        before = self.store.snapshot()
        draft = {"1": {"guide": {"cands": [{"station_id": "10149"}], "idx": 0, "checked": True},
                       "backups": [{"provider": "p1", "stream_id": "3", "checked": True}]}}
        status, r, _ = self.request("PUT", "/api/suggestions", {"rev": 0, "job_id": "abc", "pending": draft})
        self.assertEqual((status, r["rev"]), (200, 1), r)
        self.assertEqual(self.store.get(), before)   # held, never applied
        status, err, _ = self.request("PUT", "/api/suggestions", {"rev": 0, "job_id": "abc", "pending": {}})
        self.assertEqual(status, 409)                # a stale page cannot overwrite newer work
        status, err, _ = self.request("PUT", "/api/suggestions", {"rev": 1, "pending": {"x": {}}})
        self.assertEqual(status, 400)
        # survives a restart
        again = servermod.App(self.store, self.hub, servermod.RingLogHandler(5))
        self.assertEqual((again.suggestions["rev"], again.suggestions["job_id"], again.suggestions["pending"]),
                         (1, "abc", draft))

    def test_finished_automatch_survives_a_restart(self):
        sys.modules["app.backups"] = None
        status, job, _ = self.request("POST", "/api/automatch/start", {"ids": [1]})
        for _ in range(100):
            status, job, _ = self.request("GET", "/api/automatch/job")
            if job["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual(job["state"], "done", job)
        again = servermod.App(self.store, self.hub, self.app.log_buffer)
        self.assertEqual((again.automatch_job["id"], again.automatch_job["state"]), (job["id"], "done"))
        self.assertEqual(again.automatch_job["result"]["1"]["guide"][0]["station_id"], "10149")
        self.assertEqual(servermod.Handler._job_view(again.automatch_job)["id"], job["id"])
        # corrupt or foreign files never stop coax from starting
        with open(again.automatch_path, "w") as f:
            f.write('{"state": "done", "id": "x"}')
        with open(again.suggestions_path, "w") as f:
            f.write("{not json")
        third = servermod.App(self.store, self.hub, self.app.log_buffer)
        self.assertEqual((third.automatch_job, third.suggestions), (None, {}))
        # a backup restore drops held suggestions (channel ids can be handed out again)
        third.forget_suggestions()
        self.assertFalse(os.path.exists(third.automatch_path) or os.path.exists(third.suggestions_path))

    def test_apply_ignores_variants_outside_automatch_groups_and_regions(self):
        cat = json.loads(json.dumps(CATALOG))
        cat["groups"].append("UK| NEWS")
        cat["streams"][2].update(name="CNN FHD", group="US| NEWS", feed={"language": "en"})
        for sid, group in (("4", "US| SPORTS"), ("5", "UK| NEWS")):
            cat["streams"].append(dict(cat["streams"][2], stream_id=sid, group=group, feed={"language": "es"}))
        self.stubs["app.providers.catalog"].next_catalog = cat
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        self.assertEqual(self.request("PUT", "/api/providers/p1/groups", {"groups": ["US| NEWS", "UK| NEWS"]})[0], 200)
        status, result = self.automatch([1])
        backup, = result["1"]["backups"]
        self.assertEqual((status, backup["stream_id"], backup["sure"]), (200, "3", True))
        held = {"1": {"backups": [dict(backup, checked=True)]}}
        rev = self.request("PUT", "/api/suggestions", {"rev": 0, "pending": held})[1]["rev"]
        ref = {"provider": "p1", "stream_id": "3"}
        payload = {"rev": rev, "channels": [{"id": 1, "add_streams": [ref]}]}
        self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 200)

    def test_catalog_reviews_share_one_build_and_describe_only_peers(self):
        from app import backups
        from concurrent.futures import ThreadPoolExecutor

        cache = servermod.CatalogCache(self.store.data_dir)
        rows = [{"stream_id": str(i), "name": name} for i, name in
                enumerate(("US| Metro News HD", "News Metro FHD", "Metro News West", "Sports"))]
        started, waiting = threading.Event(), threading.Event()

        def load(pid):
            started.set()
            if not waiting.wait(3):
                raise AssertionError("second reader did not join the catalog load")
            return {"streams": rows}

        class Reader(servermod.Future):
            def result(self):
                waiting.set()
                return super().result(timeout=3)

        with mock.patch.dict(sys.modules, {"app.backups": backups}), \
                mock.patch.object(sys.modules["app.providers.catalog"], "load", side_effect=load) as loader, \
                mock.patch.object(servermod, "Future", Reader), \
                mock.patch.object(backups, "describe", wraps=backups.describe) as describe, \
                ThreadPoolExecutor(2) as pool:
            first = pool.submit(cache.get, "p1")
            self.assertTrue(started.wait(3))
            entry = pool.submit(cache.get, "p1").result(timeout=4)
            self.assertIs(first.result(), entry)
            loader.assert_called_once()
            describe.assert_not_called()
            self.assertEqual(set(entry["review_peers"]), {"0", "1"})
            backups.review_candidate(entry, "p1", "0", lambda peers: peers)
            self.assertEqual(describe.call_args_list, [mock.call(row["name"]) for row in rows[:2]])
            cache.invalidate("p1")
            rows.pop(1)
            self.assertEqual(cache.get("p1")["review_peers"], {})

    def test_catalog_failed_load_wakes_reader_and_retries(self):
        from concurrent.futures import ThreadPoolExecutor

        cache = servermod.CatalogCache(self.store.data_dir)
        waiting = threading.Event()
        recovered = {"stamp": 1}

        class Reader(servermod.Future):
            def result(self):
                waiting.set()
                return super().result(timeout=3)

        def fail_once(pid, stamp):
            if waiting.is_set():
                return recovered
            self.assertTrue(waiting.wait(3))
            raise ValueError("catalog build failed")

        with mock.patch.object(cache, "stamp", return_value=1), \
                mock.patch.object(cache, "_load", side_effect=fail_once) as loader, \
                mock.patch.object(servermod, "Future", Reader), ThreadPoolExecutor(2) as pool:
            readers = [pool.submit(cache.get, "p1") for _ in range(2)]
            for reader in readers:
                with self.assertRaisesRegex(ValueError, "catalog build failed"):
                    reader.result(timeout=4)
            loader.assert_called_once()
            self.assertIs(cache.get("p1"), recovered)
            self.assertIs(cache.get("p1"), recovered)
            self.assertEqual(loader.call_count, 2)

    def test_catalog_invalidated_load_cannot_replace_newer_entry(self):
        from concurrent.futures import ThreadPoolExecutor

        cache = servermod.CatalogCache(self.store.data_dir)
        started, release = threading.Event(), threading.Event()
        old, new = {"stamp": 1}, {"stamp": 1}

        def load(pid, stamp):
            if started.is_set():
                return new
            started.set()
            self.assertTrue(release.wait(3))
            return old

        # Keep the stamp unchanged so a stale write cannot hide behind a cache miss.
        with mock.patch.object(cache, "stamp", return_value=1), \
                mock.patch.object(cache, "_load", side_effect=load) as loader, ThreadPoolExecutor(1) as pool:
            first = pool.submit(cache.get, "p1")
            try:
                self.assertTrue(started.wait(3))
                cache.invalidate("p1")
                self.assertIs(cache.get("p1"), new)
            finally:
                release.set()
            self.assertIs(first.result(timeout=4), old)
            self.assertIs(cache.get("p1"), new)
            self.assertEqual(loader.call_count, 2)

    def test_recheck_fastchannels_uses_current_picks_on_cached_groups(self):
        from app import backups
        provider = {"type": "fastchannels", "groups": []}
        entry = {"by_id": {sid: {"stream_id": sid, "name": "CNN", "group": group, "feed": {"language": lang}}
                           for sid, group, lang in (("1", "CNN TVE", "en"), ("2", "Pluto TV", "es"))}}

        entry["review_peers"] = backups.review_peers(entry["by_id"])

        def review():
            return backups.review_candidate(entry, "fc", "1",
                                            lambda peers: servermod._picked_streams(provider, peers, {"USA"}))

        self.assertNotIn("_variants", review())
        provider["groups"] = ["Pluto TV"]
        self.assertIn("_variants", review())
        provider["groups"] = []
        self.assertNotIn("_variants", review())

    def test_refresh_unchecks_legacy_backup_and_requires_review(self):
        held = {"1": {"backups": [{"provider": "p1", "stream_id": "3", "checked": True, "score": 1}]}}
        self.request("PUT", "/api/suggestions", {"rev": 0, "pending": held})
        cat = json.loads(json.dumps(CATALOG))
        cat["streams"][0].update(feed={"language": "en"}, group="US| SPORTS")
        cat["streams"][2].update(feed={"language": "es"}, name="CNN FHD", group="US| NEWS")
        self.stubs["app.providers.catalog"].next_catalog = cat
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        status, result = self.automatch([1])
        self.assertEqual(result["1"]["backups"][0]["reason"], "Different language")
        latest = self.request("GET", "/api/suggestions")[1]
        b = latest["pending"]["1"]["backups"][0]
        self.assertEqual((latest["rev"], b["checked"], b["reason"]), (2, False, "Different language"))
        payload = {"rev": 1, "channels": [{"id": 1, "add_streams": [{"provider": "p1", "stream_id": "3"}]}]}
        self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 409)
        self.assertEqual(len(self.store.get()["channels"][0]["streams"]), 1)
        b["checked"] = True
        payload["rev"] = self.request("PUT", "/api/suggestions", latest)[1]["rev"]
        self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 200)
        self.assertEqual(len(self.store.get()["channels"][0]["streams"]), 2)

    def test_renamed_conflicting_backup_settles_after_one_review(self):
        ref = {"provider": "p1", "stream_id": "3"}
        held = {"1": {"backups": [dict(ref, checked=True, score=.6, sure=False, reason="Different language")]}}
        self.request("PUT", "/api/suggestions", {"rev": 0, "pending": held})
        cat = json.loads(json.dumps(CATALOG))
        cat["streams"][0].update(feed={"language": "en"})
        cat["streams"][2].update(name="Other Sports", feed={"language": "es"})
        self.stubs["app.providers.catalog"].next_catalog = cat
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        latest = self.request("GET", "/api/suggestions")[1]
        item = latest["pending"]["1"]["backups"][0]
        self.assertEqual((latest["rev"], item["reason"], item["score"], item["sure"], item["checked"]),
                         (2, "", 0, False, False))
        payload = {"rev": 2, "channels": [{"id": 2, "guide": {"mode": "none"}}]}
        for _ in range(2):
            self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 200)
            self.assertEqual(self.request("GET", "/api/suggestions")[1], latest)
        payload["channels"] = [{"id": 1, "add_streams": [ref]}]
        self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 409)
        item["checked"] = True
        payload["rev"] = self.request("PUT", "/api/suggestions", latest)[1]["rev"]
        self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 200)

    def check_unavailable_backup(self, contents, status, message):
        ref = {"provider": "p1", "stream_id": "3"}
        held = {"1": {"backups": [dict(ref, checked=True)]}}
        rev = self.request("PUT", "/api/suggestions", {"rev": 0, "pending": held})[1]["rev"]
        path = self.stubs["app.providers.catalog"].cache_path("p1")
        with open(path, "w") as handle:
            handle.write(contents)
        self.app.catalogs.invalidate("p1")
        payload = {"rev": rev, "channels": [{"id": 1, "add_streams": [ref]}]}
        code, result, _ = self.request("POST", "/api/channels/apply", payload)
        self.assertEqual(code, status)
        self.assertIn("p1/3", result["error"])
        self.assertIn(message, result["error"])
        self.assertIn("uncheck", result["error"].lower())
        self.assertEqual(len(self.store.get()["channels"][0]["streams"]), 1)
        payload["channels"] = [{"id": 2, "guide": {"mode": "none"}}]
        self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 200)
        self.assertEqual(self.request("GET", "/api/suggestions")[1]["pending"], held)
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        payload["channels"] = [{"id": 1, "add_streams": [ref]}]
        self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 200)
        self.assertIn(ref, self.store.get()["channels"][0]["streams"])

    def test_broken_catalog_blocks_only_backups_that_need_it(self):
        self.check_unavailable_backup("{", 503, "Refresh")

    def test_missing_backup_can_be_unchecked_or_restored(self):
        cat = dict(CATALOG, streams=CATALOG["streams"][:2])
        self.check_unavailable_backup(json.dumps(cat), 422, "missing")

    def check_missing_main(self, reason):
        ref = {"provider": "p1", "stream_id": "3"}
        held = {"1": {"backups": [dict(ref, checked=True, reason=reason)]}}
        self.request("PUT", "/api/suggestions", {"rev": 0, "pending": held})
        payload = {"rev": 1, "channels": [{"id": 1, "add_streams": [ref]}]}
        status, result, _ = self.request("POST", "/api/channels/apply", payload)
        self.assertEqual(status, 409)
        self.assertIn("main stream", result["error"])
        latest = self.request("GET", "/api/suggestions")[1]
        item = latest["pending"]["1"]["backups"][0]
        self.assertEqual(item["reason"], reason or "Main stream unavailable")
        self.assertFalse(item["checked"])
        payload["rev"] = latest["rev"]
        self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 409)
        item["checked"] = True
        payload["rev"] = self.request("PUT", "/api/suggestions", latest)[1]["rev"]
        self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 200)
        self.assertIn(ref, self.store.get()["channels"][0]["streams"])

    def test_missing_main_preserves_conflict_until_explicit_approval(self):
        self.stubs["app.providers.catalog"].next_catalog = dict(CATALOG, streams=CATALOG["streams"][1:])
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        self.check_missing_main("Different language")

    def test_disabled_main_allows_explicit_backup_approval(self):
        self.store.update(lambda cfg: cfg["channels"][0]["streams"][0].update(disabled=True))
        self.check_missing_main("")

    def test_affected_channel_write_between_review_and_commit_rejects_save_then_allows_retry(self):
        ref = {"provider": "p1", "stream_id": "3"}
        held = {"1": {"backups": [dict(ref, checked=True)]}}
        self.request("PUT", "/api/suggestions", {"rev": 0, "pending": held})
        payload = {"rev": 1, "channels": [{"id": 1, "add_streams": [ref]}]}
        original = self.app.recheck_backups

        def change_config(*args):
            result = original(*args)
            self.store.update(lambda cfg: cfg["channels"][0].update(name="Updated"))
            return result

        with mock.patch.object(self.app, "recheck_backups", change_config):
            status, error, _ = self.request("POST", "/api/channels/apply", payload)
        self.assertEqual(status, 409)
        self.assertIn("Channels changed", error["error"])
        self.assertEqual(len(self.store.get()["channels"][0]["streams"]), 1)
        self.assertEqual(self.request("POST", "/api/channels/apply", payload)[0], 200)
        self.assertEqual(len(self.store.get()["channels"][0]["streams"]), 2)
        self.assertEqual(self.store.get()["channels"][0]["name"], "Updated")

    def test_refresh_between_review_and_commit_rejects_save_then_clears_resolved_conflict(self):
        ref = {"provider": "p1", "stream_id": "3"}
        held = {"1": {"backups": [dict(ref, checked=True, score=1, sure=True, reason="same name")]}}
        self.request("PUT", "/api/suggestions", {"rev": 0, "pending": held})
        payload = {"rev": 1, "channels": [{"id": 1, "add_streams": [ref]}]}
        checked, resume = threading.Event(), threading.Event()
        original = self.app.recheck_backups
        statuses = []

        def pause(*args, **kwargs):
            result = original(*args, **kwargs)
            if args:
                checked.set()
                resume.wait(5)
            return result

        def save():
            statuses.append(self.request("POST", "/api/channels/apply", payload)[0])

        cat = json.loads(json.dumps(CATALOG))
        cat["streams"][0].update(feed={"language": "en"})
        cat["streams"][2].update(feed={"language": "es"}, name="CNN FHD", group="US| NEWS")
        self.stubs["app.providers.catalog"].next_catalog = cat
        with mock.patch.object(self.app, "recheck_backups", pause):
            worker = threading.Thread(target=save, daemon=True)
            worker.start()
            try:
                self.assertTrue(checked.wait(5))
                self.request("POST", "/api/providers/p1/refresh?wait=1")
                latest = self.request("GET", "/api/suggestions")[1]
                self.assertEqual(latest["rev"], 2)
                self.assertFalse(latest["pending"]["1"]["backups"][0]["checked"])
            finally:
                resume.set()
                worker.join(5)
        self.assertEqual(statuses, [409])
        self.assertEqual(len(self.store.get()["channels"][0]["streams"]), 1)
        cat["streams"][2]["feed"]["language"] = "en"
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        latest = self.request("GET", "/api/suggestions")[1]
        item = latest["pending"]["1"]["backups"][0]
        self.assertEqual((latest["rev"], item["reason"], item["sure"], item["score"], item["checked"]),
                         (3, "same name", True, 1, False))

    def test_apply_is_atomic(self):
        status, result, _ = self.request("POST", "/api/channels/apply", {"channels": [
            {"id": 1, "guide": {"mode": "gracenote", "station_id": "10149"},
             "streams": [{"provider": "p1", "stream_id": "1"}, {"provider": "p1", "stream_id": "3"}]},
            {"id": 2, "guide": {"mode": "none"}}]})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["updated"], [1, 2])
        ch = self.store.get()["channels"][0]
        self.assertEqual((ch["guide"]["station_id"], len(ch["streams"])), ("10149", 2))
        before = self.store.snapshot()
        status, err, _ = self.request("POST", "/api/channels/apply", {"channels": [
            {"id": 1, "guide": {"mode": "xmltv"}}, {"id": 2, "guide": {"mode": "bogus"}}]})
        self.assertEqual(status, 400)
        self.assertEqual(self.store.get(), before)   # nothing saved
        status, err, _ = self.request("POST", "/api/channels/apply", {"channels": [{"id": 1}, {"id": 1}]})
        self.assertEqual(status, 400)


class XmltvSourcesAndLineupGuide(ApiTestCase):
    def test_sources_crud(self):
        status, src, _ = self.request("POST", "/api/xmltv/sources", {"name": "EPG", "url": "http://epg/x.xml.gz"})
        self.assertEqual((status, src["id"], src["refresh_hours"]), (200, "x1", 24))
        status, err, _ = self.request("POST", "/api/xmltv/sources", {"name": "Bad", "url": "nope"})
        self.assertEqual(status, 400)
        status, src, _ = self.request("PUT", "/api/xmltv/sources/x1", {"refresh_hours": 6})
        self.assertEqual(src["refresh_hours"], 6)
        self.request("POST", "/api/channels", {"name": "A", "guide": {"mode": "xmltv", "xmltv_id": "a",
                                                                     "xmltv_provider": "x1"}})
        status, ids, _ = self.request("GET", "/api/xmltv/ids?provider=x1")
        self.assertEqual(status, 200)
        status, listing, _ = self.request("GET", "/api/xmltv/sources")
        self.assertEqual(len(listing["sources"]), 1)
        status, result, _ = self.request("DELETE", "/api/xmltv/sources/x1")
        self.assertEqual(result["channels_cleared"], 1)
        self.assertEqual(self.store.get()["channels"][0]["guide"]["xmltv_provider"], "")

    def test_lineup_guide(self):
        status, lineups, _ = self.request("GET", "/api/lineups")
        self.assertEqual(lineups["lineups"][0]["guide"], "per-channel")
        status, lineup, _ = self.request("POST", "/api/lineups", {"name": "NFL", "guide": "xmltv"})
        self.assertEqual(lineup["guide"], "xmltv")
        status, lineup, _ = self.request("PUT", "/api/lineups/nfl", {"guide": "both"})
        self.assertEqual(lineup["guide"], "both")
        status, err, _ = self.request("PUT", "/api/lineups/nfl", {"guide": "none"})
        self.assertEqual(status, 400)


class ParseRange(unittest.TestCase):
    def test_single_byte_ranges_only(self):
        for text, want in (("bytes=100-", (100, None)), ("bytes=100-199", (100, 199)), ("bytes=-500", (None, 500)),
                           ("bytes=-", None), ("bytes=5-4", None), ("bytes=0-1,3-4", None), ("items=0-1", None),
                           ("", None), (None, None)):
            self.assertEqual(servermod.parse_range(text), want, text)


class StatusAndLog(ApiTestCase):
    def test_stop_viewer_never_falls_back_to_stopping_the_channel(self):
        self.hub.stop_viewer = unittest.mock.Mock()
        self.hub.stop = unittest.mock.Mock()
        body = {"type": "viewer", "channel_id": 1}
        for bad in (None, "", 1, [], "192.168.1.1"):
            self.assertEqual(self.request("POST", "/api/status/stop", dict(body, viewer_id=bad))[0], 400)
        body["viewer_id"] = "a" * 32
        self.assertEqual(self.request("POST", "/api/status/stop", body)[0], 200)
        self.hub.stop_viewer.assert_called_once_with(body["viewer_id"])
        self.hub.stop_viewer.side_effect = LookupError("gone")
        self.assertEqual(self.request("POST", "/api/status/stop", body)[0], 409)
        self.hub.stop.assert_not_called()

    def test_status_looks_up_the_public_app_address_for_a_local_stream(self):
        self.hub.status = lambda: [{"channel_id": 1, "clients": [{"ip": "192.168.1.3", "device_id": "tv"}],
                                    "transcode": {"on": False, "profile": "off"}}]
        play = {"target": ("channel", "1"), "device_id": "tv", "stream": "ts", "client_ip": "8.8.8.8", "height": 720}
        with unittest.mock.patch.object(self.app.playing, "rows", return_value=[play]), \
                unittest.mock.patch.object(servermod.viewers, "describe", return_value={"location": {"city": "Portland"}}) as lookup:
            client, = self.request("GET", "/api/status")[1]["sessions"][0]["clients"]
        lookup.assert_called_once_with("8.8.8.8")
        self.assertEqual((client["ip"], client["viewer_ip"], client["location"]["city"]), ("192.168.1.3", "8.8.8.8", "Portland"))
        self.assertEqual((client["delivery"], client["resolution"]), ("passthrough", "720p"))

    def test_status_names_and_places_each_viewer(self):
        known = {"192.168.1.20": {"host": "appletv.lan", "location": None},
                 "8.8.8.8": {"host": "dns.google", "location": {"city": "Mountain View", "region": "California",
                                                                "country": "US"}}}

        self.hub.status = lambda: [{"channel_id": 1, "channel": "One",
                                    "clients": [{"ip": "192.168.1.20", "connected": 5}, {"ip": "10.9.9.9"}]}]
        with unittest.mock.patch.object(servermod.viewers, "describe", side_effect=lambda ip: dict(known.get(ip, {}))):
            status, st, _ = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        clients = st["sessions"][0]["clients"]
        self.assertEqual((clients[0]["host"], clients[0]["location"]), ("appletv.lan", None))
        self.assertEqual(clients[0]["connected"], 5)
        self.assertNotIn("host", clients[1])                  # not looked up yet: shown bare

    def test_an_engine_is_told_every_channel_its_stream_is_for(self):
        import urllib.request
        for name in ("Ch 1", "Ch 2"):
            self.store.update(lambda cfg: cfg["channels"].append(configmod.new_channel(cfg, {"name": name})))
        ids = [c["id"] for c in self.store.get()["channels"]][:2]
        asked = []

        def viewed(channel_id, instance=None):
            asked.append(instance)
            return found
        self.hub.viewed = viewed
        for found, said, expect in ((ids[::-1], "1", (ids[1], [ids[0]])), ([424242, ids[0]], "0", (ids[0], [])), ([], None, (ids[0], []))):
            with self.subTest(found=found):
                req = urllib.request.Request("http://127.0.0.1:%d/internal/channels/%d" % (self.httpd.server_port, ids[0]),
                                             headers={"X-Coax-Session": said} if said else {})
                with urllib.request.urlopen(req) as r:
                    got = json.load(r)
                uuid = {c["id"]: c["uuid"] for c in self.store.get()["channels"]}
                self.assertEqual((got["uuid"], got["shared"]), (uuid[expect[0]], [uuid[i] for i in expect[1]]))
        self.assertEqual(asked, [1, 0, None])

    def test_status_names_everyone_on_a_shared_stream(self):
        real = self.app.store.get()
        self.app.store.get = lambda: dict(real, channels_dvr={"url": "http://192.168.1.10:8089"}, lineups=[{"id": "main"}])
        self.hub.status = lambda: [{"channel_id": 1, "channel": "One", "clients": [
            {"ip": "192.168.1.10", "channel_id": 1}, {"ip": "192.168.1.30", "channel_id": 1},
            {"ip": "192.168.1.10", "channel_id": 2, "channel": "Two"}, {"ip": "192.168.1.31", "channel_id": 3, "channel": "Three"}]}]
        den, loft = ({"name": n, "ip": "", "device": "", "platform": ""} for n in ("Den", "Loft"))
        with unittest.mock.patch.object(servermod.viewers, "dvr_watchers", return_value={1: [den], 2: [loft]}), \
                unittest.mock.patch.object(servermod.viewers, "describe", return_value={}), \
                unittest.mock.patch.object(servermod.Handler, "_dvr_registry", return_value=({"Den": "Room 1"}, {})):
            rows = self.request("GET", "/api/status")[1]["sessions"][0]["watchers"]
        self.assertEqual(rows[0]["alias"], "Room 1")
        self.assertEqual([(r.get("name") or r["ip"], r.get("channel")) for r in rows],
                         [("Den", None), ("192.168.1.30", None), ("Loft", "Two"), ("192.168.1.31", "Three")])

    def test_status_keeps_an_apps_own_row_on_a_channel_the_dvr_plays_itself(self):
        cfg = {"channels_dvr": {"url": "http://192.168.1.10:8089"}, "lineups": [{"id": "main"}],
               "providers": [{"id": "d1", "type": "dvrhdhr", "server": "http://192.168.1.10:8089"}],
               "channels": [{"id": 1, "enabled": True, "streams": [{"provider": "d1", "stream_id": "107AD491/11.1"}]},
                            {"id": 2, "enabled": True, "streams": [{"provider": "p1", "stream_id": "5"}]}]}
        real = self.app.store.get()
        self.app.store.get = lambda: dict(real, **cfg)
        session = lambda cid, ip: {"channel_id": cid, "channel": "One", "clients": [{"ip": ip}]}
        self.hub.status = lambda: [session(1, "192.168.1.30"), session(2, "192.168.1.31"), session(1, "192.168.1.10")]
        den = {"name": "Den", "ip": "192.168.1.40", "device": "", "platform": ""}
        with unittest.mock.patch.object(servermod.viewers, "dvr_watchers", return_value={1: [den], 2: [den]}), \
                unittest.mock.patch.object(servermod.viewers, "describe", return_value={}), \
                unittest.mock.patch.object(servermod, "line_usage", return_value=[]):
            status, st, _ = self.request("GET", "/api/status")
        self.assertEqual(status, 200, st)
        app, plain, dvr = st["sessions"]
        self.assertEqual((app.get("direct_play"), app.get("watchers")), (True, None))
        self.assertEqual((plain.get("direct_play"), plain["watchers"]), (None, [den]))   # not a tuner: as before
        self.assertEqual((dvr.get("direct_play"), dvr["watchers"]), (None, [den]))       # the DVR is the client

    def test_status_lines_and_log(self):
        self.add_provider()
        status, st, _ = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(st["lines"][0]["used"], 1)
        self.assertEqual(st["lines"][0]["channels"], [{"id": 1, "name": "One"}])
        self.hub.line_status = lambda: [{"provider_id": "p1", "line_id": "l1", "used": 1, "max": 2,
                                         "channels": [{"id": 7, "name": "Seven"}]}]
        status, st, _ = self.request("GET", "/api/status")
        self.assertEqual(st["lines"][0]["channels"], [{"id": 7, "name": "Seven"}])
        self.assertEqual(st["lines"][0]["max"], 2)
        handler = self.app.log_buffer
        logger = servermod.logging.getLogger("coax.test")
        logger.addHandler(handler)
        try:
            for i in range(60):
                logger.warning("line %d", i)
        finally:
            logger.removeHandler(handler)
        status, tail, _ = self.request("GET", "/api/log?limit=5")
        self.assertEqual([l["msg"] for l in tail["lines"]], ["line %d" % i for i in range(55, 60)])
        status, tail2, _ = self.request("GET", "/api/log?since=%d" % tail["last_seq"])
        self.assertEqual(tail2["lines"], [])
        self.assertEqual(len(handler.records), 50)


class InternalAndStream(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.add_provider()
        status, channel, _ = self.request("POST", "/api/channels",
                                          {"name": "One", "streams": [{"provider": "p1", "stream_id": "5"}]})
        self.channel = channel

    def test_internal_routes(self):
        status, body, _ = self.request("GET", "/internal/channels/1/streams/")
        self.assertEqual(body, [{"url": "http://backup/1"}])
        status, body, _ = self.request("GET", "/internal/channels/1/")
        self.assertEqual(body["uuid"], self.channel["uuid"])
        status, _, _ = self.request("GET", "/internal/channels/42")
        self.assertEqual(status, 404)
        self.app.hub = None
        status, body, _ = self.request("GET", "/internal/channels/1/streams")
        self.assertEqual(body, [{"url": "http://host:80/live/u/secret/5.ts"}])

    def test_internal_streams_send_each_route_from_the_same_call_as_its_url(self):
        # A route must travel with its URL from one call: a shared map read afterwards can already hold another
        # request's answer (here: emptied by it), and the engine then gets no route or the wrong one.
        hub = self.app.hub

        class RoutedHub:
            _backup_routes = {}

            def backup_streams(self, channel_id, instance=None):
                RoutedHub._backup_routes = {}          # what a concurrent request for the channel leaves behind
                return [("http://backup/a", "warp:1080"), ("http://backup/b", "")]

            def backup_urls(self, channel_id):
                return [u for u, _ in self.backup_streams(channel_id)]

        self.app.hub = RoutedHub()
        try:
            status, body, _ = self.request("GET", "/internal/channels/1/streams")
        finally:
            self.app.hub = hub
        self.assertEqual(body, [{"url": "http://backup/a", "socks": "warp:1080"},
                                {"url": "http://backup/b", "socks": ""}])

    def test_a_full_source_the_engine_was_tuned_on_is_not_added_back(self):
        hub = mock.Mock(spec=["backup_streams", "passthrough_locked", "home_full"])
        hub.passthrough_locked.return_value = False
        old, self.app.hub = self.app.hub, hub
        try:
            for full, pairs, want in ((True, [("http://b/a", "")], [{"url": "http://b/a", "only": True, "socks": ""}]),
                                      (True, [], [{"only": True}]), (False, [], [])):
                hub.home_full.return_value, hub.backup_streams.return_value = full, pairs
                self.assertEqual(self.request("GET", "/internal/channels/1/streams")[1], want)
        finally:
            self.app.hub = old

    def test_internal_rejects_non_local(self):
        saved = servermod.LOCAL_ADDRESSES
        servermod.LOCAL_ADDRESSES = ()
        try:
            status, body, _ = self.request("GET", "/internal/channels/1")
        finally:
            servermod.LOCAL_ADDRESSES = saved
        self.assertEqual(status, 403)

    def test_stream(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/stream/%s.ts" % self.channel["uuid"])
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "video/mp2t")
        self.assertIsNone(response.getheader("Content-Length"))
        self.assertEqual(response.getheader("Connection"), "close")
        body = response.read()
        self.assertEqual(len(body), 188 * 10 * 5)
        conn.close()
        self._wait(lambda: len(self.hub.closed) == 1)

    def test_home_stream_has_a_unique_stop_id_but_the_dvr_transport_has_none(self):
        for i in range(3):
            if i == 2:
                self.store.update(lambda cfg: cfg["channels_dvr"].update(url="http://192.0.2.12:8089"))
            self.assertEqual(self.request("GET", "/stream/%s.ts" % self.channel["uuid"])[0], 200)
            self._wait(lambda: len(self.hub.closed) == i + 1)
        a, b, dvr = self.hub.closed
        self.assertEqual(a.viewer_user, "home-user")
        self.assertNotEqual(a.viewer_id, b.viewer_id)
        self.assertIsNone(getattr(dvr, "viewer_id", None))

    def test_stream_unknown_and_disabled(self):
        status, _, _ = self.request("GET", "/stream/nope.ts")
        self.assertEqual(status, 503)
        self.request("PUT", "/api/channels/1", {"enabled": False})
        status, _, _ = self.request("GET", "/stream/%s.ts" % self.channel["uuid"])
        self.assertEqual(status, 503)

    def test_stream_limit_plays_the_message_then_ends(self):
        self.hub.at_limit = True
        saved = servermod.STREAM_LIMIT_SECONDS
        servermod.STREAM_LIMIT_SECONDS = 0.5
        try:
            started = time.monotonic()
            status, body, headers = self.request("GET", "/stream/%s.ts" % self.channel["uuid"])
            took = time.monotonic() - started
        finally:
            servermod.STREAM_LIMIT_SECONDS = saved
            self.hub.at_limit = False
        with open(servermod.STREAM_LIMIT_CLIP, "rb") as f:
            clip = f.read()
        self.assertEqual((status, headers.getheader("Content-Type"), body == clip), (200, "video/mp2t", True))
        self.assertGreater(took, 0.35)   # paced, not one burst
        self.assertLess(took, 5)         # at the pace set here, not the default 10 s
        self.assertEqual(len(clip) % 188, 0)

    def test_head_at_the_stream_limit_answers_200(self):
        self.hub.at_limit = True
        try:
            status, body, headers = self.request("HEAD", "/stream/%s.ts" % self.channel["uuid"])
        finally:
            self.hub.at_limit = False
        self.assertEqual((status, headers.getheader("Content-Type"), body), (200, "video/mp2t", b""))

    def test_stream_limit_is_decided_by_the_tune_attempt_itself(self):
        # Every line was taken when the tune tried, and one freed right after: still the stream limit message, not a
        # 503 from a second look at the lines (which used to be a separate walk).
        self.hub.open = lambda uuid, ip, ua: None
        self.hub.full = lambda uuid: False
        self.hub.tune = lambda uuid, ip, ua: (None, True)
        saved = servermod.STREAM_LIMIT_SECONDS
        servermod.STREAM_LIMIT_SECONDS = 0.5
        try:
            status, body, headers = self.request("GET", "/stream/%s.ts" % self.channel["uuid"])
        finally:
            servermod.STREAM_LIMIT_SECONDS = saved
        self.assertEqual((status, headers.getheader("Content-Type")), (200, "video/mp2t"))

    def test_stream_client_disconnect(self):
        self.hub.chunks = [b"G" * 188 * 1000] * 2000   # long enough to outlast the client
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.sendall(("GET /stream/%s.ts HTTP/1.1\r\nHost: x\r\n\r\n" % self.channel["uuid"]).encode())
        self.assertIn(b"200", sock.recv(4096))
        sock.close()
        self._wait(lambda: len(self.hub.closed) == 1)
        status, body, _ = self.request("GET", "/healthz")
        self.assertEqual(body, b"ok")

    def _stalled(self, chunks):
        """A player that has asked for the stream and stopped reading it, with coax's send waiting on it."""
        self.hub.chunks = chunks
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(sock.close)
        sock.sendall(("GET /stream/%s.ts HTTP/1.1\r\nHost: x\r\n\r\n" % self.channel["uuid"]).encode())
        self.first = sock.recv(4096)
        self.assertIn(b"200", self.first)
        time.sleep(0.5)
        self.assertEqual(self.hub.closed, [])
        return sock

    def test_a_player_that_closed_during_a_send_frees_the_line(self):
        # Its close reached coax and nothing after it: the send waits for an answer that never comes (Dec 28, 2026:
        # an antenna tuner was held 60 s after the player had quit).
        self._stalled([b"G" * 188 * 100000] * 20).shutdown(socket.SHUT_WR)
        self._wait(lambda: len(self.hub.closed) == 1, seconds=5)

    def test_a_player_that_stalls_and_reads_on_misses_nothing(self):
        chunks = [bytes([n]) * 188 * 50000 for n in range(4)]
        sock = self._stalled(chunks)
        time.sleep(2.5)     # several looks at a connection that is still open
        self.assertEqual(self.hub.closed, [])
        got = self.first + b"".join(iter(lambda: sock.recv(1 << 20), b""))
        body, sent = got.partition(b"\r\n\r\n")[2], b"".join(chunks)
        self.assertEqual(len(body), len(sent))
        self.assertTrue(body == sent)     # not assertEqual: its message would hold all of both

    def test_a_player_that_never_reads_on_is_let_go(self):
        with unittest.mock.patch.object(servermod, "STREAM_CHUNK_TIMEOUT", 2):
            self._stalled([b"G" * 188 * 100000] * 20)
            self._wait(lambda: len(self.hub.closed) == 1, seconds=6)

    def test_a_player_on_a_high_descriptor_is_not_taken_for_gone(self):
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft < 1200:
            resource.setrlimit(resource.RLIMIT_NOFILE, (1200, hard))
            self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        ours, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        high = socket.socket(fileno=fcntl.fcntl(ours, fcntl.F_DUPFD, 1100))
        ours.close()
        self.addCleanup(high.close)
        handler = types.SimpleNamespace(connection=high)
        self.assertFalse(servermod.Handler._client_gone(handler))
        theirs.shutdown(socket.SHUT_WR)
        self.assertTrue(servermod.Handler._client_gone(handler))

    def test_a_player_that_reads_far_too_slowly_is_let_go(self):
        with unittest.mock.patch.object(servermod, "STREAM_CHUNK_TIMEOUT", 2):
            sock = self._stalled([b"G" * 188 * 200000])
            # A little at a time: some of the chunk goes out every second, but not all of it in the time a chunk has.
            self._wait(lambda: self.hub.closed or not sock.recv(1 << 18), seconds=6)
        self.assertEqual(len(self.hub.closed), 1)

    def _wait(self, condition, seconds=10):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if condition():
                return
            time.sleep(0.05)
        self.fail("condition not met in time")

class DvrAdminWriteRoutes(ApiTestCase):
    """POST /api/dvr/maintenance/<action> and POST /api/dvr/clients/<op> (Tasks 2+3 routes).

    app.dvradmin is mocked function by function (create=True: the Task 3 client-write
    functions may land after these routes). The routes are thin: they forward the body
    fields per op and pass DvrError's status through as ApiError."""

    def patched(self, name, **kwargs):
        return mock.patch.object(dvradminmod, name, create=True, **kwargs)

    def args_after_cfg(self, call):
        args = call.call_args.args
        self.assertIsInstance(args[0], dict)          # the store's cfg, first
        return args[1:]

    # -- maintenance -------------------------------------------------------

    def test_maintenance_forwards_confirm(self):
        with self.patched("maintenance", return_value={"ok": True, "action": "guide-force", "result": True}) as fn:
            status, out, _ = self.request("POST", "/api/dvr/maintenance/guide-force", {"confirm": True})
        self.assertEqual(status, 200, out)
        self.assertEqual(out, {"ok": True, "action": "guide-force", "result": True})
        fn.assert_called_once()
        self.assertEqual(self.args_after_cfg(fn), ("guide-force", True, None))

    def test_maintenance_confirm_must_be_json_true(self):
        # A string "false" (or any other truthy value) is not confirmation: only JSON true is.
        with self.patched("maintenance", return_value={"ok": True, "action": "guide-force", "result": True}) as fn:
            for confirm in ("false", "true", 1, [1]):
                status, _out, _ = self.request("POST", "/api/dvr/maintenance/guide-force",
                                               {"confirm": confirm})
                self.assertEqual(status, 200)
        self.assertEqual([c.args[1:] for c in fn.call_args_list],
                         [("guide-force", False, None)] * 4)

    def test_maintenance_prune_deleted_returns_reconcile_directly(self):
        reconcile = {"requested": ["a", "b"], "pruned": ["b"], "not_pruned": ["a"]}
        with self.patched("maintenance", return_value=reconcile) as fn:
            status, out, _ = self.request("POST", "/api/dvr/maintenance/prune-deleted", {"ids": ["a", "b"]})
        self.assertEqual(status, 200, out)
        self.assertEqual(out, reconcile)              # no ok/action/result wrapper
        self.assertEqual(self.args_after_cfg(fn), ("prune-deleted", False, ["a", "b"]))

    def test_maintenance_delete_guide_is_unreachable(self):
        # DELETE /dvr/guide is excluded (plan Task 2): the route rejects every action
        # outside dvradmin.MAINTENANCE before dispatching, so no dvradmin function runs.
        with self.patched("maintenance") as fn, self.patched("prune_missing") as prune:
            for action in ("delete-guide", "guide-delete"):
                status, out, _ = self.request("POST", "/api/dvr/maintenance/%s" % action, {})
                self.assertEqual(status, 400, (action, out))
            fn.assert_not_called()
            prune.assert_not_called()

    def test_maintenance_unknown_action_400_no_dispatch(self):
        with self.patched("maintenance") as fn, self.patched("prune_missing") as prune:
            status, out, _ = self.request("POST", "/api/dvr/maintenance/frobnicate", {})
            self.assertEqual(status, 400, out)
            fn.assert_not_called()
            prune.assert_not_called()

    def test_maintenance_dvr_error_status_passthrough(self):
        with self.patched("maintenance", side_effect=DvrError("the DVR said no", 502)) as fn:
            status, out, _ = self.request("POST", "/api/dvr/maintenance/scan", {})
            self.assertEqual(fn.call_count, 1)
        self.assertEqual(status, 502, out)
        with self.patched("maintenance", side_effect=DvrError("unknown maintenance action 'scan'", 400)):
            status, out, _ = self.request("POST", "/api/dvr/maintenance/scan", {})
        self.assertEqual(status, 400, out)

    # -- client writes -----------------------------------------------------

    def test_client_rename(self):
        with self.patched("rename_client", return_value={"ok": True}) as fn:
            status, out, _ = self.request("POST", "/api/dvr/clients/rename",
                                          {"cid": "c1", "alias": "Living Room"})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.args_after_cfg(fn), ("c1", "Living Room"))

    def test_client_remove_forwards_confirm(self):
        with self.patched("remove_client", return_value={"ok": True}) as fn:
            status, out, _ = self.request("POST", "/api/dvr/clients/remove",
                                          {"cid": "c1", "confirm": True})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.args_after_cfg(fn), ("c1", True))

    def test_client_remove_confirm_must_be_json_true(self):
        with self.patched("remove_client", return_value={"ok": True}) as fn:
            for confirm in ("false", "true", 1, [1]):
                status, _out, _ = self.request("POST", "/api/dvr/clients/remove",
                                               {"cid": "c1", "confirm": confirm})
                self.assertEqual(status, 200)
        self.assertEqual([c.args[1:] for c in fn.call_args_list],
                         [("c1", False)] * 4)

    def test_client_setting_forwards_value(self):
        with self.patched("set_client_setting", return_value={"ok": True}) as fn:
            status, out, _ = self.request("POST", "/api/dvr/clients/setting",
                                          {"cid": "c1", "key": "foo.bar", "value": "x y"})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.args_after_cfg(fn), ("c1", "foo.bar", "x y"))

    def test_client_setting_null_value_means_delete_downstream(self):
        # Absent != null: an explicit JSON null reaches dvradmin as None (DELETE there).
        with self.patched("set_client_setting", return_value={"ok": True}) as fn:
            status, out, _ = self.request("POST", "/api/dvr/clients/setting",
                                          {"cid": "c1", "key": "foo.bar", "value": None})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.args_after_cfg(fn), ("c1", "foo.bar", None))

    def test_client_setting_empty_value_stays_empty_string(self):
        with self.patched("set_client_setting", return_value={"ok": True}) as fn:
            status, out, _ = self.request("POST", "/api/dvr/clients/setting",
                                          {"cid": "c1", "key": "foo.bar", "value": ""})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.args_after_cfg(fn), ("c1", "foo.bar", ""))

    def test_client_setting_missing_value_or_key_400_no_dispatch(self):
        with self.patched("set_client_setting") as fn:
            status, out, _ = self.request("POST", "/api/dvr/clients/setting",
                                          {"cid": "c1", "key": "foo.bar"})
            self.assertEqual(status, 400, out)
            status, out, _ = self.request("POST", "/api/dvr/clients/setting",
                                          {"cid": "c1", "value": "x"})
            self.assertEqual(status, 400, out)
            fn.assert_not_called()

    def test_client_copy_takes_src_and_dst(self):
        result = {"applied": ["a.b"], "failures": [{"key": "c.d", "error": "boom"}]}
        with self.patched("copy_settings", return_value=result) as fn:
            status, out, _ = self.request("POST", "/api/dvr/clients/copy",
                                          {"src": "global", "dst": "c1"})
        self.assertEqual(status, 200, out)
        self.assertEqual(out, result)
        self.assertEqual(self.args_after_cfg(fn), ("global", "c1"))

    def test_client_reset(self):
        result = {"reset": ["a.b"], "skipped": ["serverside.navigationitems"], "failures": []}
        with self.patched("reset_settings", return_value=result) as fn:
            status, out, _ = self.request("POST", "/api/dvr/clients/reset", {"cid": "c1"})
        self.assertEqual(status, 200, out)
        self.assertEqual(out, result)
        self.assertEqual(self.args_after_cfg(fn), ("c1",))

    def test_client_sidebar(self):
        with self.patched("set_sidebar", return_value={"ok": True}) as fn:
            status, out, _ = self.request("POST", "/api/dvr/clients/sidebar",
                                          {"cid": "c1", "items": ["channels:Home", "channels:Guide"]})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.args_after_cfg(fn), ("c1", ["channels:Home", "channels:Guide"]))

    def test_client_channelcollections(self):
        with self.patched("set_channelcollections", return_value={"ok": True}) as fn:
            status, out, _ = self.request("POST", "/api/dvr/clients/channelcollections",
                                          {"cid": "c1", "slugs": ["movies", "sports"]})
        self.assertEqual(status, 200, out)
        self.assertEqual(self.args_after_cfg(fn), ("c1", ["movies", "sports"]))

    def test_client_op_dvr_error_status_passthrough(self):
        with self.patched("rename_client", side_effect=DvrError("unknown client", 404)):
            status, out, _ = self.request("POST", "/api/dvr/clients/rename",
                                          {"cid": "nope", "alias": "X"})
        self.assertEqual(status, 404, out)
        with self.patched("set_sidebar", side_effect=DvrError("at most 15 items", 400)):
            status, out, _ = self.request("POST", "/api/dvr/clients/sidebar",
                                          {"cid": "c1", "items": ["x"] * 16})
        self.assertEqual(status, 400, out)


class DvrAdminBackupRoutes(ApiTestCase):
    """POST /api/dvr/backups/{create,delete,restore}, the streaming download, and the multipart
    restore-upload (Task 4 routes). app.dvradmin is mocked at its function boundary (and
    requests.get for the download stream); the upload tests post a real multipart body so the
    handler's own gates (Content-Length, cap, confirm field, spool rewinding) are what run."""

    NAME = "backup-2026-12-11.zip"
    BOUNDARY = "----CoaxTestBoundary1234"

    def patched(self, name, **kwargs):
        return mock.patch.object(dvradminmod, name, create=True, **kwargs)

    def args_after_cfg(self, call):
        args = call.call_args.args
        self.assertIsInstance(args[0], dict)          # the store's cfg, first
        return args[1:]

    def raw(self, method, path, body=b"", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        raw_body = response.read()
        conn.close()
        ctype = response.getheader("Content-Type", "")
        payload = json.loads(raw_body) if ctype.startswith("application/json") else raw_body
        return response.status, payload, response

    def multipart(self, fields=(("confirm", "true"),), file_part=("file", "my backup.zip", b"PAYLOAD")):
        boundary = self.BOUNDARY.encode()
        out = b""
        for name, value in fields:
            out += b"--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (
                boundary, name.encode(), value.encode())
        if file_part:
            name, filename, payload = file_part
            out += (b"--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                    b"Content-Type: application/zip\r\n\r\n" % (
                        boundary, name.encode(), filename.encode())) + payload + b"\r\n"
        out += b"--%s--\r\n" % boundary
        return out

    def upload(self, body, path="/api/dvr/backups/restore/upload", content_type=None):
        return self.raw("POST", path, body, {"Content-Type": content_type or
                                             "multipart/form-data; boundary=%s" % self.BOUNDARY})

    def fake_download(self, chunks, status=200, headers=None):
        resp = mock.Mock()
        resp.status_code = status
        resp.headers = headers if headers is not None else {
            "Content-Type": "application/zip",
            "Content-Length": str(sum(len(c) for c in chunks))}
        resp.iter_content = mock.Mock(return_value=iter(chunks))
        # The client can reach EOF before the server's finally block runs.
        resp.closed_event = threading.Event()
        resp.close.side_effect = resp.closed_event.set
        return resp

    def assert_download_closed(self, resp):
        self.assertTrue(resp.closed_event.wait(2), "upstream response was not closed")
        resp.close.assert_called_once()

    # -- create / delete / restore ------------------------------------------

    def test_stale_dvr_page_cannot_restore_or_upload_to_the_new_server(self):
        self.store.update(lambda cfg: cfg["channels_dvr"].update(url="http://new.test:8089"))
        path = "/api/dvr/backups/restore"
        with self.patched("backup_restore") as restore, self.patched("backup_restore_upload") as upload:
            self.assertEqual(self.request("POST", path + "?dvr=http://old.test:8089",
                                          {"name": self.NAME, "confirm": True})[0], 409)
            self.assertEqual(self.upload(self.multipart(), path + "/upload?dvr=http://old.test:8089")[0], 409)
            restore.assert_not_called()
            upload.assert_not_called()

    def test_backup_create(self):
        with self.patched("backup_create", return_value={"whatever": 1}) as fn:
            status, out, _ = self.request("POST", "/api/dvr/backups/create", {})
        self.assertEqual(status, 200, out)
        self.assertEqual(out, {"ok": True})
        fn.assert_called_once()
        self.assertEqual(self.args_after_cfg(fn), ())

    def test_backup_create_dvr_error_passthrough(self):
        with self.patched("backup_create", side_effect=DvrError("dvr down", 502)):
            status, out, _ = self.request("POST", "/api/dvr/backups/create", {})
        self.assertEqual(status, 502, out)

    def test_backup_delete_forwards_name_and_confirm(self):
        with self.patched("backup_delete", return_value=True) as fn:
            status, out, _ = self.request("POST", "/api/dvr/backups/delete",
                                          {"name": self.NAME, "confirm": True})
        self.assertEqual(status, 200, out)
        self.assertEqual(out, {"ok": True})
        self.assertEqual(self.args_after_cfg(fn), (self.NAME, True))

    def test_backup_delete_without_confirm_forwards_false(self):
        # The confirm gate itself lives in dvradmin (DvrError 400 there); the route forwards
        # only a JSON true as True, so anything else reaches the core as False.
        with self.patched("backup_delete", side_effect=DvrError("needs confirm", 400)) as fn:
            status, out, _ = self.request("POST", "/api/dvr/backups/delete", {"name": self.NAME})
        self.assertEqual(status, 400, out)
        self.assertEqual(self.args_after_cfg(fn), (self.NAME, False))

    def test_backup_restore_returns_still_down_dict_with_200(self):
        result = {"ok": False, "state": "still-down", "path": "/mnt/dvr"}
        with self.patched("backup_restore", return_value=result) as fn:
            status, out, _ = self.request("POST", "/api/dvr/backups/restore",
                                          {"name": self.NAME, "confirm": True})
        self.assertEqual(status, 200, out)            # still-down is an answer, not an error
        self.assertEqual(out, result)
        self.assertEqual(self.args_after_cfg(fn), (self.NAME, True))

    # -- download ------------------------------------------------------------

    def test_download_streams_zip_with_headers(self):
        chunks = [b"PK\x03\x04" + b"a" * 300000, b"tail"]   # first chunk over the 256 KiB write size
        resp = self.fake_download(chunks)
        with self.patched("backup_download_request",
                          return_value=("http://dvr/backups/download?name=x", self.NAME)) as mk, \
                mock.patch("requests.get", return_value=resp) as getfn:
            status, out, response = self.request(
                "GET", "/api/dvr/backups/download?name=%s" % self.NAME)
        self.assertEqual(status, 200)
        self.assertEqual(out, b"".join(chunks))
        getfn.assert_called_once_with("http://dvr/backups/download?name=x",
                                       stream=True, timeout=(10, 120), allow_redirects=False,
                                       headers={"Accept-Encoding": "identity"})
        self.assertEqual(self.args_after_cfg(mk), (self.NAME,))
        disposition = response.getheader("Content-Disposition") or ""
        self.assertIn("attachment", disposition)
        self.assertIn(self.NAME, disposition)
        self.assertEqual(response.getheader("Content-Type"), "application/zip")
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertEqual(response.getheader("Content-Length"), str(len(b"".join(chunks))))
        self.assert_download_closed(resp)

    def test_download_non_latin1_name_sends_rfc5987_disposition(self):
        # A name http.server cannot latin-1 encode must not blow up send_header:
        # the fallback filename is ascii-safe and the real name rides in filename*.
        name = "\U0001F3AC backup.zip"
        resp = self.fake_download([b"zipbytes"])
        with self.patched("backup_download_request",
                          return_value=("http://dvr/backups/download?name=x", name)), \
                mock.patch("requests.get", return_value=resp):
            status, out, response = self.request(
                "GET", "/api/dvr/backups/download?name=x")
        self.assertEqual(status, 200)
        self.assertEqual(out, b"zipbytes")
        disposition = response.getheader("Content-Disposition") or ""
        disposition.encode("latin-1")                       # header-safe: no exception
        self.assertIn('filename="_ backup.zip"', disposition)
        self.assertIn("filename*=UTF-8''%F0%9F%8E%AC%20backup.zip", disposition)

    def test_download_mid_stream_upstream_error_is_incomplete_to_the_client(self):
        # Unknown-length framing is chunked: when the upstream stream breaks, the handler
        # closes the connection WITHOUT the final chunk, so the client read fails
        # incomplete (the partial bytes are kept by the client exception) instead of
        # returning a short body as if the download had finished. The error is logged
        # (no traceback) and the upstream response is closed.
        import requests as _requests

        def broken():
            yield b"first-chunk"
            raise _requests.exceptions.ChunkedEncodingError("boom mid-stream")

        resp = self.fake_download([], headers={"Content-Type": "application/zip"})
        resp.iter_content = mock.Mock(return_value=broken())
        with self.patched("backup_download_request",
                          return_value=("http://dvr/backups/download?name=x", self.NAME)), \
                mock.patch("requests.get", return_value=resp), \
                self.assertLogs("coax.server", level="WARNING") as logs, \
                self.assertRaises(http.client.IncompleteRead) as raised:
            self.request("GET", "/api/dvr/backups/download?name=%s" % self.NAME)
        self.assertEqual(raised.exception.partial, b"first-chunk")
        self.assertTrue(any("boom mid-stream" in line for line in logs.output), logs.output)
        self.assert_download_closed(resp)

    def test_download_without_dvr_content_length_sends_none(self):
        resp = self.fake_download([b"zipbytes"], headers={"Content-Type": "application/zip"})
        with self.patched("backup_download_request",
                          return_value=("http://dvr/backups/download?name=x", self.NAME)), \
                mock.patch("requests.get", return_value=resp) as getfn:
            status, out, response = self.request(
                "GET", "/api/dvr/backups/download?name=%s" % self.NAME)
        self.assertEqual(status, 200)
        self.assertEqual(out, b"zipbytes")
        self.assertIsNone(response.getheader("Content-Length"))
        self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
        self.assertEqual(getfn.call_args.kwargs.get("headers"), {"Accept-Encoding": "identity"})

    def test_download_without_length_to_an_http10_client_is_close_delimited(self):
        # An HTTP/1.0 client cannot read chunked framing: it gets the plain
        # close-delimited body (no Transfer-Encoding, no Content-Length).
        resp = self.fake_download([b"zipbytes"], headers={"Content-Type": "application/zip"})
        with self.patched("backup_download_request",
                          return_value=("http://dvr/backups/download?name=x", self.NAME)), \
                mock.patch("requests.get", return_value=resp):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn._http_vsn = 1.0
            conn._http_vsn_str = "HTTP/1.0"
            conn.request("GET", "/api/dvr/backups/download?name=%s" % self.NAME)
            response = conn.getresponse()
            out = response.read()
            conn.close()
        self.assertEqual(response.status, 200)
        self.assertEqual(out, b"zipbytes")
        self.assertIsNone(response.getheader("Transfer-Encoding"))
        self.assertIsNone(response.getheader("Content-Length"))

    def test_download_content_encoded_upstream_drops_content_length(self):
        # requests streams decoded bytes: forwarding the compressed Content-Length
        # alongside a Content-Encoding would make the browser hang/truncate, so it
        # is dropped (and identity is requested upstream in case it still encodes).
        resp = self.fake_download([b"zipbytes"], headers={
            "Content-Type": "application/zip", "Content-Length": "999",
            "Content-Encoding": "gzip"})
        with self.patched("backup_download_request",
                          return_value=("http://dvr/backups/download?name=x", self.NAME)), \
                mock.patch("requests.get", return_value=resp) as getfn:
            status, out, response = self.request(
                "GET", "/api/dvr/backups/download?name=%s" % self.NAME)
        self.assertEqual(status, 200)
        self.assertEqual(out, b"zipbytes")
        self.assertIsNone(response.getheader("Content-Length"))
        self.assertEqual(getfn.call_args.kwargs.get("headers"), {"Accept-Encoding": "identity"})

    def test_download_non_200_is_502_json_before_any_byte(self):
        resp = self.fake_download([b"nope"], status=404, headers={})
        with self.patched("backup_download_request",
                          return_value=("http://dvr/backups/download?name=x", self.NAME)), \
                mock.patch("requests.get", return_value=resp):
            status, out, _ = self.request("GET", "/api/dvr/backups/download?name=%s" % self.NAME)
        self.assertEqual(status, 502, out)
        self.assertIn("error", out)
        resp.iter_content.assert_not_called()         # no partial file
        self.assert_download_closed(resp)

    def test_download_invalid_name_400_no_upstream_call(self):
        # Name validation lives in dvradmin.backup_download_request; its 400 passes through and
        # requests.get is never reached.
        with self.patched("backup_download_request",
                          side_effect=DvrError("invalid backup name", 400)), \
                mock.patch("requests.get") as getfn:
            status, out, _ = self.request("GET", "/api/dvr/backups/download?name=..%2Fevil")
        self.assertEqual(status, 400, out)
        getfn.assert_not_called()

    def head(self, path):
        # request() json-parses the body, which a HEAD answer never carries.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("HEAD", path)
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, body, response

    def test_download_head_sends_headers_only_and_never_fetches_upstream(self):
        # HEAD maps to the GET route in _dispatch. It must confirm existence
        # upstream (a cheap HEAD, not a body GET) and forward the length, but
        # never download the zip just to answer a HEAD.
        resp = self.fake_download([], status=200, headers={
            "Content-Type": "application/zip", "Content-Length": "4242"})
        with self.patched("backup_download_request",
                          return_value=("http://dvr/backups/download?name=x", self.NAME)) as mk, \
                mock.patch("requests.get") as getfn, \
                mock.patch("requests.head", return_value=resp) as headfn:
            status, out, response = self.head(
                "/api/dvr/backups/download?name=%s" % self.NAME)
        self.assertEqual(status, 200)
        self.assertEqual(out, b"")
        getfn.assert_not_called()                                   # no body fetch
        headfn.assert_called_once_with("http://dvr/backups/download?name=x",
                                       headers={"Accept-Encoding": "identity"},
                                       timeout=(10, 120), allow_redirects=False)
        resp.iter_content.assert_not_called()
        self.assert_download_closed(resp)
        self.assertEqual(self.args_after_cfg(mk), (self.NAME,))
        disposition = response.getheader("Content-Disposition") or ""
        self.assertIn("attachment", disposition)
        self.assertIn(self.NAME, disposition)
        self.assertEqual(response.getheader("Content-Type"), "application/zip")
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertEqual(response.getheader("Content-Length"), "4242")

    def test_download_head_missing_backup_502_like_get(self):
        # A HEAD for a backup the DVR does not have mirrors the GET's 502, not a
        # blind 200 (the old no-fetch HEAD lied about existence).
        resp = self.fake_download([], status=404, headers={})
        with self.patched("backup_download_request",
                          return_value=("http://dvr/backups/download?name=x", self.NAME)), \
                mock.patch("requests.get") as getfn, \
                mock.patch("requests.head", return_value=resp):
            status, out, _response = self.head(
                "/api/dvr/backups/download?name=%s" % self.NAME)
        self.assertEqual(status, 502)
        getfn.assert_not_called()
        self.assert_download_closed(resp)

    def test_download_head_content_encoded_upstream_drops_content_length(self):
        resp = self.fake_download([], status=200, headers={
            "Content-Type": "application/zip", "Content-Length": "999",
            "Content-Encoding": "gzip"})
        with self.patched("backup_download_request",
                          return_value=("http://dvr/backups/download?name=x", self.NAME)), \
                mock.patch("requests.head", return_value=resp):
            status, out, response = self.head(
                "/api/dvr/backups/download?name=%s" % self.NAME)
        self.assertEqual(status, 200)
        self.assertIsNone(response.getheader("Content-Length"))
        self.assert_download_closed(resp)

    def test_download_head_invalid_name_400_no_upstream_call(self):
        with self.patched("backup_download_request",
                          side_effect=DvrError("invalid backup name", 400)), \
                mock.patch("requests.get") as getfn, \
                mock.patch("requests.head") as headfn:
            status, out, _ = self.head("/api/dvr/backups/download?name=..%2Fevil")
        self.assertEqual(status, 400, out)
        getfn.assert_not_called()
        headfn.assert_not_called()

    # -- restore upload ------------------------------------------------------

    def test_upload_round_trips_payload_filename_and_rewound_spool(self):
        payload = (b"PK\x03\x04binary\r\n--" + self.BOUNDARY.encode() + b"X-not-a-delimiter\r\n"
                   b"mid-line --" + self.BOUNDARY.encode() + b" bytes\x00\xff\xfe")
        captured = {}

        def fake(cfg, fileobj, filename, confirm=False, **kwargs):
            captured["tell"] = fileobj.tell()         # the handler must rewind the spool to 0
            captured["bytes"] = fileobj.read()
            captured["filename"] = filename
            captured["confirm"] = confirm
            return {"ok": True, "state": "up", "path": "/dvr"}

        with self.patched("backup_restore_upload", side_effect=fake):
            status, out, _ = self.upload(
                self.multipart(file_part=("file", "my backup.zip", payload)))
        self.assertEqual(status, 200, out)
        self.assertEqual(out, {"ok": True, "state": "up", "path": "/dvr"})
        self.assertEqual(captured["tell"], 0)
        self.assertEqual(captured["bytes"], payload)
        self.assertEqual(captured["filename"], "my backup.zip")
        self.assertIs(captured["confirm"], True)

    def test_upload_confirm_must_be_the_string_true(self):
        with self.patched("backup_restore_upload") as fn:
            for fields in ((("confirm", "false"),), (("other", "true"),), ()):
                status, out, _ = self.upload(self.multipart(fields=fields))
                self.assertEqual(status, 400, (fields, out))
            fn.assert_not_called()

    def test_upload_missing_file_part_400(self):
        with self.patched("backup_restore_upload") as fn:
            status, out, _ = self.upload(self.multipart(file_part=None))
        self.assertEqual(status, 400, out)
        fn.assert_not_called()

    def test_upload_over_cap_413_no_call(self):
        # The cap is read from dvradmin.BACKUP_UPLOAD_MAX at call time, so patching the module
        # attribute small exercises the real gate.
        with self.patched("backup_restore_upload") as fn, \
                mock.patch.object(dvradminmod, "BACKUP_UPLOAD_MAX", 10):
            status, out, _ = self.upload(self.multipart())
        self.assertEqual(status, 413, out)
        fn.assert_not_called()

    def test_upload_without_content_length_400(self):
        # http.client's request() would add a Content-Length, so build the request by hand with
        # putrequest/endheaders and send no length (and no body to speak of).
        with self.patched("backup_restore_upload") as fn:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.putrequest("POST", "/api/dvr/backups/restore/upload")
            conn.putheader("Content-Type", "multipart/form-data; boundary=%s" % self.BOUNDARY)
            conn.endheaders()
            response = conn.getresponse()
            response.read()
            conn.close()
        self.assertEqual(response.status, 400)
        fn.assert_not_called()

    def test_upload_without_boundary_400(self):
        with self.patched("backup_restore_upload") as fn:
            status, out, _ = self.upload(self.multipart(), content_type="multipart/form-data")
        self.assertEqual(status, 400, out)
        fn.assert_not_called()

    def test_upload_dvr_error_passthrough(self):
        with self.patched("backup_restore_upload", side_effect=DvrError("dvr down", 502)):
            status, out, _ = self.upload(self.multipart())
        self.assertEqual(status, 502, out)

    def test_multipart_exemption_is_exactly_the_upload_route(self):
        # The JSON content-type gate lets multipart through only for
        # POST /api/dvr/backups/restore/upload: the same body to a neighbouring route, or to the
        # upload path with a trailing slash, is still a 415 and reaches no handler.
        body = self.multipart()
        with self.patched("backup_create") as create, self.patched("backup_restore_upload") as restore:
            status, out, _ = self.upload(body, path="/api/dvr/backups/create")
            self.assertEqual(status, 415, out)
            status, out, _ = self.upload(body, path="/api/dvr/backups/restore/upload/")
            self.assertEqual(status, 415, out)
            create.assert_not_called()
            restore.assert_not_called()


class DvrLazyInitTests(ApiTestCase):
    """Handler._dvr(): the fallback syncer is made under a dedicated lock
    (double-checked), so concurrent first-use requests share ONE syncer instead
    of racing to create two (one orphaned)."""

    def test_dvr_lazy_init_lock_exists(self):
        self.assertIsInstance(self.app._dvr_lock, type(threading.Lock()))

    def test_dvr_concurrent_first_use_makes_one_syncer(self):
        self.app.dvr = None
        made = []

        class FakeSyncer:
            def __init__(self, store, start=False, m3u_func=None, on_pushed=None):
                made.append(self)
                time.sleep(0.02)                    # widen the race window

        handler = object.__new__(servermod.Handler)
        handler.server = types.SimpleNamespace(app=self.app)
        real_channels_dvr = sys.modules.get("app.channels_dvr")
        fake_module = types.SimpleNamespace(Syncer=FakeSyncer)
        sys.modules["app.channels_dvr"] = fake_module
        try:
            barrier = threading.Barrier(8)
            results = [None] * 8
            errors = []

            def call(i):
                try:
                    barrier.wait(timeout=5)
                    _module, syncer = handler._dvr()
                    results[i] = syncer
                except Exception as exc:  # noqa: BLE001 - collected and asserted below
                    errors.append(exc)

            threads = [threading.Thread(target=call, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
        finally:
            if real_channels_dvr is None:
                sys.modules.pop("app.channels_dvr", None)
            else:
                sys.modules["app.channels_dvr"] = real_channels_dvr
        self.assertEqual(errors, [])
        self.assertEqual(len(made), 1, "exactly one syncer must be constructed")
        self.assertTrue(all(s is made[0] for s in results))
        self.assertIs(self.app.dvr, made[0])


class TunerPairRoutes(ApiTestCase):
    """Status edits arrive with the path in use (Channels DVR) and go to the refs as saved."""

    DIRECT, THROUGH, IPTV = ("p1", "11.1"), ("dvr-hdhr", "107AD491/11.1"), ("p3", "a")

    def setUp(self):
        super().setUp()
        catalog = real_catalog
        patch = unittest.mock.patch.object(catalog, "DATA_DIR", self.dir)
        patch.start()
        self.addCleanup(patch.stop)
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"device_id": "107AD491", "streams": [{"stream_id": "11.1"}]})
        catalog.atomic_write_json(catalog.cache_path("dvr-hdhr"), {"streams": [{"stream_id": "107AD491/11.1"}]})

        def mutate(cfg):
            cfg["channels_dvr"].update(url="http://dvr:8089", enabled=True)
            for pid, kind in (("p1", "hdhomerun"), ("dvr-hdhr", "dvrhdhr"), ("p3", "xtream")):
                cfg["providers"].append(dict(configmod.default_provider(), id=pid, name=pid, type=kind,
                                             server="http://h", lines=[{"id": "l1", "name": "1", "max_streams": 0,
                                                                        "username": "u", "password": "p"}]))
            for streams in ([self.DIRECT, self.IPTV], [self.DIRECT, self.THROUGH, self.IPTV]):
                ch = configmod.new_channel(cfg, {"name": "WNBC"})
                ch["streams"] = [{"provider": p, "stream_id": s} for p, s in streams]
                cfg["channels"].append(ch)
        self.store.update(mutate)
        self.direct_only, self.both = [c["id"] for c in self.store.get()["channels"]]

    def saved(self, cid):
        ch = next(c for c in self.store.get()["channels"] if c["id"] == cid)
        return [((r["provider"], r["stream_id"]), bool(r.get("disabled"))) for r in ch["streams"]]

    def feed(self, cid, ref, disabled):
        return self.request("POST", "/api/channels/%d/feed" % cid,
                            {"provider": ref[0], "stream_id": ref[1], "disabled": disabled})

    def test_disable_and_enable_reach_every_saved_ref_of_the_tuner(self):
        for cid in (self.direct_only, self.both):
            status, data, _ = self.feed(cid, self.THROUGH, True)
            self.assertEqual(status, 200, data)
            self.assertEqual([off for ref, off in self.saved(cid) if ref != self.IPTV], [True] * (len(self.saved(cid)) - 1))
            status, data, _ = self.feed(cid, self.IPTV, True)
            self.assertEqual(status, 400, data)   # the pair was the only other stream
            status, data, _ = self.feed(cid, self.THROUGH, False)
            self.assertEqual(status, 200, data)
            self.assertFalse(any(off for _ref, off in self.saved(cid)))

    def test_a_drag_moves_the_saved_refs_of_the_tuner_together(self):
        for cid in (self.direct_only, self.both):
            before = [ref for ref, _off in self.saved(cid)]
            status, data, _ = self.request("POST", "/api/channels/%d/streams" % cid, {
                "mode": "order", "streams": [{"provider": p, "stream_id": s} for p, s in (self.IPTV, self.THROUGH)]})
            self.assertEqual(status, 200, data)
            self.assertEqual([ref for ref, _off in self.saved(cid)], [self.IPTV] + before[:-1])


    def test_automatch_counts_the_tuner_saved_twice_as_one_feed_and_offers_no_twin(self):
        def add(cfg):
            for streams in ([self.DIRECT, self.THROUGH], [self.DIRECT]):
                ch = configmod.new_channel(cfg, {"name": "WNBC"})
                ch["streams"] = [{"provider": p, "stream_id": s} for p, s in streams]
                cfg["channels"].append(ch)
        self.store.update(add)
        ids = [c["id"] for c in self.store.get()["channels"]][-2:]
        catalogs = sys.modules["app.providers.catalog"]
        real_catalog.atomic_write_json(catalogs.cache_path("p3"), {"streams": [{"stream_id": "a", "name": "WNBC"}]})
        iptv = {"provider": "p3", "stream_id": "a", "name": "WNBC", "score": 1.0, "sure": True}
        twin = {"provider": "dvr-hdhr", "stream_id": "107AD491/11.1", "name": "WNBC", "score": 1.0, "sure": True}
        from app import backups
        answers = {ids[0]: [iptv], ids[1]: [twin, iptv]}
        with unittest.mock.patch.dict(sys.modules, {"app.backups": backups}), \
                unittest.mock.patch.object(backups, "suggest", lambda ch, catalogs, **kw: answers[ch["id"]]):
            status, result = self.automatch(ids)
        self.assertEqual(status, 200, result)
        for cid in ids:
            self.assertEqual([r["provider"] for r in result[str(cid)]["backups"]], ["p3"], result[str(cid)])

    def test_tv_lineup_match_offers_no_twin_of_a_tuner_a_channel_has(self):
        def add(cfg):
            cfg["channels"] = cfg["channels"][:0]
            ch = configmod.new_channel(cfg, {"name": "Other"})
            ch["streams"] = [dict(zip(("provider", "stream_id"), self.DIRECT))]
            cfg["channels"].append(ch)
            cfg["lineups"] = [{"id": "tv", "name": "TV", "number_lineup": "USA-X", "channels": []}]
            for p in cfg["providers"]:
                p["groups"] = ["G"]
        self.store.update(add)
        for pid, sid in (self.DIRECT, self.THROUGH, self.IPTV):
            real_catalog.atomic_write_json(real_catalog.cache_path(pid), dict(
                {"streams": [{"stream_id": sid, "name": "WNBC", "group": "G"}]},
                **({"device_id": "107AD491"} if pid == "p1" else {})))
        gracenote = sys.modules["app.guide.gracenote"]
        gracenote.lineup_numbers = lambda *a: {"stations": {"1": "4"}}
        gracenote.regions_of = lambda cfg: []
        gracenote.cached_matcher = lambda regions: object()
        gracenote.number_for = gracenote.number_by_name = lambda *a: ""
        gracenote.lineup_stations = lambda *a: [{"number": "4", "name": "WNBC", "ids": [("1", "WNBC")]}]
        picks = [{"provider": p, "stream_id": s, "name": "WNBC", "score": 1.0} for p, s in (self.THROUGH, self.IPTV)]
        found = [{"name": "WNBC", "sure": picks, "doubt": [], "station_id": "1", "call_sign": "WNBC",
                  "ids": [("1", "WNBC")], "pacific": set(), "east": "1"}]
        from app import backups
        with unittest.mock.patch.dict(sys.modules, {"app.backups": backups}), \
                unittest.mock.patch.object(backups, "for_lineup", lambda *a, **kw: found):
            status, data, _ = self.request("POST", "/api/lineups/tv/match")
            self.assertEqual(status, 200, data)
            for _ in range(200):
                status, job, _ = self.request("GET", "/api/lineups/tv/match")
                if job["state"] != "running":
                    break
                time.sleep(0.05)
        self.assertEqual((job["state"], job["created"]), ("done", 1), job)
        new = self.store.get()["channels"][-1]
        self.assertEqual([r["provider"] for r in new["streams"]], ["p3"])


class InEventGroupTests(unittest.TestCase):
    def test_tag_on_deselected_group_has_no_effect(self):
        from app.server import in_event_group
        tag = {"kind": "slots", "zone": "America/New_York"}
        provider = {"groups": ["PPV"], "event_groups": {"PPV": tag, "Old PPV": tag}}
        self.assertTrue(in_event_group(provider, {"group": "PPV"}))
        self.assertFalse(in_event_group(provider, {"group": "Old PPV"}))
        self.assertFalse(in_event_group(provider, {"group": "Movies"}))


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Step 3 (Task 4): /livetv/ route tests
# ---------------------------------------------------------------------------

class LivetvRoutesTest(ApiTestCase):
    """Tests for GET /livetv/<lineup>.xml and /livetv/<lineup>.m3u."""

    def setUp(self):
        super().setUp()
        # Reset livetv module state
        from app.guide import livetv as _livetv
        _livetv._reset_for_tests()
        # Set up a lineup and channel for route tests
        self.request("PUT", "/api/config", {"server": {"base_url": "http://coax:7780"}})
        self.request("POST", "/api/channels", {"name": "One"})
        status, lineup, _ = self.request("POST", "/api/lineups", {"name": "Kids TV"})
        self.assertEqual(status, 200)
        status, lineup, _ = self.request("PUT", "/api/lineups/kids-tv", {"channels": [1]})
        self.assertEqual(status, 200)
        self.uuid = self.store.get()["channels"][0]["uuid"]
        # Reset livetv again after setup (ensure() may have been called)
        _livetv._reset_for_tests()

    def tearDown(self):
        from app.guide import livetv as _livetv
        _livetv._reset_for_tests()
        super().tearDown()

    def _cache_path(self, name):
        os.makedirs(os.path.join(self.dir, "cache"), exist_ok=True)
        return os.path.join(self.dir, "cache", name)

    def test_livetv_xml_serves_cached_file(self):
        """GET /livetv/kids-tv.xml serves the cached livetv-prog-kids-tv.xml file."""
        prog_file = self._cache_path("livetv-prog-kids-tv.xml")
        content = b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax"></tv>\n'
        with open(prog_file, "wb") as f:
            f.write(content)

        from app.guide import livetv as _livetv
        # Patch ensure to just return the path (we pre-wrote the file)
        with mock.patch.object(_livetv, "ensure", return_value=prog_file):
            status, body, _ = self.request("GET", "/livetv/kids-tv.xml")
        self.assertEqual(status, 200)
        self.assertEqual(body, content)

    def test_livetv_xml_unknown_lineup_returns_404(self):
        """GET /livetv/nope.xml returns 404 for unknown lineup."""
        status, _, _ = self.request("GET", "/livetv/nope.xml")
        self.assertEqual(status, 404)

    def test_livetv_xml_no_file_returns_empty_tv(self):
        """GET /livetv/kids-tv.xml with no file (ensure returns None) returns empty <tv/>."""
        from app.guide import livetv as _livetv
        with mock.patch.object(_livetv, "ensure", return_value=None):
            status, body, _ = self.request("GET", "/livetv/kids-tv.xml")
        self.assertEqual(status, 200)
        self.assertEqual(body, b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax"></tv>\n')

    def test_livetv_xml_generate_oserror_returns_empty_tv(self):
        """GET /livetv/kids-tv.xml with generate raising OSError → empty <tv/> 200."""
        from app.guide import livetv as _livetv
        with mock.patch.object(_livetv, "generate", side_effect=OSError("disk error")):
            # ensure will catch generate's exception and return None (no existing file)
            status, body, _ = self.request("GET", "/livetv/kids-tv.xml")
        self.assertEqual(status, 200)
        self.assertEqual(body, b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax"></tv>\n')

    def test_livetv_m3u_every_stream_coax_ts(self):
        """GET /livetv/kids-tv.m3u: every stream line ends /stream/<uuid>.ts, no .m3u8, has tvg-chno."""
        # Update channel with a number so tvg-chno appears
        status, ch, _ = self.request("PUT", "/api/channels/1", {"number": "10"})
        self.assertEqual(status, 200)
        status, lineup_resp, _ = self.request("PUT", "/api/lineups/kids-tv",
                                               {"channels": [1]})

        from app.guide import livetv as _livetv
        with unittest.mock.patch.object(_livetv, "ensure", return_value=None), \
                unittest.mock.patch.object(self.app, "lineup_m3u", wraps=self.app.lineup_m3u) as m3u:
            status, body, _ = self.request("GET", "/livetv/kids-tv.m3u")
        self.assertTrue(m3u.call_args.kwargs.get("livetv"), m3u.call_args)   # TS-only rendering selected
        self.assertEqual(status, 200)
        # Every stream line must end in /stream/<uuid>.ts
        lines = body.decode().strip().split("\n")
        url_lines = [l for l in lines if l.startswith("http")]
        self.assertTrue(len(url_lines) >= 1, "No URL lines found")
        for url in url_lines:
            self.assertTrue(url.endswith(".ts"), "URL %r does not end with .ts" % url)
            self.assertIn("/stream/", url)
        # No .m3u8 anywhere
        self.assertNotIn(b".m3u8", body)
        # (tvg-chno rendering itself is pinned in tests/test_guide_xmltv.py against the real output.m3u;
        #  this stub's m3u() emits bare entries, so the route test pins URLs only.)

    def test_livetv_m3u_no_base_url_returns_409(self):
        """GET /livetv/kids-tv.m3u without base_url returns 409."""
        # Clear base_url on the store directly (the /api/config PUT rejects an empty base_url)
        def clear(c):
            c["server"]["base_url"] = ""
        self.store.update(clear)
        status, _, _ = self.request("GET", "/livetv/kids-tv.m3u")
        self.assertEqual(status, 409)

    def test_livetv_xml_head_does_not_generate(self):
        """M2: HEAD on a cold lineup must not trigger ensure()/generate() (like h_stream_master);
        it serves the empty guide, and a following GET still generates."""
        from app.guide import livetv as _livetv
        cold = self._cache_path("livetv-prog-kids-tv.xml")
        if os.path.exists(cold):
            os.remove(cold)
        with mock.patch.object(_livetv, "prog_path", return_value=cold), \
                mock.patch.object(_livetv, "generate", return_value=None) as gen:
            status, body, _ = self.request("HEAD", "/livetv/kids-tv.xml")
            self.assertEqual(status, 200)
            self.assertEqual(body, b"")
            gen.assert_not_called()
            status, body, _ = self.request("GET", "/livetv/kids-tv.xml")
            self.assertEqual(status, 200)
            self.assertGreaterEqual(gen.call_count, 1)

    def test_livetv_m3u_head_does_not_generate(self):
        """M2: HEAD on the livetv .m3u must not trigger ensure()/generate() either."""
        from app.guide import livetv as _livetv
        cold = self._cache_path("livetv-prog-kids-tv.xml")
        if os.path.exists(cold):
            os.remove(cold)
        with mock.patch.object(_livetv, "prog_path", return_value=cold), \
                mock.patch.object(_livetv, "generate", return_value=None) as gen:
            status, body, _ = self.request("HEAD", "/livetv/kids-tv.m3u")
            self.assertEqual(status, 200)
            self.assertEqual(body, b"")
            gen.assert_not_called()
            status, body, _ = self.request("GET", "/livetv/kids-tv.m3u")
            self.assertEqual(status, 200)
            self.assertGreaterEqual(gen.call_count, 1)

    def test_livetv_remote_unsigned_is_401_not_redirect(self):
        """M3: an unsigned remote GET /livetv/* gets 401 like /output/*, never the 302 login redirect."""
        from app import auth as authmod
        with mock.patch.object(authmod, "is_local_ip", return_value=False):
            for path in ("/livetv/kids-tv.xml", "/livetv/kids-tv.m3u"):
                status, _, res = self.request("GET", path)
                self.assertEqual(status, 401, path)
                self.assertIsNone(res.getheader("Location"), path)


class ClientEpgTest(ApiTestCase):
    """/client/v1 EPG windows and channel filter: a present-but-empty ?channel= is a 400, not silently the
    omitted-channel default."""

    def setUp(self):
        super().setUp()
        self.app._browser = types.SimpleNamespace(programmes=lambda *a: {})
        # The stub output module lacks numbered(); an empty listing is all these
        # handler-validation tests need (the real spine is pinned in tests/test_pvr_api.py).
        self.stubs["app.guide.output"].numbered = lambda cfg, lid: []

    def test_epg_empty_channel_is_400_json(self):
        """M4: ?channel= (present but empty) is a JSON 400, unlike an omitted channel."""
        status, data, res = self.request("GET", "/client/v1/lineups/main/epg?channel=")
        self.assertEqual(status, 400)
        self.assertTrue(res.getheader("Content-Type", "").startswith("application/json"))
        self.assertIn("error", data)

    def test_epg_omitted_channel_is_200(self):
        status, data, _res = self.request("GET", "/client/v1/lineups/main/epg")
        self.assertEqual((status, data), (200, []))

    def test_epg_nonint_channel_is_400_json(self):
        """M4: ?channel=abc stays a JSON 400 (pinned existing parse_int behavior)."""
        status, data, res = self.request("GET", "/client/v1/lineups/main/epg?channel=abc")
        self.assertEqual(status, 400)
        self.assertTrue(res.getheader("Content-Type", "").startswith("application/json"))
        self.assertIn("error", data)

    def test_epg_valid_channel_uid_is_200(self):
        status, data, _res = self.request("GET", "/client/v1/lineups/main/epg?channel=1")
        self.assertEqual((status, data), (200, []))

    def _stub_one_game(self, game_start, game_stop, title="Home v Away"):
        """One game channel (6000) in `numbered`, its programme served from the xmltv stub's
        game_entries (the test_pvr_api seam): the handler must window it by the client's
        start/end, not pvr.epg's now-24h/+3d defaults."""
        import xml.etree.ElementTree as ET
        game = {"id": "900000000", "game_number": 6000, "uuid": "game-6000", "name": "Game", "streams": []}
        self.stubs["app.guide.output"].numbered = lambda cfg, lid: [(game, "6000", "Game")]
        self.stubs["app.guide.output"].tvg_id = lambda ch: (
            "coax-game-%d" % ch["game_number"] if "game_number" in ch else "coax-%s" % ch["id"])
        elem = ET.Element("programme", {
            "start": time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(game_start)),
            "stop": time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(game_stop)),
            "channel": "coax-game-6000"})
        ET.SubElement(elem, "title").text = title
        ET.SubElement(elem, "sub-title").text = "League"
        ET.SubElement(elem, "desc").text = "About the game"
        self.stubs["app.guide.xmltv"].game_entries = lambda cfg, lid, now=None: ([], [elem])

    def test_epg_game_outside_client_window_absent(self):
        # The game sits a day out: inside pvr.epg's default window (now-24h..+3d) but outside
        # the requested hour, so it is absent only when the handler passes start/end through.
        now = int(time.time())
        self._stub_one_game(now + 86400, now + 86400 + 3600)
        status, data, _res = self.request(
            "GET", "/client/v1/lineups/main/epg?start=%d&end=%d" % (now, now + 3600))
        self.assertEqual(status, 200, data)
        self.assertNotIn(1_000_006_000, [p["channel_uid"] for p in data])

    def test_epg_game_inside_client_window_present(self):
        now = int(time.time())
        self._stub_one_game(now + 86400, now + 86400 + 3600)
        status, data, _res = self.request(
            "GET", "/client/v1/lineups/main/epg?start=%d&end=%d" % (now, now + 2 * 86400))
        self.assertEqual(status, 200, data)
        games = [p for p in data if p["channel_uid"] == 1_000_006_000]
        self.assertEqual(len(games), 1, data)
        self.assertEqual((games[0]["title"], games[0]["start"], games[0]["end"]),
                         ("Home v Away", now + 86400, now + 86400 + 3600))


class XmltvWordSearchTest(unittest.TestCase):
    def test_partial_phrase_matches_by_words(self):
        from app.server import search_xmltv_items
        items = [
            {"id": "loc.CBS (WBBM) Chicago, IL", "name": "US| CBS 2 CHICAGO IL (WBBM)"},
            {"id": "NFLNetwork.us", "name": "US| NFL NETWORK HD"},
            {"id": "FOX32WFLD.us", "name": "ENG| FOX CHICAGO (WFLD)"},
        ]
        got = [i["id"] for i in search_xmltv_items(items, "Chicago Bears")]
        self.assertEqual(set(got), {"loc.CBS (WBBM) Chicago, IL", "FOX32WFLD.us"})
        self.assertEqual(search_xmltv_items(items, "cbs chicago")[0]["id"], "loc.CBS (WBBM) Chicago, IL")
        self.assertEqual(search_xmltv_items(items, "nfl net")[0]["id"], "NFLNetwork.us")
        self.assertEqual(search_xmltv_items(items, "zzz"), [])


class XmltvContextRankTest(unittest.TestCase):
    def test_channel_name_and_group_rank_results(self):
        from app.server import search_xmltv_items
        items = [
            {"id": "NFLNetwork.us", "name": "US| NFL NETWORK HD"},
            {"id": "loc.CBS (WBBM) Chicago, IL", "name": "US| CBS 2 CHICAGO IL (WBBM)"},
            {"id": "FOX32WFLD.us", "name": "ENG| FOX CHICAGO (WFLD)"},
        ]
        ctx = "CBS BEARS CHICAGO IL NFL PACKAGE"
        self.assertEqual(search_xmltv_items(items, "cbs chicago")[0]["id"], "loc.CBS (WBBM) Chicago, IL")
        self.assertEqual(search_xmltv_items(items, "bears nfl", ctx)[0]["id"], "NFLNetwork.us")


class LiveDeleteDeferredSeedTest(ApiTestCase):
    """P7 (PR62 fix pass) at the server level: deleting a lineup that is opted into a
    live dest writes the config and seeds the syncer's _gone for the background sweep,
    without calling connector.remove -- even when that remove would block or raise.
    The route-level timing/sweep behaviour is pinned in tests.test_live
    (LiveAddDeleteAsyncRoutesTest); this pins the wiring against the real server app."""

    class _FakeSyncer:
        def __init__(self):
            self.lock = threading.RLock()
            self.gone = set()
            self.baseline = {}
            self.owed = set()
            self.results = {}
            self.persisted = False
            self.requested = False

        def _persist(self):
            self.persisted = True

        def seed_gone(self, lineup_id):
            self.gone.add(lineup_id)
            self.baseline.pop(lineup_id, None)
            self.owed.discard(lineup_id)
            self.results.pop(lineup_id, None)
            self._persist()

        def request(self):
            self.requested = True

    class _BlockingConnector:
        def __init__(self):
            self.remove_calls = []
            self.started = threading.Event()
            self.release = threading.Event()

        def remove(self, lineup_id):
            self.remove_calls.append(lineup_id)
            self.started.set()
            self.release.wait(10)     # would stall the DELETE if it were called inline
            return {"removed_tuner": True}

    def _opt_lineup(self, lineup_id="main"):
        def seed(cfg):
            cfg["jellyfin"]["live_enabled"] = True
            cfg["jellyfin"]["url"] = "http://jf:8096"
            cfg["jellyfin"]["api_key"] = "k"
            for lineup in cfg["lineups"]:
                if lineup["id"] == lineup_id:
                    lineup["jellyfin"] = {"tuner_id": "t1", "guide_id": "g1"}
        self.store.update(seed)

    def test_delete_seeds_gone_without_calling_remove(self):
        self._opt_lineup()
        syncer = self._FakeSyncer()
        syncer.baseline["main"] = {"rows": "x"}
        syncer.owed.add("main")
        connector = self._BlockingConnector()
        self.app.jellyfin = connector
        self.app.jellyfin_live = syncer
        # Snapshot the syncer's _gone at seed time: the handler adds to the real
        # attribute (its internal set), which the fake mirrors via __getattr__-free
        # direct attribute writes -- syncer._gone is that set.
        syncer._gone = syncer.gone
        syncer._owed = syncer.owed
        started = time.monotonic()
        try:
            status, body, _ = self.request("DELETE", "/api/lineups/main", timeout=5)
            elapsed = time.monotonic() - started
        finally:
            connector.release.set()
        self.assertEqual((status, body), (200, {"deleted": "main"}))
        self.assertLess(elapsed, 5)
        self.assertEqual(connector.remove_calls, [])          # deferred, never inline
        self.assertEqual([l["id"] for l in self.store.get()["lineups"]], [])
        self.assertIn("main", syncer.gone)                     # seeded for the sweep
        self.assertNotIn("main", syncer.baseline)
        self.assertNotIn("main", syncer.owed)
        self.assertTrue(syncer.persisted)
        self.assertTrue(syncer.requested)
