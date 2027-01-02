"""Live external tuner playback through coax and a local fake FastChannels."""
import json
from unittest import mock

from app import config, fcsync, pvr
from app.providers import catalog, fastchannels as fc
from tests.test_drm_relay import RelayCase, CDN, FP, KEY_REQUEST, MPD

TOKEN = "private-test-token"
API = fc.EXTERNAL_API
KEY = "skd://example/id?key=xyz"


def answer(data, status=200):
    return status, {"Content-Type": "application/json"}, json.dumps(data).encode()


class ExternalPlaybackTests(RelayCase):
    def setUp(self):
        super().setUp()
        self.fake.set(API + "capabilities", answer({"version": 1, "capabilities": ["playback"]}))
        self.fake.set(API + "channels", answer({"version": 1, "channels": [
            {"source": "disney_tve", "channel_id": "9", "name": "Disney", "tvg_id": "disney_tve.9",
             "drm": ["widevine", "fairplay"]},
            {"source": "other", "channel_id": "9", "drm": []}]}))

        def edit(cfg):
            next(p for p in cfg["providers"] if p["id"] == "fc1")["external_token"] = TOKEN
            next(c for c in cfg["channels"] if c["id"] == 3)["streams"][0]["stream_id"] = "external:disney_tve:9"
        self.mutate(edit)
        self.provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
        catalog.refresh(self.provider)
        self.fake.set(API + "playback", self.playback())

    def playback(self, system="fairplay", kind="hls", license_url=None, rule="after_scheme"):
        drm = {"type": system, "license_url": license_url or self.fake.url + FP + "/license"}
        if system == "fairplay":
            drm.update(certificate_url=self.fake.url + FP + "/certificate", content_id=rule)
        return answer({"version": 1, "stream_type": kind, "stream_url": self.fake.url + FP + ".m3u8", "drm": drm})

    def test_discovery_and_empty_feed(self):
        cfg = self.store.get()
        ch = next(c for c in cfg["channels"] if c["id"] == 3)
        fcsync.reconcile(self.provider, cfg)
        ways = pvr.stream_descs(cfg, "main", ch, "http://coax")
        self.assertEqual([(w["kind"], w["drm"]["type"]) for w in ways], [("hls", "fairplay"), ("hls", "widevine")])
        self.assertEqual(ways[0]["drm"]["content_id"], "{SKD-ID}")
        self.assertNotIn("req_data", ways[0]["drm"])
        self.assertEqual([r["key"] for r in self.fake.requests], [API + "capabilities", API + "channels"])
        self.assertNotIn(TOKEN, json.dumps(config.mask(cfg)))
        self.assertEqual(config.mask_provider(self.provider)["external_token"], config.MASK)
        self.assertEqual(len(catalog.load("fc1")["streams"]), 1)
        self.fake.set(API + "channels", answer({"version": 1, "channels": []}))
        catalog.refresh(self.provider)
        self.assertEqual(pvr.stream_descs(cfg, "main", ch, ""), [])

    def test_fairplay_and_renewal(self):
        before = json.dumps([catalog.load("fc1"), fc.load_state("fc1")])
        self.assertEqual(self.drm("/3/fairplay/manifest"), (302, b"", CDN))
        self.assertEqual(self.drm("/3/fairplay/certificate"), (200, b"CERT", None))
        self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST)[0], 400)
        for _ in range(2):
            self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST, **{"X-FC-Key-URI": KEY}),
                             (200, b"\x00CKC\xff", None))
            req = self.fake.requests[-1]
            self.assertEqual((req["body"], req["headers"]["X-FC-Key-URI"]), (KEY_REQUEST, KEY))
        requests = self.fake.requests
        self.assertEqual([r["key"] for r in requests].count(API + "playback"), 1)
        self.assertEqual(json.loads(requests[2]["body"]), {"source": "disney_tve", "channel_id": "9", "drm": "fairplay"})
        for req in requests:
            expected = "Bearer " + TOKEN if req["key"].startswith(API) else None
            self.assertEqual(req["headers"].get("Authorization"), expected)
        self.assertNotIn(TOKEN, before)
        self.assertEqual(before, json.dumps([catalog.load("fc1"), fc.load_state("fc1")]))
        self.fake.set(API + "playback", self.playback(rule="query:k"), self.playback(rule="key_uri"))
        for template in ("{SKD-PARAM:k}", "{SKD}"):
            data = json.loads(self.drm("/3/fairplay/manifest?as=json")[1])
            self.assertEqual(data, {"location": CDN, "kind": "hls", "content_id": template})
        self.assertEqual([r["key"] for r in requests].count(API + "playback"), 3)

    def test_widevine(self):
        self.fake.set(API + "playback", self.playback("widevine"), self.playback("widevine", "dash"))
        self.assertEqual(self.drm("/3/widevine/manifest"), (302, b"", CDN))
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST, **{"X-FC-Key-URI": KEY})[0], 200)
        self.assertNotIn("X-FC-Key-URI", self.fake.requests[-1]["headers"])
        self.fake.set(FP + ".m3u8", (200, {}, MPD))
        data = json.loads(self.drm("/3/widevine/manifest?as=json")[1])
        self.assertEqual(data["kind"], "dash")
        self.assertIn("manifest.mpd", data["location"])
        self.assertEqual(self.drm("/3/widevine/manifest.mpd")[:2], (200, MPD))
        self.assertEqual([r["key"] for r in self.fake.requests].count(API + "playback"), 2)

    def test_ad_detection_uses_tuned_format_for_the_existing_feed(self):
        self.fake.set(API + "playback", self.playback("widevine"), self.playback("widevine", "dash"))
        with mock.patch.object(self.app.ads, "sent") as sent:
            for dash in (False, True):
                self.assertEqual(self.drm("/3/widevine/manifest"), (302, b"", CDN))
                self.assertEqual(sent.call_args.args[5], ("fc1", "external:disney_tve:9"))
                self.assertIs(sent.call_args.kwargs["direct_dash"], dash)
            self.assertEqual(sent.call_count, 2)

    def test_error_codes_and_rejection_of_direct_license(self):
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        for status, codes in fc.PLAYBACK_ERRORS.items():
            for code in codes:
                self.fake.set(API + "playback", answer({"code": code, "error": TOKEN}, status))
                result, body, _ = self.drm("/3/fairplay/manifest")
                self.assertEqual((result, json.loads(body)["code"]), (status, code))
                self.assertNotIn(TOKEN.encode(), body)
        self.fake.set(API + "playback", self.playback(license_url=CDN))
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 502)
        self.assertEqual(self.drm("/3/fairplay/certificate")[0], 409)
        self.fake.set(API + "playback", (302, {"Location": self.fake.url + "/elsewhere"}, b""))
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 502)
        self.assertEqual(self.fake.requests[-1]["key"], API + "playback")

    def test_content_id_header_and_unsupported_playlist(self):
        self.fake.set(API + "playback", self.playback(rule="query:asset"))
        status, _, response = self.request("GET", "/client/v1/drm/3/fairplay/manifest",
                                           headers={"Authorization": "Bearer " + self.token})
        self.assertEqual((status, response.getheader("X-Coax-Content-ID")), (302, "{SKD-PARAM:asset}"))
        self.fake.set(FP + ".m3u8", (200, {}, b"#EXTM3U"))
        self.assertIn(b"needs a redirect", self.drm("/3/fairplay/manifest")[1])

    def test_provider_edits_and_auth_errors(self):
        body = {"type": "fastchannels", "server": self.fake.url, "name": "External", "external_token": TOKEN}
        status, view, _ = self.request("POST", "/api/providers", body)
        self.assertEqual(status, 200)
        self.assertEqual(view["external_token"], config.MASK)
        url = "/api/providers/" + view["id"]
        self.assertEqual(self.request("PUT", url, view)[0], 200)
        self.assertEqual(self.request("PUT", url, dict(view, server="https://other.example"))[0], 400)
        self.assertEqual(self.request("PUT", url, dict(view, external_token=""))[0], 200)
        self.assertNotIn("external_token", self.request("GET", url)[1])
        for status in (401, 503):
            self.fake.set(API + "capabilities", (status, {}, TOKEN.encode()))
            result = fc.test_connection(self.provider)
            self.assertFalse(result["ok"])
            self.assertIn(str(status), result["error"])
            self.assertNotIn(TOKEN, result["error"])

    def test_migrate_existing_lineup_by_source_and_id(self):
        from unittest.mock import patch
        from tests.test_drm_relay import FAIRPLAY

        self.resolve(FAIRPLAY, xmltv_id="disney_tve.9")

        def edit(cfg):
            next(p for p in cfg["providers"] if p["id"] == "fc1")["external_mixed"] = True
            next(c for c in cfg["channels"] if c["id"] == 3)["streams"][0]["stream_id"] = "9"
        self.mutate(edit)
        cfg = self.store.get()
        provider = next(p for p in cfg["providers"] if p["id"] == "fc1")
        ch = next(c for c in cfg["channels"] if c["id"] == 3)
        rows = [{"id": 9, "source_name": "disney_tve", "name": "Disney", "requires_drm_bridge": True},
                {"id": 10, "source_name": "other", "name": "Disney", "review_state": "approved"}]
        with patch.object(fc, "source_names", return_value=({}, {})), patch.object(fc, "feed_ids", return_value={}), \
                patch.object(fc, "list_channels", return_value=rows):
            catalog.refresh(provider)
            self.assertEqual([s["stream_id"] for s in catalog.load("fc1")["streams"]], ["9", "10"])
            self.assertEqual([r[2] for r in pvr.drm_sources(cfg, ch)], ["fairplay", "widevine"])
            self.assertTrue(pvr.drm_sources(cfg, ch, recording=True))
            from app.guide import output
            numbered = [(ch, 42, "Disney")]
            with patch.object(fc, "bridged", return_value={}):
                self.assertEqual(output.dvr_rows(cfg, numbered), [])
            with patch.object(fc, "bridged", return_value={"9": "http://bridge/stream.ts"}):
                self.assertEqual(output.dvr_rows(cfg, numbered), numbered)
            self.assertEqual(self.drm("/3/fairplay/manifest"), (302, b"", CDN))
            self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST, **{"X-FC-Key-URI": KEY})[0], 200)
            self.assertEqual(fc.load_state("fc1")["resolved"]["9"]["xmltv_id"], "disney_tve.9")
            self.assertFalse(any("/preview" in r["key"] for r in self.fake.requests))
            rows[0]["source_name"] = "other"
            catalog.refresh(provider)
            self.assertFalse(pvr.drm_sources(cfg, ch))
            rows[0]["source_name"] = "disney_tve"
            self.fake.set(API + "channels", answer({"version": 1, "channels": []}))
            catalog.refresh(provider)
            self.assertFalse(pvr.drm_sources(cfg, ch))
            self.assertIsNotNone(catalog.find_stream("fc1", "10"))

    def test_local_caption_and_refresh_stay_on_the_tune(self):
        import re
        self.fake.set(API + "playback", self.playback("widevine", "dash"))
        path = FP + ".m3u8"
        refresh = path + "?s=opaque&sig=" + "a" * 32
        init = "/play/dash-text/init/1000.mp4"
        segment = "/play/dash-text/" + "a" * 32 + "/1000/abc/$RepresentationID$-$Number$.vtt?t=$Time$"
        data = ('<MPD><Location>' + self.fake.url + refresh.replace("&", "&amp;") + '</Location>'
                '<Period><AdaptationSet><SegmentTemplate initialization="' + self.fake.url + init
                + '" media="' + self.fake.url + segment + '"/><Representation id="cc"/>'
                '</AdaptationSet></Period></MPD>').encode()
        self.fake.set(path, (200, {}, data))
        self.fake.set(init, (200, {}, b"init"))
        self.fake.set(segment.partition("?")[0].replace("$RepresentationID$", "cc").replace("$Number$", "3"), (200, {}, b"captions"))
        self.assertEqual(self.drm("/3/widevine/manifest")[0], 302)
        status, body, _ = self.drm("/3/widevine/manifest.mpd")
        self.assertEqual(status, 200)
        self.assertNotIn(b"opaque", body)
        self.assertNotIn(b"dash-text", body)
        for attr, expected in (("media", b"captions"), ("initialization", b"init")):
            url = re.search(attr + '="([^"]+)"', body.decode())[1].replace("$Number$", "3").replace("$Time$", "4000")
            self.assertEqual(self.drm(url.split("/client/v1/drm")[1], token=False)[:2], (200, expected))
        self.assertTrue(any(r.get("query", {}).get("s") == "opaque" for r in self.fake.requests))
        self.assertTrue(any(r.get("query", {}).get("t") == "4000" for r in self.fake.requests))
        self.assertFalse(any("Authorization" in r["headers"] for r in self.fake.requests if "dash-text" in r["key"]))
        self.assertEqual(self.drm("/3/widevine/text/" + "f" * 32 + "/1/2.mp4")[0], 404)

    def test_unrelated_local_urls_still_rejected(self):
        self.fake.set(API + "playback", self.playback("widevine", "dash"))
        for block in ('<Location>{}/api/settings</Location>', '<SegmentTemplate media="{}/api/settings"/>',
                      '<SegmentTemplate media="{}/play/dash-text/init/../settings"/>'):
            self.fake.set(FP + ".m3u8", (200, {}, ('<MPD>' + block.format(self.fake.url) + '</MPD>').encode()))
            self.assertEqual(self.drm("/3/widevine/manifest")[0], 424)
