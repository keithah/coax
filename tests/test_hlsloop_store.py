"""Unit tests for hlsloop's segment-store bookkeeping (no engine process).

hlsloop.py is a script that runs its fetch loop at import, so the store's pure parts
(window/output-seq accounting, GC, reconcile) are exercised by exec'ing just the store
section in a namespace with a temp SEGSTORE. The loop's own wiring (fetch order, state
resume) is covered by the serving-layer tests in test_hdhomerun.py.
"""

import collections
import json
import os
import re
import tempfile
import threading
import time
import unittest
from unittest import mock

from app.engine.inputclock import InputClock
from app.guide import output

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "app", "engine", "hlsloop.py")


def load_store(segstore):
    with open(SRC) as source:
        src = source.read()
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

    def test_a_restart_on_another_line_is_no_break(self):
        # Each line has its own login in the stream's address.
        # "main": the engine died after a failover, before it served the backup.
        for served, expected in (("line a", ([False], 0)), ("main", ([1], 1))):
            ns = load_store(self.dir)
            ns["SEGSTORE"] = self.dir
            ns["store_reconcile"]([[40, 6.0], [41, 6.0]], False, 42, 0, served, 5, [5, served, {"p1": 5}], None, [],
                                  same=("line a", "line b"))
            self.assertEqual(self.fetch(ns, [("p1", 5), ("p2", 5)], ["p2"], "line b"), expected)

    def fetch(self, ns, rows, new, stream="main"):
        """Fetch and serve the segments of `rows` ((path, break number in the playlist)) named in `new`."""
        segs = [{"n": n, "p": p, "x": x} for n, (p, x) in enumerate(rows)]
        fresh = [q for q in segs if q["p"] in new]
        ns["store_breaks"](segs, fresh, stream)
        for q in fresh:
            ns["store_fetched"](q, stream)
            ns["store_seg"](q["n"], 6.0, b"A", stream, q["x"])
        return [len(e) > 2 and e[2] for e in ns["store_win"]][-len(fresh):], ns["store_dseq"][0] + ns["store_marks"]()

    def test_a_break_of_the_source_is_marked_and_counted_as_the_source_does(self):
        # Kodi pairs the video with a separate audio track by this count: a break only one of them has stopped it.
        ns = self.ns
        self.assertEqual(self.fetch(ns, [("a", 7), ("b", 7), ("c", 8)], "abc"), ([False, False, 1], 8))
        self.assertEqual(ns["store_dseq"][0], 7)                        # it starts at the source's number
        self.assertEqual(self.fetch(ns, [("c", 8), ("d", 8), ("e", 10)], "de"), ([False, 2], 10))   # one was skipped whole
        ns["store_brk"][1] = None                                       # the source opened a new session, counting from 0
        self.assertEqual(self.fetch(ns, [("d", 0), ("e", 2), ("f", 2), ("g", 3)], "fg"), ([False, 1], 11))
        self.assertEqual(ns["store_brk"][1], 8)                         # what the relayed audio's count needs added
        self.assertEqual(self.fetch(ns, [("x", 0), ("y", 1)], "xy", "backup"), ([1, 1], 13))        # a failover is one break
        ns["store_brk"][1] = None                                       # reopened, and nothing in it is known
        self.assertEqual(self.fetch(ns, [("k", 4), ("l", 4)], "kl", "backup"), ([False, False], 13))

    def test_a_restart_goes_on_with_the_count_of_breaks(self):
        self.fetch(self.ns, [("a", 2), ("b", 3)], "ab")
        brk = [self.ns["store_brk"][0], self.ns["store_brk"][2], dict(self.ns["store_nos"])]
        ns = load_store(self.dir)
        ns["SEGSTORE"] = self.dir
        ns["store_reconcile"](self.ns["store_win"], False, self.ns["store_next"][0], self.ns["store_dseq"][0], "main",
                              self.ns["store_sx"][0], brk)
        self.assertEqual(self.fetch(ns, [("a", 0), ("b", 1), ("c", 1), ("d", 2)], "cd"), ([False, 1], 4))

    def test_a_restart_with_the_reserve_unserved_counts_its_breaks_once(self):
        brk = [2, "main", {"a": 0, "b": 0, "c": 1, "d": 2}]     # a was served, the rest was fetched and lost
        self.ns["store_reconcile"]([], False, 5, 0, "main", 0, brk)
        self.ns["store_brk"][:], self.ns["store_sx"][0] = [2, None, "main"], 0
        self.ns["store_nos"].update(brk[2])
        self.assertEqual(self.fetch(self.ns, [("b", 0), ("c", 1), ("d", 2)], "bcd")[1], 2)

    def test_an_ad_played_before_does_not_set_the_count(self):
        ns = self.ns
        self.fetch(ns, [("s1", 0), ("ad", 1), ("s2", 2), ("ad2", 3)], ["s1", "ad", "s2", "ad2"])
        ns["store_brk"][1] = None       # an outage longer than the playlist: all it lists is new, the same ad too
        self.assertEqual(self.fetch(ns, [("t1", 3), ("ad", 4), ("s9", 5)], ["t1", "ad", "s9"])[1], 5)
        self.assertEqual(ns["store_brk"][1], 0)

    def test_a_restart_does_not_number_below_the_segment_served_last(self):
        self.ns["store_brk"][:], self.ns["store_sx"][0] = [2, None, "main"], 1
        self.ns["store_nos"].update({"ad": 1, "s": 2})
        rows = [{"n": n, "p": p, "x": x} for n, (p, x) in enumerate([("ad", 1), ("s", 2), ("ad", 3)])]
        self.ns["store_breaks"](rows, rows, "main")
        self.assertEqual([q["x"] for q in rows], [1, 2, 3])

    def test_with_separate_audio_the_playlist_starts_where_the_sources_does(self):
        # A section whole in the video but cut in the audio: Kodi waited for the rest of the sound for good.
        ns = self.ns
        for n in range(8):
            ns["store_seg"](n, 6.0, b"A", "main", n // 3)
        first = ns["store_win"][0][0]
        ns["store_up"][0] = tuple((n, 6.0) for n in range(4, 9))
        self.assertIsNone(ns["store_first"]())      # no separate audio: all that is kept
        ns["store_mst"][0] = ("main", ['#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="E",URI="a.m3u8"'], "http://a/")
        self.assertEqual(ns["store_first"](), first + 4)
        state = {"segs": ns["store_win"], "dseq": 0, "tgt": 6, "from": first + 4}
        text = output.variant_playlist(state)
        self.assertIn("MEDIA-SEQUENCE:%d\n#EXT-X-DISCONTINUITY-SEQUENCE:1\n#EXTINF" % (first + 4), text)
        self.assertEqual((text.count("DISCONTINUITY\n"), text.count(".ts")), (1, 4))
        ns["store_up"][0] = ((90, 6.0),)            # the source is far ahead: three at least
        self.assertEqual(ns["store_first"](), first + 5)

    def test_the_playlist_never_starts_further_back_than_it_did(self):
        ns, audio = self.ns, ("main", ['#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="E",URI="a.m3u8"'], "http://a/")
        for n in range(12):
            ns["store_seg"](n, 6.0, b"A", "main", n // 3)
        first = ns["store_win"][0][0]
        ns["store_up"][0], ns["store_mst"][0] = tuple((n, 6.0) for n in range(7, 13)), audio
        self.assertEqual(ns["store_first"](), first + 7)
        ns["store_mst"][0] = ("backup", [], "http://b/")            # a stream without separate audio
        self.assertEqual(ns["store_first"](), first + 7)
        ns["store_mst"][0], ns["store_up"][0] = audio, tuple((n, 6.0) for n in range(4, 13))
        self.assertEqual(ns["store_first"](), first + 7)
        again = load_store(self.dir)
        again["SEGSTORE"] = self.dir
        again["store_reconcile"](ns["store_win"], False, ns["store_next"][0], 0, "main", 3, None, ns["store_first"](), list(ns["store_ns"].items()))
        self.assertEqual(again["store_first"](), first + 7)         # the engine restarted and has read nothing yet
        again["store_mst"][0], again["store_up"][0] = audio, tuple((n, 6.0) for n in range(8, 14))
        self.assertEqual(again["store_first"](), first + 8)

    def test_a_stream_is_new_until_one_of_its_segments_is_fetched(self):
        ns = self.ns
        self.fetch(ns, [("a", 5)], "a")
        for _ in range(2):      # the first try at its first segment failed, and the master was read again
            ns["store_brk"][1] = None
            q = {"n": 0, "p": "x", "x": 0}
            ns["store_breaks"]([q], [q], "backup")
            self.assertEqual(q["x"], 6)

    def test_a_source_that_jumps_in_its_count_is_one_break(self):
        self.fetch(self.ns, [("a", 0)], "a")
        self.assertEqual(self.fetch(self.ns, [("b", 40), ("c", 41)], "bc"), ([1, 1], 2))
        self.assertEqual(self.ns["store_sx"][0], 2)

    def test_a_new_init_segment_keeps_the_count_of_breaks(self):
        self.fetch(self.ns, [("a", 0), ("b", 1)], "ab")
        self.ns["store_reinit"](b"INIT")
        self.assertEqual(self.fetch(self.ns, [("b", 1), ("c", 2)], "c"), ([False], 2))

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

    def test_saved_store_id_survives_only_a_warm_restart(self):
        with open(SRC) as source:
            src = source.read()
        startup = src[src.index("last = None", src.index("# Optional HLS serving store")):src.index("def beat():")]
        state = os.path.join(self.dir, "state.json")
        segments = os.path.join(self.dir, "segments")

        def restart():
            ns = load_store(segments)
            ns.update(SEGSTORE=segments, st=state, collections=collections, threading=threading, json=json,
                      INPUT=InputClock(ns["log"]), mono=lambda: 123.5, ns=0,
                      admarks=mock.Mock(), src="main", cur="main", RSW=60, RST=True, VIEWER=None, LIMIT=None,
                      AOUT=[()], TRANSCODE=False, DRMS={}, Qs=[0], off=0, xb=0, pk=1, skf=False, tout=0, tgt=6)
            exec(startup, ns)
            return ns

        ns = restart()
        ns["store_seg"](104, 6.0, b"A", "main")
        ns["switch_state"] = {"unsent": 6, "input_age": 3}
        ns["save"]()
        with open(state) as f:
            self.assertEqual(json.load(f)["pending"], ns["switch_state"])
        ns["INPUT"].accepted(121.0, 4, 0)
        ns["ns"] = 1
        with mock.patch("time.monotonic", return_value=123.5):
            ns["save"]()
        with open(state) as f:
            saved = json.load(f)
        self.assertIsNone(saved["pending"])
        self.assertEqual(saved["store_mono"], 123.5)
        self.assertEqual(saved["input_age"], 2.5)
        self.assertTrue(saved["store_id"])
        self.assertEqual(saved["store_id"], ns["store_id"][0])
        warm = restart()
        self.assertEqual(warm["store_win"], ns["store_win"])
        self.assertEqual(warm["store_id"][0], saved["store_id"])
        with mock.patch("time.time", return_value=saved["t"] + 61):
            cold = restart()
        self.assertEqual(cold["store_win"], [])
        self.assertTrue(cold["store_id"][0])
        self.assertNotEqual(cold["store_id"][0], saved["store_id"])

    def test_only_a_resumed_window_keeps_its_ad_clock(self):
        ns = self.ns
        ns["store_reconcile"]([], False, 0)
        first = ns["store_id"][0]
        self.assertTrue(first)
        ns["store_reconcile"]([[10, 6]], False, 11, resumed_id=first)
        self.assertEqual(ns["store_id"][0], first)
        ns["store_reconcile"]([], False, 0, resumed_id=first)
        self.assertNotEqual(ns["store_id"][0], first)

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
