"""The HLS script runs on import, so load just its clock calculation."""

import ast
from pathlib import Path
import unittest


def load_clock():
    path = Path(__file__).resolve().parents[1] / "app/engine/hlsloop.py"
    tree = ast.parse(path.read_text())
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "takeover_time"]
    namespace = {}
    exec(compile(tree, str(path), "exec"), namespace)
    return namespace["takeover_time"]


takeover_time = load_clock()


class TakeoverClock(unittest.TestCase):
    def test_aac_flush_at_30_seconds(self):
        # Observed last AAC DTS on the primary. FFmpeg adds 1.4 s of
        # mux delay to the engine's 1.4 s offset on both tracks.
        last = 2951520
        video = round((takeover_time(30, "aac") + 2.8) * 90000)
        first = video - 1920
        self.assertGreaterEqual(first, last + 1920)
        self.assertEqual(video - first, 1920)

    def test_frame_padding_and_priming_survive_mux_rounding(self):
        for codec, frame, delay in (("aac", 1024, 1024), ("ac3", 1536, 256)):
            for end in (0, 33.1011, 437.99249, 10000.5558):
                with self.subTest(codec=codec, end=end):
                    start = round(takeover_time(end, codec), 3)
                    gap = (start - end) * 48000 - delay - frame
                    self.assertGreaterEqual(gap, 0)
                    self.assertLess(gap, 48 * 1.5)
