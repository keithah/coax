"""app.config's sports block: normalized on load and save, never a reason to refuse a save."""

import json
import os
import tempfile
import unittest

from app import config as configmod


class SportsConfigTest(unittest.TestCase):
    def test_default(self):
        self.assertEqual(configmod.fill_defaults({})["sports"], {"pinned": [], "guide": []})

    def test_bad_entries_dropped_not_refused(self):
        cfg = configmod.fill_defaults({"sports": {
            "pinned": ["Hockey", "Soccer", 3, "Hockey", "Unamerican Football"],
            "guide": [{"kind": "league", "key": "unamerican-football/england/efl", "extra": 1},
                      {"kind": "sport", "key": "Hockey"}, {"kind": "team", "key": ""}, "x",
                      {"kind": "team", "key": "unamerican-football/wales/wrexham"},
                      {"kind": "league", "key": "unamerican-football/england/efl"}],
            "unknown": True}})
        configmod.validate(cfg)
        self.assertEqual(cfg["sports"], {
            "pinned": ["Hockey", "Unamerican Football"],
            "guide": [{"kind": "league", "key": "unamerican-football/england/efl"},
                      {"kind": "team", "key": "unamerican-football/wales/wrexham"}]})
        for junk in (None, [], "x", {"pinned": "Hockey", "guide": {}}):
            self.assertEqual(configmod.fill_defaults({"sports": junk})["sports"], {"pinned": [], "guide": []})

    def test_saved_through_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = configmod.ConfigStore(os.path.join(tmp, "config.json"))
            store.load()
            store.update(lambda cfg: cfg["sports"]["guide"].append({"kind": "team", "key": "a/b/c"}))
            with open(os.path.join(tmp, "config.json")) as f:
                self.assertEqual(json.load(f)["sports"]["guide"], [{"kind": "team", "key": "a/b/c"}])


if __name__ == "__main__":
    unittest.main()
