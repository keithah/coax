"""Playing a recording in the client API (/client/v1/recordings/<id>/...) against the real HTTP server, relay and store.
The source and the key bytes are made up, and no thread runs: the test polls."""
import http.client
import json
import os
import re
import time
import urllib.parse
from unittest import mock

from app import audit
from app import clientapi
from tests.test_auth_server import remote
from tests.test_drm_relay import FAIRPLAY, FP, KEY_REQUEST
from tests.test_recordings_api import BESIDE, UNKNOWN, RecordingsCase
from tests.test_recordings_recorder import FAIRPLAY_KEY, MUXED, TOKEN, VARIANT

GONE = {"error": "this channel is gone from FastChannels or its provider is switched off, so its recordings cannot get a key"}


class PlaybackCase(RecordingsCase):
    def setUp(self):
        super().setUp()
        self.fake.set("/play/src/license/9", (200, {}, b"KEYS"))
        self.rec = self.started()
        self.poll(self.rec)
        self.fake.requests.clear()

    def call(self, path, token=None, body=None, method=None, **headers):
        """(status, body, response) of a request to an address as a playlist names it, or one below /recordings/<id>."""
        path = path if path.startswith("/") else "/client/v1/recordings/%s/%s" % (self.rec, path)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        if token:
            headers["Authorization"] = "Bearer " + token
        if body is not None:
            headers["Content-Type"] = "application/octet-stream"
        conn.request(method or ("GET" if body is None else "POST"), path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, response.read(), response

    def text(self, path, token=None):
        status, body, response = self.call(path, token)
        self.assertEqual(status, 200, body)
        self.assertEqual((response.getheader("Content-Type"), response.getheader("Cache-Control")),
                         ("application/vnd.apple.mpegurl", "no-store"))
        return body.decode()

    def addresses(self, playlist):
        return [a or b for a, b in re.findall(r'(?m)^(/client/\S+)$|URI="(/client/[^"]*)"', playlist)]

    def mint(self, rec_id=None, life=600, kind=clientapi.RECORDING):
        device = next(d for d in self.app.devices.list() if d["user"] == self.app.users.id_of("Pat"))
        return clientapi.mint(self.app.identity["key"], device["id"], rec_id or self.rec, life, kind)

    def file(self):
        return self.app.recorders.store.rows(self.rec, "v0")[0]["file"]

    def no_provider(self):
        def change(cfg):
            cfg["lineups"][0]["channels"].remove(3)
            cfg["channels"].pop()
            cfg["providers"] = [p for p in cfg["providers"] if p["id"] != "fc1"]
        self.mutate(change)

    def license(self, system="fairplay", token=None):
        return self.call(system + "/license", token or self.pat, KEY_REQUEST)[:2]


class PlaylistTests(PlaybackCase):
    def test_a_player_without_headers_plays(self):
        """Also away from home, and an admin somebody else's."""
        for token in (self.pat, self.admin):
            for system, other in (("fairplay", b"urn:uuid:edef8ba9"), ("widevine", b"com.apple.streamingkeydelivery")):
                with remote():
                    master = self.text(system + "/master.m3u8", token)
                    tracks = self.addresses(master)
                    self.assertEqual([a.partition("?")[0].rpartition("/")[2] for a in tracks], ["a0.m3u8", "v0.m3u8"])
                    self.assertEqual(len({a.partition("?t=")[2] for a in tracks}), 1)
                    for track in tracks:
                        media = self.text(track)
                        self.assertEqual(media, self.text(track))   # a segment whose address changes is a new one
                        self.assertNotIn(other, media.encode())
                        self.assertEqual(media.count("#EXT-X-KEY:"), 1)
                        files = self.addresses(media)
                        self.assertEqual(len(files), 4)   # the init segment and three segments
                        for address in files:
                            status, body, response = self.call(address)
                            name = address.partition("?")[0].rpartition("/")[2]
                            with open(os.path.join(self.root, self.rec, name), "rb") as handle:
                                self.assertEqual((status, body), (200, handle.read()))
                            self.assertEqual((response.getheader("Content-Type"), response.getheader("Cache-Control")),
                                             ("video/mp4", "no-store"))
                    self.assertNotIn(other, master.encode())
                    self.assertNotIn(TOKEN, master + media)
                    self.assertNotIn(token, master + media)

    def test_a_quality_level_with_nothing_saved_is_not_in_the_master(self):
        self.app.recorders.store.add_track(self.rec, {"id": "v1", "kind": "video", "line": "#EXT-X-STREAM-INF:BANDWIDTH=9"})
        master = self.text("widevine/master.m3u8")
        self.assertIn("v0.m3u8", master)
        self.assertNotIn("v1.m3u8", master)

    def test_sound_alone_does_not_play(self):
        store = self.app.recorders.store
        rec = store.get(self.rec)
        with mock.patch.object(store, "has_rows", lambda rec_id, track_id: track_id == "a0"):
            self.assertEqual(clientapi.playable(rec, store), {"fairplay": False, "widevine": False})

    def test_sound_that_misses_a_segment_waits_for_the_picture(self):
        store = self.app.recorders.store
        for track in ("a0", "v0"):
            rows = [dict(row, at=100 + 4 * n) for n, row in enumerate(store.rows(self.rec, track))]
            if track == "a0":
                rows = [rows[0], dict(rows[2], discontinuity=True)]
            with open(os.path.join(store.root, self.rec, track + ".jsonl"), "w", encoding="utf-8") as handle:
                handle.writelines(json.dumps(row) + "\n" for row in rows)
        path = os.path.join(store.root, self.rec, "recording.json")     # sound in the picture's segments: it is never saved
        with open(path, encoding="utf-8") as handle:
            rec = json.load(handle)
        asked, real = [], store.rows
        with mock.patch.object(store, "get", return_value=dict(rec, tracks=rec["tracks"] + [dict(rec["tracks"][0], id="a9", url="")])), \
                mock.patch.object(store, "rows", side_effect=lambda rec_id, track: asked.append(track) or real(rec_id, track)):
            self.text("widevine/a0.m3u8", self.pat)
        self.assertNotIn("a9", asked)
        self.app.recorders.stop(self.rec)
        sound, picture = (self.text("widevine/%s.m3u8" % track, self.pat) for track in ("a0", "v0"))
        self.assertEqual((sound.count("#EXT-X-GAP"), picture.count("#EXT-X-GAP")), (1, 0))
        self.assertEqual(*(re.findall("#EXTINF:(.*),", text) for text in (sound, picture)))

    def test_a_first_segment_is_not_an_empty_playlist(self):
        store = self.app.recorders.store
        first = dict(store.rows(self.rec, "a0")[0], at=100)
        with mock.patch.object(store, "rows", return_value=[first]):
            self.assertEqual(self.call("widevine/a0.m3u8", self.pat)[0], 503)
            self.app.recorders.stop(self.rec)
            self.assertEqual(self.text("widevine/a0.m3u8", self.pat).count("#EXTINF"), 1)

    def test_a_track_with_no_target_yet_gives_no_playlist(self):
        store = self.app.recorders.store
        store.add_track(self.rec, {"id": "a9", "kind": "audio", "line": "#EXT-X-MEDIA:TYPE=AUDIO"})
        self.assertEqual(self.call("widevine/a9.m3u8", self.pat)[0], 503)

    def test_at_home_without_a_sign_in(self):
        """No device, so no t=: the addresses need none here."""
        tracks = self.addresses(self.text("widevine/master.m3u8"))
        self.assertEqual([a.partition("?")[1] for a in tracks], ["", ""])
        files = self.addresses(self.text(tracks[1]))
        self.assertEqual({self.call(a)[0] for a in files}, {200})
        self.assertEqual(self.call("widevine/license", body=KEY_REQUEST)[:2], (200, b"KEYS"))

    def test_the_end_of_the_list_once_it_is_over(self):
        self.assertNotIn("#EXT-X-ENDLIST", self.text("widevine/v0.m3u8", self.pat))
        self.app.recorders.stop(self.rec)
        self.assertTrue(self.text("widevine/v0.m3u8", self.pat).endswith("#EXT-X-ENDLIST\n"))

    def test_nothing_is_started_or_asked_for(self):
        self.app.recorders.stop(self.rec)
        self.fake.requests.clear()
        asked = len(self.source.requests)
        for address in self.addresses(self.text("widevine/master.m3u8", self.pat)):
            self.assertEqual({self.call(a)[0] for a in self.addresses(self.text(address))}, {200})
        self.assertEqual((self.fake.requests, len(self.source.requests), self.app.recorders._running), ([], asked, {}))

    def test_a_system_it_does_not_have(self):
        self.app.recorders.store.update(self.rec, systems=["widevine"])
        for path in ("fairplay/master.m3u8", "fairplay/v0.m3u8", "fairplay/certificate", "playready/master.m3u8",
                     "widevine/certificate"):
            self.assertEqual(self.call(path, self.pat)[0], 404, path)
        self.assertEqual(self.license()[0], 404)
        self.assertEqual(self.fake.requests, [])
        self.text("widevine/master.m3u8", self.pat)

    def test_nothing_saved_yet(self):
        self.next_program()
        self.rec = self.started(self.rae)
        self.app.recorders.store.update(self.rec, systems=["fairplay", "widevine"])
        self.assertEqual(self.call("widevine/master.m3u8", self.rae)[0], 404)

    def test_a_part_without_the_key(self):
        """Never a playlist: it would play up to there and stop."""
        self.app.recorders.store.append(self.rec, "v0", {"file": "v0-106.mp4", "duration": 4.0, "map": "",
                                                         "keys": [FAIRPLAY_KEY % "two"], "discontinuity": False})
        status, body, _ = self.call("widevine/v0.m3u8", self.pat)
        self.assertEqual((status, json.loads(body)), (404, {"error": "part of this recording has no widevine key"}))
        self.text("fairplay/v0.m3u8", self.pat)

    def test_sound_inside_the_video(self):
        self.app.recorders.stop(self.rec)   # else the next one joins its reader and has its tracks
        self.source.master = [MUXED, VARIANT, "v.m3u8"]
        self.rec = self.started(self.rae)
        self.poll(self.rec)
        master = self.text("fairplay/master.m3u8", self.rae)
        self.assertIn(MUXED, master)
        self.assertEqual(len(self.addresses(master)), 1)
        for track in ("a0", "v1", "v9"):
            self.assertEqual(self.call("fairplay/%s.m3u8" % track, self.rae)[0], 404, track)

    def test_the_fairplay_content_id(self):
        def sent(system="fairplay"):
            return self.call(system + "/master.m3u8", self.pat)[2].getheader("X-Coax-Fairplay-Content-Id")
        self.assertIsNone(sent())
        self.resolve(FAIRPLAY, widevine=BESIDE, fairplay_content_id="made-up-content")
        self.assertEqual((sent(), sent("widevine")), ("made-up-content", None))
        for bad in ("a\r\nX-Other: 1", "\u2603", "", 5):
            self.resolve(FAIRPLAY, widevine=BESIDE, fairplay_content_id=bad)
            self.assertIsNone(sent(), bad)
        self.no_provider()
        self.assertIsNone(sent())   # and still a playlist


class FileTests(PlaybackCase):
    def test_only_a_media_file_of_the_recording(self):
        os.symlink("/etc/hosts", os.path.join(self.root, self.rec, "v0-77.mp4"))
        for name in ("../recording.json", "..%2Frecording.json", "%2e%2e%2frecording.json", "recording.json",
                     "../%s/recording.json" % self.rec, "..%2f" + self.rec + "%2f" + self.file(), "positions.json",
                     "v0.jsonl", "v0-999.mp4", "v0-77.mp4", self.file() + "%0a", self.file() + "%00", ""):
            for token, query in ((self.pat, ""), (None, "?t=" + self.mint()), (self.pat, "?t=" + self.mint())):
                self.assertEqual(self.call("files/" + name + query, token)[0], 404, name)

    def test_a_name_too_long_for_the_disk(self):
        with self.assertNoLogs("coax.server", "WARNING"):
            self.assertEqual(self.call("files/%s.mp4" % ("a" * 300), self.pat)[0], 404)

    def test_a_part_of_a_file(self):
        name = self.file()
        path = "files/%s?t=%s" % (name, self.mint())
        whole = self.call(path)[1]
        size = len(whole)
        for asked, status, want, at in (
                ("bytes=0-", 206, whole, "0-%d" % (size - 1)), ("bytes=2-3", 206, whole[2:4], "2-3"),
                ("bytes=2-9999", 206, whole[2:], "2-%d" % (size - 1)), ("bytes=-3", 206, whole[-3:], "%d-%d" % (size - 3, size - 1)),
                ("bytes=-9999", 206, whole, "0-%d" % (size - 1)), ("bytes=%d-" % size, 416, b"", "*"),
                ("bytes=0-1,3-4", 200, whole, None), ("bytes=5-2", 200, whole, None), ("rows=1-2", 200, whole, None),
                ("bytes=%s-" % ("9" * 5000), 200, whole, None), ("bytes=-" + "9" * 5000, 200, whole, None)):
            got, body, response = self.call(path, Range=asked)
            self.assertEqual((got, body), (status, want), asked)
            self.assertEqual(response.getheader("Content-Range"), at and "bytes %s/%d" % (at, size), asked)
            self.assertEqual(response.getheader("Content-Length"), str(len(want)), asked)

    def test_the_type_goes_by_the_name(self):
        folder = os.path.join(self.root, self.rec)
        for name, kind in (("v0-900.m4s", "video/mp4"), ("v0-900.ts", "video/mp2t"), ("a0-900.aac", "audio/aac")):
            with open(os.path.join(folder, name), "wb") as handle:
                handle.write(b"x")
            self.assertEqual(self.call("files/" + name, self.pat)[2].getheader("Content-Type"), kind)

    def test_segment_protects_a_paused_recording_from_retention(self):
        store = self.app.recorders.store
        self.app.recorders.stop(self.rec)
        self.assertEqual(self.call("files/" + self.file(), self.pat)[0], 200)
        with mock.patch.object(time, "monotonic", return_value=time.monotonic() + 1800):
            self.assertEqual(store.prune(1, 0, time.time() + 10**10), [])
            self.assertIsNotNone(store.get(self.rec))

    def test_head(self):
        for path in ("files/" + self.file(), "widevine/v0.m3u8", "widevine/master.m3u8"):
            size = self.call(path, self.pat)[2].getheader("Content-Length")
            status, body, response = self.call(path, self.pat, method="HEAD")
            self.assertEqual((status, body, response.getheader("Content-Length")), (200, b"", size), path)

    def test_a_disk_that_does_not_answer(self):
        """Never a 404: a player would take it for the end."""
        name = self.file()
        for path in ("files/" + name, "widevine/v0.m3u8", "widevine/master.m3u8"):
            with mock.patch.object(self.app.recorders.store, "get", side_effect=PermissionError("no")), \
                    self.assertLogs("coax.server", "WARNING"):
                self.assertEqual(self.call(path, self.pat)[0], 503, path)
        os.chmod(os.path.join(self.root, self.rec, name), 0)
        with self.assertLogs("coax.server", "WARNING"):
            self.assertEqual(self.call("files/" + name, self.pat)[0], 503)
        os.rename(self.root, self.root + "-away")
        with self.assertLogs("coax.server", "WARNING"):
            self.assertEqual(self.call("files/" + name, self.pat)[0], 503)


class WhoTests(PlaybackCase):
    PATHS = ("play", "widevine/master.m3u8", "widevine/v0.m3u8", "fairplay/certificate", "fairplay/license", "widevine/license")

    def ask_all(self, token, query=""):
        paths = self.PATHS + ("files/" + self.file(),)
        return {p: self.call(p + query, token, KEY_REQUEST if p.endswith("license") else None)[0] for p in paths}

    def test_every_signed_in_user_plays(self):
        for token, want in ((self.pat, 200), (self.admin, 200), (self.rae, 200), (self.viewer, 200), ("nope", 401)):
            self.assertEqual(set(self.ask_all(token).values()), {want}, self.ask_all(token))
        with remote():
            self.assertEqual(set(self.ask_all(None).values()), {401})
        self.app.devices._set(next(d["id"] for d in self.app.devices.list() if d["user"] == self.app.users.id_of("Pat")), cap="viewer")
        self.assertEqual(set(self.ask_all(self.pat).values()), {200})   # on a device that may only watch

    def test_an_unknown_one(self):
        self.app.recorders.stop(self.rec)
        query, token = "?t=" + self.mint(UNKNOWN), self.pat
        answers = dict.fromkeys(self.PATHS + ("files/v0-1.mp4",))
        self.rec = UNKNOWN
        for path in answers:
            self.assertEqual(self.call(path, token, KEY_REQUEST if path.endswith("license") else None)[0], 404, path)
        self.assertEqual([self.call(p + query)[0] for p in ("widevine/v0.m3u8", "files/v0-1.mp4")], [404, 404])

    def test_a_token_is_for_the_playlists_and_files_of_one_recording(self):
        self.next_program()
        other = self.started(self.rae)
        with remote():
            answers = self.ask_all(None, "?t=" + self.mint())
            for path, status in answers.items():
                self.assertEqual(status, 200 if path.startswith("files/") or path.endswith(".m3u8") else 401, path)
            self.assertEqual(self.call("/client/v1/recordings?t=" + self.mint())[0], 401)
            self.assertEqual(self.call("widevine/v0.m3u8?t=" + self.mint(), body=b"x")[0], 401)
        uuid = str(self.store.get()["channels"][-1]["uuid"])
        bad = [self.mint(other), self.mint(uuid), self.mint(kind=""), self.mint(life=-1), self.mint()[:-4], "1"]
        for token in bad:
            self.assertEqual(self.call("files/%s?t=%s" % (self.file(), token))[0], 401)   # at home too
            with remote():
                self.assertEqual(self.call("widevine/v0.m3u8?t=" + token)[0], 401)
                self.assertEqual(self.call("widevine/master.m3u8?t=" + token)[0], 401)
                self.assertEqual(self.call("/stream/%s.m3u8?t=%s" % (uuid, self.mint()))[0], 401)

    def test_no_channel_name_makes_one(self):
        """A manager can give a channel any uuid, and a viewer gets a token for that channel."""
        ours = self.addresses(self.text("widevine/master.m3u8", self.pat))[0].partition("?t=")[2]
        for uuid in ("rec:" + self.rec, self.rec):
            self.mutate(lambda cfg: cfg["channels"][-1].update(uuid=uuid))
            status, answer = self.ask("GET", "/channels/3/media-token", self.viewer)
            self.assertEqual(status, 200)
            with remote():
                for path in ("files/" + self.file(), "widevine/v0.m3u8"):
                    self.assertEqual(self.call(path + "?t=" + ours)[0], 200)
                    self.assertEqual(self.call(path + "?t=" + answer["t"])[0], 401, (uuid, path))
                self.assertEqual(self.call("/stream/%s.m3u8?t=%s" % (uuid, ours))[0], 401)

    def test_one_recordings_token_on_another(self):
        ours = self.addresses(self.text("widevine/master.m3u8", self.pat))[0].partition("?t=")[2]
        self.next_program()
        self.rec = self.started(self.rae)
        self.source.first += 1
        self.poll(self.rec)
        with remote():
            for path in ("files/" + self.file(), "widevine/v0.m3u8"):
                self.assertEqual(self.call(path + "?t=" + ours)[0], 401, path)

    def test_one_that_ended_is_made_again(self):
        path = "files/" + self.file()
        with remote():
            self.assertEqual(self.call(path + "?t=" + self.mint(life=-1))[0], 401)
            track = self.addresses(self.text("widevine/master.m3u8", self.pat))[1]
            self.assertEqual(self.call(path + "?" + track.partition("?")[2])[0], 200)
            self.app.devices.revoke(next(d["id"] for d in self.app.devices.list() if d["user"] == self.app.users.id_of("Pat")))
            self.assertEqual(self.call(track)[0], 401)

    def test_it_lasts_the_recording_and_six_hours(self):
        rec = self.app.recorders.store.update(self.rec, end=self.app.recorders.store.get(self.rec)["start"] + 9 * 3600)
        with mock.patch.object(clientapi.time, "time", return_value=5000):
            token = self.addresses(self.text("widevine/master.m3u8", self.pat))[0].partition("?t=")[2]
        found = clientapi.media_device(self.app.identity["key"], token, rec["id"], clientapi.RECORDING)
        self.assertEqual(found[1], 5000 + 9 * 3600 + clientapi.MEDIA_FOR)


class PlayTests(PlaybackCase):
    def test_the_device_leaves_its_protected_play_with_the_master_only(self):
        """The addresses of a play can be asked for ahead, and a stop says nothing about what the device plays."""
        device = next(d for d in self.app.devices.list() if d["user"] == self.app.users.id_of("Pat"))

        def live():
            self.app.drm.note("Pat", device, "127.0.0.1", 3, "FC One", "widevine", ("fc1", "9"))
        live()
        status, body, _ = self.call("play", self.pat)
        self.assertEqual((status, self.call("stop", self.pat, b"")[0], len(self.app.drm.held())), (200, 200, 1))
        self.assertEqual(self.call("widevine/master.m3u8", self.rae)[0], 200)    # another device's
        self.assertEqual(len(self.app.drm.held()), 1)
        manifest = urllib.parse.urlsplit(json.loads(body)["streams"][0]["drm"]["manifest_url"])
        self.assertEqual(self.call("%s?%s" % (manifest.path, manifest.query))[0], 200)         # as a player asks: no header
        self.assertEqual(self.app.drm.held(), [])
        live()
        self.assertEqual(self.call("widevine/master.m3u8", self.pat)[0], 200)
        self.assertEqual(self.app.drm.held(), [])

    def play(self, token=None):
        status, body, response = self.call("play", token)
        self.assertEqual((status, response.getheader("Cache-Control")), (200, "no-store"), body)
        return json.loads(body)

    def manifest(self, answer, system=0):
        """The manifest address without its origin, which is the Base URL and not this test's server."""
        url = urllib.parse.urlsplit(answer["streams"][system]["drm"]["manifest_url"])
        self.assertEqual((url.scheme, url.netloc), ("http", "coax:7780"))
        return url.path + ("?" + url.query if url.query else "")

    def test_play_names_each_playable_system_fairplay_first(self):
        self.resolve(FAIRPLAY, widevine=BESIDE, fairplay_content_id="made-up-content")
        fairplay, widevine = self.play(self.pat)["streams"]
        base = "http://coax:7780/client/v1/recordings/%s/" % self.rec
        for stream, system, key_system in ((fairplay, "fairplay", "com.apple.fps"),
                                           (widevine, "widevine", "com.widevine.alpha")):
            drm = stream["drm"]
            self.assertEqual((stream["kind"], drm["type"], drm["key_system"], drm["license_url"]),
                             ("hls", system, key_system, base + system + "/license"))
            self.assertEqual(drm["manifest_url"].partition("?t=")[0], base + system + "/master.m3u8")
        self.assertEqual((fairplay["drm"]["certificate_url"], fairplay["drm"]["content_id"]),
                         (base + "fairplay/certificate", "made-up-content"))
        self.assertEqual({"certificate_url", "content_id"} & set(widevine["drm"]), set())
        self.app.recorders.store.update(self.rec, systems=["widevine"])
        self.assertEqual([s["drm"]["type"] for s in self.play(self.pat)["streams"]], ["widevine"])
        self.app.recorders.store.update(self.rec, systems=["fairplay"])
        self.no_provider()   # no entry to name a content id: it still plays as far as the playlists go
        self.assertNotIn("content_id", self.play(self.pat)["streams"][0]["drm"])

    def test_the_manifest_address_plays_with_no_header(self):
        answer = self.play(self.pat)
        for system in (0, 1):
            with remote():
                address = self.manifest(answer, system)
                tracks = self.addresses(self.text(address))
                # The same t= all the way down: one that got a new one at each master would never end.
                self.assertEqual({a.partition("?")[2] for a in tracks}, {address.partition("?")[2]})
                self.assertEqual({self.call(a)[0] for a in tracks}, {200})

    def test_a_t_of_another_recording_is_refused_on_the_master(self):
        self.next_program()
        other = self.started(self.rae)
        with remote():
            self.assertEqual(self.call("widevine/master.m3u8?t=" + self.mint(other))[0], 401)

    def test_a_signed_out_devices_t_is_refused_on_the_master(self):
        address = self.manifest(self.play(self.pat))
        self.app.devices.revoke(next(d["id"] for d in self.app.devices.list() if d["user"] == self.app.users.id_of("Pat")))
        self.assertEqual(self.call(address)[0], 401)   # at home too
        with remote():
            self.assertEqual(self.call(address)[0], 401)

    def test_a_limited_account_gets_404_on_play_and_on_the_master_by_t(self):
        address = self.manifest(self.play(self.rae))   # Pat made it: the limit hides it from Rae
        with remote():
            self.assertEqual(self.call(address)[0], 200)
            self.app.users.update("Rae", grants={"lineups": "all", "add": [], "cut": ["3"]})
            self.assertEqual((self.call("play", self.rae)[0], self.call(address)[0]), (404, 404))

    def test_a_profile_cut_hides_it_from_play_and_the_master_by_t(self):
        address = self.manifest(self.play(self.pat))
        pid = self.app.users.add_profile("Pat", "Kids")
        self.app.users.set_profile("Pat", pid, cut=["3"])
        device = next(d for d in self.app.devices.list() if d["user"] == self.app.users.id_of("Pat"))
        self.app.devices.set_profile(device["id"], pid)
        self.assertEqual((self.call("play", self.pat)[0], self.call(address)[0]), (404, 404))

    def test_at_home_without_a_device_there_is_no_t(self):
        answer = self.play()
        self.assertNotIn("?", self.manifest(answer))
        self.text(self.manifest(answer))

    def test_play_gives_this_users_position_and_the_length(self):
        self.assertEqual(self.position(self.rec, 12.5), 204)
        for token, position in ((self.pat, 12.5), (self.rae, 0)):
            answer = self.play(token)
            row = self.list(token)[0]
            self.assertEqual((answer["position"], answer["in_progress"]), (position, True))
            self.assertAlmostEqual(answer["duration"], row["duration"], delta=5)
        self.app.recorders.stop(self.rec)
        answer = self.play(self.pat)
        self.assertEqual((answer["duration"], answer["in_progress"]), (self.list()[0]["duration"], False))

    def test_nothing_saved_yet_is_404(self):
        self.next_program()
        self.rec = self.started(self.rae)
        status, body, _ = self.call("play", self.rae)
        self.assertEqual((status, json.loads(body)), (404, {"error": "nothing of this recording can be played yet"}))

    def test_the_play_fixture_matches_the_contract(self):
        self.resolve(FAIRPLAY, widevine=BESIDE, fairplay_content_id="made-up-content")
        self.assertEqual(self.position(self.rec, 12.5), 204)
        with remote():
            self.assertAnswer(self.play(self.pat), "recording-play")


class LicenseTests(PlaybackCase):
    def test_saved_recording_after_external_tuner_migration(self):
        def migrate(cfg):
            next(p for p in cfg["providers"] if p["id"] == "fc1").update(
                external_token="test-secret", external_mixed=True)
        self.mutate(migrate)
        self.assertEqual(self.license()[0], 200)
        self.assertEqual(self.fake.requests[-1]["headers"]["X-FC-Key-URI"], "skd://one")
        headers = {"X-FC-Key-URI": "skd://example/recording"}
        self.assertEqual(self.call("fairplay/license", self.pat, KEY_REQUEST, **headers)[0], 200)
        sent = self.fake.requests[-1]
        self.assertEqual(sent["headers"]["X-FC-Key-URI"], headers["X-FC-Key-URI"])
        self.assertEqual(sent["body"], KEY_REQUEST)
        self.assertNotIn("Authorization", sent["headers"])
        self.assertEqual(self.license("widevine")[0], 200)

    def test_the_key_request_goes_as_it_is(self):
        with remote():
            for system, path, want in (("fairplay", FP + "/license", b"\x00CKC\xff"), ("widevine", "/play/src/license/9", b"KEYS")):
                with self.assertLogs("coax", "INFO") as logs:
                    status, body, response = self.call(system + "/license", self.pat, KEY_REQUEST)
                self.assertEqual([r.getMessage() for r in logs.records],
                                 ["[recording %s] %s license ready for 127.0.0.1 (Sam's phone, app)" % (self.rec, system)])
                self.assertEqual((status, body, response.getheader("Cache-Control")), (200, want, "no-store"))
                sent = self.fake.requests[-1]
                self.assertEqual((sent["key"], sent["body"]), (path, KEY_REQUEST))
                self.assertEqual(sent["headers"].get("X-Source-Secret"), "s" if system == "widevine" else None)
            with self.assertLogs("coax", "INFO") as logs:
                self.assertEqual(self.call("fairplay/certificate", self.pat)[:2], (200, b"CERT"))
            self.assertEqual([r.getMessage() for r in logs.records],
                             ["[recording %s] fairplay certificate ready for 127.0.0.1 (Sam's phone, app)" % self.rec])
        for folder, _dirs, names in os.walk(self.root):
            for name in names:
                with open(os.path.join(folder, name), "rb") as handle:
                    saved = handle.read()
                self.assertFalse(KEY_REQUEST in saved or b"CKC" in saved, name)

    def test_it_needs_no_lineup(self):
        """The channel can leave the lineups, the recording stays."""
        self.mutate(lambda cfg: (cfg["lineups"][0]["channels"].remove(3), cfg["channels"].pop()))
        self.assertEqual(self.license(), (200, b"\x00CKC\xff"))

    def test_too_large_or_empty(self):
        self.assertEqual(self.call("fairplay/license", self.pat, b"x" * ((128 << 10) + 1))[0], 413)
        self.assertEqual(self.call("fairplay/license", self.pat, b"")[0], 400)
        self.assertEqual(self.fake.requests, [])

    def test_a_stream_that_is_gone(self):
        def answers():
            return [(status, json.loads(body)) for status, body in
                    (self.license(), self.license("widevine"), self.call("fairplay/certificate", self.pat)[:2])]
        for enabled, status in ((False, 410), (True, 200)):
            self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1").update(enabled=enabled))
            self.assertEqual(self.license()[0], status)
        self.assertEqual(self.license()[0], 200)
        self.app.recorders.store.update(self.rec, stream="77")
        with self.assertLogs("coax.server", "WARNING") as logs:
            self.assertEqual(answers(), [(410, GONE)] * 3)
        self.assertEqual([r.getMessage() for r in logs.records], [
            "[recording %s] %s failed for 127.0.0.1 (Sam's phone, app): its channel is gone from FastChannels, or the provider is off" % (self.rec, step)
            for step in ("fairplay license", "widevine license", "fairplay certificate")])
        self.app.recorders.store.update(self.rec, stream="9")
        self.no_provider()
        self.assertEqual(answers(), [(410, GONE)] * 3)
        self.assertEqual(self.app.recorders.store.get(self.rec)["refused"], [])
        self.text("fairplay/master.m3u8", self.pat)

    def test_the_log_says_when_fastchannels_has_no_key_address(self):
        with mock.patch("app.drmrelay.addresses", return_value=None), self.assertLogs("coax.server", "WARNING") as logs:
            self.assertEqual([self.license()[0], self.call("fairplay/certificate", self.pat)[0]], [404] * 2)
        self.assertEqual([r.getMessage() for r in logs.records], [
            "[recording %s] fairplay %s failed for 127.0.0.1 (Sam's phone, app): FastChannels has no address for it" % (self.rec, step)
            for step in ("license", "certificate")])

    def test_a_certificate_that_fails(self):
        self.fake.set(FP + "/certificate", (503, {}, b"no: token=abc"))
        with self.assertLogs("coax.server", "WARNING") as logs:
            self.assertEqual(self.call("fairplay/certificate", self.pat)[0], 424)
        self.assertEqual([r.getMessage() for r in logs.records], [
            "[recording %s] fairplay certificate failed for 127.0.0.1 (Sam's phone, app): certificate: FastChannels answered HTTP 503" % self.rec])

    def test_a_key_is_no_change_in_the_audit_and_no_live_play(self):
        self.license()
        self.assertEqual([r for r in audit.read(self.store.data_dir) if "license" in r.get("path", "")], [])
        self.assertEqual(self.rows(), [])


class RefusalTests(PlaybackCase):
    def refuse(self, status=403):
        self.fake.set(FP + "/license", (status, {}, b"secret account details"))

    def marks(self):
        return self.app.recorders.store.get(self.rec)["refused"]

    def since(self):
        return self.list()[0]["unlicensed_since"]

    def older(self, seconds=121):
        self.app.recorders.store.update(self.rec, refused=[dict(m, time=m["time"] - seconds) for m in self.marks()])

    def test_two_plays_it_refuses(self):
        self.refuse()
        status, body = self.license()
        self.assertEqual((status, json.loads(body)), (424, {"error": "license: FastChannels answered HTTP 403"}))
        self.license()   # the same play asks for the sound's key too
        self.assertEqual(([m["user"] for m in self.marks()], self.since()), ([self.app.users.id_of("Pat")], None))
        self.older(100)
        self.license()
        self.assertEqual(len(self.marks()), 1)
        self.older()
        self.license()
        self.assertEqual([m["user"] for m in self.marks()], [self.app.users.id_of("Pat")] * 2)
        self.assertEqual(self.since(), int(self.marks()[0]["time"]))
        self.assertIs(type(self.since()), int)

    def test_two_users_and_a_key_that_comes(self):
        self.refuse()
        self.license()
        self.license(token=self.admin)
        self.assertEqual([m["user"] for m in self.marks()], [self.app.users.id_of(n) for n in ("Pat", "Keith")])
        self.assertIsNotNone(self.since())
        self.assertEqual(self.license("widevine"), (200, b"KEYS"))
        self.assertEqual((self.marks(), self.since()), ([], None))

    def test_no_answer_is_no_refusal(self):
        for status in (500, 502, 307):
            self.refuse(status)
            self.assertEqual(self.license()[0], 424)
        self.fake.set(FP + "/license", (200, {}, b""))
        self.assertEqual(self.license()[0], 424)
        self.fake.close()
        self.assertEqual(self.license()[0], 424)
        self.assertEqual(self.marks(), [])

    def test_a_disk_that_fails_changes_no_answer(self):
        self.refuse()
        self.license()
        with mock.patch.object(self.app.recorders.store, "update", side_effect=OSError("full")):
            with self.assertLogs("coax.server", "WARNING") as logs:
                self.assertEqual(self.license("widevine"), (200, b"KEYS"))
                self.assertEqual(self.license(token=self.admin)[0], 424)
        lines = [r.getMessage() for r in logs.records]
        self.assertEqual(["%s: OSError" % self.rec in line for line in lines[:2]], [True, True])
        self.assertEqual(lines[2:], ["[recording %s] fairplay license failed for 127.0.0.1 (Sam's phone, app): license: FastChannels answered HTTP 403" % self.rec])
