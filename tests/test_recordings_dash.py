"""Recordings of a source whose Widevine stream is a DASH one: app.recordings.dash, and the recorder on it."""
import base64
import errno
import json
import struct
import unittest
from pathlib import Path
from unittest import mock

from app import drmrelay
from app.recordings import backfill, dash, emsg, hls, recorder, store
from tests.test_admarks import splice_insert
from tests.test_recordings_recorder import CDN, CHANNEL, ENTRY, PROVIDER, TOKEN, RecorderCase, Source, both, reader_of

UUID = bytes.fromhex("edef8ba979d64acea3c827dcd51d21ed")
PSSH = (48).to_bytes(4, "big") + b"pssh" + bytes(4) + UUID + (16).to_bytes(4, "big") + b"\x07" * 16
DATA = base64.b64encode(PSSH).decode()
KID = "11" * 16
LINE = ('#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,%s",KEYID=0x%s,'
        'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",KEYFORMATVERSIONS="1"' % (DATA, KID))
APART = dict(ENTRY, widevine={"license_type": "widevine", "preview_url": "/play/src/9.mpd", "manifest_kind": "dash",
                              "license_url": "/play/src/license/9"})
ALONE = dict(APART["widevine"], xmltv_id="src.9")


def protection(data=DATA, scheme="cenc"):
    return ('<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="%s" cenc:default_KID="%s-%s"/>'
            '<ContentProtection schemeIdUri="urn:uuid:EDEF8BA9-79D6-4ACE-A3C8-27DCD51D21ED">%s</ContentProtection>' % (
                scheme, KID[:8], KID[8:], data and "<cenc:pssh>\n %s </cenc:pssh>" % data))


def group(kind, reps, template, guard="", more=""):
    return '<AdaptationSet contentType="%s" lang="en" mimeType="%s/mp4" %s>%s%s%s</AdaptationSet>' % (kind, kind, more, guard, template, "".join(
        '<Representation id="%s" bandwidth="%d" codecs="%s" %s/>' % rep for rep in reps))


def mpd(*periods, began="1970-01-01T00:00:00Z", head=""):
    return ('<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013" type="dynamic" '
            'availabilityStartTime="%s">%s%s</MPD>' % (began, head, "".join(periods)))


VIDEO = [("hd", 5000000, "avc1.640028", 'width="1920" height="1080" frameRate="60000/1001"'),
         ("sd", 1000000, "avc1.4d401f", 'width="640" height="360"')]
SD = '<Representation id="%s" bandwidth="%d" codecs="%s" %s/>' % VIDEO[1]
AUDIO = [("en", 128000, "mp4a.40.2", "")]


def program(first, count, guard=protection(), start=0, media="$RepresentationID$-$Number$.mp4"):
    """A period of 4 s segments that end where their number says, on the clock of the manifest."""
    def template(scale):
        return ('<SegmentTemplate timescale="%d" startNumber="%d" presentationTimeOffset="%d" initialization="$RepresentationID$-init-17.mp4" '
                'media="%s"><SegmentTimeline><S t="%d" d="%d" r="%d"/></SegmentTimeline></SegmentTemplate>' % (
                    scale, first, start * scale, media, (first * 4) * scale, 4 * scale, count - 1))
    return '<Period id="p%d" start="PT%dS">%s%s</Period>' % (
        start, start, group("video", VIDEO, template(60000), guard), group("audio", AUDIO, template(48000), guard))


def advert(start, count):
    """A break in the clear, numbered from 1, with one level of its own."""
    template = ('<SegmentTemplate timescale="1000" startNumber="1" initialization="ad-$RepresentationID$-init-18.mp4" media="ad-$RepresentationID$-$Number$.mp4">'
                '<SegmentTimeline><S t="0" d="4000" r="%d"/></SegmentTimeline></SegmentTemplate>' % (count - 1))
    return '<Period id="ad" start="PT%dS">%s%s</Period>' % (
        start, group("video", [("low", 900000, "avc1.4d401f", 'height="350"')], template), group("audio", [("s", 96000, "mp4a.40.2", "")], template))


def box(kind, body):
    return struct.pack(">I4s", len(body) + 8, kind) + body


def message(version, ticks, duration=5000, scale=1000, payload=None):
    scheme = b"urn:scte:scte35:2013:bin\0value\0"
    header = (scheme + struct.pack(">4I", scale, ticks, duration, 12) if version == 0 else
              struct.pack(">IQII", scale, ticks, duration, 12) + scheme)
    return box(b"emsg", bytes([version, 0, 0, 0]) + header + (payload or splice_insert(0, 5)))


class InbandTests(unittest.TestCase):
    def test_repeated_observations_do_not_exhaust_the_event_limit(self):
        cue = {"start": 1, "cue": [True, 30, "insert", 7], "canceled": []}
        rows = [{"at": i * 4, "zero": 0, "duration": 4, "file": str(i), "emsg": [cue]} for i in range(4097)]
        self.assertEqual(len(emsg.ranges(rows)), 8)
        rows[-1]["mpd"] = [dict(cue, cue=[True, 2, "insert", 7])]
        self.assertEqual(emsg.ranges(rows), {"0": [[1, 3]]})

    def test_different_clocks_sparse_cues_and_repeated_countdown(self):
        rows = [{"at": 101 + i * 4, "zero": 80, "duration": 4, "file": str(i)} for i in range(3)]
        rows[0]["emsg"] = emsg.events(message(0, 3250) * 2, rows[0])
        self.assertEqual(len(rows[0]["emsg"]), 1)
        self.assertEqual(emsg.ranges(rows), {"0": [[3.25, 4]], "1": [[0, 4]], "2": [[0, .25]]})
        rows[1]["emsg"] = emsg.events(message(1, 24250) + message(0, 0), rows[1])
        self.assertEqual(emsg.ranges(rows), {"0": [[3.25, 4]], "1": [[0, 4]], "2": [[0, .25]]})
        rows[2]["emsg"] = emsg.events(message(1, 29100, 0, payload=splice_insert(0, out=False)), rows[2])
        self.assertAlmostEqual(emsg.ranges(rows)["2"][0][1], .1)

    def test_ignore_media_bytes_bad_boxes_bad_crc_and_conflicting_duration(self):
        row = {"at": 100, "zero": 90, "duration": 4, "file": "v0"}
        good = message(1, 11000, 0xffffffff)
        for bad in (good[:-1], box(b"mdat", good), box(b"emsg", b"x"), message(2, 0), message(0, 0, scale=0),
                    good[:-1] + bytes([good[-1] ^ 1]), message(1, 9000000), message(0, 0, payload=b"<bad>")):
            self.assertEqual(emsg.events(bad, row), [])
        row["emsg"] = emsg.events(message(0, 0, 20000), row)
        self.assertEqual(emsg.ranges([row]), {})
        extended = struct.pack(">I4sQ", 1, b"emsg", len(good) + 8) + good[8:]
        row["emsg"] = emsg.events(box(b"mdat", good) + extended, row)
        self.assertEqual(emsg.ranges([row]), {"v0": [[1, 4]]})


class ManifestTests(unittest.TestCase):
    def test_tracks(self):
        dolby = group("audio", [("ac", 384000, "ec-3", "")], "")
        picture = '<AdaptationSet contentType="image"><Representation id="t" bandwidth="1"/></AdaptationSet>'
        fast = group("video", [("fast", 9, "avc1", "")], '<EssentialProperty schemeIdUri="http://dashif.org/guidelines/trickmode" value="1"/>')
        text = mpd(program(0, 3).replace("</Period>", dolby + picture + fast + "</Period>"), advert(12, 2))
        listed = dash.tracks(text, "https://h/a/m.mpd")
        self.assertEqual([(track["id"], track["line"]) for track in listed], [
            ("a0", '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="en",DEFAULT=YES,AUTOSELECT=YES,LANGUAGE="en"'),
            ("v0", '#EXT-X-STREAM-INF:BANDWIDTH=5128000,CODECS="avc1.640028,mp4a.40.2",RESOLUTION=1920x1080,FRAME-RATE=59.940,AUDIO="audio"'),
            ("v1", '#EXT-X-STREAM-INF:BANDWIDTH=1128000,CODECS="avc1.4d401f,mp4a.40.2",RESOLUTION=640x360,AUDIO="audio"')])
        self.assertEqual(dash.tracks(mpd(advert(0, 2)), ""), [])     # nothing protected

    def segments(self, text, track="v0", now=100):
        base = "https://h/a/m.mpd"
        return dash.playlist(text, base, next(t["url"] for t in dash.tracks(text, base) if t["id"] == track), now)

    def test_event_stream_on_its_own_clock(self):
        cue = ('<EventStream schemeIdUri="urn:scte:scte35:2014:xml" timescale="1000" presentationTimeOffset="1000">'
               '<Event presentationTime="3000" duration="3500"><SpliceInsert outOfNetworkIndicator="true"/>'
               '</Event></EventStream>')
        text = mpd(program(2, 3, start=8).replace("</Period>", cue + "</Period>"))
        self.assertEqual([s.get("ads") for s in self.segments(text)[1]], [[[2, 4]], [[0, 1.5]], None])
        self.assertTrue(all("ads" not in s for s in self.segments(text.replace('timescale="1000"', 'timescale="0"'))[1]))

    def test_segments_over_an_advert(self):
        text = mpd(program(0, 2), advert(8, 2), program(4, 1, start=16))
        for track, name, ad in (("v0", "hd", "low"), ("a0", "en", "s")):
            target, found = self.segments(text, track)
            self.assertEqual(target, 4)
            self.assertEqual([(s["url"].rpartition("/")[2], s["at"], s["discontinuity"], s["keys"]) for s in found], [
                (name + "-0.mp4", 0, False, (LINE,)), (name + "-1.mp4", 4, False, (LINE,)),
                ("ad-%s-1.mp4" % ad, 8, True, ()), ("ad-%s-2.mp4" % ad, 12, False, ()),
                (name + "-4.mp4", 16, True, (LINE,))])
            self.assertEqual(found[0]["map"], "https://h/a/%s-init-17.mp4" % name)
        self.assertTrue(hls.plays(found[0]["keys"], True, "widevine"))
        self.assertFalse(hls.plays(found[0]["keys"], True, "shared"))

    def test_a_period_that_lists_past_its_end(self):
        """The segment at the break is in both periods: it is played once."""
        for track in ("v0", "a0"):
            _, found = self.segments(mpd(program(0, 3), program(2, 2, start=8)), track)
            self.assertEqual([s["at"] for s in found], [0, 4, 8, 12])
            _, found = self.segments(mpd(program(0, 3), program(2, 3, start=11)), track)    # a break inside a segment
            self.assertEqual([(s["at"], s["discontinuity"]) for s in found], [(0, False), (4, False), (8, False), (12, True), (16, False)])

    def test_a_break_that_cuts_a_segment_short(self):
        cut = program(0, 2).replace('<S t="0" d="240000" r="1"/>', '<S t="0" d="240000"/><S t="240000" d="60000"/>')
        _, found = self.segments(mpd(cut, program(0, 2).replace('PT0S', 'PT5S')))
        self.assertEqual([(s["at"], s["duration"]) for s in found], [(0, 4), (4, 1), (5, 4), (9, 4)])

    def test_times_in_the_address(self):
        _, found = self.segments(mpd(program(2, 2, media="$RepresentationID$/$Time$-$Bandwidth$$$.mp4")))
        self.assertEqual([s["url"] for s in found], ["https://h/a/hd/%d-5000000$.mp4" % at for at in (480000, 720000)])

    def test_a_length_and_no_timeline(self):
        """Only segments that are over are listed, in hexadecimal; the first of several base addresses counts."""
        template = ('<SegmentTemplate timescale="1000" duration="2048" startNumber="30909" initialization="$RepresentationID$/init.mp4" '
                    'media="$RepresentationID$/$Number%08x$.m4s" presentationTimeOffset="63296131"/>')
        period = '<Period start="PT0S"><BaseURL>https://one/v/</BaseURL><BaseURL>https://two/v/</BaseURL>%s</Period>' % group("video", VIDEO, template, protection())
        target, found = self.segments(mpd(period, began="1970-01-01T00:01:00Z"), now=60 + 2.048 * 3 + 1)
        self.assertEqual((target, [s["url"] for s in found]), (3, ["https://one/v/hd/%08x.m4s" % n for n in (30909, 30910, 30911)]))
        self.assertAlmostEqual(found[1]["at"], 62.048)
        self.assertEqual(len(self.segments(mpd(period), now=9000)[1]), dash.WINDOW)

    def test_only_what_the_source_still_keeps_is_listed(self):
        period = '<Period start="PT0S">%s</Period><Period start="PT10S">%s</Period>' % ((group(
            "video", VIDEO, '<SegmentTemplate duration="4" startNumber="0" initialization="i" media="$Number$"/>', protection()),) * 2)
        text = mpd(period)
        self.assertEqual([(s["at"], s["duration"]) for s in self.segments(text, now=19)[1]], [(0, 4), (4, 4), (8, 2), (10, 4), (14, 4)])
        self.assertEqual([(s["at"], s["duration"]) for s in self.segments(text, now=9.5)[1]], [(0, 4), (4, 4)])
        self.assertEqual([s["at"] for s in self.segments(text.replace("<MPD ", '<MPD timeShiftBufferDepth="PT12S" '), now=19)[1]], [8, 10, 14])
        self.assertEqual([s["at"] for s in self.segments(text.replace("<MPD ", '<MPD timeShiftBufferDepth="PT2S" '), now=19)[1]], [14])

    def test_a_hole_in_the_timeline(self):
        text = mpd(program(0, 2).replace('r="1"/>', 'r="1"/><S t="960000" d="240000"/>', 1))
        self.assertEqual([(s["at"], s["discontinuity"]) for s in self.segments(text)[1]], [(0, False), (4, False), (16, True)])

    def test_a_duration_with_everything_in_it(self):
        self.assertEqual([dash._seconds(text) for text in ("P0Y0M0DT0H0M1.500S", "P1DT2H", "PT0S")], [1.5, 93600, 0])
        for text in ("P1Y", "P1M", "1"):
            self.assertRaises(ValueError, dash._seconds, text)

    def test_what_a_level_states_itself(self):
        """Protection and template inside the Representation."""
        inner = '<SegmentTemplate media="m$Number$" initialization="i"><SegmentTimeline><S t="0" d="4"/></SegmentTimeline></SegmentTemplate>'
        text = mpd('<Period start="PT0S"><AdaptationSet mimeType="video/mp4"><Representation id="x" bandwidth="5" codecs="avc1">%s%s'
                   '</Representation></AdaptationSet></Period>' % (protection(), inner))
        self.assertEqual([(s["url"], s["keys"]) for s in self.segments(text)[1]], [("https://h/a/m1", (LINE,))])

    def test_the_key_data_of_the_init_segment(self):
        key = self.segments(mpd(program(0, 1, protection(""))))[1][0]["keys"]
        self.assertIn('URI=""', key[0])
        self.assertTrue(hls.plays(key, True, "widevine"))
        other = (36).to_bytes(4, "big") + b"pssh" + bytes(28)
        self.assertEqual(dash.with_pssh(key, b"moov" + other + PSSH + b"rest"), (LINE,))
        self.assertEqual(dash.with_pssh((LINE,), b""), (LINE,))
        for init in (b"moov", b"pssh" + UUID, PSSH[:40]):
            self.assertRaises(ValueError, dash.with_pssh, key, init)

    def test_protection_without_widevine(self):
        ready = '<ContentProtection schemeIdUri="urn:uuid:9a04f079-9840-4286-ab92-e65be0885f95"/>'
        self.assertFalse(hls.plays(self.segments(mpd(program(0, 1, ready)))[1][0]["keys"], True, "widevine"))

    def test_forms_that_are_refused(self):
        good = mpd(program(0, 1))
        for text in ("#EXTM3U", "<html/>", good.replace('type="dynamic"', 'type="static"'), good.replace('r="0"', 'r="-1"'),
                     good.replace("SegmentTemplate", "SegmentList"), mpd(program(0, 1, protection(scheme="cbc1"))),
                     good.replace('r="0"', 'r="99999999"'), good.replace('timescale="60000"', 'timescale="0"'),
                     good.replace("60000/1001", "30/0"), good.replace(' d="240000"', ""),
                     mpd(*[program(9999 * n, 9999, start=39996 * n) for n in range(3)]), mpd(program(0, 1, protection('x"y')))):
            with self.assertRaises(ValueError):
                self.segments(text)

    def test_numbers(self):
        def at(*starts):
            return [{"at": start, "duration": 4} for start in starts]
        known = [(7, 100, 4), (8, 104, 4), (9, 108, 4)]
        for starts, first in (((100, 104, 108, 112), 7), ((104.02, 107.98, 112), 8), ((112, 116), 10), ((130, 134), 11),
                              ((92, 96), 8), ((), 0)):    # the last but one: an old manifest, nothing is new
            self.assertEqual(dash.first_number(at(*starts), known), first, starts)
        self.assertEqual(dash.first_number(at(100), []), 0)
        short = [{"at": 108, "duration": 1}, {"at": 109, "duration": 6}]    # a break cut one short: the next is new
        self.assertEqual(dash.first_number(short, [(8, 104, 4), (9, 108, 1)]), 9)
        self.assertEqual(dash.first_number(short[1:], [(8, 104, 4), (9, 108, 1)]), 10)


class DashSource(Source):
    """FairPlay's stream has no Widevine key; beside it is a DASH one. own: FastChannels serves its manifest itself."""

    def __init__(self, clock):
        super().__init__()
        self.keys = {0: both()[:1]}
        self.clock, self.own, self.dash_down = clock, False, False
        self.text, self.reads, self.bare = None, 0, False

    def dash(self):
        self.reads += 1
        return self.text or mpd(program(int(self.clock.now) // 4 - 6, 6))

    def manifest(self, provider, found, deadline=None):
        if not found["manifest"].endswith(".mpd"):
            return super().manifest(provider, found)
        self.asked += 1
        if self.dash_down:
            raise drmrelay.RelayError("manifest: FastChannels did not answer")
        return self.dash().replace('.mp4"', '.mp4?t=%s"' % TOKEN).replace('initialization="', 'initialization="%s/1/' % CDN).replace(
            'media="', 'media="%s/1/' % CDN).encode() if self.own else "%s/%d/live.mpd?t=%s" % (CDN, self.session, TOKEN)

    def __call__(self, url, provider, binary):
        name = url.partition("?")[0].rpartition("/")[2]
        if name.endswith(".mpd"):
            self.requests.append(url)
            return (403, "", url) if self.session in self.expired or self.dash_down else (200, self.dash(), url)
        if "-init-" in name:
            return 200, name.encode() + (b"" if self.bare else PSSH) + b"tenc" + bytes(8) + bytes.fromhex(KID), url
        return super().__call__(url, provider, binary)


class DashRecordingTests(RecorderCase):
    def setUp(self):
        super().setUp()
        self.source = DashSource(self.clock)
        self.resolved["s1"] = APART
        self.recorders = self.make()

    def begin(self, seconds=600, entry=APART):
        return self.recorders.start("pat", CHANNEL, PROVIDER, entry, "s1", self.clock.now + seconds)

    def go(self, rec_id, seconds):
        for _ in range(seconds // 4):
            self.clock.now += 4
            self.poll(rec_id)

    def names(self, rec_id, track="v0"):
        """What was fetched for a track, in the order it was saved."""
        out = []
        for row in self.rows(rec_id, track):
            with open(self.store.path(rec_id, row["file"]), "rb") as handle:
                out.append(handle.read().decode())
        return out

    def test_large_manifest_history_keeps_late_corrections_and_cancellations(self):
        rec_id = self.start()
        self.poll(rec_id)
        start = self.rows(rec_id)[0]["at"]
        events = [{"start": start + i * 10, "cue": [True, 4, "insert", i + 1], "canceled": []}
                  for i in range(4097)]
        self.store.add_mpd(rec_id, "v0", events)
        self.store.add_mpd(rec_id, "v0", [dict(events[0], cue=[True, 2, "insert", 1])])
        rows = self.rows(rec_id)
        rows.append({"file": "late", "at": events[-1]["start"], "duration": 4, "zero": 0})
        spans = emsg.ranges(rows)
        self.assertEqual(spans[rows[0]["file"]], [[0, 2]])
        self.assertEqual(spans["late"], [[0, 4]])
        self.store.add_mpd(rec_id, "v0", [{"start": start + 50000, "cue": None, "canceled": [["insert", 1]]}])
        self.assertNotIn(rows[0]["file"], emsg.ranges(self.rows(rec_id)))

    def test_same_segments_with_corrected_mpd_after_reopen(self):
        event = ('<EventStream schemeIdUri="urn:scte:scte35:2014:xml">'
                 '<Event presentationTime="989" duration="6"><SpliceInsert spliceEventId="7" outOfNetworkIndicator="true"/>'
                 '</Event></EventStream>')
        self.source.text = mpd(program(244, 6).replace("</Period>", event + "</Period>"))
        rec_id = self.begin()[0]["id"]
        self.poll(rec_id)
        files = self.files(rec_id)
        self.source.text = self.source.text.replace('duration="6"', 'duration="3"')
        self.wait(rec_id, 4)
        self.assertEqual(self.files(rec_id), files)
        reopened = store.Store(self.root)
        self.assertEqual(hls.ads(reopened.get(rec_id), lambda key: reopened.ad_rows(rec_id, key)),
                         [{"start": 1, "end": 4, "by": "source", "skip": True}])

    def test_record_and_recover_inband_without_rewriting_segments_or_rows(self):
        call = self.source.__call__

        def fetch(url, provider, binary, deadline=None):
            status, body, address = call(url, provider, binary)
            if binary and body in (b"hd-247.mp4", b"sd-247.mp4"):
                body = message(0, 1000)
            return status, body, address

        self.recorders.fetch = fetch
        rec_id = self.start()
        self.poll(rec_id)
        rec = self.store.get(rec_id)
        expected = [{"start": 1, "end": 6, "by": "source", "skip": True}]
        self.assertEqual(hls.ads(rec, lambda key: self.store.ad_rows(rec_id, key)), expected)
        with self.assertRaises(ValueError):
            backfill.recover(self.store, rec_id)
        rec = self.store.update(rec_id, state="done")
        folder = Path(self.root, rec_id)
        for key in ("v0", "v1"):
            rows = self.rows(rec_id, key)
            for row in rows:
                row.pop("emsg", None)
            (folder / (key + ".jsonl")).write_text("".join(json.dumps(row) + "\n" for row in rows))
        original = {p: p.read_bytes() for p in folder.iterdir()}
        self.assertEqual(self.store.ads(rec), [])
        with mock.patch("os.link", side_effect=OSError(errno.EOPNOTSUPP, "no hard links")):
            self.assertEqual(backfill.recover(self.store, rec_id), 4)
        sidecar = folder / "emsg.json"
        self.assertEqual(sidecar.stat().st_mode & 0o077, 0)
        sidecar.write_text(json.dumps(json.loads(sidecar.read_bytes()), indent=2))
        modified = sidecar.stat().st_mtime_ns
        self.assertEqual(backfill.recover(self.store, rec_id), 4)
        self.assertEqual(sidecar.stat().st_mtime_ns, modified)
        self.assertEqual(self.store.ads(rec), expected)
        with mock.patch.object(self.store, "ad_rows", side_effect=AssertionError):
            self.assertEqual(self.store.ads(rec), expected)
        self.assertEqual({p: p.read_bytes() for p in original}, original)
        sidecar.write_bytes(b"{}")
        with self.assertRaises(FileExistsError):
            backfill.recover(self.store, rec_id)

    def test_dash_break_survives_recording_on_both_variants(self):
        event = ('<EventStream schemeIdUri="urn:scte:scte35:2014:xml">'
                 '<Event presentationTime="989" duration="5"><SpliceInsert outOfNetworkIndicator="true"/>'
                 '</Event></EventStream>')
        self.source.text = mpd(program(244, 6).replace("</Period>", event + "</Period>"))
        rec_id = self.start()
        self.poll(rec_id)
        self.assertEqual(hls.ads(self.store.get(rec_id), lambda key: self.rows(rec_id, key)),
                         [{"start": 1, "end": 6, "by": "source", "skip": True}])

    def test_slow_shared_probe_leaves_time_to_try_dash(self):
        manifest = self.source.manifest
        limits = []
        with mock.patch.object(recorder.time, "monotonic", return_value=0) as now:
            def slow(provider, found, deadline=None):
                limits.append(deadline)
                if len(limits) == 1:
                    now.return_value = deadline
                    raise drmrelay.RelayError("manifest timed out")
                return manifest(provider, found, deadline)
            self.source.manifest = slow
            rec, _ = self.begin()
        self.assertEqual(rec["copy"], "widevine")
        self.assertLess(limits[0], limits[1])
        self.assertEqual(limits[1], recorder.DEADLINE)

    def test_the_widevine_copy_is_recorded(self):
        for own in (False, True):
            for entry in (APART, ALONE):
                self.source.own, self.resolved["s1"] = own, entry
                rec_id = self.start(entry=entry)
                first = int(self.clock.now) // 4
                self.poll(rec_id)
                self.go(rec_id, 12)
                rec = self.store.get(rec_id)
                self.assertEqual((rec["copy"], rec["systems"], rec["key_ids"], [track["id"] for track in rec["tracks"]]),
                                 ("widevine", ["widevine"], [KID], ["a0", "v0", "v1"]))
                self.assertEqual(self.names(rec_id), ["hd-%d.mp4" % n for n in range(first - 3, first + 3)])
                self.assertEqual(self.names(rec_id, "a0"), ["en-%d.mp4" % n for n in range(first - 3, first + 3)])
                rows = self.rows(rec_id)
                self.assertEqual([row["discontinuity"] for row in rows], [False] * 6)
                text = hls.media(rows, "widevine", True, lambda name: name, rec["tracks"][1]["target"])
                self.assertEqual((text.count("#EXT-X-KEY"), LINE in text, text.count("#EXT-X-MAP")), (1, True, 1))
                self.assertRaises(ValueError, hls.media, rows, "fairplay", True, str)
                self.recorders.stop(rec_id)

    def test_one_manifest_a_poll_whatever_the_number_of_tracks(self):
        rec_id = self.start()
        self.poll(rec_id)
        before = self.source.reads
        self.go(rec_id, 8)
        self.assertEqual(self.source.reads - before, 2)

    def test_an_advert(self):
        rec_id = self.start()
        self.poll(rec_id)
        now = int(self.clock.now)
        self.source.text = mpd(program(now // 4 - 3, 3), advert(now, 2), program(now // 4 + 2, 1, start=now + 8))
        self.go(rec_id, 12)
        self.assertEqual(self.names(rec_id)[3:], ["ad-low-1.mp4", "ad-low-2.mp4", "hd-%d.mp4" % (now // 4 + 2)])
        text = hls.media(self.rows(rec_id), "widevine", True, lambda name: name)
        self.assertEqual((text.count("DISCONTINUITY\n"), text.count("METHOD=NONE"), text.count("CTR"), text.count("#EXT-X-MAP")), (2, 1, 2, 3))

    def test_a_restart_goes_on_at_the_next_segment(self):
        rec_id = self.start()
        first = int(self.clock.now) // 4 - 3
        self.poll(rec_id)
        self.go(rec_id, 8)
        self.recorders.close()
        self.clock.now += 11
        self.recorders = self.make()
        self.recorders.resume_all()
        self.poll(rec_id)
        self.go(rec_id, 4)
        self.assertEqual(self.names(rec_id), ["hd-%d.mp4" % n for n in range(first, int(self.clock.now) // 4)])
        self.assertEqual([row["discontinuity"] for row in self.rows(rec_id)], [False] * len(self.rows(rec_id)))

    def test_the_ending_beside_another_recording_is_kept_the_same_way(self):
        """A segment that does not come holds the other one up; the key data is in the init segment only."""
        began, manifest = int(self.clock.now), self.source.dash
        self.source.dash = lambda: manifest().replace(DATA, "")
        one, two = (self.recorders.start(owner, CHANNEL, PROVIDER, APART, "s1", self.clock.now + seconds, {"start": n, "title": "Show"})[0]["id"]
                    for n, (owner, seconds) in enumerate((("pat", 20), ("sam", 600)), 1))
        self.poll(one)
        self.source.broken = {"hd-%d.mp4" % (began // 4 + 1)}
        for _ in range(6):
            self.clock.now += 4
            reader_of(self.recorders, two).poll_once()
        self.assertEqual(self.state(one)[0], "done")
        rows = self.rows(one)
        self.assertEqual(self.names(one), ["hd-%d.mp4" % (began // 4 + n) for n in (-3, -2, -1, 0, 2, 3, 4)])
        self.assertEqual([row["discontinuity"] for row in rows], [False] * 4 + [True, False, False])
        self.assertEqual({tuple(row["keys"]) for row in rows}, {(LINE,)})
        self.assertEqual(self.names(two), self.names(one)[:4])      # it still waits

    def test_an_old_manifest_does_not_fill_in_for_a_segment_that_does_not_come(self):
        rec_id = self.start()
        first = int(self.clock.now) // 4 - 3
        self.poll(rec_id)
        self.source.broken = {"hd-%d.mp4" % (first + 3)}
        self.go(rec_id, 8)
        self.source.text = mpd(program(first - 60, 6))      # from a cache
        self.go(rec_id, 4)
        self.source.text, self.source.broken = None, set()
        self.go(rec_id, 4)
        self.assertEqual(self.names(rec_id), ["hd-%d.mp4" % n for n in range(first, first + 7)])

    def test_segments_lost_in_a_long_outage_leave_a_mark(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.clock.now += 200
        self.poll(rec_id)
        self.poll(rec_id)
        self.assertEqual([row["discontinuity"] for row in self.rows(rec_id)][3:5], [True, False])

    def test_an_address_that_ends_is_asked_for_again(self):
        rec_id = self.start()
        self.poll(rec_id)
        asked = self.source.asked
        self.source.expired = {1}
        self.go(rec_id, 4)      # refused
        self.source.session = 2
        self.go(rec_id, 8)
        self.assertGreater(self.source.asked, asked)
        self.assertEqual([row["discontinuity"] for row in self.rows(rec_id)], [False] * 6)

    def test_a_track_that_is_stuck_does_not_slow_the_others(self):
        self.source.own = True
        rec_id = self.start()
        self.poll(rec_id)
        self.source.broken = {"en-%d.mp4" % (int(self.clock.now) // 4 + 1)}
        self.go(rec_id, 240)
        rows = self.rows(rec_id)
        self.assertEqual(len(rows), 63)
        self.assertFalse(any(row["discontinuity"] for row in rows))

    def test_a_restart_during_an_advert(self):
        """The manifest names no protected period then, so no track is known until the program is back."""
        rec_id = self.start()
        self.poll(rec_id)
        self.recorders.close()
        now = int(self.clock.now)
        self.source.text = mpd(advert(now, 3))
        self.recorders = self.make()
        self.recorders.resume_all()
        self.go(rec_id, 12)
        self.assertEqual(self.store.get(rec_id)["state"], "recording")
        self.source.text = mpd(program(now // 4 - 3, 3), advert(now, 3), program(now // 4 + 3, 1, start=now + 12))
        self.go(rec_id, 60)
        self.assertEqual(self.names(rec_id)[3:], ["ad-low-1.mp4", "ad-low-2.mp4", "ad-low-3.mp4", "hd-%d.mp4" % (now // 4 + 3)])

    def test_a_restart_with_a_level_gone(self):
        rec_id = self.start()
        self.poll(rec_id)
        self.recorders.close()
        self.recorders = self.make()
        self.recorders.resume_all()
        whole = self.source.dash
        self.source.dash = lambda: whole().replace(SD, "")
        self.go(rec_id, 12)
        self.assertEqual((len(self.rows(rec_id)), len(self.rows(rec_id, "v1"))), (6, 3))

    def test_the_key_data_comes_from_the_init_segment(self):
        self.source.text = mpd(program(int(self.clock.now) // 4 - 3, 3, protection("")))
        rec_id = self.start()
        self.poll(rec_id)
        self.assertEqual(self.rows(rec_id)[0]["keys"], [LINE])

    def test_a_level_without_key_data_does_not_stop_the_others(self):
        whole, call = self.source.dash, self.source.__call__
        self.source.dash = lambda: whole().replace(DATA, "")
        rec_id = self.start()
        self.recorders._fetch = lambda url, provider, binary: (200, b"sd init", url) if "/sd-init-" in url else call(url, provider, binary)
        self.poll(rec_id)
        self.go(rec_id, 12)
        self.assertEqual([len(self.rows(rec_id, track)) for track in ("a0", "v0", "v1")], [6, 6, 0])

    def test_an_old_manifest_after_a_restart_repeats_nothing(self):
        rec_id = self.start()
        first = int(self.clock.now) // 4 - 3
        self.poll(rec_id)
        self.go(rec_id, 12)
        self.recorders.close()
        self.recorders = self.make()
        self.recorders.resume_all()
        self.source.text = mpd(program(int(self.clock.now) // 4 - 7, 6))    # one segment behind
        self.poll(rec_id)
        self.source.text = None
        self.poll(rec_id)
        self.go(rec_id, 8)
        self.assertEqual(self.names(rec_id), ["hd-%d.mp4" % n for n in range(first, first + 8)])

    def test_a_clock_set_back_is_followed(self):
        rec_id = self.start()
        self.poll(rec_id)
        whole = self.source.dash
        self.source.dash = lambda: whole().replace("1970-01-01T00:00:00Z", "1969-12-31T23:00:00Z")
        self.go(rec_id, 60)
        rows = self.rows(rec_id)
        self.assertGreater(len(rows), 10)
        self.assertEqual([i for i, row in enumerate(rows) if row["discontinuity"]], [3])

    def test_a_new_period_listed_alone_leaves_a_mark(self):
        rec_id = self.start()
        self.poll(rec_id)
        now = int(self.clock.now)
        self.source.text = mpd(program(0, 2, start=now).replace('presentationTimeOffset="%d"' % (now * 60000), "").replace(
            'presentationTimeOffset="%d"' % (now * 48000), ""))
        with mock.patch.object(self.store, "append", side_effect=OSError("full")), self.assertLogs("coax.recordings", "WARNING"):
            self.go(rec_id, 4)      # tried again after a row that could not be written
        self.go(rec_id, 8)
        self.assertEqual([[row["discontinuity"] for row in self.rows(rec_id, track)] for track in ("v0", "a0")],
                         [[False] * 3 + [True, False]] * 2)

    def test_a_source_that_keeps_little_does_not_hold_the_recording_up(self):
        """Segments known only by their length: one that never comes, then an outage longer than the source keeps them."""
        template = '<SegmentTemplate duration="4" startNumber="0" initialization="$RepresentationID$-init-17.mp4" media="$RepresentationID$-$Number$.mp4"/>'
        self.source.dash = lambda: mpd('<Period start="PT0S">%s%s</Period>' % (
            group("video", VIDEO, template, protection()), group("audio", AUDIO, template, protection()))).replace("<MPD ", '<MPD timeShiftBufferDepth="PT60S" ')
        call, lost = self.source.__call__, int(self.clock.now) // 4 + 2

        def fetch(url, provider, binary):
            number = url.partition("?")[0].rpartition("-")[2].partition(".")[0]
            gone = binary and "-init-" not in url and (int(number) == lost or int(number) * 4 < self.clock.now - 60)
            return (404, b"", url) if gone else call(url, provider, binary)
        self.recorders._fetch = fetch
        rec_id = self.begin(3600)[0]["id"]
        self.go(rec_id, 1200)
        self.clock.now += 180
        self.go(rec_id, 600)
        rows = self.rows(rec_id)
        self.assertGreater(len(rows), 350)
        self.assertEqual(len(set(self.names(rec_id))), len(rows))

    def test_which_copy(self):
        def copy(entry=APART):
            return recorder.source_copy(PROVIDER, entry, self.source, self.source, self.clock)
        self.assertEqual(copy(), ("%s/1/live.mpd?t=%s" % (CDN, TOKEN), "widevine"))
        self.source.own = True
        self.assertEqual(copy(), (None, "widevine"))
        self.source.keys = {}
        self.assertEqual(copy()[1], "shared")       # FairPlay's stream has both keys after all
        self.source.keys, self.source.dash_down = {0: both()[:1]}, True
        for entry in (APART, ALONE):                # never Apple's copy because of a hiccup
            self.assertRaises(drmrelay.RelayError, copy, entry)
        self.source.expired = {1}
        self.source.dash_down = False
        self.source.own = False
        self.assertRaises(recorder.Refused, copy)
        self.source.expired = set()
        self.source.text = mpd(program(0, 3)).replace("SegmentTemplate", "SegmentList")
        self.assertEqual(copy()[1], "fairplay")     # a form coax cannot read
        self.assertRaises(ValueError, copy, ALONE)
        self.source.dash_down, self.source.text = False, mpd(advert(0, 3))
        for text in (mpd(advert(0, 3)), mpd(program(0, 1).replace('r="0"/>', 'r="0"/>').replace("<S ", "<X ")), "<html><p>busy</p></html>", "busy"):
            self.source.text = text                 # a break, nothing listed yet, an error page: no answer
            for entry in (APART, ALONE):
                self.assertRaises(recorder.Refused, copy, entry)
        self.source.text = mpd(program(0, 3, protection("")))
        self.assertEqual(copy()[1], "widevine")
        self.source.bare = True                     # no data for the key anywhere
        self.assertEqual(copy()[1], "fairplay")
        self.assertRaises(ValueError, copy, ALONE)

    def test_streams_that_can_play_everywhere_are_tried_first(self):
        fairplay = {key: value for key, value in ENTRY.items() if key != "widevine"}
        self.assertEqual([recorder.reach((0, None, None, PROVIDER, entry)) for entry in (ENTRY, APART, ALONE, fairplay)], [0, 1, 1, 2])


if __name__ == "__main__":
    unittest.main()
