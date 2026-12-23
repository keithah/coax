"""Unit tests for hlsloop's segment-store bookkeeping (no engine process).

hlsloop.py is a script that runs its fetch loop at import, so the store's pure parts
(window/output-seq accounting, GC, reconcile) are exercised by exec'ing just the store
section in a namespace with a temp SEGSTORE. The loop's own wiring (fetch order, state
resume) is covered by the serving-layer tests in test_hdhomerun.py.
"""

import os
import re
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "app", "engine", "hlsloop.py")


def load_store(segstore):
    src = open(SRC).read()
    start = src.index("# Optional HLS serving store")
    end = src.index("last = None", start)
    code = src[start:end]
    # The section reads its dir from SEGSTORE and logs through log(); provide both.
    ns = {"os": os, "time": time, "SEGSTORE": segstore, "log": lambda _m: None}
    # HLS serving off unless the test opts in: default namespace has no SEGSTORE use until set.
    exec(code, ns)
    return ns


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ns = load_store(self.dir)
        # The exec'd section derives SEGSTORE from the environment; point it at our dir.
        self.ns["SEGSTORE"] = self.dir

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def files(self):
        return sorted(os.listdir(self.dir)) if os.path.isdir(self.dir) else []

    def test_how_far_the_served_video_is_behind_the_source(self):
        ns = self.ns
        ns.update(wlast=None, Qs=[12.0])
        self.assertIsNone(ns["store_behind"]())                 # nothing served yet: not "in step"
        ns["store_seg"](11, 6.0, b"A", "main")
        ns["wlast"] = 11
        self.assertIsNone(ns["store_behind"]())                 # resumed, and the playlist is not read yet
        ns["store_up"][0] = tuple((n, 6.0) for n in range(10, 16))
        ns["wlast"] = 11
        self.assertEqual(ns["store_behind"](), 24.0)            # 12 to 15, fetched or not
        ns["wlast"] = 500                                       # the provider started its numbers over
        self.assertEqual(ns["store_behind"](), 12.0)

    def test_a_segment_of_another_stream_is_marked_and_counted_when_it_leaves(self):
        ns = self.ns
        for n in range(3):
            ns["store_seg"](100 + n, 6.0, b"A", "main")
        ns["store_seg"](7, 6.0, b"B", "backup")                 # the failover
        ns["store_seg"](8, 6.0, b"B", "backup")
        self.assertEqual(ns["store_win"], [[0, 6.0], [1, 6.0], [2, 6.0], [3, 6.0, 1], [4, 6.0]])
        self.assertEqual(ns["store_dseq"][0], 0)
        for n in range(ns["STORE_MAX"]):                        # the marked segment slides out of the window
            ns["store_seg"](9 + n, 6.0, b"B", "backup")
        self.assertEqual(([e for e in ns["store_win"] if len(e) > 2], ns["store_dseq"][0]), ([], 1))
        # a restart resumes the window and the count; without the last segment's stream the first one is marked
        win, dseq = [list(e) for e in ns["store_win"]], ns["store_dseq"][0]
        fresh = load_store(self.dir)
        fresh["SEGSTORE"] = self.dir
        fresh["store_reconcile"](win[:-1] + [win[-1] + [1]], False, None, dseq)
        self.assertEqual((len(fresh["store_win"][-1]), fresh["store_dseq"][0]), (3, 1))
        fresh["store_seg"](50, 6.0, b"C", "backup")
        self.assertEqual(len(fresh["store_win"][-1]), 3)

    def test_a_restart_on_the_same_stream_is_no_break(self):
        # Marked, Kodi's picture never came back on a channel with a separate audio track, which has no such mark.
        for stream, marks in (("main", []), ("backup", [1])):
            ns = load_store(self.dir)
            ns["SEGSTORE"] = self.dir
            ns["store_reconcile"]([[40, 6.0], [41, 6.0]], False, 42, 0, "main")
            ns["store_seg"](500, 6.0, b"A", stream)
            self.assertEqual(ns["store_win"][-1], [42, 6.0] + marks)

    def test_a_cold_start_never_numbers_below_the_last_session(self):
        # A player still on the last session's playlist waits for a number past the one it has.
        ns = self.ns
        ns["store_reconcile"]([], False, 0)
        first = ns["store_seg"](1, 6.0, b"A", "main")
        with mock.patch("time.time", return_value=time.time() + 60):
            again = load_store(self.dir)
            again["SEGSTORE"] = self.dir
            again["store_reconcile"]([], False, 0)
        self.assertGreater(again["store_seg"](1, 6.0, b"A", "main"), first + 9)   # 60 s of 6 s segments
        again["store_reconcile"]([], False, first + 1000)   # resumed right after a new init had emptied the window
        self.assertEqual(again["store_next"][0], first + 1000)

    def test_held_segments_are_served_only_when_published(self):
        # The fetch loop holds a segment on disk; the writer publishes it at real-time pace. What is held is the
        # reserve: Channels DVR plays at the newest segment of the playlist, so it must not see these yet.
        ns = self.ns
        for n in (104, 105, 106, 107):
            self.assertTrue(ns["store_hold"](n, 6.0, b"S%d" % n, "main"))
        self.assertEqual((ns["store_win"], self.files()), ([], ["q1.ts", "q2.ts", "q3.ts", "q4.ts"]))
        self.assertEqual(ns["store_publish"](104), 0)
        self.assertEqual((ns["store_win"], self.files()), ([[0, 6.0]], ["0.ts", "q2.ts", "q3.ts", "q4.ts"]))
        # 105 never reached the writer (a handoff dropped it from the queue): its file goes, 106 is seq 1
        self.assertEqual(ns["store_publish"](106), 1)
        self.assertEqual((ns["store_win"], self.files()), ([[0, 6.0], [1, 6.0]], ["0.ts", "1.ts", "q4.ts"]))
        with open(os.path.join(self.dir, "1.ts"), "rb") as f:
            self.assertEqual(f.read(), b"S106")
        # 108 was never held (its write failed) but is still queued: 107, held before the writer got there, stays
        self.assertIsNone(ns["store_publish"](108))
        self.assertEqual((ns["store_win"], self.files()), ([[0, 6.0], [1, 6.0]], ["0.ts", "1.ts", "q4.ts"]))
        self.assertEqual(ns["store_publish"](107), 2)

    def test_the_window_runs_three_target_durations_ahead_and_never_under_six_seconds(self):
        ns = self.ns
        ns["tgt"] = 10
        self.assertEqual(ns["store_lead"](), 30.0)
        ns["tgt"] = 1
        self.assertEqual(ns["store_lead"](), 6.0)

    def test_failed_write_does_not_advance_window_or_output_seq(self):
        ns = self.ns
        self.assertEqual(ns["store_seg"](104, 6.0, b"A"), 0)
        # A store that refuses writes: the window and the next seq stay where they were.
        ns["SEGSTORE"] = os.path.join(self.dir, "nope", "deeper")
        # Make the dir read-only-ish by replacing it with a file: makedirs/open must fail.
        with open(os.path.join(self.dir, "blocker"), "wb") as f:
            f.write(b"x")
        ns["SEGSTORE"] = os.path.join(self.dir, "blocker")
        self.assertIsNone(ns["store_seg"](105, 6.0, b"B"))
        self.assertEqual(ns["store_win"], [[0, 6.0]])
        self.assertEqual(ns["store_next"][0], 1)
        # And a failed init write never sets the flag.
        self.assertFalse(ns["store_init_put"](b"init"))
        self.assertFalse(ns["store_init"][0])

    def test_output_seq_stable_across_skipped_upstream_segment(self):
        ns = self.ns
        # Upstream 104 stores, 105 is skipped (never stored), 106 stores: output seqs stay
        # contiguous, so sliding the window can never renumber 106's file.
        self.assertEqual(ns["store_seg"](104, 6.0, b"A"), 0)
        self.assertEqual(ns["store_seg"](106, 6.0, b"C"), 1)
        self.assertEqual(ns["store_win"], [[0, 6.0], [1, 6.0]])
        self.assertEqual(self.files(), ["0.ts", "1.ts"])
        # Eviction keeps identity: after 0 leaves, 1 is still seq 1 with its file intact.
        ns["store_seg"](107, 6.0, b"D")
        win = ns["store_window_add"]([[1, 6.0]], 2, 6.0)
        self.assertEqual(win, [])                      # nothing evicted under the cap
        big = [[i, 6.0] for i in range(ns["STORE_MAX"])]
        self.assertEqual(ns["store_window_add"](big, 99, 6.0), [0])
        self.assertEqual(big[0], [1, 6.0])             # seq 1 never renumbers

    def test_window_eviction_bounds_the_store(self):
        ns = self.ns
        for i in range(35):
            ns["store_seg"](100 + i, 6.0, b"X")
        self.assertEqual(len(ns["store_win"]), 30)
        self.assertEqual(len([f for f in self.files() if f.endswith(".ts")]), 30)

    def test_store_reinit_keeps_last_window_when_init_store_fails(self):
        ns = self.ns
        ns["store_seg"](104, 6.0, b"A")
        self.assertTrue(ns["store_init_put"](b"old-init"))
        # Point the store at an unwritable path: reinit must not clear the good window.
        ns["SEGSTORE"] = os.path.join(self.dir, "blocker2")
        with open(os.path.join(self.dir, "blocker2"), "wb") as f:
            f.write(b"x")
        self.assertFalse(ns["store_reinit"](b"new-init"))
        self.assertEqual(ns["store_win"], [[0, 6.0]])
        self.assertTrue(ns["store_init"][0])

    def test_store_reinit_replaces_window_after_storing(self):
        ns = self.ns
        ns["store_seg"](104, 6.0, b"A")
        self.assertTrue(ns["store_reinit"](b"new-init"))
        self.assertEqual(ns["store_win"], [])
        self.assertTrue(ns["store_init"][0])
        self.assertEqual(self.files(), ["init.mp4"])

    def test_reconcile_adopts_resumed_window_and_deletes_stale(self):
        ns = self.ns
        for name in ("0.ts", "1.ts", "999.ts", "init.mp4", "junk.tmp"):
            with open(os.path.join(self.dir, name), "wb") as f:
                f.write(b"X")
        ns["store_reconcile"]([[0, 6.0], [1, 6.0]], True, 2)
        self.assertEqual(self.files(), ["0.ts", "1.ts", "init.mp4"])
        self.assertEqual(ns["store_win"], [[0, 6.0], [1, 6.0]])
        self.assertEqual(ns["store_next"][0], 2)
        # Next stored segment continues the output sequence, never reusing a live file.
        self.assertEqual(ns["store_seg"](200, 6.0, b"Z"), 2)

    def test_reconcile_without_resume_clears_everything(self):
        ns = self.ns
        for name in ("5.ts", "6.ts", "init.mp4"):
            with open(os.path.join(self.dir, name), "wb") as f:
                f.write(b"X")
        ns["store_reconcile"]([], False, 0)
        self.assertEqual(self.files(), [])
        self.assertEqual(ns["store_win"], [])
        self.assertFalse(ns["store_init"][0])


if __name__ == "__main__":
    unittest.main()
