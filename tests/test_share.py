"""Several viewers on one playing stream (app/share.py and the hub's side of it): one engine, one line."""

import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from app import hub as hubmod
from app import config as configmod
from app import channels_dvr, server, share, viewers
from tests.fixtures.hub.support import EngineCommand, Reader, channel, config, fake_stream_url, provider, wait_for


class ConcurrentJoinTests(unittest.TestCase):
    def test_arrival_requires_continuous_video_and_tables_from_this_feed(self):
        from tests.test_adbreaks import picture, tables

        video = b"".join(picture(i) for i in range(4))
        for data in (video, tables() + picture(0) + picture(3), tables() + picture(0) + picture(1)):
            stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
            stream._keep(tables() + video)
            self.assertTrue(stream.handoff(("xr",), None, arrival=True))
            stream.session.cur_key = ("fc", "9")
            stream._keep(data)
            self.assertFalse(stream.align(share.Viewer(stream.session, {}, "xr", "app"), ("xr",)))
            self.assertFalse(stream.handoff(("xr",), None, arrival=True))

    def test_video_discontinuity_between_pictures_requires_new_buffer(self):
        from tests.test_adbreaks import picture, tables

        def replacement(kind, pid):
            pmt = bytearray(tables()[188:])
            section = 6 + pmt[4]
            pmt[section + 5] += 2  # next version
            pmt[section + 12] = kind
            pmt[section + 14] = pid
            pmt[-4:] = share.adbreaks.admarks.aslots._crc(pmt[section:-4]).to_bytes(4, "big")
            return bytes(pmt)

        discontinuity = picture(0)[:1] + b"\x01\x00\x20\xb7\x80" + b"\xff" * 182
        for event in (discontinuity, replacement(0x24, 0), replacement(0x1B, 2)):
            with self.subTest(event=event[:6]):
                stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
                stream._keep(tables() + b"".join(picture(i) for i in range(4)))
                self.assertTrue(stream.handoff(("xr",), None, arrival=True))
                stream._keep(event)
                self.assertFalse(stream.align(share.Viewer(stream.session, {}, "xr", "app"), ("xr",)))
                self.assertFalse(stream.handoff(("xr",), None, arrival=True))
                stream._keep(tables() + picture(4))
                self.assertFalse(stream.handoff(("xr",), None, arrival=True))
                stream._keep(picture(5) + picture(6))
                self.assertTrue(stream.handoff(("xr",), None, arrival=True))

    def test_arrival_remembers_announced_break_after_history_expires(self):
        from tests.test_adbreaks import picture, tables

        video = tables() + b"".join(picture(i) for i in range(4))
        for tail in (False, True):
            for name in ("one", "quiet-1", None):
                with self.subTest(tail=tail, name=name):
                    stream = share.Share(mock.Mock(cur_key=("fc", "8"), reserve_empty=False))
                    stream._pictures.next_check = time.monotonic() + 5
                    extra = picture(4, more=share.adbreaks.admarks._sei(name, None) if name else b"")
                    stream._keep(video if tail else video + extra)
                    self.assertTrue(stream.handoff(("xr",), None, arrival=True))
                    if tail:
                        stream._keep(extra)
                    self.assertTrue(stream.align(mock.Mock(dropped=False), ("xr",)))
                    with mock.patch.object(share.time, "monotonic", return_value=time.monotonic() + share.HISTORY + 6):
                        stream._keep(video)
                        self.assertEqual(len(stream.chunks), 1)
                        self.assertEqual(stream.handoff(("direct",), None), name != "one")
                        stream.session.cur_key = ("fc", "9")
                        stream._keep(video)
                        self.assertTrue(stream.handoff(("direct",), None))

    def test_break_poll_remembers_only_source_marks_after_history_rolls(self):
        from tests.test_adbreaks import picture, tables

        for name, left in (("one", 20), ("two", None), ("quiet-1", None)):
            with self.subTest(name=name):
                stream = share.Share(mock.Mock(cur_key=("fc", "8"), reserve_empty=False))
                marked = picture(50, more=share.adbreaks.admarks._sei(name, left))
                stream._keep(tables() + marked[:30])
                stream.breaks(50)
                self.assertFalse(stream._marked)
                stream._keep(marked[30:] + picture(0))
                self.assertTrue(stream.breaks(50))
                with mock.patch.object(share.time, "monotonic", return_value=time.monotonic() + share.HISTORY + 6):
                    stream._keep(tables() + picture(1))
                    self.assertEqual(len(stream.chunks), 1)
                    self.assertEqual(stream.handoff(("direct",), None), name == "quiet-1")

    def test_break_poll_archives_old_marks_and_discards_partial_packet_on_switch(self):
        from tests.test_adbreaks import picture, tables

        for poll in (False, True):
            with self.subTest(poll=poll):
                stream = share.Share(mock.Mock(cur_key=("fc", "8"), reserve_empty=False))
                mark = share.adbreaks.admarks._sei("old", 20)
                tail = picture(51, more=mark)
                stream._keep(tables() + picture(50, more=mark) + tail[:30])
                if poll:
                    self.assertTrue(stream.breaks(50))
                stream.session.cur_key = ("fc", "9")
                stream._keep(tail[30:40])
                self.assertTrue(stream.breaks(50))
                stream._keep(tail[40:] + tables() + picture(0))
                self.assertFalse(stream.breaks(0))
                self.assertFalse(stream._marked)
                self.assertTrue(stream.handoff(("direct",), None))
                stream._keep(picture(1, more=mark))
                self.assertTrue(stream.breaks(1))
                self.assertTrue(stream._marked)

    def test_first_mark_before_alignment_revokes_unmarked_direct_join(self):
        from tests.test_adbreaks import picture, tables

        for second_request in (False, True):
            with self.subTest(second_request=second_request):
                stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=False))
                marked = picture(4, more=share.adbreaks.admarks._sei("one", 20))
                stream._keep(tables() + b"".join(picture(i) for i in range(4)) + marked[:30])
                self.assertTrue(stream.handoff(("direct",), None))
                self.assertTrue(stream.handoff(("arrival",), None, arrival=True))
                stream._keep(marked[30:])
                if second_request:
                    self.assertTrue(stream.handoff(("tv",), 20))
                    self.assertTrue(stream._marked)
                self.assertFalse(stream.align(mock.Mock(dropped=False), ("direct",)))
                self.assertTrue(stream._marked)
                self.assertTrue(stream.align(mock.Mock(dropped=False), ("arrival",)))
                if second_request:
                    self.assertTrue(stream.align(mock.Mock(dropped=False), ("tv",)))
                stream.session.cur_key = ("fc", "9")
                stream._keep(tables() + picture(0))
                self.assertTrue(stream.handoff(("direct",), None))

    @staticmethod
    def split_mark(name):
        from tests.test_adbreaks import picture

        marks = share.adbreaks.admarks
        packet = picture(1, key=False, more=marks._sei(name, 19))
        cut = packet.index(marks.UUID) + 7
        rest = packet[cut:]
        first = packet[:4] + bytes([packet[4] + len(rest)]) + packet[5:6] + b"\xff" * len(rest) + packet[6:cut]
        second = b"\x47\x01\x00\x31" + bytes([183 - len(rest), 0]) + b"\xff" * (182 - len(rest)) + rest
        return first, second

    def test_break_poll_remembers_source_before_retained_tables(self):
        from tests.test_adbreaks import picture, tables

        for name in ("one", "quiet-1"):
            for stage in ("first", "gap", "switch"):
                with self.subTest(name=name, stage=stage):
                    stream = share.Share(mock.Mock(cur_key=("fc", "8"), reserve_empty=False))
                    now = time.monotonic()
                    with mock.patch.object(share.time, "monotonic", return_value=now - share.HISTORY - 1):
                        stream._keep(tables() + picture(0))
                        if stage == "gap":
                            stream.breaks(0)
                        stream._keep(tables())
                    first, second = self.split_mark(name)
                    stream._keep(first + second[:30])
                    self.assertFalse(stream.breaks(1))
                    self.assertFalse(stream._marked)
                    if stage == "switch":
                        stream.session.cur_key = ("fc", "9")
                    stream._keep(second[30:] + tables() + picture(2))
                    self.assertFalse(stream.breaks(1))  # veto only, no dated event
                    with mock.patch.object(share.time, "monotonic", return_value=now + share.HISTORY + 6):
                        stream._keep(tables() + picture(3))
                        self.assertEqual(len(stream.chunks), 1)
                        self.assertEqual(stream.handoff(("direct",), None), name == "quiet-1" or stage == "switch")

    def test_mark_before_first_retained_tables_only_rules_out_unmarked_switch(self):
        from tests.test_adbreaks import picture, tables

        for name in ("one", "quiet-1"):
            for stage in ("whole", "split", "align"):
                with self.subTest(name=name, stage=stage):
                    stream = share.Share(mock.Mock(cur_key=("fc", "8"), reserve_empty=False))
                    now = time.monotonic()
                    with mock.patch.object(share.time, "monotonic", return_value=now - share.HISTORY - 1):
                        stream._keep(tables())
                        stream.breaks(1)
                    first, second = self.split_mark(name)
                    if stage == "whole":
                        first, second = picture(1, more=share.adbreaks.admarks._sei(name, 19)), b""
                    stream._keep(first)
                    self.assertEqual(len(stream.chunks), 1)
                    if stage == "align":
                        self.assertTrue(stream.handoff(("direct",), None))
                    stream._keep(second + tables() + picture(2))
                    if stage == "align":
                        accepted = stream.align(mock.Mock(dropped=False), ("direct",))
                    else:
                        accepted = stream.handoff(("direct",), None)
                    self.assertEqual(accepted, name == "quiet-1")
                    self.assertEqual(stream._marked, name == "one")
                    self.assertFalse(stream.handoff(("timed",), 19))
                    self.assertTrue(stream.breaks(1))
                    stream.session.cur_key = ("fc", "9")
                    stream._keep(tables() + picture(0))
                    self.assertTrue(stream.handoff(("new",), None))

    def test_split_sei_at_handoff_and_during_alignment(self):
        from tests.test_adbreaks import picture, tables

        marks = share.adbreaks.admarks

        for left, name, valid in ((None, "one", False), (20, "two", False), (20, "one", True)):
            for stage in ("handoff", "align", "unfinished"):
                with self.subTest(left=left, name=name, stage=stage):
                    stream = share.Share(mock.Mock(reserve_empty=False))
                    first, second = self.split_mark(name)
                    stream._keep(tables() + picture(0, more=marks._sei("one", left) if left else b""))
                    if stage != "align":
                        stream._keep(first)
                    self.assertTrue(stream.handoff(("direct",), left))
                    if stage == "align":
                        stream._keep(first)
                    scan = share._JoinScan.scan

                    def append(reader, data, arrival):
                        yield from scan(reader, data, arrival)
                        if stage == "align" and data == first:
                            stream._keep(second)

                    if stage == "handoff":
                        stream._keep(second)
                    with mock.patch.object(share._JoinScan, "scan", append):
                        accepted = stream.align(mock.Mock(dropped=False), ("direct",))
                    self.assertEqual(accepted, valid and stage != "unfinished")
                    if left is None and stage != "unfinished":
                        self.assertTrue(stream._marked)

    def test_unmarked_direct_join_does_not_require_h264_pictures(self):
        from tests.test_adbreaks import picture, tables

        data = bytearray(tables())
        section = 188 + 6 + data[188 + 4]
        data[section + 12] = 0x24  # HEVC
        data[-4:] = share.adbreaks.admarks.aslots._crc(data[section:-4]).to_bytes(4, "big")
        stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=False))
        stream._keep(bytes(data) + picture(0))
        self.assertTrue(stream.handoff(("direct",), None))
        stream._keep(picture(1))
        self.assertTrue(stream.align(mock.Mock(dropped=False), ("direct",)))

    def test_alignment_rechecks_appended_video_on_the_same_feed(self):
        from tests.test_adbreaks import picture, tables

        for start, next_pts, splice, accepted in ((50, 0, True, False), (50, 55, True, False),
                                                  (50, 0, False, False), (50, 55, False, True),
                                                  (int(share.quality.WR) - 4, int(share.quality.WR) + 1, False, True)):
            with self.subTest(start=start, next_pts=next_pts, splice=splice):
                stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
                xr = share.Viewer(stream.session, {}, "xr", "app")
                packet = bytearray(picture(next_pts))
                if splice:
                    packet[5] |= 0x80
                stream._keep(tables() + b"".join(picture(start + i) for i in range(5)) + bytes(packet[:30]))
                self.assertTrue(stream.handoff(("xr",), None, arrival=True))
                stream._keep(bytes(packet[30:]) + picture(next_pts + 1))
                stream.add(xr)
                self.assertEqual(stream.align(xr, ("xr",)), accepted)
                if accepted:
                    self.assertIsNotNone(stream.bridge_time(viewer=xr))

    def test_arrival_needs_fresh_video_at_selection_and_alignment(self):
        from tests.test_adbreaks import picture, tables

        for complete in (False, True):
            stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
            xr = share.Viewer(stream.session, {}, "xr", "app")
            with mock.patch.object(share.time, "monotonic", return_value=10) as now:
                stream._keep(tables() + b"".join(picture(i) for i in range(5)))
                self.assertTrue(stream.handoff(("xr",), None, arrival=True))
                if complete:
                    stream._keep(picture(5)[:30])
                now.return_value += share.FRESH + .1
                if complete:
                    stream._keep(picture(5)[30:])
                stream._keep(tables())
                self.assertEqual(stream.handoff(("tv",), None, arrival=True), complete)
                self.assertEqual(stream.align(xr, ("xr",)), complete)

    def test_ad_match_expires_on_reset_or_break_change_with_or_without_reserve(self):
        from tests.test_adbreaks import picture, tables

        mark = share.adbreaks.admarks._sei
        for buffered in (False, True):
            end = 52 if buffered else 50
            initial = tables() + picture(50, more=mark("one", 20))
            initial += b"".join(picture(i, key=False) for i in range(51, end + 1))
            for tail, valid in ((picture(0, key=False), False), (picture(end + 1), False),
                                (picture(end + 1, more=mark("two", 10)), False),
                                (picture(end + 1, more=mark("quiet-1", None)), False),
                                (picture(end + 1, key=False), True)):
                with self.subTest(buffered=buffered, tail=tail[-48:]):
                    stream = share.Share(mock.Mock(reserve_empty=buffered))
                    stream._keep(initial + tail[:30])
                    self.assertTrue(stream.handoff(("xr",), 20))
                    stream._keep(tail[30:])
                    self.assertEqual(stream.align(mock.Mock(dropped=False), ("xr",)), valid)
                    self.assertEqual(stream.handoff(("tv",), 20), valid)

    def test_peer_correction_after_selection_only_blocks_dated_direct_alignment(self):
        from tests.test_adbreaks import picture, tables

        for left in (None, 20):
            with self.subTest(left=left):
                stream = share.Share(mock.Mock(closed=False, reserve_empty=False))
                sei = share.adbreaks.admarks._sei
                stream._keep(tables() + b"".join(
                    picture(i, more=sei("one", left - i) if left else b"") for i in range(4)))
                self.assertTrue(stream.handoff(("direct",), left))
                self.assertTrue(stream.handoff(("arrival",), None, arrival=True))
                stream._pictures.next_check = time.monotonic() + 5
                self.assertEqual(stream.align(mock.Mock(dropped=False), ("direct",)), left is None)
                self.assertTrue(stream.align(mock.Mock(dropped=False), ("arrival",)))

    def test_direct_waits_for_marked_picture_within_startup_lead(self):
        from tests.test_adbreaks import picture, tables

        mark = share.adbreaks.admarks._sei
        for start in (20, int(share.quality.WR) + 1):
            for timed in (False, True):
                with self.subTest(start=start, timed=timed):
                    stream = share.Share(mock.Mock(closed=False, reserve_empty=True))
                    stream._keep(tables() + b"".join(
                        picture(start + i, more=mark("one", 20 - i if timed else None)) for i in range(3 if timed else 5)))
                    with mock.patch.object(stream._pictures, "playing") as peer:
                        for lead, valid in ((9.48, False), (1.91, False), (1.90, True), (1, True), (.85, True), (.84, False)):
                            peer.return_value = (start - lead) % share.quality.WR
                            self.assertEqual(stream.handoff(("direct",), 20), valid, lead)

    def test_direct_retries_between_one_second_keyframes(self):
        from tests.test_adbreaks import picture, tables

        mark = share.adbreaks.admarks._sei
        for start in (20, int(share.quality.WR) - 1):
            for timed in (False, True):
                with self.subTest(start=start, timed=timed):
                    stream = share.Share(mock.Mock(closed=False, reserve_empty=True))
                    frames = [picture(start + i, more=mark("one", 20 - i if timed else None)) for i in range(10)]
                    stream._keep(tables() + b"".join(frames))
                    with mock.patch.object(stream._pictures, "playing") as peer:
                        # Adjacent leads start at .98 and 1.98 seconds and drift only 5 ms per retry.
                        for retry in range(5):
                            elapsed = retry * 1.005
                            peer.return_value = (start - .98 + elapsed) % share.quality.WR
                            self.assertTrue(stream.handoff(("direct",), 20 - elapsed))
                            self.assertEqual(stream._handoffs[("direct",)][1], len(tables()) + sum(map(len, frames[:retry])))

    def test_direct_countdown_has_one_tolerance_across_wrap(self):
        from tests.test_adbreaks import picture, tables

        mark = share.adbreaks.admarks._sei
        start = int(share.quality.WR)
        for remaining, valid in ((15, False), (16, False), (17, True), (18, True)):
            with self.subTest(remaining=remaining):
                stream = share.Share(mock.Mock(closed=False, reserve_empty=False))
                stream._keep(tables() + picture(start, more=mark("one", 18)))
                self.assertTrue(stream.handoff(("direct",), 20))
                stream._keep(picture(start + 1, more=mark("one", remaining)))
                self.assertEqual(stream.align(mock.Mock(dropped=False), ("direct",)), valid)
                self.assertEqual(stream.handoff(("tv",), 20), valid)

    def test_latest_countdown_expires_even_with_untimed_marks(self):
        from tests.test_adbreaks import picture, tables

        mark = share.adbreaks.admarks._sei
        initial = tables() + picture(0, more=mark("one", 8))
        initial += b"".join(picture(i, key=False) for i in range(1, 4))
        for remaining, end, valid in ((2, 6, False), (6, 8, True), (6, 10, False)):
            for untimed in (False, True):
                with self.subTest(remaining=remaining, end=end, untimed=untimed):
                    stream = share.Share(mock.Mock(closed=False, reserve_empty=False))
                    stream._keep(initial)
                    self.assertTrue(stream.handoff(("direct",), 8))
                    tail = picture(4, more=mark("one", remaining))
                    tail += b"".join(picture(i, more=mark("one", None)) if untimed else picture(i, key=False)
                                     for i in range(5, end + 1))
                    stream._keep(tail)
                    self.assertEqual(stream.align(mock.Mock(dropped=False), ("direct",)), valid)
                    self.assertEqual(stream.handoff(("tv",), 8), valid)

    def test_correction_keeps_another_valid_picture(self):
        from tests.test_adbreaks import picture, tables

        mark = share.adbreaks.admarks._sei
        stream = share.Share(mock.Mock(closed=False, reserve_empty=False))
        first = tables() + picture(0, more=mark("one", 21))
        stream._keep(first + picture(1, more=mark("one", 22)))
        self.assertTrue(stream.handoff(("direct",), 20))
        viewer = share.Viewer(stream.session, {}, "direct", "app")
        self.assertTrue(stream.align(viewer, ("direct",)))
        self.assertEqual(viewer.at, len(first))

    def test_same_break_id_with_changed_countdown_across_wrap(self):
        from tests.test_adbreaks import picture, tables

        mark = share.adbreaks.admarks._sei
        start = int(share.quality.WR) - 3
        for timed in (False, True):
            initial = tables() + b"".join(
                picture(start + i, more=mark("one", 20 - i if timed else None)) for i in range(5))
            for remaining, valid in ((50, False), (5, False), (16, True)):
                with self.subTest(timed=timed, remaining=remaining):
                    stream = share.Share(mock.Mock(closed=False, reserve_empty=True))
                    stream._keep(initial)
                    self.assertTrue(stream.handoff(("direct",), 20))
                    self.assertTrue(stream.handoff(("arrival",), None, arrival=True))
                    stream._keep(picture(start + 5, more=mark("one", remaining)))
                    viewer = share.Viewer(stream.session, {}, "direct", "app")
                    self.assertIsNone(viewer.aligned_end)
                    self.assertEqual(stream.align(viewer, ("direct",)), valid)
                    self.assertEqual(viewer.aligned_end, stream.end if valid else None)
                    self.assertTrue(stream.align(mock.Mock(dropped=False), ("arrival",)))
                    if timed or not valid:
                        self.assertEqual(stream.handoff(("tv",), 20), valid)

    def test_unbuffered_ad_match_requires_fresh_video(self):
        from tests.test_adbreaks import picture, tables

        stream = share.Share(mock.Mock(reserve_empty=False))
        with mock.patch.object(share.time, "monotonic", return_value=10) as now:
            stream._keep(tables() + picture(50, more=share.adbreaks.admarks._sei("one", 20)))
            self.assertTrue(stream.handoff(("xr",), 20))
            now.return_value += share.FRESH + .1
            stream._keep(tables())
            self.assertFalse(stream.handoff(("tv",), 20))
            self.assertFalse(stream.align(mock.Mock(dropped=False), ("xr",)))

    def test_empty_reserve_ad_switch_rechecks_video_age_and_depth(self):
        from tests.test_adbreaks import picture, tables

        for burst in (False, True):
            stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
            xr = share.Viewer(stream.session, {}, "xr", "app")
            with mock.patch.object(share.time, "monotonic", return_value=10) as now:
                left = int(share.HISTORY) + 1
                mark = share.adbreaks.admarks._sei("one", left)
                stream._keep(tables() + picture(0, more=mark) + picture(1, key=False) + picture(2, key=False))
                self.assertTrue(stream.handoff(("xr",), left))
                if burst:
                    stream._keep(b"".join(picture(i, key=False) for i in range(3, left + 1)))
                else:
                    now.return_value += share.FRESH + .1
                    stream._keep(tables())
                self.assertFalse(stream.handoff(("tv",), left))
                self.assertFalse(stream.align(xr, ("xr",)))

    def test_arrival_tail_burst_can_age_out_pinned_picture_across_wrap(self):
        from tests.test_adbreaks import picture, tables

        for extra in (0, 1):
            start = int(share.quality.WR) - 6
            stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
            xr = share.Viewer(stream.session, {}, "xr", "app")
            stream._keep(tables() + b"".join(picture(start + i) for i in range(5)))
            self.assertTrue(stream.handoff(("xr",), None, arrival=True))
            stream._keep(b"".join(picture(start + i) for i in range(5, int(share.HISTORY) + extra + 1)))
            self.assertEqual(stream.align(xr, ("xr",)), extra == 0)

    def test_arrival_clock_rejects_a_reset_or_expired_video_after_alignment(self):
        from tests.test_adbreaks import picture, tables

        for edge in (1, 63):
            stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
            xr = share.Viewer(stream.session, {}, "xr", "app")
            stream._keep(tables() + b"".join(picture(i) for i in range(50, 55)))
            self.assertTrue(stream.handoff(("xr",), None, arrival=True))
            stream.add(xr)
            self.assertTrue(stream.align(xr, ("xr",)))
            stream._keep(picture(edge))
            self.assertIsNone(stream.bridge_time(viewer=xr))
            self.assertIsNone(stream._sync)

    def test_plain_clock_outlives_arrival_keyframe(self):
        from tests.test_adbreaks import picture, tables

        stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
        xr = share.Viewer(stream.session, {}, "xr", "app")
        with mock.patch.object(share.time, "monotonic", return_value=10) as now:
            stream._keep(tables() + b"".join(picture(i) for i in range(50, 55)))
            self.assertTrue(stream.handoff(("xr",), None, arrival=True))
            stream.add(xr)
            self.assertTrue(stream.align(xr, ("xr",)))
            stream._pictures.can_adjust[xr] = True
            now.return_value = stream._pictures.joiners[xr]
            stream._keep(picture(64))
            self.assertEqual(stream.bridge_time(viewer=xr), 64 - share.START - 1)
            self.assertFalse(xr.join_clock)
            self.assertIsNone(xr.join_start)
            self.assertNotIn(xr, stream._pictures.joiners)
            self.assertNotIn(xr, stream._pictures.can_adjust)

    def test_arrival_allows_decoder_startup_with_fresh_peer(self):
        from tests.test_adbreaks import picture, tables

        for start in (0, int(share.quality.WR) - 5):
            stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
            tv = share.Viewer(stream.session, {}, "tv", "app")
            with mock.patch.object(share.time, "monotonic", return_value=10) as now:
                stream._keep(tables() + b"".join(picture(start + i) for i in range(11)))
                stream.add(tv)
                stream.bridge_time(viewer=tv, pictures=True, frames=(start + 2, dict.fromkeys(range(5), 0)))
                for age, expected in ((0, 3), (.9, 4), (1.1, 5), (3.1, 7)):
                    now.return_value = 10 + age
                    if age > share.FRESH:
                        stream._keep(picture(start + 11))
                    self.assertTrue(stream.handoff(("xr",), None, arrival=True))
                    self.assertEqual(stream._handoffs[("xr",)][1], len(tables()) + expected * len(picture(0)))

    def test_arrival_holds_only_the_selected_lead_during_xr_startup(self):
        from tests.test_adbreaks import picture, tables

        for start in (54, int(share.quality.WR) - 6):
            for offset, delays in ((5.13348, (.784,)), (5.172, (.818, .910))):
                stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
                tv, xr = (share.Viewer(stream.session, {}, name, "app") for name in ("tv", "xr"))
                with mock.patch.object(share.time, "monotonic", return_value=10) as now:
                    stream._keep(tables() + b"".join(picture(start + i) for i in range(11)))
                    stream.add(tv)
                    peer = (start + offset) % share.quality.WR
                    stream.bridge_time(viewer=tv, pictures=True, frames=(peer, dict.fromkeys(range(5), 0)))
                    self.assertTrue(stream.handoff(("xr",), None, arrival=True))
                    stream.add(xr)
                    self.assertTrue(stream.align(xr, ("xr",)))
                    self.assertAlmostEqual(xr.join_start, (start + 7) % share.quality.WR)
                    self.assertAlmostEqual(stream.bridge_time(viewer=xr), peer)
                    for delay in delays:
                        now.return_value = 10 + delay
                        sync = stream.bridge_time(viewer=xr)
                        self.assertAlmostEqual(sync, (peer + delay) % share.quality.WR)
                        # iOS needs 170 ms to hold and allows 120 ms for resume.
                        lead = (xr.join_start - sync) % share.quality.WR
                        self.assertGreater(lead - .120, .170)
                        self.assertLessEqual(lead, 1.90)
                    with mock.patch.object(stream._pictures, "playing", return_value=None):
                        self.assertIsNone(stream.bridge_time(viewer=xr))
                    with mock.patch.object(stream._pictures, "playing", return_value=peer - .1):
                        self.assertIsNone(stream.bridge_time(viewer=xr))

    def test_arrival_rejects_excessive_lead_even_across_wrap(self):
        from tests.test_adbreaks import picture, tables

        for start in (0, int(share.quality.WR) - 5):
            stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
            tv, xr = (share.Viewer(stream.session, {}, name, "app") for name in ("tv", "xr"))
            with mock.patch.object(share.time, "monotonic", return_value=10):
                data = bytearray(tables())
                for i in range(11):
                    packet = bytearray(picture(start + i))
                    if i != 8:
                        packet[5] &= ~0x40
                    data.extend(packet)
                stream._keep(bytes(data))
                stream.add(tv)
                ages = dict.fromkeys(range(5), 0)
                stream.bridge_time(viewer=tv, pictures=True, frames=(start + 2, ages))
                self.assertFalse(stream.handoff(("xr",), None, arrival=True))
                stream.session.reserve_empty = False
                self.assertFalse(stream.handoff(("xr",), None, arrival=True, peer_only=True))
                stream.add(xr)
                stream.place(xr)
                stream.start_join_clock(xr)
                self.assertNotEqual(stream.bridge_time(viewer=xr), start + 2)

    def test_arrival_rechecks_peer_after_placement(self):
        from tests.test_adbreaks import picture, tables

        for start in (0, int(share.quality.WR) - 5):
            stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
            tv, xr = (share.Viewer(stream.session, {}, name, "app") for name in ("tv", "xr"))
            with mock.patch.object(share.time, "monotonic", return_value=10):
                stream._keep(tables() + b"".join(picture(start + i) for i in range(11)))
                stream.add(tv)
                with mock.patch.object(stream._pictures, "playing", return_value=start + 4) as peer:
                    self.assertTrue(stream.handoff(("xr",), None, arrival=True))
                    stream.add(xr)
                    self.assertTrue(stream.align(xr, ("xr",)))
                    peer.return_value = (start + 7) % share.quality.WR
                    self.assertAlmostEqual(stream.bridge_time(viewer=xr), peer.return_value)
                    peer.return_value = start + 2
                    self.assertNotEqual(stream.bridge_time(viewer=xr), peer.return_value)

    def test_short_arrival_rejects_unavailable_fallback_until_frames_arrive(self):
        from tests.test_adbreaks import picture, tables

        for start in (0, int(share.quality.WR) - 5):
            for peer in (None, start + 8):
                stream = share.Share(mock.Mock(cur_key=("fc", "8"), closed=False, reserve_empty=True))
                xr = share.Viewer(stream.session, {}, "xr", "app")
                with mock.patch.object(share.time, "monotonic", return_value=10), \
                        mock.patch.object(stream._pictures, "playing", return_value=peer) as playing:
                    stream._keep(tables() + b"".join(picture(start + i) for i in range(11)))
                    self.assertTrue(stream.handoff(("xr",), None, arrival=True))
                    stream.add(xr)
                    self.assertTrue(stream.align(xr, ("xr",)))
                    if peer is not None:
                        playing.return_value = start + 5
                    self.assertIsNone(stream.bridge_time(viewer=xr))
                    self.assertIsNone(stream._sync)
                    frames = ((start + 8) % share.quality.WR, dict.fromkeys(range(5), 0))
                    self.assertIsNotNone(stream.bridge_time(viewer=xr, pictures=True, frames=frames))
                    self.assertFalse(xr.join_clock)

    def test_rejoin_only_for_a_single_live_passthrough_reporting_late_pictures(self):
        session = mock.Mock(closed=False)
        stream = session.share = share.Share(session)
        hub = mock.Mock(_lock=threading.Lock(), _sessions=[session])
        tv, duplicate = [share.Viewer(session, {"id": 1}, "tv", "app") for _ in range(2)]
        tv.bridge_viewer = duplicate.bridge_viewer = ("tv",)
        stream.add(tv)

        def rejoin(lag=30, count=5, pictures=True):
            frames = ((10 - lag) % share.quality.WR, dict.fromkeys(range(count), 0)) if count else None
            reply = {}
            pts, *_ = hubmod.Hub.bridge_time(hub, 1, ("tv",), 10 - lag, pictures, frames, reply=reply)
            if reply:
                self.assertIsNone(pts)
                self.assertIs(reply["rejoin"], True)
            return bool(reply)

        with mock.patch.object(share.time, "monotonic", return_value=10) as now, \
                mock.patch.object(share.quality, "last_time", return_value=10):
            stream._keep(bytes(188))
            self.assertTrue(rejoin())
            self.assertTrue(rejoin(300))
            for lag in (-1, 0, share.HISTORY, 301):
                self.assertFalse(rejoin(lag))
            self.assertFalse(rejoin(count=4))
            self.assertFalse(rejoin(count=0))
            self.assertFalse(rejoin(count=0, pictures=False))
            stream.add(duplicate)
            self.assertFalse(rejoin())
            stream.remove(duplicate)
            tv.engine = object()
            self.assertFalse(rejoin())
            tv.engine = None
            now.return_value += share.FRESH + 1
            self.assertFalse(rejoin())
            stream.remove(tv)
            self.assertFalse(rejoin())

    def test_late_report_defers_even_pending_direct_handoff_but_allows_arrivals(self):
        from tests.test_adbreaks import adbreaks, picture, tables

        for release in ("recovery", "disconnect", "expiry"):
            stream = share.Share(mock.Mock(closed=False, reserve_empty=True))
            tv, mac, xr = [share.Viewer(stream.session, {}, name, "app") for name in ("tv", "mac", "xr")]
            mark = adbreaks.admarks._sei("one", None)
            ages = dict.fromkeys(range(5), 0)
            with mock.patch.object(share.time, "monotonic", return_value=10) as now:
                stream._keep(tables() + b"".join(picture(i, more=mark) for i in range(40, 51)))
                stream.add(tv)
                self.assertTrue(stream.handoff(("mac",), 30))
                stream.bridge_time(viewer=tv, pictures=True, frames=(20, ages))
                self.assertFalse(stream.align(mac, ("mac",)))
                self.assertTrue(stream.handoff(("xr",), None, arrival=True))
                stream.add(xr)
                self.assertTrue(stream.align(xr, ("xr",)))
                now.return_value += 10
                stream._keep(picture(51, more=mark))
                self.assertFalse(stream.handoff(("mac",), 30))
                if release == "recovery":
                    stream.bridge_time(viewer=tv, pictures=True, frames=(45, ages))
                elif release == "disconnect":
                    stream.remove(tv)
                else:
                    now.return_value += 6
                    stream._keep(tables() + b"".join(picture(i, more=mark) for i in range(52, 59)))
                self.assertTrue(stream.handoff(("mac",), 30), release)

    def test_group_countdown_projects_each_clock_at_its_own_poll(self):
        stream = share.Share(mock.Mock(closed=False, reserve_empty=True))
        players = [share.Viewer(stream.session, {}, k, "app") for k in ("tv", "xr", "mac")]
        with mock.patch.object(share.time, "monotonic", return_value=10) as now, \
                mock.patch.object(share.quality, "last_time", return_value=102):
            stream._keep(bytes(188))
            for player in players:
                stream.add(player)
            for tick in (10, 10.25, 10.5, 10.75):
                for i, player in enumerate(players):
                    at = now.return_value = tick + i * .005
                    delay = (.01111, .07604, 0)[i]
                    ages = {k: at - (9 + delay + k / 10) for k in range(6)}
                    pts, joining, advance, remaining = stream.bridge_reply(
                        player, None, True, (90 + at, ages), False, .040 if i == 2 else .145)
                    if at < 10.26:
                        self.assertIsNone(remaining)
                        continue
                    self.assertTrue(joining)
                    self.assertFalse(advance)
                    self.assertAlmostEqual(pts, 90 + at - (.20993, .145, .22104)[i])
                    start = 10.68 + (.6611, 1.3104, 0)[i]
                    if at < start:
                        self.assertAlmostEqual(at + remaining, start)
                    else:
                        self.assertIsNone(remaining)

            clock = stream._pictures
            player = players[0]
            clock.pending = (at, {player: .04})
            clock.joiners[player] = 20
            player.join_clock = True
            player.join_start = 95
            clock.advancing.add(player)
            pts, joining, advance, remaining = stream.bridge_reply(
                player, None, True, (99, ages), True, .145, reset=True)
            self.assertEqual((pts, advance, remaining), (99, False, None))
            self.assertEqual(clock.samples[player][1], 99)
            self.assertFalse(player.join_clock)
            self.assertIsNone(player.join_start)
            self.assertNotIn(player, clock.advancing)
            self.assertTrue(joining)
            self.assertEqual(clock.joiners[player], 20)
            now.return_value = 19.99
            self.assertTrue(stream.joining())
            now.return_value = 20
            self.assertFalse(stream.joining())
            self.assertIsNone(clock.pending)
            self.assertEqual(set(clock.targets), set(players[1:]))

    def test_concurrent_joins_adjust_only_the_late_player_in_either_order(self):
        from tests.test_adbreaks import adbreaks, picture, tables

        for order in (("late", "near"), ("near", "late")):
            stream = share.Share(mock.Mock(closed=False, reserve_empty=True))
            mark = adbreaks.admarks._sei("one", None)
            players = {k: share.Viewer(stream.session, {}, k, "app") for k in ("stable", *order)}
            with mock.patch.object(share.time, "monotonic", return_value=10) as now:
                stream._keep(tables() + b"".join(picture(i, more=mark) for i in range(11)))
                stream.add(players["stable"])
                stream.bridge_time(viewer=players["stable"], pictures=True, frames=(2.1, dict.fromkeys(range(5), 0)))
                for k in order:
                    self.assertTrue(stream.handoff((k,), 30))
                for k in order:
                    stream.add(players[k])
                    self.assertTrue(stream.align(players[k], (k,)))
                    self.assertAlmostEqual(stream.bridge_time(viewer=players[k]), 2.1)
                # A lost response must not consume the peer clock.
                now.return_value = 10.2
                self.assertAlmostEqual(stream.bridge_time(viewer=players["late"]), 2.3)
                for tick in (10.75, 11):
                    now.return_value = tick
                    for name, delay in (("stable", 0), ("late", 0.075), ("near", 0.01)):
                        ages = {i: tick - (9 + delay + i / 10) for i in range(6)}
                        stream.bridge_time(viewer=players[name], pictures=True, frames=(tick - 7, ages), catch_up=True)
                self.assertEqual(set(stream._pictures.targets), {players["late"]})
                self.assertTrue(stream.advancing(players["late"]))
                self.assertAlmostEqual(stream.bridge_time(viewer=players["late"], pictures=True), 4.070)

    def test_lost_catch_up_buffer_releases_join_and_rechecks_peers(self):
        from tests.test_adbreaks import adbreaks, picture, tables

        stream = share.Share(mock.Mock(closed=False, reserve_empty=True))
        mark = adbreaks.admarks._sei("one", None)
        tv, mac = [share.Viewer(stream.session, {}, k, "app") for k in ("tv", "mac")]
        with mock.patch.object(share.time, "monotonic", return_value=10) as now:
            stream._keep(tables() + b"".join(picture(i, more=mark) for i in range(11)))
            stream.add(tv)
            stream.add(mac)
            stream._pictures.joiners[mac] = 20

            def report(player, tick, buffered=False):
                now.return_value = tick
                delay = 0.048 if player is mac else 0
                ages = {i: tick - (9 + delay + i / 10) for i in range(6)}
                return stream.bridge_time(viewer=player, pictures=True, frames=(tick - 7, ages), catch_up=buffered)

            for tick in (10, 10.25):
                report(tv, tick)
                report(mac, tick, True)
            self.assertAlmostEqual(stream.bridge_time(viewer=mac, pictures=True), 3.298)
            self.assertTrue(stream.advancing(mac))
            self.assertEqual(report(mac, 10.5), 3.5)
            self.assertFalse(stream.advancing(mac))
            self.assertEqual(report(tv, 10.5), 3.5)
            self.assertEqual(report(mac, 10.75), 3.75)
            self.assertAlmostEqual(report(tv, 10.75), 3.702)


class SharedCase(unittest.TestCase):
    def setUp(self):
        mock.patch.object(hubmod, "RESTART_DELAY", 0.05).start()
        mock.patch.object(share, "START", 0.2).start()
        self.addCleanup(mock.patch.stopall)

    def hub(self, providers, channels, *flags, transcode="1080p60", recorded=False):
        self.cfg = config(providers, channels, transcode=transcode)
        self.eng = EngineCommand(*flags)
        h = hubmod.Hub(lambda: self.cfg, stream_url=fake_stream_url, engine_command=self.eng)
        h._recorded = lambda cfg, ch, ip: recorded
        self.addCleanup(h.shutdown)
        return h

    def play(self, h, n, limit=None, delay=0.0):
        """A viewer of channel n that is reading, past its first bytes."""
        v, full = h.view("uuid-%d" % n, "10.0.0.%d" % n, "app")
        if v is None:
            return v, full
        v.limit_by((n, ()), lambda *a: limit)
        r = Reader(v, delay)
        r.start()
        self.assertTrue(wait_for(lambda: r.bytes > 188 * 200))
        return v, r

    def used(self, h):
        return sum(l["used"] for l in h.line_status())


class AsSentTests(SharedCase):
    """An app that decodes MPEG-2 plays the antenna as it is sent; nobody else may be put on that."""

    def start(self, h, as_sent):
        v, _full = h.view("uuid-1", "ip", "app", as_sent=as_sent)
        v.limit_by((1, ()), lambda *a: None)
        r = Reader(v)
        r.start()
        self.assertTrue(wait_for(lambda: r.bytes > 188 * 200))
        return v.session

    def test_who_shares_it(self):
        antenna = dict(provider("p5", 0, fmt="ts"), type="hdhomerun", server="http://tuner")
        for prov, first, second, transcode, same in (
                (antenna, True, True, "off", True), (antenna, True, False, "off", False), (antenna, False, True, "off", True),
                (antenna, True, False, "1080p60", True), (provider("p5", 0), True, False, "off", True)):
            with self.subTest(prov=prov.get("type"), first=first, second=second, transcode=transcode):
                h = self.hub([prov], [channel(1, [("p5", "5.1")])], transcode=transcode)
                self.assertIs(self.start(h, first) is self.start(h, second), same)
                h.shutdown()


class MessageTests(SharedCase):
    """The message on screen, when the stream has several viewers."""

    def shown(self, h, retune):
        """A session with two viewers and its message up."""
        v, r = self.play(h, 1)
        other, o = self.play(h, 1)
        s = v.session
        self.assertIs(other.session, s)
        s.screen, s.retune = mock.Mock(fd=os.open(os.devnull, os.O_RDONLY), read=lambda: b""), retune
        return s, r, o

    def test_tuning_again_gets_the_line_the_other_viewer_still_holds(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a"), ("p1", "b")]), channel(2, [("p1", "b")])])
        s, first, second = self.shown(h, True)
        self.assertIsNone(h.view("uuid-2", "ip", "app")[0])        # another channel's tune ends nothing
        self.assertFalse(s.closed)
        first.stop()
        self.assertTrue(first.finished.wait(5))
        self.assertFalse(s.closed)
        again, _full = h.view("uuid-1", "ip", "app")
        self.assertIsNotNone(again)
        self.assertTrue(s.closed)
        self.assertTrue(second.finished.wait(5))
        self.assertEqual(self.used(h), 1)
        again.close()

    def test_a_message_that_does_not_say_to_tune_again_stays(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])])
        s, _first, _second = self.shown(h, False)
        self.assertTrue(s.had_video)
        self.assertIsNone(h.view("uuid-1", "ip", "app")[0])
        self.assertFalse(s.closed)

    def test_a_limited_viewers_own_engine_shows_none_and_looks_for_no_format(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])], transcode="off")
        v, _full = h.view("uuid-1", "ip", "app")
        v.limit_by((1, ()), lambda *a: (720, 0))
        v.engine.no_video, v.engine.stuck_at, v.engine.stuck_on = 60.0, time.monotonic(), v.engine.cur_key
        self.assertFalse(v.engine._screen_due())
        with mock.patch.object(hubmod.subprocess, "Popen") as popen, mock.patch.object(v.engine, "_pump_stderr"):
            v.engine._spawn()
        self.assertFalse({"COAX_ADAPT", "COAX_NO_AV1"} & set(popen.call_args[1]["env"]))
        v.engine.proc = None
        v.close()


class JoinTests(SharedCase):
    @mock.patch("app.providers.fastchannels.bridged", return_value={"9": "https://bridge.example/9.m3u8"})
    def test_ready_bridge_allows_decoder_startup_with_peer(self, _bridged):
        from tests.test_adbreaks import picture, tables

        p = dict(provider("fc", 3), type="fastchannels")
        ch = channel(1, [("fc", "9")])
        h = self.hub([p], [ch])
        session = mock.Mock(cur_key=("fc", "9"), line_id="bridge", extra_slots=[], closed=False, had_video=True, reserve_empty=False,
                            hls_last_seen=None, no_video=0, screen=None, locking=False, switch_msg=None)
        stream = session.share = share.Share(session)
        tv = share.Viewer(session, ch, "tv", "app")
        stream.add(tv)

        with mock.patch.object(h, "_sessions", [session]), mock.patch.object(share, "START", 4), \
                mock.patch.object(share.time, "monotonic") as now:
            for i in range(11):
                now.return_value = i
                stream._keep(tables() + picture(i))
            for who, expected in ((("mac",), 5), (("xr",), 3)):
                if expected == 3:
                    stream.bridge_time(viewer=tv, pictures=True, frames=(2, dict.fromkeys(range(5), 0)))
                check = h.begin_bridge_check(who)
                self.assertEqual(h.bridge_choice(ch, p, ch["streams"][0], set(), who, check=check), "ready")
                now.return_value = 10.1
                joined = h.bridge_view(ch["uuid"], who, "ip", "app")
                self.assertEqual(joined.at, expected * len(tables() + picture(0)) + len(tables()))

    def test_ready_join_rechecks_reserve_after_picture_scan(self):
        from tests.test_adbreaks import picture, tables

        ch = channel(1, [("fc", "9")])
        h = self.hub([provider("fc", 3)], [ch])
        session = mock.Mock(hub=h, channel_id=ch["id"], cur_key=("fc", "9"), line_id="bridge", extra_slots=[], closed=False,
                            had_video=True, reserve_empty=False,
                            hls_last_seen=None, no_video=0, screen=None, locking=False, switch_msg=None)
        stream = session.share = share.Share(session)
        tv = share.Viewer(session, ch, "tv", "app")
        stream.add(tv)
        stream._keep(tables() + picture(0))
        marks = share.adbreaks.admarks.Marks
        pictures = marks.pictures

        def drain(reader, *args, **kwargs):
            session.reserve_empty = True
            return pictures(reader, *args, **kwargs)

        with mock.patch.object(h, "_sessions", [session]), mock.patch.object(marks, "pictures", drain), \
                mock.patch.object(stream, "place") as place:
            self.assertIsNone(h._join((session, session.cur_key), ch, "ip", "app", arrival=True))
            self.assertTrue(session.reserve_empty)
            place.assert_not_called()
            self.assertEqual(stream.viewers, [tv])

    @mock.patch("app.providers.fastchannels.bridged", return_value={"9": "https://bridge.example/9.m3u8"})
    def test_new_bridge_viewer_uses_buffered_video_and_peer_clock(self, _bridged):
        from tests.test_adbreaks import picture, tables

        p = dict(provider("fc", 3), type="fastchannels")
        ch = channel(1, [("fc", "9")])
        h = self.hub([p], [ch])
        session = mock.Mock(cur_key=("fc", "9"), line_id="bridge", extra_slots=[], closed=False, had_video=True, reserve_empty=True,
                            hls_last_seen=None, no_video=0, screen=None, locking=False, switch_msg=None)
        stream = session.share = share.Share(session)
        tv = share.Viewer(session, ch, "tv", "app")
        stream.add(tv)

        def choose(who, check=None):
            return h.bridge_choice(ch, p, ch["streams"][0], {("direct",)}, who,
                                   playing=check is not None, check=check or h.begin_bridge_check(who))

        with mock.patch.object(h, "_sessions", [session]), mock.patch.object(share, "START", 4), \
                mock.patch.object(share.time, "monotonic", return_value=10) as now:
            stream._keep(tables() + picture(0) + picture(1))
            self.assertEqual(choose(("xr",)), "warming")
            stream._keep(b"".join(picture(i) for i in range(2, 11)))
            check = h.begin_bridge_check(("direct",))
            self.assertEqual(choose(("direct",), check), "ready")
            self.assertFalse(h.bridge_handoff(1, session.cur_key, ("direct",), None, check=check))
            self.assertIsNone(h.bridge_view(ch["uuid"], ("direct",), "ip", "app"))
            stream.bridge_time(viewer=tv, pictures=True, frames=(6.5, dict.fromkeys(range(5), 0)))
            for empty, who in ((True, ("xr",)), (False, ("mac",))):
                session.reserve_empty = empty
                self.assertEqual(choose(who), "ready")
                now.return_value += .1
                joined = h.bridge_view(ch["uuid"], who, "ip", "app")
                self.assertIn(joined, stream._pictures.joiners)
                self.assertAlmostEqual(stream.bridge_time(viewer=joined), 6.5 + now.return_value - 10)
                if empty:
                    self.assertEqual(joined.tables, tables())
                    self.assertEqual(joined.at, len(tables()) + 8 * len(picture(0)))


    @mock.patch("app.providers.fastchannels.bridged", return_value={"9": "https://bridge.example/9.m3u8"})
    def test_bridge_joins_the_chosen_feed_even_with_a_tuner_and_recording(self, _bridged):
        p = dict(provider("fc", 3), type="fastchannels")
        p["lines"][0].update(id="bridge", server="https://bridge.example")
        ch = channel(1, [("fc", "9"), ("tuner", "8")])
        h = self.hub([p, dict(provider("tuner", 1), type="hdhomerun")], [ch], recorded=True)
        ref = ch["streams"][0]
        audience = {("one",), ("two",)}

        def play(who):
            v = h.bridge_view(ch["uuid"], who, "127.0.0.1", "player")
            self.assertEqual(v.session.cur_key, ("fc", "9"))
            v.limit_by((who, ()), lambda *a: None)
            reader = Reader(v)
            self.addCleanup(reader.stop)
            reader.start()
            self.assertTrue(wait_for(lambda: reader.bytes > 188 * 200))
            return v.session

        self.assertEqual(h.bridge_choice(ch, p, ref, audience, ("three",), check=h.begin_bridge_check(("three",))), "start")
        session = play(("three",))
        self.assertEqual(h._open(ch, [(ref, p)], "ip", "app", bridge_only=True), (None, False))
        for who in audience:
            check = h.begin_bridge_check(who)
            self.assertEqual(h.bridge_choice(ch, p, ref, audience, who, playing=True, check=check), "ready")
            self.assertTrue(h.bridge_handoff(1, ("fc", "9"), who, None, check=check))
            self.assertIs(session, play(who))
            self.assertIsNone(h.bridge_view(ch["uuid"], who, "ip", "app"))
        self.assertTrue(h.bridge_handoff(1, ("fc", "9"), ("expired",), None, check=h.begin_bridge_check(("expired",))))
        with mock.patch.object(session.share, "align", return_value=False):
            self.assertIsNone(h.bridge_view(ch["uuid"], ("expired",), "ip", "app"))
        self.assertEqual((self.eng.count(), len(session.share.live)), (1, 3))

    def test_two_channels_on_one_stream_are_one_engine_until_the_last_viewer_leaves(self):
        h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a")]), channel(2, [("p1", "a"), ("p1", "b")])])
        one, r1 = self.play(h, 1)
        two, r2 = self.play(h, 2)
        s = one.session
        self.assertIs(two.session, s)
        self.assertEqual((self.used(h), self.eng.count(), len(h.status())), (1, 1, 1))
        self.assertEqual([(c["ip"], c.get("channel")) for c in h.status()[0]["clients"]],
                         [("10.0.0.1", None), ("10.0.0.2", "Channel 2")])
        r1.stop()                                                  # the viewer who started it leaves first
        self.assertTrue(r1.finished.wait(5))
        had = r2.bytes
        self.assertTrue(wait_for(lambda: r2.bytes > had + 188 * 500))
        self.assertEqual((s.closed, self.used(h), self.eng.count()), (False, 1, 1))
        self.assertEqual((s.channel_id, s.name, s.engine), (2, "Channel 2", (1, 0)))
        self.assertEqual((r1.misaligned, r2.misaligned), (0, 0))
        r2.stop()
        self.assertTrue(r2.finished.wait(5))
        self.assertTrue(wait_for(lambda: self.used(h) == 0))
        self.assertEqual((s.closed, h.status()), (True, []))

    def test_shared_hls_reader_has_no_individual_stop(self):
        from app.hlscut import Cut
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])])
        hls, first = self.play(h, 1)
        other, second = self.play(h, 1)
        hls.viewer_id, other.viewer_id = "a" * 32, "b" * 32
        hls.cut = Cut("Shared HLS")
        clients = h.status()[0]["clients"]
        self.assertNotIn("viewer_id", clients[0])
        self.assertEqual(clients[1]["viewer_id"], other.viewer_id)
        with self.assertRaises(LookupError):
            h.stop_viewer(hls.viewer_id)
        before = first.bytes, second.bytes
        self.assertTrue(wait_for(lambda: first.bytes > before[0] and second.bytes > before[1]))
        first.stop()
        second.stop()

    def test_stop_one_viewer_is_scoped_to_one_connection_even_at_the_same_address(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])])
        a, first = self.play(h, 1)
        b, second = self.play(h, 1)
        a.viewer_id, b.viewer_id = "a" * 32, "b" * 32
        self.assertEqual([c["viewer_id"] for c in h.status()[0]["clients"]], [a.viewer_id, b.viewer_id])
        h.stop_viewer(a.viewer_id)
        self.assertTrue(first.finished.wait(5))
        again, third = self.play(h, 1)
        again.viewer_id = "c" * 32
        with self.assertRaises(LookupError):
            h.stop_viewer(a.viewer_id)
        before = second.bytes, third.bytes
        self.assertTrue(wait_for(lambda: second.bytes > before[0] and third.bytes > before[1]))
        self.assertEqual(self.used(h), 1)
        h.stop_viewer(b.viewer_id)
        h.stop_viewer(again.viewer_id)
        self.assertTrue(wait_for(lambda: self.used(h) == 0))

    def test_a_second_connection_on_the_same_channel_shares_too(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])])
        a, _ = self.play(h, 1)
        b, _ = self.play(h, 1)
        self.assertIs(a.session, b.session)

    def test_a_viewer_gets_the_stream_its_own_tune_would_pick(self):
        h = self.hub([provider("p1", 1), provider("p2", 1)],
                     [channel(1, [("p1", "a")]), channel(2, [("p2", "b"), ("p1", "a")]), channel(3, [("p2", "c"), ("p1", "a")])])
        one, _ = self.play(h, 1)
        two, _ = self.play(h, 2)                                   # its first choice is free: not the lower one that plays
        self.assertIsNot(two.session, one.session)
        three, _ = self.play(h, 3)                                 # its first choice is busy: the next one, already playing
        self.assertIs(three.session, one.session)
        self.assertEqual(self.used(h), 2)

    def test_a_game_channel_takes_any_stream_sure_to_have_the_game(self):
        for sure in (True, False):
            with self.subTest(sure=sure):
                game = dict(channel(2, [("p1", "b"), ("p1", "a")]), game={"key": "g"})
                if sure:
                    game["streams"][1]["sure"] = True
                h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a")]), game])
                one, _ = self.play(h, 1)
                two, _ = self.play(h, 2)
                self.assertEqual(two.session is one.session, sure)

    def test_a_stream_in_trouble_takes_no_one(self):
        h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a")]), channel(2, [("p1", "a")])])
        one, _ = self.play(h, 1)
        s = one.session
        cands = list(h._candidates(self.cfg["channels"][1], h._providers(self.cfg)))
        self.assertEqual(h._playing_for(self.cfg["channels"][1], cands), (s, ("p1", "a")))
        for field, value in (("reserve_empty", True), ("had_video", False), ("hls_last_seen", 1.0),
                             ("switch_msg", "x")):
            with self.subTest(field), mock.patch.object(s, field, value, create=True):
                self.assertIsNone(h._playing_for(self.cfg["channels"][1], cands))
        now = time.monotonic()
        def takes(**kw):
            left = {"pulled": now, "ended": False, "live": [1], **{k: kw.pop(k) for k in list(kw) if k in ("pulled", "ended", "live")}}
            return h._takes(mock.Mock(**{"closed": False, "had_video": True, "hls_last_seen": None, "no_video": 0.0,
                                         "reserve_empty": False, "locking": False, "switch_msg": None, "screen": None,
                                         "share": mock.Mock(**left), **kw}))
        self.assertTrue(takes())
        for kw in ({"no_video": 60.0}, {"pulled": now - 60}, {"ended": True}, {"live": []}, {"closed": True}, {"screen": 1}):
            with self.subTest(kw):                                   # pulled: its one viewer is paused
                self.assertFalse(takes(**kw))

    def test_a_first_choice_a_browser_watch_holds_is_still_the_first_choice(self):
        h = self.hub([provider("p1", 1), provider("p2", 1)],
                     [channel(1, [("p1", "a")]), channel(2, [("p2", "b"), ("p1", "a")])])
        one, _ = self.play(h, 1)
        hold = object.__new__(hubmod.LineHold)          # what a tune ends to get the line
        cands = list(h._candidates(self.cfg["channels"][1], h._providers(self.cfg)))
        with mock.patch.dict(h._slots, {("p2", "l1"): [hold]}):
            self.assertIsNone(h._playing_for(self.cfg["channels"][1], cands))
        with mock.patch.dict(h._slots, {("p2", "l1"): [object()]}):
            self.assertIs(h._playing_for(self.cfg["channels"][1], cands)[0], one.session)

    def test_a_stream_that_was_switched_after_it_was_picked_is_not_joined(self):
        h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a")]), channel(2, [("p1", "a")])])
        one, _ = self.play(h, 1)
        found = (one.session, ("p1", "a"))
        with mock.patch.object(one.session, "cur_key", ("p1", "x")):
            self.assertIsNone(h._join(found, self.cfg["channels"][1], "ip", "app"))
        v = h._join(found, self.cfg["channels"][1], "ip", "app")
        self.assertIs(v.session, one.session)
        v.close()

    def test_a_recording_gets_its_own_stream_unless_no_line_is_free(self):
        for lines, shared in ((2, False), (1, True)):
            with self.subTest(lines=lines):
                h = self.hub([provider("p1", lines)], [channel(1, [("p1", "a")]), channel(2, [("p1", "a")])], recorded=True)
                one, _ = self.play(h, 1)
                two, _ = self.play(h, 2)
                self.assertEqual(two.session is one.session, shared)

    def test_a_tune_as_the_last_viewer_leaves_never_lands_on_a_dead_stream(self):
        h = self.hub([provider("p1", 2)], [channel(1, [("p1", "a")]), channel(2, [("p1", "a")])])
        v, r = self.play(h, 1)
        for i in range(12):
            leaving = threading.Thread(target=r.stop)
            leaving.start()
            v, r = self.play(h, 1 + i % 2)
            leaving.join()
            had = r.bytes
            self.assertTrue(wait_for(lambda: r.bytes > had + 188 * 50))
        r.stop()
        self.assertTrue(wait_for(lambda: self.used(h) == 0))


class ChannelChangeTests(SharedCase):
    """A player that hangs up and tunes another channel at once, over real connections, on a provider with one line."""

    def start(self, *flags, lines=(1,)):
        h = self.hub([provider("p1", *lines)], [channel(1, [("p1", "a")]), channel(2, [("p1", "b")])], *flags)
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        web = server.make_server(server.App(configmod.ConfigStore(os.path.join(folder, "config.json")), h), "127.0.0.1", 0)
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.port = web.server_address[1]
        self.alive = []         # how many other engines still ran as each one started
        spawn = hubmod.Session._spawn
        procs = []

        def counted(s):
            self.alive.append(sum(p.poll() is None for p in procs))
            procs.append(spawn(s))
            return procs[-1]
        mock.patch.object(hubmod.Session, "_spawn", counted).start()
        return h

    def tune(self, n):
        c = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(c.close)
        c.sendall(b"GET /stream/uuid-%d.ts HTTP/1.1\r\nHost: coax\r\n\r\n" % n)
        return c

    def watch(self, h, n, viewers=1):
        """A connection to channel n whose engine has gone quiet, so nothing is written to it."""
        c = self.tune(n)
        got = b""
        while len(got) < 188 * 50:
            data = c.recv(65536)
            self.assertTrue(data, "the stream ended")
            got += data
        self.assertTrue(wait_for(lambda: h.status() and len(h.status()[0]["clients"]) == viewers))
        return c

    def quiet(self, c):
        """Read until the engine has frozen."""
        c.settimeout(0.3)
        try:
            while c.recv(65536):
                pass
        except TimeoutError:
            pass

    def test_the_next_channel_gets_the_line_of_a_player_that_hung_up(self):
        h = self.start("--freeze-after", "0.5")
        old = self.watch(h, 1)
        self.quiet(old)
        old.close()
        self.watch(h, 2)
        self.assertEqual([s["channel_id"] for s in h.status()], [2])
        self.assertEqual((self.alive, self.used(h)), ([0, 0], 1))      # the old engine was dead before the next began

    def test_it_waits_for_an_engine_that_is_already_ending(self):
        h = self.start("--ignore-term")
        old = self.watch(h, 1)
        s = h._sessions[0]
        old.close()
        self.assertTrue(wait_for(lambda: s.closed))
        self.assertEqual(self.used(h), 1)
        self.watch(h, 2)
        self.assertEqual(self.alive, [0, 0])

    def test_a_line_in_use_is_refused_and_its_other_viewer_stays(self):
        h = self.start("--freeze-after", "2")
        gone, stays = self.watch(h, 1), self.watch(h, 1, 2)
        self.quiet(stays)
        s = h._sessions[0]
        gone.close()
        self.assertEqual(h.view("uuid-2", "ip", "app"), (None, True))
        self.assertFalse(s.closed or s.share.ended)
        self.assertEqual(self.alive, [0])

    def test_a_stream_nobody_reads_yet_is_not_ended(self):
        h = self.start()
        s = h.open("uuid-1", "ip", "app")           # as in Hub.view, before its viewer is in
        self.assertEqual(h.view("uuid-2", "ip", "app"), (None, True))
        self.assertFalse(s.closed)
        s.close()

    def test_a_line_released_just_after_the_tune_looked_is_taken(self):
        h = self.start()
        old = h.open("uuid-1", "ip", "app")
        usable = h._usable_lines
        with mock.patch.object(h, "_usable_lines", side_effect=lambda pairs: (old.close(), usable(pairs))[1]):
            new, _full = h.view("uuid-2", "ip", "app")
        self.assertIsNotNone(new)
        new.close()

    def test_a_browser_watch_keeps_playing_when_a_player_hung_up(self):
        h = self.start("--freeze-after", "0.5", lines=(1, 1))
        old = self.watch(h, 1)
        self.quiet(old)
        watch = h.open_watch("p1", "w", "w", "ip", "browser")
        old.close()
        self.watch(h, 2)
        self.assertFalse(watch.closed)
        watch.close()


class SlowViewerTests(SharedCase):
    def test_a_stalled_viewer_holds_up_nobody_and_is_dropped_alone(self):
        for stalled in (0, 1):
            with self.subTest(stalled=stalled), mock.patch.object(share, "MAX_BYTES", 188 * 2000):
                h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a")]), channel(2, [("p1", "a")])], "--rate", str(188 * 8000))
                pair = [self.play(h, 1), self.play(h, 2)]
                (slow, rs), (fine, rf) = pair[stalled], pair[1 - stalled]
                stream = slow.session.share
                with stream.cond:
                    stream._pictures.recent[slow] = time.monotonic()
                    rs.delay = 30           # as a socket that takes no more
                had = rf.bytes
                self.assertTrue(wait_for(lambda: slow.dropped))
                with stream.cond:
                    self.assertNotIn(slow, stream._pictures.recent)
                self.assertTrue(wait_for(lambda: rf.bytes > had + 188 * 4000, 10))
                self.assertFalse(fine.dropped or fine.session.closed)
                self.assertLess(sum(len(c) for _, _, c in fine.session.share.chunks), 188 * 3000)

    def test_a_dropped_viewer_whose_connection_is_stuck_keeps_no_line(self):
        with mock.patch.object(share, "MAX_BYTES", 188 * 2000):
            h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")]), channel(2, [("p1", "a")]), channel(3, [("p1", "c")])],
                         "--rate", str(188 * 8000))
            (stuck, rs), (fine, rf) = self.play(h, 1), self.play(h, 2)
            rs.delay = 30
            self.assertTrue(wait_for(lambda: stuck.dropped))
            self.assertEqual([c["ip"] for c in h.status()[0]["clients"]], ["10.0.0.2"])
            rf.stop()
            self.assertTrue(wait_for(lambda: self.used(h) == 0))
            self.assertFalse(rs.finished.is_set())
            three, _ = self.play(h, 3)
            stuck.close()                               # its connection ends at last: nobody else notices
            self.assertEqual((three.session.closed, self.used(h)), (False, 1))

    def test_a_viewer_alone_is_never_dropped(self):
        with mock.patch.object(share, "MAX_BYTES", 188 * 100):
            h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")])], "--rate", str(188 * 20000))
            v, _ = h.view("uuid-1", "ip", "app")
            self.addCleanup(v.close)
            got = b""
            for chunk in v.iter_bytes():
                got += chunk
                if len(got) < 188 * 1000:
                    time.sleep(0.1)          # the engine is held back, as it was with one viewer per engine
                if len(got) > 188 * 12000:
                    break
            counters = [int.from_bytes(got[i + 1:i + 5], "big") for i in range(0, len(got) - 187, 188)]
            self.assertEqual((v.dropped, counters), (False, list(range(len(counters)))))


class LimitTests(SharedCase):
    def test_a_limit_is_of_one_viewer_and_ends_nobody(self):
        h = self.hub([provider("p1", 1)], [channel(1, [("p1", "a")]), channel(2, [("p1", "a")]), channel(3, [("p1", "a")])])
        limits = {}
        one, r1 = self.play(h, 1)
        two, r2 = self.play(h, 2, limit=(480, 0))                  # joins, with an engine of its own beside the shared one
        three, r3 = self.play(h, 3)                                # and is no obstacle to the next one
        s, proc = one.session, one.session.proc
        self.assertEqual({v.session for v in (one, two, three)}, {s})
        self.assertEqual((self.used(h), self.eng.count(), two.limit), (1, 2, (480, 0)))
        limits[3] = (720, 0)
        with mock.patch.object(h, "_sound", return_value=["aac", 2, "stereo"]), \
                mock.patch.object(s.share, "clock", return_value=100.0):
            h.relimit(lambda place, asked: limits.get(place))      # three gets one, two loses it
            self.assertTrue(wait_for(lambda: three.engine.proc is not None))
        had = [r.bytes for r in (r1, r2, r3)]
        self.assertTrue(wait_for(lambda: all(r.bytes > n + 188 * 200 for r, n in zip((r1, r2, r3), had))))
        self.assertEqual((one.limit, two.limit, three.limit), (None, (2160, 0), (720, 0)))
        self.assertIs(s.proc, proc)
        self.assertEqual((self.used(h), s.restarts), (1, []))
        engines = [two.engine, three.engine]
        r3.stop()
        self.assertTrue(r3.finished.wait(5))
        self.assertEqual(list(h._limited.values()), [two])
        s.close()                                                  # the Stop button: a limited viewer ends with the stream
        for r in (r1, r2):
            self.assertTrue(r.finished.wait(5))
        self.assertEqual((h._limited, [e.proc for e in engines], self.used(h)), ({}, [None, None], 0))


class PlaceTests(unittest.TestCase):
    def setUp(self):
        self.session = mock.Mock(closed=False)
        self.share = share.Share(self.session)
        self.viewer = share.Viewer(self.session, {}, "ip", "ua")
        self.session.share, self.share.viewers = self.share, [self.viewer]

    def test_a_reader_whose_place_was_taken_moves_nothing(self):
        """A limited viewer's engine is started again while the old one's request waits for the stream."""
        def output():
            new = self.viewer.tap()
            self.session.iter_bytes = None
            self.share.pulling, self.share.ended = False, True      # the new one finds nothing yet
            next(new, None)
            self.share.ended = False
            yield b"G" * 188
        self.session.iter_bytes = output
        next(self.viewer.tap())
        self.assertEqual((self.viewer.at, self.share.end), (0, 188))

    def test_its_place_stays_in_the_buffer_while_it_is_looked_for(self):
        self.share.chunks.extend((k * 188, 0.0, bytes([k]) * 188) for k in range(4))
        self.share.end = self.viewer.at = 4 * 188

        def scan(_data, _first, _target):
            self.share._keep(b"x" * 188)        # another viewer's pull: all four are old enough to go
            return 2 * 188, b""
        with mock.patch.object(share, "start_point", scan):
            self.share.place(self.viewer, self.viewer.at)
        self.assertEqual(self.share.read(self.viewer, 0), b"\x02" * 188)

    def test_a_limited_viewer_goes_on_where_it_was(self):
        """Others have read further: their place is not its place, and the clock is the newest of sound and picture."""
        self.share.chunks.extend((k * 188, time.monotonic(), bytes([k]) * 188) for k in range(9))
        self.share.end, self.viewer.at = 9 * 188, 4 * 188
        with mock.patch.object(share, "start_point", side_effect=lambda data, first, target: (target, b"")):
            self.share.place(self.viewer, self.viewer.at)
        self.assertEqual(self.viewer.at, 4 * 188)
        with mock.patch.object(share.quality, "last_time", side_effect=lambda c, _start: [5.0, None, 6.2, 5.9][c[0]]):
            self.assertEqual(self.share.clock(self.viewer), 6.2)
        with mock.patch.object(share.quality, "last_time", side_effect=lambda c, _start: [share.quality.WR - 1, None, 0.3, 0.1][c[0]]):
            self.assertEqual(self.share.clock(self.viewer), 0.3)


class MoveTests(SharedCase):
    def test_a_backup_every_viewer_has_goes_first(self):
        h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a"), ("p1", "x"), ("p1", "b")]),
                                           channel(2, [("p1", "a"), ("p1", "b")])])
        self.play(h, 1)
        self.assertEqual([p[2] for p in h._failover_plan(1)[2]], ["a", "x", "b"])
        self.play(h, 2)
        self.assertEqual([p[2] for p in h._failover_plan(1)[2]], ["a", "b", "x"])

    def test_the_engine_goes_on_with_the_streams_of_the_channel_that_is_left(self):
        h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a"), ("p1", "x")]), channel(2, [("p1", "a"), ("p1", "b")])])
        one, r1 = self.play(h, 1)
        two, _ = self.play(h, 2)
        self.assertEqual(h.viewed(1), [1, 2])
        r1.stop()
        self.cfg["channels"].pop(0)                   # a game channel is gone when its game is over
        self.assertEqual(h.backup_urls(1), ["fake://p1/l1/a", "fake://p1/l1/b"])
        self.assertEqual((h.viewed(1), h.status()[0]["channel_id"]), ([2], 2))
        self.cfg["channels"].insert(0, channel(1, [("p1", "z")]))
        again, _ = self.play(h, 1)                    # its engine's files must not be those of the engine still running
        self.assertEqual((again.session.engine, two.session.engine), ((1, 1), (1, 0)))
        self.assertEqual(h.backup_urls(1), [])        # two engines run as channel 1: each has to say which it is
        self.assertEqual((h.viewed(1, 0), h.viewed(1, 1)), ([2], [1]))
        self.assertEqual([[url for url, _ in h.backup_streams(1, i)] for i in (0, 1)],
                         [["fake://p1/l1/a", "fake://p1/l1/b"], ["fake://p1/l1/z"]])
        for v in (two, again):                        # and a dead feed on either is that session's to fail over
            self.assertIs(h._failover_plan(1, v.session)[0], v.session)

    def test_a_switch_moves_everyone_and_the_one_left_goes_back_to_its_own_channel(self):
        h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a"), ("p1", "x")]), channel(2, [("p1", "a")])])
        one, r1 = self.play(h, 1)
        two, r2 = self.play(h, 2)
        h.switch(1, 0, "p1", "x")
        self.assertTrue(wait_for(lambda: self.eng.count() == 2))
        for r in (r1, r2):
            had = r.bytes
            self.assertTrue(wait_for(lambda: r.bytes > had + 188 * 200))
            self.assertEqual(r.misaligned, 0)
        self.assertEqual(two.session.cur_key, ("p1", "x"))
        r1.stop()
        self.assertTrue(wait_for(lambda: two.session.cur_key == ("p1", "a")))
        had = r2.bytes
        self.assertTrue(wait_for(lambda: r2.bytes > had + 188 * 200))
        self.assertEqual(self.used(h), 1)

    def test_the_one_left_goes_to_its_next_stream_when_the_first_has_no_line(self):
        h = self.hub([provider("p1", 1), provider("p2", 1), provider("p3", 1)],
                     [channel(1, [("p1", "a"), ("p1", "x")]), channel(2, [("p2", "b"), ("p1", "a"), ("p3", "c")]), channel(3, [("p2", "z")])])
        self.play(h, 3)                                            # p2's one line is taken
        one, r1 = self.play(h, 1)
        two, _ = self.play(h, 2)
        self.assertIs(two.session, one.session)
        self.cfg["channels"][1]["streams"][1]["disabled"] = True   # a is no stream of channel 2 any more
        r1.stop()
        self.assertTrue(wait_for(lambda: two.session.cur_key == ("p3", "c")))

    def test_a_third_channel_taking_over_during_the_switch_ends_on_a_stream_it_has(self):
        h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a"), ("p1", "x")]), channel(2, [("p1", "a"), ("p1", "y")]),
                                           channel(3, [("p1", "a"), ("p1", "x")])])
        one, r1 = self.play(h, 1)
        two, r2 = self.play(h, 2)
        three, _ = self.play(h, 3)
        self.cfg["channels"][1]["streams"][0]["disabled"] = True
        address = h._stream_url

        def slow(provider, line, sid):
            if sid == "y" and not r2.finished.is_set():     # the second viewer leaves as its own stream is being set up
                r2.stop()
                r2.finished.wait(5)
            return address(provider, line, sid)
        with mock.patch.object(h, "_stream_url", slow):
            r1.stop()
            self.assertTrue(wait_for(lambda: self.eng.count() >= 2 and three.session.cur_key[1] in ("a", "x")))
        self.assertEqual((three.session.channel_id, self.used(h)), (3, 1))

    def test_a_stream_disabled_on_the_other_channel_ends_that_viewer_alone(self):
        h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a")]), channel(2, [("p1", "a"), ("p1", "b")])])
        one, r1 = self.play(h, 1)
        two, r2 = self.play(h, 2)
        self.cfg["channels"][1]["streams"][0]["disabled"] = True
        h.feed_disabled(2, "p1", "a")
        self.assertTrue(r2.finished.wait(5))
        self.assertFalse(r1.finished.is_set())

    def test_stop_ends_everyone_and_a_crash_nobody(self):
        h = self.hub([provider("p1", 4)], [channel(1, [("p1", "a")]), channel(2, [("p1", "a")])])
        one, r1 = self.play(h, 1)
        two, r2 = self.play(h, 2)
        one.session.proc.kill()
        self.assertTrue(wait_for(lambda: self.eng.count() == 2))
        had = r2.bytes
        self.assertTrue(wait_for(lambda: r2.bytes > had + 188 * 200))
        h.stop(1)
        self.assertTrue(r1.finished.wait(5) and r2.finished.wait(5))
        self.assertEqual(self.used(h), 0)


class RecordedTests(unittest.TestCase):
    CFG = {"channels_dvr": {"url": "http://dvr:8089"}, "lineups": [{"id": "main"}]}

    def due(self, channel, answers, cfg=None, ip="dvr"):
        def call(path):
            if path not in answers:
                raise OSError("no answer")
            return answers[path]
        with mock.patch("app.hdhr._from_dvr", lambda cfg, ip: ip == "dvr"):
            return viewers.recorded(cfg or self.CFG, channel, ip, call)

    def test_recorded(self):
        now = time.time()
        ch, numbers = {"id": 7, "uuid": "u"}, [{"GuideNumber": "1805", "ID": "coax-7"}, {"GuideNumber": "6001", "ID": "coax-game-6001"}]
        for start, length, number, expect in ((now - 100, 200, "1805", True), (now + 30, 60, "1805", True),
                                              (now + 300, 60, "1805", False), (now - 100, 50, "1805", False),
                                              (now - 100, 200, "9", False)):
            with self.subTest(start=start - now, number=number):
                self.assertEqual(self.due(ch, {"/dvr/jobs": [{"Time": start, "Duration": length, "Channel": number}],
                                               "/devices/%s/channels" % channels_dvr.device_id("main"): numbers}), expect)
        job = {"Time": now - 5, "Duration": 60, "Channels": ["6001"]}
        self.assertTrue(self.due({"id": 900001, "uuid": "game-6001"}, {"/dvr/jobs": [job], "/devices/%s/channels" % channels_dvr.device_id("main"): numbers}))
        self.assertFalse(self.due(ch, {"/dvr/jobs": [dict(job, Channel="1805", Skipped=True)]}))
        answers = {"/dvr/jobs": [dict(job, Channels=["1805"])],
                   "/devices/%s/channels" % channels_dvr.device_id("main"): numbers}
        self.assertFalse(self.due(ch, answers, ip="plex"))               # an app or Plex can watch what is recorded
        for device, expect in (("", True), (channels_dvr.device_id("main"), True), ("M3U-another", False)):
            answers["/dvr/jobs"][0]["DeviceID"] = device                 # the same number on another source is not coax's
            self.assertEqual(self.due(ch, answers), expect)
        with mock.patch.object(channels_dvr.requests, "request") as ask:         # a lineup Channels DVR does not have
            ask.side_effect = lambda m, url, **kw: mock.Mock(status_code=200, json=lambda: [job]) if url.endswith("/dvr/jobs") \
                else mock.Mock(status_code=404)
            with mock.patch("app.hdhr._from_dvr", return_value=True):
                self.assertFalse(viewers.recorded(self.CFG, ch, "dvr"))
        self.assertTrue(self.due(ch, {}))                                # no answer: a stream of its own
        self.assertFalse(self.due(ch, {}, {"lineups": []}))              # no Channels DVR


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class StartPointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ts = {}
        with tempfile.TemporaryDirectory() as d:
            for codec, args in (("h264", ["-c:v", "libx264", "-preset", "ultrafast", "-g", "50"]), ("mpeg2", ["-c:v", "mpeg2video", "-g", "15"])):
                out = os.path.join(d, codec + ".ts")
                subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=25:d=8", "-f", "lavfi", "-i",
                                "sine=d=8", *args, "-pix_fmt", "yuv420p", "-c:a", "ac3", "-f", "mpegts", out], check=True)
                with open(out, "rb") as f:
                    cls.ts[codec] = f.read()

    def decode(self, data):
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-map", "0:v", "-map", "0:a", "-f", "null", "-"],
                           input=data, capture_output=True)
        return r.returncode, r.stderr.decode()

    def test_a_viewer_starts_on_a_picture_it_can_decode(self):
        for codec, ts in self.ts.items():
            with self.subTest(codec):
                cut = 188 * 300 + 77                      # the buffer can begin inside a packet
                data = ts[cut:]
                target = len(data) // 2
                at, tables = share.start_point(data, -cut % 188, target)
                self.assertEqual(((at + cut) % 188, len(tables)), (0, 376))
                self.assertLessEqual(at, target)
                self.assertGreater(at, target // 3)
                self.assertEqual(self.decode(tables + data[at:]), (0, ""))
                self.assertNotEqual(self.decode(data[target - (target + cut) % 188:])[1], "")     # the check can fail

    def test_without_a_marked_keyframe_it_starts_on_a_picture(self):
        data = bytearray(self.ts["h264"])
        for i in range(0, len(data), 188):
            if data[i + 3] & 0x20 and data[i + 4]:
                data[i + 5] &= ~0x40
        at, tables = share.start_point(bytes(data), 0, len(data) // 2)
        self.assertEqual((len(tables), data[at + 1] & 0x40), (376, 0x40))
        self.assertLessEqual(at, len(data) // 2)


class BridgeClockTests(unittest.TestCase):
    def test_time_from_video_after_a_partial_packet_and_before_tables(self):
        from tests.test_admarks import picture, tables
        stream = share.Share(mock.Mock(cur_key=("fc", "one")))
        data = tables() + picture(23.5)
        with stream.cond:
            stream._keep(data[:193])
            stream._keep(data[193:])
            stream._keep(tables())
        self.assertAlmostEqual(stream.bridge_time(), 18.5)

    def test_bursts_wrap_stale_feed_and_restart(self):
        stream = share.Share(mock.Mock(cur_key=("fc", "one")))
        with mock.patch.object(share.time, "monotonic") as now, mock.patch.object(share.quality, "last_time") as pts:
            def send(at, edge):
                now.return_value = at
                pts.return_value = edge
                with stream.cond:
                    stream._keep(b"data")
                return stream.bridge_time()

            self.assertIsNone(send(10, None))
            self.assertAlmostEqual(send(11, 4), share.quality.WR - 1)
            self.assertAlmostEqual(send(12.25, 7), 0.25)
            self.assertAlmostEqual(send(13, 7), 1)
            now.return_value = 17
            self.assertIsNone(stream.bridge_time())
            self.assertAlmostEqual(send(18, 6), 1)
            self.assertAlmostEqual(send(19, 90), 85)
            stream.session.cur_key = ("fc", "two")
            self.assertIsNone(stream.bridge_time())
            self.assertAlmostEqual(send(20, 92), 87)
            self.assertEqual(stream.bridge_time(86), 86)
            self.assertEqual(stream.bridge_time(89), 86)  # cannot speed the others up
            self.assertEqual(stream.bridge_time(85.98), 86)  # network jitter
            self.assertEqual(stream.bridge_time(70), 86)  # outside the live window
            self.assertEqual(send(21, 93), 87)


if __name__ == "__main__":
    unittest.main()
