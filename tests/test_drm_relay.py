"""The DRM relay (/client/v1/drm) against the real HTTP server and a fake FastChannels on 127.0.0.1. Public addresses are
literal IPs, so nothing is looked up, and the relay never opens one."""
import gzip
import http.client
import json
import socket
import tempfile
import threading
import time
import types
import unittest
import xml.etree.ElementTree as ET
from unittest import mock
from urllib.parse import urljoin

from app import audit
from app import auth
from app import drmrelay, rewind
from app import egress
from app import hub as hubmod
from app import renditions, share
from app import report
from app import viewers
from app.providers import catalog
from app.providers import fastchannels
from app.providers import net
from app.recordings import recorder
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


DASH = "https://8.8.8.8/live/ch/manifest.mpd?token=abc"
DASH_MPD = b"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013" type="dynamic">
<Location>https://8.8.8.8/live/ch/manifest.mpd?token=next</Location>
<PatchLocation>https://8.8.8.8/live/ch/patch</PatchLocation>
<BaseURL>https://8.8.4.4/a/</BaseURL>
<Period id="p1"><BaseURL>p1/</BaseURL>
<AdaptationSet mimeType="video/mp4">
<ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed" cenc:default_KID="k"><cenc:pssh>AAAA</cenc:pssh></ContentProtection>
<SegmentTemplate timescale="90000" initialization="$RepresentationID$/init.mp4" media="$RepresentationID$/$Number$.m4s?x=1" startNumber="1" duration="180000"/>
<Representation id="v1" bandwidth="1000000" height="720"/>
<Representation id="v2" bandwidth="5000000" height="1080"><BaseURL>hd/</BaseURL></Representation>
</AdaptationSet>
<AdaptationSet mimeType="audio/mp4"><Representation id="a" bandwidth="96000"><BaseURL>audio.mp4</BaseURL><SegmentBase indexRange="0-99"/></Representation></AdaptationSet>
</Period>
<Period id="p2">
<AdaptationSet mimeType="video/mp4"><Representation id="v1" bandwidth="1000000" height="720">
<SegmentTemplate timescale="1000" media="../t/$Time$.m4s" initialization="/i/init.mp4"><SegmentTimeline><S t="0" d="2000" r="2"/></SegmentTimeline></SegmentTemplate>
</Representation></AdaptationSet>
</Period>
<UTCTiming schemeIdUri="urn:mpeg:dash:utc:http-xsdate:2014" value="https://8.8.8.8/time"/>
</MPD>"""
MPD = (b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><BaseURL>https://8.8.8.8/live/</BaseURL><AdaptationSet>'
       b'<SegmentTemplate initialization="https://8.8.8.8/i.mp4" media="https://8.8.8.8/$Number$.m4s"/>'
       b'<Representation id="v"/></AdaptationSet></Period></MPD>')


class ManifestDeadlineTests(unittest.TestCase):
    def test_manifest_passes_the_shorter_deadline_to_transport(self):
        with mock.patch.object(drmrelay, "at_fastchannels", return_value=True), \
                mock.patch.object(time, "monotonic", return_value=100), mock.patch.object(net, "send") as send:
            send.return_value.is_redirect = True
            send.return_value.headers = {"Location": CDN}
            for end in (101, 1000):
                self.assertEqual(drmrelay.Relay().manifest({}, {"manifest": "https://example.org/a"}, deadline=end), CDN)
                self.assertEqual(send.call_args.kwargs["deadline"], min(end, 100 + drmrelay.DEADLINE))


class RelayCase(ClientApiCase, PvrChannelsCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeProvider()
        self.addCleanup(self.fake.close)
        # The probe of the source's playlist would leave the machine; WarpTests, whose source is fake, run it.
        self.probe = mock.patch.object(drmrelay, "probe_hls", return_value=(False, False))
        self.probe.start()
        self.addCleanup(mock.patch.stopall)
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

    def limit_one(self):
        """Channel 3's source takes one stream at once."""
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1").update(sources={"sling": {"limit": 1}}))
        for patch in (mock.patch.object(catalog, "find_stream", side_effect=lambda pid, sid: {"stream_id": sid, "group": self.groups[sid]}),
                      mock.patch.object(self.app, "hub", hubmod.Hub(self.store.get))):
            patch.start()
            self.addCleanup(patch.stop)
        self.groups = {"9": "Sling Freestream", "10": "Fubo TV"}
        self.app.hub.outside = lambda: self.app.drm.held() + self.app.recorders.active()
        self.other = self.login(device_name="Phone")[1]["token"]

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

    def test_the_log_says_how_far_a_play_got(self):
        with self.assertLogs("coax.server", "INFO") as logs:
            for step, body in (("manifest", None), ("certificate", None), ("license", KEY_REQUEST)):
                self.drm("/3/fairplay/" + step, body)
            self.fake.set(FP + "/license", (403, {}, b"no: token=abc"))
            self.drm("/3/fairplay/license", KEY_REQUEST)
            self.drm("/3/fairplay/license", KEY_REQUEST)   # a new try, so a new line
            self.fake.set(FP + "/certificate", (503, {}, b"no: token=abc"))
            self.app.drm._certificates.clear()
            self.drm("/3/fairplay/certificate")
        name = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)["name"]
        self.assertEqual([r.getMessage() for r in logs.records], [
            "[%s] fairplay %s 127.0.0.1 (Den TV, app)%s" % (name, what, why) for what, why in (
                ("manifest ready for", ""), ("certificate ready for", ""), ("license ready for", ""),
                *[("license failed for", ": license: FastChannels answered HTTP 403")] * 2,
                ("certificate failed for", ": certificate: FastChannels answered HTTP 503"))])
        cleaned = [report.scrubber(self.store.get())(r.getMessage()) for r in logs.records]
        self.assertEqual(["> (app)" in line and "Den" not in line for line in cleaned], [True] * len(cleaned), cleaned)   # not whose device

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

    def test_fairplay_key_uri_is_scoped_to_one_license_request(self):
        header = {"X-FC-Key-URI": "skd://example/key%202?part=5"}
        with remote():
            self.assertEqual(self.drm("/3/fairplay/manifest", **header)[0], 302)
            self.assertNotIn("X-FC-Key-URI", self.fake.requests[-1]["headers"])
            self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST, **header)[0], 200)
            sent = self.fake.requests[-1]
            self.assertEqual(sent["body"], KEY_REQUEST)
            self.assertEqual(sent["headers"]["X-FC-Key-URI"], header["X-FC-Key-URI"])
            self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST)[0], 200)
            self.assertNotIn("X-FC-Key-URI", self.fake.requests[-1]["headers"])
        self.fake.set("/play/src/license/9", (200, {}, b"KEYS"))
        self.resolve(WIDEVINE)
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST, **header)[0], 200)
        self.assertNotIn("X-FC-Key-URI", self.fake.requests[-1]["headers"])

    def test_unusable_key_uri_is_not_forwarded(self):
        found = {"license": self.fake.url + FP + "/license", "headers": {}}
        for uri in ("skd://", "skd://bad name", "skd://a\rb", "skd://é", "https://example", "skd://" + "a" * 4091):
            self.assertIs(drmrelay.with_key_uri(found, uri), found)
        other = dict(found, license=self.fake.url + "/play/src/license/9")
        self.assertIs(drmrelay.with_key_uri(other, "skd://item"), other)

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

    def test_a_backup_plays_with_the_system_the_main_stream_lacks(self):
        """ESPN2: Widevine at its own source, FairPlay only at the backup's."""
        self.resolve(dict(WIDEVINE, preview_url="/play/main/9.mpd", license_url="/play/main/license"))
        backup = dict({"license_headers": {}}, **FAIRPLAY, widevine={k: v for k, v in WIDEVINE.items() if k != "xmltv_id"})
        with fastchannels.state_lock("fc1"):
            state = fastchannels.load_state("fc1")
            fastchannels.save_state("fc1", dict(state, resolved=dict(state["resolved"], **{"10": backup})))
        self.mutate(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 3)["streams"].append(
            {"provider": "fc1", "stream_id": "10", "license_type": "fairplay"}))   # as its catalog says
        self.fake.set("/play/main/9.mpd", (302, {"Location": "https://8.8.8.8/w.mpd"}, b""))
        self.fake.set("/play/main/license", (200, {}, b"KEYS"))
        row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
        self.assertEqual([(s["kind"], s["drm"]["type"]) for s in row["streams"]], [("dash", "widevine"), ("hls", "fairplay")])
        self.assertEqual(self.drm("/3/fairplay/manifest"), (302, b"", CDN))
        self.assertEqual(self.drm("/3/fairplay/certificate"), (200, b"CERT", None))
        self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST), (200, b"\x00CKC\xff", None))
        self.assertEqual(self.drm("/3/widevine/manifest"), (302, b"", "https://8.8.8.8/w.mpd"))
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST), (200, b"KEYS", None))
        self.assertEqual([(r["key"], r["headers"].get("X-Source-Secret")) for r in self.fake.requests],
                         [(FP + ".m3u8", None), (FP + "/certificate", None), (FP + "/license", None),
                          ("/play/main/9.mpd", None), ("/play/main/license", "s")])   # each key at its own source

    def test_a_play_stays_with_the_stream_it_started_with(self):
        other = "/play/other/fairplay"
        two = dict({"license_headers": {}}, **{k: v.replace(FP, other) if isinstance(v, str) else v for k, v in FAIRPLAY.items()})
        self.fake.set(other + ".m3u8", (302, {"Location": "https://8.8.8.8/other.m3u8"}, b""))
        self.fake.set(other + "/license", (200, {}, b"OTHER"))

        def store(**entries):
            with fastchannels.state_lock("fc1"):
                fastchannels.save_state("fc1", dict(fastchannels.load_state("fc1"), resolved=entries))
        first = fastchannels.load_state("fc1")["resolved"]["9"]
        self.mutate(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 3)["streams"].append({"provider": "fc1", "stream_id": "10"}))
        store(**{"10": two})
        self.assertEqual(self.drm("/3/fairplay/manifest")[2], "https://8.8.8.8/other.m3u8")
        store(**{"9": first, "10": two})   # the main stream has it too by now
        self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST)[:2], (200, b"OTHER"))
        self.assertEqual(self.drm("/3/fairplay/manifest")[2], CDN)   # a new play
        self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST)[:2], (200, b"\x00CKC\xff"))
        store(**{"10": two})   # and lost it: no keys of the other one
        self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST)[0], 404)
        self.assertEqual(self.drm("/3/fairplay/manifest")[2], "https://8.8.8.8/other.m3u8")

    def test_a_manifest_asked_for_again_stays_with_its_stream(self):
        entry = dict({"license_headers": {}}, **WIDEVINE, manifest_own=True)
        two = dict(entry, preview_url="/play/other/9.mpd")
        for path in ("/play/src/9.mpd", "/play/other/9.mpd"):
            self.fake.set(path, (200, {"Content-Type": "application/dash+xml"}, MPD))
        self.mutate(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 3)["streams"].append({"provider": "fc1", "stream_id": "10"}))

        def store(**entries):
            with fastchannels.state_lock("fc1"):
                fastchannels.save_state("fc1", dict(fastchannels.load_state("fc1"), resolved=entries))
        store(**{"9": entry, "10": two})
        location = self.drm("/3/widevine/manifest")[2]
        self.assertEqual(self.get(location)[0], 200)
        store(**{"10": two})
        self.assertEqual(self.get(location)[0], 404)   # not the other one's
        self.assertNotIn("/play/other/9.mpd", [r["key"] for r in self.fake.requests])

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

    def test_mpd_restores_a_lost_play_but_not_one_the_viewer_left(self):
        self.self_served(MPD)
        location = self.drm("/3/widevine/manifest")[2]
        relay = self.app.drm
        (viewer, *fields), = relay.held()
        relay.current(viewer)["seen"] -= drmrelay.HELD_FOR
        self.assertEqual(relay.held(), [])
        self.assertEqual(self.get(location)[0], 200)
        self.assertEqual(relay.held(), [(viewer, *fields)])
        relay.switched(viewer, relay.current(viewer))
        self.assertEqual(self.get(location)[0], 200)
        self.assertEqual(relay.held(), [])

    def test_mpd_redirect_renews_the_play_without_replacing_cues(self):
        self.self_served(MPD)
        location = self.drm("/3/widevine/manifest")[2]
        relay = self.app.drm
        viewer, = self.app.ads._sources
        play = relay.current(viewer)
        play["seen"] -= drmrelay.PLAY_FOR
        self.assertFalse(relay.audience(3, play["source"]))
        self.fake.set("/play/src/9.mpd", (302, {"Location": DASH}, b""))
        self.app.ads._sources[viewer]["evidence"]["marked"] = True
        self.assertEqual(self.get(location)[0], 302)
        self.assertTrue(self.app.ads._sources[viewer]["evidence"]["marked"])
        self.assertEqual(relay.audience(3, play["source"]), {viewer})

    def test_mpd_redirect_checks_each_new_address_and_keeps_cues(self):
        self.self_served(MPD)
        location = self.drm("/3/widevine/manifest")[2]
        viewer, = self.app.ads._sources
        play = self.app.drm.current(viewer)
        marked = MPD.replace(b"<Period>", b'<Period><EventStream schemeIdUri="urn:scte:35"/>')
        for suffix, body, allowed in (("1", MPD, True), ("2", marked, False), ("3", MPD, False)):
            target = DASH + suffix
            self.fake.set("/play/src/9.mpd", (302, {"Location": target}, b""))
            self.assertEqual(self.get(location)[0], 302)
            self.assertIs(self.app.ads._sources[viewer]["play"], play)
            with mock.patch.object(renditions, "read", return_value=(200, body, target, None)) as read:
                self.assertEqual(self.app.ads.handoff(viewer, 3, None), (allowed, None))
                self.assertEqual(read.call_args.args[1], target)

    def test_delayed_mpd_redirect_cannot_replace_a_new_play_after_refresh(self):
        self.self_served(MPD)
        location = self.drm("/3/widevine/manifest")[2]
        viewer, = self.app.ads._sources
        refresh = self.app.drm.refresh

        def delayed(*args):
            self.assertTrue(refresh(*args))
            self.self_served(MPD)
            self.assertEqual(self.drm("/3/widevine/manifest")[0], 302)
            return True

        self.fake.set("/play/src/9.mpd", (302, {"Location": DASH}, b""))
        with mock.patch.object(self.app.drm, "refresh", delayed):
            self.assertEqual(self.get(location)[0], 302)
        source = self.app.ads._sources[viewer]
        self.assertIs(source["play"], self.app.drm.current(viewer))
        self.assertNotIn("url", source)

    def test_delayed_license_cannot_renew_a_replacement_mpd(self):
        self.self_served(MPD)
        self.drm("/3/widevine/manifest")
        viewer, = self.app.ads._sources

        def delayed(*args):
            self.assertEqual(self.drm("/3/widevine/manifest")[0], 302)
            self.app.drm.current(viewer)["seen"] -= drmrelay.PLAY_FOR
            return b"KEYS"

        with mock.patch.object(self.app.drm, "license", delayed):
            self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST)[0], 200)
        self.assertEqual(self.rows(), [])

    def test_delayed_mpd_leaves_replacement_hls_play_alone(self):
        self.resolve(FAIRPLAY, widevine=dict({k: v for k, v in WIDEVINE.items() if k != "xmltv_id"}, manifest_own=True))
        self.fake.set("/play/src/9.mpd", (200, {"Content-Type": "application/dash+xml"}, MPD))
        location = self.drm("/3/widevine/manifest")[2]
        manifest = self.app.drm.manifest

        def delayed(*args, **kwargs):
            with mock.patch.object(self.app.drm, "manifest", manifest), remote():
                self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
            return b'<MPD><EventStream schemeIdUri="urn:scte:scte35:2014:xml"/></MPD>'

        with mock.patch.object(self.app.drm, "manifest", delayed):
            self.assertEqual(self.get(location)[0], 200)
        viewer, = self.app.ads._sources
        self.assertFalse(self.app.ads._sources[viewer].get("dash"))
        self.assertEqual(self.app.drm.current(viewer)["system"], "fairplay")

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

    def test_later_mpd_cues_block_handoff_after_license_resume(self):
        self.self_served(MPD)
        _, _, location = self.drm("/3/widevine/manifest")
        self.assertEqual(self.get(location)[0], 200)
        viewer, = self.app.ads._sources
        self.assertFalse(self.app.ads._sources[viewer]["evidence"]["marked"])
        self.app.drm.current(viewer)["seen"] -= drmrelay.PLAY_FOR
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST)[0], 200)
        self.self_served(MPD.replace(b"<Period>", b'<Period><EventStream schemeIdUri="urn:scte:35"/>'))
        self.assertEqual(self.get(location)[0], 200)
        self.assertEqual(self.app.ads.handoff(viewer, 3, None), (False, None))
        self.assertTrue(self.app.ads._sources[viewer]["evidence"]["marked"])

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

    def test_manifest_updates_are_logged_only_when_they_fail_and_not_each_time(self):
        self.self_served(MPD)
        _, _, location = self.drm("/3/widevine/manifest")
        with self.assertNoLogs("coax.server", "INFO"):
            self.assertEqual([self.get(location)[0] for _ in range(3)], [200] * 3)
        self.fake.set("/play/src/9.mpd", (503, {}, b"no"))
        with self.assertLogs("coax.server", "INFO") as logs:
            self.assertEqual([self.get(location)[0] for _ in range(3)], [424] * 3)
        self.assertEqual([r.getMessage().partition("] ")[2] for r in logs.records],
                         ["widevine manifest update failed for 127.0.0.1 (Den TV, app): manifest: FastChannels answered HTTP 503"])

    def test_a_failure_is_news_again_after_a_minute(self):
        relay = drmrelay.Relay()
        with mock.patch.object(drmrelay.time, "monotonic", return_value=0) as clock:
            for now, line, news in ((0, "a", True), (59, "a", False), (59, "b", True), (61, "a", True), (118, "b", False)):
                clock.return_value = now
                self.assertEqual(relay.is_news(line), news, (now, line))

    def test_a_stream_that_goes_while_a_player_asks_on_is_logged_once(self):
        self.self_served(MPD)
        _, _, location = self.drm("/3/widevine/manifest")
        self.resolve(FAIRPLAY)
        with self.assertLogs("coax.server", "INFO") as logs:
            self.assertEqual([self.get(location)[0] for _ in range(3)], [404] * 3)
        self.assertEqual([r.getMessage().partition("] ")[2] for r in logs.records], [
            "widevine manifest update failed for 127.0.0.1 (Den TV, app): the channel has no such stream, or no longer the one this play started with"])

    def test_a_channel_named_by_its_address_is_not_named_in_the_log(self):
        for name, logged in (("http://source.example/live/1.m3u8?hdnts=abc", "unnamed channel"), ("One\r\nTwo", "One Two"),
                             ("News http://source.example/u/p/1.ts", "News"), ("http%3A%2F%2Fsource.example%2F1", "unnamed channel")):
            self.mutate(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 3).update(name=name))
            with self.assertLogs("coax.server", "INFO") as logs:
                self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
                self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST)[0], 404)
            self.assertEqual([r.getMessage().partition(" failed")[0] for r in logs.records],
                             ["[%s] fairplay manifest ready for 127.0.0.1 (Den TV, app)" % logged, "[%s] widevine license" % logged])

    def test_the_log_names_the_app_of_a_player_without_a_device(self):
        """By its User-Agent, which is any text: on one line, not endless, and without a URL or a login, also where it is cut."""
        self.mutate(lambda cfg: cfg["providers"][0]["lines"][0].update(username="hunter2-secret", password="pw-of-line-1"))
        for agent, logged in ((None, ""), ("Kodi/21.2 (Linux)", " (Kodi/21.2 (Linux))"), ("A\tB\x1b[31mC", " (A B[31mC)"),
                              ("x" * 200, " (%s)" % ("x" * 100)), ("App http://source.example/u/p", " (App)"),
                              ("http%3A%2F%2Fsource.example%2F1", ""), ("x" * 88 + " hunter2-secret/pw-of-line-1 z", ""),
                              ("x" * 88 + " /pw-of-line-1 z", " (%s /******** z)" % ("x" * 88))):
            with self.assertLogs("coax.server", "INFO") as logs:
                self.assertEqual(self.drm("/3/fairplay/certificate", token=False, **{"User-Agent": agent} if agent else {})[0], 200)
            self.assertEqual([r.getMessage().partition("ready for ")[2] for r in logs.records], ["127.0.0.1" + logged])

    def test_the_log_names_a_device_without_an_address(self):
        for name, logged in (("Den http://source.example/u/p", "Den, app"), ("http%3A%2F%2Fsource.example%2F1", "app"),
                             ("Den password=x", "Den password=********, app")):
            self.token = self.login(device_name=name)[1]["token"]
            with self.assertLogs("coax.server", "INFO") as logs:
                self.drm("/3/fairplay/certificate")
            self.assertEqual([r.getMessage().partition("ready for ")[2] for r in logs.records], ["127.0.0.1 (%s)" % logged])

    def test_the_log_names_a_stream_that_is_not_there(self):
        with self.assertLogs("coax.server", "INFO") as logs:
            self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST)[0], 404)
        self.assertEqual([r.getMessage().partition("] ")[2] for r in logs.records], [
            "widevine license failed for 127.0.0.1 (Den TV, app): the channel has no such stream, or no longer the one this play started with"])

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


MASTER = b"""#EXTM3U
#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="skd://key/1",KEYFORMAT="com.apple.streamingkeydelivery"
#EXT-X-CONTENT-STEERING:SERVER-URI="https://8.8.8.8/steer"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="English",URI="audio/en"
#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1920x1080,AUDIO="a"
hi.m3u8?q=1
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,AUDIO="a"
https://8.8.4.4/lo
"""
VARIANT = b"""#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:7
#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://key/1",KEYFORMAT="com.apple.streamingkeydelivery"
#EXT-X-MAP:URI="init.mp4"
#EXT-X-DATERANGE:ID="ad",X-ASSET-URI="https://8.8.8.8/ad"
#EXTINF:6.0,
seg7.m4s
"""


WIDEVINE_KEY = (b'METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,AAAAOHBzc2gAAAAA7e+LqXnWSs6jyCfc1R0h7Q==",'
                b'KEYID=0x00112233445566778899aabbccddeeff,KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"')
START = b"#EXT-X-START:TIME-OFFSET=2.036,PRECISE=YES"


class RewindTests(RelayCase):
    """drm.rewind: what a play that starts in the past teaches about its source."""

    def flags(self):
        row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
        return [s["drm"].get("rewind") for s in row["streams"] if s.get("drm", {}).get("type") == "fairplay"]

    def test_a_long_live_window_changes_the_logo_but_keeps_the_source_address(self):
        self.mutate(lambda cfg: next(ch for ch in cfg["channels"] if ch["id"] == 3).update(logo="https://example.org/icon.png"))

        def logo():
            return next(r["logo"] for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)

        plain = logo()
        self.assertIn("/logo?u=", plain)
        drmrelay.probe_hls.side_effect = lambda provider, url, kept: kept.append(600.0) or (False, False)
        self.assertEqual(self.drm("/3/fairplay/manifest"), (302, b"", CDN))
        self.assertEqual(logo(), plain + "&b=rewind")

    def depth(self):
        row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
        return next((s["drm"]["rewind_seconds"] for s in row["streams"] if "rewind_seconds" in s.get("drm", {})), None)

    def test_channel_history_overrides_source_estimate(self):
        self.assertIsNone(self.depth())
        drmrelay.probe_hls.side_effect = lambda provider, url, kept: kept.append(14400.9) or (False, False)
        self.drm("/3/fairplay/manifest")
        self.assertEqual(self.depth(), 14400)
        self.resolve(dict(FAIRPLAY, xmltv_id="src.10"))
        self.assertEqual(self.depth(), 14400)
        drmrelay.probe_hls.side_effect = lambda provider, url, kept: kept.append(1800) or (False, False)
        self.drm("/3/fairplay/manifest")
        self.assertEqual(self.depth(), 1800)
        drmrelay.probe_hls.side_effect = lambda provider, url, kept: kept.append(90) or (False, False)
        self.drm("/3/fairplay/manifest")
        self.assertIsNone(self.depth())
        self.assertFalse(any(self.flags()))
        # src.10 now has no replay. Unplayed src.11 inherits the remaining measurement from src.9.
        self.resolve(dict(FAIRPLAY, xmltv_id="src.11"))
        self.assertEqual(self.depth(), 14400)
        self.resolve(FAIRPLAY)
        self.assertEqual(self.depth(), 14400)
        self.resolve(dict(FAIRPLAY, xmltv_id="other.9"))
        self.assertIsNone(self.depth())

    def test_mixed_windows_are_only_shared_when_they_agree(self):
        for first, second in ((14400, 900), (1800, 1800), (0, 7200)):
            self.resolve(FAIRPLAY, rewind_seconds=first, widevine=dict(WIDEVINE, rewind_seconds=second))
            row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
            depths = {s["drm"]["type"]: s["drm"].get("rewind_seconds") for s in row["streams"] if "drm" in s}
            self.assertEqual(depths, {"fairplay": first or None, "widevine": second})
            self.assertEqual(row.get("rewind_seconds"), first if first == second else None)

    def test_depth_limits(self):
        self.assertEqual(rewind.guide_depth(120, early=True), 120)
        self.assertEqual(rewind.guide_depth(120), 0)
        self.assertEqual(rewind.guide_depth(90000), 86400)

    def test_unknown_dash_window_does_not_claim_zero(self):
        for body in ('<MPD type="dynamic"/>', '<MPD type="dynamic" timeShiftBufferDepth=""/>',
                     '<Other/>', '<MPD'):
            self.assertIsNone(drmrelay.dash_history(body), body)

    def test_warp_learns_the_supplied_dash_window(self):
        self.mutate(lambda cfg: cfg["egress"].update(enabled=True, endpoints=[
            {"id": "w", "kind": "warp", "name": "WARP", "socks": "coax-warp:1080", "enabled": True}]))
        self.resolve(WIDEVINE, manifest_own=True)
        body = MPD.replace(b"<MPD ", b'<MPD type="dynamic" timeShiftBufferDepth="PT1H" ')
        self.fake.set("/play/src/9.mpd", (200, {"Content-Type": "application/dash+xml"}, body))
        status, _, location = self.drm("/3/widevine/warp/manifest")
        self.assertEqual(status, 302)
        self.assertEqual(self.depth(), 3600)
        self.fake.set("/play/src/9.mpd", (200, {"Content-Type": "application/dash+xml"}, body.replace(b"PT1H", b"PT2H")))
        self.assertEqual(self.drm(location.split("/client/v1/drm")[1], token=False)[0], 200)
        self.assertEqual(self.depth(), 7200)

    def test_live_dash_window(self):
        self.resolve(WIDEVINE, manifest_own=True)
        body = MPD.replace(b"<MPD ", b'<MPD type="dynamic" timeShiftBufferDepth="PT2H30M" ')
        self.fake.set("/play/src/9.mpd", (200, {"Content-Type": "application/dash+xml"}, body))
        status, _, location = self.drm("/3/widevine/manifest")
        self.assertEqual(status, 302)
        self.assertEqual(self.depth(), 9000)
        for duration, expected in ((b"broken", 9000), (b"PT0S", None), (b"PT1H", 3600), (b"PT90S", None)):
            updated = body.replace(b"PT2H30M", duration)
            self.fake.set("/play/src/9.mpd", (200, {"Content-Type": "application/dash+xml"}, updated))
            response = self.drm(location.split("/client/v1/drm")[1], token=False)
            self.assertEqual(response[:2], (200, updated))
            self.assertEqual(self.depth(), expected)
        self.assertIsNone(drmrelay.dash_history(body.replace(b"PT2H30M", b"broken")))
        self.assertEqual(drmrelay.dash_history(body.replace(b"dynamic", b"static")), 0)
        self.assertEqual(drmrelay.dash_history(MPD), 0)

    def test_a_play_marks_the_source(self):
        self.mutate(lambda cfg: cfg["egress"].update(enabled=True, endpoints=[
            {"id": "w", "kind": "warp", "name": "WARP", "socks": "coax-warp:1080", "enabled": True}]))
        self.drm("/3/fairplay/manifest")   # starts at live: nothing learned
        self.assertEqual(self.flags(), [None, None])
        drmrelay.probe_hls.return_value = (True, True)
        self.drm("/3/fairplay/manifest")
        self.assertEqual(self.flags(), [True, True])   # direct and WARP
        self.assertEqual([m.split()[1] for m in fastchannels.load_state("fc1")["rewind"]], ["src"])   # on disk, so it survives a restart
        self.resolve(dict(FAIRPLAY, xmltv_id="src.10"))   # another channel of the source
        self.assertEqual(self.flags(), [True, True])
        for other in ("other.9", ""):
            self.resolve(dict(FAIRPLAY, xmltv_id=other))
            self.assertEqual(self.flags(), [None, None])
        fastchannels.mark_rewind({"id": "fc1"}, {"xmltv_id": ""})
        self.assertEqual(len(fastchannels.load_state("fc1")["rewind"]), 1)   # no source, no mark
        drmrelay.probe_hls.return_value = (False, False)   # a source that starts at live and keeps history (ESPN)
        drmrelay.probe_hls.side_effect = lambda provider, url, kept: kept.append(599.0) or (False, False)
        self.resolve(dict(FAIRPLAY, xmltv_id="long.1"))
        self.drm("/3/fairplay/manifest")
        self.assertEqual(self.flags(), [None, None])
        drmrelay.probe_hls.side_effect = lambda provider, url, kept: kept.append(14400.0) or (False, False)
        self.drm("/3/fairplay/manifest")
        self.assertEqual(self.flags(), [True, True])
        drmrelay.probe_hls.side_effect = None
        self.resolve(dict(FAIRPLAY, xmltv_id="src.9"))
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1").update(server="http://other.invalid:5523"))
        self.assertEqual(self.flags(), [None, None])   # however the server came to change, its marks are not the new one's


class KeptTests(unittest.TestCase):
    """How much video a live playlist holds, for a source that starts at live and still rewinds."""

    def kept(self, ending=b""):
        lists = {"https://cdn.invalid/m.m3u8": b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n",
                 "https://cdn.invalid/v.m3u8": b"#EXTM3U\n" + b"#EXTINF:6.006,\ns.m4s\n" * 100 + ending}
        kept = []
        with mock.patch.object(renditions, "read", lambda provider, url, *a, **kw: (200, lists[url], url, None)):
            self.assertEqual(drmrelay.probe_hls({}, "https://cdn.invalid/m.m3u8", kept), (False, False))
        return kept

    def test_short_playlist_uses_its_early_start_even_when_relay_is_impossible(self):
        text = b"#EXTM3U\n#EXT-X-DEFINE:NAME=x,VALUE=y\n#EXT-X-START:TIME-OFFSET=0\n#EXTINF:60,\nx.ts\n"
        kept = []
        with mock.patch.object(renditions, "read", return_value=(200, text, "https://cdn.invalid/v.m3u8", None)):
            early, relay = drmrelay.probe_hls({}, "https://cdn.invalid/v.m3u8", kept)
        self.assertFalse(relay)
        self.assertEqual(rewind.guide_depth(kept[0], early), 60)

    def test_seconds_of_a_live_playlist(self):
        self.assertAlmostEqual(sum(self.kept()), 600.6)
        self.assertEqual(self.kept(b"#EXT-X-ENDLIST\n"), [0])   # not live: nothing to go back through while it plays


class WarpTests(RelayCase):
    """The WARP entry of a stream, HLS or DASH: the encrypted stream read through the WARP endpoint."""
    PROXIES = {"http": "socks5h://coax-warp:1080", "https": "socks5h://coax-warp:1080"}

    def setUp(self):
        super().setUp()
        self.probe.stop()
        self.warp(True)
        self.cookie = True
        self.ranges = []
        self.sent, self.asked, self.source = [], [], {CDN: MASTER, "https://8.8.8.8/hi.m3u8?q=1": VARIANT, "https://8.8.8.8/init.mp4": b"INIT",
                                       "https://8.8.8.8/seg7.m4s": b"ENCRYPTED"}
        real = net.send

        def send(method, url, provider, **kw):
            if url.startswith(self.fake.url):   # FastChannels itself: never through WARP
                self.assertIsNone(kw.get("proxies"))
                return real(method, url, provider, **kw)
            self.asked.append((url, kw["proxies"]))
            self.ranges.append(kw["headers"].get("Range"))
            body, answer = self.source.get(url), mock.MagicMock(headers={}, is_redirect=False)
            if isinstance(body, str):
                answer.is_redirect, answer.headers = True, {"Location": body}
            answer.status_code = 403 if body is None else 200
            answer.cookies = {"hdnts": "abc"} if url == CDN and self.cookie else {}
            self.sent.append(dict(kw["cookies"]))
            answer.raw.read1.side_effect = [body, b""]
            return answer
        for patch in (mock.patch.object(net, "send", send), remote()):
            patch.start()
            self.addCleanup(patch.stop)

    def warp(self, on, **more):
        self.mutate(lambda cfg: cfg["egress"].update(enabled=on, endpoints=[
            dict({"id": "w", "kind": "warp", "name": "WARP", "socks": "coax-warp:1080", "enabled": True}, **more)]))

    def get(self, address, system="fairplay", **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        # With its t= only, as AVPlayer asks; what a playlist names is beside it.
        conn.request("GET", urljoin("http://coax:7780/client/v1/drm/3/%s/warp/" % system, address)[len("http://coax:7780"):],
                     headers=headers)
        response = conn.getresponse()
        return response.status, response.read()

    def streams(self):
        rows = self.ask("GET", "/lineups/main/channels", self.token)[1]
        return [s["drm"]["manifest_url"].partition("/drm/")[2] for r in rows if r["uid"] == 3 for s in r["streams"] if "drm" in s]

    def open(self):
        with mock.patch.object(self.app.ads, "sent") as sent:
            status, _, location = self.drm("/3/fairplay/warp/manifest")
        self.assertEqual(status, 302)
        self.assertEqual((sent.call_args[0][1], sent.call_args[0][4]), (3, self.PROXIES))   # and its ads are looked for the same way
        return location

    def test_it_comes_after_the_direct_one_and_only_with_warp(self):
        both = ["3/fairplay/manifest", "3/fairplay/warp/manifest"]
        self.assertEqual(self.streams(), both)
        with mock.patch.object(auth, "is_local_ip", return_value=True):   # Tailscale from anywhere counts as home
            self.assertEqual(self.streams(), both)
        for off in ((False, {}), (True, {"enabled": False}), (True, {"cooldown_until": time.time() + 60}), (True, {"kind": "gluetun"})):
            self.warp(off[0], **off[1])
            self.assertEqual(self.streams(), both[:1], off)
            self.assertEqual(self.drm("/3/fairplay/warp/manifest")[0], 404, off)

    def test_the_log_names_the_way_through_warp(self):
        with self.assertLogs("coax.server", "INFO") as logs:
            location = self.open()
            self.warp(False)
            self.drm("/3/fairplay/warp/manifest")
            self.assertEqual([self.get(location)[0] for _ in range(3)], [404] * 3)
            self.warp(True)
            self.source[CDN] = None
            self.assertEqual([self.get(location)[0] for _ in range(3)], [424] * 3)
            self.app.renditions._urls.clear()   # a pause that was too long
            self.assertEqual([self.get(location)[0] for _ in range(3)], [404] * 3)
            self.fake.set(FP + ".m3u8", (503, {}, b"no"))
            self.assertEqual([self.drm("/3/fairplay/warp/manifest")[0] for _ in range(2)], [424] * 2)
        self.assertEqual([r.getMessage().partition("] ")[2] for r in logs.records if "fairplay" in r.getMessage()], [
            "fairplay manifest through WARP ready for 127.0.0.1 (Den TV, app)",
            "fairplay manifest through WARP failed for 127.0.0.1 (Den TV, app): no WARP endpoint can be used",
            "fairplay stream failed for 127.0.0.1 (Den TV, app): no WARP endpoint can be used",
            "fairplay stream failed for 127.0.0.1 (Den TV, app): not read through WARP: the source answered HTTP 403",
            "fairplay stream failed for 127.0.0.1 (Den TV, app): coax no longer knows this address; the play has to start again",
            *["fairplay manifest through WARP failed for 127.0.0.1 (Den TV, app): manifest: FastChannels answered HTTP 503"] * 2])

    def test_the_log_names_a_stream_that_goes_while_it_is_read_through_warp(self):
        location = self.open()
        self.resolve(WIDEVINE)
        with self.assertLogs("coax.server", "INFO") as logs:
            self.assertEqual([self.get(location)[0] for _ in range(3)], [404] * 3)
            self.assertEqual(self.drm("/3/fairplay/warp/manifest")[0], 404)
        self.assertEqual([r.getMessage().partition("] ")[2] for r in logs.records], [
            "fairplay %s failed for 127.0.0.1 (Den TV, app): the channel has no such stream, or no longer the one this play started with" % step
            for step in ("stream", "manifest through WARP")])

    def test_it_comes_first_for_a_viewer_in_another_country(self):
        direct_first = ["3/fairplay/manifest", "3/fairplay/warp/manifest"]
        warp_first = direct_first[::-1]
        with mock.patch.object(viewers, "describe", return_value={"location": {"country": "PE"}}) as describe:
            self.assertEqual(self.streams(), direct_first)   # WARP's own country is not measured yet
            describe.assert_not_called()                     # so the viewer's address is not looked up
            self.mutate(lambda cfg: cfg["egress"].update(checks={"w": {"location": "US"}}))
            self.assertEqual(self.streams(), warp_first)
            for known in ({"location": {"country": "US"}}, {"location": None}, {}):
                describe.return_value = known
                self.assertEqual(self.streams(), direct_first, known)
            describe.return_value = {"location": {"country": "PE"}}
            describe.reset_mock()
            with mock.patch.object(auth, "is_local_ip", return_value=True):
                self.assertEqual(self.streams(), direct_first)
            describe.assert_not_called()
            self.warp(False)
            self.assertEqual(self.streams(), direct_first[:1])

    def test_the_tunnel_says_the_country(self):
        self.mutate(lambda cfg: cfg["egress"].update(checks={"w": {"exit": {"country": "US"}}}))
        rows = lambda country: [s["drm"]["manifest_url"].rpartition("/fairplay/")[2]   # noqa: E731
                                for r in self.ask("GET", "/lineups/main/channels", self.token, **{"CF-IPCountry": country})[1]
                                if r["uid"] == 3 for s in r["streams"] if "drm" in s]
        with mock.patch.object(viewers, "describe", return_value={}) as describe:
            self.assertEqual(rows("PE"), ["manifest", "warp/manifest"])   # not the tunnel: anybody can send the header
            describe.reset_mock()
            address = types.SimpleNamespace(status=lambda: {"state": "connected", "url": "https://coax.example.com"})
            with mock.patch.object(self.httpd, "tunnel", True), mock.patch.object(self.app, "tunnel", address):
                self.assertEqual(rows("PE"), ["warp/manifest", "manifest"])
                self.assertEqual(rows("US"), ["manifest", "warp/manifest"])
                describe.assert_not_called()
                self.assertEqual(rows("XX"), ["manifest", "warp/manifest"])
                describe.assert_called_once()
                describe.return_value = {"location": {"country": "PE"}}
                self.assertEqual(rows("XX"), ["warp/manifest", "manifest"])
                describe.return_value = {}
                self.assertEqual(rows("T1"), ["manifest", "warp/manifest"])   # Tor is no country

    def test_first_moves_only_the_warp_entry(self):
        self.mutate(lambda cfg: cfg["egress"].update(checks={"w": {"location": "US"}}))
        def streams(country):
            with mock.patch.object(viewers, "describe", return_value={"location": {"country": country}}):
                rows = self.ask("GET", "/lineups/main/channels", self.token)[1]
            return next(r["streams"] for r in rows if r["uid"] == 3)
        home, abroad = streams("US"), streams("PE")
        at = next(i for i, s in enumerate(home) if "drm" in s)
        home[at], home[at + 1] = home[at + 1], home[at]
        self.assertEqual(abroad, home)
        self.assertEqual(abroad[at]["drm"]["license_url"], abroad[at + 1]["drm"]["license_url"])

    def test_the_country_is_of_the_endpoint_in_use(self):
        ends = [{"id": i, "kind": "warp", "socks": i + ":1080", "enabled": True} for i in ("a", "b")]
        settings = {"enabled": True, "endpoints": ends, "checks": {"a": {"location": "US"}, "b": {"location": "NL"}}}
        self.assertEqual(egress.warp_country(settings), "US")
        ends[0]["cooldown_until"] = time.time() + 60
        self.assertEqual((egress.warp_country(settings), egress.warp_socks(settings)), ("NL", "b:1080"))
        self.assertIsNone(egress.warp_country(dict(settings, enabled=False)))
        self.assertIsNone(egress.warp_country(None))

    def test_the_warp_manifest_counts_as_the_start_of_a_play(self):
        # A play that asked for keys first, or before the channel's order changed, is not held to that stream.
        with mock.patch.object(self.app.drm, "source", wraps=self.app.drm.source) as source:
            self.open()
        self.assertEqual([call.args[2] for call in source.call_args_list], [True])

    def test_failed_restart_cannot_reclaim_a_full_source_by_playlist_or_license(self):
        self.limit_one()
        location = self.open()
        self.fake.set(FP + ".m3u8", (503, {}, b""))
        self.assertEqual(self.drm("/3/fairplay/warp/manifest")[0], 424)
        self.assertEqual(self.app.drm.held(), [])
        self.fake.set(FP + ".m3u8", (302, {"Location": CDN}, b""))
        self.assertEqual(self.drm("/3/fairplay/warp/manifest", token=self.other)[0], 302)
        phone, = self.app.drm.held()
        with mock.patch.object(self.app.hub, "make_room") as evict:
            self.assertEqual(self.get(location)[0], 409)
            self.assertEqual(self.drm("/3/fairplay/license", KEY_REQUEST)[0], 409)
            evict.assert_not_called()
        self.assertEqual(self.app.drm.held(), [phone])

    def test_expired_dash_play_needs_a_free_place_to_resume(self):
        self.limit_one()
        location = self.dash(DASH_MPD)
        relay = self.app.drm
        tv, = relay.held()
        relay.current(tv[0])["seen"] -= drmrelay.HELD_FOR
        self.manifest(location)
        self.assertEqual(relay.held(), [tv])
        relay.current(tv[0])["seen"] -= drmrelay.HELD_FOR
        self.assertEqual(self.drm("/3/widevine/warp/manifest", token=self.other)[0], 302)
        phone, = relay.held()
        self.source[DASH.replace("token=abc", "token=next")] = DASH_MPD
        self.assertEqual(self.get(location, "widevine")[0], 409)
        self.assertEqual(relay.held(), [phone])

    def test_delayed_hls_playlist_cannot_move_a_new_play_back_to_the_fallback(self):
        self.mutate(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 3)["streams"].append(
            {"provider": "fc1", "stream_id": "10"}))
        state = fastchannels.load_state("fc1")
        entry = state["resolved"]["9"]
        fastchannels.save_state("fc1", dict(state, resolved={"10": entry}))
        location = self.open()
        viewer, = self.app.drm._plays
        self.assertEqual(self.app.drm.current(viewer)["source"], ("fc1", "10"))
        fastchannels.save_state("fc1", dict(state, resolved={"9": entry, "10": entry}))
        read = renditions.read
        restarted = []

        def delayed(*args):
            self.open()
            play = self.app.drm.current(viewer)
            restarted.append((play, play["seen"]))
            return read(*args)

        with mock.patch.object(renditions, "read", delayed):
            self.assertEqual(self.get(location)[0], 200)
        (play, seen), = restarted
        self.assertIs(self.app.drm.current(viewer), play)
        self.assertEqual(play["source"], ("fc1", "9"))
        self.assertEqual(play["seen"], seen)

    def test_warp_remembers_an_early_start_only_in_the_master(self):
        self.source[CDN] = MASTER.replace(b"#EXTM3U", b"#EXTM3U\n" + START)
        status, master = self.get(self.open())
        self.assertEqual(status, 200)
        self.assertNotIn(START, master)
        self.assertEqual(self.get(master.decode().splitlines()[4])[0], 200)
        row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
        self.assertEqual(row["streams"][0]["drm"]["rewind_seconds"], 6)

    def test_media_start_overrides_an_early_master(self):
        self.source[CDN] = MASTER.replace(b"#EXTM3U", b"#EXTM3U\n" + START)
        media = VARIANT.replace(b"#EXTM3U", b"#EXTM3U\n#EXT-X-START:TIME-OFFSET=-3")
        self.source["https://8.8.8.8/hi.m3u8?q=1"] = media
        self.assertFalse(rewind.hls_starts_in_past((self.source[CDN] + media).decode()))
        status, master = self.get(self.open())
        self.assertEqual(status, 200)
        self.assertEqual(self.get(master.decode().splitlines()[4])[0], 200)
        row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
        self.assertNotIn("rewind_seconds", row["streams"][0]["drm"])

    def test_warp_measures_video_without_an_extra_request_or_a_short_audio_override(self):
        self.source["https://8.8.8.8/hi.m3u8?q=1"] = VARIANT.replace(b"#EXTINF:6.0,", b"#EXTINF:900,")
        status, master = self.get(self.open())
        self.assertEqual(status, 200)
        lines = master.decode().splitlines()
        self.assertEqual(self.get(lines[4])[0], 200)
        audio = lines[2].partition('URI="')[2].partition('"')[0]
        self.source[urljoin(CDN, "audio/en")] = VARIANT
        self.assertEqual(self.get(audio)[0], 200)
        self.assertEqual(len(self.asked), 3)
        row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
        self.assertEqual(row["streams"][0]["drm"]["rewind_seconds"], 900)

    def test_the_whole_stream_goes_through_warp(self):
        status, master = self.get(self.open())
        lines = master.decode().splitlines()
        self.assertEqual(status, 200)
        self.assertIn('URI="skd://key/1"', lines[1])   # the player asks coax's license address for it
        self.assertNotIn("8.8.", master.decode())
        self.assertIn(".m3u8?t=", lines[2])            # an ending the source left out
        status, variant = self.get(lines[4])
        self.assertEqual(status, 200)
        self.assertNotIn("8.8.", variant.decode())
        self.assertIn('URI="skd://key/1"', variant.decode())
        self.assertEqual(self.get(variant.decode().splitlines()[-1]), (200, b"ENCRYPTED"))
        self.assertEqual(self.get(variant.decode().partition('MAP:URI="')[2].partition('"')[0]), (200, b"INIT"))
        self.assertEqual([p for _, p in self.asked], [self.PROXIES] * 4)
        self.assertEqual(self.sent, [{}] + [{"hdnts": "abc"}] * 3)   # Fubo's CDN refuses the rest without it
        self.assertEqual([p["system"] for p in self.app.drm.plays()], ["fairplay"])

    def widevine(self, **more):
        """The channel's stream is Widevine: HLS, unless more says otherwise."""
        self.resolve(dict(WIDEVINE, preview_url="/play/src/9.m3u8", manifest_kind="hls"), **more)
        for path in ("/play/src/9.m3u8", "/play/src/9.mpd"):
            self.fake.set(path, (302, {"Location": CDN}, b""))
        self.fake.set("/play/src/license/9", (200, {}, b"KEYS"))
        for url in (CDN, "https://8.8.8.8/hi.m3u8?q=1"):
            self.source[url] = self.source[url].replace(b'METHOD=SAMPLE-AES,URI="skd://key/1",KEYFORMAT="com.apple.streamingkeydelivery"', WIDEVINE_KEY)

    def test_a_widevine_hls_stream_goes_through_warp_too(self):
        self.widevine()
        self.assertEqual(self.streams(), ["3/widevine/manifest", "3/widevine/warp/manifest"])
        row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
        direct, twin = row["streams"]
        self.assertEqual(twin, dict(direct, drm=dict(direct["drm"], manifest_url=twin["drm"]["manifest_url"])))   # kind and license
        status, _, location = self.drm("/3/widevine/warp/manifest")
        self.assertEqual(status, 302)
        self.assertRegex(location, r"^http://coax:7780/client/v1/drm/3/widevine/warp/[^/]+\.m3u8\?t=")
        status, body = self.ask("GET", "/drm/3/widevine/warp/manifest?as=json", self.token)[:2]
        self.assertEqual((status, body["location"].partition("?t=")[0]), (200, location.partition("?t=")[0]))
        status, master = self.get(location, "widevine")
        lines = master.decode().splitlines()
        self.assertEqual(status, 200)
        self.assertEqual(lines[1], "#EXT-X-SESSION-KEY:" + WIDEVINE_KEY.decode())   # as the source sent it
        self.assertNotIn("8.8.", master.decode())
        status, variant = self.get(lines[4], "widevine")
        self.assertEqual(status, 200)
        self.assertNotIn("8.8.", variant.decode())
        self.assertIn("#EXT-X-KEY:" + WIDEVINE_KEY.decode(), variant.decode().splitlines())
        named = [variant.decode().splitlines()[-1], variant.decode().partition('MAP:URI="')[2].partition('"')[0], lines[4]]
        self.assertTrue(all("?t=" in name and "/" not in name for name in named), named)   # beside the playlist, on coax
        self.assertEqual([self.get(name, "widevine") for name in named[:2]], [(200, b"ENCRYPTED"), (200, b"INIT")])
        self.assertEqual([p for _, p in self.asked], [self.PROXIES] * 4)
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST), (200, b"KEYS", None))
        self.assertEqual([p["system"] for p in self.app.drm.plays()], ["widevine"])
        # /live/ is FairPlay's, and without WARP nothing is read another way.
        self.assertEqual(self.get(location.replace("/warp/", "/live/"), "widevine")[0], 404)
        self.warp(False)
        self.assertEqual((self.get(location, "widevine")[0], self.drm("/3/widevine/warp/manifest")[0]), (404, 404))
        self.assertEqual(self.streams(), ["3/widevine/manifest"])

    def dash(self, mpd, **more):
        """The channel's stream is Widevine DASH, its manifest at the source; where a player is sent for it."""
        self.widevine(preview_url="/play/src/9.mpd", manifest_kind="dash", **more)
        self.fake.set("/play/src/9.mpd", (302, {"Location": DASH}, b""))
        self.source[DASH] = mpd
        status, _, location = self.drm("/3/widevine/warp/manifest")
        self.assertEqual(status, 302)
        self.assertRegex(location, r"^http://coax:7780/client/v1/drm/3/widevine/warp/[0-9a-f]{32}\.mpd\?t=")
        del self.asked[:]
        return location

    def manifest(self, location):
        """The manifest a player gets, and {a period's id: its elements by name, the first of each}."""
        status, body = self.get(location, "widevine")
        self.assertEqual(status, 200, body)
        self.assertNotIn(b"8.8.", body)   # no address of the source's
        root = ET.fromstring(body)
        found = {}
        for period in [root] + [item for item in root if item.tag.endswith("}Period")]:
            for item in period.iter():
                found.setdefault(period.get("id"), {}).setdefault((item.tag.rpartition("}")[2], item.get("id")), item)
        return body, found

    def test_warp_manifest_matches_a_copy_of_its_token(self):
        location = self.dash(DASH_MPD)
        lookup = self.app.renditions.url

        def copied(*args):
            url, (provider, source, token) = lookup(*args)
            return url, (provider, source, token.encode().decode())

        self.source[DASH] = DASH_MPD.replace(b"</Period>", b'<EventStream schemeIdUri="urn:scte:35"/></Period>')
        with mock.patch.object(self.app.renditions, "url", copied):
            self.manifest(location)
        viewer, = self.app.ads._sources
        self.assertTrue(self.app.ads._sources[viewer]["evidence"]["marked"])

    def test_previous_warp_manifest_cannot_mark_a_restarted_dash_play(self):
        old = self.dash(DASH_MPD)
        self.dash(DASH_MPD)
        self.source[DASH] = DASH_MPD.replace(b"</Period>", b'<EventStream schemeIdUri="urn:scte:35"/></Period>')
        self.manifest(old)
        viewer, = self.app.ads._sources
        self.assertFalse(self.app.ads._sources[viewer]["evidence"]["marked"])

    def test_later_mpd_cues_block_handoff_after_license_resume(self):
        location = self.dash(DASH_MPD)
        self.manifest(location)
        viewer, = self.app.ads._sources
        self.source[DASH.replace("token=abc", "token=next")] = DASH_MPD.replace(b"</Period>", b'<EventStream schemeIdUri="urn:scte:35"/></Period>')
        self.manifest(location)
        self.assertEqual(self.app.ads.handoff(viewer, 3, None), (False, None))
        self.assertTrue(self.app.ads._sources[viewer]["evidence"]["marked"])

    def test_a_widevine_dash_stream_goes_through_warp_too(self):
        location = self.dash(DASH_MPD)
        self.assertEqual(self.streams(), ["3/widevine/manifest", "3/widevine/warp/manifest"])
        row = next(r for r in self.ask("GET", "/lineups/main/channels", self.token)[1] if r["uid"] == 3)
        direct, twin = row["streams"]
        self.assertEqual(direct["kind"], "dash")
        self.assertEqual(twin, dict(direct, drm=dict(direct["drm"], manifest_url=twin["drm"]["manifest_url"])))   # kind and license
        status, answer = self.ask("GET", "/drm/3/widevine/warp/manifest?as=json", self.token)[:2]
        self.assertEqual(status, 200)
        self.assertNotEqual(answer["location"].partition("?t=")[0], location.partition("?t=")[0])
        body, periods = self.manifest(location)
        here = r"^[0-9a-f]{32}\.%s[?&]t=[\w-]+$"   # beside the manifest: a device can reach coax at another address
        # The key system's part is the source's, to the letter.
        self.assertIn(b'<ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed" cenc:default_KID="k">'
                      b"<cenc:pssh>AAAA</cenc:pssh></ContentProtection>", body)
        self.assertNotIn(b"PatchLocation", body)
        one, two = periods["p1"], periods["p2"]
        # $Number$: what is before the first $ has one name, and the rest is the player's to fill in.
        template = one["SegmentTemplate", None]
        self.assertRegex(template.get("media"), here % r"dir/\$RepresentationID\$/\$Number\$\.m4s\?x=1")
        self.assertRegex(template.get("initialization"), here % r"dir/\$RepresentationID\$/init\.mp4")
        self.assertEqual((template.get("timescale"), template.get("startNumber")), ("90000", "1"))
        fill = lambda address, number="": address.replace("$RepresentationID$", "v1").replace("$Number$", number).replace("$Time$", number)  # noqa: E731
        for url in ("https://8.8.4.4/a/p1/v1/7.m4s?x=1", "https://8.8.4.4/a/p1/v1/init.mp4"):
            self.source[url] = b"ENCRYPTED"
        self.assertEqual(self.get(fill(template.get("media"), "7"), "widevine"), (200, b"ENCRYPTED"))
        self.assertEqual(self.get(fill(template.get("initialization")), "widevine"), (200, b"ENCRYPTED"))
        # A BaseURL at each level, and one under the template: that Representation's files are elsewhere.
        deeper = [item for item in one["Representation", "v2"] if item.tag.endswith("}SegmentTemplate")]
        self.assertEqual(len(deeper), 1)
        self.assertNotEqual(deeper[0].get("media"), template.get("media"))
        self.source["https://8.8.4.4/a/p1/hd/v1/7.m4s?x=1"] = b"HD"
        self.assertEqual(self.get(fill(deeper[0].get("media"), "7"), "widevine"), (200, b"HD"))
        # One file with byte ranges: the only BaseURL left.
        files = [item.text for item in ET.fromstring(body).iter() if item.tag.endswith("}BaseURL")]
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0], here % "mp4")
        self.source["https://8.8.4.4/a/p1/audio.mp4"] = b"PART"
        self.assertEqual(self.get(files[0], "widevine", Range="bytes=0-99"), (200, b"PART"))
        self.assertEqual(self.ranges[-1], "bytes=0-99")
        # The second period: $Time$ with a timeline, and addresses that go up from the BaseURL.
        template = two["SegmentTemplate", None]
        self.assertRegex(template.get("media"), here % r"dir/\$Time\$\.m4s")
        self.assertRegex(template.get("initialization"), here % "mp4")
        self.assertEqual([item.attrib for item in template.iter() if item.tag.endswith("}S")], [{"t": "0", "d": "2000", "r": "2"}])
        self.source.update({"https://8.8.4.4/t/4000.m4s": b"TIMED", "https://8.8.4.4/i/init.mp4": b"INIT2"})
        self.assertEqual(self.get(fill(template.get("media"), "4000"), "widevine"), (200, b"TIMED"))
        self.assertEqual(self.get(template.get("initialization"), "widevine"), (200, b"INIT2"))
        clock = periods[None]["UTCTiming", None]   # the time itself: a player takes a clock's address as it is
        self.assertEqual(clock.get("schemeIdUri"), "urn:mpeg:dash:utc:direct:2014")
        self.assertRegex(clock.get("value"), r"^20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual([p for _, p in self.asked], [self.PROXIES] * len(self.asked))
        self.assertEqual([url for url, _ in self.asked], [
            DASH, "https://8.8.8.8/time", "https://8.8.4.4/a/p1/v1/7.m4s?x=1", "https://8.8.4.4/a/p1/v1/init.mp4", "https://8.8.4.4/a/p1/hd/v1/7.m4s?x=1",
            "https://8.8.4.4/a/p1/audio.mp4", "https://8.8.4.4/t/4000.m4s", "https://8.8.4.4/i/init.mp4"])
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST), (200, b"KEYS", None))
        self.assertEqual([p["system"] for p in self.app.drm.plays()], ["widevine"])

    def test_invalid_warp_mpd_keeps_an_existing_hold_but_cannot_restore_one(self):
        location = self.dash(b"<MPD>")
        relay = self.app.drm
        (viewer, *_), = relay.held()
        play = relay.current(viewer)
        self.assertEqual(self.get(location, "widevine")[0], 424)
        self.assertIs(relay.current(viewer), play)
        play["seen"] -= drmrelay.HELD_FOR
        self.assertEqual(self.get(location, "widevine")[0], 424)
        self.assertEqual(relay.held(), [])
        self.source[DASH] = DASH_MPD
        with mock.patch.object(self.app.ads, "sent") as sent:
            self.manifest(location)
        self.assertEqual(sent.call_args.args[3], DASH_MPD)
        self.assertEqual(len(relay.held()), 1)

    def test_failed_warp_mpd_does_not_remove_a_concurrent_license_hold(self):
        location = self.dash(b"<MPD>")
        relay = self.app.drm
        (viewer, *_), = relay.held()
        relay.current(viewer)["seen"] -= drmrelay.HELD_FOR
        validate = drmrelay.warp_mpd
        restored = []

        def delayed(*args, **kwargs):
            self.assertEqual(relay.held(), [])
            self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST)[0], 200)
            restored.append(relay.current(viewer))
            return validate(*args, **kwargs)

        with mock.patch.object(drmrelay, "warp_mpd", delayed):
            self.assertEqual(self.get(location, "widevine")[0], 424)
        self.assertIsNotNone(restored[0])
        self.assertIs(relay.current(viewer), restored[0])

    def test_warp_mpd_after_license_resume_renews_the_play(self):
        location = self.dash(DASH_MPD)
        relay = self.app.drm
        (viewer, *_), = relay.held()
        relay.current(viewer)["seen"] -= drmrelay.PLAY_FOR
        self.assertEqual(self.drm("/3/widevine/license", KEY_REQUEST)[0], 200)
        relay.current(viewer)["seen"] -= drmrelay.PLAY_FOR
        self.manifest(location)
        self.assertEqual(len(relay.plays()), 1)

    def test_a_dash_manifest_that_is_read_again_keeps_its_names(self):
        location = self.dash(DASH_MPD)
        first = self.manifest(location)[0]
        self.assertNotIn(b"Location", first)   # where the source says to read it next is coax's to follow
        self.source[DASH.replace("abc", "next")] = DASH_MPD.replace(b'r="2"', b'r="3"')
        second = self.manifest(location)[0]
        clock = lambda body: body.partition(b"<UTCTiming")[0]   # noqa: E731 - after it is coax's time
        self.assertEqual(clock(second), clock(first).replace(b'r="2"', b'r="3"'))   # a segment's address never changes
        self.assertIn(b'r="3"', second)
        # The clock was asked once, through WARP too; it did not answer, so the time sent is coax's.
        self.assertEqual(self.asked, [(DASH, self.PROXIES), ("https://8.8.8.8/time", self.PROXIES),
                                      (DASH.replace("abc", "next"), self.PROXIES)])

    def test_a_dash_manifests_clock_is_the_sources_time(self):
        told = lambda body: drmrelay.clock_time(body.partition(b'utc:direct:2014" value="')[2].partition(b'"')[0].decode())  # noqa: E731
        self.source["https://8.8.8.8/time"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 100)).encode()
        self.source[DASH.replace("abc", "next")] = DASH_MPD   # where the source says to read it next
        location = self.dash(DASH_MPD)
        for _ in range(2):   # asked of the source once, then kept
            self.assertAlmostEqual(told(self.manifest(location)[0]) - time.time(), 100, delta=3)
        self.assertEqual([url for url, _ in self.asked].count("https://8.8.8.8/time"), 1)
        for text, seconds in (("2026-12-28T10:00:00Z", 1798452000), ("2026-12-28T10:00:00.250+00:00", 1798452000.25),
                              ("2026-12-28T12:00:00+02:00", 1798452000), ("2026-12-28T10:00:00", 1798452000), ("soon", None)):
            self.assertEqual(drmrelay.clock_time(text), seconds, text)

    def test_a_dash_manifests_clock_without_an_address_is_coaxs_time(self):
        told = lambda body: drmrelay.clock_time(body.partition(b'utc:direct:2014" value="')[2].partition(b'"')[0].decode())  # noqa: E731
        for value in (b' value=""', b' value=" "', b""):
            location = self.dash(DASH_MPD.replace(b' value="https://8.8.8.8/time"', value))
            self.assertAlmostEqual(told(self.manifest(location)[0]), time.time(), delta=3, msg=value)
            self.assertEqual(self.asked, [(DASH, self.PROXIES)])

    def test_the_direct_time_includes_the_wait_for_the_clock(self):
        now = [1798452000.0]

        def ahead(address):
            now[0] += 2
            return 3

        with mock.patch.object(drmrelay, "time", mock.Mock(wraps=time, monotonic=lambda: now[0], time=lambda: now[0])):
            body, _ = drmrelay.warp_mpd({}, b'<MPD><UTCTiming schemeIdUri="urn:mpeg:dash:utc:http-iso:2014" value="https://8.8.8.8/time"/></MPD>',
                                         DASH, None, ahead=ahead)
        self.assertEqual(drmrelay.clock_time(ET.fromstring(body)[0].get("value")), now[0] + 3)

    def test_a_local_broken_or_head_clock_uses_coax_time(self):
        for address in (b"http://[bad", b"http://127.0.0.1/time", self.fake.url.encode(), b"head"):
            mpd = DASH_MPD.replace(b"http-xsdate", b"http-head") if address == b"head" else DASH_MPD.replace(b"https://8.8.8.8/time", address)
            body = self.manifest(self.dash(mpd))[0]
            self.assertIn(b"utc:direct:2014", body)
            self.assertEqual(self.asked, [(DASH, self.PROXIES)])

    def test_a_second_dash_play_does_not_reset_the_first_location(self):
        first = self.dash(DASH_MPD)
        self.manifest(first)
        self.source[DASH.replace("abc", "next")] = DASH_MPD.replace(b'r="2"', b'r="4"')
        second = self.dash(DASH_MPD)
        self.assertNotIn(b'r="4"', self.manifest(second)[0])
        self.assertIn(b'r="4"', self.manifest(first)[0])

    def test_dash_base_timing_and_template_precede_the_representations(self):
        mpd = b"""<MPD><Period><SegmentTemplate media="v/$Number$.m4s"/>
            <AdaptationSet><BaseURL availabilityTimeOffset="2" availabilityTimeComplete="false">pic/</BaseURL>
            <Representation id="first"/></AdaptationSet></Period></MPD>"""
        body = self.manifest(self.dash(mpd))[0]
        group = ET.fromstring(body).find("Period/AdaptationSet")
        self.assertEqual([c.tag for c in group], ["BaseURL", "SegmentTemplate", "Representation"])
        self.assertEqual(group[0].text, "./")
        self.assertEqual(group[0].attrib, {"availabilityTimeOffset": "2", "availabilityTimeComplete": "false"})
        self.source["https://8.8.8.8/live/ch/pic/v/5.m4s"] = b"VIDEO"
        self.assertEqual(self.get(group[1].get("media").replace("$Number$", "5"), "widevine"), (200, b"VIDEO"))

    def test_dash_event_payload_namespaces_and_links_survive(self):
        payload = b'<EventStream><Event><Meta xmlns="" href="info"><cenc:Tag xmlns:cenc="urn:test"/></Meta></Event></EventStream>'
        body = self.manifest(self.dash(DASH_MPD.replace(b'<Period id="p2">', b'<Period id="p2">' + payload)))[0]
        meta = ET.fromstring(body).find(".//Meta")
        self.assertEqual(meta.get("href"), "info")
        self.assertEqual(meta[0].tag, "{urn:test}Tag")

    def test_dash_refuses_an_unsafe_move_and_files_over_a_nested_base(self):
        bad = DASH_MPD.replace(b"https://8.8.8.8/live/ch/manifest.mpd?token=next", b"http://127.0.0.1/private")
        location = self.dash(bad)
        self.assertEqual(self.get(location, "widevine")[0], 424)
        self.source[DASH] = DASH_MPD
        self.manifest(location)
        self.assertEqual(self.asked[1][0], DASH)
        for files in (b'<SegmentList><SegmentURL media="one"/></SegmentList>',
                      b'<SegmentBase><Initialization sourceURL="i.mp4"/></SegmentBase>'):
            mpd = b'<MPD><Period><AdaptationSet>' + files + b'<Representation><BaseURL>sub/</BaseURL></Representation></AdaptationSet></Period></MPD>'
            self.assertEqual(self.get(self.dash(mpd), "widevine")[0], 424)

    def test_a_dash_file_can_replace_a_group_template(self):
        mpd = b"""<MPD><ContentSteering>https://8.8.8.8/steer</ContentSteering><Metrics/>
        <Period><AdaptationSet><SegmentTemplate media="$Number$.m4s"/>
        <Representation><BaseURL>one.mp4</BaseURL><SegmentBase indexRange="0-99"/></Representation>
        </AdaptationSet></Period></MPD>"""
        body, _ = self.manifest(self.dash(mpd))
        self.assertNotIn(b"Metrics", body)
        self.assertNotIn(b"ContentSteering", body)
        rep = ET.fromstring(body).find(".//Representation")
        self.assertIsNone(rep.find("SegmentTemplate"))
        self.assertIn(".mp4", rep.findtext("BaseURL"))

    def test_child_files_replace_only_their_own_inherited_addresses(self):
        mpd = b"""<MPD><Period><AdaptationSet>
        <SegmentList><Initialization sourceURL="old.mp4"/><SegmentURL media="old.m4s"/></SegmentList>
        <Representation><BaseURL>child/</BaseURL><SegmentList>
        <Initialization sourceURL="init.mp4"/><RepresentationIndex sourceURL="index.mp4"/>
        <BitstreamSwitching sourceURL="switch.mp4"/><SegmentURL media="one.m4s"/>
        </SegmentList></Representation></AdaptationSet></Period></MPD>"""
        body, _ = self.manifest(self.dash(mpd))
        files = ET.fromstring(body).find(".//Representation/SegmentList")
        for item, filename in zip(files, ("init.mp4", "index.mp4", "switch.mp4", "one.m4s"), strict=True):
            url = "https://8.8.8.8/live/ch/child/" + filename
            self.source[url] = filename.encode()
            self.assertEqual(self.get(item.get("sourceURL") or item.get("media"), "widevine"), (200, filename.encode()))
        inherited = mpd.replace(b'<Initialization sourceURL="init.mp4"/>', b'')
        self.assertEqual(self.get(self.dash(inherited), "widevine")[0], 424)

    def test_a_child_range_list_replaces_the_parent_files(self):
        mpd = b"""<MPD><Period><AdaptationSet><BaseURL>all.mp4</BaseURL>
        <SegmentList><SegmentURL media="part.mp4"/></SegmentList>
        <Representation><SegmentList><SegmentURL mediaRange="0-99"/></SegmentList></Representation>
        </AdaptationSet></Period></MPD>"""
        body, _ = self.manifest(self.dash(mpd))
        for child in (b"", b"<BaseURL>child.mp4</BaseURL>"):
            if child:
                body, _ = self.manifest(self.dash(mpd.replace(b"<Representation>", b"<Representation>" + child)))
            at = ET.fromstring(body).findtext(".//Representation/BaseURL")
            url = "https://8.8.8.8/live/ch/" + ("child.mp4" if child else "all.mp4")
            self.source[url] = b"ENCRYPTED"
            self.assertEqual(self.get(at, "widevine"), (200, b"ENCRYPTED"))
            self.assertEqual(self.asked[-1], (url, self.PROXIES))

    def test_audio_and_text_codecs_without_height_survive_a_picture_limit(self):
        mpd = b"""<MPD><Period><AdaptationSet><Representation id="v" height="720"/>
        <Representation id="a" codecs="mp4a.40.2"/><Representation id="s" mimeType="application/mp4" codecs="stpp"/>
        </AdaptationSet></Period></MPD>"""
        with mock.patch.object(self.app, "limit_of", return_value=(720, 0)):
            body, _ = self.manifest(self.dash(mpd))
        self.assertEqual([item.get("id") for item in ET.fromstring(body).iter("Representation")], ["v", "a", "s"])

    def test_a_payload_can_reuse_a_prefix_and_set_a_default_namespace(self):
        mpd = b"""<MPD xmlns:x="urn:one"><Period><EventStream><Event>
        <x:a/><x:b xmlns:x="urn:two"/><c xmlns="urn:three"/></Event></EventStream></Period></MPD>"""
        body, _ = self.manifest(self.dash(mpd))
        root = ET.fromstring(body)
        self.assertEqual(root.tag, "MPD")
        self.assertEqual([item.tag for item in root.find(".//Event")], ["{urn:one}a", "{urn:two}b", "{urn:three}c"])

    def test_each_period_needs_regular_video_under_the_limit(self):
        mpd = b"""<MPD><Period><AdaptationSet contentType="video"><Representation height="720"/></AdaptationSet></Period>
        <Period><AdaptationSet><Representation codecs="avc1.42" bandwidth="5000000"/></AdaptationSet>
        <AdaptationSet contentType="video"><EssentialProperty schemeIdUri="http://dashif.org/guidelines/trickmode"/>
        <Representation height="120"/></AdaptationSet></Period></MPD>"""
        with mock.patch.object(self.app, "limit_of", return_value=(720, 0)):
            status, body = self.get(self.dash(mpd), "widevine")
        self.assertEqual((status, json.loads(body)), (424, {"error": "manifest: every version is above the quality limit"}))

    def test_thumbnail_tiles_do_not_count_as_video(self):
        tiles = b'<AdaptationSet mimeType="image/jpeg"><Representation height="120" bandwidth="80"/></AdaptationSet>'
        location = self.dash(DASH_MPD.replace(b"</Period>", tiles + b"</Period>"))
        with mock.patch.object(self.app, "limit_of", return_value=(480, 0)):
            self.assertEqual(self.get(location, "widevine")[0], 424)

    def test_wall_clock_correction_does_not_move_the_source_clock(self):
        clock = mock.Mock(wraps=time)
        clock.monotonic.return_value = 10
        clock.time.return_value = 1798452000
        read = mock.Mock(return_value="2026-12-28T10:01:40Z")
        with mock.patch.object(drmrelay, "time", clock):
            self.assertEqual(self.app.drm.ahead("clock", read), 100)
            clock.monotonic.return_value += 1
            clock.time.return_value += 101
            self.assertEqual(self.app.drm.ahead("clock", read), 0)
            read.assert_called_once()

    def test_clock_cache_evicts_the_least_recently_refreshed(self):
        read = mock.Mock(return_value="2026-12-28T10:01:40Z")
        for i in range(257):
            self.app.drm.ahead(str(i), read)
        self.assertEqual(len(self.app.drm._clocks), 256)
        self.assertNotIn("0", self.app.drm._clocks)
        self.assertIn("256", self.app.drm._clocks)

    def test_a_failed_clock_read_keeps_a_concurrent_success(self):
        def slow(address):
            self.app.drm.ahead(address, lambda _: "2026-12-28T10:01:40Z")
            raise drmrelay.RelayError("no answer")
        with mock.patch.object(drmrelay, "time", mock.Mock(wraps=time, monotonic=lambda: 0, time=lambda: 1798452000.0)):
            with self.assertLogs("coax.server", "INFO"):
                self.assertEqual(self.app.drm.ahead("clock", slow), 100.0)
            self.assertEqual(self.app.drm.ahead("clock", lambda _: self.fail("unexpected retry")), 100.0)

    def test_a_clock_that_fails_is_asked_again_sooner_than_one_that_answers(self):
        now, asked, answers = [1798452000.0], [], {"good": "2026-12-28T10:01:40Z", "none": "soon"}

        def read(address):
            asked.append(address)
            if address == "down":
                raise drmrelay.RelayError("no answer")
            return answers[address]
        with mock.patch.object(drmrelay, "time", mock.Mock(wraps=time, monotonic=lambda: now[0], time=lambda: now[0])):
            ahead = lambda: [self.app.drm.ahead(address, read) for address in ("good", "none", "down")]  # noqa: E731
            with self.assertLogs("coax.server", "INFO"):
                self.assertEqual(ahead(), [100.0, 0.0, 0.0])
            now[0] += drmrelay.CLOCK_FAILED - 1
            self.assertEqual((ahead(), len(asked)), ([100.0, 0.0, 0.0], 3))
            now[0] += 1   # the failed ones again, and what one said before stays
            answers["none"] = "2026-12-28T10:01:50Z"
            with self.assertLogs("coax.server", "INFO"):
                self.assertEqual((ahead(), asked[3:]), ([100.0, 50.0, 0.0], ["none", "down"]))
            now[0] += drmrelay.CLOCK_KEPT - drmrelay.CLOCK_FAILED   # the good ones after their 10 minutes
            self.app.drm.ahead("other", lambda _: "2026-12-28T10:10:00Z")
            answers["good"] = "invalid"
            with self.assertLogs("coax.server", "INFO"):
                self.assertEqual((ahead(), asked[5:]), ([100.0, 50.0, 0.0], ["good", "down"]))
            now[0] += drmrelay.CLOCK_FAILED
            answers["good"] = "2026-12-28T10:13:00Z"
            answers["none"] = "2026-12-28T10:11:50Z"
            with self.assertLogs("coax.server", "INFO"):
                self.assertEqual((ahead(), asked[7:]), ([120.0, 50.0, 0.0], ["good", "none", "down"]))

    def test_nothing_outside_a_dash_templates_address_is_read(self):
        location = self.dash(DASH_MPD)
        media = self.manifest(location)[1]["p1"]["SegmentTemplate", None].get("media")
        self.assertRegex(media, r"^[0-9a-f]{32}\.dir/")
        base, token = urljoin(location, media.partition("$")[0]), media.rpartition("&")[2]
        del self.asked[:]
        with self.assertLogs("coax.server", "WARNING") as logs:
            for rest in ("../v1/7.m4s", "v1/../../7.m4s", "%2e%2e/7.m4s", "v1/..%2f..%2f7.m4s", "v1\\..\\..\\7.m4s", "./7.m4s"):
                self.assertEqual(self.get(base + rest + "?" + token, "widevine")[0], 424, rest)
        self.assertIn("the player asked for an address outside the one coax named", logs.output[0])
        # The address that was named is no file, and no other name has files under it.
        self.assertEqual(self.get(base.rstrip("/") + "?" + token, "widevine")[0], 404)
        self.assertEqual(self.get(location.replace(".mpd?", ".mpd/v1/7.m4s?"), "widevine")[0], 401)   # no such address
        self.assertEqual(self.get(base.replace("/widevine/", "/fairplay/") + "v1/7.m4s?" + token)[0], 401)
        self.assertEqual(self.asked, [])
        # A source's own t= stays, coax's is not the source's to see.
        self.source["https://8.8.4.4/a/p1/v1/7.m4s?t=theirs"] = b"OK"
        self.assertEqual(self.get(base + "v1/7.m4s?t=theirs&" + token, "widevine"), (200, b"OK"))

        self.source["https://8.8.4.4/a/p1/v1/7.m4s?t=theirs&extra=a%2Fb"] = b"OK"
        for pair in (token, "%74=" + token[2:], token + "&" + token):
            self.assertEqual(self.get(base + "v1/7.m4s?t=theirs&" + pair + "&extra=a%2Fb", "widevine"), (200, b"OK"))

    def test_the_way_is_the_one_in_the_address_whatever_the_rest_holds(self):
        # A playlist asked through WARP with /fairplay/live/ in its query is still read through WARP.
        location = self.open()
        del self.asked[:]
        self.assertEqual(self.get(location + "&x=/fairplay/live/")[0], 200)
        self.assertEqual(self.asked, [(CDN, self.PROXIES)])
        # A DASH template's file whose own path holds /widevine/live/ is a file like any other.
        location = self.dash(DASH_MPD.replace(b"$RepresentationID$/$Number$.m4s", b"$RepresentationID$/widevine/live/$Number$.m4s"))
        media = self.manifest(location)[1]["p1"]["SegmentTemplate", None].get("media")
        self.source["https://8.8.4.4/a/p1/v1/widevine/live/7.m4s?x=1"] = b"ENCRYPTED"
        self.assertEqual(self.get(media.replace("$RepresentationID$", "v1").replace("$Number$", "7"), "widevine"), (200, b"ENCRYPTED"))
        self.assertEqual(self.get(location.replace("/warp/", "/live/"), "widevine")[0], 404)   # /live/ is FairPlay's

    def test_only_a_dash_element_that_names_a_file_has_its_address_changed(self):
        event = b'<EventStream schemeIdUri="urn:x"><Event index="3" media="urn:x:y" sourceURL="z"/></EventStream>'
        files = (b'<AdaptationSet mimeType="text/vtt"><Representation id="t" bandwidth="1"><SegmentList>'
                 b'<Initialization sourceURL="i.vtt"/><SegmentURL media="1.vtt" index="1.idx"/></SegmentList></Representation></AdaptationSet>')
        location = self.dash(DASH_MPD.replace(b'<Period id="p2">', b'<Period id="p2">' + event + files))
        body, periods = self.manifest(location)
        self.assertEqual(periods["p2"]["Event", None].attrib, {"index": "3", "media": "urn:x:y", "sourceURL": "z"})   # as sent
        here = r"^[0-9a-f]{32}\.%s\?t="
        self.assertRegex(periods["p2"]["Initialization", None].get("sourceURL"), here % "vtt")
        self.assertRegex(periods["p2"]["SegmentURL", None].get("media"), here % "vtt")
        self.assertRegex(periods["p2"]["SegmentURL", None].get("index"), here % "bin")

    def test_a_dash_manifest_that_names_an_address_coax_does_not_read_is_refused(self):
        inside = lambda text: DASH_MPD.replace(b"<BaseURL>https://8.8.4.4/a/</BaseURL>", text)   # noqa: E731
        for mpd, why in ((inside(b"<BaseURL>http://192.168.1.5/a/</BaseURL>"), "manifest: the source names an address coax does not read"),
                         (inside(b"<BaseURL>%s/a/</BaseURL>" % self.fake.url.encode()), "manifest: the source names an address coax does not read"),
                         (inside(b"<BaseURL>file:///etc/</BaseURL>"), "manifest: the source names an address coax does not read"),
                         (inside(b'<Period xmlns:x="http://www.w3.org/1999/xlink" x:href="https://8.8.4.4/p.xml"/>'),
                          "manifest: parts of it are kept at another address"),
                         (b"#EXTM3U\n", "manifest: the source sent no DASH manifest"),
                         (b"<MPD", "manifest: the source sent no DASH manifest")):
            status, body = self.get(self.dash(mpd), "widevine")
            self.assertEqual((status, json.loads(body)), (424, {"error": why}))
            self.assertEqual(self.asked, [(DASH, self.PROXIES)])

    def test_a_dash_stream_is_read_through_warp_or_not_at_all(self):
        location = self.dash(DASH_MPD)
        media = self.manifest(location)[1]["p1"]["SegmentTemplate", None].get("media").replace("$RepresentationID$", "v1")
        del self.asked[:]
        self.warp(False)
        self.assertEqual([self.get(address, "widevine")[0] for address in (location, media.replace("$Number$", "7"))], [404, 404])
        self.assertEqual(self.drm("/3/widevine/warp/manifest")[0], 404)
        self.assertEqual(self.streams(), ["3/widevine/manifest"])
        self.assertEqual(self.asked, [])

    def test_a_quality_limit_leaves_the_pictures_above_it_out_of_a_dash_manifest(self):
        location = self.dash(DASH_MPD)
        self.source[DASH.replace("abc", "next")] = DASH_MPD   # where the first says to read it next
        with mock.patch.object(self.app, "limit_of", return_value=(720, 0)):
            one = self.manifest(location)[1]["p1"]
        self.assertEqual([key for key in one if key[0] == "Representation"], [("Representation", "v1"), ("Representation", "a")])
        with mock.patch.object(self.app, "limit_of", return_value=(0, 2000)):
            self.assertNotIn(("Representation", "v2"), self.manifest(location)[1]["p1"])
        with mock.patch.object(self.app, "limit_of", return_value=(480, 0)):
            status, body = self.get(location, "widevine")
        self.assertEqual((status, json.loads(body)), (424, {"error": "manifest: every version is above the quality limit"}))

    def test_a_dash_manifest_fastchannels_serves_itself_has_its_segments_through_warp(self):
        self.widevine(preview_url="/play/src/9.mpd", manifest_kind="dash", manifest_own=True)
        self.fake.set("/play/src/9.mpd", (200, {"Content-Type": "application/dash+xml"}, MPD))
        self.assertEqual(self.streams(), ["3/widevine/manifest", "3/widevine/warp/manifest"])
        status, _, location = self.drm("/3/widevine/warp/manifest")
        self.assertEqual(status, 302)
        template = self.manifest(location)[1][None]["SegmentTemplate", None]
        self.assertEqual(self.asked, [])   # the manifest is FastChannels', asked as ever (setUp: never through WARP)
        self.source.update({"https://8.8.8.8/7.m4s": b"ENCRYPTED", "https://8.8.8.8/i.mp4": b"INIT"})
        self.assertEqual(self.get(template.get("media").replace("$Number$", "7"), "widevine"), (200, b"ENCRYPTED"))
        self.assertEqual(self.get(template.get("initialization"), "widevine"), (200, b"INIT"))
        self.assertEqual(self.asked, [("https://8.8.8.8/7.m4s", self.PROXIES), ("https://8.8.8.8/i.mp4", self.PROXIES)])
        # Its cookies are this manifest's, not those of every such channel of the provider.
        mine = self.app.renditions.url("drm/3", location.rpartition("/")[2].partition("?")[0])[1]
        self.assertEqual(mine[:2], ("fc1", self.fake.url + "/play/src/9.mpd"))
        self.app.drm.cookies((mine[0], mine[-1])).set("token", "mine")
        self.app.drm.cookies(("fc1", "")).set("token", "another channel's")
        self.get(template.get("media").replace("$Number$", "7"), "widevine")
        self.get(template.get("initialization"), "widevine")
        self.assertEqual(self.sent[-2:], [{"token": "mine"}] * 2)
        def another_channel(cfg):
            ch = next(c for c in cfg["channels"] if c["id"] == 3)
            cfg["channels"].append(dict(ch, id=4, uuid="other-channel", number="4"))
            cfg["lineups"][0]["channels"].append(4)
        self.mutate(another_channel)
        status, _, other = self.drm("/4/widevine/warp/manifest")
        self.assertEqual(status, 302)
        init = self.manifest(other)[1][None]["SegmentTemplate", None].get("initialization")
        self.assertEqual(self.get(urljoin(other, init), "widevine"), (200, b"INIT"))
        self.assertEqual(self.sent[-1], {})
        self.assertEqual(self.get(template.get("initialization"), "widevine"), (200, b"INIT"))
        self.assertEqual(self.sent[-1], {"token": "mine"})
        self.fake.set("/play/src/9.mpd", (302, {"Location": DASH}, b""))
        self.source[DASH] = MPD
        self.manifest(location)
        self.assertEqual(self.asked[-1], (DASH, self.PROXIES))
        # What it names at home, FastChannels itself included, is not read for it.
        self.fake.set("/play/src/9.mpd", (200, {}, MPD.replace(b"https://8.8.8.8/live/", b"/proxy/")))
        self.assertEqual(self.get(location, "widevine")[0], 424)

    def test_a_source_with_a_cookie_is_left_alone(self):
        self.source["https://8.8.8.8/hi.m3u8?q=1"] = VARIANT.replace(b"#EXTM3U", b"#EXTM3U\n" + START)
        self.assertEqual(self.drm("/3/fairplay/manifest")[2], CDN)

    def test_no_playlist_through_warp_says_where_to_start(self):
        self.source["https://8.8.8.8/hi.m3u8?q=1"] = VARIANT.replace(b"#EXTM3U", b"#EXTM3U\n" + START)
        variant = self.get(self.get(self.open())[1].decode().splitlines()[4])[1]
        self.assertNotIn(b"EXT-X-START", variant)

    def test_a_stream_that_starts_in_the_past_has_its_playlists_from_coax(self):
        self.cookie = False
        self.source["https://8.8.8.8/hi.m3u8?q=1"] = VARIANT.replace(b"#EXTM3U", b"#EXTM3U\n" + START)
        status, _, location = self.drm("/3/fairplay/manifest")
        self.assertEqual(status, 302)
        self.assertIn("/client/v1/drm/3/fairplay/live/", location)
        del self.asked[:]
        master = self.get(location)[1].decode().splitlines()
        variant = self.get(urljoin(location, master[4]))[1].decode()
        self.assertNotIn("EXT-X-START", variant)
        self.assertIn('MAP:URI="https://8.8.8.8/init.mp4"', variant)   # the video stays between player and source
        self.assertEqual(variant.splitlines()[-1], "https://8.8.8.8/seg7.m4s")
        self.assertEqual([p for _, p in self.asked], [None, None])   # not through WARP
        self.assertEqual(self.get(location.replace(".m3u8", ".ts"))[0], 404)

    def test_a_quality_limit_does_not_refuse_a_stream_coax_serves_to_start_it_live(self):
        self.cookie = False
        self.source[CDN] = VARIANT.replace(b"#EXTM3U", b"#EXTM3U\n" + START)   # no versions to hold to a limit
        with mock.patch.object(self.app, "limit_of", return_value=(720, 0)):
            self.assertEqual(self.get(self.drm("/3/fairplay/manifest")[2])[0], 200)

    def test_it_needs_no_warp_and_takes_a_start_named_only_in_the_master(self):
        self.cookie = False
        self.warp(False)
        self.source[CDN] = MASTER.replace(b"#EXTM3U", b"#EXTM3U\n" + START)
        location = self.drm("/3/fairplay/manifest")[2]
        self.assertIn("/fairplay/live/", location)
        self.assertNotIn(b"EXT-X-START", self.get(location)[1])

    def test_a_version_with_variables_is_left_to_the_source(self):
        self.cookie = False
        self.source["https://8.8.8.8/hi.m3u8?q=1"] = VARIANT.replace(b"#EXTM3U", b"#EXTM3U\n" + START)
        location = self.drm("/3/fairplay/manifest")[2]
        variant = urljoin(location, self.get(location)[1].decode().splitlines()[4])
        self.source["https://8.8.8.8/hi.m3u8?q=1"] = VARIANT.replace(b"#EXTM3U", b'#EXTM3U\n#EXT-X-DEFINE:NAME="a",VALUE="b"')
        self.assertEqual(self.get(variant)[0], 302)

    def test_any_other_stream_is_left_at_the_source(self):
        self.cookie = False
        early = VARIANT.replace(b"#EXTM3U", b"#EXTM3U\n" + START)
        for why, variant in (("live", VARIANT), ("over", early + b"\n#EXT-X-ENDLIST"), ("refused", None),
                             ("from the end", early.replace(b"OFFSET=2", b"OFFSET=-12"))):
            self.source["https://8.8.8.8/hi.m3u8?q=1"] = variant
            self.assertEqual(self.drm("/3/fairplay/manifest")[2], CDN, why)
        self.source["https://8.8.8.8/hi.m3u8?q=1"] = early
        self.source[CDN] = MASTER.replace(b"#EXTM3U", b'#EXTM3U\n#EXT-X-DEFINE:NAME="a",VALUE="b"')
        self.assertEqual(self.drm("/3/fairplay/manifest")[2], CDN, "variables in the master")

    def test_playlists_are_compressed_for_a_player_that_takes_it(self):
        def ask(address, accept):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            self.addCleanup(conn.close)
            conn.request("GET", address[len("http://coax:7780"):], headers={"Accept-Encoding": accept})
            answer = conn.getresponse()
            self.assertEqual(answer.getheader("Vary"), None if ".mp4" in address or ".m4s" in address else "Accept-Encoding")
            return answer.getheader("Content-Encoding"), answer.read()
        address = self.open()
        plain = self.get(address)[1]
        for accept in ("gzip", "br, gzip;q=0.5, deflate"):
            encoding, body = ask(address, accept)
            self.assertEqual((encoding, gzip.decompress(body)), ("gzip", plain), accept)
        for accept in ("identity", "br", "gzip;q=0", "gzip; q=0.0, br", "gzip;Q=0, identity"):
            self.assertEqual(ask(address, accept), (None, plain), accept)
        base = urljoin("http://coax:7780/client/v1/drm/3/fairplay/warp/", plain.decode().splitlines()[4])
        encoding, body = ask(base, "gzip")   # the long one
        self.assertEqual((encoding, gzip.decompress(body)), ("gzip", self.get(base)[1]))
        segment = urljoin(base, self.get(base)[1].decode().splitlines()[-1])
        self.assertEqual(ask(segment, "gzip"), (None, b"ENCRYPTED"))   # video does not get smaller
        encoding, body = ask(self.dash(DASH_MPD), "gzip")
        self.assertEqual(encoding, "gzip")
        self.assertTrue(ET.fromstring(gzip.decompress(body)).tag.endswith("}MPD"))

    def test_who_gets_a_file(self):
        address = self.open()
        path, _, token = address.partition("?")
        for bad in (path, path + "?t=x", address.replace("/drm/3/", "/drm/4/")):
            self.assertEqual(self.get(bad)[0], 401, bad)
        self.assertEqual(self.get(path[:-37] + "0" * 32 + ".m3u8?" + token)[0], 404)
        self.warp(False)   # never direct instead
        self.assertEqual(self.get(address)[0], 404)
        self.assertEqual(self.asked, [])

    def test_a_long_play_can_still_change_version(self):
        """A player reads the master once and then only the version it plays."""
        lines = self.get(self.open())[1].decode().splitlines()
        self.source["https://8.8.4.4/lo"], now = VARIANT, time.monotonic()
        for minutes in range(0, 60, 10):
            with mock.patch.object(renditions.time, "monotonic", return_value=now + minutes * 60):
                self.assertEqual(self.get(lines[4])[0], 200)
                self.source["https://8.8.8.8/hi.m3u8?q=1"] = VARIANT.replace(b"seg7", b"seg%d" % (100 + minutes))
        with mock.patch.object(renditions.time, "monotonic", return_value=now + 3000):
            self.assertEqual(self.get(lines[6])[0], 200)
        self.assertLess(len(self.app.renditions._urls), 12)   # segments still go
        with mock.patch.object(renditions.time, "monotonic", return_value=now + 5000):   # a pause: the playlists stay
            self.app.renditions.name("drm/9", "https://8.8.8.8/x", ("fc1", "y"))
            self.assertTrue(all(name.endswith(".m3u8") or uuid == "drm/9" for uuid, name in self.app.renditions._urls))
            self.assertEqual(self.get(lines[4])[0], 200)
        with mock.patch.object(renditions.time, "monotonic", return_value=now + 5000 + renditions.PLAY_KEEP + 61):
            self.app.renditions.name("drm/9", "https://8.8.8.8/x", ("fc1", "y"))   # and all of it after the play
        self.assertEqual(len(self.app.renditions._urls), 1)

    def test_a_refusal_and_an_address_at_home(self):
        address = self.open()
        for answer in (None, "http://192.168.1.1/x", b"<html>"):
            self.source[CDN] = answer
            self.assertEqual(self.get(address)[0], 424, answer)
        self.source[CDN] = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nhttp://127.0.0.1/x\n"
        inner = self.get(address)[1].decode().splitlines()[-1]
        self.assertEqual(self.get(inner)[0], 424)
        self.assertNotIn("127.0.0.1", str(self.asked) + inner)

    def test_the_limit_away_leaves_versions_out(self):
        address = self.open()
        self.mutate(lambda cfg: cfg.update(quality={"home": None, "away": {"max_height": 720}}))
        body = self.get(address)[1].decode()
        self.assertEqual((body.count("STREAM-INF"), "1280x720" in body), (1, True))
        self.mutate(lambda cfg: cfg.update(quality={"home": None, "away": {"max_kbps": 500}}))
        self.assertEqual(self.get(address)[0], 424)
        self.source[CDN] = VARIANT
        self.assertEqual(self.get(address)[0], 424)

    def test_fastchannels_itself_stays_direct(self):
        settings = self.app.store.get()["egress"]
        self.assertEqual(egress.warp_socks(settings), "coax-warp:1080")
        self.assertEqual(egress.endpoint_for(settings, "fc1", kind="fastchannels"), (egress.DIRECT, None))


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
        next(iter(drm._plays.values()))["seen"] -= drmrelay.HELD_FOR
        drm.note("Sam", None, "10.0.0.6", 3, "One", "fairplay")
        self.assertEqual(list(drm._plays), [("Sam", "10.0.0.6")])

    def playing(self, name="sling"):
        return self.app.hub.on_source(next(p for p in self.store.get()["providers"] if p["id"] == "fc1"), name)

    def bridge_choice(self, token):
        status, body, _ = self.request("GET", "/client/v1/channels/3/bridge", headers={"Authorization": "Bearer " + token})
        self.assertEqual(status, 200)
        return body["bridge"]

    def test_bridge_needs_a_free_tuner_and_source_slot(self):
        self.limit_one()
        self.bridge_fc()
        with mock.patch.object(self.app.hub, "_free_locked", return_value=False):
            self.assertEqual(self.bridge_choice(self.token), "direct")
        self.assertEqual(self.bridge_choice(self.token), "start")
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        self.assertEqual(self.bridge_choice(self.other), "direct")
        self.assertEqual(len(self.playing()), 1)

    def test_bridge_tune_consumes_its_decision_once_and_uses_only_the_chosen_feed(self):
        self.limit_one()
        self.bridge_fc()
        self.assertEqual(self.bridge_choice(self.token), "start")
        hub = self.app.hub
        who, = hub._bridge_plans
        with mock.patch.object(hub, "_open", return_value=(None, False)) as opening:
            for _ in range(2):
                status, _, _ = self.request("GET", "/stream/u3.ts?bridge=1", headers={"Authorization": "Bearer " + self.token})
                self.assertEqual(status, 409)
        self.assertEqual(opening.call_args.kwargs["replacing"], who)
        opening.assert_called_once()
        self.assertTrue(opening.call_args.kwargs["bridge_only"])
        [(ref, provider)] = opening.call_args.args[1]
        self.assertEqual((provider["id"], ref["stream_id"]), ("fc1", "9"))

    def test_non_fastchannels_check_cancels_previous_arrival_but_clock_does_not(self):
        self.limit_one()
        self.bridge_fc()
        self.assertEqual(self.bridge_choice(self.token), "start")
        for query in ("?clock=1", ""):
            status, body, _ = self.request("GET", "/client/v1/channels/1/bridge" + query,
                                           headers={"Authorization": "Bearer " + self.token})
            self.assertEqual(status, 200)
            self.assertEqual(body["bridge"], "direct")
            self.assertEqual(bool(self.app.hub._bridge_plans), bool(query))

    def test_bridge_plan_rejects_another_channel_or_a_changed_primary_feed(self):
        self.limit_one()
        self.groups["10"] = self.groups["9"]  # same priority, so the new first ref wins
        self.bridge_fc()
        hub = self.app.hub
        with mock.patch.object(hub, "_open") as opening:
            self.assertEqual(self.bridge_choice(self.token), "start")
            who, = hub._bridge_plans
            self.assertIsNone(hub.bridge_view("u1", who, "ip", "app"))
            self.assertEqual(self.bridge_choice(self.token), "start")
            self.mutate(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 3)["streams"].insert(
                0, {"provider": "fc1", "stream_id": "10"}))
            self.assertIsNone(hub.bridge_view("u3", who, "ip", "app"))
            opening.assert_not_called()

    def test_only_the_bridge_tune_can_displace_a_watch_or_hold(self):
        self.limit_one()
        self.bridge_fc()
        hub = self.app.hub
        provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
        line = next(l for l in provider["lines"] if l["id"] == "bridge")
        watch = hubmod.WatchSession(hub, "w1", "tv", provider, line, {"stream_id": "9"}, "", "ip", "app")
        watch.stop = mock.Mock(side_effect=lambda reason: hub.line_release(watch))
        hold = hubmod.LineHold(provider, line, "probe", mock.Mock(side_effect=lambda: hub.line_release(hold)))
        for holder in (hold, watch):
            hub._hold_locked(holder, ("fc1", "bridge"))
            self.assertEqual(self.bridge_choice(self.token), "start")
            holder.stop.assert_not_called()
            who, = hub._bridge_plans
            with mock.patch.object(hub, "_stream_url", return_value=None) as build:
                self.assertIsNone(hub.bridge_view("u3", who, "ip", "app"))
                build.assert_called_once()
            holder.stop.assert_called_once()

    def test_stale_bridge_start_cannot_displace_a_hold(self):
        self.limit_one()
        self.bridge_fc()
        hub = self.app.hub
        provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
        line = next(l for l in provider["lines"] if l["id"] == "bridge")
        hold = hubmod.LineHold(provider, line, "probe", mock.Mock())
        hub._hold_locked(hold, ("fc1", "bridge"))
        for change in ("superseded", "expired"):
            self.assertEqual(self.bridge_choice(self.token), "start")
            who, = hub._bridge_plans
            deadline = hub._bridge_plans[who].until

            def busy(*args, **kwargs):
                self.assertNotIn(who, hub._bridge_plans)
                if change == "superseded":
                    hub.begin_bridge_check(who)
                else:
                    clock.monotonic.return_value = deadline
                return None, True

            with mock.patch.object(hubmod, "time", wraps=hubmod.time) as clock, \
                    mock.patch.object(hub, "_open", side_effect=busy) as attempt:
                self.assertIsNone(hub.bridge_view("u3", who, "ip", "app"))
                attempt.assert_called_once()
                hold.stop.assert_not_called()

    def test_bridge_check_expires_during_final_capacity_scan(self):
        self.limit_one()
        self.bridge_fc()
        hub = self.app.hub
        provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
        line = next(l for l in provider["lines"] if l["id"] == "bridge")
        hold = hubmod.LineHold(provider, line, "probe", mock.Mock(side_effect=lambda: hub.line_release(hold)))
        hub._hold_locked(hold, ("fc1", "bridge"))
        self.assertEqual(self.bridge_choice(self.token), "start")
        who, = hub._bridge_plans
        deadline = hub._bridge_checks[who][0]
        room = hub._bridge_room_locked

        def scan(*args):
            result = room(*args)
            if capacity.call_count == 2:
                clock.monotonic.return_value = deadline
            return result

        relay = mock.Mock()
        with mock.patch.object(hubmod, "time", wraps=hubmod.time) as clock, \
                mock.patch.object(hub, "_bridge_room_locked", side_effect=scan) as capacity:
            self.assertIsNone(hub.bridge_view("u3", who, "ip", "app", relay=relay))
            self.assertEqual(capacity.call_count, 2)
            hold.stop.assert_not_called()
            self.assertEqual(relay.eligible.call_args.kwargs["until"], deadline)

    def test_changed_direct_play_cannot_displace_a_hold(self):
        self.limit_one()
        self.bridge_fc()
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        hub, relay = self.app.hub, self.app.drm
        (who, *_), = relay.held()
        play = relay.current(who)
        play["source"] = ("fc1", "10")
        provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
        line = next(l for l in provider["lines"] if l["id"] == "bridge")
        hold = hubmod.LineHold(provider, line, "probe", mock.Mock())
        hub._hold_locked(hold, ("fc1", "bridge"))
        self.assertEqual(self.bridge_choice(self.token), "direct")
        self.assertNotIn(who, hub._bridge_plans)
        for change in ("revived", "replaced"):
            play["seen"] -= drmrelay.PLAY_FOR
            self.assertEqual(self.bridge_choice(self.token), "start")

            def busy(*args, **kwargs):
                if change == "revived":
                    self.assertTrue(relay.refresh(who, play, 3, "fairplay"))
                else:
                    relay.note("Sam", {"id": who[0], "name": "TV"}, "ip", 4, "Two", "fairplay", ("fc1", "10"))
                    self.assertIsNot(relay.current(who), play)
                return None, True

            with mock.patch.object(hub, "_open", side_effect=busy) as attempt:
                headers = {"Authorization": "Bearer " + self.token}
                self.assertEqual(self.request("GET", "/stream/u3.ts?bridge=1", headers=headers)[0], 409)
                attempt.assert_called_once()
                hold.stop.assert_not_called()

    def cross_line_watch(self):
        hub = self.app.hub
        provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
        line = {"id": "other"}
        watch = hubmod.WatchSession(hub, "w1", "tv", provider, line, {"stream_id": "10"}, "", "ip", "app")
        watch.stop = mock.Mock(side_effect=lambda reason: hub._release(watch))
        hub._sessions.append(watch)
        hub._hold_locked(watch, ("fc1", "other"))
        return provider, watch

    def test_bridge_can_free_source_on_another_line(self):
        self.limit_one()
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1")["sources"]["sling"].update(limit=2))
        self.bridge_fc()
        self.groups["10"] = self.groups["9"]
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        hub = self.app.hub
        _, watch = self.cross_line_watch()
        self.assertEqual(self.bridge_choice(self.other), "start")
        watch.stop.assert_not_called()
        who, = hub._bridge_plans
        with mock.patch.object(hub, "_stream_url", return_value=None) as build:
            self.assertIsNone(hub.bridge_view("u3", who, "ip", "app"))
            build.assert_called_once()
        watch.stop.assert_called_once_with("taken")

    def test_bridge_can_reclaim_provider_capacity_from_a_probe_on_another_line(self):
        self.limit_one()
        self.bridge_fc()
        hub = self.app.hub
        provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
        provider["max_streams"] = 1
        hold = hubmod.LineHold(provider, {"id": "other"}, "probe", mock.Mock())
        hub._hold_locked(hold, ("fc1", "other"))
        ref = {"stream_id": "9"}
        self.assertEqual(hub._bridge_room_locked(provider, ref, None), (True, hold))
        hold.stop.assert_not_called()
        # Freeing provider capacity alone cannot clear a full destination line.
        line = next(l for l in provider["lines"] if l["id"] == "bridge")
        line["max_streams"] = 1
        hub._hold_locked(object(), ("fc1", "bridge"))
        provider["max_streams"] = 2
        self.assertEqual(hub._bridge_room_locked(provider, ref, None), (False, None))

    def test_bridge_rechecks_target_before_taking_provider_slot(self):
        self.limit_one()
        self.bridge_fc()
        hub = self.app.hub
        provider, watch = self.cross_line_watch()
        provider["max_streams"] = 1
        ref = {"stream_id": "9"}
        self.assertEqual(hub._bridge_room_locked(provider, ref, None), (True, watch))
        line = next(l for l in provider["lines"] if l["id"] == "bridge")
        line["max_streams"] = 1
        hub._hold_locked(object(), ("fc1", "bridge"))
        provider["max_streams"] = 2
        self.assertEqual(hub._bridge_room_locked(provider, ref, None), (False, None))
        watch.stop.assert_not_called()

    def test_bridge_decision_expires_when_device_starts_a_new_play(self):
        self.limit_one()
        self.bridge_fc()
        self.assertEqual(self.bridge_choice(self.token), "start")
        with remote():
            self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        with mock.patch.object(self.app.hub, "_open", return_value=(None, False)) as opening:
            status, _, _ = self.request("GET", "/stream/u3.ts?bridge=1", headers={"Authorization": "Bearer " + self.token})
            self.assertEqual(status, 409)
            opening.assert_not_called()
        self.assertEqual(len(self.app.drm.held()), 1)

    def test_bridge_checks_channel_grants(self):
        self.app.users.update("Sam", grants={"lineups": "all", "add": [], "cut": ["3"]})
        self.assertEqual(self.ask("GET", "/channels/3/bridge", self.token)[0], 403)

    def test_bridge_rechecks_capacity_when_the_media_request_arrives(self):
        self.limit_one()
        self.bridge_fc()
        self.assertEqual(self.bridge_choice(self.token), "start")
        self.assertEqual(self.drm("/3/fairplay/manifest", token=self.other)[0], 302)
        status, _, _ = self.request("GET", "/stream/u3.ts?bridge=1", headers={"Authorization": "Bearer " + self.token})
        self.assertEqual(status, 409)
        self.assertEqual(len(self.playing()), 1)

    def test_direct_play_survives_a_stale_tune_and_joins_a_ready_bridge(self):
        from tests.fixtures.hub.support import EngineCommand, fake_stream_url, wait_for
        self.limit_one()
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1")["sources"]["sling"].update(limit=2))
        self.bridge_fc()
        engine = EngineCommand()
        hub = hubmod.Hub(self.store.get, stream_url=fake_stream_url, engine_command=engine)
        hub.outside = self.app.hub.outside
        self.app.hub = hub
        self.addCleanup(hub.shutdown)

        def tune(token, code=200):
            media = self.ask("GET", "/channels/3/media-token", token)[1]["t"]
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
            self.addCleanup(conn.close)
            conn.request("GET", "/stream/u3.ts?bridge=1&t=" + media)
            response = conn.getresponse()
            self.addCleanup(response.close)
            self.assertEqual(response.status, code)
            if code == 200:
                self.assertEqual(len(response.read(188 * 220)), 188 * 220)

        self.assertEqual(self.bridge_choice(self.token), "direct")
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        tune(self.token, 409)
        self.assertEqual(len(self.app.drm.held()), 1)
        self.assertEqual(self.bridge_choice(self.other), "start")
        clock = "/channels/3/bridge?clock=1&playing=1"
        self.assertIsNone(self.ask("GET", clock, self.other)[1]["pts"])  # no tune, leaves plan intact
        tune(self.other)
        self.assertTrue(wait_for(lambda: hub._takes(hub._sessions[0])))
        for bad in ("nan", "inf", "bad"):
            self.assertEqual(self.ask("GET", clock + "&position=" + bad, self.other)[0], 400)
        with mock.patch.object(hub._sessions[0].share, "bridge_time", return_value=123.25) as sample:
            self.assertEqual(self.ask("GET", clock + "&position=12.5", self.other)[1]["pts"], 123.25)
            sample.assert_called_once_with(12.5, viewer=hub._sessions[0].share.live[0], pictures=False,
                                           frames=None, catch_up=False, minimum=0, now=mock.ANY, reply=mock.ANY)
            self.assertEqual(self.ask("GET", clock, self.other, **{"X-Coax-Frames": "bad"})[0], 400)
            header = {"X-Coax-Frames": "12.5,a.120,b.96,c.72,d.48,e.24"}
            self.assertIsNone(self.ask("GET", clock, self.token, **header)[1]["pts"])
            self.assertEqual(self.ask("GET", clock, self.other, **header)[1]["pts"], 123.25)
            self.assertEqual(sample.call_args.kwargs["frames"][1][10], 0.120)
            self.assertEqual(sample.call_args.kwargs["minimum"], .165)
            stream = hub._sessions[0].share
            with stream.cond:
                stream._pictures.starts[stream.live[0]] = time.monotonic() + 5
                stream._pictures.targets[stream.live[0]] = (0, stream._pictures.starts[stream.live[0]] + 10)
            reply = self.ask("GET", clock, self.other, **header)[1]
            self.assertNotIn("step_aware", reply)
            self.assertTrue(0 < reply["start_in"] <= 5)
            self.assertEqual(reply["pts"], 123.25)
            self.assertNotIn("start_in", self.ask("GET", clock, self.other)[1])
            self.assertNotIn("start_in", self.ask("GET", clock + "&reset=1", self.other, **header)[1])
            self.assertFalse(stream._pictures.targets)
            self.assertNotIn("start_in", self.ask("GET", clock, self.other, **header)[1])
            self.assertEqual(self.ask("GET", clock + "&min_step_ms=165", self.other, **header)[0], 200)
            self.assertEqual(sample.call_args.kwargs["minimum"], .145)
            declared = clock + "&min_step_ms=40"
            self.assertNotIn("step_aware", self.ask("GET", declared, self.other)[1])
            wait = {"X-Coax-Frames": "wait"}
            self.assertNotIn("step_aware", self.ask("GET", declared, self.other, **wait)[1])
            self.assertIs(self.ask("GET", declared, self.other, **header)[1]["step_aware"], True)
            self.assertEqual(sample.call_args.kwargs["minimum"], .040)
            self.assertEqual(self.ask("GET", clock + "&min_step_ms=bad", self.other, **header)[0], 400)
            self.assertEqual(self.ask("GET", clock + "&min_step_ms=bad", self.other, **{"X-Coax-Frames": "wait"})[0], 200)
            self.assertEqual(sample.call_args.kwargs["minimum"], 0)
            reply = self.ask("GET", clock + "&catch_up=1", self.other, **header)[1]
            self.assertTrue(sample.call_args.kwargs["catch_up"])
            self.assertFalse(reply["advance"])
            self.assertIs(sample.call_args.kwargs["viewer"], hub._sessions[0].share.live[0])
            self.assertEqual(self.ask("GET", clock, self.other)[1]["pts"], 123.25)
            self.assertIsNone(self.ask("GET", clock, self.token)[1]["pts"])

        def behind(*args, reply, **kwargs):
            reply["rejoin"] = True

        with mock.patch.object(hub._sessions[0].share, "bridge_time", side_effect=behind):
            self.assertIs(self.ask("GET", clock, self.other, **header)[1]["rejoin"], True)
            self.assertNotIn("rejoin", self.ask("GET", clock, self.token, **header)[1])
        with mock.patch.object(self.app.ads, "handoff", return_value=(True, None)):
            self.assertEqual(self.ask("GET", "/channels/3/bridge?playing=1", self.token)[1]["bridge"], "ready")
        (who, *_), = self.app.drm.held()
        play = self.app.drm.current(who)
        session, join = hub._sessions[0], hub._join

        def change_feed(*args, **kwargs):
            joined = join(*args, **kwargs)
            with hub._lock:
                session.cur_key = ("fc1", "10")
            return joined

        with mock.patch.object(session, "cur_key", session.cur_key), mock.patch.object(hub, "_join", change_feed):
            tune(self.token, 409)
            self.assertEqual(session.cur_key, ("fc1", "10"))
            self.assertIs(self.app.drm.current(who), play)
            self.assertEqual(len(session.share.live), 1)
        with mock.patch.object(self.app.ads, "handoff", return_value=(True, None)):
            self.assertEqual(self.ask("GET", "/channels/3/bridge?playing=1", self.token)[1]["bridge"], "ready")
        asked = time.monotonic()
        tune(self.token)
        self.app.drm.note("Sam", {"id": who[0], "name": "TV"}, "ip", 3, "One", "fairplay", ("fc1", "9"), asked)
        self.assertEqual(self.app.drm.held(), [])
        self.assertEqual((engine.count(), len(hub._sessions[0].share.live)), (1, 2))
        share = hub._sessions[0].share
        with mock.patch.object(share, "bridge_time", return_value=10), mock.patch.object(share.live[0], "engine"):
            self.assertIsNone(self.ask("GET", clock, self.other)[1]["pts"])
            reply = self.ask("GET", clock, self.token)[1]
            self.assertEqual(reply["pts"], 10)
            self.assertTrue(reply["joining"])
            self.assertFalse(self.ask("GET", clock, self.other)[1]["joining"])

    def test_direct_play_revived_during_arrival_scan_needs_handoff(self):
        self.limit_one()
        self.bridge_fc()
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        hub, relay = self.app.hub, self.app.drm
        (who, *_), = relay.held()
        play = relay.current(who)
        play["seen"] -= drmrelay.PLAY_FOR

        def scan(key, left, arrival=False):
            self.assertTrue(arrival)
            self.assertTrue(relay.refresh(who, play, 3, "fairplay"))
            return True

        stream = types.SimpleNamespace(live=[1], ended=False, pulled=time.monotonic(), handoff=scan)
        session = types.SimpleNamespace(cur_key=("fc1", "9"), line_id="bridge", extra_slots=[], closed=False, had_video=True, share=stream,
                                        no_video=0, screen=None, reserve_empty=True, locking=False, switch_msg=None)
        with mock.patch.object(hub, "_sessions", [session]), mock.patch.object(hub, "_join", return_value=None) as join:
            self.assertEqual(self.bridge_choice(self.token), "direct")
            self.assertNotIn(who, hub._bridge_plans)
            self.assertIs(relay.current(who), play)
            status, _, _ = self.request("GET", "/stream/u3.ts?bridge=1", headers={"Authorization": "Bearer " + self.token})
            self.assertEqual(status, 409)
            join.assert_not_called()
            self.assertIs(relay.current(who), play)
            session.reserve_empty = False
            self.assertEqual(self.bridge_choice(self.token), "direct")

    def test_ready_join_rechecks_direct_play_and_decision_before_retiring(self):
        self.limit_one()
        self.bridge_fc()
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        hub, relay = self.app.hub, self.app.drm
        (who, *_), = relay.held()
        play = relay.current(who)
        stream = types.SimpleNamespace(cond=threading.Condition(), _marked=False, live=[1], ended=False, pulled=time.monotonic())
        session = types.SimpleNamespace(cur_key=("fc1", "9"), line_id="bridge", extra_slots=[], closed=False, had_video=True, share=stream,
                                        no_video=0, screen=None, reserve_empty=False, locking=False, switch_msg=None)
        headers = {"Authorization": "Bearer " + self.token}
        with mock.patch.object(hub, "_sessions", [session]):
            for race in ("refresh", "new check", "active backup"):
                with self.subTest(race=race):
                    joined = mock.Mock(session=session, dropped=False)
                    stream.live = [1, joined]

                    def join(*args, **kwargs):
                        if race == "refresh":
                            self.assertTrue(relay.refresh(who, play, 3, "fairplay"))
                        else:
                            hub.begin_bridge_check(who)
                        return joined

                    if race == "active backup":
                        play.update(source=("fc1", "10"), seen=time.monotonic())
                        self.assertEqual(self.bridge_choice(self.token), "direct")
                        self.assertNotIn(who, hub._bridge_plans)
                        continue
                    play["seen"] -= drmrelay.PLAY_FOR
                    self.assertEqual(self.bridge_choice(self.token), "ready")
                    with mock.patch.object(hub, "_join", side_effect=join) as attempt:
                        self.assertEqual(self.request("GET", "/stream/u3.ts?bridge=1", headers=headers)[0], 409)
                    attempt.assert_called_once()
                    joined.close.assert_called_once_with()
                    self.assertIs(relay.current(who), play)

    def test_delayed_bridge_arrival_cannot_replace_a_matched_ad_picture(self):
        self.limit_one()
        self.bridge_fc()
        hub = self.app.hub
        cfg = self.store.get()
        channel = next(c for c in cfg["channels"] if c["id"] == 3)
        provider = next(p for p in cfg["providers"] if p["id"] == "fc1")
        feed = ("fc1", "9")
        pins = {}

        def scan(key, left, arrival=False):
            if arrival:
                self.assertTrue(hub.bridge_handoff(3, feed, "tv", 4, check=hub.begin_bridge_check("tv")))
            pins[key] = left
            return True

        stream = types.SimpleNamespace(cond=threading.Condition(), end=188, live=[1], ended=False, pulled=time.monotonic(),
                                       _pictures=types.SimpleNamespace(next_check=0), handoff=scan)
        session = types.SimpleNamespace(cur_key=feed, line_id="bridge", extra_slots=[], closed=False, had_video=True, share=stream,
                                        no_video=0, screen=None, reserve_empty=True, locking=False, switch_msg=None)
        with mock.patch.object(hub, "_sessions", [session]), mock.patch.object(hub, "_join") as join:
            self.assertEqual(hub.bridge_choice(channel, provider, channel["streams"][0], {}, "tv",
                                               check=hub.begin_bridge_check("tv")), "warming")
            join.return_value.session = session
            join.return_value.aligned_end = stream.end
            join.return_value.aligned_buffered = True
            join.return_value.dropped = False
            stream.live.append(join.return_value)
            self.assertIs(hub.bridge_view("u3", "tv", "ip", "app"), join.return_value)
            self.assertEqual(pins[join.call_args.args[-1]], 4)

            def direct(key, left):
                self.assertEqual(hub.bridge_choice(channel, provider, {"stream_id": "10"}, {}, "tv",
                                                   check=hub.begin_bridge_check("tv")), "direct")
                return True

            stream.handoff = direct
            self.assertFalse(hub.bridge_handoff(3, feed, "tv", 4, check=hub.begin_bridge_check("tv")))
            self.assertNotIn("tv", hub._bridge_plans)

    def test_direct_check_cancels_previous_bridge_arrival(self):
        self.limit_one()
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1")["sources"]["sling"].update(limit=2))
        self.bridge_fc()
        hub = self.app.hub
        cfg = self.store.get()
        channel = next(c for c in cfg["channels"] if c["id"] == 3)
        provider = next(p for p in cfg["providers"] if p["id"] == "fc1")

        def choose(viewer, sid):
            return hub.bridge_choice(channel, provider, {"stream_id": sid}, {}, viewer,
                                     check=hub.begin_bridge_check(viewer))

        self.assertEqual(choose("tv", "9"), "direct")
        self.assertEqual(choose("phone", "9"), "start")
        self.assertEqual(choose("phone", "10"), "direct")
        self.assertEqual(choose("tablet", "9"), "start")
        self.assertEqual(choose("tablet", "10"), "direct")
        self.assertEqual(choose("tv", "10"), "direct")
        self.assertEqual(choose("phone", "9"), "direct")

    def test_simultaneous_arrivals_choose_one_bridge_starter(self):
        self.limit_one()
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1")["sources"]["sling"].update(limit=2))
        self.bridge_fc()
        self.assertEqual(self.bridge_choice(self.token), "direct")
        self.assertEqual(self.bridge_choice(self.token), "direct")
        self.assertEqual(self.bridge_choice(self.other), "start")
        self.assertEqual(self.bridge_choice(self.login(device_name="Tablet")[1]["token"]), "warming")
        self.assertEqual(self.playing(), [])

    def test_bridge_on_second_viewer_of_two_stream_source(self):
        self.limit_one()
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1")["sources"]["sling"].update(limit=2))
        self.bridge_fc()
        self.assertEqual(self.bridge_choice(self.token), "direct")
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        self.assertEqual(self.bridge_choice(self.token), "direct")
        self.assertEqual(self.bridge_choice(self.other), "start")
        self.assertEqual(len(self.playing()), 1)
        session = types.SimpleNamespace(cur_key=("fc1", "9"), line_id="bridge", extra_slots=[], closed=False, had_video=False,
                                        share=types.SimpleNamespace(live=[1], ended=False, pulled=time.monotonic()),
                                        no_video=0, screen=None, reserve_empty=False, locking=False, switch_msg=None)
        with mock.patch.object(self.app.hub, "_sessions", [session]):
            self.assertEqual(self.bridge_choice(self.token), "direct")
            self.assertEqual(self.bridge_choice(self.other), "warming")
            session.had_video = True
            self.assertEqual(self.bridge_choice(self.token), "direct")  # active player needs playing=1
            self.app.drm._plays.clear()
            session.reserve_empty = True
            session.share = share.Share(session)
            session.share.add(share.Viewer(session, {}, "ip", "app"))
            session.share.pulled = time.monotonic()
            self.assertEqual(self.bridge_choice(self.other), "warming")
            session.reserve_empty = False
            self.assertEqual(self.bridge_choice(self.other), "ready")

    def test_bridge_on_third_viewer_and_only_with_a_route(self):
        self.limit_one()
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1")["sources"]["sling"].update(limit=4))
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        self.assertEqual(self.drm("/3/fairplay/manifest", token=self.other)[0], 302)
        third = self.login(device_name="Tablet")[1]["token"]
        self.assertEqual(self.bridge_choice(third), "direct")
        self.bridge_fc()
        self.assertEqual(self.bridge_choice(third), "start")

    def test_a_play_counts_until_its_device_plays_something_else(self):
        self.limit_one()
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        self.assertEqual(self.playing(), ["FC One (coax app)"])
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)          # the same device again
        self.assertStep(self.drm("/3/fairplay/manifest", token=self.other), 409, recorder.SOURCE_FULL)
        play, = self.app.drm._plays.values()
        play["seen"] -= 3600                                                # a player asks for its key once
        self.assertEqual((self.rows(), self.playing()), ([], ["FC One (coax app)"]))
        token = self.ask("GET", "/channels/1/media-token", self.token)[1]["t"]
        uuid = next(c["uuid"] for c in self.store.get()["channels"] if c["id"] == 1)
        self.mutate(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 1).update(enabled=False))   # nothing to tune
        self.request("GET", "/stream/%s.ts?t=%s" % (uuid, token))           # as a player asks: no header
        self.assertEqual(self.playing(), [])
        self.assertEqual(self.drm("/3/fairplay/manifest", token=self.other)[0], 302)
        play, = self.app.drm._plays.values()
        play["seen"] -= drmrelay.HELD_FOR
        self.assertEqual(self.playing(), [])

    def test_a_play_belongs_to_the_device_whatever_its_profile(self):
        self.limit_one()
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        device = next(d for d in self.app.devices.list() if d["name"] == "Den TV")
        self.assertTrue(self.app.devices.set_profile(device["id"], self.app.users.add_profile(device["user"], "Kid")))
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)          # not refused by its own play
        self.assertEqual(len(self.playing()), 1)
        self.ask("GET", "/channels/1/media-token", self.token)
        self.request("GET", "/stream/unknown.ts", headers={"Authorization": "Bearer " + self.token})
        self.assertEqual(self.playing(), [])

    def test_bridge_without_a_direct_play_discards_pending_answers_and_leaves_new_plays(self):
        relay, tv = self.app.drm, {"id": "tv", "name": "TV"}
        args = ("Sam", tv, "ip", 3, "One", "widevine", ("fc1", "9"))
        asked = time.monotonic()
        relay.switched(("tv",), None)
        self.assertIsNone(relay.note(*args, asked))
        first = relay.note(*args)
        second = relay.note(*args)
        relay.switched(("tv",), None)
        relay.switched(("tv",), first)
        self.assertIs(relay.current(("tv",)), second)

    def test_a_play_that_fails_late_leaves_the_next_one(self):
        relay, tv = self.app.drm, {"id": "tv", "name": "TV"}
        first = relay.note("Sam", tv, "ip", 3, "One", "widevine", ("fc1", "9"))
        relay.note("Sam", tv, "ip", 4, "Two", "widevine", ("fc1", "10"))
        relay.ended("Sam", tv, "ip", first)
        self.assertEqual([p[1] for p in relay.held()], ["Two"])

    def test_an_older_answer_does_not_take_the_place_of_a_newer_play(self):
        relay, tv, now = self.app.drm, {"id": "tv", "name": "TV"}, drmrelay.time.monotonic
        relay.note("Sam", tv, "ip", 3, "One", "widevine", ("fc1", "9"))
        asked = now()
        relay.note("Sam", tv, "ip", 4, "Two", "widevine", ("fc1", "10"))
        relay.note("Sam", tv, "ip", 3, "One", "widevine", ("fc1", "9"), asked)      # One's license
        self.assertEqual([p[1] for p in relay.held()], ["Two"])

    def test_a_play_its_app_reports_counts_until_the_app_ends_it(self):
        relay, tv = self.app.drm, {"id": "tv", "name": "TV"}
        me = ("Sam", tv, "ip")
        start = lambda: relay.note(*me, 3, "One", "widevine", ("fc1", "9"))
        start()
        relay.reported(*me, 3, "play-1", False)
        self.assertEqual((relay.plays(), len(relay.held())), ([], 1))   # Status has the app's report instead
        relay._plays[("tv",)]["seen"] -= drmrelay.HELD_FOR - 1
        relay.reported(*me, 3, "play-1", False)
        relay._plays[("tv",)]["seen"] -= 60
        self.assertEqual(len(relay.held()), 1)                          # longer than a play nobody reports
        relay.reported(*me, 4, "play-0", True)                          # another channel's end
        start()                                                         # the same channel again
        relay.reported(*me, 3, "play-1", True)                          # the end of the play before, late
        self.assertEqual(len(relay.held()), 1)
        relay.reported(*me, 3, "play-2", True)                          # its app's first report came ahead of its start
        self.assertEqual(relay.held(), [])
        start()
        relay.reported(*me, 3, "play-2", False)
        asked = drmrelay.time.monotonic()
        relay.reported(*me, 3, "play-2", True)
        relay.note(*me, 3, "One", "widevine", ("fc1", "9"), asked)      # its license, on the way meanwhile
        self.assertEqual(relay.held(), [])
        for _ in range(2):                                              # one play that tries another key system
            start()
            relay.reported(*me, 3, "play-3", False)
        relay.reported(*me, 3, "play-3", True)
        self.assertEqual(relay.held(), [])

    def test_an_app_that_reports_its_play_takes_and_gives_back_a_place(self):
        self.limit_one()
        report = lambda sta: self.assertEqual(self.ask("POST", "/playing", self.token, {
            "play": "11111111-2222", "kind": "channel", "id": "3", "stream": "fairplay", "elapsed": 1,
            "cmcd": {"sta": sta}})[0], 204)
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        report("p")
        self.assertStep(self.drm("/3/fairplay/manifest", token=self.other), 409, recorder.SOURCE_FULL)
        report("q")
        self.assertEqual(self.drm("/3/fairplay/manifest", token=self.other)[0], 302)

    def test_a_failed_start_leaves_the_retry_of_the_same_channel(self):
        relay, tv = self.app.drm, {"id": "tv", "name": "TV"}
        first = relay.note("Sam", tv, "ip", 3, "One", "widevine", ("fc1", "9"))
        relay.note("Sam", tv, "ip", 3, "One", "widevine", ("fc1", "9"))
        relay.ended("Sam", tv, "ip", first)
        self.assertEqual(len(relay.held()), 1)

    def test_an_answer_that_comes_after_the_device_left_is_no_play(self):
        relay, tv = self.app.drm, {"id": "tv", "name": "TV"}
        asked = drmrelay.time.monotonic()
        relay.note("Sam", tv, "ip", 3, "One", "widevine", ("fc1", "9"))
        relay.ended("Sam", tv, "ip")
        relay.note("Sam", tv, "ip", 3, "One", "widevine", ("fc1", "9"), asked)     # its license, on the way meanwhile
        self.assertEqual(relay.held(), [])
        relay.note("Sam", tv, "ip", 3, "One", "widevine", ("fc1", "9"), drmrelay.time.monotonic())
        self.assertEqual(len(relay.held()), 1)

    def test_a_play_that_does_not_start_gives_its_place_back(self):
        self.limit_one()
        self.fake.set(FP + ".m3u8", (503, {}, b""))
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 424)
        self.assertEqual(self.playing(), [])

    def test_a_full_source_starts_the_play_on_the_next_one_with_the_same_key_fields(self):
        self.limit_one()
        first = fastchannels.load_state("fc1")["resolved"]["9"]
        other = {k: v.replace(FP, "/play/other/fairplay") if isinstance(v, str) else v for k, v in first.items()}
        self.fake.set("/play/other/fairplay.m3u8", (302, {"Location": "https://8.8.8.8/other.m3u8"}, b""))

        def second(entry):
            with fastchannels.state_lock("fc1"):
                fastchannels.save_state("fc1", dict(fastchannels.load_state("fc1"), resolved={"9": first, "10": entry}))
        second(dict(other, req_data="UkVR"))                                # no player uses it with the relay
        self.mutate(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 3)["streams"].insert(0, {"provider": "fc1", "stream_id": "10"}))
        self.assertEqual(self.drm("/3/fairplay/manifest")[2], CDN)          # Sling before Fubo, whatever the channel says
        self.assertEqual(self.drm("/3/fairplay/manifest", token=self.other)[2], "https://8.8.8.8/other.m3u8")
        self.assertEqual((self.playing(), self.playing("fubo")), (["FC One (coax app)"],) * 2)
        self.app.drm._plays.pop(next(k for k, p in self.app.drm._plays.items() if p["source"][1] == "10"))
        second(dict(other, server_certificate="QUJD"))                       # the app got the first one's fields
        self.assertEqual(self.drm("/3/fairplay/manifest", token=self.other)[0], 409)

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
