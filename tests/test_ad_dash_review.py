"""DASH corrections across clocks, polling windows and cue formats."""
import base64
import unittest

from app import adbreaks
from app.recordings import emsg, hls
from tests import test_recordings_dash as fixture
from tests.test_admarks import section, splice_insert


def binary(start, body):
    return {"start": start, "data": base64.b64encode(body).decode()}


def descriptor(ident, cancel=False):
    body = b"CUEI" + ident.to_bytes(4, "big") + (b"\xff" if cancel else b"\x7f\xbf\0\0\x34\1\1")
    return bytes([2, len(body)]) + body


def signal(descriptors):
    body = bytes(7) + b"\xff\xf0\1\6\x7f" + len(descriptors).to_bytes(2, "big") + descriptors
    return section(bytes([0xfc, 0x30, len(body) + 4]) + body)


class DashTests(unittest.TestCase):
    def test_repeats_do_not_extend_an_ad_but_the_next_ad_counts(self):
        first = binary(100, splice_insert(0, 30))
        repeat = dict(first, start=105)
        for cues in ([first, repeat], [repeat, first]):
            self.assertEqual(adbreaks.dash_breaks(cues, 110, True),
                             [{"start": 100, "end": 130, "by": "source", "skip": True}])
            self.assertEqual(adbreaks.dash_spans(cues + [binary(130, splice_insert(0, 10, ident=8))]), [(100, 140)])

    def test_anonymous_cancellation_does_not_retract_named_breaks(self):
        for tag, prefix in (("SpliceInsert", "splice"), ("SegmentationDescriptor", "segmentation")):
            start = f'<{tag} outOfNetworkIndicator="true" segmentationTypeId="52"/>'
            anonymous = dict(start=1, duration=10, data=start)
            named = dict(start=20, duration=10, data=start.replace('/>', f' {prefix}EventId="0"/>'))
            cancel = dict(start=4, data=f'<{tag} {prefix}EventCancelIndicator="true"/>')
            for batch in ([anonymous, named, cancel], [cancel, named, anonymous]):
                self.assertEqual(adbreaks.dash_spans(batch), [(20, 30)])

    def test_qualified_cancellations_with_and_without_namespace_declarations(self):
        for tag, prefix in (("SpliceInsert", "splice"), ("SegmentationDescriptor", "segmentation")):
            for declaration in (' xmlns:s="urn:scte:scte35:2014:xml"', ''):
                start = (f'<s:{tag}{declaration} s:{prefix}EventId="7" s:outOfNetworkIndicator="true" '
                         's:segmentationTypeId="52"/>')
                cancel = start.replace('/>', f' s:{prefix}EventCancelIndicator="true"/>')
                first = dict(start=1, duration=30, data=start)
                self.assertEqual(adbreaks.dash_spans([first]), [(1, 31)])
                self.assertEqual(adbreaks.dash_spans([first, dict(start=5, data=cancel)]), [])
                ambiguous = cancel.replace('/>', f' {prefix}EventCancelIndicator="false"/>')
                self.assertEqual(adbreaks.dash_events([dict(start=5, data=ambiguous)]), [])

    def test_invalid_client_ids_cannot_break_decoding(self):
        for ident in ([], {}):
            self.assertEqual(adbreaks.dash_spans([dict(start=1, duration=30, out=True, id=ident)]), [(1, 31)])

    def test_zero_id_and_late_shorter_duration_across_sources(self):
        mpd = {"start": 0, "duration": 60, "data": '<SpliceInsert spliceEventId="000" outOfNetworkIndicator="true"/>'}
        repeat = binary(5, splice_insert(0, 60, ident=0))
        self.assertEqual(adbreaks.dash_spans([repeat, mpd]), [(0, 60)])
        correction = dict(binary(0, splice_insert(0, 60, ident=0)), duration=20)
        self.assertEqual(adbreaks.dash_spans([correction, mpd]), [(0, 20)])

    def test_binary_cancel_with_another_start(self):
        first = dict(binary(100, signal(descriptor(7))), duration=30)
        cancel, start = descriptor(7, True), descriptor(8)
        for tags in (cancel + start, start + cancel):
            second = dict(binary(180, signal(tags)), duration=20)
            self.assertEqual(adbreaks.dash_spans([first, second]), [(180, 200)])

    def test_recording_resolves_both_sources_before_projecting(self):
        row = dict(at=0, zero=0, duration=80, file="v", discontinuity=False,
                   mpd=adbreaks.dash_events([binary(0, splice_insert(0, 60))]))
        rec = {"state": "done", "tracks": [{"id": "v", "kind": "video"}]}
        cases = [(splice_insert(0, out=False), 20),
                 (b'<SpliceInsert spliceEventCancelIndicator="true" spliceEventId="7"/>', None),
                 (b'<SegmentationDescriptor segmentationTypeId="49" segmentationEventId="8"/>', 60)]
        for payload, end in cases:
            data = fixture.message(0, 0, 60000, payload=splice_insert(0, 60))
            row["emsg"] = emsg.events(data + fixture.message(0, 20000, 0, payload=payload), row)
            self.assertEqual(hls.ads(rec, lambda _: [row]),
                             [{"start": 0, "end": end, "by": "source", "skip": True}] if end else [])
