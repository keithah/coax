"""app.sports.record: held Record requests in the data folder, their keys, states and end."""

import os
import tempfile
import unittest
from unittest import mock

from app import config as configmod
from app.sports import index, record

NOW = 1797012000
H = 3600


def game(key, start=NOW + 2 * H):
    return {"key": key, "sport": "Unamerican Football", "start": start, "stop": None, "title": key}


class RecordStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(configmod, "DATA_DIR", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)
        self.store = configmod.ConfigStore(os.path.join(tmp.name, "config.json"))
        self.store.load()

    def test_hold_survives_a_restart_and_ends_with_the_game(self):
        record.hold(game("espn:1"), added=True)
        self.assertEqual(record.requests(NOW), {"espn:1": {
            "state": "held", "start": NOW + 2 * H, "end": NOW + 5 * H, "added": True, "job_id": "", "error": ""}})
        record.hold(dict(game("espn:1"), start=NOW), added=False)      # a second press changes nothing
        self.assertTrue(record.requests(NOW)["espn:1"]["added"])
        self.assertEqual(record.requests(NOW + 5 * H), {})                # over: not listed

    def test_failed_reports_a_reason_once_and_scheduled_clears_it(self):
        record.hold(game("espn:1"), added=False)
        self.assertTrue(record.failed("espn:1", "Channels DVR answered 500"))
        self.assertFalse(record.failed("espn:1", "Channels DVR answered 500"))
        self.assertTrue(record.failed("espn:1", "could not reach Channels DVR"))
        self.assertEqual(record.public(record.requests(NOW)["espn:1"]),
                         {"state": "failed", "error": "could not reach Channels DVR"})
        self.assertTrue(record.scheduled("espn:1", "j1", end=NOW + 9 * H))
        self.assertEqual(record.requests(NOW)["espn:1"]["end"], NOW + 9 * H)
        self.assertEqual(record.public(record.requests(NOW)["espn:1"]), {"state": "scheduled", "error": ""})
        record.drop("espn:1")
        self.assertFalse(record.scheduled("espn:1", "j2"))      # cancelled meanwhile: the caller deletes its job
        self.assertFalse(record.failed("espn:1", "x"))

    def test_a_game_a_better_source_took_over_keeps_its_request(self):
        record.hold(game("justwatch:9"), added=True)
        with mock.patch.object(index, "renamed", lambda keys: {"justwatch:9": "espn:9"} if "justwatch:9" in keys
                               else {}):
            self.assertEqual(list(record.requests(NOW)), ["espn:9"])
        self.assertEqual(list(record.requests(NOW)), ["espn:9"])      # saved under the new key

    def test_expire_drops_the_request_and_only_the_guide_entry_record_added(self):
        record.hold(game("espn:1"), added=True)
        record.hold(game("espn:2"), added=False)
        record.hold(game("espn:3", start=NOW + 30 * H), added=True)
        self.store.update(lambda c: c["sports"].update(guide=[
            {"kind": "game", "key": "espn:1"}, {"kind": "game", "key": "espn:2"}, {"kind": "game", "key": "espn:3"},
            {"kind": "league", "key": "l/epl"}]))
        self.assertEqual(sorted(record.expire(self.store, NOW + 6 * H)), ["espn:1", "espn:2"])
        self.assertEqual(list(record.requests(NOW)), ["espn:3"])
        self.assertEqual(self.store.get()["sports"]["guide"], [
            {"kind": "game", "key": "espn:2"}, {"kind": "game", "key": "espn:3"}, {"kind": "league", "key": "l/epl"}])
        self.assertEqual(record.expire(self.store, NOW + 6 * H), [])
