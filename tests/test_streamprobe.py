"""Tests for app.streamprobe: which format differences would freeze a passthrough switch, and HLS parsing."""

import http.server
import threading
import time
import unittest
from unittest import mock

import requests

from app import streamprobe

H264 = {"video": "H.264 · 1920x1080 · 59.94 fps · 4.1 Mbps", "audio": "AAC-LC · 48 kHz stereo · 96 kbps"}


class FormatTest(unittest.TestCase):
    def test_bitrates_are_ignored(self):
        other = {"video": "H.264 · 1920x1080 · 59.94 fps · 3.2 Mbps", "audio": "AAC-LC · 48 kHz stereo · 128 kbps"}
        self.assertTrue(streamprobe.same(H264, other))

    def test_another_video_codec_differs(self):
        other = dict(H264, video="HEVC · 1920x1080 · 59.94 fps · 4.1 Mbps")
        self.assertFalse(streamprobe.same(H264, other))
        self.assertEqual(streamprobe.text(other), "HEVC · 1920x1080 · 59.94 fps, AAC-LC · 48 kHz stereo")

    def test_another_frame_rate_differs(self):
        self.assertFalse(streamprobe.same(H264, dict(H264, video="H.264 · 1920x1080 · 50 fps · 4.1 Mbps")))

    def test_another_resolution_differs(self):
        self.assertFalse(streamprobe.same(H264, dict(H264, video="H.264 · 1280x720 · 59.94 fps · 4.1 Mbps")))

    def test_another_audio_format_differs(self):
        for audio in ("HE-AAC · 48 kHz stereo · 96 kbps", "AAC-LC · 48 kHz 5.1 · 384 kbps",
                      "AAC-LC · 44.1 kHz stereo · 96 kbps", "Dolby Digital · 48 kHz 5.1 · 384 kbps", ""):
            with self.subTest(audio=audio):
                self.assertFalse(streamprobe.same(H264, dict(H264, audio=audio)))

    def test_missing_audio_on_the_other_stream_differs(self):
        self.assertFalse(streamprobe.same(H264, {"video": H264["video"]}))

    def test_a_field_the_sample_could_not_read_is_not_a_difference(self):
        # A short sample often lists the audio codec and no rate or layout: fmtprobe leaves out what it could not
        # read, and an unknown field must not refuse a switch the player would have survived.
        self.assertTrue(streamprobe.same(H264, dict(H264, audio="AAC-LC")))
        self.assertTrue(streamprobe.same(dict(H264, audio="AAC-LC"), H264))
        self.assertTrue(streamprobe.same(H264, dict(H264, video="H.264 · 1920x1080")))
        # A field both describe still decides, and a stream with no audio at all is still a loss of sound.
        self.assertFalse(streamprobe.same(H264, dict(H264, audio="HE-AAC")))
        self.assertFalse(streamprobe.same(H264, dict(H264, audio="AAC-LC · 44.1 kHz stereo")))
        self.assertFalse(streamprobe.same(H264, {"video": H264["video"]}))


class PlaylistTest(unittest.TestCase):
    MASTER = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=1280x720\nlow.m3u8\n"
              "#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080\nhigh.m3u8\n")
    MEDIA = "#EXTM3U\n#EXTINF:6.0,\na.ts\n#EXTINF:6.0,\nb.ts\n#EXTINF:6.0,\nc.ts\n"

    def test_master_playlist_picks_the_highest_bandwidth_variant(self):
        self.assertEqual(streamprobe._variant(self.MASTER), (4500000, "high.m3u8"))
        self.assertIsNone(streamprobe._variant(self.MEDIA))

    def test_media_playlist_segments_are_absolute(self):
        seg = streamprobe._segments(self.MEDIA, "http://panel/live/u/p/1/index.m3u8")
        self.assertEqual([u for _, u in seg], ["http://panel/live/u/p/1/a.ts", "http://panel/live/u/p/1/b.ts",
                                               "http://panel/live/u/p/1/c.ts"])

    def _describe(self, fmt, answers, url="http://panel/live/u/p/12345.ts"):
        got = {}
        calls = []

        def fake_get(session, url, proxies, deadline, limit):
            calls.append(url)
            body, final = answers.pop(0)
            return body, final

        def fake_probe(ff, data, dur):
            got["data"], got["dur"] = data, dur
            return {"video": "H.264 · 1920x1080 · 59.94 fps", "audio": "AAC-LC · 48 kHz stereo"}

        with mock.patch.object(streamprobe, "_get", fake_get), \
                mock.patch.object(streamprobe, "_ffmpeg", lambda: "ffmpeg"), \
                mock.patch("app.engine.fmtprobe.describe", fake_probe):
            out = streamprobe.describe(fmt, url, "")
        return out, got, calls

    def test_an_hls_stream_probes_the_newest_complete_segment(self):
        out, got, calls = self._describe("hls", [
            (self.MASTER.encode(), "http://panel/live/u/p/12345.m3u8"),
            (self.MEDIA.encode(), "http://panel/live/u/p/high/index.m3u8"),
            (b"segment-bytes", "http://panel/live/u/p/high/b.ts"),
        ])
        self.assertEqual(got["data"], b"segment-bytes")
        self.assertEqual(got["dur"], 6.0)
        self.assertEqual(calls[0], "http://panel/live/u/p/12345.m3u8")
        self.assertEqual(calls[-1], "http://panel/live/u/p/high/b.ts")
        self.assertIn("video", out)

    def test_a_provider_without_an_hls_form_is_probed_as_mpeg_ts(self):
        out, got, calls = self._describe("hls", [(b"\x47" * 188 * 9, "http://panel/live/u/p/12345.m3u8")])
        self.assertEqual(got["data"], b"\x47" * 188 * 9)
        self.assertEqual(len(calls), 1)
        self.assertIn("audio", out)

    def test_a_ts_stream_is_probed_through_its_own_address(self):
        out, got, calls = self._describe("ts", [(b"\x47" * 188 * 32, "http://panel/live/u/p/12345.ts")])
        self.assertEqual(got["data"], b"\x47" * 188 * 32)
        self.assertEqual(calls, ["http://panel/live/u/p/12345.ts"])
        self.assertIn("video", out)

    def test_a_playlist_without_segments_is_a_probe_error(self):
        with self.assertRaisesRegex(streamprobe.ProbeError, "no segments"):
            self._describe("hls", [(b"#EXTM3U\n#EXTINF:6.0,\n", "http://panel/live/u/p/s1.m3u8")])


class ErrorTextTest(unittest.TestCase):
    def test_an_error_is_never_cut(self):
        # Cut at 160 characters, an address lost the end of its login and the hub's masking no longer matched it.
        long = "x" * 150 + " http://panel/live/user/secretpassword/1.ts"
        self.assertEqual(streamprobe._short(OSError(long)), long)


class SlowSourceTest(unittest.TestCase):
    def test_a_trickling_source_cannot_hold_the_probe_past_its_deadline(self):
        # One byte at a time, slower than the deadline allows: read1 hands back what has arrived, so the bound is
        # the clock and not a 64 KiB chunk (the Switch button is waiting on this, holding the line it took).
        class Raw:
            def __init__(self):
                self.eof = False

            def read1(self, size, decode_content=False):
                time.sleep(0.02)
                return b"x"

        class Resp:
            status_code = 200
            url = "http://panel/live/u/p/1.ts"
            raw = Raw()

            def close(self):
                self.closed = True

        class Session:
            def __init__(self):
                self.resp = Resp()

            def get(self, *a, **kw):
                return self.resp

        started = time.monotonic()
        data, final = streamprobe._get(Session(), "http://panel/live/u/p/1.ts", None,
                                       started + 0.15, 64 * 1024 * 1024)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertLess(len(data), 64 * 1024, "it stopped at the deadline, not after a whole chunk")
        self.assertEqual(final, Resp.url)

    def test_a_trickled_gzip_answer_cannot_hold_the_probe_past_its_deadline(self):
        # A real server that answers gzip regardless and trickles a gzip header that never ends: decoding it made
        # read1 read again and again for decoded bytes, each read inside the read timeout, with no end.
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                try:
                    self.wfile.write(b"\x1f\x8b\x08\x08\x00\x00\x00\x00\x00\x03")   # FNAME set: a name follows
                    for _ in range(100):
                        self.wfile.write(b"a")
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        started = time.monotonic()
        data, _final = streamprobe._get(requests.Session(), "http://127.0.0.1:%d/x" % server.server_port, None,
                                        started + 0.3, 64 * 1024)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertTrue(data.startswith(b"\x1f\x8b"), "the bytes come back as sent")


if __name__ == "__main__":
    unittest.main()
