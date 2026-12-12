"""Tests for events.main_ref and events.event_group: which channels are event channels (no network)."""

import datetime
import json
import os
import tempfile
import unittest
from unittest import mock

from app import guide
from app.guide import eventindex, events, index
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

    def test_file_read_once_until_it_changes(self):
        events.seen_day("p1", "1", "NFL 01: 1pm Ravens at Bills", "America/New_York")
        events._read_names()
        with mock.patch("json.load", side_effect=AssertionError("read again")):
            first = events._read_names()
            first["p1/9"] = {"name": "x"}           # the caller's copy: the kept one is untouched
            self.assertNotIn("p1/9", events._read_names())
        with open(names_path(), "w", encoding="utf-8") as f:
            json.dump({"p1/2": {"name": "NFL 02: 4pm Eagles at Giants", "day": "2026-12-03"}}, f)
        self.assertEqual(list(events._read_names()), ["p1/2"])

    def test_a_write_is_read_back_whatever_the_files_stamp(self):
        events._write_names({"p1/1": {"name": "A", "day": "2026-12-03"}})
        st = os.stat(names_path())
        events._read_names()
        events._write_names({"p1/1": {"name": "B", "day": "2026-12-03"}})       # same size
        os.utime(names_path(), ns=(st.st_atime_ns, st.st_mtime_ns))              # a coarse clock: the same stamp
        self.assertEqual(events._read_names()["p1/1"]["name"], "B")

    def test_new_name_records_today(self):
        with at(3):
            self.assertEqual(events.seen_day("p1", "10", "LIVE EVENT 04 - 8pm UFC", "America/Chicago"),
                             datetime.date(2026, 12, 3))
        with open(names_path(), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"p1/10": {"name": "LIVE EVENT 04 - 8pm UFC", "day": "2026-12-03",
                                                      "at": "2026-12-03T12:00:00+00:00"}})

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
            self.assertEqual(json.load(f), {"p1/10": {"name": "B 9pm", "day": "2026-12-03", "at": "2026-12-03T12:00:00+00:00"}})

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
        self.assertEqual(self.stored(), {"p1/10": {"name": "Slot 1", "day": "2026-12-03", "at": "2026-12-03T12:00:00+00:00"},
                                         "p1/13": {"name": "Slot 4", "day": "2026-12-03", "at": "2026-12-03T12:00:00+00:00"}})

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

    def test_a_rebuild_indexes_the_catalog_it_recorded_names_from(self):
        """A refresh between two reads of the catalog gave the index one matchup and the names file another. The
        catalog is read once, with the names lock held, so a refresh's newer name is never put back either."""
        cfg = make_config()
        old, new = ([{**self.STREAMS[0], "name": "Slot 1: %s 7pm" % game}] for game in ("Bears at Lions", "Cats at Dogs"))
        loads = []

        def load(pid):
            loads.append(pid)
            return {"streams": old if len(loads) == 1 else new}
        with at(3), mock.patch.object(catalog, "load", load):
            eventindex.rebuild(cfg)
        self.assertEqual(self.stored()["p1/10"]["name"], old[0]["name"])
        with index.open_reader("events") as r:
            self.assertEqual(r.channels()["p1/10"]["name"], old[0]["name"])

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

    def visible(self, name, day=3, hour=12, seen=None, seen_hour=12):
        """Whether a slot named name is listed at HH:00 New York on 2026-12-DD; seen is the day it was first
        seen (default the same day), at seen_hour."""
        cfg, streams = slot_config([name])
        with finder(streams):
            if seen is not None:
                with at_ny(seen, seen_hour):
                    events.seen_day("p1", "1", name, "America/New_York")
            with at_ny(day, hour):
                return events.visible(cfg, by_id(cfg, 1))

    def test_idle_hidden(self):
        self.assertFalse(self.visible("NFL Game Pass 01: NO EVENT"))

    def test_event_today_shown(self):
        self.assertTrue(self.visible("LIVE EVENT 04 - 8pm UFC"))

    def test_ended_hidden(self):
        # NFL games run 3.5 h: an 8am game ends 11:30am and stays listed an hour more for overtime, so at 1pm it
        # is gone.
        self.assertFalse(self.visible("NFL 02: 8am Ravens at Bills", hour=13))
        self.assertTrue(self.visible("NFL 02: 8am Ravens at Bills", hour=12))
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

    def test_late_night_card_posted_the_evening_before(self):
        # "1am" first seen at 10pm is tonight's 1am: hidden before midnight (a later day), shown from midnight and
        # while it airs.
        name = "LIVE EVENT 05 - 1am ONE Championship: Rodtang vs Takeru"
        self.assertFalse(self.visible(name, day=2, hour=23, seen=2, seen_hour=22))
        self.assertTrue(self.visible(name, day=3, hour=0, seen=2, seen_hour=22))
        self.assertTrue(self.visible(name, day=3, hour=1, seen=2, seen_hour=22))
        self.assertFalse(self.visible(name, day=3, hour=5, seen=2, seen_hour=22))

    def test_leftover_name_first_seen_after_its_end_stays_hidden(self):
        # "8pm" first seen at 11pm (already over, next one 21 h away): a leftover, not tomorrow's event.
        self.assertFalse(self.visible("LIVE EVENT 04 - 8pm UFC", day=3, hour=20, seen=2, seen_hour=23))

    def test_name_kept_without_a_moment_keeps_its_day(self):
        name = "LIVE EVENT 05 - 1am ONE Championship: Rodtang vs Takeru"
        os.makedirs(os.path.dirname(names_path()), exist_ok=True)
        with open(names_path(), "w", encoding="utf-8") as f:
            json.dump({"p1/1": {"name": name, "day": "2026-12-02"}}, f)
        self.assertFalse(self.visible(name, day=3, hour=1))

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

    def test_slot_channels_are_never_listed(self):
        # An event today, a timed event, an unreadable name: a slot channel is a source only, whatever its state.
        cfg, streams = slot_config(["NFL Game Pass 01: MNF Field Pass", "LIVE EVENT 03 - 8pm UFC",
                                    "Some random stream"])
        text = self.m3u(cfg, streams)
        for cid in (1, 2, 3):
            self.assertNotIn('channel-id="coax-%d"' % cid, text)
        self.assertNotIn("NFL Game Pass 01", text)
        self.assertIn('tvg-name="Wildlife"', text)       # a regular channel keeps its name
        self.assertIn(",Wildlife\n", text)

    def numbers(self, sort):
        cfg, streams = slot_config(["PPV 01: 8pm Fight A", "PPV 02: NO EVENT", "PPV 03: 8pm Fight C",
                                    "PPV 04: 9pm Fight D"], sort=sort)
        text = self.m3u(cfg, streams)
        return {line.split('channel-id="coax-')[1].split('"')[0]: line.split('channel-number="')[1].split('"')[0]
                for line in text.splitlines() if line.startswith("#EXTINF")}

    def test_numbers_stable_with_hidden_neighbors(self):
        # The four slots ahead of it are left out and keep their places: Wildlife is 8304, as when they were listed.
        for sort in ("manual", "provider", "alpha"):
            with self.subTest(sort=sort):
                self.assertEqual(self.numbers(sort), {"99": "8304"})

    def test_nameless_slot_hidden_and_unreadable_catalog_does_not_raise(self):
        cfg, streams = slot_config(["PPV 01: 8pm Fight A", ""])
        text = self.m3u(cfg, streams)
        self.assertNotIn('channel-id="coax-1"', text)
        self.assertNotIn('channel-id="coax-2"', text)
        # A catalog that cannot be read: no exception escapes, the channel cannot be told from a regular one.
        from app.guide import output
        with mock.patch.object(catalog, "find_stream", side_effect=RuntimeError("boom")), at_ny(3), \
                self.assertLogs("coax.guide.events", "ERROR"):
            text = output.m3u(cfg, "L")
        self.assertIn('channel-id="coax-2"', text)

    def test_event_code_failure_lists_every_channel(self):
        # A bug in the event code must not take the playlist down: every channel gets its normal line.
        cfg, streams = slot_config(["PPV 01: NO EVENT", "PPV 02: 8pm Fight B"])
        with mock.patch.object(events, "event_group", side_effect=RuntimeError("boom")), \
                self.assertLogs("coax.guide.output", "ERROR"):
            text = self.m3u(cfg, streams)
        for cid, name in ((1, "Slot 1"), (2, "Slot 2"), (99, "Wildlife")):
            self.assertIn('channel-id="coax-%d" tvg-id="coax-%d" tvg-name="%s"' % (cid, cid, name), text)

    def test_slot_reading_failure_does_not_reach_the_playlist(self):
        # The playlist no longer reads a slot's name or game: a failure there changes nothing in it.
        cfg, streams = slot_config(["PPV 01: NO EVENT", "PPV 02: 8pm Fight B"])
        with mock.patch.object(events, "parse", side_effect=RuntimeError("boom")), \
                mock.patch.object(events, "slot_game", side_effect=RuntimeError("boom")):
            text = self.m3u(cfg, streams)
        self.assertIn('tvg-id="coax-99"', text)
        self.assertNotIn('tvg-id="coax-2"', text)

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
                         ["MNF Field Pass with The Pat McAfee Show"])
        # 12:00 New York is 17:00 UTC: the event text to FILLER_HOURS, never a "No event scheduled" block.
        self.assertEqual([(p.get("start"), p.get("stop")) for p in one],
                         [("20261203170000 +0000", "20261204170000 +0000")])
        for p in one:
            self.assertIsNone(p.find("new"))
            self.assertIsNone(p.find("live"))

    def test_display_name_is_slot_label(self):
        chans, _progs = self.entries(["LIVE EVENT 04 - 8pm UFC", "Some random stream"])
        names = {c.get("id"): c.findtext("display-name") for c in chans}
        self.assertEqual(names["coax-1"], "LIVE EVENT 04")
        self.assertEqual(names.get("coax-2"), "Slot 2")   # unreadable name: listed, under the channel name

    def test_unreadable_shown_slot_has_a_guide(self):
        # Listed in the M3U, so its guide cell is never empty: the stream's own name.
        _chans, progs = self.entries(["Some random stream"])
        one = self.of(progs, 1)
        self.assertEqual([p.findtext("title") for p in one], ["Some random stream"])
        self.assertEqual([(p.get("start"), p.get("stop")) for p in one],
                         [("20261203170000 +0000", "20261204170000 +0000")])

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
        self.assertEqual(self.of(progs, 2), [])   # nothing on: hidden, and no "No event scheduled" block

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
            with at_ny(3, 13):
                off = events.fingerprint(cfg, "L")
        self.assertNotEqual(on, off)
        self.assertTrue(on[0][5] and off[0][5])     # in an event group: the events-only rebuild covers it

    def test_fingerprint_follows_untimed_title(self):
        # Same slot, no time either way: only the text the guide shows changes.
        prints = []
        for name in ("NFL Game Pass 03: MNF Field Pass", "NFL Game Pass 03: College GameDay"):
            cfg, streams = slot_config([name])
            with finder(streams), at_ny(3, 9):
                prints.append(events.fingerprint(cfg, "L"))
        self.assertNotEqual(prints[0], prints[1])


UTC = datetime.timezone.utc


def game(gid, away, home, start, place="", logo="", league="Premier League"):
    return {"id": gid, "league": league, "name": "%s at %s" % (away, home), "start": start, "stop": None,
            "teams": [away, home], "home_logo": logo, "place": place, "source": "espn"}


# ESPN's games per (league, Eastern day): Arsenal and Chelsea play at 15:00 New York today (Dec 3), Liverpool
# tomorrow; a Lakers game started 22:30 New York yesterday.
BOARDS = {
    ("soccer/eng.1", "20261203"): [game("g1", "Chelsea", "Arsenal", datetime.datetime(2026, 12, 3, 20, tzinfo=UTC),
                                        "Emirates Stadium, London", "https://logo.test/ars.png")],
    ("soccer/eng.1", "20261204"): [game("g2", "Liverpool", "Everton", datetime.datetime(2026, 12, 4, 20, tzinfo=UTC))],
    ("basketball/nba", "20261202"): [game("n1", "Boston Celtics", "Los Angeles Lakers",
                                          datetime.datetime(2026, 12, 3, 3, 30, tzinfo=UTC), league="NBA")],
}


def team(name):
    return {"name": name, "abbreviation": "", "logo": ""}


# ESPN's team lists per league.
TEAMS = {
    "soccer/eng.1": [team(n) for n in ("Arsenal", "Chelsea", "Liverpool", "Everton", "Tottenham Hotspur",
                                       "Manchester United", "Manchester City")],
    "basketball/nba": [team(n) for n in ("Boston Celtics", "Los Angeles Lakers")],
}


def boards(down=False, teams=True):
    """Cached schedules: BOARDS (None for every day when down) and TEAMS (None for every league without teams)."""
    from app.guide import schedule
    games = mock.patch.object(schedule, "cached_games", side_effect=lambda league, day: (
        None if down else list(BOARDS.get((league, day), []))))
    lists = mock.patch.object(schedule, "cached_teams", side_effect=lambda league: TEAMS.get(league) if teams else None)

    class Both:
        def __enter__(self):
            self.lists = lists.__enter__()
            return games.__enter__()

        def __exit__(self, *exc):
            games.__exit__(*exc)
            lists.__exit__(*exc)
    return Both()


def team_config(names, league="soccer/eng.1"):
    """slot_config with the group tagged as teams and channels 1..n named for the teams."""
    cfg, streams = slot_config(["EPL: " + n for n in names])
    cfg["providers"][0]["event_groups"] = {"PPV": {"kind": "teams", "league": league}}
    for i, n in enumerate(names, 1):
        by_id(cfg, i)["name"] = n
    return cfg, streams


class TeamTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(events, "_espn_json", side_effect=OSError("no network in tests"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def state(self, name, hour=12, day=3, league="soccer/eng.1", down=False, teams=True):
        cfg, streams = team_config([name], league)
        with finder(streams), at_ny(day, hour), boards(down, teams):
            return events.team_state(cfg, by_id(cfg, 1))

    def m3u(self, names, hour=12, streams=None):
        from app.guide import output
        cfg, found = team_config(names)
        with finder(found if streams is None else streams), at_ny(3, hour), boards():
            return output.m3u(cfg, "L")

    def entries(self, names, hour=12, down=False):
        cfg, streams = team_config(names)
        with finder(streams), at_ny(3, hour), boards(down):
            return events.entries(cfg, "L")

    @staticmethod
    def of(programs, cid):
        return [p for p in programs if p.get("channel") == "coax-%d" % cid]

    def test_team_plays_today_shown(self):
        state = self.state("Arsenal")
        self.assertEqual((state["visible"], state["status"], state["game"]["id"]), (True, "game", "g1"))
        self.assertNotIn('channel-id="coax-1"', self.m3u(["Arsenal"]))    # a team channel is a source only
        _chans, progs = self.entries(["Arsenal"])
        [airing] = [p for p in self.of(progs, 1) if p.find("episode-num") is not None]
        self.assertEqual(airing.findtext("title"), "Premier League")
        self.assertEqual(airing.findtext("sub-title"), "Chelsea at Arsenal")
        self.assertIn("Emirates Stadium, London", airing.findtext("desc"))
        self.assertEqual(airing.find("icon").get("src"), "https://logo.test/ars.png")
        self.assertIsNotNone(airing.find("live"))
        self.assertIsNotNone(airing.find("new"))
        self.assertEqual([c.text for c in airing.findall("category")], ["Soccer", "Sports event", "Sports"])
        # Kickoff 20:00 UTC with the pregame pad; soccer runs 2 h.
        self.assertEqual((airing.get("start"), airing.get("stop")), ("20261203194500 +0000", "20261203220000 +0000"))
        self.assertEqual(self.of(progs, 1)[-1].findtext("title"), "No game today")

    def test_team_idle_hidden(self):
        state = self.state("Liverpool")     # plays tomorrow
        self.assertEqual((state["visible"], state["status"], state["game"]), (False, "none", None))
        self.assertNotIn('channel-id="coax-1"', self.m3u(["Liverpool"]))
        self.assertIn('channel-id="coax-99"', self.m3u(["Liverpool"]))
        chans, progs = self.entries(["Liverpool"])
        self.assertIn("coax-1", {c.get("id") for c in chans})
        self.assertEqual([p.findtext("title") for p in self.of(progs, 1)], ["No game today"])

    def test_team_game_ended_hidden(self):
        self.assertTrue(self.state("Arsenal", hour=16)["visible"])     # 21:00 UTC, on until 22:00
        self.assertFalse(self.state("Arsenal", hour=18)["visible"])    # 23:00 UTC, over
        self.assertEqual(self.state("Arsenal", hour=18)["status"], "none")

    def test_team_airing_past_midnight_shown(self):
        # Yesterday's (Eastern) 22:30 NBA game runs 3 h, plus an hour of overtime: still on at 02:00, over at 03:00.
        self.assertTrue(self.state("Lakers", day=3, hour=0, league="basketball/nba")["visible"])
        self.assertTrue(self.state("Lakers", day=3, hour=2, league="basketball/nba")["visible"])
        self.assertFalse(self.state("Lakers", day=3, hour=3, league="basketball/nba")["visible"])

    def test_team_listed_through_gracenotes_airing(self):
        # Gracenote airs the 20:00 UTC game until 23:30; the schedule's 2 h plus overtime would end it at 23:00.
        class Listed(events.Guide):
            def match(self, p):
                return {"program": "EP9", "title": "Premier League Soccer", "event": "Chelsea at Arsenal",
                        "summary": "", "image": "", "genres": [], "categories": [], "live": True, "new": True,
                        "start": datetime.datetime(2026, 12, 3, 20, tzinfo=UTC),
                        "stop": datetime.datetime(2026, 12, 3, 23, 30, tzinfo=UTC)}
        self.addCleanup(lambda: os.path.exists(events._team_aired_path()) and os.remove(events._team_aired_path()))
        cfg, streams = team_config(["Arsenal"])
        with finder(streams), at_ny(3, 12), boards():
            events.entries(cfg, "L", guide=Listed({}, espn=events.Espn(offline=True)))
        self.assertTrue(self.state("Arsenal", hour=18)["visible"])     # 23:00 UTC: Gracenote still has it on
        self.assertFalse(self.state("Arsenal", hour=20)["visible"])    # 01:00 UTC: past its stop and overtime
        # ESPN moves the game a day (same id): the old airing no longer decides; listed by tomorrow's schedule.
        moved = dict(BOARDS[("soccer/eng.1", "20261203")][0], start=datetime.datetime(2026, 12, 4, 20, tzinfo=UTC))
        with mock.patch.dict(BOARDS, {("soccer/eng.1", "20261203"): [], ("soccer/eng.1", "20261204"): [moved]}):
            self.assertTrue(self.state("Arsenal", day=4, hour=16)["visible"])   # 21:00 UTC Dec 4: on

    def test_unknown_team_shown_no_guide(self):
        state = self.state("Wrexham")
        self.assertEqual((state["visible"], state["status"], state["game"]), (True, "unknown_team", None))
        self.assertNotIn('tvg-name="Wrexham"', self.m3u(["Wrexham"]))     # never listed, known team or not
        with self.assertLogs("coax.guide.events", "WARNING") as logs:
            _chans, progs = self.entries(["Wrexham", "Wrexham"])
        self.assertEqual(len([r for r in logs.records if "Wrexham" in r.getMessage()]), 1)   # once per rebuild
        one = self.of(progs, 1)
        self.assertEqual([p.findtext("title") for p in one], ["Wrexham", "No game today"])
        self.assertEqual([(p.get("start"), p.get("stop")) for p in one],
                         [("20261203170000 +0000", "20261203200000 +0000"),
                          ("20261203200000 +0000", "20261204170000 +0000")])

    def test_source_down_shown(self):
        state = self.state("Arsenal", down=True)
        self.assertEqual((state["visible"], state["status"], state["game"]), (True, "source_down", None))
        _chans, progs = self.entries(["Arsenal"], down=True)
        self.assertEqual([p.findtext("title") for p in self.of(progs, 1)], ["Arsenal", "No game today"])

    def test_home_and_away_share_episode_id(self):
        _chans, progs = self.entries(["Arsenal", "Chelsea"])
        ids = [p.findtext("episode-num") for cid in (1, 2) for p in self.of(progs, cid)
               if p.find("episode-num") is not None]
        self.assertEqual(len(ids), 2)
        self.assertEqual(ids[0], ids[1])

    def test_doubleheader_games_have_their_own_ids(self):
        one = game("m1", "Mets", "Phillies", datetime.datetime(2026, 12, 3, 17, tzinfo=UTC), league="MLB")
        two = game("m2", "Mets", "Phillies", datetime.datetime(2026, 12, 3, 23, tzinfo=UTC), league="MLB")
        keys = [events._team_airing({"game": g, "league": "baseball/mlb", "end": g["start"]},
                                    events.Guide({}, espn=events.Espn(offline=True)), NY, "")["key"]
                for g in (one, two)]
        self.assertNotEqual(keys[0], keys[1])

    def test_doubleheader_second_game_takes_over_from_the_firsts_overtime(self):
        # 1:05 PM and 4:45 PM Eastern. At 5 PM the first is in its overtime hour and the second has started.
        one = game("m1", "Atlanta Braves", "New York Mets", datetime.datetime(2026, 12, 3, 18, 5, tzinfo=UTC), league="MLB")
        two = game("m2", "Atlanta Braves", "New York Mets", datetime.datetime(2026, 12, 3, 21, 45, tzinfo=UTC), league="MLB")
        with mock.patch.dict(BOARDS, {("baseball/mlb", "20261203"): [one, two]}), \
                mock.patch.dict(TEAMS, {"baseball/mlb": [team("New York Mets"), team("Atlanta Braves")]}):
            self.assertEqual(self.state("New York Mets", hour=16, league="baseball/mlb")["game"]["id"], "m1")
            self.assertEqual(self.state("New York Mets", hour=17, league="baseball/mlb")["game"]["id"], "m2")

    def test_missing_catalog_team_shown(self):
        # No catalog (fresh install, failed first refresh): listed under the channel's own name, nothing raises.
        text = self.m3u(["Liverpool"], streams={})
        self.assertIn('channel-id="coax-1" tvg-id="coax-1" tvg-name="Liverpool"', text)

    def test_womens_team_not_matched_to_mens_board(self):
        self.assertEqual(self.state("Arsenal Women")["status"], "unknown_team")
        self.assertEqual(self.state("Arsenal Women", teams=False)["status"], "unknown_team")

    def test_known_team_without_game_in_window_hidden(self):
        # Tottenham is in the league's team list but plays no game from yesterday to tomorrow.
        state = self.state("Tottenham Hotspur")
        self.assertEqual((state["visible"], state["status"], state["game"]), (False, "none", None))
        self.assertNotIn('channel-id="coax-1"', self.m3u(["Tottenham Hotspur"]))

    def test_no_team_list_uses_the_games(self):
        self.assertEqual(self.state("Arsenal", teams=False)["status"], "game")
        self.assertEqual(self.state("Tottenham Hotspur", teams=False)["status"], "unknown_team")

    def test_listed_team_matches_sides_exactly(self):
        # The team list resolves "Manchester United"; a board side that only contains the name is another team.
        youth = game("y1", "Manchester United U21", "Chelsea", datetime.datetime(2026, 12, 3, 20, tzinfo=UTC))
        with mock.patch.dict(BOARDS, {("soccer/eng.1", "20261203"): [youth]}):
            self.assertEqual(self.state("Manchester United")["status"], "none")
            self.assertEqual(self.state("Manchester United", teams=False)["status"], "game")   # no list: looser levels

    def test_thesportsdb_board_matched_loosely(self):
        # TheSportsDB filled today's board for ESPN: its sides use its own names, not the team list's.
        sdb = dict(game("t1", "Chelsea", "Brighton and Hove Albion", datetime.datetime(2026, 12, 3, 20, tzinfo=UTC)),
                   source="thesportsdb")
        teams = TEAMS["soccer/eng.1"] + [team("Brighton & Hove Albion")]
        with mock.patch.dict(BOARDS, {("soccer/eng.1", "20261203"): [sdb]}), \
                mock.patch.dict(TEAMS, {"soccer/eng.1": teams}):
            state = self.state("Brighton & Hove Albion")
            self.assertEqual((state["visible"], state["status"], state["game"]["id"]), (True, "game", "t1"))
            # A team TheSportsDB's day does not match is listed, never hidden on a guess.
            state = self.state("Tottenham Hotspur")
            self.assertEqual((state["visible"], state["status"]), (True, "unknown_team"))
        # ESPN's own boards still decide: a known team without a game is hidden.
        self.assertEqual(self.state("Tottenham Hotspur")["status"], "none")

    def test_thesportsdb_league_with_its_own_list_still_hides(self):
        sdb = dict(game("t1", "Chelsea", "Arsenal", datetime.datetime(2026, 12, 3, 20, tzinfo=UTC)),
                   source="thesportsdb")
        with mock.patch.dict(BOARDS, {("tsdb:4328", "20261203"): [sdb]}), \
                mock.patch.dict(TEAMS, {"tsdb:4328": TEAMS["soccer/eng.1"]}):
            self.assertEqual(self.state("Arsenal", league="tsdb:4328")["status"], "game")
            self.assertEqual(self.state("Tottenham Hotspur", league="tsdb:4328")["status"], "none")

    def test_derby_kept_and_ambiguous_name_shown(self):
        derby = game("d1", "Manchester City", "Manchester United", datetime.datetime(2026, 12, 3, 20, tzinfo=UTC))
        with mock.patch.dict(BOARDS, {("soccer/eng.1", "20261203"): [derby]}):
            self.assertEqual(self.state("Manchester United")["game"]["id"], "d1")
            state = self.state("Manchester")
            self.assertEqual((state["visible"], state["status"], state["reason"]), (True, "unknown_team", "ambiguous"))
            state = self.state("Manchester", teams=False)
            self.assertEqual((state["visible"], state["status"]), (True, "unknown_team"))

    def test_team_check_failure_lists_channel(self):
        from app.guide import output
        cfg, streams = team_config(["Liverpool"])
        with finder(streams), at_ny(3), mock.patch.object(events, "event_group", side_effect=RuntimeError("boom")), \
                self.assertLogs("coax.guide.output", "ERROR"):
            text = output.m3u(cfg, "L")
        self.assertIn('tvg-name="Liverpool"', text)
        # The team reading itself is no part of the playlist any more.
        with finder(streams), at_ny(3), mock.patch.object(events, "_team", side_effect=RuntimeError("boom")):
            self.assertNotIn('tvg-name="Liverpool"', output.m3u(cfg, "L"))

    def test_request_paths_read_cache_only(self):
        # The full refresh fetched the boards and team list; two hours later (boards stale) the M3U, visibility,
        # the fingerprint and the guide entries read the cached copies and never ask ESPN.
        from app.guide import output, schedule
        cfg, streams = team_config(["Arsenal", "Wrexham"])
        with open(os.path.join(os.path.dirname(__file__), "fixtures", "guide", "espn-scoreboards.json"),
                  encoding="utf-8") as f:
            data = json.load(f)
        urls = []

        def get_json(url):
            urls.append(url)
            if "/teams" in url:
                return {"sports": [{"leagues": [{"teams": [{"team": {"displayName": n}} for n in
                                                           ("Arsenal", "Chelsea")]}]}]}
            return data["soccer/eng.1"]
        with at_ny(3, 12):
            schedule.refresh(cfg, get_json=get_json)
        self.assertEqual(len(urls), 4)     # yesterday, today and tomorrow's boards, the team list
        network = mock.Mock(side_effect=OSError("no network on a request path"))
        with finder(streams), at_ny(3, 14), mock.patch.object(events, "_espn_json", network):
            text = output.m3u(cfg, "L")
            state = events.team_state(cfg, by_id(cfg, 1))
            events.visible(cfg, by_id(cfg, 2))
            events.fingerprint(cfg, "L")
            events.entries(cfg, "L")
        network.assert_not_called()
        self.assertEqual(state["status"], "game")     # Arsenal at Chelsea, 19:30 UTC
        self.assertNotIn('tvg-name="Arsenal"', text)

    def test_one_schedule_read_per_league_and_day(self):
        from app.guide import output
        cfg, streams = team_config(["Arsenal", "Chelsea", "Liverpool"])
        with finder(streams), at_ny(3), boards() as fake:
            output.m3u(cfg, "L")
            self.assertEqual(fake.call_count, 0)    # the playlist lists no team channel and reads no schedule
            memo = {}
            for c in cfg["channels"]:
                events.team_state(cfg, c, memo=memo)
        self.assertEqual(fake.call_count, 3)    # yesterday, today and tomorrow, once each

    def test_fingerprint_follows_team_visibility(self):
        cfg, streams = team_config(["Arsenal"])
        with finder(streams), boards():
            with at_ny(3, 12):
                on = events.fingerprint(cfg, "L")
            with at_ny(3, 18):
                off = events.fingerprint(cfg, "L")
        self.assertNotEqual(on, off)
        self.assertIn("g1", on[0])
        self.assertTrue(on[0][5])


if __name__ == "__main__":
    unittest.main()
