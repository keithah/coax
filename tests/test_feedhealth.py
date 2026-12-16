"""Feed health: block bad streams, only checked streams become main, never rubber-band, bell X / Clear all."""

import copy
import tempfile
import unittest
from unittest import mock

from app import feedhealth as fh

H = fh.HOUR


class Store:
    def __init__(self, cfg):
        self.cfg = cfg

    def get(self):
        return self.cfg

    def update(self, mutate):
        c = copy.deepcopy(self.cfg)
        r = mutate(c)
        self.cfg = c
        return r


def ids(store):
    return [s["stream_id"] for s in store.cfg["channels"][0]["streams"]]


def K(s):
    return ("p1", s)


class FeedHealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, *sids):
        st = Store({"channels": [{"id": 5, "name": "Bravo", "streams": [{"provider": "p1", "stream_id": s} for s in sids]}]})
        return st, fh.FeedHealth(st, self.tmp.name)

    def test_desync_backup_blocked_24h_and_moved_last(self):
        st, h = self.make("main", "b2", "b3")
        h.problem(5, K("b3"), "desync", "12 seconds ahead of its picture", now=1000)
        self.assertEqual(ids(st), ["main", "b2", "b3"])
        self.assertEqual(h.blocked_until(5, K("b3"), now=1000), 1000 + fh.DAY)
        self.assertIn("24 hours", h.list()["items"][0]["text"])

    def test_bad_main_hands_over_to_checked_backup(self):
        st, h = self.make("main", "b2", "b3")
        h.good(5, K("b3"), 60, now=500)
        h.problem(5, K("main"), "placeholder", now=1000)
        self.assertEqual(ids(st), ["b3", "b2", "main"])
        self.assertEqual(h.list()["items"][0]["kind"], "promoted")

    def test_sync_checked_stream_can_take_over(self):
        st, h = self.make("main", "b2")
        h.verified(5, K("b2"), now=900)
        h.problem(5, K("main"), "placeholder", now=1000)
        self.assertEqual(ids(st), ["b2", "main"])

    def test_unchecked_stream_never_becomes_main(self):
        st, h = self.make("main", "b2", "b3")
        h.problem(5, K("main"), "placeholder", now=1000)
        self.assertEqual(ids(st), ["main", "b2", "b3"])     # nothing checked: order kept
        self.assertTrue(h.is_blocked(5, K("main"), now=1000))  # but main is skipped when tuning
        self.assertEqual(h.list()["items"][0]["kind"], "blocked")

    def test_one_dead_switch_does_not_block(self):
        st, h = self.make("main", "b2")
        h.good(5, K("b2"), 30, now=500)
        h.problem(5, K("main"), "dead", now=1000)
        h.switched(5, K("main"), K("b2"), now=1030)
        self.assertEqual(ids(st), ["b2", "main"])          # stable backup moves up, main is not blocked
        self.assertFalse(h.is_blocked(5, K("main"), now=1030))

    def test_dead_three_times_in_six_hours_blocks(self):
        st, h = self.make("main", "b2")
        h.good(5, K("b2"), 30, now=500)
        for i in range(3):
            t = 1000 + i * H
            h.problem(5, K("main"), "dead", now=t)
            h.switched(5, K("main"), K("b2"), now=t + 30)
        self.assertTrue(h.is_blocked(5, K("main"), now=1000 + 2 * H + 30))
        self.assertEqual(ids(st), ["b2", "main"])

    def test_no_rubber_band_when_block_ends(self):
        st, h = self.make("main", "b2")
        h.good(5, K("b2"), 30, now=500)
        h.problem(5, K("main"), "placeholder", now=1000)
        self.assertEqual(ids(st), ["b2", "main"])
        later = 1000 + 13 * H
        self.assertFalse(h.is_blocked(5, K("main"), now=later))
        h.good(5, K("main"), 500, now=later)
        self.assertEqual(ids(st), ["b2", "main"])

    def test_absorbed_problems_ignored(self):
        st, h = self.make("main", "b2")
        for i, kind in enumerate(("stall", "keepalive", "avsplit", "stall")):
            h.problem(5, K("main"), kind, now=1000 + i * 600)
        self.assertEqual(ids(st), ["main", "b2"])
        self.assertFalse(h.is_blocked(5, K("main"), now=4000))

    def test_hub_restarts_alone_never_block(self):
        # Freezes come from the hub's own retunes, which also happen when every stream is down.
        st, h = self.make("main", "b2")
        h.good(5, K("b2"), 30, now=500)
        for i in range(3):
            h.problem(5, K("main"), "frozen", now=1000 + i * 600)
        self.assertEqual(ids(st), ["main", "b2"])
        self.assertFalse(h.is_blocked(5, K("main"), now=3000))

    def test_repeat_offender_block_grows(self):
        st, h = self.make("main", "b2")
        h.problem(5, K("b2"), "placeholder", now=1000)
        self.assertEqual(h.blocked_until(5, K("b2"), now=1000), 1000 + 12 * H)
        t = 1000 + 13 * H
        h.problem(5, K("b2"), "placeholder", now=t)
        self.assertEqual(h.blocked_until(5, K("b2"), now=t), t + fh.DAY)

    def test_single_stream_channel_untouched(self):
        st, h = self.make("main")
        h.problem(5, K("main"), "desync", now=1000)
        self.assertFalse(h.is_blocked(5, K("main"), now=1000))
        self.assertEqual(h.list()["items"], [])

    def test_undo_restores_order_and_lifts_block(self):
        st, h = self.make("main", "b2")
        h.good(5, K("b2"), 30, now=500)
        h.problem(5, K("main"), "placeholder", now=1000)
        h.undo(h.list()["items"][0]["id"])
        self.assertEqual(ids(st), ["main", "b2"])
        self.assertFalse(h.is_blocked(5, K("main")))

    def test_undoing_an_old_note_does_not_lift_a_fresh_block(self):
        # Round 47: undo caps only the block its note created; a later block on the same
        # stream (and its strikes) survives undoing the older note.
        st, h = self.make("main", "b2")
        h.problem(5, K("main"), "placeholder", now=1000)
        rec = h.feeds[h._k(5, K("main"))]
        rec["blocks"] = [[1000, 1000, "placeholder"]]   # the first block has since expired
        h.problem(5, K("main"), "placeholder", now=2000)
        self.assertTrue(h.is_blocked(5, K("main"), now=2000))
        items = h.list()["items"]
        with mock.patch("time.time", return_value=2000):
            h.undo(items[1]["id"])   # the older note
            self.assertTrue(h.is_blocked(5, K("main"), now=2000))
            items = h.list()["items"]
            h.undo(items[0]["id"])   # the note that created the live block
        self.assertFalse(h.is_blocked(5, K("main"), now=2000))

    def test_block_with_duplicate_refs_never_deletes_or_merges_copies(self):
        # Round 47: a legacy stored duplicate pair survives a block untouched (count and flags).
        st, h = self.make("main", "b2")
        st.cfg["channels"][0]["streams"].append({"provider": "p1", "stream_id": "main", "disabled": True})
        h.problem(5, K("main"), "placeholder", now=1000)
        streams = st.cfg["channels"][0]["streams"]
        self.assertEqual([(s["stream_id"], bool(s.get("disabled"))) for s in streams],
                         [("main", False), ("b2", False), ("main", True)])
        self.assertTrue(h.is_blocked(5, K("main"), now=1000))

    def test_dismiss_and_clear(self):
        st, h = self.make("main", "b2", "b3")
        h.problem(5, K("b2"), "placeholder", now=1000)
        h.problem(5, K("b3"), "desync", now=1100)
        items = h.list()["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(len(h.dismiss(items[0]["id"])["items"]), 1)
        with self.assertRaises(KeyError):
            h.dismiss("nope")
        self.assertEqual(h.clear()["items"], [])
        self.assertEqual(fh.FeedHealth(st, self.tmp.name).list()["items"], [])

    def test_state_persists(self):
        st, h = self.make("main", "b2")
        h.problem(5, K("b2"), "desync", now=1000)
        h.verified(5, K("main"), now=1000)
        h2 = fh.FeedHealth(st, self.tmp.name)
        self.assertTrue(h2.is_blocked(5, K("b2"), now=1000))
        self.assertTrue(h2._proven(5, K("main"), 1000))


class DrmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_drm_blocks_at_once_and_unblock_clears_a_fastchannels_mark(self):
        from unittest import mock
        st = Store({"providers": [{"id": "p1", "type": "fastchannels"}],
                    "channels": [{"id": 5, "name": "ESPN", "streams": [{"provider": "p1", "stream_id": s} for s in ("a", "b")]}]})
        h = fh.FeedHealth(st, self.tmp.name)
        h.problem(5, K("a"), "drm", now=1000)
        self.assertEqual(h.blocked_until(5, K("a"), now=1000), 1000 + fh.BLOCKS[0])
        self.assertEqual(ids(st), ["a", "b"])                # an FC main stays first; tuning skips it while blocked
        with mock.patch("app.providers.fastchannels.unmark_drm") as unmark:
            self.assertTrue(h.unblock(5, K("a"), now=1001))
        unmark.assert_called_once()
        self.assertEqual(unmark.call_args[0][1], "a")


class TroublePromoteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, *sids):
        st = Store({"channels": [{"id": 5, "name": "Bravo", "streams": [{"provider": "p1", "stream_id": s} for s in sids]}]})
        return st, fh.FeedHealth(st, self.tmp.name)

    def test_trouble_then_checked_stream_becomes_main_and_stays(self):
        st, h = self.make("main", "b2", "b3")
        h.verified(5, K("b2"), now=990)                    # pre-switch check passed
        h.problem(5, K("main"), "dead", now=1000)
        h.switched(5, K("main"), K("b2"), now=1010)
        self.assertEqual(ids(st), ["b2", "main", "b3"])
        self.assertEqual(h.list()["items"][0]["kind"], "promoted")
        self.assertFalse(h.is_blocked(5, K("main"), now=1010))
        h.good(5, K("main"), 500, now=5000)               # main fine again later: no rubber band
        self.assertEqual(ids(st), ["b2", "main", "b3"])

    def test_unchecked_stream_promoted_once_it_plays_clean(self):
        st, h = self.make("main", "b2")
        h.problem(5, K("main"), "dead", now=1000)
        h.switched(5, K("main"), K("b2"), now=1010)
        self.assertEqual(ids(st), ["main", "b2"])
        h.good(5, K("b2"), 10, now=1610)
        self.assertEqual(ids(st), ["b2", "main"])

    def test_switch_without_trouble_changes_nothing(self):
        st, h = self.make("main", "b2")
        h.verified(5, K("b2"), now=990)
        h.switched(5, K("main"), K("b2"), now=1000)
        self.assertEqual(ids(st), ["main", "b2"])

    def test_backup_trouble_moves_good_backup_ahead(self):
        st, h = self.make("main", "b2", "b3")
        h.verified(5, K("b3"), now=990)
        h.problem(5, K("b2"), "dead", now=1000)
        h.switched(5, K("b2"), K("b3"), now=1010)
        self.assertEqual(ids(st), ["main", "b3", "b2"])
        self.assertEqual(h.list()["items"][0]["kind"], "reordered")

    def test_pending_expires_after_an_hour(self):
        st, h = self.make("main", "b2")
        h.problem(5, K("main"), "dead", now=1000)
        h.switched(5, K("main"), K("b2"), now=1010)
        h.good(5, K("b2"), 10, now=1010 + 2 * H)
        self.assertEqual(ids(st), ["main", "b2"])


class RankTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_rank_orders_least_bad_first_and_desync_last(self):
        st = Store({"channels": [{"id": 5, "name": "B", "streams": [{"provider": "p1", "stream_id": s} for s in ("a", "b", "c", "d")]}]})
        h = fh.FeedHealth(st, self.tmp.name)
        now = 100000
        h.problem(5, K("a"), "frozen", now=now - 100)
        h.good(5, K("b"), 60, now=now - 100)
        h.feeds.setdefault("5|p1|c", {"ev": [[now - 100, "desync"]], "good": [], "blocks": []})
        order = sorted("abcd", key=lambda x: h.rank(5, K(x), now=now))
        self.assertEqual(order[0], "b")          # proven clean
        self.assertEqual(order[-1], "c")         # sound off its picture is the worst
        self.assertLess(order.index("d"), order.index("a"))   # untested above a frozen one


class WordingAndUndoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, *sids):
        st = Store({"providers": [{"id": "p1", "name": "Provider A"}],
                    "channels": [{"id": 5, "name": "Bravo", "streams": [{"provider": "p1", "stream_id": s} for s in sids]}]})
        return st, fh.FeedHealth(st, self.tmp.name)

    def test_messages_use_provider_name_and_plain_english(self):
        st, h = self.make("main", "b2", "b3")
        h.problem(5, K("b3"), "desync", "11.6 seconds ahead of its picture", now=1000)
        t = h.list()["items"][0]["text"]
        self.assertEqual(t, "Blocked stream b3 (Provider A) for 24 hours because its audio was 11.6 seconds ahead of the video.")
        h.verified(5, K("b2"), now=1100)
        h.problem(5, K("main"), "dead", now=1200)
        h.switched(5, K("main"), K("b2"), now=1210)
        t = h.list()["items"][0]["text"]
        self.assertIn("Stream b2 (Provider A) is now the main stream.", t)
        self.assertIn("until another problem occurs", t)
        self.assertNotIn("p1", t)

    def test_undo_refuses_when_streams_changed(self):
        st, h = self.make("main", "b2")
        h.good(5, K("b2"), 30, now=500)
        h.problem(5, K("main"), "placeholder", now=1000)
        st.cfg["channels"][0]["streams"].append({"provider": "p1", "stream_id": "new"})
        with self.assertRaises(ValueError):
            h.undo(h.list()["items"][0]["id"])
        self.assertFalse(h.list()["items"][0]["undone"])


class UnblockTest(unittest.TestCase):
    def test_unblock_lifts_the_block(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        class Store:
            def __init__(self):
                self.cfg = {"channels": [{"id": 5, "streams": [{"provider": "p", "stream_id": "a"}, {"provider": "p", "stream_id": "b"}]}]}

            def get(self):
                return self.cfg

            def update(self, mutate):
                return mutate(self.cfg)
        h = fh.FeedHealth(Store(), tmp.name)
        h.problem(5, ("p", "a"), "placeholder", now=1000)
        self.assertEqual(h.block_info(5, ("p", "a"), now=1001)["kind"], "placeholder")
        self.assertTrue(h.unblock(5, ("p", "a"), now=1002))
        self.assertIsNone(h.block_info(5, ("p", "a"), now=1003))
        self.assertFalse(h.unblock(5, ("p", "a"), now=1004))


class DisabledStreamHealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_disabled_stream_never_becomes_main_and_lone_stream_is_not_blocked(self):
        st = Store({"channels": [{"id": 5, "name": "Bravo", "streams": [
            {"provider": "p1", "stream_id": "main"}, {"provider": "p1", "stream_id": "off", "disabled": True},
            {"provider": "p1", "stream_id": "b3"}]}]})
        h = fh.FeedHealth(st, self.tmp.name)
        h.good(5, K("off"), 600, now=400)
        h.good(5, K("b3"), 60, now=500)
        h.problem(5, K("main"), "placeholder", now=1000)
        self.assertEqual(ids(st), ["b3", "off", "main"])   # the disabled stream keeps its place
        one = Store({"channels": [{"id": 6, "name": "Solo", "streams": [
            {"provider": "p1", "stream_id": "only"}, {"provider": "p1", "stream_id": "off", "disabled": True}]}]})
        h2 = fh.FeedHealth(one, self.tmp.name)
        h2.problem(6, K("only"), "placeholder", now=1000)
        self.assertFalse(h2.is_blocked(6, K("only"), now=1000))

    def test_disabled_first_stream_stays_put_and_is_not_announced(self):
        st = Store({"channels": [{"id": 7, "name": "Ch", "streams": [
            {"provider": "p1", "stream_id": "off", "disabled": True}, {"provider": "p1", "stream_id": "main"},
            {"provider": "p1", "stream_id": "b2"}]}]})
        h = fh.FeedHealth(st, self.tmp.name)
        h.problem(7, K("b2"), "placeholder", now=1000)
        self.assertEqual(ids(st), ["off", "main", "b2"])
        self.assertEqual(h.list()["items"][0]["kind"], "blocked")


class FcFirstTests(unittest.TestCase):
    """FastChannels streams have unlimited slots: an FC main stream may be paused, never moved down."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, streams, types=None):
        types = types or {"fc": "fastchannels", "ip": "xtream"}
        st = Store({"providers": [{"id": p, "name": p.upper(), "type": t} for p, t in types.items()],
                    "channels": [{"id": 5, "name": "Bravo",
                                  "streams": [{"provider": p, "stream_id": s} for p, s in streams]}]})
        self.n = getattr(self, "n", 0) + 1                 # each FeedHealth gets its own state files
        return st, fh.FeedHealth(st, "%s/%d" % (self.tmp.name, self.n))

    @staticmethod
    def order(st):
        return [(s["provider"], s["stream_id"]) for s in st.cfg["channels"][0]["streams"]]

    def kill3(self, h, old, new, start=1000):
        for i in range(3):
            t = start + i * H
            h.problem(5, old, "dead", now=t)
            h.switched(5, old, new, now=t + 30)
        return start + 2 * H + 30

    def test_fc_main_key(self):
        st, h = self.make([("fc", "1"), ("ip", "2")])
        self.assertEqual(h._fc_main(st.cfg, 5), ("fc", "1"))
        st2, h2 = self.make([("ip", "2"), ("fc", "1")])
        self.assertIsNone(h2._fc_main(st2.cfg, 5))
        st3, h3 = self.make([("fc", "1"), ("ip", "2")])
        st3.cfg["channels"][0]["streams"][0]["disabled"] = True
        self.assertIsNone(h3._fc_main(st3.cfg, 5))

    def test_blocked_fc_main_keeps_order(self):
        st, h = self.make([("fc", "1"), ("ip", "2")])
        h.good(5, ("ip", "2"), 30, now=500)                 # IPTV backup proven
        t = self.kill3(h, ("fc", "1"), ("ip", "2"))
        self.assertEqual(self.order(st), [("fc", "1"), ("ip", "2")])
        self.assertTrue(h.is_blocked(5, ("fc", "1"), now=t))
        note = h.list()["items"][0]
        self.assertIn("is paused until", note["text"])
        self.assertIn("the backup plays meanwhile", note["text"])
        self.assertNotIn("is now the main stream", note["text"])
        self.assertTrue(note["text"].startswith("Stream 1 (FC) is paused until"))
        self.assertIn(" because it stopped working 3 times in 6 hours while another stream was working; the backup "
                      "plays meanwhile. coax goes back to it after that.", note["text"])
        self.assertEqual(note["kind"], "blocked")
        # Undo still lifts the block (the order never changed)
        h.undo(note["id"])
        self.assertEqual(self.order(st), [("fc", "1"), ("ip", "2")])
        self.assertFalse(h.is_blocked(5, ("fc", "1")))

    def test_no_promotion_over_fc_main(self):
        st, h = self.make([("fc", "1"), ("ip", "2")])
        h.problem(5, ("fc", "1"), "dead", now=1000)
        h.switched(5, ("fc", "1"), ("ip", "2"), now=1010)
        h.good(5, ("ip", "2"), 10, now=1610)                # IPTV proven: still no promotion
        self.assertEqual(self.order(st), [("fc", "1"), ("ip", "2")])
        self.assertEqual(h.list()["items"], [])

    def test_fc_main_stays_first_when_a_backup_is_blocked_too(self):
        st, h = self.make([("fc", "1"), ("ip", "2"), ("ip", "3")])
        h.good(5, ("ip", "3"), 30, now=500)
        h.problem(5, ("fc", "1"), "placeholder", now=1000)
        h.problem(5, ("ip", "2"), "placeholder", now=1100)
        self.assertEqual(self.order(st), [("fc", "1"), ("ip", "3"), ("ip", "2")])

    def test_iptv_main_unchanged_behavior(self):
        st, h = self.make([("ip", "1"), ("ip", "2")])
        h.good(5, ("ip", "2"), 30, now=500)
        t = self.kill3(h, ("ip", "1"), ("ip", "2"))
        self.assertTrue(h.is_blocked(5, ("ip", "1"), now=t))
        self.assertEqual(self.order(st), [("ip", "2"), ("ip", "1")])
        st2, h2 = self.make([("ip", "1"), ("ip", "2"), ("fc", "3")])
        h2.good(5, ("ip", "2"), 30, now=500)
        h2.problem(5, ("ip", "1"), "placeholder", now=1000)
        self.assertEqual(self.order(st2), [("ip", "2"), ("fc", "3"), ("ip", "1")])
        self.assertIn("Stream 2 (IP) is now the main stream.", h2.list()["items"][0]["text"])

    def test_fc_first_after_block_expires(self):
        from app import hub as hubmod
        st, h = self.make([("fc", "1"), ("ip", "2")])
        h.good(5, ("ip", "2"), 30, now=500)
        h.problem(5, ("fc", "1"), "placeholder", now=1000)
        hub = hubmod.Hub(lambda: st.cfg)
        hub.health = h
        chan = st.cfg["channels"][0]
        providers = hub._providers(st.cfg)

        def first(now):
            orig = h.is_blocked
            h.is_blocked = lambda ch, key, _now=None: orig(ch, key, now)
            try:
                cands = sorted(hub._candidates(chan, providers), key=lambda sp: hub._blocked(5, sp))
            finally:
                h.is_blocked = orig
            return (cands[0][1]["id"], cands[0][0]["stream_id"])
        self.assertEqual(first(1001), ("ip", "2"))           # paused: IPTV plays meanwhile
        self.assertEqual(first(1000 + 13 * H), ("fc", "1"))  # block over: FC first again


def _with_providers(self, *sids):
    """The same rules with a real providers list: one provider, so the priority rule never applies."""
    st = Store({"providers": [{"id": "p1", "name": "P1", "type": "xtream"}],
                "channels": [{"id": 5, "name": "Bravo", "streams": [{"provider": "p1", "stream_id": s} for s in sids]}]})
    return st, fh.FeedHealth(st, self.tmp.name)


class FeedHealthWithProvidersTest(FeedHealthTest):
    make = _with_providers


class TroublePromoteWithProvidersTest(TroublePromoteTest):
    make = _with_providers


class TopProviderMainTests(unittest.TestCase):
    """A main stream from the highest-priority provider (first on the Providers page) is never moved below a stream
    from a lower-priority provider; a stream of its own provider may still take over."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, streams, providers=("a", "b")):
        st = Store({"providers": [{"id": p, "name": p.upper(), "type": "xtream"} for p in providers],
                    "channels": [{"id": 5, "name": "Bravo",
                                  "streams": [{"provider": p, "stream_id": s} for p, s in streams]}]})
        self.n = getattr(self, "n", 0) + 1
        return st, fh.FeedHealth(st, "%s/%d" % (self.tmp.name, self.n))

    order = staticmethod(FcFirstTests.order)

    def test_placeholder_on_top_main_pauses_it_in_place(self):
        st, h = self.make([("a", "1"), ("b", "2")])
        h.good(5, ("b", "2"), 30, now=500)                 # backup proven: it would take over otherwise
        h.problem(5, ("a", "1"), "placeholder", now=1000)
        self.assertTrue(h.is_blocked(5, ("a", "1"), now=1000))
        self.assertEqual(self.order(st), [("a", "1"), ("b", "2")])
        self.assertIn("is paused until", h.list()["items"][0]["text"])

    def test_a_game_channel_is_not_blocked_for_a_placeholder_before_its_game(self):
        from app.sports import channels as games
        st, h = self.make([("a", "1"), ("b", "2")])
        chan = {"game": {"start": 2000}, "streams": [{"provider": "a", "stream_id": "1"}, {"provider": "b", "stream_id": "2"}]}
        with mock.patch.object(games, "find", return_value=chan):
            h.problem(900000001, ("a", "1"), "placeholder", now=1000)      # tuned early: the slot is not up yet
            self.assertFalse(h.is_blocked(900000001, ("a", "1"), now=1000))
            h.problem(900000001, ("a", "1"), "placeholder", now=2500)      # during the game: blocked as ever
            self.assertTrue(h.is_blocked(900000001, ("a", "1"), now=2500))

    def test_no_promotion_of_a_lower_provider_over_top_main(self):
        st, h = self.make([("a", "1"), ("b", "2")])
        h.problem(5, ("a", "1"), "dead", now=1000)
        h.switched(5, ("a", "1"), ("b", "2"), now=1010)
        h.good(5, ("b", "2"), 10, now=1610)
        self.assertEqual(self.order(st), [("a", "1"), ("b", "2")])

    def test_a_stream_of_the_same_provider_may_take_over(self):
        st, h = self.make([("a", "1"), ("b", "2"), ("a", "3")])
        h.good(5, ("b", "2"), 60, now=400)                 # the lower provider's stream is the most proven
        h.good(5, ("a", "3"), 30, now=500)
        h.problem(5, ("a", "1"), "placeholder", now=1000)
        self.assertEqual(self.order(st), [("a", "3"), ("a", "1"), ("b", "2")])
        self.assertIn("Stream 3 (A) is now the main stream.", h.list()["items"][0]["text"])
        st2, h2 = self.make([("a", "1"), ("b", "2"), ("a", "3")])
        h2.problem(5, ("a", "1"), "dead", now=1000)
        h2.switched(5, ("a", "1"), ("a", "3"), now=1010)
        h2.good(5, ("a", "3"), 10, now=1610)
        self.assertEqual(self.order(st2), [("a", "3"), ("a", "1"), ("b", "2")])

    def test_one_provider_channel_still_promotes_a_proven_backup(self):
        st, h = self.make([("a", "1"), ("a", "2")])
        h.good(5, ("a", "2"), 30, now=500)
        h.problem(5, ("a", "1"), "placeholder", now=1000)
        self.assertEqual(self.order(st), [("a", "2"), ("a", "1")])

    def test_main_below_the_top_provider_is_still_replaced(self):
        st, h = self.make([("b", "1"), ("a", "2")])
        h.good(5, ("a", "2"), 30, now=500)
        h.problem(5, ("b", "1"), "placeholder", now=1000)
        self.assertEqual(self.order(st), [("a", "2"), ("b", "1")])

    def test_a_switched_off_provider_ahead_does_not_lift_the_protection(self):
        st, h = self.make([("a", "0"), ("b", "1"), ("c", "1")], providers=("a", "b", "c"))
        st.cfg["providers"][0]["enabled"] = False          # a off: b's stream is the main that plays
        h.good(5, ("c", "1"), 30, now=500)
        h.problem(5, ("b", "1"), "placeholder", now=1000)
        self.assertTrue(h.is_blocked(5, ("b", "1"), now=1000))
        self.assertEqual(self.order(st), [("a", "0"), ("b", "1"), ("c", "1")])

    def test_only_enabled_streams_and_providers_rank(self):
        st, h = self.make([("a", "1"), ("b", "2")])
        self.assertEqual(h._top_main(st.cfg, 5), ("a", "1"))
        st.cfg["providers"][1]["enabled"] = False          # provider b switched off: nothing lower is left
        self.assertIsNone(h._top_main(st.cfg, 5))
        st.cfg["providers"][1]["enabled"] = True
        st.cfg["channels"][0]["streams"][1]["disabled"] = True
        self.assertIsNone(h._top_main(st.cfg, 5))


class CorruptStateTest(unittest.TestCase):
    """A corrupt state file is loud and kept, and config writes never run under the feed-health lock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_corrupt_feedhealth_file_is_kept_as_bad(self):
        import os
        cache = os.path.join(self.tmp.name, "cache")
        os.makedirs(cache)
        path = os.path.join(cache, "feedhealth.json")
        with open(path, "w") as f:
            f.write("{not json")
        st = Store({"channels": []})
        h = fh.FeedHealth(st, self.tmp.name)
        self.assertEqual(h.feeds, {})
        self.assertTrue(os.path.isfile(path + ".bad"))   # kept for forensics, not silently wiped (Dec 2026)

    def test_a_wrong_shape_state_file_is_kept_as_bad(self):
        import os
        cache = os.path.join(self.tmp.name, "cache")
        os.makedirs(cache)
        path = os.path.join(cache, "feedhealth.json")
        with open(path, "w") as f:
            f.write('["not", "a", "feed", "record"]')   # valid JSON, wrong shape for this file
        st = Store({"channels": []})
        h = fh.FeedHealth(st, self.tmp.name)
        self.assertEqual(h.feeds, {})
        self.assertTrue(os.path.isfile(path + ".bad"))

    def test_config_writes_run_outside_the_lock(self):
        # problem() blocks a stream, which reorders via store.update: the update must not hold fh.lock, or a
        # tune sorting under the hub lock stalls behind its fsync.
        import threading
        st = Store({"channels": [{"id": 5, "name": "Bravo", "streams": [
            {"provider": "p1", "stream_id": "main"}, {"provider": "p1", "stream_id": "b2"}]}]})
        h = fh.FeedHealth(st, self.tmp.name)
        held = []
        real_update = st.update

        def probing_update(mutate):
            got = []
            t = threading.Thread(target=lambda: got.append(h.lock.acquire(blocking=False)))
            t.start(); t.join(5)
            held.append(got[0] if got else None)
            if got and got[0]:
                h.lock.release()
            return real_update(mutate)
        st.update = probing_update
        h.problem(5, K("main"), "placeholder", now=1000)
        self.assertTrue(held, "the block must have written config")
        self.assertTrue(all(held), "store.update ran with fh.lock free: %r" % (held,))
