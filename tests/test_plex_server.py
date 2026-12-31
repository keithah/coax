"""The Plex facade: TLS from the sidecar's PKCS#12, token checks against a fake sidecar, the routes in XML and
JSON over real HTTPS, the Direct Play decision, part streaming through the VOD proxy and the watched state."""

import datetime
import hashlib
import http.client
import json
import os
import shutil
import socket
import ssl
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from app.plexserver import auth as authmod
from app.plexserver import playback
from app import netguard
from app.plexserver import server as plexserver
from app.plexserver import tls as tlsmod
from tests.fake_plex_library import FakePlexLibrary

MACHINE = "4f1c0ffee0ddba11"
DATA = bytes(range(256)) * 64
PROBE = {"format": {"format_name": "matroska,webm", "duration": "5400.5", "bit_rate": "8000000", "size": "5400000000"},
         "streams": [
             {"index": 0, "codec_type": "video", "codec_name": "hevc", "profile": "Main 10", "width": 3840,
              "height": 2160, "avg_frame_rate": "24000/1001", "pix_fmt": "yuv420p10le", "disposition": {"default": 1}},
             {"index": 1, "codec_type": "audio", "codec_name": "dts", "channels": 6, "sample_rate": "48000",
              "channel_layout": "5.1(side)", "tags": {"language": "eng"}, "disposition": {"default": 0}},
             {"index": 2, "codec_type": "audio", "codec_name": "eac3", "channels": 6, "sample_rate": "48000",
              "tags": {"language": "eng", "title": "Atmos"}, "disposition": {"default": 1}},
             {"index": 3, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "spa"},
              "disposition": {"forced": 1}},
             {"index": 4, "codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}}]}


def make_p12(password, name="*.abc.plex.direct", days=30):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=days)).sign(key, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(b"plex", key, cert, None,
                                                 serialization.BestAvailableEncryption(password.encode()))


def write_identity(root, machine=MACHINE, token="servertoken", p12=True, days=30):
    pms = os.path.join(root, tlsmod.PMS_SUBDIR)
    os.makedirs(os.path.join(pms, "Cache"), exist_ok=True)
    with open(os.path.join(pms, "Preferences.xml"), "w") as handle:
        handle.write('<?xml version="1.0" encoding="utf-8"?>\n<Preferences ProcessedMachineIdentifier="%s" '
                     'FriendlyName="Coax" PlexOnlineToken="%s"/>\n' % (machine, token))
    if p12:
        with open(os.path.join(pms, tlsmod.CERT_NAME), "wb") as handle:
            handle.write(make_p12(tlsmod.derive_password(machine), days=days))
    return pms


class SidecarHandler(BaseHTTPRequestHandler):
    """The identity sidecar: /library/sections by token, /identity, and an echo for passed-through routes."""

    def log_message(self, *args):
        pass

    def _reply(self, status, body, ctype="text/xml"):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _record(self, path):
        token = self.headers.get("X-Plex-Token") or ""
        if not token.startswith("coax-canary-"):
            self.server.hits.append((path, hashlib.sha256(token.encode()).hexdigest()[:8]))
            self.server.requests.append((self.command, path))
        return token

    def _echo(self):
        path = urllib.parse.urlsplit(self.path).path
        token = self._record(path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 0:
            self.rfile.read(length)
        return self._reply(200, json.dumps({"path": path, "token": bool(token)}), "application/json")

    def _providers(self):
        self.server.provider_accepts.append(self.headers.get("Accept") or "")
        mode = getattr(self.server, "providers_mode", "ok")
        if mode == "drop":
            self.connection.close()
            return
        if mode == "401":
            return self._reply(401, "<html>Unauthorized</html>", "text/html")
        if mode == "500":
            return self._reply(500, "no")
        if mode == "garbage":
            return self._reply(200, "not a provider list {{{", "text/plain")
        if "application/json" in (self.headers.get("Accept") or "").lower():
            body = {"MediaContainer": {"size": 4, "friendlyName": "Coax", "MediaProvider": [
                {"identifier": "com.plexapp.plugins.library", "title": "Sidecar Library Copy",
                 "types": "video", "Feature": [{"key": "/sidecar-library-copy", "type": "content"}]},
                {"identifier": "tv.plex.providers.epg.xmltv:2", "title": "Live TV", "types": "video",
                 "protocols": "stream", "customUnknown": "keep-me", "Feature": [
                     {"key": "/tv.plex.providers.epg.xmltv:2/grid", "type": "grid", "Directory": [
                         {"key": "/tv.plex.providers.epg.xmltv:2/grid", "title": "Guide", "customDir": "dir-1"}]},
                     {"key": "/tv.plex.providers.epg.xmltv:2/sections", "type": "content", "Directory": [
                         {"key": "/livetv/sections", "title": "Live", "liveOnly": "yes"}]},
                     {"key": "/tv.plex.providers.epg.xmltv:2/watchnow", "type": "watchnow", "flavor": "guide"}]},
                {"identifier": "tv.plex.grabbers.hdhomerun", "title": "HDHomeRun", "types": "video",
                 "Feature": [{"key": "/media/grabbers/devices", "type": "devices"}]},
                {"identifier": "com.plexapp.plugins.library", "title": "Duplicate Library",
                 "types": "video", "Feature": [{"key": "/duplicate", "type": "content"}]}]}}
            return self._reply(200, json.dumps(body), "application/json")
        xml = ('<MediaContainer size="4">'
               '<MediaProvider identifier="com.plexapp.plugins.library" title="Sidecar Library Copy" types="video">'
               '<Feature key="/sidecar-library-copy" type="content"/></MediaProvider>'
               '<MediaProvider identifier="tv.plex.providers.epg.xmltv:2" title="Live TV" types="video" '
               'protocols="stream" customUnknown="keep-me">'
               '<Feature key="/tv.plex.providers.epg.xmltv:2/grid" type="grid">'
               '<Directory key="/tv.plex.providers.epg.xmltv:2/grid" title="Guide" customDir="dir-1"/></Feature>'
               '<Feature key="/tv.plex.providers.epg.xmltv:2/sections" type="content">'
               '<Directory key="/livetv/sections" title="Live" liveOnly="yes"/></Feature>'
               '<Feature key="/tv.plex.providers.epg.xmltv:2/watchnow" type="watchnow" flavor="guide"/>'
               '</MediaProvider>'
               '<MediaProvider identifier="tv.plex.grabbers.hdhomerun" title="HDHomeRun" types="video">'
               '<Feature key="/media/grabbers/devices" type="devices"/></MediaProvider>'
               '<MediaProvider identifier="com.plexapp.plugins.library" title="Duplicate Library" types="video">'
               '<Feature key="/duplicate" type="content"/></MediaProvider></MediaContainer>')
        return self._reply(200, xml)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        token = self._record(path)
        if path == "/library/sections":
            if token in ("good", "servertoken") or self.server.open:   # open: Plex's allowed networks
                dirs = '<Directory key="1" title="Coax Movies"/><Directory key="2" title="Coax TV Shows"/>'
            elif token == "movies":
                dirs = '<Directory key="1" title="Coax Movies"/>'
            elif token == "boom":
                return self._reply(500, "no")
            else:
                return self._reply(401, "<html>Unauthorized</html>", "text/html")
            return self._reply(200, '<MediaContainer size="1">%s</MediaContainer>' % dirs)
        if path == "/identity":
            return self._reply(200, '<MediaContainer claimed="1" machineIdentifier="%s" version="1.42.1.1"/>' % MACHINE)
        if path == "/media/providers":
            return self._providers()
        if path == "/redirect-sidecar":
            return self._redirect("http://127.0.0.1:%d/livetv/redirected?x=1&y=2"
                                  % self.server.server_address[1])
        if path == "/redirect-relative":
            return self._redirect("/web/index.html?x=1")
        if path == "/redirect-foreign":
            return self._redirect("https://example.com/elsewhere?x=1")
        if path == "/poster.jpg":
            return self._reply(200, b"\xff\xd8poster", "image/jpeg")
        if path == "/activity-echo":
            self._record(path)
            body = json.dumps({"path": path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Plex-Activity", "act-123")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return self._reply(200, json.dumps({"path": path, "token": bool(token)}), "application/json")

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/playQueues" and "device://" in urllib.parse.unquote(self.path):
            self._record(path)
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > 0:
                self.rfile.read(length)
            return self._reply(200, json.dumps({"MediaContainer": {"PlayQueue": {
                "id": "77", "playQueueID": "77", "playQueueTotalCount": 1}}}), "application/json")
        return self._echo()

    def do_DELETE(self):
        return self._echo()

    def do_PUT(self):
        parsed = urllib.parse.urlsplit(self.path)
        self._record(parsed.path)
        if parsed.path == "/:/prefs" and "allowedNetworks" in urllib.parse.parse_qs(parsed.query, True):
            self.server.prefs_put += 1
            if not self.server.stuck:
                self.server.open = False
        return self._reply(200, "")


class Sidecar(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), SidecarHandler)
        self.hits = []
        self.requests = []
        self.provider_accepts = []
        self.providers_mode = "ok"
        self.open = False      # lets any token in, as Plex does on an allowed network
        self.stuck = False     # clearing the allowed networks does not take
        self.prefs_put = 0
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server_address[1]


PROBE_VIDEO = "hevc"


class FakePlays:
    """vodproxy.Plays as far as the facade sees it: serve() answers the range from DATA."""

    def __init__(self):
        self.served = []
        self.titles = []
        self.released = []

    def serve(self, handler, provider_id, kind, item_id, ext, title=None):
        self.served.append((provider_id, kind, item_id, ext, handler.headers.get("Range")))
        self.titles.append(title)
        handler.close_connection = True
        start, _, end = (handler.headers.get("Range") or "bytes=0-").replace("bytes=", "").partition("-")
        start, end = int(start or 0), int(end) if end else len(DATA) - 1
        body = DATA[start:end + 1]
        handler.send_response(206 if handler.headers.get("Range") else 200)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, len(DATA)))
        handler.end_headers()
        handler.wfile.write(body)

    def app_paused(self, client_ip, files, paused=True):
        pass

    def stop_idle(self, client_ip, provider_id=None, files=None):
        self.released.append((client_ip, provider_id))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class TLSTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_password_is_sha512_of_plex_and_the_processed_machine_id(self):
        expected = hashlib.sha512(("plex" + MACHINE).encode()).hexdigest()
        self.assertEqual(tlsmod.derive_password(MACHINE), expected)
        self.assertEqual(len(expected), 128)
        context, expires = tlsmod.load_context(make_p12(expected), expected)
        self.assertIsInstance(context, ssl.SSLContext)
        with self.assertRaises(ValueError):
            tlsmod.load_context(make_p12(expected), tlsmod.derive_password("other"))

    def test_store_reads_identity_and_reloads_a_renewed_certificate(self):
        pms = write_identity(self.root, days=30)
        store = tlsmod.CertStore(lambda: self.root)
        self.assertIsNotNone(store.context())
        self.assertEqual(store.identity.machine_id, MACHINE)
        self.assertTrue(store.identity.claimed)
        self.assertNotIn("servertoken", repr(store.identity))
        first = store.expires
        path = os.path.join(pms, tlsmod.CERT_NAME)
        with open(path, "wb") as handle:
            handle.write(make_p12(tlsmod.derive_password(MACHINE), days=90))
        os.utime(path, ns=(os.stat(path).st_atime_ns, os.stat(path).st_mtime_ns + 10 ** 9))
        self.assertIsNotNone(store.context(force=True))
        self.assertGreater(store.expires, first)
        # A half-written renewal keeps the last good certificate.
        with open(path, "wb") as handle:
            handle.write(b"\x30\x82garbage")
        self.assertIsNotNone(store.context(force=True))
        self.assertTrue(store.error)

    def test_a_certificate_that_expires_while_loaded_is_reported(self):
        write_identity(self.root, days=30)
        clock = [datetime.datetime.now(datetime.timezone.utc)]
        store = tlsmod.CertStore(lambda: self.root, now=lambda: clock[0])
        self.assertIsNotNone(store.context())
        self.assertTrue(store.status()["cert_ok"])
        clock[0] += datetime.timedelta(days=31)   # the sidecar was stopped: no renewal
        store.context(force=True)
        self.assertFalse(store.status()["cert_ok"])
        self.assertIn("expired", store.status()["cert_error"])

    def test_a_slow_reload_does_not_hold_up_new_connections(self):
        pms = write_identity(self.root)
        store = tlsmod.CertStore(lambda: self.root)
        old = store.context()
        self.assertIsNotNone(old)
        path = os.path.join(pms, tlsmod.CERT_NAME)
        os.utime(path, ns=(os.stat(path).st_atime_ns, os.stat(path).st_mtime_ns + 10 ** 9))
        started, release = threading.Event(), threading.Event()
        real = tlsmod.load_context

        def slow(*args, **kwargs):   # a chain fetch from an unreachable host
            started.set()
            release.wait(10)
            return real(*args, **kwargs)

        tlsmod.load_context = slow
        self.addCleanup(setattr, tlsmod, "load_context", real)
        reloader = threading.Thread(target=store.context, kwargs={"force": True})
        reloader.start()
        self.assertTrue(started.wait(5))
        store._checked = None   # due for a look again, as a new connection 15 s later would be
        began = time.monotonic()
        self.assertIs(store.context(), old)
        self.assertLess(time.monotonic() - began, 1.0)
        release.set()
        reloader.join(10)
        self.assertIsNot(store.context(force=True), old)

    def test_no_certificate_yet_says_to_claim(self):
        write_identity(self.root, p12=False, token="")
        store = tlsmod.CertStore(lambda: self.root)
        self.assertIsNone(store.context())
        self.assertIn("claim", store.error)
        self.assertFalse(store.identity.claimed)


class AuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sidecar = Sidecar()

    @classmethod
    def tearDownClass(cls):
        cls.sidecar.shutdown()
        cls.sidecar.server_close()

    def setUp(self):
        self.now = [1000.0]
        self.auth = authmod.Authorizer(lambda: self.sidecar.url, clock=lambda: self.now[0])
        self.sidecar.hits.clear()

    def test_grants_follow_the_visible_sections(self):
        self.assertEqual(self.auth.authorize("good"), authmod.Grant(True, True, True))
        self.assertEqual(self.auth.authorize("movies"), authmod.Grant(True, True, False))
        self.assertEqual(self.auth.authorize("stranger"), authmod.DENIED)
        self.assertEqual(self.auth.authorize(""), authmod.DENIED)

    def test_grant_is_by_title_never_by_positional_section_id(self):
        # A personal library at section 1 (created before Connect made the control libraries at 3/4) must
        # not grant every Coax movie to someone shared only that library. (RevEngine review)
        class D(dict):
            pass
        personal = [D(key="1", title="My Movies"), D(key="2", title="My Shows")]
        self.assertEqual(authmod.grant_of(personal), authmod.Grant(True, False, False))
        control = [D(key="7", title="Coax Movies"), D(key="9", title="Coax TV Shows")]
        self.assertEqual(authmod.grant_of(control), authmod.Grant(True, True, True))

    def test_cache_two_minutes_valid_thirty_seconds_invalid(self):
        for _ in range(5):
            self.auth.authorize("good")
            self.auth.authorize("stranger")
        self.assertEqual(len(self.sidecar.hits), 2)
        self.now[0] += 31
        self.auth.authorize("good")
        self.auth.authorize("stranger")
        self.assertEqual(len(self.sidecar.hits), 3)   # only the refused token was asked again
        self.now[0] += 90
        self.auth.authorize("good")
        self.assertEqual(len(self.sidecar.hits), 4)

    def test_sidecar_failure_is_unavailable_and_not_cached(self):
        with self.assertRaises(authmod.Unavailable):
            self.auth.authorize("boom")
        with self.assertRaises(authmod.Unavailable):
            self.auth.authorize("boom")
        self.assertEqual(len(self.sidecar.hits), 2)
        down = authmod.Authorizer(lambda: "http://127.0.0.1:%d" % free_port())
        with self.assertRaises(authmod.Unavailable):
            down.authorize("good")
        with self.assertRaises(authmod.Unavailable):
            authmod.Authorizer(lambda: "").authorize("good")

    def test_a_sidecar_back_after_a_moment_is_asked_again_within_seconds(self):
        real = self.auth._ask

        def down(_token):
            raise authmod.Unavailable("the Plex sidecar did not answer")
        self.auth._ask = down
        with self.assertRaises(authmod.SidecarDown):
            self.auth.authorize("good")
        self.auth._ask = real                       # the sidecar is back a second later
        self.now[0] += 1
        with self.assertRaises(authmod.SidecarDown):   # failing fast: not asked, nobody queues behind a timeout
            self.auth.authorize("good")
        self.assertEqual(len(self.sidecar.hits), 0)
        self.now[0] += authmod.CANARY_RETRY         # and not for the rest of the minute
        self.assertEqual(self.auth.authorize("good"), authmod.Grant(True, True, True))

    def test_a_sidecar_letting_any_token_in_is_closed_or_refused(self):
        self.sidecar.open = True
        try:
            self.assertEqual(self.auth.authorize("stranger"), authmod.DENIED)   # cleared, then asked properly
            self.assertEqual(self.sidecar.prefs_put, 1)
            self.sidecar.open, self.sidecar.stuck = True, True
            other = authmod.Authorizer(lambda: self.sidecar.url, clock=lambda: self.now[0])
            with self.assertRaises(authmod.Unavailable):   # still open: nobody gets in
                other.authorize("stranger")
            with self.assertRaises(authmod.Unavailable):
                other.authorize("good")
        finally:
            self.sidecar.open = self.sidecar.stuck = False
            self.sidecar.prefs_put = 0

    def test_concurrent_checks_of_one_token_ask_once(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.auth.authorize("good"))) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 8)
        self.assertLessEqual(len(self.sidecar.hits), 2)


class FactsTest(unittest.TestCase):
    def test_probe_becomes_plex_facts(self):
        facts = playback.facts_from_probe(PROBE, {"provider_id": "p1", "kind": "m", "item_id": "42", "ext": "mkv"})
        self.assertEqual(facts["container"], "mkv")
        self.assertEqual(facts["duration"], 5400500)
        self.assertEqual(facts["bitrate"], 8000)
        self.assertEqual((facts["videoCodec"], facts["videoResolution"], facts["videoFrameRate"]), ("hevc", "4k", "24p"))
        self.assertEqual((facts["audioCodec"], facts["audioChannels"]), ("eac3", 6))   # the default track
        streams = facts["streams"]
        self.assertEqual([s["streamType"] for s in streams], [1, 2, 2, 3])   # cover art left out
        self.assertEqual(streams[1]["codec"], "dca")
        self.assertEqual(streams[3]["codec"], "srt")
        self.assertTrue(streams[3]["forced"])
        self.assertEqual([s.get("selected", False) for s in streams if s["streamType"] == 2], [False, True])
        again = playback.facts_from_probe(PROBE, {"provider_id": "p1", "kind": "m", "item_id": "42", "ext": "mkv"})
        self.assertEqual([s["id"] for s in streams], [s["id"] for s in again["streams"]])

    def test_failed_probe_rests(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        calls = []

        def prober(url, timeout):
            calls.append(url)
            raise playback.ProbeError("nope")
        facts = playback.Facts(os.path.join(root, "f.json"), prober=prober, url_for=lambda i: "u",
                               resolve=lambda pid: {"provider_id": "p", "kind": "m", "item_id": str(pid)})
        self.assertIsNone(facts.ensure(5))
        self.assertIsNone(facts.ensure(5))
        self.assertEqual(len(calls), 1)


class ViewStateTest(unittest.TestCase):
    def test_timeline_scrobble_unscrobble_persist(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        path = os.path.join(root, "cache", "plex-viewstate.json")
        now = [1000.0]   # a controllable clock: saves from progress reports are throttled to SAVE_EVERY
        views = playback.ViewState(path, clock=lambda: now[0])
        views.timeline("101", "playing", 60000, 100000)
        self.assertEqual(playback.ViewState(path).get("101")["viewOffset"], 60000)
        views.timeline("101", "playing", 61000, 100000)   # inside the throttle: in memory, not yet on disk
        self.assertEqual(playback.ViewState(path).get("101")["viewOffset"], 60000)
        now[0] += playback.SAVE_EVERY + 1
        views.timeline("101", "playing", 62000, 100000)   # past it: written
        self.assertEqual(playback.ViewState(path).get("101")["viewOffset"], 62000)
        for offset in (91000, 95000, 99000):   # past 90%: watched once, not once per report
            views.timeline("101", "playing", offset, 100000)
        state = playback.ViewState(path).get("101")
        self.assertEqual(state["viewCount"], 1)
        self.assertNotIn("viewOffset", state)
        views.scrobble("101")
        saves = []
        real_save = views._save
        views._save = lambda **kw: (saves.append(1), real_save(**kw))
        views.scrobble("303", "304")
        views.unscrobble("303", "304")
        self.assertEqual(saves, [1, 1])   # a whole show in one write each way
        self.assertEqual(views.get("101")["viewCount"], 2)
        views.unscrobble("101")
        self.assertEqual(playback.ViewState(path).get("101"), {})
        views.timeline("202", "paused", 30000, 100000)
        now[0] += playback.SAVE_EVERY + 1
        views.timeline("202", "paused", 31000, 100000)
        with open(path, "w") as handle:
            handle.write('{"303": {"viewOffset": 5000}}')
        views.reload()   # a restored backup
        self.assertEqual(views.items(), {"303": {"viewOffset": 5000}})
        views.restore(b'{"404": {"viewOffset": 7000}}')   # file and memory together
        self.assertEqual(views.items(), {"404": {"viewOffset": 7000}})
        self.assertEqual(playback.ViewState(path).items(), {"404": {"viewOffset": 7000}})
        views.timeline("202", "stopped", 30000, 100000)   # a stopped report saves at once (throttle bypassed)
        self.assertEqual(playback.ViewState(path).items()["202"]["viewOffset"], 30000)   # Continue Watching lists it


class NegotiationTest(unittest.TestCase):
    def test_accept(self):
        self.assertTrue(plexserver.wants_json("application/json"))
        self.assertTrue(plexserver.wants_json("application/xml;q=0.5, application/json"))
        self.assertFalse(plexserver.wants_json("application/json;q=0.4, text/xml"))
        self.assertFalse(plexserver.wants_json(""))
        self.assertFalse(plexserver.wants_json("*/*"))

    def test_xml_shape(self):
        doc = {"MediaContainer": {"size": 2, "allowSync": False, "Metadata": [
            {"type": "movie", "ratingKey": "1", "Media": [{"id": 3, "Part": [{"id": 4, "key": "/x"}]}]},
            {"type": "show", "ratingKey": "2", "title": "A & B"}]}}
        root = ET.fromstring(plexserver.to_xml(doc))
        self.assertEqual(root.tag, "MediaContainer")
        self.assertEqual(root.get("allowSync"), "0")
        self.assertEqual([c.tag for c in root], ["Video", "Directory"])
        self.assertEqual(root.find("Video/Media/Part").get("key"), "/x")
        self.assertEqual(root.find("Directory").get("title"), "A & B")

    def test_redirect_rewrite_keeps_ipv6_brackets(self):
        # urlsplit().hostname drops the brackets: rebuilding the authority must restore
        # them, with and without a port, or the Location is an invalid IPv6 authority.
        rewrite = plexserver._rewritten_location
        base = "http://sidecar:32400"
        self.assertEqual(rewrite("http://sidecar:32400/livetv/redirected", base, "[fd00::1234]:32499", "https"),
                         "https://[fd00::1234]:32499/livetv/redirected")
        self.assertEqual(rewrite("http://sidecar:32400/livetv/redirected", base, "[fd00::1234]", "https"),
                         "https://[fd00::1234]/livetv/redirected")
        self.assertEqual(rewrite("http://sidecar:32400/livetv/redirected", base, "192.168.1.50:32499", "https"),
                         "https://192.168.1.50:32499/livetv/redirected")
        self.assertEqual(rewrite("http://sidecar:32400/livetv/redirected", base, "plex.local:32499", "https"),
                         "https://plex.local:32499/livetv/redirected")
        # Control characters in Host (VT/FF/DEL included) are never emitted into a Location.
        dirty = "http://sidecar:32400/livetv/redirected"
        self.assertEqual(rewrite(dirty, base, "a.com\x0bX-Injected:1", "https"), dirty)
        self.assertEqual(rewrite(dirty, base, "a.com\x7f", "https"), dirty)

    def test_queue_id_rewrite_covers_the_json_id_field(self):
        # The JSON PlayQueue object's own "id" is a queue id too (clients address queues
        # by it): it translates with playQueueID, type preserved, while a Metadata id
        # that merely equals the queue id, and literal paths, are handled correctly.
        body = json.dumps({"MediaContainer": {
            "id": "77", "playQueueID": "77",
            "PlayQueue": {"id": "77", "playQueueID": 77, "playQueueTotalCount": 1},
            "Metadata": [{"id": "77", "ratingKey": "77"}],
            "path": "/playQueues/77/items/1"}}).encode()
        out = json.loads(plexserver._queue_id_rewrite(body, 77, 1001))["MediaContainer"]
        self.assertEqual(out["playQueueID"], "1001")   # container-level playQueueID too
        self.assertEqual(out["id"], "77")              # the container's own id is not the queue's
        self.assertEqual(out["PlayQueue"], {"id": "1001", "playQueueID": 1001, "playQueueTotalCount": 1})
        self.assertEqual(out["Metadata"], [{"id": "77", "ratingKey": "77"}])   # untouched
        self.assertEqual(out["path"], "/playQueues/1001/items/1")
        xml = b"<MediaContainer><PlayQueue id='77' playQueueID='77'/></MediaContainer>"
        self.assertEqual(plexserver._queue_id_rewrite(xml, 77, 1001),
                         b"<MediaContainer><PlayQueue id='1001' playQueueID='1001'/></MediaContainer>")


class FacadeTest(unittest.TestCase):
    """The whole facade over HTTPS: a claimed fake sidecar, the stub library and a fake VOD proxy."""

    @classmethod
    def setUpClass(cls):
        cls.sidecar = Sidecar()
        cls.root = tempfile.mkdtemp()
        write_identity(os.path.join(cls.root, "identity"))
        cls.port = free_port()
        cls.cfg = {"server": {"port": 7780},
                   "plex": {"enabled": True, "port": cls.port, "identity_dir": os.path.join(cls.root, "identity"),
                            "identity_url": cls.sidecar.url, "live_enabled": True}}
        cls.probes = []

        def prober(url, timeout):
            cls.probes.append(url)
            return PROBE
        cls.plays = FakePlays()
        cls.service = plexserver.PlexService(lambda: cls.cfg, os.path.join(cls.root, "data"), plays=cls.plays,
                                             prober=prober, host="127.0.0.1")
        cls.library = FakePlexLibrary(lambda: cls.cfg, lambda: "", facts=cls.service.facts.get,
                                      view_state=cls.service.views)
        cls.library.images[("101", "thumb")] = cls.sidecar.url + "/poster.jpg"
        cls.service.library = cls.library
        cls.service.reconcile()
        cls.client_ctx = ssl.create_default_context()
        cls.client_ctx.check_hostname = False
        cls.client_ctx.verify_mode = ssl.CERT_NONE

    @classmethod
    def tearDownClass(cls):
        cls.service.stop()
        cls.sidecar.shutdown()
        cls.sidecar.server_close()
        shutil.rmtree(cls.root, True)

    def request(self, path, token="good", accept=None, method="GET", headers=None):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.client_ctx, timeout=10)
        all_headers = dict(headers or {})
        if token:
            all_headers["X-Plex-Token"] = token
        if accept:
            all_headers["Accept"] = accept
        conn.request(method, path, headers=all_headers)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp, body

    def xml(self, path, token="good"):
        resp, body = self.request(path, token)
        self.assertEqual(resp.status, 200, body)
        self.assertTrue(resp.getheader("Content-Type").startswith("text/xml"))
        return ET.fromstring(body)

    def json(self, path, token="good"):
        resp, body = self.request(path, token, accept="application/json")
        self.assertEqual(resp.status, 200, body)
        return json.loads(body)["MediaContainer"]

    def test_running_and_status(self):
        status = self.service.status()
        self.assertTrue(status["running"])
        self.assertTrue(status["cert_ok"])
        self.assertTrue(status["claimed"])
        self.assertTrue(status["sections_ok"])
        self.assertEqual(status["machine_identifier"], MACHINE)
        self.assertNotIn("servertoken", json.dumps(status))

    def test_identity_without_token_and_root_with_one(self):
        root = self.xml("/identity", token=None)
        self.assertEqual(root.get("machineIdentifier"), MACHINE)
        self.assertEqual(root.get("version"), "1.42.1.1")
        self.assertEqual(self.request("/", token=None)[0].status, 401)
        self.assertEqual(self.request("/", token="stranger")[0].status, 401)
        self.assertEqual(self.json("/")["friendlyName"], "Coax")

    def test_a_request_target_that_is_not_a_plain_path_is_refused(self):
        for target in ("@127.0.0.1:9/api/config", "http://127.0.0.1:9/x"):   # ("//" is folded to "/" by http.server)
            conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.client_ctx, timeout=10)
            conn.putrequest("GET", target, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", "x")
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 400, target)
            conn.close()

    def test_artwork_addresses_read_differently_by_parsers_are_never_fetched(self):
        self.assertTrue(plexserver._plain_url("https://image.tmdb.org/t/p/x.jpg"))
        for url in ("https://evil.example\\@image.tmdb.org/x", "https://u:p@image.tmdb.org/x",
                    "https://image.tmdb.org@evil.example/x"):
            self.assertFalse(plexserver._plain_url(url), url)
            self.assertTrue(plexserver._local_host(url), url)

    def test_sections_follow_the_grant(self):
        self.assertEqual([d.get("key") for d in self.xml("/library/sections").iter("Directory")], ["1", "2"])
        self.assertEqual([d["key"] for d in self.json("/library/sections", token="movies")["Directory"]], ["1"])
        # Infuse lists the libraries at /library/sections/all, as Plex Media Server answers it
        self.assertEqual([d["key"] for d in self.json("/library/sections/all", token="movies")["Directory"]], ["1"])
        self.assertEqual(self.request("/library/sections/2/all", token="movies")[0].status, 404)
        self.assertEqual(self.request("/library/metadata/303", token="movies")[0].status, 404)
        providers = self.json("/media/providers", token="movies")
        dirs = providers["MediaProvider"][0]["Feature"][0]["Directory"]
        self.assertEqual([d.get("key") for d in dirs], [None, "/library/sections/1"])
        hubs = self.json("/hubs", token="movies")["Hub"]
        self.assertEqual([h["type"] for h in hubs], ["movie"])

    def test_lists_and_metadata(self):
        root = self.xml("/library/sections/1/all?X-Plex-Container-Start=0&X-Plex-Container-Size=50&sort=titleSort")
        self.assertEqual(root.find("Video").get("ratingKey"), "101")
        self.assertEqual(self.library.calls[-1][:5], ("all", 1, 0, 50, "titleSort"))
        self.assertEqual(self.xml("/library/sections/2/all").find("Directory").get("type"), "show")
        self.assertEqual(self.json("/library/metadata/301/children")["Metadata"][0]["ratingKey"], "302")
        self.assertEqual(self.json("/library/metadata/301/allLeaves")["Metadata"][0]["ratingKey"], "303")
        self.assertEqual(len(self.json("/library/metadata/101,303")["Metadata"]), 2)
        self.assertEqual(self.request("/library/metadata/999")[0].status, 404)
        self.assertEqual(self.json("/library/metadata/101/related")["size"], 0)
        hubs = self.xml("/hubs/search?query=cat")
        self.assertEqual(len(hubs.findall("Hub")), 2)
        self.assertEqual(self.json("/library/sections/2/search?query=cat")["Metadata"][0]["type"], "show")

    def test_decision_is_direct_play_with_facts(self):
        path = urllib.parse.quote("/library/metadata/303", safe="")
        box = self.json("/video/:/transcode/universal/decision?path=%s&X-Plex-Session-Identifier=s1" % path)
        self.assertEqual(box["generalDecisionCode"], 1000)
        self.assertEqual(box["librarySectionID"], 2)
        media = box["Metadata"][0]["Media"][0]
        part = media["Part"][0]
        self.assertTrue(media["selected"])
        self.assertEqual(part["decision"], "directplay")
        self.assertEqual(media["videoCodec"], "hevc")
        self.assertTrue(all(s["location"] == "direct" for s in part["Stream"]))
        self.assertIn("http://127.0.0.1:7780/vod/p1/e/77.mp4", self.probes)
        self.assertIn(("127.0.0.1", "p1"), self.plays.released)
        count = len(self.probes)
        root = self.xml("/video/:/transcode/universal/decision?path=%s" % path)
        self.assertEqual(root.find("Video/Media/Part").get("decision"), "directplay")
        self.assertEqual(len(self.probes), count)   # cached
        with open(os.path.join(self.root, "data", "cache", "plex-facts.json")) as handle:
            self.assertIn("p1:e:77", json.load(handle))

    def test_part_streams_through_the_vod_proxy(self):
        resp, body = self.request("/library/parts/201/file.mkv", headers={"Range": "bytes=10-19"})
        self.assertEqual(resp.status, 206)
        self.assertEqual(body, DATA[10:20])
        self.assertEqual(self.plays.served[-1], ("p1", "m", "42", "mkv", "bytes=10-19"))
        self.assertEqual(self.request("/library/parts/401/file.mp4", token="movies")[0].status, 404)
        self.assertEqual(self.request("/library/parts/201", method="PUT")[0].status, 200)

    def test_a_title_played_for_the_first_time_is_read_at_its_play_queue_and_never_by_browsing(self):
        # Plex for Apple TV asks for a conversion of a file the queue says nothing about: every first play converted.
        facts = self.service.facts
        with facts._lock:
            facts._data.clear()
            facts._failed.clear()
        count = len(self.probes)
        self.assertEqual(self.request("/library/metadata/303", accept="application/json")[0].status, 200)
        self.assertEqual(len(self.probes), count)                  # browsing reads nothing
        resp, body = self.request("/playQueues?type=video&key=%2Flibrary%2Fmetadata%2F303", method="POST",
                                  accept="application/json")
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(len(self.probes), count + 1)              # playing it does
        media = json.loads(body)["MediaContainer"]["Metadata"][0]["Media"][0]
        self.assertEqual(media.get("videoCodec"), PROBE_VIDEO)     # and the app is told what it is
        self.request("/playQueues?type=video&key=%2Flibrary%2Fmetadata%2F303", method="POST", accept="application/json")
        self.assertEqual(len(self.probes), count + 1)              # once

    def test_a_title_waiting_behind_another_titles_read_is_read_next(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        gate = threading.Event()
        probed = []

        def prober(url, timeout):
            probed.append(url)
            if len(probed) == 1:
                gate.wait(5)
            return PROBE
        facts = playback.Facts(os.path.join(root, "f.json"), prober=prober,
                               url_for=lambda i: "u%s" % i.get("item_id"),
                               resolve=lambda pid: {"provider_id": "p", "kind": "m", "item_id": str(pid), "ext": "mkv"})
        facts.ensure(1, wait=False)                                  # title 1's read is running
        threading.Timer(0.2, gate.set).start()
        self.assertIsNotNone(facts.read_before_play(2, timeout=3))   # title 2 is not left without
        self.assertEqual(probed, ["u1", "u2"])

    def test_a_read_that_failed_long_ago_is_tried_again_at_the_play_queue(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        now = [1000.0]
        outcomes = [playback.ProbeError("busy"), PROBE]

        def prober(url, timeout):
            out = outcomes.pop(0)
            if isinstance(out, Exception):
                raise out
            return out
        facts = playback.Facts(os.path.join(root, "f.json"), prober=prober, url_for=lambda i: "u", clock=lambda: now[0],
                               resolve=lambda pid: {"provider_id": "p", "kind": "m", "item_id": str(pid), "ext": "mkv"})
        self.assertIsNone(facts.ensure(5))
        self.assertIsNone(facts.read_before_play(5, timeout=0.5))    # just failed: no waiting on it
        now[0] += playback.RETRY_AFTER + 1
        self.assertIsNotNone(facts.read_before_play(5, timeout=3))

    def test_a_slow_read_never_holds_a_play_queue_past_its_limit(self):
        release, facts = threading.Event(), None
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)

        def slow(url, timeout):
            release.wait(5)
            raise playback.ProbeError("nope")
        facts = playback.Facts(os.path.join(root, "f.json"), prober=slow, url_for=lambda i: "u",
                               resolve=lambda pid: {"provider_id": "p", "kind": "m", "item_id": str(pid)})
        began = time.monotonic()
        self.assertIsNone(facts.read_before_play(5, timeout=0.3))
        self.assertLess(time.monotonic() - began, 1.5)
        release.set()

    def test_play_queue_from_a_show_starts_its_first_episode(self):
        uri = urllib.parse.quote("library://x/item/%2Flibrary%2Fmetadata%2F301", safe="")
        resp, body = self.request("/playQueues?type=video&uri=%s" % uri, method="POST", accept="application/json")
        self.assertEqual(resp.status, 200, body)
        box = json.loads(body)["MediaContainer"]
        self.assertEqual(box["playQueueSelectedMetadataItemID"], "303")
        again = self.json("/playQueues/%d" % box["playQueueID"])
        self.assertEqual(again["Metadata"][0]["ratingKey"], "303")
        self.assertEqual(self.request("/playQueues/1", accept="application/json")[0].status, 404)

    def test_a_play_queue_started_on_an_episode_holds_the_next_ones(self):
        lib = self.service.library
        episode = lib.metadata("303")["MediaContainer"]["Metadata"][0]
        later = dict(episode, ratingKey="304", key="/library/metadata/304", title="Next")
        saved = lib.grandchildren
        lib.grandchildren = lambda key, start, size: {"MediaContainer": {"size": 2, "Metadata": [episode, later]}}
        try:
            box = json.loads(self.request("/playQueues?type=video&key=%2Flibrary%2Fmetadata%2F303", method="POST",
                                          accept="application/json")[1])["MediaContainer"]
        finally:
            lib.grandchildren = saved
        self.assertEqual([m["ratingKey"] for m in box["Metadata"]], ["303", "304"])   # the next episode follows
        self.assertEqual([m["playQueueItemID"] for m in box["Metadata"]], [1, 2])
        self.assertEqual((box["playQueueTotalCount"], box["playQueueSelectedItemID"]), (2, 1))

    def test_timeline_and_scrobble_reach_the_view_state(self):
        self.assertEqual(self.request("/:/timeline?ratingKey=101&key=%2Flibrary%2Fmetadata%2F101&state=paused"
                                      "&time=120000&duration=6000000")[0].status, 200)
        self.assertEqual(self.json("/library/metadata/101")["Metadata"][0]["viewOffset"], 120000)
        self.request("/:/scrobble?key=101&identifier=com.plexapp.plugins.library")
        self.assertEqual(self.service.views.get("101")["viewCount"], 1)
        self.request("/:/unscrobble?key=101&identifier=com.plexapp.plugins.library")
        self.assertEqual(self.service.views.get("101"), {})
        with open(os.path.join(self.root, "data", "cache", "plex-viewstate.json")) as handle:
            self.assertEqual(json.load(handle), {})

    def test_a_direct_play_notes_its_viewer_for_a_switch_off(self):
        self.service._viewers.clear()
        self.assertEqual(self.request("/library/parts/201/file.mkv")[0].status, 200)
        self.assertIn("127.0.0.1", self.service._viewers)

    def test_marking_a_show_or_season_played_marks_its_episodes(self):
        for key in ("301", "302"):
            self.request("/:/scrobble?key=%s&identifier=com.plexapp.plugins.library" % key)
            self.assertEqual(self.service.views.get("303").get("viewCount"), 1, key)
            self.assertEqual(self.service.views.get(key), {}, key)   # the show itself holds no state
            self.request("/:/unscrobble?key=%s&identifier=com.plexapp.plugins.library" % key)
            self.assertEqual(self.service.views.get("303"), {}, key)

    def test_artwork_is_proxied_and_never_an_arbitrary_address(self):
        # The fake artwork host runs on this machine, which the real check refuses: allowed for this test only.
        saved = netguard._public_addresses
        netguard._public_addresses = lambda host: [host]
        try:
            self._artwork_checks()
        finally:
            netguard._public_addresses = saved

    def test_artwork_never_comes_from_this_network(self):
        for url in ("http://127.0.0.1/x.jpg", "http://192.168.1.5/x.jpg", "http://10.0.0.2/x.jpg",
                    "http://169.254.169.254/latest", "http://localhost/x.jpg", "http://[::1]/x.jpg"):
            self.assertTrue(plexserver._local_host(url), url)
        resp, body = self.request("/library/metadata/101/thumb/1")   # never fetched: the blank picture instead
        self.assertEqual((resp.status, body), (200, plexserver.BLANK_PNG))

    def _artwork_checks(self):
        resp, body = self.request("/library/metadata/101/thumb/1")
        self.assertEqual((resp.status, body), (200, b"\xff\xd8poster"))
        url = urllib.parse.quote("/library/metadata/101/thumb/1", safe="")
        self.assertEqual(self.request("/photo/:/transcode?width=300&height=450&url=%s" % url)[1], b"\xff\xd8poster")
        evil = urllib.parse.quote(self.sidecar.url + "/poster.jpg", safe="")
        self.assertEqual(self.request("/photo/:/transcode?url=%s" % evil)[0].status, 404)

    def test_a_kept_alive_connection_ends_once_plex_is_switched_off(self):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.client_ctx, timeout=10)
        conn.request("GET", "/library/sections", headers={"X-Plex-Token": "good"})
        first = conn.getresponse()
        first.read()
        self.assertEqual(first.status, 200)
        server, self.service._httpd = self.service._httpd, None   # what switching off does first
        try:
            conn.request("GET", "/library/sections", headers={"X-Plex-Token": "good"})
            second = conn.getresponse()
            second.read()
            self.assertEqual(second.status, 503)
        finally:
            self.service._httpd = server
            conn.close()

    def test_live_notifications_are_answered_here_quietly(self):
        with self.assertNoLogs("coax.plex", level="WARNING"):
            for path in ("/:/websockets/notifications", "/:/eventsource/notifications"):
                self.assertEqual(self.request(path)[0].status, 404, path)
        self.assertEqual(self.request("/:/websockets/notifications", token=None)[0].status, 401)

    def test_other_routes_go_to_the_sidecar(self):
        resp, body = self.request("/myplex/account", accept="application/json")
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(body), {"path": "/myplex/account", "token": True})
        for route in ("/:/prefs", "/clients", "/status/sessions"):
            self.assertEqual(self.request(route)[0].status, 200, route)

    def test_providers_merge_sidecar_livetv_after_library_json(self):
        self.sidecar.hits.clear()
        self.sidecar.provider_accepts.clear()
        box = self.json("/media/providers", token="movies")
        providers = box["MediaProvider"]
        self.assertEqual(box["size"], 3)
        self.assertEqual([p["identifier"] for p in providers],
                         ["com.plexapp.plugins.library", "tv.plex.providers.epg.xmltv:2",
                          "tv.plex.grabbers.hdhomerun"])   # library first, sidecar copies deduped away
        self.assertEqual(providers[0]["title"], "Library")   # coax's own, not the sidecar copy's
        self.assertNotIn("Duplicate Library", [p["title"] for p in providers])
        self.assertIn("/playQueues", [f["key"] for f in providers[0]["Feature"]])
        livetv = providers[1]
        self.assertEqual(livetv["customUnknown"], "keep-me")   # unknown attributes preserved
        self.assertEqual(livetv["protocols"], "stream")
        self.assertEqual([f["key"] for f in livetv["Feature"]],
                         ["/tv.plex.providers.epg.xmltv:2/grid", "/tv.plex.providers.epg.xmltv:2/sections",
                          "/tv.plex.providers.epg.xmltv:2/watchnow"])
        self.assertEqual(livetv["Feature"][0]["Directory"][0],
                         {"key": "/tv.plex.providers.epg.xmltv:2/grid", "title": "Guide", "customDir": "dir-1"})
        self.assertEqual(livetv["Feature"][1]["Directory"][0]["liveOnly"], "yes")
        self.assertEqual(livetv["Feature"][2]["flavor"], "guide")
        # The sidecar was asked with the client's token (never a translated/server token) and the client's Accept.
        asked = [h for path, h in self.sidecar.hits if path == "/media/providers"]
        self.assertEqual(asked, [hashlib.sha256(b"movies").hexdigest()[:8]])
        self.assertEqual(self.sidecar.provider_accepts, ["application/json"])

    def test_providers_merge_sidecar_livetv_after_library_xml(self):
        self.sidecar.provider_accepts.clear()
        resp, body = self.request("/media/providers", accept="application/xml")
        self.assertEqual(resp.status, 200, body)
        root = ET.fromstring(body)
        providers = root.findall("MediaProvider")
        self.assertEqual([p.get("identifier") for p in providers],
                         ["com.plexapp.plugins.library", "tv.plex.providers.epg.xmltv:2",
                          "tv.plex.grabbers.hdhomerun"])
        livetv = providers[1]
        self.assertEqual(livetv.get("customUnknown"), "keep-me")
        features = livetv.findall("Feature")
        self.assertEqual([f.get("key") for f in features],
                         ["/tv.plex.providers.epg.xmltv:2/grid", "/tv.plex.providers.epg.xmltv:2/sections",
                          "/tv.plex.providers.epg.xmltv:2/watchnow"])
        self.assertEqual(features[0].find("Directory").get("customDir"), "dir-1")   # nested children preserved
        self.assertEqual(features[1].find("Directory").get("liveOnly"), "yes")
        self.assertEqual(self.sidecar.provider_accepts, ["application/xml"])

    def test_providers_degrade_to_library_only_when_the_sidecar_cannot_answer(self):
        for mode in ("401", "500", "garbage", "drop"):
            self.sidecar.providers_mode = mode
            try:
                with self.subTest(mode=mode):
                    with self.assertLogs("coax.plex", level="WARNING") as logs:
                        box = self.json("/media/providers")
                    self.assertEqual(box["size"], 1)
                    self.assertEqual([p["identifier"] for p in box["MediaProvider"]],
                                     ["com.plexapp.plugins.library"])
                    self.assertTrue(any("providers" in line for line in logs.output), logs.output)
            finally:
                self.sidecar.providers_mode = "ok"

    def test_providers_stay_library_only_when_live_is_off(self):
        self.sidecar.provider_accepts.clear()
        saved = self.cfg["plex"]["live_enabled"]
        try:
            self.cfg["plex"]["live_enabled"] = False
            box = self.json("/media/providers", token="movies")
        finally:
            self.cfg["plex"]["live_enabled"] = saved
        self.assertEqual(box["size"], 1)
        self.assertEqual([p["identifier"] for p in box["MediaProvider"]], ["com.plexapp.plugins.library"])
        self.assertEqual(self.sidecar.provider_accepts, [])   # the sidecar is not even asked

    def test_livetv_ref_helper(self):
        for value in ("device://tv.plex.grabbers.hdhomerun/1A2B3C4D", "/livetv/sessions/abc/index.m3u8",
                      "tv.plex.providers.epg.xmltv:2/grid", "livetv://x",
                      urllib.parse.quote("/livetv/sessions/abc/index.m3u8", safe="")):
            self.assertTrue(plexserver._is_livetv_ref(value), value)
        for value in ("/library/metadata/101", "library://x/item/%2Flibrary%2Fmetadata%2F101", "", None,
                      "http://livetv.example.com/movie/123",   # hostname contains livetv: a VOD title, not Live TV
                      "https://cdn.example.com/a/livetv-notes/123"):
            self.assertFalse(plexserver._is_livetv_ref(value), value)

    def test_livetv_refs_pass_through_to_the_sidecar(self):
        self.sidecar.requests.clear()
        livetv_path = urllib.parse.quote("/livetv/sessions/s1/index.m3u8", safe="")
        cases = [
            ("GET", "/video/:/transcode/universal/decision?path=" + livetv_path),
            ("GET", "/video/:/transcode/universal/start.m3u8?path=" + livetv_path + "&session=s1"),
            ("GET", "/video/:/transcode/universal/start.mpd?path=" + livetv_path + "&session=s1"),
            ("GET", "/video/:/transcode/universal/ping?path=" + livetv_path + "&session=s1"),
            ("GET", "/video/:/transcode/universal/stop?path=" + livetv_path + "&session=s1"),
        ]
        for method, path in cases:
            with self.subTest(path=path):
                resp, body = self.request(path, method=method, accept="application/json")
                self.assertEqual(resp.status, 200, body)   # the sidecar's echo, not a 404 from the library
                echo = json.loads(body)
                self.assertEqual(echo["path"], urllib.parse.urlsplit(path).path)
                self.assertTrue(echo["token"])   # the client's own token, untranslated
        # Non-livetv references still go through the owned library routes.
        bogus = urllib.parse.quote("library://x/item/%2Flibrary%2Fmetadata%2F999999", safe="")
        self.assertEqual(self.request("/playQueues?type=video&uri=%s" % bogus, method="POST")[0].status, 404)
        self.assertEqual(self.request(
            "/video/:/transcode/universal/decision?path=%2Flibrary%2Fmetadata%2F999999")[0].status, 404)

    def test_providers_answer_without_a_library(self):
        # Library failed to load at startup (service.library is None): /media/providers
        # still answers, with the sidecar's Live TV providers merged in.
        saved_library = self.service.library
        try:
            self.service.library = None
            box = self.json("/media/providers", token="movies")
        finally:
            self.service.library = saved_library
        identifiers = [p["identifier"] for p in box["MediaProvider"]]
        self.assertIn("tv.plex.providers.epg.xmltv:2", identifiers)

    def test_live_switch_off_blocks_livetv_forwarding(self):
        # Live TV off: livetv-marked playback falls through to the owned routes (404, not
        # the sidecar echo), direct livetv passthrough paths are refused before the
        # sidecar is asked, and providers stay library-only (covered by the merge test).
        saved = self.cfg["plex"]["live_enabled"]
        try:
            self.cfg["plex"]["live_enabled"] = False
            livetv_path = urllib.parse.quote("/livetv/sessions/s1/index.m3u8", safe="")
            resp, body = self.request(
                "/video/:/transcode/universal/decision?path=%s&session=s9" % livetv_path,
                accept="application/json")
            self.assertEqual(resp.status, 404, body)
            self.assertNotIn(b'"path"', body)
            # The same decision spelled with an encoded colon matches no owned route
            # pattern (%3A for the ':' in /video/:/transcode): it must still be gated
            # here, not forwarded to the sidecar's own routing.
            self.sidecar.requests.clear()
            resp, body = self.request(
                "/video/%%3A/transcode/universal/decision?path=%s&session=enc1" % livetv_path,
                accept="application/json")
            self.assertEqual(resp.status, 404, body)
            self.assertNotIn(b'"path"', body)
            self.assertFalse([p for _m, p in self.sidecar.requests if "decision" in p])
            self.sidecar.requests.clear()
            resp, _body = self.request("/livetv/dvrs/4/channels/coax-1/tune", method="POST")
            self.assertEqual(resp.status, 404)
            self.assertNotIn(("POST", "/livetv/dvrs/4/channels/coax-1/tune"), self.sidecar.requests)
        finally:
            self.cfg["plex"]["live_enabled"] = saved

    def test_library_snapshot_is_empty_when_vod_is_off(self):
        # Live-only mode: the listener runs, but the library snapshot publishes no titles
        # however the picks read (Live TV arrives via the sidecar passthrough, not here).
        import importlib

        library_mod = importlib.import_module("app.plexserver.library")
        cfg = {"plex": {"enabled": False}, "providers": [{"id": "p1", "enabled": True}]}
        lib = library_mod.PlexLibrary(lambda: cfg, lambda: "")
        self.assertEqual([s["count"] for s in lib.section_list()], [0, 0])
        self.assertFalse(lib._changed(lib._current()))   # stable: no rebuild on every recheck
        # The gate itself, detectably: with a provider that WOULD yield a title, VOD-off
        # builds publish nothing (a regression dropping the gate fails here, not on [0,0]).
        reads = []

        def fake_read(*args):
            reads.append(args)
            return ([], [])

        lib._providers = lambda: [{"id": "p1", "enabled": True}]
        lib._read_provider = fake_read
        self.assertEqual(lib._build(None).per_pid, {})
        self.assertEqual(reads, [])   # VOD off: no provider is even read
        cfg_on = {"plex": {"enabled": True}, "providers": [{"id": "p1", "enabled": True}]}
        lib_on = library_mod.PlexLibrary(lambda: cfg_on, lambda: "")
        lib_on._providers = lib._providers
        lib_on._read_provider = fake_read
        lib_on._build(None)
        self.assertEqual(len(reads), 1)   # VOD on: the same provider IS read (control)

    def test_late_livetv_timeline_is_acknowledged_when_live_is_off(self):
        # A livetv timeline arriving after live was switched off is acked locally without
        # the owned stopped handling (which would stop_viewer the client's VOD conversion).
        saved = self.cfg["plex"]["live_enabled"]
        try:
            self.cfg["plex"]["live_enabled"] = False
            key = urllib.parse.quote("/livetv/sessions/s1", safe="")
            with mock.patch.object(self.service.transcoder, "stop_viewer") as stop_viewer, \
                    mock.patch.object(self.service.plays, "stopped_title", create=True) as stopped_title:
                resp, body = self.request("/:/timeline?key=%s&state=stopped&time=1000" % key,
                                          accept="application/json")
            self.assertEqual(resp.status, 200, body)
            self.assertIn(b"MediaContainer", body)
            self.assertNotIn(b'"path"', body)
            stop_viewer.assert_not_called()   # the owned stopped handling never ran on the VOD conversion
            stopped_title.assert_not_called()
        finally:
            self.cfg["plex"]["live_enabled"] = saved

    def test_livetv_playqueue_followups_pass_through(self):
        # The sidecar's queue id from a livetv create is translated onto a facade-visible
        # id from coax's queue counter (the raw sidecar id is never shown: the two
        # backends allocate independently and could collide). Its GET/PUT/DELETE
        # follow-ups pass through to the sidecar under the raw id, and a DELETE
        # forgets it. Unknown ids stay with the owned route's 404.
        uri = urllib.parse.quote("device://tv.plex.grabbers.hdhomerun/1A2B3C4D", safe="")
        resp, body = self.request("/playQueues?type=video&uri=" + uri, method="POST", accept="application/json")
        self.assertEqual(resp.status, 200, body)
        visible = json.loads(body)["MediaContainer"]["PlayQueue"]["playQueueID"]
        self.assertNotEqual(str(visible), "77")   # the sidecar's raw id never reaches the client
        resp, body = self.request("/playQueues/%s" % visible, accept="application/json")
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(json.loads(body)["path"], "/playQueues/%s" % visible)
        self.sidecar.requests.clear()
        resp, _body = self.request("/playQueues/%s" % visible, method="PUT", accept="application/json")
        self.assertEqual(resp.status, 200)
        self.assertIn(("PUT", "/playQueues/77"), self.sidecar.requests)   # addressed to the sidecar by its raw id
        resp, body = self.request("/playQueues/%s/items/1" % visible, method="DELETE", accept="application/json")
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(json.loads(body)["path"], "/playQueues/%s/items/1" % visible)
        resp, body = self.request("/playQueues/%s" % visible, accept="application/json")
        self.assertEqual(resp.status, 200, body)   # item delete kept the queue's routing
        # Another client's whole-queue DELETE is a 404, not the generic parts-ack: the
        # queue and its routing survive, and the sidecar is never asked.
        self.sidecar.requests.clear()
        resp, _body = self.request("/playQueues/%s" % visible, method="DELETE", token="movies",
                                   accept="application/json")
        self.assertEqual(resp.status, 404)
        self.assertNotIn(("DELETE", "/playQueues/77"), self.sidecar.requests)
        resp, _body = self.request("/playQueues/%s" % visible, accept="application/json")
        self.assertEqual(resp.status, 200, _body)
        # The owner's DELETE with a trailing slash is a whole-queue delete all the same.
        resp, body = self.request("/playQueues/%s/" % visible, method="DELETE", accept="application/json")
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(self.request("/playQueues/%s" % visible, accept="application/json")[0].status, 404)
        self.assertEqual(self.request("/playQueues/999999999", accept="application/json")[0].status, 404)

    def test_a_sidecar_queue_id_colliding_with_a_local_queue_stays_separate(self):
        # Fable review: the sidecar issues the same numeric id coax already used for a
        # local VOD queue. Translation keeps both working: the live queue's follow-ups
        # reach the sidecar, the local queue still answers from coax.
        local_id = self.service.queues.create("101", "101")
        uri = urllib.parse.quote("device://tv.plex.grabbers.hdhomerun/1A2B3C4D", safe="")
        original = SidecarHandler._reply

        def overlapping_reply(handler, status, body, ctype="text/xml"):
            if handler.command == "POST" and urllib.parse.urlsplit(handler.path).path == "/playQueues":
                body = json.dumps({"MediaContainer": {"PlayQueue": {
                    "id": str(local_id), "playQueueID": str(local_id), "playQueueTotalCount": 1}}})
            return original(handler, status, body, ctype)

        with mock.patch.object(SidecarHandler, "_reply", overlapping_reply):
            resp, body = self.request("/playQueues?type=video&uri=" + uri, method="POST", accept="application/json")
        self.assertEqual(resp.status, 200, body)
        visible = json.loads(body)["MediaContainer"]["PlayQueue"]["playQueueID"]
        self.assertNotEqual(int(visible), local_id)
        self.sidecar.requests.clear()
        resp, body = self.request("/playQueues/%s" % visible, accept="application/json")
        self.assertEqual(resp.status, 200, body)
        self.assertIn(("GET", "/playQueues/%d" % local_id), self.sidecar.requests)   # the live follow-up reached the sidecar
        resp, body = self.request("/playQueues/%d" % local_id, accept="application/json")
        self.assertEqual(resp.status, 200, body)
        doc = json.loads(body)
        self.assertEqual([m.get("ratingKey") for m in doc["MediaContainer"]["Metadata"]], ["101"])   # the local VOD queue, still coax's

    def test_untranslatable_livetv_queue_create_fails_closed(self):
        # A successful create whose answer carries no recognizable queue id must not
        # hand the client the sidecar's raw id unregistered (fail-open): 502 instead.
        uri = urllib.parse.quote("device://tv.plex.grabbers.hdhomerun/1A2B3C4D", safe="")
        original = SidecarHandler._reply

        def idless_reply(handler, status, body, ctype="text/xml"):
            if handler.command == "POST" and urllib.parse.urlsplit(handler.path).path == "/playQueues":
                body = json.dumps({"MediaContainer": {"size": 0}})
                return original(handler, 200, body, "application/json")
            return original(handler, status, body, ctype)

        with mock.patch.object(SidecarHandler, "_reply", idless_reply):
            resp, body = self.request("/playQueues?type=video&uri=" + uri, method="POST", accept="application/json")
        self.assertEqual(resp.status, 502, body)
        self.assertNotIn(b"playQueueID", body)

    def test_livetv_mappings_bound_to_a_previous_sidecar_stop_routing(self):
        # Queue and transcode mappings name the sidecar that issued them: after the
        # configured sidecar changes, a stale mapping must not address the replacement
        # sidecar with the old raw ids.
        uri = urllib.parse.quote("device://tv.plex.grabbers.hdhomerun/1A2B3C4D", safe="")
        resp, body = self.request("/playQueues?type=video&uri=" + uri, method="POST", accept="application/json")
        self.assertEqual(resp.status, 200, body)
        visible = int(json.loads(body)["MediaContainer"]["PlayQueue"]["playQueueID"])
        livetv_path = urllib.parse.quote("/livetv/sessions/s1/index.m3u8", safe="")
        resp, _body = self.request(
            "/video/:/transcode/universal/decision?path=%s&session=s9" % livetv_path, accept="application/json")
        self.assertEqual(resp.status, 200)
        stale = "http://127.0.0.1:1"
        with self.service._livetv_lock:
            _u, h, sq = self.service._livetv_queues[visible][:3]
            self.service._livetv_queues[visible] = (_u, h, sq, stale)
            _u2, h2, _i2 = self.service._livetv_transcodes["s9"]
            self.service._livetv_transcodes["s9"] = (_u2, h2, stale)
        self.sidecar.requests.clear()
        resp, _body = self.request("/playQueues/%d" % visible, accept="application/json")
        self.assertEqual(resp.status, 404)
        resp, _body = self.request("/video/:/transcode/universal/session/s9/0/0.m4s", accept="application/json")
        self.assertEqual(resp.status, 404)
        self.assertFalse([p for _m, p in self.sidecar.requests if "playQueues" in p or "session/s9" in p])

    def test_livetv_playqueue_registration_expires_and_renews(self):
        uri = urllib.parse.quote("device://tv.plex.grabbers.hdhomerun/1A2B3C4D", safe="")
        resp, body = self.request("/playQueues?type=video&uri=" + uri, method="POST", accept="application/json")
        self.assertEqual(resp.status, 200)
        visible = int(json.loads(body)["MediaContainer"]["PlayQueue"]["playQueueID"])
        with self.service._livetv_lock:
            self.service._livetv_queues[visible] = (time.monotonic() + 10, plexserver._token_hash("good"), 77, self.service.identity_url())
        resp, _body = self.request("/playQueues/%d" % visible, accept="application/json")
        self.assertEqual(resp.status, 200)   # renewed on use
        with self.service._livetv_lock:
            self.assertGreater(self.service._livetv_queues[visible][0], time.monotonic() + 3600)
            self.service._livetv_queues[visible] = (time.monotonic() - 1, plexserver._token_hash("good"), 77, self.service.identity_url())
        self.assertEqual(self.request("/playQueues/%d" % visible, accept="application/json")[0].status, 404)

    def test_livetv_transcode_session_fetches_pass_through(self):
        self.sidecar.requests.clear()
        livetv_path = urllib.parse.quote("/livetv/sessions/s1/index.m3u8", safe="")
        # The client's decision for a livetv item passes through and registers its transcode session.
        resp, body = self.request(
            "/video/:/transcode/universal/decision?path=%s&session=s9" % livetv_path, accept="application/json")
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(json.loads(body)["path"], "/video/:/transcode/universal/decision")
        # Its header and DASH segment fetches (session in the path, no livetv ref in the query) pass through too,
        # instead of the owned route's 404 for a session coax never started.
        for name in ("header", "0.m4s", "1.m4s"):
            path = "/video/:/transcode/universal/session/s9/0/%s" % name
            resp, body = self.request(path, accept="application/json")
            self.assertEqual(resp.status, 200, (path, body))
            self.assertEqual(json.loads(body)["path"], path)
        # Ping and stop by session alone pass through; stop forgets the session.
        for route in ("ping", "stop"):
            resp, body = self.request(
                "/video/:/transcode/universal/%s?session=s9" % route, accept="application/json")
            self.assertEqual(resp.status, 200, (route, body))
            self.assertEqual(json.loads(body)["path"], "/video/:/transcode/universal/%s" % route)
        self.assertEqual(self.request("/video/:/transcode/universal/session/s9/0/2.m4s")[0].status, 404)
        # A session the facade never passed a decision for stays with the owned route (and its 404), unasked.
        self.sidecar.requests.clear()
        self.assertEqual(self.request("/video/:/transcode/universal/session/nope99/0/0.m4s")[0].status, 404)
        self.assertNotIn(("GET", "/video/:/transcode/universal/session/nope99/0/0.m4s"), self.sidecar.requests)

    def test_failed_livetv_stop_keeps_the_session_routed(self):
        # A stop the sidecar refuses (500) must not forget the session: the client's
        # retry and its segment fetches still route to the sidecar session until a stop lands.
        # (Injected at the sidecar, not by repointing identity_url: mappings are bound to
        # the sidecar destination, and a changed destination invalidates them by design.)
        livetv_path = urllib.parse.quote("/livetv/sessions/s1/index.m3u8", safe="")
        resp, _body = self.request(
            "/video/:/transcode/universal/decision?path=%s&session=s9" % livetv_path, accept="application/json")
        self.assertEqual(resp.status, 200)
        original = SidecarHandler._reply

        def refusing_stop(handler, status, body, ctype="text/xml"):
            if handler.command == "GET" and "/transcode/universal/stop" in handler.path:
                return original(handler, 500, b"boom", "text/plain")
            return original(handler, status, body, ctype)

        with mock.patch.object(SidecarHandler, "_reply", refusing_stop):
            resp, _body = self.request("/video/:/transcode/universal/stop?session=s9")
        self.assertEqual(resp.status, 500)
        resp, body = self.request("/video/:/transcode/universal/session/s9/0/0.m4s", accept="application/json")
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(json.loads(body)["path"], "/video/:/transcode/universal/session/s9/0/0.m4s")

    def test_another_clients_decision_or_stop_cannot_steal_a_livetv_session(self):
        # Session ids are client-chosen: a second client's livetv decision for the same
        # session must not rebind the owner's routing to its token, and its livetv stop
        # must neither reach the sidecar session nor forget the owner's routing.
        livetv_path = urllib.parse.quote("/livetv/sessions/s1/index.m3u8", safe="")
        segment = "/video/:/transcode/universal/session/s9/0/0.m4s"
        resp, _body = self.request(
            "/video/:/transcode/universal/decision?path=%s&session=s9" % livetv_path, accept="application/json")
        self.assertEqual(resp.status, 200)
        resp, _body = self.request(
            "/video/:/transcode/universal/decision?path=%s&session=s9" % livetv_path, token="movies",
            accept="application/json")
        self.assertEqual(resp.status, 200)   # forwarded, but the binding stays the owner's
        resp, body = self.request(segment, accept="application/json")
        self.assertEqual(resp.status, 200, body)                    # owner still routed
        resp, _body = self.request(segment, token="movies", accept="application/json")
        self.assertEqual(resp.status, 404)                          # the other client is not routed
        self.sidecar.requests.clear()
        resp, _body = self.request(
            "/video/:/transcode/universal/stop?path=%s&session=s9" % livetv_path, token="movies",
            accept="application/json")
        self.assertEqual(resp.status, 200)   # acked locally, not forwarded
        self.assertFalse([p for _m, p in self.sidecar.requests if p.endswith("/stop")])
        resp, body = self.request(segment, accept="application/json")
        self.assertEqual(resp.status, 200, body)                    # owner's session untouched
        resp, _body = self.request("/video/:/transcode/universal/stop?session=s9")
        self.assertEqual(resp.status, 200)                          # the owner's own stop forgets it
        self.assertEqual(self.request(segment)[0].status, 404)

    def test_a_stop_in_flight_delays_a_replacement_start_for_the_same_session(self):
        # Per-session serialization: a replacement decision for the same client-chosen
        # session id waits behind an in-flight stop, so the delayed stop cannot land on
        # the sidecar after the new tune started there. Deterministic: the fake sidecar
        # holds the stop response until the test releases it.
        livetv_path = urllib.parse.quote("/livetv/sessions/s1/index.m3u8", safe="")
        segment = "/video/:/transcode/universal/session/s9/0/0.m4s"
        resp, _body = self.request(
            "/video/:/transcode/universal/decision?path=%s&session=s9" % livetv_path, accept="application/json")
        self.assertEqual(resp.status, 200)
        stop_started, release_stop = threading.Event(), threading.Event()
        original = SidecarHandler._reply

        def gated_reply(handler, status, body, ctype="text/xml"):
            if handler.command == "GET" and "/transcode/universal/stop" in handler.path:
                stop_started.set()
                release_stop.wait(10)
            return original(handler, status, body, ctype)

        outcomes = {}

        def run(name, path):
            try:
                outcomes[name] = self.request(path, accept="application/json")[0].status
            except Exception as exc:  # noqa: BLE001 - surfaced by the assertions below
                outcomes[name] = repr(exc)

        with mock.patch.object(SidecarHandler, "_reply", gated_reply):
            stopper = threading.Thread(target=run, args=("stop", "/video/:/transcode/universal/stop?session=s9"))
            stopper.start()
            self.assertTrue(stop_started.wait(10))   # the stop is in flight, holding the session lock
            starter = threading.Thread(
                target=run, args=("start", "/video/:/transcode/universal/decision?path=%s&session=s9" % livetv_path))
            starter.start()
            time.sleep(2.0)
            self.assertNotIn("start", outcomes)      # the replacement start is serialized behind the stop
            release_stop.set()
            stopper.join(10)
            starter.join(10)
        self.assertEqual(outcomes, {"stop": 200, "start": 200})
        resp, body = self.request(segment, accept="application/json")
        self.assertEqual(resp.status, 200, body)     # the replacement tune routes
        self.assertEqual(self.request("/video/:/transcode/universal/stop?session=s9")[0].status, 200)

    def test_livetv_registry_expiry_and_eviction(self):
        livetv_path = urllib.parse.quote("/livetv/sessions/s1/index.m3u8", safe="")
        registry = self.service._livetv_transcodes
        # Registrations are bound to the creating client's token: a tokenless (or other
        # client's) segment fetch does not route — it falls to the owned route's 404.
        resp, _body = self.request(
            "/video/:/transcode/universal/decision?path=%s&session=exp1" % livetv_path, accept="application/json")
        self.assertEqual(resp.status, 200)
        resp, body = self.request("/video/:/transcode/universal/session/exp1/0/0.m4s", token=None,
                                  accept="application/json")
        self.assertEqual(resp.status, 404, body)
        self.assertNotIn(b'"path"', body)
        resp, body = self.request("/video/:/transcode/universal/session/exp1/0/0.m4s", token="other",
                                  accept="application/json")
        self.assertEqual(resp.status, 401, body)   # a wrong token is refused by the owned route's authorize
        # Expiry: past its deadline the registration no longer routes (owned 404, not the echo).
        with self.service._livetv_lock:
            registry["exp1"] = (time.monotonic() - 1, plexserver._token_hash("good"), self.service.identity_url())
        resp, body = self.request("/video/:/transcode/universal/session/exp1/0/0.m4s", accept="application/json")
        self.assertEqual(resp.status, 404, body)
        self.assertNotIn(b'"path"', body)
        # A decision the sidecar never accepted (unreachable) registers nothing.
        saved = self.cfg["plex"]["identity_url"]
        try:
            self.cfg["plex"]["identity_url"] = "http://127.0.0.1:%d" % free_port()
            resp, _body = self.request(
                "/video/:/transcode/universal/decision?path=%s&session=s8" % livetv_path)
            self.assertEqual(resp.status, 502)
        finally:
            self.cfg["plex"]["identity_url"] = saved
        with self.service._livetv_lock:
            self.assertNotIn("s8", registry)
        # Eviction: past the cap, the least-recently-used registrations go first.
        with self.service._livetv_lock:
            saved_registry = dict(registry)
            registry.clear()
            now = time.monotonic()
            for i in range(1024):
                registry["old%d" % i] = (now + plexserver.LIVETV_TRANSCODE_TTL, plexserver._token_hash("good"), self.service.identity_url())
        try:
            resp, _body = self.request(
                "/video/:/transcode/universal/decision?path=%s&session=new1" % livetv_path, accept="application/json")
            self.assertEqual(resp.status, 200)
            with self.service._livetv_lock:
                self.assertNotIn("old0", registry)
                self.assertIn("new1", registry)
                self.assertLessEqual(len(registry), 1024)
        finally:
            with self.service._livetv_lock:
                registry.clear()
                registry.update(saved_registry)

    def test_failed_ping_keeps_an_established_session_routed(self):
        # A session established by a successful decision keeps its routing when a later
        # livetv-marked ping fails to reach the sidecar (rollback applies only to sessions
        # this very call newly registered) — but an expired registration does not survive.
        livetv_path = urllib.parse.quote("/livetv/sessions/s1/index.m3u8", safe="")
        resp, _body = self.request(
            "/video/:/transcode/universal/decision?path=%s&session=s7" % livetv_path, accept="application/json")
        self.assertEqual(resp.status, 200)
        original = SidecarHandler._reply

        def refusing_ping(handler, status, body, ctype="text/xml"):
            if handler.command == "GET" and "/transcode/universal/ping" in handler.path:
                return original(handler, 500, b"boom", "text/plain")
            return original(handler, status, body, ctype)

        with mock.patch.object(SidecarHandler, "_reply", refusing_ping):
            resp, _body = self.request(
                "/video/:/transcode/universal/ping?path=%s&session=s7" % livetv_path)
        self.assertEqual(resp.status, 500)
        resp, body = self.request("/video/:/transcode/universal/session/s7/0/0.m4s", accept="application/json")
        self.assertEqual(resp.status, 200, body)   # routing kept: the sidecar echo, not the owned 404
        # Backdate the registration: now a failed ping rolls it back like a new one.
        with self.service._livetv_lock:
            self.service._livetv_transcodes["s7"] = (time.monotonic() - 1, plexserver._token_hash("good"), self.service.identity_url())
        with mock.patch.object(SidecarHandler, "_reply", refusing_ping):
            resp, _body = self.request(
                "/video/:/transcode/universal/ping?path=%s&session=s7" % livetv_path)
        self.assertEqual(resp.status, 500)
        resp, body = self.request("/video/:/transcode/universal/session/s7/0/0.m4s", accept="application/json")
        self.assertEqual(resp.status, 404, body)

    def test_coax_owned_transcode_session_wins_over_the_livetv_registry(self):
        # A livetv-marked decision naming a session coax itself owns must not register it as the
        # sidecar's, and a session registered before coax took it over must go back to the owned
        # route: coax's own conversion fetches are never rerouted to the sidecar.
        from types import SimpleNamespace

        livetv_path = urllib.parse.quote("/livetv/sessions/s1/index.m3u8", safe="")
        stub = SimpleNamespace(ended=False, viewer="127.0.0.1", client_id="")
        sessions = self.service.transcoder._sessions
        sessions["s9"] = stub
        try:
            resp, _body = self.request(
                "/video/:/transcode/universal/decision?path=%s&session=s9" % livetv_path, accept="application/json")
            self.assertEqual(resp.status, 200)   # the decision itself still passes through
            resp, body = self.request("/video/:/transcode/universal/session/s9/0/0.m4s", accept="application/json")
            self.assertNotEqual(resp.status, 200, body)   # the owned route handles it (the stub session
            # is refused downstream), never the sidecar's echo
            self.assertNotIn(b'"path"', body)
        finally:
            sessions.pop("s9", None)

    def test_livetv_timeline_passes_through(self):
        self.sidecar.requests.clear()
        key = urllib.parse.quote("/livetv/sessions/s1", safe="")
        resp, body = self.request("/:/timeline?key=%s&state=playing&time=1000&duration=2000" % key,
                                  accept="application/json")
        self.assertEqual(resp.status, 200, body)
        echo = json.loads(body)
        self.assertEqual(echo["path"], "/:/timeline")
        self.assertTrue(echo["token"])
        self.assertIn(("GET", "/:/timeline"), self.sidecar.requests)
        # A library title's timeline is still the owned route's answer, not the sidecar's echo.
        resp, body = self.request("/:/timeline?key=%2Flibrary%2Fmetadata%2F101&state=playing&time=1000",
                                  accept="application/json")
        self.assertEqual(resp.status, 200, body)
        self.assertIn(b"MediaContainer", body)
        self.assertNotIn(b'"path"', body)

    def test_passthrough_forwards_x_plex_response_headers(self):
        # The livetv tune answer's X-Plex-Activity is what Plex Web waits on ("No activity"
        # without it): every X-Plex-* response header must survive the passthrough.
        resp, _body = self.request("/activity-echo", accept="application/json")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("X-Plex-Activity"), "act-123")

    def test_passthrough_location_rewrite(self):
        resp, _body = self.request("/redirect-sidecar")
        self.assertEqual(resp.status, 302)
        self.assertEqual(resp.getheader("Location"),
                         "https://127.0.0.1:%d/livetv/redirected?x=1&y=2" % self.port)
        resp, _body = self.request("/redirect-relative")
        self.assertEqual(resp.getheader("Location"), "/web/index.html?x=1")   # relative: untouched
        resp, _body = self.request("/redirect-foreign")
        self.assertEqual(resp.getheader("Location"), "https://example.com/elsewhere?x=1")   # foreign: untouched
        # The request's own Host authority is substituted, not the facade's socket address.
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.client_ctx, timeout=10)
        conn.putrequest("GET", "/redirect-sidecar", skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", "coax.example:32499")
        conn.putheader("X-Plex-Token", "good")
        conn.endheaders()
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.getheader("Location"),
                         "https://coax.example:32499/livetv/redirected?x=1&y=2")

    def test_sidecar_down_is_503_not_401(self):
        saved = self.cfg["plex"]["identity_url"]
        self.cfg["plex"]["identity_url"] = "http://127.0.0.1:%d" % free_port()
        try:
            self.assertEqual(self.request("/library/sections", token="fresh-token")[0].status, 503)
        finally:
            self.cfg["plex"]["identity_url"] = saved


class FirstPartTest(unittest.TestCase):
    def test_first_part_finds_the_first_media_part(self):
        item = {"type": "movie", "Media": [{"id": 1, "Part": [{"id": 11}]}, {"id": 2, "Part": [{"id": 22}]}]}
        self.assertEqual(plexserver._first_part(item)["id"], 11)
        self.assertIsNone(plexserver._first_part({"type": "movie", "Media": []}))


class SectionsFacadeTest(unittest.TestCase):
    """The facade with the real library: Movies and TV Shows, the control libraries' grants, home hubs."""

    @classmethod
    def setUpClass(cls):
        from app.plexserver.library import PlexLibrary
        from app.providers import vod as vodcat
        from tests.test_plex_library import VOD, provider
        cls.vodcat = vodcat
        cls.saved = vodcat.catalog.DATA_DIR
        cls.sidecar = Sidecar()
        cls.root = tempfile.mkdtemp()
        vodcat.catalog.DATA_DIR = cls.root
        vodcat.save("p2", VOD)
        write_identity(os.path.join(cls.root, "identity"))
        cls.port = free_port()
        cls.cfg = {"server": {"port": 7780}, "providers": [provider()],
                   "plex": {"enabled": True, "port": cls.port, "identity_dir": os.path.join(cls.root, "identity"),
                            "identity_url": cls.sidecar.url}}
        cls.service = plexserver.PlexService(lambda: cls.cfg, os.path.join(cls.root, "data"), plays=FakePlays(),
                                             prober=lambda url, timeout: PROBE, host="127.0.0.1")
        cls.service.library = PlexLibrary(lambda: cls.cfg, lambda: "", facts=cls.service.facts.get,
                                          view_state=cls.service.views, details=cls.service.metadata)
        cls.service.reconcile()
        cls.ctx = ssl.create_default_context()
        cls.ctx.check_hostname = False
        cls.ctx.verify_mode = ssl.CERT_NONE

    @classmethod
    def tearDownClass(cls):
        cls.service.stop()
        cls.sidecar.shutdown()
        cls.sidecar.server_close()
        cls.vodcat.catalog.DATA_DIR = cls.saved
        shutil.rmtree(cls.root, True)

    def get(self, path, token="good"):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ctx, timeout=10)
        conn.request("GET", path, headers={"X-Plex-Token": token, "Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        is_json = (resp.getheader("Content-Type") or "").startswith("application/json")
        return resp.status, (json.loads(body)["MediaContainer"] if resp.status == 200 and is_json else body)

    def call(self, method, path, token="good"):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ctx, timeout=10)
        conn.request(method, path, headers={"X-Plex-Token": token, "Accept": "application/json"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        return resp.status

    def first_movie(self):
        movies = self.sections()["Movies"]["key"]
        key = self.get("/library/sections/%s/all" % movies)[1]["Metadata"][0]["ratingKey"]
        return self.get("/library/metadata/%s" % key)[1]["Metadata"][0]

    def test_the_continue_watching_hub_is_a_hub(self):
        movie = self.first_movie()
        self.service.views.timeline(movie["ratingKey"], "paused", 60000, 6000000)
        self.addCleanup(self.service.views.unscrobble, movie["ratingKey"])
        status, box = self.get("/hubs/continueWatching")
        self.assertEqual(status, 200)
        self.assertEqual([m["ratingKey"] for m in box["Hub"][0]["Metadata"]], [movie["ratingKey"]])
        self.assertEqual(self.get("/hubs/continueWatching", "tv")[0], 401)

    def test_scrub_thumbnails_are_not_the_video(self):
        part = self.first_movie()["Media"][0]["Part"][0]["id"]
        served = len(self.service.plays.served)
        self.assertEqual(self.get("/library/parts/%s/indexes/sd" % part)[0], 404)
        self.assertEqual(len(self.service.plays.served), served)   # no provider connection for it
        self.assertEqual(self.call("GET", "/library/parts/%s/file.mkv" % part), 200)
        self.assertTrue(self.service.plays.titles[-1].startswith(self.first_movie()["title"]))   # the play's name

    def test_progress_saves_the_place_and_remove_from_continue_watching_forgets_it(self):
        key = self.first_movie()["ratingKey"]
        self.addCleanup(self.service.views.unscrobble, key)
        self.assertEqual(self.call("PUT", "/:/progress?key=%s&identifier=com.plexapp.plugins.library&time=90000"
                                          "&state=stopped" % key), 200)
        self.assertEqual(self.service.views.get(key).get("viewOffset"), 90000)
        self.assertEqual(self.call("PUT", "/actions/removeFromContinueWatching?ratingKey=%s" % key), 200)
        self.assertNotIn("viewOffset", self.service.views.get(key))
        self.service.views.timeline(key, "paused", 5000, 6000000)
        self.call("PUT", "/:/progress?key=%s&time=0" % key)   # starting over
        self.assertNotIn("viewOffset", self.service.views.get(key))

    def test_a_play_queue_from_a_collection_or_a_library_starts_with_one_of_its_titles(self):
        movies = self.sections()["Movies"]["key"]
        titles = {m["ratingKey"] for m in self.get("/library/sections/%s/all" % movies)[1]["Metadata"]}
        collections = self.get("/library/sections/%s/collections" % movies)[1]["Metadata"]
        for uri in ("library://x/directory/%2Flibrary%2Fcollections%2F" + collections[0]["ratingKey"],
                    "library://x/directory/%2Flibrary%2Fsections%2F" + str(movies) + "%2Fall"):
            for shuffle in ("0", "1"):
                status = self.call("POST", "/playQueues?type=video&shuffle=%s&uri=%s" % (shuffle, uri))
                self.assertEqual(status, 200, uri)
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ctx, timeout=10)
        conn.request("POST", "/playQueues?type=video&uri=library://x/directory/%2Flibrary%2Fsections%2F"
                     + str(movies) + "%2Fall", headers={"X-Plex-Token": "good", "Accept": "application/json"})
        box = json.loads(conn.getresponse().read())["MediaContainer"]
        conn.close()
        self.assertIn(box["Metadata"][0]["ratingKey"], titles)

    def sections(self, token="good"):
        return {d["title"]: d for d in self.get("/library/sections", token)[1]["Directory"]}

    def test_categories_list_each_genre_with_the_librarys_list_of_it(self):
        movies = self.sections()["Movies"]["key"]
        status, box = self.get("/library/sections/%s/categories" % movies)
        self.assertEqual(status, 200)
        self.assertTrue(box["Directory"])
        for tile in box["Directory"]:
            self.assertTrue(tile["key"].startswith("/library/sections/%s/all?genre=" % movies))
            status, listed = self.get(tile["key"])
            self.assertEqual(status, 200)
            self.assertTrue(listed.get("Metadata"))
        status, box = self.get("/hubs/sections/%s/top" % movies)
        self.assertEqual((status, box.get("Metadata", [])), (200, []))   # nothing rated yet: an empty list

    def test_each_genre_is_a_collection_of_its_library(self):
        movies = self.sections()["Movies"]["key"]
        status, box = self.get("/library/sections/%s/collections" % movies)
        self.assertEqual(status, 200)
        self.assertTrue(box["Metadata"])
        self.assertEqual(self.get("/library/sections/%s/all?type=18" % movies)[1]["Metadata"], box["Metadata"])
        genres = {d["title"]: d for d in self.get("/library/sections/%s/genre" % movies)[1]["Directory"]}
        for entry in box["Metadata"]:
            self.assertEqual((entry["type"], entry["subtype"]), ("collection", "movie"))
            self.assertEqual(entry["childCount"], genres[entry["title"]]["size"])
            status, one = self.get("/library/metadata/%s" % entry["ratingKey"])
            self.assertEqual((status, one["Metadata"][0]["title"]), (200, entry["title"]))
            self.assertEqual(self.get("/library/collections/%s" % entry["ratingKey"])[0], 200)
            status, kids = self.get(entry["key"])
            self.assertEqual(status, 200)
            self.assertEqual(len(kids["Metadata"]), entry["childCount"])
            for title in kids["Metadata"]:
                self.assertIn(entry["title"], [g["tag"] for g in title.get("Genre", [])])
        self.assertEqual(self.get("/library/metadata/%d" % (10 * 10 ** 14 + 999 * 10 ** 7 + 123456))[0], 404)

    def test_a_title_started_is_in_continue_watching(self):
        movies = self.sections()["Movies"]["key"]
        first = self.get("/library/sections/%s/all" % movies)[1]["Metadata"][0]
        self.service.views.timeline(first["ratingKey"], "paused", 60000, 6000000)
        self.addCleanup(self.service.views.unscrobble, first["ratingKey"])
        for path in ("/hubs/home/continueWatching", "/library/onDeck"):
            status, box = self.get(path)
            self.assertEqual((status, [m["ratingKey"] for m in box.get("Metadata", [])]), (200, [first["ratingKey"]]))
        hubs = {h["hubIdentifier"]: h for h in self.get("/hubs")[1]["Hub"]}
        self.assertEqual([m["ratingKey"] for m in hubs["home.continue"].get("Metadata", [])], [first["ratingKey"]])

    def test_search_answers_a_flat_list_as_plex_does(self):
        status, box = self.get("/search?query=heat")
        self.assertEqual((status, [m["title"] for m in box.get("Metadata", [])]), (200, ["Heat"]))
        self.assertNotIn("Hub", box)
        self.assertEqual(box["totalSize"], len(box["Metadata"]))   # what Plex sends: no hidden pages
        self.assertEqual([m["title"] for m in self.get("/search?query=lost")[1].get("Metadata", [])], ["Lost"])
        self.assertEqual(self.get("/search?query=lost", "movies")[1].get("Metadata", []), [])   # the grant still decides

    def test_two_libraries_and_grants_go_by_kind(self):
        everything = self.sections()
        self.assertEqual(list(everything), ["Movies", "TV Shows"])
        self.assertEqual(list(self.sections("movies")), ["Movies"])
        drama = everything["TV Shows"]["key"]
        self.assertEqual(self.get("/library/sections/%s/all" % drama, "movies")[0], 404)
        status, box = self.get("/library/sections/%s/all" % drama)
        self.assertEqual((status, [m["title"] for m in box["Metadata"]]), (200, ["Breaking Bad", "Lost"]))
        self.assertEqual(self.get("/library/sections/1/all")[0], 404)   # the control libraries are not ours
        action = everything["Movies"]["key"]
        status, box = self.get("/library/sections/%s/search?query=heat" % action)
        self.assertEqual([m["title"] for m in box["Metadata"]], ["Heat"])
        provider = self.get("/media/providers", "movies")[1]["MediaProvider"][0]["Feature"][0]["Directory"]
        self.assertEqual([d.get("title") for d in provider], ["Home", "Movies"])

    def test_home_recently_added_opens_across_libraries(self):
        hubs = self.get("/hubs")[1]["Hub"]
        self.assertEqual(hubs[1]["key"], "/hubs/home/recentlyAdded?type=1")
        status, box = self.get("/hubs/home/recentlyAdded?type=1&X-Plex-Container-Start=0&X-Plex-Container-Size=2")
        self.assertEqual(([m["title"] for m in box["Metadata"]], box["totalSize"]), (["Amélie", "Up"], 3))
        self.assertEqual(self.get("/hubs/home/recentlyAdded?type=2", "movies")[1]["size"], 0)

    def titles(self, path, token="good"):
        status, box = self.get(path, token)
        self.assertEqual(status, 200, box)
        return [m["title"] for m in box.get("Metadata") or []]

    def test_section_menu_lists_answer(self):
        everything = self.sections()
        action, drama = everything["Movies"]["key"], everything["TV Shows"]["key"]
        base = "/library/sections/%s/" % action
        self.assertEqual(self.titles(base + "recentlyAdded"), ["Amélie", "Up", "Heat"])
        self.assertEqual(self.titles(base + "newest"), ["Up", "Amélie", "Heat"])
        self.assertEqual(self.titles(base + "unwatched"), ["Amélie", "Heat", "Up"])
        genres = self.get(base + "genre")[1]["Directory"]   # the provider's genres and the groups
        self.assertEqual([g["title"] for g in genres], ["Action", "Animation", "Comedy", "Family"])
        self.assertEqual(self.titles(base + "genre/" + genres[0]["key"]), ["Heat", "Up"])
        self.assertEqual([d["title"] for d in self.get(base + "year")[1]["Directory"]], ["2009", "2001", "1995"])
        self.assertEqual(self.titles(base + "year/1995"), ["Heat"])
        self.assertEqual([(d["key"], d["size"]) for d in self.get(base + "firstCharacter")[1]["Directory"]],
                         [("A", 1), ("H", 1), ("U", 1)])
        self.assertEqual(self.titles(base + "firstCharacter/U"), ["Up"])
        self.assertEqual(self.get("/library/sections/%s/recentlyAdded" % drama, "movies")[0], 404)

    def test_include_meta_reaches_the_library(self):
        action = self.sections()["Movies"]["key"]
        box = self.get("/library/sections/%s/all?includeMeta=1&includeAdvanced=1&X-Plex-Container-Start=0"
                       "&X-Plex-Container-Size=0" % action)[1]
        self.assertEqual(box["Meta"]["Type"][0]["Filter"][0]["filter"], "genre")
        self.assertNotIn("Meta", self.get("/library/sections/%s/all" % action)[1])

    def test_library_search_answers_search_results(self):
        box = self.get("/library/search?query=heat&searchTypes=movies,tv&includeMetadata=1")[1]
        self.assertEqual([r["Metadata"]["title"] for r in box["SearchResult"]], ["Heat"])
        self.assertEqual(self.get("/library/search?query=lost", "movies")[1]["SearchResult"], [])
        self.assertIn("Hub", self.get("/hubs/search?query=heat")[1])

    def test_continue_watching_and_on_deck_open_their_items(self):
        action, drama = self.sections()["Movies"]["key"], self.sections()["TV Shows"]["key"]
        heat = next(m for m in self.get("/library/sections/%s/all" % action)[1]["Metadata"] if m["title"] == "Heat")
        from tests.test_plex_library import FakeViewState
        library = self.service.library
        self.addCleanup(setattr, library, "view_state", library.view_state)
        library.view_state = FakeViewState({heat["ratingKey"]: {"viewOffset": 60000, "lastViewedAt": 5}})
        for path in ("/hubs/home/continueWatching", "/hubs/continueWatching/items", "/library/onDeck",
                     "/hubs/sections/%s/continueWatching/items" % action, "/library/sections/%s/onDeck" % action):
            self.assertEqual(self.titles(path), ["Heat"], path)
        self.assertEqual(self.titles("/hubs/sections/%s/continueWatching/items" % drama), [])
        hubs = self.get("/hubs")[1]["Hub"]
        self.assertEqual(self.titles(hubs[0]["key"]), ["Heat"])

    def test_library_recently_added_and_all(self):
        self.assertEqual(self.titles("/library/recentlyAdded"), ["Amélie", "Up", "Heat", "Lost", "Breaking Bad"])
        status, box = self.get("/library/recentlyAdded?X-Plex-Container-Start=1&X-Plex-Container-Size=2", "movies")
        self.assertEqual(([m["title"] for m in box["Metadata"]], box["totalSize"]), (["Up", "Heat"], 3))
        self.assertEqual(self.titles("/library/all?type=1"), ["Amélie", "Heat", "Up"])
        self.assertEqual(self.titles("/library/all?type=1&title=heat"), ["Heat"])
        self.assertEqual(self.titles("/library/all?type=2", "movies"), [])
        self.assertEqual(self.titles("/library/all?type=2&X-Plex-Container-Size=1"), ["Breaking Bad"])

    def test_a_4k_copy_is_its_own_title_and_keeps_its_own_view_state(self):
        from app.plexserver import library as lib
        from tests.test_plex_library import VOD
        self.vodcat.save("p2", dict(VOD, movies=VOD["movies"] + [
            {"id": "41", "name": "4K: Heat (1995)", "ext": "mkv", "groups": ["Action"], "added": 100}]))
        library = self.service.library
        library.refresh()
        try:
            heat, uhd = (str(lib.stable_id(lib.NS_MOVIE, "p2", "m", i)) for i in ("3", "41"))
            status, box = self.get("/library/metadata/%s" % uhd)
            self.assertEqual((status, box["Metadata"][0]["ratingKey"], box["Metadata"][0]["title"]),
                             (200, uhd, "Heat (4K)"))
            part = lib.stable_id(lib.NS_PART, "p2", "m", "41")
            self.assertEqual([m["Part"][0]["id"] for m in box["Metadata"][0]["Media"]], [part])
            self.assertEqual(self.service.library.part(part)["item_id"], "41")
            self.get("/:/timeline?ratingKey=%s&key=%%2Flibrary%%2Fmetadata%%2F%s&state=paused&time=60000"
                     "&duration=6000000" % (uhd, uhd))
            self.assertEqual(self.service.views.get(uhd)["viewOffset"], 60000)   # its own resume point
            self.assertFalse(self.service.views.get(heat))
        finally:
            self.service.views.unscrobble(uhd)
            self.vodcat.save("p2", VOD)
            library.refresh()

    def test_tv_rows_list_only_shows(self):
        base = "/library/sections/%s/" % self.sections()["TV Shows"]["key"]
        for view in ("recentlyAdded", "newest", "unwatched"):
            box = self.get(base + view)[1]
            self.assertEqual({m["type"] for m in box["Metadata"]}, {"show"}, view)
        hubs = self.get("/hubs/sections/%s" % self.sections()["TV Shows"]["key"])[1]["Hub"]
        self.assertTrue(all(m["type"] in ("show", "episode") for h in hubs for m in h.get("Metadata") or []))

    def test_decision_names_the_titles_library(self):
        action = self.sections()["Movies"]["key"]
        heat = next(m for m in self.get("/library/sections/%s/all" % action)[1]["Metadata"] if m["title"] == "Heat")
        path = urllib.parse.quote("/library/metadata/%s" % heat["ratingKey"], safe="")
        box = self.get("/video/:/transcode/universal/decision?path=%s" % path)[1]
        self.assertEqual((box["librarySectionID"], box["librarySectionTitle"]), (int(action), "Movies"))

    def test_plex_pictures_pass_the_photo_transcoder_and_nothing_else(self):
        fetched = []
        saved = self.service.fetch_image
        self.service.fetch_image = lambda url: (fetched.append(url), (b"img", "image/jpeg"))[1]
        try:
            cast = "https://metadata-static.plex.tv/a/people/x.jpg"
            status, _body = self.get("/photo/:/transcode?width=100&url=%s" % urllib.parse.quote(cast, safe=""))
            self.assertEqual((status, fetched), (200, [cast]))
            for bad in ("http://metadata-static.plex.tv/a.jpg", "https://evil.example/a.jpg",
                        "https://metadata-static.plex.tv.evil.example/a.jpg"):
                self.assertEqual(self.get("/photo/:/transcode?url=%s" % urllib.parse.quote(bad, safe=""))[0], 404)
            self.assertEqual(fetched, [cast])
        finally:
            self.service.fetch_image = saved

    def test_status_lists_libraries_and_details(self):
        status = self.service.status()
        self.assertTrue(status["connected"])
        self.assertEqual([(s["title"], s["type"], s["count"]) for s in status["sections"]],
                         [("Movies", "movie", 3), ("TV Shows", "show", 2)])
        self.assertEqual(status["metadata"]["total"], 5)
        self.assertEqual(status["metadata"]["running"], False)
        self.assertTrue(status["sections_ok"])


class LifecycleTest(unittest.TestCase):
    def test_waits_for_a_claim_then_follows_the_switch(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        cfg = {"plex": {"enabled": True, "port": free_port(), "identity_dir": root, "identity_url": ""}}
        service = plexserver.PlexService(lambda: cfg, root, host="127.0.0.1")
        self.addCleanup(service.stop)
        service.reconcile()
        self.assertFalse(service.status()["running"])
        self.assertIn("Preferences.xml", service.status()["identity_error"])
        write_identity(root)
        service.reconcile()
        self.assertTrue(service.status()["running"])
        cfg["plex"]["enabled"] = False
        service.reconcile()
        self.assertFalse(service.status()["running"])
        self.assertEqual(service.reason, "switched off in Settings")

    def test_listener_runs_for_live_alone_when_vod_is_off(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        write_identity(root)
        cfg = {"plex": {"enabled": False, "live_enabled": True, "port": free_port(),
                        "identity_dir": root, "identity_url": ""}}
        service = plexserver.PlexService(lambda: cfg, root, host="127.0.0.1")
        self.addCleanup(service.stop)
        service.reconcile()
        self.assertTrue(service.status()["running"])   # live alone runs the listener
        cfg["plex"]["live_enabled"] = False
        service.reconcile()
        self.assertFalse(service.status()["running"])
        self.assertEqual(service.reason, "switched off in Settings")

    def test_hint_to_start_the_plex_container(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        cfg = {"plex": {"enabled": True, "port": free_port(), "identity_dir": root, "identity_url": ""}}
        service = plexserver.PlexService(lambda: cfg, root, host="127.0.0.1")
        status = service.status()   # no identity in the folder, no URL: the container is not there
        self.assertIs(status["sidecar_reachable"], False)
        self.assertEqual(status["sidecar_hint"],
                         "Start the Plex container: set PLEX=1 in .env and run docker compose up -d")
        cfg["plex"]["identity_url"] = "http://127.0.0.1:%d" % free_port()   # nothing listens there
        service._sidecar = (None, 0.0)
        self.assertIn("sidecar_hint", service.status())
        cfg["plex"]["identity_url"] = ""
        self.addCleanup(service.stop)
        write_identity(root)
        service.reconcile()
        service._sidecar = (None, 0.0)
        status = service.status()   # the folder has an identity, no URL to ask: no hint
        self.assertIsNone(status["sidecar_reachable"])
        self.assertNotIn("sidecar_hint", status)

    def test_switched_off_stops_serving_at_once(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        write_identity(root)
        port = free_port()
        cfg = {"plex": {"enabled": True, "port": port, "identity_dir": root, "identity_url": ""}}
        service = plexserver.PlexService(lambda: cfg, root, host="127.0.0.1")
        self.addCleanup(service.stop)
        service.start()
        deadline = time.monotonic() + 5
        while not service.status()["running"] and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(service.status()["running"])
        cfg["plex"]["enabled"] = False
        service.on_config({}, cfg)   # what a Settings save does
        deadline, refused = time.monotonic() + 3, False
        while not refused and time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                time.sleep(0.05)
            except OSError:
                refused = True
        self.assertTrue(refused)   # the listener is closed within a moment: the Plex apps lose Coax at once
        self.assertFalse(service.status()["running"])

    def test_switch_off_and_disconnect_end_the_plays_already_running(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        write_identity(root)
        cfg = {"plex": {"enabled": True, "port": free_port(), "identity_dir": root, "identity_url": ""}}
        stopped = []

        class Recorder:
            def __init__(self, name):
                self.name = name

            def stop_viewer(self, viewer):
                stopped.append((self.name, viewer))

            def stop_all(self):
                pass

        service = plexserver.PlexService(lambda: cfg, root, plays=Recorder("play"), host="127.0.0.1")
        service.transcoder = Recorder("conversion")
        self.addCleanup(service.stop)
        service.reconcile()
        self.assertTrue(service.status()["running"])
        service._viewers.add("10.0.0.5")   # what a part request or a playing timeline notes
        cfg["plex"]["enabled"] = False
        service.reconcile()
        self.assertEqual(sorted(stopped), [("conversion", "10.0.0.5"), ("play", "10.0.0.5")])
        del stopped[:]
        service.reconcile()   # already closed: nothing to end again
        self.assertEqual(stopped, [])
        cfg["plex"]["enabled"] = True
        service.reconcile()
        service._viewers.add("10.0.0.6")
        service._disconnected()
        self.assertEqual(sorted(stopped), [("conversion", "10.0.0.6"), ("play", "10.0.0.6")])


if __name__ == "__main__":
    unittest.main()
