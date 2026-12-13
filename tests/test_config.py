"""app.config's sports block: normalized on load and save, never a reason to refuse a save."""

import json
import os
import tempfile
import unittest

from app import config as configmod


class SportsConfigTest(unittest.TestCase):
    def test_default(self):
        self.assertEqual(configmod.fill_defaults({})["sports"], {"pinned": [], "guide": [], "favorites": [], "filter": configmod.sports_filter(None)})

    def test_bad_entries_dropped_not_refused(self):
        cfg = configmod.fill_defaults({"sports": {
            "pinned": ["Hockey", "Soccer", 3, "Hockey", "Unamerican Football"],
            "guide": [{"kind": "league", "key": "unamerican-football/england/efl", "extra": 1},
                      {"kind": "sport", "key": "Hockey"}, {"kind": "team", "key": ""}, "x",
                      {"kind": "team", "key": "unamerican-football/wales/wrexham"},
                      {"kind": "league", "key": "unamerican-football/england/efl"}],
            "favorites": [{"kind": "team", "key": " basketball/united-states/las-vegas-aces "}, {"kind": "game", "key": "x"},
                          {"kind": "league", "key": ""}, {"kind": "team", "key": "basketball/united-states/las-vegas-aces"}, 7],
            "unknown": True}})
        configmod.validate(cfg)
        self.assertEqual(cfg["sports"], {
            "pinned": ["Hockey", "Unamerican Football"],
            "guide": [{"kind": "league", "key": "unamerican-football/england/efl"},
                      {"kind": "team", "key": "unamerican-football/wales/wrexham"}],
            "favorites": [{"kind": "team", "key": "basketball/united-states/las-vegas-aces"}],
            "filter": configmod.sports_filter(None)})

    def test_filter_kept_and_cleaned(self):
        cfg = configmod.fill_defaults({"sports": {"filter": {
            "sports": {"mode": "only", "items": ["Hockey", " Hockey ", 3, ""]}, "regions": {"mode": "sideways", "items": "x"},
            "teams": {"mode": "never", "items": ["basketball/united-states/las-vegas-aces"]}, "junk": {}}}})
        configmod.validate(cfg)
        f = cfg["sports"]["filter"]
        self.assertEqual(sorted(f), ["countries", "leagues", "regions", "sports", "teams"])
        self.assertEqual(f["sports"], {"mode": "only", "items": ["Hockey"]})
        self.assertEqual(f["regions"], {"mode": "all", "items": []})
        self.assertEqual(f["teams"], {"mode": "never", "items": ["basketball/united-states/las-vegas-aces"]})
        for junk in (None, [], "x", {"pinned": "Hockey", "guide": {}, "favorites": {}}):
            self.assertEqual(configmod.fill_defaults({"sports": junk})["sports"], {"pinned": [], "guide": [], "favorites": [], "filter": configmod.sports_filter(None)})

    def test_league_sessions_cleaned_not_refused(self):
        def entry(**more):
            return dict({"kind": "league", "key": "motorsport/intl/formula-1"}, **more)

        def clean(e):
            cfg = configmod.fill_defaults({"sports": {"guide": [e]}})
            configmod.validate(cfg)
            return cfg["sports"]["guide"]

        self.assertEqual(clean(entry(sessions=["race", "warmup", "qualifying", "race", 3])),
                         [entry(sessions=["qualifying", "race"])])
        self.assertEqual(clean(entry(sessions=[])), [entry(sessions=[])])
        for all_of_them in (["race", "sprint", "qualifying", "practice"], None, "race", {"race": True}):
            self.assertEqual(clean(entry(sessions=all_of_them)), [entry()])
        self.assertEqual(clean({"kind": "team", "key": "a/b/c", "sessions": ["race"]}), [{"kind": "team", "key": "a/b/c"}])
        both = configmod.fill_defaults({"sports": {"guide": [entry(sessions=["race"]), entry()]}})
        self.assertEqual(both["sports"]["guide"], [entry(sessions=["race"])])     # one entry per league

    def test_saved_through_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = configmod.ConfigStore(os.path.join(tmp, "config.json"))
            store.load()
            store.update(lambda cfg: cfg["sports"]["guide"].append({"kind": "team", "key": "a/b/c"}))
            with open(os.path.join(tmp, "config.json")) as f:
                self.assertEqual(json.load(f)["sports"]["guide"], [{"kind": "team", "key": "a/b/c"}])


if __name__ == "__main__":
    unittest.main()
