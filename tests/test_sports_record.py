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

    def test_a_write_failure_is_reported_not_swallowed(self):
        # hold/drop/scheduled must not report a state change that never reached disk (CodeRabbit review,
        # PR #42): the syncer reads the file, and an unsaved job id can never be cancelled.
        def broken(path_, data, mode=0o600):
            raise OSError("read-only file system")
        with mock.patch.object(configmod, "atomic_write", broken):
            with self.assertRaises(OSError):
                record.hold(game("espn:1"), added=True)
            self.assertEqual(record.requests(NOW), {})   # nothing held: the failure was not reported as success
        record.hold(game("espn:1"), added=True)
        with mock.patch.object(configmod, "atomic_write", broken):
            with self.assertRaises(OSError):
                record.scheduled("espn:1", "job-9")
            with self.assertRaises(OSError):
                record.drop("espn:1")
        self.assertIn("espn:1", record.requests(NOW))   # both failures left the stored request untouched

    def test_hold_survives_a_restart_and_ends_with_the_game(self):
        record.hold(game("espn:1"), added=True)
        self.assertEqual(record.requests(NOW), {"espn:1": {
            "state": "held", "start": NOW + 2 * H, "end": NOW + 5 * H, "added": True, "job_id": "", "error": ""}})
        record.hold(dict(game("espn:1"), start=NOW), added=False)      # a second press changes nothing
        self.assertTrue(record.requests(NOW)["espn:1"]["added"])
        self.assertEqual(record.requests(NOW + 5 * H), {})                # over: not listed

    def test_record_request_ends_four_hours_after_the_main_card(self):
        card = dict(game("fight", start=NOW), sport="Combat", teams=[], title="Devin Haney vs Liam Paro",
                    main_start=NOW + 2 * H)
        record.hold(card, added=True)
        self.assertIn("fight", record.requests(NOW + 6 * H - 1))
        self.assertEqual(record.requests(NOW + 6 * H), {})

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

    def test_a_postponed_or_untimed_game_is_kept_past_its_stored_end(self):
        record.hold(game("espn:1"), added=True)                                   # ends NOW + 5 h as stored
        record.hold(dict(game("espn:2", start=NOW), timed=False), added=True)     # untimed: kept 24 h past its noon
        self.assertEqual(record.requests(NOW)["espn:2"]["end"], NOW + 24 * H)
        moved = [game("espn:1", start=NOW + 48 * H), dict(game("espn:2", start=NOW), timed=False)]
        with mock.patch.object(index, "followed", lambda leagues, teams, games=(): [g for g in moved if g["key"] in games]):
            self.assertEqual(record.expire(self.store, NOW + 6 * H), [])
            self.assertEqual(record.requests(NOW + 6 * H)["espn:1"]["end"], NOW + 51 * H)
            self.assertEqual(record.expire(self.store, NOW + 25 * H), ["espn:2"])
