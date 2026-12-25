"""The separate audio and subtitle tracks of a direct HLS channel, read through coax (app/renditions.py)."""

import base64
import http.server
import re
import threading
import unittest
import urllib.parse
from unittest import mock

from app import auth, clientapi, renditions
from app.providers import net
from tests.test_client_api import ClientApiCase, PvrCase, remote
from tests.test_hdhomerun import BridgeHlsCase

ORIGIN = ("fc", "http://a/main.m3u8")
LOGIN = "some.user/some.pass"   # with dots: the random letters of a `t=` can spell "some", never "some."
KEY = base64.b64encode(b"k" * 32).decode()
MASTER = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="English",LANGUAGE="en",URI="audio/en.m3u8"\n'
          '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",URI="/moved/subs.m3u8"\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="aac"\nv.m3u8\n')
AUDIO = ('#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:7\n'
         '#EXT-X-DATERANGE:ID="1",X-ASSET-URI="http://src/{0}/ad.m3u8"\n#EXT-X-PRELOAD-HINT:TYPE=PART,URI="{0}.mp4"\n'
         '#EXT-X-KEY:METHOD=AES-128,URI="k.key",IV=0x01\n#EXT-X-MAP:URI="init.mp4",BYTERANGE="4@0"\n'
         '#EXTINF:6.0,{0}\n#EXT-X-BYTERANGE:3@2\n7.m4s\n#EXTINF:6.0,\n8.m4s?u=1\n').format(LOGIN)
FILES = {"/%s/main.m3u8" % LOGIN: MASTER, "/%s/audio/en.m3u8" % LOGIN: AUDIO,
         "/%s/s/subs.m3u8" % LOGIN: "#EXTM3U\n#EXTINF:6,\n1.vtt\n", "/%s/s/1.vtt" % LOGIN: "WEBVTT",
         "/%s/audio/7.m4s" % LOGIN: "0123456789", "/%s/audio/8.m4s" % LOGIN: "EIGHT",
         "/%s/audio/init.mp4" % LOGIN: "INIT", "/%s/audio/k.key" % LOGIN: "K" * 16}


class Source(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        moved = {"/moved/subs.m3u8": "/%s/s/subs.m3u8" % LOGIN, "/moved/main.m3u8": "/%s/main.m3u8" % LOGIN}.get(path)
        if moved:
            self.send_response(302)
            self.send_header("Location", moved)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        body, part = FILES.get(path), re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range") or "")
        if body is None:
            return self.send_error(404)
        data = body.encode()
        self.send_response(206 if part else 200)
        if part:
            self.send_header("Content-Range", "bytes %s-%s/%d" % (part[1], part[2], len(data)))
            data = data[int(part[1]):int(part[2]) + 1]
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class RelayTests(ClientApiCase, BridgeHlsCase, PvrCase):
    def setUp(self):
        super().setUp()
        source = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Source)
        threading.Thread(target=source.serve_forever, daemon=True).start()
        self.addCleanup(source.server_close)
        self.addCleanup(source.shutdown)
        self.source = "http://127.0.0.1:%d/%s/main.m3u8" % (source.server_port, LOGIN)

        def mutate(cfg):
            next(c for c in cfg["channels"] if c["uuid"] == "u1")["streams"][0]["url"] = self.source
        self.store.update(mutate)
        self.state["behind"] = 0.0
        login = self.login()[1]
        self.query = "?t=" + clientapi.mint(self.app.identity["key"], login["device_id"], "u1")

    def get(self, path, headers=None):
        status, body, answered = self.request("GET", path, headers=headers)
        return status, body.decode() if isinstance(body, bytes) else body, answered

    def tracks(self):
        status, master, _ = self.get("/stream/u1.m3u8" + self.query)
        self.assertEqual(status, 200)
        self.assertNotIn("some.", master)
        return re.findall(r'(?<=URI=")[^"]*', master)

    def test_a_track_plays_with_the_t_alone_and_names_no_login(self):
        with remote():
            audio, subs = self.tracks()
            status, text, _ = self.get(audio)
            self.assertEqual(status, 200)
            for hidden in ("some.", "DATERANGE", "PRELOAD", "127.0.0.1"):
                self.assertNotIn(hidden, text)
            self.assertIn("#EXT-X-MEDIA-SEQUENCE:7", text)
            self.assertEqual(self.get(audio)[1], text)   # a segment keeps its address
            found = [urllib.parse.urljoin(audio, a) for a in re.findall(r'(?<=URI=")[^"]*|^[^#].*', text, re.M)]
            self.assertEqual([self.get(a)[:2] for a in found],
                             [(200, "K" * 16), (200, "INIT"), (200, "0123456789"), (200, "EIGHT")])
            self.assertTrue(found[2].partition("?")[0].endswith(".m4s"))
            status, text, answered = self.get(found[2], {"Range": "bytes=2-4"})
            self.assertEqual((status, text, answered.headers["Content-Range"]), (206, "234", "bytes 2-4/10"))
            self.assertEqual(answered.headers["Content-Type"], "video/mp4")   # never the source's
            text = self.get(subs)[1]   # it moved: its files are beside where it is now
            self.assertEqual(self.get(urllib.parse.urljoin(subs, text.splitlines()[-1]))[:2], (200, "WEBVTT"))

    def test_an_admin_in_a_browser_away_from_home(self):
        cookie = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create("Keith"))}
        with remote():
            status, master, _ = self.get("/stream/u1.m3u8", cookie)
            self.assertEqual(status, 200)
            self.assertNotIn("some.", master)
            self.assertEqual(self.get(re.search(r'(?<=URI=")[^"]*', master)[0], cookie)[0], 200)

    def test_a_master_that_moved(self):
        def mutate(cfg):
            next(c for c in cfg["channels"] if c["uuid"] == "u1")["streams"][0]["url"] = \
                self.source.replace("/%s/" % LOGIN, "/moved/")
        self.store.update(mutate)
        with remote():
            self.assertEqual(self.get(self.tracks()[0])[0], 200)

    def test_only_with_the_channels_token_and_only_what_it_lists(self):
        with remote():
            audio = self.tracks()[0]
            path = audio.partition("?")[0]
            self.assertEqual(self.get(path)[0], 401)
            self.assertEqual(self.get(audio.replace("u1", "u2"))[0], 401)
            self.assertEqual(self.get("/stream/u1/media/%s.ts%s" % ("0" * 32, self.query))[0], 404)
            self.assertIsNone(self.app.renditions.url("u2", path.rpartition("/")[2]))

    def test_a_restart_does_not_end_a_track(self):
        with remote():
            audio = self.tracks()[0]
            self.app.renditions = renditions.Names(self.app.identity["key"])
            self.app._hls_subs_cache = {}
            self.assertEqual(self.get(audio)[0], 200)

    def test_a_reorder_leaves_what_plays_alone(self):
        """The old main stream's names are still read as its provider's, by its route and what it may name."""
        with remote():
            audio = self.tracks()[0]

            def mutate(cfg):
                cfg["providers"].append({"id": "p9", "name": "Far", "type": "m3u", "m3u_url": "http://far.example/x",
                                         "lines": [{"id": "l9"}]})
                next(c for c in cfg["channels"] if c["uuid"] == "u1")["streams"].insert(0, {
                    "provider": "p9", "stream_id": "y", "format": "hls", "url": "http://far.example/m.m3u8"})
            self.store.update(mutate)
            with mock.patch.object(net, "send", side_effect=net.send) as sent:
                status, text, _ = self.get(audio)
                self.assertEqual(status, 200)
                self.assertEqual(self.get(urllib.parse.urljoin(audio, text.splitlines()[-1]))[0], 200)
            self.assertEqual({c.args[2]["id"] for c in sent.call_args_list}, {"fc"})

    def test_a_track_waits_for_the_engine_to_serve(self):
        states = [{}, {"behind": None}, {"behind": 0.0}]
        self.hub.loop_state = lambda *a: states.pop(0) if len(states) > 1 else states[0]
        with remote(), mock.patch("app.server.time.sleep") as slept:
            self.assertIn("#EXTINF", self.get(self.tracks()[0])[1])
        self.assertGreaterEqual(slept.call_count, 1)

    def test_the_tracks_are_those_of_the_session_the_engine_plays(self):
        """Another session at the source can count its breaks from another start: the count is moved to the video's."""
        self.session.cur_key = ("fc", "x")
        self.state["mst"] = [['#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="E",URI="audio/en.m3u8"'], self.source, 4]
        with remote():
            with mock.patch("app.server.Handler._upstream_media_lines", side_effect=AssertionError("read again")):
                audio, = self.tracks()
            self.assertIn("\n#EXT-X-DISCONTINUITY-SEQUENCE:4\n", self.get(audio)[1])
            self.session.cur_key = ("fc", "backup")     # its tracks are not the main stream's
            self.assertEqual(len(self.tracks()), 2)

    def test_a_head_reads_nothing(self):
        with remote():
            audio = self.tracks()[0]
            with mock.patch.object(renditions, "read", side_effect=AssertionError("read")):
                status, _, answered = self.request("HEAD", audio)
            self.assertEqual((status, answered.headers["Content-Type"]), (200, "application/vnd.apple.mpegurl"))

    def test_an_error_names_no_address(self):
        with remote():
            audio = self.tracks()[0]
            for files, status in (({}, 404), ({"/%s/audio/en.m3u8" % LOGIN: "<html>"}, 502),
                                  ({"/%s/audio/en.m3u8" % LOGIN: "#EXTM3U\nhttp://[%s\n" % LOGIN}, 502)):
                with mock.patch.dict(FILES, files, clear=True), self.assertLogs("coax", "WARNING") as logs:
                    got, body, _ = self.get(audio)
                self.assertEqual(got, status)
                self.assertNotIn("some.", str(body) + str(logs.output))


class ReadTests(unittest.TestCase):
    """A provider on the internet cannot have coax read an address at home."""

    def read(self, url, source, answers=(), dns=None, proxies=None):
        def lookup(host, *a, **k):
            return [(0, 0, 0, "", (ip, 0)) for ip in (dns or {}).get(host, "93.184.215.14").split()]
        sent = []

        def send(method, address, provider, **k):
            sent.append(address)
            where = dict(answers).get(address)
            resp = mock.Mock(is_redirect=bool(where), status_code=302 if where else 200,
                             headers={"Location": where} if where else {}, spec=["is_redirect", "status_code", "headers",
                                                                                 "iter_content", "close"])
            resp.iter_content.return_value = [b"x"]
            return resp
        with mock.patch.object(net, "send", send), mock.patch.object(net, "proxies_for", return_value=proxies), \
                mock.patch("socket.getaddrinfo", side_effect=lookup) as asked:
            try:
                renditions.read({"id": "p"}, url, source, 10)
                return "read", sent, asked.call_count
            except renditions.RenditionError:
                return "refused", sent, asked.call_count

    def test_an_address_at_home(self):
        far = "http://panel.example/m.m3u8"
        for url in ("http://127.0.0.1:7780/api/config", "http://192.168.1.5/x", "http://[::1]/x", "http://localhost/x",
                    "http://[::ffff:10.0.0.1]/x", "http://169.254.169.254/x", "http://home.example/x", "http://none.example/x",
                    "file:///etc/passwd", "http://[::127.0.0.1]/x", "http://[64:ff9b::7f00:1]/x", "http://[2002:7f00:1::]/x",
                    "http://127.0.0.1:7780\\@panel.example/../api/config", "http://127.0.0.%31:7780/x", "http://127.1/x",
                    "http://2130706433/x", "http://panel.example@127.0.0.1/x", "http://127.0.0.1#@panel.example/x"):
            self.assertEqual(self.read(url, far, dns={"home.example": "93.184.215.14 10.0.0.2",
                                                          "none.example": ""})[:2], ("refused", []), url)
        self.assertEqual(self.read("http://cdn.example/a", far)[0], "read")
        self.assertEqual(self.read("http://cdn.example/a", far, {"http://cdn.example/a": "http://127.0.0.1/"})[:2],
                         ("refused", ["http://cdn.example/a"]))
        both = {"panel.example": "93.184.215.14 10.0.0.1"}   # one address at home does not make a provider's name trusted
        self.assertEqual(self.read("http://127.0.0.1:7780/api/config", far, dns=both)[:2], ("refused", []))
        self.assertEqual(self.read("http://[2606:4700::1111]/a", far)[0], "read")
        self.assertEqual(self.read("http://192.168.1.60:8765/a", "http://192.168.1.60:8765/m.m3u8")[0], "read")

    def test_over_a_proxy_no_name_is_looked_up_here(self):
        far, proxy = "http://panel.example/m.m3u8", {"http": "socks5h://vpn:1080"}
        self.assertEqual(self.read("http://cdn.example/a", far, proxies=proxy), ("read", ["http://cdn.example/a"], 0))
        for url in ("http://10.0.0.1/a", "http://2130706433/a", "http://localhost/a"):
            self.assertEqual(self.read(url, far, proxies=proxy)[0], "refused", url)

    def test_a_redirect_loop_ends(self):
        self.assertEqual(self.read("http://a.example/", "http://a.example/", {"http://a.example/": "/"})[0], "refused")


class NamesTests(unittest.TestCase):
    def test_a_name_unused_for_long_is_forgotten(self):
        names = renditions.Names(KEY)
        with mock.patch("app.renditions.time.monotonic", return_value=100.0) as now:
            old = names.name("u1", "http://a/1.ts", ORIGIN)
            now.return_value += renditions.KEEP + 1
            new = names.name("u1", "http://a/2.ts", ORIGIN)
        self.assertIsNone(names.url("u1", old))
        self.assertEqual(names.url("u1", new), ("http://a/2.ts", ORIGIN))

    def listed(self, names, name, first, count, behind, end=""):
        text = "#EXTM3U\n" + ("#EXT-X-MEDIA-SEQUENCE:%d\n" % first if first else "") + "".join("#EXTINF:6.0,\n%d.ts\n" % n for n in
                                                                         range(first, first + count)) + end
        out = names.playlist("u1", name, text, "http://a/x.m3u8", ORIGIN, "", behind)
        self.assertEqual("ENDLIST" in out, bool(end) and out.count("#EXTINF") == count)
        return first + out.count("#EXTINF") - 1

    def test_a_track_is_held_back_with_the_video(self):
        names = renditions.Names(KEY)
        name = names.name("u1", "http://a/x.m3u8", ORIGIN, "m3u8")
        self.assertEqual(self.listed(names, name, 1, 10, None), 3)    # nothing served yet
        self.assertEqual(self.listed(names, name, 1, 10, 36.0, "#EXT-X-ENDLIST\n"), 4)
        self.assertEqual(self.listed(names, name, 1, 10, 26.0), 6)    # by whole segments, the nearest
        self.assertEqual(self.listed(names, name, 2, 10, 40.0), 6)    # nothing given is taken back
        names.name("u1", "http://a/x.m3u8", ORIGIN, "m3u8")           # the master is asked for again
        self.assertEqual(self.listed(names, name, 2, 10, 60.0), 6)
        self.assertEqual(self.listed(names, name, 1, 4, 0.0), 4)      # the source started over
        self.assertEqual(self.listed(names, name, 1, 300, None), 292)   # a long playlist: near where the engine joins
        self.assertEqual(self.listed(names, name, 5, 6, 0.0, "#EXT-X-ENDLIST\n"), 10)
        self.assertEqual(self.listed(names, name, 500, 2, 60.0), 501)
        name = names.name("u1", "http://a/y.m3u8", ORIGIN, "m3u8")    # without numbers one low figure is not for good
        self.assertEqual([self.listed(names, name, 0, 10, b) for b in (36.0, 0.0, 36.0)], [3, 9, 3])

    def test_the_break_count_is_moved_to_the_videos(self):
        names = renditions.Names(KEY)
        for shift, listed in ((0, "3"), (4, "7"), (-3, "0")):
            line, = names.tracks("u1", ['#EXT-X-MEDIA:TYPE=AUDIO,URI="http://a/x.m3u8"'], ORIGIN, shift=shift)
            text = names.playlist("u1", re.search(r"media/([^\"]*)", line)[1], "#EXTM3U\n#EXT-X-DISCONTINUITY-SEQUENCE:3\n"
                                  "#EXTINF:6,\n1.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:6,\n2.ts\n", "http://a/x.m3u8", ORIGIN)
            self.assertEqual(re.findall(r"SEQUENCE:(.*)", text), [listed])
            self.assertEqual((text.splitlines()[0], text.count("#EXTM3U"), text.count("DISCONTINUITY\n")), ("#EXTM3U", 1, 1))

    def test_a_line_that_says_no_key_is_left_out_when_there_is_none(self):
        # Kodi took it in the subtitles for the audio too, and played no sound after a break.
        names, none, key = renditions.Names(KEY), "#EXT-X-KEY:METHOD=NONE\n#EXTINF:6,\n1.ts\n", '#EXT-X-KEY:METHOD=AES-128,URI="k"\n'
        self.assertNotIn("-KEY", names.playlist("u1", "x.m3u8", "#EXTM3U\n" + none, "http://a/", ORIGIN))
        self.assertIn("METHOD=NONE", names.playlist("u1", "x.m3u8", "#EXTM3U\n" + key + "#EXTINF:6,\n0.ts\n" + none, "http://a/", ORIGIN))

    def test_the_track_starts_at_the_same_break_as_the_video(self):
        # Kodi 21 crashed when the shorter audio playlist had dropped a break the video's still listed.
        names = renditions.Names(KEY)
        name = names.name("u1", "http://a/x.m3u8", ORIGIN, "m3u8")
        text = ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-MEDIA-SEQUENCE:50\n#EXT-X-DISCONTINUITY-SEQUENCE:4\n#EXT-X-KEY:METHOD=AES-128,URI=\"k\"\n"
                "#EXT-X-PROGRAM-DATE-TIME:2026-12-23T15:18:24.801Z\n#EXTINF:6,\n0.ts\n#EXTINF:6,\n1.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:6,\n2.ts\n#EXTINF:6,\n3.ts\n")

        def shape(start):
            text_ = names.playlist("u1", name, text, "http://a/x.m3u8", ORIGIN, "", 0.0, start)
            return "".join({"#EXT-X-DISCONTINUITY": "|"}.get(line, "." if line[0] != "#" else "k" if "-KEY" in line else "")
                           for line in text_.splitlines()), re.findall(r"SEQUENCE:(\d+)", text_)
        self.assertNotIn("DATE", names.playlist("u1", name, text, "http://a/x.m3u8", ORIGIN))   # the video has none
        self.assertEqual(shape(None), ("k..|..", ["4", "50"]))
        self.assertEqual(shape(4), ("k..|..", ["4", "50"]))
        self.assertEqual(shape(2), ("k||..|..", ["2", "50"]))   # the video still lists two breaks more; the key before them
        self.assertEqual(shape(0), ("k||||..|..", ["0", "50"]))
        self.assertEqual(shape(5), ("k..", ["5", "52"]))        # the video starts after the track's first break
        self.assertEqual(shape(9), ("k..|..", ["4", "50"]))     # nothing in common: as it is

    def test_the_track_never_enters_a_section_before_the_video(self):
        names, text = renditions.Names(KEY), "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:5\n#EXTINF:6,\n0.ts\n#EXTINF:6,\n1.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:6,\n2.ts\n"
        for end, count in ((0, 2), (1, 3), (None, 3)):
            self.assertEqual(names.playlist("u1", "x.m3u8", text, "http://a/", ORIGIN, "", 0.0, 0, end).count(".ts"), count)

    def test_a_key_that_is_not_an_address_is_refused(self):
        with self.assertRaises(renditions.RenditionError):
            renditions.Names(KEY).playlist("u1", "x.m3u8", '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x"\n', "http://a/", ORIGIN)

    def test_an_attribute_that_is_not_known_is_left_out(self):
        line = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="A, B",X-ALT="http://h/user/pass",URI=http://h/user/pass/a.m3u8'
        self.assertRegex(renditions.Names(KEY).tracks("u1", [line], ORIGIN)[0],
                         r'^#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="A, B",URI="/stream/u1/media/[0-9a-f]{32}\.m3u8"$')


if __name__ == "__main__":
    unittest.main()
