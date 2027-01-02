"""Recordings in the client API (/client/v1/recordings) against the real HTTP server, relay and store. The source is
made up, and no thread runs: the test polls."""
import json
import os
import shutil
import tempfile
import threading
import time
import urllib.parse
from unittest import mock

from app import audit
from app import auth
from app import feedhealth
from app import hub as hubmod
from app import main
from app import server as servermod
from app.guide import index as guide_index
from app.providers import catalog, fastchannels
from app.recordings import recorder, store
from tests.test_auth_server import remote
from tests.test_client_api import PASSWORD
from tests.test_drm_relay import FAIRPLAY, FP, WIDEVINE, RelayCase
from tests.test_recordings_dash import DashSource
from tests.test_recordings_recorder import CDN, TOKEN, ByHand, Clock, Source, Usage, reader_of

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
        self.ends = int(time.time()) + 1800
        self.guide(guide_index.Program(channel="x", start=self.ends - 3600, stop=self.ends, title="News", subtitle="Morning",
                                       desc="The news", image="", program_id="", episode="1.4", genres="News\nTalk"))
        self.viewer = self.token
        self.pat, self.rae, self.admin = (self.login(name)[1]["token"] for name in ("Pat", "Rae", "Keith"))

    def manager(self):
        self.app.users.add("Mia", PASSWORD, "manager")
        return self.login("Mia")[1]["token"]

    def next_program(self):
        """Another show is on now, so a start is another recording."""
        self.guide(guide_index.Program(channel="x", start=self.ends - 3000, stop=self.ends, title="Trash Talk", subtitle="",
                                       desc="", image="", program_id="", episode="", genres=""))

    def guide(self, *programs):
        self.app._browser = mock.Mock(**{"programmes.return_value": {3: list(programs)}})

    def start(self, token=None, channel=3, seconds=600, **more):
        body = dict({"channel": channel, "end": time.time() + seconds}, **more)
        return self.ask("POST", "/recordings", token or self.pat, body)

    def started(self, token=None):
        status, answer = self.start(token)
        self.assertEqual(status, 201, answer)
        return answer["id"]

    def poll(self, rec_id):
        reader_of(self.app.recorders, rec_id).poll_once()

    def list(self, token=None):
        status, answer = self.ask("GET", "/recordings", token or self.pat)
        self.assertEqual(status, 200, answer)
        return answer["recordings"]

    def position(self, rec_id, value, token=None):
        return self.ask("PUT", "/recordings/%s/position" % rec_id, token or self.pat, {"position": value})[0]

    def delete(self, rec_id, token=None):
        return self.ask("DELETE", "/recordings/" + rec_id, token or self.pat)[0]


class RoleTests(RecordingsCase):
    def test_signed_in_only(self):
        rec_id = self.started()
        for method, path, body in (("GET", "/recordings", None),
                                   ("POST", "/recordings", {"channel": 3, "end": time.time() + 600}),
                                   ("DELETE", "/recordings/" + rec_id, None),
                                   ("POST", "/recordings/%s/stop" % rec_id, None),
                                   ("PUT", "/recordings/%s/position" % rec_id, {"position": 5})):
            with remote():
                self.assertEqual(self.ask(method, path, None, body)[0], 401, (method, path))

    def test_a_viewer_lists_and_plays_another_users_recording(self):
        rec_id = self.started()
        self.poll(rec_id)
        self.fake.set("/play/src/license/9", (200, {}, b"KEYS"))
        row, = self.list(self.viewer)
        self.assertEqual((row["id"], row["mine"], "owner" in row), (rec_id, False, False))
        auth = {"Authorization": "Bearer " + self.viewer}
        base = "/client/v1/recordings/%s/" % rec_id
        self.assertEqual(self.request("GET", base + "widevine/master.m3u8", headers=auth)[0], 200)
        self.assertEqual(self.request("GET", base + "widevine/v0.m3u8", headers=auth)[0], 200)
        self.assertEqual(self.position(rec_id, 5, self.viewer), 204)
        self.assertEqual(self.request("POST", base + "widevine/license", {}, headers=auth)[0], 200)
        self.assertEqual((self.list(self.viewer)[0]["position"], self.list()[0]["position"]), (5, 0))

    def test_a_viewer_cannot_start(self):
        self.assertEqual(self.start(self.viewer)[0], 403)

    def test_a_cut_channel_stays_hidden_from_a_viewer(self):
        rec_id = self.started()
        self.poll(rec_id)
        users = self.app.users
        pid = users.add_profile("Sam", "Kids")
        users.set_profile("Sam", pid, cut=["3"])
        for device in self.app.devices.list(users.id_of("Sam")):
            self.app.devices.set_profile(device["id"], pid)
        self.assertEqual(self.list(self.viewer), [])
        status = self.ask("GET", "/recordings/%s/widevine/master.m3u8" % rec_id, self.viewer)[0]
        self.assertEqual((status, self.position(rec_id, 5, self.viewer)), (404, 404))

    def test_a_limited_account_gets_only_what_it_may_watch_and_its_own(self):
        theirs = self.started()
        self.next_program()
        own = self.started(self.rae)
        self.poll(theirs)
        self.poll(own)
        base = "/client/v1/recordings/%s/" % theirs
        auth = {"Authorization": "Bearer " + self.rae}
        status, text, _ = self.request("GET", base + "widevine/master.m3u8", headers=auth)
        self.assertEqual(status, 200)
        track = next(line for line in text.decode().splitlines() if line.startswith("/") and "?t=" in line)
        self.app.users.update("Rae", grants={"lineups": "all", "add": [], "cut": ["3"]})
        self.assertEqual([row["id"] for row in self.list(self.rae)], [own])
        self.assertEqual(self.ask("GET", base[len("/client/v1"):] + "widevine/master.m3u8", self.rae),
                         (404, {"error": "no such recording"}))
        self.assertEqual(self.position(theirs, 5, self.rae), 404)
        self.assertEqual(self.request("POST", base + "widevine/license", {}, headers=auth)[0], 404)
        self.assertEqual(self.delete(theirs, self.rae), 404)
        with remote():
            self.assertEqual(self.request("GET", track)[0], 404)   # an address made before the limit
        self.assertEqual(self.request("GET", "/client/v1/recordings/%s/widevine/master.m3u8" % own, headers=auth)[0], 200)
        self.assertEqual(self.position(own, 5, self.rae), 204)

    def test_play_uses_the_recorded_feeds_fairplay_template(self):
        rec_id = self.started()
        self.poll(rec_id)
        path = "/recordings/%s/play" % rec_id

        def header():
            master = "/client/v1/recordings/%s/fairplay/master.m3u8" % rec_id
            status, _, response = self.request("GET", master, headers={"Authorization": "Bearer " + self.viewer})
            self.assertEqual(status, 200)
            return response.getheader("X-Coax-Fairplay-Content-Id")

        self.resolve(FAIRPLAY, widevine=BESIDE, req_data="UkVR", content_id="asset")
        fairplay, widevine = self.ask("GET", path, self.viewer)[1]["streams"]
        self.assertEqual(fairplay["drm"]["req_data"], "UkVR")
        self.assertEqual(fairplay["drm"]["content_id"], "asset")
        self.assertEqual(header(), "asset")
        self.assertFalse({"req_data", "content_id"} & widevine["drm"].keys())
        self.resolve(FAIRPLAY, widevine=BESIDE, fairplay_content_id="override", content_id="asset")
        drm = self.ask("GET", path, self.viewer)[1]["streams"][0]["drm"]
        self.assertNotIn("req_data", drm)
        self.assertEqual(drm["content_id"], "override")
        self.assertEqual(header(), "override")
        self.resolve(FAIRPLAY, widevine=BESIDE, content_id="invalid\r\nOther: header")
        self.assertIsNone(header())
        self.assertNotIn("content_id", self.ask("GET", path, self.viewer)[1]["streams"][0]["drm"])

    def test_play_ads_use_only_saved_segments(self):
        self.source.extra = "#EXT-X-CUE-OUT:18"
        rec_id = self.started()
        self.poll(rec_id)
        status, play = self.ask("GET", "/recordings/%s/play" % rec_id, self.viewer)
        self.assertEqual(status, 200)
        # The first three 4 s segments of the source window were never recorded.
        self.assertEqual(play["ads"], [{"start": 0, "end": 6, "by": "source", "skip": True}])

    def test_open_cue_does_not_allow_a_skip(self):
        self.source.extra = "#EXT-X-CUE-OUT"
        rec_id = self.started()
        self.poll(rec_id)
        self.assertEqual(self.ask("GET", "/recordings/%s/play" % rec_id, self.viewer)[1]["ads"], [])

    def test_a_limited_account_lists_a_channel_it_may_play(self):
        rec_id = self.started()
        self.app.users.update("Sam", grants={"lineups": "all", "add": [], "cut": ["1"]})
        self.assertEqual([row["id"] for row in self.list(self.viewer)], [rec_id])

    def test_a_manager_and_an_admin_see_the_owner(self):
        self.started()
        for token, owner in ((self.manager(), "Pat"), (self.admin, "Pat"), (self.pat, None), (self.viewer, None)):
            self.assertEqual(self.list(token)[0].get("owner"), owner)

    def test_only_the_owner_or_an_admin_deletes(self):
        mine = self.started()
        self.next_program()
        hers = self.started(self.rae)
        self.assertEqual({row["id"]: row["mine"] for row in self.list()}, {mine: True, hers: False})
        self.assertEqual({row["id"]: row["mine"] for row in self.list(self.admin)}, {mine: False, hers: False})
        for token in (self.rae, self.manager(), self.viewer):
            self.assertEqual(self.delete(mine, token), 403)
        self.assertEqual(self.delete(mine), 204)
        self.assertEqual(self.delete(hers, self.admin), 204)
        self.assertEqual(self.list(), [])

    def test_an_admin_on_a_recorders_device(self):
        """The device's role counts, not the account's."""
        rec_id = self.started()
        self.app.devices._set(self.app.devices.list(self.app.users.id_of("Keith"))[0]["id"], cap="recorder")
        row, = self.list(self.admin)
        self.assertNotIn("owner", row)
        self.assertEqual(self.delete(rec_id, self.admin), 403)

    def test_at_home_without_a_sign_in(self):
        status, answer = self.ask("POST", "/recordings", None, {"channel": 3, "end": time.time() + 600})
        self.assertEqual((status, answer["mine"]), (201, True))
        with self.assertRaises(ValueError):   # the owner is a name no account can have
            self.app.users.add(self.app.recorders.store.get(answer["id"])["owner"], PASSWORD, "recorder")
        row, = self.ask("GET", "/recordings")[1]["recordings"]
        self.assertEqual(dict(row, duration=answer["duration"]), answer)   # it is still recording
        home = self.ask("POST", "/profiles/select", None, {"name": "default"})[1]["token"]
        # The default user's, as at home without a token.
        status, again = self.ask("POST", "/recordings", home, {"channel": 3, "end": time.time() + 600})
        self.assertEqual((status, again["id"], again["mine"]), (200, answer["id"], True))
        self.assertEqual([row["mine"] for row in self.list(self.rae)], [False])

    def test_an_account_named_local_is_not_the_home_without_a_sign_in(self):
        rec_id = self.ask("POST", "/recordings", None, {"channel": 3, "end": time.time() + 600})[1]["id"]
        self.app.users.add("local", PASSWORD, "recorder")
        local = self.login("local")[1]["token"]
        self.assertEqual([row["mine"] for row in self.list(local)], [False])
        self.assertEqual(self.delete(rec_id, local), 403)
        self.assertEqual([(row["id"], row["mine"]) for row in self.list(self.admin)], [(rec_id, False)])


class CutTests(RecordingsCase):
    def test_a_profile_does_not_see_recordings_of_channels_cut_from_it(self):
        rec_id = self.started()
        self.poll(rec_id)
        master = "/client/v1/recordings/%s/fairplay/master.m3u8" % rec_id
        status, text, _ = self.request("GET", master, headers={"Authorization": "Bearer " + self.pat})
        self.assertEqual(status, 200)
        track = next(line for line in text.decode().splitlines()
                     if line.startswith("/") and "?t=" in line)   # minted before the switch
        with remote():
            self.assertEqual(self.request("GET", track)[0], 200)
        users = self.app.users
        pid = users.add_profile("Pat", "Kids")
        users.set_profile("Pat", pid, cut=["3"])
        device, = self.app.devices.list(users.id_of("Pat"))
        self.app.devices.set_profile(device["id"], pid)
        self.assertEqual(self.list(), [])
        self.assertEqual(self.ask("GET", master[len("/client/v1"):], self.pat)[0], 404)
        self.assertEqual(self.request("GET", track)[0], 404)
        self.assertEqual((self.position(rec_id, 5), self.delete(rec_id)), (404, 404))
        with remote():
            self.assertEqual(self.request("GET", track)[0], 404)
        self.assertIsNotNone(self.app.recorders.store.get(rec_id))

    def test_an_address_still_plays_under_a_viewer_ceiling(self):
        rec_id = self.started()
        self.poll(rec_id)
        master = "/client/v1/recordings/%s/fairplay/master.m3u8" % rec_id
        status, text, _ = self.request("GET", master, headers={"Authorization": "Bearer " + self.pat})
        self.assertEqual(status, 200, text)
        track = next(line for line in text.decode().splitlines() if line.startswith("/") and "?t=" in line)
        with remote():
            self.assertEqual(self.request("GET", track)[0], 200)
        users = self.app.users
        pid = users.add_profile("Pat", "Kids")
        users.set_profile("Pat", pid, role="viewer")
        device, = self.app.devices.list(users.id_of("Pat"))
        self.app.devices.set_profile(device["id"], pid)
        with remote():   # a viewer plays
            self.assertEqual(self.request("GET", track)[0], 200)

    def test_a_cut_on_the_user_does_not_hide_their_own(self):
        rec_id = self.started()
        self.app.users.update("Pat", grants={"lineups": "all", "add": [], "cut": ["3"]})
        self.assertEqual([row["id"] for row in self.list()], [rec_id])
        self.assertEqual(self.delete(rec_id), 204)


class StartTests(RecordingsCase):
    def test_one_without_an_owner_is_nobodys(self):
        rec_id = self.started()
        path = os.path.join(self.root, rec_id, "recording.json")
        with open(path) as handle:
            recording = json.load(handle)
        del recording["owner"]
        with open(path, "w") as handle:
            json.dump(recording, handle)
        for token in (self.pat, self.admin):
            row, = self.list(token)
            self.assertEqual((row["id"], row["mine"], "owner" in row), (rec_id, False, False))
        self.assertEqual(self.delete(rec_id), 403)
        status, answer = self.start()   # joined like anybody's
        self.assertEqual((status, answer["id"], answer["mine"]), (200, rec_id, False))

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
        self.assertAnswer({"recordings": self.list(self.manager())}, "recordings")
        self.assertGreaterEqual(row["duration"], answer["duration"])
        row["duration"] = answer["duration"]   # it is still recording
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

    def test_the_same_program_twice(self):
        first = self.start()[1]
        for token, mine in ((self.pat, True), (self.rae, False)):
            status, answer = self.start(token, seconds=900)
            self.assertAnswer(answer, "recording")
            self.assertEqual((status, answer["id"], answer["mine"]), (200, first["id"], mine))
            self.assertGreater(answer["end"], first["end"])
        self.assertEqual(self.app.recorders.store.get(first["id"])["owner"], self.app.users.id_of("Pat"))
        self.assertEqual(len(self.list()), 1)

    def test_the_next_program_is_another_recording(self):
        first = self.started()
        self.poll(first)
        asked = len(self.source.requests)
        self.next_program()
        second = self.started(self.rae)
        self.assertEqual(len(self.source.requests), asked)
        self.source.first += 1
        self.poll(second)
        self.assertEqual({row["id"]: (row["title"], row["mine"], row["playable"]["widevine"]) for row in self.list()},
                         {first: ("News", True, True), second: ("Trash Talk", False, True)})

    def test_the_same_program_on_another_channel_of_the_stream(self):
        """Never an answer with another channel's recording, which the caller may not even see."""
        def second(cfg):
            cfg["channels"].append(dict(cfg["channels"][-1], id=77, uuid="u77", name="Cat Courtroom", number="77"))
            cfg["lineups"][0]["channels"].append(77)
        self.mutate(second)
        on = self.app._browser.programmes.return_value
        on[77] = on[3]
        self.app.users.update("Rae", grants={"lineups": "all", "add": [], "cut": ["3"]})
        theirs = self.started()
        self.poll(theirs)
        end, asked = self.app.recorders.store.get(theirs)["end"], len(self.source.requests)
        status, answer = self.start(self.rae, channel=77, seconds=900)
        self.assertEqual((status, answer["channel"], answer["title"]), (201, {"uid": 77, "name": "Cat Courtroom"}, "News"))
        self.assertEqual([row["id"] for row in self.list(self.rae)], [answer["id"]])
        self.assertEqual((self.app.recorders.store.get(theirs)["end"], len(self.source.requests)), (end, asked))
        self.assertIs(reader_of(self.app.recorders, theirs), reader_of(self.app.recorders, answer["id"]))

    def test_a_channel_without_a_copy(self):
        self.resolve({key: value for key, value in WIDEVINE.items() if key != "manifest_kind"})     # HLS, Widevine only
        self.assertEqual(self.start(), (409, {"error": recorder.NO_COPY}))
        self.assertEqual(self.start(channel=1), (409, {"error": recorder.NO_COPY}))   # not from FastChannels at all
        self.assertEqual(self.start(channel=99)[0], 404)
        self.assertEqual(self.list(), [])

    def test_a_channel_without_a_widevine_license(self):
        """FairPlay only: recorded, and the apps are told that only FairPlay plays it."""
        self.resolve(FAIRPLAY, widevine={})
        rec_id = self.started()
        self.poll(rec_id)
        self.assertEqual((self.list()[0]["systems"], self.list()[0]["playable"]),
                         (["fairplay"], {"fairplay": True, "widevine": False}))

    def test_a_source_with_the_two_copies_apart(self):
        """Its Widevine copy is recorded, and what an app gets plays with that and nothing else."""
        clock = Clock()
        clock.now = time.time()
        self.source = self.app.recorders._fetch = DashSource(clock)
        self.fake.set(WIDEVINE["preview_url"], (302, {"Location": "%s/1/live.mpd?t=%s" % (CDN, TOKEN)}, b""))
        rec_id = self.started()
        self.poll(rec_id)
        self.assertEqual((self.list()[0]["systems"], self.list()[0]["playable"]),
                         (["widevine"], {"fairplay": False, "widevine": True}))
        status, play = self.ask("GET", "/recordings/%s/play" % rec_id, self.pat)
        self.assertEqual((status, [(s["kind"], s["drm"]["type"]) for s in play["streams"]]), (200, [("hls", "widevine")]))
        for system, want in (("widevine", 200), ("fairplay", 404)):
            for name in ("master", "v0"):
                self.assertEqual(self.ask("GET", "/recordings/%s/%s/%s.m3u8" % (rec_id, system, name), self.pat)[0], want)

    def test_a_further_stream_that_plays_everywhere_is_recorded(self):
        provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
        both = dict(FAIRPLAY, widevine=BESIDE)
        rows = [(0, ("fc1", "9"), "fairplay", provider, FAIRPLAY), (1, ("fc1", "10"), "fairplay", provider, both),
                (1, ("fc1", "10"), "widevine", provider, both)]
        with mock.patch("app.pvr.drm_sources", lambda cfg, channel, *, recording: rows if recording else []):
            self.assertEqual(self.app.recorders.store.get(self.started())["stream"], "10")
            rows.pop(0)   # the main stream is not a protected one
            self.assertEqual(self.start(self.rae), (409, {"error": recorder.NO_COPY}))

    def test_the_next_stream_is_recorded_when_one_gives_nothing(self):
        provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
        rows = [(n, ("fc1", str(9 + n)), "fairplay", provider, dict(FAIRPLAY, widevine=BESIDE)) for n in range(3)]
        start, tried = self.app.recorders.start, []
        why = {"9": recorder.NO_COPY, "10": recorder.UNANSWERED}

        def one(*args):
            tried.append(args[4])
            if args[4] in why:
                raise recorder.Refused(why[args[4]])
            return start(*args)
        with mock.patch("app.pvr.drm_sources", lambda cfg, channel, *, recording: rows if recording else []), mock.patch.object(self.app.recorders, "start", one):
            self.assertEqual(self.app.recorders.store.get(self.started())["stream"], "11")
            self.assertEqual(tried, ["9", "10", "11"])
            why["11"] = recorder.NO_COPY
            tried.clear()
            self.assertEqual(self.start(self.rae), (409, {"error": recorder.UNANSWERED}))   # what trying again can change
            self.assertEqual(tried, ["9", "10", "11"])      # each asked once

    def test_the_stream_that_plays_is_the_one_recorded(self):
        """A stream switched off in front of it is not the channel's main one."""
        self.mutate(lambda cfg: cfg["channels"][-1]["streams"].insert(0, {"provider": "p1", "stream_id": "4", "disabled": True}))
        self.assertEqual(self.app.recorders.store.get(self.started())["stream"], "9")

    def other_channel(self, stream_id):
        """The uid of a channel whose only stream is this one, which FastChannels has too."""
        with fastchannels.state_lock("fc1"):
            state = fastchannels.load_state("fc1")
            fastchannels.save_state("fc1", dict(state, resolved=dict(state["resolved"], **{stream_id: state["resolved"]["9"]})))

        def add(cfg):
            cfg["channels"].append(dict(next(c for c in cfg["channels"] if c["id"] == 3), id=77, uuid="u77", name="Cat Courtroom",
                                        number="77", streams=[{"provider": "fc1", "stream_id": stream_id}]))
            cfg["lineups"][0]["channels"].append(77)
        self.mutate(add)
        return 77

    def test_a_recording_counts_toward_its_source_and_a_full_one_is_refused(self):
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1").update(sources={"sling": {"limit": 1}}))
        hub = hubmod.Hub(self.store.get)
        hub.outside = lambda: self.app.drm.held() + self.app.recorders.active()
        with mock.patch.object(catalog, "find_stream", side_effect=lambda pid, sid: {"stream_id": sid, "group": "Sling Freestream"}), \
                mock.patch.object(self.app, "hub", hub):
            rec_id = self.started()
            provider = next(p for p in self.store.get()["providers"] if p["id"] == "fc1")
            self.assertEqual(hub.on_source(provider, "sling"), ["FC One (recording)"])
            other = self.other_channel("10")
            self.assertEqual(self.start(self.rae, channel=other), (409, {"error": recorder.SOURCE_FULL}))
            self.assertEqual(self.app.recorders._starting, set())
            self.assertEqual(self.start(self.rae)[0], 200)      # the same program takes no place
            self.next_program()
            second = self.started(self.rae)                     # nor does another one on the stream that is read
            self.assertEqual(hub.on_source(provider, "sling"), ["FC One (recording)"])
            self.assertEqual((self.delete(rec_id), self.delete(second, self.rae)), (204, 204))
            self.assertEqual(self.start(self.rae, channel=other)[0], 201)

    def test_a_recording_takes_the_next_service_while_the_first_is_full(self):
        """Also past a stream the relay cannot play and one that not every device could play."""
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1").update(sources={"sling": {"limit": 1}}))
        with fastchannels.state_lock("fc1"):
            state = fastchannels.load_state("fc1")
            fastchannels.save_state("fc1", dict(state, resolved=dict(state["resolved"], **{"10": state["resolved"]["9"], "11": dict(state["resolved"]["9"], one_system=True)})))
        other = self.other_channel("12")
        self.mutate(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 3)["streams"].extend(
            [{"provider": "p1", "stream_id": "4"}, {"provider": "fc1", "stream_id": "11"}, {"provider": "fc1", "stream_id": "10"}]))
        hub, groups = hubmod.Hub(self.store.get), {"9": "Sling Freestream", "10": "Fubo TV", "11": "Peacock", "12": "Sling Freestream"}
        real = recorder.source_copy
        hub.outside = lambda: self.app.drm.held() + self.app.recorders.active()
        with mock.patch.object(catalog, "find_stream", side_effect=lambda pid, sid: pid == "fc1" and {"stream_id": sid, "group": groups[sid]} or None), \
                mock.patch.object(recorder, "source_copy", lambda p, entry, *a: None if entry.get("one_system") else real(p, entry, *a)), \
                mock.patch.object(self.app, "hub", hub):
            first = self.start(channel=other)[1]["id"]
            rec_id = self.started()
            self.assertEqual([self.app.recorders.store.get(i)["stream"] for i in (first, rec_id)], ["12", "10"])
            self.app.recorders.stop(first)
            asked = len(self.source.requests)
            for who in (self.pat, self.rae):    # the recording there is, not a second one from the first service, free again
                status, answer = self.start(who, seconds=900)
                self.assertEqual((status, answer["id"]), (200, rec_id))
            self.assertEqual((len(self.source.requests), len(self.app.recorders._running)), (asked, 1))
            self.next_program()
            second = self.app.recorders.store.get(self.started(self.rae))   # another program: the first service again
            self.assertEqual(second["stream"], "9")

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


class ProgramTests(RecordingsCase):
    def without_end(self):
        return self.ask("POST", "/recordings", self.pat, {"channel": 3})

    def test_start_copies_the_program_on_now(self):
        status, answer = self.start()
        self.assertEqual(status, 201, answer)
        self.assertEqual((answer["title"], answer["timer"], answer["rotating"]), ("News", None, False))
        self.assertEqual(answer["program"], self.ask("GET", "/lineups/main/epg?channel=3", self.pat)[1][0])
        self.assertTrue(answer["program"]["epg_uid"])

    def test_start_without_end_ends_at_the_programs_end_plus_the_pad(self):
        status, answer = self.without_end()
        self.assertEqual((status, answer.get("end")), (201, self.ends + 120), answer)

    def test_an_end_from_the_guide_is_at_most_12_hours_ahead(self):
        self.guide(guide_index.Program(channel="x", start=self.ends - 3600, stop=self.ends + 86400, title="Marathon",
                                       subtitle="", desc="", image="", program_id="", episode="", genres=""))
        status, answer = self.without_end()
        self.assertEqual(status, 201, answer)
        self.assertLessEqual(answer["end"], time.time() + 12 * 3600)

    def test_start_without_end_and_without_a_program_is_400(self):
        self.guide()
        self.assertEqual(self.without_end(), (400, {"error": "end is needed: the guide has no program on this channel now"}))
        self.assertEqual(self.list(), [])

    def test_no_program_gives_the_channels_name_as_title(self):
        self.guide()
        status, answer = self.start()
        self.assertEqual((status, answer["title"], answer["program"]), (201, "FC One", None))

    def test_a_guide_that_cannot_be_read_is_no_program(self):
        self.app._browser.programmes.side_effect = OSError("gone")
        with self.assertLogs("coax.server", "WARNING"):
            status, answer = self.start()
        self.assertEqual((status, answer["program"]), (201, None))

    def test_a_lineup_whose_guide_cannot_be_read_does_not_hide_the_program(self):
        self.mutate(lambda cfg: cfg["lineups"].append(dict(cfg["lineups"][0], id="den", name="Den")))
        programs = self.app._browser.programmes.return_value

        def programmes(lineup, *_args):
            if lineup == "main":
                raise OSError("gone")
            return programs
        self.app._browser.programmes.side_effect = programmes
        with self.assertLogs("coax.server", "WARNING"):
            status, answer = self.without_end()
        self.assertEqual((status, answer.get("title"), answer.get("end")), (201, "News", self.ends + 120), answer)

    def test_a_recording_from_before_has_a_title_and_a_duration(self):
        rec_id = self.started()
        path = os.path.join(self.root, rec_id, "recording.json")
        with open(path) as handle:
            recording = json.load(handle)
        del recording["program"]
        recording.update(state="done", start=1000.0, end=1600.0)
        with open(path, "w") as handle:
            json.dump(recording, handle)
        row, = self.list()
        self.assertEqual((row["title"], row["program"], row["duration"], row["rotating"], row["timer"]),
                         ("FC One", None, 600.0, False, None))

    def test_duration_while_recording_and_once_ended(self):
        rec_id = self.started()
        self.app.recorders.store.update(rec_id, start=time.time() - 100)
        self.assertTrue(100 <= self.list()[0]["duration"] < 160)
        self.app.recorders.store.update(rec_id, state="done", duration=0)
        self.assertEqual(self.list()[0]["duration"], 0)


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


class StopTests(RecordingsCase):
    def stop(self, rec_id, token=None, body=None):
        return self.ask("POST", "/recordings/%s/stop" % rec_id, token or self.pat, body)

    def stored(self, rec_id):
        return self.app.recorders.store.get(rec_id)

    def test_stop_succeeds_even_if_cleanup_removes_it_before_the_answer(self):
        rec_id = self.started()
        self.poll(rec_id)
        with open(os.path.join(self.root, rec_id, "big.ts"), "wb") as handle:
            handle.truncate(2 << 30)
        self.store.update(lambda cfg: cfg["recorder"].update(max_gb=1))
        recorders = self.app.recorders
        stop = recorders.stop

        def wait_for_cleanup(*args):
            result = stop(*args)
            worker = recorders._pruner
            if worker:
                worker.join(3)
            return result

        with mock.patch.object(recorders, "stop", wait_for_cleanup):
            status, answer = self.stop(rec_id)
        self.assertIsNone(self.stored(rec_id))
        self.assertEqual((status, answer["id"], answer["state"]), (200, rec_id, "done"))
        self.assertFalse(any(answer["playable"].values()))

    def test_discard_counts_only_the_files_left_after_deletion(self):
        old = self.started()
        self.stop(old)
        self.next_program()
        new = self.started()
        for rec_id in (old, new):
            with open(os.path.join(self.root, rec_id, "big.ts"), "wb") as handle:
                handle.truncate(700 << 20)
        self.store.update(lambda cfg: cfg["recorder"].update(max_gb=1))
        recorders = self.app.recorders
        with mock.patch.object(recorders, "prune", wraps=recorders.prune) as prune:
            self.assertEqual(self.delete(new), 204)
            worker = recorders._pruner
            if worker:
                worker.join(3)
            prune.assert_called_once_with()
        self.assertEqual(os.listdir(self.root), [old])

    def test_stop_ends_it_done_and_keeps_the_files(self):
        rec_id = self.started()
        self.poll(rec_id)
        files = sorted(os.listdir(os.path.join(self.root, rec_id)))
        status, answer = self.stop(rec_id, body=["ignored"])
        self.assertEqual(status, 200, answer)
        self.assertAnswer({"recordings": self.list(self.manager())}, "recordings")
        self.assertEqual((answer["state"], answer["reason"]), ("done", ""))
        self.assertGreater(answer["duration"], 0)
        self.assertEqual(self.list(), [answer])
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, rec_id))), files)

    def test_stop_sets_the_end_to_now(self):
        rec_id = self.started()
        planned, before = self.stored(rec_id)["end"], time.time()
        answer = self.stop(rec_id)[1]
        self.assertTrue(before <= self.stored(rec_id)["end"] <= time.time() < planned)
        self.assertEqual(answer["end"], int(self.stored(rec_id)["end"]))

    def test_two_shows_back_to_back_from_start_to_delete(self):
        clock = self.app.recorders.clock = Clock()
        clock.now = time.time()

        def slide(rec_id):
            """4 s pass, the source has one segment more, one poll."""
            clock.now += 4
            self.source.first += 1
            self.poll(rec_id)

        def files(rec_id):
            return [row["file"] for row in self.app.recorders.store.rows(rec_id, "v0")]

        def masters():
            return sum("master.m3u8" in url for url in self.source.requests)

        def follow(address):
            """A master, its video playlist and the last segment there, by the addresses alone."""
            seen = []
            for _ in range(3):
                status, body, _headers = self.request("GET", address)
                self.assertEqual(status, 200, (address, body))
                seen.append(body)
                if len(seen) < 3:
                    lines = [line for line in body.decode().splitlines() if line.startswith("/") and "?t=" in line]
                    address = next(line for line in lines if "/v0.m3u8" in line) if len(seen) == 1 else lines[-1]
            return address, seen[2]

        def played(answer):
            """Both systems of a play answer: (master address, segment address) for each."""
            out = []
            for stream in answer["streams"]:
                url = urllib.parse.urlsplit(stream["drm"]["manifest_url"])   # its origin is the Base URL
                self.assertTrue(url.query.startswith("t="), url)
                master = url.path + "?" + url.query
                segment, body = follow(master)
                name = segment.partition("?")[0].rpartition("/")[2]
                self.assertEqual(body.decode(), name.replace("v0-", "v-"))   # the made-up segments name themselves
                out.append((master, segment))
            self.assertEqual([stream["drm"]["type"] for stream in answer["streams"]], ["fairplay", "widevine"])
            return out

        a = self.start(seconds=12)[1]["id"]
        self.poll(a)
        self.next_program()
        asked = len(self.source.requests)
        status, answer = self.start(self.rae, seconds=600)
        self.assertEqual(status, 201, answer)
        b = answer["id"]
        self.assertNotEqual(a, b)
        # B joins the running reader. The master so far: the start's own read, then the reader's.
        self.assertEqual((len(self.source.requests), masters()), (asked, 2))

        slide(b)
        shared = files(b)[0]   # saved while both were recording
        self.assertIn(shared, files(a))
        for _ in range(3):
            slide(b)
        self.assertEqual({row["id"]: row["state"] for row in self.list()}, {a: "done", b: "recording"})
        of_a, of_b = files(a), files(b)
        slide(b)
        self.assertEqual((files(a), len(files(b))), (of_a, len(of_b) + 1))

        self.assertEqual(self.ask("POST", "/recordings/%s/stop" % b, self.pat)[0], 403)
        status, answer = self.ask("POST", "/recordings/%s/stop" % b, self.rae)
        self.assertEqual((status, answer["state"]), (200, "done"))
        self.assertEqual(masters(), 2)

        answers = {}
        for rec_id in (a, b):
            status, answer = self.ask("GET", "/recordings/%s/play" % rec_id, self.viewer)
            self.assertEqual((status, answer["in_progress"], answer["position"]), (200, False, 0), answer)
            self.assertGreater(answer["duration"], 0)
            answers[rec_id] = answer
        with remote():   # not at home, where a request with no header would do without the t=
            addresses = {rec_id: played(answer) for rec_id, answer in answers.items()}
            self.assertEqual(self.request("GET", addresses[a][0][0].partition("?")[0])[0], 401)

        self.assertEqual(self.delete(a, self.rae), 403)
        self.assertEqual(self.delete(a), 204)
        self.assertEqual([row["id"] for row in self.list(self.viewer)], [b])
        with remote():
            for master, segment in addresses[b]:
                self.assertEqual((self.request("GET", master)[0], self.request("GET", segment)[0]), (200, 200))
                # The one A had too.
                both = "%s?%s" % (segment.partition("?")[0].rpartition("/")[0] + "/" + shared, segment.partition("?")[2])
                status, body, _headers = self.request("GET", both)
                self.assertEqual((status, body.decode()), (200, shared.replace("v0-", "v-")))

    def test_stop_of_an_ended_recording_changes_nothing(self):
        rec_id = self.started()
        for state, reason in (("done", ""), ("stopped", "the recordings disk is full")):
            self.app.recorders.store.update(rec_id, state=state, reason=reason)
            kept = self.stored(rec_id)
            status, answer = self.stop(rec_id)
            self.assertEqual((status, answer["state"], answer["reason"]), (200, state, reason))
            self.assertEqual(self.stored(rec_id), kept)

    def test_another_recorder_cannot_stop_it(self):
        rec_id = self.started()
        for token in (self.rae, self.viewer):
            self.assertEqual(self.stop(rec_id, token)[0], 403)
        self.assertEqual(self.stored(rec_id)["state"], "recording")
        self.assertEqual(self.stop(UNKNOWN)[0], 404)
        status, answer = self.stop(rec_id, self.admin)
        self.assertEqual((status, answer["state"]), (200, "done"))

    def test_its_playlists_have_an_end_mark_after_stop(self):
        rec_id = self.started()
        self.poll(rec_id)
        auth = {"Authorization": "Bearer " + self.pat}
        names = ["widevine/%s.m3u8" % track["id"] for track in self.stored(rec_id)["tracks"] if track.get("url") != ""]
        self.assertIn("widevine/a0.m3u8", names)

        def marked():
            return ["#EXT-X-ENDLIST" in self.request(
                "GET", "/client/v1/recordings/%s/%s" % (rec_id, name), headers=auth)[1].decode() for name in names]
        self.assertEqual(marked(), [False] * len(names))
        self.assertEqual(self.stop(rec_id)[0], 200)
        self.assertEqual(marked(), [True] * len(names))


class DeleteTests(RecordingsCase):
    def test_it_is_stopped_first(self):
        rec_id = self.started()
        reader = reader_of(self.app.recorders, rec_id)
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


class AlertTests(RecordingsCase):
    """The profile that started a recording is told how it ended."""
    def setUp(self):
        super().setUp()
        self.app.health = feedhealth.FeedHealth(self.store, self.store.data_dir)
        self.app.recorders.ended = self.app._recording_ended
        self.app.users.set_role("Sam", "recorder")
        self.kids = self.app.users.add_profile("Sam", "Kids")
        self.sam, self.child = (self.login("Sam")[1]["token"] for _ in range(2))
        self.assertEqual(self.ask("POST", "/profiles/select", self.child, {"name": "Kids"})[0], 200)

    def alerts(self, token):
        status, answer = self.ask("GET", "/notifications", token)
        self.assertEqual(status, 200, answer)
        return answer["items"]

    def main_profile(self, name):
        return next(p["id"] for p in self.app.users.get(name)["profiles"] if p["owner"])

    def ended(self, **fields):
        """The note for a recording of 600 seconds that ended like this."""
        rec = dict({"id": UNKNOWN, "owner": self.app.users.id_of("Sam"), "profiles": [self.kids],
                    "channel": {"uid": 3, "name": "Cat Courtroom"}, "program": {"title": "News"},
                    "start": 1000, "end": 1600, "state": "done", "reason": "", "duration": 600.0}, **fields)
        self.app.health.notes.clear()
        self.app._recording_ended(rec)
        return [(n["kind"], n["popup"] if "popup" in n else False, n["text"], n["to"], n["uid"])
                for n in self.app.health.notes]

    def test_it_goes_to_the_profile_that_recorded(self):
        rec_id = self.started(self.child)
        self.poll(rec_id)
        self.app.recorders._finish(rec_id, "done")
        [note] = self.alerts(self.child)
        self.assertEqual((note["kind"], note["popup"]), ("recording_stopped", True))
        self.assertEqual((self.alerts(self.sam), self.alerts(self.admin)), ([], []))

    def test_a_recording_removed_by_retention_is_not_announced_as_ready(self):
        event, popup, text, *_ = self.ended(removed_by_limit=True)[0]
        self.assertEqual((event, popup), ("recording_stopped", True))
        self.assertIn("deleted", text)

    def test_little_saved_is_a_stop(self):
        to = {"profile": self.kids}
        self.assertEqual(self.ended(duration=540.0), [("recording_done", False, "News on Cat Courtroom is ready.", to, 3)])
        self.assertEqual(self.ended(duration=539.0),
                         [("recording_stopped", True, "Only 8 of 10 minutes of News on Cat Courtroom were saved.", to, 3)])
        self.assertEqual(self.ended(end=1350, duration=310.0)[0][2],
                         "Only 5 of 6 minutes of News on Cat Courtroom were saved.")
        for end, minutes in ((1600.0000002, 10), (1600.1, 11)):
            self.assertIn("of %d minutes" % minutes, self.ended(end=end, duration=539.0)[0][2])

    def test_the_texts(self):
        self.assertEqual(self.ended(state="stopped", reason=recorder.FULL, duration=10.0)[0][:3],
                         ("recording_stopped", True, "News on Cat Courtroom stopped early: the recordings disk is full."))
        self.assertEqual(self.ended(program=None)[0][2], "Cat Courtroom is ready.")
        self.assertEqual(self.ended(duration=None)[0][0], "recording_done")   # its length is not known

    def test_without_a_stored_profile_it_is_the_owners_main_one(self):
        self.assertEqual(self.ended(profiles=[])[0][3], {"profile": self.main_profile("Sam")})

    def test_nothing_fails_without_someone_to_tell(self):
        self.assertEqual(self.ended(owner="u_gone", profiles=[]), [])
        self.app.users.delete_profile("Sam", self.kids)
        self.assertEqual(len(self.ended()), 1)   # nobody has that profile, so nobody sees it
        self.assertEqual(self.alerts(self.sam), [])
        rec_id = self.started(self.sam)
        with mock.patch.object(self.app, "health", None), self.assertNoLogs("coax.recordings", "WARNING"):
            self.app.recorders._finish(rec_id, "done")
        self.assertEqual(self.app.recorders.store.get(rec_id)["state"], "done")
        self.next_program()
        rec_id = self.started(self.sam)
        self.app.recorders.store.update(rec_id, profiles=[])
        with open(self.app.users.path, "w") as handle:
            handle.write("{")
        self.app.health.notes.clear()
        with self.assertLogs("coax", "WARNING") as logs:
            self.app.recorders._finish(rec_id, "done")
        self.assertIn("cannot tell how recording %s ended" % rec_id, "\n".join(logs.output))
        self.assertEqual((self.app.recorders.store.get(rec_id)["state"], self.app.health.notes), ("done", []))

    def test_after_a_restart_the_alert_is_written(self):
        rec_id = self.started(self.child)
        self.app.recorders.close()
        self.app.recorders.store.update(rec_id, end=time.time() - 1)
        self.app.recorders = ByHand(store.Store(self.root), self.app.drm, self.store.get, fetch=self.source)
        self.app.recorders.ended = self.app._recording_ended
        self.app.recorders.resume_all()
        self.assertEqual(len(self.alerts(self.child)), 1)

    def test_at_home_without_a_sign_in_it_is_who_pressed_record(self):
        """The default user's main profile, or the one the browser is signed in on. The owner is the default user."""
        keith = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of("Keith")))}
        for headers, profile, bells in (({}, None, (1, 0)), (keith, self.main_profile("Keith"), (1, 1))):
            status, answer = self.ask("POST", "/recordings", None, {"channel": 3, "end": time.time() + 600}, **headers)
            self.assertEqual(status, 201, answer)
            rec = self.app.recorders.store.get(answer["id"])
            user = self.app.users.default()
            self.assertEqual((rec["owner"], rec["profiles"]), (user["id"], [profile or self.main_profile(user["name"])]))
            self.app.recorders._finish(answer["id"], "done")
            self.assertEqual(tuple(len(self.ask("GET", "/notifications", None, **who)[1]["items"])
                                   for who in ({}, keith)), bells)
            self.next_program()

    def joined(self, *tokens):
        """The first starts it, the others start the same program. One recording."""
        first, *rest = [self.start(token) for token in tokens]
        self.assertEqual([first[0]] + [status for status, _ in rest], [201] + [200] * len(rest), (first, rest))
        self.assertEqual({answer["id"] for _, answer in rest}, {first[1]["id"]})
        self.assertNotIn("profiles", first[1])
        return first[1]["id"]

    def finished(self, rec_id):
        self.app.recorders._finish(rec_id, "done")
        return sorted(n["to"]["profile"] for n in self.app.health.notes)

    def test_each_user_who_started_it_is_told(self):
        rec_id = self.joined(self.child, self.pat)
        self.assertEqual(self.finished(rec_id), sorted([self.kids, self.main_profile("Pat")]))
        self.assertEqual([len(self.alerts(t)) for t in (self.child, self.pat, self.sam, self.rae)], [1, 1, 0, 0])

    def test_a_join_that_leaves_the_end_still_adds_its_profile(self):
        rec_id = self.started(self.child)
        end = self.app.recorders.store.get(rec_id)["end"]
        self.assertEqual(self.start(self.pat, seconds=300)[0], 200)
        self.assertEqual(self.app.recorders.store.get(rec_id)["end"], end)
        self.assertEqual(self.finished(rec_id), sorted([self.kids, self.main_profile("Pat")]))

    def test_two_profiles_of_one_user_are_both_told(self):
        rec_id = self.joined(self.child, self.sam)
        self.assertEqual(self.finished(rec_id), sorted([self.kids, self.main_profile("Sam")]))

    def test_a_profile_that_starts_it_twice_is_told_once(self):
        self.assertEqual(self.finished(self.joined(self.child, self.child)), [self.kids])

    def test_the_channel_cut_from_one_of_them(self):
        rec_id = self.joined(self.child, self.sam)
        self.finished(rec_id)
        self.app.users.set_profile("Sam", self.kids, cut=["3"])
        self.assertEqual((self.alerts(self.child), len(self.alerts(self.sam))), ([], 1))

    def test_a_join_keeps_the_owner_of_a_recording_without_profiles(self):
        rec_id = self.started(self.child)
        self.app.recorders.store.update(rec_id, profiles=[])
        self.assertEqual(self.start(self.pat)[0], 200)
        self.assertEqual(self.finished(rec_id), sorted([self.main_profile("Sam"), self.main_profile("Pat")]))

    def test_one_failed_alert_does_not_cost_the_others(self):
        rec_id = self.joined(self.child, self.sam)
        real, calls = self.app.health.note, []

        def note(*args, **more):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("x")
            return real(*args, **more)
        with mock.patch.object(self.app.health, "note", note), self.assertLogs("coax", "WARNING"):
            self.assertEqual(self.finished(rec_id), [self.main_profile("Sam")])

    def test_a_channel_cut_afterwards_takes_the_alert_away(self):
        rec_id = self.started(self.child)
        self.app.recorders._finish(rec_id, "done")
        self.assertEqual(len(self.alerts(self.child)), 1)
        self.app.users.set_profile("Sam", self.kids, cut=["3"])
        self.assertEqual(self.alerts(self.child), [])


class StartUpTests(RecordingsCase):
    def test_one_store_at_the_configured_folder(self):
        self.mutate(lambda cfg: cfg["recorder"].update(root=self.root))
        app = servermod.App(self.store, self.hub, self.app.log_buffer)
        self.assertEqual((app.recorders.store.root, app.recorders.relay), (self.root, app.drm))
        self.assertEqual(app.recorders.ended, app._recording_ended)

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

    def test_a_folder_that_comes_up_late_is_waited_for(self):
        resumed, usable = threading.Event(), iter([False, False, True])
        with mock.patch.object(self.app.recorders.store, "usable", lambda: next(usable)), \
                mock.patch.object(self.app.recorders, "resume_all", resumed.set), mock.patch.object(main, "RESUME_WAIT", 0.01):
            main.resume_recordings(self.app)
            self.assertTrue(resumed.wait(5))

    def test_recording_off_is_not_waited_for_and_says_so(self):
        self.app.recorders.store.root = os.devnull
        with mock.patch.object(self.app.recorders, "resume_all") as resume_all, \
                mock.patch.object(main, "RESUME_WAIT", 0.01), mock.patch.object(main.os.path, "isdir") as isdir:
            isdir.return_value = False
            self.resume()
        resume_all.assert_not_called()
        self.assertEqual(isdir.call_count, 2)   # usable's own, then the one that ends the wait
        with self.assertNoLogs("coax", "WARNING"):
            status, body = self.ask("GET", "/recordings", self.viewer)[:2]
        self.assertEqual((status, body["error"]), (503, "recordings are off on this server"))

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
