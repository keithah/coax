"""Picture timing is relative to the viewer's own transport clock."""
import math
import unittest

from app import bridgeclock


class PictureTests(unittest.TestCase):
    def setUp(self):
        self.clock = bridgeclock.Pictures()

    def report(self, name, position, delay=0, now=10, edge=102, minimum=0):
        # The same six pictures are shown at different times. The two clients
        # can have different origins even for exactly the same pictures.
        frames = {i: now - (9 - i / 10 + delay) for i in range(6)}
        return self.clock.target(name, (position, frames), now, edge, 1000, 12, minimum)

    def test_interrupted_slowdown_remeasures_only_after_delivery_and_start(self):
        for tick in (10, 10.25):
            self.report("tv", 90 + tick, now=tick, minimum=.145)
            self.report("xr", 90 + tick, .048, tick, minimum=.145)
        clock = self.clock
        origin, end = clock.targets["tv"]
        # Neither a pre-start report nor a wait means the action finished.
        self.report("xr", 100.5 - .145 + .060, .048, 10.5, minimum=.145)
        self.assertIn("xr", clock.targets)
        self.report("tv", origin + 11 + .060, now=11, minimum=.145)
        self.assertIn("tv", clock.targets)
        clock.target("tv", None, 11.1, 102, 1000, 12)
        self.assertEqual(clock.targets["tv"], (origin, end))
        self.report("tv", origin + 11.2 + .136, now=11.2, minimum=.145)
        self.assertIn("tv", clock.targets)
        self.report("tv", origin + 11.3 + .060, now=11.3, minimum=.145)
        self.assertNotIn("tv", clock.targets)
        self.assertIn("tv", clock.samples)
        self.assertEqual(clock.next_check, clock.targets["xr"][1])

    def test_slowdown_entry_boundary_and_overshoot(self):
        for minimum, error in ((.145, .135), (.040, .032), (.040, -.070)):
            clock = self.clock = bridgeclock.Pictures()
            clock.targets["peer"] = (90, 20)
            clock.next_check = 20
            clock.minimum["peer"] = minimum
            clock.target("peer", None, 10, 102, 1000, 12)
            self.report("peer", 101 + error, now=11, minimum=minimum)
            self.assertFalse(clock.targets)

    def test_first_delivery_cancels_advance_without_buffer(self):
        clock = self.clock
        clock.targets["peer"] = (90, 20)
        clock.advancing.add("peer")
        clock.next_check = 20
        self.report("peer", 99)
        self.assertFalse(clock.targets)

    def test_advance_does_not_retire_at_slowdown_threshold(self):
        clock = self.clock
        clock.targets["xr"] = (90, 13)
        clock.advancing.add("xr")
        clock.can_adjust["xr"] = True
        clock.delivered.add("xr")
        clock.minimum["xr"] = .145
        self.report("xr", 100 - .060)
        self.assertIn("xr", clock.targets)
        self.report("xr", 101 - .025, now=11)
        self.assertNotIn("xr", clock.targets)

    stall_costs = ((37.7, 54.16), (83.43, 48.91), (13.76, 9.89))

    def slowdown_tracks(self, costs, origins=(90, 90, 90)):
        tracks = []
        for i, (entry, exit_cost) in enumerate(costs):
            wait = self.clock.starts[i] - min(self.clock.starts.values())
            remaining = (origins[i] - self.clock.targets[i][0]) * 1000
            track = [remaining]
            # Each 50 ms tick loses 5 ms at 0.90x plus any time
            # spent switching rates, up to the duration of the tick.
            slowing = True
            for tick in range(70):
                if tick >= math.ceil(wait / .05 - 1e-9):
                    if slowing and remaining <= (22.5 if i == 2 else 52.5):
                        entry += exit_cost
                        slowing = False
                    lost = min(entry, 45 if slowing else 50)
                    entry -= lost
                    remaining -= lost + (5 if slowing else 0)
                track.append(remaining)
            tracks.append(track)
        return tracks

    def test_staggered_slowdowns_limit_transient_spread(self):
        for delays, starts, costs in (
            ((.004342, 0, .048155), (0, 0, 0), ((46.6, 49.3), (47.83, 49.65), (6, 24))),
            ((.01111, .07604, 0), (.6611, 1.3104, 0), self.stall_costs),
            ((0, .065, .066), (0, .65, 0), self.stall_costs),
            ((0, .065, .065), (0, .65, 0), self.stall_costs),
            ((0, .066, .065), (0, .66, 0), self.stall_costs),
            ((.086, 0, .086), (.86, 0, .31), ((46.6, 49.3), (46.66, 57.05), (7.57, 22.2))),
        ):
            clock = self.clock = bridgeclock.Pictures()
            for now in (10, 10.25):
                for i, delay in enumerate(delays):
                    self.report(i, 90 + now, delay, now, minimum=.040 if i == 2 else .145)
            self.assertTrue(clock.fast_poll(max(clock.starts.values()) + 2.59))
            for i, wait in enumerate(starts):
                self.assertAlmostEqual(clock.starts[i], 10.67 + wait)
            tracks = self.slowdown_tracks(costs)
            spreads = [max(row) - min(row) for row in zip(*tracks)]
            self.assertLess(max(spreads), 90)
            self.assertLess(max(spreads[55:]), 33.37)

    def test_interrupted_tv_rejoins_after_peers_finish(self):
        clock = self.clock
        for now in (10, 10.25):
            for i, delay in enumerate((.01111, .07604, 0)):
                self.report(i, 90 + now, delay, now, minimum=.040 if i == 2 else .145)
        origins = [clock.targets[i][0] for i in range(3)]
        tracks = self.slowdown_tracks(self.stall_costs)
        for i in range(3):
            clock.target(i, None, 10.5, 102, 1000, 12)
        # TV timed out 580 ms into its slowdown. XR and Mac finish normally.
        errors = [.06007, tracks[1][-1] / 1000, tracks[2][-1] / 1000]
        positions = [origin + error for origin, error in zip(origins, errors)]

        def steady(i, now):
            self.report(i, positions[i] + now, max(errors) - errors[i], now,
                        edge=92 + now, minimum=.040 if i == 2 else .145)

        steady(0, clock.starts[0] + .580)
        self.assertEqual(set(clock.targets), {1, 2})
        for i in range(3):
            steady(i, 13.25)
        self.assertFalse(clock.targets)
        self.assertTrue(clock.fast_poll(13.25))
        for i in range(3):
            self.assertFalse(clock.targets)
            steady(i, 13.5)
        self.assertEqual(set(clock.targets), {0, 1, 2})
        tracks = self.slowdown_tracks(self.stall_costs, positions)
        spreads = [max(row) - min(row) for row in zip(*tracks)]
        self.assertLess(max(spreads), 90)
        self.assertLess(max(spreads[55:]), 33.37)

    def test_minimum_step_is_bounded(self):
        for value, expected in (("0", 0), ("45", .045), ("112", .112), (None, .165), ("999", .145)):
            self.assertEqual(bridgeclock.minimum_step(value), expected)
        for value in ("", "nan", "-1", "1.5", "1_2"):
            with self.assertRaises(ValueError):
                bridgeclock.minimum_step(value)

    def test_handoff_and_later_stall_with_device_switch_costs(self):
        for joining, delays, expected in (
            (True, (.004342, 0, .048155), (.145, .149342, .101187)),
            (False, (.01111, .07604, 0), (.20993, .145, .22104)),
            (False, (.01, 0, .105), (.145, .155, .050)),
            (False, (.01, 0, .023), (0, 0, 0)),
        ):
            clock = self.clock = bridgeclock.Pictures()
            if joining:
                clock.joiners["mac"] = 20
            for now in (10, 10.25):
                for name, delay in zip(("tv", "xr", "mac"), delays):
                    self.report(name, 90 + now, delay, now, minimum=.145 if name != "mac" else .040)
            for name, step in zip(("tv", "xr", "mac"), expected):
                self.assertAlmostEqual(clock.targets.get(name, (90,))[0], 90 - step)
            self.assertFalse(clock.advancing)

    def test_group_waits_for_fast_polls_without_opening_a_join_window(self):
        clock = self.clock
        self.report("tv", 100, minimum=.112)
        self.report("mac", 100, .048)
        self.assertTrue(clock.fast_poll(10))
        self.report("mac", 100.25, .048, 10.25)
        self.report("tv", 102, now=12, edge=104, minimum=.112)
        self.assertFalse(clock.targets)
        self.assertTrue(clock.fast_poll(12))
        self.report("mac", 102.1, .048, 12.1, edge=104)
        self.assertEqual(set(clock.targets), {"tv", "mac"})
        self.assertTrue(clock.fast_poll(12.35))
        self.assertTrue(clock.fast_poll(14))
        self.assertTrue(clock.fast_poll(15))
        self.assertFalse(clock.fast_poll(15.13))
        self.assertFalse(clock.joiners)
        self.assertFalse(clock.advancing)

    def test_xr_lead_and_mac_floor_with_staggered_legacy_polls(self):
        for tick in (10, 12, 14):
            self.report("xr", 90 + tick, now=tick, edge=92 + tick, minimum=bridgeclock.minimum_step(None))
            self.report("mac", 91 + tick, .086, tick + 1, edge=93 + tick, minimum=.040)
        self.assertAlmostEqual(self.clock.targets["xr"][0], 90 - .165)
        self.assertAlmostEqual(self.clock.targets["mac"][0], 90 - .079)
        self.assertFalse(self.clock.starts)

    def test_small_leader_leaves_room_for_exit_error_only_after_confirmed_drift(self):
        for floor in (.145, bridgeclock.minimum_step(None)):
            for lead, spread, count in ((.029, .029, 0), (.018, .231, 1), (.029, .231, 3)):
                clock = self.clock = bridgeclock.Pictures()
                for tick in (10, 10.25):
                    self.report("tv", 90 + tick, spread - lead, tick, minimum=floor)
                    self.report("xr", 90 + tick, 0, tick, minimum=.145)
                    self.report("mac", 90 + tick, spread, tick, minimum=.040)
                self.assertEqual(len(clock.targets), count)
                if count == 3:
                    self.assertAlmostEqual(90 - clock.targets["tv"][0], floor)
                    self.assertEqual(bool(clock.starts), floor == .145)

    def test_third_viewer_gets_peer_clock_four_seconds_after_correction(self):
        clock = self.clock
        for tick in (10, 10.25):
            self.report("tv", 90 + tick, now=tick, minimum=.145)
            self.report("mac", 90 + tick, .048, tick, minimum=.040)
        self.report("tv", 100.5, now=10.5, minimum=.145)
        mac_target = clock.targets["mac"]
        self.report("tv", 103.855, now=14, edge=106)
        self.assertEqual(clock.targets, {"mac": mac_target})
        self.assertEqual(clock.next_check, mac_target[1])
        for sample in (None, (103.903, {1: .1}), (103.95, dict.fromkeys(range(5), .1))):
            clock.target("mac", sample, 14, 106, 1000, 12)
            self.assertEqual(clock.targets, {"mac": mac_target})
            self.assertIsNone(clock.playing(["tv", "mac"], 14, 106, 1000, 12))
        self.report("mac", 103.923, now=14, edge=106)
        self.assertFalse(clock.targets)
        self.assertAlmostEqual(clock.playing(["tv", "mac"], 14.25, 106, 1000, 12), 104.105)

    def test_settled_position_can_cross_wrap(self):
        self.clock.targets["tv"] = (989.99, 20)
        self.clock.next_check = 20
        self.clock.delivered.add("tv")
        self.report("tv", .01, edge=2)
        self.assertFalse(self.clock.targets)
        self.assertAlmostEqual(self.clock.playing(["tv"], 10, 2, 1000, 12), .01)

    def test_group_margin_cannot_land_in_last_players_dead_band(self):
        for tick in (10, 10.25):
            self.report("xr", 90 + tick, now=tick, minimum=.145)
            self.report("mac", 90 + tick, .130, tick, minimum=.040)
        self.assertAlmostEqual(self.clock.targets["xr"][0], 90 - .170)
        self.assertAlmostEqual(self.clock.targets["mac"][0], 90 - .040)

    def test_joiner_must_be_able_to_execute_the_median_offset(self):
        for delay in (.036, .050, -.019):
            clock = self.clock = bridgeclock.Pictures()
            clock.joiners["mac"] = 20
            clock.can_adjust["mac"] = True
            for tick in (10, 10.25):
                for name, offset in (("tv", 0), ("phone", .028), ("mac", delay)):
                    self.report(name, 90 + tick, offset, tick, minimum=.040)
            self.assertFalse(clock.advancing)
            self.assertTrue(clock.targets)
            for origin, _ in clock.targets.values():
                self.assertGreaterEqual(90 - origin, .040 - 1e-9)

    def test_ahead_joiner_slows_once_without_disturbing_steady_pair(self):
        for lead in (.042088, .039088, .055088):
            clock = self.clock = bridgeclock.Pictures()
            clock.joiners["mac"] = 20
            clock.can_adjust["mac"] = False
            for tick in (10, 10.25):
                self.report("tv", 90 + tick, 0, tick, minimum=.145)
                self.report("xr", 90 + tick, -.022251, tick, minimum=.145)
                self.report("mac", 90 + tick, -lead, tick, minimum=.040)
            self.assertEqual(set(clock.targets), {"mac"})
            step = max(.040, lead - .022251 / 2)
            self.assertAlmostEqual(clock.targets["mac"][0], 90 - step)
            self.assertFalse(clock.advancing)
            for tick, jitter in ((11, .003), (11.25, -.003), (11.5, .002)):
                self.report("tv", 90 + tick, 0, tick, minimum=.145)
                self.report("xr", 90 + tick, -.022251 + jitter, tick, minimum=.145)
                self.report("mac", 90 + tick - step, step - lead - jitter, tick, minimum=.040)
                self.assertFalse(clock.targets)
                self.assertIsNone(clock.pending)

    def test_jitter_near_one_frame_keeps_the_pair_steady_during_a_join(self):
        clock = self.clock
        clock.joiners["mac"] = 20
        for tick, lead in ((10, .029911), (10.25, .031911)):
            self.report("tv", 90 + tick, 0, tick, minimum=.145)
            self.report("xr", 90 + tick, -lead, tick, minimum=.145)
            self.report("mac", 90 + tick, -.042, tick, minimum=.040)
        self.assertEqual(set(clock.targets), {"mac"})
        self.assertAlmostEqual(clock.targets["mac"][0], 90 - .040)
        self.assertFalse(clock.advancing)

    def test_mac_hold_lands_between_peers_before_spread_is_confirmed(self):
        clock = self.clock
        clock.joiners["mac"] = 20
        self.report("tv", 100, minimum=.145)
        self.report("xr", 100, -.029911, minimum=.145)
        self.report("mac", 100, -.039443, minimum=.040)
        self.assertIsNotNone(clock.pending)

        # The Mac holds for 21.183 ms and resumes between the two peers.
        for tick, lead in ((11, .031), (11.25, .032), (11.5, .033)):
            self.report("tv", 90 + tick, 0, tick, minimum=.145)
            self.report("xr", 90 + tick, -lead, tick, minimum=.145)
            self.report("mac", 90 + tick - .021183, -.018260, tick, minimum=.040)
            self.assertFalse(clock.targets)
            self.assertIsNone(clock.pending)

    def test_two_idle_polls_cannot_trigger_a_group_slowdown_at_the_frame_boundary(self):
        for persistent in (False, True):
            self.clock = bridgeclock.Pictures()
            for tick in (10, 12, 12.25):
                lead = .034 if persistent or tick < 12.25 else .0325
                self.report("tv", 90 + tick, 0, tick, edge=92 + tick, minimum=.145)
                self.report("xr", 90 + tick, -lead, tick, edge=92 + tick, minimum=.145)
                self.report("mac", 90 + tick, -.030, tick, edge=92 + tick, minimum=.040)
                self.assertEqual(bool(self.clock.targets), persistent and tick == 12.25)

    def test_small_transit_spike_does_not_restart_all_three_players(self):
        for persistent in (False, True):
            self.clock = bridgeclock.Pictures()
            self.clock.joiners["mac"] = 15
            for tick in (10, 10.25, 10.50, 10.75, 11):
                lead = .035 if persistent or tick < 10.50 else .031
                self.report("tv", 90 + tick, 0, tick, minimum=.145)
                self.report("xr", 90 + tick, -lead, tick, minimum=.145)
                self.report("mac", 90 + tick, -.012, tick, minimum=.040)
                self.assertEqual(bool(self.clock.targets), persistent and tick >= 11)

    def test_confirmed_spread_just_over_one_frame_still_corrects(self):
        for tick in (10, 10.25):
            self.report("tv", 90 + tick, 0, tick)
            self.report("xr", 90 + tick, -.034, tick)
        self.assertEqual(set(self.clock.targets), {"xr"})

    def test_ahead_joiner_falls_back_for_unsafe_step_legacy_or_two_outliers(self):
        for floor, lead, names in ((.145, .042, ("mac",)), (bridgeclock.LEGACY_STEP, .160, ("mac",)),
                                   (.040, .042, ("mac", "other"))):
            clock = self.clock = bridgeclock.Pictures()
            clock.joiners = dict.fromkeys(names, 20)
            for tick in (10, 10.25):
                self.report("tv", 90 + tick, 0, tick, minimum=.145)
                self.report("xr", 90 + tick, -.022, tick, minimum=.145)
                for name in names:
                    self.report(name, 90 + tick, -lead, tick, minimum=floor)
            self.assertIn("tv", clock.targets)
            self.assertFalse(clock.advancing)

    def test_buffered_join_leaves_aligned_peers_at_normal_speed(self):
        for delay in (0.075, -0.075):
            clock = self.clock = bridgeclock.Pictures()
            clock.joiners["mac"] = 20
            clock.can_adjust["mac"] = True
            for now in (10, 10.25):
                for name, offset in (("tv", 0), ("phone", 0.028), ("mac", delay)):
                    self.report(name, 90 + now, offset, now)
            self.assertEqual(set(clock.targets), {"mac"})
            self.assertEqual(clock.advancing, {"mac"} if delay > 0 else set())
            self.assertAlmostEqual(clock.target("mac", None, 10.5, 102, 1000, 12), 100.486 + delay)
            clock.remove("mac")
            self.assertFalse(clock.advancing)
            self.assertFalse(clock.targets)
            self.assertEqual(clock.next_check, 0)

    def test_no_speedup_without_buffer_or_when_peers_disagree(self):
        for buffered, peer, until in ((False, 0, 20), (True, 0.045, 20), (True, 0, 11)):
            clock = self.clock = bridgeclock.Pictures()
            clock.joiners["mac"] = until
            clock.can_adjust["mac"] = buffered
            for now in (10, 10.25):
                for name, offset in (("tv", 0), ("phone", peer), ("mac", 0.075)):
                    self.report(name, 90 + now, offset, now)
            self.assertFalse(clock.advancing)
            self.assertIn("tv", clock.targets)

    def test_join_projects_only_live_fresh_peers_across_wrap(self):
        self.report("first", 999, edge=1)
        self.report("gone", 995, edge=1)
        self.assertEqual(self.clock.playing(["first", "gone"], 12, 3, 1000, 12), 997)
        self.assertEqual(self.clock.playing(["first"], 12, 3, 1000, 12), 1)
        self.assertIsNone(self.clock.playing(["first"], 13, 3, 1000, 12))
        self.assertIsNone(self.clock.playing(["first"], 12, 14, 1000, 12))
        self.clock.target("first", None, 12, 3, 1000, 12)
        self.assertIsNone(self.clock.playing(["first"], 12, 3, 1000, 12))

    def test_stable_transit_difference_does_not_split_aligned_players(self):
        for sent in (10, 11, 12):
            # A 35 ms difference exceeds the correction threshold. Each sender
            # projects to arrival using half its own recent minimum round trip.
            for name, trips in (("tv", [12, 6]), ("phone", [78, 76])):
                transit = min(trips) // 2
                position = 90 + sent + transit / 1000
                frames = [f"{i}.{500 + i * 40 + transit}" for i in range(6)]
                sample = bridgeclock.report(",".join([str(position)] + frames))
                arrival = sent + transit / 1000
                self.clock.target(name, sample, arrival, 92 + arrival, 1000, 12)
            self.assertIsNone(self.clock.pending)
            self.assertFalse(self.clock.targets)
            self.assertAlmostEqual(self.clock.playing(["phone"], sent + 1, 93 + sent, 1000, 12), 91 + sent)

    def test_one_delayed_request_cannot_trigger_a_large_slowdown(self):
        sample = (100, dict.fromkeys(range(6), 0.5))
        self.clock.target("first", sample, 10, 102, 1000, 12)
        self.clock.target("second", sample, 10.25, 102, 1000, 12)
        self.assertFalse(self.clock.targets)
        for name in ("first", "second"):
            self.report(name, 101, now=11)
        self.assertFalse(self.clock.targets)

    def test_equal_clocks_different_pictures(self):
        self.report("first", 99, now=9)
        self.report("late", 99, 0.455, now=9)
        self.assertFalse(self.clock.targets)
        self.assertEqual(self.report("first", 100), 100)
        self.assertEqual(self.report("late", 101, 0.455, now=11), 101)
        self.assertAlmostEqual(self.clock.target("first", None, 12, 104, 1000, 12), 101.545)
        self.clock.remove("first")
        self.assertIsNone(self.clock.target("first", None, 12, 104, 1000, 12))

    def test_different_clocks_same_pictures(self):
        self.report("first", 100)
        self.assertEqual(self.report("second", 99, 0.014), 99)
        self.assertEqual(self.clock.targets, {})

    def test_small_lead_slows_only_the_leader(self):
        self.report("first", 100)
        self.assertEqual(self.report("late", 100, 0.046), 100)
        # An unrelated, time-shifted viewer cannot erase the pair's evidence.
        self.assertIsNone(self.report("outside", 70, now=11))
        self.report("first", 102, now=12, edge=104)
        self.assertAlmostEqual(self.report("late", 102, 0.046, now=12, edge=104), 102)
        # A transport burst must not cancel the accepted plan.
        self.assertAlmostEqual(self.report("first", 103, now=13, edge=116), 102.954)
        self.assertIsNone(self.clock.target("first", None, 80, 172, 1000, 12))

    def test_subframe_network_jitter_does_not_restart_a_rate_change(self):
        for now in (10, 11, 12):
            self.report("first", now + 90, now=now, edge=now + 92)
            self.report("late", now + 90, 0.027, now=now, edge=now + 92)
        self.assertIsNone(self.clock.pending)
        self.assertEqual(self.clock.targets, {})

    def test_stall_does_not_slow_only_part_of_the_group(self):
        self.report("missing", 100)
        self.report("first", 100)
        self.report("late", 100, 0.046)
        self.report("first", 103.1, now=13.1, edge=105)
        self.report("late", 103.1, 0.046, now=13.1, edge=105)
        self.assertEqual(self.clock.targets, {})
        self.report("first", 105, now=15, edge=107)
        self.report("late", 105, 0.046, now=15, edge=107)
        self.assertEqual(self.clock.targets, {})
        self.clock.remove("missing")
        self.report("first", 106, now=16, edge=108)
        self.report("late", 106, 0.046, now=16, edge=108)
        self.report("first", 107, now=17, edge=109)
        self.report("late", 107, 0.046, now=17, edge=109)
        self.assertEqual(set(self.clock.targets), {"first"})

    def test_unbuffered_handoff_falls_back_after_confirmation(self):
        self.clock.joiners["late"] = 20
        self.report("first", 100)
        self.report("late", 100, 0.048)
        self.assertFalse(self.clock.targets)
        self.report("first", 100.25, now=10.25)
        self.assertAlmostEqual(self.report("late", 100.25, 0.048, now=10.25), 100.25)
        self.assertAlmostEqual(self.clock.target("first", None, 10.5, 102, 1000, 12), 100.452)

    def test_staggered_polls_leave_late_viewer_and_neighbors_at_normal_speed(self):
        offsets = {"tv": 0, "mac": 0.006, "near": 0.045, "xr": 0.066}
        for now in (10, 11):
            for name, delay in offsets.items():
                self.report(name, now + 90, delay, now)
        self.assertEqual(set(self.clock.targets), {"tv", "mac"})
        self.assertAlmostEqual(self.report("tv", 101.2, now=11.2), 101.134)
        for name in ("xr", "near"):
            self.assertEqual(self.report(name, 102, offsets[name], 12, edge=104), 102)
        self.assertAlmostEqual(self.report("mac", 103, 0.006, 13, edge=105), 102.940)

    def test_transient_request_jitter_does_not_slow_the_group(self):
        self.report("first", 100)
        self.report("late", 100, 0.038)
        self.report("first", 102, now=12, edge=104)
        self.report("late", 102, 0.020, now=12, edge=104)
        self.assertEqual(self.clock.targets, {})

    def test_expired_out_of_window_and_conflicting_samples(self):
        self.report("first", 100)
        self.report("second", 100, 0.4, now=14)
        self.assertIsNone(self.report("outside", 70, now=14))
        self.clock.target("third", (100, {i: i / 5 for i in range(6)}), 14, 102, 1000, 12)
        self.assertEqual(self.clock.targets, {})

    def test_header_is_bounded_and_repeated_frames_are_ignored(self):
        self.assertIsNone(bridgeclock.report("wait"))
        position, ages = bridgeclock.report("4.5,a.20,b.40,a.60,c.100,d.120")
        self.assertEqual((position, ages), (4.5, {11: 0.04, 12: 0.1, 13: 0.12}))
        for bad in ("", "4," + "0.1," * 500, "nan,a.20,b.40,a.60,c.100,d.120",
                    "1,a.20,b.40,c.60,d.70,e.4001", "1,a.1,b.1,c.1,d.1,g.1"):
            with self.assertRaises(ValueError):
                bridgeclock.report(bad)
