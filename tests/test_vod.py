"""Video on demand: names, the Stream Files and DVR labels, and the passthrough proxy's one-connection rule."""

import http.client
import os
import random
import re
import shutil
import socket
import subprocess
import ssl
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app import hub as hubmod
from app import vod as vodlib
from app import vodproxy
from app.providers import vod as vodcat
from tests.fixtures.hub.support import channel, config, fake_stream_url, provider

SIZE = 12 * 1024 * 1024
DATA = random.Random(7).randbytes(SIZE)
OTHER = random.Random(8).randbytes(SIZE - 300_000)   # title 43: other bytes, another size


def data_for(path):
    return OTHER if path.endswith("/43.mkv") else DATA


class FakePanel(ThreadingHTTPServer):
    """An Xtream panel: /movie/... redirects to a CDN path that serves DATA with ranges. Counts open CDN
    connections; with `strict`, a second one at once answers 509 like a one-connection line."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), PanelHandler)
        self.lock = threading.Lock()
        self.open = 0
        self.max_open = 0
        self.conns = set()          # sockets of the connections counted in `open`
        self.requests = []
        self.strict = True
        self.busy_next = 0          # answer this many requests with 509 first
        self.header_delay = 0       # seconds before answering (a slow panel)
        self.ignore_range = False   # answer 200 with the whole file, whatever the Range
        self.close_header = False   # answer with Connection: close
        self.stall_for = 0          # stop sending this long after the first bytes...
        self.stall_count = None     # ...only for this many requests (None: all of them)
        self.empty_after = None     # after this many requests, answer 206 with an empty body
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server_address[1]

    def live(self):
        """Connections the client has not closed. A handler notices a close only at its next write, maybe after the
        next connection has arrived; a real panel has seen the close by then."""
        return sum(1 for c in self.conns if not peer_closed(c))


def peer_closed(sock):
    try:
        return sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
    except BlockingIOError:
        return False
    except OSError:
        return True


class PanelHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        srv = self.server
        if self.path.startswith("/movie/") or self.path.startswith("/series/"):
            self.send_response(302)
            self.send_header("Location", "/cdn/" + self.path.rsplit("/", 1)[-1])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        time.sleep(srv.header_delay)
        with srv.lock:
            srv.requests.append(self.headers.get("Range"))
            if srv.busy_next:
                srv.busy_next -= 1
                busy = True
            else:
                busy = srv.strict and srv.live() >= 1
            if not busy:
                srv.open += 1
                srv.conns.add(self.connection)
                srv.max_open = max(srv.max_open, srv.live())
        if busy:
            self.send_response(509)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = data_for(self.path)
        size = len(data)
        try:
            match = None if srv.ignore_range else re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
            if match and not match.group(1):
                self.send_response(500)   # like a real CDN: no "last N bytes" ranges
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if match:
                start = int(match.group(1))
                end = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
                self.send_response(206)
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            else:
                start, end = 0, size - 1
                self.send_response(200)
            self.send_header("Content-Type", "video/x-matroska")
            if srv.empty_after is not None and len(srv.requests) > srv.empty_after:
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_header("Content-Length", str(end - start + 1))
            if srv.close_header:
                self.send_header("Connection", "close")
            self.end_headers()
            pos = start
            if srv.stall_for and srv.stall_count != 0:   # enough for the first chunk to reach the player, then nothing
                if srv.stall_count:
                    srv.stall_count -= 1
                pos = min(start + 300 * 1024, end + 1)
                self.wfile.write(data[start:pos])
                self.wfile.flush()
                time.sleep(srv.stall_for)
            while pos <= end:
                n = min(64 * 1024, end - pos + 1)
                self.wfile.write(data[pos:pos + n])
                pos += n
                time.sleep(0.002)
        except OSError:
            pass
        finally:
            self.close_connection = True
            with srv.lock:
                srv.open -= 1
                srv.conns.discard(self.connection)


class StalledPlayer:
    """A request handler whose player stopped reading: the first write of the body blocks until `release`."""

    client_address = ("10.0.0.7", 1)
    command = "GET"
    headers = {"Range": "bytes=0-"}

    def __init__(self):
        self.writing, self.release = threading.Event(), threading.Event()
        self.wfile = self

    def write(self, _data):
        self.writing.set()
        self.release.wait(30)

    def send_response(self, *a):
        pass

    def send_header(self, *a):
        pass

    def end_headers(self):
        pass

    def send_error(self, *a):
        pass


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, plays):
        super().__init__(("127.0.0.1", 0), ProxyHandler)
        self.plays = plays
        threading.Thread(target=self.serve_forever, daemon=True).start()


class ProxyHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        m = re.match(r"^/vod/([^/]+)/(m|e)/([A-Za-z0-9_-]+)\.(\w+)$", self.path)
        self.server.plays.serve(self, *m.groups())

    do_HEAD = do_GET


def get(port, path, rng=None, read=None):
    """GET through the proxy: (status, body read, connection still open for more)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    conn.request("GET", path, headers={"Range": rng} if rng else {})
    resp = conn.getresponse()
    body = resp.read(read) if read else resp.read()
    return resp.status, body, conn, resp


class ProxyTests(unittest.TestCase):
    def setUp(self):
        saved = {name: value for name, value in vars(vodproxy).items() if name.isupper()}
        self.addCleanup(lambda: [setattr(vodproxy, name, value) for name, value in saved.items()])
        vodproxy.LINGER = 0.5
        vodproxy.HEAD = 64 * 1024        # small reaches, so a seek of a few MB in this 12 MB file is a real seek
        vodproxy.AHEAD_MIN = vodproxy.AHEAD_MAX = 256 * 1024
        vodproxy.JOIN = 256 * 1024
        vodproxy.BEHIND = 64 * 1024
        vodproxy.KEEP = 4 * 1024 * 1024
        vodproxy.PROBE_PIECE = 512 * 1024
        vodproxy.RETRY_FOR = 4.0
        vodproxy.STRAY_WAIT = 0.2
        vodproxy.SMALL_SLICE, vodproxy.BIG_SLICE = 1.0, 4.0
        vodproxy.PIECE_HOLD = 48 * 1024 * 1024
        vodproxy.PLAY_HOLD, vodproxy.STALE_READ = 128 * 1024 * 1024, 5.0
        vodproxy.PROBE = 32 * 1024 * 1024
        vodproxy.LINGER_READING = 2.0
        self.panel = FakePanel()
        self.cfg = config([provider("p1", 1)], [channel(1, [("p1", "s1")])])
        self.cfg["providers"][0]["server"] = self.panel.url
        self.hub = hubmod.Hub(lambda: self.cfg, stream_url=fake_stream_url)
        self.plays = vodproxy.Plays(self.hub, lambda: self.cfg)
        self.proxy = ProxyServer(self.plays)
        self.port = self.proxy.server_address[1]

    def tearDown(self):
        self.proxy.shutdown()
        self.panel.shutdown()

    def wait_idle(self):
        end = time.monotonic() + 5
        while time.monotonic() < end and (self.hub.line_status()[0]["used"] or self.panel.open):
            time.sleep(0.05)

    def test_apple_tv_start_and_fast_forward_never_open_two_provider_connections(self):
        path = "/vod/p1/m/42.mkv"
        # start: the beginning, then the index at the end while the first is still open, then the main read
        status, body, c1, r1 = get(self.port, path, "bytes=0-", read=256 * 1024)
        self.assertEqual((status, body), (206, DATA[:256 * 1024]))
        status, body, c2, _ = get(self.port, path, "bytes=%d-" % (SIZE - 1016))
        self.assertEqual((status, body), (206, DATA[SIZE - 1016:]))   # from memory
        c1.close()
        status, body, c3, r3 = get(self.port, path, "bytes=5749-", read=1024 * 1024)
        self.assertEqual((status, body), (206, DATA[5749:5749 + 1024 * 1024]))
        # fast forward: a burst of seeks, three at a time open, each a fresh index read plus a jump
        results = {}

        def seek(i, offset):
            try:
                st, data, conn, _ = get(self.port, path, "bytes=%d-" % offset, read=64 * 1024)
                results[i] = (st, data, offset)
                time.sleep(0.3)
                conn.close()
            except (OSError, http.client.HTTPException):
                results[i] = None
        threads = []
        for i in range(12):
            get(self.port, path, "bytes=%d-" % (SIZE - 80000))[2].close()
            t = threading.Thread(target=seek, args=(i, 1_000_000 + i * 700_000))
            t.start()
            threads.append(t)
            time.sleep(0.12)
        for t in threads:
            t.join()
        c3.close()
        last = results[11]
        self.assertEqual(last[0], 206)
        self.assertEqual(last[1], DATA[last[2]:last[2] + 64 * 1024])
        for res in results.values():
            if res and res[0] == 206:
                self.assertEqual(res[1], DATA[res[2]:res[2] + len(res[1])])
        self.assertEqual(self.panel.max_open, 1)
        self.wait_idle()
        self.assertEqual(self.hub.line_status()[0]["used"], 0)

    def test_native_player_reading_two_pieces_side_by_side_shares_one_provider_connection(self):
        # Native Player: the beginning, the index at the end, then the file in fixed pieces, two requests open at
        # once, each next piece asked for as soon as one finishes. Each piece must not cut off the other.
        vodproxy.HEAD, vodproxy.JOIN = 256 * 1024, 1024 * 1024
        vodproxy.AHEAD_MIN = vodproxy.AHEAD_MAX = 2 * 1024 * 1024
        path = "/vod/p1/m/42.mkv"
        piece = 700_000
        status, body, conn, _ = get(self.port, path, "bytes=0-262143")
        conn.close()
        self.assertEqual((status, body), (206, DATA[:262144]))
        status, body, conn, _ = get(self.port, path, "bytes=%d-%d" % (SIZE - 11363, SIZE - 1))
        conn.close()
        self.assertEqual((status, body), (206, DATA[SIZE - 11363:]))
        starts = list(range(1_000_000, SIZE - 4 * 1024 * 1024, piece))
        expected = set(starts)
        got, lock = {}, threading.Lock()

        def reader():
            while True:
                with lock:
                    if not starts:
                        return
                    start = starts.pop(0)
                end = min(start + piece, SIZE) - 1
                try:
                    st, data, c, _ = get(self.port, path, "bytes=%d-%d" % (start, end))
                    c.close()
                    got[start] = (st, data == DATA[start:end + 1])
                except (OSError, http.client.HTTPException) as exc:
                    got[start] = (type(exc).__name__, False)
        threads = [threading.Thread(target=reader) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(set(got), expected)
        self.assertEqual(set(got.values()), {(206, True)})
        self.assertEqual(self.panel.max_open, 1)
        # a handful of provider connections (the start, the index, the pieces; one more when two pieces arrive out
        # of order), not one per piece; the same range twice is only a busy answer asked again
        self.assertLessEqual(len(set(self.panel.requests)), 5, self.panel.requests)
        status, body, conn, _ = get(self.port, path, "bytes=1000-5000")   # the beginning again: from memory
        conn.close()
        self.assertEqual((status, body), (206, DATA[1000:5001]))
        self.wait_idle()
        self.assertEqual(self.hub.line_status()[0]["used"], 0)

    def test_native_player_asking_for_far_apart_pieces_at_once_gets_every_one(self):
        # At its start Native Player asks for several pieces far apart, all at once, and asks again for any that
        # fails. Each must be read in turn over the one provider connection, none dropped for another.
        path = "/vod/p1/m/42.mkv"
        get(self.port, path, "bytes=0-0")[2].close()
        spans = [(1_000_000, 1_600_000), (4_000_000, 4_500_000), (6_000_000, 6_400_000), (7_500_000, 7_900_000)]
        got = {}

        def ask(span):   # as Native Player: asks again when turned away
            for _ in range(40):
                try:
                    st, data, c, _ = get(self.port, path, "bytes=%d-%d" % span)
                    c.close()
                    got[span] = (st, data == DATA[span[0]:span[1] + 1])
                except (OSError, http.client.HTTPException) as exc:
                    got[span] = (type(exc).__name__, False)
                if got[span][0] != 503:
                    return
                time.sleep(0.2)
        threads = [threading.Thread(target=ask, args=(span,)) for span in spans]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(got, {span: (206, True) for span in spans})
        self.assertEqual(self.panel.max_open, 1)
        self.wait_idle()
        self.assertEqual(self.hub.line_status()[0]["used"], 0)

    def test_a_viewer_back_on_a_title_soon_carries_on_its_playing_time(self):
        # Native Player reads ahead in bursts: its play ends between them and starts again. The Status page must
        # show how long the title has been playing, not the latest burst.
        self._viewer_read("42", "bytes=0-99999")
        first = self.plays.status()[0]["started"]
        self.wait_idle()
        self.assertEqual(self.plays.status(), [])
        self._viewer_read("42", "bytes=100000-199999")
        end = time.monotonic() + 3   # (a request counts what it sent after the player already has it)
        while self.plays.status()[0]["sent"] < 200000 and time.monotonic() < end:
            time.sleep(0.01)
        now = self.plays.status()[0]
        self.assertEqual((now["started"], now["sent"]), (first, 200000))
        self.wait_idle()

    def test_a_piece_its_player_stopped_reading_never_freezes_a_fast_forward(self):
        # Native Player gives up on a piece when it seeks but can leave its connection open, unread. The far piece it
        # asks for next must not wait behind that stalled piece.
        path = "/vod/p1/m/42.mkv"
        get(self.port, path, "bytes=0-0")[2].close()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request("GET", path, headers={"Range": "bytes=1000000-5999999"})
        stalled = conn.getresponse()
        stalled.read(1000)   # then never reads again, never closes
        time.sleep(0.3)
        began = time.monotonic()
        status, body, other, _ = get(self.port, path, "bytes=6000000-8099999")   # playback after the jump
        other.close()
        self.assertEqual((status, body), (206, DATA[6000000:8100000]))
        self.assertLess(time.monotonic() - began, 3.0)
        self.assertEqual(self.panel.max_open, 1)
        stalled.close()
        conn.close()
        self.wait_idle()

    def test_a_small_read_during_playback_is_served_at_once_and_playback_goes_on_unbroken(self):
        # Native Player scrubs (small reads all over the file) while a playback piece is still coming from the
        # provider. Each small read is served at once; the playback piece is never cut off and comes back whole.
        vodproxy.AHEAD_MIN = vodproxy.AHEAD_MAX = 512 * 1024
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)   # a piece: Native Player
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request("GET", "/vod/p1/m/42.mkv", headers={"Range": "bytes=1000000-5999999",
                                                        vodproxy.VIEWER_HEADER: "192.168.1.9"})
        playing = conn.getresponse()
        got = [playing.read(1000)]

        def play_on():
            while True:
                chunk = playing.read(64 * 1024)
                if not chunk:
                    return
                got.append(chunk)
                time.sleep(0.02)
        player = threading.Thread(target=play_on)
        player.start()
        for offset in (7000000, 300000, 6500000, 7800000):   # scrubbing back and forth
            began = time.monotonic()
            status, body = self._viewer_read("42", "bytes=%d-%d" % (offset, offset + 299999))
            self.assertEqual((status, body == DATA[offset:offset + 300000]), (206, True))
            self.assertLess(time.monotonic() - began, 1.5)
        player.join()
        conn.close()
        self.assertTrue(b"".join(got) == DATA[1000000:6000000])   # playback whole and right
        self.assertEqual(self.panel.max_open, 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def _reader(self, rng, title="42"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request("GET", "/vod/p1/m/%s.mkv" % title, headers={"Range": rng, vodproxy.VIEWER_HEADER: "192.168.1.9"})
        return conn

    def test_opening_a_title_reads_on_from_its_first_answer_without_moving_the_connection(self):
        # Native Player: bytes=0-0 twice, then the first MB. The connection opened for 0-0 is already past the first
        # bytes, which are in memory: it reads on rather than closing and opening again at byte 0.
        vodproxy.HEAD = 1024 * 1024
        for rng, body in (("bytes=0-0", DATA[:1]), ("bytes=0-0", DATA[:1]), ("bytes=0-999999", DATA[:1000000]),
                          ("bytes=1000000-1999999", DATA[1000000:2000000])):
            self.assertEqual(self._viewer_read("42", rng), (206, body))
        self.assertEqual(len(self.panel.requests), 1, self.panel.requests)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_stop_report_for_the_old_title_leaves_the_new_one_playing(self):
        # The next episode is open, idle between two reads, when the report for the one before arrives.
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)
        self.assertEqual(self._viewer_read("43", "bytes=0-999999")[0], 206)
        files = [("p1", "m", "42")]
        self.plays.stopped_title("192.168.1.9", files)
        self.plays.stop_idle("192.168.1.9", files=files)
        self.assertEqual([p["item_id"] for p in self.plays.status()], ["43"])
        status, body = self._viewer_read("43", "bytes=5000000-5099999")
        self.assertEqual((status, body), (206, OTHER[5000000:5100000]))
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_stopping_a_play_is_immediate_while_a_stalled_provider_closes_with_each_answer(self):
        # Connection: close leaves urllib3's connection without its socket, and closing waited for the blocked read.
        self.panel.close_header = True
        self.panel.stall_for = 3.0
        conn = self._reader("bytes=0-999999")
        resp = conn.getresponse()
        resp.read(1000)
        end = time.monotonic() + 2
        while not self.plays._plays and time.monotonic() < end:
            time.sleep(0.01)
        play = next(iter(self.plays._plays.values()))
        time.sleep(0.2)                                     # the fetcher is blocked reading the stalled provider
        began = time.monotonic()
        play.stop()
        self.assertLess(time.monotonic() - began, 1.0)
        conn.close()
        self.panel.stall_for = 0
        self.wait_idle()

    def test_a_provider_that_answers_and_sends_nothing_is_not_asked_again_without_end(self):
        self.assertEqual(self._viewer_read("42", "bytes=0-99999")[0], 206)
        self.panel.strict = False                           # no busy answers: only the empty ones count here
        self.panel.empty_after = len(self.panel.requests)
        asked = len(self.panel.requests)
        began = time.monotonic()
        status, _body = self._viewer_read("42", "bytes=6000000-6099999")
        self.assertEqual(status, 502)
        self.assertLess(time.monotonic() - began, 3.0)
        self.assertEqual(len(self.panel.requests) - asked, vodproxy.OPEN_TRIES)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_read_its_player_left_unread_never_grows_past_its_room(self):
        # Two requests at one position, one of them not read: it stops at its room, the other goes on to its end.
        vodproxy.PIECE_HOLD = 512 * 1024
        self.assertEqual(self._viewer_read("42", "bytes=0-99999")[0], 206)
        play = next(iter(self.plays._plays.values()))
        unread = self.plays._want(play, self.cfg["providers"][0], 2000000, 5999999)
        status, body = self._viewer_read("42", "bytes=2000000-5999999")
        self.assertEqual((status, body == DATA[2000000:6000000]), (206, True))
        self.assertLessEqual(len(unread.buf), 512 * 1024 + vodproxy.CHUNK)
        self.plays._drop(play, unread)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_past_the_plays_memory_limit_the_read_its_player_stopped_taking_is_given_up(self):
        vodproxy.PLAY_HOLD, vodproxy.STALE_READ = 1000, 0.1
        vodproxy.AHEAD_MIN = vodproxy.AHEAD_MAX = 200   # the play's limit is its read-ahead plus two pieces, PLAY_HOLD
        vodproxy.PIECE_HOLD = 300                       # at least: 1000 here
        play = vodproxy.Play(self.plays, "10.0.0.5", "p1", ("movie", "7", "mkv"), "x")
        stale, reading, waiting = [vodproxy.Want(a, a + 9999999, False) for a in (0, 20_000_000, 40_000_000)]
        stale.buf += b"x" * 900
        reading.buf += b"x" * 900
        play.wants = [stale, reading, waiting]
        time.sleep(0.15)
        reading.taken = time.monotonic()
        self.assertIsNone(self.plays._pick(play, 0))     # nothing more comes in while over the limit
        self.assertTrue(stale.done)
        self.assertEqual(len(stale.buf), 0)
        self.assertFalse(reading.done)
        stale.done = True
        play.wants = [reading, waiting]
        self.assertIsNotNone(self.plays._pick(play, 0))  # room again

    def test_a_title_left_by_a_player_never_refuses_a_read_to_the_end_of_the_file(self):
        # Another viewer behind the same address, with another kind of player, resuming that title: not a stray.
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)
        self.plays.stopped_title("192.168.1.9", [("p1", "m", "42")])
        self.assertEqual(self._viewer_read("42", "bytes=5000000-5099999")[0], vodproxy.STRAY_STATUS)
        conn = self._reader("bytes=5000000-")
        resp = conn.getresponse()
        self.assertEqual((resp.status, resp.read(1000)), (206, DATA[5000000:5001000]))
        conn.close()
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_provider_connection_that_goes_quiet_is_left_alone_and_the_read_comes_whole(self):
        # Storage servers send in bursts with silences between them. Cutting a quiet connection after a few seconds
        # threw its progress away and asked the same server again; the player buffers through a silence instead.
        self.panel.strict = False
        self.panel.stall_for, self.panel.stall_count = 3.0, 1
        vodproxy.HEAD = vodproxy.CHUNK   # a read registered after the first chunk still carries on from it
        status, body = self._viewer_read("42", "bytes=0-999999")
        self.assertEqual((status, body == DATA[:1000000]), (206, True))
        self.assertEqual(self.panel.requests, ["bytes=0-"])   # one connection: not opened again for the silence
        self.plays.stop_viewer("192.168.1.9")
        self.panel.stall_for = 0

    def test_a_read_with_an_end_near_the_end_of_the_file_fetches_only_what_it_asks(self):
        # Native Player's index read at each open. A player waiting on 28 KB must not wait on all of TAIL.
        offset = SIZE - 28000
        self.assertEqual(self._viewer_read("42", "bytes=%d-%d" % (offset, SIZE - 1)), (206, DATA[offset:]))
        self.assertEqual(self.panel.requests[-1], "bytes=%d-" % offset)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_provider_answer_that_breaks_the_open_never_keeps_the_line(self):
        class Broken:
            def get(self, *a, **k):
                raise ValueError("malformed redirect")
        self.plays.http = Broken()
        vodproxy.RETRY_FOR = 0.2
        self.assertEqual(self._viewer_read("42", "bytes=0-999")[0], 502)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()
        self.assertEqual(self.hub.line_status()[0]["used"], 0)

    def test_a_title_taken_over_by_the_same_players_next_is_never_a_refill(self):
        self._as_a_player_not_the_converter()
        vodproxy.PROBE, vodproxy.LINGER_READING = 100000, 30.0
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)   # really played, in pieces
        time.sleep(1.1)
        self.assertEqual(self._viewer_read("43", "bytes=0-999999")[0], 206)   # took its line
        self.assertFalse(self.plays._refill("192.168.1.9", "p1", ("movie", "42", "mkv")))
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_opening_a_title_again_after_its_line_went_takes_the_line_back_from_its_players_next(self):
        vodproxy.PROBE = 100000
        vodproxy.LINGER_READING = 0.3
        conn = self._reader("bytes=0-")                                       # left open, unread
        resp = conn.getresponse()
        resp.read(1000)
        end = time.monotonic() + 6
        while self.hub.line_status()[0]["used"] and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)                # it gave its line back
        self.assertEqual(self._viewer_read("43", "bytes=0-199999")[0], 206)   # the next title has it
        time.sleep(1.1)
        status, body = self._viewer_read("42", "bytes=0-999999")              # opened again
        self.assertEqual((status, body == DATA[:1000000]), (206, True))
        conn.close()
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_opening_a_title_with_a_play_of_it_still_rests_the_players_other_title(self):
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        vodproxy.BIG_SLICE = 30.0
        self.assertEqual(self._viewer_read("43", "bytes=0-999")[0], 206)      # 43 has a play
        self.assertEqual(self._viewer_read("42", "bytes=0-999")[0], 206)      # the player moves to 42, 43 rests
        self.assertEqual(self._viewer_read("43", "bytes=0-999")[0], 206)      # and opens 43 again, with its play
        time.sleep(0.1)
        self.assertEqual(self.plays._plays[("192.168.1.9", "p1", ("movie", "42", "mkv"))].upstream, None)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_stream_of_small_reads_never_starves_a_playback_piece(self):
        # Native Player keeps two small reads waiting while it plays: a 34 MB piece waited 34 s behind them. Now they
        # take turns, and the piece and the small reads all come whole.
        vodproxy.SMALL_SLICE, vodproxy.BIG_SLICE = 0.3, 0.6
        self.panel.header_delay = 0.15
        self.assertEqual(self._viewer_read("42", "bytes=0-99999")[0], 206)
        done, stop, small = {}, threading.Event(), []

        def scrub():
            rnd = random.Random(3)
            while not stop.is_set():
                offset = rnd.randrange(6_000_000, SIZE - 2_000_000)
                began = time.monotonic()
                status, body = self._viewer_read("42", "bytes=%d-%d" % (offset, offset + 99999))
                small.append((status, body == DATA[offset:offset + 100000], time.monotonic() - began))
        scrubbers = [threading.Thread(target=scrub, daemon=True) for _ in range(2)]
        for t in scrubbers:
            t.start()
        time.sleep(0.5)                                     # the small reads have the connection
        began = time.monotonic()
        conn = self._reader("bytes=1000000-3999999")
        body = conn.getresponse().read()
        done["took"] = time.monotonic() - began
        conn.close()
        stop.set()
        for t in scrubbers:
            t.join(10)
        self.assertEqual(body, DATA[1000000:4000000])
        self.assertLess(done["took"], 4.0)                  # with the small reads first it never gets its turn
        self.assertTrue(small and all(s[0] == 206 and s[1] for s in small))
        self.assertLess(max(s[2] for s in small), 5.0)      # and they are not starved in turn
        self.assertEqual(self.panel.max_open, 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_read_its_player_closed_ends_at_once_with_no_bytes_for_it(self):
        ours, theirs = socket.socketpair()

        class Handler:
            connection = ours
        play = vodproxy.Play(self.plays, "10.0.0.5", "p1", ("movie", "7", "mkv"), "x")
        want = vodproxy.Want(5000, 5999, True)
        want.handler = Handler()
        play.wants.append(want)
        theirs.close()
        began = time.monotonic()
        self.assertFalse(self.plays._await(play, want, lambda: False))
        self.assertLess(time.monotonic() - began, 1.0)
        self.assertTrue(want.done)
        ours.close()

    def test_a_read_over_tls_ends_when_its_player_closes_and_not_before(self):
        # coax's Plex server over TLS: the check must work on a real TLS socket, with no bytes for the read yet.
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        key, cert = os.path.join(directory, "k.pem"), os.path.join(directory, "c.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                        "-days", "1", "-subj", "/CN=localhost"], check=True, capture_output=True)
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(cert, key)
        client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client_context.check_hostname, client_context.verify_mode = False, ssl.CERT_NONE
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        accepted = {}

        def accept():
            request, _ = listener.accept()
            accepted["sock"] = server_context.wrap_socket(request, server_side=True)
        thread = threading.Thread(target=accept)
        thread.start()
        client = client_context.wrap_socket(socket.create_connection(listener.getsockname()))
        client.sendall(b"GET / HTTP/1.1\r\n\r\n")
        thread.join(5)
        self.assertEqual(accepted["sock"].recv(100)[:3], b"GET")   # the request is read; the player now waits

        class Handler:
            connection = accepted["sock"]
        time.sleep(0.2)
        self.assertFalse(vodproxy._player_gone(Handler()))
        client.close()
        end = time.monotonic() + 2
        while not vodproxy._player_gone(Handler()) and time.monotonic() < end:
            time.sleep(0.02)
        self.assertTrue(vodproxy._player_gone(Handler()))
        accepted["sock"].close()

    def test_turns_when_small_reads_and_playback_both_wait(self):
        # Two small reads always waiting and a piece waiting: the piece gets its turn after SMALL_SLICE, and small reads
        # theirs after BIG_SLICE. With only one kind waiting, that kind has the connection.
        vodproxy.SMALL_SLICE, vodproxy.BIG_SLICE = 0.1, 0.2
        play = vodproxy.Play(self.plays, "10.0.0.5", "p1", ("movie", "7", "mkv"), "x")
        small = [vodproxy.Want(1000, 1999, True), vodproxy.Want(9000, 9999, True)]
        big = vodproxy.Want(5000, 5000 + 30_000_000, False)
        play.wants = small + [big]
        self.assertIn(self.plays._pick(play, 0), small)
        self.assertIn(self.plays._pick(play, 0), small)
        time.sleep(0.12)
        self.assertIs(self.plays._pick(play, 0), big)
        self.assertIs(self.plays._pick(play, 0), big)
        time.sleep(0.22)
        self.assertIn(self.plays._pick(play, 0), small)
        play.wants = [big]
        self.assertIs(self.plays._pick(play, 0), big)
        play.wants = small
        self.assertIn(self.plays._pick(play, 0), small)

    def _as_a_player_not_the_converter(self):
        """_viewer_read comes from this machine with the viewer's name, as coax's converter does. A real player's play is
        not converting."""
        vodproxy.Play.converting = property(lambda _s: False, lambda _s, _v: None)
        self.addCleanup(delattr, vodproxy.Play, "converting")

    def _viewer_read(self, title, rng):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)   # as a viewer, not coax itself
        conn.request("GET", "/vod/p1/m/%s.mkv" % title, headers={"Range": rng, vodproxy.VIEWER_HEADER: "192.168.1.9"})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, body

    def test_one_rule_for_every_player_a_play_really_playing_keeps_its_line_between_its_reads(self):
        # 00:20: a read every 30 s or so, the line gone in between, and on one line someone else could take it.
        self._as_a_player_not_the_converter()
        vodproxy.PROBE = 100000
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)
        time.sleep(1.0)                                             # past LINGER: it stays
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.assertEqual(self._viewer_read("42", "bytes=1000000-1999999")[0], 206)
        time.sleep(1.0)
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        time.sleep(vodproxy.LINGER_READING + 1.2)                   # no more reads, no word: a pause. It goes
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        self.assertEqual(self._viewer_read("42", "bytes=2000000-2999999")[0], 206)   # and comes back
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_one_rule_for_every_player_an_app_that_reports_its_pause_gets_its_line_back_sooner(self):
        self._as_a_player_not_the_converter()
        vodproxy.PROBE, vodproxy.LINGER_READING = 100000, 30.0
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)
        self.plays.app_paused("192.168.1.9", [("p1", "m", "42")])
        end = time.monotonic() + 3
        while self.hub.line_status()[0]["used"] and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        self.assertEqual(self._viewer_read("42", "bytes=1000000-1999999")[0], 206)
        self.plays.app_paused("192.168.1.9", [("p1", "m", "42")], paused=False)
        time.sleep(1.5)                                             # playing on: it keeps its line again
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_coaxs_own_read_of_a_title_is_not_listed_as_a_play(self):
        status, body, conn, _r = get(self.port, "/vod/p1/m/42.mkv", "bytes=0-", read=1000)   # from 127.0.0.1, no viewer named
        self.assertEqual(status, 206)
        self.assertEqual(self.plays.status(), [])
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        conn.close()
        self.plays.stop_viewer("127.0.0.1")
        self.wait_idle()

    def test_a_pause_report_naming_no_title_that_can_be_found_changes_nothing(self):
        self.assertEqual(self._viewer_read("42", "bytes=0-999")[0], 206)
        self.plays.app_paused("192.168.1.9", None)      # the title left the catalog during the play: no 500
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_stop_report_ends_the_title_at_once_for_every_player_even_with_a_read_open(self):
        conn = self._reader("bytes=0-")                     # a read to the end, as Infuse or a Plex app, still open
        resp = conn.getresponse()
        resp.read(1000)
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.plays.stopped_title("192.168.1.9", [("p1", "m", "42")])
        end = time.monotonic() + 1
        while self.hub.line_status()[0]["used"] and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        conn.close()
        status, body = self._viewer_read("42", "bytes=0-999")   # playing it again works
        self.assertEqual((status, body), (206, DATA[:1000]))
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_one_rule_for_every_player_the_line_goes_soon_after_the_last_read(self):
        # Native Player reads a piece, then plays from its own buffer or sits paused, and says neither.
        self.assertEqual(self._viewer_read("42", "bytes=1000000-1999999"), (206, DATA[1000000:2000000]))
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        time.sleep(vodproxy.LINGER + 1.5)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        self.assertEqual(self.plays.status(), [])
        self.assertEqual(self._viewer_read("42", "bytes=2000000-2999999"), (206, DATA[2000000:3000000]))   # back
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_conversion_gives_its_line_back_soon_after_it_stops_reading(self):
        vodproxy.PROBE, vodproxy.LINGER_READING = 100000, 30.0
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)     # with the viewer's name: the converter
        end = time.monotonic() + 3
        while self.hub.line_status()[0]["used"] and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)

    def test_one_rule_for_every_player_a_paused_read_to_the_end_gives_the_line_back_with_its_socket_open(self):
        # Infuse or a Plex app pausing: its read stays open, unread, and no report is needed. Nothing is cut: when it
        # plays on, the read carries on from the very byte, on a line taken again.
        self.panel.strict = False
        vodproxy.LINGER_READING = vodproxy.LINGER
        conn = self._reader("bytes=0-")
        resp = conn.getresponse()
        got = [resp.read(100000)]
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        end = time.monotonic() + 8
        while self.hub.line_status()[0]["used"] and time.monotonic() < end:
            time.sleep(0.1)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)      # paused: the line is free...
        end = time.monotonic() + 2   # coax closes the socket before it frees the line; the panel sees it a moment later
        while self.panel.open and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(self.panel.open, 0)                        # ...the provider's connection closed...
        while True:                                                 # ...and it plays on, whole and right
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            got.append(chunk)
        self.assertEqual(b"".join(got), DATA)
        conn.close()
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_read_that_finds_its_line_taken_fails_cleanly_and_the_player_can_ask_again(self):
        # One line: the viewer paused, it was given back, and another viewer took it meanwhile.
        conn = self._reader("bytes=0-")
        resp = conn.getresponse()
        resp.read(1000)
        end = time.monotonic() + 8
        while self.hub.line_status()[0]["used"] and time.monotonic() < end:
            time.sleep(0.1)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        status, _b, other, _r = get(self.port, "/vod/p1/m/43.mkv", "bytes=0-", read=1000)
        self.assertEqual(status, 206)                               # the other viewer has the line
        try:
            while resp.read(256 * 1024):                            # the first plays on: its bytes end short, no hang
                pass
        except (http.client.HTTPException, OSError):
            pass
        conn.close()
        other.close()
        self.plays.stop_viewer("127.0.0.1")
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()
        self.assertEqual(self.hub.line_status()[0]["used"], 0)

    def test_the_apps_stopped_report_ends_the_title_at_once_and_refuses_its_stray_reads(self):
        # Strimr reports "stopped" when the viewer backs out of Native Player: the line goes at once, and Native
        # Player's background reads of that title that follow are refused. Opening it again works.
        self.assertEqual(self._viewer_read("42", "bytes=1000000-1999999")[0], 206)
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.plays.stopped_title("192.168.1.9", [("p1", "m", "42")])
        self.wait_idle()
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        self.assertEqual(self.plays.status(), [])
        self.assertEqual(self._viewer_read("42", "bytes=5000000-5999999")[0], vodproxy.STRAY_STATUS)   # a background read after
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        self.assertEqual(self._viewer_read("42", "bytes=0-0"), (206, DATA[:1]))      # opened again on purpose
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_opening_a_title_again_starts_its_playing_time_over(self):
        # Backing out and opening the same title again is a new play: its time starts at nothing, while a play that
        # only went quiet (a long pause) carries on.
        self._viewer_read("42", "bytes=0-99999")
        first = self.plays.status()[0]["started"]
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()
        time.sleep(0.05)
        self._viewer_read("42", "bytes=0-0")   # opened again
        self.assertGreater(self.plays.status()[0]["started"], first)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_two_titles_from_one_address_reading_to_the_end_each_keep_their_play(self):
        # A media server or relay reads several titles for several viewers from one address: starting a second
        # title must not end the first, nor refuse its next seek.
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        vodproxy.LINGER = 5.0
        def read(title, rng):   # all from one address that is not coax itself
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
            conn.request("GET", "/vod/p1/m/%s.mkv" % title, headers={"Range": rng, vodproxy.VIEWER_HEADER: "192.168.1.20"})
            resp = conn.getresponse()
            body = resp.read(1000)
            conn.close()
            return resp.status, body
        self.assertEqual(read("42", "bytes=0-")[0], 206)
        self.assertEqual(read("43", "bytes=0-")[0], 206)
        time.sleep(1.5)
        self.assertEqual(sorted(p["item_id"] for p in self.plays.status()), ["42", "43"])
        self.assertEqual(read("42", "bytes=3000000-"), (206, DATA[3000000:3001000]))   # a seek in 42
        vodproxy.LINGER = 0.5
        self.plays.stop_viewer("192.168.1.20")
        self.wait_idle()

    def test_the_apps_stopped_report_ends_a_play_whose_piece_its_player_left_open(self):
        # Native Player can leave a piece it gave up on open and unread; the stop report still frees the line now.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request("GET", "/vod/p1/m/42.mkv", headers={"Range": "bytes=1000000-5999999",
                                                        vodproxy.VIEWER_HEADER: "192.168.1.9"})
        stalled = conn.getresponse()
        stalled.read(1000)   # then never reads again, never closes
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.plays.stopped_title("192.168.1.9", [("p1", "m", "42")])
        end = time.monotonic() + 2
        while self.hub.line_status()[0]["used"] and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)   # at once, not after the socket times out
        stalled.close()
        conn.close()
        self.wait_idle()

    def test_on_a_one_line_provider_a_stray_read_of_the_title_left_never_takes_the_line(self):
        # Native Player opens B after A on a one-connection line: A gives way, and its background reads that follow
        # are refused instead of taking the line back from B.
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)
        self.assertEqual(self._viewer_read("43", "bytes=0-999999")[0], 206)   # B opened: A gave way
        self.assertEqual(self._viewer_read("42", "bytes=5000000-5099999")[0], 410)   # A's stray read
        self.assertEqual([p["item_id"] for p in self.plays.status()], ["43"])
        status, body = self._viewer_read("43", "bytes=1000000-1999999")
        self.assertEqual((status, len(body), body == OTHER[1000000:2000000]), (206, 1000000, True))
        self.assertEqual(self.panel.max_open, 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_with_a_free_line_opening_another_title_never_ends_a_play_at_the_same_address(self):
        # Two Native Player devices behind one address: one opening a title must not end the other's play, nor
        # refuse its next refill. (A viewer's own old title ends on the app's stopped report instead.)
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)   # device 1 plays 42
        self.assertEqual(self._viewer_read("43", "bytes=0-999999")[0], 206)   # device 2 opens 43
        self.assertEqual(sorted(p["item_id"] for p in self.plays.status()), ["42", "43"])
        status, body = self._viewer_read("42", "bytes=1000000-1999999")       # device 1's next refill
        self.assertEqual((status, body == DATA[1000000:2000000]), (206, True))
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_read_elsewhere_is_served_at_once_once_playback_has_all_its_bytes(self):
        # A rewind: Native Player reads its playback piece slowly (as it plays) while it asks for small pieces
        # elsewhere. The provider sent the whole playback piece long ago: the connection moves to the small piece
        # at once, and the playback piece finishes from memory.
        vodproxy.AHEAD_MIN = vodproxy.AHEAD_MAX = 4 * 1024 * 1024
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)   # a piece: Native Player
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request("GET", "/vod/p1/m/42.mkv", headers={"Range": "bytes=1000000-2999999",
                                                        vodproxy.VIEWER_HEADER: "192.168.1.9"})
        playing = conn.getresponse()
        got = []

        def play_on():   # takes the piece in slowly, as it plays: about 64 KB every 0.1 s
            while True:
                chunk = playing.read(64 * 1024)
                if not chunk:
                    return
                got.append(chunk)
                time.sleep(0.1)
        player = threading.Thread(target=play_on)
        player.start()
        time.sleep(0.5)   # the provider has sent the whole piece by now; the player is still taking it
        began = time.monotonic()
        status, body = self._viewer_read("42", "bytes=7000000-7299999")   # small, far: the rewind's read
        self.assertEqual((status, body == DATA[7000000:7300000]), (206, True))
        self.assertLess(time.monotonic() - began, 2.0)   # not after the playback piece
        player.join()
        self.assertTrue(b"".join(got) == DATA[1000000:3000000])   # the playback piece, whole and right
        conn.close()
        self.assertEqual(self.panel.max_open, 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_stray_read_of_an_old_title_minutes_later_takes_no_line(self):
        # Native Player picks an old title's background reads up again even minutes after the viewer moved on. While
        # it plays another title, those reads are refused, however long ago the old one ended.
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)
        self.plays.stop_viewer("192.168.1.9", [("p1", "m", "42")])          # 42's play long gone
        self.assertEqual(self._viewer_read("43", "bytes=0-999999")[0], 206)   # now playing 43
        self.assertEqual(self._viewer_read("42", "bytes=5000000-5099999")[0], 410)
        self.assertEqual([p["item_id"] for p in self.plays.status()], ["43"])
        self.assertEqual(self._viewer_read("42", "bytes=0-0"), (206, DATA[:1]))   # opening it again works
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_opening_a_title_ends_the_same_players_stray_play_of_one_it_never_opened(self):
        # Native Player resumes background reads of the title it played before just as the viewer opens another:
        # those reads made a play (and took a line) of their own. The open ends it, and refuses its next reads.
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        self.assertEqual(self._viewer_read("42", "bytes=5000000-5299999")[0], 206)   # a stray read: no open
        self.assertEqual(self._viewer_read("43", "bytes=0-0")[0], 206)              # the viewer opens 43
        end = time.monotonic() + 3
        while len(self.plays.status()) > 1 and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual([p["item_id"] for p in self.plays.status()], ["43"])
        self.assertEqual(self._viewer_read("42", "bytes=6000000-6299999")[0], 410)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_playback_piece_of_the_title_before_never_takes_a_second_line(self):
        # 22:25:59: the player went on with a 4 MB playback piece of the title before, as the new one opened. It looks
        # like a real read but for one thing: a title it really opens starts with its first byte.
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        self.assertEqual(self._viewer_read("42", "bytes=0-99999")[0], 206)  # barely started: no piece read yet
        self.plays.stop_viewer("192.168.1.9", [("p1", "m", "42")])          # its play ended, with no report
        self.assertEqual(self._viewer_read("43", "bytes=0-999999")[0], 206)  # playing 43
        self.assertEqual(self._viewer_read("42", "bytes=4194304-8388607")[0], vodproxy.STRAY_STATUS)
        self.assertEqual(self._viewer_read("42", "bytes=4194304-7999999")[0], vodproxy.STRAY_STATUS)
        self.assertEqual([p["item_id"] for p in self.plays.status()], ["43"])
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_two_devices_at_one_address_each_refill_their_own_title(self):
        # One buffers minutes ahead, so its play ends by the linger between refills, with the other device playing.
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)  # a piece: this one reads in pieces
        self.plays.stop_viewer("192.168.1.9", [("p1", "m", "42")])          # the linger ran out
        self.assertEqual(self._viewer_read("43", "bytes=0-999999")[0], 206)  # the other device plays
        status, body = self._viewer_read("42", "bytes=4194304-8388607")     # the next refill
        self.assertEqual((status, body == DATA[4194304:8388608]), (206, True))
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_after_a_stop_report_a_piece_is_no_refill(self):
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)
        self.plays.stop_viewer("192.168.1.9", [("p1", "m", "42")])          # the linger ran out, and then...
        self.plays.stopped_title("192.168.1.9", [("p1", "m", "42")])        # ...the viewer backs out
        self.assertEqual(self._viewer_read("43", "bytes=0-999999")[0], 206)
        self.assertEqual(self._viewer_read("42", "bytes=4194304-8388607")[0], vodproxy.STRAY_STATUS)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_playback_piece_of_the_title_before_a_moment_ahead_of_the_open_is_refused(self):
        vodproxy.STRAY_WAIT = 3.0
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        out = []
        thread = threading.Thread(target=lambda: out.append(self._viewer_read("42", "bytes=4194304-8388607")), daemon=True)
        thread.start()
        time.sleep(0.5)
        self.assertEqual(self.plays.status(), [])
        self.assertEqual(self._viewer_read("43", "bytes=0-0"), (206, OTHER[:1]))
        thread.join(2)
        self.assertEqual(out[0][0], vodproxy.STRAY_STATUS)
        self.assertEqual([p["item_id"] for p in self.plays.status()], ["43"])
        self.assertEqual(self.panel.requests, ["bytes=0-"])   # the provider never heard of the title before
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_play_going_on_after_its_line_went_takes_no_wait_and_no_connection_for_its_size(self):
        # Native Player plays from its buffer for minutes, so its play ends between reads. A seek or a refill then
        # goes straight to the bytes it wants, with no wait and no extra open at byte 0, and its playing time carries on.
        vodproxy.STRAY_WAIT = 3.0
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)  # a piece: it reads in pieces
        started = self.plays.status()[0]["started"]
        self.plays.stop_viewer("192.168.1.9", [("p1", "m", "42")])          # the linger ran out
        self.wait_idle()
        asked = len(self.panel.requests)
        began = time.monotonic()
        status, body = self._viewer_read("42", "bytes=5000000-5099999")     # a seek's small read
        self.assertEqual((status, body), (206, DATA[5000000:5100000]))
        self.assertLess(time.monotonic() - began, 1.5)
        self.assertEqual(self.panel.requests[asked:], ["bytes=5000000-"])
        self.assertEqual(self.plays.status()[0]["started"], started)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def _stray_reads(self, title="42"):
        """Native Player's background reads of the title it played before, in flight: [(status, body)] as they end."""
        out = []

        def read(rng):
            out.append(self._viewer_read(title, rng))
        threads = [threading.Thread(target=read, args=(rng,), daemon=True)
                   for rng in ("bytes=5000000-5299999", "bytes=7000000-7299999")]
        for t in threads:
            t.start()
        return threads, out

    def test_opening_a_new_title_the_old_titles_reads_a_second_ahead_of_it_take_no_line_and_no_connection(self):
        # Every new episode in the owner's logs: the player's reads of the old episode, about a second before it opens
        # the new one. They wait, are refused when the open comes, and the provider never hears of the old episode.
        vodproxy.STRAY_WAIT = 3.0
        threads, out = self._stray_reads()
        time.sleep(0.5)
        self.assertEqual(self.plays.status(), [])                 # waiting: no play
        self.assertEqual(self.hub.line_status()[0]["used"], 0)    # no line
        self.assertEqual(self.panel.requests, [])                 # no connection
        self.assertEqual(self._viewer_read("43", "bytes=0-0"), (206, OTHER[:1]))
        for t in threads:
            t.join(2)
        self.assertEqual([r[0] for r in out], [vodproxy.STRAY_STATUS] * 2)
        self.assertEqual([p["item_id"] for p in self.plays.status()], ["43"])
        self.assertEqual(self.panel.max_open, 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_reopening_the_same_title_its_reads_ahead_of_the_open_join_its_play(self):
        vodproxy.STRAY_WAIT = 3.0
        threads, out = self._stray_reads()
        time.sleep(0.3)
        self.assertEqual(self._viewer_read("42", "bytes=0-0"), (206, DATA[:1]))
        for t in threads:
            t.join(5)
        self.assertEqual(sorted(r[0] for r in out), [206, 206])
        self.assertEqual(self.panel.max_open, 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_read_elsewhere_with_nothing_else_going_on_plays_after_the_short_wait(self):
        # A player reading on after a long pause (its play ended) is only held up this once.
        vodproxy.STRAY_WAIT = 0.4
        began = time.monotonic()
        status, body = self._viewer_read("42", "bytes=5000000-5299999")
        self.assertEqual((status, body == DATA[5000000:5300000]), (206, True))
        self.assertGreaterEqual(time.monotonic() - began, 0.4)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_on_a_one_line_provider_a_stray_play_with_reads_open_gives_the_new_title_the_line_at_once(self):
        # Most users have one line. Stray reads that outlived the short wait hold a play and the line, with reads
        # open. The real open of another title takes the line at once, and their connection is gone first.
        vodproxy.STRAY_WAIT = 0.0
        self.panel.header_delay = 0.6
        threads, out = self._stray_reads()
        end = time.monotonic() + 3
        while not self.plays.status() and time.monotonic() < end:
            time.sleep(0.02)
        began = time.monotonic()
        self.assertEqual(self._viewer_read("43", "bytes=0-0"), (206, OTHER[:1]))
        self.assertLess(time.monotonic() - began, 2.5)
        for t in threads:
            t.join(2)
        self.assertEqual([r[0] for r in out], [vodproxy.STRAY_STATUS] * 2)
        self.assertEqual(self.panel.max_open, 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_with_a_free_line_a_new_title_never_opens_beside_a_stray_plays_connection(self):
        # The hub would allow two plays here. The stray's connection is closed before the new title opens one.
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        vodproxy.STRAY_WAIT = 0.0
        self.panel.header_delay = 0.3
        threads, _out = self._stray_reads()
        time.sleep(0.8)                                            # the stray's connection is open
        self.assertEqual(self._viewer_read("43", "bytes=0-0"), (206, OTHER[:1]))
        for t in threads:
            t.join(2)
        self.assertEqual(self.panel.max_open, 1)
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_with_a_free_line_an_opened_title_left_idle_holds_no_connection_beside_the_new_one(self):
        # The player opened another title with no stop report: the old play may still be someone else's at this
        # address, so it stays, but while nothing is read from it no provider connection is held for it.
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 4
        self.panel.strict = False
        self.assertEqual(self._viewer_read("42", "bytes=0-999999")[0], 206)
        time.sleep(0.1)
        self.assertEqual(self.panel.open, 1)
        self.assertEqual(self._viewer_read("43", "bytes=0-0"), (206, OTHER[:1]))
        self.assertEqual(self.panel.max_open, 1)
        self.assertEqual(sorted(p["item_id"] for p in self.plays.status()), ["42", "43"])
        self.assertEqual(self._viewer_read("42", "bytes=1000000-1099999"), (206, DATA[1000000:1100000]))
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_a_read_by_the_plex_converter_shows_as_converting(self):
        _s, _b, direct, _ = get(self.port, "/vod/p1/m/42.mkv", "bytes=0-", read=1000)
        self.assertEqual([p.converting for p in self.plays._plays.values()], [False])   # sent as the provider has it
        direct.close()
        self.plays.stop_viewer("127.0.0.1")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request("GET", "/vod/p1/m/42.mkv", headers={"Range": "bytes=0-", vodproxy.VIEWER_HEADER: "192.168.1.9"})
        conn.getresponse().read(1000)
        self.assertEqual([(p["client_ip"], p["converting"]) for p in self.plays.status()], [("192.168.1.9", True)])
        conn.close()
        self.plays.stop_viewer("192.168.1.9")
        self.wait_idle()

    def test_last_bytes_range_from_the_player_becomes_an_explicit_one(self):
        status, body, conn, _ = get(self.port, "/vod/p1/m/5.mkv", "bytes=-1000")
        conn.close()
        self.assertEqual((status, body), (206, DATA[-1000:]))
        self.assertNotIn(True, [bool(r) and r.startswith("bytes=-") for r in self.panel.requests])

    def test_quick_switch_to_another_title_never_serves_the_old_titles_bytes(self):
        # 42 starts and reads its ending; the viewer backs out and starts 43 while 42's ending is still coming
        _s, _b, c42, _ = get(self.port, "/vod/p1/m/42.mkv", "bytes=0-", read=1000)
        t = threading.Thread(target=lambda: get(self.port, "/vod/p1/m/42.mkv", "bytes=%d-" % (SIZE - 2000)),
                             daemon=True)
        t.start()
        c42.close()
        status, body, c43, r43 = get(self.port, "/vod/p1/m/43.mkv", "bytes=0-", read=5000)
        self.assertEqual((status, body), (206, OTHER[:5000]))
        self.assertTrue(r43.getheader("Content-Range").endswith("/%d" % len(OTHER)))
        c43.close()
        status, body, conn, _ = get(self.port, "/vod/p1/m/43.mkv", "bytes=%d-" % (len(OTHER) - 1016))
        conn.close()
        self.assertEqual((status, body), (206, OTHER[-1016:]))
        t.join(5)
        self.assertEqual(self.panel.max_open, 1)

    def test_two_viewers_behind_one_address_get_their_own_plays(self):
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 2
        self.panel.strict = False
        a = get(self.port, "/vod/p1/m/42.mkv", "bytes=100-", read=1000)
        b = get(self.port, "/vod/p1/m/43.mkv", "bytes=100-", read=1000)
        self.assertEqual((a[1], b[1]), (DATA[100:1100], OTHER[100:1100]))
        self.assertEqual(self.hub.line_status()[0]["used"], 2)
        a[2].close()
        b[2].close()

    def test_a_movie_cannot_take_back_the_line_a_tune_is_freeing(self):
        _s, _b, conn, _ = get(self.port, "/vod/p1/m/7.mp4", "bytes=0-", read=1000)
        self.assertTrue(self.hub._evict_vod({"p1"}, "Channel 1", object()))
        self.assertIsNone(self.hub.vod_hold("p1", "VOD: retry", lambda: None))
        session, _full = self.hub._open({"id": 1, "uuid": "uuid-1", "name": "Channel 1", "streams": self.cfg["channels"][0]["streams"]},
                                        [(self.cfg["channels"][0]["streams"][0], self.cfg["providers"][0])], "dvr", "ua")
        self.assertIsNotNone(session)
        session.close()
        conn.close()

    def test_busy_answer_after_a_reconnect_is_retried(self):
        self.panel.busy_next = 2
        status, body, conn, _ = get(self.port, "/vod/p1/m/7.mp4", "bytes=100-", read=1000)
        conn.close()
        self.assertEqual((status, body), (206, DATA[100:1100]))

    def test_a_paused_viewer_with_its_connection_open_gives_the_line_back(self):
        _s, body, conn, _ = get(self.port, "/vod/p1/m/7.mp4", "bytes=0-", read=1000)   # left open, not read
        self.assertEqual(body, DATA[:1000])
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.assertEqual(self.plays.stop_viewer("127.0.0.1"), 1)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        conn.close()
        status, body, conn, _ = get(self.port, "/vod/p1/m/7.mp4", "bytes=1000-", read=1000)   # plays on
        conn.close()
        self.assertEqual((status, body), (206, DATA[1000:2000]))

    def test_stop_button_ends_a_play_frees_the_line_and_keeps_it_from_reopening(self):
        _s, body, conn, _ = get(self.port, "/vod/p1/m/7.mp4", "bytes=0-", read=1000)
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.assertEqual(self.plays.stop_title("127.0.0.1", "p1", "movie", "7"), 1)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        conn.close()
        status, _b, conn, _ = get(self.port, "/vod/p1/m/7.mp4", "bytes=1000-")
        conn.close()
        self.assertEqual(status, 410)                                  # the player reconnecting on its own
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        self.wait_idle()
        status, _b, conn, _ = get(self.port, "/vod/p1/m/8.mp4", "bytes=0-", read=100)
        conn.close()
        self.assertEqual(status, 206)                                  # another title plays
        self.plays.stop_title("127.0.0.1", "p1", "movie", "9", hold=0)   # the hold ends: it may play again
        self.assertFalse(self.plays._was_stopped("127.0.0.1", "p1", ("movie", "9", "mp4")))

    def test_stop_button_ends_a_live_session(self):
        ch = self.cfg["channels"][0]
        session, _full = self.hub._open({"id": 1, "uuid": "uuid-1", "name": "Channel 1", "streams": ch["streams"]},
                                        [(ch["streams"][0], self.cfg["providers"][0])], "dvr", "ua")
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.assertEqual(self.hub.stop(1, 0), "Channel 1")
        self.assertTrue(session.closed)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        with self.assertRaises(LookupError):
            self.hub.stop(1, 0)

    def test_line_held_between_seeks_then_released(self):
        get(self.port, "/vod/p1/m/7.mp4", "bytes=0-", read=1000)[2].close()
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        self.assertEqual(self.hub.line_status()[0]["channels"][0]["name"], "VOD: movie 7")
        self.wait_idle()
        self.assertEqual(self.hub.line_status()[0]["used"], 0)

    def test_second_viewer_gets_503_on_a_full_line(self):
        _s, _b, conn, _ = get(self.port, "/vod/p1/m/7.mp4", "bytes=0-", read=1000)
        other = vodproxy.Plays(self.hub, lambda: self.cfg)   # same hub, a different address in effect
        play = other._play_for("10.0.0.9", self.cfg["providers"][0], ("movie", "8", "mkv"))
        self.assertIsNone(play)
        conn.close()

    def test_coaxs_own_probe_gives_its_line_to_a_viewer(self):
        plays = vodproxy.Plays(self.hub, lambda: self.cfg)
        provider = self.cfg["providers"][0]
        probe = plays._play_for(vodproxy.OWN_READS, provider, ("movie", "7", "mkv"))
        self.assertIsNotNone(probe)
        probe.active = 1   # still reading
        viewer = plays._play_for("10.0.0.9", provider, ("movie", "8", "mkv"))
        self.assertIsNotNone(viewer)
        self.assertTrue(probe.stopped)
        # another viewer's play is never taken
        viewer.sent = vodproxy.PROBE + 1
        self.assertIsNone(plays._play_for("10.0.0.10", provider, ("movie", "9", "mkv")))
        self.assertFalse(viewer.stopped)
        viewer.stop()

    def test_a_media_servers_probe_gives_its_line_to_the_client_that_plays(self):
        # Jellyfin or Emby probes the .strm from the server's address, then the client plays it from its own
        vodproxy.LINGER = 8.0   # the probe's play still lingers
        plays = vodproxy.Plays(self.hub, lambda: self.cfg)
        provider = self.cfg["providers"][0]
        item = ("movie", "7", "mkv")
        probe = plays._play_for("10.0.0.2", provider, item)
        probe.sent, probe.last_end = 5_000_000, time.monotonic()
        client = plays._play_for("10.0.0.3", provider, item)
        self.assertIsNotNone(client)
        self.assertTrue(probe.stopped)
        self.assertEqual(self.hub.line_status()[0]["used"], 1)
        # a client that played on past a probe's worth keeps its line
        client.sent = vodproxy.PROBE + 1
        self.assertIsNone(plays._play_for("10.0.0.4", provider, item))
        self.assertFalse(client.stopped)
        client.stop()

    def test_a_provider_that_ignores_ranges_is_cut_to_the_range_asked_for(self):
        self.panel.ignore_range = True
        status, body, conn, resp = get(self.port, "/vod/p1/m/7.mkv", "bytes=5000000-5000099")
        conn.close()
        self.assertEqual((status, resp.getheader("Content-Range"), body),
                         (206, "bytes 5000000-5000099/%d" % SIZE, DATA[5000000:5000100]))
        status, body, conn, resp = get(self.port, "/vod/p1/m/7.mkv", "bytes=6000000-", read=1000)
        conn.close()
        self.assertEqual((status, resp.getheader("Content-Length"), body), (206, str(SIZE - 6000000), DATA[6000000:6001000]))
        # the index at the end of this small file: read through from the start (a large one answers 502)
        status, body, conn, _ = get(self.port, "/vod/p1/m/7.mkv", "bytes=-1000")
        conn.close()
        self.assertEqual((status, body == DATA[-1000:]), (206, True))

    def test_tune_takes_the_line_from_a_movie(self):
        _s, _b, conn, resp = get(self.port, "/vod/p1/m/7.mp4", "bytes=0-", read=1000)
        session = self.hub.open("uuid-1", "dvr", "ua")
        self.assertIsNotNone(session)
        end = time.monotonic() + 3
        while self.panel.open and time.monotonic() < end:   # the panel notices the close on its next write
            time.sleep(0.02)
        self.assertEqual(self.panel.open, 0)
        holders = self.hub.line_status()[0]
        self.assertEqual((holders["used"], holders["channels"][0]["name"]), (1, "Channel 1"))
        with self.assertRaises(Exception):
            while resp.read(65536):
                pass
            raise OSError("ended")
        conn.close()
        session.close()

    def test_tune_gets_the_line_only_after_a_movie_connection_still_opening_is_gone(self):
        _s, _b, conn, _ = get(self.port, "/vod/p1/m/7.mp4", "bytes=0-", read=1000)
        self.panel.header_delay = 4
        seek = threading.Thread(target=lambda: self.assertRaises(Exception, get, self.port, "/vod/p1/m/7.mp4",
                                                                 "bytes=5000000-", 1000), daemon=True)
        seek.start()
        time.sleep(0.6)   # the seek is now waiting on the slow panel, past the play's STOP_WAIT
        session = self.hub.open("uuid-1", "dvr", "ua")
        self.assertIsNotNone(session)
        self.assertIn("bytes=5000000-", self.panel.requests)   # the panel had answered the seek before the tune
        session.close()
        conn.close()
        self.panel.header_delay = 0

    def test_a_tune_waits_for_a_movie_stop_already_under_way(self):
        hold = self.hub.vod_hold("p1", "VOD: movie 7", lambda: None)   # stop() returns at once: under way elsewhere
        released = []

        def finish():
            time.sleep(0.8)   # the other thread's stop sees the provider connection gone
            released.append(True)
            self.hub.vod_release(hold)
        threading.Thread(target=finish, daemon=True).start()
        self.assertTrue(self.hub._evict_vod({"p1"}, "Channel 1", object()))
        self.assertEqual(released, [True])

    def test_a_tune_stopping_a_play_that_has_no_hold_yet_leaves_the_line_free(self):
        real = self.hub.vod_hold

        def evicted_at_once(provider_id, name, stop):
            hold = real(provider_id, name, stop)
            stop()   # the tune's eviction: Play.stop finds no hold to give back yet
            return hold
        self.hub.vod_hold = evicted_at_once
        plays = vodproxy.Plays(self.hub, lambda: self.cfg)
        self.assertIsNone(plays._play_for("10.0.0.9", self.cfg["providers"][0], ("movie", "8", "mkv")))
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        self.assertEqual(plays.status(), [])

    def test_a_stopped_play_gives_its_line_back_while_a_write_to_its_player_is_blocked(self):
        player = StalledPlayer()
        self.addCleanup(player.release.set)
        serving = threading.Thread(target=self.plays.serve, args=(player, "p1", "m", "7", "mp4"), daemon=True)
        serving.start()
        self.assertTrue(player.writing.wait(10))
        started = time.monotonic()
        self.assertTrue(self.hub._evict_vod({"p1"}, "Channel 1", object()))
        self.assertLess(time.monotonic() - started, vodproxy.STOP_WAIT)
        self.assertEqual(self.hub.line_status()[0]["used"], 0)
        end = time.monotonic() + 3
        while self.panel.open and time.monotonic() < end:   # the panel notices the close on its next write
            time.sleep(0.02)
        self.assertEqual(self.panel.open, 0)
        self.assertTrue(serving.is_alive())   # still in the write
        player.release.set()
        serving.join(5)
        self.assertFalse(serving.is_alive())
        self.assertEqual(self.hub.line_status()[0]["used"], 0)

    def test_coaxs_own_probe_never_takes_a_viewers_line(self):
        plays = vodproxy.Plays(self.hub, lambda: self.cfg)
        provider = self.cfg["providers"][0]
        viewer = plays._play_for("10.0.0.9", provider, ("movie", "8", "mkv"))
        viewer.sent, viewer.last_end = 1_000_000, time.monotonic() - 5   # just started, then idle for a moment
        self.assertIsNone(plays._play_for(vodproxy.OWN_READS, provider, ("movie", "7", "mkv")))
        self.assertFalse(viewer.stopped)
        viewer.stop()

    def test_stop_viewer_can_be_limited_to_the_files_named(self):
        self.cfg["providers"][0]["lines"][0]["max_streams"] = 3
        plays = vodproxy.Plays(self.hub, lambda: self.cfg)
        provider = self.cfg["providers"][0]
        paused = plays._play_for("10.0.0.9", provider, ("movie", "7", "mkv"))
        episode = plays._play_for("10.0.0.9", provider, ("episode", "7", "mkv"))
        other = plays._play_for("10.0.0.9", provider, ("movie", "8", "mkv"))
        self.assertEqual(plays.stop_viewer("10.0.0.9", [("p1", "m", "7"), ("p1", "m", "99")]), 1)
        self.assertEqual((paused.stopped, episode.stopped, other.stopped), (True, False, False))
        self.assertEqual(plays.stop_viewer("10.0.0.10", [("p1", "e", "7")]), 0)   # another address
        self.assertEqual(plays.stop_viewer("10.0.0.9", [("p1", "e", "7")]), 1)
        self.assertEqual(plays.stop_viewer("10.0.0.9"), 1)                        # no files named: all of them
        self.assertTrue(other.stopped)

    def test_a_new_play_is_not_stopped_by_its_own_second_request(self):
        def slow_title(kind, item_id, provider_id=None):
            time.sleep(0.2)   # catalog lookup
            return "Movie %s" % item_id
        plays = vodproxy.Plays(self.hub, lambda: self.cfg, title=slow_title)
        provider = self.cfg["providers"][0]
        got = {}

        def ask(name):
            got[name] = plays._play_for("10.0.0.5", provider, ("movie", "7", "mkv"))
        first = threading.Thread(target=ask, args=("first",))
        first.start()
        time.sleep(0.05)
        ask("second")
        first.join()
        self.assertIs(got["first"], got["second"])
        self.assertFalse(got["first"].stopped)
        got["first"].stop()

    def test_a_play_in_use_at_the_same_address_is_never_taken_for_another_title(self):
        plays = vodproxy.Plays(self.hub, lambda: self.cfg)
        provider = self.cfg["providers"][0]
        a = plays._play_for("10.0.0.5", provider, ("movie", "7", "mkv"))
        done = time.monotonic() + vodproxy.TAKEOVER_WAIT + 0.5

        def reading():   # one player at this address reads its title with short gaps between requests
            while time.monotonic() < done and not a.stopped:
                with a.cond:
                    a.active = 1
                time.sleep(0.3)
                with a.cond:
                    a.active = 0
                    a.last_end = time.monotonic()
                time.sleep(0.05)
        t = threading.Thread(target=reading, daemon=True)
        t.start()
        self.assertIsNone(plays._play_for("10.0.0.5", provider, ("movie", "8", "mkv")))   # another player there
        self.assertFalse(a.stopped)
        t.join()
        a.stop()

    def test_a_request_whose_play_was_stopped_answers_503(self):
        plays = vodproxy.Plays(self.hub, lambda: self.cfg)
        provider = self.cfg["providers"][0]
        play = plays._play_for("10.0.0.5", provider, ("movie", "7", "mkv"))
        play.stop()
        errors = []

        class Handler:
            headers = {}
            close_connection = False

            def send_error(self, status, msg=None):
                errors.append(status)
        plays._serve(Handler(), provider, play, play.item, False, (0, None))
        self.assertEqual(errors, [503])

    def test_same_viewer_switching_title_keeps_the_line(self):
        get(self.port, "/vod/p1/m/7.mp4", "bytes=0-", read=1000)[2].close()
        status, body, conn, _ = get(self.port, "/vod/p1/e/9.mkv", "bytes=10-", read=1000)
        conn.close()
        self.assertEqual((status, body), (206, DATA[10:1010]))
        self.assertEqual(self.panel.max_open, 1)

    def test_head_answers_size(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("HEAD", "/vod/p1/m/7.mkv")
        resp = conn.getresponse()
        self.assertEqual((resp.status, resp.getheader("Content-Length"), resp.getheader("Accept-Ranges")),
                         (200, str(SIZE), "bytes"))
        conn.close()


class NameTests(unittest.TestCase):
    def test_titles(self):
        cases = {
            "EN - The King's Speech (2010)": ("The King's Speech", "2010"),
            "SE-4K - Rogue One: A Star Wars Story": ("Rogue One: A Star Wars Story", ""),
            "4KDV: Ode to the Spring (2022)": ("Ode to the Spring", "2022"),
            "4K - A Knight of the Seven Kingdoms (2026) (US)": ("A Knight of the Seven Kingdoms", "2026"),
            "|EN| The Matrix 1999": ("The Matrix", "1999"),
            "Blade Runner 2049": ("Blade Runner 2049", ""),
            "2012 (2009)": ("2012", "2009"),
            "Star Wars: Episode IV - A New Hope (1977) [MULTI]": ("Star Wars: Episode IV - A New Hope", "1977"),
        }
        for name, want in cases.items():
            self.assertEqual(vodcat.title_year(name), want, name)
        self.assertEqual(vodcat.title_year("Black Robe", "1991-09-05"[:4]), ("Black Robe", "1991"))

    def test_m3u_split(self):
        entries = [
            {"name": "CNN", "url": "http://h/live/u/p/1.ts", "group": "News"},
            {"name": "EN - Up (2009)", "url": "http://h/movie/u/p/55.mkv", "group": "Movies"},
            {"name": "Breaking Bad S01 E02", "url": "http://h/series/u/p/77.mp4", "group": "Shows"},
            {"name": "Some Film", "url": "http://cdn/x/film.mp4?t=1", "group": "Movies"},
        ]
        live, vod = vodcat.m3u_split(entries, lambda e: e["url"].rsplit("/", 1)[-1].split(".")[0])
        self.assertEqual([e["name"] for e in live], ["CNN"])
        self.assertEqual([m["name"] for m in vod["movies"]], ["EN - Up (2009)", "Some Film"])
        self.assertEqual(vod["series"][0]["name"], "Breaking Bad")
        ep = vod["episodes"][vod["series"][0]["id"]][0]
        self.assertEqual((ep["season"], ep["episode"], ep["id"]), (1, 2, "77"))


class EpisodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (vodcat.catalog.DATA_DIR, vodcat.EPISODE_PAUSE, vodcat.xtream.get_series_episodes)
        vodcat.catalog.DATA_DIR = self.tmp
        vodcat.EPISODE_PAUSE = 0

    def tearDown(self):
        vodcat.catalog.DATA_DIR, vodcat.EPISODE_PAUSE, vodcat.xtream.get_series_episodes = self.saved
        shutil.rmtree(self.tmp)

    def test_throttled_answers_are_not_cached_and_end_the_run(self):
        calls = []

        def answer(provider, sid):
            calls.append(sid)
            if sid == "a":
                return [{"id": "1", "season": 1, "episode": 1, "title": "", "ext": "mkv"}]
            raise vodcat.ProviderError("Xtream get_series_info returned no series info")
        vodcat.xtream.get_series_episodes = answer
        provider = {"id": "p9", "type": "xtream"}
        shows = [{"id": sid, "modified": 5} for sid in "abcdefghij"]
        out = vodcat.episodes_for(provider, shows)
        self.assertEqual(len(out["a"]), 1)
        self.assertEqual(calls, list("abcdef"))          # five failures in a row end the run
        self.assertEqual(out["j"], [])
        info = {}
        vodcat.episodes_for(provider, shows, info=info)
        self.assertEqual((info["throttled"], info["left"]), (True, 9))
        vodcat.xtream.get_series_episodes = lambda p, sid: [{"id": sid, "season": 1, "episode": 1, "ext": "mp4"}]
        info = {}
        vodcat.episodes_for(provider, shows, max_fetch=3, info=info)   # a batch stops after three calls
        self.assertEqual((info["fetched"], info["left"], info["throttled"]), (3, 6, False))
        out = vodcat.episodes_for(provider, shows)       # the next run asks again for every failed one
        self.assertEqual(out["j"][0]["id"], "j")

    def test_episodes_without_numbers_are_numbered_by_their_place(self):
        lists = {
            # no episode_num and no season: all of it Season 1, in the panel's order
            "a": [{"id": "3", "season": 0, "episode": 0}, {"id": "1", "season": 0, "episode": 0},
                  {"id": "2", "season": 0, "episode": 0}],
            # a gap in a numbered season takes the next free number; a real Specials season stays one
            "b": [{"id": "10", "season": 1, "episode": 1}, {"id": "11", "season": 1, "episode": 0},
                  {"id": "12", "season": 1, "episode": 2}, {"id": "13", "season": 0, "episode": 1}],
        }
        vodcat.xtream.get_series_episodes = lambda provider, sid: [dict(ep) for ep in lists[sid]]
        provider = {"id": "p9", "type": "xtream"}
        shows = [{"id": "a", "modified": 5}, {"id": "b", "modified": 5}]
        for _ in range(2):   # fetched, then from the cache
            out = vodcat.episodes_for(provider, shows)
            self.assertEqual([(e["id"], e["season"], e["episode"]) for e in out["a"]],
                             [("3", 1, 1), ("1", 1, 2), ("2", 1, 3)])
            self.assertEqual([(e["id"], e["season"], e["episode"]) for e in out["b"]],
                             [("10", 1, 1), ("11", 1, 3), ("12", 1, 2), ("13", 0, 1)])

    def test_one_callers_shows_never_drop_anothers_from_the_cache(self):
        calls = []

        def answer(provider, sid):
            calls.append(sid)
            return [{"id": sid + "1", "season": 1, "episode": 1, "ext": "mp4"}]
        vodcat.xtream.get_series_episodes = answer
        provider = {"id": "p9", "type": "xtream"}
        shows = [{"id": sid, "modified": 5} for sid in "abc"]
        vodcat.episodes_for(provider, shows[:2])            # the Channels DVR sync's shows
        vodcat.episodes_for(provider, shows[2:])            # Jellyfin's (or one Plex opens)
        vodcat.episodes_for(provider, shows)
        self.assertEqual(calls, ["a", "b", "c"])            # every list read once, none dropped by the other
        # the Channels DVR sync drops only series the provider no longer lists
        vodcat.episodes_for(provider, [{"id": "d", "modified": 5}], keep={"a", "c", "d"})
        stored = vodcat._load_json(vodcat.cache_path("p9", "-episodes"))
        self.assertEqual(sorted(stored), ["a", "c", "d"])


class ShrinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = vodcat.catalog.DATA_DIR
        vodcat.catalog.DATA_DIR = self.tmp

    def tearDown(self):
        vodcat.catalog.DATA_DIR = self.saved
        shutil.rmtree(self.tmp)

    def test_a_short_answer_never_replaces_the_list_until_it_lasts_three_days(self):
        movies = [{"id": str(i), "name": "M %d" % i, "groups": ["A"]} for i in range(100)]
        vodcat.save("p1", {"movies": movies, "series": []})
        with self.assertRaises(vodcat.ProviderError):
            vodcat.save("p1", {"movies": movies[:30], "series": []})
        self.assertEqual(len(vodcat.load("p1")["movies"]), 100)
        groups = vodcat.cache_path("p1", "-groups")
        data = vodcat._load_json(groups)
        data["shrink_seen"] = time.time() - vodcat.SHRINK_ACCEPT - 1
        vodcat.catalog.atomic_write_json(groups, data)
        vodcat.save("p1", {"movies": movies[:30], "series": []})
        self.assertEqual(len(vodcat.load("p1")["movies"]), 30)

    def test_identical_multi_group_catalog_is_not_a_shrink(self):
        # Round 47: the guard compares unique titles, not per-group sums (300 group-hits here).
        movies = [{"id": str(i), "name": "M %d" % i, "groups": ["A", "B", "C"]} for i in range(100)]
        vodcat.save("p1", {"movies": movies, "series": []})
        vodcat.save("p1", {"movies": movies, "series": []})   # identical: must not refuse
        with self.assertRaises(vodcat.ProviderError):
            vodcat.save("p1", {"movies": movies[:30], "series": []})   # a real shrink still refuses


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.imports = os.path.join(self.tmp, "Imports")
        for sub in ("Movies", "TV", "Videos"):
            os.makedirs(os.path.join(self.imports, sub))
        os.makedirs(os.path.join(self.imports, "Movies", "Mine"))
        with open(os.path.join(self.imports, "Movies", "Mine", "Keep (2000).strm"), "w") as handle:
            handle.write("x")
        self.provider = {"id": "p2", "name": "Second", "type": "xtream", "lines": [],
                         "vod": {"movies": ["Action", "4K"], "series": ["Drama"]}}
        self.vod = {
            "movies": [
                {"id": "1", "name": "EN - Up (2009)", "ext": "mkv", "groups": ["Action"]},
                {"id": "2", "name": "4K: Up (2009)", "ext": "mkv", "groups": ["4K"]},
                {"id": "3", "name": "Heat: Redux (1995)", "ext": "mp4", "groups": ["Action", "Comedy"]},
                {"id": "4", "name": "Other (2001)", "ext": "mp4", "groups": ["Comedy"]},
            ],
            "series": [{"id": "s1", "name": "Breaking Bad (2008)", "groups": ["Drama"]}],
        }
        self.episodes = {"s1": [{"id": "e2", "season": 1, "episode": 2, "ext": "mkv"},
                                {"id": "e1", "season": 1, "episode": 1, "ext": "mkv"}]}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_titles_not_in_channels_dvr_are_named_from_the_catalog_without_waiting(self):
        import json
        saved = vodcat.catalog.DATA_DIR
        vodcat.catalog.DATA_DIR = self.tmp
        self.addCleanup(setattr, vodcat.catalog, "DATA_DIR", saved)
        for path, data in ((vodcat.cache_path("p2"), self.vod),
                           (vodcat.cache_path("p2", "-episodes"), {"s1": self.episodes["s1"] + [{"id": "e9", "season": "x"}]})):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as handle:
                json.dump(data, handle)

        class Store:
            def get(self):
                return {}
        lib = vodlib.Library(Store(), self.tmp, imports_dir=self.imports, dvr_call=lambda *a: {})
        self.assertIsNone(lib.title("movie", "3", "p2"))   # not read yet: a play never waits for the catalog
        deadline = time.monotonic() + 10
        while lib.title("movie", "3", "p2") is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(lib.title("movie", "3", "p2"), "Heat: Redux (1995)")
        self.assertEqual(lib.title("episode", "e1", "p2"), "Breaking Bad (2008) S01E01")
        self.assertEqual(lib.title("episode", "e9", "p2"), "Breaking Bad (2008) S00E00")   # a number that is not one

    def test_plan(self):
        pl = vodlib.plan(self.provider, self.vod, self.episodes, "http://coax:7780")
        self.assertEqual(pl.visible, set(pl.files))   # every title shows in the main listings (search)
        self.assertEqual(pl.visible_shows, {"coax-p2-s1"})
        self.assertEqual(pl.files, {
            "Movies/.coax/p2/Up (2009)/Up (2009).strm": "http://coax:7780/vod/p2/m/1.mkv\n",
            "Movies/.coax/p2/Heat - Redux (1995)/Heat - Redux (1995).strm": "http://coax:7780/vod/p2/m/3.mp4\n",
            "TV/.coax/p2/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E01.strm": "http://coax:7780/vod/p2/e/e1.mkv\n",
            "TV/.coax/p2/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E02.strm": "http://coax:7780/vod/p2/e/e2.mkv\n",
        })
        self.assertEqual(pl.members[("movies", "4K")], ["Movies/.coax/p2/Up (2009)/Up (2009).strm"])   # the one copy of Up
        self.assertEqual(pl.members[("movies", "Action")], ["Movies/.coax/p2/Up (2009)/Up (2009).strm",
                                                            "Movies/.coax/p2/Heat - Redux (1995)/Heat - Redux (1995).strm"])
        self.assertEqual(pl.members[("series", "Drama")], ["coax-p2-s1"])
        self.assertEqual(pl.shows["coax-p2-s1"]["name"], "Breaking Bad")
        self.assertEqual(pl.meta["Movies/.coax/p2/Up (2009)/Up (2009).strm"]["title"], "Up")

    def test_4k_and_dolby_vision_copies_are_labeled_in_their_titles_only(self):
        self.vod["movies"].append({"id": "5", "name": "4KDV: Up (2009)", "ext": "mkv", "groups": ["4K"]})
        self.vod["series"].append({"id": "s2", "name": "4K: Dark (2017)", "groups": ["Drama"]})
        self.episodes["s2"] = [{"id": "e9", "season": 1, "episode": 1, "ext": "mkv"}]
        self.provider["vod"].update(all={"movies": ["Action"], "series": ["Drama"]},
                                    picks={"movies": ["2", "5"], "series": []})
        pl = vodlib.plan(self.provider, self.vod, self.episodes, "http://coax:7780")
        titles = sorted((rel, meta["title"]) for rel, meta in pl.meta.items() if meta["kind"] == "movie")
        self.assertEqual(titles, [
            ("Movies/.coax/p2/Heat - Redux (1995)/Heat - Redux (1995).strm", "Heat: Redux"),
            ("Movies/.coax/p2/Up (2009) - 4K 2/Up (2009) - 4K 2.strm", "Up (4K Dolby Vision)"),
            ("Movies/.coax/p2/Up (2009) - 4K/Up (2009) - 4K.strm", "Up (4K)"),
            ("Movies/.coax/p2/Up (2009)/Up (2009).strm", "Up")])   # the file names are as they were
        self.assertEqual(pl.shows["coax-p2-s2"]["name"], "Dark (4K)")
        self.assertEqual([vodlib.untier(t) for t in ("Up (4K)", "Up (4K Dolby Vision)", "Up (2009)")],
                         ["Up", "Up", "Up (2009)"])

    def test_item_bodies_carry_what_channels_requires(self):
        pl = vodlib.plan(self.provider, self.vod, self.episodes, "http://coax:7780")
        rel = "Movies/.coax/p2/Up (2009)/Up (2009).strm"
        body = vodlib.file_body(rel, pl.files[rel], dict(pl.meta[rel], tmdb="14160"), hidden=True)
        self.assertEqual((body["ImportPath"], body["Path"], body["GroupID"]),
                         ("Imports/Movies", ".coax/p2/Up (2009)/Up (2009).strm", "movies"))
        self.assertEqual(body["VideoURL"], "http://coax:7780/vod/p2/m/1.mkv")
        self.assertEqual(body["VisibilityMode"], "hidden")
        air = body["Airing"]
        for key in ("Source", "Title", "Time", "Duration", "Channel"):   # the DVR answers "invalid file" without
            self.assertTrue(air.get(key), key)
        self.assertEqual((air["MovieID"], air["ReleaseYear"]), ("tmdb/14160", 2009))
        rel = "TV/.coax/p2/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E02.strm"
        body = vodlib.file_body(rel, pl.files[rel], pl.meta[rel], hidden=False)
        self.assertEqual((body["ImportPath"], body["GroupID"], body["ImportGroup"]),
                         ("Imports/TV", "coax-p2-s1", "coax-p2-s1"))
        self.assertNotIn("VisibilityMode", body)
        self.assertEqual((body["Airing"]["SeasonNumber"], body["Airing"]["EpisodeNumber"]), (1, 2))

    def _fake_dvr(self, api_items=None):
        calls, made, sections, files = [], [], [], {}

        def dvr(cfg, method, path, body=None):
            calls.append((method, path, body))
            if method == "POST" and path == "/dvr/files":
                fid = str(100 + len(files))
                files[fid] = body
                return dict(body, ID=fid)
            if path.startswith("/dvr/files/") and path.count("/") == 3 and path.split("/")[3] in files:
                fid = path.split("/")[3]
                return dict(files[fid], ID=fid)
            if path.startswith("/dvr/files/") and "/labels/" in path and method in ("PUT", "DELETE"):
                from urllib.parse import unquote
                fid, label = path.split("/")[3], unquote(path.split("/labels/", 1)[1])
                have = [x for x in files[fid].get("Labels") or [] if x != label]
                files[fid] = dict(files[fid], Labels=have + [label] if method == "PUT" else have)
                return {}
            if path.startswith("/api/v1/"):
                return api_items or []
            if method == "GET" and "/matches/tmdb/movies?q=Heat%3A%20Redux" in path:
                return [{"id": 6, "title": "Heat - Redux", "release_date": "1995-12-15", "overview": "A heist.",
                         "poster_path": "/h.jpg", "genre_ids": [80, 18]}]
            if method == "GET" and path.startswith("/dvr/groups/coax-p2-s1/matches/tmdb?q="):
                return [{"id": 1396, "name": "Breaking Bad", "first_air_date": "2008-01-20", "overview": "A teacher.",
                         "poster_path": "/p.jpg"}]
            if method == "GET" and "/matches/tmdb" in path:
                return []
            if path == "/dvr/collections/content":
                return [{"ID": c, "Name": "", "Items": []} for c in made]
            if path == "/dvr/custom_sections":
                return [{"ID": "9", "Rows": []}] if sections else []
            if method == "POST" and path == "/dvr/collections/content/new":
                made.append(str(len(made) + 1))
                return {"ID": made[-1]}
            if method == "POST" and path == "/dvr/custom_sections/new":
                sections.append(body)
                return {"ID": "9"}
            return {}
        return dvr, calls, sections, files

    def _library(self, dvr, cfg):
        class Store:
            def get(self):
                return cfg
        return vodlib.Library(Store(), self.tmp, imports_dir=self.imports, dvr_call=dvr)

    def _patched(self):
        orig = vodcat.load, vodcat.episodes_for
        vodcat.load = lambda pid: dict(self.vod, fetched_at=vodcat.catalog.now_iso())
        vodcat.episodes_for = lambda provider, series, **kw: self.episodes
        return orig

    def test_sync_creates_items_through_the_api_and_labels_them(self):
        dvr, calls, sections, files = self._fake_dvr()
        cfg = {"server": {"base_url": "http://coax:7780"}, "channels_dvr": {"url": "http://dvr:8089"},
               "providers": [self.provider]}
        lib = self._library(dvr, cfg)
        orig = self._patched()
        try:
            lib.sync("p2")
            st = lib.state["p2"]
            self.assertEqual(st.get("error"), "")
            self.assertTrue(os.path.isfile(os.path.join(self.imports, "Movies/.coax/p2/Up (2009)/Up (2009).strm")))
            for folder in ("Movies/.coax", "Movies/.coax/p2", "TV/.coax/p2/Breaking Bad (2008)/Season 01"):
                self.assertEqual(os.stat(os.path.join(self.imports, folder)).st_mode & 0o777, 0o777)
            self.assertEqual(os.stat(os.path.join(self.imports, "Movies/.coax/p2/Up (2009)/Up (2009).strm")).st_mode & 0o777,
                             0o666)
            self.assertFalse([p for m, p, b in calls if "scanner" in p])   # never the slow scanner
            posted = [b for m, p, b in calls if m == "POST" and p == "/dvr/files"]
            self.assertEqual(len(posted), 4)
            # every title is listed in Movies and TV Shows, so Channels DVR's search finds it
            self.assertFalse([b for b in posted if b.get("VisibilityMode") == "hidden"])
            kinds = [b["GroupID"] == "movies" for b in posted]
            self.assertEqual(kinds, sorted(kinds, reverse=True))   # every movie before any episode
            # the show's first episode creates the group, then coax names it
            order = [(m, p) for m, p, b in calls if (p in ("/dvr/files", "/dvr/groups/coax-p2-s1")
                     or p.startswith("/dvr/groups/coax-p2-s1/")) and m != "GET"]
            first_ep = next(i for i, (m, p) in enumerate(order) if p == "/dvr/files" and
                            files[str(100 + sum(1 for x in order[:i] if x[1] == "/dvr/files"))].get("GroupID") != "movies")
            self.assertEqual(order[first_ep + 1], ("PUT", "/dvr/groups/coax-p2-s1"))
            named = next(b for m, p, b in calls if p == "/dvr/groups/coax-p2-s1")
            self.assertEqual((named["Name"], named["Categories"]), ("Breaking Bad", ["Show", "Series"]))
            # coax's own lookup filled what the provider lacked before Channels DVR got the show and the movie
            self.assertEqual((named["Summary"], named["Image"]), ("A teacher.", vodlib.POSTER % "/p.jpg"))
            heat = next(b for b in posted if b["Airing"]["Title"] == "Heat: Redux")
            self.assertEqual((heat["Airing"]["Summary"], heat["Airing"]["MovieID"], heat["Airing"]["Genres"]),
                             ("A heist.", "tmdb/6", ["Crime", "Drama"]))
            self.assertEqual(st["todo"]["g:coax-p2-s1"][0], "1396")
            self.assertFalse([p for m, p, b in calls if p.endswith("/visibility/hidden")])
            # no collections and no section: every title is labeled with its groups as it is added
            self.assertFalse([p for m, p, b in calls if "/collections/" in p or "/custom_sections" in p])
            self.assertEqual(sections, [])
            labels = {b["Path"]: b.get("Labels") for b in posted}
            self.assertEqual(labels[".coax/p2/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E01.strm"],
                             ["Second · Drama"])
            self.assertEqual(sorted(len(v) for k, v in labels.items() if k.startswith(".coax/p2/") and "Season" not in k),
                             [1, 2])   # a movie in Action and 4K carries both
            self.assertFalse([p for m, p, b in calls if m == "PUT" and p.startswith("/dvr/files/")])
            # movies and the show wait for their TMDB match
            self.assertEqual(sorted(k[0] for k in st["todo"]), ["f", "f", "g"])
            calls.clear()
            lib.sync("p2")   # nothing new: nothing created or changed
            self.assertFalse([p for m, p, b in calls if m == "POST" and p == "/dvr/files"])
            self.assertFalse([p for m, p, b in calls if "/visibility/" in p])
            # an older config's choice to keep groups out of the library is ignored: nothing is hidden
            self.provider["vod"]["library"] = {"movies": [], "series": []}
            lib.sync("p2")
            self.assertFalse([p for m, p, b in calls if p.endswith("/visibility/hidden")])
            # the series group unpicked: its episodes and show are deleted one by one, never a DVR-wide prune
            calls.clear()
            self.provider["vod"] = {"movies": ["Action", "4K"], "series": []}
            lib.sync("p2")
            self.assertEqual(len([p for m, p, b in calls if p.endswith("/permanently_delete")]), 2)
            self.assertIn(("DELETE", "/dvr/groups/coax-p2-s1", None), calls)
            self.assertFalse([p for m, p, b in calls if "prune" in p])
            self.assertNotIn("g:coax-p2-s1", lib.state["p2"]["todo"])
            # picks cleared: items and files go; the user's own file stays
            calls.clear()
            self.provider["vod"] = {"movies": [], "series": []}
            lib.sync("p2")
            self.assertEqual(len([p for m, p, b in calls if p.endswith("/permanently_delete")]), 2)
            self.assertFalse(os.path.exists(os.path.join(self.imports, "Movies", ".coax", "p2")))
            self.assertTrue(os.path.isfile(os.path.join(self.imports, "Movies", "Mine", "Keep (2000).strm")))
            self.assertNotIn("p2", lib.state)
        finally:
            vodcat.load, vodcat.episodes_for = orig

    def test_an_earlier_versions_collections_become_labels(self):
        dvr, calls, sections, files = self._fake_dvr()
        cfg = {"server": {"base_url": "http://coax:7780"}, "channels_dvr": {"url": "http://dvr:8089"},
               "providers": [self.provider]}
        lib = self._library(dvr, cfg)
        orig = self._patched()
        try:
            lib.sync("p2")
            st = lib.state["p2"]
            # as an earlier version left it: its collections and section, titles without labels, one the user labeled
            st["collections"], st["section"] = {"movies:Action": "1", "series:Drama": "2"}, "9"
            st.pop("labels")
            sections.append({"ID": "9"})
            for fid in files:
                files[fid] = {k: v for k, v in files[fid].items() if k != "Labels"}
            up = st["files"]["Movies/.coax/p2/Up (2009)/Up (2009).strm"]
            files[up]["Labels"] = ["Mine"]
            real = dvr

            def with_old(cfg, method, path, body=None):
                if path == "/dvr/collections/content":
                    calls.append((method, path, body))
                    return [{"ID": "1"}, {"ID": "2"}, {"ID": "5"}]   # 5: the user's own
                return real(cfg, method, path, body)
            lib._dvr_call = with_old
            calls.clear()
            lib.sync("p2")
            self.assertIn(("DELETE", "/dvr/collections/content/1", None), calls)
            self.assertIn(("DELETE", "/dvr/collections/content/2", None), calls)
            self.assertNotIn(("DELETE", "/dvr/collections/content/5", None), calls)
            self.assertIn(("DELETE", "/dvr/custom_sections/9", None), calls)
            self.assertEqual((st["collections"], st["section"]), ({}, None))
            self.assertEqual(sorted(files[up]["Labels"]), ["Mine", "Second · 4K", "Second · Action"])   # the user's stays
            # one label at a time, never the whole item (that could undo a TMDB match landing meanwhile)
            self.assertFalse([p for m, p, b in calls if m == "PUT" and p.startswith("/dvr/files/") and "/labels/" not in p
                              and "/matches/" not in p and "/visibility/" not in p])
            ep = st["files"]["TV/.coax/p2/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E01.strm"]
            self.assertEqual(files[ep]["Labels"], ["Second · Drama"])
            self.assertEqual(files[up]["Path"], ".coax/p2/Up (2009)/Up (2009).strm")   # the rest of the item kept
            calls.clear()
            lib.sync("p2")   # done once: nothing to label or delete now
            self.assertFalse([p for m, p, b in calls if m in ("PUT", "DELETE") and "/labels/" in p])
            # a group dropped: its label goes, the user's stays
            self.provider["vod"] = {"movies": ["Action"], "series": ["Drama"]}
            lib.sync("p2")
            self.assertEqual(sorted(files[up]["Labels"]), ["Mine", "Second · Action"])
        finally:
            vodcat.load, vodcat.episodes_for = orig

    def test_an_add_that_timed_out_but_was_made_is_taken_in_not_added_twice(self):
        dvr, calls, sections, files = self._fake_dvr()
        cfg = {"server": {"base_url": "http://coax:7780"}, "channels_dvr": {"url": "http://dvr:8089"},
               "providers": [self.provider]}
        slow = ".coax/p2/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E02.strm"

        def timeout(cfg, method, path, body=None):
            answer = dvr(cfg, method, path, body)
            if method == "POST" and path == "/dvr/files" and body["Path"] == slow:
                from app import channels_dvr
                raise channels_dvr.DvrError("could not reach Channels DVR at http://dvr:8089: Read timed out.")
            return answer
        lib = self._library(timeout, cfg)
        orig = self._patched()
        try:
            lib.sync("p2")
            st = lib.state["p2"]
            rel = "TV/" + slow
            self.assertNotIn(rel, st["files"])
            self.assertIn(rel, st["uncertain"])
            made = [f for f, b in files.items() if b["Path"] == slow]
            self.assertEqual(len(made), 1)   # Channels DVR made it although coax heard nothing
            lib._dvr_call = dvr
            calls.clear()
            lib.sync("p2")
            self.assertEqual(st["files"][rel], made[0])   # taken in
            self.assertEqual([f for f, b in files.items() if b["Path"] == slow], made)   # never added twice
            self.assertEqual(st["uncertain"], {})
            self.assertFalse([b for m, p, b in calls if m == "POST" and p == "/dvr/files"])
        finally:
            vodcat.load, vodcat.episodes_for = orig

    def test_a_first_episode_that_timed_out_is_taken_in_and_its_show_named(self):
        dvr, calls, sections, files = self._fake_dvr()
        cfg = {"server": {"base_url": "http://coax:7780"}, "channels_dvr": {"url": "http://dvr:8089"},
               "providers": [self.provider]}
        first_ep = ".coax/p2/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E01.strm"
        busy = [False]

        def flaky(cfg, method, path, body=None):
            if busy[0] and method == "GET" and path.startswith("/dvr/files/"):
                from app import channels_dvr
                raise channels_dvr.DvrError("Channels DVR answered 503 for GET %s: busy" % path)
            answer = dvr(cfg, method, path, body)
            if method == "POST" and path == "/dvr/files" and body["Path"] == first_ep:
                from app import channels_dvr
                raise channels_dvr.DvrError("could not reach Channels DVR at http://dvr:8089: Read timed out.")
            return answer
        lib = self._library(flaky, cfg)
        orig = self._patched()
        try:
            lib.sync("p2")
            st = lib.state["p2"]
            rel = "TV/" + first_ep
            self.assertIn(rel, st["uncertain"])
            self.assertNotIn("coax-p2-s1", st["groups"])   # never named: its first episode had no answer
            # Channels DVR busy while coax looks: nothing is decided, and nothing is added again
            busy[0] = True
            calls.clear()
            lib.sync("p2")
            self.assertIn(rel, st["uncertain"])
            self.assertFalse([b for m, p, b in calls if m == "POST" and b and b.get("Path") == first_ep])
            # then it answers: the episode is taken in and its show named
            busy[0] = False
            lib._dvr_call = dvr
            calls.clear()
            lib.sync("p2")
            self.assertEqual(len([f for f, b in files.items() if b["Path"] == first_ep]), 1)
            self.assertIn(rel, st["files"])
            self.assertEqual(st["uncertain"], {})
            named = [b for m, p, b in calls if m == "PUT" and p == "/dvr/groups/coax-p2-s1"]
            self.assertEqual(named[0]["Name"], "Breaking Bad")
            self.assertIn("coax-p2-s1", st["groups"])
        finally:
            vodcat.load, vodcat.episodes_for = orig

    def test_earlier_scanned_layout_is_taken_out_once(self):
        old = os.path.join(self.imports, "Movies", "coax", "p2")
        os.makedirs(old)
        with open(os.path.join(old, "Up (2009).strm"), "w") as handle:
            handle.write("x")
        api = [{"id": "7", "path": "/tv/DVR/Imports/Movies/coax/p2/Up (2009).strm"},
               {"id": "8", "path": "/tv/DVR/Imports/Movies/Mine/Keep (2000).strm"}]
        dvr, calls, _sections, _files = self._fake_dvr(api)
        cfg = {"server": {"base_url": "http://coax:7780"}, "channels_dvr": {"url": "http://dvr:8089"},
               "providers": [self.provider]}
        lib = self._library(dvr, cfg)
        self.assertTrue(lib._due(self.provider))
        orig = self._patched()
        try:
            lib.sync("p2")
        finally:
            vodcat.load, vodcat.episodes_for = orig
        deleted = [p for m, p, b in calls if p.endswith("/permanently_delete")]
        self.assertEqual(deleted, ["/dvr/files/7/permanently_delete"])   # never the user's own import
        self.assertFalse(os.path.exists(os.path.join(self.imports, "Movies", "coax")))
        self.assertTrue(os.path.isfile(os.path.join(self.imports, "Movies", "Mine", "Keep (2000).strm")))
        self.assertTrue(os.path.isfile(os.path.join(self.imports, "Movies/.coax/p2/Up (2009)/Up (2009).strm")))

    def test_tmdb_matching_fills_what_the_provider_lacks(self):
        calls = []
        searches = {
            "/dvr/files/101/matches/tmdb/movies": [
                {"id": 5, "title": "Heat: Redux", "release_date": "1980-01-01"},
                {"id": 6, "title": "Heat - Redux", "release_date": "1995-12-15", "vote_count": 10}],
            "/dvr/groups/coax-p2-s1/matches/tmdb?q=Breaking%20Bad": [
                {"id": 1396, "name": "Breaking Bad", "first_air_date": "2008-01-20", "overview": "A teacher.",
                 "poster_path": "/p.jpg", "backdrop_path": "/b.jpg"}],
        }

        def dvr(cfg, method, path, body=None):
            calls.append((method, path, body))
            if method == "GET" and path in searches:
                return searches[path]
            if method == "GET" and path == "/dvr/groups/coax-p2-s1":
                return {"Name": "Breaking Bad", "Genres": ["Drama"]}
            if method == "GET":
                return []
            return {}
        cfg = {"channels_dvr": {"url": "http://dvr:8089"}, "providers": [self.provider]}
        lib = self._library(dvr, cfg)
        lib.state = {"p2": {"todo": {"f:100": ["14160", "Up", "2009"], "f:101": ["", "Heat - Redux", "1995"],
                                     "f:102": ["", "Nothing Like It", "2001"],
                                     "g:coax-p2-s1": ["", "Breaking Bad (4K)", "2008"]}}}   # searched unlabeled
        self.assertEqual(lib.match_pending(), 4)
        puts = [(p, b) for m, p, b in calls if m == "PUT"]
        self.assertIn(("/dvr/files/100/matches/tmdb/movies/14160", None), puts)   # the provider's id, no search
        self.assertIn(("/dvr/files/101/matches/tmdb/movies/6", None), puts)       # the right year wins
        self.assertFalse([p for p, b in puts if p.startswith("/dvr/files/102/")])  # no match: left alone
        group = [b for p, b in puts if p == "/dvr/groups/coax-p2-s1/matches/tmdb/1396"]
        self.assertEqual(group[0]["id"], 1396)
        fields = [b for p, b in puts if p == "/dvr/groups/coax-p2-s1"][0]
        self.assertEqual((fields["Summary"], fields["Image"], fields["ReleaseYear"]),
                         ("A teacher.", vodlib.POSTER % "/p.jpg", 2008))
        self.assertEqual(lib.state["p2"]["todo"], {})
        # an error is tried again later, not dropped
        lib.state["p2"]["todo"] = {"f:103": ["99", "Up", "2009"]}

        def broken(cfg, method, path, body=None):
            raise RuntimeError("down")
        lib._dvr_call = broken
        lib.match_pending()
        self.assertIn("f:103", lib.state["p2"]["todo"])
        self.assertGreater(lib.state["p2"]["retry"]["f:103"], time.time())

    def test_best_match_and_episode_titles(self):
        results = [{"id": 1, "title": "Up", "release_date": "2009-05-28", "vote_count": 100},
                   {"id": 2, "title": "Up", "release_date": "1984-01-01"}]
        self.assertEqual(vodlib.best_match(results, "Up", "2009")["id"], 1)
        self.assertEqual(vodlib.best_match(results, "Up", "1984")["id"], 2)
        self.assertIsNone(vodlib.best_match(results, "Down", "2009"))
        self.assertIsNone(vodlib.best_match(results, "Up", "2015"))
        self.assertEqual(vodlib.episode_title("Breaking Bad - S01E02 - Cat's in the Bag", 1, 2), "Cat's in the Bag")
        self.assertEqual(vodlib.episode_title("Breaking Bad - S01E02", 1, 2), "")
        self.assertEqual(vodlib.episode_title("Pilot", 1, 1), "Pilot")

    def test_movies_go_to_channels_before_episodes_are_read_then_batches_and_a_quick_continue(self):
        published = []
        cfg = {"server": {"base_url": "http://coax:7780"}, "channels_dvr": {"url": ""}, "providers": [self.provider]}

        class Store:
            def get(self):
                return cfg
        lib = vodlib.Library(Store(), self.tmp, imports_dir=self.imports, dvr_call=lambda *a: {})
        real_publish = lib._publish

        def publish(cfg_, provider, vod, episodes, base):
            published.append(sorted(k for k, v in episodes.items() if v))
            real_publish(cfg_, provider, vod, episodes, base)
        lib._publish = publish
        shows = [{"id": "s%d" % i, "name": "Show %d (2020)" % i, "groups": ["Drama"], "modified": i} for i in range(5)]
        vod = dict(self.vod, series=shows, fetched_at=vodcat.catalog.now_iso())
        fetched = []

        def episodes(provider, series, fetch=True, max_fetch=None, info=None, **kw):
            order = [s["id"] for s in series]
            todo = [sid for sid in order if sid not in fetched]
            if fetch:
                time.sleep(0.01)   # each batch takes a moment, like the panel
                todo, rest = todo[:max_fetch], todo[max_fetch:]
                fetched.extend(todo)
                if info is not None:
                    info.update(fetched=len(todo), left=len(rest), throttled=False)
            return {sid: ([{"id": sid + "e", "season": 1, "episode": 1}] if sid in fetched else []) for sid in order}
        orig = (vodcat.load, vodcat.episodes_for, vodlib.BATCH_SERIES, vodlib.EPISODE_BUDGET)
        vodcat.load, vodcat.episodes_for, vodlib.BATCH_SERIES = (lambda pid: vod), episodes, 2
        try:
            lib.sync("p2")
            self.assertEqual(published[0], [])                 # movies first, before any episode list
            self.assertEqual(published[1], ["s3", "s4"])       # newest shows first, two per batch
            self.assertEqual(published[-1], ["s0", "s1", "s2", "s3", "s4"])
            self.assertNotIn("continue_at", lib.state["p2"])
            # out of time with series left: the next batch is due in minutes, not at the next refresh
            fetched.clear()
            vodlib.EPISODE_BUDGET = 0.005
            lib.sync("p2")
            st = lib.state["p2"]
            self.assertTrue(st["series_left"] > 0)
            self.assertLess(st["continue_at"] - time.time(), vodlib.CONTINUE_AFTER + 5)
            self.assertFalse(lib._due(self.provider))
            st["continue_at"] = time.time() - 1
            self.assertTrue(lib._due(self.provider))
        finally:
            vodcat.load, vodcat.episodes_for, vodlib.BATCH_SERIES, vodlib.EPISODE_BUDGET = orig

    def test_switched_off_provider_keeps_its_library(self):
        cfg = {"server": {"base_url": "http://coax:7780"}, "channels_dvr": {"url": ""},
               "providers": [dict(self.provider, enabled=False)]}

        class Store:
            def get(self):
                return cfg
        lib = vodlib.Library(Store(), self.tmp, imports_dir=self.imports, dvr_call=lambda *a: {})
        rel = os.path.join(self.imports, "Movies", ".coax", "p2", "Up (2009).strm")
        os.makedirs(os.path.dirname(rel))
        with open(rel, "w") as handle:
            handle.write("x")
        lib.sync("p2")
        self.assertTrue(os.path.isfile(rel))

    def test_vod_hours(self):
        self.assertIsNone(vodlib.vod_hours({"refresh_hours": 0}))
        self.assertEqual(vodlib.vod_hours({"refresh_hours": 1}), 12.0)
        self.assertEqual(vodlib.vod_hours({"refresh_hours": 24}), 24.0)
        self.assertEqual(vodlib.vod_hours({}), 24.0)

    def test_imports_check(self):
        self.assertEqual(vodlib.imports_ready(self.imports), (True, ""))
        self.assertFalse(vodlib.imports_ready(os.path.join(self.tmp, "nope"))[0])
        self.assertFalse(vodlib.imports_ready(os.path.join(self.imports, "Videos"))[0])


if __name__ == "__main__":
    unittest.main()


class WriteGateTests(unittest.TestCase):
    def test_slow_or_busy_answers_halve_the_writes_and_rest_quick_ones_add_one(self):
        now = [100.0]
        gate = vodlib.WriteGate(maximum=4, start=2, clock=lambda: now[0])
        self.assertEqual(gate.limit, 2)
        for _ in range(20):
            gate.enter()
            gate.leave(1.0)
        self.assertEqual(gate.limit, 3)   # 20 quick writes: one more at once
        for _ in range(40):
            gate.enter()
            gate.leave(1.0)
        self.assertEqual(gate.limit, 4)   # never past the maximum
        gate.enter()
        gate.leave(30.0)   # slow
        self.assertEqual(gate.limit, 2)
        self.assertGreater(gate.rest_until, now[0])   # and a rest before the next write
        now[0] = gate.rest_until + 1
        gate.enter()
        gate.leave(0.5, refused=True)   # a 503
        self.assertEqual(gate.limit, 1)
        now[0] = gate.rest_until + 1
        gate.enter()
        gate.leave(0.5, refused=True)
        self.assertEqual(gate.limit, 1)   # never below one

    def test_a_full_gate_waits(self):
        import threading
        gate = vodlib.WriteGate(maximum=1, start=1)
        gate.enter()
        got = threading.Event()
        t = threading.Thread(target=lambda: (gate.enter(), got.set()))
        t.start()
        self.assertFalse(got.wait(0.3))   # the second write waits for the first
        gate.leave(0.1)
        self.assertTrue(got.wait(2))
        gate.leave(0.1)
        t.join()


class BestCopiesTests(unittest.TestCase):
    """One copy per title, language and tier: HD, 4K and 4K Dolby Vision stay apart, languages stay apart."""

    def test_the_best_hd_copy_stays_and_tiers_and_languages_are_kept(self):
        from app.providers import vod as vodcat
        movies = [
            {"id": "1", "name": "Heat (1995)", "ext": "mp4", "tmdb": "949", "groups": ["Crime"], "added": "10"},
            {"id": "2", "name": "Heat 1080p (1995)", "ext": "mkv", "tmdb": "949", "groups": ["Drama"], "added": "5"},
            {"id": "3", "name": "4K: Heat (1995)", "ext": "mkv", "tmdb": "949", "groups": ["4K Movies"]},
            {"id": "4", "name": "4KDV: Heat (1995)", "ext": "mkv", "tmdb": "949", "groups": ["4K Movies Dolby Vision"]},
            {"id": "5", "name": "FR: Heat (1995)", "ext": "mkv", "tmdb": "949", "groups": ["FR | Movies"]},
            {"id": "6", "name": "Ronin (1998)", "ext": "mkv", "tmdb": "8195", "groups": ["Action"]},
            {"id": "7", "name": "No Id", "ext": "mkv", "groups": ["Action"]},
            {"id": "8", "name": "No Id", "ext": "mkv", "groups": ["Drama"]},
        ]
        out = vodcat.best_copies({"movies": [dict(m) for m in movies], "series": []})["movies"]
        ids = [m["id"] for m in out]
        self.assertEqual(sorted(ids), ["2", "3", "4", "5", "6", "7"])   # 1 lost to the 1080p copy, 8 to 7
        heat = next(m for m in out if m["id"] == "2")
        self.assertEqual(heat["groups"], ["Drama", "Crime"])          # still shows in the dropped copy's group
        self.assertEqual(next(m for m in out if m["id"] == "7")["groups"], ["Action", "Drama"])

    def test_tiers_and_languages_are_read_from_names_and_groups(self):
        from app.providers import vod as vodcat
        self.assertEqual(vodcat.copy_tier({"name": "4KDV: X"}), "dv")
        self.assertEqual(vodcat.copy_tier({"name": "X", "groups": ["4K Movies Dolby Vision"]}), "dv")
        self.assertEqual(vodcat.copy_tier({"name": "4K: X"}), "4k")
        self.assertEqual(vodcat.copy_tier({"name": "X 2160p"}), "4k")
        self.assertEqual(vodcat.copy_tier({"name": "X (2001)"}), "hd")
        self.assertEqual(vodcat.copy_language({"name": "FR: X"}), "fr")
        self.assertEqual(vodcat.copy_language({"name": "X", "groups": ["ES | Movies"]}), "es")
        self.assertEqual(vodcat.copy_language({"name": "4K: X"}), "")
