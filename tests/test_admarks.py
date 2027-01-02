"""The marks on a channel's announced ads (app/engine/admarks.py)."""
import base64
import copy
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parent.parent / "app" / "engine"
sys.path.insert(0, str(ENGINE))
try:
    import admarks
    import aslots
    import captions
finally:
    sys.path.remove(str(ENGINE))

VIDEO, CUES, PMT = 0x100, 0x101, 0x1000


def packet(pid, payload, start=True, count=0, rai=False):
    fill = 184 - len(payload)
    field = b""
    if fill or rai:
        field = bytes([fill - 1]) + (bytes([0x40 if rai else 0]) + b"\xff" * (fill - 2) if fill > 1 else b"")
    return bytes([0x47, (0x40 if start else 0) | pid >> 8, pid & 255, (0x30 if field else 0x10) | count]) + field + payload


def section(body):
    return body + aslots._crc(body).to_bytes(4, "big")


def tables(video=0x1B):
    pat = section(bytes([0, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xE0 | PMT >> 8, PMT & 255]))
    es = bytes([video, 0xE0 | VIDEO >> 8, VIDEO & 255, 0xF0, 0, 0x86, 0xE0 | CUES >> 8, CUES & 255, 0xF0, 0])
    pmt = section(bytes([2, 0xB0, 13 + len(es), 0, 1, 0xC1, 0, 0, 0xE0 | VIDEO >> 8, VIDEO & 255, 0xF0, 0]) + es)
    return packet(0, b"\0" + pat) + packet(PMT, b"\0" + pmt)


def caption(text):
    """The SEI message with these CEA-608 characters, two at most, as roll-up captions send them."""
    cc = bytes([0xFC, *text.encode().ljust(2, b"\x80")])
    body = b"\xb5\0\x31GA94\x03\x41\xff" + cc + b"\xff"
    return b"\0\0\1\6\4" + bytes([len(body)]) + body + b"\x80"


def picture(seconds, key=True, more=b""):
    t = round(seconds * 90000) % (1 << 33)
    stamp = bytes([0x21 | t >> 29 & 14, t >> 22 & 255, 1 | t >> 14 & 254, t >> 7 & 255, 1 | t << 1 & 254])
    es = b"\0\0\0\1\x09\xf0" + (b"\0\0\0\1\x67abc" if key else b"") + more + b"\0\0\1" + (b"\x65" if key else b"\x41") + b"slice"
    return packet(VIDEO, b"\0\0\1\xe0\0\0\x80\x80\5" + stamp + es, rai=key)


def splice_insert(at, length=None, out=True, ident=7):
    body = ident.to_bytes(4, "big") + bytes([0x7F, (0x80 if out else 0) | 0x40 | (0x20 if length else 0) | 0x0F])
    body += (0xFE << 32 | round(at * 90000)).to_bytes(5, "big") if at is not None else b"\x7f"
    if length:
        body += (0xFE << 32 | round(length * 90000)).to_bytes(5, "big")
    body += b"\0\1\0\0"
    head = bytes([0, 0, 0, 0, 0, 0, 0, 0xFF, 0xF0 | len(body) >> 8, len(body) & 255, 5])
    whole = head + body + b"\0\0"
    return section(bytes([0xFC, 0x30, len(whole) + 4]) + whole)


def cue(*args, **more):
    return packet(CUES, b"\0" + splice_insert(*args, **more))


def marks(data):
    """The mark of each picture, None where there is none."""
    out = []
    for i in range(0, len(data), 188):
        p = data[i:i + 188]
        if (p[1] & 31) << 8 | p[2] != VIDEO:
            continue
        payload = p[5 + p[4]:] if p[3] & 0x20 else p[4:]
        if p[1] & 0x40:
            out.append(b"")
        out[-1] += payload
    found = [re.search(re.escape(admarks.UUID) + rb"(\{.*?\})\x80", x) for x in out]
    return [f and json.loads(f[1]) for f in found]


class ScteTests(unittest.TestCase):
    def left(self, m):
        return [x and x.get("left") for x in m]

    def test_the_ads_of_the_cue_track_are_marked_until_they_end(self):
        m = admarks.Marks()
        data = tables() + picture(100) + cue(104, 30) + b"".join(picture(t) for t in (102, 104, 120, 133, 134, 136))
        self.assertEqual(self.left(marks(m.put(data))), [None, None, 30.0, 14.0, 1.0, None, None])

    def test_a_break_without_a_length_ends_with_its_message(self):
        m = admarks.Marks()
        got = marks(m.put(tables() + cue(104) + picture(105) + cue(110, out=False) + picture(106) + picture(111)))
        self.assertEqual(got, [{"ad": "7"}, {"ad": "7", "left": 4.0}, None])

    def test_a_break_that_never_ends_is_let_go(self):
        m = admarks.Marks()
        got = marks(m.put(tables() + cue(104) + picture(105) + picture(104 + admarks.MOST + 1)))
        self.assertEqual(got, [{"ad": "7"}, None])

    def test_the_clock_can_wrap_in_a_break(self):
        top = (1 << 33) / 90000
        got = marks(admarks.Marks().put(tables() + cue(top - 10, 30) + picture(top - 5) + picture(5)))
        self.assertEqual([round(x) for x in self.left(got)], [25, 15])

    def test_a_long_break_with_a_known_end_is_marked_to_it(self):
        m = admarks.Marks()
        got = self.left(marks(m.put(tables() + cue(100, 900) + b"".join(picture(t) for t in range(101, 1002, 100)))))
        self.assertEqual((got[0], got[8], got[9]), (899.0, 99.0, None))

    def test_only_keyframes_and_the_first_picture_of_a_segment_are_marked(self):
        data = tables() + cue(100, 30) + picture(101, False) + picture(102, False) + picture(103)
        self.assertEqual([bool(x) for x in marks(admarks.Marks().put(data, 5))], [True, False, True])
        self.assertEqual([bool(x) for x in marks(admarks.Marks().put(data))], [False, False, True])

    def test_what_is_marked_or_not_h264_stays_as_it_is(self):
        for data in (tables(0x24) + cue(100, 30) + picture(101), b"\0\0\0\x18styp" + bytes(20)):
            self.assertEqual(admarks.Marks().put(data), data)
        once = admarks.Marks().put(tables() + cue(100, 30) + picture(101))
        self.assertEqual(admarks.Marks().put(once), once)

    def test_the_counter_of_the_packets_after_a_mark_still_fits(self):
        p = bytearray(picture(101))
        p[3] = p[3] & 0xF0 | 14
        out = admarks.Marks().put(tables() + cue(100, 30) + bytes(p))[3 * 188:]
        self.assertEqual([out[i + 3] & 15 for i in range(0, len(out), 188)], [(14 + k) % 16 for k in range(17)])
        self.assertTrue(all(out[i] == 0x47 for i in range(0, len(out), 188)))

    def test_a_picture_that_does_not_begin_its_pes_is_left_alone(self):
        p = picture(101)
        data = tables() + cue(100, 30) + p.replace(b"\0\0\0\1\x09\xf0", b"tail99")
        self.assertEqual(admarks.Marks().put(data), data)

    def test_cues_on_another_clock_than_the_video_mark_nothing(self):
        m = admarks.Marks()
        m.put(tables() + picture(990) + cue(1000, 60))
        self.assertEqual(marks(m.put(b"".join(picture(t) for t in range(1, 1062, 60)))), [None] * 18)
        m = admarks.Marks()
        m.put(tables() + picture(10) + cue(7200, 60))
        self.assertEqual(marks(m.put(b"".join(picture(t) for t in range(60, 7270, 60)))), [None] * 121)

    def test_a_reconnect_that_sends_video_again_keeps_the_ad(self):
        m = admarks.Marks()
        m.put(tables() + cue(100, 60) + picture(125))
        self.assertEqual(marks(m.put(picture(104) + picture(126))), [{"ad": "7", "left": 56.0}, {"ad": "7", "left": 34.0}])

    def test_a_mark_of_the_bridge_in_the_piece_that_comes_next(self):
        once = admarks.Marks().put(tables() + cue(100, 30) + picture(101) + picture(102))
        for cut in range(188, len(once), 188):
            m = admarks.Marks()
            got = m.put(once[:cut])
            self.assertEqual(got + m.put(m.held + once[cut:]), once, cut)

    def test_a_stream_in_small_pieces_is_marked_as_in_one(self):
        data = tables() + cue(100, 30) + b"".join(picture(t) + packet(VIDEO, b"x" * 184, False) for t in range(98, 134, 2))
        whole = admarks.Marks().put(data)
        for size in (1, 2, 3, 7):
            m, out, held = admarks.Marks(), b"", b""
            for i in range(0, len(data), size * 188):
                out += m.put(held + data[i:i + size * 188])
                held = m.held
            self.assertEqual(out + held, whole, size)

    def test_the_mark_goes_before_the_first_slice_wherever_that_is(self):
        """Behind the parameters and the buffering period message, which has to be the first of a picture's."""
        head = b"\0\0\0\1\x09\xf0\0\0\0\1\x67" + b"s" * 150 + b"\0\0\0\1\x68pp\0\0\1\x06\0\x03bbb\x80"
        for more in range(0, 200):
            es = head + b"m" * more + b"\0\0\0\1\x65slice" + b"d" * 300
            first = packet(VIDEO, picture(101)[-184:][picture(101)[-184:].index(b"\0\0\1\xe0"):][:14] + es[:170], rai=False)
            rest = es[170:]
            data = first + b"".join(packet(VIDEO, rest[k:k + 184], False, 1 + k // 184) for k in range(0, len(rest), 184))
            whole = tables() + cue(100, 30) + data
            m = admarks.Marks()
            m.of = {1: []}
            out = m.put(whole, 1)
            body = b"".join(out[i + (5 + out[i + 4] if out[i + 3] & 0x20 else 4):i + 188] for i in range(0, len(out), 188)
                            if (out[i + 1] & 31) << 8 | out[i + 2] == VIDEO)
            at = body.index(admarks.UUID)
            self.assertLess(body.index(b"bbb\x80"), at)
            self.assertLess(at, body.index(b"\x65slice"))
            sei = body[at - 7:body.index(b"}\x80") + 2]
            self.assertEqual(body.replace(sei, b"")[14:], es)
            counts = [out[i + 3] & 15 for i in range(0, len(out), 188) if (out[i + 1] & 31) << 8 | out[i + 2] == VIDEO]
            self.assertEqual(counts, [k % 16 for k in range(len(counts))])

    def test_transcode_observes_input_without_making_an_output_timeline(self):
        seen = []
        m = admarks.Marks(observe=seen.append)
        stream = tables() + cue(100, 30) + picture(101)
        m.scan(stream)
        self.assertEqual(seen, ["ts-scte35"])
        m.scan(admarks.Marks().put(stream))
        self.assertEqual(seen, ["ts-scte35", "sei"])
        self.assertFalse(m.ads)
        self.assertFalse(getattr(m, "held", b""))

    def test_transcode_skips_ordinary_packets_but_finds_late_split_cue(self):
        m = admarks.Marks()
        m.note("hls-cue")
        padding = packet(0x1fff, b"x" * 184, start=False) * 5000
        self.assertEqual(list(m._scan_offsets(padding + picture(101))), [len(padding)])
        m.scan(tables())
        m._head = lambda *args: self.fail("assembled an unmarked picture")
        m.scan(picture(101) + padding)
        cue_bytes = splice_insert(104, 30)
        m.scan(packet(CUES, b"\0" + cue_bytes[:7]))
        m.scan(padding + packet(CUES, cue_bytes[7:], start=False) + padding)
        self.assertEqual(m.seen, {"hls-cue", "ts-scte35"})

    def test_a_keyframe_that_only_a_recovery_point_tells(self):
        for more, is_key in ((b"\x06\x04\x02ab\x06\x01\x84\x80", True), (b"\x06\x04\x02\x06\x06\x80", False)):
            p = picture(101, False).replace(b"\0\0\1\x41slice", b"\0\0\1" + more + b"\0\0\1\x41s")
            p = p[:4] + bytes([p[4] - (len(p) - 188)]) + p[5:6] + p[6 + len(p) - 188:]
            self.assertEqual(bool(marks(admarks.Marks().put(tables() + cue(100, 30) + p))[0]), is_key)

    def test_a_cancelled_ad_and_one_that_starts_before_any_video(self):
        m = admarks.Marks()
        said = bytearray(splice_insert(104, 30)[:-4])
        said[18] |= 0x80
        m.put(tables() + picture(100) + cue(104, 30) + packet(CUES, b"\0" + section(bytes(said))))
        self.assertEqual(marks(m.put(picture(110))), [None])
        said[14:18] = (7).to_bytes(4, "big")
        self.assertEqual(marks(admarks.Marks().put(tables() + cue(None, 30) + packet(CUES, b"\0" + section(bytes(said))) + picture(100))), [None])
        self.assertEqual(self.left(marks(admarks.Marks().put(tables() + cue(None, 30) + picture(100) + picture(110)))), [30.0, 20.0])

    def test_a_long_id_that_is_not_ascii(self):
        m = admarks.Marks()
        m.of = {0: [(0.0, 60.0, "\u00e9" * 50 + "break-1" * 20)]}
        self.assertEqual(marks(m.put(tables() + picture(100), 0)), [{"ad": ("break-1" * 20)[:64], "left": 60.0}])

    def test_the_place_in_a_segment_with_and_without_its_marks(self):
        data = tables() + cue(100, 60) + b"".join(picture(t, t % 2 == 1) + packet(VIDEO, b"x" * 184, False) for t in range(101, 107))
        m = admarks.Marks()
        out = m.put(data, 5)
        self.assertEqual(len(out), len(data) + 3 * admarks.MARK)
        for at in range(0, len(data), 188):
            there = m.marked(5, at)
            self.assertEqual((m.plain(5, there), out[there + 4:there + 24] == data[at + 4:at + 24] or at in m.cuts[5]), (at, True))
        for at in range(0, len(out), 188):      # what was sent is never skipped to, only sent again from the mark's start
            self.assertLessEqual(m.marked(5, m.plain(5, at)), at)

    def test_a_restart_in_a_break_of_the_cue_track(self):
        m = admarks.Marks()
        m.put(tables() + picture(98) + cue(100, 60), 1)
        again = admarks.Marks(json.loads(json.dumps(m.keep())))
        self.assertEqual(again.put(picture(104), 2), m.put(picture(104), 2))
        self.assertEqual(self.left(marks(again.put(picture(110), 3))), [50.0])

    def test_what_another_version_kept_is_ignored(self):
        for kept in ([1], 5, [{"x": []}, 1, None], [{}, 1, None, 5, [], [1, 2, 3], False], {"a": 1}):
            self.assertEqual(admarks.Marks(kept).put(tables() + picture(1)), tables() + picture(1))

    def test_segmentation_messages(self):
        def said(kind, length=None, cancelled=False):
            d = b"CUEI" + (9).to_bytes(4, "big")
            d += b"\xff" if cancelled else b"\x7f" + bytes([0xFF if length else 0xBF]) + (round(length * 90000).to_bytes(5, "big") if length else b"")
            d += b"" if cancelled else bytes([0, 0, kind, 1, 1])
            body = (0xFE << 32 | 104 * 90000).to_bytes(5, "big")
            whole = bytes([0, 0, 0, 0, 0, 0, 0, 0xFF, 0xF0, len(body), 6]) + body + (len(d) + 2).to_bytes(2, "big") + bytes([2, len(d)]) + d
            return section(bytes([0xFC, 0x30, len(whole) + 4]) + whole)
        self.assertEqual(admarks.splice(said(0x30, 30))[:4], (True, 104 * 90000, 30.0, "9"))
        self.assertEqual(admarks.splice(said(0x34))[:3], (True, 104 * 90000, None))
        self.assertEqual(admarks.splice(said(0x31))[0], False)
        self.assertIsNone(admarks.splice(said(0x10, 1800)))
        self.assertEqual(admarks.splice(said(0x30, 30, True))[::4], (False, "cancel"))
        self.assertEqual([admarks._is_ad("0x" + said(k, 60).hex()) for k in (0x30, 0x10, 0x31)], [True, False, False])
        self.assertTrue(admarks._is_ad("0xFC30"), "cut short: nobody knows")

    def test_real_messages(self):
        # DirecTV's A&E: a splice_insert. The second is cut short.
        said = admarks.splice(base64.b64decode("/DAzAAAAAAAAAP/wFAWMim5Uf+//iO2Lrf4Ae6DOAAEAAAAOAQxDVUVJUN84MDcqMTHe7v/A"))
        self.assertEqual((said[0], round(said[2], 1), said[4]), (True, 90.0, "insert"))
        self.assertIsNone(admarks.splice(base64.b64decode("/DAzAAAAAAAAAP/wFAWM")))
        self.assertIsNone(admarks.splice(b""))


class QuietTests(unittest.TestCase):
    """The ads that only the captions tell of: they stop."""
    TALK = "THE BEARS HAVE THE BALL ON THEIR OWN TWENTY AND IT IS THIRD DOWN. " * 4

    def said(self, m, text, at):
        """The pictures of these words, and when they are over."""
        data = b"".join(picture(at + k * 0.1, k % 20 == 0, caption(text[2 * k:2 * k + 2])) for k in range((len(text) + 1) // 2))
        return marks(m.put(data)), at + (len(text) + 1) // 2 * 0.1

    def silence(self, m, at, seconds):
        """The seconds of it that are marked."""
        got = marks(m.put(b"".join(picture(at + k, more=caption("")) for k in range(seconds))))
        return [k for k, x in enumerate(got) if x], got

    def start(self, end="AND THAT IS THE GAME."):
        m = admarks.Marks()
        m.put(tables())
        got, at = self.said(m, self.TALK + end, 100)
        self.assertFalse(any(got))
        return m, at

    def test_a_long_silence_is_ads_until_the_next_words(self):
        m, at = self.start()
        on, got = self.silence(m, at, 100)
        self.assertEqual((on[0], on[-1]), (30, 99))
        self.assertEqual(set(got[50]), {"ad"}, "nobody knows when it ends")
        self.assertEqual(len({x["ad"] for x in got if x}), 1)
        self.assertFalse(any(self.said(m, "WELCOME BACK TO THE SHOW.", at + 100)[0]))

    def test_a_silence_is_ads_sooner_when_the_host_said_so(self):
        for said in ("WE'LL BE RIGHT BACK.", "STILL TO COME, THE WEATHER.", "HE JOINS US NEXT."):
            m, at = self.start(said)
            self.assertEqual(self.silence(m, at, 60)[0][0], 8, said)

    def test_what_led_to_a_break_leads_to_no_second_one(self):
        m, at = self.start("WE'LL BE RIGHT BACK.")
        self.assertEqual(self.silence(m, at, 90)[0][0], 8)
        _, at = self.said(m, "WELCOME BACK. SECOND QUARTER HERE IN CHICAGO.", at + 90)
        self.assertEqual(self.silence(m, at, 40)[0][0], 30)

    def test_lost_video_is_no_silence(self):
        for said, lost, n in (("COMING UP, THE WEATHER.", 10, None), ("COMING UP, THE WEATHER.", 10, 7), ("AND THAT IS IT.", 28, None)):
            m, at = self.start(said)
            got = marks(m.put(b"".join(picture(at + lost + k, more=caption("")) for k in range(7)), n))
            self.assertEqual(got, [None] * 7, said)

    def test_a_program_without_captions_is_left_alone(self):
        m = admarks.Marks()
        m.put(tables())
        self.assertEqual(self.silence(m, 100, 200)[0], [], "none at all")
        _, at = self.said(m, "A FEW WORDS.", 300)
        self.assertEqual(self.silence(m, at, 200)[0], [], "next to none")
        m, at = self.start()
        self.assertEqual(self.silence(m, at, 1000)[0][-1], 299, "they stopped for good")

    def test_the_words_are_read_in_the_order_they_are_shown(self):
        m = captions.Quiet()
        text = self.TALK + "WE'LL BE RIGHT BACK."
        shown = [text[k:k + 2].encode().ljust(2, b"\0") for k in range(0, len(text), 2)]
        order = [k for g in range(0, len(shown), 4) for k in (g + 3, g + 1, g, g + 2) if k < len(shown)]
        at = 0
        for k in order:
            m.put((k - at) * 0.1, shown[k])
            at = k
        for _ in range(9):
            quiet = m.put(1.0, b"")
        self.assertTrue(quiet)

    def test_the_channels_own_word_goes_first(self):
        m, at = self.start("WE'LL BE RIGHT BACK.")
        m.put(cue(at + 5, 60))
        on, got = self.silence(m, at, 80)
        self.assertEqual(on, list(range(5, 65)), "the captions that are late after it are no more ads")
        self.assertTrue(all("left" in got[k] for k in on))

    def test_the_bridges_marks_go_first(self):
        m, at = self.start("WE'LL BE RIGHT BACK.")
        theirs = admarks.Marks()
        data = theirs.put(tables() + cue(at, 55) + b"".join(picture(at + k) for k in range(55)))
        self.assertEqual(sum(map(bool, marks(data))), 55)
        self.assertEqual(m.put(data), data)
        self.assertEqual(self.silence(m, at + 55, 20)[0], [], "captions come late after a break")

    def test_an_announced_break_in_a_program_without_captions(self):
        m, at = self.start()
        self.silence(m, at, 400)
        m.put(cue(at + 400, 60))
        self.assertEqual(self.silence(m, at + 400, 200)[0], list(range(60)))

    def test_ads_put_in_that_each_begin_their_clock_anew(self):
        m, _ = self.start()
        on = [k for ad in range(5) for k, x in enumerate(marks(m.put(b"".join(picture(10 + s) for s in range(15)), ad)), 15 * ad) if x]
        self.assertIn(on[0], range(30, 37), "a step to another clock counts for nothing")
        self.assertEqual(on, list(range(on[0], 75)), "without a gap")

    def test_segments_numbered_anew_in_a_silence(self):
        m, at = self.start()
        self.silence(m, at, 40)
        m.anew()
        m.put(tables())
        self.assertEqual(len(self.silence(m, at + 40, 20)[0]), 20)

    def test_a_restart_that_sends_the_program_again(self):
        m, at = self.start("WE'LL BE RIGHT BACK.")
        self.silence(m, at, 40)
        again = admarks.Marks(json.loads(json.dumps(m.keep())))
        self.assertEqual(self.silence(again, at - 5, 10)[0], [])

    def test_words_that_only_look_like_the_hosts(self):
        for said in ("THE TOWN IS NEXT TO THE RIVER.", "HE PLAYS RIGHT BACK FOR SPAIN.", "AFTER THIS THEY MOVED TO OHIO.", "SHE WILL BE BACK ON MONDAY."):
            self.assertIsNone(captions.HINT.search(said), said)

    def test_only_whole_captions_of_the_first_field_are_read(self):
        whole = caption("HI")
        self.assertEqual(captions.words(captions.pairs(whole)), "HI")
        self.assertEqual(captions.pairs(whole.replace(b"\xfcHI", b"\xfdHI")), b"", "the second field")
        for k in range(len(whole)):
            captions.pairs(whole[:k])

    def test_another_clock_and_a_restart_in_the_silence(self):
        m, at = self.start()
        self.silence(m, at, 20)
        for x in (admarks.Marks(json.loads(json.dumps(m.keep()))), m):
            on, _ = self.silence(x, 5000, 30)
            self.assertIn(on[0], (10, 11, 12))
        self.assertFalse(any(self.said(m, "HELLO AGAIN.", 5030)[0]))


class PlaylistTests(unittest.TestCase):
    def read(self, text, m=None, first=0, each=6.0):
        lines = text.split("\n")
        segs = [{"n": first + k, "d": each} for k in range(sum(1 for x in lines if x and x[0] != "#"))]
        m = m or admarks.Marks()
        m.playlist(lines, segs)
        return m, {n: [a[1] for a in ads] for n, ads in m.of.items()}

    def test_cue_tags(self):
        for tag, left in (("#EXT-X-CUE-OUT:12.0", 12.0), ("#EXT-X-CUE-OUT:DURATION=12", 12.0), ("#EXT-X-CUE-OUT", None)):
            _, got = self.read("a\n%s\nb\nc\n#EXT-X-CUE-IN\nd" % tag)
            self.assertEqual(got, {0: [], 1: [left], 2: [left and left - 6], 3: []}, tag)

    def test_joined_in_the_middle_of_a_break(self):
        for tag in ("#EXT-X-CUE-OUT-CONT:18/30", "#EXT-X-CUE-OUT-CONT:ElapsedTime=18,Duration=30,SCTE35=/DA=",
                    "#EXT-X-CUE-OUT-CONT:SCTE35=/DA=,Duration=30,ElapsedTime=18"):
            self.assertEqual(self.read("%s\na\nb\nc" % tag)[1], {0: [12.0], 1: [6.0], 2: []}, tag)

    def test_a_break_goes_on_after_its_tag_has_left_the_playlist(self):
        m, _ = self.read("#EXT-X-CUE-OUT:30\na\nb")
        self.assertEqual(self.read("b\nc\nd", m, 1)[1], {1: [24.0], 2: [18.0], 3: [12.0]})

    def test_a_date_range_starts_inside_a_segment_and_can_be_cut_short_later(self):
        # The shape Fox's channels send.
        out = '#EXT-X-DATERANGE:ID="1-22",START-DATE="2026-12-27T19:12:03.500Z",PLANNED-DURATION=20,SCTE35-OUT=0xFC30'
        text = "#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:00.000Z\n" + out + "\na\nb\nc\nd\ne"
        m, _ = self.read(text)
        self.assertEqual([[round(a[0], 1) for a in m.of[n]] for n in range(5)], [[3.5], [-2.5], [-8.5], [-14.5], []])
        self.assertAlmostEqual(m.of[1][0][1], 17.5)
        ended = out.replace("PLANNED-DURATION=20", 'DURATION=8').replace("OUT=", "IN=")
        self.read(text.replace(out, out + "\n" + ended), m)
        self.assertEqual([len(m.of[n]) for n in range(5)], [1, 1, 0, 0, 0])

    def test_the_ads_of_a_break_count_as_one(self):
        ads = "".join('#EXT-X-DATERANGE:ID="%d",START-DATE="2026-12-27T19:12:%02d.000Z",DURATION=%s,SCTE35-OUT=0xFC30\n' % (i, at, length)
                      for i, at, length in ((1, 6, 6), (2, 12, 11.5), (3, 24, 6), (4, 40, 5)))
        m, _ = self.read("#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:00.000Z\n" + ads + "a\nb\nc\nd\ne\nf")
        self.assertEqual([[round(a[1]) for a in m.of[n]] for n in range(6)], [[], [24], [18], [12], [6], []])
        m = admarks.Marks()
        m.put(tables() + cue(12, 8, ident=1) + cue(20, 30, ident=2) + cue(55, 9, ident=3))
        got = marks(m.put(b"".join(picture(t) for t in (10, 12, 20, 49, 51))))
        self.assertEqual([x and x["left"] for x in got], [None, 38.0, 30.0, 1.0, None])

    def test_a_restarted_engine_marks_the_same_after_the_tag_is_gone(self):
        m, _ = self.read("a\n#EXT-X-CUE-OUT:30\nb\nc")
        again = admarks.Marks(json.loads(json.dumps(m.keep())))
        video = tables() + picture(100) + picture(103)
        self.assertEqual(again.put(video, 2), m.put(video, 2))
        lines = ["#EXTINF:6,", "c", "#EXTINF:6,", "d"]
        for x in (m, again):
            x.playlist(lines, [{"n": 2, "d": 6.0}, {"n": 3, "d": 6.0}])
        self.assertEqual(marks(again.put(video, 3))[0]["left"], 18.0)

    def test_lengths_that_are_none_or_in_minutes_or_a_whole_program(self):
        for said, left in (("0", None), ("00:00:30", 30.0), ("7200", None)):
            self.assertEqual(self.read("#EXT-X-CUE-OUT:%s\na" % said)[1], {0: [left] if left else []}, said)
        m, got = self.read("#EXT-X-CUE-OUT:600\n" + "\n".join("abcdefghijk"), each=60.0)
        self.assertEqual([len(got[n]) for n in range(11)], [1] * 10 + [0])

    def test_a_date_range_ends_at_its_end_date_and_is_no_whole_program(self):
        text = ('#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:00Z\n#EXT-X-DATERANGE:ID="x",START-DATE="2026-12-27T19:12:00Z",'
                "%s,SCTE35-OUT=0xFC30\na\nb\nc")
        self.assertEqual(self.read(text % 'END-DATE="2026-12-27T19:12:10Z"')[1], {0: [10.0], 1: [4.0], 2: []})
        self.assertEqual(self.read(text % "DURATION=86400")[1], {0: [], 1: [], 2: []})

    def test_date_ranges_without_a_date_on_any_segment_are_not_kept(self):
        m = None
        for k in range(3):
            m, _ = self.read('#EXT-X-DATERANGE:ID="%d",START-DATE="2026-12-27T19:12:00Z",DURATION=10,SCTE35-OUT=0xFC30\na\nb' % k, m, k)
        self.assertEqual(m.ranges, {})

    def test_apples_interstitials_that_take_the_place_of_the_program(self):
        # The shape ABC's channels send: the end is a tag of its own, without the start.
        head = "#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:00Z\n"
        tag = '#EXT-X-DATERANGE:ID="INT-1",CLASS="com.apple.hls.interstitial",'
        start = tag + 'START-DATE="2026-12-27T19:12:06Z",PLANNED-DURATION=18%s\n'
        m, got = self.read(head + start % "" + "a\nb\nc\nd\ne")
        self.assertEqual(got, {0: [], 1: [18.0], 2: [12.0], 3: [6.0], 4: []})
        self.read(head + start % "" + tag + 'END-DATE="2026-12-27T19:12:12Z",X-RESUME-OFFSET=6\na\nb\nc\nd\ne', m)
        self.assertEqual([len(m.of[n]) for n in range(5)], [0, 1, 0, 0, 0])
        text = head + start.replace("PLANNED-DURATION=18", "X-RESUME-OFFSET=%s") + tag + 'END-DATE="2026-12-27T19:12:12Z"\na\nb\nc'
        self.assertEqual(self.read(text % (0, ""))[1], {0: [], 1: [], 2: []}, "the later tag leaves the offset out")
        self.assertEqual(self.read(head + start.replace("PLANNED-DURATION=18", "X-RESUME-OFFSET=6") % "" + "a\nb\nc")[1], {0: [], 1: [6.0], 2: []})
        for more in (',CUE="PRE"', ",X-RESUME-OFFSET=0", ",X-RESUME-OFFSET=0.0"):
            self.assertEqual(self.read(head + start % more + "a\nb")[1], {0: [], 1: []}, more)

    def test_a_break_whose_end_never_comes_is_let_go_once(self):
        m, got = self.read("#EXT-X-CUE-OUT\n" + "\n#EXT-X-CUE-OUT-CONT\n".join("abcdefghijklmnopqrst"), each=30.0)
        self.assertEqual([len(got[n]) for n in range(20)], [1] * 13 + [0] * 7)
        m = admarks.Marks(json.loads(json.dumps(m.keep())))
        self.assertEqual(self.read("#EXT-X-CUE-OUT-CONT\nu\n#EXT-X-CUE-OUT:60\nv", m, 20, 30.0)[1], {20: [], 21: [60.0]})

    def test_a_date_range_of_no_length_and_one_that_the_next_ends(self):
        head = "#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:00Z\n"
        tag = '#EXT-X-DATERANGE:ID="%s",CLASS="x",START-DATE="2026-12-27T19:12:%sZ",%s\n'
        for none in ("DURATION=0", 'END-DATE="2026-12-27T19:12:00Z"'):
            self.assertEqual(self.read(head + tag % ("a", "00", none + ",SCTE35-OUT=0xFC30") + "a\nb")[1], {0: [], 1: []}, none)
        both = tag % ("a", "00", "END-ON-NEXT=YES,SCTE35-OUT=0xFC30") + tag % ("b", "06", "END-ON-NEXT=YES")
        for more in ("", "PLANNED-DURATION=30,"):
            self.assertEqual(self.read(head + both.replace("END-ON", more + "END-ON", 1) + "a\nb\nc")[1], {0: [6.0], 1: [], 2: []})

    def test_a_date_range_ended_without_saying_when_ends_at_its_tag(self):
        head, out, back = ("#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:00Z\n", '#EXT-X-DATERANGE:ID="a",START-DATE="2026-12-27T19:12:06Z",SCTE35-OUT=0xFC30\n',
                           '#EXT-X-DATERANGE:ID="a",SCTE35-IN=0xFC30\n')
        m, got = self.read(head + "a\n" + out + "b\nc\n" + back + "d")
        self.assertEqual(got, {0: [], 1: [12.0], 2: [6.0], 3: []})
        self.assertEqual(self.read(head + "a\n" + out + "b\nc\n" + back + "d\ne", m)[1], {0: [], 1: [12.0], 2: [6.0], 3: [], 4: []})
        self.assertEqual(self.read(head + out + back + "a\nb\nc")[1], {0: [], 1: [None], 2: [None]}, "at the top it says nothing of when")
        later = head.replace("12:00Z", "12:12Z")
        self.assertEqual(self.read(later + out + back + "c\nd")[1], {0: [None], 1: [None]}, "nor once the start has left the playlist")

    def test_checkpoint_keeps_date_ranges_with_missing_or_blank_ids(self):
        head = "#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:00Z\n"
        tag = '#EXT-X-DATERANGE:%sSTART-DATE="2026-12-27T19:12:00Z",SCTE35-OUT=0xFC30,DURATION=12\n'
        for field, ident in (("", ""), ('ID=" ",', " ")):
            with self.subTest(field=field):
                m, _ = self.read(head + tag % field + "a\nb")
                self.assertEqual(m.of[0], [(0, 12, ident)])
                again = admarks.Marks(json.loads(json.dumps(m.keep())))
                self.assertEqual(again.of, m.of)

    def test_checkpoint_skips_bad_ids_without_losing_adjacent_breaks(self):
        kept = admarks.Marks().keep()
        kept[1:4] = [2, ["cue-2", 6, 3], {'"old"': [0, 12, True, None, False, None]}]
        bad = [[0, 90, ident] for ident in ([], {}, None, 1, True)]
        kept[0] = {"0": [[0, 12, "old"], *bad], "1": bad, "2": [*bad, [0, 6, "cue-2", "cue"]]}
        m = admarks.Marks(kept)
        self.assertEqual((m.last, m.open), (2, ["cue-2", 6, 3]))
        self.assertEqual(m._ad(0, 0, m.of[0]), ("old", None))
        self.assertIsNone(m._ad(0, 0, m.of[1]))
        self.assertEqual(m._ad(0, 0, m.of[2]), ("cue-2", 6))

    def test_checkpoint_skips_bad_segments_without_losing_other_state(self):
        kept = admarks.Marks().keep()
        kept[1:6] = [7, ["cue-7", 6, 3], {"r": [0, 12, True, None, False, None, None, None]},
                     [[0, 90000, "splice", "insert"]], [10, 11, 12]]
        entries = [[0, 6, "cue-7", "cue"]]
        bad = {key: entries for key in ("invalid", "1.5", "9" * 5000, -1, 2**64, True, 3.5, None)}
        bad.update({"2": None, 3: 42, 4: {}, 5: "abc"})
        for segments in (None, [], "bad", 3, {**bad, "7": entries}):
            kept[0] = segments
            before = copy.deepcopy(kept)
            m = admarks.Marks(kept)
            self.assertEqual([m.last, m.open, m.ranges, m.ads, [m.pmt, m.video, m.cues]], before[1:6])
            self.assertEqual(kept, before)
            if isinstance(segments, dict):
                self.assertEqual(m.of, {7: [(0, 6, "cue-7", "cue")]})
                self.assertEqual(m._ad(0, 1.5, m.of[7]), ("cue-7", 4.5))
            else:
                self.assertEqual(m.of, {})

    def test_checkpoint_skips_bad_offsets_and_unknown_entry_shapes(self):
        kept = admarks.Marks().keep()
        bad = [None, 1, {}, "abc", [], [0, 6], [0, 6, "x", "cue", 1], [None, 6, "x"],
               [0, None, "x", "planned"], [0, 90, "x", "unknown"], [0, 90, "x", []]]
        for value in ("12", {}, [], True, float("nan"), float("inf"), -float("inf"), 10**300, -10**300, 10**500):
            bad.extend([[value, 90, "x"], [0, value, "x"], [0, value, "x", "planned"]])
        kept[0] = {0: [*bad, (-1.5, 8, "timed"), *bad], 1: ((0, 3.5, "estimate", "planned"),),
                   2: [[0, None, "open", "cue"]]}
        m = admarks.Marks(kept)
        self.assertEqual(m.of[0], [(-1.5, 8, "timed")])
        self.assertEqual(m._ad(0, 1, m.of[0]), ("timed", 7))
        self.assertEqual(m._ad(0, 1, m.of[1]), ("estimate", None))
        self.assertEqual(m._ad(0, 1, m.of[2]), ("open", None))

    def test_checkpoint_preserves_late_start_in_long_segment(self):
        text = ('#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:00:00Z\n'
                '#EXT-X-DATERANGE:ID="a",START-DATE="2026-12-27T19:31:00Z",DURATION=30,SCTE35-OUT=0xFC30\na')
        m, _ = self.read(text, each=2000)
        kept = json.loads(json.dumps(m.keep()))
        beyond = admarks.WRAP / (2 * admarks.TICKS) + 1
        kept[0]["0"].extend([[beyond, None, "late"], [0, beyond, "long"]])
        again = admarks.Marks(kept)
        self.assertEqual(again.of, m.of)
        self.assertEqual(again._ad(0, 1861, again.of[0]), ("a", 29))

    def test_checkpoint_preserves_earliest_and_latest_hls_start_dates(self):
        for date, seconds in (("0001-01-01T00:00:00Z", -62135596800), ("9999-12-31T23:59:59Z", 253402300799)):
            with self.subTest(date=date):
                m, _ = self.read(f'#EXT-X-PROGRAM-DATE-TIME:{date}\n'
                                 f'#EXT-X-DATERANGE:ID="r",START-DATE="{date}",DURATION=12,SCTE35-OUT=0xFC30\na\nb\nc')
                self.assertEqual(m.ranges['"r"'][0], seconds)
                again = admarks.Marks(json.loads(json.dumps(m.keep())))
                self.assertEqual(again.ranges, m.ranges)
                for state in (m, again):
                    self.assertEqual(state.of, {0: [(0, 12, "r")], 1: [(-6, 6, "r")], 2: []})
                    self.assertEqual(state._ad(0, 1, state.of[1]), ("r", 5))
                    self.assertIsNone(state._ad(0, 6, state.of[1]))

    def test_checkpoint_bounds_caption_clock_and_range_fields(self):
        self.check_range_bounds(captions.CHECKPOINT_SECONDS)
        with mock.patch.object(captions, "CHECKPOINT_SECONDS", 10):
            self.check_range_bounds(10)

    def check_range_bounds(self, limit):
        for field in (0, 1, 5, 6, 7):
            low = -limit if field == 0 else 0
            for seconds, valid in ((low - 1, False), (low, True), (limit, True), (limit + 1, False)):
                with self.subTest(limit=limit, field=field, seconds=seconds):
                    kept = admarks.Marks().keep()
                    row = [0, None, True, None, False, None, None, None]
                    row[field] = seconds
                    kept[3] = {"r": row}
                    self.assertEqual(admarks.Marks(kept).ranges, kept[3] if valid else {})

        for now, last, valid in ((-limit - 1, None, False), (-limit, None, True), (0, None, True),
                                 (limit, None, True), (limit + 1, None, False), (1, -1, False),
                                 (1, 0, True), (1, limit, True), (1, limit + 1, False)):
            with self.subTest(limit=limit, now=now, last=last):
                kept = admarks.Marks().keep()
                kept[7] = [now, last, "hi", 2]
                self.assertEqual(admarks.Marks(kept).quiet.keep(), kept[7] if valid else captions.Quiet().keep())

    def test_checkpoint_preserves_full_caption_history(self):
        m = admarks.Marks()
        for _ in range(captions.TEXT_LIMIT // 2 + 5):
            m.quiet.put(1, b"hi")
        kept = json.loads(json.dumps(m.keep()))
        self.assertEqual(len(m.quiet.text), captions.TEXT_LIMIT)
        self.assertEqual(admarks.Marks(kept).quiet.keep(), m.quiet.keep())
        kept[7][2] += "x"
        self.assertEqual(admarks.Marks(kept).quiet.keep(), captions.Quiet().keep())

    def test_checkpoint_fields_fail_independently(self):
        valid = [{7: [(0, 6, "a")]}, 7, ["a", 6, 3], {"r": [0, 12, True, None, False, None, None, None]},
                 [[0, 90000, "7", "insert"]], [PMT, VIDEO, CUES], True, [-2, 0, "hi", 2], 0]
        defaults = admarks.Marks().keep()
        bad = ("bad", {}, [], True, -1, 1.5, float("nan"), float("inf"), 10**300)
        for field, values in (
                (1, (*bad, 2**64)),
                (2, (*bad, ["a"], [[], 1, 0], ["a", {}, 0], ["a", None, 361], ["a", 1, -1], ["a", 1800, 1])),
                (3, bad), (4, bad), (5, (*bad, [1, 2])), (6, ("yes", 1, {}, [])),
                (7, (*bad, [1, 2, 3], [{}, 0, "", 0], [0, [], "", 0], [0, None, {}, 0], [0, 0, "", -1])),
                (8, (*bad, admarks.WRAP))):
            for value in values:
                with self.subTest(field=field, value=value):
                    kept, expected = copy.deepcopy(valid), copy.deepcopy(valid)
                    kept[field], expected[field] = value, defaults[field]
                    m = admarks.Marks(kept)
                    self.assertEqual(m.keep(), expected)
                    m.put(tables() + picture(0), 7)
                    self.read("b", m, 8)

    def test_checkpoint_skips_only_damaged_rows_and_pids(self):
        r = [0, 12, True, None, False, None, None, None]
        a = [0, 90000, "7", "insert"]
        ranges = {1: r, "bad": 4, "short": r[:5], "good": tuple(r), "old": r[:6]}
        ads = [None, {}, "1234", a[:3], tuple(a), [0, 90000, "9", "out"], [0, None, "8", 0x22]]
        for i, value in enumerate((10**300, -1, 1, {}, [], "1", float("nan"), True)):
            ranges[str(i)] = r[:i] + [value] + r[i+1:]
        for i, value in enumerate((admarks.WRAP, {}, 2, [])):
            ads.append(a[:i] + [value] + a[i+1:])
        for pid in (False, 0, -1, 8191, 8192, "1", [], {}):
            kept = [{1: [[0, 12, "old"]]}, 1, None, ranges, ads, [PMT, pid, CUES], False, None, None]
            before = copy.deepcopy(kept)
            m = admarks.Marks(kept)
            self.assertEqual(m.keep()[3:6], [{"good": r, "old": [0, None, True, None, False, None, None, 12]},
                                            [a, [0, None, "8", 0x22]], [PMT, None, CUES]])
            self.assertEqual(m.of[1], [(0, 12, "old", "planned")])
            m._splice((True, 0, 3, "7", "insert"))
            m.ranges["good"][1] = 5
            self.assertEqual(kept, before)

    def test_checkpoint_round_trip_across_clock_wrap_and_joined_breaks(self):
        text = ('#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:00:00Z\n'
                '#EXT-X-DATERANGE:ID="a",START-DATE="2026-12-27T19:00:00Z",DURATION=1800,SCTE35-OUT=0xFC30\n'
                '#EXT-X-DATERANGE:ID="b",START-DATE="2026-12-27T19:30:00Z",DURATION=30,SCTE35-OUT=0xFC30\n'
                '#EXT-X-CUE-OUT\na')
        m, _ = self.read(text, first=2**64 - 1)
        self.assertIn((0, 1830, "a"), m.of[m.last])
        start = admarks.WRAP / admarks.TICKS - 1
        m.put(tables() + cue(start, 6) + picture(start), 0)
        self.assertGreater(m.ads[0][0], m.ads[0][1])
        m.quiet.put(-1, b"hi")
        again = admarks.Marks(json.loads(json.dumps(m.keep())))
        self.assertEqual(again.keep(), m.keep())
        self.assertEqual(again._ad(0, 0, []), ("7", 5))

    def test_checkpoint_migrates_only_legacy_timed_entries(self):
        kept = admarks.Marks().keep()
        old = [0, 12, True, None, False, None]
        kept[3] = {'"a"': old, "b": old + [9], "c": old + [None, None]}
        kept[0] = {"0": [[0, 12, "a"], [0, 12, "c"]], "1": [[0, 6, "b"], [0, None, "a"], [0, 6, "a", "cue"]]}
        m = admarks.Marks(kept)
        self.assertEqual(m.of, {0: [(0, 12, "a", "planned"), (0, 12, "c")],
                                1: [(0, 6, "b", "planned"), (0, None, "a"), (0, 6, "a", "cue")]})
        self.assertEqual(m.ranges["b"], [0, None, True, None, False, None, 9, 12])
        self.assertEqual(admarks.Marks(json.loads(json.dumps(m.keep()))).of, m.of)

    def test_a_date_range_that_ends_before_its_planned_length(self):
        head, out, back = ("#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:00Z\n",
                           '#EXT-X-DATERANGE:ID="a",START-DATE="2026-12-27T19:12:00Z",PLANNED-DURATION=60,SCTE35-OUT=0xFC30\n',
                           '#EXT-X-DATERANGE:ID="a",SCTE35-IN=0xFC30\n')
        m, got = self.read(head + out + "a\nb\n" + back + "c\nd")
        self.assertEqual(got, {0: [12.0], 1: [6.0], 2: [], 3: []})
        m = admarks.Marks(json.loads(json.dumps(m.keep())))
        self.assertEqual(self.read(head + out + "a\nb\n" + back + "c\nd\ne", m)[1], {0: [12.0], 1: [6.0], 2: [], 3: [], 4: []})
        kept = m.keep()
        kept[3] = {i: r[:6] for i, r in kept[3].items()}       # as the version before kept them
        self.read(head + out + "a\nb\n" + back + "c\nd\ne", admarks.Marks(json.loads(json.dumps(kept))))

    def test_the_messages_that_playlists_carry(self):
        out, back = (base64.b64encode(splice_insert(None, length, out)).decode() for length, out in ((12, True), (None, False)))
        for tag in ("#EXT-OATCLS-SCTE35:%s", '#EXT-X-SCTE35:TYPE=0x34,CUE="%s"', "#EXT-X-SPLICEPOINT-SCTE35:%s"):
            self.assertEqual(self.read(tag % out + "\na\n" + tag % back + "\nb")[1], {0: [12.0], 1: []}, tag)

    def test_a_date_range_goes_on_after_its_tag_has_left_the_playlist_and_after_a_restart(self):
        m, _ = self.read('#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:00Z\n#EXT-X-DATERANGE:ID="x",START-DATE="2026-12-27T19:12:00Z",'
                         "DURATION=30,SCTE35-OUT=0xFC30\na\nb")
        for x in (admarks.Marks(json.loads(json.dumps(m.keep()))), m):
            self.assertEqual(self.read("#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:12Z\nc\nd", x, 2)[1], {2: [18.0], 3: [12.0]})

    def test_segments_numbered_anew(self):
        m, _ = self.read("#EXT-X-CUE-OUT:60\na\nb", first=44)
        m.cuts = {45: [188]}
        m.anew()
        self.assertEqual(self.read("a\n#EXT-X-CUE-OUT:12\nb", m)[1], {0: [], 1: [12.0]})
        self.assertEqual(m.plain(45, 188 + admarks.MARK + 376), 564)

    def test_a_date_range_that_is_no_break_marks_nothing(self):
        text = ('#EXT-X-PROGRAM-DATE-TIME:2026-12-27T19:12:00Z\n#EXT-X-DATERANGE:ID="x",START-DATE="2026-12-27T19:12:00Z",'
                "DURATION=60,SCTE35-CMD=0xFC30\na")
        self.assertEqual(self.read(text)[1], {0: []})

    def test_the_marks_say_how_much_is_left_at_each_picture(self):
        m, _ = self.read("a\n#EXT-X-CUE-OUT:10\nb\nc\nd")
        got = [marks(m.put(tables() + picture(100 + 6 * n) + picture(103 + 6 * n), n)) for n in range(4)]
        self.assertEqual([[x and x["left"] for x in g] for g in got], [[None, None], [10.0, 7.0], [4.0, 1.0], [None, None]])


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class RealVideoTests(unittest.TestCase):
    def run_ff(self, *args):
        r = subprocess.run(["ffmpeg", "-hide_banner", "-v", "warning", "-y", *args], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stderr

    def test_a_broadcast_without_idr_pictures_is_marked_at_each_keyframe(self):
        with tempfile.TemporaryDirectory() as d:
            clean = str(Path(d) / "a.ts")
            self.run_ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=6", "-c:v", "libx264", "-preset", "ultrafast", "-bf", "2",
                        "-g", "30", "-x264-params", "open-gop=1:keyint=30:min-keyint=30:scenecut=0", "-pix_fmt", "yuv420p", clean)
            data = Path(clean).read_bytes()
            self.assertLess(data.count(b"\0\0\1\x65"), 3)
            m = admarks.Marks()
            m.of = {0: [(0.0, 60.0, "x")]}
            self.assertEqual(sum(1 for x in marks(m.put(data, 0)) if x), 6)

    def test_marked_video_plays_as_before_and_keeps_its_marks_through_a_copy(self):
        with tempfile.TemporaryDirectory() as d:
            clean, marked, copied = (str(Path(d) / n) for n in ("a.ts", "b.ts", "c.ts"))
            self.run_ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=6", "-f", "lavfi", "-i", "sine=duration=6",
                        "-c:v", "libx264", "-preset", "ultrafast", "-bf", "2", "-g", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", clean)
            m = admarks.Marks()
            m.playlist(["#EXT-X-CUE-OUT:4", "x"], [{"n": 1, "d": 6.0}])
            data = m.put(Path(clean).read_bytes(), 1)
            self.assertEqual(sum(1 for x in marks(data) if x), 4)
            Path(marked).write_bytes(data)
            self.assertEqual(self.run_ff("-i", marked, "-map", "0:v?", "-map", "0:a?", "-c", "copy", "-copyts", copied), "")
            self.assertEqual(sum(1 for x in marks(Path(copied).read_bytes()) if x), 4)
            from app import adbreaks
            timeline = adbreaks.Clear()
            timeline.pictures.feed(Path(copied).read_bytes())
            [ad] = timeline.during(3)
            self.assertAlmostEqual(ad["end"] - ad["start"], 4, places=2)
            sums = []
            for name in (clean, marked, copied):
                out = name + ".md5"
                self.assertEqual(self.run_ff("-xerror", "-err_detect", "explode", "-i", name, "-f", "framemd5", out), "")
                sums.append(re.sub(r"#.*\n", "", Path(out).read_text()))
            self.assertEqual(sums[0], sums[1])
            self.assertEqual(sums[1].count("\n"), sums[2].count("\n"))


if __name__ == "__main__":
    unittest.main()
