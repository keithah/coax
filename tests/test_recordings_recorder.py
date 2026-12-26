"""The recorder (app.recordings.recorder) against a made-up source: polls are driven by hand and the clock is fake."""
import http.server
import os
import re
import tempfile
import threading
import unittest
from collections import namedtuple
from unittest import mock

from app import drmrelay
from app.recordings import hls, recorder, store

Usage = namedtuple("Usage", "total used free")
CDN = "https://8.8.8.8/live"
TOKEN = "made-up-token"
PROVIDER = {"id": "fc1", "type": "fastchannels", "server": "http://127.0.0.1:5000"}
FP = "/play/src/9/fairplay"
ENTRY = {"license_type": "fairplay", "xmltv_id": "src.9", "preview_url": FP + ".m3u8", "license_url": FP + "/license",
         "server_certificate_url": FP + "/certificate",
         "widevine": {"license_type": "widevine", "preview_url": "/play/src/9.mpd", "manifest_kind": "dash",
                      "license_url": "/play/src/license/9"}}
FAIRPLAY_KEY = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://%s",KEYFORMAT="com.apple.streamingkeydelivery"'
WIDEVINE_KEY = ('#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;base64,%s",'
                'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"')
VARIANT = "#EXT-X-STREAM-INF:BANDWIDTH=5000000,AUDIO=\"aud\""
AUDIO = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English"'
MUXED = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Main"'
CHANNEL = {"uid": "c1", "name": "Raccoon Network HD"}


def both(key="one"):
    return (FAIRPLAY_KEY % key, WIDEVINE_KEY % key)


def init(kid):
    return b"init" + b"tenc" + bytes(8) + kid * 16


class Clock:
    now = 1000.0

    def time(self):
        return self.now


class Source:
    """A relay and a fetch in one: a master with one video and one audio track, 4 s segments, a sliding window."""

    def __init__(self):
        self.session = 1               # in every address, so an old one can be told from a new one
        self.asked = 0
        self.expired = set()           # sessions whose playlists answer 403
        self.refusing = set()          # sessions whose segments answer 403, not their playlists
        self.broken = set()            # names that answer 404
        self.down = False
        self.first, self.count = 100, 6
        self.keys = {}                 # segment number -> its key lines, from there on
        self.addresses = {}            # name -> the address the playlists give for it instead
        self.inits = {0: b"\x11"}      # segment number -> key id byte of the init segment, from there on
        self.extra = ""                # a line put in every media playlist
        self.extras = {}               # track -> a line put in its playlist only
        self.master = [AUDIO + ',URI="a.m3u8"', VARIANT, "v.m3u8"]
        self.requests = []
        self.on_fetch = None

    def manifest(self, provider, found):
        self.asked += 1
        if self.down:
            raise drmrelay.RelayError("manifest: FastChannels did not answer")
        return "%s/%d/master.m3u8?t=%s" % (CDN, self.session, TOKEN)

    def _at(self, table, n, default=None):
        started = [key for key in table if key <= n]
        return table[max(started)] if started else default

    def media(self, track):
        out = ["#EXTM3U", "#EXT-X-MEDIA-SEQUENCE:%d" % self.first] + [self.extra, self.extras.get(track, "")]
        keys = kid = None
        for n in range(self.first, self.first + self.count):
            if self._at(self.keys, n, both()) != keys:
                keys = self._at(self.keys, n, both())
                out += keys
            if self._at(self.inits, n) != kid:
                kid = self._at(self.inits, n)
                out.append('#EXT-X-MAP:URI="%s-init-%d.mp4?t=%s"' % (track, kid[0], TOKEN))
            out += ["#EXTINF:4.0,", "%s-%d.mp4?t=%s" % (track, n, TOKEN)]
        return self.named("\n".join(out))

    def named(self, text):
        for name, address in self.addresses.items():
            text = re.sub(r"%s(\?t=[\w-]+)?" % re.escape(name), address, text)
        return text

    def __call__(self, url, provider, binary):
        self.requests.append(url)
        if self.on_fetch:
            self.on_fetch(url)
        session, name = url.partition("?")[0][len(CDN) + 1:].split("/")
        if self.down:
            return 0, b"" if binary else "", url
        if name in self.broken or (int(session) in self.expired):
            return 403, b"" if binary else "", url
        if name == "master.m3u8":
            return 200, self.named("\n".join(["#EXTM3U"] + self.master)), url
        if name.endswith(".m3u8"):
            return 200, self.media(name[0]), url
        if int(session) in self.refusing:
            return 403, b"", url
        if "-init-" in name:
            return 200, init(bytes([int(name.split("-")[2].split(".")[0])])), url
        return 200, name.encode(), url


class ByHand(recorder.Recorders):
    """No threads: the test polls."""

    def _spawn(self, reader):
        pass


class RecorderCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.store = store.Store(self.root)
        self.source, self.clock = Source(), Clock()
        self.resolved = {"s1": ENTRY}
        state = mock.patch.object(recorder, "_load_state", lambda provider_id: {"resolved": self.resolved})
        state.start()
        self.addCleanup(state.stop)
        self.recorders = self.make()
        usage = mock.patch("app.recordings.store.shutil.disk_usage", return_value=Usage(9, 0, 1 << 40))
        self.usage = usage.start()
        self.addCleanup(usage.stop)

    def make(self, kind=ByHand):
        return kind(self.store, self.source, lambda: {"providers": [PROVIDER]}, fetch=self.source, clock=self.clock)

    def start(self, seconds=600, owner="pat"):
        return self.recorders.start(owner, CHANNEL, PROVIDER, ENTRY, "s1", self.clock.now + seconds)["id"]

    def poll(self, rec_id, slide=0):
        """The source moves on by some segments and the clock with it, then one poll."""
        self.source.first += slide
        self.clock.now += slide * 4
        return self.recorders._running[rec_id].poll_once()

    def wait(self, rec_id, seconds):
        """The clock goes on by this much, the source does not; one poll."""
        self.clock.now += seconds
        return self.poll(rec_id)

    def rows(self, rec_id, track="v0"):
        return self.store.rows(rec_id, track)

    def files(self, rec_id, track="v0"):
        return [row["file"] for row in self.rows(rec_id, track)]

    def saved(self, rec_id, track="v0"):
        """What the saved files hold: the made-up segments name themselves."""
        out = []
        for name in self.files(rec_id, track):
            with open(self.store.path(rec_id, name), "rb") as handle:
                out.append(handle.read().decode())
        return out

    def gaps(self, rec_id, track="v0"):
        return [row["discontinuity"] for row in self.rows(rec_id, track)]


class SharedCopyTests(RecorderCase):
    def copy(self):
        return recorder.shared_copy(PROVIDER, ENTRY, self.source, self.source)

    def test_both_systems_on_fmp4(self):
        self.assertEqual(self.copy(), "%s/1/master.m3u8?t=%s" % (CDN, TOKEN))

    def test_a_later_group_without_widevine(self):
        self.source.keys = {104: both()[:1]}
        self.assertIsNone(self.copy())

    def test_clear_segments_between_protected_ones(self):
        self.source.keys = {102: ("#EXT-X-KEY:METHOD=NONE",), 104: both("two")}
        self.assertTrue(self.copy())

    def test_nothing_protected(self):
        self.source.keys = {0: ()}
        self.assertIsNone(self.copy())

    def test_mpeg_ts_segments(self):
        self.source.inits = {}
        self.assertIsNone(self.copy())

    def test_no_widevine_license_address(self):
        """The playlist has a Widevine key all the same."""
        without = {key: value for key, value in ENTRY.items() if key != "widevine"}
        for entry in (without, dict(without, widevine=dict(ENTRY["widevine"], license_url=""))):
            self.assertIsNone(recorder.shared_copy(PROVIDER, entry, self.source, self.source))
        self.assertEqual(self.source.asked, 0)

    def test_no_fairplay_entry(self):
        self.assertIsNone(recorder.shared_copy(PROVIDER, {}, self.source, self.source))
        self.assertEqual(self.source.asked, 0)


class StartTests(RecorderCase):
    def refused(self, text, **more):
        with self.assertRaises(recorder.Refused) as caught:
            self.start(**more)
        self.assertEqual(str(caught.exception), text)

    def test_a_manifest_served_as_bytes_is_no_shared_copy(self):
        self.source.manifest = lambda provider, found: b"<MPD/>"
        self.assertIsNone(recorder.shared_copy(PROVIDER, ENTRY, self.source, self.source))

    def test_no_shared_copy_is_refused(self):
        self.source.keys = {0: both()[:1]}
        self.refused("this channel has no copy that plays on every device yet")
        self.assertEqual(self.store.all(), [])

    def test_no_folder_is_refused(self):
        self.store.root = os.path.join(self.root, "missing")
        self.refused("the recordings folder is not available")

    def test_a_disk_below_the_floor_is_refused(self):
        self.usage.return_value = Usage(9, 9, store.FLOOR - 1)
        self.refused("the recordings disk is full")
        self.assertEqual((os.listdir(self.root), self.source.asked), ([], 0))
        self.usage.return_value = Usage(9, 9, store.FLOOR)
        self.start()

    def test_same_owner_and_stream_is_refused(self):
        first = self.start()
        self.refused("you are already recording this channel")
        self.start(owner="sam")
        self.recorders.stop(first)
        self.start()

    def test_two_starts_at_once_make_one(self):
        def again(url):
            self.source.on_fetch = None
            self.refused("you are already recording this channel")
        self.source.on_fetch = again
        self.start()
        self.assertEqual(len(self.store.all()), 1)

    def test_a_form_it_cannot_read_is_refused(self):
        self.source.extra = "#EXT-X-BYTERANGE:100@0"
        self.refused("this channel's stream is in a form coax cannot record yet")

    def test_a_silent_source_is_not_called_uncopyable(self):
        for name in ("master.m3u8", "v.m3u8"):
            self.source.broken = {name}
            self.refused("this channel's stream did not answer, try again")
        self.source.down = True
        self.refused("this channel's stream did not answer, try again")
        self.source.down, self.source.broken = False, set()
        self.start()


class PollTests(RecorderCase):
    def test_first_poll_takes_newest_three(self):
        rec_id = self.start()
        self.assertEqual(self.poll(rec_id), recorder.POLL)
        self.assertEqual(self.saved(rec_id), ["v-103.mp4", "v-104.mp4", "v-105.mp4"])
        self.assertEqual(self.saved(rec_id, "a0"), ["a-103.mp4", "a-104.mp4", "a-105.mp4"])

    def test_each_poll_saves_new_segments(self):
        rec_id = self.start()
        for slide in (0, 0, 1, 2):
            self.poll(rec_id, slide)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 109)])
        self.assertEqual(self.gaps(rec_id), [False] * 6)
        row = self.rows(rec_id)[0]
        self.assertRegex(row["file"], r"^v0-\d+\.mp4$")
        self.assertRegex(row["map"], r"^v0-init-[0-9a-f]{8}\.mp4$")
        self.assertEqual((row["duration"], row["keys"]), (4.0, list(both())))
        self.assertEqual(set(row), {"file", "duration", "keys", "map", "discontinuity"})
        with open(self.store.path(rec_id, row["map"]), "rb") as handle:
            self.assertEqual(handle.read(), init(b"\x11"))
        self.assertEqual(sum("v-init-" in url for url in self.source.requests), 1)

    def test_systems_and_key_ids_union(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.inits = {0: b"\x11", 106: b"\x22"}
        self.poll(rec_id, 1)
        rec = self.store.get(rec_id)
        self.assertEqual((rec["systems"], rec["key_ids"]), (["fairplay", "widevine"], ["11" * 16, "22" * 16]))

    def test_key_change_mid_recording(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.keys = {106: both("two")}
        self.poll(rec_id, 2)
        self.assertEqual([row["keys"] for row in self.rows(rec_id)], [list(both())] * 3 + [list(both("two"))] * 2)

    def test_a_group_not_every_device_can_play_is_left_out(self):
        rec_id = self.start(seconds=6000)
        self.poll(rec_id)
        self.source.keys = {106: both()[:1], 108: ('#EXT-X-KEY:METHOD=AES-128,URI="https://8.8.8.8/key?t=%s"' % TOKEN,),
                            110: both("two"), 112: ("#EXT-X-KEY:METHOD=NONE",)}
        self.source.inits = {0: b"\x11", 106: b"\x22", 110: b"\x33"}
        with self.assertLogs("coax.recordings", "WARNING") as logs:
            for _ in range(9):
                self.poll(rec_id, 1)
        self.assertEqual(logs.output, ["WARNING:coax.recordings:recording %s (Raccoon Network HD): segments that not "
                                       "every device can play are left out" % rec_id])
        good = [103, 104, 105, 110, 111, 112, 113, 114]
        for track in ("v0", "a0"):
            self.assertEqual(self.saved(rec_id, track), ["%s-%d.mp4" % (track[0], n) for n in good])
            self.assertEqual(self.gaps(rec_id, track), [False] * 3 + [True] + [False] * 4)
            for system in (hls.FAIRPLAY, hls.WIDEVINE):
                self.assertEqual(hls.media(self.rows(rec_id, track), system, True, str).count("#EXTINF"), len(good))
            with open(os.path.join(self.root, rec_id, track + ".jsonl"), encoding="utf-8") as handle:
                self.assertNotIn("https", handle.read())
        self.assertEqual([url for url in self.source.requests if re.search(r"-10[6-9]\.mp4|init-34", url)], [])

    def test_left_out_segments_do_not_ask_for_new_addresses(self):
        rec_id = self.start(seconds=6000)
        self.poll(rec_id)
        self.source.keys = {106: both()[:1]}
        for _ in range(30):
            self.poll(rec_id, 1)
        self.assertEqual((len(self.rows(rec_id)), self.source.asked), (3, 1))

    def test_failed_segment_is_retried(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.broken = {"v-106.mp4"}
        self.poll(rec_id, 2)
        self.assertEqual(self.saved(rec_id)[-1], "v-105.mp4")
        self.assertEqual(self.saved(rec_id, "a0")[-1], "a-107.mp4")
        self.source.broken = set()
        self.poll(rec_id)
        self.assertEqual(self.saved(rec_id)[-2:], ["v-106.mp4", "v-107.mp4"])
        self.assertEqual(self.gaps(rec_id), [False] * 5)

    def test_failed_first_segment_is_retried(self):
        self.source.broken = {"v-103.mp4"}
        rec_id = self.start()
        self.poll(rec_id)
        self.source.broken = set()
        self.poll(rec_id, 1)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 107)])

    def test_failed_playlist_is_retried(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.broken = {"v.m3u8"}
        self.poll(rec_id, 1)
        self.source.broken = set()
        self.poll(rec_id, 1)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 108)])
        self.assertEqual(self.gaps(rec_id), [False] * 5)

    def test_segment_out_of_window_is_gap(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.down = True
        self.poll(rec_id, 10)
        self.source.down = False
        for _ in range(3):
            self.poll(rec_id)
        self.assertEqual(self.saved(rec_id)[3:], ["v-%d.mp4" % n for n in range(110, 116)])
        self.assertEqual(self.gaps(rec_id)[3:], [True] + [False] * 5)

    def test_long_backlog_goes_on_at_once(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.count = 40
        self.clock.now += 34 * 4
        self.assertEqual(self.poll(rec_id), 0)
        while self.poll(rec_id) == 0:
            pass
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 140)])

    def missing(self, count=9):
        """A recording whose next segment, v-106, starts to fail now."""
        rec_id = self.start(seconds=6000)
        self.poll(rec_id)
        self.source.count, self.source.broken = count, {"v-106.mp4"}
        self.wait(rec_id, 4 * (count - 6))
        return rec_id

    def test_a_backlog_elsewhere_skips_no_segment(self):
        rec_id = self.missing(count=100)
        while self.poll(rec_id) == 0:
            pass
        self.assertEqual(self.saved(rec_id, "a0")[-1], "a-199.mp4")
        self.assertEqual(len(self.rows(rec_id)), 3)
        self.source.broken = set()
        while self.poll(rec_id) == 0:
            pass
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 200)])
        self.assertEqual(self.gaps(rec_id), [False] * 97)

    def test_a_backlog_elsewhere_stops_nothing(self):
        rec_id = self.start(seconds=6000)
        self.poll(rec_id)
        self.source.count, self.source.extras = 100, {"v": "#EXT-X-BYTERANGE:100@0"}
        while self.poll(rec_id) == 0:
            pass
        self.assertEqual(self.saved(rec_id, "a0")[-1], "a-199.mp4")
        self.assertEqual(self.store.get(rec_id)["state"], "recording")

    def test_a_segment_that_comes_in_time_is_no_gap(self):
        rec_id = self.missing()
        for _ in range(13):
            self.wait(rec_id, 23)
        self.assertEqual(len(self.rows(rec_id)), 3)
        self.source.broken = set()
        self.poll(rec_id)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 109)])
        self.assertEqual(self.gaps(rec_id), [False] * 6)

    def test_a_segment_that_never_comes_is_a_gap(self):
        rec_id = self.missing()
        self.wait(rec_id, 299)
        self.assertEqual((len(self.rows(rec_id)), len(self.rows(rec_id, "a0"))), (3, 6))
        self.wait(rec_id, 1)
        self.assertEqual(self.saved(rec_id)[3:], ["v-107.mp4", "v-108.mp4"])
        self.assertEqual(self.gaps(rec_id)[3:], [True, False])

    def test_an_init_segment_is_held_too(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.inits, self.source.broken = {0: b"\x11", 106: b"\x22", 107: b"\x33"}, {"v-init-34.mp4"}
        self.poll(rec_id, 2)
        self.wait(rec_id, 299)
        self.assertEqual(len(self.rows(rec_id)), 3)
        self.wait(rec_id, 1)
        self.assertEqual((self.saved(rec_id)[3:], self.gaps(rec_id)[3:]), (["v-107.mp4"], [True]))

    def test_a_segment_gone_from_the_playlist_is_a_gap(self):
        rec_id = self.missing()
        self.poll(rec_id, 7)
        self.assertEqual(self.saved(rec_id)[3:], ["v-%d.mp4" % n for n in range(107, 116)])
        self.assertEqual(self.gaps(rec_id)[3:], [True] + [False] * 8)

    def test_a_missing_segment_at_the_end_is_a_gap(self):
        rec_id = self.start(seconds=8)
        self.poll(rec_id)
        self.source.broken = {"v-106.mp4"}
        self.poll(rec_id, 1)
        self.assertIsNone(self.poll(rec_id, 1))
        self.assertEqual((self.saved(rec_id)[3:], self.gaps(rec_id)[3:]), (["v-107.mp4"], [True]))
        self.assertEqual(self.store.get(rec_id)["state"], "done")

    def test_an_outage_past_the_end_ends_the_recording(self):
        rec_id = self.start(seconds=8)
        self.poll(rec_id)
        self.source.count, self.source.refusing = 1000, {1}
        asked = len(self.source.requests)

        def slow(url):
            self.clock.now += 20 * (".m3u8" not in url)
        self.source.on_fetch = slow
        self.clock.now += 8
        while self.poll(rec_id) == 0:
            pass
        self.assertLess(len(self.source.requests) - asked, 25)
        self.assertEqual(self.store.get(rec_id)["state"], "done")

    def test_an_unreachable_playlist_never_stops_it(self):
        rec_id = self.start(seconds=90000)
        self.poll(rec_id)
        self.source.broken = {"v.m3u8", "a.m3u8"}
        for _ in range(20):
            self.assertEqual(self.wait(rec_id, 4000), recorder.POLL)
        self.assertEqual(self.store.get(rec_id)["state"], "recording")

    def test_one_manifest_request_per_recording(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.poll(rec_id, 1)
        self.assertEqual(self.source.asked, 1)
        self.recorders = self.make()
        self.recorders.resume_all()
        self.poll(rec_id, 1)
        self.assertEqual(self.source.asked, 2)

    def test_one_garbled_playlist_is_retried(self):
        rec_id = self.start()
        self.poll(rec_id)
        for extra in ("#EXTINF:", "", "#EXTINF:", ""):
            self.source.extra = extra
            self.assertEqual(self.poll(rec_id, 1), recorder.POLL)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 110)])
        self.assertEqual(self.gaps(rec_id), [False] * 7)

    def test_numbering_that_starts_over(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.first = -1
        for _ in range(5):
            self.poll(rec_id, 1)
        self.assertEqual(len(self.rows(rec_id)), 3)
        self.poll(rec_id, 1)
        self.poll(rec_id, 1)
        self.assertEqual(self.saved(rec_id)[3:], ["v-%d.mp4" % n for n in range(5, 12)])
        self.assertEqual(self.gaps(rec_id)[3:], [True] + [False] * 6)
        numbers = [int(name[3:-4]) for name in self.files(rec_id)]
        self.assertEqual(numbers, sorted(set(numbers)))

    def test_an_old_playlist_is_ignored(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.first -= 2
        self.poll(rec_id)
        self.source.first += 3
        self.poll(rec_id)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 107)])

    def test_old_playlists_around_an_outage_are_ignored(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.first -= 2
        self.poll(rec_id)
        self.source.down = True
        for _ in range(6):
            self.wait(rec_id, 4)
        self.source.down = False
        self.poll(rec_id)
        for track in ("v0", "a0"):
            self.assertEqual(self.saved(rec_id, track), ["%s-%d.mp4" % (track[0], n) for n in range(103, 106)])

    def test_expired_address_is_asked_again(self):
        rec_id = self.start()
        self.poll(rec_id)
        asked = self.source.asked
        self.source.expired, self.source.session = {1}, 2
        self.poll(rec_id, 1)
        self.poll(rec_id, 1)
        self.assertEqual(self.source.asked, asked + 1)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 108)])
        self.assertEqual([track["id"] for track in self.store.get(rec_id)["tracks"]], ["a0", "v0"])

    def test_expired_segment_addresses_are_asked_again(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.refusing, self.source.session = {1}, 2
        self.poll(rec_id, 1)
        for _ in range(20):
            self.wait(rec_id, 4)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 107)])

    def test_an_old_playlist_right_after_a_gap(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.broken = {"v-%d.mp4" % n for n in range(120, 126)}
        self.poll(rec_id, 20)
        self.source.first -= 6
        with self.assertNoLogs("coax.recordings", "WARNING"):
            self.poll(rec_id)
        self.source.first, self.source.broken = 120, set()
        self.poll(rec_id)
        self.assertEqual(self.saved(rec_id)[3:], ["v-%d.mp4" % n for n in range(120, 126)])
        self.assertEqual(self.gaps(rec_id)[3:], [True] + [False] * 5)

    def test_a_new_master_order_keeps_each_track(self):
        low = "#EXT-X-STREAM-INF:BANDWIDTH=1"
        self.source.master = [VARIANT, "v.m3u8", low, "w.m3u8"]
        rec_id = self.start()
        self.poll(rec_id)
        self.source.expired, self.source.session = {1}, 2
        self.source.master = [low, "w.m3u8", VARIANT, "v.m3u8"]
        self.poll(rec_id, 1)
        self.poll(rec_id)
        self.assertEqual(self.saved(rec_id)[-1], "v-106.mp4")
        self.assertEqual(self.saved(rec_id, "v1")[-1], "w-106.mp4")

    def test_asking_again_backs_off(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.down, asked = True, self.source.asked
        for _ in range(100):
            self.poll(rec_id)
        self.assertLess(self.source.asked - asked, 2)
        for _ in range(100):
            self.assertEqual(self.wait(rec_id, 4), recorder.POLL)
        self.assertLess(self.source.asked - asked, 12)

    def test_muxed_audio_is_listed_not_fetched(self):
        self.source.master = [MUXED, VARIANT, "v.m3u8"]
        rec_id = self.start()
        self.poll(rec_id)
        self.assertEqual(self.store.get(rec_id)["tracks"], [{"id": "a0", "kind": "audio", "line": MUXED, "url": ""},
                                                            {"id": "v0", "kind": "video", "line": VARIANT}])
        self.assertEqual((len(self.rows(rec_id)), self.rows(rec_id, "a0")), (3, []))

    def test_no_address_on_disk_or_in_logs(self):
        with self.assertLogs("coax.recordings", "DEBUG") as logs:
            rec_id = self.start()
            self.poll(rec_id)
            self.source.broken = {"v.m3u8", "a-106.mp4"}
            self.poll(rec_id, 1)
            self.source.on_fetch = mock.Mock(side_effect=RuntimeError("%s?t=%s" % (CDN, TOKEN)))
            self.poll(rec_id, 1)
        self.assertGreater(len(logs.output), 2)
        texts = list(logs.output)
        folder = os.path.join(self.root, rec_id)
        for name in os.listdir(folder):
            if not name.endswith(".mp4"):
                with open(os.path.join(folder, name), encoding="utf-8") as handle:
                    texts.append(handle.read())
        for text in texts:
            self.assertNotIn(TOKEN, text)
            self.assertNotIn("8.8.8.8", text)
        self.assertNotIn("skd://", "".join(logs.output))


INSIDE = ("http://127.0.0.1/x.mp4", "http://192.168.1.5/x.mp4", "http://[::1]/x.mp4", "file:///etc/hosts")


class AddressTests(RecorderCase):
    WARNING = "the source named an address inside this network"

    def polls(self, count=7):
        """What a recording of some polls logs about addresses; none inside this network was ever asked for."""
        with self.assertLogs("coax.recordings", "WARNING") as logs:
            rec_id = self.start()
            for _ in range(count):
                self.poll(rec_id)
        self.assertEqual([url for url in self.source.requests if url.startswith(INSIDE)], [])
        self.assertNotRegex("".join(logs.output), r"127\.0|192\.168|::1|etc/hosts")
        self.assertEqual([line for line in logs.output if self.WARNING in line],
                         ["WARNING:coax.recordings:recording %s (Raccoon Network HD): %s" % (rec_id, self.WARNING)])
        return rec_id

    def test_segments_inside_this_network(self):
        self.source.addresses = {"v-%d.mp4" % (103 + i): url for i, url in enumerate(INSIDE)}
        rec_id = self.polls()
        self.assertEqual((self.rows(rec_id), len(self.rows(rec_id, "a0"))), ([], 3))
        self.poll(rec_id, 8)
        self.assertEqual(self.saved(rec_id)[0], "v-108.mp4")

    def test_an_init_segment_inside_this_network(self):
        self.source.addresses = {"v-init-17.mp4": INSIDE[0]}
        self.assertEqual(self.rows(self.polls()), [])

    def test_a_playlist_inside_this_network(self):
        self.source.addresses = {"a.m3u8": INSIDE[1]}
        rec_id = self.polls()
        self.assertEqual((len(self.rows(rec_id)), self.rows(rec_id, "a0")), (3, []))

    def test_a_start_reads_no_playlist_inside_this_network(self):
        self.source.addresses = {"v.m3u8": INSIDE[0]}
        with self.assertRaises(recorder.Refused):
            self.start()
        self.assertNotIn(INSIDE[0], self.source.requests)

    def test_a_public_address_is_fetched(self):
        self.source.addresses = {"v-104.mp4": "https://8.8.8.8/live/1/other.mp4"}
        rec_id = self.start()
        self.poll(rec_id)
        self.assertEqual(self.saved(rec_id), ["v-103.mp4", "other.mp4", "v-105.mp4"])


class EndTests(RecorderCase):
    def state(self, rec_id):
        rec = self.store.get(rec_id)
        return rec["state"], rec["reason"]

    def test_done_at_the_end(self):
        rec_id = self.start(seconds=6)
        self.poll(rec_id)
        self.assertEqual(self.poll(rec_id, 1), 2.0)
        self.clock.now += 2
        self.source.first += 1
        self.assertIsNone(self.poll(rec_id))
        self.assertEqual(self.state(rec_id), ("done", ""))
        self.assertEqual(self.saved(rec_id)[-1], "v-107.mp4")

    def test_an_outage_at_the_end_is_done(self):
        rec_id = self.start(seconds=4)
        self.poll(rec_id)
        self.source.on_fetch = mock.Mock(side_effect=RuntimeError("x"))
        self.assertIsNone(self.poll(rec_id, 1))
        self.assertEqual(self.state(rec_id), ("done", ""))

    def test_disk_full_stops_and_keeps(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.usage.return_value = Usage(9, 9, 0)
        self.assertIsNone(self.poll(rec_id, 1))
        self.assertEqual(self.state(rec_id), ("stopped", "the recordings disk is full"))
        self.assertEqual(self.saved(rec_id), ["v-103.mp4", "v-104.mp4", "v-105.mp4"])

    def test_a_channel_gone_from_fastchannels_goes_on(self):
        rec_id = self.start(seconds=1000)
        self.poll(rec_id)
        self.resolved = {}
        for _ in range(100):
            self.assertEqual(self.poll(rec_id, 1), recorder.POLL)
        self.source.expired, self.source.session = {1}, 2
        self.poll(rec_id, 1)
        self.poll(rec_id, 1)
        self.assertEqual((self.gaps(rec_id), self.saved(rec_id)[-1]), ([False] * 105, "v-207.mp4"))
        self.assertIsNone(self.poll(rec_id, 200))
        self.assertEqual(self.state(rec_id), ("done", ""))

    def test_a_good_read_starts_the_unreadable_time_again(self):
        rec_id = self.start(seconds=6000)
        self.poll(rec_id)
        for _ in range(3):
            self.source.extra = "#EXT-X-BYTERANGE:100@0"
            self.poll(rec_id)
            for _ in range(13):
                self.assertEqual(self.wait(rec_id, 23), recorder.POLL)
            self.source.extra = ""
            self.assertEqual(self.poll(rec_id, 1), recorder.POLL)
        self.assertEqual(self.gaps(rec_id), [False] * 6)

    def test_a_form_it_cannot_read_stops(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.extra = "#EXT-X-BYTERANGE:100@0"
        self.assertEqual(self.poll(rec_id), recorder.POLL)
        self.assertEqual(self.wait(rec_id, 299), recorder.POLL)
        self.assertIsNone(self.wait(rec_id, 1))
        self.assertEqual(self.state(rec_id), ("stopped", "this channel's stream is in a form coax cannot record yet"))

    def test_a_store_that_cannot_be_read_goes_on(self):
        rec_id = self.start()
        self.poll(rec_id)
        for error in (OSError("x"), ValueError("x")):
            with mock.patch.object(self.store, "get", side_effect=error):
                self.assertEqual(self.poll(rec_id, 1), recorder.POLL)
        with mock.patch.object(self.store, "append", side_effect=OSError("x")):
            self.assertEqual(self.poll(rec_id), recorder.POLL)
        self.poll(rec_id)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 108)])
        self.assertEqual(self.gaps(rec_id), [False] * 5)

    def test_a_deleted_recording_ends_quietly(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.on_fetch = lambda url: "v-106" in url and self.store.delete(rec_id)
        with self.assertNoLogs("coax.recordings", "WARNING"):
            self.poll(rec_id, 1)
            self.source.on_fetch = None
            self.assertIsNone(self.poll(rec_id))
        self.assertEqual(os.listdir(self.root), [])


class ResumeTests(RecorderCase):
    def test_resume_after_restart(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.recorders.close()
        self.assertEqual(self.store.get(rec_id)["state"], "recording")
        self.recorders = self.make()
        self.recorders.resume_all()
        self.recorders.resume_all()
        self.source.session = 2
        self.poll(rec_id, 2)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 108)])
        self.assertEqual(self.gaps(rec_id), [False] * 5)
        self.recorders.close()
        self.recorders = self.make()
        self.recorders.resume_all()
        self.poll(rec_id, 10)
        self.assertEqual(self.saved(rec_id)[5:], ["v-%d.mp4" % n for n in range(112, 118)])
        self.assertEqual(self.gaps(rec_id)[5:], [True] + [False] * 5)

    def test_rows_it_cannot_read_are_not_a_new_start(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.recorders = self.make()
        self.recorders.resume_all()
        with mock.patch.object(self.store, "rows", side_effect=OSError("x")):
            self.poll(rec_id, 2)
        self.poll(rec_id, 2)
        self.assertEqual(self.saved(rec_id), ["v-%d.mp4" % n for n in range(103, 110)])

    def test_resume_marks_ended_ones_done(self):
        rec_id, other = self.start(seconds=10), self.start(owner="sam")
        self.recorders = self.make()
        self.clock.now += 11
        self.recorders.resume_all()
        self.assertEqual(self.store.get(rec_id)["state"], "done")
        self.assertEqual(list(self.recorders._running), [other])

    def test_a_stopped_one_stays_stopped(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.recorders.stop(rec_id)
        self.assertEqual(self.store.get(rec_id)["state"], "stopped")
        self.recorders = self.make()
        self.recorders.resume_all()
        self.assertEqual(self.recorders._running, {})


class StopTests(RecorderCase):
    def test_a_stop_the_store_refuses_can_be_repeated(self):
        rec_id = self.start()
        self.poll(rec_id)
        with mock.patch.object(self.store, "update", side_effect=OSError("x")), self.assertRaises(OSError):
            self.recorders.stop(rec_id)
        self.assertEqual(self.poll(rec_id, 1), recorder.POLL)
        self.assertEqual(self.saved(rec_id)[-1], "v-106.mp4")
        self.recorders.stop(rec_id)
        self.assertEqual((self.recorders._running, self.store.get(rec_id)["state"]), ({}, "stopped"))
        self.start()


class ThreadTests(RecorderCase):
    def setUp(self):
        super().setUp()
        self.recorders = self.make(recorder.Recorders)
        self.addCleanup(self.recorders.close)
        self.fetched = threading.Event()
        self.source.on_fetch = lambda url: "v-105" in url and self.fetched.set()

    def reader(self, rec_id):
        self.assertTrue(self.fetched.wait(10))
        return self.recorders._running[rec_id]

    def test_stop_ends_the_thread(self):
        rec_id = self.start()
        reader = self.reader(rec_id)
        self.recorders.stop(rec_id)
        self.assertFalse(reader.thread.is_alive())
        self.assertEqual((self.recorders._running, self.store.get(rec_id)["state"]), ({}, "stopped"))
        self.recorders.stop(rec_id)
        self.recorders.stop("0" * 32)

    def test_close_ends_the_thread_not_the_recording(self):
        rec_id = self.start()
        reader = self.reader(rec_id)
        self.recorders.close()
        self.assertFalse(reader.thread.is_alive())
        self.assertEqual(self.store.get(rec_id)["state"], "recording")

    def test_nothing_is_saved_after_a_stop(self):
        go, inside = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def slow(url):
            if "v-103" in url:
                inside.set()
                go.wait(10)
        self.source.on_fetch = slow
        rec_id = self.start()
        self.assertTrue(inside.wait(10))
        reader = self.recorders._running[rec_id]
        with mock.patch.object(recorder, "STOP_WAIT", 0.01):
            self.recorders.stop(rec_id)
        go.set()
        reader.thread.join(10)
        self.assertEqual((self.rows(rec_id), self.store.get(rec_id)["state"]), ([], "stopped"))


class FetchTests(unittest.TestCase):
    def setUp(self):
        seen = self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                if self.path in ("/moved", "/loop"):
                    self.send_response(302)
                    self.send_header("Location", "/a/list.m3u8" if self.path == "/moved" else "/loop")
                    self.end_headers()
                    return
                body = b"#EXTM3U"
                self.send_response(404 if self.path == "/none" else 200)
                self.send_header("Content-Length", str(len(body) + (self.path == "/short")))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.root = "http://127.0.0.1:%d" % self.server.server_port

    def test_a_redirect_into_this_network_is_not_followed(self):
        self.assertEqual(recorder.fetch_source(self.root + "/moved", PROVIDER, True)[1], b"")
        self.assertEqual(self.seen, ["/moved"])

    def test_redirects_end(self):
        with mock.patch("app.plexserver.server._local_host", return_value=False):
            self.assertEqual(recorder.fetch_source(self.root + "/loop", PROVIDER, True)[:2], (0, b""))
        self.assertLess(len(self.seen), 12)

    @mock.patch("app.plexserver.server._local_host", lambda url: False)
    def test_the_default_fetch(self):
        self.assertEqual(recorder.fetch_source(self.root + "/moved", PROVIDER, False),
                         (200, "#EXTM3U", self.root + "/a/list.m3u8"))
        self.assertEqual(recorder.fetch_source(self.root + "/x", PROVIDER, True)[1], b"#EXTM3U")
        self.assertEqual(recorder.fetch_source(self.root + "/none", PROVIDER, True)[:2], (404, b""))

    def test_what_cannot_be_read_whole_is_no_answer(self):
        self.assertEqual(recorder.fetch_source(self.root + "/short", PROVIDER, True)[:2], (0, b""))
        with mock.patch.object(recorder, "MAX_SEGMENT", 3):
            self.assertEqual(recorder.fetch_source(self.root + "/x", PROVIDER, True)[:2], (0, b""))
        with mock.patch.object(recorder, "MAX_PLAYLIST", 3):
            self.assertEqual(recorder.fetch_source(self.root + "/x", PROVIDER, False)[:2], (0, ""))
        self.assertEqual(recorder.fetch_source("http://127.0.0.1:1/x", PROVIDER, True)[:2], (0, b""))


if __name__ == "__main__":
    unittest.main()
