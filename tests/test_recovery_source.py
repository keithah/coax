"""The fetcher, writer and output pump can each be on a different source."""
import ast
import collections
import io
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import hub
from app.engine.inputclock import InputClock
from tests.test_recovery import VIDEO


class SourceTests(unittest.TestCase):
    def replay(self, engine):
        s = hub.Session(hub.Hub(lambda: {}), {"id": 7}, {"id": "a"}, {}, {"stream_id": "1"}, "", "", "")
        s.proc = s.video_proc = SimpleNamespace()

        def event(line):
            s.proc.stderr = io.BytesIO(f"[{engine} stream] {line}\n".encode())
            s._pump_stderr(s.proc)

        def video(start, end):
            for t in range(start, end):
                with mock.patch("app.share.time.monotonic", return_value=t):
                    s.share._keep(VIDEO)

        # Both scripts start playback on import. Run their enqueue functions
        # alone to control exactly when the writer catches up.
        path = Path(hub.__file__).parent / "engine" / (engine + ".py")
        tree = ast.parse(path.read_text())
        tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "enq"]
        clock = InputClock(event)
        queue = collections.deque()
        env = dict(INPUT=clock, Q=queue, Qs=[0], ql=threading.Lock(), nrx=[0])
        exec(compile(tree, str(path), "exec"), env)
        enqueue = env["enq"]
        clock.accepted(0, 4, 20)
        enqueue(["seg", b"a", 10])
        video(0, 5)
        clock.switch()
        s.cur_key = ("b", "2")
        clock.accepted(5, 4, 10)
        enqueue(["seg", b"b", 5])
        old, new = SimpleNamespace(), SimpleNamespace()
        clock.feeding(old, queue.popleft()[1])
        clock.feeding(new, queue.popleft()[1])
        clock.sent(old)
        video(5, 12)
        clock.accepted(11, 4, 4)
        totals = s.recovery.snapshot()
        self.assertEqual(totals["covered_stalls"], 0)
        self.assertEqual(totals["failovers"], 0)
        self.assertIsNone(totals["minimum_reserve_seconds"])

        # B has no usable output before C takes over. A late B write
        # cannot confirm C.
        clock.switch()
        s.cur_key = ("c", "3")
        clock.accepted(12, 4, 5)
        clock.sent(new)
        event("@output 1")
        video(12, 18)
        self.assertEqual(s.recovery.snapshot()["failovers"], 0)
        current = SimpleNamespace()
        clock.feeding(current, clock.revision)
        clock.sent(current)
        video(18, 21)
        self.assertEqual(s.recovery.snapshot()["failovers"], 0)
        video(21, 23)
        self.assertEqual(s.recovery.snapshot()["failovers"], 1)
        clock.accepted(22, 4, 10)
        self.assertEqual(s.recovery.snapshot()["covered_stalls"], 0)
        video(23, 29)
        clock.accepted(28, 4, 3)
        self.assertEqual(s.recovery.snapshot()["covered_stalls"], 1)

    def test_hls(self):
        self.replay("hlsloop")

    def test_ts(self):
        self.replay("tsloop")
