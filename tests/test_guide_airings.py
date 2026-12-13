"""app.guide.airings: the Gracenote guide the gracenote.guide setting selects, for any part of coax (sports uses
it: test_sports_airings)."""

import os
import re
import unittest

from app import config as configmod
from app.guide import airings

SET_UP = {"channels_dvr": {"url": "http://dvr:8089"},
          "xmltv_sources": [{"id": "x1", "url": "http://epg"}, {"id": "px", "plex": {"lineup": "L"}}]}


def cfg(guide):
    return dict(SET_UP, gracenote={"regions": [], "guide": guide})


class GuidesTest(unittest.TestCase):
    def test_the_selected_backend_only(self):
        self.assertEqual(airings.guides(cfg("channels_dvr")), [("dvr", True)])
        self.assertEqual(airings.guides(cfg("plex")), [("xmltv-px", False)])

    def test_off_by_default_and_when_not_set_up(self):
        self.assertEqual(configmod.default_config()["gracenote"]["guide"], "")
        self.assertEqual(airings.guides(cfg("")), [])
        self.assertEqual(airings.guides(SET_UP), [])
        self.assertEqual(airings.guides({"gracenote": {"guide": "plex"}}), [])          # no Plex guide source
        self.assertEqual(airings.guides({"gracenote": {"guide": "channels_dvr"}}), [])  # no Channels DVR address
        self.assertEqual(airings.search(cfg(""), {"k": ("bills chiefs", 0)}, 1800), {})

    def test_setting_names_are_the_backends(self):
        self.assertEqual(set(configmod.GRACENOTE_GUIDES), {""} | set(airings.BACKENDS))

    def test_settings_page_offers_every_backend(self):
        js = open(os.path.join(os.path.dirname(__file__), "..", "app", "web", "pages", "settings.js"),
                  encoding="utf-8").read()
        block = re.search(r"^const GRACENOTE_GUIDES = \[(.*?)\];$", js, re.M).group(1)
        self.assertEqual(tuple(re.findall(r'\["([a-z_]*)",', block)), configmod.GRACENOTE_GUIDES)

    def test_config_refuses_an_unknown_backend(self):
        c = configmod.default_config()
        c["gracenote"]["guide"] = "tvtv"
        with self.assertRaises(ValueError):
            configmod.validate(c)
        c["gracenote"]["guide"] = "plex"
        configmod.validate(c)


if __name__ == "__main__":
    unittest.main()
