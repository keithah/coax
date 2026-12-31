"""The relay's read-ahead against a provider that sends in bursts with silences between them.

A fake provider serves a file in bursts (fast) separated by silences; a player reads it through Coax's relay at a
steady bitrate, like a real one. With the read-ahead sized from the silences it sees, the player must never wait;
with a small fixed read-ahead (the old behavior) the same player starves at every silence. Sizes are scaled down
(megabytes and seconds instead of hundreds of megabytes and minutes) so the test runs in seconds.
"""

import os
import re
import shutil
import socket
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
SIZE = 64 * MB
ACTIVE = 2.0             # the provider sends as fast as it is read for this long...
SILENCE = 5.0            # ...then nothing for this long, on its own clock (what reading does not change)
PLAYER_RATE = 4 * MB     # bytes a second the player takes (its "bitrate")


def byte_at(i):
    return (i * 7 + 3) % 251


PATTERN = bytes(byte_at(i) for i in range(251 * 7))   # repeats every 251 bytes (7 * 251 keeps slicing simple)


def chunk_of(start, length):
    out = bytearray()
    while len(out) < length:
        off = (start + len(out)) % 251
        out += PATTERN[off:off + min(length - len(out), 251 * 6)]
    return bytes(out[:length])


class BurstyProvider(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        match = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "bytes=0-")
        start = int(match.group(1))
        end = int(match.group(2)) + 1 if match.group(2) else SIZE
        end = min(end, SIZE)
        self.send_response(206)
        self.send_header("Content-Type", "video/x-matroska")
        self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end - 1, SIZE))
        self.send_header("Content-Length", str(end - start))
        self.send_header("Connection", "close")
        self.end_headers()
        pos = start
        bursty = self.server.bursty
        try:
            while pos < end:
                phase = (time.monotonic() - self.server.epoch) % (ACTIVE + SILENCE)
                if bursty and phase >= ACTIVE:
                    self.wfile.flush()
                    time.sleep(ACTIVE + SILENCE - phase)
                    continue
                n = min(256 * 1024, end - pos)
                self.wfile.write(chunk_of(pos, n))
                pos += n
        except (BrokenPipeError, ConnectionResetError):
            pass


def slow_get(original):
    """The provider at 8 MB/s: filling the old read's 48 MB bank takes about 6 s."""
    def get(handler):
        real = handler.wfile.write

        def write(data):
            time.sleep(len(data) / (8 * MB))
            return real(data)
        handler.wfile.write = write
        return original(handler)
    return get


class ProviderServer(ThreadingHTTPServer):
    daemon_threads = True
    bursty = True
    epoch = time.monotonic()


def _viewer_address():
    """A loopback address that is not coax's own (OWN_READS). Linux routes all of 127/8; macOS only has 127.0.0.1,
    so there the viewer stays on 127.0.0.1 and coax's own address is moved instead (see setUp)."""
    try:
        with socket.socket() as probe:
            probe.bind(("127.0.0.2", 0))
        return "127.0.0.2"
    except OSError:
        return "127.0.0.1"


VIEWER = _viewer_address()


class AheadTest(unittest.TestCase):
    def setUp(self):
        if VIEWER == vodproxy.OWN_READS:
            patcher = mock.patch.object(vodproxy, "OWN_READS", "127.0.0.250")
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.provider = ProviderServer(("127.0.0.1", 0), BurstyProvider)
        threading.Thread(target=self.provider.serve_forever, daemon=True).start()
        self.addCleanup(self.provider.server_close)
        self.addCleanup(self.provider.shutdown)
        cfg = configmod.default_config()
        cfg["providers"] = [dict(configmod.default_provider(), id="p1", name="Test", type="xtream",
                                 server="http://127.0.0.1:%d" % self.provider.server_address[1],
                                 lines=[dict(configmod.default_line(), id="l1", name="Line 1", username="user1",
                                             password="pass1", max_streams=0)])]
        path = os.path.join(self.tmp, "config.json")
        self.store = configmod.ConfigStore(path)
        self.store.replace(cfg)
        hub = hubmod.Hub(self.store.get)
        self.app = servermod.App(self.store, hub, servermod.RingLogHandler(50))
        self.app.vod_plays = vodproxy.Plays(hub, self.store.get)
        self.app.vod_plays.duration_of = lambda pid, kind, item_id: SIZE / PLAYER_RATE   # the title's length
        self.httpd = servermod.make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def play(self):
        """Read the whole title from byte 0 to the end at PLAYER_RATE, from an address that is not Coax's own.
        Returns (longest wait for the next bytes once playing, total bytes, bytes all as the provider sent them)."""
        sock = socket.create_connection(("127.0.0.1", self.httpd.server_address[1]), timeout=60,
                                        source_address=(VIEWER, 0))
        sock.sendall(b"GET /vod/p1/e/77.mkv HTTP/1.1\r\nHost: x\r\nRange: bytes=0-\r\nUser-Agent: test-player\r\n\r\n")
        head = b""
        while b"\r\n\r\n" not in head:
            head += sock.recv(4096)
        head, rest = head.split(b"\r\n\r\n", 1)
        self.assertIn(b" 206 ", head.split(b"\r\n")[0])
        got = bytearray(rest)
        started = time.monotonic()
        longest = 0.0
        slice_ = 64 * 1024
        while len(got) < SIZE:
            due = started + len(got) / PLAYER_RATE   # the player wants its next bytes now
            delay = due - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            waited = time.monotonic()
            data = sock.recv(slice_)
            if not data:
                break
            if len(got) > 4 * MB:   # past the first seconds (the very first silence is the floor's job)
                longest = max(longest, time.monotonic() - waited)
            got += data
        sock.close()
        return longest, len(got), bytes(got[:1 * MB]) == chunk_of(0, 1 * MB) and bytes(got[-MB:]) == chunk_of(SIZE - MB, MB)

    def test_read_ahead_outlasts_the_silences(self):
        # Scaled: the floor and the minimum cover are small, so only what the silences teach makes the bank big
        # enough: a 5 s silence makes the read-ahead 4 x 5 s x 1.5 = 30 s of video (the whole 16 s file).
        with mock.patch.multiple(vodproxy, AHEAD_MIN=1 * MB, COVER_MIN=0.5, AHEAD_RECHECK=0.1):
            # the first silence is seen while the bank is still small; let the provider teach it once first
            self.app.vod_plays.note_silence("p1", SILENCE)
            longest, total, intact = self.play()
        self.assertEqual(total, SIZE)
        self.assertTrue(intact)
        self.assertLess(longest, 0.5, "the player waited %.2f s for bytes" % longest)

    def test_a_small_fixed_read_ahead_starves_the_player(self):
        # The same provider and player with the old kind of read-ahead (a small fixed bank, silences ignored):
        # the player waits through the silences. This is what the sizing above prevents.
        with mock.patch.multiple(vodproxy, AHEAD_MIN=1 * MB, AHEAD_MAX=1 * MB, COVER_MIN=0.5, AHEAD_RECHECK=0.1):
            longest, total, _intact = self.play()
        self.assertEqual(total, SIZE)
        self.assertGreater(longest, 1.0)

    def connect(self, start):
        sock = socket.create_connection(("127.0.0.1", self.httpd.server_address[1]), timeout=60,
                                        source_address=(VIEWER, 0))
        sock.sendall(b"GET /vod/p1/e/77.mkv HTTP/1.1\r\nHost: x\r\nRange: bytes=%d-\r\nUser-Agent: test-player\r\n\r\n"
                     % start)
        return sock

    def first_bytes(self, sock, start, n=1 * MB):
        """Seconds until n bytes of the answer arrived, and whether they are the bytes at `start`."""
        t0 = time.monotonic()
        head = b""
        while b"\r\n\r\n" not in head:
            head += sock.recv(4096)
        head, got = head.split(b"\r\n\r\n", 1)
        while len(got) < n:
            data = sock.recv(256 * 1024)
            if not data:
                break
            got += data
        return time.monotonic() - t0, bytes(got[:n]) == chunk_of(start, n)

    def test_fast_forward_gets_the_connection_at_once(self):
        # A player reads from the start and stops taking bytes (it is buffered), its read still open and its bank
        # far from full; then it fast-forwards: a new read near the end. It must not wait for the old bank to fill.
        self.provider.bursty = False
        with mock.patch.multiple(vodproxy, AHEAD_MIN=48 * MB, AHEAD_MAX=48 * MB, COVER_MIN=0.5, AHEAD_RECHECK=0.1):
            with mock.patch.object(BurstyProvider, "do_GET", slow_get(BurstyProvider.do_GET)):
                old = self.connect(0)
                self.first_bytes(old, 0)
                time.sleep(1.0)   # the old read is now filling its bank, slowly
                seek = self.connect(48 * MB)
                waited, right = self.first_bytes(seek, 48 * MB, 2 * MB)
                old.close()
                seek.close()
        self.assertTrue(right)
        self.assertLess(waited, 2.0, "the fast-forward waited %.1f s for its first bytes" % waited)

    def test_sizing(self):
        plays = self.app.vod_plays
        play = vodproxy.Play(plays, "192.168.1.5", "p1", ("episode", "77", "mkv"), "Show S01E01")
        play.size = 1500 * MB   # a 1.5 GB, 45-minute episode: about 4.7 Mbit/s
        plays.duration_of = lambda pid, kind, item_id: 45 * 60
        self.assertEqual(plays.ahead_for(play, now=1000.0), vodproxy.AHEAD_MIN)   # 180 s of it is ~100 MB: the floor
        plays.note_silence("p1", 30.0, now=1000.0)
        play.ahead_at = None
        ahead = plays.ahead_for(play, now=1001.0)   # 4 x 30 s x 1.5 = 180 s: still the floor at this bitrate
        self.assertEqual(ahead, vodproxy.AHEAD_MIN)
        play.size = 60 * 1024 * MB   # a 60 GB, 2-hour 4K remux: about 70 Mbit/s
        plays.duration_of = lambda pid, kind, item_id: 2 * 3600
        play.ahead_at = None
        big = plays.ahead_for(play, now=1002.0)   # 180 s of it: about 1.5 GB
        self.assertGreater(big, 1400 * MB)
        self.assertLessEqual(big, vodproxy.AHEAD_MAX)
        plays.note_silence("p1", 60.0, now=1002.0)
        play.ahead_at = None
        self.assertEqual(plays.ahead_for(play, now=1002.5), vodproxy.AHEAD_MAX)   # 360 s of it: capped
        plays.note_silence("p1", 90.0, now=1003.0)   # the longest in the window now
        play.size, play.ahead_at = 1500 * MB, None
        plays.duration_of = lambda pid, kind, item_id: 45 * 60
        grown = plays.ahead_for(play, now=1004.0)   # 4 x 90 s x 1.5 = 540 s of video
        self.assertGreater(grown, vodproxy.AHEAD_MIN)
        play.ahead_at = None   # half an hour on, the provider behaved: back to the floor
        self.assertEqual(plays.ahead_for(play, now=1004.0 + vodproxy.SILENCE_WINDOW), vodproxy.AHEAD_MIN)
        self.assertGreaterEqual(play.hold_limit(), play.ahead + 2 * vodproxy.PIECE_HOLD)

    def test_unknown_length_guesses_a_high_bitrate(self):
        plays = self.app.vod_plays
        plays.duration_of = None
        play = vodproxy.Play(plays, "192.168.1.5", "p1", ("movie", "9", "mkv"), "Movie")
        self.assertEqual(plays.rate_of(play), vodproxy.GUESS_RATE)


if __name__ == "__main__":
    unittest.main()
