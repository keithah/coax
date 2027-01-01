"""Manual replacement uses the new feed's live edge and the unsent queue."""

import ast
import unittest
from pathlib import Path


def engine_functions(engine, *names, **scope):
    # Both scripts start streaming on import. Load only the pure helpers.
    path = Path(__file__).resolve().parents[1] / "app" / "engine" / (engine + ".py")
    tree = ast.parse(path.read_text())
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    exec(compile(tree, str(path), "exec"), scope)
    return scope


class SwitchWindow(unittest.TestCase):
    def test_whole_segments_from_edge(self):
        window = engine_functions("hlsloop", "switch_window")["switch_window"]
        segments = [{"d": d} for d in (4, 2, 3, 1)]
        self.assertEqual(window(segments, 5.9, 4), segments[-2:])
        self.assertEqual(window(segments, 6, 4), segments[-3:])
        self.assertEqual(window(segments, 0, 4), [])
        self.assertEqual(window(segments, 15, 4), segments)

    def test_hls_stall_and_restart_replace_only_unsent_video(self):
        helpers = engine_functions("hlsloop", "manual_depth", "switch_window", DEADT=60)
        depth = helpers["manual_depth"]
        state = dict(oend=321, res=15, lead=5, input_age=20, t=100)
        self.assertEqual(depth(state, 103, 4), 30)
        self.assertEqual(depth(dict(state, input_age=None), 103, 4), 10)
        self.assertEqual(depth(dict(state, input_age=80), 103, 4), 70)
        state.update(res=5)
        segments = [{"d": 4}] * 15
        self.assertEqual(len(helpers["switch_window"](segments, depth(state, 103, 4), 4)), 5)
        self.assertEqual(depth(dict(state, input_age=0), 100, 4), 0)

    def test_partial_segment_and_unpublished_time_cannot_combine(self):
        helpers = engine_functions("hlsloop", "manual_depth", "switch_window", DEADT=60)
        segments = [{"d": 2, "n": n} for n in range(15)]
        state = dict(oend=42, res=29.1, lead=26, unsent=3.15, final=True,
                     input_age=1, t=100, loaded=100.1)
        for remaining in (3.15, 3.96):
            # Even when the display reserve rounds back to two full segments.
            state.update(unsent=remaining, res=round(remaining + 26, 1))
            depth = helpers["manual_depth"](state, 100.9, 2)
            self.assertEqual(helpers["switch_window"](segments, depth, 2), segments[-1:])
            # The replacement playlist took another period to arrive.
            depth = helpers["manual_depth"](state, 102.9, 2)
            self.assertEqual(helpers["switch_window"](segments, depth, 2), segments[-2:])

    def test_held_edge_and_unrelated_media_clocks(self):
        wrap = 2**33 / 90000
        skip = engine_functions("hlsloop", "switch_skip", "switch_window", "dif", WR=wrap)["switch_skip"]
        candidates = [{"d": 2}] * 3
        # One segment was partly sent. The provider has not published another.
        self.assertEqual(skip(candidates, 1.5, 2, 16, 10), 3)
        self.assertEqual(skip(candidates, 1.5, 2, 16, 12), 2)
        self.assertEqual(skip(candidates, 1.5, 2, 16, 16), 0)
        self.assertEqual(skip(candidates, 1.5, 2, 2, wrap - 2), 2)
        self.assertEqual(skip(candidates, 1.5, 2, 16, 777), 3)
        self.assertEqual(skip(candidates, 4, 2, None, None), 1)

    def test_chained_switch_preserves_original_clock_until_input(self):
        helpers = engine_functions("hlsloop", "switch_origin", "manual_depth", DEADT=60)
        origin, depth = helpers["switch_origin"], helpers["manual_depth"]
        old = origin(dict(oend=21, unsent=6, input_age=3, t=100, written_end=40), 100.5)
        empty = dict(oend=21, unsent=0, input_age=None, t=104, pending=old)
        chained = origin(empty, 105)
        self.assertEqual(chained["written_end"], 40)
        self.assertEqual(depth(chained, 105, 2), 13.5)
        paused = origin(dict(empty, pending=None, unsent=8, final=True), 105)
        self.assertEqual(depth(paused, 115, 2), 8)

    def test_periodic_save_may_precede_last_write(self):
        depth = engine_functions("hlsloop", "manual_depth", DEADT=60)["manual_depth"]
        state = dict(oend=321, unsent=6, input_age=0, t=100, loaded=100.125)
        self.assertEqual(depth(state, 101, 2), 5.875)
        self.assertEqual(depth(dict(state, final=True), 101, 2), 6)
        self.assertEqual(depth(dict(state, unsent=0), 101, 2), 0)
        self.assertEqual(depth(state, 201, 2), 65.875)

    def test_direct_hls_uses_published_window_without_output_clock(self):
        depth = engine_functions("hlsloop", "manual_depth", DEADT=60)["manual_depth"]
        state = dict(oend=None, segs=[], res=7, lead=2, t=100)
        self.assertIsNone(depth(state, 101, 2))
        state.update(segs=[[42, 2]])
        self.assertEqual(depth(state, 101, 2), 5)
        state.update(input_age=10)
        self.assertEqual(depth(state, 101, 2), 15)

    def test_ts_age_and_restart_are_counted_once(self):
        depth = engine_functions("tsloop", "manual_depth", FAILT=60)["manual_depth"]
        state = dict(res=10, lead=5, gage=20, t=100)
        self.assertEqual(depth(state, 103), 33)
        state.update(input_age=25, res=0)
        self.assertEqual(depth(state, 103), 28)
        self.assertEqual(depth(state, 150), 60)
        self.assertEqual(depth(dict(state, input_age=None), 103), 0)
        self.assertEqual(depth(dict(state, input_age=-1), 99), 0)

    def test_keyframes_across_wrap(self):
        wrap = 2**33 / 90000
        key = engine_functions("tsloop", "dif", "splice_key", WR=wrap, pests=lambda t: (224, t))["splice_key"]
        packets = [wrap - 3, None, wrap - 1, None, 1]
        keys = [0, 2, 4]
        self.assertEqual(key(keys, packets, -2, forward=True), 2)
        self.assertEqual(key(keys, packets, 0, forward=True), 4)
        self.assertEqual(key(keys, packets, 0, forward=False), 2)
        self.assertEqual(key(keys, packets, 2, forward=True), 4)
