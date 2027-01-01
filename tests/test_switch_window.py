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
        self.assertEqual(window(segments, 0, 4), segments[-1:])
        self.assertEqual(window(segments, 15, 4), segments)

    def test_hls_stall_and_restart_replace_only_unsent_video(self):
        helpers = engine_functions("hlsloop", "manual_depth", "switch_window", DEADT=60)
        depth = helpers["manual_depth"]
        state = dict(oend=321, res=15, lead=5, input_age=20, t=100)
        self.assertEqual(depth(state, 103), 33)
        self.assertEqual(depth(dict(state, input_age=None), 103), 10)
        self.assertEqual(depth(dict(state, input_age=80), 103), 70)
        state.update(res=5)
        segments = [{"d": 4}] * 15
        self.assertEqual(len(helpers["switch_window"](segments, depth(state, 103), 4)), 5)
        self.assertEqual(depth(dict(state, input_age=0), 100), 0)

    def test_direct_hls_uses_published_window_without_output_clock(self):
        depth = engine_functions("hlsloop", "manual_depth", DEADT=60)["manual_depth"]
        state = dict(oend=None, segs=[], res=7, lead=2, t=100)
        self.assertIsNone(depth(state, 101))
        state.update(segs=[[42, 2]])
        self.assertEqual(depth(state, 101), 5)
        state.update(input_age=10)
        self.assertEqual(depth(state, 101), 16)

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
