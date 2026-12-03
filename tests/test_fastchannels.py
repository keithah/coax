"""FastChannels provider type: plumbing, default line and direct route."""

import unittest

from tests.test_server_api import ApiTestCase

FC = {"name": "FC", "type": "fastchannels", "server": "http://fc.local:5523"}


class ProviderTypeTests(ApiTestCase):
    def test_create_fastchannels_provider(self):
        status, data, _ = self.request("POST", "/api/providers", FC)
        self.assertEqual(status, 200, data)
        stored = self.store.get()["providers"][0]
        self.assertEqual(stored["type"], "fastchannels")
        self.assertEqual(stored["server"], "http://fc.local:5523")
        self.assertEqual(len(stored["lines"]), 1)
        self.assertEqual(stored["lines"][0]["max_streams"], 0)

    def test_new_fastchannels_provider_is_direct(self):
        status, data, _ = self.request("POST", "/api/providers", FC)
        self.assertEqual(status, 200, data)
        self.assertEqual(self.store.get()["egress"]["assignments"][data["id"]], "direct")

    def test_existing_assignment_kept_on_update(self):
        status, data, _ = self.request("POST", "/api/providers", FC)
        self.assertEqual(status, 200, data)
        pid = data["id"]

        def mutate(cfg):
            cfg["egress"]["endpoints"].append({"id": "e1", "kind": "gluetun", "name": "E", "socks": "127.0.0.1:1080",
                                               "enabled": True, "strikes": 0, "cooldown_until": 0})
            cfg["egress"]["assignments"][pid] = "e1"
        self.store.update(mutate)
        status, data, _ = self.request("PUT", "/api/providers/%s" % pid, {"name": "FC2"})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.store.get()["egress"]["assignments"][pid], "e1")


if __name__ == "__main__":
    unittest.main()
