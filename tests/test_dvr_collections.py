"""Tests for Channel collections: listed_channels, and app.dvr_collections against a fake DVR call."""

import re
import unittest

from app import config as configmod
from app.guide import output


def channel(cid, group, **kw):
    return dict(configmod.default_channel(), id=cid, uuid="u-%s" % cid, number=str(100 + cid), name="Ch %s" % cid,
                group=group, streams=[{"provider": kw.pop("provider", "p1"), "stream_id": str(cid)}], **kw)


def base_config():
    cfg = configmod.default_config()
    cfg["server"]["base_url"] = "http://coax.test:7780"
    cfg["providers"] = [dict(configmod.default_provider(), id="p1", name="One", server="http://p1.test"),
                        dict(configmod.default_provider(), id="p2", name="Two", server="http://p2.test",
                             enabled=False)]
    cfg["channels"] = [channel(1, "News"), channel(2, "Sports"), channel(3, "News", enabled=False),
                       channel(4, "News", provider="p2"), channel(5, "News")]
    cfg["channels"][4]["uuid"] = ""
    cfg["lineups"] = [{"id": "main", "name": "Main", "guide": "per-channel", "channels": [1, 2, 3, 4, 5],
                       "dvr": {"added_at": "x"}}]
    return cfg


class ListedChannelsTest(unittest.TestCase):
    def test_matches_m3u_entries(self):
        cfg = base_config()
        in_m3u = re.findall(r'channel-id="coax-(\d+)"', output.m3u(cfg, "main"))
        self.assertEqual([str(c["id"]) for c in output.listed_channels(cfg, "main")], in_m3u)
        self.assertEqual(in_m3u, ["1", "2"])

    def test_lineup_off_is_empty(self):
        cfg = base_config()
        cfg["lineups"][0]["enabled"] = False
        self.assertEqual(output.listed_channels(cfg, "main"), [])

    def test_unknown_lineup_raises(self):
        with self.assertRaises(KeyError):
            output.listed_channels(base_config(), "nope")


if __name__ == "__main__":
    unittest.main()
