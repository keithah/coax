"""Where the ads are in clear and protected plays (POST /client/v1/ads, app/adbreaks.py)."""
import base64
import json
import os
import unittest
from unittest import mock

from app import adbreaks, admarkers, audit, hlscut, hub, renditions, share
from app.guide import output
from tests.test_admarks import VIDEO, cue, packet, picture, splice_insert, tables
from tests.test_auth_server import remote
from tests.test_captionlog import batch
from tests.test_drm_relay import CDN, FP, MPD, RelayCase

NOON = 1798545600.0      # 2026-12-29T12:00:00Z, where these playlists begin
SPLICE = "#EXT-X-SPLICEPOINT-SCTE35:%s"      # as DirecTV sends them: 135 s of a provider's ads, then 60 s of a distributor's, 15 s
CUES = ("/DA8AAAAAAAAAP/wBQb/5BNkiwAmAiRDVUVJADB1Fn//AAC5ZPAMEERJU0MxMDE3MDIzOV85OTkwAQFAzFz+",
        "/DAxAAAAAAAAAP/wFAUAACOOf+//5Mz48X4AUm8dAAAAAAAMAQpDVUVJAJ8wNDcqUPMq8g==",
        "/DA8AAAAAAAAAP/wBQb/5R9zyQAmAiRDVUVJADB1SH//AAAUmXAMEERJU0MxMDE3MDIyNV85OTkwAQG0kJ+s")
MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nlow/v.m3u8?s=1\n"


def playlist(count, tags=None, first=0):
    """Segments of 5 s. tags: {number: line ahead of it}."""
    lines = ["#EXTM3U", "#EXT-X-MEDIA-SEQUENCE:%d" % first, "#EXT-X-PROGRAM-DATE-TIME:2026-12-29T12:%02d:%02d.000Z" % divmod(first * 5, 60)]
    for n in range(first, first + count):
        lines += [(tags or {}).get(n, "#"), "#EXTINF:5.000,", "s%d.m4s" % n]
    return "\n".join(lines) + "\n"


def after(spans):
    return [[start - NOON, end and end - NOON] for start, end in spans]


class PlaylistTests(unittest.TestCase):
    def of(self, text, marks=None):
        return after(adbreaks.of_hls(marks or adbreaks.admarks.Marks(), text))

    def test_rounded_cue_uses_the_earlier_segment_boundary(self):
        text = playlist(7, {0: "#EXT-X-CUE-OUT:30"}).replace("5.000,", "5.970,")
        timed = set()
        [[_, end]] = adbreaks.of_hls(adbreaks.admarks.Marks(), text, timed=timed)
        self.assertAlmostEqual(end - NOON, 29.85, places=3)
        self.assertIn(round(end, 3), timed)

    def test_marker_types_once_per_feed(self):
        seen = []
        marks = adbreaks.admarks.Marks(observe=seen.append)
        self.of(playlist(10, {0: "#EXT-X-CUE-OUT:10", 2: "#EXT-X-CUE-IN", 3: SPLICE % CUES[0]}), marks)
        marks.put(tables() + picture(100) + cue(104, 30) + picture(104))
        marks.put(tables() + picture(108, more=adbreaks.admarks._sei("quiet-11", None)))
        self.assertEqual(seen, ["hls-cue", "hls-scte35", "ts-scte35"])
        marks.put(tables() + picture(110, more=adbreaks.admarks._sei("one", 24)))
        self.assertEqual(seen[-1], "sei")

    def test_ads_that_follow_at_once_are_one_break(self):
        text = playlist(60, {4: SPLICE % CUES[0], 31: SPLICE % CUES[1], 43: SPLICE % CUES[2]})
        [[start, end]] = self.of(text)
        self.assertEqual((start, round(end)), (20, 230))

    def test_a_break_that_is_still_on(self):
        date = '#EXT-X-DATERANGE:ID="%s",CLASS="com.apple.hls.interstitial",START-DATE="2026-12-29T12:00:22.000Z"%s'
        self.assertEqual(self.of(playlist(6, {4: date % ("a", ",PLANNED-DURATION=60")})), [[22, 82]])
        self.assertEqual(self.of(playlist(6, {4: "#EXT-X-CUE-OUT"})), [[20, None]])

    def test_interstitial_cannot_skip_past_primary_resume(self):
        tag = ('#EXT-X-DATERANGE:ID="a",CLASS="com.apple.hls.interstitial",'
               'START-DATE="2026-12-29T12:00:20Z",DURATION=18')
        for offset in (",X-RESUME-OFFSET=6", '\n#EXT-X-DATERANGE:ID="a",X-RESUME-OFFSET=6'):
            self.assertEqual(self.of(playlist(10, {4: tag + offset})), [[20, 26]])

    def test_its_first_tag_has_left_the_playlist(self):
        marks = adbreaks.admarks.Marks()
        self.assertEqual(self.of(playlist(6, {4: "#EXT-X-CUE-OUT"}), marks), [[20, None]])
        self.assertEqual(self.of(playlist(6, {9: "#EXT-X-CUE-IN"}, first=5), marks), [[25, 45]])

    def test_no_ads_and_no_time_of_day(self):
        self.assertEqual(self.of(playlist(6)), [])
        self.assertEqual(self.of(playlist(6, {2: "#EXT-X-CUE-OUT:10"}).replace("PROGRAM-DATE", "X")), [])


class TalkTests(unittest.TestCase):
    def play(self, until, lines, talk=None, begin=0):
        """The first and last question at which it is ads."""
        talk, on = talk or adbreaks.Talk(), []
        for at in range(begin, until, 5):
            talk.hear(at, [line for line in lines if at - 5 < line[0] <= at], at)
            if talk.silent() is not None:
                on.append(at)
        return (on[0], on[-1]) if on else None

    TALK = [[at, at + 3, "SOMETHING WAS SAID HERE IN THE PROGRAM NUMBER %d" % at] for at in range(0, 100, 4)]

    def test_hint_history_limit_keeps_the_full_speech_count(self):
        talk = adbreaks.Talk()
        with mock.patch.object(adbreaks.captions, "TEXT_LIMIT", 7):
            talk.hear(5, [[1, 2, "WELCOME"], [3, 4, "BACK"]], 5)
            self.assertEqual(talk.text, "ME BACK")
            self.assertEqual(talk.count, len(" WELCOME BACK"))

    def test_a_silence_after_talk(self):
        self.assertEqual(self.play(200, self.TALK + [[180, None, "WELCOME BACK"]]), (130, 175))

    def test_sooner_after_words_that_lead_to_a_break(self):
        self.assertEqual(self.play(180, self.TALK + [[99, 100, "WE'LL BE RIGHT BACK."], [150, None, "HELLO"]]), (110, 145))

    def test_a_program_without_captions_is_left_alone(self):
        self.assertIsNone(self.play(400, []))
        self.assertIsNone(self.play(400, [[1, 2, "[MUSIC]"]]))
        self.assertEqual(self.play(900, self.TALK)[1], 395)      # and a long silence is no break

    def test_live_captions_that_grow_count_once(self):
        lines = [[1, None, "WE ARE LIVE FROM THE STADIUM TONIGHT"[:n]] for n in range(2, 37)]
        talk = adbreaks.Talk()
        talk.hear(5, lines, 5)
        self.assertEqual((talk.text, talk.count), (" WE ARE LIVE FROM THE STADIUM TONIGHT", 37))

    def test_a_seek_begins_anew(self):
        talk = adbreaks.Talk()
        self.play(100, self.TALK, talk)
        talk.hear(1000, [], 100)
        self.assertIsNone(talk.silent())

    def test_a_time_in_which_nobody_asked_is_no_silence(self):
        talk = adbreaks.Talk()
        self.play(100, self.TALK, talk)
        talk.hear(220, [], 220)
        self.assertIsNone(talk.silent())

    def test_a_caption_that_is_loaded_ahead_counts_from_when_it_is_shown(self):
        talk = adbreaks.Talk()
        self.play(130, self.TALK, talk)
        talk.hear(135, [[148, 150, "WELCOME BACK"]], 135)
        self.assertEqual(talk.silent(), 129)
        talk.hear(140, [], 140)
        self.assertEqual(talk.silent(), 129)
        talk.hear(150, [], 150)
        self.assertIsNone(talk.silent())


class PictureClockTests(unittest.TestCase):
    def test_adjacent_playlist_windows_have_one_clock_in_either_order(self):
        windows = ([[1, 3], [2, 4]], [[3, 2], [4, 5]])
        for first, second in (windows, windows[::-1]):
            clear = adbreaks.Clear()
            with mock.patch.object(adbreaks.time, "time", return_value=NOON):
                original = clear.dates_for(first)
                clear.dates_for(second)
                self.assertEqual(clear.dates_for(first), original)
            self.assertEqual(clear.dates[3], clear.dates[2] + 4)

    def test_skipped_playlist_window_arriving_late_cannot_overlap(self):
        from itertools import permutations
        for order in permutations((1, 2, 3)):
            clear = adbreaks.Clear()
            with mock.patch.object(adbreaks.time, "time", return_value=NOON):
                for seq in order:
                    clear.dates_for([[seq, 5]])
            self.assertEqual([clear.dates[n] - clear.dates[1] for n in range(1, 4)], [0, 5, 10], order)

    def test_a_late_window_too_long_for_its_gap_keeps_published_dates(self):
        clear = adbreaks.Clear()
        with mock.patch.object(adbreaks.time, "time", return_value=NOON):
            clear.dates_for([[1, 5]])
            clear.dates_for([[3, 5]])
            before = clear.dates.copy()
            self.assertEqual(set(clear.dates_for([[1, 5], [2, 7], [3, 5]])), {1, 3})
            self.assertEqual(clear.dates, before)
            self.assertEqual(set(clear.dates_for([[1, 5], [2, 7], [3, 5], [4, 5]])), {1, 3, 4})
            self.assertEqual(clear.dates[4], before[3] + 5)

    def test_estimated_gap_is_bounded_in_either_direction(self):
        for first, second, distance in ((1, 10001, 241), (10001, 1, -241)):
            clear = adbreaks.Clear()
            clear.dates_for([[first, 5]])
            clear.dates_for([[second, 5]])
            self.assertEqual(clear.dates[second] - clear.dates[first], 5 * distance)

    def test_long_clock_across_wrap_then_switch(self):
        clear = adbreaks.Clear()
        reader = clear.pictures
        reader.feed(tables() + b"".join(picture(t) for t in range(-2500, 101, 100)))
        self.assertEqual(adbreaks.admarks.elapsed(reader.last, reader.first), 2400)
        reader.feed(picture(102, more=adbreaks.admarks._sei("old", 4)) + picture(105, key=False))
        reader.feed(picture(500, more=adbreaks.admarks._sei("new", 7)))
        self.assertEqual(clear.during(103)[0]["start"], 102)
        self.assertEqual(clear.during(500)[0]["start"], 500)

    def test_repeated_sps_does_not_turn_a_b_picture_into_a_clock_reset(self):
        clear = adbreaks.Clear()
        sps = bytes.fromhex("00000167") + b"abc"
        clear.pictures.feed(tables() + picture(10, more=adbreaks.admarks._sei("a", 5))
                            + picture(10.12, key=False, more=sps) + picture(10.04, key=False, more=sps))
        self.assertFalse(clear.pictures.previous)
        self.assertEqual(clear.during(10.04), [{"start": 10, "end": 15, "by": "source"}])

    def test_read_error_preserves_current_and_previous_breaks(self):
        clear = adbreaks.Clear()
        for at in (100, 500):
            clear.pictures.feed(tables() + picture(at, more=adbreaks.admarks._sei("a", 5)))
        with self.assertLogs("coax.server", "WARNING"), mock.patch.object(clear.pictures, "_read", side_effect=ValueError):
            clear.pictures.feed(bytes(188))
        for at in (100, 500):
            self.assertEqual(clear.during(at)[0]["start"], at)

    def test_non_keyframe_clock_jump_thresholds(self):
        for step, reset in ((-1, False), (-1.01, True), (120, False), (121, True)):
            reader = adbreaks.Pictures()
            reader.feed(tables() + picture(200) + picture(200 + step, key=False))
            self.assertEqual(bool(reader.previous), reset, step)

    def test_hls_forward_jump_thresholds(self):
        for seconds, limit in ((6, 6), (15, 10)):
            for step, reset in ((limit, False), (limit + 0.01, True)):
                with self.subTest(seconds=seconds, step=step):
                    reader = adbreaks.Pictures(segment_seconds=seconds)
                    reader.feed(tables() + picture(200) + picture(200 + step, key=False))
                    self.assertEqual(bool(reader.previous), reset)

    def test_replayed_program_replaces_old_ad_even_after_plain_keyframes(self):
        stream = share.Share(mock.Mock())
        stream._keep(tables() + picture(100, more=adbreaks.admarks._sei("old", 6)) + picture(106) + picture(110))
        self.assertTrue(stream.breaks(102))
        stream._keep(picture(99) + picture(102))
        self.assertEqual(stream.breaks(102), [])

    def test_newest_matching_archive_wins_and_the_fifth_expires(self):
        clear = adbreaks.Clear()
        clear.pictures.feed(tables())
        for start, duration in ((100, 4), (100, 7), (500, 4), (900, 4), (1300, 4)):
            clear.pictures.feed(picture(start, more=adbreaks.admarks._sei("a", duration)))
        self.assertEqual(clear.during(100)[0]["end"], 107)
        clear.pictures.feed(picture(1700))
        self.assertEqual(clear.during(100)[0]["end"], 107)
        clear.pictures.feed(picture(2100))
        self.assertFalse(clear.during(100))

    def test_final_picture_ends_at_the_next_frame_across_wrap(self):
        clear = adbreaks.Clear()
        clear.pictures.feed(tables() + picture(-0.06, more=adbreaks.admarks._sei("old", 4))
                            + picture(-0.02, key=False) + picture(500))
        self.assertTrue(clear.during(0.01))
        self.assertFalse(clear.during(0.02))

    def test_active_final_picture_takes_precedence_until_it_ends(self):
        clear = adbreaks.Clear()
        clear.pictures.feed(tables() + picture(100, more=adbreaks.admarks._sei("old", 4))
                            + picture(102, key=False) + picture(100) + picture(100.04, key=False))
        self.assertFalse(clear.during(100.07))
        self.assertTrue(clear.during(100.08))

    def test_unknown_frame_length_covers_only_the_last_timestamp(self):
        clear = adbreaks.Clear()
        clear.pictures.feed(tables() + picture(100, more=adbreaks.admarks._sei("old", 4)) + picture(500))
        self.assertTrue(clear.during(100))
        self.assertFalse(clear.during(100.001))

    def test_buffered_ad_survives_a_clock_change_until_the_old_clock_expires(self):
        clear = adbreaks.Clear()
        with mock.patch.object(adbreaks.time, "monotonic", return_value=10):
            clear.pictures.feed(tables() + picture(100, more=adbreaks.admarks._sei("old", 8))
                                + picture(106, key=False) + picture(0))
        with mock.patch.object(adbreaks.time, "monotonic", return_value=15):
            self.assertEqual(clear.during(104), [{"start": 100, "end": 108, "by": "source"}])
            self.assertEqual(clear.during(0), [])
        with mock.patch.object(adbreaks.time, "monotonic", return_value=71):
            self.assertEqual(clear.during(104), [])

    def test_missing_packets_keep_buffered_breaks_without_extending_them(self):
        stream = share.Share(mock.Mock())
        stream._keep(tables() + picture(30, more=adbreaks.admarks._sei("a", 9)) + picture(34, key=False))
        self.assertTrue(stream.breaks(32))
        stream.chunks.clear()
        stream.end += 188
        stream._keep(tables() + picture(50))
        self.assertEqual(stream.breaks(32), [{"start": 30, "end": 39, "by": "source"}])
        self.assertEqual(stream.breaks(50), [])

    def test_clock_restart_inside_hls_preserves_both_parts_of_segment(self):
        clear = adbreaks.Clear()
        clear.dates[1] = NOON
        clear.sent(1, tables() + picture(100, more=adbreaks.admarks._sei("a", 1))
                   + picture(101) + picture(101.96, key=False) + picture(102, key=False)
                   + picture(0, more=adbreaks.admarks._sei("b", 3)))
        self.assertEqual(clear.during(0, pts=True), [{"start": 0, "end": 3, "by": "source"}])
        self.assertEqual(clear.during(100, pts=True), [{"start": 100, "end": 101, "by": "source"}])
        self.assertEqual(clear.during(0, NOON), [{"start": 0, "end": 1, "by": "source"},
                                               {"start": 2.04, "end": 5.04, "by": "source"}])

    def test_forward_jump_inside_hls_dates_the_mark_after_the_last_frame(self):
        clear = adbreaks.Clear()
        clear.window([[1, 6]], dated=True)
        clear.sent(1, tables() + picture(100) + picture(100.04, key=False)
                   + picture(160.04, more=adbreaks.admarks._sei("a", 3)))
        self.assertEqual(clear.during(0, clear.dates[1]), [{"start": 0.08, "end": 3.08, "by": "source"}])
        self.assertEqual(clear.during(161, pts=True), [{"start": 160.04, "end": 163.04, "by": "source"}])

    def test_undated_hls_uses_only_the_segment_on_screen(self):
        clear = adbreaks.Clear()
        clear.window([[101, 6], [102, 4]])
        clear.sent(101, tables() + picture(100, more=adbreaks.admarks._sei("a", 17)))
        self.assertEqual(clear.during(50, segment=(101, 2.5), skip=True),
                         [{"start": 47.5, "end": 64.5, "by": "source", "skip": True}])
        clear.window([[101, 6], [102, 4, 1]])
        [ad] = clear.during(50, segment=(101, 2.5), skip=True)
        self.assertNotIn("skip", ad)
        clear.sent(102, tables() + picture(100))
        for discontinuity in (0, 1):
            clear.window([[101, 6], [102, 4, discontinuity]])
            [ad] = clear.during(50, segment=(101, 2.5), skip=True)
            self.assertNotIn("skip", ad)
        for anchor in ((102, 1), (101, 6), (101, -1), (103, 0)):
            self.assertEqual(clear.during(50, segment=anchor, skip=True), [])

    def test_continuous_ts_skip_cannot_cross_a_later_clock(self):
        clear = adbreaks.Clear()
        clear.pictures.feed(tables() + picture(1000, more=adbreaks.admarks._sei("a", 30))
                            + picture(1005, key=False) + picture(1006, key=False) + picture(0) + picture(1))
        [ad] = clear.during(1005, skip=True)
        self.assertNotIn("skip", ad)

    def test_pts_skip_cannot_cross_a_later_clock(self):
        clear = adbreaks.Clear()
        clear.window([[101, 6], [102, 4, 1]])
        clear.sent(101, tables() + picture(100, more=adbreaks.admarks._sei("a", 17)))
        [ad] = clear.during(102.5, pts=True, skip=True)
        self.assertNotIn("skip", ad)
        clear.sent(102, tables() + picture(0))
        [ad] = clear.during(102.5, pts=True, skip=True)
        self.assertNotIn("skip", ad)

    def test_all_clocks_of_one_hls_segment_keep_their_marks(self):
        clear = adbreaks.Clear()
        clear.dates[1] = NOON
        clear.window([[1, 9]])
        data = tables() + picture(60, more=adbreaks.admarks._sei("early", 1)) + picture(61, key=False)
        for start in (50, 40, 30, 20, 10):
            data += picture(start) + picture(start + 1, key=False)
        clear.sent(1, data + picture(0, more=adbreaks.admarks._sei("a", 3)))
        self.assertEqual([part[0] for part in clear.segments[1]], list(range(7)))
        self.assertEqual(clear.during(60, pts=True), [{"start": 60, "end": 61, "by": "source"}])
        self.assertEqual(clear.during(0, NOON), [{"start": 0, "end": 1, "by": "source"},
                                               {"start": 6, "end": 9, "by": "source"}])

    def test_reordered_frames_set_the_duration_before_an_hls_restart(self):
        clear = adbreaks.Clear()
        clear.window([[1, 6]], dated=True)
        data = tables() + picture(100)
        data += b"".join(picture(t, key=False) for t in (100.12, 100.04, 100.08, 100.24, 100.16, 100.20))
        clear.sent(1, data + picture(0, more=adbreaks.admarks._sei("a", 3)))
        self.assertEqual(clear.during(0, clear.dates[1]), [{"start": 0.28, "end": 3.28, "by": "source"}])

    def test_interrupted_segment_is_scanned_again(self):
        clear = adbreaks.Clear()
        clear.dates[7] = NOON
        data = tables() + picture(0, more=adbreaks.admarks._sei("a", 5))

        def short(feed):
            feed(data)
            return False

        clear.scan(7, short)
        self.assertNotIn(7, clear.segments)
        clear.sent(7, data + picture(3))
        self.assertEqual(clear.during(0, pts=True), [{"start": 0, "end": 3, "by": "source"}])
        self.assertEqual(clear.during(0, NOON), [{"start": 0, "end": 3, "by": "source"}])

    def test_segment_cache_accepts_lower_numbers_after_a_restart(self):
        clear = adbreaks.Clear()
        for n in range(1000, 1120):
            clear.sent(n, b"")
        clear.sent(1, tables() + picture(1))
        self.assertIn(1, clear.segments)
        self.assertEqual(len(clear.segments), 120)

    def test_same_timestamp_can_start_a_different_break(self):
        clear = adbreaks.Clear()
        clear.pictures.feed(tables() + picture(8, more=adbreaks.admarks._sei("source", 30)))
        clear.pictures.feed(picture(8, more=adbreaks.admarks._sei("quiet-2", None)))
        self.assertEqual(clear.during(9), [{"start": 8, "end": None, "by": "captions"}])

    def test_reordered_pictures_across_wrap_keep_the_break(self):
        clear = adbreaks.Clear()
        clear.pictures.feed(tables() + picture(-2, more=adbreaks.admarks._sei("source", 8))
                            + picture(0.04, key=False) + picture(-0.04, key=False) + picture(2))
        self.assertEqual(clear.during(1), [{"start": -2, "end": 2, "by": "source"}])

    def test_sps_ends_a_break_on_the_open_gop_intra_picture_only(self):
        def frame(at, first):
            p = picture(at, key=False, more=b"\0\0\1\x67abc")
            return p.replace(b"slice", bytes([first]) + b"data")

        for intra in (0xb0, 0x88):  # I slice types 2 and 7
            clear = adbreaks.Clear()
            clear.pictures.feed(tables() + picture(10, more=adbreaks.admarks._sei("a", 30))
                                + frame(11, 0xc0) + frame(10.96, 0xa0))  # P then reordered B
            p = frame(12, intra)
            clear.pictures.feed(packet(VIDEO, p[5 + p[4]:-5]))
            clear.pictures.feed(packet(VIDEO, p[-5:], start=False))
            self.assertEqual(clear.during(11), [{"start": 10, "end": 12, "by": "source"}])

    def test_keyframe_split_before_its_slice_does_not_restart_the_clock(self):
        clear = adbreaks.Clear()
        frame = picture(12)
        split = frame.index(b"\0\0\1\x65")
        clear.pictures.feed(tables() + picture(10, more=adbreaks.admarks._sei("a", 6))
                            + packet(VIDEO, frame[5 + frame[4]:split], rai=True))
        clear.pictures.feed(packet(VIDEO, frame[split:], start=False))
        self.assertEqual(clear.during(11), [{"start": 10, "end": 12, "by": "source"}])

    def test_hls_segments_with_identical_timestamps_use_their_own_dates(self):
        clear = adbreaks.Clear()
        clear.dates = {1: NOON, 2: NOON + 5}
        clear.sent(2, tables() + picture(0))
        clear.sent(1, tables() + picture(0, more=adbreaks.admarks._sei("a", 30)))
        self.assertEqual(clear.during(6, NOON + 6), [{"start": 0, "end": 5, "by": "source"}])


class AdsTests(RelayCase):
    def setUp(self):
        super().setUp()
        self.app.hub = hub.Hub(self.store.get)
        self.app.hub.markers = self.app.ads.history
        self.asked, self.media = [], playlist(60, {4: SPLICE % CUES[0], 31: SPLICE % CUES[1], 43: SPLICE % CUES[2]})
        self.clock = 1000.0
        mock.patch.object(renditions, "read", self.read).start()
        mock.patch.object(adbreaks.time, "monotonic", lambda: self.clock).start()

    def read(self, provider, url, source, limit, **how):
        self.asked.append(url)
        if isinstance(self.media, Exception):
            raise self.media
        return 200, (MASTER if url == CDN else self.media).encode(), url, None

    def ads(self, **more):
        status, answer = self.ask("POST", "/ads", self.token, batch(**dict({"at": 500.0, "date": NOON + 100, "lines": []}, **more)))
        return answer["ads"] if status == 200 else status

    def test_clear_viewers_ask_about_the_same_stream_on_their_own_clocks(self):
        session = mock.Mock(closed=False, channel_id=9)
        session.share = share.Share(session)
        viewer = mock.Mock(channel_id=3, dropped=False, at=0, taps=0, engine=None, cut=None)
        session.share.viewers.append(viewer)
        self.app.hub._sessions.append(session)
        data = adbreaks.admarks.Marks().put(tables() + picture(100) + cue(104, 30) + picture(104) + picture(110) + picture(135))
        session.iter_bytes.return_value = iter(data[i:i + 157] for i in range(0, len(data), 157))
        while session.share.read(viewer, 0):
            pass
        self.assertFalse(session.share.ads.pictures.events)  # nobody asked yet
        other = mock.Mock(channel_id=3, dropped=False, device="tablet", engine=None, cut=None)
        session.share.viewers.append(other)
        expected = [{"start": 104, "end": 134, "by": "source"}]
        self.assertEqual(self.ads(stream="ts", at=101), expected)
        self.assertEqual(self.ads(stream="ts", at=111, skip=True), [dict(expected[0], skip=True)])
        self.assertEqual(self.app.hub.clear_ads("3", "ts", 120, None, "tablet"), expected)
        other.dropped = True
        viewer.dropped = True
        self.assertEqual(self.ads(stream="ts", at=120), [])
        self.assertEqual(self.asked, [])

    def test_eviction_before_a_packet_boundary_across_two_polls(self):
        stream = share.Share(mock.Mock())
        stream._keep(tables() + picture(30, more=adbreaks.admarks._sei("a", 9)))
        self.assertTrue(stream.breaks(32))
        stream.chunks.clear()
        stream.end += 100  # first retained byte is 88 bytes short of the next packet
        stream._keep(bytes(17))
        self.assertEqual(stream.breaks(32), [])
        stream._keep(bytes(10))
        stream._keep(bytes(61) + tables() + picture(50, more=adbreaks.admarks._sei("b", 4)))
        self.assertEqual(stream.breaks(51), [{"start": 50, "end": 54, "by": "source"}])

    def test_dates_follow_the_latest_window_when_sequence_numbers_restart(self):
        timeline = adbreaks.Clear()
        timeline.dates = {n: NOON + n for n in range(1000, 1240)}
        self.assertEqual(set(timeline.dates_for([[1, 3], [2, 4]])), {1, 2})
        self.assertEqual(len(timeline.dates), 240)

    def test_earlier_playlist_finishes_after_a_later_one(self):
        timeline = adbreaks.Clear()
        with mock.patch.object(adbreaks.time, "time", return_value=NOON + 5):
            later = timeline.dates_for([[11, 2], [12, 3]])
        earlier = timeline.dates_for([[9, 2], [10, 1.5], [11, 2]])
        self.assertEqual(earlier[11], later[11])
        self.assertEqual(timeline.dates, {9: NOON - 3.5, 10: NOON - 1.5, 11: NOON, 12: NOON + 2})

    def test_clear_hls_segments_can_arrive_out_of_order_and_cut_a_break_short(self):
        session = mock.Mock(closed=False, channel_id=3, hls_last_seen=1, hls_devices={})
        session.share = share.Share(session)
        self.app.hub._sessions.append(session)
        for seq, frame in [(2, picture(120)), (1, picture(110, more=adbreaks.admarks._sei("bridge", 30)))]:
            reader = adbreaks.Pictures()
            reader.feed(tables() + frame)
            session.share.ads.segment(seq, reader)
        self.assertEqual(self.ads(stream="hls", at=111, date=None), [])
        self.assertEqual(self.ads(stream="ts", at=111), [])
        self.assertEqual(self.ads(stream="hls", at=111, date=NOON), [])
        clock = lambda rows, run: session.share.ads.window(rows, run, dated=True)
        with mock.patch.object(adbreaks.time, "time", return_value=NOON + 20):
            playlist = output.variant_playlist({"segs": [[1, 10], [2, 10]]}, "?t=test", clock)
        self.assertIn("#EXT-X-PROGRAM-DATE-TIME:2026-12-29T12:00:00.000+00:00", playlist)
        self.assertEqual(self.ads(stream="hls", at=111, date=None), [])
        anchor = {"seq": 1, "offset": 1}
        self.assertEqual(self.ads(stream="hls", at=2, date=None, segment=anchor), [{"start": 1, "end": 11, "by": "source"}])
        self.assertEqual(self.ads(stream="hls", at=2, date=NOON, segment=anchor), 400)
        self.assertEqual(self.ads(stream="hls", at=2, date=None, segment={"seq": True, "offset": 0}), 400)
        self.assertEqual(self.ads(stream="hls", at=2, date=NOON + 1), [{"start": 1, "end": 11, "by": "source"}])
        self.assertEqual(self.ads(stream="hls", at=111, date=None, pts=True), [{"start": 110, "end": 120, "by": "source"}])
        self.assertEqual(self.ads(stream="hls", at=111, date=None, pts=False), [])

    def test_published_break_separates_continuous_timestamps_even_with_a_late_old_request(self):
        ads = adbreaks.Clear()
        ads.window([[1, 6], [2, 6], [3, 6, 1]], dated=True)
        ads.sent(3, tables() + picture(112))
        ads.sent(2, tables() + picture(106, more=adbreaks.admarks._sei("old", 20)))
        self.assertTrue(ads.during(107, pts=True))
        self.assertTrue(ads.during(1, ads.dates[2] + 1))
        self.assertEqual(ads.during(113, pts=True), [])
        ads.window([[3, 6, 1], [4, 6]], run=0)
        ads.sent(4, tables() + picture(20))
        self.assertTrue(ads.during(107, pts=True))

    def test_cut_in_progress_stays_on_the_previous_clock(self):
        cut = hlscut.Cut("test")
        cut.viewer = mock.Mock()
        cut.viewer.session.cur_key = ("p", "1")
        cut._begin(106, b"")
        cut.viewer.session.cur_key = ("p", "2")
        cut._end(6)
        cut.ads.sent(cut.seq, tables() + picture(106, more=adbreaks.admarks._sei("old", 20)))
        cut._begin(112, b"")
        cut._end(6)
        cut.ads.sent(cut.seq, tables() + picture(112, more=adbreaks.admarks._sei("old", 20)))
        self.assertEqual(len({run for run, _ in cut.ads.windows.values()}), 1)
        cut._break = True
        cut._begin(118, b"")
        cut._end(6)
        cut.ads.sent(cut.seq, tables() + picture(118))
        self.assertTrue(cut.ads.during(107, pts=True))
        self.assertTrue(cut.ads.during(113, pts=True))
        self.assertEqual(cut.ads.during(119, pts=True), [])

    def test_short_extinf_rounding_gap(self):
        ads = adbreaks.Clear()
        ads.window([[1, 6]])
        ads.sent(1, tables() + picture(100, more=adbreaks.admarks._sei("ad", 10)))
        self.assertTrue(ads.during(106.01, pts=True))
        ads.window([[2, 6]])
        ads.sent(2, tables() + picture(107))
        self.assertTrue(ads.during(106.4, pts=True))

    def test_old_playlist_metadata_is_bounded(self):
        ads = adbreaks.Clear()
        ads.window([[i, 6] for i in range(361)])
        self.assertEqual(sorted(ads.windows), list(range(121, 361)))

    def test_by_time_stamps_only_the_segments_on_the_same_clock_count(self):
        clear, ad = adbreaks.Clear(), adbreaks.admarks._sei
        # Another stream from the third on. The mark of the first falls on its clock too.
        for seq, data in enumerate([picture(100, more=ad("old", 9)), picture(106), picture(96), picture(102, more=ad("new", 5)), picture(108)]):
            clear.sent(seq, tables() + data)
        self.assertEqual(clear.during(103, pts=True), [{"start": 102, "end": 107, "by": "source"}])
        clear.sent(5, tables() + picture(400, more=ad("later", 5)))
        self.assertEqual(clear.during(103, pts=True), [{"start": 102, "end": 107, "by": "source"}])
        self.assertEqual(clear.during(401, pts=True), [{"start": 400, "end": 405, "by": "source"}])
        self.assertEqual(clear.during(9000, pts=True), [])
        self.assertEqual(self.ads(stream="hls", date=None, pts="yes"), 400)

    def test_only_the_device_timeline_is_used_when_two_sessions_play(self):
        h = self.app.hub
        for stream in ("ts", "hls"):
            h._sessions = []
            for n in (1, 2):
                device = "tv%d" % n
                session = mock.Mock(closed=False, channel_id=3, hls_last_seen=1, hls_devices={device: adbreaks.time.time()})
                session.share = share.Share(session)
                session.share.viewers.append(mock.Mock(device=device, started_at=1, channel_id=3, dropped=False, cut=None, engine=None))
                data = tables() + picture(n, more=adbreaks.admarks._sei("x", 4))
                date = NOON if stream == "hls" else None
                if stream == "hls":
                    session.share.ads.dates[1] = NOON + n - 2
                    session.share.ads.sent(1, data)
                else:
                    session.share.ads.pictures.feed(data)
                h._sessions.append(session)
            self.assertEqual(h.clear_ads("3", stream, 2, date, "tv2"), [{"start": 2, "end": 6, "by": "source"}])
            self.assertEqual(h.clear_ads("3", stream, 2, date, "unknown"), [])
            self.assertEqual(h.clear_ads("3", stream, 2, date, None), [])
            if stream == "hls":
                session.hls_devices["tv2"] -= h.HLS_IDLE + 1
                self.assertEqual(h.clear_ads("3", stream, 2, date, "tv2"), [])
            if stream == "ts":
                session.share.viewers[0].engine = object()
                self.assertEqual(h.clear_ads("3", stream, 2, date, "tv2"), [])
                session.share.viewers.append(mock.Mock(device="tv2", started_at=2, channel_id=3, dropped=False, cut=None, engine=None))
                self.assertEqual(h.clear_ads("3", stream, 2, date, "tv2"), [{"start": 2, "end": 6, "by": "source"}])

                session.share.viewers[0].started_at = 3
                self.assertEqual(h.clear_ads("3", stream, 2, date, "tv2"), [])

    def test_latest_device_request_selects_between_direct_and_cut_hls(self):
        now = adbreaks.time.time()
        session = mock.Mock(closed=False, channel_id=3, hls_last_seen=now, hls_devices={"tv": now - 1})
        session.share = share.Share(session)
        cut = hlscut.Cut("test")
        cut.seen["tv"] = now
        session.share.viewers.append(mock.Mock(channel_id=3, dropped=False, cut=cut))
        self.app.hub._sessions.append(session)
        cut.ads.window([[1, 5]])
        cut.ads.sent(1, tables() + picture(100, more=adbreaks.admarks._sei("a", 4)))
        self.assertTrue(self.app.hub.clear_ads("3", "hls", 101, None, "tv", pts=True))
        cut.seen["tv"] = now - 2
        self.assertFalse(self.app.hub.clear_ads("3", "hls", 101, None, "tv", pts=True))

    def test_cut_hls_uses_the_playlist_clock(self):
        cut = hlscut.Cut("test")
        session = mock.Mock(closed=False, channel_id=3, hls_last_seen=None)
        session.share = share.Share(session)
        session.share.viewers.append(mock.Mock(channel_id=3, dropped=False, cut=cut))
        self.app.hub._sessions.append(session)
        data = tables() + picture(300, more=adbreaks.admarks._sei("bridge", 4))
        cut.segments.append(hlscut.Segment(1, 6, data, 0))
        cut._made = 1
        self.assertIn("#EXT-X-PROGRAM-DATE-TIME:", cut.playlist("?ads=1", cut.ads.dates_for))
        self.assertEqual(cut.segment(1), data)
        cut.ads.sent(1, data)
        expected = [{"start": 1, "end": 5, "by": "source"}]
        date = cut.ads.dates[1] + 1
        self.assertEqual(self.ads(stream="hls", at=2, date=date), expected)
        other = hlscut.Cut("other")
        session.share.viewers.append(mock.Mock(channel_id=3, dropped=False, cut=other))
        cut.seen["tv"] = adbreaks.time.time()
        self.assertEqual(self.app.hub.clear_ads("3", "hls", 2, date, "tv"), expected)
        cut.seen["tv"] -= hlscut.IDLE + 1
        self.assertEqual(self.app.hub.clear_ads("3", "hls", 2, date, "tv"), [])

    def test_reader_failure_is_logged_once_and_recovers(self):
        reader = adbreaks.Pictures()
        with self.assertLogs("coax.server", "WARNING") as logs:
            with mock.patch.object(adbreaks.Pictures, "_read", side_effect=ValueError):
                reader.feed(bytes(188))
                reader.feed(bytes(188) + tables()[:31])
        self.assertEqual(len(logs.output), 1)
        reader.feed(tables()[31:] + picture(3))
        self.assertEqual(len(reader.events), 1)

    def test_clear_silence_is_open_until_a_plain_keyframe_even_across_wrap(self):
        clear = adbreaks.Clear()
        wrap = adbreaks.admarks.WRAP / adbreaks.admarks.TICKS
        clear.pictures.feed(tables() + picture(wrap - 2, more=adbreaks.admarks._sei("quiet-7", None)))
        self.assertEqual(clear.during(1), [{"start": -2, "end": None, "by": "captions"}])
        self.assertEqual(clear.during(14), [])
        clear.pictures.feed(picture(4))
        self.assertEqual(clear.during(1), [{"start": -2, "end": 4, "by": "captions"}])

    def test_dash_on_player_clock_never_uses_hls_wall_time_or_embedded_pts(self):
        # Peacock's two packaging clocks differ, even for the same SCTE payload and video tfdt.
        start = 45957175.1238
        data = base64.b64encode(splice_insert(49000, 165)).decode()
        cue = {"start": start, "data": data, "duration": 165}
        out = {"start": 45957175.124, "end": 45957340.122, "by": "source", "skip": True}
        stop = {"start": 45957340.121967, "data": base64.b64encode(splice_insert(49165, out=False)).decode()}
        for date in (None, NOON, NOON - 11.02):
            self.assertEqual(self.ads(stream="widevine", at=start + 25, date=date, skip=True,
                                      dash=[cue, stop, cue]), [out])
        self.assertEqual(self.ads(stream="widevine", at=start + 25, date=None, skip=True, dash=[]), [])
        self.assertEqual(self.asked, [])

    def test_invalid_skip_and_unusable_dash_are_ignored(self):
        cue = {"start": 500, "duration": 25, "out": True}
        for stream in ("fairplay", "ts", "hls"):
            self.assertEqual(self.ads(stream=stream, dash=[cue], skip=True), [])
        for bad in (cue, [cue] * 17, [None, {}, dict(cue, start=True), dict(cue, start="500")]):
            self.assertEqual(self.ads(stream="widevine", dash=bad, skip=True), [])
        for bad in (1, "true", {}, None):
            self.assertEqual(self.ads(stream="widevine", dash=[cue], skip=bad),
                             [{"start": 500, "end": 525, "by": "source"}])

    def test_unreadable_nested_dash_cue_does_not_hide_next_cue(self):
        with mock.patch.object(adbreaks, "_dash_splice", side_effect=RecursionError):
            self.assertEqual(self.ads(stream="widevine", dash=[{"start": 499, "data": "<x/>"},
                                                               {"start": 500, "duration": 25, "out": True}]),
                             [{"start": 500, "end": 525, "by": "source"}])

    def test_direct_dash_reports_do_not_establish_shared_history(self):
        history = self.app.ads.history
        feed = ("fc1", "9")
        self.app.ads.sent("phone", 3, {}, CDN, feed=feed, direct_dash=True)
        event = {"start": 0, "duration": 30, "out": True}
        for viewer, uid in (("tablet", 3), ("phone", 4), ("phone", 3)):
            self.app.ads.during(viewer, uid, batch(stream="widevine", lines=[]), None, True, [event])
            self.assertEqual(bool(history.rows), viewer == "phone" and uid == 3)
        self.assertIn((*feed, "player-dash-scte35"), history.rows)
        history.flush()
        self.assertFalse(admarkers.History(self.app.store.data_dir).known(feed))
        self.assertEqual(self.asked, [])

    def test_dash_descriptors_keep_the_outer_break_and_prefer_a_new_start(self):
        def descriptor(kind, seconds=0):
            return f'<SegmentationDescriptor segmentationTypeId="{kind}" segmentationDuration="{seconds * 90000}"/>'

        spot = descriptor(48, 10)
        for descriptors in (spot + descriptor(49), descriptor(49) + spot, spot + descriptor(16)):
            cues = [{"start": 5, "data": "<Signal>" + descriptors + "</Signal>"}]
            self.assertEqual(adbreaks.dash_breaks(cues, 7, True),
                             [{"start": 5, "end": 15, "by": "source", "skip": True}])
        cues = [{"start": 0, "data": descriptor(52, 60)}, {"start": 5, "data": spot},
                {"start": 15, "data": descriptor(49)}, {"start": 55, "data": descriptor(53)}]
        self.assertEqual(adbreaks.dash_breaks(cues, 7, True),
                         [{"start": 0, "end": 55, "by": "source", "skip": True}])

    def test_canceled_dash_break_is_not_a_target_in_either_order(self):
        start = {"start": 100, "data": base64.b64encode(splice_insert(0, 30, ident=7)).decode()}
        cancel = {"start": 101, "data": '<SpliceInsert spliceEventId="7" spliceEventCancelIndicator="true"/>'}
        other = {"start": 200, "data": base64.b64encode(splice_insert(0, 30, ident=8)).decode()}
        for events in ([start, cancel, other], [cancel, other, start]):
            self.assertEqual(adbreaks.dash_breaks(events, 102, True),
                             [{"start": 200, "end": 230, "by": "source", "skip": True}])

    def test_dash_cancellation_and_another_start_can_share_one_signal(self):
        start = '<SegmentationDescriptor segmentationEventId="%s" segmentationTypeId="52"/>'
        cancel = '<SegmentationDescriptor segmentationEventId="7" segmentationEventCancelIndicator="true"/>'
        first = {"start": 100, "duration": 30, "data": start % 7}
        for tags in (cancel + start % 8, start % 8 + cancel):
            second = {"start": 180, "duration": 20, "data": "<Signal>" + tags + "</Signal>"}
            self.assertEqual(adbreaks.dash_breaks([first, second], 101, True),
                             [{"start": 180, "end": 200, "by": "source", "skip": True}])

    def test_dash_xml_and_in_band_require_a_real_break(self):
        data = base64.b64encode(splice_insert(0, 30)).decode()
        for event in ({"data": "<scte:Signal><scte:Binary>%s</scte:Binary></scte:Signal>" % data},
                      {"data": '<SpliceInsert outOfNetworkIndicator="true"><BreakDuration duration="2700000"/></SpliceInsert>'},
                      {"data": '<SegmentationDescriptor segmentationTypeId="48" segmentationDuration="2700000"/>'},
                      {"data": '<SegmentationDescriptor><SegmentationUpid segmentationTypeId="52"/></SegmentationDescriptor>',
                       "duration": 30},
                      {"data": '<SegmentationDescriptor><SegmentationTypeID segmentationType="52"/></SegmentationDescriptor>',
                       "duration": 30},
                      {"out": True, "duration": 30}):
            self.assertEqual(adbreaks.dash_breaks([dict(event, start=1)], 4, True),
                             [{"start": 1, "end": 31, "by": "source", "skip": True}])
        for event in ({"out": True}, {"out": False, "duration": 30}, {"data": data, "duration": 42},
                      {"data": data[:-4]}, {"data": "<Signal>"}, {"data": "<!DOCTYPE foo>"},
                      {"data": '<SegmentationDescriptor segmentationTypeId="16"/>', "duration": 30}):
            self.assertEqual(adbreaks.dash_breaks([dict(event, start=1)], 4, True), [])

    def test_skip_requires_current_timing_even_on_a_known_feed(self):
        self.media = playlist(12, {4: "#EXT-X-CUE-OUT:30"})
        self.drm("/3/fairplay/manifest")
        [ad] = self.ads(at=80, date=NOON + 30, skip=True)
        self.assertEqual(ad, {"start": 70, "end": 100, "by": "source", "skip": True})
        self.app.ads.history.flush()
        history = admarkers.History(self.app.store.data_dir)
        self.assertTrue(history.known(("fc1", "9")))
        self.assertFalse(history.known(("fc2", "9")))
        self.app.ads = adbreaks.Ads(history)
        self.media = playlist(12)
        self.assertEqual(self.ads(date=NOON + 30, skip=True), [])

    def test_skip_never_uses_a_caption_timeout_or_an_open_cue(self):
        self.media = playlist(12, {4: "#EXT-X-CUE-OUT"})
        self.drm("/3/fairplay/manifest")
        [ad] = self.ads(date=NOON + 30, skip=True)
        self.assertIsNone(ad["end"])
        self.assertNotIn("skip", ad)
        for name in ("quiet-7", "cue"):
            clear = adbreaks.Clear()
            clear.pictures.feed(tables() + picture(30, more=adbreaks.admarks._sei(name, None)) + picture(40))
            [ad] = clear.during(31, skip=True)
            self.assertNotIn("skip", ad)

    def test_engine_marker_uses_backup_reference(self):
        self.app.hub._refs["11223344"] = ("other", "line", "9")
        session = mock.Mock(hub=self.app.hub, cur_key=("fc1", "9"))
        with self.assertLogs("coax.server", level="INFO") as logs:
            for _ in range(2):
                hub.Session._watch(session, "[tsloop stream] ad marker ts-scte35 [ref 11223344]")
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Ad marker ts-scte35 on provider other stream 9", logs.output[0])
        self.assertTrue(self.app.ads.history.known(("other", "9")))
        self.assertFalse(self.app.ads.history.known(("fc1", "9")))

    def test_the_sources_own_word_on_the_players_clock(self):
        self.assertEqual(self.ask("GET", "/capabilities", self.token)[1]["ads"], adbreaks.EVERY)
        self.drm("/3/fairplay/manifest")
        with remote():
            [ad] = self.ads()
        self.assertEqual((ad["start"], round(ad["end"]), ad["by"]), (420, 630, "source"))
        self.assertEqual(self.ads(at=0, date=NOON + 100)[0]["start"], -80)
        self.assertEqual(self.asked, [CDN, "https://8.8.8.8/low/v.m3u8?s=1"])      # once for both questions
        self.clock += adbreaks.EVERY
        self.ads()
        self.assertEqual(len(self.asked), 3)
        self.assertEqual(self.ads(date=NOON + 5000), [])
        self.assertNotIn("/client/v1/ads", [r.get("path") for r in audit.read(self.store.data_dir)])

    def test_nothing_is_read_for_what_the_player_did_not_ask_for(self):
        self.assertEqual(self.ads(), [])
        self.drm("/3/fairplay/manifest")
        self.assertEqual((self.ads(date=None), self.ads(stream="ts")), ([], []))
        self.assertEqual(self.asked, [])

    def test_a_dash_manifest_is_not_read_again(self):
        self.media = MPD.decode()
        self.drm("/3/fairplay/manifest")
        for _ in range(3):
            self.assertEqual(self.ads(), [])
            self.clock += adbreaks.EVERY
        self.assertEqual(len(self.asked), 2)
        self.fake.set(FP + ".m3u8", (200, {}, MPD))      # one that coax passes on itself
        self.drm("/3/fairplay/manifest")
        self.assertEqual((self.ads(), len(self.asked)), ([], 2))

    def test_the_captions_tell_when_the_source_does_not_answer(self):
        self.media = renditions.RenditionError("the source answered HTTP 403")
        self.drm("/3/fairplay/manifest")
        with self.assertLogs("coax.server", "INFO") as logs:
            for at in range(0, 60, 5):
                self.assertEqual(self.ads(at=at, lines=[[at, at + 1, "%d THINGS WERE SAID IN THE PROGRAM" % at]]), [])
                self.clock += 5
            for at in range(60, 90, 5):
                said = self.ads(at=at)
                self.clock += 5
        self.assertEqual(said, [])
        self.assertEqual(self.ads(at=90), [{"start": 86, "end": None, "by": "captions"}])
        self.assertEqual(sum("could not look for ads" in line for line in logs.output), 1)

    def test_a_break_without_an_end_does_not_outlast_the_source(self):
        self.media = playlist(10, {4: "#EXT-X-CUE-OUT"})
        self.drm("/3/fairplay/manifest")
        ask = {"at": 30.0, "date": NOON + 30}
        self.assertEqual(self.ads(**ask), [{"start": 20, "end": None, "by": "source"}])
        self.media = renditions.RenditionError("the source answered HTTP 403")
        self.clock += adbreaks.EVERY
        self.assertEqual(len(self.ads(**ask)), 1)       # once can be a hiccup
        self.clock += adbreaks.EVERY
        self.assertEqual(self.ads(**ask), [])
        self.assertEqual(self.asked[-1], CDN)           # the version's address may have run out: from the start again
        self.media = playlist(10, first=100)            # and what was not read may have had the end
        self.clock += adbreaks.EVERY
        self.assertEqual(self.ads(at=530.0, date=NOON + 530), [])

    def test_a_paused_player_keeps_the_break_that_left_the_playlist(self):
        self.media = playlist(20, {4: "#EXT-X-CUE-OUT:60"})
        self.drm("/3/fairplay/manifest")
        ask = {"at": 21.0, "date": NOON + 21}
        self.assertEqual(self.ads(**ask), [{"start": 20, "end": 80, "by": "source"}])
        self.media = playlist(20, first=10)
        self.clock += adbreaks.EVERY
        self.assertEqual(self.ads(**ask)[0]["start"], 20)
        self.media = playlist(20, first=25)
        self.clock += adbreaks.EVERY
        self.assertEqual(self.ads(**ask)[0]["start"], 20)

    def test_a_playlist_that_stands_still_does_not_mute_for_good(self):
        self.media = playlist(10, {4: "#EXT-X-CUE-OUT"})
        self.drm("/3/fairplay/manifest")
        self.assertEqual([len(self.ads(at=float(at), date=NOON + at)) for at in (30, 300, 21 + adbreaks.admarks.MOST)], [1, 1, 0])

    def test_the_sources_word_goes_before_the_silence(self):
        self.media = playlist(60, {20: "#EXT-X-CUE-OUT:60"})
        self.drm("/3/fairplay/manifest")
        said = {}
        for at in range(0, 200, 5):
            said[at] = [ad["by"] for ad in self.ads(at=at, date=NOON + at, lines=[[at, at + 1, "%d THINGS WERE SAID IN THE PROGRAM" % at]] if at < 90 else [])]
            self.clock += 5
        self.assertEqual((said[120], said[155], said[185], said[195]), (["source"], ["source"], ["source"], ["source", "captions"]))

    def test_another_channels_ads_are_not_told(self):
        with mock.patch.object(self.app.drm, "viewer", lambda *_: "one"):
            self.app.ads.sent("one", 4, {}, CDN)
            self.assertEqual((self.ads(), self.asked), ([], []))
            self.app.ads.sent("one", 3, {}, CDN)
            self.assertEqual(self.ads()[0]["by"], "source")

    def test_the_answer_is_the_contracts(self):
        with open(os.path.join(os.path.dirname(__file__), "fixtures", "clientapi", "ads.json")) as handle:
            recorded = json.load(handle)["ads"]
        self.drm("/3/fairplay/manifest")
        self.assertEqual(self.ads()[0], recorded[0])

    def test_captions_are_kept_only_where_an_admin_wants_them(self):
        path = os.path.join(self.store.data_dir, "captions")
        self.assertEqual(self.ads(), [])
        self.assertFalse(os.path.exists(path))
        self.store.update(lambda cfg: cfg["access"].update(collect_captions=True))
        self.assertEqual(self.ads(), [])
        self.assertEqual(len(os.listdir(path)), 1)

    def test_refused(self):
        for bad in ({"date": "noon"}, {"date": NOON * 1000}, {"date": float("nan")}, {"play": "x"}, {"id": "../3"}):
            self.assertEqual(self.ads(**bad), 400, bad)
        self.assertEqual(self.ads(id="99"), 404)
        with remote():
            self.assertEqual(self.ask("POST", "/ads", None, batch())[0], 401)
