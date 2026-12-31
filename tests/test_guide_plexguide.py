"""Tests for app.guide.plexguide: Plex's guide service read into an XMLTV file (made-up answers in the service's
shape, no network)."""

import calendar
import json
import os
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from app import config as appconfig
from app import guide
from app.guide import plexguide, xmltv

LINEUP = "5fc76ddc3d6790002db3a8e4"
RACCOON = "5fc705e3dd53a6002d8f8d66"
CATS = "5fc70603336b43002e137eca"
OTTER = "5fc705eb052f6f002ef4608c"
NOW = calendar.timegm((2026, 12, 8, 16, 0, 0))       # a Tuesday, 16:00 UTC
HOUR = 3600


def at(day, hour, minute=0):
    return calendar.timegm((2026, 12, day, hour, minute, 0))


def channels_answer():
    return {"MediaContainer": {"title": "Raccoon Cable", "size": 3, "Channel": [
        {"callSign": "RACN", "gridKey": RACCOON, "title": "Raccoon Network HD", "vcn": "001", "language": "en",
         "thumb": "https://img.test/raccoon.png", "isHd": True},
        {"callSign": "WCAT", "affiliateCallSign": "CATS", "gridKey": CATS, "title": "Cat Courtroom", "vcn": "002",
         "thumb": "https://img.test/cats.png"},
        {"callSign": "OTTR", "gridKey": OTTER, "title": "Otter Sports", "vcn": "003"},
    ]}}


def episode(key, begins, ends, show="Judge Whiskers", title="The Stolen Yarn", **more):
    item = {"ratingKey": key, "type": "episode", "grandparentTitle": show, "title": title,
            "summary": "A neighbor wants a ball of yarn back.", "contentRating": "TV-PG", "parentIndex": 17,
            "index": 91, "year": 2012, "originallyAvailableAt": "2012-12-04T12:00:00Z",
            "grandparentThumb": "https://img.test/whiskers.jpg",
            "Genre": [{"tag": "Reality"}, {"tag": "Law"}],
            "Media": [{"beginsAt": begins, "endsAt": ends, "videoResolution": "1080", "premiere": False,
                       "live": False}]}
    item.update(more)
    return item


def movie(key, begins, ends):
    return {"ratingKey": key, "type": "movie", "title": "Night of the Possum", "year": 1987,
            "summary": "A possum will not leave.", "thumb": "https://img.test/possum.jpg",
            "Genre": [{"tag": "Horror"}],
            "Media": [{"beginsAt": begins, "endsAt": ends, "videoResolution": "480"}]}


def day_answer(programs):
    return {"MediaContainer": {"size": len(programs), "totalSize": len(programs), "Metadata": programs}}


class FakeService:
    """Stands in for plexguide.fetch. grid: {(grid key, date): answer or Exception}; anything else is an empty day."""

    def __init__(self, grid=None, channels=None):
        self.grid = grid or {}
        self.channels = channels_answer() if channels is None else channels
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, path, params=None, token=""):
        with self.lock:
            self.calls.append((path, dict(params or {}), token))
        if path == "/lineups":
            answer = {"MediaContainer": {"Lineup": [
                {"id": LINEUP, "key": "/lineups/%s/channels" % LINEUP, "title": "Raccoon Cable", "type": "cable"},
                {"id": "5fc76e78617400002f51f183", "key": "/lineups/5fc76e78617400002f51f183/channels",
                 "title": "Local Broadcast Listings", "type": "ota"}]}}
        elif path.startswith("/lineups/"):
            answer = self.channels
        else:
            answer = self.grid.get((params["channelGridKey"], params["date"]), day_answer([]))
        if isinstance(answer, Exception):
            raise answer
        return answer

    def grid_calls(self):
        return [(p["channelGridKey"], p["date"]) for path, p, _ in self.calls if path == "/grid"]


class PlexGuideTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(guide, "CACHE_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.dest = os.path.join(self.tmp.name, "out.xml")
        plexguide._rest.clear()
        self.addCleanup(plexguide._rest.clear)
        plexguide._last_read[0] = None
        self.source = {"id": "x1", "name": "Plex guide", "plex": {"lineup": LINEUP}}

    def patched(self, service):
        self.pauses = []
        return mock.patch.multiple(plexguide, fetch=service, pause=self.pauses.append)

    def build(self, service, wanted=(RACCOON,), now=NOW, token="tok"):
        """Everything a source does over time, at once: the refresh's read (today), the fill (the other days), and
        the refresh that follows the fill."""
        with self.patched(service):
            plexguide.build(self.dest, self.source, wanted, token=token, now=now)
            plexguide.fill(self.source, wanted, now=now)
            plexguide.build(self.dest, self.source, wanted, token=token, now=now)
        return ET.parse(self.dest).getroot()

    def build_only(self, service, wanted=(RACCOON,), now=NOW, token="tok"):
        with self.patched(service):
            left = plexguide.build(self.dest, self.source, wanted, token=token, now=now)
        return ET.parse(self.dest).getroot(), left

    def fill(self, service, wanted=(RACCOON,), now=NOW):
        with self.patched(service):
            return plexguide.fill(self.source, wanted, now=now)

    def programs(self, root, key):
        return [p for p in root.findall("programme") if p.get("channel") == key]


class BuildTest(PlexGuideTestBase):
    def test_every_station_of_the_lineup_is_listed_for_the_picker(self):
        root = self.build(FakeService())
        listed = {c.get("id"): c for c in root.findall("channel")}
        self.assertEqual(set(listed), {RACCOON, CATS, OTTER})
        names = [n.text for n in listed[CATS].findall("display-name")]
        self.assertEqual(names, ["Cat Courtroom", "WCAT", "CATS"])
        self.assertEqual(listed[CATS].find("icon").get("src"), "https://img.test/cats.png")
        self.assertIsNone(listed[OTTER].find("icon"))

    def test_only_wanted_stations_are_read(self):
        service = FakeService({(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 18))])})
        root = self.build(service, wanted=[RACCOON])
        self.assertEqual({key for key, _ in service.grid_calls()}, {RACCOON})
        self.assertEqual(len(self.programs(root, RACCOON)), 1)
        self.assertEqual(self.programs(root, CATS), [])

    def test_days_asked_are_yesterday_through_fourteen_ahead(self):
        service = FakeService()
        self.build(service)
        days = sorted(day for _, day in service.grid_calls())
        self.assertEqual(days[0], "2026-12-07")
        self.assertEqual(days[-1], "2026-12-22")
        self.assertEqual(len(days), 16)

    def test_the_lineup_is_asked_with_the_token_and_the_grid_without(self):
        service = FakeService()
        self.build(service, token="secret")
        tokens = {path.split("/")[1]: token for path, _, token in service.calls}
        self.assertEqual(tokens, {"lineups": "secret", "grid": ""})

    def test_an_episode_becomes_a_full_xmltv_programme(self):
        service = FakeService({(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 17, 30))])})
        p = self.programs(self.build(service), RACCOON)[0]
        self.assertEqual(p.get("start"), "20261208170000 +0000")
        self.assertEqual(p.get("stop"), "20261208173000 +0000")
        self.assertEqual(p.findtext("title"), "Judge Whiskers")
        self.assertEqual(p.findtext("sub-title"), "The Stolen Yarn")
        self.assertEqual(p.findtext("desc"), "A neighbor wants a ball of yarn back.")
        self.assertEqual([c.text for c in p.findall("category")], ["Reality", "Law"])
        numbers = {e.get("system"): e.text for e in p.findall("episode-num")}
        self.assertEqual(numbers, {"xmltv_ns": "16.90.", "onscreen": "S17E91"})
        self.assertEqual(p.findtext("date"), "20121204")
        self.assertEqual(p.find("icon").get("src"), "https://img.test/whiskers.jpg")
        self.assertEqual(p.findtext("rating/value"), "TV-PG")
        self.assertEqual(p.findtext("video/quality"), "HDTV")
        self.assertIsNone(p.find("new"))
        self.assertIsNone(p.find("live"))

    def test_a_first_airing_is_new_and_a_live_one_is_live(self):
        first = episode("e1", at(8, 17), at(8, 18))
        first["Media"][0].update(premiere=True, live=True)
        p = self.programs(self.build(FakeService({(RACCOON, "2026-12-08"): day_answer([first])})), RACCOON)[0]
        self.assertIsNotNone(p.find("new"))
        self.assertIsNotNone(p.find("live"))

    def test_a_movie_has_its_title_and_year_and_no_episode(self):
        service = FakeService({(RACCOON, "2026-12-08"): day_answer([movie("m1", at(8, 20), at(8, 22))])})
        p = self.programs(self.build(service), RACCOON)[0]
        self.assertEqual(p.findtext("title"), "Night of the Possum")
        self.assertIsNone(p.find("sub-title"))
        self.assertEqual(p.findall("episode-num"), [])
        self.assertEqual(p.findtext("date"), "1987")
        self.assertEqual([c.text for c in p.findall("category")], ["Movie", "Horror"])
        self.assertIsNone(p.find("video"))

    def test_an_episode_named_like_its_show_has_no_sub_title(self):
        same = episode("e1", at(8, 17), at(8, 18), show="Otter Tonight", title="Otter Tonight")
        p = self.programs(self.build(FakeService({(RACCOON, "2026-12-08"): day_answer([same])})), RACCOON)[0]
        self.assertIsNone(p.find("sub-title"))

    def test_an_airing_in_two_days_is_written_once_and_in_time_order(self):
        late = episode("e2", at(8, 23, 30), at(9, 0, 30), title="Late")
        early = episode("e1", at(8, 17), at(8, 18), title="Early")
        service = FakeService({(RACCOON, "2026-12-08"): day_answer([late, early]),
                               (RACCOON, "2026-12-09"): day_answer([late])})
        titles = [p.findtext("sub-title") for p in self.programs(self.build(service), RACCOON)]
        self.assertEqual(titles, ["Early", "Late"])

    def test_a_source_cannot_take_the_id_of_the_fill_s_own_store(self):
        # plex_guide keeps its stations under that id: the two would delete each other's files
        self.source["id"] = plexguide.ENRICH
        service = FakeService()
        with self.patched(service), self.assertRaises(plexguide.PlexGuideError) as raised:
            plexguide.build(self.dest, self.source, [RACCOON], token="tok", now=NOW)
        self.assertIn("another id", str(raised.exception))
        self.assertEqual(service.calls, [])
        self.assertFalse(os.path.exists(plexguide.stations_path(plexguide.ENRICH)))

    def test_a_station_key_that_is_no_file_name_is_never_asked(self):
        service = FakeService()
        self.build(service, wanted=[RACCOON, "../../etc"])
        self.assertEqual({key for key, _ in service.grid_calls()}, {RACCOON})


class CacheTest(PlexGuideTestBase):
    def day(self, n=8, title="Kept"):
        return {(RACCOON, "2026-12-%02d" % n): day_answer([episode("e%d" % n, at(n, 17), at(n, 18), title=title)])}

    def test_a_second_read_soon_after_asks_for_no_day(self):
        self.build(FakeService(self.day()))
        again = FakeService(self.day())
        root = self.build(again, now=NOW + HOUR)
        self.assertEqual(again.grid_calls(), [])
        self.assertEqual(len(self.programs(root, RACCOON)), 1)

    def test_after_the_near_age_only_today_is_asked_again(self):
        self.build(FakeService())
        again = FakeService()
        self.build(again, now=NOW + plexguide.NEAR_AGE + 60)
        self.assertEqual([day for _, day in again.grid_calls()], ["2026-12-08"])

    def test_after_the_far_age_every_day_is_asked_again(self):
        self.build(FakeService())
        again = FakeService()
        self.build(again, now=NOW + plexguide.FAR_AGE + 60)
        self.assertEqual(len(again.grid_calls()), 16)       # Dec 8 to 23: a day later, the window moved one day

    def test_a_day_that_fails_keeps_what_it_had(self):
        self.build(FakeService(self.day()))
        down = FakeService({(RACCOON, "2026-12-08"): plexguide.PlexGuideError("HTTP 500")})
        root = self.build(down, now=NOW + plexguide.FAR_AGE + 60)
        self.assertEqual([p.findtext("sub-title") for p in self.programs(root, RACCOON)], ["Kept"])

    def test_a_day_that_comes_back_empty_keeps_what_it_had(self):
        self.build(FakeService(self.day()))
        root = self.build(FakeService(), now=NOW + plexguide.NEAR_AGE + 60)
        self.assertEqual([p.findtext("sub-title") for p in self.programs(root, RACCOON)], ["Kept"])

    def test_days_gone_by_are_dropped(self):
        self.build(FakeService(self.day()))
        root = self.build(FakeService(), now=NOW + 3 * 24 * HOUR)
        self.assertEqual(self.programs(root, RACCOON), [])

    def test_a_station_no_longer_wanted_loses_its_stored_days(self):
        self.build(FakeService(), wanted=[RACCOON, CATS])
        folder = plexguide.store_dir("x1")
        self.assertEqual(len(os.listdir(folder)), 2)
        self.build(FakeService(), wanted=[CATS], now=NOW + 60)
        self.assertEqual(os.listdir(folder), [plexguide.station_file(CATS)])


class FailureTest(PlexGuideTestBase):
    def test_the_service_down_with_nothing_stored_is_an_error(self):
        down = FakeService(channels=plexguide.PlexGuideError("HTTP 503"))
        with self.assertRaises(plexguide.PlexGuideError):
            self.build(down)
        self.assertFalse(os.path.exists(self.dest))

    def test_every_day_failing_with_nothing_stored_is_an_error(self):
        grid = {(RACCOON, "2026-12-%02d" % d): plexguide.PlexGuideError("HTTP 429") for d in range(7, 23)}
        with self.assertRaises(plexguide.PlexGuideError):
            self.build(FakeService(grid))

    def test_the_service_down_later_writes_the_stored_guide(self):
        good = FakeService({(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 18))])})
        self.build(good)
        grid = {(RACCOON, "2026-12-%02d" % d): plexguide.PlexGuideError("HTTP 503") for d in range(7, 24)}
        down = FakeService(grid, channels=plexguide.PlexGuideError("HTTP 503"))
        root = self.build(down, now=NOW + plexguide.FAR_AGE + 60)
        self.assertEqual(len(root.findall("channel")), 3)
        self.assertEqual(len(self.programs(root, RACCOON)), 1)

    def test_no_token_uses_the_stored_station_list(self):
        self.build(FakeService())
        refused = FakeService(channels=plexguide.PlexGuideError("HTTP 401"))
        root = self.build(refused, now=NOW + 60, token="")
        self.assertEqual(len(root.findall("channel")), 3)

    def test_failures_in_a_row_stop_the_fill(self):
        grid = {(RACCOON, "2026-12-%02d" % d): plexguide.PlexGuideError("HTTP 500") for d in range(9, 23)}
        service = FakeService(grid)
        self.build_only(service)
        self.assertEqual(self.fill(service), 0)
        self.assertEqual(len(service.grid_calls()), 1 + plexguide.GIVE_UP)

    def test_too_many_requests_stops_the_asking_at_once(self):
        wanted = [RACCOON, CATS, OTTER]
        grid = {(key, "2026-12-%02d" % d): plexguide.Refused("HTTP 429") for key in wanted for d in range(7, 23)}
        grid[(RACCOON, "2026-12-08")] = day_answer([episode("e1", at(8, 17), at(8, 18))])
        service = FakeService(grid)
        root, _ = self.build_only(service, wanted=wanted)
        # the day that answered, then the refusal
        self.assertEqual(service.grid_calls(), [(RACCOON, "2026-12-08"), (OTTER, "2026-12-08")])
        self.assertEqual(len(self.programs(root, RACCOON)), 1)

    def test_a_source_not_asked_while_resting_with_no_program_stored_is_an_error(self):
        # another reader was refused: this source's first read is put off, which is not an empty guide
        plexguide._rest[plexguide.EVERYONE] = NOW + plexguide.REST
        calm = FakeService()
        with self.assertRaises(plexguide.PlexGuideError):
            self.build_only(calm)
        self.assertEqual(calm.grid_calls(), [])
        self.assertFalse(os.path.exists(self.dest))

    def test_a_station_read_today_with_no_programs_is_an_empty_guide_not_an_error(self):
        root, _ = self.build_only(FakeService())
        self.assertEqual(self.programs(root, RACCOON), [])
        plexguide._rest[plexguide.EVERYONE] = NOW + plexguide.REST
        root, _ = self.build_only(FakeService(), now=NOW + 60)
        self.assertEqual(self.programs(root, RACCOON), [])

    def test_after_a_refusal_nothing_is_asked_for_a_while(self):
        refused = FakeService({(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 18))]),
                               (RACCOON, "2026-12-09"): plexguide.Refused("HTTP 429")})
        self.build_only(refused)
        self.assertEqual(self.fill(refused), 0)
        calm = FakeService()
        self.assertEqual(self.fill(calm, now=NOW + plexguide.REST - 60), 0)
        root, left = self.build_only(calm, wanted=[RACCOON, CATS], now=NOW + 60)    # a new station: not asked either
        self.assertEqual(calm.grid_calls(), [])
        self.assertEqual((len(root.findall("channel")), left), (3, 15 + 16))
        self.assertEqual(self.fill(calm, now=NOW + plexguide.REST + 60), 15)

    def test_reads_are_spaced_to_stay_under_the_services_limit(self):
        service = FakeService()
        with mock.patch.object(plexguide.time, "monotonic", lambda: 1000.0):    # a slow runner's own time is no pause
            self.build(service, wanted=[RACCOON, CATS])
        self.assertEqual(len(service.grid_calls()), 32)
        self.assertEqual(len(self.pauses), 31)          # before every read but the very first, the fill's too
        self.assertTrue(all(plexguide.PACE - 0.05 < p <= plexguide.PACE for p in self.pauses), self.pauses[:3])
        self.assertLess(60 / plexguide.PACE, 250)       # measured: refused at read 251 within a minute

    def test_today_is_asked_before_later_days(self):
        service = FakeService()
        self.build(service, wanted=[RACCOON, CATS])
        days = [day for _, day in service.grid_calls()]
        self.assertEqual(days[:4], ["2026-12-08", "2026-12-08", "2026-12-09", "2026-12-09"])
        self.assertEqual(days[-2:], ["2026-12-07", "2026-12-07"])


class TodayFirstTest(PlexGuideTestBase):
    """The refresh reads today; the fill reads the other days afterwards."""

    def days(self):
        return {(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 18), title="Today")]),
                (RACCOON, "2026-12-09"): day_answer([episode("e2", at(9, 17), at(9, 18), title="Tomorrow")])}

    def test_the_refresh_asks_for_today_only_and_says_how_many_days_are_left(self):
        service = FakeService(self.days())
        root, left = self.build_only(service, wanted=[RACCOON, CATS])
        self.assertEqual(service.grid_calls(), [(RACCOON, "2026-12-08"), (CATS, "2026-12-08")])
        self.assertEqual(left, 30)
        self.assertEqual([p.findtext("sub-title") for p in self.programs(root, RACCOON)], ["Today"])

    def test_the_fill_asks_for_the_other_days_nearest_first_and_counts_what_it_stored(self):
        service = FakeService(self.days())
        self.build_only(service)
        self.assertEqual(self.fill(service), 15)
        days = [day for _, day in service.grid_calls()]
        self.assertEqual(days[:3], ["2026-12-08", "2026-12-09", "2026-12-10"])
        self.assertEqual(days[-2:], ["2026-12-22", "2026-12-07"])
        root, left = self.build_only(FakeService(), now=NOW + 60)
        self.assertEqual(left, 0)
        self.assertEqual([p.findtext("sub-title") for p in self.programs(root, RACCOON)], ["Today", "Tomorrow"])

    def test_a_fill_with_nothing_to_ask_stores_nothing(self):
        self.build(FakeService())
        again = FakeService()
        self.assertEqual(self.fill(again, now=NOW + 60), 0)
        self.assertEqual(again.grid_calls(), [])

    def test_a_day_stored_while_a_station_is_being_read_is_not_lost(self):
        """Each day is stored on its own: the refresh and the fill may work on one station at the same moment."""
        service = FakeService(self.days())
        self.build_only(service)
        inner = FakeService(self.days())

        def meanwhile(path, params=None, token=""):
            if params and params.get("date") == "2026-12-10":
                plexguide.store_day("x1", RACCOON, "2026-12-20",
                                    [dict(plexguide._programs(day_answer([episode("e9", at(20, 17), at(20, 18),
                                                                                  title="Meanwhile")]))[0])], NOW)
            return inner(path, params, token)

        self.fill(meanwhile)
        root, _ = self.build_only(FakeService(), now=NOW + 60)
        self.assertIn("Meanwhile", [p.findtext("sub-title") for p in self.programs(root, RACCOON)])


class FillLaterTest(PlexGuideTestBase):
    def test_one_fill_at_a_time_for_a_source_and_done_is_told_when_days_were_stored(self):
        gate, started = threading.Event(), threading.Event()
        inner = FakeService()

        def slow(path, params=None, token=""):
            started.set()
            self.assertTrue(gate.wait(5))
            return inner(path, params, token)

        done = []
        with mock.patch.multiple(plexguide, fetch=slow, pause=lambda seconds: None, clock=lambda: NOW):
            self.assertTrue(plexguide.fill_later(self.source, [RACCOON], done.append))
            self.assertTrue(started.wait(5))
            self.assertFalse(plexguide.fill_later(self.source, [RACCOON], done.append))
            gate.set()
            self.assertTrue(plexguide.wait_for_fill("x1", 5))
        self.assertEqual(done, ["x1"])
        self.assertEqual(len(inner.grid_calls()), 16)       # nothing was stored before, so today as well

    def test_done_is_not_told_when_nothing_was_stored(self):
        self.build(FakeService())
        done = []
        with mock.patch.multiple(plexguide, fetch=FakeService(), pause=lambda seconds: None, clock=lambda: NOW + 60):
            self.assertTrue(plexguide.fill_later(self.source, [RACCOON], done.append))
            self.assertTrue(plexguide.wait_for_fill("x1", 5))
        self.assertEqual(done, [])


class AddressTest(unittest.TestCase):
    def test_the_address_changes_with_the_stations_wanted(self):
        plex = {"lineup": LINEUP}
        one = plexguide.address(plex, [RACCOON])
        self.assertTrue(one.startswith("plex://" + LINEUP))
        self.assertEqual(one, plexguide.address(plex, [RACCOON]))
        self.assertEqual(plexguide.address(plex, [RACCOON, CATS]), plexguide.address(plex, [CATS, RACCOON]))
        self.assertNotEqual(one, plexguide.address(plex, [RACCOON, CATS]))

    def test_the_address_changes_when_more_days_are_stored(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(guide, "CACHE_DIR", d):
            plex = {"lineup": LINEUP}
            before = plexguide.address(plex, [RACCOON], "x1")
            plexguide.store_day("x1", RACCOON, "2026-12-09", [], NOW)
            self.assertNotEqual(before, plexguide.address(plex, [RACCOON], "x1"))


class RefreshTest(PlexGuideTestBase):
    """The source inside xmltv.refresh: a lineup's guide file and the picker list."""

    def config(self):
        return {
            "providers": [{"id": "p1", "name": "One", "type": "m3u", "xmltv_url": ""}],
            "xmltv_sources": [{"id": "x1", "name": "Plex guide", "url": "", "plex": {"lineup": LINEUP}}],
            "channels": [{"id": 7, "name": "Raccoon Network HD", "enabled": True,
                          "streams": [{"provider": "p1", "stream_id": "1"}],
                          "guide": {"mode": "xmltv", "xmltv_id": RACCOON, "xmltv_provider": "x1"}}],
            "lineups": [{"id": "main", "name": "Main", "channels": [7]}],
        }

    def refresh(self, service, sidecar="tok"):
        downloads = mock.Mock(side_effect=AssertionError("a Plex guide source is not downloaded"))
        self.later = []
        with mock.patch.multiple(plexguide, fetch=service, sidecar_token=lambda config: sidecar, clock=lambda: NOW,
                                 pause=lambda seconds: None,
                                 fill_later=lambda source, wanted, done: self.later.append((source, wanted, done))), \
                mock.patch.object(xmltv, "download", downloads):
            return xmltv.refresh(self.config())

    def test_a_lineup_gets_the_stations_programs_under_its_coax_id(self):
        service = FakeService({(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 18))])})
        summary = self.refresh(service)
        self.assertEqual(summary["providers"]["x1"], {"ok": True, "error": "", "channels": 3, "missing": []})
        root = ET.parse(xmltv.guide_path("main")).getroot()
        self.assertEqual([c.get("id") for c in root.findall("channel")], ["coax-7"])
        self.assertEqual([p.findtext("title") for p in root.findall("programme")], ["Judge Whiskers"])
        self.assertEqual([c["id"] for c in xmltv.load_ids("x1")["channels"]], sorted([RACCOON, CATS, OTTER]))

    def test_the_lineup_is_read_with_the_kept_sign_in_where_there_is_no_plex_server(self):
        plexguide.save_account("kept")
        service = FakeService({(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 18))])})
        summary = self.refresh(service, sidecar="")
        self.assertTrue(summary["providers"]["x1"]["ok"], summary["providers"]["x1"])
        self.assertEqual([token for path, _, token in service.calls if path.startswith("/lineups/")], ["kept"])

    def test_the_refresh_hands_the_other_days_to_the_fill_and_the_fill_asks_for_a_rebuild(self):
        service = FakeService({(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 18))]),
                               (RACCOON, "2026-12-09"): day_answer([episode("e2", at(9, 17), at(9, 18),
                                                                            show="Tomorrow's Otters")])})
        self.refresh(service)
        self.assertEqual(len(self.later), 1)
        source, wanted, done = self.later[0]
        self.assertEqual((source["id"], sorted(wanted)), ("x1", [RACCOON]))
        from app.providers import scheduler
        with mock.patch.object(scheduler, "request_guide") as asked:
            done("x1")
        asked.assert_called_once_with()
        with mock.patch.multiple(plexguide, fetch=service, pause=lambda seconds: None):
            self.assertEqual(plexguide.fill(source, wanted, now=NOW), 15)
        self.refresh(service)
        self.assertEqual(self.later, [])                # nothing left: no fill, so no rebuild after rebuild
        root = ET.parse(xmltv.guide_path("main")).getroot()
        self.assertEqual([p.findtext("title") for p in root.findall("programme")],
                         ["Judge Whiskers", "Tomorrow's Otters"])

    def test_plex_failing_keeps_the_lineups_previous_guide(self):
        def guide_file():
            with open(xmltv.guide_path("main"), encoding="utf-8") as f:
                return f.read()

        self.refresh(FakeService({(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 18))])}))
        before = guide_file()
        os.unlink(plexguide.stations_path("x1"))        # no station list stored: the next failure is a whole failure
        summary = self.refresh(FakeService(channels=plexguide.PlexGuideError("HTTP 503")))
        self.assertFalse(summary["providers"]["x1"]["ok"])
        self.assertEqual(summary["providers"]["x1"]["error"], "the Plex lineup's stations could not be read: HTTP 503")
        self.assertFalse(summary["lineups"]["main"]["ok"])
        self.assertEqual(guide_file(), before)


PROVIDER_GUIDE = """<?xml version="1.0" encoding="UTF-8"?>
<tv><channel id="cats.us"><display-name>Cat Courtroom</display-name></channel>
<programme start="20261208170000 +0000" stop="20261208180000 +0000" channel="cats.us"><title>From the provider</title>
</programme></tv>
"""


class EnrichTest(PlexGuideTestBase):
    """Plex as an enrichment (plex_guide switched on): a channel with a Plex station (guide.plex_key) that got no
    programs from its own guide gets Plex's. Channel 7 is a Gracenote channel with no XMLTV guide at all; channel 8
    has its provider's XMLTV guide and a Plex station too."""

    def config(self, enabled=True, key7=RACCOON):
        guide7 = {"mode": "gracenote", "station_id": "10142", "xmltv_id": "", "xmltv_provider": ""}
        if key7:
            guide7["plex_key"] = key7
        return {
            "plex_guide": {"enabled": enabled},
            "providers": [{"id": "p1", "name": "One", "type": "m3u", "xmltv_url": "http://provider.invalid/guide.xml"}],
            "channels": [{"id": 7, "name": "Raccoon Network HD", "logo": "http://logo.invalid/r.png", "enabled": True,
                          "streams": [{"provider": "p1", "stream_id": "1"}], "guide": guide7},
                         {"id": 8, "name": "Cat Courtroom", "enabled": True,
                          "streams": [{"provider": "p1", "stream_id": "2"}],
                          "guide": {"mode": "xmltv", "xmltv_id": "cats.us", "xmltv_provider": "p1",
                                    "plex_key": CATS}}],
            "lineups": [{"id": "main", "name": "Main", "guide": "xmltv", "channels": [7, 8]}],
        }

    def refresh(self, service, config=None, provider_guide=PROVIDER_GUIDE):
        def download(url, dest_path, user_agent=None, provider=None):
            with open(dest_path, "w", encoding="utf-8") as f:
                f.write(provider_guide)

        from app.guide import plexjob
        self.later = []
        with mock.patch.multiple(plexguide, fetch=service, clock=lambda: NOW, pause=lambda seconds: None,
                                 fill_later=lambda source, wanted, done: self.later.append((source, wanted, done))), \
                mock.patch.object(xmltv, "download", download), \
                mock.patch.object(plexjob, "own_programs", None):       # no matching job in these tests
            summary = xmltv.refresh(config or self.config())
        return summary, ET.parse(xmltv.guide_path("main")).getroot()

    def titles(self, root, coax_id):
        return [p.findtext("title") for p in root.findall("programme") if p.get("channel") == "coax-%d" % coax_id]

    def service(self):
        return FakeService({(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 18))]),
                            (CATS, "2026-12-08"): day_answer([episode("e2", at(8, 17), at(8, 18), show="From Plex")])})

    def test_a_channel_without_programs_gets_its_plex_stations(self):
        summary, root = self.refresh(self.service())
        self.assertTrue(summary["lineups"]["main"]["ok"])
        self.assertEqual(self.titles(root, 7), ["Judge Whiskers"])
        channel = [c for c in root.findall("channel") if c.get("id") == "coax-7"]
        self.assertEqual(len(channel), 1)
        self.assertEqual(channel[0].findtext("display-name"), "Raccoon Network HD")
        self.assertEqual(channel[0].find("icon").get("src"), "http://logo.invalid/r.png")

    def test_a_channel_with_programs_of_its_own_keeps_them_and_plex_is_not_asked_for_it(self):
        service = self.service()
        _, root = self.refresh(service)
        self.assertEqual(self.titles(root, 8), ["From the provider"])
        self.assertEqual({key for key, _ in service.grid_calls()}, {RACCOON})

    def test_a_lineup_that_keeps_its_previous_guide_asks_plex_for_nothing(self):
        def download(url, dest_path, user_agent=None, provider=None):
            raise OSError("the provider's guide could not be downloaded")

        from app.guide import plexjob
        service, later = self.service(), []
        with mock.patch.multiple(plexguide, fetch=service, clock=lambda: NOW, pause=lambda seconds: None,
                                 fill_later=lambda source, wanted, done: later.append(wanted)), \
                mock.patch.object(xmltv, "download", download), mock.patch.object(plexjob, "own_programs", None):
            summary = xmltv.refresh(self.config())
        self.assertFalse(summary["lineups"]["main"]["ok"])
        self.assertEqual((service.calls, later), ([], []))

    def test_a_channel_with_an_airing_read_from_its_stream_name_keeps_it(self):
        # event airings came first before the Plex fill existed: it does not take those channels over
        def entries(config, lineup_id, covered=None, listed=(), guide=None, tv_excluded=None):
            self.assertEqual(tv_excluded, set())
            program = ET.Element("programme", {"channel": "coax-7", "start": "20261208170000 +0000",
                                               "stop": "20261208180000 +0000"})
            ET.SubElement(program, "title").text = "Otters v Raccoons"
            return [], [program]

        from app.guide import events
        service = self.service()
        with mock.patch.object(events, "entries", entries):
            _, root = self.refresh(service)
        self.assertEqual(self.titles(root, 7), ["Otters v Raccoons"])
        self.assertEqual(service.grid_calls(), [])

    def test_a_channel_whose_own_guide_came_back_empty_gets_plex_s(self):
        _, root = self.refresh(self.service(), provider_guide="<tv></tv>")
        self.assertEqual(self.titles(root, 8), ["From Plex"])
        self.assertEqual(len([c for c in root.findall("channel") if c.get("id") == "coax-8"]), 1)

    def test_switched_off_nothing_is_asked_of_plex(self):
        service = self.service()
        _, root = self.refresh(service, self.config(enabled=False))
        self.assertEqual(service.calls, [])
        self.assertEqual(self.titles(root, 7), [])

    def test_a_channel_without_a_plex_station_is_left_alone(self):
        service = self.service()
        _, root = self.refresh(service, self.config(key7=""))
        self.assertEqual(service.calls, [])
        self.assertEqual(self.titles(root, 7), [])

    def test_no_token_is_needed_and_none_is_sent(self):
        service = self.service()
        self.refresh(service)
        self.assertEqual({token for _, _, token in service.calls}, {""})

    def test_plex_failing_leaves_the_lineup_as_it_would_be_without_it(self):
        summary, root = self.refresh(FakeService({(RACCOON, "2026-12-08"): plexguide.PlexGuideError("HTTP 503")}))
        self.assertTrue(summary["lineups"]["main"]["ok"])
        self.assertEqual(self.titles(root, 7), [])
        self.assertEqual(self.titles(root, 8), ["From the provider"])

    def test_the_other_days_go_to_the_fill_and_the_fill_asks_for_a_rebuild(self):
        self.refresh(self.service())
        self.assertEqual(len(self.later), 1)
        source, wanted, done = self.later[0]
        self.assertEqual((source["id"], sorted(wanted)), (plexguide.ENRICH, [RACCOON]))
        from app.providers import scheduler
        with mock.patch.object(scheduler, "request_guide") as asked:
            done(plexguide.ENRICH)
        asked.assert_called_once_with()

    def test_a_station_the_matching_job_found_is_used_like_one_set_by_hand(self):
        from app.guide import plexjob
        config = self.config(key7="")
        plexjob.save({"7": {"verdict": "same", "key": RACCOON, "sig": plexjob._sig(config["channels"][0])}})
        _, root = self.refresh(self.service(), config)
        self.assertEqual(self.titles(root, 7), ["Judge Whiskers"])

    def test_a_suggestion_of_the_matching_job_is_not_used(self):
        from app.guide import plexjob
        config = self.config(key7="")
        plexjob.save({"7": {"verdict": "unverified", "key": RACCOON, "sig": plexjob._sig(config["channels"][0])}})
        service = self.service()
        _, root = self.refresh(service, config)
        self.assertEqual((self.titles(root, 7), service.calls), ([], []))

    def test_the_matching_job_is_started_after_a_refresh_only_while_switched_on(self):
        from app.guide import plexjob
        for enabled, times in ((True, 1), (False, 0)):
            with mock.patch.object(plexjob, "run_later") as started:
                self.refresh(self.service(), self.config(enabled=enabled))
            self.assertEqual(started.call_count, times, enabled)

    def test_two_lineups_with_the_channel_both_get_it_from_one_read(self):
        config = self.config()
        config["lineups"].append({"id": "second", "name": "Second", "guide": "xmltv", "channels": [7]})
        service = self.service()
        self.refresh(service, config)
        second = ET.parse(xmltv.guide_path("second")).getroot()
        self.assertEqual(self.titles(second, 7), ["Judge Whiskers"])
        self.assertEqual(len(service.grid_calls()), 1)


class RegionStationsTest(PlexGuideTestBase):
    """The stations the matching job chooses from: every Plex lineup of the Auto-match regions."""

    CONFIG = {"gracenote": {"regions": [{"country": "USA", "postal": "10001"}]}}

    def stations(self, service, config=None, token="tok", now=NOW):
        with self.patched(service):
            return plexguide.region_stations(config or self.CONFIG, token, now)

    def test_every_lineup_of_the_region_is_read_and_a_station_is_listed_once(self):
        service = FakeService()
        stations = self.stations(service)
        self.assertEqual(sorted(s["id"] for s in stations), sorted([RACCOON, CATS, OTTER]))
        self.assertEqual(service.calls[0], ("/lineups", {"country": "US", "postalCode": "10001"}, "tok"))
        self.assertEqual(len(service.calls), 3)
        cats = next(s for s in stations if s["id"] == CATS)
        self.assertEqual((cats["call_sign"], cats["names"]), ("WCAT", ["Cat Courtroom"]))

    def test_the_network_a_station_carries_is_not_one_of_its_names(self):
        cats = next(s for s in self.stations(FakeService()) if s["id"] == CATS)
        self.assertNotIn("CATS", cats["names"])

    def test_they_are_kept_and_not_asked_again_for_a_week(self):
        self.stations(FakeService())
        service = FakeService()
        self.assertEqual(len(self.stations(service, now=NOW + 6 * 86400)), 3)
        self.assertEqual(service.calls, [])
        self.stations(service, now=NOW + 8 * 86400)
        self.assertEqual(len(service.calls), 3)

    def test_another_region_is_asked_at_once(self):
        self.stations(FakeService())
        service = FakeService()
        self.stations(service, {"gracenote": {"regions": [{"country": "CAN", "postal": "M5V 2T6"}]}})
        self.assertEqual(service.calls[0][1], {"country": "CA", "postalCode": "M5V 2T6"})

    def test_without_plex_connected_the_last_list_is_used(self):
        self.stations(FakeService())
        service = FakeService()
        self.assertEqual(len(self.stations(service, token="", now=NOW + 30 * 86400)), 3)
        self.assertEqual(service.calls, [])

    def test_without_plex_connected_and_nothing_kept_there_are_none(self):
        self.assertEqual(self.stations(FakeService(), token=""), [])

    def test_the_service_failing_uses_the_last_list(self):
        self.stations(FakeService())
        failing = FakeService(channels=plexguide.PlexGuideError("HTTP 503"))
        self.assertEqual(len(self.stations(failing, now=NOW + 8 * 86400)), 3)

    def test_without_a_region_nothing_is_asked(self):
        service = FakeService()
        self.assertEqual(self.stations(service, {"gracenote": {"regions": []}}), [])
        self.assertEqual(service.calls, [])


class ReadDayTest(PlexGuideTestBase):
    def test_one_day_of_one_station_without_a_token(self):
        service = FakeService({(RACCOON, "2026-12-08"): day_answer([episode("e1", at(8, 17), at(8, 18))])})
        with self.patched(service):
            programs = plexguide.read_day(RACCOON, "2026-12-08")
        self.assertEqual([p["title"] for p in programs], ["Judge Whiskers"])
        self.assertEqual(service.calls, [("/grid", {"channelGridKey": RACCOON, "date": "2026-12-08"}, "")])

    def test_reads_wait_their_turn_with_every_other_read_of_the_service(self):
        with self.patched(FakeService()):
            plexguide.read_day(RACCOON, "2026-12-08")
            plexguide.read_day(CATS, "2026-12-08")
            plexguide.fill({"id": plexguide.ENRICH}, [OTTER], now=NOW)
        self.assertEqual(len(self.pauses), 1 + 16)      # every read but the very first waited

    # The service's limit is one for everything read here, so a refusal rests every reader.
    def test_after_a_fill_was_refused_the_matching_job_asks_nothing_for_a_while(self):
        refused = FakeService({(RACCOON, "2026-12-09"): plexguide.Refused("HTTP 429")})
        self.build_only(refused)
        self.fill(refused)
        calm = FakeService()
        with self.patched(calm), mock.patch.object(plexguide, "clock", lambda: NOW + 60):
            with self.assertRaises(plexguide.Refused):
                plexguide.read_day(CATS, "2026-12-08")
        self.assertEqual(calm.calls, [])
        with self.patched(calm), mock.patch.object(plexguide, "clock", lambda: NOW + plexguide.REST + 60):
            plexguide.read_day(CATS, "2026-12-08")
        self.assertEqual(len(calm.calls), 1)

    def test_after_the_matching_job_was_refused_a_fill_asks_nothing_for_a_while(self):
        refused = FakeService({(CATS, "2026-12-08"): plexguide.Refused("HTTP 429")})
        with self.patched(refused), mock.patch.object(plexguide, "clock", lambda: NOW):
            with self.assertRaises(plexguide.Refused):
                plexguide.read_day(CATS, "2026-12-08")
        calm = FakeService()
        self.assertEqual(self.fill(calm, now=NOW + 60), 0)
        self.assertEqual(calm.calls, [])
        self.assertEqual(self.fill(calm, now=NOW + plexguide.REST + 60), 16)

    def test_after_a_refusal_the_regions_stations_are_not_asked_for_either(self):
        refused = FakeService({(CATS, "2026-12-08"): plexguide.Refused("HTTP 429")})
        with self.patched(refused), mock.patch.object(plexguide, "clock", lambda: NOW):
            with self.assertRaises(plexguide.Refused):
                plexguide.read_day(CATS, "2026-12-08")
        calm = FakeService()
        config = {"gracenote": {"regions": [{"country": "USA", "postal": "10001"}]}}
        until = plexguide._rest[plexguide.EVERYONE]
        with self.patched(calm):
            self.assertEqual(plexguide.region_stations(config, "tok", now=NOW + 60), [])
        self.assertEqual(calm.calls, [])
        self.assertEqual(plexguide._rest[plexguide.EVERYONE], until)    # not asking is no new refusal

    def test_a_refusal_late_in_a_long_fill_rests_from_the_refusal_not_from_the_fill_s_start(self):
        ticks = [1000.0]
        calm = FakeService()

        def service(path, params=None, token=""):
            if len(calm.calls) == 2:
                ticks[0] += 300             # five minutes into the fill
                raise plexguide.Refused("HTTP 429")
            return calm(path, params, token)

        with mock.patch.object(plexguide.time, "monotonic", lambda: ticks[0]):
            self.fill(service)
        self.assertEqual(plexguide._rest[plexguide.EVERYONE], NOW + 300 + plexguide.REST)

    def test_a_read_skipped_while_resting_is_not_called_a_refusal_by_the_service(self):
        plexguide._rest[plexguide.EVERYONE] = NOW + plexguide.REST
        with self.patched(FakeService()), mock.patch.object(plexguide, "clock", lambda: NOW + 60):
            with self.assertRaises(plexguide.Resting):
                plexguide.read_day(CATS, "2026-12-08")
        self.assertEqual(plexguide._rest[plexguide.EVERYONE], NOW + plexguide.REST)

    def test_a_refusal_of_the_regions_station_list_rests_the_other_readers(self):
        config = {"gracenote": {"regions": [{"country": "USA", "postal": "10001"}]}}
        with self.patched(FakeService()):
            kept = plexguide.region_stations(config, "tok", now=NOW)
        later = NOW + plexguide.STATIONS_AGE + 60
        with self.patched(FakeService(channels=plexguide.Refused("HTTP 429"))):
            self.assertEqual(plexguide.region_stations(config, "tok", now=later), kept)
        calm = FakeService()
        self.assertEqual(self.fill(calm, now=later + 60), 0)
        with self.patched(calm):
            self.assertEqual(plexguide.region_stations(config, "tok", now=later + 60), kept)    # resting: the last list
        self.assertEqual(calm.calls, [])

    def test_a_fill_under_way_stops_when_another_reader_is_refused(self):
        calm = FakeService()

        def service(path, params=None, token=""):
            if len(calm.calls) == 2:        # the matching job is refused while this fill is reading
                plexguide._rest[plexguide.EVERYONE] = NOW + 5 + plexguide.REST
            return calm(path, params, token)

        with self.assertLogs(plexguide.log, "INFO") as logged:
            self.fill(service)
        self.assertEqual(len(calm.grid_calls()), 3)
        self.assertIn("another reader was refused", " ".join(logged.output))    # days left unread are explained


class EnrichConfigTest(unittest.TestCase):
    def cfg(self, plex_key="", **plex_guide):
        cfg = appconfig.default_config()
        cfg["channels"] = [dict(appconfig.default_channel(), id=1, uuid="u-1", name="Raccoon Network HD")]
        cfg["next_channel_id"] = 2
        cfg["channels"][0]["guide"]["plex_key"] = plex_key
        cfg["plex_guide"].update(plex_guide)
        return cfg

    def test_it_is_off_until_switched_on(self):
        self.assertEqual(appconfig.default_config()["plex_guide"], {"enabled": False})

    def test_a_config_from_before_it_gets_it_switched_off(self):
        cfg = appconfig.default_config()
        del cfg["plex_guide"]
        appconfig.fill_defaults(cfg)
        self.assertEqual(cfg["plex_guide"], {"enabled": False})

    def test_switched_on_with_a_station_on_a_channel_is_valid(self):
        appconfig.validate(self.cfg(RACCOON, enabled=True))

    def test_the_switch_is_on_or_off(self):
        with self.assertRaises(appconfig.ConfigError):
            appconfig.validate(self.cfg(enabled="yes"))

    def test_a_channel_s_plex_station_is_a_grid_key(self):
        for key in ("../../etc", 5, "a b"):
            with self.assertRaises(appconfig.ConfigError):
                appconfig.validate(self.cfg(key))


class ConfigTest(unittest.TestCase):
    def cfg(self, source):
        cfg = appconfig.default_config()
        cfg["xmltv_sources"] = [dict(appconfig.default_xmltv_source(), **source)]
        return cfg

    def test_a_plex_guide_source_needs_no_url(self):
        appconfig.validate(self.cfg({"id": "x1", "name": "Plex guide", "plex": {"lineup": LINEUP}}))

    def test_a_plex_guide_source_needs_a_lineup_id(self):
        for lineup in ("", "../x", 5, None):
            with self.assertRaises(appconfig.ConfigError):
                appconfig.validate(self.cfg({"id": "x1", "name": "Plex guide", "plex": {"lineup": lineup}}))

    def test_any_other_source_still_needs_its_url(self):
        with self.assertRaises(appconfig.ConfigError):
            appconfig.validate(self.cfg({"id": "x1", "name": "Feed"}))

    def test_a_plex_guide_source_cannot_have_the_id_of_the_fill_s_own_store(self):
        with self.assertRaises(appconfig.ConfigError) as raised:
            appconfig.validate(self.cfg({"id": plexguide.ENRICH, "name": "Plex guide", "plex": {"lineup": LINEUP}}))
        self.assertIn("another id", str(raised.exception))
        # any other source may be called that: it keeps nothing in Plex's store
        appconfig.validate(self.cfg({"id": plexguide.ENRICH, "name": "Feed", "url": "http://feed.invalid/x.xml"}))

    def test_a_stored_config_with_such_a_source_still_loads_and_the_source_gets_another_id(self):
        cfg = self.cfg({"id": plexguide.ENRICH, "name": "Plex guide", "plex": {"lineup": LINEUP}})
        cfg["xmltv_sources"].append(dict(appconfig.default_xmltv_source(), id="x1", name="Feed",
                                         url="http://feed.invalid/x.xml"))
        channel = appconfig.default_channel()
        channel.update(id=1, name="Raccoon Network HD")
        channel["guide"].update(mode="xmltv", xmltv_id="k-raccoon", xmltv_provider=plexguide.ENRICH)
        cfg["channels"] = [channel]
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "config.json")
            with open(path, "w") as handle:
                json.dump(cfg, handle)
            loaded = appconfig.ConfigStore(path).load()
        self.assertEqual([s["id"] for s in loaded["xmltv_sources"]], ["x2", "x1"])
        self.assertEqual(loaded["channels"][0]["guide"]["xmltv_provider"], "x2")

    def test_a_backup_with_such_a_source_can_still_be_restored(self):
        old = self.cfg({"id": plexguide.ENRICH, "name": "Plex guide", "plex": {"lineup": LINEUP}})
        with tempfile.TemporaryDirectory() as folder:
            store = appconfig.ConfigStore(os.path.join(folder, "config.json"))
            store.load()
            restored = store.replace(old)
        self.assertEqual([s["id"] for s in restored["xmltv_sources"]], ["x1"])

    def test_a_stored_url_source_called_plex_is_left_as_it_is(self):
        cfg = self.cfg({"id": plexguide.ENRICH, "name": "Feed", "url": "http://feed.invalid/x.xml"})
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "config.json")
            with open(path, "w") as handle:
                json.dump(cfg, handle)
            loaded = appconfig.ConfigStore(path).load()
        self.assertEqual([s["id"] for s in loaded["xmltv_sources"]], [plexguide.ENRICH])


if __name__ == "__main__":
    unittest.main()
