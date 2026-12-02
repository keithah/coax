"""Tests for app.egress: endpoint validation, per-provider assignment, the score, and the round.

No live VPN is involved. A fake SOCKS-side HTTP server stands in for a provider, so the measurement runs against
real sockets with a real requests session, which is the part that can actually break.
"""

import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

_os_environ_skip = os.environ.setdefault("COAX_SKIP_URL_CHECK", "1")

from app import config as configmod
from app import egress as egressmod


class FakePanel(BaseHTTPRequestHandler):
    """Answers like a provider panel: a small body, and a slow mode for the consistency signal."""

    delay = 0.0
    fail = False

    def do_GET(self):  # noqa: N802 - http.server's name
        if FakePanel.fail:
            self.send_response(503)
            self.end_headers()
            return
        if FakePanel.delay:
            time.sleep(FakePanel.delay)
        body = b"x" * 65536
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence
        return


class FakeStore:
    """The smallest ConfigStore the prober needs: get() and update()."""

    def __init__(self, cfg):
        self.cfg = cfg

    def get(self):
        return self.cfg

    def update(self, mutate):
        mutate(self.cfg)


def _server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakePanel)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, "http://127.0.0.1:%d/" % httpd.server_address[1]


class EndpointValidationTest(unittest.TestCase):
    def test_a_local_sidecar_must_use_the_loopback_address(self):
        bad = {"kind": "gluetun", "socks": "192.168.42.50:1080"}
        self.assertIn("loopback", egressmod.validate_endpoint(bad))

    def test_a_message_without_a_port_is_refused(self):
        self.assertIn("host:port", egressmod.validate_endpoint({"kind": "warp", "socks": "127.0.0.1"}))

    def test_an_unknown_kind_is_refused(self):
        self.assertIn("kind must be", egressmod.validate_endpoint({"kind": "openvpn", "socks": "127.0.0.1:1080"}))

    def test_a_good_endpoint_passes(self):
        self.assertIsNone(egressmod.validate_endpoint({"kind": "gluetun", "socks": "127.0.0.1:1080"}))

    def test_a_control_url_must_be_http(self):
        bad = {"kind": "gluetun", "socks": "127.0.0.1:1080", "control_url": "127.0.0.1:8001"}
        self.assertIn("control URL", egressmod.validate_endpoint(bad))

    def test_socks_proxies_resolve_dns_at_the_proxy(self):
        proxies = egressmod.proxies_of("127.0.0.1:1080")
        self.assertEqual(proxies["http"], "socks5h://127.0.0.1:1080")
        self.assertEqual(proxies["https"], "socks5h://127.0.0.1:1080")
        self.assertIsNone(egressmod.proxies_of(None))


class AssignmentTest(unittest.TestCase):
    """Per-provider choice, which is the point of the feature: two providers, two endpoints, no interference."""

    def settings(self, **over):
        base = egressmod.default_settings()
        base.update({
            "enabled": True,
            "endpoints": [
                egressmod.default_endpoint() | {"id": "mullvad", "socks": "127.0.0.1:1080"},
                egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"},
            ],
            "scores": {
                "p1": {"mullvad": {"score": 0.20}, "warp": {"score": 0.40}},
                "p2": {"mullvad": {"score": 0.55}, "warp": {"score": 0.15}},
            },
        })
        base.update(over)
        return base

    def test_each_provider_gets_its_own_best_endpoint(self):
        settings = self.settings()
        self.assertEqual(egressmod.endpoint_for(settings, "p1")[0], "mullvad")
        self.assertEqual(egressmod.endpoint_for(settings, "p2")[0], "warp")

    def test_the_socks_address_follows_the_choice(self):
        self.assertEqual(egressmod.endpoint_for(self.settings(), "p2")[1], "127.0.0.1:1082")

    def test_switched_off_is_direct(self):
        settings = self.settings(enabled=False)
        self.assertEqual(egressmod.endpoint_for(settings, "p1"), ("direct", None))

    def test_auto_moves_to_the_next_measured_endpoint(self):
        settings = self.settings()
        settings["endpoints"][0]["enabled"] = False
        # mullvad is off; warp was measured for p1 too, so auto uses it rather than dropping to direct.
        self.assertEqual(egressmod.endpoint_for(settings, "p1")[0], "warp")

    def test_direct_when_no_endpoint_can_be_used(self):
        settings = self.settings()
        for endpoint in settings["endpoints"]:
            endpoint["enabled"] = False
        self.assertEqual(egressmod.endpoint_for(settings, "p1"), ("direct", None))

    def test_an_unmeasured_endpoint_is_never_chosen(self):
        settings = self.settings()
        settings["scores"] = {"p1": {"mullvad": {"score": 0.2}}}     # warp has no score for p1
        settings["endpoints"][0]["enabled"] = False                   # the only measured one is off
        # warp was never measured against p1, so it is not a candidate: direct is the honest answer.
        self.assertEqual(egressmod.endpoint_for(settings, "p1"), ("direct", None))

    def test_a_cooling_endpoint_is_skipped(self):
        settings = self.settings()
        settings["endpoints"][0]["cooldown_until"] = time.time() + 300
        # the cooling endpoint is not used; the next measured one is.
        self.assertEqual(egressmod.endpoint_for(settings, "p1")[0], "warp")

    def test_a_cooling_endpoint_with_nothing_else_is_direct(self):
        settings = self.settings()
        settings["scores"] = {"p1": {"mullvad": {"score": 0.2}}}
        settings["endpoints"][0]["cooldown_until"] = time.time() + 300
        self.assertEqual(egressmod.endpoint_for(settings, "p1"), ("direct", None))

    def test_a_fixed_assignment_is_kept(self):
        settings = self.settings(mode="fixed", assignments={"p1": "warp"})
        self.assertEqual(egressmod.endpoint_for(settings, "p1")[0], "warp")

    def test_an_unmeasured_provider_is_direct(self):
        settings = self.settings()
        self.assertEqual(egressmod.endpoint_for(settings, "nope"), ("direct", None))


class MeasureTest(unittest.TestCase):
    def setUp(self):
        FakePanel.delay = 0.0
        FakePanel.fail = False
        self.httpd, self.url = _server()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_a_responding_path_scores_with_all_four_parts(self):
        detail = egressmod.measure(None, self.url)
        self.assertIn("score", detail)
        self.assertEqual(set(detail["parts"]), {"consistency", "first_byte", "headroom", "recovery"})
        self.assertGreater(detail["mbps"], 0)
        self.assertEqual(detail["requests"], egressmod.PROBE_REQUESTS)
        self.assertGreaterEqual(detail["score"], 0.0)

    def test_the_score_is_worse_when_the_path_is_slower(self):
        fast = egressmod.measure(None, self.url)["score"]
        FakePanel.delay = 0.05
        slow = egressmod.measure(None, self.url)["score"]
        self.assertLess(fast, slow)

    def test_a_dead_endpoint_raises_path_error(self):
        dead = "http://127.0.0.1:1/"       # nothing listens here
        with self.assertRaises(egressmod.PathError):
            egressmod.measure(None, dead)


class RoundTest(unittest.TestCase):
    def setUp(self):
        FakePanel.delay = 0.0
        FakePanel.fail = False
        self.httpd, self.url = _server()
        self.store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": self.url, "enabled": True, "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": ""}],
            },
        })

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_a_round_scores_and_assigns(self):
        prober = egressmod.Prober(self.store)
        report = prober.run_once()
        self.assertIn("p1", report)
        cfg = self.store.get()
        self.assertEqual(cfg["egress"]["assignments"]["p1"], "warp")
        self.assertIsNotNone(cfg["egress"]["scores"]["p1"]["warp"]["score"])

    def test_a_round_does_nothing_while_switched_off(self):
        self.store.cfg["egress"]["enabled"] = False
        report = egressmod.Prober(self.store).run_once()
        self.assertIn("skipped", report)

    def test_a_failed_endpoint_takes_a_strike_instead_of_crashing_the_round(self):
        self.store.cfg["egress"]["endpoints"] = [
            egressmod.default_endpoint() | {"id": "dead", "socks": "127.0.0.1:1"},
        ]
        prober = egressmod.Prober(self.store)
        prober.run_once()
        endpoint = self.store.cfg["egress"]["endpoints"][0]
        self.assertGreaterEqual(endpoint["strikes"], 1)
        # with nothing reaching, the provider stays on direct rather than being pinned to a dead path
        self.assertNotIn("p1", self.store.cfg["egress"]["assignments"])

    def test_hysteresis_keeps_a_small_difference_from_flapping(self):
        settings = egressmod.default_settings()
        settings["scores"] = {"p": {"a": {"score": 0.500}, "b": {"score": 0.490}}}
        self.assertFalse(egressmod._worth_switching(settings, "p", "a", "b"))
        settings["scores"]["p"]["b"]["score"] = 0.300     # a real win
        self.assertTrue(egressmod._worth_switching(settings, "p", "a", "b"))

    def test_a_control_check_is_reported_per_endpoint(self):
        self.store.cfg["egress"]["endpoints"] = [
            egressmod.default_endpoint() | {"id": "gt", "socks": "", "control_url": "http://127.0.0.1:1"},
        ]
        egressmod.Prober(self.store).run_once()
        checks = self.store.cfg["egress"]["checks"]
        self.assertIn("error", checks["gt"])


class ConfigTest(unittest.TestCase):
    def test_a_fresh_config_has_egress_off(self):
        self.assertFalse(configmod.default_config()["egress"]["enabled"])

    def test_an_old_config_gets_the_block_on_load(self):
        old = configmod.default_config()
        del old["egress"]
        self.assertFalse(configmod.migrate(old)["egress"]["enabled"])

    def test_an_endpoint_must_be_reachable_on_the_loopback(self):
        cfg = configmod.default_config()
        cfg["egress"]["endpoints"] = [{"id": "a", "kind": "gluetun", "socks": "10.0.0.5:1080"}]
        with self.assertRaises(configmod.ConfigError):
            configmod.validate(cfg)

    def test_two_endpoints_cannot_share_an_id(self):
        cfg = configmod.default_config()
        row = {"id": "a", "kind": "warp", "socks": "127.0.0.1:1080"}
        cfg["egress"]["endpoints"] = [row, dict(row)]
        with self.assertRaises(configmod.ConfigError):
            configmod.validate(cfg)

    def test_a_valid_block_passes(self):
        cfg = configmod.default_config()
        cfg["egress"]["endpoints"] = [
            {"id": "gt", "kind": "gluetun", "socks": "127.0.0.1:1080"},
            {"id": "warp", "kind": "warp", "socks": "127.0.0.1:1082"},
        ]
        cfg["egress"]["assignments"] = {"p1": "warp"}
        configmod.validate(cfg)

    def test_an_assignment_must_name_a_real_endpoint(self):
        cfg = configmod.default_config()
        cfg["egress"]["assignments"] = {"p1": "ghost"}
        with self.assertRaises(configmod.ConfigError):
            configmod.validate(cfg)


class EgressDefaultTest(unittest.TestCase):
    def test_proxies_are_empty_without_an_endpoint(self):
        # net.proxies_for must be None (a direct connection) when nothing is configured: an upgrade changes nothing.
        from app.providers import net

        self.assertIsNone(net.proxies_for({"enabled": True, "endpoints": [], "active": "direct"}))
        self.assertIsNone(net.proxies_for(None))


if __name__ == "__main__":
    unittest.main()
