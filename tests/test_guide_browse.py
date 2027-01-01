import collections
import itertools
import datetime
import json
import os
import random
import re
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock

from app import guide
from app.guide import browse, dvrguide, index
from app.guide.browse import Browser, Filters
from app.providers import catalog
from app.server import CatalogCache

NOW = 1796587200
HOUR = 3600
MAIN, OTHER = "M3U-coaxmain", "M3U-coaxother"     # channels_dvr.device_id of the lineups "main" and "other"


def stream(sid, name, group="News", tvg_id="", **more):
    return {"stream_id": sid, "name": name, "group": group, "logo": "", "tvg_id": tvg_id,
            "url": "http://host.example/live/someuser/somepass/%s.ts" % sid, **more}


def channel(cid, name, *refs, **more):
    """A coax channel; refs are "<provider>/<stream id>", the main stream first."""
    out = {"id": cid, "uuid": "u%s" % cid, "name": name, "number": "", "group": "", "logo": "", "enabled": True,
           "streams": [dict(zip(("provider", "stream_id"), r.split("/"))) for r in refs], "guide": {"mode": "none"}}
    out.update(more)
    return out


def dvr(number="", name="", station="", enabled=True, **more):
    return {"source": "Tuner", "number": number, "name": name, "call_sign": "", "station": station, "logo": "",
            "hd": None, "favorite": None, "enabled": enabled, "collections": [], **more}


class GuideCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = os.path.join(tmp.name, "cache")
        os.mkdir(self.cache)
        for owner, name, value in ((guide, "CACHE_DIR", self.cache), (catalog, "DATA_DIR", tmp.name)):
            patch = mock.patch.object(owner, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        index._notes.clear()
        index._logged.clear()
        self.clock = NOW
        self.config = {
            "providers": [{"id": "p1", "name": "One", "groups": ["News"], "event_groups": {},
                           "lines": [{"username": "someuser", "password": "somepass"}]}],
            "channels": [], "xmltv_sources": [],
            "lineups": [{"id": "main", "guide": "per-channel", "channels": []},
                        {"id": "other", "guide": "per-channel", "channels": []}]}
        self.browser = Browser(lambda: self.config, CatalogCache(tmp.name), now=lambda: self.clock)

    def catalog(self, pid, *streams):
        with open(os.path.join(self.cache, "catalog-%s.json" % pid), "w", encoding="utf-8") as f:
            json.dump({"groups": sorted({s["group"] for s in streams}), "streams": streams}, f)

    def index(self, source, covered=(), channels=None, stop=NOW + 3600):
        """Write an index: each of `covered` gets one program that ends at `stop`."""
        w = index.Writer(source, now=NOW)
        for key, data in (channels or {}).items():
            w.channel(key, data)
        for key in covered:
            w.program(key, NOW - 600, stop, "Raccoon Hour")
        w.program("unused", NOW, NOW + 6 * 3600, "So the file is never empty")
        w.commit()

    def dvr(self, channels, covered=()):
        """The "dvr" index, from {"<device>/<id>": dvr(...)}."""
        self.index("dvr", covered, {k: {**d, "device": k.split("/")[0], "id": k.split("/")[1]}
                                    for k, d in channels.items()})

    def write(self, source, programs, channels=None, origin=""):
        """Write an index from {channel: [(start, stop, title, subtitle, desc, image, program_id)]}, the last four
        optional, and for "dvr" its channels as in dvr()."""
        w = index.Writer(source, now=NOW, origin=origin)
        for key, data in (channels or {}).items():
            w.channel(key, {**data, "device": key.split("/")[0], "id": key.split("/")[1]})
        for key, airings in programs.items():
            for airing in airings:
                w.program(key, *airing)
        w.commit()

    def damage(self, source):
        with open(index.path(source), "w", encoding="utf-8") as f:
            f.write("not a database " * 10)

    def rows(self, **filters):
        return self.browser.rows(Filters(**filters))

    def keys(self, **filters):
        return [r.key for r in self.rows(**filters)]

    def row(self, key, **filters):
        return next(r for r in self.rows(**filters) if r.key == key)

    def programs(self, key, **filters):
        r = self.row(key, **filters)
        return r.source, r.channel, r.how


class RowsTest(GuideCase):
    # Which rows there are

    def test_a_copy_of_another_server_that_comes_during_a_build(self):
        self.config["channels_dvr"] = {"url": "http://one.example:8089"}
        stamp = dvrguide.stamp

        def write(url):
            w = index.Writer("dvr", now=NOW, origin=dvrguide._origin({"channels_dvr": {"url": url}}))
            w.channel("D/1", {**dvr("5", "Raccoon News"), "device": "D", "id": "1"})
            w.program("D/1", NOW, NOW + 3600, "Raccoon Hour")
            w.commit()

        def replaced(config):
            found = stamp(config)
            write("http://two.example:8089")
            return found
        write("http://one.example:8089")
        self.assertEqual(set(browse._dvr_channels(self.config)), {"D/1"})
        with mock.patch.object(dvrguide, "stamp", replaced):
            self.assertEqual(browse._dvr_channels(self.config), {})

    def test_backup_target_conflict_comes_after_compatible_channel(self):
        self.catalog("p1", *(stream(str(i), "Metro News", feed={"language": lang})
                             for i, lang in enumerate(("en", "es", "es"), 1)))
        self.config["channels"] = [channel(7, "Metro News", "p1/1"), channel(8, "Metro News", "p1/2")]
        choices = self.browser.backup_targets(self.browser.row("s:p1/3"))
        self.assertEqual([(c["id"], c["reason"]) for c in choices], [(8, "same name"), (7, "Different language")])

    def test_backup_target_counts_only_current_automatch_peers(self):
        self.catalog("p1", stream("1", "Metro News"), stream("2", "Metro News HD", feed={"language": "en"}),
                     stream("3", "Metro News", "Pluto TV", feed={"language": "es"}),
                     stream("4", "Metro News", "UK| NEWS", feed={"language": "es"}))
        self.config["channels"] = [channel(7, "Metro News", "p1/1")]
        provider = self.config["providers"][0]
        provider["groups"].append("UK| NEWS")
        row = self.browser.row("s:p1/2")

        def reason():
            return self.browser.backup_targets(row)[0]["reason"]

        self.assertEqual(reason(), "same name")
        provider.update(type="fastchannels", groups=[])
        self.assertEqual(reason(), "same name")
        provider["groups"].append("Pluto TV")
        self.assertEqual(reason(), "Multiple feed variants")

    def test_backup_targets_skip_unrelated_feeds(self):
        self.catalog("p1", stream("1", "Metro News"), stream("2", "Metro News HD"), stream("3", "Sport"))
        self.config["channels"] = [channel(7, "Metro News", "p1/1")]
        with mock.patch.object(browse.backups, "_evidence", wraps=browse.backups._evidence) as evidence:
            self.browser.backup_targets(self.browser.row("s:p1/3"))
            evidence.assert_not_called()
            self.browser.backup_targets(self.browser.row("s:p1/2"))
            self.assertTrue(evidence.called)
            self.assertNotIn("Sport", [call.args[0].get("name") for call in evidence.call_args_list])

    def test_stream_on_enabled_channel_not_doubled(self):
        self.catalog("p1", stream("1", "Raccoon News"), stream("2", "Raccoon News 2"), stream("3", "Cat Court"))
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", "p1/2")]      # main and backup
        self.assertEqual(self.keys(), ["c:7", "s:p1/3"])

    def test_provider_source_shows_it_tagged(self):
        self.catalog("p1", stream("1", "Raccoon News"), stream("2", "Cat Court"))
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1")]
        self.assertEqual([(r.key, r.state, r.channel_id) for r in self.rows(source="provider:p1")],
                         [("s:p1/2", "", None), ("s:p1/1", "added", 7)])
        self.assertEqual(self.keys(source="provider:p9"), [])

    def test_stream_ref_by_its_old_id_is_the_same_stream(self):
        from app.providers import m3u
        self.catalog("p1", stream("new", "Raccoon News"))
        old = m3u.legacy_stream_id(stream("new", "")["url"])
        self.config["channels"] = [channel(7, "Raccoon News", "p1/" + old)]
        self.index("events", ["p1/new"])
        self.assertEqual(self.keys(), ["c:7"])
        self.assertEqual(self.programs("c:7"), ("events", "p1/new", "own"))

    def test_coax_channel_in_dvr_once(self):
        self.config["channels"] = [channel(7, "Raccoon News", number="900")]
        self.dvr({MAIN + "/coax-7": dvr("12", "Raccoon News", favorite=True, collections=["A"]),
                  OTHER + "/coax-7": dvr("40", "Raccoon News", collections=["B"]),
                  "HDHR/5.1": dvr("5.1", "WJZ"), "HDHR/coax-7": dvr("6", "Not coax's device")})
        self.assertEqual(self.keys(), ["d:HDHR/5.1", "d:HDHR/coax-7", "c:7"])
        row = self.row("c:7")
        self.assertEqual((row.kind, row.number, row.favorite, row.channel_id), ("coax", "12", True, 7))
        self.assertEqual((row.dvr_sources, row.collections), ((MAIN, OTHER), ("A", "B")))
        self.assertEqual(self.keys(source="dvr:" + OTHER), ["c:7"])
        self.assertEqual(self.keys(source="dvr:HDHR"), ["d:HDHR/5.1", "d:HDHR/coax-7"])

    def test_dvr_copy_of_a_deleted_or_disabled_coax_channel_left_out(self):
        self.config["channels"] = [channel(7, "Raccoon News", enabled=False)]
        self.dvr({MAIN + "/coax-7": dvr("1", "Raccoon News"), MAIN + "/coax-8": dvr("2", "Gone")})
        self.assertEqual(self.keys(), [])

    def test_hidden_dvr_channel_is_no_row(self):
        self.dvr({"HDHR/5.1": dvr("5.1", "WJZ"), "HDHR/5.2": dvr("5.2", "Decades", enabled=False)})
        self.assertEqual(self.keys(), ["d:HDHR/5.1"])

    def test_hidden_in_dvr_leaves_no_stream_row(self):
        self.catalog("p1", stream("1", "Raccoon News"), stream("2", "Cat Court"))
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1")]
        self.dvr({MAIN + "/coax-7": dvr("1", "Raccoon News", enabled=False)})
        self.assertEqual(self.keys(), ["s:p1/2"])
        self.assertEqual(self.row("s:p1/1", source="provider:p1").state, "added")

    def test_hidden_in_one_lineup_only_stays(self):
        self.config["channels"] = [channel(7, "Raccoon News", guide={"mode": "gracenote", "station_id": "111"})]
        self.dvr({MAIN + "/coax-7": dvr("1", "Raccoon News", enabled=False, favorite=True, collections=["A"]),
                  OTHER + "/coax-7": dvr("2", "Raccoon News")}, [MAIN + "/coax-7", OTHER + "/coax-7"])
        row = self.row("c:7")
        self.assertEqual((row.number, row.dvr_sources, row.favorite, row.collections), ("2", (OTHER,), False, ()))
        self.assertEqual(row.channel, OTHER + "/coax-7")
        self.assertEqual(self.keys(source="dvr:" + MAIN), [])

    def test_copy_in_a_switched_off_lineup_is_not_used(self):
        """Channels DVR keeps a switched-off lineup's channels until its next refresh: the row takes the number,
        programs and sources of the copy in the lineup that is on."""
        self.config["lineups"][0]["enabled"] = False
        for lu in self.config["lineups"]:
            lu["channels"] = [7]
        self.config["channels"] = [channel(7, "Raccoon News", guide={"mode": "gracenote", "station_id": "111"})]
        self.dvr({MAIN + "/coax-7": dvr("12", "Raccoon News", favorite=True, collections=["A"]),
                  OTHER + "/coax-7": dvr("40", "Raccoon News")}, [MAIN + "/coax-7", OTHER + "/coax-7"])
        row = self.row("c:7")
        self.assertEqual((row.number, row.dvr_sources, row.favorite, row.collections), ("40", (OTHER,), False, ()))
        self.assertEqual(row.channel, OTHER + "/coax-7")
        self.assertEqual(self.keys(source="dvr:" + MAIN), [])

    def test_disabled_channel_stream_is_off_with_channel_id(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", enabled=False)]
        self.assertEqual([(r.key, r.state, r.channel_id) for r in self.rows()], [("s:p1/1", "off", 7)])

    def test_disabled_and_enabled_channel_counts_as_added(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.config["channels"] = [channel(7, "Off", "p1/1", enabled=False), channel(8, "On", "p1/1"),
                                   channel(9, "Off too", "p1/1", enabled=False)]
        self.assertEqual(self.keys(), ["c:8"])
        row = self.row("s:p1/1", source="provider:p1")
        self.assertEqual((row.state, row.channel_id), ("added", 8))

    def test_channel_only_in_lineups_switched_off_left_out(self):
        self.catalog("p1", stream("1", "Raccoon News", tvg_id="rn.us"), stream("2", "Cat Court"))
        self.write("xmltv-p1", {"rn.us": [(NOW, NOW + HOUR, "Late Raccoons")]})
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", guide={
            "mode": "xmltv", "xmltv_id": "rn.us", "xmltv_provider": "p1"}), channel(8, "Dog Park")]
        main, other = self.config["lineups"]

        def state():
            self.config = dict(self.config)         # replaced, as the store does it
            return (self.keys(), [c["id"] for c in self.browser.backup_targets(self.browser.row("s:p1/2"))],
                    self.browser.airings(Filters(), "late", 0, 10)["total"])
        shown, hidden = (["c:8", "c:7", "s:p1/2"], [8, 7], 1), (["c:8", "s:p1/2"], [8], 0)
        self.assertEqual(state(), shown)            # in no lineup at all: the Channels page shows it
        main.update(channels=[7], enabled=False)
        self.assertEqual(state(), hidden)
        row = self.row("s:p1/1", source="provider:p1")      # the stream is still on it
        self.assertEqual((row.state, row.channel_id), ("added", 7))
        self.dvr({MAIN + "/coax-7": dvr("1", "Raccoon News")})      # a copy read before the lineup was switched off
        self.assertEqual(state(), hidden)
        other["channels"] = [7]
        self.assertIn("c:7", state()[0])
        other["enabled"] = False
        self.assertEqual(state(), hidden)

    def test_unpicked_group_needs_all_groups(self):
        self.catalog("p1", stream("1", "Raccoon News"), stream("2", "Foreign", "Elsewhere"))
        self.assertEqual(self.keys(), ["s:p1/1"])
        self.assertEqual(self.keys(source="provider:p1"), ["s:p1/1"])
        self.assertEqual(self.keys(all_groups=True), ["s:p1/2", "s:p1/1"])
        self.assertEqual([r.picked for r in self.rows(all_groups=True)], [False, True])

    def test_provider_off_not_shown(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.config["channels"] = [channel(7, "Only there", "p1/1")]
        self.config["providers"][0]["enabled"] = False
        self.assertEqual(self.keys(all_groups=True), [])
        self.assertEqual(self.keys(source="provider:p1", all_groups=True), [])

    # Where programs come from

    def test_event_group_never_uses_provider_xmltv(self):
        self.config["providers"][0].update(groups=["News", "Games"], event_groups={
            "Games": {"kind": "slots", "zone": "America/New_York"}, "Unpicked": {"kind": "slots"}})
        self.catalog("p1", stream("1", "Comedy Central", "Games", "cc"), stream("2", "Game 2", "Games", "cc"),
                     stream("3", "Comedy Central", "Games", "cc"), stream("4", "Not an event", "Unpicked", "cc"))
        self.index("xmltv-p1", ["cc"])
        self.index("events", ["p1/2"])
        self.dvr({"HDHR/1": dvr("1", "Comedy Central", "111"), MAIN + "/coax-7": dvr("2", "Comedy Central", "111")},
                 ["HDHR/1", MAIN + "/coax-7"])
        self.config["channels"] = [channel(7, "Comedy Central", "p1/1", guide={
            "mode": "xmltv", "station_id": "111", "xmltv_id": "cc"})]
        self.assertEqual(self.programs("c:7"), ("", "", ""))
        self.assertEqual(self.programs("s:p1/2"), ("events", "p1/2", "own"))
        self.assertEqual(self.programs("s:p1/3"), ("", "", ""))
        self.assertEqual(self.programs("s:p1/4", all_groups=True), ("xmltv-p1", "cc", "own"))

    def test_team_channel_shows_the_game_of_its_own_name(self):
        """As the lineup XMLTV does (events._team): the channel's name first, so a renamed channel's game, or none."""
        from app.guide import eventindex, events, schedule
        now = datetime.datetime.fromtimestamp(NOW, datetime.timezone.utc)
        self.config["providers"][0].update(groups=["EPL"], event_groups={"EPL": {"kind": "teams", "league": "soccer/eng.1"}})
        self.catalog("p1", stream("1", "EPL Team 01", "EPL"), stream("2", "Arsenal", "EPL"))
        self.config["lineups"][0]["channels"] = [7, 8]
        self.config["channels"] = [channel(7, "Arsenal", "p1/1"), channel(8, "My renamed channel", "p1/2")]
        game = {"id": "1", "teams": ["Arsenal", "Chelsea"], "start": now + datetime.timedelta(minutes=30),
                "place": "", "league": "Premier League"}
        with mock.patch.object(schedule, "cached_games", lambda league, day: [game]), \
                mock.patch.object(schedule, "cached_teams", lambda league: [{"name": "Arsenal"}, {"name": "Chelsea"}]), \
                mock.patch.object(events.Espn, "_is", staticmethod(lambda name, team, level: name == team["name"])):
            eventindex.rebuild(self.config, now=now)
            with self.assertLogs("coax.guide.events", "WARNING"):      # channel 8 names no team
                _channels, sent = events.entries(self.config, "main", now=now,
                                                 guide=events.Guide({}, now=now, espn=events.Espn(offline=True)))
        sent = {p.get("channel") for p in sent if p.findtext("sub-title") == "Arsenal at Chelsea"}
        self.assertEqual(sent, {"coax-7"})
        rows = {r["key"]: [(p["title"], p["subtitle"]) for p in r["programs"]]
                for r in self.browser.grid(Filters(), "", NOW, 6, 0, 50)["rows"]}
        self.assertEqual(rows["c:7"], [("Premier League", "Arsenal at Chelsea")])
        self.assertEqual(rows["c:8"], [])
        self.assertEqual(self.programs("c:8"), ("", "", ""))
        self.assertEqual(self.programs("s:p1/2", source="provider:p1"), ("events", "p1/2", "own"))   # the stream's own

    def test_plays_is_what_the_feeds_say(self):
        """A row plays when _feeds gives it a stream, or a Channels DVR device: checked for every kind of row."""
        self.catalog("p1", stream("1", "Raccoon News"), stream("2", "Cat Court"))
        self.config["channels"] = [channel(7, "Plays", "p1/1"),
                                   channel(9, "Disabled", streams=[{"provider": "p1", "stream_id": "1",
                                                                    "disabled": True}]), channel(10, "None")]
        self.dvr({"A/1": dvr("1", "Dog Den")})
        rows = {r["key"]: r["plays"] for r in self.browser.grid(Filters(), "", NOW, 3, 0, 50)["rows"]}
        config = self.config
        for row in self.rows():
            if row.key in rows:
                feeds = browse._feeds(config, row, guide.Logins(config))
                self.assertEqual(rows[row.key], any(f["kind"] == "stream" or f["device"] for f in feeds), row.key)
        self.assertEqual({k: rows.get(k) for k in ("c:7", "c:9", "c:10", "s:p1/2", "d:A/1")},
                         {"c:7": True, "c:9": False, "c:10": False, "s:p1/2": True, "d:A/1": True})

    def test_program_source_order(self):
        guide_both = {"mode": "gracenote", "station_id": "111", "xmltv_id": "cc"}
        self.catalog("p1", stream("1", "Comedy Central", tvg_id="cc"), stream("2", "Comedy Central", tvg_id="cc"))
        self.config["channels"] = [channel(7, "Comedy Central", "p1/1", guide=guide_both),
                                   channel(8, "Comedy Central", "p1/1", guide=guide_both)]
        channels = {"A/1": dvr("1", "Comedy Central", "111"), "A/2": dvr("2", "Comedy Central", "111"),
                    MAIN + "/coax-7": dvr("3", "Comedy Central", "111")}

        # (covered in dvr, in xmltv, in events) and the programs of: a DVR channel, a coax channel in Channels DVR, a
        # coax channel that is not in it, a stream
        dvr_2 = ("dvr", "A/2", "id")
        xmltv, none = ("xmltv-p1", "cc", "own"), ("", "", "")
        for covered, expected in (
                ((["A/1", "A/2", MAIN + "/coax-7"], ["cc"], ["p1/1", "p1/2"]),
                 (("dvr", "A/1", "own"), ("dvr", MAIN + "/coax-7", "own"), ("dvr", "A/1", "id"), xmltv)),
                ((["A/2"], [], ["p1/1", "p1/2"]), (dvr_2, dvr_2, dvr_2, ("events", "p1/2", "own"))),
                ((["A/2"], [], []), (dvr_2, dvr_2, dvr_2, ("dvr", "A/2", "name"))),
                (([], ["cc"], ["p1/1", "p1/2"]), (none, xmltv, xmltv, xmltv)),
                (([], [], ["p1/1", "p1/2"]),
                 (none, ("events", "p1/1", "own"), ("events", "p1/1", "own"), ("events", "p1/2", "own"))),
                (([], [], []), (none, none, none, none))):
            with self.subTest(covered=covered):
                self.dvr(channels, covered[0])
                self.index("xmltv-p1", covered[1])
                self.index("events", covered[2])
                self.assertEqual(tuple(map(self.programs, ("d:A/1", "c:7", "c:8", "s:p1/2"))), expected)

    def test_xmltv_source_of_a_coax_channel(self):
        self.config["xmltv_sources"] = [{"id": "x1", "url": "http://x.example/guide.xml"}]
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", guide={
            "mode": "xmltv", "xmltv_id": "rn", "xmltv_provider": "x1"})]
        self.index("xmltv-p1", ["rn"])
        self.index("xmltv-x1", ["rn"])
        self.assertEqual(self.programs("c:7"), ("xmltv-x1", "rn", "own"))

    def test_event_coming_back_from_dvr_is_read_from_events(self):
        self.catalog("p1", stream("1", "Raccoons at Cats"))
        self.index("events", ["p1/1"])
        self.index("xmltv-p1", ["rc"])
        self.dvr({MAIN + "/coax-7": dvr("1", "Raccoons at Cats")}, [MAIN + "/coax-7"])
        events, own = ("events", "p1/1", "own"), ("dvr", MAIN + "/coax-7", "own")
        xmltv = ("xmltv-p1", "rc", "own")
        for expected, fields in (
                (events, {"mode": "none"}),
                (events, {"mode": "xmltv", "xmltv_id": "not covered"}),
                (xmltv, {"mode": "gracenote", "xmltv_id": "rc"}),       # not sent to Channels DVR, but its own
                (own, {"mode": "xmltv", "xmltv_id": "rc"}),
                (own, {"mode": "gracenote", "station_id": "111"})):
            with self.subTest(guide=fields):
                self.config = {**self.config, "channels": [channel(7, "Raccoons at Cats", "p1/1", guide=fields)]}
                self.assertEqual(self.programs("c:7"), expected)

    def test_event_coming_back_from_dvr_never_shows_without_an_events_entry(self):
        self.catalog("p1", stream("1", "Raccoons at Cats"))
        self.config["channels"] = [channel(7, "Raccoons at Cats", "p1/1")]
        self.dvr({MAIN + "/coax-7": dvr("1", "Raccoons at Cats")}, [MAIN + "/coax-7"])
        with self.subTest("missing"):
            self.assertEqual(self.programs("c:7"), ("", "", ""))
        self.index("events", ["p1/2"])
        with self.subTest("without the stream"):
            self.assertEqual(self.programs("c:7"), ("", "", ""))
        self.damage("events")
        with self.subTest("damaged"), self.assertLogs("coax.guide.index", "WARNING"):
            self.assertEqual(self.programs("c:7"), ("", "", ""))

    def test_undated_name_that_gracenote_placed_shows_the_dvr_copy(self):
        """"1pm Ravens at Bills" has no day: the lineup XMLTV sends the game only when Gracenote places it, and the
        DVR copy has it. Only while its one program is still that game at that time of day."""
        self.catalog("p1", stream("1", "NFL | 02 - 1pm Ravens at Bills"))
        self.config["channels"] = [channel(7, "NFL 02", "p1/1", guide={"mode": "gracenote", "station_id": ""})]
        self.config["lineups"][0]["channels"] = [7]
        key, game = MAIN + "/coax-7", (NOW + HOUR, NOW + 4 * HOUR, "NFL Football", "Baltimore Ravens at Buffalo Bills")
        for expected, programs in (
                (("dvr", key, "own"), [game]),
                (("dvr", key, "own"), [(NOW - 3 * HOUR, NOW - HOUR, "NFL Football", "Eagles at Cowboys"), game]),
                (("", "", ""), [(NOW + HOUR, NOW + 4 * HOUR, "NFL Football", "Eagles at Cowboys")]),
                (("", "", ""), [(NOW + 5 * HOUR, NOW + 8 * HOUR, "NFL Football", "Ravens at Bills")]),
                (("", "", ""), [game, (NOW + 5 * HOUR, NOW + 8 * HOUR, "NFL Football", "Eagles at Cowboys")])):
            with self.subTest(programs=programs):
                self.write("dvr", {key: programs}, {key: dvr("802", "NFL 02")})
                self.assertEqual(self.programs("c:7"), expected)
        self.write("dvr", {key: [(NOW-60, NOW+HOUR, "Earlier")]}, {key: dvr("802", "NFL 02")}, origin=dvrguide._origin(self.config))
        self.write("dvr", {key: [game]}, {key: dvr("802", "NFL 02")}, origin=dvrguide._origin(self.config))
        with index.Reader("dvr") as reader:
            self.assertEqual(len(reader.programs([key], NOW, NOW+5*HOUR)[key]), 2)
        self.assertEqual(self.programs("c:7"), ("dvr", key, "own"))
        self.assertEqual(self.browser.airings(Filters(), "ravens", 0, 50)["total"], 1)
        self.catalog("p1", stream("1", "NFL | 02 - 1pm Eagles at Cowboys"))
        self.assertEqual(self.programs("c:7"), ("", "", ""))

    def test_dvr_copy_that_cannot_be_an_event_entry_is_used(self):
        """Whatever the events index has: a lineup that sends no XMLTV, or a station set in Channels DVR."""
        self.catalog("p1", stream("1", "Raccoons at Cats"))
        self.config["channels"] = [channel(7, "Raccoons at Cats", "p1/1")]
        for lineup_guide, station in (("gracenote", ""), ("gracenote", "111"), ("per-channel", "111")):
            self.config = {**self.config, "lineups": [{"id": "main", "guide": lineup_guide, "channels": [7]}]}
            self.dvr({MAIN + "/coax-7": dvr("1", "Raccoons at Cats", station)}, [MAIN + "/coax-7"])
            for in_events in ("p1/1", "p1/2"):
                with self.subTest(lineup=lineup_guide, station=station, events=in_events):
                    self.index("events", [in_events])
                    self.assertEqual(self.programs("c:7"), ("dvr", MAIN + "/coax-7", "own"))

    def test_xmltv_channel_without_a_usable_provider_index_keeps_its_dvr_programs(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", guide={"mode": "xmltv", "xmltv_id": "rn"})]
        self.dvr({MAIN + "/coax-7": dvr("1", "Raccoon News")}, [MAIN + "/coax-7"])
        own = ("dvr", MAIN + "/coax-7", "own")
        with self.subTest("missing"):
            self.assertEqual(self.programs("c:7"), own)
        self.damage("xmltv-p1")
        with self.subTest("damaged"), self.assertLogs("coax.guide.index", "WARNING"):
            self.assertEqual(self.programs("c:7"), own)
        self.index("xmltv-p1", ["other"])
        with self.subTest("good, without the id"):      # so coax wrote what Channels DVR has
            self.assertEqual(self.programs("c:7"), ("", "", ""))

    def test_provider_index_whose_programs_have_ended_is_known(self):
        """It says the channel has none, so what Channels DVR still has can be coax's own event entry."""
        self.catalog("p1", stream("1", "Raccoon News"))
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", guide={"mode": "xmltv", "xmltv_id": "rn"})]
        self.dvr({MAIN + "/coax-7": dvr("1", "Raccoon News")}, [MAIN + "/coax-7"])
        own = ("dvr", MAIN + "/coax-7", "own")
        self.write("xmltv-p1", {"rn": [(NOW - HOUR, NOW + 600, "Raccoon Hour")]})
        self.assertEqual(self.programs("c:7"), own)
        self.clock += 1200
        self.assertEqual(self.programs("c:7"), ("", "", ""))
        db = sqlite3.connect(index.path("xmltv-p1"))        # opens fine, and fails when it is read
        db.execute("DROP TABLE ends")
        db.commit()
        db.close()
        with self.assertLogs("coax.guide.index", "WARNING"):
            self.assertEqual(self.programs("c:7"), own)

    def test_own_guide_before_a_matched_station(self):
        """Channels DVR lists the channel without programs: the guide the user set comes before a match by name."""
        self.catalog("p1", stream("1", "Comedy Central"), stream("2", "Comedy Central"))
        self.index("xmltv-p1", ["cc"])
        self.index("events", ["p1/2"])
        self.dvr({"A/1": dvr("1", "Comedy Central", "111"), "A/2": dvr("2", "Raccoon News", "222"),
                  MAIN + "/coax-7": dvr("3", "Comedy Central")}, ["A/1", "A/2"])
        xmltv, by_name = ("xmltv-p1", "cc", "own"), ("dvr", "A/1", "name")
        # (stream, channel guide) and the programs when Channels DVR has the channel, and when it has not
        for ref, fields, listed, not_listed in (
                ("p1/1", {"mode": "gracenote", "station_id": "222"}, *[("dvr", "A/2", "id")] * 2),
                ("p1/1", {"mode": "xmltv", "xmltv_id": "cc"}, xmltv, xmltv),
                ("p1/2", {"mode": "xmltv", "xmltv_id": "not covered"}, *[("events", "p1/2", "own")] * 2),
                ("p1/1", {"mode": "none"}, by_name, ("", "", ""))):
            with self.subTest(ref=ref, guide=fields):
                self.config = {**self.config,
                               "channels": [channel(i, "Comedy Central", ref, guide=fields) for i in (7, 8)]}
                self.assertEqual((self.programs("c:7"), self.programs("c:8")), (listed, not_listed))

    def test_covered_xmltv_hint_is_the_channels_guide(self):
        """A stream added without a station keeps its tvg-id as a hint for Auto-match, and the programs it had."""
        self.catalog("p1", stream("1", "Comedy Central", tvg_id="cc"))
        self.index("xmltv-p1", ["cc"])
        own = ("xmltv-p1", "cc", "own")
        self.assertEqual(self.programs("s:p1/1"), own)
        self.config = {**self.config, "channels": [channel(7, "Comedy Central", "p1/1", guide={
            "mode": "gracenote", "station_id": "", "xmltv_id": "cc", "xmltv_provider": "p1"})]}
        with self.subTest("not in Channels DVR"):
            self.assertEqual(self.programs("c:7"), own)
        self.dvr({"A/1": dvr("1", "Comedy Central", "111"), MAIN + "/coax-7": dvr("2", "Comedy Central")}, ["A/1"])
        with self.subTest("in Channels DVR without programs"):
            self.assertEqual(self.programs("c:7"), own)

    def test_event_copy_never_used_beside_one_with_a_guide(self):
        self.catalog("p1", stream("1", "Raccoons at Cats"))
        self.index("events", ["p1/1"])
        self.config["lineups"][1]["guide"] = "xmltv"      # sends no station: its copy has coax's event entry
        self.config["channels"] = [channel(7, "Raccoons at Cats", "p1/1",
                                           guide={"mode": "gracenote", "station_id": "111"})]
        copies = {MAIN + "/coax-7": dvr("1", "Raccoons at Cats", "111"),
                  OTHER + "/coax-7": dvr("2", "Raccoons at Cats")}
        self.dvr(copies, [OTHER + "/coax-7"])
        self.assertEqual(self.programs("c:7"), ("events", "p1/1", "own"))
        self.dvr(copies, [OTHER + "/coax-7", MAIN + "/coax-7"])
        self.assertEqual(self.programs("c:7"), ("dvr", MAIN + "/coax-7", "own"))

    def test_matched_station_only_without_own_programs(self):
        self.catalog("p1", stream("1", "US| Comedy Central HD", tvg_id="cc"), stream("2", "US| Comedy Central FHD"),
                     stream("3", "Other name", station_id="111"), stream("4", "UK| Comedy Central"))
        self.index("xmltv-p1", ["cc"])
        self.dvr({"A/1": dvr("1", "Comedy Central", "111")}, ["A/1"])
        self.assertEqual(self.programs("s:p1/1"), ("xmltv-p1", "cc", "own"))
        self.assertEqual(self.programs("s:p1/2"), ("dvr", "A/1", "name"))
        self.assertEqual(self.programs("s:p1/3"), ("dvr", "A/1", "id"))
        self.assertEqual(self.programs("s:p1/4"), ("", "", ""))
        self.assertEqual([self.row("s:p1/%d" % i).station for i in (1, 2, 3, 4)], ["111", "111", "111", ""])
        self.assertEqual(self.row("s:p1/1").channel_key, self.row("d:A/1").channel_key)
        self.assertIsNotNone(self.row("d:A/1").channel_key)
        self.assertIsNone(self.row("s:p1/4").channel_key)

    def test_hidden_channel_supplies_no_station(self):
        self.catalog("p1", stream("1", "Comedy Central"))
        self.dvr({"A/1": dvr("1", "Comedy Central", "111", enabled=False)}, ["A/1"])
        row = self.row("s:p1/1")
        self.assertEqual((row.station, row.how), ("", ""))

    def test_coax_channel_of_a_foreign_stream_matches_nothing_by_name(self):
        """coax takes the prefix off a channel's name: its main stream still has it."""
        self.dvr({"A/1": dvr("1", "Comedy Central", "111"), MAIN + "/coax-7": dvr("2", "Comedy Central"),
                  MAIN + "/coax-8": dvr("3", "Comedy Central")}, ["A/1"])
        self.config["channels"] = [channel(7, "Comedy Central", "p1/1"), channel(8, "Comedy Central", "p1/1", guide={
            "mode": "gracenote", "station_id": "111", "call_sign": "COMEDY"})]
        self.catalog("p1", stream("1", "US| Comedy Central"))
        self.assertEqual(self.programs("c:7"), ("dvr", "A/1", "name"))
        names = ("UK| Comedy Central", "TATA| Comedy Central", "XYZ| Comedy Central", "GO: Comedy Central",
                 "US| UK| Comedy Central")
        for i, (name, group) in enumerate([(n, "News") for n in names] + [("Comedy Central", "UK News")]):
            with self.subTest(name=name, group=group):
                self.catalog("p1", stream("1", name, group))
                os.utime(os.path.join(self.cache, "catalog-p1.json"), (i, i))
                row = self.row("c:7")
                self.assertEqual((row.how, row.station, row.channel_key), ("", "", None))
                self.assertEqual(self.programs("c:8"), ("dvr", "A/1", "id"))

    def test_station_set_on_a_channel_is_kept(self):
        """Channels DVR does not have it: programs may come from a station matched by name, labeled as a guess."""
        self.config["channels"] = [channel(i, "Comedy Central", guide={"mode": "gracenote", "station_id": "999"})
                                   for i in (7, 8)] + [channel(9, "Comedy Central")]
        self.dvr({"A/1": dvr("1", "Comedy Central", "111"), MAIN + "/coax-7": dvr("2", "Comedy Central")}, ["A/1"])
        self.assertEqual(self.programs("c:7"), ("dvr", "A/1", "name"))
        self.assertEqual([self.row("c:%d" % i).station for i in (7, 8, 9)], ["999", "999", "111"])

    def test_station_of_a_stream_is_kept(self):
        """The same for a stream whose provider gives its station."""
        self.catalog("p1", stream("1", "Comedy Central", station_id="999"), stream("2", "Comedy Central"))
        self.dvr({"A/1": dvr("1", "Comedy Central", "111")}, ["A/1"])
        for sid, station in (("1", "999"), ("2", "111")):
            self.assertEqual(self.programs("s:p1/" + sid), ("dvr", "A/1", "name"))
            self.assertEqual(self.row("s:p1/" + sid).station, station)

    def fastchannels(self, *streams, covered=("fubo.3",)):
        """A FastChannels provider "fc" with `streams`, and FastChannels' programs for the XMLTV ids in `covered`."""
        self.config["providers"].append({"id": "fc", "name": "FastChannels", "type": "fastchannels",
                                         "groups": ["Fubo"], "event_groups": {},
                                         "lines": [{"username": "", "password": ""}]})
        self.catalog("fc", *streams)
        self.index("xmltv-fc", covered)

    def test_station_channels_dvr_has_no_programs_for_takes_fastchannels(self):
        """FastChannels' native guide has programs for its channels with a Gracenote station; a channel or stream with
        that station takes them when Channels DVR has none, ahead of a station matched by name."""
        self.config["channels"] = [channel(7, "Comedy Central", guide={"mode": "gracenote", "station_id": "999"}),
                                   channel(8, "Comedy Central", guide={"mode": "gracenote", "station_id": "888"})]
        self.catalog("p1", stream("1", "Comedy Central", station_id="999"))
        self.fastchannels(stream("3", "Comedy Central", "Fubo", tvg_id="fubo.3", station_id="999"),
                          stream("4", "Cat Court", "Fubo", tvg_id="fubo.4", station_id="888"))
        self.dvr({"A/1": dvr("1", "Comedy Central", "111"), MAIN + "/coax-7": dvr("2", "Comedy Central")}, ["A/1"])
        for key in ("c:7", "s:p1/1", "s:fc/3"):
            self.assertEqual(self.programs(key), ("xmltv-fc", "fubo.3", "fastchannels" if key != "s:fc/3" else "own"))
        self.assertEqual(self.row("c:7").station, "999")
        # FastChannels has no programs for 888, and a channel not in Channels DVR gets no guess by name.
        self.assertEqual(self.programs("c:8"), ("", "", ""))

    def test_station_takes_a_fastchannels_stream_it_does_not_flag_first(self):
        """Two FastChannels streams with programs share a station: the one FastChannels does not flag wins, as in the
        lineup XMLTV (xmltv.fastchannels_stations is shared)."""
        self.config["channels"] = [channel(7, "Comedy Central", guide={"mode": "gracenote", "station_id": "999"})]
        self.fastchannels(stream("2", "Comedy Central DRM", "Fubo", tvg_id="fubo.2", station_id="999",
                                 fc_state="DRM, no bridge"),
                          stream("3", "Comedy Central", "Fubo", tvg_id="fubo.3", station_id="999"),
                          covered=("fubo.2", "fubo.3"))
        self.dvr({"A/1": dvr("1", "Antenna")})
        self.assertEqual(self.programs("c:7"), ("xmltv-fc", "fubo.3", "fastchannels"))

    def test_station_channels_dvr_has_programs_for_keeps_them(self):
        self.config["channels"] = [channel(7, "Comedy Central", guide={"mode": "gracenote", "station_id": "999"})]
        self.fastchannels(stream("3", "Comedy Central", "Fubo", tvg_id="fubo.3", station_id="999"))
        self.dvr({"A/1": dvr("1", "Comedy Central", "999"), MAIN + "/coax-7": dvr("2", "Comedy Central")}, ["A/1"])
        self.assertEqual(self.programs("c:7"), ("dvr", "A/1", "id"))

    def test_no_guide_row_stays(self):
        self.catalog("p1", stream("1", "Raccoon News", tvg_id="rn"))
        self.config["channels"] = [channel(7, "Cat Court")]
        self.dvr({"A/1": dvr("1", "Dog Den")})
        self.assertEqual(self.keys(), ["d:A/1", "c:7", "s:p1/1"])
        self.assertEqual({r.how for r in self.rows()}, {""})

    # Filters and order

    def test_collection_and_favorites_keep_dvr_rows_only(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.config["channels"] = [channel(7, "In it"), channel(8, "Not in it")]
        self.dvr({"A/1": dvr("1", "Both", favorite=True, collections=["Pets"]), "A/2": dvr("2", "Neither"),
                  "A/3": dvr("3", "Favorite", favorite=True),
                  MAIN + "/coax-7": dvr("4", "In it", collections=["Pets"])})
        self.assertEqual(self.keys(collection="Pets"), ["d:A/1", "c:7"])
        self.assertEqual(self.keys(favorites=True), ["d:A/1", "d:A/3"])
        self.assertEqual(self.keys(collection="Pets", favorites=True), ["d:A/1"])
        self.assertEqual(self.keys(collection="None such"), [])

    def groups_setup(self):
        self.config["providers"][0]["groups"] = ["Sports", "News"]
        self.catalog("p1", stream("1", "Ball", "Sports"), stream("2", "Talk", "News"), stream("3", "Toons", "Kids"))
        self.config["channels"] = [channel(7, "Cat Court", group="Sports")]
        self.dvr({"A/1": dvr("1", "Antenna")})

    def test_groups_filter_keeps_only_ticked_groups(self):
        self.groups_setup()
        self.assertEqual(self.keys(groups=frozenset({"p:p1:Sports"})), ["s:p1/1"])
        self.assertEqual(self.keys(groups=frozenset({"c:Sports"})), ["c:7"])
        self.assertEqual(self.keys(groups=frozenset({"c:Sports", "p:p1:Sports"})), ["c:7", "s:p1/1"])

    def test_groups_filter_by_whole_place(self):
        self.groups_setup()
        self.config["channels"].append(channel(8, "No group"))
        self.assertEqual(self.keys(groups=frozenset({"p:p1"})), ["s:p1/2", "s:p1/1"])
        self.assertEqual(self.keys(groups=frozenset({"c"})), ["c:7"])
        self.assertEqual(self.keys(groups=frozenset({"p:p1"}), all_groups=True), ["s:p1/3", "s:p1/2", "s:p1/1"])

    def test_groups_filter_with_unknown_key_keeps_nothing(self):
        self.groups_setup()
        self.assertEqual(self.keys(groups=frozenset({"p:p9:Nope"})), [])

    def test_group_names_with_colons_commas_and_emoji(self):
        self.config["providers"][0]["groups"] = ["PPV: 1, 2", "Sports ⚽"]
        self.catalog("p1", stream("1", "Fight", "PPV: 1, 2"), stream("2", "Ball", "Sports ⚽"))
        self.assertEqual(self.keys(groups=frozenset({"p:p1:PPV: 1, 2"})), ["s:p1/1"])
        self.assertEqual(self.keys(groups=frozenset({"p:p1:Sports ⚽"})), ["s:p1/2"])

    def test_info_lists_groups(self):
        self.groups_setup()
        self.assertEqual(self.browser.info()["groups"], [
            {"key": "c:Sports", "name": "Sports", "provider": "", "picked": True},
            {"key": "p:p1:Kids", "name": "Kids", "provider": "p1", "picked": False},
            {"key": "p:p1:News", "name": "News", "provider": "p1", "picked": True},
            {"key": "p:p1:Sports", "name": "Sports", "provider": "p1", "picked": True}])

    def test_quality(self):
        self.catalog("p1", stream("1", "A FHD"), stream("2", "B HD"), stream("3", "C 4K"), stream("4", "D"),
                     stream("5", "E SD"))
        self.config["channels"] = [channel(7, "By name HD"), channel(8, "By flag")]
        self.dvr({"A/1": dvr("1", "Flag", hd=True), "A/2": dvr("2", "Flag says no HD", hd=False),
                  "A/3": dvr("3", "No flag HD"), "A/4": dvr("4", "No flag"), MAIN + "/coax-8": dvr("5", "x", hd=True)})
        self.assertEqual(self.keys(quality="hd"), ["d:A/1", "d:A/3", "c:8", "c:7", "s:p1/1", "s:p1/2", "s:p1/3"])
        self.assertEqual(self.keys(quality="4k"), ["s:p1/3"])
        self.assertEqual(self.keys(quality="fhd"), ["s:p1/1", "s:p1/3"])
        self.assertEqual(self.keys(quality="sd"), ["d:A/2", "s:p1/5"])
        self.assertEqual(self.browser.info()["has"]["qualities"], ["4k", "fhd", "hd", "sd"])

    def test_order(self):
        self.config["providers"] = [{"id": "p2", "groups": ["B"]},
                                    {"id": "p1", "groups": ["B", "a", "PPV 10", "PPV 2"]}]
        self.catalog("p1", stream("1", "Zebra", "a"), stream("2", "Ape", "B"), stream("3", "Cam 10", "a"),
                     stream("4", "cam 2", "a"), stream("5", "X", "PPV 10"), stream("6", "X", "PPV 2"))
        self.catalog("p2", stream("1", "Last name", "B"))
        self.config["channels"] = [channel(7, "Ten", number="10"), channel(8, "b none"), channel(9, "A none"),
                                   channel(10, "Nine", number="9")]
        self.dvr({"A/1": dvr("9.5", "Between"), "A/2": dvr("9", "Aardvark")})
        self.assertEqual(self.keys(), ["d:A/2", "c:10", "d:A/1", "c:7", "c:9", "c:8", "s:p2/1",
                                       "s:p1/4", "s:p1/3", "s:p1/1", "s:p1/2", "s:p1/6", "s:p1/5"])

    # Keeping and rebuilding

    def test_rebuilt_when_an_index_changes(self):
        self.catalog("p1", stream("1", "Raccoon News", tvg_id="rn"))
        first = self.row("s:p1/1")
        self.assertEqual(first.how, "")
        self.assertIs(self.row("s:p1/1"), first)
        self.index("xmltv-p1", ["rn"])
        self.assertEqual(self.row("s:p1/1").how, "own")
        self.assertEqual(first.how, "")

    def test_rebuilt_when_the_config_or_a_catalog_changes(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.assertEqual(self.keys(), ["s:p1/1"])
        self.config = {**self.config, "channels": [channel(7, "Raccoon News", "p1/1")]}
        self.assertEqual(self.keys(), ["c:7"])
        self.catalog("p1", stream("1", "Raccoon News"), stream("2", "Cat Court"))
        os.utime(os.path.join(self.cache, "catalog-p1.json"), (1, 1))
        self.assertEqual(self.keys(), ["c:7", "s:p1/2"])

    def test_ended_programs_noticed_within_a_minute(self):
        self.catalog("p1", stream("1", "Raccoon News", tvg_id="rn"))
        self.index("xmltv-p1", ["rn"], stop=NOW + 90)
        first = self.row("s:p1/1")
        self.assertEqual(first.how, "own")
        self.clock = NOW + 59
        self.assertIs(self.row("s:p1/1"), first)
        self.clock = NOW + 89
        self.assertIs(self.row("s:p1/1"), first)         # read again, nothing ended: not built again
        self.clock = NOW + 91
        self.assertIs(self.row("s:p1/1"), first)
        self.clock = NOW + 150
        self.assertEqual(self.row("s:p1/1").how, "")

    def test_each_call_gives_its_own_list(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.rows(all_groups=True).clear()
        self.assertEqual(self.keys(all_groups=True), ["s:p1/1"])

    def test_one_build_for_many_requests(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        builds, started, go, real = [], threading.Event(), threading.Event(), browse._build

        def slow(*args):
            builds.append(1)
            started.set()
            go.wait(10)
            return real(*args)

        got = []
        with mock.patch.object(browse, "_build", slow):
            threads = [threading.Thread(target=lambda: got.append(self.keys())) for _ in range(5)]
            for t in threads:
                t.start()
            started.wait(10)
            go.set()
            for t in threads:
                t.join(10)
        self.assertEqual(got, [["s:p1/1"]] * 5)
        self.assertEqual(len(builds), 1)

    def builds(self):
        """Count the builds from now on: a list that gets one item for each."""
        done, real = [], browse._build
        patch = mock.patch.object(browse, "_build", lambda *args: done.append(1) or real(*args))
        patch.start()
        self.addCleanup(patch.stop)
        return done

    def test_prepare_builds_once_for_a_new_index(self):
        self.catalog("p1", stream("1", "Raccoon News", tvg_id="rn"))
        self.keys()
        builds = self.builds()
        for source in ("events", "dvr", "xmltv-p1"):
            builds.clear()
            self.index(source, ["rn"])
            for minute in range(3):         # as the timer calls it
                self.browser.prepare()
                self.clock += 60
            self.assertEqual(len(builds), 1, source)
            self.clock -= 59
            self.assertEqual(self.programs("s:p1/1")[2], "own" if source == "xmltv-p1" else "")
            self.assertEqual(len(builds), 1, source)        # the request found them ready

    def test_prepare_waits_for_the_first_request(self):
        """Nobody has opened the page: no memory and no work for it."""
        self.catalog("p1", stream("1", "Raccoon News"))
        builds = self.builds()
        with mock.patch.object(self.browser._catalogs, "get", side_effect=AssertionError("read")):
            for source in ("events", "dvr"):
                self.index(source)
                self.browser.prepare()
        self.assertEqual(builds, [])
        self.assertEqual(self.keys(), ["s:p1/1"])
        self.browser.prepare()
        self.assertEqual(len(builds), 1)                # the request's
        self.index("events", ["p1/1"])
        self.browser.prepare()
        self.browser.prepare()
        self.assertEqual(len(builds), 2)

    def test_prepare_leaves_the_rest_to_requests(self):
        self.catalog("p1", stream("1", "Raccoon News", tvg_id="rn"))
        self.index("xmltv-p1", ["rn"], stop=NOW + 90)
        self.assertEqual(self.keys(), ["s:p1/1"])
        builds = self.builds()
        self.config = {**self.config, "channels": [channel(7, "Raccoon News", "p1/1")]}
        self.browser.prepare()
        self.clock = NOW + 3600                         # a program ended
        self.browser.prepare()
        self.assertEqual(builds, [])
        self.assertEqual(self.keys(), ["c:7"])

    def test_prepare_waits_for_the_index_of_a_new_source(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.keys()
        builds = self.builds()
        self.config = {**self.config, "providers": self.config["providers"] + [{"id": "p2", "groups": []}],
                       "xmltv_sources": [{"id": "x1"}]}
        self.browser.prepare()
        self.assertEqual(builds, [])
        self.index("xmltv-x1")
        self.browser.prepare()
        self.browser.prepare()
        self.assertEqual(len(builds), 1)
        os.unlink(index.path("xmltv-x1"))       # an index that is gone counts
        self.browser.prepare()
        self.assertEqual(len(builds), 2)

    def test_prepare_retries_a_failed_build_on_the_next_tick(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.keys()
        self.index("events")
        with mock.patch.object(browse, "_build", side_effect=RuntimeError("no")) as build:
            with self.assertRaises(RuntimeError):
                self.browser.prepare()
            # Stamps are only marked once a build lands, so the next tick retries it
            # (a request would rebuild anyway; prepare must not skip the warm-up forever).
            with self.assertRaises(RuntimeError):
                self.browser.prepare()
        self.assertEqual(build.call_count, 2)
        self.assertEqual(self.keys(), ["s:p1/1"])

    def test_prepare_is_quiet_with_nothing_to_show(self):
        self.config = {}
        self.assertEqual(self.keys(), [])
        self.index("events")
        with self.assertNoLogs("coax", "INFO"):
            self.browser.prepare()
            self.config = {"providers": [{"id": "p9", "groups": []}, {"id": "a/b"}]}        # no catalog, no guide
            self.browser.prepare()
        self.assertEqual(self.keys(), [])

    def test_request_during_prepare_waits_for_its_rows(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.keys()
        self.index("events")
        builds, started, go, real, got = [], threading.Event(), threading.Event(), browse._build, []

        def slow(*args):
            builds.append(1)
            started.set()
            go.wait(10)
            return real(*args)
        with mock.patch.object(browse, "_build", slow):
            timer = threading.Thread(target=self.browser.prepare)
            request = threading.Thread(target=lambda: got.append(self.keys()))
            timer.start()
            started.wait(10)
            request.start()
            go.set()
            for t in (timer, request):
                t.join(10)
        self.assertEqual((got, len(builds)), ([["s:p1/1"]], 1))

    def test_works_without_dvr_index(self):
        self.catalog("p1", stream("1", "Raccoon News", tvg_id="rn"), stream("2", "Cat Court"))
        self.index("xmltv-p1", ["rn"])
        self.config["channels"] = [channel(7, "Cat Court", "p1/2", number="3")]
        self.assertEqual(self.keys(), ["c:7", "s:p1/1"])
        self.assertEqual(self.programs("s:p1/1"), ("xmltv-p1", "rn", "own"))
        self.assertEqual(self.row("c:7").number, "3")

    def test_damaged_index_leaves_the_rest(self):
        self.config["providers"].append({"id": "p2", "groups": ["News"]})
        self.catalog("p1", stream("1", "Raccoon News", tvg_id="rn"))
        self.catalog("p2", stream("1", "Raccoon News", tvg_id="rn"))
        self.index("xmltv-p2", ["rn"])
        for source in ("dvr", "events", "xmltv-p1"):
            self.damage(source)
        with self.assertLogs("coax.guide.index", "WARNING"):
            self.assertEqual([(r.key, r.how) for r in self.rows()], [("s:p1/1", ""), ("s:p2/1", "own")])

    def test_broken_catalog_or_id_leaves_the_rest(self):
        self.config["providers"] += [{"id": "p2", "groups": ["News"]}, {"id": "a/b", "groups": ["News"]}]
        self.catalog("p1", stream("1", "Raccoon News"))
        with open(os.path.join(self.cache, "catalog-p2.json"), "w", encoding="utf-8") as f:
            json.dump({"streams": ["not a stream"]}, f)
        with self.assertLogs("coax.guide.browse", "WARNING"):
            self.assertEqual(self.keys(), ["s:p1/1"])

    def test_rows_hold_no_url_or_login(self):
        self.catalog("p1", stream("1", "Raccoon News"), stream("2", "Cat Court"))
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1")]
        text = repr(self.rows() + self.rows(source="provider:p1"))
        self.assertIn("Cat Court", text)
        for secret in ("someuser", "somepass", "host.example"):
            self.assertNotIn(secret, text)


class OwnProgramsTest(GuideCase):
    """What the Plex matching job compares a channel by: the programs of its own guide."""

    def test_each_channel_with_a_guide_of_its_own_has_its_programs_in_the_window(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"), stream("2", "Dog Den"))
        self.config["channels"] = [
            channel(7, "Cat Court", "p1/1", guide={"mode": "xmltv", "xmltv_id": "cc", "xmltv_provider": "p1"}),
            channel(8, "Dog Den", "p1/2")]
        self.write("xmltv-p1", {"cc": [(NOW - 2 * HOUR, NOW - HOUR, "Over"), (NOW - 600, NOW + 600, "On now"),
                                       (NOW + 600, NOW + HOUR, "Next"), (NOW + 9 * HOUR, NOW + 10 * HOUR, "Late")]})
        self.assertEqual(self.browser.own_programs(NOW, NOW + 3 * HOUR), {7: [
            {"start": NOW - 600, "stop": NOW + 600, "title": "On now"},
            {"start": NOW + 600, "stop": NOW + HOUR, "title": "Next"}]})


class GridTest(GuideCase):
    def grid(self, text="", start=NOW, hours=3, offset=0, limit=50, **filters):
        return self.browser.grid(Filters(**filters), text, start, hours, offset, limit)

    def found(self, text, **more):
        return [r["key"] for r in self.grid(text, **more)["rows"]]

    def test_grid_page_and_programs(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"), stream("2", "Dog Den", tvg_id="dd"),
                     stream("3", "Raccoon News", logo="http://img.example/rn.png"))
        self.write("xmltv-p1", {
            "cc": [(NOW - HOUR, NOW, "Over"), (NOW - 600, NOW + 600, "On now", "Part 1", "Text"),
                   (NOW + 600, NOW + 4 * HOUR, "Next"), (NOW + 3 * HOUR, NOW + 5 * HOUR, "After the window")],
            "dd": [(NOW, NOW + HOUR, "Dogs")]})
        got = self.grid(limit=2)
        self.assertEqual({k: got[k] for k in ("total", "offset", "limit", "start", "stop")},
                         {"total": 3, "offset": 0, "limit": 2, "start": NOW, "stop": NOW + 3 * HOUR})
        self.assertEqual([r["key"] for r in got["rows"]], ["s:p1/1", "s:p1/2"])
        self.assertEqual(got["rows"][0]["programs"], [
            {"start": NOW - 600, "stop": NOW + 600, "title": "On now", "subtitle": "Part 1"},
            {"start": NOW + 600, "stop": NOW + 4 * HOUR, "title": "Next", "subtitle": ""}])
        rest = self.grid(offset=2, limit=2)
        self.assertEqual((rest["total"], rest["offset"]), (3, 2))
        self.assertEqual(rest["rows"], [{
            "key": "s:p1/3", "kind": "stream", "name": "Raccoon News", "number": "",
            "logo": "http://img.example/rn.png", "group": "News", "source_name": "One", "feed": "", "provider": "p1",
            "stream_id": "3", "channel_id": None, "fc": False, "channel_name": "", "state": "",
            "how": "", "plays": True, "programs": []}])
        self.assertEqual(self.grid(offset=9)["rows"], [])

    def test_a_stream_names_the_channel_it_is_on(self):
        self.catalog("p1", *[stream(str(i), "Cam %d" % i) for i in range(1, 5)])
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1"), channel(8, "Owl TV", "p1/2", enabled=False),
                                   channel(9, "http://host.example/live/someuser/somepass/3.ts", "p1/3")]
        rows = self.grid(source="provider:p1")["rows"]
        self.assertEqual([(r["state"], r["channel_name"]) for r in rows],
                         [("added", "Raccoon News"), ("off", "Owl TV"), ("added", "Channel 9"), ("", "")])

    def test_source_names_and_how(self):
        self.catalog("p1", stream("1", "Comedy Central"))
        self.config["channels"] = [channel(7, "Raccoon News")]
        self.dvr({"HDHR/1": dvr("1", "Comedy Central", "111")}, ["HDHR/1"])
        self.assertEqual([(r["source_name"], r["how"]) for r in self.grid()["rows"]],
                         [("Tuner", "own"), ("coax", ""), ("One", "name")])

    def test_a_fastchannels_stream_row_is_flagged(self):
        self.catalog("p1", stream("1", "Comedy Central"))
        self.config["channels"] = [channel(7, "Raccoon News")]
        self.assertEqual([r["fc"] for r in self.grid()["rows"] if r["kind"] == "stream"], [False])
        next(p for p in self.config["providers"] if p["id"] == "p1")["type"] = "fastchannels"
        self.assertEqual([r["fc"] for r in self.grid()["rows"] if r["kind"] == "stream"], [True])
        self.assertEqual([r["fc"] for r in self.grid()["rows"] if r["kind"] != "stream"], [False])

    def test_a_coax_channel_names_its_main_streams_provider_and_group(self):
        self.catalog("p1", stream("1", "Raccoon News"), stream("2", "Raccoon News 2", group="Backups"))
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", "p1/2"), channel(8, "No stream")]
        self.assertEqual({r["key"]: r["feed"] for r in self.grid()["rows"]}, {"c:7": "One - News", "c:8": ""})

    def test_a_coax_channel_of_a_provider_without_a_name_reads_its_id(self):
        self.catalog("p1", stream("1", "Raccoon News"))
        self.config["providers"][0]["name"] = ""
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1")]
        self.assertEqual([r["feed"] for r in self.grid()["rows"]], ["p1 - News"])

    def test_a_coax_channel_on_fastchannels_reads_fc(self):
        self.catalog("p1", stream("1", "Raccoon News", group="Fubo TV"))
        self.config["providers"][0]["type"] = "fastchannels"
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1")]
        self.assertEqual([r["feed"] for r in self.grid()["rows"]], ["FC - Fubo TV"])

    def test_grid_search_by_name_number_and_program(self):
        self.catalog("p1", stream("1", "Café Raccoon"), stream("2", "Cat Court", tvg_id="cc"),
                     stream("3", "Also Cat Court", tvg_id="cc"), stream("4", "Dog Den", tvg_id="dd"))
        self.dvr({"HDHR/5.1": dvr("5.1", "WJZ")})
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Crème de la Raccoon")], "dd": [(NOW, NOW + HOUR, "Dogs")]})
        for text, keys in (
                ("RACCOON", ["s:p1/3", "s:p1/1", "s:p1/2"]), ("cafe raccoon", ["s:p1/1"]), ("CAFÉ", ["s:p1/1"]),
                ("creme", ["s:p1/3", "s:p1/2"]), ("CRÈME raccoon", ["s:p1/3", "s:p1/2"]),
                ("5.1", ["d:HDHR/5.1"]), ("wjz 5.1", ["d:HDHR/5.1"]), ("wjz dogs", []), ("cafe dogs", [])):
            with self.subTest(text=text):
                got = self.grid(text)
                self.assertEqual([r["key"] for r in got["rows"]], keys)
                self.assertEqual(got["total"], len(keys))

    def test_grid_search_ignores_programs_outside_the_window(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"))
        self.write("xmltv-p1", {"cc": [(NOW - HOUR, NOW, "Before"), (NOW + 3 * HOUR, NOW + 4 * HOUR, "Later")]})
        self.assertEqual((self.found("before"), self.found("later")), ([], []))
        self.assertEqual(self.found("later", start=NOW + HOUR), ["s:p1/1"])

    def test_grid_search_marks_the_programs_it_found(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"), stream("2", "Raccoon TV", tvg_id="cc"),
                     stream("3", "Dog Den", tvg_id="dd"))
        self.write("xmltv-p1", {
            "cc": [(NOW, NOW + HOUR, "Cats"), (NOW + HOUR, NOW + 2 * HOUR, "Crème", "The Raccoon"),
                   (NOW + 2 * HOUR, NOW + 3 * HOUR, "Raccoons")],
            "dd": [(NOW, NOW + HOUR, "Raccoon")]})

        def hits(text):
            return {r["key"]: [p.get("hit") for p in r["programs"]] for r in self.grid(text)["rows"]}
        # Raccoon TV is there for its name, though it has the same programs.
        self.assertEqual(hits("raccoon"), {"s:p1/1": [None, True, True], "s:p1/2": [None] * 3, "s:p1/3": [True]})
        self.assertEqual(hits("creme racc"), {"s:p1/1": [None, True, None], "s:p1/2": [None, True, None]})
        self.assertEqual(hits(""), {"s:p1/1": [None] * 3, "s:p1/2": [None] * 3, "s:p1/3": [None]})

    def test_grid_search_asks_each_source_once(self):
        self.catalog("p1", *[stream(str(i), "Cam %d" % i, tvg_id="c%d" % i) for i in range(30)])
        self.write("xmltv-p1", {"c%d" % i: [(NOW, NOW + HOUR, "Cats")] for i in range(30)})
        self.assertEqual(len(self.found("cats")), 30)
        for method in ("search", "programs"):
            with mock.patch.object(index.Reader, method, autospec=True, side_effect=getattr(index.Reader, method)) as asked:
                self.found("cats")
            self.assertEqual(asked.call_count, 1, method)

    def test_search_without_a_word(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"))
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats")]})
        for text in ("", "  ", "- ?!", None):
            with self.subTest(text=text):
                self.assertEqual(self.found(text), ["s:p1/1"])
                self.assertEqual(self.browser.airings(Filters(), text, 0, 50),
                                 {"total": 0, "more": False, "now": NOW, "offset": 0, "limit": 50, "items": []})

    def test_odd_search_text_is_no_index_error(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"))
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats")]})
        for text in ('cats"', "cats\0", "cats \ud800", "cats OR (", "cats " * 1000):
            with self.subTest(text=text[:10]):
                self.found(text)
                self.browser.airings(Filters(), text, 0, 50)
        self.assertEqual(index.status()["xmltv-p1"]["error"], "")
        self.assertEqual(self.found("cats\0"), ["s:p1/1"])

    def test_bounds(self):
        self.catalog("p1", *[stream(str(i), "Cam %d" % i) for i in range(browse.MAX_LIMIT + 5)])
        for asked, given in (((99, -5, 10 ** 6), (browse.MAX_HOURS, 0, browse.MAX_LIMIT)), ((0, 3, 0), (1, 3, 1))):
            got = self.grid(hours=asked[0], offset=asked[1], limit=asked[2])
            self.assertEqual(((got["stop"] - got["start"]) // HOUR, got["offset"], got["limit"]), given)
            self.assertEqual(len(got["rows"]), given[2])
            got = self.browser.airings(Filters(), "x", asked[1], asked[2])
            self.assertEqual((got["offset"], got["limit"]), given[1:])

    def test_damaged_index_leaves_the_other_programs(self):
        self.config["providers"].append({"id": "p2", "name": "Two", "groups": ["News"]})
        for pid in ("p1", "p2"):
            self.catalog(pid, stream("1", "Cat Court", tvg_id="cc"))
            self.write("xmltv-" + pid, {"cc": [(NOW, NOW + HOUR, "Cats")]})
        self.rows()
        self.damage("xmltv-p1")
        # As when a file is replaced between building the rows and reading their programs.
        with mock.patch.object(self.browser, "_all_rows", lambda built=self.browser._built[False].rows: built), \
                self.assertLogs("coax.guide.index", "WARNING"):
            self.assertEqual([len(r["programs"]) for r in self.grid()["rows"]], [0, 1])
            self.assertEqual(self.found("cats"), ["s:p2/1"])
            got = self.browser.airings(Filters(), "cats", 0, 50)
            self.assertEqual([r["key"] for r in got["items"][0]["places"]["providers"]], ["s:p2/1"])
            self.assertIsNone(self.browser.airing(Filters(), "s:p1/1", NOW))

    # Days and times

    def test_start_of_follows_coax_zone(self):
        before = os.environ.get("TZ")

        def restore():
            os.environ.pop("TZ") if before is None else os.environ.update(TZ=before)
            time.tzset()
        self.addCleanup(restore)
        os.environ["TZ"] = "Asia/Tokyo"
        time.tzset()
        self.config["timezone"] = "America/New_York"
        at = lambda *utc: int(datetime.datetime(*utc, tzinfo=datetime.timezone.utc).timestamp())
        self.clock = at(2026, 12, 7, 2, 47) + 12.5          # 9:47 PM the day before in New York
        for day, clock, expected in (
                ("2026-12-06", "15:00", at(2026, 12, 6, 20)), ("2026-12-06", "15:29", at(2026, 12, 6, 20)),
                ("2026-12-06", "15:59", at(2026, 12, 6, 20, 30)), ("", "", at(2026, 12, 7, 2, 30)),
                ("2026-12-06", "", at(2026, 12, 7, 2, 30)), ("2026-12-08", "", at(2026, 12, 9, 2, 30)),
                ("", "00:00", at(2026, 12, 6, 5))):
            with self.subTest(day=day, clock=clock):
                self.assertEqual(self.browser.start_of(day, clock), expected)
        self.config["timezone"] = "Asia/Kathmandu"          # 5:45 ahead: half hours of the clock on the wall
        self.assertEqual(self.browser.start_of("", ""), at(2026, 12, 7, 2, 45))

    def test_clock_change_days(self):
        self.config["timezone"] = "America/New_York"
        start_of = self.browser.start_of
        for day, following, hours in (("2026-11-01", "2026-11-02", 25), ("2026-03-08", "2026-03-09", 23)):
            self.assertEqual(start_of(following, "00:00") - start_of(day, "00:00"), hours * HOUR)
        midnight = start_of("2026-03-08", "00:00")
        self.assertEqual([(start_of("2026-03-08", c) - midnight) / HOUR for c in
                          ("01:30", "02:00", "02:30", "02:59", "03:00", "03:30")], [1.5, 2, 2, 2, 2, 2.5])
        midnight = start_of("2026-11-01", "00:00")
        self.assertEqual([(start_of("2026-11-01", c) - midnight) / HOUR for c in ("01:00", "01:30", "02:00")],
                         [1, 1.5, 3])
        self.clock = midnight + 2.75 * HOUR                 # 1:45 for the second time
        self.assertEqual((start_of("", "") - midnight) / HOUR, 2.5)

    def test_invalid_day_or_clock(self):
        for day, clock in (("2026-13-40", ""), ("2026-02-29", "10:00"), ("today", ""), ("2026-12-06", "25:00"),
                           ("2026-12-06", "3 PM"), ("", "x"), ("9999-12-31", "23:30"), ("0001-01-01", "00:00")):
            with self.subTest(day=day, clock=clock), self.assertRaises(ValueError):
                self.config["timezone"] = "Asia/Tokyo" if day.startswith("0") else "America/New_York"
                self.browser.start_of(day, clock)

    # The filter bar

    def test_info_without_dvr(self):
        self.config["timezone"] = "America/New_York"
        self.config["providers"][0]["xmltv_url"] = "http://host.example/xmltv.php?username=someuser&password=somepass"
        self.config["providers"] += [{"id": "p2", "name": "No guide", "type": "m3u"},
                                     {"id": "p3", "name": "Off", "enabled": False, "xmltv_url": "http://x.example/g"},
                                     {"id": "p4", "name": "", "type": "xtream", "lines": [{"enabled": False}]}]
        self.catalog("p1", stream("1", "Cat Court"))
        self.assertEqual(self.browser.info(), {
            "zone": "America/New_York", "dvr": {"configured": False}, "dvr_sources": [],
            "providers": [{"id": "p1", "name": "One"}, {"id": "p2", "name": "No guide"}, {"id": "p4", "name": "p4"}],
            "groups": [{"key": "p:p1:News", "name": "News", "provider": "p1", "picked": True}],
            "collections": [], "has": {"favorites": False, "qualities": []},
            "ages": [{"id": "xmltv-p1", "name": "One", "read_at": None, "error": ""}]})

    def test_names_of_sources_hold_no_login(self):
        """The id stands for a name with nothing else in it. The Channels DVR copy can be from before a login was set."""
        url = "http://host.example/get.php?username=someuser&password=somepass"
        self.config.update(channels_dvr={"url": "http://dvr.example:8089"},
                           xmltv_sources=[{"id": "x1", "name": "Cat Guide " + url, "url": url}])
        self.config["providers"][0].update(name=url, xmltv_url=url)
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"))
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats")]})
        self.write("dvr", {"HDHR/1": [(NOW, NOW + HOUR, "Cats")]},
                   {"HDHR/1": dvr("1", "WJZ", source="live/someuser/somepass/1")})
        info, rows = self.browser.info(), self.grid()["rows"]
        self.assertEqual((info["providers"], info["dvr_sources"]), ([{"id": "p1", "name": "p1"}], [{"id": "HDHR", "name": "HDHR"}]))
        self.assertEqual([a["name"] for a in info["ages"]], ["Channels DVR", "p1", "Cat Guide"])
        self.assertEqual([r["source_name"] for r in rows], ["HDHR", "p1"])
        self.assertNotIn("somepass", json.dumps([info, rows, self.browser.airings(Filters(), "cats", 0, 50)]))

    def test_ages_of_standalone_xmltv_sources(self):
        self.config["xmltv_sources"] = [{"id": "x1", "name": "Cat Guide", "url": "http://x.example/g.xml"},
                                        {"id": "x2", "name": "", "url": "http://x.example/h.xml"},
                                        {"id": "x3", "name": "Off", "url": "http://x.example/i.xml", "enabled": False}]
        self.index("xmltv-x1", ["cc"])
        index.note("xmltv-x2", "connection refused")
        self.assertEqual(self.browser.info()["ages"], [
            {"id": "xmltv-x1", "name": "Cat Guide", "read_at": NOW, "error": ""},
            {"id": "xmltv-x2", "name": "x2", "read_at": None, "error": "connection refused"}])

    def test_info_with_dvr(self):
        self.config.update(channels_dvr={"url": "http://dvr.example:8089"}, channels=[channel(7, "Cat Court")])
        self.dvr({"HDHR/1": dvr("1", "WJZ", hd=True, collections=["Pets", "a list"]),
                  "B/1": dvr("2", "Dogs", source="B"),
                  "Off/1": dvr("3", "x", enabled=False, collections=["Hidden"], favorite=True, source="Off"),
                  MAIN + "/coax-7": dvr("4", "Cat Court", source="coax", collections=["Pets"])})
        index.note("dvr", "could not reach http://dvr.example/live/someuser/somepass/1.ts")
        got = self.browser.info()
        self.assertEqual(got["dvr"], {"configured": True})
        self.assertEqual(got["dvr_sources"], [{"id": "B", "name": "B"}, {"id": MAIN, "name": "coax"},
                                              {"id": "HDHR", "name": "Tuner"}])
        self.assertEqual(got["collections"], ["a list", "Pets"])
        self.assertEqual(got["has"], {"favorites": False, "qualities": ["hd"]})
        [age] = got["ages"]
        self.assertEqual((age["id"], age["name"], age["read_at"]), ("dvr", "Channels DVR", NOW))
        self.assertIn("could not reach", age["error"])
        self.assertNotIn("somepass", age["error"])
        self.dvr({"HDHR/1": dvr("1", "WJZ", favorite=False)})
        self.assertEqual(self.browser.info()["has"]["favorites"], True)

    def test_views_hold_no_url(self):
        login = "http://host.example/live/someuser/somepass/9.ts"
        self.config["timezone"] = "America/New_York"
        self.config["providers"][0].update(
            xmltv_url="http://host.example/xmltv.php?username=someuser&password=somepass",
            lines=[{"username": "someuser", "password": "somepass"}, {"username": "ab", "password": "p w/1"}])
        logos = ("http://img.example/ok.png", "http://host.example/someuser/somepass/1.png",
                 "http://img.example/x?u=%73omeuser", "http://img.example/ab/x.png", "http://img.example/cab/x.png",
                 "http://img.example/x?p=p+w%2F1", "http://me:secret@img.example/x.png",
                 "http://img.example/x?username=other&password=other")
        self.catalog("p1", *[stream(str(i), "Cat %d" % i, tvg_id="cc", logo=logo) for i, logo in enumerate(logos)],
                     stream("8", login, tvg_id="cc"), stream("9", login.replace("9.ts", "10.ts")))
        self.config["channels"] = [channel(7, login, "p1/9")]
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats", login, "More at " + login, login)],
                                "dd": [(NOW, NOW + HOUR, login)]})
        grid, airings = self.grid(), self.browser.airings(Filters(), "cats", 0, 50)
        self.assertEqual([r["logo"] for r in grid["rows"] if r["name"].startswith("Cat")],
                         [logos[0], "", "", "", logos[4], "", "", ""])
        self.assertEqual([r["name"] for r in grid["rows"] if not r["name"].startswith("Cat")],
                         ["Channel 7", "Stream 8"])
        self.assertEqual({r.channel_key for r in self.rows() if r.key in ("c:7", "s:p1/8")}, {None})
        self.assertEqual((airings["items"][0]["desc"], airings["items"][0]["image"]), ("More at", ""))

        def check(value, key=""):
            for k, v in value.items() if isinstance(value, dict) else [(key, v) for v in value]:
                if isinstance(v, (dict, list)):
                    check(v, k)
                elif isinstance(v, str) and k not in ("logo", "image"):
                    self.assertNotIn("http", v)
        for answer in (grid, airings, self.browser.airing(Filters(), "s:p1/0", NOW), self.browser.info()):
            check(answer)
            text = json.dumps(answer)
            for secret in ("someuser", "somepass", "secret", "p w/1", "host.example"):
                self.assertNotIn(secret, text)


class AiringsTest(GuideCase):
    def airings(self, text, offset=0, limit=50, **filters):
        return self.browser.airings(Filters(**filters), text, offset, limit)

    def entries(self, text, **more):
        """[(title, subtitle, start, the keys under each heading)]"""
        return [(a["title"], a["subtitle"], a["start"], *self.places(a)) for a in self.airings(text, **more)["items"]]

    def places(self, airing):
        self.assertEqual(list(airing["places"]), ["yours", "dvr", "providers"])
        return tuple([r["key"] for r in rows] for rows in airing["places"].values())

    def test_airings_next_week_found(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"))
        week = NOW + 7 * 86400
        self.write("xmltv-p1", {"cc": [(NOW - 2 * HOUR, NOW, "Cats ended"), (week, week + HOUR, "Cats later"),
                                       (NOW - HOUR, NOW + 60, "Cats now"), (NOW + HOUR, NOW + 2 * HOUR, "Dogs")]})
        self.assertEqual([(e[0], e[2]) for e in self.entries("cats")], [("Cats now", NOW - HOUR), ("Cats later", week)])
        self.assertEqual(self.airings("cats")["total"], 2)
        second = self.airings("cats", offset=1, limit=1)
        self.assertEqual((second["total"], [a["title"] for a in second["items"]]), (2, ["Cats later"]))

    def three_places(self):
        self.catalog("p1", stream("1", "US| CBS (WJZ) HD", tvg_id="cbs"), stream("2", "Added", tvg_id="cbs"),
                     stream("3", "Other group", "Elsewhere", tvg_id="cbs"))
        self.config["channels"] = [channel(7, "CBS Baltimore", "p1/2", number="206", guide={
            "mode": "gracenote", "station_id": "111"})]
        game = (NOW, NOW + 3 * HOUR, "NFL Football", "Baltimore Ravens at Buffalo Bills")
        self.write("dvr", {"HDHR/5.1": [(*game, "Gracenote text", "http://img.example/g.png")]},
                   {"HDHR/5.1": dvr("5.1", "WJZ", "111")})
        self.write("xmltv-p1", {"cbs": [(NOW + 120, NOW + 3 * HOUR, "NFL Football", "Ravens @ Bills", "Longer " * 20)]})

    def test_airings_merge_three_places(self):
        self.three_places()
        got = self.airings("football ravens")
        self.assertEqual((got["total"], got["more"]), (1, False))
        [airing] = got["items"]
        self.assertEqual({k: v for k, v in airing.items() if k not in ("places", "said")}, {
            "title": "NFL Football", "subtitle": "Baltimore Ravens at Buffalo Bills", "desc": "Gracenote text",
            "image": "http://img.example/g.png", "start": NOW, "stop": NOW + 3 * HOUR, "row": "d:HDHR/5.1",
            "counts": {"yours": 1, "dvr": 1, "providers": 1}})
        self.assertEqual(self.places(airing), (["c:7"], ["d:HDHR/5.1"], ["s:p1/1"]))
        self.assertEqual(airing["places"]["yours"][0]["how"], "id")
        self.assertNotIn("programs", airing["places"]["yours"][0])

    def test_filters_apply_to_places(self):
        self.three_places()
        self.assertEqual([e[3:] for e in self.entries("ravens", source="dvr:HDHR")], [([], ["d:HDHR/5.1"], [])])
        self.assertEqual([e[3:] for e in self.entries("ravens", source="provider:p1")],
                         [([], [], ["s:p1/2", "s:p1/1"])])
        self.assertEqual([e[3:] for e in self.entries("ravens", all_groups=True)],
                         [(["c:7"], ["d:HDHR/5.1"], ["s:p1/3", "s:p1/1"])])
        self.assertEqual(self.airings("ravens", collection="None such")["total"], 0)

    def test_airings_leave_out_what_ended_and_say_when(self):
        """An event's stream has no row with programs when it is over, so no time asked for could bring it back."""
        self.catalog("p1", *[stream(str(i), "Cats %d" % i) for i in range(3)])
        self.write("events", {"p1/%d" % i: [(NOW - HOUR, NOW + 60 + i * HOUR, "Cats", "Game %d" % i)] for i in range(3)})
        first = self.browser.airings(Filters(), "cats", 0, 2)
        self.clock += 120
        second = self.browser.airings(Filters(), "cats", 0, 50)
        self.assertEqual([(a["now"], a["total"]) for a in (first, second)], [(NOW, 3), (NOW + 120, 2)])

    def test_two_program_ids_never_one_entry(self):
        """Not even through a program without an id on the same station."""
        self.catalog("p1", stream("1", "Mystery Channel", tvg_id="mc", station_id="111"))
        for first, second, third in (("", "", ""), ("Pilot", "S05E03 Pilot (New)", "Pilot (New)")):
            with self.subTest(subtitles=(first, second, third)):
                show = (NOW, NOW + HOUR, "Evening Mystery")
                self.write("dvr", {"A/1": [(*show, first, "", "", "EP1001")], "A/2": [(*show, second, "", "", "EP1002")]},
                           {"A/1": dvr("1", "Mystery Channel", "111"), "A/2": dvr("2", "Mystery Channel 2", "111")})
                self.write("xmltv-p1", {"mc": [(*show, third)]})
                entries = [e[4] + e[5] for e in self.entries("mystery")]
                self.assertCountEqual([k for e in entries for k in e if k.startswith("d:")], ["d:A/1", "d:A/2"])
                self.assertTrue(all(len([k for k in e if k.startswith("d:")]) == 1 for e in entries), entries)

    def test_regional_games_stay_apart(self):
        self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "NFL Football", "Ravens at Bills")],
                           "A/2": [(NOW, NOW + HOUR, "NFL Football", "Jets at Patriots")],
                           "A/3": [(NOW, NOW + HOUR, "NFL Football")]},
                   {"A/1": dvr("1", "WJZ", "111"), "A/2": dvr("2", "WCBS", "222"), "A/3": dvr("3", "WXYZ", "333")})
        self.assertEqual([(e[1], e[4]) for e in self.entries("football")],
                         [("Ravens at Bills", ["d:A/1"]), ("Jets at Patriots", ["d:A/2"]), ("", ["d:A/3"])])

    def test_alternate_feed_is_no_place_of_the_main_channel(self):
        self.config["providers"][0]["groups"] = ["Sports"]
        self.catalog("p1", stream("1", "ESPN Alt HD", "Sports"), stream("2", "ESPN (ALT) 2", "Sports", "alt.us"),
                     stream("3", "US| ESPN HD", "Sports"), stream("4", "ESPN Live", "Sports", "live.us"))
        self.write("xmltv-p1", {i: [(NOW, NOW + 3 * HOUR, "College Football")] for i in ("alt.us", "live.us")})
        self.write("dvr", {"T/1": [(NOW, NOW + 3 * HOUR, "College Football", "Alabama at Auburn")]},
                   {"T/1": dvr("1", "ESPN", "200")})
        items = self.browser.airings(Filters(), "college football", 0, 10)["items"]
        places = [(a["subtitle"], [r["name"] for k in ("dvr", "providers") for r in a["places"][k]]) for a in items]
        self.assertCountEqual(places, [("Alabama at Auburn", ["ESPN", "US| ESPN HD"]), ("", ["ESPN (ALT) 2"]),
                                       ("", ["ESPN Live"])])
        self.assertEqual((self.programs("s:p1/1"), self.row("s:p1/1").quality), (("", "", ""), "hd"))

    def test_one_start_is_in_row_order(self):
        self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "Cats")], "A/2": [(NOW, NOW + HOUR, "Cats", "Pilot")]},
                   {"A/1": dvr("1", "Cat Court"), "A/2": dvr("2", "Dog Den")})
        self.assertEqual([e[4] for e in self.entries("cats")], [["d:A/1"], ["d:A/2"]])

    def test_west_feed_is_its_own_entry(self):
        show = ("Raccoon Hour", "Pilot", "", "", "EP012345670012")
        self.write("dvr", {"A/1": [(NOW, NOW + HOUR, *show)], "A/2": [(NOW + 3 * HOUR, NOW + 4 * HOUR, *show)],
                           "A/3": [(NOW + 300, NOW + HOUR, *show)], "A/4": [(NOW + 301, NOW + HOUR, *show)]},
                   {"A/1": dvr("1", "Cat East"), "A/2": dvr("2", "Cat West"), "A/3": dvr("3", "Third"),
                    "A/4": dvr("4", "Fourth")})
        # A/4 is within 5 minutes of A/3, not of the entry's first start.
        self.assertEqual([(e[2], e[4]) for e in self.entries("raccoon")],
                         [(NOW, ["d:A/1", "d:A/3"]), (NOW + 301, ["d:A/4"]), (NOW + 3 * HOUR, ["d:A/2"])])

    def test_event_merges_by_listed_start(self):
        """The "events" index has the kickoff. What coax wrote into Channels DVR starts 15 minutes earlier."""
        self.catalog("p1", stream("1", "Game 1"), stream("2", "Game 2"))
        self.config["channels"] = [channel(7, "Game 2", "p1/2")]
        game = (NOW + HOUR, NOW + 4 * HOUR, "NFL Football", "Ravens at Bills")
        self.write("events", {"p1/1": [game], "p1/2": [game]})
        self.write("dvr", {"A/1": [game], MAIN + "/coax-7": [(NOW + HOUR - 900, *game[1:])]},
                   {"A/1": dvr("1", "WJZ", "111"), MAIN + "/coax-7": dvr("2", "Game 2")})
        self.assertEqual([e[2:] for e in self.entries("ravens")], [(NOW + HOUR, ["c:7"], ["d:A/1"], ["s:p1/1"])])

    def test_best_member(self):
        def best(*members):
            """members: (station of the channel, desc, program id)"""
            self.write("dvr", {"A/%d" % i: [(NOW, NOW + HOUR, "Cats", "Pilot", desc, "", pid)]
                               for i, (_station, desc, pid) in enumerate(members)},
                       {"A/%d" % i: dvr(str(i), "Cat %d" % i, station) for i, (station, _d, _p) in enumerate(members)})
            return self.entries("cats") and self.airings("cats")["items"][0]["desc"]
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"))
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats", "Pilot", "The longest text of them all")]})
        self.assertEqual(best(("", "short", ""), ("", "a longer one", "")), "The longest text of them all")
        self.assertEqual(best(("", "a longer one", ""), ("111", "short", "")), "short")
        self.assertEqual(best(("", "a longer one", ""), ("", "short", "EP1")), "short")
        self.assertEqual(best(("111", "short", ""), ("", "longer", "EP1")), "longer")
        self.assertEqual(best(("111", "first", ""), ("222", "other", "")), "first")

    def test_rows_sharing_an_index_channel(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"), stream("2", "Cat Court HD", tvg_id="cc"),
                     stream("3", "Something else", tvg_id="cc"), stream("4", "Cat Court", tvg_id="c2"))
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats")], "c2": [(NOW + 60, NOW + HOUR, "Cats")]})
        self.assertEqual([e[5] for e in self.entries("cats")], [["s:p1/1", "s:p1/4", "s:p1/2"], ["s:p1/3"]])

    def test_cut_off_is_complete_up_to_the_cut(self):
        self.config["providers"].append({"id": "p2", "name": "Two", "groups": ["News"]})
        for pid, minutes in (("p1", (60, 120, 180, 240, 300)), ("p2", (62, 182, 242))):
            self.catalog(pid, stream("1", "Cat Court", tvg_id="cc"))
            self.write("xmltv-" + pid, {"cc": [(NOW + m * 60, NOW + m * 60 + 600, "Cats") for m in minutes]})
        both, one = ["s:p1/1", "s:p2/1"], ["s:p1/1"]
        with mock.patch.object(browse, "MAX_HITS", 3):
            got = self.airings("cats")
            self.assertEqual((got["total"], got["more"]), (3, True))
            self.assertEqual([self.places(a)[2] for a in got["items"]], [both, one, both])
        with mock.patch.object(browse, "MAX_HITS", 5):
            self.assertEqual((self.airings("cats")["total"], self.airings("cats")["more"]), (5, False))

    def test_reading_only_what_a_page_needs_changes_no_page(self):
        """Broad searches: many airings at one time, some with places in two guides that differ by minutes."""
        self.config["providers"].append({"id": "p2", "name": "Two", "groups": ["News"]})
        for seed in range(12):
            random = __import__("random").Random(seed)
            for pid in ("p1", "p2"):
                self.catalog(pid, *[stream(str(i), "Cat Channel %dx" % i, tvg_id="c%d" % i) for i in range(6)])
                self.write("xmltv-" + pid, {"c%d" % i: [
                    (NOW + slot * 600 + random.choice((0, 0, 60, 240, -240)), NOW + slot * 600 + 900, "Cats",
                     random.choice(("", "One", "Two", "Three"))) for slot in range(random.choice((3, 20)))] for i in range(6)})

            def pages(size):
                got, totals = [], []
                while not totals or len(got) < totals[-1]:
                    answer = self.airings("cats", offset=len(got), limit=size)
                    self.assertTrue(answer["items"])
                    got += answer["items"]
                    totals.append(answer["total"])
                self.assertFalse(answer["more"])
                return got, totals
            with mock.patch.object(browse, "FIRST_HITS", browse.MAX_HITS):
                whole, totals = pages(7)
            self.assertEqual(set(totals), {len(whole)})
            with mock.patch.object(browse, "FIRST_HITS", 5):
                few, totals = pages(7)
            with self.subTest(seed=seed):
                self.assertEqual(few, whole)
                self.assertEqual((totals, totals[-1]), (sorted(totals), len(whole)))
                self.assertLess(totals[0], len(whole))

    def test_reading_less_with_several_regions_changes_no_page(self):
        """"Cats" can be the UK channel, which has the title half an hour later, so it does not join the US one."""
        self.config["gracenote"] = {"regions": [{"country": "USA"}, {"country": "GBR"}]}
        self.catalog("p1", stream("1", "US| Cats", tvg_id="a"), stream("2", "Cats", tvg_id="b"),
                     stream("3", "UK| Cats", tvg_id="c"), stream("4", "Owl", tvg_id="d"))
        at = (NOW // 900 + 2) * 900
        self.write("xmltv-p1", {
            "a": [(at, at + HOUR, "Cat Court")], "b": [(at, at + HOUR, "Cat Court")], "c": [(at + 1790, at + HOUR, "Cat Court")],
            "d": [(at + s, at + s + 60, "Cat Show %d" % s) for s in (60, 120, 1300, 1400, 1500)]})
        whole = self.entries("cat")
        for first in range(1, 9):
            with self.subTest(first=first), mock.patch.object(browse, "FIRST_HITS", first):
                self.assertEqual([e for n in range(0, len(whole), 2) for e in self.entries("cat", offset=n, limit=2)], whole)

    def test_a_page_can_start_at_a_time(self):
        self.catalog("p1", *[stream(str(i), "Cat Channel %dx" % i, tvg_id="c%d" % i) for i in range(4)])
        self.write("xmltv-p1", {"c%d" % i: [(NOW + n * HOUR, NOW + n * HOUR + 60, "Cats") for n in range(10)] for i in range(4)})
        whole = self.airings("cats")["items"]
        for first in (browse.FIRST_HITS, 3):
            with mock.patch.object(browse, "FIRST_HITS", first):
                for since, at in ((0, 0), (NOW, 0), (NOW + 1, 4), (NOW + 5 * HOUR, 20), (NOW + 9 * HOUR + 1, 40)):
                    for offset in (0, 2):
                        with self.subTest(first=first, since=since, offset=offset):
                            got = self.browser.airings(Filters(), "cats", offset, 6, since)
                            self.assertEqual((got["offset"], got["items"]), (at + offset, whole[at + offset:at + offset + 6]))

    def test_entry_whose_places_may_be_cut_off_is_left_out(self):
        """p2's airing at 121 minutes starts before the cut at 123, but p1's place for it is behind the cut."""
        self.config["providers"].append({"id": "p2", "name": "Two", "groups": ["News"]})
        for pid, minutes in (("p1", (0, 60, 123)), ("p2", (121,))):
            self.catalog(pid, stream("1", "Cat Court", tvg_id="cc"))
            self.write("xmltv-" + pid, {"cc": [(NOW + m * 60, NOW + m * 60 + 600, "Cats") for m in minutes]})
        with mock.patch.object(browse, "MAX_HITS", 2):
            got = self.airings("cats")
        self.assertEqual([a["start"] - NOW for a in got["items"]], [0, HOUR])
        self.assertTrue(got["more"])

    # The games or episodes a subtitle can name. "Pilot" is either one with a mark.
    TEAMS = {"": "", "Week 14": "", "week 14": "", "S05E03": "", "Ep. 4": "", "Pilot": "P3 P4", "Pilot (New)": "P3 P4",
             "S05E03 Pilot": "P3", "S05E04 Pilot": "P4", "Finale, Part 1": "F1", "Finale, Part 2": "F2",
             "Ravens at Bills": "RB",
             "Bills vs. Baltimore Ravens": "RB", "Arsenal FC vs The Cats": "AC", "Cats at Arsenal": "AC",
             "Kansas at Iowa": "KI", "Kansas State at Iowa State": "KSIS", "Ravens at Bills (Live)": "RB",
             "Kansas Jayhawks at Iowa Hawkeyes, Week 14": "KI", "Kansas State Wildcats at Iowa State Cyclones": "KSIS"}

    def random_guides(self, pick, starts, ids=("", "", "", "EP1", "EP2")):
        """Rows of which many share a guide, and a program or two for each guide."""
        rows = [browse.Row(key="s:p1/%d" % i, kind="stream", name="Row %d" % i, source="xmltv-p%d" % pick((1, 2)),
                           channel=str(pick(range(4))), station=pick(("", "", "1", "2", "3")),
                           channel_key=pick((None, ("name", "A"), ("name", "B"), ("name", "C")))) for i in range(14)]
        titles = ("Cats ball", "CATS ball!", "Dogs ball")
        hits = [(source, index.Program(channel, pick(starts), NOW + HOUR, pick(titles),
                                       pick(("", "", "Week 14", *self.TEAMS)), "", "", pick(ids)))
                for source, channel in sorted({(r.source, r.channel) for r in rows}) for _ in range(pick((1, 1, 2)))]
        return rows, list({(h[0], h[1].channel, h[1].start): h for h in hits}.values())

    def placed(self, rows, hits):
        """What merge makes of them: [{hit: the keys of its rows}]"""
        sources = browse._by_source(rows)
        return [{hit: sorted(r.key for at, r in sources[hit[0]][hit[1].channel] if browse._carrier(at, r) in carriers)
                 for hit, carriers in e.hits.items()} for e in browse._Airings(sources).merge(hits)]

    # What says the same on any station.
    SAYS = {"": "", "week 14": "", "Week 14": "", "Bills vs. Baltimore Ravens": "Ravens at Bills",
            "Arsenal FC vs The Cats": "Cats at Arsenal"}

    def check_places(self, entries, by_key, same_place):
        """Beside a program of another index channel, a row is there for what its program says, or for its own station
        or channel key. Never for another row of its guide. Rows of a program that is alone stay together."""
        alone = collections.Counter()
        for entry in entries:
            for hit, keys in entry.items():
                others = {h: k for h, k in entry.items() if h[:1] + h[1][:1] != hit[:1] + hit[1][:1]}
                alone[hit] += not others
                near = {h: k for h, k in others.items() if abs(h[1].start - hit[1].start) <= 300}
                titled = {h: k for h, k in near.items()
                          if h[1].title.strip("!").lower() == hit[1].title.strip("!").lower()}
                said = self.SAYS.get(hit[1].subtitle, hit[1].subtitle)
                if others and not any(h[1].program_id == hit[1].program_id != "" for h in near) and not (
                        said and any(self.SAYS.get(h[1].subtitle, h[1].subtitle) == said for h in titled)):
                    for key in keys:
                        self.assertTrue(any(same_place(by_key[key], by_key[k]) for ks in titled.values() for k in ks),
                                        (key, entry))
        self.assertLessEqual(max(alone.values(), default=0), 1)

    def check_games(self, entries, rows, all_=True):
        """Not by same_airing: no entry has two games, and a row whose program names none is in an entry with one
        exactly when its own station, its own channel key or its program id is that of a program that names it."""
        by_key = {r.key: r for r in rows}

        def same_place(a, b):
            if a.station and b.station:
                return a.station == b.station
            return a.channel_key is not None and a.channel_key == b.channel_key

        def through(hit, key, games):
            return any(h[:1] + h[1][:1] != hit[:1] + hit[1][:1] and abs(hit[1].start - h[1].start) <= 300 and (
                h[1].program_id == hit[1].program_id != "" or (
                    "" in (h[1].program_id, hit[1].program_id)      # two ids are two programs
                    and h[1].title.strip("!").lower() == hit[1].title.strip("!").lower()
                    and any(same_place(by_key[key], by_key[k]) for k in keys))) for h, keys in games.items())
        self.check_places(entries, by_key, same_place)
        named = [{h: keys for h, keys in e.items() if self.TEAMS[h[1].subtitle]} for e in entries]
        ids = [{h[1].program_id for h in e} - {""} for e in entries]

        def every(hit):     # the games of the entries it could be in: another program id is another program
            return {h: keys for games, own in zip(named, ids) if own <= {hit[1].program_id} or not hit[1].program_id
                    for h, keys in games.items()}
        for entry, games in zip(entries, named):
            groups = collections.defaultdict(set)       # one program id is one game, whatever the subtitles
            for h in games:
                groups[h[1].program_id or h[1].subtitle].update(self.TEAMS[h[1].subtitle].split())
            self.assertTrue(all(a & b for a, b in itertools.combinations(groups.values(), 2)), entry)
            marks = collections.defaultdict(set)
            for h in entry:
                marks[h[1].program_id or h[1].subtitle].update(re.findall(r"E03|E04|Ep. 4", h[1].subtitle))
            marks = [{m[-1] for m in found} for found in marks.values() if found]
            self.assertTrue(all(a & b for a, b in itertools.combinations(marks, 2)), entry)
            for hit in entry.keys() - games.keys():
                if hit[1].subtitle in ("S05E03", "Ep. 4"):
                    continue        # it can also be another episode than the one its station has
                for key in entry[hit] if games or all_ else ():
                    self.assertEqual(through(hit, key, games or every(hit)), bool(games), (hit, key))

    def test_dvr_episode_numbering_does_not_split_one_provider_airing(self):
        rows = [browse.Row(key="d:A/1", kind="dvr", name="DVR", source="dvr", channel="A/1", station="1"),
                browse.Row(key="s:p1/2", kind="stream", name="Provider", source="xmltv-p1", channel="c", station="1")]
        airing = index.Program("A/1", NOW, NOW + HOUR, "Cold Case", "", "", "", "EP123", "1.4")
        for number in ("1.5", "2.4", "1.4", ".4", ""):
            other = airing._replace(channel="c", program_id="", episode=number)
            for order in itertools.permutations([("dvr", airing), ("xmltv-p1", other)]):
                with self.subTest(episode=number, first=order[0][0]):
                    self.assertEqual(len(self.placed(rows, list(order))), 1)

    def test_episode_numbers_keep_two_episodes_apart(self):
        """One title on one station with no subtitle: two feeds' different episode numbers are two entries, in any
        order. A feed without a number still joins one of them, also when it is placed first."""
        rows = [browse.Row(key="s:p1/%d" % i, kind="stream", name="Row %d" % i, source="xmltv-p%d" % i, channel="c",
                           station="1") for i in (1, 2, 3)]
        hits = [("xmltv-p%d" % i, index.Program("c", NOW + i, NOW + HOUR, "Cold Case", "", "", "", "", episode))
                for i, episode in ((1, ""), (2, "1.4"), (3, "1.5"))]
        for order in itertools.permutations(hits):
            got = sorted(sorted(sum(e.values(), [])) for e in self.placed(rows, list(order)))
            self.assertEqual(len(got), 2, (order, got))
            self.assertFalse([e for e in got if {"s:p1/2", "s:p1/3"} <= set(e) or e == ["s:p1/1"]], (order, got))
        hits[2] = ("xmltv-p3", hits[2][1]._replace(episode=".4"))       # the same episode, its season not known
        self.assertEqual([sorted(sum(e.values(), [])) for e in self.placed(rows, hits)],
                         [["s:p1/1", "s:p1/2", "s:p1/3"]])

    def test_random_shared_guides(self):
        random_ = random.Random(1)

        def plain(entries, start=True):
            return sorted(sorted((h[0], *(h[1] if start else h[1]._replace(start=0)), *keys)
                                 for h, keys in e.items()) for e in entries)
        for _ in range(600):
            rows, hits = self.random_guides(random_.choice, range(NOW, NOW + 900, 100))
            got = self.placed(rows, hits)
            self.check_games(got, rows)
            self.assertEqual(sorted((repr(h), key) for e in got for h, keys in e.items() for key in keys),
                             sorted((repr(h), r.key) for h in hits for r in rows
                                    if (r.source, r.channel) == (h[0], h[1].channel)))
            random_.shuffle(rows)
            random_.shuffle(hits)
            self.assertEqual(plain(self.placed(rows, hits)), plain(got))
            # Which starts first does not matter within the five minutes.
            near = [(s, p._replace(start=NOW + i)) for i, (s, p) in enumerate(hits)]
            turned = [(s, p._replace(start=NOW + 300 - i)) for i, (s, p) in enumerate(hits)]
            self.assertEqual(plain(self.placed(rows, near), False), plain(self.placed(rows, turned), False))

    def test_channels_of_two_countries_are_not_one(self):
        self.config["gracenote"] = {"regions": [{"country": "USA"}, {"country": "GBR"}]}
        names = {"us": "US| Comedy Central", "uk": "UK| Comedy Central", "no": "Comedy Central"}
        for some, wants in ((("us", "uk"), [["us"], ["uk"]]), (("us", "no"), [["us", "no"]]), (("no", "uk"), [["no", "uk"]]),
                            (("us", "no", "uk"), [["us"], ["no"], ["uk"]])):        # it can be either
            for order in itertools.permutations(some):
                self.catalog("p1", *(stream(key, names[key], tvg_id=key) for key in order))
                self.write("xmltv-p1", {key: [(NOW + 60 * i, NOW + HOUR, "Paid Programming")] for i, key in enumerate(order)})
                with self.subTest(order=order):
                    want = sorted(sorted("s:p1/" + key for key in keys) for keys in wants)
                    self.assertEqual(sorted(sorted(e[5]) for e in self.entries("paid")), want)
                    self.assertEqual(sorted(map(list, {tuple(sorted(self.places(self.browser.airing(
                        Filters(), "s:p1/" + key, NOW + 60 * i))[2])) for i, key in enumerate(order)})), want)

    def test_coax_channel_is_of_the_country_of_its_stream(self):
        """coax takes the prefix off the name."""
        self.config["gracenote"] = {"regions": [{"country": "USA"}, {"country": "GBR"}]}
        self.catalog("p1", stream("1", "UK| Comedy Central", tvg_id="uk"), stream("2", "US| Comedy Central", tvg_id="us"),
                     stream("3", "UK| Comedy Central HD", tvg_id="hd"))
        self.config["channels"] = [channel(7, "Comedy Central", "p1/1", guide={"mode": "xmltv", "xmltv_id": "uk"})]
        self.write("xmltv-p1", {key: [(NOW, NOW + HOUR, "Paid Programming")] for key in ("uk", "us", "hd")})
        self.assertEqual(sorted((e[3], sorted(e[5])) for e in self.entries("paid")),
                         [([], ["s:p1/2"]), (["c:7"], ["s:p1/3"])])

    def test_random_countries(self):
        random_ = random.Random(4)
        pick = random_.choice
        for _ in range(300):
            rows, hits = self.random_guides(pick, range(NOW, NOW + 1500, 100), ("",))
            for r in rows:
                r.station, r.countries = "", pick(((), (), ("USA",), ("GBR",))) if r.channel_key else ()
            hits = [(s, p._replace(subtitle=pick(("", "", "Pilot %d" % i)))) for i, (s, p) in enumerate(hits)]
            got, by_key = self.placed(rows, hits), {r.key: r for r in rows}
            for entry in got:
                if len(entry) > 1:
                    of = {(by_key[k].channel_key, by_key[k].countries) for keys in entry.values() for k in keys}
                    self.assertFalse(any((key, ("GBR",)) in of for key, countries in of if countries == ("USA",)), entry)
            random_.shuffle(rows)
            random_.shuffle(hits)
            self.assertEqual(sorted(sorted(sum(e.values(), [])) for e in self.placed(rows, hits)),
                             sorted(sorted(sum(e.values(), [])) for e in got))

    def test_station_counts_before_the_channel_key(self):
        def row(key, station, channel_key):
            return browse.Row(key=key, kind="stream", name=key, source="s", channel=key[0], station=station,
                              channel_key=channel_key)
        rows = [row("a", "1", None), row("a2", "2", None), row("b", "", "A"), row("c", "1", "A")]
        for teams in (("Ravens at Bills", "Cats at Dogs"), ("Cats at Dogs", "Ravens at Bills")):
            hits = [("s", index.Program(c, NOW, NOW + HOUR, "Ball", text, "", "", ""))
                    for c, text in zip("abc", (*teams, ""))]
            self.assertEqual(sorted(sorted(sum(e.values(), [])) for e in self.placed(rows, hits)),
                             [["a", "c"], ["a2"], ["b"]])

    def test_random_airing_is_what_the_search_lists(self):
        pick = random.Random(2).choice
        for i in range(100):
            rows, hits = self.random_guides(pick, range(NOW, NOW + 301, 100), *([("",)] if i % 2 else []))
            hits = list({h[:1] + (h[1].channel,): h for h in hits}.values())
            for source in ("xmltv-p1", "xmltv-p2"):
                self.write(source, {p.channel: [p[1:]] for s, p in hits if s == source} or {"none": [(NOW, None, "x")]})
            with mock.patch.object(self.browser, "rows", lambda filters, also="": rows):
                listed = [sorted(e[5]) for e in self.entries("ball")]
                self.assertEqual(sorted(k for keys in listed for k in keys), sorted(r.key for r in rows))
                self.assertEqual(sorted(listed), sorted(sorted(keys) for keys in (
                    [k for keys in e.values() for k in keys] for e in self.placed(rows, hits))))
                for item in self.airings("ball")["items"]:
                    one = self.browser.airing(Filters(), item["row"], item["start"], "ball")
                    self.assertEqual({**one, "places": item["places"]}, item)
                for text in ("week", "pilot", "ravens", "arsenal", "kansas", "dogs"):
                    for item in self.airings(text)["items"] if i % 2 else ():
                        one = self.browser.airing(Filters(), item["row"], item["start"], text)
                        self.assertEqual({**one, "places": item["places"]}, item)
                    found = [sorted(e[5]) for e in self.entries(text)]
                    if i % 2:       # else one program id on two games can also be told apart another way
                        self.assertTrue(all(keys in listed for keys in found))
                    self.assertEqual(len(sum(found, [])), len(set(sum(found, []))))
                    self.check_games([{h: own for h in hits if (own := [
                        r.key for r in rows if r.key in keys and (r.source, r.channel) == (h[0], h[1].channel)])}
                        for keys in found], rows, all_=i % 2)
                for source, p in hits:
                    for row in rows:
                        if (row.source, row.channel) == (source, p.channel):
                            got = sorted(self.places(self.browser.airing(Filters(), row.key, p.start))[2])
                            self.assertIn(row.key, got)
                            self.assertIn(got, listed)

    def test_places_whose_text_does_not_match_the_search(self):
        self.catalog("p1", stream("1", "US| CBS (WJZ)", tvg_id="cbs"), stream("2", "US| CBS (WXYZ)", tvg_id="other"))
        self.write("dvr", {"A/1": [(NOW + 60, NOW + HOUR, "NFL Football", "Ravens at Bills")]},
                   {"A/1": dvr("1", "WJZ", "111")})
        self.write("xmltv-p1", {"cbs": [(NOW, NOW + HOUR, "NFL FOOTBALL", "", "A much longer text " * 9)],
                                "other": [(NOW, NOW + HOUR, "NFL Football")]})
        [airing] = self.airings("ravens")["items"]
        self.assertEqual(self.places(airing), ([], ["d:A/1"], ["s:p1/1"]))
        self.assertEqual((airing["title"], airing["subtitle"], airing["start"]),
                         ("NFL Football", "Ravens at Bills", NOW + 60))         # still what the search found
        self.assertEqual(self.places(self.browser.airing(Filters(), "s:p1/1", NOW)), ([], ["d:A/1"], ["s:p1/1"]))
        self.assertEqual(self.places(self.airings("ravens", source="dvr:A")["items"][0]), ([], ["d:A/1"], []))

    def test_search_result_shows_what_the_search_found(self):
        """Not the longer text of a place that says nothing about the search."""
        self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "NFL Football", "Ravens at Bills")],
                           "B/1": [(NOW, NOW + HOUR, "NFL Football", "", "A much longer text " * 9)]},
                   {"A/1": dvr("1", "WJZ", "111"), "B/1": dvr("2", "WJZ", "111")})
        self.assertEqual([(e[1], e[4]) for e in self.entries("ravens")], [("Ravens at Bills", ["d:A/1", "d:B/1"])])

    def test_places_over_another_title(self):
        """The same program id under another title, and then a place that has only that title."""
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"))
        self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "Raccoons Live", "", "", "", "EP1")],
                           "A/2": [(NOW, NOW + HOUR, "The Cat Show", "", "", "", "EP1")]},
                   {"A/1": dvr("1", "Dog Den"), "A/2": dvr("2", "Cat Court")})
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "The cat show")]})
        self.assertEqual([e[3:] for e in self.entries("raccoons")], [([], ["d:A/1", "d:A/2"], ["s:p1/1"])])

    def test_ended_place_left_out(self):
        self.write("dvr", {"A/1": [(NOW - HOUR, NOW + 60, "Cats", "Raccoon", "", "", "EP1")],
                           "A/2": [(NOW - HOUR, NOW, "Cats", "", "", "", "EP1"), (NOW, NOW + HOUR, "Dogs")]},
                   {"A/1": dvr("1", "One"), "A/2": dvr("2", "Two")})
        self.assertEqual([e[4] for e in self.entries("raccoon")], [["d:A/1"]])
        self.assertEqual(self.places(self.browser.airing(Filters(), "d:A/1", NOW - HOUR))[1], ["d:A/1"])
        self.assertEqual(self.places(self.browser.airing(Filters(), "d:A/2", NOW - HOUR))[1], ["d:A/1", "d:A/2"])

    def test_places_stay_within_five_minutes(self):
        show = ("Raccoon Hour", "", "", "", "EP1")
        starts = {"A/1": -200, "A/2": 0, "A/3": 150, "A/4": 320}
        self.write("dvr", {k: [(NOW + s, NOW + HOUR, *show)] for k, s in starts.items()},
                   {k: dvr(k[-1], "Cat " + k[-1]) for k in starts})
        # From the first start. A/1 and A/3 are more than 5 minutes apart.
        wants = [["d:A/1", "d:A/2"], ["d:A/3", "d:A/4"]]
        self.assertEqual([e[4] for e in self.entries("raccoon")], wants)
        self.assertEqual([self.places(self.browser.airing(Filters(), "d:" + k, NOW + s))[1] for k, s in starts.items()],
                         [wants[0], wants[0], wants[1], wants[1]])

    def test_bare_title_never_joins_two_games(self):
        """Two stations' streams share a guide id that says only "NFL Football". Each stream goes to its station's
        game, whichever guide starts first."""
        self.catalog("p1", stream("1", "CBS (WJZ)", tvg_id="bare"), stream("2", "CBS (WCBS)", tvg_id="bare"),
                     stream("3", "US| CBS (WJZ)", tvg_id="ravens"), stream("4", "US| CBS (WCBS)", tvg_id="jets"))
        ravens, jets = ("Ravens at Bills", ["s:p1/1", "s:p1/3"]), ("Jets at Patriots", ["s:p1/2", "s:p1/4"])
        for shift, late in itertools.product((-60, 0, 60), (0, 30)):
            with self.subTest(shift=shift, late=late):
                self.write("xmltv-p1", {"bare": [(NOW + shift, NOW + HOUR, "NFL Football")],
                                        "ravens": [(NOW + late, NOW + HOUR, "NFL Football", ravens[0])],
                                        "jets": [(NOW, NOW + HOUR, "NFL Football", jets[0])]})
                for text, want in (("ravens", [ravens]), ("jets", [jets]), ("football", [jets, ravens])):
                    self.assertEqual(sorted((e[1], sorted(e[5])) for e in self.entries(text)), want)
                for key, start, want in (("1", shift, ravens), ("2", shift, jets), ("3", late, ravens), ("4", 0, jets)):
                    got = self.browser.airing(Filters(), "s:p1/" + key, NOW + start)
                    self.assertEqual((got["subtitle"], sorted(self.places(got)[2])), want)

    def test_rows_that_fit_no_other_entry_stay_found(self):
        """Of three rows on a bare guide one is the station of the game. The search found the other two as well."""
        self.catalog("p1", stream("1", "CBS (WJZ)", tvg_id="bare"), stream("2", "CBS (WCBS)", tvg_id="bare"),
                     stream("3", "CBS", tvg_id="bare"))
        self.assertIsNone(next(r for r in self.rows() if r.key == "s:p1/3").channel_key)
        for shift in (-60, 0, 60):
            with self.subTest(shift=shift):
                self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "NFL Football", "Ravens at Bills")]},
                           {"A/1": dvr("1", "WJZ", "111", call_sign="WJZ")})
                self.write("xmltv-p1", {"bare": [(NOW + shift, NOW + HOUR, "NFL Football")]})
                self.assertEqual([e[4:] for e in self.entries("ravens")], [(["d:A/1"], ["s:p1/1"])])
                self.assertEqual({e[1]: (e[4], sorted(e[5])) for e in self.entries("football")},
                                 {"Ravens at Bills": (["d:A/1"], ["s:p1/1"]), "": ([], ["s:p1/2", "s:p1/3"])})

    def test_stream_is_listed_for_a_game_only_through_its_own_station(self):
        """Two stations' streams share a guide that names no game. Channels DVR has the game of each station."""
        self.catalog("p1", stream("1", "CBS (WJZ)", tvg_id="CBS.us"), stream("2", "CBS (WCBS)", tvg_id="CBS.us"))
        ravens, jets = ("Ravens at Bills", ["d:A/1"], ["s:p1/1"]), ("Jets at Patriots", ["d:A/2"], ["s:p1/2"])
        for shared, shift, (first, second) in itertools.product(
                (("Week 14",), ("", "", "", "SH000188250000"), ("",)), (-60, 0, 60), (("1", "2"), ("2", "1"))):
            with self.subTest(shared=shared, shift=shift, wjz=first):
                self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "NFL Football", ravens[0])],
                                   "A/2": [(NOW, NOW + HOUR, "NFL Football", jets[0])]},
                           {"A/1": dvr(first, "WJZ", "111", call_sign="WJZ"),
                            "A/2": dvr(second, "WCBS", "222", call_sign="WCBS")})
                self.write("xmltv-p1", {"CBS.us": [(NOW + shift, NOW + HOUR, "NFL Football", *shared)]})
                for key, start, want in (("d:A/1", 0, ravens), ("d:A/2", 0, jets),
                                         ("s:p1/1", shift, ravens), ("s:p1/2", shift, jets)):
                    got = self.browser.airing(Filters(), key, NOW + start)
                    self.assertEqual((got["subtitle"], *self.places(got)[1:]), want)
                for text, wants in (("football", [jets, ravens]), ("ravens", [ravens]), ("jets", [jets])):
                    self.assertEqual(sorted((e[1], *e[4:]) for e in self.entries(text)), wants)
                if shared == ("Week 14",):      # the search finds only the shared program, which is two airings
                    self.assertEqual(sorted(e[4:] for e in self.entries("week")), [ravens[1:], jets[1:]])
                    pages = [self.airings("week", offset=i, limit=1) for i in (0, 1)]
                    self.assertEqual([p["total"] for p in pages], [2, 2])
                    self.assertEqual(sorted(self.places(p["items"][0])[1:] for p in pages), [ravens[1:], jets[1:]])

    def test_shared_guide_never_lends_one_stations_program_to_another(self):
        """Three streams share a guide with a newscast. Channels DVR has the newscasts of two of their stations."""
        self.catalog("p1", stream("1", "CBS (WJZ)", tvg_id="CBS.us"), stream("2", "CBS (WCBS)", tvg_id="CBS.us"),
                     stream("3", "CBS (WXYZ)", tvg_id="CBS.us"))
        wants = [([], ["s:p1/3"]), (["d:A/1"], ["s:p1/1"]), (["d:A/2"], ["s:p1/2"])]
        for text, shift, (first, second) in itertools.product(
                ("", "Evening"), (-60, 0, 60), (("1", "2"), ("2", "1"))):
            with self.subTest(text=text, shift=shift, wjz=first):
                self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "News")], "A/2": [(NOW, NOW + HOUR, "News")]},
                           {"A/1": dvr(first, "WJZ", "111", call_sign="WJZ"),
                            "A/2": dvr(second, "WCBS", "222", call_sign="WCBS")})
                self.write("xmltv-p1", {"CBS.us": [(NOW + shift, NOW + HOUR, "News", text)]})
                for key, start, want in (("d:A/1", 0, 1), ("d:A/2", 0, 2), ("s:p1/1", shift, 1), ("s:p1/2", shift, 2),
                                         ("s:p1/3", shift, 0)):
                    got = self.browser.airing(Filters(), key, NOW + start)
                    self.assertEqual(self.places(got)[1:], wants[want])
                for search in ("news", *text.split()):      # "evening" finds only the shared program
                    self.assertEqual(sorted(e[4:] for e in self.entries(search)), wants)
                    pages = [self.airings(search, offset=i, limit=1) for i in range(3)]
                    self.assertEqual([p["total"] for p in pages], [3, 3, 3])
                    self.assertEqual(sorted(self.places(p["items"][0])[1:] for p in pages), wants)

    def both_orders(self, texts, shared=False, title="Live"):
        """The texts in each entry of a search for the title, when Channels DVR has the first text on WJZ and the
        provider the others on the same station, or on a guide of WJZ and WCBS. Then the same with the texts turned
        around. airing() of every row has to give one of the entries."""
        out = []
        for first, *others in (texts, texts[::-1]):
            names = [(name, i) for name in ("CBS (WJZ)", "CBS (WCBS)")[:1 + shared] for i in range(len(others))]
            self.catalog("p1", *[stream(str(n), name, tvg_id="g%d" % i) for n, (name, i) in enumerate(names)])
            self.write("dvr", {"A/1": [(NOW, NOW + HOUR, title, first)]},
                       {"A/1": dvr("1", "WJZ", "111", call_sign="WJZ")})
            self.write("xmltv-p1", {"g%d" % i: [(NOW + 60 * i - 60, NOW + HOUR, title, text)]
                                    for i, text in enumerate(others)})
            text_of = {"d:A/1": first, **{"s:p1/%d" % n: others[i] + " (WCBS)" * (name == "CBS (WCBS)")
                                          for n, (name, i) in enumerate(names)}}
            listed = [sorted(e[4] + e[5]) for e in self.entries(title)]
            for key in text_of:
                start = NOW if key == "d:A/1" else NOW + 60 * names[int(key[5:])][1] - 60
                self.assertIn(sorted(sum(self.places(self.browser.airing(Filters(), key, start)), [])), listed)
            self.assertEqual(sorted(sum(listed, [])), sorted(text_of))
            out.append(sorted(sorted(text_of[key] for key in keys) for keys in listed))
        return out

    def test_different_episodes_never_share_an_entry(self):
        one, two = "Episode one", "Episode two"
        self.assertEqual(self.both_orders([one, two]), [[[one], [two]]] * 2)
        self.assertEqual(self.both_orders([one, two], shared=True),
                         [[[one], [two, two + " (WCBS)"]], [[one, one + " (WCBS)"], [two]]])
        for texts in (["Finale, Part 1", "Finale, Part 2"], ["S05E03", "S05E04"]):
            self.assertEqual(self.both_orders(texts), [[[text] for text in texts]] * 2)

    def test_program_that_names_nothing_never_bridges(self):
        one, two = "Episode one", "Episode two"
        for nothing in ("", "Live", "(New)", "S05E03"):
            for order in itertools.permutations((one, nothing, two)):
                for got in self.both_orders(list(order)):
                    self.assertEqual(got, sorted([sorted([one, nothing]), [two]]))

    def test_same_episode_written_two_ways_on_one_station(self):
        for texts in (["Pilot", "S05E03 Pilot (New)"], ["Pilot", "PILOT HD", "S5 E3 - Pilot"], ["", ""],
                      ["S05E03 Pilot", "Pilot", ""]):
            self.assertEqual(self.both_orders(texts), [[sorted(texts)]] * 2)
        self.assertEqual(self.both_orders(["", ""], title="Casablanca"), [[["", ""]]] * 2)

    def test_same_episode_on_several_affiliates_is_one_entry(self):
        """Channels DVR and the provider write it two ways, on three stations each."""
        calls = ("WJZ", "111"), ("WCBS", "222"), ("KCAL", "333")
        x = "The Chinese Restaurant"
        ways = [([x], ["S02E11 " + x]), (["The Deal"], ["Ep. 3 - The Deal"]),
                (["Ravens at Bills"], ["Ravens at Bills (Live)"]),
                (["Ohio State at Michigan"], ["Ohio State Buckeyes at Michigan Wolverines"]),
                ([x], ["S02E11 " + x, "S2 E11 " + x, x]),
                (["S02E11 " + x, "S2 E11 " + x, x], ["S2 E11 " + x, x, x + " (New)"])]
        streams = {n: [stream(str(i), "CBS (%s)" % call, tvg_id="g%d" % (i % n)) for i, (call, _) in enumerate(calls)]
                   for n in (1, 3)}
        want = [["d:A/0", "d:A/1", "d:A/2", "s:p1/0", "s:p1/1", "s:p1/2"]]
        for (ours, theirs), shift, numbers, pid in itertools.product(
                ways + [(b, a) for a, b in ways], (-60, 0, 60), ("123", "321"), ("", "EP000169160011")):
            with self.subTest(dvr=ours, provider=theirs, shift=shift, numbers=numbers, pid=pid):
                self.catalog("p1", *streams[len(theirs)])
                self.write("dvr", {"A/%d" % i: [(NOW, NOW + HOUR, "Seinfeld", ours[i % len(ours)], "", "", pid)]
                                   for i in range(3)},
                           {"A/%d" % i: dvr(numbers[i], call, station, call_sign=call)
                            for i, (call, station) in enumerate(calls)})
                self.write("xmltv-p1", {"g%d" % i: [(NOW + shift, NOW + HOUR, "Seinfeld", text)]
                                        for i, text in enumerate(theirs)})
                self.assertEqual([sorted(e[4] + e[5]) for e in self.entries("seinfeld")], want)
                for key in want[0]:
                    got = self.browser.airing(Filters(), key, NOW + (shift if key[0] == "s" else 0))
                    self.assertEqual([sorted(sum(self.places(got), []))], want)

    def test_random_names_never_decide_by_the_alphabet(self):
        """The same named program on one station or channel key is in one entry. Other words give the same entries."""
        random_ = random.Random(3)
        ways = ("%s", "%s", "%s (New)", "S05E03 %s", "S5 E3 - %s", "%s HD", "Ep. 3: %s", "%s at Dogs",
                "%s Rovers at Dogs", "%s at Dogs (Live)")
        for _ in range(600):
            rows, hits = self.random_guides(random_.choice, range(NOW, NOW + 301, 100), ("",))
            said = [(random_.choice(ways), random_.randrange(3)) for _ in hits]
            shapes = []
            for words in itertools.permutations(("Alpha", "Mike", "Zulu")):
                named = [(s, p._replace(subtitle=way % words[n])) for (s, p), (way, n) in zip(hits, said)]
                number = {hit: i for i, hit in enumerate(named)}
                entries = [{number[h]: keys for h, keys in e.items()} for e in self.placed(rows, named)]
                shapes.append(sorted(sorted((i, *keys) for i, keys in e.items()) for e in entries))
            self.assertEqual([s for s in shapes if s != shapes[0]], [])
            by_key = {r.key: r for r in rows}
            for one, other in itertools.combinations(entries, 2):
                for (i, keys), (j, others) in itertools.product(one.items(), other.items()):
                    (source, p), (way, n), (source2, p2), (way2, n2) = hits[i], said[i], hits[j], said[j]
                    if (n == n2 and (" at " in way) == (" at " in way2) and (source, p.channel) != (source2, p2.channel)
                            and p.title.strip("!").lower() == p2.title.strip("!").lower()):
                        for a, b in itertools.product(keys, others):
                            a, b = by_key[a], by_key[b]
                            self.assertFalse(a.station == b.station if a.station and b.station else
                                             a.channel_key is not None and a.channel_key == b.channel_key, (a, b))

    def test_program_that_joins_no_other_keeps_all_rows(self):
        names = ("CBS (WJZ)", "US| CBS (WJZ) HD", "CBS (WCBS)", "CBS", "CBS HD")
        self.catalog("p1", *[stream(str(i), name, tvg_id="one") for i, name in enumerate(names, 1)])
        keys = ["s:p1/%d" % i for i in range(1, 6)]
        for text, other, number in itertools.product(
                ("", "Pilot", "Ravens at Bills"), (None, "", "same"), ("111", "333")):
            same = text if other == "same" else other
            self.write("xmltv-p1", {"one": [(NOW, NOW + HOUR, "Cats", text)]})
            self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "Dogs" if other is None else "Cats", same or "")]},
                       {"A/1": dvr("1", "WJZ" if number == "111" else "WXYZ", number)})
            if other is not None and text and same == text:
                wants = [(["d:A/1"], keys)]                             # they say so: every row
            elif other is not None and number == "111":
                wants = [([], keys[2:]), (["d:A/1"], keys[:2])]         # only the rows of the station
            else:
                wants = [([], keys)]
            with self.subTest(text=text, other=other, number=number):
                for key in keys:
                    got = self.places(self.browser.airing(Filters(), key, NOW))
                    self.assertIn((got[1], sorted(got[2])), wants)
                    self.assertIn(key, got[2])
                self.assertEqual(sorted((e[4], sorted(e[5])) for e in self.entries("cats") if e[5]), wants)

    def test_row_goes_to_its_own_guide_before_a_shared_one(self):
        """The guide that WJZ shares has the game of WCBS. The bare stream of WJZ goes by the guide of WJZ alone."""
        self.catalog("p1", stream("1", "CBS (WJZ)", tvg_id="CBS.us"), stream("2", "CBS (WCBS)", tvg_id="CBS.us"),
                     stream("3", "US| CBS (WJZ)", tvg_id="bare"))
        for right, wrong in (("Ravens at Bills", "Jets at Patriots"), ("Jets at Patriots", "Ravens at Bills")):
            self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "NFL Football", right)]},
                       {"A/1": dvr("1", "WJZ", "111", call_sign="WJZ")})
            self.write("xmltv-p1", {"CBS.us": [(NOW, NOW + HOUR, "NFL Football", wrong)],
                                    "bare": [(NOW, NOW + HOUR, "NFL Football")]})
            got = self.browser.airing(Filters(), "s:p1/3", NOW)
            self.assertEqual((got["subtitle"], self.places(got)[1:]), (right, (["d:A/1"], ["s:p1/3"])))
            self.assertEqual({e[1]: sorted(e[5]) for e in self.entries("football")},
                             {right: ["s:p1/3"], wrong: ["s:p1/1", "s:p1/2"]})

    def test_program_id_of_a_game_joins_all_rows(self):
        self.catalog("p1", stream("1", "CBS (WJZ)", tvg_id="cbs"), stream("2", "CBS (WCBS)", tvg_id="cbs"))
        self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "NFL Football", "Ravens at Bills", "", "", "EP1")]},
                   {"A/1": dvr("1", "WXYZ", "333")})
        self.write("xmltv-p1", {"cbs": [(NOW, NOW + HOUR, "Football", "Week 14", "", "", "EP1")]})
        for key in ("d:A/1", "s:p1/1", "s:p1/2"):
            self.assertEqual(len(self.places(self.browser.airing(Filters(), key, NOW))[2]), 2)
        self.assertEqual([len(e[5]) for e in self.entries("week")], [2])

    def test_program_joined_by_station_lists_only_that_station(self):
        """Its text has more words, which another station's row on its guide does not share with the game."""
        self.catalog("p1", stream("1", "CBS (WJZ)", tvg_id="cbs"), stream("2", "CBS (WCBS)", tvg_id="cbs"))
        self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "NFL Football", "Ravens at Bills")]},
                   {"A/1": dvr("1", "WJZ", "111", call_sign="WJZ")})
        for subtitle, want in (("Week 14", ["s:p1/1"]), ("Bills vs. Ravens", ["s:p1/1", "s:p1/2"])):
            self.write("xmltv-p1", {"cbs": [(NOW, NOW + HOUR, "NFL Football", subtitle)]})
            [entry] = [e for e in self.entries("ravens") if e[4]]
            self.assertEqual(sorted(entry[5]), want)
            self.assertEqual(sorted(self.places(self.browser.airing(Filters(), "d:A/1", NOW))[2]), want)

    def test_guide_id_with_another_stations_game(self):
        """Two stations' streams share a guide id that has the game of one. Channels DVR has both."""
        self.catalog("p1", stream("1", "CBS (WJZ)", tvg_id="CBS.us"), stream("2", "CBS (WCBS)", tvg_id="CBS.us"))
        ravens, jets = (["d:A/1"], []), (["d:A/2"], ["s:p1/2", "s:p1/1"])
        for shift in (-60, 0, 60):
            for first, second in (("1", "2"), ("2", "1")):
                with self.subTest(shift=shift, wjz=first):
                    self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "NFL Football", "Ravens at Bills")],
                                       "A/2": [(NOW, NOW + HOUR, "NFL Football", "Jets at Patriots")]},
                               {"A/1": dvr(first, "WJZ", "111", call_sign="WJZ"),
                                "A/2": dvr(second, "WCBS", "222", call_sign="WCBS")})
                    self.write("xmltv-p1", {"CBS.us": [(NOW + shift, NOW + HOUR, "NFL Football", "Jets at Patriots")]})
                    self.assertEqual([r.station for r in self.rows(source="provider:p1")], ["222", "111"])
                    games = {"Ravens at Bills": ravens, "Jets at Patriots": jets}
                    for text, want in (("ravens", ["Ravens at Bills"]), ("jets", ["Jets at Patriots"]),
                                       ("football", sorted(games))):
                        self.assertEqual(sorted((e[1], e[4:]) for e in self.entries(text)),
                                         sorted((g, games[g]) for g in want))
                    for key, game in (("d:A/1", "Ravens at Bills"), ("d:A/2", "Jets at Patriots"),
                                      ("s:p1/1", "Jets at Patriots"), ("s:p1/2", "Jets at Patriots")):
                        got = self.browser.airing(Filters(), key, NOW + (shift if key[0] == "s" else 0))
                        self.assertEqual((got["subtitle"], self.places(got)[1:]), (game, games[game]))

    def test_wrong_guide_id_is_its_own_entry(self):
        self.catalog("p1", stream("1", "CBS (WJZ)", tvg_id="CBS.us"))
        for right, wrong in (("Ravens at Bills", "Jets at Patriots"), ("Jets at Patriots", "Ravens at Bills")):
            for shift in (-60, 0, 60):
                with self.subTest(right=right, shift=shift):
                    self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "NFL Football", right)]},
                               {"A/1": dvr("1", "WJZ", "111", call_sign="WJZ")})
                    self.write("xmltv-p1", {"CBS.us": [(NOW + shift, NOW + HOUR, "NFL Football", wrong)]})
                    games = {right: (["d:A/1"], []), wrong: ([], ["s:p1/1"])}
                    for text in ("ravens", "jets", "football"):
                        self.assertEqual({e[1]: e[4:] for e in self.entries(text)}, {
                            g: p for g, p in games.items() if text in "football " + g.lower()})
                    for key, start, game in (("d:A/1", NOW, right), ("s:p1/1", NOW + shift, wrong)):
                        got = self.browser.airing(Filters(), key, start)
                        self.assertEqual((got["subtitle"], self.places(got)[1:]), (game, games[game]))

    def test_one_game_written_two_ways_on_one_station(self):
        """Cam 3 has no station in common with Channels DVR, but the words of the stream that has."""
        self.catalog("p1", stream("1", "CBS (WJZ)", tvg_id="a"), stream("2", "Cam 2", tvg_id="b"),
                     stream("3", "Cam 3", tvg_id="c"), stream("4", "CBS (WJZ)", tvg_id="d"))
        for (long, short), shift in itertools.product((
                ("Ohio State Buckeyes at Michigan Wolverines", "Ohio State at Michigan"),
                ("Ravens at Bills (Live)", "Ravens at Bills"),
                ("Ravens at Bills", "Ravens at Bills, Week 14")), (-60, 0, 60)):
            with self.subTest(long=long, shift=shift):
                self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "Football", long)]},
                           {"A/1": dvr("1", "WJZ", "111", call_sign="WJZ")})
                self.write("xmltv-p1", {"a": [(NOW + shift, NOW + HOUR, "Football", short)],
                                        "b": [(NOW, NOW + HOUR, "Football", "Kansas at Iowa")],
                                        "c": [(NOW, NOW + HOUR, "Football", short)],
                                        "d": [(NOW, NOW + HOUR, "Football")]})
                want = ["d:A/1"], ["s:p1/1", "s:p1/3", "s:p1/4"]
                self.assertEqual([(e[4], sorted(e[5])) for e in self.entries(short.split()[0])], [want])
                self.assertEqual(self.airings("football")["total"], 2)
                for key, start in (("d:A/1", 0), ("s:p1/1", shift), ("s:p1/3", 0), ("s:p1/4", 0)):
                    got = self.places(self.browser.airing(Filters(), key, NOW + start))
                    self.assertEqual((got[1], sorted(got[2])), want)

    def test_one_program_id_with_two_texts_is_one_game(self):
        """"BAL at BUF" is the game of its program id, so also the one that another id has with that game's words."""
        programs = (("Ravens at Bills", "EP1"), ("BAL at BUF", "EP1"), ("Bills vs. Ravens", "EP2"),
                    ("B-more at Buffalo", "EP2"))
        self.write("dvr", {"A/%d" % i: [(NOW, NOW + HOUR, "Football", text, "", "", pid)]
                           for i, (text, pid) in enumerate(programs)},
                   {"A/%d" % i: dvr(str(i), "Cam %d" % i) for i in range(4)})
        self.assertEqual([e[4] for e in self.entries("football")], [["d:A/0", "d:A/1", "d:A/2", "d:A/3"]])

    def test_short_team_name_never_joins_two_games(self):
        """"Cats at Dogs" is either game. "Miami Cats" and "Boston Cats" are not one team."""
        self.catalog("p1", *[stream(str(i), "Cam %d" % i, tvg_id="g%d" % i) for i in (1, 2, 3)])
        for names in itertools.permutations(("Cats at Dogs", "Miami Cats at Dogs", "Boston Cats at Dogs")):
            self.write("xmltv-p1", {"g%d" % i: [(NOW + i, NOW + HOUR, "Pet Ball", n)] for i, n in enumerate(names, 1)})
            key = {n: "s:p1/%d" % i for i, n in enumerate(names, 1)}
            apart = [key["Miami Cats at Dogs"]]
            both = sorted(set(key.values()) - set(apart))
            self.assertEqual(sorted(sorted(e[5]) for e in self.entries("cats")), sorted([apart, both]))
            for i, k in enumerate(("s:p1/1", "s:p1/2", "s:p1/3"), 1):
                self.assertEqual(sorted(self.places(self.browser.airing(Filters(), k, NOW + i))[2]),
                                 apart if k in apart else both)

    def test_place_of_two_entries_is_listed_once(self):
        """s:p1/1 fits both games. The entries stay two, and the order of the channels does not choose."""
        self.catalog("p1", stream("1", "Cat Court", tvg_id="both"))
        self.write("xmltv-p1", {"both": [(NOW, NOW + HOUR, "Live")]})
        for first, second in (("1", "2"), ("2", "1")):
            self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "Live", "Ravens at Bills")],
                               "A/2": [(NOW, NOW + HOUR, "Live", "Jets at Bills")]},
                       {"A/1": dvr(first, "Cat Court"), "A/2": dvr(second, "Cat Court")})
            for text in ("bills", "live"):
                self.assertEqual({e[1]: e[4:] for e in self.entries(text)},
                                 {"Ravens at Bills": (["d:A/1"], []), "Jets at Bills": (["d:A/2"], ["s:p1/1"])})

    def test_pages_share_no_place(self):
        """What another page lists is not looked up again for this one."""
        self.catalog("p1", stream("1", "Cat Court", tvg_id="both"), stream("2", "Dog Den", tvg_id="both"))
        self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "Live", "Ravens at Bills")],
                           "A/2": [(NOW, NOW + HOUR, "Live", "Jets at Bills")]},
                   {"A/1": dvr("1", "Cat Court"), "A/2": dvr("2", "Dog Den")})
        self.write("xmltv-p1", {"both": [(NOW, NOW + HOUR, "Live")]})
        for text in ("bills", "live"):
            pages = [self.browser.airings(Filters(), text, offset, 1)["items"] for offset in (0, 1)]
            self.assertEqual([self.places(a)[1:] for [a] in pages],
                             [(["d:A/1"], ["s:p1/1"]), (["d:A/2"], ["s:p1/2"])])

    def test_a_place_has_the_start_and_text_of_its_own_program(self):
        # The page knows an airing by them: an add changes which of two guides is shown, not what each of them says.
        self.config["providers"].append({"id": "p2", "name": "p2", "groups": ["News"]})
        for pid, start in (("p1", NOW + HOUR), ("p2", NOW + HOUR - 120)):
            self.catalog(pid, stream("1", "Otter World", tvg_id="x"))
            self.write("xmltv-" + pid, {"x": [(start, NOW + 2 * HOUR, "Cats")]})

        def got():
            [airing] = self.airings("cats")["items"]
            return airing["start"], {r["key"]: (r["start"], r["said"]) for rows in airing["places"].values() for r in rows}
        start, before = got()
        self.config = {**self.config, "channels": [channel(7, "Otter World", "p2/1", guide={
            "mode": "xmltv", "station_id": "", "xmltv_id": "x", "xmltv_provider": "p2"})]}
        shown, after = got()
        self.assertEqual((start, shown), (NOW + HOUR, NOW + HOUR - 120))
        self.assertEqual((after["s:p1/1"], after["c:7"]), (before["s:p1/1"], before["s:p2/1"]))
        self.assertEqual([at for at, _said in before.values()], [NOW + HOUR, NOW + HOUR - 120])

    def test_a_place_the_search_did_not_find_tells_no_airing_apart(self):
        # It is added for one page alone, so an airing of another page can have it too.
        self.config["providers"].append({"id": "p2", "name": "p2", "groups": ["News"]})
        self.catalog("p1", stream("1", "Owl", tvg_id="a"))
        self.catalog("p2", stream("1", "Owl", tvg_id="b"))
        self.write("xmltv-p1", {"a": [(NOW + HOUR, NOW + 2 * HOUR, "Football", "Ravens at Jets")]})
        self.write("xmltv-p2", {"b": [(NOW + HOUR, NOW + 2 * HOUR, "Football")]})
        [airing] = self.airings("ravens")["items"]
        self.assertEqual([(r["key"], r["said"] is None) for r in airing["places"]["providers"]], [("s:p1/1", False), ("s:p2/1", True)])

    def test_places_per_heading_are_limited_with_counts(self):
        n = browse.MAX_PLACES + 5
        self.catalog("p1", *[stream(str(i), "Cam %d" % i, tvg_id="cc") for i in range(n)])
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats", "Pilot")]})
        keys, counts = ["s:p1/%d" % i for i in range(n)], {"yours": 0, "dvr": 0, "providers": n}
        [airing] = self.airings("cats")["items"]
        self.assertEqual((airing["counts"], self.places(airing)[2]), (counts, keys[:browse.MAX_PLACES]))
        airing = self.browser.airing(Filters(), "s:p1/3", NOW)
        self.assertEqual((airing["counts"], self.places(airing)[2]), (counts, keys))

    def test_airing_of_a_grid_program(self):
        self.three_places()
        got = self.browser.airing(Filters(), "s:p1/1", NOW + 120)
        self.assertEqual((got["subtitle"], got["start"]), ("Baltimore Ravens at Buffalo Bills", NOW))
        self.assertEqual(self.places(got), (["c:7"], ["d:HDHR/5.1"], ["s:p1/1"]))
        self.assertEqual(got, self.airings("ravens")["items"][0])
        self.assertEqual(self.places(self.browser.airing(Filters(source="dvr:HDHR"), "d:HDHR/5.1", NOW)),
                         ([], ["d:HDHR/5.1"], []))
        for filters, key, start in ((Filters(), "s:p1/1", NOW), (Filters(), "s:p1/9", NOW),
                                    (Filters(), "s:p1/3", NOW + 120), (Filters(quality="hd"), "d:HDHR/5.1", NOW),
                                    (Filters(), "s:p1/1", 2 ** 70)):
            with self.subTest(key=key, start=start):
                self.assertIsNone(self.browser.airing(filters, key, start))

    def check_opened(self, text, *rows, search=True, **filters):
        """Every airing of a search opens with its own row and start. rows are the rows they should name."""
        items = self.airings(text, **filters)["items"]
        self.assertEqual([a["row"] for a in items], list(rows))
        for item in items:
            one = self.browser.airing(Filters(**filters), item["row"], item["start"], text if search else "")
            self.assertIsNotNone(one, item["row"])
            self.assertIn(item["row"], sum(self.places(one), []))
            for key in ("row", "title", "subtitle", "start", "counts"):
                self.assertEqual(one[key], item[key], (text, item["row"]))

    def test_airing_opens_with_its_own_row_and_start(self):
        """The places start up to 5 minutes apart, and the first one is not the one whose start is shown."""
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"), stream("2", "Dog Den", tvg_id="dd"))
        self.config["channels"] = [channel(7, "Owl TV", "p1/2", number="1", guide={
            "mode": "xmltv", "xmltv_id": "dd", "xmltv_provider": "p1"})]
        self.write("dvr", {"A/5": [(NOW + 300, NOW + HOUR, "Cats", "Ravens at Bills")]}, {"A/5": dvr("5", "WJZ", "111")})
        self.write("xmltv-p1", {"cc": [(NOW + 120, NOW + HOUR, "Cats", "Ravens at Bills", "A long text " * 9)],
                                "dd": [(NOW, NOW + HOUR, "Cats", "Ravens at Bills")]})
        self.assertEqual(self.entries("cats")[0][2:], (NOW + 300, ["c:7"], ["d:A/5"], ["s:p1/1"]))
        for search in (True, False):
            self.check_opened("cats", "d:A/5", search=search)
            self.check_opened("cats", "s:p1/1", search=search, source="provider:p1")    # a row the filters keep
        self.assertEqual(self.browser.airing(Filters(), "c:7", NOW)["row"], "d:A/5")

    def test_airing_on_a_shared_guide_opens_with_its_own_row(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"), stream("2", "Cat Court HD", tvg_id="cc"),
                     stream("3", "A row of its own", tvg_id="cc"), stream("4", "Cat Court", tvg_id="c2"))
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats", "", "long " * 9)], "c2": [(NOW + 60, NOW + HOUR, "Cats")]})
        for search in (True, False):
            self.check_opened("cats", "s:p1/3", "s:p1/1", search=search)

    def test_airing_of_a_stream_added_since_the_list_was_loaded(self):
        """Its row stays on the page, though a new list has only the channel."""
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"), stream("2", "Dog Den", tvg_id="cc"))
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats")]})
        self.config = {**self.config, "channels": [
            channel(7, "Cat Court", "p1/1", "p1/2", guide={"mode": "xmltv", "xmltv_id": "cc", "xmltv_provider": "p1"})]}
        airing = self.browser.airing(Filters(), "s:p1/1", NOW)
        self.assertEqual([[r["key"] for r in airing["places"][k]] for k in ("yours", "providers")], [["c:7"], ["s:p1/1"]])
        self.assertIsNone(self.browser.airing(Filters(source="dvr:HDHR"), "s:p1/1", NOW))

    def test_airing_of_a_search_shows_what_the_search_found(self):
        self.three_places()
        self.check_opened("ravens", "d:HDHR/5.1")
        self.catalog("p1", stream("1", "US| CBS (WJZ)", tvg_id="cbs"))
        self.config["channels"] = []
        self.write("xmltv-p1", {"cbs": [(NOW + 120, NOW + HOUR, "NFL Football", "Ravens at Bills Tonight", "", "", "EP1")]})
        self.write("dvr", {"A/1": [(NOW, NOW + HOUR, "NFL Football", "Ravens at Bills", "Gracenote text", "", "EP1")]},
                   {"A/1": dvr("1", "WJZ", "111")})
        self.check_opened("football", "d:A/1")
        self.check_opened("tonight", "s:p1/1")
        for text in ("", "zebra"):          # a program of the grid: the best of all
            self.assertEqual(self.browser.airing(Filters(), "s:p1/1", NOW + 120, text)["row"], "d:A/1")

    def test_two_programs_at_one_start_open_by_the_search(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"))
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats"), (NOW, NOW + HOUR, "Dogs")]})
        self.check_opened("cats", "s:p1/1")
        self.check_opened("dogs", "s:p1/1")

    def test_named_copy_with_the_program_id_is_a_place_in_the_list(self):
        """The search finds the copy without a subtitle. Another guide names the episode, under another title."""
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"), stream("2", "Dog Den", tvg_id="dd"),
                     stream("3", "Owl TV", tvg_id="oo"))
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Evening Mystery", "", "", "", "EP1")],
                                "dd": [(NOW + 60, NOW + HOUR, "The Mystery Hour", "Pilot", "", "", "EP1")],
                                "oo": [(NOW + 60, NOW + HOUR, "The Mystery Hour", "Finale", "", "", "EP2")]})
        [item] = self.airings("evening")["items"]
        self.assertEqual((item["title"], item["subtitle"], item["start"]), ("Evening Mystery", "", NOW))
        self.assertEqual(self.places(item)[2], ["s:p1/1", "s:p1/2"])
        self.check_opened("evening", "s:p1/1")

    def test_title_looked_up_for_one_airing_is_looked_up_for_another(self):
        """Owl TV's copy has the program id and the title of the first airing, which finds Yak News's copy."""
        self.catalog("p1", *(stream(str(i), name, tvg_id=str(i)) for i, name in
                             enumerate(("Cat Court", "Dog Den", "Owl TV", "Yak News"), 1)))
        for later in (HOUR, 550):
            stop = NOW + 3 * HOUR
            self.write("xmltv-p1", {"1": [(NOW, stop, "Cats Live", "Ravens Special")],
                                    "2": [(NOW + later, stop, "Evening Sports", "Ravens Night", "", "", "EP1")],
                                    "3": [(NOW + later, stop, "Cats Live", "Pilot", "", "", "EP1")],
                                    "4": [(NOW + later + 100, stop, "Cats Live", "Pilot")]})
            with self.subTest(later=later):
                self.assertEqual([self.places(a)[2] for a in self.airings("ravens")["items"]],
                                 [["s:p1/1"], ["s:p1/2", "s:p1/3", "s:p1/4"]])
                self.check_opened("ravens", "s:p1/1", "s:p1/2")

    def test_two_programs_at_one_start_open_by_what_they_say(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"))
        self.write("xmltv-p1", {"cc": [(NOW, NOW + HOUR, "Cats", "Pilot"), (NOW, NOW + HOUR, "Cats", "Finale"),
                                       (NOW, NOW + HOUR, "Dogs")]})
        items = self.airings("cats")["items"] + self.airings("dogs")["items"]
        self.assertEqual(len(items), 3)
        for item in items:
            for text in ("", "cats", "dogs"):
                one = self.browser.airing(Filters(), item["row"], item["start"], text, item["title"], item["subtitle"])
                self.assertEqual((one["title"], one["subtitle"]), (item["title"], item["subtitle"]))
        for gone in (("Cats", ""), ("Cats", "Other"), ("Dogs", "Pilot"), ("Owls", "")):
            self.assertIsNone(self.browser.airing(Filters(), "s:p1/1", NOW, "", *gone), gone)

    def test_airing_already_over(self):
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cc"))
        self.write("xmltv-p1", {"cc": [(NOW - HOUR, NOW - 60, "Cats"), (NOW, NOW + HOUR, "Dogs")]})
        self.assertEqual(self.browser.airing(Filters(), "s:p1/1", NOW - HOUR)["title"], "Cats")

    def test_readers_are_closed(self):
        self.three_places()
        opened, real = [], index.Reader.__init__

        def init(reader, *args, **kwargs):
            opened.append(reader)
            real(reader, *args, **kwargs)
        with mock.patch.object(index.Reader, "__init__", init):
            self.browser.grid(Filters(), "ravens", NOW, 3, 0, 50)
            self.airings("ravens")
            self.browser.airing(Filters(), "s:p1/1", NOW + 120)
            self.browser.info()
        self.assertGreater(len(opened), 5)
        for reader in opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                reader._db.execute("SELECT 1")


class ProgrammesCoreTest(GuideCase):
    """Browser.programmes(lineup_id, start, stop) — windowed core."""

    def test_history_fills_only_missing_channels_and_respects_the_lineup(self):
        self.config["channels"] = [
            channel(i, f"News {i}", guide={"mode": "xmltv", "xmltv_id": f"ch{i}", "xmltv_provider": "p1"})
            for i in (1, 2, 3)]
        self.config["lineups"][0]["channels"] = [1, 2]
        self.config["lineups"][1]["channels"] = [3]
        key = MAIN + "/coax-1"
        self.write("dvr", {key: [(NOW-HOUR, NOW, "Earlier DVR")]}, {key: dvr("1", "News 1", station="123")})
        self.write("xmltv-p1", {"ch1": [(NOW-60, NOW+HOUR, "Live XMLTV")],
                                "ch2": [(NOW-HOUR, NOW, "Earlier XMLTV")],
                                "ch3": [(NOW-HOUR, NOW, "Other")]})
        builds = []
        for lineup, expected in (("main", {1: ["Live XMLTV"], 2: ["Earlier XMLTV"]}), ("other", {3: ["Other"]})):
            got = self.browser.programmes(lineup, NOW-HOUR, NOW+HOUR)
            self.assertEqual({k: [p.title for p in v] for k, v in got.items()}, expected)
            builds.append(self.browser._built["history", True])
        self.assertIs(builds[0], builds[1])
        self.assertEqual({r.channel_id for r in builds[0].rows}, {2, 3})

    def test_live_lookup_stays_live_when_build_crosses_a_second_boundary(self):
        self.config["channels"] = [channel(1, "No guide")]
        self.config["lineups"][0]["channels"] = [1]
        with mock.patch.object(self.browser, "_now", side_effect=[NOW] + [NOW+1]*20):
            self.assertEqual(self.browser.programmes("main", NOW, NOW+1), {})
        self.assertNotIn(("history", True), self.browser._built)

    def test_completed_programs_reach_exports_during_a_full_channel_gap(self):
        self.config["channels"] = [
            channel(1, "News", guide={"mode": "xmltv", "xmltv_id": "ch1", "xmltv_provider": "p1"})]
        self.config["lineups"][0]["channels"] = [1]
        for initial in (True, False):
            with index.Writer("xmltv-p1", now=NOW, origin="feed") as writer:
                writer.channel("ch1", {"name": "News"})
                if initial:
                    writer.program("ch1", NOW-HOUR, NOW, "Earlier")
                    writer.program("ch1", NOW, NOW+HOUR, "Stale")
                writer.program("ch2", NOW, NOW+HOUR, "Other")
                writer.commit()
        self.assertEqual(self.browser.programmes("main", NOW, NOW+HOUR), {})
        got = self.browser.programmes("main", NOW-HOUR, NOW+HOUR)
        self.assertEqual([p.title for p in got[1]], ["Earlier"])
        self.assertEqual(self.browser.programmes("main", NOW, NOW+HOUR), {})

    def test_programmes_intersects_rows_with_listed_channels(self):
        """Channel 1 in 'main', channel 2 only in 'other'; programmes('main') keys == {1} only."""
        self.config["channels"] = [
            channel(1, "Raccoon News", guide={"mode": "xmltv", "xmltv_id": "ch1", "xmltv_provider": "p1"}),
            channel(2, "Cat Court",    guide={"mode": "xmltv", "xmltv_id": "ch2", "xmltv_provider": "p1"}),
        ]
        self.config["lineups"][0]["channels"] = [1]   # main
        self.config["lineups"][1]["channels"] = [2]   # other
        self.write("xmltv-p1", {
            "ch1": [(NOW - 600, NOW + 3600, "Raccoon Hour")],
            "ch2": [(NOW - 600, NOW + 3600, "Cat Hour")],
        })
        result = self.browser.programmes("main", NOW - 600, NOW + 3600)
        self.assertEqual(set(result.keys()), {1})

    def test_programmes_batches_reader_per_source(self):
        """Two channels sharing the same (source, channel) entry cause exactly one Reader.programs call."""
        self.config["channels"] = [
            channel(1, "Raccoon News", guide={"mode": "xmltv", "xmltv_id": "shared", "xmltv_provider": "p1"}),
            channel(2, "Cat Court",    guide={"mode": "xmltv", "xmltv_id": "shared", "xmltv_provider": "p1"}),
        ]
        self.config["lineups"][0]["channels"] = [1, 2]
        self.write("xmltv-p1", {"shared": [(NOW - 600, NOW + 3600, "Raccoon Hour")]})
        start, stop = NOW - 600, NOW + 3600
        with mock.patch.object(index.Reader, "programs", autospec=True,
                               side_effect=index.Reader.programs) as asked:
            result = self.browser.programmes("main", start, stop)
        self.assertEqual(asked.call_count, 1)
        _reader, _channels, s, e = asked.call_args[0]
        self.assertEqual((s, e), (start, stop))
        self.assertIn(1, result)
        self.assertIn(2, result)

    def test_programmes_filters_dvr_filler(self):
        """DVR filler is dropped per channel; a non-DVR channel with the same title is returned unfiltered."""
        dvr_key = MAIN + "/coax-1"
        self.config["channels"] = [
            channel(1, "Raccoon News"),
            channel(2, "Cat Court", guide={"mode": "xmltv", "xmltv_id": "cc", "xmltv_provider": "p1"}),
        ]
        self.config["lineups"][0]["channels"] = [1, 2]
        # DVR index: two filler programs + one real episode for coax channel 1
        self.write("dvr", {
            dvr_key: [
                (NOW - 600, NOW + 600,  "No event scheduled", ""),
                (NOW + 600, NOW + 1800, "Raccoon News", ""),
                (NOW + 1800, NOW + 3600, "Top Story", "The Big Raccoon"),
            ],
        }, {dvr_key: dvr("1", "Raccoon News", station="123")})
        # XMLTV index for coax channel 2 (title matches channel name — not filtered, not DVR)
        self.write("xmltv-p1", {"cc": [(NOW - 600, NOW + 3600, "Cat Court", "")]})
        start, stop = NOW - 600, NOW + 3600
        # Capture raw Reader.programs results to verify filler is in the index file
        raw_results = {}
        real_programs = index.Reader.programs

        def capture(reader_self, channels, s, e):
            result = real_programs(reader_self, channels, s, e)
            for ch, progs in result.items():
                raw_results[ch] = progs
            return result

        with mock.patch.object(index.Reader, "programs", autospec=True, side_effect=capture):
            result = self.browser.programmes("main", start, stop)
        # Raw DVR index still has all three programs (file is not modified)
        self.assertEqual(len(raw_results.get(dvr_key, [])), 3)
        # Channel 1 (DVR): only the real episode survives filler filtering
        self.assertIn(1, result)
        self.assertEqual(len(result[1]), 1)
        self.assertEqual(result[1][0].title, "Top Story")
        # Channel 2 (XMLTV): returned unfiltered even though title == channel name
        self.assertIn(2, result)
        self.assertEqual(len(result[2]), 1)
        self.assertEqual(result[2][0].title, "Cat Court")

    def test_programmes_missing_index_gives_no_entry(self):
        """When a channel's source index is damaged, the channel is absent from the dict (no exception)."""
        self.config["channels"] = [
            channel(1, "Raccoon News", guide={"mode": "xmltv", "xmltv_id": "ch1", "xmltv_provider": "p1"}),
        ]
        self.config["lineups"][0]["channels"] = [1]
        self.write("xmltv-p1", {"ch1": [(NOW - 600, NOW + 3600, "Raccoon Hour")]})
        rows = self.browser._all_rows()   # build while the index is good
        self.damage("xmltv-p1")
        with mock.patch.object(self.browser, "_all_rows", return_value=rows), \
                self.assertLogs("coax.guide.index", "WARNING"):
            result = self.browser.programmes("main", NOW - 600, NOW + 3600)
        self.assertNotIn(1, result)

    def test_programmes_unknown_lineup_raises(self):
        """Unknown lineup_id propagates KeyError from listed_channels."""
        with self.assertRaises(KeyError):
            self.browser.programmes("nonexistent", NOW, NOW + 3600)

    def _hidden_in_dvr(self):
        """Channel 1 is listed in "main" but its only Channels DVR copy is disabled there; its programmes come
        from its own XMLTV guide."""
        self.config["channels"] = [channel(1, "Raccoon News", guide={
            "mode": "xmltv", "xmltv_id": "rn.us", "xmltv_provider": "p1"})]
        self.config["lineups"][0]["channels"] = [1]
        self.dvr({MAIN + "/coax-1": dvr("1", "Raccoon News", enabled=False)})
        self.write("xmltv-p1", {"rn.us": [(NOW - 600, NOW + 3600, "Raccoon Hour")]})

    def test_programmes_include_dvr_hidden_by_default_but_guide_rows_hide_it(self):
        """The export keeps a listed channel whose only DVR copy is disabled; the Guide page still has no row."""
        self._hidden_in_dvr()
        self.assertEqual(self.keys(), [])                    # the page hides it
        result = self.browser.programmes("main", NOW - 600, NOW + 3600)     # the export default keeps it
        self.assertEqual([p.title for p in result[1]], ["Raccoon Hour"])
        self.assertEqual(self.keys(), [])                    # and the page still hides it after the export built

    def test_programmes_without_include_dvr_hidden_omits_the_channel(self):
        """include_dvr_hidden=False is the Guide page's view: no programmes for the DVR-disabled channel."""
        self._hidden_in_dvr()
        self.assertEqual(self.browser.programmes("main", NOW - 600, NOW + 3600, include_dvr_hidden=False), {})

    def test_built_cache_key_separates_include_dvr_hidden(self):
        """One cache slot per variant, two row sets: _Built.same() must not serve export rows to the page or the
        reverse, and building one variant must not evict the other (the alternation would rebuild every time)."""
        self._hidden_in_dvr()
        page = browse._Built(self.config, {}, NOW, {}, [], False)
        export = browse._Built(self.config, {}, NOW, {}, [], True)
        self.assertTrue(page.same(self.config, {}))
        self.assertFalse(page.same(self.config, {}, True))
        self.assertFalse(export.same(self.config, {}))
        self.assertTrue(export.same(self.config, {}, True))
        self.browser.programmes("main", NOW - 600, NOW + 3600)      # builds and caches the export rows
        export = self.browser._built[True]
        self.assertTrue(export.same(self.config, export.stamps, True))
        self.assertFalse(export.same(self.config, export.stamps))
        self.assertEqual(self.keys(), [])       # the page builds its own rows without it rather than reusing the export rows
        self.assertFalse(self.browser._built[False].include_dvr_hidden)
        self.assertIs(self.browser._built[True], export)   # and the export rows stay cached for the next export

    def test_livetv_generate_includes_dvr_disabled_channel(self):
        """livetv.generate (which calls programmes() with no flag) writes <programme> for the DVR-disabled
        channel, and the Guide page still has no row for it."""
        self._hidden_in_dvr()
        from app.guide import livetv
        with mock.patch.object(guide, "CACHE_DIR", self.cache):
            path = livetv.generate("main", self.config, self.browser, now=NOW)
        self.assertIsNotNone(path)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn('<programme start=', text)
        self.assertIn('channel="coax-1"', text)
        self.assertIn("<title>Raccoon Hour</title>", text)
        self.assertEqual(self.keys(), [])                    # the page rows still hide it


class WatchFeedsTest(GuideCase):
    # What each row can play (Browser.watch_info's feeds, Browser.watch_target)

    BLANK = {"provider": "", "stream_id": "", "device": "", "number": "", "one_line": False}

    def setUp(self):
        super().setUp()
        self.config["providers"].append({"id": "p2", "name": "Two", "groups": ["News"], "event_groups": {},
                                         "lines": [{"username": "otheruser", "password": "otherpass"}]})
        self.catalog("p1", stream("1", "Raccoon News"), stream("2", "Raccoon News East"),
                     stream("3", "Raccoon someuser/somepass"))
        self.catalog("p2", stream("9", "Raccoon News West"))

    def feeds(self, key):
        return self.browser.watch_info(key)["feeds"]

    def test_watch_dvr_row_has_one_feed(self):
        self.dvr({"HDHR/5": dvr("5.1", "Cat Court", source="Antenna")})
        self.assertEqual(self.feeds("d:HDHR/5"), [{
            **self.BLANK, "index": 0, "label": "Default", "detail": "Ch 5.1", "kind": "dvr", "device": "HDHR",
            "number": "5.1"}])
        self.assertEqual(self.browser.watch_target("d:HDHR/5", 0)["name"], "Cat Court")
        self.assertIsNone(self.browser.watch_target("d:HDHR/5", 1))

    def test_watch_coax_row_default_then_its_streams(self):
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", "p2/9", "p1/2", guide={
            "mode": "gracenote", "station_id": "111"})]
        self.config["lineups"][0]["guide"] = "gracenote"
        self.dvr({MAIN + "/coax-7": dvr("12", "Raccoon News"), OTHER + "/coax-7": dvr("40", "Raccoon News")})
        self.assertEqual(self.feeds("c:7"), [
            {**self.BLANK, "index": 0, "label": "Default", "detail": "Ch 12 Gracenote", "kind": "dvr",
             "device": MAIN, "number": "12"},
            {**self.BLANK, "index": 1, "label": "One", "detail": "Raccoon News", "kind": "stream", "provider": "p1",
             "stream_id": "1"},
            {**self.BLANK, "index": 2, "label": "Two", "detail": "Raccoon News West", "kind": "stream",
             "provider": "p2", "stream_id": "9"},
            {**self.BLANK, "index": 3, "label": "One", "detail": "Raccoon News East", "kind": "stream",
             "provider": "p1", "stream_id": "2"}])
        target = self.browser.watch_target("c:7", 2)
        self.assertEqual((target["kind"], target["provider"], target["stream_id"], target["name"]),
                         ("stream", "p2", "9", "Raccoon News"))

    def test_watch_target_by_what_the_feed_is_not_its_place(self):
        # The dialog showed p2/9 second; another tab moves it and disables another stream before Play.
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", "p2/9", "p1/2")]
        self.dvr({MAIN + "/coax-7": dvr("12", "Raccoon News")})
        pick = {"provider": "p2", "stream_id": "9"}
        self.assertEqual(self.browser.watch_target("c:7", 0, pick)["provider"], "p2")
        streams = self.config["channels"][0]["streams"]
        streams[:] = [streams[2], streams[0], streams[1]]
        streams[1]["disabled"] = True
        self.config = dict(self.config)
        target = self.browser.watch_target("c:7", 0, pick)
        self.assertEqual((target["provider"], target["stream_id"], target["name"]), ("p2", "9", "Raccoon News"))
        self.assertEqual(self.browser.watch_target("c:7", 0, {"device": MAIN, "number": "12"})["kind"], "dvr")
        # Gone: nothing else plays in its place.
        streams[2]["disabled"] = True
        self.config = dict(self.config)
        self.assertIsNone(self.browser.watch_target("c:7", 0, pick))
        self.assertIsNone(self.browser.watch_target("c:7", 0, {"device": MAIN, "number": "13"}))
        self.assertIsNone(self.browser.watch_target("c:7", 0, {"provider": "p1", "stream_id": "1"}))
        self.assertEqual(self.browser.watch_target("c:7", 0)["kind"], "dvr")      # no pick: the default

    def test_watch_a_catalog_stream_that_is_on_no_channel(self):
        # The Sports page's Watch: an event row in a group the user never picked, on no channel, plays as itself.
        self.catalog("p1", stream("1", "Raccoon News"), stream("5", "Peacock 01: Leeds v Sunderland", group="Events"))
        pick = {"provider": "p1", "stream_id": "5"}
        self.assertEqual(self.feeds("s:p1/5"), [{**self.BLANK, "index": 0, "label": "One",
                                                  "detail": "Peacock 01: Leeds v Sunderland", "kind": "stream",
                                                  "provider": "p1", "stream_id": "5"}])
        target = self.browser.watch_target("s:p1/5", 0, pick)
        self.assertEqual((target["kind"], target["provider"], target["stream_id"]), ("stream", "p1", "5"))
        self.assertIsNone(self.browser.watch_target("s:p1/5", 0, {"provider": "p1", "stream_id": "1"}))
        self.config = {**self.config, "providers": [{**self.config["providers"][0], "enabled": False}]}
        self.assertIsNone(self.browser.watch_target("s:p1/5", 0, pick))        # a provider switched off: none

    def test_watch_coax_row_through_the_first_enabled_lineup(self):
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", guide={
            "mode": "xmltv", "xmltv_id": "rn.us", "xmltv_provider": "p1"})]
        self.config["lineups"][0].update(enabled=False, channels=[7])
        self.config["lineups"][1].update(channels=[7])
        self.dvr({MAIN + "/coax-7": dvr("12", "Raccoon News"), OTHER + "/coax-7": dvr("40", "Raccoon News")})
        first = self.feeds("c:7")[0]
        self.assertEqual((first["device"], first["number"], first["detail"]), (OTHER, "40", "Ch 40 XMLTV"))

    def test_watch_coax_row_without_a_copy_plays_its_main_stream(self):
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", "p1/2")]
        feeds = self.feeds("c:7")
        self.assertEqual([(f["index"], f["kind"], f["stream_id"]) for f in feeds],
                         [(0, "stream", "1"), (1, "stream", "2")])

    def test_watch_no_feed_on_a_provider_switched_off_or_a_disabled_stream(self):
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", "p2/9", "p1/2")]
        self.config["channels"][0]["streams"][2]["disabled"] = True
        self.config["providers"][0]["enabled"] = False
        self.assertEqual([(f["provider"], f["stream_id"]) for f in self.feeds("c:7")], [("p2", "9")])
        self.config = dict(self.config, providers=[dict(p, enabled=True) for p in self.config["providers"]])
        self.config["channels"][0]["streams"][1]["disabled"] = True
        self.assertEqual([(f["provider"], f["stream_id"]) for f in self.feeds("c:7")], [("p1", "1")])

    def test_watch_every_feed_gone_is_an_empty_list(self):
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1")]
        self.config["channels"][0]["streams"][0]["disabled"] = True
        self.assertEqual(self.feeds("c:7"), [])
        self.assertIsNone(self.browser.watch_target("c:7", 0))

    def test_watch_no_default_feed_without_an_enabled_stream(self):
        # Channels DVR still lists the channel, but coax has nothing to send it: no feed, no play button.
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1"), channel(8, "Raccoon West", "p2/9", "p1/2")]
        self.config["channels"][0]["streams"][0]["disabled"] = True
        self.config["channels"][1]["streams"][1]["disabled"] = True
        self.config["providers"][1]["enabled"] = False
        self.dvr({MAIN + "/coax-7": dvr("12", "Raccoon News"), MAIN + "/coax-8": dvr("13", "Raccoon West")})
        for key in ("c:7", "c:8"):
            self.assertEqual(self.feeds(key), [], key)
            self.assertIsNone(self.browser.watch_target(key, 0), key)
        rows = {r["key"]: r["plays"] for r in self.browser.grid(Filters(), "", NOW, 3, 0, 50)["rows"]}
        self.assertEqual((rows["c:7"], rows["c:8"]), (False, False))

    def test_watch_one_line(self):
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1"), channel(8, "Raccoon News 2", "p2/9")]
        self.config["providers"][0]["lines"][0]["max_streams"] = 1
        self.dvr({MAIN + "/coax-7": dvr("12", "Raccoon News"), MAIN + "/coax-8": dvr("13", "Raccoon News 2")})
        self.assertEqual([f["one_line"] for f in self.feeds("c:7")], [True, False])
        self.assertEqual([f["one_line"] for f in self.feeds("c:8")], [False, False])     # no limit
        self.config = dict(self.config, providers=[dict(self.config["providers"][0], lines=[
            {"username": "someuser", "password": "somepass", "max_streams": 1},
            {"username": "seconduser", "password": "secondpass", "max_streams": 1}])] + self.config["providers"][1:])
        self.assertFalse(self.feeds("c:7")[0]["one_line"])
        self.config["providers"][0]["max_streams"] = 1        # one in total, whatever the lines
        self.config = dict(self.config)
        self.assertTrue(self.feeds("c:7")[0]["one_line"])

    def test_watch_stream_row_has_one_feed(self):
        self.assertEqual(self.feeds("s:p2/9"), [{
            **self.BLANK, "index": 0, "label": "Two", "detail": "Raccoon News West", "kind": "stream",
            "provider": "p2", "stream_id": "9"}])
        self.assertEqual(self.browser.watch_target("s:p2/9", 0)["name"], "Raccoon News West")

    def test_watch_stream_feed_detail_has_its_quality(self):
        self.catalog("p1", stream("1", "Raccoon News 4K"), stream("2", "Raccoon News FHD"),
                     stream("3", "Raccoon News SD"), stream("4", "Raccoon News"),
                     stream("5", "Raccoon someuser/somepass HD"))
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", "p1/2", "p1/3", "p1/4", "p1/5")]
        self.assertEqual([f["detail"] for f in self.feeds("c:7")], [
            "Raccoon News 4K \u00b7 4K", "Raccoon News FHD \u00b7 FHD", "Raccoon News SD \u00b7 SD",
            "Raccoon News", "Stream 5 \u00b7 HD"])
        self.assertEqual(self.feeds("s:p1/2")[0]["detail"], "Raccoon News FHD \u00b7 FHD")

    def test_watch_rows_say_whether_they_play(self):
        # The Guide page draws a play button only for a row with a feed.
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1"), channel(8, "Raccoon Gone", "p1/2")]
        self.config["channels"][1]["streams"][0]["disabled"] = True
        self.dvr({"HDHR/5": dvr("5.1", "Cat Court", source="Antenna")})
        rows = {r["key"]: r["plays"] for r in self.browser.grid(Filters(), "", NOW, 3, 0, 50)["rows"]}
        self.assertEqual({k: rows[k] for k in ("c:7", "c:8", "d:HDHR/5", "s:p2/9")},
                         {"c:7": True, "c:8": False, "d:HDHR/5": True, "s:p2/9": True})

    def test_watch_unknown_row_is_none(self):
        for key in ("c:99", "d:HDHR/1", "s:p1/99", "x", ""):
            self.assertIsNone(self.browser.watch_info(key))
            self.assertIsNone(self.browser.watch_target(key, 0))

    def test_watch_no_login_in_a_label_or_detail(self):
        self.config["channels"] = [channel(7, "Raccoon News", "p1/3")]
        self.config["providers"][0]["name"] = "One /someuser/somepass/x"
        answers = [self.feeds("c:7"), self.feeds("s:p1/3"), self.browser.watch_info("c:7")]
        self.assertEqual([f["detail"] for f in answers[0]], ["Stream 3"])
        for secret in ("host.example", "someuser", "somepass"):
            self.assertNotIn(secret, json.dumps(answers))

    def test_watch_info_header(self):
        self.config["channels"] = [channel(7, "Raccoon News", "p1/1", group="Mine", logo="http://logo.example/7.png")]
        info = self.browser.watch_info("c:7")
        self.assertEqual((info["name"], info["logo"], info["line"]),
                         ("Raccoon News", "http://logo.example/7.png", "coax \u00b7 Mine"))
        self.assertEqual(len(info["feeds"]), 1)
        self.assertEqual(self.browser.watch_info("s:p2/9")["line"], "Two \u00b7 News")
        self.assertIsNone(self.browser.watch_info("c:99"))


if __name__ == "__main__":
    unittest.main()
