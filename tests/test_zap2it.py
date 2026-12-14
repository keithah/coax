import calendar
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from unittest import mock

from app import cleanup
from app import config as configmod
from app import guide
from app import server
from app.guide import xmltv, zap2it

LINEUP = {"country": "USA", "postal": "94103", "headend": "DITV", "lineup": "USA-DITV-DEFAULT", "device": "-",
          "name": "Satellite"}
NOW = 1_800_000_000          # 2027-01-15


def event(title="News", start="2027-01-15T12:00:00Z", end="2027-01-15T13:00:00Z", **more):
    return dict({"startTime": start, "endTime": end, "program": {"title": title, "id": "EP1", "season": "2",
                 "episode": "3"}, "flag": ["New"], "tags": ["Stereo", "CC"], "filter": ["filter-news"], "thumbnail": "p1", "rating": "TV-G"},
                **more)


def config(**more):
    return dict({"zap2it": {"lineups": [LINEUP]},
                 "channels": [{"id": 1, "name": "ESPN", "enabled": True, "guide": {"station_id": "19"}}],
                 "lineups": [{"id": "1", "channels": [1]}]}, **more)


class OverallDeadlineTest(unittest.TestCase):
    """A read timeout bounds one read only: a site sending a few bytes at a time held the fetch for good."""

    def test_a_trickling_answer_ends_at_the_overall_deadline(self):
        from app.providers import net

        class Trickle:
            def read(self, n):
                time.sleep(0.02)
                return b"x"
        with self.assertRaises(TimeoutError):
            net.read_within(Trickle(), 0.1, "listings site")

    def test_a_whole_answer_and_the_size_limit(self):
        import io
        from app.providers import net
        self.assertEqual(net.read_within(io.BytesIO(b"abc" * 50000), 5, "x"), b"abc" * 50000)
        with self.assertRaises(OSError):
            net.read_within(io.BytesIO(b"abc" * 50000), 5, "x", limit=1000)


class Zap2itTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        for target, name, value in ((guide, "cache_dir", lambda: self.dir), (zap2it, "clock", lambda: NOW),
                                    (zap2it, "pause", lambda s: None)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def grid(self, fail_at=None):
        calls = []

        def fetch(path, params=None, **_):
            calls.append(params)
            if fail_at is not None and len(calls) > fail_at:
                raise zap2it.Zap2itError("HTTP 500")
            return {"channels": [{"channelId": "19", "events": [event()]},
                                 {"channelId": "20", "events": [event("Other")]}]}
        return calls, mock.patch.object(zap2it, "fetch", fetch)

    def test_fill_keeps_wanted_stations_once_and_is_not_repeated(self):
        calls, patched = self.grid()
        with patched:
            self.assertTrue(zap2it.fill(config()))
            self.assertEqual(len(calls), zap2it.DAYS * 4)
            self.assertFalse(zap2it.fill(config()))         # fresh: nothing is asked again
        self.assertEqual(len(calls), zap2it.DAYS * 4)
        self.assertEqual({k: len(v) for k, v in zap2it.load(LINEUP)["found"].items()}, {"19": 1})

    def test_failed_run_keeps_the_last_file_and_waits(self):
        with self.grid()[1]:
            zap2it.fill(config())
        later = NOW + zap2it.STALE
        calls, patched = self.grid(fail_at=0)
        with patched, mock.patch.object(zap2it, "clock", lambda: later):
            self.assertFalse(zap2it.fill(config()))
            self.assertFalse(zap2it.fill(config()))         # not before RETRY
        self.assertEqual(len(calls), 1)
        self.assertIn("19", zap2it.load(LINEUP)["found"])
        self.assertEqual(zap2it.load(LINEUP)["error"], "HTTP 500")

    def test_a_late_failure_keeps_what_came(self):
        with self.grid(fail_at=8)[1]:
            self.assertTrue(zap2it.fill(config()))
        self.assertEqual(zap2it.load(LINEUP)["error"], "HTTP 500")

    def test_a_cut_short_run_keeps_the_later_listings(self):
        far = event("Far", "2027-01-20T12:00:00Z", "2027-01-20T13:00:00Z")
        zap2it._save(LINEUP, {"at": 0, "stations": ["19"], "found": {"19": [far]}})
        with self.grid(fail_at=8)[1]:
            zap2it.fill(config())
        self.assertEqual([e["program"]["title"] for e in zap2it.load(LINEUP)["found"]["19"]], ["News", "Far"])
        self.assertTrue(zap2it._due(zap2it.load(LINEUP), {"19"}, NOW + zap2it.RETRY))

    def test_an_error_shaped_grid_answer_keeps_the_last_listings(self):
        # HTTP 200 with an error object instead of a grid: a failed run, not an empty one (PR #44 review).
        zap2it._save(LINEUP, {"at": 0, "stations": ["19"], "found": {"19": [event()]}})
        def fetch(path, params=None, **_):
            return {"error": "service unavailable"}
        with mock.patch.object(zap2it, "fetch", fetch), \
                mock.patch.object(zap2it, "clock", lambda: NOW + zap2it.STALE):
            self.assertFalse(zap2it.fill(config()))
        kept = zap2it.load(LINEUP)
        self.assertIn("19", kept["found"])
        self.assertIn("unexpectedly", kept["error"])

    def test_a_grid_with_no_channels_keeps_the_last_listings(self):
        # A well-formed answer with an empty channel list on every chunk is still an empty answer.
        zap2it._save(LINEUP, {"at": 0, "stations": ["19"], "found": {"19": [event()]}})
        later = NOW + zap2it.STALE
        with mock.patch.object(zap2it, "fetch", lambda path, params=None, **_: {"channels": []}), \
                mock.patch.object(zap2it, "clock", lambda: later), self.assertLogs("coax", "WARNING"):
            self.assertFalse(zap2it.fill(config()))
        kept = zap2it.load(LINEUP)
        self.assertIn("19", kept["found"])
        self.assertIn("no channels", kept["error"])
        self.assertFalse(zap2it._due(kept, {"19"}, later + 60))                 # waits like any failed run
        self.assertTrue(zap2it._due(kept, {"19"}, later + zap2it.RETRY))

    def test_a_cut_short_merge_drops_cached_airings_a_fresh_one_overlaps(self):
        fresh = event("Fresh", "2027-01-20T05:30:00Z", "2027-01-20T06:30:00Z")
        overlapping = event("Stale", "2027-01-20T06:00:00Z", "2027-01-20T07:00:00Z")
        touching = event("Next", "2027-01-20T06:30:00Z", "2027-01-20T07:30:00Z")
        kept = {"found": {"19": [overlapping, touching]}}
        found = {"19": [fresh]}
        since = calendar.timegm(time.strptime("2027-01-20T06:00:00Z", "%Y-%m-%dT%H:%M:%SZ"))
        zap2it._later(found, kept, {"19"}, since)
        self.assertEqual([e["program"]["title"] for e in found["19"]], ["Fresh", "Next"])

    def test_search_error_payload_and_unicode_digits(self):
        with mock.patch.object(zap2it, "fetch", lambda *a, **kw: {"error": "service unavailable"}):
            with self.assertRaises(zap2it.Zap2itError):
                zap2it.providers("USA", "94103")
        self.assertEqual(zap2it.clean_postal("USA", "١٢٣٤٥"), "")   # Arabic-Indic digits are not a postal code
        self.assertEqual(zap2it.clean_postal("USA", "94103"), "94103")

    def test_find_fails_fast_and_reads_the_lineups(self):
        asked = []

        def fetch(path, params=None, **kw):
            asked.append(kw)
            return {"Providers": [{"headendId": "H", "lineupId": "L", "name": "Cable", "location": "Town"}, {}]}
        with mock.patch.object(zap2it, "fetch", fetch):
            found = zap2it.providers("USA", "94103")
        self.assertEqual([p["name"] for p in found], ["Cable - Town"])
        self.assertEqual(asked[0]["backoff"], ())
        with self.assertRaises(ValueError):
            zap2it.providers("USA", "1")

    def test_fetch_waits_on_429_only(self):
        error = urllib.error.HTTPError("u", 429, "slow", {}, None)
        with mock.patch.object(zap2it.urllib.request, "urlopen", side_effect=error) as opened:
            with self.assertRaises(zap2it.Zap2itError):
                zap2it.fetch("/x")
        self.assertEqual(opened.call_count, len(zap2it.BACKOFF) + 1)

    def test_a_channel_with_programs_is_left_alone(self):
        with self.grid()[1]:
            zap2it.fill(config())
        writer = xmltv._LineupWriter(self.dir, "1")
        self.addCleanup(writer.discard)
        writer.covered.add(1)
        xmltv._add_zap2it(config(), {"1": writer})
        self.assertEqual((writer.channel_count, writer.programme_count), (0, 0))

    def test_cleanup_keeps_only_configured_lineups(self):
        cache = os.path.join(self.dir, "cache")
        with mock.patch.object(guide, "cache_dir", lambda: cache):
            zap2it._save(LINEUP, {})
            zap2it._save(dict(LINEUP, lineup="gone"), {})
            cleanup.run(config(), self.dir, tmp_dir=os.path.join(self.dir, "tmp"), now=time.time() + 2 * cleanup.DAY)
            self.assertEqual(os.listdir(cache), [os.path.basename(zap2it.path_of(LINEUP))])

    def test_only_a_station_the_lineup_carries_brings_a_new_download(self):
        with self.grid()[1]:
            zap2it.fill(config())
        kept = zap2it.load(LINEUP)
        self.assertTrue(zap2it._due(kept, {"19", "20"}, NOW))      # 20 is in the lineup, not stored
        self.assertFalse(zap2it._due(kept, {"19", "99"}, NOW))     # 99 is not in it
        self.assertFalse(zap2it._due(kept, set(), NOW))

    def test_a_fill_asked_while_one_runs_goes_next(self):
        started, release, seen, done = threading.Event(), threading.Event(), [], []

        def fill(cfg):
            seen.append(cfg["n"])
            started.set()
            release.wait(5)
            return True
        with mock.patch.object(zap2it, "fill", fill):
            self.assertTrue(zap2it.fill_later(config(n=1), lambda: done.append(1)))
            started.wait(5)
            thread = zap2it._thread
            self.assertFalse(zap2it.fill_later(config(n=2), lambda: done.append(2)))
            release.set()
            thread.join(5)
        self.assertEqual((seen, done, zap2it._thread), ([1, 2], [1, 2], None))
        self.assertFalse(zap2it.fill_later({}, None))

    def test_a_channel_is_written_whole_or_not_at_all(self):
        with self.grid()[1]:
            zap2it.fill(config())
        writer = xmltv._LineupWriter(self.dir, "1")
        self.addCleanup(writer.discard)
        with mock.patch.object(zap2it, "programme_xml", side_effect=KeyError("x")):
            xmltv._add_zap2it(config(), {"1": writer})
        self.assertEqual((writer.channel_count, writer.programme_count, writer.covered), (0, 0, set()))

    def test_disabled_and_stationless_channels_and_ended_programs_are_skipped(self):
        with self.grid()[1]:
            zap2it.fill(config())
        for ch in ({"id": 1, "enabled": False, "guide": {"station_id": "19"}}, {"id": 1, "enabled": True, "guide": {}}):
            writer = xmltv._LineupWriter(self.dir, "1")
            self.addCleanup(writer.discard)
            xmltv._add_zap2it(config(channels=[ch]), {"1": writer})
            self.assertEqual(writer.programme_count, 0)
        self.assertEqual(zap2it.listings(config(), now=NOW + 30 * 86400), {})

    def test_programme_children_are_in_xmltv_order(self):
        p = zap2it.programme_xml(event(flag=["New", "Premiere"]))
        self.assertEqual([c.tag for c in p], ["title", "category", "icon", "episode-num", "episode-num",
                                              "episode-num", "audio", "premiere", "new", "subtitles", "rating"])

    def test_search_errors(self):
        handler = mock.Mock(query={"country": "USA", "postal": "94103"})
        for error, status in ((ValueError("x"), 400), (zap2it.Zap2itError("x"), 502)):
            with mock.patch.object(zap2it, "providers", side_effect=error):
                with self.assertRaises(server.ApiError) as raised:
                    server.Handler.h_guide_zap2it_providers(handler)
            self.assertEqual(raised.exception.status, status)

    def test_programme(self):
        p = zap2it.programme_xml(event())
        self.assertEqual(p.get("start"), "20270115120000 +0000")
        self.assertEqual(p.findtext("category"), "news")
        self.assertEqual(p.find("rating").get("system"), "VCHIP")
        self.assertEqual(p.find("icon").get("src"), "https://zpmc.tmsimg.com/assets/p1.jpg")
        self.assertEqual([e.text for e in p.findall("episode-num")], ["S02E03", "1 . 2 . ", "EP1"])
        self.assertIsNotNone(p.find("new"))
        kept = zap2it.programme_xml(zap2it._slim(event()))      # what a stored event still gives
        self.assertEqual(kept.findtext("audio/stereo"), "stereo")
        self.assertIsNotNone(kept.find("subtitles"))
        self.assertIsNone(p.find("previously-shown"))
        self.assertIsNone(zap2it.programme_xml(event(end="soon")))

    def test_lineup_file_gets_station_channels_without_programs(self):
        with self.grid()[1]:
            zap2it.fill(config())
        writer = xmltv._LineupWriter(self.dir, "1")
        self.addCleanup(writer.discard)
        xmltv._add_zap2it(config(), {"1": writer})
        path = os.path.join(self.dir, "out.xml")
        writer.finish(path)
        root = ET.parse(path).getroot()
        self.assertEqual([c.get("id") for c in root.findall("channel")], ["coax-1"])
        self.assertEqual([p.get("channel") for p in root.findall("programme")], ["coax-1"])

    def test_config(self):
        cfg = configmod.default_config()
        cfg["zap2it"]["lineups"] = [LINEUP]
        configmod.validate(cfg)
        cfg["zap2it"]["lineups"] = [dict(LINEUP, country="GBR")]
        with self.assertRaisesRegex(Exception, "zap2it"):
            configmod.validate(cfg)
        for bad in (dict(LINEUP, country="CAN", postal="m5v 2t6"), dict(LINEUP, headend="")):
            cfg["zap2it"]["lineups"] = [bad]
            with self.assertRaisesRegex(Exception, "zap2it"):
                configmod.validate(cfg)
        self.assertEqual(zap2it.clean_postal("CAN", "m5v 2t6"), "M5V2T6")
        self.assertEqual(zap2it.clean_postal("USA", "94103/../x"), "")


if __name__ == "__main__":
    unittest.main()
