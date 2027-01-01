"""HTTP tests for the watch endpoints: a stub hub, a stub Guide browser and a stub pipe (no ffmpeg, no network)."""

import http.client
import json
import os as _os

_os.environ.setdefault("COAX_SKIP_URL_CHECK", "1")
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import unittest.mock

from app import hub as hubmod
from app import watch as watchmod
from tests.test_server_api import ApiTestCase

TS = b"G" + b"\x00" * 187


class StubWatchSession:
    """Like hub.WatchSession: holds its line from open_watch until stop(); stop kills, then releases."""

    def __init__(self, hub, wid, provider_id="p1"):
        self.hub, self.watch_id, self.reason, self.closed = hub, wid, "", False
        self.provider_id = provider_id

    def iter_bytes(self):
        why = "stopped"
        try:
            while not self.closed:
                if self.hub.end_after and self.hub.sent >= self.hub.end_after:
                    why = "no_video"
                    return
                self.hub.sent += 1
                yield TS * 7
                time.sleep(0.02)
        finally:
            self.stop(why)

    def stop(self, reason="stopped"):
        with self.hub.lock:
            if not self.reason:
                self.reason = reason
            if self.closed:
                return
            self.closed = True
            self.hub.calls.append(("kill", self.watch_id))
            if self.hub.release_delay:
                threading.Timer(self.hub.release_delay, self._release).start()
                return
            self.hub.held.discard(self)
            self.hub.calls.append(("release", self.watch_id))

    def _release(self):
        with self.hub.lock:
            self.hub.held.discard(self)
            self.hub.calls.append(("release", self.watch_id))


class StubWatchHub:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []
        self.held = set()
        self.refuse = False
        self.count = 0
        self.sent = 0
        self.end_after = 0
        self.sessions = []
        self.one_line = False       # the provider has one line: no open while any session of it holds it
        self.release_delay = 0.0    # a stopped session releases its line this much later (engine still dying)

    def refusal(self, provider_id, stream_id):
        return ""

    def open_watch(self, provider_id, stream_id, name, client_ip, user_agent):
        with self.lock:
            if self.refuse:
                return None
            if self.one_line and any(x.provider_id == provider_id for x in self.held):
                self.calls.append(("busy", provider_id))
                return None
            self.count += 1
            session = StubWatchSession(self, "w%d" % self.count, provider_id)
            self.calls.append(("open", session.watch_id, provider_id, stream_id, name))
            self.held.add(session)
            self.sessions.append(session)
            return session

    def stop(self, channel_id, instance=0):
        """Like Hub.stop: finds the session by str(channel_id)."""
        self.calls.append(("hub_stop", channel_id, instance))
        with self.lock:
            s = next((x for x in self.sessions if x.watch_id == str(channel_id) and not x.closed), None)
        if s is None:
            raise LookupError("this channel is not playing")
        s.stop()
        return "Watch: Cat Courtroom"

    def holding(self, session):
        with self.lock:
            return session in self.held

    released_within = hubmod.Hub.released_within   # the real wait, over this stub's holding()


class FakePipe:
    """Passes the source through untouched: what Pipe does, minus ffmpeg."""
    fail_start = False

    made = []

    def __init__(self, source, fmt, hw, language="", hevc=False):
        self.source, self.fmt, self.hw, self.language, self.hevc = source, fmt, hw, language, hevc
        FakePipe.made.append(self)
        self.info = {}
        self.closed = False
        self._it = None

    def start(self):
        if FakePipe.fail_start:
            raise RuntimeError("ffmpeg is gone")
        self._it = iter(self.source)
        self.info = {"video": "h264", "height": 720, "fps": 59.94, "audio": True}

    def how(self):
        return "copied"

    def chunks(self):
        for data in self._it:
            if self.closed:
                return
            yield data

    def close(self):
        self.closed = True
        closer = getattr(self.source, "close", None)
        if closer:
            try:
                closer()
            except ValueError:
                pass


class StubDvrSource:
    def __init__(self):
        self.closed = False
        self.reason = ""

    def __iter__(self):
        return self

    def __next__(self):
        if self.closed:
            raise StopIteration
        time.sleep(0.02)
        return TS * 7

    def close(self):
        self.closed = True


class StubBrowser:
    FEEDS = {
        "c:1": [{"index": 0, "label": "Default", "detail": "Ch 101", "kind": "dvr", "provider": "", "stream_id": "",
                 "device": "M3U-coax", "number": "101", "one_line": False, "name": "Raccoon Network HD"},
                {"index": 1, "label": "Provider A", "detail": "Raccoon HD", "kind": "stream", "provider": "p1",
                 "stream_id": "7", "device": "", "number": "", "one_line": False, "name": "Raccoon Network HD"}],
        "s:p1:9": [{"index": 0, "label": "Provider A", "detail": "Cat Courtroom", "kind": "stream", "provider": "p1",
                    "stream_id": "9", "device": "", "number": "", "one_line": True, "name": "Cat Courtroom"}],
        "x:bad": [{"index": 0, "label": "?", "detail": "", "kind": "other", "name": "Nothing"}],
    }

    def watch_target(self, row_key, index=0, ident=None):
        feeds = self.FEEDS.get(row_key)
        if feeds is None:
            return None
        if ident:
            found = [f for f in feeds if all(str(f.get(k)) == v for k, v in ident.items())]
            return dict(found[0]) if found else None
        return dict(feeds[index]) if 0 <= index < len(feeds) else None


class WatchApiTest(ApiTestCase):
    def setUp(self):
        super().setUp()
        FakePipe.fail_start = False
        self.hub = StubWatchHub()
        self.app.hub = self.hub
        self.app._browser = StubBrowser()
        self.dvr_calls = []
        self.dvr_fail = False

        def dvr_source(cfg, device, number):
            self.dvr_calls.append((device, number))
            if self.dvr_fail:
                raise watchmod.DvrUnavailable("connection refused")
            return StubDvrSource()
        watches = self.app.watches
        watches.hw = "cpu"
        watches.make_pipe = FakePipe
        watches.dvr_source = dvr_source
        self.addCleanup(self.stop_all)

    def stop_all(self):
        for wid in list(self.app.watches._watches):
            self.app.watches.stop(wid)

    def open_stream(self, query):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/watch?" + query)
        return conn, conn.getresponse()

    def drain(self, response, into):
        try:
            while True:
                data = response.read1(65536)
                if not data:
                    return
                into.append(data)
        except (OSError, http.client.HTTPException):
            return

    def wait_for(self, check, seconds=5.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check():
                return True
            time.sleep(0.02)
        return check()

    def test_browser_viewer_platform_follows_the_watch_role(self):
        from app.server import Handler

        for admin, label in ((False, "Web"), (True, "Web Admin")):
            with unittest.mock.patch.object(Handler, "is_admin", new_callable=unittest.mock.PropertyMock, return_value=admin):
                wid = "abcdefgh-" + str(int(admin) + 1)
                conn, response = self.open_stream("row=s:p1:9&feed=0&wid=" + wid)
                try:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(self.hub.sessions[-1].viewer_platform, label)
                finally:
                    self.app.watches.stop(wid)
                    response.close()
                    conn.close()

    def test_watch_streams_until_stop(self):
        conn, response = self.open_stream("row=s:p1:9&feed=0&wid=abcdefgh-1")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "video/mp4")
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        got = []
        reader = threading.Thread(target=self.drain, args=(response, got))
        reader.start()
        self.assertTrue(self.wait_for(lambda: sum(map(len, got)) > 188 * 7 * 3))
        status, info, _ = self.request("GET", "/api/watch/abcdefgh-1")
        self.assertEqual((status, info["state"], info["reason"], info["how"]), (200, "playing", "", "copied"))
        self.assertEqual(info["source"], {"video": "h264", "height": 720, "fps": 59.94, "audio": True})
        status, out, _ = self.request("POST", "/api/watch/abcdefgh-1/stop")
        self.assertEqual((status, out), (200, {}))
        reader.join(5)
        self.assertFalse(reader.is_alive(), "the response did not end after stop")
        conn.close()
        status, info, _ = self.request("GET", "/api/watch/abcdefgh-1")
        self.assertEqual((status, info["state"], info["reason"]), (200, "ended", "stopped"))
        self.assertEqual(self.hub.calls[-2:], [("kill", "w1"), ("release", "w1")])
        self.assertEqual(self.hub.calls[0], ("open", "w1", "p1", "9", "Cat Courtroom"))
        status, out, _ = self.request("POST", "/api/watch/abcdefgh-1/stop")
        self.assertEqual((status, out), (200, {}))
        status, out, _ = self.request("POST", "/api/watch/never-seen-1/stop")
        self.assertEqual((status, out), (200, {}))

    def test_watch_plays_the_audio_language_of_settings(self):
        self.store.update(lambda cfg: cfg.update(audio_language="spa"))
        FakePipe.made = []
        conn, response = self.open_stream("row=s:p1:9&wid=language-1")
        self.assertEqual(response.status, 200)
        self.assertEqual([p.language for p in FakePipe.made], ["spa"])
        self.request("POST", "/api/watch/language-1/stop")
        conn.close()

    def test_hevc_reaches_the_pipe_only_when_the_page_asks(self):
        for query, wid, want in (("&hevc=1", "hevc-yes-1", True), ("", "hevc-no-1", False)):
            FakePipe.made = []
            conn, response = self.open_stream("row=s:p1:9&wid=%s%s" % (wid, query))
            self.assertEqual(response.status, 200)
            self.assertEqual([p.hevc for p in FakePipe.made], [want])
            self.request("POST", "/api/watch/%s/stop" % wid)
            conn.close()

    def test_a_late_get_with_a_lower_seq_does_not_end_the_newer_watch(self):
        # The page's aborted GET of play 1 reaches coax after the GET of play 2 (same wid): it opens nothing.
        conn, response = self.open_stream("row=s:p1:9&wid=seq-late-1&seq=2")
        self.assertEqual(response.status, 200)
        got = []
        reader = threading.Thread(target=self.drain, args=(response, got))
        reader.start()
        self.assertTrue(self.wait_for(lambda: got))
        late, answer = self.open_stream("row=c:1&feed=0&wid=seq-late-1&seq=1")
        status = answer.status
        body = json.loads(answer.read()) if status != 200 else {}
        late.close()
        self.assertEqual((status, body.get("reason")), (409, "stopped"))
        self.assertEqual([c for c in self.hub.calls if c[0] in ("open", "kill")], [("open", "w1", "p1", "9", "Cat Courtroom")])
        self.assertEqual(self.dvr_calls, [])
        status, info, _ = self.request("GET", "/api/watch/seq-late-1")
        self.assertEqual(info["state"], "playing")
        bad, answer = self.open_stream("row=s:p1:9&wid=seq-late-1&seq=x")
        self.assertEqual(answer.status, 400)
        bad.close()
        self.request("POST", "/api/watch/seq-late-1/stop", {"seq": 2})
        reader.join(5)
        conn.close()

    def test_a_late_stop_with_a_lower_seq_does_not_end_the_newer_watch(self):
        conn, response = self.open_stream("row=s:p1:9&wid=seq-stop-1&seq=5")
        self.assertEqual(response.status, 200)
        got = []
        reader = threading.Thread(target=self.drain, args=(response, got))
        reader.start()
        self.assertTrue(self.wait_for(lambda: got))
        status, out, _ = self.request("POST", "/api/watch/seq-stop-1/stop", {"seq": 4})
        self.assertEqual((status, out), (200, {}))
        status, info, _ = self.request("GET", "/api/watch/seq-stop-1")
        self.assertEqual(info["state"], "playing")
        self.assertNotIn(("kill", "w1"), self.hub.calls)
        status, out, _ = self.request("POST", "/api/watch/seq-stop-1/stop", {"seq": 5})
        self.assertEqual((status, out), (200, {}))
        status, info, _ = self.request("GET", "/api/watch/seq-stop-1")
        self.assertEqual((info["state"], info["reason"]), ("ended", "stopped"))
        reader.join(5)
        conn.close()

    def test_without_seq_a_get_and_a_stop_work_as_before(self):
        # VLC (the .m3u) and older pages send no seq: a new GET replaces, a stop stops.
        conn, response = self.open_stream("row=s:p1:9&wid=seq-none-1&seq=3")
        self.assertEqual(response.status, 200)
        got = []
        reader = threading.Thread(target=self.drain, args=(response, got))
        reader.start()
        self.assertTrue(self.wait_for(lambda: got))
        status, out, _ = self.request("POST", "/api/watch/seq-none-1/stop")
        self.assertEqual((status, out), (200, {}))
        status, info, _ = self.request("GET", "/api/watch/seq-none-1")
        self.assertEqual(info["state"], "ended")
        reader.join(5)
        conn.close()
        conn, response = self.open_stream("row=s:p1:9&wid=seq-none-1")
        self.assertEqual(response.status, 200)
        response.read1(100)
        self.request("POST", "/api/watch/seq-none-1/stop")
        conn.close()

    def test_a_refused_play_keeps_no_seq(self):
        # Every line busy: nothing opened, nothing kept for that wid (its play number included).
        self.hub.refuse = True
        status, body, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=seq-refused-1&seq=4")
        self.assertEqual((status, body.get("reason")), (503, "no_line"))
        self.assertNotIn("seq-refused-1", self.app.watches._seqs)
        self.assertNotIn("seq-refused-1", self.app.watches._watches)

    def test_a_stop_that_overtakes_its_get_keeps_that_get_from_opening(self):
        # Play 2 is stopped at once: its stop reaches coax before its GET. The GET opens nothing; play 3 plays.
        status, out, _ = self.request("POST", "/api/watch/seq-overtake-1/stop", {"seq": 2})
        self.assertEqual((status, out), (200, {}))
        late, answer = self.open_stream("row=s:p1:9&wid=seq-overtake-1&seq=2")
        status = answer.status
        body = json.loads(answer.read()) if status != 200 else {}
        late.close()
        self.assertEqual((status, body.get("reason")), (409, "stopped"))
        self.assertEqual([c for c in self.hub.calls if c[0] == "open"], [])
        conn, response = self.open_stream("row=s:p1:9&wid=seq-overtake-1&seq=3")
        self.assertEqual(response.status, 200)
        self.assertTrue(response.read1(100))
        self.assertEqual([c[0] for c in self.hub.calls if c[0] == "open"], ["open"])
        self.request("POST", "/api/watch/seq-overtake-1/stop", {"seq": 3})
        conn.close()

    def test_a_stop_while_its_get_waits_for_a_line_ends_it(self):
        # The stop of play 5 comes while its GET waits for a line: the line is opened, then given back at once.
        real = self.hub.open_watch

        def stopped_meanwhile(*args):
            self.request("POST", "/api/watch/seq-wait-1/stop", {"seq": 5})
            return real(*args)
        self.hub.open_watch = stopped_meanwhile
        conn, answer = self.open_stream("row=s:p1:9&wid=seq-wait-1&seq=5")    # the old code streamed on
        status = answer.status
        body = json.loads(answer.read()) if status != 200 else {}
        conn.close()
        self.assertEqual((status, body.get("reason")), (409, "stopped"))
        self.assertTrue(all(s.closed for s in self.hub.sessions))
        self.assertIsNotNone(self.app.watches._watches["seq-wait-1"].ended)

    def test_status_page_stop_ends_a_watch_by_its_id(self):
        conn, response = self.open_stream("row=s:p1:9&wid=status-stop-1")
        self.assertEqual(response.status, 200)
        got = []
        reader = threading.Thread(target=self.drain, args=(response, got))
        reader.start()
        self.assertTrue(self.wait_for(lambda: got))
        status, out, _ = self.request("POST", "/api/status/stop", {"type": "channel", "channel_id": "w1", "instance": 0})
        self.assertEqual((status, out), (200, {"ok": True, "text": "Watch: Cat Courtroom stopped."}))
        self.assertIn(("hub_stop", "w1", 0), self.hub.calls)
        reader.join(5)
        self.assertFalse(reader.is_alive(), "the watch did not end")
        conn.close()
        self.assertTrue(self.wait_for(lambda: self.request("GET", "/api/watch/status-stop-1")[1]["state"] == "ended"))
        # A live channel's id goes to the hub as text, from a number or a numeric string.
        for cid in (7, "7"):
            status, out, _ = self.request("POST", "/api/status/stop", {"type": "channel", "channel_id": cid, "instance": "1"})
            self.assertEqual((status, out["error"]), (400, "this channel is not playing"))
            self.assertEqual(self.hub.calls[-1], ("hub_stop", "7", 1))
        # Bad input is a clean 400, not a Python message.
        for body in ({"type": "channel"}, {"type": "channel", "channel_id": None}, {"type": "channel", "channel_id": ""},
                     {"type": "channel", "channel_id": "w1", "instance": "x"}, {"type": "channel", "channel_id": [1]}):
            status, out, _ = self.request("POST", "/api/status/stop", body)
            self.assertEqual(status, 400, body)
            self.assertNotIn("int()", json.dumps(out))
            self.assertNotIn("NoneType", json.dumps(out))

    def test_a_new_tab_waits_for_a_stopping_watch_of_the_provider(self):
        # Open in new tab on a one-line provider: the old player's watch (another wid) was just stopped and its
        # engine is still dying. The new watch waits for the release and opens; it never opens while it is held.
        self.hub.one_line = True
        self.hub.release_delay = 0.5
        conn1, first = self.open_stream("row=s:p1:9&wid=old-tab-0001")
        self.assertEqual(first.status, 200)
        first.read1(100)
        self.assertEqual(self.request("POST", "/api/watch/old-tab-0001/stop")[0], 200)
        conn2, second = self.open_stream("row=s:p1:9&wid=new-tab-0001")
        self.assertEqual(second.status, 200)
        second.read1(100)
        names = [c[:2] for c in self.hub.calls if c[0] in ("open", "kill", "release")]
        self.assertEqual(names, [("open", "w1"), ("kill", "w1"), ("release", "w1"), ("open", "w2")])
        first.close()
        second.close()
        conn1.close()
        conn2.close()

    def test_a_refusal_says_why_no_line_would_help(self):
        self.hub.refuse = True
        for why, answer in (("never", (409, "never")), ("full", (503, "full"))):
            with unittest.mock.patch.object(self.hub, "refusal", return_value=why):
                status, body, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=refusal-0001")
            self.assertEqual((status, body["reason"]), answer)
            self.assertIn("Sling" if why == "never" else "stream limit", body["error"])

    def test_a_busy_line_without_a_stopping_watch_answers_at_once(self):
        self.hub.one_line = True
        self.hub.release_delay = 0.5
        conn1, first = self.open_stream("row=s:p1:9&wid=playing-0001")
        self.assertEqual(first.status, 200)
        first.read1(100)
        begun = time.monotonic()
        status, out, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=second-0001")
        self.assertEqual((status, out["reason"]), (503, "no_line"), out)
        self.assertLess(time.monotonic() - begun, 0.4)
        self.assertEqual(sum(1 for c in self.hub.calls if c[0] == "busy"), 1)
        first.close()
        conn1.close()

    def test_same_wid_replaces_the_old_watch_first(self):
        conn1, first = self.open_stream("row=s:p1:9&wid=same-wid-0001")
        self.assertEqual(first.status, 200)
        got = []
        reader = threading.Thread(target=self.drain, args=(first, got))
        reader.start()
        self.assertTrue(self.wait_for(lambda: got))
        conn2, second = self.open_stream("row=c:1&feed=1&wid=same-wid-0001")
        self.assertEqual(second.status, 200)
        second.read1(100)
        opens = [i for i, call in enumerate(self.hub.calls) if call[0] == "open"]
        self.assertEqual(len(opens), 2)
        self.assertEqual(self.hub.calls[opens[0] + 1:opens[1]], [("kill", "w1"), ("release", "w1")])
        reader.join(5)
        self.assertFalse(reader.is_alive(), "the first response did not end")
        status, info, _ = self.request("GET", "/api/watch/same-wid-0001")
        self.assertEqual(info["state"], "playing")
        conn1.close()
        conn2.close()

    def test_client_gone_ends_the_watch(self):
        conn, response = self.open_stream("row=s:p1:9&wid=gone-wid-001")
        self.assertEqual(response.status, 200)
        response.read1(100)
        session = self.hub.sessions[0]
        response.close()
        conn.close()
        self.assertTrue(self.wait_for(lambda: session.closed, 5.0), "the watch did not end after the client left")
        self.assertTrue(self.wait_for(lambda: not self.hub.holding(session)))   # freed just after closed is set
        self.assertTrue(self.wait_for(lambda: self.request("GET", "/api/watch/gone-wid-001")[1]["state"] == "ended"))

    def test_client_gone_while_starting_ends_the_watch(self):
        class SlowStart(FakePipe):
            def start(self):
                until = time.monotonic() + 8
                while not self.closed and time.monotonic() < until:
                    time.sleep(0.05)       # an engine that has not sent its first byte yet
                super().start()
        self.app.watches.make_pipe = SlowStart
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.sendall(b"GET /api/watch?row=s:p1:9&wid=early-gone-1&seq=1 HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertTrue(self.wait_for(lambda: self.hub.sessions, 5.0))
        session = self.hub.sessions[0]
        sock.close()
        self.assertTrue(self.wait_for(lambda: session.closed, 3.0), "the line stayed held after the tab closed")
        self.assertTrue(self.wait_for(lambda: not self.hub.holding(session)))   # freed just after closed is set

    def test_errors_before_first_byte(self):
        status, out, _ = self.request("GET", "/api/watch?row=nope&wid=err-wid-0001")
        self.assertEqual(status, 404, out)
        status, out, _ = self.request("GET", "/api/watch?row=s:p1:9&feed=4&wid=err-wid-0001")
        self.assertEqual(status, 404, out)
        status, out, _ = self.request("GET", "/api/watch?row=x:bad&wid=err-wid-0001")
        self.assertEqual((status, out["reason"]), (409, "cannot_play"), out)
        self.hub.refuse = True
        status, out, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=err-wid-0001")
        self.assertEqual((status, out["reason"]), (503, "no_line"), out)
        self.assertIn("every line", out["error"])
        self.dvr_fail = True
        status, out, _ = self.request("GET", "/api/watch?row=c:1&feed=0&wid=err-wid-0002")
        self.assertEqual((status, out["reason"]), (503, "dvr"), out)
        self.assertIn("Channels DVR", out["error"])
        self.assertEqual(self.dvr_calls, [("M3U-coax", "101")])
        status, info, _ = self.request("GET", "/api/watch/err-wid-0002")
        self.assertEqual((info["state"], info["reason"]), ("ended", "dvr"))
        self.assertEqual(self.hub.calls, [])

    def test_failure_after_open_releases_the_line(self):
        FakePipe.fail_start = True
        status, out, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=fail-wid-001")
        self.assertEqual(status, 503, out)
        self.assertEqual([c[0] for c in self.hub.calls], ["open", "kill", "release"])

    def test_stream_that_ends_before_its_first_byte(self):
        self.hub.end_after = 1   # one chunk, then "no video"
        with unittest.mock.patch.object(FakePipe, "chunks", lambda pipe: iter(())):
            status, out, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=empty-wid-01")
        self.assertEqual(status, 503, out)
        self.assertEqual([c[0] for c in self.hub.calls], ["open", "kill", "release"])

    def test_dvr_watch_closes_its_source(self):
        conn, response = self.open_stream("row=c:1&feed=0&wid=dvr-wid-0001&format=ts")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "video/mp2t")
        response.read1(100)
        watch = self.app.watches._watches["dvr-wid-0001"]
        self.request("POST", "/api/watch/dvr-wid-0001/stop")
        self.assertTrue(watch.source.closed)
        conn.close()

    def test_a_replacement_sends_no_dvr_request_beside_a_pending_one(self):
        watches = self.app.watches
        target = dict(StubBrowser.FEEDS["c:1"][0])
        first_in, release, events = threading.Event(), threading.Event(), []
        sources = []

        def dvr_source(cfg, device, number):
            n = len(sources)
            events.append("request %d" % n)
            source = StubDvrSource()
            sources.append(source)
            if n == 0:
                first_in.set()
                release.wait(5)        # the first request waits for its headers
            events.append("answer %d" % n)
            return source
        watches.dvr_source = dvr_source
        errors = []

        def play(seq):
            try:
                watches.play("pend-wid-01", target, "Raccoon", "ts", "127.0.0.1", "test", seq=seq)
            except watchmod.Refused as exc:
                errors.append((seq, exc.reason))
        one = threading.Thread(target=play, args=(1,), daemon=True)
        one.start()
        self.assertTrue(first_in.wait(5))
        two = threading.Thread(target=play, args=(2,), daemon=True)
        two.start()
        time.sleep(0.3)
        self.assertEqual(events, ["request 0"])        # the replacement waits for the first request
        release.set()
        one.join(5)
        two.join(5)
        self.assertEqual(events, ["request 0", "answer 0", "request 1", "answer 1"])
        self.assertTrue(sources[0].closed)
        self.assertEqual(errors, [(1, "stopped")])

    def test_a_dvr_watch_stopped_while_it_waits_is_settled(self):
        # Its stop lands while it waits on the old watch: no request was sent, so the next play must not wait for one.
        watches = self.app.watches
        target = dict(StubBrowser.FEEDS["c:1"][0])
        real = watches._replace

        def stopped_meanwhile(wid):
            real(wid)
            watches.stop(wid, seq=2)
        watches._replace = stopped_meanwhile
        with self.assertRaises(watchmod.Refused) as caught:
            watches.play("settle-wid-1", target, "Raccoon", "ts", "127.0.0.1", "test", seq=2)
        self.assertEqual(caught.exception.reason, "stopped")
        self.assertEqual(self.dvr_calls, [])
        self.assertTrue(watches._watches["settle-wid-1"].settled.is_set())     # the old code left it cleared

    def test_m3u_has_coax_address_only(self):
        self.store.update(lambda cfg: cfg["server"].__setitem__("base_url", "http://coax.local:7780/"))
        status, body, response = self.request("GET", "/api/watch.m3u?row=c:1&feed=1")
        self.assertEqual(status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("audio/x-mpegurl"))
        self.assertIn('filename="Raccoon Network HD.m3u"', response.getheader("Content-Disposition"))
        self.assertEqual(body.decode(), "#EXTM3U\n#EXTINF:-1,Raccoon Network HD\n"
                                        "http://coax.local:7780/api/watch?row=c%3A1&provider=p1&stream_id=7&format=ts\n")
        self.assertNotIn(b"secret", body)
        self.assertEqual(self.hub.calls, [])
        status, out, _ = self.request("GET", "/api/watch.m3u?row=nope")
        self.assertEqual(status, 404, out)

    def test_watch_feed_by_what_it_is(self):
        status, out, _ = self.request("GET", "/api/watch?row=c:1&provider=p1&stream_id=8&wid=gone-feed-1")
        self.assertEqual((status, out.get("reason")), (404, "cannot_play"), out)
        for query in ("provider=p1", "number=101", "provider=p1&stream_id=7&device=M3U-coax&number=101"):
            status, out, _ = self.request("GET", "/api/watch?row=c:1&wid=half-feed-1&" + query)
            self.assertEqual(status, 400, (query, out))
        self.assertEqual(self.hub.calls, [])
        self.store.update(lambda cfg: cfg["server"].__setitem__("base_url", "http://coax.local:7780"))
        status, body, _ = self.request("GET", "/api/watch.m3u?row=c:1&device=M3U-coax&number=101")
        self.assertEqual(status, 200)
        self.assertIn("/api/watch?row=c%3A1&device=M3U-coax&number=101&format=ts\n", body.decode())

    def test_bad_wid_refused(self):
        status, out, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=../x")
        self.assertEqual(status, 400, out)
        status, out, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=short")
        self.assertEqual(status, 400, out)
        status, out, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=abcdefgh-1&format=avi")
        self.assertEqual(status, 400, out)
        self.assertEqual(self.hub.calls, [])

    def test_unknown_watch(self):
        status, out, _ = self.request("GET", "/api/watch/unknown-wid-1")
        self.assertEqual(status, 404, out)

    def test_ended_watches_are_forgotten_after_a_minute(self):
        watches = self.app.watches
        self.hub.end_after = 3   # three chunks, then the hub's no-video end
        status, body, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=old-wid-0001&format=ts")
        self.assertEqual((status, len(body)), (200, 3 * 7 * 188))
        self.assertTrue(self.wait_for(lambda: watches._watches["old-wid-0001"].ended is not None))
        status, info, _ = self.request("GET", "/api/watch/old-wid-0001")
        self.assertEqual((info["state"], info["reason"]), ("ended", "no_video"))
        watches._watches["old-wid-0001"].ended -= watchmod.ENDED_KEEP + 1
        self.assertIsNone(watches.status("old-wid-0001"))

    def test_a_stop_ahead_of_its_get_survives_forgetting_the_old_watch(self):
        watches = self.app.watches
        self.hub.end_after = 3
        status, _body, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=reuse-wid-1&format=ts&seq=1")
        self.assertEqual(status, 200)
        self.assertTrue(self.wait_for(lambda: watches._watches["reuse-wid-1"].ended is not None))
        watches._watches["reuse-wid-1"].ended -= watchmod.ENDED_KEEP + 1
        opened = len(self.hub.calls)
        # The player's next play is stopped before its GET arrives; the stop forgets the old ended watch.
        self.request("POST", "/api/watch/reuse-wid-1/stop", {"seq": 2})
        status, out, _ = self.request("GET", "/api/watch?row=s:p1:9&wid=reuse-wid-1&format=ts&seq=2")
        self.assertEqual((status, out.get("reason")), (409, "stopped"), out)
        self.assertEqual(len(self.hub.calls), opened)


class PipeHowTest(unittest.TestCase):
    def test_how_names_the_way(self):
        pipe = watchmod.Pipe(iter(()), "mp4", "vaapi")
        self.assertEqual(pipe.how(), "")

        def probed(info, hw):   # what start() sets once it has probed the stream
            pipe.hw, pipe._attempts, pipe.info = hw, watchmod.attempts(info, hw), info

        probed({"video": "h264", "height": 1080, "fps": 30.0, "audio": True}, "vaapi")
        self.assertEqual(pipe.how(), "copied")
        probed({"video": "mpeg2video", "height": 1080, "fps": 29.97, "audio": True}, "vaapi")
        self.assertEqual(pipe.how(), "converted (GPU)")
        pipe._way = 2   # the upload way, the GPU way, then the CPU
        self.assertEqual(pipe.how(), "converted (CPU)")
        probed(pipe.info, "cpu")
        pipe._way = 0
        self.assertEqual(pipe.how(), "converted (CPU)")


class DvrStreamTest(unittest.TestCase):
    def test_unreachable_dvr_raises(self):
        cfg = {"channels_dvr": {"url": "http://127.0.0.1:9"}}
        with self.assertRaises(watchmod.DvrUnavailable):
            watchmod.dvr_stream(cfg, "M3U-coax", "101")

    def test_reads_and_closes(self):
        import http.server

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                H.path_seen = self.path
                self.send_response(200)
                self.end_headers()
                self.wfile.write(TS * 10)

            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.handle_request, daemon=True).start()
        cfg = {"channels_dvr": {"url": "http://127.0.0.1:%d/" % server.server_address[1]}}
        source = watchmod.dvr_stream(cfg, "M3U-coax", "101")
        data = b"".join(source)
        self.assertEqual(data, TS * 10)
        self.assertEqual(H.path_seen, "/devices/M3U-coax/channels/101/stream.mpg")
        self.assertEqual(source.reason, "engine_ended")
        source.close()
        source.close()
        server.server_close()


FF = shutil.which("ffmpeg")


@unittest.skipUnless(FF and shutil.which("ffprobe"), "ffmpeg is not installed")
class RealPipeTest(ApiTestCase):
    """The route with the real Pipe and ffmpeg: an H.264 TS source comes out as fragmented MP4."""

    def test_real_pipe_answers_mp4(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        path = os.path.join(tmp, "in.ts")
        subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=s=320x180:r=25:d=4", "-c:v", "libx264", "-f", "mpegts", path], check=True)

        def source(cfg, device, number):
            with open(path, "rb") as handle:
                blob = handle.read()
            return iter([blob[i:i + 65536] for i in range(0, len(blob), 65536)])
        self.app._browser = StubBrowser()
        self.app.watches.hw = "cpu"
        self.app.watches.dvr_source = source
        status, body, response = self.request("GET", "/api/watch?row=c:1&feed=0&wid=real-wid-001")
        self.assertEqual(status, 200)
        self.assertEqual(body[4:8], b"ftyp")
        status, info, _ = self.request("GET", "/api/watch/real-wid-001")
        self.assertEqual((info["state"], info["how"], info["source"]["video"]), ("ended", "copied", "h264"))


if __name__ == "__main__":
    unittest.main()
