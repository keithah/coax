"""The HLS script runs on import, so load its writer and clock calculation."""

import ast
from collections import deque
from contextlib import nullcontext
from pathlib import Path
import unittest
from unittest.mock import Mock


def load_writer():
    path = Path(__file__).resolve().parents[1] / "app/engine/hlsloop.py"
    tree = ast.parse(path.read_text())
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in ("takeover_time", "writer")]
    namespace = {}
    exec(compile(tree, str(path), "exec"), namespace)
    return namespace


takeover_time = load_writer()["takeover_time"]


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

    def test_writer_keeps_video_time_across_two_takeovers(self):
        # A fresh hand switch, two automatic switches, then an ordinary restart.
        # Each segment fits in one writer iteration. Only the first three
        # remux requests change feeds.
        env = load_writer()
        queue = deque()
        for i in range(4):
            queue.append((["remux", "switch", 0, None] + (["new"] if i < 3 else []), i))
            queue.append((["seg", bytes(188), 1., i, None, 0, None], i))
        offsets, saved = [], []

        def remux(why, ofs=None):
            offsets.append(ofs if ofs is not None else env["tout"] + 1.4 - env["ADJ"][0])
            env["ADJ"][0] = 0.
            env["RP"][0] = None

        def save():
            saved.append(env["tout"])
            env["SV"][0] = True
            env["run"] = bool(queue)

        env.update(run=True, mono=lambda: 0., fst=0., wlead=0., tout=30., inputclock=Mock(),
                   log=self.fail, ff=None, ql=nullcontext(), Q=queue, Qs=[4.], RQ=[],
                   TRANSCODE=True, ns=0, SEGSTORE=False, AQ={}, FEED=Mock(), SV=[False],
                   RP=[None, 0.], SWP=[False], VIEWER=None, rtgt=lambda: 10., CL=5.,
                   TC_LEAD=5., xb=0., clcap=lambda: 5., tgt=1., kfo=lambda *_: 0,
                   avlead=Mock(side_effect=[.1, .6, .02, .1]), pests=lambda _: None,
                   AOUT=[("aac",)], ADJ=[0.], remux=remux, put=Mock(), SPA=1., save=save)
        env["writer"]()

        first = takeover_time(31., "aac")
        second = takeover_time(first + .6 + 1., "aac")
        end = second + .02 + 1.
        self.assertEqual(saved, [31., first + .6 + 1., end, end + 1.])
        self.assertEqual(offsets, [30. + 1.4 - .1, first + 1.4, second + 1.4, end + 1.4 - .1])
