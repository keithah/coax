"""A provider group marked TV-lineup only: its channels are left out of outputs unless the lineup's TV lineup
(number_lineup) carries them. They stay in config and the provider catalog, so Sports still finds their events."""

import copy
import os
import shutil
import tempfile
import unittest
from unittest import mock

from app import config as configmod
from app import channels_dvr, lineupview, server
from app import guide
from app.guide import browse, events, gracenote, livetv, output, xmltv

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

    def test_catalog_loss_keeps_the_last_group_until_the_stream_returns(self):
        directory = mock.patch("app.providers.catalog.DATA_DIR", self.tmp)
        directory.start()
        self.addCleanup(directory.stop)
        cfg = self.cfg
        store = mock.Mock(data_dir=self.tmp)
        store.get.return_value = cfg
        snapshot = os.path.join(self.tmp, "cache", "tv-groups.json")
        cfg["lineups"][0]["number_lineup"] = ""
        cfg["channels"][1]["group"] = "Renamed by user"

        def check(excluded):
            self.assertEqual([c["id"] for c in output.listed_channels(cfg, "main")],
                             [i for i in (1, 2, 3) if i not in excluded])
            self.assertEqual(output.hidden_tv_only_ids(cfg), {str(i) for i in excluded})
            self.assertEqual(lineupview.build(cfg, {}, None)["not_sent"], {str(i): "tv_only" for i in excluded})

        # A never-seen stream has no known provider group. Do not hide unrelated channels.
        with mock.patch("app.providers.catalog.find_stream", return_value=None):
            output.remember_tv_groups(store)
            check([])
        output.remember_tv_groups(store)
        self.assertTrue(os.path.exists(snapshot))
        check([2, 3])
        with mock.patch("app.providers.catalog.find_stream", return_value=None):
            # The provider removed both streams. A new process only has the saved groups.
            with mock.patch.object(output, "_tv_snapshot", (None, {})):
                output.remember_tv_groups(store)
                check([2, 3])
            check([2, 3])
            cfg["providers"][0]["tv_only_groups"] = []
            check([])
            cfg["providers"][0]["tv_only_groups"] = ["Peacock"]
        with mock.patch("app.providers.catalog.find_stream", side_effect=OSError("unreadable")), \
                mock.patch.object(output, "_tv_snapshot", (None, {})), self.assertLogs(output.log):
            output.remember_tv_groups(store)
            self.assertTrue(output.in_tv_only_group(cfg, cfg["channels"][1]))
        with mock.patch("app.providers.catalog.find_stream", return_value={"group": "News"}):
            output.remember_tv_groups(store)
            check([])
        with mock.patch("app.providers.catalog.find_stream", return_value=None):
            check([])
        cfg["channels"] = cfg["channels"][:1]
        output.remember_tv_groups(store)
        self.assertEqual(set(output._tv_snapshot[1]["p1"]), {"1"})

    def test_numbering_and_collections_use_one_listing_each(self):
        self.cfg["lineups"][0]["direct_hls"] = True
        for build in (output.numbered, output.grouped):
            with self.subTest(build=build.__name__), \
                    mock.patch.object(output, "tv_only_exclusions", wraps=output.tv_only_exclusions) as checks:
                self.assertEqual([row[0]["id"] for row in build(self.cfg, "main")], [1, 3])
                self.assertEqual(checks.call_count, 1)

    def test_tv_numbers_changing_during_listing_apply_on_the_next_read(self):
        # A background refresh removes CNN. A listing that admitted it must still give it
        # its original number and TV collection, even if a second read would see the change.
        for build, expected in ((output.numbered, "56"), (output.grouped, ["Xfinity lineup"])):
            old = {"stations": {"10142": "56", "10179": "38"}}
            new = {"stations": {"10179": "38"}}
            with self.subTest(build=build.__name__), \
                    mock.patch.object(gracenote, "lineup_numbers", side_effect=[old, new]) as read:
                first = {row[0]["id"]: row[1] for row in build(self.cfg, "main")}
                self.assertEqual(first[3], expected)
                self.assertEqual([row[0]["id"] for row in build(self.cfg, "main")], [1])
                self.assertEqual(read.call_count, 2)

    @mock.patch.dict(os.environ, {"COAX_SKIP_URL_CHECK": "1"})
    def test_startup_config_and_refresh_hooks_keep_only_configured_groups(self):
        from app import main
        from app.providers import catalog

        self.catalog.stop()
        path = os.path.join(self.tmp, "config.json")
        store = configmod.ConfigStore(path)
        store.load()
        provider = self.cfg["providers"][0]
        provider.update(m3u_url="https://provider.test/list.m3u", lines=[dict(configmod.default_line(), id="l1")])
        self.cfg["lineups"][0]["number_lineup"] = ""
        with mock.patch.object(catalog, "DATA_DIR", self.tmp), mock.patch.object(output, "_tv_snapshot", (None, {})):
            def refresh(groups):
                catalog.atomic_write_json(catalog.cache_path("p1"), {
                    "streams": [{"stream_id": sid, "group": name} for sid, name in groups.items()]})

            main.start_tv_groups(store)
            store.update(lambda cfg: cfg.update(self.cfg))
            app = server.App(store)
            # The first manual refresh has no previous catalog and skips auto-add.
            fresh = {"groups": ["News", "Peacock"], "streams": [
                {"stream_id": sid, "group": name} for sid, name in GROUPS.items()]}
            with mock.patch.object(catalog, "fetch", return_value=fresh), \
                    mock.patch.object(server, "wake_scheduler") as wake:
                self.assertTrue(app._refresh(provider)["ok"])
                wake.assert_called_once_with(guide=True)
                wake.reset_mock()
                self.assertTrue(app._refresh(provider)["ok"])
                wake.assert_not_called()
            self.assertEqual(output._tv_snapshot[1]["p1"], GROUPS)
            # A manual move restores ordinary programmes without waiting for the scheduled download.
            moved = copy.deepcopy(fresh)
            moved["streams"][1]["group"] = "News"
            with mock.patch.object(catalog, "fetch", return_value=moved), \
                    mock.patch.object(server, "wake_scheduler") as wake:
                self.assertTrue(app._refresh(dict(provider, tv_only_groups=[]))["ok"])
                self.assertEqual([ch["id"] for ch in output.listed_channels(store.get(), "main")], [1, 2])
                wake.assert_called_once_with(guide=True)
            with mock.patch.object(catalog, "fetch", return_value=fresh), \
                    mock.patch.object(server, "wake_scheduler") as wake:
                self.assertTrue(app._refresh(provider)["ok"])
                wake.assert_called_once_with(guide=True)
            # The provider drops stream 2 and moves 3 into an unrestricted group.
            refresh({"1": "News", "3": "News"})
            # The refresh began before the restriction was set. Its provider copy is stale.
            app.on_refresh(dict(provider, tv_only_groups=[]), {})
            refresh({})
            other = configmod.ConfigStore(path)
            other.load()
            output._tv_snapshot = (None, {})
            main.start_tv_groups(other)
            self.assertEqual([ch["id"] for ch in output.listed_channels(other.get(), "main")], [1, 3])
            other.update(lambda cfg: cfg["providers"][0].update(tv_only_groups=[]))
            self.assertEqual([ch["id"] for ch in output.listed_channels(other.get(), "main")], [1, 2, 3])
            other.update(lambda cfg: cfg["providers"][0].update(tv_only_groups=["Peacock"]))
            self.assertEqual([ch["id"] for ch in output.listed_channels(other.get(), "main")], [1, 3])
            other.update(lambda cfg: cfg["channels"][1].update(streams=[]))
            self.assertNotIn("2", output._tv_snapshot[1]["p1"])

    def test_manual_tv_exclusions_skip_lineups_whose_syncer_rebuilds_the_guide(self):
        cfg = self.cfg
        cfg["channels_dvr"]["url"] = "http://dvr"
        lineup = cfg["lineups"][0]
        app = server.App(mock.Mock(data_dir=self.tmp, get=lambda: cfg))
        app.dvr = app.jellyfin_live = app.emby_live = mock.Mock()
        for dest in ("dvr", "jellyfin", "emby"):
            with self.subTest(dest=dest):
                lineup[dest] = {"key": "main"}
                if dest != "dvr":
                    cfg[dest]["live_enabled"] = True
                # CNN is carried, so only the unmatched channel needs a refresh.
                self.assertEqual(app._manual_tv_exclusions("p1", first=True), {("main", "2")})
                self.assertEqual(app._manual_tv_exclusions("p1", first=False), set())
                del lineup[dest]
        self.assertEqual(app._manual_tv_exclusions("p1", first=False), {("main", "2")})
        lineup["enabled"] = False
        self.assertEqual(app._manual_tv_exclusions("p1", first=False), set())

    def test_one_broken_name_match_does_not_empty_the_playlist(self):
        with mock.patch.object(gracenote, "number_by_name", side_effect=ValueError("bad name")), \
                self.assertLogs(output.log):
            self.assertEqual([c["id"] for c, _n, _ in output.numbered(self.cfg, "main")], [1, 3])

    def test_guide_rows_and_backup_targets_keep_carried_event_sources(self):
        stream = browse.Row("s:p1/4", "stream", "Backup", provider="p1", stream_id="4")
        main = self.cfg["lineups"][0]
        self.cfg["lineups"].append(dict(main, id="other", number_lineup=""))
        self.cfg["lineups"].append(dict(main, id="news", channels=[1]))
        for kind in (None, "slots", "teams"):
            self.cfg["providers"][0]["event_groups"] = {"Peacock": {"kind": kind}} if kind else {}
            for enabled in (True, False):
                with self.subTest(kind=kind, enabled=enabled):
                    main["enabled"] = enabled
                    browser = browse.Browser(lambda: self.cfg, {})
                    expected = {1, 3} if enabled else {1}
                    self.assertEqual({r.channel_id for r in browser.rows(browse.Filters())}, expected)
                    self.assertEqual({c["id"] for c in browser.backup_targets(stream)}, expected)
                    if kind and enabled:
                        self.assertEqual([c["id"] for c in output.listed_channels(self.cfg, "main")], [1])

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

    def _cold_lineup(self, members):
        self.cfg["channels_dvr"]["url"] = "http://dvr"
        self.cfg["server"]["base_url"] = "http://coax"
        self.cfg["transcode"] = "off"
        self.cfg["lineups"][0].update(number_lineup="USA-COLD", direct_hls=True, channels=members)
        self.cfg["channels"][2]["streams"][0].update(format="hls", url="http://provider/cnn.m3u8")

    def test_local_reads_wait_for_the_timer_to_fetch_missing_numbers_outside_the_lock(self):
        self._cold_lineup([1, 2, 3])
        browser = browse.Browser(lambda: self.cfg, {})
        locked = []

        def fetch(*args, **kwargs):
            locked.append(browser._lock.locked())
            return ROWS

        with mock.patch.object(gracenote, "_get_json", side_effect=fetch):
            self.assertEqual([r.channel_id for r in browser.rows(browse.Filters())], [1])
            self.assertEqual(browser.programmes("main", 100, 200), {})
            self.assertTrue(server._sends_own_numbers(self.cfg["lineups"][0], self.cfg))
            self.assertEqual([ch["id"] for ch in output.listed_channels(self.cfg, "main")], [1])
            with open(xmltv.guide_path("main"), "w", encoding="utf-8") as f:
                f.write("<tv/>")
            self.assertTrue(xmltv.refresh_events(self.cfg)["lineups"]["main"]["ok"])
            self.assertEqual(locked, [])
            browser.prepare()
            self.assertEqual(locked, [False])
            self.assertEqual([r.channel_id for r in browser.rows(browse.Filters())], [1, 3])

    @mock.patch.object(gracenote, "_get_json", return_value=ROWS)
    def test_xmltv_refresh_fetches_missing_numbers_but_settings_plan_stays_local(self, fetch):
        self._cold_lineup([2, 3])
        excluded = {}
        xmltv.build_plan(self.cfg, tv_excluded=excluded)
        fetch.assert_not_called()
        self.assertEqual(excluded["main"], {"2", "3"})

        with mock.patch("app.guide.schedule.refresh"), mock.patch.object(events, "resolve"), \
                mock.patch.object(events, "entries", return_value=([], [])) as entries:
            summary, _ = xmltv._refresh(self.cfg, [])
        self.assertTrue(summary["lineups"]["main"]["ok"])
        fetch.assert_called_once()
        self.assertEqual(entries.call_args.kwargs["tv_excluded"], {"2"})

    @mock.patch.object(gracenote, "_get_json", return_value=ROWS)
    def test_restricted_only_playlist_fetches_before_filtering(self, fetch):
        self._cold_lineup([2, 3])
        self.assertEqual([(c["id"], n) for c, n, _ in output.numbered(self.cfg, "main")], [(3, "56")])
        self.assertTrue(output.lineup_direct_hls(self.cfg, "main"))
        fetch.assert_called_once()

    @mock.patch.object(gracenote, "_get_json", return_value=ROWS)
    def test_cold_snapshot_and_playlist_have_the_same_members(self, fetch):
        self._cold_lineup([2, 3])
        snap = channels_dvr._snapshot(self.cfg, "main", output.m3u)
        self.assertEqual(snap["listed"], {3})
        self.assertEqual(snap["source_type"], "HLS")
        self.assertIn("/stream/u3.m3u8", snap["m3u"])
        fetch.assert_called_once()

    @mock.patch.object(gracenote, "_get_json", return_value=ROWS)
    def test_cold_hls_part_routes_with_the_same_members_as_the_playlist(self, fetch):
        self._cold_lineup([1, 2, 3])
        handler = mock.Mock()
        handler.app.store.get.return_value = self.cfg
        handler.app.lineup_m3u.side_effect = output.m3u
        server.Handler.h_output_m3u(handler, "main-hls")
        playlist = handler._send_bytes.call_args.args[1]
        self.assertIn(b"/stream/u3.m3u8", playlist)
        self.assertNotIn(b"ESPN", playlist)
        fetch.assert_called_once()

    @mock.patch.object(gracenote, "_get_json", return_value=ROWS)
    def test_dvr_checks_the_cold_hls_part_for_a_clash_before_writing(self, fetch):
        self._cold_lineup([1, 2, 3])
        self.cfg["lineups"].append({"id": "main-hls", "channels": [1]})
        store = mock.Mock()
        store.get.return_value = self.cfg
        with mock.patch.object(channels_dvr, "_call") as dvr:
            with self.assertRaisesRegex(channels_dvr.DvrError, "would share Channels DVR source"):
                channels_dvr.add_or_update(store, "main", {})
            dvr.assert_not_called()
        fetch.assert_called_once()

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

    def test_tv_only_exclusions_in_a_lineup_when_another_carries_the_station(self):
        with mock.patch.object(gracenote, "_get_json", return_value=ROWS[1:]):
            gracenote.fetch_numbers("http://dvr", "USA-OTHER")
        other = dict(self.cfg["lineups"][0], id="other", number_lineup="USA-OTHER")
        self.cfg["lineups"].extend([other, dict(other, id="off", enabled=False), dict(other, id="broken"),
                                    dict(other, id="unlistable")])
        numbered = output.numbered
        listed = output.listed_channels

        def number(cfg, lid, stations):
            if lid in ("broken", "unlistable"):
                raise ValueError("test numbering failure")
            return numbered(cfg, lid, stations)

        def listing(cfg, lid):
            if lid == "unlistable":
                raise ValueError("test listing failure")
            return listed(cfg, lid)

        with mock.patch.object(output, "numbered", side_effect=number), \
                mock.patch.object(output, "listed_channels", side_effect=listing), \
                mock.patch.object(lineupview, "_numbering_failed", set()), self.assertLogs(lineupview.log):
            view = lineupview.build(self.cfg, {}, None)
        self.assertEqual([r["lineup"] for r in view["rows"] if r["channel"] == 3], ["main"])
        self.assertEqual(view["not_sent"], {"2": "tv_only"})
        self.assertEqual([lu["id"] for lu in view["lineups"] if lu.get("numbering_failed")],
                         ["broken", "unlistable"])
        self.assertEqual(view["tv_only_by_lineup"], {"main": [2], "other": [2, 3], "broken": [2, 3]})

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
