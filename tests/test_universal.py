"""CHANNELS_DVR=0: coax for any IPTV app and media server (plain M3U, XMLTV with coax's own channel list, an HDHomeRun
tuner per lineup), with every Channels DVR path off and the saved Channels DVR settings untouched."""

import ast
import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

os.environ.setdefault("COAX_SKIP_URL_CHECK", "1")

from app import config as configmod  # noqa: E402
from app import guide, universal  # noqa: E402
from app import server as servermod  # noqa: E402
from app.guide import output, xmltv  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "guide")
OFF = {"CHANNELS_DVR": "0"}
ON = {"CHANNELS_DVR": "1"}


def make_config():
    return {
        "server": {"port": 7780, "base_url": "http://192.168.1.50:7780"},
        "providers": [{"id": "p1", "name": "One", "type": "xtream", "xmltv_url": "http://p1.test/xmltv",
                       "max_streams": 0, "lines": [{"id": "l1", "max_streams": 1}, {"id": "l2", "max_streams": 2}]},
                      {"id": "p2", "name": "Two", "type": "m3u", "max_streams": 1, "enabled": False,
                       "lines": [{"id": "l1", "max_streams": 4}]}],
        "channels": [
            {"id": 1, "uuid": "uuid-1", "number": "", "name": "CNN", "group": "News", "logo": "http://logo/cnn.png",
             "enabled": True, "streams": [{"provider": "p1", "stream_id": "1"}],
             # matched to a Gracenote station: its XMLTV id was dropped, its stream's tvg-id stands in
             "guide": {"mode": "gracenote", "station_id": "58646", "xmltv_id": "", "xmltv_provider": ""}},
            {"id": 2, "uuid": "uuid-2", "number": "7", "name": "ESPN", "group": "Sports", "logo": "",
             "enabled": True, "streams": [{"provider": "p1", "stream_id": "2"}],
             "guide": {"mode": "xmltv", "station_id": "", "xmltv_id": "espn.us", "xmltv_provider": "p1"}},
            {"id": 3, "uuid": "uuid-3", "number": "", "name": "Local", "group": "", "logo": "",
             "enabled": True, "streams": [{"provider": "p1", "stream_id": "3"}],
             "guide": {"mode": "none", "station_id": "", "xmltv_id": "", "xmltv_provider": ""}},
        ],
        "lineups": [{"id": "main", "name": "Main", "guide": "gracenote", "channels": [1, 2, 3]}],
    }


class SwitchTest(unittest.TestCase):
    def test_default_is_channels_dvr(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CHANNELS_DVR", None)
            self.assertTrue(configmod.channels_dvr_available())
        for value in ("1", "yes", ""):
            with mock.patch.dict(os.environ, {"CHANNELS_DVR": value}):
                self.assertTrue(configmod.channels_dvr_available(), value)
        for value in ("0", "false", "off", " 0 "):
            with mock.patch.dict(os.environ, {"CHANNELS_DVR": value}):
                self.assertFalse(configmod.channels_dvr_available(), value)

    def test_dvr_url_hidden_when_off(self):
        cfg = {"channels_dvr": {"url": "http://dvr:8089/"}}
        with mock.patch.dict(os.environ, ON):
            self.assertEqual(configmod.dvr_url(cfg), "http://dvr:8089")
        with mock.patch.dict(os.environ, OFF):
            self.assertEqual(configmod.dvr_url(cfg), "")
            from app import channels_dvr
            with self.assertRaises(channels_dvr.DvrError) as err:
                channels_dvr.dvr_url(cfg)
            self.assertEqual(err.exception.status, 404)


class PlaylistTest(unittest.TestCase):
    def test_channels_dvr_m3u_unchanged_shape(self):
        text = output.m3u(make_config(), "main")
        self.assertIn('tvc-guide-stationid="58646"', text)
        self.assertNotIn("tvg-chno", text)
        self.assertTrue(text.startswith("#EXTM3U\n"))
        self.assertIn('channel-number=""', text)   # Channels DVR numbers it itself

    def test_universal_m3u(self):
        text = output.m3u_universal(make_config(), "main")
        lines = text.splitlines()
        self.assertEqual(lines[0], '#EXTM3U url-tvg="http://192.168.1.50:7780/output/xmltv/main.xml" '
                                   'x-tvg-url="http://192.168.1.50:7780/output/xmltv/main.xml"')
        self.assertNotIn("tvc-guide-stationid", text)
        # 7 is taken by ESPN; channels without a number follow the highest one, in lineup order
        self.assertIn('tvg-id="coax-1" tvg-name="CNN" tvg-chno="8" channel-number="8"', text)
        self.assertIn('tvg-chno="7"', text)
        self.assertIn('tvg-id="coax-3" tvg-name="Local" tvg-chno="9"', text)
        self.assertEqual(lines[2], "http://192.168.1.50:7780/stream/uuid-1.ts")

    def test_numbers_unique_and_start_number(self):
        cfg = make_config()
        cfg["channels"][0]["number"] = "7"   # two channels claim 7: the second gets a new one
        self.assertEqual([n for _c, n in output.numbered(cfg, "main")], ["7", "8", "9"])
        cfg["lineups"][0]["start_number"] = 500
        self.assertEqual([n for _c, n in output.numbered(cfg, "main")], ["500", "501", "502"])
        cfg["lineups"][0]["enabled"] = False
        self.assertEqual(output.numbered(cfg, "main"), [])

    def test_numbers_unique_by_value(self):
        cfg = make_config()
        cfg["channels"].append(dict(cfg["channels"][2], id=4, uuid="uuid-4"))
        cfg["lineups"][0]["channels"].append(4)
        for i, number in enumerate(("2", "02", "2.0", "")):
            cfg["channels"][i]["number"] = number
        # 02 and 2.0 are channel 2 again: they get new numbers; the first keeps the text it was typed with
        self.assertEqual([n for _c, n in output.numbered(cfg, "main")], ["2", "3", "4", "5"])
        cfg["channels"][0]["number"] = "1" * 400   # a number too long for a float does not break the playlist
        self.assertEqual([n for _c, n in output.numbered(cfg, "main")], ["1" * 400, "02", "3", "4"])
        self.assertIn('tvg-chno="02"', output.m3u_universal(cfg, "main"))
        # Subchannels compare by their parts, ATSC style: 5.1 and 5.10 are two channels, 5.01 is 5.1 again
        for i, number in enumerate(("5.1", "5.10", "5.01", "")):
            cfg["channels"][i]["number"] = number
        self.assertEqual([n for _c, n in output.numbered(cfg, "main")], ["5.1", "5.10", "6", "7"])
        self.assertIn('tvg-chno="5.10"', output.m3u_universal(cfg, "main"))
        self.assertEqual([x["GuideNumber"] for x in universal.lineup_json(cfg, "main")], ["5.1", "5.10", "6", "7"])
        # A number of 16 digits does not move the next free number
        for i, number in enumerate(("9" * 16, "5.10", "5.1", "")):
            cfg["channels"][i]["number"] = number
        self.assertEqual([n for _c, n in output.numbered(cfg, "main")], ["9" * 16, "5.10", "5.1", "6"])

    def test_server_serves_universal_m3u_only_when_off(self):
        app = servermod.App.__new__(servermod.App)
        cfg = make_config()
        with mock.patch.dict(os.environ, ON):
            self.assertIn("tvc-guide-stationid", servermod.App.lineup_m3u(app, cfg, "main"))
        with mock.patch.dict(os.environ, OFF):
            self.assertIn("tvg-chno", servermod.App.lineup_m3u(app, cfg, "main"))


class HdhrTest(unittest.TestCase):
    def test_device_id_checksum(self):
        ids = {universal.device_id(lid, "http://a:7780") for lid in ("main", "nfl", "x", "y", "z")}
        self.assertEqual(len(ids), 5)
        for did in ids:
            self.assertRegex(did, r"^[0-9A-F]{8}$")
            self.assertTrue(universal.device_id_valid(int(did, 16)))
        self.assertEqual(universal.device_id("main", "http://a:7780"), universal.device_id("main", "http://a:7780"))
        self.assertNotEqual(universal.device_id("main", "http://a:7780"), universal.device_id("main", "http://b:7780"))
        self.assertTrue(universal.device_id_valid(0x1063F9E0))   # a real HDHomeRun CONNECT DUO's id
        did = int(universal.device_id("main", "http://a:7780"), 16)
        self.assertFalse(universal.device_id_valid(did ^ 1))   # the last digit is the check digit

    def test_documents(self):
        cfg = make_config()
        patcher = mock.patch.object(universal, "install_salt", lambda: "salt")
        patcher.start()
        self.addCleanup(patcher.stop)
        d = universal.discover(cfg, "main")
        self.assertEqual(d["BaseURL"], "http://192.168.1.50:7780/hdhr/main")
        self.assertEqual(d["LineupURL"], "http://192.168.1.50:7780/hdhr/main/lineup.json")
        self.assertEqual(d["TunerCount"], 3)   # p1's two lines (1 + 2); p2 is switched off and unused
        # not an HDTC model: Emby and Jellyfin would offer every channel in seven transcode versions
        self.assertEqual((d["ModelNumber"], d["FirmwareName"]), ("HDHR5-4US", "hdhomerun5_atsc"))
        self.assertNotIn("hdtc", d["ModelNumber"].lower())
        lineup = universal.lineup_json(cfg, "main")
        self.assertEqual([(x["GuideNumber"], x["GuideName"]) for x in lineup], [("8", "CNN"), ("7", "ESPN"),
                                                                                ("9", "Local")])
        self.assertEqual(lineup[0]["URL"], "http://192.168.1.50:7780/stream/uuid-1.ts")
        xml = universal.device_xml(cfg, "main")
        root = ET.fromstring(xml)
        self.assertIn(d["DeviceID"], xml)
        self.assertEqual(root.findtext("{urn:schemas-upnp-org:device-1-0}URLBase"), d["BaseURL"])

    def test_tuners_html(self):
        """Emby's tuners.html reader: per line, tags stripped, split at the first "Channel"."""
        cfg = make_config()
        cfg["channels"][1]["name"] = "A&E <East>"

        def strip(line):   # HdHomerunHost.StripXML: drop everything from < to >
            out, tag = [], False
            for c in line:
                if c in "<>":
                    tag = c == "<"
                elif not tag:
                    out.append(c)
            return "".join(out)

        def parse(page):
            rows = []
            for line in page.splitlines():
                text = strip(line)
                if "Channel" in text:
                    at = text.lower().index("channel")
                    rows.append((text[:at - 1], text[at + 7:]))
            return rows

        idle = parse(universal.tuners_html(cfg, "main"))
        self.assertEqual(idle, [("Tuner 0", "none"), ("Tuner 1", "none"), ("Tuner 2", "none")])
        self.assertEqual(len(idle), universal.tuner_count(cfg, "main"))
        lines = [{"provider_id": "p1", "line_id": "l1", "channels": [{"id": 2, "name": "ESPN"}]},
                 {"provider_id": "p1", "line_id": "l2", "channels": [{"id": 99, "name": "not in the lineup"}]}]
        self.assertEqual(parse(universal.tuners_html(cfg, "main", lines)),
                         [("Tuner 0", "7 A&E East"), ("Tuner 1", "none"), ("Tuner 2", "none")])

    def test_tuner_count_respects_provider_cap(self):
        cfg = make_config()
        cfg["providers"][0]["max_streams"] = 2
        self.assertEqual(universal.tuner_count(cfg, "main"), 2)

    def test_tuner_count_for_unlimited_lines(self):
        cfg = make_config()
        cfg["providers"][0]["lines"] = [{"id": "l1", "max_streams": 0}]   # 0 = no limit (M3U providers' default)
        self.assertEqual(universal.tuner_count(cfg, "main"), universal.UNLIMITED_TUNERS)
        cfg["providers"][0]["max_streams"] = 3
        self.assertEqual(universal.tuner_count(cfg, "main"), 3)

    def test_device_id_survives_a_base_url_change(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(configmod, "DATA_DIR", d):
            cfg = make_config()
            first = universal.discover(cfg, "main")["DeviceID"]
            cfg["server"]["base_url"] = "http://10.0.0.9:7780"
            self.assertEqual(universal.discover(cfg, "main")["DeviceID"], first)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(configmod, "DATA_DIR", d):
            self.assertNotEqual(universal.discover(cfg, "main")["DeviceID"], first)   # another install

    def test_first_requests_at_once_agree_on_one_salt(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(configmod, "DATA_DIR", d):
            got = []
            threads = [threading.Thread(target=lambda: got.append(universal.install_salt())) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(set(got)), 1)
            self.assertTrue(got[0])


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved = configmod.DATA_DIR
        configmod.DATA_DIR = self.dir
        cfg = configmod.default_config()
        base = make_config()
        cfg["server"]["base_url"] = base["server"]["base_url"]
        cfg["channels_dvr"]["url"] = "http://192.168.1.50:8089"
        cfg["providers"] = [dict(configmod.default_provider(), id="p1", name="One", type="xtream",
                                 server="http://p1.test", lines=[dict(configmod.default_line(), id="l1",
                                                                      username="u", password="p")])]
        cfg["channels"] = [dict(configmod.default_channel(), **c) for c in base["channels"]]
        cfg["lineups"] = base["lineups"]
        with open(os.path.join(self.dir, "config.json"), "w") as f:
            json.dump(cfg, f)
        self.store = configmod.ConfigStore(os.path.join(self.dir, "config.json"))
        self.store.load()
        self.app = servermod.App(self.store, None, servermod.RingLogHandler(50))
        self.httpd = servermod.make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        configmod.DATA_DIR = self.saved
        shutil.rmtree(self.dir)

    def call(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        return r.status, (json.loads(raw) if r.getheader("Content-Type", "").startswith("application/json") else raw)

    def test_hdhr_only_when_off(self):
        with mock.patch.dict(os.environ, ON):
            self.assertEqual(self.call("GET", "/hdhr/main/discover.json")[0], 404)
            self.assertEqual(self.call("GET", "/hdhr/main/tuners.html")[0], 404)
        with mock.patch.dict(os.environ, OFF):
            status, body = self.call("GET", "/hdhr/main/discover.json")
            self.assertEqual(status, 200)
            self.assertEqual(body["LineupURL"], "http://192.168.1.50:7780/hdhr/main/lineup.json")
            status, body = self.call("GET", "/hdhr/main/lineup.json")
            self.assertEqual((status, len(body)), (200, 3))
            self.assertEqual(self.call("GET", "/hdhr/main/lineup_status.json")[1]["ScanInProgress"], 0)
            status, body = self.call("GET", "/hdhr/main/device.xml")
            self.assertEqual(status, 200)
            self.assertIn(b"<URLBase>http://192.168.1.50:7780/hdhr/main</URLBase>", body)
            tuners = self.call("GET", "/hdhr/main/discover.json")[1]["TunerCount"]
            status, body = self.call("GET", "/hdhr/main/tuners.html")
            self.assertEqual(status, 200)
            self.assertEqual(body.count(b" Channel</td><td>none</td></tr>\n"), tuners)   # the hub is off: all idle
            # Plex posts the scan as a form: no JSON body rule for the tuner
            self.assertEqual(self.call("POST", "/hdhr/main/lineup.post?scan=start", body=b"x=1",
                                       headers={"Content-Type": "application/x-www-form-urlencoded"})[0], 200)
            self.assertEqual(self.call("POST", "/hdhr/main/lineup.post?scan=start")[0], 200)
            self.assertEqual(self.call("GET", "/hdhr/nope/discover.json")[0], 404)

    def test_channels_dvr_routes_and_settings_when_off(self):
        with mock.patch.dict(os.environ, OFF):
            status, cfg = self.call("GET", "/api/config")
            self.assertFalse(cfg["channels_dvr_available"])
            self.assertEqual(cfg["channels_dvr"]["url"], "http://192.168.1.50:8089")   # kept for switching back
            self.assertEqual(self.call("GET", "/api/lineups/main/dvr")[0], 404)
            self.assertEqual(self.call("POST", "/api/lineups/main/dvr", body=b"{}",
                                       headers={"Content-Type": "application/json"})[0], 404)
            self.assertEqual(self.call("GET", "/api/gracenote/search?q=cnn")[0], 404)
            # every lineup's guide is its XMLTV; the saved setting stays for Channels DVR
            self.assertEqual(self.call("GET", "/api/lineups")[1]["lineups"][0]["guide"], "xmltv")
            self.call("PUT", "/api/lineups/main", body=json.dumps({"guide": "xmltv", "name": "Main 2"}).encode(),
                      headers={"Content-Type": "application/json"})
            saved = self.store.get()["lineups"][0]
            self.assertEqual((saved["guide"], saved["name"]), ("gracenote", "Main 2"))
            # Auto-match: backups only, and no guide error
            status, res = self.call("POST", "/api/automatch", body=json.dumps({"ids": [1]}).encode(),
                                    headers={"Content-Type": "application/json"})
            self.assertEqual(status, 200)
            self.assertNotIn("guide_error", res["1"])
        with mock.patch.dict(os.environ, ON):
            self.assertTrue(self.call("GET", "/api/config")[1]["channels_dvr_available"])
            self.assertEqual(self.call("GET", "/api/lineups")[1]["lineups"][0]["guide"], "gracenote")

    def test_channels_dvr_on_demand_choices_stay_as_they_are_when_off(self):
        json_type = {"Content-Type": "application/json"}
        draft = self.app.ondemand_draft
        with draft.lock:
            draft.write({"p1": {"m:1": "add"}}, "then")
        before = self.store.get()["providers"][0]["vod"]
        with mock.patch.dict(os.environ, OFF):
            status, body = self.call("GET", "/api/ondemand/draft")
            self.assertEqual((status, body["pending"]), (200, {}))    # not shown...
            status, body = self.call("PUT", "/api/ondemand/draft", body=json.dumps(
                {"rev": body["rev"], "pending": {}}).encode(), headers=json_type)
            self.assertEqual(status, 200)
            self.assertEqual(draft.changes("channels"), {"p1": {"m:1": "add"}})   # ...not overwritten...
            status, body = self.call("POST", "/api/ondemand/save", body=json.dumps({"rev": body["rev"]}).encode(),
                                     headers=json_type)
            self.assertEqual((status, body["added"]), (200, 0))
            self.assertEqual(draft.changes("channels"), {"p1": {"m:1": "add"}})   # ...not applied or cleared
            self.assertEqual(self.store.get()["providers"][0]["vod"], before)
            self.assertEqual(self.call("POST", "/api/ondemand/add-all", body=json.dumps(
                {"provider": "p1", "kind": "movies", "group": "G", "on": True, "dest": "channels"}).encode(),
                headers=json_type)[0], 400)

    def test_channels_report_the_tvg_id_standing_in_for_a_station(self):
        streams = {"1": {"tvg_id": "cnn.us"}}
        with mock.patch("app.providers.catalog.find_stream", lambda pid, sid: streams.get(str(sid))):
            with mock.patch.dict(os.environ, OFF):
                channels = {c["id"]: c for c in self.call("GET", "/api/channels")[1]["channels"]}
                self.assertEqual(channels[1]["stream_tvg_id"], "cnn.us")
                self.assertEqual(channels[3]["stream_tvg_id"], "")
            with mock.patch.dict(os.environ, ON):   # the Channels DVR answer is unchanged
                self.assertNotIn("stream_tvg_id", self.call("GET", "/api/channels")[1]["channels"][0])

    def test_deleting_a_provider_drops_its_on_demand_lists_when_off(self):
        lists = os.path.join(self.dir, "cache", "vod-p1.json")
        os.makedirs(os.path.dirname(lists), exist_ok=True)
        Path(lists).write_text("{}")
        with mock.patch.dict(os.environ, OFF), mock.patch("app.providers.vod.cache_path", lambda pid, suffix="":
                                                          os.path.join(self.dir, "cache", "vod-%s%s.json" % (pid, suffix))):
            self.assertEqual(self.call("DELETE", "/api/providers/p1?force=1")[0], 200)
        self.assertFalse(os.path.exists(lists))


class GuideTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for target, attr, value in ((guide, "CACHE_DIR", self.tmp.name),
                                    (xmltv, "provider_xmltv_url", lambda p: p.get("xmltv_url", ""))):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def refresh(self, env, cfg):
        def download(url, dest, ua=""):
            shutil.copyfile(os.path.join(FIXTURES, "provider1.xml"), dest)
        streams = {"1": {"tvg_id": "cnn.us"}, "2": {"tvg_id": "espn.us"}, "3": {}}
        with mock.patch.dict(os.environ, env), mock.patch.object(xmltv, "download", download), \
                mock.patch("app.providers.catalog.find_stream", lambda pid, sid: streams.get(str(sid))):
            xmltv.refresh(cfg)
        return ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml")).getroot()

    def test_channels_dvr_guide_unchanged(self):
        root = self.refresh(ON, make_config())
        # a Gracenote lineup: the station channel's guide comes from Channels DVR; only the XMLTV channel is listed,
        # with the provider's own channel element (no coax numbers)
        self.assertEqual([c.get("id") for c in root.findall("channel")], ["coax-2"])
        self.assertEqual([n.text for n in root.find("channel").findall("display-name")], ["ESPN & More"])
        self.assertIsNone(root.find("channel/lcn"))
        self.assertEqual(sorted(p.get("channel") for p in root.findall("programme")), ["coax-2"])

    def test_universal_guide(self):
        root = self.refresh(OFF, make_config())
        channels = {c.get("id"): c for c in root.findall("channel")}
        self.assertEqual(sorted(channels), ["coax-1", "coax-2", "coax-3"])   # every channel, guide or not
        cnn = channels["coax-1"]
        self.assertEqual([n.text for n in cnn.findall("display-name")], ["CNN", "8", "8 CNN"])
        self.assertEqual(cnn.findtext("lcn"), "8")
        self.assertEqual(cnn.find("icon").get("src"), "http://logo/cnn.png")
        programmes = sorted(p.get("channel") for p in root.findall("programme"))
        # CNN (station only) gets its stream's tvg-id; ESPN its XMLTV id; Local has none
        self.assertEqual(programmes, ["coax-1", "coax-2"])

    def test_control_characters_never_break_the_guide_or_playlist(self):
        cfg = make_config()
        cfg["channels"][0].update(name="CNN\x0b\x00", logo="http://logo/\x01cnn.png")
        cfg["lineups"][0]["name"] = "Main\x0b"
        root = self.refresh(OFF, cfg)   # parses
        cnn = root.find("channel[@id='coax-1']")
        self.assertEqual([n.text for n in cnn.findall("display-name")], ["CNN", "8", "8 CNN"])
        self.assertEqual(cnn.find("icon").get("src"), "http://logo/cnn.png")
        text = output.m3u_universal(cfg, "main")
        self.assertIn('tvg-name="CNN"', text)
        self.assertIn(",CNN\n", text)
        with mock.patch.object(universal, "install_salt", lambda: "salt"):
            device = ET.fromstring(universal.device_xml(cfg, "main"))
        self.assertEqual(device.findtext("{urn:schemas-upnp-org:device-1-0}device/"
                                         "{urn:schemas-upnp-org:device-1-0}friendlyName"), "coax Main")
        # A name of control characters alone is no name: no empty display-name, no "8 " with a trailing space
        cfg["channels"][0]["name"] = "\x0b\x01"
        cnn = self.refresh(OFF, cfg).find("channel[@id='coax-1']")
        self.assertEqual([n.text for n in cnn.findall("display-name")], ["8", "8"])

    def test_event_entries_lose_control_characters_in_both_modes(self):
        # Event channel names come from the provider's stream names; _add_events runs with Channels DVR on and off.
        from app.guide import events

        def made():
            bad = ET.Element("channel", id="coax-3")
            ET.SubElement(bad, "display-name").text = "NHL 06\x0b: Rangers\x00"
            good = ET.Element("channel", id="coax-4")
            ET.SubElement(good, "display-name").text = "NHL 07: Bruins & Kings <4K> \u00e9"
            program = ET.Element("programme", start="20261030190000 +0000", stop="20261030220000 +0000",
                                 channel="coax-3")
            ET.SubElement(program, "title").text = "Rangers\x01 vs Bruins"
            return [bad, good], [program]
        good = made()[0][1]
        good.tail = "\n"
        good = "  " + ET.tostring(good, encoding="unicode")
        for env in (ON, OFF):
            writer = xmltv._LineupWriter(self.tmp.name, "main")
            self.addCleanup(writer.discard)
            with mock.patch.dict(os.environ, env), mock.patch.object(events, "entries", lambda *a, **k: made()):
                xmltv._add_events(make_config(), "main", writer, None)
            writer.channels.flush()
            writer.programmes.flush()
            channels = Path(writer.channels_path).read_text(encoding="utf-8")
            programmes = Path(writer.programmes_path).read_text(encoding="utf-8")
            root = ET.fromstring("<tv>" + channels + programmes + "</tv>")   # parses
            self.assertEqual(root.findtext("channel[@id='coax-3']/display-name"), "NHL 06: Rangers", env)
            self.assertEqual(root.findtext("programme/title"), "Rangers vs Bruins", env)
            self.assertIn(good, channels, env)   # a valid name is written byte for byte as before
            self.assertEqual((writer.channel_count, writer.programme_count), (2, 1))

    def test_a_feed_that_breaks_partway_keeps_the_previous_programs(self):
        cfg = make_config()
        text = Path(FIXTURES, "provider1.xml").read_text(encoding="utf-8")
        extra = "".join('<programme start="202610271%d0000 +0000" stop="202610271%d3000 +0000" channel="cnn.us">'
                        "<title>More</title></programme>" % (n, n) for n in (3, 4))
        full = text.replace("</tv>", extra + "</tv>")
        cut = text[:text.index("</programme>") + len("</programme>")]   # one program of CNN, then the file ends
        streams = {"1": {"tvg_id": "cnn.us"}, "2": {"tvg_id": "espn.us"}, "3": {}}

        def refresh(body):
            with mock.patch.dict(os.environ, OFF), \
                    mock.patch.object(xmltv, "download", lambda url, dest, ua="": Path(dest).write_text(body, encoding="utf-8")), \
                    mock.patch("app.providers.catalog.find_stream", lambda pid, sid: streams.get(str(sid))):
                xmltv.refresh(cfg)
            root = ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml")).getroot()
            return sum(p.get("channel") == "coax-1" for p in root.findall("programme"))
        self.assertEqual(refresh(full), 3)
        self.assertEqual(refresh(cut), 3)

    def test_a_failed_source_does_not_freeze_an_event_channels_airings(self):
        import datetime
        from app.guide import events
        cfg = make_config()
        # Local is an event channel whose XMLTV id its feed does not carry: its programs are coax's event entries
        cfg["channels"][2]["guide"].update(mode="xmltv", xmltv_id="local.us", xmltv_provider="p1")
        streams = {"1": {"tvg_id": "cnn.us"}, "2": {"tvg_id": "espn.us"}, "3": {"name": "NHL 06: NO EVENT"}}
        now = datetime.datetime(2026, 10, 30, 16, 0, tzinfo=datetime.timezone.utc)

        def refresh(download):
            def no_espn(url):
                raise OSError("offline")
            with mock.patch.dict(os.environ, OFF), mock.patch.object(xmltv, "download", download), \
                    mock.patch.object(events, "clock", lambda: now), mock.patch.object(events, "_espn_json", no_espn), \
                    mock.patch("app.providers.catalog.find_stream", lambda pid, sid: streams.get(str(sid))):
                xmltv.refresh(cfg)
            root = ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml")).getroot()
            return [p.findtext("title") for p in root.findall("programme") if p.get("channel") == "coax-3"]

        def good(url, dest, ua=""):
            shutil.copyfile(os.path.join(FIXTURES, "provider1.xml"), dest)

        def fails(url, dest, ua=""):
            raise OSError("404")
        self.assertEqual(refresh(good), ["No event scheduled"])
        # The slot gets a game while the feed is down: the guide shows the game, not the old filler.
        streams["3"]["name"] = "NHL 06: Rangers vs Bruins @ 30 Oct 07:00 PM ET"
        titles = refresh(fails)
        self.assertNotEqual(titles, ["No event scheduled"])
        self.assertEqual(titles.count("No event scheduled"), 1)   # only the filler after the game
        self.assertTrue(any((t or "").startswith("Up next: Rangers") for t in titles), titles)

    def test_a_failed_source_keeps_the_programs_of_an_undated_event_channel(self):
        # CNN's stream name is a game with a time and no day: without Channels DVR's guide coax cannot place it and
        # writes no event entries for it, so its feed's programs stand, and stay while the feed is down.
        cfg = make_config()
        streams = {"1": {"tvg_id": "cnn.us", "name": "NHL 09: Rangers vs Bruins 7:00 PM ET"}, "2": {"tvg_id": "espn.us"},
                   "3": {}}

        def refresh(download):
            with mock.patch.dict(os.environ, OFF), mock.patch.object(xmltv, "download", download), \
                    mock.patch("app.providers.catalog.find_stream", lambda pid, sid: streams.get(str(sid))):
                xmltv.refresh(cfg)
            root = ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml")).getroot()
            return [p.findtext("title") for p in root.findall("programme") if p.get("channel") == "coax-1"]

        def good(url, dest, ua=""):
            shutil.copyfile(os.path.join(FIXTURES, "provider1.xml"), dest)

        def fails(url, dest, ua=""):
            raise OSError("404")
        before = refresh(good)
        self.assertTrue(before)
        self.assertEqual(refresh(fails), before)

    def test_station_channel_takes_the_tvg_id_of_a_stream_that_can_play(self):
        channel = {"streams": [{"provider": "off", "stream_id": "1"}, {"provider": "p1", "stream_id": "2", "disabled": True},
                               {"provider": "p1", "stream_id": "3"}, {"provider": "p1", "stream_id": "4"}]}
        streams = {"1": {"tvg_id": "off.us"}, "2": {"tvg_id": "disabled.us"}, "3": {}, "4": {"tvg_id": "good.us"}}
        with mock.patch("app.providers.catalog.find_stream", lambda pid, sid: streams.get(str(sid))):
            self.assertEqual(universal.stream_tvg_id(channel, {"off"}), ("good.us", "p1"))
            self.assertEqual(universal.stream_tvg_id({"streams": []}), ("", ""))

    def test_guide_syncer_downloads_only_when_sources_change(self):
        cfg = make_config()

        class Store:
            listeners = []

            def get(self):
                return cfg
        refreshes, relists = [], []
        with mock.patch.dict(os.environ, OFF), \
                mock.patch("app.providers.catalog.find_stream", lambda pid, sid: {}):
            sync = universal.GuideSyncer(Store(), refresh=refreshes.append, relist=relists.append, start=False)
            self.assertIsNone(sync.sync())
            cfg["channels"][2]["name"] = "Local 2"            # a rename: channel list only, no download
            cfg["channels"][1]["number"] = "70"               # renumbering too
            self.assertEqual(sync.sync(), "relist")
            self.assertIsNone(sync.sync())
            cfg["channels"][2]["guide"]["xmltv_id"] = "local.us"   # a new guide id: the feeds are read again
            self.assertEqual(sync.sync(), "refresh")
            cfg["lineups"][0]["channels"] = [1, 2]            # a channel leaves the lineup
            self.assertEqual(sync.sync(), "refresh")
        self.assertEqual((len(refreshes), len(relists)), (2, 1))

    def test_relist_rewrites_channels_and_keeps_programs_without_download(self):
        cfg = make_config()
        self.refresh(OFF, cfg)
        cfg["channels"][0]["name"] = "CNN International"
        cfg["lineups"][0]["start_number"] = 100
        cfg["lineups"][0]["channels"] = [1, 3]   # ESPN leaves: its programs go too

        def no_download(*a, **k):
            raise AssertionError("relist must not download")
        with mock.patch.dict(os.environ, OFF), mock.patch.object(xmltv, "download", no_download), \
                mock.patch("app.providers.catalog.find_stream", lambda pid, sid: {}):
            self.assertEqual(xmltv.relist(cfg), ["main"])
        root = ET.parse(os.path.join(self.tmp.name, "xmltv-main.xml")).getroot()
        channels = {c.get("id"): c for c in root.findall("channel")}
        self.assertEqual(sorted(channels), ["coax-1", "coax-3"])
        self.assertEqual([n.text for n in channels["coax-1"].findall("display-name")],
                         ["CNN International", "100", "100 CNN International"])
        self.assertEqual(sorted({p.get("channel") for p in root.findall("programme")}), ["coax-1"])

    def test_a_failed_source_never_empties_or_freezes_the_lineups_guide(self):
        cfg = make_config()
        cfg["xmltv_sources"] = [{"id": "src", "name": "Feed", "url": "http://feed.test/x.xml"}]

        def fails_on_p1(url, dest, ua=""):
            if "p1.test" in url:
                raise OSError("404")
            shutil.copyfile(os.path.join(FIXTURES, "provider1.xml"), dest)
        streams = {"1": {"tvg_id": "cnn.us"}, "2": {"tvg_id": "espn.us"}, "3": {}}

        def refresh(config, download):
            with mock.patch.dict(os.environ, OFF), mock.patch.object(xmltv, "download", download), \
                    mock.patch("app.providers.catalog.find_stream", lambda pid, sid: streams.get(str(sid))):
                return xmltv.refresh(config)

        def good(url, dest, ua=""):
            shutil.copyfile(os.path.join(FIXTURES, "provider1.xml"), dest)
        path = os.path.join(self.tmp.name, "xmltv-main.xml")
        # A fresh install whose provider answers 404: every channel is still listed, for apps to match by number.
        result = refresh(cfg, fails_on_p1)
        root = ET.parse(path).getroot()
        self.assertEqual(sorted(c.get("id") for c in root.findall("channel")), ["coax-1", "coax-2", "coax-3"])
        self.assertEqual(root.findall("programme"), [])
        self.assertFalse(result["lineups"]["main"]["ok"])
        # With a guide built earlier: the channels of the failed source keep their programs...
        refresh(cfg, good)
        kept = sum(p.get("channel") == "coax-1" for p in ET.parse(path).getroot().findall("programme"))
        self.assertGreater(kept, 0)
        # ...while a rename shows and a channel on a source that works gets its new programs, not frozen by the other.
        cfg["channels"][0]["name"] = "CNN International"
        cfg["channels"][1]["guide"]["xmltv_provider"] = "src"
        refresh(cfg, fails_on_p1)
        root = ET.parse(path).getroot()
        self.assertEqual(root.find("channel[@id='coax-1']").findtext("display-name"), "CNN International")
        self.assertEqual(sum(p.get("channel") == "coax-1" for p in root.findall("programme")), kept)
        self.assertGreater(sum(p.get("channel") == "coax-2" for p in root.findall("programme")), 0)
        # Channels DVR is unchanged: a failed source keeps the whole previous file.
        cfg["channels"][1]["guide"]["xmltv_provider"] = "p1"
        before = Path(path).read_text(encoding="utf-8")
        with mock.patch.dict(os.environ, ON), mock.patch.object(xmltv, "download", fails_on_p1), \
                mock.patch("app.providers.catalog.find_stream", lambda pid, sid: streams.get(str(sid))):
            xmltv.refresh(cfg)
        self.assertEqual(Path(path).read_text(encoding="utf-8"), before)


class SwitchingBackTest(unittest.TestCase):
    """Channels DVR read the plain playlist while coax ran with CHANNELS_DVR=0: it gets the station IDs back by itself."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        patcher = mock.patch.object(configmod, "DATA_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def syncer(self, results, there=None):
        calls = []

        class Syncer:
            lock = threading.RLock()
            baseline = {"b": {"m3u": "x"}, "c": {"m3u": "x"}, "d": {"m3u": "x"}}

            class store:
                @staticmethod
                def get():
                    return {"lineups": [{"id": "a"}, {"id": "b", "dvr": {"key": "x"}}, {"id": "c", "dvr": {"key": "y"}},
                                        {"id": "d", "dvr": {"key": "z"}}]}

            @staticmethod
            def _sync(cfg, lineup_id, force, rebuilt):
                self.assertTrue(force)
                self.assertNotIn(lineup_id, Syncer.baseline)   # so the source's settings are written again
                rebuilt.append(lineup_id)
                calls.append((lineup_id, len(rebuilt)))
                return {"ok": results.pop(0)}
        patcher = mock.patch("app.channels_dvr.status", there or (lambda cfg, lid: {"in_dvr": True, "error": ""}))
        patcher.start()
        self.addCleanup(patcher.stop)
        return Syncer, calls

    def test_sources_reload_once_after_running_without_channels_dvr(self):
        from app import channels_dvr
        s, calls = self.syncer([True, True, True])
        self.assertIsNone(channels_dvr.push_after_universal(s, False))   # an ordinary start does nothing
        self.assertEqual(calls, [])
        channels_dvr.note_universal()
        channels_dvr.push_after_universal(s, False).join(5)
        self.assertEqual(calls, [("b", 1), ("c", 2), ("d", 3)])          # one list for the XMLTV rebuild: rebuilt once
        self.assertIsNone(channels_dvr.push_after_universal(s, False))   # once

    def test_a_source_deleted_in_channels_dvr_stays_deleted_and_does_not_repeat(self):
        from app import channels_dvr
        s, calls = self.syncer([True, True], lambda cfg, lid: {"in_dvr": lid != "c", "error": ""})
        channels_dvr.note_universal()
        channels_dvr.push_after_universal(s, False).join(5)
        self.assertEqual([c[0] for c in calls], ["b", "d"])
        self.assertIsNone(channels_dvr.push_after_universal(s, False))

    def test_a_dvr_that_is_down_is_tried_at_the_next_start(self):
        from app import channels_dvr
        answers = [{"in_dvr": False, "error": "could not reach"}]
        s, calls = self.syncer([True, True, True],
                               lambda cfg, lid: answers.pop() if answers else {"in_dvr": True, "error": ""})
        channels_dvr.note_universal()
        channels_dvr.push_after_universal(s, False).join(5)
        self.assertEqual(calls, [])
        channels_dvr.push_after_universal(s, False).join(5)
        self.assertEqual(len(calls), 3)
        self.assertIsNone(channels_dvr.push_after_universal(s, False))

    def test_an_error_while_reloading_is_logged_and_tried_at_the_next_start(self):
        from app import channels_dvr

        def breaks(cfg, lid):
            raise RuntimeError("unexpected")
        s, _calls = self.syncer([True, True, True], breaks)
        channels_dvr.note_universal()
        uncaught = []
        with mock.patch.object(threading, "excepthook", uncaught.append), \
                self.assertLogs(channels_dvr.log, "ERROR") as logged:
            channels_dvr.push_after_universal(s, False).join(5)
        self.assertEqual(uncaught, [])
        self.assertEqual(str(logged.records[0].exc_info[1]), "unexpected")
        self.assertTrue(os.path.exists(channels_dvr._universal_mark()))   # the mark stays


class OnDemandListsTest(unittest.TestCase):
    """With CHANNELS_DVR=0 the Channels DVR sync is off, but Plex, Jellyfin and Emby still need fresh movie and series
    lists: new titles of an Add all group must keep arriving."""

    def setUp(self):
        from app import vod as vodlib
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.provider = {"id": "p1", "type": "xtream", "refresh_hours": 24, "lines": [], "vod": {"movies": ["G"]}}
        providers = self.providers = [self.provider]

        class Store:
            def get(self):
                return {"providers": list(providers)}
        self.lib = vodlib.Library(Store(), self.dir, imports_dir=self.dir, dvr_call=lambda *a: {})

    def read(self, summary):
        calls = []
        with mock.patch("app.providers.vod.summary", lambda pid: summary), \
                mock.patch("app.providers.vod.refresh", lambda provider: calls.append(provider["id"])):
            self.lib.refresh_catalogs()
        return calls

    def test_lists_are_read_when_missing_or_old_and_only_then(self):
        from app.providers import catalog
        fresh = {"fetched_at": catalog.now_iso()}
        self.assertEqual(self.read(fresh), [])
        self.assertEqual(self.read({"fetched_at": "2020-01-01T00:00:00Z"}), ["p1"])
        self.assertEqual(self.read({"fetched_at": "2020-01-01T00:00:00Z"}), [])   # just tried: not every minute
        self.lib._catalog_tried["p1"] -= 3600                                     # an old list: its hours, not minutes
        self.assertEqual(self.read({"fetched_at": "2020-01-01T00:00:00Z"}), [])
        self.lib._catalog_tried["p1"] -= 24 * 3600
        self.assertEqual(self.read({"fetched_at": "2020-01-01T00:00:00Z"}), ["p1"])
        self.lib._catalog_tried["p1"] -= 601                                      # never read: 10 minutes
        self.assertEqual(self.read(None), ["p1"])
        self.lib._catalog_tried.clear()
        self.provider["refresh_hours"] = 0                                        # refreshed by hand: not when old
        self.assertEqual(self.read({"fetched_at": "2020-01-01T00:00:00Z"}), [])
        self.assertEqual(self.read({"movies": []}), [])                         # nor an old summary without a date

    def test_nothing_read_for_a_provider_off_or_without_available_groups(self):
        self.provider["enabled"] = False
        self.assertEqual(self.read(None), [])
        self.provider["enabled"] = True
        self.provider["vod"] = {}
        self.assertEqual(self.read(None), [])

    def test_a_provider_deleted_while_its_lists_are_read_leaves_no_files(self):
        forgotten = []

        def deleted_meanwhile(provider):
            self.providers.clear()   # the server deletes it and forgets its files; then the read saves them
        for read in (deleted_meanwhile, lambda provider: None):
            self.lib._catalog_tried.clear()
            self.providers[:] = [self.provider]
            with mock.patch("app.providers.vod.summary", lambda pid: None), \
                    mock.patch("app.providers.vod.refresh", read), \
                    mock.patch("app.providers.vod.forget", forgotten.append):
                self.lib.refresh_catalogs()
        self.assertEqual(forgotten, ["p1"])   # only the deleted one

    def test_a_failure_never_escapes(self):
        def fails(provider):
            raise OSError("down")
        with mock.patch("app.providers.vod.summary", lambda pid: None), mock.patch("app.providers.vod.refresh", fails):
            self.lib.refresh_catalogs()
        self.assertEqual(self.lib.running, {})


ENGINE_DIR = Path(__file__).resolve().parent.parent / "app" / "engine"


def engine_parts(name, wanted, env):
    tree = ast.parse((ENGINE_DIR / (name + ".py")).read_text())
    nodes = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in wanted) or
             (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in wanted for t in n.targets))]
    ns = {"os": os}
    with mock.patch.dict(os.environ, env):
        exec(compile(ast.Module(body=nodes, type_ignores=[]), name, "exec"), ns)
    return ns


class EngineTest(unittest.TestCase):
    def test_hls_join_depth(self):
        segs = list(range(12))
        for env, n in ((ON, 6), (OFF, 3)):
            ns = engine_parts("hlsloop", {"UNIV", "JOIN", "join"}, env)
            ns.update(tgt=10.0, dep=0.0)
            self.assertEqual(ns["join"](segs), segs[-n:], env)
            self.assertEqual(ns["dep"], n * 10.0)

    def test_short_segments_never_switch_on_a_hiccup_without_channels_dvr(self):
        for tgt, off_hold, on_cush in ((2.0, 12.0, 6.0), (4.0, 12.0, 12.0), (10.0, 26.0, 30.0)):
            for env, want in ((OFF, off_hold), (ON, on_cush)):
                ns = engine_parts("hlsloop", {"UNIV", "JOIN", "HOLD", "clcap", "cushlim", "holdoff", "join"}, env)
                ns.update(tgt=tgt, dep=0.0, CL=4.0, xb=0.0)
                ns["join"](list(range(60)))
                self.assertEqual(ns["holdoff"](), want, (tgt, env))
                self.assertEqual(ns["holdoff"]() == ns["cushlim"](), env is ON or tgt == 10.0)   # Channels DVR: as before

    def test_switch_parsed_in_both_engines(self):
        for name in ("hlsloop", "tsloop"):
            self.assertTrue(engine_parts(name, {"UNIV"}, OFF)["UNIV"])
            self.assertFalse(engine_parts(name, {"UNIV"}, ON)["UNIV"])
            source = (ENGINE_DIR / (name + ".py")).read_text()
            self.assertIn("TRANSCODE and not UNIV", source)   # no slow-play refill without Channels DVR
            self.assertIn("    if UNIV:\n        log(\"viewer buffer: off (CHANNELS_DVR=0", source)


if __name__ == "__main__":
    unittest.main()
