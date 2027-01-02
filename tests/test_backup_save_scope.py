"""A save checks the proposed additions, while a refresh reviews all affected drafts."""

from unittest.mock import patch

from app import backups
from tests.test_server_api import ApiTestCase, CATALOG


class BackupSaveScope(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.refreshed_provider()
        one, two, three = ({"provider": "p1", "stream_id": sid} for sid in "123")
        self.assertEqual(self.request("POST", "/api/channels/bulk-add", {"streams": [one, two]})[0], 200)
        self.pending = {"1": {"backups": [dict(two, checked=False), dict(three, checked=True)]},
                        "2": {"backups": [dict(one, checked=True)]}}
        self.assertEqual(self.request("PUT", "/api/suggestions", {"rev": 0, "pending": self.pending})[0], 200)
        self.ref = three
        self.add = {"id": 1, "add_streams": [three]}

    def test_guide_only_still_checks_revision(self):
        with patch.object(backups, "review_candidate", wraps=backups.review_candidate) as review:
            for rev, expected in ((0, 409), (1, 200)):
                body = {"rev": rev, "channels": [{"id": 1, "guide": {"mode": "none"}}]}
                self.assertEqual(self.request("POST", "/api/channels/apply", body)[0], expected)
            review.assert_not_called()

    def test_single_channel_retry_only_checks_added_backup(self):
        with patch.object(backups, "review_candidate", wraps=backups.review_candidate) as review:
            body = {"rev": 1, "channels": [self.add]}
            self.assertEqual(self.request("POST", "/api/channels/apply", body)[0], 200)
            self.assertEqual([call.args[2] for call in review.call_args_list], ["3"])
            review.reset_mock()
            self.app.recheck_backups(refreshed="p1")
            self.assertCountEqual([call.args[2] for call in review.call_args_list], ["1", "2", "3"])

    def test_replace_missing_main_and_add_backup(self):
        self.store.update(lambda cfg: cfg["channels"][0]["streams"][0].update(stream_id="gone"))
        replacement = {"provider": "p1", "stream_id": "2"}
        change = dict(self.add, streams=[replacement], guide={"station_id": "12345"})
        with patch.object(backups, "review_reason", wraps=backups.review_reason) as reason:
            status, _, _ = self.request("POST", "/api/channels/apply", {"rev": 1, "channels": [change]})
        self.assertEqual(status, 200)
        self.assertEqual(reason.call_args.args[0]["guide"]["station_id"], "12345")
        self.assertEqual(self.store.get()["channels"][0]["streams"], [replacement, self.ref])

    def test_replacement_main_conflicts_with_backup(self):
        one, two, three = CATALOG["streams"]
        self.stubs["app.providers.catalog"].next_catalog = dict(
            CATALOG, streams=[one, dict(two, feed={"language": "en"}), dict(three, feed={"language": "es"})])
        self.request("POST", "/api/providers/p1/refresh?wait=1")
        before = self.store.get()["channels"][0].copy()
        change = dict(self.add, streams=[{"provider": "p1", "stream_id": "2"}], guide={"station_id": "12345"})
        status, _, _ = self.request("POST", "/api/channels/apply", {"rev": 1, "channels": [change]})
        self.assertEqual(status, 409)
        self.assertEqual(self.store.get()["channels"][0], before)
        held = self.request("GET", "/api/suggestions")[1]["pending"]["1"]["backups"][1]
        self.assertEqual((held["reason"], held["checked"]), ("Different language", False))

    def apply_after(self, edit, **fields):
        review = self.app.recheck_backups

        def intervene(*args):
            result = review(*args)
            self.store.update(edit)
            return result

        with patch.object(self.app, "recheck_backups", intervene):
            return self.request("POST", "/api/channels/apply", {
                "rev": 1, "channels": [dict(id=1, **fields)]})[0]

    def test_unrelated_edits_survive_backup_save(self):
        def edit(cfg):
            cfg["channels"][1]["name"] = "Updated"
            cfg["providers"][0]["name"] = "Renamed"

        self.assertEqual(self.apply_after(edit, add_streams=[self.ref]), 200)
        cfg = self.store.get()
        self.assertEqual(cfg["channels"][1]["name"], "Updated")
        self.assertEqual(cfg["providers"][0]["name"], "Renamed")
        self.assertIn(self.ref, cfg["channels"][0]["streams"])

    def test_provider_change_invalidates_backup_review_only(self):
        def toggle(cfg):
            provider = cfg["providers"][0]
            provider["enabled"] = not provider.get("enabled", True)

        self.assertEqual(self.apply_after(toggle, add_streams=[self.ref]), 409)
        self.assertNotIn(self.ref, self.store.get()["channels"][0]["streams"])
        self.assertEqual(self.apply_after(toggle, guide={"reviewed": True}), 200)

    def test_commit_holds_locks_but_listener_does_not(self):
        publication = self.stubs["app.providers.catalog"].publication_lock
        observed = []
        write = self.store._write

        def record(stage):
            observed.append((stage, publication._is_owned(), self.app.suggestions_lock.locked()))

        def save(cfg):
            record("write")
            write(cfg)

        self.store.listeners.append(lambda old, new: record("listener"))
        with patch.object(self.store, "_write", save):
            status, _, _ = self.request("POST", "/api/channels/apply", {
                "rev": 1, "channels": [{"id": 1, "add_streams": [self.ref]}]})
        self.assertEqual(status, 200)
        self.assertEqual(observed, [("write", True, True), ("listener", False, False)])
