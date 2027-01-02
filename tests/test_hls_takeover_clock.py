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
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in ("takeover_time", "writer", "tpos", "tix")]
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
        self.assertLess(first, last + 2 * 1920)  # no full AAC frame missing at the splice

    def test_frame_padding_and_priming_survive_mux_rounding(self):
        for codec, frame, delay in (("aac", 1024, 1024), ("ac3", 1536, 256)):
            for end in (0, 33.1011, 437.99249, 10000.5558):
                with self.subTest(codec=codec, end=end):
                    start = round(takeover_time(end, codec), 3)
                    gap = (start - end) * 48000 - delay - frame
                    self.assertGreaterEqual(gap, 0)
                    self.assertLess(gap, 48 * 1.5)

    def run_writer(self, queue, **settings):
        env = load_writer()
        offsets, saved = [], []

        def remux(why, ofs=None):
            offsets.append(ofs if ofs is not None else env["tout"] + 1.4 - env["ADJ"][0])
            env["SPA"] = env["SPD"]
            env["ADJ"][0] = 0.
            env["RP"][0] = None

        def save():
            saved.append(env["tout"])
            env["boundaries"].append((env["put"].call_count, env["written_end"], env["written_date"]))
            env["SV"][0] = True
            env["run"] = bool(queue)

        env.update(written_end=20., written_date=1699999999., boundaries=[], run=True, mono=lambda: 0., fst=0., wlead=0., tout=30., inputclock=Mock(),
                   log=self.fail, ff=None, ql=nullcontext(), Q=queue, Qs=[sum(it[2] for it, _ in queue)], RQ=[],
                   TRANSCODE=True, ns=0, SEGSTORE=False, AQ={}, FEED=Mock(), SV=[False],
                   RP=[None, 0.], SWP=[False], VIEWER=None, rtgt=lambda: 10., CL=5.,
                   TC_LEAD=5., xb=0., clcap=lambda: 5., tgt=1., kfo=lambda *_: 0,
                   avlead=Mock(side_effect=[.1, .6, .02, .1]), pests=lambda _: None,
                   AOUT=[("aac",)], ADJ=[0.], remux=remux, put=Mock(), SPA=1., SPD=1., save=save)
        env.update(settings)
        env["writer"]()
        self.assertAlmostEqual(env["Qs"][0], 0.)
        return env, offsets, saved

    def test_writer_skips_whole_chunk_then_partial_prefix(self):
        # Two packets per iteration. The fourth packet starts the new video.
        for index, skipped in ((None, .015), ([(0, 0.), (376, .1), (564, .3), (199 * 188, .99)], .3)):
            with self.subTest(index=index):
                queue = deque([(["remux", "switch", 0, None, "new"], 0),
                               (["seg", bytes(200 * 188), 1., 0, None, 0, index, 40. if index else None, 1700000000.], 0),
                               (["remux", "restart", 0, None], 1),
                               (["seg", bytes(188), 1., 1, None, 0, None, None, None], 1)])
                env, offsets, saved = self.run_writer(
                    queue, mono=lambda: 1., SV=[True], SPD=1.05, kfo=Mock(side_effect=[None, 564, 0]))
                # Save once before the first keyframe, then at each segment end.
                self.assertEqual(env["boundaries"], [(0, 20., 1699999999.),
                                                    (99, 41. if index else None, 1700000001.),
                                                    (100, None, None)])
                start = takeover_time(30., "aac")
                lead = (1. - skipped) * 1.05
                self.assertAlmostEqual(env["wlead"], lead)
                self.assertAlmostEqual(offsets[0], start + 1.4)
                self.assertEqual(saved[0], 30.)
                self.assertAlmostEqual(saved[1], start + .1 + lead)
                self.assertAlmostEqual(offsets[1], saved[1] + 1.4 - .6)
                self.assertEqual(sum(len(call.args[0]) for call in env["put"].call_args_list), 198 * 188)

    def test_rate_change_sends_prefix_at_old_speed(self):
        queue = deque([(["seg", bytes(200 * 188), 1., 0, None, 0, None, None, 1700000000.], 0)])
        env, offsets, saved = self.run_writer(
            queue, RP=["rate change", 0.], SPA=1.05, kfo=lambda *_: 188)
        boundary = 30. + .005 * 1.05
        self.assertAlmostEqual(offsets[0], boundary + 1.4 - .1)
        self.assertAlmostEqual(saved[0], boundary + .995)
        self.assertEqual(sum(len(call.args[0]) for call in env["put"].call_args_list), 200 * 188)

    def test_writer_keeps_video_time_across_two_takeovers(self):
        # A fresh hand switch, two automatic switches, then an ordinary restart.
        # Each segment fits in one writer iteration. Only the first three
        # remux requests change feeds.
        queue = deque()
        for i in range(4):
            queue.append((["remux", "switch", 0, None] + (["new"] if i < 3 else []), i))
            queue.append((["seg", bytes(188), 1., i, None, 0, None, None, 1700000000. + i], i))
        env, offsets, saved = self.run_writer(
            queue, tix=Mock(side_effect=[([(0, 0.)], pts) for pts in (10., 90., 20., 21.)]))
        self.assertEqual(env["written_end"], 22.)
        self.assertEqual(env["written_date"], 1700000004.)

        first = takeover_time(31., "aac")
        second = takeover_time(first + .6 + 1., "aac")
        end = second + .02 + 1.
        self.assertEqual(saved, [31., first + .6 + 1., end, end + 1.])
        self.assertEqual(offsets, [30. + 1.4 - .1, first + 1.4, second + 1.4, end + 1.4 - .1])
