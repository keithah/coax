import datetime
import glob
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
from unittest import mock

import requests
import urllib3

from app import config as configmod, guide
from app.guide import eventindex, events, index, xmltv
from tests.test_event_groups import boards
from tests.test_guide_xmltv import FakeDownloads, XmltvTestBase, make_config


class IndexTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        old = guide.CACHE_DIR
        guide.CACHE_DIR = self.dir.name
        self.addCleanup(setattr, guide, "CACHE_DIR", old)
        index._notes.clear()
        index._bad.clear()
        index._logged.clear()
        self.now = 1796587200

    def write(self, source, programs, now=None, channel="c1", origin=""):
        w = index.Writer(source, now=now or self.now, origin=origin)
        w.channel(channel, {"name": "Chan"})
        for p in programs:
            w.program(channel, *p)
        return w.commit()

    def test_round_trip(self):
        n = self.now
        w = index.Writer("dvr", now=n)
        w.channel("c1", {"name": "One", "number": "5"})
        w.program("c1", n + 3600, n + 7200, "Second", "Sub", "Desc", "http://img/x.png", "ep01.02")
        w.program("c1", n, n + 3600, "First")
        self.assertEqual(w.commit(), 2)
        with index.open_reader("dvr") as r:
            self.assertEqual(r.channels(), {"c1": {"name": "One", "number": "5"}})
            got = r.programs(["c1"], n - 100, n + 10000)["c1"]
            self.assertEqual([p.title for p in got], ["First", "Second"])
            self.assertEqual(got[1], index.Program("c1", n + 3600, n + 7200, "Second", "Sub", "Desc",
                                                   "http://img/x.png", "EP0102"))
            self.assertEqual(r.meta["programs"], 2)

    def test_only_ids_of_one_program_are_kept(self):
        """SH is a whole series, or "Paid Programming" everywhere. A provider's own id can mean anything."""
        ids = {"EP01234567.0012": "EP012345670012", "MV00012345.0000": "MV000123450000", " ep01.02 ": "EP0102",
               "SH00018825.0000": "", "SP00012345.0000": "", "EPG12": "", "EP": "", "MVP1": "", "12345": "", None: ""}
        self.write("dvr", [(self.now + i, self.now + 60, "A", "", "", "", pid) for i, pid in enumerate(ids)])
        with index.Reader("dvr") as r:
            self.assertEqual([p.program_id for p in r.programs(["c1"], 0, self.now + 100)["c1"]], [*ids.values()])

    def test_program_id_digits(self):
        self.write("dvr", [(self.now, self.now + 60, "A", "", "", "", "EP01234567.0012")])
        with index.open_reader("dvr") as r:
            self.assertEqual(r.programs(["c1"], 0, self.now + 100)["c1"][0].program_id, "EP012345670012")

    def test_horizon_is_latest_stop(self):
        n = self.now
        self.write("dvr", [(n, n + 3600, "A"), (n + 3600, n + 9000, "B")])
        self.assertEqual(index.horizon("dvr"), n + 9000)
        self.assertIsNone(index.horizon("nothing"))

    def test_refresh_preserves_only_missing_completed_history_of_the_same_feed(self):
        n = self.now
        old = [(n-500, n-400, "Keep", "Sub", "Desc", "http://img/x.png", "EP0102", "S1", ("A", "B")),
               (n-400, n-300, "Inferred", "", "", "", "", "", (), False),
               (n-300, n-100, "Old"), (n-100, n+10, "Live")]
        self.write("xmltv-a", old, origin="a")
        with index.Reader("xmltv-a") as reader:
            kept = reader.programs(["c1"], n-index.KEEP_BEFORE, n-300)["c1"]
        self.assertEqual(len(kept), 2)
        self.write("xmltv-a", [(n-210, n-100, "Correction"), (n-100, n+10, "Now")], origin="a")
        with index.Reader("xmltv-a") as reader:
            rows = reader.programs(["c1"], n-index.KEEP_BEFORE, n+100)["c1"]
            self.assertEqual(rows[:2], kept)
            self.assertEqual([reader.has_explicit_stop(p) for p in rows[:2]], [True, False])
            self.assertEqual([p.title for p in rows[2:]], ["Correction", "Now"])
        self.assertEqual(self.write("xmltv-a", [(n, n+100, "Different")], origin="b"), 1)
        self.assertEqual(self.write("xmltv-a", [(n+200, n+300, "Other")], now=n+200, channel="c2", origin="b"), 1)

    def test_refresh_keeps_the_current_show_for_replay_but_drops_unstarted_shows(self):
        n = self.now
        self.write("xmltv-a", [(n-100, n+100, "Current"), (n+100, n+150, "Unstarted")], origin="a")
        for now in (n, n+120):
            self.write("xmltv-a", [(n+150, n+200, "Next")], now=now, origin="a")
            with index.Reader("xmltv-a") as reader:
                rows = reader.programs(["c1"], n-100, n+200)["c1"]
                self.assertEqual([p.title for p in rows], ["Current", "Next"])

    def test_history_stops_at_the_disk_reserve_without_losing_the_fresh_schedule(self):
        n = self.now
        self.write("xmltv-a", [(n-200, n-100, "First"), (n-100, n, "Second")], origin="a")
        with index.Writer("xmltv-a", now=n, origin="a") as writer:
            writer.program("c1", n, n+100, "New")
            with mock.patch.object(index, "BATCH", 1), mock.patch.object(
                    index, "_check_room", side_effect=[None, None, index.NoRoom()]):
                self.assertEqual(writer.commit(), 1)
        with index.Reader("xmltv-a") as reader:
            self.assertEqual([p.title for p in reader.programs(["c1"], n-300, n+100)["c1"]], ["New"])

    def test_matching_can_exclude_history_from_search_and_start_times(self):
        n = self.now
        self.write("xmltv-a", [(n-100, n, "Game old")], origin="a")
        self.write("xmltv-a", [(n, n+100, "Game new")], origin="a")
        with index.Reader("xmltv-a") as reader:
            for fresh, want in ((True, ["Game new"]), (False, ["Game old", "Game new"])):
                hits = reader.search("Game", ["c1"], n-200, n+200, 10, fresh_only=fresh)
                self.assertEqual([p.title for p in hits], want)
                hits = reader.starting([(n-200, n+200)], ["c1"], lambda *_: True, fresh_only=fresh)
                self.assertEqual([p.title for p in hits], want)

    def test_history_reapplies_current_login_redaction(self):
        n = self.now
        image = "https://example.test/secretword/img.png"
        self.write("xmltv-a", [(n-200, n-100, "Keep", "Sub", "secretword", image)], origin="a")
        with index.Reader("xmltv-a") as reader:
            old = reader.programs(["c1"], n-300, n)["c1"][0]
            self.assertEqual((old.desc, old.image), ("secretword", image))
        logins = guide.Logins({"providers": [{"lines": [{"username": "someone", "password": "secretword"}]}]})
        with index.Writer("xmltv-a", now=n, origin="a", logins=logins) as writer:
            writer.program("c1", n, n+100, "New")
            writer.commit()
        with index.Reader("xmltv-a") as reader:
            kept = reader.programs(["c1"], n-300, n)["c1"][0]
            self.assertEqual((kept.title, kept.desc, kept.image), ("Keep", "", ""))

    def test_gap_keeps_completed_history_only_on_declared_channels(self):
        n = self.now
        self.write("dvr", [(n-100, n, "Old"), (n, n+100, "Stale")], origin="same")
        with index.Writer("dvr", now=n, origin="same") as writer:
            writer.channel("c1", {"name": "Gap"})
            writer.program("c2", n, n+100, "Live")
            self.assertEqual(writer.commit(), 2)
        with index.Reader("dvr") as reader:
            self.assertEqual([p.title for p in reader.programs(["c1"], n-200, n+200)["c1"]], ["Old"])

    def test_damaged_history_does_not_block_a_fresh_schedule(self):
        n = self.now
        self.write("dvr", [(n-100, n, "Old")], origin="same")
        previous = index.Reader("dvr")
        previous._fields = "p.missing_column"
        with mock.patch.object(index, "open_reader", return_value=previous):
            self.assertEqual(self.write("dvr", [(n, n+100, "Live")], origin="same"), 1)
        self.assertTrue(previous.damaged)
        with index.Reader("dvr") as reader:
            self.assertEqual(reader.programs(["c1"], n, n+100)["c1"][0].title, "Live")

    def test_guide_address_is_not_saved_in_the_index(self):
        url = "https://example.test/listings?password=private-marker"
        sink = index.provider_sink("private", url)
        sink.element(ET.Element("channel", id="c"))
        sink.commit()
        with open(index.path("xmltv-private"), "rb") as db:
            self.assertNotIn(b"private-marker", db.read())
        with index.Reader("xmltv-private") as reader:
            import hashlib
            self.assertNotEqual(reader.origin, hashlib.sha256(url.encode()).hexdigest())
            self.assertEqual(reader.origin, index._history_origin(url, None))
            with mock.patch.object(index, "_history_key"):
                index.set_history_key("first")
                first = index._history_origin(url, None)
                index.set_history_key("second")
                self.assertNotEqual(index._history_origin(url, None), first)
                index.set_history_key("first")
                self.assertEqual(index._history_origin(url, None), first)

    def test_startup_binds_history_to_the_server_before_background_work(self):
        from app import main, tz
        app = mock.Mock(identity={"key": "server-key"})
        store = mock.Mock()
        store.load.return_value = {"server": {}}
        with mock.patch.multiple(main, setup_logging=mock.DEFAULT, set_data_dir=mock.DEFAULT,
                                 start_hub=mock.Mock(return_value=None), migrate_users=mock.DEFAULT,
                                 reown_recordings=mock.Mock(side_effect=StopIteration)), \
                mock.patch.object(main.configmod, "ConfigStore", return_value=store), \
                mock.patch.object(main.servermod, "App", return_value=app), mock.patch.object(tz, "apply"), \
                mock.patch.object(index, "set_history_key") as bind:
            with self.assertRaises(StopIteration):
                main.main([])
            bind.assert_called_once_with("server-key")

    def test_no_history_from_an_index_without_explicit_stops(self):
        n = self.now
        self.write("dvr", [(n-100, n, "Old")], origin="same")
        db = sqlite3.connect(index.path("dvr"))
        with db:
            db.execute("ALTER TABLE program DROP COLUMN explicit_stop")
        db.close()
        with mock.patch.object(index.Reader, "history", side_effect=AssertionError("incompatible format")):
            self.assertEqual(self.write("dvr", [(n, n+100, "Live")], origin="same"), 1)

    def test_line_server_identifies_a_guide_without_a_provider_server(self):
        provider = {"type": "xtream", "server": "", "lines": [
            {"server": "http://first.test"}, {"server": "http://second.test"}]}
        first = index._history_origin("http://first.test/xmltv.php", provider)
        self.assertEqual(first, index._history_origin("http://second.test/xmltv.php", provider))
        self.assertNotEqual(first, index._history_origin("http://unrelated.test/xmltv.php", provider))

    def test_provider_history_with_a_rotated_xtream_line(self):
        n = self.now

        def stamp(ts):
            return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(ts))

        provider = {"id": "rotation", "type": "xtream", "server": "http://tv.test", "lines": [
            {"server": "http://tv.test"}, {"server": "http://other.test"}]}
        for offset, start, host in ((0, n-100, "tv.test"), (5*3600, n+100, "other.test")):
            with mock.patch.object(index, "time", wraps=time) as clock:
                clock.time.return_value = n + offset
                provider["lines"][0]["enabled"] = not offset
                sink = index.provider_sink("rotation", f"http://{host}/xmltv.php?line={offset}", provider)
                self.assertIsNotNone(sink)
                sink.element(ET.Element("channel", id="c"))
                elem = ET.Element("programme", channel="c", start=stamp(start), stop=stamp(start+200))
                ET.SubElement(elem, "title").text = "Listing"
                sink.element(elem)
                sink.commit()
        with index.Reader("xmltv-rotation") as reader:
            self.assertEqual([p.start for p in reader.programs(["c"], n-200, n+300)["c"]], [n-100, n+100])

    def test_window_kept(self):
        n = self.now
        history, d14 = index.KEEP_BEFORE, index.KEEP_AHEAD
        self.write("dvr", [
            (n - history - 100, n - history - 1, "gone-old"),
            (n - history - 100, n - history + 1, "kept-old"),
            (n + d14 + 1, n + d14 + 100, "gone-far"),
            (n + d14 - 1, n + d14 + 100, "kept-far"),
        ])
        with index.open_reader("dvr") as r:
            got = r.programs(["c1"], 0, n + 10 * d14)["c1"]
        self.assertEqual([p.title for p in got], ["kept-old", "kept-far"])

    def test_times(self):
        self.assertEqual(index.parse_time("20261206150000 -0500"), 1796587200)
        self.assertEqual(index.parse_time("20261206200000"), 1796587200)
        self.assertEqual(index.parse_time("202612062000"), 1796587200)
        self.assertIsNone(index.parse_time("soon"))
        self.assertIsNone(index.parse_time("20261340200000"))

    def test_missing_stop(self):
        t = self.now
        w = index.Writer("dvr", now=t)
        w.channel("c1", {})
        w.program("c1", t, None, "A")
        w.program("c1", t + 1800, None, "B")
        w.commit()
        with index.open_reader("dvr") as r:
            got = r.programs(["c1"], 0, t + 10000)["c1"]
        self.assertEqual([p.stop for p in got], [t + 1800, t + 5400])
        # The next program is too far away to be this one's end: an hour is guessed.
        later = t + index.MAX_GUESSED_STOP_GAP + 60
        w = index.Writer("dvr", now=t)
        w.channel("c1", {})
        w.program("c1", t, None, "A")
        w.program("c1", later, later + 60, "B")
        w.commit()
        with index.open_reader("dvr") as r:
            got = r.programs(["c1"], 0, later + 120)["c1"]
        self.assertEqual([p.stop for p in got], [t + 3600, later + 60])

    def test_search_words(self):
        n = self.now
        self.write("dvr", [
            (n, n + 3600, "NFL Football", "Ravens at Bills"),
            (n, n + 3600, "Pokémon"),
            (n, n + 3600, "Movie", "", "Jets visit Giants"),
            (n, n + 3600, "Other", "Has sub", "Cowboys hidden"),
        ])
        with index.open_reader("dvr", now=n) as r:
            def find(text):
                return [p.title for p in r.search(text, {"c1"}, n, n + 7200, 10)]
            self.assertEqual(find("rav bil"), ["NFL Football"])
            self.assertEqual(find("pokemon"), ["Pokémon"])
            self.assertEqual(find("ravens jets"), [])
            self.assertEqual(find("jets"), ["Movie"])
            self.assertEqual(find("cowboys"), [])

    def test_search_punctuation(self):
        n = self.now
        self.write("dvr", [(n, n + 3600, "9-1-1"), (n, n + 3600, "A&E Live")])
        with index.open_reader("dvr", now=n) as r:
            for text in ['A&E', '9-1-1', '"', '*', '&', 'NEAR(', 'title:', '""', 'a"b', 'AND', '(', '-x']:
                r.search(text, {"c1"}, n, n + 7200, 10)
            self.assertEqual([p.title for p in r.search("9-1-1", {"c1"}, n, n + 7200, 10)], ["9-1-1"])
            self.assertEqual([p.title for p in r.search("A&E", {"c1"}, n, n + 7200, 10)], ["A&E Live"])
            self.assertEqual(r.search("&", {"c1"}, n, n + 7200, 10), [])
            self.assertEqual(r.search("   ", {"c1"}, n, n + 7200, 10), [])

    def test_search_prefixes_and_accents(self):
        n = self.now
        self.write("dvr", [(n, n + 3600, "Café Élan", "Señor Gato"), (n, n + 3600, "9-1-1: Raccoon Alley"),
                           (n, n + 3600, "A&E Live"), (n, n + 3600, "1-9-1"), (n, n + 3600, "E A")])
        with index.open_reader("dvr", now=n) as r:
            def find(text):
                return [p.title for p in r.search(text, {"c1"}, n, n + 7200, 10)]
            for text in ("cafe elan", "CAFÉ", "caf él", "senor", "señ gat"):
                self.assertEqual(find(text), ["Café Élan"], text)
            for text in ("9-1-1", "9-1-1 racc", "9-1-1:", "alley 9-1"):
                self.assertEqual(find(text), ["9-1-1: Raccoon Alley"], text)
            self.assertEqual(find("a&e"), ["A&E Live"])
            self.assertEqual(find("afe"), [])

    def test_search_table_keeps_no_text(self):
        n = self.now
        self.write("dvr", [(n, n + 3600, "Raccoon Court", "Pilot")])
        db = sqlite3.connect(index.path("dvr"))
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT rowid, text FROM search").fetchall(), [(1, None)])

    def test_search_only_wanted_channels(self):
        n = self.now
        w = index.Writer("dvr", now=n)
        for ch in ("a", "b"):
            w.channel(ch, {})
        for i in range(5):
            w.program("a", n + i, n + 3600, "Show")
        w.program("b", n + 100, n + 3600, "Show")
        w.commit()
        with index.open_reader("dvr", now=n) as r:
            got = r.search("show", {"b"}, n, n + 7200, 1)
            self.assertEqual([p.channel for p in got], ["b"])
            self.assertEqual(r.search("show", set(), n, n + 7200, 5), [])

    def test_near(self):
        n = self.now
        self.write("dvr", [(n, n + 600, "A"), (n + 5000, n + 6000, "B")])
        with index.open_reader("dvr", now=n) as r:
            self.assertEqual([p.title for p in r.near(n + 100, 300, {"c1"})], ["A"])
            self.assertEqual(r.near(n + 100, 300, set()), [])

    def test_starting(self):
        n = self.now
        self.write("dvr", [(n, n + 60, "A"), (n + 100, n + 200, "B"), (n + 300, n + 400, "C", "", "", "", "EP1"),
                           (n + 5000, n + 6000, "A"), (n + 9000, n + 9100, "A")])
        with index.open_reader("dvr", now=n) as r:
            found = r.starting([(n, n + 300), (n + 5000, n + 5000)], {"c1"}, lambda t, pid: t == "A" or pid == "EP1")
            self.assertEqual([(p.title, p.start - n) for p in found], [("A", 0), ("C", 300), ("A", 5000)])
            self.assertEqual(r.starting([(n, n + 300)], {"c2"}, lambda t, pid: True), [])
            self.assertEqual(r.starting([(n, n + 300)], set(), lambda t, pid: True), [])

    def test_covered_does_not_read_the_programs(self):
        """A provider's file can have hundreds of megabytes of them, and the page asks every minute."""
        n = self.now
        self.write("dvr", [(n, n + 7200, "Long one"), (n + 600, n + 1200, "Starts later, ends sooner"),
                           (n + 7000, None, "No end given")])
        asked = []
        for now, covered in ((n + 7100, {"c1"}), (n + 7000 + 3600, set())):
            with index.Reader("dvr", now=now) as r:
                r._db.set_trace_callback(asked.append)
                self.assertEqual(r.covered(), covered)
        self.assertNotIn("program", " ".join(asked))

    def test_covered(self):
        n = self.now
        w = index.Writer("dvr", now=n)
        w.channel("a", {})
        w.channel("b", {})
        w.program("a", n - 600, n - 60, "ended")
        w.program("b", n - 600, n + 60, "running")
        w.commit()
        with index.open_reader("dvr", now=n) as r:
            self.assertEqual(r.covered(), {"b"})

    def test_empty_never_replaces(self):
        n = self.now
        self.write("dvr", [(n, n + 60, "A")])
        w = index.Writer("dvr", now=n)
        with self.assertRaises(ValueError):
            w.commit()
        self.assertEqual(glob.glob(os.path.join(self.dir.name, ".tmp-guide-*")), [])
        with index.open_reader("dvr") as r:
            self.assertEqual(r.meta["programs"], 1)
        self.write("events", [(n, n + 60, "A")])
        self.assertEqual(index.Writer("events", now=n).commit(empty=True), 0)
        with index.open_reader("events") as r:
            self.assertEqual(r.meta["programs"], 0)
        # Nothing there yet: an empty first commit is allowed.
        self.assertEqual(index.Writer("xmltv-p1", now=n).commit(), 0)

    def test_discard_leaves_nothing(self):
        w = index.Writer("dvr", now=self.now)
        w.program("c1", self.now, self.now + 60, "A")
        w.discard()
        w.discard()
        self.assertEqual(os.listdir(self.dir.name), [])
        w = index.Writer("dvr", now=self.now)
        w.program("c1", self.now, self.now + 60, "A")
        w.commit()
        w.discard()
        self.assertEqual(os.listdir(self.dir.name), ["guide-dvr.db"])

    def test_bad_source_name(self):
        for bad in ("../x", "a/b", "", "x y", "-x", "x" * 65, "xmltv-../x", "xmltv-a/b", "xmltv-x y",
                    "xmltv-" + "x" * 65):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                index.path(bad)

    def test_every_id_the_config_allows(self):
        for source_id in ("x" * 58, "x" * 59, "x" * 64, "_x", "-"):
            self.assertTrue(configmod.ID_PATTERN.match(source_id))
            source = "xmltv-" + source_id
            with self.subTest(source=source):
                self.write(source, [(self.now, self.now + 600, "Show")])
                self.assertEqual(index.status()[source], {"read_at": self.now, "programs": 1, "error": ""})

    def test_damaged_file(self):
        with open(index.path("dvr"), "w") as f:
            f.write("x" * 100)
        with self.assertLogs("coax.guide.index", "WARNING"):
            self.assertIsNone(index.open_reader("dvr"))
        self.assertTrue(index.status()["dvr"]["error"])

    def test_damaged_inside(self):
        n = self.now
        self.write("dvr", [(n, n + 600, "Show")] * 3000)
        p = index.path("dvr")
        size = os.path.getsize(p)
        with open(p, "r+b") as f:
            f.seek(4096)
            f.write(b"\xff" * (size - 4096 - 1024))
        with self.assertLogs("coax.guide.index", "WARNING"):
            r = index.open_reader("dvr", now=n)
            if r is not None:
                with r:
                    self.assertEqual(r.programs(["c1"], 0, n + 99999), {})
                    self.assertEqual(r.search("show", {"c1"}, 0, n + 99999, 5), [])
                    self.assertEqual(r.covered(), set())
                    self.assertEqual(r.near(n, 99, {"c1"}), [])
        self.assertTrue(index.status()["dvr"]["error"])

    def test_query_failure_returns_empty(self):
        n = self.now
        self.write("dvr", [(n, n + 600, "Show")])
        r = index.open_reader("dvr", now=n)
        r._db.close()
        with self.assertLogs("coax.guide.index", "WARNING"):
            self.assertEqual(r.search("show", {"c1"}, 0, n + 999, 5), [])
            self.assertEqual(r.programs(["c1"], 0, n + 999), {})
            self.assertEqual(r.covered(), set())
            self.assertEqual(r.channels(), {})
        self.assertTrue(index.status()["dvr"]["error"])

    def test_missing_file(self):
        self.assertIsNone(index.open_reader("dvr"))
        self.assertIsNone(index.stamp("dvr"))
        self.assertEqual(index.status(), {})

    def test_stamp_changes(self):
        """A changed stop can fit in the same number of pages within one filesystem clock tick."""
        n = self.now
        self.write("dvr", [(n, n + 60, "A")])
        path = index.path("dvr")
        os.utime(path, (n, n))
        size = os.path.getsize(path)
        a = index.stamp("dvr")
        self.write("dvr", [(n, n + 120, "A")])
        os.utime(path, (n, n))
        self.assertEqual(os.path.getsize(path), size)
        self.assertNotEqual(a, index.stamp("dvr"))

    def test_replaced_while_open(self):
        n = self.now
        self.write("dvr", [(n, n + 60, "First")])
        with index.open_reader("dvr") as r:
            self.write("dvr", [(n, n + 60, "Second")])
            self.assertEqual(r.programs(["c1"], 0, n + 100)["c1"][0].title, "First")
        with index.open_reader("dvr") as r:
            self.assertEqual(r.programs(["c1"], 0, n + 100)["c1"][0].title, "Second")

    def test_note_redacts(self):
        index.note("xmltv-p1", "GET http://h/xmltv.php?username=someuser&password=somepass failed")
        err = index.status()["xmltv-p1"]["error"]
        self.assertNotIn("someuser", err)
        self.assertNotIn("somepass", err)
        self.assertIn("failed", err)
        self.assertIsNone(index.status()["xmltv-p1"]["read_at"])
        index.note("xmltv-p1", "")
        self.assertEqual(index.status(), {})

    def test_status_lists_files(self):
        n = self.now
        self.write("dvr", [(n, n + 60, "A")])
        st = index.status()
        self.assertEqual(st["dvr"]["programs"], 1)
        self.assertEqual(st["dvr"]["error"], "")
        self.assertIsInstance(st["dvr"]["read_at"], int)



def stamp(seconds):
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(seconds))


def feed(extra=""):
    now = time.time()
    a, b, c = stamp(now), stamp(now + 3600), stamp(now + 7200)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<tv>\n'
        '<programme start="%s" stop="%s" channel="early.us"><title>Early Bird</title></programme>\n'
        '<channel id="cnn.us"><display-name>CNN</display-name><icon src="http://i/c.png"/></channel>\n'
        '<channel id="espn.us"><display-name>ESPN</display-name></channel>\n'
        '<programme start="%s" stop="%s" channel="cnn.us"><title>CNN Newsroom</title>'
        '<episode-num system="dd_progid">EP01.0002</episode-num></programme>\n'
        '<programme start="%s" stop="%s" channel="cnn.us"><title>CNN @ 11PM</title></programme>\n'
        '<programme start="%s" stop="%s" channel="espn.us"><title>SportsCenter</title></programme>\n'
        '<programme start="%s" stop="%s" channel="orphan.us"><title>Lonely Show</title></programme>\n'
        '%s</tv>\n' % (a, b, a, b, b, c, a, b, a, b, extra)).encode()


class LoginsTest(unittest.TestCase):
    """guide.Logins, and the Writer that applies it to every source."""

    def setUp(self):
        self.logins = guide.Logins({"providers": [{"lines": [
            {"username": "someuser", "password": "somepass"}, {"username": "ab", "password": "p w/1"}, None]}, {}]})

    def test_text(self):
        for text, want in (
                ("Cats", "Cats"), ("ab", "ab"), ("24/7 Cats", "24/7 Cats"), ("Fate//Zero: A", "Fate//Zero: A"),
                ("http://host.example/x", ""), ("Cats rtmp://host.example/a b/c", "Cats"),
                ("host.example/live/someuser/somepass/1.ts", ""), ("/ab/p w/1/1.ts", ""), (None, ""),
                ("somepass", ""), ("The password is somepass today", ""), ("Live someuser", "Live someuser"), ("someuser:somepass@host.example/x", ""),
                ("host.example/get.php?username=x&password=y", "")):
            with self.subTest(text=text):
                self.assertEqual(self.logins.text(text), want)

    def test_shown_in(self):
        for text, want in (("http://host.example/scores", False), ("Live someuser", False), ("ab", False),
                           ("http://x.example/?username=x&password=y", False), ("/live/someuser/somepass/1.ts", True),
                           ("it is somepass", True), ("someuser%2Fsomepass", True), ("http://ab:cd@host.example/", True)):
            with self.subTest(text=text):
                self.assertIs(bool(self.logins.shown_in(text)), want)
        short = guide.Logins({"providers": [{"lines": [{"username": "alice", "password": "pw123"},
                                                       {"username": "bob", "password": "news"}]}]})
        for text, want in (("The password is pw123", True), ("http://h.example/get.php?user=alice&pass=pw123", True),
                           ("http://h.example/?token=news", True), ("The news at 8", False), ("xpw1234", False),
                           ("http://h.example/news", False)):
            with self.subTest(text=text):
                self.assertIs(bool(short.shown_in(text)), want)
        self.assertFalse(guide.Logins({}).shown_in("a/b http://x.example/?username=x&password=y"))

    def test_no_url_is_linear(self):
        """A long run of letters without "://" right after it is scanned once (it backtracked per letter, seconds)."""
        for text, want in (("1http://x", "1"), ("Cats 12://x http://y", "Cats 12://x"), ("a.b-http://x", "")):
            self.assertEqual(guide.no_url(text), want, text)
        text = "a" * 30000 + " ://"
        started = time.monotonic()
        self.assertEqual(guide.no_url(text), text)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_a_path_that_ends_with_the_password(self):
        for text in ("host.example/live/someuser/somepass", "host.example/someuser/somepass?x=1", "x/someuser/somepass#a",
                     "(host.example/someuser/somepass)", "x%2Fsomeuser%2Fsomepass", "host.example/someuser/somepass.ts", "someuser/somepass",
                     "Cats someuser/somepass/1.ts", "Cats\nsomeuser/somepass", "(someuser/somepass)"):
            self.assertEqual(self.logins.text(text), "", text)
        for text in ("x/someuser/somepassage", "x/someuser/somepass-2", "asomeuser/somepass", "x/someuser"):
            self.assertEqual(self.logins.text(text), text)
        self.assertEqual(guide.Logins({}).text("a/b"), "a/b")

    def test_link(self):
        for url, ok in (("http://img.example/ok.png", True), ("http://host.example/someuser/somepass/1.png", False),
                        ("http://img.example/x?u=%73omeuser", False), ("http://img.example/ab/x.png", False),
                        ("http://img.example/cab/x.png", True), ("http://img.example/x?p=p+w%2F1", False),
                        ("http://me:secret@img.example/x.png", False), ("http://img.example/a@b.png", True),
                        ("http://img.example/x?username=other&password=other", False), ("", True)):
            with self.subTest(url=url):
                self.assertEqual(self.logins.link(url), url if ok else "")

    def test_logins_of_playlist_urls(self):
        """An M3U provider has no login on its lines. The one in its addresses is in the stream URLs as well."""
        for key in ("m3u_url", "xmltv_url"):
            for url, user, password in (
                    ("http://h.example/get.php?username=m3uuser&password=m3upass&type=m3u", "m3uuser", "m3upass"),
                    ("http://h.example/get.php?type=m3u&PASSWORD=m3upass&Username=m3uuser#x", "m3uuser", "m3upass"),
                    ("http://h.example/get.php?username=m%40u&password=p+w%2F1", "m@u", "p w/1"),
                    ("http://h.example/get.php?username=m3uuser&password=m3u+pass", "m3uuser", "m3u+pass"),
                    ("http://m3uuser:m3u%21pass@h.example/list.m3u", "m3uuser", "m3u!pass"),
                    ("http://m3uuser:m3upass@[broken/list.m3u", "m3uuser", "m3upass")):
                with self.subTest(key=key, url=url):
                    logins = guide.Logins({"providers": [{"lines": [{"id": 1}], key: url}]})
                    self.assertEqual(logins.text("h.example/live/%s/%s/1.ts" % (user, password)), "")
                    for secret in (user, password):
                        link = "http://img.example/%s/1.png" % urllib.parse.quote(secret, safe="")
                        self.assertEqual(logins.link(link), "")
                    self.assertEqual(logins.link("http://i.example/get/m3u/1.png"), "http://i.example/get/m3u/1.png")
                    self.assertEqual(logins.text("M3U Cats"), "M3U Cats")

    def test_other_names_of_a_login_in_a_playlist_url(self):
        for query, login in (("user=m3uuser&pass=m3upass", "m3uuser/m3upass"), ("username=m3uuser&pass=m3upass", "m3uuser/m3upass"),
                             ("user=m3uuser&token=m3upass", "m3uuser/m3upass"), ("token=m3upass", "m3upass"),
                             ("API_KEY=m3upass", "m3upass"), ("username=other&user=m3uuser&pass=m3upass", "m3uuser/m3upass")):
            with self.subTest(query=query):
                logins = guide.Logins({"providers": [{"m3u_url": "http://h.example/list?type=m3u&" + query}]})
                self.assertEqual(logins.text("Cats %s" % login), "")
                for link in ("http://h.example/live/%s/a.m3u8" % login, "http://h.example/a.m3u8?t=m3upass"):
                    self.assertEqual(logins.link(link), "", link)
                for link in ("http://cdn.example/a.m3u8?token=another", "http://cdn.example/a.m3u8?user=1&pass=2"):   # the CDN's own
                    self.assertEqual(logins.link(link), link)

    def test_short_logins_of_playlist_urls(self):
        """As on a line: under 6 characters only as a whole part of a URL. An empty one is none."""
        logins = guide.Logins({"providers": [
            {"m3u_url": "http://h.example/get.php?username=cat&password=12345"},
            {"m3u_url": "http://h.example/get.php?username=&password=", "xmltv_url": None},
            {"m3u_url": "http://:@h.example/list.m3u", "xmltv_url": "http://h.example/guide.xml"}]})
        for url, ok in (("http://img.example/cats/1.png", True), ("http://img.example/123456.png", True),
                        ("http://img.example/x.png?v=123456", True), ("http://img.example/cat/1.png", False),
                        ("http://img.example/x.png?v=12345", False), ("http://h.example//1.png", True)):
            with self.subTest(url=url):
                self.assertEqual(logins.link(url), url if ok else "")
        self.assertEqual(logins.text("cat 12345"), "cat 12345")

    def test_encoded_logins_in_text_and_keys(self):
        logins = guide.Logins({"providers": [{"lines": [{"username": "some user", "password": "pass/word!"}]}]})
        for login in ("live/some%20user/pass%2Fword%21/9", "live/some+user/pass%2fword!/9", "x%2Fsome%20user%2Fpass%2Fword!%2F9",
                      "guide%3Fusername=a%26password=b", "get?user%6Eame=a", "http%3A%2F%2Fhost.example%2Fcats.ts"):
            self.assertEqual(logins.text("Cats " + login), "", login)
        for safe in ("100% Wolf", "50%25 off", "Love + Hate", "cats+1.us", "caf%C3%A9.us", "A+E", "%"):
            self.assertEqual(logins.text(safe), safe)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(guide, "CACHE_DIR", folder):
            writer = index.Writer("xmltv-p1", now=1796587200, logins=logins)
            for key in ("live/some%20user/pass%2Fword%21/9", "cats+1.us", "caf%C3%A9.us"):
                writer.channel(key, {"names": ["Cats"]})
                writer.program(key, 1796587200, None, "Cats")
            writer.commit()
            with index.Reader("xmltv-p1") as r:
                self.assertEqual(set(r.channels()), {"cats+1.us", "caf%C3%A9.us"})

    def test_writer_cleans_every_text_of_a_channel(self):
        url = "http://host.example/live/someuser/somepass/9.ts"
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(guide, "CACHE_DIR", folder):
            w = index.Writer("dvr", now=1000, logins=self.logins)
            w.channel("a", {"id": "a/1", "device": "d", "call_sign": url, "number": url, "source": "Cats " + url,
                            "station": url, "collections": ["Dogs", url], "any": url, "hd": True, "favorite": None})
            w.program("a", 1000, 2000, "Cats")
            w.commit()
            with index.Reader("dvr") as r:
                self.assertEqual(r.channels(), {"a": {
                    "id": "a/1", "device": "d", "call_sign": "", "number": "", "source": "Cats", "station": "",
                    "collections": ["Dogs"], "any": "", "hd": True, "favorite": None}})

    def test_key_with_a_url_or_login_is_left_out(self):
        url = "http://host.example/live/someuser/somepass/9.ts"
        bad = [url, "host.example/live/someuser/somepass/9.ts", "x?username=someuser&password=somepass"]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(guide, "CACHE_DIR", folder):
            w = index.Writer("xmltv-p1", now=1000, logins=self.logins)
            with mock.patch.object(w.logins, "text", wraps=w.logins.text) as text:
                for key in bad + ["cats.us"]:
                    w.channel(key, {"names": ["Cats"]})
                    for start in (1000, 2000, 3000):
                        w.program(key, start, start + 1000, "Cats")
                self.assertEqual(sum(1 for c in text.call_args_list if c.args[0] in bad), len(bad))     # once a key
            self.assertEqual(w.commit(), 3)
            with index.Reader("xmltv-p1") as r:
                self.assertEqual(list(r.channels()), ["cats.us"])
            with open(index.path("xmltv-p1"), "rb") as f:
                self.assertNotIn(b"somepass", f.read())

    def test_writer(self):
        url = "http://host.example/live/someuser/somepass/9.ts"
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(guide, "CACHE_DIR", folder):
            w = index.Writer("dvr", now=1000, logins=self.logins)
            w.channel("a", {"id": "a", "name": url, "logo": url})
            w.channel("b", {"names": [url, "Cats"], "icon": "http://img.example/b.png"})
            w.program("a", 1000, 2000, url)
            w.program("b", 1000, 2000, "Cats", "Pilot " + url, "Text " + url, url)
            self.assertEqual(w.commit(), 1)
            with index.Reader("dvr") as r:
                self.assertEqual(r.channels(), {"a": {"id": "a", "name": "", "logo": ""},
                                                "b": {"names": ["Cats"], "icon": "http://img.example/b.png"}})
                self.assertEqual(r.programs(["a", "b"], 0, 9999),
                                 {"b": [index.Program("b", 1000, 2000, "Cats", "Pilot", "Text", "", "")]})


class ProviderIndexTest(XmltvTestBase):
    def test_only_provider_stops_are_explicit(self):
        t = int(time.time())
        self.mapping["http://p1.test/xmltv"] = feed(
            f'<programme channel="ring" start="{stamp(t)}"><title>Prelims</title></programme>'
            f'<programme channel="ring" start="{stamp(t)}" stop="{stamp(t + 1800)}"><title>Preview</title></programme>'
            f'<programme channel="ring" start="{stamp(t + 1800)}" stop="{stamp(t + 1800)}"><title>Fight</title></programme>'
            f'<programme channel="ring" start="{stamp(t + 5400)}" stop="unknown"><title>Recap</title></programme>')
        self.refresh()
        with index.Reader("xmltv-p1") as r:
            got = r.programs(["ring"], t, t + 10000)["ring"]
            self.assertEqual([(p.title, p.stop - t, r.has_explicit_stop(p)) for p in got], [
                ("Prelims", 1800, False), ("Preview", 1800, True), ("Fight", 5400, False), ("Recap", 9000, False)])

    def test_older_index_does_not_vouch_for_a_stop(self):
        with index.Writer("xmltv-p1", now=1000) as w:
            w.program("ring", 1000, 2000, "Prelims")
            w.commit()
        db = sqlite3.connect(index.path("xmltv-p1"))
        self.addCleanup(db.close)
        db.execute("ALTER TABLE program DROP COLUMN explicit_stop")
        db.commit()
        with index.Reader("xmltv-p1") as r:
            [program] = r.near(1000, 60, {"ring"})
            self.assertEqual(program.stop, 2000)
            self.assertFalse(r.has_explicit_stop(program))
            self.assertFalse(r.damaged)

    def test_generic_program_id_of_a_provider_is_dropped(self):
        sink = index.provider_sink("p1", "http://p1.test/xmltv")
        start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime())
        for channel, pid in (("a", "SH00018825.0000"), ("b", "EP00018825.0012")):
            sink.element(ET.fromstring(
                '<programme channel="%s" start="%s"><title>Cats</title>'
                '<episode-num system="dd_progid">%s</episode-num></programme>' % (channel, start, pid)))
        sink.commit()
        with index.open_reader("xmltv-p1") as r:
            self.assertEqual({c: p.program_id for c, [p] in r.programs(["a", "b"], 0, 2 ** 40).items()},
                             {"a": "", "b": "EP000188250012"})

    def test_episode_numbers_kept(self):
        """xmltv_ns (zero-based) first, else onscreen, as a one-based "season.episode" with a part blank when unknown."""
        sink = index.provider_sink("p1", "http://p1.test/xmltv")
        start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime())
        for channel, nums in (("a", '<episode-num system="xmltv_ns">0.3.0/1</episode-num>'
                                    '<episode-num system="onscreen">S09E09</episode-num>'),
                              ("b", '<episode-num system="xmltv_ns"> . 4 . </episode-num>'),
                              ("c", '<episode-num system="onscreen">S02E07</episode-num>'),
                              ("d", '<episode-num system="xmltv_ns">1..</episode-num>'),
                              ("e", '<episode-num system="dd_progid">EP00018825.0012</episode-num>'), ("f", ""),
                              ("g", '<episode-num system="xmltv_ns">\u00b2.3.</episode-num>')):
            sink.element(ET.fromstring('<programme channel="%s" start="%s"><title>Cats</title>%s</programme>'
                                       % (channel, start, nums)))
        sink.commit()
        with index.open_reader("xmltv-p1") as r:
            got = r.programs(list("abcdefg"), 0, 2 ** 40)
        self.assertEqual({c: p.episode for c, [p] in got.items()},
                         {"a": "1.4", "b": ".5", "c": "2.7", "d": "2.", "e": "", "f": "", "g": ".4"})

    def test_genres_are_kept_once_each_and_cut(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(guide, "CACHE_DIR", folder):
            logins = guide.Logins({"providers": [{"lines": [{"username": "someuser", "password": "somepass"}]}]})
            w = index.Writer("xmltv-p1", now=1000, logins=logins)
            w.channel("a", {"names": ["Cats"]})
            w.program("a", 1000, 2000, "One", genres=["Football", " football ", "Sports\nevent", "", None, 5])
            w.program("a", 2000, 3000, "Two", genres=["%d " % n + "x" * 99 for n in range(20)])
            w.program("a", 3000, 4000, "Three", genres=["http://host.example/live/someuser/somepass/9.ts"])
            w.commit()
            with index.Reader("xmltv-p1") as r:
                one, two, three = r.programs(["a"], 0, 9999)["a"]
            self.assertEqual(one.genres, "Football\nSports event")
            self.assertEqual([len(g) for g in two.genres.split("\n")], [index.GENRE_MAX] * index.GENRES_MAX)
            self.assertNotIn("somepass", three.genres)

    def test_categories_of_a_provider_guide_are_kept(self):
        sink = index.provider_sink("p1", "http://p1.test/xmltv")
        start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime())
        sink.element(ET.fromstring('<programme channel="a" start="%s"><title>Cats</title><category lang="en">Movie / Drama'
                                   '</category><category/><category>Animals</category></programme>' % start))
        sink.commit()
        with index.open_reader("xmltv-p1") as r:
            [program] = r.programs(["a"], 0, 2 ** 40)["a"]
        self.assertEqual(program.genres, "Movie / Drama\nAnimals")

    def test_two_episodes_in_a_slot_each_have_their_own_stop(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(guide, "CACHE_DIR", folder):
            w = index.Writer("xmltv-p1", now=1000)
            w.channel("a", {"names": ["Cats"]})
            w.program("a", 1000, None, "Cats", episode="1.1")
            w.program("a", 1000, 4600, "Cats", episode="1.2")
            w.commit()
            with index.Reader("xmltv-p1") as r:
                found = {p.episode: (p.stop, r.has_explicit_stop(p)) for p in r.programs(["a"], 0, 9999)["a"]}
            self.assertEqual(found, {"1.1": (4600, False), "1.2": (4600, True)})

    def test_file_from_before_genres_still_vouches_for_a_stop(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(guide, "CACHE_DIR", folder):
            w = index.Writer("xmltv-p1", now=1000)
            w.channel("a", {"names": ["Cats"]})
            w.program("a", 1000, 2000, "Cats", "Pilot", episode="1.4", genres=["Series"])
            w.commit()
            db = sqlite3.connect(index.path("xmltv-p1"))
            db.execute("ALTER TABLE program DROP COLUMN genres")
            db.commit()
            db.close()
            with index.Reader("xmltv-p1") as r:
                [program] = r.programs(["a"], 0, 9999)["a"]
                self.assertEqual((program.episode, program.genres), ("1.4", ""))
                self.assertTrue(r.has_explicit_stop(program))
                self.assertFalse(r.damaged)

    def test_file_from_before_episode_numbers_is_read(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(guide, "CACHE_DIR", folder):
            w = index.Writer("xmltv-p1", now=1000)
            w.channel("a", {"names": ["Cats"]})
            w.program("a", 1000, 2000, "Cats", "Pilot", episode="1.4")
            w.commit()
            db = sqlite3.connect(index.path("xmltv-p1"))
            db.execute("ALTER TABLE program DROP COLUMN episode")
            db.execute("ALTER TABLE program DROP COLUMN genres")
            db.commit()
            db.close()
            with index.Reader("xmltv-p1") as r:
                self.assertEqual(r.programs(["a"], 0, 9999),
                                 {"a": [index.Program("a", 1000, 2000, "Cats", "Pilot", "", "", "", "")]})
                self.assertEqual(len(r.search("cats", ["a"], 0, 9999, 10)), 1)
                self.assertFalse(r.damaged)

    def test_provider_logins_never_stored(self):
        provider = {"id": "p1", "lines": [{"username": "someuser", "password": "somepass"}]}
        sink = index.provider_sink("p1", "http://p1.test/xmltv", provider)
        start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime())
        sink.element(ET.fromstring('<channel id="c"><display-name>http://h.example/x</display-name>'
                                   '<icon src="http://h.example/someuser/somepass/c.png"/></channel>'))
        sink.element(ET.fromstring('<programme channel="c" start="%s"><title>Cats</title>'
                                   '<icon src="http://h.example/someuser/somepass/p.png"/></programme>' % start))
        sink.commit()
        with index.open_reader("xmltv-p1") as r:
            self.assertEqual(r.channels(), {"c": {"names": [], "icon": ""}})
            self.assertEqual([p.image for p in r.programs(["c"], 0, 2 ** 40)["c"]], [""])

    def setUp(self):
        super().setUp()
        index._notes.clear()
        index._bad.clear()
        index._last_url.clear()
        self.mapping = {"http://p1.test/xmltv": feed(), "http://p2.test/xmltv.gz": feed()}

    def refresh(self):
        return self.run_refresh(self.mapping)

    def titles(self, source, channel):
        with index.open_reader(source) as r:
            got = r.programs([channel], 0, time.time() + 86400)
        return [p.title for p in got.get(channel, [])]

    def lineups(self):
        out = {}
        for name in ("xmltv-main.xml", "xmltv-uk.xml"):
            with open(os.path.join(self.tmp.name, name), "rb") as f:
                out[name] = f.read()
        return out

    def test_all_ids_indexed(self):
        self.refresh()
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])
        self.assertEqual(self.titles("xmltv-p1", "early.us"), ["Early Bird"])
        self.assertEqual(self.titles("xmltv-p1", "espn.us"), ["SportsCenter"])
        with index.open_reader("xmltv-p1") as r:
            self.assertEqual(r.channels()["cnn.us"], {"names": ["CNN"], "icon": "http://i/c.png"})
            self.assertEqual(r.programs(["cnn.us"], 0, time.time() + 86400)["cnn.us"][0].program_id, "EP010002")
        self.assertTrue(os.path.exists(index.path("xmltv-p2")))

    def test_filler_dropped(self):
        self.refresh()
        self.assertEqual(self.titles("xmltv-p1", "cnn.us"), ["CNN Newsroom"])

    def test_long_titles_and_subtitles_are_cut_before_they_are_compared(self):
        from app.guide import match
        show = "<title>CNN%s</title><sub-title>Cats%s</sub-title>" % (" news" * 1000, ", new" * 1000)
        self.mapping["http://p1.test/xmltv"] = feed("<programme start='%s' channel='long.us'>%s</programme>" % (
            stamp(time.time()), show))
        with mock.patch.object(match, "is_filler_keys", wraps=match.is_filler_keys) as check:
            self.refresh()
        self.assertEqual(max(len(text) for c in check.call_args_list for text in (c.args[0], c.args[2])), index.TITLE_MAX)
        with index.open_reader("xmltv-p1") as r:
            [p] = r.programs(["long.us"], 0, time.time() + 86400)["long.us"]
        self.assertEqual((len(p.title), len(p.subtitle)), (index.TITLE_MAX, index.TITLE_MAX))

    def test_a_cut_never_hides_a_login(self):
        """A title or subtitle that is cut in the middle of a login no longer looks like one."""
        long = "Cats " * 94 + "live/someuser/somepass-that-is-long/9.ts"
        sink = index.provider_sink("p1", "http://p1.test/xmltv", {
            "id": "p1", "lines": [{"username": "someuser", "password": "somepass-that-is-long"}]})
        for title, subtitle in ((long, ""), ("Cats", long)):
            sink.element(ET.fromstring("<programme channel='c' start='%s'><title>%s</title><sub-title>%s</sub-title></programme>"
                                       % (stamp(time.time()), title, subtitle)))
        sink.commit()
        with open(index.path("xmltv-p1"), "rb") as f:
            self.assertNotIn(b"somepass", f.read())

    def test_channel_with_one_show_keeps_its_guide(self):
        at = int(time.time()) // 3600 * 3600
        self.mapping["http://p1.test/xmltv"] = ("<tv><channel id='b'><display-name>Baywatch</display-name></channel>" + "".join(
            "<programme channel='b' start='%s' stop='%s'><title>Baywatch</title>%s</programme>" % (
                stamp(at + i * 3600), stamp(at + i * 3600 + 3600), more) for i, more in enumerate((
                    "<sub-title>Rescue Bay</sub-title>", "<sub-title>Baywatch</sub-title>", "<desc>Lifeguards.</desc>",
                    "<sub-title> 11:00 PM </sub-title>", "<sub-title>Shark Derby</sub-title>"))) + "</tv>").encode()
        self.refresh()
        with index.open_reader("xmltv-p1") as r:
            self.assertEqual([p.subtitle for p in r.programs(["b"], 0, at + 86400)["b"]], ["Rescue Bay", "Shark Derby"])

    def test_lineup_output_unchanged(self):
        self.refresh()
        with_sink = self.lineups()
        with mock.patch.object(index, "provider_sink", lambda *a, **k: None):
            self.refresh()
        self.assertEqual(self.lineups(), with_sink)

    def test_index_error_keeps_the_guide(self):
        with mock.patch.object(index.Writer, "program", side_effect=RuntimeError("disk on fire")):
            summary, _ = self.refresh()
        self.assertTrue(summary["providers"]["p1"]["ok"], summary)
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "xmltv-main.xml")))
        self.assertIn("disk on fire", index.status()["xmltv-p1"]["error"])
        self.assertEqual(self.leftovers(), [])

    def test_writer_failure_keeps_the_guide(self):
        with mock.patch.object(index, "Writer", side_effect=OSError("no space")):
            summary, _ = self.refresh()
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)

    def test_cut_short_keeps_old_index(self):
        self.refresh()
        index._last_url.clear()
        data = self.mapping["http://p1.test/xmltv"]
        self.mapping["http://p1.test/xmltv"] = data[:len(data) // 2]
        summary, _ = self.refresh()
        self.assertFalse(summary["providers"]["p1"]["ok"])
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])
        self.assertTrue(index.status()["xmltv-p1"]["error"])
        self.assertEqual(self.leftovers(), [])

    def test_empty_document_keeps_old_index(self):
        self.refresh()
        index._last_url.clear()
        self.mapping["http://p1.test/xmltv"] = b"<tv></tv>"
        summary, _ = self.refresh()
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])
        self.assertIn("no programs", index.status()["xmltv-p1"]["error"])
        self.assertEqual(self.leftovers(), [])

    def test_lineup_files_do_not_wait_for_the_index(self):
        order = []
        finish, commit = xmltv._LineupWriter.finish, index.Sink.commit

        def finished(writer, path):
            finish(writer, path)
            order.append(os.path.basename(path))

        def committed(sink):
            order.append(sink.source)
            commit(sink)

        with mock.patch.object(xmltv._LineupWriter, "finish", finished), \
                mock.patch.object(index.Sink, "commit", committed):
            self.refresh()
        self.assertEqual(sorted(order[:2]), ["xmltv-main.xml", "xmltv-uk.xml"])
        self.assertEqual(order[2:], ["xmltv-p1", "xmltv-p2"])
        self.assertEqual(self.leftovers(), [])

    def during_the_first_commit(self, act):
        """Refresh, with act() called once while the first index is built."""
        commit, calls = index.Sink.commit, []

        def committed(sink):
            calls.append(sink.source)
            if len(calls) == 1:
                act()
            commit(sink)
        with mock.patch.object(index.Sink, "commit", committed):
            self.refresh()
        self.assertEqual((index._waiting, self.leftovers()), ({}, []))
        return calls

    def test_the_lineups_can_be_written_while_an_index_is_built(self):
        free = []
        self.during_the_first_commit(lambda: free.append(not xmltv._refresh_lock.locked()))
        self.assertEqual(free, [True])

    def test_a_refresh_while_an_index_is_built_does_not_build_it_again(self):
        def act():
            index.note("xmltv-p1", "an older error")
            summary, _ = self.refresh()         # nor does it wait for the one that is
            self.assertTrue(all(s["ok"] for s in [*summary["providers"].values(), *summary["lineups"].values()]), summary)
            self.assertEqual(index.status()["xmltv-p1"]["error"], "an older error")      # only a good index clears it
        self.assertEqual(self.during_the_first_commit(act), ["xmltv-p1", "xmltv-p2"])
        self.assertEqual(index.status()["xmltv-p1"]["error"], "")
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])

    def test_a_guide_without_programs_that_waits_does_not_stand_in_for_a_good_one(self):
        self.refresh()
        index._last_url.clear()
        empty = self.sink()
        index.hand_over([empty])
        committed = mock.Mock(side_effect=index.Sink.commit)
        with mock.patch.object(index.Sink, "commit", lambda sink: committed(sink)):
            self.refresh()
        self.assertEqual([c.args[0].source for c in committed.call_args_list], ["xmltv-p1", "xmltv-p2"])
        index.commit_all([empty])
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])
        self.assertEqual((index.status()["xmltv-p1"]["error"], index._waiting, self.leftovers()), ("", {}, []))

    def test_a_refresh_need_not_wait_for_the_index(self):
        """The Channels DVR sync asks for the guide right after it."""
        go, commit = threading.Event(), index.commit_all

        def slow(sinks):
            go.wait(10)
            commit(sinks)
        with mock.patch.object(index, "commit_all", slow), mock.patch.object(xmltv, "download", FakeDownloads(self.mapping)):
            summary = xmltv.refresh(make_config(), wait=False)
            self.assertTrue(summary["lineups"]["main"]["ok"])
            self.assertTrue(os.path.exists(xmltv.guide_path("main")))
            self.assertFalse(os.path.exists(index.path("xmltv-p1")))
            go.set()
            for thread in threading.enumerate():
                if thread.name == "guide-index-build":
                    thread.join(10)
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])
        self.assertEqual((index._waiting, self.leftovers()), ({}, []))

    def test_without_a_thread_the_refresh_builds_the_index(self):
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")), \
                mock.patch.object(xmltv, "download", FakeDownloads(self.mapping)):
            self.assertTrue(xmltv.refresh(make_config(), wait=False)["lineups"]["main"]["ok"])
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])
        self.assertEqual((index._waiting, self.leftovers()), ({}, []))

    def test_the_sync_does_not_wait_for_the_index(self):
        from app import channels_dvr
        with mock.patch.object(xmltv, "refresh") as refresh:
            channels_dvr._default_xmltv_refresh({})
        refresh.assert_called_once_with({}, wait=False)

    def test_an_address_changed_back_while_the_other_is_indexed(self):
        """The index of the first address is still fresh, but the one being built would replace it."""
        self.refresh()
        other = index.provider_sink("p1", "http://p1.test/other")
        self.addCleanup(other.discard)
        index.hand_over([other])
        self.assertIsInstance(self.sink(), index.Sink)
        index.commit_all([other])

    def test_an_index_does_not_clear_the_error_of_a_newer_download(self):
        def index_fails():
            with mock.patch.object(index, "_waiting", {}):      # so that it gets a sink
                newer = index.provider_sink("p1", "http://p1.test/other")
            newer._fail(OSError("disk full"))

        def not_started():
            with mock.patch.object(index, "Writer", side_effect=OSError("disk full")):
                self.assertIsNone(index.provider_sink("p1", "http://p1.test/other"))
        for act in (self.p1_is_down, index_fails, not_started):
            with self.subTest(act.__name__):
                index._last_url.clear()
                self.during_the_first_commit(act)
                self.assertTrue(index.status()["xmltv-p1"]["error"])
                self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])
                index._last_url.clear()
                self.refresh()
                self.assertEqual(index.status()["xmltv-p1"]["error"], "")

    def p1_is_down(self):
        mapping, self.mapping = self.mapping, {"http://p2.test/xmltv.gz": feed()}
        self.refresh()
        self.mapping = mapping

    def test_a_download_that_works_again_clears_the_error(self):
        """It has no index of its own: the one that is being built, or just was, is as good."""
        for first in ("xmltv-p1", "xmltv-p2"):      # while p1 is built, and while p2 is and p1 is done
            with self.subTest(first):
                index._last_url.clear()
                commit, done = index.Sink.commit, []

                def committed(sink):
                    if sink.source == first and not done:
                        done.append(1)
                        self.p1_is_down()
                        self.assertTrue(index.status()["xmltv-p1"]["error"])
                        self.refresh()
                    commit(sink)
                with mock.patch.object(index.Sink, "commit", committed):
                    self.refresh()
                self.assertEqual((done, index.status()["xmltv-p1"]["error"]), ([1], ""))

    def test_an_older_index_that_fails_keeps_the_error_of_a_newer_download(self):
        with mock.patch.object(index.Writer, "_commit", side_effect=OSError("disk full")):
            self.during_the_first_commit(self.p1_is_down)
        self.assertNotIn("disk full", index.status()["xmltv-p1"]["error"])
        self.assertTrue(index.status()["xmltv-p1"]["error"])
        self.assertIn("disk full", index.status()["xmltv-p2"]["error"])

    def test_an_older_index_given_up_for_room_says_nothing_about_a_newer_one(self):
        start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime())

        def sink(pid, url, others=()):
            out = index.provider_sink(pid, url, None, others)
            out.element(ET.fromstring('<programme channel="c" start="%s"><title>Cats</title></programme>' % start))
            return out
        old = sink("p1", "http://p1.test/xmltv")
        full = sink("p2", "http://p2.test/xmltv", [old])
        new = sink("p1", "http://p1.test/other")
        index.hand_over([old, full])
        index.hand_over([new])
        with mock.patch.object(full._writer, "commit", side_effect=index.NoRoom("not enough disk space")):
            index.commit_all([old, full])
        index.commit_all([new])
        self.assertEqual([index.status()[s]["error"] for s in ("xmltv-p1", "xmltv-p2")], ["", "not enough disk space"])

    def read_damaged_p1(self):
        with open(index.path("xmltv-p1"), "wb") as f:
            f.write(b"not a database" * 100)
        self.assertIsNone(index.open_reader("xmltv-p1"))
        self.assertTrue(index.status()["xmltv-p1"]["error"])

    def test_a_damaged_file_read_while_its_index_is_built_leaves_no_error(self):
        self.during_the_first_commit(self.read_damaged_p1)
        self.assertEqual(index.status()["xmltv-p1"]["error"], "")
        with index.open_reader("xmltv-p1"):
            pass

    def test_a_damaged_file_keeps_the_error_of_a_newer_download(self):
        def act():
            self.p1_is_down()
            errors.append(index.status()["xmltv-p1"]["error"])
            self.read_damaged_p1()
        errors = []
        self.during_the_first_commit(act)
        self.assertTrue(errors[0])
        self.assertEqual(index.status()["xmltv-p1"]["error"], errors[0])

    def test_an_older_index_that_fails_leaves_no_error_on_a_newer_one(self):
        old = self.sink()

        def newer():
            new = index.provider_sink("p1", "http://p1.test/other")
            new.element(ET.fromstring('<programme channel="c" start="%s"><title>New</title></programme>'
                                      % time.strftime("%Y%m%d%H%M%S +0000", time.gmtime())))
            index.hand_over([new])
            return new
        index.hand_over([old])
        made = []
        with mock.patch.object(old._writer, "commit", side_effect=lambda: made.append(newer()) or 1 / 0):
            index.commit_all([old])
        index.commit_all(made)
        self.assertEqual((self.titles("xmltv-p1", "c"), index.status()["xmltv-p1"]["error"]), (["New"], ""))

    def test_of_two_guides_of_a_source_the_newer_stays(self):
        """The address changes while the index of the old one waits for its turn."""
        old, new = self.sink(), index.provider_sink("p1", "http://p1.test/other")
        start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime())
        for sink, title in ((old, "Old"), (new, "New")):
            sink.element(ET.fromstring('<programme channel="c" start="%s"><title>%s</title></programme>' % (start, title)))
            index.hand_over([sink])
        index.commit_all([new])
        index.commit_all([old])
        self.assertEqual(self.titles("xmltv-p1", "c"), ["New"])
        self.assertEqual((index._waiting, index._last_url["xmltv-p1"], self.leftovers()), ({}, "http://p1.test/other", []))

    def test_an_index_leaves_the_room_the_lineup_files_need(self):
        """The volume fills up while the second source is read: the index of the first goes too, before the files of the
        guide are written. Every write of the guide fails while there is an index file beside it."""
        self.refresh()
        lineups = self.lineups()
        index._last_url.clear()
        programs, write = [], xmltv._write_json_atomic

        def disk_usage(folder):
            return mock.Mock(total=1 << 40, free=0 if "xmltv-p2" in programs else 1 << 39)

        def program(writer, *args, **more):
            programs.append(writer.source)
            return add(writer, *args, **more)

        def write_ids(path, data):
            if "xmltv-ids-p2" in path and glob.glob(os.path.join(guide.CACHE_DIR, ".tmp-guide-*")):
                raise OSError("no space")
            return write(path, data)
        add = index.Writer.program
        with mock.patch.object(index, "BATCH", 1), mock.patch("shutil.disk_usage", disk_usage), \
                mock.patch.object(index.Writer, "program", program), \
                mock.patch.object(xmltv, "_write_json_atomic", write_ids):
            summary, _ = self.refresh()
        self.assertTrue(all(s["ok"] for s in [*summary["providers"].values(), *summary["lineups"].values()]), summary)
        self.assertEqual(self.lineups(), lineups)
        self.assertEqual({s["error"] for s in index.status().values()}, {"not enough disk space"})
        self.assertGreater(index.status()["xmltv-p1"]["programs"], 0)      # the last good one stays

    def test_no_index_is_started_without_room(self):
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(total=1 << 40, free=index.RESERVE - 1)):
            self.refresh()
        self.assertEqual({(s["programs"], s["error"]) for s in index.status().values()}, {(0, "not enough disk space")})
        self.assertTrue(self.lineups())
        for unknown in ({"return_value": mock.Mock(total=0, free=0)}, {"side_effect": OSError("no answer")}):
            with mock.patch("shutil.disk_usage", **unknown):
                self.refresh()
            self.assertGreater(index.status()["xmltv-p1"]["programs"], 0)
            os.unlink(index.path("xmltv-p1"))

    def test_failed_refresh_drops_every_open_index(self):
        with mock.patch("app.guide.schedule.refresh", side_effect=RuntimeError("stopped")):
            with self.assertRaises(RuntimeError):
                self.refresh()
        self.assertEqual(self.leftovers(), [])
        self.assertFalse(os.path.exists(index.path("xmltv-p1")))
        self.assertEqual(index._last_url, {})
        self.refresh()          # not taken for a fresh index
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])

    def test_lineup_writer_that_cannot_close_leaves_no_index_behind(self):
        with mock.patch("app.guide.schedule.refresh", side_effect=RuntimeError("stopped")), \
                mock.patch.object(xmltv._LineupWriter, "discard", side_effect=OSError("no space")):
            with self.assertRaises(OSError):
                self.refresh()
        self.assertEqual([n for n in self.leftovers() if n.startswith(".tmp-guide-")], [])

    def test_source_that_fails_after_its_parse_keeps_its_error(self):
        real = xmltv._write_json_atomic

        def write(path, data):
            if data.get("provider") == "p1":
                raise OSError("no space")
            real(path, data)

        with mock.patch.object(xmltv, "_write_json_atomic", write):
            summary, _ = self.refresh()
        self.assertFalse(summary["providers"]["p1"]["ok"])
        self.assertIn("no space", index.status()["xmltv-p1"]["error"])
        self.assertFalse(os.path.exists(index.path("xmltv-p1")))
        self.assertTrue(os.path.exists(index.path("xmltv-p2")))
        self.assertEqual(self.leftovers(), [])

    def test_index_error_after_the_lineup_files_changes_nothing(self):
        self.refresh()
        before = self.lineups()
        index._last_url.clear()
        with mock.patch.object(index.Writer, "_commit", side_effect=OSError("disk full")):
            summary, _ = self.refresh()
        self.assertTrue(summary["providers"]["p1"]["ok"], summary)
        self.assertTrue(summary["lineups"]["main"]["ok"], summary)
        self.assertEqual(self.lineups(), before)
        self.assertIn("disk full", index.status()["xmltv-p1"]["error"])
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])
        self.assertEqual(self.leftovers(), [])

    def test_success_clears_note(self):
        index.note("xmltv-p1", "old trouble")
        self.refresh()
        self.assertEqual(index.status()["xmltv-p1"]["error"], "")

    def test_failed_download_notes_the_source(self):
        self.mapping["http://p1.test/xmltv"] = OSError("connection refused")
        self.refresh()
        self.assertIn("connection refused", index.status()["xmltv-p1"]["error"])

    def test_failed_download_never_shows_the_address(self):
        def http(status, url):
            response = requests.Response()
            response.status_code, response.url, response.reason = status, url, "Not Found"
            return requests.HTTPError("%s Client Error: Not Found for url: %s" % (status, url), response=response)

        refused = requests.ConnectionError(urllib3.exceptions.MaxRetryError(
            urllib3.HTTPConnectionPool("guide.example", 80), "/epg/tok_SECRET/guide.xml", OSError("refused")))
        for error, shown in (
                (http(404, "http://bob:hunter2@guide.example/epg.xml"), "HTTP 404"),
                (http(403, "http://guide.example/epg/tok_SECRET/guide.xml"), "HTTP 403"),
                (http(500, "http://guide.example/epg.xml?apikey=KEYKEY1"), "HTTP 500"),
                (refused, "connection failed (OSError)"),
                (requests.ReadTimeout("HTTPConnectionPool(host='guide.example', port=80): Read timed out."), "timed out"),
                (requests.exceptions.MissingSchema("Invalid URL 'guide.example/epg?apikey=KEYKEY1'"),
                 "request failed (MissingSchema)"),
                (urllib3.exceptions.LocationParseError("guide.example/tok_SECRET"), "request failed (LocationParseError)"),
                (RuntimeError("no guide at http://bob:hunter2@guide.example/epg.xml"), "no guide at"),
                (RuntimeError("failed: %s" % refused), "failed:"),
                (RuntimeError("http://guide.example/tok_SECRET"), "RuntimeError")):
            with self.subTest(shown=shown, error=type(error).__name__):
                self.mapping["http://p1.test/xmltv"] = error
                with self.assertLogs("coax.guide.xmltv", "WARNING") as logs:
                    self.refresh()
                self.assertEqual(index.status()["xmltv-p1"]["error"], shown)
                self.assertIn(shown, logs.output[0])
                self.assertEqual([m for m in ("guide.example", "SECRET", "hunter2", "KEYKEY1") if m in str(logs.output)], [])

    def test_index_errors_never_show_an_address(self):
        error = OSError("cannot read http://guide.example/epg/tok_SECRET/guide.xml")
        for what, name in ((index, "Writer"), (index.Writer, "program"), (index.Writer, "_commit")):
            with self.subTest(name), mock.patch.object(what, name, side_effect=error):
                with self.assertLogs("coax.guide.index", "WARNING") as logs:
                    self.refresh()
                self.assertEqual(index.status()["xmltv-p1"]["error"], "cannot read")
                self.assertNotIn("SECRET", str(logs.output))

    def test_one_download_per_source(self):
        _, fake = self.refresh()
        urls = [u for u, _ in fake.calls]
        self.assertEqual(sorted(urls), sorted(set(urls)))
        self.assertEqual(len(urls), 2)

    def test_fresh_index_skipped(self):
        self.refresh()
        first = os.stat(index.path("xmltv-p1")).st_mtime_ns
        self.refresh()
        self.assertEqual(os.stat(index.path("xmltv-p1")).st_mtime_ns, first)
        # lineup files still rebuilt
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "xmltv-main.xml")))
        # stale by age
        real = index.Reader

        class Old(real):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self.meta["read_at"] -= 5 * 3600

        with mock.patch.object(index, "Reader", Old):
            self.refresh()
        self.assertNotEqual(os.stat(index.path("xmltv-p1")).st_mtime_ns, first)
        second = os.stat(index.path("xmltv-p1")).st_mtime_ns
        # another URL
        config = make_config()
        config["providers"][0]["xmltv_url"] = "http://p1.test/other"
        self.mapping["http://p1.test/other"] = feed()
        self.run_refresh(self.mapping, config)
        self.assertNotEqual(os.stat(index.path("xmltv-p1")).st_mtime_ns, second)

    def test_a_fresh_index_that_failed_a_query_is_written_again(self):
        self.refresh()
        first = os.stat(index.path("xmltv-p1")).st_mtime_ns
        with index.open_reader("xmltv-p1") as r, mock.patch.object(r, "_db") as db:
            db.execute.side_effect = sqlite3.DatabaseError("database disk image is malformed")
            with self.assertLogs("coax.guide.index", "WARNING"):
                self.assertEqual(r.search("news", {"c1"}, 0, 2 ** 40, 5), [])
        self.refresh()
        second = os.stat(index.path("xmltv-p1")).st_mtime_ns
        self.assertNotEqual(second, first)
        self.assertFalse(index.status()["xmltv-p1"]["error"])
        self.refresh()                      # the new file is fresh and healthy: kept
        self.assertEqual(os.stat(index.path("xmltv-p1")).st_mtime_ns, second)

    def test_fresh_whichever_line_asked(self):
        """Xtream's xmltv.php is asked with the login of whichever line is idle: the same guide."""
        provider = {"id": "p1", "type": "xtream", "server": "http://panel.example",
                    "lines": [{"username": "a", "password": "x"}, {"username": "b", "password": "y"}]}
        start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime())
        sink = index.provider_sink("p1", "http://panel.example/xmltv.php?username=a&password=x", provider)
        sink.element(ET.fromstring('<programme channel="c" start="%s"><title>Cats</title></programme>' % start))
        sink.commit()
        self.assertIsNone(index.provider_sink("p1", "http://panel.example/xmltv.php?username=b&password=y", provider))
        for url, changed in (("http://other.example/xmltv.php?username=b&password=y", provider),
                             ("http://panel.example/xmltv.php?username=b&password=y",
                              {**provider, "xmltv_url": "http://panel.example/xmltv.php?username=b&password=y"})):
            with self.subTest(url=url):
                sink = index.provider_sink("p1", url, changed)
                self.assertIsInstance(sink, index.Sink)
                sink.discard()

    def sink(self):
        """provider_sink for p1 with the URL indexed last."""
        sink = index.provider_sink("p1", "http://p1.test/xmltv")
        if sink is not None:
            self.addCleanup(sink.discard)
        return sink

    def test_good_fresh_file_gives_no_sink(self):
        self.refresh()
        self.assertIsNone(self.sink())
        self.assertEqual(index.status()["xmltv-p1"]["error"], "")

    def test_fresh_empty_file_gives_a_sink(self):
        """An index built from a feed with no programs is built again from the next download of it."""
        sink = self.sink()
        sink.commit()
        with index.open_reader("xmltv-p1") as r:
            self.assertEqual(r.meta["programs"], 0)
        self.assertIsInstance(self.sink(), index.Sink)

    def test_deleted_file_gives_a_sink(self):
        self.refresh()
        os.unlink(index.path("xmltv-p1"))
        self.assertIsInstance(self.sink(), index.Sink)
        self.refresh()
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])

    def test_damaged_file_gives_a_sink(self):
        self.refresh()
        with open(index.path("xmltv-p1"), "w", encoding="utf-8") as f:
            f.write("not a database " * 10)
        with self.assertLogs("coax.guide.index", "WARNING"):
            self.assertIsInstance(self.sink(), index.Sink)
        self.refresh()
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])
        self.assertEqual(index.status()["xmltv-p1"]["error"], "")

    def test_note_cleared_when_fresh_index_skipped(self):
        self.refresh()
        good = self.mapping["http://p1.test/xmltv"]
        self.mapping["http://p1.test/xmltv"] = OSError("connection refused")
        self.refresh()
        self.assertIn("connection refused", index.status()["xmltv-p1"]["error"])
        self.mapping["http://p1.test/xmltv"] = good
        self.refresh()
        self.assertEqual(index.status()["xmltv-p1"]["error"], "")

    def test_writer_error_survives_a_good_parse(self):
        with mock.patch.object(index, "Writer", side_effect=OSError("no space")):
            self.refresh()
        self.assertIn("no space", index.status()["xmltv-p1"]["error"])

    def test_standalone_source_indexed(self):
        config = make_config()
        config["xmltv_sources"] = [{"id": "x1", "name": "X", "url": "http://x.test/g"}]
        self.mapping["http://x.test/g"] = feed()
        self.run_refresh(self.mapping, config)
        self.assertEqual(self.titles("xmltv-x1", "orphan.us"), ["Lonely Show"])

    def test_catalog_names_feed_the_filler_check(self):
        extra = ('<programme start="%s" stop="%s" channel="orphan.us"><title>Lonely Net @ 9PM</title></programme>'
                 % (stamp(time.time()), stamp(time.time() + 3600)))
        self.mapping["http://p1.test/xmltv"] = feed(extra)
        catalog = {"streams": [{"stream_id": "9", "name": "US: Lonely Net HD", "tvg_id": "orphan.us"}]}
        with mock.patch("app.providers.catalog.load", lambda pid: catalog if pid == "p1" else None):
            self.refresh()
        self.assertEqual(self.titles("xmltv-p1", "orphan.us"), ["Lonely Show"])


NY = datetime.timezone(datetime.timedelta(hours=-5))


class EventIndexTest(unittest.TestCase):
    """The "events" source: airings read from provider stream names and cached schedules."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for patcher in (mock.patch.object(guide, "CACHE_DIR", self.dir.name),
                        mock.patch.object(events, "clock", lambda: self.now)):
            patcher.start()
            self.addCleanup(patcher.stop)
        index._notes.clear()
        index._bad.clear()
        self.now = datetime.datetime(2026, 12, 6, 9, tzinfo=NY)

    def test_no_stream_url_or_login_stored(self):
        url = "http://host.example/live/someuser/somepass/9.ts"
        game = "NFL 01: Ravens at Bills @ 06 Dec 01:00 PM ET"
        streams = [{"name": url}, {"name": "http 01: " + url}, {"name": "host.example/live/someuser/somepass/9.ts"},
                   {"name": "NFL 04: Field Pass " + url}, {"name": game + " " + url},
                   {"name": "NFL 06: Field Pass", "logo": "http://host.example/someuser/somepass/1.png"}]
        for tags in ({"G": {"kind": "slots", "zone": "America/New_York"}}, None):
            with self.subTest(tags=tags):
                self.build(streams, tags=tags)
                channels, found = self.programs()
                self.assertEqual("p1/5" in channels, bool(tags))        # the URL hides the date: no event in the lineup
                if tags:
                    self.assertEqual(channels["p1/5"], {"name": game})
                    [p] = found["p1/5"]
                    self.assertEqual((p.title, p.subtitle), ("NFL Football", "Ravens at Bills"))
                self.assertNotIn("p1/1", channels)          # a URL says nothing about what is on
                self.assertNotIn("p1/3", channels)
                with open(index.path("events"), "rb") as f:
                    data = f.read()
                for secret in (b"someuser", b"somepass", b"host.example"):
                    self.assertNotIn(secret, data)
        self.build(streams, tags={"G": {"kind": "slots", "zone": "America/New_York"}})
        channels, found = self.programs()
        self.assertEqual(channels["p1/4"], {"name": "NFL 04: Field Pass"})
        self.assertEqual(found["p1/6"][0].image, "")

    def test_slot_name_with_a_url_keeps_its_first_day(self):
        """The guide sent to Channels DVR and this index note the same name, or each would reset the other's day."""
        name = "NFL 02: 1pm Ravens at Bills http://host.example/live/someuser/somepass/9.ts"
        first = events.seen("p1", "1", name, "America/New_York")
        self.now += datetime.timedelta(days=1)
        self.build([{"name": name}], tags={"G": {"kind": "slots", "zone": "America/New_York"}})
        self.assertEqual(events.seen("p1", "1", name, "America/New_York"), first)
        with open(events._names_path(), encoding="utf-8") as f:
            self.assertNotIn("somepass", f.read())

    def test_slot_names_read_once_and_written_once(self):
        tags = {"G": {"kind": "slots", "zone": "America/New_York"}}
        streams = [{"name": "NFL %02d: 1pm Team%d at Team%d" % (i, i, i + 1)} for i in range(1, 6)]
        real_read, real_write, reads, writes = events._read_names, events._write_names, [], []

        def read():
            reads.append(1)
            return real_read()

        def write(names):
            writes.append(dict(names))
            real_write(names)

        def airing(config, provider, stream, **kw):     # meanwhile another thread notes a name: it is kept
            if stream["stream_id"] == "3":
                events.seen("p1", "99", "NFL 99: 4pm Raccoons at Cats", "America/New_York")
                events.seen("p1", "4", stream_names[3], "America/Chicago")
            return real(config, provider, stream, **kw)
        real, stream_names = events.stream_airing, [s["name"] for s in streams]
        with mock.patch.object(events, "_read_names", read), mock.patch.object(events, "_write_names", write), \
                mock.patch.object(events, "stream_airing", airing):
            self.assertEqual(self.build(streams, tags=tags), 5)
        self.assertEqual(len(reads), 3)         # once for the rebuild, twice for the two seen() calls
        self.assertEqual(len(writes), 2)
        names = events._read_names()
        self.assertEqual(sorted(names), ["p1/1", "p1/2", "p1/3", "p1/4", "p1/5", "p1/99"])
        self.assertEqual(names["p1/4"], writes[0]["p1/4"])
        del reads[:], writes[:]
        later = self.now + datetime.timedelta(hours=2)
        with mock.patch.object(events, "_read_names", read), mock.patch.object(events, "_write_names", write):
            self.build(streams, tags=tags, now=later)
        self.assertEqual((len(reads), writes), (1, []))
        self.assertEqual(events._read_names(), names)

    def test_name_with_a_url_is_on_when_the_lineup_says(self):
        url = " http://host.example/live/someuser/somepass/9.ts"
        names = ["NFL 01: Ravens at Bills @ 06 Dec 01:00 PM ET", "NFL 02: 1pm Ravens at Bills", "NFL 03: Field Pass",
                 "NFL 04: 1pm Ravens at Bills" + url, "NFL 05: Ravens at Bills @ 06 Dec 01:00 PM ET" + url,
                 "NFL 06: Field Pass" + url]
        data = {str(i): {"stream_id": str(i), "group": "G", "name": name, "logo": ""} for i, name in enumerate(names, 1)}
        for tags in ({"G": {"kind": "slots", "zone": "America/New_York"}}, None):
            config = {"timezone": "America/New_York", "lineups": [{"id": "main", "guide": "both", "channels": [1, 2, 3, 4, 5, 6]}],
                      "providers": [{"id": "p1", "groups": ["G"], "event_groups": tags or {}}],
                      "channels": [{"id": int(i), "uuid": i, "name": s["name"], "guide": {}, "enabled": True,
                                    "streams": [{"provider": "p1", "stream_id": i}]} for i, s in data.items()]}
            with self.subTest(tags=tags), mock.patch("app.providers.catalog.find_stream", lambda pid, sid: data.get(sid)):
                self.build(list(data.values()), tags=tags)
                offline = events.Guide({}, now=self.now, espn=events.Espn(offline=True))
                _channels, sent = events.entries(config, "main", now=self.now, guide=offline)
                lineup = {}
                for p in sent:
                    if not events._NOT_A_PROGRAM.match(p.findtext("title")):
                        start, pad = index.parse_time(p.get("start")), int(events.START_PAD.total_seconds())
                        # The first program is the event; an airing's overtime hour after it repeats its title.
                        lineup.setdefault("p1/" + p.get("channel").removeprefix("coax-"),
                                          ({start, start + pad}, index.parse_time(p.get("stop"))))
                page = {key: (p.start, p.stop) for key, [p] in self.programs()[1].items()}
                self.assertEqual(sorted(page), sorted(lineup))
                for key, (start, stop) in page.items():
                    self.assertIn(start, lineup[key][0], key)
                    self.assertEqual(stop, lineup[key][1], key)

    def test_one_first_day_for_the_index_and_the_lineup(self):
        """The lineup notes a new name before midnight, and the rebuild gets to it after."""
        self.now = datetime.datetime(2026, 12, 6, 23, 50, tzinfo=NY)
        tags = {"G": {"kind": "slots", "zone": "America/New_York"}}
        names = ["NFL 01: 11:59pm Raccoons at Cats", "NFL 02: 11:59pm Ravens at Bills"]
        real = events.stream_airing

        def airing(config, provider, stream, **kw):
            if stream["stream_id"] == "2":
                events.seen("p1", "2", names[1], "America/New_York")
                self.now += datetime.timedelta(minutes=20)
            return real(config, provider, stream, **kw)
        with mock.patch.object(events, "stream_airing", airing):
            self.build([{"name": name} for name in names], tags=tags)
        start = datetime.datetime(2026, 12, 6, 23, 59, tzinfo=NY).timestamp()
        self.assertEqual({key: p.start for key, [p] in self.programs()[1].items()}, {"p1/1": start, "p1/2": start})
        self.assertEqual({entry["day"] for entry in events._read_names().values()}, {"2026-12-06"})

    def test_name_saved_with_its_url_keeps_its_day(self):
        """Saved before names were kept without their URL."""
        url = " http://host.example/live/someuser/somepass/9.ts"
        name, at = "NFL 02: 1pm Ravens at Bills", "2026-12-05T21:00:00-05:00"
        events._write_names({"p1/1": {"name": name + url, "day": "2026-12-05", "at": at}})
        for given in (name + url, name):
            with self.subTest(given=given):
                self.assertEqual(events.seen("p1", "1", given, "America/New_York"),
                                 (datetime.date(2026, 12, 5), datetime.datetime.fromisoformat(at)))
                self.assertEqual(events._read_names(), {"p1/1": {"name": name, "day": "2026-12-05", "at": at}})

    def build(self, streams, tags=None, groups=("G",), enabled=True, now=None):
        config = {"timezone": "America/New_York",
                  "providers": [{"id": "p1", "name": "One", "enabled": enabled, "groups": list(groups),
                                 "lines": [{"username": "someuser", "password": "somepass"}],
                                 "event_groups": tags or {}}]}
        data = {"streams": [{"stream_id": str(i), "group": "G", "logo": "http://logo.test/%d.png" % i, **s}
                            for i, s in enumerate(streams, 1)]}
        with mock.patch("app.providers.catalog.load", lambda pid: data if pid == "p1" else None):
            return eventindex.rebuild(config, now=now or self.now)

    def programs(self):
        with index.open_reader("events") as r:
            channels = r.channels()
            found = r.programs(list(channels), 0, 2 ** 40)
        return channels, found

    def test_listed_start(self):
        self.assertEqual(self.build([{"name": "NFL 01: Ravens at Bills @ 06 Dec 01:00 PM ET"}]), 1)
        channels, found = self.programs()
        self.assertEqual(channels, {"p1/1": {"name": "NFL 01: Ravens at Bills @ 06 Dec 01:00 PM ET"}})
        [p] = found["p1/1"]
        self.assertEqual(p.start, int(datetime.datetime(2026, 12, 6, 13, tzinfo=NY).timestamp()))
        self.assertEqual((p.title, p.subtitle), ("NFL Football", "Ravens at Bills"))
        self.assertEqual(p.image, events.ESPN_LEAGUE_LOGO % "nfl")    # the airing's picture before the stream's logo

    def test_slot_group_zone(self):
        tags = {"G": {"kind": "slots", "zone": "America/Chicago"}}
        self.build([{"name": "NFL 02: 1pm Ravens at Bills"}], tags=tags)
        _channels, found = self.programs()
        chicago = datetime.timezone(datetime.timedelta(hours=-6))
        self.assertEqual(found["p1/1"][0].start, int(datetime.datetime(2026, 12, 6, 13, tzinfo=chicago).timestamp()))

    def test_proven_fight_feeds_get_four_hours_from_their_own_main_start(self):
        from app.sports import index as sports
        self.now = datetime.datetime(2026, 12, 19, 23, 30, tzinfo=NY)
        start = int(datetime.datetime(2026, 12, 20, 1, tzinfo=datetime.timezone.utc).timestamp())
        streams = [{"name": "DAZN US 31: Haney vs. Paro @ 19 Dec 08:00 PM ET", "group": "Other"},
                   {"name": "LIVE EVENT 06 - 8pm Haney v Paro"},
                   {"name": "LIVE EVENT 05 - 6pm Prelims Haney v Paro"},
                   {"name": "DAZN US 32: Haney vs. Paro @ 19 Dec 08:00 PM ET"},
                   {"name": "PPV 03: Otter vs. Badger @ 19 Dec 08:00 PM ET"},
                   {"name": "DAZN US 33: Haney vs. Paro @ 20 Dec 08:00 PM ET"}]
        db = sqlite3.connect(sports.path())
        self.addCleanup(db.close)
        db.executescript(sports._SCHEMA)
        for sport, at, ids in (("Combat", start - 7200, [1, 2, 3, 4, 6]), ("Soccer", start, [5])):
            refs = [{"provider": "p1", "stream_id": str(i), "name": streams[i - 1]["name"],
                     "evidence": "match" if i != 4 else ""} for i in ids]
            db.execute("INSERT INTO league (key, sport) VALUES (?, ?)", (sport, sport))
            db.execute("INSERT INTO game (key, league_key, start, timed, description, image) VALUES (?, ?, ?, 1, ?, '')",
                       (sport, sport, at, "From the schedule."))
            db.execute("INSERT INTO sources VALUES (?, ?, '')", (sport, json.dumps(refs)))
        db.commit()
        self.build(streams, tags={"G": {"kind": "slots", "zone": "America/New_York"}})
        found = self.programs()[1]
        for key in ("p1/1", "p1/2"):
            [p] = found[key]
            self.assertEqual((p.start, p.stop, p.desc), (start, start + 4 * 3600, "From the schedule."))
        for key in ("p1/3", "p1/4", "p1/5", "p1/6"):
            [p] = found[key]
            self.assertEqual(p.stop - p.start, 3 * 3600)

    def test_whole_card_includes_the_main_broadcast_in_guide_search(self):
        from app.sports import guide as sports_guide, index as sports, match
        start = int(self.now.replace(hour=14).timestamp())
        fight = dict(source="thesportsdb", id="901", sport="Combat", league="Boxing", league_id="boxing",
                     title="Devin Haney vs Liam Paro", start=start, teams=[], desc="From the schedule.")
        cfg = {"thesportsdb_key": "k", "providers": [{"id": "p1"}]}
        fns = {"sportsdb": lambda k, day: [fight] if day == "20261206" else [],
               "match": sports._match_with_guide(match)}
        streams = [{"stream_id": "1", "name": "PPV 01: Haney vs. Paro @ 06 Dec 02:00 PM ET"},
                   {"stream_id": "2", "name": "DAZN US 02: Haney vs. Paro (Main Card) @ 06 Dec 05:00 PM ET"}]
        find = match.find
        with mock.patch.object(match, "find", lambda *a, **kw: find(*a, now=self.now, **kw)), \
                mock.patch.object(match, "_load", return_value={"streams": streams}):
            sports.refresh(cfg, now=self.now.timestamp(), sources=fns, sleep=lambda s: None)
        game, = sports.games(start, start + 1)
        self.assertEqual(game["main_start"], start + 3 * 3600)
        self.assertEqual(self.build(streams), 2)
        found = self.programs()[1]
        self.assertEqual(found["p1/1"][0].desc, "From the schedule.")
        for i, at in enumerate((start, game["main_start"]), 1):
            [p] = found[f"p1/{i}"]
            self.assertEqual((p.start, p.stop), (at, sports_guide.end(game)))

    def test_card_estimate_refreshes_when_only_the_main_start_changes(self):
        from app.sports import index as sports
        start = int(self.now.replace(hour=14).timestamp())
        title = "Devin Haney vs Liam Paro"
        rows = [("", 2), ("", 6), ("", 9), (" (Main Card)", 2), (" (Prelims)", 2), (" (Replay)", 2)]
        streams = [{"name": f"DAZN US {i:02d}: Haney vs. Paro{part} @ 06 Dec {hour:02d}:00 PM ET"}
                   for i, (part, hour) in enumerate(rows, 1)]
        refs = [{"provider": "p1", "stream_id": str(i), "name": s["name"], "evidence": True}
                for i, s in enumerate(streams, 1)]
        db = sqlite3.connect(sports.path())
        self.addCleanup(db.close)
        db.executescript(sports._SCHEMA)
        db.execute("INSERT INTO league (key, sport) VALUES ('boxing', 'Combat')")
        db.execute("INSERT INTO game (key, league_key, start, title, timed) VALUES ('card', 'boxing', ?, ?, 1)",
                   (start, title))
        db.execute("INSERT INTO sources VALUES ('card', ?, '')", (json.dumps(refs),))
        db.commit()
        with mock.patch.object(sports, "event_details", wraps=sports.event_details) as read:
            before = eventindex.schedules({})
            self.build(streams)
            self.assertEqual(read.call_count, 1)
        found = self.programs()[1]
        for i, hours in enumerate((7, 4, 4, 4, 3, 3), 1):
            [p] = found[f"p1/{i}"]
            self.assertEqual(p.stop - p.start, hours * 3600, p.title)

        # Even when the end matches the seven-hour fallback, a confirmed main now fixes the later feed's end.
        for delay in (3, 2):
            mains = {"card": [start, title, start + delay * 3600, True]}
            db.execute("INSERT OR REPLACE INTO meta VALUES ('main_starts', ?)", (json.dumps(mains),))
            db.commit()
            after = eventindex.schedules({})
            self.assertNotEqual(before, after)
            before = after
            self.build(streams)
            found = self.programs()[1]
            for key in ("p1/1", "p1/2"):
                self.assertEqual(found[key][0].stop, start + (delay + 4) * 3600)
            [late] = found["p1/3"]
            self.assertEqual(late.stop - late.start, 4 * 3600)

    def test_explicit_ppv_main_broadcast_excludes_other_shows(self):
        titles = {"UFC 334 Main Card": 4, "Haney vs. Paro": 4, "Haney vs. Paro (Early Prelims)": 3,
                  "Haney vs. Paro (Buy-In)": 3, "UFC 334 Press Conference": 3, "UFC 334 Main Card (Replay)": 3}
        self.build([{"name": f"PPV {i:02d}: {title} @ 06 Dec 08:00 PM ET"} for i, title in enumerate(titles, 1)])
        found = self.programs()[1]
        for i, (title, hours) in enumerate(titles.items(), 1):
            [p] = found[f"p1/{i}"]
            self.assertEqual(p.stop - p.start, hours * 3600, title)

    def test_ppv_keeps_a_guide_stop_even_when_it_is_three_hours(self):
        end = self.now + datetime.timedelta(hours=3)
        game = dict(title="Boxing", event="Haney vs. Paro", genres=[], categories=[], summary="",
                    image="", start=self.now, stop=end, live=True, new=True)
        name = "PPV 03: Haney vs. Paro @ 06 Dec 09:00 AM ET"
        start = self.now.timestamp()
        details = {("p1", "1", name): (start, start, "", "", "Combat", (start + 7 * 3600, True))}
        with mock.patch.object(events.Guide, "match", return_value=game), \
                mock.patch.object(eventindex, "_details", return_value=details):
            self.build([{"name": name}])
        [program] = self.programs()[1]["p1/1"]
        self.assertEqual(program.stop, end.timestamp())
        self.assertIn("Sports event", program.genres.splitlines())

    def test_provider_guide_fills_the_named_segment_without_changing_its_time(self):
        start = int(self.now.timestamp())
        with index.Writer("xmltv-p1", now=start) as writer:
            writer.channel("boxing", {"name": "Fight TV"})
            writer.program("boxing", start, start + 2700, "Haney vs Paro", desc="Main event.")
            writer.program("boxing", start + 2700, start + 5400, "Haney vs. Paro: Prelims",
                           desc="First fights on the undercard.", image="https://img/prelims.jpg")
            writer.program("boxing", start + 5400, start + 9000, "AEW Worlds End: Buy In 2026",
                           desc="The panel previews tonight's title matches.")
            writer.program("other", start, start + 3600, "Otter vs. Badger", desc="Not in the catalog.")
            writer.commit()
        streams = [{"name": "Fight TV", "tvg_id": "boxing"},
                   {"name": "LIVE EVENT 05 - 9am Prelims Haney v Paro"},
                   {"name": "DAZN US 30: AEW Worlds End 2026 | Buy-In @ 06 Dec 10:30 AM ET"},
                   {"name": "DAZN US 31: Otter vs. Badger @ 06 Dec 09:00 AM ET"}]
        self.build(streams, tags={"G": {"kind": "slots", "zone": "America/New_York"}})
        programs = self.programs()[1]
        p = programs["p1/2"][0]
        self.assertEqual((p.desc, p.image, p.start), ("First fights on the undercard.", "https://img/prelims.jpg", start))
        self.assertEqual(programs["p1/3"][0].desc, "The panel previews tonight's title matches.")
        self.assertEqual(programs["p1/4"][0].desc, "Otter vs. Badger")

    def test_early_prelims_match_in_either_order_and_stay_distinct_from_prelims(self):
        key = eventindex._matchup("Early Prelims Haney v Paro")
        self.assertEqual(key, eventindex._matchup("Haney vs Paro: Early Prelims"))
        self.assertNotEqual(key, eventindex._matchup("Haney vs Paro: Prelims"))

    def test_a_picture_without_a_description_can_still_fill_a_matchup(self):
        start = int(self.now.timestamp())
        with index.Writer("xmltv-p1", now=start) as writer:
            writer.program("a", start, start + 3600, "Otter vs. Badger", image="https://img/game.jpg")
            writer.commit()
        self.build([{"name": "DAZN US 12: Otter vs. Badger @ 06 Dec 09:00 AM ET", "tvg_id": "a"}])
        p = self.programs()[1]["p1/1"][0]
        self.assertEqual((p.desc, p.image), ("Otter vs. Badger", "https://img/game.jpg"))

    def test_replay_description_rules_out_the_picture_too(self):
        start = int(self.now.timestamp())
        with index.Writer("xmltv-p1", now=start) as writer:
            writer.program("a", start, start + 3600, "Otter vs. Badger",
                           desc="Replay of last year's matchup.", image="https://img/replay.jpg")
            writer.commit()
        self.build([{"name": "DAZN US 12: Otter vs. Badger @ 06 Dec 09:00 AM ET", "tvg_id": "a"}])
        p = self.programs()[1]["p1/1"][0]
        self.assertEqual(p.desc, "Otter vs. Badger")
        self.assertNotEqual(p.image, "https://img/replay.jpg")

    def test_conflicting_times_and_replays_never_fill_an_event(self):
        start = int(self.now.timestamp())
        with index.Writer("xmltv-p1", now=start) as writer:
            for offset in (-900, 900):
                writer.program("a", start + offset, start + offset + 1800, "Otter vs. Badger", desc="Ambiguous.")
            writer.program("b", start, start + 1800, "Otter vs. Badger", subtitle="Replay", desc="Yesterday.")
            writer.commit()
        self.build([{"name": "DAZN US 12: Otter vs. Badger @ 06 Dec 09:00 AM ET", "tvg_id": "a"},
                    {"name": "Fight TV", "tvg_id": "b"}])
        self.assertEqual(self.programs()[1]["p1/1"][0].desc, "Otter vs. Badger")

    def test_idle_slot_has_nothing(self):
        tags = {"G": {"kind": "slots", "zone": "America/Chicago"}}
        self.assertEqual(self.build([{"name": "NFL 03: NO EVENT"}], tags=tags), 0)
        self.assertEqual(self.programs()[0], {})

    def test_untimed_slot_listed_from_the_hour(self):
        tags = {"G": {"kind": "slots", "zone": "America/Chicago"}}
        self.build([{"name": "NFL Game Pass 03: MNF Field Pass"}], tags=tags)
        [p] = self.programs()[1]["p1/1"]
        self.assertEqual(p.start, int(datetime.datetime(2026, 12, 6, 9, tzinfo=NY).timestamp()))
        self.assertEqual(p.stop - p.start, events.FILLER_HOURS * 3600)   # as long as the provider keeps the name there
        self.assertIn("MNF Field Pass", p.title)

    def test_team_channel_game(self):
        self.now = datetime.datetime(2026, 12, 3, 12, tzinfo=NY)
        tags = {"G": {"kind": "teams", "league": "soccer/eng.1"}}
        with boards():
            self.build([{"name": "EPL: Arsenal"}, {"name": "EPL: Nobody FC"}], tags=tags)
        channels, found = self.programs()
        self.assertEqual(list(channels), ["p1/1"])
        [p] = found["p1/1"]
        kickoff = datetime.datetime(2026, 12, 3, 20, tzinfo=datetime.timezone.utc)
        self.assertEqual(p.start, int(kickoff.timestamp()))    # kickoff, not the pregame pad
        self.assertEqual((p.title, p.subtitle), ("Premier League", "Chelsea at Arsenal"))
        self.assertEqual(p.image, "https://logo.test/ars.png")

    def test_ordinary_name_has_nothing(self):
        self.assertEqual(self.build([{"name": "US| CNN HD"}, {"name": "US| ESPN 2 HD"}]), 0)

    def test_placeholder_never_written(self):
        tags = {"G": {"kind": "slots", "zone": "America/Chicago"}}
        self.assertEqual(self.build([{"name": "NFL 01: TBD"}, {"name": "NFL 02: Will be updated soon"}],
                                    tags=tags), 0)

    def test_untagged_group_gives_nothing_for_slot_names(self):
        self.assertEqual(self.build([{"name": "NFL 02: 1pm Ravens at Bills"}]), 0)
        self.assertFalse(os.path.exists(os.path.join(self.dir.name, "event-names.json")))

    def test_unselected_tag_ignored(self):
        tags = {"G": {"kind": "slots", "zone": "America/Chicago"}}
        self.assertEqual(self.build([{"name": "NFL 02: 1pm Ravens at Bills"}], tags=tags, groups=("Other",)), 0)

    def test_no_network(self):
        boom = OSError("no network in tests")
        with mock.patch("requests.get", side_effect=boom), mock.patch("requests.Session.request", side_effect=boom), \
                mock.patch("urllib.request.urlopen", side_effect=boom):
            self.assertEqual(self.build([{"name": "NFL 01: Ravens at Bills @ 06 Dec 01:00 PM ET"}]), 1)

    def test_provider_off(self):
        self.assertEqual(self.build([{"name": "NFL 01: Ravens at Bills @ 06 Dec 01:00 PM ET"}], enabled=False), 0)

    def test_one_bad_stream_is_skipped_and_logged_once(self):
        real = events.stream_airing

        def flaky(config, provider, stream, **kw):
            if stream["name"].startswith("BAD"):
                raise ValueError("boom")
            return real(config, provider, stream, **kw)
        with mock.patch.object(events, "stream_airing", flaky), self.assertLogs("coax.guide.eventindex", "WARNING") as logs:
            n = self.build([{"name": "BAD 1"}, {"name": "BAD 2"},
                            {"name": "NFL 01: Ravens at Bills @ 06 Dec 01:00 PM ET"}])
        self.assertEqual(n, 1)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("2 streams", logs.output[0])

    def test_every_stream_failing_keeps_old_index(self):
        name = "NFL 01: Ravens at Bills @ 06 Dec 01:00 PM ET"
        self.build([{"name": name}])
        with mock.patch.object(events, "stream_airing", side_effect=KeyError("teams")), \
                self.assertLogs("coax.guide.eventindex", "WARNING"):
            self.assertEqual(self.build([{"name": name}, {"name": "US| CNN"}]), 0)
        self.assertEqual(index.status()["events"]["programs"], 1)
        self.assertIn("2 streams failed", index.status()["events"]["error"])
        self.assertEqual(self.build([{"name": "US| CNN"}]), 0)          # nothing failed: nothing is on
        self.assertEqual(index.status()["events"], {"read_at": int(self.now.timestamp()), "programs": 0, "error": ""})

    def test_failure_keeps_old_index_notes_and_clears(self):
        name = "NFL 01: Ravens at Bills @ 06 Dec 01:00 PM ET"
        self.build([{"name": name}])
        with mock.patch.object(index.Writer, "commit", side_effect=OSError("disk full")), \
                self.assertLogs("coax.guide.eventindex", "ERROR"):
            self.assertEqual(self.build([{"name": name}]), 0)
        self.assertIn("disk full", index.status()["events"]["error"])
        self.assertEqual(index.status()["events"]["programs"], 1)
        self.assertEqual([f for f in os.listdir(self.dir.name) if f.startswith(".tmp")], [])
        self.build([{"name": name}])
        self.assertEqual(index.status()["events"]["error"], "")


if __name__ == "__main__":
    unittest.main()
