"""app.livetv.LiveSyncer: the generic push syncer for Jellyfin/Emby live TV (plan Task 3)."""

import copy
import os
import shutil
import tempfile
import unittest

from app import jellyfin as jfmod
from app import livetv


class FakeConnector:
    """Records provision/remove calls; optionally raises JellyfinError("boom")."""

    def __init__(self, fail=False, fail_remove=False):
        self.calls = []
        self.fail = fail
        self.fail_remove = fail_remove
        self.block_present = False

    def provision(self, lineup_id):
        self.calls.append(("provision", lineup_id))
        if self.fail:
            raise jfmod.JellyfinError("boom", 502)
        self.block_present = True
        return {"created": True, "tuner_id": "t1", "guide_id": "g1", "name": "coax Main",
                "url": "http://coax:7780/livetv/%s.m3u" % lineup_id,
                "xmltv_url": "http://coax:7780/livetv/%s.xml" % lineup_id, "programmes_at": None}

    def remove(self, lineup_id):
        self.calls.append(("remove", lineup_id))
        if self.fail_remove:
            raise jfmod.JellyfinError("boom-remove", 502)
        return {"removed_tuner": True, "removed_guide": True, "cleared": True}

    def provisions(self):
        return [c for c in self.calls if c[0] == "provision"]

    def removes(self):
        return [c for c in self.calls if c[0] == "remove"]


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.listeners = []
        self.path = os.path.join(tempfile.mkdtemp(), "config.json")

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


if __name__ == "__main__":
    unittest.main()
