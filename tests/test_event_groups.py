"""Tests for events.main_ref and events.event_group: which channels are event channels (no network)."""

import datetime
import json
import os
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


def at(day, hour=12):
    """A frozen clock: 12:00 UTC on a 2026-12-DD day."""
    return mock.patch.object(events, "clock", lambda: datetime.datetime(2026, 12, day, hour, tzinfo=datetime.timezone.utc))


def names_path():
    return os.path.join(guide.cache_dir(), "event-names.json")


class SeenDayTests(unittest.TestCase):
    def setUp(self):
        if os.path.exists(names_path()):
            os.remove(names_path())

    def test_new_name_records_today(self):
        with at(3):
            self.assertEqual(events.seen_day("p1", "10", "LIVE EVENT 04 - 8pm UFC", "America/Chicago"),
                             datetime.date(2026, 12, 3))
        with open(names_path(), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"p1/10": {"name": "LIVE EVENT 04 - 8pm UFC", "day": "2026-12-03"}})

    def test_today_is_in_the_zone(self):
        with at(3, hour=2):   # 02:00 UTC is still the 2nd in Chicago
            self.assertEqual(events.seen_day("p1", "10", "A", "America/Chicago"), datetime.date(2026, 12, 2))

    def test_same_name_keeps_old_day(self):
        with at(2):
            events.seen_day("p1", "10", "A 8pm", "America/Chicago")
        with at(3):
            self.assertEqual(events.seen_day("p1", "10", "A 8pm", "America/Chicago"), datetime.date(2026, 12, 2))

    def test_changed_name_gets_new_day(self):
        with at(2):
            events.seen_day("p1", "10", "A 8pm", "America/Chicago")
        with at(3):
            self.assertEqual(events.seen_day("p1", "10", "B 9pm", "America/Chicago"), datetime.date(2026, 12, 3))
        with open(names_path(), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"p1/10": {"name": "B 9pm", "day": "2026-12-03"}})

    def test_corrupt_file_starts_fresh(self):
        with open(names_path(), "w", encoding="utf-8") as f:
            f.write("{not json")
        with at(3), self.assertLogs("coax.guide.events", "WARNING"):
            self.assertEqual(events.seen_day("p1", "10", "A", "UTC"), datetime.date(2026, 12, 3))
        with open(names_path(), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["p1/10"]["name"], "A")


class RecordNamesTests(unittest.TestCase):
    STREAMS = [{"stream_id": "10", "name": "Slot 1", "group": "NHL"},
               {"stream_id": "11", "name": "Movie", "group": "Movies"},
               {"stream_id": "12", "name": "Slot 3", "group": "NHL Plus"},
               {"stream_id": "13", "name": "Slot 4", "group": "NHL"}]

    def setUp(self):
        if os.path.exists(names_path()):
            os.remove(names_path())

    def run_record(self, cfg, day=3):
        with at(day), mock.patch.object(catalog, "load", return_value={"streams": self.STREAMS}):
            events.record_names(cfg, "p1")

    def stored(self):
        with open(names_path(), encoding="utf-8") as f:
            return json.load(f)

    def test_record_names_only_tagged_slot_groups(self):
        cfg = make_config(groups=("NHL", "Movies", "NHL Plus"),
                          tags={"NHL": {"kind": "slots", "zone": "America/Chicago"},
                                "NHL Plus": {"kind": "teams", "league": "nhl"}})
        self.run_record(cfg)
        self.assertEqual(self.stored(), {"p1/10": {"name": "Slot 1", "day": "2026-12-03"},
                                         "p1/13": {"name": "Slot 4", "day": "2026-12-03"}})

    def test_unselected_group_not_recorded(self):
        self.run_record(make_config(groups=("Movies",)))
        self.assertFalse(os.path.exists(names_path()))

    def test_one_write_per_call(self):
        with mock.patch.object(catalog, "atomic_write_json", wraps=catalog.atomic_write_json) as write:
            self.run_record(make_config())
        self.assertEqual(write.call_count, 1)

    def test_rerun_keeps_day(self):
        cfg = make_config()
        self.run_record(cfg, day=2)
        self.run_record(cfg, day=3)
        self.assertEqual(self.stored()["p1/10"]["day"], "2026-12-02")

    def test_never_raises(self):
        with mock.patch.object(catalog, "load", side_effect=RuntimeError("boom")), \
                self.assertLogs("coax.guide.events", "ERROR"):
            events.record_names(make_config(), "p1")


if __name__ == "__main__":
    unittest.main()
