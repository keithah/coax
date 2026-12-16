"""app.config's sports block: normalized on load and save, never a reason to refuse a save."""

import copy
import json
import os
import tempfile
import unittest

from app import config as configmod


class ProviderTranscodeInputTest(unittest.TestCase):
    def cfg(self, **provider):
        base = configmod.default_provider()
        base.update({"id": "p1", "name": "P1", "type": "hdhomerun", "server": "http://192.168.1.50",
                     "lines": [{"id": "l1", "name": "Line 1", "server": "", "username": "", "password": "",
                                "search": "", "replace": "", "max_streams": 0}]})
        base.update(provider)
        cfg = configmod.default_config()
        cfg["providers"] = [base]
        return configmod.fill_defaults(cfg)

    def test_toggle_kept_and_defaulted_off(self):
        self.assertIs(self.cfg()["providers"][0].get("transcode_input", False), False)
        self.assertIs(self.cfg(transcode_input=True)["providers"][0]["transcode_input"], True)

    def test_non_boolean_refused(self):
        with self.assertRaises(configmod.ConfigError):
            configmod.validate(self.cfg(transcode_input="yes"))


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

    def test_an_unusable_config_falls_back_to_bak_and_keeps_the_original(self):
        # Parseable JSON that fails validation (port 0) used to refuse to load outright; now the .bak is
        # tried and the unusable original kept as config.json.bad (Dec 2026 review).
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            store = configmod.ConfigStore(path)
            store.load()
            with open(path) as f:
                bad = json.load(f)
            bak = copy.deepcopy(bad)
            bak["server"]["port"] = 7799
            bad["server"]["port"] = 0
            with open(path, "w") as f:
                json.dump(bad, f)
            with open(path + ".bak", "w") as f:
                json.dump(bak, f)
            store2 = configmod.ConfigStore(path)
            cfg = store2.load()
            self.assertEqual(cfg["server"]["port"], 7799)          # the .bak's config
            with open(path + ".bad") as f:
                self.assertEqual(json.load(f)["server"]["port"], 0)   # the original, preserved

    def test_both_copies_unusable_refuses_with_the_main_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w") as f:
                f.write("{not json")
            with open(path + ".bak", "w") as f:
                f.write("{also not json")
            with self.assertRaises(configmod.ConfigError):
                configmod.ConfigStore(path).load()

    def test_filled_defaults_are_written_back_on_load(self):
        # fill_defaults mutates in place: load() must compare against a pre-fill copy, or a config missing
        # keys never gets them persisted (RevEngine review: the aliasing made the comparison always equal).
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            store = configmod.ConfigStore(path)
            store.load()
            with open(path) as f:
                cfg = json.load(f)
            del cfg["sports"]          # keys fill_defaults restores
            del cfg["timezone"]
            with open(path, "w") as f:
                json.dump(cfg, f)
            configmod.ConfigStore(path).load()
            with open(path) as f:
                after = json.load(f)
            self.assertIn("sports", after)
            self.assertIn("timezone", after)

    def test_saved_through_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = configmod.ConfigStore(os.path.join(tmp, "config.json"))
            store.load()
            store.update(lambda cfg: cfg["sports"]["guide"].append({"kind": "team", "key": "a/b/c"}))
            with open(os.path.join(tmp, "config.json")) as f:
                self.assertEqual(json.load(f)["sports"]["guide"], [{"kind": "team", "key": "a/b/c"}])


class NotifyOrderTest(unittest.TestCase):
    """Listeners get each save once, in commit order, as (what they last saw, the newest)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = configmod.ConfigStore(os.path.join(self.tmp.name, "config.json"))
        self.store.get()

    def set_zone(self, zone):
        self.store.update(lambda c: c["server"].__setitem__("timezone", zone))

    def test_a_save_made_by_a_listener_is_delivered_after_the_one_it_answers(self):
        seen = []
        zone = lambda c: c["server"].get("timezone")
        def first(old, new):
            if zone(new) == "UTC":
                self.set_zone("Europe/London")
        self.store.listeners += [first, lambda old, new: seen.append((zone(old), zone(new)))]
        start = zone(self.store.get())
        self.set_zone("UTC")
        self.assertEqual(seen, [(start, "UTC"), ("UTC", "Europe/London")])

    def test_a_change_waiting_behind_a_delivery_is_not_lost(self):
        # Another thread is delivering: this save's change (not just the newest pair) reaches the listeners.
        seen = []
        zone = lambda c: c["server"].get("timezone")
        self.store.listeners.append(lambda old, new: seen.append((zone(old), zone(new))))
        start = zone(self.store.get())
        self.store._notifying = True
        self.set_zone("UTC")
        self.store.update(lambda c: None)   # an unrelated save
        self.assertEqual(seen, [])
        self.store._notifying = False
        self.store._notify()                # the delivering thread's next round
        self.assertEqual(seen, [(start, "UTC")])


if __name__ == "__main__":
    unittest.main()
