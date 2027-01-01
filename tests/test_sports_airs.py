"""app.sports.airs: which of the user's own channels has a game in its guide."""

import contextlib
import logging
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from app import channels_dvr, guide
from app import config as configmod
from app.guide import dvrguide, index
from app.providers import catalog
from app.sports import airs

NOW = 1797012000    # Fri Dec 11, 2026 18:00 UTC
H = 3600
GAME = {"key": "g1", "start": NOW + H, "teams": [{"name": "Washington Commanders"}, {"name": "Minnesota Vikings"}]}
TITLE = "Washington Commanders at Minnesota Vikings"


def channel(cid, number, streams, xmltv_id=""):
    ch = configmod.default_channel()
    ch.update({"id": cid, "uuid": "u-" + cid, "number": number, "name": "Ch " + cid, "enabled": True,
               "streams": [{"provider": p, "stream_id": s} for p, s in streams]})
    ch["guide"]["xmltv_id"] = xmltv_id
    return ch


def config(*channels, url="http://dvr:8089"):
    return {"channels_dvr": {"url": url},
            "providers": [{"id": "fc", "type": "fastchannels"}, {"id": "dvr-hdhr", "type": "dvrhdhr"}],
            "lineups": [{"id": "l1", "channels": [c["id"] for c in channels]}], "channels": list(channels)}


class AirsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in (mock.patch.object(guide, "CACHE_DIR", tmp.name), mock.patch.object(airs, "_failing", set())):
            patch.start()
            self.addCleanup(patch.stop)
        self.cfg = config(channel("1", "1215", [("fc", "a")]), channel("2", "502", [("dvr-hdhr", "107AD491/2.1")]))
        self.coax = channels_dvr.device_id("l1") + "/coax-"

    def write(self, source, *programs, program_id="EP1"):
        """programs: (channel key, title, start)."""
        with index.Writer(source, now=NOW, origin=dvrguide._origin(self.cfg)) as w:
            for key, title, start in programs:
                w.program(key, start, start + 3 * H, title, program_id=program_id)
            w.commit()

    def ids(self):
        return {k: [c["id"] for c in chans] for k, chans in airs.channels(self.cfg, [GAME]).items()}

    def test_own_channels_whose_guide_lists_the_game_lowest_number_first(self):
        self.write("dvr", (self.coax + "1", TITLE, NOW + H), ("107AD491/2.1", TITLE, NOW + H))
        self.assertEqual(self.ids(), {"g1": ["2", "1"]})

    def test_an_xmltv_hint_does_not_beat_another_program_in_the_dvr_guide(self):
        self.cfg["channels"][0] = channel("1", "1215", [("fc", "a")], "espn.us")
        guide_of = self.cfg["channels"][0]["guide"]
        guide_of["xmltv_provider"] = "fc"
        with index.Writer("xmltv-fc", now=NOW) as w:
            w.program("espn.us", NOW + H, NOW + 4 * H, TITLE)
            w.commit()
        self.write("dvr", (self.coax + "1", "Cat Court", NOW - 60))
        for mode, sent, want in (("gracenote", None, {}), ("xmltv", None, {"g1": ["1"]}), ("none", "xmltv", {"g1": ["1"]}),
                                 ("none", "gracenote", {})):
            guide_of["mode"], self.cfg["lineups"][0]["guide"] = mode, sent
            self.assertEqual(self.ids(), want, (mode, sent))
        self.write("dvr", (self.coax + "1", "Cat Court", NOW + 6 * H))    # nothing fresh at the game's time
        with index.Reader("dvr") as reader:
            key = self.coax + "1"
            self.assertEqual(reader.programs([key], NOW, NOW+1)[key][0].title, "Cat Court")
            self.assertEqual(reader.programs([key], NOW, NOW+1, fresh_only=True), {})
        self.assertEqual(self.ids(), {"g1": ["1"]})

    def test_a_provider_sorted_lineup_numbers_as_its_playlist_does(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        patch = mock.patch.object(catalog, "DATA_DIR", data.name)
        patch.start()
        self.addCleanup(patch.stop)
        for pid, sid, num in (("fc", "a", 20), ("dvr-hdhr", "107AD491/2.1", 10)):
            catalog.atomic_write_json(catalog.cache_path(pid), {"streams": [{"stream_id": sid, "num": num}]})
        self.cfg["lineups"][0].update(sort="provider", start_number=100)
        self.write("dvr", (self.coax + "1", TITLE, NOW + H), ("107AD491/2.1", TITLE, NOW + H))
        self.assertEqual(self.ids(), {"g1": ["2", "1"]})
        self.assertNotIn("_pnum", self.cfg["channels"][0])

    def test_a_channel_saved_with_the_tuner_is_found_by_the_dvr_guide_key(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        patch = mock.patch.object(catalog, "DATA_DIR", data.name)
        patch.start()
        self.addCleanup(patch.stop)
        catalog.atomic_write_json(catalog.cache_path("p5"), {"device_id": "107AD491", "streams": [{"stream_id": "2.1"}]})
        catalog.atomic_write_json(catalog.cache_path("dvr-hdhr"), {"streams": [{"stream_id": "107AD491/2.1"}]})
        self.cfg = config(channel("2", "502", [("p5", "2.1")]))
        self.cfg["providers"].append({"id": "p5", "type": "hdhomerun"})
        self.write("dvr", ("107AD491/2.1", TITLE, NOW + H))
        self.assertEqual(self.ids(), {"g1": ["2"]})

    def test_another_game_on_the_station_does_not_count(self):
        self.write("dvr", (self.coax + "1", "Chicago Bears at Green Bay Packers", NOW + H))
        self.assertEqual(self.ids(), {})

    def test_a_dvr_listing_without_a_program_id_does_not_count(self):
        self.write("dvr", (self.coax + "1", TITLE, NOW + H), program_id="")
        self.assertEqual(self.ids(), {})

    def test_a_source_damaged_partway_gives_no_hits_and_a_missing_one_ends_its_streak(self):
        self.cfg["channels"][0]["guide"]["xmltv_id"] = "fox.us"
        self.write("dvr", ("107AD491/2.1", TITLE, NOW + H))
        self.write("xmltv-fc", ("fox.us", TITLE, NOW + H))
        real = index.Reader.programs

        def damaged_on_the_second(reader, chans, start, stop, **kwargs):
            if reader.source == "xmltv-fc" and start > NOW + H:
                reader.damaged = True
                return {}
            return real(reader, chans, start, stop, **kwargs)
        with mock.patch.object(index.Reader, "programs", damaged_on_the_second), \
                self.assertLogs("coax.sports.airs", logging.ERROR):
            out = airs.channels(self.cfg, [GAME, dict(GAME, key="g2", start=NOW + 3 * H)])
        self.assertEqual({k: [c["id"] for c in v] for k, v in out.items()}, {"g1": ["2"]})
        self.assertEqual(airs._failing, {"xmltv-fc"})
        os.remove(index.path("xmltv-fc"))
        self.ids()      # only for its side effect: a missing source ends its streak
        self.assertEqual(airs._failing, set())

    def test_replay_or_other_time_does_not_count(self):
        self.write("dvr", (self.coax + "1", TITLE, NOW + 4 * H))
        self.assertEqual(self.ids(), {})

    def test_without_a_channels_dvr_guide_the_xmltv_listing_counts(self):
        self.cfg = config(channel("1", "1215", [("fc", "a")], xmltv_id="fox.us"), url="")
        self.write("xmltv-fc", ("fox.us", TITLE, NOW + H), program_id="")
        self.assertEqual(self.ids(), {"g1": ["1"]})

    def test_a_channel_switched_off_or_in_no_lineup_does_not_count(self):
        self.cfg["channels"][0]["enabled"] = False
        self.cfg["lineups"][0]["channels"] = ["1"]
        self.write("dvr", (self.coax + "1", TITLE, NOW + H), ("107AD491/2.1", TITLE, NOW + H))
        self.assertEqual(self.ids(), {})

    def test_a_guide_that_cannot_be_read_logs_once_and_gives_nothing(self):
        self.write("dvr", (self.coax + "1", TITLE, NOW + H))
        with mock.patch.object(index.Reader, "programs", side_effect=OSError("disk")), \
                self.assertLogs("coax.sports.airs", logging.ERROR) as logs:
            self.assertEqual(self.ids(), {})
            self.assertEqual(self.ids(), {})     # the next plan: the same failure, not logged again
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.ids(), {"g1": ["1"]})
        with mock.patch.object(index.Reader, "programs", side_effect=OSError("disk")), \
                self.assertLogs("coax.sports.airs", logging.ERROR):     # a new streak is logged
            self.ids()

    def test_a_damaged_xmltv_index_keeps_the_dvr_hit(self):
        self.cfg["channels"][0]["guide"]["xmltv_id"] = "fox.us"
        self.write("dvr", ("107AD491/2.1", TITLE, NOW + H))
        self.write("xmltv-fc", ("fox.us", TITLE, NOW + H))
        with contextlib.closing(sqlite3.connect(index.path("xmltv-fc"))) as db:
            db.execute("DROP TABLE program")    # opens, then fails in the query
            db.commit()
        with self.assertLogs("coax", logging.WARNING):
            self.assertEqual(self.ids(), {"g1": ["2"]})


    def test_a_college_game_is_found_without_the_nicknames(self):
        game = dict(GAME, teams=[{"name": "Texas Longhorns"}, {"name": "Wake Forest Demon Deacons"}])
        self.write("dvr", (self.coax + "1", "Rose Bowl: Texas vs. Wake Forest", NOW + H))
        self.assertEqual([c["id"] for c in airs.channels(self.cfg, [game])["g1"]], ["1"])

    def test_a_tuner_known_both_ways_is_ruled_out_as_one(self):
        self.write("dvr", ("107AD491/2.1", "Carolina Panthers at Pittsburgh Steelers", NOW + H))
        self.cfg["providers"].append({"id": "hd", "type": "hdhomerun"})
        saved = {"hd": {"device_id": "107AD491"}}
        with index.Reader("dvr") as reader, mock.patch.object(catalog, "load", saved.get), \
                mock.patch.object(catalog, "find_stream", return_value={"stream_id": "x"}):
            direct = airs.tuners.keyer(self.cfg)({"provider": "hd", "stream_id": "2.1"})
            self.assertEqual(airs.own_shows(self.cfg, reader)(GAME), (set(), {direct}))

    def others(self, *programs, game=GAME, **kw):
        """The streams showing the game and those ruled out, given what the first own channel has on."""
        self.write("dvr", *[(self.coax + "1", title, NOW + H) for title in programs], **kw)
        with index.Reader("dvr") as reader:
            return airs.own_shows(self.cfg, reader)(game)

    def test_history_cannot_rule_out_an_own_channel(self):
        key = self.coax + "1"
        self.write("dvr", (key, "Carolina Panthers at Pittsburgh Steelers", NOW-60))
        self.write("dvr", (key, "Later", NOW+4*H))
        with index.Reader("dvr") as reader:
            self.assertIn(key, reader.programs([key], NOW+H, NOW+2*H))
            self.assertEqual(airs.own_shows(self.cfg, reader)(GAME), (set(), set()))

    def test_a_channel_showing_another_game_is_ruled_out(self):
        self.assertEqual(self.others("Carolina Panthers at Pittsburgh Steelers"), (set(), {("fc", "a")}))
        self.assertEqual(self.others(TITLE), ({("fc", "a")}, set()))
        self.assertEqual(self.others("Carolina Panthers at Pittsburgh Steelers", TITLE), ({("fc", "a")}, set()))
        self.assertEqual(self.others("NFL Football"), (set(), set()))    # names no teams: not settled
        self.assertEqual(self.others("Carolina Panthers at Pittsburgh Steelers", program_id=""), (set(), set()))
        self.assertEqual(self.others(TITLE, program_id=""), (set(), set()))    # a listing coax made proves nothing


if __name__ == "__main__":
    unittest.main()
