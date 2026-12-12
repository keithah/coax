"""The Settings Guide tab's summary: where each listed channel's guide comes from."""

import json
import os
import tempfile
import time
import xml.etree.ElementTree as ET
import unittest
from unittest import mock

from app import guide
from app.guide import index, sources, xmltv
from app.providers import catalog, fastchannels, xtream

NOW = 1796587200
DAY = 86400


def provider(pid, name, **more):
    return {"id": pid, "name": name, "type": "m3u", "xmltv_url": "http://%s.test/xmltv" % pid, **more}


def channel(cid, mode, station="", xmltv_id="", xmltv_provider="", pid="p1", stream="1"):
    return {"id": cid, "uuid": "uuid-%s" % cid, "name": "Chan %s" % cid, "enabled": True,
            "streams": [{"provider": pid, "stream_id": stream}],
            "guide": {"mode": mode, "station_id": station, "xmltv_id": xmltv_id, "xmltv_provider": xmltv_provider}}


def config(**more):
    cfg = {
        "server": {"base_url": "http://coax.test"},
        "providers": [
            provider("p1", "One"), provider("p2", "Two"),
            {"id": "fc", "name": "FastChannels", "type": "fastchannels", "enabled": True},
            provider("ev", "Events", groups=["Games"], event_groups={"Games": {"kind": "slots"}}),
        ],
        "channels": [
            channel(1, "xmltv", xmltv_id="own.1", xmltv_provider="p1"),
            channel(2, "gracenote", station="10001"),
            channel(3, "gracenote", pid="ev", stream="g1"),
            channel(4, "gracenote", station="99999"),
        ],
        "lineups": [{"id": "main", "name": "Main", "guide": "per-channel", "channels": [1, 2, 3, 4]}],
        "channels_dvr": {"url": "http://dvr.test:8089"},
    }
    cfg.update(more)
    return cfg


class SourcesTest(unittest.TestCase):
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
        index._last_url.clear()
        self.addCleanup(index._last_url.clear)
        self.catalog("fc", [{"stream_id": "f1", "name": "Src", "group": "X", "station_id": "10001", "tvg_id": "Src.42"}])
        self.catalog("ev", [{"stream_id": "g1", "name": "NFL Game Pass 01: Ravens at Bills", "group": "Games"}])

    def catalog(self, pid, streams):
        with open(os.path.join(self.cache, "catalog-%s.json" % pid), "w", encoding="utf-8") as f:
            json.dump({"groups": sorted({s["group"] for s in streams}), "streams": streams}, f)

    def index(self, source, ends, now=NOW, cid="c1"):
        w = index.Writer(source, now=now)
        w.channel(cid, {"name": "Chan"})
        w.program(cid, now, ends, "Show")
        w.commit()

    def row(self, out, pid):
        return next((r for r in out["own"] if r["id"] == pid), None)

    def test_counts_own_station_event_and_none(self):
        out = sources.summary(config(), now=NOW)
        self.assertEqual(self.row(out, "p1")["channels"], 1)
        self.assertEqual(out["fastchannels"], {"channels": 1})
        self.assertEqual(out["events"], 0)      # the slot channel (3) is in no output, so it is not counted
        self.assertEqual(out["xmltv_none"], 1)
        self.assertEqual(out["dvr"], {"configured": True, "stations": 2})
        self.assertEqual(out["lineups"], [{"id": "main", "name": "Main", "guide": "per-channel"}])

    def test_no_guide_depends_on_channels_dvr(self):
        self.assertEqual(sources.summary(config(), now=NOW)["no_guide"], 0)
        out = sources.summary(config(channels_dvr={"url": ""}), now=NOW)
        self.assertEqual((out["no_guide"], out["dvr"]["configured"], out["xmltv_none"]), (1, False, 1))

    def test_channel_in_two_lineups_counts_once_by_best(self):
        cfg = config()
        cfg["lineups"] = [{"id": "a", "name": "A", "guide": "per-channel", "channels": [1]},
                          {"id": "b", "name": "B", "guide": "gracenote", "channels": [1]}]
        out = sources.summary(cfg, now=NOW)
        self.assertEqual(self.row(out, "p1")["channels"], 1)
        self.assertEqual(out["xmltv_none"], 0)

    def test_fastchannels_hidden_when_switched_off(self):
        cfg = config()
        cfg["providers"][2]["enabled"] = False
        out = sources.summary(cfg, now=NOW)
        self.assertIsNone(out["fastchannels"])
        self.assertFalse([r for r in out["own"] if r["kind"] == "fastchannels"])

    def test_fastchannels_row_for_its_own_xmltv_channel(self):
        cfg = config()
        cfg["channels"].append(channel(5, "xmltv", xmltv_id="Other.7", xmltv_provider="fc", pid="fc", stream="f1"))
        cfg["lineups"][0]["channels"].append(5)
        with mock.patch.object(fastchannels, "load_state", return_value={"plain_guide": True}):
            row = self.row(sources.summary(cfg, now=NOW), "fc")
        self.assertEqual((row["kind"], row["channels"], row["native"]), ("fastchannels", 1, False))

    def test_shared_fastchannels_id_counts_by_each_channels_use(self):
        """Channel 5 has Src.42 as its own XMLTV id, channel 2 gets it for its station: one of each."""
        cfg = config()
        cfg["channels"].append(channel(5, "xmltv", xmltv_id="Src.42", xmltv_provider="fc", pid="fc", stream="f1"))
        cfg["lineups"][0]["channels"].append(5)
        with mock.patch.object(fastchannels, "load_state", return_value={"plain_guide": True}):
            out = sources.summary(cfg, now=NOW)
        self.assertEqual(self.row(out, "fc")["channels"], 1)
        self.assertEqual(out["fastchannels"], {"channels": 1})

    def test_switched_off_and_no_url_rows(self):
        cfg = config()
        cfg["providers"][0]["enabled"] = False
        cfg["channels"][0]["streams"].append({"provider": "p2", "stream_id": "9"})     # still listed on p2
        cfg["providers"][1]["xmltv_url"] = ""
        cfg["channels"].append(channel(5, "xmltv", xmltv_id="two.1", xmltv_provider="p2", pid="p2"))
        cfg["lineups"][0]["channels"].append(5)
        out = sources.summary(cfg, now=NOW)
        self.assertEqual(self.row(out, "p1")["error"], "switched off")
        self.assertEqual(self.row(out, "p2")["error"], "no XMLTV URL")
        # their channels have no working guide: counted as none, and as no guide (no station is sent for them)
        self.assertEqual((out["xmltv_none"], out["no_guide"]), (2, 2))
        self.assertEqual((self.row(out, "p1")["channels"], self.row(out, "p2")["channels"]), (1, 1))

    def test_unknown_source_counts_as_none(self):
        cfg = config()
        cfg["channels"].append(channel(5, "xmltv", xmltv_id="gone.1", xmltv_provider="gone", pid="p2"))
        cfg["lineups"][0]["channels"].append(5)
        out = sources.summary(cfg, now=NOW)
        self.assertEqual(self.row(out, "gone")["error"], "unknown source")
        self.assertEqual((out["xmltv_none"], out["no_guide"]), (2, 1))

    def test_fastchannels_off_channel_counts_as_none(self):
        cfg = config()
        cfg["providers"][2]["enabled"] = False
        cfg["channels"].append(channel(5, "xmltv", xmltv_id="Other.7", xmltv_provider="fc", pid="fc", stream="f1"))
        cfg["channels"][-1]["streams"].append({"provider": "p2", "stream_id": "9"})    # listed through p2
        cfg["lineups"][0]["channels"].append(5)
        out = sources.summary(cfg, now=NOW)
        self.assertEqual((out["xmltv_none"], out["no_guide"]), (3, 1))
        self.assertFalse([r for r in out["own"] if r["kind"] == "fastchannels"])

    def test_days_ahead_and_missing_index(self):
        cfg = config()
        cfg["channels"].append(channel(5, "xmltv", xmltv_id="two.1", xmltv_provider="p2", pid="p2"))
        cfg["lineups"][0]["channels"].append(5)
        self.index("xmltv-p1", NOW + int(2.5 * DAY), now=NOW, cid="own.1")
        out = sources.summary(cfg, now=NOW)
        p1, p2 = self.row(out, "p1"), self.row(out, "p2")
        self.assertEqual((p1["days_ahead"], p1["programs"], p1["read_at"]), (2.5, 1, NOW))
        self.assertEqual((p2["days_ahead"], p2["read_at"], p2["programs"]), (None, None, 0))

    def test_days_ahead_counts_only_the_ids_its_channels_use(self):
        w = index.Writer("xmltv-p1", now=NOW)
        w.channel("own.1", {"name": "Chan"})
        w.program("own.1", NOW, NOW + DAY, "Show")
        w.program("far.9", NOW, NOW + 30 * DAY, "Far off")     # a channel no listed channel uses
        w.commit()
        p1 = self.row(sources.summary(config(), now=NOW), "p1")
        self.assertEqual((p1["days_ahead"], p1["ended"]), (1.0, False))

    def test_used_feed_with_every_program_ended_warns(self):
        w = index.Writer("xmltv-p1", now=NOW)
        w.channel("own.1", {"name": "Chan"})
        w.program("own.1", NOW, NOW + DAY, "Show")
        w.program("far.9", NOW, NOW + 30 * DAY, "Far off")
        w.commit()
        p1 = self.row(sources.summary(config(), now=NOW + 2 * DAY), "p1")
        self.assertEqual((p1["days_ahead"], p1["ended"], p1["missing"]), (None, True, 1))
        cfg = config()
        cfg["channels"].append(channel(5, "xmltv", xmltv_id="two.1", xmltv_provider="p2", pid="p2"))
        cfg["lineups"][0]["channels"].append(5)
        self.assertFalse(self.row(sources.summary(cfg, now=NOW), "p2")["ended"])     # not read yet: no warning

    def test_channel_missing_from_its_feed_has_no_guide(self):
        self.index("xmltv-p1", NOW + DAY, cid="other.9")     # read, but without own.1
        out = sources.summary(config(), now=NOW)
        p1 = self.row(out, "p1")
        self.assertEqual((p1["channels"], p1["missing"]), (1, 1))
        self.assertEqual((out["xmltv_none"], out["no_guide"]), (2, 1))

    def test_channel_in_its_feed_has_its_guide(self):
        self.index("xmltv-p1", NOW + DAY, cid="own.1")
        out = sources.summary(config(), now=NOW)
        self.assertEqual(self.row(out, "p1")["missing"], 0)
        self.assertEqual((out["xmltv_none"], out["no_guide"]), (1, 0))

    def test_channel_whose_programs_ended_has_no_guide(self):
        self.index("xmltv-p1", NOW - 3600, now=NOW - DAY, cid="own.1")
        out = sources.summary(config(), now=NOW)
        self.assertEqual((self.row(out, "p1")["missing"], out["xmltv_none"]), (1, 2))

    def test_fastchannels_by_station_without_native_output(self):
        # FastChannels' plain guide leaves out its station channels: they get nothing by station, and its row shows
        # with the native-output note even though no channel names it for its own guide
        self.index("xmltv-fc", NOW + DAY, cid="Other.7")
        with mock.patch.object(fastchannels, "load_state", return_value={"plain_guide": True}):
            out = sources.summary(config(), now=NOW)
        self.assertEqual(out["fastchannels"], {"channels": 0})
        self.assertEqual(out["xmltv_none"], 2)
        fc = self.row(out, "fc")
        self.assertEqual((fc["channels"], fc["by_station"], fc["native"]), (0, 1, False))

    def test_fastchannels_by_station_in_its_feed(self):
        self.index("xmltv-fc", NOW + DAY, cid="Src.42")
        with mock.patch.object(fastchannels, "load_state", return_value={"plain_guide": False}):
            out = sources.summary(config(), now=NOW)
        self.assertEqual(out["fastchannels"], {"channels": 1})
        self.assertEqual(self.row(out, "fc")["by_station"], 1)

    def test_no_lineups(self):
        out = sources.summary({}, now=NOW)
        self.assertEqual(out["own"], [])
        self.assertEqual(out["lineups"], [])
        self.assertEqual((out["events"], out["no_guide"], out["xmltv_none"], out["dvr"]["stations"]), (0, 0, 0, 0))
        self.assertIsNone(out["fastchannels"])

    def test_switched_off_lineups_are_counted(self):
        cfg = config()
        cfg["lineups"].append({"id": "off", "name": "Off", "guide": "per-channel", "channels": [], "enabled": False})
        out = sources.summary(cfg, now=NOW)
        self.assertEqual(([lu["id"] for lu in out["lineups"]], out["lineups_off"]), (["main"], 1))
        cfg["lineups"][0]["enabled"] = False
        out = sources.summary(cfg, now=NOW)
        self.assertEqual((out["lineups"], out["lineups_off"]), ([], 2))
        self.assertEqual(sources.summary({}, now=NOW)["lineups_off"], 0)

    def test_standalone_source_row(self):
        cfg = config(xmltv_sources=[{"id": "x1", "name": "Free guide", "url": "http://x1.test/g.xml"}])
        cfg["channels"].append(channel(5, "xmltv", xmltv_id="a", xmltv_provider="x1", pid="p2"))
        cfg["lineups"][0]["channels"].append(5)
        row = self.row(sources.summary(cfg, now=NOW), "x1")
        self.assertEqual((row["kind"], row["name"], row["channels"]), ("standalone", "Free guide", 1))

    def test_a_plex_lineup_source_has_no_url_and_is_no_error(self):
        # Seen on a real Plex lineup source: read, 543 programs in the lineup, and the Guide tab said "no XMLTV URL"
        # and counted its channel as having no guide.
        cfg = config(xmltv_sources=[{"id": "x1", "name": "Plex guide", "url": "", "plex": {"lineup": "abc123"}}])
        cfg["channels"].append(channel(5, "xmltv", xmltv_id="c1", xmltv_provider="x1", pid="p2"))
        cfg["lineups"][0]["channels"].append(5)
        before = sources.summary(config(), now=NOW)["no_guide"]
        self.index("xmltv-x1", NOW + DAY)
        out = sources.summary(cfg, now=NOW)
        row = self.row(out, "x1")
        self.assertEqual((row["error"], row["channels"], row["missing"], row["days_ahead"]), ("", 1, 0, 1.0))
        self.assertFalse(row["changed"])
        self.assertEqual(out["no_guide"], before)      # channel 5 has its guide

    def build(self, pid, url, provider):
        """Index pid's feed the way the refresh does, which remembers the URL it was built from."""
        sink = index.provider_sink(pid, url, provider)
        sink.element(ET.fromstring('<channel id="a"><display-name>A</display-name></channel>'))
        sink.element(ET.fromstring('<programme channel="a" start="%s +0000" stop="%s +0000"><title>Show</title>'
                                   '</programme>' % (time.strftime("%Y%m%d%H%M%S", time.gmtime(NOW)),
                                                     time.strftime("%Y%m%d%H%M%S", time.gmtime(NOW + DAY)))))
        sink.commit()

    def test_source_whose_url_changed_updates_at_the_next_refresh(self):
        x1 = {"id": "x1", "name": "Free guide", "url": "http://x1.test/g.xml?token=abc"}
        cfg = config(xmltv_sources=[x1])
        cfg["channels"].append(channel(5, "xmltv", xmltv_id="a", xmltv_provider="x1", pid="p2"))
        cfg["lineups"][0]["channels"].append(5)
        self.assertFalse(self.row(sources.summary(cfg, now=NOW), "x1")["changed"])    # not built in this process
        # As xmltv.refresh hands a standalone source to the index: its whole URL, the query included, is the guide.
        self.build("x1", x1["url"], {"id": "x1", "name": "Free guide", "type": "m3u", "xmltv_url": x1["url"], "lines": []})
        self.assertFalse(self.row(sources.summary(cfg, now=NOW), "x1")["changed"])
        x1["url"] = "http://x1.test/other.xml"
        out = sources.summary(cfg, now=NOW)
        self.assertTrue(self.row(out, "x1")["changed"])
        self.assertNotIn("x1.test", json.dumps(out))       # only whether it changed, never the address
        self.build("p1", "http://p1.test/xmltv", config()["providers"][0])
        self.assertFalse(self.row(sources.summary(cfg, now=NOW), "p1")["changed"])

    def test_xtream_lines_with_their_own_servers_are_one_guide(self):
        """The refresh builds the address from whichever line is idle: another line's server is not a changed guide."""
        cfg = config()
        p1 = cfg["providers"][0] = {"id": "p1", "name": "One", "type": "xtream", "server": "http://panel.test", "lines": [
            {"id": "l1", "server": "http://a.test", "username": "u1", "password": "pw1"},
            {"id": "l2", "server": "http://b.test", "username": "u2", "password": "pw2"}]}
        with mock.patch.object(xtream, "BUSY_LINES", [lambda pid: {"l1"}]):
            self.build("p1", xmltv.provider_xmltv_url(p1), p1)       # built from the idle line, l2
            self.assertFalse(self.row(sources.summary(cfg, now=NOW), "p1")["changed"])
        self.assertFalse(self.row(sources.summary(cfg, now=NOW), "p1")["changed"])     # l1 now: the old code said changed
        p1["lines"][0]["server"] = p1["lines"][1]["server"] = "http://c.test"
        self.assertTrue(self.row(sources.summary(cfg, now=NOW), "p1")["changed"])

    def test_names_never_carry_logins(self):
        cfg = config()
        cfg["providers"][0]["name"] = "http://host.test/someuser/somepass/x"
        cfg["providers"][0]["lines"] = [{"id": "l1", "username": "someuser", "password": "somepass"}]
        out = sources.summary(cfg, now=NOW)
        self.assertEqual(self.row(out, "p1")["name"], guide.Logins(cfg).text(cfg["providers"][0]["name"]) or "p1")
        self.assertNotIn("somepass", json.dumps(out))


if __name__ == "__main__":
    unittest.main()
