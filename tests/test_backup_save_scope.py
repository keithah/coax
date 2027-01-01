"""A save checks the proposed additions, while a refresh reviews all affected drafts."""

from unittest.mock import patch

from app import backups
from tests.test_server_api import ApiTestCase


class BackupSaveScope(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.refreshed_provider()
        one, two, three = ({"provider": "p1", "stream_id": sid} for sid in "123")
        self.assertEqual(self.request("POST", "/api/channels/bulk-add", {"streams": [one, two]})[0], 200)
        self.pending = {"1": {"backups": [dict(two, checked=False), dict(three, checked=True)]},
                        "2": {"backups": [dict(one, checked=True)]}}
        self.assertEqual(self.request("PUT", "/api/suggestions", {"rev": 0, "pending": self.pending})[0], 200)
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
