import glob
import os
import tempfile
import unittest

from app import guide
from app.guide import index


class IndexTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        old = guide.CACHE_DIR
        guide.CACHE_DIR = self.dir.name
        self.addCleanup(setattr, guide, "CACHE_DIR", old)
        index._notes.clear()
        index._logged.clear()
        self.now = 1796587200

    def write(self, source, programs, now=None, channel="c1"):
        w = index.Writer(source, now=now or self.now)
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

    def test_program_id_digits(self):
        self.write("dvr", [(self.now, self.now + 60, "A", "", "", "", "EP01234567.0012")])
        with index.open_reader("dvr") as r:
            self.assertEqual(r.programs(["c1"], 0, self.now + 100)["c1"][0].program_id, "EP012345670012")

    def test_window_kept(self):
        n = self.now
        h3, d14 = 3 * 3600, 14 * 86400
        self.write("dvr", [
            (n - h3 - 100, n - h3 - 1, "gone-old"),
            (n - h3 - 100, n - h3 + 1, "kept-old"),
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
        self.assertEqual(index.Writer("events", now=n).commit(), 0)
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
        for bad in ("../x", "a/b", "", "x y"):
            with self.assertRaises(ValueError):
                index.path(bad)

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
        n = self.now
        self.write("dvr", [(n, n + 60, "A")])
        a = index.stamp("dvr")
        self.write("dvr", [(n, n + 60, "A"), (n + 60, n + 120, "B")])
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


if __name__ == "__main__":
    unittest.main()
