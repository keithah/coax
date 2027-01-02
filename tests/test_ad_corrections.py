"""Compound returns and repeated announcements must not extend a skip."""
import unittest

from app import adbreaks
from app.recordings import emsg
from tests.test_ad_dash_review import binary, descriptor, signal
from tests.test_ad_hls_review import OUT
from tests.test_adbreaks import NOON, after, playlist
from tests.test_admarks import CUES, marks, packet, picture, splice_insert, tables
from tests.test_recordings_dash import message


def segment(ident, kind, seconds=0):
    body = (b"CUEI" + ident.to_bytes(4, "big") + b"\x7f\xff" + (seconds * 90000).to_bytes(5, "big")
            + bytes([0, 0, kind, 1, 1]))
    return bytes([2, len(body)]) + body


class Corrections(unittest.TestCase):
    def test_compound_returns_survive_live_and_recorded_decoding(self):
        first = binary(0, signal(segment(7, 52, 60)))
        for xml in (False, True):
            for cancel in (False, True):
                if xml:
                    end = ('<SegmentationDescriptor segmentationEventId="7" segmentationEventCancelIndicator="true"/>'
                           if cancel else '<SegmentationDescriptor segmentationTypeId="53"/>')
                    spot = '<SegmentationDescriptor segmentationEventId="8" segmentationTypeId="48" segmentationDuration="900000"/>'
                else:
                    end = descriptor(7, True) if cancel else segment(7, 53)
                    spot = segment(8, 48, 10)
                for tags in (end + spot, spot + end):
                    payload = ("<Signal>" + tags + "</Signal>").encode() if xml else signal(tags)
                    event = dict(start=20, data=payload.decode()) if xml else binary(20, payload)
                    start = 20 if cancel else 0
                    self.assertEqual(adbreaks.dash_spans([event, first]), [(start, 30)])
                    row = dict(at=0, zero=0, file="v", duration=60, mpd=adbreaks.dash_events([first]))
                    row["emsg"] = emsg.events(message(0, 20000, 10000, payload=payload), row)
                    self.assertEqual(emsg.ranges([row]), {"v": [[start, 30]]})

    def test_clear_ts_replaces_canceled_countdown(self):
        def cue(tags):
            return packet(CUES, b"\0" + signal(tags))

        end, spot = descriptor(7, True), segment(8, 48, 10)
        for tags in (end + spot, spot + end):
            data = tables() + picture(0) + cue(segment(7, 52, 60)) + picture(20) + cue(tags) + picture(21) + picture(31)
            self.assertEqual(marks(adbreaks.admarks.Marks().put(data))[-2:], [{"ad": "8", "left": 9}, None])

    def test_repeat_chains_and_distinct_next_ad(self):
        for length, second, third in ((10, 105, 110), (30, 125, 131)):
            events = [binary(t, splice_insert(0, 30)) for t in (third, second)]
            events.append(binary(100, splice_insert(0, length)))
            self.assertEqual(adbreaks.dash_spans(events), [(100, 100 + length)])
            events.append(binary(100 + length, splice_insert(0, 10, ident=8)))
            self.assertEqual(adbreaks.dash_spans(events), [(100, 110 + length)])

    def test_shifted_conflict_shortens_existing_break_only(self):
        first = dict(start=0, duration=60, data='<SpliceInsert spliceEventId="7" outOfNetworkIndicator="true"/>')
        conflict = dict(binary(5, splice_insert(0, 60)), duration=15)
        self.assertEqual(adbreaks.dash_spans([conflict]), [])
        self.assertEqual(adbreaks.dash_spans([conflict, first]), [(0, 20)])

    def test_inferred_return_only_shortens_explicit_end(self):
        for n in (2, 6):
            timed = set()
            text = playlist(8, {0: OUT + "DURATION=20", n: '#EXT-X-DATERANGE:ID="a",SCTE35-IN=0xFC30'})
            spans = adbreaks.of_hls(adbreaks.admarks.Marks(), text, timed=timed)
            self.assertEqual(after(spans), [[0, min(20, n * 5)]])
            self.assertEqual(timed, {NOON + min(20, n * 5)})
