"""coax makes the Plex control videos once, never over an existing one, and never fails start-up."""
import os
import shutil
import subprocess
import tempfile
import unittest

from app.plexserver import control


class ControlVideoTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.calls = []

    def fake_ffmpeg(self, cmd, **_kw):
        self.calls.append(cmd)
        with open(cmd[-1], "wb") as fh:
            fh.write(b"video")

    def test_both_videos_made_once(self):
        made = control.ensure(self.root, run=self.fake_ffmpeg)
        self.assertEqual(sorted(os.path.relpath(p, self.root) for p in made),
                         sorted([control.MOVIE, control.EPISODE]))
        self.assertEqual(len(self.calls), 1)   # one clip, copied
        self.assertEqual(control.ensure(self.root, run=self.fake_ffmpeg), [])
        self.assertEqual(len(self.calls), 1)

    def test_an_existing_video_is_kept(self):
        mine = os.path.join(self.root, control.MOVIE)
        os.makedirs(os.path.dirname(mine))
        with open(mine, "wb") as fh:
            fh.write(b"mine")
        control.ensure(self.root, run=self.fake_ffmpeg)
        with open(mine, "rb") as fh:
            self.assertEqual(fh.read(), b"mine")
        self.assertTrue(os.path.isfile(os.path.join(self.root, control.EPISODE)))

    def test_problems_are_logged_not_raised(self):
        def broken(cmd, **_kw):
            raise subprocess.CalledProcessError(1, cmd)
        self.assertEqual(control.ensure(self.root, run=broken), [])
        self.assertEqual(control.ensure(os.path.join(self.root, "missing")), [])


if __name__ == "__main__":
    unittest.main()
