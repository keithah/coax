"""Channels DVR monitor: activity parsing, sessions, the DVR card, device reads, actions and history, against the
fixtures in tests/fixtures/dvrmon (no network)."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app import dvrmon  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "dvrmon")
NOW = 1797114000


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return json.load(f)


PATHS = {"/dvr": "dvr.json", "/dvr/activity": "dvr_activity.json", "/dvr/clients/info": "clients_info.json",
         "/devices": "devices.json", "/dvr/guide/channels": "guide_channels.json",
         "/devices/ANY/guide/now": "guide_now.json", "/api/v1/jobs": "api_v1_jobs.json", "/dvr/jobs": "dvr_jobs.json"}


class Fake:
    """A Channels DVR and its LAN devices answering from the fixtures."""

    def __init__(self):
        self.now = NOW
        self.data = {p: fixture(f) for p, f in PATHS.items()}
        self.calls, self.device_calls, self.posts = [], [], []
        self.devices = {"192.168.1.40": fixture("device_status_live.json"),
                        "192.168.1.41": fixture("device_status_file.json")}
        self.fail = None

    def dvr(self, method, path):
        self.calls.append((method, path))
        if self.fail and method == "GET" and path == "/dvr":
            raise RuntimeError(self.fail)
        if method != "GET":
            return {}
        return json.loads(json.dumps(self.data[path]))

    def device_get(self, ip, path, timeout):
        self.device_calls.append((ip, path))
        if ip not in self.devices:
            raise OSError("timed out")
        return self.devices[ip]

    def device_post(self, ip, path, timeout):
        self.posts.append((ip, path))


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.fake = Fake()
        self.mon = self.make()

    def make(self):
        return dvrmon.Monitor(self.dir, self.fake.dvr, device_get=self.fake.device_get,
                              device_post=self.fake.device_post, clock=lambda: self.fake.now)

    def playing(self):
        return {p["key"]: p for p in self.mon.snapshot()["now_playing"]}

    def lines(self):
        path = os.path.join(self.dir, "dvr-history.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f]


class ParseTests(unittest.TestCase):
    def test_repeated_observations_resolve_only_when_the_addresses_agree(self):
        a = {"hostname": "Den", "local_ip": "192.168.1.2", "seen_from": "local", "seen_at": 1}
        b = dict(a, seen_at=2)
        self.assertEqual(dvrmon.match_client("", a["local_ip"], [a, b]), b)
        self.assertEqual(dvrmon.match_client("Den", "", [a, b]), b)
        self.assertEqual(dvrmon.match_client("", a["local_ip"], [a, dict(b, hostname="Other")]), {})

    def test_an_alias_cannot_select_another_devices_stop_address(self):
        a = {"hostname": "A", "alias": "Room", "local_ip": "192.168.1.2", "seen_from": "local"}
        b = dict(a, hostname="B", local_ip="192.168.1.3")
        self.assertEqual(dvrmon.match_client("Room", "", [a]), a)
        for clients in ([a, b], [b, a], [a, dict(b, hostname="Room", alias="")]):
            self.assertEqual(dvrmon.match_client("Room", "", clients), {})
            self.assertEqual(dvrmon.match_client("Room", a["local_ip"], clients), a)

    def test_activity_lines(self):
        act = fixture("dvr.json")["activity"]
        p = {k: dvrmon.parse_activity(k, t) for k, t in act.items()}
        live = p["7-ch63-dM3U-coaxmain-55fc9e342c5c"]
        self.assertEqual((live["kind"], live["channel"], live["client"], live["ip"]), ("live", "63", "Den Streamer", ""))
        ts = p["3-stream-107AD491-2.1-192.168.1.40"]
        self.assertEqual((ts["kind"], ts["channel"], ts["channel_name"], ts["client"], ts["ip"]),
                         ("live", "2.1", "KTVU", "Living Room", "192.168.1.40"))
        f = p["6-file-5938-192.168.1.41"]
        self.assertEqual((f["kind"], f["file_id"], f["ip"], f["client"], f["position"]),
                         ("recording", "5938", "192.168.1.41", "Bedroom", 255.0))
        self.assertEqual((f["title"], f["show"], f["season"], f["episode"], f["episode_title"]),
                         ("Raccoon Network Late Show", "Raccoon Network Late Show", 3, 7, "Trash Panda Tuesday"))
        # the web player's text names a client, but the key decides: it has no name of its own
        w = p["8-file5939-ip192.168.1.77"]
        self.assertEqual((w["kind"], w["client"], w["ip"], w["title"], w["position"]),
                         ("web", "Web browser", "192.168.1.77", "Cat Courtroom", 3723.0))
        j = p["0-job-1797112800-ch1003"]
        self.assertEqual((j["kind"], j["job_id"], j["channel"], j["title"]),
                         ("job", "1797112800-ch1003", "1003", "Cat Courtroom"))
        self.assertIsNone(dvrmon.parse_activity("9-something", "Idle"))

    def test_text_stripping(self):
        a = dvrmon.parse_activity("4-file-1-10.0.0.2",
                                  "Watching video Movie (2) from Den (2) (Transcoder (h264 (cuda)): 1m) at 2m: buf=1%")
        self.assertEqual((a["client"], a["position"], a["kind"], a["title"]), ("Den (2)", 120.0, "video", "Movie (2)"))
        w = dvrmon.parse_activity("5-ch2.1-dANY-ip192.168.1.77", "Watching ch2.1 from x: buf=0%")
        self.assertEqual((w["kind"], w["channel"], w["client"]), ("web", "2.1", "Web browser"))

    def test_brands(self):
        got = {c["hostname"]: dvrmon.brand(c["device"], c["platform"], c["machine_id"])
               for c in fixture("clients_info.json")}
        self.assertEqual(got, {"Den Streamer": "android", "Living Room": "appletv", "Bedroom": "firetv",
                               "iPad": "mac", "Office": "googletv"})
        self.assertEqual(dvrmon.brand("iPad8,6", "iPadOS 27", "72592CB8-DC7E-444B-BAC1-7C6AD0D36A39"), "ipad")
        self.assertEqual(dvrmon.brand("iPhone15,2", "iOS 27"), "iphone")

    def test_private_and_clean(self):
        self.assertFalse(dvrmon.private_ip("203.0.113.9"))   # ipaddress calls documentation ranges private
        self.assertFalse(dvrmon.private_ip("127.0.0.1"))
        self.assertTrue(dvrmon.private_ip("172.20.1.1"))
        self.assertEqual(dvrmon.clean("failed GET https://h/p?token=x: 500"), "failed GET <url> 500")


class PollTests(Base):
    def test_registry_does_not_use_client_ids_from_a_previous_dvr(self):
        self.mon._source = "old"
        self.mon.source = lambda: "old"
        self.mon._cache["clients"] = (100, [{"id": "a", "hostname": "TV", "alias": "Den"}])
        self.assertEqual(self.mon.registry(), ({"TV": "Den"}, {"TV": "a"}))
        self.mon.source = lambda: "new"
        self.assertEqual(self.mon.registry(), ({}, {}))

    def test_repeated_client_without_address_requires_a_stable_id(self):
        row = {"id": "abc", "hostname": "Room", "platform": "tvOS"}
        self.assertEqual(dvrmon.match_client("Room", "", [row, dict(row)]), row)
        self.assertEqual(dvrmon.match_client("Room", "", [row, dict(row, id="def")]), {})
        self.assertEqual(dvrmon.match_client("Room", "", [dict(row, id="")] * 2), {})

    def test_failed_client_read_keeps_a_concurrent_rename(self):
        self.mon._cache["clients"] = (0, [{"id": "a", "hostname": "TV", "alias": "Before"}])
        def read(method, path):
            self.mon.renamed("a", "After")
            raise OSError("offline")
        self.mon.dvr = read
        self.assertEqual(self.mon._read("clients", 1)[0]["alias"], "After")
        self.assertEqual(self.mon._cached("clients")[0]["alias"], "After")
        self.assertEqual(self.mon._client_reads, [])

    def test_rename_during_first_client_read_preserves_other_clients(self):
        def read(method, path):
            self.mon.renamed("a", "After")
            return [{"id": "a", "hostname": "TV"}, {"id": "b", "hostname": "Pad"}]
        self.mon.dvr = read
        rows = self.mon._read("clients", 1)
        self.assertEqual([c["hostname"] for c in rows], ["TV", "Pad"])
        self.assertEqual(rows[0]["alias"], "After")
        self.assertEqual(self.mon._cached("clients"), rows)

    def test_rename_during_a_client_read_wins(self):
        stale = [{"id": "a", "hostname": "TV", "alias": "Before"}]
        self.mon._cache["clients"] = (0, stale)
        def read(method, path):
            self.mon.renamed("a", "After")
            return stale
        self.mon.dvr = read
        self.assertEqual(self.mon._read("clients", 1)[0]["alias"], "After")
        self.assertEqual(self.mon._cached("clients")[0]["alias"], "After")

    def test_snapshot_while_watched(self):
        self.mon.touch()
        self.mon.poll()
        snap = self.mon.snapshot()
        self.assertTrue(snap["enabled"])
        self.assertFalse(snap["stale"])
        p = self.playing()
        self.assertEqual(len(p), 4)
        den = p["7-ch63-dM3U-coaxmain-55fc9e342c5c"]
        self.assertEqual((den["brand"], den["ip"], den["stoppable"], den["title"], den["episode_title"],
                          den["channel_name"], den["delivery"], den["resolution"]),
                         ("android", "203.0.113.9", False, "Raccoon Network Late Show", "Trash Panda Tuesday",
                          "Raccoon Network HD", "remux", "1080p"))
        self.assertEqual((den["position"], den["duration"], den["logo"], den["art"]),
                         (600, 1800, "/api/dvr/art/logo/63", "/api/dvr/art/airing/63?t=%d" % (NOW - 600)))
        lr = p["3-stream-107AD491-2.1-192.168.1.40"]
        self.assertEqual((lr["brand"], lr["stoppable"], lr["title"], lr["episode_title"], lr["position"],
                          lr["paused"]), ("appletv", True, "College Basketball", "Northwestern at Michigan", 2400, False))
        bed = p["6-file-5938-192.168.1.41"]
        self.assertEqual((bed["brand"], bed["paused"], bed["position"], bed["duration"], bed["art"]),
                         ("firetv", True, 255.4, 1800.0, "/api/dvr/art/file/5938"))
        web = p["8-file5939-ip192.168.1.77"]
        self.assertEqual((web["client"], web["brand"], web["stoppable"]), ("Web browser", "web", False))
        # only private, non-web addresses are asked
        self.assertEqual(sorted(ip for ip, _ in self.fake.device_calls), ["192.168.1.40", "192.168.1.41"])

    def test_card(self):
        self.mon.poll()
        snap = self.mon.snapshot()
        self.assertEqual([r["id"] for r in snap["recording"]], ["1797112800-ch1003"])
        rec = snap["recording"][0]
        self.assertEqual((rec["title"], rec["channel_name"], rec["start"], rec["end"], rec["series"]),
                         ("Cat Courtroom", "Cat Courtroom TV", 1797112800, 1797115800, False))
        self.assertEqual([(u["id"], u["series"]) for u in snap["upcoming"]],
                         [("1797121800-ch63", True), ("1797130800-ch2.1", False)])
        self.assertEqual(snap["upcoming"][0]["art"], "/api/dvr/art/job/1797121800-ch63")
        self.assertEqual(snap["tuners"], {"in_use": 3, "total": 10, "sources": [
            {"name": "HDHomeRun QUATRO", "total": 4, "in_use": 1}, {"name": "Coax", "total": 6, "in_use": 2}]})
        self.assertEqual(snap["disk"], {"free": 122253193216, "total": 210241560576})

    def test_no_device_reads_unless_watched(self):
        # Live sessions still read the current programs, so history can name them with Status closed.
        self.mon.poll()
        self.assertEqual(self.fake.device_calls, [])
        self.assertIn(("GET", "/devices/ANY/guide/now"), self.fake.calls)
        self.fake.data["/dvr/activity"] = {"streams": []}
        self.fake.calls.clear()
        self.fake.now = NOW + 120
        self.mon.poll()
        self.assertNotIn(("GET", "/devices/ANY/guide/now"), self.fake.calls)

    def test_device_backoff(self):
        del self.fake.devices["192.168.1.40"]
        self.mon.touch()
        self.mon.poll()
        for t in (10, 20, 30):
            self.fake.now = NOW + t
            self.mon.touch()
            self.mon.poll()
        self.assertEqual(self.fake.device_calls.count(("192.168.1.40", "/api/status")), 1)
        self.fake.now = NOW + 60
        self.mon.touch()
        self.mon.poll()
        self.assertEqual(self.fake.device_calls.count(("192.168.1.40", "/api/status")), 2)

    def test_device_answer_for_another_episode_is_ignored(self):
        self.fake.devices["192.168.1.41"]["now_playing"]["episode_number"] = 8
        self.mon.touch()
        self.mon.poll()
        bed = self.playing()["6-file-5938-192.168.1.41"]
        self.assertEqual((bed["paused"], bed["position"], bed["duration"]), (False, 255.0, None))

    def test_file_pause_inferred_and_position_carried(self):
        key = "6-file-5938-192.168.1.41"
        self.mon.poll()
        self.fake.now = NOW + 5
        self.assertEqual(self.playing()[key]["position"], 260.0)   # carried forward between reads
        self.fake.now = NOW + 10
        self.fake.data["/dvr"]["activity"][key] = self.fake.data["/dvr"]["activity"][key].replace("4m15s", "4m25s")
        self.mon.poll()
        self.assertEqual(self.playing()[key]["position"], 265.0)   # never back
        self.fake.now = NOW + 20
        self.mon.poll()
        self.assertFalse(self.playing()[key]["paused"])
        self.fake.now = NOW + 25
        self.assertEqual(self.playing()[key]["position"], 275.0)   # capped at one poll of carry
        self.fake.now = NOW + 30                                    # unchanged for 20 s
        self.mon.poll()
        p = self.playing()[key]
        self.assertEqual((p["paused"], p["position"]), (True, 265.0))

    def test_failed_read_keeps_last_snapshot(self):
        self.mon.poll()
        self.fake.fail = "could not reach https://dvr.lan:8089/x?token=abc"
        with self.assertLogs("coax.dvrmon", "INFO") as logs:
            self.fake.now += 10
            self.mon.poll()
            self.fake.now += 10
            self.mon.poll()
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("token", logs.output[0])
        snap = self.mon.snapshot()
        self.assertTrue(snap["stale"])
        self.assertEqual(snap["error"], "could not reach <url>")
        self.assertEqual(len(snap["now_playing"]), 4)
        self.assertEqual(snap["at"], NOW)

    def test_answer_that_is_not_json_is_a_failed_read(self):
        # channels_dvr._call returns the text of a non-JSON answer: a proxy login page must not crash the pass.
        self.fake.data["/dvr"] = self.fake.data["/dvr/guide/channels"] = "<html>login</html>"
        with self.assertLogs("coax.dvrmon", "INFO"):
            self.mon.poll()
        self.assertEqual(self.mon.snapshot()["error"], "the answer is not Channels DVR's")
        self.fake.data["/dvr"] = fixture("dvr.json")
        self.mon.poll()
        snap = self.mon.snapshot()
        self.assertEqual(snap["error"], "")
        self.assertEqual(len(snap["now_playing"]), 4)

    def test_thread_survives_a_failing_pass(self):
        passes = []

        def poll():
            passes.append(1)
            if len(passes) == 1:
                raise OSError("disk full")
            self.mon.stop()
        self.mon.poll = poll
        with mock.patch.object(dvrmon, "POLL", 0.01), self.assertLogs("coax.dvrmon", "ERROR"):
            self.mon.start().join(2)
        self.assertEqual(len(passes), 2)

    def test_device_calls_follow_no_redirects(self):
        with mock.patch("requests.get") as get, mock.patch("requests.post") as post:
            resp = mock.Mock(spec=["iter_content", "close", "raise_for_status"])
            resp.iter_content.return_value = [b'{"status": ', b'"playing"}']
            get.return_value.__enter__.return_value = resp
            self.assertEqual(dvrmon._http_get("192.168.1.40", "/api/status", 1), {"status": "playing"})
            dvrmon._http_post("192.168.1.40", "/api/stop", 1)
        self.assertIs(get.call_args.kwargs["allow_redirects"], False)
        self.assertIs(post.call_args.kwargs["allow_redirects"], False)

    def test_art_source(self):
        self.mon.touch()
        self.mon.poll()
        self.assertEqual(self.mon.art_source("logo", "1003"), "/dvr/uploads/12/content")
        self.assertEqual(self.mon.art_source("airing", "2.1"), "https://tmsimg.fancybits.co/assets/p1_h3_aa.jpg")
        self.assertEqual(self.mon.art_source("job", "1797121800-ch63"), "https://tmsimg.fancybits.co/assets/p2_h3_aa.jpg")
        self.assertEqual(self.mon.art_source("file", "5938"), "/dvr/files/5938/preview.jpg")
        self.assertIsNone(self.mon.art_source("file", "../x"))
        self.assertIsNone(self.mon.art_source("logo", "999"))


class HistoryTests(Base):
    def test_sessions_close_after_two_missed_polls(self):
        act = self.fake.data["/dvr"]["activity"]
        self.mon.poll()
        self.fake.now = NOW + 15
        act["9-file-77-192.168.1.41"] = "Watching video Short from Bedroom at 1s"   # seen once only
        self.mon.poll()
        self.fake.now = NOW + 25
        del act["6-file-5938-192.168.1.41"]
        del act["9-file-77-192.168.1.41"]
        self.mon.poll()
        self.assertEqual(self.lines(), [])
        self.fake.now = NOW + 35
        self.mon.poll()
        rows = self.lines()
        self.assertEqual([r["key"] for r in rows], ["6-file-5938-192.168.1.41"])   # the 5 s one is not written
        r = rows[0]
        self.assertEqual((r["started"], r["ended"], r["client"], r["brand"], r["title"], r["season"]),
                         (NOW, NOW + 15, "Bedroom", "firetv", "Raccoon Network Late Show", 3))
        self.assertNotIn("7-ch63-dM3U-coaxmain-55fc9e342c5c", [x["key"] for x in rows])
        h = self.mon.history(days=1)
        self.assertEqual((h["total"], h["stats"]["sessions"], h["stats"]["devices"]), (1, 1, 1))
        self.assertEqual(h["devices"], [{"name": "Bedroom", "brand": "firetv"}])

    def test_a_channel_left_on_gets_a_history_row_per_program(self):
        key = "7-ch63-dM3U-coaxmain-55fc9e342c5c"
        row = next(r for r in self.fake.data["/devices/ANY/guide/now"] if r["Channel"]["Number"] == "63")
        first = row["Airings"][0]
        end = first["Time"] + first["Duration"]
        row["Airings"].append(dict(first, Time=end, Duration=1800, Title="Cat Courtroom"))
        self.mon.poll()
        self.fake.now = end + 5
        self.mon.poll()
        rows = [r for r in self.lines() if r["key"] == key]
        self.assertEqual([(r["title"], r["started"], r["ended"]) for r in rows],
                         [("Raccoon Network Late Show", NOW, end + 5)])
        self.assertEqual(self.playing()[key]["title"], "Cat Courtroom")
        self.fake.now = end + 300
        self.mon.poll()
        self.fake.data["/dvr"]["activity"].pop(key)
        self.fake.now = end + 600
        for _ in range(dvrmon.CLOSE_AFTER):
            self.mon.poll()
        rows = [r for r in self.lines() if r["key"] == key]
        self.assertEqual([(r["title"], r["started"]) for r in rows],
                         [("Raccoon Network Late Show", NOW), ("Cat Courtroom", end + 5)])

    def test_programs_ending_on_channels_nobody_watches_do_not_cause_reads(self):
        # A big source has a program ending somewhere every few seconds: only the watched channels' ends matter.
        rows = self.fake.data["/devices/ANY/guide/now"]
        rows += [{"Channel": {"Number": str(1000 + i)}, "Airings": [{"Time": NOW - 60, "Duration": 60 + 2 * i,
                                                                      "Title": "Filler %d" % i}]} for i in range(300)]
        for t in range(0, 600, int(dvrmon.POLL)):
            self.fake.now = NOW + t
            self.mon.poll()
        reads = self.fake.calls.count(("GET", "/devices/ANY/guide/now"))
        self.assertLessEqual(reads, 600 // int(dvrmon.TTL["now"]) + 2, reads)

    def test_clearing_the_dvr_closes_open_sessions(self):
        self.mon.poll()
        self.fake.now = NOW + 20
        self.mon.poll()
        self.fake.now = NOW + 30
        self.mon.enabled = lambda: False
        self.mon.poll()
        self.assertEqual({r["ended"] for r in self.lines()}, {NOW + 20})
        self.assertEqual(len(self.lines()), 4)
        self.assertEqual(self.mon.snapshot()["now_playing"], [])

    def test_history_reader_waits_for_an_append(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        row = dict(started=NOW, ended=NOW + 60)
        attempted = threading.Event()
        lock = self.mon._file_lock

        class ReaderLock:
            def __enter__(self):
                attempted.set()
                lock.acquire()

            def __exit__(self, *args):
                lock.release()

        with ThreadPoolExecutor(1) as pool, mock.patch.object(self.mon, "_file_lock", ReaderLock()):
            with lock, open(self.mon.history_path, "w", encoding="utf-8") as f:
                f.write("{")
                f.flush()
                read = pool.submit(self.mon._load)
                self.assertTrue(attempted.wait(2))
                self.assertFalse(read.done())
                f.write(json.dumps(row)[1:] + "\n")
            self.assertEqual(read.result(timeout=2), [row])

    def test_failed_history_write_is_kept_and_retried_once(self):
        self.mon.poll()
        self.fake.now = NOW + 20
        self.mon.poll()
        self.mon.enabled = lambda: False
        write = self.mon._write
        self.mon._write = mock.Mock(side_effect=OSError("disk full"))
        with self.assertLogs("coax.dvrmon", "INFO"):
            self.mon.poll()   # the DVR was cleared while the disk is full
        with open(os.path.join(self.dir, "cache", "dvr-open.json"), encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)), 4)
        self.mon._write = write
        self.mon.poll()
        self.assertEqual(len(self.lines()), 4)
        with open(os.path.join(self.dir, "cache", "dvr-open.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {})   # written now: a restart must not write them again
        self.make()
        self.assertEqual(len(self.lines()), 4)

    def test_restore_closes_open_sessions_at_last_seen(self):
        self.mon.poll()
        self.fake.now = NOW + 40
        self.mon.poll()   # 40 s after the first save: written again
        self.fake.now = NOW + 3600
        self.make()
        rows = {r["key"]: r for r in self.lines()}
        self.assertEqual(len(rows), 4)
        self.assertEqual({r["ended"] for r in rows.values()}, {NOW + 40})
        self.assertFalse(os.path.exists(os.path.join(self.dir, "cache", "dvr-open.json")))

    def test_restore_skips_a_session_already_in_history(self):
        self.mon.poll()
        self.fake.now = NOW + 40
        self.mon.poll()   # checkpointed open at NOW + 40
        open_path = os.path.join(self.dir, "cache", "dvr-open.json")
        with open(open_path, encoding="utf-8") as f:
            records = list(json.load(f).values())
        self.fake.now = NOW + 50
        self.mon.enabled = lambda: True
        self.mon._flush([dict(r, ended=NOW + 50) for r in records], {})   # the append lands...
        with open(open_path, "w", encoding="utf-8") as f:   # ...but the checkpoint replacement is lost
            json.dump({r["key"]: dict(r, ended=NOW + 50) for r in records}, f)
        self.make()
        self.assertEqual(len(self.lines()), len(records))   # not written twice

    def test_restore_keeps_records_whose_write_fails(self):
        self.mon.poll()
        self.fake.now = NOW + 40
        self.mon.poll()
        open_path = os.path.join(self.dir, "cache", "dvr-open.json")
        write = self.mon._write
        self.mon._write = mock.Mock(side_effect=OSError("disk full"))
        with self.assertLogs("coax.dvrmon", "INFO"):
            self.mon._restore()   # the checkpoint keeps them, so the next start retries
        self.assertTrue(os.path.exists(open_path))
        self.mon._write = write
        self.make()   # the next start writes them, once only
        self.assertEqual(len(self.lines()), 4)
        self.assertFalse(os.path.exists(open_path))

    def test_prune_and_query(self):
        day = 86400
        rows = [{"key": "a", "kind": "live", "title": "Old", "client": "Den", "brand": "android", "started": NOW - 366 * day,
                 "ended": NOW - 366 * day + 60, "watched_s": 60},
                {"key": "b", "kind": "live", "title": "News", "channel": "2.1", "channel_name": "KTVU",
                 "client": "Living Room", "brand": "appletv", "started": NOW - 2 * day, "ended": NOW - 2 * day + 3600,
                 "watched_s": 3600},
                {"key": "c", "kind": "recording", "title": "Cat Courtroom", "show": "", "channel": "1003",
                 "client": "Bedroom", "brand": "firetv", "started": NOW - 3600, "ended": NOW - 1800, "watched_s": 1800}]
        with open(os.path.join(self.dir, "dvr-history.jsonl"), "w", encoding="utf-8") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
            f.write("5\n")     # valid JSON that is no record: skipped, never stops the monitor
        self.make()
        self.assertEqual([r["key"] for r in self.lines()], ["b", "c"])
        h = self.mon.history(days=7)
        self.assertEqual(([s["key"] for s in h["sessions"]], h["stats"]["hours"], h["stats"]["top_channel"]),
                         (["c", "b"], 1.5, "KTVU"))
        self.assertEqual(len(h["stats"]["per_day"]), 8)   # 7 x 24 h touch 8 calendar days
        self.assertEqual(sum(d["hours"] for d in h["stats"]["per_day"]), 1.5)
        self.assertEqual(h["stats"]["top_devices"][0], {"name": "Living Room", "hours": 1.0, "sessions": 1,
                                                        "brand": "appletv"})
        self.assertEqual([s["key"] for s in self.mon.history(days=7, device="Bedroom")["sessions"]], ["c"])
        self.assertEqual([s["key"] for s in self.mon.history(days=7, q="ktvu")["sessions"]], ["b"])
        self.assertEqual(self.mon.history(days=1)["total"], 1)


class SignalTests(Base):
    def test_a_tuner_channel_has_its_signal_and_history_never_does(self):
        key = "3-stream-107AD491-2.1-192.168.1.40"
        stream = next(s for s in self.fake.data["/dvr/activity"]["streams"] if s["key"] == key)
        stream["tuner"]["signal"] = {"strength": {"last": 100}, "quality": {"last": 73}, "symbol": {"last": 100},
                                     "recent_signal_err_pct": 0}
        self.mon.poll()
        self.fake.now += 20
        self.mon.poll()
        self.assertNotIn("signal", self.playing()[key])
        # A fresh sample can have the same last value.
        stream["tuner"]["signal"] = dict(stream["tuner"]["signal"], quality={"last": 73, "count": 2})
        self.fake.now += 10
        self.mon.poll()
        playing = self.playing()
        self.assertEqual(playing[key]["signal"],
                         {"strength": 100, "quality": 73, "symbol": 100, "recent_err": 0, "at": self.fake.now})
        self.assertEqual([p for p in playing.values() if "signal" in p], [playing[key]])
        self.fake.fail, self.fake.now = "down", self.fake.now + 25
        self.mon.poll()
        self.assertNotIn("signal", self.playing()[key])   # the kept session, not its old figures
        self.fake.fail, self.fake.data["/dvr"] = None, {"activity": {}}
        for _ in range(dvrmon.CLOSE_AFTER):
            self.fake.now += 10
            self.mon.poll()
        self.assertTrue(self.lines())
        self.assertNotIn("signal", json.dumps(self.lines()))


class ActionTests(Base):
    def test_job_actions(self):
        mon = self.mon
        mon.job_action("1797121800-ch63", "skip")
        self.assertEqual(self.fake.calls[-1], ("PUT", "/dvr/jobs/1797121800-ch63/skip"))
        mon.job_action("1797130800-ch2.1", "cancel")
        self.assertEqual(self.fake.calls[-1], ("DELETE", "/dvr/jobs/1797130800-ch2.1"))
        mon.job_action("1797112800-ch1003", "stop")
        self.assertEqual(self.fake.calls[-1], ("DELETE", "/dvr/jobs/1797112800-ch1003"))
        for job, op, status in (("1797130800-ch2.1", "skip", 409), ("1797121800-ch63", "cancel", 409),
                                ("1797121800-ch63", "stop", 409), ("1797112800-ch1003", "cancel", 409),
                                ("1797000000-ch9", "skip", 404), ("../x", "skip", 400),
                                ("1797121800-ch63", "delete", 400)):
            with self.assertRaises(dvrmon.MonitorError) as cm:
                mon.job_action(job, op)
            self.assertEqual(cm.exception.status, status, (job, op))
        self.assertNotIn(("PUT", "/dvr/jobs/../x/skip"), self.fake.calls)

    def test_series_check_reads_jobs_fresh(self):
        self.mon.poll()   # caches /dvr/jobs
        self.fake.data["/dvr/jobs"][2]["RuleID"] = "88"
        self.mon.job_action("1797130800-ch2.1", "skip")
        self.assertEqual(self.fake.calls[-1], ("PUT", "/dvr/jobs/1797130800-ch2.1/skip"))

    def test_dvr_refusal_text_has_no_url(self):
        def refuse(method, path):
            if method != "GET":
                raise RuntimeError("500 from http://dvr:8089/dvr/jobs?x=1")
            return self.fake.dvr(method, path)
        self.mon.dvr = refuse
        with self.assertRaises(dvrmon.MonitorError) as cm:
            self.mon.job_action("1797121800-ch63", "skip")
        self.assertNotIn("http", str(cm.exception))

    def test_stop_playback(self):
        self.mon.poll()
        self.mon.stop_playback("6-file-5938-192.168.1.41")
        self.assertEqual(self.fake.device_calls[-1], ("192.168.1.41", "/api/status"))
        self.assertEqual(self.fake.posts, [("192.168.1.41", "/api/stop")])
        for key, status in (("8-file5939-ip192.168.1.77", 400), ("7-ch63-dM3U-coaxmain-55fc9e342c5c", 400),
                            ("nope", 404)):
            with self.assertRaises(dvrmon.MonitorError) as cm:
                self.mon.stop_playback(key)
            self.assertEqual(cm.exception.status, status)
        del self.fake.devices["192.168.1.40"]
        with self.assertRaises(dvrmon.MonitorError) as cm:
            self.mon.stop_playback("3-stream-107AD491-2.1-192.168.1.40")
        self.assertEqual(cm.exception.status, 502)
        self.assertEqual(len(self.fake.posts), 1)
        self.assertNotIn("203.0.113.9", [ip for ip, _ in self.fake.device_calls])
        # A file's title from its name need not equal the app's: without an earlier match, Stop still goes through.
        status = self.fake.devices["192.168.1.41"]
        self.fake.devices["192.168.1.41"] = dict(status, now_playing={"title": "Other"})
        self.mon.stop_playback("6-file-5938-192.168.1.41")
        self.assertEqual(len(self.fake.posts), 2)
        # Matched on the last read, then another title: the device moved on, nothing is stopped.
        self.fake.devices["192.168.1.41"] = status
        self.mon.touch()
        self.mon.poll()
        self.fake.devices["192.168.1.41"] = dict(status, now_playing={"title": "Other"})
        with self.assertRaises(dvrmon.MonitorError) as cm:
            self.mon.stop_playback("6-file-5938-192.168.1.41")
        self.assertEqual(cm.exception.status, 409)
        # Another live channel, or nothing playing, refuses too.
        self.fake.devices["192.168.1.41"] = {"status": "stopped"}
        with self.assertRaises(dvrmon.MonitorError):
            self.mon.stop_playback("6-file-5938-192.168.1.41")
        self.fake.devices["192.168.1.40"] = {"status": "playing", "channel": {"number": "5.1"}}
        with self.assertRaises(dvrmon.MonitorError):
            self.mon.stop_playback("3-stream-107AD491-2.1-192.168.1.40")
        self.assertEqual(len(self.fake.posts), 2)
        # Den Streamer is away from home: its local_ip is on its own network and is never contacted.
        self.assertNotIn("192.168.1.99", [ip for ip, _ in self.fake.device_calls])

    def test_running_follows_activity_through_padding(self):
        # 1797121800-ch63 airs at NOW+7800; at NOW+7500 the DVR's start padding is already recording it.
        self.fake.data["/dvr"]["activity"]["0-job-1797121800-ch63"] = "Recording ch63 for Raccoon Network Late Show"
        self.fake.data["/dvr/jobs"][1]["RuleID"] = ""
        self.fake.now = NOW + 7500
        self.mon.poll()
        snap = self.mon.snapshot()
        self.assertIn("1797121800-ch63", [r["id"] for r in snap["recording"]])
        self.assertNotIn("1797121800-ch63", [r["id"] for r in snap["upcoming"]])
        with self.assertRaises(dvrmon.MonitorError) as cm:
            self.mon.job_action("1797121800-ch63", "cancel")
        self.assertEqual(cm.exception.status, 409)
        self.mon.job_action("1797121800-ch63", "stop")
        self.assertEqual(self.fake.calls[-1], ("DELETE", "/dvr/jobs/1797121800-ch63"))

    def test_nameless_source_without_channels_is_no_tuner(self):
        self.mon.poll()
        self.assertEqual(self.mon.snapshot()["tuners"]["total"], 10)


class DvrOwnConnectionTest(Base):
    """A coax playlist channel at the DVR's own tuner address: the DVR connects to itself for it, and lists that
    connection beside the viewer (read from a live Channels DVR, Dec 26, 2026)."""

    OWN = "6-stream-107AD491-9.1-172.17.0.1"
    VIEWER = "6-stream-ANY-9998-192.168.1.50"

    def play(self, extra=(), recording=False, tuner_of=lambda cid: {"coax-12": "107AD491/9.1"}.get(cid, "")):
        signal = {k: {"last": 100, "count": 6} for k in ("strength", "quality", "symbol")}
        streams = {self.OWN: ("Watching ch9.1 CATS-HD from 172.17.0.1: buf=0% drop=0%", "107AD491", "9.1", signal)}
        if not recording:
            streams[self.VIEWER] = ("Watching ch9998 CATS from 192.168.1.50: buf=0% drop=0%", "M3U-coaxmain", "9998", None)
        for ip in extra:
            streams["6-stream-107AD491-9.1-" + ip] = ("Watching ch9.1 CATS-HD from %s: buf=0%%" % ip, "107AD491", "9.1", signal)
        text = {k: v[0] for k, v in streams.items()}
        rows = [{"key": k, "channel": n, "kind": "live", "tuner": {"device_id": d, "channel": n, **({"signal": g} if g else {})}}
                for k, (_t, d, n, g) in streams.items()]
        recordings = []
        if recording:
            text["0-job-1798348805-ch9998"] = "Recording ch9998 for News until 5:21AM: buf=0% drop=0%"
            recordings = [{"job_id": "1798348805-ch9998", "channel": "9998",
                           "tuner": {"device_id": "M3U-coaxmain", "channel": "9998"}}]
        self.fake.data["/dvr"]["activity"] = text
        self.fake.data["/dvr/activity"] = {"streams": rows, "recordings": recordings}
        self.fake.data["/devices"] = [{"DeviceID": "M3U-coaxmain", "Channels": [{"ID": "coax-12", "GuideNumber": "9998"}]}]
        mon = dvrmon.Monitor(self.dir, self.fake.dvr, device_get=self.fake.device_get, clock=lambda: self.fake.now,
                             source=lambda: "http://192.168.1.10:8089", tuner_of=tuner_of)
        mon.poll()
        return mon.snapshot()

    def test_one_viewer_is_one_play_with_the_tuners_signal(self):
        plays = self.play()["now_playing"]
        self.assertEqual([p["key"] for p in plays], [self.VIEWER])
        self.assertEqual(plays[0]["signal"]["symbol"], 100)

    def test_a_recording_is_no_viewer(self):
        snap = self.play(recording=True)
        self.assertEqual((snap["now_playing"], len(snap["recording"])), ([], 1))

    def test_someone_else_on_the_tuner_address_still_counts(self):
        plays = self.play(extra=["192.168.1.60"])["now_playing"]
        self.assertEqual({p["key"] for p in plays}, {self.VIEWER, "6-stream-107AD491-9.1-192.168.1.60"})

    def test_a_channel_that_plays_through_coax_hides_nothing(self):
        plays = self.play(tuner_of=lambda cid: "")["now_playing"]
        self.assertEqual({p["key"] for p in plays}, {self.VIEWER, self.OWN})

    def test_a_failed_lookup_still_shows_who_watches(self):
        def broken(cid):
            raise ValueError("no config")
        with self.assertLogs("coax.dvrmon", "ERROR"):
            plays = self.play(tuner_of=broken)["now_playing"]
        self.assertIn(self.VIEWER, {p["key"] for p in plays})

    def test_the_dvrs_connection_is_not_in_the_history(self):
        self.play()
        with open(os.path.join(self.dir, "cache", "dvr-open.json"), encoding="utf-8") as f:
            self.assertEqual(list(json.load(f)), [self.VIEWER])


if __name__ == "__main__":
    unittest.main()
