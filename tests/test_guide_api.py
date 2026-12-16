"""The Guide page's routes over HTTP, with the real modules on a scratch data folder."""

import copy
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from unittest import mock

import requests

from app import config as configmod
from app import guide
from app import server as servermod
from app.guide import index
from app.providers import catalog

HOUR = 3600
XMLTV = {"mode": "xmltv", "station_id": "", "xmltv_id": "raccoon.us", "xmltv_provider": "p1"}
STATION = {"mode": "gracenote", "station_id": "111", "xmltv_id": "", "xmltv_provider": ""}
KEYS = tuple(XMLTV)


def stream(sid, name, group="News", tvg_id="", **more):
    return {"stream_id": sid, "name": name, "group": group, "logo": "", "tvg_id": tvg_id, **more}


class GuideApiCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()

        def cleanup():
            # A change is audited after its answer is sent, and daemon handler threads are not joined: a handler can
            # still be writing its audit line here, so retry until it is done.
            for attempt in range(50):
                try:
                    tmp.cleanup()
                    return
                except OSError:
                    if attempt == 49:
                        raise
                    time.sleep(0.05)

        self.addCleanup(cleanup)
        self.cache = os.path.join(tmp.name, "cache")
        os.mkdir(self.cache)
        for owner, name, value in ((guide, "CACHE_DIR", self.cache), (catalog, "DATA_DIR", tmp.name)):
            patch = mock.patch.object(owner, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        index._notes.clear()
        index._logged.clear()
        self.now = int(time.time())
        self.store = configmod.ConfigStore(os.path.join(tmp.name, "config.json"))
        self.store.load()
        self.change(lambda cfg: cfg.update(
            timezone="America/New_York",
            providers=[self.provider("p1", "One", groups=["News", "Games"], event_groups={
                "Games": {"kind": "slots", "zone": "America/New_York"}})],
            lineups=[{"id": "off", "name": "Off", "enabled": False}, {"id": "main", "name": "Main"},
                     {"id": "second", "name": "Second", "guide": "xmltv"}]))
        self.catalog("p1", stream("1", "US| Raccoon News HD", tvg_id="raccoon.us"),
                     stream("2", "US| Comedy Central", tvg_id="cc.us"),
                     stream("3", "Game 01: Raccoons at Cats", "Games", "raccoon.us"),
                     stream("4", "Cat Court", "Elsewhere"),
                     stream("5", "http://host.example/live/someuser/somepass/5.ts",
                            logo="http://host.example/logo/someuser/somepass/5.png"))
        self.index("xmltv-p1", {"raccoon.us": "Raccoon Hour"})
        self.index("dvr", {"HDHR/7": "Cat Comedy Night"}, {"HDHR/7": {
            "device": "HDHR", "id": "7", "source": "Tuner", "number": "7", "name": "Comedy Central", "station": "111",
            "enabled": True}})
        app = servermod.App(self.store, None, servermod.RingLogHandler(50))
        self.httpd = servermod.make_server(app, "127.0.0.1", 0)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        threading.Thread(target=self.httpd.serve_forever, args=(0.01,), daemon=True).start()

    @staticmethod
    def provider(pid, name, **more):
        return {"id": pid, "name": name, "type": "xtream", "server": "http://host.example", "lines": [
            {"id": "l1", "name": "Line", "username": "someuser", "password": "somepass", "max_streams": 1}], **more}

    def change(self, mutate):
        self.store.update(mutate)

    def channel(self, name, *refs, number="", **more):
        """Add a coax channel and return its id; refs are "<provider>/<stream id>"."""
        def mutate(cfg):
            ch = configmod.new_channel(cfg, {"name": name, "number": number, **more, "streams": [
                dict(zip(("provider", "stream_id"), ref.split("/"))) for ref in refs]})
            cfg["channels"].append(ch)
            return ch["id"]
        return self.store.update(mutate)

    def catalog(self, pid, *streams):
        with open(os.path.join(self.cache, "catalog-%s.json" % pid), "w", encoding="utf-8") as f:
            json.dump({"groups": sorted({s["group"] for s in streams}), "streams": streams}, f)

    def index(self, source, programs, channels=None):
        """Write an index with one program of an hour, on now, for each {channel: title}."""
        writer = index.Writer(source, now=self.now)
        for key, data in (channels or {}).items():
            writer.channel(key, data)
        for key, title in programs.items():
            writer.program(key, self.now - 600, self.now + HOUR, title)
        writer.commit()

    def request(self, method, path, body=None, headers=None, **query):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            conn.request(method, path + ("?" + urllib.parse.urlencode(query) if query else ""),
                         None if body is None else json.dumps(body),
                         {"Content-Type": "application/json", **(headers or {})})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def get(self, path, **query):
        status, data = self.request("GET", path, **query)
        self.assertEqual(status, 200, data)
        return data

    def options(self, sid, pid="p1"):
        return self.get("/api/guide/add", provider=pid, stream_id=sid)

    def add(self, sid, guide, pid="p1", **more):
        return self.request("POST", "/api/guide/add", {"provider": pid, "stream_id": sid, "guide": guide, **more})

    def added(self, sid, guide, **more):
        """Add a stream and return its channel as saved."""
        status, view = self.add(sid, guide, **more)
        self.assertEqual(status, 200, view)
        return next(c for c in self.store.get()["channels"] if c["id"] == view["id"])

    def saved_guide(self, channel):
        return {k: channel["guide"][k] for k in KEYS}

    def members(self):
        return {lu["id"]: lu["channels"] for lu in self.store.get()["lineups"]}


class BrowseTest(GuideApiCase):
    def test_guide_sources_route(self):
        data = self.get("/api/guide/sources")
        self.assertEqual(set(data), {"dvr", "own", "fastchannels", "no_guide", "xmltv_none", "lineups", "lineups_off"})
        self.assertEqual([lu["id"] for lu in data["lineups"]], ["main", "second"])

    def test_info(self):
        info = self.get("/api/guide")
        self.assertEqual((info["zone"], info["providers"]), ("America/New_York", [{"id": "p1", "name": "One"}]))

    def test_grid_and_airings(self):
        grid = self.get("/api/guide/grid")
        self.assertEqual([r["key"] for r in grid["rows"]], ["d:HDHR/7", "s:p1/3", "s:p1/5", "s:p1/2", "s:p1/1"])
        self.assertEqual((grid["offset"], grid["limit"], grid["stop"] - grid["start"]), (0, 50, 3 * HOUR))
        self.assertEqual((grid["start"] % 1800, abs(self.now - grid["start"]) < 1810), (0, True))
        page = self.get("/api/guide/grid", start=self.now, hours=6, offset=1, limit=2, day="ignored")
        self.assertEqual((page["start"], page["stop"]), (self.now, self.now + 6 * HOUR))
        self.assertEqual([r["key"] for r in page["rows"]], ["s:p1/3", "s:p1/5"])
        self.assertEqual(self.get("/api/guide/grid", day="2026-12-06", time="15:10")["start"], 1796587200)

        def keys(**query):
            return [r["key"] for r in self.get("/api/guide/grid", **query)["rows"]]
        self.assertEqual(keys(q="raccoon hour"), ["s:p1/1"])
        self.assertEqual(keys(source="dvr:HDHR"), ["d:HDHR/7"])
        self.assertEqual(keys(quality="hd"), ["s:p1/1"])
        status, data = self.request("GET", "/api/guide/grid", quality="8k")
        self.assertEqual(status, 400, data)
        self.assertEqual(keys(favorites="true"), [])
        self.assertEqual(keys(collection="None such"), [])
        self.assertIn("s:p1/4", keys(all_groups=1))
        self.assertNotIn("s:p1/4", keys(all_groups=0))
        self.assertEqual(keys(groups='["p:p1:Games"]'), ["s:p1/3"])
        self.assertEqual(keys(groups=""), keys())
        for bad in ("nope", '{"a": 1}', "[1]"):
            with self.subTest(groups=bad):
                status, data = self.request("GET", "/api/guide/grid", groups=bad)
                self.assertEqual(status, 400, data)
                self.assertIn("groups", data["error"])

        found = self.get("/api/guide/airings", q="comedy night")
        self.assertEqual((found["total"], found["more"], found["limit"]), (1, False, 50))
        self.assertEqual(found["items"][0]["counts"], {"yours": 0, "dvr": 1, "providers": 1})
        self.assertEqual(self.get("/api/guide/airings", q="comedy night", source="provider:p1")["items"][0]["counts"],
                         {"yours": 0, "dvr": 0, "providers": 1})
        self.assertEqual(self.get("/api/guide/airings", q="comedy night", since=self.now - 600)["offset"], 0)
        later = self.get("/api/guide/airings", q="comedy night", since=self.now)
        self.assertEqual((later["offset"], later["items"], later["total"]), (1, [], 1))
        self.assertEqual(self.request("GET", "/api/guide/airings", q="comedy night", since="x")[0], 400)
        one = self.get("/api/guide/airing", row="s:p1/2", start=self.now - 600)
        self.assertEqual((one["title"], one["counts"]["dvr"]), ("Cat Comedy Night", 1))
        for gone in ({"row": "s:p1/2", "start": self.now}, {"row": "s:p1/9", "start": self.now - 600},
                     {"row": "s:p1/2", "start": self.now - 600, "source": "dvr:HDHR"}):
            self.assertEqual(self.request("GET", "/api/guide/airing", **gone)[0], 404, gone)

    def test_every_airing_opens_with_its_own_row_and_start(self):
        """Places that start up to 5 minutes apart, and a program on a guide id that several streams share."""
        self.catalog("p1", stream("1", "Cat Court", tvg_id="cats.us"), stream("2", "Dog Den", tvg_id="dogs.us"),
                     stream("3", "Owl TV", tvg_id="dogs.us"), stream("4", "Cat Court", tvg_id="more.us"))
        for source, programs, channels in (
                ("xmltv-p1", {"cats.us": (0, "Cats", "Pilot"), "dogs.us": (120, "Cats", ""), "more.us": (60, "Cats", "")}, {}),
                ("dvr", {"HDHR/7": (300, "Cats", "Pilot")}, {"HDHR/7": {
                    "device": "HDHR", "id": "7", "source": "Tuner", "number": "7", "name": "Seven", "station": "111"}})):
            writer = index.Writer(source, now=self.now)
            for key, data in channels.items():
                writer.channel(key, data)
            for key, (late, title, subtitle) in programs.items():
                writer.program(key, self.now + late, self.now + HOUR, title, subtitle)
            writer.commit()
        for query in ({"q": "cats"}, {"q": "cats", "source": "provider:p1"}, {"q": "pilot"}):
            items = self.get("/api/guide/airings", **query)["items"]
            self.assertTrue(items)
            for item in items:
                for more in (query, {k: v for k, v in query.items() if k != "q"}):
                    one = self.get("/api/guide/airing", row=item["row"], start=item["start"], title=item["title"],
                                   subtitle=item["subtitle"], **more)
                    for airing in (one, item):          # only the list says which places the search found
                        for place in sum(airing["places"].values(), []):
                            place.pop("said", None)
                    self.assertEqual(one, item)
                    self.assertEqual(self.request("GET", "/api/guide/airing", row=item["row"], start=item["start"],
                                                  title="Dogs", **more)[0], 404)
        self.assertEqual([i["row"] for i in self.get("/api/guide/airings", q="cats")["items"]], ["s:p1/2", "d:HDHR/7"])

    def test_bad_numbers_are_400(self):
        grid, airings, airing = "/api/guide/grid", "/api/guide/airings", "/api/guide/airing"
        for path, query in (
                (grid, {"hours": 99}), (grid, {"hours": 0}), (grid, {"hours": "x"}), (grid, {"start": "x"}),
                (grid, {"start": -1}), (grid, {"day": "2026-13-40"}), (grid, {"time": "25:00"}), (grid, {"limit": 0}),
                (grid, {"limit": 201}), (grid, {"offset": -1}), (airings, {"limit": 201}), (airings, {"offset": "x"}),
                (airing, {"row": "s:p1/1"}), (airing, {"row": "s:p1/1", "start": "x"}), (airing, {"start": 1})):
            with self.subTest(path=path, query=query):
                status, data = self.request("GET", path, **query)
                self.assertEqual((status, list(data)), (400, ["error"]))

    def test_no_outside_requests(self):
        self.channel("Raccoon News", "p1/1", number="5", guide=XMLTV)
        self.change(lambda cfg: cfg["channels_dvr"].update(url="http://dvr.example:8089"))
        before = copy.deepcopy(self.store.get())
        refused = AssertionError("an outside request")
        with mock.patch.object(requests, "request", side_effect=refused), \
                mock.patch.object(requests, "get", side_effect=refused), \
                mock.patch.object(requests.Session, "request", side_effect=refused), \
                mock.patch.object(urllib.request, "urlopen", side_effect=refused):
            self.get("/api/guide")
            self.get("/api/guide/grid", q="raccoon", all_groups=1)
            self.get("/api/guide/airings", q="raccoon")
            self.get("/api/guide/airing", row="c:1", start=self.now - 600)
            self.options("2")
            self.get("/api/guide/backup-targets", provider="p1", stream_id="2")
        self.assertEqual(self.store.get(), before)

    def test_no_url_or_login_in_an_answer(self):
        self.channel("Raccoon News", "p1/1")
        options = self.options("5")
        self.assertEqual(options["name"], "Stream 5")
        status, view = self.add("5", options["choices"][0]["guide"])
        self.assertEqual((status, view["name"]), (200, "Stream 5"))
        self.change(lambda cfg: cfg["channels"][-1].update(name="http://host.example/live/someuser/somepass/5.ts"))
        status, taken = self.add("5", options["choices"][0]["guide"])
        self.assertEqual((status, taken["channel_name"]), (409, "Channel %d" % view["id"]))
        answers = [options, view, taken, self.get("/api/guide"), self.get("/api/guide/grid", source="provider:p1"),
                   self.get("/api/guide/airings", q="raccoon"),
                   self.get("/api/guide/backup-targets", provider="p1", stream_id="5")]
        for answer in answers:
            for secret in ("host.example", "someuser", "somepass"):
                self.assertNotIn(secret, json.dumps(answer))


    def test_no_login_in_a_group_or_guide_id(self):
        url = "http://host.example/live/someuser/somepass/%s.ts"
        group, ids = "Mine " + url % "g", [url % "a", "/someuser/somepass/b", "cat.us", url % "c"]
        self.change(lambda cfg: cfg["providers"][0].update(groups=[group, "Slots " + url % "s"], event_groups={
            "Slots " + url % "s": {"kind": "slots", "zone": "America/New_York"}}))
        self.catalog("p1", stream("1", "Raccoon News", group, ids[0]), stream("2", "Owl TV", group, ids[1]),
                     stream("3", "Cat Court", group, ids[2]), stream("4", "Game 01", "Slots " + url % "s", ids[3]),
                     stream("6", "Dog Den", group, station_id=url % "d"),
                     stream("7", "Fox Hole", "http://host.example/list/token"))
        self.index("xmltv-p1", {i: "Raccoon Hour" for i in ids})
        plain = {"mode": "gracenote", "station_id": "", "xmltv_id": "", "xmltv_provider": ""}
        cat = {**plain, "xmltv_id": "cat.us", "xmltv_provider": "p1"}
        answers = [self.get("/api/guide/grid"), self.get("/api/guide/airings", q="raccoon")]
        self.assertEqual({r["group"] for r in answers[0]["rows"] if r["key"] in ("s:p1/1", "s:p1/3")}, {"Mine"})
        for sid, expected in (("1", [plain]), ("2", [plain]), ("3", [{**cat, "mode": "xmltv"}, cat]),
                              ("4", [{**plain, "mode": "xmltv"}]), ("6", [plain]), ("7", [plain])):
            with self.subTest(sid=sid):
                options = self.options(sid)
                self.assertEqual([c["guide"] for c in options["choices"]], expected)
                status, view = self.add(sid, options["choices"][0]["guide"])
                self.assertEqual(status, 200, view)
                saved = self.store.get()["channels"][-1]
                self.assertEqual((self.saved_guide(saved), saved["streams"]),
                                 (expected[0], [{"provider": "p1", "stream_id": sid}]))
                answers += [options, view]
        answers += [self.get("/api/guide/grid"), self.get("/api/guide/grid", source="provider:p1"),
                    self.get("/api/guide/airings", q="raccoon"), self.get("/api/guide")]
        self.assertIn({"key": "p:p1:Mine", "name": "Mine", "provider": "p1", "picked": True},
                      answers[-1]["groups"])
        self.assertEqual({r["key"] for r in self.get("/api/guide/grid", source="provider:p1",
                                                     groups='["p:p1:Mine"]')["rows"]},
                         {"s:p1/1", "s:p1/2", "s:p1/3", "s:p1/6"})
        for answer in answers:
            for secret in ("host.example", "someuser", "somepass"):
                self.assertNotIn(secret, json.dumps(answer))


class AddTest(GuideApiCase):
    def test_options(self):
        options = self.options("1")
        self.assertEqual((options["name"], options["event"]), ("Raccoon News HD", False))
        self.assertEqual(options["choices"], [
            {"label": "Provider guide (XMLTV)", "guide": XMLTV},
            {"label": "Gracenote, no station yet (Auto-match can find one)", "guide": {**XMLTV, "mode": "gracenote"}}])
        self.assertEqual(options["lineups"], [
            {"id": "main", "name": "Main", "guide": "per-channel", "default": True},
            {"id": "second", "name": "Second", "guide": "xmltv", "default": False}])

    def test_station_choices(self):
        self.catalog("p1", stream("1", "Comedy Central", station_id="111"), stream("2", "Other", station_id="999"),
                     stream("3", "Comedy Central", station_id="999"),
                     stream("4", "Raccoon News", tvg_id="raccoon.us", station_id="111"))
        known = ("Gracenote: Comedy Central", "111")
        own = ("Gracenote: station 999 (from the provider)", "999")
        for sid, expected in (
                ("1", [known]), ("2", [own]), ("3", [("Gracenote: Comedy Central (matched by name)", "111"), own]),
                ("4", [("Provider guide (XMLTV)", ""), known])):
            with self.subTest(sid=sid):
                self.assertEqual([(c["label"], c["guide"]["station_id"]) for c in self.options(sid)["choices"]],
                                 expected)

    def test_dated_event_outside_an_event_group(self):
        self.index("events", {"p1/4": "Cats at Raccoons"})
        options = self.options("4")
        self.assertEqual([c["label"] for c in options["choices"]], ["Event guide (from the stream's name)"])
        self.assertTrue(options["event"])
        self.catalog("p1", stream("4", "Cat Court", "Elsewhere", station_id="999"))       # its guide is the station
        self.assertFalse(self.options("4")["event"])

    def test_add_with_xmltv_choice(self):
        channel = self.added("1", self.options("1")["choices"][0]["guide"], name="  Raccoons  ", lineup="second")
        self.assertEqual(self.saved_guide(channel), XMLTV)
        self.assertEqual((channel["name"], channel["number"], channel["enabled"]), ("Raccoons", "1", True))
        self.assertEqual(channel["streams"], [{"provider": "p1", "stream_id": "1"}])
        self.assertEqual(self.members(), {"off": [], "main": [], "second": [channel["id"]]})

    def test_add_with_matched_station(self):
        choice = self.options("2")["choices"][0]
        self.assertEqual(choice, {"label": "Gracenote: Comedy Central (matched by name)", "guide": STATION})
        self.channel("Other", number="41")
        channel = self.added("2", choice["guide"], name=" ")
        self.assertEqual(self.saved_guide(channel), STATION)
        self.assertEqual((channel["name"], channel["number"]), ("Comedy Central", "42"))
        self.assertEqual(self.members(), {"off": [], "main": [channel["id"]], "second": []})

    def test_add_event_stream_keeps_event_guide(self):
        options = self.options("3")
        self.assertEqual((options["event"], options["choices"]), (True, [{"label": "Event guide", "guide": XMLTV}]))
        self.assertEqual(self.add("3", {**XMLTV, "mode": "gracenote"})[0], 400)
        self.assertEqual(self.saved_guide(self.added("3", XMLTV)), XMLTV)

    def test_grid_shows_the_added_stream(self):
        def state():
            rows = self.get("/api/guide/grid", source="provider:p1")["rows"]
            return next((r["state"], r["channel_id"]) for r in rows if r["key"] == "s:p1/1")
        self.assertEqual(state(), ("", None))
        channel = self.added("1", XMLTV)
        self.assertEqual(state(), ("added", channel["id"]))
        keys = [r["key"] for r in self.get("/api/guide/grid")["rows"]]
        self.assertIn("c:%d" % channel["id"], keys)
        self.assertNotIn("s:p1/1", keys)

    def test_add_twice_is_409(self):
        channel = self.added("1", XMLTV)
        for enabled in (True, False):       # one turned off counts: the page offers Turn on
            self.assertEqual(self.request("PUT", "/api/channels/%d" % channel["id"], {"enabled": enabled})[0], 200)
            status, data = self.add("1", XMLTV)
            self.assertEqual((status, data["channel_id"], data["channel_name"], data["state"]),
                             (409, channel["id"], "Raccoon News HD", "added" if enabled else "off"))
        self.assertEqual(len(self.store.get()["channels"]), 1)

    def test_stream_of_a_channel_in_a_lineup_switched_off_is_409(self):
        channel = self.added("1", XMLTV, lineup="second")
        self.change(lambda cfg: cfg["lineups"][2].update(enabled=False))
        self.assertEqual([r["key"] for r in self.get("/api/guide/grid", q="raccoon news")["rows"]], [])
        status, data = self.add("1", XMLTV)
        self.assertEqual((status, data["channel_id"], data["state"]), (409, channel["id"], "added"))
        self.assertEqual(len(self.store.get()["channels"]), 1)

    def test_a_backup_or_an_old_id_is_409(self):
        from app.providers import m3u
        url = "http://host.example/live/new.ts?token=1"
        self.catalog("p1", stream("new", "Raccoon News", tvg_id="raccoon.us", url=url), stream("2", "Cat Court"))
        cid = self.channel("Raccoons", "p1/2", "p1/" + m3u.legacy_stream_id(url))
        status, data = self.add("new", XMLTV)
        self.assertEqual((status, data.get("channel_id")), (409, cid))

    def test_two_at_once_make_one_channel(self):
        self.options("1")
        answers = []
        threads = [threading.Thread(target=lambda: answers.append(self.add("1", XMLTV)[0])) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(answers), [200] + [409] * 7)
        self.assertEqual(len(self.store.get()["channels"]), 1)

    def test_add_from_unpicked_group_leaves_groups(self):
        options = self.options("4")
        channel = self.added("4", options["choices"][0]["guide"])
        self.assertEqual((channel["name"], channel["group"]), ("Cat Court", "Elsewhere"))
        self.assertEqual(self.store.get()["providers"][0]["groups"], ["News", "Games"])

    def test_event_group_changed_during_the_add_is_400(self):
        """The other channels of the group have been switched by then: this one would keep the wrong guide."""
        real = servermod.Handler._guide_new_channel
        for sid, sent, tags in (("1", XMLTV, {"News": {"kind": "slots", "zone": "America/New_York"}}), ("3", XMLTV, {})):
            def prepared(handler, cfg, row):
                found = real(handler, cfg, row)
                self.change(lambda c: c["providers"][0].update(event_groups=tags))
                return found
            with self.subTest(sid), mock.patch.object(servermod.Handler, "_guide_new_channel", prepared):
                self.change(lambda c: c["providers"][0].update(event_groups={"Games": {"kind": "slots", "zone": "America/New_York"}}))
                status, answer = self.add(sid, sent)
                self.assertEqual((status, self.store.get()["channels"]), (400, []), answer)

    def test_stream_gone_during_the_add_is_404(self):
        """A catalog refresh that drops the stream after its options were read adds no channel."""
        real = servermod.Handler._guide_new_channel

        def prepared(handler, cfg, row):
            found = real(handler, cfg, row)
            self.catalog("p1", stream("2", "US| Comedy Central", tvg_id="cc.us"))
            return found
        options = self.options("1")
        with mock.patch.object(servermod.Handler, "_guide_new_channel", prepared):
            status, answer = self.add("1", options["choices"][0]["guide"])
        self.assertEqual((status, self.store.get()["channels"]), (404, []), answer)

    def test_a_refresh_during_the_add_is_read_outside_the_config_lock(self):
        """The catalog is parsed before the update, never while the config lock is held: a refresh in between is read
        once more outside it."""
        real, real_update, real_load = servermod.Handler._guide_new_channel, self.store.update, catalog.load
        inside, loads_inside, calls = [False], [], []

        def prepared(handler, cfg, row):
            found = real(handler, cfg, row)
            calls.append(1)
            if len(calls) == 1:
                time.sleep(0.01)
                self.catalog("p1", stream("1", "US| Raccoon News HD", tvg_id="raccoon.us"), stream("6", "Owl TV"))
            return found

        def update(mutate):
            inside[0] = True
            try:
                return real_update(mutate)
            finally:
                inside[0] = False

        def load(*args, **kwargs):
            loads_inside.append(inside[0])
            return real_load(*args, **kwargs)
        options = self.options("1")
        with mock.patch.object(servermod.Handler, "_guide_new_channel", prepared), \
                mock.patch.object(self.store, "update", update), mock.patch.object(catalog, "load", load):
            status, answer = self.add("1", options["choices"][0]["guide"])
        self.assertEqual(status, 200, answer)
        self.assertEqual((len(calls), len(self.store.get()["channels"])), (2, 1))
        self.assertNotIn(True, loads_inside)       # the old code parsed the new catalog under the lock

    def test_add_unknown_guide_is_400(self):
        for guide_ in (STATION, {**XMLTV, "xmltv_id": "cc.us"}, {**XMLTV, "station_id": "111"}, {}, None, "xmltv"):
            with self.subTest(guide=guide_):
                self.assertEqual(self.add("1", guide_)[0], 400)
        self.assertEqual(self.store.get()["channels"], [])

    def test_bad_name_or_lineup_is_400(self):
        for more in ({"name": 5}, {"lineup": "off"}, {"lineup": "none such"}, {"lineup": ["main"]}):
            with self.subTest(more=more):
                self.assertEqual(self.add("1", XMLTV, **more)[0], 400)
        self.assertEqual(self.store.get()["channels"], [])

    def test_unknown_stream_is_404(self):
        self.change(lambda cfg: cfg["providers"].append(self.provider("p2", "Two", enabled=False)))
        self.catalog("p2", stream("1", "Raccoon News"))
        for pid, sid in (("p1", "99"), ("p9", "1"), ("p2", "1"), ("", "")):
            with self.subTest(provider=pid, stream=sid):
                for path in ("/api/guide/add", "/api/guide/backup-targets"):
                    self.assertEqual(self.request("GET", path, provider=pid, stream_id=sid)[0], 404)
                self.assertEqual(self.add(sid, XMLTV, pid=pid)[0], 404)

    def test_provider_switched_off_meanwhile_is_404(self):
        update = self.store.update

        def late(mutate):
            update(lambda cfg: cfg["providers"][0].update(enabled=False))
            return update(mutate)
        with mock.patch.object(self.store, "update", late):
            self.assertEqual(self.add("1", XMLTV)[0], 404)
        self.assertEqual(self.store.get()["channels"], [])

    def test_options_do_not_change_the_config(self):
        self.change(lambda cfg: [lu.update(enabled=False) for lu in cfg["lineups"]])
        before, copied = self.store.get(), copy.deepcopy(self.store.get())
        self.assertEqual(self.options("1")["lineups"], [])
        self.assertIs(self.store.get(), before)
        self.assertEqual(before, copied)
        channel = self.added("1", XMLTV)        # as every other way to add: a new lineup takes it
        self.assertEqual(self.members(), {"off": [], "main": [], "second": [], "main-2": [channel["id"]]})

    def test_another_site_cannot_add(self):
        body = {"provider": "p1", "stream_id": "1", "guide": XMLTV}
        self.assertEqual(self.request("POST", "/api/guide/add", body, {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.request("PUT", "/api/guide/add", body)[0], 405)
        self.assertEqual(self.store.get()["channels"], [])


class BackupTest(GuideApiCase):
    def targets(self, sid):
        return [(c["id"], c["number"], c["name"], c["reason"]) for c in self.get(
            "/api/guide/backup-targets", provider="p1", stream_id=sid)["channels"]]

    def test_backup_targets_order(self):
        ten = self.channel("Cat Court", number="10")
        nine = self.channel("Raccoon News", number="9")
        none = self.channel("Dog Park")
        name = self.channel("Comedy Central HD", number="30")
        west = self.channel("Comedy Central West", number="2")
        station = self.channel("Laughs", number="40", guide=STATION)
        self.channel("Comedy Central", "p1/2", number="1")                      # has it already
        self.channel("Comedy Central", number="3", enabled=False)
        self.assertEqual(self.targets("2"), [
            (station, "40", "Laughs", "same Gracenote station"), (name, "30", "Comedy Central HD", "same name"),
            (west, "2", "Comedy Central West", "same name, other coast feed"), (nine, "9", "Raccoon News", ""), (ten, "10", "Cat Court", ""),
            (none, "", "Dog Park", "")])

    def test_same_guide_id_is_likely(self):
        cid = self.channel("The Trash Report", number="1", guide=XMLTV)
        self.assertEqual(self.targets("1"), [(cid, "1", "The Trash Report", "same guide ID, different name")])
        cid = self.channel("Raccoon News", number="2", guide=XMLTV)
        self.assertEqual(self.targets("1")[0], (cid, "2", "Raccoon News", "same name"))

    def test_fast_stream_backs_up_only_by_station(self):
        cid = self.channel("Raccoon News", number="1", guide=XMLTV)
        self.catalog("p1", stream("1", "US| Raccoon News HD", "Pluto TV", tvg_id="raccoon.us"))
        self.assertEqual(self.targets("1"), [(cid, "1", "Raccoon News", "")])

    def test_numbers_are_those_on_the_page(self):
        cid = self.channel("Raccoon News", number="9")
        self.index("dvr", {"HDHR/7": "Cat Comedy Night"}, {"M3U-coaxmain/coax-%d" % cid: {
            "device": "M3U-coaxmain", "id": "coax-%d" % cid, "number": "109", "name": "Raccoon News",
            "enabled": True}})
        self.assertIn(("c:%d" % cid, "109"), [(r["key"], r["number"]) for r in self.get("/api/guide/grid")["rows"]])
        self.assertEqual(self.targets("4"), [(cid, "109", "Raccoon News", "")])

    def test_attach_appends_last(self):
        cid = self.channel("Comedy Central", "p1/4", "p1/1", number="3")
        self.assertEqual([t[0] for t in self.targets("2")], [cid])
        status, view = self.request("POST", "/api/channels/%d/streams" % cid, {
            "mode": "append", "streams": [{"provider": "p1", "stream_id": "2"}]})
        self.assertEqual((status, [r["stream_id"] for r in view["streams"]]), (200, ["4", "1", "2"]))
        self.assertEqual(self.targets("2"), [])
        rows = self.get("/api/guide/grid", source="provider:p1")["rows"]
        self.assertEqual(next((r["state"], r["channel_id"]) for r in rows if r["key"] == "s:p1/2"), ("added", cid))


class WatchFeedsApiTest(GuideApiCase):
    def test_watch_header_and_feeds(self):
        cid = self.channel("Raccoon News", "p1/1", "p1/2")
        data = self.get("/api/guide/watch", row="c:%d" % cid)
        self.assertEqual((data["name"], data["line"]), ("Raccoon News", "coax"))
        self.assertEqual([(f["index"], f["kind"], f["provider"], f["stream_id"], f["label"]) for f in data["feeds"]],
                         [(0, "stream", "p1", "1", "One"), (1, "stream", "p1", "2", "One")])
        self.assertEqual(self.get("/api/guide/watch", row="d:HDHR/7")["feeds"][0]["detail"], "Ch 7")
        stream = self.get("/api/guide/watch", row="s:p1/5")
        self.assertEqual((stream["name"], stream["line"]), ("Stream 5", "One \u00b7 News"))
        for secret in ("host.example", "someuser", "somepass"):
            self.assertNotIn(secret, json.dumps(stream))

    def test_watch_unknown_row_is_404(self):
        status, data = self.request("GET", "/api/guide/watch", row="c:999")
        self.assertEqual(status, 404)
        self.assertIn("error", data)
        status, data = self.request("GET", "/api/guide/watch")
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
