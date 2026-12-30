"""A playing stream cut into HLS (app/hlscut.py) and the hub's side of it."""

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from app import hlscut
from tests.fixtures.hub.support import channel, provider, wait_for
from tests.test_auth_server import remote
from tests.test_client_api import MediaTokenTests as _MediaTokenCase
from tests.test_share import SharedCase

FFMPEG, FFPROBE = shutil.which("ffmpeg"), shutil.which("ffprobe")


def video(seconds=20, size="320x180", gop=2, offset=0, codec=("libx264", "-preset", "ultrafast", "-bf", "2"), audio="aac"):
    """MPEG-TS as the engines send it: ffmpeg's, at 25 pictures a second."""
    return subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=%s:r=25:d=%d" % (size, seconds), "-f", "lavfi",
                           "-i", "sine=r=48000:d=%d" % seconds, "-c:v", *codec, "-g", str(25 * gop), "-keyint_min", str(25 * gop),
                           "-sc_threshold", "0", "-c:a", audio, "-output_ts_offset", str(offset), "-f", "mpegts", "pipe:1"],
                          stdout=subprocess.PIPE, check=True).stdout


def frames(data):
    """[(decode time, is a keyframe)] of the pictures ffprobe finds."""
    with tempfile.NamedTemporaryFile(suffix=".ts") as f:
        f.write(data)
        f.flush()
        out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v", "-show_entries", "packet=dts_time,flags", "-of", "csv=p=0",
                              f.name], stdout=subprocess.PIPE, check=True, text=True).stdout
    rows = [line.split(",") for line in out.split()]
    return [(float(r[0]), "K" in r[1]) for r in rows]


def cut(*pieces, chunk=65536 - 7):
    c = hlscut.Cut("Raccoon Network HD")
    for data in pieces:
        for i in range(0, len(data), chunk):
            c.feed(data[i:i + chunk])
    return c


@unittest.skipUnless(FFMPEG and FFPROBE, "needs ffmpeg")
class CutTests(unittest.TestCase):
    def test_each_segment_starts_at_a_keyframe_and_no_picture_is_lost(self):
        data = video()
        c = cut(data)
        self.assertGreaterEqual(len(c.segments), 5)
        want = frames(data)
        got = []
        for s in c.segments:
            mine = frames(s.data)
            self.assertTrue(mine[0][1])
            self.assertEqual((len(s.data) % 188, s.breaks), (0, 0))
            self.assertAlmostEqual(s.seconds, len(mine) / 25, delta=0.05)
            got += mine
        self.assertEqual([t for t, _ in got], [t for t, _ in want][:len(got)])
        self.assertEqual([round(s.seconds) for s in c.segments], [2] * 9)

    def test_sound_without_a_picture_does_not_pile_up(self):
        c = cut(video(6))
        with mock.patch.object(hlscut, "MAX_BYTES", 188 * 1000):
            for _ in range(5):
                c.feed((b"\x47\x01\x01\x10" + b"\xff" * 184) * 900)
                self.assertLessEqual(len(c._data), 188 * 1000)
        made = len(c.segments)
        again = video(6, offset=20)
        c.feed(again)
        self.assertEqual([s.breaks for s in c.segments][made:], [1] + [0] * (len(c.segments) - made - 1))
        self.assertGreater(len(c.segments), made + 1)

    def test_segments_stay_while_a_player_asks_and_the_next_stream_goes_on_from_them(self):
        def play(c, data):
            c.touch("phone")
            c.run(mock.Mock(channel_id="1", iter_bytes=lambda: iter([data])))
            self.assertTrue(wait_for(lambda: c.viewer is None))
        c = hlscut.Cut("Raccoon Network HD")
        play(c, video(8))
        last = c.segments[-1]
        time.sleep(1.2)
        self.assertEqual(c.segment(last.seq), last.data)       # the stream is over, its player is not
        c.seen = {}
        self.assertTrue(wait_for(lambda: not c.segments))
        self.assertIsNone(c.playlist())
        play(c, video(8))
        text = c.playlist()
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:%d\n" % (last.seq + 1), text)
        self.assertEqual(text.count("#EXT-X-DISCONTINUITY\n"), 1)
        self.assertLess(text.index("#EXT-X-DISCONTINUITY\n"), text.index("#EXTINF"))

    def test_the_playlist(self):
        c = cut(video())
        text = c.playlist("?t=x")
        first = c.segments[0].seq
        self.assertIn("#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:%d\n" % first, text)
        self.assertEqual(re.findall(r"^live/(\d+)\.ts\?t=x$", text, re.M), [str(s.seq) for s in c.segments])
        self.assertNotIn("DISCONTINUITY\n", text)
        self.assertEqual(c.segment(first), c.segments[0].data)
        self.assertIsNone(c.segment(first - 1))

    def test_what_does_not_go_on_from_the_last_one_is_marked(self):
        for name, second in (("another size", video(8, size="640x360", offset=8)), ("another clock", video(8, offset=5000)),
                             ("a clock that went back", video(8)), ("another sound", video(8, offset=8, audio="ac3"))):
            with self.subTest(name):
                c = cut(video(8), second)
                self.assertEqual(sum(s.breaks for s in c.segments), 1)
                self.assertTrue(all(0 < s.seconds < 5 for s in c.segments))
                run = c.gone_breaks
                for segment in c.segments:
                    run += segment.breaks
                    self.assertEqual(c.ads.windows[segment.seq], (run, segment.seconds))

    def test_the_clock_can_wrap(self):
        c = cut(video(20, offset=2 ** 33 // 90000 - 10))
        self.assertEqual(sum(s.breaks for s in c.segments), 0)
        self.assertEqual([round(s.seconds) for s in c.segments], [2] * 9)

    def test_a_source_that_marks_no_keyframes_is_cut_all_the_same(self):
        c = cut(video(40, gop=60))
        self.assertEqual([round(s.seconds) for s in c.segments], [12, 12, 12])

    def test_the_window_moves_on_and_counts_the_breaks_that_left(self):
        with mock.patch.object(hlscut, "WINDOW", 12):
            c = cut(video(8), video(8, size="640x360", offset=8), video(20, size="640x360", offset=16))
        self.assertLessEqual(sum(s.seconds for s in c.segments), 16)
        self.assertIn("#EXT-X-DISCONTINUITY-SEQUENCE:1\n", c.playlist())

    def test_a_quick_retune_retires_the_old_cleanup_reader(self):
        c = hlscut.Cut("test")
        c.touch("viewer")
        readers = []
        for _ in range(2):
            v = mock.Mock(channel_id=1)
            v.iter_bytes.return_value = iter(())
            with mock.patch.object(threading, "Thread") as thread:
                c.run(v)
                call = thread.call_args.kwargs
            reader = threading.Thread(target=call["target"], args=call["args"], daemon=True)
            readers.append(reader)
            reader.start()
            self.assertTrue(wait_for(lambda: v.close.called))
        try:
            readers[0].join(2)
            self.assertFalse(readers[0].is_alive())
            self.assertTrue(readers[1].is_alive())
        finally:
            c.seen.clear()
            for reader in readers:
                reader.join(2)

    def test_mpeg2_is_refused(self):
        c = cut(video(4, codec=("mpeg2video",)))
        self.assertTrue(c.refused)
        self.assertIsNone(c.playlist())
        later = video(8, offset=4)          # a failover, or a Switch
        for i in range(0, len(later), 65536):
            c.feed(later[i:i + 65536])
        self.assertFalse(c.refused)
        self.assertGreaterEqual(c.playlist().count("live/"), 2)

    def test_a_player_can_start_with_one_long_segment(self):
        c = cut(video(11, gop=10))
        self.assertEqual([round(s.seconds) for s in c.segments], [10])
        self.assertIn("#EXT-X-TARGETDURATION:10\n", c.playlist())

    def test_a_segment_before_another_clock_has_its_own_length(self):
        c = cut(video(9), video(8, offset=5000))
        self.assertAlmostEqual(c.segments[4].seconds, 1, delta=0.1)


class HubTests(SharedCase):
    """Cuts read the shared stream like any viewer. The fake engine's bytes are no video, so what is cut is not looked at."""

    def cut(self, h, n, who="phone"):
        c, full = h.cut("uuid-%d" % n, "10.0.0.9", "Safari", who)
        if c is not None:
            self.assertTrue(wait_for(lambda: c.viewer and c.viewer.bytes_out > 188 * 200))
        return c, full

    def test_it_shares_the_line_and_the_engine_with_an_mpeg_ts_viewer(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])])
        v, r = self.play(h, 1)
        c, _ = self.cut(h, 1)
        self.assertIs(c.viewer.session, v.session)
        self.assertIs(self.cut(h, 1, "tv")[0], c)
        self.assertEqual((self.used(h), self.eng.count(), len(v.session.share.live)), (1, 1, 2))
        r.stop()
        self.assertTrue(r.finished.wait(5))
        self.assertFalse(c.viewer.session.closed)

    def test_an_mpeg_ts_viewer_joins_it(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])])
        c, _ = self.cut(h, 1)
        v, _r = self.play(h, 1)
        self.assertIs(v.session, c.viewer.session)
        self.assertFalse(h._leave_cuts({"p1"}, "phone"))    # someone else is on it

    def test_two_first_requests_are_one_tune(self):
        h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a")])])
        got = []
        ts = [threading.Thread(target=lambda: got.append(h.cut("uuid-1", "ip", "Safari", "phone")[0])) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual((len(set(map(id, got))), self.used(h)), (1, 1))

    def test_it_ends_when_nobody_asks(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])])
        c, _ = self.cut(h, 1)
        c.seen = {"phone": time.time() - hlscut.IDLE - 1}
        self.assertTrue(wait_for(lambda: c.viewer is None and self.used(h) == 0))
        again, _ = self.cut(h, 1)
        self.assertEqual(self.used(h), 1)
        self.assertIsNotNone(again.viewer)

    def test_a_picture_that_is_not_h264_gives_its_line_back(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])])
        def feed(c, data):      # as _tables does for a program table without H.264
            c.refused, c._refused_at = True, time.time()
        with mock.patch.object(hlscut.Cut, "feed", feed):
            c, _ = h.cut("uuid-1", "ip", "Safari", "phone")
            self.assertTrue(wait_for(lambda: c.refused and c.viewer is None and self.used(h) == 0))
            self.assertEqual((h.cut("uuid-1", "ip", "Safari", "phone"), self.eng.count()), ((c, False), 1))   # no new tune
            self.assertIsNone(c.playlist())
            c._refused_at -= hlscut.IDLE + 1
            self.assertIsNotNone(h.cut("uuid-1", "ip", "Safari", "phone")[0])
            self.assertEqual(self.eng.count(), 2)

    def test_the_same_player_at_another_channel_gets_its_line(self):
        chans = [channel(1, [("p1", "a")]), channel(2, [("p1", "b")])]
        for who, plays in (("phone", True), ("someone else", False)):
            with self.subTest(who):
                h = self.hub([provider("p1", 1)], chans)
                self.cut(h, 1)
                found, full = h.cut("uuid-2", "ip", "Safari", who)
                self.assertEqual((found is not None, full, self.used(h)), (plays, not plays, 1))
                h.shutdown()

    def test_a_player_that_is_gone_gives_its_line_to_anyone(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")]), channel(2, [("p1", "b")])])
        c, _ = self.cut(h, 1)
        c.seen = {"phone": time.time() - h.HLS_LEFT - 1}
        self.assertIsNotNone(h.view("uuid-2", "ip", "Channels DVR")[0])
        self.assertTrue(wait_for(lambda: c.viewer is None))

    def test_a_line_held_through_a_failover_is_given_back(self):
        h = self.hub([provider("p1", 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "x")]), channel(2, [("p1", "b")])])
        c, _ = self.cut(h, 1)
        first = c.viewer.session
        first.cur_key = ("p2", "x")      # as _follow leaves it
        self.assertIsNotNone(h.cut("uuid-2", "ip", "Safari", "phone")[0])
        self.assertTrue(first.closed)

    def test_a_segment_never_tunes(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])])
        self.assertIsNone(h.cut_segment("uuid-1", 7, "phone"))
        c, _ = self.cut(h, 1)
        c.viewer.session.close()
        self.assertTrue(wait_for(lambda: c.viewer is None))
        self.assertIsNone(h.cut_segment("uuid-1", 7, "phone"))
        with c.cond:
            c.segments.append(hlscut.Segment(8, 4, b"video", 0))
        self.assertEqual(h.cut_segment("uuid-1", 8, "phone"), (b"video", c.ads))
        self.assertEqual((self.used(h), self.eng.count()), (0, 1))

    def test_an_unknown_channel(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")], enabled=False)])
        self.assertEqual([h.cut(u, "ip", "Safari", "phone") for u in ("uuid-1", "nope")], [(None, False)] * 2)


class RouteTests(_MediaTokenCase):
    """/stream/<uuid>/live.m3u8 and its segments."""

    def setUp(self):
        super().setUp()
        self.cut = hlscut.Cut("One")
        self.cut._made = 2
        self.cut.segments.extend(hlscut.Segment(n, 4.0, b"SEG%d" % n, 0) for n in (7, 8))
        self.hub.cut = lambda uuid, ip, ua, who: (self.asked.append((uuid, who)), self.answer)[1]

        def cut_segment(uuid, seq, who):
            self.asked.append((uuid, who))
            data = self.cut.segment(seq)
            return (data, self.cut.ads) if data is not None else None

        self.hub.cut_segment = cut_segment
        self.asked, self.answer = [], (self.cut, False)

    def test_send_the_segment_before_scanning_for_ads(self):
        from app.server import Handler
        handler = mock.Mock(media_token="signed", query={})
        handler._cut_hub.return_value = self.hub
        handler._send_raw.side_effect = lambda *args: self.assertNotIn(7, self.cut.ads.segments)
        Handler.h_stream_live_segment(handler, "u1", "7")
        handler._send_raw.assert_called_once_with(200, b"SEG7", "video/mp2t")
        self.assertNotIn(7, self.cut.ads.segments)
        handler.query["ads"] = "1"
        Handler.h_stream_live_segment(handler, "u1", "7")
        self.assertIn(7, self.cut.ads.segments)

    def test_cut_marks_without_dates(self):
        with remote():
            master = self.get("/stream/u1/live.m3u8?t=1&ads=marks", self.token)[1]
            variant = self.get(master.splitlines()[-1])[1]
            self.assertNotIn("#EXT-X-PROGRAM-DATE-TIME:", variant)
            path = next(line for line in variant.splitlines() if line.startswith("live/7.ts?ads=marks&t="))
            self.assertEqual(self.get("/stream/u1/" + path), (200, "SEG7"))
            self.assertTrue(wait_for(lambda: 7 in self.cut.ads.segments))

    def test_a_signed_player_opts_in_to_dates(self):
        with remote():
            master = self.get("/stream/u1/live.m3u8?t=1&ads=1", self.token)[1]
            variant = self.get(master.splitlines()[-1])[1]
            self.assertIn("#EXT-X-PROGRAM-DATE-TIME:", variant)
            self.assertIn("live/7.ts?ads=1&t=", variant)

    def test_a_player_without_headers_plays(self):
        with remote():
            status, master = self.get("/stream/u1/live.m3u8?t=1", self.token)
            self.assertEqual((status, self.asked), (200, []))
            address = master.splitlines()[-1]
            text = self.get(address)[1]
            self.assertNotIn("#EXT-X-PROGRAM-DATE-TIME:", text)
            files = re.findall(r"^live/.*", text, re.M)
            self.assertRegex(files[0], r"^live/7\.ts\?t=.{20,}$")
            self.assertEqual([self.get("/stream/u1/" + f) for f in files], [(200, "SEG7"), (200, "SEG8")])
            self.assertEqual(self.get(address)[1], text)
            self.assertEqual(self.asked, [("u1", self.device_id)] * 4)
            for path in ("/stream/u1/live.m3u8", "/stream/u1/live/7.ts", "/stream/u2/live/7.ts" + files[0][9:]):
                self.assertEqual(self.get(path)[0], 401, path)

    def test_at_home_nobody_needs_a_token(self):
        self.assertNotIn("t=", self.get("/stream/u1/live.m3u8?t=1")[1])
        self.assertEqual(self.get("/stream/u1/live/8.ts"), (200, "SEG8"))
        self.assertEqual(self.get("/stream/u1/live/6.ts")[0], 404)

    def test_when_there_is_none(self):
        for answer in ((None, True), (None, False)):
            self.answer = answer
            self.assertEqual(self.get("/stream/u1/live.m3u8")[0], 503)
        self.answer = (self.cut, False)
        self.cut.refused = True
        self.assertEqual(self.get("/stream/u1/live.m3u8")[0], 415)

    def test_a_quality_limit_leaves_only_mpeg_ts(self):
        self.app.limit_of = lambda *viewer: (720, 0)
        self.assertEqual((self.get("/stream/u1/live.m3u8")[0], self.asked), (404, []))
        _status, rows = self.ask("GET", "/lineups/main/channels", self.token)
        self.assertFalse(any("hls_url" in s for row in rows for s in row["streams"]))


if __name__ == "__main__":
    unittest.main()
