"""The recorder (app.recordings.recorder) against a made-up source: polls are driven by hand and the clock is fake."""
import http.server
import os
import re
import tempfile
import threading
import unittest
from collections import namedtuple
from datetime import datetime, timezone
from unittest import mock

from app import admarkers, drmrelay
from app.recordings import hls, recorder, store

Usage = namedtuple("Usage", "total used free")
CDN = "https://8.8.8.8/live"
TOKEN = "made-up-token"
PROVIDER = {"id": "fc1", "type": "fastchannels", "server": "http://127.0.0.1:5000"}
FP = "/play/src/9/fairplay"
ENTRY = {"license_type": "fairplay", "xmltv_id": "src.9", "preview_url": FP + ".m3u8", "license_url": FP + "/license",
         "server_certificate_url": FP + "/certificate",
         "widevine": {"license_type": "widevine", "preview_url": "/play/src/9.m3u8",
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

    def manifest(self, provider, found, deadline=None):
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


def reader_of(recorders, rec_id):
    """The reader that feeds the recording."""
    return next(reader for reader in recorders._running.values() if rec_id in [member.id for member in reader.members])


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

    def begin(self, seconds=600, owner="pat", program=None):
        """(the recording, whether it is a new one); program is its start time."""
        return self.recorders.start(owner, CHANNEL, PROVIDER, ENTRY, "s1", self.clock.now + seconds,
                                    program and {"start": program, "title": "Program %d" % program})

    def start(self, *args, **more):
        return self.begin(*args, **more)[0]["id"]

    def poll(self, rec_id, slide=0):
        """The source moves on by some segments and the clock with it, then one poll."""
        self.source.first += slide
        self.clock.now += slide * 4
        return reader_of(self.recorders, rec_id).poll_once()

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

    def masters(self):
        """How often the source's master playlist was read."""
        return sum("master.m3u8" in url for url in self.source.requests)

    def state(self, rec_id):
        rec = self.store.get(rec_id)
        return rec["state"], rec["reason"]

    def gaps(self, rec_id, track="v0"):
        return [row["discontinuity"] for row in self.rows(rec_id, track)]


class SharedCopyTests(RecorderCase):
    def copy(self):
        """What the source is a copy for, None for no copy."""
        found = recorder.source_copy(PROVIDER, ENTRY, self.source, self.source)
        return found and found[1]

    def test_only_confirmed_date_range_duration_is_saved(self):
        tag = ('#EXT-X-PROGRAM-DATE-TIME:2026-12-29T12:00:00Z\n'
               '#EXT-X-DATERANGE:ID="a",CLASS="com.apple.hls.interstitial",START-DATE="2026-12-29T12:00:13Z",')
        self.source.extra = tag + "PLANNED-DURATION=8"
        rec_id = self.start()
        self.poll(rec_id)
        self.assertFalse(any("ads" in row for row in self.rows(rec_id)))
        self.source.extra = tag.replace("12:00:13", "12:00:21").replace('ID="a"', 'ID="b"') + "DURATION=6"
        self.poll(rec_id, slide=1)
        self.assertEqual(self.rows(rec_id)[-1]["ads"], [[1, 4]])

    def test_late_end_after_the_break_left_the_playlist(self):
        self.source.extra = ('#EXT-X-PROGRAM-DATE-TIME:2026-12-29T12:00:00Z\n'
                             '#EXT-X-DATERANGE:ID="a",START-DATE="2026-12-29T12:00:13Z",'
                             'SCTE35-OUT=0xFC,PLANNED-DURATION=258')
        rec_id = self.start()
        self.poll(rec_id)
        self.assertFalse(any("ads" in row for row in self.store.ad_rows(rec_id, "v0")))
        original = self.rows(rec_id)
        self.source.extra = ('#EXT-X-PROGRAM-DATE-TIME:2026-12-29T12:00:24Z\n'
                             '#EXT-X-DATERANGE:ID="a",END-DATE="2026-12-29T12:00:21Z"')
        with mock.patch.object(self.store, "rows", side_effect=AssertionError("read history")):
            self.poll(rec_id, slide=6)
        self.assertEqual(self.rows(rec_id)[:3], original)
        self.assertFalse(any("ads" in row for row in self.store.ad_rows(rec_id, "a0")))
        self.recorders.stop(rec_id, "done")
        reopened = store.Store(self.root)
        self.assertEqual(hls.ads(reopened.get(rec_id), lambda key: reopened.ad_rows(rec_id, key)),
                         [{"start": 1, "end": 9, "by": "source", "skip": True}])

    def test_late_dates_cannot_mark_undated_video(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.source.extra = ('#EXT-X-DATERANGE:ID="a",START-DATE="1970-01-01T00:16:40Z",'
                             'SCTE35-OUT=0xFC,DURATION=10')
        self.poll(rec_id)
        self.assertFalse(any("ads" in row for row in self.store.ad_rows(rec_id, "v0")))

    def test_bad_ad_metadata_cannot_interrupt_the_video(self):
        self.source.extra = "#EXT-X-CUE-OUT:invalid\n#EXT-X-DATERANGE:START-DATE=oops,SCTE35-OUT=bad"
        rec_id = self.start()
        self.poll(rec_id)
        self.assertEqual(len(self.rows(rec_id)), 3)
        self.assertFalse(any("ads" in row for row in self.rows(rec_id)))

    def test_recording_alone_reports_markers_for_its_stream(self):
        history = self.recorders.history = admarkers.History(self.root)
        media = self.source.media
        self.source.media = lambda track: media(track).replace("#EXTINF:", "#EXT-X-CUE-OUT:4\n#EXTINF:")
        with mock.patch.object(history, "manifest", wraps=history.manifest) as parse:
            rec_id = self.start()
            self.poll(rec_id)
            first = parse.call_count
            self.poll(rec_id)
            self.assertEqual(parse.call_count, first)
        self.assertIn(("fc1", "s1", "hls-cue"), history.rows)

    def test_both_systems_on_fmp4(self):
        self.assertEqual(recorder.source_copy(PROVIDER, ENTRY, self.source, self.source),
                         ("%s/1/master.m3u8?t=%s" % (CDN, TOKEN), "shared"))

    def test_a_later_group_without_widevine(self):
        self.source.keys = {104: ("#EXT-X-KEY:METHOD=NONE",) + both()[:1]}
        self.assertEqual(self.copy(), "fairplay")

    def test_a_group_without_fairplay(self):
        self.source.keys = {104: ("#EXT-X-KEY:METHOD=NONE",) + both()[1:]}
        self.assertIsNone(self.copy())

    def test_a_track_only_one_system_can_play(self):
        """Every track is read: an audio track or a second quality level without Widevine is for Apple devices only."""
        whole = self.source.media
        for odd in ("a", "v"):
            self.source.master = [AUDIO + ',URI="a.m3u8"', VARIANT, "w.m3u8", VARIANT, "v.m3u8"]
            self.source.media = lambda track: whole(track).replace(both()[1] + "\n", "") if track == odd else whole(track)
            self.assertEqual(self.copy(), "fairplay", odd)
        clear = "\n".join(line for line in whole("a").split("\n") if not line.startswith(("#EXT-X-KEY", "#EXT-X-MAP")))
        for sound, playable in ((clear, True), ("#EXTM3U", False)):   # clear sound plays everywhere, none says nothing
            self.source.media = lambda track: sound if track == "a" else whole(track)
            self.assertEqual(bool(self.copy()), playable, sound[:20])
        self.source.media = lambda track: clear if track == "v" else whole(track)   # a clear second quality level
        self.assertIsNone(self.copy())
        self.source.media, self.source.broken = whole, {"a.m3u8"}
        with self.assertRaises(recorder.Refused):
            self.copy()

    def test_a_quality_level_listed_for_each_audio_group_is_read_once(self):
        self.source.master = [AUDIO + ',URI="a.m3u8"', VARIANT, "v.m3u8", VARIANT, "v.m3u8", VARIANT, "v.m3u8"]
        self.assertTrue(self.copy())
        self.assertEqual(len(self.source.requests), 3)

    def test_one_key_line_sent_again_leaves_the_other_in_force(self):
        self.source.keys = {104: both()[:1]}
        self.assertTrue(self.copy())

    def test_clear_segments_between_protected_ones(self):
        self.source.keys = {102: ("#EXT-X-KEY:METHOD=NONE",), 104: both("two")}
        self.assertTrue(self.copy())

    def test_nothing_protected(self):
        self.source.keys = {0: ()}
        self.assertIsNone(self.copy())

    def test_sound_only(self):
        self.source.master = [AUDIO + ',URI="a.m3u8"']
        self.assertIsNone(self.copy())

    def test_mpeg_ts_segments(self):
        self.source.inits = {}
        self.assertEqual(self.copy(), "fairplay")

    def test_no_widevine_license_address(self):
        """The playlist has a Widevine key all the same."""
        without = dict(ENTRY, widevine={})
        self.assertRaises(recorder.Refused, recorder.source_copy, PROVIDER,     # not known yet
                          {key: value for key, value in ENTRY.items() if key != "widevine"}, self.source, self.source)
        self.source.keys = {0: both()[:1]}
        for entry in (without, dict(without, widevine=dict(ENTRY["widevine"], license_url=""))):
            self.assertEqual(recorder.source_copy(PROVIDER, entry, self.source, self.source)[1], "fairplay")

    def test_no_fairplay_entry(self):
        self.assertIsNone(recorder.source_copy(PROVIDER, {}, self.source, self.source))
        self.assertEqual(self.source.asked, 0)


class StartTests(RecorderCase):
    def refused(self, text, **more):
        with self.assertRaises(recorder.Refused) as caught:
            self.start(**more)
        self.assertEqual(str(caught.exception), text)

    def test_a_manifest_served_as_bytes_is_no_copy(self):
        self.source.manifest = lambda provider, found, deadline=None: b"<MPD/>"
        self.assertIsNone(recorder.source_copy(PROVIDER, ENTRY, self.source, self.source))

    def test_an_end_that_passes_while_the_stream_is_read_is_refused(self):
        self.source.on_fetch = lambda url: setattr(self.clock, "now", self.clock.now + 10)
        self.refused("the end time passed while the stream was read, try again", seconds=5)
        self.assertEqual(self.store.all(), [])

    def test_the_initial_manifest_shares_the_source_deadline(self):
        with mock.patch("app.recordings.recorder.time.monotonic", return_value=0.0) as now:
            def slow(provider, found, deadline=None):
                self.assertEqual(deadline, recorder.DEADLINE)
                now.return_value = deadline + 1
                return "https://example.org/master.m3u8"
            self.source.manifest = slow
            self.refused("this channel's stream did not answer, try again")

    def test_a_slow_source_is_refused_before_every_track_is_waited_for(self):
        asked = len(self.source.requests)
        with mock.patch("app.recordings.recorder.time.monotonic", return_value=0.0) as now:
            self.source.on_fetch = lambda url: setattr(now, "return_value", now.return_value + 15)
            self.refused("this channel's stream did not answer, try again")
        self.assertEqual(len(self.source.requests) - asked, 2)   # the master and one track of two

    def test_a_last_track_that_returns_after_the_start_deadline_is_refused(self):
        with mock.patch("app.recordings.recorder.time.monotonic", return_value=0.0) as now:
            self.source.on_fetch = lambda url: setattr(now, "return_value", now.return_value + 8)
            self.refused("this channel's stream did not answer, try again")

    def test_the_end_is_checked_and_the_start_stored_from_one_reading_of_the_clock(self):
        times = iter([1000.0, 1006.0])
        now = self.clock.now
        with mock.patch.object(self.clock, "time", lambda: now + next(times, 1010.0) - 1000.0):
            rec = self.store.get(self.start(seconds=5))
        self.assertLess(rec["start"], rec["end"])

    def test_no_copy_is_refused(self):
        self.source.keys = {0: both()[1:]}
        self.refused(recorder.NO_COPY)
        self.assertEqual(self.store.all(), [])

    def test_fairplay_only_on_mpeg_ts_is_recorded_for_apple_devices(self):
        self.source.keys, self.source.inits = {0: both()[:1], 104: both()}, {}
        whole = self.source.__call__

        def fetch(url, provider, binary):   # pictures in MPEG-TS, the sound packed AAC
            status, body, url = whole(url, provider, binary)
            return status, (b"G" if body[:1] == b"v" else b"ID3") + body if binary else body, url
        self.recorders._fetch = fetch
        rec_id = self.start()
        self.poll(rec_id)
        self.poll(rec_id, 2)
        rec = self.store.get(rec_id)
        self.assertEqual((rec["copy"], rec["systems"]), ("fairplay", ["fairplay"]))   # a later Widevine key is not learned
        self.assertEqual(self.files(rec_id), ["v0-%d.ts" % n for n in range(103, 108)])
        self.assertEqual(self.files(rec_id, "a0"), ["a0-%d.aac" % n for n in range(103, 108)])
        self.assertEqual([row["keys"] for row in self.rows(rec_id)][0], list(both()[:1]))

    def test_a_recording_that_joins_has_the_copy_of_the_reader(self):
        self.source.keys = {0: both()[:1]}
        self.start()
        joined, new = self.recorders.start("pat", dict(CHANNEL, uid="c2"), PROVIDER, ENTRY, "s1", self.clock.now + 600)
        self.assertEqual((joined["copy"], new, len(self.recorders._running)), ("fairplay", True, 1))

    def test_no_folder_is_refused(self):
        self.store.root = os.path.join(self.root, "missing")
        self.refused("the recordings folder is not available")

    def test_a_disk_below_the_floor_is_refused(self):
        self.usage.return_value = Usage(9, 9, store.FLOOR - 1)
        self.refused("the recordings disk is full")
        self.assertEqual((os.listdir(self.root), self.source.asked), ([], 0))
        self.usage.return_value = Usage(9, 9, store.FLOOR)
        self.start()

    def test_a_stopped_recording_is_not_joined(self):
        first = self.start()
        self.recorders.stop(first)
        rec, created = self.begin()
        self.assertEqual((created, rec["id"] != first), (True, True))

    def test_two_starts_at_once_read_the_source_once(self):
        together, answers = threading.Barrier(2), []

        def go(owner):
            together.wait(5)
            answers.append(self.begin(owner=owner))
        threads = [threading.Thread(target=go, args=(owner,)) for owner in ("pat", "sam")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(created for _, created in answers), [False, True])
        self.assertEqual((len(self.store.all()), self.source.asked, self.masters()), (1, 1, 1))

    def test_a_start_that_waited_for_a_refused_one_tries_itself(self):
        inside, go, answers = threading.Event(), threading.Event(), []
        self.addCleanup(go.set)

        def first_only(url):
            self.source.broken = set() if inside.is_set() else {"master.m3u8"}
            if not inside.is_set():
                inside.set()
                go.wait(10)

        def begin():
            try:
                answers.append(self.begin()[1])
            except recorder.Refused as error:
                answers.append(str(error))
        self.source.on_fetch = first_only
        threads = [threading.Thread(target=begin) for _ in range(2)]
        threads[0].start()
        self.assertTrue(inside.wait(10))
        threads[1].start()
        while threads[1].is_alive() and not self.recorders._settled._waiters:
            threads[1].join(0.01)
        go.set()
        for thread in threads:
            thread.join(10)
        self.assertCountEqual(answers, [recorder.UNANSWERED, True])   # whichever thread adds its answer first
        self.assertEqual(len(self.store.all()), 1)

    def claiming(self, answer=True, stream="s1", channel=CHANNEL, program=None):
        """A start whose source has room or not: (its answer, how often it was asked)."""
        asked = []

        def claim(take):
            asked.append(self.recorders._lock.locked())
            return answer and take() is None
        try:
            got = self.recorders.start("sam", channel, PROVIDER, ENTRY, stream, self.clock.now + 900,
                                       program and {"start": program}, claim)
        except recorder.Refused as error:
            got = str(error)
        return got, asked

    def test_a_new_reader_claims_its_place(self):
        (rec, created), asked = self.claiming()
        self.assertEqual((created, asked, rec["stream"]), (True, [True], "s1"))

    def test_a_full_source_refuses_and_leaves_nothing(self):
        self.assertEqual(self.claiming(False), (recorder.SOURCE_FULL, [True]))
        self.assertEqual((self.recorders._starting, self.recorders._running, self.recorders.active()), (set(), {}, []))
        self.assertEqual((self.store.all(), self.source.requests, self.source.asked), ([], [], 0))
        self.start()

    def test_a_join_and_a_second_recording_on_the_reader_claim_nothing(self):
        one = self.start()
        (rec, created), asked = self.claiming(False)
        self.assertEqual((rec["id"], rec["owner"], rec["end"], created, asked), (one, "pat", self.clock.now + 900, False, []))
        requests = len(self.source.requests)
        for channel, program in ((CHANNEL, 2), ({"uid": "c2", "name": "Cat Courtroom"}, None)):
            (rec, created), asked = self.claiming(False, channel=channel, program=program)
            self.assertEqual((created, asked, len(self.recorders._running)), (True, [], 1))
        self.assertEqual(len(self.source.requests), requests)
        self.assertEqual(self.recorders.active(), [(("recording", "fc1", "s1"), CHANNEL["name"], "fc1", "s1")])

    def test_the_program_from_another_service_is_the_recording_there_is(self):
        one = self.start(program=1)
        (rec, created), asked = self.claiming(stream="s2", program=1)
        self.assertEqual((rec["id"], rec["stream"], rec["end"], created, asked), (one, "s1", self.clock.now + 900, False, []))
        self.assertEqual(reader_of(self.recorders, one).end, self.clock.now + 900)
        (rec, created), asked = self.claiming(stream="s2", program=2)
        self.assertEqual((rec["stream"], created, asked, len(self.recorders.active())), ("s2", True, [True], 2))

    def test_a_program_from_before_a_restart_is_joined_from_another_service(self):
        one = self.start()
        self.recorders.close()
        self.recorders = self.make()
        (rec, created), asked = self.claiming(stream="s2")
        self.assertEqual((rec["id"], created, asked, list(self.recorders._running)), (one, False, [], [("fc1", "s1")]))

    def test_two_starts_at_once_from_two_services_are_one_recording(self):
        inside, go, answers = threading.Event(), threading.Event(), []
        self.addCleanup(go.set)

        def held(url):
            inside.set()
            go.wait(10)
        self.source.on_fetch = held
        threads = [threading.Thread(target=lambda stream=stream: answers.append(self.claiming(stream=stream)))
                   for stream in ("s1", "s2")]
        threads[0].start()
        self.assertTrue(inside.wait(10))
        self.assertEqual(self.recorders.active(), [(("recording", "fc1", "s1"), "starting", "fc1", "s1")])
        threads[1].start()
        while threads[1].is_alive() and not self.recorders._settled._waiters:
            threads[1].join(0.01)
        go.set()
        for thread in threads:
            thread.join(10)
        self.assertCountEqual([(got[1], len(asked)) for got, asked in answers], [(True, 1), (False, 0)])
        self.assertEqual((len(self.store.all()), self.masters(), self.recorders._starting), (1, 1, set()))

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
    def dated(self, *tracks):
        """The source dates these tracks, and lists a segment more of the picture than of the sound."""
        media = self.source.media

        def listed(track):
            self.source.first += track == "v"
            try:
                return media(track).replace("#EXTINF", "#EXT-X-PROGRAM-DATE-TIME:%s\n#EXTINF" % datetime.fromtimestamp(
                    self.source.first * 4, timezone.utc).isoformat() if track in tracks else "#EXTINF", 1)
            finally:
                self.source.first -= track == "v"
        return mock.patch.object(self.source, "media", listed)

    def test_sound_that_starts_a_segment_early_says_when_it_starts(self):
        with self.dated("a", "v"):
            rec_id = self.start()
            self.poll(rec_id)
            self.poll(rec_id, 1)
        self.assertEqual((self.saved(rec_id, "a0")[0], self.saved(rec_id)[0]), ("a-103.mp4", "v-104.mp4"))
        self.assertEqual([[row["at"] for row in self.rows(rec_id, track)] for track in ("a0", "v0")],
                         [[412, 416, 420, 424], [416, 420, 424, 428]])

    def test_start_times_on_one_track_only_are_not_kept(self):
        with self.dated("v"):
            rec_id = self.start()
            self.poll(rec_id)
        with self.dated("a", "v"):      # decided at the start
            self.poll(rec_id, 1)
        self.assertEqual({"at" in row for track in ("a0", "v0") for row in self.rows(rec_id, track)}, {False})

    def test_first_poll_takes_newest_three(self):
        rec_id = self.start()
        self.assertEqual(self.poll(rec_id), recorder.POLL)
        self.assertEqual(self.saved(rec_id), ["v-103.mp4", "v-104.mp4", "v-105.mp4"])
        self.assertEqual(self.saved(rec_id, "a0"), ["a-103.mp4", "a-104.mp4", "a-105.mp4"])

    def test_tracks_are_fetched_at_the_same_time(self):
        # One request at a time took 0.8 s a segment on a real source: 10 tracks were saved at 86% of real time.
        rec_id, together = self.start(), threading.Barrier(2)

        daemons = set()

        def held(url):
            if url.split("/")[-1].startswith(("v-103", "a-103")):
                daemons.add(threading.current_thread().daemon)
                together.wait(5)   # broken unless the other track's segment is asked for meanwhile
        self.source.on_fetch = held
        self.poll(rec_id)
        self.assertFalse(together.broken)
        self.assertEqual(daemons, {True})   # a thread still in a request must never hold up coax's exit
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
        clear = ("#EXT-X-KEY:METHOD=NONE",)   # a key line only replaces the one of its own KEYFORMAT
        self.source.keys = {106: clear + both()[:1],
                            108: ('#EXT-X-KEY:METHOD=AES-128,URI="https://8.8.8.8/key?t=%s"' % TOKEN,),
                            110: both("two"), 112: clear}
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

    def test_the_target_duration_is_kept_as_first_read(self):
        self.source.extra = "#EXT-X-TARGETDURATION:6"
        rec_id = self.start()
        with mock.patch.object(self.store, "set_target", side_effect=OSError("disk")):   # tried again at the next poll
            self.poll(rec_id)
        self.poll(rec_id)
        self.source.extra = "#EXT-X-TARGETDURATION:9"
        self.poll(rec_id, 1)
        self.assertEqual([track["target"] for track in self.store.get(rec_id)["tracks"]], [6, 6])

    def test_left_out_segments_do_not_ask_for_new_addresses(self):
        rec_id = self.start(seconds=6000)
        self.poll(rec_id)
        self.source.keys = {106: ("#EXT-X-KEY:METHOD=NONE",) + both()[:1]}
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

    def polls(self, count=7, after=None):
        """What a recording of some polls logs about addresses; none inside this network was ever asked for. after
        changes the source once the recording has started."""
        with self.assertLogs("coax.recordings", "WARNING") as logs:
            rec_id = self.start()
            if after:
                after()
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
        rec_id = self.polls(after=lambda: self.source.addresses.update({"a.m3u8": INSIDE[1]}))
        self.assertEqual((len(self.rows(rec_id)), self.rows(rec_id, "a0")), (3, []))

    def test_a_start_reads_no_audio_playlist_inside_this_network(self):
        self.source.addresses = {"a.m3u8": INSIDE[1]}
        self.refused_start()

    def test_a_start_reads_no_playlist_inside_this_network(self):
        self.source.addresses = {"v.m3u8": INSIDE[0]}
        self.refused_start()

    def refused_start(self):
        with self.assertRaises(recorder.Refused):
            self.start()
        self.assertEqual([url for url in self.source.requests if url.startswith(INSIDE)], [])
        self.assertEqual(self.store.all(), [])

    def test_a_public_address_is_fetched(self):
        self.source.addresses = {"v-104.mp4": "https://8.8.8.8/live/1/other.mp4"}
        rec_id = self.start()
        self.poll(rec_id)
        self.assertEqual(self.saved(rec_id), ["v-103.mp4", "other.mp4", "v-105.mp4"])


class EndTests(RecorderCase):
    def test_done_at_the_end(self):
        rec_id = self.start(seconds=6)
        self.poll(rec_id)
        self.assertEqual(self.poll(rec_id, 1), 2.0)
        self.clock.now += 2
        self.source.first += 1
        self.assertIsNone(self.poll(rec_id))
        self.assertEqual(self.state(rec_id), ("done", ""))
        self.assertEqual(self.saved(rec_id)[-1], "v-107.mp4")

    def test_duration_is_what_was_saved_once_it_ended(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.poll(rec_id, 1)
        self.recorders.stop(rec_id)
        self.assertEqual(self.store.get(rec_id)["duration"], sum(row["duration"] for row in self.rows(rec_id)))
        self.assertGreater(self.store.get(rec_id)["duration"], 0)

    def test_the_length_is_the_longest_quality_levels(self):
        """The first one saved nothing."""
        self.source.master = [AUDIO + ',URI="a.m3u8"', VARIANT, "w.m3u8", VARIANT, "v.m3u8"]
        self.source.broken = {"w-%d.mp4" % n for n in range(100, 110)}
        rec_id = self.start()
        self.poll(rec_id)
        self.recorders.stop(rec_id)
        self.assertEqual([len(self.rows(rec_id, track)) for track in ("v0", "v1")], [0, 3])
        self.assertEqual(self.store.get(rec_id)["duration"], 12.0)

    def test_the_length_without_a_video_track_is_the_sounds(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.store.update(rec_id, tracks=[track for track in self.store.get(rec_id)["tracks"] if track["kind"] == "audio"])
        self.recorders.stop(rec_id)
        self.assertEqual(self.store.get(rec_id)["duration"], 12.0)

    def test_it_ends_when_the_length_cannot_be_read(self):
        rec_id = self.start()
        self.poll(rec_id)
        with mock.patch.object(self.store, "rows", side_effect=OSError("disk")), self.assertLogs("coax.recordings"):
            self.recorders.stop(rec_id)
        self.assertEqual(self.state(rec_id), ("stopped", ""))
        self.assertNotIn("duration", self.store.get(rec_id))

    def test_an_outage_at_the_end_is_done(self):
        rec_id = self.start(seconds=4)
        self.poll(rec_id)
        self.source.on_fetch = mock.Mock(side_effect=RuntimeError("x"))
        self.assertEqual(self.poll(rec_id, 1), recorder.POLL)   # what the source lists meanwhile is waited for
        self.assertEqual(self.state(rec_id), ("recording", ""))
        self.assertIsNone(self.wait(rec_id, recorder.OPEN_FOR))
        self.assertEqual(self.state(rec_id), ("done", ""))

    def test_a_slow_failed_poll_uses_up_the_grace_period(self):
        rec_id = self.start(seconds=4)
        self.poll(rec_id)

        def slow(*args):
            self.clock.now += recorder.OPEN_FOR
            raise RuntimeError("slow")

        self.source.on_fetch = slow
        self.assertIsNone(self.poll(rec_id, 1))
        self.assertEqual(self.state(rec_id), ("done", ""))

    def test_a_playlist_that_fails_at_the_end_costs_no_segment(self):
        rec_id = self.start(seconds=8)
        self.poll(rec_id)
        self.source.broken = {"v.m3u8", "a.m3u8"}
        self.assertEqual(self.poll(rec_id, 2), recorder.POLL)
        self.source.broken = set()
        while self.poll(rec_id) == 0:
            pass
        self.assertEqual(self.state(rec_id), ("done", ""))
        self.assertEqual(self.saved(rec_id)[3:], ["v-106.mp4", "v-107.mp4"])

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
            self.assertIsNone(self.poll(rec_id, 1))
        self.assertEqual((os.listdir(self.root), self.recorders._running), ([], {}))

    def heard(self):
        """What Recorders.ended is called with, each time without the lock."""
        heard = []

        def ended(rec):
            self.assertTrue(self.recorders._lock.acquire(timeout=1))
            self.recorders._lock.release()
            heard.append((rec["id"], rec["state"], rec["reason"], "duration" in rec))
        self.recorders.ended = ended
        return heard

    def test_notice_queued_during_scan_keeps_the_deletion_reason(self):
        rec = {"id": "a" * 32, "channel": {"name": "News"}}
        self.recorders.config_get = lambda: {"recorder": {"keep_days": 1}}
        self.recorders.ended = mock.Mock()
        self.recorders._pending = [(None, False)]

        scans = iter(([rec], []))

        def scan(*args):
            removed = next(scans)
            if removed:
                self.recorders._pending.append((rec, False))
            return removed

        with mock.patch.object(self.store, "prune", scan):
            self.recorders._prune()
        self.recorders.ended.assert_called_once_with(dict(rec, removed_by_limit=True))

    def test_finish_prunes_off_the_reader_and_reports_a_removed_recording(self):
        heard, rec_id = self.heard(), self.start(seconds=6)
        self.poll(rec_id)
        self.recorders.config_get = lambda: {"providers": [PROVIDER], "recorder": {"max_gb": 1}}
        with open(os.path.join(self.root, rec_id, "big.ts"), "wb") as handle:
            handle.truncate(2 << 30)
        release = threading.Event()
        prune = self.store.prune

        def delayed(*args):
            release.wait(3)
            return prune(*args)

        with mock.patch.object(self.store, "prune", delayed):
            self.poll(rec_id, 2)
            worker = self.recorders._pruner
            release.set()
            self.assertIsNotNone(worker)
            worker.join(3)
        self.assertIsNone(self.store.get(rec_id))
        self.assertEqual(heard, [(rec_id, "done", "", True)])

    def test_manual_stop_notifies_only_if_the_limit_removes_it(self):
        self.recorders.ended = mock.Mock()
        self.recorders.config_get = lambda: {"providers": [PROVIDER], "recorder": {"max_gb": 1}}
        for number in (1, 2):
            rec_id = self.start(program=number)
            if number == 2:
                with open(os.path.join(self.root, rec_id, "large.ts"), "wb") as handle:
                    handle.truncate(2 << 30)
            self.recorders.stop(rec_id, "done")
            worker = self.recorders._pruner
            if worker:
                worker.join(3)
            if number == 1:
                self.recorders.ended.assert_not_called()
        self.recorders.ended.assert_called_once()
        notice = self.recorders.ended.call_args.args[0]
        self.assertEqual((notice["id"], notice["removed_by_limit"]), (rec_id, True))

    def test_stop_applies_age_limit_with_the_recorders_clock(self):
        old = self.start(program=1)
        self.recorders.stop(old, "done")
        self.clock.now += 2 * 86400
        new = self.start(program=2)
        self.recorders.config_get = lambda: {"recorder": {"keep_days": 1}}
        self.recorders.stop(new, "done")
        worker = self.recorders._pruner
        if worker:
            worker.join(3)
        self.assertEqual([rec["id"] for rec in self.store.all()], [new])

    def test_ended_is_told_once_at_the_end(self):
        heard, rec_id = self.heard(), self.start(seconds=6)
        self.poll(rec_id)
        self.assertEqual(heard, [])
        self.poll(rec_id, 2)
        self.recorders.stop(rec_id)
        self.recorders.resume_all()
        self.assertEqual(heard, [(rec_id, "done", "", True)])

    def test_ended_is_told_of_a_full_disk(self):
        heard, rec_id = self.heard(), self.start()
        self.poll(rec_id)
        self.usage.return_value = Usage(9, 9, 0)
        self.poll(rec_id, 1)
        self.assertEqual(heard, [(rec_id, "stopped", recorder.FULL, True)])

    def test_ended_is_told_of_an_unreadable_stream(self):
        heard, rec_id = self.heard(), self.start()
        self.poll(rec_id)
        self.source.extra = "#EXT-X-BYTERANGE:100@0"
        self.poll(rec_id)
        self.wait(rec_id, 300)
        self.assertEqual(heard, [(rec_id, "stopped", recorder.UNREADABLE, True)])

    def test_ended_is_not_told_of_a_stop_by_hand_or_a_delete(self):
        heard = self.heard()
        stopped, done = self.start(program=1), self.start(program=2)
        self.recorders.stop(stopped)
        self.recorders.stop(done, "done")
        deleted = self.start(program=3)
        self.store.delete(deleted)
        self.recorders.stop(deleted)
        self.assertEqual(heard, [])

    def test_ended_that_fails_is_logged_and_changes_nothing(self):
        rec_id = self.start(seconds=4)
        self.recorders.ended = mock.Mock(side_effect=RuntimeError("x"))
        self.poll(rec_id)
        with self.assertLogs("coax.recordings", "WARNING") as logs:
            self.assertIsNone(self.poll(rec_id, 1))
        self.assertIn("cannot tell how recording %s ended: RuntimeError" % rec_id, logs.output[0])
        self.assertEqual((self.state(rec_id), self.recorders._running), (("done", ""), {}))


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
        rec_id, other = self.start(seconds=10, program=1), self.start(program=2)
        self.recorders = self.make()
        self.recorders.ended = mock.Mock()
        self.clock.now += 11
        self.recorders.resume_all()
        self.assertEqual(self.store.get(rec_id)["state"], "done")
        self.assertEqual([call.args[0]["id"] for call in self.recorders.ended.call_args_list], [rec_id])
        self.assertEqual([m.id for m in reader_of(self.recorders, other).members], [other])

    def test_a_stopped_one_stays_stopped(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.recorders.stop(rec_id)
        self.assertEqual(self.store.get(rec_id)["state"], "stopped")
        self.recorders = self.make()
        self.recorders.resume_all()
        self.assertEqual(self.recorders._running, {})


class StopTests(RecorderCase):
    def test_a_stop_during_the_first_poll_has_its_length(self):
        rec_id = self.start()
        reader = reader_of(self.recorders, rec_id)
        lock = reader.lock

        class PollsFirst:   # the reader gets its lock before the stop does
            def __enter__(self):
                reader.lock = lock
                reader.poll_once()
                lock.acquire()

            def __exit__(self, *exc):
                lock.release()
        reader.lock = PollsFirst()
        self.recorders.stop(rec_id)
        self.assertGreater(self.store.get(rec_id)["duration"], 0)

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


    def test_a_stop_for_done_ends_it_now(self):
        rec_id = self.start()
        self.poll(rec_id, 1)
        self.clock.now += 7
        self.recorders.stop(rec_id, "done")
        rec = self.store.get(rec_id)
        self.assertEqual((rec["state"], rec["end"], rec["duration"]),
                         ("done", self.clock.now, sum(row["duration"] for row in self.rows(rec_id))))
        self.assertTrue(os.path.exists(self.store.path(rec_id, self.files(rec_id)[0])))


class ThreadCase(RecorderCase):
    def setUp(self):
        super().setUp()
        self.recorders = self.make(recorder.Recorders)
        self.addCleanup(self.recorders.close)
        self.fetched = threading.Event()
        self.source.on_fetch = lambda url: "v-105" in url and self.fetched.set()

    def reader(self, rec_id):
        self.assertTrue(self.fetched.wait(10))
        return reader_of(self.recorders, rec_id)


class ThreadTests(ThreadCase):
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
        reader = reader_of(self.recorders, rec_id)
        with mock.patch.object(recorder, "STOP_WAIT", 0.01):
            self.recorders.stop(rec_id)
        go.set()
        reader.thread.join(10)
        self.assertEqual((self.rows(rec_id), self.store.get(rec_id)["state"]), ([], "stopped"))


class MemberTests(RecorderCase):
    """Several recordings of one stream, on one reader."""

    def inode(self, rec_id, name):
        return os.stat(os.path.join(self.root, rec_id, name)).st_ino

    def pair(self, first=600, second=1200):
        """Two shows on one channel: the first with three segments saved, the second just started."""
        one = self.start(seconds=first, program=1)
        self.poll(one)
        return one, self.start(seconds=second, program=2, owner="sam")

    def test_the_same_program_twice_is_one_recording_with_the_later_end(self):
        for program in (None, 1):
            asked, masters = self.source.asked, self.masters()
            rec, created = self.begin(program=program)
            self.assertTrue(created)
            again, created = self.begin(seconds=900, owner="sam", program=program)
            self.assertEqual((created, again["id"], again["owner"], again["end"]),
                             (False, rec["id"], "pat", self.clock.now + 900))
            self.assertEqual(self.begin(seconds=5, program=program)[0]["end"], self.clock.now + 900)   # never earlier
            self.assertEqual(self.store.get(rec["id"])["end"], self.clock.now + 900)
            self.assertEqual((self.source.asked - asked, self.masters() - masters), (1, 1))
            self.recorders.stop(rec["id"])

    def test_a_recording_with_no_program_key_is_one_without_a_program(self):
        """One made before programs were stored."""
        rec_id = self.start()
        rec = self.store.get(rec_id)
        del rec["program"]
        store._write_json(os.path.join(self.root, rec_id, "recording.json"), rec)
        self.assertEqual(self.start(), rec_id)
        self.assertNotEqual(self.start(program=2), rec_id)

    def test_another_program_joins_the_reader_without_a_source_request(self):
        one = self.start(program=1)
        self.poll(one)
        requests, asked = len(self.source.requests), self.source.asked
        rec, created = self.begin(program=2, owner="sam")
        self.assertEqual((created, rec["owner"], len(self.recorders._running)), (True, "sam", 1))
        self.assertEqual((len(self.source.requests), self.source.asked), (requests, asked))
        self.assertIs(reader_of(self.recorders, one), reader_of(self.recorders, rec["id"]))
        self.poll(one, 1)
        self.assertEqual((self.source.asked, self.masters()), (asked, 2))   # the start's own read, then the reader's

    def test_a_joined_recording_lists_the_tracks_and_targets_at_once(self):
        self.source.extra = "#EXT-X-TARGETDURATION:6"
        one, two = self.pair()
        self.assertEqual(self.store.get(two)["tracks"], self.store.get(one)["tracks"])
        self.assertEqual([track["target"] for track in self.store.get(two)["tracks"]], [6, 6])

    def test_one_that_joins_before_the_first_poll_is_like_the_first(self):
        one, two = self.start(program=1), self.start(program=2)
        self.poll(one)
        self.assertEqual(self.store.get(two)["tracks"], self.store.get(one)["tracks"])
        self.assertEqual(self.rows(two), self.rows(one))
        self.assertEqual(len(self.rows(two)), 3)

    def test_a_joined_recording_starts_at_its_own_first_segment(self):
        one, two = self.pair()
        self.poll(one, 2)
        for track in ("v0", "a0"):
            self.assertEqual(self.saved(two, track), ["%s-%d.mp4" % (track[0], n) for n in (106, 107)])
            self.assertEqual(self.gaps(two, track), [False, False])
            self.assertEqual(len(self.rows(one, track)), 5)
        with open(self.store.path(two, self.rows(two)[0]["map"]), "rb") as handle:
            self.assertEqual(handle.read(), init(b"\x11"))
        rec = self.store.get(two)
        self.assertEqual((rec["systems"], rec["key_ids"]), (["fairplay", "widevine"], ["11" * 16]))
        self.assertEqual(sum("v-init-" in url for url in self.source.requests), 1)

    def starts(self, rec_id):
        """The number of the first segment of each track, the sound and the pictures."""
        return [int(self.files(rec_id, track)[0].rpartition("-")[2][:-4]) for track in ("v0", "a0")]

    def test_a_join_while_one_track_is_held_starts_both_at_the_same_place(self):
        self.source.count, self.source.broken = 70, {"v-170.mp4"}
        one = self.start(seconds=6000, program=1)
        self.poll(one)
        for _ in range(60):
            self.poll(one, 1)
        self.assertEqual((self.saved(one)[-1], self.saved(one, "a0")[-1]), ("v-169.mp4", "a-229.mp4"))
        two = self.start(seconds=6000, program=2)
        self.poll(one, 1)
        self.source.broken = set()
        while self.poll(one, 1) == 0:
            pass
        self.assertEqual(self.starts(two), [230, 230])
        self.assertEqual(self.saved(two)[-1], self.saved(one)[-1])
        self.assertEqual((self.gaps(one), self.gaps(two, "a0")),
                         ([False] * len(self.rows(one)), [False] * len(self.rows(two, "a0"))))

    def test_a_held_track_starts_at_the_same_place_whenever_its_segment_comes(self):
        """The polls drift against the source: a segment listed again later did not end later."""
        self.source.broken = {"v-106.mp4"}
        one = self.start(program=1)
        self.poll(one)
        self.poll(one, 1)            # 106 ends at 1004
        self.clock.now += 1
        two = self.start(program=2)
        self.source.broken = set()
        self.wait(one, 2.5)          # 106 comes, still the newest, at 1007.5
        self.source.first += 1
        self.wait(one, 0.5)
        self.assertEqual(self.starts(two), [107, 107])
        self.assertEqual(self.saved(one), ["v-%d.mp4" % n for n in range(103, 108)])

    def test_a_join_after_an_outage_gets_nothing_from_before_it(self):
        self.source.count = 46
        one = self.start(seconds=6000, program=1)
        self.poll(one)
        self.source.down = True
        for _ in range(40):
            self.poll(one, 1)
        two = self.start(seconds=6000, program=2)
        self.source.down = False
        while self.poll(one, 1) == 0:
            pass
        self.assertEqual(self.starts(two), [186, 186])
        self.assertEqual(self.gaps(one), [False] * len(self.rows(one)))

    def test_a_join_during_a_poll_starts_every_track_at_the_same_place(self):
        """Between two playlists, or between two segments."""
        for name in ("a.m3u8", "v.m3u8", "v-106.mp4", "a-106.mp4"):
            self.source.first = 100
            one, joined = self.start(program=1), []
            self.poll(one)

            def join(url):
                self.clock.now += 0.1
                if name in url and not joined:
                    joined.append(self.start(program=2))
                    self.clock.now += 0.1
            self.source.on_fetch = join
            self.poll(one, 1)
            self.source.on_fetch = None
            self.poll(one, 1)
            two, = joined
            self.assertEqual(*self.starts(two), name)
            self.assertEqual(self.kept(one)[0][0], ["v-%d.mp4" % n for n in range(103, 108)])
            self.recorders.stop(one)
            self.recorders.stop(two)

    def test_a_restart_gives_a_joined_recording_nothing_from_before_it(self):
        self.source.count, self.source.broken = 30, {"v-130.mp4"}
        one = self.start(program=1)
        self.poll(one)
        self.poll(one, 10)
        two = self.start(program=2)
        self.recorders.close()
        self.recorders, self.source.broken = self.make(), set()
        self.recorders.resume_all()
        while self.poll(one, 1) == 0:
            pass
        self.assertEqual(self.starts(two), [140, 140])

    def test_a_segment_is_one_file_in_both_recordings(self):
        one, two = self.pair()
        self.poll(one, 1)
        row = self.rows(two)[0]
        self.assertEqual(row, self.rows(one)[-1])
        for name in (row["file"], row["map"]):
            self.assertEqual(self.inode(one, name), self.inode(two, name))
        self.assertEqual(sum("v-106" in url for url in self.source.requests), 1)

    def test_without_hard_links_the_segment_is_copied(self):
        one, two = self.pair()
        with mock.patch("os.link", side_effect=OSError("not here")):
            self.poll(one, 1)
        row = self.rows(two)[0]
        self.assertNotEqual(self.inode(one, row["file"]), self.inode(two, row["file"]))
        self.assertEqual((self.saved(one)[-1], self.saved(two)), ("v-106.mp4", ["v-106.mp4"]))

    def test_the_first_ends_on_time_and_the_second_goes_on(self):
        one, two = self.pair(first=8)
        self.assertEqual(self.poll(one, 1), 4.0)
        reader = reader_of(self.recorders, two)
        self.poll(one, 1)
        self.assertEqual((self.state(one), self.state(two)), (("done", ""), ("recording", "")))
        self.assertEqual(self.store.get(one)["duration"], sum(row["duration"] for row in self.rows(one)))
        self.poll(two, 3)
        self.assertEqual((self.saved(one)[-1], self.saved(two)),
                         ("v-107.mp4", ["v-%d.mp4" % n for n in range(106, 111)]))
        self.assertEqual((reader.stopped.is_set(), list(self.recorders._running.values())), (False, [reader]))
        self.assertIsNone(self.poll(two, 400))
        self.assertEqual((self.state(two), self.recorders._running), (("done", ""), {}))

    def test_the_wait_is_until_the_next_end(self):
        one, two = self.pair(first=6)
        self.assertEqual(self.poll(two, 1), 2.0)

    def test_an_outage_at_the_first_end_ends_only_the_first(self):
        one, two = self.pair(first=4)
        self.source.on_fetch = mock.Mock(side_effect=RuntimeError("x"))
        self.assertEqual(self.poll(two, 1), recorder.POLL)
        self.assertEqual(self.wait(two, recorder.OPEN_FOR), recorder.POLL)
        self.assertEqual((self.state(one), self.state(two)), (("done", ""), ("recording", "")))

    def test_a_backlog_at_the_first_end_is_saved_for_the_first(self):
        one, two = self.pair(first=30 * 4)
        self.source.count = 46
        self.clock.now += 40 * 4
        self.assertEqual(self.poll(two), 0)
        self.assertEqual(self.state(one)[0], "recording")
        while self.poll(two) == 0:
            pass
        self.assertEqual(self.state(one)[0], "done")
        self.assertEqual(self.saved(one)[-1], "v-135.mp4")   # the last that begins before its end
        self.assertEqual(self.saved(two)[-1], "v-145.mp4")

    def shows(self, joined, broken=(), window=True):
        """A show of 40 s, alone or with a longer one joined, polled every 4 s up to its end: (first, second). The source
        lists the last 6 segments, or without a window every one since the start."""
        self.source.first, self.source.count, self.source.broken = 100, 6, set(broken)
        self.step = {"slide": 1} if window else {}
        one = self.start(seconds=40, program=1)
        self.poll(one)
        two = self.start(seconds=6000, program=2) if joined else None
        for _ in range(9):
            self.go_on(one)
        self.assertEqual(self.state(one)[0], "recording")
        self.go_on(one)
        return one, two

    def go_on(self, rec_id):
        """4 s later, one poll, and more while it asks for them at once."""
        if not self.step:
            self.source.count += 1
            self.clock.now += 4
        wait = self.poll(rec_id, **self.step)
        while wait == 0:
            wait = self.poll(rec_id)
        return wait

    def kept(self, rec_id):
        return [(self.saved(rec_id, track), self.gaps(rec_id, track)) for track in ("v0", "a0")]

    def test_the_first_ends_on_time_when_nothing_is_held(self):
        alone, _ = self.shows(joined=False)
        one, two = self.shows(joined=True)
        self.assertEqual((self.state(alone)[0], self.state(one)[0]), ("done", "done"))
        self.assertEqual(self.kept(one), self.kept(alone))
        self.assertEqual(self.kept(one)[0], (["v-%d.mp4" % n for n in range(103, 116)], [False] * 13))
        self.assertEqual(self.kept(two)[0], (["v-%d.mp4" % n for n in range(106, 116)], [False] * 10))

    def test_the_first_ends_as_it_would_alone_when_segments_never_come(self):
        """It does not wait behind them with the second: a long playlist would cost it the segments after them."""
        for window in (True, False):
            for broken in ({"v-112.mp4"}, {"v-112.mp4", "v-113.mp4"}, {"v-112.mp4", "v-114.mp4"}):
                alone, _ = self.shows(False, broken, window)
                one, two = self.shows(True, broken, window)
                self.assertEqual((self.state(alone), self.state(one)), (("done", ""), ("done", "")))
                self.assertEqual(self.kept(one), self.kept(alone))
                self.assertEqual((self.saved(one)[-1], self.saved(one, "a0")[-1]), ("v-115.mp4", "a-115.mp4"))
                self.assertEqual(self.store.get(one)["duration"], self.store.get(alone)["duration"])
                self.recorders.stop(two)
        self.assertEqual((self.saved(one)[-3:], self.gaps(one)[-3:]),
                         (["v-111.mp4", "v-113.mp4", "v-115.mp4"], [False, True, True]))

    def test_the_first_keeps_its_ending_when_the_second_stops_during_its_last_poll(self):
        alone, _ = self.shows(False, {"v-112.mp4"}, window=False)
        poll = recorder._Reader._poll

        def then_stop(reader):
            backlog = poll(reader)
            if self.clock.now >= 1120 and len(reader.members) > 1:   # the second pair of shows, at the first's end
                self.recorders.stop(reader.members[1].id)
            return backlog
        with mock.patch.object(recorder._Reader, "_poll", then_stop):
            self.clock.now += 40
            one, two = self.shows(True, {"v-112.mp4"}, window=False)
        self.assertEqual((self.state(one), self.state(two)), (("done", ""), ("stopped", "")))
        self.assertEqual(self.kept(one), self.kept(alone))

    def test_what_not_every_device_can_play_is_left_out_of_the_ending_too(self):
        for joined in (False, True):
            self.source.keys = {114: ("#EXT-X-KEY:METHOD=NONE",) + tuple(both()[:1]), 115: both()}
            with self.assertLogs("coax.recordings", "WARNING"):
                one, two = self.shows(joined, {"v-112.mp4"}, window=False)
            self.assertEqual((self.state(one)[0], self.saved(one)[-3:], self.gaps(one)[-2:]),
                             ("done", ["v-111.mp4", "v-113.mp4", "v-115.mp4"], [True, True]))
            self.source.keys = {}
            self.recorders.stop(two or one)

    def test_a_disk_error_at_the_ending_still_ends_it(self):
        append = self.store.append

        def failing(rec_id, track, row):
            if row["file"] == "v0-113.mp4" and self.store.get(rec_id)["end"] < 2000:   # the first show's
                raise OSError("x")
            return append(rec_id, track, row)
        with mock.patch.object(self.store, "append", failing):
            one, two = self.shows(True, {"v-112.mp4"}, window=False)
        self.assertEqual((self.state(one), self.state(two)[0]), (("done", ""), "recording"))
        self.assertEqual((self.saved(one)[-1], self.saved(one, "a0")[-1]), ("v-111.mp4", "a-115.mp4"))

    def test_a_full_disk_at_the_ending_stops_them_all(self):
        append = self.store.append

        def full(rec_id, track, row):
            if row["file"] == "v0-113.mp4":
                raise recorder.Full()
            return append(rec_id, track, row)
        with mock.patch.object(self.store, "append", full):
            one, two = self.shows(True, {"v-112.mp4"}, window=False)
        self.assertEqual((self.state(one), self.state(two)), (("stopped", recorder.FULL),) * 2)

    def test_two_that_end_together_read_their_ending_once(self):
        self.source.first, self.source.count, self.source.broken = 100, 6, {"v-112.mp4"}
        self.step = {}
        one, two, three = (self.start(seconds=40, program=1), self.start(seconds=40, program=2),
                           self.start(seconds=6000, program=3))
        self.poll(one)
        for _ in range(10):
            self.go_on(three)
        self.assertEqual((self.state(one)[0], self.state(two)[0], self.kept(one)), ("done", "done", self.kept(two)))
        self.assertEqual(self.saved(one)[-3:], ["v-113.mp4", "v-114.mp4", "v-115.mp4"])
        self.assertEqual(sum("v-114" in url for url in self.source.requests), 1)
        self.assertEqual(self.inode(one, "v0-114.mp4"), self.inode(two, "v0-114.mp4"))

    def test_one_deleted_during_its_ending_is_read_no_further(self):
        def delete(url):
            members = [member for reader in self.recorders._running.values() for member in reader.members]
            if "v-113" in url and len(members) > 1:
                self.store.delete(members[0].id)
        self.source.on_fetch = delete
        one, two = self.shows(True, {"v-112.mp4"}, window=False)
        self.assertEqual((self.store.get(one), self.state(two)[0]), (None, "recording"))
        self.assertFalse(any("v-114" in url for url in self.source.requests))

    def test_an_ending_gives_up_on_a_source_that_answers_slowly(self):
        """While the second goes on, whose tracks wait for it: one request past AHEAD, not one after another to HOLD."""
        self.source.count = 1000

        def slow(url):
            self.clock.now += 100 * (self.clock.now >= 1040 and "v-11" in url)
        self.source.on_fetch = slow
        asked = lambda: sum("/v-" in url for url in self.source.requests)   # noqa: E731
        one, two = self.shows(True, {"v-%d.mp4" % n for n in range(112, 400)}, window=False)
        self.assertEqual((self.state(one)[0], self.state(two)[0]), ("done", "recording"))
        self.assertEqual(asked(), 1 + 9 + 3 + 1 + 1)   # init, saved, tried while held, at its end, for its ending

    def test_the_second_still_waits_for_a_segment_the_first_went_without(self):
        one, two = self.shows(True, {"v-112.mp4"})
        self.assertEqual((self.state(one)[0], self.saved(two)[-1]), ("done", "v-111.mp4"))
        self.source.broken = set()
        self.go_on(two)
        self.assertEqual((self.saved(two)[-1], self.gaps(two)), ("v-116.mp4", [False] * 11))
        self.assertEqual((self.saved(one)[-4:], self.gaps(one)[-4:]),
                         (["v-111.mp4", "v-113.mp4", "v-114.mp4", "v-115.mp4"], [False, True, False, False]))

    def test_the_second_skips_a_segment_that_never_comes_after_the_hold(self):
        one, two = self.shows(True, {"v-112.mp4"}, window=False)
        for _ in range(72):   # held from second 28 on
            self.assertEqual(self.saved(two)[-1], "v-111.mp4")
            self.assertEqual(self.go_on(two), recorder.POLL)
        numbers = [n for n in range(106, 116 + 72) if n != 112]
        self.assertEqual(self.kept(two)[0], (["v-%d.mp4" % n for n in numbers], [n == 113 for n in numbers]))

    def test_the_first_does_not_wait_for_a_track_that_never_goes_on(self):
        alone, _ = self.shows(False, {"v-%d.mp4" % n for n in range(112, 400)}, window=False)
        one, two = self.shows(True, {"v-%d.mp4" % n for n in range(112, 400)}, window=False)
        self.assertEqual((self.state(one), self.kept(one)), (("done", ""), self.kept(alone)))
        self.assertEqual((self.saved(one)[-1], self.saved(one, "a0")[-1]), ("v-111.mp4", "a-115.mp4"))
        self.assertEqual(self.state(two)[0], "recording")

    def test_an_end_moved_while_the_last_poll_runs_is_kept(self):
        rec_id = self.start(seconds=4)
        self.poll(rec_id)

        def later(url):
            self.source.on_fetch = None
            self.assertFalse(self.begin(seconds=100)[1])
        self.source.on_fetch = later
        self.assertIsNotNone(self.poll(rec_id, 1))
        self.assertEqual(self.state(rec_id)[0], "recording")
        self.poll(rec_id, 2)
        self.assertEqual((self.saved(rec_id)[-1], self.gaps(rec_id)), ("v-108.mp4", [False] * 6))

    def test_stopping_one_keeps_the_other_recording(self):
        for stopped in (0, 1):
            pair = self.pair()
            gone, kept = pair[stopped], pair[1 - stopped]
            self.poll(kept, 1)
            reader = reader_of(self.recorders, kept)
            self.recorders.stop(gone)
            rows = self.rows(gone)
            self.poll(kept, 1)
            self.assertEqual((self.state(gone), self.rows(gone)), (("stopped", ""), rows))
            self.assertFalse(reader.stopped.is_set())
            self.assertEqual((self.state(kept)[0], self.gaps(kept)), ("recording", [False] * len(self.rows(kept))))
            self.assertEqual(len(self.rows(kept)), 2 if kept == pair[1] else 5)
            self.recorders.stop(kept)
            self.assertTrue(reader.stopped.is_set())
            self.assertEqual(self.recorders._running, {})

    def test_stopping_one_of_two_on_a_reader_leaves_the_other_recording(self):
        one, two = self.pair()
        reader, masters, end = reader_of(self.recorders, two), self.masters(), self.store.get(two)["end"]
        self.recorders.stop(one, "done")
        self.poll(two, 1)
        self.assertEqual(self.state(one), ("done", ""))
        self.assertEqual((self.state(two)[0], self.store.get(two)["end"]), ("recording", end))
        self.assertEqual((self.saved(two), self.gaps(two)), (["v-106.mp4"], [False]))
        self.assertFalse(reader.stopped.is_set())
        self.assertEqual(self.masters(), masters)

    def test_a_stop_never_moves_an_end_forward(self):
        """One past its end, with segments from before it still to save."""
        one, two = self.pair(first=30 * 4)
        self.source.count = 46
        self.clock.now += 40 * 4
        self.assertEqual(self.poll(two), 0)
        end = self.store.get(one)["end"]
        self.assertEqual((self.state(one)[0], self.clock.now > end), ("recording", True))
        self.recorders.stop(one, "done")
        self.assertEqual((self.state(one)[0], self.store.get(one)["end"]), ("done", end))

    def test_one_that_joins_as_the_first_stops_has_its_init_segment(self):
        one, two = self.pair()
        self.recorders.stop(one)
        self.store.delete(one)
        self.poll(two, 1)
        self.assertEqual((self.saved(two), self.gaps(two)), (["v-106.mp4"], [False]))
        self.assertTrue(os.path.exists(self.store.path(two, self.rows(two)[0]["map"])))

    def test_deleting_one_mid_poll_keeps_the_other_whole(self):
        for deleted in (0, 1):
            pair = self.pair()
            gone, kept = pair[deleted], pair[1 - deleted]
            self.source.on_fetch = lambda url: "-107" in url and self.store.delete(gone)
            with self.assertNoLogs("coax.recordings", "WARNING"):
                self.poll(kept, 2)
                self.source.on_fetch = None
                self.poll(kept, 1)
            self.assertEqual(self.saved(kept)[-3:], ["v-106.mp4", "v-107.mp4", "v-108.mp4"])
            self.assertEqual((self.gaps(kept), os.listdir(self.root)), ([False] * len(self.rows(kept)), [kept]))
            self.recorders.stop(kept)
            self.store.delete(kept)
            self.source.first = 100

    def test_the_first_deleted_between_two_files_leaves_the_second_its_own(self):
        one, two = self.pair()
        link = self.store.link

        def deleted_first(from_id, to_id, name):
            self.store.delete(from_id)
            link(from_id, to_id, name)
        with mock.patch.object(self.store, "link", deleted_first), self.assertNoLogs("coax.recordings", "WARNING"):
            self.poll(two, 1)
        self.assertEqual((self.saved(two), self.saved(two, "a0"), os.listdir(self.root)),
                         (["v-106.mp4"], ["a-106.mp4"], [two]))
        self.assertTrue(os.path.exists(self.store.path(two, self.rows(two)[0]["map"])))

    def test_a_row_that_fails_for_one_is_not_doubled_for_the_other(self):
        one, two = self.pair()
        append, failed = self.store.append, []

        def once(rec_id, track_id, row):
            if (rec_id, track_id) == (two, "v0") and not failed:
                failed.append(row)
                raise OSError("x")
            append(rec_id, track_id, row)
        with mock.patch.object(self.store, "append", once):
            self.poll(two, 1)
            self.poll(two)
        self.assertEqual(self.saved(one), ["v-%d.mp4" % n for n in range(103, 107)])
        self.assertEqual((self.saved(two), self.gaps(one) + self.gaps(two)), (["v-106.mp4"], [False] * 5))

    def test_one_whose_file_cannot_be_read_does_not_hold_up_the_other(self):
        one, two = self.pair()
        path = os.path.join(self.root, one, "recording.json")
        with open(path, encoding="utf-8") as handle:
            whole = handle.read()
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{")
        with self.assertLogs("coax.recordings", "WARNING"):
            self.assertEqual(self.poll(two, 1), recorder.POLL)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(whole)
        self.poll(two, 1)
        self.assertEqual((len(self.rows(one)), len(self.rows(two))), (5, 2))

    def test_a_key_change_with_one_file_unreadable_goes_on_for_both(self):
        one, two = self.pair()
        path = os.path.join(self.root, one, "recording.json")
        with open(path, encoding="utf-8") as handle:
            whole = handle.read()
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{")
        self.source.keys = {106: both("two")}
        with self.assertLogs("coax.recordings", "WARNING"):
            self.poll(two, 1)
        self.assertEqual((len(self.rows(one)), self.saved(two)), (4, ["v-106.mp4"]))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(whole)
        self.poll(two, 1)   # what could not be written is written with the next segment
        self.assertIs(self.store.get(one)["rotating"], True)
        self.assertEqual((len(self.rows(one)), len(self.rows(two))), (5, 2))

    def test_a_full_disk_and_an_unreadable_form_end_both(self):
        one, two = self.pair()
        self.usage.return_value = Usage(9, 9, 0)
        self.assertIsNone(self.poll(two, 1))
        self.assertEqual({self.state(one), self.state(two)}, {("stopped", recorder.FULL)})
        self.usage.return_value = Usage(9, 0, 1 << 40)
        one, two = self.pair()
        self.source.extra = "#EXT-X-BYTERANGE:100@0"
        self.poll(two)
        self.assertIsNone(self.wait(two, recorder.UNREADABLE_FOR))
        self.assertEqual({self.state(one), self.state(two)}, {("stopped", recorder.UNREADABLE)})
        self.assertEqual(self.recorders._running, {})

    def test_a_restart_puts_both_back_on_one_reader(self):
        one, two = self.pair()
        self.poll(two, 1)
        self.recorders.close()
        rows = self.store.rows(one, "v0")
        with open(os.path.join(self.root, one, "v0.jsonl"), "w", encoding="utf-8") as handle:   # its last row was lost
            handle.write("".join(store.json.dumps(row) + "\n" for row in rows[:-1]))
        self.recorders = self.make()
        self.recorders.resume_all()
        self.recorders.resume_all()
        self.assertEqual(len(self.recorders._running), 1)
        self.assertIs(reader_of(self.recorders, one), reader_of(self.recorders, two))
        asked = self.source.asked
        self.poll(two, 1)
        self.assertEqual(self.source.asked, asked + 1)
        self.assertEqual((self.saved(two), self.gaps(two)), (["v-106.mp4", "v-107.mp4"], [False, False]))
        self.assertEqual((self.saved(one)[-2:], self.gaps(one)), (["v-105.mp4", "v-107.mp4"], [False] * 3 + [True]))
        self.assertEqual((self.saved(one, "a0")[-1], self.gaps(one, "a0")), ("a-107.mp4", [False] * 5))

    def test_a_start_before_the_resume_goes_on_with_what_is_there(self):
        one = self.start(program=1)
        self.poll(one)
        self.recorders.close()
        self.recorders = self.make()
        requests = len(self.source.requests)
        two = self.start(program=2)
        self.assertEqual((self.start(program=1), len(self.source.requests)), (one, requests))
        self.recorders.resume_all()
        self.assertEqual(len(self.recorders._running), 1)
        self.poll(one, 1)
        self.assertEqual((len(self.rows(one)), len(self.rows(two))), (4, 1))

    def test_a_key_change_marks_it_rotating(self):
        one, two = self.pair()
        self.source.keys = {107: both("two")}
        self.poll(one, 1)
        self.assertNotIn("rotating", self.store.get(one))
        self.recorders.close()
        self.recorders = self.make()   # the keys of its last segment are read back
        self.recorders.resume_all()
        self.poll(one, 1)
        self.assertIs(self.store.get(one)["rotating"], True)
        three = self.start(program=3)
        self.poll(three, 1)
        self.assertNotIn("rotating", self.store.get(three))   # one key as far as it goes

    def test_a_join_after_the_last_recording_was_deleted_is_not_lost(self):
        one = self.start(program=1)
        self.poll(one)
        reader, joined = reader_of(self.recorders, one), []
        self.store.delete(one)
        retire = self.recorders._retire

        def late(reader):
            if not joined:
                joined.append(self.start(program=2))
            return retire(reader)
        with mock.patch.object(self.recorders, "_retire", late):
            self.assertEqual(reader.poll_once(), 0)
        self.poll(joined[0], 1)
        self.assertEqual(self.saved(joined[0]), ["v-106.mp4"])


class MemberThreadTests(ThreadCase):
    def test_one_thread_until_the_last_is_stopped(self):
        one = self.start(program=1)
        thread = self.reader(one).thread
        two = self.start(program=2)
        self.assertIs(reader_of(self.recorders, two).thread, thread)
        self.recorders.stop(one)
        self.assertTrue(thread.is_alive())
        self.recorders.stop(two)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.recorders._running, {})

    def test_a_start_after_a_stop_is_not_ended_by_the_old_thread(self):
        go, inside = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def slow(url):
            if "v-103" in url and not inside.is_set():
                inside.set()
                go.wait(10)
        self.source.on_fetch = slow
        one = self.start()
        self.assertTrue(inside.wait(10))
        old = reader_of(self.recorders, one)
        with mock.patch.object(recorder, "STOP_WAIT", 0.01):
            self.recorders.stop(one)
        two = self.start()
        go.set()
        old.thread.join(10)
        self.assertFalse(old.thread.is_alive())
        self.assertIsNot(reader_of(self.recorders, two), old)
        self.assertEqual(self.rows(one), [])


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

    def test_real_fetch_passes_the_remaining_deadline_to_transport(self):
        from app.providers import net
        with mock.patch.object(net, "send", side_effect=OSError("offline")) as send:
            recorder.fetch_source(self.root, PROVIDER, False, deadline=123.5)
        self.assertEqual(send.call_args.kwargs["deadline"], 123.5)

    def test_a_redirect_into_this_network_is_not_followed(self):
        import urllib3
        from app.netguard import _PublicOnly
        plain = mock.patch.object(_PublicOnly, "_new_conn", urllib3.connection.HTTPConnection._new_conn)
        plain.start()   # the first address stands for a public one; the redirect's check stays real
        self.addCleanup(plain.stop)
        self.assertEqual(recorder.fetch_source(self.root + "/moved", PROVIDER, True)[1], b"")
        self.assertEqual(self.seen, ["/moved"])

    def test_a_name_that_answers_differently_at_the_connection(self):
        """The check before the fetch passed, the connection's own lookup finds this network: nothing is asked."""
        with mock.patch("app.netguard._local_host", return_value=False):
            self.assertEqual(recorder.fetch_source(self.root + "/x", PROVIDER, True)[:2], (0, b""))
        self.assertEqual(self.seen, [])

    def test_a_proxy_from_the_environment_is_not_used(self):
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1",
                                          "NO_PROXY": "", "no_proxy": ""}), \
                mock.patch("app.netguard._public_addresses", lambda host: [host]), \
                mock.patch("app.netguard._local_host", lambda url: False):
            self.assertEqual(recorder.fetch_source(self.root + "/x", PROVIDER, True)[1], b"#EXTM3U")

    @mock.patch("app.netguard._public_addresses", lambda host: [host])
    def test_redirects_end(self):
        with mock.patch("app.netguard._local_host", return_value=False):
            self.assertEqual(recorder.fetch_source(self.root + "/loop", PROVIDER, True)[:2], (0, b""))
        self.assertGreater(len(self.seen), 1)
        self.assertLess(len(self.seen), 12)

    @mock.patch("app.netguard._public_addresses", lambda host: [host])
    @mock.patch("app.netguard._local_host", lambda url: False)
    def test_the_default_fetch(self):
        self.assertEqual(recorder.fetch_source(self.root + "/moved", PROVIDER, False),
                         (200, "#EXTM3U", self.root + "/a/list.m3u8"))
        self.assertEqual(recorder.fetch_source(self.root + "/x", PROVIDER, True)[1], b"#EXTM3U")
        self.assertEqual(recorder.fetch_source(self.root + "/none", PROVIDER, True)[:2], (404, b""))

    @mock.patch("app.netguard._public_addresses", lambda host: [host])
    def test_what_cannot_be_read_whole_is_no_answer(self):
        self.assertEqual(recorder.fetch_source(self.root + "/short", PROVIDER, True)[:2], (0, b""))
        with mock.patch.object(recorder, "MAX_SEGMENT", 3):
            self.assertEqual(recorder.fetch_source(self.root + "/x", PROVIDER, True)[:2], (0, b""))
        with mock.patch.object(recorder, "MAX_PLAYLIST", 3):
            self.assertEqual(recorder.fetch_source(self.root + "/x", PROVIDER, False)[:2], (0, ""))
        self.assertEqual(recorder.fetch_source("http://127.0.0.1:1/x", PROVIDER, True)[:2], (0, b""))


if __name__ == "__main__":
    unittest.main()
