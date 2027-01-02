"""Tests for the ah4c-style hub: one DVR connection, one engine, one line slot."""

import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from app import hub as hubmod
from tests.fixtures.hub.support import EngineCommand, Reader, channel, config, fake_stream_url, provider


def make(cfg, *flags):
    eng = EngineCommand(*flags)
    return hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=eng), eng


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class HubTests(unittest.TestCase):
    def setUp(self):
        hubmod.RESTART_DELAY = 0.05

    def test_stream_flows_and_close_releases_slot_and_kills_engine(self):
        h, _ = make(config([provider("p1", 1)], [channel(1, [("p1", "s1")])]))
        s = h.open("uuid-1", "1.2.3.4", "DVR")
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: r.bytes > 188 * 50))
        self.assertEqual(r.misaligned, 0)
        pid = s.proc.pid
        self.assertEqual(h.line_status()[0]["used"], 1)
        s.close()
        self.assertTrue(r.finished.wait(5))
        self.assertTrue(wait_for(lambda: not alive(pid)))
        self.assertEqual(h.line_status()[0]["used"], 0)
        self.assertEqual(h.status(), [])

    def test_busy_line_gives_none_then_second_line_then_other_provider(self):
        cfg = config([provider("p1", 1, 1), provider("p2", 1)],
                     [channel(1, [("p1", "a"), ("p2", "b")]), channel(2, [("p1", "c"), ("p2", "d")]),
                      channel(3, [("p1", "e"), ("p2", "f")]), channel(4, [("p1", "g")])])
        h, _ = make(cfg)
        s1 = h.open("uuid-1", "ip", "ua")
        s2 = h.open("uuid-2", "ip", "ua")
        s3 = h.open("uuid-3", "ip", "ua")
        self.assertEqual((s1.provider_id, s1.line_id), ("p1", "l1"))
        self.assertEqual((s2.provider_id, s2.line_id), ("p1", "l2"))
        self.assertEqual((s3.provider_id, s3.line_id), ("p2", "l1"))
        self.assertEqual(h.tune("uuid-4", "ip", "ua"), (None, True))   # every line its stream could use is taken
        s1.close()
        s4, full = h.tune("uuid-4", "ip", "ua")
        self.assertFalse(full)
        self.assertEqual((s4.provider_id, s4.line_id), ("p1", "l1"))
        for s in (s2, s3, s4):
            s.close()
        self.assertTrue(all(l["used"] == 0 for l in h.line_status()))

    def test_unlimited_line_and_disabled_or_unknown_channel(self):
        h, _ = make(config([provider("p1", 0)], [channel(1, [("p1", "a")]), channel(2, [("p1", "b")], enabled=False)]))
        a = h.open("uuid-1", "ip", "ua")
        b = h.open("uuid-1", "ip", "ua")
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)
        self.assertIsNone(h.open("uuid-2", "ip", "ua"))
        self.assertIsNone(h.open("nope", "ip", "ua"))
        self.assertEqual([h.tune(u, "ip", "ua") for u in ("uuid-2", "nope")], [(None, False)] * 2)   # not the limit
        a.close()
        b.close()

    def test_a_free_line_without_an_address_is_not_the_stream_limit(self):
        h = hubmod.Hub(lambda: config([provider("p1", 1)], [channel(1, [("p1", "a")])]), stream_url=lambda *a: None,
                       engine_command=EngineCommand())
        self.assertEqual(h.tune("uuid-1", "ip", "ua"), (None, False))
        self.assertEqual(h.line_status()[0]["used"], 0)

    def test_close_without_reading_and_double_close(self):
        h, eng = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]))
        s = h.open("uuid-1", "ip", "ua")
        s.close()
        s.close()
        self.assertEqual(eng.count(), 0)  # engine never started
        self.assertEqual(h.line_status()[0]["used"], 0)
        self.assertIsNotNone(h.open("uuid-1", "ip", "ua"))

    def test_url_failure_releases_and_tries_next_stream(self):
        cfg = config([provider("p1", 1), provider("p2", 1)], [channel(1, [("p1", "bad"), ("p2", "ok")])])

        def url(p, l, sid):
            if sid == "bad":
                raise ValueError("gone")
            return fake_stream_url(p, l, sid)
        h = hubmod.Hub(lambda: cfg, stream_url=url, engine_command=EngineCommand())
        s = h.open("uuid-1", "ip", "ua")
        self.assertEqual(s.provider_id, "p2")
        used = {(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()}
        self.assertEqual(used, {("p1", "l1"): 0, ("p2", "l1"): 1})
        s.close()

    def test_engine_crash_restarts_on_same_slot(self):
        h, eng = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]), "--exit-after", "0.3")
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: eng.count() >= 3, 10))
        self.assertFalse(r.finished.is_set())
        self.assertEqual(h.line_status()[0]["used"], 1)
        s.close()
        self.assertTrue(r.finished.wait(5))
        self.assertEqual(h.line_status()[0]["used"], 0)

    def test_crashing_engine_keeps_restarting_with_keepalive(self):
        """Never give up while the DVR is connected; null packets fill the gaps between engines."""
        hubmod.RESTART_DELAY, old_max = 0.0, hubmod.BACKOFF_MAX
        hubmod.BACKOFF_MAX = 0.0
        try:
            h, eng = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]), "--exit-after", "0.05")
            s = h.open("uuid-1", "ip", "ua")
            r = Reader(s)
            r.start()
            self.assertTrue(wait_for(lambda: eng.count() >= 8, 15))
            self.assertFalse(r.finished.is_set())
            self.assertEqual(r.misaligned, 0)
            s.close()
            self.assertTrue(r.finished.wait(5))
            self.assertEqual(h.line_status()[0]["used"], 0)
        finally:
            hubmod.BACKOFF_MAX = old_max

    def test_null_packets_fill_the_restart_wait_before_any_video(self):
        """Before a tune's first video the engines send null packets; the hub's wait between them must too,
        or a long backoff is silence past the DVR's watchdog."""
        hubmod.RESTART_DELAY, old_max = 2.5, hubmod.BACKOFF_MAX
        hubmod.BACKOFF_MAX = 2.5
        try:
            h, eng = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]), "--nulls-only", "--exit-after", "0.3")
            s = h.open("uuid-1", "ip", "ua")
            times = []

            def read():
                for data in s.iter_bytes():
                    times.append((time.monotonic(), data))
            threading.Thread(target=read, daemon=True).start()
            self.assertTrue(wait_for(lambda: eng.count() >= 2, 10))
            time.sleep(0.5)
            s.close()
            self.assertFalse(s.had_video)
            gaps = [b[0] - a[0] for a, b in zip(times, times[1:])]
            self.assertLess(max(gaps), 1.5)
            self.assertTrue(all(len(d) % 188 == 0 and d[0] == 0x47 for _, d in times))
        finally:
            hubmod.BACKOFF_MAX = old_max

    def test_frozen_engine_is_restarted(self):
        old = hubmod.STALL_TIMEOUT
        hubmod.STALL_TIMEOUT = 0.6
        try:
            h, eng = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]), "--freeze-after", "0.3")
            s = h.open("uuid-1", "ip", "ua")
            r = Reader(s)
            r.start()
            self.assertTrue(wait_for(lambda: eng.count() >= 2, 10))
            self.assertTrue(any(e["kind"] == "restart" and "froze" in e["text"] for e in s.events))
            s.close()
            self.assertTrue(r.finished.wait(5))
        finally:
            hubmod.STALL_TIMEOUT = old

    def test_no_video_retunes_and_moves_to_another_line(self):
        old = hubmod.DEAD_TIMEOUT
        hubmod.DEAD_TIMEOUT = 0.5
        try:
            h, eng = make(config([provider("p1", 1, 1)], [channel(1, [("p1", "a")])]), "--nulls-only")
            s = h.open("uuid-1", "ip", "ua")
            first = s.line_id
            r = Reader(s)
            r.start()
            self.assertTrue(wait_for(lambda: eng.count() >= 3, 15))
            self.assertFalse(r.finished.is_set())
            self.assertNotEqual(s.line_id, first)   # second retune in a row moved to the free line
            used = sorted(l["used"] for l in h.line_status())
            self.assertEqual(used, [0, 1])          # never two lines at once
            s.close()
            self.assertTrue(r.finished.wait(5))
            self.assertTrue(all(l["used"] == 0 for l in h.line_status()))
        finally:
            hubmod.DEAD_TIMEOUT = old

    def test_failover_holds_other_providers_line_and_failed_stream_goes_last(self):
        cfg = config([provider("p1", 1), provider("p2", 1)],
                     [channel(1, [("p1", "a"), ("p2", "b")]), channel(2, [("p2", "c")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        h.backup_urls(1)
        ref_b = sorted(hubmod.url_refs("fake://p2/l1/b"))[0]
        s._watch("[hlsloop stream] stalled; switching to stream 2 of 2 [ref %s]" % ref_b)
        self.assertEqual(s.extra_slots, [("p2", "l1")])
        self.assertEqual(s.stream_no, 2)
        self.assertIsNone(h.open("uuid-2", "ip", "ua"))        # p2's only line is now held
        ref_a = sorted(hubmod.url_refs("fake://p1/l1/a"))[0]
        s._watch("[hlsloop stream] stream 1 of 2 failed; not using it again for 60s [ref %s]" % ref_a)
        self.assertEqual(h.backup_urls(1)[0], "fake://p2/l1/b")  # the failed main stream goes last
        s.close()
        self.assertTrue(all(l["used"] == 0 for l in h.line_status()))

    def test_engine_ignoring_sigterm_is_killed(self):
        h, _ = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]), "--ignore-term")
        hubmod.STOP_TIMEOUT = 0.5
        try:
            s = h.open("uuid-1", "ip", "ua")
            r = Reader(s)
            r.start()
            self.assertTrue(wait_for(lambda: r.bytes > 0))
            pid = s.proc.pid
            s.close()
            self.assertTrue(wait_for(lambda: not alive(pid), 5))
        finally:
            hubmod.STOP_TIMEOUT = 3.0

    def test_concurrent_tunes_never_exceed_limit(self):
        chans = [channel(i, [("p1", str(i))]) for i in range(1, 41)]
        h, _ = make(config([provider("p1", 2, 3)], chans))
        got, lock = [], threading.Lock()

        def worker(i):
            s = h.open("uuid-%d" % i, "ip", "ua")
            if s is not None:
                with lock:
                    got.append(s)
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 41)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(got), 5)
        for line in h.line_status():
            self.assertLessEqual(line["used"], line["max"])
        for s in got:
            s.close()
        self.assertTrue(all(l["used"] == 0 for l in h.line_status()))

    def test_provider_total_cap(self):
        p = provider("p1", 1, 1, 1)
        p["max_streams"] = 2
        h, _ = make(config([p], [channel(i, [("p1", str(i))]) for i in (1, 2, 3)]))
        a = h.open("uuid-1", "ip", "ua")
        b = h.open("uuid-2", "ip", "ua")
        self.assertIsNone(h.open("uuid-3", "ip", "ua"))
        a.close()
        c = h.open("uuid-3", "ip", "ua")
        self.assertIsNotNone(c)
        b.close()
        c.close()

    def test_close_from_other_thread_while_reading(self):
        h, _ = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]))
        for _ in range(5):
            s = h.open("uuid-1", "ip", "ua")
            r = Reader(s)
            r.start()
            self.assertTrue(wait_for(lambda: r.bytes > 0))
            pid = s.proc.pid
            stdout = s.proc.stdout
            s.close()                      # another thread, while the reader is in os.read
            self.assertTrue(r.finished.wait(5))
            self.assertTrue(wait_for(lambda: not alive(pid)))
            self.assertTrue(stdout.closed)  # the reader closed its own pipe
            self.assertEqual(h.line_status()[0]["used"], 0)

    def test_backup_urls_use_session_line(self):
        cfg = config([provider("p1", 1, 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p1", "b"), ("p2", "c")]),
                                                                 channel(2, [("p1", "z")])])
        h, _ = make(cfg)
        other = h.open("uuid-2", "ip", "ua")   # takes p1/l1
        s = h.open("uuid-1", "ip", "ua")       # gets p1/l2
        self.assertEqual(h.backup_urls(1), ["fake://p1/l2/a", "fake://p1/l2/b", "fake://p2/l1/c"])
        s.close()
        other.close()


    def test_a_backup_on_a_provider_playing_through_another_exit_keeps_that_exit(self):
        # p2 is on air through gluetun-b. A failover of this direct session onto p2 must reach p2 by gluetun-b
        # too (not by its configured route, and not by this session's), so p2 is never seen from two addresses.
        cfg = config([provider("p1", 2), provider("p2", 2)],
                     [channel(1, [("p1", "a"), ("p2", "b")]), channel(2, [("p2", "c")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")                          # p1, direct
        t = h.open("uuid-2", "ip", "ua")                          # p2
        t.egress_socks = "gluetun-b:1080"
        pairs = h.backup_streams(1)
        self.assertEqual([u for u, _ in pairs], ["fake://p1/l1/a", "fake://p2/l1/b"])
        self.assertEqual(dict(pairs)["fake://p2/l1/b"], "gluetun-b:1080")
        self.assertEqual(dict(pairs)["fake://p1/l1/a"], "", "the session's own provider: its own (direct) route")
        t.close()
        s.close()

    def test_a_fastchannels_tune_and_backup_go_direct_whatever_the_egress_settings(self):
        from app import egress as egressmod
        fc = dict(provider("p9", 0), type="fastchannels")
        cfg = config([provider("p1", 2), fc], [channel(1, [("p9", "a"), ("p1", "b")]), channel(2, [("p1", "c"), ("p9", "d")])])
        cfg["egress"] = egressmod.default_settings() | {
            "enabled": True, "default_endpoint": "warp", "assignments": {"p9": "warp"},
            "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"}]}
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.assertEqual(s.provider_id, "p9")
        self.assertIsNone(s.egress_socks)
        # Provider preference (HDHomeRun > FastChannels > IPTV) outranks stored order:
        # channel 2 lists IPTV first but still tunes FastChannels, direct (never the warp route).
        t = h.open("uuid-2", "ip", "ua")
        self.assertEqual((t.provider_id, t.egress_socks), ("p9", None))
        s.close()
        t.close()
        # With channel 2's FastChannels stream disabled, IPTV plays by its warp route.
        import copy as _copy
        cfg2 = _copy.deepcopy(cfg)
        for ch in cfg2["channels"]:
            if ch.get("id") == 2:
                for st in ch["streams"]:
                    if st.get("provider") == "p9":
                        st["disabled"] = True
        h, _ = make(cfg2)
        t = h.open("uuid-2", "ip", "ua")
        self.assertEqual((t.provider_id, t.egress_socks), ("p1", "127.0.0.1:1082"))
        self.assertEqual(dict(h.backup_streams(2))["fake://p1/l1/c"], "127.0.0.1:1082")
        t.fmt = "ts"                     # tsloop reaches backups by its own (VPN) route: FC is no backup for it
        self.assertEqual(h.backup_urls(2), ["fake://p1/l1/c"])
        t.close()

    def test_live_egress_of_a_fastchannels_provider_is_never_an_endpoint(self):
        # Even a session somehow carrying warp socks cannot lend them to the provider's other requests:
        # live_egress answers direct for a direct-only provider, whatever is playing (Dec 2026: warp is
        # for IPTV providers only, never anything FastChannels).
        from app import egress as egressmod
        fc = dict(provider("p9", 0), type="fastchannels")
        cfg = config([provider("p1", 2), fc], [channel(1, [("p9", "a")])])
        cfg["egress"] = egressmod.default_settings() | {
            "enabled": True, "default_endpoint": "warp", "assignments": {"p9": "warp"},
            "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"}]}
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        s.egress_socks = "127.0.0.1:1082"      # a route no FC session should ever carry
        self.assertEqual(h.live_egress("p9"), "")
        s.close()

    def test_a_hand_switch_onto_a_fastchannels_stream_goes_direct(self):
        from app import egress as egressmod
        fc = dict(provider("p9", 0), type="fastchannels")
        cfg = config([provider("p1", 2), fc], [channel(1, [("p1", "b"), ("p9", "d")])])
        cfg["egress"] = egressmod.default_settings() | {
            "enabled": True, "default_endpoint": "warp", "assignments": {"p9": "warp"},
            "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"}]}
        h, _ = make(cfg)
        # Provider preference (PR #48) tunes FastChannels first now, so block its stream for the tune:
        # the switch under test then starts from the IPTV warp route, as before.
        h._bad[("p9", "d")] = [time.monotonic() + 60, 1]
        s = h.open("uuid-1", "ip", "ua")                    # p1 by warp (the FC stream is marked bad)
        self.assertEqual((s.provider_id, s.stream_id, s.egress_socks), ("p1", "b", "127.0.0.1:1082"))
        # The FC backup of this warp session is still reached directly.
        self.assertEqual(dict(h.backup_streams(1))["fake://p9/l1/d"], "")
        h.switch(1, 0, "p9", "d")
        self.assertEqual((s.provider_id, s.egress_socks, s.egress_name), ("p9", None, "direct"))
        s.close()

    def test_a_fastchannels_backup_with_no_play_address_is_left_out(self):
        # FC answered no play address (or is down): stream_url raises, and the failover list goes on without it.
        from app.providers.net import ProviderError
        fc = dict(provider("p9", 0), type="fastchannels")
        cfg = config([provider("p1", 2), fc], [channel(1, [("p1", "a"), ("p9", "d"), ("p1", "b")])])

        def url(p, l, sid):
            if p.get("id") == "p9":
                raise ProviderError("FastChannels did not answer")
            return fake_stream_url(p, l, sid)
        h = hubmod.Hub(lambda: cfg, stream_url=url, engine_command=EngineCommand())
        s = h.open("uuid-1", "ip", "ua")
        self.assertEqual(h.backup_streams(1), [("fake://p1/l1/a", ""), ("fake://p1/l1/b", "")])
        s.close()

    def test_a_hand_switch_back_to_the_own_provider_leaves_by_its_own_route(self):
        # Tuned p1 by A, failed over to p2 by B; a hand switch to another p1 stream must play p1 by A again.
        cfg = config([provider("p1", 2), provider("p2", 2)], [channel(1, [("p1", "a"), ("p1", "z"), ("p2", "b")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        s.egress_socks = s.home_socks = "A:1080"
        s.egress_socks, s.cur_key = "B:1080", ("p2", "b")          # what _follow leaves after the failover
        s.egress_name = "failover"
        h.switch(1, 0, "p1", "z")
        self.assertEqual((s.egress_socks, s.egress_name), ("A:1080", "live"))
        s.egress_socks, s.egress_name, s.cur_key = None, "direct", ("p2", "b")     # the same, from the antenna
        h.switch(1, 0, "p1", "z")
        self.assertEqual((s.egress_socks, s.egress_name), ("A:1080", "live"))
        self.assertEqual(h.live_egress("p1"), "A:1080")
        s.close()

    def test_a_failback_joins_the_own_providers_live_route(self):
        # This session is away on p2; meanwhile another session tuned p1 by Y. Failing back must use Y, not A.
        cfg = config([provider("p1", 2), provider("p2", 2)],
                     [channel(1, [("p1", "a"), ("p2", "b")]), channel(2, [("p1", "c")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        s.egress_socks, s.home_socks, s.cur_key = "B:1080", "A:1080", ("p2", "b")
        t = h.open("uuid-2", "ip", "ua")
        t.egress_socks = "Y:1080"
        self.assertEqual(dict(h.backup_streams(1))["fake://p1/l1/a"], "Y:1080")
        t.close()
        s.close()

    def test_an_mpeg_ts_session_never_fails_over_onto_a_provider_live_elsewhere(self):
        # tsloop reaches every stream by its own tuned route, so p2 (live by B) is not in its own failover list.
        cfg = config([provider("p1", 2, fmt="ts"), provider("p2", 2, fmt="ts")],
                     [channel(1, [("p1", "a"), ("p2", "b")]), channel(2, [("p2", "c")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.assertEqual(s.fmt, "ts")
        t = h.open("uuid-2", "ip", "ua")
        t.egress_socks = "B:1080"
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a"])
        t.egress_socks = None                                     # p2 now on the same (direct) route: allowed
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p2/l1/b"])
        t.close()
        s.close()

    def test_backup_slot_respects_line_limit_and_is_released_once(self):
        cfg = config([provider("p1", 1), provider("p2", 1)],
                     [channel(1, [("p1", "a"), ("p2", "b")]), channel(2, [("p2", "c")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")                          # p1/l1
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p2/l1/b"])
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p2/l1/b"])
        used = {(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()}
        self.assertEqual(used, {("p1", "l1"): 1, ("p2", "l1"): 0})  # reading the list reserves nothing
        t = h.open("uuid-2", "ip", "ua")                          # so another channel can still tune p2
        self.assertEqual(t.provider_id, "p2")
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a"])     # p2 now busy: left out
        s.close()
        s.close()
        t.close()
        self.assertTrue(all(l["used"] == 0 for l in h.line_status()))

    def test_backup_omitted_when_other_provider_is_full(self):
        cfg = config([provider("p1", 1), provider("p2", 1)],
                     [channel(1, [("p1", "a"), ("p2", "b")]), channel(2, [("p2", "c")])])
        h, _ = make(cfg)
        other = h.open("uuid-2", "ip", "ua")                      # takes p2/l1
        s = h.open("uuid-1", "ip", "ua")
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a"])
        self.assertEqual(s.extra_slots, [])
        other.close()
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p2/l1/b"])  # free again: reserved now
        s.close()
        self.assertTrue(all(l["used"] == 0 for l in h.line_status()))

    def test_backup_respects_provider_total_cap(self):
        p2 = provider("p2", 1, 1)
        p2["max_streams"] = 1
        cfg = config([provider("p1", 1), p2], [channel(1, [("p1", "a"), ("p2", "b")]), channel(2, [("p2", "c")])])
        h, _ = make(cfg)
        other = h.open("uuid-2", "ip", "ua")                      # p2/l1; p2/l2 is free but p2 is at its cap
        s = h.open("uuid-1", "ip", "ua")
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a"])
        with self.assertRaisesRegex(ValueError, "no free line"):
            h.switch(1, 0, "p2", "b")
        for line in h.line_status():
            if line["provider_id"] == "p2":
                self.assertLessEqual(line["used"], 1)
        other.close()
        s.close()
        self.assertTrue(all(l["used"] == 0 for l in h.line_status()))

    def test_hls_direct_is_per_channel_in_a_split_lineup(self):
        # In a split lineup only the HLS-served channel's engine stores segments; its TS neighbour in
        # the same lineup keeps the historical path.
        fc = provider("fc", 1, fmt="hls")
        fc["type"] = "fastchannels"
        cfg = config([fc, provider("p1", 1)],
                     [channel(1, [("fc", "x1")]), channel(2, [("p1", "a")])])
        cfg["transcode"] = "off"
        cfg["channels"][0]["streams"] = [{"provider": "fc", "stream_id": "x1", "format": "hls",
                                          "url": "http://bridge.local:8765/fc/x/playlist.m3u8"}]
        cfg["lineups"] = [{"id": "main", "name": "Main", "guide": "xmltv", "direct_hls": True, "channels": [1, 2]}]
        h, _ = make(cfg)
        self.assertTrue(h.channel_hls_direct(1))
        self.assertFalse(h.channel_hls_direct(2))
        self.assertFalse(h.channel_hls_direct(99))

    def test_backup_urls_need_exactly_one_session(self):
        cfg = config([provider("p1", 0), provider("p2", 0)], [channel(1, [("p1", "a"), ("p2", "b")])])
        h, _ = make(cfg)
        self.assertEqual(h.backup_urls(1), [])                    # nothing streams it: reserve nothing
        a = h.open("uuid-1", "ip", "ua")
        b = h.open("uuid-1", "ip", "ua")
        self.assertEqual((a.instance, b.instance), (0, 1))
        self.assertEqual(h.backup_urls(1), [])
        a.close()
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p2/l1/b"])
        b.close()
        self.assertTrue(all(l["used"] == 0 for l in h.line_status()))

    def test_popen_failure_ends_stream_and_close_releases_once(self):
        h, _ = make(config([provider("p1", 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])]))
        real = hubmod.subprocess.Popen

        def boom(*a, **k):
            raise OSError("no such engine")
        hubmod.subprocess.Popen = boom
        try:
            s = h.open("uuid-1", "ip", "ua")
            h.backup_urls(1)                                       # read-only, holds nothing
            self.assertEqual(list(s.iter_bytes()), [])
        finally:
            hubmod.subprocess.Popen = real
        self.assertIsNone(s.proc)
        self.assertEqual(sum(l["used"] for l in h.line_status()), 1)
        s.close()
        s.close()
        self.assertTrue(all(l["used"] == 0 for l in h.line_status()))
        self.assertEqual(h.status(), [])

    def test_engine_env_gets_port_and_session_suffix(self):
        h, _ = make(config([provider("p1", 0)], [channel(1, [("p1", "a")])]))
        h.port = 8123
        seen = []
        real = hubmod.subprocess.Popen

        def spy(*a, **k):
            seen.append(k.get("env") or {})
            return real(*a, **k)
        hubmod.subprocess.Popen = spy
        try:
            a = h.open("uuid-1", "ip", "ua")
            b = h.open("uuid-1", "ip", "ua")
            for s in (a, b):
                next(iter(s.iter_bytes()))
        finally:
            hubmod.subprocess.Popen = real
        a.close()
        b.close()
        self.assertEqual([e.get("COAX_PORT") for e in seen], ["8123", "8123"])
        self.assertEqual([e.get("COAX_SESSION") for e in seen], ["", "~1"])
        h.port = None
        h._get_config = lambda: {"server": {"port": 7999}}
        self.assertEqual(h._port(), 7999)

    def test_shutdown_kills_and_releases(self):
        h, _ = make(config([provider("p1", 0)], [channel(i, [("p1", str(i))]) for i in (1, 2)]))
        sessions = [h.open("uuid-%d" % i, "ip", "ua") for i in (1, 2)]
        readers = [Reader(s) for s in sessions]
        for r in readers:
            r.start()
        self.assertTrue(wait_for(lambda: all(s.proc is not None for s in sessions)))
        pids = [s.proc.pid for s in sessions]
        h.shutdown()
        self.assertFalse(any(alive(pid) for pid in pids))  # synchronous: already reaped
        self.assertEqual(h.status(), [])
        self.assertTrue(all(l["used"] == 0 for l in h.line_status()))

class TunerPathTest(unittest.TestCase):
    """A tuner saved both ways is one stream, played through Channels DVR."""

    def test_the_pair_tunes_channels_dvr_and_the_failover_plan_holds_the_antenna_once(self):
        from app.providers import catalog
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(catalog, "DATA_DIR", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)
        catalog.atomic_write_json(catalog.cache_path("p5"),
                                  {"device_id": "107AD491", "streams": [{"stream_id": "11.1"}]})
        catalog.atomic_write_json(catalog.cache_path("dvr-hdhr"), {"streams": [{"stream_id": "107AD491/11.1"}]})
        tuner = dict(provider("p5", 0, fmt="ts"), type="hdhomerun")
        through = dict(provider("dvr-hdhr", 0, fmt="ts"), type="dvrhdhr")
        cfg = config([tuner, through, provider("p1", 1, fmt="ts")],
                     [channel(1, [("p5", "11.1"), ("dvr-hdhr", "107AD491/11.1"), ("p1", "a")])])
        cfg["channels_dvr"] = {"url": "http://dvr:8089"}
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        self.assertEqual((s.provider_id, s.stream_id), ("dvr-hdhr", "107AD491/11.1"))
        plan = h._failover_plan(1)[2]
        self.assertEqual(sorted((p["id"], sid) for p, _l, sid, *_ in plan),
                         [("dvr-hdhr", "107AD491/11.1"), ("p1", "a")])


    def tuned(self, dvr_at_tune, transcode="1080p60"):
        """A session of a channel saved with the tuner's own ref, and the config, whose DVR switch a test flips."""
        from app.providers import catalog
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(catalog, "DATA_DIR", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)
        catalog.atomic_write_json(catalog.cache_path("p5"),
                                  {"device_id": "107AD491", "streams": [{"stream_id": "11.1"}]})
        catalog.atomic_write_json(catalog.cache_path("dvr-hdhr"), {"streams": [{"stream_id": "107AD491/11.1"}]})
        tuner = dict(provider("p5", 0, fmt="ts"), type="hdhomerun")
        through = dict(provider("dvr-hdhr", 0, fmt="ts"), type="dvrhdhr")
        cfg = config([tuner, through, provider("p1", 1, fmt="ts")], [channel(1, [("p5", "11.1"), ("p1", "a")])],
                     transcode=transcode)
        cfg["channels_dvr"] = {"url": "http://dvr:8089", "enabled": dvr_at_tune}
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        return h, s, cfg

    def check_after_the_path_changed(self, h, s, cfg, ref):
        """ref: the antenna on the path now in use; the session stays on the one it tuned."""
        was = s.cur_key
        feeds = h._feeds_view(cfg, s)
        self.assertEqual([(f["provider"], f["stream_id"]) for f in feeds if f["playing"]], [ref])
        self.assertEqual(h._stream_no(cfg, s), 1)
        plan = h._failover_plan(1)[2]
        playing = [(p["id"], sid) for p, _l, sid, _r, _reach, _bad, on in plan if on]
        self.assertEqual(playing, [was])
        self.assertEqual(len(plan), 2)   # the antenna once, on the stream that runs, and the backup
        self.assertEqual([line["id"] for _p, line, *_r, on in plan if on], [s.line_id])
        self.assertIn(s.url, [url for url, _route in h.backup_streams(1)])

    def test_channels_dvr_turned_on_mid_play(self):
        h, s, cfg = self.tuned(False)
        self.assertEqual(s.cur_key, ("p5", "11.1"))
        cfg["channels_dvr"]["enabled"] = True
        self.check_after_the_path_changed(h, s, cfg, ("dvr-hdhr", "107AD491/11.1"))

    def test_channels_dvr_turned_off_mid_play(self):
        h, s, cfg = self.tuned(True)
        self.assertEqual(s.cur_key, ("dvr-hdhr", "107AD491/11.1"))
        cfg["channels_dvr"]["enabled"] = False
        self.check_after_the_path_changed(h, s, cfg, ("p5", "11.1"))

    def test_the_dvr_provider_turned_off_mid_play(self):
        h, s, cfg = self.tuned(True)
        cfg["providers"][1]["enabled"] = False
        self.check_after_the_path_changed(h, s, cfg, ("p5", "11.1"))
        s.had_video, s.encoder = True, ""
        cfg["transcode"] = "off"
        self.assertEqual([(p["id"], sid) for p, _l, sid, *_ in h._failover_plan(1)[2]],
                         [("dvr-hdhr", "107AD491/11.1"), ("p1", "a")])   # a tuner stays transcoded

    def test_the_failover_plan_reads_no_config_under_the_hub_lock(self):
        h, s, cfg = self.tuned(False)
        cfg["channels_dvr"]["enabled"] = True
        h._mark_bad_locked(("p1", "a"))
        real, held = h._get_config, []

        def probing():
            def probe():
                free = h._lock.acquire(blocking=False)
                if free:
                    h._lock.release()
                held.append(not free)
            t = threading.Thread(target=probe)
            t.start()
            t.join(5)
            return real()
        h._get_config = probing
        h._failover_plan(1)
        self.assertTrue(held)
        self.assertFalse(any(held), "config read with the hub lock held")

    def test_a_tuner_keeps_its_backups_after_video_with_transcoding_off_and_the_path_changed(self):
        h, s, cfg = self.tuned(False, transcode="off")
        s.had_video, s.encoder = True, ""
        cfg["channels_dvr"]["enabled"] = True
        self.assertEqual([(p["id"], sid) for p, _l, sid, *_ in h._failover_plan(1)[2]], [("p5", "11.1"), ("p1", "a")])

    def test_health_is_recorded_under_the_path_in_use(self):
        h, s, cfg = self.tuned(False)
        cfg["channels_dvr"]["enabled"] = True
        h.health = mock.Mock()
        h._health("problem", 1, s.cur_key, "dead")
        h._health("switched", 1, s.cur_key, ("p1", "a"))
        through = ("dvr-hdhr", "107AD491/11.1")
        self.assertEqual(h.health.problem.call_args.args, (1, through, "dead"))
        self.assertEqual(h.health.switched.call_args.args, (1, through, ("p1", "a")))

    def test_disabling_the_antenna_moves_a_session_tuned_before_channels_dvr_came_on(self):
        h, s, cfg = self.tuned(False)
        cfg["channels_dvr"]["enabled"] = True
        cfg["channels"][0]["streams"][0]["disabled"] = True
        self.assertIsNotNone(h.feed_disabled(1, "dvr-hdhr", "107AD491/11.1"))
        self.assertEqual(s.cur_key, ("p1", "a"))

    def test_disabling_the_saved_tuner_ref_moves_a_session_playing_it_through_channels_dvr(self):
        from app.providers import catalog
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(catalog, "DATA_DIR", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)
        catalog.atomic_write_json(catalog.cache_path("p5"),
                                  {"device_id": "107AD491", "streams": [{"stream_id": "11.1"}]})
        catalog.atomic_write_json(catalog.cache_path("dvr-hdhr"), {"streams": [{"stream_id": "107AD491/11.1"}]})
        tuner = dict(provider("p5", 0, fmt="ts"), type="hdhomerun")
        through = dict(provider("dvr-hdhr", 0, fmt="ts"), type="dvrhdhr")
        cfg = config([tuner, through, provider("p1", 1, fmt="ts")], [channel(1, [("p5", "11.1"), ("p1", "a")])])
        cfg["channels_dvr"] = {"url": "http://dvr:8089"}
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        feeds = h._feeds_view(cfg, s)
        self.assertEqual([(f["provider"], f["playing"]) for f in feeds], [("dvr-hdhr", True), ("p1", False)])
        cfg["channels"][0]["streams"][0]["disabled"] = True
        h.feed_disabled(1, "dvr-hdhr", "107AD491/11.1")
        self.assertEqual((s.provider_id, s.stream_id if s.cur_key is None else s.cur_key[1]), ("p1", "a"))


class PassthroughSwitchProbeTest(unittest.TestCase):
    """With transcoding off Switch probes the other stream's format first, and stays on the stream playing when
    the player would freeze on it (another codec, resolution, frame rate or audio format)."""

    CUR = {"video": "H.264 · 1920x1080 · 59.94 fps · 4.1 Mbps", "audio": "AAC-LC · 48 kHz stereo · 96 kbps"}
    SAME = {"video": "H.264 · 1920x1080 · 59.94 fps · 3.2 Mbps", "audio": "AAC-LC · 48 kHz stereo · 128 kbps"}
    DIFF = {"video": "H.265 · 1920x1080 · 50 fps · 3.2 Mbps", "audio": "AAC-LC · 48 kHz stereo · 128 kbps"}

    def setUp(self):
        hubmod.RESTART_DELAY = 0.05

    def _cfg(self, *providers):
        providers = providers or (provider("p1", 1), provider("p2", 1))
        return config(list(providers), [channel(1, [("p1", "a"), ("p2", "b")])], transcode="off")

    def _open(self, cfg, probe, reading=True):
        eng = EngineCommand()
        h = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=eng, stream_probe=probe)
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        r = Reader(s)
        if reading:
            r.start()
            self.addCleanup(r.stop)
            self.assertTrue(wait_for(lambda: s.proc is not None and r.bytes > 0))
        s.had_video = True
        s.input_fmt = dict(self.CUR)
        return h, eng, s

    def _spy(self):
        """A probe that records its calls and answers a matching format. A spy, not a probe that raises: Hub.switch
        treats a raise as a failed probe and switches anyway, so a raising probe cannot prove one was never called."""
        calls = []

        def probe(fmt, url, route):
            calls.append((fmt, url, route))
            return dict(self.SAME)
        return probe, calls

    def test_a_matching_stream_switches(self):
        calls = []

        def probe(fmt, url, route):
            calls.append((fmt, url, route))
            return dict(self.SAME)

        h, eng, s = self._open(self._cfg(), probe)
        h.switch(1, 0, "p2", "b")
        self.assertEqual(calls, [("hls", "fake://p2/l1/b", "")])
        self.assertEqual(s.cur_key, ("p2", "b"))
        self.assertTrue(wait_for(lambda: eng.count() == 2))

    def test_a_different_stream_is_not_switched_to_and_its_line_is_free_again(self):
        h, eng, s = self._open(self._cfg(), lambda *a: dict(self.DIFF))
        with self.assertRaisesRegex(ValueError, "would freeze"):
            h.switch(1, 0, "p2", "b")
        self.assertEqual(s.cur_key, ("p1", "a"))
        self.assertFalse(s.closed)
        used = {(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()}
        self.assertEqual(used, {("p1", "l1"): 1, ("p2", "l1"): 0})
        time.sleep(0.2)
        self.assertEqual(eng.count(), 1)   # the engine was never restarted

    def test_a_stream_that_cannot_be_probed_is_switched_to_and_credentials_are_masked(self):
        from app import streamprobe

        def probe(fmt, url, route):
            raise streamprobe.ProbeError("HTTP 509 at http://host/live/theuser/thesecret/7.ts")

        h, _, s = self._open(self._cfg(), probe)
        with self.assertLogs("coax.hub", level="WARNING") as caught:
            h.switch(1, 0, "p2", "b")
        said = "\n".join(caught.output)
        self.assertIn("without a format check", said)
        self.assertIn("HTTP 509", said)
        self.assertNotIn("thesecret", said)
        self.assertEqual(s.cur_key, ("p2", "b"))

    def test_a_stream_that_describes_nothing_is_switched_to_with_a_warning(self):
        h, _, s = self._open(self._cfg(), lambda *a: {})
        with self.assertLogs("coax.hub", level="WARNING") as caught:
            h.switch(1, 0, "p2", "b")
        self.assertIn("described no video or audio", "\n".join(caught.output))
        self.assertEqual(s.cur_key, ("p2", "b"))

    def test_the_probe_uses_the_route_the_new_stream_will_leave_by(self):
        from app import egress as egressmod

        cfg = self._cfg()
        cfg["egress"] = egressmod.default_settings() | {
            "enabled": True, "default_endpoint": "warp",
            "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"}]}
        routes = []

        def probe(fmt, url, route):
            routes.append(route)
            return dict(self.SAME)

        h, _, s = self._open(cfg, probe)
        h.switch(1, 0, "p2", "b")
        self.assertEqual(routes, ["127.0.0.1:1082"])

    def test_transcoding_on_never_probes(self):
        cfg = config([provider("p1", 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])])
        probe, calls = self._spy()
        h, _, s = self._open(cfg, probe)
        h.switch(1, 0, "p2", "b")
        self.assertEqual(s.cur_key, ("p2", "b"))
        self.assertEqual(calls, [], "probed while transcoding is on")

    def test_a_provider_that_transcodes_on_input_never_probes(self):
        p2 = dict(provider("p2", 1), transcode_input=True)
        probe, calls = self._spy()
        h, _, s = self._open(self._cfg(provider("p1", 1), p2), probe)
        h.switch(1, 0, "p2", "b")
        self.assertEqual(s.cur_key, ("p2", "b"))
        self.assertEqual(calls, [], "probed while the new engine transcodes")

    def test_before_any_video_never_probes(self):
        probe, calls = self._spy()
        h, _, s = self._open(self._cfg(), probe, reading=False)
        s.had_video = False
        h.switch(1, 0, "p2", "b")
        self.assertEqual(s.cur_key, ("p2", "b"))
        self.assertEqual(calls, [], "probed before the player set its decoders up")

    def test_with_no_probed_format_now_never_probes(self):
        probe, calls = self._spy()
        h, _, s = self._open(self._cfg(), probe, reading=False)
        s.input_fmt = {}
        h.switch(1, 0, "p2", "b")
        self.assertEqual(s.cur_key, ("p2", "b"))
        self.assertEqual(calls, [], "probed with nothing to compare against")

    def test_a_passthrough_channel_is_not_switched_to_the_antenna(self):
        cfg = self._cfg()
        probe, calls = self._spy()
        h, _, s = self._open(cfg, probe, reading=False)
        cfg["providers"][1]["type"] = "hdhomerun"      # after the tune, which would take the antenna first
        slots = {k: len(v) for k, v in h._slots.items() if v}
        with self.assertRaisesRegex(ValueError, "would freeze"):
            h.switch(1, 0, "p2", "b")
        self.assertEqual((s.cur_key, calls, {k: len(v) for k, v in h._slots.items() if v}), (("p1", "a"), [], slots))
        cfg["transcode"] = "1080p60"        # turned on meanwhile: the session is still passthrough
        h._engine_stuck(s)
        self.assertTrue(wait_for(lambda: not s.auto_switching))
        self.assertEqual((s.cur_key, h._is_bad("p2", "b")), (("p1", "a"), False))
        s.had_video = False          # no player has set its decoders up yet
        h.switch(1, 0, "p2", "b")
        self.assertEqual(s.cur_key, ("p2", "b"))

    def test_switching_to_the_stream_playing_never_probes(self):
        probe, calls = self._spy()
        h, _, s = self._open(self._cfg(), probe, reading=False)
        h.switch(1, 0, "p1", "a")
        self.assertEqual(s.cur_key, ("p1", "a"))
        self.assertEqual(calls, [], "probed its own stream")

    def test_transcode_turned_on_meanwhile_leaves_the_backups_behind_the_antenna_to_the_engine(self):
        cfg = config([provider("p1", 1), provider("p2", 1), provider("p3", 1)],
                     [channel(1, [("p1", "a"), ("p2", "b"), ("p3", "c")])], transcode="off")
        h, _, s = self._open(cfg, lambda *a: dict(self.SAME))
        cfg["providers"][1]["type"] = "hdhomerun"      # after the tune, which would take the antenna first
        cfg["transcode"] = "1080p60"
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p3/l1/c"])

    def test_disabling_the_playing_stream_passes_over_the_antenna(self):
        cfg = config([provider("p1", 1, 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b"), ("p1", "c")])],
                     transcode="off")
        h, _, s = self._open(cfg, lambda *a: dict(self.SAME))
        cfg["providers"][1]["type"] = "hdhomerun"      # after the tune, which would take the antenna first
        cfg["channels"][0]["streams"][0]["disabled"] = True
        self.assertIn("switched to stream c", h.feed_disabled(1, "p1", "a"))
        cfg["channels"][0]["streams"][2]["disabled"] = True
        self.assertIn("still playing: Stream b was not switched to", h.feed_disabled(1, "p1", "c"))

    def test_disabling_the_playing_stream_stays_when_the_next_would_freeze(self):
        # Two lines: the format is read on the spare one, never on the line playing.
        cfg = config([provider("p1", 1, 1)], [channel(1, [("p1", "a"), ("p1", "b")])], transcode="off")
        h, _, s = self._open(cfg, lambda *a: dict(self.DIFF))
        cfg["channels"][0]["streams"][0]["disabled"] = True
        self.assertIn("still playing: Stream b was not switched to", h.feed_disabled(1, "p1", "a"))
        self.assertEqual(s.cur_key, ("p1", "a"))
        self.assertFalse(s.closed)

    def test_a_single_line_switch_is_never_probed(self):
        # One line, playing: a sample would be a second connection on it, which a provider answers 509 to or, worse,
        # drops the playing stream for. The switch goes ahead unchecked, as it did before the probe existed.
        def probe(*a):
            raise AssertionError("probed on the line that is playing")

        cfg = config([provider("p1", 1)], [channel(1, [("p1", "a"), ("p1", "b")])], transcode="off")
        h, _, s = self._open(cfg, probe)
        with self.assertLogs("coax.hub", level="INFO") as caught:
            h.switch(1, 0, "p1", "b")
        self.assertEqual(s.cur_key, ("p1", "b"))
        self.assertIn("without a format check", "\n".join(caught.output))
        used = {(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()}
        self.assertEqual(used, {("p1", "l1"): 1})   # the session's own line, nothing else taken

    def test_a_line_with_room_for_a_second_connection_is_probed_on_and_given_back(self):
        # One line that allows two connections: the sample is read on it, as a second tune would be.
        calls, during = [], []
        cfg = config([provider("p1", 2)], [channel(1, [("p1", "a"), ("p1", "b")])], transcode="off")

        def probe(fmt, url, route):
            calls.append(url)
            during.append({(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()})
            return dict(self.DIFF)

        h, _, s = self._open(cfg, probe)
        with self.assertRaisesRegex(ValueError, "would freeze"):
            h.switch(1, 0, "p1", "b")
        self.assertEqual(calls, ["fake://p1/l1/b"])
        self.assertEqual(during, [{("p1", "l1"): 2}])   # held while it is read
        self.assertEqual(s.cur_key, ("p1", "a"))
        used = {(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()}
        self.assertEqual(used, {("p1", "l1"): 1})

    def test_a_full_line_or_one_without_a_limit_is_never_probed_on(self):
        for limit, others in ((0, 0), (2, 1)):   # no limit set; a limit of two with another viewer on it
            with self.subTest(limit=limit):
                probe, calls = self._spy()
                cfg = config([provider("p1", limit)],
                             [channel(1, [("p1", "a"), ("p1", "b")]), channel(2, [("p1", "c")])], transcode="off")
                h, _, s = self._open(cfg, probe)
                if others:
                    o = h.open("uuid-2", "ip", "ua")
                    self.assertIsNotNone(o)
                    self.addCleanup(o.close)
                h.switch(1, 0, "p1", "b")
                self.assertEqual(s.cur_key, ("p1", "b"))
                self.assertEqual(calls, [], "probed on the line that is playing")

    def test_the_spare_line_is_read_and_given_back(self):
        # Switching within one provider keeps the line playing, so the format is read on the provider's spare line,
        # held for the length of the read so a tune cannot take it meanwhile, and given back afterwards.
        calls = []

        def probe(fmt, url, route):
            calls.append((fmt, url, route))
            self.assertEqual({(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()},
                             {("p1", "l1"): 1, ("p1", "l2"): 1}, "the spare line is held while it is read")
            return dict(self.SAME)

        cfg = config([provider("p1", 1, 1)], [channel(1, [("p1", "a"), ("p1", "b")])], transcode="off")
        h, _, s = self._open(cfg, probe)
        h.switch(1, 0, "p1", "b")
        self.assertEqual(calls, [("hls", "fake://p1/l2/b", "")])
        self.assertEqual((s.provider_id, s.line_id, s.cur_key), ("p1", "l1", ("p1", "b")))
        self.assertEqual({(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()},
                         {("p1", "l1"): 1, ("p1", "l2"): 0})


if __name__ == "__main__":
    unittest.main()


class BlockedBackupTest(unittest.TestCase):
    def test_blocked_stream_left_out_of_failover_list(self):
        cfg = config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b"), ("p1", "c")])])
        h, _ = make(cfg)

        class Health:
            def is_blocked(self, ch, key):
                return key == ("p1", "c")
        h.health = Health()
        s = h.open("uuid-1", "ip", "ua")
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p1/l1/b"])
        s.close()


class PassthroughNoFailoverTest(unittest.TestCase):
    def test_passthrough_engine_gets_only_the_playing_stream(self):
        # A backup can carry other codecs or another frame rate, which freezes a player that is not transcoded to.
        cfg = config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b")])], transcode="off")
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.assertFalse(h.passthrough_locked(1))
        s.had_video = True
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a"])
        self.assertTrue(h.passthrough_locked(1))   # the engine is told not to add its tuned stream back
        s.close()

    def test_passthrough_engine_gets_every_stream_until_video_has_reached_the_dvr(self):
        # A stream dead at the tune: no player has set its decoders up yet, so a backup cannot freeze one.
        cfg = config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b")])], transcode="off")
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p1/l1/b"])
        s.close()

    STAYING = "[hlsloop] feed unreachable for 35s; no backup stream on this channel, so staying on this feed"

    def _watch_a(self, *flags):
        cfg = config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b")])], transcode="off")
        h, _ = make(cfg, *flags)
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: s.had_video))
        self.addCleanup(r.finished.wait, 10)
        self.addCleanup(r.stop)
        return h, s

    def _next_tune(self, h):
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        return s.cur_key

    def test_a_stream_that_died_while_playing_is_not_the_next_tune(self):
        # The engine may not leave it (passthrough), so nothing else marks it and the viewer who tunes again got it back.
        h, s = self._watch_a("--freeze-after", "0.5")
        s._watch(self.STAYING)
        time.sleep(2.5)            # the DVR gets keepalive only
        with mock.patch.object(hubmod, "LOST_VIDEO", 1):
            s.close()
        self.assertEqual(self._next_tune(h), ("p1", "b"))

    def test_a_player_that_stops_reading_does_not_fail_the_stream(self):
        # The stream stalled once and came back. Then the DVR takes no data for a while and leaves: not its fault.
        cfg = config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b")])], transcode="off")
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        data = s.iter_bytes()
        while not s.had_video:
            next(data)
        s._watch(self.STAYING)
        next(data)
        time.sleep(1.5)            # blocked in the write, the iterator waits at its yield
        with mock.patch.object(hubmod, "LOST_VIDEO", 1):
            s.close()
        data.close()
        self.assertEqual(self._next_tune(h), ("p1", "a"))

    def test_a_stream_that_came_back_is_still_the_next_tune(self):
        h, s = self._watch_a()
        s._watch(self.STAYING)     # a stall it recovered from: video reached the DVR just now
        s.close()
        self.assertEqual(self._next_tune(h), ("p1", "a"))

    def test_a_quiet_close_without_a_stuck_engine_marks_nothing(self):
        h, s = self._watch_a()
        with mock.patch.object(hubmod, "LOST_VIDEO", 0):
            s.close()
        self.assertEqual(self._next_tune(h), ("p1", "a"))

    def test_transcoding_engine_gets_every_stream(self):
        cfg = config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p1/l1/b"])
        s.close()


class TunerTranscodeTest(unittest.TestCase):
    """Antenna video (MPEG-2) through coax is always transcoded, and a transcoded session stays transcoded."""

    def setUp(self):
        hubmod.RESTART_DELAY = 0.05

    def cfg(self, *providers, streams):
        return config(list(providers), [channel(1, streams)], transcode="off")

    def tuner(self, pid="p5", kind="hdhomerun"):
        return dict(provider(pid, 0, fmt="ts"), type=kind)

    def run_session(self, cfg):
        """A session being read, and the COAX_TRANSCODE of each engine it spawned."""
        env = []
        popen = hubmod.subprocess.Popen

        def spy(cmd, **kw):
            env.append(kw["env"].get("COAX_TRANSCODE"))
            return popen(cmd, **kw)
        patch = mock.patch.object(hubmod.subprocess, "Popen", spy)
        patch.start()
        self.addCleanup(patch.stop)
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.addCleanup(r.finished.wait, 10)
        self.addCleanup(r.stop)
        self.assertTrue(wait_for(lambda: s.had_video))
        return h, s, env

    def test_a_tuner_is_transcoded_with_transcoding_off(self):
        for kind in ("hdhomerun", "dvrhdhr"):
            self.assertEqual(hubmod._tc_preset({"transcode": "off"}, {"type": kind, "transcode_input": False}), "1080p60")
        self.assertIsNone(hubmod._tc_preset({"transcode": "off"}, {"type": "fastchannels"}))
        self.assertEqual(hubmod._tc_preset({"transcode": "720p60"}, {"type": "hdhomerun"}), "720p60")

    def test_the_preset_survives_a_switch_and_the_plan_holds_the_backups(self):
        h, s, env = self.run_session(self.cfg(self.tuner(), provider("p1", 0), streams=[("p5", "11.1"), ("p1", "a")]))
        self.assertIsNone(s.encoder)     # the engine has not named it yet
        self.assertFalse(h.passthrough_locked(1))
        self.assertEqual(len(h._failover_plan(1)[2]), 2)
        h.switch(1, 0, "p1", "a")
        self.assertTrue(wait_for(lambda: len(env) == 2))
        self.assertEqual(env, ["1080p60", "1080p60"])
        self.assertFalse(h.passthrough_locked(1))

    def test_before_any_video_a_move_off_the_tuner_is_passthrough_again(self):
        env = []
        h, _ = make(self.cfg(self.tuner(), provider("p1", 0), streams=[("p5", "11.1"), ("p1", "a")]))
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        s.encoder, s.provider_id = "the CPU", "p1"      # the tuner's engine named its encoder, then lost the tuner
        with mock.patch.object(hubmod.subprocess, "Popen", lambda cmd, **kw: env.append(kw["env"].get("COAX_TRANSCODE"))):
            s._spawn()
        self.assertEqual((env, s.tc_preset, s.encoder), ([None], None, None))

    def test_a_passthrough_engine_never_plays_a_tuner_backup_itself(self):
        cfg = self.cfg(provider("p1", 0, fmt="ts"), self.tuner(), streams=[("p1", "a"), ("p5", "11.1")])
        h, _ = make(cfg)
        h._rank = lambda *a: (0,)
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        h._mark_bad_locked(("p5", "11.1"))   # keep the tuner from being the tune
        s.close()
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        self.assertEqual((s.provider_id, s.tc_preset), ("p1", None))
        self.assertEqual([(sid, reach) for _p, _l, sid, _r, reach, *_ in h._failover_plan(1)[2]],
                         [("a", True), ("11.1", False)])

    def refused(self, kind, streams, lines):
        """Feed a session on a busy first stream the engine's lines; what Smart Standby was told."""
        cfg = self.cfg(self.tuner(kind=kind), provider("p1", 0, fmt="ts"), provider("p2", 0), streams=streams)
        h, eng = make(cfg, "--nulls-only")     # no video, or a passthrough session would rightly keep its stream
        h.health = health = mock.Mock()
        health.is_blocked.return_value = False
        health.rank.return_value = (0, 0.0)
        switched = threading.Event()
        health.switched.side_effect = lambda *a: switched.set()
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.addCleanup(r.finished.wait, 10)
        self.addCleanup(r.stop)
        self.assertTrue(wait_for(lambda: eng.count() == 1 and s.proc is not None, 60))
        refs = {sid: sorted(hubmod.url_refs("fake://%s/l1/%s" % (pid, sid)))[0] for pid, sid in streams}
        h.backup_urls(1)
        for line in lines:
            s._watch(line % refs)
        self.assertTrue(switched.wait(60))     # the event itself; the limit only ends a hung run
        self.assertTrue(h._is_bad("p5", "11.1") or kind == "xtream")
        return [c.args[1:3] for c in health.problem.call_args_list]

    def test_a_busy_tuner_is_left_for_the_next_stream_without_a_dead_record(self):
        reachable = ["[tsloop] stream 1 of 2 failed (refused with HTTP 503 before any video); not using it again for 60s [ref %(11.1)s]",
                     "[tsloop] no new video for 8s (503); switching to stream 2 of 2 [ref %(a)s]"]
        other_engine = ["[tsloop] the source refused with HTTP 503 before any video",
                        "[tsloop] no new video for 8s (503); no backup stream on this channel, so staying on this feed"]
        for kind in ("hdhomerun", "dvrhdhr"):
            self.assertEqual(self.refused(kind, [("p5", "11.1"), ("p1", "a")], reachable), [])
            self.assertEqual(self.refused(kind, [("p5", "11.1"), ("p2", "b")], other_engine), [])

    def test_the_engine_says_what_the_hub_listens_for(self):
        with open(os.path.join(os.path.dirname(hubmod.__file__), "engine", "tsloop.py"), encoding="utf-8") as f:
            self.assertIn(hubmod.REFUSED, f.read())

    def test_a_provider_that_refuses_is_still_charged(self):
        lines = ["[tsloop] the source refused with HTTP 503 before any video",
                 "[tsloop] no new video for 8s (503); no backup stream on this channel, so staying on this feed"]
        self.assertEqual(self.refused("xtream", [("p5", "11.1"), ("p2", "b")], lines), [(("p5", "11.1"), "dead")])


class CrossEngineFailoverTest(unittest.TestCase):
    """An engine fails over only to streams it can play itself; the hub switches engines for the others."""

    def setUp(self):
        hubmod.RESTART_DELAY = 0.05

    NO_BACKUP = "[tsloop] no new video for 20s (timeout); no backup stream on this channel, so staying on this feed"

    def test_an_engine_gets_its_own_format_only_up_to_the_first_other_one(self):
        cfg = config([provider("p1", 1, fmt="ts"), provider("p2", 1), provider("p3", 1, fmt="ts")],
                     [channel(1, [("p1", "a"), ("p2", "b"), ("p3", "c")]), channel(2, [("p2", "d"), ("p1", "e")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.assertEqual(s.fmt, "ts")
        # The HLS stream b ranks before c: the engine stops at it, and the hub switches to it when a dies.
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a"])
        h._mark_bad_locked(("p2", "b"))
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p3/l1/c"], "a failed HLS stream does not stop it")
        t = h.open("uuid-2", "ip", "ua")
        self.assertEqual(t.fmt, "hls")
        self.assertEqual(h.backup_urls(2), ["fake://p2/l1/d"], "hlsloop never gets (and probes) a tuner stream")
        t.close()
        s.close()

    def test_an_mpeg_ts_backup_on_another_route_is_not_reached_by_the_tuned_route(self):
        from app import egress as egressmod
        cfg = config([provider("p1", 1, fmt="ts"), provider("p2", 1, fmt="ts")], [channel(1, [("p1", "a"), ("p2", "b")])])
        cfg["egress"] = egressmod.default_settings() | {
            "enabled": True, "default_endpoint": "direct", "assignments": {"p2": "warp"},
            "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"}]}
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.assertIsNone(s.egress_socks)
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a"], "p2 must leave by its VPN, which tsloop cannot do")
        s.close()

    def test_no_backup_it_can_play_switches_to_the_other_engine(self):
        cfg = config([provider("p1", 1, fmt="ts"), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])])
        h, eng = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: eng.count() == 1 and s.proc is not None))
        s._watch(self.NO_BACKUP)
        self.assertTrue(wait_for(lambda: eng.count() == 2))
        self.assertEqual(eng.calls[-1][:2], ("hls", "fake://p2/l1/b"))
        self.assertEqual((s.cur_key, s.fmt, s.provider_id), (("p2", "b"), "hls", "p2"))
        self.assertTrue(wait_for(lambda: h._is_bad("p1", "a")), "the stream it left is tried last for a while")
        self.assertTrue(wait_for(lambda: {(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()} ==
                                 {("p1", "l1"): 0, ("p2", "l1"): 1}), "the old line is released once its engine is dead")
        r.stop()
        self.assertTrue(r.finished.wait(10))

    def test_a_busy_backup_of_the_same_format_keeps_its_place(self):
        # The engine stays on its feed when its backup only answered busy (or was not probed yet); it asks again in
        # a few seconds. The hub must not jump past that backup to a lower-ranked stream of the other format, and
        # switches once the engine finds the backup really not answering.
        cfg = config([provider("p1", 1, fmt="ts"), provider("p2", 1)],
                     [channel(1, [("p1", "a"), ("p1", "b"), ("p2", "c")])])
        h, eng = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: eng.count() == 1 and s.proc is not None))
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p1/l1/b"])
        ref_b = sorted(hubmod.url_refs("fake://p1/l1/b"))[0]
        s._watch("[tsloop] backup stream 2 of 2 got a busy answer (HTTP 509); not held against it [ref %s]" % ref_b)
        s._watch("[tsloop] no new video for 20s (timeout); no backup stream is answering right now, so staying on this feed")
        time.sleep(0.5)
        self.assertEqual((eng.count(), s.cur_key), (1, ("p1", "a")))
        s._watch("[tsloop] backup stream 2 of 2 is not answering; not trying it again for 60s [ref %s]" % ref_b)
        self.assertTrue(wait_for(lambda: eng.count() == 2))
        self.assertEqual(eng.calls[-1][:2], ("hls", "fake://p2/l1/c"))
        self.assertEqual(s.cur_key, ("p2", "c"))
        r.stop()
        self.assertTrue(r.finished.wait(10))

    def _charged(self, *lines):
        """Feed the engine lines, wait for the engine switch, return what Smart Standby was told."""
        cfg = config([provider("p1", 1, fmt="ts"), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])])
        h, eng = make(cfg)
        calls = []

        class Health:
            def problem(self, ch, key, kind, *a):
                calls.append(("problem", key, kind))

            def switched(self, ch, old, new, *a):
                calls.append(("switched", old, new))

            def is_blocked(self, *a):
                return False

            def rank(self, *a):
                return (0, 0.0)
        h.health = Health()
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: eng.count() == 1 and s.proc is not None))
        for line in lines:
            s._watch(line)
        self.assertTrue(wait_for(lambda: any(c[0] == "switched" for c in calls)))
        r.stop()
        self.assertTrue(r.finished.wait(10))
        return calls

    def test_an_engine_switch_for_a_failed_stream_is_charged_like_a_takeover(self):
        self.assertEqual(self._charged(self.NO_BACKUP),
                         [("problem", ("p1", "a"), "dead"), ("switched", ("p1", "a"), ("p2", "b"))])

    def test_an_engine_switch_during_proxy_errors_or_short_connections_is_not_charged(self):
        for marker in ("[tsloop] this feed's failure is not held against it (provider proxy errors)",
                       "[tsloop] this feed's failure is not held against it (short connections)"):
            self.assertEqual(self._charged(marker, self.NO_BACKUP), [("switched", ("p1", "a"), ("p2", "b"))])

    def test_passthrough_never_switches_engines_after_video(self):
        cfg = config([provider("p1", 1, fmt="ts"), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])],
                     transcode="off")
        h, eng = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: eng.count() == 1 and s.proc is not None))
        s.had_video = True
        s._watch(self.NO_BACKUP)
        time.sleep(0.5)
        self.assertEqual((eng.count(), s.cur_key), (1, ("p1", "a")))
        r.stop()
        self.assertTrue(r.finished.wait(10))

    def test_passthrough_switches_engines_for_a_stream_dead_at_the_tune(self):
        cfg = config([provider("p1", 1, fmt="ts"), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])],
                     transcode="off")
        h, eng = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        s._watch(self.NO_BACKUP)   # before any video reached the DVR
        self.assertTrue(wait_for(lambda: s.cur_key == ("p2", "b")))
        s.close()

    def test_a_backup_with_no_address_does_not_hide_the_next_one(self):
        # FastChannels can answer with no play address: that HLS stream must not keep the TS backup after it hidden.
        cfg = config([provider("p1", 1, fmt="ts"), provider("p2", 1), provider("p3", 1, fmt="ts")],
                     [channel(1, [("p1", "a"), ("p2", "b"), ("p3", "c")])])
        eng = EngineCommand()
        h = hubmod.Hub(lambda: cfg, engine_command=eng,
                       stream_url=lambda p, l, sid: "" if sid == "b" else fake_stream_url(p, l, sid))
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: eng.count() == 1 and s.proc is not None))
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a"])
        s._watch(self.NO_BACKUP)
        self.assertTrue(wait_for(lambda: h._is_bad("p2", "b")))
        self.assertEqual(sorted(h.backup_urls(1)), ["fake://p1/l1/a", "fake://p3/l1/c"])
        self.assertEqual((eng.count(), s.cur_key), (1, ("p1", "a")), "the engine reaches c by itself")
        r.stop()
        self.assertTrue(r.finished.wait(10))

    def test_the_engine_switch_never_moves_a_new_connection_on_the_same_instance(self):
        cfg = config([provider("p1", 1, fmt="ts"), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        plan, new = h._failover_plan, []

        def replaced(channel_id, session):
            got = plan(channel_id, session)
            s.close()                                   # the DVR left and tuned again meanwhile
            new.append(h.open("uuid-1", "ip", "ua"))
            return got
        h._failover_plan = replaced
        h._engine_stuck(s)
        self.assertTrue(wait_for(lambda: new and not s.auto_switching))
        t = new[0]
        self.assertEqual((t.instance, t.cur_key, t.provider_id), (s.instance, ("p1", "a"), "p1"))
        t.close()


class SignalSwitchTest(unittest.TestCase):
    """Signal errors on an antenna move the viewer to a backup, also one its engine could play itself."""

    LINE = "The antenna signal had errors; switched to stream a"

    def setUp(self):
        hubmod.RESTART_DELAY = 0.05

    def make(self, *backups, lines=1):
        tuner = dict(provider("p5", 0, fmt="ts"), type="hdhomerun")
        cfg = config([tuner, provider("p1", *([1] * lines), fmt="ts")],
                     [channel(1, [("p5", "11.1")] + [("p1", b) for b in (backups or "a")])])
        h, eng = make(cfg)
        h.health = health = mock.Mock()
        health.is_blocked.return_value = False
        health.rank.return_value = (0, 0.0)
        h.signals = mock.Mock(of=lambda *a: None)
        h._delivers = lambda fmt, url, route: True
        return h, eng, health

    def apart(self, probe=None):
        """The antenna and two backups on providers of one line each; `probe` answers for a backup's URL."""
        tuner = dict(provider("p5", 0, fmt="ts"), type="hdhomerun")
        cfg = config([tuner, provider("p1", 1, fmt="ts"), provider("p2", 1, fmt="ts")],
                     [channel(1, [("p5", "11.1"), ("p1", "a"), ("p2", "b")]), channel(2, [("p1", "c")])])
        h, eng, health = self.make()
        h._get_config = lambda: cfg
        if probe:
            h._delivers = lambda fmt, url, route: probe(url)
        return h, eng, health

    @staticmethod
    def dead(url):
        raise OSError("HTTP 500")

    def used(self, h):
        return sorted((l["provider_id"], l["used"]) for l in h.line_status() if l["used"])

    def over(self, s):
        self.assertTrue(wait_for(lambda: not s.auto_switching))

    def test_a_dead_backup_is_skipped_for_the_next(self):
        probed = []

        def probe(url):
            probed.append((url, self.used(h), eng.count()))
            return url.endswith("/b")
        h, eng, health = self.apart(probe)
        s = self.play(h)
        self.judged(h, s)
        self.assertTrue(wait_for(lambda: health.switched.called))
        self.over(s)
        # Each was read on a line held for it while the antenna kept playing.
        self.assertEqual(probed, [("fake://p1/l1/a", [("p1", 1), ("p5", 1)], 1),
                                  ("fake://p2/l1/b", [("p2", 1), ("p5", 1)], 1)])
        self.assertEqual((s.cur_key, self.used(h)), (("p2", "b"), [("p2", 1)]))
        self.assertTrue(h._is_bad("p1", "a"))
        self.assertEqual([c.args[1] for c in health.problem.call_args_list], [("p5", "11.1")])
        s.close()
        self.assertEqual(self.used(h), [])

    def test_with_every_backup_dead_the_viewer_stays_on_the_antenna(self):
        h, eng, health = self.apart(self.dead)
        s = self.play(h)
        self.assertTrue(self.judged(h, s))
        self.over(s)
        self.untouched(h, eng, health, s)
        self.assertEqual(self.used(h), [("p5", 1)])
        self.assertTrue(h._is_bad("p1", "a") and h._is_bad("p2", "b"))
        h._bad.clear()
        self.assertFalse(self.judged(h, s))                      # not again for 60 s
        s.signal_wait -= 61
        self.assertTrue(self.judged(h, s))
        self.over(s)

    def test_a_line_in_use_is_never_read(self):
        probed = []
        h, eng, health = self.apart(lambda url: probed.append(url) or True)
        other = h.open("uuid-2", "ip", "ua")                      # holds p1's only line
        self.addCleanup(other.close)
        h._mark_bad_locked(("p2", "b"))
        s = self.play(h)
        self.judged(h, s)
        self.over(s)
        self.assertEqual((probed, s.cur_key), ([], ("p5", "11.1")))
        self.assertFalse(h._is_bad("p1", "a"))

    def test_leaving_or_switching_by_hand_during_the_check_cancels_it(self):
        for what in ("leave", "switch", "keep"):
            entered, release = threading.Event(), threading.Event()

            def probe(url):
                entered.set()
                release.wait(5)
                raise OSError("cut off")
            h, eng, health = self.apart(probe)
            s = self.play(h)
            self.judged(h, s)
            self.assertTrue(entered.wait(5))
            if what == "leave":
                s.close()
            else:
                h.switch(1, 0, *(("p2", "b") if what == "switch" else ("p5", "11.1")))
            release.set()
            self.over(s)
            self.assertEqual(s.cur_key, ("p2", "b") if what == "switch" else ("p5", "11.1"), what)
            self.assertEqual(self.used(h), {"leave": [], "switch": [("p2", 1)], "keep": [("p5", 1)]}[what], what)
            self.assertFalse(h._is_bad("p1", "a"), what)
            health.problem.assert_not_called()
            health.switched.assert_not_called()
            s.close()

    def test_two_sessions_with_a_dead_backup_stay(self):
        h, eng, health = self.make(lines=2)
        h._delivers = lambda *a: self.dead(None)
        one, two = self.play(h), self.play(h)
        h.signal_trouble("p5", "11.1")
        self.over(one)
        self.over(two)
        self.assertEqual((one.cur_key, two.cur_key, eng.count()), (("p5", "11.1"), ("p5", "11.1"), 2))
        self.assertEqual(self.used(h), [("p5", 2)])
        health.problem.assert_not_called()

    def check(self, h, cfg, session, pid, sid):
        """What _check_backup says of this stream: it sends video, or None if no line may be read."""
        sends, held = h._check_backup(session, cfg, h._providers(cfg)[pid], sid)
        if held:
            h._unhold(session, held)
        return sends

    def lineup(self, backup, *channels):
        """The antenna on a tuner of two, `backup` providers, channel 1 as its antenna alone, plus `channels`."""
        tuner = dict(provider("p5", 0, fmt="ts"), type="hdhomerun", tuners=2)
        cfg = config([tuner] + backup, [channel(1, [("p5", "11.1")])] + list(channels))
        h, eng, health = self.make()
        h._get_config = lambda: cfg
        return h, cfg

    def viewer(self, h, uuid):
        other = h.open(uuid, "ip", "ua")
        self.addCleanup(other.close)
        return other

    def test_a_plain_fastchannels_line_others_are_on_is_checked(self):
        fc = dict(provider("p9", 0, fmt="ts"), type="fastchannels")
        h, cfg = self.lineup([fc], channel(2, [("p9", "a")]))
        self.viewer(h, "uuid-2")
        s = self.viewer(h, "uuid-1")
        self.assertIs(self.check(h, cfg, s, "p9", "b"), True)
        self.assertEqual(self.used(h), [("p5", 1), ("p9", 1)])

    def test_a_second_antenna_channel_is_checked_while_a_tuner_is_free(self):
        h, cfg = self.lineup([], channel(2, [("p5", "2.1")]))
        s = self.viewer(h, "uuid-1")
        self.assertIs(self.check(h, cfg, s, "p5", "12.1"), True)
        self.viewer(h, "uuid-2")                                  # both tuners in use
        self.assertIsNone(self.check(h, cfg, s, "p5", "12.1"))
        self.assertEqual(self.used(h), [("p5", 2)])

    def test_tuners_through_channels_dvr_have_the_cap_too(self):
        h, cfg = self.lineup([])
        for kind in ("hdhomerun", "dvrhdhr"):
            self.assertEqual(h._provider_cap({"id": "p5", "type": kind, "tuners": 4}), 4)
        self.assertEqual(h._provider_cap({"id": "p5", "type": "xtream", "tuners": 4}), 0)

    def test_a_signal_switch_to_another_antenna_channel_holds_one_tuner(self):
        h, cfg = self.lineup([])
        cfg["channels"][0] = channel(1, [("p5", "11.1"), ("p5", "12.1")])
        s = self.play(h)
        self.assertTrue(self.judged(h, s))
        self.assertTrue(wait_for(lambda: s.cur_key == ("p5", "12.1")))
        self.over(s)
        self.assertEqual(self.used(h), [("p5", 1)])

    def test_an_iptv_line_with_no_limit_in_use_is_not_checked(self):
        h, cfg = self.lineup([provider("p1", 0, fmt="ts")], channel(2, [("p1", "c")]))
        self.viewer(h, "uuid-2")
        s = self.viewer(h, "uuid-1")
        self.assertIsNone(self.check(h, cfg, s, "p1", "a"))

    def test_a_drm_bridge_line_in_use_is_not_checked(self):
        from app.providers import fastchannels
        fc = dict(provider("p9", 0, fmt="ts"), type="fastchannels")
        fc["lines"].append({"id": "bridge", "server": "http://bridge.local:8765", "max_streams": 0})
        fastchannels._bridged["p9"] = fastchannels.BridgeRoutes(
            {x: "http://bridge.local:8765/fc/s/%s/playlist.m3u8" % x for x in "xy"}, {})
        self.addCleanup(fastchannels._bridged.pop, "p9", None)
        h, cfg = self.lineup([fc], channel(2, [("p9", "x")]))
        self.assertEqual(self.viewer(h, "uuid-2").line_id, "bridge")
        s = self.viewer(h, "uuid-1")
        self.assertIsNone(self.check(h, cfg, s, "p9", "y"))

    def test_the_status_card_names_the_provider_playing(self):
        fc = dict(provider("p9", 0, fmt="ts"), type="fastchannels", name="FastChannels")
        h, cfg = self.lineup([fc, provider("p1", 1, fmt="ts")])
        cfg["channels"][0] = channel(1, [("p5", "11.1"), ("p9", "a"), ("p1", "b")])
        s = self.play(h)

        def card():
            row = next(r for r in h.status() if r["channel_id"] == 1)
            return row["provider"], row["provider_type"], row["line"]
        h.switch(1, 0, "p9", "a")
        self.assertEqual(card(), ("FastChannels", "fastchannels", "Line 1"))
        h.switch(1, 0, "p1", "b")
        self.assertEqual(card(), ("Provider p1", "xtream", "Line 1"))
        h.switch(1, 0, "p9", "a")
        # the engine fails over by itself: the session stays p9's, the card names what plays
        cfg["providers"][2]["lines"][0]["name"] = "Second login"
        h._remember("fake://p1/l1/b", "p1", "l1", "b")
        h._follow(s, sorted(hubmod.url_refs("fake://p1/l1/b"))[0])
        self.assertEqual(card(), ("Provider p1", "xtream", "Second login"))

    def test_a_stream_chosen_by_hand_is_not_left_for_its_signal(self):
        h, eng, health = self.make()
        s = self.play(h)
        h.switch(1, 0, "p5", "11.1")
        self.assertTrue(wait_for(lambda: eng.count() == 2 and s.video_proc is s.proc))
        self.assertFalse(self.judged(h, s))
        other = self.play(h)                                       # tuned again: judged as usual
        self.assertTrue(self.judged(h, other))
        self.over(other)
        other.close()
        s._watch("[tsloop] no new video; switching to stream 2 of 2")   # this one played another stream since
        s.locking = False
        self.assertTrue(self.judged(h, s))
        self.over(s)

    def test_a_dead_engine_during_the_check_is_still_acted_on(self):
        entered, release = threading.Event(), threading.Event()

        def probe(url):
            entered.set()
            release.wait(5)
            raise OSError("down")
        h, eng, health = self.apart(probe)
        s = self.play(h)
        self.judged(h, s)
        self.assertTrue(entered.wait(5))
        seen = []
        stuck = h._engine_stuck

        def spy(session, charge=False, bad_key=None):
            seen.append((charge, bad_key))
            return stuck(session, charge, bad_key)
        h._engine_stuck = spy
        h._engine_stuck(s, True)
        release.set()
        self.assertTrue(wait_for(lambda: len(seen) == 2))
        self.assertEqual(seen, [(True, None), (True, None)])
        self.over(s)

    def test_a_failed_over_stream_is_judged_after_30_s_of_video(self):
        h, eng, health = self.make()
        s = self.play(h)
        s._watch("[tsloop] no new video; switching to stream 2 of 2")
        time.sleep(1.5)
        self.assertTrue(s.locking)
        h.signals.reset_mock()
        s.locking -= 31
        self.assertTrue(wait_for(lambda: s.locking is False))
        h.signals.restart_of.assert_called_once_with("p5", "11.1")

    def test_a_stuck_call_is_not_replayed_onto_a_stream_chosen_meanwhile(self):
        entered, release = threading.Event(), threading.Event()

        def probe(url):
            entered.set()
            release.wait(5)
            raise OSError("down")
        h, eng, health = self.apart(probe)
        s = self.play(h)
        self.judged(h, s)
        self.assertTrue(entered.wait(5))
        h._engine_stuck(s, True)
        h.switch(1, 0, "p2", "b")
        release.set()
        self.over(s)
        time.sleep(0.3)                 # a replay would run on its own thread
        self.assertEqual(s.cur_key, ("p2", "b"))
        health.problem.assert_not_called()
        health.switched.assert_not_called()
        self.assertFalse(h._is_bad("p2", "b"))

    def test_a_stuck_call_ends_the_check_before_the_next_backup(self):
        probed = []

        def probe(url):
            probed.append(url)
            h._engine_stuck(s, True)
            raise OSError("down")
        h, eng, health = self.apart(probe)
        s = self.play(h)
        self.judged(h, s)
        self.assertTrue(wait_for(lambda: s.signal_wait > 0))
        self.over(s)
        self.assertEqual(probed, ["fake://p1/l1/a"])

    def test_the_line_read_is_the_line_taken_and_no_slot_is_left(self):
        tuner = dict(provider("p5", 1, 1, fmt="ts"), type="hdhomerun")
        cfg = config([tuner, provider("p1", 1, fmt="ts")],
                     [channel(1, [("p1", "a"), ("p5", "11.1"), ("p5", "22.1")])])
        h, eng, health = self.make()
        h._get_config = lambda: cfg
        probed = []
        h._delivers = lambda fmt, url, route: probed.append(url) or True
        h._mark_bad_locked(("p5", "11.1"))
        h._mark_bad_locked(("p5", "22.1"))
        s = self.play(h)                                          # tunes p1
        h._bad.clear()
        h.backup_urls(1)
        ref = sorted(hubmod.url_refs("fake://p5/l1/11.1"))[0]
        s._watch("[tsloop] no new video; switching to stream 2 of 3 [ref %s]" % ref)
        self.assertEqual(s.extra_slots, [("p5", "l1")])
        s.locking = False
        h._mark_bad_locked(("p1", "a"))
        self.assertTrue(h.signal_bad(s, ("p5", "11.1")))
        self.over(s)
        self.assertEqual((probed, s.cur_key, s.line_id), (["fake://p5/l2/22.1"], ("p5", "22.1"), "l2"))
        self.assertEqual(self.used(h), [("p5", 1)])
        s.close()
        self.assertEqual(self.used(h), [])

    def held(self, h):
        return sorted((key, len(v)) for key, v in h._slots.items() if v)

    def test_a_checked_line_that_went_away_is_not_swapped_for_another(self):
        tuner = dict(provider("p5", 0, fmt="ts"), type="hdhomerun")
        cfg = config([tuner, provider("p1", 1, 1, fmt="ts")], [channel(1, [("p5", "11.1"), ("p1", "a")])])
        h, eng, health = self.make()
        h._get_config = lambda: cfg

        def probe(fmt, url, route):
            cfg["providers"][1]["lines"][0]["enabled"] = False      # the line being read
            return True
        h._delivers = probe
        s = self.play(h)
        self.judged(h, s)
        self.over(s)
        self.untouched(h, eng, health, s)
        self.assertEqual(self.held(h), [(("p5", "l1"), 1)])
        self.assertFalse(h._is_bad("p1", "a"))
        s.close()
        self.assertEqual(self.held(h), [])

    def test_a_switch_on_the_sessions_own_provider_takes_the_line_that_was_read(self):
        # Tuned on IPTV, moved to the antenna by its engine, so it still holds IPTV's first line.
        tuner = dict(provider("p5", 0, fmt="ts"), type="hdhomerun")
        cfg = config([tuner, provider("p1", 1, 1, fmt="ts")], [channel(1, [("p1", "a"), ("p5", "11.1"), ("p1", "b")])])
        h, eng, health = self.make()
        h._get_config = lambda: cfg
        h._rank = lambda *a: (0,)
        read = []
        h._delivers = lambda fmt, url, route: read.append(url) or url.endswith("/b")
        h._mark_bad_locked(("p5", "11.1"))
        s = self.play(h)
        self.assertEqual((s.provider_id, s.line_id), ("p1", "l1"))
        s.home_socks = "127.0.0.1:1111"      # the route it was tuned on, and the one the backup is read on
        h._bad.clear()
        with h._lock:
            h._mark_bad_locked(("p1", "a"))
            h._hold_locked(s, ("p5", "l1"))
            s.extra_slots = [("p5", "l1")]
            s.cur_key, s.locking, s.fresh = ("p5", "11.1"), False, False
        self.judged(h, s)
        self.over(s)
        self.assertEqual((read, s.cur_key, s.line_id), (["fake://p1/l2/b"], ("p1", "b"), "l2"))
        self.assertEqual(s.egress_socks, "127.0.0.1:1111")
        self.assertEqual(self.held(h), [(("p1", "l2"), 1)])
        s.close()
        self.assertEqual(self.held(h), [])

    def test_the_own_line_coming_back_does_not_replace_the_one_that_was_read(self):
        tuner = dict(provider("p5", 1, 1, fmt="ts"), type="hdhomerun")
        cfg = config([tuner], [channel(1, [("p5", "11.1"), ("p5", "22.1")])])
        h, eng, health = self.make()
        h._get_config = lambda: cfg
        own = cfg["providers"][0]["lines"][0]

        switch = h.switch

        def back_on(*args, **kwargs):
            own["enabled"] = True       # after run() chose the line
            return switch(*args, **kwargs)
        h.switch = back_on
        s = self.play(h)
        plan = h._failover_plan

        def then_off(*args):
            got = plan(*args)
            own["enabled"] = False      # after the plan, which leaves out a provider whose own line is off
            return got
        h._failover_plan = then_off
        self.judged(h, s)
        self.over(s)
        self.assertEqual((s.cur_key, s.line_id), (("p5", "22.1"), "l2"))
        self.assertEqual(self.held(h), [(("p5", "l2"), 1)])
        s.close()
        self.assertEqual(self.held(h), [])

    def play(self, h):
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.addCleanup(r.finished.wait, 10)
        self.addCleanup(r.stop)
        self.assertTrue(wait_for(lambda: s.proc is not None and s.video_proc is s.proc))
        h.signals.reset_mock()      # the first video starts the readings over too
        return s

    def judged(self, h, s):
        return h.signal_bad(s, ("p5", "11.1"))

    def untouched(self, h, eng, health, s, spawns=1):
        self.assertTrue(wait_for(lambda: not getattr(s, "auto_switching", False)))
        self.assertEqual((eng.count(), s.cur_key), (spawns, ("p5", "11.1")))
        health.problem.assert_not_called()
        health.switched.assert_not_called()
        h.signals.restart_of.assert_not_called()
        self.assertFalse(h._is_bad("p5", "11.1"))

    def test_it_switches_although_the_engine_could_play_the_backup(self):
        h, eng, health = self.make()
        s = self.play(h)
        self.assertTrue(h._failover_plan(1)[2][1][4])   # within the engine's reach
        self.assertTrue(self.judged(h, s))
        self.assertTrue(wait_for(lambda: health.switched.called))
        self.assertEqual(s.cur_key, ("p1", "a"))
        self.assertEqual([c.args[:3] for c in health.problem.call_args_list], [(1, ("p5", "11.1"), "dead")])
        self.assertEqual(health.switched.call_args.args, (1, ("p5", "11.1"), ("p1", "a")))
        self.assertTrue(h._is_bad("p5", "11.1"))
        self.assertEqual(h.signals.restart_of.call_args_list[0].args, ("p5", "11.1"))
        self.assertTrue(wait_for(lambda: any(e["text"] == self.LINE for e in s.events)))
        for pattern, *_ in hubmod.PROBLEMS + hubmod.EVENT_RULES:
            self.assertIsNone(pattern.search(self.LINE))
        # The stream just left is not chosen again within its bad time.
        self.assertTrue(wait_for(lambda: s.video_proc is s.proc and eng.count() == 2))
        self.assertTrue(h.signal_bad(s, ("p1", "a")))
        self.assertTrue(wait_for(lambda: not s.auto_switching))
        self.assertEqual((eng.count(), s.cur_key), (2, ("p1", "a")))

    def test_no_usable_backup_changes_nothing(self):
        for why in ("bad", "blocked"):
            h, eng, health = self.make()
            s = self.play(h)
            if why == "bad":
                h._mark_bad_locked(("p1", "a"))
            else:
                health.is_blocked.return_value = True   # all of them: the plan keeps them then
            self.judged(h, s)
            self.untouched(h, eng, health, s)

    def test_a_hand_switch_that_landed_first_wins(self):
        h, eng, health = self.make("a", "b", lines=2)
        s = self.play(h)
        plan = h._failover_plan

        def switched_meanwhile(*a):
            got = plan(*a)
            h.switch(1, 0, "p1", "b")
            return got
        h._failover_plan = switched_meanwhile
        self.judged(h, s)
        self.assertTrue(wait_for(lambda: not s.auto_switching and eng.count() == 2))
        self.assertEqual(s.cur_key, ("p1", "b"))
        health.problem.assert_not_called()
        health.switched.assert_not_called()
        self.assertFalse(self.judged(h, s))     # judged on a stream it no longer plays

    def test_an_app_playing_the_antenna_as_sent_is_not_judged(self):
        h, eng, health = self.make()
        s = self.play(h)
        s.as_sent, s.tc_preset = True, None     # no failover there: a backup would only be probed and marked bad
        self.assertFalse(self.judged(h, s))
        self.untouched(h, eng, health, s)

    def test_a_tuner_without_video_yet_is_not_judged(self):
        h, eng, health = self.make()
        s = self.play(h)
        self.assertTrue(s.had_video)
        video, s.video_proc = s.video_proc, None            # a restarted or switched engine, nothing from it yet
        self.assertFalse(self.judged(h, s))
        s.video_proc, s.fresh = video, True                 # a switch whose old engine is still being stopped
        self.assertFalse(self.judged(h, s))
        s.fresh = False
        s._watch("[tsloop] no new video; switching to stream 2 of 2")     # an engine failover: old video still plays
        self.assertFalse(self.judged(h, s))
        self.untouched(h, eng, health, s)
        s._watch('[tsloop] provider format: {"video": "MPEG-2 720p"}')
        self.assertFalse(s.locking)

    def test_one_switch_at_a_time_and_the_caller_never_waits(self):
        h, eng, health = self.make()
        s = self.play(h)
        release, entered = threading.Event(), threading.Event()

        def slow(*a, **k):
            entered.set()
            release.wait(5)
            return ""
        h.switch = slow
        started = time.monotonic()
        self.assertTrue(self.judged(h, s))
        self.assertLess(time.monotonic() - started, 1)
        self.assertTrue(entered.wait(5))
        self.assertFalse(self.judged(h, s))
        self.assertFalse(h._engine_stuck(s))
        release.set()
        self.assertTrue(wait_for(lambda: not s.auto_switching))

    def test_every_session_on_the_tuner_moves_once(self):
        h, eng, health = self.make(lines=2)
        one, two = self.play(h), self.play(h)
        h.signal_trouble("p5", "11.1")
        h.signal_trouble("p5", "11.1")
        self.assertTrue(wait_for(lambda: health.switched.call_count == 2))
        self.assertEqual((one.cur_key, two.cur_key, eng.count()), (("p1", "a"), ("p1", "a"), 4))


class RankedFailoverTest(unittest.TestCase):
    def test_partial_refs_exclude_uhd_groups_from_automatic_failover(self):
        feeds = [("p1", sid) for sid in ("a", "b", "c", "d")]
        cfg = config([provider("p1", 0)], [channel(1, feeds)])
        refs = cfg["channels"][0]["streams"]
        refs[1]["name"] = "Sports"          # only the catalog group says UHD
        refs[2]["group"] = "Sports 4K"      # the ref alone says 4K
        refs[3]["name"] = "News"            # no catalog entry, still eligible
        catalog = {"b": {"name": "Sports", "group": "Sports UHD"}, "c": {"name": "Sports"}}
        hub, _ = make(cfg)
        with mock.patch("app.providers.catalog.find_stream", side_effect=lambda pid, sid: catalog.get(sid)):
            session = hub.open("uuid-1", "ip", "ua")
            self.addCleanup(session.close)
            self.assertEqual(hub.backup_urls(1), ["fake://p1/l1/a", "fake://p1/l1/d"])

    def test_saved_game_refs_recheck_quality_but_manual_channels_still_tune(self):
        feeds = [("p1", "a"), ("p1", "b"), ("p1", "c")]
        cfg = config([provider("p1", 0)], [dict(channel(1, feeds), game={"key": "match"}), channel(2, feeds)])
        hub, _ = make(cfg)
        labels = {"a": "Sky Ultra HD 1", "b": "ESPN Uᴴᴰ", "c": "ESPN FHD"}
        with mock.patch("app.providers.catalog.find_stream", side_effect=lambda pid, sid: {"name": labels[sid]}):
            session = hub.open("uuid-1", "ip", "ua")
            self.addCleanup(session.close)
            self.assertEqual(session.stream_id, "c")
            self.assertEqual(hub.backup_urls(1), ["fake://p1/l1/c"])
            manual = hub.open("uuid-2", "ip", "ua")
            self.addCleanup(manual.close)
            self.assertEqual(manual.stream_id, "a")
            self.assertEqual(hub.backup_urls(2), ["fake://p1/l1/a", "fake://p1/l1/c"])

    def test_failover_list_in_score_order_playing_first(self):
        cfg = config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b"), ("p1", "c")])])
        hub, _ = make(cfg)

        class Health:
            def is_blocked(self, ch, key):
                return False

            def rank(self, ch, key):
                return {"a": (0, 5.0), "b": (0, 9.0), "c": (0, -1.0)}[key[1]]
        hub.health = Health()
        s = hub.open("uuid-1", "ip", "ua")
        self.assertEqual(hub.backup_urls(1), ["fake://p1/l1/a", "fake://p1/l1/c", "fake://p1/l1/b"])
        s.close()

    def test_streams_of_the_playing_streams_group_are_tried_after_the_others(self):
        # DAZN UK 08 answered 404 and the next try was DAZN UK 09, dead too, beside a working DAZN CA (Dec 25, 2026).
        cfg = config([provider("p1", 0)], [channel(1, [("p1", sid) for sid in "abcde"])])
        cfg["channels"][0]["streams"][1]["group"] = "UK | Events"   # the ref's own group is enough
        catalog = {"a": {"group": "UK | Events"}, "c": {"group": "CA | Events"}, "d": {"group": "CA | Events"}}
        hub, _ = make(cfg)

        class Health:
            def is_blocked(self, ch, key):
                return False

            def rank(self, ch, key):
                return (0, {"a": 0.0, "b": -9.0, "c": 1.0, "d": 2.0, "e": 3.0}[key[1]])   # b scores best
        hub.health = Health()
        with mock.patch("app.providers.catalog.find_stream", side_effect=lambda pid, sid: catalog.get(sid)):
            s = hub.open("uuid-1", "ip", "ua")
            self.addCleanup(s.close)
            self.assertEqual(s.stream_id, "a")
            # e has no group anywhere: never anyone's sibling
            self.assertEqual(hub.backup_urls(1), ["fake://p1/l1/%s" % x for x in "acdeb"])

    def test_provider_preference_survives_the_health_sort(self):
        # The health score decides within a provider type; across types the preference
        # (HDHomeRun > FastChannels > IPTV) still decides the failover order.
        fc = dict(provider("p9", 0), type="fastchannels")
        cfg = config([provider("p1", 0), fc],
                     [channel(1, [("p1", "a"), ("p1", "b"), ("p9", "d")])])
        hub, _ = make(cfg)

        class Health:
            def is_blocked(self, ch, key):
                return False

            def rank(self, ch, key):
                return {"a": (0, 0.0), "b": (0, -10.0), "d": (0, 10.0)}[key[1]]
        hub.health = Health()
        s = hub.open("uuid-1", "ip", "ua")          # tunes FastChannels by preference
        self.assertEqual(s.provider_id, "p9")
        hub.switch(1, 0, "p1", "a")                  # now playing IPTV a by hand
        self.assertEqual(s.provider_id, "p1")
        self.assertEqual(hub.backup_urls(1),
                         ["fake://p1/l1/a", "fake://p9/l1/d", "fake://p1/l1/b"])
        s.close()

    def test_a_recently_failed_preferred_stream_is_tried_last_at_tune(self):
        # Rank decides among streams that have not just failed; a FastChannels stream marked
        # bad moments ago is tried after a healthy IPTV one (_note_bad: last everywhere).
        fc = dict(provider("p9", 0), type="fastchannels")
        cfg = config([provider("p1", 0), fc], [channel(1, [("p1", "b"), ("p9", "d")])])
        hub, _ = make(cfg)
        hub._mark_bad_locked(("p9", "d"))
        s = hub.open("uuid-1", "ip", "ua")
        self.assertEqual((s.provider_id, s.stream_id), ("p1", "b"))
        s.close()


class GameOrderTest(unittest.TestCase):
    def test_a_game_channel_plays_in_its_own_order(self):
        providers = [dict(provider("p9", 0), type="fastchannels"), dict(provider("p1", 0), type="hdhomerun")]
        feeds = [("p9", "a"), ("p9", "c"), ("p1", "b")]    # c: the playing stream's group and the worst score
        cfg = config(providers, [dict(channel(1, feeds), game={"key": "match"}), channel(2, feeds)])
        for ref in cfg["channels"][0]["streams"][:2]:
            ref["group"] = "Events"
        hub, _ = make(cfg)

        class Health:
            blocked = None

            def is_blocked(self, ch, key):
                return key == self.blocked

            def rank(self, ch, key):
                return (0, {"a": 0.0, "c": 9.0, "b": -9.0}[key[1]])   # b scores best
        hub.health = health = Health()
        patch = mock.patch("app.providers.stream_format", return_value="hls")    # one engine reaches both
        patch.start()
        self.addCleanup(patch.stop)
        game = hub.open("uuid-1", "ip", "ua")
        self.addCleanup(game.close)
        self.assertEqual(game.provider_id, "p9")
        self.assertEqual(hub.backup_urls(1), ["fake://p9/l1/a", "fake://p9/l1/c", "fake://p1/l1/b"])
        ordinary = hub.open("uuid-2", "ip", "ua")
        self.addCleanup(ordinary.close)
        self.assertEqual(ordinary.provider_id, "p1")
        self.assertEqual(hub._best_own(cfg["channels"][0], hub._providers(cfg)), ("p9", "a"))
        health.blocked = ("p9", "a")
        self.assertEqual(hub._best_own(cfg["channels"][0], hub._providers(cfg)), ("p9", "c"))
        game.close()
        again = hub.open("uuid-1", "ip", "ua")
        self.addCleanup(again.close)
        self.assertEqual(again.stream_id, "c")


class TimelineTest(unittest.TestCase):
    def test_startup_keepalive_and_transcode_not_listed(self):
        h, _ = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]))
        s = h.open("uuid-1", "ip", "ua")
        s._watch("[hlsloop stream] transcoding with Intel/AMD graphics (VAAPI)")
        s._watch("[hlsloop stream] output: no video to send for 2s, sending keepalive packets so the stream stays open")
        s._watch("[hlsloop stream] output: video flowing again after 2.5s without video")
        self.assertEqual(list(s.events), [])
        self.assertEqual(s.encoder, "Intel/AMD graphics (VAAPI)")
        s.spawned_at -= 60
        s._watch("[hlsloop stream] output: no video to send for 2s, sending keepalive packets so the stream stays open")
        self.assertEqual([e["kind"] for e in s.events], ["keepalive"])
        s.close()


class ClientGoneTest(unittest.TestCase):
    def test_dvr_leaving_before_video_releases_the_line(self):
        hubmod.RESTART_DELAY = 0.05
        h, eng = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]), "--nulls-only")
        s = h.open("uuid-1", "ip", "ua")
        gone = {"v": False}
        s.client_gone = lambda: gone["v"]
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: eng.count() >= 1, 5))
        gone["v"] = True
        self.assertTrue(r.finished.wait(10))
        self.assertEqual(h.line_status()[0]["used"], 0)

    def test_move_line_resets_backup_slot_and_position(self):
        cfg = config([provider("p1", 1, 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        h.backup_urls(1)
        ref_b = sorted(hubmod.url_refs("fake://p2/l1/b"))[0]
        s._watch("[hlsloop stream] stalled; switching to stream 2 of 2 [ref %s]" % ref_b)
        self.assertEqual(s.extra_slots, [("p2", "l1")])
        self.assertTrue(h._move_line(s))
        self.assertEqual(s.extra_slots, [])
        self.assertEqual(s.cur_key, ("p1", "a"))
        used = {(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()}
        self.assertEqual(used[("p2", "l1")], 0)
        s.close()


class HighDescriptorTest(unittest.TestCase):
    def test_an_engine_pipe_on_a_high_descriptor_is_read(self):
        import fcntl
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft < 1200:
            resource.setrlimit(resource.RLIMIT_NOFILE, (1200, hard))
            self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        r, w = os.pipe()
        self.addCleanup(os.close, w)
        high = fcntl.fcntl(r, fcntl.F_DUPFD, 1100)
        os.close(r)
        self.addCleanup(os.close, high)
        self.assertEqual(hubmod._readable([high], 0), [])
        os.write(w, b"G")
        self.assertEqual(hubmod._readable([high], 1.0), [high])


class FrozenFeedBlockedEndToEnd(unittest.TestCase):
    """A main stream that keeps freezing: the real hub reports each freeze to the real feed health,
    and on the third within an hour the stream is blocked, the proven backup becomes main, and the bell
    says so. Fake engine, temp folder, no provider."""

    def test_three_freezes_do_not_block_main(self):
        import copy
        import tempfile
        from app import feedhealth as fh

        hubmod.RESTART_DELAY = 0.05
        old_stall = hubmod.STALL_TIMEOUT
        hubmod.STALL_TIMEOUT = 0.6
        self.addCleanup(setattr, hubmod, "STALL_TIMEOUT", old_stall)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        cfg = config([provider("p1", 0)], [channel(1, [("p1", "main"), ("p1", "b2")])])

        class Store:
            def get(self):
                return cfg

            def update(self, mutate):
                c = copy.deepcopy(cfg)
                r = mutate(c)
                cfg.clear()
                cfg.update(c)
                return r

        health = fh.FeedHealth(Store(), tmp.name)
        clock = [1000.0]
        real_time = fh.time.time
        # Feed health counts one freeze per 2 minutes (one episode is one problem), so each freeze the
        # hub reports is placed 10 minutes after the last, as in a real evening of a bad feed.
        def tick():
            clock[0] += 600
            return clock[0]
        fh.time.time = tick
        self.addCleanup(setattr, fh.time, "time", real_time)
        health.good(1, ("p1", "b2"), 30)          # the backup has played clean before: it is proven
        h, eng = make(cfg, "--freeze-after", "0.3")
        h.health = health
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        order = lambda: [x["stream_id"] for x in cfg["channels"][0]["streams"]]
        # Hub restarts are recovery attempts: they never block or reorder on their own.
        self.assertTrue(wait_for(lambda: eng.count() >= 3, 30))
        self.assertEqual(order(), ["main", "b2"])
        self.assertFalse(health.is_blocked(1, ("p1", "main"), now=clock[0]))
        s.close()


class PlaceholderBlameTest(unittest.TestCase):
    def test_placeholder_blames_the_stream_that_showed_it(self):
        h, _ = make(config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b")])]))
        seen = []

        class Health:
            def problem(self, ch, key, kind, *a):
                seen.append((key, kind))

            def switched(self, *a):
                pass

            def is_blocked(self, *a):
                return False

            def rank(self, *a):
                return (0, 0.0)
        h.health = Health()
        s = h.open("uuid-1", "ip", "ua")
        h.backup_urls(1)
        ref_b = sorted(hubmod.url_refs("fake://p1/l1/b"))[0]
        s._watch("[hlsloop stream] provider is serving an offline placeholder; switching to stream 2 of 2 [ref %s]" % ref_b)
        self.assertEqual(seen, [(("p1", "a"), "placeholder")])
        self.assertEqual(s.cur_key, ("p1", "b"))
        s.close()


class DrmBlameTest(unittest.TestCase):
    def test_drm_blames_the_stream_the_engine_names(self):
        h, _ = make(config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b")])]))
        seen, marked = [], []

        class Health:
            def problem(self, ch, key, kind, *a):
                seen.append((key, kind))

            def switched(self, *a):
                pass

            def is_blocked(self, *a):
                return False

            def rank(self, *a):
                return (0, 0.0)
        h.health = Health()
        h._mark_drm = lambda key, ch: bool(marked.append(key))   # False: not FastChannels', so the caller blocks it
        s = h.open("uuid-1", "ip", "ua")
        h.backup_urls(1)
        ref_b = sorted(hubmod.url_refs("fake://p1/l1/b"))[0]
        # Backup b turned out to be DRM while the hub still shows a playing: b is blamed, not a.
        s._watch("[hlsloop stream] stream is DRM-protected (SAMPLE-AES, com.apple.streamingkeydelivery), which coax "
                 "cannot decrypt [ref %s]" % ref_b)
        self.assertEqual(seen, [(("p1", "b"), "drm")])
        self.assertEqual(marked, [("p1", "b")])
        # The engine's failover line names the stream it switches to: never read as that stream being DRM.
        s._watch("[hlsloop stream] this feed needs a DRM license; switching to stream 2 of 2 [ref %s]" % ref_b)
        s._watch("[hlsloop stream] stream is DRM-protected; switching to stream 2 of 2 [ref %s]" % ref_b)
        self.assertEqual(marked, [("p1", "b")])
        s.close()

        # A ref the hub does not know (its map is cleared past 5000): nothing is blocked or marked on a guess.
        s._watch("[hlsloop stream] stream is DRM-protected (SAMPLE-AES), which coax cannot decrypt [ref 0badc0de]")
        self.assertEqual(seen, [(("p1", "b"), "drm")])
        self.assertEqual(marked, [("p1", "b")])

    def test_drm_on_another_provider_blocks_but_marks_nothing(self):
        from unittest import mock
        h, _ = make(config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b")])]))
        seen = []

        class Health:
            def problem(self, ch, key, kind, *a):
                seen.append((key, kind))

            def switched(self, *a):
                pass

            def is_blocked(self, *a):
                return False

            def rank(self, *a):
                return (0, 0.0)
        h.health = Health()
        s = h.open("uuid-1", "ip", "ua")
        h.backup_urls(1)
        ref_b = sorted(hubmod.url_refs("fake://p1/l1/b"))[0]
        with mock.patch("app.providers.fastchannels.mark_drm") as mark, mock.patch.object(hubmod.threading, "Thread") as th:
            s._watch("[hlsloop stream] stream is DRM-protected (SAMPLE-AES), which coax cannot decrypt [ref %s]" % ref_b)
        self.assertEqual(seen, [(("p1", "b"), "drm")])          # through the real _mark_drm: not FastChannels
        mark.assert_not_called()
        th.assert_not_called()
        s.close()

    def test_mark_drm_only_touches_fastchannels_off_the_log_thread(self):
        import threading
        from unittest import mock
        h, _ = make(config([provider("p1", 0)], [channel(1, [("p1", "a")])]))
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        cfg = h._config()
        h._config = lambda: cfg
        threads, done = [], threading.Event()

        def mark(provider, fc_id, seen):
            threads.append((threading.current_thread() is threading.main_thread(), fc_id))
            done.set()
        with mock.patch("app.providers.fastchannels.mark_drm", side_effect=mark):
            h._mark_drm(("p1", "a"), s)
            h._mark_drm(None, s)
            self.assertFalse(done.wait(0.3))
            cfg["providers"][0]["type"] = "fastchannels"
            h._mark_drm(("p1", "a"), s)
            self.assertTrue(done.wait(5))
        self.assertEqual(threads, [(False, "a")])   # not on the caller's (the engine log's) thread

    def test_a_failed_mark_is_logged_and_never_raises(self):
        import threading
        from unittest import mock
        h, _ = make(config([provider("p1", 0)], [channel(1, [("p1", "a")])]))
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        cfg = h._config()
        cfg["providers"][0]["type"] = "fastchannels"
        h._config = lambda: cfg
        done = threading.Event()

        def boom(*a):
            done.set()
            raise OSError("disk full")
        with mock.patch("app.providers.fastchannels.mark_drm", side_effect=boom), \
                self.assertLogs("coax.hub", "ERROR") as logs:
            h._mark_drm(("p1", "a"), s)
            self.assertTrue(done.wait(5))
            for _ in range(50):
                if logs.output:
                    break
                threading.Event().wait(0.05)
        self.assertIn("could not mark stream", logs.output[0])

    def test_drm_from_the_bridge_itself_is_blocked(self):
        cfg = config([provider("p1", 0)], [channel(1, [("p1", "a")])])
        cfg["providers"][0]["lines"][0]["id"] = "bridge-2"
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        calls, marked = [], []
        h._health = lambda *a: calls.append(a)
        h._mark_drm = lambda *a: marked.append(a) or True
        s._watch("[hlsloop stream] stream is DRM-protected (SAMPLE-AES), which coax cannot decrypt [ref %s]"
                 % next(r for r, hit in h._refs.items() if hit[2] == "a"))
        self.assertEqual((calls, marked), ([("problem", 1, ("p1", "a"), "bridge_drm")], []))
        s.close()

    def test_drm_a_bridge_plays_is_not_blocked(self):
        from unittest import mock
        h, _ = make(config([provider("p1", 0)], [channel(1, [("p1", "a")])]))
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        cfg = h._config()
        cfg["providers"][0]["type"] = "fastchannels"
        h._config = lambda: cfg
        for answer, blocked in ((True, [("lift_drm", "p1", {"a"})]), (None, []), (False, [("problem", 1, ("p1", "a"), "drm")]),
                                (OSError("disk full"), [("problem", 1, ("p1", "a"), "drm")])):
            h.health = mock.Mock()
            with mock.patch("app.providers.fastchannels.mark_drm", side_effect=[answer]):
                self.assertTrue(h._mark_drm(("p1", "a"), s))
                s.drm_mark.join(5)
            self.assertEqual([(c[0], *c[1]) for c in h.health.method_calls], blocked)
        self.assertEqual([e["text"] for e in s.events if e["kind"] == "drm"],
                         ["Stream a plays through the DRM bridge from now on"])


class DisabledStreamTest(unittest.TestCase):
    def test_disabled_streams_are_skipped_and_kept(self):
        from app import hub as h, server
        cls = next(v for v in vars(h).values() if isinstance(v, type) and hasattr(v, "_candidates"))
        ch = {"streams": [{"provider": "p1", "stream_id": "1", "disabled": True}, {"provider": "p1", "stream_id": "2"}]}
        self.assertEqual([st["stream_id"] for st, _ in cls._candidates(ch, {"p1": {"id": "p1"}})], ["2"])
        refs = server.stream_refs(ch["streams"])
        self.assertTrue(refs[0].get("disabled"))
        self.assertNotIn("disabled", refs[1])


class FeedsViewTest(unittest.TestCase):
    def test_card_lists_every_stream_with_block_and_disabled_state(self):
        cfg = config([provider("p1", 0)], [channel(1, [("p1", "a"), ("p1", "b"), ("p1", "c")])])
        cfg["channels"][0]["streams"][2]["disabled"] = True
        h, _ = make(cfg)

        class Health:
            def block_info(self, ch, key):
                return {"until": 2e9, "kind": "placeholder", "why": "x"} if key == ("p1", "b") else None

            def is_blocked(self, *a):
                return False

            def rank(self, *a):
                return 0
        h.health = Health()

        class S:
            channel_id = 1
            cur_key = ("p1", "a")
        f = h._feeds_view(cfg, S())
        self.assertEqual([x["stream_id"] for x in f], ["a", "b", "c"])
        self.assertTrue(f[0]["playing"])
        self.assertTrue(f[1]["blocked"])
        self.assertEqual(f[1]["blocked_until"], 2e9)
        self.assertFalse(f[0]["blocked"])
        self.assertTrue(f[2]["disabled"])


class HandSwitchTest(unittest.TestCase):
    def setUp(self):
        hubmod.RESTART_DELAY = 0.05

    def test_switch_replaces_a_disabled_or_removed_line_on_the_same_provider(self):
        for removed in (False, True):
            with self.subTest(removed=removed):
                p = dict(provider("p1", 1, 1), max_streams=1)
                cfg = config([p], [channel(1, [("p1", "a"), ("p1", "b")])])
                h, _ = make(cfg)
                s = h.open("uuid-1", "ip", "ua")
                self.addCleanup(s.close)
                lines = cfg["providers"][0]["lines"]
                if removed:
                    lines.pop(0)
                else:
                    lines[0]["enabled"] = False
                held = []
                with mock.patch.object(s, "proc", object()), \
                        mock.patch.object(s, "_kill", side_effect=lambda *a, **kw: held.append(h.busy_lines("p1"))):
                    h.switch(1, 0, "p1", "b")
                self.assertEqual(held, [{"l1", "l2"}])
                self.assertEqual((s.line_id, s.url), ("l2", "fake://p1/l2/b"))
                self.assertEqual(h.busy_lines("p1"), {"l2"})
                s.close()
                self.assertEqual(h.busy_lines("p1"), set())

    def test_replacing_a_disabled_line_at_the_provider_cap_keeps_the_watch(self):
        p = dict(provider("p1", 1, 1, 1), max_streams=2)
        cfg = config([p], [channel(1, [("p1", "a"), ("p1", "b")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        self.addCleanup(s.close)
        watch = h.open_watch("p1", "c", "News", "ip", "ua")
        self.addCleanup(watch.close)
        cfg["providers"][0]["lines"][0]["enabled"] = False
        with mock.patch.object(h, "_stream_url", return_value=None), self.assertRaises(hubmod.NoAddress):
            h.switch(1, 0, "p1", "b")
        self.assertEqual(h.busy_lines("p1"), {"l1", "l2"})
        self.assertFalse(watch.closed)
        h.switch(1, 0, "p1", "b")
        self.assertEqual((s.line_id, watch.line_id), ("l3", "l2"))
        self.assertEqual(h.busy_lines("p1"), {"l2", "l3"})
        self.assertFalse(watch.closed)

    def test_old_line_held_until_old_engine_is_dead(self):
        cfg = config([provider("a", 1), provider("b", 1)],
                     [channel(1, [("a", "s1"), ("b", "s2")]), channel(2, [("a", "s3")])])
        h, eng = make(cfg, "--ignore-term")   # the old engine takes STOP_TIMEOUT to die
        s = h.open("uuid-1", "ip", "ua")
        r = Reader(s)
        r.start()
        self.assertTrue(wait_for(lambda: s.proc is not None and r.bytes > 0, 5))
        old = s.proc
        th = threading.Thread(target=h.switch, args=(1, 0, "b", "s2"))
        th.start()
        self.assertTrue(wait_for(lambda: s.provider_id == "b", 2))
        self.assertIsNone(old.poll())
        self.assertIsNone(h.open("uuid-2", "ip", "ua"))   # a/l1 still has the old engine on it
        th.join(10)
        self.assertIsNotNone(old.poll())
        s2 = h.open("uuid-2", "ip", "ua")
        self.assertEqual((s2.provider_id, s2.line_id), ("a", "l1"))
        s2.close()
        # The hand switch starts the new stream at once and is not counted as a crash.
        self.assertTrue(wait_for(lambda: eng.count() >= 2, 3))
        self.assertEqual(s.restarts, [])
        r.stop()
        self.assertTrue(r.finished.wait(10))
        self.assertEqual(sum(l["used"] for l in h.line_status()), 0)

    def test_switch_to_backup_provider_reuses_the_line_it_holds(self):
        cfg = config([provider("p1", 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b"), ("p2", "c")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        h.backup_urls(1)
        ref_b = sorted(hubmod.url_refs("fake://p2/l1/b"))[0]
        s._watch("[hlsloop stream] stalled; switching to stream 2 of 3 [ref %s]" % ref_b)
        self.assertEqual(s.extra_slots, [("p2", "l1")])
        h.switch(1, 0, "p2", "c")
        self.assertEqual((s.provider_id, s.line_id, s.extra_slots), ("p2", "l1", []))
        used = {(l["provider_id"], l["line_id"]): l["used"] for l in h.line_status()}
        self.assertEqual(used, {("p1", "l1"): 0, ("p2", "l1"): 1})
        s.close()

    def test_timeline_names_the_stream_by_id(self):
        cfg = config([provider("p1", 1)], [channel(1, [("p1", "a"), ("p1", "b")])])
        h, _ = make(cfg)
        h._remember("fake://p1/l1/b", "p1", "l1", "b")
        ref = sorted(hubmod.url_refs("fake://p1/l1/b"))[0]
        line = "[hlsloop stream] stream 2 of 2 failed; not using it again for 60s [ref %s]" % ref
        self.assertEqual(h._label(line, "Stream 2 of 2 failed; skipping it for a while"),
                         "Stream b failed; skipping it for a while")


class LineChoiceAndMaskingTest(unittest.TestCase):
    def test_catalog_calls_use_an_idle_line(self):
        from app.providers import xtream
        cfg = config([provider("p1", 1, 1, 1)], [channel(1, [("p1", "a")])])
        h, _ = make(cfg)
        s = h.open("uuid-1", "ip", "ua")
        saved = xtream.BUSY_LINES[0]
        xtream.BUSY_LINES[0] = h.busy_lines
        try:
            self.assertEqual(h.busy_lines("p1"), {"l1"})
            self.assertEqual(xtream.first_line(cfg["providers"][0])["id"], "l3")
            xtream.BUSY_LINES[0] = lambda pid: {"l1", "l2", "l3"}
            self.assertEqual(xtream.first_line(cfg["providers"][0])["id"], "l1")   # all busy: the first line
        finally:
            xtream.BUSY_LINES[0] = saved
            s.close()

    def test_engine_provider_errors_omit_signed_urls_and_preserve_plain_details(self):
        """A cut can end inside the password of the address in a requests error, and then no mask finds it."""
        import requests
        from app.engine.provider_error import detail
        address = "https://example.test/" + "x" * 200 + "/private"
        self.assertEqual(detail(ValueError(address)), "ValueError")
        self.assertEqual(detail(requests.HTTPError(address, response=mock.Mock(status_code=403))), "HTTPError HTTP 403")
        message = "a" * 300 + " slower than real time"
        self.assertEqual(detail(ValueError(message)), message)

    def test_short_xtream_urls_and_known_logins_are_masked(self):
        self.assertEqual(hubmod._redact("GET http://pp.example:8080/joe/sec/45446.ts failed"),
                         "GET http://pp.example:8080/********/********/45446.ts failed")
        self.assertEqual(hubmod._redact("http://10.0.0.5:8089/dvr/jobs/123"), "http://10.0.0.5:8089/dvr/jobs/123")
        hubmod._learn_secrets({"providers": [{"lines": [{"username": "joeuser1", "password": "s3cretpw"}]}]})
        try:
            self.assertEqual(hubmod._redact("login joeuser1 s3cretpw"), "login ******** ********")
            hubmod._learn_secrets({"providers": [   # no login on a line: only in the addresses
                {"m3u_url": "http://list.example/get.php?username=catlover77&password=hunter2%40meow&type=m3u", "lines": []},
                {"m3u_url": None, "xmltv_url": "http://guideuser:guidepass@list.example/g.xml"},
                {"m3u_url": "http://list.example/get.php?username=cat&password=live1", "lines": []},
                {"m3u_url": "http://list.example/get?user=dogfan88&pass=bark4ever", "xmltv_url": "http://list.example/g?token=tok3nvalue"}]})
            self.assertEqual(hubmod._redact("[Dogs dogfan88/bark4ever] tok3nvalue"), "[Dogs ********/********] ********")
            self.assertEqual(hubmod._redact("[Cats catlover77/hunter2@meow] http://h/catlover77/hunter2%40meow/7.mkv"),
                             "[Cats ********/********] http://h/********/********/7.mkv")
            self.assertEqual(hubmod._redact("guideuser guidepass, a cat on live1"), "******** ********, a cat on live1")
        finally:
            hubmod._learn_secrets({})


class ProxyErrorBlameTest(unittest.TestCase):
    def test_failure_during_proxy_errors_is_not_charged(self):
        cfg = config([provider("p1", 1)], [channel(1, [("p1", "a"), ("p1", "b")])])
        h, _ = make(cfg)

        class Health:
            calls = []

            def problem(self, *a):
                self.calls.append(a)
        h.health = Health()
        s = h.open("uuid-1", "ip", "ua")
        ref = sorted(hubmod.url_refs("fake://p1/l1/a"))[0]
        s._watch("[hlsloop stream] stream 1 of 2 failed during provider proxy errors; not using it again for 60s [ref %s]" % ref)
        self.assertEqual(Health.calls, [])
        self.assertTrue(h._is_bad("p1", "a"))   # still tried last for a while
        s._watch("[tsloop stream] stream 1 of 2 failed after short connections; not using it again for 60s [ref %s]" % ref)
        self.assertEqual(Health.calls, [])
        s._watch("[hlsloop stream] stream 1 of 2 failed; not using it again for 120s [ref %s]" % ref)
        self.assertEqual([c[2] for c in Health.calls], ["dead"])
        s.close()


class FastChannelsBridgeLineTest(unittest.TestCase):
    """A FastChannels channel played through the DRM bridge has the bridge line only (its tune count is the line's
    limit), every other channel every line but that one."""

    def setUp(self):
        from app.providers import fastchannels
        self.fastchannels = fastchannels
        self.enterContext(mock.patch.object(fastchannels.requests, "post", return_value=mock.Mock(status_code=200)))
        fc = dict(provider("p9", 0), type="fastchannels")
        fc["lines"].append({"id": "bridge", "name": "DRM bridge", "server": "http://bridge.local:8765",
                            "username": "", "password": "", "max_streams": 1})
        self.cfg = config([fc], [channel(1, [("p9", "x")]), channel(2, [("p9", "y")]), channel(3, [("p9", "a")]),
                                 channel(4, [("p9", "a"), ("p9", "x")])])
        urls = {"x": "http://bridge.local:8765/fc/s/x/playlist.m3u8",
                "y": "http://bridge.local:8765/fc/s/y/playlist.m3u8"}
        fastchannels._bridged["p9"] = fastchannels.BridgeRoutes(urls, {})
        self.addCleanup(fastchannels._bridged.pop, "p9", None)
        self.h, _ = make(self.cfg)

    def bridge_urls(self):
        routes = self.fastchannels._bridged["p9"]
        self.h._stream_url = lambda p, line, sid: routes.get(sid) or fake_stream_url(p, line, sid)
        self.h._recorded = lambda *args: False

    @mock.patch("app.providers.fastchannels.requests.post")
    def test_last_viewer_stops_only_its_bridge_tune(self, post):
        post.return_value.status_code = 200
        self.bridge_urls()
        one, _ = self.h.view("uuid-1", "ip", "ua")
        one.session.had_video = True
        one.session.share.pulled = time.monotonic()
        two, _ = self.h.view("uuid-1", "ip", "ua")
        self.assertIs(one.session, two.session)
        one.close()
        post.assert_not_called()
        two.close()
        two.close()
        post.assert_called_once_with("http://bridge.local:8765/t/fc-s-x/stop",
                                     headers={"User-Agent": hubmod.USER_AGENT}, allow_redirects=False,
                                     timeout=(0.5, 1))

    @mock.patch("app.providers.fastchannels.stop_bridge")
    def test_independent_sessions_share_one_bridge_tune(self, stop):
        self.bridge_urls()
        self.cfg["providers"][0]["lines"][-1]["max_streams"] = 2
        a, b = [self.h.open("uuid-1", "ip", "ua") for _ in range(2)]
        a.close()
        stop.assert_not_called()
        b.close()
        stop.assert_called_once()

    def test_retune_waits_for_stop_without_holding_the_hub_lock(self):
        self.bridge_urls()
        old = self.h.open("uuid-1", "ip", "ua")
        entered, release = threading.Event(), threading.Event()

        def stop(*args):
            entered.set()
            release.wait(3)

        with mock.patch.object(self.fastchannels, "stop_bridge", side_effect=stop):
            closer = threading.Thread(target=old.close)
            closer.start()
            self.assertTrue(entered.wait(1))
            opened = []
            retune = threading.Thread(target=lambda: opened.append(self.h.open("uuid-1", "ip", "ua")))
            retune.start()
            try:
                self.assertTrue(wait_for(lambda: bool(self.h._bridge_users), 1))
                self.assertFalse(opened)
                self.assertTrue(self.h._lock.acquire(timeout=0.5))
                self.h._lock.release()
            finally:
                release.set()
                closer.join(2)
                retune.join(2)
            opened[0].close()

    def test_simultaneous_closes_send_one_stop_even_when_it_times_out(self):
        self.bridge_urls()
        self.cfg["providers"][0]["lines"][-1]["max_streams"] = 2
        sessions = [self.h.open("uuid-1", "ip", "ua") for _ in range(2)]
        barrier = threading.Barrier(2)
        def leave(session):
            barrier.wait(timeout=2)
            session.close()

        with mock.patch.object(self.fastchannels.requests, "post", side_effect=self.fastchannels.requests.Timeout) as post:
            with self.assertLogs("coax.providers", level="WARNING"):
                threads = [threading.Thread(target=leave, args=(s,)) for s in sessions]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(3)
            post.assert_called_once()
        self.assertFalse(self.h._bridge_stops)
        self.assertFalse(self.h._bridge_users)
        self.assertFalse(self.h.status())

    @mock.patch("app.providers.fastchannels.stop_bridge")
    def test_only_a_reported_failover_changes_the_bridge_tune(self, stop):
        self.bridge_urls()
        self.cfg["channels"].append(channel(5, [("p9", "x"), ("p9", "y")]))
        self.cfg["providers"][0]["lines"][-1]["max_streams"] = 2
        a = self.h.open("uuid-5", "ip", "ua")
        self.h.backup_streams(5)
        stop.assert_not_called()
        ref = next(r for r, hit in self.h._refs.items() if hit[2] == "y")
        self.h._follow(a, ref)
        stop.assert_called_once_with("http://bridge.local:8765/t/fc-s-x/stop", hubmod.USER_AGENT)
        a.close()
        self.assertEqual(stop.call_args.args[0], "http://bridge.local:8765/t/fc-s-y/stop")

    def test_bridge_stop_only_on_configured_origin(self):
        line = self.cfg["providers"][0]["lines"][-1]
        for url in ("http://other/fc/s/x/playlist.m3u8", "http://bridge.local:8765/t/d-123/live",
                    "http://bridge.local:8765/fc/a/b%2fc/playlist.m3u8", "http://bridge.local/fc/s/x/playlist.m3u8"):
            self.assertIsNone(self.fastchannels.bridge_stop_url(line, url))

    def test_tune_by_id_uses_bridge_format_without_catalog(self):
        from unittest.mock import patch
        from app.providers import catalog
        self.fastchannels._bridged["p9"]["x"] = "http://fc/play/charon/123.ts"
        with patch.object(catalog, "find_stream", return_value=None):
            session = self.h.open("uuid-1", "ip", "ua")
            self.addCleanup(session.close)
            self.assertEqual((session.line_id, session.fmt), ("bridge", "ts"))

    def test_refresh_between_url_and_format_keeps_the_tuned_bridge_snapshot(self):
        from app.providers import stream_url
        fc = self.cfg["providers"][0]
        fc["lines"].append(dict(fc["lines"][-1], id="bridge-2", server="http://second"))
        original = self.fastchannels._bridged["p9"]["x"]
        updated = "http://second/stream.ts"

        def publish_after_url(provider, line, sid):
            url = stream_url(provider, line, sid)
            self.fastchannels._bridged["p9"] = self.fastchannels.BridgeRoutes({"x": updated}, {"x": "bridge-2"})
            return url

        h = hubmod.Hub(lambda: self.cfg, stream_url=publish_after_url)
        session = h.open("uuid-1", "ip", "ua")
        self.addCleanup(session.close)
        self.assertEqual((session.line_id, session.url, session.fmt), ("bridge", original, "hls"))
        watch = h.open_watch("p9", "x", "News", "ip", "ua")
        self.addCleanup(watch.close)
        self.assertEqual((watch.line_id, watch.url, watch.fmt), ("bridge-2", updated, "ts"))

    def changed_transport(self, same_line=False, backup=False):
        lines = self.cfg["providers"][0]["lines"]
        lines.append(dict(lines[-1], id="bridge-2", server="http://second"))
        engine = EngineCommand()
        h = hubmod.Hub(lambda: self.cfg, engine_command=engine)
        session = h.open("uuid-1", "ip", "ua")
        self.addCleanup(session.close)
        self.assertEqual((session.line_id, session.fmt), ("bridge", "hls"))
        owner = "bridge" if same_line else "bridge-2"
        self.fastchannels._bridged["p9"] = self.fastchannels.BridgeRoutes(
            {"x": "http://second/stream.ts"}, {"x": owner})
        if backup:
            self.cfg["channels"][0]["streams"].append({"provider": "p9", "stream_id": "y"})
            self.fastchannels._bridged["p9"]["y"] = "http://bridge.local:8765/backup.ts"
        return h, session, engine

    def test_changed_transport_is_never_offered_to_the_playing_engine(self):
        h, session, _ = self.changed_transport()
        self.assertNotIn("http://second/stream.ts", h.backup_urls(1))
        self.assertEqual(h.busy_lines("p9"), {"bridge"})
        self.assertEqual(session.fmt, "hls")

    def test_stuck_engine_retunes_the_same_stream_on_its_new_transport(self):
        self.cfg["providers"][0]["max_streams"] = 1
        h, session, engine = self.changed_transport()
        _, _, plan = h._failover_plan(1)
        self.assertEqual([(line["id"], sid, reach, playing) for _, line, sid, _, reach, _, playing in plan],
                         [("bridge-2", "x", False, True)])
        self.assertEqual(h.backup_urls(1), [])
        self.assertEqual(h.busy_lines("p9"), {"bridge"})
        reader = Reader(session)
        reader.start()
        self.addCleanup(reader.stop)
        self.assertTrue(wait_for(lambda: session.proc is not None))
        h._engine_stuck(session, charge=True)
        self.assertTrue(wait_for(lambda: not session.auto_switching))
        self.assertEqual((session.cur_key, session.line_id, session.fmt), (("p9", "x"), "bridge-2", "ts"))
        self.assertTrue(wait_for(lambda: engine.count() == 2))
        self.assertEqual(engine.calls[-1][:2], ("ts", "http://second/stream.ts"))
        self.assertEqual(h.busy_lines("p9"), {"bridge-2"})
        self.assertFalse(h._is_bad("p9", "x"))

    def test_an_only_stream_found_drm_moves_to_an_mpeg_ts_bridge_at_once(self):
        self.only_stream_found_drm(stuck_first=False)

    def test_an_engine_stuck_before_it_found_the_drm_moves_too(self):
        self.only_stream_found_drm(stuck_first=True)

    def only_stream_found_drm(self, stuck_first):
        import tempfile
        from unittest import mock
        fc, url, engine = self.fastchannels, "http://bridge.local:8765/a.ts", EngineCommand()
        h = hubmod.Hub(lambda: self.cfg, engine_command=engine)
        save = fc.save_state
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(fc.catalog, "data_dir", return_value=tmp):
            fc.save_state("p9", {"resolved": {"a": {"play_url": "/plain/a.m3u8"}}, "bridge_spare": {"a": [url, "bridge"]}})
            s = h.open("uuid-3", "ip", "ua")
            self.addCleanup(s.close)
            self.assertEqual((s.line_id, s.fmt), ("l1", "hls"))
            reader = Reader(s)
            reader.start()
            self.addCleanup(reader.stop)
            self.assertTrue(wait_for(lambda: s.proc is not None))
            ref = next(r for r, hit in h._refs.items() if hit[2] == "a")
            # The engine logs both at once and the second one only once: a slow disk under the mark must not lose it.
            with mock.patch.object(fc, "save_state", side_effect=lambda *a: (time.sleep(0.3), save(*a))):
                stuck = "[hlsloop stream] %s; no backup stream on this channel, so staying on this feed"
                if stuck_first:   # and it says so once per stall
                    s._watch(stuck % "empty playlist")
                    self.assertTrue(wait_for(lambda: not s.auto_switching))
                s._watch("[hlsloop stream] stream is DRM-protected (SAMPLE-AES), which coax cannot decrypt [ref %s]" % ref)
                if not stuck_first:
                    s._watch(stuck % "this feed needs a DRM license")
                self.assertTrue(wait_for(lambda: (s.line_id, s.fmt) == ("bridge", "ts")))
                self.assertTrue(wait_for(lambda: engine.count() == 2))
            self.assertEqual(engine.calls[-1][:2], ("ts", url))

    def moved_to_an_hls_bridge(self, backup=False, had_video=False, cap=0):
        engine = EngineCommand("--nulls-only")       # real video would set had_video itself, at any moment
        self.cfg["providers"][0]["max_streams"] = cap
        if backup:   # one only a new engine can play
            self.cfg["channels"][2]["streams"].append({"provider": "p9", "stream_id": "x"})
            self.fastchannels._bridged["p9"]["x"] = "http://second/x.ts"
            self.fastchannels._bridged["p9"].owners["x"] = "bridge-2"
            lines = self.cfg["providers"][0]["lines"]
            lines.append(dict(lines[-1], id="bridge-2", server="http://second"))
        h = hubmod.Hub(lambda: self.cfg, engine_command=engine, stream_url=lambda p, l, sid:
                       self.fastchannels.bridged(p).get(sid) or "http://fc/plain/%s.m3u8" % sid)
        s = h.open("uuid-3", "ip", "ua")
        self.addCleanup(s.close)
        reader = Reader(s)
        reader.start()
        self.addCleanup(reader.stop)
        self.assertTrue(wait_for(lambda: s.proc is not None))
        self.assertEqual((s.line_id, s.fmt), ("l1", "hls"))
        s.had_video = had_video
        routes = self.fastchannels._bridged["p9"]
        self.fastchannels._bridged["p9"] = self.fastchannels.BridgeRoutes(
            {**routes, "a": "http://bridge.local:8765/fc/s/a/playlist.m3u8"}, {**routes.owners, "a": "bridge"})
        with mock.patch.object(h, "_health") as health:
            h._engine_stuck(s, charge=True)
            self.assertTrue(wait_for(lambda: not s.auto_switching))
        health.assert_not_called()                       # it did not fail: it moved
        self.assertFalse(h._is_bad("p9", "a"))
        self.assertEqual(s.cur_key, ("p9", "a"))
        return h, s

    def test_a_stream_moved_to_an_hls_bridge_is_not_left_for_a_backup(self):
        _, s = self.moved_to_an_hls_bridge(backup=True)
        self.assertEqual((s.line_id, s.fmt), ("bridge", "hls"))

    def test_a_playing_engine_takes_the_hls_bridge_itself(self):
        h, s = self.moved_to_an_hls_bridge(backup=True, had_video=True)
        self.assertEqual(s.line_id, "l1")                # its engine and reserve are kept, and it is offered the bridge
        self.assertEqual(h.backup_urls(3)[0], "http://bridge.local:8765/fc/s/a/playlist.m3u8")
        h.health = mock.Mock(**{"is_blocked.return_value": False, "rank.return_value": (0, 0.0)})   # the playing stream first
        h._engine_stuck(s)
        self.assertTrue(wait_for(lambda: not s.auto_switching))
        self.assertEqual(s.cur_key, ("p9", "a"))
        with h._lock:
            h._mark_bad_locked(("p9", "a"))              # the bridge does not answer either
        h._engine_stuck(s)
        self.assertTrue(wait_for(lambda: s.cur_key == ("p9", "x")))
        self.assertEqual((s.line_id, s.fmt), ("bridge-2", "ts"))

    def test_the_session_at_the_provider_limit_gives_its_own_slot_for_the_hls_bridge(self):
        for had_video in (False, True):
            with self.subTest(had_video=had_video):
                self.fastchannels._bridged["p9"].pop("a", None)
                h, s = self.moved_to_an_hls_bridge(cap=1, had_video=had_video)
                self.assertEqual((s.line_id, h.busy_lines("p9")), ("bridge", {"bridge"}))
                s.close()

    def test_an_engine_that_found_a_backup_is_left_on_it(self):
        from unittest import mock
        h, session, _ = self.changed_transport(backup=True)
        stuck, backup = session.cur_key, ("p9", "y")
        gate = threading.Event()
        session.drm_mark = threading.Thread(target=gate.wait, args=(5,), daemon=True)
        session.drm_mark.start()
        with mock.patch.object(h, "switch") as switch:
            h._engine_stuck(session)          # waits for the mark
            session.cur_key = backup          # and the engine moves meanwhile
            gate.set()
            self.assertTrue(wait_for(lambda: not session.auto_switching))
            switch.assert_not_called()
        session.stuck_on = stuck              # stuck on it once, but it plays the backup now
        with mock.patch.object(h, "_engine_stuck") as again, mock.patch.object(self.fastchannels, "mark_drm", return_value=True):
            self.assertTrue(h._mark_drm(stuck, session))
            session.drm_mark.join(5)
            again.assert_not_called()
            session.cur_key = stuck
            h._mark_drm(stuck, session)
            session.drm_mark.join(5)
            again.assert_called_once_with(session)

    def test_changed_transport_cannot_replace_another_sessions_slot(self):
        self.cfg["providers"][0]["max_streams"] = 2
        h, session, _ = self.changed_transport()
        self.cfg["channels"].append(channel(5, [("p9", "x")]))
        other = h.open("uuid-5", "ip", "ua")
        self.addCleanup(other.close)
        self.assertEqual((session.line_id, other.line_id), ("bridge", "bridge-2"))
        self.assertEqual(h._failover_plan(1)[2], [])

    def test_playing_engine_cannot_probe_another_bridge_at_the_provider_cap(self):
        self.cfg["providers"][0]["max_streams"] = 1
        h, _, _ = self.changed_transport()
        self.cfg["channels"][0]["streams"].append({"provider": "p9", "stream_id": "y"})
        urls = {"x": "http://second/x.m3u8", "y": "http://second/y.m3u8"}
        self.fastchannels._bridged["p9"] = self.fastchannels.BridgeRoutes(urls, dict.fromkeys(urls, "bridge-2"))
        self.assertEqual(h.backup_urls(1), [])

    def test_changed_transport_stops_if_a_retune_moved_the_line(self):
        h, session, _ = self.changed_transport(same_line=True, backup=True)

        def move_during_url(provider, line, sid):
            if sid == "x" and line["id"] == "bridge":
                routes = self.fastchannels._bridged["p9"]
                self.fastchannels._bridged["p9"] = self.fastchannels.BridgeRoutes(routes, {"x": "bridge-2"})
                h._move_line(session)
            return fake_stream_url(provider, line, sid)

        h._stream_url = move_during_url
        with mock.patch.object(h, "_health") as health:
            h._engine_stuck(session, charge=True)
            self.assertTrue(wait_for(lambda: not session.auto_switching))
        self.assertEqual((session.cur_key, session.line_id), (("p9", "x"), "bridge-2"))
        self.assertFalse(h._is_bad("p9", "x"))
        health.assert_not_called()

    def test_changed_transport_with_no_address_is_logged_and_tried_last(self):
        h, session, _ = self.changed_transport()
        h._stream_url = lambda p, l, sid: ""
        with self.assertLogs(hubmod.log, level="WARNING") as logs:
            h._engine_stuck(session, charge=True)
            self.assertTrue(wait_for(lambda: not session.auto_switching))
        self.assertIn("stream x has no address", "\n".join(logs.output))
        self.assertTrue(h._is_bad("p9", "x"))
        self.assertEqual(h.busy_lines("p9"), {"bridge"})

    def test_busy_replacement_bridge_allows_a_backup_without_blame(self):
        h, session, _ = self.changed_transport(backup=True)
        plan = h._failover_plan(1)
        other = h.open("uuid-1", "ip", "ua")   # takes the replacement line after the plan was made
        self.addCleanup(other.close)
        self.assertEqual(other.line_id, "bridge-2")
        with mock.patch.object(h, "_failover_plan", return_value=plan), mock.patch.object(h, "_health") as health:
            h._engine_stuck(session, charge=True)
            self.assertTrue(wait_for(lambda: not session.auto_switching))
        self.assertEqual(session.cur_key, ("p9", "y"))
        self.assertFalse(h._is_bad("p9", "x"))
        health.assert_called_once_with("switched", 1, ("p9", "x"), ("p9", "y"))

    def test_no_video_move_updates_the_bridge_engine_format(self):
        h, session, _ = self.changed_transport()
        self.assertTrue(h._move_line(session))
        self.assertEqual((session.line_id, session.url, session.fmt), ("bridge-2", "http://second/stream.ts", "ts"))
        self.assertEqual(h.busy_lines("p9"), {"bridge-2"})
        self.assertTrue(session.fresh)

    def test_no_video_move_can_change_transport_on_the_same_tuner(self):
        h, session, _ = self.changed_transport(same_line=True)
        self.assertTrue(h._move_line(session))
        self.assertEqual((session.line_id, session.fmt), ("bridge", "ts"))
        self.assertEqual(h._slots[("p9", "bridge")], [session])

    def test_direct_hls_session_rejects_a_changed_transport_and_keeps_its_slot(self):
        h, session, _ = self.changed_transport()
        session.hls_last_seen = time.time()
        h._engine_stuck(session)
        self.assertTrue(wait_for(lambda: not session.auto_switching))
        self.assertFalse(h._move_line(session))
        self.assertEqual((session.line_id, session.fmt), ("bridge", "hls"))
        self.assertEqual(h.busy_lines("p9"), {"bridge"})

    def test_failover_between_bridges_holds_destination_until_close(self):
        fc = self.cfg["providers"][0]
        fc["lines"].append(dict(fc["lines"][-1], id="bridge-2", server="http://second"))
        routes = self.fastchannels._bridged["p9"]
        self.fastchannels._bridged["p9"] = self.fastchannels.BridgeRoutes(routes, {"y": "bridge-2"})
        self.cfg["channels"].append(channel(5, [("p9", "x"), ("p9", "y")]))
        first = self.h.open("uuid-5", "ip", "ua")
        try:
            self.h.backup_streams(5)
            self.h._follow(first, next(r for r in self.h._refs if self.h._refs[r][1] == "bridge-2"))
            self.assertIn(("p9", "bridge-2"), first.extra_slots)
            self.assertIsNone(self.h.open("uuid-2", "ip", "ua"))
        finally:
            first.close()
        second = self.h.open("uuid-2", "ip", "ua")
        self.addCleanup(second.close)
        self.assertEqual(second.line_id, "bridge-2")

    def test_two_independent_bridge_lines(self):
        fc = self.cfg["providers"][0]
        fc["lines"].append(dict(fc["lines"][-1], id="bridge-2", server="http://second"))
        routes = self.fastchannels._bridged["p9"]
        self.fastchannels._bridged["p9"] = self.fastchannels.BridgeRoutes(routes, {"y": "bridge-2"})
        first = self.h.open("uuid-1", "ip", "ua")
        self.addCleanup(first.close)
        second = self.h.open("uuid-2", "ip", "ua")
        self.addCleanup(second.close)
        self.assertEqual((first.line_id, second.line_id), ("bridge", "bridge-2"))
        plain = self.h.open("uuid-4", "ip", "ua")
        self.addCleanup(plain.close)
        self.assertEqual([url for url, _ in self.h.backup_streams(4)], ["fake://p9/l1/a"])

    def test_a_running_engine_gets_the_bridge_address_of_a_stream_found_drm(self):
        import tempfile
        from unittest import mock
        fc, url = self.fastchannels, "http://bridge.local:8765/fc/s/a/playlist.m3u8"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(fc.catalog, "data_dir", return_value=tmp), \
                mock.patch.object(self.h, "_stream_url", side_effect=lambda p, l, sid: fc.bridged(p).get(sid) or "http://fc/plain/" + sid):
            fc.save_state("p9", {"bridge_spare": {"a": [url, "bridge"]}})
            s = self.h.open("uuid-3", "ip", "ua")     # its only stream
            self.addCleanup(s.close)
            self.assertEqual((s.line_id, self.h.backup_urls(3)), ("l1", ["http://fc/plain/a"]))
            self.assertTrue(fc.mark_drm(self.cfg["providers"][0], "a"))
            self.assertEqual(self.h.backup_urls(3), [url])
            s._watch("[hlsloop stream] this feed needs a DRM license; switching to stream 1 of 1 [ref %s]"
                     % sorted(hubmod.url_refs(url))[0])
            self.assertEqual((s.cur_key, s.extra_slots), (("p9", "a"), [("p9", "bridge")]))

    def test_bridged_channels_take_the_bridge_line_up_to_its_tune_count(self):
        s = self.h.open("uuid-1", "ip", "ua")
        self.assertEqual((s.provider_id, s.line_id), ("p9", "bridge"))
        self.assertIsNone(self.h.open("uuid-2", "ip", "ua"), "the bridge has one tune: no second one")
        t = self.h.open("uuid-3", "ip", "ua")
        self.assertEqual(t.line_id, "l1", "a plain FastChannels channel never takes the bridge line")
        s.close()
        u = self.h.open("uuid-2", "ip", "ua")
        self.assertEqual(u.line_id, "bridge")
        u.close()
        t.close()

    def test_a_bridged_backup_is_offered_on_the_bridge_line_only_while_it_has_a_free_tune(self):
        s = self.h.open("uuid-4", "ip", "ua")
        self.assertEqual(s.line_id, "l1")
        self.assertEqual([u for u, _ in self.h.backup_streams(4)], ["fake://p9/l1/a", "fake://p9/bridge/x"])
        t = self.h.open("uuid-1", "ip", "ua")          # takes the bridge's one tune
        self.assertEqual([u for u, _ in self.h.backup_streams(4)], ["fake://p9/l1/a"])
        t.close()
        s.close()

    def test_a_failover_onto_the_bridge_holds_its_tune(self):
        s = self.h.open("uuid-4", "ip", "ua")
        self.h.backup_streams(4)
        self.h._follow(s, next(r for r in self.h._refs if self.h._refs[r][1] == "bridge"))
        self.assertIn(("p9", "bridge"), s.extra_slots)
        self.assertIsNone(self.h.open("uuid-1", "ip", "ua"), "the failover holds the bridge's one tune")
        s.close()
        t = self.h.open("uuid-1", "ip", "ua")
        self.assertEqual(t.line_id, "bridge")
        t.close()

    def test_a_hand_switch_to_a_bridged_stream_moves_to_the_bridge_line(self):
        s = self.h.open("uuid-4", "ip", "ua")
        self.h.switch(4, 0, "p9", "x")
        self.assertEqual((s.provider_id, s.line_id, s.url), ("p9", "bridge", "fake://p9/bridge/x"))
        self.assertIsNone(self.h.open("uuid-1", "ip", "ua"))
        s.close()

    def test_switch_reserves_replacement_bridge_when_the_original_line_is_gone(self):
        self.cfg["channels"].append(channel(5, [("p9", "x"), ("p9", "y")]))
        h = hubmod.Hub(lambda: self.cfg)
        session = h.open("uuid-5", "ip", "ua")
        self.addCleanup(session.close)
        lines = self.cfg["providers"][0]["lines"]
        lines[-1] = dict(lines[-1], id="bridge-2", server="http://second")
        routes = {"x": "http://second/x.m3u8", "y": "http://second/y.m3u8"}
        self.fastchannels._bridged["p9"] = self.fastchannels.BridgeRoutes(routes, dict.fromkeys(routes, "bridge-2"))
        session.proc = object()
        held = []
        with mock.patch.object(session, "_kill", side_effect=lambda *a, **kw: held.append(h.busy_lines("p9"))):
            try:
                h.switch(5, 0, "p9", "y")
            finally:
                session.proc = None
        self.assertEqual(held, [{"bridge", "bridge-2"}])
        self.assertEqual((session.line_id, session.url), ("bridge-2", routes["y"]))
        self.assertEqual(h.busy_lines("p9"), {"bridge-2"})
        session.close()
        self.assertEqual(h.busy_lines("p9"), set())

    def test_a_full_bridge_frees_only_the_bridge_line_never_a_plain_watch(self):
        from unittest import mock
        s = self.h.open("uuid-1", "ip", "ua")                   # the bridge's one tune
        t = self.h.open("uuid-4", "ip", "ua")                   # stream a, on the plain line
        with mock.patch.object(self.h, "_evict_watch", return_value=False) as watch, \
                mock.patch.object(self.h, "_evict_hold", return_value=False) as held:
            self.assertIsNone(self.h.open("uuid-2", "ip", "ua"))
            self.assertEqual(watch.call_args.kwargs["lines"], {("p9", "bridge")})
            self.assertEqual(held.call_args.kwargs["lines"], {("p9", "bridge")})
            watch.reset_mock()
            self.cfg["providers"][0]["max_streams"] = 2  # the switch would give up the plain slot
            with self.assertRaises(ValueError):
                self.h.switch(4, 0, "p9", "x")
            self.assertEqual(watch.call_args.kwargs["lines"], {("p9", "bridge")})
        t.close()
        s.close()

    def test_evict_watch_leaves_a_watch_on_a_line_outside_lines(self):
        from app.hub import WatchSession
        w = WatchSession.__new__(WatchSession)
        w.claimed, w.closed = False, False
        w.stop = lambda *a: self.fail("a watch on the plain line must not be stopped")
        self.h._slots[("p9", "l1")] = [w]
        self.assertFalse(self.h._evict_watch({"p9"}, "x", object(), lines={("p9", "bridge")}))
        self.h._slots.pop(("p9", "l1"))

    def test_a_full_provider_cap_lets_a_tune_free_any_line_of_that_provider(self):
        self.cfg["providers"][0]["max_streams"] = 1
        s = self.h.open("uuid-3", "ip", "ua")                   # plain line l1: the provider's one stream
        self.assertEqual(self.h._usable_lines([(self.cfg["providers"][0], "x")]),
                         {("p9", "bridge"), ("p9", "l1")})       # the bridge is free, but the total is what is full
        s.close()
        self.assertEqual(self.h._usable_lines([(self.cfg["providers"][0], "x")]), {("p9", "bridge")})

    def test_without_a_bridge_line_every_channel_uses_the_plain_line_as_before(self):
        self.cfg["providers"][0]["lines"].pop()
        s, t = self.h.open("uuid-1", "ip", "ua"), self.h.open("uuid-3", "ip", "ua")
        self.assertEqual((s.line_id, t.line_id), ("l1", "l1"))
        s.close()
        t.close()


BRIDGE_URL = "http://192.168.1.60:8765/fc/hbomax/channel-x/playlist.m3u8"


def hls_config(streams, lines=(0, 0)):
    """An opted-in direct-HLS lineup config for the hub's HLS serving tests."""
    cfg = config([provider("fc", *lines, fmt="hls")], [channel(1, streams)], transcode="off")
    cfg["providers"][0]["type"] = "fastchannels"
    ch = cfg["channels"][0]
    ch["uuid"] = "uuid-1"
    ch["streams"] = [{"provider": "fc", "url": BRIDGE_URL, "format": "hls", "stream_id": s}
                     for _p, s in streams]
    cfg["lineups"] = [{"id": "drm", "name": "DRM", "guide": "xmltv", "direct_hls": True, "channels": [1]}]
    return cfg


class HlsServingTests(unittest.TestCase):
    """HLS serving sessions: per-instance store/state binding, any-instance serving, the idle
    reaper, and engine-death supervision."""

    def setUp(self):
        hubmod.RESTART_DELAY = 0.05

    def test_segstore_and_state_paths_are_per_instance(self):
        h, _ = make(config([provider("p1", 1)], [channel(1, [("p1", "a")])]))
        self.assertTrue(h.segstore_dir("u1").endswith(os.path.join("hlsseg", "u1")))
        self.assertTrue(h.segstore_dir("u1", 1).endswith(os.path.join("hlsseg", "u1~1")))
        self.assertNotEqual(h.segstore_dir("u1", 0), h.segstore_dir("u1", 1))
        self.assertTrue(h.loop_state_path(9).endswith(".json"))
        self.assertNotIn("~", os.path.basename(h.loop_state_path(9)))
        self.assertTrue(h.loop_state_path(9, 2).endswith("~2.json"))
        self.assertEqual(h.loop_state(424242, 0), {})   # nothing published for this channel:id

    def test_the_last_sessions_window_is_not_served(self):
        cfg = hls_config([("fc", "x")], lines=(0, 0))
        h, _ = make(cfg)
        self.addCleanup(h.shutdown)
        session, _ = h.hls_session("uuid-1", "ip", "ua")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "state.json")
        h.loop_state_path = lambda *a: path
        for age, served in ((5.0, False), (-0.5, True)):   # written before, then after the engine started
            with open(path, "w") as f:
                json.dump({"segs": [[7, 6.0]], "t": time.time() - (time.monotonic() - session.spawned_at) - age}, f)
            self.assertEqual(bool(h.loop_state(1, 0).get("segs")), served)

    def test_an_expired_store_and_old_devices_do_not_supply_a_clock(self):
        h, _ = make(hls_config([("fc", "x")], lines=(0, 0)))
        self.addCleanup(h.shutdown)
        h._hls_ads["expired"] = (time.monotonic() - 61, 0, "store", object())
        h._sweep_hls_idle()
        self.assertNotIn("expired", h._hls_ads)
        session, _ = h.hls_session("uuid-1", "ip", "ua")
        h._hls_ads["uuid-1"] = (time.monotonic() - 61, 0, "store", object())
        self.assertEqual(h.hls_timeline(session, {"store_id": "store"}).dates, {})
        session.hls_devices["old"] = time.time() - h.HLS_IDLE - 1
        h.hls_device(session, "now")
        self.assertEqual(set(session.hls_devices), {"now"})

    def test_cold_hls_retune_uses_wall_time_after_idle(self):
        h, _ = make(hls_config([("fc", "x")], lines=(0, 0)))
        self.addCleanup(h.shutdown)
        first, _ = h.hls_session("uuid-1", "ip", "ua")
        h.hls_timeline(first, {"store_id": "first"}).window([[10, 6]], dated=True)
        first.hls_last_seen -= h.HLS_IDLE + 1
        self.assertTrue(h._sweep_hls_idle())
        second, _ = h.hls_session("uuid-1", "ip", "ua")
        now = time.time()
        h.hls_timeline(second, {"store_id": "cold"}).window([[1000, 6]], dated=True)
        self.assertAlmostEqual(second.share.ads.dates[1000], now - 6, delta=1)
        self.assertNotIn(10, second.share.ads.windows)

    def test_normal_retune_keeps_the_window_the_engine_actually_resumed(self):
        h, _ = make(hls_config([("fc", "x")], lines=(0, 0)))
        self.addCleanup(h.shutdown)
        first, _ = h.hls_session("uuid-1", "ip", "ua")
        state = {"store_id": "warm", "t": 10}
        timeline = h.hls_timeline(first, state)
        from app import adbreaks
        from tests.test_admarks import picture, tables
        dates = timeline.window([[50, 4], [51, 4]], dated=True)
        timeline.sent(50, tables() + picture(100, more=adbreaks.admarks._sei("old", 2)))
        first.close()
        second, _ = h.hls_session("uuid-1", "ip", "ua")
        pending = h.hls_timeline(second, {})
        pending.sent(51, tables() + picture(104, more=adbreaks.admarks._sei("a", 2)))
        resumed = h.hls_timeline(second, state)
        self.assertIn(51, resumed.segments)
        self.assertEqual(resumed.window([[50, 4], [51, 4]], dated=True), dates)
        self.assertEqual([ad["start"] for ad in resumed.during(105, pts=True)], [100, 104])
        fresh = h.hls_timeline(second, {"store_id": "different", "t": 20})
        self.assertFalse(fresh.dates)
        self.assertIsNot(h.hls_timeline(second, state), fresh)
        self.assertIs(second.share.ads, fresh)

    def test_hls_store_restart_after_wall_clock_moves_back(self):
        h, _ = make(hls_config([("fc", "x")]))
        self.addCleanup(h.shutdown)
        session, _ = h.hls_session("uuid-1", "ip", "ua")
        legacy = {"store_id": "legacy", "t": 1000}
        old = {"store_id": "old", "t": 900, "store_mono": 10}
        original = h.hls_timeline(session, legacy)
        previous = h.hls_timeline(session, old)
        self.assertIsNot(previous, original)
        self.assertIs(session.share.ads, previous)
        fresh = h.hls_timeline(session, {"store_id": "new", "t": 800, "store_mono": 20})
        self.assertIsNot(fresh, previous)
        for late in (old, legacy):
            self.assertIsNot(h.hls_timeline(session, late), fresh)
            self.assertIs(session.share.ads, fresh)
        self.assertEqual(session.share.store_id, "new")

    def test_late_hls_reads_leave_the_closed_sessions_window_for_a_retune(self):
        h, _ = make(hls_config([("fc", "x")]))
        self.addCleanup(h.shutdown)
        first, _ = h.hls_session("uuid-1", "ip", "ua")
        timeline = h.hls_timeline(first, {"store_id": "warm", "t": 10})
        timeline.window([[50, 4]], dated=True)
        date = timeline.dates[50]
        first.close()
        saved = h._hls_ads["uuid-1"]

        other = h.hls_timeline(first, {"store_id": "other", "t": 20})
        self.assertFalse(other.dates)
        other.window([[60, 4]], dated=True)
        self.assertIs(h.hls_timeline(first, {"store_id": "warm", "t": 30}), timeline)
        self.assertEqual((first.share.store_id, first.share.store_at), ("warm", 10))
        self.assertIs(h._hls_ads["uuid-1"], saved)

        second, _ = h.hls_session("uuid-1", "ip", "ua")
        resumed = h.hls_timeline(second, {"store_id": "warm", "t": 40})
        self.assertEqual(resumed.dates, {50: date})
        self.assertNotIn("uuid-1", h._hls_ads)

    def test_restart_rejects_another_store_instance(self):
        h, _ = make(hls_config([("fc", "x")], lines=(0, 0)))
        self.addCleanup(h.shutdown)
        h._hls_died = {"uuid-1": (1, time.monotonic(), ("fc", "x"))}
        h._hls_ads["uuid-1"] = (time.monotonic(), 1, "store", object())
        session, _ = h.hls_session("uuid-1", "ip", "ua")
        self.assertEqual(session.instance, 0)
        self.assertEqual(h.hls_timeline(session, {"store_id": "store"}).dates, {})

    def test_the_tune_after_an_engine_died_goes_on_where_it_was(self):
        h, _ = make(hls_config([("fc", "x"), ("fc", "y")], lines=(0, 0)))
        self.addCleanup(h.shutdown)
        envs, real = [], hubmod.subprocess.Popen
        with mock.patch.object(hubmod.subprocess, "Popen", lambda cmd, **kw: envs.append(kw["env"]) or real(cmd, **kw)):
            first, _ = h.hls_session("uuid-1", "ip", "ua")
            from app import adbreaks
            from tests.test_admarks import picture, tables
            dates = h.hls_timeline(first, {"store_id": "warm"}).dates_for([[10, 5]])
            first.share.ads.sent(10, tables() + picture(2, more=adbreaks.admarks._sei("a", 4)))
            first.proc.kill()
            self.assertTrue(wait_for(lambda: first.closed, 5))
            self.assertTrue(wait_for(lambda: h.hls_session("uuid-1", "ip", "ua")[0], 5))   # after the wait of 1 s
            second, _ = h.hls_session("uuid-1", "ip", "ua")
            h.hls_timeline(second, {"store_id": "warm"}).dates_for([[11, 6]])
            self.assertEqual(second.share.ads.during(1, second.share.ads.dates[10] + 1),
                             [{"start": 0, "end": 4, "by": "source"}])
            self.assertEqual(second.share.ads.dates[11], second.share.ads.dates[10] + 5)
            self.assertEqual(second.share.ads.dates_for([[10, 5]]), dates)
            second.share.ads.dates_for([[10, 5], [11, 6]])
            self.assertEqual(second.share.ads.dates[11], second.share.ads.dates[10] + 5)
            second.cur_key = ("fc", "y")   # switched by hand: the next tune plays x again, not from y's place
            second.proc.kill()
            self.assertTrue(wait_for(lambda: second.closed, 5))
            self.assertTrue(wait_for(lambda: h.hls_session("uuid-1", "ip", "ua")[0], 8))
        self.assertEqual([(e.get("COAX_RESTART"), e.get("COAX_NEWSTREAM")) for e in envs],
                         [(None, None), ("1", None), ("1", "1")])

    def test_a_session_is_found_only_once_it_knows_it_goes_on_after_a_death(self):
        # Another request that finds it starts its engine: without this that engine began as if nobody was watching.
        h, _ = make(hls_config([("fc", "x")], lines=(0, 0)))
        self.addCleanup(h.shutdown)
        first, _ = h.hls_session("uuid-1", "ip", "ua")
        first.proc.kill()
        self.assertTrue(wait_for(lambda: first.closed, 5))
        found = []

        def record(session, name, value):
            object.__setattr__(session, name, value)
            if name == "hls_last_seen" and value is not None and session is not first:
                found.append(session.spawns)
        with mock.patch.object(type(first), "__setattr__", record):
            self.assertTrue(wait_for(lambda: h.hls_session("uuid-1", "ip", "ua")[0], 5))
        self.assertEqual(found[0], 1)

    def test_a_death_is_gone_on_from_once(self):
        # x died and was tuned again, a Switch played y, the session was stopped: x is not y's stream going on.
        h, _ = make(hls_config([("fc", "x"), ("fc", "y")], lines=(0, 0)))
        self.addCleanup(h.shutdown)
        first, _ = h.hls_session("uuid-1", "ip", "ua")
        from app import adbreaks
        from tests.test_admarks import picture, tables
        h.hls_timeline(first, {"store_id": "warm"}).window([[10, 5]])
        first.share.ads.sent(10, tables() + picture(100, more=adbreaks.admarks._sei("a", 4)))
        first.proc.kill()
        self.assertTrue(wait_for(lambda: first.closed, 5))
        self.assertTrue(wait_for(lambda: h.hls_session("uuid-1", "ip", "ua")[0], 5))
        second, _ = h.hls_session("uuid-1", "ip", "ua")
        self.assertEqual(h.hls_timeline(second, {"store_id": "warm"}).during(101, pts=True), [{"start": 100, "end": 104, "by": "source"}])
        second.cur_key = ("fc", "y")
        second.close()
        envs, real = [], hubmod.subprocess.Popen
        with mock.patch.object(hubmod.subprocess, "Popen", lambda cmd, **kw: envs.append(kw["env"]) or real(cmd, **kw)):
            self.assertTrue(wait_for(lambda: h.hls_session("uuid-1", "ip", "ua")[0], 5))
        self.assertEqual([e.get("COAX_RESTART") for e in envs], [None])

    def test_any_instance_can_serve_hls(self):
        # A TS viewer already holds instance 0 on a free second line: the HLS tune lands on
        # instance 1 and must serve (per-instance store), not report the stream limit.
        cfg = hls_config([("fc", "x")], lines=(0, 0))
        h, _ = make(cfg)
        ts_viewer = h.open("uuid-1", "ip", "ua")          # instance 0, line l1
        session, full = h.hls_session("uuid-1", "ip", "ua")
        self.assertFalse(full)
        self.assertIsNotNone(session)
        self.assertEqual(session.instance, 1)
        self.assertTrue(wait_for(lambda: session.proc is not None, 5))
        self.assertTrue(h.segstore_dir("uuid-1", session.instance).endswith("uuid-1~1"))
        # The serving session is reused, not re-tuned.
        again, _ = h.hls_session("uuid-1", "ip", "ua")
        self.assertIs(again, session)
        session.close()
        ts_viewer.close()

    def test_only_the_hls_serving_session_runs_in_store_mode(self):
        # The same channel tuned as MPEG-TS (another lineup, HDHomeRun, Xtream) must get a remuxer:
        # store mode writes no MPEG-TS at all.
        cfg = hls_config([("fc", "x")], lines=(0, 0))
        h, _ = make(cfg)
        real, envs = hubmod.subprocess.Popen, []

        def spy(cmd, **kw):
            envs.append(kw["env"])
            return real(cmd, **kw)
        hubmod.subprocess.Popen = spy
        try:
            ts_viewer = h.open("uuid-1", "ip", "ua")
            ts_viewer.proc = ts_viewer._spawn()
            session, _ = h.hls_session("uuid-1", "ip", "ua")
            self.assertTrue(wait_for(lambda: len(envs) == 2, 5))
        finally:
            hubmod.subprocess.Popen = real
        self.assertNotIn("COAX_HLS_SERVE", envs[0])
        self.assertNotIn("COAX_SEGSTORE", envs[0])
        self.assertEqual(envs[1].get("COAX_HLS_SERVE"), "1")
        self.assertTrue(envs[1]["COAX_SEGSTORE"].endswith("uuid-1~1"))
        session.close()
        ts_viewer.close()

    def test_ts_engine_tune_is_not_lent_to_hls_serving(self):
        # The HLS main is blocked, so tune takes the TS backup: its engine (tsloop) writes no
        # store, so HLS serving must refuse it instead of 503-ing on its variant forever. The
        # backup is an xtream TS stream (a fastchannels stream always resolves to the HLS
        # engine, so it cannot exercise the tsloop path).
        cfg = hls_config([("fc", "x")], lines=(0,))
        cfg["providers"].append(provider("xt", 0, fmt="ts"))
        cfg["channels"][0]["streams"].append({"provider": "xt", "stream_id": "y", "format": "ts",
                                              "url": "http://panel/live/2.ts"})

        class Health:
            def is_blocked(self, _ch, key):
                return key[1] == "x"

            def rank(self, *a):
                return (0, 0.0)
        h, _ = make(cfg)
        h.health = Health()
        session, full = h.hls_session("uuid-1", "ip", "ua")
        self.assertIsNone(session)
        self.assertFalse(full)                            # unavailable, not the stream limit
        self.assertEqual(h.status(), [])                  # the TS tune was handed back

    def test_engine_death_closes_the_serving_session(self):
        cfg = hls_config([("fc", "x")], lines=(0,))
        # HLS leaves stdout unread. One packet per tick fits even a 4 KiB pipe until exit.
        h, eng = make(cfg, "--rate", str(188 * 50), "--exit-after", "0.3")
        session, _ = h.hls_session("uuid-1", "ip", "ua")
        self.assertIsNotNone(session)
        self.assertTrue(wait_for(lambda: session.proc is not None, 5))
        # The watcher notices the exit and closes the session: slot freed for a re-tune.
        self.assertTrue(wait_for(lambda: session.closed, 10))
        self.assertTrue(wait_for(lambda: h.status() == []))   # freed once the engine is dead, just after closed is set
        self.assertEqual(sum(l["used"] for l in h.line_status()), 0)

    def test_a_hand_switch_restarts_the_engine_of_a_serving_session(self):
        # No copy loop reads an HLS-serving session, so nothing restarted the engine Switch killed: the watcher
        # closed the session, charged the stream switched to with a death, and the next fetch undid the switch.
        cfg = hls_config([("fc", "x"), ("fc", "y")], lines=(0,))
        h, _ = make(cfg)
        problems = []
        h._health = lambda *a: problems.append(a)
        session, _ = h.hls_session("uuid-1", "ip", "ua")
        self.assertTrue(wait_for(lambda: session.proc is not None, 5))
        first = session.proc
        self.assertTrue(h.switch(1, session.instance, "fc", "y"))
        self.assertTrue(wait_for(lambda: session.proc not in (None, first), 5))
        self.assertTrue(first.stdout.closed)
        self.assertFalse(session.closed)
        self.assertEqual((session.cur_key, session.spawns), (("fc", "y"), 2))
        self.assertEqual([p for p in problems if p[0] == "problem"], [])
        again, _ = h.hls_session("uuid-1", "ip", "ua")
        self.assertIs(again, session)
        session.close()

    def test_reaper_sweeps_idle_without_any_hls_request(self):
        cfg = hls_config([("fc", "x")], lines=(0,))
        h, _ = make(cfg)
        session, _ = h.hls_session("uuid-1", "ip", "ua")
        self.assertIsNotNone(session)
        session.hls_last_seen = time.time() - h.HLS_IDLE - 1
        h._sweep_hls_idle()
        self.assertTrue(session.closed)
        # The reaper thread itself starts lazily and stops with the Hub.
        self.assertIsNotNone(getattr(h, "_hls_reaper", None))
        h.shutdown()
        h._hls_reaper.join(5)
        self.assertFalse(h._hls_reaper.is_alive())
