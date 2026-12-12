"""Tests for a game on several channels: slot and team channels are in no output, and a slot or team channel tuned
by hand plays only its own streams (no network)."""

import unittest
from unittest import mock

from app import hub as hubmod
from app.guide import events, output


def lineup_config():
    chans = [{"id": i, "uuid": "u%d" % i, "name": "Ch %d" % i, "number": str(i), "enabled": True,
              "streams": [{"provider": "p1", "stream_id": str(i)}]} for i in (1, 2, 3)]
    return {"server": {"base_url": "http://coax.test"}, "events": {"prefer": "both"},   # an old setting: ignored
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

    def m3u(self):
        slot = lambda cfg, ch, now=None: SLOT if ch["id"] == 2 else None   # noqa: E731
        team = lambda cfg, ch, now=None, memo=None: TEAM if ch["id"] == 1 else None   # noqa: E731
        with mock.patch.object(events, "slot_state", slot), mock.patch.object(events, "team_state", team), \
                mock.patch.object(events, "event_group", in_group), \
                mock.patch.object(events, "game_key", lambda gid, notes=(): "g1"):
            return output.m3u(lineup_config(), "main")

    def names(self, text):
        return [line.rsplit(",", 1)[1] for line in text.splitlines() if line.startswith("#EXTINF")]

    def test_lists_neither(self):
        self.assertEqual(self.names(self.m3u()), ["Ch 3"])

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
            snap = channels_dvr._snapshot(lineup_config(), "main", output.m3u)
            self.assertEqual(snap["listed"], {3})
            self.assertEqual([f[0] for f in snap["guide_fields"]], [3])
            self.assertNotIn("coax-1", snap["m3u"])
            self.assertNotIn("coax-2", snap["m3u"])


class HandTuneTests(unittest.TestCase):
    """Slot channel 2 and team channel 1 carry the same game: a tune of either by hand has only its own streams."""

    def test_a_hidden_channel_borrows_no_other_channels_streams(self):
        from tests.fixtures.hub.support import EngineCommand, channel, config, fake_stream_url, provider
        cfg = config([provider("p1", 2)], [channel(1, [("p1", "a")]), channel(2, [("p1", "b")])])
        h = hubmod.Hub(lambda: cfg, stream_url=fake_stream_url, engine_command=EngineCommand())
        slot = lambda cfg, ch, now=None: SLOT if ch["id"] == 2 else None   # noqa: E731
        team = lambda cfg, ch, now=None, memo=None: TEAM if ch["id"] == 1 else None   # noqa: E731
        with mock.patch.object(events, "slot_state", slot), mock.patch.object(events, "team_state", team), \
                mock.patch.object(events, "event_group", in_group), \
                mock.patch.object(events, "game_key", lambda gid, notes=(): "g1"):
            s = h.open("uuid-1", "ip", "ua")
            try:
                self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a"])
                self.assertEqual([f["stream_id"] for f in h.status()[0]["feeds"]], ["a"])
            finally:
                s.close()


if __name__ == "__main__":
    unittest.main()
