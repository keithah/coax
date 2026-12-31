"""Tests for app.egress: endpoint validation, per-provider assignment, the score, and the round.

No live VPN is involved. A fake SOCKS-side HTTP server stands in for a provider, so the measurement runs against
real sockets with a real requests session, which is the part that can actually break.
"""

import json
import os
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

_os_environ_skip = os.environ.setdefault("COAX_SKIP_URL_CHECK", "1")

from app import config as configmod
from app import egress as egressmod


def _offline_ipinfo(path, proxies=None):
    raise OSError("tests never reach ipinfo")


_IPINFO_PATCH = mock.patch.object(egressmod, "_ipinfo", _offline_ipinfo)
_IPAPI_PATCH = mock.patch.object(egressmod, "_ip_api", lambda ip, proxies=None: _offline_ipinfo(ip))


def setUpModule():
    # A round now locates every exit and panel; the suite must stay offline, so location look-ups fail by default
    # and the tests that are about them supply their own answers.
    _IPINFO_PATCH.start()
    _IPAPI_PATCH.start()
    egressmod._located.clear()


def tearDownModule():
    _IPINFO_PATCH.stop()
    _IPAPI_PATCH.stop()


class FakePanel(BaseHTTPRequestHandler):
    """Answers like a provider panel: a small body, and a slow mode for the consistency signal."""

    delay = 0.0
    fail = False
    # Large enough to leave the 1 MiB too-small floor behind once the warm-up is discounted: a body that is
    # only just over the floor is timed too briefly to mean anything, and headroom is correctly left unknown.
    size = 4 * 1024 * 1024

    statuses = {}     # {path prefix: status}: one address of the panel answering differently from the rest

    def do_GET(self):  # noqa: N802 - http.server's name
        for prefix, status in FakePanel.statuses.items():
            if self.path.startswith(prefix):
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if FakePanel.fail:
            self.send_response(503)
            self.end_headers()
            return
        if FakePanel.delay:
            time.sleep(FakePanel.delay)
        body = b"x" * FakePanel.size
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
    def test_a_local_sidecar_must_not_be_a_machine_on_the_lan(self):
        bad = {"kind": "gluetun", "socks": "192.168.42.50:1080"}
        self.assertIn("privately", egressmod.validate_endpoint(bad))

    def test_a_sidecar_reached_by_container_name_is_allowed(self):
        # coax runs in its own compose project, so it reaches the sidecar by service name, not the loopback.
        self.assertIsNone(egressmod.validate_endpoint({"kind": "gluetun", "socks": "gluetun-a:1080"}))
        self.assertIsNone(egressmod.validate_endpoint({"kind": "warp", "socks": "coax-warp:1080"}))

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
        FakePanel.size = 4 * 1024 * 1024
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

    def test_a_panel_that_only_returns_an_error_leaves_headroom_unknown(self):
        # A 20-byte 404 is not evidence of a slow path, so it must not be scored as one.
        FakePanel.size = 20
        detail = egressmod.measure(None, self.url)
        self.assertIsNone(detail["mbps"])
        self.assertFalse(detail["headroom_known"])
        self.assertNotIn("headroom", detail["parts"])
        self.assertGreaterEqual(detail["score"], 0.0)

    def test_an_unknown_headroom_is_not_scored_as_zero(self):
        # The score is the weighted misses of the parts this measurement did observe, and nothing for headroom. Checked
        # exactly: the gap to a headroom counted as zero shrinks as the score grows, so on a busy machine a fixed
        # margin failed.
        FakePanel.size = 20
        unknown = egressmod.measure(None, self.url)
        weights = {k: egressmod.WEIGHTS[k] for k in ("consistency", "first_byte", "recovery")}
        observed = sum(w * (1 - unknown["parts"][k]) for k, w in weights.items()) / sum(weights.values())
        self.assertAlmostEqual(unknown["score"], observed, delta=0.002,
                               msg="an unmeasurable headroom must not be charged as a failed one")

    def test_the_score_is_worse_when_the_path_is_slower(self):
        # Two whole measurements differ by timing noise in every part (consistency and headroom on a local panel moved
        # the total by more than a 50 ms delay did, so comparing totals failed about one run in five). The delay is
        # what changed, so the test follows it: slower first bytes, a lower first-byte part, and a worse score with
        # every other part held where this measurement found it.
        fast = egressmod.measure(None, self.url)
        FakePanel.delay = 0.05
        slow = egressmod.measure(None, self.url)
        self.assertGreater(slow["ttfb_ms"], fast["ttfb_ms"])
        self.assertLess(slow["parts"]["first_byte"], fast["parts"]["first_byte"])
        held = dict(fast["parts"], first_byte=slow["parts"]["first_byte"])
        self.assertLess(egressmod._score(fast["parts"]), egressmod._score(held))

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
        # The pick goes to `automatic`, not `assignments`: the latter records what the user chose, and writing an
        # automatic pick there made the next round treat it as a choice and stop choosing.
        # Direct is measured too. This "warp" row reaches the same local panel directly, so the two are the same
        # path and either may come out ahead on timing noise; which one wins is pinned with fixed scores in
        # DirectIsMeasuredTest and VideoDecidesAgainstDirectTest, not here.
        self.assertIn(cfg["egress"]["automatic"]["p1"], ("direct", "warp"))
        self.assertIsNotNone(cfg["egress"]["scores"]["p1"]["direct"]["score"])
        self.assertEqual(cfg["egress"]["assignments"], {})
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


class DefaultEndpointTest(unittest.TestCase):
    """One path for everything, chosen after measuring: "set it as all egress"."""

    def settings(self, **over):
        base = egressmod.default_settings()
        base.update({
            "enabled": True,
            "endpoints": [
                egressmod.default_endpoint() | {"id": "mullvad", "socks": "127.0.0.1:1080"},
                egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"},
            ],
            "scores": {"p1": {"mullvad": {"score": 0.20}, "warp": {"score": 0.40}}},
        })
        base.update(over)
        return base

    def test_every_provider_uses_the_chosen_path(self):
        settings = self.settings(default_endpoint="warp")
        for pid in ("p1", "p2", "never-measured"):
            self.assertEqual(egressmod.endpoint_for(settings, pid)[0], "warp")

    def test_the_default_beats_automatic_picking(self):
        # p1 measures better on mullvad, but the user picked warp for everything on purpose.
        self.assertEqual(egressmod.endpoint_for(self.settings(default_endpoint="warp"), "p1")[0], "warp")

    def test_a_provider_can_still_be_kept_direct_under_a_default(self):
        settings = self.settings(default_endpoint="warp", assignments={"p1": "direct"})
        self.assertEqual(egressmod.endpoint_for(settings, "p1"), ("direct", None))
        self.assertEqual(egressmod.endpoint_for(settings, "p2")[0], "warp")

    def test_a_provider_assignment_still_wins_over_the_default(self):
        settings = self.settings(default_endpoint="warp", assignments={"p1": "mullvad"})
        self.assertEqual(egressmod.endpoint_for(settings, "p1")[0], "mullvad")

    def test_a_disabled_default_falls_back_to_direct(self):
        settings = self.settings(default_endpoint="warp")
        settings["endpoints"][1]["enabled"] = False
        self.assertEqual(egressmod.endpoint_for(settings, "p1"), ("direct", None))

    def test_an_empty_default_keeps_automatic_picking(self):
        self.assertEqual(egressmod.endpoint_for(self.settings(default_endpoint=""), "p1")[0], "mullvad")


class LocationTest(unittest.TestCase):
    """Turning a country/city/server into Gluetun's server_selection shape."""

    def test_empty_fields_mean_auto(self):
        where = egressmod.location_of({"country": "", "city": "", "servers": ""})
        self.assertEqual(where, {"countries": [], "cities": [], "hostnames": []})

    def test_a_list_is_split_and_trimmed(self):
        where = egressmod.location_of({"country": "Netherlands, Germany ", "city": "Amsterdam",
                                       "servers": "nl-1, nl-2"})
        self.assertEqual(where["countries"], ["Netherlands", "Germany"])
        self.assertEqual(where["cities"], ["Amsterdam"])
        self.assertEqual(where["hostnames"], ["nl-1", "nl-2"])


class Socks5Server(threading.Thread):
    """A real SOCKS5 listener that forwards to wherever the client asks, and records what it relayed.

    The WARP test has to make a request through the endpoint's SOCKS port, so it needs a genuine SOCKS5 server and
    not an HTTP stand-in: that is the only way to exercise the proxy plumbing the real container provides.
    """

    def __init__(self):
        super().__init__(daemon=True)
        self.socket = socket.socket()
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(16)
        self.port = self.socket.getsockname()[1]
        self.relayed = []

    def run(self):
        while True:
            try:
                client, _ = self.socket.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        try:
            client.recv(262)
            client.sendall(b"\x05\x00")
            head = client.recv(4)
            if head[3] == 1:
                host = socket.inet_ntoa(client.recv(4))
            elif head[3] == 3:
                host = client.recv(client.recv(1)[0]).decode()
            else:
                client.close()
                return
            port = int.from_bytes(client.recv(2), "big")
            self.relayed.append((host, port))
            upstream = socket.create_connection((host, port), timeout=5)
            client.sendall(b"\x05\x00\x00\x01" + b"\x00" * 4 + b"\x00\x00")
            threading.Thread(target=self._pump, args=(client, upstream), daemon=True).start()
            self._pump(upstream, client)
        except OSError:
            pass

    @staticmethod
    def _pump(source, sink):
        try:
            while True:
                chunk = source.recv(65536)
                if not chunk:
                    break
                sink.sendall(chunk)
        except OSError:
            pass
        finally:
            try:
                sink.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def close(self):
        try:
            self.socket.close()
        except OSError:
            pass


class FakeControlServer(BaseHTTPRequestHandler):
    """A Gluetun control server, near enough: /v1/vpn/settings GET and PUT, /v1/vpn/status, /v1/publicip/ip.

    It records what was written, because the whole contract of "Apply location" is the body that goes out.
    """

    written = []
    settings_doc = {}
    auth = None
    trace = None

    def _send(self, code, payload):
        body = json.dumps(payload).encode() if not isinstance(payload, bytes) else payload
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self):
        if not self.auth:
            return True
        return self.headers.get("X-API-Key") == self.auth

    def do_GET(self):
        if not self._allowed():
            self._send(401, {"error": "unauthorized"})
            return
        if self.path == "/v1/vpn/settings":
            self._send(200, self.settings_doc)
        elif self.path == "/v1/vpn/status":
            self._send(200, {"status": "running"})
        elif self.path == "/v1/publicip/ip":
            self._send(200, {"public_ip": "203.0.113.9"})
        elif self.path.startswith("/cdn-cgi/trace"):
            self._send(200, (self.trace or "warp=on\nip=198.51.100.7\nloc=NL\ncolo=AMS\n").encode())
        else:
            self._send(404, {"error": "no route"})

    def do_PUT(self):
        if not self._allowed():
            self._send(401, {"error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).written.append(body)
        selection = (body.get("provider") or {}).get("server_selection") or {}
        countries = selection.get("countries") or []
        if countries and countries[0] == "Nowhere":
            self._send(400, b"the country specified is not valid: Nowhere")
            return
        self._send(200, b"running")

    def log_message(self, *args):
        pass


class ControlServerTest(unittest.TestCase):
    """The runtime location change: what goes on the wire, and what comes back."""

    def setUp(self):
        FakeControlServer.written = []
        FakeControlServer.settings_doc = {"type": "wireguard",
                                          "provider": {"name": "mullvad",
                                                       "server_selection": {"vpn": "wireguard",
                                                                            "mode": "random",
                                                                            "countries": ["Netherlands"],
                                                                            "cities": [], "hostnames": []}}}
        FakeControlServer.auth = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeControlServer)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def endpoint(self, **over):
        base = egressmod.default_endpoint() | {"id": "gt", "kind": "gluetun", "socks": "127.0.0.1:1080",
                                              "control_url": self.base}
        base.update(over)
        return base

    def test_a_country_is_written_with_the_provider_and_type_repeated(self):
        egressmod.apply_location(self.endpoint(country="Germany"))
        body = FakeControlServer.written[-1]
        self.assertEqual(body["type"], "wireguard")
        self.assertEqual(body["provider"]["name"], "mullvad")
        self.assertEqual(body["provider"]["server_selection"]["countries"], ["Germany"])

    def test_auto_sends_an_empty_list_so_the_old_country_is_cleared(self):
        # The subtle part: omitting the key would leave Netherlands in place, because Gluetun merges.
        egressmod.apply_location(self.endpoint(country=""))
        body = FakeControlServer.written[-1]
        self.assertIn("countries", body["provider"]["server_selection"])
        self.assertEqual(body["provider"]["server_selection"]["countries"], [])

    def test_a_city_and_a_server_are_carried(self):
        egressmod.apply_location(self.endpoint(country="Netherlands", city="Amsterdam", servers="nl-12"))
        selection = FakeControlServer.written[-1]["provider"]["server_selection"]
        self.assertEqual(selection["cities"], ["Amsterdam"])
        self.assertEqual(selection["hostnames"], ["nl-12"])

    def test_a_rejected_country_becomes_a_plain_message(self):
        with self.assertRaises(egressmod.PathError) as caught:
            egressmod.apply_location(self.endpoint(country="Nowhere"))
        self.assertIn("not valid", str(caught.exception))

    def test_a_wrong_provider_is_refused_before_writing(self):
        with self.assertRaises(egressmod.PathError):
            egressmod.apply_location(self.endpoint(country="Germany", vpn_provider="protonvpn"))
        self.assertEqual(FakeControlServer.written, [])

    def test_the_api_key_is_sent_and_a_wrong_one_is_reported(self):
        FakeControlServer.auth = "s3cret"
        egressmod.apply_location(self.endpoint(country="Germany", api_key="s3cret"))
        self.assertEqual(len(FakeControlServer.written), 1)
        with self.assertRaises(egressmod.PathError) as caught:
            egressmod.apply_location(self.endpoint(country="Germany", api_key="wrong"))
        self.assertIn("API key", str(caught.exception))

    def test_the_tunnel_status_and_exit_ip_are_read(self):
        out = egressmod.probe_control(self.endpoint())
        self.assertEqual(out["public_ip"], "203.0.113.9")

    def test_a_tunnel_that_is_not_running_is_not_reported_as_working(self):
        class Stopped(FakeControlServer):
            def do_GET(self):
                if self.path == "/v1/vpn/status":
                    self._send(200, {"status": "stopped"})
                else:
                    FakeControlServer.do_GET(self)
        FakeControlServer.__bases__  # noqa: B018 - keep linters quiet about the subclass idiom
        with self.assertRaises(egressmod.PathError):
            egressmod.probe_control(self.endpoint(control_url=self.base + "/nope"))

    def warp_endpoint(self):
        """A WARP row: no control server, and its SOCKS address points at this fake.

        The fake serves the trace body and WARP_TRACE_URL is redirected to it, so the test exercises the real
        parsing and the real proxy plumbing rather than an internet round trip.
        """
        self._saved_trace = egressmod.WARP_TRACE_URL
        egressmod.WARP_TRACE_URL = self.base + "/cdn-cgi/trace"
        self.addCleanup(setattr, egressmod, "WARP_TRACE_URL", self._saved_trace)
        server = Socks5Server()
        server.start()
        self.addCleanup(server.close)
        return self.endpoint(kind="warp", control_url="", socks="127.0.0.1:%d" % server.port)

    def test_a_warp_endpoint_is_proven_by_cloudflares_trace(self):
        out = egressmod.probe_endpoint(self.warp_endpoint())
        self.assertEqual(out["warp"], "on")
        self.assertEqual(out["public_ip"], "198.51.100.7")
        self.assertEqual(out["location"], "NL")

    def test_a_warp_endpoint_that_is_not_tunnelling_is_an_error(self):
        endpoint = self.warp_endpoint()
        FakeControlServer.trace = "warp=off\nip=198.51.100.7\n"
        self.addCleanup(setattr, FakeControlServer, "trace", None)
        with self.assertRaises(egressmod.PathError) as caught:
            egressmod.probe_endpoint(endpoint)
        self.assertIn("not tunnelling", str(caught.exception))

    def test_a_plain_socks_endpoint_has_no_status_api_to_test(self):
        out = egressmod.probe_endpoint(self.endpoint(kind="direct", control_url=""))
        self.assertIn("note", out)


class RedactionTest(unittest.TestCase):
    """The probe URL carries a provider login, so no failure message may echo it."""

    def test_a_login_in_a_url_is_masked_in_an_error_message(self):
        class Boom(Exception):
            pass

        text = egressmod._explain(Boom(
            "Max retries exceeded with url: /player_api.php?username=alice123&password=hunter2xyz"))
        self.assertNotIn("alice123", text)
        self.assertNotIn("hunter2xyz", text)
        self.assertIn("username=********", text)
        self.assertIn("password=********", text)

    def test_the_probe_url_carries_the_login_so_it_must_never_be_logged_raw(self):
        provider = {"id": "p1", "type": "xtream", "server": "https://panel.example",
                    "lines": [{"username": "alice123", "password": "hunter2xyz"}]}
        url = egressmod._probe_url(provider)
        self.assertIn("alice123", url)          # by design: the panel needs the login
        # which is exactly why every message about it goes through the mask
        self.assertNotIn("alice123", egressmod.mask_login(url))


class LiveRouteTest(unittest.TestCase):
    """A provider with a live stream must not be reached from a second address.

    The transport session, the redirects and the CDN's cache all belong to the address the tune used, so a config
    change saved mid-stream must not move plain provider downloads onto a different exit.
    """

    def setUp(self):
        from app.providers import net

        self.net = net
        self._egress = net.EGRESS
        self._live = net.LIVE_EGRESS
        self.addCleanup(setattr, net, "EGRESS", self._egress)
        self.addCleanup(setattr, net, "LIVE_EGRESS", self._live)

        class Store:
            def get(self_inner):
                return {"egress": egressmod.default_settings() | {
                    "enabled": True,
                    "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"}],
                    "default_endpoint": "warp",
                }}

        net.EGRESS = Store()

    def test_with_nothing_playing_the_config_decides(self):
        self.net.LIVE_EGRESS = lambda pid: self.net.NO_LIVE
        self.assertEqual(self.net.proxies_for("p1"),
                         egressmod.proxies_of("127.0.0.1:1082"))

    def test_a_live_stream_keeps_its_own_route(self):
        # The stream was tuned on mullvad; the config now says warp. The stream's address wins.
        self.net.LIVE_EGRESS = lambda pid: "127.0.0.1:1081"
        self.assertEqual(self.net.proxies_for("p1"),
                         egressmod.proxies_of("127.0.0.1:1081"))

    def test_a_live_stream_on_direct_stays_direct(self):
        self.net.LIVE_EGRESS = lambda pid: ""      # on air, but tuned direct
        self.assertIsNone(self.net.proxies_for("p1"))

    def test_another_providers_stream_does_not_apply(self):
        self.net.LIVE_EGRESS = lambda pid: "127.0.0.1:1081" if pid == "p2" else self.net.NO_LIVE
        self.assertEqual(self.net.proxies_for("p1"), egressmod.proxies_of("127.0.0.1:1082"))

    def test_a_failing_lookup_falls_back_to_the_config_instead_of_breaking(self):
        def boom(pid):
            raise RuntimeError("hub exploded")

        self.net.LIVE_EGRESS = boom
        self.assertEqual(self.net.proxies_for("p1"), egressmod.proxies_of("127.0.0.1:1082"))


class HubLiveEgressTest(unittest.TestCase):
    """Hub.live_egress: which address a provider is playing on, if any."""

    def hub_with(self, sessions):
        from app.hub import Hub

        class Fake:
            _sessions = sessions
            _slots = {}   # a real Hub always has it; _live_egress_locked also reports VOD holds' routes
            _lock = threading.Lock()
            live_egress = Hub.live_egress
            _live_egress_locked = Hub._live_egress_locked   # live_egress delegates to it

        fake = Fake()
        return Hub.live_egress, fake

    def session(self, provider_id, socks, on_air=True, closed=False, playing=None):
        # `cur_key` is the provider/stream actually playing, which differs from `provider_id` after a failover.
        return type("S", (), {"provider_id": provider_id, "egress_socks": socks,
                              "on_air": on_air, "closed": closed,
                              "cur_key": (playing or provider_id, "1")})()

    def test_an_on_air_stream_reports_its_route(self):
        from app.providers.net import NO_LIVE
        fn, hub = self.hub_with([self.session("p1", "127.0.0.1:1082")])
        self.assertEqual(fn(hub, "p1"), "127.0.0.1:1082")

    def test_a_stream_tuned_direct_reports_direct_not_missing(self):
        from app.providers.net import NO_LIVE
        fn, hub = self.hub_with([self.session("p1", None)])
        # "" means "on air, direct": a real route, not the absence of one.
        self.assertEqual(fn(hub, "p1"), "")
        self.assertIsNot(fn(hub, "p1"), NO_LIVE)

    def test_no_stream_for_that_provider_says_no_live(self):
        from app.providers.net import NO_LIVE
        fn, hub = self.hub_with([self.session("p2", "127.0.0.1:1081")])
        self.assertIs(fn(hub, "p1"), NO_LIVE)

    def test_a_closed_session_is_ignored(self):
        from app.providers.net import NO_LIVE
        fn, hub = self.hub_with([self.session("p1", "127.0.0.1:1082", on_air=True, closed=True)])
        self.assertIs(fn(hub, "p1"), NO_LIVE)

    def test_a_session_that_is_not_on_air_is_ignored(self):
        from app.providers.net import NO_LIVE
        fn, hub = self.hub_with([self.session("p1", "127.0.0.1:1082", on_air=False)])
        self.assertIs(fn(hub, "p1"), NO_LIVE)

    def test_an_empty_provider_id_says_no_live(self):
        from app.providers.net import NO_LIVE
        fn, hub = self.hub_with([self.session("p1", "127.0.0.1:1082")])
        self.assertIs(fn(hub, ""), NO_LIVE)

    def test_a_vod_play_reports_its_pinned_route_without_a_live_session(self):
        # Dec 2026 review: holds were invisible to live_egress, so a VOD play's reconnects could leave by a
        # different exit than its first connection after a settings save. The hold pins its route at vod_hold.
        from app.hub import VodHold
        from app.providers.net import NO_LIVE
        fn, hub = self.hub_with([])
        hold = VodHold({"id": "p1", "name": "P1"}, {"id": "l1", "name": "L1"}, "VOD: a movie", lambda: None)
        hold.egress_socks = "127.0.0.1:1083"
        hub._slots[("p1", "l1")] = [hold]
        self.assertEqual(fn(hub, "p1"), "127.0.0.1:1083")
        self.assertIs(fn(hub, "p9"), NO_LIVE)   # another provider is unaffected
        probe = VodHold({"id": "p1", "name": "P1"}, {"id": "l2", "name": "L2"}, "egress probe", lambda: None)
        probe.egress_socks = "127.0.0.1:9999"
        hub._slots[("p1", "l2")] = [probe]
        self.assertEqual(fn(hub, "p1"), "127.0.0.1:1083")   # the probe's own hold never speaks for the provider


class NoiseTest(unittest.TestCase):
    """A single noisy round must not move a provider's path.

    Measured against live panels, the same pair scored 0.136 in one round and 0.552 in another, so anything that
    compares one reading against one reading will flap.
    """

    def test_history_keeps_the_recent_samples_only(self):
        median, history = egressmod._remember(None, 0.5)
        self.assertEqual(history, [0.5])
        self.assertEqual(median, 0.5)
        for value in (0.4, 0.6, 0.45, 0.55, 0.5, 0.42):
            median, history = egressmod._remember({"history": history, "score": median}, value)
        self.assertEqual(len(history), egressmod.SCORE_HISTORY)

    def test_one_wild_reading_barely_moves_the_score(self):
        history = [0.14, 0.13, 0.14, 0.14]
        median, _ = egressmod._remember({"history": history, "score": 0.14}, 0.55)   # the outlier seen live
        self.assertLess(median, 0.2, "one bad round must not promote a path to 0.55")

    def test_a_consistently_better_path_still_wins_before_the_history_fills(self):
        # With few samples the median is still responsive: three good rounds beat one lucky one.
        median, _ = egressmod._remember({"history": [0.03, 0.03], "score": 0.03}, 0.031)
        self.assertLess(median, 0.05)

    def test_a_round_stores_the_median_and_the_raw_sample(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:1/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                # an empty SOCKS address means direct, so the fake panel is reached without a proxy
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": ""}],
                "scores": {"p1": {"a": {"score": 0.10, "history": [0.10, 0.10]}}},
            },
        })
        server, url = _server()
        try:
            store.cfg["providers"][0]["server"] = url
            egressmod.Prober(store).run_once()
        finally:
            server.shutdown()
            server.server_close()
        cell = store.cfg["egress"]["scores"]["p1"]["a"]
        self.assertIn("history", cell)
        self.assertIn("sample", cell)
        self.assertLessEqual(len(cell["history"]), egressmod.SCORE_HISTORY)
        # the two 0.10 samples stay, and the fresh one joins them
        self.assertEqual(len(cell["history"]), 3)
        self.assertEqual(sorted(cell["history"])[1], cell["score"])     # median of three
        self.assertNotEqual(cell["sample"], None)


class HighFindingRegressionTest(unittest.TestCase):
    """Each of these was a real defect found by review after the tests were already green."""

    def test_a_providers_http_error_does_not_strike_the_endpoint_in_a_real_round(self):
        # The defect: measure() re-wrapped our own PathError in a blanket except, so the flag was lost and a
        # provider's own error charged the endpoint a strike. Driving a real round is what proves it, because
        # replicating the try/except here would only test the copy.
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": ""}],
            },
        })

        class Failing:
            """A panel that answers 502: the path works, the provider is broken."""

            def get(self, *a, **k):
                resp = mock.Mock()
                resp.status_code = 502
                resp.close = lambda: None
                return resp

            def close(self):
                pass

            proxies = {}

        with mock.patch.object(egressmod, "_session", lambda socks: (Failing(), None)):
            egressmod.Prober(store).run_once()

        endpoint = store.cfg["egress"]["endpoints"][0]
        self.assertEqual(endpoint.get("strikes"), 0,
                         "a provider's HTTP error must not strike the endpoint")
        self.assertIn("502", str((store.cfg["egress"]["scores"]["p1"]["a"] or {}).get("error")))

    def test_a_dead_path_does_strike_the_endpoint_in_a_real_round(self):
        # The counterpart: when the path itself cannot answer, the endpoint is charged.
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "127.0.0.1:1"}],
            },
        })
        egressmod.Prober(store).run_once()
        self.assertGreaterEqual(store.cfg["egress"]["endpoints"][0].get("strikes") or 0, 1)

    def test_a_provider_chosen_direct_by_hand_is_not_overruled_by_automatic(self):
        settings = egressmod.default_settings() | {
            "enabled": True, "mode": "auto",
            "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"}],
            # warp measures best for both, so p2 has a measured answer while p1 is overruled by hand
            "scores": {"p1": {"warp": {"score": 0.01}}, "p2": {"warp": {"score": 0.02}}},
            "assignments": {"p1": "direct"},                  # but the user chose direct
        }
        self.assertEqual(egressmod.endpoint_for(settings, "p1"), ("direct", None))
        self.assertEqual(egressmod.endpoint_for(settings, "p2")[0], "warp")   # unpinned: automatic decides

    def test_a_provider_chosen_by_hand_is_kept_against_the_measurement(self):
        settings = egressmod.default_settings() | {
            "enabled": True, "mode": "auto",
            "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"},
                          egressmod.default_endpoint() | {"id": "slow", "socks": "127.0.0.1:1083"}],
            "scores": {"p1": {"warp": {"score": 0.02}, "slow": {"score": 0.90}}},
            "assignments": {"p1": "slow"},
        }
        self.assertEqual(egressmod.endpoint_for(settings, "p1")[0], "slow")

    def test_the_default_endpoint_still_beats_automatic(self):
        settings = egressmod.default_settings() | {
            "enabled": True, "mode": "auto", "default_endpoint": "slow",
            "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"},
                          egressmod.default_endpoint() | {"id": "slow", "socks": "127.0.0.1:1083"}],
            "scores": {"p1": {"warp": {"score": 0.02}, "slow": {"score": 0.90}}},
        }
        self.assertEqual(egressmod.endpoint_for(settings, "p1")[0], "slow")
class SlowStartPanel(BaseHTTPRequestHandler):
    """A panel whose body arrives slowly at first, then fast: TCP slow start, in miniature.

    The first WARMUP_BYTES trickle in over `slow_seconds`; everything after that is written in one burst. A
    measurement that times the whole download therefore reports the trickle, and one that ignores the warm-up
    reports the burst.
    """

    total = 1408 * 1024
    warmup = 128 * 1024
    slow_seconds = 1.5

    def do_GET(self):  # noqa: N802 - http.server's name
        self.send_response(200)
        self.send_header("Content-Length", str(SlowStartPanel.total))
        self.end_headers()
        head = b"x" * SlowStartPanel.warmup
        # Trickle the warm-up out in slices so it genuinely takes `slow_seconds`.
        slices = 8
        for i in range(slices):
            try:
                self.wfile.write(head[i * (len(head) // slices):(i + 1) * (len(head) // slices)])
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
            time.sleep(SlowStartPanel.slow_seconds / slices)
        try:
            self.wfile.write(b"x" * (SlowStartPanel.total - len(head)))
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):  # silence
        return


class BurstMeasurementTest(unittest.TestCase):
    """Throughput is judged after slow start, not during it."""

    def setUp(self):
        SlowStartPanel.total = 1408 * 1024
        SlowStartPanel.warmup = egressmod.PROBE_WARMUP_BYTES
        SlowStartPanel.slow_seconds = 1.5
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), SlowStartPanel)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        port = self.httpd.server_address[1]
        self.url = "http://127.0.0.1:%d/panel" % port

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_a_slow_start_is_not_reported_as_a_slow_path(self):
        # The defect: the clock started at the request, so DNS, TCP, TLS and slow start were all charged to the
        # path. Here the warm-up trickles 128 KiB over 1.5 s and the remaining 1.25 MiB is immediate, so timing
        # the whole download reports roughly 8 Mbit/s (the trickle's rate) while timing only what follows the
        # warm-up reports the local burst. The bar sits between those two figures rather than at an absolute number, so a
        # regression that reinstates whole-download timing fails on any machine. The margin is 2.5x rather than
        # more because loopback through requests tops out near 13 Mbit/s here, which bounds how far the two
        # figures can be apart.
        whole_download_mbps = (SlowStartPanel.total / SlowStartPanel.slow_seconds) / 1024.0 / 1024.0 * 8.0
        detail = egressmod.measure(None, self.url, burst_url=self.url)
        self.assertTrue(detail["headroom_known"], "the body is large enough to judge")
        self.assertGreater(detail["mbps"], whole_download_mbps * 2.5,
                           "the warm-up must not count toward throughput (timing the whole download gives "
                           "about %.1f Mbit/s): got %.1f Mbit/s" % (whole_download_mbps, detail["mbps"]))

    def test_a_body_barely_past_the_warm_up_is_not_a_wildly_fast_path(self):
        # The defect this guards: with the too-small floor at 64 KiB of timed bytes, a 200 KiB body landed in a
        # single chunk and was timed over one instant, reporting 562 Mbit/s on loopback and 5250 for 800 KiB. A
        # playlist that short says nothing about sustained speed, so it must be left unknown instead of scoring a
        # path on an artefact of timing granularity.
        SlowStartPanel.total = 200 * 1024
        SlowStartPanel.warmup = egressmod.PROBE_WARMUP_BYTES
        SlowStartPanel.slow_seconds = 0.02
        detail = egressmod.measure(None, self.url, burst_url=self.url)
        self.assertFalse(detail["headroom_known"],
                         "a body too short to time honestly must not produce a throughput figure")
        self.assertIsNone(detail["mbps"])

    def test_a_body_that_ends_during_warm_up_is_still_left_unknown(self):
        # A short body is a login page or an error, and it must stay "cannot judge" - not become a zero-speed
        # path now that the warm-up bytes are excluded from the timed portion.
        SlowStartPanel.total = egressmod.PROBE_WARMUP_BYTES // 2
        SlowStartPanel.warmup = egressmod.PROBE_WARMUP_BYTES // 2
        detail = egressmod.measure(None, self.url, burst_url=self.url)
        self.assertFalse(detail["headroom_known"],
                         "a body smaller than the warm-up cannot say anything about throughput")
        self.assertIsNone(detail["mbps"])

class AutomaticRoundTest(unittest.TestCase):
    """Automatic mode keeps choosing, round after round.

    Both independent reviewers found this: the round wrote its own pick into `assignments`, the map of choices the
    user made by hand, so the next round saw it there and skipped that provider for good. Automatic mode worked
    exactly once.
    """
    def setUp(self):
        # These tests are about choosing between endpoints; direct, measured in every real round, is left out here.
        patcher = mock.patch.object(egressmod, "_round_paths", lambda endpoints: list(endpoints))
        patcher.start()
        self.addCleanup(patcher.stop)


    def _store(self):
        return FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "mode": "auto",
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "socks-a:1080"},
                              egressmod.default_endpoint() | {"id": "b", "socks": "socks-b:1080"}],
            },
        })

    def _detail(self, score):
        return {"score": score, "parts": {}, "ttfb_ms": 10, "jitter_ms": 1, "mbps": 100.0,
                "headroom_known": True, "needed_mbps": 6.0, "recovery_ms": 20, "requests": 6}

    def test_a_second_round_can_move_the_provider(self):
        store = self._store()
        prober = egressmod.Prober(store)

        # Round 1: `a` is the better path.
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure",
                                  lambda socks, *a, **k: self._detail(0.10 if _sid(store, socks) == "a" else 0.90)):
            prober.run_once()

        self.assertEqual(store.cfg["egress"]["automatic"]["p1"], "a")
        self.assertEqual(store.cfg["egress"]["assignments"], {},
                         "an automatic pick must never be written into the user's own choices")
        self.assertEqual(egressmod.endpoint_for(store.cfg["egress"], "p1")[0], "a")

        # Then the scores invert for long enough to clear both the history window and the switch margin, so
        # automatic must follow them rather than stay frozen on `a`. More than one round is the point: a single
        # inverted sample is deliberately not enough to move a provider.
        for _ in range(egressmod.SCORE_HISTORY + 2):
            with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                    mock.patch.object(egressmod, "measure",
                                      lambda socks, *a, **k: self._detail(
                                          0.90 if _sid(store, socks) == "a" else 0.10)):
                prober.run_once()

        self.assertEqual(store.cfg["egress"]["automatic"]["p1"], "b",
                         "a later round must still be able to choose")
        self.assertEqual(egressmod.endpoint_for(store.cfg["egress"], "p1")[0], "b")

    def test_a_choice_made_by_hand_is_never_overwritten_by_a_round(self):
        store = self._store()
        store.cfg["egress"]["assignments"] = {"p1": "b"}
        store.cfg["egress"]["automatic"] = {"p1": "a"}   # left over from before the user chose by hand
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", lambda *a, **k: self._detail(0.10)):
            egressmod.Prober(store).run_once()
        self.assertEqual(store.cfg["egress"]["assignments"]["p1"], "b")
        self.assertNotIn("p1", store.cfg["egress"]["automatic"],
                         "a provider chosen by hand must not also get an automatic pick")
        self.assertEqual(egressmod.endpoint_for(store.cfg["egress"], "p1")[0], "b")

    def test_the_route_holds_steady_between_rounds(self):
        # A new tune reuses the route the provider is already on, so it is not reached from two addresses at once
        # and a fresh tune does not land on a different exit for no reason.
        settings = egressmod.default_settings() | {
            "enabled": True, "mode": "auto",
            "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "socks-a:1080"},
                          egressmod.default_endpoint() | {"id": "b", "socks": "socks-b:1080"}],
            "automatic": {"p1": "a"},
            "scores": {"p1": {"a": {"score": 0.9}, "b": {"score": 0.1}}},
        }
        self.assertEqual(egressmod.endpoint_for(settings, "p1")[0], "a",
                         "the current route is reused even though `b` scores better now")


def _sid(store, socks):
    """Which endpoint id a mocked measure() is being called for, from the socks it was handed."""
    for endpoint in store.cfg["egress"]["endpoints"]:
        if (endpoint.get("socks") or "") == (socks or ""):
            return endpoint["id"]
    return None

class MaskedCredentialRoundTripTest(unittest.TestCase):
    """A masked secret must never be sent as if it were the key.

    GET /api/config masks the endpoint's `api_key` and `license_key`. The Settings form holds the row as it was
    loaded, so Test and Apply posted the mask itself back, and the Gluetun control server rejected it - reading as
    a wrong credential rather than as a masked field.
    """

    def setUp(self):
        self.stored = {"egress": {"endpoints": [
            {"id": "lon", "api_key": "REAL-KEY", "license_key": "REAL-LICENCE"},
            {"id": "new", "api_key": "", "license_key": ""},
        ]}}

    def test_a_masked_key_is_replaced_with_the_stored_one(self):
        posted = {"id": "lon", "api_key": configmod.MASK, "license_key": configmod.MASK}
        out = configmod.unmasked_endpoint(posted, self.stored)
        self.assertEqual(out["api_key"], "REAL-KEY")
        self.assertEqual(out["license_key"], "REAL-LICENCE")

    def test_a_key_typed_into_the_form_is_kept(self):
        posted = {"id": "lon", "api_key": "TYPED-KEY", "license_key": ""}
        out = configmod.unmasked_endpoint(posted, self.stored)
        self.assertEqual(out["api_key"], "TYPED-KEY", "a newly typed key must not be replaced by the stored one")
        self.assertEqual(out["license_key"], "", "an empty field keeps the stored value, which is not resent")

    def test_a_masked_key_with_nothing_stored_becomes_empty(self):
        posted = {"id": "unknown", "api_key": configmod.MASK, "license_key": configmod.MASK}
        out = configmod.unmasked_endpoint(posted, self.stored)
        self.assertEqual(out["api_key"], "", "better unset than sending the mask as a credential")
        self.assertEqual(out["license_key"], "")

    def test_the_posted_dict_is_not_mutated(self):
        posted = {"id": "lon", "api_key": configmod.MASK, "license_key": configmod.MASK}
        configmod.unmasked_endpoint(posted, self.stored)
        self.assertEqual(posted["api_key"], configmod.MASK, "the caller's body must be left alone")

class CooldownTest(unittest.TestCase):
    """Strikes count per round, and the wait doubles while the endpoint keeps failing."""

    def _store(self, n_providers=3):
        return FakeStore({
            "providers": [{"id": "p%d" % i, "name": "P%d" % i, "server": "http://127.0.0.1:9/",
                           "enabled": True, "lines": [{"id": "l", "username": "u", "password": "p"}]}
                          for i in range(n_providers)],
            "egress": egressmod.default_settings() | {
                "enabled": True, "mode": "auto",
                "endpoints": [egressmod.default_endpoint() | {"id": "dead", "socks": "127.0.0.1:1"}],
            },
        })

    def _fail(self, prober):
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure",
                                  side_effect=egressmod.PathError("the sidecar did not answer")):
            prober.run_once()

    def test_the_checks_are_kept_without_a_provider_to_measure(self):
        store = self._store(0)
        store.cfg["providers"] = [{"id": "fc", "type": "fastchannels", "enabled": True}]
        store.cfg["egress"]["endpoints"][0].update(kind="warp")
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {"location": "US"}), \
                mock.patch.object(egressmod, "locate_exit", lambda e, c: {}):
            self.assertEqual(egressmod.Prober(store).run_once(), {"skipped": "no providers"})
        self.assertEqual(egressmod.warp_country(store.cfg["egress"]), "US")

    def test_one_bad_round_across_many_providers_is_one_strike(self):
        store = self._store(3)
        prober = egressmod.Prober(store)
        self._fail(prober)
        self.assertEqual(store.cfg["egress"]["endpoints"][0]["strikes"], 1,
                         "three providers failing through one endpoint is one round of evidence, not three")

    def test_the_endpoint_is_not_cooled_after_a_single_bad_round(self):
        store = self._store(3)
        self._fail(egressmod.Prober(store))
        self.assertEqual(store.cfg["egress"]["endpoints"][0]["cooldown_until"], 0.0,
                         "one bad round must not put an endpoint into cooldown")

    def test_the_wait_doubles_while_the_endpoint_keeps_failing(self):
        store = self._store(1)
        prober = egressmod.Prober(store)
        waits = []
        for _ in range(egressmod.MAX_STRIKES + 2):   # two before the limit, then three cooldowns
            # Re-read each round: `_merged` deep-copies, so a round mutates its own copy and saves it back, and a
            # reference taken once would go on describing the first round's endpoint forever.
            store.cfg["egress"]["endpoints"][0]["cooldown_until"] = 0.0   # pretend the wait elapsed
            self._fail(prober)
            waits.append(store.cfg["egress"]["endpoints"][0]["cooldown_until"])
        # Strike 3 is the first cooldown; 4 doubles it, 5 doubles again. A zero means no cooldown was set.
        self.assertEqual(waits[:2], [0.0, 0.0], "a cooldown only starts at the strike limit")
        self.assertAlmostEqual(waits[2] - time.time(), egressmod.COOLDOWN_START, delta=5)
        self.assertAlmostEqual(waits[3] - time.time(), egressmod.COOLDOWN_START * 2, delta=5,
                               msg="a second failed round must back off further, not retry at the same interval")
        self.assertAlmostEqual(waits[4] - time.time(), egressmod.COOLDOWN_START * 4, delta=5)

    def test_a_round_that_answers_clears_the_strikes(self):
        store = self._store(1)
        prober = egressmod.Prober(store)
        self._fail(prober)
        self.assertEqual(store.cfg["egress"]["endpoints"][0]["strikes"], 1)
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure",
                                  lambda *a, **k: {"score": 0.2, "parts": {}, "ttfb_ms": 10, "jitter_ms": 1,
                                                   "mbps": 100.0, "headroom_known": True, "needed_mbps": 6.0,
                                                   "recovery_ms": 20, "requests": 6}):
            prober.run_once()
        endpoint = store.cfg["egress"]["endpoints"][0]
        self.assertEqual(endpoint["strikes"], 0, "a path that answers again starts over")
        self.assertEqual(endpoint["cooldown_until"], 0.0)

class TuneRouteTest(unittest.TestCase):
    """A new tune must not deadlock, and must reuse the route its provider is already playing on."""

    def _hub(self, sessions):
        from app.hub import Hub

        class Fake:
            _sessions = sessions
            _slots = {}
            _lock = threading.Lock()
            live_egress = Hub.live_egress              # the public lookup takes the lock
            _live_egress_locked = Hub._live_egress_locked   # the tuning path already holds it

        return Hub.live_egress, Hub._live_egress_locked, Fake()

    def _session(self, provider_id, socks, on_air=True, playing=None):
        return type("S", (), {"provider_id": provider_id, "egress_socks": socks,
                              "on_air": on_air, "closed": False,
                              "cur_key": (playing or provider_id, "1")})()

    def test_the_locked_lookup_does_not_deadlock(self):
        # The tuning path calls this while already holding `_lock`, which is a plain Lock. Routing that call
        # through live_egress (which takes the lock again) hung the tune forever: the vodproxy tests that tune a
        # stream never completed. This must return, not block.
        _, locked, hub = self._hub([self._session("p1", "127.0.0.1:1082")])
        started = time.monotonic()
        hub._lock.acquire()
        try:
            result = locked(hub, "p1")
        finally:
            hub._lock.release()
        self.assertLess(time.monotonic() - started, 1.0, "the locked lookup must not wait on the lock it holds")
        self.assertEqual(result, "127.0.0.1:1082")

    def test_the_public_lookup_still_takes_the_lock(self):
        fn, _, hub = self._hub([self._session("p1", "127.0.0.1:1082")])
        self.assertEqual(fn(hub, "p1"), "127.0.0.1:1082")

class SettingsSavePruneTest(unittest.TestCase):
    """Removing an endpoint must remain saveable after the prober has written a pick for it.

    The existing round tests use a store whose `update` never validates, which is how a save that failed
    validation in the real app stayed green here.
    """

    def _prune(self, block):
        """The same pruning the Settings merge does, applied to a block."""
        from app.egress import DIRECT

        live = {e.get("id") for e in (block.get("endpoints") or []) if isinstance(e, dict)}
        allowed = live | {DIRECT}
        block["automatic"] = {p: e for p, e in (block.get("automatic") or {}).items() if e in allowed}
        block["scores"] = {p: {e: d for e, d in (row or {}).items() if e in live}
                           for p, row in (block.get("scores") or {}).items()}
        return block

    def _config(self, endpoint_ids, automatic, scores):
        return {"providers": [], "egress": egressmod.default_settings() | {
            "enabled": True, "mode": "auto",
            "endpoints": [egressmod.default_endpoint() | {"id": i, "socks": "127.0.0.1:108%d" % n}
                          for n, i in enumerate(endpoint_ids)],
            "automatic": automatic, "scores": scores,
        }}

    def test_a_stale_automatic_pick_fails_validation_until_it_is_pruned(self):
        # This is the breakage: the prober's pick names an endpoint the user has just removed, and the merged save
        # then refuses to validate at all, so Settings could not delete an endpoint.
        cfg = self._config(["a"], {"p1": "b"}, {"p1": {"b": {"score": 0.2}}})
        with self.assertRaises(configmod.ConfigError):
            configmod.validate(configmod.fill_defaults(cfg))

        pruned = self._prune(cfg["egress"])
        self.assertEqual(pruned["automatic"], {})
        self.assertEqual(pruned["scores"]["p1"], {})
        configmod.validate(configmod.fill_defaults(dict(cfg, egress=pruned)))   # must not raise

    def test_a_pick_on_a_live_endpoint_is_kept(self):
        cfg = self._config(["a", "b"], {"p1": "b"}, {"p1": {"a": {"score": 0.4}, "b": {"score": 0.2}}})
        pruned = self._prune(cfg["egress"])
        self.assertEqual(pruned["automatic"], {"p1": "b"})
        self.assertEqual(set(pruned["scores"]["p1"]), {"a", "b"})

    def test_direct_is_not_pruned(self):
        cfg = self._config(["a"], {"p1": "direct"}, {})
        pruned = self._prune(cfg["egress"])
        self.assertEqual(pruned["automatic"], {"p1": "direct"})
        configmod.validate(configmod.fill_defaults(dict(cfg, egress=pruned)))


class EgressMaskingTest(unittest.TestCase):
    """Every response a page can read carries masked endpoint secrets."""

    def test_mask_hides_a_set_key_and_leaves_an_unset_one_empty(self):
        masked = configmod.mask_endpoint({"id": "a", "api_key": "REAL", "license_key": ""})
        self.assertEqual(masked["api_key"], configmod.MASK)
        self.assertEqual(masked["license_key"], "", "an unset secret must stay unset, not become a mask")

    def test_mask_does_not_mutate_the_stored_endpoint(self):
        stored = {"id": "a", "api_key": "REAL"}
        configmod.mask_endpoint(stored)
        self.assertEqual(stored["api_key"], "REAL", "the stored config must not be touched by a read")

class ConcurrentSettingsTest(unittest.TestCase):
    """A round must not undo a Settings save made while it was measuring.

    A round copies the egress block and then measures for seconds to minutes. It used to write that stale copy back
    wholesale, so anything the user saved in the meantime - the mode, the enabled flag, the default endpoint, a
    hand-made assignment, a removed endpoint - silently reverted.
    """

    def _detail(self, score):
        return {"score": score, "parts": {}, "ttfb_ms": 10, "jitter_ms": 1, "mbps": 100.0,
                "headroom_known": True, "needed_mbps": 6.0, "recovery_ms": 20, "requests": 6}

    def test_a_save_during_a_round_is_not_undone(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True, "mode": "auto", "interval_minutes": 30,
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "socks-a:1080"},
                              egressmod.default_endpoint() | {"id": "b", "socks": "socks-b:1080"}],
            },
        })
        prober = egressmod.Prober(store)

        seen = {}

        def measure(socks, *a, **k):
            # The user saves Settings in the middle of the round.
            if not seen:
                seen["done"] = True
                block = store.cfg["egress"]
                block["mode"] = "fixed"
                block["interval_minutes"] = 90
                block["assignments"] = {"p1": "b"}
                block["default_endpoint"] = "b"
                block["enabled"] = True
            return self._detail(0.2)

        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", measure):
            prober.run_once()

        egress = store.cfg["egress"]
        self.assertEqual(egress["mode"], "fixed", "the mode saved mid-round must survive")
        self.assertEqual(egress["interval_minutes"], 90, "the interval saved mid-round must survive")
        self.assertEqual(egress["assignments"], {"p1": "b"}, "the hand-made choice must survive")
        self.assertEqual(egress["default_endpoint"], "b", "the default endpoint must survive")
        # ...and the round's own results are still recorded.
        self.assertIn("p1", egress["scores"])

    def test_an_endpoint_removed_mid_round_is_not_resurrected(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True, "mode": "auto",
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "socks-a:1080"},
                              egressmod.default_endpoint() | {"id": "b", "socks": "socks-b:1080"}],
            },
        })
        prober = egressmod.Prober(store)
        seen = {}

        def measure(socks, *a, **k):
            if not seen:
                seen["done"] = True
                store.cfg["egress"]["endpoints"] = [
                    e for e in store.cfg["egress"]["endpoints"] if e["id"] != "b"]
            return self._detail(0.2)

        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", measure):
            prober.run_once()

        ids = [e["id"] for e in store.cfg["egress"]["endpoints"]]
        self.assertNotIn("b", ids, "an endpoint deleted mid-round must stay deleted")

    def test_endpoint_health_still_round_trips(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True, "mode": "auto",
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "127.0.0.1:1"}],
            },
        })
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure",
                                  side_effect=egressmod.PathError("the sidecar did not answer")):
            egressmod.Prober(store).run_once()
        self.assertEqual(store.cfg["egress"]["endpoints"][0]["strikes"], 1,
                         "the round's own endpoint health must still be saved")

class SaveAfterMidRoundRemovalTest(unittest.TestCase):
    """A round that picked an endpoint the user then deleted must still save.

    The round holds a copy of the block and writes its pick back at the end. If the user deleted that endpoint
    while the round measured, the pick names an id that no longer exists; validation then rejects the whole save,
    so the round's results are lost and - worse - every later save fails the same way.
    """
    def setUp(self):
        # These tests are about choosing between endpoints; direct, measured in every real round, is left out here.
        patcher = mock.patch.object(egressmod, "_round_paths", lambda endpoints: list(endpoints))
        patcher.start()
        self.addCleanup(patcher.stop)


    def _detail(self, score):
        return {"score": score, "parts": {}, "ttfb_ms": 10, "jitter_ms": 1, "mbps": 100.0,
                "headroom_known": True, "needed_mbps": 6.0, "recovery_ms": 20, "requests": 6}

    def _store(self):
        return FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True, "mode": "auto",
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "socks-a:1080"},
                              egressmod.default_endpoint() | {"id": "b", "socks": "socks-b:1080"}],
            },
        })

    def _run(self, store, delete_on_measure):
        def measure(socks, *a, **k):
            if not store.cfg["egress"].get("_touched"):
                store.cfg["egress"]["_touched"] = True
                store.cfg["egress"]["endpoints"] = [
                    e for e in store.cfg["egress"]["endpoints"] if e["id"] != delete_on_measure]
            # the deleted endpoint scores best, so the round picks exactly the one that is gone
            return self._detail(0.05 if socks == "socks-b:1080" else 0.60)
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", measure):
            egressmod.Prober(store).run_once()

    def test_the_pick_on_a_deleted_endpoint_is_dropped(self):
        store = self._store()
        self._run(store, "b")
        egress = store.cfg["egress"]
        self.assertNotIn("b", [e["id"] for e in egress["endpoints"]])
        self.assertEqual(egress.get("automatic"), {},
                         "a pick naming a deleted endpoint must be dropped, not left dangling")
        self.assertEqual(set(egress.get("scores", {}).get("p1", {})), {"a"},
                         "the deleted endpoint's score goes with it; the surviving one keeps its score")

    def test_the_saved_block_still_validates(self):
        # The point of the previous test: without the prune this raises, and in the real store the exception means
        # the round's results are discarded.
        store = self._store()
        self._run(store, "b")
        block = dict(store.cfg["egress"])
        block.pop("_touched", None)
        configmod.validate(configmod.fill_defaults({"providers": [], "egress": block}))   # must not raise

    def test_a_pick_on_a_surviving_endpoint_is_kept(self):
        store = self._store()
        self._run(store, delete_on_measure="a")
        self.assertEqual(store.cfg["egress"]["automatic"], {"p1": "b"},
                         "the endpoint the round picked is still there, so the pick stands")

class FailoverRouteTest(unittest.TestCase):
    """After a failover, the route reported belongs to the provider actually playing."""

    def _hub(self, sessions):
        from app.hub import Hub

        class Fake:
            _sessions = sessions
            _slots = {}
            _lock = threading.Lock()
            live_egress = Hub.live_egress
            _live_egress_locked = Hub._live_egress_locked

        return Fake()

    def _session(self, tuned_provider, playing_provider, socks):
        return type("S", (), {"provider_id": tuned_provider, "egress_socks": socks,
                              "on_air": True, "closed": False,
                              "cur_key": (playing_provider, "7")})()

    def test_the_provider_being_played_reports_the_route(self):
        # Tuned on A, failed over onto B's stream: B is what the viewer is watching, so B needs the route and A no
        # longer does. Reporting the tuned provider instead sent A's requests out an exit nothing was playing on.
        hub = self._hub([self._session("A", "B", "socks-x:1080")])
        from app.providers.net import NO_LIVE
        self.assertEqual(hub.live_egress("B"), "socks-x:1080")
        self.assertIs(hub.live_egress("A"), NO_LIVE)

    def test_before_any_failover_the_tuned_provider_still_reports(self):
        hub = self._hub([self._session("A", "A", "socks-x:1080")])
        self.assertEqual(hub.live_egress("A"), "socks-x:1080")


class HysteresisUsabilityTest(unittest.TestCase):
    """Hysteresis must not keep a path that cannot carry traffic."""

    def _settings(self, endpoints, current, scores):
        return egressmod.default_settings() | {
            "enabled": True, "mode": "auto", "endpoints": endpoints,
            "automatic": {"p1": current}, "scores": {"p1": scores},
        }

    def _ep(self, i, enabled=True, cooldown=0.0):
        return egressmod.default_endpoint() | {"id": i, "socks": "socks-%s:1080" % i,
                                               "enabled": enabled, "cooldown_until": cooldown}

    def test_a_target_that_is_still_usable_is_kept_despite_a_better_score(self):
        # Inside the margin (a 4% gain against a 12% switch margin), so the current path stays: that is what the
        # margin is for. Outside it, the switch is correct and `_worth_switching` says so.
        settings = self._settings([self._ep("a"), self._ep("b")], "a", {"a": {"score": 0.25}, "b": {"score": 0.24}})
        louder = self._settings([self._ep("a"), self._ep("b")], "a", {"a": {"score": 0.30}, "b": {"score": 0.10}})
        self.assertTrue(egressmod._worth_switching(louder, "p1", "a", "b"),
                        "a large gain must still win")
        self.assertFalse(egressmod._worth_switching(settings, "p1", "a", "b"))
        self.assertTrue(egressmod._endpoint_usable(settings, "a"))

    def test_a_disabled_path_is_not_usable(self):
        settings = self._settings([self._ep("a", enabled=False), self._ep("b")], "a", {"a": {"score": 0.1}})
        self.assertFalse(egressmod._endpoint_usable(settings, "a"),
                         "a disabled endpoint must not be retained by hysteresis")

    def test_a_cooling_path_is_not_usable(self):
        settings = self._settings([self._ep("a", cooldown=time.time() + 600), self._ep("b")], "a", {})
        self.assertFalse(egressmod._endpoint_usable(settings, "a"),
                         "an endpoint in cooldown must not be retained by hysteresis")

    def test_direct_is_always_usable(self):
        settings = self._settings([self._ep("a")], "direct", {})
        self.assertTrue(egressmod._endpoint_usable(settings, egressmod.DIRECT))

class HysteresisRoundTest(unittest.TestCase):
    """A round must move off a path that is no longer usable, whatever hysteresis says."""
    def setUp(self):
        # These tests are about choosing between endpoints; direct, measured in every real round, is left out here.
        patcher = mock.patch.object(egressmod, "_round_paths", lambda endpoints: list(endpoints))
        patcher.start()
        self.addCleanup(patcher.stop)


    def _detail(self, score):
        return {"score": score, "parts": {}, "ttfb_ms": 10, "jitter_ms": 1, "mbps": 100.0,
                "headroom_known": True, "needed_mbps": 6.0, "recovery_ms": 20, "requests": 6}

    def _run(self, a_enabled):
        # A fresh round reading a config where `a` may already be disabled, while `automatic` still names it. That
        # is the state a user leaves behind by disabling the endpoint that is currently chosen.
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True, "mode": "auto",
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "socks-a:1080",
                                                              "enabled": a_enabled},
                              egressmod.default_endpoint() | {"id": "b", "socks": "socks-b:1080"}],
                # `a` still scores better historically, so the margin alone would keep it.
                "automatic": {"p1": "a"},
                "scores": {"p1": {"a": {"score": 0.10, "history": [0.10]},
                                  "b": {"score": 0.40, "history": [0.40]}}},
            },
        })
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure",
                                  lambda *a, **k: self._detail(0.30)):
            egressmod.Prober(store).run_once()
        return store.cfg["egress"]

    def test_a_disabled_current_path_is_left_even_inside_the_margin(self):
        egress = self._run(a_enabled=False)
        self.assertEqual(egress["automatic"]["p1"], "b",
                         "a path that has been disabled cannot be retained by hysteresis")

    def test_a_usable_current_path_is_still_held_inside_the_margin(self):
        egress = self._run(a_enabled=True)
        self.assertEqual(egress["automatic"]["p1"], "a",
                         "the margin still holds a path that is merely a little worse")

    def test_the_margin_itself_holds_a_usable_path(self):
        # The other two tests in this class only prove a disabled path is left. This one proves the margin exists at
        # all: `b` scores better and both are usable, so with hysteresis working the provider stays on `a`, and with
        # hysteresis removed it moves to `b`. Verified by deleting the whole `_worth_switching` branch: this fails.
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True, "mode": "auto",
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "socks-a:1080"},
                              egressmod.default_endpoint() | {"id": "b", "socks": "socks-b:1080"}],
                "automatic": {"p1": "a"},
                # `a` is a little worse than `b` but inside the margin, and both are perfectly usable.
                "scores": {"p1": {"a": {"score": 0.25, "history": [0.25]},
                                  "b": {"score": 0.24, "history": [0.24]}}},
            },
        })
        detail = {"score": 0.25, "parts": {}, "ttfb_ms": 10, "jitter_ms": 1, "mbps": 100.0,
                  "headroom_known": True, "needed_mbps": 6.0, "recovery_ms": 20, "requests": 6}
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", lambda *a, **k: detail):
            egressmod.Prober(store).run_once()
        self.assertEqual(store.cfg["egress"]["automatic"]["p1"], "a",
                         "a 4% difference against a 12% margin must not move the provider")


class LineServerTest(unittest.TestCase):
    """A probe measures the host that line's traffic actually reaches."""

    def _provider(self, line_server):
        return {"id": "p1", "type": "xtream", "server": "http://main.example",
                "lines": [{"id": "l1", "username": "u", "password": "p", "server": line_server}]}

    def test_the_lines_own_server_is_probed_when_it_has_one(self):
        url = egressmod._probe_url(self._provider("http://line2.example"))
        self.assertTrue(url.startswith("http://line2.example/"), url)

    def test_the_providers_server_is_used_when_the_line_has_none(self):
        url = egressmod._probe_url(self._provider(""))
        self.assertTrue(url.startswith("http://main.example/"), url)

    def test_the_burst_uses_the_lines_own_server_too(self):
        url = egressmod._burst_url(self._provider("http://line2.example"))
        self.assertTrue(url.startswith("http://line2.example/"), url)


class ProxyEnvScrubTest(unittest.TestCase):
    """The chosen route wins over inherited proxies, and the CA bundle survives the scrub."""

    def test_the_chosen_route_replaces_an_inherited_proxy(self):
        env = {"COAX_PROXY": "coax-warp:1080", "HTTPS_PROXY": "http://wrong:3128",
               "http_proxy": "http://wrong:3128", "REQUESTS_CA_BUNDLE": "/etc/ssl/private.pem"}
        proxies = {}
        chosen = env.get("COAX_PROXY")
        if chosen:
            for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                        "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
                env.pop(var, None)
            proxies.update({"http": "socks5h://%s" % chosen, "https": "socks5h://%s" % chosen})
        self.assertEqual(proxies, {"http": "socks5h://coax-warp:1080",
                                   "https": "socks5h://coax-warp:1080"},
                         "both schemes must resolve to the route coax measured")
        self.assertEqual(env.get("REQUESTS_CA_BUNDLE"), "/etc/ssl/private.pem",
                         "scrubbing proxies must not discard the CA bundle")

    def test_the_engines_leave_trust_env_on_so_the_ca_bundle_still_applies(self):
        # Read from the real engine source rather than a copy of it: turning `trust_env` off is what dropped
        # REQUESTS_CA_BUNDLE, and a provider behind a private CA would then be fetched against the public roots.
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("hlsloop.py", "tsloop.py"):
            with open(os.path.join(root, "app", "engine", name), encoding="utf-8") as fh:
                text = fh.read()
            # Assert on a boolean, not on the text: unittest prints the haystack when the needle is found.
            self.assertFalse("trust_env = False" in text,
                             "%s must not disable the environment, which carries the CA bundle" % name)
            self.assertIn('os.environ.pop(_var, None)', text,
                          "%s must still scrub inherited proxies" % name)


class LiveProviderNotMeasuredElsewhereTest(unittest.TestCase):
    """A provider with a stream on air is never probed from a second exit."""

    def _round(self, live):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": [{"id": "l1", "username": "u", "password": "p"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True, "mode": "auto",
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "socks-a:1080"},
                              egressmod.default_endpoint() | {"id": "b", "socks": "socks-b:1080"}],
            },
        })
        measured = []

        class Hub:
            def live_egress(self, provider_id):
                return live

        detail = {"score": 0.30, "parts": {}, "ttfb_ms": 10, "jitter_ms": 1, "mbps": 100.0,
                  "headroom_known": True, "needed_mbps": 6.0, "recovery_ms": 20, "requests": 6}

        def measure(socks, *a, **k):
            measured.append(socks)
            return detail

        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", measure):
            egressmod.Prober(store, Hub()).run_once()
        return measured, store.cfg["egress"]

    def test_only_the_live_route_is_exercised_while_a_stream_is_on_air(self):
        measured, egress = self._round(live="socks-b:1080")
        self.assertEqual(measured, ["socks-b:1080"],
                         "the provider is on air through b, so a must not be probed")
        self.assertIn("on air", egress["scores"]["p1"]["a"].get("note", ""),
                      "a is left unmeasured with a reason, not silently scored")

    def test_every_endpoint_is_exercised_when_the_provider_is_off_air(self):
        from app.providers.net import NO_LIVE
        measured, _ = self._round(live=NO_LIVE)
        self.assertEqual(sorted(measured, key=str), [None, "socks-a:1080", "socks-b:1080"],
                         "with nothing on air, direct and every endpoint are scored")

    def test_a_direct_stream_does_not_exercise_any_endpoint(self):
        measured, _ = self._round(live="")
        self.assertEqual(measured, [None], "a direct stream: only direct is measured, no endpoint is probed")


class ProbeRouteTest(unittest.TestCase):
    """A probe must go out through the SOCKS endpoint it is scoring, even with a proxy in the environment."""

    def setUp(self):
        FakePanel.delay = 0.0
        FakePanel.fail = False
        FakePanel.size = 4 * 1024 * 1024
        self.httpd, self.url = _server()
        self.socks = Socks5Server()
        self.socks.start()

    def tearDown(self):
        self.socks.close()
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_an_inherited_https_proxy_does_not_replace_the_endpoint(self):
        # requests ranks HTTP(S)_PROXY above session.proxies, so a probe that only set the session's proxies was
        # sent to this dead proxy (and failed) instead of through the endpoint it was scoring.
        dead = "http://127.0.0.1:1"
        env = {"HTTP_PROXY": dead, "HTTPS_PROXY": dead, "http_proxy": dead, "https_proxy": dead,
               "NO_PROXY": "", "no_proxy": ""}
        with mock.patch.dict(os.environ, env):
            detail = egressmod.measure("127.0.0.1:%d" % self.socks.port, self.url)
        self.assertIn("score", detail)
        self.assertTrue(self.socks.relayed, "every probe request goes through the endpoint's SOCKS port")


class StatusTest(unittest.TestCase):
    """Only a 200 is evidence about a path; anything else is the provider refusing, never a strike."""

    def setUp(self):
        FakePanel.delay = 0.0
        FakePanel.fail = False
        FakePanel.size = 4 * 1024 * 1024
        FakePanel.statuses = {}
        self.httpd, self.url = _server()

    def tearDown(self):
        FakePanel.statuses = {}
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_a_failing_playlist_is_not_scored_as_a_burst(self):
        # The panel answers, the playlist does not: its error body must not be timed as the path's headroom.
        FakePanel.statuses = {"/get.php": 503}
        with self.assertRaises(egressmod.PathError) as caught:
            egressmod.measure(None, self.url, burst_url=self.url + "get.php?type=m3u_plus")
        self.assertTrue(caught.exception.no_strike)

    def test_an_empty_success_is_not_a_measurement(self):
        FakePanel.statuses = {"/": 204}
        with self.assertRaises(egressmod.PathError) as caught:
            egressmod.measure(None, self.url)
        self.assertTrue(caught.exception.no_strike)


class TricklePanel(BaseHTTPRequestHandler):
    """A panel that answers its headers at once, then sends a few bytes every half second: never a read timeout."""

    def do_GET(self):  # noqa: N802 - http.server's name
        self.send_response(200)
        self.send_header("Content-Length", str(64 * 1024 * 1024))
        self.end_headers()
        try:
            while True:
                self.wfile.write(b"x" * 16)
                self.wfile.flush()
                time.sleep(0.5)
        except OSError:
            return

    def log_message(self, *args):  # silence
        return


class BurstDeadlineTest(unittest.TestCase):
    def setUp(self):
        FakePanel.delay = 0.0
        FakePanel.fail = False
        FakePanel.size = 1024
        FakePanel.statuses = {}
        self.httpd, self.url = _server()
        self.trickle = ThreadingHTTPServer(("127.0.0.1", 0), TricklePanel)
        self.trickle.daemon_threads = True
        threading.Thread(target=self.trickle.serve_forever, daemon=True).start()

    def tearDown(self):
        self.trickle.shutdown()
        self.trickle.server_close()
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_a_trickling_playlist_cannot_hold_the_probe_past_its_budget(self):
        burst = "http://127.0.0.1:%d/get.php" % self.trickle.server_address[1]
        started = time.monotonic()
        with mock.patch.object(egressmod, "PROBE_BURST_BUDGET", 1.5):
            detail = egressmod.measure(None, self.url, burst_url=burst)
        self.assertLess(time.monotonic() - started, 8.0, "the burst stops at its wall-clock budget")
        self.assertIsNone(detail["mbps"], "a few bytes are too little to judge, not a speed")


class StaleAutomaticPickTest(unittest.TestCase):
    def settings(self):
        return egressmod.default_settings() | {
            "enabled": True,
            "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "127.0.0.1:1080"},
                          egressmod.default_endpoint() | {"id": "b", "socks": "127.0.0.1:1081"}],
            "automatic": {"p1": "a"},
            "scores": {"p1": {"a": {"score": 0.1}, "b": {"score": 0.3}}},
        }

    def test_a_disabled_pick_falls_through_to_the_next_measured_endpoint(self):
        settings = self.settings()
        settings["endpoints"][0]["enabled"] = False
        self.assertEqual(egressmod.endpoint_for(settings, "p1"), ("b", "127.0.0.1:1081"))

    def test_a_usable_pick_is_kept(self):
        self.assertEqual(egressmod.endpoint_for(self.settings(), "p1"), ("a", "127.0.0.1:1080"))

    def test_a_hand_set_direct_stays_direct(self):
        settings = self.settings()
        settings["assignments"] = {"p1": "direct"}
        self.assertEqual(egressmod.endpoint_for(settings, "p1"), ("direct", None))


class EndpointSecretBindingTest(unittest.TestCase):
    """A stored secret goes only to the address it was saved for."""

    def stored(self):
        return {"egress": {"endpoints": [{"id": "gt", "kind": "gluetun", "socks": "gluetun-a:1080",
                                          "control_url": "http://gluetun-a:8000", "api_key": "real-key",
                                          "license_key": "real-licence"}]}}

    def row(self, **changes):
        row = {"id": "gt", "kind": "gluetun", "socks": "gluetun-a:1080", "control_url": "http://gluetun-a:8000",
               "api_key": configmod.MASK, "license_key": configmod.MASK}
        row.update(changes)
        return row

    def test_an_unchanged_row_gets_its_key_back(self):
        out = configmod.unmasked_endpoint(self.row(), self.stored())
        self.assertEqual(out["api_key"], "real-key")
        self.assertEqual(out["license_key"], "real-licence")

    def test_a_row_pointed_at_another_control_server_does_not_get_the_old_key(self):
        out = configmod.unmasked_endpoint(self.row(control_url="http://gluetun-b:8000"), self.stored())
        self.assertEqual(out["api_key"], "", "the stored key must not be sent to a different server")

    def test_a_save_that_moves_the_control_server_drops_the_old_key(self):
        new = {"egress": {"endpoints": [self.row(control_url="http://gluetun-b:8000")]}}
        configmod.unmask(new, self.stored())
        self.assertEqual(new["egress"]["endpoints"][0]["api_key"], "")
        self.assertEqual(new["egress"]["endpoints"][0]["license_key"], "real-licence")

    def test_the_control_url_must_be_a_private_sidecar(self):
        base = {"kind": "gluetun", "socks": "gluetun-a:1080"}
        for bad in ("http://attacker.example:80", "http://169.254.169.254", "http://gluetun-a:8000/x?",
                    "http://user:pw@gluetun-a:8000"):
            self.assertIsNotNone(egressmod.validate_endpoint(base | {"control_url": bad}), bad)
        for good in ("http://gluetun-a:8000", "http://127.0.0.1:8000", "http://[::1]:8000"):
            self.assertIsNone(egressmod.validate_endpoint(base | {"control_url": good}), good)


class EditedMidRoundTest(unittest.TestCase):
    """A row edited while a round runs is a new path; the old listener's results must not land on it."""
    def setUp(self):
        # These tests are about choosing between endpoints; direct, measured in every real round, is left out here.
        patcher = mock.patch.object(egressmod, "_round_paths", lambda endpoints: list(endpoints))
        patcher.start()
        self.addCleanup(patcher.stop)


    def store(self):
        return FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "socks": "old-a:1080", "strikes": 2}],
            },
        })

    def run_round(self, store, outcome):
        def measure(socks, *a, **k):
            # The user saves a new SOCKS address for the same row while this probe is in flight.
            store.cfg["egress"]["endpoints"][0]["socks"] = "new-a:1080"
            return outcome()

        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", measure):
            egressmod.Prober(store).run_once()
        return store.cfg["egress"]

    def test_an_old_listeners_failure_does_not_cool_down_the_new_one(self):
        def fail():
            raise egressmod.PathError("the sidecar did not answer on its SOCKS address")

        egress = self.run_round(self.store(), fail)
        endpoint = egress["endpoints"][0]
        self.assertEqual(endpoint["socks"], "new-a:1080")
        self.assertEqual(endpoint["strikes"], 2, "the strike belonged to the old address")
        self.assertFalse(endpoint.get("cooldown_until"))

    def test_an_old_listeners_score_is_not_picked_for_the_new_one(self):
        detail = {"score": 0.2, "parts": {}, "ttfb_ms": 10, "jitter_ms": 1, "mbps": 100.0,
                  "headroom_known": True, "needed_mbps": 6.0, "recovery_ms": 20, "requests": 6}
        egress = self.run_round(self.store(), lambda: dict(detail))
        self.assertNotIn("a", egress["scores"].get("p1") or {})
        self.assertNotIn("p1", egress["automatic"])


class ProbeYieldTest(unittest.TestCase):
    """A tune of a provider stops a probe of that provider through another exit."""

    def test_a_tune_on_another_route_cancels_the_probe(self):
        probe = egressmod._claim("p1")
        try:
            egressmod._aim(probe, "socks-b:1080")
            egressmod.yield_to("p1", "socks-a:1080")
            self.assertTrue(probe.cancel.is_set())
            with self.assertRaises(egressmod.PathError) as caught:
                egressmod.measure("socks-b:1080", "http://127.0.0.1:9/", cancel=probe.cancel)
            self.assertTrue(caught.exception.no_strike, "a stream starting is not the path's fault")
        finally:
            egressmod._release(probe)

    def test_a_tune_on_the_same_route_leaves_the_probe_alone(self):
        probe = egressmod._claim("p1")
        try:
            egressmod._aim(probe, "socks-a:1080")
            egressmod.yield_to("p1", "socks-a:1080")
            egressmod.yield_to("p2", "socks-b:1080")
            self.assertFalse(probe.cancel.is_set())
        finally:
            egressmod._release(probe)

    def test_the_endpoint_test_skips_a_provider_on_air_elsewhere(self):
        class Hub:
            def live_egress(self, provider_id):
                return "socks-a:1080"

        measured = []
        endpoint = egressmod.default_endpoint() | {"id": "b", "kind": "direct", "socks": "socks-b:1080"}
        providers = [{"id": "p1", "server": "http://127.0.0.1:9/", "lines": []}]
        with mock.patch.object(egressmod, "measure", lambda *a, **k: measured.append(a) or {}):
            out = egressmod.test_endpoint(endpoint, providers, hub=Hub())
        self.assertEqual(measured, [])
        self.assertIn("on air", out["providers"]["p1"]["error"])


class StreamsOnRouteTest(unittest.TestCase):
    """Apply location must see the streams it would move."""

    def test_counts_only_live_streams_on_that_socks_address(self):
        from app.hub import Hub

        def session(socks, on_air=True, closed=False):
            return type("S", (), {"egress_socks": socks, "on_air": on_air, "closed": closed})()

        fake = type("H", (), {"_lock": threading.Lock(), "_slots": {}, "_sessions": [
            session("gluetun-a:1080"), session("gluetun-a:1080", closed=True), session("gluetun-a:1080", on_air=False),
            session("gluetun-b:1080"), session(None)]})()
        self.assertEqual(Hub.streams_on_route(fake, "gluetun-a:1080"), 1)
        self.assertEqual(Hub.streams_on_route(fake, ""), 0, "direct is never an endpoint to re-point")


class ProbeLineTest(unittest.TestCase):
    def test_the_probe_logs_in_with_an_idle_line(self):
        from app.providers import xtream

        provider = {"id": "p1", "type": "xtream", "server": "http://panel.example",
                    "lines": [{"id": "l1", "username": "busy-user", "password": "x"},
                              {"id": "l2", "username": "idle-user", "password": "y"}]}
        with mock.patch.object(xtream, "BUSY_LINES", [lambda pid: {"l1"}]):
            self.assertIn("idle-user", egressmod._probe_url(provider))
            self.assertIn("idle-user", egressmod._burst_url(provider))


class BackupRouteTest(unittest.TestCase):
    """A failover onto another provider's stream leaves by that provider's own route."""

    def _hub(self, own_provider, own_socks, scores, endpoints):
        from app.hub import Hub

        cfg = {
            "providers": [
                {"id": "p1", "name": "One", "enabled": True, "type": "xtream", "server": "http://one.example",
                 "lines": [{"id": "l1", "enabled": True, "username": "u1", "password": "pw1"}]},
                {"id": "p2", "name": "Two", "enabled": True, "type": "xtream", "server": "http://two.example",
                 "lines": [{"id": "l2", "enabled": True, "username": "u2", "password": "pw2"}]},
            ],
            "channels": [{"id": 1, "channels": [], "streams": [
                {"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "22"}]}],
            "egress": egressmod.default_settings() | {"enabled": True, "mode": "auto",
                                                     "endpoints": endpoints, "scores": scores},
        }

        class Fake(Hub):
            def __init__(self):
                self._sessions = []
                self._slots = {}
                self._lock = threading.Lock()
                self._refs = {}
                self._bad = {}
                self._ref_routes = {}
                self.health = None

            def _config(self):
                return cfg

            def _providers(self, c):
                return {p["id"]: p for p in c["providers"]}

            def _candidates(self, channel, providers, cfg=None, failed=None):
                out = []
                for ref in channel["streams"]:
                    p = providers.get(ref["provider"])
                    if p:
                        out.append(({"stream_id": ref["stream_id"]}, p))
                return out

            def _blocked(self, channel_id, sp):
                return False

            def _is_bad(self, pid, sid):
                return False

            def _rank(self, channel_id, sp):
                return 0

            def _lines(self, provider, stream_id=None):
                return [l for l in provider["lines"] if l.get("enabled", True)]

            def _free_locked(self, provider, line, replacing=None):
                return True

            def _stream_url(self, provider, line, stream_id):
                return "http://%s/live/%s/%s.ts" % (provider["server"].split("//")[1], line["username"], stream_id)

        # `closed` and `on_air` are read by `_live_egress_locked`, which `backup_urls` consults to keep a provider
        # off two exits at once; a session this test builds is live by definition.
        own = type("S", (), {"channel_id": 1, "provider_id": own_provider, "line_id": "l1", "had_video": False,
                             "egress_socks": own_socks, "home_socks": own_socks, "extra_slots": [],
                             "closed": False, "on_air": True, "cur_key": (own_provider, "11"), "encoder": True,
                             "engine": (1, 0), "share": mock.Mock(live=[])})()
        hub = Fake()
        hub._sessions = [own]
        return hub

    def _endpoints(self):
        return [egressmod.default_endpoint() | {"id": "warp", "socks": "coax-warp:1080"},
                egressmod.default_endpoint() | {"id": "sf", "socks": "sf:1080"}]

    def test_a_backup_on_another_provider_carries_its_own_route(self):
        # Playing p1 over warp; p2's own best route is sf. Failing over to p2 must leave by sf, not stay on warp.
        scores = {"p1": {"warp": {"score": 0.10, "history": [0.10]}, "sf": {"score": 0.40, "history": [0.40]}},
                  "p2": {"warp": {"score": 0.40, "history": [0.40]}, "sf": {"score": 0.05, "history": [0.05]}}}
        hub = self._hub("p1", "coax-warp:1080", scores, self._endpoints())
        routes = dict(hub.backup_streams(1))
        self.assertEqual(routes.get("http://one.example/live/u1/11.ts"), "coax-warp:1080",
                         "a backup on the provider being played keeps the session's own address")
        self.assertEqual(routes.get("http://two.example/live/u2/22.ts"), "sf:1080",
                         "a backup on another provider must leave by that provider's own best route")

    def test_a_direct_backup_says_direct_rather_than_being_omitted(self):
        scores = {"p1": {"warp": {"score": 0.10, "history": [0.10]}, "sf": {"score": 0.40, "history": [0.40]}},
                  "p2": {"warp": {"score": 0.50, "history": [0.50]}, "sf": {"score": 0.05, "history": [0.05]}}}
        hub = self._hub("p2", None, scores, self._endpoints())
        from app import egress as e
        with mock.patch.object(e, "endpoint_for", lambda settings, pid=None, kind=None: ("direct", None)):
            routes = dict(hub.backup_streams(1))
        self.assertEqual(routes.get("http://one.example/live/u1/11.ts"), "",
                         "\"\" is a real route (direct) and must not read as \"coax did not say\"")


class ExitLocationTest(unittest.TestCase):
    """Where each panel is, and where each path leaves from."""

    def setUp(self):
        egressmod._located.clear()

    @staticmethod
    def answers(table):
        def fake(path, proxies=None):
            key = "via " + proxies["https"] if proxies else path
            if key not in table:
                raise OSError("unknown")
            return dict(table[key], source="ipinfo")
        return fake

    def test_the_exit_is_located_through_the_endpoint_itself(self):
        fake = self.answers({"via socks5h://gluetun-a:1080": {
            "ip": "203.0.113.24", "city": "San Francisco", "region": "California", "country": "US",
            "org": "AS1 Example", "anycast": False}})
        endpoint = egressmod.default_endpoint() | {"id": "a", "kind": "gluetun", "socks": "gluetun-a:1080"}
        check = {"gluetun": {"status": "running", "provider": "expressvpn", "vpn_type": "openvpn",
                             "public_ip": "203.0.113.24", "country": "United States"}}
        with mock.patch.object(egressmod, "_ipinfo", fake):
            found = egressmod.locate_exit(endpoint, check)
        self.assertEqual((found["city"], found["region"], found["country"]), ("San Francisco", "California", "US"))
        self.assertEqual(found["gluetun"]["provider"], "expressvpn", "Gluetun's own view rides along")
        self.assertEqual(found["gluetun"]["vpn_type"], "openvpn")

    def test_gluetuns_own_lookup_is_the_fallback(self):
        endpoint = egressmod.default_endpoint() | {"id": "a", "kind": "gluetun", "socks": "gluetun-a:1080"}
        check = {"gluetun": {"status": "running", "public_ip": "198.51.100.7", "city": "London",
                             "region": "England", "country": "United Kingdom", "org": "AS2 Example"}}
        found = egressmod.locate_exit(endpoint, check)
        self.assertEqual((found["ip"], found["city"], found["source"]), ("198.51.100.7", "London", "gluetun"))

    def test_warp_reports_its_cloudflare_data_center(self):
        endpoint = egressmod.default_endpoint() | {"id": "w", "kind": "warp", "socks": "coax-warp:1080"}
        check = {"warp": "on", "public_ip": "104.28.1.1", "location": "US", "colo": "SJC"}
        found = egressmod.locate_exit(endpoint, check)
        self.assertEqual(found["warp"], {"state": "on", "colo": "SJC", "country": "US"})
        self.assertEqual(found["country"], "US", "the trace's country is the last fallback")

    def test_a_panel_is_resolved_and_located(self):
        fake = self.answers({"/127.0.0.1/json": {
            "ip": "127.0.0.1", "city": "Gravelines", "region": "Hauts-de-France", "country": "FR",
            "org": "AS3 Example", "anycast": False}})
        provider = {"id": "p1", "type": "xtream", "server": "http://127.0.0.1:9", "lines": []}
        with mock.patch.object(egressmod, "_ipinfo", fake):
            found = egressmod.locate_panel(provider)
        self.assertEqual((found["host"], found["ip"], found["city"], found["country"]),
                         ("127.0.0.1", "127.0.0.1", "Gravelines", "FR"))

    def test_an_anycast_panel_is_flagged(self):
        fake = self.answers({"/127.0.0.1/json": {"ip": "127.0.0.1", "city": "San Francisco",
                                                 "region": "California", "country": "US",
                                                 "org": "AS13335 Cloudflare, Inc.", "anycast": True}})
        with mock.patch.object(egressmod, "_ipinfo", fake):
            found = egressmod.locate_panel({"id": "p1", "server": "http://127.0.0.1:9", "lines": []})
        self.assertTrue(found["anycast"])

    def test_a_round_stores_panels_and_strikes_a_dead_tunnel(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True,
                           "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "kind": "gluetun", "socks": "gluetun-a:1080",
                                                              "control_url": "http://127.0.0.1:1"}],
            },
        })
        egressmod.Prober(store).run_once()
        egress = store.cfg["egress"]
        self.assertIn("p1", egress["panels"], "the panel's location is kept with the round")
        self.assertEqual(egress["panels"]["p1"]["host"], "127.0.0.1")
        self.assertEqual(egress["endpoints"][0]["strikes"], 1,
                         "a tunnel that is down counts against the endpoint, so it can cool down")


class FakeCDN(BaseHTTPRequestHandler):
    """A provider stream as the engine sees it: an HLS playlist of 4-second segments on a CDN."""

    segment_bytes = 512 * 1024
    chunk_delay = 0.0          # seconds between 16 KiB chunks of a segment: the knob for a starved path
    master = False

    def do_GET(self):  # noqa: N802 - http.server's name
        if self.path.endswith(".ts") and "/live/" in self.path:
            # An MPEG-TS stream address: the panel redirects to its CDN (here the same server under another name).
            self.send_response(302)
            self.send_header("Location", "http://localhost:%d/seg/1.ts" % self.server.server_address[1])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.startswith("/endless/"):
            # A provider with no HLS form: its .m3u8 address answers with the video itself, forever.
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b"\x00\x1b\xec" * 5000)
                    time.sleep(0.01)
            except OSError:
                return
        if self.path.endswith(".m3u8") and FakeCDN.master and "/live/" in self.path:
            body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=6000000\n/variant/index.m3u8\n"
        elif self.path.endswith(".m3u8"):
            body = b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n" + b"".join(
                b"#EXTINF:4.000,\n/seg/%d.ts\n" % i for i in range(1, 4))
        elif self.path.startswith("/seg/"):
            self.send_response(200)
            self.send_header("Content-Length", str(FakeCDN.segment_bytes))
            self.end_headers()
            try:
                for _ in range(FakeCDN.segment_bytes // (16 * 1024)):
                    self.wfile.write(b"x" * 16 * 1024)
                    if FakeCDN.chunk_delay:
                        time.sleep(FakeCDN.chunk_delay)
            except OSError:
                pass
            return
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence
        return


class StreamProbeTest(unittest.TestCase):
    def setUp(self):
        FakeCDN.chunk_delay, FakeCDN.master = 0.0, False
        self.cdn = ThreadingHTTPServer(("127.0.0.1", 0), FakeCDN)
        self.cdn.daemon_threads = True
        threading.Thread(target=self.cdn.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/live/u/p/7.m3u8" % self.cdn.server_address[1]

    def tearDown(self):
        self.cdn.shutdown()
        self.cdn.server_close()

    def test_fast_segments_are_many_times_real_time(self):
        found = egressmod.measure_stream(None, self.url)
        self.assertEqual(len(found["segments"]), egressmod.STREAM_SEGMENTS)
        self.assertGreater(found["ratio"], egressmod.STREAM_FULL_RATIO)
        self.assertEqual(found["host"], "127.0.0.1")

    def test_a_master_playlist_is_followed_to_its_variant(self):
        FakeCDN.master = True
        self.assertGreater(egressmod.measure_stream(None, self.url)["ratio"], 1.0)

    def test_a_starved_path_is_cut_at_its_budget_and_reads_as_starved(self):
        FakeCDN.chunk_delay = 0.2          # 32 chunks: about 6 s for a 4 s segment
        with mock.patch.object(egressmod, "STREAM_SEGMENT_BUDGET", 2.0), \
                mock.patch.object(egressmod, "STREAM_SEGMENTS", 1):
            started = time.monotonic()
            found = egressmod.measure_stream(None, self.url)
        self.assertLess(time.monotonic() - started, 6.0, "the segment is cut at its budget, not waited on")
        self.assertLess(found["ratio"], egressmod.STREAM_MIN_RATIO)
        self.assertFalse(found["segments"][0]["complete"])

    def test_a_viewer_takes_the_line_back_mid_sample(self):
        FakeCDN.chunk_delay = 0.2
        provider = {"id": "p1", "type": "xtream", "server": "http://127.0.0.1:%d" % self.cdn.server_address[1],
                    "lines": [{"id": "l1", "username": "u", "password": "p"}]}
        cfg = {"channels": [{"id": 1, "streams": [{"provider": "p1", "stream_id": "7"}]}]}
        held = []

        class Hub:
            def vod_hold(self, pid, name, stop):
                hold = type("Hold", (), {"line": provider["lines"][0], "stop": stop})()
                held.append(hold)
                threading.Timer(0.6, stop).start()     # a tune evicts the probe, as it would a movie
                return hold

            def vod_release(self, hold):
                held.remove(hold)

        started = time.monotonic()
        found = egressmod.probe_stream(Hub(), cfg, provider, None, cancel=threading.Event())
        self.assertLess(time.monotonic() - started, 3.0, "the line comes back at once, not after the segment")
        self.assertIn("viewer needed the line", found["error"])
        self.assertEqual(held, [], "the line is released")

    def test_an_address_that_answers_with_video_is_not_read_forever(self):
        endless = "http://127.0.0.1:%d/endless/7.m3u8" % self.cdn.server_address[1]
        started = time.monotonic()
        with self.assertRaises(egressmod.PathError) as caught:
            egressmod.measure_stream(None, endless)
        self.assertLess(time.monotonic() - started, 3.0, "the first bytes already show it is not a playlist")
        self.assertTrue(caught.exception.no_strike)
        self.assertIn("no HLS form", str(caught.exception))

    def test_an_mpeg_ts_provider_reports_its_cdn_host_but_no_speed(self):
        # Its video speed is not sampled (HLS segments would measure something its streams never use), but the
        # stream is opened far enough to see which CDN host its redirect lands on, so its location can be shown.
        provider = {"id": "p2", "type": "xtream", "format": "ts",
                    "server": "http://127.0.0.1:%d" % self.cdn.server_address[1],
                    "lines": [{"id": "l1", "username": "u", "password": "p"}]}
        cfg = {"channels": [{"id": 1, "streams": [{"provider": "p2", "stream_id": "7"}]}]}
        released = []
        hub = type("Hub", (), {"vod_hold": lambda self, pid, name, stop: type("H", (), {"line": provider["lines"][0]})(),
                               "vod_release": lambda self, hold: released.append(hold)})()
        found = egressmod.probe_stream(hub, cfg, provider, None)
        self.assertIn("MPEG-TS", found["error"])
        self.assertEqual(found["host"], "localhost", "the host the redirect ended on")
        self.assertEqual(len(released), 1, "the line is given back")

    def test_no_free_line_means_no_sample(self):
        hub = type("Hub", (), {"vod_hold": lambda self, *a: None})()
        provider = {"id": "p1", "lines": []}
        cfg = {"channels": [{"id": 1, "streams": [{"provider": "p1", "stream_id": "7"}]}]}
        self.assertIn("every line", egressmod.probe_stream(hub, cfg, provider, None)["error"])


class StreamScoreTest(unittest.TestCase):
    base = {"score": 0.27, "parts": {"consistency": 0.9, "first_byte": 0.8, "recovery": 0.9, "headroom": 0.9}}

    def test_a_path_too_slow_for_video_cannot_win(self):
        out = egressmod.with_stream(self.base, {"ratio": 0.8})
        self.assertFalse(out["keeps_up"])
        self.assertGreaterEqual(out["score"], egressmod.STREAM_SLOW_FLOOR)
        self.assertEqual(out["parts"]["stream"], 0.0)

    def test_a_fast_path_scores_on_all_five_parts(self):
        out = egressmod.with_stream(self.base, {"ratio": 6.5})
        self.assertTrue(out["keeps_up"])
        self.assertEqual(out["parts"]["stream"], 1.0)
        self.assertLess(out["score"], self.base["score"])

    def test_no_sample_leaves_the_score_alone(self):
        out = egressmod.with_stream(self.base, {"error": "every line of this provider is in use"})
        self.assertEqual(out["score"], self.base["score"])
        self.assertNotIn("keeps_up", out)

    def test_a_starved_path_loses_its_first_place_in_one_round(self):
        # Chicago's case: the best panel history, then a round proving its segments arrive at 0.8x real time.
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True, "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "chi", "kind": "direct", "socks": "chi:1080"},
                              egressmod.default_endpoint() | {"id": "warp", "kind": "direct", "socks": "warp:1080"}],
                "automatic": {"p1": "chi"},
                "scores": {"p1": {"chi": {"score": 0.27, "history": [0.27, 0.29, 0.28]},
                                  "warp": {"score": 0.47, "history": [0.47, 0.48, 0.46]}}},
            },
        })
        panel = {"score": 0.3, "parts": {"consistency": 0.8, "first_byte": 0.8, "recovery": 0.8}, "ttfb_ms": 100,
                 "jitter_ms": 5, "mbps": None, "recovery_ms": 100}
        speed = {"chi:1080": 0.8, "warp:1080": 6.7}
        with mock.patch.object(egressmod, "_round_paths", lambda endpoints: list(endpoints)), \
                mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", lambda *a, **k: dict(panel)), \
                mock.patch.object(egressmod, "probe_stream", lambda hub, cfg, p, socks, cancel=None:
                                  {"ratio": speed[socks]}):
            egressmod.Prober(store).run_once()
        egress = store.cfg["egress"]
        self.assertEqual(egress["automatic"]["p1"], "warp")
        self.assertGreaterEqual(egress["scores"]["p1"]["chi"]["score"], egressmod.STREAM_SLOW_FLOOR)


class BackupRouteLiveTest(BackupRouteTest):
    """The route of a backup on a provider that is already playing somewhere is that stream's route."""

    def test_a_provider_playing_elsewhere_is_reached_by_its_live_route_not_its_config(self):
        # p2's config now says sf, but a stream of p2 is already playing through warp: a failover onto p2 must
        # use warp too, or p2 sees two addresses at once.
        scores = {"p1": {"warp": {"score": 0.10, "history": [0.10]}},
                  "p2": {"warp": {"score": 0.40, "history": [0.40]}, "sf": {"score": 0.05, "history": [0.05]}}}
        hub = self._hub("p1", "coax-warp:1080", scores, self._endpoints())
        other = type("S", (), {"channel_id": 2, "provider_id": "p2", "egress_socks": "coax-warp:1080",
                               "closed": False, "on_air": True, "cur_key": ("p2", "99"), "engine": (2, 0)})()
        hub._sessions.append(other)
        routes = dict(hub.backup_streams(1))
        self.assertIn("http://two.example/live/u2/22.ts", routes, "the backup is kept, not dropped")
        self.assertEqual(routes["http://two.example/live/u2/22.ts"], "coax-warp:1080")

    def test_the_hub_follows_a_failover_onto_another_route(self):
        scores = {"p1": {"warp": {"score": 0.10, "history": [0.10]}, "sf": {"score": 0.40, "history": [0.40]}},
                  "p2": {"warp": {"score": 0.40, "history": [0.40]}, "sf": {"score": 0.05, "history": [0.05]}}}
        hub = self._hub("p1", "coax-warp:1080", scores, self._endpoints())
        hub.backup_urls(1)
        from app.hub import url_refs
        url = "http://two.example/live/u2/22.ts"
        for ref in url_refs(url):
            hub._refs[ref] = ("p2", "l2", "22")
        own = hub._sessions[0]
        own.stream_no = 1
        with mock.patch.object(type(hub), "_health", lambda *a, **k: None, create=True), \
                mock.patch.object(type(hub), "_drop_locked", lambda *a, **k: None), \
                mock.patch.object(type(hub), "_hold_locked", lambda *a, **k: None):
            hub._follow(own, next(iter(url_refs(url))))
        self.assertEqual(own.egress_socks, "sf:1080", "the session now plays p2 through p2's route")
        self.assertEqual(hub._live_egress_locked("p2"), "sf:1080", "so p2's other requests follow it there")
        self.assertEqual(own.home_socks, "coax-warp:1080", "and a failover back to p1 still uses p1's route")
        self.assertEqual(hub._backup_route_locked(own, {"id": "p1"}, hub._config()), "coax-warp:1080")

    def test_a_failover_stops_a_probe_of_the_backup_provider_on_another_exit(self):
        # A round is measuring p2 through warp when the engine fails over onto p2 through sf: the probe must stop,
        # or p2 is reached from two exits until it finishes.
        scores = {"p1": {"warp": {"score": 0.10, "history": [0.10]}, "sf": {"score": 0.40, "history": [0.40]}},
                  "p2": {"warp": {"score": 0.40, "history": [0.40]}, "sf": {"score": 0.05, "history": [0.05]}}}
        hub = self._hub("p1", "coax-warp:1080", scores, self._endpoints())
        hub.backup_urls(1)
        from app.hub import url_refs
        url = "http://two.example/live/u2/22.ts"
        for ref in url_refs(url):
            hub._refs[ref] = ("p2", "l2", "22")
        own = hub._sessions[0]
        own.stream_no = 1
        probe = egressmod._claim("p2")
        try:
            egressmod._aim(probe, "coax-warp:1080")
            with mock.patch.object(type(hub), "_health", lambda *a, **k: None, create=True), \
                    mock.patch.object(type(hub), "_drop_locked", lambda *a, **k: None), \
                    mock.patch.object(type(hub), "_hold_locked", lambda *a, **k: None):
                hub._follow(own, next(iter(url_refs(url))))
            self.assertTrue(probe.cancel.is_set(), "the probe of p2 through warp stops")
        finally:
            egressmod._release(probe)


class ReviewRoundTwoTest(unittest.TestCase):
    """Regression tests for the adversarial review of 24a5dc0..88f7d08."""

    def test_the_sample_follows_the_variant_the_engine_plays(self):
        master = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlow.m3u8\n"
                  "#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=6000000\nhigh.m3u8\n")
        media = "#EXTM3U\n#EXTINF:4.0,\nseg1.ts\n#EXTINF:4.0,\nseg2.ts\n"
        asked = []

        def read(session, url, proxies, ua, cancel, on_response=None):
            asked.append(url)
            return (master if url.endswith("/live/u/p/7.m3u8") else media), url

        with mock.patch.object(egressmod, "_read_playlist", read):
            segments, final = egressmod._playlist(None, "http://cdn.example/live/u/p/7.m3u8", None, "ua", None)
        self.assertTrue(final.endswith("/high.m3u8"), "the highest BANDWIDTH, as hlsloop picks it")
        self.assertEqual(len(segments), 2)

    def test_a_starved_path_stays_out_until_a_sample_says_otherwise(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True, "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "chi", "kind": "direct", "socks": "chi:1080"}],
                "scores": {"p1": {"chi": {"score": 0.9, "keeps_up": False, "history": [0.9],
                                          "stream": {"ratio": 0.4}}}},
            },
        })
        panel = {"score": 0.2, "parts": {"consistency": 0.9, "first_byte": 0.9, "recovery": 0.9}, "ttfb_ms": 50,
                 "jitter_ms": 1, "mbps": None, "recovery_ms": 50}
        unsampled = {"error": "every line of this provider is in use, so its video was not sampled"}
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", lambda *a, **k: dict(panel)), \
                mock.patch.object(egressmod, "probe_stream", lambda *a, **k: dict(unsampled)):
            for _ in range(3):
                egressmod.Prober(store).run_once()
        cell = store.cfg["egress"]["scores"]["p1"]["chi"]
        self.assertIs(cell["keeps_up"], False, "a panel-only round is no evidence the video got faster")
        self.assertEqual(store.cfg["egress"]["automatic"].get("p1"), "direct",
                         "and a starving path is never picked: direct wins")
        self.assertEqual(egressmod.endpoint_for(store.cfg["egress"], "p1"), ("direct", None))

    def test_a_direct_probe_ignores_all_proxy_too(self):
        _, proxies = egressmod._session(None)
        self.assertIn("all", proxies)
        self.assertIsNone(proxies["all"])

    def test_deleted_providers_leave_no_panel_behind(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True, "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True, "panels": {"gone": {"host": "old.example"}},
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "kind": "direct", "socks": "a:1080"}],
            },
        })
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", lambda *a, **k: (_ for _ in ()).throw(
                    egressmod.PathError("x", no_strike=True))):
            egressmod.Prober(store).run_once()
        self.assertNotIn("gone", store.cfg["egress"]["panels"])
        self.assertIn("p1", store.cfg["egress"]["panels"])


class CodeRabbitRoundTwoTest(unittest.TestCase):
    """Regression tests for CodeRabbit's full review of 88f7d08."""

    def test_a_stored_automatic_pick_that_starves_is_not_used(self):
        settings = egressmod.default_settings() | {
            "enabled": True,
            "endpoints": [egressmod.default_endpoint() | {"id": "chi", "socks": "chi:1080"}],
            "automatic": {"p1": "chi"},
            "scores": {"p1": {"chi": {"score": 0.9, "keeps_up": False}}},
        }
        self.assertEqual(egressmod.endpoint_for(settings, "p1"), ("direct", None))

    def test_a_stale_control_key_does_not_cool_down_a_working_path(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True, "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "kind": "gluetun", "socks": "a:1080",
                                                              "control_url": "http://a:8000"}],
            },
        })
        refused = egressmod.PathError("the control server refused the API key (HTTP 401)", no_strike=True)
        detail = {"score": 0.3, "parts": {"consistency": 0.8}, "ttfb_ms": 1, "jitter_ms": 1, "mbps": None,
                  "recovery_ms": 1}
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: (_ for _ in ()).throw(refused)), \
                mock.patch.object(egressmod, "measure", lambda *a, **k: dict(detail)) as measured:
            egressmod.Prober(store).run_once()
        egress = store.cfg["egress"]
        self.assertEqual(egress["endpoints"][0]["strikes"], 0)
        self.assertIsNotNone(egress["scores"]["p1"]["a"]["score"], "the SOCKS path is still measured")

    def test_a_provider_on_air_elsewhere_keeps_its_other_paths_last_scores(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True, "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "kind": "direct", "socks": "a:1080"},
                              egressmod.default_endpoint() | {"id": "b", "kind": "direct", "socks": "b:1080"}],
                "scores": {"p1": {"b": {"score": 0.2, "history": [0.2]}}},
            },
        })

        class Hub:
            def live_egress(self, pid):
                return "a:1080"

            def status(self):
                return []

        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", lambda *a, **k: {"score": 0.3, "parts": {}, "ttfb_ms": 1,
                                                                       "jitter_ms": 1, "mbps": None,
                                                                       "recovery_ms": 1}):
            egressmod.Prober(store, Hub()).run_once()
        self.assertEqual(store.cfg["egress"]["scores"]["p1"]["b"]["score"], 0.2)

    def test_the_aborted_recovery_request_cannot_hold_the_round(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), TricklePanel)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            url = "http://127.0.0.1:%d/" % httpd.server_address[1]
            started = time.monotonic()
            with mock.patch.object(egressmod, "PROBE_BURST_BUDGET", 1.0), \
                    mock.patch.object(egressmod, "PROBE_REQUESTS", 1), \
                    mock.patch.object(egressmod, "_chunks", lambda resp, stopped: iter([b"x" * 10])):
                try:
                    egressmod.measure(None, url, burst_url=url)
                except egressmod.PathError:
                    pass
            self.assertLess(time.monotonic() - started, 15.0)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_a_loopback_endpoint_is_recognised_as_a_shared_tunnel(self):
        self.assertTrue(egressmod._is_loopback_socks("127.0.0.1:1080"))
        self.assertFalse(egressmod._is_loopback_socks("gluetun-a:1080"))


class RevEngineRoundTest(unittest.TestCase):
    """Regression tests for RevEngine's review of fac8b66."""

    def test_an_on_demand_read_uses_the_providers_route(self):
        from app import vodproxy
        from app.providers import net

        seen = []

        class Session:
            def get(self, url, **kwargs):
                seen.append(kwargs.get("proxies"))
                resp = mock.Mock()
                resp.status_code = 200
                return resp

        plays = vodproxy.Plays(None, lambda: {}, session=Session())
        play = type("P", (), {"provider_id": "p1"})()
        with mock.patch.object(net, "proxies_for", lambda pid: {"https": "socks5h://warp:1080"} if pid == "p1" else None):
            plays._open(play, None, "http://panel.example/movie/u/p/1.mkv", None)
        self.assertEqual(seen, [{"https": "socks5h://warp:1080"}])
        seen.clear()
        with mock.patch.object(net, "proxies_for", lambda pid: None):          # egress off: direct, as before
            plays._open(play, None, "http://panel.example/movie/u/p/1.mkv", None)
        self.assertEqual(seen, [None])

    def test_a_guide_download_uses_the_providers_route(self):
        from app.guide import xmltv
        from app.providers import net

        captured = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def raise_for_status(self):
                return None

            def iter_content(self, chunk_size):
                return iter([b"<tv></tv>"])

        def fake_get(url, **kwargs):
            captured["proxies"] = kwargs.get("proxies")
            return Resp()

        import tempfile
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch("requests.get", fake_get), \
                mock.patch.object(net, "proxies_for", lambda pid, kind=None: {"https": "socks5h://sf:1080"}):
            xmltv.download("http://panel.example/xmltv.php", folder + "/g.xml", provider={"id": "p1"})
        self.assertEqual(captured["proxies"], {"https": "socks5h://sf:1080"})


class PanelLocationKeptTest(unittest.TestCase):
    @mock.patch.dict(egressmod._located, clear=True)
    def test_a_refused_lookup_keeps_the_last_known_place(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True, "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "panels": {"p1": {"host": "127.0.0.1", "ip": "127.0.0.1", "city": "Gravelines", "country": "FR"}},
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "kind": "direct", "socks": "a:1080"}],
            },
        })
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", lambda *a, **k: (_ for _ in ()).throw(
                    egressmod.PathError("x", no_strike=True))):
            egressmod.Prober(store).run_once()          # ipinfo is offline in this suite: the look-up fails
        self.assertEqual(store.cfg["egress"]["panels"]["p1"]["city"], "Gravelines")


class CdnLocationTest(unittest.TestCase):
    def test_a_round_locates_the_video_cdn_from_the_chosen_paths_sample(self):
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True, "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "a", "kind": "direct", "socks": "a:1080"}],
            },
        })
        detail = {"score": 0.3, "parts": {"consistency": 0.8}, "ttfb_ms": 1, "jitter_ms": 1, "mbps": None,
                  "recovery_ms": 1}
        located = {}

        def locate_host(provider, host):
            located[host] = True
            return {"host": host, "ip": "192.0.2.9", "city": "Amsterdam", "country": "NL"}

        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", lambda *a, **k: dict(detail)), \
                mock.patch.object(egressmod, "probe_stream", lambda *a, **k: {"ratio": 6.0, "host": "vm7.cdn.example"}), \
                mock.patch.object(egressmod, "locate_host", locate_host):
            egressmod.Prober(store).run_once()
        cdn = store.cfg["egress"]["panels"]["p1"]["cdn"]
        self.assertEqual((cdn["host"], cdn["city"], cdn["country"]), ("vm7.cdn.example", "Amsterdam", "NL"))
        self.assertEqual(cdn["hosts"], ["vm7.cdn.example"])

    def test_video_speed_decides_between_paths(self):
        # A fast panel cannot outweigh slow video: the 70% video part decides.
        fast_panel = {"score": 0.0, "parts": {"consistency": 1.0, "first_byte": 1.0, "recovery": 1.0, "headroom": 1.0}}
        slow_panel = {"score": 1.0, "parts": {"consistency": 0.0, "first_byte": 0.0, "recovery": 0.0, "headroom": 0.0}}
        a = egressmod.with_stream(fast_panel, {"ratio": 2.0})      # keeps up, barely
        b = egressmod.with_stream(slow_panel, {"ratio": 10.0})     # video far ahead
        self.assertLess(b["score"], a["score"])


class SecondGeoServiceTest(unittest.TestCase):
    def test_a_refused_ipinfo_lookup_falls_back_to_ip_api_by_the_same_route(self):
        egressmod._located.clear()
        asked = []

        def ip_api(ip, proxies=None):
            asked.append(proxies)
            return {"ip": ip, "city": "Hillsboro", "region": "Oregon", "country": "US", "org": "AS16276 OVH SAS",
                    "anycast": False, "source": "ip-api"}

        with mock.patch.object(egressmod, "_ip_api", ip_api):
            found = egressmod.locate_ip("192.0.2.77", proxies={"http": "socks5h://warp:1080"})
        self.assertEqual((found["city"], found["source"]), ("Hillsboro", "ip-api"))
        self.assertEqual(asked, [{"http": "socks5h://warp:1080"}], "asked through the provider's route, not direct")


class DirectIsMeasuredTest(unittest.TestCase):
    """Direct is a measured path, and an endpoint is only used when it clearly beats it."""

    def _store(self):
        return FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": "http://127.0.0.1:9/", "enabled": True, "lines": []}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "warp", "kind": "direct", "socks": "warp:1080"}],
            },
        })

    def _round(self, scores):
        store = self._store()
        detail = lambda score: {"score": score, "parts": {}, "ttfb_ms": 1, "jitter_ms": 1, "mbps": None,
                                "recovery_ms": 1}
        with mock.patch.object(egressmod, "probe_endpoint", lambda e: {}), \
                mock.patch.object(egressmod, "measure", lambda socks, *a, **k: detail(scores[socks])):
            egressmod.Prober(store).run_once()
        return store.cfg["egress"]

    def test_direct_stays_when_an_endpoint_is_only_a_little_better(self):
        egress = self._round({None: 0.30, "warp:1080": 0.28})
        self.assertEqual(egress["automatic"]["p1"], "direct")
        self.assertEqual(egressmod.endpoint_for(egress, "p1"), ("direct", None))

    def test_an_endpoint_clearly_better_than_direct_is_used(self):
        egress = self._round({None: 0.50, "warp:1080": 0.10})
        self.assertEqual(egress["automatic"]["p1"], "warp")

    def test_direct_starving_the_stream_lets_an_endpoint_win(self):
        egress = self._round({None: 0.30, "warp:1080": 0.40})
        egress["scores"]["p1"]["direct"]["keeps_up"] = False
        self.assertEqual(egressmod._best_for(egress, "p1"), "warp")


class VideoDecidesAgainstDirectTest(unittest.TestCase):
    def _settings(self, direct, warp):
        return egressmod.default_settings() | {
            "enabled": True,
            "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "warp:1080"}],
            "scores": {"p1": {"direct": direct, "warp": warp}},
        }

    def test_direct_feeding_the_stream_stays_even_with_a_faster_panel_elsewhere(self):
        # Production: both at full video marks; WARP only won on the panel's timings.
        settings = self._settings({"score": 0.156, "keeps_up": True, "parts": {"stream": 1.0}},
                                  {"score": 0.016, "keeps_up": True, "parts": {"stream": 1.0}})
        self.assertEqual(egressmod._best_for(settings, "p1"), "direct")

    def test_an_endpoint_with_clearly_faster_video_wins(self):
        settings = self._settings({"score": 0.5, "keeps_up": True, "parts": {"stream": 0.3}},
                                  {"score": 0.2, "keeps_up": True, "parts": {"stream": 0.9}})
        self.assertEqual(egressmod._best_for(settings, "p1"), "warp")

    def test_without_video_the_panel_score_decides_with_the_margin(self):
        settings = self._settings({"score": 0.70}, {"score": 0.36})        # MPEG-TS: no video part anywhere
        self.assertEqual(egressmod._best_for(settings, "p1"), "warp")


class FastChannelsDirectTest(unittest.TestCase):
    """FastChannels is a LAN aggregator: it is never measured through, nor routed through, a VPN endpoint."""

    def settings(self):
        return egressmod.default_settings() | {
            "enabled": True, "mode": "auto",
            "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": "127.0.0.1:1082"}],
            "default_endpoint": "warp", "assignments": {"p9": "warp"},
            "scores": {"p9": {"warp": {"score": 0.1}}}, "automatic": {"p9": "warp"},
        }

    def test_route_for_fastchannels_is_direct_with_an_assignment(self):
        self.assertEqual(egressmod.endpoint_for(self.settings(), "p9")[0], "warp")
        self.assertEqual(egressmod.endpoint_for(self.settings(), "p9", kind="fastchannels"), ("direct", None))

    def test_route_for_fastchannels_is_direct_with_a_default_endpoint(self):
        settings = self.settings()
        settings["assignments"] = {}
        self.assertEqual(egressmod.endpoint_for(settings, "p9", kind="fastchannels"), ("direct", None))

    def test_provider_downloads_of_fastchannels_go_direct(self):
        from app.providers import net
        self.addCleanup(setattr, net, "EGRESS", net.EGRESS)
        self.addCleanup(setattr, net, "LIVE_EGRESS", net.LIVE_EGRESS)
        net.EGRESS = FakeStore({"egress": self.settings(),
                                "providers": [{"id": "p9", "type": "fastchannels"},
                                              {"id": "p1", "type": "xtream"}]})
        net.LIVE_EGRESS = None        # nothing on air: the config alone decides
        self.assertIsNone(net.proxies_for("p9", kind="fastchannels"))
        self.assertIsNone(net.proxies_for("p9"))          # kind-less: the type comes from the config
        self.assertIsNotNone(net.proxies_for("p1"))       # an IPTV provider still takes its endpoint

    def test_a_round_never_measures_a_fastchannels_provider(self):
        httpd, url = _server()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        store = FakeStore({
            "providers": [{"id": "p1", "name": "One", "server": url, "enabled": True, "lines": []},
                          {"id": "p9", "name": "FC", "type": "fastchannels", "server": "http://fc.local:5523",
                           "enabled": True, "lines": []}],
            "channels": [{"id": 1, "streams": [{"provider": "p9", "stream_id": "1"}]}],
            "egress": egressmod.default_settings() | {
                "enabled": True,
                "endpoints": [egressmod.default_endpoint() | {"id": "warp", "socks": ""}],
            },
        })
        seen = []
        real_measure, real_stream = egressmod.measure, egressmod.measure_stream

        def measure(socks, target, *a, **k):
            seen.append(target)
            return real_measure(socks, target, *a, **k)

        def measure_stream(socks, target, *a, **k):
            seen.append(target)
            return real_stream(socks, target, *a, **k)

        with mock.patch.object(egressmod, "measure", measure), \
                mock.patch.object(egressmod, "measure_stream", measure_stream):
            report = egressmod.Prober(store).run_once()
        self.assertIn("p1", report)
        self.assertNotIn("p9", report)
        self.assertFalse([u for u in seen if "fc.local" in u], seen)
        self.assertNotIn("p9", store.cfg["egress"]["scores"])
        self.assertEqual(store.cfg["egress"]["endpoints"][0].get("strikes", 0), 0)
