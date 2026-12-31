"""The security and UI audit: cross-site requests to the web API, artwork that must stay on the public internet, the
sidecar passthrough's canary, detail read turns, who owns a conversion, and the page behaviors found with them."""

import datetime
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import stat
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import urllib3
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app import config as configmod
from app import netguard
from app.plexserver import server as plexserver
from app.plexserver import transcode
from tests import test_plex_transcode as txtests
from tests import test_server_api as apitests
from tests import test_ui_pages as uitests
from tests.fake_plex_library import FakePlexLibrary
from tests.test_plex_server import PROBE, FakePlays, Sidecar, free_port, write_identity

WEB = os.path.join(os.path.dirname(__file__), "..", "app", "web")
BASE = "/video/:/transcode/universal"


class CrossSiteTest(apitests.ApiTestCase):
    SAVE = {"server": {"base_url": "http://10.0.0.2:7780"}}

    def own(self):
        return "http://127.0.0.1:%d" % self.port

    def test_another_site_cannot_change_anything(self):
        before = self.store.get()["server"]["base_url"]
        for headers in ({"Origin": "http://evil.example"}, {"Origin": "null"},
                        {"Origin": "http://127.0.0.1:1"},   # the same host, another port: another origin
                        {"Origin": self.own(), "Sec-Fetch-Site": "cross-site"},
                        {"Sec-Fetch-Site": "same-site"}):
            for method, path, body in (("PUT", "/api/config", self.SAVE), ("POST", "/api/providers/p1/refresh", None),
                                       ("DELETE", "/api/providers/p1", None)):
                self.assertEqual(self.request(method, path, body, headers=headers)[0], 403, (headers, path))
        self.assertEqual(self.store.get()["server"]["base_url"], before)

    def test_coax_own_page_and_other_clients_can(self):
        for headers in ({"Origin": self.own()}, {"Origin": self.own().upper().replace("HTTP", "http")},
                        {"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}, {}):
            self.assertEqual(self.request("PUT", "/api/config", self.SAVE, headers=headers)[0], 200, headers)
        # Behind a proxy that changes the Host: the browser's own word, or the Base URL.
        self.assertEqual(self.request("PUT", "/api/config", self.SAVE, headers={
            "Origin": "https://coax.example", "Sec-Fetch-Site": "same-origin"})[0], 200)
        self.assertEqual(self.request("PUT", "/api/config", self.SAVE, headers={"Origin": "http://10.0.0.2:7780"})[0], 200)

    def test_a_body_must_be_json(self):
        for kind in ("application/x-www-form-urlencoded", "text/plain", "multipart/form-data; boundary=x"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("PUT", "/api/config", body=json.dumps(self.SAVE), headers={"Content-Type": kind})
            self.assertEqual(conn.getresponse().status, 415, kind)
            conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("PUT", "/api/config", body=json.dumps(self.SAVE),
                     headers={"Content-Type": "application/json; charset=utf-8"})
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()
        # The page sends no body and no type for an action with nothing to say: still fine.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/api/status/stop")
        self.assertEqual(conn.getresponse().status, 400)   # reached the route: type is missing
        conn.close()

    def test_stop_says_when_nothing_was_playing(self):
        class Plays:
            count = 0

            def stop_title(self, *args):
                return self.count
        self.app.vod_plays = Plays()
        stop = {"type": "vod", "client_ip": "10.0.0.5", "provider_id": "p1", "kind": "movie", "item_id": "42"}
        status, answer, _ = self.request("POST", "/api/status/stop", stop)
        self.assertEqual((status, answer["ok"]), (200, False))
        self.assertIn("Nothing", answer["text"])
        self.app.vod_plays.count = 1
        self.assertTrue(self.request("POST", "/api/status/stop", stop)[1]["ok"])


class PlexPortCheckTest(unittest.TestCase):
    def cfg(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        cfg = configmod.ConfigStore(os.path.join(root, "config.json")).load()
        cfg["plex"]["port"] = cfg["server"]["port"]
        return cfg

    def test_the_port_only_clashes_when_plex_exists(self):
        cfg = self.cfg()
        with mock.patch.dict(os.environ, {"PLEX": "0"}):
            configmod.validate(cfg)
        with mock.patch.dict(os.environ, {"PLEX": "1"}), self.assertRaises(configmod.ConfigError):
            configmod.validate(cfg)


class PublicAddressTest(unittest.TestCase):
    def test_only_public_addresses_count(self):
        for text in ("100.64.1.1", "100.100.100.100", "198.18.0.1", "192.0.0.1", "127.0.0.1", "10.0.0.1", "169.254.1.1",
                     "224.0.0.1", "240.0.0.1", "0.0.0.0", "::1", "::", "fe80::1%eth0", "fc00::1", "ff02::1",
                     "::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::", "2001:0:4136:e378::1"):
            self.assertFalse(netguard._public_ip(text), text)
        for text in ("8.8.8.8", "2606:4700:4700::1111"):
            self.assertTrue(netguard._public_ip(text), text)

    def test_one_private_answer_refuses_the_name(self):
        with mock.patch.object(socket, "getaddrinfo", return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.1.1", 0))]):
            self.assertEqual(netguard._public_addresses("art.example"), [])
            self.assertTrue(plexserver._local_host("http://art.example/x.jpg"))


class Internal(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits += 1
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", "6")
        self.end_headers()
        self.wfile.write(b"SECRET")

    def log_message(self, *args):
        pass


class ArtworkFetchTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.service = plexserver.PlexService(lambda: {}, self.root)
        self.real = socket.getaddrinfo

    def resolver(self, *answers):
        """art.example answers these addresses in turn (the last one stays); real lookups go on for the rest."""
        left = list(answers)

        def lookup(host, port, *args, **kwargs):
            if host != "art.example":
                return self.real(host, port, *args, **kwargs)
            address = left.pop(0) if len(left) > 1 else left[0]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))]
        return lookup

    def test_a_name_that_rebinds_after_the_check_never_reaches_this_network(self):
        internal = HTTPServer(("127.0.0.1", 0), Internal)
        internal.hits = 0
        thread = threading.Thread(target=internal.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(internal.server_close)
        self.addCleanup(internal.shutdown)
        url = "http://art.example:%d/x.png" % internal.server_address[1]
        with mock.patch.object(socket, "getaddrinfo", self.resolver("8.8.8.8", "127.0.0.1")):
            with self.assertRaises(plexserver.Refused):
                self.service.fetch_image(url)
        self.assertEqual(internal.hits, 0)

    def test_it_connects_to_the_address_it_checked(self):
        asked = []

        def connect(address, *args, **kwargs):
            asked.append(address)
            raise OSError("no route")
        with mock.patch.object(socket, "getaddrinfo", self.resolver("8.8.8.8", "8.8.4.4")), \
                mock.patch.object(urllib3.util.connection, "create_connection", connect):
            with self.assertRaises(plexserver.Refused):
                self.service.fetch_image("http://art.example/x.png")
        self.assertEqual(len(asked), 1)
        self.assertIn(asked[0][0], ("8.8.8.8", "8.8.4.4"))   # a literal address, never the name again

    def test_the_certificate_is_still_checked_against_the_name(self):
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "art.example")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName("art.example")]), critical=False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        pem = os.path.join(self.root, "art.pem")
        with open(pem, "wb") as handle:
            handle.write(cert.public_bytes(serialization.Encoding.PEM))
            handle.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
        server = HTTPServer(("127.0.0.1", 0), Internal)
        server.hits = 0
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(pem)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.service.artwork_http.verify = pem
        port = server.server_address[1]
        with mock.patch.object(netguard, "_public_addresses", lambda host: ["127.0.0.1"]):
            body, _ = self.service.fetch_image("https://art.example:%d/x.png" % port)   # the name, at the pinned address
            self.assertEqual(body, b"SECRET")
            with self.assertRaises(plexserver.Refused):
                self.service.fetch_image("https://other.example:%d/x.png" % port)
        self.assertEqual(server.hits, 1)

    def test_fetches_are_bounded_and_a_busy_one_gets_503(self):
        for _ in range(plexserver.IMAGE_FETCHES):
            self.assertTrue(self.service._fetching.acquire(blocking=False))
        self.addCleanup(lambda: [self.service._fetching.release() for _ in range(plexserver.IMAGE_FETCHES)])
        with mock.patch.object(plexserver, "IMAGE_WAIT", 0.05), self.assertRaises(plexserver.Refused) as caught:
            self.service.fetch_image("https://image.tmdb.org/x.jpg")
        self.assertEqual(caught.exception.status, 503)


class DetailGateTest(unittest.TestCase):
    def test_one_app_gets_four_turns_and_another_still_gets_one(self):
        gate = plexserver.DetailGate()
        gate.WAIT = 0.05
        turns = [gate.enter("greedy") for _ in range(4)]
        self.assertTrue(all(turns))
        self.assertIsNone(gate.enter("greedy"))
        self.assertTrue(gate.enter("other"))
        gate.leave(turns[0])
        self.assertTrue(gate.enter("greedy"))


class FacadeAuditTest(unittest.TestCase):
    """Over real HTTPS against the fake sidecar, with a fake ffmpeg for conversions."""

    @classmethod
    def setUpClass(cls):
        cls.sidecar = Sidecar()
        cls.root = tempfile.mkdtemp()
        write_identity(os.path.join(cls.root, "identity"))
        cls.port = free_port()
        cls.cfg = {"server": {"port": 7780},
                   "plex": {"enabled": True, "port": cls.port, "identity_dir": os.path.join(cls.root, "identity"),
                            "identity_url": cls.sidecar.url, "convert_heavy": True}}
        cls.fake = os.path.join(cls.root, "ffmpeg")
        with open(cls.fake, "w") as handle:
            handle.write(txtests.FAKE_FFMPEG)
        os.chmod(cls.fake, os.stat(cls.fake).st_mode | stat.S_IEXEC)
        os.environ["FAKE_FFMPEG_LOG"] = os.path.join(cls.root, "ffmpeg.log")
        cls.service = plexserver.PlexService(lambda: cls.cfg, os.path.join(cls.root, "data"), plays=FakePlays(),
                                             prober=lambda url, timeout: PROBE, host="127.0.0.1")
        cls.service.transcoder = transcode.Transcoder(os.path.join(cls.root, "tx"), ffmpeg=cls.fake, hw="vaapi")
        cls.service.library = FakePlexLibrary(lambda: cls.cfg, lambda: "", facts=cls.service.facts.get,
                                              view_state=cls.service.views)
        cls.service.reconcile()
        cls.ctx = ssl.create_default_context()
        cls.ctx.check_hostname = False
        cls.ctx.verify_mode = ssl.CERT_NONE

    @classmethod
    def tearDownClass(cls):
        cls.service.stop()
        cls.sidecar.shutdown()
        cls.sidecar.server_close()
        os.environ.pop("FAKE_FFMPEG_LOG", None)
        shutil.rmtree(cls.root, True)

    def request(self, path, token="good", client=None, accept="application/json"):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ctx, timeout=40)
        headers = {"Accept": accept}
        if token:
            headers["X-Plex-Token"] = token
        if client:
            headers["X-Plex-Client-Identifier"] = client
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp, body

    # -- passthrough
    def test_the_passthrough_fails_closed_while_the_sidecar_lets_anyone_in(self):
        self.addCleanup(setattr, self.sidecar, "open", False)
        self.addCleanup(setattr, self.sidecar, "stuck", False)
        self.sidecar.open, self.sidecar.stuck = True, True
        self.service.auth._canary_at = None
        self.sidecar.hits.clear()
        self.assertEqual(self.request("/some/sidecar/route", token=None)[0].status, 503)
        self.assertNotIn("/some/sidecar/route", [hit[0] for hit in self.sidecar.hits])
        self.sidecar.open, self.sidecar.stuck = False, False
        self.service.auth._canary_at = None
        self.assertEqual(self.request("/some/sidecar/route", token=None)[0].status, 200)

    def test_the_passthrough_closes_an_open_sidecar_first(self):
        self.addCleanup(setattr, self.sidecar, "open", False)
        self.sidecar.open = True
        self.service.auth._canary_at = None
        self.sidecar.prefs_put = 0
        self.assertEqual(self.request("/another/sidecar/route", token=None)[0].status, 200)
        self.assertEqual(self.sidecar.prefs_put, 1)
        self.assertFalse(self.sidecar.open)

    # -- detail turns
    def test_a_detail_turn_ends_before_the_answer_is_sent(self):
        held = []
        real = self.service.render_xml

        def render(doc):
            held.append(self.service.detail_gate._single)
            return real(doc)
        self.service.render_xml = render
        self.addCleanup(delattr, self.service, "render_xml")
        resp, _ = self.request("/library/metadata/101", accept="application/xml")
        self.assertEqual(resp.status, 200)
        self.assertEqual(held, [0])

    def test_artwork_too_busy_is_not_answered_with_a_cached_blank(self):
        self.service.library.images[("101", "thumb")] = "https://image.tmdb.org/t/p/x.jpg"
        self.addCleanup(self.service.library.images.pop, ("101", "thumb"))
        real = self.service.small_image

        def busy(*args):
            raise plexserver.Refused(503, "artwork busy")
        self.service.small_image = busy
        self.addCleanup(setattr, self.service, "small_image", real)
        self.assertEqual(self.request("/library/metadata/101/thumb/1")[0].status, 503)

    # -- conversions
    def start(self, sid, token="good", client="app-a"):
        resp, _ = self.request("%s/start.m3u8?path=%s&session=%s" % (BASE, txtests.PATH, sid), token, client)
        self.assertEqual(resp.status, 200)
        self.addCleanup(self.service.transcoder.stop, sid)
        return self.service.transcoder.get(sid)

    def test_another_user_cannot_read_stop_or_take_a_conversion(self):
        session = self.start("own1")
        index = "%s/session/own1/base/index.m3u8" % BASE
        other = dict(token="servertoken", client="app-b")   # a valid token at the same address, in another app
        self.assertEqual(self.request(index, **other)[0].status, 404)
        self.assertEqual(self.request(index, token="servertoken")[0].status, 404)   # leaving out the identifier does not help
        self.assertEqual(self.request("%s/stop?session=own1" % BASE, **other)[0].status, 200)
        self.assertIs(self.service.transcoder.get("own1"), session)
        session.last -= 5
        before = session.last
        self.request("%s/ping?session=own1" % BASE, **other)
        self.assertEqual(session.last, before)
        resp, _ = self.request("%s/start.m3u8?path=%s&session=own1&offset=600" % (BASE, txtests.PATH), **other)
        self.assertEqual(resp.status, 404)
        self.assertIs(self.service.transcoder.get("own1"), session)

    def test_whoever_started_it_keeps_it(self):
        self.start("own2")
        index = "%s/session/own2/base/index.m3u8" % BASE
        self.assertEqual(self.request(index, client="app-a")[0].status, 200)   # the same token and app
        self.assertEqual(self.request(index, client="app-other")[0].status, 200)   # the same token
        self.assertEqual(self.request(index, token="servertoken", client="app-a")[0].status, 200)   # a new token, the same app
        self.assertEqual(self.request(index, token=None)[0].status, 200)   # no token: the same address
        self.assertEqual(self.request("%s/stop?session=own2" % BASE)[0].status, 200)
        self.assertIsNone(self.service.transcoder.get("own2"))

    def test_a_revoked_token_cannot_spoof_the_owners_app(self):
        # Same address, same client identifier, but a token the sidecar refuses: denied at authorize (401),
        # before the conversion-owner check (RevEngine review: the identifier alone used to be enough
        # behind one NAT when no owner was recorded either).
        self.start("own4")
        index = "%s/session/own4/base/index.m3u8" % BASE
        self.assertEqual(self.request(index, token="revoked", client="app-a")[0].status, 401)
        self.assertEqual(self.request(index, token="servertoken", client="app-a")[0].status, 200)   # still-valid new token: kept

    def test_another_user_cannot_revive_a_conversion(self):
        self.start("own3")
        tx = self.service.transcoder
        tx.get("own3").last -= 10 * tx.idle
        tx.sweep()
        self.assertIsNone(tx.get("own3"))
        segment = "%s/session/own3/base/00000.ts" % BASE
        self.assertEqual(self.request(segment, token="servertoken", client="app-b")[0].status, 404)
        self.assertIsNone(tx.get("own3"))
        time.sleep(0.1)
        self.assertEqual(self.request("%s/session/own3/base/index.m3u8" % BASE)[0].status, 200)
        self.assertIsNotNone(tx.get("own3"))

    def test_owners_stay_bounded(self):
        with mock.patch.object(plexserver, "CONVERSION_OWNERS", 2):
            for sid in ("a", "b", "c"):
                self.service.own_conversion(sid, "token")
        self.assertIsNone(self.service.conversion_owner("a"))
        self.assertIsNotNone(self.service.conversion_owner("c"))


def web(name):
    with open(os.path.join(WEB, name), encoding="utf-8") as handle:
        return handle.read()


@unittest.skipUnless(uitests.NODE, "node is not installed")
class PageTest(unittest.TestCase):
    def test_the_hidden_attribute_beats_a_class_that_sets_display(self):
        self.assertRegex(web("app.css"), r"(?m)^\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}")

    def test_sync_now_stays_without_the_imports_folder(self):
        fn = re.search(r"^function statusHtml\(p\) \{.*?^}\n", uitests.source("ondemand.js"), re.S | re.M).group(0)
        stubs = ("const multi = () => false; const esc = (s) => String(s); const icon = () => '';"
                 "const fmtInt = String; const fmtAgo = String;")
        got = uitests.run(stubs + fn + """console.log(JSON.stringify([
          statusHtml({ id: "p1", enabled: true, has_catalog: true, library: { imports_ok: false, imports_message: "Mount it" } }),
          statusHtml({ id: "p1", enabled: true, has_catalog: true, library: { imports_ok: true } }),
        ]))""")
        for html in got:
            self.assertIn("Sync now", html)
        self.assertIn("Mount it", got[0])

    def test_providers_mention_plex_only_when_it_exists(self):
        source = uitests.source("providers.js")
        helpers = re.search(r"^const plexPlace = .*?^}\n", source, re.S | re.M).group(0)
        rest = source.replace(helpers, "")
        self.assertNotIn("Plex", re.sub(r"plexPlace|plexAvailable|//.*", "", rest))
        got = uitests.run("let plexAvailable = false;" + helpers + """
          const off = vodIntro(); plexAvailable = true; console.log(JSON.stringify([off, vodIntro()]));""")
        self.assertNotIn("Plex", got[0])
        self.assertIn("never transcodes", got[0])
        self.assertIn("Plex, Jellyfin or Emby", got[1])
        self.assertIn("coax converts one only for a Plex app", got[1])
        self.assertNotIn("never", got[1])

    STOP = """
const toasts = [], errors = [];
const make = () => ({ disabled: false, dataset: { stop: "vod", ip: "10.0.0.5", p: "p1", k: "movie", i: "42", n: "Film" } });
let shown = [make()], polls = 0;
const root = {};
const $$ = () => shown;
const toast = (title) => toasts.push(title);
const toastError = (title) => errors.push(title);
const poll = () => { polls += 1; };
const old = shown[0];
const confirmDialog = async () => { shown = [make()]; return true; };   // a poll replaced the card under the dialog
"""

    def stop(self, answer):
        source = uitests.source("status.js")
        fns = re.search(r"^function sameStop\(b\) \{.*?^}\n", source, re.S | re.M).group(0) + \
            re.search(r"^async function onStop\(b\) \{.*?^}\n", source, re.S | re.M).group(0)
        return uitests.run(self.STOP + "const api = { stopStream: %s };" % answer + fns + """
onStop(old).then(() => console.log(JSON.stringify(
  { now: shown[0].disabled, old: old.disabled, toasts, errors, polls })));""")

    def test_stop_acts_on_the_button_shown_after_a_poll(self):
        got = self.stop("async () => ({ ok: true })")
        self.assertTrue(got["now"])
        self.assertEqual(got["toasts"], ["Stream stopped"])

    def test_a_failed_stop_enables_the_button_shown_now(self):
        got = self.stop("async () => { shown[0].disabled = true; throw new Error('no'); }")
        self.assertFalse(got["now"])
        self.assertEqual(got["errors"], ["Could not stop the stream"])

    def test_stop_says_when_nothing_was_playing(self):
        got = self.stop("async () => ({ ok: false, text: 'Nothing was playing.' })")
        self.assertEqual(got["toasts"], ["Nothing to stop"])


if __name__ == "__main__":
    unittest.main()
