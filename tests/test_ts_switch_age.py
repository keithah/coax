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
