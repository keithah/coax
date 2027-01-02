"""HLS reading and playlist building for recordings, on made-up playlists."""
import re
import unittest

from app.recordings import hls

BASE = "https://8.8.8.8/live/master.m3u8?token=abc"


def key(keyformat, n=1):
    return '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://made-up-%d",KEYFORMAT="%s"' % (n, keyformat)


FAIR = key("com.apple.streamingkeydelivery")
WIDE = key("urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed")
READY = key("com.microsoft.playready")
PRM = key("PRMNAGRA")

MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English, main",URI="audio/en.m3u8",DEFAULT=YES
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Muxed"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="sub",NAME="English",URI="sub/en.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=6000000,CODECS="avc1.640028,mp4a.40.2",AUDIO="aud"
hi/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,AUDIO="aud"
https://1.1.1.1/lo.m3u8
"""


def same(name):
    return "/r/" + name


def row(file, keys, init="", discontinuity=False, duration=6.006):
    return {"file": file, "duration": duration, "keys": list(keys), "map": init, "discontinuity": discontinuity}


class HlsTest(unittest.TestCase):
    def timeline(self, *starts, ended=True, others=()):
        """What a playlist of 4 s segments that start then says; one that does not follow on is after a discontinuity."""
        rows = [dict(row("%d" % n, (), duration=4, discontinuity=bool(n) and at != starts[n - 1] + 4), at=at) for n, at in enumerate(starts)]
        asked = []

        def beside():
            asked.append(1)
            return [[{"at": at, "duration": 4} for at in track] for track in others]
        text = hls.media(rows, hls.WIDEVINE, ended, str, 4, beside)
        return re.findall(r"(#EXT-X-GAP\n)?#EXTINF:([\d.]+),\n(\w+)", text), len(asked)

    def test_a_length_ends_where_the_next_period_starts(self):
        """Sound and picture run over by different times at a break, and a player adds the lengths up."""
        self.assertEqual(self.timeline(100, 104, 107.9, 112.1, 116.1),
                         ([("", "4.000", "0"), ("", "3.900", "1"), ("", "4.200", "2"), ("", "4.000", "3"), ("", "4.000", "4")], 0))

    def test_a_segment_only_this_track_misses_is_a_gap(self):
        gap = "#EXT-X-GAP\n"
        whole = [100, 104, 108, 112, 116, 120]
        self.assertEqual(self.timeline(100, 104, 112, 120, others=[whole, whole]),
                         ([("", "4.000", "0"), ("", "4.000", "1"), (gap, "4.000", "1"), ("", "4.000", "2"), (gap, "4.000", "2"), ("", "4.000", "3")], 1))
        self.assertEqual(self.timeline(100, 116, others=[whole])[0],
                         [("", "4.000", "0")] + [(gap, "4.000", "0")] * 3 + [("", "4.000", "1")])

    def test_what_every_track_misses_is_not_waited_for(self):
        self.assertEqual(self.timeline(100, 204, others=[[100, 204]])[0], [("", "4.000", "0"), ("", "4.000", "1")])
        self.assertEqual(self.timeline(100, 204, others=[[100, 104, 204]])[0],
                         [("", "4.000", "0"), ("#EXT-X-GAP\n", "4.000", "0"), ("", "4.000", "1")])

    def test_a_source_clock_set_back_changes_no_length(self):
        self.assertEqual(self.timeline(100, 50, 54), ([("", "4.000", "0"), ("", "4.000", "1"), ("", "4.000", "2")], 0))

    def test_nothing_listed_changes_while_a_player_reloads(self):
        starts, picture = (100, 104, 107.9, 112, 120, 124), (100, 104, 108, 112, 116, 120)
        whole, _ = self.timeline(*starts, others=[picture])
        self.assertIn(("#EXT-X-GAP\n", "4.000", "3"), whole)
        for behind in range(7):         # the picture is saved later
            for n in range(1, 7):
                part, _ = self.timeline(*starts[:n], ended=False, others=[picture[:max(0, n - behind)]])
                self.assertEqual(part, whole[:len(part)])
        self.assertEqual(len(part), 4)      # up to the hole
        # A track that never goes on does not hold the rest up for good.
        starts = (100, 108, 112, 116, 120, 124, 128, 132)
        self.assertEqual([len(self.timeline(*starts[:n], ended=False, others=[[100]])[0]) for n in (6, 7, 8)], [1, 6, 7])

    def test_a_newest_segment_without_a_time_after_a_hole(self):
        rows = [dict(row(str(at), (), duration=4, discontinuity=at == 112), at=at) for at in (100, 112)] + [row("9", (), duration=4)]
        self.assertEqual(hls.media(rows, hls.WIDEVINE, False, str, 4, lambda: [[]]).count("#EXTINF"), 3)

    def test_a_length_stays_within_the_target(self):
        rows = [dict(row("0", (), duration=4.4), at=100), dict(row("1", (), duration=4, discontinuity=True), at=104.8)]
        text = hls.media(rows, hls.WIDEVINE, True, str, 4)
        self.assertEqual((hls.target(text), re.findall(r"EXTINF:([\d.]+)", text)), (4, ["4.499", "0.301", "4.000"]))
        rows.append(dict(row("2", (), duration=6), at=108.8))       # a longer one later changes nothing before it
        self.assertEqual(re.findall(r"EXTINF:([\d.]+)", hls.media(rows, hls.WIDEVINE, True, str, 4)), ["4.499", "0.301", "4.000", "6.000"])

    def test_start_times_are_kept_and_counted_on(self):
        text = "\n".join(["#EXTM3U", "#EXTINF:4,", "1.ts", "#EXT-X-PROGRAM-DATE-TIME:1970-01-01T00:01:40.21Z", "#EXTINF:4,", "2.ts",
                          "#EXT-X-DISCONTINUITY", "#EXTINF:4,", "3.ts", "#EXT-X-PROGRAM-DATE-TIME:soon", "#EXTINF:4,", "4.ts",
                          "#EXT-X-PROGRAM-DATE-TIME:1970-01-01T02:03:20+02:00", "#EXTINF:4,", "5.ts",
                          "#EXT-X-PROGRAM-DATE-TIME:1970-01-01T00:05:00", "#EXTINF:4,", "6.ts"])
        self.assertEqual([segment.get("at") for segment in hls.segments(text, "https://h/")], [None, 100.21, 104.21, 108.21, 200, 300])

    def test_a_timed_playlist_says_when_its_first_segment_starts(self):
        rows = [dict(row("%d.mp4" % n, (), duration=4), at=at) for n, at in enumerate((100.25, 50))]
        text = hls.media(rows, hls.WIDEVINE, True, same, 4)
        self.assertEqual(re.findall("DATE-TIME:(.*)", text), ["1970-01-01T00:01:40.250+00:00"])
        self.assertLess(text.index("DATE-TIME"), text.index("#EXTINF"))
        self.assertNotIn("DATE-TIME", hls.media([row("0.mp4", ()), rows[0]], hls.WIDEVINE, True, same, 4))

    def test_tracks_reads_variants_and_audio(self):
        found = sorted(hls.tracks(MASTER, BASE), key=lambda t: t["id"])
        self.assertEqual([(t["id"], t["kind"], t["url"]) for t in found], [
            ("a0", "audio", "https://8.8.8.8/live/audio/en.m3u8"),
            ("a1", "audio", ""),
            ("v0", "video", "https://8.8.8.8/live/hi/index.m3u8"),
            ("v1", "video", "https://1.1.1.1/lo.m3u8")])
        self.assertEqual(found[0]["line"],
                         '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English, main",DEFAULT=YES')
        self.assertEqual(found[2]["line"], MASTER.splitlines()[4])

    def test_tracks_takes_a_media_playlist_as_one_video_track(self):
        text = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\na.m4s\n"
        self.assertEqual(hls.tracks(text, BASE), [{"id": "v0", "kind": "video", "line": "", "url": BASE}])
        self.assertEqual(hls.tracks("<html>gone</html>", BASE), [])

    def test_segments_carry_the_keys_in_force(self):
        second = key("com.apple.streamingkeydelivery", 2)
        text = "\n".join(["#EXTM3U", '#EXT-X-MAP:URI="init.mp4"', FAIR, WIDE,
                          "#EXTINF:6.006,", "a.m4s", "#EXTINF:6,title", "b.m4s",
                          second, "#EXT-X-DISCONTINUITY", "#EXTINF:4,", "https://1.1.1.1/c.m4s"])
        found = hls.segments(text, BASE)
        self.assertEqual([s["keys"] for s in found], [(FAIR, WIDE), (FAIR, WIDE), (second, WIDE)])
        clear = hls.segments(text.replace(second, "#EXT-X-KEY:METHOD=NONE\n" + second), BASE)   # NONE ends them all
        self.assertEqual(clear[2]["keys"], (second,))
        self.assertEqual([s["url"] for s in found], ["https://8.8.8.8/live/a.m4s", "https://8.8.8.8/live/b.m4s",
                                                     "https://1.1.1.1/c.m4s"])
        self.assertEqual([s["duration"] for s in found], [6.006, 6.0, 4.0])
        self.assertEqual([s["discontinuity"] for s in found], [False, False, True])
        self.assertEqual({s["map"] for s in found}, {"https://8.8.8.8/live/init.mp4"})

    def test_the_target_duration_does_not_follow_the_rows(self):
        self.assertEqual(hls.target("#EXTM3U\n#EXT-X-TARGETDURATION: 7\n"), 7)
        self.assertEqual(hls.target("#EXTM3U\n"), 0)
        # A segment counts by its length rounded to the nearest second: 6.006 fits a target of 6.
        for rows in ([], [row("v0-1.ts", (), duration=5.9)], [row("v0-1.ts", (), duration=6.006)]):
            self.assertIn("#EXT-X-TARGETDURATION:6\n", hls.media(rows, hls.FAIRPLAY, False, same, 6))

    def test_systems(self):
        keys = (FAIR, WIDE, READY, PRM)
        self.assertEqual(hls.systems(keys, True), {hls.FAIRPLAY, hls.WIDEVINE})
        self.assertEqual(hls.systems(keys, False), {hls.FAIRPLAY})
        self.assertEqual(hls.systems(("#EXT-X-KEY:METHOD=NONE",), True), set())

    def test_master_points_each_track_at_its_playlist(self):
        text = hls.master(hls.tracks(MASTER, BASE), same)
        lines = text.splitlines()
        self.assertEqual(lines[0], "#EXTM3U")
        self.assertIn('#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English, main",DEFAULT=YES,URI="/r/a0.m3u8"',
                      lines)
        self.assertEqual(lines[lines.index(MASTER.splitlines()[4]) + 1], "/r/v0.m3u8")
        self.assertNotIn("8.8.8.8", text)
        bare = hls.master([{"id": "v0", "kind": "video", "line": ""}], same).splitlines()
        self.assertEqual(bare[-2:], ["#EXT-X-STREAM-INF:BANDWIDTH=1", "/r/v0.m3u8"])

    def test_master_drops_groups_it_does_not_carry(self):
        line = ('#EXT-X-STREAM-INF:SUBTITLES="sub",CLOSED-CAPTIONS="cc",BANDWIDTH=1,CODECS="avc1.640028,mp4a.40.2",'
                'AUDIO="aud"')
        out = hls.master([{"id": "v0", "kind": "video", "line": line}], same).splitlines()
        self.assertEqual(out[-2], '#EXT-X-STREAM-INF:BANDWIDTH=1,CODECS="avc1.640028,mp4a.40.2",AUDIO="aud"')
        none = "#EXT-X-STREAM-INF:BANDWIDTH=1,CLOSED-CAPTIONS=NONE"
        self.assertIn(none, hls.master([{"id": "v0", "kind": "video", "line": none}], same).splitlines())

    def test_segments_refuses_byte_ranges(self):
        for text in ("#EXTM3U\n#EXTINF:6,\n#EXT-X-BYTERANGE:100@0\nall.m4s\n",
                     '#EXTM3U\n#EXT-X-MAP:URI="all.mp4",BYTERANGE="100@0"\n#EXTINF:6,\na.m4s\n'):
            with self.assertRaisesRegex(ValueError, "byte-range playlists are not supported"):
                hls.segments(text, BASE)

    def test_media_refuses_protected_rows_without_the_asked_key(self):
        rows = [row("v0-1.mp4", (FAIR, WIDE)), row("v0-2.mp4", (key("com.apple.streamingkeydelivery", 2),))]
        with self.assertRaisesRegex(ValueError, "part of this recording has no widevine key"):
            hls.media(rows, hls.WIDEVINE, False, same)

    def test_a_muxed_only_audio_group_stays_defined(self):
        muxed = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Muxed",DEFAULT=YES'
        found = hls.tracks("#EXTM3U\n%s\n#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO=\"aud\"\nv.m3u8\n" % muxed, BASE)
        self.assertEqual(found[0], {"id": "a0", "kind": "audio", "line": muxed, "url": ""})
        self.assertEqual(hls.master(found, same).splitlines()[2:],
                         [muxed, '#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="aud"', "/r/v0.m3u8"])

    def test_a_muxed_default_keeps_its_place_beside_an_alternate(self):
        muxed = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Muxed",DEFAULT=YES'
        alternate = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Other"'
        found = hls.tracks('#EXTM3U\n%s\n%s,URI="o.m3u8"\n#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="aud"\nv.m3u8\n'
                           % (muxed, alternate), BASE)
        self.assertEqual([(t["id"], t["url"]) for t in found if t["kind"] == "audio"],
                         [("a0", ""), ("a1", "https://8.8.8.8/live/o.m3u8")])
        self.assertEqual(hls.master(found, same).splitlines()[2:4], [muxed, alternate + ',URI="/r/a1.m3u8"'])

    def test_a_map_without_a_uri_is_refused(self):
        with self.assertRaisesRegex(ValueError, "EXT-X-MAP has no URI"):
            hls.segments("#EXTM3U\n#EXT-X-MAP:\n#EXTINF:6,\na.m4s\n", BASE)

    def test_a_new_init_segment_is_written_before_its_first_row(self):
        rows = [row("v0-1.mp4", (), "i1.mp4"), row("v0-2.mp4", (), "i1.mp4"), row("v0-3.mp4", (), "i2.mp4")]
        lines = hls.media(rows, hls.FAIRPLAY, False, same).splitlines()
        wanted = ['#EXT-X-MAP:URI="/r/i1.mp4"', "/r/v0-1.mp4", "/r/v0-2.mp4", '#EXT-X-MAP:URI="/r/i2.mp4"',
                  "/r/v0-3.mp4"]
        self.assertEqual([line for line in lines if line in wanted], wanted)

    def test_media_lists_only_the_asked_system(self):
        rows = [row("v0-1.mp4", (FAIR, WIDE, READY), "v0-init.mp4"),
                row("v0-2.mp4", (FAIR, WIDE, READY), "v0-init.mp4", discontinuity=True, duration=6.5)]
        text = hls.media(rows, hls.WIDEVINE, False, same)
        self.assertEqual(text.splitlines(), [
            "#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-TARGETDURATION:7", "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:EVENT", WIDE, '#EXT-X-MAP:URI="/r/v0-init.mp4"',
            "#EXTINF:6.006,", "/r/v0-1.mp4",
            "#EXT-X-DISCONTINUITY", "#EXTINF:6.500,", "/r/v0-2.mp4"])
        self.assertNotIn("streamingkeydelivery", text)
        done = hls.media(rows, hls.FAIRPLAY, True, same)
        self.assertIn("#EXT-X-PLAYLIST-TYPE:EVENT", done)
        self.assertNotIn("VOD", done)
        self.assertTrue(done.endswith("#EXT-X-ENDLIST\n"))

    def test_key_change_is_kept(self):
        second = key("com.apple.streamingkeydelivery", 2)
        rows = [row("v0-1.ts", (FAIR,)), row("v0-2.ts", (second,)),
                row("v0-3.ts", ("#EXT-X-KEY:METHOD=NONE",))]
        lines = hls.media(rows, hls.FAIRPLAY, True, same).splitlines()
        wanted = [FAIR, "/r/v0-1.ts", second, "/r/v0-2.ts", "#EXT-X-KEY:METHOD=NONE", "/r/v0-3.ts"]
        self.assertEqual([line for line in lines if line in wanted], wanted)

    def test_key_ids(self):
        self.assertEqual(hls.key_ids(b"xxxx" + b"tenc" + bytes(8) + b"\x11" * 16), ["11" * 16])
        self.assertEqual(hls.key_ids(b"xxxx" + bytes(24)), [])
        self.assertEqual(hls.key_ids(b"tenc" + bytes(10)), [])


class AdTimelineTest(unittest.TestCase):
    def test_video_gaps_and_trims_follow_the_playback_clock(self):
        tracks = [{"kind": "video", "id": "v0"}, {"kind": "audio", "id": "a0"}]
        rec = {"state": "done", "tracks": tracks}
        rows = {"v0": [{"at": 0, "duration": 4}, {"at": 3, "duration": 4, "discontinuity": True, "ads": [[1, 4]]},
                       {"at": 11, "duration": 4, "discontinuity": True, "ads": [[1, 3]]}],
                "a0": [{"at": 7, "duration": 2}]}
        first = {"start": 4, "end": 7, "by": "source", "skip": True}
        self.assertEqual(hls.ads(rec, rows.get), [first, dict(first, start=10, end=12)])
        rows["a0"] = []
        self.assertEqual(hls.ads(rec, rows.get), [first, dict(first, start=8, end=10)])
        rec["state"] = "recording"
        self.assertEqual(hls.ads(rec, rows.get), [dict(first, skip=False)])

    def test_growing_break_waits_for_video_after_it_on_every_variant(self):
        rec = {"state": "recording", "tracks": [{"kind": "video", "id": key} for key in ("a", "b")]}
        rows = {"a": [{"duration": 10, "ads": [[1, 8]]}], "b": [{"duration": 4, "ads": [[1, 4]]}]}
        band = {"start": 1, "end": 4, "by": "source", "skip": False}
        self.assertEqual(hls.ads(rec, rows.get), [band])
        rows["b"].append({"duration": 4, "discontinuity": False, "ads": [[0, 4]]})
        self.assertEqual(hls.ads(rec, rows.get), [dict(band, end=8)])
        rec["state"] = "done"
        self.assertEqual(hls.ads(rec, rows.get), [dict(band, end=8, skip=True)])
        rec["state"] = "recording"
        rows["b"].append({"duration": 2, "discontinuity": False})
        self.assertEqual(hls.ads(rec, rows.get), [dict(band, end=8, skip=True)])

    def test_only_the_time_all_video_tracks_mark_is_safe(self):
        tracks = [{"kind": "video", "id": key} for key in ("v0", "v1")]
        rec = {"state": "done", "tracks": tracks}
        rows = {"v0": [{"duration": 4, "ads": [[0, 2], [3, 4]]}], "v1": [{"duration": 4}]}
        self.assertEqual(hls.ads(rec, rows.get), [])
        rows["v1"][0]["ads"] = [[1, 4]]
        self.assertEqual(hls.ads(rec, rows.get), [{"start": 1, "end": 2, "by": "source", "skip": True},
                                                 {"start": 3, "end": 4, "by": "source", "skip": True}])


if __name__ == "__main__":
    unittest.main()


class RecordedFairPlayUriTests(unittest.TestCase):
    def test_only_one_distinct_fairplay_uri_is_safe_to_reuse(self):
        one = [{"keys": [WIDE, FAIR]}, {"keys": [FAIR]}]
        two = [{"keys": [key("com.apple.streamingkeydelivery", 2)]}]
        self.assertEqual(hls.single_fairplay_uri([one, one]), "skd://made-up-1")
        self.assertEqual(hls.single_fairplay_uri([one, two]), "")
        self.assertEqual(hls.single_fairplay_uri([[{"keys": [WIDE]}]]), "")
