"""Hub watch sessions: one stream played for the browser on a free line, giving way to a tune."""

import os
import threading
import time
import unittest

from app import hub as hubmod
from tests.fixtures.hub.support import EngineCommand, Reader, channel, config, fake_stream_url, provider, wait_for


def make(cfg, *flags):
    eng = EngineCommand(*flags)
    return hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=eng), eng


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class HoldStop:
    """A line hold's stop callback that gives the line back."""

    def __init__(self, hub):
        self.hub = hub
        self.hold = None
        self.calls = 0

    def __call__(self):
        self.calls += 1
        self.hub.line_release(self.hold)


class HubWatchTests(unittest.TestCase):
    def setUp(self):
        hubmod.RESTART_DELAY = 0.05

    def test_watch_takes_a_free_line_and_close_releases_after_engine_dead(self):
        h, _ = make(config([provider("p1", 1)], []))
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        self.assertIsInstance(w, hubmod.WatchSession)
        self.assertEqual(w.reason, "")
        self.assertEqual(h.status()[0]["clients"][0]["platform"], "Web")
        w.viewer_platform = "Web Admin"
        self.assertEqual(h.status()[0]["clients"][0]["platform"], "Web Admin")
        r = Reader(w)
        r.start()
        self.assertTrue(wait_for(lambda: r.bytes > 188 * 50))
        self.assertEqual(r.misaligned, 0)
        self.assertEqual(h.line_status()[0]["used"], 1)
        pid = w.proc.pid
        seen = []
        real_release = h._release

        def release(session):
            seen.append(alive(pid))
            real_release(session)
        h._release = release
        w.stop()
        self.assertEqual(seen, [False])           # the engine was dead before the slot came back
        self.assertEqual(w.reason, "stopped")
        self.assertTrue(r.finished.wait(5))
        self.assertEqual(h.line_status()[0]["used"], 0)
        self.assertEqual(h.status(), [])

    def test_watch_refused_when_line_busy(self):
        h, eng = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]))
        s = h.open("uuid-1", "ip", "ua")
        self.assertIsNone(h.open_watch("p1", "s1", "Cat Court", "ip", "ua"))
        self.assertFalse(s.closed)
        self.assertEqual(h.line_status()[0]["used"], 1)
        s.close()

    def test_watch_refused_for_unknown_or_switched_off_provider(self):
        off = provider("p2", 1)
        off["enabled"] = False
        h, _ = make(config([provider("p1", 1), off], []))
        self.assertIsNone(h.open_watch("nope", "s1", "Cat Court", "ip", "ua"))
        self.assertIsNone(h.open_watch("p2", "s1", "Cat Court", "ip", "ua"))
        self.assertTrue(all(l["used"] == 0 for l in h.line_status()))

    def test_watch_never_takes_a_line_a_tune_is_freeing(self):
        # A tune freeing a line of this provider (it stopped a watch or a movie there) keeps it: a waiting browser watch
        # asking again would otherwise take it first, and the tune would find no free line.
        h, _ = make(config([provider("p1", 1)], []))
        owner = object()
        with h._lock:
            h._start_evicting_locked({"p1"}, owner)
        self.assertIsNone(h.open_watch("p1", "s1", "Cat Court", "ip", "ua"))
        self.assertEqual(h.line_status()[0]["used"], 0)
        h._done_evicting({"p1"}, owner)
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        self.assertIsInstance(w, hubmod.WatchSession)
        w.stop()

    def test_a_tune_freeing_nothing_never_lifts_another_tunes_guard(self):
        # Tune A picks a watch to stop while its viewer stops it too. Tune B of the same provider meanwhile finds
        # nothing to stop: when it gives up it must not lift A's guard, or a new browser watch takes the line A frees.
        cfg = config([provider("p1", 1)], [channel(1, [("p1", "a")]), channel(2, [("p1", "b")])])
        h, _ = make(cfg, "--ignore-term")
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        r = Reader(w)
        r.start()
        self.assertTrue(wait_for(lambda: r.bytes > 188 * 50))
        real_info = hubmod.log.info

        def info(msg, *args):
            if threading.current_thread().name == "tuneA" and "to free its line" in msg:
                threading.Thread(target=w.stop, args=("stopped",)).start()
                wait_for(lambda: w.closed, 2)
            return real_info(msg, *args)
        gap = []
        real_wait = h.released_within

        def released_within(holds, timeout):
            ok = real_wait(holds, timeout)
            if threading.current_thread().name == "tuneA":
                gap.append(h.open_watch("p1", "s2", "Raccoon Network", "ip", "ua"))   # before A asks again
            return ok
        h.released_within = released_within
        hubmod.log.info = info
        res = {}
        try:
            a = threading.Thread(target=lambda: res.__setitem__("A", h.open("uuid-1", "ip", "ua")), name="tuneA")
            a.start()
            self.assertTrue(wait_for(lambda: w.closed, 5))
            time.sleep(0.2)
            res["B"] = h.open("uuid-2", "ip", "ua")
            a.join(20)
        finally:
            hubmod.log.info = real_info
        self.assertEqual(gap, [None])                  # the browser watch did not get the line A was freeing
        tuned = [res[k] for k in ("A", "B") if res.get(k) is not None]
        self.assertEqual(len(tuned), 1)                # a tune got it (B may wait for the stopping watch too)
        tuned[0].close()

    def test_tune_waits_for_a_watch_that_is_stopping(self):
        # The viewer stopped the watch, but its engine takes a moment to die and the line is still held: a tune
        # arriving then waits for it instead of getting no line (and the stream limit message).
        h, _ = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]), "--ignore-term")
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        r = Reader(w)
        r.start()
        self.assertTrue(wait_for(lambda: r.bytes > 188 * 50))
        stopper = threading.Thread(target=w.stop, args=("stopped",))
        stopper.start()
        self.assertTrue(wait_for(lambda: w.closed, 2))
        self.assertTrue(h.holding(w))                 # closed, line still held
        s = h.open("uuid-1", "ip", "ua")
        stopper.join(10)
        self.assertIsNotNone(s)
        self.assertEqual(w.reason, "stopped")          # the viewer's reason is kept
        self.assertEqual(h.line_status()[0]["used"], 1)
        s.close()

    def test_tune_waits_for_a_stopping_watch_before_stopping_a_playing_one(self):
        h, _ = make(config([provider("p1", 2)], [channel(1, [("p1", "a")])]), "--ignore-term")
        playing = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        stopping = h.open_watch("p1", "s2", "Raccoon Network", "ip", "ua")
        readers = [Reader(playing), Reader(stopping)]
        for r in readers:
            r.start()
        self.assertTrue(wait_for(lambda: all(r.bytes > 188 * 50 for r in readers)))
        stopper = threading.Thread(target=stopping.stop, args=("stopped",))
        stopper.start()
        self.assertTrue(wait_for(lambda: stopping.closed, 2))
        s = h.open("uuid-1", "ip", "ua")
        stopper.join(10)
        self.assertIsNotNone(s)
        self.assertEqual(playing.reason, "")           # the playing watch keeps its line
        self.assertFalse(playing.closed)
        s.close()
        playing.stop()

    def test_two_tunes_never_wait_for_the_same_stopping_watch(self):
        # Each tune frees its own line: the second stops the other watch instead of waiting for the first one's.
        h, _ = make(config([provider("p1", 2)], [channel(1, [("p1", "a")]), channel(2, [("p1", "b")])]),
                    "--ignore-term")
        watches = [h.open_watch("p1", "s%d" % i, "W%d" % i, "ip", "ua") for i in (1, 2)]
        readers = [Reader(w) for w in watches]
        for r in readers:
            r.start()
        self.assertTrue(wait_for(lambda: all(r.bytes > 188 * 50 for r in readers)))
        got = {}
        first = threading.Thread(target=lambda: got.__setitem__("a", h.tune("uuid-1", "ip", "ua")))
        first.start()
        self.assertTrue(wait_for(lambda: any(w.closed for w in watches), 5))
        time.sleep(0.3)                     # the first watch's engine is still dying
        got["b"] = h.tune("uuid-2", "ip", "ua")
        first.join(30)
        self.assertIsNotNone(got["a"][0])
        self.assertIsNotNone(got["b"][0])
        self.assertEqual([w.reason for w in watches], ["taken", "taken"])
        got["a"][0].close()
        got["b"][0].close()

    def test_tune_stops_a_watch_holding_its_line(self):
        h, eng = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]))
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        r = Reader(w)
        r.start()
        self.assertTrue(wait_for(lambda: r.bytes > 0))
        pid = w.proc.pid
        s = h.open("uuid-1", "ip", "ua")
        self.assertIsNotNone(s)
        self.assertEqual((s.provider_id, s.line_id), ("p1", "l1"))
        self.assertEqual(w.reason, "taken")
        self.assertFalse(alive(pid))             # dead before the tune's engine starts
        self.assertEqual(eng.count(), 1)         # the tune's engine has not started yet
        self.assertTrue(r.finished.wait(5))
        r2 = Reader(s)
        r2.start()
        self.assertTrue(wait_for(lambda: r2.bytes > 0))
        self.assertEqual(h.line_status()[0]["used"], 1)
        s.close()
        self.assertTrue(r2.finished.wait(5))

    def test_tune_stops_a_watch_before_a_held_line(self):
        h, _ = make(config([provider("p1", 1, 1)], [channel(1, [("p1", "a")])]))
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        stop = HoldStop(h)
        stop.hold = h.line_hold("p1", "probe", stop)
        self.assertIsNotNone(stop.hold)
        s = h.open("uuid-1", "ip", "ua")
        self.assertIsNotNone(s)
        self.assertEqual(s.line_id, w.line_id)
        self.assertEqual(w.reason, "taken")
        self.assertEqual(stop.calls, 0)          # the hold keeps its line
        self.assertTrue(h.holding(stop.hold))
        s.close()
        h.line_release(stop.hold)

    def test_tune_takes_the_line_from_a_hold(self):
        h, _ = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]))
        stop = HoldStop(h)
        stop.hold = h.line_hold("p1", "probe", stop)
        s = h.open("uuid-1", "ip", "ua")
        self.assertIsNotNone(s)
        self.assertEqual(stop.calls, 1)
        self.assertFalse(h.holding(stop.hold))
        s.close()

    def test_watch_never_charges_feedhealth(self):
        old = hubmod.WATCH_NO_VIDEO
        hubmod.WATCH_NO_VIDEO = 0.3
        try:
            h, eng = make(config([provider("p1", 1)], []), "--freeze-after", "0.2")
            calls = []
            h._health = lambda *a: calls.append(a)
            w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
            r = Reader(w)
            r.start()
            self.assertTrue(r.finished.wait(10))
            self.assertEqual(w.reason, "no_video")
            self.assertEqual(eng.count(), 1)     # no restart
            w._watch("[hlsloop stream] status: 10 min, 0 switches, 0s keepalive, reserve 50s")
            w._watch("[hlsloop stream] offline placeholder")
            self.assertEqual(calls, [])
            self.assertEqual(list(w.events), [])
            self.assertEqual(h.line_status()[0]["used"], 0)
        finally:
            hubmod.WATCH_NO_VIDEO = old

    def test_watch_ends_when_its_engine_ends(self):
        h, eng = make(config([provider("p1", 1)], []), "--exit-after", "0.3")
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        r = Reader(w)
        r.start()
        self.assertTrue(r.finished.wait(10))
        self.assertEqual(w.reason, "engine_ended")
        self.assertEqual(eng.count(), 1)         # no restart
        self.assertEqual(h.line_status()[0]["used"], 0)

    def test_watch_keeps_encoder_and_input_format(self):
        h, _ = make(config([provider("p1", 1)], []))
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        w._watch("[hlsloop] transcoding with the CPU (libx264)")
        w._watch('[hlsloop] provider format: {"video": "h264 1080p", "audio": "aac 2ch"}')
        self.assertEqual(w.encoder, "the CPU (libx264)")
        self.assertEqual(w.input_fmt, {"video": "h264 1080p", "audio": "aac 2ch"})
        w.stop()

    def test_watch_ignored_by_backup_streams_and_instances(self):
        cfg = config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        before = h.backup_streams(1)
        w = h.open_watch("p1", "b", "Channel 1 backup", "ip", "ua")
        self.assertEqual(h.backup_streams(1), before)
        self.assertEqual(h.backup_streams(w.channel_id), [])
        s2 = h.open("uuid-1", "ip", "ua")
        self.assertEqual(s2.instance, 1)
        self.assertEqual(w.instance, 0)
        for x in (s, s2, w):
            x.close()

    def test_failover_never_takes_a_watch_line(self):
        cfg = config([provider("p1", 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        w = h.open_watch("p2", "z", "Cat Court", "ip", "ua")
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a"])   # p2's only line is busy
        self.assertEqual(w.reason, "")
        self.assertFalse(w.closed)
        s.close()
        w.stop()

    def test_engine_gets_non_numeric_channel_id(self):
        h, eng = make(config([provider("p1", 1)], []))
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        r = Reader(w)
        r.start()
        self.assertTrue(wait_for(lambda: r.bytes > 0))
        self.assertEqual(eng.calls[0][3], "w1")
        self.assertEqual(eng.calls[0][1], "fake://p1/l1/s1")
        self.assertEqual(w.channel_id, "w1")
        w.stop()
        self.assertTrue(r.finished.wait(5))
        w2 = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        self.assertEqual(w2.channel_id, "w2")
        w2.stop()

    def test_status_lists_the_watch(self):
        h, _ = make(config([provider("p1", 1)], []))
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        rows = h.status()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["kind"], "watch")
        self.assertEqual(row["channel"], "Watch: Cat Court")
        self.assertEqual((row["provider_id"], row["line_id"]), ("p1", "l1"))
        self.assertEqual(row["line"], "Line 1")
        w.stop()

    def test_line_move_stops_a_watch_holding_the_other_line(self):
        h, _ = make(config([provider("p1", 1, 1)], [channel(1, [("p1", "a")])]))
        s = h.open("uuid-1", "ip", "ua")
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        self.assertNotEqual(s.line_id, w.line_id)
        other = w.line_id
        self.assertTrue(h._move_line(s))
        self.assertEqual(s.line_id, other)
        self.assertEqual(w.reason, "taken")
        self.assertEqual(sorted(l["used"] for l in h.line_status()), [0, 1])
        s.close()

    def test_line_move_never_stops_a_watch_on_its_own_line(self):
        # One line with two connections, a tune and a watch on it, no other line: stopping the watch frees nothing
        # the move can use, so the watch keeps playing.
        h, _ = make(config([provider("p1", 2)], [channel(1, [("p1", "a")])]))
        s = h.open("uuid-1", "ip", "ua")
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        self.assertEqual(s.line_id, w.line_id)
        self.assertFalse(h._move_line(s))
        self.assertEqual(w.reason, "")
        self.assertFalse(w.closed)
        self.assertEqual(h.line_status()[0]["used"], 2)
        s.close()
        w.stop()

    def test_line_move_leaves_a_switch_made_during_its_wait_alone(self):
        # The move stops a watch on the provider's other line; while it waits for that watch, a hand Switch moves the
        # session to another provider. The move must not take a line of the old provider under the new one's id.
        cfg = config([provider("p1", 1, 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        w = h.open_watch("p1", "s1", "Cat Court", "ip", "ua")
        real_wait = h.released_within

        def released_within(holds, timeout):
            ok = real_wait(holds, timeout)
            h.switch(1, 0, "p2", "b")
            return ok
        h.released_within = released_within
        self.assertFalse(h._move_line(s))
        self.assertEqual(w.reason, "taken")
        self.assertEqual((s.provider_id, s.line_id), ("p2", "l1"))
        self.assertEqual(s.url, "fake://p2/l1/b")
        held = {k for k, holders in h._slots.items() if s in holders}
        self.assertEqual(held, {("p2", "l1")})
        s.close()

    def test_switch_stops_a_watch_on_the_target_provider(self):
        cfg = config([provider("p1", 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        w = h.open_watch("p2", "z", "Cat Court", "ip", "ua")
        h.switch(1, 0, "p2", "b")
        self.assertEqual(w.reason, "taken")
        self.assertEqual((s.provider_id, s.line_id), ("p2", "l1"))
        used = {(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()}
        self.assertEqual(used, {("p1", "l1"): 0, ("p2", "l1"): 1})
        s.close()


    def test_a_switch_that_stopped_a_watch_is_not_format_checked(self):
        # The only line of the target provider was a watch's, so the Switch stopped it to take the line. A probe
        # would then spend a viewer's stream on a test, and a refused Switch would leave that watch gone for
        # nothing: the format is read on a line that was idle, never on one freed by stopping someone.
        cfg = config([provider("p2", 1), provider("p3", 1)], [channel(1, [("p2", "b"), ("p3", "c")])],
                     transcode="off")
        probed = []

        def probe(fmt, url, route):
            probed.append(url)
            return {}

        h = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand(), stream_probe=probe)
        s = h.open("uuid-1", "ip", "ua")
        self.assertIsNotNone(s)
        s.had_video = True
        s.input_fmt = {"video": "H.264 · 1920x1080 · 59.94 fps", "audio": "AAC-LC · 48 kHz stereo"}
        w = h.open_watch("p3", "z", "Cat Court", "ip", "ua")
        self.assertIsNotNone(w)
        h.switch(1, 0, "p3", "c")
        self.assertEqual(w.reason, "taken")
        self.assertEqual(s.cur_key, ("p3", "c"))
        self.assertEqual(probed, [], "a watch was stopped: the switch is not checked")
        s.close()


        # The Switch stops a watch on the target provider; while it waits, the DVR connection leaves and a new one on
        # the same channel gets the same instance number. The Switch was for the old one: the new one keeps playing.
        cfg = config([provider("p1", 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])])
        h, _ = make(cfg)
        a = h.open("uuid-1", "ip", "ua")
        w = h.open_watch("p2", "z", "Cat Court", "ip", "ua")
        real_wait = h.released_within
        new = []

        def released_within(holds, timeout):
            ok = real_wait(holds, timeout)
            a.close()
            new.append(h.open("uuid-1", "ip", "ua"))
            return ok
        h.released_within = released_within
        with self.assertRaises(LookupError):
            h.switch(1, 0, "p2", "b")
        self.assertEqual(w.reason, "taken")
        b = new[0]
        self.assertEqual(b.instance, a.instance)
        self.assertEqual((b.provider_id, b.line_id, b.stream_id), ("p1", "l1", "a"))
        used = {(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()}
        self.assertEqual(used, {("p1", "l1"): 1, ("p2", "l1"): 0})
        b.close()

if __name__ == "__main__":
    unittest.main()
