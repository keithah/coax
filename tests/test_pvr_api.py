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
from app.providers import stream_format as real_stream_format
import app.providers as real_providers_pkg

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
        # Real-spine helpers that the stubs lack: a TV lineup with no cached DVR numbers
        # falls back to the channels' own numbers without touching the network.
        self.stubs["app.guide.gracenote"].lineup_numbers = lambda url, lid: {}
        self.stubs["app.providers"].stream_format = real_stream_format
        # Transitive imports under the stub package (sports.match wants is_enabled, ...):
        # fill in the real package's public surface the stub does not replace.
        for name in dir(real_providers_pkg):
            if not name.startswith("_") and not hasattr(self.stubs["app.providers"], name):
                setattr(self.stubs["app.providers"], name, getattr(real_providers_pkg, name))
        # Game channels are stored under configmod.DATA_DIR; point it at this test's /data.
        patch = mock.patch.object(configmod, "DATA_DIR", self.store.data_dir)
        patch.start()
        self.addCleanup(patch.stop)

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


# ---------------------------------------------------------------------------
# Task 1: lineups + channels

def _channel(cid, name, number="", group="", logo="", uuid=None, streams=None, enabled=True):
    ch = configmod.default_channel()
    ch.update({"id": cid, "uuid": uuid or "u%d" % cid, "name": name, "number": number,
               "group": group, "logo": logo, "enabled": enabled,
               "streams": streams if streams is not None else [{"provider": "p1", "stream_id": str(cid)}]})
    return ch


class PvrChannelsCase(PvrCase):
    """Two ordinary channels on provider p1 in lineup main, plus helpers to reshape the config."""

    def setUp(self):
        super().setUp()
        self.add_provider()
        self.ch1 = _channel(1, "Example HD", number="2.1", group="News", logo="http://logo/1.png")
        self.ch2 = _channel(2, "Second", number="", group="Sports")

        def seed(cfg):
            cfg["channels"].extend([self.ch1, self.ch2])
            cfg["lineups"][0]["channels"] = [1, 2]
        self.store.update(seed)

    def mutate(self, fn):
        self.store.update(fn)

    def channels(self, lineup="main"):
        status, data, _res = self.request("GET", "/pvr/v1/lineups/%s/channels" % lineup)
        return status, data

    def store_game(self, number=6000):
        now = int(__import__("time").time())
        assignment = {"game_key": "espn:1", "from": now - 3600, "end": now + 3 * 3600, "by": "league",
                      "name": "Home v Away", "logo": "", "league": {"key": "l/epl", "name": "Premier League"},
                      "sport": "Soccer", "teams": [], "start": now + 3600, "stop": None,
                      "parts": [{"key": "espn:1", "title": "", "start": now + 3600, "stop": None}],
                      "streams": [{"provider": "p1", "stream_id": "11"}], "channel_id": 900000000}
        with open(os.path.join(self.store.data_dir, "sports-channels.json"), "w", encoding="utf-8") as f:
            json.dump({"channels": {str(number): assignment}, "notified": {}}, f)


class PvrLineupsTests(PvrChannelsCase):
    def test_lineups_shape_all_included_disabled_flagged(self):
        def seed(cfg):
            cfg["lineups"].append({"id": "off", "name": "Off", "guide": "per-channel", "channels": [1],
                                   "enabled": False})
        self.mutate(seed)
        status, data, _res = self.request("GET", "/pvr/v1/lineups")
        self.assertEqual(status, 200)
        self.assertEqual(data, [{"id": "main", "name": "Main", "enabled": True},
                                {"id": "off", "name": "Off", "enabled": False}])

    def test_channels_shape_exact(self):
        status, data = self.channels()
        self.assertEqual(status, 200)
        self.assertEqual(len(data), 2)
        one, two = data
        self.assertEqual(set(one), {"uid", "number", "name", "logo", "group", "groups", "stream_url", "stream"})
        self.assertEqual(one["uid"], 1)
        self.assertEqual(one["number"], "2.1")
        self.assertEqual(one["name"], "Example HD")
        self.assertEqual(one["logo"], "http://logo/1.png")
        self.assertEqual(one["group"], "News")
        self.assertEqual(one["groups"], ["News"])
        self.assertEqual(one["stream"], {"kind": "ts", "url": "http://coax:7780/stream/u1.ts",
                                         "is_realtime": True})
        self.assertEqual(one["stream_url"], one["stream"]["url"])
        self.assertEqual(two["number"], "")
        self.assertEqual(two["logo"], "")

    def test_start_number_lineup_numbers_verbatim(self):
        def seed(cfg):
            cfg["lineups"].append({"id": "start", "name": "Start", "guide": "per-channel",
                                   "channels": [1, 2], "enabled": True, "start_number": 100})
        self.mutate(seed)
        status, data = self.channels("start")
        self.assertEqual(status, 200)
        self.assertEqual([c["number"] for c in data], ["100", "101"])

    def test_tv_lineup_without_cached_numbers_keeps_own_numbers(self):
        def seed(cfg):
            cfg["lineups"].append({"id": "tv", "name": "TV", "guide": "per-channel", "channels": [1, 2],
                                   "enabled": True, "number_lineup": "X-1"})
        self.mutate(seed)
        status, data = self.channels("tv")
        self.assertEqual(status, 200)
        self.assertEqual([c["number"] for c in data], ["2.1", ""])   # no cached numbers: own numbers, "" stays ""

    def test_game_channel_row_and_uid_range(self):
        self.store_game(6000)
        status, data = self.channels()
        self.assertEqual(status, 200)
        game = data[-1]
        self.assertEqual(game["uid"], 1_000_000_000 + 6000)
        self.assertEqual(game["number"], "6000")
        self.assertEqual(game["group"], "Sports Events")
        self.assertEqual(game["groups"], ["Sports Events"])
        self.assertEqual(game["stream_url"], "http://coax:7780/stream/game-6000.ts")
        self.assertEqual(game["stream"]["kind"], "ts")
        # Disjoint from config channel ids in the same lineup.
        self.assertTrue(all(c["uid"] < 1_000_000_000 for c in data[:-1]))

    def test_game_absent_on_gracenote_lineup(self):
        self.store_game(6000)

        def seed(cfg):
            cfg["lineups"].append({"id": "grab", "name": "Grab", "guide": "gracenote", "channels": [1],
                                   "enabled": True})
        self.mutate(seed)
        status, data = self.channels("grab")
        self.assertEqual(status, 200)
        self.assertTrue(all(c["uid"] < 1_000_000_000 for c in data))

    def test_disabled_lineup_is_200_empty(self):
        def seed(cfg):
            cfg["lineups"][0]["enabled"] = False
        self.mutate(seed)
        status, data = self.channels()
        self.assertEqual((status, data), (200, []))

    def test_unknown_lineup_is_json_404(self):
        status, data = self.channels("nope")
        self.assertEqual(status, 404)
        self.assertIn("error", data)

    def test_base_url_unset_is_409_but_lineups_still_200(self):
        def seed(cfg):
            cfg["server"]["base_url"] = ""
        self.mutate(seed)
        status, data = self.channels()
        self.assertEqual(status, 409)
        self.assertIn("Base URL", data["error"])
        self.assertEqual(self.request("GET", "/pvr/v1/lineups")[0], 200)

    def test_uid_stable_across_renumber(self):
        _s, before = self.channels()
        uid_before = {c["name"]: c["uid"] for c in before}

        def seed(cfg):
            for ch in cfg["channels"]:
                if ch["id"] == 1:
                    ch["number"] = "9.1"
        self.mutate(seed)
        _s, after = self.channels()
        one = next(c for c in after if c["name"] == "Example HD")
        self.assertEqual(one["uid"], uid_before["Example HD"])
        self.assertEqual(one["number"], "9.1")


class PvrPureChannelsTests(unittest.TestCase):
    """Mapping logic against a fake output spine (verbatim numbers/groups, games fallback)."""

    def test_groups_from_grouped_and_game_fallback_direct_url_never_called(self):
        from app import pvr
        normal = {"id": 7, "uuid": "u7", "name": "Seven", "group": "News", "logo": "",
                  "streams": [{"provider": "hd1", "stream_id": "3"}]}
        game = {"id": "900000000", "game_number": 6001, "uuid": "game-6001", "name": "Game",
                "group": "Sports Events", "logo": "", "streams": [{"provider": "p1", "stream_id": "11"}]}

        def boom(*a, **k):
            raise AssertionError("direct_url must never leak into /pvr/v1")

        fake = types.SimpleNamespace(
            numbered=lambda cfg, lid: [(normal, "2.1", "Seven"), (game, "6001", "Game")],
            grouped=lambda cfg, lid: [(normal, ["News", "SF lineup"])],
            lineup_direct_hls=lambda cfg, lid: False,
            is_game=lambda ch: "game_number" in ch,
            tvg_id=lambda ch: "coax-game-%d" % ch["game_number"] if "game_number" in ch else "coax-%s" % ch["id"],
            direct_url=boom,
        )
        cfg = {"server": {"base_url": "http://coax:7780/"},
               "providers": [{"id": "hd1", "enabled": True}, {"id": "p1", "enabled": True}]}
        rows = pvr.channels(cfg, "main", output=fake)
        self.assertEqual(rows[0]["groups"], ["News", "SF lineup"])
        self.assertEqual(rows[0]["group"], "News")
        self.assertEqual(rows[0]["stream_url"], "http://coax:7780/stream/u7.ts")   # coax URL, never tuner-direct
        self.assertEqual(rows[1]["uid"], 1_000_000_000 + 6001)
        self.assertEqual(rows[1]["groups"], ["Sports Events"])
        self.assertEqual(rows[1]["stream_url"], "http://coax:7780/stream/game-6001.ts")


# ---------------------------------------------------------------------------
# Task 2: EPG

def _prog(start, stop, title="Show", subtitle="", desc="", episode=""):
    return guide_index.Program(channel="x", start=start, stop=stop, title=title,
                               subtitle=subtitle, desc=desc, image="", program_id="", episode=episode)


class PvrEpgTests(PvrChannelsCase):
    T0 = 1_700_000_000

    def stub_browser(self, mapping):
        calls = []

        def programmes(lineup_id, start, stop):
            calls.append((lineup_id, start, stop))
            return dict(mapping)
        self.app._browser = types.SimpleNamespace(programmes=programmes)
        return calls

    def epg(self, query=""):
        return self.request("GET", "/pvr/v1/lineups/main/epg" + query)

    def test_field_mapping_and_episode_parsing(self):
        self.stub_browser({1: [_prog(self.T0, self.T0 + 3600, "News", "Morning", "The news", "1.4"),
                               _prog(self.T0 + 3600, self.T0 + 7200, "Later", "", "", ".4"),
                               _prog(self.T0 + 7200, self.T0 + 9000, "Bare", "", "", "")],
                           999: [_prog(self.T0, self.T0 + 60, "Unlisted")]})
        status, data, _res = self.epg("?start=%d&end=%d" % (self.T0, self.T0 + 86400))
        self.assertEqual(status, 200)
        self.assertEqual(len(data), 3)   # the unlisted channel 999 is dropped
        first = data[0]
        self.assertEqual(set(first), {"epg_uid", "channel_uid", "start", "end", "title", "subtitle",
                                      "plot", "season", "episode", "year"})
        self.assertEqual((first["channel_uid"], first["start"], first["end"]), (1, self.T0, self.T0 + 3600))
        self.assertEqual((first["title"], first["subtitle"], first["plot"]), ("News", "Morning", "The news"))
        self.assertEqual((first["season"], first["episode"], first["year"]), (1, 4, 0))
        self.assertEqual([(p["season"], p["episode"]) for p in data], [(1, 4), (0, 4), (0, 0)])

    def test_epg_uid_formula_determinism_and_range(self):
        import hashlib
        from app import pvr
        expect = max(1, int(hashlib.sha256("42:1700000000".encode()).hexdigest()[:8], 16) & 0x7FFFFFFF)
        self.assertEqual(pvr.epg_uid(42, self.T0), expect)
        self.assertEqual(pvr.epg_uid(42, self.T0), pvr.epg_uid(42, self.T0))
        self.assertNotEqual(pvr.epg_uid(42, self.T0), pvr.epg_uid(42, self.T0 + 3600))
        for uid in (pvr.epg_uid(1, 0), pvr.epg_uid(1_000_006_000, self.T0)):
            self.assertTrue(1 <= uid <= 2 ** 31 - 1, uid)

    def test_season_episode_table(self):
        from app import pvr
        for text, want in (("1.4", (1, 4)), (".4", (0, 4)), ("", (0, 0)), (None, (0, 0)),
                           ("2", (2, 0)), ("x.4", (0, 4)), ("1.x", (1, 0)), ("12.34", (12, 34))):
            self.assertEqual(pvr.season_episode(text), want, text)

    def test_window_validation_400s_are_json(self):
        self.stub_browser({})
        for query in ("?start=abc", "?end=abc", "?start=%d&end=%d" % (self.T0, self.T0),
                      "?start=%d&end=%d" % (self.T0 + 10, self.T0),
                      "?start=%d&end=%d" % (self.T0, self.T0 + 14 * 86400 + 1)):
            status, data, res = self.epg(query)
            self.assertEqual(status, 400, query)
            self.assertTrue(res.getheader("Content-Type", "").startswith("application/json"), query)
            self.assertIn("error", data, query)

    def test_exactly_14_days_is_allowed(self):
        self.stub_browser({})
        status, _data, _res = self.epg("?start=%d&end=%d" % (self.T0, self.T0 + 14 * 86400))
        self.assertEqual(status, 200)

    def test_channel_filter(self):
        self.stub_browser({1: [_prog(self.T0, self.T0 + 60, "One")], 2: [_prog(self.T0, self.T0 + 60, "Two")]})
        status, data, _res = self.epg("?channel=2&start=%d&end=%d" % (self.T0, self.T0 + 3600))
        self.assertEqual(status, 200)
        self.assertEqual([p["channel_uid"] for p in data], [2])
        status, data, _res = self.epg("?channel=abc")
        self.assertEqual(status, 400)

    def test_unknown_channel_uid_is_200_empty(self):
        self.stub_browser({1: [_prog(self.T0, self.T0 + 60, "One")]})
        status, data, _res = self.epg("?channel=424242&start=%d&end=%d" % (self.T0, self.T0 + 3600))
        self.assertEqual((status, data), (200, []))

    def test_game_channel_uid_filter_is_200_empty(self):
        self.store_game(6000)
        self.stub_browser({1: [_prog(self.T0, self.T0 + 60, "One")]})
        status, data, _res = self.epg("?channel=%d&start=%d&end=%d" % (1_000_006_000, self.T0, self.T0 + 3600))
        self.assertEqual((status, data), (200, []))

    def test_unknown_lineup_404(self):
        status, data, _res = self.request(
            "GET", "/pvr/v1/lineups/nope/epg?start=%d&end=%d" % (self.T0, self.T0 + 3600))
        self.assertEqual(status, 404)
        self.assertIn("error", data)

    def test_disabled_lineup_is_200_empty(self):
        self.stub_browser({1: [_prog(self.T0, self.T0 + 60, "One")]})
        self.mutate(lambda cfg: cfg["lineups"][0].update(enabled=False))
        status, data, _res = self.epg("?start=%d&end=%d" % (self.T0, self.T0 + 3600))
        self.assertEqual((status, data), (200, []))

    def test_defaults_omit_window_records_browser_call(self):
        calls = self.stub_browser({})
        import time as _time
        before = int(_time.time())
        status, _data, _res = self.epg("")
        after = int(_time.time())
        self.assertEqual(status, 200)
        [(lineup_id, start, stop)] = calls
        self.assertEqual(lineup_id, "main")
        self.assertTrue(before - 3 * 3600 - 5 <= start <= after - 3 * 3600 + 5, (before, start, after))
        self.assertEqual(stop - start, 3 * 86400)

    def test_start_only_defaults_end_three_days_later(self):
        calls = self.stub_browser({})
        status, _data, _res = self.epg("?start=%d" % self.T0)
        self.assertEqual(status, 200)
        self.assertEqual(calls, [("main", self.T0, self.T0 + 3 * 86400)])


# ---------------------------------------------------------------------------
# Task 3: inert recorder config block + capabilities

RECORDER_DEFAULT = {"enabled": False, "root": "", "max_gb": 0, "keep_days": 0,
                    "pad": {"pre": 60, "post": 120}}
COMPLETE_DRM = {"manifest_url": "https://prov.example/master.m3u8",
                "license_url": "https://prov.example/license",
                "license_type": "widevine", "license_headers": {"X-Key": "v"}}


class RecorderConfigTests(unittest.TestCase):
    def filled(self, cfg=None):
        return configmod.fill_defaults(cfg if cfg is not None else {})

    def test_default_block(self):
        self.assertEqual(self.filled()["recorder"], RECORDER_DEFAULT)
        self.assertEqual(configmod.default_config()["recorder"], RECORDER_DEFAULT)

    def test_partial_block_filled_unknown_keys_survive(self):
        cfg = self.filled({"recorder": {"root": "/rec", "future_key": 1, "pad": {"pre": 5}}})
        self.assertEqual(cfg["recorder"]["root"], "/rec")
        self.assertEqual(cfg["recorder"]["future_key"], 1)
        self.assertEqual(cfg["recorder"]["pad"], {"pre": 5, "post": 120})
        self.assertIs(cfg["recorder"]["enabled"], False)

    def test_non_object_block_replaced_by_fill_and_refused_by_validate(self):
        self.assertEqual(self.filled({"recorder": "x"})["recorder"], RECORDER_DEFAULT)
        cfg = self.filled()
        cfg["recorder"] = "x"
        with self.assertRaises(configmod.ConfigError) as cm:
            configmod.validate(cfg)
        self.assertIn("recorder must be an object", str(cm.exception))

    def test_validate_tolerates_a_missing_block(self):
        cfg = self.filled()
        del cfg["recorder"]
        configmod.validate(cfg)   # egress-style tolerance: a file that never mentioned it
        self.assertEqual(cfg["recorder"], RECORDER_DEFAULT)

    def test_no_secret_masking_round_trip(self):
        cfg = self.filled()
        cfg["recorder"].update({"enabled": True, "root": "/rec"})
        masked = configmod.mask(cfg)
        self.assertEqual(masked["recorder"], cfg["recorder"])   # nothing to mask, nothing masked
        self.assertEqual(configmod.unmask(masked, cfg)["recorder"], cfg["recorder"])


class PvrCapabilitiesTests(PvrChannelsCase):
    def capabilities(self):
        status, data, _res = self.request("GET", "/pvr/v1/capabilities")
        self.assertEqual(status, 200)
        return data

    def test_shape_exact_without_drm_data(self):
        self.assertEqual(self.capabilities(),
                         {"recorder": "none", "recordings": False, "timers": False, "drm": False})

    def test_recorder_block_stays_inert(self):
        self.mutate(lambda cfg: cfg["recorder"].update(enabled=True, root="/rec", max_gb=100))
        self.assertEqual(self.capabilities(),
                         {"recorder": "none", "recordings": False, "timers": False, "drm": False})

    def test_recorder_block_round_trips_through_the_store(self):
        self.mutate(lambda cfg: cfg["recorder"].update(root="/rec", future_key="keep"))
        stored = self.store.get()["recorder"]
        self.assertEqual((stored["root"], stored["future_key"]), ("/rec", "keep"))
        _status, masked, _res = self.request("GET", "/api/config")
        self.assertEqual(masked["recorder"], stored)

    def add_fc_provider_with_catalog(self, streams):
        def seed(cfg):
            provider = configmod.default_provider()
            line = configmod.default_line()
            line["id"] = "l1"
            provider.update({"id": "fc1", "name": "FC", "type": "fastchannels",
                             "server": "https://fc.example", "lines": [line]})
            if not any(p.get("id") == "fc1" for p in cfg["providers"]):
                cfg["providers"].append(provider)
        self.mutate(seed)
        cache = os.path.join(self.store.data_dir, "cache")
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, "catalog-fc1.json"), "w", encoding="utf-8") as f:
            json.dump({"streams": streams}, f)
        self.app.catalogs.invalidate("fc1")

    def test_drm_true_only_with_complete_catalog_data(self):
        # Bridge-clear today: a bridged stream with no DRM data never flips the capability.
        self.add_fc_provider_with_catalog([{"stream_id": "9", "url": "https://bridge.example/x.m3u8",
                                            "fc_tvg": "1"}])
        self.assertIs(self.capabilities()["drm"], False)
        # Manifest + license + explicit widevine type, as a fixture: Option 1 data-driven true.
        self.add_fc_provider_with_catalog([{"stream_id": "9", "drm": dict(COMPLETE_DRM)}])
        self.assertIs(self.capabilities()["drm"], True)


class PvrPureCapabilitiesTests(unittest.TestCase):
    def caps(self, providers, catalogs):
        from app import pvr
        return pvr.capabilities({"providers": providers, "lineups": []}, catalogs=catalogs)

    def fake_catalogs(self, streams_by_provider):
        class Fake:
            def get(self, pid):
                streams = streams_by_provider.get(pid)
                if streams is None:
                    return None
                return {"by_id": {str(s["stream_id"]): s for s in streams}}
        return Fake()

    def test_complete_only_counts_for_enabled_fastchannels(self):
        complete = [{"stream_id": "9", "drm": dict(COMPLETE_DRM)}]
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        self.assertTrue(self.caps(fc_on, self.fake_catalogs({"fc1": complete}))["drm"])
        self.assertFalse(self.caps([dict(fc_on[0], enabled=False)],
                                   self.fake_catalogs({"fc1": complete}))["drm"])
        self.assertFalse(self.caps([{"id": "p1", "type": "xtream", "enabled": True}],
                                   self.fake_catalogs({"p1": complete}))["drm"])

    def test_incomplete_data_never_counts_no_type_invented(self):
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        variants = [
            {"manifest_url": COMPLETE_DRM["manifest_url"]},
            {"license_url": COMPLETE_DRM["license_url"], "license_type": "widevine"},
            {"manifest_url": COMPLETE_DRM["manifest_url"], "license_url": COMPLETE_DRM["license_url"]},
            {**COMPLETE_DRM, "license_type": "mystery"},
            {**COMPLETE_DRM, "license_type": ""},
        ]
        for drm in variants:
            streams = [{"stream_id": "9", "drm": drm}]
            self.assertFalse(self.caps(fc_on, self.fake_catalogs({"fc1": streams}))["drm"], drm)

    def test_top_level_drm_keys_count(self):
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        streams = [{"stream_id": "9", "drm_manifest_url": COMPLETE_DRM["manifest_url"],
                    "license_url": COMPLETE_DRM["license_url"], "license_type": "fairplay"}]
        self.assertTrue(self.caps(fc_on, self.fake_catalogs({"fc1": streams}))["drm"])


if __name__ == "__main__":
    unittest.main()
