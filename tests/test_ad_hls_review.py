"""HLS seek targets must follow the displayed clock and confirmed returns."""
import unittest
from unittest import mock

from app import adbreaks
from app.recordings import hls, recorder, store
from tests.test_adbreaks import NOON, after, playlist
from tests.test_admarks import marks, picture, tables
from tests.test_recordings_recorder import RecorderCase

OUT = '#EXT-X-DATERANGE:ID="a",START-DATE="2026-12-29T12:00:00Z",SCTE35-OUT=0xFC30,'
RETURN = '#EXT-X-DATERANGE:ID="a",END-DATE="2026-12-29T12:00:20Z"'


class PlaylistTests(unittest.TestCase):
    def test_renumbering_drops_old_cues_even_when_dates_continue(self):
        reader, timed = adbreaks.admarks.Marks(), set()
        before = adbreaks.of_hls(reader, playlist(2, {100: "#EXT-X-CUE-OUT:30"}, first=100), timed=timed)
        self.assertEqual(after(before), [[500, 530]])
        self.assertEqual(timed, {NOON + 530})
        text = playlist(2, first=102).replace("SEQUENCE:102", "SEQUENCE:0")
        self.assertEqual(adbreaks.of_hls(reader, text, retain_cues=True, timed=timed), [])
        self.assertEqual(timed, set())

    def test_extrapolated_date_reports_break_without_seek(self):
        clear = adbreaks.Clear()
        clear.window([[101, 6]], dated=True)
        clear.sent(101, tables() + picture(100, more=adbreaks.admarks._sei("a", 17)))
        self.assertEqual(clear.during(10, date=clear.dates[101] + 6.25, skip=True),
                         [{"start": 3.75, "end": 20.75, "by": "source"}])

    def test_overlapping_dates_follow_newest_sequence_after_refresh(self):
        clear = adbreaks.Clear()
        clear.window([[101, 6], [102, 6, 1]], dated=True)
        clear.dates[102] = clear.dates[101] + 1
        clear.sent(101, tables() + picture(100, more=adbreaks.admarks._sei("a", 17)))
        clear.sent(102, tables() + picture(0, more=adbreaks.admarks._sei("b", 8)))
        for _ in range(2):
            self.assertEqual(clear.during(10, date=clear.dates[102] + 1),
                             [{"start": 9, "end": 17, "by": "source"}])
            clear.dates[101] = clear.dates.pop(101)

    def test_switch_limits_all_clocks_before_and_after_scan(self):
        clear = adbreaks.Clear()
        clear.window([[101, 6], [102, 4, 1], [103, 15]], dated=True)
        clear.sent(101, tables() + picture(100, more=adbreaks.admarks._sei("a", 17)))
        for scanned in (False, True):
            if scanned:
                clear.sent(102, tables() + picture(0))
            for at, clock in ((50, dict(segment=(101, 2.5))), (50, dict(date=clear.dates[101] + 2.5)),
                              (102.5, dict(pts=True))):
                [ad] = clear.during(at, skip=True, **clock)
                self.assertNotIn("skip", ad)
            self.assertEqual(clear.during(50, date=clear.dates[102] + 1, skip=True), [])

    def test_recorder_keeps_cues_and_confirmed_dates_only(self):
        marks = mock.Mock(last=0, of={0: [(1, 2, "a", "cue"), (2, 5, "b", "planned"), (5, 6, "c")]})
        marks.playlist.return_value = {}
        segment = {"duration": 6, "at": 0}
        recorder._Reader._mark(mock.Mock(), mock.Mock(marks=marks), "", [segment])
        self.assertEqual(segment["ads"], [[1, 2], [5, 6]])
        self.assertEqual(segment["dated_ads"], [0, 1])

    def test_planned_duration_never_becomes_a_picture_countdown(self):
        reader = adbreaks.admarks.Marks()
        adbreaks.of_hls(reader, playlist(6, {0: OUT + "PLANNED-DURATION=60"}))
        self.assertEqual(marks(reader.put(tables() + picture(100), 0)), [{"ad": "a"}])

    def test_late_return_replaces_planned_and_previously_timed_ends(self):
        for planned in (True, False):
            reader, timed = adbreaks.admarks.Marks(), set()
            tag = OUT + ("PLANNED-" if planned else "") + "DURATION=60"
            before = adbreaks.of_hls(reader, playlist(6, {0: tag}), timed=timed)
            self.assertEqual(after(before), [[0, 60]])
            self.assertEqual(timed, set() if planned else {NOON + 60})
            spans = adbreaks.of_hls(reader, playlist(6, {14: RETURN}, first=14), retain_cues=True, timed=timed)
            self.assertEqual(after(spans), [[0, 20]])
            self.assertEqual(timed, {NOON + 20})


class RecordingTests(RecorderCase):
    def test_shorter_resume_overrides_already_saved_segments(self):
        for offset in (20, 0):
            self.source.extra = ('#EXT-X-PROGRAM-DATE-TIME:2026-12-29T12:00:00Z\n'
                                 '#EXT-X-DATERANGE:ID="a",CLASS="com.apple.hls.interstitial",'
                                 'START-DATE="2026-12-29T12:00:00Z",X-RESUME-OFFSET=60')
            rec_id = self.start()
            self.poll(rec_id)
            self.assertTrue(self.rows(rec_id)[-1]["ads"])
            self.source.extra = ('#EXT-X-PROGRAM-DATE-TIME:2026-12-29T12:00:24Z\n'
                                 '#EXT-X-DATERANGE:ID="a",X-RESUME-OFFSET=%s' % offset)
            self.poll(rec_id, slide=6)
            self.recorders.stop(rec_id, "done")
            reopened = store.Store(self.root)
            self.assertEqual(hls.ads(reopened.get(rec_id), lambda key: reopened.ad_rows(rec_id, key)),
                             [{"start": 0, "end": 8, "by": "source", "skip": True}] if offset else [])
