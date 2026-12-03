"""Tests for events.main_ref and events.event_group: which channels are event channels (no network)."""

import tempfile
import unittest
from unittest import mock

from app import guide
from app.guide import events
from app.providers import catalog

CATALOG = {("p1", "10"): "NHL Slot", ("p1", "11"): "Movies One", ("p1", "12"): "Renamed"}
GROUPS = {("p1", "10"): "NHL", ("p1", "11"): "Movies", ("p1", "12"): "NHL Plus"}


def setUpModule():
    global _TMP, _PATCHES
    _TMP = tempfile.TemporaryDirectory()
    _PATCHES = [mock.patch.object(guide, "CACHE_DIR", _TMP.name),
                mock.patch.object(catalog, "find_stream", fake_find)]
    for patcher in _PATCHES:
        patcher.start()


def tearDownModule():
    for patcher in _PATCHES:
        patcher.stop()
    _TMP.cleanup()


def fake_find(pid, sid):
    key = (pid, str(sid))
    if key not in CATALOG:
        return None
    return {"stream_id": sid, "name": CATALOG[key], "group": GROUPS[key]}


def make_config(groups=("NHL", "Movies"), tags=None, streams=None, enabled=True):
    tags = {"NHL": {"kind": "slots", "zone": "America/Chicago"}} if tags is None else tags
    refs = streams if streams is not None else [{"provider": "p1", "stream_id": "10"}]
    return {
        "providers": [{"id": "p1", "name": "One", "enabled": enabled, "groups": list(groups), "event_groups": tags}],
        "channels": [{"id": 1, "streams": refs}],
    }


def ch(cfg):
    return cfg["channels"][0]


class EventGroupTests(unittest.TestCase):
    def test_untagged_group_is_none(self):
        cfg = make_config(streams=[{"provider": "p1", "stream_id": "11"}])
        self.assertIsNone(events.event_group(cfg, ch(cfg)))

    def test_tagged_slot_group(self):
        cfg = make_config()
        self.assertEqual(events.event_group(cfg, ch(cfg)),
                         {"kind": "slots", "zone": "America/Chicago", "provider": "p1", "stream_id": "10"})

    def test_tag_on_unselected_group_is_none(self):
        cfg = make_config(groups=("Movies",))
        self.assertIsNone(events.event_group(cfg, ch(cfg)))

    def test_main_stream_decides(self):
        cfg = make_config(streams=[{"provider": "p1", "stream_id": "11"}, {"provider": "p1", "stream_id": "10"}])
        self.assertIsNone(events.event_group(cfg, ch(cfg)))

    def test_disabled_first_stream_skipped(self):
        cfg = make_config(streams=[{"provider": "p1", "stream_id": "11", "disabled": True},
                                   {"provider": "p1", "stream_id": "10"}])
        self.assertEqual(events.event_group(cfg, ch(cfg))["stream_id"], "10")
        self.assertEqual(events.main_ref(cfg, ch(cfg))["stream_id"], "10")

    def test_group_renamed_by_provider_is_none(self):
        cfg = make_config(streams=[{"provider": "p1", "stream_id": "12"}])
        self.assertIsNone(events.event_group(cfg, ch(cfg)))

    def test_no_catalog_is_none(self):
        cfg = make_config(streams=[{"provider": "p1", "stream_id": "99"}])
        self.assertIsNone(events.event_group(cfg, ch(cfg)))

    def test_switched_off_provider_has_no_main_ref(self):
        cfg = make_config(enabled=False)
        self.assertIsNone(events.main_ref(cfg, ch(cfg)))
        self.assertIsNone(events.event_group(cfg, ch(cfg)))


if __name__ == "__main__":
    unittest.main()
