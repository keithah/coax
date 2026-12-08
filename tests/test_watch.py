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


def run_pipe(path, fmt):
    pipe = watch.Pipe(chunks_of(path), fmt, "cpu")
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


@needs_ff
class WatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def path(self, name="in.ts"):
        return os.path.join(self.tmp.name, name)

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
        real = watch.command

        def fake(info, hw, fmt, n=0):
            return ["/bin/sh", "-c", "exit 3"] if n == 0 else real(info, hw, fmt, n)

        with mock.patch.object(watch, "command", fake), mock.patch.object(watch, "attempt_count", lambda i, h: 2):
            pipe, data = run_pipe(self.path(), "mp4")
        s, _ = streams(data, self.tmp.name)
        self.assertEqual(s["video"]["codec_name"], "h264")


if __name__ == "__main__":
    unittest.main()
