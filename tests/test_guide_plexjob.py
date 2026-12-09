"""The Plex matching job: which channels are judged, when, and what is kept (made-up channels, no network)."""

import calendar
import os
import tempfile
import unittest
from unittest import mock

from app import guide
from app.guide import plexguide, plexjob, plexmatch

NOW = calendar.timegm((2026, 12, 8, 16, 0, 0))
DAY = "2026-12-08"
HOUR = 3600
T0 = calendar.timegm((2026, 12, 8, 17, 0, 0))

STATIONS = [
    {"id": "k-raccoon", "call_sign": "RACN", "names": ["Raccoon Network"]},
    {"id": "k-raccoon-p", "call_sign": "RACNP", "names": ["Raccoon Network (Pacific)"]},
    {"id": "k-court", "call_sign": "CATCRT", "names": ["Cat Courtroom"]},
]


def shows(*titles):
    return [{"start": T0 + i * HOUR, "stop": T0 + (i + 1) * HOUR, "title": title} for i, title in enumerate(titles)]


def channel(cid, name, **guide_more):
    return {"id": cid, "name": name, "enabled": True, "streams": [],
            "guide": dict({"mode": "xmltv", "station_id": "", "xmltv_id": "x%d" % cid, "xmltv_provider": "p1"},
                          **guide_more)}


class Service:
    def __init__(self, days):
        self.days, self.asked = days, []

    def __call__(self, key, day):
        self.asked.append((key, day))
        answer = self.days.get(key, [])
        if isinstance(answer, Exception):
            raise answer
        return answer


class JudgeTest(unittest.TestCase):
    def setUp(self):
        self.stations = plexmatch.Stations(STATIONS)
        self.service = Service({"k-raccoon": shows("Cat Courtroom", "Judge Whiskers"),
                                "k-raccoon-p": shows("Otter Hour", "Cat Courtroom"),
                                "k-court": shows("Small Claws", "Hairball Appeals")})

    def judge(self, channels, own, results=None, now=NOW):
        config = {"channels": channels}
        return plexjob.judge_channels(config, self.stations, own, self.service, now, results or {})

    def test_a_channel_listing_the_stations_shows_is_matched(self):
        ch = channel(7, "US: Raccoon Network FHD")
        results, new = self.judge([ch], {7: shows("Cat Courtroom", "Judge Whiskers")})
        self.assertEqual(new, 1)
        self.assertEqual((results["7"]["verdict"], results["7"]["key"]), ("same", "k-raccoon"))
        self.assertEqual(plexjob.station_of(ch, results), "k-raccoon")
        self.assertEqual({day for _, day in self.service.asked}, {DAY})

    def test_a_channel_listing_other_shows_is_refused_and_gets_no_station(self):
        ch = channel(7, "Raccoon Network")
        results, new = self.judge([ch], {7: shows("Teleshopping", "Teleshopping Late")})
        self.assertEqual((new, results["7"]["verdict"]), (0, "different"))
        self.assertEqual(plexjob.station_of(ch, results), "")

    def test_a_channel_with_no_shows_is_a_suggestion_and_gets_no_station(self):
        ch = channel(7, "Cat Courtroom")
        results, new = self.judge([ch], {})
        self.assertEqual((new, results["7"]["verdict"], results["7"]["key"]), (0, "unverified", "k-court"))
        self.assertEqual(plexjob.station_of(ch, results), "")

    def test_a_channel_like_no_station_is_recorded_and_asks_nothing(self):
        results, _ = self.judge([channel(7, "Judge Whiskers 24/7")], {7: shows("A Show", "B Show")})
        self.assertEqual(results["7"]["verdict"], "none")
        self.assertEqual(self.service.asked, [])

    def test_the_station_set_by_hand_wins_and_the_channel_is_not_judged(self):
        ch = channel(7, "Raccoon Network", plex_key="k-court")
        results, _ = self.judge([ch], {7: shows("Cat Courtroom", "Judge Whiskers")})
        self.assertEqual((results, self.service.asked), ({}, []))
        self.assertEqual(plexjob.station_of(ch, results), "k-court")

    def test_a_matched_channel_is_not_judged_again(self):
        ch = channel(7, "Raccoon Network")
        results, _ = self.judge([ch], {7: shows("Cat Courtroom", "Judge Whiskers")})
        self.service.asked.clear()
        again, new = self.judge([ch], {7: shows("Something Else", "Entirely")}, results, NOW + 30 * 86400)
        self.assertEqual((new, self.service.asked, again["7"]["verdict"]), (0, [], "same"))

    def test_a_refused_channel_is_judged_again_only_after_a_while(self):
        ch = channel(7, "Raccoon Network")
        results, _ = self.judge([ch], {7: shows("Teleshopping", "Teleshopping Late")})
        self.service.asked.clear()
        self.judge([ch], {7: shows("Cat Courtroom", "Judge Whiskers")}, results, NOW + plexjob.RETRY - 60)
        self.assertEqual(self.service.asked, [])
        week = [dict(p, start=p["start"] + plexjob.RETRY, stop=p["stop"] + plexjob.RETRY)
                for p in shows("Cat Courtroom", "Judge Whiskers")]
        self.service.days["k-raccoon"] = week
        later, new = self.judge([ch], {7: week}, results, NOW + plexjob.RETRY + 60)
        self.assertEqual((new, later["7"]["verdict"]), (1, "same"))

    def test_a_renamed_channel_loses_its_station_and_is_judged_again(self):
        results, _ = self.judge([channel(7, "Raccoon Network")], {7: shows("Cat Courtroom", "Judge Whiskers")})
        renamed = channel(7, "Cat Courtroom")
        self.assertEqual(plexjob.station_of(renamed, results), "")
        again, _ = self.judge([renamed], {7: shows("Small Claws", "Hairball Appeals")}, results)
        self.assertEqual(again["7"]["key"], "k-court")

    def test_a_channel_switched_off_is_not_judged(self):
        ch = dict(channel(7, "Raccoon Network"), enabled=False)
        results, _ = self.judge([ch], {7: shows("Cat Courtroom", "Judge Whiskers")})
        self.assertEqual((results, self.service.asked), ({}, []))

    def test_a_station_two_channels_share_is_read_once(self):
        own = {7: shows("Cat Courtroom", "Judge Whiskers"), 8: shows("Cat Courtroom", "Judge Whiskers")}
        results, new = self.judge([channel(7, "Raccoon Network"), channel(8, "Raccoon Network HD")], own)
        self.assertEqual(new, 2)
        self.assertEqual(len(self.service.asked), len(set(self.service.asked)))

    def test_a_refusal_ends_the_run_and_keeps_what_was_judged(self):
        self.service.days["k-court"] = plexguide.Refused("HTTP 429")
        channels = [channel(7, "Raccoon Network"), channel(8, "Cat Courtroom"), channel(9, "Raccoon Network HD")]
        own = {cid: shows("Cat Courtroom", "Judge Whiskers") for cid in (7, 8, 9)}
        results, new = self.judge(channels, own)
        self.assertEqual((new, sorted(results)), (1, ["7"]))

    def test_a_refusal_says_how_many_channels_still_wait_to_be_judged(self):
        matched = channel(7, "Raccoon Network")
        results, _ = self.judge([matched], {7: shows("Cat Courtroom", "Judge Whiskers")})
        self.service.days["k-court"] = plexguide.Refused("HTTP 429")
        channels = [matched, channel(8, "Cat Courtroom"), channel(9, "Raccoon Network HD"),
                    dict(channel(10, "Raccoon Network"), enabled=False),        # never judged
                    channel(11, "Raccoon Network", plex_key="k-court")]         # set by hand: never judged
        with self.assertLogs(plexjob.log, "WARNING") as logged:
            self.judge(channels, {8: shows("Small Claws", "Hairball Appeals")}, results)
        self.assertIn("2 channels wait", logged.output[0])     # 8, which was refused, and 9 after it

    def test_a_run_during_the_rest_after_a_refusal_does_not_log_a_new_refusal(self):
        self.service.days["k-court"] = plexguide.Resting("resting after a refusal")
        with self.assertLogs(plexjob.log, "INFO") as logged:
            results, _ = self.judge([channel(8, "Cat Courtroom")], {8: shows("Small Claws", "Hairball Appeals")})
        self.assertEqual(results, {})
        self.assertNotIn("too many requests", " ".join(logged.output))
        self.assertIn("1 channel", logged.output[0])
        self.assertTrue(logged.output[0].startswith("INFO"), logged.output)

    def test_a_station_that_cannot_be_read_leaves_the_channel_for_the_next_run(self):
        self.service.days["k-court"] = plexguide.PlexGuideError("HTTP 500")
        results, _ = self.judge([channel(8, "Cat Courtroom")], {8: shows("Small Claws", "Hairball Appeals")})
        self.assertEqual(results, {})

    def test_a_channel_that_is_gone_is_forgotten(self):
        results, _ = self.judge([channel(7, "Raccoon Network")], {7: shows("Cat Courtroom", "Judge Whiskers")})
        after, _ = self.judge([channel(8, "Judge Whiskers 24/7")], {}, results)
        self.assertEqual(sorted(after), ["8"])


class StatusTest(unittest.TestCase):
    """What Settings shows about the Plex guide."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(guide, "CACHE_DIR", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)
        self.channels = [channel(7, "Raccoon Network"), channel(8, "Cat Courtroom"), channel(9, "Teleshop"),
                         channel(10, "Judge Whiskers 24/7"), channel(11, "Otter Hour", plex_key="k-court")]
        self.config = {"plex_guide": {"enabled": True}, "channels": self.channels,
                       "gracenote": {"regions": [{"country": "USA", "postal": "10001"}]}}
        plexjob.save({
            "7": {"verdict": "same", "key": "k-raccoon", "sig": plexjob._sig(self.channels[0])},
            "8": {"verdict": "unverified", "key": "k-court", "sig": plexjob._sig(self.channels[1])},
            "9": {"verdict": "different", "key": "", "sig": plexjob._sig(self.channels[2])},
            "10": {"verdict": "none", "key": "", "sig": plexjob._sig(self.channels[3])},
            "12": {"verdict": "same", "key": "k-raccoon", "sig": "gone"}})
        plexguide._write_json(plexguide.stations_path(plexguide.ENRICH),
                              {"regions": [["US", "10001"]], "read_at": NOW, "stations": STATIONS})

    def status(self, token="tok", config=None):
        with mock.patch.object(plexguide, "sidecar_token", lambda config: token):
            return plexjob.status(config or self.config)

    def test_the_channels_by_what_was_found(self):
        got = self.status()
        self.assertEqual((got["enabled"], got["connected"], got["region"], got["stations"]), (True, True, True, 3))
        self.assertEqual(got["matched"], [{"id": 7, "name": "Raccoon Network", "station": "Raccoon Network"},
                                          {"id": 11, "name": "Otter Hour", "station": "Cat Courtroom"}])
        self.assertEqual(got["suggested"], [{"id": 8, "name": "Cat Courtroom", "station": "Cat Courtroom"}])
        self.assertEqual((got["different"], got["none"], got["waiting"]), (1, 1, 0))

    def test_a_channel_not_judged_yet_is_waiting(self):
        self.config["channels"].append(channel(13, "New Channel"))
        self.assertEqual(self.status()["waiting"], 1)

    def test_a_renamed_channel_is_waiting_again(self):
        self.channels[0]["name"] = "Raccoon Network West"
        got = self.status()
        self.assertEqual(([m["id"] for m in got["matched"]], got["waiting"]), ([11], 1))

    def test_a_channel_switched_off_counts_nowhere(self):
        self.channels[3]["enabled"] = False
        self.assertEqual(self.status()["none"], 0)

    def test_not_connected_and_no_region_are_said(self):
        got = self.status(token="", config=dict(self.config, gracenote={"regions": []}))
        self.assertEqual((got["connected"], got["region"]), (False, False))

    def test_switched_off_it_still_answers(self):
        self.assertFalse(self.status(config=dict(self.config, plex_guide={"enabled": False}))["enabled"])


class StoreTest(unittest.TestCase):
    def test_results_are_kept_in_the_cache_folder(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(guide, "CACHE_DIR", tmp):
            self.assertEqual(plexjob.load(), {})
            plexjob.save({"7": {"verdict": "same", "key": "k-raccoon"}})
            self.assertEqual(plexjob.load(), {"7": {"verdict": "same", "key": "k-raccoon"}})
            self.assertEqual(os.listdir(tmp), ["plexmatch.json"])

    def test_a_damaged_file_is_no_results(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(guide, "CACHE_DIR", tmp):
            with open(plexjob.results_path(), "w") as f:
                f.write("{not json")
            self.assertEqual(plexjob.load(), {})


if __name__ == "__main__":
    unittest.main()
