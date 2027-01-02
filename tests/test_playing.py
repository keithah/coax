"""What coax's apps report as playing (POST /client/v1/playing), and how Status shows it."""
import errno
import os
import sqlite3
import tempfile
import time
import types
import unittest
from unittest import mock

from app import audit, auth
from app import playing
from tests.test_auth_server import remote
from tests.test_drm_relay import RelayCase
from tests.test_pvr_api import _prog

PLAY = "11111111-2222-3333-4444-555555555555"


def report(sta="p", play=PLAY, uid="3", stream="fairplay", cmcd=(), **more):
    return dict({"play": play, "kind": "channel", "id": uid, "stream": stream, "cmcd": dict({"v": 2, "sta": sta}, **dict(cmcd))}, **more)


class ReportTests(RelayCase):
    def setUp(self):
        super().setUp()
        self.browser = self.app._browser = types.SimpleNamespace(programmes=mock.Mock(return_value={}))

    def send(self, body, token=True):
        return self.ask("POST", "/playing", self.token if token is True else token, body)

    def test_device_history_rename_permissions_and_revocation(self):
        self.app.users.add("Manager", "long-password", "manager")
        own = self.login("Manager", "long-password")[1]["device_id"]
        other = self.app.devices.lookup(self.token)["id"]
        self.assertEqual(self.send(report("e", elapsed=180))[0], 204)
        def history(user, ident):
            cookie = auth.COOKIE + "=" + self.app.sessions.create(self.app.users.id_of(user))
            with remote():
                return self.request("GET", "/api/dvr/history?coax=" + ident, headers={"Cookie": cookie})
        own_page = history("Manager", own)[1]
        self.assertTrue(own_page["coax"]["rename"])
        self.assertEqual(own_page["total"], 0)
        other_page = history("Manager", other)[1]
        self.assertFalse(other_page["coax"]["rename"])
        self.assertEqual(other_page["coax"]["user"], "Sam")
        self.assertEqual([s["watched_s"] for s in other_page["sessions"]], [180])
        self.assertTrue(history("Keith", other)[1]["coax"]["rename"])
        self.app.devices.revoke(other)
        self.assertEqual(history("Manager", other)[0], 404)

    def test_unreadable_history_returns_a_service_error(self):
        ident = self.app.devices.lookup(self.token)["id"]
        path = self.app.playing.history_path
        with open(path, "wb") as db:
            db.write(b"damaged history database")
        with self.assertLogs("coax.playing", "WARNING"):
            self.assertEqual(self.send(report("e", elapsed=60))[0], 204)
        self.assertEqual(self.request("GET", "/api/dvr/history?coax=" + ident)[0], 503)
        os.replace(path, path + ".damaged")
        self.app.playing = playing.Plays(path, self.app.devices.registered)
        self.assertEqual(self.send(report("e", play="new-session", elapsed=30))[0], 204)
        status, page, _ = self.request("GET", "/api/dvr/history?coax=" + ident)
        self.assertEqual((status, page["total"]), (200, 1))

    def test_apple_platform_survives_generic_player_requests(self):
        for platform in ("iOS", "iPadOS", "tvOS", "macOS"):
            headers = {"X-Coax-Platform": platform, "User-Agent": "Coax/1 CFNetwork/12 Darwin/24"}
            self.assertEqual(self.ask("POST", "/playing", self.token, report(), **headers)[0], 204)
            headers["X-Coax-Platform"] = "unknown"
            self.assertEqual(self.ask("POST", "/playing", self.token, report(), **headers)[0], 204)
            self.assertEqual(self.rows()[0]["platform"], platform)

    def test_device_stats_and_rename_follow_the_registered_device(self):
        from tests.web_browser import chromium

        headers = {"User-Agent": "okhttp/4.12"}
        self.assertEqual(self.ask("POST", "/playing", self.token, report(elapsed=180), **headers)[0], 204)
        row, = self.rows()
        ident = row["coax_device"]
        self.assertEqual(row["platform"], "Android")
        other = self.login(device_name="Den TV")[1]["device_id"]
        with chromium() as browser:
            page = browser.new_page(viewport={"width": 375, "height": 800})
            page.set_default_timeout(10000)
            page.route("**/api/network*", lambda r: r.fulfill(json={}))
            page.goto("http://127.0.0.1:%d/#/status" % self.port)
            link = page.locator('a[href="#/dvr?coax=%s"]' % ident).first
            self.assertEqual(link.locator("..").inner_text(), "Sam · Den TV – Android")
            link.click()
            page.wait_for_selector("#dvrLive h2")
            self.assertIn("Sam · Android", page.locator("#dvrSubtitle").inner_text())
            page.locator("#dvrRename").click()
            page.locator("[name=alias]").fill("Room 2")
            page.locator("[name=alias]").press("Enter")
            page.wait_for_selector('#dvrTitle:has-text("Room 2")')
        self.assertEqual(self.rows()[0]["device"], "Room 2")
        self.send(report("e", elapsed=240))
        history = self.request("GET", "/api/dvr/history?coax=" + ident)[1]
        self.assertEqual(history["stats"]["average_seconds"], 240)
        self.assertEqual(history["sessions"][0]["client"], "Room 2")
        self.assertEqual(self.request("GET", "/api/dvr/history?coax=" + other)[1]["total"], 0)

    def test_a_protected_play_stays_on_status_with_its_quality(self):
        now = int(time.time())
        self.browser.programmes.return_value = {3: [_prog(now - 600, now + 3000, "The Game", "", "", "", "")]}
        with remote():
            self.drm("/3/fairplay/manifest")
            self.assertEqual(self.send(report("s"))[0], 204)
            self.assertEqual(self.send(report(elapsed=3840, height=1080, cmcd={"br": 7800, "bl": 24000, "ltc": 12000, "bsa": 1}))[0], 204)
        deadline = time.time() + 5   # the program is read after the answer
        while "program" not in self.rows()[0] and time.time() < deadline:
            time.sleep(0.02)
        row, = self.rows()   # not a second one from its key requests
        self.assertEqual((row["user"], row["device"], row["state"], row["stream"], row["height"], round(row["seconds"])),
                         ("Sam", "Den TV", "playing", "fairplay", 1080, 3840))
        self.assertEqual(row["quality"], {"br": 7800, "bl": 24000, "ltc": 12000, "bsa": 1})
        self.assertEqual(row["program"], {"title": "The Game", "start": now - 600, "end": now + 3000})
        self.assertNotIn("change", [r["event"] for r in audit.read(self.store.data_dir) if "playing" in r.get("path", "")])

    def test_it_ends_when_the_app_says_so_and_a_late_report_does_not_bring_it_back(self):
        self.drm("/3/fairplay/manifest")
        for sta in ("p", "q", "p"):
            self.assertEqual(self.send(report(sta))[0], 204)
        self.assertEqual(self.rows(), [])

    def test_an_app_that_says_nothing_more_leaves(self):
        self.send(report())
        next(iter(self.app.playing._plays.values()))["seen"] -= playing.PLAY_FOR
        self.assertEqual(self.rows(), [])

    def test_refused(self):
        for bad in (report("x"), report(play="short"), report(play=7), report(uid="nope"), report(uid=True), report(stream="rtmp"),
                    dict(report(), kind="movie"), dict(report(), cmcd="p"), dict(report(), cmcd={"sta": ["p"]})):
            self.assertEqual(self.send(bad)[0], 400, bad)
        self.assertEqual(self.send(report(uid="99"))[0], 404)
        with remote():
            self.assertEqual(self.send(report(), token=None)[0], 401)
        self.assertEqual(self.rows(), [])

    def test_a_wrong_figure_costs_only_itself(self):
        self.send(report(height="1080", elapsed=-5, new=1, cmcd={"br": True, "bl": -1, "mtp": 1e300, "dfa": 3, "ec": "x", "zz": 1}))
        row, = self.rows()
        self.assertEqual((row["quality"], "height" in row), ({"dfa": 3}, False))

    def test_fairplay_fallback_logs_codes_once_and_the_play_continues(self):
        codes = ["direct playback AVFoundationErrorDomain -11800 NSOSStatusErrorDomain -1234", "warp license HTTP 403"]
        with self.assertLogs("coax.server", "WARNING") as logs:
            self.send(report("s"))
            for sta in "srp":
                self.assertEqual(self.send(report(sta, stream="ts", fairplay_fallback=codes))[0], 204)
        line, = [r.getMessage() for r in logs.records]
        self.assertIn("FairPlay fallback to ts for 127.0.0.1 (Den TV, app): " + ", ".join(codes), line)
        self.assertEqual(self.rows()[0]["state"], "playing")
        self.assertNotIn("fairplay_fallback", self.rows()[0])
        self.assertNotIn("logged_fallback", self.rows()[0])
        with self.assertLogs("coax.server", "WARNING") as logs:
            self.send(report("f", stream="ts"))
        self.assertIn("the player gave up", logs.output[0])

    def test_fallback_deduplication_tracks_the_play_across_address_changes(self):
        plays = playing.Plays()
        body = playing.read(report("p", stream="ts"), str)
        def send(ip):
            return plays.note("Sam", {"id": "tv", "name": "TV"}, ip, ("channel", "3"), "News", body, "warp timeout")

        with mock.patch.object(playing, "time") as clock:
            clock.monotonic.side_effect = [10, 75]
            self.assertEqual(send("10.0.0.1"), (False, "warp timeout"))
            self.assertEqual(send("10.0.0.2"), (False, ""))

    def test_hls_fallback_keeps_valid_codes_and_never_logs_untrusted_text(self):
        for index, bad in enumerate((None, "warp license https://secret", "direct playback secret 1",
                                     "warp challenge HTTP 403\nsecret", "warp license HTTP 12345678901234567890")):
            with self.assertLogs("coax.server", "WARNING") as logs:
                self.assertEqual(self.send(report("s", play="fallback-%d" % index, stream="hls",
                                                  fairplay_fallback=[bad, "direct timeout"]))[0], 204)
            line, = [r.getMessage() for r in logs.records]
            self.assertIn("FairPlay fallback to hls", line)
            self.assertTrue(line.endswith(": invalid attempt, direct timeout"), line)
            self.assertNotIn("secret", line)

    def test_fallback_ignores_wrong_shapes_protected_streams_and_late_reports(self):
        with self.assertNoLogs("coax.server", "WARNING"):
            for bad in ("secret", {}, [], ["warp ended"] * 3):
                self.assertEqual(self.send(report("s", stream="hls", fairplay_fallback=bad))[0], 204)
            self.send(report("s", stream="fairplay", fairplay_fallback=["direct timeout"]))
            self.send(report("q", stream="hls"))
            self.send(report("s", stream="hls", fairplay_fallback=["warp timeout"]))

    def test_an_error_is_logged_once_without_an_address(self):
        with self.assertLogs("coax.server", "WARNING") as logs:
            for sta in "fsf":   # the app tries again
                self.send(report(sta, cmcd={"ec": ["-11800 https://host.example/live/u/p/1.m3u8?token=abc"]}))
        line, = [r.getMessage() for r in logs.records]
        self.assertIn("the player gave up for 127.0.0.1 (Den TV, app): -11800", line)
        self.assertNotIn("abc", line)
        self.assertEqual(self.rows()[0]["state"], "error")

    def test_a_viewer_reports_a_recording_someone_else_made(self):
        store, rec = self.app.recorders.store, {"id": "1" * 32, "owner": "someone", "program": {"title": "The Verdict"}, "channel": {"uid": 3, "name": "Cat Courtroom"}}
        with mock.patch.object(store, "usable", return_value=True), mock.patch.object(store, "get", side_effect=[None, rec, None]):
            self.assertEqual(self.send(dict(report(), kind="recording", id="0" * 32))[0], 404)
            self.assertEqual(self.send(dict(report(), kind="recording", id="1" * 32))[0], 204)   # Sam is a viewer
            self.assertEqual(self.app.playing.rows()[0]["channel"], "Cat Courtroom")
            self.assertEqual(self.send(dict(report("e", elapsed=60), kind="recording", id="1" * 32))[0], 204)   # deleted meanwhile
        self.assertEqual(self.app.playing.rows(), [])
        device = self.app.devices.lookup(self.token)
        self.assertEqual(self.app.playing.history(device, time.time(), 1)[0]["title"], "The Verdict")

    def test_end_only_report_uses_title_only_when_the_play_fits(self):
        now = int(time.time())
        self.browser.programmes.return_value = {3: [_prog(now - 600, now + 3000, "The Game", "", "", "", "")]}
        for seconds in (60, 1200):
            self.assertEqual(self.send(report("e", play="playtime-" + str(seconds), elapsed=seconds))[0], 204)
        device = self.app.devices.lookup(self.token)
        deadline = time.monotonic() + 5
        while True:
            rows = self.app.playing.history(device, time.time(), 1)
            if any(r["title"] for r in rows) or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        self.assertEqual({r["watched_s"]: r["title"] for r in rows}, {60: "The Game", 1200: None})

    def test_the_program_is_read_once(self):
        now = int(time.time())
        self.browser.programmes.return_value = {3: [_prog(now - 600, now + 3000, "The Game", "", "", "", "")]}
        for _ in range(3):
            self.send(report())
            deadline = time.time() + 5   # it is read after the answer
            while "program" not in self.rows()[0] and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual(self.browser.programmes.call_count, 1)

    def test_a_game_channel_is_the_hubs_channel_and_ends_after_it_is_gone(self):
        self.store_game(6000, streams=[{"provider": "fc1", "stream_id": "9"}])
        uid = "1000006000"
        self.drm("/%s/fairplay/manifest" % uid)
        self.assertEqual(self.send(dict(report("p"), id=uid))[0], 204)
        self.assertEqual(self.app.playing.rows()[0]["target"], ("channel", "900000000"))
        os.remove(os.path.join(self.store.data_dir, "sports-channels.json"))
        self.assertEqual(self.send(dict(report("p"), id=uid))[0], 404)
        self.assertEqual(self.send(dict(report("q"), id=uid))[0], 204)
        self.assertEqual((self.rows(), self.app.drm.held()), ([], []))

    def test_authenticated_streams_keep_individual_controls_with_a_dvr(self):
        self.store.update(lambda cfg: cfg["channels_dvr"].update(url="http://192.0.2.12:8089"))
        uuid = self.store.get()["channels"][0]["uuid"]
        cookie = auth.COOKIE + "=" + self.app.sessions.create(self.app.users.id_of("Sam"))
        ids = set()
        for headers in ({"Authorization": "Bearer " + self.token}, {"Cookie": cookie}):
            viewer = mock.MagicMock(viewer_id=None, viewer_user=None)
            viewer.iter_bytes.return_value = iter([b"G" * 188])
            self.app.hub.view = mock.Mock(return_value=(viewer, False))
            with remote():
                self.assertEqual(self.request("GET", "/stream/%s.ts" % uuid, headers=headers)[0], 200)
            self.assertEqual(viewer.viewer_user, "Sam", list(headers))
            self.assertRegex(viewer.viewer_id, "^[a-f0-9]{32}$")
            ids.add(viewer.viewer_id)
        self.assertEqual(len(ids), 2)

    def test_a_stream_is_its_devices(self):
        viewer = mock.MagicMock()
        viewer.iter_bytes.return_value = iter([b"G" * 188])
        self.app.hub.view = mock.Mock(return_value=(viewer, False))
        uuid = self.store.get()["channels"][0]["uuid"]
        self.assertEqual(self.request("GET", "/stream/%s.ts" % uuid, headers={"Authorization": "Bearer " + self.token})[0], 200)
        self.send(report(stream="ts"))
        self.assertEqual(viewer.device, self.app.playing.rows()[0]["device_id"])
        self.assertEqual(viewer.viewer_device, "Den TV")

    def test_a_late_report_of_the_play_before_leaves_the_new_one(self):
        self.drm("/3/fairplay/manifest")
        for sta in "pq":
            self.send(report(sta))
        self.drm("/3/fairplay/manifest")   # the channel again
        self.send(report("p"))             # of the first play
        self.assertNotIn("app", next(iter(self.app.drm._plays.values())))


class HistoryTests(unittest.TestCase):
    def test_in_memory_tracker_has_no_persisted_history(self):
        self.assertEqual(playing.Plays().history({"id": "one", "name": "TV"}, time.time(), 1), [])

    def test_daily_retention_and_revoked_devices(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            now = time.time()
            with sqlite3.connect(plays.history_path) as db:
                plays._setup(db)
                db.executemany("INSERT INTO plays(device, play, seen) VALUES (?, ?, ?)",
                               [("one", "old", now - 366 * 86400), ("one", "new", now), ("gone", "new", now)])
            devices = auth.Devices(folder)
            with open(devices.path, "w") as handle:
                handle.write("broken")
            devices.load()
            devices.on_removed = plays.prune
            with open(plays.history_path + ".pending", "w") as handle:
                handle.write("broken")
            with self.assertLogs("coax.playing", "WARNING"):
                plays.prune()
            self.assertFalse(os.path.exists(plays.history_path + ".pending"))
            self.assertTrue(os.path.exists(plays.history_path + ".pending.damaged-latest"))
            with sqlite3.connect(plays.history_path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM plays").fetchone()[0], 2)
            ident, _ = devices.create("Sam", "TV", "tv", "viewer")
            plays.prune()
            with sqlite3.connect(plays.history_path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM plays").fetchone()[0], 2)
                db.execute("UPDATE plays SET device=? WHERE device='gone'", (ident,))
            with open(plays.history_path + ".pending", "w") as handle:
                handle.write("broken again")
            with mock.patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("busy")), \
                    self.assertLogs("coax.playing", "WARNING"):
                devices.revoke(ident)
            self.assertEqual(sum(".pending.damaged-" in name for name in os.listdir(folder)), 1)
            self.assertTrue(os.path.exists(plays.history_path + ".pending"))
            playing.Plays(plays.history_path).prune()
            self.assertFalse(os.path.exists(plays.history_path + ".pending"))
            with sqlite3.connect(plays.history_path) as db:
                self.assertEqual(db.execute("SELECT device,play FROM plays").fetchall(), [("one", "new")])

    def test_failed_retry_file_write_keeps_removal_in_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News", playing.read(report("e", elapsed=30), str))
            with mock.patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("busy")), \
                    mock.patch("app.config.atomic_write", side_effect=OSError("read-only")), \
                    self.assertLogs("coax.playing", "WARNING") as warnings:
                plays.prune(["one"])
            self.assertIn("Cannot save pending device removals", " ".join(warnings.output))
            plays.prune()
            self.assertEqual(plays.history(device, time.time(), 1), [])

    def test_deferred_write_cannot_restore_history_after_revocation(self):
        with tempfile.TemporaryDirectory() as folder:
            devices = auth.Devices(folder)
            plays = playing.Plays(os.path.join(folder, "history.db"), devices.registered)
            devices.on_removed = plays.prune
            ident, token = devices.create("Sam", "TV", "tv", "viewer")
            device, writes = devices.lookup(token), []
            plays.note("Sam", device, "127.0.0.1", ("channel", "3"), "News",
                       playing.read(report(elapsed=60), str), defer=writes)
            self.assertFalse(os.path.exists(plays.history_path))
            devices.revoke(ident)
            writes[0]()
            self.assertFalse(os.path.exists(plays.history_path))
            self.assertEqual(plays.history(device, time.time() + playing.PLAY_FOR, 1), [])

    def test_storage_error_is_distinct_from_missing_history(self):
        plays = playing.Plays("history.db")
        with mock.patch("os.stat", side_effect=PermissionError("access denied")), self.assertRaises(playing.HistoryUnavailable):
            plays.history({"id": "one", "name": "TV"}, time.time(), 1)

    def test_temporary_disk_full_retries_a_final_report(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            with mock.patch("os.open", side_effect=OSError(errno.ENOSPC, "full")), self.assertLogs("coax.playing", "WARNING"):
                plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News", playing.read(report("e", elapsed=60), str))
            deadline = time.monotonic() + 5
            while not plays.history(device, time.time(), 1) and time.monotonic() < deadline:
                time.sleep(0.05)
            row, = plays.history(device, time.time(), 1)
            self.assertEqual(row["watched_s"], 60)

    def test_first_history_read_before_schema_commit_is_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            db = sqlite3.connect(plays.history_path)
            try:
                db.execute("BEGIN IMMEDIATE")
                plays._setup(db)
                self.assertEqual(plays.history(device, time.time(), 1), [])
                db.commit()
                db.execute("DROP TABLE plays")
                db.commit()
                with self.assertRaises(playing.HistoryUnavailable):
                    plays.history(device, time.time(), 1)
            finally:
                db.close()

    def test_final_report_retries_inline_if_no_worker_can_start(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            busy = sqlite3.OperationalError("busy")
            busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
            connect = sqlite3.connect
            with mock.patch.object(sqlite3, "connect", side_effect=[busy, connect(plays.history_path)]), \
                    mock.patch("threading.Thread.start", side_effect=RuntimeError("no threads")), \
                    self.assertLogs("coax.playing", "WARNING"):
                plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News", playing.read(report("e", elapsed=60), str))
            row, = plays.history(device, time.time(), 1)
            self.assertEqual(row["watched_s"], 60)

    def test_history_request_recovers_a_busy_final_write_after_worker_start_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            busy = sqlite3.OperationalError("busy")
            busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
            with mock.patch.object(sqlite3, "connect", side_effect=busy) as connect, \
                    mock.patch("threading.Thread.start", side_effect=RuntimeError("no threads")), \
                    self.assertLogs("coax.playing", "WARNING"):
                plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News", playing.read(report("e", elapsed=60), str))
            self.assertEqual(connect.call_count, 2)
            deadline = time.monotonic() + 5
            while not plays.history(device, time.time(), 1) and time.monotonic() < deadline:
                time.sleep(0.05)
            row, = plays.history(device, time.time(), 1)
            self.assertEqual(row["watched_s"], 60)

    def test_failed_worker_start_does_not_disable_future_retries(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            busy = sqlite3.OperationalError("busy")
            busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
            with mock.patch.object(sqlite3, "connect", side_effect=busy), \
                    mock.patch("threading.Thread.start", side_effect=[RuntimeError("no threads"), None]) as start, \
                    self.assertLogs("coax.playing", "WARNING"):
                for state in ("p", "e"):
                    plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News", playing.read(report(state, elapsed=60), str))
            self.assertEqual(start.call_count, 2)

    def test_busy_commit_retries_independently_of_playback_state(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            db = sqlite3.connect(plays.history_path)
            try:
                db.execute("PRAGMA journal_mode=DELETE")
                plays._setup(db)
                db.commit()
                db.execute("BEGIN")
                db.execute("SELECT * FROM plays").fetchall()  # allow BEGIN IMMEDIATE, block COMMIT
                with mock.patch.object(plays, "_retry_busy") as retry, self.assertLogs("coax.playing", "WARNING"):
                    plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News", playing.read(report("e", elapsed=60), str))
                retry.assert_called_once()
                key, row, retry_write = retry.call_args.args
                self.assertTrue(retry_write)
                self.assertFalse(row["totals"][3])
            finally:
                db.close()
            plays._remember(key, row, None, retry_write=False)
            self.assertEqual(plays.history(device, time.time(), 1)[0]["watched_s"], 60)

    def test_busy_database_retries_a_final_report_without_another_heartbeat(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            db = sqlite3.connect(plays.history_path)
            try:
                plays._setup(db)
                db.commit()
                db.execute("BEGIN IMMEDIATE")
                with self.assertLogs("coax.playing", "WARNING"):
                    plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News", playing.read(report("e", elapsed=60), str))
            finally:
                db.close()
            deadline = time.monotonic() + 5
            while not plays.history(device, time.time(), 1) and time.monotonic() < deadline:
                time.sleep(0.05)
            row, = plays.history(device, time.time(), 1)
            self.assertEqual(row["watched_s"], 60)

    def test_history_journal_inherits_private_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News", playing.read(report(), str))
            db = sqlite3.connect(plays.history_path)
            try:
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("UPDATE plays SET watched_s=30")
                self.assertEqual(os.stat(plays.history_path + "-journal").st_mode & 0o077, 0)
            finally:
                db.close()

    def test_failed_retries_do_not_add_to_viewing_totals(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            for channel in ("1", "2"):
                for state, elapsed in [("p", 30), ("f", 40), ("f", 60), ("e", 90)]:
                    if state == "p" and channel == "1":
                        continue
                    plays.note("Sam", device, "127.0.0.1", ("channel", channel), channel,
                               playing.read(report(state, play="example-" + channel, elapsed=elapsed), str))
            self.assertEqual(os.stat(plays.history_path).st_mode & 0o777, 0o600)
            row, = plays.history(device, time.time(), 1)
            self.assertEqual((row["channel_name"], row["watched_s"]), ("2", 30))

    def test_recovered_player_excludes_time_spent_retrying(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            for state, elapsed in [("p", 30), ("f", 40), ("p", 60), ("e", 90)]:
                plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News",
                           playing.read(report(state, elapsed=elapsed), str))
            row, = plays.history(device, time.time(), 1)
            self.assertEqual(row["watched_s"], 60)

    def test_old_history_is_upgraded_without_losing_totals(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            now = time.time()
            with sqlite3.connect(plays.history_path) as db:
                db.execute("""CREATE TABLE plays (
                    device TEXT, play TEXT, started REAL, seen REAL, finished INTEGER,
                    kind TEXT, channel_name TEXT, title TEXT, watched_s REAL, anchor REAL,
                    PRIMARY KEY(device, play))""")
                db.execute("PRAGMA user_version=1")
                db.execute("INSERT INTO plays VALUES (?, ?, ?, ?, 0, 'channel', 'News', NULL, 60, ?)",
                           ("one", PLAY + ":channel:1", now - 60, now, now))
            db.close()
            plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News", playing.read(report("f", elapsed=90), str))
            row, = plays.history(device, time.time() + playing.PLAY_FOR, 1)
            self.assertEqual(row["watched_s"], 60)

    def test_retry_after_restart_preserves_the_committed_total(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "history.db")
            device = {"id": "one", "name": "TV"}
            for state, elapsed in [("p", 60), ("f", 90), ("p", 120), ("e", 150)]:
                plays = playing.Plays(path)
                plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News",
                           playing.read(report(state, elapsed=elapsed), str))
            row, = plays.history(device, time.time(), 1)
            self.assertEqual(row["watched_s"], 90)

    def test_retry_includes_the_last_good_deferred_report(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            pending = []
            for state, elapsed in [("p", 30), ("p", 60), ("f", 90), ("e", 120)]:
                plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News",
                           playing.read(report(state, elapsed=elapsed), str), defer=pending if elapsed == 60 else None)
            pending[0]()
            row, = plays.history(device, time.time(), 1)
            self.assertEqual(row["watched_s"], 60)

    def test_long_write_outage_keeps_timing_with_and_without_elapsed(self):
        for explicit in (True, False):
            with self.subTest(explicit=explicit), tempfile.TemporaryDirectory() as folder:
                plays = playing.Plays(os.path.join(folder, "history.db"))
                device = {"id": "one", "name": "TV"}

                def send(state, seconds):
                    fields = {"elapsed": seconds} if explicit else {}
                    with mock.patch.object(time, "monotonic", return_value=seconds):
                        plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News",
                                   playing.read(report(state, **fields), str))

                for seconds in (0, 30, 60):
                    send("p", seconds)
                with mock.patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("busy")), \
                        self.assertLogs("coax.playing", "WARNING"):
                    send("f", 90)
                    for seconds in range(120, 2070, 30):
                        send("p", seconds)
                send("e", 2070)
                row, = plays.history(device, time.time(), 1)
                self.assertEqual(row["watched_s"], 2010)

    def test_pending_totals_match_replaying_each_report(self):
        for retry in (True, False):
            baseline = (1000, 540, 1600, retry, 60)
            samples = [(1630, None, "paused"), (1660, 660, "playing"), (1690, None, "error"),
                       (1720, 720, "playing"), (1750, 75, "playing"), (1780, None, "playing"),
                       (1810, 110, "error"), (1840, 150, "playing"), (1870, 180, "ended")]
            pending = playing._PendingTimes(samples[0])
            expected = playing.Plays._advance(baseline, samples[0])
            for sample in samples[1:]:
                pending.add(sample)
                expected = playing.Plays._advance(expected, sample)
                self.assertEqual(pending.restore(baseline), expected)

    def test_delayed_first_history_read_after_restart_keeps_baseline(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "history.db")
            device = {"id": "one", "name": "TV"}
            args = ("Sam", device, "127.0.0.1", ("channel", "1"), "News")
            with mock.patch.object(time, "time", return_value=5000), mock.patch.object(time, "monotonic", return_value=5000):
                playing.Plays(path).note(*args, playing.read(report(elapsed=600), str))
            plays = playing.Plays(path)
            for now in range(5030, 6921, 30):
                with mock.patch.object(time, "time", return_value=now), mock.patch.object(time, "monotonic", return_value=now):
                    plays.note(*args, playing.read(report(), str), defer=[] if now < 6920 else None)
            row, = plays.history(device, 7020, 1)
            self.assertEqual((row["started"], row["watched_s"]), (4400, 2520))

    def test_bad_history_never_blocks_reporting_and_limits_warnings(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            with open(plays.history_path, "wb") as handle:
                handle.write(b"damaged history database")
            with self.assertLogs("coax.playing", "WARNING") as warnings:
                for _ in range(2):
                    plays.note("Sam", {"id":"one", "name":"TV"}, "127.0.0.1", ("channel","3"), "News", playing.read(report(), str))
            self.assertEqual(len(warnings.output), 1)
            self.assertEqual(plays.rows()[0]["channel"], "News")

    def test_corrected_channel_name_survives_an_end_without_a_name(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "history.db")
            device = {"id": "one", "name": "TV"}
            for state, name in (("p", "Game 1"), ("p", "Final"), ("e", "")):
                plays = playing.Plays(path)
                plays.note("Sam", device, "127.0.0.1", ("channel", "1"), name, playing.read(report(state, elapsed=60), str))
            row, = plays.history(device, time.time(), 1)
            self.assertEqual(row["channel_name"], "Final")

    def test_game_removed_before_end_keeps_one_session_by_public_uid(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            for state, target, name in [("p", "game-1", "Final"), ("e", "12345", "")]:
                plays.note("Sam", device, "127.0.0.1", ("channel", target), name,
                           playing.read(report(state, elapsed=60), str), reported_id="12345")
            row, = plays.history(device, time.time() + playing.PLAY_FOR, 1)
            self.assertEqual((row["channel_name"], row["watched_s"]), ("Final", 60))

    def test_eviction_and_signout_only_remove_the_affected_devices(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(auth, "DEVICE_MAX", 1):
            devices = auth.Devices(folder)
            plays = playing.Plays(os.path.join(folder, "history.db"), devices.registered)
            devices.on_removed = plays.prune
            def tune(user):
                _, token = devices.create(user, "TV", "tv", "viewer")
                device = devices.lookup(token)
                plays.note(user, device, "127.0.0.1", ("channel", "3"), "News", playing.read(report("e", elapsed=60), str))
                return device
            first, other, second = tune("Sam"), tune("Lee"), tune("Sam")
            self.assertEqual(plays.history(first, time.time(), 1), [])
            self.assertEqual(len(plays.history(second, time.time(), 1)), 1)
            devices.end_user("Sam")
            self.assertEqual(plays.history(second, time.time(), 1), [])
            self.assertEqual(len(plays.history(other, time.time(), 1)), 1)

    def test_same_play_id_on_two_channels_keeps_separate_totals(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            for channel, elapsed in (("1", 30), ("2", 60)):
                plays.note("Sam", device, "127.0.0.1", ("channel", channel), channel, playing.read(report(elapsed=elapsed), str))
            rows = plays.history(device, time.time() + playing.PLAY_FOR, 1)
            self.assertEqual({r["channel_name"]: r["watched_s"] for r in rows}, {"1": 30, "2": 60})

    def test_short_tunes_and_multiple_titles(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            args = ("Sam", device, "127.0.0.1", ("channel", "3"))
            plays.note(*args, "News", playing.read(report("e", play="shortplay", elapsed=5), str))
            plays.note(*args, "News", playing.read(report(), str))
            for title in ("Morning", "Noon"):
                plays.set_program(*args[:3], PLAY, args[3], {"title": title, "end": 100})
                plays.note(*args, "News", playing.read(report(elapsed=20), str))
            plays.note(*args, "News", playing.read(report("e", elapsed=30), str))
            row, = plays.history(device, time.time(), 1)
            self.assertFalse(row["title"])
            self.assertEqual(row["watched_s"], 30)

    def test_live_play_is_hidden_until_the_silence_deadline(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            with mock.patch.object(time, "time", return_value=5000), mock.patch.object(time, "monotonic", return_value=50):
                plays.note("Sam", device, "127.0.0.1", ("channel", "1"), "News", playing.read(report(elapsed=60), str))
            self.assertEqual(plays.history(device, 5000 + playing.PLAY_FOR - 1, 1), [])
            row, = plays.history(device, 5000 + playing.PLAY_FOR, 1)
            self.assertEqual(row["watched_s"], 60)

    def test_clock_adjustment_does_not_inflate_a_continuous_play(self):
        device = {"id": "one", "name": "TV"}
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            for wall, mono, state in [(5000, 5, "p"), (5630, 35, "p"), (4900, 45, "e")]:
                with mock.patch.object(time, "time", return_value=wall), mock.patch.object(time, "monotonic", return_value=mono):
                    plays.note("Sam", device, "127.0.0.1", ("channel", "3"), "News", playing.read(report(state), str))
                if state == "p":
                    self.assertEqual(plays.history(device, wall, 1), [])
            saved = plays.history(device, 4900, 1)[0]
            self.assertEqual((saved["started"], saved["watched_s"]), (5000, 40))


    def test_account_rename_does_not_let_a_heartbeat_reopen_a_finished_play(self):
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            device = {"id": "one", "name": "TV"}
            args = (device, "127.0.0.1", ("channel", "3"), "News")
            deferred = []
            plays.note("Old", *args, playing.read(report(elapsed=0), str), defer=deferred)
            plays.note("New", *args, playing.read(report("e", elapsed=15), str))
            deferred[0]()
            self.assertEqual(plays.rows(), [])
            row, = plays.history(device, time.time(), 1)
            self.assertEqual(row["watched_s"], 15)

    def test_delayed_database_write_cannot_reopen_an_ended_play(self):
        device = {"id": "one", "name": "TV"}
        with tempfile.TemporaryDirectory() as folder:
            plays = playing.Plays(os.path.join(folder, "history.db"))
            args = ("Sam", device, "127.0.0.1", ("channel", "3"), "News")
            with mock.patch.object(plays, "_remember") as pending:
                plays.note(*args, playing.read(report("p"), str))
            plays.note(*args, playing.read(report("e", elapsed=60), str))
            plays._remember(*pending.call_args.args)
            self.assertEqual(plays.history(device, time.time(), 1)[0]["watched_s"], 60)

    def test_reports_after_restart_keep_or_correct_the_stored_start(self):
        device = {"id": "one", "name": "TV"}
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "history.db")
            def send(now, state, **fields):
                plays = playing.Plays(path)
                with mock.patch.object(time, "time", return_value=now), mock.patch.object(time, "monotonic", return_value=5):
                    plays.note("Sam", device, "127.0.0.1", ("channel", "3"), "News", playing.read(report(state, **fields), str))
                return next(iter(plays.history(device, now + playing.PLAY_FOR, 1)), None)

            send(5000, "p")
            resumed = send(5060, "p")
            self.assertEqual((resumed["started"], resumed["watched_s"]), (5000, 60))
            corrected = send(5100, "p", elapsed=3840)
            self.assertEqual((corrected["started"], corrected["watched_s"]), (1260, 3840))
            ended = send(5110, "e")
            self.assertEqual((ended["started"], ended["watched_s"]), (1260, 3850))
            self.assertEqual(send(9100, "p")["watched_s"], 3850 + playing.PLAY_FOR)


class ReadTests(unittest.TestCase):
    def test_only_active_clear_channel_reports_accept_a_fallback(self):
        for kind in ("channel", "recording"):
            for stream in playing.STREAMS:
                for sta in playing.STATES:
                    with self.subTest(kind=kind, stream=stream, sta=sta):
                        body = report(sta, kind=kind, stream=stream, fairplay_fallback=["direct timeout"])
                        eligible = kind == "channel" and stream in ("ts", "hls") and sta in ("s", "p", "r")
                        self.assertEqual(playing.fairplay_fallback(body, playing.read(body, str)),
                                         "direct timeout" if eligible else "")

    def test_a_wrong_figure_costs_only_itself(self):
        read = playing.read(report(elapsed=float("nan"), cmcd={"br": 10 ** 400, "tb": -1, "bl": float("inf"), "mtp": True, "ltc": 5}), str)
        self.assertEqual((read["quality"], "elapsed" in read), ({"ltc": 5}, False))


class JoinTests(unittest.TestCase):
    def play(self, ip="10.0.0.5", uid="3", stream="hls", **more):
        return dict({"target": ("channel", uid), "stream": stream, "client_ip": ip, "user": "Sam", "seconds": 5.0}, **more)

    def test_viewer_output_uses_the_player_then_the_actual_encoding_path(self):
        session = {"input": {"video": "H.264 · 1024x576 · 30 fps"}, "transcode": {"on": False, "profile": "off"}}
        home = {"viewer_user": "home-user"}
        self.assertEqual(playing.viewer_details(session, home), {"delivery": "passthrough", "resolution": "576p"})
        limited = dict(home, output_step="720p60, 4.5 Mbps")
        self.assertEqual(playing.viewer_details(session, limited), {"delivery": "transcode", "resolution": "576p"})
        session["transcode"] = {"on": True, "profile": "1080p60"}
        self.assertEqual(playing.viewer_details(session, home)["resolution"], "1080p")
        self.assertEqual(playing.viewer_details(session, limited)["resolution"], "720p")
        self.assertEqual(playing.viewer_details(session, dict(limited, app={"height": 480}))["resolution"], "480p")
        self.assertNotIn("resolution", playing.viewer_details(session, dict(limited, output_step="")))
        self.assertEqual(playing.viewer_details({"transcode": {"on": False}}, dict(limited, output_step="")),
                         {"delivery": "transcode"})
        self.assertEqual(playing.viewer_details(session, {"ip": "192.168.1.1"}), {})

    def test_a_clear_play_is_the_viewer_at_its_address(self):
        session = {"channel_id": 3, "clients": [{"ip": "10.0.0.9", "channel_id": 3}, {"ip": "10.0.0.5", "channel_id": 3}]}
        play = self.play()
        self.assertEqual(playing.join([play], [session]), [])
        self.assertEqual([c.get("app") for c in session["clients"]], [None, play])

    def test_a_device_that_reaches_coax_by_two_addresses_is_one_viewer(self):
        session = {"channel_id": 3, "clients": [{"ip": "10.0.0.5", "channel_id": 3, "device_id": "d2"},
                                                {"ip": "192.168.1.2", "channel_id": 3, "device_id": "d1"}]}
        play, other = self.play(device_id="d1"), self.play(device_id="d3")   # d3 at d2's address: a viewer of its own
        self.assertEqual(playing.join([other, play], [session]), [])
        self.assertEqual([(c["ip"], c.get("app") is play) for c in session["clients"]],
                         [("10.0.0.5", False), ("192.168.1.2", True), ("10.0.0.5", False)])
        self.assertIs(session["clients"][2]["app"], other)
        self.assertNotIn("device_id", str(session))

    def test_two_at_one_address(self):
        session = {"channel_id": 3, "clients": [{"ip": "10.0.0.5", "channel_id": 3}]}
        a, b = self.play(), self.play(user="Mia")
        self.assertEqual(playing.join([a, b], [session]), [])
        self.assertEqual([c["app"]["user"] for c in session["clients"]], ["Sam", "Mia"])

    def test_a_channel_on_another_channels_session(self):
        session = {"channel_id": 1, "clients": [{"ip": "10.0.0.9", "channel_id": 1}, {"ip": "10.0.0.8", "channel_id": 3}]}
        self.assertEqual(playing.join([self.play()], [session]), [])
        self.assertEqual((session["clients"][2]["channel_id"], len(session["clients"])), (3, 3))

    def test_the_rest_has_its_own_card(self):
        session = {"channel_id": 3, "clients": [{"ip": "10.0.0.5", "channel_id": 3}]}
        plays = [self.play(stream="fairplay"), self.play(target=("recording", "0" * 32)), self.play(uid="4")]
        self.assertEqual(playing.join(plays, [session]), plays)
        self.assertEqual(len(session["clients"]), 1)

    def test_a_viewer_has_a_limit(self):
        plays = playing.Plays()
        for i in range(playing.PER_VIEWER + 3):
            plays.note("Sam", None, "10.0.0.5", ("channel", "3"), "One", playing.read(report(play="play-%04d" % i), str))
        self.assertEqual(len(plays.rows()), playing.PER_VIEWER)
