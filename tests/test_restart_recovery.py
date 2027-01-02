"""Observe filler while a shared session waits for its next engine."""
import unittest
from unittest import mock

from app import hub
from tests.test_recovery import VIDEO


class RestartRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.s = hub.Session(hub.Hub(lambda: {}), {"id": 7}, {"id": "a"}, {}, {"stream_id": "1"}, "", "", "")
        self.s.proc = mock.Mock()
        self.r = self.s.recovery

    def test_restart_wait(self):
        s = self.s
        with (mock.patch.object(s, "_kill"), mock.patch.object(s, "_spawn"),
              mock.patch.object(s, "_backoff", return_value=8),
              mock.patch.object(s, "_dvr_left", return_value=False),
              mock.patch.object(hub, "_readable", side_effect=lambda fds, timeout: fds),
              mock.patch.object(hub.os, "read", side_effect=[VIDEO, b""] + [VIDEO] * 5),
              mock.patch.object(hub.time, "monotonic", return_value=10) as clock,
              mock.patch.object(hub.time, "sleep",
                                side_effect=lambda delay: setattr(clock, "return_value", clock.return_value + delay))):
            source = s.iter_bytes()
            self.addCleanup(source.close)
            s.share._keep(next(source))
            for _ in range(9):
                chunk = next(source)
                self.assertIsNone(s.proc)
                self.assertEqual(chunk, hub.NUL_PKT * 7)
                s.share._keep(chunk)
            self.assertTrue(self.r.interrupted)
            for _ in range(4):
                clock.return_value += 1
                self.assertEqual(self.r.snapshot()["recoveries"], 0)
                s.share._keep(next(source))
            self.assertEqual(self.r.snapshot()["recoveries"], 1)

    def test_engine_and_restart_filler_span_one_interruption(self):
        s = self.s
        s.video_proc = s.proc
        with mock.patch.object(hub.time, "monotonic", return_value=1) as clock:
            s.share._keep(VIDEO)
            s.no_video = 3
            for t in range(2, 8):
                clock.return_value = t
                if t == 5:
                    s.proc = None
                s.share._keep(hub.NUL_PKT)
        self.assertTrue(self.r.interrupted)

    def test_stale_samples_and_manual_switch_break_continuity(self):
        s = self.s
        old, key = s.proc, s.cur_key
        output = self.r.output
        output(old, key, 1, True)
        s.proc = None
        output(None, key, 2, False)
        output(old, key, 4, False)
        output(None, key, 5, True)
        output(None, key, 7, False)
        self.assertEqual(self.r.gap, 7)
        output(None, key, 10, False)
        self.r.manual(key)
        s.switch_msg = "Switch"
        output(None, key, 11, False)
        self.assertIsNone(self.r.gap)
        s.switch_msg = None
        output(None, key, 12, False)
        self.assertFalse(self.r.interrupted)
        s.closed = True
        output(None, key, 14, False)
        self.assertEqual(self.r.last, 12)
