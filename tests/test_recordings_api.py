"""Recordings in the client API (/client/v1/recordings) against the real HTTP server, relay and store. The source is
made up, and no thread runs: the test polls."""
import json
import os
import shutil
import tempfile
import threading
import time
from unittest import mock

from app import audit
from app import main
from app import server as servermod
from app.recordings import recorder, store
from tests.test_auth_server import remote
from tests.test_client_api import PASSWORD
from tests.test_drm_relay import FAIRPLAY, FP, WIDEVINE, RelayCase
from tests.test_recordings_recorder import CDN, TOKEN, ByHand, Source, Usage

UNKNOWN = "0" * 32
BESIDE = {k: v for k, v in WIDEVINE.items() if k != "xmltv_id"}


class RecordingsCase(RelayCase):
    def setUp(self):
        super().setUp()
        self.resolve(FAIRPLAY, widevine=BESIDE)
        self.fake.set(FP + ".m3u8", (302, {"Location": "%s/1/master.m3u8?t=%s" % (CDN, TOKEN)}, b""))
        self.root = tempfile.mkdtemp(dir=self.dir)
        self.source = Source()
        self.app.recorders = ByHand(store.Store(self.root), self.app.drm, self.store.get, fetch=self.source)
        usage = mock.patch("app.recordings.store.shutil.disk_usage", return_value=Usage(9, 0, 1 << 40))
        self.usage = usage.start()
        self.addCleanup(usage.stop)
        self.app.users.add("Pat", PASSWORD, "recorder")
        self.app.users.add("Rae", PASSWORD, "recorder")
        self.viewer = self.token
        self.pat, self.rae, self.admin = (self.login(name)[1]["token"] for name in ("Pat", "Rae", "Keith"))

    def start(self, token=None, channel=3, seconds=600, **more):
        body = dict({"channel": channel, "end": time.time() + seconds}, **more)
        return self.ask("POST", "/recordings", token or self.pat, body)

    def started(self, token=None):
        status, answer = self.start(token)
        self.assertEqual(status, 201, answer)
        return answer["id"]

    def poll(self, rec_id):
        self.app.recorders._running[rec_id].poll_once()

    def list(self, token=None):
        status, answer = self.ask("GET", "/recordings", token or self.pat)
        self.assertEqual(status, 200, answer)
        return answer["recordings"]

    def position(self, rec_id, value, token=None):
        return self.ask("PUT", "/recordings/%s/position" % rec_id, token or self.pat, {"position": value})[0]

    def delete(self, rec_id, token=None):
        return self.ask("DELETE", "/recordings/" + rec_id, token or self.pat)[0]


class RoleTests(RecordingsCase):
    def test_a_recorder_and_above_only(self):
        rec_id = self.started()
        for method, path, body in (("GET", "/recordings", None),
                                   ("POST", "/recordings", {"channel": 3, "end": time.time() + 600}),
                                   ("DELETE", "/recordings/" + rec_id, None),
                                   ("PUT", "/recordings/%s/position" % rec_id, {"position": 5})):
            self.assertEqual(self.ask(method, path, self.viewer, body)[0], 403, (method, path))
            with remote():
                self.assertEqual(self.ask(method, path, None, body)[0], 401, (method, path))
        self.assertEqual([row["position"] for row in self.list()], [0])

    def test_whose_recordings(self):
        mine, hers = self.started(), self.started(self.rae)
        self.assertEqual([(row["id"], row["mine"]) for row in self.list()], [(mine, True)])
        self.assertEqual({row["id"]: row["mine"] for row in self.list(self.admin)}, {mine: False, hers: False})
        self.assertEqual((self.delete(mine, self.rae), self.position(mine, 5, self.rae)), (403, 403))
        self.assertEqual(self.position(mine, 5, self.admin), 204)
        self.assertEqual(self.delete(mine, self.admin), 204)
        self.assertEqual(self.list(), [])
        self.assertEqual([row["id"] for row in self.list(self.rae)], [hers])

    def test_an_admin_on_a_recorders_device(self):
        """The device's role counts, not the account's."""
        rec_id = self.started()
        self.app.devices._set(self.app.devices.list("Keith")[0]["id"], cap="recorder")
        self.assertEqual(self.list(self.admin), [])
        self.assertEqual(self.delete(rec_id, self.admin), 403)

    def test_at_home_without_a_sign_in(self):
        status, answer = self.ask("POST", "/recordings", None, {"channel": 3, "end": time.time() + 600})
        self.assertEqual((status, answer["mine"]), (201, True))
        with self.assertRaises(ValueError):   # the owner is a name no account can have
            self.app.users.add(self.app.recorders.store.get(answer["id"])["owner"], PASSWORD, "recorder")
        self.assertEqual(self.ask("GET", "/recordings")[1]["recordings"], [answer])
        rec_id = self.started(self.ask("POST", "/profiles/select", None, {"name": "Rae"})[1]["token"])
        self.assertEqual([(row["id"], row["mine"]) for row in self.list(self.rae)], [(rec_id, True)])


    def test_an_account_named_local_is_not_the_home_without_a_sign_in(self):
        rec_id = self.ask("POST", "/recordings", None, {"channel": 3, "end": time.time() + 600})[1]["id"]
        self.app.users.add("local", PASSWORD, "recorder")
        local = self.login("local")[1]["token"]
        self.assertEqual(self.list(local), [])
        self.assertEqual((self.delete(rec_id, local), self.position(rec_id, 5, local)), (403, 403))
        self.assertEqual([(row["id"], row["mine"]) for row in self.list(self.admin)], [(rec_id, False)])


class StartTests(RecordingsCase):
    def test_started_saved_and_listed(self):
        before = int(time.time())
        status, answer = self.start(comment="ignored")
        self.assertEqual(status, 201)
        self.assertAnswer(answer, "recording")
        self.assertEqual(answer["channel"], {"uid": 3, "name": "FC One"})
        self.assertEqual((answer["state"], answer["playable"]), ("recording", {"fairplay": False, "widevine": False}))
        self.assertEqual(self.app.recorders.store.get(answer["id"])["stream"], "9")
        self.poll(answer["id"])
        row, = self.list()
        self.assertAnswer({"recordings": [row]}, "recordings")
        self.assertEqual(row, dict(answer, systems=["fairplay", "widevine"], playable={"fairplay": True, "widevine": True}))
        self.assertTrue(before <= row["start"] < row["end"])
        self.assertNotIn(TOKEN, json.dumps(row))

    def test_systems_without_a_segment_are_not_playable(self):
        rec_id = self.started()
        self.app.recorders.store.update(rec_id, systems=["fairplay", "widevine"])
        self.assertEqual(self.list()[0]["playable"], {"fairplay": False, "widevine": False})

    def test_only_the_systems_it_has(self):
        rec_id = self.started()
        self.poll(rec_id)
        self.app.recorders.store.update(rec_id, systems=["widevine"])
        self.assertEqual(self.list()[0]["playable"], {"fairplay": False, "widevine": True})

    def test_the_same_channel_twice(self):
        self.started()
        self.assertEqual(self.start(), (409, {"error": recorder.DUPLICATE}))
        self.assertEqual(self.start(self.rae)[0], 201)

    def test_a_channel_without_a_shared_copy(self):
        self.resolve(WIDEVINE)
        self.assertEqual(self.start(), (409, {"error": "this channel has no copy that plays on every device yet"}))
        self.assertEqual(self.start(channel=1), (409, {"error": recorder.NO_COPY}))   # not from FastChannels at all
        self.assertEqual(self.start(channel=99)[0], 404)
        self.assertEqual(self.list(), [])

    def test_a_channel_without_a_widevine_license(self):
        self.resolve(FAIRPLAY)
        self.assertEqual(self.start(), (409, {"error": recorder.NO_COPY}))
        self.assertEqual(self.list(), [])

    def test_the_stream_that_plays_is_the_one_recorded(self):
        """A stream switched off in front of it is not the channel's main one."""
        self.mutate(lambda cfg: cfg["channels"][-1]["streams"].insert(0, {"provider": "p1", "stream_id": "4", "disabled": True}))
        self.assertEqual(self.app.recorders.store.get(self.started())["stream"], "9")

    def test_a_source_that_does_not_answer(self):
        self.fake.set(FP + ".m3u8", (503, {}, b""))
        self.assertEqual(self.start(), (409, {"error": recorder.UNANSWERED}))
        self.app.recorders.store.root = os.path.join(self.root, "gone")
        self.assertEqual(self.start(), (409, {"error": recorder.NO_FOLDER}))

    def test_a_full_disk(self):
        self.usage.return_value = Usage(9, 9, store.FLOOR - 1)
        self.assertEqual(self.start(), (409, {"error": recorder.FULL}))
        self.assertEqual(os.listdir(self.root), [])

    def test_what_is_not_a_request(self):
        now = time.time()
        for end in (None, "soon", True, now - 5, now + 12 * 3600 + 60, float("nan"), float("inf"), 10 ** 400, [now + 60]):
            self.assertEqual(self.start(end=end)[0], 400, end)
        for channel in (None, "3", 3.0, True, {}):
            self.assertEqual(self.start(channel=channel)[0], 400, channel)
        self.assertEqual(self.ask("POST", "/recordings", self.pat, [])[0], 400)
        self.assertEqual(self.start(seconds=12 * 3600 - 60)[0], 201)

    def test_a_login_in_the_channels_name(self):
        self.mutate(lambda cfg: cfg["channels"][-1].update(name="Raccoon http://host/live/someuser/somepass/1.ts"))
        status, answer = self.start()
        self.assertEqual(status, 201)
        self.assertNotIn("somepass", json.dumps([answer, self.list()]))


class PositionTests(RecordingsCase):
    def test_every_device_of_the_user_reads_it_back(self):
        rec_id = self.started()
        other = self.login("Pat", device_name="Den TV", kind="tv")[1]["token"]
        self.assertEqual(self.position(rec_id, 61.5), 204)
        self.assertEqual(self.list(other)[0]["position"], 61.5)
        self.assertEqual(self.list(self.admin)[0]["position"], 0)   # each user has their own
        self.assertEqual(self.position(rec_id, 0, other), 204)
        self.assertEqual(self.list()[0]["position"], 0)

    def test_what_is_not_a_position(self):
        rec_id = self.started()
        for value in (None, "5", True, -1, float("nan"), float("inf"), 10 ** 400):
            self.assertEqual(self.position(rec_id, value), 400, value)
        self.assertEqual(self.position(UNKNOWN, 5), 404)

    def test_a_position_is_no_change_in_the_audit(self):
        rec_id = self.started()
        self.position(rec_id, 5)
        self.delete(rec_id)
        for _ in range(100):   # a change is audited after its answer
            rows = [(r["method"], r["path"]) for r in audit.read(self.store.data_dir) if "/recordings" in r.get("path", "")]
            if len(rows) > 1:
                break
            time.sleep(0.02)
        self.assertEqual(rows, [("DELETE", "/client/v1/recordings/" + rec_id), ("POST", "/client/v1/recordings")])


class DeleteTests(RecordingsCase):
    def test_it_is_stopped_first(self):
        rec_id = self.started()
        reader = self.app.recorders._running[rec_id]
        self.assertEqual(self.delete(rec_id), 204)
        self.assertTrue(reader.stopped.is_set())
        self.assertEqual(os.listdir(self.root), [])
        self.assertEqual(self.delete(rec_id), 404)
        self.assertEqual(self.delete(UNKNOWN, self.admin), 404)
        self.assertEqual(self.start()[0], 201)   # no longer a recording in progress

    def test_one_that_cannot_be_stopped_stays(self):
        rec_id = self.started()
        for error in (OSError("full"), KeyError(rec_id)):
            with mock.patch.object(self.app.recorders, "stop", side_effect=error), \
                    self.assertLogs("coax.server", "WARNING") as logs:
                self.assertEqual(self.delete(rec_id), 503)
            self.assertIn("%s: %s" % (rec_id, type(error).__name__), logs.output[0])
        self.assertEqual([row["id"] for row in self.list()], [rec_id])

    def test_a_disk_that_does_not_answer(self):
        """Never a 404: an app would forget the recording."""
        rec_id = self.started()
        for name, ask in (("get", lambda: self.delete(rec_id)), ("get", lambda: self.position(rec_id, 5)),
                          ("delete", lambda: self.delete(rec_id)), ("set_position", lambda: self.position(rec_id, 5)),
                          ("position", lambda: self.ask("GET", "/recordings", self.pat)[0]),
                          ("all", lambda: self.ask("GET", "/recordings", self.pat)[0]),
                          ("all", lambda: self.start()[0])):
            with mock.patch.object(self.app.recorders.store, name, side_effect=PermissionError("no")), \
                    self.assertLogs("coax.server", "WARNING"):
                self.assertEqual(ask(), 503, name)
        with open(os.path.join(self.root, rec_id, "recording.json"), "w") as handle:
            handle.write("{")
        with self.assertLogs("coax.server", "WARNING"):
            self.assertEqual(self.delete(rec_id), 503)


    def test_a_missing_folder_is_not_an_empty_one(self):
        rec_id = self.started()
        os.rename(self.root, self.root + "-away")
        for name, ask in (("list", lambda: self.ask("GET", "/recordings", self.pat)[0]),
                          ("delete", lambda: self.delete(rec_id)), ("position", lambda: self.position(rec_id, 5))):
            with self.subTest(name), self.assertLogs("coax.server", "WARNING"):
                self.assertEqual(ask(), 503)
        os.rename(self.root + "-away", self.root)
        self.assertEqual([row["id"] for row in self.list()], [rec_id])


class StartUpTests(RecordingsCase):
    def test_one_store_at_the_configured_folder(self):
        self.mutate(lambda cfg: cfg["recorder"].update(root=self.root))
        app = servermod.App(self.store, self.hub, self.app.log_buffer)
        self.assertEqual((app.recorders.store.root, app.recorders.relay), (self.root, app.drm))

    def test_the_capabilities(self):
        self.assertIs(self.ask("GET", "/capabilities", self.viewer)[1]["recordings"], True)
        shutil.rmtree(self.root)
        self.assertIs(self.ask("GET", "/capabilities", self.viewer)[1]["recordings"], False)

    def resume(self):
        main.resume_recordings(self.app)
        for thread in threading.enumerate():
            if thread.name == "resume-recordings":
                thread.join(5)

    def test_a_folder_that_hangs_does_not_hold_up_the_start(self):
        answers, resumed = threading.Event(), threading.Event()
        self.addCleanup(answers.set)
        with mock.patch.object(self.app.recorders.store, "usable", lambda: answers.wait(3) or True), \
                mock.patch.object(self.app.recorders, "resume_all", resumed.set):
            main.resume_recordings(self.app)
            self.assertFalse(resumed.is_set())
            answers.set()
            self.assertTrue(resumed.wait(5))

    def test_a_restart_goes_on(self):
        rec_id = self.started()
        self.app.recorders.close()
        self.app.recorders = ByHand(store.Store(self.root), self.app.drm, self.store.get, fetch=self.source)
        self.resume()
        self.poll(rec_id)
        self.assertTrue(self.list()[0]["playable"]["fairplay"])

    def test_it_never_stops_the_start(self):
        with mock.patch.object(self.app.recorders, "resume_all", side_effect=RuntimeError("x")) as resume:
            with self.assertLogs("coax", "ERROR"):
                self.resume()
            self.app.recorders.store.root = os.path.join(self.root, "gone")
            self.resume()
        self.assertEqual(resume.call_count, 1)
