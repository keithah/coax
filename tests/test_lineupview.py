"""The Channels page's lineup view: the playlist's entries beside what Channels DVR has."""

import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from app import channels_dvr
from app import config as configmod
from app import lineupview
from app import server as servermod
from app.guide import output
from app.providers import catalog

GAME = {"id": 900000001, "uuid": "game-6000", "game_number": 6000, "name": "Raccoons at Cats", "streams": []}


def channel(cid, name, number="", station="", providers=("p1",), **more):
    return {"id": cid, "uuid": "u%d" % cid, "name": name, "number": number, "enabled": True,
            "guide": {"mode": "gracenote", "station_id": station},
            "streams": [{"provider": p, "stream_id": "%d" % cid} for p in providers], **more}


def config(channels, lineups=None, providers=None):
    return {"channels": channels,
            "providers": providers or [{"id": "p1", "groups": ["News"]}],
            "lineups": lineups or [{"id": "main", "name": "Main", "channels": [c["id"] for c in channels]}]}


def device(did, *channels, **more):
    return {"DeviceID": did, "Channels": list(channels), **more}


def theirs(cid, number, name, station=""):
    return {"ID": cid, "GuideNumber": number, "GuideName": name, "Station": station}


class Case(unittest.TestCase):
    def setUp(self):
        # A channel named "Slot ..." stands for one in an event group (source only).
        for target, fake in (("app.guide.output.source_only", lambda cfg, ch: ch["name"].startswith("Slot")),
                             ("app.sports.channels.channels", lambda cfg: [dict(GAME)])):
            patch = mock.patch(target, side_effect=fake)
            patch.start()
            self.addCleanup(patch.stop)


class Rows(Case):
    def test_rows_match_the_playlist(self):
        cfg = config([channel(1, "Raccoon News", "40", "111"), channel(2, "Slot 01", "41"),
                      channel(3, "Cat Court", "42", enabled=False), channel(4, "Comedy Cats", "43")])
        view = lineupview.build(cfg, {}, None)
        text = output.m3u(cfg, "main")
        self.assertEqual(re.findall(r'channel-id="([^"]*)"', text), [r["key"].split(":")[1] for r in view["rows"]])
        self.assertEqual(re.findall(r'channel-number="([^"]*)"', text), [r["number"] for r in view["rows"]])
        self.assertEqual(view["rows"], [
            {"key": "main:coax-1", "lineup": "main", "channel": 1, "game": False, "number": "40",
             "name": "Raccoon News", "station": "111", "diff": []},
            {"key": "main:coax-4", "lineup": "main", "channel": 4, "game": False, "number": "43",
             "name": "Comedy Cats", "station": "", "diff": []},
            {"key": "main:coax-game-6000", "lineup": "main", "channel": None, "game": True, "number": "6000",
             "name": "Raccoons at Cats", "station": "", "diff": []}])

    def test_provider_sorted_lineup_uses_provider_numbers(self):
        cfg = config([channel(1, "Zebra"), channel(2, "Aardvark")],
                     [{"id": "main", "sort": "provider", "channels": [1, 2]}])

        def numbered_cfg(c, _lineup):
            return dict(c, channels=[dict(ch, _pnum=str(ch["id"])) for ch in c["channels"]])

        rows = lineupview.build(cfg, {}, None, numbered_cfg)["rows"]
        self.assertEqual([r["channel"] for r in rows if not r["game"]], [1, 2])

    def test_provider_numbers_computed_once(self):
        cfg = config([channel(1, "Zebra"), channel(2, "Aardvark")],
                     [{"id": "a", "sort": "provider", "channels": [1, 2]},
                      {"id": "b", "sort": "provider", "channels": [2, 1]}])
        calls = []

        def numbered_cfg(c, lineup):
            calls.append(lineup["id"])
            return dict(c, channels=[dict(ch, _pnum=str(ch["id"])) for ch in c["channels"]])

        view = lineupview.build(cfg, {}, None, numbered_cfg)
        self.assertEqual(len(calls), 1)
        # The second lineup really uses the numbered config, not the raw one: provider numbers put
        # Zebra (1) before Aardvark (2), where the raw config would fall back to name order.
        second = [r for r in view["rows"] if r["lineup"] == "b" and not r["game"]]
        self.assertEqual([(r["channel"], r["name"]) for r in second], [(1, "Zebra"), (2, "Aardvark")])

    def test_number_note(self):
        cfg = config([channel(1, "Raccoon News")], [
            {"id": "a", "channels": [1]}, {"id": "b", "channels": [1], "start_number": 500},
            {"id": "off", "enabled": False, "channels": [1]}])
        self.assertEqual([(l["id"], l["number_note"]) for l in lineupview.build(cfg, {}, None)["lineups"]],
                         [("a", ""), ("b", "start number")])
        cfg["lineups"] = [{"id": "c", "channels": [1], "number_lineup": "USA-X", "number_lineup_name": "Cable Town"}]
        # Round 12: a TV lineup that cannot be read gives no TV note, so the lineup sends coax's own
        # numbers. A readable TV lineup keeps its name.
        with mock.patch("app.guide.gracenote.lineup_numbers", return_value={"stations": {}}):
            self.assertEqual(lineupview.build(cfg, {}, None)["lineups"][0]["number_note"], "")
        with mock.patch("app.guide.gracenote.lineup_numbers", return_value={"stations": {"111": "10"}}):
            self.assertEqual(lineupview.build(cfg, {}, None)["lineups"][0]["number_note"], "Cable Town")
        # Round 13: a TV lineup takes precedence over a start number either way (output.numbered checks
        # number_lineup first), so an unreadable one still gets no note, never the start number; the
        # rows carry the own numbers output sends, not numbers from the start number.
        cfg["channels"][0]["number"] = "40"
        cfg["lineups"] = [{"id": "c", "channels": [1], "number_lineup": "USA-X", "number_lineup_name": "Cable Town",
                           "start_number": 500}]
        with mock.patch("app.guide.gracenote.lineup_numbers", return_value={"stations": {}}):
            view = lineupview.build(cfg, {}, None)
            self.assertEqual(view["lineups"][0]["number_note"], "")
            # Round 14: the literal sent number, not output.numbered's own answer (build reads its
            # rows from that same call, so comparing the two could not catch a wrong precedence).
            self.assertEqual([r["number"] for r in view["rows"] if not r["game"]], ["40"])
        # Round 15: the note follows the very read numbering used, even if a later read would differ
        # (the cache can be replaced between two reads): first read empty, second readable -> no note.
        with mock.patch("app.guide.gracenote.lineup_numbers",
                        side_effect=[{"stations": {}}, {"stations": {"111": "10"}}]):
            self.assertEqual(lineupview.build(cfg, {}, None)["lineups"][0]["number_note"], "")
        # Round 14: a TV-numbered lineup with nothing to number never asks the DVR for its numbers
        # (output._real_numbers returns early on an empty lineup, and the note follows suit).
        cfg["lineups"] = [{"id": "empty", "channels": [], "number_lineup": "USA-X", "number_lineup_name": "Cable Town"}]
        with mock.patch("app.guide.gracenote.lineup_numbers", return_value={"stations": {"111": "10"}}) as read_numbers:
            view = lineupview.build(cfg, {}, None)
        read_numbers.assert_not_called()
        self.assertEqual(view["lineups"][0]["number_note"], "")
        # Round 11: under "ignore" numbering the note is "DVR numbers" even when the lineup also carries
        # a start number or a number lineup: the DVR ignores both for this source, and the row shows the
        # numbers it assigns.
        cfg["lineups"] = [{"id": "d", "channels": [1], "start_number": 500, "dvr": {"numbering": "ignore"}}]
        self.assertEqual(lineupview.build(cfg, {}, None)["lineups"][0]["number_note"], "DVR numbers")
        cfg["lineups"] = [{"id": "e", "channels": [1], "number_lineup": "USA-X", "number_lineup_name": "Cable Town",
                           "dvr": {"numbering": "ignore"}}]
        with mock.patch("app.guide.gracenote.lineup_numbers", return_value={"stations": {}}):
            self.assertEqual(lineupview.build(cfg, {}, None)["lineups"][0]["number_note"], "DVR numbers")
        # Round 22: renumbers wins even when the TV numbers ARE readable (the note is the DVR's,
        # never the TV name), and a boolean start_number is no start number.
        with mock.patch("app.guide.gracenote.lineup_numbers", return_value={"stations": {"111": "10"}}):
            self.assertEqual(lineupview.build(cfg, {}, None)["lineups"][0]["number_note"], "DVR numbers")
        cfg["lineups"] = [{"id": "bool", "channels": [1], "start_number": True}]
        self.assertEqual(lineupview.build(cfg, {}, None)["lineups"][0]["number_note"], "")

    def test_a_retired_part_source_is_marked_retired(self):
        # Round 14: a split part the lineup no longer serves is reported retired, so the page
        # counts it as a difference without offering Sync (which reloads only current parts).
        # Rounds 25/34: the evidence is coax's own channels on the source (here a deleted
        # channel's coax-9 entry), not the direct_hls flag alone.
        cfg = config([channel(1, "Raccoon News", "40")],
                     [{"id": "main", "channels": [1], "direct_hls": True,
                       "dvr": {"key": "coaxmain", "hls_key": "M3U-coaxmainhls"}}])
        view = lineupview.build(cfg, {}, [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News")),
                                          device("M3U-coaxmainhls", theirs("coax-9", "41", "Old Hls"))])
        self.assertEqual(view["extra"], [{"lineup": "main", "id": "coax-9", "number": "41",
                                          "name": "Old Hls", "retired": "hls"}])
        self.assertTrue(view["lineups"][0]["added"])

    def test_a_numbering_fallback_lists_only_what_the_playlist_sends(self):
        # Round 15/16: when numbering raises, the fallback rows are output.listing's channels minus
        # source-only (enabled, provider on, as output._entries sends), not every config channel
        # in the lineup: disabled, event-source and switched-off-provider channels the playlist
        # never sends get no row (and no "missing" diff no Sync could clear).
        cfg = config([channel(1, "Sent", "40"), channel(2, "Off", "41", enabled=False),
                      channel(3, "Slot 01", "42"), channel(4, "Gone Provider", "43", providers=("p2",))],
                     [{"id": "main", "channels": [1, 2, 3, 4], "start_number": 500}],
                     [{"id": "p1", "groups": ["News"]}, {"id": "p2", "enabled": False}])
        with mock.patch("app.lineupview.output.numbered", side_effect=RuntimeError("boom")):
            view = lineupview.build(cfg, {}, [device("M3U-coaxmain", theirs("coax-1", "40", "Sent"))])
        # Round 16: source-only channels are excluded too (as output._entries excludes them), so
        # only the sent channel rows; the event source is reported not-sent as "event", and the
        # fallback's own numbers carry no positional note despite the lineup's start number.
        self.assertEqual([(r["channel"], r["number"], r["diff"]) for r in view["rows"] if not r["game"]],
                         [(1, "40", [])])
        self.assertEqual(view["not_sent"].get("3"), "event")
        self.assertEqual(view["lineups"][0]["number_note"], "")
        # Round 17: an ignore-numbering lineup keeps its "DVR numbers" note under the fallback
        # (its rows still take the DVR-assigned numbers), and a TV lineup whose stations were read
        # before numbering raised still gets no note (the read is discarded with the numbering).
        cfg["lineups"] = [{"id": "main", "channels": [1], "dvr": {"numbering": "ignore", "start_number": "700"}}]
        with mock.patch("app.lineupview.output.numbered", side_effect=RuntimeError("boom")):
            view = lineupview.build(cfg, {}, None)
        self.assertEqual(view["lineups"][0]["number_note"], "DVR numbers")
        self.assertEqual([r["number"] for r in view["rows"] if not r["game"]], ["700"])
        cfg["lineups"] = [{"id": "main", "channels": [1], "number_lineup": "USA-X", "number_lineup_name": "Cable Town"}]

        def raises_after_stations(_cfg, _lid, stations_out=None):
            if stations_out is not None:
                stations_out.append(True)
            raise RuntimeError("boom")

        with mock.patch("app.lineupview.output.numbered", side_effect=raises_after_stations):
            view = lineupview.build(cfg, {}, None)
        self.assertEqual(view["lineups"][0]["number_note"], "")
        self.assertEqual([r["number"] for r in view["rows"] if not r["game"]], ["40"])

    def test_a_numbering_fallback_keeps_provider_order_and_game_rows(self):
        # Round 18: the fallback lists on the provider-numbered config (provider-sorted lineups
        # keep their order, Aardvark-by-name would come first) and appends the live game rows
        # output.numbered sends, so DVR's game channels are rows, never stale extras.
        cfg = config([channel(1, "Aardvark", "41"), channel(2, "Zebra", "42")],
                     [{"id": "main", "channels": [1, 2], "sort": "provider"}],
                     [{"id": "p1", "groups": ["News"], "catalog": "p1"}])

        def numbered_cfg(c, _lineup):
            nums = {1: "2", 2: "1"}
            return dict(c, channels=[dict(ch, _pnum=nums[ch["id"]]) for ch in c["channels"]])

        devices = [device("M3U-coaxmain", theirs("coax-2", "42", "Zebra"), theirs("coax-1", "41", "Aardvark"),
                          theirs("coax-game-6000", "6000", "Raccoons at Cats"))]
        with mock.patch("app.lineupview.output.numbered", side_effect=RuntimeError("boom")):
            view = lineupview.build(cfg, {}, devices, numbered_cfg)
        self.assertEqual([(r["channel"], r["number"]) for r in view["rows"]],
                         [(2, "42"), (1, "41"), (None, "6000")])
        self.assertEqual(view["extra"], [])

    def test_a_news_hls_lineup_keeps_its_own_source(self):
        # Round 19: "news-hls"'s TS source and "news"'s HLS part are the same DeviceID; extras on
        # it belong to news-hls (its TS owner), not to news, whichever lineup is listed first.
        cfg = config([channel(1, "Raccoon News", "40"), channel(2, "Cat Court", "41")],
                     [{"id": "news-hls", "channels": [1]}, {"id": "news", "channels": [2]}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxnewshls", theirs("coax-1", "40", "Raccoon News"), theirs("coax-old", "42", "Old Thing")),
            device("M3U-coaxnews", theirs("coax-2", "41", "Cat Court"))])
        self.assertEqual(view["extra"], [{"lineup": "news-hls", "id": "coax-old", "number": "42", "name": "Old Thing"}])

    def test_a_switched_off_lineups_hls_part_keeps_its_owner(self):
        # Round 22: with news-hls switched off, its source DeviceID is still its TS owner's (the
        # HLS owner of news must not overwrite it), so its channels stay its extras.
        cfg = config([channel(1, "Raccoon News", "40"), channel(2, "Cat Court", "41")],
                     [{"id": "news-hls", "channels": [1], "enabled": False}, {"id": "news", "channels": [2]}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxnewshls", theirs("coax-1", "40", "Raccoon News")),
            device("M3U-coaxnews", theirs("coax-2", "41", "Cat Court"))])
        self.assertEqual(view["extra"], [{"lineup": "news-hls", "id": "coax-1", "number": "40", "name": "Raccoon News"}])

    def test_a_numbering_failure_logs_once_per_streak(self):
        # Round 22: a lineup that will not number logs one traceback until it numbers again, not
        # one per poll; a later success re-arms the log.
        cfg = config([channel(1, "Raccoon News", "40")], [{"id": "main", "channels": [1]}])
        with mock.patch.object(lineupview, "_numbering_failed", set()), \
                mock.patch.object(lineupview.log, "exception") as logged:
            with mock.patch("app.lineupview.output.numbered", side_effect=RuntimeError("boom")):
                lineupview.build(cfg, {}, None)
                lineupview.build(cfg, {}, None)
                self.assertEqual(logged.call_count, 1)
            lineupview.build(cfg, {}, None)   # numbers again: the streak clears
            with mock.patch("app.lineupview.output.numbered", side_effect=RuntimeError("boom")):
                lineupview.build(cfg, {}, None)
                self.assertEqual(logged.call_count, 2)


    def test_an_unrelated_source_with_an_hls_sounding_id_is_other_tuners(self):
        # Rounds 26/31: a TS-only lineup never registered M3U-coax<id>hls, so a user's own source
        # with that DeviceID is another tuner, not this lineup's retired part (its channels carry
        # no coax ids).
        cfg = config([channel(1, "Raccoon News", "40")], [{"id": "main", "channels": [1]}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News")),
            device("M3U-coaxmainhls", theirs("9", "9", "Other Thing"))])
        self.assertEqual(view["extra"], [])
        self.assertEqual([o["source"] for o in view["others"]], ["M3U-coaxmainhls"])

    def test_direct_hls_flag_alone_does_not_claim_an_unrelated_hls_source(self):
        # Round 34: a TS-only lineup with direct_hls on never created an HLS source; an unrelated
        # source with that DeviceID and non-coax channel ids stays another tuner.
        cfg = config([channel(1, "Raccoon News", "40")], [{"id": "main", "channels": [1], "direct_hls": True}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News")),
            device("M3U-coaxmainhls", theirs("9", "9", "Other Thing"))])
        self.assertEqual(view["extra"], [])
        self.assertEqual([o["source"] for o in view["others"]], ["M3U-coaxmainhls"])

    def test_a_retired_hls_source_is_claimed_after_a_channel_leaves_the_lineup(self):
        # Round 30: the removed member is still a registered coax channel, so the old HLS source
        # is this lineup's retired part, not another tuner.
        cfg = config([channel(1, "Raccoon News", "40"), channel(2, "Cat Court", "41")],
                     [{"id": "main", "channels": [2], "direct_hls": False}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-2", "41", "Cat Court")),
            device("M3U-coaxmainhls", theirs("coax-1", "40", "Raccoon News"),
                   theirs("coax-2", "41", "Cat Court"))])
        self.assertEqual(view["others"], [])
        self.assertEqual(view["extra"], [
            {"lineup": "main", "id": "coax-1", "number": "40", "name": "Raccoon News", "retired": "hls"},
            {"lineup": "main", "id": "coax-2", "number": "41", "name": "Cat Court", "retired": "hls"}])

    def test_a_retired_hls_source_is_claimed_after_a_channel_is_deleted(self):
        # Rounds 31/39: channel 1 was deleted from coax entirely; the recorded hls_key association
        # (saved when the part was Added) claims the source for this lineup instead of a tuner.
        cfg = config([channel(2, "Cat Court", "41")],
                     [{"id": "main", "channels": [2], "direct_hls": False,
                       "dvr": {"key": "coaxmain", "hls_key": "M3U-coaxmainhls"}}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-2", "41", "Cat Court")),
            device("M3U-coaxmainhls", theirs("coax-1", "40", "Raccoon News"),
                   theirs("coax-2", "41", "Cat Court"))])
        self.assertEqual(view["others"], [])
        self.assertEqual(view["extra"], [
            {"lineup": "main", "id": "coax-1", "number": "40", "name": "Raccoon News", "retired": "hls"},
            {"lineup": "main", "id": "coax-2", "number": "41", "name": "Cat Court", "retired": "hls"}])

    def test_a_retired_hls_source_is_claimed_by_its_own_channels_evidence(self):
        # Round 26: direct_hls turned off, but the HLS source on the DVR carries only this
        # lineup's own channels (coax registered it for them): still its retired part, not
        # another tuner's.
        cfg = config([channel(1, "Raccoon News", "40")], [{"id": "main", "channels": [1], "direct_hls": False}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News")),
            device("M3U-coaxmainhls", theirs("coax-1", "40", "Raccoon News"))])
        self.assertEqual(view["extra"], [{"lineup": "main", "id": "coax-1", "number": "40",
                                          "name": "Raccoon News", "retired": "hls"}])
        self.assertEqual(view["others"], [])

    def test_not_sent_reasons(self):
        channels = [channel(1, "Sent"), channel(2, "Slot 02", enabled=False), channel(3, "Off", enabled=False),
                    channel(4, "Gone Provider", providers=("p2",)), channel(5, "Loose"), channel(6, "Parked")]
        cfg = config(channels, [{"id": "main", "channels": [1, 2, 3, 4]},
                                {"id": "off", "enabled": False, "channels": [1, 6]}],
                     [{"id": "p1"}, {"id": "p2", "enabled": False}])
        self.assertEqual(lineupview.build(cfg, {}, None)["not_sent"],
                         {"2": "event", "3": "off", "4": "providers_off", "5": "no_lineup", "6": "lineups_off"})

    def test_not_sent_many_loose_channels(self):
        channels = [channel(i, "Loose %d" % i) for i in range(10, 60)]
        cfg = config(channels, [{"id": "main", "channels": []}])
        self.assertEqual(lineupview.build(cfg, {}, None)["not_sent"],
                         {str(i): "no_lineup" for i in range(10, 60)})

    @mock.patch.object(lineupview, "_numbering_failed", new_callable=set)
    def test_one_lineup_that_will_not_number_does_not_fail_the_view(self, _failed):
        cfg = config([channel(1, "Raccoon News", "40"), channel(2, "Cat Court", "41")])
        with mock.patch.object(lineupview.output, "numbered", side_effect=RuntimeError("boom")):
            with self.assertLogs("app.lineupview", level="ERROR"):
                view = lineupview.build(cfg, {}, None)
        rows = [r for r in view["rows"] if not r["game"]]
        self.assertEqual([(r["channel"], r["key"].split(":")[1], r["number"]) for r in rows],
                         [(1, "coax-1", "40"), (2, "coax-2", "41")])


class Dvr(Case):
    def test_dvr_differences(self):
        cfg = config([channel(1, "Raccoon News", "40", "111"), channel(2, "Cat Court", "41", "222"),
                      channel(3, "Comedy Cats", "42", "333"), channel(4, "Dog Days", "43"),
                      channel(5, 'The "Best" Cats', "44")])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News", "111"),
                   theirs("coax-2", "99", "Cat Court", "222"), theirs("coax-3", "42", "Comedy Dogs", "999"),
                   theirs("coax-5", "44", "The 'Best' Cats", "555"),   # Round 22: numeric station, channel has none: never compared
                   theirs("coax-game-6000", "6000", "Raccoons at Cats", "coax-game-6000"),
                   theirs("coax-77", "77", "Stale")),
            device("M3U-coaxgone", theirs("coax-9", "9", "Left Over")),
            device("AB12", {"GuideNumber": "2.1", "GuideName": "KCAT", "Station": "555"}, FriendlyName="Tuner"),
        ])
        self.assertTrue(view["checked"])
        self.assertGreater(view["checked_at"], 0)
        self.assertEqual({r["key"].split(":")[1]: r["diff"] for r in view["rows"]},
                         {"coax-1": [], "coax-2": ["number"], "coax-3": ["name", "station"], "coax-4": ["missing"],
                          "coax-5": [], "coax-game-6000": []})
        self.assertEqual(view["extra"], [{"lineup": "main", "id": "coax-77", "number": "77", "name": "Stale"}])
        # A deleted lineup's source is no longer claimed as coax's (its DeviceID could be anyone's):
        # it reads as another tuner, under its DeviceID when it has no friendly name.
        self.assertEqual(view["others"], [{"source": "M3U-coaxgone", "number": "9", "name": "Left Over", "station": ""},
                                          {"source": "Tuner", "number": "2.1", "name": "KCAT", "station": "555"}])

    def test_not_checked(self):
        view = lineupview.build(config([channel(1, "Raccoon News", "40")]), {}, None)
        self.assertIs(view["checked"], False)
        self.assertEqual((view["checked_at"], view["extra"], view["others"]), (0, [], []))
        self.assertEqual([r["diff"] for r in view["rows"]], [[], []])
        self.assertTrue(view["lineups"][0]["added"])    # not read: nothing says it was never added

    def test_lineup_not_added(self):
        view = lineupview.build(config([channel(1, "Raccoon News", "40")]), {}, [])
        self.assertIs(view["lineups"][0]["added"], False)
        self.assertEqual([r["diff"] for r in view["rows"]], [[], []])

    def test_numbers_not_compared(self):
        cfg = config([channel(1, "Raccoon News", "40"), channel(2, "Cat Court")])
        dvr = [device("M3U-coaxmain", theirs("coax-1", "1", "Raccoon News"), theirs("coax-2", "2", "Cat Court"),
                      theirs("coax-game-6000", "3", "Raccoons at Cats"))]
        rows = lineupview.build(cfg, {}, dvr)["rows"]
        self.assertEqual([r["diff"] for r in rows], [["number"], [], ["number"]])
        cfg["lineups"][0]["dvr"] = {"numbering": "ignore"}
        self.assertEqual([r["diff"] for r in lineupview.build(cfg, {}, dvr)["rows"]], [[], [], []])

    def test_ignore_numbering_shows_the_dvr_numbers(self):
        # Under "ignore" the row carries the number Channels DVR assigns (its start number plus the
        # channel's place), even though no number diff is ever reported for such a lineup.
        cfg = config([channel(1, "Raccoon News", "40"), channel(2, "Cat Court")])
        dvr = [device("M3U-coaxmain", theirs("coax-1", "1", "Raccoon News"), theirs("coax-2", "2", "Cat Court"),
                      theirs("coax-game-6000", "3", "Raccoons at Cats"))]
        cfg["lineups"][0]["dvr"] = {"numbering": "ignore", "start_number": "500"}
        rows = lineupview.build(cfg, {}, dvr)["rows"]
        self.assertEqual([r["number"] for r in rows], ["500", "501", "502"])
        self.assertEqual([r["diff"] for r in rows], [[], [], []])

    def test_ignore_numbering_lineup_note(self):
        cfg = config([channel(1, "Raccoon News", "40"), channel(2, "Cat Court")])
        dvr = [device("M3U-coaxmain", theirs("coax-1", "1", "Raccoon News"), theirs("coax-2", "2", "Cat Court"),
                      theirs("coax-game-6000", "3", "Raccoons at Cats"))]
        cfg["lineups"][0]["dvr"] = {"numbering": "ignore", "start_number": "500"}
        view = lineupview.build(cfg, {}, dvr)
        self.assertEqual(view["lineups"][0]["number_note"], "DVR numbers")
        self.assertEqual([r["number"] for r in view["rows"]], ["500", "501", "502"])

    def test_source_limit_applies_per_part_in_playlist_order(self):
        cfg = config([Split.hls(1, "A", "1", "111"), Split.ts(2, "B", "2", "222"),
                      Split.hls(3, "C", "3", "333")],
                     [{"id": "main", "channels": [1, 2, 3], "direct_hls": True}])
        devices = [device("M3U-coaxmain"), device("M3U-coaxmainhls")]
        with mock.patch.object(lineupview, "SOURCE_LIMIT", 2):
            self.assertNotIn("over_limit", lineupview.build(cfg, {}, devices)["lineups"][0])
        with mock.patch.object(lineupview, "SOURCE_LIMIT", 1):
            for absent in ([], None, devices[:1]):
                self.assertNotIn("over_limit", lineupview.build(cfg, {}, absent)["lineups"][0])
            view = lineupview.build(cfg, {}, devices)
        self.assertEqual(view["lineups"][0]["source_limit"], 1)
        self.assertEqual(view["lineups"][0]["over_limit"], 2)
        self.assertEqual([r["channel"] for r in view["rows"] if r["diff"]], [1, 2])

    def test_ignore_numbering_counts_places_per_part(self):
        # Round 22: under "ignore" on a split lineup, the TS part starts at the shared start and
        # HLS follows it: HLS channels 702/703 in their order, the TS channel and the game (TS
        # part) 700/701 in theirs, never one counter across parts.
        cfg = config([Split.hls(1, "HLS Cats", "40", "111"), Split.ts(2, "TS Cats", "41", "222"),
                      Split.hls(3, "HLS Dogs", "42", "333")],
                     [{"id": "main", "name": "Main", "channels": [1, 2, 3], "direct_hls": True,
                       "dvr": {"numbering": "ignore", "start_number": "700"}}])
        view = lineupview.build(cfg, {}, [device("M3U-coaxmain", theirs("coax-2", "700", "TS Cats", "222"),
                                                  theirs("coax-game-6000", "701", "Raccoons at Cats")),
                                          device("M3U-coaxmainhls", theirs("coax-1", "702", "HLS Cats", "111"),
                                                  theirs("coax-3", "703", "HLS Dogs", "333"))])
        self.assertEqual({r["key"]: r["number"] for r in view["rows"]},
                         {"main:coax-1": "702", "main:coax-2": "700", "main:coax-3": "703",
                          "main:coax-game-6000": "701"})
        self.assertEqual([r["diff"] for r in view["rows"]], [[], [], [], []])

    def test_station_that_is_no_number_is_not_compared(self):
        cfg = config([channel(1, "Raccoon News", "40", "raccoon.us")])
        dvr = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News", "coax-1"),
                      theirs("coax-game-6000", "6000", "Raccoons at Cats"))]
        self.assertEqual(lineupview.build(cfg, {}, dvr)["rows"][0]["diff"], [])

    def test_numbers_compared_as_numbers(self):
        cfg = config([channel(1, "Raccoon News", "01"), channel(2, "Cat Court", "4.1"), channel(3, "Dog Days", "5")])
        dvr = [device("M3U-coaxmain", theirs("coax-1", "1", "Raccoon News"), theirs("coax-2", "4.01", "Cat Court"),
                      theirs("coax-3", "", "Dog Days"), theirs("coax-game-6000", "6000", "Raccoons at Cats"))]
        self.assertEqual([r["diff"] for r in lineupview.build(cfg, {}, dvr)["rows"]],
                         [[], ["number"], ["number"], []])

    def test_malformed_devices_are_an_error_not_an_empty_source(self):
        # A source whose channel list could not be read must fail the check, not read as a source
        # with no channels (which would mark every expected channel missing and offer a Sync).
        ok = [{"DeviceID": "A", "Channels": [{"ID": "1"}]}, {"DeviceID": "C"},
              # Round 28: an HDHomeRun tuner's channels carry no ID; GuideNumber is their identity.
              {"DeviceID": "H", "Channels": [{"GuideNumber": "2.1", "GuideName": "KTVU-HD"}]}]
        with mock.patch("app.channels_dvr._call", return_value=ok):
            got = channels_dvr.devices({})
        self.assertEqual([d["Channels"] for d in got],
                         [[{"ID": "1"}], [], [{"GuideNumber": "2.1", "GuideName": "KTVU-HD"}]])
        lineupview.build(config([channel(1, "Raccoon News")]), {}, got)
        # Round 19: a record without a usable DeviceID is malformed too (it would index under
        # "None"); an identified source with no channels (above, {"DeviceID": "C"}) stays valid.
        for bad in ([{"DeviceID": "B", "Channels": "x"}], [{"DeviceID": "B", "Channels": ["x"]}], ["x"],
                    [{"Channels": []}], [{"DeviceID": "  ", "Channels": []}],
                    # Round 28: a channel record with neither an ID nor a GuideNumber has no identity.
                    [{"DeviceID": "B", "Channels": [{"GuideName": "X"}]}]):
            with mock.patch("app.channels_dvr._call", return_value=bad):
                with self.assertRaises(channels_dvr.DvrError):
                    channels_dvr.devices({})

    def test_dvr_names_are_coerced_to_text(self):
        view = lineupview.build(config([channel(1, "Raccoon News", "40")]), {}, [
            device("M3U-coaxmain", theirs("coax-1", "40", {"odd": 1}), theirs("coax-77", "77", 99)),
            device("AB12", {"GuideNumber": "2.1", "GuideName": 42, "Station": "555"}, FriendlyName={"odd": 1}),
            device("CD34", {"GuideNumber": "3.1", "GuideName": "KCAT"}, FriendlyName=7)])
        self.assertEqual(view["rows"][0]["diff"], ["name"])
        self.assertEqual(view["extra"], [{"lineup": "main", "id": "coax-77", "number": "77", "name": ""}])
        self.assertEqual(view["others"], [{"source": "AB12", "number": "2.1", "name": "", "station": "555"},
                                          {"source": "CD34", "number": "3.1", "name": "KCAT", "station": ""}])
        for row in view["extra"] + view["others"]:
            self.assertIsInstance(row["name"], str)

    def test_nonstring_guide_name_differs(self):
        # A non-string GuideName reads as "" (as in extra/others), so int 42 differs from a channel sent as "42".
        cfg = config([channel(1, "42", "40"), channel(2, "Raccoon News", "41")])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-1", "40", 42), theirs("coax-2", "41", {"odd": 1}),
                   theirs("coax-game-6000", "6000", "Raccoons at Cats"))])
        self.assertEqual([r["diff"] for r in view["rows"]], [["name"], ["name"], []])


class Split(Case):
    @staticmethod
    def hls(cid, name, number="", station=""):
        ch = channel(cid, name, number, station)
        ch["streams"] = [{"provider": "p1", "stream_id": str(cid), "format": "hls",
                          "url": "https://example.invalid/%d.m3u8" % cid}]
        return ch

    @staticmethod
    def ts(cid, name, number="", station=""):
        ch = channel(cid, name, number, station)
        ch["streams"] = [{"provider": "p1", "stream_id": str(cid), "format": "ts",
                          "url": "https://example.invalid/%d.ts" % cid}]
        return ch

    def test_split_lineup_checks_each_part(self):
        cfg = config([self.hls(1, "HLS Cats", "40", "111"), self.ts(2, "TS Cats", "41", "222")],
                     [{"id": "main", "name": "Main", "channels": [1, 2], "direct_hls": True}])
        game = theirs("coax-game-6000", "6000", "Raccoons at Cats")
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-2", "41", "TS Cats", "222"), game),
            device("M3U-coaxmainhls", theirs("coax-1", "40", "HLS Cats", "111"))])
        self.assertEqual({r["key"]: r["diff"] for r in view["rows"]},
                         {"main:coax-1": [], "main:coax-2": [], "main:coax-game-6000": []})
        self.assertEqual((view["extra"], view["others"]), ([], []))
        self.assertTrue(view["lineups"][0]["added"])
        # A difference in the HLS part is seen against the HLS source, and a channel in the wrong part is extra.
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-2", "41", "TS Cats", "222"), game),
            device("M3U-coaxmainhls", theirs("coax-1", "40", "HLS Dogs", "111"),
                   theirs("coax-2", "41", "TS Cats", "222"))])
        self.assertEqual({r["key"]: r["diff"] for r in view["rows"]},
                         {"main:coax-1": ["name"], "main:coax-2": [], "main:coax-game-6000": []})
        self.assertEqual(view["extra"], [{"lineup": "main", "id": "coax-2", "number": "41", "name": "TS Cats"}])

    def test_a_lineup_with_every_part_refused_reads_as_not_added(self):
        # Rounds 37-40: strip-equal TS lineups share one source: the earlier lineup owns it
        # (reads added, rows compared), the later is refused and reads not added (never
        # vacuously added), and no row carries a missing badge.
        cfg = config([channel(1, "Raccoon News", "40")],
                     [{"id": "news", "name": "News", "channels": [1]},
                      {"id": "ne_ws", "name": "Ne Ws", "channels": [1]}])
        view = lineupview.build(cfg, {}, [device("M3U-coaxnews", theirs("coax-1", "40", "Raccoon News"))])
        self.assertEqual({l["id"]: l["added"] for l in view["lineups"]}, {"news": True, "ne_ws": False})
        self.assertEqual([r["diff"] for r in view["rows"] if r["channel"] == 1], [[], []])
        # Round 42: with no DVR read at all the all-refused lineup still never reads added
        # (the owner's writable part stays optimistically added).
        unread = lineupview.build(cfg, {}, None)
        self.assertEqual({l["id"]: l["added"] for l in unread["lineups"]}, {"news": True, "ne_ws": False})

    def test_a_partly_refused_lineup_missing_its_other_part_reads_not_added(self):
        # Round 40: news's HLS part is refused (news-hls owns the key) and its TS source is
        # absent from the DVR: not added, with the missing part named for the header.
        cfg = config([self.hls(1, "HLS Cats", "40", "111"), self.ts(2, "TS Cats", "41", "222"),
                      self.ts(3, "Other Dogs", "42", "333")],
                     [{"id": "news", "name": "News", "channels": [1, 2], "direct_hls": True},
                      {"id": "news-hls", "name": "News HLS", "channels": [3]}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxnewshls", theirs("coax-3", "42", "Other Dogs", "333"))])
        lineups = {l["id"]: l for l in view["lineups"]}
        self.assertFalse(lineups["news"]["added"])
        self.assertEqual(lineups["news"].get("missing"), ["ts"])
        self.assertTrue(lineups["news"].get("refused"))
        self.assertTrue(lineups["news-hls"]["added"])

    def test_a_source_shared_by_two_lineups_attributes_extras_once(self):
        # Round 28: split "news" and the lineup "news-hls" read the same DVR source
        # (M3U-coaxnewshls): neither reports the other's channels as extras, and a stray
        # channel in the shared source is attributed once, to the first claiming lineup.
        cfg = config([self.hls(1, "HLS Cats", "40", "111"), self.ts(2, "TS Cats", "41", "222"),
                      self.ts(3, "Other Dogs", "42", "333")],
                     [{"id": "news", "name": "News", "channels": [1, 2], "direct_hls": True},
                      {"id": "news-hls", "name": "News HLS", "channels": [3]}])
        game = theirs("coax-game-6000", "6000", "Raccoons at Cats")
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxnews", theirs("coax-2", "41", "TS Cats", "222"), game),
            device("M3U-coaxnewshls", theirs("coax-1", "40", "HLS Cats", "111"),
                   theirs("coax-3", "42", "Other Dogs", "333"), theirs("coax-9", "99", "Stray Thing"), game)])
        self.assertEqual({r["key"]: r["diff"] for r in view["rows"]},
                         {"news:coax-1": [], "news:coax-2": [], "news:coax-game-6000": [],
                          "news-hls:coax-3": [], "news-hls:coax-game-6000": []})
        # Round 35: the refused part claims nothing, so entries in the shared source that the
        # owner does not send are the owner's extras (its Sync can clear them).
        self.assertEqual(view["extra"], [
            {"lineup": "news-hls", "id": "coax-1", "number": "40", "name": "HLS Cats"},
            {"lineup": "news-hls", "id": "coax-9", "number": "99", "name": "Stray Thing"}])
        self.assertEqual(view["others"], [])
        # Round 36: a refused part no longer hides the lineup's real part: news reads added via
        # its TS source (its HLS rows simply carry no diffs), and so does the owner.
        self.assertEqual({l["id"]: l["added"] for l in view["lineups"]},
                         {"news": True, "news-hls": True})

    def test_split_missing_part_is_not_added(self):
        cfg = config([self.hls(1, "HLS Cats", "40", "111"), self.ts(2, "TS Cats", "41", "222")],
                     [{"id": "main", "name": "Main", "channels": [1, 2], "direct_hls": True}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-2", "41", "TS Cats", "222"),
                   theirs("coax-game-6000", "6000", "Raccoons at Cats"))])
        self.assertIs(view["lineups"][0]["added"], False)
        self.assertEqual([r["diff"] for r in view["rows"]], [[], [], []])

    def test_a_partly_missing_lineup_shows_no_row_diffs(self):
        # The HLS part exists and its channel differs there, but the lineup is not added (the TS part
        # is missing): no per-row badges, which nobody counts and no Sync is offered for.
        cfg = config([self.hls(1, "HLS Cats", "40", "111"), self.ts(2, "TS Cats", "41", "222")],
                     [{"id": "main", "name": "Main", "channels": [1, 2], "direct_hls": True}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmainhls", theirs("coax-1", "40", "HLS Dogs", "111"))])
        self.assertIs(view["lineups"][0]["added"], False)
        self.assertEqual([r["diff"] for r in view["rows"]], [[], [], []])

    def test_all_hls_lineup_is_one_source(self):
        cfg = config([self.hls(1, "HLS Cats", "40", "111"), self.hls(2, "HLS Dogs", "41", "222")],
                     [{"id": "main", "name": "Main", "channels": [1, 2], "direct_hls": True}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-1", "40", "HLS Cats", "111"),
                   theirs("coax-2", "41", "HLS Dogs", "222"))])
        self.assertEqual([(r["key"], r["diff"]) for r in view["rows"]],
                         [("main:coax-1", []), ("main:coax-2", [])])
        self.assertTrue(view["lineups"][0]["added"])

    def test_a_lineup_that_stopped_splitting_leaves_its_hls_source_as_its_extra(self):
        # The lineup is still on, but no longer splits: Channels DVR still lists its old hls source.
        # Those channels are extras of this lineup, not another tuner's.
        cfg = config([self.ts(2, "TS Cats", "41", "222")],
                     [{"id": "main", "name": "Main", "channels": [2], "direct_hls": True,
                       "dvr": {"key": "coaxmain", "hls_key": "M3U-coaxmainhls"}}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-2", "41", "TS Cats", "222")),
            device("M3U-coaxmainhls", theirs("coax-1", "40", "HLS Cats", "111"))])
        self.assertTrue(view["lineups"][0]["added"])
        self.assertEqual(view["extra"], [{"lineup": "main", "id": "coax-1", "number": "40", "name": "HLS Cats",
                                          "retired": "hls"}])
        self.assertEqual(view["others"], [])

    def test_stale_hls_source_keeps_its_lineup(self):
        cfg = config([self.hls(1, "HLS Cats", "40", "111"), self.ts(2, "TS Cats", "41", "222")],
                     [{"id": "main", "name": "Main", "channels": [1, 2], "direct_hls": True, "enabled": False}])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-2", "41", "TS Cats", "222")),
            device("M3U-coaxmainhls", theirs("coax-1", "40", "HLS Cats", "111"))])
        self.assertEqual(view["extra"], [
            {"lineup": "main", "id": "coax-2", "number": "41", "name": "TS Cats"},
            {"lineup": "main", "id": "coax-1", "number": "40", "name": "HLS Cats", "retired": "hls"}])
        self.assertEqual(view["others"], [])


class Matches(Case):
    def test_station_matches(self):
        def stream(sid, name, station="", group="News"):
            return {"stream_id": sid, "name": name, "station_id": station, "group": group}

        cfg = config([channel(1, "Raccoon News", station="111"), channel(2, "Cat Court", station="222",
                                                                        providers=("p1", "p2")),
                      channel(3, "No Station")],
                     providers=[{"id": "p1", "groups": ["News"]}, {"id": "p2", "groups": ["News"]},
                                {"id": "p3", "groups": ["News"], "enabled": False}])
        # p2's streams carry station_id, the FastChannels catalog shape (xtream, m3u and hdhomerun catalogs
        # carry tvg_id instead, which is not a Gracenote station id here).
        catalogs = {"p1": {"streams": [stream("1", "Own", "111")]},
                    "p2": {"streams": [stream("9", "Raccoon News"), stream("8", "Unpicked", "111", "Other"),
                                       stream("7", "RN West", "111"), stream("6", "RN East", "111"),
                                       stream("5", "Cat Court", "222")]},
                    "p3": {"streams": [stream("4", "Switched Off", "111")]}}
        self.assertEqual(lineupview.build(cfg, catalogs, None)["matches"],
                         {"1": {"p2": [{"stream_id": "7", "name": "RN West"}, {"stream_id": "6", "name": "RN East"}]}})

    def test_matches_skip_unplayable_and_event_group_streams(self):
        def stream(sid, name, station="111", group="News", **more):
            return {"stream_id": sid, "name": name, "station_id": station, "group": group, **more}

        cfg = config([channel(1, "Raccoon News", station="111")],
                     providers=[{"id": "p1", "groups": ["News"]},
                                {"id": "p2", "groups": ["News", "PPV"], "event_groups": {"PPV": {"kind": "slots"}}}])
        catalogs = {"p2": {"streams": [stream("9", "Dead", fc_state="drm"),
                                       stream("8", "Event", group="PPV"),
                                       stream("7", "Good")]}}
        self.assertEqual(lineupview.build(cfg, catalogs, None)["matches"],
                         {"1": {"p2": [{"stream_id": "7", "name": "Good"}]}})

    def test_a_coaxbackup_source_is_another_tuner_not_a_stale_lineup(self):
        # A user's own M3U source whose key starts with "coax" is not coax's: prefix matching would
        # claim it as (lineupless) extra; the exact device shape lets it stay another tuner.
        cfg = config([channel(1, "Raccoon News", "40")])
        view = lineupview.build(cfg, {}, [
            device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News")),
            device("M3U-coaxbackup", theirs("x-1", "1", "Other Thing"), FriendlyName="Backup")])
        self.assertEqual(view["extra"], [])
        self.assertEqual(view["others"], [{"source": "Backup", "number": "1", "name": "Other Thing", "station": ""}])


class Served(unittest.TestCase):
    def serve(self, dvr_url, hub=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(catalog, "DATA_DIR", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)
        store = configmod.ConfigStore(os.path.join(tmp.name, "config.json"))
        store.load()
        store.update(lambda cfg: cfg.update(
            channels_dvr={"url": dvr_url},
            providers=[{"id": "p1", "name": "One", "type": "xtream", "server": "http://host.example", "groups": ["News"],
                        "lines": [{"id": "l1", "name": "Line", "username": "u", "password": "p"}]}],
            channels=[channel(1, "Raccoon News", "40")],
            lineups=[{"id": "main", "name": "Main", "channels": [1]}]))
        app = servermod.App(store, hub, servermod.RingLogHandler(50))
        httpd = servermod.make_server(app, "127.0.0.1", 0)
        # Let server_close wait for audit writes before the temporary directory goes away.
        httpd.daemon_threads = False
        self.app, self.httpd = app, httpd
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
        url = "http://127.0.0.1:%d/api/lineupview" % httpd.server_address[1]
        self.store, self.base = store, "http://127.0.0.1:%d" % httpd.server_address[1]

        def get():
            with urllib.request.urlopen(url, timeout=30) as resp:
                self.assertEqual(resp.status, 200)
                return json.load(resp)

        return get


class Route(Served):
    def test_route_survives_a_dead_dvr(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        view = self.serve("http://someuser:hunter2@127.0.0.1:%d" % port)()
        self.assertEqual((view["checked"], view["checked_at"]), (False, 0))
        self.assertIn("could not reach Channels DVR", view["error"])
        self.assertNotIn("hunter2", view["error"])
        self.assertEqual([(r["channel"], r["number"], r["diff"]) for r in view["rows"]], [(1, "40", [])])

    def test_route_keeps_the_dvr_answer(self):
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")
        with mock.patch("app.channels_dvr.devices", return_value=answer) as read:
            first, second = get(), get()
        self.assertEqual(read.call_count, 1)
        self.assertTrue(first["checked"] and second["checked"])
        self.assertEqual(first["checked_at"], second["checked_at"])
        self.assertEqual(first["rows"][0]["diff"], [])

    def test_route_discards_a_read_the_dvr_changed_during(self):
        # Round 13: Settings pointing at another DVR (or the output switched off) while devices()
        # waits must not compare the new config with the old server's channels as a checked view.
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")

        def swapped(_cfg):
            self.store.update(lambda cfg: cfg["channels_dvr"].update(url="http://other.example:8089"))
            return answer

        with mock.patch("app.channels_dvr.devices", side_effect=swapped):
            view = get()
        self.assertEqual((view["checked"], view["checked_at"], view["error"]), (False, 0, ""))

    def test_route_discards_a_failed_read_the_dvr_changed_during(self):
        # Round 14: a read that failed against the old address is discarded with its error when
        # Settings move mid-read, never reported against the new config.
        get = self.serve("http://dvr.example:8089")

        def swapped(_cfg):
            self.store.update(lambda cfg: cfg["channels_dvr"].update(url="http://other.example:8089"))
            raise channels_dvr.DvrError("could not reach Channels DVR")

        with mock.patch("app.channels_dvr.devices", side_effect=swapped):
            view = get()
        self.assertEqual((view["checked"], view["checked_at"], view["error"]), (False, 0, ""))

    def test_route_retries_a_failed_devices_read_instead_of_serving_its_error(self):
        # Round 15: a failed read is never fresh, so the next request (the page's recheck seconds
        # later) really reads again instead of re-serving the cached error for 30 s.
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")
        calls = []

        def flaky(_cfg):
            calls.append(1)
            if len(calls) == 1:
                raise channels_dvr.DvrError("could not reach Channels DVR")
            return answer

        real, base, offset = time.time, [time.time()], [0.0]
        with mock.patch("app.channels_dvr.devices", side_effect=flaky), \
                mock.patch("app.server.time.time", lambda: base[0] + offset[0]), \
                mock.patch("app.server.time.monotonic", lambda: base[0] + offset[0]):
            first = get()
            # Round 17/18/23: the failure is cached for 3 s, half the 6 s recheck; advance the
            # controlled clock 4 s so the next request really retries (past the window, inside
            # one recheck interval) without relying on wall-clock scheduling.
            offset[0] = 4
            second = get()
        self.assertEqual((first["checked"], first["error"] != ""), (False, True))
        self.assertEqual((second["checked"], second["error"]), (True, ""))
        self.assertEqual(len(calls), 2)

    def test_route_shares_a_failed_devices_read_within_its_short_window(self):
        # Round 18: a second request inside the 3 s failure window reuses the cached error
        # without reading Channels DVR again (concurrent requests share one failed read).
        get = self.serve("http://dvr.example:8089")
        calls = []

        def down(_cfg):
            calls.append(1)
            raise channels_dvr.DvrError("could not reach Channels DVR")

        # Round 23: the freshness clock is frozen, so the second request is inside the window
        # by construction, not by scheduling luck.
        real, base, offset = time.time, [time.time()], [0.0]
        with mock.patch("app.channels_dvr.devices", side_effect=down), \
                mock.patch("app.server.time.time", lambda: base[0] + offset[0]), \
                mock.patch("app.server.time.monotonic", lambda: base[0] + offset[0]):
            first, second = get(), get()
        self.assertEqual(len(calls), 1)
        self.assertEqual((first["checked"], second["checked"]), (False, False))
        self.assertEqual(first["error"], second["error"])
        self.assertNotEqual(first["error"], "")

    def test_route_retries_a_read_a_push_invalidated(self):
        # Round 19: a push landing during the /devices read invalidates that answer for the
        # response too (not only the cache): the handler reads once more and reports the fresh
        # answer as checked, without a spurious difference.
        fresh = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")
        calls = []

        def read(_cfg):
            calls.append(1)
            if len(calls) == 1:
                self.app.dvr_devices_gen += 1   # a push landed while this read was in flight
                # Round 20: a distinguishable pre-push answer (wrong number), so returning it
                # instead of the retry fails the diff/added assertions below.
                return [device("M3U-coaxmain", theirs("coax-1", "99", "Raccoon News"))]
            return fresh

        with mock.patch("app.channels_dvr.devices", side_effect=read):
            view = get()
        self.assertEqual(len(calls), 2)
        self.assertTrue(view["checked"])
        self.assertTrue(view["lineups"][0]["added"])
        self.assertEqual(view["rows"][0]["diff"], [])

    def test_route_reports_unchecked_when_a_push_lands_during_both_reads(self):
        # Round 20: a push during the retry too leaves no current answer: the view is unchecked
        # with no error, and nothing from either read is cached.
        get = self.serve("http://dvr.example:8089")
        calls = []

        def read(_cfg):
            calls.append(1)
            self.app.dvr_devices_gen += 1   # a push lands during every read
            return [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]

        with mock.patch("app.channels_dvr.devices", side_effect=read):
            view = get()
        self.assertEqual(len(calls), 2)
        self.assertEqual((view["checked"], view["checked_at"], view["error"]), (False, 0, ""))
        self.assertIsNone(self.app.dvr_devices)

    def test_route_expires_a_cached_success_after_its_ttl(self):
        # Round 22/23: a cached success is served inside 30 s (29 s: no new read) and re-read
        # past it (31 s), with the freshness clock controlled so scheduling cannot flake it.
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")
        calls = []

        def read(_cfg):
            calls.append(1)
            return answer

        real, base, offset = time.time, [time.time()], [0.0]
        with mock.patch("app.channels_dvr.devices", side_effect=read), \
                mock.patch("app.server.time.time", lambda: base[0] + offset[0]), \
                mock.patch("app.server.time.monotonic", lambda: base[0] + offset[0]):
            first = get()
            offset[0] = 29
            at29 = get()
            self.assertTrue(at29["checked"])
            self.assertEqual(len(calls), 1)
            # Round 28: the cached answer keeps the first read's timestamp, not the serving time.
            self.assertEqual(at29["checked_at"], first["checked_at"])
            offset[0] = 31
            at31 = get()
            self.assertTrue(at31["checked"])
            self.assertEqual(len(calls), 2)
            self.assertGreater(at31["checked_at"], first["checked_at"])

    def test_route_discards_a_read_when_the_dvr_output_switches_off_mid_read(self):
        # Round 22: switching the DVR output off while devices() waits discards its answer
        # (the is_on half of the identity recheck), reported unchecked with no error.
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")

        def switched_off(_cfg):
            # Round 23: the output switch off, URL retained (exercises the is_on half, not the
            # address-change guard the sibling test covers).
            self.store.update(lambda cfg: cfg["channels_dvr"].update(enabled=False))
            return answer

        with mock.patch("app.channels_dvr.devices", side_effect=switched_off):
            view = get()
        self.assertEqual((view["checked"], view["checked_at"], view["error"]), (False, 0, ""))


    def test_route_reports_unchecked_when_a_push_lands_during_the_build(self):
        # Round 26: a push landing while the view is built invalidates the checked comparison
        # just as one landing during the read does: the answer is rebuilt unchecked.
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")
        real_build = lineupview.build
        calls = []

        def bump(cfg, catalogs, devices, numbered_cfg=None):
            calls.append(1)
            if len(calls) == 1:
                self.app.dvr_devices_gen += 1   # a push lands while the rows are built
            return real_build(cfg, catalogs, devices, numbered_cfg)

        with mock.patch("app.channels_dvr.devices", return_value=answer), \
                mock.patch("app.lineupview.build", side_effect=bump):
            view = get()
        self.assertEqual(len(calls), 2)   # rebuilt without the device answer
        self.assertEqual((view["checked"], view["checked_at"], view["error"]), (False, 0, ""))
        self.assertEqual(view["rows"][0]["diff"], [])

    def test_route_clears_a_superseded_cached_error_after_a_push_during_the_build(self):
        # Rounds 29/31: the generation recheck after the build covers failures too: a cached DVR
        # error from before a push that lands during the build is not reported against the new
        # generation (the comparison is unchecked, error cleared). The freshness clock is frozen
        # so the cached failure cannot expire between the two requests.
        get = self.serve("http://dvr.example:8089")
        calls = []

        def down(_cfg):
            calls.append(1)
            raise channels_dvr.DvrError("dvr down")

        real_build = lineupview.build

        def bump(cfg, catalogs, devices, numbered_cfg=None):
            self.app.dvr_devices_gen += 1   # a push lands while the (unchecked) rows are built
            return real_build(cfg, catalogs, devices, numbered_cfg)

        with mock.patch("app.server.time.time", return_value=1000.0), \
                mock.patch("app.server.time.monotonic", return_value=1000.0), \
                mock.patch("app.channels_dvr.devices", side_effect=down):
            first = get()   # caches the failure at the current generation
            self.assertIn("dvr down", first["error"])
            with mock.patch("app.lineupview.build", side_effect=bump):
                view = get()   # serves the cached error, then sees the generation move
        self.assertEqual(len(calls), 1)   # the failure was served from cache, not re-read
        self.assertEqual((view["checked"], view["checked_at"], view["error"]), (False, 0, ""))

    def test_route_reports_unchecked_when_the_dvr_address_changes_during_the_build(self):
        # Round 29: the DVR identity is rechecked after the build too: Settings pointing at
        # another DVR while the rows are built must not return the old server's comparison
        # as checked.
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")
        real_build = lineupview.build
        calls = []

        def swapped(cfg, catalogs, devices, numbered_cfg=None):
            calls.append(1)
            if len(calls) == 1:
                self.store.update(lambda c: c["channels_dvr"].update(url="http://other.example:8089"))
            return real_build(cfg, catalogs, devices, numbered_cfg)

        with mock.patch("app.channels_dvr.devices", return_value=answer), \
                mock.patch("app.lineupview.build", side_effect=swapped):
            view = get()
        self.assertEqual(len(calls), 2)   # rebuilt unchecked against the current config
        self.assertEqual((view["checked"], view["checked_at"], view["error"]), (False, 0, ""))

    def test_concurrent_reads_share_one_dvr_read(self):
        # Round 31: overlap is proven, not slept into: a signaling wrapper on the cache lock
        # fires when the second request actually reaches it (and blocks), before the first
        # read is released.
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")
        entered, release, calls = threading.Event(), threading.Event(), []

        def read(_cfg):
            calls.append(1)
            entered.set()
            release.wait(10)
            return answer

        class SignalingLock:
            def __init__(self, real):
                self.real = real
                self.count = 0
                self.second = threading.Event()

            def __enter__(self):
                self.count += 1
                if self.count >= 2:
                    self.second.set()
                return self.real.__enter__()

            def __exit__(self, *args):
                return self.real.__exit__(*args)

        real_lock = self.app.dvr_devices_lock
        signaling = SignalingLock(real_lock)
        self.app.dvr_devices_lock = signaling
        self.addCleanup(lambda: setattr(self.app, "dvr_devices_lock", real_lock))
        results = {}

        def fetch(name):
            try:
                results[name] = get()
            except Exception as exc:  # noqa: BLE001 - shown by the assertions below
                results[name] = exc

        with mock.patch("app.channels_dvr.devices", side_effect=read):
            t1 = threading.Thread(target=fetch, args=("one",), daemon=True)
            t2 = threading.Thread(target=fetch, args=("two",), daemon=True)
            t1.start()
            self.assertTrue(entered.wait(10))     # the first read is inside the DVR call, holding the lock
            t2.start()
            self.assertTrue(signaling.second.wait(10))   # the second request is at the cache lock, overlapping
            release.set()
            t1.join(10)
            t2.join(10)
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(results["one"], dict)
        self.assertIsInstance(results["two"], dict)
        self.assertTrue(results["one"]["checked"] and results["two"]["checked"])
        self.assertEqual(results["one"]["checked_at"], results["two"]["checked_at"])

    def test_a_push_during_a_devices_read_retries_once(self):
        # Round 19 (was: not cached, still returned): a sync push lands while a /devices read is
        # in flight, so the pre-push answer is neither cached nor returned as current; the
        # handler reads once more under the lock and answers (and caches) that retry.
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")
        entered, release = threading.Event(), threading.Event()
        calls = []

        def slow_read(_cfg):
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                release.wait(10)
                # Round 20: distinguishable pre-push answer (wrong number), so returning it
                # instead of the retry fails the assertions below.
                return [device("M3U-coaxmain", theirs("coax-1", "99", "Raccoon News"))]
            return answer

        result = {}
        t = threading.Thread(target=lambda: result.setdefault("view", get()), daemon=True)
        with mock.patch("app.channels_dvr.devices", side_effect=slow_read):
            t.start()
            self.assertTrue(entered.wait(10))     # the read is inside the DVR call
            self.app.drop_dvr_devices()           # a push lands now
            release.set()
            t.join(10)
        self.assertEqual(len(calls), 2)           # the invalidated read was retried once
        self.assertIsNotNone(self.app.dvr_devices)   # the retry's answer is the cached one
        self.assertTrue(result["view"]["checked"])
        self.assertEqual(result["view"]["rows"][0]["diff"], [])   # answered from the retry

    def test_an_edit_during_a_devices_read_shows_in_the_view(self):
        # The read can wait seconds for Channels DVR; an edit landing meanwhile must be the config
        # the view is built from, not the snapshot taken before the read.
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")
        entered, release = threading.Event(), threading.Event()

        def slow_read(_cfg):
            entered.set()
            release.wait(10)
            return answer

        result = {}
        t = threading.Thread(target=lambda: result.setdefault("view", get()), daemon=True)
        with mock.patch("app.channels_dvr.devices", side_effect=slow_read):
            t.start()
            self.assertTrue(entered.wait(10))     # the read is inside the DVR call
            self.store.update(lambda cfg: cfg["channels"][0].update(name="Renamed"))
            release.set()
            t.join(10)
        row = next(r for r in result["view"]["rows"] if r["channel"] == 1)
        self.assertEqual(row["name"], "Renamed")
        self.assertIn("name", row["diff"])   # Channels DVR still has the old name

    def test_a_generation_bump_invalidates_a_cached_devices_read(self):
        # A push can land between a reader's cache check and its cache assignment, leaving an entry
        # stored under the old generation: bumping the generation alone (no drop) must make the
        # next view read Channels DVR again, and the new answer is cached under the new generation.
        answer = [device("M3U-coaxmain", theirs("coax-1", "40", "Raccoon News"))]
        get = self.serve("http://dvr.example:8089")
        with mock.patch("app.channels_dvr.devices", return_value=answer) as read:
            first = get()
            self.assertEqual(read.call_count, 1)
            self.assertEqual(self.app.dvr_devices[4], self.app.dvr_devices_gen)
            self.app.dvr_devices_gen += 1     # the raced push: the cached entry is stale now
            second = get()
            self.assertEqual(read.call_count, 2)
            self.assertEqual(self.app.dvr_devices[4], self.app.dvr_devices_gen)
            third = get()
        self.assertEqual(read.call_count, 2)   # the re-read answer is cached at the new generation
        self.assertTrue(first["checked"] and second["checked"] and third["checked"])
        self.assertEqual(first["rows"][0]["diff"], [])

    def test_route_without_a_dvr(self):
        with mock.patch("app.channels_dvr.devices") as read:
            view = self.serve("")()
        read.assert_not_called()
        self.assertEqual((view["checked"], view["error"]), (False, ""))


def refs(*ids, **flags):
    return [{"provider": "p1", "stream_id": i, **flags} for i in ids]


class Orders(Served):
    def setUp(self):
        self.hub = mock.MagicMock()
        self.serve("", self.hub)
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"streams": [{"stream_id": i, "name": "Raccoon %s" % i, "group": "News",
                                                "station_id": "111"} for i in "123"],
                                   "groups": []})
        self.store.update(lambda cfg: cfg["channels"].extend([
            channel(2, "Cat Court", "41", station="111", streams=refs("1") + refs("2", disabled=True))]))
        self.store.update(lambda cfg: cfg["channels"][0].update(streams=refs("1")))
        # Round 14: a new stream needs a nonempty station matching the channel's, so the fixture
        # channels and catalog streams all carry station 111 unless a test rewrites them.
        self.set_channel_station(1, "111")
        self.hub.reset_mock()

    def post(self, *items):
        req = urllib.request.Request(self.base + "/api/channels/stream-orders", method="POST",
                                     data=json.dumps({"items": list(items)}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def req(self, method, path, body=None):
        """One JSON request against the served app: (status, parsed body), errors included."""
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def put_channel(self, cid, payload):
        req = urllib.request.Request(self.base + "/api/channels/%d" % cid, method="PUT",
                                     data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def stored(self, cid):
        return next(c["streams"] for c in self.store.get()["channels"] if c["id"] == cid)

    def was2(self):
        return [refs("1")[0], refs("2", disabled=True)[0]]    # channel 2 as stored

    def write_catalog_stations(self, stations):
        # stations: {stream_id: station_id}; a stream_id mapped to None carries no station_id.
        streams = []
        for sid in "123":
            entry = {"stream_id": sid, "name": "Raccoon %s" % sid, "group": "News"}
            if stations.get(sid) is not None:
                entry["station_id"] = stations[sid]
            streams.append(entry)
        catalog.atomic_write_json(catalog.cache_path("p1"), {"streams": streams, "groups": []})

    def set_channel_station(self, cid, station):
        def mutate(cfg):
            for ch in cfg["channels"]:
                if ch["id"] == cid:
                    ch["guide"] = {"mode": "gracenote", "station_id": station}
        self.store.update(mutate)

    def test_orders_apply(self):
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")},
                               {"id": 2, "was": self.was2(), "streams": refs("2", "1")})
        self.assertEqual((code, body), (200, {"updated": [1, 2], "stale": []}))
        self.assertEqual(self.stored(1), refs("3", "1"))

    def test_catalog_changing_twice_during_the_retry_is_a_conflict_and_saves_nothing(self):
        # Round 11: the stream-orders save re-reads the catalogs once when a refresh lands mid-save.
        # If the catalog changes again during that one retry, the answer is the 409 conflict (never a
        # 500, never a partial save against a catalog nobody read).
        ticks = [0]

        def changing_stamp(pid):
            ticks[0] += 1            # every read is a new stamp: the catalog "changed" again between tries
            return ticks[0]

        with mock.patch.object(self.app.catalogs, "stamp", side_effect=changing_stamp):
            code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual(code, 409)
        self.assertIn("catalog", json.dumps(body).lower())
        self.assertEqual(self.stored(1), refs("1"))

    def test_stale_and_deleted_channels_are_refused_the_rest_apply(self):
        code, body = self.post({"id": 2, "was": refs("2", "1"), "streams": refs("2")},
                               {"id": 9, "was": refs("1"), "streams": refs("1")},
                               {"id": 1, "was": refs("1"), "streams": refs("1", "2")})
        self.assertEqual((code, body), (200, {"updated": [1], "stale": [2, 9]}))
        self.assertEqual(self.stored(1), refs("1", "2"))
        self.assertEqual(self.stored(2), refs("1") + refs("2", disabled=True))

    def test_disabled_flag_survives(self):
        code, _ = self.post({"id": 2, "was": self.was2(), "streams": refs("2", "1")})
        self.assertEqual(code, 200)
        self.assertEqual(self.stored(2), refs("2", disabled=True) + refs("1"))

    def test_enabled_duplicate_wins_over_disabled_copy_and_both_survive(self):
        # Round 27: a stored duplicate pair is never deleted by a reorder: the enabled copy
        # plays first (whichever order the copies were stored in) and the disabled copy is
        # kept behind it.
        on, off = refs("1")[0], refs("1", disabled=True)[0]
        self.store.update(lambda cfg: cfg["channels"].extend([
            channel(3, "Dup One", streams=[off, on]), channel(4, "Dup Two", streams=[on, off])]))
        for cid, was, updated in ((3, [off, on], [3]), (4, [on, off], [])):
            code, body = self.post({"id": cid, "was": was, "streams": refs("1")})
            # Channel 4's expansion is exactly its stored order: a no-op save, reported as such.
            self.assertEqual((code, body), (200, {"updated": updated, "stale": []}))
            self.assertEqual(self.stored(cid), [on, off])

    def test_all_disabled_duplicate_copies_survive_when_nothing_was_playable(self):
        # Every copy disabled and the channel had nothing playable: both copies are kept.
        off = refs("1", disabled=True)[0]
        self.store.update(lambda cfg: cfg["channels"].extend([channel(3, "Dup Off", streams=[off, off])]))
        code, body = self.post({"id": 3, "was": [off, off], "streams": refs("1")})
        # The expansion is the stored order itself: nothing to write, both copies kept.
        self.assertEqual((code, body), (200, {"updated": [], "stale": []}))
        self.assertEqual(self.stored(3), [off, off])

    def test_a_stream_disabled_after_the_preview_is_stale(self):
        # The keys in "was" still match, but a stream was disabled since the preview: the reviewed
        # order no longer means what it said, so the channel is left alone.
        def maybe_disable(cfg):
            for ch in cfg["channels"]:
                if ch["id"] == 2:
                    ch["streams"] = refs("1") + refs("2", disabled=True)
        self.store.update(maybe_disable)
        code, body = self.post({"id": 2, "was": refs("1", "2"), "streams": refs("2", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [2]}))
        self.assertEqual(self.stored(2), refs("1") + refs("2", disabled=True))

    def test_duplicate_channel_ids_are_refused(self):
        before = self.store.get()
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("1")},
                               {"id": 1, "was": refs("1"), "streams": refs("1")})
        self.assertEqual(code, 400)
        self.assertEqual(body.get("error"), "a channel is listed twice")
        self.assertEqual(self.store.get(), before)

    def test_new_stream_cannot_arrive_disabled(self):
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("1") + refs("3", disabled=True)})
        self.assertEqual(code, 200)
        self.assertEqual(self.stored(1), refs("1", "3"))

    def assert_refused(self, *items):
        before = self.store.get()
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")}, *items)
        self.assertEqual(code, 400, body)
        self.assertEqual(self.store.get(), before)

    def test_dropping_a_stream_is_stale_not_a_batch_failure(self):
        # A current stream missing from the order, or a duplicated key, means the channel changed
        # since the preview: it is refused alone, the rest of the batch applies.
        code, body = self.post({"id": 2, "was": self.was2(), "streams": refs("1", "2", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [2]}))
        self.assertEqual(self.stored(2), self.was2())
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")},
                               {"id": 2, "was": self.was2(), "streams": refs("1")})
        self.assertEqual((code, body), (200, {"updated": [1], "stale": [2]}))
        self.assertEqual(self.stored(1), refs("3", "1"))
        self.assertEqual(self.stored(2), self.was2())

    def test_a_catalog_refresh_between_read_and_save_is_revalidated(self):
        # The catalog the handler read has stream 3; by the save it has refreshed without it.
        # The stamp check inside the saving update must force a re-read, and the re-read refuses the add.
        # Keyed on events, not call numbers: the first stamp() consulted after the handler's read lies
        # once (the refresh), and the handler's re-read then returns the refreshed entry without stream 3.
        real_get = servermod.CatalogCache.get
        real_stamp = servermod.CatalogCache.stamp
        calls = {"get": 0}
        refreshed = []
        lie = {"armed": False, "spent": False}

        def fake_get(cache, pid):
            entry = real_get(cache, pid)
            calls["get"] += 1
            if entry is not None:
                lie["armed"] = True
                if refreshed:
                    entry = dict(entry, by_id={k: v for k, v in entry["by_id"].items() if k != "3"})
            return entry

        def fake_stamp(cache, pid):
            stamp = real_stamp(cache, pid)
            if lie["armed"] and not lie["spent"] and stamp is not None:
                lie["spent"] = True
                refreshed.append(pid)     # a refresh landed between the read and the check
                return stamp + 1
            return stamp

        with mock.patch.object(servermod.CatalogCache, "get", fake_get), \
                mock.patch.object(servermod.CatalogCache, "stamp", fake_stamp):
            code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertTrue(refreshed)          # the in-update check saw the refresh and forced the re-read
        self.assertGreaterEqual(calls["get"], 2)
        self.assertEqual((code, body), (200, {"updated": [], "stale": [1]}))   # refused alone, not saved blind
        self.assertEqual(self.stored(1), refs("1"))

    def test_reordering_an_all_disabled_channel_applies(self):
        # The channel was already all-disabled before the edit: reordering it loses nothing playable.
        off1, off2 = refs("1", disabled=True)[0], refs("2", disabled=True)[0]
        self.store.update(lambda cfg: cfg["channels"].extend([channel(3, "All Off", streams=[off1, off2])]))
        code, body = self.post({"id": 3, "was": [off1, off2], "streams": [off2, off1]})
        self.assertEqual((code, body), (200, {"updated": [3], "stale": []}))
        self.assertEqual(self.stored(3), [off2, off1])

    def test_many_refs_reorder_and_duplicate(self):
        ids = [str(i) for i in range(1, 301)]
        # Round 25: the promoted head (300) must be in the catalog or the head check refuses it.
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"streams": [{"stream_id": i, "name": "Raccoon %s" % i, "group": "News",
                                                "station_id": "111"} for i in ids], "groups": []})
        self.store.update(lambda cfg: cfg["channels"].extend([channel(5, "Many", streams=refs(*ids))]))
        code, body = self.post({"id": 5, "was": refs(*ids), "streams": refs(*reversed(ids))})
        self.assertEqual((code, body), (200, {"updated": [5], "stale": []}))
        self.assertEqual(self.stored(5), refs(*reversed(ids)))
        dup = refs(*reversed(ids))
        dup[-1] = dup[0]
        code, body = self.post({"id": 5, "was": refs(*reversed(ids)), "streams": dup})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [5]}))
        self.assertEqual(self.stored(5), refs(*reversed(ids)))

    def test_unknown_new_stream_is_stale_not_a_batch_failure(self):
        # A new stream that is not in its provider's catalog (vanished, or no such provider) refuses
        # only its channel; the rest of the Apply still saves.
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")},
                               {"id": 2, "was": self.was2(),
                                "streams": refs("1", "2", "99") + [{"provider": "nope", "stream_id": "1"}]})
        self.assertEqual((code, body), (200, {"updated": [1], "stale": [2]}))
        self.assertEqual(self.stored(1), refs("3", "1"))
        self.assert_refused({"id": "2", "was": [], "streams": []})

    def test_unreadable_catalog_does_not_stop_a_reorder(self):
        with mock.patch.object(servermod.CatalogCache, "get", side_effect=servermod.ApiError(500, "broken")):
            code, body = self.post({"id": 2, "was": self.was2(), "streams": refs("2", "1")})
            self.assertEqual((code, body["updated"]), (200, [2]))
            # Adding a stream against an unreadable catalog refuses only that channel (stale).
            code, body = self.post({"id": 2, "was": [refs("2", disabled=True)[0], refs("1")[0]],
                                    "streams": refs("2", "1", "3")})
            self.assertEqual((code, body), (200, {"updated": [], "stale": [2]}))

    def test_a_new_stream_in_an_event_group_is_refused_alone(self):
        # The preview matched stream 3 while its group was ordinary; the group was tagged as an event
        # group since. Saving it first would make the channel source-only: stale, not saved.
        def tag(cfg):
            for p in cfg["providers"]:
                if p["id"] == "p1":
                    p["groups"] = ["News", "PPV"]
                    p["event_groups"] = {"PPV": {"kind": "slots", "zone": "Eastern"}}
        self.store.update(tag)
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"streams": [{"stream_id": i, "name": "Raccoon %s" % i, "station_id": "111",
                                                "group": "PPV" if i == "3" else "News"}
                                               for i in "123"], "groups": []})
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [1]}))
        self.assertEqual(self.stored(1), refs("1"))

    def test_a_new_stream_from_a_group_no_longer_picked_is_stale(self):
        # Stream 3 was matched while its group was picked; Sports is no longer among the provider's
        # picked groups (["News"] in the fixture), so adding it is stale for that channel alone.
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"streams": [{"stream_id": i, "name": "Raccoon %s" % i, "station_id": "111",
                                                "group": "Sports" if i == "3" else "News"} for i in "123"],
                                   "groups": []})
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [1]}))
        self.assertEqual(self.stored(1), refs("1"))
        # The same stream in a picked group saves.
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"streams": [{"stream_id": i, "name": "Raccoon %s" % i, "group": "News",
                                                "station_id": "111"}
                                               for i in "123"],
                                   "groups": []})
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual((code, body), (200, {"updated": [1], "stale": []}))
        self.assertEqual(self.stored(1), refs("3", "1"))

    def test_a_new_stream_from_a_switched_off_provider_is_stale(self):
        # Stream 3 was matched while p1 was switched on; p1 has since been switched off, so a new
        # ref from it is stale for that channel alone and the stored order is unchanged.
        self.store.update(lambda cfg: cfg["providers"][0].update(enabled=False))
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [1]}))
        self.assertEqual(self.stored(1), refs("1"))

    def test_channel_payload_marks_streams_of_a_switched_off_provider(self):
        def first_stream():
            with urllib.request.urlopen(self.base + "/api/channels", timeout=30) as resp:
                self.assertEqual(resp.status, 200)
                channels = json.load(resp)["channels"]
            return next(c for c in channels if c["id"] == 1)["streams"][0]

        self.store.update(lambda cfg: cfg["providers"][0].update(enabled=False))
        self.assertIs(first_stream()["provider_off"], True)
        self.store.update(lambda cfg: cfg["providers"][0].update(enabled=True))
        self.assertIs(first_stream()["provider_off"], False)

    def test_a_new_stream_with_fc_state_is_refused_alone(self):
        # Stream 3 was matched while it could play; FastChannels now reports it unplayable
        # (fc_state). Adding it is stale, like a vanished stream; the rest of the batch applies.
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"streams": [{"stream_id": i, "name": "Raccoon %s" % i, "group": "News",
                                                "station_id": "111",
                                                **({"fc_state": "inactive"} if i == "3" else {})} for i in "123"],
                                   "groups": []})
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [1]}))
        self.assertEqual(self.stored(1), refs("1"))

    def test_promoting_a_now_blocked_attached_stream_is_stale(self):
        # Round 19: stream 2 is already on the channel and playable at the preview; a catalog
        # refresh marking it fc_state makes promoting it to the head stale, like a new blocked
        # stream. The stored order is unchanged.
        self.store.update(lambda cfg: cfg["channels"].extend([
            channel(3, "Blocked Head", "43", station="111", streams=refs("1", "2"))]))
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"streams": [{"stream_id": i, "name": "Raccoon %s" % i, "group": "News",
                                                "station_id": "111",
                                                **({"fc_state": "inactive"} if i == "2" else {})} for i in "123"],
                                   "groups": []})
        code, body = self.post({"id": 3, "was": refs("1", "2"), "streams": refs("2", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [3]}))
        self.assertEqual(self.stored(3), refs("1", "2"))

    def test_a_new_stream_for_another_station_is_stale(self):
        # A new stream whose catalog station is not the channel's guide station was matched
        # for a different station: stale for that channel alone, stored unchanged.
        self.write_catalog_stations({"1": "999", "2": "999", "3": "111"})
        self.set_channel_station(1, "222")
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [1]}))
        self.assertEqual(self.stored(1), refs("1"))

    def test_a_new_stream_for_the_channels_station_saves(self):
        self.write_catalog_stations({"1": "999", "2": "999", "3": "111"})
        self.set_channel_station(1, "111")
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual((code, body), (200, {"updated": [1], "stale": []}))
        self.assertEqual(self.stored(1), refs("3", "1"))

    def test_a_new_stream_without_a_station_is_stale_for_a_stationed_channel(self):
        # No catalog station_id reads as "" and "" != the channel's station "111": stale.
        self.write_catalog_stations({"1": "111", "2": "111", "3": None})
        self.set_channel_station(1, "111")
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [1]}))
        self.assertEqual(self.stored(1), refs("1"))

    def test_an_existing_stream_with_fc_state_may_still_reorder(self):
        # fc_state refuses only a new stream: a stream already on the channel may still reorder.
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"streams": [{"stream_id": i, "name": "Raccoon %s" % i, "group": "News",
                                                **({"fc_state": "inactive"} if i == "1" else {})} for i in "123"],
                                   "groups": []})
        swapped = [refs("2", disabled=True)[0], refs("1")[0]]
        code, body = self.post({"id": 2, "was": self.was2(), "streams": swapped})
        self.assertEqual((code, body), (200, {"updated": [2], "stale": []}))
        self.assertEqual(self.stored(2), swapped)

    def test_an_all_stale_save_writes_nothing(self):
        # Equality of the stored config cannot show a write (update swaps in a deep copy either
        # way), so spy on the write itself and on listener notification: _NoChange inside the
        # mutate must reach neither.
        before = self.store.get()
        heard = []
        self.store.listeners.append(lambda old, new: heard.append((old, new)))
        with mock.patch.object(self.store, "_write") as write:
            code, body = self.post({"id": 9, "was": refs("1"), "streams": refs("1")})
            write.assert_not_called()
        self.assertEqual((code, body), (200, {"updated": [], "stale": [9]}))
        self.assertIs(before, self.store.get())
        self.assertEqual(heard, [])

    def test_channel_update_was_streams_compare_and_swap(self):
        # The side panel reads the streams, edits by identity, and sends back what it read: if the
        # stored list moved meanwhile (another surface wrote), the write is refused with 409.
        req = urllib.request.Request(self.base + "/api/channels/1", method="PUT",
                                     data=json.dumps({"streams": refs("2", "1"), "was_streams": refs("1", "2")}).encode(),
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=30)
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(self.stored(1), refs("1"))
        req = urllib.request.Request(self.base + "/api/channels/1", method="PUT",
                                     data=json.dumps({"streams": refs("2", "1"), "was_streams": refs("1")}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            self.assertEqual(resp.status, 200)
        self.assertEqual(self.stored(1), refs("2", "1"))

    def test_was_streams_compare_and_swap_sees_a_disabled_flag_change(self):
        # Same keys, same order, one disabled flag different: the panel read the channel before a
        # Disable on the Status card, so its base no longer matches and the write is refused (409)
        # rather than overwriting that disable. The current base (flag included) saves.
        code, _ = self.put_channel(2, {"streams": refs("2", "1"), "was_streams": refs("1", "2")})
        self.assertEqual(code, 409)
        self.assertEqual(self.stored(2), self.was2())
        code, _ = self.put_channel(2, {"streams": [refs("2", disabled=True)[0], refs("1")[0]],
                                       "was_streams": self.was2()})
        self.assertEqual(code, 200)
        self.assertEqual(self.stored(2), [refs("2", disabled=True)[0], refs("1")[0]])

    def test_malformed_was_streams_is_a_400_naming_was_streams(self):
        # A malformed compare-and-swap list is a client error naming was_streams, not a 409
        # (a well-formed list that merely differs is the 409 above) and not a crash.
        for bad in ("x", [{"provider": "p1"}]):
            req = urllib.request.Request(self.base + "/api/channels/1", method="PUT",
                                         data=json.dumps({"streams": refs("1"), "was_streams": bad}).encode(),
                                         headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=30)
            self.assertEqual(cm.exception.code, 400)
            self.assertIn("was_streams", json.load(cm.exception).get("error", ""))
        self.assertEqual(self.stored(1), refs("1"))

    def test_was_streams_without_streams_is_not_a_500(self):
        # A was_streams-only body (no "streams" key) must not 500 in the keep-one-enabled guard,
        # which now requires both keys; the compare-and-swap on was_streams still applies.
        code, _ = self.put_channel(2, {"was_streams": refs("1", "2"), "enabled": False})
        self.assertEqual(code, 409)
        self.assertEqual(self.stored(2), self.was2())
        self.assertTrue(next(c["enabled"] for c in self.store.get()["channels"] if c["id"] == 2))
        code, body = self.put_channel(2, {"was_streams": self.was2(), "enabled": False})
        self.assertEqual(code, 200)
        self.assertIs(body.get("enabled"), False)
        self.assertFalse(next(c["enabled"] for c in self.store.get()["channels"] if c["id"] == 2))
        self.assertEqual(self.stored(2), self.was2())

    def test_disabling_the_last_playable_stream_is_refused(self):
        # A whole-list PUT that leaves a previously playable channel with nothing enabled is
        # refused (400), stored unchanged, and playback is not moved.
        self.hub.reset_mock()
        code, body = self.put_channel(2, {"streams": [refs("1", disabled=True)[0], refs("2", disabled=True)[0]],
                                         "was_streams": self.was2()})
        self.assertEqual(code, 400)
        self.assertIn("enabled", body.get("error", ""))
        self.assertEqual(self.stored(2), self.was2())
        self.hub.feed_disabled.assert_not_called()

    def test_disabling_every_stream_without_a_base_is_refused(self):
        # Round 34: keep-one-enabled applies to every whole-list save, base or not, so the
        # offerUnsaved replay path cannot strand a previously playable channel with none enabled.
        # (The CAS check itself still needs a base, which a replay cannot supply.)
        self.hub.reset_mock()
        code, body = self.put_channel(2, {"streams": [refs("1", disabled=True)[0], refs("2", disabled=True)[0]]})
        self.assertEqual(code, 400)
        self.assertIn("enabled", body.get("error", ""))
        self.assertEqual(self.stored(2), self.was2())
        self.hub.feed_disabled.assert_not_called()

    def test_removing_every_stream_is_refused(self):
        self.hub.reset_mock()
        code, body = self.put_channel(1, {"streams": [], "was_streams": refs("1")})
        self.assertEqual(code, 400)
        self.assertIn("enabled", body.get("error", ""))
        self.assertEqual(self.stored(1), refs("1"))
        self.hub.feed_disabled.assert_not_called()

    def test_disabling_the_playing_stream_moves_playback(self):
        # Disabling one stream while another stays enabled still moves playback off it at once.
        self.store.update(lambda cfg: cfg["channels"].extend([
            channel(3, "Dog Days", streams=refs("1", "2"))]))
        self.hub.reset_mock()
        code, _ = self.put_channel(3, {"streams": [refs("1", disabled=True)[0], refs("2")[0]],
                                       "was_streams": refs("1", "2")})
        self.assertEqual(code, 200)
        self.hub.feed_disabled.assert_called_once_with(3, "p1", "1")
        self.assertEqual(self.stored(3), [refs("1", disabled=True)[0], refs("2")[0]])

    def test_removing_the_playing_stream_moves_playback(self):
        self.store.update(lambda cfg: cfg["channels"].extend([
            channel(3, "Dog Days", streams=refs("1", "2"))]))
        self.hub.reset_mock()
        code, _ = self.put_channel(3, {"streams": refs("2"), "was_streams": refs("1", "2")})
        self.assertEqual(code, 200)
        self.hub.feed_disabled.assert_called_once_with(3, "p1", "1")
        self.assertEqual(self.stored(3), refs("2"))

    def test_an_all_disabled_channel_may_still_be_replaced(self):
        # Nothing was playable before the save, so the "keep at least one enabled" guard does
        # not fire: an already all-disabled channel may still reorder/replace its streams.
        off1, off2 = refs("1", disabled=True)[0], refs("2", disabled=True)[0]
        self.store.update(lambda cfg: cfg["channels"].extend([
            channel(3, "All Off", streams=[off1, off2])]))
        self.hub.reset_mock()
        code, _ = self.put_channel(3, {"streams": [off2, off1], "was_streams": [off1, off2]})
        self.assertEqual(code, 200)
        self.assertEqual(self.stored(3), [off2, off1])
        self.hub.feed_disabled.assert_not_called()

    def test_reordering_streams_does_not_move_playback(self):
        # A plain reorder loses no playable stream, so the hub is told nothing.
        self.hub.reset_mock()
        swapped = [refs("2", disabled=True)[0], refs("1")[0]]
        code, _ = self.put_channel(2, {"streams": swapped, "was_streams": self.was2()})
        self.assertEqual(code, 200)
        self.hub.feed_disabled.assert_not_called()
        self.assertEqual(self.stored(2), swapped)

    def test_a_noop_order_writes_nothing_and_reports_nothing_stale(self):
        # Round 22: posting the stored order as-is applies nothing (no config write, no stale
        # report); mixed with a real change, only the change applies.
        code, body = self.post({"id": 2, "was": self.was2(), "streams": self.was2()})
        self.assertEqual((code, body), (200, {"updated": [], "stale": []}))
        self.assertEqual(self.stored(2), self.was2())
        code, body = self.post({"id": 2, "was": self.was2(), "streams": self.was2()},
                               {"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual((code, body), (200, {"updated": [1], "stale": []}))

    def test_a_stationless_channel_cannot_add_a_stream(self):
        # Round 22: with no guide station on the channel, a new stream is stale even when the
        # catalog stream carries no station either (the nonempty-station requirement).
        def clear_station(cfg):
            for ch in cfg["channels"]:
                if ch["id"] == 1:
                    ch["guide"] = {"mode": "gracenote", "station_id": ""}
        self.store.update(clear_station)
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"streams": [{"stream_id": i, "name": "Raccoon %s" % i, "group": "News"} for i in "123"],
                                   "groups": []})
        code, body = self.post({"id": 1, "was": refs("1"), "streams": refs("3", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [1]}))
        self.assertEqual(self.stored(1), refs("1"))

    def test_reordering_two_enabled_streams_does_not_move_playback(self):
        # Round 22: swapping two enabled streams (the playable head changes) tells the hub nothing.
        self.store.update(lambda cfg: cfg["channels"].extend([
            channel(3, "Swap Two", "43", station="111", streams=refs("1", "2"))]))
        code, body = self.post({"id": 3, "was": refs("1", "2"), "streams": refs("2", "1")})
        self.assertEqual((code, body), (200, {"updated": [3], "stale": []}))
        self.assertEqual(self.hub.mock_calls, [])

    def test_auto_number_refuses_a_number_a_live_game_holds(self):
        # Round 24: the server backstops the page's clash check: numbering channel 1 onto the
        # live game channel's pool number in its lineup is refused and stores nothing.
        def autonumber(start):
            req = urllib.request.Request(self.base + "/api/channels/auto-number", method="POST",
                                         data=json.dumps({"start": start, "step": 1, "ids": [1],
                                                          "only_enabled": False}).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return resp.status, json.load(resp)
            except urllib.error.HTTPError as exc:
                return exc.code, json.load(exc)

        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            code, body = autonumber(6000)
            self.assertEqual(code, 400)
            self.assertIn("live game", body.get("error", ""))
            self.assertEqual(self.store.get()["channels"][0]["number"], "40")
            # Round 28: by value, not spelling: 5999.99 saves as "6000.0" (the game's number),
            # while 6000.1 is a different number and saves.
            code, body = autonumber(5999.99)
            self.assertEqual(code, 400)
            self.assertEqual(self.store.get()["channels"][0]["number"], "40")
            code, body = autonumber(6000.1)
            self.assertEqual((code, body), (200, {"numbers": {"1": "6000.1"}}))
            code, body = autonumber(40)
            self.assertEqual((code, body), (200, {"numbers": {"1": "40"}}))






    def test_auto_number_positional_lineup_may_store_a_game_number(self):
        # Round 26: a start-number lineup sends position numbers, not the channels' own, so
        # storing a game pool number on the channel cannot clash in that lineup.
        self.store.update(lambda cfg: cfg["lineups"][0].update(start_number=100))
        req = urllib.request.Request(self.base + "/api/channels/auto-number", method="POST",
                                     data=json.dumps({"start": 6000, "step": 1, "ids": [1],
                                                      "only_enabled": False}).encode(),
                                     headers={"Content-Type": "application/json"})
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]), \
                urllib.request.urlopen(req, timeout=30) as resp:
            self.assertEqual((resp.status, json.load(resp)), (200, {"numbers": {"1": "6000"}}))

    def test_promoting_a_head_whose_provider_switched_off_is_stale(self):
        # Round 26: an attached head promoted after its provider switched off (since the
        # preview) is refused like a new stream from that provider would be.
        self.store.update(lambda cfg: cfg["channels"].extend([
            channel(3, "Head Two", "43", station="111", streams=refs("1", "2"))]))
        self.store.update(lambda cfg: cfg["providers"][0].update(enabled=False))
        code, body = self.post({"id": 3, "was": refs("1", "2"), "streams": refs("2", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [3]}))
        self.assertEqual(self.stored(3), refs("1", "2"))

    def test_promoting_a_head_the_catalog_no_longer_lists_is_stale(self):
        # Round 26: a refreshed catalog that no longer lists the promoted head (with the catalog
        # itself readable) refuses the promotion, like a vanished new stream.
        self.store.update(lambda cfg: cfg["channels"].extend([
            channel(3, "Head Two", "43", station="111", streams=refs("1", "2"))]))
        catalog.atomic_write_json(catalog.cache_path("p1"),
                                  {"streams": [{"stream_id": i, "name": "Raccoon %s" % i, "group": "News",
                                                "station_id": "111"} for i in "13"], "groups": []})
        code, body = self.post({"id": 3, "was": refs("1", "2"), "streams": refs("2", "1")})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [3]}))
        self.assertEqual(self.stored(3), refs("1", "2"))

    def test_auto_number_skips_a_lineup_that_does_not_send_the_channel(self):
        # Round 26: with the channel's only provider switched off the lineup sends nothing, so
        # a game pool number cannot clash there and the renumber stands.
        self.store.update(lambda cfg: cfg["providers"][0].update(enabled=False))
        req = urllib.request.Request(self.base + "/api/channels/auto-number", method="POST",
                                     data=json.dumps({"start": 6000, "step": 1, "ids": [1],
                                                      "only_enabled": False}).encode(),
                                     headers={"Content-Type": "application/json"})
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]), \
                urllib.request.urlopen(req, timeout=30) as resp:
            self.assertEqual((resp.status, json.load(resp)), (200, {"numbers": {"1": "6000"}}))

    def test_becoming_sent_through_a_stream_edit_at_a_game_number_is_refused(self):
        # Round 32: numbered 6000 while its only provider is off (so unsent); giving it a stream
        # on a switched-on provider sends it beside the live game: refused on the resulting state.
        def setup(cfg):
            cfg["providers"].append({"id": "p2", "name": "Two", "type": "xtream",
                                     "server": "http://host2.example", "groups": ["News"],
                                     "lines": [{"id": "l1", "name": "Line", "username": "u", "password": "p"}]})
            cfg["providers"][0]["enabled"] = False
            cfg["channels"][0]["number"] = "6000"
            cfg["channels"][0]["streams"] = refs("1")
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            code, body = self.put_channel(1, {"streams": [{"provider": "p2", "stream_id": "1"}]})
            self.assertEqual(code, 400)
            self.assertIn("live game", body.get("error", ""))
            self.assertEqual(self.stored(1), refs("1"))

    def test_a_stream_edit_splitting_a_lineup_into_a_collision_is_refused(self):
        # Round 32: main is all-HLS (legacy single source at coaxmain); replacing one channel's
        # stream with a TS one splits main, and its HLS part would take main-hls's source.
        def setup(cfg):
            cfg["channels"] = [
                channel(7, "HLS One", "47", streams=[{"provider": "p1", "stream_id": "7", "format": "hls",
                                                      "url": "https://example.invalid/7.m3u8"}]),
                channel(8, "HLS Two", "48", streams=[{"provider": "p1", "stream_id": "8", "format": "hls",
                                                      "url": "https://example.invalid/8.m3u8"}])]
            cfg["lineups"] = [{"id": "main", "name": "Main", "channels": [7, 8], "direct_hls": True},
                              {"id": "main-hls", "name": "Main HLS", "channels": [7]}]
        self.store.update(setup)
        code, body = self.put_channel(8, {"streams": [{"provider": "p1", "stream_id": "8"}]})
        self.assertEqual(code, 400)
        self.assertIn("share Channels DVR source", body.get("error", ""))
        self.assertEqual(self.stored(8), [{"provider": "p1", "stream_id": "8", "format": "hls",
                                          "url": "https://example.invalid/8.m3u8"}])

    def test_moving_lineups_does_not_refuse_an_unchanged_number_held_elsewhere(self):
        # Round 33: the moved check is per lineup: joining an unrelated positional lineup does
        # not refuse this channel's unchanged number, already held by a game in its own lineup.
        def setup(cfg):
            cfg["channels"][0]["number"] = "6000"
            cfg["lineups"] = [{"id": "main", "name": "Main", "channels": [1]},
                              {"id": "kids", "name": "Kids", "channels": [], "start_number": 100}]
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            code, body = self.put_channel(1, {"lineups": ["main", "kids"]})
            self.assertEqual(code, 200)

    def test_promoting_a_ts_stream_into_a_split_collision_is_stale(self):
        # Round 36: main is all-HLS (legacy single source at coaxmain); promoting a TS backup
        # on channel 8 splits main, and its HLS part would take main-hls's source: stale.
        def setup(cfg):
            cfg["channels"] = [
                channel(7, "HLS One", "47", "111", streams=[{"provider": "p1", "stream_id": "7", "format": "hls",
                                                             "url": "https://example.invalid/7.m3u8"}]),
                channel(8, "HLS Two", "48", "111", streams=[{"provider": "p1", "stream_id": "8", "format": "hls",
                                                             "url": "https://example.invalid/8.m3u8"}])]
            cfg["lineups"] = [{"id": "main", "name": "Main", "channels": [7, 8], "direct_hls": True},
                              {"id": "main-hls", "name": "Main HLS", "channels": [7]}]
        catalog.atomic_write_json(catalog.cache_path("p1"), {"streams": [
            {"stream_id": "7", "name": "Raccoon 7", "group": "News", "station_id": "111",
             "format": "hls", "url": "https://example.invalid/7.m3u8"},
            {"stream_id": "8", "name": "Raccoon 8", "group": "News", "station_id": "111",
             "format": "hls", "url": "https://example.invalid/8.m3u8"},
            {"stream_id": "9", "name": "Raccoon 9", "group": "News", "station_id": "111",
             "format": "ts", "url": "https://example.invalid/9.ts"}], "groups": []})
        self.store.update(setup)
        code, body = self.post({"id": 8, "was": [{"provider": "p1", "stream_id": "8"}],
                                "streams": [{"provider": "p1", "stream_id": "9"},
                                            {"provider": "p1", "stream_id": "8"}]})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [8]}))
        self.assertEqual(self.stored(8), [{"provider": "p1", "stream_id": "8", "format": "hls",
                                           "url": "https://example.invalid/8.m3u8"}])

    def test_adding_a_stream_that_sends_the_channel_at_a_game_number_is_stale(self):
        # Round 36: channel 1 sits at 6000 while its only provider is off (unsent); adding a
        # stream from a switched-on provider sends it beside the live game: stale.
        def setup(cfg):
            cfg["providers"].append({"id": "p2", "name": "Two", "type": "xtream",
                                     "server": "http://host2.example", "groups": ["News"],
                                     "lines": [{"id": "l1", "name": "Line", "username": "u", "password": "p"}]})
            cfg["providers"][0]["enabled"] = False
            cfg["channels"][0]["number"] = "6000"
            cfg["channels"][0]["streams"] = refs("1")
        catalog.atomic_write_json(catalog.cache_path("p2"),
                                  {"streams": [{"stream_id": "1", "name": "Raccoon 1", "group": "News",
                                                "station_id": "111"}], "groups": []})
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            code, body = self.post({"id": 1, "was": refs("1"),
                                    "streams": [{"provider": "p2", "stream_id": "1"},
                                                {"provider": "p1", "stream_id": "1"}]})
        self.assertEqual((code, body), (200, {"updated": [], "stale": [1]}))
        self.assertEqual(self.stored(1), refs("1"))

    def test_bulk_enable_that_would_split_into_a_collision_is_refused(self):
        # Round 37: bulk Enable applies the same clash check as the single-channel save:
        # enabling the TS channel splits direct-HLS main into main-hls's source key.
        def setup(cfg):
            cfg["channels"] = [
                channel(7, "HLS One", "47", "111", streams=[{"provider": "p1", "stream_id": "7", "format": "hls",
                                                             "url": "https://example.invalid/7.m3u8"}]),
                channel(8, "TS Two", "48", "111", streams=[{"provider": "p1", "stream_id": "8"}], enabled=False)]
            cfg["lineups"] = [{"id": "main", "name": "Main", "channels": [7, 8], "direct_hls": True},
                              {"id": "main-hls", "name": "Main HLS", "channels": [7]}]
        self.store.update(setup)
        code, body = self.req("POST", "/api/channels/bulk-update", {"ids": [8], "set": {"enabled": True}})
        self.assertEqual(code, 400)
        self.assertIn("share Channels DVR source", body.get("error", ""))
        self.assertIs(next(c for c in self.store.get()["channels"] if c["id"] == 8).get("enabled"), False)

    def _split_clash_setup(self, cfg):
        # Round 44: main is all-HLS (legacy coaxmain only) beside a main-hls lineup; making
        # channel 8's TS backup its main stream splits main onto main-hls's source key.
        cfg["channels"] = [
            channel(7, "HLS One", "47", "111", streams=[{"provider": "p1", "stream_id": "7", "format": "hls",
                                                         "url": "https://example.invalid/7.m3u8"}]),
            channel(8, "Mixed Two", "48", "111", streams=[
                {"provider": "p1", "stream_id": "8", "format": "hls", "url": "https://example.invalid/8.m3u8"},
                {"provider": "p1", "stream_id": "9"}])]
        cfg["lineups"] = [{"id": "main", "name": "Main", "channels": [7, 8], "direct_hls": True},
                          {"id": "main-hls", "name": "Main HLS", "channels": [7]}]

    def _tv_only_setup(self, cfg):
        # The hidden TS channel would split all-HLS main when the restriction is lifted.
        self._split_clash_setup(cfg)
        cfg["providers"][0].update(groups=["News", "Sports"], tv_only_groups=["Sports"])
        cfg["channels"][1]["streams"] = refs("9")
        catalog.atomic_write_json(catalog.cache_path("p1"), {
            "streams": [{"stream_id": "9", "name": "Sports", "group": "Sports", "format": "ts"}],
            "groups": ["News", "Sports"]})

    def _lift_tv_only(self, error=None, replace=False, event_groups=None):
        change = {"tv_only_groups": []} if replace else {"tv_only_changes": {"Sports": False}}
        if event_groups is not None:
            change["event_groups"] = event_groups
        before = self.store.get()["providers"][0]
        for query in ("?dry_run=1", ""):
            with self.subTest(query=query):
                code, body = self.req("PUT", "/api/providers/p1/groups" + query,
                                      {"groups": ["News", "Sports"], **change})
                self.assertEqual(code, 400 if error else 200, body)
                if error:
                    self.assertIn(error, body["error"])
                provider = self.store.get()["providers"][0]
                if query or error:
                    self.assertEqual(provider, before)
                else:
                    self.assertEqual(provider["tv_only_groups"], [])

    def test_tv_only_split_into_a_dvr_source_collision_is_refused(self):
        self.store.update(self._tv_only_setup)
        with mock.patch.object(servermod, "wake_scheduler") as wake:
            self._lift_tv_only("share Channels DVR source")
            wake.assert_not_called()

    def test_tv_only_edits_refresh_standalone_xmltv_after_membership_changes(self):
        self.store.update(self._tv_only_setup)
        self.store.update(lambda cfg: cfg["lineups"].pop())
        seen = []

        def refresh(guide=False):
            seen.append((guide, [ch["id"] for ch in output.listed_channels(self.store.get(), "main")]))

        with mock.patch.object(servermod, "wake_scheduler", refresh):
            self._lift_tv_only()  # preview and commit
            self._lift_tv_only(replace=True)  # already clear
            self.assertEqual(seen, [(True, [7, 8])])
            for flags in (["Unused"], ["Sports"], ["Sports", "Unused"]):
                code, body = self.req("PUT", "/api/providers/p1/groups",
                                      {"groups": ["News", "Sports"], "tv_only_groups": flags})
                self.assertEqual(code, 200, body)
            self.assertEqual(seen, [(True, [7, 8]), (True, [7])])

    def test_tv_only_refresh_defers_to_active_dvr_xmltv_sync(self):
        def setup(cfg):
            self._tv_only_setup(cfg)
            cfg["lineups"] = [{"id": "main", "name": "Main", "channels": [7, 8],
                               "guide": "xmltv", "dvr": {"key": "coaxmain"}}]
            cfg["channels_dvr"] = {"url": "http://dvr.example", "enabled": True}
        self.store.update(setup)
        with mock.patch.object(servermod, "wake_scheduler") as wake:
            self._lift_tv_only()
            wake.assert_not_called()
            self.store.update(lambda cfg: cfg["channels_dvr"].update(enabled=False))
            code, body = self.req("PUT", "/api/providers/p1/groups",
                                  {"groups": ["News", "Sports"], "tv_only_changes": {"Sports": True}})
            self.assertEqual(code, 200, body)
            wake.assert_called_once_with(guide=True)

    def test_tv_only_removal_checks_the_resulting_event_group(self):
        # Making Sports a slot group keeps its TS channel out, even as the TV restriction is lifted.
        slot = {"kind": "slots", "zone": "America/New_York"}
        self.store.update(self._tv_only_setup)
        self._lift_tv_only(event_groups={"Sports": slot})
        self.assertEqual(self.store.get()["providers"][0]["event_groups"]["Sports"], slot)

        # Removing both restrictions together would expose the TS channel and split main.
        self.store.update(lambda cfg: cfg["providers"][0].update(tv_only_groups=["Sports"]))
        self._lift_tv_only("share Channels DVR source", event_groups={"Sports": None})
        self.assertEqual(self.store.get()["providers"][0]["event_groups"]["Sports"], slot)

    def test_tv_only_duplicate_number_is_refused_only_with_own_numbers(self):
        def setup(cfg):
            self._tv_only_setup(cfg)
            cfg["lineups"] = [{"id": "main", "name": "Main", "channels": [7, 8]}]
            cfg["channels"][1]["number"] = "47.0"
        self.store.update(setup)
        self._lift_tv_only("already used", replace=True)
        self.store.update(lambda cfg: cfg["lineups"][0].update(start_number=100))
        self._lift_tv_only(replace=True)

    def test_tv_only_new_member_at_game_number_is_refused(self):
        def setup(cfg):
            self._tv_only_setup(cfg)
            cfg["lineups"] = [{"id": "main", "name": "Main", "channels": [7, 8], "number_lineup": "tv"}]
            cfg["channels_dvr"]["url"] = "http://dvr.example"
            cfg["channels"][1]["number"] = "6000.0"
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]), \
                mock.patch("app.guide.gracenote.lineup_numbers", return_value={}) as numbers:
            self._lift_tv_only("live game")
            self.assertTrue(numbers.called)
            self.assertTrue(all(call.args[0] == "" for call in numbers.call_args_list))

    def test_tv_only_split_checks_existing_members_when_games_start(self):
        def setup(cfg):
            self._tv_only_setup(cfg)
            cfg["lineups"].pop()
            cfg["channels"][0]["number"] = "6000"
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            self._lift_tv_only("live game")

    def test_tv_only_preexisting_clashes_stay_editable(self):
        def setup(cfg):
            self._tv_only_setup(cfg)
            # Main already splits into main-hls. Two members already share a game number.
            cfg["channels"][0]["number"] = "6000"
            cfg["channels"].append(channel(10, "TS Ten", "6000"))
            cfg["lineups"][0]["channels"].append(10)
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            self._lift_tv_only()

    def test_attach_order_that_would_split_into_a_collision_is_refused(self):
        # Round 44: the Status-card reorder route runs the same resulting-state guard as PUT.
        self.store.update(self._split_clash_setup)
        code, body = self.req("POST", "/api/channels/8/streams",
                              {"mode": "order", "streams": [{"provider": "p1", "stream_id": "9"},
                                                            {"provider": "p1", "stream_id": "8"}]})
        self.assertEqual(code, 400)
        self.assertIn("share Channels DVR source", body.get("error", ""))
        self.assertEqual([s["stream_id"] for s in self.stored(8)], ["8", "9"])   # unchanged
        code, _body = self.req("POST", "/api/channels/8/streams",
                               {"mode": "order", "streams": [{"provider": "p1", "stream_id": "8"},
                                                             {"provider": "p1", "stream_id": "9"}]})
        self.assertEqual(code, 200)   # a safe reorder still saves

    def test_apply_that_would_split_into_a_collision_is_refused(self):
        # Round 44: Auto-match apply (whole-list replacement here) is guarded like PUT, atomically.
        self.store.update(self._split_clash_setup)
        code, body = self.req("POST", "/api/channels/apply", {"channels": [
            {"id": 8, "streams": [{"provider": "p1", "stream_id": "9"}, {"provider": "p1", "stream_id": "8"}]}]})
        self.assertEqual(code, 400)
        self.assertIn("share Channels DVR source", body.get("error", ""))
        self.assertEqual([s["stream_id"] for s in self.stored(8)], ["8", "9"])   # unchanged
        code, body = self.req("POST", "/api/channels/apply", {"channels": [
            {"id": 8, "guide": {"mode": "gracenote", "station_id": "111"}}]})
        self.assertEqual(code, 200)   # a guide-only apply still saves

    def test_disabling_the_hls_main_into_a_collision_is_refused(self):
        # Round 44: Status Disable promotes the TS backup to main, splitting the lineup: refused.
        self.store.update(self._split_clash_setup)
        code, body = self.req("POST", "/api/channels/8/feed",
                              {"provider": "p1", "stream_id": "8", "disabled": True})
        self.assertEqual(code, 400)
        self.assertIn("share Channels DVR source", body.get("error", ""))
        self.assertFalse(any(s.get("disabled") for s in self.stored(8)))   # flag unchanged
        self.hub.feed_disabled.assert_not_called()
        self.hub.feed_disabled.return_value = None   # the mock's hubs answer is not JSON-safe
        code, _body = self.req("POST", "/api/channels/8/feed",
                               {"provider": "p1", "stream_id": "9", "disabled": True})
        self.assertEqual(code, 200)   # disabling the backup changes no split: saves

    def test_ignore_numbering_wins_over_the_tv_cache_in_the_game_guard(self):
        # Round 44: DVR ignore numbering assigns numbers itself, so an empty TV cache must
        # not make the guard treat the lineup as sending stored numbers (bulk enable here).
        def setup(cfg):
            cfg["channels"][1]["number"] = "6000"
            cfg["channels"][1]["enabled"] = False
            cfg["lineups"][0]["channels"] = [1, 2]
            cfg["lineups"][0]["number_lineup"] = "tv1"
            cfg["lineups"][0]["start_number"] = 100
            cfg["lineups"][0]["dvr"] = {"numbering": "ignore"}
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]), \
                mock.patch("app.guide.gracenote.lineup_numbers", return_value={}):
            code, _body = self.req("POST", "/api/channels/bulk-update", {"ids": [2], "set": {"enabled": True}})
        self.assertEqual(code, 200)

    def test_edit_making_a_lineup_send_games_checks_every_listed_channel(self):
        # Round 47: promoting channel 8's TS stream splits all-HLS main, making it send the
        # live game at 6000 — channel 7 already sits at 6000 and is not the edited channel.
        def setup(cfg):
            self._split_clash_setup(cfg)
            cfg["lineups"] = [l for l in cfg["lineups"] if l["id"] == "main"]
            next(c for c in cfg["channels"] if c["id"] == 7).update(number="6000")
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            code, body = self.req("PUT", "/api/channels/8",
                                  {"streams": [{"provider": "p1", "stream_id": "9"},
                                               {"provider": "p1", "stream_id": "8"}]})
        self.assertEqual(code, 400)
        self.assertIn("live game", body.get("error", ""))
        self.assertEqual([s["stream_id"] for s in self.stored(8)], ["8", "9"])   # unchanged
        # Control: with channel 7 off the game number the same edit saves and splits the lineup.
        self.store.update(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 7).update(number="47"))
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            code, _body = self.req("PUT", "/api/channels/8",
                                   {"streams": [{"provider": "p1", "stream_id": "9"},
                                                {"provider": "p1", "stream_id": "8"}]})
        self.assertEqual(code, 200)

    def test_bulk_enable_making_a_lineup_send_games_checks_every_listed_channel(self):
        # Round 47: enabling the TS channel splits all-HLS main into game-sending; channel 7's
        # stored 6000 is then held by the live game and the bulk enable is refused.
        def setup(cfg):
            self._split_clash_setup(cfg)
            cfg["lineups"] = [l for l in cfg["lineups"] if l["id"] == "main"]
            next(c for c in cfg["channels"] if c["id"] == 7).update(number="6000")
            next(c for c in cfg["channels"] if c["id"] == 8).update(enabled=False)
            next(c for c in cfg["channels"] if c["id"] == 8)["streams"] = [{"provider": "p1", "stream_id": "9"}]
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            code, body = self.req("POST", "/api/channels/bulk-update", {"ids": [8], "set": {"enabled": True}})
        self.assertEqual(code, 400)
        self.assertIn("live game", body.get("error", ""))
        self.assertIs(next(c for c in self.store.get()["channels"] if c["id"] == 8).get("enabled"), False)
        with mock.patch("app.sports.channels.channels", return_value=[]):
            code, _body = self.req("POST", "/api/channels/bulk-update", {"ids": [8], "set": {"enabled": True}})
        self.assertEqual(code, 200)   # no live games: the same enable saves

    def test_numbering_failure_is_flagged_and_carries_no_diffs(self):
        # Round 47: when numbering raises, fallback rows stay editable but the lineup is not
        # certified: numbering_failed is set and no row diffs are computed from stored numbers.
        cfg = config([channel(1, "Raccoon News", "40", "111")])
        devices = [device("M3U-coaxmain", theirs("coax-1", "99", "Raccoon News"))]
        with mock.patch("app.guide.output.numbered", side_effect=RuntimeError("boom")):
            view = lineupview.build(cfg, {}, devices)
        self.assertTrue(view["lineups"][0].get("numbering_failed"))
        self.assertEqual(view["rows"][0]["diff"], [])

    def test_bulk_enable_at_a_game_held_number_is_refused(self):
        # Round 38: bulk Enable runs the same live-game guard as the single-channel save.
        def setup(cfg):
            cfg["channels"][1]["number"] = "6000"
            cfg["channels"][1]["enabled"] = False
            cfg["lineups"][0]["channels"] = [1, 2]
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            code, body = self.req("POST", "/api/channels/bulk-update", {"ids": [2], "set": {"enabled": True}})
        self.assertEqual(code, 400)
        self.assertIn("live game", body.get("error", ""))
        self.assertIs(next(c for c in self.store.get()["channels"] if c["id"] == 2).get("enabled"), False)

    def test_bulk_enable_game_guard_follows_the_tv_numbering_result(self):
        # Round 42: a TV-numbered lineup whose stations read sends TV numbers (the stored
        # number cannot clash with a game row); unread, the playlist falls back to stored
        # numbers, so the same save is refused at a game-held number.
        def setup(cfg):
            cfg["channels"][1]["number"] = "6000"
            cfg["channels"][1]["enabled"] = False
            cfg["lineups"][0]["channels"] = [1, 2]
            cfg["lineups"][0]["number_lineup"] = "tv1"
        self.store.update(setup)
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]), \
                mock.patch("app.guide.gracenote.lineup_numbers", return_value={"stations": {"CNN": "10"}}):
            code, _body = self.req("POST", "/api/channels/bulk-update", {"ids": [2], "set": {"enabled": True}})
            self.assertEqual(code, 200)   # readable TV numbers: the stored 6000 is not sent
        self.store.update(lambda cfg: cfg["channels"][1].update(enabled=False))
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]), \
                mock.patch("app.guide.gracenote.lineup_numbers", return_value={}):
            code, body = self.req("POST", "/api/channels/bulk-update", {"ids": [2], "set": {"enabled": True}})
            self.assertEqual(code, 400)   # unread TV table: stored numbers are sent, game holds 6000
            self.assertIn("live game", body.get("error", ""))
        self.assertIs(next(c for c in self.store.get()["channels"] if c["id"] == 2).get("enabled"), False)

    def test_automatic_lineup_id_stays_within_64_chars(self):
        # Round 38: a 64-character slug that collides takes a suffix without passing 64 chars
        # (guide.check_id accepts at most 64, or the lineup's XMLTV cannot be built).
        long_id = "a" * 64
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": long_id, "name": "Long", "channels": []}))
        code, body = self.req("POST", "/api/lineups", {"name": long_id})
        self.assertEqual(code, 200)
        self.assertLessEqual(len(body["id"]), 64)
        self.assertTrue(body["id"].endswith("-2"))

    def test_lineup_create_rejects_a_source_key_collision(self):
        # Rounds 29-30: split "news" serves M3U-coaxnewshls for its HLS part, the same source a
        # lineup "news-hls" serves as TS: one DVR source cannot hold both playlists. Creation
        # refuses the colliding id (an automatic id steps aside instead), while an existing
        # colliding config still validates and loads (validate must not refuse to start).
        # (Orders.setUp has already served the app.)
        mixed = [channel(7, "HLS Cats", "47", streams=[{"provider": "p1", "stream_id": "7", "format": "hls",
                                                        "url": "https://example.invalid/7.m3u8"}]),
                 channel(8, "TS Cats", "48", streams=[{"provider": "p1", "stream_id": "8", "format": "ts",
                                                       "url": "https://example.invalid/8.ts"}])]

        def set_up(cfg):
            cfg["channels"] = list(mixed)
            cfg["lineups"] = [{"id": "news", "name": "News", "channels": [7, 8], "direct_hls": True}]
        self.store.update(set_up)

        create = lambda body: self.req("POST", "/api/lineups", body)   # noqa: E731

        code, body = create({"id": "news-hls", "name": "News HLS"})
        self.assertEqual(code, 400)
        self.assertIn("share Channels DVR source", body.get("error", ""))
        code, body = create({"name": "News HLS"})   # automatic id steps aside to news-hls-2
        self.assertEqual((code, body.get("id")), (200, "news-hls-2"))
        code, body = create({"id": "news_hls", "name": "Other"})
        self.assertEqual(code, 400)

        def collide(cfg):
            cfg["lineups"] = [{"id": "news", "name": "News", "channels": [7, 8], "direct_hls": True},
                              {"id": "news-hls", "name": "News HLS", "channels": [8]}]
        self.store.update(collide)   # an existing colliding config still saves and loads
        configmod.validate(self.store.get())

        put_lineup = lambda lid, body: self.req("PUT", "/api/lineups/" + lid, body)   # noqa: E731

        # Round 31: edits that do not change the pre-existing clash still save (rename, switch off).
        code, _body = put_lineup("news", {"name": "News Renamed"})
        self.assertEqual(code, 200)
        code, _body = put_lineup("news-hls", {"enabled": False})
        self.assertEqual(code, 200)

        # Round 31: an edit that newly creates the clash is refused (direct_hls flip, membership).
        def unsplit(cfg):
            cfg["lineups"] = [{"id": "news", "name": "News", "channels": [7, 8], "direct_hls": False},
                              {"id": "news-hls", "name": "News HLS", "channels": [8], "enabled": True}]
        self.store.update(unsplit)
        code, body = put_lineup("news", {"direct_hls": True})
        self.assertEqual(code, 400)
        self.assertIn("share Channels DVR source", body.get("error", ""))
        self.assertIs(self.store.get()["lineups"][0].get("direct_hls"), False)
        # Membership: news is direct_hls again but holds only the TS channel; adding the HLS
        # channel 7 through its channel edit would split it into the collision.
        def ts_only(cfg):
            cfg["lineups"] = [{"id": "news", "name": "News", "channels": [8], "direct_hls": True},
                              {"id": "news-hls", "name": "News HLS", "channels": [8], "enabled": True}]
        self.store.update(ts_only)
        code, body = self.put_channel(7, {"lineups": ["news"]})
        self.assertEqual(code, 400)
        self.assertIn("share Channels DVR source", body.get("error", ""))
        news = next(l for l in self.store.get()["lineups"] if l["id"] == "news")
        self.assertNotIn(7, news["channels"])   # the refused save left membership unchanged

        # Round 32: switching a disabled direct_hls lineup back on can newly split it into a
        # clash, and is refused; removing the last TS channel out of a clash is allowed.
        def disabled_split(cfg):
            cfg["lineups"] = [{"id": "news", "name": "News", "channels": [7, 8], "direct_hls": True,
                               "enabled": False},
                              {"id": "news-hls", "name": "News HLS", "channels": [8], "enabled": True}]
        self.store.update(disabled_split)
        code, body = put_lineup("news", {"enabled": True})
        self.assertEqual(code, 400)
        self.assertIn("share Channels DVR source", body.get("error", ""))
        self.assertIs(next(l for l in self.store.get()["lineups"] if l["id"] == "news").get("enabled"), False)
        self.store.update(collide)
        code, body = self.put_channel(8, {"lineups": ["news-hls"]})   # news loses its TS channel: clash clears
        self.assertEqual(code, 200)
        self.assertEqual(next(l for l in self.store.get()["lineups"] if l["id"] == "news")["channels"], [7])

        # Round 33: joining a lineup that already has a clash, creating none new, saves.
        self.store.update(collide)
        self.store.update(lambda cfg: cfg["channels"].append(channel(9, "Extra Nine", "49")))
        code, body = self.put_channel(9, {"lineups": ["news"]})
        self.assertEqual(code, 200)

    def test_auto_number_rejects_duplicate_numbers_within_the_batch(self):
        # Round 31: step 0.01 rounds two targets onto one saved number ("10" and "10.0"):
        # the second is refused inside the lock, nothing saved (the page blocks this too).
        self.store.update(lambda cfg: cfg["lineups"][0].update(channels=[1, 2]))
        code, body = self.req("POST", "/api/channels/auto-number",
                              {"start": 10, "step": 0.01, "ids": [1, 2], "only_enabled": False})
        self.assertEqual(code, 400)
        self.assertIn("given twice", body.get("error", ""))
        self.assertEqual(self.store.get()["channels"][0]["number"], "40")

    def test_auto_number_refuses_a_number_another_channel_currently_holds(self):
        # Round 30: the holder check runs inside the lock against current numbers, so a holder
        # moved since the page read it still blocks (and the channel's own number stays free).
        self.store.update(lambda cfg: cfg["lineups"][0].update(channels=[1, 2]))

        autonumber = lambda start: self.req(   # noqa: E731
            "POST", "/api/channels/auto-number",
            {"start": start, "step": 1, "ids": [1], "only_enabled": False})

        code, body = autonumber(41)
        self.assertEqual(code, 400)
        self.assertIn("already used", body.get("error", ""))
        self.assertEqual(self.store.get()["channels"][0]["number"], "40")
        code, body = autonumber(40)
        self.assertEqual((code, body), (200, {"numbers": {"1": "40"}}))

    def test_setting_a_number_a_live_game_holds_is_refused(self):
        # Rounds 30-31: the single-channel edit runs the same live-game guard as auto-number, by
        # value, on the resulting state: renumbering, re-enabling at 6000, and moving into the
        # lineup are refused; the unchanged own number still saves.
        with mock.patch("app.sports.channels.channels", return_value=[dict(GAME)]):
            code, body = self.put_channel(1, {"number": "6000"})
            self.assertEqual(code, 400)
            self.assertIn("live game", body.get("error", ""))
            self.assertEqual(self.store.get()["channels"][0]["number"], "40")
            code, body = self.put_channel(1, {"number": "6000.0"})   # same value, other spelling
            self.assertEqual(code, 400)
            code, body = self.put_channel(1, {"number": "40"})   # unchanged own number: allowed
            self.assertEqual(code, 200)
            code, body = self.put_channel(1, {"number": "6001"})
            self.assertEqual(code, 200)
            self.assertEqual(self.store.get()["channels"][0]["number"], "6001")
            # Moving into the lineup at a game-held number in the same save is refused too.
            def park_two(cfg):
                next(c for c in cfg["channels"] if c["id"] == 2)["number"] = "6000"
                cfg["lineups"][0].update(channels=[1])
            self.store.update(park_two)
            code, body = self.put_channel(2, {"lineups": ["main"]})
            self.assertEqual(code, 400)
            self.assertIn("live game", body.get("error", ""))
            # Re-enabling a disabled channel already numbered 6000 is refused too.
            def disable_at_6000(cfg):
                ch = cfg["channels"][0]
                ch["number"], ch["enabled"] = "6000", False
            self.store.update(disable_at_6000)
            code, body = self.put_channel(1, {"enabled": True})
            self.assertEqual(code, 400)
            self.assertIn("live game", body.get("error", ""))
            self.assertIs(self.store.get()["channels"][0].get("enabled"), False)

    def test_hub_is_not_told_to_switch(self):
        # Round 14: the order actually saves (the new stream's station matches the channel's, put
        # first ahead of the retained disabled backup), and saving it still tells the hub nothing.
        self.set_channel_station(2, "111")
        self.write_catalog_stations({"3": "111"})
        self.hub.reset_mock()
        code, body = self.post({"id": 2, "was": self.was2(), "streams": refs("3", "2", "1")})
        self.assertEqual((code, body), (200, {"updated": [2], "stale": []}))
        self.assertEqual(self.stored(2), [refs("3")[0], refs("2", disabled=True)[0], refs("1")[0]])
        self.assertEqual(self.hub.mock_calls, [])


if __name__ == "__main__":
    unittest.main()
