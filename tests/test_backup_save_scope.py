from unittest import mock

from tests.test_server_api import ApiTestCase


class BackupSaveScope(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.refreshed_provider()
        self.request("POST", "/api/channels/bulk-add", {
            "streams": [{"provider": "p1", "stream_id": sid} for sid in ("1", "2")]})
        self.ref = {"provider": "p1", "stream_id": "3"}
        held = {"1": {"backups": [dict(self.ref, checked=True)]}}
        self.request("PUT", "/api/suggestions", {"rev": 0, "pending": held})

    def apply_after(self, edit, **fields):
        review = self.app.recheck_backups

        def intervene(*args):
            result = review(*args)
            self.store.update(edit)
            return result

        with mock.patch.object(self.app, "recheck_backups", intervene):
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
        with mock.patch.object(self.store, "_write", save):
            status, _, _ = self.request("POST", "/api/channels/apply", {
                "rev": 1, "channels": [{"id": 1, "add_streams": [self.ref]}]})
        self.assertEqual(status, 200)
        self.assertEqual(observed, [("write", True, True), ("listener", False, False)])
