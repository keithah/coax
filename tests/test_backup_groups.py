import os as _os

_os.environ.setdefault("COAX_SKIP_URL_CHECK", "1")

import unittest

from app import backups


class SelectedGroupsTests(unittest.TestCase):
    def test_only_selected_groups_are_candidates(self):
        streams = [{"stream_id": "1", "name": "PL| COMEDY CENTRAL", "group": "PL| ENTERTAINMENT"},
                   {"stream_id": "2", "name": "US| COMEDY CENTRAL HD", "group": "US| ENTERTAINMENT"}]
        selected = {"US| ENTERTAINMENT"}
        cat = {"p1": {"streams": [s for s in streams if s["group"] in selected]}}
        ids = {r["stream_id"] for r in backups.suggest({"name": "COMEDY CENTRAL", "streams": []}, cat)}
        self.assertEqual(ids, {"2"})

    def test_fastchannels_offers_its_unpicked_network_groups_but_not_its_free_streaming_ones(self):
        from types import SimpleNamespace
        from app import server
        streams = [{"stream_id": "1", "name": "C-SPAN2", "group": "C-SPAN TVE"},
                   {"stream_id": "2", "name": "BBC News", "group": "Pluto TV"},
                   {"stream_id": "3", "name": "BET HD", "group": "DirecTV Stream"}]
        iptv = [{"stream_id": "9", "name": "PL| COMEDY CENTRAL", "group": "PL| ENTERTAINMENT"}]
        entries = {"fc": {"catalog": {"streams": streams}}, "tps": {"catalog": {"streams": iptv}}}
        me = SimpleNamespace(app=SimpleNamespace(catalogs=SimpleNamespace(get=entries.get)))
        cfg = {"providers": [{"id": "fc", "type": "fastchannels", "groups": ["DirecTV Stream"]},
                             {"id": "tps", "type": "xtream", "groups": []}]}
        got = server.Handler._picked_catalogs(me, cfg)
        self.assertEqual([s["stream_id"] for s in got["fc"]["streams"]], ["1", "3"])
        self.assertEqual(got["tps"]["streams"], [])


if __name__ == "__main__":
    unittest.main()
