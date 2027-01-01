"""app.livetv.LiveSyncer: the generic push syncer for Jellyfin/Emby live TV (plan Task 3)."""

import copy
import errno
import json
import os
import shutil
import tempfile
import time
import unittest

from app import jellyfin as jfmod
from app import livetv


class FakeConnector:
    """Records provision/remove calls; optionally raises JellyfinError("boom")."""

    def __init__(self, fail=False, fail_remove=False, cfg=None, dest="jellyfin"):
        self.calls = []
        self.fail = fail
        self.fail_remove = fail_remove
        self.block_present = False
        self.cfg = cfg
        self.dest = dest

    def provision(self, lineup_id):
        self.calls.append(("provision", lineup_id))
        if self.fail:
            raise jfmod.JellyfinError("boom", 502)
        self.block_present = True
        return {"created": True, "tuner_id": "t1", "guide_id": "g1", "name": "coax Main",
                "url": "http://coax:7780/livetv/%s.m3u" % lineup_id,
                "xmltv_url": "http://coax:7780/livetv/%s.xml" % lineup_id, "programmes_at": None}

    def remove(self, lineup_id, expected_block=None):
        self.calls.append(("remove", lineup_id))
        if self.fail_remove:
            raise jfmod.JellyfinError("boom-remove", 502)
        if self.cfg is not None:      # like the real connector: clear the lineup's block on success
            for lu in self.cfg.get("lineups") or []:
                if lu.get("id") == lineup_id:
                    lu.pop(self.dest, None)
        return {"removed_tuner": True, "removed_guide": True, "cleared": True}

    def provisions(self):
        return [c for c in self.calls if c[0] == "provision"]

    def removes(self):
        return [c for c in self.calls if c[0] == "remove"]


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.discovery_generation = 0  # These fixtures never change remote discovery.
        self.listeners = []
        self.data_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.data_dir, "config.json")

    def get(self):
        return self.cfg

    def update(self, mutate):
        old = copy.deepcopy(self.cfg)
        mutate(self.cfg)
        for listener in self.listeners:
            listener(old, self.cfg)


def make_cfg():
    return {
        "server": {"base_url": "http://coax:7780"},
        "recorder": {"root": ""},
        "channels_dvr": {"url": "", "enabled": True},
        "jellyfin": {"enabled": True, "live_enabled": True, "url": "http://jf:8096", "api_key": "k"},
        "emby": {"enabled": True, "live_enabled": True, "url": "http://em:8096", "api_key": "k"},
        "channels": [
            {"id": 1, "uuid": "u1", "name": "One", "number": "1", "enabled": True,
             "streams": [{"provider": "p1", "stream_id": "1"}]},
            {"id": 2, "uuid": "u2", "name": "Two", "number": "2", "enabled": True,
             "streams": [{"provider": "p1", "stream_id": "2"}]},
        ],
        "providers": [{"id": "p1", "name": "P1", "type": "m3u", "enabled": True}],
        "lineups": [
            {"id": "main", "name": "Main", "channels": [1], "jellyfin": {}, "emby": {}},
            {"id": "kids", "name": "Kids", "channels": [2], "jellyfin": {}},
        ],
        "xmltv_sources": [],
    }


class LiveSyncerTest(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()
        self.store = Store(self.cfg)
        self.fake = FakeConnector()
        self.refreshes = []
        self.syncer = livetv.LiveSyncer(
            self.store, "jellyfin", self.fake, start=False,
            xmltv_refresh=lambda cfg: self.refreshes.append(cfg),
            snapshot_func=None)

    def tearDown(self):
        shutil.rmtree(os.path.dirname(self.store.path), ignore_errors=True)

    def test_first_sight_remembers_without_provisioning(self):
        self.syncer.sync_all()
        # main+kids were baselined at construction (_mark_all): unchanged -> no calls at all
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.refreshes, [])

    def test_config_change_during_guide_rebuild_stays_owed(self):
        # A save landing while the pass rebuilds the guide leaves that guide built from
        # the pre-edit config: the lineup stays owed (next pass rebuilds + reprovisions)
        # instead of recording the new snapshot as applied over a stale guide.
        orig_refresh = self.syncer.xmltv_refresh

        def refresh(cfg):
            result = orig_refresh(cfg)
            self.cfg["channels"][0]["name"] = "Three"   # save lands during the rebuild
            return result

        self.syncer.xmltv_refresh = refresh
        # Production ConfigStore.get() returns a copy: the pass's cfg is a snapshot, so a
        # mid-refresh save diverges from it (the fake store returns the live dict).
        self.store.get = lambda: copy.deepcopy(self.cfg)
        self.cfg["channels"][0]["name"] = "Two"   # the change that triggers this pass
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertIn("main", self.syncer._owed)
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main"), ("provision", "main")])
        self.assertNotIn("main", self.syncer._owed)

    def test_save_reverting_during_provision_stays_owed(self):
        # A->B->A during provisioning: the connector read B (applied it remotely), then
        # the config reverted to the applied snapshot A before settle compared anything.
        # Snapshot compares all read A, so only the meaningful-save generation tells —
        # the lineup must stay owed and reprovision once from A.
        store = self.store

        class FlippingConnector(FakeConnector):
            def __init__(self):
                super().__init__()
                self.flipped = False

            def provision(self, lineup_id):
                if not self.flipped:
                    self.flipped = True
                    store.update(lambda cfg: cfg["channels"][0].update(name="Three-B"))
                    store.update(lambda cfg: cfg["channels"][0].update(name="Two"))
                return super().provision(lineup_id)

        fake = FlippingConnector()
        syncer = livetv.LiveSyncer(store, "jellyfin", fake, start=False,
                                   xmltv_refresh=lambda cfg: self.refreshes.append(cfg)).register()
        store.update(lambda cfg: cfg["channels"][0].update(name="Two"))   # the triggering change
        syncer.sync_all()
        self.assertEqual(fake.provisions(), [("provision", "main")])
        self.assertIn("main", syncer._owed)
        syncer.sync_all()
        self.assertEqual(len(fake.provisions()), 2)
        self.assertNotIn("main", syncer._owed)

    def test_queue_returns_while_a_pass_holds_the_lock(self):
        # queue() must not wait behind a provisioning pass holding the operation lock
        # across remote calls: the marking runs under the separate state lock, so it
        # returns at once with the owed intent already persisted (a restart keeps it),
        # and the pass that wakes provisions the lineup.
        import threading as _threading
        import time as _time

        held = _threading.Event()
        release = _threading.Event()

        def holder():
            with self.syncer.lock:
                held.set()
                release.wait(10)

        t = _threading.Thread(target=holder, daemon=True)
        t.start()
        self.assertTrue(held.wait(5))
        started = _time.monotonic()
        try:
            self.syncer.queue("main")
            self.assertLess(_time.monotonic() - started, 5)
            self.assertIn("main", self.syncer._owed)   # landed synchronously, lock held or not
        finally:
            release.set()
            t.join(5)
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])

    def test_baseline_diff_provisions_once_and_refreshes_once(self):
        self.cfg["channels"][0]["name"] = "One HD"     # row hash changes for main only
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertEqual(len(self.refreshes), 1)
        result = self.syncer.last_result("main")
        self.assertTrue(result["ok"])
        self.assertTrue(result["created"])

    def test_unchanged_snapshot_no_calls(self):
        self.cfg["channels"][0]["name"] = "One HD"
        self.syncer.sync_all()
        self.fake.calls.clear()
        self.refreshes.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.refreshes, [])

    def test_force_sync_now_provisions_despite_unchanged(self):
        result = self.syncer.sync_now("main")
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertTrue(result["ok"])

    def test_failure_marks_owed_and_tick_retries(self):
        self.fake.fail = True
        self.syncer.sync_now("main")
        self.assertFalse(self.syncer.last_result("main")["ok"])
        self.assertIn("boom", self.syncer.last_result("main")["error"])
        self.fake.fail = False
        self.fake.calls.clear()
        self.syncer.sync_all(tick=True)      # owed retry even though the snapshot never changed
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertTrue(self.syncer.last_result("main")["ok"])

    def test_gate_off_pauses_without_removes(self):
        self.cfg["jellyfin"]["live_enabled"] = False
        self.cfg["channels"][0]["name"] = "Changed While Off"
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls, [])
        self.cfg["jellyfin"]["live_enabled"] = True
        self.syncer.sync_all()               # the pending change pushes now
        self.assertEqual(self.fake.provisions(), [("provision", "main")])

    def test_lineup_deleted_calls_remove_best_effort(self):
        self.cfg["lineups"] = [l for l in self.cfg["lineups"] if l["id"] != "kids"]
        self.syncer.sync_all()
        self.assertEqual(self.fake.removes(), [("remove", "kids")])
        self.assertNotIn("kids", self.syncer.baseline)

    def test_failed_cleanup_of_a_deleted_lineup_is_retried(self):
        self.fake.fail_remove = True
        self.cfg["lineups"] = [l for l in self.cfg["lineups"] if l["id"] != "kids"]
        with self.assertLogs("coax.livetv", level="WARNING"):
            self.syncer.sync_all()
        self.assertEqual(self.fake.removes(), [("remove", "kids")])
        self.assertIn("kids", self.syncer._gone)       # still owed, not forgotten
        self.fake.fail_remove = False
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.removes(), [("remove", "kids")])
        self.assertNotIn("kids", self.syncer._gone)

    def test_failed_cleanup_survives_a_restart(self):
        self.fake.fail_remove = True
        self.cfg["lineups"] = [l for l in self.cfg["lineups"] if l["id"] != "kids"]
        with self.assertLogs("coax.livetv", level="WARNING"):
            self.syncer.sync_all()
        restored = FakeConnector()
        second = livetv.LiveSyncer(self.store, "jellyfin", restored, start=False,
                                   xmltv_refresh=lambda cfg: None)
        second.sync_all()
        self.assertEqual(restored.removes(), [("remove", "kids")])
        self.assertNotIn("kids", second._gone)

    def test_failed_refresh_keeps_every_affected_lineup_owed(self):
        def boom(cfg):
            raise OSError(errno.ENOSPC, "private detail", "/private/path")
        self.syncer.xmltv_refresh = boom
        self.cfg["channels"][0]["name"] = "One HD"
        self.cfg["channels"][1]["name"] = "Two HD"
        with self.assertLogs("coax.livetv", level="WARNING") as logs:
            self.syncer.sync_all()
        self.assertIn(os.strerror(errno.ENOSPC), str(logs.output))
        self.assertIn("app.livetv._sync:", str(logs.output))
        self.assertNotIn("private", str(logs.output))
        self.assertEqual(self.fake.provisions(), [("provision", "main"), ("provision", "kids")])
        self.assertEqual(self.syncer._owed, {"main", "kids"})   # provisioned, guide still stale
        self.syncer.xmltv_refresh = lambda cfg: self.refreshes.append(cfg)
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main"), ("provision", "kids")])
        self.assertEqual(self.syncer._owed, set())

    def test_mid_flight_base_url_change_is_left_for_the_next_pass(self):
        orig = self.fake.provision

        def provision(lineup_id):
            answer = orig(lineup_id)
            self.cfg["server"]["base_url"] = "http://new:7780"     # arrives during the remote write
            return answer

        self.fake.provision = provision
        self.cfg["channels"][0]["name"] = "One HD"
        self.syncer.sync_all()       # main is applied with the old URL; kids (unchanged until now) sees the new one
        self.assertEqual(self.fake.provisions(), [("provision", "main"), ("provision", "kids")])
        self.assertEqual(self.syncer.baseline["main"]["base_url"], "http://coax:7780")  # what was applied
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])  # the new URL is pushed
        self.assertEqual(self.syncer.baseline["main"]["base_url"], "http://new:7780")

    def test_add_marks_only_the_inputs_it_applied(self):
        orig = self.fake.provision

        def provision(lineup_id):
            answer = orig(lineup_id)
            self.cfg["server"]["base_url"] = "http://new:7780"
            return answer

        self.fake.provision = provision
        self.syncer.add("main")
        self.assertEqual(self.syncer.baseline["main"]["base_url"], "http://coax:7780")
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertIn(("provision", "main"), self.fake.provisions())

    def test_restart_with_a_changed_base_url_pushes_the_saved_lineup(self):
        self.syncer.mark_synced("main")                 # persisted as applied
        self.cfg["server"]["base_url"] = "http://new:7780"
        second_fake = FakeConnector()
        second = livetv.LiveSyncer(self.store, "jellyfin", second_fake, start=False,
                                   xmltv_refresh=lambda cfg: None)
        second.sync_all()
        self.assertEqual(second_fake.provisions(), [("provision", "main"), ("provision", "kids")])
        self.assertEqual(second.baseline["main"]["base_url"], "http://new:7780")

    def test_restart_retries_an_owed_lineup_whose_snapshot_did_not_change(self):
        self.fake.fail = True
        self.syncer.sync_now("main")                    # owed and persisted with the old snapshot
        second_fake = FakeConnector()
        second = livetv.LiveSyncer(self.store, "jellyfin", second_fake, start=False,
                                   xmltv_refresh=lambda cfg: None)
        second.sync_all()
        self.assertEqual(second_fake.provisions(), [("provision", "main")])
        self.assertNotIn("main", second._owed)

    def test_a_changed_destination_url_reprovisions(self):
        self.cfg["channels"][0]["name"] = "One HD"
        self.syncer.sync_all()
        self.fake.calls.clear()
        self.cfg["jellyfin"]["url"] = "http://jf2:8096"
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main"), ("provision", "kids")])
        self.assertEqual(self.syncer.baseline["main"]["dest_url"], "http://jf2:8096")

    def test_restart_after_a_destination_url_change_reprovisions(self):
        self.syncer.mark_synced("main")
        self.cfg["jellyfin"]["url"] = "http://jf2:8096"
        second_fake = FakeConnector()
        second = livetv.LiveSyncer(self.store, "jellyfin", second_fake, start=False,
                                   xmltv_refresh=lambda cfg: None)
        second.sync_all()
        self.assertEqual(second_fake.provisions(), [("provision", "main"), ("provision", "kids")])

    def test_sync_rechecks_the_opt_in_under_the_lock(self):
        cfg_before = copy.deepcopy(self.cfg)            # a pass captured this
        del self.cfg["lineups"][0]["jellyfin"]          # Remove while the pass waited
        self.assertIsNone(self.syncer._sync(cfg_before, "main"))
        self.assertEqual(self.fake.provisions(), [])

    def test_block_stripped_lineup_present_no_remove(self):
        del self.cfg["lineups"][1]["jellyfin"]     # kids opted out by stripping the block
        self.syncer.sync_all()
        self.assertEqual(self.fake.removes(), [])
        self.assertNotIn("kids", self.syncer.baseline)

    def test_add_failure_leaves_empty_baseline_for_retry(self):
        self.fake.fail = True
        # simulate the connector having written the block before failing (partial provision)
        def provision_writes_block(lineup_id):
            self.fake.block_present = True
            raise jfmod.JellyfinError("boom-mid", 502)
        self.fake.provision = provision_writes_block
        self.cfg["lineups"][0].pop("jellyfin", None)
        self.syncer.baseline.pop("main", None)
        self.cfg["lineups"][0]["jellyfin"] = {}     # the failed provision recorded its block
        with self.assertRaises(jfmod.JellyfinError):
            self.syncer.add("main")
        self.assertEqual(self.syncer.baseline.get("main"), {})

    def test_logo_group_or_uuid_change_provisions(self):
        # M1: the snapshot covers logo/group/uuid, not only id/number/name.
        for field, value in (("logo", "http://img/one.png"), ("group", "News"), ("uuid", "u1-new")):
            self.cfg["channels"][0][field] = value
            self.fake.calls.clear()
            self.syncer.sync_all()
            self.assertEqual(self.fake.provisions(), [("provision", "main")], field)

    def test_station_id_change_provisions(self):
        # M1 residual: the tvc-guide-stationid the livetv M3U carries belongs in the snapshot
        # hash, so a station-only change re-provisions even though id/number/name are unchanged.
        self.cfg["channels"][0]["guide"] = {"mode": "gracenote", "station_id": "11111"}
        self.syncer.sync_all()          # consume the guide addition itself
        self.fake.calls.clear()
        self.cfg["channels"][0]["guide"]["station_id"] = "22222"
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])

    def test_summary_reports_opted_lineups_while_gate_off(self):
        # M2: gate only controls `enabled`; opted ids are still reported.
        self.cfg["jellyfin"]["live_enabled"] = False
        summary = self.syncer.summary()
        self.assertFalse(summary["enabled"])
        self.assertEqual(summary["lineups"], ["main", "kids"])
        self.assertEqual(summary["served"], ["main", "kids"])

    def test_add_failure_any_marks_owed_and_retries_without_change(self):
        # M8: add() failure with an existing baseline still retries on the next pass.
        self.fake.fail = True
        with self.assertRaises(jfmod.JellyfinError):
            self.syncer.add("main")
        self.assertIn("main", self.syncer._owed)
        self.fake.fail = False
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertNotIn("main", self.syncer._owed)

    def test_add_refresh_failure_logs_owed_and_still_provisions(self):
        # M8 umbrella: xmltv_refresh raising inside add() must not escape untracked (owed
        # stayed empty and the next pass forgot the lineup). Mirror _sync: log and continue
        # to provision, but keep the lineup owed so the next pass retries whole.
        def boom(cfg):
            raise RuntimeError("refresh boom")
        self.syncer.xmltv_refresh = boom
        with self.assertLogs("coax.livetv", level="WARNING") as logs:
            answer = self.syncer.add("main")
        self.assertIn("RuntimeError", str(logs.output))
        self.assertNotIn("refresh boom", str(logs.output))
        self.assertIn("app.livetv._add_locked:", str(logs.output))
        self.assertTrue(answer["created"])
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertIn("main", self.syncer._owed)
        # Refresh healthy again: the owed retry provisions once more and clears the debt.
        self.syncer.xmltv_refresh = lambda cfg: self.refreshes.append(cfg)
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertNotIn("main", self.syncer._owed)

    def test_summary_shape_no_http(self):
        summary = self.syncer.summary()
        self.assertTrue(summary["enabled"])
        self.assertEqual(summary["lineups"], ["main", "kids"])
        self.assertEqual(summary["served"], ["main", "kids"])
        self.assertEqual(summary["error"], "")
        self.assertFalse(summary["syncing"])

    def test_register_and_request_wake(self):
        self.syncer.register()
        self.assertIn(self.syncer.on_change, self.store.listeners)
        self.syncer.request()      # must not raise; due is set in the past-ish debounce window

    def test_connector_bookkeeping_writes_do_not_retrigger_an_owed_lineup(self):
        # The fable-review loop: a failed guide refresh leaves the lineup owed; the
        # connector's own _live_save writes (dest block stamps) notify the syncer, and
        # each wake re-provisioned at debounce pace forever. Bookkeeping-only saves must
        # not wake a pass; a real input change (a channel rename) still does.
        store = self.store

        class WritingConnector(FakeConnector):
            def provision(self, lineup_id):
                answer = super().provision(lineup_id)

                def stamp(cfg):
                    for lu in cfg.get("lineups") or []:
                        if lu.get("id") == lineup_id:
                            lu["jellyfin"] = {"tuner_id": "t1", "guide_id": "g1",
                                              "dest_url": "http://jf:8096", "added_at": "2026-12-15T00:00:00Z"}
                store.update(stamp)   # the real connector's config write, listener included
                return answer

        connector = WritingConnector()
        refreshes = []
        syncer = livetv.LiveSyncer(
            store, "jellyfin", connector, debounce=0.03, tick_seconds=3600, start=True,
            xmltv_refresh=lambda cfg: (refreshes.append(1),
                                       {"lineups": {"main": {"ok": False, "error": "provider unavailable"}}})[1])
        syncer.register()
        try:
            syncer.queue("main")
            deadline = time.monotonic() + 5
            while not connector.provisions() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(connector.provisions()), 1)
            time.sleep(0.4)   # many debounce intervals: the loop would have re-provisioned repeatedly
            self.assertEqual(len(connector.provisions()), 1)
            self.assertEqual(len(refreshes), 1)
            # A genuine input change wakes the worker and retries the owed lineup at once.
            store.update(lambda cfg: cfg["channels"][0].update({"name": "Three"}))
            deadline = time.monotonic() + 5
            while len(connector.provisions()) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(connector.provisions()), 2)
            self.assertEqual(len(refreshes), 2)
        finally:
            syncer.stop()
            syncer.thread.join(10)


class LiveRestartTest(unittest.TestCase):
    """F-A/F-B/F-C/F-D: the persisted-snapshot findings. Each test fails on the code
    before the fix: the tuple stamp never survived JSON, a refresh *summary* that
    reported the lineup not rebuilt was ignored (only exceptions counted), a
    corrupt state file was taken as a first sight (nothing re-provisioned), and a
    gone lineup id reappearing in the config was silently trusted. Plus D1/D2/D7:
    the per-pass refresh verdict made per lineup, corrupt seeding while the gate
    is off (persisted, consumed once), wrong-shape state read as corrupt, and the
    summary lookup's str(id) fallback."""

    def setUp(self):
        self.cfg = make_cfg()
        self.store = Store(self.cfg)
        self.fake = FakeConnector()
        self.refreshes = []
        self.syncer = livetv.LiveSyncer(
            self.store, "jellyfin", self.fake, start=False,
            xmltv_refresh=lambda cfg: self.refreshes.append(cfg),
            snapshot_func=None)

    def tearDown(self):
        shutil.rmtree(os.path.dirname(self.store.path), ignore_errors=True)

    def _state_path(self):
        return os.path.join(self.store.data_dir, "cache", "livetv-jellyfin.json")

    def test_stamp_survives_a_restart_without_reprovisioning(self):
        # F-A: stamp() must return a list so the snapshot compares equal after a
        # JSON round-trip through the persisted state file.
        from app import guide as guidepkg
        from app.guide import livetv as livetvdocs
        cache = os.path.join(self.store.data_dir, "cache")
        os.makedirs(cache, exist_ok=True)
        old = guidepkg.CACHE_DIR
        guidepkg.CACHE_DIR = cache
        try:
            path = livetvdocs.prog_path("main")
            with open(path, "w") as f:
                f.write("x" * 10)
            first = livetv._live_snapshot(self.cfg, "main", "jellyfin")
            self.assertIsInstance(first["xml"], list)      # JSON-stable, not a tuple
            self.syncer.mark_synced("main")                # persisted as applied
        finally:
            guidepkg.CACHE_DIR = old
        # A restart: the second syncer loads the JSON state; the stamp must match.
        guidepkg.CACHE_DIR = cache
        try:
            second_fake = FakeConnector()
            second = livetv.LiveSyncer(self.store, "jellyfin", second_fake, start=False,
                                        xmltv_refresh=lambda cfg: None)
            second.sync_all()
        finally:
            guidepkg.CACHE_DIR = old
        self.assertEqual(second_fake.provisions(), [])

    def test_summary_failure_keeps_lineup_owed(self):
        # F-B: xmltv.refresh leaves any existing guide unchanged and reports the lineup ok=False
        # in its summary instead of raising; _sync must keep the lineup owed.
        def failing(cfg):
            self.refreshes.append(cfg)
            return {"providers": {}, "lineups": {"main": {"ok": False, "error": "no space"}},
                    "finished_at": ""}
        self.syncer.xmltv_refresh = failing
        self.cfg["channels"][0]["name"] = "One HD"
        with self.assertLogs("coax.livetv", level="WARNING") as logs:
            self.syncer.sync_all()
        self.assertIn("main failed: no space", str(logs.output))
        self.assertNotIn("previous guide", str(logs.output))
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertIn("main", self.syncer._owed)
        # Healthy refresh again: the owed retry provisions whole and clears the debt.
        self.syncer.xmltv_refresh = lambda cfg: {"lineups": {"main": {"ok": True}}, "finished_at": ""}
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertNotIn("main", self.syncer._owed)

    def test_add_summary_failure_keeps_lineup_owed(self):
        # F-B in add(): a summary reporting this lineup not rebuilt keeps it owed.
        self.syncer.xmltv_refresh = lambda cfg: {
            "lineups": {"main": {"ok": False, "error": "no space"}}, "finished_at": ""}
        with self.assertLogs("coax.livetv", level="WARNING") as logs:
            answer = self.syncer.add("main")
        self.assertTrue(answer["created"])
        self.assertIn("main failed: no space", str(logs.output))
        self.assertNotIn("previous guide", str(logs.output))
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertIn("main", self.syncer._owed)
        self.syncer.xmltv_refresh = lambda cfg: {"lineups": {"main": {"ok": True}}, "finished_at": ""}
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertNotIn("main", self.syncer._owed)

    def test_corrupt_state_seeds_every_opted_lineup_owed(self):
        # F-C: an unreadable state file must not be taken as a first sight.
        path = self._state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("{not json")
        second_fake = FakeConnector()
        second = livetv.LiveSyncer(self.store, "jellyfin", second_fake, start=False,
                                   xmltv_refresh=lambda cfg: None)
        # D2: the corrupt flag is consumed by the seeding (and the debt persisted), so
        # it does not re-seed on every restart.
        self.assertFalse(second._state_corrupt)
        self.assertEqual(second._owed, {"main", "kids"})
        second.sync_all()
        self.assertEqual(sorted(second_fake.provisions()),
                         [("provision", "kids"), ("provision", "main")])
        self.assertEqual(second._owed, set())

    def test_missing_state_is_a_first_sight_not_owed(self):
        # F-C control: no state file at all is a genuine first sight (no provisions).
        self.assertFalse(self.syncer._state_corrupt)
        self.assertEqual(self.syncer._owed, set())

    def test_empty_state_with_applied_expected_seeds_nothing(self):
        # F-C leaving case: a state file that parses but holds no applied snapshots
        # (written by a run that died before its first persist) is a first sight.
        path = self._state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"version": 1, "dest_url": "http://jf:8096", "applied": {},
                       "owed": [], "gone": []}, f)
        second_fake = FakeConnector()
        second = livetv.LiveSyncer(self.store, "jellyfin", second_fake, start=False,
                                    xmltv_refresh=lambda cfg: None)
        self.assertFalse(second._state_corrupt)
        second.sync_all()
        self.assertEqual(second_fake.provisions(), [])

    def test_summary_failure_is_per_lineup_not_per_pass(self):
        # D1: the refresh runs once per pass, but the verdict is per lineup. The pass
        # provisions main (rebuilt) and kids (summary says not rebuilt): only kids
        # stays owed, and only kids is retried next pass.
        attempts = []

        def verdict(cfg):
            attempts.append(cfg)
            return {"lineups": {"main": {"ok": True}, "kids": {"ok": False, "error": "kept"}},
                    "finished_at": ""}

        self.syncer.xmltv_refresh = verdict
        self.cfg["channels"][0]["name"] = "One HD"
        self.cfg["channels"][1]["name"] = "Two HD"
        with self.assertLogs("coax.livetv", level="WARNING"):
            self.syncer.sync_all()
        self.assertEqual(len(attempts), 1)                      # once per pass, not per lineup
        self.assertEqual(self.fake.provisions(), [("provision", "main"), ("provision", "kids")])
        self.assertEqual(self.syncer._owed, {"kids"})
        # Symmetric case in ONE pass: main (the triggering lineup) fails, so it must not
        # drag kids (which the same summary reports rebuilt, and which had just cleared
        # its debt above would be re-dirtied if the verdict were still shared).
        self.syncer.xmltv_refresh = lambda cfg: {
            "lineups": {"main": {"ok": False, "error": "kept"}, "kids": {"ok": True}},
            "finished_at": ""}
        self.fake.calls.clear()
        self.syncer.sync_all()                                  # only kids was owed, and it is reported rebuilt
        self.assertEqual(self.fake.provisions(), [("provision", "kids")])
        # kids provisioned under a summary reporting kids ok -> debt cleared.
        self.assertNotIn("kids", self.syncer._owed)
        # Both changed, main failed: main owed, kids cleared - independently.
        self.cfg["channels"][0]["name"] = "One HD2"
        self.cfg["channels"][1]["name"] = "Two HD2"
        self.syncer.xmltv_refresh = lambda cfg: {
            "lineups": {"main": {"ok": False, "error": "kept"}, "kids": {"ok": True}},
            "finished_at": ""}
        self.fake.calls.clear()
        with self.assertLogs("coax.livetv", level="WARNING"):
            self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main"), ("provision", "kids")])
        self.assertEqual(self.syncer._owed, {"main"})
        # Healthy summary: only the owed lineup is retried, and clears.
        self.syncer.xmltv_refresh = lambda cfg: {
            "lineups": {"main": {"ok": True}, "kids": {"ok": True}}, "finished_at": ""}
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertEqual(self.syncer._owed, set())

    def test_exception_refresh_fails_every_lineup_it_provisioned(self):
        # D1: a raised refresh rebuilt nobody, so every lineup provisioned under it
        # stays owed (not cleansed by the first lineup's verdict being shared).
        def boom(cfg):
            raise RuntimeError("refresh boom")

        self.syncer.xmltv_refresh = boom
        self.cfg["channels"][0]["name"] = "One HD"
        self.cfg["channels"][1]["name"] = "Two HD"
        with self.assertLogs("coax.livetv", level="WARNING") as logs:
            self.syncer.sync_all()
        self.assertIn("RuntimeError", str(logs.output))
        self.assertNotIn("refresh boom", str(logs.output))
        self.assertEqual(self.syncer._owed, {"main", "kids"})
        self.syncer.xmltv_refresh = lambda cfg: {
            "lineups": {"main": {"ok": True}, "kids": {"ok": True}}, "finished_at": ""}
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main"), ("provision", "kids")])
        self.assertEqual(self.syncer._owed, set())

    def test_summary_lookup_falls_back_to_the_string_key(self):
        # D7: xmltv keys its summary by str(lineup_id); an id held as an int in config
        # must still find its row.
        summary = {"lineups": {"7": {"ok": False, "error": "kept"}}}
        self.assertTrue(livetv._xmltv_summary_failed(summary, 7))
        self.assertEqual(livetv._summary_entry(summary, 7), {"ok": False, "error": "kept"})
        self.assertFalse(livetv._xmltv_summary_failed({"lineups": {"7": {"ok": True}}}, 7))
        self.assertFalse(livetv._xmltv_summary_failed(None, 7))
        self.assertFalse(livetv._xmltv_summary_failed({"lineups": {}}, 7))

    def test_corrupt_state_seeds_owed_while_gate_off_and_gate_on_provisions(self):
        # D2: seeding must not wait for the gate. A corrupt state file with live off
        # still seeds every opted lineup owed (and persists it), and a later gate-on
        # pass provisions them.
        self.cfg["jellyfin"]["live_enabled"] = False
        path = self._state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("{not json")
        gate_off_fake = FakeConnector()
        second = livetv.LiveSyncer(self.store, "jellyfin", gate_off_fake, start=False,
                                   xmltv_refresh=lambda cfg: None)
        self.assertEqual(second._owed, {"main", "kids"})
        self.assertFalse(second._state_corrupt)                 # consumed at seeding
        second.sync_all()                                       # gate off: pause, debt kept
        self.assertEqual(gate_off_fake.calls, [])
        self.assertEqual(second._owed, {"main", "kids"})
        with open(path) as f:
            saved = json.load(f)                                # the debt was persisted
        self.assertEqual(sorted(saved["owed"]), ["kids", "main"])
        # A restart while still gate-off re-reads the persisted debt (no re-seed needed,
        # and the flag is gone because the file is valid now).
        third_fake = FakeConnector()
        third = livetv.LiveSyncer(self.store, "jellyfin", third_fake, start=False,
                                  xmltv_refresh=lambda cfg: None)
        self.assertFalse(third._state_corrupt)
        self.assertEqual(third._owed, {"main", "kids"})
        # Gate on: the seeded lineups provision and clear.
        self.cfg["jellyfin"]["live_enabled"] = True
        third.sync_all()
        self.assertEqual(sorted(third_fake.provisions()),
                         [("provision", "kids"), ("provision", "main")])
        self.assertEqual(third._owed, set())

    def test_corrupt_consumed_flag_not_reseeded_every_restart(self):
        # D2: once seeding consumed the corrupt flag and persisted the debt, a fresh
        # syncer over the (now valid) file must not re-flag corrupt or double-seed.
        path = self._state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("{not json")
        second = livetv.LiveSyncer(self.store, "jellyfin", FakeConnector(), start=False,
                                   xmltv_refresh=lambda cfg: None)
        self.assertFalse(second._state_corrupt)
        self.assertEqual(second._owed, {"main", "kids"})
        third = livetv.LiveSyncer(self.store, "jellyfin", FakeConnector(), start=False,
                                  xmltv_refresh=lambda cfg: None)
        self.assertFalse(third._state_corrupt)
        self.assertEqual(third._owed, {"main", "kids"})

    def test_wrong_shape_state_counts_corrupt_but_missing_keys_do_not(self):
        # D2: parseable JSON with a field of the wrong type is corrupt (nothing in it
        # can be trusted); a missing key keeps its old empty-reading meaning, and a
        # missing FILE is a genuine first sight.
        for payload in ({"applied": ["nope"]}, {"owed": {"main": True}}, {"gone": "kids"}):
            with self.subTest(payload=payload):
                path = self._state_path()
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    json.dump(payload, f)
                fake = FakeConnector()
                second = livetv.LiveSyncer(self.store, "jellyfin", fake, start=False,
                                            xmltv_refresh=lambda cfg: None)
                second.sync_all()
                self.assertEqual(sorted(fake.provisions()),
                                 [("provision", "kids"), ("provision", "main")])
                os.remove(path)
        # A parseable file with the keys simply absent: first sight, seeds nothing.
        path = self._state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"version": 1}, f)
        fake = FakeConnector()
        second = livetv.LiveSyncer(self.store, "jellyfin", fake, start=False,
                                   xmltv_refresh=lambda cfg: None)
        self.assertFalse(second._state_corrupt)
        second.sync_all()
        self.assertEqual(fake.provisions(), [])

    def test_gone_lineup_rewhen_reused_is_reprovisioned(self):
        # F-D: the lineup vanishes (remote cleanup owed, failing), then the same id
        # reappears opted in: the next pass must force-provision it, not trust the
        # stale baseline nor silently drop the gone marker.
        self.fake.fail_remove = True
        kids = self.cfg["lineups"][1]
        self.cfg["lineups"] = [l for l in self.cfg["lineups"] if l["id"] != "kids"]
        with self.assertLogs("coax.livetv", level="WARNING"):
            self.syncer.sync_all()
        self.assertIn("kids", self.syncer._gone)
        self.assertNotIn("kids", self.syncer.baseline)
        self.cfg["lineups"].append(kids)                  # the id comes back, opted in
        self.fake.fail_remove = False
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertNotIn("kids", self.syncer._gone)
        self.assertEqual(self.fake.provisions(), [("provision", "kids")])
        self.assertIn("kids", self.syncer.baseline)
        self.assertNotIn("kids", self.syncer._owed)

    def test_gone_lineup_recreated_without_opt_in_still_gets_cleaned_up(self):
        # The id comes back present but NOT opted in: its old remote tuner/guide must
        # still be removed (dropping the gone marker here would orphan them forever).
        self.fake.fail_remove = True
        kids = self.cfg["lineups"][1]
        self.cfg["lineups"] = [l for l in self.cfg["lineups"] if l["id"] != "kids"]
        with self.assertLogs("coax.livetv", level="WARNING"):
            self.syncer.sync_all()
        self.assertIn("kids", self.syncer._gone)
        recreated = {k: v for k, v in kids.items() if k != "jellyfin"}
        self.cfg["lineups"].append(recreated)
        self.fake.fail_remove = False
        self.fake.calls.clear()
        self.syncer.sync_all()
        self.assertNotIn("kids", self.syncer._gone)
        self.assertEqual(self.fake.removes(), [("remove", "kids")])
        self.assertEqual(self.fake.provisions(), [])


class LiveSnapshotProviderSortTest(unittest.TestCase):
    """_live_snapshot must order a provider-sorted lineup by the provider's own numbers, exactly as
    lineup_m3u does (server.with_provider_numbers): a provider renumbering then changes the snapshot
    hash, so the live tuners are re-provisioned instead of keeping the old order."""

    def setUp(self):
        from app.providers import catalog
        self.catalog = catalog
        self.tmp = tempfile.mkdtemp()
        self._data_dir = catalog.DATA_DIR
        catalog.DATA_DIR = self.tmp
        catalog._memo.pop("p1", None)

    def tearDown(self):
        self.catalog.DATA_DIR = self._data_dir
        self.catalog._memo.pop("p1", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_catalog(self, nums):
        path = self.catalog.cache_path("p1")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        streams = [{"stream_id": sid, "name": "Stream " + sid, "group": "G", "num": num}
                   for sid, num in nums.items()]
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"groups": ["G"], "streams": streams}, handle)
        self.catalog._memo.pop("p1", None)      # the file changed: do not serve the parsed copy

    def test_provider_renumber_changes_the_snapshot_and_equal_numbers_do_not(self):
        cfg = make_cfg()
        cfg["lineups"] = [{"id": "main", "name": "Main", "channels": [1, 2], "jellyfin": {},
                           "sort": "provider"}]
        self.write_catalog({"1": "10", "2": "20"})
        first = livetv._live_snapshot(cfg, "main")
        self.assertEqual(first, livetv._live_snapshot(cfg, "main"))     # unchanged: same snapshot
        self.assertFalse(any("_pnum" in ch for ch in cfg["channels"]))  # stored cfg never mutated
        self.write_catalog({"1": "300", "2": "20"})                     # channel 2 now sorts first
        self.assertNotEqual(first, livetv._live_snapshot(cfg, "main"))


class _EmptyBrowser:
    """No programmes anywhere: every channel falls back to the cached guide file (or its shell)."""

    def programmes(self, lineup_id, start, stop):
        return {}


class LiveLoopTest(unittest.TestCase):
    """L1: a pass must not churn on the programmes document its own refresh regenerates.

    The real snapshot (livetv._live_snapshot) stamps livetv-prog-<id>.xml; the refresh rewrites
    xmltv-<id>.xml, which is the programmes document's fallback source, so the document's cache
    key changes and it is regenerated between passes. Capturing the applied snapshot before
    that regen left the baseline with the pre-regen stamp, so every pass saw a change,
    refreshed again and provisioned again. The fake refresh below rewrites the guide file with
    identical bytes (what a real refresh does when nothing changed), the document is settled
    through the real prepare_lineups, and a second pass must provision nothing.
    """

    def setUp(self):
        import time as _time

        from app import guide as guidepkg
        from app.guide import livetv as livetvdocs

        self.cfg = make_cfg()
        self.store = Store(self.cfg)
        self.fake = FakeConnector()
        self.tmp = tempfile.mkdtemp()
        self.cache = os.path.join(self.tmp, "cache")
        os.makedirs(self.cache, exist_ok=True)
        self._old_cache_dir = guidepkg.CACHE_DIR
        guidepkg.CACHE_DIR = self.cache
        self.addCleanup(setattr, guidepkg, "CACHE_DIR", self._old_cache_dir)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        livetvdocs._reset_for_tests()
        self.addCleanup(livetvdocs._reset_for_tests)

        self.guide_path = os.path.join(self.cache, "xmltv-main.xml")
        self._guide_stamp = [_time.time()]

        def write_guide(content):
            """(Re)write the lineup guide with a stamp strictly newer than the last write, so the
            programmes document's fallback stamp changes even for byte-identical content."""
            with open(self.guide_path, "w", encoding="utf-8") as f:
                f.write(content)
            self._guide_stamp[0] += 2
            os.utime(self.guide_path, (self._guide_stamp[0], self._guide_stamp[0]))

        self._write_guide = write_guide
        write_guide('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax"></tv>\n')

        self.browser = _EmptyBrowser()
        self.settled = []
        self.refreshes = []

        def refresh(cfg):
            """Rewrites xmltv-main.xml with byte-identical content (a fresh mtime)."""
            self.refreshes.append(cfg)
            write_guide('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax"></tv>\n')
            return {"providers": {}, "lineups": {"main": {"ok": True}}, "finished_at": ""}

        def settle(cfg, lineup_id):
            """The prog_sync main wires: prepare_lineups for just this lineup."""
            self.settled.append(lineup_id)
            livetvdocs.prepare_lineups(cfg, self.browser, only={lineup_id})

        self.syncer = livetv.LiveSyncer(
            self.store, "jellyfin", self.fake, start=False,
            xmltv_refresh=refresh, prog_sync=settle)   # real _live_snapshot: snapshot_func=None

        # A real first sight matured: ensure() builds the programmes document and records its key.
        self.assertIsNotNone(livetvdocs.ensure("main", self.cfg, self.browser))
        # Focus the loop on one lineup: kids is baselined by _mark_all and never changes.
        self.prog_path = livetvdocs.prog_path("main")

    def test_second_pass_provisions_nothing_after_the_refresh_regen(self):
        # Pass 1: a row change provisions main; its refresh rewrites the guide (new mtime), the
        # document settles against it, and the baseline must carry the settled stamp.
        self.cfg["channels"][0]["name"] = "One HD"
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertEqual(self.settled, ["main"])
        settled_stamp = self.syncer.baseline["main"]["xml"]
        self.assertEqual(settled_stamp, livetv._live_snapshot(self.cfg, "main", "jellyfin")["xml"])

        # Passes 2 and 3 (what the 300 s tick + the Timer's prepare would do between them):
        # the refresh makes a real, changed guide, the document settles against it *between*
        # passes, and neither provisioning nor another refresh may happen.
        self.fake.calls.clear()
        self.refreshes.clear()
        self.settled.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.refreshes, [])
        self.assertEqual(self.syncer.baseline["main"]["xml"], settled_stamp)

        import time as _clock

        _fmt = "%Y%m%d%H%M%S +0000"   # inside the generation window (now-24h .. horizon) at any run date
        _start = _clock.strftime(_fmt, _clock.gmtime(_clock.time() + 3600))
        _stop = _clock.strftime(_fmt, _clock.gmtime(_clock.time() + 7200))
        self._write_guide('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax">'
                          '<programme channel="coax-1" start="%s" '
                          'stop="%s"><title>Later Show</title></programme></tv>\n' % (_start, _stop))
        from app.guide import livetv as livetvdocs
        livetvdocs.prepare_lineups(self.cfg, self.browser)   # the Timer settles between passes
        self.syncer.sync_all()
        # The guide really changed, so the document differs from what pass 1 applied — but a
        # guide-only change provisions nothing: dests pull the guide from coax's live URL, so
        # the new stamp is absorbed into the baseline with no refresh and no dest writes.
        self.assertEqual(self.fake.provisions(), [])
        self.assertEqual(self.refreshes, [])
        self.assertEqual(self.syncer.baseline["main"]["xml"],
                         livetv._live_snapshot(self.cfg, "main", "jellyfin")["xml"])
        self.fake.calls.clear()
        self.refreshes.clear()
        self.syncer.sync_all()
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.refreshes, [])

    def test_add_also_settles_before_capturing_applied(self):
        self.cfg["channels"][0]["name"] = "One HD"
        self.syncer.add("main")
        self.assertEqual(self.settled, ["main"])
        self.assertEqual(self.syncer.baseline["main"]["xml"],
                         livetv._live_snapshot(self.cfg, "main", "jellyfin")["xml"])
        self.fake.calls.clear()
        self.refreshes.clear()
        self.syncer.sync_all()
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.refreshes, [])

    def test_settle_generates_for_a_lineup_never_requested(self):
        """First provision (and any lineup after a restart): no request has ensure()'d the lineup,
        so _requested is empty — the settle must still generate the document, or the dest's first
        fetch does it and the stamp change provisions a second time."""
        from app.guide import livetv as livetvdocs

        livetvdocs._reset_for_tests()
        if os.path.exists(self.prog_path):
            os.unlink(self.prog_path)
        livetvdocs.prepare_lineups(self.cfg, self.browser, only={"main"})
        self.assertTrue(os.path.exists(self.prog_path))

    def test_identical_regeneration_keeps_the_file_in_place(self):
        """A regeneration whose bytes are already on disk must not replace the file: its mtime is
        the live syncer's snapshot stamp, and bumping it churns a refresh and a provisioning out
        of a change that changed nothing (mirrors xmltv _Writer.finish for the guide)."""
        from app.guide import livetv as livetvdocs

        now = 1700000000.0
        path = livetvdocs.generate("main", self.cfg, self.browser, now=now)
        self.assertEqual(path, self.prog_path)
        stamp = os.stat(path).st_mtime_ns
        self.assertEqual(livetvdocs.generate("main", self.cfg, self.browser, now=now), path)
        self.assertEqual(os.stat(path).st_mtime_ns, stamp)

    def test_without_a_settler_guide_churn_is_absorbed_without_provisioning(self):
        """Control: with no prog_sync the baseline stamp may lag a regeneration between
        passes — but the snapshot no longer keys provisioning on the programmes stamp at
        all (dests pull the guide live), so guide churn alone provisions nothing, settler
        or not. The settler still keeps the served document fresh ahead of a real change."""
        from app.guide import livetv as livetvdocs

        plain = livetv.LiveSyncer(self.store, "jellyfin", self.fake, start=False,
                                  xmltv_refresh=lambda cfg: None, prog_sync=None)
        self.cfg["channels"][0]["name"] = "One HD"
        plain.sync_all()
        provisions = list(self.fake.provisions())
        self.assertEqual(provisions, [("provision", "main")])
        # A guide rewrite (fresh mtime) regenerates the document on the next settle and
        # bumps its stamp; the following pass absorbs the stamp silently instead of
        # refreshing every provider XMLTV and re-provisioning the dest.
        self._write_guide('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax"></tv>\n')
        livetvdocs.prepare_lineups(self.cfg, self.browser)
        plain.sync_all()
        self.assertEqual(self.fake.provisions(), provisions)
        self.fake.calls.clear()
        plain.sync_all()
        self.assertEqual(self.fake.calls, [])


class LiveRoutesTest(unittest.TestCase):
    """HTTP routes for Jellyfin live (plan Task 4), over a real server like test_server_api's harness."""

    def setUp(self):
        import http.client
        import json as _json
        import threading as _threading

        from app import livetv as livetvmod
        from app import server as servermod

        self._http_client = http.client
        self._json = _json
        self.cfg = make_cfg()
        # overlapping channels between main and kids for the overlap warning: kids also carries channel 1
        self.cfg["lineups"][1]["channels"] = [2, 1]
        self.store = Store(self.cfg)
        self.fake = FakeConnector(cfg=self.cfg)
        self.syncer = livetvmod.LiveSyncer(self.store, "jellyfin", self.fake, start=False,
                                           xmltv_refresh=lambda cfg: None,
                                           snapshot_func=lambda cfg, lid: {"rows": lid})
        from app.server import RingLogHandler
        self.app = servermod.App(self.store, None, RingLogHandler(50))
        self.app.jellyfin = self.fake
        self.app.jellyfin_live = self.syncer
        self.httpd = servermod.make_server(self.app, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = _threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.store.data_dir, ignore_errors=True)

    def request(self, method, path, body=None):
        conn = self._http_client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = self._json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, (self._json.loads(raw) if raw else None)

    def test_status_shape_and_overlap(self):
        status, body = self.request("GET", "/api/lineups/main/jellyfin")
        self.assertEqual(status, 200)
        self.assertEqual(body["dest"], "jellyfin")
        self.assertEqual(body["overlap"], [1])          # channel 1 is also in kids (jellyfin-opted)
        self.assertTrue(body["live_enabled"])
        self.assertTrue(body["dest_url_set"])
        self.assertTrue(body["base_url_set"])

    def test_add_writes_block_and_echoes_overlap(self):
        # P6: the add route is async now -- it queues and answers at once (see
        # LiveAddDeleteAsyncRoutesTest at the end of this file for the queued
        # contract); the provision itself happens in the background pass. The
        # route must also write the opt-in block: background passes only see
        # opted-in lineups, so queueing a block-less lineup alone would never
        # provision it. Strip the fixture's block to pin that.
        self.store.update(lambda c: c["lineups"][0].pop("jellyfin", None))
        self.assertNotIn("jellyfin", self.cfg["lineups"][0])
        status, body = self.request("POST", "/api/lineups/main/jellyfin", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["overlap"], [1])
        self.assertTrue(body["queued"])
        self.assertIn("jellyfin", self.cfg["lineups"][0])
        self.syncer.sync_all()
        self.assertEqual(self.fake.provisions(), [("provision", "main")])

    def test_add_gate_off_400(self):
        self.cfg["jellyfin"]["live_enabled"] = False
        status, _body = self.request("POST", "/api/lineups/main/jellyfin", {})
        # syncer.add still provisions via the connector, whose own guard (real connector) would 400;
        # the FakeConnector has no guard, so the route-level gate is what must answer here.
        self.assertEqual(status, 400)

    def test_sync_failure_502(self):
        self.fake.fail = True
        status, body = self.request("POST", "/api/lineups/main/jellyfin/sync", {})
        self.assertEqual(status, 502)
        self.assertIn("boom", str(body))

    def test_remove_clears_and_forgets(self):
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "t1", "guide_id": "g1"}
        status, body = self.request("POST", "/api/lineups/main/jellyfin/remove", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.fake.removes(), [("remove", "main")])
        self.assertNotIn("main", self.syncer.baseline)
        status, _body = self.request("POST", "/api/lineups/main/jellyfin/remove", {})
        self.assertEqual(status, 400)          # nothing recorded any more (fake has no state id either)

    def test_remove_serializes_with_the_syncer_lock_but_delete_defers(self):
        held = []
        orig = self.fake.remove

        def probe(lineup_id):
            # Called on the request's thread: RLock._is_owned() tells that this thread holds it.
            held.append(self.syncer.lock._is_owned())
            return orig(lineup_id)

        self.fake.remove = probe
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "t1", "guide_id": "g1"}
        status, _body = self.request("POST", "/api/lineups/main/jellyfin/remove", {})
        self.assertEqual(status, 200)
        self.assertEqual(held, [True])             # Remove still removes under the sync lock
        # P7: DELETE no longer calls connector.remove at all: it writes the config,
        # seeds the syncer's _gone and returns; the sweep removes later (probed in
        # LiveAddDeleteAsyncRoutesTest below).
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "t1"}
        status, body = self.request("DELETE", "/api/lineups/main")
        self.assertEqual((status, body), (200, {"deleted": "main"}))
        self.assertEqual(held, [True])             # no remove ran during the delete
        self.assertIn("main", self.syncer._gone)   # deferred cleanup is seeded

    def test_global_live_sync(self):
        status, body = self.request("POST", "/api/jellyfin/live/sync", {})
        self.assertEqual((status, body), (200, {"requested": True}))

    def test_lazy_syncer_sync_all_actually_runs(self):
        """M6-lazy: with no syncer from main (app.jellyfin_live is None), the first route call must
        create a started, registered syncer, so "Sync live now" runs a pass (provisions the changed
        lineup) instead of only requesting into the void."""
        import time as _time
        from unittest import mock as _mock

        from app import livetv as livetvmod
        self.app.jellyfin_live = None
        syncer = None
        try:
            with _mock.patch.object(livetvmod, "_default_xmltv_refresh", lambda cfg: None):
                status, _body = self.request("GET", "/api/lineups/main/jellyfin")
                self.assertEqual(status, 200)
                syncer = self.app.jellyfin_live
                self.assertIsNotNone(syncer)
                self.assertIsNotNone(syncer.thread)
                self.cfg["channels"][0]["name"] = "One HD"     # channel 1 is in main and in kids (overlap)
                status, body = self.request("POST", "/api/jellyfin/live/sync", {})
                self.assertEqual((status, body), (200, {"requested": True}))
                for _ in range(100):
                    if len(self.fake.provisions()) >= 2:
                        break
                    _time.sleep(0.05)
                self.assertEqual(self.fake.provisions(), [("provision", "main"), ("provision", "kids")])
        finally:
            if syncer is not None:
                syncer.stop()

    def test_unknown_lineup_404(self):
        status, _body = self.request("GET", "/api/lineups/nope/jellyfin")
        self.assertEqual(status, 404)

    def test_delete_lineup_with_raising_connector_still_deletes(self):
        # P7: the delete never calls the connector, so a raising remove cannot
        # block it; the deferred sweep retries later (see the async suite below).
        self.fake.fail_remove = True
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "t1", "guide_id": "g1"}
        status, body = self.request("DELETE", "/api/lineups/main")
        self.assertEqual((status, body), (200, {"deleted": "main"}))
        self.assertEqual([l["id"] for l in self.cfg["lineups"]], ["kids"])


# ---------------------------------------------------------------------------
# P4/P6/P7 (PR62 fix pass): live-status gate, async add, deferred delete.
# Distinct classes appended at the end of this file so they sit apart from any
# other edits to the suites above.

class _StatusProbeConnector(FakeConnector):
    """FakeConnector that also counts live_status() calls (and can stall them)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.status_calls = []
        self.status_gate = None      # when set, live_status blocks until it is set

    def live_status(self, lineup_id):
        self.status_calls.append(lineup_id)
        if self.status_gate is not None:
            self.status_gate.wait(10)
        entry = {}
        if self.cfg is not None:
            lu = next((l for l in self.cfg.get("lineups") or [] if l.get("id") == lineup_id), None)
            entry = dict(((lu or {}).get("jellyfin") or {}))
        return {"in_server": bool(entry.get("tuner_id")), "tuner_id": entry.get("tuner_id", ""),
                "guide_id": entry.get("guide_id", ""),
                "programmes_at": None, "shadowed": False, "error": ""}


class LiveStatusGateRoutesTest(unittest.TestCase):
    """P4: _live_status only calls connector.live_status when the dest gate is on AND
    (the lineup has a dest block OR recorded tuner/guide ids); otherwise it answers
    the local queued/off shape with no remote GET."""

    def setUp(self):
        import http.client
        import json as _json
        import threading as _threading

        from app import livetv as livetvmod
        from app import server as servermod

        self._http_client = http.client
        self._json = _json
        self.cfg = make_cfg()
        self.cfg["lineups"] = [
            {"id": "plain", "name": "Plain", "channels": [1]},
            {"id": "blocked", "name": "Blocked", "channels": [1], "jellyfin": {}},
            {"id": "recorded", "name": "Recorded", "channels": [2],
             "jellyfin": {"tuner_id": "t1", "guide_id": "g1"}},
        ]
        self.store = Store(self.cfg)
        self.fake = _StatusProbeConnector(cfg=self.cfg)
        self.syncer = livetvmod.LiveSyncer(self.store, "jellyfin", self.fake, start=False,
                                           xmltv_refresh=lambda cfg: None,
                                           snapshot_func=lambda cfg, lid: {"rows": lid})
        from app.server import RingLogHandler
        self.app = servermod.App(self.store, None, RingLogHandler(50))
        self.app.jellyfin = self.fake
        self.app.jellyfin_live = self.syncer
        self.httpd = servermod.make_server(self.app, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = _threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.store.data_dir, ignore_errors=True)

    def request(self, method, path, body=None):
        conn = self._http_client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = self._json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, (self._json.loads(raw) if raw else None)

    def test_gate_off_never_calls_remote_status(self):
        self.cfg["jellyfin"]["live_enabled"] = False
        for lineup_id in ("plain", "blocked", "recorded"):
            status, body = self.request("GET", "/api/lineups/%s/jellyfin" % lineup_id)
            self.assertEqual(status, 200, lineup_id)
            self.assertFalse(body["live_enabled"])
            self.assertFalse(body["in_server"])
            self.assertEqual(body["tuner_id"], "")
            self.assertEqual(body["guide_id"], "")
        self.assertEqual(self.fake.status_calls, [])

    def test_gate_on_without_block_or_recorded_ids_stays_local(self):
        status, body = self.request("GET", "/api/lineups/plain/jellyfin")
        self.assertEqual(status, 200)
        self.assertFalse(body["in_server"])
        self.assertEqual(body["tuner_id"], "")
        self.assertEqual(self.fake.status_calls, [])

    def test_gate_on_with_block_or_recorded_ids_calls_remote_status(self):
        status, body = self.request("GET", "/api/lineups/blocked/jellyfin")
        self.assertEqual(status, 200)
        status, body = self.request("GET", "/api/lineups/recorded/jellyfin")
        self.assertEqual(status, 200)
        self.assertTrue(body["in_server"])
        self.assertEqual(body["tuner_id"], "t1")
        self.assertEqual(sorted(self.fake.status_calls), ["blocked", "recorded"])


class LiveAddDeleteAsyncRoutesTest(unittest.TestCase):
    """P6/P7: POST /api/lineups/<id>/jellyfin queues and returns at once (provisioning
    happens in the background pass); DELETE writes the config, seeds _gone and returns
    at once even while the connector's remove would block or fail."""

    def setUp(self):
        import http.client
        import json as _json
        import threading as _threading

        from app import livetv as livetvmod
        from app import server as servermod

        self._http_client = http.client
        self._json = _json
        self.cfg = make_cfg()
        self.cfg["lineups"][1]["channels"] = [2, 1]     # overlap (channel 1 also in main)
        self.store = Store(self.cfg)
        self.fake = FakeConnector(cfg=self.cfg)
        self.syncer = livetvmod.LiveSyncer(self.store, "jellyfin", self.fake, start=False,
                                           xmltv_refresh=lambda cfg: None,
                                           snapshot_func=lambda cfg, lid: {"rows": lid})
        from app.server import RingLogHandler
        self.app = servermod.App(self.store, None, RingLogHandler(50))
        self.app.jellyfin = self.fake
        self.app.jellyfin_live = self.syncer
        self.httpd = servermod.make_server(self.app, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = _threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.store.data_dir, ignore_errors=True)

    def request(self, method, path, body=None, timeout=10):
        conn = self._http_client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        data = self._json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, (self._json.loads(raw) if raw else None)

    def test_add_without_a_dest_key_refuses_before_opting_in(self):
        # No API key: Add refuses 400 before writing the opt-in block — background
        # provisioning could only fail NO_KEY and retry owed forever.
        def unopt(c):
            for lu in c["lineups"]:
                if lu["id"] == "main":
                    lu.pop("jellyfin", None)

        self.store.update(unopt)
        self.cfg["jellyfin"]["api_key"] = ""
        self.fake.access_token = lambda settings: ""
        status, _body = self.request("POST", "/api/lineups/main/jellyfin", {})
        self.assertEqual(status, 400)
        lineup = next(l for l in self.store.get()["lineups"] if l["id"] == "main")
        self.assertNotIn("jellyfin", lineup)

    def test_add_returns_queued_fast_and_provisions_on_sync_all(self):
        import threading as _threading
        import time as _time

        provision_started = _threading.Event()
        provision_release = _threading.Event()
        orig = self.fake.provision

        def blocking_provision(lineup_id):
            provision_started.set()
            provision_release.wait(10)     # a slow dest: the POST must not wait for this
            return orig(lineup_id)

        self.fake.provision = blocking_provision
        started = _time.monotonic()
        try:
            status, body = self.request("POST", "/api/lineups/main/jellyfin", {}, timeout=5)
            elapsed = _time.monotonic() - started
        finally:
            provision_release.set()
        self.assertEqual(status, 200)
        self.assertEqual(body, {"queued": True, "overlap": [1]})
        self.assertLess(elapsed, 5)
        self.assertEqual(self.fake.provisions(), [])          # nothing provisioned inline
        self.assertIn("main", self.syncer._owed)              # queued as owed
        self.syncer.sync_all()                                # the background pass provisions
        self.assertEqual(self.fake.provisions(), [("provision", "main")])
        self.assertNotIn("main", self.syncer._owed)

    def test_add_unknown_lineup_404_and_gate_off_still_400(self):
        status, _body = self.request("POST", "/api/lineups/nope/jellyfin", {})
        self.assertEqual(status, 404)
        self.cfg["jellyfin"]["live_enabled"] = False
        status, _body = self.request("POST", "/api/lineups/main/jellyfin", {})
        self.assertEqual(status, 400)
        self.assertEqual(self.fake.provisions(), [])

    def test_delete_returns_promptly_with_blocked_remove_and_sweep_removes(self):
        import threading as _threading
        import time as _time

        remove_started = _threading.Event()
        remove_release = _threading.Event()
        orig = self.fake.remove

        def blocking_remove(lineup_id, expected_block=None):
            remove_started.set()
            remove_release.wait(10)        # a slow dest: the DELETE must not wait for this
            return orig(lineup_id, expected_block=expected_block)

        self.fake.remove = blocking_remove
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "t1", "guide_id": "g1"}
        started = _time.monotonic()
        try:
            status, body = self.request("DELETE", "/api/lineups/main", timeout=5)
            elapsed = _time.monotonic() - started
        finally:
            remove_release.set()
        self.assertEqual((status, body), (200, {"deleted": "main"}))
        self.assertLess(elapsed, 5)
        self.assertEqual(self.fake.removes(), [])              # remove never ran inline
        self.assertEqual([l["id"] for l in self.cfg["lineups"]], ["kids"])
        self.assertIn("main", self.syncer._gone)               # seeded for the sweep
        self.assertNotIn("main", self.syncer.baseline)
        self.syncer.sync_all()                                 # the sweep removes later
        self.assertEqual(self.fake.removes(), [("remove", "main")])
        self.assertNotIn("main", self.syncer._gone)

    def test_delete_with_syncer_lock_held_elsewhere_still_returns(self):
        # A pass provisioning holds syncer.lock across its remote calls; DELETE must not
        # wait behind it: the config deletion lands, the answer returns at once, and
        # the _gone seeding (state lock only) is already durable when it returns.
        self.cfg["lineups"][0]["jellyfin"] = {"tuner_id": "t1"}
        with self.syncer.lock:
            status, body = self.request("DELETE", "/api/lineups/main", timeout=5)
            self.assertEqual((status, body), (200, {"deleted": "main"}))
            self.assertEqual([l["id"] for l in self.cfg["lineups"]], ["kids"])
            self.assertIn("main", self.syncer._gone)   # seeded synchronously, lock held or not


if __name__ == "__main__":
    unittest.main()
