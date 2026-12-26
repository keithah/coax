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


class OldKodiSettingTest(unittest.TestCase):
    def test_a_config_that_still_has_it_loads_without_it(self):
        for value in ({"enabled": False}, "off", None):
            cfg = configmod.fill_defaults({"kodi": value})
            self.assertNotIn("kodi", cfg)
            cfg["lineups"][0]["kodi"] = "x"   # nor the block a lineup could have
            configmod.validate(cfg)


class RecorderRootTest(unittest.TestCase):
    def load(self, root):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            saved = configmod.default_config()
            saved["recorder"]["root"] = root
            with open(path, "w") as handle:
                json.dump(saved, handle)
            return configmod.ConfigStore(path).get()["recorder"]["root"]

    def test_an_empty_saved_root_becomes_recordings(self):
        for root in ("", "  "):
            self.assertEqual(self.load(root), "/recordings", repr(root))

    def test_a_root_that_is_no_text_becomes_recordings(self):
        for root in (None, 5, ["/mnt/x"]):
            self.assertEqual(self.load(root), "/recordings", repr(root))

    def test_a_chosen_root_is_kept(self):
        self.assertEqual(self.load("/mnt/x"), "/mnt/x")


class LiveDestConfigTest(unittest.TestCase):
    """Per-lineup live dest blocks (plex/jellyfin/emby): presence = opt-in; live_enabled gates."""

    def cfg(self):
        return configmod.fill_defaults(configmod.default_config())

    def test_lineup_dest_block_must_be_object(self):
        for key in ("plex", "jellyfin", "emby"):
            cfg = self.cfg()
            cfg["lineups"][0][key] = "x"
            with self.assertRaises(configmod.ConfigError, msg=key) as cm:
                configmod.validate(cfg)
            self.assertIn("lineup %s: %s must be an object" % (cfg["lineups"][0]["id"], key), str(cm.exception))
            cfg = self.cfg()
            cfg["lineups"][0][key] = {}
            try:
                configmod.validate(cfg)
            except configmod.ConfigError as exc:
                self.fail("%s={} refused: %s" % (key, exc))

    def test_dest_blocks_derived_from_config_registry(self):
        """M6-config: one source of truth for dest name -> per-lineup block. config owns the registry
        (LIVE_DEST_BLOCKS); app/guide/livetv DEST_BLOCKS/LIVE_DESTS are derived from it, so a future
        dest cannot be added in one place and missed in the other."""
        from app.guide.livetv import DEST_BLOCKS, LIVE_DESTS
        self.assertEqual(DEST_BLOCKS, configmod.LIVE_DEST_BLOCKS)
        self.assertEqual(LIVE_DESTS, tuple(configmod.LIVE_DEST_BLOCKS))
        # The registry is exactly what validate() checks, dvr included.
        for key in configmod.LIVE_DEST_BLOCKS.values():
            cfg = self.cfg()
            cfg["lineups"][0][key] = "x"
            with self.assertRaises(configmod.ConfigError, msg=key) as cm:
                configmod.validate(cfg)
            self.assertIn("lineup %s: %s must be an object" % (cfg["lineups"][0]["id"], key),
                          str(cm.exception))

    def test_absent_blocks_stay_absent(self):
        cfg = configmod.fill_defaults(configmod.default_config())
        configmod.validate(cfg)
        for key in ("plex", "jellyfin", "emby"):
            self.assertNotIn(key, cfg["lineups"][0])

    def test_live_enabled_defaults_and_validation(self):
        cfg = configmod.fill_defaults({})
        for dest in ("plex", "jellyfin", "emby"):
            self.assertIs(cfg[dest]["live_enabled"], False, dest)
        for dest in ("plex", "jellyfin", "emby"):
            bad = self.cfg()
            bad[dest]["live_enabled"] = "yes"
            with self.assertRaises(configmod.ConfigError, msg=dest) as cm:
                configmod.validate(bad)
            self.assertIn("%s.live_enabled must be true or false" % dest, str(cm.exception))

    def test_live_enabled_requires_the_same_connection_fields_as_enabled(self):
        # Live TV is gated on live_enabled alone, so live-only needs the same server
        # connection fields enabled requires — otherwise the syncer runs against nothing.
        # Jellyfin: url, then an API key or a Quick Connect token.
        cfg = self.cfg()
        cfg["jellyfin"].update(enabled=False, live_enabled=True, url="", api_key="", token="")
        with self.assertRaises(configmod.ConfigError) as cm:
            configmod.validate(cfg)
        self.assertIn("jellyfin.url is required", str(cm.exception))
        cfg["jellyfin"]["url"] = "http://jf:8096"
        with self.assertRaises(configmod.ConfigError) as cm:
            configmod.validate(cfg)
        self.assertIn("Connect to Jellyfin", str(cm.exception))
        cfg["jellyfin"]["token"] = "quick-connect"
        configmod.validate(cfg)                       # a token satisfies it, as for enabled
        # Emby: url, then an API key.
        cfg = self.cfg()
        cfg["emby"].update(enabled=False, live_enabled=True, url="", api_key="")
        with self.assertRaises(configmod.ConfigError) as cm:
            configmod.validate(cfg)
        self.assertIn("emby.url is required", str(cm.exception))
        cfg["emby"]["url"] = "http://em:8096"
        with self.assertRaises(configmod.ConfigError) as cm:
            configmod.validate(cfg)
        self.assertIn("enter an Emby API key", str(cm.exception))
        cfg["emby"]["api_key"] = "k"
        configmod.validate(cfg)
        # Plex: identity URL and a full-path identity_dir (the certificate lives there; the
        # listener runs live-only too, so both fields are required at save time). Gated on
        # PLEX=1 (this build's switch): set it explicitly, never rely on another test's import.
        _old_plex_env = os.environ.get("PLEX")
        try:
            os.environ["PLEX"] = "1"
            cfg = self.cfg()
            cfg["plex"].update(enabled=False, live_enabled=True, identity_url="", identity_dir="")
            with self.assertRaises(configmod.ConfigError) as cm:
                configmod.validate(cfg)
            self.assertIn("plex.identity_url is required", str(cm.exception))
            cfg["plex"]["identity_url"] = "http://identity:33400"
            with self.assertRaises(configmod.ConfigError) as cm:
                configmod.validate(cfg)
            self.assertIn("plex.identity_dir must be a full path", str(cm.exception))
            cfg["plex"]["identity_dir"] = "/plex-identity"
            configmod.validate(cfg)
            # Plex off in this build: the identity fields are not required at all.
            os.environ.pop("PLEX", None)
            cfg = self.cfg()
            cfg["plex"].update(enabled=False, live_enabled=True, identity_url="", identity_dir="")
            configmod.validate(cfg)
        finally:
            if _old_plex_env is None:
                os.environ.pop("PLEX", None)
            else:
                os.environ["PLEX"] = _old_plex_env
        # Live off and missing fields: unchanged, still fine (existing configs unaffected).
        cfg = self.cfg()
        for dest in ("jellyfin", "emby", "plex"):
            cfg[dest].update(enabled=False, live_enabled=False)
        cfg["jellyfin"].update(url="", api_key="", token="")
        cfg["emby"].update(url="", api_key="")
        cfg["plex"].update(identity_url="")
        configmod.validate(cfg)


class SportsConfigTest(unittest.TestCase):
    def test_default(self):
        self.assertEqual(configmod.fill_defaults({})["sports"], {"pinned": [], "guide": [], "favorites": [], "filter": configmod.sports_filter(None), "game_limit": 100})

    def test_game_limit_default_and_custom(self):
        for value, want in ((None, 100), (7, 7), (300, 300), (0, 100), (301, 100), ("x", 100), (True, 100),
                            ("100", 100), (7.5, 100), (100.0, 100)):
            raw = {} if value is None else {"game_limit": value}
            cfg = configmod.fill_defaults({"sports": raw})
            configmod.validate(cfg)
            self.assertEqual(cfg["sports"]["game_limit"], want, value)
        cfg = configmod.fill_defaults({})
        cfg["sports"]["game_limit"] = 301
        with self.assertRaises(configmod.ConfigError):
            configmod.validate(cfg)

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
            "filter": configmod.sports_filter(None), "game_limit": 100})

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
            self.assertEqual(configmod.fill_defaults({"sports": junk})["sports"], {"pinned": [], "guide": [], "favorites": [], "filter": configmod.sports_filter(None), "game_limit": 100})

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
