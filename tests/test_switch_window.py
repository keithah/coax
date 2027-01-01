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

    def test_keyframes_across_wrap(self):
        wrap = 2**33 / 90000
        key = engine_functions("tsloop", "dif", "splice_key", WR=wrap, pests=lambda t: (224, t))["splice_key"]
        packets = [wrap - 3, None, wrap - 1, None, 1]
        keys = [0, 2, 4]
        self.assertEqual(key(keys, packets, -2, forward=True), 2)
        self.assertEqual(key(keys, packets, 0, forward=True), 4)
        self.assertEqual(key(keys, packets, 0, forward=False), 2)
        self.assertEqual(key(keys, packets, 2, forward=True), 4)
