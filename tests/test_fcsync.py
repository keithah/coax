"""FastChannels sync: coax turns FC channels on as its channels use them, and off when they stop (only its own)."""

import json
import os
import shutil
import tempfile
import time
import unittest

from app import config as configmod
from app import fcsync
from app.providers import catalog, fastchannels, net
from tests.test_providers_support import FakeProvider, fixture_bytes
from tests.test_server_api import ApiTestCase

JSON = {"Content-Type": "application/json"}
AETV, COOKING, LOCAL = "2709", "2728", "1848"   # A&E is on in FC, the other two are off


def channel(cid, *refs, enabled=True):
    return {"id": cid, "name": "Ch %d" % cid, "enabled": enabled,
            "streams": [dict({"provider": p, "stream_id": s}, **extra) for p, s, extra in refs]}


class DesiredTests(unittest.TestCase):
    def test_desired(self):
        cfg = {"channels": [
            channel(1, ("p9", COOKING, {}), ("p1", "55", {})),
            channel(2, ("p9", AETV, {"disabled": True})),
            channel(3, ("p9", LOCAL, {}), enabled=False),   # switched off (an auto-added channel): not used
        ]}
        self.assertEqual(fcsync.desired(cfg, "p9"), {COOKING})
        self.assertEqual(fcsync.desired(cfg, "p1"), {"55"})
        self.assertEqual(fcsync.desired({"channels": []}, "p9"), set())

    def test_auto_added_switched_off_channel_is_not_desired(self):
        auto = dict(channel(4, ("p9", LOCAL, {})), enabled=False, auto_added=True)
        self.assertEqual(fcsync.desired({"channels": [auto]}, "p9"), set())


class PlanTests(unittest.TestCase):
    def test_desired_and_off_is_turned_on_and_owned(self):
        self.assertEqual(fcsync.plan({"1"}, {"1": False}, set()),
                         {"enable": {"1"}, "disable": set(), "owned": {"1"}})

    def test_desired_and_on_by_hand_is_left_alone(self):
        self.assertEqual(fcsync.plan({"1"}, {"1": True}, set()),
                         {"enable": set(), "disable": set(), "owned": set()})

    def test_owned_and_not_desired_is_turned_off(self):
        self.assertEqual(fcsync.plan(set(), {"1": True}, {"1"}),
                         {"enable": set(), "disable": {"1"}, "owned": set()})
        # Already off in FC: nothing to send, but coax no longer owns it.
        self.assertEqual(fcsync.plan(set(), {"1": False}, {"1"}),
                         {"enable": set(), "disable": set(), "owned": set()})

    def test_owned_desired_but_turned_off_in_fc_is_turned_on_again(self):
        self.assertEqual(fcsync.plan({"1"}, {"1": False}, {"1"}),
                         {"enable": {"1"}, "disable": set(), "owned": {"1"}})

    def test_hand_enabled_never_disabled(self):
        first = fcsync.plan({"1"}, {"1": True}, set())
        second = fcsync.plan(set(), {"1": True}, first["owned"])
        self.assertEqual(second["disable"], set())
        self.assertEqual(second["owned"], set())

    def test_unknown_to_fc_is_never_sent(self):
        self.assertEqual(fcsync.plan({"1"}, {}, set()), {"enable": set(), "disable": set(), "owned": set()})
        # Owned but missing from FC's listing for a moment: nothing is sent, and coax keeps owning it, used or not.
        self.assertEqual(fcsync.plan({"1"}, {}, {"1"}), {"enable": set(), "disable": set(), "owned": {"1"}})
        self.assertEqual(fcsync.plan(set(), {}, {"1"}), {"enable": set(), "disable": set(), "owned": {"1"}})

    def test_ownership_survives_a_listing_that_briefly_omits_it(self):
        owned = fcsync.plan({"1"}, {"1": False}, set())["owned"]          # turned on by coax
        owned = fcsync.plan({"1"}, {}, owned)["owned"]                    # FC's listing misses it once
        owned = fcsync.plan(set(), {}, owned)["owned"]                    # no longer used while still missing
        steps = fcsync.plan(set(), {"1": True}, owned)                    # back in the listing: turned off
        self.assertEqual(steps, {"enable": set(), "disable": {"1"}, "owned": set()})


    def test_drm_without_a_bridge_is_never_turned_on(self):
        # FastChannels has no bridge for it: turning it on plays nothing, and FC turns it off again at its next audit.
        self.assertEqual(fcsync.plan({"1"}, {"1": False}, set(), drm={"1"}),
                         {"enable": set(), "disable": set(), "owned": set()})
        # Owned from before it became DRM: still coax's, so it is turned off once a bridge brings it back unused.
        self.assertEqual(fcsync.plan({"1"}, {"1": False}, {"1"}, drm={"1"}),
                         {"enable": set(), "disable": set(), "owned": {"1"}})

class FcCase(unittest.TestCase):
    def setUp(self):
        self.fake = FakeProvider()
        self.tmp = tempfile.mkdtemp()
        self._data_dir = catalog.DATA_DIR
        catalog.DATA_DIR = self.tmp
        self._sleep = net.sleep
        net.sleep = lambda seconds: None
        self.provider = {"id": "p9", "type": "fastchannels", "server": self.fake.url + "/", "groups": [],
                         "lines": [{"id": "l1", "username": "", "password": "", "max_streams": 0}]}
        self.serve_pages()
        for fc_id in (AETV, COOKING, LOCAL):
            self.fake.json("/api/channels/%s/preview" % fc_id, "fc_preview_aetv.json")
            self.fake.set("/api/channels/%s" % fc_id, (200, JSON, b"{}"))

    def tearDown(self):
        catalog.DATA_DIR = self._data_dir
        net.sleep = self._sleep
        self.fake.close()
        shutil.rmtree(self.tmp)

    def serve_pages(self):
        self.fake.set("/api/channels", (200, JSON, fixture_bytes("fc_channels_p1.json")),
                      (200, JSON, fixture_bytes("fc_channels_p2.json")))

    def patches(self):
        return [r for r in self.fake.requests if r.get("method") == "PATCH"]


class ReconcileTests(FcCase):
    def cfg(self, *ids):
        return {"providers": [self.provider], "channels": [channel(i + 1, ("p9", s, {})) for i, s in enumerate(ids)]}

    def previews(self, fc_id=None):
        return [r for r in self.fake.requests if r["key"].endswith("/preview")
                and (fc_id is None or r["key"] == "/api/channels/%s/preview" % fc_id)]

    def bridged_pages(self, *ids):
        """FC's listing with these channels flagged requires_drm_bridge."""
        pages = [json.loads(fixture_bytes(p)) for p in ("fc_channels_p1.json", "fc_channels_p2.json")]
        for page in pages:
            for ch in page["channels"]:
                if str(ch["id"]) in ids:
                    ch.update({"requires_drm_bridge": True})
        self.fake.set("/api/channels", *[(200, JSON, json.dumps(p).encode()) for p in pages])

    def bridged_provider(self, *ids):
        """A provider whose DRM bridge plays these FC ids (as a catalog read leaves fastchannels._bridged)."""
        provider = dict(self.provider, lines=list(self.provider.get("lines") or []) +
                        [{"id": "bridge", "server": "http://wvb.local:8765", "max_streams": 1}])
        urls = {i: "http://wvb.local:8765/fc/s/%s/playlist.m3u8" % i for i in ids}
        fastchannels._bridged["p9"] = fastchannels.BridgeRoutes(urls, {})
        self.addCleanup(fastchannels.forget_bridged, "p9")
        return provider

    def test_only_unused_vanished_previews_are_pruned_after_a_good_listing(self):
        cfg = self.cfg("gone")
        cfg["channels"][0]["enabled"] = False
        state = fastchannels.load_state("p9")
        state["resolved"] = {sid: {"xmltv_id": sid} for sid in ("gone", "old", AETV)}
        fastchannels.save_state("p9", state)
        self.fake.set("/api/channels", (200, JSON, b'{"channels":[]}'))
        fcsync.reconcile(self.provider, cfg)
        self.assertEqual(fastchannels.load_state("p9")["resolved"], state["resolved"])
        self.serve_pages()
        self.assertFalse(fcsync.reconcile(self.provider, self.cfg(), current=lambda: cfg)["error"])
        self.assertEqual(set(fastchannels.load_state("p9")["resolved"]), {"gone", AETV})

    def test_patches_and_records_owned(self):
        sync = fcsync.reconcile(self.provider, self.cfg(COOKING, AETV))
        self.assertEqual(self.patches(), [{"method": "PATCH", "key": "/api/channels/" + COOKING,
                                           "body": {"is_enabled": True}}])
        state = fastchannels.load_state("p9")
        self.assertEqual(state["owned"], [COOKING])   # A&E was on already: Keith's, not coax's
        self.assertEqual(sync["error"], "")
        self.assertEqual((sync["enabled"], sync["disabled"]), (1, 0))
        self.assertEqual(state["sync"], sync)

    def test_a_sync_of_a_server_the_provider_left_writes_nothing(self):
        from unittest import mock
        real = fastchannels.list_channels

        def moved_mid_sync(provider):
            channels = real(provider)
            with fastchannels.state_lock("p9"):               # what the server change does while the sync runs
                state = fastchannels.load_state("p9")
                state.update({"owned": [], "server": "http://fc2.local:5523"})
                fastchannels.save_state("p9", state)
                fastchannels.new_server("p9")
            return channels
        with mock.patch.object(fastchannels, "list_channels", side_effect=moved_mid_sync), \
                self.assertLogs("coax.fcsync", "INFO"):
            fcsync.reconcile(self.provider, self.cfg(COOKING))
        state = fastchannels.load_state("p9")
        self.assertEqual((state["owned"], state["server"]), ([], "http://fc2.local:5523"))   # not the old server's
        gen = fastchannels.resets("p9")                          # read before a config snapshot of the old server
        with fastchannels.state_lock("p9"):
            fastchannels.new_server("p9")
        with self.assertLogs("coax.fcsync", "INFO"):
            fcsync.reconcile(self.provider, self.cfg(COOKING), gen)
        self.assertEqual(fastchannels.load_state("p9")["server"], "http://fc2.local:5523")
        fcsync.reconcile(self.provider, self.cfg(COOKING))      # the next sync writes again
        self.assertEqual(fastchannels.load_state("p9")["server"], fastchannels.base(self.provider))

    def test_drm_without_a_bridge_is_not_turned_on(self):
        pages = [json.loads(fixture_bytes(p)) for p in ("fc_channels_p1.json", "fc_channels_p2.json")]
        for page in pages:
            for ch in page["channels"]:
                if str(ch["id"]) == COOKING:
                    ch.update({"is_active": False, "is_enabled": False, "disable_reason": "DRM:Widevine"})
        self.fake.set("/api/channels", *[(200, JSON, json.dumps(p).encode()) for p in pages])
        with self.assertLogs("coax.fcsync", "INFO") as logs:
            sync = fcsync.reconcile(self.provider, self.cfg(COOKING))
        self.assertEqual(self.patches(), [])
        self.assertEqual(fastchannels.load_state("p9")["owned"], [])
        self.assertEqual((sync["error"], sync["enabled"]), ("", 0))
        drm_lines = [line for line in logs.output if "only through a bridge" in line]
        self.assertEqual(len(drm_lines), 1)
        self.assertIn("(%s)" % COOKING, drm_lines[0])

    def test_what_fastchannels_refused_is_not_turned_on(self):
        """Rejected in FC's review, a duplicate, or found dead: FC's decision, which an enable would undo."""
        for change in ({"review_state": "rejected"}, {"is_duplicate": True},
                       {"is_active": False, "disable_reason": "Dead"}):
            pages = [json.loads(fixture_bytes(p)) for p in ("fc_channels_p1.json", "fc_channels_p2.json")]
            for page in pages:
                for ch in page["channels"]:
                    if str(ch["id"]) == COOKING:
                        ch.update(dict(change, is_enabled=False))
            self.fake.set("/api/channels", *[(200, JSON, json.dumps(p).encode()) for p in pages])
            sync = fcsync.reconcile(self.provider, self.cfg(COOKING))
            self.assertEqual((self.patches(), sync["error"], sync["enabled"]), ([], "", 0), change)
            self.assertEqual(fastchannels.load_state("p9")["owned"], [], change)

    def test_a_channel_coax_marked_drm_is_not_turned_on(self):
        pages = [json.loads(fixture_bytes(p)) for p in ("fc_channels_p1.json", "fc_channels_p2.json")]
        self.assertTrue(any(str(c["id"]) == COOKING and not c["is_enabled"] for pg in pages for c in pg["channels"]))
        fastchannels.mark_drm(self.provider, COOKING)
        with self.assertLogs("coax.fcsync", "INFO") as logs:
            sync = fcsync.reconcile(self.provider, self.cfg(COOKING))
        self.assertEqual(self.patches(), [])
        self.assertEqual((sync["error"], sync["enabled"]), ("", 0))
        self.assertFalse([line for line in logs.output if "only through a bridge" in line])
        self.assertTrue([line for line in logs.output if "coax found" in line and "(%s)" % COOKING in line])

    def test_drm_with_a_bridge_is_not_turned_on_either(self):
        # FastChannels plays it through its bridge (requires_drm_bridge); coax plays FC's plain route, never the bridge.
        pages = [json.loads(fixture_bytes(p)) for p in ("fc_channels_p1.json", "fc_channels_p2.json")]
        for page in pages:
            for ch in page["channels"]:
                if str(ch["id"]) == COOKING:
                    ch.update({"requires_drm_bridge": True, "is_enabled": False})
        self.fake.set("/api/channels", *[(200, JSON, json.dumps(p).encode()) for p in pages])
        sync = fcsync.reconcile(self.provider, self.cfg(COOKING))
        self.assertEqual(self.patches(), [])
        self.assertEqual((sync["error"], sync["enabled"]), ("", 0))

    def test_a_bridged_channel_fc_has_off_is_turned_on_for_the_bridge_to_list(self):
        # The bridge lists only channels FC has on: coax must not wait for the bridge to list it first.
        self.bridged_off(COOKING)
        sync = fcsync.reconcile(self.bridged_provider(), self.cfg(COOKING))
        self.assertEqual([(p["key"], p["body"]) for p in self.patches()],
                         [("/api/channels/" + COOKING, {"is_enabled": True})])
        self.assertEqual((sync["error"], sync["enabled"]), ("", 1))

    def test_a_bridged_channel_fc_turned_off_for_a_reason_stays_off(self):
        self.bridged_off(COOKING, disable_reason="NotAuthorized")
        sync = fcsync.reconcile(self.bridged_provider(), self.cfg(COOKING))
        self.assertEqual(self.patches(), [])
        self.assertEqual((sync["error"], sync["enabled"]), ("", 0))

    def test_a_channel_coax_marked_drm_is_turned_on_for_the_bridge_to_list(self):
        for reason, sent in ((None, 1), ("NotAuthorized", 0)):
            with self.subTest(reason=reason):
                self.bridged_off(COOKING, requires_drm_bridge=False, disable_reason=reason)
                fastchannels.mark_drm(self.provider, COOKING)
                before = len(self.patches())
                sync = fcsync.reconcile(self.bridged_provider(), self.cfg(COOKING))
                self.assertEqual((len(self.patches()) - before, sync["enabled"]), (sent, sent))

    def bridged_off(self, fc_id, **more):
        pages = [json.loads(fixture_bytes(p)) for p in ("fc_channels_p1.json", "fc_channels_p2.json")]
        for page in pages:
            for ch in page["channels"]:
                if str(ch["id"]) == fc_id:
                    ch.update(dict({"requires_drm_bridge": True, "is_enabled": False, "is_active": True}, **more))
        self.fake.set("/api/channels", *[(200, JSON, json.dumps(p).encode()) for p in pages])

    def test_drm_the_providers_bridge_plays_is_turned_on_and_resolved(self):
        pages = [json.loads(fixture_bytes(p)) for p in ("fc_channels_p1.json", "fc_channels_p2.json")]
        for page in pages:
            for ch in page["channels"]:
                if str(ch["id"]) == COOKING:
                    ch.update({"requires_drm_bridge": True, "is_enabled": False})
        self.fake.set("/api/channels", *[(200, JSON, json.dumps(p).encode()) for p in pages])
        provider = self.bridged_provider(COOKING)
        sync = fcsync.reconcile(provider, self.cfg(COOKING))
        self.assertEqual([(p["key"], p["body"]) for p in self.patches()],
                         [("/api/channels/" + COOKING, {"is_enabled": True})])
        self.assertEqual((sync["error"], sync["enabled"]), ("", 1))
        # The bridge still plays it, but reconcile now resolves it too, so the preview's captured fields (the DRM
        # capture in fastchannels.resolve) reach the state the catalog reads.
        resolved = fastchannels.load_state("p9")["resolved"]
        self.assertEqual(resolved[COOKING]["play_url"], "/play/aenetworks_tve/aetv.m3u8")
        self.assertEqual(len(self.previews(COOKING)), 1)

    def test_bridged_already_captured_is_not_refetched_and_a_legacy_entry_is_upgraded_once(self):
        self.bridged_pages(COOKING, LOCAL)
        provider = self.bridged_provider(COOKING, LOCAL)
        captured = {"play_url": "/play/cooking.m3u8", "xmltv_id": "src.cooking",
                    "preview_url": "/preview/cooking.m3u8", "license_url": "https://lic.example/cooking",
                    "captured_at": time.time()}
        fastchannels.save_state("p9", {"resolved": {
            COOKING: captured,
            LOCAL: {"play_url": "/old.m3u8", "xmltv_id": "x"}}})   # written before the capture existed
        sync = fcsync.reconcile(provider, self.cfg(COOKING, LOCAL))
        self.assertEqual(sync["error"], "")
        self.assertEqual(self.previews(COOKING), [])              # captured entry: no new preview fetch
        self.assertEqual(len(self.previews(LOCAL)), 1)            # legacy entry: resolved once to capture it
        resolved = fastchannels.load_state("p9")["resolved"]
        self.assertEqual(resolved[COOKING], captured)
        self.assertEqual(resolved[LOCAL]["play_url"], "/play/aenetworks_tve/aetv.m3u8")
        self.assertIn("preview_url", resolved[LOCAL])             # capture-aware now: left alone from here
        before = len(self.previews(LOCAL))
        fcsync.reconcile(provider, self.cfg(LOCAL))   # LOCAL alone: definitely listed this pass
        self.assertEqual(len(self.previews(LOCAL)), before)   # captured entry: no re-fetch

    def test_bridged_resolve_budget_bounds_one_pass_and_the_next_pass_carries_on(self):
        # No budget existed for resolves before bridged channels joined them: one pass resolves at most
        # BRIDGED_RESOLVE_PER_RUN bridged channels (each may add a manifest pairing read), never every one at once.
        ids = [str(9000 + i) for i in range(fcsync.BRIDGED_RESOLVE_PER_RUN + 5)]
        listing = {"channels": [{"id": int(i), "name": "Bridged " + i, "is_enabled": True,
                                 "requires_drm_bridge": True} for i in ids], "pages": 1}
        self.fake.set("/api/channels", (200, JSON, json.dumps(listing).encode()))
        for fc_id in ids:
            self.fake.json("/api/channels/%s/preview" % fc_id, "fc_preview_aetv.json")
        provider = self.bridged_provider(*ids)
        cfg = {"providers": [provider],
               "channels": [channel(i + 1, ("p9", s, {})) for i, s in enumerate(ids)]}
        sync = fcsync.reconcile(provider, cfg)
        self.assertEqual(sync["error"], "")
        self.assertEqual(len(self.previews()), fcsync.BRIDGED_RESOLVE_PER_RUN)
        self.assertEqual(sorted(fastchannels.load_state("p9")["resolved"]), sorted(ids)[:fcsync.BRIDGED_RESOLVE_PER_RUN])
        self.assertEqual(fastchannels.load_state("p9").get("capture_cursor"), fcsync.BRIDGED_RESOLVE_PER_RUN)
        self.fake.requests.clear()
        sync = fcsync.reconcile(provider, cfg)
        self.assertEqual(sync["error"], "")
        self.assertEqual(len(self.previews()), 5)                 # the rest, and the first batch not re-fetched
        self.assertEqual(sorted(fastchannels.load_state("p9")["resolved"]), sorted(ids))

    def test_transient_bridged_failures_do_not_starve_later_channels(self):
        # 25 channels whose preview fails transiently every pass must not spend the whole
        # per-pass budget forever: the budget rotates over the uncaptured channels, so the
        # ones sorted after them get attempts on a later pass.
        ids = [str(9000 + i) for i in range(fcsync.BRIDGED_RESOLVE_PER_RUN + 5)]
        listing = {"channels": [{"id": int(i), "name": "Bridged " + i, "is_enabled": True,
                                 "requires_drm_bridge": True} for i in ids], "pages": 1}
        self.fake.set("/api/channels", (200, JSON, json.dumps(listing).encode()))
        for fc_id in ids[:fcsync.BRIDGED_RESOLVE_PER_RUN]:
            self.fake.set("/api/channels/%s/preview" % fc_id, (500, {}, b"no"))
        for fc_id in ids[fcsync.BRIDGED_RESOLVE_PER_RUN:]:
            self.fake.json("/api/channels/%s/preview" % fc_id, "fc_preview_aetv.json")
        provider = self.bridged_provider(*ids)
        cfg = {"providers": [provider],
               "channels": [channel(i + 1, ("p9", s, {})) for i, s in enumerate(ids)]}
        fcsync.reconcile(provider, cfg)
        # Each failing preview fetch is retried by the transport, so count channels, not requests.
        self.assertEqual({r["key"] for r in self.previews()},
                         {"/api/channels/%s/preview" % i for i in ids[:fcsync.BRIDGED_RESOLVE_PER_RUN]})
        self.fake.requests.clear()
        fcsync.reconcile(provider, cfg)
        second = {r["key"] for r in self.previews()}
        for fc_id in ids[fcsync.BRIDGED_RESOLVE_PER_RUN:]:
            self.assertIn("/api/channels/%s/preview" % fc_id, second)   # reached at last
        resolved = fastchannels.load_state("p9")["resolved"]
        for fc_id in ids[fcsync.BRIDGED_RESOLVE_PER_RUN:]:
            self.assertIn(fc_id, resolved)

    def test_a_bridged_preview_failure_does_not_abort_the_pass(self):
        self.bridged_pages(LOCAL, COOKING)
        provider = self.bridged_provider(LOCAL, COOKING)
        self.fake.set("/api/channels/%s/preview" % LOCAL, (500, {}, b"no"))   # LOCAL sorts first
        sync = fcsync.reconcile(provider, self.cfg(LOCAL, COOKING))
        self.assertIn("12 News Beaumont TX", sync["error"])       # the failure is recorded, not raised
        resolved = fastchannels.load_state("p9")["resolved"]
        self.assertNotIn(LOCAL, resolved)
        self.assertIn(COOKING, resolved)                          # the channel after it still resolved
        self.assertEqual(sync["enabled"], 2)

    def test_bridged_pairing_failure_records_drm_unfetchable_and_no_type(self):
        self.bridged_pages(COOKING)
        provider = self.bridged_provider(COOKING)
        body = {"play_url": "/play/drm/x.m3u8", "preview_url": "/preview/drm/x.m3u8",
                "channel": {"source_name": "drm_src", "source_channel_id": "x1",
                            "requires_drm_bridge": True, "license_url": "https://lic.example/x"}}
        self.fake.set("/api/channels/%s/preview" % COOKING, (200, JSON, json.dumps(body).encode()))
        self.fake.set("/preview/drm/x.m3u8", (404, {}, b"not found"))
        sync = fcsync.reconcile(provider, self.cfg(COOKING))
        self.assertEqual(sync["error"], "")                       # pairing is resolve's record, not a sync failure
        entry = fastchannels.load_state("p9")["resolved"][COOKING]
        self.assertEqual(entry["license_url"], "https://lic.example/x")
        self.assertTrue(entry["drm_unfetchable"])
        self.assertNotIn("license_type", entry)                   # never fabricated from a failed pairing
        self.assertEqual(len([r for r in self.fake.requests if r["key"] == "/preview/drm/x.m3u8"]), 1)

    def test_bridged_transient_pairing_failure_is_retried_next_pass(self):
        # A transient pairing failure (retryable 5xx here) must not set drm_unfetchable and must leave the
        # entry uncaptured, so the next reconcile retries the resolve (bounded by BRIDGED_RESOLVE_PER_RUN)
        # instead of trusting the failure forever.
        self.bridged_pages(COOKING)
        provider = self.bridged_provider(COOKING)
        body = {"play_url": "/play/drm/x.m3u8", "preview_url": "/preview/drm/x.m3u8",
                "channel": {"source_name": "drm_src", "source_channel_id": "x1",
                            "requires_drm_bridge": True, "license_url": "https://lic.example/x"}}
        self.fake.set("/api/channels/%s/preview" % COOKING, (200, JSON, json.dumps(body).encode()))
        self.fake.set("/preview/drm/x.m3u8", (500, {}, b"boom"))   # transient: retryable status
        sync = fcsync.reconcile(provider, self.cfg(COOKING))
        self.assertEqual(sync["error"], "")                       # pairing is resolve's record, not a sync failure
        entry = fastchannels.load_state("p9")["resolved"][COOKING]
        self.assertNotIn("drm_unfetchable", entry)                # transient never sets the durable mark
        self.assertNotIn("license_url", entry)                    # uncaptured: next pass retries
        self.assertFalse(fcsync._captured(entry))
        self.assertEqual(entry["play_url"], "/play/drm/x.m3u8")   # the bridge still gets its play address
        # The source recovers: the very next pass retries the resolve and now captures the DRM fields.
        # (The fake serves /api/channels pages in order, so re-serve them for the second listing.)
        self.bridged_pages(COOKING)
        self.fake.set("/preview/drm/x.m3u8", (200, {}, b'#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="https://lic.example/x"\n#EXTINF:6,\n/seg/x.ts\n'))
        self.fake.requests.clear()
        sync = fcsync.reconcile(provider, self.cfg(COOKING))
        self.assertEqual(sync["error"], "")
        entry = fastchannels.load_state("p9")["resolved"][COOKING]
        self.assertEqual(entry["license_url"], "https://lic.example/x")
        self.assertNotIn("drm_unfetchable", entry)
        self.assertTrue(fcsync._captured(entry))
        self.assertEqual(len(self.previews(COOKING)), 1)          # retried exactly once on the next pass

    def test_failed_history_probe_expires_before_the_license(self):
        entry = {"preview_url": "/preview", "captured_at": 100, "rewind_retry_at": 3700}
        self.assertTrue(fcsync._captured(entry, now=3699))
        self.assertFalse(fcsync._captured(entry, now=3700))

    def test_fairplay_without_its_widevine_asked_for_is_uncaptured(self):
        entry = {"preview_url": "/x", "server_certificate_url": "/c", "captured_at": time.time()}
        self.assertFalse(fcsync._captured(entry))                  # from before both were kept
        self.assertFalse(fcsync._captured(dict(entry, widevine={}, widevine_at=time.time() - 2 * 86400)))   # a refusal can end
        self.assertTrue(fcsync._captured(dict(entry, widevine={"license_url": "/l"}, widevine_at=time.time() - 2 * 86400)))
        self.assertFalse(fcsync._captured(dict(entry, widevine={"license_url": "/l"}, widevine_at=time.time() - 8 * 86400)))
        self.assertTrue(fcsync._captured(dict(entry, widevine={}, widevine_at=time.time())))

    def test_bridged_definite_pairing_failure_stays_captured(self):
        # A definite 404 sets drm_unfetchable and the entry counts as captured: no later pass re-fetches it.
        self.bridged_pages(COOKING)
        provider = self.bridged_provider(COOKING)
        body = {"play_url": "/play/drm/x.m3u8", "preview_url": "/preview/drm/x.m3u8",
                "channel": {"source_name": "drm_src", "source_channel_id": "x1",
                            "requires_drm_bridge": True, "license_url": "https://lic.example/x"}}
        self.fake.set("/api/channels/%s/preview" % COOKING, (200, JSON, json.dumps(body).encode()))
        self.fake.set("/preview/drm/x.m3u8", (404, {}, b"not found"))
        fcsync.reconcile(provider, self.cfg(COOKING))
        entry = fastchannels.load_state("p9")["resolved"][COOKING]
        self.assertTrue(entry["drm_unfetchable"])
        self.assertTrue(fcsync._captured(entry))
        self.bridged_pages(COOKING)                                 # re-serve the listing for pass two
        self.fake.requests.clear()
        fcsync.reconcile(provider, self.cfg(COOKING))
        self.assertEqual(self.previews(COOKING), [])                # definite: never retried

    def test_turns_off_only_what_it_owns(self):
        fastchannels.save_state("p9", {"owned": [AETV]})
        sync = fcsync.reconcile(self.provider, self.cfg())
        self.assertEqual(self.patches(), [{"method": "PATCH", "key": "/api/channels/" + AETV,
                                           "body": {"is_enabled": False}}])
        self.assertEqual(fastchannels.load_state("p9")["owned"], [])
        self.assertEqual(sync["disabled"], 1)

    def test_hand_enabled_never_disabled(self):
        fcsync.reconcile(self.provider, self.cfg(AETV))
        self.serve_pages()
        fcsync.reconcile(self.provider, self.cfg())
        self.assertEqual(self.patches(), [])

    def test_owned_turned_off_in_fc_is_turned_on_with_a_warning(self):
        fastchannels.save_state("p9", {"owned": [COOKING]})
        with self.assertLogs("coax.fcsync", "WARNING") as logs:
            fcsync.reconcile(self.provider, self.cfg(COOKING))
        self.assertIn("Cooking Channel", "\n".join(logs.output))
        self.assertEqual([p["body"] for p in self.patches()], [{"is_enabled": True}])
        self.assertEqual(fastchannels.load_state("p9")["owned"], [COOKING])

    def test_fc_down_records_error(self):
        fastchannels.save_state("p9", {"owned": [LOCAL]})
        self.fake.set("/api/channels", (500, {}, b"boom"))
        sync = fcsync.reconcile(self.provider, self.cfg())
        self.assertTrue(sync["error"])
        state = fastchannels.load_state("p9")
        self.assertEqual(state["owned"], [LOCAL])
        self.assertEqual(state["sync"]["error"], sync["error"])
        self.assertEqual(self.patches(), [])

    def test_refused_patch_is_an_error_and_not_owned(self):
        self.fake.set("/api/channels/" + COOKING, (500, {}, b"no"))
        sync = fcsync.reconcile(self.provider, self.cfg(COOKING))
        self.assertIn("Cooking Channel", sync["error"])
        self.assertEqual(sync["enabled"], 0)
        self.assertEqual(fastchannels.load_state("p9")["owned"], [])

    def test_card_count_leaves_out_ids_fc_no_longer_lists(self):
        fastchannels.save_state("p9", {"owned": ["99999"]})       # FC dropped it; coax keeps it in case it returns
        sync = fcsync.reconcile(self.provider, self.cfg(COOKING, "99999"))
        self.assertEqual(fastchannels.load_state("p9")["owned"], [COOKING, "99999"])
        self.assertEqual(sync["owned"], 1)

    def test_in_use_written(self):
        fcsync.reconcile(self.provider, self.cfg(COOKING, AETV))
        self.assertEqual(sorted(fastchannels.load_state("p9")["in_use"]), [AETV, COOKING])

    def test_in_use_includes_switched_off_and_disabled(self):
        cfg = {"providers": [self.provider],
               "channels": [channel(1, ("p9", COOKING, {}), enabled=False), channel(2, ("p9", LOCAL, {"disabled": True}))]}
        fcsync.reconcile(self.provider, cfg)
        self.assertEqual(sorted(fastchannels.load_state("p9")["in_use"]), [LOCAL, COOKING])
        self.assertEqual(self.patches(), [])          # still nothing turned on for them

    def serve_session_key(self, fc_id, status=200):
        body = {"play_url": "/play/drm/x.m3u8", "preview_url": "/master.m3u8",
                "channel": {"source_name": "src", "source_channel_id": fc_id, "license_url": "/license"}}
        self.fake.set("/api/channels/%s/preview" % fc_id, (200, JSON, json.dumps(body).encode()))
        master = (b'#EXTM3U\n#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,AAAA",'
                  b'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"\n'
                  b'#EXT-X-STREAM-INF:BANDWIDTH=800000\n/media.m3u8\n')
        self.fake.set("/master.m3u8", (200, {}, master))
        self.fake.set("/media.m3u8", (status, {}, b"#EXTM3U\n" + b"#EXTINF:6,\nx.ts\n" * 120))

    def test_reconcile_rechecks_master_but_skips_recent_or_unavailable_variant(self):
        for status in (200, 404):
            with self.subTest(status=status):
                fastchannels.forget("p9")
                self.fake.requests.clear()
                self.serve_session_key(AETV, status)
                for _ in range(2):
                    self.serve_pages()
                    self.assertEqual(fcsync.reconcile(self.provider, self.cfg(AETV))["error"], "")
                keys = [r["key"] for r in self.fake.requests]
                self.assertEqual(keys.count("/master.m3u8"), 2)
                self.assertEqual(keys.count("/media.m3u8"), 1)
                entry = fastchannels.load_state("p9")["resolved"][AETV]
                self.assertEqual(entry.get("rewind_seconds"), 720 if status == 200 else None)

    def test_bridged_first_tune_leaves_variant_for_next_reconcile(self):
        self.bridged_pages(COOKING)
        provider = self.bridged_provider(COOKING)
        self.serve_session_key(COOKING)
        first = fastchannels.resolve(provider, COOKING, deadline=time.monotonic()+3)
        self.assertFalse(fcsync._captured(first))
        self.assertFalse(any(r["key"] == "/media.m3u8" for r in self.fake.requests))
        self.assertEqual(fcsync.reconcile(provider, self.cfg(COOKING))["error"], "")
        entry = fastchannels.load_state("p9")["resolved"][COOKING]
        self.assertEqual(entry["rewind_seconds"], 720)
        self.assertTrue(fcsync._captured(entry))

    def test_desired_are_resolved_again(self):
        fastchannels.save_state("p9", {"resolved": {AETV: {"play_url": "/old.m3u8", "xmltv_id": "x"}}})
        fcsync.reconcile(self.provider, self.cfg(AETV))
        self.assertEqual(fastchannels.load_state("p9")["resolved"][AETV]["play_url"],
                         "/play/aenetworks_tve/aetv.m3u8")


class SyncerTests(FcCase):
    def serve_pages(self):
        # The syncer lists FC more than once; a single page answers every time the same way.
        page = json.loads(fixture_bytes("fc_channels_p1.json"))
        page["pages"] = 1
        self.fake.set("/api/channels", (200, JSON, json.dumps(page).encode()))

    def setUp(self):
        super().setUp()
        self.store = configmod.ConfigStore(os.path.join(self.tmp, "config.json"))
        self.store.load()
        provider = dict(configmod.default_provider(), name="FC", **self.provider)
        self.store.update(lambda cfg: cfg["providers"].append(provider))
        self.syncer = None

    def tearDown(self):
        if self.syncer is not None:
            self.syncer.stop(timeout=10)
        super().tearDown()

    def add_channel(self, fc_id):
        def mutate(cfg):
            cfg["channels"].append(channel(len(cfg["channels"]) + 1, ("p9", fc_id, {})))
        started = time.monotonic()
        self.store.update(mutate)
        return time.monotonic() - started

    def wait_for(self, check, seconds=10):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.05)
        return False

    def test_save_never_waits_on_fc(self):
        self.fake.delays["/api/channels"] = 1.5    # FC hangs on every answer
        self.syncer = fcsync.FcSync(self.store, debounce=0).register()
        self.syncer.start()
        self.assertLess(self.add_channel(COOKING), 1.0)
        self.assertTrue(self.wait_for(lambda: any(r["key"] == "/api/channels" for r in self.fake.requests)))
        self.assertLess(self.add_channel(LOCAL), 1.0)   # while a reconcile is waiting on FC
        self.assertTrue(self.wait_for(lambda: len(self.patches()) == 2, 20), self.fake.requests)

    def test_change_reconciles_after_debounce(self):
        self.syncer = fcsync.FcSync(self.store, debounce=0.2).register()
        self.syncer.start()
        self.add_channel(COOKING)
        self.assertTrue(self.wait_for(lambda: fastchannels.load_state("p9")["owned"] == [COOKING]))

    def test_switched_off_provider_is_left_alone(self):
        def mutate(cfg):
            cfg["providers"][0]["enabled"] = False
            cfg["channels"].append(channel(1, ("p9", COOKING, {})))
        self.store.update(mutate)
        self.syncer = fcsync.FcSync(self.store, debounce=0)
        self.syncer.reconcile_all()
        self.assertEqual(self.fake.requests, [])

    def turned_on_in_fc(self, *ids):
        """FC's listing after coax turned these on (the fake does not remember a PATCH)."""
        page = json.loads(fixture_bytes("fc_channels_p1.json"))
        page["pages"] = 1
        for c in page["channels"]:
            if str(c["id"]) in ids:
                c["is_enabled"] = True
        self.fake.set("/api/channels", (200, JSON, json.dumps(page).encode()))

    def use_cooking_and_aetv(self):
        self.store.update(lambda cfg: cfg["channels"].extend([channel(1, ("p9", COOKING, {})),
                                                              channel(2, ("p9", AETV, {}))]))
        self.syncer = fcsync.FcSync(self.store, debounce=0)
        self.syncer.reconcile_all()
        self.assertEqual(fastchannels.load_state("p9")["owned"], [COOKING])
        self.turned_on_in_fc(COOKING)
        self.fake.requests.clear()

    def test_deleted_provider_turns_off_what_coax_turned_on(self):
        self.use_cooking_and_aetv()
        def mutate(cfg):
            cfg["providers"] = []
            for c in cfg["channels"]:          # what deleting it with ?force=1 does
                c["streams"] = []
                c["guide"].update({"xmltv_provider": "", "xmltv_id": ""})
        self.store.update(mutate)
        self.syncer.reconcile_all()
        self.assertEqual(self.patches(), [{"method": "PATCH", "key": "/api/channels/" + COOKING,
                                           "body": {"is_enabled": False}}])   # A&E, on by hand, stays on
        self.assertFalse(os.path.exists(fastchannels.state_path("p9")))
        self.fake.requests.clear()
        self.syncer.reconcile_all()
        self.assertEqual(self.fake.requests, [])

    def test_switched_off_provider_turns_off_what_coax_turned_on(self):
        self.use_cooking_and_aetv()
        self.store.update(lambda cfg: cfg["providers"][0].update({"enabled": False}))
        self.syncer.reconcile_all()
        self.assertEqual([p["key"] for p in self.patches()], ["/api/channels/" + COOKING])
        self.assertEqual(fastchannels.load_state("p9")["owned"], [])
        self.store.update(lambda cfg: cfg["providers"][0].update({"enabled": True}))
        self.turned_on_in_fc()
        self.fake.requests.clear()
        self.syncer.reconcile_all()                # back on: coax turns it on again and owns it
        self.assertEqual([p["body"] for p in self.patches()], [{"is_enabled": True}])
        self.assertEqual(fastchannels.load_state("p9")["owned"], [COOKING])

    def test_release_that_fails_is_kept_and_retried(self):
        self.use_cooking_and_aetv()
        self.store.update(lambda cfg: cfg["providers"][0].update({"enabled": False}))
        self.fake.set("/api/channels/" + COOKING, (500, {}, b"no"))
        self.syncer._due = None
        self.syncer.reconcile_all()
        self.assertEqual(fastchannels.load_state("p9")["owned"], [COOKING])
        self.assertIsNotNone(self.syncer._due)

    def test_failed_sync_is_retried_soon(self):
        self.store.update(lambda cfg: cfg["channels"].append(channel(1, ("p9", COOKING, {}))))
        self.fake.set("/api/channels", (500, {}, b"boom"))
        self.syncer = fcsync.FcSync(self.store, debounce=0)
        self.syncer.reconcile_all()
        self.assertIsNotNone(self.syncer._due)
        self.assertLessEqual(self.syncer._due - time.monotonic(), fcsync.RETRY)
        self.syncer._schedule(1)                   # a change meanwhile keeps its sooner time
        due = self.syncer._due
        self.syncer.reconcile_all()
        self.assertEqual(self.syncer._due, due)

    def test_good_sync_schedules_nothing(self):
        self.store.update(lambda cfg: cfg["channels"].append(channel(1, ("p9", COOKING, {}))))
        self.syncer = fcsync.FcSync(self.store, debounce=0)
        self.syncer.reconcile_all()
        self.assertIsNone(self.syncer._due)

    def test_unrelated_change_does_not_reconcile(self):
        self.syncer = fcsync.FcSync(self.store, debounce=0).register()
        self.store.update(lambda cfg: cfg["server"].update({"base_url": "http://coax:7780"}))
        self.assertIsNone(self.syncer._due)
        self.add_channel(COOKING)
        self.assertIsNotNone(self.syncer._due)


class GuideFillTests(FcCase):
    """Ruling 7: a channel whose main stream is on FC and that has no guide gets FC's XMLTV id."""

    XMLTV = "aenetworks_tve.aetv"
    serve_pages = SyncerTests.serve_pages

    def setUp(self):
        super().setUp()
        self.store = configmod.ConfigStore(os.path.join(self.tmp, "config.json"))
        self.store.load()
        provider = dict(configmod.default_provider(), name="FC", **self.provider)
        self.store.update(lambda cfg: cfg["providers"].append(provider))
        self.syncer = None
        iptv = dict(configmod.default_provider(), id="p1", name="IPTV", type="m3u", m3u_url="http://iptv.local/a.m3u",
                    lines=[{"id": "l1", "username": "", "password": "", "max_streams": 1}])
        self.store.update(lambda cfg: cfg["providers"].append(iptv))

    def add(self, refs, guide=None):
        def mutate(cfg):
            ch = channel(len(cfg["channels"]) + 1, *refs)
            if guide:
                ch["guide"] = dict(guide)
            cfg["channels"].append(ch)
            return ch["id"]
        return self.store.update(mutate)

    def guide(self, cid):
        return next(c for c in self.store.get()["channels"] if c["id"] == cid)["guide"]

    def test_fc_main_without_a_guide_gets_the_fc_xmltv_guide(self):
        cid = self.add([("p1", "9", {"disabled": True}), ("p9", COOKING, {}), ("p1", "55", {})])
        fcsync.FcSync(self.store, debounce=0).reconcile_all()
        g = self.guide(cid)
        self.assertEqual((g["mode"], g["xmltv_id"], g["xmltv_provider"], g["station_id"]),
                         ("xmltv", self.XMLTV, "p9", ""))

    def test_a_bridged_main_without_a_guide_gets_its_fc_guide_from_the_catalog(self):
        from app.providers import catalog
        state = fastchannels.load_state("p9")
        state["bridged"] = {"77": "http://wvb.local/fc/s/tv/playlist.m3u8"}
        fastchannels.save_state("p9", state)
        catalog.atomic_write_json(catalog.cache_path("p9"), {"fetched_at": "", "groups": ["G"], "streams": [
            {"stream_id": "77", "name": "&TV", "tvg_id": "fc.andtv", "fc_tvg": "fc.andtv"},
            {"stream_id": "78", "name": "X", "tvg_id": "x"},
            {"stream_id": "79", "name": "Y", "tvg_id": "s.y", "fc_tvg": ""}]})   # only the bridge names it
        state["bridged"]["79"] = "http://wvb.local/fc/s/y/playlist.m3u8"
        # Captured, naming a preview guide the feed does not: the catalog's feed id wins.
        state["resolved"] = {"77": {"play_url": "/play/tv.m3u8", "xmltv_id": "preview.tv"}}
        fastchannels.save_state("p9", state)
        self.assertEqual(fcsync.guide_ids("p9")["77"], {"xmltv_id": "fc.andtv", "hints": ["preview.tv"]})
        self.assertNotIn("78", fcsync.guide_ids("p9"))                 # not bridged: only a resolve names its guide
        self.assertNotIn("79", fcsync.guide_ids("p9"))                 # a bridge id is never saved as a guide
        cid = self.add([("p9", "77", {})], {"mode": "gracenote", "station_id": "", "xmltv_id": "fc.andtv",
                                             "xmltv_provider": "p9"})
        self.assertEqual(fcsync.fill_guides(self.store, "p9"), 1)
        g = self.guide(cid)
        self.assertEqual((g["mode"], g["xmltv_id"]), ("xmltv", "fc.andtv"))

    def test_a_channel_seeded_with_the_preview_id_still_gets_the_feed_guide(self):
        # A channel created while the catalog carried the preview-resolved tvg-id as its
        # hint: that hint is this stream's own (guide_ids names it), so the fill replaces
        # it with the feed's fc_tvg instead of treating it as an existing guide forever.
        from app.providers import catalog
        state = fastchannels.load_state("p9")
        state["bridged"] = {"77": "http://wvb.local/fc/s/tv/playlist.m3u8"}
        state["resolved"] = {"77": {"play_url": "/play/tv.m3u8", "xmltv_id": "preview.tv"}}
        fastchannels.save_state("p9", state)
        catalog.atomic_write_json(catalog.cache_path("p9"), {"fetched_at": "", "groups": ["G"], "streams": [
            {"stream_id": "77", "name": "&TV", "tvg_id": "preview.tv", "fc_tvg": "fc.andtv"}]})
        cid = self.add([("p9", "77", {})], {"mode": "gracenote", "station_id": "", "xmltv_id": "preview.tv",
                                             "xmltv_provider": "p9"})
        self.assertEqual(fcsync.fill_guides(self.store, "p9"), 1)
        g = self.guide(cid)
        self.assertEqual((g["mode"], g["xmltv_id"]), ("xmltv", "fc.andtv"))

    def test_a_channel_seeded_with_the_bridge_id_still_gets_the_feed_guide(self):
        # Created while only the bridge named the channel: its hint is the bridge's
        # tvg-id. The catalog carries that id (bridge_tvg) beside fc_tvg, so guide_ids
        # names it a replaceable own-hint and the fill lands the feed's guide.
        from app.providers import catalog
        state = fastchannels.load_state("p9")
        state["bridged"] = {"77": "http://wvb.local/fc/s/tv/playlist.m3u8"}
        fastchannels.save_state("p9", state)
        catalog.atomic_write_json(catalog.cache_path("p9"), {"fetched_at": "", "groups": ["G"], "streams": [
            {"stream_id": "77", "name": "&TV", "tvg_id": "fc.andtv", "fc_tvg": "fc.andtv",
             "bridge_tvg": "s.andtv"}]})
        cid = self.add([("p9", "77", {})], {"mode": "gracenote", "station_id": "", "xmltv_id": "s.andtv",
                                             "xmltv_provider": "p9"})
        self.assertEqual(fcsync.fill_guides(self.store, "p9"), 1)
        g = self.guide(cid)
        self.assertEqual((g["mode"], g["xmltv_id"]), ("xmltv", "fc.andtv"))

    def test_a_channel_with_a_station_or_an_iptv_main_is_untouched(self):
        station = self.add([("p9", COOKING, {})], {"mode": "gracenote", "station_id": "12345"})
        hint = self.add([("p9", AETV, {})], {"mode": "gracenote", "xmltv_id": "other.id", "xmltv_provider": "p9"})
        iptv = self.add([("p1", "55", {}), ("p9", LOCAL, {})])
        before = {cid: dict(self.guide(cid)) for cid in (station, hint, iptv)}
        fcsync.FcSync(self.store, debounce=0).reconcile_all()
        self.assertEqual({cid: self.guide(cid) for cid in before}, before)

    def test_a_channel_carrying_its_own_fc_id_as_a_hint_gets_the_fc_xmltv_guide(self):
        # Created from an FC stream already resolved: channel_fields_from_stream left FC's id as an Auto-match hint
        # (Gracenote mode, no station). That hint is FC's own id, so it is no guide yet and is filled like an empty one.
        cid = self.add([("p9", COOKING, {})],
                       {"mode": "gracenote", "station_id": "", "xmltv_id": self.XMLTV, "xmltv_provider": "p9"})
        fcsync.FcSync(self.store, debounce=0).reconcile_all()
        g = self.guide(cid)
        self.assertEqual((g["mode"], g["xmltv_id"], g["xmltv_provider"], g["station_id"]),
                         ("xmltv", self.XMLTV, "p9", ""))

    def test_reconcile_twice_is_idempotent_and_does_not_loop(self):
        cid = self.add([("p9", COOKING, {})])
        self.syncer = fcsync.FcSync(self.store, debounce=0).register()
        saves = []
        self.store.listeners.append(lambda old, new: saves.append(1))
        self.syncer._due = None
        self.syncer.reconcile_all()
        self.assertEqual(len(saves), 1)
        first = dict(self.guide(cid))
        self.syncer._due = None   # the timer consumes the scheduled settler before running it
        self.syncer.reconcile_all()   # the fill's own save may schedule one settling pass
        self.assertEqual(len(saves), 1, "nothing left to fill: no second save")
        self.assertIsNone(self.syncer._due, "settled: no further reconcile loops")
        self.assertEqual(self.guide(cid), first)


class ProviderViewTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self._data_dir = catalog.DATA_DIR
        catalog.DATA_DIR = self.dir

    def tearDown(self):
        catalog.DATA_DIR = self._data_dir
        super().tearDown()

    def test_fc_sync_in_provider_view(self):
        status, data, _ = self.request("POST", "/api/providers",
                                       {"name": "FC", "type": "fastchannels", "server": "http://fc.local:5523"})
        self.assertEqual(status, 200, data)
        sync = {"at": "2026-12-03T10:00:00Z", "error": "", "enabled": 2, "disabled": 1}
        fastchannels.save_state(data["id"], {"owned": [COOKING, LOCAL], "sync": sync})
        status, view, _ = self.request("GET", "/api/providers/%s" % data["id"])
        self.assertEqual(status, 200, view)
        self.assertEqual(view["fc_sync"], dict(sync, owned=2))

    def test_card_count_comes_from_the_last_sync(self):
        status, data, _ = self.request("POST", "/api/providers",
                                       {"name": "FC", "type": "fastchannels", "server": "http://fc.local:5523"})
        sync = {"at": "2026-12-03T10:00:00Z", "error": "", "enabled": 0, "disabled": 0, "owned": 1}
        fastchannels.save_state(data["id"], {"owned": [COOKING, "99999"], "sync": sync})
        status, view, _ = self.request("GET", "/api/providers/%s" % data["id"])
        self.assertEqual(view["fc_sync"]["owned"], 1)

    def test_pointing_at_another_fc_server_forgets_owned_and_resolved(self):
        status, data, _ = self.request("POST", "/api/providers",
                                       {"name": "FC", "type": "fastchannels", "server": "http://fc.local:5523"})
        self.assertEqual(status, 200, data)
        pid = data["id"]
        sync = {"at": "2026-12-03T10:00:00Z", "error": "", "enabled": 1, "disabled": 0}
        seeded = {"owned": [COOKING], "in_use": [COOKING], "sync": sync, "drm": {COOKING: time.time()},
                  "resolved": {COOKING: {"play_url": "/play/x.m3u8", "xmltv_id": "x.y"}}}
        fastchannels.save_state(pid, seeded)
        status, data, _ = self.request("PUT", "/api/providers/%s" % pid, {"name": "FC renamed"})
        self.assertEqual(status, 200, data)
        self.assertEqual(fastchannels.load_state(pid)["owned"], [COOKING], "same server: nothing forgotten")
        status, data, _ = self.request("PUT", "/api/providers/%s" % pid, {"server": "http://fc2.local:5523"})
        self.assertEqual(status, 200, data)
        state = fastchannels.load_state(pid)
        self.assertEqual((state["owned"], state["resolved"], state["in_use"], state["drm"]), ([], {}, [], {}))

    def test_no_fc_sync_for_other_types(self):
        status, data, _ = self.request("POST", "/api/providers",
                                       {"name": "M", "type": "m3u", "m3u_url": "http://host/list.m3u"})
        self.assertEqual(status, 200, data)
        status, view, _ = self.request("GET", "/api/providers/%s" % data["id"])
        self.assertNotIn("fc_sync", view)

    def test_refresh_wakes_the_syncer_for_fc_only(self):
        woken = []
        self.app.fcsync = type("S", (), {"wake": lambda _self: woken.append(1)})()
        self.app.on_refresh({"id": "p1", "type": "xtream"}, {})
        self.assertEqual(woken, [])
        self.app.on_refresh({"id": "p9", "type": "fastchannels"}, {})
        self.assertEqual(woken, [1])


if __name__ == "__main__":
    unittest.main()
