import copy
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
import weakref
from unittest import mock

import requests
import urllib3

from app import channels_dvr, guide, main, server
from app.channels_dvr import DvrError
from app.config import ConfigStore
from app.guide import browse, dvrguide, eventindex, index

NOW = 1796587200        # the fixtures' "now"
HOUR, DAY = 3600, 86400
MAIN, TUNER = "M3U-coaxmain", "0000ABCD"
FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "guide")


def fixture(name):
    with open(os.path.join(FIXTURES, "dvr_%s.json" % name), encoding="utf-8") as f:
        return json.load(f)


class Answer(list):
    """A list that can be watched with a weak reference."""


class FakeDvr:
    """channels_dvr._call against the fixtures. The guide honors time and duration, as Channels DVR does."""

    def __init__(self):
        self.devices, self.guide, self.collections = fixture("devices"), fixture("guide"), fixture("collections")
        self.calls = []             # (method, path)
        self.fail = {}              # path prefix: exception
        self.held, self.most_held = [], 0
        self.during = None          # called before each guide answer

    def __call__(self, cfg, method, path, body=None, timeout=10, missing_ok=False):
        self.calls.append((method, path))
        for prefix, error in self.fail.items():
            if path.startswith(prefix):
                raise error
        if path == "/devices":
            return copy.deepcopy(self.devices)
        if path == "/dvr/collections/channels":
            return copy.deepcopy(self.collections)
        url = urllib.parse.urlsplit(path)
        device = urllib.parse.unquote(url.path.split("/")[2])
        query = {k: int(v[0]) for k, v in urllib.parse.parse_qs(url.query).items()}
        if self.during:
            self.during()
        begin, end = query["time"], query["time"] + query["duration"]
        answer = Answer()
        for row in copy.deepcopy(self.guide.get(device, [])):
            row["Airings"] = [a for a in row["Airings"]
                              if a["Time"] < end and a["Time"] + a["Duration"] > begin] or None
            answer.append(row)
        self.held = [ref for ref in self.held if ref() is not None] + [weakref.ref(answer)]
        self.most_held = max(self.most_held, len(self.held))
        return answer

    def guide_paths(self, device=""):
        return [p for _m, p in self.calls if p.startswith("/devices/" + device)]

    def channel(self, device, number):
        return next(c for d in self.devices if d["DeviceID"] == device for c in d["Channels"]
                    if c["GuideNumber"] == number)

    def add(self, device, number, start, title, source="tms", length=HOUR, **more):
        row = next(r for r in self.guide[device] if r["Channel"]["Number"] == number)
        row["Airings"].append({"Source": source, "Channel": number, "Time": start, "Duration": length,
                               "Title": title, "ProgramID": "", **more})


class GuideCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name
        patch = mock.patch.object(guide, "CACHE_DIR", os.path.join(tmp.name, "cache"))
        patch.start()
        self.addCleanup(patch.stop)
        index._notes.clear()
        index._logged.clear()
        self.dvr = FakeDvr()
        self.config = {"channels_dvr": {"url": "http://dvr.example:8089"}}

    def read(self, now=NOW):
        return dvrguide.read(self.config, call=self.dvr, now=now)

    def channels(self):
        with index.Reader("dvr", now=NOW) as r:
            return r.channels()

    def programs(self, key):
        with index.Reader("dvr", now=NOW) as r:
            return r.programs([key], 0, NOW + 30 * DAY).get(key, [])

    def titles(self, key):
        return [p.title for p in self.programs(key)]


class ReadTest(GuideCase):
    def test_only_a_number_is_a_gracenote_station(self):
        """A custom source gives the XMLTV id there. Beside the real station it made the name ambiguous."""
        for given, station in (("990001", "990001"), (" 990001 ", "990001"), (990001, "990001"), ("Raccoon.us", ""),
                               ("coax-5", ""), ("", ""), (None, ""), ("\u0663", "")):
            with self.subTest(given=given):
                device = {"DeviceID": "M3U-Attic", "Channels": [{"ID": "5", "GuideName": "Raccoon", "Station": given}]}
                self.assertEqual(dvrguide._channels(device, {}, False)["5"]["station"], station)

    def test_channels_and_programs(self):
        count = self.read()
        channels = self.channels()
        self.assertEqual(set(channels), {MAIN + "/coax-1", MAIN + "/coax-2", MAIN + "/coax-3", MAIN + "/coax-4",
                                         TUNER + "/7.1", TUNER + "/7.2"})
        self.assertEqual(channels[MAIN + "/coax-1"], {
            "id": "coax-1", "device": MAIN, "source": "coax Main", "number": "101", "name": "Raccoon Network HD",
            "call_sign": "RACNHD", "station": "990001", "logo": "http://logos.example/raccoon.png", "hd": True,
            "favorite": True, "enabled": True, "collections": ["Critters", "Court Shows"]})
        self.assertEqual(channels[TUNER + "/7.2"], {
            "id": "7.2", "device": TUNER, "source": "Attic Tuner", "number": "7.2", "name": "Badger Classics",
            "call_sign": "", "station": "990072", "logo": "", "hd": None, "favorite": False, "enabled": True,
            "collections": []})
        self.assertEqual(channels[TUNER + "/7.1"]["collections"], ["Critters"])
        programs = self.programs(MAIN + "/coax-1")
        self.assertEqual(programs[0], index.Program(
            MAIN + "/coax-1", NOW - 1800, NOW + 1800, "Raccoon Rescue", "The Attic",
            "A family of raccoons is found in the attic.", "http://images.example/rescue.jpg", "EP990000010003",
            episode="1.3", genres="Episode\nSeries\nReality"))
        self.assertEqual([p.title for p in programs],
                         ["Raccoon Rescue", "Raccoon Network", "Paid Programming", "The Great Trash Heist",
                          "Critter Football", "Raccoon Midnight"])
        self.assertEqual(count, 9)
        with index.Reader("dvr") as r:
            self.assertEqual(r.meta, {"read_at": NOW, "programs": 9})

    def test_hd_flag_only_when_channels_dvr_gives_one(self):
        """Without one the Guide page goes by the name (browse._quality)."""
        self.dvr.channel(TUNER, "7.2")["GuideName"] = "Badger Classics HD"
        self.dvr.channel(TUNER, "7.1")["HD"] = 0
        self.read()
        self.assertEqual([self.channels()[TUNER + "/" + c]["hd"] for c in ("7.1", "7.2")], [False, None])
        self.assertEqual(browse._quality("Badger Classics HD", [None]), "hd")

    def test_stream_url_and_login_never_stored(self):
        """A coax channel made from a stream without a name has the stream's URL for a name in Channels DVR too."""
        self.config["providers"] = [{"lines": [{"username": "someuser", "password": "somepass"}]}]
        self.dvr.channel(MAIN, "101").update(GuideName="http://host.example/live/someuser/somepass/9.ts",
                                             Logo="http://host.example/someuser/somepass/1.png")
        for row in self.dvr.guide[MAIN]:
            if row["Channel"].get("ChannelID") == "coax-1":
                row["Channel"]["CallSign"] = "http://host.example/live/someuser/somepass/9.ts"
        self.read()
        self.assertEqual([self.channels()[MAIN + "/coax-1"][k] for k in ("name", "logo", "call_sign")], ["", "", ""])
        with open(index.path("dvr"), "rb") as f:
            self.assertNotIn(b"somepass", f.read())

    def test_episode_parts_are_one_based_and_optional(self):
        for season, number, expected in [(0, 1, ".1"), ("02", "003", "2.3"), (4, None, "4."),
                                         (False, True, ""), (-1, "0", ""), ("x", 10000, "")]:
            with self.subTest(season=season, number=number):
                self.assertEqual(dvrguide._episode({"SeasonNumber": season, "EpisodeNumber": number}), expected)

    def test_subtitle_is_the_event_then_the_episode(self):
        self.read()
        subtitles = {p.title: p.subtitle for p in self.programs(MAIN + "/coax-1")}
        self.assertEqual(subtitles["Critter Football"], "Badgers at Otters")
        self.assertEqual(subtitles["Raccoon Midnight"], "Across the Line")
        self.assertEqual(subtitles["The Great Trash Heist"], "")

    def test_genres_and_categories(self):
        self.dvr.add(MAIN, "101", NOW + 5 * DAY, "Otter Bowl", Genres=["Football"], Categories=["Sports event", "football"])
        self.dvr.add(MAIN, "101", NOW + 5 * DAY + HOUR, "Badger Hour", Genres=None, Categories="Series")
        self.read()
        self.assertEqual([p.genres for p in self.programs(MAIN + "/coax-1")[-2:]], ["Sports event\nfootball", ""])

    def test_long_titles_and_subtitles_are_cut(self):
        self.dvr.add(MAIN, "101", NOW + 5 * DAY, "Cats " * 1000, EpisodeTitle="Derby, new" * 1000)
        self.read()
        long = self.programs(MAIN + "/coax-1")[-1]
        self.assertEqual((len(long.title), len(long.subtitle)), (index.TITLE_MAX, index.TITLE_MAX))

    def test_a_cut_never_hides_a_login(self):
        self.config["providers"] = [{"lines": [{"username": "someuser", "password": "somepass-that-is-long"}]}]
        login = "Cats " * 94 + "live/someuser/somepass-that-is-long/9.ts"
        self.dvr.add(MAIN, "101", NOW + 5 * DAY, login)
        self.dvr.add(MAIN, "101", NOW + 6 * DAY, "Cats", EpisodeTitle=login)
        self.read()
        self.assertEqual([(p.title, p.subtitle) for p in self.programs(MAIN + "/coax-1")][-1], ("Cats", ""))
        with open(index.path("dvr"), "rb") as f:
            self.assertNotIn(b"somepass", f.read())

    def test_program_id_only_for_gracenote_episodes_and_movies(self):
        self.read()
        ids = {p.title: p.program_id for p in self.programs(MAIN + "/coax-1") + self.programs(MAIN + "/coax-2")}
        self.assertEqual(ids, {
            "Raccoon Rescue": "EP990000010003", "Raccoon Network": "", "Paid Programming": "",
            "The Great Trash Heist": "MV990002000000", "Critter Football": "EP990003000042",
            "Raccoon Midnight": "EP990004000007", "Judge Whiskers": ""})

    def test_hidden_channel_has_no_programs(self):
        # Channels DVR leaves hidden channels out of its guide. Should one be in it, it is skipped.
        for cid, number in (("coax-3", "103"), ("coax-4", "104")):
            self.dvr.guide[MAIN].append({"Channel": {"DeviceID": MAIN, "ChannelID": cid, "Number": number},
                                         "Airings": []})
            self.dvr.add(MAIN, number, NOW, "Hidden Show")
        self.read()
        for cid in ("coax-3", "coax-4"):
            self.assertIs(self.channels()[MAIN + "/" + cid]["enabled"], False)
            self.assertEqual(self.programs(MAIN + "/" + cid), [])

    def test_enabled_zero_alone_is_off(self):
        self.dvr.channel(MAIN, "102")["Enabled"] = 0
        self.dvr.channel(MAIN, "101")["Enabled"] = 1
        self.read()
        self.assertIs(self.channels()[MAIN + "/coax-2"]["enabled"], False)
        self.assertIs(self.channels()[MAIN + "/coax-1"]["enabled"], True)
        self.assertEqual(self.programs(MAIN + "/coax-2"), [])

    def test_disabled_device_is_listed_but_not_asked(self):
        self.dvr.devices[1]["Disabled"] = True
        self.read()
        self.assertIs(self.channels()[TUNER + "/7.1"]["enabled"], False)
        self.assertEqual(self.dvr.guide_paths(TUNER), [])

    def test_device_without_an_enabled_channel_is_not_asked(self):
        for ch in self.dvr.devices[1]["Channels"]:
            ch["Hidden"] = 1
        self.dvr.devices.append({"DeviceID": "EMPTY", "Channels": None})
        self.read()
        self.assertEqual(self.dvr.guide_paths(TUNER) + self.dvr.guide_paths("EMPTY"), [])

    def test_only_get_and_never_any(self):
        self.read()
        self.assertEqual({method for method, _path in self.dvr.calls}, {"GET"})
        self.assertFalse([path for _method, path in self.dvr.calls if "ANY" in path])

    def test_one_device_and_one_day_at_a_time(self):
        self.read()
        for device in (MAIN, TUNER):
            windows = [{k: int(v[0]) for k, v in urllib.parse.parse_qs(p.split("?")[1]).items()}
                       for p in self.dvr.guide_paths(device)]
            self.assertEqual(len(windows), 15)
            self.assertEqual(windows[0]["time"], NOW - DAY)
            self.assertEqual(windows[-1]["time"] + windows[-1]["duration"], NOW + 14 * DAY)
            self.assertLessEqual(max(w["duration"] for w in windows), DAY)
            for a, b in zip(windows, windows[1:]):
                self.assertEqual(a["time"] + a["duration"], b["time"])

    def test_holds_one_answer_at_a_time(self):
        self.read()
        self.assertEqual(self.dvr.most_held, 1)

    def test_device_id_is_quoted(self):
        self.dvr.devices = [{"DeviceID": "odd/id ?", "Channels": [{"ID": "1", "GuideNumber": "1", "GuideName": "One"}]}]
        self.read()
        self.assertTrue(self.dvr.guide_paths()[0].startswith("/devices/odd%2Fid%20%3F/guide?time="))
        self.assertEqual(self.channels()["odd/id ?/1"]["source"], "odd/id ?")     # no FriendlyName

    def test_airing_in_two_answers_is_stored_once(self):
        self.dvr.add(TUNER, "7.2", NOW - HOUR // 2, "Across the boundary")
        self.read()
        crossing = [p for p in self.programs(TUNER + "/7.2") if p.start < NOW < p.stop]
        self.assertEqual([p.title for p in crossing], ["Across the boundary"])

    def test_airing_longer_than_a_day_is_stored_once(self):
        self.dvr.add(TUNER, "7.2", NOW, "Badger Marathon", length=3 * DAY)
        self.read()
        self.assertEqual(self.titles(TUNER + "/7.2"), ["Badger Marathon"])

    def test_placeholder_is_dropped(self):
        self.dvr.add(TUNER, "7.2", NOW + HOUR, "Looks Like a Show", source="placeholder")
        self.read()
        self.assertEqual(self.programs(TUNER + "/7.2"), [])

    def test_filler_of_other_sources_is_dropped(self):
        self.read()
        self.assertEqual(self.titles(MAIN + "/coax-2"), ["Judge Whiskers"])

    def test_channel_with_one_show_keeps_its_guide(self):
        name = self.dvr.channel(MAIN, "101")["GuideName"]
        for i, more in enumerate(({"EpisodeTitle": "Rescue Bay"}, {"EventTitle": "Cats at Dogs", "EpisodeTitle": name},
                                  {"EpisodeTitle": name}, {"EpisodeTitle": "11 PM"}, {})):
            self.dvr.add(MAIN, "101", NOW + 10 * DAY + i * HOUR, name, "xmltv:x", **more)
        self.read()
        self.assertEqual([p.subtitle for p in self.programs(MAIN + "/coax-1") if p.title == name],
                         ["Rescue Bay", "Cats at Dogs"])

    def test_gracenote_title_equal_to_channel_is_kept(self):
        self.dvr.add(MAIN, "101", NOW + 8 * HOUR, "Raccoon Network HD", source="xmltv:other")
        self.read()
        self.assertIn("Raccoon Network", self.titles(MAIN + "/coax-1"))
        self.assertNotIn("Raccoon Network HD", self.titles(MAIN + "/coax-1"))

    def test_row_of_another_device_or_no_channel_is_skipped(self):
        self.dvr.guide[TUNER].append({"Channel": {"DeviceID": MAIN, "ChannelID": "7.1", "Number": "9"}, "Airings": []})
        self.dvr.add(TUNER, "9", NOW + 5 * HOUR, "Not This Tuner")
        self.dvr.guide[TUNER].append({"Channel": None, "Airings": []})
        self.read()
        self.assertEqual(self.titles(TUNER + "/7.1"), ["Paid Programming", "Raccoon Rescue"])

    def test_unusable_airings_are_skipped(self):
        self.dvr.add(TUNER, "7.2", NOW, "")
        self.dvr.add(TUNER, "7.2", NOW + HOUR, None)
        self.dvr.add(TUNER, "7.2", NOW + 2 * HOUR, "No Length", length=0)
        real = self.dvr

        def call(cfg, method, path, **kw):
            answer = real(cfg, method, path, **kw)
            if "/guide?" in path:
                for row in answer:
                    row["Airings"] = (row["Airings"] or []) + [{"Source": "tms", "Title": "No Time"}, None]
            return answer
        dvrguide.read(self.config, call=call, now=NOW)
        self.assertEqual(self.titles(TUNER + "/7.2"), ["No Length"])      # the index guesses its end
        self.assertNotIn("No Time", self.titles(TUNER + "/7.1"))

    def test_favorites_not_known_without_the_field(self):
        del self.dvr.channel(MAIN, "101")["Favorite"]
        self.read()
        self.assertEqual({c["favorite"] for c in self.channels().values()}, {None})

    def test_secrets_of_a_device_are_not_stored(self):
        self.dvr.devices[1]["DeviceAuth"] = "made-up-secret"
        self.read()
        with open(index.path("dvr"), "rb") as f:
            self.assertNotIn(b"made-up-secret", f.read())

    def test_failed_device_keeps_old_copy(self):
        self.read()
        before = index.stamp("dvr")
        self.dvr.fail["/devices/" + TUNER] = DvrError("no answer")
        with self.assertRaises(DvrError):
            self.read(NOW + 4 * HOUR)
        self.assertEqual(index.stamp("dvr"), before)
        self.assertEqual(os.listdir(guide.CACHE_DIR), ["guide-dvr.db"])     # no temporary file left

    def test_answer_that_is_no_list_fails(self):
        self.dvr.devices = "<html>Sign in</html>"
        with self.assertRaises(ValueError):
            self.read()
        self.assertIsNone(index.stamp("dvr"))

    def test_no_program_at_all_keeps_old_copy(self):
        self.read()
        before = index.stamp("dvr")
        self.dvr.guide = {}
        with self.assertRaises(ValueError):
            self.read(NOW + 4 * HOUR)
        self.assertEqual(index.stamp("dvr"), before)

    def test_no_enabled_channel_left_replaces_the_copy(self):
        self.read()
        for ch in self.dvr.devices[0]["Channels"]:
            ch["Hidden"] = True
        self.dvr.devices[1]["Disabled"] = True
        self.assertEqual(self.read(now=NOW + HOUR), 0)
        self.assertEqual({c["enabled"] for c in self.channels().values()}, {False})
        self.assertEqual(self.titles(MAIN + "/coax-1"), [])

    def test_collections_failure_is_not_fatal(self):
        for broken in (DvrError("failed for http://me:hunter2@dvr.example password=hunter2"), None):
            if broken:
                self.dvr.fail["/dvr/collections"] = broken
            else:
                self.dvr.fail, self.dvr.collections = {}, "not a list"
            with self.assertLogs("coax.guide.dvrguide", "WARNING") as logs:
                self.assertEqual(self.read(), 9)
            self.assertNotIn("hunter2", "".join(logs.output))
            self.assertEqual({tuple(c["collections"]) for c in self.channels().values()}, {()})

    def test_collections_failure_keeps_those_of_the_copy(self):
        """A failed read of the collections keeps the lists of the last copy. An empty answer is no collection."""
        self.read()
        self.dvr.fail["/dvr/collections"] = DvrError("timed out")
        with self.assertLogs("coax.guide.dvrguide", "WARNING"):
            self.read(now=NOW + HOUR)
        self.assertEqual(self.channels()[TUNER + "/7.1"]["collections"], ["Critters"])
        self.dvr.fail, self.dvr.collections = {}, []
        self.read(now=NOW + 2 * HOUR)
        self.assertEqual({tuple(c["collections"]) for c in self.channels().values()}, {()})


class Store:
    def __init__(self, config):
        self.config = config
        self.listeners = []

    def get(self):
        return self.config

    def set_url(self, url):
        old, self.config = self.config, {"channels_dvr": {"url": url}}
        for listener in self.listeners:
            listener(old, self.config)


class TimerTest(GuideCase):
    def setUp(self):
        super().setUp()
        self.now = NOW
        self.store = Store(self.config)
        self.reads, self.rebuilds = [], []
        self.timer = self.make()

    def make(self, read=None, rebuild=None, **more):
        timer = dvrguide.Timer(self.store, read=read or self.fake_read, rebuild=rebuild or self.rebuilds.append,
                               clock=lambda: self.now, **more)
        self.store.listeners = [timer.on_config]
        return timer

    def fake_read(self, config, now=None, between=None):
        self.reads.append(config["channels_dvr"]["url"])
        return dvrguide.read(config, call=self.dvr, now=now, between=between)

    def at(self, seconds, timer=None):
        self.now = NOW + seconds
        (timer or self.timer).tick()
        return len(self.reads)

    def fail(self):
        self.dvr.fail["/devices"] = DvrError("could not reach http://me:hunter2@dvr.example")

    def quiet_tick(self, seconds):
        with self.assertLogs("coax.guide.dvrguide", "WARNING") as logs:
            self.at(seconds)
        return "".join(logs.output)

    def test_four_hours(self):
        self.assertEqual(self.at(0), 1)
        self.assertEqual(self.at(4 * HOUR - 60), 1)
        self.assertEqual(self.at(4 * HOUR), 2)

    def test_empty_copy_is_read_again_after_fifteen_minutes(self):
        guide_, self.dvr.guide = self.dvr.guide, {}         # Channels DVR has no guide data yet
        self.assertEqual(self.at(0), 1)
        self.assertEqual(index.status()["dvr"], {"read_at": NOW, "programs": 0, "error": ""})
        self.assertEqual(self.at(15 * 60 - 1), 1)
        self.assertEqual(self.at(15 * 60), 2)
        self.dvr.guide = guide_
        self.timer = self.make()                            # also after a restart
        self.assertEqual(self.at(30 * 60 - 1), 2)
        self.assertEqual(self.at(30 * 60), 3)
        self.assertEqual(index.status()["dvr"]["programs"], 9)
        self.assertEqual(self.at(30 * 60 + 4 * HOUR - 1), 3)

    def test_no_channel_enabled_costs_only_small_requests(self):
        for device in self.dvr.devices:
            for ch in device["Channels"]:
                ch["Hidden"] = True
        self.assertEqual((self.at(0), self.at(15 * 60)), (1, 2))
        self.assertEqual(self.dvr.calls, [("GET", "/devices"), ("GET", "/dvr/collections/channels")] * 2)

    def test_devices_that_are_none_keep_the_copy(self):
        self.at(0)
        for n, devices in enumerate(([{}], ["x"], [{"DeviceID": ""}, None]), 1):
            self.dvr.devices = devices
            self.quiet_tick(4 * n * HOUR)
            status = index.status()["dvr"]
            self.assertEqual((status["read_at"], status["programs"]), (NOW, 9))
            self.assertIn("/devices", status["error"])
        for n, devices in enumerate((None, []), 4):     # a server without a source
            self.dvr.devices = devices
            self.at(4 * n * HOUR)
            self.assertEqual(index.status()["dvr"], {"read_at": NOW + 4 * n * HOUR, "programs": 0, "error": ""})

    def test_restart_goes_by_the_age_of_the_copy(self):
        self.at(0)
        self.assertEqual(self.at(4 * HOUR - 60, self.make()), 1)
        self.assertEqual(self.at(4 * HOUR, self.make()), 2)

    def test_copy_from_the_future_is_read_again(self):
        self.at(0)
        self.assertEqual(self.at(-DAY), 2)

    def test_damaged_copy_is_read_again(self):
        self.at(0)
        with open(index.path("dvr"), "wb") as f:
            f.write(b"not a database, not even close" * 100)
        with self.assertLogs("coax.guide.index", "WARNING"):
            self.assertEqual(self.at(60), 2)
        self.assertEqual(index.status()["dvr"]["error"], "")

    def test_fifteen_minutes_after_failure(self):
        self.fail()
        logged = self.quiet_tick(0)
        self.assertNotIn("hunter2", logged)
        error = index.status()["dvr"]["error"]
        self.assertIn("could not reach", error)
        self.assertNotIn("hunter2", error)
        self.assertEqual(self.at(15 * 60 - 1), 1)
        self.dvr.fail = {}
        self.assertEqual(self.at(15 * 60), 2)
        self.assertEqual(index.status()["dvr"], {"read_at": NOW + 900, "programs": 9, "error": ""})

    def test_fifteen_minutes_from_the_failure_not_the_start(self):
        def slow(config, now=None, between=None):
            self.reads.append(now)
            self.now += 20 * 60
            raise DvrError("no answer")
        timer = self.make(read=slow)
        with self.assertLogs("coax.guide.dvrguide", "WARNING"):
            self.at(0, timer)
            self.assertEqual(self.at(35 * 60 - 1, timer), 1)
            self.assertEqual(self.at(35 * 60, timer), 2)

    def test_failure_keeps_old_copy_and_says_why(self):
        self.at(0)
        self.fail()
        self.quiet_tick(4 * HOUR)
        status = index.status()["dvr"]
        self.assertEqual((status["read_at"], status["programs"]), (NOW, 9))
        self.assertIn("could not reach", status["error"])

    def test_failure_never_shows_the_address(self):
        refused = requests.ConnectionError(urllib3.exceptions.MaxRetryError(
            urllib3.HTTPConnectionPool("dvr.example", 8089), "/tok_SECRET/devices", OSError("refused")))
        timer = self.make(read=dvrguide.read)
        self.store.config["channels_dvr"] = {"url": "http://keith:hunter2@dvr.example:8089/tok_SECRET"}
        with mock.patch.object(channels_dvr.requests, "request", side_effect=refused), \
                self.assertLogs("coax.guide.dvrguide", "WARNING") as logs:
            self.at(0, timer)
        error = index.status()["dvr"]["error"]
        self.assertEqual(error, "could not reach Channels DVR: connection failed (OSError)")
        self.assertIn(error, logs.output[0])
        self.assertEqual([m for m in ("dvr.example", "SECRET", "hunter2") if m in str(logs.output)], [])

    def test_no_url_no_call(self):
        self.store.config = {"channels_dvr": {"url": " "}}
        self.assertEqual(self.at(0), 0)
        self.assertEqual(self.dvr.calls, [])

    def test_url_cleared_while_coax_was_off_drops_the_copy(self):
        self.at(0)
        self.store.config = {"channels_dvr": {"url": ""}}
        self.at(60, self.make())
        self.assertIsNone(index.stamp("dvr"))

    def test_url_changed_while_coax_was_off_drops_the_copy(self):
        """A server that is down then must not leave the other one's guide in place."""
        self.at(0)
        with open(index.path("dvr"), "rb") as f:
            self.assertNotIn(b"dvr.example", f.read())
        self.assertEqual(self.at(60, self.make()), 1)           # the same server
        self.store.config = {"channels_dvr": {"url": "http://other.example:8089"}}
        self.fail()
        timer = self.make()
        with self.assertLogs("coax.guide.dvrguide", "WARNING"):
            self.assertEqual(self.at(120, timer), 2)
        self.assertIsNone(index.stamp("dvr"))

    def test_copy_without_an_address_is_kept_until_a_read(self):
        """One written before the address was kept."""
        self.at(0)
        db = sqlite3.connect(index.path("dvr"))
        db.execute("DELETE FROM meta WHERE k NOT IN ('read_at', 'programs')")
        db.commit()
        db.close()
        self.fail()
        timer = self.make()
        with self.assertLogs("coax.guide.dvrguide", "WARNING"):
            self.assertEqual(self.at(60, timer), 2)
        self.assertEqual(len(self.titles(MAIN + "/coax-1")), 6)
        self.assertIsNotNone(dvrguide.stamp(self.store.config))

    def test_copy_of_another_server_is_never_shown(self):
        """Before the timer has looked, and when a read of the old address ends after the change."""
        catalogs = mock.Mock(get=lambda pid: None)
        browser = browse.Browser(lambda: self.store.config, catalogs, now=lambda: self.now)
        self.at(0)

        def shown():
            info = browser.info()
            return len(browser.rows(browse.Filters())), len(info["dvr_sources"]), info["ages"][0]["read_at"]
        self.assertEqual(shown(), (4, 2, NOW))
        self.store.config = {"channels_dvr": {"url": "http://other.example:8089"}}
        self.assertEqual(shown(), (0, 0, None))
        self.store.config = {"channels_dvr": {"url": "http://dvr.example:8089/"}}
        self.assertEqual(shown(), (4, 2, NOW))

    def test_url_change_drops_old_copy_and_reads(self):
        self.at(0)
        self.store.set_url("http://other.example:8089")
        self.assertIsNone(index.stamp("dvr"))
        self.assertEqual(self.at(1), 2)
        self.assertEqual(self.reads[-1], "http://other.example:8089")
        self.store.set_url("")
        self.assertEqual(index.status(), {})
        self.assertEqual(self.at(2), 2)

    def test_other_config_change_keeps_the_copy(self):
        self.at(0)
        self.store.set_url("http://dvr.example:8089/")      # the same address
        self.assertIsNotNone(index.stamp("dvr"))
        self.assertEqual(self.at(60), 1)

    def test_url_change_after_failure_reads_at_once(self):
        self.fail()
        self.quiet_tick(0)
        self.dvr.fail = {}
        self.store.set_url("http://other.example:8089")
        self.assertEqual(index.status(), {})
        self.assertEqual(self.at(1), 2)

    def test_url_change_during_a_read_leaves_nothing_of_the_old_server(self):
        for failing in (False, True):
            with self.subTest(failing=failing):
                self.store.config = {"channels_dvr": {"url": "http://old.example:8089"}}
                del self.reads[:]

                def change():
                    self.dvr.during = None
                    self.store.set_url("http://new.example:8089")
                    if failing:
                        raise DvrError("the old server went away")
                self.dvr.during = change
                self.at(0)
                self.assertEqual(self.reads, ["http://old.example:8089"])
                self.assertEqual(index.status(), {})
                self.at(1)
                self.assertEqual(self.reads[1:], ["http://new.example:8089"])
                self.assertEqual(index.status()["dvr"]["read_at"], NOW + 1)
                self.store.set_url("")

    def test_events_every_hour(self):
        self.at(0)
        self.at(HOUR - 1)
        self.assertEqual(len(self.rebuilds), 1)
        self.at(HOUR)
        self.assertEqual(self.rebuilds, [self.store.config] * 2)

    def test_a_new_schedule_rebuilds_events_at_the_next_check(self):
        self.at(0)
        for second, name, rebuilds in ((60, "espn-board-soccer-eng.1-2026-12-06.json", 2), (120, "", 2),
                                       (180, "sportsdb-leagues.json", 3), (240, "guide-other.xml", 3)):
            if name:
                with open(os.path.join(guide.cache_dir(), name), "w", encoding="utf-8") as f:
                    f.write("{}")
            self.at(second)
            self.assertEqual(len(self.rebuilds), rebuilds, name)

    def test_only_changed_event_details_in_a_new_sports_index_rebuild_events(self):
        from app.sports import index as sports

        def publish(desc, at):
            tmp = sports.path() + ".tmp"
            db = sqlite3.connect(tmp)
            try:
                db.executescript(sports._SCHEMA)
                db.execute("INSERT INTO meta VALUES ('refreshed_at', ?)", (at,))
                db.execute("INSERT INTO league (key, sport) VALUES ('l', 'Soccer')")
                db.execute("INSERT INTO game (key, league_key, start, timed, description) VALUES ('g', 'l', ?, 1, ?)",
                           (NOW, desc))
                ref = {"provider": "p1", "stream_id": "1", "name": "Otter vs Badger", "evidence": "name"}
                db.execute("INSERT INTO sources (game_key, data) VALUES ('g', ?)", (json.dumps([ref]),))
                db.commit()
            finally:
                db.close()
            os.utime(tmp, (at, at))
            os.replace(tmp, sports.path())

        rebuild = mock.Mock(wraps=eventindex.rebuild)
        self.timer = self.make(rebuild=rebuild)
        self.at(0)
        with mock.patch.object(sports, "event_details", wraps=sports.event_details) as details:
            publish("Round one", NOW)
            self.at(60)
            self.assertEqual(rebuild.call_count, 2)
            publish("Round one", NOW + 1)      # only the refresh time changed
            self.at(120)
            self.at(180)
            self.assertEqual(rebuild.call_count, 2)
            self.assertEqual(details.call_count, 2)
            publish("Round two", NOW + 1)      # same size and timestamp, new file
            self.at(240)
            self.assertEqual(rebuild.call_count, 3)
            os.unlink(sports.path())
            self.at(300)
            self.assertEqual(rebuild.call_count, 4)

    def test_only_xmltv_indexes_of_enabled_providers_rebuild_events(self):
        self.store.config.update(providers=[{"id": "p1"}, {"id": "p2", "enabled": False}],
                                 xmltv_sources=[{"id": "extra"}])
        self.at(0)
        for second, source, count in ((60, "extra", 1), (120, "p2", 1), (180, "p1", 2), (240, "p1", 3)):
            with index.Writer("xmltv-" + source, now=NOW) as writer:
                writer.program("boxing", NOW, NOW + HOUR, "Otter vs Badger", desc="Round %d" % second)
                writer.commit()
            self.at(second)
            self.assertEqual(len(self.rebuilds), count, source)
        os.unlink(index.path("xmltv-p1"))
        self.at(300)
        self.assertEqual(len(self.rebuilds), 4)

    def test_wake_events_rebuilds_events_only(self):
        self.at(0)
        self.timer.wake_events()
        self.assertEqual(self.at(1), 1)
        self.assertEqual(len(self.rebuilds), 2)
        self.at(2)
        self.assertEqual(len(self.rebuilds), 2)

    def test_what_the_event_index_reads_rebuilds_it_at_once(self):
        self.store.config.update(providers=[{"id": "p1", "groups": ["EPL"],
                                             "event_groups": {"EPL": {"kind": "teams", "league": "soccer/eng.1"}}}],
                                 channels=[{"id": 7, "name": "Arsenal", "streams": [{"provider": "p1", "stream_id": "1"}]},
                                           {"id": 8, "name": "Raccoon News", "streams": [{"provider": "p2", "stream_id": "1"}]}])
        self.at(0)

        def change(**fields):
            old = self.store.config
            self.store.config = {**old, **fields}
            for listener in self.store.listeners:
                listener(old, self.store.config)
            self.at(1)
            return len(self.rebuilds)
        renamed = [{**self.store.config["channels"][0], "name": "Chelsea"}, self.store.config["channels"][1]]
        self.assertEqual(change(channels=renamed), 2)
        other = [renamed[0], {**renamed[1], "name": "Cat Court"}]
        self.assertEqual(change(channels=other), 2)          # not in a team group
        self.assertEqual(change(xmltv_sources=[]), 2)
        self.assertEqual(change(providers=[{**self.store.config["providers"][0], "enabled": False}]), 3)
        self.assertEqual(self.reads, [self.store.config["channels_dvr"]["url"]])

    def test_wake_during_a_rebuild_is_not_lost(self):
        def rebuild(config):
            self.rebuilds.append(config)
            if len(self.rebuilds) == 1:
                timer.wake_events()
        timer = self.make(rebuild=rebuild)
        for second in range(3):
            self.at(second, timer)
        self.assertEqual(len(self.rebuilds), 2)

    def test_events_do_not_wait_for_a_long_read(self):
        """Provider streams change during the first day read: the events are rebuilt before the next one is asked for."""
        days, seen = [], []

        def call(config, method, path, **more):
            if "/guide?" in path:
                days.append(path)
                seen.append(len(self.rebuilds))
                if len(days) == 1:
                    timer.wake_events()
            return self.dvr(config, method, path, **more)

        def rebuild(config):
            self.rebuilds.append(config)
            if len(self.rebuilds) == 2:
                raise RuntimeError("password=hunter2")      # and a failed rebuild does not stop the read
        timer = self.make(read=lambda config, **more: dvrguide.read(config, call=call, **more), rebuild=rebuild)
        self.assertNotIn("hunter2", self.quiet(timer))
        self.assertEqual(seen[:3], [1, 2, 2])
        self.assertEqual(len(self.rebuilds), 2)
        self.assertEqual(index.status()["dvr"], {"read_at": NOW, "programs": 9, "error": ""})

    def test_schedules_written_during_a_read_wait_for_its_end(self):
        """A guide refresh writes them one by one: each would rebuild the events."""
        def call(config, method, path, **more):
            with open(os.path.join(guide.cache_dir(), "espn-%d.json" % len(self.dvr.calls)), "w", encoding="utf-8") as f:
                f.write("{}")
            return self.dvr(config, method, path, **more)
        os.makedirs(guide.cache_dir(), exist_ok=True)
        timer = self.make(read=lambda config, **more: dvrguide.read(config, call=call, **more))
        self.at(0, timer)
        self.assertEqual(len(self.rebuilds), 1)
        self.at(60, timer)
        self.assertEqual(len(self.rebuilds), 2)

    def quiet(self, timer):
        with self.assertLogs("coax.guide.dvrguide", "WARNING") as logs:
            self.at(0, timer)
        return "".join(logs.output)

    def test_tick_never_raises(self):
        def broken(*args, **kwargs):
            raise RuntimeError("password=hunter2")
        with self.assertLogs("coax.guide.dvrguide", "WARNING") as logs:
            self.at(0, self.make(read=broken, rebuild=broken))
            with mock.patch.object(self.store, "get", broken):
                self.at(DAY, self.make())
            with mock.patch.object(index, "open_reader", broken):
                self.at(2 * DAY, self.make())
        self.assertNotIn("hunter2", "".join(logs.output))

    def test_failed_events_do_not_stop_the_guide(self):
        def broken(config):
            raise RuntimeError("no")
        with self.assertLogs("coax.guide.dvrguide", "WARNING"):
            self.assertEqual(self.at(0, self.make(rebuild=broken)), 1)

    def test_rows_are_prepared_after_the_indexes(self):
        order = []

        def read(config, now=None, between=None):
            order.append("read")
            return self.fake_read(config, now=now)
        timer = self.make(read=read, rebuild=lambda config: order.append("events"), prepare=lambda: order.append("rows"))
        self.at(0, timer)
        self.assertEqual(order, ["events", "read", "rows"])
        self.at(60, timer)          # a provider's index is written elsewhere: Browser.prepare sees if there is a new one
        self.assertEqual(order, ["events", "read", "rows", "rows"])

    def test_failed_rows_stop_nothing(self):
        def broken():
            raise RuntimeError("http://host.example/get.php?username=me&password=hunter2")
        timer = self.make(prepare=broken)
        with self.assertLogs("coax.guide.dvrguide", "WARNING") as logs:
            self.assertEqual(self.at(0, timer), 1)
            self.assertEqual(self.at(4 * HOUR, timer), 2)
        self.assertNotIn("hunter2", "".join(logs.output))

    def test_start_and_stop_never_wait(self):
        reading, release, again = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(config, now=None, between=None):
            reading.set()
            release.wait(10)

        def rebuild(config):
            self.rebuilds.append(config)
            if len(self.rebuilds) == 2:
                again.set()
        timer = self.make(read=slow, rebuild=rebuild)
        self.assertIs(timer.start(), timer)
        self.assertTrue(reading.wait(10))
        self.assertTrue(timer.thread.daemon)
        timer.wake_events()
        self.assertFalse(again.is_set())
        release.set()
        self.assertTrue(again.wait(10))         # at once, not at the next check
        timer.stop()
        timer.thread.join(10)
        self.assertFalse(timer.thread.is_alive())


class WiringTest(GuideCase):
    def setUp(self):
        super().setUp()
        self.store = ConfigStore(os.path.join(self.folder, "config.json"))
        self.store.load()

    def test_main_starts_it_and_listens(self):
        with mock.patch.object(dvrguide.Timer, "start", autospec=True, side_effect=lambda timer: timer) as start:
            timer = main.start_guide(self.store)
        start.assert_called_once_with(timer)
        self.assertIn(timer.on_config, self.store.listeners)

    def test_the_timer_prepares_what_the_page_shows(self):
        app = server.App(self.store)
        with mock.patch.object(dvrguide.Timer, "start", autospec=True, side_effect=lambda timer: timer):
            timer = main.start_guide(self.store, lambda: app.browser.prepare())
        self.assertIsNone(app._browser)         # not made before the timer runs
        with mock.patch("app.guide.browse._build", return_value=[]) as build:
            timer.tick()
            self.assertEqual(build.call_count, 0)       # nobody has opened the page
            app.browser.info()
            timer.tick()
            self.assertEqual(build.call_count, 1)
            timer.wake_events()
            timer.tick()
            app.browser.info()
        self.assertEqual(build.call_count, 2)

    def test_main_goes_on_without_it(self):
        with mock.patch.object(dvrguide, "Timer", side_effect=RuntimeError("no")), self.assertLogs("coax", "ERROR"):
            self.assertIsNone(main.start_guide(self.store))

    def test_provider_refresh_wakes_events_after_names_are_recorded(self):
        app = server.App(self.store)
        app.on_refresh({"id": "p1"}, {})        # works without a timer
        order = []
        app.guide = mock.Mock()
        app.guide.wake_events.side_effect = lambda: order.append("wake")
        with mock.patch("app.guide.events.record_names", side_effect=lambda *a: order.append("names")):
            app.on_refresh({"id": "p1"}, {})
        self.assertEqual(order, ["names", "wake"])

    def test_first_download_of_a_provider_wakes_events(self):
        app = server.App(self.store)
        app.guide = mock.Mock()
        with mock.patch("app.providers.catalog.refresh", return_value={"streams": [], "groups": []}):
            self.assertTrue(app._refresh({"id": "p1", "name": "One", "lines": []})["ok"])
        app.guide.wake_events.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
