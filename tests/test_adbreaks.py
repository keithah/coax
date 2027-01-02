"""Where the ads are in clear and protected plays (POST /client/v1/ads, app/adbreaks.py)."""
import base64
import json
import os
import unittest
from unittest import mock

from app import adbreaks, audit, hlscut, hub, renditions, share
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

    def test_ads_that_follow_at_once_are_one_break(self):
        text = playlist(60, {4: SPLICE % CUES[0], 31: SPLICE % CUES[1], 43: SPLICE % CUES[2]})
        [[start, end]] = self.of(text)
        self.assertEqual((start, round(end)), (20, 230))

    def test_a_break_that_is_still_on(self):
        date = '#EXT-X-DATERANGE:ID="%s",CLASS="com.apple.hls.interstitial",START-DATE="2026-12-29T12:00:22.000Z"%s,X-RESUME-OFFSET=1'
        self.assertEqual(self.of(playlist(6, {4: date % ("a", ",PLANNED-DURATION=60")})), [[22, 82]])
        self.assertEqual(self.of(playlist(6, {4: "#EXT-X-CUE-OUT"})), [[20, None]])

    def test_binary_elapsed_counts_only_remaining_ad_time(self):
        for length, elapsed, spans in ((60, "40", [[0, 20]]), (60, '"40.5"', [[0, 19.5]]),
                                       (60, "60", []), (60, "65", []), (60, "-1", []), (3600, "3590", [])):
            payload = base64.b64encode(splice_insert(None, length)).decode()
            cue = f'#EXT-X-SCTE35:CUE="{payload}",ELAPSED={elapsed}'
            self.assertEqual(self.of(playlist(6, {0: cue})), spans)
            self.assertEqual(adbreaks._playlist_cues([cue]), length == 60)

    def test_short_continuation_after_empty_out_or_playlist_gap(self):
        for out, first in (("0", 1), ("3600", 12)):
            marks = adbreaks.admarks.Marks()
            tag = "#EXT-X-CUE-OUT:" + out
            cont = "#EXT-X-CUE-OUT-CONT:5/30"
            self.assertTrue(adbreaks._playlist_cues([tag, cont]))
            self.of(playlist(1, {0: tag}), marks)
            self.assertEqual(self.of(playlist(6, {first: cont}, first), marks), [[first * 5, first * 5 + 25]])

    def test_playlist_gap_forgets_the_previous_program(self):
        for tag, spans in (("#EXT-X-CUE-OUT-CONT", [[60, None]]), ("#EXT-X-CUE-IN", [])):
            marks = adbreaks.admarks.Marks()
            self.of(playlist(1, {0: "#EXT-X-CUE-OUT:3600"}), marks)
            text = playlist(2, {12: tag}, 12)
            self.assertEqual(self.of(text, marks), spans)
            self.assertTrue(adbreaks._playlist_cues(text.splitlines(), marks.starts_in_program))

    def test_program_continuations_do_not_open_breaks(self):
        for out in ("#EXT-X-CUE-OUT:3600", "#EXT-X-CUE-OUT-CONT:12/3600"):
            tags = {1: out, 2: "#EXT-X-CUE-OUT-CONT", 6: "#EXT-X-CUE-OUT-CONT", 10: "#EXT-X-CUE-IN"}
            text = playlist(12, tags)
            self.assertFalse(adbreaks._playlist_cues(text.splitlines()))
            self.assertEqual(self.of(text), [])
            marks = adbreaks.admarks.Marks()
            self.assertEqual(self.of(playlist(5, tags), marks), [])
            marks = adbreaks.admarks.Marks(marks.keep())
            self.assertEqual(self.of(playlist(6, tags, 5), marks), [])
            self.assertFalse(any(marks.of.values()))
            self.assertEqual(self.of(playlist(4, {11: "#EXT-X-CUE-OUT-CONT:5/15"}, 11), marks), [[55, 65]])
            tags[6] = "#EXT-X-CUE-OUT:10"
            self.assertEqual(self.of(playlist(12, tags)), [[30, 40]])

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

    def bridge(self, date=None):
        path = "/channels/3/bridge?playing=1"
        if date is not None:
            path += "&date=%s" % date
        status, body = self.ask("GET", path, self.token)[:2]
        self.assertEqual(status, 200)
        return body["bridge"]

    def playing_bridge(self, video):
        self.bridge_fc()
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        session = mock.Mock(cur_key=("fc1", "9"), line_id="bridge", extra_slots=[], closed=False, transcoded=False, had_video=True, hls_last_seen=None,
                            no_video=0, screen=None, reserve_empty=False, locking=False, switch_msg=None)
        stream = session.share = share.Share(session)
        stream.viewers.append(mock.Mock(dropped=False, at=0))
        stream._keep(video)
        self.app.hub._sessions.append(session)
        return stream

    def join_bridge(self):
        who = self.app.drm.held()[0][0]
        viewer = self.app.hub.bridge_view("u3", who, "ip", "app", self.app.drm.current(who))
        self.assertIsNotNone(viewer)
        return viewer

    def test_delayed_backup_answer_invalidates_handoff_before_or_during_join(self):
        self.media = playlist(12)
        self.playing_bridge(tables() + picture(50))
        hub, relay = self.app.hub, self.app.drm
        who = relay.held()[0][0]
        play = relay.current(who)

        def answer(sid):
            with mock.patch.object(relay, "viewer", return_value=who):
                self.assertIs(relay.note(play["user"], None, "ip", 3, play["channel"], play["system"],
                                         ("fc1", sid), asked=play["seen"]), play)

        for during in (False, True):
            answer("9")
            self.assertEqual(self.bridge(), "ready")
            if not during:
                answer("10")
            joined = mock.Mock()
            with mock.patch.object(hub, "_join", side_effect=lambda *a, **kw: answer("10") or joined) as join:
                self.assertIsNone(hub.bridge_view("u3", who, "ip", "app", play, relay=relay))
                self.assertEqual(join.called, during)
                self.assertEqual(joined.close.called, during)
            self.assertIs(relay.current(who), play)

    def assert_direct_kept(self):
        relay = self.app.drm
        who = relay.held()[0][0]
        play = relay.current(who)
        reads = len(self.asked)
        self.assertIsNone(self.app.hub.bridge_view("u3", who, "ip", "app", play, relay=relay))
        self.assertIs(relay.current(who), play)
        self.assertEqual(len(self.asked), reads)

    def test_ads_refresh_finds_first_cue_after_ready(self):
        self.media = playlist(12)
        stream = self.playing_bridge(tables() + picture(50))
        self.ads(date=NOON + 30)
        self.clock += 3.9
        stream._keep(picture(54))
        self.assertEqual(self.bridge(), "ready")
        self.clock += 0.2
        self.media = playlist(12, {12: "#EXT-X-CUE-OUT:30"}, first=4)
        self.assertTrue(self.ads(date=NOON + 61))
        self.assert_direct_kept()

    def test_changed_playlist_after_ready_keeps_direct(self):
        self.media = playlist(12)
        self.playing_bridge(tables() + picture(50))
        self.assertEqual(self.bridge(), "ready")
        who = self.app.drm.held()[0][0]
        self.app.ads.sent(who, 3, {}, CDN + "?new", play=self.app.drm.current(who), refresh=True)
        self.assert_direct_kept()

    def test_dash_refresh_finds_first_cue_after_ready(self):
        self.playing_bridge(tables() + picture(50))
        who = self.app.drm.held()[0][0]
        play = self.app.drm.current(who)
        self.app.ads.sent(who, 3, {}, MPD, play=play)
        self.assertEqual(self.bridge(), "ready")
        self.app.ads.sent(who, 3, {}, b'<MPD><EventStream schemeIdUri="urn:scte:scte35:2014:xml"/></MPD>',
                          play=play, refresh=True)
        self.assert_direct_kept()

    def test_break_too_short_by_the_time_the_tune_arrives(self):
        self.media = playlist(15, {4: "#EXT-X-CUE-OUT:30", 10: "#EXT-X-CUE-IN"})
        self.playing_bridge(tables() + picture(701, more=adbreaks.admarks._sei("one", 7)))
        self.assertEqual(self.bridge(NOON + 43.9), "ready")
        self.clock += 0.2
        self.assert_direct_kept()

    def test_newer_denial_supersedes_a_poll_still_checking_the_break(self):
        self.media = playlist(15, {4: "#EXT-X-CUE-OUT:30", 10: "#EXT-X-CUE-IN"})
        self.playing_bridge(tables() + picture(701, more=adbreaks.admarks._sei("one", 20)))
        handoff = self.app.ads.handoff

        def delayed(viewer, channel, date):
            answer = handoff(viewer, channel, date)
            if date == NOON + 30:
                self.assertTrue(answer[0])
                self.assertEqual(self.bridge(NOON + 15), "direct")
            return answer

        with mock.patch.object(self.app.ads, "handoff", side_effect=delayed):
            self.assertEqual(self.bridge(NOON + 30), "direct")
        self.assertFalse(self.app.hub._bridge_plans)

    def test_direct_choice_skips_playlist_until_a_bridge_can_join(self):
        self.media = playlist(15, {4: "#EXT-X-CUE-OUT:30", 10: "#EXT-X-CUE-IN"})
        self.playing_bridge(tables() + picture(705, more=adbreaks.admarks._sei("one", 20)))
        self.asked.clear()
        with mock.patch.object(self.app.hub, "bridge_choice", return_value="direct"):
            self.assertEqual(self.bridge(NOON + 30), "direct")
            self.assertFalse(self.asked)
        self.assertEqual(self.bridge(NOON + 15), "direct")
        self.assertTrue(self.asked)
        self.assertEqual(self.bridge(NOON + 30), "ready")

    def test_handoff_matches_the_displayed_break_on_an_unrelated_video_clock(self):
        self.media = playlist(15, {4: "#EXT-X-CUE-OUT:30", 10: "#EXT-X-CUE-IN"})
        before = tables() + picture(701) + picture(703, more=adbreaks.admarks._sei("one", 22))
        stream = self.playing_bridge(before + picture(705, more=adbreaks.admarks._sei("one", 20)))
        self.assertEqual(self.bridge(NOON + 15), "direct")
        self.assertEqual(self.bridge(), "direct")
        self.assertEqual(self.bridge(NOON + 21), "direct")  # bridge is too far ahead
        self.assertEqual(self.bridge(NOON + 30), "ready")
        who = self.app.drm.held()[0][0]
        viewer = mock.Mock(at=0, dropped=False)
        stream.align(viewer, ("another",))
        self.assertEqual(viewer.at, 0)
        self.assertFalse(stream.align(viewer, who))
        viewer = self.join_bridge()
        self.assertEqual(viewer.at, len(before))
        self.assertEqual(viewer.tables, tables())
        self.assertEqual(self.bridge(NOON + 48), "direct")
        self.clock += 10
        self.media = playlist(15, first=15)
        self.assertEqual(self.bridge(NOON + 80), "direct")  # marker left the playlist

    def test_short_break_retries_until_video_recovers_without_granting_a_tune(self):
        self.media = playlist(15, {4: "#EXT-X-CUE-OUT:30", 10: "#EXT-X-CUE-IN"})
        stream = self.playing_bridge(tables() + picture(701, more=adbreaks.admarks._sei("one", 9)))
        path = "/channels/3/bridge?playing=1&watch_break=1&date="
        session = stream.session
        session.had_video = False
        self.assertEqual(self.bridge(NOON + 40), "direct")
        self.assertEqual(self.ask("GET", path + str(NOON + 40), self.token)[1]["bridge"], "warming")
        session.had_video = True
        session.no_video = share.FRESH
        self.assertEqual(self.ask("GET", path + str(NOON + 41), self.token)[1]["bridge"], "warming")
        self.assertFalse(self.app.hub._bridge_plans)
        session.no_video = 0
        self.assertEqual(self.ask("GET", path + str(NOON + 42), self.token)[1]["bridge"], "ready")

    def watch_break(self, left):
        path = "/channels/3/bridge?playing=1&watch_break=1&date=" + str(NOON + 80 - left)
        return self.ask("GET", path, self.token)[1]["bridge"]

    def test_late_bridge_mark_after_transient_source_failures(self):
        media = playlist(18, {4: "#EXT-X-CUE-OUT:60", 16: "#EXT-X-CUE-IN"})
        self.media = media
        stream = self.playing_bridge(tables() + picture(700))
        mark = adbreaks.admarks._sei("one", None)
        for left in range(50, 9, -1):
            self.clock += 1
            self.media = renditions.RenditionError("unavailable") if left in (38, 14) else media
            if left == 14:
                stream._keep(picture(735.44, more=mark))  # first mark at 14.56 seconds left
            stream._keep(picture(750 - left, more=mark if left <= 14 else b""))
            if left == 10:
                self.assertEqual(self.watch_break(left), "ready")
            else:
                self.assertEqual(self.watch_break(left), "warming", left)
                self.assertFalse(self.app.hub._bridge_plans)
        self.join_bridge()

    def test_denied_retry_requires_advancing_date_and_same_play(self):
        self.media = playlist(18, {4: "#EXT-X-CUE-OUT:60", 16: "#EXT-X-CUE-IN"})
        self.playing_bridge(tables() + picture(700))
        self.assertEqual(self.watch_break(50), "warming")
        self.media = renditions.RenditionError("unavailable")
        self.clock += 4
        self.assertEqual(self.watch_break(50), "direct")
        self.assertEqual(self.watch_break(46), "warming")
        self.assertEqual(self.bridge(NOON + 35), "direct")
        self.assertEqual(self.watch_break(6), "direct")
        self.assertFalse(self.app.hub._bridge_plans)
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        self.assertEqual(self.watch_break(45), "direct")

    def test_unmarked_bridge_retries_are_bounded_and_skip_transcodes(self):
        self.media = playlist(15, {4: "#EXT-X-CUE-OUT:30", 10: "#EXT-X-CUE-IN"})
        stream = self.playing_bridge(tables() + picture(701))
        path = "/channels/3/bridge?playing=1&watch_break=1&date=" + str(NOON + 30)
        stream.session.transcoded = True
        self.assertEqual(self.ask("GET", path, self.token)[1]["bridge"], "direct")
        stream.session.transcoded = False
        for expected in ["warming"] * 10 + ["direct"]:
            self.assertEqual(self.ask("GET", path, self.token)[1]["bridge"], expected)
        self.assertFalse(self.app.hub._bridge_plans)

    def test_advancing_the_picture_resets_only_the_stall_limit(self):
        self.media = playlist(15, {4: "#EXT-X-CUE-OUT:30", 10: "#EXT-X-CUE-IN"})
        self.playing_bridge(tables() + picture(701))
        path = "/channels/3/bridge?playing=1&watch_break=1&date="
        for offset in range(30, 36):
            for _ in range(10):
                self.assertEqual(self.ask("GET", path + str(NOON + offset), self.token)[1]["bridge"], "warming")
        self.assertEqual(self.ask("GET", path + str(NOON + 36), self.token)[1]["bridge"], "direct")
        self.assertFalse(self.app.hub._bridge_plans)

    def test_fast_retry_limits_reset_after_a_gap_or_a_change_of_play_or_feed(self):
        hub = self.app.hub
        viewer = ("tv",)
        play, feed = {}, ("fc", "3")

        def retry(date):
            return hub.bridge_retry(feed, viewer, play, date, hub.begin_bridge_check(viewer))

        def exhaust():
            for date in range(60):
                self.assertTrue(retry(date))
            self.assertFalse(retry(60))

        with mock.patch.object(hub, "_bridges_locked", return_value=[mock.Mock(transcoded=False, share=None)]):
            exhaust()
            self.clock += 9.9
            self.assertFalse(retry(61))
            self.clock += 10
            exhaust()
            play = {}  # same values, new direct play
            exhaust()
            feed = ("fc", "4")
            exhaust()

    def test_buffered_ad_can_cover_an_empty_engine_reserve(self):
        self.media = playlist(15, {4: "#EXT-X-CUE-OUT:30", 10: "#EXT-X-CUE-IN"})
        stream = self.playing_bridge(tables() + picture(701, more=adbreaks.admarks._sei("one", 20)))
        session = stream.session
        self.assertEqual(self.bridge(NOON + 30), "ready")
        pin = self.app.hub._bridge_plans[self.app.drm.held()[0][0]].pin
        session.reserve_empty = True
        self.assertFalse(stream.align(mock.Mock(dropped=False), pin))
        self.assertEqual(self.bridge(NOON + 30), "direct")  # nothing after the match yet
        stream._keep(picture(702, key=False) + picture(703, key=False) + picture(704, key=False))
        self.assertFalse(self.app.hub._takes(session))  # ordinary tunes still wait
        self.assertEqual(self.bridge(NOON + 15), "direct")
        session.no_video = share.FRESH
        self.assertEqual(self.bridge(NOON + 30), "direct")
        session.no_video = 0
        self.assertEqual(self.bridge(NOON + 30), "ready")
        viewer = self.join_bridge()
        self.assertEqual(viewer.at, len(tables()))

    def test_only_continuous_buffered_video_covers_an_empty_reserve(self):
        wrap = adbreaks.admarks.WRAP / adbreaks.admarks.TICKS
        frame = picture(wrap - 1, more=adbreaks.admarks._sei("one", 20))
        reset = bytearray(picture(0))
        reset[5] |= 0x80  # discontinuity indicator
        for tail, ok in [(picture(7), False), (bytes(reset) + picture(1), False),
                         (b"".join(picture(t, key=False) for t in range(13)), True)]:
            stream = share.Share(mock.Mock(reserve_empty=True))
            stream._keep(tables() + frame + tail)
            self.assertEqual(stream.handoff(("tv",), 20), ok)

    def test_reserve_cannot_restore_a_mark_before_a_timestamp_reset(self):
        stream = share.Share(mock.Mock(reserve_empty=False))
        mark = adbreaks.admarks._sei("one", 20)
        stream._keep(tables() + picture(701, more=mark) + picture(0) + picture(1))
        self.assertFalse(stream.handoff(("tv",), 20))
        stream._keep(picture(2, more=mark))
        self.assertTrue(stream.handoff(("tv",), 20))

    def test_a_dropped_viewer_cannot_claim_a_surviving_match(self):
        stream = share.Share(mock.Mock(closed=False, reserve_empty=False))
        stream._keep(picture(49))
        stream._keep(tables() + picture(50, more=adbreaks.admarks._sei("one", 20)))
        self.assertTrue(stream.handoff(("tv",), 20))
        viewer = mock.Mock(dropped=False)
        self.assertTrue(stream.add(viewer))
        with mock.patch.object(share, "MAX_BYTES", stream.end):
            stream._keep(picture(51))
        self.assertTrue(viewer.dropped)
        self.assertFalse(stream.align(viewer, ("tv",)))

    def test_bridge_without_countdowns_joins_inside_a_confirmed_break(self):
        self.media = playlist(15, {4: "#EXT-X-CUE-OUT:30", 10: "#EXT-X-CUE-IN"})
        mark = adbreaks.admarks._sei("one", None)
        stream = self.playing_bridge(tables() + b"".join(picture(i, more=mark) for i in range(4)))
        stream.session.reserve_empty = True
        self.assertEqual(self.bridge(NOON + 30), "direct")  # too little marked video
        path = "/channels/3/bridge?playing=1&watch_break=1&date="
        for offset, expected in ((15, "direct"), (30, "warming"), (44, "direct")):
            self.assertEqual(self.ask("GET", path + str(NOON + offset), self.token)[1]["bridge"], expected)
        stream._keep(picture(4, more=mark) + picture(5, more=mark))
        self.assertEqual(self.bridge(), "direct")
        self.assertEqual(self.bridge(NOON + 15), "direct")
        self.assertEqual(self.bridge(NOON + 30), "ready")
        viewer = self.join_bridge()
        self.assertEqual(viewer.at, len(tables() + picture(0, more=mark)))
        stream._keep(picture(6))  # program resumed on the bridge
        self.assertEqual(self.bridge(NOON + 30), "direct")

    def test_handoff_starts_near_fresh_viewers_and_retries_until_sample(self):
        mark = adbreaks.admarks._sei("one", None)
        stream = share.Share(mock.Mock(closed=False, reserve_empty=True))
        frames = [picture(i, more=mark) for i in range(11)]
        peer, join = [share.Viewer(stream.session, {}, "ip", "app") for _ in range(2)]
        with mock.patch.object(share.time, "monotonic", return_value=10) as now:
            stream._keep(tables() + b"".join(frames))
            self.assertTrue(stream.add(peer))
            stream.bridge_time(viewer=peer, pictures=True, frames=(2.1, dict.fromkeys(range(5), 0)))
            self.assertTrue(stream.handoff(("mac",), 30))
            self.assertTrue(stream.add(join))
            self.assertTrue(stream.align(join, ("mac",)))
            self.assertEqual(join.at, len(tables() + b"".join(frames[:4])))
            self.assertIsNone(stream.bridge_time(viewer=join, pictures=True, frames=None))
            now.return_value = 10.6
            self.assertAlmostEqual(stream.bridge_time(viewer=join), 2.7)
            self.assertAlmostEqual(stream.bridge_time(viewer=join), 2.7)
            self.assertTrue(stream.joining())
            for tick in (10.75, 11):
                now.return_value = tick
                for player, delay in ((peer, 0), (join, 0.075)):
                    ages = {i: tick - (9 + delay + i / 10) for i in range(6)}
                    stream.bridge_time(viewer=player, pictures=True, frames=(tick - 7, ages), catch_up=True)
            self.assertAlmostEqual(stream.bridge_time(viewer=join), 5)
            self.assertFalse(stream.advancing(peer))
            self.assertTrue(stream.advancing(join))
            now.return_value = 20
            self.assertFalse(stream.advancing(join))
            self.assertFalse(stream.joining())

    def test_timed_join_matches_direct_countdown_but_starts_near_peer_after_burst(self):
        mark = adbreaks.admarks._sei
        for case in ("same", "adjacent", "reused", "gap", "reset", "missing", "stale", "conflict", "withdrawn"):
            with self.subTest(case=case), mock.patch.object(share.time, "monotonic", return_value=10) as now:
                stream = share.Share(mock.Mock(closed=False, reserve_empty=True))
                peer, join = [share.Viewer(stream.session, {}, "ip", "app") for _ in range(2)]
                frames = [picture(702.81 + i, more=mark("one", 59.17 - i)) for i in range(13)]
                # A small initial correction must not add to the direct tolerance.
                frames[0] = picture(702.81, more=mark("one", 59.47))
                # The next break starts after the peer but before the only reachable key.
                if case in ("adjacent", "reused"):
                    for i in range(2):
                        frames[i] = picture(702.81 + i, more=mark("old" if case == "adjacent" else "one", 2 - i))
                if case == "gap":
                    frames[4] = picture(706.81)
                if case == "reset":
                    reset = bytearray(frames[4])
                    reset[5] |= 0x80
                    frames[4] = bytes(reset)
                stream._keep(tables() + b"".join(frames))
                self.assertTrue(stream.add(peer))
                stream.bridge_time(viewer=peer, pictures=True, frames=(703.56, dict.fromkeys(range(5), 0)))
                if case == "missing":
                    stream.bridge_time(viewer=peer, pictures=True, frames=None)
                if case == "stale":
                    now.return_value += 3.1
                stream._keep(picture(715.68, key=False))
                # The direct player matches 711.81. Its peer needs 704.81.
                if case not in ("same", "conflict", "withdrawn"):
                    self.assertFalse(stream.handoff(("mac",), 50.17))
                    continue
                self.assertFalse(stream.handoff(("mac",), 30))
                self.assertTrue(stream.handoff(("mac",), 50.17))
                self.assertTrue(stream.add(join))
                if case == "withdrawn":
                    stream.bridge_time(viewer=peer, pictures=True, frames=None)
                stream._keep(picture(715.81, more=mark("one", 48.37 if case == "conflict" else 46.17)))
                self.assertEqual(stream.align(join, ("mac",)), case == "same")
                if case == "same":
                    self.assertAlmostEqual(stream.bridge_time(viewer=join), 703.56)
                    # An unmarked join has no ad peer projection.
                    stream.start_join_clock(join, project=True)
                    self.assertNotAlmostEqual(stream.bridge_time(viewer=join), 703.56)
                    self.assertEqual(join.at, len(tables() + b"".join(frames[:2])))

    def test_ad_join_waits_if_the_last_safe_picture_would_already_be_late(self):
        # The first picture ahead of the timed peer is at 5 s, with 20 s left.
        for end in (None, 25):
            def marked(i):
                return picture(i, more=adbreaks.admarks._sei("one", None if end is None else end - i))

            stream = share.Share(mock.Mock(closed=False, reserve_empty=True))
            peer = share.Viewer(stream.session, {}, "ip", "app")
            with mock.patch.object(share.time, "monotonic", return_value=10):
                stream._keep(tables() + b"".join(marked(i) for i in range(7)))
                self.assertTrue(stream.add(peer))
                position = 2 if end is None else 4
                stream.bridge_time(viewer=peer, pictures=True, frames=(position, dict.fromkeys(range(5), 0)))
                self.assertFalse(stream.handoff(("mac",), 20))
                self.assertNotIn(("mac",), stream._handoffs)
                stream._keep(marked(7))
                self.assertTrue(stream.handoff(("mac",), 20))

    def test_no_reachability_across_a_reset_or_during_a_group_slowdown(self):
        mark = adbreaks.admarks._sei("one", 20)
        stream = share.Share(mock.Mock(closed=False, reserve_empty=False))
        peer = share.Viewer(stream.session, {}, "ip", "app")
        with mock.patch.object(share.time, "monotonic", return_value=10):
            stream._keep(tables() + picture(50, more=mark) + picture(8) + picture(9))
            self.assertTrue(stream.add(peer))
            stream.bridge_time(viewer=peer, pictures=True, frames=(8.5, dict.fromkeys(range(5), 0)))
            self.assertFalse(stream.handoff(("mac",), 20))
            stream._keep(picture(10, more=mark))
            stream._pictures.next_check = 11
            self.assertFalse(stream.handoff(("mac",), 20))
            stream._pictures.next_check = 10
            self.assertTrue(stream.handoff(("mac",), 20))

    def test_long_gops_can_prove_four_seconds_without_a_countdown(self):
        mark = adbreaks.admarks._sei("one", None)
        for gop in (90, 180):
            stream = share.Share(mock.Mock(reserve_empty=True))
            frames = [picture(i * 1001 / 30000, i % gop == 0, mark if i % gop == 0 else b"")
                      for i in range(192)]
            stream._keep(tables() + b"".join(frames))
            self.assertTrue(stream.handoff(("tv",), 20))

    def test_untimed_bridge_marks_cannot_override_conflicts_or_gaps(self):
        mark = adbreaks.admarks._sei("one", None)
        for middle in (picture(3), picture(3, more=adbreaks.admarks._sei("quiet-2", None)),
                       picture(3, more=adbreaks.admarks._sei("one", 50)), b""):
            stream = share.Share(mock.Mock(reserve_empty=False))
            stream._keep(tables() + b"".join(middle if i == 3 else picture(i, more=mark) for i in range(7)))
            self.assertFalse(stream.handoff(("tv",), 20))

    def test_open_or_undated_cue_cannot_prove_enough_time_remains(self):
        self.media = playlist(12, {4: "#EXT-X-CUE-OUT"})
        self.playing_bridge(tables() + picture(50, more=adbreaks.admarks._sei("one", 20)))
        self.assertEqual(self.bridge(NOON + 30), "direct")
        self.clock += 10
        self.media = playlist(12, {4: "#EXT-X-CUE-OUT:30"}).replace("PROGRAM-DATE", "X")
        self.assertEqual(self.bridge(NOON + 30), "direct")

    def test_a_match_expires_before_a_later_tune(self):
        stream = share.Share(mock.Mock(reserve_empty=False))
        stream._keep(tables() + picture(50, more=adbreaks.admarks._sei("one", 20)))
        self.assertTrue(stream.handoff(("tv",), 20))
        self.clock += 6
        viewer = mock.Mock(at=0, dropped=False)
        stream.align(viewer, ("tv",))
        self.assertEqual(viewer.at, 0)

    def test_keep_the_matched_picture_but_never_across_a_feed_change(self):
        session = mock.Mock(cur_key=("fc1", "9"), reserve_empty=False)
        stream = share.Share(session)
        stream._keep(tables() + picture(50, more=adbreaks.admarks._sei("one", 20)))
        self.clock += 11.9
        stream._keep(tables() + b"".join(picture(t, key=False) for t in range(51, 63)))
        self.assertTrue(stream.handoff(("tv",), 20))
        self.clock += .2
        stream._keep(picture(63, key=False))
        viewer = mock.Mock(at=0, dropped=False)
        self.assertTrue(stream.align(viewer, ("tv",)))
        self.assertEqual(viewer.at, len(tables()))
        self.assertTrue(stream.handoff(("tv",), 20))
        session.cur_key = ("fc1", "10")
        self.assertFalse(stream.handoff(("phone",), 20))  # only the old feed has delivered video
        stream._keep(tables() + picture(70))
        self.assertFalse(stream.align(viewer, ("tv",)))
        self.assertTrue(stream.handoff(("tv",), None))
        self.assertTrue(stream.align(viewer, ("tv",)))
        self.assertEqual(viewer.at, stream._feed_start + len(tables()))

    def test_refresh_prunes_expired_devices(self):
        ads = adbreaks.Ads()
        ads.sent("phone", 3, {}, MPD)
        ads.sent("tv", 3, {}, MPD)
        ads._sources["phone"]["at"] -= adbreaks.SOURCE_FOR
        ads.sent("tv", 3, {}, MPD, refresh=True)
        self.assertEqual(set(ads._sources), {"tv"})

    def test_refresh_for_new_play_does_not_inherit_expired_markers(self):
        ads = adbreaks.Ads()
        ads.sent("tv", 3, {}, MPD, play={"source": "same"})
        ads._sources["tv"]["evidence"]["marked"] = True
        ads._sources["tv"]["at"] -= adbreaks.SOURCE_FOR
        restart = {"source": "same"}
        ads.sent("tv", 3, {}, MPD, play=restart, current=lambda _: restart, refresh=True)
        self.assertFalse(ads._sources["tv"]["evidence"]["marked"])

    def test_dash_cues_have_no_shared_clock(self):
        ads = adbreaks.Ads()
        ads.sent("tv", 3, {}, MPD)
        self.assertEqual(ads.handoff("tv", 3, NOON), (True, None))
        self.assertEqual(ads.handoff("tv", 4, NOON), (False, None))
        ads.sent("tv", 3, {}, b'<MPD><EventStream schemeIdUri="urn:scte:scte35:2014:xml"/></MPD>', refresh=True)
        ads.sent("tv", 3, {}, MPD, refresh=True)
        self.assertEqual(ads.handoff("tv", 3, NOON), (False, None))

    def test_refresh_keeps_cue_evidence_but_never_the_break(self):
        ads = adbreaks.Ads()
        self.media = playlist(12, {4: "#EXT-X-CUE-OUT:30"})
        ads.sent("tv", 3, {}, CDN)
        self.assertTrue(ads.handoff("tv", 3, NOON + 30)[0])
        self.clock += 10
        self.media = playlist(12)
        ads.sent("tv", 3, {}, CDN)
        self.assertEqual(ads.handoff("tv", 3, NOON + 30), (False, None))
        ads.sent("tv", 3, {}, MPD)
        self.assertEqual(ads.handoff("tv", 3, NOON), (False, None))
        ads.sent("tv", 4, {}, MPD)
        self.assertEqual(ads.handoff("tv", 4, NOON), (True, None))

    def test_cue_evidence_follows_the_feed_across_warp_restarts(self):
        ads = self.app.ads
        self.bridge_fc()
        with mock.patch("app.server.Handler._warp", return_value={}):
            self.assertEqual(self.drm("/3/fairplay/warp/manifest")[0], 302)
        who = self.app.drm.held()[0][0]
        play = self.app.drm.current(who)
        self.assertTrue(play["warp_token"])
        self.media = playlist(12, {4: "#EXT-X-CUE-OUT:30"})
        allowed, left, consume = ads.prepare_handoff(who, 3, NOON + 30, play)
        self.assertTrue(allowed)
        self.assertEqual(left, 20)
        restart = dict(play, warp_token="new")
        self.assertFalse(ads.prepare_handoff(who, 3, NOON + 30, restart)[0])
        ads.sent(who, 3, {}, MPD, play=restart)
        self.assertFalse(ads.handoff(who, 3, NOON)[0])
        # The relay can update its row after a delayed license response.
        restart["source"] = ("fc1", "10")
        backup = dict(restart, warp_token="backup")
        ads.sent(who, 3, {}, MPD, play=backup)
        ads.sent(who, 3, {}, b'<MPD><EventStream schemeIdUri="urn:scte:scte35:2014:xml"/></MPD>',
                 play=restart, refresh=True)
        self.assertEqual(ads.handoff(who, 3, NOON), (True, None))
        switch = mock.Mock(return_value=True)
        self.assertFalse(consume(switch))
        switch.assert_not_called()

    def test_expired_replacement_ad_marks_the_feed_without_opening_a_break(self):
        tag = ('#EXT-X-DATERANGE:ID="a",CLASS="com.apple.hls.interstitial",'
               'START-DATE="2026-12-29T12:00:00Z",DURATION=10,X-RESUME-OFFSET=')
        for offset, allowed in (("10", False), ("0", True)):
            self.media = playlist(4, {6: tag + offset}, first=6)
            ads = adbreaks.Ads()
            ads.sent("tv", 3, {}, CDN)
            self.assertEqual(ads.handoff("tv", 3, NOON + 35), (allowed, None))

    def test_zero_duration_cue_does_not_mark_a_channel(self):
        for value in ("0", "0.0", 'DURATION="00:00:00"'):
            self.assertFalse(adbreaks._playlist_cues(["#EXT-X-CUE-OUT:" + value]))
        self.assertTrue(adbreaks._playlist_cues(["#EXT-X-CUE-OUT"]))
        for value in ("2500/3600", "ElapsedTime=2500,Duration=3600"):
            self.assertFalse(adbreaks._playlist_cues(["#EXT-X-CUE-OUT-CONT:" + value, "#EXT-X-CUE-IN"]))
        self.assertTrue(adbreaks._playlist_cues(["#EXT-X-CUE-OUT-CONT:12/30"]))
        with mock.patch.object(adbreaks.admarks, "binary_cue", return_value=(True, 1, 3600, None, "out")):
            self.assertFalse(adbreaks._playlist_cues(["#EXT-X-SCTE35:test"]))

    def test_empty_and_program_cues_with_returns_keep_the_normal_join(self):
        self.media = playlist(12, {1: "#EXT-X-CUE-OUT:0", 2: "#EXT-X-CUE-IN",
                                   3: "#EXT-X-CUE-OUT:3600", 4: "#EXT-X-CUE-IN",
                                   5: '#EXT-X-DATERANGE:ID="empty",START-DATE="2026-12-29T12:00:30Z",DURATION=0,SCTE35-OUT=0x01',
                                   6: '#EXT-X-DATERANGE:ID="empty",SCTE35-IN=0x02'})
        self.playing_bridge(tables() + picture(50))
        self.assertEqual(self.bridge(), "ready")
        self.assertTrue(adbreaks._playlist_cues(["#EXT-X-CUE-OUT:0", "#EXT-X-CUE-IN", "#EXT-X-CUE-IN"]))
        self.assertTrue(adbreaks._playlist_cues(["#EXT-X-CUE-OUT:0", "#EXT-X-CUE-OUT:30"]))

    def test_program_date_range_return_after_out_scrolls_away(self):
        ads = adbreaks.Ads()
        ads.sent("tv", 3, {}, CDN)
        tags = {1: '#EXT-X-DATERANGE:ID="p",START-DATE="2026-12-29T12:00:05Z",DURATION=3600,SCTE35-OUT=0x01',
                721: '#EXT-X-DATERANGE:ID="p",SCTE35-IN=0x02',
                726: '#EXT-X-DATERANGE:ID="other",SCTE35-IN=0x03'}
        for first in (0, 400, 720, 721, 725):
            self.clock += 10
            self.media = playlist(5, tags, first)
            self.assertEqual(ads.handoff("tv", 3, NOON + first * 5), (first != 725, None))

    def test_program_return_stays_unmarked_as_playlist_slides(self):
        ads = adbreaks.Ads()
        ads.sent("tv", 3, {}, CDN)
        tags = {1: "#EXT-X-CUE-OUT:3600", 5: "#EXT-X-CUE-OUT-CONT", 9: "#EXT-X-CUE-IN"}
        for first in (0, 3, 6, 8, 9):
            self.clock += 10
            self.media = playlist(5, tags, first)
            self.assertEqual(ads.handoff("tv", 3, NOON + 50), (True, None))
        self.clock += 10
        self.media = playlist(5, {14: "#EXT-X-CUE-IN"}, 12)
        self.assertEqual(ads.handoff("tv", 3, NOON + 70), (False, None))

    def test_continuation_near_the_end_of_a_program_is_not_an_ad(self):
        self.media = playlist(12, {1: "#EXT-X-CUE-OUT-CONT:2500/3600",
                                   2: "#EXT-X-CUE-OUT-CONT:ElapsedTime=2506,Duration=3600",
                                   3: '#EXT-X-DATERANGE:ID="p",START-DATE="2026-12-29T12:00:18Z",PLANNED-DURATION=3600,SCTE35-OUT=0x01',
                                   4: '#EXT-X-DATERANGE:ID="q",START-DATE="2026-12-29T12:00:24Z",END-DATE="2026-12-29T13:00:24Z",SCTE35-OUT=0x01'})
        self.playing_bridge(tables() + picture(50))
        self.assertEqual(self.bridge(), "ready")

    def test_unmarked_channel_keeps_the_normal_join(self):
        self.media = playlist(12)
        self.playing_bridge(tables() + picture(50))
        self.assertEqual(self.bridge(), "ready")

    def test_bridge_marks_alone_cannot_confirm_the_direct_picture(self):
        self.media = playlist(12)
        self.playing_bridge(tables() + picture(50, more=adbreaks.admarks._sei("one", 20)))
        self.assertEqual(self.bridge(NOON + 30), "direct")

    def test_an_unmatched_return_is_not_hidden_by_an_unrelated_non_ad(self):
        self.media = playlist(12, {1: '#EXT-X-DATERANGE:ID="earlier",SCTE35-IN=0x01',
                                   4: '#EXT-X-DATERANGE:ID="other",SCTE35-OUT=0x02'})
        self.playing_bridge(tables() + picture(50))
        with mock.patch.object(adbreaks.admarks, "_is_ad", return_value=False):
            self.assertEqual(self.bridge(), "direct")

    def test_a_matched_non_ad_return_does_not_block_the_join(self):
        self.media = playlist(12, {1: '#EXT-X-DATERANGE:ID="other",SCTE35-OUT=0x02',
                                   4: '#EXT-X-DATERANGE:ID="other",SCTE35-IN=0x01'})
        self.playing_bridge(tables() + picture(50))
        with mock.patch.object(adbreaks.admarks, "_is_ad", return_value=False):
            self.assertEqual(self.bridge(), "ready")

    def test_binary_program_with_plain_continuations_and_return(self):
        out = SPLICE % base64.b64encode(splice_insert(None, 3600)).decode()
        for cont in ("#EXT-X-CUE-OUT-CONT", "#EXT-X-CUE-OUT-CONT:10/0", "#EXT-X-CUE-OUT-CONT:ElapsedTime=10,Duration=0"):
            self.assertTrue(adbreaks._playlist_cues([cont]))
            self.assertFalse(adbreaks._playlist_cues([out, cont, "#EXT-X-CUE-IN"]))
            self.assertTrue(adbreaks._playlist_cues([out, "#EXT-X-CUE-IN", cont]))

    def test_mixed_program_announcements_accept_both_returns_once(self):
        out = SPLICE % base64.b64encode(splice_insert(None, 3600)).decode()
        back = SPLICE % base64.b64encode(splice_insert(None, None, False)).decode()
        plain, end = "#EXT-X-CUE-OUT:3600", "#EXT-X-CUE-IN"
        for starts in ([out, plain], [plain, out]):
            for ends in ([back, end], [end, back]):
                self.assertFalse(adbreaks._playlist_cues(starts + ends))
                self.assertTrue(adbreaks._playlist_cues(starts + ends + [end]))
        self.assertFalse(adbreaks._playlist_cues([plain, back]))
        self.assertTrue(adbreaks._playlist_cues([plain, back, "#EXT-X-CUE-OUT-CONT"]))
        self.assertFalse(adbreaks._playlist_cues([out, end]))
        self.assertTrue(adbreaks._playlist_cues([out, back, end]))

    def test_plain_program_spans_two_binary_programs(self):
        tags = ["#EXT-X-CUE-OUT:7200"]
        for ident in (7, 8):
            tags.append(SPLICE % base64.b64encode(splice_insert(None, 3600, ident=ident)).decode())
            tags.append(SPLICE % base64.b64encode(splice_insert(None, None, False, ident=ident)).decode())
        tags.append("#EXT-X-CUE-IN")
        self.assertFalse(adbreaks._playlist_cues(tags))
        self.assertTrue(adbreaks._playlist_cues(tags + ["#EXT-X-CUE-IN"]))

    def test_second_binary_return_cannot_claim_the_plain_program_out(self):
        out = SPLICE % base64.b64encode(splice_insert(None, 3600)).decode()
        back = SPLICE % base64.b64encode(splice_insert(None, None, False)).decode()
        other = SPLICE % base64.b64encode(splice_insert(None, None, False, ident=8)).decode()
        plain, end = "#EXT-X-CUE-OUT:3600", "#EXT-X-CUE-IN"
        for starts in ([out, plain], [plain, out]):
            self.assertTrue(adbreaks._playlist_cues(starts + [back, other]))
            ads = adbreaks.Ads()
            ads.sent("tv", 3, {}, CDN)
            tags = {1: starts[0], 2: starts[1], 6: back, 9: other, 10: end}
            for first in range(8):
                with self.subTest(starts=starts, first=first):
                    self.clock += 10
                    self.media = playlist(3, tags, first)
                    self.assertEqual(ads.handoff("tv", 3, NOON + 40), (first < 7, None))

    def test_sliding_program_returns_keep_the_plain_out_until_its_in(self):
        out = SPLICE % base64.b64encode(splice_insert(None, 3600)).decode()
        back = SPLICE % base64.b64encode(splice_insert(None, None, False)).decode()
        plain, end = "#EXT-X-CUE-OUT:3600", "#EXT-X-CUE-IN"
        for starts, returns in (([out], [back]), ([out], [end]), ([plain], [end]), ([plain], [back]),
                                ([out, plain], [back, end]), ([plain, out], [end, back])):
            ads = adbreaks.Ads()
            ads.sent("tv", 3, {}, CDN)
            tags = dict(enumerate(starts, 1))
            tags.update({6 + 3 * i: tag for i, tag in enumerate(returns)})
            stray = 7 + 3 * (len(returns) - 1)
            tags[stray] = end
            for first in range(stray - 1):
                with self.subTest(starts=starts, returns=returns, first=first):
                    self.clock += 10
                    self.media = playlist(3, tags, first)
                    self.assertEqual(ads.handoff("tv", 3, NOON + 40), (first < stray - 2, None))

    def test_binary_program_return_matches_only_its_own_splice(self):
        out = SPLICE % base64.b64encode(splice_insert(None, 3600)).decode()
        back = SPLICE % base64.b64encode(splice_insert(None, None, False)).decode()
        other = SPLICE % base64.b64encode(splice_insert(None, None, False, ident=8)).decode()
        programs = {}
        self.assertFalse(adbreaks._playlist_cues([out, back], programs=programs))
        self.assertFalse(adbreaks._playlist_cues([back], programs=programs))
        self.assertTrue(adbreaks._playlist_cues([back, other], programs=programs))

    def test_a_binary_return_is_evidence_even_after_the_start_scrolled_out(self):
        back = base64.b64encode(splice_insert(None, None, False)).decode()
        self.media = playlist(12, {1: SPLICE % back})
        self.playing_bridge(tables() + picture(50))
        self.assertEqual(self.bridge(), "direct")

    def test_prepared_handoff_rechecks_relayed_mpd_cues_on_refresh(self):
        marked = b'<MPD><EventStream schemeIdUri="urn:scte:35"/></MPD>'
        for manifest, allowed in ((b"<MPD/>", True), (marked, False), (CDN, False),
                                  ("<MPD/>".encode("utf-16"), True), (marked.decode().encode("utf-16"), False)):
            with self.subTest(manifest=manifest):
                ads = adbreaks.Ads()
                play = {"source": ("fc", "3")}
                ads.sent("tv", 3, {}, MPD, play=play)
                ready, _, consume = ads.prepare_handoff("tv", 3, None, play)
                self.assertTrue(ready)
                ads.sent("tv", 3, {}, manifest, play=play, refresh=True)
                switch = mock.Mock(return_value=True)
                self.assertEqual(consume(switch), allowed)
                self.assertEqual(switch.called, allowed)

    def test_redirected_dash_to_relayed_mpd_invalidates_prepared_handoff(self):
        ads = adbreaks.Ads()
        play = {"source": ("fc", "3")}
        ads.sent("tv", 3, {}, CDN, play=play)
        with mock.patch.object(renditions, "read", return_value=(200, MPD, CDN, None)):
            ready, _, consume = ads.prepare_handoff("tv", 3, None, play)
        self.assertTrue(ready)
        ads.sent("tv", 3, {}, MPD, play=play, refresh=True)
        self.assertFalse(consume(lambda: True))

    def test_relayed_mpd_keeps_a_cue_from_an_in_flight_url_read(self):
        ads = adbreaks.Ads()
        ads.sent("tv", 3, {}, CDN)

        def read(*args, **kwargs):
            ads.sent("tv", 3, {}, MPD, refresh=True)
            return 200, b'<MPD><EventStream schemeIdUri="urn:scte:35"/></MPD>', CDN, None

        with mock.patch.object(renditions, "read", side_effect=read):
            self.assertEqual(ads.handoff("tv", 3, None), (False, None))
        self.assertEqual(ads.handoff("tv", 3, None), (False, None))

    def test_pending_dash_cue_survives_redirect_changes_for_one_play(self):
        for redirect in (CDN, CDN + "?new"):
            with self.subTest(redirect=redirect):
                ads = adbreaks.Ads()
                play = {"source": ("fc", "3")}
                ads.sent("tv", 3, {}, CDN, play=play)

                def read(*args, **kwargs):
                    ads.sent("tv", 3, {}, MPD, play=play, refresh=True)
                    self.assertFalse(ads.handoff("tv", 3, None)[0])
                    ads.sent("tv", 3, {}, redirect, play=play, refresh=True)
                    with mock.patch.object(renditions, "read", return_value=(200, MPD, redirect, None)):
                        self.assertFalse(ads.prepare_handoff("tv", 3, None, play)[0])
                    return 200, b'<MPD><EventStream schemeIdUri="urn:scte:35"/></MPD>', CDN, None

                with mock.patch.object(renditions, "read", side_effect=read):
                    self.assertFalse(ads.handoff("tv", 3, None)[0])
                self.assertFalse(ads.handoff("tv", 3, None)[0])
                ads.sent("tv", 3, {}, MPD, play=play, refresh=True)
                self.assertFalse(ads.handoff("tv", 3, None)[0])

    def test_pending_dash_cue_does_not_follow_a_new_play(self):
        ads = adbreaks.Ads()
        play = {"source": ("fc", "3")}
        ads.sent("tv", 3, {}, CDN, play=play)

        def read(*args, **kwargs):
            ads.sent("tv", 3, {}, MPD, play=dict(play))
            self.assertTrue(ads.handoff("tv", 3, None)[0])
            return 200, b'<MPD><EventStream schemeIdUri="urn:scte:35"/></MPD>', CDN, None

        with mock.patch.object(renditions, "read", side_effect=read):
            self.assertFalse(ads.handoff("tv", 3, None)[0])
        self.assertTrue(ads.handoff("tv", 3, None)[0])

    def test_prefixed_dash_root_and_event_stream_after_redirect(self):
        root = '<é:MPD xmlns:é="urn:mpeg:dash:schema:mpd:2011">'
        self.media = root + '<é:Period/></é:MPD>'
        self.playing_bridge(tables() + picture(50))
        self.assertEqual(self.bridge(), "ready")
        self.clock += adbreaks.EVERY
        self.media = root + '<é:EventStream schemeIdUri="urn:scte:35"/></é:MPD>'
        self.assertEqual(self.bridge(), "direct")

    def test_redirected_dash_can_gain_cues(self):
        self.media = ('<MPD xmlns:scte35="urn:scte:scte35:2014:xml">'
                      '<Accessibility schemeIdUri="urn:scte:dash:cc:cea-608:2015"/></MPD>')
        self.playing_bridge(tables() + picture(50))
        self.assertEqual(self.bridge(), "ready")
        self.clock += adbreaks.EVERY
        self.media = '<MPD><EventStream schemeIdUri="urn:scte:scte35:2014:xml"/></MPD>'
        self.assertEqual(self.bridge(), "direct")

    def test_only_a_current_break_with_six_seconds_left_can_move(self):
        self.media = playlist(12, {4: "#EXT-X-CUE-OUT:30"})
        self.playing_bridge(tables() + picture(50, more=adbreaks.admarks._sei("one", 6)))
        self.assertEqual(self.bridge(NOON + 44), "ready")
        self.assertEqual(self.bridge(NOON + 45), "direct")
        self.clock += 10
        self.media = renditions.RenditionError("unavailable")
        self.assertEqual(self.bridge(NOON + 44), "direct")
        self.assertEqual(self.ask("GET", "/channels/3/bridge?playing=1&date=bad", self.token)[0], 400)

    def test_dated_source_break_without_video_marks(self):
        self.media = playlist(12, {4: "#EXT-X-CUE-OUT:30"})
        self.playing_bridge(tables() + picture(50))
        self.assertEqual(self.bridge(NOON + 10), "direct")
        self.assertEqual(self.bridge(NOON + 30), "direct")
        self.assertEqual(self.bridge(NOON + 55), "direct")
        self.clock += 10
        self.media = renditions.RenditionError("unavailable")
        self.assertEqual(self.bridge(NOON + 30), "direct")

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
