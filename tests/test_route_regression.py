"""Exercise settings, integrations and downloads through the local HTTP server."""

import io
import logging
import tarfile
from unittest.mock import Mock, patch

from tests.test_server_api import ApiTestCase, real_catalog
from app import egress, emby, livetv, server


class RouteRegression(ApiTestCase):
    def api(self, method, path, body=None, expected=200):
        status, data, _ = self.request(method, "/api/" + path, body)
        self.assertEqual(status, expected, (path, data))
        return data

    def test_egress_measure_test_and_apply(self):
        self.api("POST", "egress/test", {}, 400)
        self.add_provider()
        self.add_provider(name="Disabled", enabled=False)
        endpoint = egress.default_endpoint() | dict(id="a", socks="a:1080", control_url="http://a:8000",
                                                    api_key="control-secret", license_key="license-secret")
        self.store.update(lambda cfg: cfg["egress"].update(endpoints=[endpoint]))
        prober = self.app.egress = Mock()
        prober.run_once.return_value = {"measured": 1}
        result = self.api("POST", "egress/test", {"providers": ["p1", 2]})
        prober.run_once.assert_called_once_with(["p1"])
        self.assertEqual(result["report"]["measured"], 1)
        self.assertNotIn("control-secret", str(result))
        self.assertNotIn("license-secret", str(result))

        row = result["egress"]["endpoints"][0]
        body = {"endpoint": dict(row, socks="edited:1080")}
        prober.test.return_value = {"ok": True}
        self.assertTrue(self.api("POST", "egress/endpoint/test", body)["result"]["ok"])
        tested, providers = prober.test.call_args.args
        self.assertEqual(tested["api_key"], "control-secret")
        self.assertEqual([p["id"] for p in providers], ["p1"])
        self.assertEqual(self.store.get()["egress"]["endpoints"][0]["socks"], "a:1080")

        self.hub.streams_on_route = lambda addr: int(addr == "a:1080")
        with patch.object(egress, "apply_location", return_value={"country": "Canada"}) as apply, \
                patch.object(egress, "probe_control", return_value={"city": "Toronto"}) as probe:
            self.api("POST", "egress/apply", body, 400)
            apply.assert_not_called()
            self.hub.streams_on_route = lambda addr: 0
            applied = self.api("POST", "egress/apply", body)
            apply.assert_called_once_with(tested)
            probe.assert_called_once_with(tested)
            self.assertEqual(applied["confirmed"]["city"], "Toronto")

    def test_guide_regions_and_language_choices(self):
        self.assertEqual(self.api("GET", "guide/zap2it")["wanted"], 0)
        languages = self.api("GET", "languages")["languages"]
        self.assertIn("en", next(lang["aliases"] for lang in languages if lang["code"] == "eng"))
        path = "gracenote/tv-lineups"
        self.api("GET", path, expected=400)

        def configure(cfg):
            cfg["gracenote"]["regions"] = [{"country": "USA", "postal": "10001"}]
            cfg["channels_dvr"]["url"] = "http://dvr:8089"

        self.store.update(configure)
        lookup = self.stubs["app.guide.gracenote"].tv_lineups = Mock(return_value=[{"id": "NY"}])
        self.assertEqual(self.api("GET", path)["lineups"], [{"id": "NY"}])
        lookup.assert_called_once_with("http://dvr:8089", [("USA", "10001")])

    def test_emby_lineup(self):
        self.stubs["app.providers.catalog"].atomic_write_json = real_catalog.atomic_write_json
        connector = self.app.emby = emby.Emby(self.store, self.dir)
        self.app.emby_live = livetv.LiveSyncer(self.store, "emby", connector, start=False)
        path = "lineups/main/emby"
        self.assertFalse(self.api("GET", "emby/status")["live"]["enabled"])
        self.assertFalse(self.api("GET", path)["in_server"])
        self.api("POST", path, {}, 400)

        def configure(cfg):
            cfg["server"]["base_url"] = "http://coax:8080"
            cfg["emby"].update(enabled=True, live_enabled=True, url="http://emby:8096", api_key="key")

        self.store.update(configure)
        self.api("POST", path + "/sync", {}, 400)
        self.assertTrue(self.api("POST", path, {})["queued"])
        self.assertTrue(self.store.get()["lineups"][0]["emby"]["added_at"])
        self.assertTrue(self.api("POST", "emby/live/sync", {})["requested"])
        with patch.object(connector, "remove", return_value={"removed": True}) as remove:
            self.assertTrue(self.api("POST", path + "/remove", {})["removed"])
            remove.assert_called_once_with("main")

    def test_jellyfin_quick_connect(self):
        self.assertFalse(self.api("GET", "jellyfin/status")["reachable"])
        self.api("POST", "jellyfin/connect", {}, 503)
        connector = self.app.jellyfin = Mock()
        connector.quick_connect.return_value = {"id": "abc-1", "code": "123456"}
        connector.quick_connect_poll.return_value = {"state": "waiting"}
        session = self.api("POST", "jellyfin/connect", {"url": "http://jelly:8096/"})
        connector.quick_connect.assert_called_once_with("http://jelly:8096")
        self.assertEqual(session["code"], "123456")
        poll = self.api("GET", "jellyfin/connect/" + session["id"])
        connector.quick_connect_poll.assert_called_once_with("abc-1")
        self.assertEqual(poll["state"], "waiting")

    @patch.object(server.Handler, "_net", {"data": None, "at": 0})
    @patch("requests.get")
    def test_network_cache_and_refresh_failure(self, get):
        get.return_value.json.return_value = {"ip": "192.0.2.1", "city": ""}
        first = self.api("GET", "network")
        self.assertEqual(first["ip"], "192.0.2.1")
        self.assertIsNone(first["city"])
        self.assertEqual(self.api("GET", "network"), first)
        get.assert_called_once()
        get.side_effect = TimeoutError("private address")
        failed = self.api("GET", "network?refresh=1")
        self.assertIsNone(failed["ip"])
        self.assertIn("TimeoutError", failed["error"])
        self.assertNotIn("private address", failed["error"])

    def test_backup_download_and_delete(self):
        backup = self.api("POST", "backups", {})
        path = "/api/backups/" + backup["name"]
        status, data, response = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(response.getheader("Content-Type"), "application/gzip")
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertIn(backup["name"], response.getheader("Content-Disposition"))
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            self.assertIn("config.json", archive.getnames())
        self.assertEqual(self.request("DELETE", path)[:2], (200, {"deleted": backup["name"]}))
        for method in ("GET", "DELETE"):
            self.assertEqual(self.request(method, path)[0], 404)

    def test_log_download_and_scrubbed_report(self):
        message = "Checked http://192.0.2.5:8080/test"
        self.app.log_buffer.handle(logging.LogRecord("test", logging.WARNING, "", 1, message, (), None))
        status, raw, response = self.request("GET", "/api/log/download")
        self.assertEqual(status, 200)
        self.assertIn(message.encode(), raw)
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertIn("coax-log-", response.getheader("Content-Disposition"))
        self.api("POST", "report", {"texts": message}, 400)
        report = self.api("POST", "report", {"texts": [message]})
        for text in (report["log"], report["texts"][0]):
            self.assertIn("Checked", text)
            self.assertNotIn("192.0.2.5", text)
