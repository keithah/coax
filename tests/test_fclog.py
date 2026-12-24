"""FastChannels' own reason for a failed channel: which log line counts, and which sentence it becomes."""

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


def asked(cid="abc", source="fubo", name="Raccoon News; main #12", by="r1"):
    return row("[play] request_id=%s ip=203.0.113.9 source=%s channel_id=%s channel_name=%s"
               % (by, source, cid, name), "INFO")


def failed(why, cid="abc", source="fubo", name="Raccoon News", what="resolve failed", by="r1"):
    return row("[play] %s request_id=%s ip=203.0.113.9 source=%s channel_id=%s channel_name=%s: %s"
               % (what, by, source, cid, name, why), "ERROR")


GONE = "FastChannels says this channel is gone at its source."
PLAN = "FastChannels says your account or plan does not include this."
SIGNED_OUT = "FastChannels is not signed in to the source, or its sign-in has expired."
OFF_AIR = "FastChannels says this channel is not on the air right now."
REGION = "FastChannels says the source blocks this in your region."
WAIT = "FastChannels has asked the source too often and has to wait a while."
NO_ANSWER = "FastChannels could not reach the source, or got no answer in time."
TV_SIGN_IN = "FastChannels could not confirm your TV provider sign-in."
MAY_NOT = "FastChannels says your account may not play this right now."


def http(status):
    return "FastChannels got HTTP %d from the source." % status


# What FastChannels says -> what coax says, for a stream.
STREAM = (
    ("ESPN event has ended", "FastChannels says this event is over."),
    ("MLB: this game's stream isn't up yet (it starts about 30 minutes before first pitch)", OFF_AIR),
    ("Paramount+: this game hasn't started yet", OFF_AIR),
    ("beIN: the stream config had no HLS URL (off air, or not started yet)", OFF_AIR),
    ("Hulu + Live TV: this channel is off the air right now", OFF_AIR),
    ("MLB: MLB Network has no live feed right now", OFF_AIR),
    ("B1G+: this account is already streaming on another device", "FastChannels says too many streams run on this account."),
    ("[spectrum] channel 5: account at its concurrent stream session limit — not a dead session, sessions should free up "
     "shortly.", "FastChannels says too many streams run on this account."),
    ("NCAA: stream is DRM-protected", "FastChannels cannot play this stream's DRM protection."),
    ("Fubo channel 5 uses WURL proprietary DRM — not supported", "FastChannels cannot play this stream's DRM protection."),
    ("[roku] channel not found (HTTP 404): 5", GONE),
    ("[plex] channel not playable (HTTP 403): 5", GONE),
    ("NSN: broadcast not found", GONE),
)
# The same for a stream or a source's last error.
ANY = (
    ("Hulu + Live TV: this channel is outside the home location set on the source (Hulu: Roaming Geo).", REGION),
    ("RSN: X won't play Y for this subscription from here (contentGeoRestricted, device ZIP 00000).", REGION),
    ("[localnow] Local Now is US-only and this server's IP appears to be outside the US", REGION),
    ("FOX One: not entitled for asset 5: Session expired, the request timed out", PLAN),
    ("Fubo channel 5 not in subscription: 403", PLAN),
    ("Discovery denied playback entitlement HTTP 403: no", PLAN),
    ("Paramount+: this channel isn't available to this account", PLAN),
    ("Paramount+: your plan doesn't include this local CBS stream", PLAN),
    ("ESPN: this event needs an ESPN+ account; a TV-provider sign-in doesn't include it", PLAN),
    ("REELZ: signed in, but this REELZ+ account has no access to the live channel.", PLAN),
    ("RSN: no X subscription found on the account a@example.com for Y (Z). Sign in with the email your subscription is "
     "under", PLAN),
    ("SundanceTV: Sundance is rate-limiting sign-in renewals; try again in a few minutes.", WAIT),
    ("Roku rate-limited (403) — cooldown active, ~9 min remaining. Previous channel data kept.", WAIT),
    ("MLB: sign in on the Sources page.", SIGNED_OUT),
    ("ESPN is not signed in — use the Sources page to sign in.", SIGNED_OUT),
    ("DirecTV Stream: session expired (401) — will re-authenticate next run", SIGNED_OUT),
    ("DirecTV Stream: session token expired — refreshing in the background", SIGNED_OUT),
    ("Adobe authorize: session has expired (pendingLogout) — authn_token needs re-pairing.", SIGNED_OUT),
    ("[philo] no session; keeping previous channel data", SIGNED_OUT),
    ("[plex] cannot resolve — playback auth failed", SIGNED_OUT),
    ("Frndly TV requires a username and password — configure credentials in Sources", SIGNED_OUT),
    ("Fubo TV: username and password are required", SIGNED_OUT),
    ("403 Client Error: Forbidden for url: https://cdn.example.com/a", http(403)),
    ("Paramount+ sign-in returned HTTP 500: the request timed out", http(500)),
    ("upstream returned 451 for X", http(451)),
    ("[philo] op failed (404)", http(404)),
    ("HTTPSConnectionPool(host='cdn.example.com', port=443): Read timed out. (read timeout=10)", NO_ANSWER),
    ("HTTPSConnectionPool(host='a', port=443): Max retries exceeded with url: /a (Caused by X('y'))", NO_ANSWER),
    ("ConnectTimeout", NO_ANSWER),
    ("Failed to perform, curl: (6) Could not resolve host: cdn.example.com", NO_ANSWER),
    ("Failed to perform, curl: (7) Failed to connect to cdn.example.com port 443", NO_ANSWER),
    ("Could not reach Philo sign-in: x", NO_ANSWER),
    ("Network unavailable: DNS resolution failed. FastChannels will retry automatically.", NO_ANSWER),
    ("[roku] channels phase timed out after 300s", NO_ANSWER),
)
# Words and numbers that only look like a cause.
NEITHER = ("Philo sign-in is unavailable right now (no init URL).", "no stream URL returned for port=443", "asset 450",
           "Channel refresh returned 412 channels where 900 were expected.", "HTTP 200", "HTTP 600", "HTTP 4031",
           "HTTP \u0664\u0660\u0663", "timeout", "[spectrum] timed out waiting for stream session lock", 'x {"a": "HTTP 403"}',
           "<html>session expired", "{}")
WHATS = (("resolve failed", fclog.UNPLAYED), ("channel confirmed dead", GONE), ("channel not authorized", MAY_NOT),
         ("TVE authorization unavailable", TV_SIGN_IN), ("something new", fclog.UNPLAYED))
HOSTILE = ("https://bob:SECRET@SECRET.example.com/SECRET?token=SECRET", "token=SECRET", "Bearer SECRET", "SECRET@example.com",
           '{"a": "SECRET"}', "<b>SECRET</b>", "203.0.113.9 SECRET", "{0} {SECRET} %s", "\x1b[31mSECRET\x00", "SECRET " * 500)


class ReasonTests(unittest.TestCase):
    def reason(self, *lines, source="fubo", cid="abc"):
        return fclog.reason(list(lines), source, cid)

    def test_a_name_that_ends_like_the_playlist_numbers(self):
        for numbers in ("", "; main #12, Kids #3"):
            lines = asked(name="News; Channel #1" + numbers), failed("HTTP 403", name="News; Channel #1")
            self.assertEqual(self.reason(*lines), http(403))

    def test_a_source_with_a_hyphen_in_its_name(self):
        said = row("[lg-channels-proxy] resolve failed for abc: HTTP 403", "WARNING")
        self.assertEqual(self.reason(asked(source="lg-channels"), said, source="lg-channels"), http(403))

    def test_a_cause_of_the_table(self):
        for why, want in STREAM + ANY:
            self.assertEqual(self.reason(asked(), failed(why)), want, why)
            # The detail counts more than what FastChannels calls the failure.
            self.assertEqual(self.reason(asked(), failed(why, what="channel confirmed dead")), want, why)

    def test_a_failure_without_a_known_cause(self):
        for what, want in WHATS:
            for why in NEITHER + ("",):
                self.assertEqual(self.reason(asked(), failed(why, what=what)), want, why)
        self.assertEqual(self.reason(asked(), failed(
            "MLB: this stream isn't playable on this account (no access, blacked out, or not live)",
            what="channel not authorized")), MAY_NOT)

    def test_a_sources_last_error(self):
        for text, want in ANY:
            self.assertEqual(fclog.source_error(text), want, text)
        for text in NEITHER + ("ESPN event has ended",):
            self.assertEqual(fclog.source_error(text), fclog.UNREAD, text)
        for text in (None, "", " \n", {"a": 1}, 5):
            self.assertEqual(fclog.source_error(text), "")

    def test_only_fixed_sentences_come_out(self):
        rows = [sentence for _, sentence in fclog._STREAM + fclog._ANY] + list(fclog._WHAT.values())
        fixed = {fclog.UNPLAYED, fclog.UNREAD}.union(*({r.format(n) for n in range(400, 600)} for r in rows))
        seen = set()
        for bad in HOSTILE:
            for why in [w for w, _ in STREAM + ANY] + list(NEITHER):
                for text in ("%s %s" % (why, bad), "%s %s" % (bad, why), "%s: %s" % (bad, bad)):
                    for what, _ in WHATS:
                        seen.add(self.reason(asked(), failed(text, what=what)))
                    seen.add(self.reason(asked(), row("[fubo-proxy] resolve failed for abc: " + text)))
                    seen.add(fclog.source_error(text))
        self.assertLessEqual(seen, fixed)
        self.assertGreater(len(seen), 15)
        self.assertNotIn("SECRET", str(fixed))

    def test_a_title_or_an_id_is_no_cause(self):
        for name in ("Session Expired", "Not Found: HTTP 404", "Connection Reset; the Show", "What Has Ended"):
            asking = asked(name=name + "; main #12, Kids #403")
            self.assertEqual(self.reason(asking, failed("no luck", name=name)), fclog.UNPLAYED, name)
            self.assertEqual(self.reason(asking, failed("no luck with %s today" % name, name=name)), fclog.UNPLAYED, name)
            self.assertEqual(self.reason(asking, failed("timed out", name=name)), NO_ANSWER, name)
            self.assertEqual(self.reason(asked(name=name), failed("HTTP 502", name=name)), http(502), name)
            self.assertEqual(self.reason(asking, failed("no luck", name="A new name: " + name)), fclog.UNPLAYED, name)
        self.assertEqual(self.reason(asked(name="CBS"), failed("Paramount+: no local CBS stream right now", name="CBS")), OFF_AIR)
        self.assertEqual(self.reason(asked("not signed in"), row("[fubo-proxy] resolve failed for not signed in: not signed in")),
                         "")
        self.assertEqual(self.reason(asked("has ended"), failed("no has ended", cid="has ended"), cid="has ended"), fclog.UNPLAYED)

    def test_the_newest_request_counts(self):
        self.assertEqual(self.reason(asked(), failed("HTTP 500"), failed("HTTP 502")), http(502))
        self.assertEqual(self.reason(asked(), failed("HTTP 500"), asked()), "")
        self.assertEqual(self.reason(failed("no request seen")), "")
        self.assertEqual(self.reason(asked(), failed("old"), row(
            "[play] request ip=::1 source=fubo channel_id=abc channel_name=Raccoon News", "INFO")), "")

    def test_a_late_failure_of_an_older_request(self):
        self.assertEqual(self.reason(asked(), asked(by="r2"), failed("Not signed in")), "")
        self.assertEqual(self.reason(asked(), asked(by="r2"), failed("HTTP 403", by="r2"), failed("Not signed in")), http(403))
        no_id = row("[play] request ip=::1 source=fubo channel_id=abc channel_name=Raccoon News", "INFO")
        self.assertEqual(self.reason(asked(), no_id, failed("Not signed in")), "")
        # Not every request is logged: one that was not seen is no older one.
        self.assertEqual(self.reason(asked(), failed("HTTP 403", by="r2")), http(403))
        no_id = row("[play] resolve failed source=fubo channel_id=abc channel_name=Raccoon News: HTTP 403")
        self.assertEqual(self.reason(asked(), no_id), http(403))

    def test_an_id_that_looks_like_a_status(self):
        self.assertEqual(self.reason(asked("403"), failed("HTTP 403", "403"), cid="403"), http(403))

    def test_the_other_shapes_of_a_line(self):
        self.assertEqual(self.reason(asked(), row("[play] channel confirmed dead ip=::1 source=fubo channel_id=abc "
                                                  "channel_name=Raccoon News: x", "ERROR")), GONE)
        self.assertEqual(self.reason(asked(), row("[play] TVE authorization unavailable request_id=- source=fubo "
                                                  "channel_id=abc: HTTP 502")), http(502))
        bridge = row("[play] fubo/abc is Widevine and no bridge is set up")
        self.assertEqual(self.reason(asked(), bridge), "FastChannels has no DRM bridge set up, and this stream needs one.")
        self.assertEqual(self.reason(asked(), bridge.replace("/abc", "/abcd")), "")

    def test_an_unknown_channel_is_a_request_and_its_reason(self):
        gone = row("[play] request ip=203.0.113.9 unknown channel fubo/abc")
        self.assertEqual(self.reason(asked(), failed("old"), gone), "FastChannels does not have this channel any more.")
        self.assertEqual(self.reason(asked(), gone.replace("/abc", "/abcd")), "")

    def test_another_channel_or_source_is_ignored(self):
        self.assertEqual(self.reason(asked(), failed("x", cid="xyz")), "")
        self.assertEqual(self.reason(asked(), failed("x", source="roku")), "")
        self.assertEqual(self.reason(asked(), row("[roku-proxy] resolve failed for abc: x")), "")
        self.assertEqual(self.reason(asked(), row("[fubo] session refused")), "")            # names only the source
        self.assertEqual(self.reason(asked(), failed("mine"), asked("xyz")), fclog.UNPLAYED)

    def test_ids_that_start_alike(self):
        for other in ("abcd", "abc-2", "abc:2", "xabc"):
            self.assertEqual(self.reason(asked(), failed("x", cid=other)), "", other)
            self.assertEqual(self.reason(asked(), row("[fubo-proxy] resolve failed for %s: x" % other)), "", other)
            self.assertEqual(self.reason(asked(), failed("mine"), asked(other)), fclog.UNPLAYED, other)
        # A proxy cuts an id to 40 characters: one as long could be another channel's.
        cid = "a" * 40
        self.assertEqual(self.reason(asked(cid), row("[fubo-proxy] resolve failed for %s: x" % cid), cid=cid), "")
        self.assertEqual(self.reason(asked(cid), failed("x", cid=cid), cid=cid), fclog.UNPLAYED)
        self.assertEqual(self.reason(asked("a.c"), failed("x", cid="abc"), cid="a.c"), "")     # not a pattern

    def test_the_proxies(self):
        for source, line, want in (
                ("fubo", "[fubo-proxy] master fetch failed for abc: timed out", NO_ANSWER),
                ("fubo", "[fubo-proxy] channel confirmed dead for abc: x", GONE),
                ("free_networks", "[free_networks proxy] resolve failed for abc: no", fclog.UNPLAYED),
                ("warner_tve", "[warner-tve] master for abc answered HTTP 403", http(403)),
                ("tubi", "[browser-proxy] tubi resolve failed for abc: no", fclog.UNPLAYED)):
            self.assertEqual(self.reason(asked(source=source), row(line), source=source), want)
        self.assertEqual(self.reason(asked(), row("[browser-proxy] tubi resolve failed for abc: no")), "")

    def test_a_segment_or_a_key_is_no_reason(self):
        for text in ("segment fetch failed for abc: ReadTimeout", "segment for abc answered HTTP 502", "key fetch failed for abc: x",
                     "segment stream interrupted for abc: x", "key for abc answered HTTP 403 (12 bytes)",
                     "key token unavailable for abc: x", "key fetch for abc answered HTTP 403"):
            line = row("[warner-tve] " + text)
            self.assertEqual(self.reason(asked(source="warner_tve"), line, source="warner_tve"), "", text)
            self.assertEqual(self.reason(asked(source="warner_tve"), failed("HTTP 500", source="warner_tve"), line,
                                         source="warner_tve"), http(500), text)

    def test_a_message_of_several_lines(self):
        self.assertEqual(self.reason(asked(), failed("bad answer"), "Traceback (most recent call last):\n",
                                     '  File "x.py", line 1\n', "[fubo-proxy] resolve failed for abc: HTTP 500\n", "\n"),
                         fclog.UNPLAYED)

    def test_a_background_job_is_not_the_reason(self):
        for logger in ("app.scrapers.fubo", "app.worker", "__main__"):
            self.assertEqual(self.reason(asked(), row("[fubo] guide fetch failed for abc: x", logger=logger)), "", logger)

    def test_only_warnings_and_errors(self):
        self.assertEqual(self.reason(asked(), row("[fubo-proxy] resolve failed for abc: x", "INFO")), "")

    def test_lines_that_are_not_text(self):
        self.assertEqual(self.reason(None, 5, {"a": 1}, asked(), ["x"], failed("why"), True), fclog.UNPLAYED)
        for lines in (None, "text", {"a": 1}, 5):
            self.assertEqual(fclog.reason(lines, "fubo", "abc"), "")

    def test_hostile_lines_are_quick(self):
        for text in ("? " * 5000, "a " * 9000, "[" * 9000, "no " * 5000, "; #" * 5000, "HTTP " * 3000, "abc" * 5000):
            began = time.monotonic()
            fclog.source_error(text)
            self.reason(asked(name=text), failed(text), row("[fubo-proxy] " + text), row("[play] " + text))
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
        self.assertEqual(self.ask(), fclog.UNPLAYED)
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

    def stream_fails(self, sid, pid="p9", text="stream 1 of 3 failed; not using it again for 60s"):
        self.session._watch("[hlsloop stream] %s [ref %s]" % (text, self.ref(sid, pid)))

    def said(self):
        return [e["text"] for e in self.session.events if ": FastChannels " in e["text"]]

    def idle(self):
        return wait_for(lambda: not self.hub._fc_asking)

    def test_a_failure_puts_the_reason_on_the_timeline(self):
        with mock.patch.object(fastchannels, "failure_reason", return_value=GONE) as ask:
            self.stream_fails("7")
            self.assertTrue(wait_for(self.said))
            self.assertEqual(self.said(), ["Stream 7: " + GONE])
            self.assertEqual(ask.call_args.args[1], "7")
            self.idle()
            self.stream_fails("8", text="backup stream 2 of 3 is not answering; not trying it again for 60s")
            self.assertTrue(wait_for(lambda: ask.call_count == 2))
            self.assertEqual(ask.call_args.args[1], "8")
            self.idle()
            self.stream_fails("9", "p1")                                     # another provider's stream
            self.session._watch("[hlsloop stream] playlist error (HTTP 503); retry 1 in 1s")
            self.assertEqual(ask.call_count, 2)

    def test_a_stream_that_stays_down_is_explained_once_an_hour(self):
        def again():
            self.hub._fc_asked.clear()
            self.stream_fails("7")
            return self.idle()
        with mock.patch.object(fastchannels, "failure_reason", return_value=GONE) as ask:
            self.assertTrue(again() and again())
            self.assertEqual((ask.call_count, len(self.said())), (2, 1))
            ask.return_value = PLAN                                  # another reason is news
            self.assertTrue(again())
            self.assertEqual(len(self.said()), 2)
            for event in self.session.events:
                event["t"] -= 3600
            self.assertTrue(again())
            self.assertEqual(len(self.said()), 3)

    def test_a_channel_without_a_backup(self):
        with mock.patch.object(fastchannels, "failure_reason", return_value=GONE) as ask:
            self.session._watch("[hlsloop stream] feed unreachable for 9s; no backup stream on this channel, so staying on "
                                "this feed")
            self.assertTrue(wait_for(self.said))
            self.assertEqual(ask.call_args.args[1], "7")

    def test_the_failed_stream_is_asked_about_when_the_switch_is_quicker(self):
        def switched(session, charge=False):
            session.cur_key = ("p1", "9")
        with mock.patch.object(fastchannels, "failure_reason", return_value=GONE) as ask, \
                mock.patch.object(self.hub, "_engine_stuck", side_effect=switched):
            self.session._watch("[hlsloop stream] feed unreachable for 9s; no backup stream on this channel, so staying on "
                                "this feed")
            self.assertTrue(wait_for(self.said))
            self.assertEqual(ask.call_args.args[1], "7")

    def test_once_a_minute_for_a_stream_and_one_at_a_time_for_a_provider(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        with mock.patch.object(fastchannels, "failure_reason", side_effect=lambda *a: gate.wait(5) and "x") as ask:
            began = time.monotonic()
            self.stream_fails("7")
            self.stream_fails("8")
            self.stream_fails("7")
            self.assertLess(time.monotonic() - began, 1.0)           # the engine's log thread does not wait for the answer
            self.assertTrue(wait_for(lambda: ask.call_count == 1))
            gate.set()
            self.assertTrue(self.idle())
            self.stream_fails("7")
            self.assertEqual(ask.call_count, 1)
            self.stream_fails("8")                                           # not read while busy, so its minute is not used up
            self.assertTrue(wait_for(lambda: ask.call_count == 2) and self.idle())
            self.hub._fc_asked[("p9", "7")] -= hubmod.FC_REASON_EVERY
            self.stream_fails("7")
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
            return GONE
        with mock.patch.object(fastchannels, "failure_reason", side_effect=close):
            self.stream_fails("7")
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
        self.assertEqual(saved["source_errors"], {"Roku": http(403)})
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
