"""HDHomeRun provider: catalog from the tuner, server handling, and its address in the M3U."""

import json
import tempfile
import unittest
from unittest import mock

from app import providers
from app.guide import output
from app.providers import catalog, hdhomerun, net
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

    def test_discover_reads_the_tuner_count(self):
        self.fake.set("/lineup.json", (200, {"Content-Type": "application/json"}, json.dumps(LINEUP).encode()))
        self.fake.set("/discover.json", (200, {"Content-Type": "application/json"},
                                         json.dumps({"TunerCount": 2}).encode()))
        self.assertEqual(hdhomerun.fetch_catalog(self.provider)["tuners"], 2)

    def test_the_device_id_is_cached_and_the_device_auth_never(self):
        with tempfile.TemporaryDirectory() as data, mock.patch.object(catalog, "DATA_DIR", data):
            self.fake.set("/lineup.json", (200, {"Content-Type": "application/json"}, json.dumps(LINEUP).encode()))
            self.fake.set("/discover.json", (200, {"Content-Type": "application/json"},
                                             b'{"TunerCount": 4, "DeviceID": "107AD491", "DeviceAuth": "sekrit"}'))
            catalog.refresh(self.provider)
            self.fake.set("/discover.json", (500, {}, b""))
            catalog.refresh(self.provider)
            self.assertEqual(catalog.load("p3")["device_id"], "107AD491")
            with open(catalog.cache_path("p3")) as handle:
                self.assertNotIn("sekrit", handle.read())

    def test_discover_count_survives_a_discover_failure(self):
        # A tuner that answers the lineup but not discover: the count is unknown (0), never an error.
        self.fake.set("/lineup.json", (200, {"Content-Type": "application/json"}, json.dumps(LINEUP).encode()))
        with self.assertLogs("coax.providers.hdhomerun", "WARNING"):
            self.assertEqual(hdhomerun.fetch_catalog(self.provider)["tuners"], 0)

    def test_discover_that_is_not_an_object_is_an_unknown_count(self):
        self.fake.set("/lineup.json", (200, {"Content-Type": "application/json"}, json.dumps(LINEUP).encode()))
        self.fake.set("/discover.json", (200, {"Content-Type": "application/json"}, b'["unavailable"]'))
        with self.assertLogs("coax.providers.hdhomerun", "WARNING"):
            self.assertEqual(hdhomerun.fetch_catalog(self.provider)["tuners"], 0)

    def test_refresh_keeps_the_tuner_count_when_discover_fails(self):
        with tempfile.TemporaryDirectory() as data, mock.patch.object(catalog, "DATA_DIR", data):
            self.fake.set("/lineup.json", (200, {"Content-Type": "application/json"}, json.dumps(LINEUP).encode()))
            self.fake.set("/discover.json", (200, {"Content-Type": "application/json"}, b'{"TunerCount": 4}'))
            catalog.refresh(self.provider)
            self.fake.set("/discover.json", (500, {}, b""))
            catalog.refresh(self.provider)
            self.assertEqual(catalog.load("p3")["tuners"], 4)

    def test_a_new_tuner_address_does_not_keep_the_old_count(self):
        with tempfile.TemporaryDirectory() as data, mock.patch.object(catalog, "DATA_DIR", data):
            self.fake.set("/lineup.json", (200, {"Content-Type": "application/json"}, json.dumps(LINEUP).encode()))
            self.fake.set("/discover.json", (200, {"Content-Type": "application/json"}, b'{"TunerCount": 4}'))
            catalog.refresh(self.provider)
            self.fake.set("/discover.json", (500, {}, b""))
            catalog.refresh(dict(self.provider, server=self.fake.url.replace("127.0.0.1", "localhost")))
            self.assertNotIn("tuners", catalog.load("p3"))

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

    def test_dvrhdhr_create_sets_one_ts_line_and_direct_route(self):
        status, data, _ = self.request("POST", "/api/providers",
                                      {"name": "DVR tuners", "type": "dvrhdhr", "server": "http://dvr:8089"})
        self.assertEqual(status, 200, data)
        stored = self.store.get()["providers"][0]
        self.assertEqual((stored["type"], stored["format"], stored["max_streams"], stored["xmltv_url"],
                         stored["groups"], len(stored["lines"])),
                        ("dvrhdhr", "ts", 0, "", ["HDHomeRun"], 1))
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
    """Without Channels DVR there is no address but coax's, whatever Transcode says (test_tuners has the DVR's)."""

    def test_coax_plays_a_tuner_channel(self):
        for transcode in ("off", "1080p60"):
            cfg = config(transcode, [{"provider": "hd", "stream_id": "7.1"}])
            self.assertEqual(output.direct_url(cfg, cfg["channels"][0]), "")


BRIDGE_URL = "http://192.168.1.60:8765/fc/hbomax/channel-x/playlist.m3u8"


def bridge_config(transcode, channels, lineup_channels, direct_hls=True):
    return {"transcode": transcode, "server": {"base_url": "http://coax:7780"},
            "providers": [{"id": "fc", "name": "FastChannels", "type": "fastchannels",
                           "server": "http://192.168.1.60:5523"}],
            "channels": channels,
            "lineups": [{"id": "drm", "name": "DRM", "guide": "xmltv",
                         "direct_hls": direct_hls,
                         "channels": lineup_channels}]}


def bridge_channel(cid, url=BRIDGE_URL, fmt="hls"):
    return {"id": cid, "uuid": "u%d" % cid, "name": "Ch%d" % cid,
            "streams": [{"provider": "fc", "url": url, "format": fmt}]}


class BridgeHlsStandbyTests(unittest.TestCase):
    """Opted-in direct-HLS lineups: coax serves its own master over the engine loop's segment
    store, so reserve/lead/failover supervision stay in coax (unlike a direct bridge URL)."""

    def test_all_hls_opted_lineup_is_direct(self):
        cfg = bridge_config("off", [bridge_channel(1), bridge_channel(2)], [1, 2])
        self.assertTrue(output.lineup_direct_hls(cfg, "drm"))

    def test_direct_requires_the_opt_in(self):
        cfg = bridge_config("off", [bridge_channel(1)], [1], direct_hls=False)
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))
        cfg = bridge_config("off", [bridge_channel(1)], [1])
        del cfg["lineups"][0]["direct_hls"]
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))

    def test_mixed_or_transcoding_lineup_is_not_direct(self):
        other = {"id": 2, "uuid": "u2", "name": "Plain",
                 "streams": [{"provider": "fc", "url": "http://panel/live/2.ts", "format": "ts"}]}
        cfg = bridge_config("off", [bridge_channel(1), other], [1, 2])
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))
        cfg = bridge_config("1080p60", [bridge_channel(1)], [1])
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))

    def test_empty_off_and_unknown_lineups_are_not_direct(self):
        cfg = bridge_config("off", [bridge_channel(1)], [])
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))
        cfg = bridge_config("off", [bridge_channel(1)], [1])
        cfg["lineups"][0]["enabled"] = False
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))
        self.assertFalse(output.lineup_direct_hls(cfg, "nope"))

    def test_mixed_lineup_splits_into_hls_and_ts_parts(self):
        # direct_hls on a mixed lineup: the HLS-main channels serve from the ":hls" part, the rest (and
        # today's whole-lineup text) from the MPEG-TS part, numbers computed over the whole lineup.
        plain = {"id": 2, "uuid": "u2", "name": "Plain", "number": "12",
                 "streams": [{"provider": "fc", "url": "http://panel/live/2.ts", "format": "ts"}]}
        cfg = bridge_config("off", [dict(bridge_channel(1), number="11"), plain], [1, 2])
        self.assertTrue(output.lineup_split(cfg, "drm"))
        self.assertFalse(output.lineup_direct_hls(cfg, "drm"))   # not the legacy all-HLS registration
        hls_text = output.m3u(cfg, "drm", "hls")
        ts_text = output.m3u(cfg, "drm", "ts")
        self.assertIn("http://coax:7780/stream/u1.m3u8", hls_text)
        self.assertIn('channel-number="11"', hls_text)
        self.assertNotIn("u2", hls_text)
        self.assertIn("http://coax:7780/stream/u2.ts", ts_text)
        self.assertIn('channel-number="12"', ts_text)
        self.assertNotIn("u1", ts_text)
        # the whole-lineup text (XC/HDHR and the unsplit path) lists both, HLS where qualified
        whole = output.m3u(cfg, "drm")
        self.assertIn("/stream/u1.m3u8", whole)
        self.assertIn("/stream/u2.ts", whole)

    def test_split_needs_the_flag_and_transcoding_off(self):
        plain = {"id": 2, "uuid": "u2", "name": "Plain",
                 "streams": [{"provider": "fc", "url": "http://panel/live/2.ts", "format": "ts"}]}
        chans = [bridge_channel(1), plain]
        self.assertFalse(output.lineup_split(bridge_config("off", chans, [1, 2], direct_hls=False), "drm"))
        self.assertFalse(output.lineup_split(bridge_config("1080p60", chans, [1, 2]), "drm"))
        self.assertFalse(output.lineup_split(bridge_config("off", [bridge_channel(1)], [1]), "drm"))  # all-HLS: legacy single source
        self.assertFalse(output.lineup_split(bridge_config("off", chans, [1, 2]), "nope"))

    def test_m3u_entry_is_coax_master_url_and_source_type_hls(self):
        from app import channels_dvr
        cfg = bridge_config("off", [bridge_channel(1)], [1])
        text = output.m3u(cfg, "drm")
        self.assertIn("http://coax:7780/stream/u1.m3u8", text)
        self.assertNotIn("/stream/u1.ts", text)
        self.assertNotIn(BRIDGE_URL, text)
        payload = channels_dvr.source_payload(cfg, "drm", {"guide": "xmltv", "name": "DRM",
                                                           "limit": "6", "numbering": "",
                                                           "start_number": "", "logos": "guide"})
        self.assertEqual(payload["type"], "HLS")

    def test_m3u_entry_stays_ts_without_opt_in(self):
        cfg = bridge_config("off", [bridge_channel(1)], [1], direct_hls=False)
        text = output.m3u(cfg, "drm")
        self.assertIn("http://coax:7780/stream/u1.ts", text)
        self.assertNotIn(".m3u8", text.splitlines()[-1])

    def test_variant_playlist_renders_window_with_init(self):
        state = {"segs": [[104, 6.006], [105, 6.006], [106, 2.0]], "init": True, "tgt": 7}
        body = output.variant_playlist(state)
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:104", body)
        self.assertIn('#EXT-X-MAP:URI="init.mp4"', body)
        self.assertIn("#EXTINF:6.006,", body)
        self.assertIn("seg/105.ts", body)
        self.assertIn("#EXT-X-TARGETDURATION:7", body)
        # EXT-X-MAP requires version 6+; plain TS segments keep version 3.
        self.assertIn("#EXT-X-VERSION:6", body)
        plain = output.variant_playlist({"segs": [[7, 6.0]], "init": False, "tgt": 7})
        self.assertIn("#EXT-X-VERSION:3", plain)
        self.assertNotIn("EXT-X-MAP", plain)

    def test_variant_playlist_marks_each_break(self):
        body = output.variant_playlist({"segs": [[7, 6.0], [8, 6.0, 2]], "init": False, "tgt": 7})
        self.assertEqual(body.count("#EXT-X-DISCONTINUITY\n"), 2)

    def test_variant_playlist_marks_a_failover(self):
        body = output.variant_playlist({"segs": [[7, 6.0], [8, 6.0, 1], [9, 6.0]], "init": False, "tgt": 7, "dseq": 2})
        self.assertEqual(body.splitlines()[3:], [
            "#EXT-X-MEDIA-SEQUENCE:7", "#EXT-X-DISCONTINUITY-SEQUENCE:2", "#EXTINF:6.000,", "seg/7.ts",
            "#EXT-X-DISCONTINUITY", "#EXTINF:6.000,", "seg/8.ts", "#EXTINF:6.000,", "seg/9.ts"])
        self.assertNotIn("DISCONTINUITY", output.variant_playlist({"segs": [[7, 6.0]], "init": False, "tgt": 7}))

    def test_variant_playlist_none_when_empty(self):
        self.assertIsNone(output.variant_playlist({}))
        self.assertIsNone(output.variant_playlist({"segs": []}))

    def test_master_playlist_forwards_subtitle_lines(self):
        subs = ['#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",'
                'URI="http://bridge:8765/fc/x/subs0.m3u8"']
        body = output.master_playlist(subs, bandwidth=6802400, resolution="1920x1080",
                                      variant="/stream/u1/variant.m3u8")
        self.assertIn(subs[0], body)
        self.assertIn("RESOLUTION=1920x1080", body)
        # The forwarded subtitle group must be associated with the variant, and the variant
        # URI must be this channel's own (a bare variant.m3u8 loses the channel path).
        self.assertIn('SUBTITLES="subs"', body)
        self.assertNotIn("AUDIO=", body)
        self.assertTrue(body.rstrip().endswith("/stream/u1/variant.m3u8"))

    def test_master_playlist_associates_audio_and_subtitle_groups(self):
        media = [
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="English",LANGUAGE="en",URI="http://up/a0.m3u8"',
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="Spanish",LANGUAGE="es",URI="http://up/a1.m3u8"',
            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",URI="http://up/s0.m3u8"',
        ]
        body = output.master_playlist(media, variant="/stream/u9/variant.m3u8")
        self.assertIn('AUDIO="aac"', body)
        self.assertIn('SUBTITLES="subs"', body)

    def test_master_playlist_without_renditions_has_no_group_attributes(self):
        body = output.master_playlist([], variant="/stream/u9/variant.m3u8")
        self.assertNotIn("SUBTITLES=", body)
        self.assertNotIn("AUDIO=", body)

    def test_hls_main_url_resolves_a_catalog_stream_for_api_channels(self):
        # A channel created through the channel APIs stores only provider + stream_id in its
        # reference; the catalog (what the provider reports) decides eligibility.
        from unittest import mock
        cfg = bridge_config("off", [{"id": 1, "uuid": "u1", "name": "Api",
                                     "streams": [{"provider": "fc", "stream_id": "x"}]}], [1])
        ch = cfg["channels"][0]
        with mock.patch("app.providers.catalog.find_stream",
                        return_value={"url": BRIDGE_URL, "format": "hls"}), \
             mock.patch("app.providers.stream_format", return_value="hls"):
            self.assertEqual(output._hls_main_url(cfg, ch), BRIDGE_URL)
            self.assertTrue(output.lineup_direct_hls(cfg, "drm"))
        # A TS main reported by the catalog still never qualifies.
        with mock.patch("app.providers.catalog.find_stream",
                        return_value={"url": "http://panel/live/1.ts", "format": "ts"}), \
             mock.patch("app.providers.stream_format", return_value="ts"):
            self.assertEqual(output._hls_main_url(cfg, ch), "")
            self.assertFalse(output.lineup_direct_hls(cfg, "drm"))


class BridgeHlsCase(ApiTestCase):
    """Channel u1 served as HLS from a stubbed hub."""

    def setUp(self):
        super().setUp()
        import os as _os
        self.store_dir = _os.path.join(self.dir, "hlsseg", "u1")
        _os.makedirs(self.store_dir, exist_ok=True)
        with open(_os.path.join(self.store_dir, "104.ts"), "wb") as f:
            f.write(b"SEG104")
        with open(_os.path.join(self.store_dir, "105.ts"), "wb") as f:
            f.write(b"SEG105")
        self.state = {"store_id": "bridge", "t": 10, "segs": [[104, 6.006], [105, 6.006]], "init": False, "tgt": 7}
        hub = self.hub
        from app import share
        from app.hub import Hub
        from types import SimpleNamespace
        self.session = SimpleNamespace(instance=0, uuid="u1", hls_viewers={}, hls_devices={}, hls_last_seen=1,
                                       channel_id=9, closed=False)
        self.session.share = share.Share(self.session)
        clocks = Hub(self.store.get)
        clocks._sessions.append(self.session)
        hub.hls_timeline = clocks.hls_timeline
        hub.hls_device = clocks.hls_device
        hub.clear_ads = clocks.clear_ads
        self.clocks = clocks
        hub.hls_session = lambda uuid, ip="", ua="": (self.session, False) \
            if uuid == "u1" else (None, False)
        hub.hls_touch = lambda uuid: object()
        self.state_calls = []
        hub.loop_state = lambda cid, inst=0: self.state_calls.append((cid, inst)) or self.state
        hub.segstore_dir = lambda uuid, inst=0: self.store_dir

        def mutate(cfg):
            cfg["providers"].append({"id": "fc", "name": "FastChannels", "type": "fastchannels",
                                     "server": "http://192.168.1.60:5523",
                                     "lines": [{"id": "bridge", "server": "http://192.168.1.60:8765"}]})
            cfg["channels"].append({
                "id": 9, "uuid": "u1", "name": "Bridge One", "enabled": True,
                "streams": [{"provider": "fc", "stream_id": "x", "format": "hls",
                             "url": BRIDGE_URL}]})
            cfg["lineups"].append({"id": "drm", "name": "DRM", "guide": "xmltv",
                                   "direct_hls": True, "channels": [9]})
        self.store.update(mutate)


class BridgeHlsEndpointTests(BridgeHlsCase):
    """Master/variant/segment endpoints over the loop's segment store."""

    def test_a_stored_segment_populates_the_shared_breaks_without_changing_its_bytes(self):
        from pathlib import Path
        from app import adbreaks
        from tests.test_admarks import picture, tables
        data = tables() + picture(30, more=adbreaks.admarks._sei("bridge", 9)) + picture(37)
        Path(self.store_dir, "104.ts").write_bytes(data)
        self.assertEqual(self.request("HEAD", "/stream/u1/seg/104.ts?ads=1")[0], 200)
        self.assertNotIn(104, self.session.share.ads.segments)
        for _ in range(2):
            status, body, _headers = self.request("GET", "/stream/u1/seg/104.ts?ads=1")
            self.assertEqual((status, body), (200, data))
        self.request("GET", "/stream/u1/seg/105.ts?ads=marks")
        from tests.fixtures.hub.support import wait_for
        self.assertTrue(wait_for(lambda: 105 in self.session.share.ads.segments))
        self.session.share.ads.dates_for([[104, 6], [105, 6]])
        self.assertEqual(self.session.share.ads.during(33, self.session.share.ads.dates[104] + 3), [{"start": 30, "end": 37, "by": "source"}])

    def test_master_variant_and_segment(self):
        # Follow the variant URI the master emits (urljoin against the master URL), never a
        # separately constructed one: a bare "variant.m3u8" would resolve to
        # /stream/variant.m3u8 and this test must catch that.
        import urllib.parse as _up
        status, body, _ = self.request("GET", "/stream/u1.m3u8")
        self.assertEqual(status, 200)
        master = _up.urljoin("http://coax/stream/u1.m3u8", body.decode().strip().splitlines()[-1])
        self.assertEqual(_up.urlsplit(master).path, "/stream/u1/variant.m3u8")
        # State was read for the serving session (channel 9, its instance).
        self.assertIn((9, 0), self.state_calls)
        status, body, _ = self.request("GET", _up.urlsplit(master).path)
        self.assertEqual(status, 200)
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:104", body.decode())
        self.assertIn("seg/105.ts", body.decode())
        status, body, _ = self.request("GET", "/stream/u1/seg/104.ts")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"SEG104")

    def test_a_head_request_never_tunes(self):
        self.hub.hls_session = lambda *a, **k: self.fail("a HEAD tuned a line")
        self.hub.hls_touch = lambda *a, **k: self.fail("a HEAD kept a session alive")
        for path in ("/stream/u1.m3u8", "/stream/u1/variant.m3u8", "/stream/u1/seg/104.ts"):
            status, body, _ = self.request("HEAD", path)
            self.assertEqual((status, body), (200, b""), path)
        self.assertEqual(self.request("HEAD", "/stream/nope.m3u8")[0], 503)

    def test_master_forwards_audio_renditions_with_association(self):
        import urllib.parse as _up
        from unittest import mock
        text = ("#EXTM3U\n"
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="English",LANGUAGE="en",URI="a0.m3u8"\n'
                '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",URI="s0.m3u8"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n')
        fake = mock.Mock(spec=["iter_content", "close"])
        fake.iter_content.return_value = [text.encode()]
        with mock.patch.object(net, "get", return_value=fake):
            status, body, _ = self.request("GET", "/stream/u1.m3u8")
        self.assertEqual(status, 200)
        body = body.decode()
        self.assertIn('AUDIO="aac"', body)
        self.assertIn('SUBTITLES="subs"', body)
        self.assertIn(_up.urljoin(BRIDGE_URL, "a0.m3u8"), body)

    def test_unknown_channel_and_missing_segment_404(self):
        status, _, _ = self.request("GET", "/stream/nope.m3u8")
        self.assertEqual(status, 404)
        status, _, _ = self.request("GET", "/stream/u1/seg/999.ts")
        self.assertEqual(status, 404)

    def test_direct_hls_flag_round_trips_through_lineup_api(self):
        # The opt-in must be settable via API (create + update), or no bridge-only lineup
        # could ever enable HLS serving (the field was silently dropped before).
        status, lineup, _ = self.request("POST", "/api/lineups",
                                         {"name": "HLS Test", "direct_hls": True, "channels": [9]})
        self.assertEqual(status, 200, lineup)
        self.assertIs(lineup.get("direct_hls"), True)
        status, lineup, _ = self.request("PUT", "/api/lineups/%s" % lineup["id"],
                                         {"direct_hls": False})
        self.assertEqual(status, 200, lineup)
        self.assertIs(lineup.get("direct_hls"), False)
        status, _, _ = self.request("PUT", "/api/lineups/%s" % lineup["id"],
                                    {"direct_hls": "yes"})
        self.assertEqual(status, 400)

    def test_variant_empty_200_until_segments_stored(self):
        # Cold start must never 503: Channels DVR aborts its transcoder session on a
        # first-fetch 503 ("transcoder error" in the client) but retries an empty
        # valid playlist. The handler waits briefly, then serves empty.
        self.state["segs"] = []
        # The handler waits up to ~8s for first segments before answering empty, which
        # outlasts the shared 10s client timeout measured end to end (~9.6s).
        status, body, _ = self.request("GET", "/stream/u1/variant.m3u8", timeout=30)
        self.assertEqual(status, 200)
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:0", body.decode())


class UpstreamMasterFetchTest(unittest.TestCase):
    """The upstream master is read like every provider request: coax's user agent, the provider's route."""

    def test_the_master_is_read_through_the_provider_helper(self):
        from unittest import mock
        from app import server
        cfg = bridge_config("off", [bridge_channel(1)], [1])
        master = (b'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",URI="subs/en.m3u8"\n'
                  b'#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n')
        resp = mock.Mock(spec=["iter_content", "close"])
        resp.iter_content.return_value = [master]
        handler = mock.Mock()
        handler.app = mock.Mock(spec=["store"])
        handler.app.store.get.return_value = cfg
        with mock.patch.object(net, "get", return_value=resp) as get, \
                mock.patch("requests.get", side_effect=AssertionError("a bare request")):
            lines = server.Handler._upstream_media_lines(handler, cfg["channels"][0])
        self.assertEqual(lines, ['#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",'
                                 'URI="http://192.168.1.60:8765/fc/hbomax/channel-x/subs/en.m3u8"'])
        self.assertEqual(get.call_args.args[:2], (BRIDGE_URL, cfg["providers"][0]))
        resp.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
