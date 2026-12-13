"""Xtream Codes output (player_api.php, get.php, xmltv.php, /live/...) and HDHomeRun (HTTP and UDP discovery), against
the real server and guide modules."""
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

    def raw(self, method, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        conn.request(method, path, body=b"{}" if method in ("POST", "PUT") else None,
                     headers={"Content-Type": "application/json"})
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        return res.status, json.loads(raw) if raw and res.getheader("Content-Type", "").startswith("application/json") else raw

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
        from app import xcapi
        v6 = xcapi.login_info("http://[fd00::5]:7780", "u", "p", "America/Chicago")["server_info"]
        self.assertEqual((v6["url"], v6["port"], v6["timezone"]), ("[fd00::5]", "7780", "America/Chicago"))
        self.assertEqual(xcapi.login_info("https://tv.example.com", "u", "p", "Nowhere/Land")["server_info"]["port"], "443")
        self.assertEqual(xcapi.login_info("http://coax", "u", "p", "")["server_info"]["timezone"], "UTC")
        _, cats = self.get("/player_api.php?username=u&password=p&action=get_live_categories")
        self.assertEqual([c["category_name"] for c in cats], ["News", "Sports", "Other"])
        _, streams = self.get("/player_api.php?username=u&password=p&action=get_live_streams")
        # Each channel once, first lineup first; the switched-off lineup adds nothing; "7.1" is not a whole number,
        # so it gets one above every number used.
        self.assertEqual([(s["stream_id"], s["num"], s["epg_channel_id"]) for s in streams],
                         [(1, 5, "coax-1"), (2, 6, "coax-2"), (3, 8, "coax-3")])
        from app.guide import output
        # No number, a number taken earlier, a decimal for XC: each gets a free one (review repro: "" beside "1").
        self.assertEqual(output.unique_numbers(["", "1", "4.1", "3", "1"]), ["5", "1", "4.1", "3", "6"])
        self.assertEqual(output.unique_numbers(["", "1", "4.1", "3"], str.isdigit), ["5", "1", "6", "3"])
        self.assertEqual(output.unique_numbers(["1", "01", "2.1", "02.1", "2.10"]), ["1", "3", "2.1", "4", "2.10"])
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

    def test_remote_needs_app_password(self):
        from app import audit
        self.app.users.add("Keith", "s3cret-pass")
        tunnel = servermod.make_server(self.app, "127.0.0.1", 0, tunnel=True)
        threading.Thread(target=tunnel.serve_forever, daemon=True).start()
        self.addCleanup(tunnel.server_close)
        self.addCleanup(tunnel.shutdown)
        status = {"url": "https://tv.example.com"}
        self.app.tunnel = type("T", (), {"status": lambda _self: status})()

        def far(method, path, body=None, **headers):     # through the Cloudflare Tunnel, from somewhere else
            conn = http.client.HTTPConnection("127.0.0.1", tunnel.server_address[1], timeout=10)
            conn.request(method, path, body=body, headers=dict(headers, **{"CF-Connecting-IP": "203.0.113.9"}))
            res = conn.getresponse()
            raw = res.read()
            conn.close()
            return res.status, json.loads(raw) if res.getheader("Content-Type", "").startswith("application/json") else raw
        # The account's own password never works here: it would sit in every app URL and playlist.
        for path in ("/get.php?username=Keith&password=s3cret-pass", "/xmltv.php?username=Keith&password=s3cret-pass",
                     "/live/Keith/s3cret-pass/1.ts"):
            self.assertEqual(far("GET", path)[0], 401, path)
        self.assertEqual(far("GET", "/player_api.php?username=Keith&password=s3cret-pass")[1], {"user_info": {"auth": 0}})
        self.assertEqual(far("GET", "/live/Keith/nope/1.ts/../../index.html")[0], 302)   # not an XC path: sign in
        # Signed in through the tunnel, HDHomeRun is still refused: it is a tuner for the home network.
        conn = http.client.HTTPConnection("127.0.0.1", tunnel.server_address[1], timeout=10)
        conn.request("POST", "/api/auth/login", body=json.dumps({"name": "Keith", "password": "s3cret-pass"}),
                     headers={"CF-Connecting-IP": "203.0.113.9", "Content-Type": "application/json"})
        res = conn.getresponse()
        res.read()
        conn.close()
        cookie = (res.getheader("Set-Cookie") or "").split(";")[0]
        self.assertEqual(far("GET", "/api/auth/me", Cookie=cookie)[0], 200)
        for path in ("/discover.json", "/hdhr/main/lineup.json"):
            self.assertEqual(far("GET", path, Cookie=cookie)[0], 401, path)
        # The app password routes (open at home), then the app password through the tunnel.
        status_, made = self.raw("POST", "/api/users/keith/app-password")
        self.assertEqual((status_, made["apps"]), (200, ["Keith"]))
        app = made["password"]
        self.assertEqual(self.raw("POST", "/api/users/nobody/app-password")[0], 404)
        info = far("GET", "/player_api.php?username=keith&password=%s" % app)[1]
        self.assertEqual((info["user_info"]["auth"], info["server_info"]["url"]), (1, "tv.example.com"))
        self.assertIn(b"https://tv.example.com/live/Keith/", far("GET", "/get.php?username=Keith&password=%s" % app)[1])
        self.assertEqual(far("GET", "/xmltv.php?username=Keith&password=%s" % app)[0], 200)
        self.assertEqual(far("GET", "/live/Keith/%s/1.ts" % app)[0], 200)
        self.assertEqual(far("HEAD", "/live/Keith/%s/1.ts" % app)[0], 200)
        self.assertEqual(far("GET", "/api/users")[0], 401)            # it never signs in to coax itself
        rows = audit.read(self.store.data_dir, 50)
        watches = [(r["user"], r["channel"], r.get("via_app")) for r in rows if r["event"] == "watch"]
        self.assertEqual(watches, [("Keith", "One", True)])            # one play; the HEAD probe is none
        failed = [(r["name"], r.get("via_app")) for r in rows if r["event"] == "login_failed"]
        self.assertEqual(failed, [("Keith", True)] * 4)                # the account password, four times
        self.assertTrue(all(app not in json.dumps(r) and "s3cret" not in json.dumps(r) for r in rows))
        status["url"] = ""                                             # the tunnel is still starting
        self.assertEqual(far("GET", "/get.php?username=Keith&password=%s" % app)[0], 503)
        status["url"] = "https://tv.example.com"
        with mock.patch.object(auth, "is_local_ip", return_value=False):   # port 7780 from outside: no
            self.assertEqual(self.get("/live/Keith/%s/1.ts" % app)[0], 401)
        self.assertEqual(self.raw("DELETE", "/api/users/Keith/app-password")[1], {"apps": []})
        self.assertEqual(far("GET", "/live/Keith/%s/1.ts" % app)[0], 401)
        for _ in range(10):
            far("GET", "/get.php?username=Keith&password=guess")
        self.assertEqual(far("GET", "/get.php?username=Keith&password=%s" % app)[0], 429)   # guesses are limited
        self.assertFalse(self.app.fails.blocked("203.0.113.9"))   # an app's retries never lock the web sign-in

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
        _, root = self.get("/discover.json")                 # typed without a path: the first lineup switched on
        self.assertEqual((root["BaseURL"], root["LineupURL"]), ("http://coax:7780", "http://coax:7780/lineup.json"))
        self.assertEqual(root["DeviceID"], self.get("/hdhr/main/discover.json")[1]["DeviceID"])
        self.assertEqual(len(self.get("/lineup.json")[1]), 2)
        self.assertIn(b"<URLBase>http://coax:7780</URLBase>", self.get("/device.xml")[1])
        with mock.patch.object(auth, "is_local_ip", return_value=False):
            self.assertEqual(self.get("/hdhr/ev/discover.json")[0], 401)
            self.assertEqual(self.get("/discover.json")[0], 401)

        def switch(**on):
            self.store.update(lambda cfg: [lu.update(enabled=on.get(lu["id"], False)) for lu in cfg["lineups"]])
        switch(ev=True)                                     # the first lineup is off: the root is the next one
        self.assertEqual(self.get("/discover.json")[1]["DeviceID"], hdhr.device_id("ev"))
        switch()
        self.assertEqual(self.get("/discover.json")[0], 404)

    def test_ssdp_discovery(self):
        import socket
        import threading
        from app import hdhr
        main, ev = (hdhr.device_id(l) for l in ("main", "ev"))
        # Plex-style search: any case in the header names, the target asked for, answered per lineup switched on.
        search = (b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nman: "ssdp:discover"\r\nMX: 2\r\n'
                  b'st: urn:schemas-upnp-org:device:MediaServer:1\r\n\r\n')
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        threading.Thread(target=hdhr.serve, args=(sock, self.store.get, hdhr.ssdp_replies), daemon=True).start()
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.settimeout(2)
        try:
            client.sendto(search, sock.getsockname())
            got = sorted(client.recvfrom(2048)[0].decode() for _ in range(2))
        finally:
            client.close()
            sock.close()
        self.assertTrue(all(g.startswith("HTTP/1.1 200 OK\r\n") and g.endswith("\r\n\r\n") for g in got))
        self.assertIn("LOCATION: http://coax:7780/hdhr/main/device.xml\r\n", got[0] + got[1])
        self.assertIn("USN: uuid:%s::urn:schemas-upnp-org:device:MediaServer:1\r\n" % ev, got[0] + got[1])
        cfg = self.store.get()

        def answers(st, man='"ssdp:discover"', first=b"M-SEARCH * HTTP/1.1"):
            req = first + b"\r\nMAN: " + man.encode() + b"\r\nST: " + st.encode() + b"\r\n\r\n"
            return [r.decode() for r in hdhr.ssdp_replies(cfg, req)]
        self.assertEqual(len(answers("ssdp:all")), 6)                     # 2 lineups x rootdevice, MediaServer, uuid
        by_uuid = answers("uuid:" + main)
        self.assertEqual(len(by_uuid), 1)
        self.assertIn("USN: uuid:%s\r\n" % main, by_uuid[0])
        self.assertEqual(len(answers("upnp:rootdevice")), 2)
        self.assertEqual(answers("urn:dial-multiscreen-org:service:dial:1"), [])   # someone else's search
        self.assertEqual(answers("ssdp:all", man='"ssdp:alive"'), [])
        self.assertEqual(answers("ssdp:all", first=b"NOTIFY * HTTP/1.1"), [])
        self.assertEqual(hdhr.ssdp_replies(cfg, b"\xff\xfe garbage"), [])
        cfg["server"]["base_url"] = ""
        self.assertEqual(answers("ssdp:all"), [])                         # no Base URL, no answer

    def test_hdhr_discovery(self):
        import socket
        import struct
        import threading
        from app import hdhr
        lookup = (0xA, 0x5, 0xF, 0x6, 0x7, 0xC, 0x1, 0xB, 0x9, 0x2, 0x8, 0xD, 0x4, 0x3, 0xE, 0x0)
        for lid in ("main", "ev", "x" * 40):               # libhdhomerun's hdhomerun_discover_validate_device_id
            n, c = int(hdhr.device_id(lid), 16), 0
            for i in range(8):
                nib = (n >> (28 - 4 * i)) & 0xF
                c ^= lookup[nib] if i % 2 == 0 else nib
            self.assertEqual(c, 0, lid)
        # the request libhdhomerun sends: one device type, tuner; no device id
        request = hdhr.frame(hdhr.DISCOVER_REQ, bytes([1, 4]) + struct.pack(">I", 1))
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        threading.Thread(target=hdhr.serve, args=(sock, self.store.get), daemon=True).start()
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.settimeout(2)
        try:
            client.sendto(request, sock.getsockname())
            got = [hdhr.parse(client.recvfrom(2048)[0]) for _ in range(2)]   # main and ev; off is switched off
        finally:
            client.close()
            sock.close()
        kinds, tags = zip(*got)
        self.assertEqual(set(kinds), {hdhr.DISCOVER_RPY})
        self.assertEqual([t[hdhr.TAG_BASE_URL] for t in tags], [b"http://coax:7780/hdhr/main", b"http://coax:7780/hdhr/ev"])
        self.assertEqual(tags[1][hdhr.TAG_LINEUP_URL], b"http://coax:7780/hdhr/ev/lineup.json")
        self.assertEqual(tags[0][hdhr.TAG_DEVICE_ID].hex().upper(), hdhr.device_id("main"))
        self.assertEqual(tags[0][hdhr.TAG_DEVICE_TYPE], struct.pack(">I", 1))
        cfg = self.store.get()
        ev = struct.pack(">I", int(hdhr.device_id("ev"), 16))
        by_id = hdhr.frame(hdhr.DISCOVER_REQ, bytes([0x2D, 8]) + struct.pack(">II", 5, 1) + bytes([2, 4]) + ev)
        self.assertEqual(len(hdhr.replies(cfg, by_id)), 1)                       # multi type, one device id
        self.assertEqual(hdhr.replies(cfg, hdhr.frame(hdhr.DISCOVER_REQ, bytes([1, 4]) + struct.pack(">I", 5))), [])
        self.assertEqual(hdhr.replies(cfg, request[:-1] + b"x"), [])            # bad CRC
        long_tag = hdhr._tlv(0x2A, b"a" * 300)                                  # two-byte length round trip
        self.assertEqual(hdhr.parse(hdhr.frame(3, long_tag))[1][0x2A], b"a" * 300)
        cfg["server"]["base_url"] = ""
        self.assertEqual(hdhr.replies(cfg, request), [])                         # no Base URL, no reply
        # Channels DVR's own tuner search is never answered (it has coax by M3U); others still are
        self.assertEqual(hdhr.dvr_addresses({"channels_dvr": {"url": "http://127.0.0.1:8089/"}}), {"127.0.0.1"})
        hdhr._dvr_hosts.clear()
        with mock.patch.object(hdhr.time, "monotonic", return_value=10.0):   # a host up for 10 s looks it up too
            self.assertEqual(hdhr.dvr_addresses({"channels_dvr": {"url": "http://127.0.0.1:8089/"}}), {"127.0.0.1"})
        self.assertEqual(hdhr.dvr_addresses({}), set())
        # A DVR URL naming a host that does not resolve: exclusion fails closed (None: answer nobody) instead
        # of caching the hostname, which no source IP could equal; once resolved, a later DNS failure keeps
        # the last-known addresses. (Dec 2026 review)
        hdhr._dvr_hosts.clear()
        cfg = {"channels_dvr": {"url": "http://dvr.home:8089/"}}
        with mock.patch.object(hdhr.socket, "getaddrinfo", side_effect=OSError("no such host")):
            self.assertIsNone(hdhr.dvr_addresses(cfg))
        hdhr._dvr_hosts.clear()
        with mock.patch.object(hdhr.socket, "getaddrinfo", return_value=[(2, 2, 17, "", ("192.0.2.9", 0))]):
            self.assertEqual(hdhr.dvr_addresses(cfg), {"192.0.2.9"})
        hdhr._dvr_hosts["dvr.home"] = (hdhr.time.monotonic() - 301, {"192.0.2.9"})
        with mock.patch.object(hdhr.socket, "getaddrinfo", side_effect=OSError("no such host")):
            self.assertEqual(hdhr.dvr_addresses(cfg), {"192.0.2.9"})   # last-known kept, not the hostname
        hdhr._dvr_hosts.clear()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        threading.Thread(target=hdhr.serve, args=(sock, self.store.get), daemon=True).start()
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.settimeout(1)
        try:
            for dvr in ("http://192.0.2.7:8089", "http://127.0.0.1:8089"):
                self.store.update(lambda c, dvr=dvr: (c["server"].update(base_url="http://coax:7780"),
                                                      c.setdefault("channels_dvr", {}).update(url=dvr)))
                client.sendto(request, sock.getsockname())
                if dvr.startswith("http://192.0.2.7"):
                    self.assertEqual(hdhr.parse(client.recvfrom(2048)[0])[0], hdhr.DISCOVER_RPY)   # another DVR
                    client.recvfrom(2048)                                                            # ev's reply
                else:
                    with self.assertRaises(socket.timeout):
                        client.recvfrom(2048)
        finally:
            client.close()
            sock.close()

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
        self.assertLess(text.rindex("<channel "), text.index("<programme "))   # XMLTV: channels first
        # A damaged first guide: what was sent of coax-2 is not sent again from the next lineup.
        with open(xmltv.guide_path("main"), "w", encoding="utf-8") as f:
            f.write((GUIDE % '  <channel id="coax-2"><display-name>Two</display-name></channel>\n'
                              '  <programme start="1" stop="2" channel="coax-2"><title>Main two</title></programme>\n'
                              '  <programme start="3"')[:-len("</tv>\n")] + "<oops")
        text = self.get("/xmltv.php?username=u&password=p")[1].decode()
        self.assertEqual((text.count('<channel id="coax-2"'), text.count("Events two")), (1, 0))
        # An app that hangs up stops the document: nothing more is parsed or written.
        from app import xcapi
        calls = []

        def gone(data):
            calls.append(data)
            if len(calls) > 1:
                raise BrokenPipeError
        with self.assertRaises(BrokenPipeError):
            xcapi.write_xmltv(self.store.get(), gone)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
