"""The relay's connection to the provider and to the player over a play's life: moves, pauses, side reads.

A fake provider answers a title's address with a redirect to a second address, and that one with a redirect to the
server that has the file, as panels do. A player reads through Coax's relay.

- A move of the connection (a seek) asks the file's own server, not the whole chain of redirects again.
- When that address stops answering (its link ran out), the provider is asked from the start again.
- A player that stops reading for longer than the listener's socket timeout (paused) reads on from the same
  answer afterwards, every byte right.
- A read with an end beside a read to the end of the file does not end that read.
"""

import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from app import config as configmod
from app import hub as hubmod
from app import server as servermod
from app import vodproxy

MB = 1024 * 1024
SIZE = 48 * MB


def chunk_of(start, length):
    return bytes((i * 7 + 3) % 251 for i in range(start, start + length)) if length < 4096 else _fast(start, length)


_PATTERN = bytes((i * 7 + 3) % 251 for i in range(251)) * 2100


def _fast(start, length):
    out = bytearray()
    while len(out) < length:
        off = (start + len(out)) % 251
        out += _PATTERN[off:off + min(length - len(out), len(_PATTERN) - off)]
    return bytes(out)


class Panel(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        with server.lock:
            server.asked.append(self.path.split("?")[0].split("/")[1])
            dead = server.dead_links
        if self.path.startswith("/series/"):
            return self._move("/second/77.mkv")
        if self.path.startswith("/second/"):
            if server.dead_second:
                with server.lock:
                    server.dead_second = False   # asked from the start again, it works
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self._move("/file/77.mkv?token=%d" % len(server.asked))
        with server.lock:
            silent = server.silent_after
            server.silent_after = None   # one connection only
            late = server.all_late
        if server.quiet_link and self.path.endswith("token=%s" % server.quiet_link):
            at = int(re.match(r"bytes=(\d+)-", self.headers.get("Range") or "bytes=0-").group(1))
            self.send_response(206)   # this link's server answers and then sends nothing
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Content-Range", "bytes %d-%d/%d" % (at, SIZE - 1, SIZE))
            self.send_header("Content-Length", str(SIZE - at))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            time.sleep(8)
            return
        if dead:
            with server.lock:
                server.dead_links = False   # the next link, from a new walk through the redirects, works again
            page = b"<html>this link has expired</html>"
            self.send_response(403 if dead is True else dead)   # (some servers answer an old link with a page)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(page) if dead == 200 else 0))
            if dead == 416:
                self.send_header("Content-Range", "bytes */%d" % SIZE)
            self.end_headers()
            if dead == 200:
                self.wfile.write(page)
            return
        match = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "bytes=0-")
        start = int(match.group(1))
        end = min(int(match.group(2)) + 1 if match.group(2) else SIZE, SIZE)
        self.send_response(206)
        self.send_header("Content-Type", "video/x-matroska")
        self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end - 1, SIZE))
        self.send_header("Content-Length", str(end - start))
        self.send_header("Connection", "close")
        self.end_headers()
        pos = start
        if late:   # the provider is silent everywhere: every connection answers and then sends nothing for a while
            self.wfile.flush()
            time.sleep(late)
        try:
            while pos < end:
                n = min(256 * 1024, end - pos)
                self.wfile.write(chunk_of(pos, n))
                pos += n
                if silent is not None and pos - start >= silent:   # a silence, as storage servers have them
                    self.wfile.flush()
                    silent = None
                    time.sleep(server.silence)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _move(self, where):
        self.send_response(302)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.end_headers()


class PanelServer(ThreadingHTTPServer):
    daemon_threads = True


class Player:
    def __init__(self, port, rng, small=False):
        self.sock = socket.socket()
        self.sock.settimeout(30)
        if small:   # macOS can grow the buffers until a piece left unread lies in them whole, where only Linux can see it
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)   # before it connects, or it may be too late
        self.sock.connect(("127.0.0.1", port))
        self.sock.sendall(("GET /vod/p1/e/77.mkv HTTP/1.1\r\nHost: x\r\nRange: %s\r\nUser-Agent: test-player\r\n\r\n"
                           % rng).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            more = self.sock.recv(4096)
            if not more:
                break
            head += more
        self.head, _, rest = head.partition(b"\r\n\r\n")
        self.status = int(self.head.split(b" ")[1]) if self.head else 0
        self.got = bytearray(rest)

    def read(self, n):
        """Read n more bytes (fewer when the answer ends first)."""
        want = len(self.got) + n
        while len(self.got) < want:
            try:
                more = self.sock.recv(min(1 << 20, want - len(self.got)))
            except OSError:
                break
            if not more:
                break
            self.got += more
        return len(self.got)

    def close(self):
        self.sock.close()


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.panel = PanelServer(("127.0.0.1", 0), Panel)
        self.panel.lock, self.panel.asked, self.panel.dead_links = threading.Lock(), [], False
        self.panel.quiet_link, self.panel.dead_second = None, False
        self.panel.silent_after, self.panel.silence, self.panel.all_late = None, 8.0, 0
        threading.Thread(target=self.panel.serve_forever, daemon=True).start()
        self.addCleanup(self.panel.server_close)
        self.addCleanup(self.panel.shutdown)
        cfg = configmod.default_config()
        cfg["providers"] = [dict(configmod.default_provider(), id="p1", name="Test", type="xtream",
                                 server="http://127.0.0.1:%d" % self.panel.server_address[1],
                                 lines=[dict(configmod.default_line(), id="l1", name="Line 1", username="user1",
                                             password="pass1", max_streams=0)])]
        self.store = configmod.ConfigStore(os.path.join(self.tmp, "config.json"))
        self.store.replace(cfg)
        hub = hubmod.Hub(self.store.get)
        self.app = servermod.App(self.store, hub, servermod.RingLogHandler(50))
        self.app.vod_plays = vodproxy.Plays(hub, self.store.get)
        self.httpd = servermod.make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.port = self.httpd.server_address[1]
        own = mock.patch.object(vodproxy, "OWN_READS", "198.51.100.1")   # the test player is a viewer, not Coax itself
        own.start()
        self.addCleanup(own.stop)

    def asked(self):
        with self.panel.lock:
            return list(self.panel.asked)

    def test_a_seek_asks_the_files_own_server_not_the_redirects_again(self):
        first = Player(self.port, "bytes=0-")
        self.assertEqual(first.status, 206)
        first.read(2 * MB)
        self.assertEqual(self.asked(), ["series", "second", "file"])
        first.close()
        seek = Player(self.port, "bytes=%d-" % (40 * MB))
        self.assertEqual(seek.status, 206)
        seek.read(1 * MB)
        self.assertEqual(bytes(seek.got[:MB]), chunk_of(40 * MB, MB))
        seek.close()
        self.assertEqual(self.asked(), ["series", "second", "file", "file"])

    def test_a_link_that_ran_out_is_asked_for_again_one_step_back_not_from_the_start(self):
        first = Player(self.port, "bytes=0-")
        first.read(2 * MB)
        first.close()
        with self.panel.lock:
            self.panel.dead_links = True
        seek = Player(self.port, "bytes=%d-" % (40 * MB))
        self.assertEqual(seek.status, 206)
        seek.read(1 * MB)
        self.assertEqual(bytes(seek.got[:MB]), chunk_of(40 * MB, MB))
        seek.close()
        self.assertEqual(self.asked(), ["series", "second", "file", "file", "second", "file"])
        again = Player(self.port, "bytes=%d-" % (20 * MB))   # and the new link is the one kept
        again.read(1 * MB)
        self.assertEqual((again.status, bytes(again.got[:MB])), (206, chunk_of(20 * MB, MB)))
        again.close()
        self.assertEqual(self.asked()[6:], ["file"])

    def test_a_title_opened_again_later_does_not_walk_the_redirects_again(self):
        # coax's own read of a title's format, then its viewer's play: two plays of one title, one walk.
        first = Player(self.port, "bytes=0-65535")
        first.read(65536)
        first.close()
        self.app.vod_plays.stop_viewer("127.0.0.1")
        self.assertEqual(self.asked(), ["series", "second", "file"])
        again = Player(self.port, "bytes=%d-" % (30 * MB))
        again.read(1 * MB)
        self.assertEqual((again.status, bytes(again.got[:MB])), (206, chunk_of(30 * MB, MB)))
        again.close()
        self.assertNotIn("series", self.asked()[3:])
        self.assertEqual(self.asked()[-1], "file")

    def test_an_old_link_that_answers_with_a_page_or_another_range_is_not_taken_for_the_file(self):
        first = Player(self.port, "bytes=0-65535")
        first.read(65536)
        first.close()
        for answer, at in ((200, 30), (416, 20)):
            self.app.vod_plays.stop_viewer("127.0.0.1")   # a new play of the title: the kept link is an old one
            with self.panel.lock:
                self.panel.dead_links = answer
            player = Player(self.port, "bytes=%d-" % (at * MB))
            player.read(1 * MB)
            self.assertEqual((player.status, bytes(player.got[:MB])), (206, chunk_of(at * MB, MB)), answer)
            self.assertIn(b"/%d" % SIZE, player.head)
            player.close()
        self.assertEqual(self.asked(), ["series", "second", "file", "file", "second", "file", "file", "second", "file"])

    def test_a_slow_player_drawing_down_its_socket_keeps_its_quiet_connection(self):
        # Slower than a chunk every TAKING seconds would show: only its socket slowly emptying says it is reading.
        self.panel.silent_after, self.panel.silence = 1 * MB, 10.0
        player = Player(self.port, "bytes=0-")
        stop = threading.Event()

        def play():   # about 0.1 MB a second: the megabyte it was sent lasts it most of the silence
            while not stop.is_set() and player.read(64 * 1024) < SIZE:
                time.sleep(0.5)
        self.addCleanup(stop.set)
        playing = threading.Thread(target=play, daemon=True)
        playing.start()
        time.sleep(1.5)
        sides = []
        asking = threading.Thread(daemon=True, target=lambda: sides.append(
            Player(self.port, "bytes=%d-%d" % (40 * MB, 40 * MB + 99999))))
        asking.start()
        time.sleep(6.0)   # inside the silence
        self.assertEqual(self.asked(), ["series", "second", "file"])   # the connection was not moved
        asking.join(30)
        sides[0].read(100000)
        self.assertEqual((sides[0].status, bytes(sides[0].got)), (206, chunk_of(40 * MB, 100000)))
        sides[0].close()
        stop.set()
        playing.join(10)
        self.assertEqual(bytes(player.got), chunk_of(0, len(player.got)))
        player.close()

    def test_when_no_kept_address_answers_the_provider_is_asked_from_the_start(self):
        first = Player(self.port, "bytes=0-")
        first.read(2 * MB)
        first.close()
        with self.panel.lock:
            self.panel.dead_links = self.panel.dead_second = True
        seek = Player(self.port, "bytes=%d-" % (40 * MB))
        self.assertEqual(seek.status, 206)
        seek.read(1 * MB)
        self.assertEqual(bytes(seek.got[:MB]), chunk_of(40 * MB, MB))
        seek.close()
        self.assertEqual(self.asked(), ["series", "second", "file", "file", "second", "series", "second", "file"])

    def test_a_files_server_gone_quiet_is_not_asked_again_and_again(self):
        with mock.patch.object(vodproxy, "TIMEOUT", (2, 1)):
            first = Player(self.port, "bytes=0-")
            first.read(2 * MB)
            first.close()
            self.panel.quiet_link = "2"   # the link the first walk through the redirects ended at
            seek = Player(self.port, "bytes=%d-" % (40 * MB))
            self.assertEqual(seek.status, 206)
            seek.read(1 * MB)
            self.assertEqual(bytes(seek.got[:MB]), chunk_of(40 * MB, MB))
            seek.close()
        self.assertEqual(self.asked(), ["series", "second", "file", "file", "second", "file"])

    def test_a_seek_during_a_silence_does_not_wait_the_silence_out(self):
        # A read to the end of the file (the Plex apps, Infuse): the player seeks while the provider sends nothing.
        self.panel.silent_after = 2 * MB
        first = Player(self.port, "bytes=0-")
        first.read(1 * MB)
        time.sleep(0.5)
        first.close()
        began = time.monotonic()
        seek = Player(self.port, "bytes=%d-" % (40 * MB))
        seek.read(1 * MB)
        took = time.monotonic() - began
        self.assertEqual((seek.status, bytes(seek.got[:MB])), (206, chunk_of(40 * MB, MB)))
        seek.close()
        self.assertLess(took, 4.0, "the seek waited %.1f s of an 8 s silence" % took)

    def test_a_seek_during_a_silence_past_a_piece_left_open_does_not_wait_either(self):
        # A player that reads in pieces and leaves the old one open, unread (Native Player), then seeks.
        self.panel.silent_after = 4 * MB
        old = Player(self.port, "bytes=0-%d" % (20 * MB - 1), small=True)
        old.read(64 * 1024)   # ...and takes no more of it
        time.sleep(2.0)
        began = time.monotonic()
        seek = Player(self.port, "bytes=%d-%d" % (40 * MB, 44 * MB - 1))
        seek.read(1 * MB)
        took = time.monotonic() - began
        self.assertEqual((seek.status, bytes(seek.got[:MB])), (206, chunk_of(40 * MB, MB)))
        seek.close()
        old.close()
        self.assertLess(took, 4.0, "the seek waited %.1f s of an 8 s silence" % took)

    def test_a_quiet_connection_a_player_is_reading_from_is_never_cut_for_another_read(self):
        self.panel.silent_after, self.panel.silence = 2 * MB, 5.0
        got = {}
        player = Player(self.port, "bytes=0-")
        reading = threading.Thread(target=lambda: got.update(total=player.read(SIZE)), daemon=True)
        reading.start()   # it takes every byte as it comes, and waits through the silence
        time.sleep(1.0)
        sides = []
        asking = threading.Thread(daemon=True, target=lambda: sides.append(
            Player(self.port, "bytes=%d-%d" % (30 * MB, 30 * MB + 99999))))
        asking.start()    # a side read: answered once the connection can come to it
        time.sleep(2.5)   # well inside the silence
        self.assertEqual(self.asked(), ["series", "second", "file"])   # the connection was not moved
        asking.join(30)
        side = sides[0]
        side.read(100000)
        self.assertEqual((side.status, bytes(side.got)), (206, chunk_of(30 * MB, 100000)))
        side.close()
        reading.join(30)
        player.close()
        self.assertEqual(got.get("total"), SIZE)
        self.assertEqual(bytes(player.got), chunk_of(0, SIZE))

    def test_an_index_read_its_player_waits_on_is_never_cut_for_another_read(self):
        # The end of the file is handed over only once it is all in: part of it banked is still a player waiting.
        first = Player(self.port, "bytes=0-65535")
        first.read(65536)
        first.close()
        self.panel.silent_after, self.panel.silence = 1 * MB, 5.0
        got = []

        def ask(rng, n):
            p = Player(self.port, rng)
            p.read(n)
            got.append((rng, p.status, len(p.got)))
            p.close()
        index = threading.Thread(target=ask, args=("bytes=%d-" % (47 * MB), MB))
        index.start()
        time.sleep(1.0)
        before = self.asked()
        piece = threading.Thread(target=ask, args=("bytes=%d-%d" % (10 * MB, 14 * MB - 1), 4 * MB))
        piece.start()
        time.sleep(2.5)   # well inside the silence
        self.assertEqual(self.asked(), before)   # the connection was not moved
        index.join(30)
        piece.join(30)
        self.assertEqual(sorted(got), sorted([("bytes=%d-" % (47 * MB), 206, MB),
                                              ("bytes=%d-%d" % (10 * MB, 14 * MB - 1), 206, 4 * MB)]))

    def test_a_provider_silent_everywhere_is_not_reconnected_to_over_and_over(self):
        self.panel.silent_after = 4 * MB
        old = Player(self.port, "bytes=0-%d" % (20 * MB - 1), small=True)
        old.read(64 * 1024)   # a piece left open, unread
        time.sleep(2.0)
        self.panel.all_late = 5.0
        opened = len(self.asked())
        seek = Player(self.port, "bytes=%d-%d" % (40 * MB, 44 * MB - 1))   # answered once the silence is over
        self.assertEqual(self.asked()[opened:], ["file"])   # moved once for the seek, and left there
        seek.read(1 * MB)
        self.assertEqual((seek.status, bytes(seek.got[:MB])), (206, chunk_of(40 * MB, MB)))
        seek.close()
        old.close()

    # Only Linux can say how much lies unread in a socket (vodproxy._unread); elsewhere the piece counts as waited on.
    @unittest.skipUnless(sys.platform.startswith("linux"), "unread socket bytes can only be told on Linux")
    def test_a_seek_past_a_piece_whose_bytes_all_lie_unread_in_its_socket_does_not_wait_either(self):
        self.panel.silent_after, self.panel.silence = 1 * MB, 14.0
        old = Player(self.port, "bytes=0-%d" % (16 * MB - 1))   # asked for, and never read
        time.sleep(2.0)
        began = time.monotonic()
        seek = Player(self.port, "bytes=%d-%d" % (40 * MB, 44 * MB - 1))
        seek.read(1 * MB)
        took = time.monotonic() - began
        self.assertEqual((seek.status, bytes(seek.got[:MB])), (206, chunk_of(40 * MB, MB)))
        seek.close()
        old.close()
        self.assertLess(took, 7.0, "the seek waited %.1f s of a 14 s silence" % took)

    def test_a_player_still_drawing_down_what_it_was_sent_keeps_its_quiet_connection(self):
        # A player reading at its own pace through a silence: banked bytes first, then what lies in its socket.
        self.panel.silent_after, self.panel.silence = 10 * MB, 7.0
        player = Player(self.port, "bytes=0-")
        stop = threading.Event()

        def play():   # about 2 MB a second
            while not stop.is_set() and player.read(256 * 1024) < SIZE:
                time.sleep(0.12)
        self.addCleanup(stop.set)
        playing = threading.Thread(target=play, daemon=True)
        playing.start()
        time.sleep(1.5)
        sides = []
        asking = threading.Thread(daemon=True, target=lambda: sides.append(
            Player(self.port, "bytes=%d-%d" % (40 * MB, 40 * MB + 99999))))
        asking.start()
        time.sleep(4.5)   # inside the silence, the player still reading what it has
        self.assertEqual(self.asked(), ["series", "second", "file"])   # the connection was not moved
        asking.join(30)
        sides[0].read(100000)
        self.assertEqual((sides[0].status, bytes(sides[0].got)), (206, chunk_of(40 * MB, 100000)))
        sides[0].close()
        stop.set()
        playing.join(10)
        self.assertEqual(bytes(player.got), chunk_of(0, len(player.got)))
        player.close()

    def test_a_quiet_connection_moved_once_is_not_moved_again_until_it_brings_bytes(self):
        plays = self.app.vod_plays
        play = vodproxy.Play(plays, "10.0.0.5", "p1", ("movie", "7", "mkv"), "x")
        left = vodproxy.Want(0, 20 * MB - 1, False)       # a piece left open, 3 MB banked and untouched
        left.buf += b"x" * (3 * MB)
        left.next = 3 * MB
        left.taken = time.monotonic() - 60
        asked = vodproxy.Want(40 * MB, 44 * MB - 1, False)   # a seek, waiting with nothing
        play.wants = [left, asked]
        closed = []

        class Answer:
            def close(self):
                closed.append(self)
        play.upstream, play.at, play.reading = Answer(), 3 * MB, time.monotonic() - 5
        play.may_move = False   # moved here a moment ago, and nothing has come since
        with play.cond:
            plays._leave_quiet(play)
        self.assertEqual((closed, play.move_to), ([], None))
        play.may_move = True    # bytes came
        with play.cond:
            plays._leave_quiet(play)
        self.assertEqual((closed, play.move_to, play.may_move), ([play.upstream], asked, False))

    def test_of_two_pieces_that_follow_one_another_the_first_is_fetched_first(self):
        plays = self.app.vod_plays
        play = vodproxy.Play(plays, "10.0.0.5", "p1", ("movie", "7", "mkv"), "x")
        play.size = 4000 * MB
        old = vodproxy.Want(100 * MB, 134 * MB - 1, False)       # the piece played before the seek, still filling
        time.sleep(0.01)
        one = vodproxy.Want(2000 * MB, 2034 * MB - 1, False)     # the seek: two pieces asked at once
        time.sleep(0.01)
        two = vodproxy.Want(2034 * MB, 2068 * MB - 1, False)
        play.wants = [old, one, two]
        with play.cond:
            self.assertIs(plays._pick(play, None), one)          # not the newest of the pair, and not the old piece
            self.assertIs(plays._pick(play, 101 * MB), one)      # nor reading on where the connection was... (far)
        play.wants = [old, two]                                  # (the first piece of the pair done)
        with play.cond:
            self.assertIs(plays._pick(play, None), two)

    def test_a_seek_behind_a_small_read_gets_its_first_piece_first(self):
        # Against the relay: a small read is under way when the player seeks and asks for two pieces at once.
        first = Player(self.port, "bytes=0-65535")
        first.read(65536)
        first.close()
        self.panel.all_late = 0.6   # every provider answer takes a moment, as a real one does
        got, threads = {}, []

        def ask(name, rng, n):
            p = Player(self.port, rng)
            got[name] = (p.status, time.monotonic())
            p.read(n)
            p.close()
        for name, rng, n in (("small", "bytes=%d-%d" % (44 * MB, 44 * MB + 99999), 100000),
                             ("one", "bytes=%d-%d" % (10 * MB, 20 * MB - 1), 10 * MB),
                             ("two", "bytes=%d-%d" % (20 * MB, 30 * MB - 1), 10 * MB)):
            t = threading.Thread(target=ask, args=(name, rng, n))
            t.start()
            threads.append(t)
            time.sleep(0.1)
        for t in threads:
            t.join(30)
        self.assertEqual([got[k][0] for k in ("small", "one", "two")], [206, 206, 206])
        self.assertLess(got["one"][1], got["two"][1])   # the first piece's bytes came first
        self.assertEqual(self.asked()[3:], ["file", "file"])   # the small read, then both pieces in one read

    def test_a_viewer_who_backs_out_and_goes_back_in_part_way_is_not_turned_away(self):
        # A player that reads in pieces: played, its app reported the stop, and the viewer goes back in part way.
        plays, files, piece = self.app.vod_plays, [("p1", "e", "77")], 6 * MB
        for rng, n in (("bytes=0-65535", 65536), ("bytes=65536-%d" % (piece - 1), piece - 65536),
                       ("bytes=%d-%d" % (piece, 2 * piece - 1), piece)):
            player = Player(self.port, rng)
            player.read(n)
            player.close()
        plays.stopped_title("127.0.0.1", files)
        plays.stop_idle("127.0.0.1", files=files)
        time.sleep(1.0)
        stray = Player(self.port, "bytes=%d-%d" % (30 * MB, 30 * MB + piece - 1))   # no word from the app: refused
        self.assertEqual(stray.status, 410)
        stray.close()
        plays.opened_title("127.0.0.1", files)   # the app says the viewer plays it again
        began = time.monotonic()
        back = Player(self.port, "bytes=%d-%d" % (30 * MB, 30 * MB + piece - 1))
        back.read(piece)
        self.assertEqual((back.status, bytes(back.got)), (206, chunk_of(30 * MB, piece)))
        self.assertLess(time.monotonic() - began, 2.0)
        back.close()

    def test_a_paused_player_reads_on_from_the_same_answer(self):
        with mock.patch.object(servermod, "STREAM_CHUNK_TIMEOUT", 2), \
                mock.patch.object(vodproxy, "LINGER_READING", 1.0), mock.patch.object(vodproxy, "LINGER", 1.0):
            player = Player(self.port, "bytes=0-")
            self.assertEqual(player.status, 206)
            player.read(4 * MB)
            time.sleep(6)   # paused: three times the listener's timeout, and past the linger (the line goes back)
            total = player.read(SIZE)
            player.close()
        self.assertEqual(total, SIZE, "the answer ended at %.1f MB of %d" % (total / MB, SIZE // MB))
        self.assertEqual(bytes(player.got), chunk_of(0, SIZE))

    def test_a_read_with_an_end_does_not_end_the_read_being_played(self):
        with mock.patch.object(vodproxy, "AHEAD_MIN", 4 * MB), mock.patch.object(vodproxy, "AHEAD_MAX", 4 * MB):
            player = Player(self.port, "bytes=0-")
            player.read(2 * MB)
            side = Player(self.port, "bytes=%d-%d" % (30 * MB, 30 * MB + 99999))
            self.assertEqual(side.status, 206)
            side.read(100000)
            self.assertEqual(bytes(side.got), chunk_of(30 * MB, 100000))
            side.close()
            total = player.read(SIZE)
            player.close()
        self.assertEqual(total, SIZE, "the read being played ended at %.1f MB of %d" % (total / MB, SIZE // MB))
        self.assertEqual(bytes(player.got), chunk_of(0, SIZE))


if __name__ == "__main__":
    unittest.main()
