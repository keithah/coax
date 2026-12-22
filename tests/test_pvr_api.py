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
from app.providers import fastchannels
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
                     "lineup_direct_hls", "_hls_main_url", "_channel_hls_served", "games", "carries_games"):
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

    def add_fc_channel_ref(self):
        """A channel whose main ref is fc1 stream 9 (the DRM fixture stream), served by lineup main."""
        ch = _channel(3, "FC One", number="3", streams=[{"provider": "fc1", "stream_id": "9"}])

        def seed(cfg):
            cfg["channels"].append(ch)
            cfg["lineups"][0]["channels"].append(3)
        self.mutate(seed)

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

    def resolve_fc(self, **entry):
        """What fastchannels.resolve stored for stream 9, and the catalog a refresh makes of it."""
        entry = dict(FC_ENTRY, **entry)
        with fastchannels.state_lock("fc1"):
            fastchannels.save_state("fc1", dict(fastchannels.load_state("fc1"), resolved={"9": entry}))
        self.add_fc_provider_with_catalog([{"stream_id": "9", "fc_state": "DRM via bridge",
                                            "drm": fastchannels._catalog_drm("https://fc.example", entry)}])

    def bridge_fc(self):
        with fastchannels.state_lock("fc1"):
            fastchannels.save_state("fc1", dict(fastchannels.load_state("fc1"), bridged={"9": "https://bridge.example/9.m3u8"},
                                                bridge_lines={"9": "bridge"}))
        fastchannels.forget_bridged("fc1")
        self.addCleanup(fastchannels.forget_bridged, "fc1")
        line = dict(configmod.default_line(), id="bridge", server="https://bridge.example")
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1")["lines"].append(line))

    def store_game(self, number=6000, streams=None):
        now = int(__import__("time").time())
        assignment = {"game_key": "espn:1", "from": now - 3600, "end": now + 3 * 3600, "by": "league",
                      "name": "Home v Away", "logo": "", "league": {"key": "l/epl", "name": "Premier League"},
                      "sport": "Soccer", "teams": [], "start": now + 3600, "stop": None,
                      "parts": [{"key": "espn:1", "title": "", "start": now + 3600, "stop": None}],
                      "streams": streams or [{"provider": "p1", "stream_id": "11"}], "channel_id": 900000000}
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
        self.assertEqual(set(one), {"uid", "number", "name", "logo", "group", "groups", "stream_url", "stream", "streams"})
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

    def test_provider_sort_order_matches_m3u(self):
        # M5: a provider-sorted lineup numbers channels by the provider's own num (_pnum,
        # injected by the handler like lineup_m3u), so PVR channel order must match the M3U's.
        cache = os.path.join(self.store.data_dir, "cache")
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, "catalog-p1.json"), "w", encoding="utf-8") as f:
            json.dump({"streams": [{"stream_id": "1", "name": "Example HD", "num": "20"},
                                   {"stream_id": "2", "name": "Second", "num": "10"}]}, f)
        self.app.catalogs.invalidate("p1")
        # The harness stub output.m3u ignores sort/_pnum; graft the real renderer (the same
        # pattern PvrCase uses for numbered) so the HTTP M3U side is the production shape.
        stub_output = self.stubs["app.guide.output"]
        stub_output.m3u = real_output.m3u
        stub_output.direct_url = real_output.direct_url
        self.mutate(lambda cfg: cfg["lineups"][0].update(sort="provider"))
        status, data = self.channels()
        self.assertEqual(status, 200)
        pvr_order = [c["uid"] for c in data]          # provider num 10 (uid 2) before 20 (uid 1)
        self.assertEqual(pvr_order, [2, 1])
        status, m3u, _res = self.request("GET", "/output/m3u/main.m3u")
        self.assertEqual(status, 200)
        m3u_ids = [line.split('channel-id="coax-')[1].split('"')[0]
                   for line in m3u.decode("utf-8").splitlines() if 'channel-id="coax-' in line]
        self.assertEqual([str(u) for u in pvr_order], m3u_ids)

    def test_kodi_output_off_serves_no_lineups_or_channels_or_epg(self):
        self.mutate(lambda cfg: cfg["kodi"].update(enabled=False))
        status, data, _res = self.request("GET", "/pvr/v1/lineups")
        self.assertEqual((status, data), (200, []))
        status, data = self.channels()
        self.assertEqual((status, data), (200, []))
        now = int(__import__("time").time())
        status, data, _res = self.request("GET", "/pvr/v1/lineups/main/epg?start=%d&end=%d" % (now, now + 3600))
        self.assertEqual((status, data), (200, []))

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
        # I1 update: this used to pin uid 1000006000 as empty, but game channels now get EPG
        # from xmltv.game_entries (see test_game_epg_from_game_entries). A game-range uid with
        # no game channel in the lineup (6001 here; only 6000 is stored) is still 200 [].
        self.store_game(6000)
        self.stub_browser({1: [_prog(self.T0, self.T0 + 60, "One")]})
        status, data, _res = self.epg("?channel=%d&start=%d&end=%d" % (1_000_006_001, self.T0, self.T0 + 3600))
        self.assertEqual((status, data), (200, []))

    def test_game_epg_from_game_entries(self):
        # I1: game channels are not Browser.programmes rows, so their EPG comes from
        # xmltv.game_entries elements merged into the PVR EPG under the game uid.
        import time as _time
        import xml.etree.ElementTree as ET
        self.store_game(6000)
        self.stub_browser({1: [_prog(self.T0, self.T0 + 60, "One")]})
        now = int(_time.time())
        elem = ET.Element("programme", {
            "start": _time.strftime("%Y%m%d%H%M%S +0000", _time.gmtime(now - 600)),
            "stop": _time.strftime("%Y%m%d%H%M%S +0000", _time.gmtime(now + 3600)),
            "channel": "coax-game-6000"})
        ET.SubElement(elem, "title").text = "Home v Away"
        ET.SubElement(elem, "sub-title").text = "Premier League"
        ET.SubElement(elem, "desc").text = "Home v Away, Premier League."
        self.stubs["app.guide.xmltv"].game_entries = lambda cfg, lid, now=None: ([], [elem])
        status, data, _res = self.epg("?channel=%d" % (1_000_006_000,))
        self.assertEqual(status, 200)
        self.assertEqual(len(data), 1)
        game = data[0]
        self.assertEqual(game["channel_uid"], 1_000_006_000)
        self.assertEqual((game["title"], game["subtitle"], game["plot"]),
                         ("Home v Away", "Premier League", "Home v Away, Premier League."))
        self.assertEqual((game["season"], game["episode"], game["year"]), (0, 0, 0))
        self.assertEqual((game["start"], game["end"]), (now - 600, now + 3600))
        # channel= omitted includes the game alongside ordinary channels.
        status, data, _res = self.epg("?start=%d&end=%d" % (now - 7200, now + 86400))
        self.assertEqual(status, 200)
        self.assertIn(1_000_006_000, [p["channel_uid"] for p in data])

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


class PvrPureGameEpgTests(unittest.TestCase):
    """I1 pure: pvr.epg merges xmltv.game_entries programmes for game uids in-window."""

    T0 = 1_700_000_000

    def _game_elem(self, number, start, stop, title):
        import time as _time
        import xml.etree.ElementTree as ET
        elem = ET.Element("programme", {
            "start": _time.strftime("%Y%m%d%H%M%S +0000", _time.gmtime(start)),
            "stop": _time.strftime("%Y%m%d%H%M%S +0000", _time.gmtime(stop)),
            "channel": "coax-game-%d" % number})
        ET.SubElement(elem, "title").text = title
        ET.SubElement(elem, "sub-title").text = "League"
        ET.SubElement(elem, "desc").text = "About the game"
        num = ET.SubElement(elem, "episode-num", {"system": "coax"})
        num.text = "episode/espn:1"
        return elem

    def _fake_output(self):
        normal = {"id": 1, "uuid": "u1", "name": "One", "streams": []}
        game = {"id": "900000000", "game_number": 6000, "uuid": "game-6000", "name": "Game",
                "streams": []}
        return types.SimpleNamespace(
            numbered=lambda cfg, lid: [(normal, "1", "One"), (game, "6000", "Game")],
            is_game=lambda ch: "game_number" in ch,
            tvg_id=lambda ch: "coax-game-%d" % ch["game_number"] if "game_number" in ch
            else "coax-%s" % ch["id"],
        )

    def test_game_records_merged_in_window_only(self):
        from app import pvr
        T0 = self.T0
        elems = [self._game_elem(6000, T0, T0 + 3600, "Home v Away"),
                 self._game_elem(6000, T0 + 90000, T0 + 93600, "Later Game"),   # outside window
                 self._game_elem(6001, T0, T0 + 3600, "Not In Lineup")]        # no such row
        programmes = {1: [_prog(T0, T0 + 3600, "News", "Morning", "The news", "1.4")]}
        out = pvr.epg({}, "main", programmes, output=self._fake_output(),
                      start=T0, end=T0 + 86400,
                      game_entries=lambda cfg, lid, now=None: ([], elems))
        self.assertEqual([p["channel_uid"] for p in out], [1, 1_000_006_000])
        game = out[1]
        self.assertEqual((game["title"], game["subtitle"], game["plot"]),
                         ("Home v Away", "League", "About the game"))
        self.assertEqual((game["start"], game["end"]), (T0, T0 + 3600))
        self.assertEqual(game["epg_uid"], pvr.epg_uid(1_000_006_000, T0))
        self.assertEqual((game["season"], game["episode"], game["year"]), (0, 0, 0))

    def test_game_uid_filter_returns_only_that_game(self):
        from app import pvr
        T0 = self.T0
        elems = [self._game_elem(6000, T0, T0 + 3600, "Home v Away")]
        out = pvr.epg({}, "main", {1: [_prog(T0, T0 + 60, "One")]},
                      only_uid=1_000_006_000, output=self._fake_output(),
                      start=T0, end=T0 + 86400,
                      game_entries=lambda cfg, lid, now=None: ([], elems))
        self.assertEqual([p["channel_uid"] for p in out], [1_000_006_000])
        out = pvr.epg({}, "main", {}, only_uid=424242, output=self._fake_output(),
                      start=T0, end=T0 + 86400,
                      game_entries=lambda cfg, lid, now=None: ([], elems))
        self.assertEqual(out, [])

    def test_no_game_rows_never_calls_game_entries(self):
        from app import pvr
        normal = {"id": 1, "uuid": "u1", "name": "One", "streams": []}
        fake = types.SimpleNamespace(
            numbered=lambda cfg, lid: [(normal, "1", "One")],
            is_game=lambda ch: "game_number" in ch,
            tvg_id=lambda ch: "coax-%s" % ch["id"],
        )

        def boom(cfg, lid, now=None):
            raise AssertionError("game_entries must not be called without game rows")

        out = pvr.epg({}, "main", {1: [_prog(self.T0, self.T0 + 60, "One")]},
                      output=fake, start=self.T0, end=self.T0 + 3600,
                      game_entries=boom)
        self.assertEqual([p["channel_uid"] for p in out], [1])


# ---------------------------------------------------------------------------
# Task 3: inert recorder config block + capabilities

RECORDER_DEFAULT = {"enabled": False, "root": "", "max_gb": 0, "keep_days": 0,
                    "pad": {"pre": 60, "post": 120}}
# A FastChannels state "resolved" entry of a Widevine channel, and what a channel with a FairPlay variant has beside it.
FC_ENTRY = {"play_url": "/play/9.m3u8", "xmltv_id": "", "preview_url": "https://prov.example/master.m3u8",
            "license_url": "https://fc.example/play/9/license", "license_type": "widevine",
            "license_headers": {"X-Key": "v"}}
FAIRPLAY = {"server_certificate": "Q0VSVA==", "server_certificate_url": "https://lic.example/cert",
            "content_id": "asset-1", "req_data": "UkVR", "wrapper": "cbcs", "unwrapper": "custom",
            "unwrapper_params": {"path_data": "cGF0aA=="}}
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

    def test_drm_true_only_with_complete_catalog_data(self):
        # Bridge-clear today: a bridged stream with no DRM data never flips the capability.
        self.add_fc_provider_with_catalog([{"stream_id": "9", "url": "https://bridge.example/x.m3u8",
                                            "fc_tvg": "1"}])
        self.assertIs(self.capabilities()["drm"], False)
        # Manifest + license + explicit widevine type, as a fixture: Option 1 data-driven true.
        # The stream must also be referenced by a channel (see
        # test_catalog_only_stream_does_not_set_drm): the capability counts what
        # stream_desc would emit for a real channel, not catalog-wide data.
        self.add_fc_provider_with_catalog([{"stream_id": "9", "drm": dict(COMPLETE_DRM)}])
        self.add_fc_channel_ref()
        self.assertIs(self.capabilities()["drm"], True)

    def test_drm_true_for_xtream_provider_with_complete_data(self):
        # M1: an Xtream provider's complete DRM catalog data flips the capability too,
        # matching stream_desc emission (any provider, not only FastChannels) -- for a
        # channel referencing that stream.
        self.assertIs(self.capabilities()["drm"], False)
        cache = os.path.join(self.store.data_dir, "cache")
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, "catalog-p1.json"), "w", encoding="utf-8") as f:
            json.dump({"streams": [{"stream_id": "9", "drm": dict(COMPLETE_DRM)}]}, f)
        self.app.catalogs.invalidate("p1")
        self.assertIs(self.capabilities()["drm"], False)   # catalog-only: no channel refs stream 9
        # A channel on p1 stream 9 makes the merged stream complete, like stream_desc.
        ch = _channel(5, "Xtream DRM", streams=[{"provider": "p1", "stream_id": "9"}])

        def seed5(cfg):
            cfg["channels"].append(ch)
            cfg["lineups"][0]["channels"].append(5)
        self.mutate(seed5)
        self.assertIs(self.capabilities()["drm"], True)

    def test_game_channel_drm_sets_the_capability(self):
        # A game channel is offered by channels() but lives in sports-channels.json, never in cfg["channels"]:
        # a complete DRM descriptor it hands to Kodi still has to show in the capability.
        self.add_fc_provider_with_catalog([{"stream_id": "9", "drm": dict(COMPLETE_DRM)}])
        self.store_game(6000, streams=[{"provider": "fc1", "stream_id": "9"}])
        self.assertIs(self.capabilities()["drm"], True)

    def test_a_game_channel_no_enabled_lineup_carries_does_not(self):
        # A Gracenote-only lineup lists no game channel, so nothing is offered and the capability stays false.
        self.add_fc_provider_with_catalog([{"stream_id": "9", "drm": dict(COMPLETE_DRM)}])
        self.store_game(6000, streams=[{"provider": "fc1", "stream_id": "9"}])
        self.mutate(lambda cfg: cfg["lineups"][0].update(guide="gracenote"))
        self.assertIs(self.capabilities()["drm"], False)

    def test_kodi_output_off_reports_no_drm_capability(self):
        self.add_fc_provider_with_catalog([{"stream_id": "9", "drm": dict(COMPLETE_DRM)}])
        self.add_fc_channel_ref()
        self.assertIs(self.capabilities()["drm"], True)
        self.mutate(lambda cfg: cfg["kodi"].update(enabled=False))
        self.assertIs(self.capabilities()["drm"], False)

    def test_catalog_only_stream_does_not_set_drm(self):
        # P3: a complete-DRM stream in a provider catalog that NO channel references
        # must not flip the capability (the old catalog-wide scan did). Referencing
        # it from a channel's main ref flips it again (channel-ref merged phases).
        self.add_fc_provider_with_catalog([{"stream_id": "9", "drm": dict(COMPLETE_DRM)}])
        self.assertIs(self.capabilities()["drm"], False)
        self.add_fc_channel_ref()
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

    def _channel_ref_caps(self, providers, streams_by_provider, ch):
        from app import pvr
        cfg = {"providers": providers, "channels": [ch],
               "lineups": [{"id": "main", "enabled": True, "channels": [ch["id"]]}]}
        return pvr.capabilities(cfg, catalogs=self.fake_catalogs(streams_by_provider))["drm"]

    def test_complete_counts_for_any_enabled_provider(self):
        # M1/P3: stream_desc emits DRM for any provider's complete catalog stream when a
        # channel's main ref points at it, so the capability counts any enabled provider
        # -- not only FastChannels -- through the channel-ref merged stream. The known-type
        # predicate is the same _complete_drm map (fairplay without a certificate does not count).
        complete = [{"stream_id": "9", "drm": dict(COMPLETE_DRM)}]
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        fc_ch = {"id": 1, "uuid": "u1", "streams": [{"provider": "fc1", "stream_id": "9"}]}
        self.assertTrue(self._channel_ref_caps(fc_on, {"fc1": complete}, fc_ch))
        self.assertFalse(self._channel_ref_caps([dict(fc_on[0], enabled=False)],
                                                {"fc1": complete}, fc_ch))
        xtream_on = [{"id": "p1", "type": "xtream", "enabled": True}]
        xt_ch = {"id": 1, "uuid": "u1", "streams": [{"provider": "p1", "stream_id": "9"}]}
        self.assertTrue(self._channel_ref_caps(xtream_on, {"p1": complete}, xt_ch))
        self.assertFalse(self._channel_ref_caps([dict(xtream_on[0], enabled=False)],
                                                {"p1": complete}, xt_ch))
        fairplay = [{"stream_id": "9", "drm": {**COMPLETE_DRM, "license_type": "fairplay"}}]
        self.assertFalse(self._channel_ref_caps(xtream_on, {"p1": fairplay}, xt_ch))

    def test_unserved_or_disabled_channel_does_not_set_drm(self):
        # The capability describes what Kodi is offered: a complete-DRM channel in no
        # enabled lineup (or disabled itself) is never offered, so it must not flip drm.
        from app import pvr
        complete = [{"stream_id": "9", "drm": dict(COMPLETE_DRM)}]
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        ch = {"id": 1, "uuid": "u1", "enabled": True,
              "streams": [{"provider": "fc1", "stream_id": "9"}]}
        cats = self.fake_catalogs({"fc1": complete})
        unserved = {"providers": fc_on, "channels": [ch], "lineups": []}
        self.assertFalse(pvr.capabilities(unserved, catalogs=cats)["drm"])
        off_lineup = {"providers": fc_on, "channels": [ch],
                      "lineups": [{"id": "main", "enabled": False, "channels": [1]}]}
        self.assertFalse(pvr.capabilities(off_lineup, catalogs=cats)["drm"])
        off_channel = {"providers": fc_on, "channels": [dict(ch, enabled=False)],
                       "lineups": [{"id": "main", "enabled": True, "channels": [1]}]}
        self.assertFalse(pvr.capabilities(off_channel, catalogs=cats)["drm"])

    def test_uuid_less_channel_does_not_set_drm(self):
        # channels() offers rows from output.listed_channels, which drops uuid-less
        # channels: a complete stream only such a channel references is never offered
        # with a drm block, so it must not flip the capability.
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        complete = [{"stream_id": "9", "drm": dict(COMPLETE_DRM)}]
        ch = {"id": 1, "streams": [{"provider": "fc1", "stream_id": "9"}]}   # no uuid
        self.assertFalse(self._channel_ref_caps(fc_on, {"fc1": complete}, ch))

    def test_catalog_only_unused_stream_does_not_set_drm(self):
        # P3: the catalog-wide phase-2 scan is gone. A complete-DRM stream in an enabled
        # provider's catalog that no channel references (the caps() helper's cfg has no
        # channels at all) must not flip the capability; point a channel at it and the
        # channel-ref merged phase flips it again.
        complete = [{"stream_id": "9", "drm": dict(COMPLETE_DRM)}]
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        self.assertFalse(self.caps(fc_on, self.fake_catalogs({"fc1": complete}))["drm"])
        xtream_on = [{"id": "p1", "type": "xtream", "enabled": True}]
        self.assertFalse(self.caps(xtream_on, self.fake_catalogs({"p1": complete}))["drm"])
        ch = {"id": 1, "uuid": "u1", "streams": [{"provider": "fc1", "stream_id": "9"}]}
        self.assertTrue(self._channel_ref_caps(fc_on, {"fc1": complete}, ch))

    def test_incomplete_data_never_counts_no_type_invented(self):
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        ch = {"id": 1, "uuid": "u1", "streams": [{"provider": "fc1", "stream_id": "9"}]}
        variants = [
            {"manifest_url": COMPLETE_DRM["manifest_url"]},
            {"license_url": COMPLETE_DRM["license_url"], "license_type": "widevine"},
            {"manifest_url": COMPLETE_DRM["manifest_url"], "license_url": COMPLETE_DRM["license_url"]},
            {**COMPLETE_DRM, "license_type": "mystery"},
            {**COMPLETE_DRM, "license_type": ""},
        ]
        for drm in variants:
            streams = [{"stream_id": "9", "drm": drm}]
            self.assertFalse(self._channel_ref_caps(fc_on, {"fc1": streams}, ch), drm)

    def test_top_level_drm_keys_count(self):
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        ch = {"id": 1, "uuid": "u1", "streams": [{"provider": "fc1", "stream_id": "9"}]}
        streams = [{"stream_id": "9", "drm_manifest_url": COMPLETE_DRM["manifest_url"],
                    "license_url": COMPLETE_DRM["license_url"], "license_type": "widevine"}]
        self.assertTrue(self._channel_ref_caps(fc_on, {"fc1": streams}, ch))
        # FairPlay counts only with its certificate.
        streams[0]["license_type"] = "fairplay"
        self.assertFalse(self._channel_ref_caps(fc_on, {"fc1": streams}, ch))
        streams[0]["server_certificate_url"] = "https://lic.example/cert"
        self.assertTrue(self._channel_ref_caps(fc_on, {"fc1": streams}, ch))

    def test_partial_catalog_drm_blocked_ref_completion_does_not_count(self):
        # The merge stream_desc emits with fills a catalog stream's missing fields from
        # the ref, but a partial catalog drm{} blocks the ref's complete drm{} wholesale
        # copy — so that channel emits no DRM, and a lookup-free ref-only merge must not
        # flip the capability past it. Capabilities count exactly what is emitted.
        from app import pvr
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        partial = [{"stream_id": "9", "drm": {"manifest_url": COMPLETE_DRM["manifest_url"]}}]
        ch = {"id": 1, "uuid": "u1", "streams": [{"provider": "fc1", "stream_id": "9",
                                                   "drm": dict(COMPLETE_DRM)}]}
        cfg = {"providers": fc_on, "channels": [ch],
               "lineups": [{"id": "main", "enabled": True, "channels": [1]}]}
        desc = pvr.stream_desc(cfg, "main", ch, "http://coax:7780",
                               catalog_lookup=lambda pid, sid: partial[0], direct_hls=False)
        self.assertNotIn("drm", desc)
        self.assertFalse(pvr.capabilities(cfg, catalogs=self.fake_catalogs({"fc1": partial}))["drm"])

    def test_ref_only_complete_drm_counts(self):
        # stream_desc merges the channel's main ref DRM fields over its catalog stream, so a
        # completion that exists only in the merged view (catalog incomplete, ref carries the
        # missing type) must flip capabilities too -- the same predicate, the same merge.
        from app import pvr
        fc_on = [{"id": "fc1", "type": "fastchannels", "enabled": True}]
        incomplete = [{"stream_id": "9", "manifest_url": COMPLETE_DRM["manifest_url"],
                       "license_url": COMPLETE_DRM["license_url"]}]
        ch = {"id": 1, "uuid": "u1", "streams": [{"provider": "fc1", "stream_id": "9",
                                                  "drm_type": "widevine"}]}
        cfg = {"providers": fc_on, "channels": [ch],
               "lineups": [{"id": "main", "enabled": True, "channels": [1]}]}
        # The catalog alone is incomplete: no capability (and, after P3, a complete
        # unreferenced catalog stream would not flip it either).
        self.assertFalse(self.caps(fc_on, self.fake_catalogs({"fc1": incomplete}))["drm"])
        # Merged with the ref's drm_type it completes, for both caps and stream_desc.
        self.assertTrue(pvr.capabilities(cfg, catalogs=self.fake_catalogs({"fc1": incomplete}))["drm"])
        desc = pvr.stream_desc(cfg, "main", ch, "http://coax:7780",
                               catalog_lookup=lambda pid, sid: incomplete[0], direct_hls=False)
        self.assertEqual(desc["kind"], "hls")
        self.assertIn("drm", desc)
        # Dormant otherwise: without the ref's drm_type nothing counts.
        ch_plain = {"id": 1, "uuid": "u1", "streams": [{"provider": "fc1", "stream_id": "9"}]}
        cfg_plain = {"providers": fc_on, "channels": [ch_plain],
                     "lineups": [{"id": "main", "enabled": True, "channels": [1]}]}
        self.assertFalse(pvr.capabilities(cfg_plain,
                                          catalogs=self.fake_catalogs({"fc1": incomplete}))["drm"])


# ---------------------------------------------------------------------------
# Task 4: stream-kind selection (TS default / coax HLS master / DRM-direct gated on data)

class PvrStreamDescTests(unittest.TestCase):
    CFG = {"server": {"base_url": "http://coax:7780"},
           "providers": [{"id": "p1", "type": "xtream", "enabled": True},
                         {"id": "hd1", "type": "hdhomerun", "enabled": True},
                         {"id": "fc1", "type": "fastchannels", "enabled": True},
                         {"id": "offp", "type": "fastchannels", "enabled": False}]}

    def desc(self, ch, catalog=None, direct_hls=False):
        from app import pvr
        lookup = (lambda pid, sid: (catalog or {}).get((pid, sid))) if catalog is not None else None
        return pvr.stream_desc(self.CFG, "main", ch, "http://coax:7780",
                               catalog_lookup=lookup, direct_hls=direct_hls)

    def ch(self, streams, uuid="u1"):
        return {"id": 1, "uuid": uuid, "name": "One", "streams": streams}

    def test_ts_default(self):
        d = self.desc(self.ch([{"provider": "p1", "stream_id": "1"}]), catalog={})
        self.assertEqual(d, {"kind": "ts", "url": "http://coax:7780/stream/u1.ts", "is_realtime": True})

    def test_direct_hls_lineup_gets_coax_master(self):
        d = self.desc(self.ch([{"provider": "p1", "stream_id": "1"}]), catalog={}, direct_hls=True)
        self.assertEqual(d, {"kind": "hls", "url": "http://coax:7780/stream/u1.m3u8", "is_realtime": True})

    def test_complete_drm_emits_provider_manifest_verbatim(self):
        catalog = {("fc1", "9"): {"stream_id": "9", "headers": {"X-H": "1"},
                                  "drm": {**COMPLETE_DRM, "priority": 2, "use_http_get": True,
                                          "force_single_session": False}}}
        d = self.desc(self.ch([{"provider": "fc1", "stream_id": "9"}]), catalog=catalog)
        self.assertEqual(d["kind"], "hls")
        self.assertEqual(d["url"], COMPLETE_DRM["manifest_url"])
        self.assertIs(d["is_realtime"], True)
        self.assertEqual(d["drm"], {"type": "widevine", "key_system": "com.widevine.alpha",
                                    "license_url": COMPLETE_DRM["license_url"],
                                    "license_headers": {"X-Key": "v"}, "use_http_get": True,
                                    "priority": 2, "force_single_session": False})
        self.assertEqual(d["headers"], {"X-H": "1"})

    def test_dash_manifest_emits_kind_dash(self):
        for drm in ({**COMPLETE_DRM, "manifest_kind": "dash"},
                    {**COMPLETE_DRM, "manifest_url": "https://prov.example/x.mpd"}):
            catalog = {("fc1", "9"): {"stream_id": "9", "drm": drm}}
            d = self.desc(self.ch([{"provider": "fc1", "stream_id": "9"}]), catalog=catalog)
            self.assertEqual(d["kind"], "dash")
            self.assertEqual(d["drm"]["type"], "widevine")

    def test_fairplay_with_a_certificate_emits_the_avplayer_fields(self):
        fields = {"server_certificate_url": "https://lic.example/cert", "content_id": "asset-1",
                  "req_data": "UkVR", "wrapper": "cbcs", "unwrapper": "custom",
                  "unwrapper_params": {"path_data": "cGF0aA=="}}
        want = {"type": "fairplay", "key_system": "com.apple.fps", "license_url": COMPLETE_DRM["license_url"],
                "license_headers": {"X-Key": "v"}, **fields}
        drm = {**COMPLETE_DRM, "license_type": "fairplay"}
        in_catalog = self.desc(self.ch([{"provider": "fc1", "stream_id": "9"}]),
                               catalog={("fc1", "9"): {"stream_id": "9", "drm": {**drm, **fields}}})
        on_the_ref = self.desc(self.ch([{"provider": "fc1", "stream_id": "9", **fields}]),
                               catalog={("fc1", "9"): {"stream_id": "9", "drm": drm}})
        for d in (in_catalog, on_the_ref):
            self.assertEqual((d["kind"], d["url"]), ("hls", COMPLETE_DRM["manifest_url"]))
            self.assertEqual(d["drm"], want)

    def test_fairplay_without_a_certificate_falls_back_to_bridge_clear_ts(self):
        # AVPlayer needs the certificate: incomplete FairPlay data plays the bridge-clear TS (no drm block).
        catalog = {("fc1", "9"): {"stream_id": "9",
                                   "drm": {**COMPLETE_DRM, "license_type": "fairplay"}}}
        d = self.desc(self.ch([{"provider": "fc1", "stream_id": "9"}]), catalog=catalog)
        self.assertEqual(d, {"kind": "ts", "url": "http://coax:7780/stream/u1.ts",
                             "is_realtime": True})
        self.assertNotIn("drm", d)

    def test_playready_and_clearkey_are_emittable_known_types(self):
        # The emittable set matching the addon translator: widevine/playready/clearkey.
        for kind, key_system in (("playready", "com.microsoft.playready"),
                                 ("clearkey", "org.w3.clearkey")):
            catalog = {("fc1", "9"): {"stream_id": "9",
                                       "drm": {**COMPLETE_DRM, "license_type": kind}}}
            d = self.desc(self.ch([{"provider": "fc1", "stream_id": "9"}]), catalog=catalog)
            self.assertEqual(d["kind"], "hls", kind)
            self.assertEqual(d["drm"]["type"], kind)
            self.assertEqual(d["drm"]["key_system"], key_system, kind)

    def test_complete_drm_beats_direct_hls(self):
        catalog = {("fc1", "9"): {"stream_id": "9", "drm": dict(COMPLETE_DRM)}}
        d = self.desc(self.ch([{"provider": "fc1", "stream_id": "9"}]), catalog=catalog, direct_hls=True)
        self.assertEqual(d["url"], COMPLETE_DRM["manifest_url"])
        self.assertIn("drm", d)

    def test_drm_branch_off_falls_back_to_ts(self):
        from app import pvr
        catalog = {("fc1", "9"): {"stream_id": "9", "drm": dict(COMPLETE_DRM)}}
        with mock.patch.object(pvr, "D_A1_APPROVED", False):
            d = self.desc(self.ch([{"provider": "fc1", "stream_id": "9"}]), catalog=catalog)
        self.assertEqual(d, {"kind": "ts", "url": "http://coax:7780/stream/u1.ts", "is_realtime": True})

    def test_incomplete_drm_never_emits(self):
        variants = [
            {"url": "https://bridge.example/x.m3u8", "format": "hls", "fc_tvg": "1"},
            {"drm": {"manifest_url": COMPLETE_DRM["manifest_url"], "license_url": COMPLETE_DRM["license_url"]}},
            {"drm": {**COMPLETE_DRM, "license_type": "mystery"}},
            {"drm": {"license_url": COMPLETE_DRM["license_url"], "license_type": "widevine"}},
        ]
        for stream in variants:
            d = self.desc(self.ch([{"provider": "fc1", "stream_id": "9"}]),
                          catalog={("fc1", "9"): {"stream_id": "9", **stream}})
            self.assertEqual(d["kind"], "ts", stream)
            self.assertNotIn("drm", d, stream)

    def test_first_non_disabled_ref_on_enabled_provider_wins(self):
        catalog = {("fc1", "9"): {"stream_id": "9", "drm": dict(COMPLETE_DRM)},
                   ("offp", "9"): {"stream_id": "9", "drm": dict(COMPLETE_DRM)}}
        ch = self.ch([{"provider": "fc1", "stream_id": "9", "disabled": True},
                      {"provider": "p1", "stream_id": "1"}])
        self.assertEqual(self.desc(ch, catalog=catalog)["kind"], "ts")
        ch = self.ch([{"provider": "offp", "stream_id": "9"}, {"provider": "fc1", "stream_id": "9"}])
        self.assertEqual(self.desc(ch, catalog=catalog)["url"], COMPLETE_DRM["manifest_url"])

    def test_ref_only_drm_type_completes(self):
        # M2: _complete_drm accepts a top-level drm_type on the catalog stream, so a ref
        # carrying drm_type alone (catalog has manifest+license, no type anywhere) completes.
        catalog = {("fc1", "9"): {"stream_id": "9", "drm_manifest_url": COMPLETE_DRM["manifest_url"],
                                   "license_url": COMPLETE_DRM["license_url"]}}
        ch = self.ch([{"provider": "fc1", "stream_id": "9", "drm_type": "widevine"}])
        d = self.desc(ch, catalog=catalog)
        self.assertEqual(d["kind"], "hls")
        self.assertEqual(d["drm"]["type"], "widevine")
        self.assertEqual(d["drm"]["key_system"], "com.widevine.alpha")
        # Without the ref's drm_type the same catalog stream stays incomplete -> TS fallback.
        ch = self.ch([{"provider": "fc1", "stream_id": "9"}])
        self.assertEqual(self.desc(ch, catalog=catalog)["kind"], "ts")

    def test_ref_carried_drm_data_counts(self):
        ch = self.ch([{"provider": "fc1", "stream_id": "9", "drm": dict(COMPLETE_DRM)}])
        self.assertEqual(self.desc(ch, catalog={})["url"], COMPLETE_DRM["manifest_url"])

    def test_hdhr_main_and_game_and_no_streams_are_coax_ts(self):
        self.assertEqual(self.desc(self.ch([{"provider": "hd1", "stream_id": "3"}]), catalog={})["url"],
                         "http://coax:7780/stream/u1.ts")
        game = {"id": "900000000", "game_number": 6000, "uuid": "game-6000", "name": "G",
                "streams": [{"provider": "p1", "stream_id": "11"}]}
        self.assertEqual(self.desc(game, catalog={})["url"], "http://coax:7780/stream/game-6000.ts")
        self.assertEqual(self.desc(self.ch([]), catalog=None)["kind"], "ts")


class PvrStreamKindHttpTests(PvrChannelsCase):
    def add_fc_channel(self):
        ch = _channel(3, "FC One", number="3", streams=[{"provider": "fc1", "stream_id": "9"}])
        self.mutate(lambda cfg: (cfg["channels"].append(ch),
                                 cfg["lineups"][0].update(channels=[1, 2, 3])))

    def test_drm_channel_hls_others_ts_over_http(self):
        self.add_fc_provider_with_catalog([{"stream_id": "9", "drm": dict(COMPLETE_DRM)}])
        self.add_fc_channel()
        status, data = self.channels()
        self.assertEqual(status, 200)
        fc = next(c for c in data if c["uid"] == 3)
        self.assertEqual(fc["stream"]["kind"], "hls")
        self.assertEqual(fc["stream_url"], COMPLETE_DRM["manifest_url"])
        self.assertEqual((fc["stream"]["drm"]["type"], fc["stream"]["drm"]["key_system"]),
                         ("widevine", "com.widevine.alpha"))
        one = next(c for c in data if c["uid"] == 1)
        self.assertEqual(one["stream"]["kind"], "ts")
        self.assertNotIn("drm", one["stream"])

    def test_bridged_fc_without_drm_data_is_ts_over_http(self):
        self.add_fc_provider_with_catalog([{"stream_id": "9", "url": "https://bridge.example/x.m3u8",
                                            "format": "hls", "fc_tvg": "1"}])
        self.add_fc_channel()
        _status, data = self.channels()
        fc = next(c for c in data if c["uid"] == 3)
        self.assertEqual(fc["stream"], {"kind": "ts", "url": "http://coax:7780/stream/u3.ts",
                                        "is_realtime": True})

    def test_direct_hls_lineup_and_mixed_lineup_over_http(self):
        hls_ch = _channel(4, "HLS One", number="4",
                          streams=[{"provider": "p1", "stream_id": "4", "format": "hls",
                                    "url": "https://bridge.example/hls.m3u8"}])
        self.mutate(lambda cfg: (cfg["channels"].append(hls_ch),
                                 cfg["lineups"].append({"id": "hls", "name": "HLS", "guide": "per-channel",
                                                        "channels": [4], "enabled": True, "direct_hls": True}),
                                 cfg["lineups"].append({"id": "mixed", "name": "Mixed", "guide": "per-channel",
                                                        "channels": [1, 4], "enabled": True})))
        _s, data = self.channels("hls")
        self.assertEqual(data[0]["stream"], {"kind": "hls", "url": "http://coax:7780/stream/u4.m3u8",
                                             "is_realtime": True})
        _s, data = self.channels("mixed")
        four = next(c for c in data if c["uid"] == 4)
        self.assertEqual(four["stream"]["kind"], "ts")   # one HLS main never flips a mixed lineup
        # The hub serves it as HLS all the same, for the lineup that asked.
        self.assertEqual([[s["url"] for s in c["streams"]] for c in data],
                         [["http://coax:7780/stream/u1.ts"], ["http://coax:7780/stream/u4.m3u8"]])


class PvrStreamsTests(PvrChannelsCase):
    """"streams": every way to play a channel, best first, beside the unchanged "stream" and "stream_url"."""
    CLEAR = {"kind": "ts", "url": "http://coax:7780/stream/u3.ts", "is_realtime": True}

    def fc(self):
        return next(c for c in self.channels()[1] if c["uid"] == 3)

    def kinds(self):
        return [(s["kind"], s.get("drm", {}).get("type")) for s in self.fc()["streams"]]

    def test_streams_is_the_only_new_key(self):
        self.resolve_fc()
        self.add_fc_channel_ref()
        old = {1: ("ts", "http://coax:7780/stream/u1.ts"), 2: ("ts", "http://coax:7780/stream/u2.ts"),
               3: ("hls", FC_ENTRY["preview_url"])}
        for row in self.channels()[1]:
            self.assertEqual(list(row), ["uid", "number", "name", "logo", "group", "groups", "stream_url", "stream", "streams"])
            self.assertEqual((row["stream"]["kind"], row["stream_url"], row["stream"]["url"]), old[row["uid"]] + old[row["uid"]][1:])
        self.assertEqual(self.fc()["stream"]["drm"], {
            "type": "widevine", "key_system": "com.widevine.alpha", "license_url": FC_ENTRY["license_url"],
            "license_headers": {"X-Key": "v"}})

    def test_a_source_with_both_systems(self):
        # The catalog says Widevine only; the FairPlay fields are in the FastChannels state.
        # FastChannels gives one license address, FairPlay's when its path says so, so the relay never plays the Widevine.
        fairplay = dict(FAIRPLAY, license_url="/play/9/fairplay/license")
        self.resolve_fc(**fairplay)
        self.add_fc_channel_ref()
        at = "http://coax:7780/client/v1/drm/3/"
        self.assertEqual(self.fc()["streams"], [
            {"kind": "hls", "is_realtime": True, "drm": {
                "type": "fairplay", "key_system": "com.apple.fps", "manifest_url": at + "fairplay/manifest",
                "certificate_url": at + "fairplay/certificate", "license_url": at + "fairplay/license",
                **{k: v for k, v in FAIRPLAY.items() if k != "server_certificate_url"}}}])
        for more in ({"manifest_kind": "dash"}, {"license_url": "/play/9/license"}, {"license_url": "https://lic.example/fairplay/"}):
            self.resolve_fc(**dict(fairplay, **more))   # the relay answers 404 for both systems
            self.assertEqual(self.fc()["streams"], [], more)

    def test_what_the_state_completes(self):
        self.add_fc_provider_with_catalog([])
        self.add_fc_channel_ref()
        for entry, want in (({}, ["widevine"]), ({"license_type": "fairplay"}, []),
                            (dict(FAIRPLAY, license_type="fairplay"), ["fairplay"]),
                            (dict(FAIRPLAY, license_type="playready"), []), ({"license_type": ""}, []),
                            (dict(FAIRPLAY, drm_unfetchable=True), []), ({"license_url": ""}, [])):   # the last: only FC's own mark says encrypted
            self.resolve_fc(**entry)
            self.assertEqual([s["drm"]["type"] for s in self.fc()["streams"]], want, entry)

    def test_the_clear_stream_is_last_when_there_is_one(self):
        self.resolve_fc()
        self.add_fc_channel_ref()
        self.assertEqual(self.kinds(), [("hls", "widevine")])
        self.bridge_fc()
        self.assertEqual(self.fc()["streams"][1:], [self.CLEAR])
        self.resolve_fc(license_type="")
        self.assertEqual(self.fc()["streams"], [self.CLEAR])

    def test_a_backup_that_is_not_encrypted_is_a_clear_stream(self):
        self.resolve_fc()
        self.add_fc_channel_ref()
        backup = {"provider": "p1", "stream_id": "1"}
        self.mutate(lambda cfg: cfg["channels"][-1]["streams"].append(backup))
        self.assertEqual(self.kinds(), [("hls", "widevine"), ("ts", None)])
        self.mutate(lambda cfg: cfg["channels"][-1]["streams"][-1].update(disabled=True))
        self.assertEqual(self.kinds(), [("hls", "widevine")])

    def test_the_relay_is_fastchannels_only(self):
        self.stubs["app.providers.catalog"].next_catalog = {"streams": [{"stream_id": "1", "drm": dict(COMPLETE_DRM)}]}
        self.stubs["app.providers.catalog"].refresh({"id": "p1"})
        self.app.catalogs.invalidate("p1")
        one = self.channels()[1][0]
        self.assertEqual((one["stream_url"], one["streams"]), (COMPLETE_DRM["manifest_url"], []))

    def test_a_game_channel_is_named_by_its_uid(self):
        self.resolve_fc()
        self.store_game(6000, streams=[{"provider": "fc1", "stream_id": "9"}])
        game = next(c for c in self.channels()[1] if c["uid"] == 1_000_006_000)
        self.assertEqual([s["drm"]["manifest_url"] for s in game["streams"]],
                         ["http://coax:7780/client/v1/drm/1000006000/widevine/manifest"])

    def test_the_state_is_read_once_for_a_whole_lineup(self):
        self.resolve_fc()
        self.add_fc_channel_ref()
        self.mutate(lambda cfg: cfg["channels"][0].update(streams=[{"provider": "fc1", "stream_id": "9"}]))
        with mock.patch.object(fastchannels, "load_state", wraps=fastchannels.load_state) as load:
            self.assertEqual([len(c["streams"]) for c in self.channels()[1]], [1, 1, 1])
        self.assertEqual(load.call_count, 1)


if __name__ == "__main__":
    unittest.main()
