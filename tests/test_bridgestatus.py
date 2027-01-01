import unittest

import requests
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import ANY, Mock, patch

from tests.web_node import NODE, run_node, source

from app import bridgestatus, server
from app.providers.net import send


class BridgeStatus(unittest.TestCase):
    def test_active_clients_only(self):
        data = {"slots": {"shared": {}}, "tunes": {
            "a": {"kind": "direct", "client_name": "ott-downloadr", "active": True},
            "b": {"kind": "direct", "client_name": "ott-downloadr", "active": True},
            "c": {"kind": "direct", "active": False, "status": "running"},
            "d": {"kind": "direct", "status": "starting"},
            "e": {"kind": "fc", "status": "running"},
            "f": {"kind": "future", "active": True},
        }}
        self.assertEqual(bridgestatus.summarize(data), {
            "live": 1, "clients": {"ott-downloadr": 2, "Direct client (unknown)": 1}, "shared": True})
        self.assertIsNone(bridgestatus.summarize({"tunes": {}}))

    def setUp(self):
        self.line = dict(id="bridge", name="DRM bridge", max_streams=2, playlist=True,
                         server="http://example.invalid/prefix/channels.m3u8?provider=x")
        self.provider = dict(id="fc", name="FC", type="fastchannels", lines=[self.line])
        self.url = "http://example.invalid/prefix/health"
        for name, value in [("_cache", {}), ("_pending", {}), ("_retired", set())]:
            self.enterContext(patch.object(bridgestatus, name, value))
        self.enterContext(patch.object(server, "_bridge_warnings", {}))
        self.thread = self.enterContext(patch.object(bridgestatus, "threading")).Thread
        self.send = self.enterContext(patch.object(bridgestatus.net, "send"))
        clock = self.enterContext(patch.object(bridgestatus, "time"))
        self.enterContext(patch.object(bridgestatus.net, "time", clock))
        self.clock = clock.monotonic
        self.clock.return_value = 100
        self.response = self.send.return_value.__enter__.return_value
        self.response.status_code = 200
        self.response.raw.read1.side_effect = [
            b'{"tunes":{"a":{"kind":"direct","client_name":"ott-downloadr","active":true,"detail":"private"}}}', b'']

    def refresh(self, url=None):
        # Finish the scheduled worker, or register one for a standalone read.
        url = url or self.url
        started = bridgestatus._pending.setdefault(url, self.clock.return_value)
        bridgestatus._refresh(url, self.provider, "bridge", started)
        self.assertNotIn(url, bridgestatus._pending)

    def rows(self):
        return server.line_usage({"providers": [self.provider]}, None, [])

    def test_line_poll_does_not_change_coax_occupancy(self):
        self.provider["lines"].append(dict(self.line, id="bridge-2", server=self.line["server"] + "y"))
        for _ in range(2):
            self.assertNotIn("bridge_activity", self.rows()[0])
        self.thread.return_value.start.assert_called_once()
        self.assertEqual(self.thread.call_args.kwargs["args"], (self.url, self.provider, "bridge", 100))
        self.refresh()
        self.send.assert_called_once_with("GET", self.url, self.provider, label="bridge status",
                                          deadline=102, follow=False, stream=True, session=ANY)
        row, alias = self.rows()
        self.assertNotIn("bridge_activity", alias)
        session = dict(provider_id="fc", line_id="bridge", channel_id=7, channel_name="Seven")
        held = server.line_usage({"providers": [self.provider]}, None, [session])[0]
        self.assertEqual(held["used"], 1)
        self.assertEqual(held["channels"], [{"id": 7, "name": "Seven"}])
        self.assertEqual(held["bridge_activity"], row["bridge_activity"])
        self.assertEqual(row["used"], 0)
        self.assertEqual(row["bridge_activity"], {"live": 0, "clients": {"ott-downloadr": 1}, "shared": False})

    def test_alias_across_providers(self):
        other = dict(self.provider, id="other", lines=[dict(self.line, server=self.line["server"] + "y")])
        cfg = {"providers": [self.provider, other]}
        server.line_usage(cfg, None, [])
        self.thread.assert_called_once()
        bridgestatus._refresh(*self.thread.call_args.kwargs["args"])
        first, second = server.line_usage(cfg, None, [])
        self.assertIn("bridge_activity", first)
        self.assertNotIn("bridge_activity", second)

    def test_failed_reads_preserve_then_expire(self):
        self.refresh()
        self.clock.return_value = 103
        self.response.raw.read1.side_effect = [b' ' * (1 << 20), b' ', b'{"tunes":{}}', b'']
        with self.assertLogs(bridgestatus.log, "WARNING") as messages:
            self.refresh()
        self.assertIn("response exceeds 1 MiB", messages.output[0])
        self.assertTrue(self.rows()[0]["bridge_activity"]["stale"])
        self.clock.return_value = 114
        self.send.side_effect = TimeoutError()
        self.refresh()
        self.assertTrue(self.rows()[0]["bridge_activity"]["stale"])
        self.clock.return_value = 115
        self.assertNotIn("bridge_activity", self.rows()[0])

    def test_idle_clears_immediately(self):
        self.refresh()
        self.assertIn("bridge_activity", self.rows()[0])
        self.response.raw.read1.side_effect = [b'{"tunes":{}}', b'']
        self.refresh()
        self.assertNotIn("bridge_activity", self.rows()[0])

    def test_optional_module_absent(self):
        with patch.object(server, "importlib") as loader, self.assertLogs(server.log, "WARNING") as logs:
            loader.import_module.side_effect = ImportError("broken")
            for _ in range(2):
                self.assertNotIn("bridge_activity", self.rows()[0])
        with patch.object(server, "time") as clock:
            clock.monotonic.return_value = server._bridge_warnings[None]
            self.refresh()
            self.assertIn("bridge_activity", self.rows()[0])
        loader.import_module.assert_called_once()
        self.assertEqual(len(logs.output), 1)

    def test_optional_activity_failure(self):
        self.provider["lines"].append(dict(self.line, id="bridge-2"))
        summary = dict(live=1, shared=False, clients={})
        with patch.object(bridgestatus, "activity", side_effect=[ValueError(), summary] * 2), \
                self.assertLogs(server.log) as logs:
            for _ in range(2):
                first, second = self.rows()
                self.assertNotIn("bridge_activity", first)
                self.assertEqual(second["bridge_activity"], summary)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("bridge of provider fc", logs.output[0])

    def test_replace_stalled_worker_once(self):
        self.rows()
        with self.assertLogs("coax.providers", "INFO") as logs:
            for t in (130, 165):
                self.clock.return_value = t
                self.rows()
            self.assertEqual(self.thread.call_count, 2)
            old, new = self.thread.call_args_list
            bridgestatus._refresh(*new.kwargs["args"])
            self.response.status_code = 503
            bridgestatus._refresh(*old.kwargs["args"])
        self.assertIn("recovered", logs.output[-1])
        self.assertFalse(bridgestatus._retired)
        self.assertFalse(bridgestatus._pending)
        self.assertIn("bridge_activity", self.rows()[0])

    def test_retired_read_finishes_before_replacement(self):
        self.rows()
        with self.assertLogs("coax.providers") as logs:
            for t in (103, 130, 165, 300, 505):
                self.clock.return_value = t
                self.rows()
            self.assertEqual(self.thread.call_count, 2)
            bridgestatus._refresh(*self.thread.call_args_list[0].kwargs["args"])
            self.assertFalse(bridgestatus._retired)
            self.rows()
            self.assertEqual(self.thread.call_count, 3)
            self.assertNotIn("bridge_activity", self.rows()[0])
        self.assertEqual(len(logs.output), 1)

    def test_origin_and_prefix(self):
        self.provider["lines"].extend([
            dict(self.line, id="bridge-2", server="http://EXAMPLE.invalid:80/prefix/playlist.m3u"),
            dict(self.line, id="bridge-3", server="http://example.invalid/other/channels.m3u")])
        self.rows()
        self.assertEqual(self.thread.call_count, 2)

    def test_slow_body_deadline(self):
        def chunks(*args, **kwargs):
            self.clock.return_value += 1.1
            return b" "
        self.response.raw.read1.side_effect = chunks
        with self.assertLogs("coax.providers") as logs:
            self.refresh()
        self.assertIn("deadline exceeded", logs.output[0])

    def test_playlist_alias(self):
        self.line["server"] = "https://host/prefix/playlist.m3u"
        self.rows()
        self.assertIn("https://host/prefix/health", bridgestatus._pending)

    def test_unsupported_routes(self):
        for url in ["http://[bad", "http://a:bad/channels.m3u", "http://a/feeds/mixed", "http://a:0/channels.m3u",
                    "ftp://host/channels.m3u", "http:///channels.m3u"]:
            self.line["server"] = url
            self.assertNotIn("bridge_activity", self.rows()[0])
        self.thread.assert_not_called()

    def test_thread_start_failure_does_not_suppress_http_warning(self):
        self.line.update(server="http://example.invalid/prefix", playlist=False)
        self.thread.return_value.start.side_effect = RuntimeError()
        with self.assertLogs(bridgestatus.log, "WARNING") as messages:
            self.assertNotIn("bridge_activity", self.rows()[0])
        self.assertIn("thread", messages.output[0])
        self.assertEqual(bridgestatus._cache[self.url].failures, 0)
        self.assertFalse(bridgestatus._pending)
        self.clock.return_value += 3
        self.thread.return_value.start.side_effect = None
        self.rows()
        self.assertEqual(set(bridgestatus._pending), {self.url})
        self.response.status_code = 401
        with self.assertLogs(bridgestatus.log, "WARNING") as messages:
            self.refresh()
        self.assertIn("HTTP 401", messages.output[0])

    def test_slow_success_at_three_second_poll_intervals(self):
        def slow_read(*args, **kwargs):
            self.clock.return_value += 1.5
            return self.send.return_value

        self.send.side_effect = slow_read
        for t in range(100, 113, 3):
            self.clock.return_value = t
            row = self.rows()[0]
            if t > 100:
                self.assertNotIn("stale", row["bridge_activity"])
            if bridgestatus._pending:
                self.response.raw.read1.side_effect = [b'{"tunes":{"x":{"kind":"fc","active":true}}}', b'']
                self.refresh()
        self.assertGreater(self.send.call_count, 1)

    def test_missing_endpoint_and_warning(self):
        self.refresh()
        self.clock.return_value += 3
        self.response.status_code = 404
        with self.assertLogs(bridgestatus.log, "WARNING") as messages:
            self.refresh()
            self.assertTrue(self.rows()[0]["bridge_activity"]["stale"])
        self.assertIn("HTTP 404", messages.output[0])
        self.clock.return_value += 2
        self.rows()
        self.thread.assert_called_once()

    def test_first_failure_backoff(self):
        for status, body in [(404, b""), (410, b""), (401, b""), (403, b""),
                             (200, b"<html>"), (200, b"{}"), (200, b"[]"),
                             (200, b'{"tunes":{},"slots":1}')]:
            with self.subTest(status=status, body=body):
                bridgestatus._cache.clear()
                bridgestatus._pending.clear()
                self.thread.reset_mock()
                self.response.status_code = status
                self.response.raw.read1.side_effect = [body, b""]
                with self.assertLogs("coax.providers", "INFO") as messages:
                    self.refresh()
                self.assertEqual(messages.records[0].levelname, "WARNING" if status in (401, 403) else "INFO")
                self.assertIn("bridge of provider fc", messages.output[0])
                reason = {b"<html>": "invalid JSON", b"{}": "missing bridge tunes",
                          b"[]": "missing bridge tunes", b'{"tunes":{},"slots":1}': "invalid bridge slots"}
                self.assertIn(reason.get(body, f"HTTP {status}"), messages.output[0])
                self.assertEqual(bridgestatus._cache[self.url].retry_at, self.clock.return_value + 60)
                self.clock.return_value += 59
                self.rows()
                self.thread.assert_not_called()
                self.clock.return_value += 1
                self.rows()
                self.thread.assert_called_once()

    def test_age_and_repeated_failures(self):
        self.refresh()
        self.clock.return_value += 10
        self.assertNotIn("stale", self.rows()[0]["bridge_activity"])
        self.clock.return_value += 3
        self.assertTrue(self.rows()[0]["bridge_activity"]["stale"])
        self.response.status_code = 500
        with self.assertLogs(bridgestatus.log, "WARNING") as messages:
            for wait in (2, 4, 8, 15, 15):
                self.refresh()
                self.assertEqual(bridgestatus._cache[self.url].retry_at, self.clock.return_value + wait)
                self.clock.return_value += wait
                self.rows()
        self.assertEqual(len(messages.output), 1)
        self.assertNotIn("bridge_activity", self.rows()[0])

    def test_sparse_polls_and_eviction(self):
        self.response.status_code = 503
        with self.assertLogs(bridgestatus.log, "WARNING") as messages:
            for delay in (2, 4, 8, 16, 32, 60, 60):
                self.rows()
                self.assertIn(self.url, bridgestatus._pending)
                self.refresh()
                self.assertEqual(bridgestatus._cache[self.url].retry_at, self.clock.return_value + delay)
                self.clock.return_value += max(30, delay)
        self.assertEqual(len(messages.output), 1)
        self.clock.return_value += 300
        self.rows()
        self.assertNotIn(self.url, bridgestatus._cache)

    def test_auth_and_policy_refusals_on_known_bridge(self):
        for code in (401, 403, 302):
            with self.subTest(code=code):
                self.send.side_effect = None
                self.response.status_code = 200
                self.response.raw.read1.side_effect = [b'{"tunes":{}}', b'']
                self.refresh()
                self.response.status_code = code
                if code == 302:
                    self.send.side_effect = bridgestatus._Redirect("http://other.invalid/")
                with self.assertLogs(bridgestatus.log, "WARNING") as messages:
                    self.refresh()
                self.assertIn("unsafe bridge redirect" if code == 302 else f"HTTP {code}", messages.output[0])
                self.assertEqual(bridgestatus._cache[self.url].retry_at, self.clock.return_value + 60)

    def test_real_redirect_keeps_auth(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                if self.path == "/done":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"tunes":{}}')
                    return
                self.send_response(302)
                location = f"http://127.0.0.1:{self.server.server_port}/second" if self.path == "/health" else "done"
                self.send_header("Location", location)
                self.end_headers()

        with HTTPServer(("127.0.0.1", 0), Handler) as http:
            worker = Thread(target=http.serve_forever, daemon=True)
            worker.start()
            try:
                with patch.object(bridgestatus.net, "send", wraps=send) as transport:
                    url = f"http://a:b@127.0.0.1:{http.server_port}/health"
                    self.assertEqual(bridgestatus._read(url, self.provider), (200, None))
                    self.assertEqual([call.kwargs["deadline"] for call in transport.call_args_list], [102] * 3)
            finally:
                http.shutdown()
                worker.join()
        self.assertEqual(requests, [(path, "Basic YTpi") for path in ("/health", "/second", "/done")])

    def test_redirect_policy(self):
        configured = "http://a:b@example.invalid/health"
        redirect = Mock(is_redirect=True, headers={"Location": "https://x:y@example.invalid/health"})

        def follow(method, url, provider, **kwargs):
            if url == configured:
                kwargs["session"].hooks["response"][0](redirect)
            return self.send.return_value

        self.send.side_effect = follow
        self.assertEqual(bridgestatus._read(configured, self.provider)[0], 200)
        self.assertEqual(self.send.call_args.args[1], "https://a:b@example.invalid/health")
        redirect.close.assert_called_once()
        for url, target in [(self.url, "https://other.invalid/"), (self.url, "https://example.invalid:8443/"),
                            ("https://example.invalid/health", self.url)]:
            redirect.headers["Location"] = target
            self.send.side_effect = bridgestatus._Redirect(target)
            with self.assertRaisesRegex(ValueError, "unsafe"):
                bridgestatus._read(url, self.provider)
        for target in ("http://host:bad/", "http://[bad"):
            self.send.side_effect = bridgestatus._Redirect(target)
            with self.assertRaisesRegex(bridgestatus._RefusedRedirect, "malformed"):
                bridgestatus._read(self.url, self.provider)
        self.send.side_effect = bridgestatus._Redirect("/health")
        with self.assertRaisesRegex(ValueError, "too many"):
            bridgestatus._read(self.url, self.provider)

    def test_skip_ineligible_lines(self):
        with patch.dict(self.line, server=""):
            self.rows()
        self.provider.update(enabled=False)
        self.rows()
        session = dict(provider_id="fc", line_id="bridge", channel_id=7, channel_name="Seven")
        rows = server.line_usage({"providers": [self.provider]}, None, [session])
        self.assertEqual(rows[0]["used"], 1)
        self.provider.update(enabled=True, type="m3u")
        self.rows()
        self.provider.update(type="fastchannels")
        self.line.update(id="plain")
        self.rows()
        self.line.update(id="bridge", enabled=False)
        self.rows()
        self.thread.assert_not_called()
        self.provider["lines"].append(dict(self.line, id="bridge-2", enabled=True))
        self.refresh()
        first, second = self.rows()
        self.assertNotIn("bridge_activity", first)
        self.assertIn("bridge_activity", second)

    def test_malformed_tune_does_not_hide_live(self):
        data = {"slots": None, "tunes": {"x": None, "y": {"kind": "fc", "active": True}}}
        self.assertEqual(bridgestatus.summarize(data), {"live": 1, "shared": False, "clients": {}})

    def test_changed_reason_and_redaction(self):
        url = "http://fakeuser:secret@example.invalid/health"
        with self.assertLogs("coax.providers", "WARNING") as messages:
            with patch.object(bridgestatus.net, "send", send), patch.object(
                    requests.Session, "request", side_effect=requests.ConnectionError(url)):
                self.refresh(url)
            self.response.status_code = 401
            for _ in range(2):
                self.refresh(url)
            self.send.side_effect = bridgestatus.net.ProviderError("bridge status took too long (overall deadline exceeded)")
            self.refresh(url)
        self.assertEqual(len(messages.output), 3)
        for text, reason in zip(messages.output, ("ConnectionError", "HTTP 401", "deadline exceeded")):
            self.assertIn(reason, text)
            self.assertNotRegex(text, "fakeuser|secret|example.invalid")

    def test_flapping_bridge(self):
        with self.assertLogs("coax.providers", "INFO") as messages:
            for second, code in [(0, 503), (3, 200), (6, 503), (9, 200), (12, 503), (60, 503), (65, 200)]:
                self.clock.return_value = 100 + second
                self.response.status_code = code
                self.response.raw.read1.side_effect = [b'{"tunes":{}}', b'']
                self.refresh()
        self.assertEqual([r.levelname for r in messages.records], ["WARNING", "INFO", "WARNING", "INFO"])
        self.assertIn("recovered", messages.output[-1])

    def test_distinct_logins(self):
        self.line.update(server="http://a:b@host/channels.m3u")
        self.provider["lines"].append(dict(self.line, id="bridge-2", server="http://a:c@host/channels.m3u"))
        self.rows()
        self.assertEqual(self.thread.call_count, 2)
        for call in self.thread.call_args_list:
            self.response.raw.read1.side_effect = [b'{"tunes":{"x":{"kind":"fc","active":true}}}', b'']
            bridgestatus._refresh(*call.kwargs["args"])
        self.assertEqual([row["bridge_activity"]["live"] for row in self.rows()], [1, 1])

    def test_start_failure_recurs_after_recovery(self):
        with self.assertLogs("coax.providers", "INFO") as logs:
            for t in (100, 103, 110, 120, 160, 163):
                self.clock.return_value = t
                success = t in (103, 163)
                self.thread.return_value.start.side_effect = None if success else RuntimeError()
                self.rows()
                if success:
                    self.response.raw.read1.side_effect = [b'{"tunes":{}}', b'']
                    bridgestatus._refresh(*self.thread.call_args.kwargs["args"])
        self.assertEqual([r.levelname for r in logs.records], ["WARNING", "INFO", "WARNING", "INFO"])

    def test_start_failure_with_good_reading(self):
        self.refresh()
        self.thread.return_value.start.side_effect = RuntimeError()
        with self.assertLogs(bridgestatus.log, "WARNING") as messages:
            for _ in range(2):
                self.clock.return_value += 3
                self.assertTrue(self.rows()[0]["bridge_activity"]["stale"])
        self.assertEqual(len(messages.output), 1)

    def test_cache_eviction_without_bridges(self):
        self.refresh()
        self.provider["lines"].clear()
        self.clock.return_value += 303
        self.rows()
        self.assertEqual(bridgestatus._cache, {})

    def test_stalled_worker(self):
        self.refresh()
        self.clock.return_value += 3
        self.rows()
        with self.assertLogs("coax.providers", "WARNING") as logs:
            for _ in range(2):
                self.clock.return_value += 3
                self.assertTrue(self.rows()[0]["bridge_activity"]["stale"])
        self.thread.assert_called_once()
        self.assertEqual(len(logs.output), 1)

    def test_alternating_errors_share_outage(self):
        with self.assertLogs("coax.providers", "WARNING") as logs:
            for code in (503, 502, 503, 502):
                self.clock.return_value += 65
                self.response.status_code = code
                self.refresh()
        self.assertEqual(len(logs.output), 2)

    def test_delayed_retries_share_warning_window(self):
        self.response.status_code = 503
        with self.assertLogs("coax.providers", "WARNING") as logs:
            for second in (0, 6, 15, 60):
                self.clock.return_value = 100 + second
                self.rows()
                self.clock.return_value += 3
                self.rows()
                self.refresh()
        self.assertEqual(self.thread.call_count, 4)
        self.assertEqual(sum("delayed" in msg for msg in logs.output), 1)
        self.assertEqual(sum("HTTP 503" in msg for msg in logs.output), 1)

    def test_shared_slot_shape(self):
        for pool, shared in [(None, False), (False, False), ({}, True), (True, True)]:
            data = {"tunes": {"x": {"kind": "fc", "active": True}}, "slots": {"shared": pool}}
            self.assertEqual(bridgestatus.summarize(data)["shared"], shared)

    def test_label_boundaries(self):
        for label in ("x" * 48, "x" * 49, ".name", " name"):
            tune = dict(kind="direct", active=True, client_name=label)
            expected = label if len(label) == 48 else "Direct client (unknown)"
            self.assertEqual(bridgestatus.summarize({"tunes": {"x": tune}})["clients"], {expected: 1})

    def test_bad_label(self):
        tune = dict(kind="direct", active=True, client_name="<bad>")
        self.assertEqual(bridgestatus.summarize({"tunes": {"x": tune}})["clients"], {"Direct client (unknown)": 1})

    def render(self, script):
        js = source("status.js")
        functions = [js[js.index("async function poll()"):js.index("const kpi =")]]
        functions.append(js[js.index("export async function mount("):js.index("function onNet(")].replace("export ", ""))
        start = js.index("async function pollDvr(")
        functions.append(js[start:js.index("\n}", start) + 2])
        for name in ("groupDirect", "drawSessions", "bridgeActivity", "drawLines"):
            start = js.index("function " + name + "(")
            functions.append(js[start:js.index("\n}", start) + 2])
        result = run_node("\n".join(functions) + r"""
const assert = require('node:assert/strict');
let root = {isConnected: true};
const joinPlays = () => ({left: []});
const el = {style: {}}, lines = {}, dvr = {}, warning = {hidden: true};
const $ = id => id === "#statusWarning" ? warning : id === "#lines" ? lines : id.startsWith("#dvr") ? dvr : el, esc = s => String(s).replaceAll('<', '&lt;');
const icon = String, toastError = () => {}, emptyState = ({title}) => title;
const row = {provider_name: 'FC', line_name: 'Bridge', used: 0, max: 2};
let shown, pollBusy = false, failed = false;
let dvrPlays = [], dvrBusy = false, dvrAt = 0;
let pollGen = 1, dvrMount = 1, logPollGen = 0, logPolling, history, lastBytes, logSeq, logLines, follow, timer, logTimer;
const window = {addEventListener() {}, removeEventListener() {}}, onNet = () => {}, refreshNetwork = async () => {};
const setInterval = () => 0, clearInterval = () => {}, pollLog = () => {}, POLL_MS = 3000;
const DVR_MS = 5000, dvrCardHtml = () => "DVR";
const api = {status: async () => ({lines: [row]}), dvrMonitor: async () => ({enabled: true})};
const countViewers = () => 0, kpi = String, fmtInt = String, fmtRate = String, fmtDuration = String, drawRefresh = () => {};
const groupPlays = () => [], CSS = {escape: String}, drmCardInner = () => "Playing";
const fdrag = null, focusOf = () => null, showFeeds = () => {}, refocus = () => {};
const document = {createElement: () => ({dataset: {}, querySelector: () => null})};
(async () => {
""" + script + r"""
console.log("finished");
})().catch(error => { console.error(error); process.exitCode = 1; });
""")
        self.assertIn("finished", result.splitlines())

    @unittest.skipUnless(NODE, "requires Node")
    def test_dvr_redraw_after_playback(self):
        self.render(r"""
row.bridge_activity = {clients: {client: 1}, live: 0};
await poll();
el.querySelector = () => null;
el.querySelectorAll = () => [];
el.appendChild = card => el.card = card;
drawSessions([], [{key: "direct"}], shown.lines);
assert.equal(el.innerHTML, "");
assert.equal(el.card.innerHTML, "Playing");
await pollDvr(true);
assert.equal(dvr.innerHTML, "DVR");
assert.match(el.innerHTML, /Bridge active.*client/);
""")

    @unittest.skipUnless(NODE, "requires Node")
    def test_status_outage_during_playback(self):
        self.render(r"""
el.querySelector = () => null;
el.querySelectorAll = () => [];
el.appendChild = card => el.card = card;
const playing = async () => ({lines: [row], drm_plays: [{key: "direct"}]});
api.status = playing;
await poll();
api.status = async () => { throw Error("offline"); };
await poll();
assert.equal(warning.hidden, false);
assert.equal(el.card.innerHTML, "Playing");
await pollDvr(true);
assert.equal(warning.hidden, false);
api.status = playing;
await poll();
assert.equal(warning.hidden, true);
""")

    @unittest.skipUnless(NODE, "requires Node")
    def test_remount_during_outage(self):
        self.render(r"""
api.status = async () => { throw Error("offline"); };
for (let i = 0; i < 2; i++) {
  warning.hidden = true;
  el.innerHTML = "";
  await mount({isConnected: true, _feedsBound: true});
  assert.equal(warning.hidden, false);
  assert.match(el.innerHTML, /Status unavailable/);
  unmount();
}
""")

    @unittest.skipUnless(NODE, "requires Node")
    def test_first_status_failure_is_not_idle(self):
        self.render(r"""
api.status = async () => { throw Error("offline"); };
await poll();
assert.match(el.innerHTML, /Status unavailable/);
await pollDvr(true);
assert.match(el.innerHTML, /Status unavailable/);
""")

    @unittest.skipUnless(NODE, "requires Node")
    def test_status_failure_clears_activity_until_recovery(self):
        self.render(r"""
row.bridge_activity = {clients: {client: 1}, live: 0};
const status = api.status;
await poll();
api.status = async () => { throw Error("offline"); };
await poll();
assert.match(el.innerHTML, /Status unavailable/);
assert.doesNotMatch(lines.innerHTML, /Bridge active|client/);
assert.match(lines.innerHTML, /Bridge.*0 \/ 2/);
await pollDvr(true);
await poll();
assert.match(el.innerHTML, /Status unavailable/);
api.status = status;
await poll();
assert.match(el.innerHTML, /Bridge active.*client/);
assert.match(lines.innerHTML, /Bridge active.*client/);
""")

    @unittest.skipUnless(NODE, "requires Node")
    def test_render(self):
        self.render(r"""
await poll();
drawSessions([], [], shown.lines);
assert.match(el.innerHTML, /No Coax playback sessions/);
drawLines(shown.lines);
assert.doesNotMatch(lines.innerHTML, /Bridge active|Coax /);
row.bridge_activity = {clients: {'<client>': 2}, live: 1, shared: true};
await poll();
assert.match(el.innerHTML, /No Coax playback sessions/);
for (const html of [el.innerHTML, lines.innerHTML]) {
  assert.match(html, /Bridge active.*&lt;client>.*2 direct.*1 live.*shared slots/);
  assert.doesNotMatch(html, /<client>/);
}
assert.match(lines.innerHTML, /Coax 0 \/ 2/);
row.bridge_activity.stale = true;
drawLines(shown.lines);
assert.match(lines.innerHTML, /last known/);
assert.doesNotMatch(lines.innerHTML, /badge-ok/);
assert.doesNotMatch(bridgeActivity({live: 2, clients: {}, shared: false}), /shared slots/);
shown.lines.push({...row, line_name: "Second", bridge_activity: {live: 1, clients: {}}});
drawSessions([], [], shown.lines);
assert.match(el.innerHTML, /last known[^]*Second[^]*Bridge active/);
""")
