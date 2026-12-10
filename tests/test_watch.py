import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from app import watch

FF = shutil.which("ffmpeg")
needs_ff = unittest.skipUnless(FF and shutil.which("ffprobe"), "ffmpeg is not installed")


def make_ts(path, video, audio, size="320x180", seconds=6):
    cmd = [FF, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
           "testsrc2=s=%s:r=25:d=%d" % (size, seconds)]
    if audio:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:d=%d" % seconds]
    cmd += ["-c:v", video[0]] + video[1:]
    if audio:
        cmd += ["-c:a", audio[0]] + audio[1:]
    cmd += ["-f", "mpegts", path]
    subprocess.run(cmd, check=True)


def chunks_of(path, size=65536):
    with open(path, "rb") as handle:
        while True:
            data = handle.read(size)
            if not data:
                return
            yield data


def run_pipe(path, fmt, hevc=False):
    pipe = watch.Pipe(chunks_of(path), fmt, "cpu", hevc=hevc)
    pipe.start()
    data = b"".join(pipe.chunks())
    pipe.close()
    return pipe, data


def streams(data, directory):
    out = os.path.join(directory, "out.bin")
    with open(out, "wb") as handle:
        handle.write(data)
    result = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", out],
                            capture_output=True, check=True)
    info = json.loads(result.stdout)
    return {s["codec_type"]: s for s in info["streams"]}, info["format"]["format_name"]


def make_multi_ts(path, tracks, seconds=4):
    """A TS with H.264 and one sine audio track per (frequency, language, disposition) in tracks, in that order."""
    cmd = [FF, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=%d" % seconds]
    for freq, _lang, _disp in tracks:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=%d:d=%d" % (freq, seconds)]
    cmd += ["-map", "0:v"] + sum([["-map", "%d:a" % (i + 1)] for i in range(len(tracks))], [])
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac"]
    for i, (_freq, lang, disp) in enumerate(tracks):
        cmd += ["-metadata:s:a:%d" % i, "language=%s" % lang, "-disposition:a:%d" % i, disp or "0"]
    cmd += ["-f", "mpegts", path]
    subprocess.run(cmd, check=True)


def tone(data, directory):
    """The frequency (Hz) of the sound in an output: zero crossings of its first channel over two seconds."""
    out = os.path.join(directory, "tone.bin")
    with open(out, "wb") as handle:
        handle.write(data)
    pcm = subprocess.run([FF, "-v", "error", "-i", out, "-ss", "1", "-t", "2", "-map", "0:a:0", "-ac", "1",
                          "-ar", "48000", "-f", "s16le", "-"], capture_output=True, check=True).stdout
    samples = [int.from_bytes(pcm[i:i + 2], "little", signed=True) for i in range(0, len(pcm) - 1, 2)]
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if (a < 0) != (b < 0))
    return crossings / 2 / (len(samples) / 48000)


@needs_ff
class WatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def path(self, name="in.ts"):
        return os.path.join(self.tmp.name, name)

    def test_hevc_is_copied_as_hvc1_to_a_browser_that_plays_it_and_never_to_vlc(self):
        if "libx265" not in subprocess.run([FF, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout:
            self.skipTest("ffmpeg has no libx265")
        make_ts(self.path(), ["libx265", "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=none"], ["aac"])
        pipe, data = run_pipe(self.path(), "mp4", hevc=True)
        self.assertEqual(pipe.how(), "copied")
        s, _ = streams(data, self.tmp.name)
        self.assertEqual((s["video"]["codec_name"], s["video"]["codec_tag_string"]), ("hevc", "hvc1"))
        for fmt, hevc in (("mp4", False), ("ts", True)):
            pipe, data = run_pipe(self.path(), fmt, hevc=hevc)
            self.assertEqual(pipe.how(), "converted (CPU)")
            self.assertEqual(streams(data, self.tmp.name)[0]["video"]["codec_name"], "h264")

    def test_h264_is_copied_and_audio_is_aac_stereo(self):
        make_ts(self.path(), ["libx264", "-preset", "ultrafast"], ["ac3", "-ac", "6", "-b:a", "384k"])
        pipe, data = run_pipe(self.path(), "mp4")
        self.assertEqual(pipe.info["video"], "h264")
        self.assertIn("-c:v", watch.command(pipe.info, "cpu", "mp4"))
        cmd = watch.command(pipe.info, "cpu", "mp4")
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertIn(b"moof", data)
        s, _ = streams(data, self.tmp.name)
        self.assertEqual(s["video"]["codec_name"], "h264")
        self.assertEqual(s["audio"]["codec_name"], "aac")
        self.assertEqual(s["audio"]["channels"], 2)
        self.assertEqual(s["audio"]["sample_rate"], "48000")

    def test_mpeg2_is_converted_to_h264(self):
        make_ts(self.path(), ["mpeg2video", "-b:v", "4M"], ["mp2"], size="1280x720", seconds=3)
        pipe, data = run_pipe(self.path(), "mp4")
        self.assertEqual(pipe.info["video"], "mpeg2video")
        s, _ = streams(data, self.tmp.name)
        self.assertEqual(s["video"]["codec_name"], "h264")
        self.assertEqual(s["video"]["height"], 720)
        self.assertEqual(s["audio"]["codec_name"], "aac")

    def test_hevc_is_converted(self):
        make_ts(self.path(), ["libx265", "-preset", "ultrafast"], ["aac"])
        pipe, data = run_pipe(self.path(), "mp4")
        s, _ = streams(data, self.tmp.name)
        self.assertEqual(s["video"]["codec_name"], "h264")

    def test_no_audio_gets_a_silent_track(self):
        make_ts(self.path(), ["libx264", "-preset", "ultrafast"], None)
        pipe, data = run_pipe(self.path(), "mp4")
        self.assertFalse(pipe.info["audio"])
        s, _ = streams(data, self.tmp.name)
        self.assertEqual(s["audio"]["codec_name"], "aac")

    def test_ts_output_for_vlc(self):
        make_ts(self.path(), ["libx264", "-preset", "ultrafast"], ["ac3"])
        pipe, data = run_pipe(self.path(), "ts")
        s, fmt = streams(data, self.tmp.name)
        self.assertEqual(fmt, "mpegts")
        self.assertEqual(s["video"]["codec_name"], "h264")
        self.assertEqual(s["audio"]["codec_name"], "aac")

    def test_close_kills_ffmpeg(self):
        make_ts(self.path(), ["libx264", "-preset", "ultrafast"], ["aac"], seconds=2)
        with open(self.path(), "rb") as handle:
            blob = handle.read()
        closed = []

        class Source:
            def __iter__(self):
                return self

            def __next__(self):
                time.sleep(0.01)
                return blob[:65536 * 2] if not closed else b""

            def close(self):
                closed.append(True)

        pipe = watch.Pipe(Source(), "mp4", "cpu")
        pipe.start()
        pid = pipe.proc.pid
        reader = threading.Thread(target=lambda: [None for _ in pipe.chunks()], daemon=True)
        reader.start()
        time.sleep(0.5)
        pipe.close()
        pipe.close()
        deadline = time.time() + 2
        gone = False
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                gone = True
                break
            time.sleep(0.05)
        self.assertTrue(gone)
        self.assertTrue(closed)
        reader.join(2)
        pipe.feeder.join(2)
        self.assertFalse(pipe.feeder.is_alive())

    def test_probe_waits_for_a_slow_first_byte(self):
        # The engine's first output can take seconds; the probe window starts at the first chunk, not at start().
        # One 64 KB chunk of 1080p MPEG-2 reads as 59.94 fps, and one cut mid-stream holds no PAT/PMT at all.
        subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=s=1920x1080:r=30000/1001:d=6", "-f", "lavfi", "-i", "sine=frequency=440:d=6",
                        "-c:v", "mpeg2video", "-b:v", "8M", "-c:a", "ac3", "-f", "mpegts", self.path()], check=True)
        with open(self.path(), "rb") as handle:
            blob = handle.read()
        for skip in (0, 188 * 5000):
            with self.subTest(skip=skip):
                def slow():
                    time.sleep(3.5)
                    for at in range(skip, len(blob), 65536):
                        yield blob[at:at + 65536]
                        time.sleep(0.02)

                pipe = watch.Pipe(slow(), "mp4", "cpu")
                try:
                    pipe.start()
                finally:
                    pipe.close()
                self.assertEqual(pipe.info["video"], "mpeg2video")
                self.assertAlmostEqual(pipe.info["fps"], 29.97, places=2)
                self.assertTrue(pipe.info["audio"])

    def test_probe_skips_the_hubs_null_packets_before_the_stream(self):
        # While a source starts (a DRM bridge answers "starting"), the hub sends null packets for seconds. A window
        # of them alone found no picture or sound: the watch converted on the CPU with silence.
        from app.hub import NUL_PKT
        subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=s=640x360:r=30:d=6", "-f", "lavfi", "-i", "sine=frequency=440:d=6",
                        "-c:v", "libx264", "-c:a", "aac", "-f", "mpegts", self.path()], check=True)
        with open(self.path(), "rb") as handle:
            blob = handle.read()

        def late():
            for _ in range(35):
                yield NUL_PKT * 7
                time.sleep(0.1)
            for at in range(0, len(blob), 65536):
                yield blob[at:at + 65536]
                time.sleep(0.02)

        pipe = watch.Pipe(late(), "mp4", "cpu")
        try:
            pipe.start()
        finally:
            pipe.close()
        self.assertEqual(pipe.info["video"], "h264")
        self.assertTrue(pipe.info["audio"])
        self.assertEqual(pipe.how(), "copied")

    def test_audio_in_the_users_language(self):
        # Settings > Transcode "Audio language", as the engine picks: that language when the stream has it, else the
        # main track's; never an audio description track while another plays.
        make_multi_ts(self.path(), [(440, "eng", ""), (1000, "spa", "")])
        for language, hz in (("spa", 1000), ("es", 1000), ("", 440), ("fra", 440)):
            with self.subTest(language=language):
                pipe = watch.Pipe(chunks_of(self.path()), "mp4", "cpu", language=language)
                pipe.start()
                data = b"".join(pipe.chunks())
                pipe.close()
                self.assertAlmostEqual(tone(data, self.tmp.name), hz, delta=30)

    def test_audio_description_is_never_chosen_over_another_track(self):
        make_multi_ts(self.path(), [(1000, "spa", "visual_impaired"), (440, "eng", ""), (1500, "spa", "")])
        pipe = watch.Pipe(chunks_of(self.path()), "mp4", "cpu", language="spa")
        pipe.start()
        data = b"".join(pipe.chunks())
        pipe.close()
        self.assertEqual([t["main"] for t in pipe.info["audio_tracks"]], [False, True, True])
        self.assertAlmostEqual(tone(data, self.tmp.name), 1500, delta=30)
        make_multi_ts(self.path(), [(1000, "eng", "visual_impaired"), (440, "spa", "")])
        pipe = watch.Pipe(chunks_of(self.path()), "mp4", "cpu", language="eng")
        pipe.start()
        data = b"".join(pipe.chunks())
        pipe.close()
        self.assertAlmostEqual(tone(data, self.tmp.name), 440, delta=30)

    def test_audio_track_choice(self):
        t = lambda lang, main=True: {"lang": lang, "main": main}   # noqa: E731
        self.assertEqual(watch.audio_track([], "spa"), 0)
        self.assertEqual(watch.audio_track([t("eng"), t("spa")], "spa"), 1)
        self.assertEqual(watch.audio_track([t("eng"), t("spa")], "SPA"), 1)
        self.assertEqual(watch.audio_track([t("eng"), t("spa")], ""), 0)
        self.assertEqual(watch.audio_track([t("eng", False), t("spa")], "eng"), 1)        # AD loses to another
        self.assertEqual(watch.audio_track([t("eng", False), t("eng", False)], "eng"), 0)  # only AD: it plays
        self.assertEqual(watch.audio_track([t("eng", False), t("fra"), t("")], "deu"), 1)  # the main track's
        self.assertEqual(watch.audio_track([t("fra"), t("fre")], "fr"), 0)
        self.assertEqual(watch.audio_track([t("und"), t("ger")], "deu"), 1)

    def test_audio_track_with_the_most_channels_in_its_group(self):
        # As the engine: within the chosen group the most channels win, then Dolby, then the earlier track; a stereo
        # secondary track listed before the 5.1 main track does not play.
        t = lambda lang, ch, codec="aac", main=True: {"lang": lang, "channels": ch, "codec": codec, "main": main}  # noqa: E731
        self.assertEqual(watch.audio_track([t("eng", 2), t("eng", 6)], ""), 1)
        self.assertEqual(watch.audio_track([t("eng", 2), t("eng", 6)], "eng"), 1)
        self.assertEqual(watch.audio_track([t("eng", 6, "aac"), t("eng", 6, "eac3")], ""), 1)
        self.assertEqual(watch.audio_track([t("eng", 2, "ac3"), t("eng", 2, "ac3")], ""), 0)
        self.assertEqual(watch.audio_track([t("eng", 2), t("eng", 6), t("spa", 2)], "spa"), 2)   # language first
        self.assertEqual(watch.audio_track([t("eng", 2), t("eng", 6, main=False)], "eng"), 0)  # never an extra track

    def test_probe_reads_channels_and_codec_of_each_audio_track(self):
        subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=3",
                        "-f", "lavfi", "-i", "sine=frequency=440:d=3", "-f", "lavfi", "-i", "sine=frequency=1000:d=3",
                        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "libx264", "-preset", "ultrafast",
                        "-c:a:0", "aac", "-ac:a:0", "2", "-c:a:1", "ac3", "-ac:a:1", "6", "-metadata:s:a:0", "language=eng",
                        "-metadata:s:a:1", "language=eng", "-f", "mpegts", self.path()], check=True)
        with open(self.path(), "rb") as handle:
            info = watch.probe(handle.read())
        self.assertEqual([(t["channels"], t["codec"]) for t in info["audio_tracks"]], [(2, "aac"), (6, "ac3")])
        pipe = watch.Pipe(chunks_of(self.path()), "mp4", "cpu", language="eng")
        pipe.start()
        pipe.close()
        self.assertEqual(pipe.info["audio_index"], 1)

    def test_audio_track_language_codes_as_the_engine_reads_them(self):
        # The engine's canon: providers' own codes for a language count as it (esp for Spanish, jap, chn, nob...).
        t = lambda lang: {"lang": lang, "main": True}   # noqa: E731
        for tag, setting in (("esp", "spa"), ("esp", "es"), ("jap", "jpn"), ("chn", "zho"), ("nob", "nor"), ("sve", "swe")):
            with self.subTest(tag=tag, setting=setting):
                self.assertEqual(watch.audio_track([t("eng"), t(tag)], setting), 1)

    def test_audio_track_without_the_engine_module(self):
        # If the engine's language module cannot load, a watch still plays: tags are compared as written
        # (lowercased, "und" as untagged), not a failed watch.
        t = lambda lang: {"lang": lang, "main": True}   # noqa: E731
        with mock.patch.object(watch.importlib, "import_module", side_effect=ImportError("no aslots")), \
                self.assertLogs("coax.watch", level="WARNING"):
            self.assertEqual(watch.audio_track([t("eng"), t("spa")], "SPA"), 1)
            self.assertEqual(watch.audio_track([t("und"), t("eng")], "fra"), 0)   # untagged main track
            self.assertEqual(watch.audio_track([t("eng"), t("und")], "fra"), 0)
            self.assertEqual(watch.audio_track([t("eng"), t("spa")], ""), 0)

    def test_command_maps_the_chosen_audio_track(self):
        info = {"video": "h264", "height": 720, "fps": 25.0, "audio": True, "audio_index": 2}
        cmd = watch.command(info, "cpu", "mp4")
        self.assertIn("0:a:2", cmd)
        self.assertNotIn("0:a:0", cmd)

    def test_hevc_is_copied_only_for_a_browser_that_plays_it(self):
        info = {"video": "hevc", "profile": "Main", "height": 720, "fps": 25.0, "audio": True}
        self.assertEqual(watch.attempts(info, "cpu")[-1][0], "cpu")
        cmd = watch.command(dict(info, browser_hevc=True), "cpu", "mp4")
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-tag:v") + 1], "hvc1")
        self.assertNotIn("-tag:v", watch.command({"video": "h264", "height": 720, "fps": 25.0, "audio": True}, "cpu", "mp4"))
        # A copy ffmpeg cannot make is converted next; 4K HEVC is never copied.
        ways = watch.attempts(dict(info, browser_hevc=True), "cpu")
        self.assertEqual([w[0] for w in ways], ["copy", "cpu"])
        cmd = watch.command(dict(info, browser_hevc=True), "cpu", "mp4", 1, ways)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "libx264")
        self.assertNotIn("-tag:v", cmd)
        for other in ({"height": 2160}, {"height": 0}, {"profile": "Rext"}):
            self.assertEqual(watch.attempts(dict(info, browser_hevc=True, **other), "cpu")[0][0], "cpu")

    def test_command_has_no_login(self):
        cmd = watch.command({"video": "h264", "height": 720, "fps": 25.0, "audio": True}, "cpu", "mp4")
        self.assertIn("pipe:0", cmd)
        self.assertNotIn("http", " ".join(cmd))

    def test_command_decodes_dolby_at_its_own_levels(self):
        cmd = watch.command({"video": "h264", "height": 720, "fps": 25.0, "audio": True}, "cpu", "mp4")
        at = cmd.index("-drc_scale:a")
        self.assertEqual(cmd[at + 1], "0")
        self.assertLess(at, cmd.index("-i"))
        self.assertEqual(cmd[cmd.index("-i") + 1], "pipe:0")

    def test_generator_source_is_closed_while_blocked(self):
        make_ts(self.path(), ["libx264", "-preset", "ultrafast"], ["aac"], seconds=2)
        with open(self.path(), "rb") as handle:
            blob = handle.read()
        done = threading.Event()

        def gen():
            try:
                while True:
                    time.sleep(1)
                    yield blob
            finally:
                done.set()

        pipe = watch.Pipe(gen(), "mp4", "cpu")
        pipe.start()
        threading.Thread(target=lambda: [None for _ in pipe.chunks()], daemon=True).start()
        time.sleep(1.2)   # the feeder is inside next(), asleep
        pipe.close()
        self.assertTrue(done.wait(3))

    def test_next_attempt_runs_when_the_first_fails(self):
        make_ts(self.path(), ["mpeg2video", "-b:v", "1M"], ["mp2"], seconds=2)
        real, real_attempts = watch.command, watch.attempts

        def fake(info, hw, fmt, n=0, ways=None):
            return ["/bin/sh", "-c", "exit 3"] if n == 0 else real(info, hw, fmt, n, ways)

        with mock.patch.object(watch, "command", fake), \
                mock.patch.object(watch, "attempts", lambda i, h: real_attempts(i, h) * 2):
            pipe, data = run_pipe(self.path(), "mp4")
        s, _ = streams(data, self.tmp.name)
        self.assertEqual(s["video"]["codec_name"], "h264")

    def test_next_attempt_waits_for_a_slow_source_read(self):
        # The first way fails while the feeder waits seconds for the next chunk: the next way still runs.
        subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=s=160x120:r=25:d=1", "-c:v", "libx264", "-preset", "ultrafast", "-f", "mpegts",
                        self.path()], check=True)
        with open(self.path(), "rb") as handle:
            blob = handle.read()
        self.assertLess(len(blob), 60000)     # fits a pipe: the failing way never blocks the feeder's write

        def gen():
            yield blob
            until = time.monotonic() + 0.5
            while time.monotonic() < until:
                time.sleep(0.05)
                yield b""
            time.sleep(6.5)                    # longer than the old 5 s wait, within a source's stall limits
            yield blob

        real, real_attempts = watch.command, watch.attempts

        def fake(info, hw, fmt, n=0, ways=None):
            return ["/bin/sh", "-c", "sleep 1; exit 3"] if n == 0 else real(info, hw, fmt, n, ways)

        with mock.patch.object(watch, "command", fake), mock.patch.object(watch, "PROBE_SECONDS", 0.2), \
                mock.patch.object(watch, "attempts", lambda i, h: real_attempts(i, h) * 2):
            pipe = watch.Pipe(gen(), "ts", "cpu")
            pipe.start()
            data = b"".join(pipe.chunks())
            pipe.close()
        self.assertEqual(pipe._way, 1)
        self.assertGreater(len(data), 0)


class PipeStartTest(unittest.TestCase):
    def test_stop_during_the_first_read_closes_the_source(self):
        # Stop arrives while start() is inside the source: close() cannot close a running generator, so start does.
        inside, release, done = threading.Event(), threading.Event(), threading.Event()

        def gen():
            try:
                inside.set()
                release.wait(5)
                yield b"\x47" * 188
                yield b"\x47" * 188
            finally:
                done.set()

        pipe = watch.Pipe(gen(), "mp4", "cpu")
        starter = threading.Thread(target=pipe.start, daemon=True)
        starter.start()
        self.assertTrue(inside.wait(5))
        pipe.close()
        self.assertFalse(done.is_set())
        release.set()
        starter.join(5)
        self.assertFalse(starter.is_alive())
        self.assertIsNone(pipe.proc)
        self.assertTrue(done.wait(1))


if __name__ == "__main__":
    unittest.main()
