"""The DRM relay (/client/v1/drm) against the real HTTP server and a fake FastChannels on 127.0.0.1. Public addresses are
literal IPs, so nothing is looked up, and the relay never opens one."""
import http.client
import json
import socket
import tempfile
import time
from unittest import mock

from app import audit
from app import auth
from app import drmrelay
from app.providers import fastchannels
from tests.test_auth_server import remote
from tests.test_client_api import ClientApiCase
from tests.test_providers_support import FakeProvider
from tests.test_pvr_api import PvrChannelsCase

CDN = "https://8.8.8.8/master.m3u8?token=abc"
KEY_REQUEST = b"\x08\x01\x00key\xffrequest"
FP = "/play/src/9/fairplay"
FAIRPLAY = {"license_type": "fairplay", "xmltv_id": "src.9", "preview_url": FP + ".m3u8",
            "license_url": FP + "/license", "server_certificate_url": FP + "/certificate"}
WIDEVINE = {"license_type": "widevine", "xmltv_id": "src.9", "preview_url": "/play/src/9.mpd", "manifest_kind": "dash",
            "license_url": "/play/src/license/9", "license_headers": {"X-Source-Secret": "s"}}


MPD = (b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><BaseURL>https://8.8.8.8/live/</BaseURL><AdaptationSet>'
       b'<SegmentTemplate initialization="https://8.8.8.8/i.mp4" media="https://8.8.8.8/$Number$.m4s"/>'
       b'<Representation id="v"/></AdaptationSet></Period></MPD>')


class RelayCase(ClientApiCase, PvrChannelsCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeProvider()
        self.addCleanup(self.fake.close)
        self.token = self.login(device_name="Den TV")[1]["token"]
        self.resolve(FAIRPLAY)
        self.add_fc_channel_ref()
        self.fake.set(FP + ".m3u8", (302, {"Location": CDN}, b""))
        self.fake.set(FP + "/certificate", (200, {}, b"CERT"))
        self.fake.set(FP + "/license", (200, {"Content-Type": "text/html"}, b"\x00CKC\xff"))

    def resolve(self, entry, **more):
        """What fastchannels.resolve stored, and nothing else of the source."""
        self.resolve_fc(**dict({"license_headers": {}, "preview_url": "", "license_url": ""}, **dict(entry, **more)))
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1").update(server=self.fake.url))

    def drm(self, path, body=None, token=True, **headers):
        """(status, body, Location) of one relay call, as a player makes it."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        if token:
            headers["Authorization"] = "Bearer " + (self.token if token is True else token)
        conn.request("GET" if body is None else "POST", "/client/v1/drm" + path, body=body,
                     headers=dict({} if body is None else {"Content-Type": "application/octet-stream"}, **headers))
        response = conn.getresponse()
        return response.status, response.read(), response.getheader("Location")

    def assertStep(self, answer, status, text):
        self.assertEqual((answer[0], json.loads(answer[1]), answer[2]), (status, {"error": text}, None))

    def rows(self):
        return self.request("GET", "/api/status")[1]["drm_plays"]


class RelayTests(RelayCase):
    def test_fairplay(self):
        with remote():
            self.assertEqual(self.drm("/3/fairplay/manifest"), (302, b"", CDN))
            self.assertEqual(self.drm("/3/fairplay/certificate"), (200, b"CERT", None))
            self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST), (200, b"\x00CKC\xff", None))
        self.assertEqual([r["key"] for r in self.fake.requests], [FP + ".m3u8", FP + "/certificate", FP + "/license"])
        sent = self.fake.requests[-1]
        self.assertEqual((sent["body"], sent["headers"]["Content-Type"]), (KEY_REQUEST, "application/octet-stream"))
        self.assertEqual([k for r in self.fake.requests for k in r["headers"] if k.lower() in ("authorization", "cookie")], [])

    def test_the_manifest_address_as_json(self):
        """For a page's own code, which cannot read where a redirect leads."""
        with remote():
            status, answer, response = self.request("GET", "/client/v1/drm/3/fairplay/manifest?as=json",
                                                    headers={"Authorization": "Bearer " + self.token})
            self.assertEqual((status, answer, response.getheader("Location"), response.getheader("Cache-Control")),
                             (200, {"location": CDN}, None, "no-store"))
            self.assertAnswer(answer, "drm-manifest")
            self.assertEqual(self.drm("/3/fairplay/manifest?as=json", token=False)[0], 401)
        self.assertEqual(self.fake.requests[0]["query"], {})
        self.fake.set(FP + ".m3u8", (403, {}, b""))
        self.assertStep(self.drm("/3/fairplay/manifest?as=json"), 424, "manifest: FastChannels answered HTTP 403")
        self.assertStep(self.drm("/99/fairplay/manifest?as=json"), 404, "unknown channel 99")

    def test_another_form_of_the_manifest_is_refused(self):
        for value in ("", "xml", "JSON"):
            self.assertStep(self.drm("/3/fairplay/manifest?as=" + value), 400, "as can only be json")
            self.assertStep(self.drm("/99/fairplay/manifest?as=" + value), 400, "as can only be json")
        self.assertEqual((self.fake.requests, self.rows()), ([], []))

    def test_kodi_at_home_without_an_account(self):
        self.resolve(WIDEVINE)
        self.fake.set("/play/src/9.mpd", (302, {"Location": CDN}, b""))
        self.fake.set("/play/src/license/9", (200, {}, b"KEYS"))
        self.app.users = auth.Users(tempfile.mkdtemp(dir=self.dir))
        self.assertEqual(self.drm("/3/widevine/manifest", token=False), (302, b"", CDN))
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST, token=False), (200, b"KEYS", None))

    def test_widevine(self):
        self.resolve(WIDEVINE)
        self.fake.set("/play/src/9.mpd", (307, {"Location": CDN}, b""))
        self.fake.set("/play/src/license/9", (200, {}, b"KEYS"))
        self.assertEqual(self.drm("/3/widevine/manifest"), (302, b"", CDN))
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST), (200, b"KEYS", None))
        # What FastChannels names for a license request goes with that request only, and never to the app.
        self.assertEqual([r["headers"].get("X-Source-Secret") for r in self.fake.requests], [None, "s"])
        self.assertNotIn("X-Source-Secret", json.dumps(self.ask("GET", "/lineups/main/channels", self.token)[1]))
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 404)
        self.assertEqual(self.drm("/3/fairplay/certificate")[0], 404)

    def test_the_stored_license_headers(self):
        """They never change how the request is framed or where it goes, and another server never gets them."""
        self.fake.set("/play/src/license/9", (200, {}, b"KEYS"))
        for headers in ({"license_headers": {"Host": "evil.example", "content-length": "1", "X-A": "1", "Content-Type": "text/plain"}},
                        {"license_headers": {}, "custom_headers": {"X-A": "1", "Content-Type": "text/plain"}}):
            self.resolve(WIDEVINE, **headers)
            self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST), (200, b"KEYS", None))
            sent = self.fake.requests[-1]
            self.assertEqual((sent["body"], sent["headers"]["X-A"], sent["headers"]["Content-Type"], sent["headers"]["Host"]),
                             (KEY_REQUEST, "1", "text/plain", self.fake.url.partition("://")[2]))
        self.resolve(WIDEVINE, license_headers={"X-A": "bad\nvalue"})
        self.assertStep(self.drm("/3/widevine/license", KEY_REQUEST), 424, "license: FastChannels did not answer")
        other = FakeProvider()
        self.addCleanup(other.close)
        self.resolve(WIDEVINE, license_url=other.url + "/license")
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST)[0], 404)
        self.fake.set("/play/src/license/9", (307, {"Location": other.url + "/license"}, b""))
        self.resolve(WIDEVINE)
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST)[0], 424)
        self.assertEqual(other.requests, [])

    def test_the_routes_are_the_addresses_the_channel_list_names(self):
        drm = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)["streams"][0]["drm"]
        at = "http://coax:7780/client/v1/drm"
        self.assertEqual([self.drm(drm[k][len(at):], b"x" if k == "license_url" else None)[0]
                          for k in ("manifest_url", "certificate_url", "license_url")], [302, 200, 200])

    def test_a_source_with_both_systems_has_one_license_address(self):
        both = dict(FAIRPLAY, license_type="widevine")
        for more, want in (({}, 302), ({"license_url": "/play/src/9/license"}, 404), ({"manifest_kind": "dash"}, 404)):
            self.resolve(both, **more)
            self.assertEqual(self.drm("/3/fairplay/manifest")[0], want, more)
            row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
            self.assertEqual(([s["drm"]["type"] for s in row["streams"]], row["playable"]),   # only what the relay answers
                             (["fairplay"], True) if want == 302 else ([], False), more)
            for path, body in (("manifest", None), ("license", KEY_REQUEST)):
                self.assertStep(self.drm("/3/widevine/" + path, body), 404, "this channel is not available with widevine")
        self.assertEqual([r["key"] for r in self.fake.requests], [FP + ".m3u8"])

    def test_a_source_with_both_systems_plays_with_either(self):
        beside = {k: v for k, v in WIDEVINE.items() if k != "xmltv_id"}
        self.fake.set("/play/src/9.mpd", (302, {"Location": "https://8.8.8.8/w.mpd"}, b""))
        self.fake.set("/play/src/license/9", (200, {}, b"KEYS"))
        for more in ({}, {"license_type": "widevine"}):   # the second: one manifest with both, asked for again
            self.resolve(FAIRPLAY, widevine=beside, **more)
            self.fake.requests.clear()
            row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
            self.assertEqual([(s["kind"], s["drm"]["type"]) for s in row["streams"]], [("hls", "fairplay"), ("dash", "widevine")])
            self.assertEqual(self.drm("/3/fairplay/manifest"), (302, b"", CDN))
            self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST), (200, b"\x00CKC\xff", None))
            self.assertEqual(self.drm("/3/widevine/manifest"), (302, b"", "https://8.8.8.8/w.mpd"))
            self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST), (200, b"KEYS", None))
            self.assertEqual([(r["key"], r["headers"].get("X-Source-Secret")) for r in self.fake.requests],
                             [(FP + ".m3u8", None), (FP + "/license", None), ("/play/src/9.mpd", None), ("/play/src/license/9", "s")])
        # None, or one the relay cannot pass on: an HLS manifest FastChannels serves itself.
        for widevine in ({}, dict(beside, manifest_own=True, manifest_kind="hls", preview_url="/play/src/9.m3u8")):
            self.resolve(FAIRPLAY, widevine=widevine)
            row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
            self.assertEqual([s["drm"]["type"] for s in row["streams"]], ["fairplay"])
            self.assertEqual((self.drm("/3/widevine/manifest")[0], self.drm("/3/widevine/license", KEY_REQUEST)[0]), (404, 404))
            self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)

    def test_beside_fairplay_a_dash_manifest_fastchannels_serves_itself_is_passed_on(self):
        """NBC: FastChannels names FairPlay, and serves the Widevine DASH manifest itself."""
        self.resolve(FAIRPLAY, widevine=dict({k: v for k, v in WIDEVINE.items() if k != "xmltv_id"}, manifest_own=True))
        self.fake.set("/play/src/9.mpd", (200, {"Content-Type": "application/dash+xml"}, MPD))
        row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
        self.assertEqual([(s["kind"], s["drm"]["type"]) for s in row["streams"]], [("hls", "fairplay"), ("dash", "widevine")])
        status, _, location = self.drm("/3/widevine/manifest")
        self.assertEqual(status, 302)
        self.assertEqual(self.get(location), (200, "application/dash+xml", MPD))
        status, body = self.ask("GET", "/drm/3/widevine/manifest?as=json", self.token)[:2]
        self.assertEqual((status, body["location"].partition("?")[0]),
                         (200, "http://coax:7780/client/v1/drm/3/widevine/manifest.mpd"))

    def self_served(self, mpd):
        """A channel whose DASH manifest FastChannels serves itself, as the pairing probe stores it."""
        self.resolve(WIDEVINE, manifest_own=True)
        self.fake.set("/play/src/9.mpd", (200, {"Content-Type": "application/dash+xml"}, mpd))
        self.fake.set("/play/src/license/9", (200, {}, b"KEYS"))

    def get(self, location, **headers):
        """(status, content type, body) of an address coax redirected to, as a player that sends no token."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", location[location.index("/client/"):], headers=headers)
        response = conn.getresponse()
        return response.status, response.getheader("Content-Type"), response.read()

    def test_a_self_contained_dash_manifest_is_served_by_coax(self):
        self.self_served(MPD)
        row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
        self.assertEqual([s["drm"]["type"] for s in row["streams"] if "drm" in s], ["widevine"])
        with remote():
            status, _, location = self.drm("/3/widevine/manifest")
            self.assertEqual(status, 302)
            self.assertTrue(location.startswith("http://coax:7780/client/v1/drm/3/widevine/manifest.mpd?t="), location)
            self.assertEqual(self.get(location), (200, "application/dash+xml", MPD))
            # The address is for this channel only, and needs its token away from home.
            self.assertEqual(self.get(location.replace("/drm/3/", "/drm/2/"))[0], 401)
            self.assertEqual(self.get(location.partition("?")[0])[0], 401)
        self.assertEqual([r["channel"] != "" for r in self.rows()], [True])

    def test_at_home_without_an_account_the_address_has_no_token(self):
        self.self_served(MPD)
        self.app.users = auth.Users(tempfile.mkdtemp(dir=self.dir))
        status, _, location = self.drm("/3/widevine/manifest", token=False)
        self.assertEqual((status, location), (302, "http://coax:7780/client/v1/drm/3/widevine/manifest.mpd"))
        self.assertEqual(self.get(location), (200, "application/dash+xml", MPD))

    def test_a_dash_manifest_that_lists_its_segments_is_served_by_coax(self):
        self.self_served(b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet><Representation id="v">'
                         b'<SegmentList><Initialization sourceURL="https://8.8.8.8/i.mp4"/>'
                         b'<SegmentURL media="https://8.8.8.8/1.m4s"/></SegmentList>'
                         b'</Representation></AdaptationSet></Period></MPD>')
        self.assertEqual(self.drm("/3/widevine/manifest")[0], 302)

    def test_a_dash_manifest_that_needs_fastchannels_is_refused(self):
        period = b'<Period><AdaptationSet><Representation id="v">%s</Representation></AdaptationSet></Period>'
        for inside in (b'<SegmentTemplate media="seg/$Number$.m4s"/>',      # relative: the player would ask coax
                       b'<SegmentTemplate media="http://192.168.1.5/$Number$.m4s"/>',   # not reachable from away
                       b'<SegmentBase indexRange="0-99"/>',                 # the manifest's own address is the file
                       b'<SegmentList><SegmentURL mediaRange="0-99"/></SegmentList>',          # and here, by range
                       b'<SegmentList><Initialization range="0-9"/><SegmentURL media="https://8.8.8.8/1.m4s"/></SegmentList>',
                       b'<SegmentList><SegmentURL media="http://192.168.1.5/1.m4s"/></SegmentList>',
                       b'<BaseURL>/proxy/</BaseURL>'):
            self.self_served(b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">' + period % inside + b"</MPD>")
            self.assertStep(self.drm("/3/widevine/manifest"), 424, "manifest: FastChannels answered HTTP 200")
        clock = b'<UTCTiming schemeIdUri="urn:mpeg:dash:utc:%s:2014" value="%s"/>'
        for scheme, value, status in ((b"http-iso", b"http://192.168.1.5/clock", 424), (b"http-xsdate", b"/time", 424),
                                      (b"http-head", b"https://8.8.8.8/a http://192.168.1.5/b", 424),
                                      (b"http-iso", b"https://8.8.8.8/clock", 302), (b"direct", b"2026-01-01T00:00:00Z", 302)):
            self.self_served(MPD.replace(b"<Period>", clock % (scheme, value) + b"<Period>"))
            self.assertEqual(self.drm("/3/widevine/manifest")[0], status, (scheme, value))
        for body in (b"#EXTM3U\n", b"<html/>", b"<MPD"):
            self.self_served(body)
            self.assertStep(self.drm("/3/widevine/manifest"), 424, "manifest: FastChannels answered HTTP 200")

    def test_a_manifest_fastchannels_serves_itself_is_not_named(self):
        cdn = FakeProvider()
        self.addCleanup(cdn.close)
        playlist = b'#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x",KEYFORMAT="com.apple.streamingkeydelivery"\n'
        cdn.set("/x.m3u8", (200, {}, playlist))
        channel = {"source_name": "src", "source_channel_id": "9", "license_url": FP + "/license",
                   "server_certificate_url": FP + "/certificate"}
        self.fake.set("/api/channels/9/preview", (200, {"Content-Type": "application/json"}, json.dumps(
            {"play_url": "/play/src/9.m3u8", "preview_url": FP + ".m3u8", "channel": channel}).encode()))
        provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
        for answer, want in (((302, {"Location": cdn.url + "/x.m3u8"}, b""), ["fairplay"]), ((200, {}, playlist), []),
                             ((503, {}, b""), [])):   # the last: what is known of this manifest stands
            self.fake.set(FP + ".m3u8", answer)
            fastchannels.resolve(provider, "9")
            row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
            self.assertEqual([s["drm"]["type"] for s in row["streams"] if "drm" in s], want, answer[0])
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 404)

    def test_the_stored_certificate_when_there_is_no_address(self):
        self.resolve(FAIRPLAY, server_certificate_url="https://8.8.8.8/cert", server_certificate="Q0VSVA==")
        self.assertEqual(self.drm("/3/fairplay/certificate"), (200, b"CERT", None))
        self.assertEqual(self.fake.requests, [])
        self.resolve(FAIRPLAY, server_certificate_url="", server_certificate="Q")
        self.assertStep(self.drm("/3/fairplay/certificate"), 424, "certificate: the stored certificate cannot be read")

    def test_the_certificate_is_kept_an_hour(self):
        self.fake.set(FP + "/certificate", (503, {}, b""), (200, {}, b"CERT"), (200, {}, b"NEW"))
        self.assertEqual([self.drm("/3/fairplay/certificate")[:2] for _ in range(3)][1:], [(200, b"CERT")] * 2)
        kept = self.app.drm._certificates
        for key, (until, body) in list(kept.items()):
            self.assertAlmostEqual(until - time.monotonic(), 3600, delta=30)
            kept[key] = (time.monotonic(), body)
        self.assertEqual(self.drm("/3/fairplay/certificate")[1], b"NEW")

    def test_who_may_ask(self):
        self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST, token=False)[0], 200)   # home, no accounts needed
        self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST, token=False, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST, token="nope")[0], 401)
        with remote():
            for path, body in (("manifest", None), ("certificate", None), ("license", KEY_REQUEST)):
                self.assertEqual(self.drm("/3/fairplay/" + path, body, token=False)[0], 401)
        self.assertEqual(len(self.fake.requests), 1)

    def test_only_a_channel_a_lineup_offers(self):
        for path in ("/99/fairplay/manifest", "/1/fairplay/manifest", "/3/playready/manifest", "/3/widevine/certificate"):
            self.assertEqual(self.drm(path)[0], 404, path)
        self.assertEqual(self.drm("/99/fairplay/license", KEY_REQUEST)[0], 404)
        for change in (lambda cfg: cfg["lineups"][0]["channels"].remove(3),
                       lambda cfg: cfg["channels"][-1].update(enabled=False),
                       lambda cfg: cfg["lineups"][0].update(enabled=False)):
            self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
            before = self.app.store.get()
            self.mutate(change)
            for path, body in (("manifest", None), ("certificate", None), ("license", KEY_REQUEST)):
                self.assertStep(self.drm("/3/fairplay/" + path, body), 404, "unknown channel 3")
            self.mutate(lambda cfg: cfg.update(channels=before["channels"], lineups=before["lineups"]))
        self.assertEqual({r["key"] for r in self.fake.requests}, {FP + ".m3u8"})

    def test_a_game_channel(self):
        self.store_game(6000, streams=[{"provider": "fc1", "stream_id": "9"}])
        self.assertEqual(self.drm("/1000006000/fairplay/manifest")[0], 302)

    def test_a_key_request_too_large_or_empty(self):
        self.assertEqual(self.drm("/3/fairplay/license", b"x" * (128 << 10))[0], 200)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.putrequest("POST", "/client/v1/drm/3/fairplay/license")
        conn.putheader("Authorization", "Bearer " + self.token)
        conn.putheader("Content-Length", str((128 << 10) + 1))
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)   # before the body is read
        self.assertEqual(self.drm("/3/fairplay/license", b"")[0], 400)
        self.assertEqual(len(self.fake.requests), 1)


class NoOtherAddressTests(RelayCase):
    """Review Focus 8: the relay asks only what was stored, and nobody is sent to a private address."""

    def test_an_address_in_the_request_changes_nothing(self):
        other = FakeProvider()
        self.addCleanup(other.close)
        self.drm("/3/fairplay/manifest?url=%s/x&server=%s" % (other.url, other.url))
        self.drm("/3/fairplay/license?license_url=%s/x" % other.url, json.dumps({"license_url": other.url}).encode(),
                 **{"X-Forwarded-Host": other.url[7:]})
        self.assertEqual(other.requests, [])
        self.assertEqual((self.fake.requests[0]["key"], self.fake.requests[0]["query"]), (FP + ".m3u8", {}))
        self.assertEqual(self.fake.requests[1]["key"], FP + "/license")   # a POST's key is its whole address

    def test_a_redirect_to_a_private_address(self):
        other = FakeProvider()
        self.addCleanup(other.close)
        for address in (other.url + "/x", "/play/other.m3u8", "http://192.168.1.1/x", "http://169.254.169.254/latest",
                        "http://100.64.0.9/x", "http://[::1]/x", "http://[::ffff:10.0.0.1]/x", "//10.0.0.1/x",
                        "http://localhost/x", "http://8.8.8.8@10.0.0.1/x", "http://10.0.0.1\\@8.8.8.8/x",
                        "file:///etc/passwd", "ftp://8.8.8.8/x", "javascript:alert(1)"):
            self.fake.set(FP + ".m3u8", (302, {"Location": address}, b""))
            self.assertStep(self.drm("/3/fairplay/manifest"), 424, "manifest: FastChannels gave no public address")
        self.assertEqual(other.requests, [])
        self.assertEqual({r["key"] for r in self.fake.requests}, {FP + ".m3u8"})
        self.assertEqual(self.rows(), [])

    def test_a_name_is_looked_up_before_the_player_gets_it(self):
        self.fake.set(FP + ".m3u8", (302, {"Location": "https://cdn.example/x"}, b""))
        real = socket.getaddrinfo
        for found, status in (("10.0.0.7", 424), ("8.8.8.8", 302)):
            with mock.patch.object(socket, "getaddrinfo", lambda host, *a, **k: [(2, 1, 6, "", (found, 0))]
                                   if host == "cdn.example" else real(host, *a, **k)):
                self.assertEqual(self.drm("/3/fairplay/manifest")[0], status)

    def test_a_certificate_or_license_redirect_is_not_followed(self):
        other = FakeProvider()
        self.addCleanup(other.close)
        for step, body in (("certificate", None), ("license", KEY_REQUEST)):
            self.fake.set(FP + "/" + step, (307, {"Location": other.url + "/x"}, b""))
            self.assertStep(self.drm("/3/fairplay/" + step, body), 424, step + ": FastChannels answered HTTP 307")
        self.assertEqual(other.requests, [])

    def test_a_stored_address_off_fastchannels(self):
        self.resolve(FAIRPLAY, preview_url=CDN)   # the source's own: the player gets it, nothing is asked
        self.assertEqual(self.drm("/3/fairplay/manifest"), (302, b"", CDN))
        self.resolve(FAIRPLAY, preview_url="http://192.168.1.1/x")
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 424)
        for more in ({"license_url": "https://8.8.8.8/fairplay/license"}, {"server_certificate_url": "https://8.8.8.8/cert"}):
            self.resolve(FAIRPLAY, **more)
            self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST)[0], 404)
        self.assertEqual(self.fake.requests, [])


class FailureTests(RelayCase):
    STEPS = (("manifest", ".m3u8", None), ("certificate", "/certificate", None), ("license", "/license", KEY_REQUEST))

    def test_a_refusal_names_the_step_and_status_only(self):
        for step, path, body in self.STEPS:
            self.fake.set(FP + path, (403, {}, b"secret account details"))
            self.assertStep(self.drm("/3/fairplay/" + step, body), 424, step + ": FastChannels answered HTTP 403")
        self.fake.set(FP + ".m3u8", (200, {}, b"#EXTM3U"))   # served by FastChannels itself: no address for the player
        self.assertStep(self.drm("/3/fairplay/manifest"), 424, "manifest: FastChannels answered HTTP 200")
        self.fake.set(FP + "/license", (200, {}, b""))
        self.assertStep(self.drm("/3/fairplay/license", KEY_REQUEST), 424, "license: FastChannels sent an empty answer")
        self.assertEqual(self.rows(), [])

    def test_fastchannels_down(self):
        self.fake.close()
        for step, _path, body in self.STEPS:
            self.assertStep(self.drm("/3/fairplay/" + step, body), 424, step + ": FastChannels did not answer")

    def test_fastchannels_too_slow_or_too_large(self):
        with mock.patch.object(drmrelay, "MAX_ANSWER", 3):
            self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST)[0], 424)
        self.fake.delays[FP + "/license"] = 1
        with mock.patch.object(drmrelay, "DEADLINE", 0.2):
            self.assertStep(self.drm("/3/fairplay/license", KEY_REQUEST), 424, "license: FastChannels did not answer")


class StatusTests(RelayCase):
    def test_a_play_has_a_row_for_two_minutes_after_its_last_key(self):
        self.drm("/3/fairplay/certificate")
        self.assertEqual(self.rows(), [])
        self.drm("/3/fairplay/manifest")
        row, = self.rows()
        self.assertEqual((row["user"], row["device"], row["channel"], row["uid"], row["system"], row["client_ip"]),
                         ("Sam", "Den TV", "FC One", 3, "fairplay", "127.0.0.1"))
        self.assertTrue({"started", "seen"}.isdisjoint(row))
        self.assertEqual([l["used"] for l in self.request("GET", "/api/status")[1]["lines"] if l["provider"] == "fc1"], [0])
        play, = self.app.drm._plays.values()
        play.update(started=play["started"] - 100, seen=play["seen"] - 100)
        self.drm("/3/fairplay/license", KEY_REQUEST)
        play["seen"] -= 100
        self.assertGreaterEqual(self.rows()[0]["seconds"], 100)   # the key kept the row
        play["seen"] -= 20
        self.assertEqual(self.rows(), [])
        self.drm("/3/fairplay/license", KEY_REQUEST)
        self.assertLess(self.rows()[0]["seconds"], 100)   # a new play

    def test_both_forms_of_the_manifest_count_the_same(self):
        seen = []
        for query in ("", "?as=json"):
            self.app.drm._plays.clear()
            audited = len(audit.read(self.store.data_dir))
            self.drm("/3/fairplay/manifest" + query)
            row, = self.rows()
            seen.append({k: v for k, v in row.items() if k != "seconds"})
            self.assertEqual(len(audit.read(self.store.data_dir)), audited)
        self.assertEqual(seen[0], seen[1])

    def test_old_plays_go_without_the_status_page(self):
        drm = self.app.drm
        drm.note("Sam", None, "10.0.0.5", 3, "One", "fairplay")
        next(iter(drm._plays.values()))["seen"] -= drmrelay.PLAY_FOR
        drm.note("Sam", None, "10.0.0.6", 3, "One", "fairplay")
        self.assertEqual(list(drm._plays), [("Sam", "10.0.0.6")])

    def test_one_row_per_device(self):
        note = self.app.drm.note
        note("Sam", {"id": "d1", "name": "Den TV"}, "10.0.0.5", 3, "One", "fairplay")
        note("Sam", {"id": "d2", "name": "Phone"}, "10.0.0.5", 3, "One", "fairplay")
        note("Sam", {"id": "d1", "name": "Den TV"}, "10.0.0.5", 4, "Two", "fairplay")
        note("local", None, "10.0.0.6", 4, "Two", "widevine")
        self.assertEqual([(r["device"], r["channel"], r["key"]) for r in self.rows()],
                         [("Den TV", "Two", "Sam~d1"), ("Phone", "One", "Sam~d2"), ("", "Two", "local~10.0.0.6")])

    def test_a_key_is_no_change_in_the_audit(self):
        self.drm("/3/fairplay/license", KEY_REQUEST)
        self.assertEqual([r for r in audit.read(self.store.data_dir) if r["event"] == "change" and "/drm/" in r["path"]], [])
