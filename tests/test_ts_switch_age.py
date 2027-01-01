"""TS replay timing when a replacement feed never advances."""

import unittest

from tests.test_switch_window import engine_functions


class SwitchAge(unittest.TestCase):
    def setUp(self):
        helpers = engine_functions("tsloop", "manual_depth", "replay_start", "replay_fields", FAILT=60)
        self.start = helpers["replay_start"]
        self.fields = helpers["replay_fields"]
        self.depth = helpers["manual_depth"]

    def test_dead_middle_feed_keeps_stall_and_output_pid(self):
        first = dict(input_age=5, t=100, res=0, prim=256)
        start = self.start(first, 20, 102)
        middle = dict(self.fields(start, 30, None, first["prim"]), t=112, res=0, gage=1)
        self.assertEqual(middle["oprim"], 256)
        self.assertEqual(self.depth(middle, 115), 20)
        self.assertEqual(self.depth(middle, 200), 60)

    def test_pause_does_not_charge_wait_or_restart(self):
        paused = dict(self.fields(None, 30, 257, 256), t=112, res=12, gage=40)
        self.assertEqual(paused["oprim"], 257)
        self.assertEqual(self.depth(paused, 115), 12)
        start = self.start(paused, 40, 115)
        dead = dict(self.fields(start, 48, None, 257, paused), t=123, res=0)
        self.assertEqual(self.depth(dead, 124), 21)

    def test_dead_replacements_keep_queue_outside_age_cap_until_input(self):
        state = dict(input_age=5, t=100, res=12, prim=256)
        for wall in (102, 112):
            start = self.start(state, 20, wall)
            state = dict(self.fields(start, 28, None, 256, state), t=wall + 8, res=0)
            self.assertEqual(state["unsent"], 12)
            self.assertEqual(state["input_age"], wall + 8 - 100 + 5)
            self.assertEqual(self.depth(state, 200), 72)
        self.assertEqual(self.depth(state, 121), 38)

        # After input advances, a pause removes the clock but the new
        # queue is still the only unsent video on the next switch.
        paused = dict(self.fields(None, 35, 257, 256, None), t=127, res=4)
        self.assertEqual(self.depth(paused, 140), 4)
        start = self.start(paused, 50, 140)
        dead = dict(self.fields(start, 52, None, 257, paused), t=142, res=0)
        self.assertEqual(self.depth(dead, 143), 7)


class ManualSplice(unittest.TestCase):
    def setUp(self):
        import collections
        from types import SimpleNamespace

        self.now = 10
        self.queue = []
        self.engine = engine_functions(
            "tsloop", "conn", "handoff", "dif", "splice_key", "manual_depth",
            collections=collections, mono=lambda: self.now, time=SimpleNamespace(time=lambda: self.now),
            WR=2**33 / 90000, FAILT=60, STALL=8, Qs=[0], RLOW=3, QMAX=60, rto=8,
            ADAPT=False, NO_AV1=False, SHARED=False, RES=30, wlead=0, CL=1,
            run=True, gone=lambda: False, log=lambda msg: None, enq=self.queue.append,
            admark=lambda d: (d, b""), pests=lambda p: (224, p[4]), iskey=lambda p: bool(p[5]),
            fmtnote=lambda *args: None, INPUT=SimpleNamespace(switch=lambda: None, accepted=lambda *args: None),
            pend=True, resumed=True, stalled=False, gap=None, dlv=False, src="chosen", cur="chosen",
            switch_state=dict(input_age=None, res=0, t=10), got=10, replay=None, prim=None,
            qend=100, moff=0, pd=0.04, last={}, le={}, cc={}, hc={"s": 1}, avok=None,
            feeds=lambda: ["chosen", "backup"], probe=lambda u: object(), fbad={}, BZN={}, AV1=set(),
            refused=lambda code: "", mark=lambda u: 10, ref=str, PXE=[-100])

    @staticmethod
    def packets(*times):
        # Negative times mark keyframes in the fake video PID.
        return b"".join(bytes([71, 65, 0, 16, abs(t), int(t < 0)]) + bytes(182) for t in times)

    def connect(self, chunks):
        from types import SimpleNamespace
        self.engine["conn"](SimpleNamespace(it=iter(chunks)))

    def test_dead_chosen_feed_hands_manual_depth_to_backup(self):
        self.engine["switch_state"]["res"] = 3
        self.engine["handoff"]("no input")
        self.connect([self.packets(-10, -15, -18, 19, 20)])
        self.assertEqual(self.queue[0][4], "backup")
        self.assertEqual(self.queue[1][1][4], 18)

    def check_wait(self, burst):
        def chunks():
            yield burst
            self.now += 1
            yield self.packets(20)
            self.assertEqual(self.queue, [])
            yield self.packets(21, -22, 23, 24)

        self.connect(chunks())
        self.assertEqual(self.queue[1][1][4], 22)

    def test_drained_queue_waits_past_only_key(self):
        self.check_wait(self.packets(-18, 19))

    def test_drained_queue_waits_past_last_key(self):
        self.check_wait(self.packets(-10, -18, 19))

    def test_missing_next_key_times_out_without_replay(self):
        def chunks():
            yield self.packets(-18, 19)
            self.now += 1
            yield self.packets(20)
            self.now += 10
            yield self.packets(21)

        with self.assertRaisesRegex(ValueError, "keyframe"):
            self.connect(chunks())
        self.assertEqual(self.queue, [])
