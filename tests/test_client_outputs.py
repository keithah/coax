"""Xtream Codes output (player_api.php, get.php, xmltv.php, /live/...) against the real server and guide modules."""
import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock

from app import auth
from app import config as configmod
from app import guide
from app import server as servermod
from app.guide import xmltv
from tests.test_server_api import StubHub

GUIDE = '<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax">\n%s</tv>\n'


class XcOutputTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved = guide.CACHE_DIR
        guide.CACHE_DIR = os.path.join(self.dir, "cache")
        os.makedirs(guide.CACHE_DIR)
        self.store = configmod.ConfigStore(os.path.join(self.dir, "config.json"))
        self.store.load()

        def mutate(cfg):
            cfg["server"]["base_url"] = "http://coax:7780"
            for name, group, number in (("One", "News", "5"), ("Two", "Sports", "6"), ("Three", "", "7.1")):
                cfg["channels"].append(configmod.new_channel(cfg, {"name": name, "group": group, "number": number,
                                                                   "logo": "http://logo/%s.png" % name}))
            cfg["lineups"] = [{"id": "main", "name": "Main", "guide": "xmltv", "channels": [1, 2]},
                              {"id": "ev", "name": "Events", "guide": "xmltv", "channels": [2, 3]},
                              {"id": "off", "name": "Off", "guide": "xmltv", "channels": [1], "enabled": False}]
        self.store.update(mutate)
        self.app = servermod.App(self.store, StubHub(self.store.get), servermod.RingLogHandler(50))
        self.httpd = servermod.make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        guide.CACHE_DIR = self.saved
        shutil.rmtree(self.dir)

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        conn.request("GET", path)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        return res.status, json.loads(raw) if res.getheader("Content-Type", "").startswith("application/json") else raw

    def test_player_api(self):
        status, info = self.get("/player_api.php?username=u&password=p")
        self.assertEqual(status, 200)
        self.assertEqual(info["user_info"]["auth"], 1)
        self.assertEqual((info["server_info"]["url"], info["server_info"]["port"]), ("coax", "7780"))
        _, cats = self.get("/player_api.php?username=u&password=p&action=get_live_categories")
        self.assertEqual([c["category_name"] for c in cats], ["News", "Sports", "Other"])
        _, streams = self.get("/player_api.php?username=u&password=p&action=get_live_streams")
        # Each channel once, first lineup first; the switched-off lineup adds nothing; "7.1" is not a whole number.
        self.assertEqual([(s["stream_id"], s["num"], s["epg_channel_id"]) for s in streams],
                         [(1, 5, "coax-1"), (2, 6, "coax-2"), (3, 3, "coax-3")])
        sports = cats[1]["category_id"]
        _, only = self.get("/player_api.php?username=u&password=p&action=get_live_streams&category_id=" + sports)
        self.assertEqual([s["name"] for s in only], ["Two"])
        self.assertEqual(self.get("/player_api.php?username=u&password=p&action=get_vod_streams")[1], [])

    def test_m3u_and_stream(self):
        status, body = self.get("/get.php?username=u&password=p%2Fx&type=m3u_plus&output=ts")
        self.assertEqual(status, 200)
        self.assertIn(b'tvg-chno="7.1" group-title="Other",Three', body)
        self.assertIn(b"http://coax:7780/live/u/p%2Fx/3.ts", body)
        status, body = self.get("/live/u/p%2Fx/3.ts")
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"G" * 188))
        self.assertEqual(self.get("/live/u/p/99.ts")[0], 404)

    def test_remote_needs_account(self):
        with mock.patch.object(auth, "is_local_ip", return_value=False):
            self.assertEqual(self.get("/player_api.php?username=Keith&password=nope")[1], {"user_info": {"auth": 0}})
            self.assertEqual(self.get("/get.php?username=Keith&password=nope")[0], 401)
            self.assertEqual(self.get("/live/Keith/nope/1.ts")[0], 401)
            self.assertEqual(self.get("/live/Keith/nope/1.ts/../../index.html")[0], 302)   # not an XC path: sign in
            self.app.users.add("Keith", "s3cret-pass")
            self.assertEqual(self.get("/player_api.php?username=Keith&password=s3cret-pass")[1]["user_info"]["auth"], 1)
            self.assertEqual(self.get("/live/Keith/s3cret-pass/1.ts")[0], 200)

    def test_hdhr(self):
        def lines(*limits, cap=0, kind="xtream"):
            return {"id": "p%d" % len(limits), "type": kind, "max_streams": cap,
                    "lines": [{"id": "l%d" % i, "max_streams": n} for i, n in enumerate(limits)]}
        _, found = self.get("/hdhr/ev/discover.json")
        self.assertEqual(found["BaseURL"], "http://coax:7780/hdhr/ev")
        self.assertEqual(found["LineupURL"], "http://coax:7780/hdhr/ev/lineup.json")
        self.assertRegex(found["DeviceID"], r"^[0-9A-F]{8}$")
        self.assertNotEqual(found["DeviceID"], self.get("/hdhr/main/discover.json")[1]["DeviceID"])
        self.assertEqual(self.get("/hdhr/ev")[1], found)
        _, lineup = self.get("/hdhr/ev/lineup.json")
        uuid = self.store.get()["channels"][2]["uuid"]
        self.assertEqual(lineup[1], {"GuideNumber": "7.1", "GuideName": "Three",
                                     "URL": "http://coax:7780/stream/%s.ts" % uuid})
        self.assertEqual(self.get("/hdhr/off/lineup.json")[1], [])
        self.assertEqual(self.get("/hdhr/ev/lineup_status.json")[1]["ScanInProgress"], 0)
        status, xml = self.get("/hdhr/ev/device.xml")
        self.assertEqual(status, 200)
        self.assertIn(b"<friendlyName>coax Events</friendlyName>", xml)
        self.assertEqual(self.get("/hdhr/nope/discover.json")[0], 404)
        from app import hdhr
        self.assertEqual(hdhr.tuner_count({"providers": [lines(2, 1), lines(3, cap=2)]}), 5)
        self.assertEqual(hdhr.tuner_count({"providers": [lines(2), lines(0, cap=4)]}), 6)
        self.assertEqual(hdhr.tuner_count({"providers": [lines(2), lines(0)]}), hdhr.UNLIMITED_TUNERS)
        self.assertEqual(hdhr.tuner_count({"providers": [dict(lines(0), enabled=False), lines(1)]}), 1)
        with mock.patch.object(auth, "is_local_ip", return_value=False):
            self.assertEqual(self.get("/hdhr/ev/discover.json")[0], 401)

    def test_xmltv_merged(self):
        def write(lineup, body):
            with open(xmltv.guide_path(lineup), "w", encoding="utf-8") as f:
                f.write(GUIDE % body)
        write("main", '  <channel id="coax-1"><display-name>One</display-name></channel>\n'
                      '  <channel id="coax-2"><display-name>Two</display-name></channel>\n'
                      '  <programme start="1" stop="2" channel="coax-2"><title>Main two</title></programme>\n')
        write("ev", '  <channel id="coax-2"><display-name>Two again</display-name></channel>\n'
                    '  <channel id="coax-3"><display-name>Three</display-name></channel>\n'
                    '  <programme start="1" stop="2" channel="coax-2"><title>Events two</title></programme>\n'
                    '  <programme start="1" stop="2" channel="coax-3"><title>Three &amp; co</title></programme>\n')
        status, body = self.get("/xmltv.php?username=u&password=p")
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertEqual(text.count("<channel "), 3)
        self.assertIn("Main two", text)
        self.assertNotIn("Events two", text)
        self.assertIn("Three &amp; co", text)


if __name__ == "__main__":
    unittest.main()
