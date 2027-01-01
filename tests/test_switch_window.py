"""Manual replacement uses the new feed's live edge and the unsent queue."""

import ast
import re
import urllib.parse
from datetime import datetime
import unittest
from unittest import mock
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

        rounded = [{"d": 10}] * 3
        self.assertEqual(skip(rounded, 0, 10, 30.02, 10), 2)
        self.assertEqual(skip(rounded, 0, 10, 30.5, 10), 3)
        self.check_handoff_fetch()

    def test_dated_window(self):
        window = engine_functions("hlsloop", "dated_window", DEADT=60)["dated_window"]
        dated = [{"d": 2, "date": start} for start in (100, 102, 104)]
        self.assertEqual(window(dated, 0, 2, 102), dated[1:])
        self.assertEqual(window(dated, 0, 2, 105), [])
        self.assertEqual(window(dated, 0, 2, 102.2), dated[2:])
        for date in (0, 500, None):
            self.assertIsNone(window(dated, 0, 2, date))
        for stamp in (98, 103):
            self.assertIsNone(window([dated[0], dict(dated[1], date=stamp), dated[2]], 0, 2, 102))
        long = [{"d": 2, "date": n} for n in range(0, 80, 2)]
        self.assertEqual(window(long, 4, 2, 16), long[8:])
        self.assertIsNone(window(long, 4, 2, 14))

    def test_dated_playlist_handoff(self):
        self.check_handoff_fetch(dated=True)

    def check_handoff_fetch(self, dated=False):
        # Run the engine's handoff, playlist selection and fetch loop. Stop
        # immediately before decoder setup to record which segments survive.
        path = Path(__file__).resolve().parents[1] / "app/engine/hlsloop.py"
        tree = ast.parse(path.read_text())
        select = next(n for n in ast.walk(tree) if isinstance(n, ast.If)
                      and ast.unparse(n.test) == "last is None" and "manual_depth" in ast.unparse(n))
        loop = next(n for n in ast.walk(tree) if isinstance(n, ast.For) and ast.unparse(n.iter) == "enumerate(new)")
        stop = next(i for i, n in enumerate(loop.body) if isinstance(n, ast.If) and ast.unparse(n.test) == "q['m'] != cmap")
        loop.body = loop.body[:stop] + ast.parse("kept.append(n)").body
        batch = compile(ast.Module([select, loop], type_ignores=[]), str(path), "exec")
        if dated:
            body = next(n.body for n in ast.walk(tree) if isinstance(n, ast.Try)
                        and any(isinstance(stmt, ast.For) and ast.unparse(stmt.iter) == "L"
                                and "program_date" in ast.unparse(stmt) for stmt in n.body))
            start = next(i for i, stmt in enumerate(body) if ast.unparse(stmt) == "seq = 0")
            end = next(i for i, stmt in enumerate(body) if isinstance(stmt, ast.If)
                       and ast.unparse(stmt.test) == "not segs")
            parse = compile(ast.Module(body[start:end], type_ignores=[]), str(path), "exec")
        for probe in ([b"fresh"] if dated else [None, b"unrelated"]):
            with self.subTest(probe=probe):
                state = dict(oend=20, written_end=16, unsent=0, input_age=6, t=100)
                env = engine_functions(
                    "hlsloop", "handoff", "join", "dated_window", "switch_origin", "manual_depth", "switch_skip", "switch_window", "dif",
                    DEADT=60, WR=2**33 / 90000, time=mock.Mock(time=lambda: 100), mono=lambda: 100,
                    src="dead", cur="dead", ns=0, switch_state=state, last=None, gap=None, stalled=False,
                    drms=set, not_drm=lambda feeds, *_: feeds, fbad={}, AV1=set(), PXE=[0], mark=lambda _: 1,
                    ref=str, ROUTES={}, probe=lambda *_: True, PR=[0], BZN={}, INPUT=mock.Mock(),
                    log=mock.Mock(), inc=mock.Mock(), save=mock.Mock(), seen=[], bad=set(), dq=[], rq=[],
                    tgt=2, hasseq=True, segs=[dict(n=i, p=str(i), d=2) for i in range(12)],
                    fetch=mock.Mock(side_effect=[probe, b"fresh"]), tix=lambda _: ([], 777), kept=[])
                if dated:
                    # A rounded ten-second segment was written. Its successor
                    # starts 24 ms early and the replacement is already ahead.
                    state.update(written_date=110, input_age=0, final=True)
                    env["switch_state"] = env["switch_origin"](state, 100)
                    env.update(datetime=datetime, re=re, up=urllib.parse, r=mock.Mock(url="http://test/"),
                               L="""#EXTM3U
#EXT-X-MEDIA-SEQUENCE:0
#EXT-X-TARGETDURATION:10
#EXT-X-PROGRAM-DATE-TIME:1970-01-01T00:01:10Z
#EXTINF:10,
0.ts
#EXT-X-PROGRAM-DATE-TIME:1970-01-01T00:01:20
#EXTINF:10,
1.ts
#EXT-X-PROGRAM-DATE-TIME:1970-01-01T00:01:30Z
#EXTINF:10,
2.ts
#EXT-X-DISCONTINUITY
#EXTINF:10,
3.ts
#EXT-X-PROGRAM-DATE-TIME:1970-01-01T01:01:49.976+01:00
#EXTINF:10,
4.ts
#EXTINF:10,
5.ts""".splitlines())
                    exec(parse, env)
                    self.assertEqual([q["date"] for q in env["segs"]], [70, None, 90, None, 109.976, 119.976])
                env["handoff"]("410", fl=["dead", "backup"])
                self.assertEqual(env["cur"], "backup")
                if dated:
                    env.update(skip=0, depth=None)
                    exec(batch, env)
                    self.assertEqual(env["kept"], [4, 5])
                    continue
                for end in (12, 12, 13):
                    env.update(skip=0, depth=None)
                    if end == 13:
                        env["segs"].append(dict(n=12, p="12", d=2))
                    exec(batch, env)
                    self.assertEqual(env["kept"], [12] if end == 13 else [])
                self.assertEqual([c.args[0]["n"] for c in env["fetch"].call_args_list], [9, 12])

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
