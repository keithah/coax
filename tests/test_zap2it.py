import os
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from app import config as configmod
from app import guide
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

        def fetch(path, params=None):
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

    def test_programme(self):
        p = zap2it.programme_xml(event())
        self.assertEqual(p.get("start"), "20270115120000 +0000")
        self.assertEqual(p.findtext("category"), "news")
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
        self.assertEqual(zap2it.clean_postal("CAN", "m5v 2t6"), "M5V2T6")
        self.assertEqual(zap2it.clean_postal("USA", "94103/../x"), "")


if __name__ == "__main__":
    unittest.main()
