"""A provider group marked TV-lineup only: its channels are left out of outputs unless the lineup's TV lineup
(number_lineup) carries them. They stay in config and the provider catalog, so Sports still finds their events."""

import copy
import os
import shutil
import tempfile
import unittest
from unittest import mock

from app import config as configmod
from app import channels_dvr, lineupview
from app import guide
from app.guide import browse, events, gracenote, livetv, output

ROWS = [{"stationId": "10142", "callSign": "CNN", "channel": "56"},
        {"stationId": "10179", "callSign": "ESPN", "channel": "38"}]
GROUPS = {"1": "News", "2": "Peacock", "3": "Peacock"}


def channel(cid, stream_id, name, station="", number=""):
    ch = configmod.default_channel()
    ch.update({"id": cid, "uuid": "u%d" % cid, "number": number, "name": name,
               "streams": [{"provider": "p1", "stream_id": stream_id}],
               "guide": {"mode": "gracenote", "station_id": station, "call_sign": "", "xmltv_id": "",
                         "xmltv_provider": ""}})
    return ch


class TvOnlyGroupsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = mock.patch.object(guide, "CACHE_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        gracenote._numbers_memo.clear()
        gracenote._numbers_tried.clear()
        gracenote._numbers_busy.clear()
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
            gracenote.fetch_numbers("http://dvr", "USA-CA04487-X")
        self.catalog = mock.patch("app.providers.catalog.find_stream",
                                  side_effect=lambda _pid, sid: {"stream_id": str(sid), "group": GROUPS[str(sid)]})
        self.catalog.start()
        self.addCleanup(self.catalog.stop)
        provider = configmod.default_provider()
        provider.update({"id": "p1", "name": "One", "type": "m3u", "enabled": True,
                         "groups": ["News", "Peacock"], "tv_only_groups": ["Peacock"]})
        cfg = configmod.default_config()
        cfg["providers"] = [provider]
        cfg["channels"] = [
            channel(1, "1", "ESPN", station="10179", number="1"),
            channel(2, "2", "Peacock 01: Game", number="7000"),
            channel(3, "3", "CNN", station="10142", number="7001"),
        ]
        cfg["lineups"] = [{"id": "main", "name": "Main", "guide": "per-channel", "channels": [1, 2, 3],
                           "number_lineup": "USA-CA04487-X", "number_lineup_name": "Xfinity", "enabled": True}]
        self.cfg = cfg

    def test_only_channels_the_tv_lineup_carries_are_listed(self):
        self.assertEqual([c["id"] for c in output.listed_channels(self.cfg, "main")], [1, 3])
        self.assertEqual([(c["id"], n) for c, n, _name in output.numbered(self.cfg, "main")],
                         [(1, "38"), (3, "56")])
        text = output.m3u(self.cfg, "main")
        self.assertIn(",ESPN", text)
        self.assertIn(",CNN", text)
        self.assertNotIn("Peacock 01", text)

    def test_a_lineup_with_no_tv_lineup_leaves_them_all_out(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["lineups"][0]["number_lineup"] = ""
        self.assertEqual([c["id"] for c in output.listed_channels(cfg, "main")], [1])

    def test_numbers_replacement_changes_warm_guide_rows_and_exports(self):
        self.cfg["channels"][2]["guide"]["xmltv_id"] = "cnn"
        browser = browse.Browser(lambda: self.cfg, {})
        lineup = self.cfg["lineups"][0]["number_lineup"]

        def check(carried):
            self.assertEqual({r.channel_id for r in browser.rows(browse.Filters())}, {1, 3} if carried else {1})
            self.assertEqual(browser.programmes("main", 100, 200), {3: ["News"]} if carried else {})

        with mock.patch.object(browse, "_stamp", return_value=1), \
                mock.patch.object(browse.index, "open_reader") as reader:
            source = reader.return_value
            source.damaged = False
            source.covered.return_value = {"cnn"}
            source.programs.return_value = {"cnn": ["News"]}
            check(True)
            with mock.patch.object(gracenote, "_get_json", return_value=ROWS[1:]):
                gracenote.fetch_numbers("http://dvr", lineup)
            check(False)
            with mock.patch.object(gracenote, "_get_json", return_value=ROWS):
                gracenote.fetch_numbers("http://dvr", lineup)
            check(True)

    def test_name_match_index_appearing_and_disappearing_changes_both_guides(self):
        self.cfg["gracenote"]["regions"] = [{"country": "USA", "postal": "12345"}]
        self.cfg["channels"][1]["name"] = "Cable News Network"
        browser = browse.Browser(lambda: self.cfg, {})
        path = os.path.join(self.tmp, "gracenote-index-USA12345.json")

        def check(carried):
            self.assertEqual(2 in {r.channel_id for r in browser.rows(browse.Filters())}, carried)
            key = livetv._cache_key("main", self.cfg, browser)
            self.assertIsNotNone(key)
            return key

        before = check(False)
        station = {"station_id": "10142", "name": "Cable News Network", "call_sign": "CNN"}
        gracenote._write_json_atomic(path, {"stations": {"10142": station}})
        self.assertNotEqual(check(True), before)
        os.unlink(path)
        self.assertEqual(check(False), before)

    def test_tuner_number_does_not_decide_tv_carriage(self):
        self.cfg["providers"][0]["type"] = "hdhomerun"
        for tuners, numbers in [(True, [(1, "1"), (3, "3")]), (False, [(1, "38"), (3, "56")])]:
            self.cfg["lineups"][0]["tuner_numbers"] = tuners
            rows = output.numbered(self.cfg, "main")
            self.assertEqual([(ch["id"], n) for ch, n, _ in rows], numbers)
            groups = {ch["id"]: names for ch, names in output.grouped(self.cfg, "main")}
            self.assertEqual("Xfinity lineup" in groups[3], not tuners)

    def test_a_group_deselected_on_the_provider_is_still_tv_lineup_only(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["providers"][0]["groups"] = ["News"]
        self.assertEqual([c["id"] for c in output.listed_channels(cfg, "main")], [1, 3])

    def test_event_sources_still_take_their_places_and_get_processed(self):
        cfg = self.cfg
        cfg["channels"].append(channel(4, "1", "Local"))
        lineup = cfg["lineups"][0]
        lineup.update(channels=[1, 2, 3, 4], start_number=100, block_start=2000)
        tv = lineup["number_lineup"]
        for kind in ("slots", "teams"):
            cfg["providers"][0]["event_groups"] = {"Peacock": {"kind": kind}}
            for number_lineup, expected in [("", [(1, "100"), (4, "103")]), (tv, [(1, "38"), (4, "2001")])]:
                with self.subTest(kind=kind, tv=number_lineup):
                    lineup["number_lineup"] = number_lineup
                    rows = output.numbered(cfg, "main")
                    self.assertEqual([(ch["id"], n) for ch, n, _ in rows], expected)
                    with mock.patch.object(events, "_slot", return_value={"parsed": None}), \
                            mock.patch.object(events, "_team", return_value={}):
                        self.assertEqual([ch["id"] for ch, _ in events.lineup_events(cfg, "main")], [2, 3])

    def test_snapshot_members_and_not_sent_reason_agree(self):
        with mock.patch("app.guide.events.visible", return_value=True), \
                mock.patch("app.guide.events.fingerprint", return_value=[]):
            snap = channels_dvr._snapshot(self.cfg, "main", output.m3u)
        self.assertEqual(snap["listed"], {1, 3})
        self.assertEqual(lineupview._not_sent(self.cfg, {1, 3})["2"], "tv_only")
        self.assertEqual(output.hidden_tv_only_ids(self.cfg), {"2"})

    def test_sort_changes_the_playlist_without_changing_guide_fields(self):
        before = channels_dvr._snapshot(self.cfg, "main", output.m3u)
        self.cfg["lineups"][0]["sort"] = "alpha"
        after = channels_dvr._snapshot(self.cfg, "main", output.m3u)
        self.assertNotEqual(before["m3u"], after["m3u"])
        self.assertEqual(before["numbers"], after["numbers"])
        self.assertEqual(before["guide_fields"], after["guide_fields"])

    def test_fill_defaults_cleans_the_list(self):
        cfg = configmod.default_config()
        cfg["providers"] = [{"id": "p1", "tv_only_groups": [" A ", 1, "A", "", "  "]}]
        configmod.fill_defaults(cfg)
        self.assertEqual(cfg["providers"][0]["tv_only_groups"], ["A"])
        cfg["providers"][0]["tv_only_groups"] = "A"
        configmod.fill_defaults(cfg)
        self.assertEqual(cfg["providers"][0]["tv_only_groups"], [])


if __name__ == "__main__":
    unittest.main()
