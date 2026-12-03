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


NY = datetime.timezone(datetime.timedelta(hours=-5))   # America/New_York in December


def at_ny(day, hour=12):
    """A frozen clock: HH:00 New York time on a 2026-12-DD day."""
    return mock.patch.object(events, "clock", lambda: datetime.datetime(2026, 12, day, hour, tzinfo=NY))


def slot_config(names, sort="manual", start=8300):
    """A lineup of slot channels 1..n (stream ids 1..n in the tagged "PPV" group named by names) plus channel 99,
    "Wildlife", a regular channel in "Movies" (sorted after the slots in every mode)."""
    streams = {str(i): {"stream_id": str(i), "name": n, "group": "PPV"} for i, n in enumerate(names, 1)}
    streams["99"] = {"stream_id": "99", "name": "Movie Channel", "group": "Movies"}
    channels = [{"id": i, "name": "Slot %d" % i, "uuid": "u%d" % i, "_pnum": str(i),
                 "streams": [{"provider": "p1", "stream_id": str(i)}]} for i in range(1, len(names) + 1)]
    channels.append({"id": 99, "name": "Wildlife", "uuid": "u99", "_pnum": "99",
                     "streams": [{"provider": "p1", "stream_id": "99"}]})
    cfg = {
        "timezone": "America/New_York",
        "providers": [{"id": "p1", "name": "One", "groups": ["PPV", "Movies"],
                       "event_groups": {"PPV": {"kind": "slots", "zone": "America/New_York"}}}],
        "channels": channels,
        "lineups": [{"id": "L", "channels": [c["id"] for c in channels], "sort": sort, "start_number": start}],
    }
    return cfg, streams


def finder(streams):
    return mock.patch.object(catalog, "find_stream", lambda pid, sid: streams.get(str(sid)) if pid == "p1" else None)


def by_id(cfg, cid):
    return next(c for c in cfg["channels"] if c["id"] == cid)


class SlotStateTests(unittest.TestCase):
    def setUp(self):
        if os.path.exists(names_path()):
            os.remove(names_path())

    def visible(self, name, day=3, hour=12, seen=None):
        """Whether a slot named name is listed at HH:00 New York on 2026-12-DD; seen is the day it was first
        seen (default the same day)."""
        cfg, streams = slot_config([name])
        with finder(streams):
            if seen is not None:
                with at_ny(seen):
                    events.seen_day("p1", "1", name, "America/New_York")
            with at_ny(day, hour):
                return events.visible(cfg, by_id(cfg, 1))

    def test_idle_hidden(self):
        self.assertFalse(self.visible("NFL Game Pass 01: NO EVENT"))

    def test_event_today_shown(self):
        self.assertTrue(self.visible("LIVE EVENT 04 - 8pm UFC"))

    def test_ended_hidden(self):
        # NFL games run 3.5 h: an 8am game ends 11:30am, so at noon it is gone.
        self.assertFalse(self.visible("NFL 02: 8am Ravens at Bills"))
        self.assertTrue(self.visible("NFL 02: 8am Ravens at Bills", hour=11))

    def test_airing_past_midnight_shown(self):
        # Seen yesterday at 11pm, 3 h generic length: still on at 1am.
        self.assertTrue(self.visible("PPV 01: 11pm Boxing Night", day=3, hour=1, seen=2))

    def test_tomorrow_hidden(self):
        self.assertFalse(self.visible("PPV 03: Boxing Night @ Dec 4 8:00 PM"))

    def test_untimed_shown(self):
        self.assertTrue(self.visible("NFL Game Pass 03: MNF Field Pass with The Pat McAfee Show"))

    def test_unreadable_name_shown(self):
        self.assertTrue(self.visible("Some random stream"))

    def test_stale_name_hidden(self):
        self.assertTrue(self.visible("LIVE EVENT 04 - 8pm UFC", day=2, hour=21))
        self.assertFalse(self.visible("LIVE EVENT 04 - 8pm UFC", day=3, hour=12))

    def test_regular_channel_never_hidden(self):
        cfg, streams = slot_config(["NFL Game Pass 01: NO EVENT"])
        with finder(streams), at_ny(3):
            self.assertIsNone(events.slot_state(cfg, by_id(cfg, 99)))
            self.assertTrue(events.visible(cfg, by_id(cfg, 99)))

    def test_team_channel_not_a_slot(self):
        cfg, streams = slot_config(["Arsenal"])
        cfg["providers"][0]["event_groups"] = {"PPV": {"kind": "teams", "league": "eng.1"}}
        with finder(streams), at_ny(3):
            self.assertIsNone(events.slot_state(cfg, by_id(cfg, 1)))
            self.assertTrue(events.visible(cfg, by_id(cfg, 1)))

    def test_state_fields(self):
        cfg, streams = slot_config(["NFL 02: 8am Ravens at Bills"])
        with finder(streams), at_ny(3, hour=9):
            state = events.slot_state(cfg, by_id(cfg, 1))
        self.assertTrue(state["visible"])
        self.assertEqual(state["label"], "NFL 02")
        self.assertEqual(state["parsed"]["kind"], "event")
        self.assertEqual(state["end"], datetime.datetime(2026, 12, 3, 11, 30, tzinfo=NY))


class SlotM3uTests(unittest.TestCase):
    def setUp(self):
        if os.path.exists(names_path()):
            os.remove(names_path())

    def m3u(self, cfg, streams, hour=12):
        from app.guide import output
        with finder(streams), at_ny(3, hour):
            return output.m3u(cfg, "L")

    def test_m3u_name_is_slot_label(self):
        cfg, streams = slot_config(["NFL Game Pass 01: MNF Field Pass", "LIVE EVENT 03 - 8pm UFC",
                                    "Some random stream"])
        text = self.m3u(cfg, streams)
        self.assertIn('tvg-name="NFL Game Pass 01"', text)
        self.assertIn(',NFL Game Pass 01\n', text)
        self.assertIn('tvg-name="LIVE EVENT 03"', text)
        self.assertIn(',LIVE EVENT 03\n', text)
        self.assertIn('tvg-name="Slot 3"', text)        # no label: the channel name
        self.assertIn('tvg-name="Wildlife"', text)       # a regular channel keeps its name
        self.assertIn(",Wildlife\n", text)

    def numbers(self, sort):
        cfg, streams = slot_config(["PPV 01: 8pm Fight A", "PPV 02: NO EVENT", "PPV 03: 8pm Fight C",
                                    "PPV 04: 9pm Fight D"], sort=sort)
        text = self.m3u(cfg, streams)
        return {line.split('channel-id="coax-')[1].split('"')[0]: line.split('channel-number="')[1].split('"')[0]
                for line in text.splitlines() if line.startswith("#EXTINF")}

    def test_numbers_stable_with_hidden_neighbors(self):
        for sort in ("manual", "provider", "alpha"):
            with self.subTest(sort=sort):
                numbers = self.numbers(sort)
                self.assertNotIn("2", numbers)
                self.assertEqual((numbers["1"], numbers["3"], numbers["4"]), ("8300", "8302", "8303"))

    def test_nameless_slot_hidden_and_unreadable_catalog_does_not_raise(self):
        # The stream is still in its tagged group but has no name: hidden.
        cfg, streams = slot_config(["PPV 01: 8pm Fight A", ""])
        text = self.m3u(cfg, streams)
        self.assertIn('channel-id="coax-1"', text)
        self.assertNotIn('channel-id="coax-2"', text)
        # A catalog that cannot be read: no exception escapes, the channel cannot be told from a regular one.
        from app.guide import output
        with mock.patch.object(catalog, "find_stream", side_effect=RuntimeError("boom")), at_ny(3), \
                self.assertLogs("coax.guide.events", "ERROR"):
            text = output.m3u(cfg, "L")
        self.assertIn('channel-id="coax-2"', text)

    def test_event_code_failure_lists_every_channel(self):
        # A bug in the event code must not take the playlist down: every channel gets its normal line, one warning.
        cfg, streams = slot_config(["PPV 01: NO EVENT", "PPV 02: 8pm Fight B"])
        with mock.patch.object(events, "parse", side_effect=RuntimeError("boom")), \
                self.assertLogs("coax.guide.output", "WARNING") as logs:
            text = self.m3u(cfg, streams)
        for cid, name in ((1, "Slot 1"), (2, "Slot 2"), (99, "Wildlife")):
            self.assertIn('channel-id="coax-%d" tvg-id="coax-%d" tvg-name="%s"' % (cid, cid, name), text)
        self.assertEqual(len(logs.records), 1)

    def test_catalog_gone_lists_channel(self):
        # No catalog file at all (fresh install, failed first refresh): the group is unknown, so the channel is
        # listed as a regular one under its own name.
        cfg, streams = slot_config(["PPV 01: NO EVENT"])
        text = self.m3u(cfg, {})
        self.assertIn('tvg-name="Slot 1"', text)


class SlotGuideTests(unittest.TestCase):
    """XMLTV entries for slot channels: coax's airing from the slot name, every slot whether listed or not."""

    def setUp(self):
        if os.path.exists(names_path()):
            os.remove(names_path())
        patcher = mock.patch.object(events, "_espn_json", side_effect=OSError("no network in tests"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def entries(self, names, hour=12, **kw):
        cfg, streams = slot_config(names)
        cfg["lineups"][0].update(kw.pop("lineup", {}))
        for cid, guide_fields in kw.pop("guides", {}).items():
            by_id(cfg, cid)["guide"] = guide_fields
        with finder(streams), at_ny(3, hour):
            return events.entries(cfg, "L", **kw)

    @staticmethod
    def of(programs, cid):
        return [p for p in programs if p.get("channel") == "coax-%d" % cid]

    def test_untimed_filler(self):
        chans, progs = self.entries(["NFL Game Pass 03: MNF Field Pass with The Pat McAfee Show"])
        one = self.of(progs, 1)
        self.assertEqual([p.findtext("title") for p in one],
                         ["MNF Field Pass with The Pat McAfee Show", "No event scheduled"])
        # 12:00 New York is 17:00 UTC: the event text for 3 h, then the filler to FILLER_HOURS.
        self.assertEqual([(p.get("start"), p.get("stop")) for p in one],
                         [("20261203170000 +0000", "20261203200000 +0000"),
                          ("20261203200000 +0000", "20261204170000 +0000")])
        for p in one:
            self.assertIsNone(p.find("new"))
            self.assertIsNone(p.find("live"))

    def test_display_name_is_slot_label(self):
        chans, _progs = self.entries(["LIVE EVENT 04 - 8pm UFC", "Some random stream"])
        names = {c.get("id"): c.findtext("display-name") for c in chans}
        self.assertEqual(names["coax-1"], "LIVE EVENT 04")
        self.assertEqual(names.get("coax-2"), "Slot 2")   # unreadable name: listed, under the channel name

    def test_unreadable_shown_slot_has_a_guide(self):
        # Listed in the M3U, so its guide cell is never empty: the stream's own name for 3 h, then the filler.
        _chans, progs = self.entries(["Some random stream"])
        one = self.of(progs, 1)
        self.assertEqual([p.findtext("title") for p in one], ["Some random stream", "No event scheduled"])
        self.assertEqual([(p.get("start"), p.get("stop")) for p in one],
                         [("20261203170000 +0000", "20261203200000 +0000"),
                          ("20261203200000 +0000", "20261204170000 +0000")])

    def test_nameless_slot_channel_only(self):
        chans, progs = self.entries(["PPV 01: 8pm Fight A", ""])
        self.assertIn("coax-2", {c.get("id") for c in chans})
        self.assertEqual(self.of(progs, 2), [])

    def test_hidden_slot_still_in_xmltv(self):
        names = ["PPV 03: Boxing Night @ Dec 4 8:00 PM", "NFL Game Pass 01: NO EVENT"]
        cfg, streams = slot_config(names)
        with finder(streams), at_ny(3):
            self.assertFalse(events.visible(cfg, by_id(cfg, 1)))
            self.assertFalse(events.visible(cfg, by_id(cfg, 2)))
        chans, progs = self.entries(names)
        self.assertEqual({c.get("id") for c in chans}, {"coax-1", "coax-2"})
        self.assertIn("Boxing Night", [p.findtext("title") for p in self.of(progs, 1)])
        self.assertEqual([p.findtext("title") for p in self.of(progs, 2)], ["No event scheduled"])

    def test_slot_ignores_covered_and_guide_source(self):
        # The provider's XMLTV had programs for the slot's tvg-id, and the slot even has a station: coax's airing
        # is still the guide (build_plan never asks the provider for an event channel's programs).
        _c, progs = self.entries(["LIVE EVENT 04 - 8pm UFC"], covered={1},
                                 guides={1: {"mode": "gracenote", "station_id": "123"}}, lineup={"guide": "both"})
        self.assertIn("UFC", [p.findtext("title") for p in self.of(progs, 1)])

    def test_gracenote_lineup_still_has_none(self):
        self.assertEqual(self.entries(["LIVE EVENT 04 - 8pm UFC"], lineup={"guide": "gracenote"}), ([], []))

    def test_slot_parsed_with_group_zone_and_seen_day(self):
        # A bare time is read in the group's zone on the day the name was first seen, like the M3U.
        cfg, streams = slot_config(["PPV 01: 11pm Boxing Night"])
        with finder(streams):
            with at_ny(2):
                events.seen_day("p1", "1", "PPV 01: 11pm Boxing Night", "America/New_York")
            with at_ny(3, 1):
                [(ch, parsed)] = events.lineup_events(cfg, "L")
                state = events.slot_state(cfg, by_id(cfg, 1))
        self.assertEqual(parsed["start"], datetime.datetime(2026, 12, 2, 23, tzinfo=NY))
        self.assertEqual(parsed, state["parsed"])

    def test_fingerprint_follows_visibility(self):
        cfg, streams = slot_config(["NFL 02: 8am Ravens at Bills"])
        with finder(streams):
            with at_ny(3, 9):
                on = events.fingerprint(cfg, "L")
            with at_ny(3, 12):
                off = events.fingerprint(cfg, "L")
        self.assertNotEqual(on, off)


if __name__ == "__main__":
    unittest.main()
