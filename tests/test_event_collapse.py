"""Tests for one listing per game: events.collapse, the M3U leaving the others out, events.borrowed and the hub
taking them as backups (no network)."""

import unittest
from unittest import mock

from app import config as configmod
from app import hub as hubmod
from app.guide import events, output

T, E = "team", "event"


class CollapseTests(unittest.TestCase):
    GAMES = [(1, (T, "g1")), (2, (E, "g1")), (3, (T, "g1")), (4, (E, "g1")), (5, (E, "g2")), (6, None)]

    def test_team_keeps_the_first_team_channel(self):
        self.assertEqual(events.collapse(self.GAMES, "team"), {2, 3, 4})

    def test_event_keeps_the_first_slot(self):
        self.assertEqual(events.collapse(self.GAMES, "event"), {1, 3, 4})

    def test_both_keeps_one_of_each(self):
        self.assertEqual(events.collapse(self.GAMES, "both"), {3, 4})

    def test_a_game_on_one_kind_only_keeps_its_first(self):
        self.assertEqual(events.collapse([(1, (E, "g")), (2, (E, "g"))], "team"), {2})
        self.assertEqual(events.collapse([(1, (T, "g")), (2, (T, "g"))], "event"), {2})

    def test_prefer_defaults_to_team(self):
        self.assertEqual(events.prefer({}), "team")
        self.assertEqual(events.prefer({"events": {"prefer": "nonsense"}}), "team")
        self.assertEqual(events.prefer({"events": {"prefer": "both"}}), "both")
        cfg = configmod.default_config()
        self.assertEqual(cfg["events"], {"prefer": "team"})

    def test_loading_a_config_fixes_events(self):
        for events_cfg in (None, "x", {}, {"prefer": "nonsense"}):
            cfg = {} if events_cfg is None else {"events": events_cfg}
            configmod.fill_defaults(cfg)
            self.assertEqual(cfg["events"]["prefer"], "team", events_cfg)
        cfg = {"events": {"prefer": "event", "other": 1}}
        configmod.fill_defaults(cfg)
        self.assertEqual(cfg["events"], {"prefer": "event", "other": 1})


def lineup_config(prefer="team"):
    chans = [{"id": i, "uuid": "u%d" % i, "name": "Ch %d" % i, "number": str(i), "enabled": True,
              "streams": [{"provider": "p1", "stream_id": str(i)}]} for i in (1, 2, 3)]
    return {"server": {"base_url": "http://coax.test"}, "events": {"prefer": prefer},
            "providers": [{"id": "p1", "name": "One"}], "channels": chans,
            "lineups": [{"id": "main", "name": "Main", "channels": [1, 2, 3]}]}


SLOT = {"visible": True, "label": "NFL 01", "title": "NFL: 49ers at Seahawks", "game": "g1"}
TEAM = {"visible": True, "status": "game", "game": {"id": "401"}}


def in_group(cfg, ch):
    """events.event_group for lineup_config: channel 1 is in a team group, 2 in a slot group."""
    return {1: {"kind": "teams"}, 2: {"kind": "slots"}}.get(ch["id"])


class M3uTests(unittest.TestCase):
    """Channel 1 is the Seahawks' team channel, 2 a slot with the same game, 3 an ordinary channel. Since Dec 11
    neither a team channel nor a slot is listed, whatever the old setting says."""

    def m3u(self, prefer):
        slot = lambda cfg, ch, now=None: SLOT if ch["id"] == 2 else None   # noqa: E731
        team = lambda cfg, ch, now=None, memo=None: TEAM if ch["id"] == 1 else None   # noqa: E731
        with mock.patch.object(events, "slot_state", slot), mock.patch.object(events, "team_state", team), \
                mock.patch.object(events, "event_group", in_group), \
                mock.patch.object(events, "game_key", lambda gid, notes=(): "g1"):
            return output.m3u(lineup_config(prefer), "main")

    def names(self, text):
        return [line.rsplit(",", 1)[1] for line in text.splitlines() if line.startswith("#EXTINF")]

    def test_team_mode_lists_neither(self):
        self.assertEqual(self.names(self.m3u("team")), ["Ch 3"])

    def test_event_mode_lists_neither(self):
        self.assertEqual(self.names(self.m3u("event")), ["Ch 3"])

    def test_both_lists_neither(self):
        self.assertEqual(self.names(self.m3u("both")), ["Ch 3"])

    def test_every_output_reads_the_same_list_and_a_tune_still_plays(self):
        from app import hdhr, hub, xcapi
        cfg = lineup_config()
        cfg["lineups"][0]["start_number"] = 100
        with mock.patch.object(events, "event_group", in_group):
            self.assertEqual([(ch["id"], n) for ch, n, _name in output.numbered(cfg, "main")], [(3, "102")])
            self.assertEqual([ch["id"] for ch, _groups in output.grouped(cfg, "main")], [3])
            self.assertEqual([ch["id"] for ch in output.listed_channels(cfg, "main")], [3])
            self.assertEqual([ch["id"] for ch, _n, _name in xcapi.entries(cfg)], [3])
            self.assertEqual(xcapi.find(cfg, 2)["uuid"], "u2")    # not listed, still played for an app's old list
            self.assertIsNone(xcapi.find(cfg, 7))
            self.assertEqual([row["GuideNumber"] for row in hdhr.lineup_json(cfg, "main", "http://coax.test")], ["102"])
        # An old playlist's address of a slot or team channel still finds its channel: a tune plays as before.
        self.assertEqual(hub.channel_of(cfg, uuid="u2")["id"], 2)
        self.assertEqual(hub.channel_of(cfg, uuid="u1")["id"], 1)


class DvrSnapshotTests(unittest.TestCase):
    """The DVR sync's channels agree with the M3U: a team channel and a slot are in neither."""

    def test_snapshot_leaves_out_what_the_m3u_leaves_out(self):
        from app import channels_dvr
        with mock.patch.object(events, "event_group", in_group), \
                mock.patch.object(events, "fingerprint", lambda cfg, lineup: []):
            for prefer in ("team", "event", "both"):
                snap = channels_dvr._snapshot(lineup_config(prefer), "main", output.m3u)
                self.assertEqual((snap["channels"], snap["listed"]), ({3}, {3}))
                self.assertEqual([f[0] for f in snap["guide_fields"]], [3])
                self.assertNotIn("coax-1", snap["m3u"])
                self.assertNotIn("coax-2", snap["m3u"])

    def test_snapshot_drops_the_event_entries_of_a_group(self):
        # An entry of a channel in an event group (last field) never reaches the snapshot; an untagged one does.
        from app import channels_dvr
        grouped = (2, "event", "abc", "2026-10-30", True, True, "", "")
        untagged = (3, "event", "def", "2026-10-30", True, False, "", "")
        with mock.patch.object(events, "event_group", in_group), \
                mock.patch.object(events, "fingerprint", lambda cfg, lineup: [grouped, untagged]):
            self.assertEqual(channels_dvr._snapshot(lineup_config(), "main", output.m3u)["events"], [untagged])


class LentMovedTests(unittest.TestCase):
    """Team channel 1 borrows slot 2's stream p1/2: it is left only when slot 2 is known to carry another game."""

    def moved(self, slot2, team1=TEAM):
        slot = lambda cfg, ch, now=None: slot2 if ch["id"] == 2 else None   # noqa: E731
        team = lambda cfg, ch, now=None, memo=None: team1 if ch["id"] == 1 else None   # noqa: E731
        cfg = lineup_config()
        with mock.patch.object(events, "slot_state", slot), mock.patch.object(events, "team_state", team), \
                mock.patch.object(events, "game_key", lambda gid, notes=(): "g1"):
            return events.lent_moved(cfg, cfg["channels"][0], ("p1", "2"))

    def test_moved_only_when_known(self):
        self.assertFalse(self.moved(SLOT))                                           # same game
        self.assertTrue(self.moved(dict(SLOT, game="g2")))                           # another game
        self.assertTrue(self.moved(dict(SLOT, visible=False, game="")))             # NO EVENT or ended
        renamed = dict(SLOT, game="", parsed={"kind": "untimed"})
        self.assertFalse(self.moved(renamed))                                        # renamed, not looked up yet
        self.assertFalse(self.moved(dict(SLOT, game="g2"), team1=None))              # its own game unknown


class BorrowedTests(unittest.TestCase):
    def config(self):
        chans = [
            {"id": 1, "streams": [{"provider": "p1", "stream_id": "a"}]},                       # team, game g
            {"id": 2, "streams": [{"provider": "p1", "stream_id": "b"},                         # slot, game g
                                  {"provider": "p1", "stream_id": "x", "disabled": True}]},
            {"id": 3, "streams": [{"provider": "p2", "stream_id": "c"},                         # team, game g
                                  {"provider": "p1", "stream_id": "a"}]},
            {"id": 4, "streams": [{"provider": "p1", "stream_id": "d"}]},                       # slot, game h
            {"id": 5, "enabled": False, "streams": [{"provider": "p1", "stream_id": "e"}]},     # team, game g, off
        ]
        return {"channels": chans}

    def borrowed(self, cid):
        games = {1: (T, "g"), 2: (E, "g"), 3: (T, "g"), 4: (E, "h"), 5: (T, "g")}
        cfg = self.config()
        ch = next(c for c in cfg["channels"] if c["id"] == cid)
        with mock.patch.object(events, "channel_game", lambda config, c, now=None, memo=None: games.get(c["id"])):
            return [(r["stream_id"], r["borrowed_from"]) for r in events.borrowed(cfg, ch)]

    def test_same_kind_first_then_the_other(self):
        self.assertEqual(self.borrowed(1), [("c", 3), ("b", 2)])     # "a" is its own; 3's copy of it is skipped

    def test_slot_borrows_team_channels(self):
        self.assertEqual(self.borrowed(2), [("a", 1), ("c", 3)])

    def test_other_game_borrows_nothing(self):
        self.assertEqual(self.borrowed(4), [])


class HubCandidatesTests(unittest.TestCase):
    def test_borrowed_streams_follow_the_channels_own(self):
        providers = {"p1": {"id": "p1"}, "p2": {"id": "p2"}}
        ch = {"id": 1, "streams": [{"provider": "p1", "stream_id": "a"}]}
        extra = [{"provider": "p2", "stream_id": "c", "borrowed_from": 3}]
        with mock.patch.object(events, "borrowed", lambda cfg, c: extra):
            got = [s["stream_id"] for s, _p in hubmod.Hub._candidates(ch, providers, {"channels": [ch]})]
            own = [s["stream_id"] for s, _p in hubmod.Hub._candidates(ch, providers)]
        self.assertEqual((got, own), (["a", "c"], ["a"]))

    def test_a_failing_lookup_keeps_the_channels_own(self):
        ch = {"id": 1, "streams": [{"provider": "p1", "stream_id": "a"}]}

        def boom(cfg, c):
            raise RuntimeError("bad cache")
        with mock.patch.object(events, "borrowed", boom), self.assertLogs("coax.hub", "ERROR"):
            got = [s["stream_id"] for s, _p in hubmod.Hub._candidates(ch, {"p1": {"id": "p1"}}, {})]
        self.assertEqual(got, ["a"])


    def test_status_badge_numbers_a_borrowed_stream_after_the_channels_own(self):
        from types import SimpleNamespace
        ch = {"id": 1, "streams": [{"provider": "p1", "stream_id": "a"}, {"provider": "p1", "stream_id": "b"}]}
        extra = [{"provider": "p2", "stream_id": "x", "borrowed_from": 3},
                 {"provider": "p2", "stream_id": "c", "borrowed_from": 3}]
        s = SimpleNamespace(channel_id=1, cur_key=("p2", "c"), stream_no=1)
        with mock.patch.object(events, "borrowed", lambda cfg, c: extra):
            self.assertEqual(hubmod.Hub._stream_no(None, {"channels": [ch]}, s), 4)



class StatusBorrowedTests(unittest.TestCase):
    """Channel 1 (a team channel) plays stream x, borrowed from slot channel 2 with the same game."""

    def setUp(self):
        import threading
        from types import SimpleNamespace
        self.a = {"id": 1, "name": "Seahawks", "streams": [{"provider": "p1", "stream_id": "a"}]}
        self.b = {"id": 2, "name": "NFL 04", "streams": [{"provider": "p2", "stream_id": "x"}]}
        self.cfg = {"channels": [self.a, self.b], "providers": [{"id": "p1"}, {"id": "p2"}]}
        h = self.hub = hubmod.Hub.__new__(hubmod.Hub)
        h._lock, h.health, h._bad = threading.RLock(), None, {}
        self.session = SimpleNamespace(channel_id=1, cur_key=("p2", "x"), stream_no=2, provider_id="p1",
                                       stream_id="a", closed=False, instance=0)
        h._sessions, h._config = [self.session], lambda: self.cfg
        self.calls = []
        h.switch = lambda *a: self.calls.append(a) or "switched"
        games = lambda config, ch, now=None, memo=None: ("team" if ch["id"] == 1 else "event", "G")   # noqa: E731
        patch = mock.patch.object(events, "channel_game", games)
        patch.start()
        self.addCleanup(patch.stop)

    def test_card_shows_the_borrowed_stream_playing_with_its_channel(self):
        rows = self.hub._feeds_view(self.cfg, self.session)
        self.assertEqual([(r["stream_id"], r["playing"], r.get("borrowed_from_name")) for r in rows],
                         [("a", False, None), ("x", True, "NFL 04")])

    def test_a_channel_owning_the_stream_keeps_it_when_another_channel_disables_its_copy(self):
        self.a["streams"].append({"provider": "p2", "stream_id": "x"})     # channel 1 owns x too, enabled
        self.b["streams"][0]["disabled"] = True
        self.assertIsNone(self.hub.feed_disabled(2, "p2", "x"))
        self.assertEqual(self.calls, [])

    def test_disabling_the_tuned_stream_while_a_borrowed_one_plays_switches_to_an_own_stream(self):
        self.a["streams"] = [{"provider": "p1", "stream_id": "a", "disabled": True}, {"provider": "p1", "stream_id": "b"}]
        self.assertEqual(self.hub.feed_disabled(1, "p1", "a"), "switched")
        self.assertEqual(self.calls[0][:4], (1, 0, "p1", "b"))     # not x: Switch only takes the channel's own

    def test_a_borrowed_row_says_when_it_is_its_channels_only_stream(self):
        self.assertTrue(self.hub._feeds_view(self.cfg, self.session)[-1]["borrowed_last"])
        self.b["streams"].append({"provider": "p2", "stream_id": "y"})
        self.assertFalse(self.hub._feeds_view(self.cfg, self.session)[-1]["borrowed_last"])

    def test_own_rows_stay_when_the_borrowed_lookup_fails(self):
        with mock.patch.object(events, "borrowed", side_effect=RuntimeError("boom")), \
                self.assertLogs("coax.hub", "ERROR"):
            rows = self.hub._feeds_view(self.cfg, self.session)
        self.assertTrue(rows)

    def test_a_blocked_borrowed_stream_shows_its_block(self):
        class Health:
            def block_info(self, channel_id, key):
                return {"until": 9e9, "why": "it played a placeholder"} if key == ("p2", "x") else None
        self.hub.health = Health()
        row = self.hub._feeds_view(self.cfg, self.session)[-1]
        self.assertEqual((row["stream_id"], row["blocked"], row["block_why"]), ("x", True, "it played a placeholder"))

    def test_one_lookup_per_poll_for_the_badge_and_the_list(self):
        real, calls = events.borrowed, []
        with mock.patch.object(events, "borrowed", lambda cfg, ch: calls.append(1) or real(cfg, ch)):
            memo = {}
            self.hub._stream_no(self.cfg, self.session, memo)
            self.hub._feeds_view(self.cfg, self.session, memo)
        self.assertEqual(len(calls), 1)

    def test_disabling_it_on_its_channel_moves_the_viewer_back_to_its_own(self):
        self.b["streams"][0]["disabled"] = True      # saved by the endpoint before the hub is told
        self.assertEqual(self.hub.feed_disabled(2, "p2", "x"), "switched")
        self.assertEqual(self.calls[0][:4], (1, 0, "p1", "a"))


class BackupOrderTests(unittest.TestCase):
    """The engine's failover list: a borrowed stream comes after the channel's own, whatever their scores."""

    def test_borrowed_after_own_even_with_a_worse_own_score(self):
        from tests.fixtures.hub.support import EngineCommand, channel, config, fake_stream_url, provider

        class Health:
            def rank(self, channel_id, key):
                return (1, 5.0) if key == ("p1", "b") else (0, 0.0)    # own backup b stalled lately

            def is_blocked(self, channel_id, key):
                return False

        cfg = config([provider("p1", 1)], [channel(1, [("p1", "a"), ("p1", "b")])])
        cfg["transcode"] = "1080p60"
        h = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())
        h.health = Health()
        lent = [{"provider": "p1", "stream_id": "x", "borrowed_from": 2}]
        with mock.patch.object(events, "borrowed", lambda c, ch: lent):
            s = h.open("uuid-1", "ip", "ua")
            try:
                self.assertEqual([u.rsplit("/", 1)[1] for u, _route in h.backup_streams(1)], ["a", "b", "x"])
            finally:
                s.close()

    def test_a_borrowed_stream_whose_game_moved_on_is_left_for_an_own_one(self):
        import threading
        from tests.fixtures.hub.support import EngineCommand, channel, config, fake_stream_url, provider
        cfg = config([provider("p1", 2)], [channel(1, [("p1", "a")])])
        cfg["transcode"] = "1080p60"
        h = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())
        moved = threading.Event()
        calls = []
        switch = h.switch
        h.switch = lambda *a, **k: calls.append(a) or moved.set()
        lent = [{"provider": "p1", "stream_id": "x", "borrowed_from": 2}]
        with mock.patch.object(events, "borrowed", lambda c, ch: lent):
            s = h.open("uuid-1", "ip", "ua")
        try:
            with self.assertRaises(LookupError):            # a new connection on the channel is not this session
                switch(1, 0, "p1", "a", "moved", session=object())
            s.cur_key = ("p1", "x")                                  # failed over to the slot's stream
            with mock.patch.object(events, "borrowed", return_value=lent) as lookup:
                s.cur_key = ("p1", "a")
                h.check_lent(s)                                      # on its own stream: nothing looked up
                s.cur_key = ("p1", "x")
            self.assertEqual(lookup.call_count, 0)
            with mock.patch.object(events, "borrowed", lambda c, ch: lent):
                h.check_lent(s)
            self.assertFalse(moved.wait(0.2))                        # same game: stays
            with mock.patch.object(events, "borrowed", lambda c, ch: []):
                self.assertEqual(h.backup_streams(1) and None, None)  # the engine's list alone moves nothing
                self.assertFalse(moved.wait(0.2))
                with mock.patch.object(events, "lent_moved", return_value=False):
                    h.check_lent(s)                                  # its slot's new name not looked up yet
                self.assertFalse(moved.wait(0.2))
                with mock.patch.object(events, "lent_moved", return_value=True):
                    h.check_lent(s)                                  # the minute check: the slot moved on
            self.assertTrue(moved.wait(2))
            self.assertEqual(calls[0][:4], (1, 0, "p1", "a"))
            with mock.patch.object(events, "borrowed", side_effect=RuntimeError("boom")), \
                    self.assertLogs("coax.hub", "ERROR"):
                calls.clear(); moved.clear()
                h.check_lent(s)                                      # a failed lookup is not a moved game
            self.assertFalse(moved.wait(0.2))
            s.returning = True
            s.cur_key = ("p1", "a")                                  # the engine's handoff got there first
            h._return_home(s)
            self.assertEqual(calls, [])
        finally:
            s.close()

    def test_returning_home_tries_the_next_own_stream_when_a_provider_is_full(self):
        from tests.fixtures.hub.support import EngineCommand, channel, config, fake_stream_url, provider
        cfg = config([provider("p1", 1), provider("p2", 1)], [channel(1, [("p1", "a"), ("p2", "b")])])
        h = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())
        calls = []

        def switch(cid, inst, pid, sid, why=None, borrowed=False, session=None):
            calls.append(sid)
            if pid == "p1":
                raise ValueError("no free line on that stream's provider")
        h.switch = switch
        s = h.open("uuid-1", "ip", "ua")
        try:
            s.cur_key = ("p2", "x")                                  # borrowed
            with self.assertLogs("coax.hub", "WARNING"):
                h._return_home(s)
            self.assertEqual(calls, ["a", "b"])
            self.assertFalse(s.returning)
        finally:
            s.close()

    def test_returning_home_takes_a_stream_still_carrying_the_game_over_a_blocked_own_one(self):
        from tests.fixtures.hub.support import EngineCommand, channel, config, fake_stream_url, provider

        class Health:
            def rank(self, channel_id, key):
                return (0, 0.0)

            def is_blocked(self, channel_id, key):
                return key == ("p1", "a")                            # the channel's own stream, blocked for a day

        cfg = config([provider("p1", 2)], [channel(1, [("p1", "a")])])
        h = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())
        h.health = Health()
        calls = []
        h.switch = lambda cid, inst, pid, sid, why=None, borrowed=False, session=None: calls.append((sid, borrowed))
        s = h.open("uuid-1", "ip", "ua")
        try:
            s.cur_key = ("p1", "x")                                  # its slot moved on; slot y still has the game
            with mock.patch.object(events, "borrowed", lambda c, ch: [{"provider": "p1", "stream_id": "y",
                                                                        "borrowed_from": 3}]):
                h._return_home(s)
            self.assertEqual(calls, [("y", True)])
            calls.clear()
            with mock.patch.object(events, "borrowed", lambda c, ch: []):
                h._return_home(s)                                    # nothing else carries it: the blocked own one
            self.assertEqual(calls, [("a", False)])
        finally:
            s.close()

    def test_an_engine_switch_and_a_return_home_never_run_together(self):
        from tests.fixtures.hub.support import EngineCommand, channel, config, fake_stream_url, provider
        cfg = config([provider("p1", 2)], [channel(1, [("p1", "a")])])
        h = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())
        started = []
        h._return_home = started.append
        h._failover_plan = lambda cid: started.append("plan") or (None, cfg, [])
        s = h.open("uuid-1", "ip", "ua")
        try:
            s.cur_key = ("p1", "x")
            s.auto_switching = True                                  # the engine's own switch is under way
            with mock.patch.object(events, "borrowed", lambda c, ch: []), \
                    mock.patch.object(events, "lent_moved", return_value=True):
                h.check_lent(s)
            self.assertEqual((started, getattr(s, "returning", False)), ([], False))
            s.auto_switching, s.returning = False, True              # a return home is under way
            h._engine_stuck(s)
            self.assertEqual((started, s.auto_switching), ([], False))
        finally:
            s.close()

    def test_the_byte_loop_checks_its_borrowed_stream(self):
        from tests.fixtures.hub.support import EngineCommand, channel, config, fake_stream_url, provider
        cfg = config([provider("p1", 1)], [channel(1, [("p1", "a")])])
        h = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())
        checked = []
        h.check_lent = checked.append
        s = h.open("uuid-1", "ip", "ua")
        try:
            with mock.patch.object(hubmod, "LENT_CHECK", 0.0):
                next(iter(s.iter_bytes()))
            self.assertEqual(checked[:1], [s])
        finally:
            s.close()

    def test_a_tune_opens_an_own_stream_that_failed_lately_before_a_borrowed_one(self):
        import time
        from tests.fixtures.hub.support import EngineCommand, channel, config, fake_stream_url, provider
        cfg = config([provider("p1", 2)], [channel(1, [("p1", "a")])])
        cfg["transcode"] = "1080p60"
        h = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())
        h._bad[("p1", "a")] = [time.monotonic() + 60, 1]
        lent = [{"provider": "p1", "stream_id": "x", "borrowed_from": 2}]
        with mock.patch.object(events, "borrowed", lambda c, ch: lent):
            s = h.open("uuid-1", "ip", "ua")
            try:
                self.assertEqual(str(s.stream_id), "a")
            finally:
                s.close()

if __name__ == "__main__":
    unittest.main()
