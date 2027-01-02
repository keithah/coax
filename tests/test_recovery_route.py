import os

from app.hub import Hub, Recovery
from tests import test_server_api


class RecoveryRoute(test_server_api.ApiTestCase):
    def test_configured_channel_history(self):
        for name in ("One", "Two"):
            self.store.update(lambda cfg: cfg["channels"].append(test_server_api.configmod.new_channel(cfg, {"name": name})))
        first, second = [channel["id"] for channel in self.store.get()["channels"]]
        path = "/api/status/recovery?channel_id=%s" % second
        self.app.hub = None
        self.assertEqual(self.request("GET", path)[:2], (200, []))

        hub = self.app.hub = Hub(self.store.get)
        hub.history_dir = os.path.join(self.dir, "history")
        totals = dict.fromkeys(Recovery.fields)
        totals.update(covered_stalls=1, covered_seconds=7.5)
        row = dict(t=123, complete=True, recovery=totals)
        hub._write_history(first, dict(row, session_id="other", t=124))
        self.assertEqual(self.request("GET", path)[:2], (200, []))
        hub._write_history(second, dict(row, session_id="playing", status="private"))
        self.assertEqual(self.request("GET", path)[:2], (200, [row]))
