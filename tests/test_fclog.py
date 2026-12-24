"""FastChannels' own reason for a failed channel: which log line counts, and what never leaves a line."""

import json
import threading
import time
import unittest
from unittest import mock

from app import hub as hubmod
from app.providers import fastchannels, fclog
from tests.fixtures.hub.support import channel, config, wait_for
from tests.test_fcsync import FcCase
from tests.test_hub import make
from tests.test_server_api import ApiTestCase

JSON = {"Content-Type": "application/json"}


def row(message, level="WARNING", logger="app.routes.play"):
    return "2026-12-20 10:00:00,123 %-8s %s: %s\n" % (level, logger, message)


def asked(cid="abc", source="fubo", name="Raccoon News; main #12"):
    return row("[play] request_id=r1 ip=203.0.113.9 source=%s channel_id=%s channel_name=%s" % (source, cid, name), "INFO")


def failed(why, cid="abc", source="fubo", name="Raccoon News", what="resolve failed"):
    return row("[play] %s request_id=r1 ip=203.0.113.9 source=%s channel_id=%s channel_name=%s: %s"
               % (what, source, cid, name, why), "ERROR")


class ReasonTests(unittest.TestCase):
    def reason(self, *lines, source="fubo", cid="abc"):
        return fclog.reason(list(lines), source, cid)

    def test_the_reason_after_the_newest_request(self):
        self.assertEqual(self.reason(asked(), failed("no stream URL returned")), "resolve failed: no stream URL returned")
        self.assertEqual(self.reason(asked(), row("[play] channel confirmed dead ip=::1 source=fubo channel_id=abc "
                                                  "channel_name=Raccoon News: gone", "ERROR")), "channel confirmed dead: gone")
        self.assertEqual(self.reason(asked(), row("[play] TVE authorization unavailable request_id=- source=fubo "
                                                  "channel_id=abc: sign in again")), "TVE authorization unavailable: sign in again")
        self.assertEqual(self.reason(asked(), failed("first"), failed("second")), "resolve failed: second")

    def test_an_older_reason_is_over(self):
        self.assertEqual(self.reason(asked(), failed("old"), asked()), "")
        self.assertEqual(self.reason(failed("no request seen")), "")
        self.assertEqual(self.reason(asked(), failed("old"), row(
            "[play] request ip=::1 source=fubo channel_id=abc channel_name=Raccoon News", "INFO")), "")

    def test_an_unknown_channel_is_a_request_and_its_reason(self):
        gone = row("[play] request ip=203.0.113.9 unknown channel fubo/abc")
        self.assertEqual(self.reason(asked(), failed("old"), gone), "unknown channel")
        self.assertEqual(self.reason(asked(), gone.replace("/abc", "/abcd")), "")

    def test_another_channel_or_source_is_ignored(self):
        self.assertEqual(self.reason(asked(), failed("x", cid="xyz")), "")
        self.assertEqual(self.reason(asked(), failed("x", source="roku")), "")
        self.assertEqual(self.reason(asked(), row("[roku-proxy] resolve failed for abc: x")), "")
        self.assertEqual(self.reason(asked(), row("[fubo] session refused")), "")            # names only the source
        self.assertEqual(self.reason(asked(), failed("mine"), asked("xyz")), "resolve failed: mine")

    def test_ids_that_start_alike(self):
        for other in ("abcd", "abc-2", "abc:2", "xabc"):
            self.assertEqual(self.reason(asked(), failed("x", cid=other)), "", other)
            self.assertEqual(self.reason(asked(), row("[fubo-proxy] resolve failed for %s: x" % other)), "", other)
            self.assertEqual(self.reason(asked(), failed("mine"), asked(other)), "resolve failed: mine", other)
        # A proxy cuts an id to 40 characters: one as long could be another channel's.
        cid = "a" * 40
        self.assertEqual(self.reason(asked(cid), row("[fubo-proxy] resolve failed for %s: x" % cid), cid=cid), "")
        self.assertEqual(self.reason(asked(cid), failed("x", cid=cid), cid=cid), "resolve failed: x")
        self.assertEqual(self.reason(asked("a.c"), failed("x", cid="abc"), cid="a.c"), "")     # not a pattern

    def test_the_proxies(self):
        for source, line, want in (
                ("fubo", "[fubo-proxy] master fetch failed for abc: timed out", "master fetch failed: timed out"),
                ("free_networks", "[free_networks proxy] resolve failed for abc: no", "resolve failed: no"),
                ("warner_tve", "[warner-tve] master for abc answered HTTP 403", "master answered HTTP 403"),
                ("tubi", "[browser-proxy] tubi resolve failed for abc: no", "resolve failed: no")):
            self.assertEqual(self.reason(asked(source=source), row(line), source=source), want)
        self.assertEqual(self.reason(asked(), row("[browser-proxy] tubi resolve failed for abc: no")), "")

    def test_a_channel_name_with_a_colon(self):
        self.assertEqual(self.reason(asked(name="CSI: Miami; main #4"), failed("timed out", name="CSI: Miami")),
                         "resolve failed: timed out")
        self.assertEqual(self.reason(asked(name="Old"), failed("x", name="New")), "resolve failed")

    def test_a_message_of_several_lines(self):
        self.assertEqual(self.reason(asked(), failed("bad answer"), "Traceback (most recent call last):\n",
                                     '  File "x.py", line 1\n', "[fubo-proxy] resolve failed for abc: inner\n", "\n"),
                         "resolve failed: bad answer")

    def test_a_background_job_is_not_the_reason(self):
        for logger in ("app.scrapers.fubo", "app.worker", "__main__"):
            self.assertEqual(self.reason(asked(), row("[fubo] guide fetch failed for abc: x", logger=logger)), "", logger)

    def test_only_warnings_and_errors(self):
        self.assertEqual(self.reason(asked(), row("[fubo-proxy] resolve failed for abc: x", "INFO")), "")

    def test_lines_that_are_not_text(self):
        self.assertEqual(self.reason(None, 5, {"a": 1}, asked(), ["x"], failed("why"), True), "resolve failed: why")
        for lines in (None, "text", {"a": 1}, 5):
            self.assertEqual(fclog.reason(lines, "fubo", "abc"), "")


class CleanTests(unittest.TestCase):
    def test_no_secret_survives(self):
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln"
        for text in (
                "at https://cdn.example.com/live/SECRET/x.m3u8?hdnts=SECRET", "at https://SECRET:pw@cdn.example.com/x",
                "at http://192.168.1.60:5523/SECRET", "with url: /play/SECRET/x", "see cdn.example.com/a/SECRET.ts",
                "see //cdn.example.com/SECRET", "u=https%3A%2F%2Fcdn.example.com%2FSECRET", "index.m3u8?x=SECRET",
                "token=SECRET", "access_token: SECRET", '"refreshToken": "SECRET x"', "apikey = SECRET", "x-api-key: SECRET",
                "password=my SECRET", "passwd: SECRET", "Cookie: a=1; b=SECRET", "Set-Cookie: SECRET",
                "Authorization: Basic SECRET", "sent Bearer SECRET", "Proxy-Authorization: Digest a, b=SECRET",
                "logged in as SECRET", "signed in as Raccoon SECRET", "user SECRET not found", "username 'SECRET one'", "account=SECRET", "login: SECRET",
                "email SECRET@example.com", "SECRET.b+c@example.com failed", "deviceId=SECRET", "session_id='SECRET'",
                "body=SECRET", "code=1 body=b'SECRET'", "HTTP 403: SECRET", "failed (401): SECRET", "HTTP Error 500: SECRET",
                "status=502 SECRET", 'got {"a": "SECRET"}', "got <html>SECRET", 'got ["SECRET"]',
                "HTTPSConnectionPool(host='SECRET', port=443): Max retries exceeded with url: /SECRET (Caused by X('SECRET'))",
                "to\u200bken=SECRET", "pass\x00word=SECRET", "tok\x1b[31men=SECRET", "Bearer\u00a0SECRET", "Bearer\nSECRET",
                "http://nas:8080/SECRET", "http://SECRET.lan/x", "http://SECRET.local", "SECRET.local refused", "SECRET:8080 refused",
                "https://SECRET1234567890.example.com/", "for url: https://cdn.example.com/a'b/SECRET/x.m3u8",
                'at https://cdn.example.com/a"b?x=SECRET', "at /a'b/SECRET", "x'y?z=SECRET", "hls/bob/SECRET/1.ts", "hls/SECRET1.ts",
                "pw=SECRET", "passcode: SECRET", "activation code: SECRET", "otp=SECRET", "hdnts=SECRET", "anything=SECRET",
                "anything='a SECRET'", "username: John SECRET", "login=John SECRET", "password SECRET refused",
                "account SECRET refused", "code SECRET1", "token SECRET1", "token='abc,SECRET'", "token=abc,SECRET"):
            self.assertNotIn("SECRET", fclog.clean("failed " + text), text)
        for secret in ("203.0.113.9", "192.168.1.60", "2001:db8::1", "2001:db8:0:0:1:2:3:4", "fe80::1%en0", "::ffff:10.0.0.1",
                       jwt, "a1b2c3d4e5f6a7b8", "1234567890", "9f8b7c6d-1a2b-4c3d-8e9f-001122334455"):
            for text in ("ip=%s", "from %s.", "(%s)", "[%s]:80", "x %s", '"%s"', "http://[%s]/", "https://%s/a", "a/%s"):
                self.assertNotIn(secret, fclog.clean(text % secret), text % secret)
        self.assertNotIn("10.0.0.1", fclog.clean("x ::ffff:10.0.0.1"))

    def test_a_configured_login_is_masked(self):
        with mock.patch.object(hubmod, "_SECRETS", ["raccoonlogin"]):
            self.assertNotIn("raccoonlogin", fclog.clean("refused raccoonlogin today"))

    def test_what_is_useful_stays(self):
        for text, want in (
                ("403 Client Error: Forbidden for url: https://raccoon:x@cdn.example.com:8443/a?b=c",
                 "403 Client Error: Forbidden for url: https://cdn.example.com"),
                ("Discovery login returned HTTP 403: {}", "Discovery login returned HTTP 403"),
                ("[roku] channel not found (HTTP 404): abc", "[roku] channel not found (HTTP 404)"),
                ("HTTPSConnectionPool(host='x', port=443): Read timed out. (read timeout=10)", "Read timed out"),
                ("a:HTTPConnectionPool(host='x'): Max retries (Caused by NewConnectionError('y'))", "a:NewConnectionError"),
                ("TV provider sign-in expired; sign in again", "TV provider sign-in expired; sign in again"),
                ("username and password are required", "username and password are required"),
                ("Request failed with status code 403", "Request failed with status code 403"),
                ("no audio and/or video", "no audio and/or video"),
                ("two\nlines\tand  spaces", "two lines and spaces")):
            self.assertEqual(fclog.clean(text), want)
        self.assertEqual(fclog.clean("body=x"), "")

    def test_one_short_line(self):
        text = fclog.clean("word " * 500)
        self.assertLessEqual(len(text), 200)
        self.assertTrue(text.endswith("…"))
        for n in range(960, 1010):     # a token across the end of what is read, brought near by a long address before it
            text = "https://cdn.example.com/" + "a" * (n - 24) + " eyJSECRETaaaaaaaaaaaaaaaaaaaa"
            self.assertNotIn("eyJ", fclog.clean(text), n)
            self.assertNotIn("SEC", fclog.clean(text), n)

    def test_hostile_lines_are_quick(self):
        for text in ("?" * 5000, "a." * 5000, "a:" * 5000, "a-" * 5000, "/" * 5000, "token" * 2000, "1." * 5000, "=" * 5000,
                     "a/" * 5000, "HTTPConnectionPool(" * 500, "https://" * 900, "'" * 5000, "@" * 5000, "a1_" * 3000, "%a" * 3000):
            began = time.monotonic()
            fclog.clean(text)
            fclog.reason([asked(), failed(text), row("[fubo-proxy] " + "a " * 5000), row("[play] " + text)], "fubo", "abc")
            self.assertLess(time.monotonic() - began, 1.0, text[:20])


class AskTests(FcCase):
    """fastchannels.failure_reason against a fake FastChannels."""

    def setUp(self):
        super().setUp()
        fastchannels.save_state("p9", {"resolved": {"7": {"play_url": "/play/fubo/a.b.m3u8", "xmltv_id": "fubo.a.b"}}})

    def serve(self, lines, status=200):
        self.fake.set("/api/logs", (status, JSON, json.dumps({"lines": lines}).encode()))

    def ask(self, fc_id="7"):
        return fastchannels.failure_reason(self.provider, fc_id)

    def test_one_request_gives_the_reason(self):
        self.serve([asked("a.b"), failed("no", cid="a.b")])
        self.assertEqual(self.ask(), "resolve failed: no")
        self.assertEqual([(r["key"], r["query"]) for r in self.fake.requests], [("/api/logs", {"n": "1000"})])

    def test_no_route_or_no_sense_shows_nothing_and_is_not_asked_again(self):
        self.assertEqual(self.ask(), "")                                   # 404
        self.fake.set("/api/logs", (503, {}, b""))
        self.assertEqual(self.ask(), "")
        self.fake.set("/api/logs", (302, {"Location": self.fake.url + "/login"}, b""))
        self.assertEqual(self.ask(), "")
        for body in (b"[]", b'{"lines": 5}', b"null"):
            self.fake.set("/api/logs", (200, JSON, body))
            self.assertEqual(self.ask(), "")
        self.fake.set("/api/logs", (200, {}, b"<html>"))
        with self.assertRaises(ValueError):
            self.ask()
        self.assertEqual({r["key"] for r in self.fake.requests}, {"/api/logs"})
        self.assertEqual(len(self.fake.requests), 7)

    def test_a_huge_or_slow_answer_is_given_up(self):
        self.serve([asked("a.b"), failed("no", cid="a.b"), "x" * (fastchannels.LOG_LIMIT + 1)])
        with self.assertRaises(fastchannels.ProviderError):
            self.ask()
        self.fake.delays["/api/logs"] = 1.5
        began = time.monotonic()
        with mock.patch.object(fastchannels, "LOG_DEADLINE", 0.2), self.assertRaises(fastchannels.ProviderError):
            self.ask()
        self.assertLess(time.monotonic() - began, 1.2)

    def test_a_channel_not_resolved_or_at_a_bridge_is_not_asked_for(self):
        self.serve([asked("a.b"), failed("no", cid="a.b")])
        self.assertEqual(self.ask("8"), "")
        with mock.patch.object(fastchannels, "bridged", return_value={"7": "http://127.0.0.1/7"}):
            self.assertEqual(self.ask(), "")
        self.assertEqual(self.fake.requests, [])


class TimelineTests(unittest.TestCase):
    """The hub: when it asks, how often, and that nothing waits for the answer."""

    def setUp(self):
        fc = {"id": "p9", "name": "FC", "type": "fastchannels", "server": "http://127.0.0.1:9", "format": "hls",
              "lines": [{"id": "l1", "max_streams": 0}]}
        other = dict(fc, id="p1", type="xtream")
        self.hub, _ = make(config([fc, other], [channel(1, [("p9", "7"), ("p9", "8"), ("p1", "9")])]))
        self.session = self.hub.open("uuid-1", "ip", "ua")
        self.hub.backup_urls(1)
        self.addCleanup(self.session.close)

    def ref(self, sid, pid="p9"):
        return next(r for r, hit in self.hub._refs.items() if (hit[0], hit[2]) == (pid, sid))

    def fail(self, sid, pid="p9", text="stream 1 of 3 failed; not using it again for 60s"):
        self.session._watch("[hlsloop stream] %s [ref %s]" % (text, self.ref(sid, pid)))

    def said(self):
        return [e["text"] for e in self.session.events if e["text"].startswith("FastChannels: ")]

    def idle(self):
        return wait_for(lambda: not self.hub._fc_asking)

    def test_a_failure_puts_the_reason_on_the_timeline(self):
        with mock.patch.object(fastchannels, "failure_reason", return_value="channel confirmed dead") as ask:
            self.fail("7")
            self.assertTrue(wait_for(self.said))
            self.assertEqual(self.said(), ["FastChannels: channel confirmed dead"])
            self.assertEqual(ask.call_args.args[1], "7")
            self.idle()
            self.fail("8", text="backup stream 2 of 3 is not answering; not trying it again for 60s")
            self.assertTrue(wait_for(lambda: ask.call_count == 2))
            self.assertEqual(ask.call_args.args[1], "8")
            self.idle()
            self.fail("9", "p1")                                     # another provider's stream
            self.session._watch("[hlsloop stream] playlist error (HTTP 503); retry 1 in 1s")
            self.assertEqual(ask.call_count, 2)

    def test_a_channel_without_a_backup(self):
        with mock.patch.object(fastchannels, "failure_reason", return_value="no") as ask:
            self.session._watch("[hlsloop stream] feed unreachable for 9s; no backup stream on this channel, so staying on "
                                "this feed")
            self.assertTrue(wait_for(self.said))
            self.assertEqual(ask.call_args.args[1], "7")

    def test_once_a_minute_for_a_stream_and_one_at_a_time_for_a_provider(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        with mock.patch.object(fastchannels, "failure_reason", side_effect=lambda *a: gate.wait(5) and "x") as ask:
            began = time.monotonic()
            self.fail("7")
            self.fail("8")
            self.fail("7")
            self.assertLess(time.monotonic() - began, 1.0)           # the engine's log thread does not wait for the answer
            self.assertTrue(wait_for(lambda: ask.call_count == 1))
            gate.set()
            self.assertTrue(self.idle())
            self.fail("7")
            self.assertEqual(ask.call_count, 1)
            self.fail("8")                                           # not read while busy, so its minute is not used up
            self.assertTrue(wait_for(lambda: ask.call_count == 2) and self.idle())
            self.hub._fc_asked[("p9", "7")] -= hubmod.FC_REASON_EVERY
            self.fail("7")
            self.assertTrue(wait_for(lambda: ask.call_count == 3) and self.idle())

    def test_a_failed_read_is_silent_and_charges_nothing(self):
        self.hub.health = mock.Mock()
        for answer in ({"side_effect": OSError("http://127.0.0.1/SECRET")}, {"return_value": ""}):
            self.hub._fc_asked.clear()
            with mock.patch.object(fastchannels, "failure_reason", **answer), self.assertLogs("coax.hub", "DEBUG") as logs:
                self.hub._ask_fastchannels(self.session, ("p9", "7"))
                self.assertTrue(self.idle())
                hubmod.log.debug("end")
            self.assertNotIn("SECRET", str(logs.output))
            self.assertFalse([r for r in logs.records if r.levelname != "DEBUG"])
        self.assertEqual((self.said(), self.hub._bad, self.hub.health.mock_calls), ([], {}, []))

    def test_an_answer_after_the_end_of_the_session_is_dropped(self):
        def close(*a):
            self.session.close()
            return "late"
        with mock.patch.object(fastchannels, "failure_reason", side_effect=close):
            self.fail("7")
            self.assertTrue(self.idle())
        self.assertEqual(self.said(), [])


class WarningTests(FcCase):
    """What the catalog read keeps: a source's last error, a channel's missed checks."""

    def test_catalog_keeps_both(self):
        channels = [{"id": i, "name": "Ch %d" % i, "source_name": "roku", "is_active": True, "review_state": "approved",
                     "stream_type": "hls", "missed_scrapes": missed} for i, missed in enumerate((0, 3, None, "4", True, -1))]
        self.fake.set("/api/channels", (200, JSON, json.dumps({"channels": channels, "pages": 1}).encode()))
        self.fake.set("/api/sources", (200, JSON, json.dumps([
            {"name": "roku", "display_name": "Roku", "is_enabled": True, "last_error": "HTTP 403: SECRET\nmore"},
            {"name": "off", "display_name": "Off", "is_enabled": False, "last_error": "old"},
            {"name": "ok", "display_name": "Ok", "is_enabled": True, "last_error": None},
            {"name": "odd", "display_name": "Odd", "last_error": {"a": 1}}]).encode()))
        from app.providers import catalog
        catalog.refresh(self.provider)
        saved = catalog.load("p9")
        self.assertEqual(saved["source_errors"], {"Roku": "HTTP 403"})
        self.assertEqual({s["stream_id"]: s["fc_missed"] for s in saved["streams"] if "fc_missed" in s}, {"1": 3})
        self.assertEqual({s["fc_state"] for s in saved["streams"]}, {""})      # it still plays


class WarningViewTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        _, data, _ = self.request("POST", "/api/providers", {"name": "FC", "type": "fastchannels", "server": "http://fc.local:5523"})
        self.pid = data["id"]
        stub = self.stubs["app.providers.catalog"]
        refresh, stub.refresh = stub.refresh, lambda provider, get_config=None: refresh(provider)
        stub.next_catalog = {
            "groups": ["Roku", "Plex"], "source_errors": {"Roku": "HTTP 403", "Plex": "HTTP 500"},
            "streams": [{"stream_id": "1", "name": "A", "group": "Roku", "fc_state": "", "fc_missed": 3},
                        {"stream_id": "2", "name": "B", "group": "Roku", "fc_state": "inactive", "fc_missed": 3},
                        {"stream_id": "3", "name": "C", "group": "Plex", "fc_state": ""}]}
        self.request("POST", "/api/providers/%s/refresh?wait=1" % self.pid)

    def errors(self):
        return self.request("GET", "/api/providers/%s" % self.pid)[1].get("source_errors")

    def refs(self):
        return self.request("GET", "/api/channels/%s" % self.cid)[1]["streams"]

    def add(self, *ids):
        status, data, _ = self.request("POST", "/api/channels", {"name": "Raccoon", "streams": [
            {"provider": self.pid, "stream_id": i} for i in ids]})
        self.assertEqual(status, 200, data)
        self.cid = data["id"]

    def test_only_for_what_a_channel_plays_from(self):
        self.assertFalse(self.errors())
        self.add("1", "2")
        self.assertEqual(self.errors(), {"Roku": "HTTP 403"})
        self.assertEqual([r.get("fc_missed") for r in self.refs()], [3, None])     # the second says why it does not play
        # A save of what the page was given keeps neither note in the config.
        self.request("PUT", "/api/channels/%s" % self.cid, {"streams": self.refs()})
        self.assertNotIn("fc_missed", json.dumps(self.app.store.get()["channels"]))
        self.request("PUT", "/api/channels/%s" % self.cid, {"streams": [
            {"provider": self.pid, "stream_id": "1", "disabled": True}, {"provider": self.pid, "stream_id": "3"}]})
        self.assertEqual(self.errors(), {"Plex": "HTTP 500"})
        self.assertNotIn("fc_missed", self.refs()[0])

    def test_nothing_new_while_the_channel_or_the_provider_is_off(self):
        self.add("1", "2")
        self.request("PUT", "/api/channels/%s" % self.cid, {"enabled": False})
        self.assertFalse(self.errors())
        self.assertNotIn("fc_missed", self.refs()[0])
        self.request("PUT", "/api/channels/%s" % self.cid, {"enabled": True})
        self.assertEqual(self.refs()[0]["fc_missed"], 3)
        self.app.store.update(lambda c: c["providers"][0].update(enabled=False))
        self.assertFalse(self.errors())
        self.assertNotIn("fc_missed", self.refs()[0])


if __name__ == "__main__":
    unittest.main()
