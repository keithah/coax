"""Tests for Channel collections: listed_channels, and app.dvr_collections against a fake DVR call."""

import json
import os
import re
import shutil
import tempfile
import unittest

from app import channels_dvr
from app import config as configmod
from app import dvr_collections as dc
from app.guide import output


def channel(cid, group, **kw):
    return dict(configmod.default_channel(), id=cid, uuid="u-%s" % cid, number=str(100 + cid), name="Ch %s" % cid,
                group=group, streams=[{"provider": kw.pop("provider", "p1"), "stream_id": str(cid)}], **kw)


def base_config():
    cfg = configmod.default_config()
    cfg["server"]["base_url"] = "http://coax.test:7780"
    line = lambda: [dict(configmod.default_line(), id="l1", username="u", password="pw", max_streams=1)]  # noqa: E731
    cfg["providers"] = [dict(configmod.default_provider(), id="p1", name="One", server="http://p1.test", lines=line()),
                        dict(configmod.default_provider(), id="p2", name="Two", server="http://p2.test",
                             lines=line(), enabled=False)]
    cfg["channels"] = [channel(1, "News"), channel(2, "Sports"), channel(3, "News", enabled=False),
                       channel(4, "News", provider="p2"), channel(5, "News")]
    cfg["channels"][4]["uuid"] = ""
    cfg["lineups"] = [{"id": "main", "name": "Main", "guide": "per-channel", "channels": [1, 2, 3, 4, 5],
                       "dvr": {"added_at": "x", "limit": "6"}}]
    return cfg


class ListedChannelsTest(unittest.TestCase):
    def test_matches_m3u_entries(self):
        cfg = base_config()
        in_m3u = re.findall(r'channel-id="coax-(\d+)"', output.m3u(cfg, "main"))
        self.assertEqual([str(c["id"]) for c in output.listed_channels(cfg, "main")], in_m3u)
        self.assertEqual(in_m3u, ["1", "2"])

    def test_lineup_off_is_empty(self):
        cfg = base_config()
        cfg["lineups"][0]["enabled"] = False
        self.assertEqual(output.listed_channels(cfg, "main"), [])

    def test_unknown_lineup_raises(self):
        with self.assertRaises(KeyError):
            output.listed_channels(base_config(), "nope")


def col(slug, name, items, **extra):
    return dict({"slug": slug, "name": name, "items": list(items), "created_at": 1}, **extra)


def with_groups(cfg, groups, records, lineup=0):
    cfg["lineups"][lineup]["collections"] = list(groups)
    cfg["dvr_collections"] = records
    return cfg


def by_op(ops, kind):
    return [o for o in ops if o["op"] == kind]


class DesiredTest(unittest.TestCase):
    def test_entries_and_empty_groups(self):
        cfg = with_groups(base_config(), ["News", "Gone"], {})
        self.assertEqual(dc.desired(cfg), {"News": ["coax-1"], "Gone": []})

    def test_lineup_not_in_dvr_counts_for_nothing(self):
        cfg = with_groups(base_config(), ["News"], {})
        del cfg["lineups"][0]["dvr"]
        self.assertEqual(dc.desired(cfg), {})

    def test_two_lineups_one_collection(self):
        cfg = base_config()
        cfg["channels"].append(channel(6, "News"))
        cfg["lineups"].append({"id": "b", "name": "B", "guide": "per-channel", "channels": [6, 1], "dvr": {"x": 1}})
        cfg["lineups"][0]["collections"] = ["News"]
        cfg["lineups"][1]["collections"] = ["News"]
        self.assertEqual(dc.desired(cfg), {"News": ["coax-1", "coax-6"]})

    def test_lineup_off_empties(self):
        cfg = with_groups(base_config(), ["News"], {})
        cfg["lineups"][0]["enabled"] = False
        self.assertEqual(dc.desired(cfg), {"News": []})


class FindClashTest(unittest.TestCase):
    def test_find_clash_case_and_space(self):
        cols = [col("4", "Sports", []), col("5", "Sports \u26bd", [])]
        self.assertEqual(dc.find_clash(cols, " sports ")["slug"], "4")
        self.assertEqual(dc.find_clash(cols, "SPORTS \u26bd")["slug"], "5")
        self.assertIsNone(dc.find_clash([col("4", "Sports", [])], "Sports \u26bd"))


class PlanTest(unittest.TestCase):
    def test_mine_created(self):
        cfg = base_config()
        cfg["channels"][1]["group"] = "News"
        cfg = with_groups(cfg, ["News"], {"News": {"mode": "mine", "slug": ""}})
        ops, state = dc.plan(cfg, [], {})
        self.assertEqual(ops, [{"op": "create", "name": "News", "body": {"name": "News", "items": ["coax-1", "coax-2"]}}])

    def test_mine_separate_name(self):
        cfg = with_groups(base_config(), ["News"], {"News": {"mode": "mine", "slug": "", "separate": True}})
        ops, _ = dc.plan(cfg, [col("2", "News", ["fnc"])], {})
        self.assertEqual(ops[0]["body"]["name"], "News (coax)")

    def test_mine_items_put(self):
        cfg = with_groups(base_config(), ["News"], {"News": {"mode": "mine", "slug": "9"}})
        ops, state = dc.plan(cfg, [col("9", "News", ["coax-5"])], {"9": ["coax-5"]})
        self.assertEqual(ops, [{"op": "put", "slug": "9", "body": {"items": ["coax-1"]}, "added": ["coax-1"],
                                "prev": ["coax-5"], "want": ["coax-1"]}])
        self.assertEqual(state, {"9": ["coax-1"]})

    def test_shared_keeps_hand_entries(self):
        cfg = base_config()
        cfg["channels"][1]["group"] = "News"
        cfg = with_groups(cfg, ["News"], {"News": {"mode": "shared", "slug": "2"}})
        ops, state = dc.plan(cfg, [col("2", "News", ["amc", "coax-1"])], {})
        self.assertEqual(ops[0]["body"], {"items": ["amc", "coax-1", "coax-2"]})
        self.assertEqual(state, {"2": ["coax-2"]})

    def test_shared_off_removes_only_added(self):
        cfg = with_groups(base_config(), [], {"News": {"mode": "shared", "slug": "2"}})
        ops, state = dc.plan(cfg, [col("2", "News", ["amc", "coax-1", "coax-2"])], {"2": ["coax-2"]})
        self.assertEqual(ops[0], {"op": "put", "slug": "2", "body": {"items": ["amc", "coax-1"]}, "added": None,
                                  "prev": ["coax-2"], "want": []})
        self.assertEqual(ops[-1], {"op": "forget", "name": "News"})
        self.assertEqual(state, {})

    def test_shared_channel_leaves_group(self):
        cfg = with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}})
        ops, state = dc.plan(cfg, [col("2", "News", ["amc", "coax-1", "coax-3"])], {"2": ["coax-1", "coax-3"]})
        self.assertEqual(ops[0]["body"], {"items": ["amc", "coax-1"]})
        self.assertEqual(state, {"2": ["coax-1"]})

    def test_put_sends_only_items(self):
        cfg = with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}})
        cur = col("2", "News", ["amc"], keywords=["MTV"], categories=["News"], genres=["x"])
        ops, _ = dc.plan(cfg, [cur], {})
        self.assertEqual(list(ops[0]["body"]), ["items"])

    def test_no_change_no_ops(self):
        cfg = with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}})
        ops, state = dc.plan(cfg, [col("2", "News", ["amc", "coax-1"])], {"2": ["coax-1"]})
        self.assertEqual(ops, [])
        self.assertEqual(state, {"2": ["coax-1"]})

    def test_mine_off_deletes(self):
        cfg = with_groups(base_config(), [], {"News": {"mode": "mine", "slug": "9"}})
        ops, state = dc.plan(cfg, [col("9", "News", ["coax-1"])], {"9": ["coax-1"]})
        self.assertEqual(ops, [{"op": "delete", "slug": "9"}, {"op": "forget", "name": "News"}])
        self.assertEqual(state, {})

    def test_mine_missing_recreated(self):
        cfg = with_groups(base_config(), ["News"], {"News": {"mode": "mine", "slug": "9"}})
        ops, state = dc.plan(cfg, [], {"9": ["coax-1"]})
        self.assertEqual([o["op"] for o in ops], ["create"])
        self.assertNotIn("9", state)

    def test_shared_missing_dropped(self):
        cfg = with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}})
        ops, state = dc.plan(cfg, [], {"2": ["coax-1"]})
        self.assertEqual(ops, [{"op": "forget", "name": "News"}])
        self.assertEqual(state, {})

    def test_switched_on_without_record_is_skipped(self):
        cfg = with_groups(base_config(), ["News"], {})
        self.assertEqual(dc.plan(cfg, [col("2", "News", [])], {}), ([], {}))

    def test_mine_keeps_hand_entries(self):
        cfg = with_groups(base_config(), ["News"], {"News": {"mode": "mine", "slug": "9"}})
        ops, state = dc.plan(cfg, [col("9", "News", ["coax-1", "user-x"])], {"9": ["coax-1"]})
        self.assertEqual(ops, [])
        cfg["channels"][4]["uuid"] = "u-5"
        ops, state = dc.plan(cfg, [col("9", "News", ["coax-1", "user-x"])], {"9": ["coax-1"]})
        self.assertEqual(ops[0]["body"], {"items": ["coax-1", "user-x", "coax-5"]})
        self.assertEqual(state, {"9": ["coax-1", "coax-5"]})

    def test_off_in_one_lineup_keeps_other(self):
        cfg = base_config()
        cfg["channels"].append(channel(6, "News"))
        cfg["lineups"].append({"id": "b", "name": "B", "guide": "per-channel", "channels": [6], "dvr": {"x": 1},
                               "collections": ["News"]})
        cfg = with_groups(cfg, [], {"News": {"mode": "mine", "slug": "9"}})
        ops, state = dc.plan(cfg, [col("9", "News", ["coax-1", "coax-6"])], {"9": ["coax-1", "coax-6"]})
        self.assertEqual(ops[0]["body"], {"items": ["coax-6"]})
        self.assertEqual(state, {"9": ["coax-6"]})


class NewRecordTest(unittest.TestCase):
    def test_coax_collection_is_never_a_clash(self):
        cfg = with_groups(base_config(), [], {"Sports": {"mode": "mine", "slug": "4"}})
        call = FakeCall([col("4", "Sports", ["coax-1"])])
        rec = dc.new_record(cfg, "SPORTS", call=call)
        self.assertEqual(rec, {"mode": "mine", "slug": "77", "name": "SPORTS"})

    def test_duplicate_slug_is_invalid(self):
        cfg = configmod.fill_defaults(configmod.default_config())
        cfg["dvr_collections"] = {"Sports": {"mode": "mine", "slug": "4"}, "SPORTS": {"mode": "shared", "slug": "4"}}
        with self.assertRaisesRegex(configmod.ConfigError, "same Channels DVR collection"):
            configmod.validate(cfg)


class ChangeModeTest(unittest.TestCase):
    def test_failed_cleanup_leaves_no_orphan(self):
        tmp = tempfile.mkdtemp()
        try:
            store = configmod.ConfigStore(os.path.join(tmp, "config.json"))
            cfg = with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}})
            configmod.atomic_write(store.path, json.dumps(cfg).encode())
            store.load()
            call = FakeCall([col("2", "News", ["amc", "coax-1"])], fail=lambda m, p: m == "GET" and p.endswith("/2"))
            with self.assertRaises(channels_dvr.DvrError):
                dc.change_mode(store.get(), store, os.path.join(tmp, dc.STATE_FILE), "News", "mine", call=call)
            self.assertFalse([c for c in call.calls if c[0] == "POST"])
            self.assertEqual(store.get()["dvr_collections"]["News"], {"mode": "shared", "slug": "2"})
        finally:
            shutil.rmtree(tmp)


class FakeCall:
    def __init__(self, cols, fail=None):
        self.cols = cols
        self.fail = fail
        self.calls = []

    def __call__(self, cfg, method, path, body=None, **kw):
        self.calls.append((method, path, body))
        if self.fail and self.fail(method, path):
            if method == "PUT" and getattr(self, "land", False):
                slug = path.rsplit("/", 1)[1]
                next(c for c in self.cols if c["slug"] == slug)["items"] = list(body["items"])
            if method == "POST" and getattr(self, "land", False):
                self.cols.append(dict(body, slug="77"))
            raise channels_dvr.DvrError("Channels DVR is down")
        if method == "GET" and path == dc.PATH:
            return self.cols
        if method == "GET":
            slug = path.rsplit("/", 1)[1]
            fresh = self.fresh.get(slug) if hasattr(self, "fresh") else None
            if fresh is not None:
                return fresh
            return next((c for c in self.cols if c["slug"] == slug), None)
        if method == "POST":
            return dict(body, slug="77", created_at=2)
        return True


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = configmod.ConfigStore(os.path.join(self.tmp, "config.json"))
        self.state_path = os.path.join(self.tmp, dc.STATE_FILE)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def save(self, cfg):
        configmod.atomic_write(self.store.path, json.dumps(cfg).encode())
        self.store.load()
        return self.store.get()

    def test_game_channels_get_their_own_collection_without_a_switch(self):
        from unittest import mock
        cfg = base_config()
        cfg["sports"]["guide"] = [{"kind": "league", "key": "unamerican-football/england/english-premier-league"}]
        self.save(cfg)
        call = FakeCall([{"slug": "5", "name": "News", "items": []}])
        posted = call.__call__

        def dvr(cfg, method, path, body=None, **kw):      # a made collection is listed from then on
            got = posted(cfg, method, path, body, **kw)
            if method == "POST":
                call.cols.append(dict(got, items=list(body.get("items") or [])))
            return got
        game = {"id": "900000000", "game_number": 6000, "name": "Arsenal v Chelsea"}
        with mock.patch.object(output, "games", return_value=[(game, "6000", "Arsenal v Chelsea")]):
            result = dc.sync(self.store, self.state_path, call=dvr)
            self.assertTrue(result["ok"], result)
            self.assertEqual(self.store.get()["dvr_collections"]["Sports Events"]["mode"], "mine")
            self.assertIn(("PUT", dc.PATH + "/77", {"items": ["coax-game-6000"]}), call.calls)
            next(c for c in call.cols if c["slug"] == "77")["items"] = ["coax-game-6000"]
            dc.sync(self.store, self.state_path, call=dvr)      # one collection, never a second
            self.assertEqual(len([c for c in call.cols if c["name"] == "Sports Events"]), 1)
        # nothing followed any more: coax's own collection goes
        self.store.update(lambda c: c["sports"].update(guide=[]))
        dc.sync(self.store, self.state_path, call=dvr)
        self.assertIn(("DELETE", dc.PATH + "/77", None), call.calls)

    def test_sync_writes_slug_from_create(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "mine", "slug": ""}}))
        call = FakeCall([])
        result = dc.sync(self.store, self.state_path, call=call)
        self.assertEqual(result, {"ok": True, "error": "", "changed": 1})
        self.assertEqual(self.store.get()["dvr_collections"]["News"]["slug"], "77")
        with open(self.state_path) as f:
            self.assertEqual(json.load(f), {"77": ["coax-1", "coax-5"]})   # the store gave channel 5 a uuid

    def test_sync_dvr_down_keeps_state(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}}))
        configmod.atomic_write(self.state_path, json.dumps({"2": ["coax-9"]}).encode())
        call = FakeCall([col("2", "News", ["coax-9"])], fail=lambda m, p: m == "PUT")
        result = dc.sync(self.store, self.state_path, call=call)
        self.assertFalse(result["ok"])
        self.assertIn("down", result["error"])
        with open(self.state_path) as f:   # the write did not land: only coax's earlier entry stays claimed
            self.assertEqual(json.load(f), {"2": ["coax-9"]})

    def test_import_every_group_switches_them_on_keeps_yours_and_leaves_out_the_ones_switched_off(self):
        cfg = base_config()
        cfg["channels"].append(channel(6, "Movies"))
        cfg["lineups"][0]["channels"].append(6)
        cfg["lineups"][0].update(collections_all=True, collections_off=["Movies"])
        self.save(cfg)
        call = FakeCall([col("2", "news", ["hand-added"])])    # the user's own collection, with their channel in it
        result = dc.sync(self.store, self.state_path, call=call)
        self.assertTrue(result["ok"], result)
        cfg = self.store.get()
        self.assertEqual(cfg["lineups"][0]["collections"], ["News", "Sports"])    # Movies was switched off by hand
        self.assertEqual((cfg["dvr_collections"]["News"]["mode"], cfg["dvr_collections"]["News"]["slug"]), ("shared", "2"))
        self.assertEqual(cfg["dvr_collections"]["Sports"]["mode"], "mine")        # no such collection: coax made it
        puts = [body["items"] for method, path, body in call.calls if method == "PUT" and path.endswith("/2")]
        self.assertEqual(puts, [["hand-added", "coax-1", "coax-5"]])              # theirs stays
        # a group that appears later is switched on by the next pass
        def add(c):
            c["channels"].append(channel(7, "Kids"))
            c["lineups"][0]["channels"].append(7)
        self.store.update(add)
        call.cols.append(col("3", "Kids", []))    # (the fake DVR gives every collection it makes the same id)
        dc.sync(self.store, self.state_path, call=call)
        self.assertEqual(self.store.get()["lineups"][0]["collections"], ["News", "Sports", "Kids"])

    def test_without_import_every_group_nothing_is_switched_on(self):
        self.save(base_config())
        self.assertEqual(dc.import_all(self.store, FakeCall([])), 0)
        self.assertEqual(self.store.get()["lineups"][0].get("collections"), [])

    def test_nothing_switched_on_makes_no_calls(self):
        self.save(base_config())
        call = FakeCall([])
        self.assertEqual(dc.sync(self.store, self.state_path, call=call), {"ok": True, "error": "", "changed": 0})
        self.assertEqual(call.calls, [])

    def test_create_does_not_overwrite_a_newer_answer(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "mine", "slug": "9"}}))
        call = FakeCall([col("2", "Other", ["fnc"])])
        real = call.__call__
        def during_create(c, method, path, body=None, **kw):
            if method == "POST":    # the user picks "add to my collection" while coax recreates its own
                self.store.update(lambda x: x["dvr_collections"].update(News={"mode": "shared", "slug": "2"}))
            return real(c, method, path, body, **kw)
        dc.sync(self.store, self.state_path, call=during_create)
        self.assertEqual(self.store.get()["dvr_collections"]["News"], {"mode": "shared", "slug": "2"})

    def test_entry_added_by_hand_during_the_pass_is_kept(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}}))
        call = FakeCall([col("2", "News", ["amc"])])
        call.fresh = {"2": col("2", "News", ["amc", "manual-x"])}   # added in the DVR after the list was read
        dc.sync(self.store, self.state_path, call=call)
        puts = [c[2] for c in call.calls if c[0] == "PUT"]
        self.assertEqual(puts, [{"items": ["amc", "manual-x", "coax-1", "coax-5"]}])

    def test_write_that_fails_after_landing_still_claims_coax_entries(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}}))
        call = FakeCall([col("2", "News", ["amc"])], fail=lambda m, p: m == "PUT")
        call.land = True                                         # the write landed, but its answer was lost
        self.assertFalse(dc.sync(self.store, self.state_path, call=call)["ok"])
        with open(self.state_path) as f:
            self.assertEqual(json.load(f), {"2": ["coax-1", "coax-5"]})
        # switched off later: coax takes out exactly its own entries, the user's stay
        self.store.update(lambda c: c["lineups"][0].update(collections=[]))
        call = FakeCall([col("2", "News", ["amc", "coax-1", "coax-5"])])
        dc.sync(self.store, self.state_path, call=call)
        self.assertEqual([c[2] for c in call.calls if c[0] == "PUT"], [{"items": ["amc"]}])

    def test_collection_deleted_during_the_pass_is_not_written(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}}))
        call = FakeCall([col("2", "News", ["amc"])])
        call.fresh = {"2": False}
        orig = call.__call__
        def gone(c, method, path, body=None, **kw):
            if method == "GET" and path.endswith("/2"):
                call.calls.append((method, path, body))
                return None
            return orig(c, method, path, body, **kw)
        dc.sync(self.store, self.state_path, call=gone)
        self.assertFalse([c for c in call.calls if c[0] == "PUT"])

    def test_forgotten_group_is_switched_off(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}}))
        dc.sync(self.store, self.state_path, call=FakeCall([col("9", "Other", [])]))   # the user deleted theirs
        cfg = self.store.get()
        self.assertNotIn("News", cfg["dvr_collections"])
        self.assertEqual(cfg["lineups"][0]["collections"], [])

    def test_lineup_left_the_dvr_switches_its_groups_off(self):
        cfg = with_groups(base_config(), ["News"], {"News": {"mode": "mine", "slug": "9"}})
        del cfg["lineups"][0]["dvr"]
        self.save(cfg)
        dc.sync(self.store, self.state_path, call=FakeCall([col("9", "News", ["coax-1"])]))
        self.assertEqual(self.store.get()["lineups"][0]["collections"], [])

    def test_empty_collection_list_changes_nothing(self):
        self.save(with_groups(base_config(), ["News", "Sports"], {"News": {"mode": "mine", "slug": "9"},
                                                                  "Sports": {"mode": "shared", "slug": "4"}}))
        configmod.atomic_write(self.state_path, json.dumps({"4": ["coax-2"]}).encode())
        for answer in ([], None):
            call = FakeCall(answer)
            result = dc.sync(self.store, self.state_path, call=call)
            self.assertFalse(result["ok"])
            self.assertEqual([c[0] for c in call.calls], ["GET"])
            self.assertEqual(set(self.store.get()["dvr_collections"]), {"News", "Sports"})
            with open(self.state_path) as f:
                self.assertEqual(json.load(f), {"4": ["coax-2"]})

    def test_empty_list_clears_once_groups_are_switched_off(self):
        self.save(with_groups(base_config(), [], {"News": {"mode": "mine", "slug": "9"}}))   # the user deleted all
        result = dc.sync(self.store, self.state_path, call=FakeCall([]))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.store.get()["dvr_collections"], {})

    def test_vanished_collection_being_cleaned_keeps_no_claim(self):
        self.save(with_groups(base_config(), [], {"News": {"mode": "shared", "slug": "2"}}))
        configmod.atomic_write(self.state_path, json.dumps({"2": ["coax-1"]}).encode())
        call = FakeCall([col("2", "News", ["amc", "coax-1"])])
        orig = call.__call__
        def gone(c, method, path, body=None, **kw):
            if method == "GET" and path.endswith("/2"):
                return None
            return orig(c, method, path, body, **kw)
        dc.sync(self.store, self.state_path, call=gone)
        with open(self.state_path) as f:
            self.assertNotIn("2", json.load(f))

    def test_skipped_write_claims_nothing(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}}))
        call = FakeCall([col("2", "News", ["amc"])])
        orig = call.__call__
        def gone(c, method, path, body=None, **kw):
            if method == "GET" and path.endswith("/2"):
                return None                       # a 404 for that one collection
            return orig(c, method, path, body, **kw)
        dc.sync(self.store, self.state_path, call=gone)
        if os.path.exists(self.state_path):
            with open(self.state_path) as f:
                self.assertEqual(json.load(f).get("2", []), [])

    def test_unicode_names(self):
        cfg = base_config()
        cfg["channels"][0]["group"] = "Sports \u26bd"
        cfg["channels"][1]["group"] = "Kids/Family"
        self.save(with_groups(cfg, ["Sports \u26bd", "Kids/Family"],
                                    {"Sports \u26bd": {"mode": "mine", "slug": ""},
                                     "Kids/Family": {"mode": "shared", "slug": "3"}}))
        call = FakeCall([col("3", "kids/family", ["x"])])
        self.assertTrue(dc.sync(self.store, self.state_path, call=call)["ok"])
        sent = {c[1]: c[2] for c in call.calls if c[0] != "GET"}
        self.assertEqual(sent["/dvr/collections/channels/new"], {"name": "Sports \u26bd", "items": ["coax-1"]})
        self.assertEqual(sent["/dvr/collections/channels/3"], {"items": ["x", "coax-2"]})
        with open(self.state_path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"77": ["coax-1"], "3": ["coax-2"]})


class SafetyTest(unittest.TestCase):
    """Review findings on PR 3: each test fails on the code before the fix."""

    setUp, tearDown, save = SyncTest.setUp, SyncTest.tearDown, SyncTest.save

    def puts_posts_deletes(self, call):
        return [(c[0], c[1]) for c in call.calls if c[0] != "GET"]

    def test_lost_create_answer_is_adopted_not_made_twice(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "mine", "slug": "9"}}))
        call = FakeCall([col("3", "Other", [])], fail=lambda m, p: m == "POST")
        call.land = True                                   # the POST landed, its answer was lost
        self.assertTrue(dc.sync(self.store, self.state_path, call=call)["ok"])
        self.assertEqual(self.store.get()["dvr_collections"]["News"]["slug"], "77")
        call.fail = None
        dc.sync(self.store, self.state_path, call=call)
        self.assertEqual([c["name"] for c in call.cols], ["Other", "News"])
        self.assertEqual([c for c in call.calls if c[0] == "POST"].__len__(), 1)

    def test_lost_create_answer_at_switch_on_is_adopted(self):
        cfg = with_groups(base_config(), [], {})
        call = FakeCall([], fail=lambda m, p: m == "POST")
        call.land = True
        self.assertEqual(dc.new_record(cfg, "News", call=call), {"mode": "mine", "slug": "77", "name": "News"})

    def test_deleted_coax_collection_is_not_remade_beside_one_of_yours(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "mine", "slug": "9"}}))
        call = FakeCall([col("2", "News", ["amc"])])       # coax's 9 is gone; the user made their own "News"
        dc.sync(self.store, self.state_path, call=call)
        self.assertEqual(self.puts_posts_deletes(call), [])
        cfg = self.store.get()
        self.assertNotIn("News", cfg["dvr_collections"])
        self.assertEqual(cfg["lineups"][0]["collections"], [])

    def test_slug_with_another_name_is_never_touched(self):
        # Another Channels DVR (or a rename): slug 9 is now the user's "Movies". Switching off must not delete it.
        self.save(with_groups(base_config(), [], {"News": {"mode": "mine", "slug": "9", "name": "News"}}))
        configmod.atomic_write(self.state_path, json.dumps({"9": ["coax-1"]}).encode())
        call = FakeCall([col("9", "Movies", ["coax-1", "amc"])])
        dc.sync(self.store, self.state_path, call=call)
        self.assertEqual(self.puts_posts_deletes(call), [])
        self.assertEqual(self.store.get()["dvr_collections"], {})
        # and switched on, coax adds nothing to it
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "9", "name": "News"}}))
        call = FakeCall([col("9", "Movies", ["amc"])])
        dc.sync(self.store, self.state_path, call=call)
        self.assertEqual(self.puts_posts_deletes(call), [])

    def test_switching_off_keeps_a_coax_collection_with_your_entries(self):
        self.save(with_groups(base_config(), [], {"News": {"mode": "mine", "slug": "9"}}))
        configmod.atomic_write(self.state_path, json.dumps({"9": ["coax-1"]}).encode())
        call = FakeCall([col("9", "News", ["coax-1", "amc"])])
        dc.sync(self.store, self.state_path, call=call)
        self.assertEqual([(c[0], c[2]) for c in call.calls if c[0] != "GET"], [("PUT", {"items": ["amc"]})])

    def test_unreadable_listing_changes_nothing(self):
        recs = {"News": {"mode": "shared", "slug": "2"}}
        self.save(with_groups(base_config(), ["News"], recs))
        for answer in ([{}], {"x": 1}, [col("2", "News", []), "junk"]):
            call = FakeCall(answer)
            self.assertFalse(dc.sync(self.store, self.state_path, call=call)["ok"])
            self.assertEqual(self.store.get()["dvr_collections"], recs)
            self.assertEqual(self.store.get()["lineups"][0]["collections"], ["News"])
        for answer in ({}, None):
            with self.assertRaises(channels_dvr.DvrError):
                dc.new_record(with_groups(base_config(), [], {}), "News", call=FakeCall(answer))

    def test_forget_that_lost_the_race_writes_nothing(self):
        self.save(with_groups(base_config(), ["News"], {"News": {"mode": "shared", "slug": "2"}}))
        writes = []
        self.store.listeners.append(lambda old, new: writes.append(1))
        self.assertFalse(dc._set_record(self.store, "News", None, expect={"mode": "shared", "slug": "other"}))
        self.assertEqual(writes, [])

    def test_change_mode_back_to_your_collection(self):
        recs = {"News": {"mode": "mine", "slug": "8", "separate": True, "name": "News (coax)"}}
        self.save(with_groups(base_config(), ["News"], recs))
        configmod.atomic_write(self.state_path, json.dumps({"8": ["coax-1"]}).encode())
        call = FakeCall([col("8", "News (coax)", ["coax-1"]), col("2", "News", ["amc"])])
        rec = dc.change_mode(self.store.get(), self.store, self.state_path, "News", "shared", call=call)
        self.assertEqual(rec, {"mode": "shared", "slug": "2", "name": "News"})
        self.assertIn(("DELETE", "/dvr/collections/channels/8"), [(c[0], c[1]) for c in call.calls])
        self.assertEqual(self.store.get()["dvr_collections"]["News"], rec)
        with open(self.state_path) as f:
            self.assertNotIn("8", json.load(f))

    def test_change_mode_back_needs_a_collection_of_yours(self):
        recs = {"News": {"mode": "mine", "slug": "8", "separate": True}}
        self.save(with_groups(base_config(), ["News"], recs))
        call = FakeCall([col("8", "News (coax)", [])])
        with self.assertRaises(channels_dvr.DvrError) as cm:
            dc.change_mode(self.store.get(), self.store, self.state_path, "News", "shared", call=call)
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(self.store.get()["dvr_collections"], recs)


class EventSlotTest(unittest.TestCase):
    """An event slot is never in the playlist, so it is never in its collection either: the Syncer's five-minute
    tick does nothing when its event comes and goes."""

    def setUp(self):
        import datetime
        from unittest import mock
        from app import guide
        from app.guide import events
        from app.providers import catalog
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.store = configmod.ConfigStore(os.path.join(self.tmp, "config.json"))
        self.state_path = os.path.join(self.tmp, dc.STATE_FILE)
        cfg = with_groups(base_config(), ["PPV"], {"PPV": {"mode": "shared", "slug": "2"}})
        cfg["timezone"] = "America/New_York"
        cfg["providers"][0].update(groups=["PPV"], event_groups={"PPV": {"kind": "slots", "zone": "America/New_York"}})
        cfg["channels"].append(channel(6, "PPV"))
        cfg["lineups"][0]["channels"].append(6)
        configmod.atomic_write(self.store.path, json.dumps(cfg).encode())
        self.store.load()
        self.slot_name = "PPV 01: NO EVENT"
        noon = datetime.datetime(2026, 12, 3, 17, tzinfo=datetime.timezone.utc)     # 12:00 in New York
        find = lambda pid, sid: ({"stream_id": "6", "name": self.slot_name, "group": "PPV"}  # noqa: E731
                                 if (pid, str(sid)) == ("p1", "6") else None)
        self.source_calls = []

        def dvr_call(cfg, method, path, body=None, **kw):
            self.source_calls.append((method, path))
            return {channels_dvr.device_id("main"): "X-main"} if path == "/dvr/lineups" else True
        for patcher in (mock.patch.object(guide, "CACHE_DIR", self.tmp), mock.patch.object(catalog, "find_stream", find),
                        mock.patch.object(events, "clock", lambda: noon),
                        mock.patch.object(channels_dvr, "_call", dvr_call)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.dvr = FakeCall([col("2", "PPV", [])])
        self.syncer = channels_dvr.Syncer(self.store, start=False, xmltv_refresh=lambda c: None,
                                          events_refresh=lambda c: None,
                                          collections_sync=lambda store: dc.sync(store, self.state_path, call=self.dvr))

    def puts(self):
        return [body["items"] for method, path, body in self.dvr.calls if method == "PUT"]

    def test_tick_never_puts_a_slot_in_its_collection(self):
        ids = lambda: [c["id"] for c in output.listed_channels(self.store.get(), "main")]  # noqa: E731
        self.assertEqual(ids(), [1, 2, 5])                    # the idle slot is not in the playlist...
        self.syncer.sync_all(tick=True)
        self.assertEqual(self.puts(), [])                     # ...nor in its collection
        self.assertEqual(self.source_calls, [])               # nothing changed for the source either

        self.slot_name = "PPV 01: 8pm Fight Night"            # the provider names tonight's event
        self.syncer.sync_all(tick=True)
        self.assertEqual(ids(), [1, 2, 5])                    # still a source only
        self.assertEqual(self.source_calls, [])
        self.assertEqual(self.puts(), [])
        self.assertEqual(self.syncer.collections_error("main"), "")


if __name__ == "__main__":
    unittest.main()
