"""Tests for app.guide.xmltv and app.guide.output (fixture files, no network)."""

import errno
import gzip
import json
import os
import shutil
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from app import guide, xcapi
from app.guide import output, xmltv

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "guide")
ORIGINAL_PROVIDER_XMLTV_URL = xmltv.provider_xmltv_url


def make_config():
    return {
        "version": 1,
        "server": {"port": 7780, "base_url": "http://192.168.1.50:7780/"},
        "providers": [
            {"id": "p1", "name": "One", "type": "xtream", "xmltv_url": "http://p1.test/xmltv",
             "user_agent": "UA1"},
            {"id": "p2", "name": "Two", "type": "m3u", "xmltv_url": "http://p2.test/xmltv.gz"},
        ],
        "channels": [
            {"id": 1, "uuid": "uuid-1", "number": "101", "name": 'CNN "Live"', "group": "News",
             "logo": "http://logo/cnn.png", "enabled": True,
             "streams": [{"provider": "p1", "stream_id": "1"}],
             "guide": {"mode": "xmltv", "station_id": "10142", "xmltv_id": "cnn.us",
                       "xmltv_provider": "p1"}},
            {"id": 2, "uuid": "uuid-2", "number": "102", "name": "ESPN", "group": "Sports",
             "logo": "", "enabled": True,
             "streams": [{"provider": "p1", "stream_id": "2"}],
             "guide": {"mode": "both", "station_id": "10179", "xmltv_id": "espn.us",
                       "xmltv_provider": ""}},
            {"id": 3, "uuid": "uuid-3", "number": "103", "name": "Disabled", "enabled": False,
             "streams": [{"provider": "p1", "stream_id": "3"}],
             "guide": {"mode": "xmltv", "xmltv_id": "unused.us", "xmltv_provider": "p1"}},
            {"id": 4, "uuid": "uuid-4", "number": "104", "name": "BBC One", "group": "UK",
             "enabled": True, "streams": [{"provider": "p2", "stream_id": "x"}],
             "guide": {"mode": "gracenote", "station_id": "50000", "xmltv_id": "bbc1.uk",
                       "xmltv_provider": "p2"}},
            {"id": 5, "uuid": "uuid-5", "number": "105", "name": "BBC One Copy", "group": "UK",
             "enabled": True, "streams": [{"provider": "p2", "stream_id": "x"}],
             "guide": {"mode": "xmltv", "station_id": "", "xmltv_id": "bbc1.uk",
                       "xmltv_provider": "p2"}},
        ],
        "lineups": [
            {"id": "main", "name": "Main", "channels": [2, 1, 3, 4]},
            {"id": "uk", "name": "UK", "channels": [5]},
        ],
    }


class FakeDownloads:
    """Serves fixture files for provider URLs; a URL mapped to an exception raises it."""

    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def __call__(self, url, dest_path, user_agent="", provider=None):
        # provider is recorded so a test can assert the guide followed that provider's egress path
        self.calls.append((url, user_agent))
        self.providers = getattr(self, "providers", [])
        self.providers.append((provider or {}).get("id"))
        source = self.mapping[url]
        if isinstance(source, Exception):
            raise source
        if isinstance(source, bytes):
            with open(dest_path, "wb") as f:
                f.write(source)
            return
        shutil.copyfile(source, dest_path)


def gzipped(path):
    with open(path, "rb") as f:
        return gzip.compress(f.read())


class XmltvTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(guide, "CACHE_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Isolate from app.providers: use the configured xmltv_url.
        patcher = mock.patch.object(xmltv, "provider_xmltv_url", lambda p: p.get("xmltv_url", ""))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_refresh(self, mapping, config=None):
        fake = FakeDownloads(mapping)
        with mock.patch.object(xmltv, "download", fake):
            summary = xmltv.refresh(config or make_config())
        return summary, fake

    def default_mapping(self):
        return {"http://p1.test/xmltv": os.path.join(FIXTURES, "provider1.xml"),
                "http://p2.test/xmltv.gz": gzipped(os.path.join(FIXTURES, "provider2.xml"))}

    def leftovers(self):
        return [n for n in os.listdir(self.tmp.name) if n.startswith(".tmp")]


class TvOnlyGuideTests(XmltvTestBase):
    def setUp(self):
        super().setUp()
        self.cfg = make_config()
        self.cfg["providers"][0]["tv_only_groups"] = ["Restricted"]
        self.cfg["lineups"].append({"id": "tv", "channels": [2], "number_lineup": "X1"})
        for path, value in (
                ("app.providers.catalog.find_stream", {"group": "Restricted"}),
                ("app.guide.gracenote.cached_matcher", None),
                ("app.guide.gracenote.lineup_numbers", {"stations": {"10142": "103", "10179": "205"}})):
            patcher = mock.patch(path, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def check_ids(self, lineup, expected):
        if lineup == "xc":
            chunks = []
            xcapi.write_xmltv(self.cfg, chunks.append)
            root = ET.fromstring(b"".join(chunks))
        else:
            root = ET.parse(xmltv.guide_path(lineup)).getroot()
        self.assertEqual({ch.get("id") for ch in root.findall("channel")}, expected)
        self.assertEqual({p.get("channel") for p in root.findall("programme")}, expected)

    def test_refresh_and_event_rewrite_keep_only_eligible_channels_and_games(self):
        game = {"game_number": 6000, "name": "Game", "game": {"start": 2000000000, "end": 2000003600}}
        with mock.patch("app.sports.channels.channels", return_value=[game]):
            summary, _ = self.run_refresh(self.default_mapping(), self.cfg)
            self.assertTrue(all(row["ok"] for row in summary["lineups"].values()), summary)
            self.check_ids("main", {"coax-game-6000"})
            self.check_ids("tv", {"coax-2", "coax-game-6000"})
            self.check_ids("xc", {"coax-2", "coax-5", "coax-game-6000"})
            self.assertEqual(xmltv.build_plan(self.cfg)[1]["main"], set())
            self.cfg["lineups"][-1]["number_lineup"] = ""
            self.assertTrue(xmltv.refresh_events(self.cfg)["lineups"]["tv"]["ok"])
            self.check_ids("tv", {"coax-game-6000"})
            self.check_ids("xc", {"coax-5", "coax-game-6000"})

    def test_fills_respect_the_same_lineup_rule_as_provider_programs(self):
        self.cfg["lineups"][-1]["channels"] = [1, 2]
        for ch in self.cfg["channels"][:2]:
            ch["guide"].update(mode="gracenote", xmltv_id="")
        self.cfg["channels"][1]["guide"]["plex_key"] = "espn"
        self.cfg["plex_guide"] = {"enabled": True}
        with mock.patch.object(output, "tv_only_exclusions", wraps=output.tv_only_exclusions) as exclusions, \
                mock.patch.object(xmltv, "_match_plex"), mock.patch.object(xmltv, "_fill_zap2it"), \
                mock.patch("app.guide.zap2it.lineups", return_value=["X1"]), \
                mock.patch("app.guide.zap2it.listings", return_value={"10142": [{}]}), \
                mock.patch("app.guide.zap2it.programme_xml", return_value=ET.Element("programme")), \
                mock.patch("app.guide.plexjob.load", return_value={}), \
                mock.patch("app.guide.plexguide.listings", return_value=({"espn": [{}]}, [])), \
                mock.patch("app.guide.plexguide.programme_xml", return_value=ET.Element("programme")):
            self.run_refresh(self.default_mapping(), self.cfg)
        self.assertEqual(exclusions.call_count, len(self.cfg["lineups"]))
        self.check_ids("tv", {"coax-1", "coax-2"})
        self.check_ids("main", set())


class RefreshTests(XmltvTestBase):
    def test_filters_and_renames(self):
        summary, fake = self.run_refresh(self.default_mapping())
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)
        self.assertIn(("http://p1.test/xmltv", "TiviMate/5.1.6 (Android 12)"), fake.calls)
        tree = ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml"))
        root = tree.getroot()
        self.assertEqual(root.tag, "tv")
        channel_ids = sorted(c.get("id") for c in root.findall("channel"))
        # Channel 4 is gracenote-only, channel 3 is disabled: neither is included.
        self.assertEqual(channel_ids, ["coax-1", "coax-2"])
        programmes = {p.get("channel"): p for p in root.findall("programme")}
        self.assertEqual(sorted(programmes), ["coax-1", "coax-2"])
        self.assertEqual(programmes["coax-1"].findtext("desc"), "News <live>")
        names = [n.text for n in root.find("channel[@id='coax-2']").findall("display-name")]
        self.assertEqual(names, ["ESPN & More"])
        self.assertEqual(self.leftovers(), [])

    def test_station_channel_takes_fastchannels_programs(self):
        """A channel whose guide is its Gracenote station gets FastChannels' programs for that station in the file; a
        channel whose guide is an XMLTV id keeps the provider's."""
        from app.providers import catalog
        patcher = mock.patch.object(catalog, "DATA_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.makedirs(os.path.join(self.tmp.name, "cache"), exist_ok=True)
        with open(os.path.join(self.tmp.name, "cache", "catalog-fc.json"), "w", encoding="utf-8") as f:
            json.dump({"groups": ["Fubo"], "streams": [
                {"stream_id": "7", "name": "BBC One", "group": "Fubo", "tvg_id": "fubo.7", "station_id": "50000"},
                {"stream_id": "8", "name": "CNN", "group": "Fubo", "tvg_id": "fubo.8", "station_id": "10142"}]}, f)
        config = make_config()
        config["providers"].append({"id": "fc", "name": "FastChannels", "type": "fastchannels",
                                    "xmltv_url": "http://fc.test/native.xml"})
        mapping = dict(self.default_mapping(), **{"http://fc.test/native.xml": (
            b'<tv><channel id="fubo.7"><display-name>BBC One</display-name></channel>'
            b'<programme channel="fubo.7" start="20991231000000 +0000" stop="20991231010000 +0000">'
            b'<title>Raccoon Hour</title></programme>'
            b'<programme channel="fubo.8" start="20991231000000 +0000" stop="20991231010000 +0000">'
            b'<title>Not this one</title></programme></tv>')})
        self.assertEqual(xmltv.build_plan(config)[0]["fc"], {"fubo.7": [4]})
        summary, _ = self.run_refresh(mapping, config)
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)
        root = ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml")).getroot()
        titles = {p.get("channel"): p.findtext("title") for p in root.findall("programme")}
        self.assertEqual(titles["coax-4"], "Raccoon Hour")
        self.assertNotEqual(titles["coax-1"], "Not this one")
        # FastChannels down: the lineup is still rebuilt from its own providers, only without FastChannels' programs.
        mapping["http://fc.test/native.xml"] = OSError("connection refused")
        summary, _ = self.run_refresh(mapping, config)
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)
        root = ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml")).getroot()
        channels = {p.get("channel") for p in root.findall("programme")}
        self.assertIn("coax-1", channels)
        self.assertNotIn("coax-4", channels)
        self.assertEqual(xmltv.build_plan(config)[1]["main"], {"p1"})
        # Its file breaks off halfway: the programs read so far are not published, and the lineup is still rebuilt
        # from the providers it depends on (a new program from p1 arrives).
        mapping["http://fc.test/native.xml"] = (
            b'<tv><programme channel="fubo.7" start="20991231000000 +0000" stop="20991231010000 +0000">'
            b'<title>Half</title></programme><programme channel="fubo.7" start=')
        with open(mapping["http://p1.test/xmltv"], "rb") as f:
            mapping["http://p1.test/xmltv"] = f.read().replace(
                b"</tv>", b'<programme channel="cnn.us" start="20991230000000 +0000" stop="20991230010000 +0000">'
                          b'<title>NEW DAY</title></programme></tv>')
        summary, _ = self.run_refresh(mapping, config)
        self.assertFalse(summary["providers"]["fc"]["ok"], summary)
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)
        with open(os.path.join(self.tmp.name, "xmltv-main.xml"), "rb") as f:
            body = f.read()
        self.assertIn(b"NEW DAY", body)
        self.assertNotIn(b"Half", body)
        self.assertEqual(self.leftovers(), [])
        # A source the lineup depends on breaking off halfway still keeps the lineup's old file.
        mapping["http://p1.test/xmltv"] = (
            b'<tv><programme channel="cnn.us" start="20991231000000 +0000" stop="20991231010000 +0000">'
            b'<title>Half</title></programme><programme channel="cnn.us" start=')
        summary, _ = self.run_refresh(mapping, config)
        self.assertFalse(summary["lineups"]["main"]["ok"], summary)
        with open(os.path.join(self.tmp.name, "xmltv-main.xml"), "rb") as f:
            self.assertEqual(f.read(), body)
        self.assertEqual(self.leftovers(), [])

    def fc_catalog(self, streams):
        """Point the catalog at a temp folder holding FastChannels provider fc's streams; returns make_config plus fc."""
        from app.providers import catalog
        patcher = mock.patch.object(catalog, "DATA_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.makedirs(os.path.join(self.tmp.name, "cache"), exist_ok=True)
        with open(os.path.join(self.tmp.name, "cache", "catalog-fc.json"), "w", encoding="utf-8") as f:
            json.dump({"groups": ["Fubo"], "streams": streams}, f)
        config = make_config()
        config["providers"].append({"id": "fc", "name": "FastChannels", "type": "fastchannels",
                                    "xmltv_url": "http://fc.test/native.xml"})
        return config

    def test_empty_station_uses_only_its_own_dvr_gracenote_airings(self):
        from app.guide import dvrguide
        cfg = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "tvg_id": "fubo.7", "station_id": "50000"}])
        cfg["channels"][3]["guide"].pop("xmltv_id")
        cfg["channels_dvr"] = {"url": "http://dvr.test"}
        now = int(time.time())

        def call(config, method, path, timeout):
            if path == "/devices":
                return [{"DeviceID": key, "Channels": [{"ID": "1", "Station": station, "GuideName": "BBC One"}]}
                        for key, station in (("a", "50000"), ("b", "50000"), ("c", "50001"))]
            if not path.startswith("/devices/"):
                return []
            key = path.split("/")[2]
            airings = [
                {"Time": now - 100, "Duration": 1000, "Title": "A & B" if key != "c" else "Other",
                 "Source": "tms", "ProgramID": "EP123", "EpisodeTitle": "Part <1>", "Summary": "This & that",
                 "Genres": ["Drama", "News"], "Image": "https://example.test/poster.png",
                 "SeasonNumber": 3, "EpisodeNumber": 7},
                {"Time": now + 900, "Duration": 900, "Title": "From XMLTV", "Source": "xmltv"}]
            if key == "b":
                airings.append({"Time": now + 1800, "Duration": 900, "Title": "Movie", "ProgramID": "MV456",
                                "Source": "tms"})
            return [{"Channel": {"ChannelID": "1"}, "Airings": airings}]

        dvrguide.read(cfg, call=call, now=now)
        mapping = self.default_mapping()

        def titles(body):
            mapping["http://fc.test/native.xml"] = b"<tv>" + body + b"</tv>"
            summary, _ = self.run_refresh(mapping, cfg)
            self.assertTrue(summary["lineups"]["main"]["ok"], summary)
            root = ET.parse(xmltv.guide_path("main"))
            return [p.findtext("title") for p in root.findall("programme[@channel='coax-4']")]

        empty = b'<channel id="fubo.7"><display-name>BBC One</display-name></channel>'
        self.assertEqual(titles(empty), ["A & B", "Movie"])
        movie = ET.parse(xmltv.guide_path("main")).find("programme[title='Movie']")
        self.assertEqual(movie.findtext("episode-num[@system='dd_progid']"), "MV456")
        programme = ET.parse(xmltv.guide_path("main")).find("programme[@channel='coax-4']")
        self.assertEqual(programme.get("start"), time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(now - 100)))
        self.assertEqual(programme.get("stop"), time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(now + 900)))
        self.assertEqual(programme.find("icon").get("src"), "https://example.test/poster.png")
        self.assertEqual(programme.findtext("episode-num[@system='dd_progid']"), "EP123")
        self.assertEqual(programme.findtext("episode-num[@system='xmltv_ns']"), "2.6.")
        self.assertEqual(programme.findtext("episode-num[@system='onscreen']"), "S03E07")
        self.assertEqual(programme.findtext("sub-title"), "Part <1>")
        self.assertEqual(programme.findtext("desc"), "This & that")
        self.assertEqual([e.text for e in programme.findall("category")], ["Drama", "News"])
        # A failed bonus feed withdraws the declaration until the feed returns.
        self.assertEqual(titles(b'<channel id="fubo.7"/> <broken>'), [])
        self.assertIsNone(ET.parse(xmltv.guide_path("main")).find("channel[@id='coax-4']"))
        self.assertEqual(titles(empty), ["A & B", "Movie"])
        self.assertEqual(titles(empty + b'<programme channel="fubo.7"><title>Own</title></programme>'), ["Own"])
        self.assertEqual(titles(b'<channel id="other"/>'), [])
        cfg["channels_dvr"]["url"] = "http://other.test"
        self.assertEqual(titles(empty), [])

    def test_disabled_dvr_channel_cannot_fill_an_empty_station(self):
        from app.guide import dvrguide, index
        cfg = make_config()
        cfg["channels_dvr"] = {"url": "http://dvr.test"}
        now = int(time.time())
        with index.Writer("dvr", origin=dvrguide._origin(cfg)) as out:
            out.channel("a", {"station": "50000", "enabled": False})
            out.program("a", now, now + 900, "Hidden", program_id="EP123")
            out.commit()
        self.assertEqual(dvrguide.schedules_for_xmltv(cfg, {"50000"}), {})

    def test_late_dvr_index_requests_one_full_xmltv_refresh(self):
        from app.guide import dvrguide, index
        cfg = make_config()
        cfg["channels_dvr"] = {"url": "http://dvr.test"}
        writer = xmltv._LineupWriter(self.tmp.name, "main")
        self.addCleanup(writer.discard)
        xmltv._add_channel(writer, 4, cfg["channels"][3])
        store = mock.Mock()
        store.get.return_value = cfg
        timer = dvrguide.Timer(store, read=mock.Mock(side_effect=[0, 10, 10, 10, 10]))
        now = int(time.time())

        def refresh():
            with dvrguide.xmltv_publication(cfg, {"main"}) as waiting:
                waiting.update(xmltv._fill_empty_stations(cfg, {"main": writer}))

        def publish(origin, station):
            with index.Writer("dvr", origin=origin) as out:
                out.channel("a", {"station": station, "enabled": True})
                out.program("a", now, now + 900, "Show", program_id="EP123")
                out.commit()

        with mock.patch.object(dvrguide, "_fill_pending", None), mock.patch.object(timer, "_due", return_value=True), \
                mock.patch("app.providers.scheduler.request_guide") as ask:
            refresh()
            timer._guide()
            publish("wrong", "50000")
            refresh()
            timer._guide()
            publish(dvrguide._origin(cfg), "50001")
            refresh()
            timer._guide()
            self.assertEqual(writer.programme_count, 0)
            ask.assert_not_called()
            publish(dvrguide._origin(cfg), "50000")
            timer._guide()
            timer._guide()
            ask.assert_called_once_with()
            refresh()
            self.assertEqual(writer.programme_count, 1)

    def test_removed_lineup_stops_waiting_for_its_station(self):
        from app.guide import dvrguide
        cfg = make_config()
        cfg["channels_dvr"] = {"url": "http://dvr.test"}
        with mock.patch.object(dvrguide, "_fill_pending", None), \
                mock.patch.object(dvrguide, "_station_schedules", return_value={"50000": [1]}), \
                mock.patch("app.providers.scheduler.request_guide") as ask:
            with dvrguide.xmltv_publication(cfg, {"main", "gone"}) as waiting:
                waiting["gone"] = {"50000"}
            with dvrguide.xmltv_publication(cfg, {"main"}):
                pass
            dvrguide._resume_xmltv(cfg)
            ask.assert_not_called()

    def test_waiting_station_before_setup_and_after_dvr_change(self):
        from app.guide import dvrguide, index
        cfg = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "tvg_id": "fubo.7", "station_id": "50000"}])
        cfg["channels"][3]["guide"].pop("xmltv_id")
        cfg.pop("channels_dvr", None)
        mapping = self.default_mapping()
        mapping["http://fc.test/native.xml"] = b'<tv><channel id="fubo.7"/></tv>'
        now = int(time.time())
        with mock.patch.object(dvrguide, "_fill_pending", None), \
                mock.patch("app.providers.scheduler.request_guide") as ask:
            with mock.patch.object(index, "open_reader", wraps=index.open_reader) as opened:
                self.assertTrue(self.run_refresh(mapping, cfg)[0]["lineups"]["main"]["ok"])
                self.assertNotIn(mock.call("dvr"), opened.call_args_list)
            for n, host in enumerate(("first", "second", "third"), 1):
                cfg["channels_dvr"] = {"url": f"http://{host}.test"}
                if n == 3:
                    failed = mapping | {"http://p1.test/xmltv": OSError("offline")}
                    self.assertFalse(self.run_refresh(failed, cfg)[0]["lineups"]["main"]["ok"])
                dvrguide._resume_xmltv(cfg)  # no index or only the previous server's copy
                self.assertEqual(ask.call_count, n - 1)
                with index.Writer("dvr", origin=dvrguide._origin(cfg)) as out:
                    out.channel("a", {"station": "50000", "enabled": True})
                    out.program("a", now, now + 900, "Show", program_id="EP123")
                    out.commit()
                dvrguide._resume_xmltv(cfg)
                self.assertEqual(ask.call_count, n)

    def test_failed_provider_keeps_waiting_station_until_guide_is_published(self):
        from app.guide import dvrguide, index
        cfg = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "tvg_id": "fubo.7", "station_id": "50000"}])
        cfg["channels"][3]["guide"].pop("xmltv_id")
        cfg["channels_dvr"] = {"url": "http://dvr.test"}
        cfg["lineups"][1]["channels"].append(4)  # same station, independent of p1
        mapping = self.default_mapping()
        mapping["http://fc.test/native.xml"] = b'<tv><channel id="fubo.7"/></tv>'
        now = int(time.time())
        with mock.patch.object(dvrguide, "_fill_pending", None), \
                mock.patch("app.providers.scheduler.request_guide") as ask:
            # The first lookup fails before either lineup has ever registered its empty station.
            with mock.patch.object(dvrguide, "schedules_for_xmltv", side_effect=OSError("lookup failed")):
                self.assertTrue(self.run_refresh(mapping, cfg)[0]["lineups"]["main"]["ok"])
            with index.Writer("dvr", origin=dvrguide._origin(cfg)) as out:
                out.channel("a", {"station": "50000", "enabled": True})
                out.program("a", now, now + 900, "Show", program_id="EP123")
                out.commit()
            dvrguide._resume_xmltv(cfg)
            ask.assert_called_once_with()
            failed = mapping | {"http://p1.test/xmltv": OSError("offline")}
            results = self.run_refresh(failed, cfg)[0]["lineups"]
            self.assertFalse(results["main"]["ok"])
            self.assertTrue(results["uk"]["ok"])
            self.assertEqual(ET.parse(xmltv.guide_path("uk")).findtext("programme[@channel='coax-4']/title"), "Show")
            dvrguide._resume_xmltv(cfg)
            self.assertEqual(ask.call_count, 2)
            with mock.patch.object(xmltv._LineupWriter, "finish", side_effect=OSError("disk full")):
                self.assertFalse(self.run_refresh(mapping, cfg)[0]["lineups"]["main"]["ok"])
            dvrguide._resume_xmltv(cfg)
            self.assertEqual(ask.call_count, 3)
            with mock.patch.object(dvrguide, "schedules_for_xmltv", side_effect=OSError("lookup failed")):
                self.assertTrue(self.run_refresh(mapping, cfg)[0]["lineups"]["main"]["ok"])
            dvrguide._resume_xmltv(cfg)
            self.assertEqual(ask.call_count, 4)
            fill = xmltv._fill_empty_stations

            def fail_during_selection(config, writers):
                with mock.patch.object(xmltv, "_is_event_channel", side_effect=OSError("selection failed")):
                    return fill(config, writers)

            with mock.patch.object(xmltv, "_fill_empty_stations", side_effect=fail_during_selection):
                self.assertTrue(self.run_refresh(mapping, cfg)[0]["lineups"]["main"]["ok"])
            dvrguide._resume_xmltv(cfg)
            self.assertEqual(ask.call_count, 5)
            self.assertTrue(self.run_refresh(mapping, cfg)[0]["lineups"]["main"]["ok"])
            root = ET.parse(xmltv.guide_path("main"))
            self.assertEqual(root.findtext("programme[@channel='coax-4']/title"), "Show")
            dvrguide._resume_xmltv(cfg)
            self.assertEqual(ask.call_count, 5)

    def test_waiting_stations_trigger_only_when_their_own_airings_arrive(self):
        from app.guide import dvrguide
        cfg = {"channels_dvr": {"url": "http://dvr.test"}}
        available = {"a"}
        with mock.patch.object(dvrguide, "_fill_pending", None), \
                mock.patch.object(dvrguide, "_station_schedules",
                                  side_effect=lambda origin, wanted: {k: [1] for k in available & wanted
                                                                      if origin == dvrguide._origin(cfg)}), \
                mock.patch("app.providers.scheduler.request_guide") as ask:
            with dvrguide.xmltv_publication(cfg, {"main"}) as waiting:
                waiting["main"] = {"b", "c"}
            available.add("other")
            dvrguide._resume_xmltv(cfg)
            ask.assert_not_called()
            available.add("b")
            dvrguide._resume_xmltv({"channels_dvr": {"url": "http://other.test"}})
            ask.assert_not_called()
            dvrguide._resume_xmltv(cfg)
            dvrguide._resume_xmltv(cfg)
            ask.assert_called_once_with()
            available.add("c")
            dvrguide._resume_xmltv(cfg)
            self.assertEqual(ask.call_count, 2)

    def test_dvr_fill_respects_exclusions_before_reading_the_index(self):
        from app.guide import index
        cfg = make_config()
        cfg["channels_dvr"] = {"url": "http://dvr.test"}
        ch = cfg["channels"][3]
        writer = xmltv._LineupWriter(self.tmp.name, "main")
        self.addCleanup(writer.discard)
        writer.listed.add(ch["id"])
        for reason in ("disabled", "excluded", "event", "no station", "xmltv", "covered"):
            with self.subTest(reason=reason), mock.patch.object(index, "open_reader") as read:
                ch["enabled"] = reason != "disabled"
                ch["guide"] = {"mode": "xmltv" if reason == "xmltv" else "gracenote",
                               "station_id": "" if reason == "no station" else "50000"}
                writer.tv_excluded = {str(ch["id"])} if reason == "excluded" else set()
                writer.covered = {ch["id"]} if reason == "covered" else set()
                with mock.patch.object(xmltv, "_is_event_channel", return_value=reason == "event"):
                    xmltv._fill_empty_stations(cfg, {"main": writer})
                read.assert_not_called()
                self.assertEqual(writer.programme_count, 0)

    def test_failed_checkpoint_stops_further_writes_only_for_the_damaged_lineup(self):
        from app.guide import dvrguide, index
        cfg = make_config()
        cfg["channels_dvr"] = {"url": "http://dvr.test"}
        cfg["channels"][4]["guide"] = {"mode": "gracenote", "station_id": "50001"}
        now = int(time.time())
        with index.Writer("dvr", origin=dvrguide._origin(cfg)) as out:
            for key in ("50000", "50001"):
                out.channel(key, {"station": key, "enabled": True})
                out.program(key, now, now + 900, "Show", program_id="EP" + key)
            out.commit()
        writers = {}
        for name in ("main", "uk"):
            writer = writers[name] = xmltv._LineupWriter(self.tmp.name, name)
            self.addCleanup(writer.discard)
            for cid in (4, 5):
                xmltv._add_channel(writer, cid, cfg["channels"][cid - 1])
        main = writers["main"]
        with mock.patch.object(main.programmes, "tell", side_effect=OSError("flush failed")) as tell, \
                mock.patch.object(main.programmes, "write") as write, self.assertLogs(xmltv.log, level="WARNING"):
            xmltv._fill_empty_stations(cfg, writers)
            tell.assert_called_once_with()
            write.assert_not_called()
        stage = xmltv._LineupWriter(self.tmp.name, "main")
        self.addCleanup(stage.discard)
        stage.stage_fragment("new", 1, programme=False)
        mark = main.checkpoint()
        with self.assertRaises(xmltv._DamagedFragment) as caught:
            main.absorb(stage)
        self.assertIn("lineup", xmltv._write_error(caught.exception))
        self.assertEqual(main.checkpoint(), mark)
        with self.assertRaises(xmltv._DamagedFragment):
            main.finish(xmltv.guide_path("main"))
        self.assertFalse(os.path.exists(xmltv.guide_path("main")))
        writers["uk"].finish(xmltv.guide_path("uk"))
        self.assertEqual(len(ET.parse(xmltv.guide_path("uk")).findall("programme")), 2)

    def test_fragment_creation_failure_cleans_the_pair_and_isolates_the_lineup(self):
        cfg = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "tvg_id": "fubo.7", "station_id": "50000"}])
        cfg["channels"][3]["guide"].pop("xmltv_id")
        cfg["lineups"][1]["channels"].append(1)
        mapping = self.default_mapping()
        mapping["http://fc.test/native.xml"] = b'<tv><channel id="fubo.7"/></tv>'
        writer = xmltv._LineupWriter
        create = tempfile.NamedTemporaryFile

        def fail_programmes(**kwargs):
            if kwargs["prefix"] == ".tmp-pr-":
                raise OSError(errno.ENOSPC, "private path")
            return create(**kwargs)

        def start(folder, lineup, *args):
            if lineup == "main" and next(openings) == fail:
                with mock.patch.object(tempfile, "NamedTemporaryFile", fail_programmes):
                    return writer(folder, lineup, *args)
            return writer(folder, lineup, *args)

        for fail in ("destination", "required", "bonus"):
            # Main needs p1 and also takes optional stations from the last source.
            openings = iter(("destination", "required", "bonus"))
            with self.subTest(fail=fail):
                with mock.patch.object(xmltv, "_LineupWriter", start), self.assertLogs(xmltv.log, "WARNING") as logs:
                    summary, _ = self.run_refresh(mapping, cfg)
                context = {"destination": "create guide fragments", "required": "could not stage p1",
                           "bonus": "stage provider fc"}
                self.assert_disk_full_warning(logs, context[fail])
                result = summary["lineups"]["main"]
                self.assertEqual(result["ok"], fail == "bonus")
                if fail != "bonus":
                    self.assertIn(os.strerror(errno.ENOSPC), result["error"])
                if fail == "destination":
                    self.assertIn("create guide fragments", result["error"])
                if fail == "required":
                    self.assertIn("stage p1", result["error"])
                    self.assertNotIn("copy", result["error"])
                self.assertNotIn("private path", str(summary))
                self.assertTrue(summary["lineups"]["uk"]["ok"])
                self.assertTrue(all(p["ok"] for p in summary["providers"].values()))
                self.assertIsNotNone(ET.parse(xmltv.guide_path("uk")).find("programme[@channel='coax-1']"))
                self.assertEqual(self.leftovers(), [])

    def test_lineup_write_failures_keep_old_guide_and_hide_private_paths(self):
        path = xmltv.guide_path("main")
        finish, games = xmltv._LineupWriter.finish, xmltv._add_games

        def publish(writer, final_path):
            if writer.lineup_id != "main":
                return finish(writer, final_path)
            fragment = getattr(writer, part)
            close = fragment.close

            def failed_flush():
                close()
                raise error

            with mock.patch.object(fragment, "close", side_effect=failed_flush):
                return finish(writer, final_path)

        def add_events(config, lineup_id, writer, guide):
            if lineup_id == "main":
                raise error
            return events(config, lineup_id, writer, guide)

        events = xmltv._add_events

        def add_games(config, lineup_id, writer, **kwargs):
            if lineup_id == "main":
                raise error
            return games(config, lineup_id, writer, **kwargs)

        for part in ("channels", "programmes", "games", "events", "full events"):
            with self.subTest(part=part):
                self.run_refresh(self.default_mapping())
                with open(path, "rb") as previous:
                    before = previous.read()
                error = OSError(errno.ENOSPC, "private message", "/private/path")
                patch = (mock.patch.object(xmltv._LineupWriter, "finish", publish) if part in ("channels", "programmes")
                         else mock.patch.object(xmltv, "_add_games", add_games))
                if part == "full events":
                    patch = mock.patch.object(xmltv, "_add_events", add_events)
                with patch, self.assertLogs(xmltv.log, "WARNING") as logs:
                    if part == "events":
                        summary = xmltv.refresh_events(make_config())
                    else:
                        summary, _ = self.run_refresh(self.default_mapping())
                message = summary["lineups"]["main"]["error"]
                action = {"games": "add games", "events": "rewrite events", "full events": "add events"}
                self.assertIn(action.get(part, "publish XMLTV"), message)
                self.assertIn(os.strerror(errno.ENOSPC), message)
                self.assertNotIn("private", message)
                self.assertFalse(summary["lineups"]["main"]["ok"])
                self.assertTrue(summary["lineups"]["uk"]["ok"])
                self.assertNotIn("private", str(logs.output))
                self.assertIn("app.guide.xmltv.", str(logs.output))
                self.assertTrue(any(os.strerror(errno.ENOSPC) in line and "main" in line for line in logs.output))
                with open(path, "rb") as previous:
                    self.assertEqual(previous.read(), before)
                self.assertEqual(self.leftovers(), [])

    def assert_disk_full_warning(self, logs, context):
        self.assertTrue(any(context in line and os.strerror(errno.ENOSPC) in line for line in logs.output),
                        logs.output)
        self.assertNotIn("private path", str(logs.output))

    def test_staging_close_failure_is_not_a_copy_failure(self):
        cfg = make_config()
        cfg["lineups"][1]["channels"].append(1)
        absorb = xmltv._LineupWriter.absorb

        def fail(writer, stage):
            if writer.lineup_id != "main":
                return absorb(writer, stage)
            file = getattr(stage, part)
            close = file.close

            def flush():
                close()
                raise OSError(errno.ENOSPC, "private path")

            with mock.patch.object(file, "close", side_effect=flush):
                return absorb(writer, stage)

        for part in ("channels", "programmes"):
            with self.subTest(part=part):
                with open(xmltv.guide_path("main"), "w") as f:
                    f.write("<tv/>")
                with mock.patch.object(xmltv._LineupWriter, "absorb", fail), self.assertLogs(xmltv.log) as logs:
                    summary, _ = self.run_refresh(self.default_mapping(), cfg)
                self.assert_disk_full_warning(logs, "could not stage p1")
                error = summary["lineups"]["main"]["error"]
                self.assertIn("stage p1", error)
                self.assertIn(os.strerror(errno.ENOSPC), error)
                self.assertNotIn("copy", error)
                self.assertTrue(summary["lineups"]["uk"]["ok"])
                self.assertIsNone(ET.parse(xmltv.guide_path("main")).find("channel"))
                self.assertEqual(self.leftovers(), [])

    def test_download_guards_keep_the_reason_in_the_lineup_error(self):
        cfg = make_config()
        cfg["providers"] = cfg["providers"][:1]
        cfg["lineups"] = cfg["lineups"][:1]
        for limit, end, reason in ((2, 0, "larger than 2 bytes"), (100, 901, "took too long")):
            with (self.subTest(reason=reason), mock.patch("requests.get") as get,
                  mock.patch.object(xmltv, "time", wraps=time) as clock,
                  mock.patch.object(xmltv, "DOWNLOAD_LIMIT", limit)):
                get.return_value.__enter__.return_value.iter_content.return_value = [b"<tv/>"]
                clock.monotonic.side_effect = [0, end]
                summary = xmltv.refresh(cfg)
                self.assertIn(reason, summary["providers"]["p1"]["error"])
                self.assertIn(reason, summary["lineups"]["main"]["error"])
                self.assertEqual(self.leftovers(), [])

    def test_missing_provider_is_reported_alongside_other_failures(self):
        cfg = make_config()
        cfg["channels"][0]["guide"]["xmltv_provider"] = "removed"
        mapping = self.default_mapping()
        for broken in (False, True):
            with self.subTest(broken=broken):
                if broken:
                    mapping["http://p1.test/xmltv"] = b"<tv>"
                summary, _ = self.run_refresh(mapping, cfg)
                message = summary["lineups"]["main"]["error"]
                self.assertIn("removed: not configured", message)
                self.assertEqual("p1: no element found" in message, broken)
                self.assertTrue(summary["lineups"]["uk"]["ok"])

    def test_failed_download_file_close_removes_the_temporary_file(self):
        def fail(fd):
            os.close(fd)
            raise OSError(errno.ENOSPC, "private path")

        with mock.patch.object(xmltv, "os", wraps=os) as files, self.assertLogs(xmltv.log) as logs:
            files.close.side_effect = fail
            summary, _ = self.run_refresh(self.default_mapping())
        self.assert_disk_full_warning(logs, "close the XMLTV temporary file")
        self.assertIn("close the XMLTV temporary file", summary["lineups"]["main"]["error"])
        self.assertNotIn("private", str(summary))
        self.assertEqual(self.leftovers(), [])

    def test_provider_file_failures_name_the_operation_but_never_the_file(self):
        cfg = make_config()
        cfg["providers"] = cfg["providers"][:1]
        cfg["lineups"] = cfg["lineups"][:1]
        for target, operation in (("tempfile.mkstemp", "create the XMLTV download file"),
                                  ("open_source", "read the XMLTV download"),
                                  ("_write_json_atomic", "save the XMLTV channel list")):
            failure = OSError(errno.EACCES, "private", "/private/file")
            with (self.subTest(target=target), mock.patch("app.guide.xmltv." + target, side_effect=failure),
                  self.assertLogs(xmltv.log) as logs):
                result, _ = self.run_refresh(self.default_mapping(), cfg)
                self.assertIn(operation, result["lineups"]["main"]["error"])
                self.assertIn(os.strerror(errno.EACCES), result["providers"]["p1"]["error"])
                self.assertNotIn("private", str((result, logs.output)))
                self.assertNotIn("kept the previous", str((result, logs.output)))
                self.assertEqual(self.leftovers(), [])

    def test_destination_failure_keeps_missing_provider_diagnostic(self):
        cfg = make_config()
        cfg["channels"][0]["guide"]["xmltv_provider"] = "removed"
        with mock.patch.object(xmltv, "_LineupWriter", side_effect=OSError(errno.ENOSPC, "private")):
            summary, _ = self.run_refresh(self.default_mapping(), cfg)
        message = summary["lineups"]["main"]["error"]
        self.assertIn("create guide fragments", message)
        self.assertIn("removed: not configured", message)
        self.assertNotIn("private", message)

    def test_plex_write_failure_names_the_guide_build(self):
        cfg = make_config()
        cfg["providers"][0]["plex"] = {"lineup": "a"}
        with mock.patch("app.guide.plexguide.build", side_effect=OSError(errno.ENOSPC, "private")):
            summary, _ = self.run_refresh(self.default_mapping(), cfg)
        self.assertIn("build the Plex guide", summary["providers"]["p1"]["error"])
        self.assertNotIn("private", str(summary))
        self.assertTrue(summary["lineups"]["uk"]["ok"])
        self.assertEqual(self.leftovers(), [])

    def test_copy_and_missing_source_failures_are_both_reported(self):
        cfg = make_config()
        cfg["channels"][0]["guide"]["xmltv_provider"] = "removed"
        cfg["lineups"][1]["channels"].append(2)
        absorb = xmltv._LineupWriter.absorb

        def copy(writer, stage):
            if writer.lineup_id == "main":
                with mock.patch.object(writer.programmes, "write", side_effect=OSError(errno.ENOSPC, "private")):
                    return absorb(writer, stage)
            return absorb(writer, stage)

        with mock.patch.object(xmltv._LineupWriter, "absorb", copy), self.assertLogs(xmltv.log) as logs:
            result, _ = self.run_refresh(self.default_mapping(), cfg)
        reason = result["lineups"]["main"]["error"]
        self.assertIn("copy p1", reason)
        self.assertIn("removed: not configured", reason)
        self.assertIn(reason, str(logs.output))
        self.assertTrue(result["lineups"]["uk"]["ok"])
        self.assertEqual(self.leftovers(), [])

    def test_provider_errors_reach_the_lineup_without_private_paths_or_xml(self):
        import requests
        response = requests.Response()
        response.status_code = 503
        compressed = gzip.compress(b"<tv/>")
        corrupt = bytearray(compressed)
        corrupt[-8] ^= 1  # corrupt the CRC
        for failure, reason in ((OSError(errno.ENOSPC, "private", "/private/path"), os.strerror(errno.ENOSPC)),
                                (requests.HTTPError("private", response=response), "HTTP 503"),
                                (bytes(corrupt), "invalid or truncated compressed XMLTV guide"),
                                (compressed[:-5], "invalid or truncated compressed XMLTV guide"),
                                (compressed[:10] + b"\x07", "invalid or truncated compressed XMLTV guide"),
                                (b"<tv>\n<private></tv>", "mismatched tag at line 2")):
            with self.subTest(reason=reason), self.assertLogs(xmltv.log) as logs:
                summary, _ = self.run_refresh(self.default_mapping() | {"http://p1.test/xmltv": failure})
                self.assertIn(reason, summary["providers"]["p1"]["error"])
                if isinstance(failure, OSError) and failure.errno == errno.ENOSPC:
                    self.assertIn("write the XMLTV download", summary["providers"]["p1"]["error"])
                self.assertIn(reason, summary["lineups"]["main"]["error"])
                self.assertTrue(summary["lineups"]["uk"]["ok"])
                self.assertNotIn("private", str((summary, logs.output)))

    def test_bonus_stage_write_failure_warns_once_and_keeps_required_programmes(self):
        cfg = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "tvg_id": "fubo.7", "station_id": "50000"}])
        cfg["channels"][3]["guide"].pop("xmltv_id")
        mapping = self.default_mapping()
        mapping["http://fc.test/native.xml"] = b'<tv><channel id="fubo.7"/></tv>'
        parse = xmltv.parse_source

        def fail(stream, wanted, route, sink):
            if "fubo.7" not in wanted:
                return parse(stream, wanted, route, sink)
            stage = next(w for group in route.values() for w in group if w.lineup_id == "main")
            with mock.patch.object(stage.channels, "write", side_effect=OSError(errno.ENOSPC, "private path")):
                return parse(stream, wanted, route, sink)

        with mock.patch.object(xmltv, "parse_source", fail), self.assertLogs(xmltv.log) as logs:
            summary, _ = self.run_refresh(mapping, cfg)
        self.assert_disk_full_warning(logs, "stage provider fc into lineup main")
        self.assertEqual(sum("stage provider fc into lineup main" in line for line in logs.output), 1)
        self.assertTrue(summary["lineups"]["main"]["ok"])
        self.assertTrue(summary["providers"]["fc"]["ok"])
        root = ET.parse(xmltv.guide_path("main"))
        self.assertIsNotNone(root.find("programme[@channel='coax-1']"))
        self.assertIsNone(root.find("channel[@id='coax-4']"))
        self.assertEqual(self.leftovers(), [])

    def test_skipped_event_and_game_elements_keep_other_entries_and_hide_xml(self):
        for kind, add, entries in (("event", xmltv._add_events, "app.guide.events.entries"),
                                   ("game", xmltv._add_games, "app.guide.xmltv.game_entries")):
            with self.subTest(kind=kind):
                writer = xmltv._LineupWriter(self.tmp.name, "main")
                self.addCleanup(writer.discard)
                channels = [ET.Element("channel", id=key) for key in ("bad", "good")]
                programmes = [ET.Element("programme", channel=key) for key in ("bad", "good")]
                serialize = ET.tostring

                def fail(elem, **kwargs):
                    if elem.get("id") == "bad":
                        raise ValueError("private guide text")
                    return serialize(elem, **kwargs)

                with (mock.patch(entries, return_value=(channels, programmes)),
                      mock.patch.object(ET, "tostring", fail), self.assertLogs(xmltv.log, "ERROR") as logs):
                    add(make_config(), "main", writer)
                self.assertIn(f"Skipped {kind} guide element for lineup main: ValueError", logs.output[0])
                self.assertIn("app.guide.xmltv._add_", logs.output[0])
                self.assertNotIn("private guide text", str(logs.output))
                writer.finish(xmltv.guide_path("main"))
                root = ET.parse(xmltv.guide_path("main"))
                self.assertEqual([c.get("id") for c in root.findall("channel")], ["good"])
                self.assertEqual([p.get("channel") for p in root.findall("programme")], ["good"])

    def test_full_refresh_omits_private_details_when_optional_entries_fail(self):
        with (mock.patch("app.guide.events.entries", side_effect=ValueError("private path")),
              mock.patch.object(xmltv, "game_entries", side_effect=KeyError("private path")),
              self.assertLogs(xmltv.log, "ERROR") as logs):
            summary, _ = self.run_refresh(self.default_mapping())
        self.assertTrue(summary["lineups"]["main"]["ok"])
        self.assertIn("app.guide.xmltv._add_events:", str(logs.output))
        self.assertIn("app.guide.xmltv._add_games:", str(logs.output))
        self.assertNotIn("private path", str(logs.output))

    def test_staging_error_survives_a_later_source_parse_failure(self):
        parse = xmltv.parse_source

        def fail(stream, wanted, route, sink):
            stage = next((w for group in route.values() for w in group if w.lineup_id == "main"), None)
            if not stage:
                return parse(stream, wanted, route, sink)
            with mock.patch.object(stage.channels, "write", side_effect=OSError(errno.ENOSPC, "private")):
                return parse(stream, wanted, route, sink)

        mapping = self.default_mapping() | {"http://p1.test/xmltv": b'<tv><channel id="cnn.us"/></broken>'}
        with mock.patch.object(xmltv, "parse_source", fail), self.assertLogs(xmltv.log) as logs:
            summary, _ = self.run_refresh(mapping)
        reason = summary["lineups"]["main"]["error"]
        self.assertIn("mismatched tag", reason)
        self.assertIn(os.strerror(errno.ENOSPC), reason)
        self.assertEqual(sum("could not stage p1" in line for line in logs.output), 1)
        self.assertTrue(summary["lineups"]["uk"]["ok"])
        self.assertEqual(self.leftovers(), [])

    def test_stage_write_failure_does_not_fail_a_shared_provider(self):
        cfg = make_config()
        cfg["lineups"][1]["channels"].append(1)
        parse = xmltv.parse_source

        def break_stage(stream, wanted, route, sink):
            stages = [w for writers in route.values() for w in writers if w.lineup_id == "main"]
            if not stages:
                return parse(stream, wanted, route, sink)
            with mock.patch.object(getattr(stages[0], part), "write", side_effect=OSError(number, "private path")):
                return parse(stream, wanted, route, sink)

        for part, number in (("channels", errno.ENOSPC), ("programmes", errno.ENOSPC), ("channels", 2**64)):
            with self.subTest(part=part, number=number), mock.patch.object(xmltv, "parse_source", break_stage):
                with self.assertLogs(xmltv.log, "WARNING") as logs:
                    summary, _ = self.run_refresh(self.default_mapping(), cfg)
                if number == errno.ENOSPC:
                    self.assert_disk_full_warning(logs, "could not stage p1")
                else:
                    self.assertIn("incomplete guide fragment from staging: OSError", "\n".join(logs.output))
                    self.assertNotIn("private path", str(logs.output))
                self.assertEqual(sum("incomplete guide fragment" in line for line in logs.output), 1)
                self.assertIn("stage p1", summary["lineups"]["main"]["error"])
                if number == errno.ENOSPC:
                    self.assertIn(os.strerror(number), summary["lineups"]["main"]["error"])
                self.assertTrue(summary["providers"]["p1"]["ok"])
                self.assertFalse(summary["lineups"]["main"]["ok"])
                self.assertTrue(summary["lineups"]["uk"]["ok"])
                uk = ET.parse(xmltv.guide_path("uk"))
                self.assertIsNotNone(uk.find("programme[@channel='coax-1']"))
                self.assertEqual(self.leftovers(), [])

    def test_damaged_lineup_does_not_block_the_next_provider_for_another_lineup(self):
        cfg = make_config()
        cfg["lineups"][0]["channels"].append(5)   # both lineups need p2
        cfg["lineups"][1]["channels"].append(1)   # both lineups need p1 too
        final = xmltv.guide_path("main")
        with open(final, "w") as previous:
            previous.write("<tv/>")
        absorb = xmltv._LineupWriter.absorb
        failed = []

        def copy(writer, stage):
            if writer.lineup_id == "main" and not failed:
                failed.append(True)
                with mock.patch.object(writer.programmes, "write", side_effect=OSError("disk full")), \
                        mock.patch.object(writer.programmes, "seek", side_effect=OSError(errno.ENOSPC, "private path")):
                    return absorb(writer, stage)
            return absorb(writer, stage)

        with mock.patch.object(xmltv._LineupWriter, "absorb", copy):
            summary, _ = self.run_refresh(self.default_mapping(), cfg)
        self.assertTrue(summary["providers"]["p1"]["ok"])
        self.assertTrue(summary["providers"]["p2"]["ok"])
        self.assertFalse(summary["lineups"]["main"]["ok"])
        self.assertIn("copy p1", summary["lineups"]["main"]["error"])
        self.assertIn(os.strerror(errno.ENOSPC), summary["lineups"]["main"]["error"])
        self.assertTrue(summary["lineups"]["uk"]["ok"])
        self.assertIsNone(ET.parse(final).find("channel"))
        uk = ET.parse(xmltv.guide_path("uk"))
        self.assertIsNotNone(uk.find("programme[@channel='coax-1']"))
        self.assertIsNotNone(uk.find("programme[@channel='coax-5']"))
        self.assertEqual(self.leftovers(), [])

    def test_write_error_ignores_invalid_error_numbers_and_private_text(self):
        for exc in (OSError("private path"), OSError("private", "path"),
                    OSError(2**64, "private path"), ValueError("private path")):
            with self.subTest(exc=exc):
                self.assertEqual(xmltv._write_error(exc), type(exc).__name__)

    def test_rolled_back_copy_is_optional_only_for_a_bonus_source(self):
        cfg = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "tvg_id": "fubo.7", "station_id": "50000"}])
        cfg["channels"][3]["guide"].pop("xmltv_id")
        mapping = self.default_mapping()
        mapping["http://fc.test/native.xml"] = b'<tv><channel id="fubo.7"/></tv>'
        absorb = xmltv._LineupWriter.absorb
        for channel_id, optional in ((4, True), (1, False)):
            with self.subTest(channel=channel_id):
                def copy(writer, stage):
                    if writer.lineup_id == "main" and channel_id in stage.listed:
                        with mock.patch.object(writer.channels, "write", side_effect=OSError(errno.ENOSPC, "private path")):
                            return absorb(writer, stage)
                    return absorb(writer, stage)

                with mock.patch.object(xmltv._LineupWriter, "absorb", copy), self.assertLogs(xmltv.log, level="WARNING") as logs:
                    summary, _ = self.run_refresh(mapping, cfg)
                self.assert_disk_full_warning(logs, "Could not copy provider" if optional else "could not copy p1")
                self.assertEqual(summary["lineups"]["main"]["ok"], optional)
                if not optional:
                    self.assertIn("copy p1", summary["lineups"]["main"]["error"])
                    self.assertIn(os.strerror(errno.ENOSPC), summary["lineups"]["main"]["error"])
                self.assertTrue(all(p["ok"] for p in summary["providers"].values()))
                self.assertTrue(summary["lineups"]["uk"]["ok"])
                guide = ET.parse(xmltv.guide_path("main"))
                self.assertIsNone(guide.find("channel[@id='coax-4']"))
                self.assertIsNotNone(guide.find("channel[@id='coax-1']"))
                self.assertEqual(self.leftovers(), [])

    def test_staged_copy_failure_requires_successful_rollback_before_publication(self):
        for failure in ("copy", "checkpoint", "rollback"):
            with self.subTest(failure=failure):
                writer = xmltv._LineupWriter(self.tmp.name, "main")
                stage = xmltv._LineupWriter(self.tmp.name, "main")
                self.addCleanup(writer.discard)
                self.addCleanup(stage.discard)
                writer.programmes.write("<programme><title>Earlier</title></programme>")
                stage.channels.write('<channel id="new"/>')
                stage.programmes.write("<programme/>")
                final = xmltv.guide_path("main")
                with open(final, "w") as previous:
                    previous.write("<tv/>")
                stream = writer.programmes
                write = stream.write

                def partial(text):
                    write(text[:5])
                    raise OSError("write failed")

                operation = {"copy": "write", "checkpoint": "tell", "rollback": "truncate"}[failure]
                with mock.patch.object(stream, operation, side_effect=partial if failure == "copy" else OSError("flush failed")):
                    if failure == "rollback":
                        with mock.patch.object(stream, "write", side_effect=partial), self.assertRaises(OSError):
                            writer.absorb(stage)
                    else:
                        with self.assertRaises(OSError):
                            writer.absorb(stage)
                if failure == "copy":
                    writer.finish(final)
                    self.assertEqual(ET.parse(final).findtext("programme/title"), "Earlier")
                else:
                    with self.assertRaises(OSError):
                        writer.finish(final)
                    self.assertIsNone(ET.parse(final).find("programme"))
                self.assertIsNone(ET.parse(final).find("channel"))

    def test_bonus_fill_rollback_failure_is_local_to_its_lineup(self):
        cfg = make_config()
        cfg["channels"][3]["guide"]["plex_key"] = "bbc"
        cfg["plex_guide"] = {"enabled": True}
        cfg["lineups"][1]["channels"].append(4)
        with mock.patch("app.guide.zap2it.lineups", return_value=["X1"]), \
                mock.patch("app.guide.zap2it.listings", return_value={"50000": [{}]}), \
                mock.patch("app.guide.zap2it.programme_xml", return_value=ET.Element("programme")), \
                mock.patch("app.guide.plexjob.load", return_value={}), \
                mock.patch("app.guide.plexguide.listings", return_value=({"bbc": [{}]}, [])), \
                mock.patch("app.guide.plexguide.programme_xml", return_value=ET.Element("programme")):
            for fill in (xmltv._add_zap2it, xmltv._add_plex):
                with self.subTest(fill=fill.__name__):
                    main = xmltv._LineupWriter(self.tmp.name, "main")
                    uk = xmltv._LineupWriter(self.tmp.name, "uk")
                    self.addCleanup(main.discard)
                    self.addCleanup(uk.discard)
                    with mock.patch.object(main.programmes, "write", side_effect=OSError("disk full")), \
                            mock.patch.object(main.programmes, "truncate", side_effect=OSError("flush failed")), \
                            self.assertLogs(xmltv.log, level="WARNING"):
                        fill(cfg, {"main": main, "uk": uk})
                    with self.assertRaises(OSError):
                        main.finish(xmltv.guide_path("main"))
                    self.assertEqual(uk.covered, {4})
                    uk.finish(xmltv.guide_path("uk"))

    def test_failed_close_of_discarded_writer_still_cleans_both_fragments(self):
        main = xmltv._LineupWriter(self.tmp.name, "main")
        uk = xmltv._LineupWriter(self.tmp.name, "uk")
        self.addCleanup(main.discard)
        self.addCleanup(uk.discard)
        close = main.channels.close

        def failed_flush():
            close()
            raise OSError(errno.ENOSPC, "private path")

        with (mock.patch.object(main.channels, "close", side_effect=failed_flush),
              self.assertLogs(xmltv.log, "WARNING") as logs):
            main.discard()
        self.assert_disk_full_warning(logs, "Could not close discarded guide fragment")
        self.assertTrue(main.programmes.closed)
        self.assertFalse(os.path.exists(main.channels_path))
        self.assertFalse(os.path.exists(main.programmes_path))
        uk.finish(xmltv.guide_path("uk"))
        self.assertEqual(ET.parse(xmltv.guide_path("uk")).getroot().tag, "tv")
        self.assertEqual(self.leftovers(), [])

    def test_rollback_failure_preserves_old_guide_and_fills_other_lineup(self):
        from app.guide import dvrguide, index
        cfg = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "tvg_id": "fubo.7", "station_id": "50000"}])
        cfg["channels"][3]["guide"].pop("xmltv_id")
        cfg["channels_dvr"] = {"url": "http://dvr.test"}
        cfg["lineups"][1]["channels"].append(4)
        mapping = self.default_mapping()
        mapping["http://fc.test/native.xml"] = b'<tv><channel id="fubo.7"/></tv>'
        now = int(time.time())
        with mock.patch.object(dvrguide, "_fill_pending", None):
            self.run_refresh(mapping, cfg)
            with open(xmltv.guide_path("main"), "rb") as f:
                original = f.read()
            with index.Writer("dvr", origin=dvrguide._origin(cfg)) as out:
                out.channel("a", {"station": "50000", "enabled": True})
                out.program("a", now, now + 900, "Show", program_id="EP123")
                out.commit()
            fill = xmltv._fill_empty_stations

            def fail(config, writers):
                stream = writers["main"].programmes
                write = stream.write

                def partial(text):
                    write(text[:10])
                    raise OSError("disk full")

                with mock.patch.object(stream, "write", side_effect=partial), \
                        mock.patch.object(stream, "seek", side_effect=OSError(errno.ENOSPC, "private path")):
                    return fill(config, writers)

            with mock.patch.object(xmltv, "_fill_empty_stations", side_effect=fail):
                results = self.run_refresh(mapping, cfg)[0]["lineups"]
            self.assertFalse(results["main"]["ok"])
            self.assertIn("partial lineup fill", results["main"]["error"])
            self.assertIn(os.strerror(errno.ENOSPC), results["main"]["error"])
            self.assertTrue(results["uk"]["ok"])
            with open(xmltv.guide_path("main"), "rb") as f:
                self.assertEqual(f.read(), original)
            self.assertEqual(ET.parse(xmltv.guide_path("uk")).findtext("programme[@channel='coax-4']/title"), "Show")
            self.assertEqual(self.leftovers(), [])

    def test_dvr_fill_rolls_back_partial_station_without_losing_earlier_programmes(self):
        from app.guide import dvrguide, index
        cfg = make_config()
        cfg["channels"][3]["guide"].pop("xmltv_id")
        cfg["channels_dvr"] = {"url": "http://dvr.test"}
        now = int(time.time())
        with index.Writer("dvr", origin=dvrguide._origin(cfg)) as out:
            out.channel("a", {"station": "50000", "enabled": True})
            out.program("a", now, now + 900, "First", program_id="EP123")
            out.program("a", now + 900, now + 1800, "Second", program_id="EP124")
            out.commit()
        writer = xmltv._LineupWriter(self.tmp.name, "main")
        self.addCleanup(writer.discard)
        xmltv._add_channel(writer, 4, cfg["channels"][3])
        cfg["channels"][4]["guide"] = {"mode": "gracenote", "station_id": "99999"}
        xmltv._add_channel(writer, 5, cfg["channels"][4])
        writer.programmes.write('<programme channel="coax-1"><title>Earlier</title></programme>')
        writer.programme_count = 1
        mark = writer.checkpoint()
        write = writer.programmes.write

        def partial(text):
            if "Second" in text:
                write(text[:10])
                raise OSError(errno.ENOSPC, "private path")
            return write(text)

        with mock.patch.object(writer.programmes, "write", side_effect=partial) as output:
            with self.assertLogs(xmltv.log, level="WARNING") as logs:
                gaps = xmltv._fill_empty_stations(cfg, {"main": writer})
            self.assert_disk_full_warning(logs, "listings not added for channel")
            self.assertEqual(gaps, {"main": {"50000", "99999"}})
            self.assertEqual(output.call_count, 2)
        self.assertEqual(writer.checkpoint(), mark)
        self.assertEqual(writer.listed, {4, 5})
        self.assertNotIn(4, writer.covered)
        writer.finish(xmltv.guide_path("main"))
        root = ET.parse(xmltv.guide_path("main"))
        self.assertEqual([p.findtext("title") for p in root.findall("programme")], ["Earlier"])

    def test_fastchannels_answer_that_is_not_xml_does_not_hold_lineups_back(self):
        """A FastChannels guide answering 200 with an empty, plain-text or JSON body wrote nothing into any lineup: the
        lineups are rebuilt from their own providers, and a new lineup gets its file."""
        config = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "group": "Fubo", "tvg_id": "fubo.7",
                                   "station_id": "50000"}])
        mapping = dict(self.default_mapping(), **{"http://fc.test/native.xml": b"Bad Gateway"})
        summary, _ = self.run_refresh(mapping, config)
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "xmltv-main.xml")))
        with open(mapping["http://p1.test/xmltv"], "rb") as f:
            mapping["http://p1.test/xmltv"] = f.read().replace(
                b"</tv>", b'<programme channel="cnn.us" start="20991230000000 +0000" stop="20991230010000 +0000">'
                          b'<title>NEW DAY</title></programme></tv>')
        for body in (b"", b"Service Unavailable", b'{"error": "guide not ready"}'):
            with self.subTest(body=body):
                mapping["http://fc.test/native.xml"] = body
                summary, _ = self.run_refresh(mapping, config)
                self.assertFalse(summary["providers"]["fc"]["ok"])
                self.assertTrue(summary["lineups"]["main"]["ok"], summary)
                with open(os.path.join(self.tmp.name, "xmltv-main.xml"), "rb") as f:
                    self.assertIn(b"NEW DAY", f.read())

    def test_each_guide_goes_only_to_the_lineups_that_asked_for_it(self):
        """Channel 4 is p2's bbc1.uk in an xmltv lineup and takes FastChannels' programs for its station in main: each
        lineup gets only its own guide for it, not both."""
        config = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "group": "Fubo", "tvg_id": "fubo.7",
                                   "station_id": "50000"}])
        config["lineups"].append({"id": "x", "name": "X", "guide": "xmltv", "channels": [4]})
        mapping = dict(self.default_mapping(), **{"http://fc.test/native.xml": (
            b'<tv><channel id="fubo.7"><display-name>BBC One</display-name></channel>'
            b'<programme channel="fubo.7" start="20991231000000 +0000" stop="20991231010000 +0000">'
            b'<title>Raccoon Hour</title></programme></tv>')})
        summary, _ = self.run_refresh(mapping, config)
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)
        self.assertTrue(summary["lineups"]["x"]["ok"], summary)

        def titles(lineup):
            root = ET.parse(os.path.join(self.tmp.name, "xmltv-%s.xml" % lineup)).getroot()
            return ([c.findtext("display-name") for c in root.findall("channel[@id='coax-4']")],
                    [p.findtext("title") for p in root.findall("programme[@channel='coax-4']")])
        self.assertEqual(titles("main"), (["BBC One"], ["Raccoon Hour"]))
        self.assertNotIn("Raccoon Hour", titles("x")[1])
        self.assertEqual(len(titles("x")[0]), 1)

    def test_fastchannels_channel_new_to_its_guide_gets_programs_at_once(self):
        # FastChannels turns the channel on and lists it: the refresh that first sees it routes its programs, though
        # the id was not in the list the last download left.
        off = b'<tv><channel id="other.1"><display-name>Other</display-name></channel></tv>'
        on = (b'<tv><channel id="fubo.7"><display-name>BBC One</display-name></channel>'
              b'<programme channel="fubo.7" start="20991231000000 +0000" stop="20991231010000 +0000">'
              b'<title>Raccoon Hour</title></programme></tv>')
        config = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "group": "Fubo", "tvg_id": "fubo.7",
                                   "station_id": "50000"}])
        titles = lambda: [p.findtext("title") for p in ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml"))
                          .getroot().findall("programme[@channel='coax-4']")]
        self.run_refresh(dict(self.default_mapping(), **{"http://fc.test/native.xml": off}), config)
        self.assertEqual(titles(), [])
        self.run_refresh(dict(self.default_mapping(), **{"http://fc.test/native.xml": on}), config)
        self.assertEqual(titles(), ["Raccoon Hour"])

    def test_fastchannels_station_takes_a_stream_whose_id_its_guide_lists(self):
        """Of FastChannels streams sharing a station, the plan takes one whose XMLTV id FastChannels' guide listed
        last time, as the Guide page does, and one FastChannels still serves before one it flags (DRM, inactive)."""
        config = self.fc_catalog([
            {"stream_id": "5", "name": "BBC One Old", "group": "Fubo", "tvg_id": "gone.5", "station_id": "50000"},
            {"stream_id": "6", "name": "BBC One DRM", "group": "Fubo", "tvg_id": "drm.6", "station_id": "50000",
             "fc_state": "DRM, no bridge"},
            {"stream_id": "7", "name": "BBC One", "group": "Fubo", "tvg_id": "fubo.7", "station_id": "50000"}])
        mapping = dict(self.default_mapping(), **{"http://fc.test/native.xml": (
            b'<tv><channel id="drm.6"><display-name>BBC One DRM</display-name></channel>'
            b'<channel id="fubo.7"><display-name>BBC One</display-name></channel>'
            b'<programme channel="fubo.7" start="20991231000000 +0000" stop="20991231010000 +0000">'
            b'<title>Raccoon Hour</title></programme></tv>')})
        self.run_refresh(mapping, config)       # the first refresh has no list yet: it learns FastChannels' ids
        self.assertEqual(xmltv.build_plan(config)[0]["fc"], {"fubo.7": [4]})
        summary, _ = self.run_refresh(mapping, config)
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)
        root = ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml")).getroot()
        self.assertEqual([p.findtext("title") for p in root.findall("programme[@channel='coax-4']")], ["Raccoon Hour"])

    def test_fastchannels_native_guide_404_reads_the_plain_one(self):
        """FC's native output switched off after the last catalog read: its native guide answers 404, so the refresh
        reads the plain one and records it, without waiting for a catalog refresh."""
        import requests
        from app.providers import fastchannels
        config = self.fc_catalog([{"stream_id": "7", "name": "BBC One", "group": "Fubo", "tvg_id": "fubo.7",
                                   "station_id": "50000"}])
        fc = config["providers"][-1]
        del fc["xmltv_url"]
        fc["server"] = "http://fc.test"
        patcher = mock.patch.object(xmltv, "provider_xmltv_url", ORIGINAL_PROVIDER_XMLTV_URL)
        patcher.start()
        self.addCleanup(patcher.stop)
        native = requests.HTTPError("404 Client Error")
        native.response = mock.Mock(status_code=404)
        mapping = dict(self.default_mapping(), **{
            "http://fc.test" + fastchannels.GUIDE + "/epg.xml": native,
            "http://fc.test/epg.xml": (
                b'<tv><channel id="fubo.7"><display-name>BBC One</display-name></channel>'
                b'<programme channel="fubo.7" start="20991231000000 +0000" stop="20991231010000 +0000">'
                b'<title>Raccoon Hour</title></programme></tv>')})
        summary, fake = self.run_refresh(mapping, config)
        self.assertTrue(summary["providers"]["fc"]["ok"], summary)
        root = ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml")).getroot()
        self.assertEqual({p.get("channel"): p.findtext("title") for p in root.findall("programme")}["coax-4"],
                         "Raccoon Hour")
        self.assertTrue(fastchannels.load_state("fc")["plain_guide"])
        self.assertEqual(xmltv.provider_xmltv_url(fc), "http://fc.test/epg.xml")
        fastchannels.set_plain_guide(fc, False)
        # Require this source for the lineup and prove a fresh programme is published.
        config["channels"][0]["guide"].update(xmltv_provider="fc", xmltv_id="fubo.7")
        plain = "http://fc.test/epg.xml"
        mapping[plain] = mapping[plain].replace(b"Raccoon Hour", b"Fresh guide")
        error = OSError(errno.ENOSPC, "private", "/private/path")
        with (mock.patch.object(fastchannels, "set_plain_guide", side_effect=error),
              self.assertLogs(xmltv.log, "WARNING") as logs):
            summary, _ = self.run_refresh(mapping, config)
        self.assert_disk_full_warning(logs, "save the FastChannels guide preference")
        self.assertTrue(summary["providers"]["fc"]["ok"])
        self.assertTrue(summary["lineups"]["main"]["ok"])
        path = xmltv.guide_path("main")
        self.assertEqual(ET.parse(path).findtext("programme[@channel='coax-1']/title"), "Fresh guide")
        mapping[plain] = error
        with self.assertLogs(xmltv.log, "WARNING") as logs:
            summary, _ = self.run_refresh(mapping, config)
        self.assert_disk_full_warning(logs, "write the plain XMLTV download")
        self.assertNotIn("private", str((summary, logs.output)))
        self.assertIn("write the plain XMLTV download", summary["lineups"]["main"]["error"])
        self.assertFalse(summary["providers"]["fc"]["ok"])
        self.assertEqual(ET.parse(path).findtext("programme[@channel='coax-1']/title"), "Fresh guide")
        self.assertEqual(self.leftovers(), [])
        # Another error is not a reason to read the plain guide.
        mapping["http://fc.test" + fastchannels.GUIDE + "/epg.xml"] = OSError("connection refused")
        summary, fake = self.run_refresh(mapping, config)
        self.assertFalse(summary["providers"]["fc"]["ok"], summary)
        self.assertNotIn("http://fc.test/epg.xml", [url for url, _ in fake.calls])

    def test_full_refresh_fetches_team_schedules_before_entries(self):
        from app.guide import events, schedule
        order = []
        real_entries = events.entries
        with mock.patch.object(schedule, "refresh", side_effect=lambda cfg: order.append("schedules")), \
                mock.patch.object(events, "entries",
                                  side_effect=lambda *a, **kw: order.append("entries") or real_entries(*a, **kw)):
            self.run_refresh(self.default_mapping())
        self.assertEqual(order[0], "schedules")
        self.assertIn("entries", order)

    def test_gzip_source_detected_by_magic_and_shared_xmltv_id(self):
        self.run_refresh(self.default_mapping())
        root = ET.parse(os.path.join(self.tmp.name, "xmltv-uk.xml")).getroot()
        self.assertEqual([c.get("id") for c in root.findall("channel")], ["coax-5"])
        self.assertEqual([p.get("channel") for p in root.findall("programme")], ["coax-5"])

    def test_gzip_with_plain_url_and_plain_with_gz_url(self):
        mapping = {"http://p1.test/xmltv": gzipped(os.path.join(FIXTURES, "provider1.xml")),
                   "http://p2.test/xmltv.gz": os.path.join(FIXTURES, "provider2.xml")}
        summary, _ = self.run_refresh(mapping)
        self.assertTrue(summary["lineups"]["main"]["ok"])
        self.assertTrue(summary["lineups"]["uk"]["ok"])

    def test_ids_cache_for_picker(self):
        summary, _ = self.run_refresh(self.default_mapping())
        with open(os.path.join(self.tmp.name, "xmltv-ids-p1.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual([c["id"] for c in data["channels"]], ["cnn.us", "espn.us", "unused.us"])
        cnn = data["channels"][0]
        self.assertEqual(cnn["names"], ["CNN", "Cable News Network"])
        self.assertEqual(cnn["icon"], "http://example.invalid/cnn.png")
        self.assertEqual(xmltv.load_ids("p2")["channels"][0]["names"], ["BBC One"])
        self.assertEqual(summary["providers"]["p1"]["channels"], 3)

    def test_failure_keeps_old_files(self):
        self.run_refresh(self.default_mapping())
        main = os.path.join(self.tmp.name, "xmltv-main.xml")
        ids = os.path.join(self.tmp.name, "xmltv-ids-p1.json")
        with open(main, "rb") as f:
            old_main = f.read()
        with open(ids, "rb") as f:
            old_ids = f.read()

        mapping = self.default_mapping()
        mapping["http://p1.test/xmltv"] = OSError("connection refused")
        summary, _ = self.run_refresh(mapping)
        self.assertFalse(summary["providers"]["p1"]["ok"])
        self.assertFalse(summary["lineups"]["main"]["ok"])
        self.assertTrue(summary["lineups"]["uk"]["ok"])   # independent lineup still refreshed
        with open(main, "rb") as f:
            self.assertEqual(f.read(), old_main)
        with open(ids, "rb") as f:
            self.assertEqual(f.read(), old_ids)
        self.assertEqual(self.leftovers(), [])

    def test_broken_xml_keeps_old_file(self):
        self.run_refresh(self.default_mapping())
        main = os.path.join(self.tmp.name, "xmltv-main.xml")
        with open(main, "rb") as f:
            old_main = f.read()
        mapping = self.default_mapping()
        mapping["http://p1.test/xmltv"] = b"<tv><channel id='cnn.us'><display-name>x</tv>"
        summary, _ = self.run_refresh(mapping)
        self.assertFalse(summary["lineups"]["main"]["ok"])
        with open(main, "rb") as f:
            self.assertEqual(f.read(), old_main)
        self.assertEqual(self.leftovers(), [])

    def test_html_error_page_is_rejected(self):
        mapping = self.default_mapping()
        mapping["http://p1.test/xmltv"] = b"<html><body>Login</body></html>"
        summary, _ = self.run_refresh(mapping)
        self.assertFalse(summary["providers"]["p1"]["ok"])
        self.assertIn("not an XMLTV", summary["providers"]["p1"]["error"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "xmltv-main.xml")))

    def test_missing_ids_are_reported(self):
        config = make_config()
        config["channels"][0]["guide"]["xmltv_id"] = "nope.us"
        summary, _ = self.run_refresh(self.default_mapping(), config)
        self.assertEqual(summary["providers"]["p1"]["missing"], ["nope.us"])
        root = ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml")).getroot()
        self.assertEqual([c.get("id") for c in root.findall("channel")], ["coax-2"])

    def test_provider_without_url_leaves_out_only_its_channels(self):
        # Nothing to fetch is not a failure: the lineup is still rebuilt, without that provider's channels
        # (it used to keep the previous file forever, freezing every other channel's guide in the lineup).
        config = make_config()
        config["providers"][1]["xmltv_url"] = ""
        summary, _ = self.run_refresh(self.default_mapping(), config)
        self.assertEqual(summary["providers"]["p2"]["missing"], ["bbc1.uk"])
        self.assertTrue(summary["lineups"]["uk"]["ok"])
        self.assertTrue(summary["lineups"]["main"]["ok"])

    def test_lineup_without_xmltv_channels_gets_empty_guide(self):
        config = make_config()
        config["lineups"].append({"id": "empty", "name": "Empty", "channels": [4]})
        self.run_refresh(self.default_mapping(), config)
        root = ET.parse(os.path.join(self.tmp.name, "xmltv-empty.xml")).getroot()
        self.assertEqual(len(root), 0)

    def test_provider_url_seam_uses_providers_module_when_present(self):
        import app
        fake = mock.Mock()
        fake.xmltv_url.return_value = "http://from-providers"
        with mock.patch.dict("sys.modules", {"app.providers": fake}), \
                mock.patch.object(app, "providers", fake, create=True):
            url = ORIGINAL_PROVIDER_XMLTV_URL({"id": "p1", "xmltv_url": "x"})
        self.assertEqual(url, "http://from-providers")

    def test_provider_url_seam_falls_back_without_providers_function(self):
        import app
        empty = mock.Mock(spec=[])
        with mock.patch.dict("sys.modules", {"app.providers": empty}), \
                mock.patch.object(app, "providers", empty, create=True):
            url = ORIGINAL_PROVIDER_XMLTV_URL({"id": "p1", "xmltv_url": " http://x "})
        self.assertEqual(url, "http://x")

    def test_streaming_parse_clears_elements(self):
        """Programmes for unwanted channels are not kept in the tree."""
        big = ['<?xml version="1.0"?><tv>', '<channel id="a"><display-name>A</display-name>'
               '</channel>']
        for i in range(2000):
            big.append(f'<programme start="1" channel="z{i % 5}"><title>T{i}</title></programme>')
        big.append("</tv>")
        path = os.path.join(self.tmp.name, "big.xml")
        with open(path, "w", encoding="utf-8") as f:
            f.write("".join(big))
        with xmltv.open_source(path) as stream:
            available, found = xmltv.parse_source(stream, {"a": [9]}, {})
        self.assertEqual([c["id"] for c in available], ["a"])
        self.assertEqual(found, {"a"})


SLOT_NAME = "LIVE EVENT 04 - 8pm UFC"


def event_config(name=SLOT_NAME):
    """make_config plus channel 9, a slot channel in p1's tagged "PPV" group whose tvg-id (unused.us) has programs
    in provider1.xml."""
    config = make_config()
    config["timezone"] = "America/New_York"
    config["providers"][0].update(groups=["PPV"], event_groups={"PPV": {"kind": "slots", "zone": "America/New_York"}})
    config["channels"].append({"id": 9, "uuid": "uuid-9", "number": "109", "name": "Slot Nine", "enabled": True,
                               "streams": [{"provider": "p1", "stream_id": "9"}],
                               "guide": {"mode": "xmltv", "xmltv_id": "unused.us", "xmltv_provider": "p1"}})
    config["lineups"][0]["channels"].append(9)
    return config, {"9": {"stream_id": "9", "name": name, "group": "PPV"}}


def drop_channel(text, cid):
    """The file text without channel cid's <channel> and <programme> elements."""
    import re
    text = re.sub(r'  <channel id="coax-%d">.*?</channel>\n' % cid, "", text, flags=re.S)
    return re.sub(r'  <programme [^>]*channel="coax-%d"[^>]*>.*?</programme>\n' % cid, "", text, flags=re.S)


class EventChannelTests(XmltvTestBase):
    def setUp(self):
        super().setUp()
        import datetime
        from app.guide import events
        from app.providers import catalog
        self.events, self.catalog = events, catalog
        self.streams = {}
        ny = datetime.timezone(datetime.timedelta(hours=-5))
        self.now = datetime.datetime(2026, 12, 3, 12, tzinfo=ny)
        for target, attr, value in (
                (catalog, "find_stream", lambda pid, sid: self.streams.get(str(sid)) if pid == "p1" else None),
                (events, "clock", lambda: self.now),
                (events, "_espn_json", mock.Mock(side_effect=OSError("no network in tests")))):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def config(self, name=SLOT_NAME):
        config, self.streams = event_config(name)
        return config

    def read(self, lineup="main"):
        with open(os.path.join(self.tmp.name, "xmltv-%s.xml" % lineup), encoding="utf-8") as f:
            return f.read()

    def test_build_plan_skips_event_channels(self):
        needs, lineup_providers = xmltv.build_plan(self.config())
        self.assertNotIn("unused.us", needs["p1"])
        self.assertEqual(sorted(needs["p1"]), ["cnn.us", "espn.us"])
        self.assertEqual(lineup_providers["main"], {"p1"})

    def test_provider_programs_not_written_for_slot(self):
        summary, _ = self.run_refresh(self.default_mapping(), self.config())
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)
        root = ET.fromstring(self.read())
        titles = [p.findtext("title") for p in root.findall("programme[@channel='coax-9']")]
        self.assertEqual(titles, [])          # a slot channel is a source only: no programs, coax's or the provider's
        self.assertEqual(root.findall("channel[@id='coax-9']"), [])
        self.assertIsNotNone(root.find("channel[@id='coax-1']"))

    def test_slot_never_in_xmltv(self):
        # The slot's own guide entries are still built (events.entries); the lineup's file gets none of them.
        config = self.config("PPV 03: Boxing Night @ Dec 4 8:00 PM")
        chans, progs = self.events.entries(config, "main")
        self.assertIn("coax-9", {c.get("id") for c in chans})
        self.assertIn("Boxing Night", [p.findtext("title") for p in progs])
        self.run_refresh(self.default_mapping(), config)
        root = ET.fromstring(self.read())
        self.assertEqual(root.findall("channel[@id='coax-9']"), [])
        self.assertEqual(root.findall("programme[@channel='coax-9']"), [])

    def test_refresh_events_replaces_only_event_elements(self):
        config = self.config()
        self.run_refresh(self.default_mapping(), config)
        before = self.read()
        self.streams["9"]["name"] = "LIVE EVENT 04 - 9pm Boxing Night"
        with mock.patch.object(xmltv, "download", side_effect=AssertionError("no download")):
            summary = xmltv.refresh_events(config)
        after = self.read()
        self.assertEqual(drop_channel(after, 9), drop_channel(before, 9))     # everything else byte for byte
        self.assertIn("<channel id=\"coax-1\">", after)
        root = ET.fromstring(after)
        self.assertEqual(root.findall("programme[@channel='coax-9']"), [])    # a slot channel gets no elements
        self.assertEqual(root.findall("channel[@id='coax-9']"), [])
        self.assertEqual(summary["lineups"]["main"], {"ok": True, "programmes": len(root.findall("programme"))})
        self.assertEqual(summary["lineups"]["uk"], {"ok": True, "programmes": 1})   # no event channels: kept as is
        self.assertEqual(self.leftovers(), [])

    def test_event_rewrite_cleans_up_failed_fragment_creation(self):
        cfg = self.config()
        self.run_refresh(self.default_mapping(), cfg)
        before = self.read()
        create = tempfile.NamedTemporaryFile
        failed = False

        def open_fragment(**kwargs):
            nonlocal failed
            if kwargs["prefix"] == ".tmp-pr-" and not failed:
                failed = True
                raise OSError(errno.ENOSPC, "private", "/private/path")
            return create(**kwargs)

        with mock.patch.object(tempfile, "NamedTemporaryFile", open_fragment), self.assertLogs(xmltv.log) as logs:
            results = xmltv.refresh_events(cfg)["lineups"]
        self.assertIn("could not rewrite events", results["main"]["error"])
        self.assertIn(os.strerror(errno.ENOSPC), results["main"]["error"])
        self.assertNotIn("private", str((results, logs.output)))
        self.assertTrue(results["uk"]["ok"])
        self.assertEqual(self.read(), before)
        self.assertEqual(self.leftovers(), [])

    def test_event_rewrite_reports_invalid_xml_without_file_contents(self):
        cfg = self.config()
        self.run_refresh(self.default_mapping(), cfg)
        for document, reason in (("<private/>", "not an XMLTV document"),
                                 ("<tv>\n<private></tv>", "mismatched tag at line 2")):
            with self.subTest(reason=reason):
                with open(xmltv.guide_path("main"), "w", encoding="utf-8") as handle:
                    handle.write(document)
                with self.assertLogs(xmltv.log, "WARNING") as logs:
                    results = xmltv.refresh_events(cfg)["lineups"]
                self.assertFalse(results["main"]["ok"])
                self.assertTrue(results["uk"]["ok"])
                self.assertIn(reason, results["main"]["error"])
                self.assertIn(reason, str(logs.output))
                self.assertNotIn("private", str((results, logs.output)))
                self.assertEqual(self.read(), document)
                self.assertEqual(self.leftovers(), [])

    def test_refresh_events_failure_keeps_old_file(self):
        config = self.config()
        self.run_refresh(self.default_mapping(), config)
        before = self.read()
        with mock.patch.object(xmltv, "_add_games", side_effect=RuntimeError("boom")), \
                self.assertLogs("coax.guide.xmltv", "WARNING") as logs:
            summary = xmltv.refresh_events(config)
        self.assertIn("could not add games: RuntimeError", summary["lineups"]["main"]["error"])
        self.assertIn("_rewrite_events:", str(logs.output))
        self.assertNotIn("boom", str((summary, logs.output)))
        self.assertFalse(summary["lineups"]["main"]["ok"])
        self.assertEqual(self.read(), before)
        self.assertEqual(self.leftovers(), [])

    def test_refresh_events_without_file_skips(self):
        summary = xmltv.refresh_events(self.config())
        self.assertEqual(summary, {"lineups": {}})
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "xmltv-main.xml")))


class OutputTests(unittest.TestCase):
    def test_m3u_entries(self):
        text = output.m3u(make_config(), "main")
        lines = text.splitlines()
        self.assertEqual(lines[0], "#EXTM3U")
        # Coax order (the lineup lists 2, 1, 3, 4), disabled channel 3 skipped.
        self.assertEqual(len(lines), 1 + 3 * 2)
        # Mode xmltv: no station id; quotes in attributes escaped.
        self.assertEqual(
            lines[1],
            '#EXTINF:-1 channel-id="coax-1" tvg-id="coax-1" tvg-name="CNN \'Live\'" '
            'tvg-logo="http://logo/cnn.png" group-title="News" channel-number="101" tvg-chno="101",CNN \'Live\'')
        self.assertEqual(lines[2], "http://192.168.1.50:7780/stream/uuid-1.ts")
        self.assertEqual(
            lines[3],
            '#EXTINF:-1 channel-id="coax-2" tvg-id="coax-2" tvg-name="ESPN" tvg-logo="" '
            'group-title="Sports" channel-number="102" tvg-chno="102" tvc-guide-stationid="10179",ESPN')
        self.assertEqual(lines[4], "http://192.168.1.50:7780/stream/uuid-2.ts")
        self.assertEqual(
            lines[5],
            '#EXTINF:-1 channel-id="coax-4" tvg-id="coax-4" tvg-name="BBC One" tvg-logo="" '
            'group-title="UK" channel-number="104" tvg-chno="104" tvc-guide-stationid="50000",BBC One')
        self.assertTrue(text.endswith("\n"))

    def test_m3u_unnumbered_channel_has_no_tvg_chno(self):
        config = make_config()
        config["channels"][0]["number"] = ""
        text = output.m3u(config, "main")
        lines = text.splitlines()
        # Channel 1 (coax-1) should have no channel-number and no tvg-chno
        self.assertNotIn('channel-number="101"', lines[1])
        self.assertNotIn('tvg-chno=', lines[1])
        # Channel 2 (coax-2) should still have both
        self.assertIn('channel-number="102"', lines[3])
        self.assertIn('tvg-chno="102"', lines[3])

    def test_m3u_start_number_fills_tvg_chno(self):
        config = make_config()
        config["lineups"][0]["start_number"] = 5000
        text = output.m3u(config, "main")
        lines = text.splitlines()
        # Channel 2 (coax-2) is first in the lineup order, so it gets 5000
        self.assertIn('channel-number="5000" tvg-chno="5000"', lines[1])
        # Channel 1 (coax-1) is second in the lineup order, so it gets 5001
        self.assertIn('channel-number="5001" tvg-chno="5001"', lines[3])

    def test_m3u_tv_lineup_numbers_fill_tvg_chno(self):
        config = make_config()
        config["lineups"][0]["number_lineup"] = "X1"
        from app.guide import gracenote
        with mock.patch.object(gracenote, "lineup_numbers", return_value={"stations": {"10179": "205"}}), \
             mock.patch.object(gracenote, "cached_matcher", return_value=None):
            text = output.m3u(config, "main")
            lines = text.splitlines()
            # ESPN (coax-2) has station_id 10179, which maps to 205
            self.assertIn('channel-number="205" tvg-chno="205"', lines[3])

    def test_m3u_game_channel_and_bumped_channel_numbers(self):
        config = make_config()
        config["channels"][0]["number"] = "6000"
        with mock.patch("app.sports.channels.channels", return_value=[
            {"game_number": 6000, "name": "Game", "uuid": "uuid-game", "logo": "", "group": "", "streams": []}
        ]):
            text = output.m3u(config, "main")
            lines = text.splitlines()
            # Game channel should have tvg-id="coax-game-6000", channel-number="6000" tvg-chno="6000"
            game_line = [l for l in lines if "coax-game-6000" in l][0]
            self.assertIn('tvg-id="coax-game-6000"', game_line)
            self.assertIn('channel-number="6000" tvg-chno="6000"', game_line)
            self.assertIn('/stream/uuid-game.ts', text)
            # Channel 1 (coax-1) should be bumped above the 6000-6599 pool to 6600
            self.assertIn('channel-number="6600" tvg-chno="6600"', lines[1])

    def test_m3u_no_station_id_when_empty_or_none_mode(self):
        config = make_config()
        config["channels"][1]["guide"]["mode"] = "none"
        config["channels"][3]["guide"]["station_id"] = ""
        text = output.m3u(config, "main")
        self.assertNotIn("tvc-guide-stationid", text)

    def test_m3u_newlines_in_names_cannot_break_entries(self):
        config = make_config()
        config["channels"][1]["name"] = "ESPN\r\n#EXTINF:-1,evil"
        lines = output.m3u(config, "main").splitlines()
        self.assertEqual(len(lines), 7)
        self.assertTrue(lines[3].endswith(",ESPN #EXTINF:-1,evil"))

    def test_m3u_unknown_lineup(self):
        with self.assertRaises(KeyError):
            output.m3u(make_config(), "nope")

    def test_stream_url_contains_uuid_for_engine_matching(self):
        text = output.m3u(make_config(), "uk")
        self.assertIn("/stream/uuid-5.ts", text)

    def test_finish_keeps_an_identical_guide_and_its_mtime(self):
        """_LineupWriter.finish with bytes identical to the file in place leaves it untouched:
        an unchanged refresh must not bump the mtime every stamp-keyed consumer watches."""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "xmltv-main.xml")
            first = xmltv._LineupWriter(d, "main")
            first.channels.write('  <channel id="coax-1"></channel>\n')
            first.finish(path)
            with open(path, "rb") as f:
                built = f.read()
            stamp = os.stat(path).st_mtime_ns

            same = xmltv._LineupWriter(d, "main")
            same.channels.write('  <channel id="coax-1"></channel>\n')
            same.finish(path)
            self.assertEqual(os.stat(path).st_mtime_ns, stamp)     # not replaced
            with open(path, "rb") as f:
                self.assertEqual(f.read(), built)

            changed = xmltv._LineupWriter(d, "main")
            changed.channels.write('  <channel id="coax-2"></channel>\n')
            changed.finish(path)
            with open(path, "rb") as f:
                self.assertNotEqual(f.read(), built)               # a real change replaces

    def test_xmltv_path(self):
        with mock.patch.object(guide, "CACHE_DIR", "/data/cache"):
            self.assertEqual(output.xmltv_path("main"), "/data/cache/xmltv-main.xml")
        for bad in ("../etc", "a/b", "", ".hidden"):
            with self.assertRaises(ValueError):
                output.xmltv_path(bad)


if __name__ == "__main__":
    unittest.main()
