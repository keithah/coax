import unittest

from app.guide import match


class FillerTest(unittest.TestCase):
    def test_filler(self):
        for title, names in [
            ("US: FOX Sports 1 FHD @ 11PM", ["US: FOX Sports 1 FHD"]),
            ("Fox Sports 1 11:00 PM", ["FOX SPORTS 1 HD"]),
            ("FOX Sports 1 - 23:00", ["FOX SPORTS 1 HD"]),
            ("No event scheduled", []),
            ("No game today", []),
            ("Up next: Late Show", []),
        ]:
            self.assertTrue(match.is_filler(title, names), title)

    def test_dash_needs_a_clock(self):
        self.assertFalse(match.is_filler("Survivor - 12", ["Survivor"]))
        self.assertTrue(match.is_filler("Fox Sports 1 - 11:00 PM", ["Fox Sports 1"]))
        self.assertTrue(match.is_filler("Fox Sports 1 @ 11", ["Fox Sports 1"]))

    def test_real_programs(self):
        for title, names in [
            ("CNN Newsroom", ["CNN"]),
            ("FOX Sports 2 @ 11PM", ["FOX Sports 1"]),
            ("Dateline", []),
            ("", ["CNN"]),
        ]:
            self.assertFalse(match.is_filler(title, names), title)


if __name__ == "__main__":
    unittest.main()
