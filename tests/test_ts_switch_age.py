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
        dead = dict(self.fields(start, 48, None, 257), t=123, res=0)
        self.assertEqual(self.depth(dead, 124), 9)
