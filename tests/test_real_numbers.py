"""A coax lineup numbered from a real TV lineup (Xfinity, DIRECTV...) by Gracenote station."""

import shutil
import tempfile
import unittest
from unittest import mock

from app import config as configmod
from app import guide
from app.guide import gracenote, output

ROWS = [  # the shape /dvr/guide/stations/<cable lineup> returns
    {"stationId": "10142", "callSign": "CNN", "channel": "56"},
    {"stationId": "10179", "callSign": "ESPN", "channel": "38"},
    {"stationId": "10760", "callSign": "KTVU", "channel": "2"},
    {"stationId": "999", "callSign": "NONUM", "channel": ""},
    {"stationId": "58646", "callSign": "CNNHD", "channel": "1111"},    # Xfinity: HD feed on its own number
    {"stationId": "70001", "callSign": "AMCHD", "channel": "720"},     # HD lower than its SD
    {"stationId": "70002", "callSign": "AMC", "channel": "1720"},
]


def channel(cid, number, station="", call=""):
    return dict(configmod.default_channel(), id=cid, uuid=f"u-{cid}", number=number, name=f"C{cid}",
                guide={"mode": "gracenote", "station_id": station, "call_sign": call})


class RealNumbersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = mock.patch.object(guide, "CACHE_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        gracenote._numbers_memo.clear()
        gracenote._numbers_tried.clear()
        gracenote._numbers_busy.clear()

    def test_numbers_from_lineup(self):
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        cfg = configmod.default_config()
        cfg["channels"] = [
            channel(1, "101", station="10142"),                 # CNN by station -> 56
            channel(2, "102", station="58646", call="ESPNHD"),  # HD feed not carried: its SD twin's 38
            channel(3, "56"),                                   # not carried, own number taken by CNN -> above the highest (106)
            channel(4, "7"),                                    # not carried, keeps 7
            channel(5, "105", station="10142"),                 # a second channel on CNN -> above top
            channel(6, "106", call="KTVU-DT2"),                 # a subchannel is not its main station
        ]
        cfg["lineups"] = [{"id": "cable", "name": "Cable", "guide": "gracenote", "channels": [1, 2, 3, 4, 5, 6],
                           "number_lineup": "USA-CA04487-X"}]
        got = [n for _ch, n, _name in output.numbered(cfg, "cable")]
        self.assertEqual(got, ["56", "38", "108", "7", "107", "106"])

    def test_hd_feed_takes_lowest_number_of_its_pair(self):
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        numbers = gracenote.lineup_numbers("", "USA-CA04487-X")
        # CNN HD by station id alone (no call sign saved): its SD twin's 56, not its own 1111
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "58646"}), "56")
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "70002"}), "720")   # SD AMC takes HD's 720
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "10179"}), "38")
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "123"}), "")

    def test_channel_without_any_number_stays_blank(self):
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        cfg = configmod.default_config()
        cfg["channels"] = [channel(1, "", station="10142"), channel(2, ""), channel(3, "200")]
        cfg["lineups"] = [{"id": "cable", "name": "Cable", "guide": "gracenote", "channels": [1, 2, 3],
                           "number_lineup": "USA-CA04487-X"}]
        self.assertEqual([n for _c, n, _x in output.numbered(cfg, "cable")], ["56", "", "200"])

    def test_displaced_channel_goes_above_every_coax_number(self):
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        cfg = configmod.default_config()
        cfg["channels"] = [channel(1, "1000", station="10142"), channel(2, "56")]   # CNN takes 56 from channel 2
        cfg["lineups"] = [{"id": "cable", "name": "Cable", "guide": "gracenote", "channels": [1, 2],
                           "number_lineup": "USA-CA04487-X"}]
        self.assertEqual([n for _c, n, _x in output.numbered(cfg, "cable")], ["56", "1001"])

    def test_a_reader_during_the_first_fetch_gets_its_numbers(self):
        import threading
        release, results = threading.Event(), []

        def slow(url, timeout=None):
            release.wait(5)
            return ROWS
        with mock.patch.object(gracenote, "_get_json", side_effect=slow):
            readers = [threading.Thread(target=lambda: results.append(gracenote.lineup_numbers("http://dvr", "USA-R-X")))
                       for _ in range(2)]
            for t in readers:
                t.start()
            release.set()
            for t in readers:
                t.join(10)
        self.assertEqual([r.get("stations", {}).get("10142") for r in results], ["56", "56"])

    def test_tv_lineups_skip_an_unknown_region(self):
        def get(url, timeout=None):
            if "/99999" in url:
                raise gracenote.GracenoteError("HTTP 400: invalid_lineup 1005")
            return [{"lineupId": "USA-OTA94112", "name": "Local Over the Air Broadcast", "type": "OTA"},
                    {"lineupId": "USA-DITV807-X", "name": "DIRECTV San Francisco", "location": "San Francisco",
                     "type": "SATELLITE"}]
        with mock.patch.object(gracenote, "_get_json", side_effect=get):
            found = gracenote.tv_lineups("http://dvr", [("USA", "99999"), ("USA", "94112")])
            self.assertEqual(found, [{"id": "USA-DITV807-X", "name": "DIRECTV San Francisco", "type": "SATELLITE"}])
            with self.assertRaises(gracenote.GracenoteError):
                gracenote.tv_lineups("http://dvr", [("USA", "99999")])

    def test_no_cache_keeps_own_numbers(self):
        cfg = configmod.default_config()
        cfg["channels"] = [channel(1, "101", station="10142")]
        cfg["lineups"] = [{"id": "cable", "name": "Cable", "guide": "gracenote", "channels": [1],
                           "number_lineup": "USA-NOPE-X"}]
        self.assertEqual([n for _c, n, _x in output.numbered(cfg, "cable")], ["101"])

    def test_missing_cache_is_fetched_in_place_and_throttled(self):
        gracenote._numbers_tried.clear()
        with mock.patch.object(gracenote, "_get_json", side_effect=gracenote.GracenoteUnreachable("down")) as get:
            self.assertEqual(gracenote.lineup_numbers("http://dvr", "USA-X1-X"), {})
            self.assertEqual(gracenote.lineup_numbers("http://dvr", "USA-X1-X"), {})   # no second try within 5 min
            self.assertEqual(get.call_count, 1)
        gracenote._numbers_tried.clear()
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
            numbers = gracenote.lineup_numbers("http://dvr", "USA-X1-X")    # the first playlist has the numbers
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "10142"}), "56")

    def test_stale_cache_refresh_failing_waits_before_retrying(self):
        import os
        import time
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
            gracenote.fetch_numbers("http://dvr", "USA-OLD-X")
        old = time.time() - gracenote.INDEX_MAX_AGE - 60
        os.utime(gracenote._numbers_path("USA-OLD-X"), (old, old))
        gracenote._numbers_tried.clear()
        started = []
        with mock.patch("threading.Thread") as thread:
            thread.side_effect = lambda **kw: started.append(kw) or mock.Mock()
            for _ in range(3):
                numbers = gracenote.lineup_numbers("http://dvr", "USA-OLD-X")
                gracenote._numbers_busy.clear()    # as if each refresh had failed and finished
        self.assertEqual(len(started), 1)
        self.assertEqual(numbers["stations"]["10142"], "56")   # the old numbers stay in use

    def test_damaged_cache_reads_as_empty(self):
        for bad in ('["not", "a", "dict"]', '{"stations": [], "calls": {}}', '{"station_calls": "x"}',
                    '{"calls": {"CNN": 56}}'):
            gracenote._numbers_memo.clear()
            with open(gracenote._numbers_path("USA-BAD-X"), "w") as f:
                f.write(bad)
            numbers = gracenote.lineup_numbers("", "USA-BAD-X")
            self.assertEqual(gracenote.number_for(numbers, {"station_id": "1", "call_sign": "CNN"}), "", bad)

    def test_lineup_without_numbers_fails(self):
        with mock.patch.object(gracenote, "_get_json", return_value=[{"stationId": "1", "callSign": "A"}]):
            with self.assertRaises(gracenote.GracenoteError):
                gracenote.fetch_numbers("http://dvr", "USA-OTA94112")


if __name__ == "__main__":
    unittest.main()
