import json
import os
import tempfile
import threading
import unittest
from unittest import mock

from app import guide
from app.guide import browse, index
from app.guide.browse import Browser, Filters
from app.providers import catalog
from app.server import CatalogCache

NOW = 1796587200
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


class RowsTest(unittest.TestCase):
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

    # Which rows there are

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

    def test_hd_by_name(self):
        self.catalog("p1", stream("1", "A FHD"), stream("2", "B HD"), stream("3", "C 4K"), stream("4", "D"),
                     stream("5", "E SD"))
        self.config["channels"] = [channel(7, "By name HD"), channel(8, "By flag")]
        self.dvr({"A/1": dvr("1", "Flag", hd=True), "A/2": dvr("2", "Flag says no HD", hd=False),
                  "A/3": dvr("3", "No flag HD"), "A/4": dvr("4", "No flag"), MAIN + "/coax-8": dvr("5", "x", hd=True)})
        self.assertEqual(self.keys(hd=True), ["d:A/1", "d:A/3", "c:8", "c:7", "s:p1/1", "s:p1/2", "s:p1/3"])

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


if __name__ == "__main__":
    unittest.main()
