"""app.guide.airings: the Gracenote guides coax keeps, for any part of coax (sports uses it: test_sports_airings)."""

import unittest

from app.guide import airings


class GuidesTest(unittest.TestCase):
    def test_channels_dvr_first_then_each_plex_source(self):
        config = {"channels_dvr": {"url": "http://dvr:8089"},
                  "xmltv_sources": [{"id": "x1", "url": "http://epg"}, {"id": "px", "plex": {"lineup": "L"}}]}
        self.assertEqual(airings.guides(config), [("dvr", True), ("xmltv-px", False)])

    def test_none_without_a_gracenote_guide(self):
        self.assertEqual(airings.guides({"xmltv_sources": [{"id": "x1", "url": "http://epg"}]}), [])
        self.assertEqual(airings.search({}, {"k": ("bills chiefs", 0)}, 1800), {})


if __name__ == "__main__":
    unittest.main()
