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
            channel(1, "101", station="10142"),                 # CNN by station -> its HD feed's 1111
            channel(2, "102", call="ESPNHD"),                   # HD feed not carried: its SD twin's 38
            channel(3, "56"),                                   # not carried: the block (after the lineup's 1720: 2000)
            channel(4, "7"),                                    # not carried: the block
            channel(5, "105", station="10142"),                 # a second channel on CNN -> right after it
            channel(6, "106", call="KTVU-DT2"),                 # a subchannel is not its main station: the block
        ]
        cfg["lineups"] = [{"id": "cable", "name": "Cable", "guide": "gracenote", "channels": [1, 2, 3, 4, 5, 6],
                           "number_lineup": "USA-CA04487-X"}]
        got = [n for _ch, n, _name in output.numbered(cfg, "cable")]
        self.assertEqual(got, ["1111", "38", "2000", "2001", "1112", "2002"])
        cfg["lineups"][0]["block_start"] = 37     # a block set inside the TV lineup never takes its numbers (38)
        got = [n for _ch, n, _name in output.numbered(cfg, "cable")]
        self.assertEqual(got, ["1111", "38", "37", "39", "1112", "40"])

    def test_a_network_takes_its_hd_feeds_number(self):
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        numbers = gracenote.lineup_numbers("", "USA-CA04487-X")
        # CNN by station id alone (no call sign saved): its HD twin's 1111, not its own 56
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "10142"}), "1111")
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "58646"}), "1111")
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "70002"}), "720")   # SD AMC takes HD's 720
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "10179"}), "38")
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "123"}), "")

    def test_pacific_sd_hd_pair_is_marked_hd_from_video_quality(self):
        # TMS Pacific feeds do not pair by callsign suffix (HISTP SD / HSTRYHP HD), so the HDTV
        # marker on the lineup row is what tells 1478 is the HD number; the callsign heuristic
        # leaves both unmarked and _hd_first would otherwise take the lower SD number 62.
        rows = [
            {"stationId": "21762", "callSign": "HISTP", "channel": "62",
             "videoQuality": {"videoType": "SDTV", "truResolution": ""}},
            {"stationId": "88545", "callSign": "HSTRYHP", "channel": "1478",
             "videoQuality": {"videoType": "HDTV", "truResolution": "HD 1080i"}},
        ]
        with mock.patch.object(gracenote, "_get_json", return_value=rows):
            data = gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        self.assertEqual(data["hd"], ["1478"])
        numbers = gracenote.lineup_numbers("", "USA-CA04487-X")
        self.assertIn("1478", numbers["hd"])
        self.assertEqual(gracenote._hd_first(numbers, ["62", "1478"]), "1478")

    def test_sd_station_takes_its_hd_twins_number_by_station_name(self):
        # Xfinity San Francisco: call signs that do not pair (CSPAN2/CSPN2HD, BETP/BETHDP) pair by station name.
        sd, hd = {"videoType": "SDTV"}, {"videoType": "HDTV"}
        rows = [{"stationId": "10162", "callSign": "CSPAN2", "channel": "109", "videoQuality": sd},
                {"stationId": "68334", "callSign": "CSPN2HD", "channel": "1129", "videoQuality": hd},
                {"stationId": "17665", "callSign": "CSPAN3", "channel": "110", "videoQuality": sd},
                {"stationId": "24483", "callSign": "BETP", "channel": "70", "videoQuality": sd},
                {"stationId": "64673", "callSign": "BETHDP", "channel": "1625", "videoQuality": hd},
                {"stationId": "10051", "callSign": "BET", "channel": "71", "videoQuality": sd}]   # East SD: no HD twin
        with mock.patch.object(gracenote, "_get_json", return_value=rows):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        numbers = gracenote.lineup_numbers("", "USA-CA04487-X")
        names = {"10162": "CSPAN2", "68334": "CSPAN2 HD", "17665": "CSPAN3", "24483": "BET (Pacific)",
                 "64673": "BET HD (Pacific)", "10051": "BET"}
        matcher = gracenote.Matcher({sid: dict(gracenote._station({"stationId": sid, "name": n}))
                                     for sid, n in names.items()})
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "10162"}), "109")          # no index: as before
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "10162"}, matcher), "1129")
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "24483"}, matcher), "1625")
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "17665"}, matcher), "110")  # no HD carried
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "10051"}, matcher), "71")   # East never Pacific

    def test_channel_without_any_number_stays_blank(self):
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        cfg = configmod.default_config()
        cfg["channels"] = [channel(1, "", station="10142"), channel(2, ""), channel(3, "200")]
        cfg["lineups"] = [{"id": "cable", "name": "Cable", "guide": "gracenote", "channels": [1, 2, 3],
                           "number_lineup": "USA-CA04487-X"}]
        self.assertEqual([n for _c, n, _x in output.numbered(cfg, "cable")], ["1111", "2000", "2001"])

    def test_the_block_starts_a_thousand_after_the_lineup_and_leaves_it_room(self):
        for top, start in ((1500, 2000), (1799, 2000), (1800, 3000), (1999, 3000), (2000, 3000), (56, 1000), (950, 2000)):
            self.assertEqual(output.block_start({"1": "2", "2": str(top), "3": "5.1"}), start, top)

    def cable(self, channels, stations=(), **lineup):
        """A config whose lineup takes a West coast TV lineup's numbers, with these stations named in the index."""
        rows = ROWS + [{"stationId": "18510", "callSign": "TNTP", "channel": "37"},
                       {"stationId": "61340", "callSign": "TNTPHD", "channel": "1404"},
                       {"stationId": "82541", "callSign": "FS1", "channel": "408"},
                       {"stationId": "16616", "callSign": "SCIENCE", "channel": "272"},
                       {"stationId": "52199", "callSign": "REELZ", "channel": "150"},
                       {"stationId": "12500", "callSign": "DSCP", "channel": "68"}]
        with mock.patch.object(gracenote, "_get_json", return_value=rows):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        names = {"18510": "TNT (Pacific)", "61340": "TNT HD (Pacific)", "82541": "FS1", "16616": "Science",
                 "52199": "ReelzChannel", "12500": "Discovery Channel (Pacific)", "11164": "TNT",
                 "11150": "Discovery Channel", "10179": "ESPN", "10142": "CNN"}
        index = {sid: dict(gracenote._station({"stationId": sid, "name": name})) for sid, name in names.items()}
        patcher = mock.patch.object(gracenote, "cached_matcher", return_value=gracenote.Matcher(index))
        patcher.start()
        self.addCleanup(patcher.stop)
        cfg = configmod.default_config()
        cfg["channels"] = channels
        cfg["lineups"] = [dict({"id": "cable", "name": "Cable", "guide": "gracenote",
                                "channels": [c["id"] for c in channels], "number_lineup": "USA-CA04487-X"}, **lineup)]
        return cfg

    def numbers(self, cfg):
        return [n for _c, n, _x in output.numbered(cfg, "cable")]

    def test_a_network_carried_under_another_station_is_matched_by_name(self):
        named = lambda cid, name, **kw: dict(channel(cid, str(4000 + cid), **kw), name=name)
        cfg = self.cable([
            named(1, "TNT", station="11164", call="TNT"),             # East station; the lineup has the Pacific feed
            named(2, "Discovery East", station="11150", call="DSC"),
            named(3, "FOX Sports 1 FHD"),                             # no station: FS1 by name
            named(4, "Discovery Science"),
            named(5, "Reelz"),                                        # the name run together is the call sign
            named(6, "Discovery Turbo"),                              # not Discovery, not Science: not carried
            named(7, "NFL Game Pass 05: NO EVENT"),
        ])
        # Discovery Turbo: not carried, so right after the channel most like it (Discovery on 68)
        self.assertEqual(self.numbers(cfg), ["1404", "68", "408", "272", "150", "69", "2000"])

    def test_a_number_from_another_feed_never_changes_the_channels_guide(self):
        cfg = self.cable([dict(channel(1, "4000", station="11164", call="TNT"), name="TNT")])   # the East feed
        line = next(l for l in output.m3u(cfg, "cable").splitlines() if l.startswith("#EXTINF"))
        self.assertIn('channel-number="1404"', line)           # the Pacific HD feed's number on the West coast lineup
        self.assertIn('tvc-guide-stationid="11164"', line)     # and still the East station's schedule: it is the East stream
        self.assertNotIn("18510", line)

    def test_the_channels_numbered_from_the_tv_lineup_are_a_group_of_their_own(self):
        from app import dvr_collections
        xml = dict(channel(3, "4002"), guide={"mode": "xmltv", "xmltv_id": "x"}, group="Events")
        cfg = self.cable([dict(channel(1, "4000", station="10179"), group="Sports"),    # ESPN: carried
                          dict(channel(2, "4001", station="10179"), group="Sports"),    # a second ESPN, beside it
                          xml, dict(channel(4, "4003", station="10760"), group="Locals")],   # KTVU, on the tuner here
                         number_lineup_name="Xfinity San Francisco", dvr={"key": "k"},
                         collections=["Sports", "Xfinity San Francisco lineup"])
        cfg["providers"] = [{"id": "hd", "type": "hdhomerun", "enabled": True}]
        cfg["channels"][3]["streams"] = [{"provider": "hd", "stream_id": "2.1"}]
        self.assertEqual([names for _ch, names in output.grouped(cfg, "cable")],
                         [["Sports", "Xfinity San Francisco lineup"], ["Sports", "Xfinity San Francisco lineup"],
                          ["Events"], ["Locals"]])
        self.assertEqual(dvr_collections.desired(cfg), {"Sports": ["coax-1", "coax-2"],
                                                        "Xfinity San Francisco lineup": ["coax-1", "coax-2"]})
        cfg["lineups"][0]["number_lineup_name"] = ""    # saved before the name was kept: no such group
        self.assertEqual([names for _ch, names in output.grouped(cfg, "cable")], [["Sports"], ["Sports"], ["Events"], ["Locals"]])

    def test_a_gracenote_channel_the_lineup_lacks_stands_beside_the_one_most_like_it(self):
        named = lambda cid, name, **kw: dict(channel(cid, str(4000 + cid), **kw), name=name)
        rows = [{"stationId": "10760", "callSign": "KTVU", "channel": "2", "affiliateId": "10212"},
                {"stationId": "20001", "callSign": "KTVUHD", "channel": "702", "affiliateId": "10212"},
                {"stationId": "11069", "callSign": "WEATH", "channel": "61"},
                {"stationId": "10179", "callSign": "ESPN", "channel": "38"},
                {"stationId": "12444", "callSign": "ESPN2", "channel": "39"},
                {"stationId": "30001", "callSign": "ESPND", "channel": "619"},
                {"stationId": "30002", "callSign": "NFLNET", "channel": "417"}]
        with mock.patch.object(gracenote, "_get_json", return_value=rows):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        names = {"11069": "The Weather Channel", "10179": "ESPN", "12444": "ESPN2", "30001": "ESPN Deportes",
                 "30002": "NFL Network", "56193": "AccuWeather", "10271": "Monumental Sports Network"}
        index = {sid: dict(gracenote._station({"stationId": sid, "name": name})) for sid, name in names.items()}
        cfg = configmod.default_config()
        cfg["channels"] = [
            named(1, "Fox UHD (Event Only)", station="10212"),     # the network's own station: beside its local one
            named(2, "AccuWeather", station="56193"),              # weather inside accuweather
            named(3, "ESPN8 The Ocho", station="161567"),          # espn inside espn8: ESPN, not ESPN Deportes
            named(4, "Monumental Sports Network", station="10271"),   # "sports" says nothing: the block
            dict(named(5, "NFL Game Pass 05"), guide={"mode": "xmltv", "xmltv_id": "x"}),   # an event slot: the block
        ]
        cfg["lineups"] = [{"id": "cable", "name": "Cable", "guide": "gracenote", "channels": [1, 2, 3, 4, 5],
                           "number_lineup": "USA-CA04487-X"}]
        with mock.patch.object(gracenote, "cached_matcher", return_value=gracenote.Matcher(index)):
            # not an event slot, a channel without a station stands beside one like it too (NFL Network on 417)
            self.assertEqual([n for _c, n, _x in output.numbered(cfg, "cable")][4], "418")
            # an event slot is not listed; it still takes its block number, so the channels after it keep theirs
            cfg["channels"].append(named(6, "Otter Shopping Network"))
            cfg["lineups"][0]["channels"].append(6)
            with mock.patch.object(output, "source_only", side_effect=lambda _cfg, ch: ch["id"] == 5):
                got = [(c["id"], n) for c, n, _x in output.numbered(cfg, "cable")]
            # beside KTVU's HD number; 39 is ESPN2's: never handed out
            self.assertEqual(got, [(1, "703"), (2, "62"), (3, "40"), (4, "1000"), (6, "1002")])
            self.assertEqual([names for _c, names in output.grouped(dict(cfg, lineups=[dict(
                cfg["lineups"][0], number_lineup_name="X")]), "cable")], [[], [], [], [], [], []])   # beside is not carried

    def test_numbers_cached_before_affiliates_were_kept_are_read_again(self):
        import json
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
            gracenote.fetch_numbers("http://dvr", "USA-OLD2-X")
        path = gracenote._numbers_path("USA-OLD2-X")
        with open(path) as f:
            data = json.load(f)
        del data["affiliates"]
        with open(path, "w") as f:
            json.dump(data, f)
        started = []
        with mock.patch("threading.Thread") as thread:
            thread.side_effect = lambda **kw: started.append(kw) or mock.Mock()
            numbers = gracenote.lineup_numbers("http://dvr", "USA-OLD2-X")
        self.assertEqual((len(started), numbers["stations"]["10142"], numbers["affiliates"]), (1, "56", {}))

    def test_a_second_channel_on_one_number_goes_right_after_it(self):
        cfg = self.cable([channel(1, "4000", station="10179"),     # ESPN 38
                          channel(2, "4001", station="10179"),     # a second ESPN -> 39
                          channel(3, "4002", station="10760"),     # KTVU 2
                          channel(4, "4003", station="10760")])    # a second KTVU -> 3
        self.assertEqual(self.numbers(cfg), ["38", "39", "2", "3"])
        cfg["channels"].insert(2, channel(9, "900", station="10179"))   # a third ESPN: 40, and nobody else moves
        cfg["lineups"][0]["channels"].insert(2, 9)
        self.assertEqual(self.numbers(cfg), ["38", "39", "40", "2", "3"])

    def test_channels_the_lineup_does_not_carry_count_from_the_block_start(self):
        xml = lambda cid, number: dict(channel(cid, number), guide={"mode": "xmltv", "xmltv_id": "x%d" % cid})
        cfg = self.cable([channel(1, "4000", station="10142"), xml(2, "4001"), channel(3, "4002", station="161567"),
                          xml(4, ""), dict(xml(5, "4004"), name="CNN")], block_start=3000)
        # 2, 3 (a station the lineup does not carry) and 4 are the block; 5 is XMLTV but carried by name: a second CNN
        self.assertEqual(self.numbers(cfg), ["1111", "3000", "3001", "3002", "1112"])
        cfg["lineups"][0]["block_start"] = None    # the lineup's highest number is 1720: the block is 2000
        self.assertEqual(self.numbers(cfg), ["1111", "2000", "2001", "2002", "1112"])

    def test_a_hidden_event_channel_keeps_its_place_in_the_block(self):
        xml = lambda cid: dict(channel(cid, ""), guide={"mode": "xmltv", "xmltv_id": "x%d" % cid})
        cfg = self.cable([xml(1), xml(2), xml(3)], block_start=3000)
        with mock.patch.object(output, "_entries", return_value=[(cfg["channels"][2], 3, "C3")]):   # 1 and 2 hidden
            self.assertEqual(self.numbers(cfg), ["3002"])

    def test_tuner_channels_keep_the_tuners_numbers_first(self):
        cfg = self.cable([channel(1, "4000", station="10760"),     # KTVU: 2 on cable, 2.1 on the tuner
                          channel(2, "4001", station="10142"),     # CNN from the provider: 56
                          channel(3, "4002", station="10179")])    # ESPN is 38 on cable, and the tuner's 56 here
        cfg["providers"] = [{"id": "hd", "type": "hdhomerun", "enabled": True}, {"id": "p1", "type": "xtream"}]
        cfg["channels"][0]["streams"] = [{"provider": "hd", "stream_id": "2.1"}]
        cfg["channels"][2]["streams"] = [{"provider": "hd", "stream_id": "56"}]
        self.assertEqual(self.numbers(cfg), ["2.1", "1111", "56"])   # the tuner keeps 56; CNN is on its HD number
        cfg["lineups"][0]["tuner_numbers"] = False
        self.assertEqual(self.numbers(cfg), ["2", "1111", "38"])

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
        self.assertEqual(gracenote.number_for(numbers, {"station_id": "10142"}), "1111")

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


class MatchTheLineupTest(unittest.TestCase):
    """Match the TV lineup: a channel for each of its networks nobody has yet, sure ones on, doubtful ones off."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        names = {"10142": "CNN", "58646": "CNN HD", "10179": "ESPN", "10760": "KTVU", "70001": "AMC HD",
                 "70002": "AMC", "80001": "SundanceTV HD", "80002": "Raccoon Network"}
        rows = ROWS + [{"stationId": "80001", "callSign": "SUNDHD", "channel": "505"},
                       {"stationId": "80002", "callSign": "RACC", "channel": "900"}]
        index = {sid: dict(gracenote._station({"stationId": sid, "name": name})) for sid, name in names.items()}
        for p in (mock.patch.object(guide, "CACHE_DIR", self.tmp),
                  mock.patch.object(gracenote, "cached_matcher", return_value=gracenote.Matcher(index))):
            p.start()
            self.addCleanup(p.stop)
        gracenote._numbers_memo.clear()
        with mock.patch.object(gracenote, "_get_json", return_value=rows):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")

    def test_networks_are_one_entry_and_the_ones_already_a_channel_are_left_out(self):
        numbers = gracenote.lineup_numbers("", "USA-CA04487-X")
        matcher = gracenote.cached_matcher([])
        got = {s["name"]: (s["number"], len(s["ids"])) for s in gracenote.lineup_stations(numbers, matcher)}
        self.assertEqual(got["CNN"], ("1111", 2))        # SD and HD: one network, its HD feed's number
        self.assertEqual(got["AMC"], ("720", 2))
        left = [s["name"] for s in gracenote.lineup_stations(numbers, matcher, have={"56"})]
        self.assertNotIn("CNN", left)

    def test_sure_matches_become_channels_switched_on_and_doubtful_ones_switched_off(self):
        import types
        from app import server as servermod
        cfg = configmod.default_config()
        cfg["providers"] = [dict(configmod.default_provider(), id="p1", type="xtream", groups=["US"]),
                            dict(configmod.default_provider(), id="p4", type="fastchannels", groups=["FC"])]
        cfg["channels"] = [dict(channel(1, "5", station="10179"), streams=[{"provider": "p1", "stream_id": "9"}])]
        cfg["lineups"] = [{"id": "cable", "name": "Cable", "guide": "gracenote", "channels": [1],
                           "number_lineup": "USA-CA04487-X"}]
        cfg["next_channel_id"] = 2
        store = types.SimpleNamespace(get=lambda: cfg, update=lambda mutate: mutate(cfg))   # no file, no validation
        cats = {"p1": {"groups": ["US", "Other"], "streams": [
                    {"stream_id": "9", "name": "US: ESPN", "group": "US"},
                    {"stream_id": "10", "name": "US: CNN HD", "group": "US"},
                    {"stream_id": "11", "name": "UK: AMC", "group": "US"},            # another country: never
                    {"stream_id": "12", "name": "US: Sundance TVE", "group": "US"},   # similar name only: doubtful
                    {"stream_id": "13", "name": "US: Raccoon Network", "group": "Other"}]},   # group not picked
                "p4": {"groups": ["FC"], "streams": [
                    {"stream_id": "f1", "name": "CNN", "group": "FC", "station_id": "58646"}]}}
        h = types.SimpleNamespace(app=types.SimpleNamespace(
            store=store, catalogs=types.SimpleNamespace(get=lambda pid: {"catalog": cats[pid]})))
        h._picked_catalogs = lambda c: servermod.Handler._picked_catalogs(h, c)
        h._fc_groups = lambda c: servermod.Handler._fc_groups(h, c)
        for pid, cat in cats.items():
            cat["by_id"] = {s["stream_id"]: s for s in cat["streams"]}
        h._catalog_or_none = lambda pid: cats[pid]
        h._apply_lineups = lambda c, cid, ls: servermod.Handler._apply_lineups(h, c, cid, ls)
        job = {"created": 0, "off": 0, "missing": 0, "done": 0, "total": 0}
        servermod.Handler._lineup_match(h, "cable", job)
        new = {c["guide"]["station_name"]: c for c in store.get()["channels"] if c["id"] != 1}
        self.assertEqual(sorted(new), ["CNN", "SundanceTV"])     # ESPN is a channel already; AMC, Raccoon: no stream
        cnn = new["CNN"]
        self.assertTrue(cnn["enabled"])
        self.assertEqual([(r["provider"], r["stream_id"]) for r in cnn["streams"]], [("p4", "f1"), ("p1", "10")])
        self.assertEqual(cnn["guide"]["station_id"], "58646")    # the FastChannels stream's own station
        self.assertFalse(new["SundanceTV"]["enabled"])           # doubtful: there to check, never playing
        self.assertTrue(new["SundanceTV"].get("lineup_match"))   # the Channels page lists it under To review
        self.assertNotIn("lineup_match", cnn)
        self.assertLess(new["SundanceTV"]["guide"]["confidence"], 0.9)
        self.assertEqual(store.get()["lineups"][0]["channels"], [1, new["SundanceTV"]["id"], cnn["id"]])   # in number order: CNN is on its HD number
        self.assertEqual((job["created"], job["off"], job["missing"]), (1, 1, 3))   # KTVU, AMC, Raccoon
        numbered = {ch["id"]: n for ch, n, _ in output.numbered(store.get(), "cable")}
        self.assertEqual(numbered[cnn["id"]], "1111")
        servermod.Handler._lineup_match(h, "cable", job)          # a second run adds nothing
        self.assertEqual(len(store.get()["channels"]), 3)

    def test_a_stream_one_network_is_sure_of_is_no_doubtful_match_of_another(self):
        from app import backups
        hit = lambda sure: {"provider": "p1", "stream_id": "9", "name": "FS1", "score": 1.0 if sure else 0.7, "sure": sure,
                            "reason": ""}
        stations = [{"number": "2", "name": "FOX", "ids": [("1", "KTVU")]},
                    {"number": "400", "name": "FS1", "ids": [("2", "FS1")]}]
        with mock.patch.object(backups, "suggest", side_effect=lambda ch, _c, limit=0, *, index=None: [hit(ch["name"] == "FS1")]):
            got = backups.for_lineup(stations, {"p1": {"streams": [{"stream_id": "9", "name": "FS1"}]}})
        self.assertEqual([(f["name"], len(f["sure"]), len(f["doubt"])) for f in got], [("FS1", 1, 0)])

    def test_an_east_stream_never_gets_the_lineups_pacific_station(self):
        import types
        from app import server as servermod
        names = {"18510": "TNT (Pacific)", "11164": "TNT"}          # the TV lineup has only the Pacific feed
        index = {sid: dict(gracenote._station({"stationId": sid, "name": n})) for sid, n in names.items()}
        gracenote._numbers_memo.clear()
        with mock.patch.object(gracenote, "_get_json", return_value=[{"stationId": "18510", "callSign": "TNTP",
                                                                      "channel": "37"}]):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        cfg = configmod.default_config()
        cfg["providers"] = [dict(configmod.default_provider(), id="p1", type="xtream", groups=["US"])]
        cfg["lineups"] = [{"id": "cable", "name": "Cable", "guide": "gracenote", "channels": [],
                           "number_lineup": "USA-CA04487-X"}]
        cat = {"groups": ["US"], "streams": [{"stream_id": "5", "name": "US: TNT East", "group": "US"}]}
        cat["by_id"] = {"5": cat["streams"][0]}
        store = types.SimpleNamespace(get=lambda: cfg, update=lambda mutate: mutate(cfg))
        h = types.SimpleNamespace(app=types.SimpleNamespace(
            store=store, catalogs=types.SimpleNamespace(get=lambda pid: {"catalog": cat})))
        h._picked_catalogs = lambda c: servermod.Handler._picked_catalogs(h, c)
        h._fc_groups = lambda c: servermod.Handler._fc_groups(h, c)
        h._apply_lineups = lambda c, cid, ls: servermod.Handler._apply_lineups(h, c, cid, ls)
        h._catalog_or_none = lambda pid: cat
        with mock.patch.object(gracenote, "cached_matcher", return_value=gracenote.Matcher(index)):
            servermod.Handler._lineup_match(h, "cable", {"created": 0, "off": 0, "missing": 0, "done": 0, "total": 0})
            (tnt,) = cfg["channels"]
            self.assertEqual(tnt["guide"]["station_id"], "11164")     # the East station: the guide is not 3 hours off
            self.assertEqual([n for _c, n, _x in output.numbered(cfg, "cable")], ["37"])   # the lineup's number still
