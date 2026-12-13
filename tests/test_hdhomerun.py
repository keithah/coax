"""HDHomeRun provider: catalog from the tuner, server handling, and the direct M3U address with transcoding off."""

import json
import unittest

from app import providers
from app.guide import output
from app.providers import hdhomerun, net
from tests.test_providers_support import FakeProvider
from tests.test_server_api import ApiTestCase

HD = {"name": "Antenna", "type": "hdhomerun", "server": "http://192.168.1.50"}
LINEUP = [{"GuideNumber": "7.1", "GuideName": "WABC-DT", "URL": "http://192.168.1.50:5004/auto/v7.1"},
          {"GuideNumber": "9.1", "GuideName": "WWOR", "DRM": 1},
          {"GuideNumber": "", "GuideName": "broken"}]


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeProvider()
        self._sleep = net.sleep
        net.sleep = lambda seconds: None
        self.provider = {"id": "p3", "type": "hdhomerun", "server": self.fake.url}

    def tearDown(self):
        net.sleep = self._sleep
        self.fake.close()

    def test_lineup_read_and_drm_left_out(self):
        self.fake.set("/lineup.json", (200, {"Content-Type": "application/json"}, json.dumps(LINEUP).encode()))
        got = hdhomerun.fetch_catalog(self.provider)
        self.assertEqual(got["groups"], ["HDHomeRun"])
        self.assertEqual([(s["stream_id"], s["name"], s["format"]) for s in got["streams"]], [("7.1", "WABC-DT", "ts")])
        self.assertTrue(got["streams"][0]["url"].endswith(":5004/auto/v7.1"))

    def test_not_a_tuner(self):
        self.fake.set("/lineup.json", (200, {"Content-Type": "application/json"}, b'{"channels": []}'))
        self.assertFalse(hdhomerun.test_connection(self.provider)["ok"])

    def test_stream_url_and_format(self):
        p = {"id": "p3", "type": "hdhomerun", "server": "http://192.168.1.50:80/"}
        self.assertEqual(providers.stream_url(p, None, "7.1"), "http://192.168.1.50:5004/auto/v7.1")
        self.assertEqual(providers.stream_format(p, {"stream_id": "7.1"}), "ts")


class ServerTests(ApiTestCase):
    def test_create_sets_one_line_ts_group_and_direct_route(self):
        status, data, _ = self.request("POST", "/api/providers", HD)
        self.assertEqual(status, 200, data)
        stored = self.store.get()["providers"][0]
        self.assertEqual((stored["format"], stored["groups"], len(stored["lines"])), ("ts", ["HDHomeRun"], 1))
        self.assertEqual(self.store.get()["egress"]["assignments"][data["id"]], "direct")

    def test_xtream_switched_to_hdhomerun_loses_its_hidden_settings(self):
        status, data, _ = self.request("POST", "/api/providers", {
            "name": "X", "type": "xtream", "server": "http://panel.example", "max_streams": 1, "groups": ["US Sports"],
            "xmltv_url": "http://panel.example/xmltv.php", "lines": [{"name": "A", "username": "u", "password": "p"}]})
        self.assertEqual(status, 200, data)
        status, data, _ = self.request("PUT", "/api/providers/%s" % data["id"], HD)
        self.assertEqual(status, 200, data)
        stored = self.store.get()["providers"][0]
        self.assertEqual((stored["max_streams"], stored["groups"], stored["xmltv_url"]), (0, ["HDHomeRun"], ""))


class GroupsKeptTests(ApiTestCase):
    def test_an_empty_group_selection_survives_later_edits(self):
        status, data, _ = self.request("POST", "/api/providers", HD)
        self.assertEqual(status, 200, data)
        self.store.update(lambda cfg: cfg["providers"][0].update(groups=[]) or True)   # "Select none", saved
        status, data, _ = self.request("PUT", "/api/providers/%s" % data["id"], {"enabled": False})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.store.get()["providers"][0]["groups"], [])


def config(transcode, streams):
    return {"transcode": transcode, "server": {"base_url": "http://coax:7780"},
            "providers": [{"id": "hd", "type": "hdhomerun", "server": "http://192.168.1.50"},
                          {"id": "ip", "type": "xtream", "server": "http://panel"}],
            "channels": [{"id": 1, "uuid": "u1", "streams": streams}]}


class DirectUrlTests(unittest.TestCase):
    HD_FIRST = [{"provider": "hd", "stream_id": "7.1"}, {"provider": "ip", "stream_id": "5"}]

    def test_tuner_address_with_transcoding_off(self):
        cfg = config("off", self.HD_FIRST)
        self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "http://192.168.1.50:5004/auto/v7.1")

    def test_coax_address_with_transcoding_on(self):
        cfg = config("1080p60", self.HD_FIRST)
        self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "")

    def test_only_when_the_tuner_is_the_main_stream(self):
        cfg = config("off", list(reversed(self.HD_FIRST)))
        self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "")
        cfg = config("off", [dict(self.HD_FIRST[0], disabled=True), self.HD_FIRST[1]])
        self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "")
        cfg = config("off", self.HD_FIRST)
        cfg["providers"][0]["enabled"] = False
        self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "")

    def test_an_address_that_cannot_be_built_is_logged_and_coax_plays_it(self):
        cfg = config("off", self.HD_FIRST)
        cfg["providers"][0]["server"] = "http://[192.168.1.50]"
        with self.assertLogs("coax.guide.output", "WARNING") as logs:
            self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "")
        self.assertIn("provider hd", logs.output[0])


BRIDGE_URL = "http://192.168.1.60:8765/fc/hbomax/channel-x/playlist.m3u8"


def bridge_config(transcode, channels, lineup_channels, direct_hls=True):
    return {"transcode": transcode, "server": {"base_url": "http://coax:7780"},
            "providers": [{"id": "fc", "type": "fastchannels",
                           "server": "http://192.168.1.60:5523"}],
            "channels": channels,
            "lineups": [{"id": "drm", "name": "DRM", "guide": "xmltv",
                         "direct_hls": direct_hls,
                         "channels": lineup_channels}]}


def bridge_channel(cid, url=BRIDGE_URL, fmt="hls"):
    return {"id": cid, "uuid": "u%d" % cid, "name": "Ch%d" % cid,
            "streams": [{"provider": "fc", "url": url, "format": fmt}]}


class BridgeDirectHlsTests(unittest.TestCase):
    def test_bridge_playlist_url_direct_with_transcoding_off(self):
        cfg = bridge_config("off", [bridge_channel(1)], [1])
        self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), BRIDGE_URL)

    def test_bridge_url_not_direct_with_transcoding_on(self):
        cfg = bridge_config("1080p60", [bridge_channel(1)], [1])
        self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "")

    def test_non_hls_or_relative_url_not_direct(self):
        cfg = bridge_config("off", [bridge_channel(1, fmt="ts")], [1])
        self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "")
        cfg = bridge_config("off", [bridge_channel(1, url="/fc/x/playlist.m3u8")], [1])
        self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "")

    def test_backup_bridge_stream_does_not_make_channel_direct(self):
        ch = bridge_channel(1)
        ch["streams"] = [{"provider": "fc", "url": "http://panel/live/1.ts", "format": "ts"},
                         {"provider": "fc", "url": BRIDGE_URL, "format": "hls"}]
        cfg = bridge_config("off", [ch], [1])
        self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "")

    def test_all_hls_lineup_is_direct(self):
        cfg = bridge_config("off", [bridge_channel(1), bridge_channel(2)], [1, 2])
        self.assertTrue(output.lineup_direct_hls(cfg, "drm"))

    def test_direct_requires_the_lineup_opt_in(self):
        # Direct playback surrenders the engine (reserve, lead, failover), so it is never a
        # default: without "direct_hls": true the lineup registers MPEG-TS as before.
        cfg = bridge_config("off", [bridge_channel(1)], [1], direct_hls=False)
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))
        cfg = bridge_config("off", [bridge_channel(1)], [1])
        del cfg["lineups"][0]["direct_hls"]
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))

    def test_mixed_lineup_is_not_direct(self):
        other = {"id": 2, "uuid": "u2", "name": "Plain",
                 "streams": [{"provider": "fc", "url": "http://panel/live/2.ts", "format": "ts"}]}
        cfg = bridge_config("off", [bridge_channel(1), other], [1, 2])
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))

    def test_empty_off_and_unknown_lineups_are_not_direct(self):
        cfg = bridge_config("off", [bridge_channel(1)], [])
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))
        cfg = bridge_config("off", [bridge_channel(1)], [1])
        cfg["lineups"][0]["enabled"] = False
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))
        self.assertFalse(output.lineup_direct_hls(cfg, "nope"))

    def test_source_payload_type_follows_directness(self):
        from app import channels_dvr
        cfg = bridge_config("off", [bridge_channel(1)], [1])
        cfg["server"]["base_url"] = "http://coax:7780"
        payload = channels_dvr.source_payload(cfg, "drm", {"guide": "xmltv", "name": "DRM",
                                                           "limit": "6", "numbering": "",
                                                           "start_number": "", "logos": "guide"})
        self.assertEqual(payload["type"], "HLS")
        cfg2 = bridge_config("1080p60", [bridge_channel(1)], [1])
        cfg2["server"]["base_url"] = "http://coax:7780"
        payload2 = channels_dvr.source_payload(cfg2, "drm", {"guide": "xmltv", "name": "DRM",
                                                             "limit": "6", "numbering": "",
                                                             "start_number": "", "logos": "guide"})
        self.assertEqual(payload2["type"], "MPEG-TS")


if __name__ == "__main__":
    unittest.main()
