"""Replay shared output separately from engine and Status activity."""
import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import hub, server, share
from app.engine.inputclock import HlsReserve, InputClock
from tests.web_node import source

VIDEO = b"\x47\x41\x00\x10\x00\x00\x01\xe0" + bytes(180)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.h = hub.Hub(lambda: {"channels": [{"id": 7}], "providers": []})
        self.h.history_dir = folder.name
        self.s = self.session()
        self.r = self.s.recovery

    def session(self):
        s = hub.Session(self.h, {"id": 7}, {"id": "a"}, {}, {"stream_id": "1"}, "", "", "")
        s.proc = s.video_proc = object()
        return s

    def keep(self, at, data=VIDEO):
        with mock.patch("app.share.time.monotonic", return_value=at):
            self.s.share._keep(data)

    def test_video_pes_with_adaptation_and_shifted_chunk(self):
        # Seven adaptation bytes carry the PCR flag and a six-byte clock.
        packet = VIDEO[:3] + b"\x30\x07\x10" + bytes(6) + VIDEO[4:-8]
        self.assertEqual(len(packet), 188)
        self.assertTrue(share._video_start(packet, 0))
        chunk = hub.NUL_PKT[53:] + packet
        self.assertTrue(share._video_start(chunk, 53))
        self.assertFalse(share._video_start(chunk, 52))
        self.assertFalse(share._video_start(packet[3:], 3))

    def test_video_pes_requires_payload_start(self):
        embedded = VIDEO[:4] + b"\xff" + VIDEO[4:-1]
        self.assertFalse(share._video_start(embedded, 0))
        self.assertFalse(share._video_start(VIDEO.replace(b"\x41", b"\x01"), 0))
        self.assertFalse(share._video_start(VIDEO[:3] + b"\x20\x00" + VIDEO[4:-1], 0))
        self.assertTrue(share._video_start(embedded + VIDEO, 0))

    def test_output(self):
        self.keep(0, VIDEO.replace(b"\xe0", b"\xc0"))
        self.assertIsNone(self.r.snapshot()["recoveries"])
        self.keep(1)
        self.s.no_video = 10
        for t in range(2, 9):
            self.keep(t, hub.NUL_PKT)
        self.s.screen = object()
        for t in range(9, 14):
            self.keep(t)
        self.s.screen = None
        self.s.no_video = 0
        old = self.s.proc
        self.s.cur_key = ("b", "2")
        self.keep(14)
        self.s.proc = self.s.video_proc = object()
        self.s.cur_key = ("c", "3")
        self.keep(15)
        self.r.output(old, self.s.cur_key, 19, True)
        self.assertEqual(self.r.snapshot()["failovers"], 0)
        for t in range(16, 22):
            self.keep(t)
        self.assertEqual(self.r.snapshot()["failovers"], 1)
        self.assertEqual(self.r.snapshot()["recoveries"], 1)
        self.s.cur_key = ("d", "4")
        self.r.manual(self.s.cur_key)
        for t in range(22, 30):
            self.keep(t)
        self.assertEqual(self.r.snapshot()["failovers"], 1)

    def test_manual_switch_recovers_measured_interruption_without_failover(self):
        self.keep(0)
        for t in range(1, 8):
            self.r.output(self.s.proc, self.s.cur_key, t, False)
        self.s.cur_key = ("b", "2")
        self.r.manual(self.s.cur_key)
        for t in range(8, 14):
            self.keep(t)
        self.assertEqual(self.r.snapshot()["recoveries"], 1)
        self.assertEqual(self.r.snapshot()["failovers"], 0)

    def test_filler_spans_failed_handoff_until_confirmed_video(self):
        proc = self.s.proc
        self.keep(0)
        self.r.output(proc, self.s.cur_key, 1, False)
        for revision, start, end in ((1, 2, 4), (2, 4, 7)):
            key = self.s.cur_key = ("b", str(revision))
            self.r.input_event(proc, key, f"@handoff {revision}")
            for at in range(start, end):
                self.r.output(proc, key, at, False)
        self.r.input_event(object(), key, "@output 2")
        self.r.input_event(proc, key, "@output 1")
        for at in range(7, 12):
            self.r.output(proc, key, at, True)
        self.assertEqual(self.r.snapshot()["recoveries"], 0)
        self.assertEqual(self.r.snapshot()["failovers"], 0)
        self.r.input_event(proc, key, "@output 2")
        for at in range(12, 15):
            self.r.output(proc, key, at, True)
        self.assertEqual(self.r.snapshot()["recoveries"], 0)
        self.r.output(proc, key, 15, True)
        self.assertEqual(self.r.snapshot(), dict(covered_stalls=None, covered_seconds=None,
                         reserve_exhaustions=0, minimum_reserve_seconds=None, recoveries=1, failovers=1))

    def test_switch_counts_only_automatic_failover(self):
        refs = [{"provider": "a", "stream_id": str(i)} for i in range(1, 4)]
        self.s.line_id = "main"
        self.h._config = lambda: {"channels": [{"id": 7, "streams": refs}],
                                  "providers": [{"id": "a", "lines": [{"id": "main"}]}]}
        self.h._stream_url = lambda provider, line, sid: "http://example.invalid/" + sid
        self.h._sessions.append(self.s)
        self.keep(1)

        def confirm(start, sid, total):
            self.assertEqual(self.s.cur_key, ("a", sid))
            self.s.switch_msg = None  # the copy loop consumed the message before restarting
            self.s.proc = self.s.video_proc = object()
            for t in range(start, start + 8):
                self.keep(t)
            self.assertEqual(self.r.snapshot()["failovers"], total)

        with mock.patch.object(self.s, "_kill"):
            self.h.switch(7, 0, "a", "2")
            confirm(2, "2", 0)
            refs[1]["disabled"] = True
            self.h.feed_disabled(7, "a", "2")
            confirm(10, "1", 0)
            self.h.switch(7, 0, "a", "3", why="Lost video")
            confirm(18, "3", 1)

    def pump(self, engine, records):
        self.s.proc.stderr = io.BytesIO("".join(
            f"[{engine} stream] {line}\n" for line in records).encode())
        self.s._pump_stderr(self.s.proc)

    def test_writer_depletion_and_refill_between_status_polls(self):
        self.s.proc = self.s.video_proc = SimpleNamespace()
        self.keep(1)
        self.pump("hlsloop", ["reserve: empty, video now arrives only as fast as the provider publishes it"])
        records = []
        reserve = HlsReserve(records.append)
        reserve.observe(0, 1, 30)
        self.assertFalse(records)
        self.assertEqual(self.r.snapshot()["reserve_exhaustions"], 0)
        for queued in (0, 0, 3, 0, 15, 16, 0):
            reserve.observe(queued, 0, 30)
        self.assertEqual(records, ["@depleted", "@refilled", "@depleted"])
        self.pump("hlsloop", [line for line in records for _ in range(2)])
        self.assertEqual(self.r.snapshot()["reserve_exhaustions"], 2)
        self.assertEqual(self.r.snapshot()["minimum_reserve_seconds"], 0)

    def test_healthy_stream_reports_all_six_measures_before_first_status(self):
        for engine in ("hlsloop", "tsloop"):
            with self.subTest(engine=engine):
                self.s = self.session()
                self.s.proc = self.s.video_proc = SimpleNamespace()
                self.pump(engine, ["@input 0 1 1.000000 1.000000 0.000", "@primed",
                                   "@reserve 0 1.000000 0.000"])
                for t in range(2, 8):
                    self.keep(t)
                self.pump(engine, ["@reserve 0 1.500000 0.000", "@reserve 0 5.200000 7.500",
                                   "@reserve 0 6.500000 5.125", "@reserve 0 7.100000 9.000",
                                   "@reserve 0 8.000000 nan", "@reserve 0 80.000000 0.000",
                                   "status: main stream, reserve 0s, client lead 6s",
                                   "playlist stale 21s before new video arrived; reserve down to 5s"])
                expected = dict(covered_stalls=0, covered_seconds=0.0, reserve_exhaustions=0,
                                recoveries=0, failovers=0, minimum_reserve_seconds=5.125)
                self.assertEqual(self.s.recovery.snapshot(), expected)
                self.h._history(self.s, "live")
                self.assertEqual(self.h.recovery_history(7)[0]["recovery"], expected)

    def test_reserve_keeps_draining_during_filler(self):
        self.s.proc = self.s.video_proc = SimpleNamespace()
        self.pump("hlsloop", ["@input 0 1 1.000000 1.000000 0.000"])
        self.keep(2)
        self.pump("hlsloop", ["@reserve 0 2.500000 24.000"])
        self.s.screen = object()
        for t in range(3, 16):
            self.keep(t)
        self.pump("hlsloop", ["@reserve 0 15.000000 4.125", "@reserve 0 1.500000 0.000"])
        self.assertEqual(self.r.snapshot()["minimum_reserve_seconds"], 4.125)
        self.assertEqual(self.r.snapshot()["reserve_exhaustions"], 0)

    def test_reserve_sample_cannot_cross_a_handoff_or_restart(self):
        self.s.proc = self.s.video_proc = SimpleNamespace()
        old = self.s.proc
        self.pump("tsloop", ["@input 0 1 1.000000 1.000000 0.000"])
        self.keep(1)
        self.pump("tsloop", ["@handoff 1", "@input 1 1 2.000000 2.000000 0.000",
                             "@reserve 1 2.000000 0.000", "@output 1"])
        self.keep(3)
        self.pump("tsloop", ["@reserve 0 3.000000 0.000", "@reserve 1 3.000000 4.125"])
        self.s.proc = self.s.video_proc = SimpleNamespace()
        self.s.recovery.input_event(old, self.s.cur_key, "@reserve 1 3.000000 0.000")
        self.assertEqual(self.s.recovery.snapshot()["minimum_reserve_seconds"], 4.125)
        self.pump("tsloop", ["@input 0 1 4.000000 4.000000 0.000"])
        self.keep(4)
        self.pump("tsloop", ["@reserve 0 4.000000 0.000"])
        self.assertEqual(self.s.recovery.snapshot()["minimum_reserve_seconds"], 0)
        self.assertEqual(self.s.recovery.snapshot()["reserve_exhaustions"], 0)

    def test_engine_records_through_stderr(self):
        for engine in ("hlsloop", "tsloop"):
            with self.subTest(engine=engine):
                self.s = self.session()
                self.s.proc = self.s.video_proc = SimpleNamespace()
                records = []
                clock = InputClock(records.append)
                clock.accepted(1, 4, 12)
                self.pump(engine, records)
                for t in range(1, 14):
                    self.keep(t)
                records.clear()
                clock.accepted(7, 4, 4)
                clock.accepted(13, 4, 0)
                self.pump(engine, records + ["viewer buffer: more (lead now 10s, reserve 0s)"])
                totals = self.s.recovery.snapshot()
                self.assertEqual(totals["covered_stalls"], 1)
                self.assertEqual(totals["covered_seconds"], 6)
                self.assertEqual(totals["minimum_reserve_seconds"], 4)

    def test_ts_refill_rearms_exhaustion(self):
        self.s.proc = self.s.video_proc = SimpleNamespace()
        self.keep(1)
        empty = "reserve empty: nothing queued and the client lead is used up, playback will pause until video arrives"
        self.pump("tsloop", ["viewer buffer: more (lead now 10s, reserve 0s)"])
        self.assertIsNone(self.r.snapshot()["minimum_reserve_seconds"])
        self.pump("tsloop", [empty, empty])
        self.assertEqual(self.r.snapshot()["reserve_exhaustions"], 1)
        self.pump("tsloop", ["reserve refilled to 10s", empty])
        self.assertEqual(self.r.snapshot()["reserve_exhaustions"], 2)

    def test_reserve(self):
        def report(line):
            self.r.reserve(self.s.proc, self.s.cur_key, line)
        report("reserve empty")
        self.keep(1)
        report("playlist stale 6s before new video arrived; reserve down to 1s")
        report("playlist stale 5s before new video arrived; reserve down to 1s")
        self.assertIsNone(self.r.snapshot()["covered_seconds"])
        self.assertEqual(self.r.snapshot()["minimum_reserve_seconds"], 1)
        self.assertEqual(self.r.snapshot()["reserve_exhaustions"], 0)
        report("reserve: empty")
        report("reserve empty")
        self.assertEqual(self.r.snapshot()["reserve_exhaustions"], 1)
        report("reserve: refilled to 10s")
        report("reserve empty")
        self.assertEqual(self.r.snapshot()["minimum_reserve_seconds"], 0)
        self.assertEqual(self.r.snapshot()["reserve_exhaustions"], 2)

    def test_sanitized_history_path_shares_one_lock(self):
        with self.h._history_lock("a/b"):
            self.assertTrue(self.h._history_lock("a.b").locked())
        self.assertFalse(self.h._history_locks)

    def test_last_valid_history_row_wins_after_clock_rollback(self):
        totals = dict(covered_stalls=2, covered_seconds=9.5, reserve_exhaustions=1,
                      failovers=1, minimum_reserve_seconds=0, recoveries=1)
        periodic = dict(t=300, complete=False, recovery=self.r.snapshot())
        final = dict(t=100, complete=True, recovery=totals)
        other = dict(periodic, t=200)
        rows = [dict(periodic, session_id="a"), dict(other, session_id="b"),
                dict(final, session_id="a"),
                dict(final, session_id="a", t=400, recovery=dict(totals, recoveries=-1))]
        Path(self.h._history_path(7)).write_text("".join(json.dumps(row) + "\n" for row in rows) + "{")
        self.assertEqual(self.h.recovery_history(7), [other, final])

    def test_concurrent_history_and_final_after_handoff(self):
        path = Path(self.h._history_path(7))
        path.write_bytes(b'{"status": "legacy"}\n{\xff\n')
        self.keep(1)
        self.s.channel_id, self.s.name = 8, "Eight"
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _: self.h._history(self.s, "private"), range(10)))
        self.assertEqual(len(self.h.recovery_history(7)), 1)
        self.assertFalse(self.h.recovery_history(7)[0]["complete"])
        self.assertFalse(self.h.recovery_history(8))
        self.assertNotIn("private", path.read_text(errors="replace"))
        current = Path(self.h._history_path(8)).read_text().splitlines()
        self.assertEqual(len(current), 10)
        self.assertEqual(json.loads(current[0])["channel"], "Eight")
        self.assertEqual(json.loads(current[0])["status"], "private")
        self.s.proc = None
        self.h._sessions.append(self.s)
        self.assertNotIn("recovery", self.h.status()[0])
        done = threading.Event()
        write = self.h._history

        def close(*args):
            write(*args)
            done.set()
        with mock.patch.object(self.h, "_history", close):
            self.s.close()
            self.s.close()
            self.assertTrue(done.wait(3))
        rows = self.h.recovery_history(7)
        self.assertTrue(rows[0]["complete"])
        self.assertEqual(set(rows[0]), {"t", "complete", "recovery"})
        self.assertNotIn("private", json.dumps(rows))
        self.assertEqual(path.read_text(errors="replace").count('"complete": true'), 1)

    def test_stalled_write_does_not_block_other_channels(self):
        other = hub.Session(self.h, {"id": 8}, {"id": "a"}, {}, {"stream_id": "2"}, "", "", "")
        with ThreadPoolExecutor(2) as pool:
            with self.h._history_lock(7):
                stalled = pool.submit(self.h._history, self.s, "first")
                pool.submit(self.h._history, other, "second").result(timeout=2)
                self.assertFalse(stalled.done())
                self.assertEqual(len(self.h.recovery_history(8)), 1)
            stalled.result(timeout=2)
        self.assertEqual(len(self.h._history_locks), 0)

    def test_parsing_history_does_not_block_same_file(self):
        self.h._history(self.s, "first")
        parsing, resume = threading.Event(), threading.Event()
        loads = json.loads

        def slow_parse(line):
            parsing.set()
            resume.wait(5)
            return loads(line)

        with ThreadPoolExecutor(2) as pool, mock.patch.object(hub.json, "loads", slow_parse):
            read = pool.submit(self.h.recovery_history, 7)
            try:
                self.assertTrue(parsing.wait(2))
                pool.submit(self.h._history, self.session(), "second").result(timeout=2)
            finally:
                resume.set()
            self.assertEqual(len(read.result()), 1)
        self.assertEqual(len(self.h.recovery_history(7)), 2)

    def test_slot_reuse_and_trim(self):
        for i in range(25):
            s = self.session()
            with mock.patch("app.hub.time.time", return_value=i):
                self.h._history(s, "status")
        self.assertEqual([row["t"] for row in self.h.recovery_history(7)], list(range(24, 4, -1)))
        with mock.patch.object(hub, "HISTORY_MAX", 1):
            self.h._history(s, "status")
        self.assertLess(len(self.h.recovery_history(7)), 20)

    def test_manager_and_channel_guards(self):
        route = next(row for row in server.Handler.ROUTES if row[1] == "/api/status/recovery")
        req = SimpleNamespace(role="viewer", query={"channel_id": "999"},
                              app=SimpleNamespace(store=SimpleNamespace(get=self.h._config), hub=self.h))
        with self.assertRaises(server.ApiError) as err:
            server.Handler._check_role(req, *route[2:])
        self.assertEqual(err.exception.status, 403)
        with mock.patch.object(self.h, "recovery_history") as read:
            with self.assertRaises(server.ApiError):
                server.Handler.h_status_recovery(req)
            read.assert_not_called()

    def test_engine_clock_and_overlap(self):
        records = []
        clock = InputClock(records.append)
        clock.accepted(1, 4, 12)
        clock.accepted(3, 4, 10)
        clock.accepted(9, 4, 4)
        clock.pause()
        clock.accepted(20, 4, 8)
        self.assertEqual(records.pop(0), "@primed")
        self.assertEqual(len(records), 2)
        proc, key = self.s.proc, self.s.cur_key
        self.r.input_event(proc, key, records[0])
        for t in range(1, 9):
            self.keep(t)
        self.r.input_event(proc, key, records[1])
        self.assertEqual(self.r.snapshot()["covered_stalls"], 0)
        for t in range(9, 13):
            self.keep(t)
        self.r.input_event(proc, key, records[1])
        self.r.input_event(proc, key, "@input 0 3 7.000000 12.000000 2.000")
        self.assertEqual(self.r.snapshot()["covered_stalls"], 1)
        self.assertEqual(self.r.snapshot()["covered_seconds"], 9)
        clock.switch()
        clock.accepted(30, 4, 4)
        self.assertTrue(records[-1].startswith("@input 1 1 "))

    def test_no_coverage_for_missing_video_empty_or_restart(self):
        proc, key = self.s.proc, self.s.cur_key
        clock = InputClock(lambda line: self.r.input_event(proc, key, line))
        clock.accepted(1, 4, 20)
        for t in range(1, 10):
            self.keep(t)
        clock.accepted(9, 4, 0)
        for t in range(15, 20):
            self.keep(t)
        clock.accepted(19, 4, 4)
        for t in range(20, 26):
            self.keep(t)
        clock.accepted(26, 4, 4)
        self.s.proc = self.s.video_proc = object()
        for t in range(26, 31):
            self.keep(t)
        clock.accepted(31, 4, 5)
        self.assertEqual(self.r.snapshot()["covered_seconds"], 0)

    def test_replacement_rearms_on_positive_reserve(self):
        for start in (1, 5, 9):
            self.s.proc = self.s.video_proc = object()
            for t in range(start, start + 4):
                self.keep(t)
            if start == 9:
                self.r.input_event(self.s.proc, self.s.cur_key, "@primed")
            else:
                self.r.reserve(self.s.proc, self.s.cur_key, "status: stream 1 of 2, reserve 25s")
            self.r.reserve(self.s.proc, self.s.cur_key, "[hlsloop stream] reserve: empty")
            self.assertEqual(self.r.snapshot()["reserve_exhaustions"], start // 4)
            for line in ("reserve empty", "reserve empty"):
                self.r.reserve(self.s.proc, self.s.cur_key, line)
        self.assertEqual(self.r.snapshot()["reserve_exhaustions"], 3)

    def test_shutdown_bounds_stalled_final_writes(self):
        # Hold the shared file lock until shutdown returns. Release it even if
        # shutdown regresses to waiting forever.
        with ThreadPoolExecutor(1) as pool:
            with self.h._history_lock(7), mock.patch.object(hub, "HISTORY_FLUSH_SECONDS", 0.05):
                for _ in range(hub.HISTORY_WRITERS):
                    self.h._final_history(self.session())
                self.keep(1)
                self.s.proc = None
                with self.assertLogs(hub.log, "WARNING") as logs:
                    pool.submit(self.s.close).result(timeout=1)
                self.assertIn("all writers busy", logs.output[0])
                writers = list(self.h._writers)
                pool.submit(self.h.shutdown).result(timeout=1)
                self.assertEqual(len(writers), hub.HISTORY_WRITERS)
                self.assertTrue(all(t.daemon and t.is_alive() for t in writers))
        for worker in writers:
            worker.join(1)
            self.assertFalse(worker.is_alive())

    def test_shutdown_shares_one_deadline_and_warns_once(self):
        writers = [mock.Mock() for _ in range(3)]
        self.h._writers = writers
        for i, worker in enumerate(writers):
            worker.is_alive.return_value = i > 0
        with mock.patch.object(hub, "time") as clock, self.assertLogs(hub.log, "WARNING") as logs:
            clock.monotonic.side_effect = [10, 10, 10.5, 12]
            self.h.shutdown()
        writers[0].join.assert_called_once_with(2)
        writers[1].join.assert_called_once_with(1.5)
        writers[2].join.assert_not_called()
        self.assertEqual(len(logs.records), 1)
        self.assertIn("Pending writes: 2", logs.records[0].getMessage())

    def test_shutdown_flushes_final(self):
        self.keep(1)
        self.s.proc = None
        self.h._sessions.append(self.s)
        with self.assertNoLogs(hub.log, "WARNING"):
            self.h.shutdown()
        self.assertTrue(self.h.recovery_history(7)[0]["complete"])
        self.assertFalse(any(t.is_alive() for t in self.h._writers))


@unittest.skipUnless(os.environ.get("COAX_TEST_CHROME"), "set COAX_TEST_CHROME for browser checks")
class RecoveryPageTests(unittest.TestCase):
    def test_poll_and_history(self):
        from playwright.sync_api import sync_playwright

        js = source("status.js")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ["COAX_TEST_CHROME"])
            for width, scheme in ((320, "dark"), (1200, "light")):
                page = browser.new_page(viewport={"width": width, "height": 700}, color_scheme=scheme)
                page.set_content('<main id="sessions"></main>')
                page.add_style_tag(content=source("../app.css"))
                page.add_script_tag(content="""
                    const root = document, $ = s => document.querySelector(s), esc = String;
                    const dvrPlays = [], fdrag = null, requests = [];
                    const api = {recovery: () => new Promise((ok, fail) => requests.push({ok, fail}))};
                    const cardInner = recoveryHtml;
                    function draw(n) {
                      drawSessions([{channel_id: 7, recovery: {covered_stalls: n, covered_seconds: 9,
                        recoveries: n, failovers: null}}]);
                    }
                """ + js[js.index("function tunerKey"):js.index("function drmCardInner")]
                    + js[js.index("function recoveryText"):js.index("function tcBadge")])
                self.assertNotIn("section", page.evaluate("recoveryHtml({game:true, recovery:{}})"))
                page.evaluate("draw(1)")
                summary = page.locator("summary")
                self.assertEqual(summary.inner_text(), "1 stall covered (9 s)")
                summary.press("Enter")
                page.wait_for_function("requests.length === 1")
                page.evaluate("draw(2)")
                self.assertTrue(summary.evaluate("s => s === document.activeElement && s.parentElement.open"))
                self.assertEqual(summary.inner_text(), "2 stalls covered (9 s)")
                self.assertIn("2 recoveries", page.locator("details").inner_text())
                page.evaluate("void loadRecovery.call(document.querySelector('details'))")
                page.evaluate("requests[1].fail()")
                history = page.locator("section")
                self.assertIn("Could not load", history.inner_text())
                page.evaluate("requests[0].ok([])")
                self.assertIn("Could not load", history.inner_text())
                page.evaluate("void loadRecovery.call(document.querySelector('details'))")
                page.evaluate("requests[2].ok([{t:1, complete:false, recovery:{recoveries:1}}])")
                self.assertIn("Incomplete · 1 recovery", history.inner_text())
                self.assertTrue(page.evaluate("document.body.scrollWidth <= innerWidth"))
                page.close()
            browser.close()
