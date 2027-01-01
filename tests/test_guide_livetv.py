"""Tests for app.guide.livetv — programmes XMLTV renderer."""

import copy
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from collections import namedtuple
from unittest import mock

from app import guide
from app.guide import gracenote, index, livetv, match, output, xmltv

NOW = 1796587200

Usage = namedtuple("Usage", "total used free files")


def _channel(cid, name, logo="", *, number="", group="", uuid=None):
    """A minimal config channel (no desc field — default_channel verified)."""
    return {
        "id": cid,
        "uuid": uuid or "u%s" % cid,
        "name": name,
        "number": number,
        "group": group,
        "logo": logo,
        "enabled": True,
        "streams": [{"provider": "p1", "stream_id": str(cid)}],
        "guide": {"mode": "none", "station_id": "", "xmltv_id": "", "xmltv_provider": ""},
    }


def _lineup(lineup_id, channel_ids):
    return {"id": lineup_id, "guide": "per-channel", "channels": list(channel_ids), "enabled": True}


def _cfg(channels, lineups):
    return {
        "providers": [{"id": "p1", "name": "P1", "type": "m3u"}],
        "channels": channels,
        "lineups": lineups,
        "xmltv_sources": [],
    }


class StubBrowser:
    """Duck-type stub for Browser.programmes."""

    def __init__(self, mapping, stamps=()):
        # mapping: {channel_id: [Program, ...]} or callable; stamps: the catalog stamps
        # catalog_stamps() hands livetv (provider catalog stamps via Browser._inputs).
        self._mapping = mapping
        self.calls = []
        self.stamps = tuple(sorted(stamps))

    def programmes(self, lineup_id, start, stop):
        self.calls.append((start, stop))
        m = self._mapping
        if callable(m):
            return m(lineup_id, start, stop)
        return dict(m)   # copy so caller can't mutate

    def catalog_stamps(self):
        return self.stamps


def _prog(channel_id, start, stop, title, subtitle="", desc="", image="", program_id="", episode=""):
    return index.Program(channel=channel_id, start=start, stop=stop, title=title,
                         subtitle=subtitle, desc=desc, image=image, program_id=program_id,
                         episode=episode)


class LivetvCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = os.path.join(tmp.name, "cache")
        os.makedirs(self.cache, exist_ok=True)
        self._patch_cache = mock.patch.object(guide, "CACHE_DIR", self.cache)
        self._patch_cache.start()
        self.addCleanup(self._patch_cache.stop)

    def _read_xml(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def _parse_xml(self, path):
        return ET.parse(path).getroot()


# ---------------------------------------------------------------------------
# Step 1: Shell-only + source-all-channels test
# ---------------------------------------------------------------------------

class ShellOnlyTest(LivetvCase):
    def test_shell_only_for_sourceless_channel(self):
        """Listed channels get shell <channel> elements; programmes only for channels with data."""
        ch1 = _channel(1, "News One", "http://logo/news.png")
        ch2 = _channel(2, "Sports Two", "")
        cfg = _cfg([ch1, ch2], [_lineup("main", [1, 2])])

        prog = _prog(1, NOW, NOW + 3600, "Morning Show")
        browser = StubBrowser({1: [prog]})

        path = livetv.generate("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)

        root = self._parse_xml(path)

        # Both channels get <channel> elements
        channels = root.findall("channel")
        ids = {ch.get("id") for ch in channels}
        self.assertIn("coax-1", ids)
        self.assertIn("coax-2", ids)

        # Channel 1: display-name and icon
        ch1_elem = next(c for c in channels if c.get("id") == "coax-1")
        self.assertEqual(ch1_elem.findtext("display-name"), "News One")
        icon = ch1_elem.find("icon")
        self.assertIsNotNone(icon)
        self.assertEqual(icon.get("src"), "http://logo/news.png")

        # Channel 2: display-name, no icon (empty logo)
        ch2_elem = next(c for c in channels if c.get("id") == "coax-2")
        self.assertEqual(ch2_elem.findtext("display-name"), "Sports Two")
        self.assertIsNone(ch2_elem.find("icon"))

        # Channel shell has no <desc> element
        self.assertIsNone(ch1_elem.find("desc"))
        self.assertIsNone(ch2_elem.find("desc"))

        # Programme for channel 1 is present
        progs = root.findall("programme")
        ch1_progs = [p for p in progs if p.get("channel") == "coax-1"]
        self.assertEqual(len(ch1_progs), 1)
        self.assertEqual(ch1_progs[0].findtext("title"), "Morning Show")

        # Zero programmes for channel 2
        ch2_progs = [p for p in progs if p.get("channel") == "coax-2"]
        self.assertEqual(len(ch2_progs), 0)

        # No filler text anywhere
        text = self._read_xml(path)
        for placeholder in ("no event scheduled", "no game today"):
            self.assertNotIn(placeholder, text.lower())


# ---------------------------------------------------------------------------
# Step 2: Programme shape + timestamps test
# ---------------------------------------------------------------------------

class ProgrammeShapeTest(LivetvCase):
    def _make_prog(self, program_id="EP000123", episode="2.5"):
        T = NOW
        return _prog(
            channel_id=1,
            start=T,
            stop=T + 3600,
            title="Great Show",
            subtitle="Episode Title",
            desc="A great episode.",
            image="http://img/ep.jpg",
            program_id=program_id,
            episode=episode,
        )

    def _generate_and_parse(self, program_id="EP000123", episode="2.5"):
        ch1 = _channel(1, "News One")
        cfg = _cfg([ch1], [_lineup("main", [1])])
        prog = self._make_prog(program_id=program_id, episode=episode)
        browser = StubBrowser({1: [prog]})
        path = livetv.generate("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)
        return self._parse_xml(path)

    def test_programme_shape_and_stamps(self):
        """Full programme with EP id and season.episode."""
        T = NOW
        root = self._generate_and_parse(program_id="EP000123", episode="2.5")

        progs = root.findall("programme")
        self.assertEqual(len(progs), 1)
        p = progs[0]

        # Timestamp format
        expected_start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(T))
        expected_stop = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(T + 3600))
        import re
        self.assertRegex(p.get("start"), r"^\d{14} \+0000$")
        self.assertRegex(p.get("stop"), r"^\d{14} \+0000$")
        self.assertEqual(p.get("start"), expected_start)
        self.assertEqual(p.get("stop"), expected_stop)

        # Child order: title, sub-title, desc, icon, episode-num (xmltv_ns), episode-num (onscreen), episode-num (dd_progid)
        children = list(p)
        tags = [c.tag for c in children]
        self.assertEqual(tags[:3], ["title", "sub-title", "desc"])
        # icon present (image not empty)
        icon_idx = tags.index("icon") if "icon" in tags else -1
        self.assertGreaterEqual(icon_idx, 3)
        # episode-num elements
        ep_nums = [c for c in children if c.tag == "episode-num"]
        systems = [(e.get("system"), e.text) for e in ep_nums]

        # episode="2.5" → season=2, ep=5 → xmltv_ns="1.4.", onscreen="S02E05"
        self.assertIn(("xmltv_ns", "1.4."), systems)
        self.assertIn(("onscreen", "S02E05"), systems)
        # dd_progid from EP id
        self.assertIn(("dd_progid", "EP000123"), systems)

        # Content checks
        self.assertEqual(p.findtext("title"), "Great Show")
        self.assertEqual(p.findtext("sub-title"), "Episode Title")
        self.assertEqual(p.findtext("desc"), "A great episode.")
        icon = p.find("icon")
        self.assertIsNotNone(icon)
        self.assertEqual(icon.get("src"), "http://img/ep.jpg")

    def test_sh_id_no_dd_progid(self):
        """SH program_id → no dd_progid element."""
        root = self._generate_and_parse(program_id="SH000123", episode="2.5")
        progs = root.findall("programme")
        ep_nums = [c for c in progs[0] if c.tag == "episode-num"]
        systems = [e.get("system") for e in ep_nums]
        self.assertNotIn("dd_progid", systems)

    def test_mv_id_yields_dd_progid(self):
        """L6: MV program_id (one movie/game) → dd_progid element, like EP."""
        root = self._generate_and_parse(program_id="MV000456", episode="1.2")
        progs = root.findall("programme")
        ep_nums = [c for c in progs[0] if c.tag == "episode-num"]
        systems = [(e.get("system"), e.text) for e in ep_nums]
        self.assertIn(("dd_progid", "MV000456"), systems)

    def test_episode_no_season(self):
        """episode='.5' → xmltv_ns='.4.' onscreen='E05', no dd_progid for SH."""
        root = self._generate_and_parse(program_id="SH000123", episode=".5")
        progs = root.findall("programme")
        ep_nums = [c for c in progs[0] if c.tag == "episode-num"]
        systems_texts = [(e.get("system"), e.text) for e in ep_nums]
        self.assertIn(("xmltv_ns", ".4."), systems_texts)
        self.assertIn(("onscreen", "E05"), systems_texts)

    def test_no_episode_no_ep_nums(self):
        """episode='' → no episode-num elements."""
        root = self._generate_and_parse(program_id="EP000999", episode="")
        progs = root.findall("programme")
        ep_nums = [c for c in progs[0] if c.tag == "episode-num"]
        self.assertEqual(ep_nums, [])

    def test_dd_progid_text_is_scrubbed(self):
        """dd_progid element text passes through _xml_text (L1 fix).

        program_id values are stored via index.one_program_id(), which strips
        non-alphanumeric chars — so a raw value with e.g. \x01 would not survive
        storage and would never reach dd_progid from a real DB row.  We test at
        the renderer seam (stub browser returning a Program directly) to verify:
        (a) a normal EP id "EP000123" produces a dd_progid element with that text, and
        (b) a program_id that contains a control char _xml_text would strip (but that
            still passes index.one_program_id() so the branch is reached) produces
            scrubbed output.  Because one_program_id strips non-alnum before its
            regex test, a bare control char in the id would make it fail the
            EP/MV check and never reach dd_progid.  The safe way to construct a
            reachable case is to inject via the stub a value that *starts with*
            "EP" and digits but includes a \x01 somewhere — however one_program_id
            would strip the \x01 making it "EP000123" and return that (truthy).
            We therefore call _xml_text on "EP000123" directly to confirm idempotency,
            and separately assert that a program_id with a control char that *does*
            reach the dd_progid branch (by one_program_id returning a truthy value)
            produces clean XML output.  Practically: "EP\x01000123" → one_program_id
            strips \x01 → "EP000123" (truthy) → branch entered → _xml_text("EP\x01000123")
            → "EP000123" in XML.
        """
        ch1 = _channel(1, "Ch One")
        cfg = _cfg([ch1], [_lineup("main", [1])])

        # (a) Normal EP id: dd_progid element present and text matches
        prog_normal = _prog(1, NOW, NOW + 3600, "Show", program_id="EP000123", episode="1.1")
        path = livetv.generate("main", cfg, StubBrowser({1: [prog_normal]}), now=NOW)
        self.assertIsNotNone(path)
        root = self._parse_xml(path)
        ep_nums = [e for e in root.find("programme") if e.tag == "episode-num"]
        dd = next((e for e in ep_nums if e.get("system") == "dd_progid"), None)
        self.assertIsNotNone(dd)
        self.assertEqual(dd.text, "EP000123")  # scrubbed == original for clean value

        # (b) program_id containing a control char: one_program_id strips \x01 → "EP000123"
        # (truthy), branch is entered, _xml_text strips \x01 → "EP000123" in output.
        prog_dirty = _prog(1, NOW, NOW + 3600, "Show", program_id="EP\x01000123", episode="1.1")
        path2 = livetv.generate("main", cfg, StubBrowser({1: [prog_dirty]}), now=NOW)
        self.assertIsNotNone(path2)
        root2 = self._parse_xml(path2)   # must parse (no forbidden chars)
        ep_nums2 = [e for e in root2.find("programme") if e.tag == "episode-num"]
        dd2 = next((e for e in ep_nums2 if e.get("system") == "dd_progid"), None)
        self.assertIsNotNone(dd2)
        self.assertNotIn("\x01", dd2.text or "")  # control char stripped
        self.assertEqual(dd2.text, "EP000123")    # _xml_text("EP\x01000123") == "EP000123"
        raw = self._read_xml(path2)
        self.assertNotIn("\x01", raw)

    def test_no_icon_when_image_empty(self):
        """When image is empty no <icon> child in programme."""
        ch1 = _channel(1, "News One")
        cfg = _cfg([ch1], [_lineup("main", [1])])
        prog = _prog(1, NOW, NOW + 3600, "Show", image="")
        browser = StubBrowser({1: [prog]})
        path = livetv.generate("main", cfg, browser, now=NOW)
        root = self._parse_xml(path)
        p = root.find("programme")
        self.assertIsNone(p.find("icon"))


# ---------------------------------------------------------------------------
# Step 3: Scrubbing test
# ---------------------------------------------------------------------------

class ScrubTest(LivetvCase):
    def test_control_characters_scrubbed_file_still_parses(self):
        """Control chars forbidden in XML 1.0 are stripped; file remains parseable."""
        ch1 = _channel(1, "Bad\x01Name\ufffe", "http://bad\x01logo.png/\ufffe")
        cfg = _cfg([ch1], [_lineup("main", [1])])
        prog = _prog(1, NOW, NOW + 3600, "Bad\x01Name\ufffe", desc="Desc\x0bhere")
        browser = StubBrowser({1: [prog]})
        path = livetv.generate("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)

        # File must parse successfully
        root = ET.parse(path).getroot()

        # No forbidden chars anywhere
        text = self._read_xml(path)
        self.assertNotIn("\x01", text)
        self.assertNotIn("\x0b", text)
        self.assertNotIn("\ufffe", text)

        # The good characters remain
        self.assertIn("BadName", text)


# ---------------------------------------------------------------------------
# Step 4: Horizon test
# ---------------------------------------------------------------------------

class HorizonTest(LivetvCase):
    def test_window_is_minus_24h_plus_3d(self):
        """Browser.programmes is called with start=NOW-24h, stop=NOW+HORIZON_SECONDS."""
        ch1 = _channel(1, "News One")
        cfg = _cfg([ch1], [_lineup("main", [1])])
        browser = StubBrowser({})
        livetv.generate("main", cfg, browser, now=NOW)
        self.assertEqual(len(browser.calls), 1)
        start, stop = browser.calls[0]
        self.assertEqual(start, NOW - index.KEEP_BEFORE)
        self.assertEqual(stop, NOW + livetv.HORIZON_SECONDS)


# ---------------------------------------------------------------------------
# Step 5: Fallback-copy test
# ---------------------------------------------------------------------------

class FallbackCopyTest(LivetvCase):
    def _write_today_file(self, lineup_id, elements_xml):
        """Write a minimal XMLTV file to the today's cache path."""
        path = output.xmltv_path(lineup_id)
        with open(path, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax">\n')
            f.write(elements_xml)
            f.write('</tv>\n')
        return path

    def test_fallback_copies_sourceless_from_todays_file(self):
        """Channels with no data from browser get fallback from today's file; ones with data don't duplicate."""
        T = NOW
        ch1 = _channel(1, "News One")
        ch2 = _channel(2, "Sports Two")
        cfg = _cfg([ch1, ch2], [_lineup("main", [1, 2])])

        # Today's file: programme for coax-2 (in-window) and coax-1
        in_window_start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(T - 1800))
        in_window_stop = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(T + 1800))
        today_xml = (
            f'  <programme start="{in_window_start}" stop="{in_window_stop}" channel="coax-2">'
            f'<title>Copied Show</title></programme>\n'
            f'  <programme start="{in_window_start}" stop="{in_window_stop}" channel="coax-1">'
            f'<title>Today One</title></programme>\n'
        )
        self._write_today_file("main", today_xml)

        # Browser gives data only for channel 1
        prog1 = _prog(1, T, T + 3600, "Live Show")
        browser = StubBrowser({1: [prog1]})

        path = livetv.generate("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)
        root = self._parse_xml(path)

        progs = root.findall("programme")
        ch1_progs = [p for p in progs if p.get("channel") == "coax-1"]
        ch2_progs = [p for p in progs if p.get("channel") == "coax-2"]

        # Channel 1: only from browser, not duplicated from today's file
        self.assertEqual(len(ch1_progs), 1)
        self.assertEqual(ch1_progs[0].findtext("title"), "Live Show")

        # Channel 2: copied from today's file verbatim (same attrs/text)
        self.assertEqual(len(ch2_progs), 1)
        self.assertEqual(ch2_progs[0].findtext("title"), "Copied Show")

    def test_retained_history_does_not_hide_live_or_future_fallback(self):
        cfg = _cfg([_channel(1, "News One")], [_lineup("main", [1])])
        def stamp(offset):
            return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(NOW + offset))

        self._write_today_file("main", "".join(
            f'<programme start="{stamp(start)}" stop="{stamp(stop)}" channel="coax-1"><title>{title}</title></programme>'
            for start, stop, title in [(-3600, -2700, "Duplicate"), (-3000, -1800, "Gap"),
                                       (-1800, 900, "Live"), (900, 2700, "Next")]))
        browser = StubBrowser({1: [_prog(1, NOW-3600, NOW-2700, "Earlier")]})
        root = self._parse_xml(livetv.generate("main", cfg, browser, now=NOW))
        self.assertEqual([p.findtext("title") for p in root.findall("programme")], ["Earlier", "Gap", "Live", "Next"])
        earlier, gap, *_ = root.findall("programme")
        self.assertEqual(gap.get("start"), earlier.get("stop"))

    def test_fallback_drops_filler_programmes(self):
        """Fallback programmes that are filler (channel name as title) are dropped."""
        T = NOW
        ch2 = _channel(2, "Sports Two")
        cfg = _cfg([ch2], [_lineup("main", [2])])

        in_window_start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(T - 1800))
        in_window_stop = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(T + 1800))
        # Title "Sports Two" is the channel name → filler
        today_xml = (
            f'  <programme start="{in_window_start}" stop="{in_window_stop}" channel="coax-2">'
            f'<title>Sports Two</title></programme>\n'
        )
        self._write_today_file("main", today_xml)

        browser = StubBrowser({})
        path = livetv.generate("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)
        root = self._parse_xml(path)

        # Filler programme dropped from fallback
        progs = root.findall("programme")
        ch2_progs = [p for p in progs if p.get("channel") == "coax-2"]
        self.assertEqual(len(ch2_progs), 0)

    def test_fallback_missing_today_file_continues(self):
        """Missing today's file: generation continues, channel gets shell only."""
        ch2 = _channel(2, "Sports Two")
        cfg = _cfg([ch2], [_lineup("main", [2])])
        browser = StubBrowser({})

        # No today file written — ensure it doesn't exist
        today_path = output.xmltv_path("main")
        if os.path.exists(today_path):
            os.unlink(today_path)

        path = livetv.generate("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)
        root = self._parse_xml(path)

        # Channel 2 gets a shell channel entry
        channels = root.findall("channel")
        ids = {ch.get("id") for ch in channels}
        self.assertIn("coax-2", ids)

        # No programmes
        progs = root.findall("programme")
        ch2_progs = [p for p in progs if p.get("channel") == "coax-2"]
        self.assertEqual(len(ch2_progs), 0)

    def test_fallback_corrupt_today_file_keeps_the_previous_guide(self):
        """A truncated/corrupt fallback XMLTV must not install a shell-only guide as a
        successful build: generation keeps the previous document byte-for-byte (and
        records no built key), so the next pass retries instead of caching the hole."""
        ch2 = _channel(2, "Sports Two")
        cfg = _cfg([ch2], [_lineup("main", [2])])
        browser = StubBrowser({})

        # A good build first (no fallback file yet: shell-only document on disk).
        today_path = output.xmltv_path("main")
        if os.path.exists(today_path):
            os.unlink(today_path)
        previous = livetv.generate("main", cfg, browser, now=NOW)
        self.assertIsNotNone(previous)
        with open(previous, encoding="utf-8") as f:
            before = f.read()

        # Corrupt the fallback file (cut off mid-element) and regenerate.
        with open(today_path, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax">\n')
            f.write('  <programme start="20250601120000 +0000" stop="20250601130000 +0000" channel="coax-2">')
            f.write('<title>Truncated')
            # Intentionally NOT closed — truncated XML

        with self.assertLogs("coax.guide.livetv", level="ERROR"):
            result = livetv.generate("main", cfg, browser, now=NOW)
        self.assertEqual(result, previous)
        with open(previous, encoding="utf-8") as f:
            self.assertEqual(f.read(), before)   # previous document untouched, no shells installed

    def test_fallback_out_of_window_programme_not_copied(self):
        """A programme in today's file that is entirely outside the generation window is NOT copied (L4).

        The window is [NOW - 24h, NOW + HORIZON_SECONDS).  A programme that ends before
        window_start, or starts after window_stop, must be dropped.
        """
        T = NOW
        ch2 = _channel(2, "Sports Two")
        cfg = _cfg([ch2], [_lineup("main", [2])])

        # Programme that stopped well before NOW-24h (entirely out of window).
        edge = T - index.KEEP_BEFORE
        far_past_start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(edge - 7200))
        far_past_stop = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(edge - 3600))
        # Programme entirely after window_stop
        far_future_start = time.strftime("%Y%m%d%H%M%S +0000",
                                         time.gmtime(T + livetv.HORIZON_SECONDS + 3600))
        far_future_stop = time.strftime("%Y%m%d%H%M%S +0000",
                                        time.gmtime(T + livetv.HORIZON_SECONDS + 7200))

        today_xml = (
            f'  <programme start="{far_past_start}" stop="{far_past_stop}" channel="coax-2">'
            f'<title>Old Show</title></programme>\n'
            f'  <programme start="{far_future_start}" stop="{far_future_stop}" channel="coax-2">'
            f'<title>Future Show</title></programme>\n'
        )
        self._write_today_file("main", today_xml)

        browser = StubBrowser({})
        result = livetv.generate("main", cfg, browser, now=NOW)
        self.assertIsNotNone(result)
        root = ET.parse(result).getroot()

        # Neither out-of-window programme should appear
        progs = root.findall("programme")
        ch2_progs = [p for p in progs if p.get("channel") == "coax-2"]
        self.assertEqual(len(ch2_progs), 0, "Out-of-window programmes must not be copied")

    def test_parse_stamp_matches_index_parse_time(self):
        """L7: _parse_stamp applies the stamp's UTC offset exactly like index.parse_time."""
        for stamp in ("20260214120000 +0530", "20260214120000 -0500", "20260214120000 +0000",
                      "20260214120000 Z", "20260214120000", "2026021412 -0230"):
            self.assertEqual(livetv._parse_stamp(stamp), index.parse_time(stamp), stamp)
        with self.assertRaises(ValueError):
            livetv._parse_stamp("not a timestamp")

    def test_fallback_nonutc_offset_programme_window_inclusion(self):
        """L7: fallback inclusion follows the real (offset-corrected) instants, not the digits.

        Window is [NOW-24h, NOW+3d). The -0500 programme is in-window in UTC but its digits
        read as UTC would end before the window; the +0530 programme is out-of-window in
        UTC but its digits read as UTC would fall inside it. Only the first may copy.
        """
        T = NOW
        ch2 = _channel(2, "Sports Two")
        cfg = _cfg([ch2], [_lineup("main", [2])])

        def stamped(ts, offset_seconds, label):
            return time.strftime("%Y%m%d%H%M%S ", time.gmtime(ts + offset_seconds)) + label

        edge = T - index.KEEP_BEFORE
        minus5_start = stamped(edge + 3600, -18000, "-0500")
        minus5_stop = stamped(edge + 7200, -18000, "-0500")
        plus530_start = stamped(edge - 3600, 19800, "+0530")
        plus530_stop = stamped(edge - 1800, 19800, "+0530")
        today_xml = (
            f'  <programme start="{minus5_start}" stop="{minus5_stop}" channel="coax-2">'
            f'<title>Offset Kept Show</title></programme>\n'
            f'  <programme start="{plus530_start}" stop="{plus530_stop}" channel="coax-2">'
            f'<title>Offset Dropped Show</title></programme>\n'
        )
        self._write_today_file("main", today_xml)

        path = livetv.generate("main", cfg, StubBrowser({}), now=NOW)
        self.assertIsNotNone(path)
        titles = [p.findtext("title") for p in self._parse_xml(path).findall("programme")]
        self.assertIn("Offset Kept Show", titles)
        self.assertNotIn("Offset Dropped Show", titles)


# ---------------------------------------------------------------------------
# Step 6: Game entries verbatim test
# ---------------------------------------------------------------------------

class GameEntriesTest(LivetvCase):
    def test_game_entries_verbatim(self):
        """xmltv.game_entries elems appear byte-for-byte; no duplicate shell from listed_channels."""
        ch1 = _channel(1, "News One")
        cfg = _cfg([ch1], [_lineup("main", [1])])
        browser = StubBrowser({})

        # Build a fake channel and programme element
        game_ch = ET.Element("channel", {"id": "coax-game-6000"})
        ET.SubElement(game_ch, "display-name").text = "NBA Game"
        game_ch.tail = "\n"
        game_prog = ET.Element("programme", {"start": "20250101120000 +0000",
                                              "stop": "20250101150000 +0000",
                                              "channel": "coax-game-6000"})
        ET.SubElement(game_prog, "title").text = "NBA Playoff"
        game_prog.tail = "\n"

        with mock.patch.object(xmltv, "game_entries",
                               return_value=([game_ch], [game_prog])) as mock_ge:
            path = livetv.generate("main", cfg, browser, now=NOW)
            mock_ge.assert_called_once_with(cfg, "main", now=NOW)

        self.assertIsNotNone(path)
        root = self._parse_xml(path)

        # Game channel appears
        channels = root.findall("channel")
        ids = {ch.get("id") for ch in channels}
        self.assertIn("coax-game-6000", ids)
        # No duplicate; listed_channels only has coax-1, not coax-game-6000
        self.assertNotIn("coax-game-6000", {c.get("id") for c in channels
                                             if c.get("id") != "coax-game-6000"})
        # Count: exactly 1 game channel
        game_ch_count = sum(1 for c in channels if c.get("id") == "coax-game-6000")
        self.assertEqual(game_ch_count, 1)

        # Game programme appears
        progs = root.findall("programme")
        game_progs = [p for p in progs if p.get("channel") == "coax-game-6000"]
        self.assertEqual(len(game_progs), 1)
        self.assertEqual(game_progs[0].findtext("title"), "NBA Playoff")

    def test_gracenote_lineup_no_games(self):
        """With gracenote lineup, game_entries returning ([], []) → no game channels."""
        ch1 = _channel(1, "News One")
        cfg = _cfg([ch1], [{"id": "main", "guide": "gracenote", "channels": [1], "enabled": True}])
        browser = StubBrowser({})

        with mock.patch.object(xmltv, "game_entries", return_value=([], [])):
            path = livetv.generate("main", cfg, browser, now=NOW)

        self.assertIsNotNone(path)
        root = self._parse_xml(path)
        channels = root.findall("channel")
        game_chs = [c for c in channels if (c.get("id") or "").startswith("coax-game-")]
        self.assertEqual(game_chs, [])


# ---------------------------------------------------------------------------
# Step 7: Disk-guard test
# ---------------------------------------------------------------------------

class DiskGuardTest(LivetvCase):
    def test_disk_guard_serves_existing_cache(self):
        """When disk is nearly full, generate returns existing prog_path unchanged."""
        ch1 = _channel(1, "News One")
        cfg = _cfg([ch1], [_lineup("main", [1])])
        browser = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "Show")]})

        # Pre-write the prog_path with known content
        path = livetv.prog_path("main")
        marker = "MARKER_CONTENT_DO_NOT_OVERWRITE"
        with open(path, "w", encoding="utf-8") as f:
            f.write(marker)

        low_free = index.RESERVE - 1
        with mock.patch.object(shutil, "disk_usage",
                               return_value=Usage(total=10**12, used=0, free=low_free, files=0)):
            result = livetv.generate("main", cfg, browser, now=NOW)

        self.assertEqual(result, path)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), marker)

    def test_disk_guard_no_existing_file_returns_none(self):
        """When disk is nearly full and no existing file, generate returns None."""
        ch1 = _channel(1, "News One")
        cfg = _cfg([ch1], [_lineup("main", [1])])
        browser = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "Show")]})

        path = livetv.prog_path("main")
        self.assertFalse(os.path.exists(path))

        low_free = index.RESERVE - 1
        with mock.patch.object(shutil, "disk_usage",
                               return_value=Usage(total=10**12, used=0, free=low_free, files=0)):
            result = livetv.generate("main", cfg, browser, now=NOW)

        self.assertIsNone(result)
        self.assertFalse(os.path.exists(path))

    def test_disk_guard_total_zero_no_guard(self):
        """When total=0 (network volume), disk guard is skipped and generate proceeds."""
        ch1 = _channel(1, "News One")
        cfg = _cfg([ch1], [_lineup("main", [1])])
        browser = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "Show")]})

        with mock.patch.object(shutil, "disk_usage",
                               return_value=Usage(total=0, used=0, free=0, files=0)):
            result = livetv.generate("main", cfg, browser, now=NOW)

        self.assertIsNotNone(result)
        self.assertTrue(os.path.exists(result))

    def test_disk_usage_oserror_is_logged_and_generation_proceeds(self):
        """L2: a disk_usage OSError is logged (debug) instead of swallowed silently."""
        ch1 = _channel(1, "News One")
        cfg = _cfg([ch1], [_lineup("main", [1])])
        browser = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "Show")]})
        with mock.patch.object(shutil, "disk_usage", side_effect=OSError("boom")):
            with self.assertLogs("coax.guide.livetv", level="DEBUG") as logs:
                result = livetv.generate("main", cfg, browser, now=NOW)
        self.assertIsNotNone(result)
        self.assertTrue(os.path.exists(result))
        self.assertTrue(any("disk_usage" in line for line in logs.output), logs.output)

    def test_generate_never_raises_bad_id(self):
        """ValueError from bad lineup_id is swallowed; returns None."""
        cfg = _cfg([], [])
        browser = StubBrowser({})
        result = livetv.generate("bad id!", cfg, browser, now=NOW)
        self.assertIsNone(result)

    def test_generate_never_raises_on_exception(self):
        """An exception during generation is caught; returns existing path or None."""
        ch1 = _channel(1, "News One")
        cfg = _cfg([ch1], [_lineup("main", [1])])

        def bad_programmes(lineup_id, start, stop):
            raise RuntimeError("simulated failure")

        browser = StubBrowser(bad_programmes)
        result = livetv.generate("main", cfg, browser, now=NOW)
        self.assertIsNone(result)


# ---------------------------------------------------------------------------
# Constants test
# ---------------------------------------------------------------------------

class ConstantsTest(unittest.TestCase):
    def test_renderer_version(self):
        self.assertEqual(livetv.RENDERER_VERSION, 3)

    def test_horizon_seconds(self):
        self.assertEqual(livetv.HORIZON_SECONDS, 3 * 86400)

    def test_prog_path_format(self):
        # livetv-prog-<id>.xml, never xmltv-prog-<id>.xml: the xmltv- namespace holds the plain
        # lineup guides (xmltv.guide_path), so xmltv-prog-main.xml would collide with the guide
        # of a lineup whose id is "prog-main".
        path = livetv.prog_path("main")
        self.assertIn("livetv-prog-main.xml", path)
        self.assertEqual(os.path.basename(path), "livetv-prog-main.xml")

    def test_prog_path_bad_id_raises(self):
        with self.assertRaises(ValueError):
            livetv.prog_path("bad id!")


# ---------------------------------------------------------------------------
# Cache key coverage (I3): fallback file, gracenote.regions, event_groups, channel group
# ---------------------------------------------------------------------------

class CacheKeyTest(LivetvCase):
    def setUp(self):
        super().setUp()
        livetv._reset_for_tests()

    @mock.patch("app.providers.catalog.find_stream", return_value={"group": "News"})
    def test_tv_only_group_and_numbers_change_rendered_membership(self, _stream):
        ch = _channel(1, "News One")
        ch["guide"]["station_id"] = "42"
        cfg = _cfg([ch], [dict(_lineup("main", [1]), number_lineup="USA-X")])
        browser = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "News")]})
        path = livetv.ensure("main", cfg, browser, now=NOW)

        def check(carried):
            livetv.prepare_lineups(cfg, browser, now=NOW)
            root = self._parse_xml(path)
            self.assertEqual(len(root.findall("channel")), int(carried))
            self.assertEqual(len(root.findall("programme")), int(carried))

        check(True)
        cfg["providers"][0]["tv_only_groups"] = ["News"]
        check(False)
        for sid in ("42", "43"):
            rows = [{"stationId": sid, "channel": "1"}]
            with mock.patch.object(gracenote, "_get_json", return_value=rows):
                gracenote.fetch_numbers("http://dvr", "USA-X")
            check(sid == "42")
        cfg["providers"][0]["tv_only_groups"] = []
        check(True)

    def test_fallback_file_rewrite_changes_cache_key(self):
        """Rewriting today's cached XMLTV (the fallback source) changes _cache_key."""
        cfg = _cfg([_channel(2, "Sports Two")], [_lineup("main", [2])])
        key_before = livetv._cache_key("main", cfg)
        self.assertIsNotNone(key_before)

        path = output.xmltv_path("main")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write('<tv><programme channel="coax-2"><title>One</title></programme></tv>\n')
        key_mid = livetv._cache_key("main", cfg)
        self.assertNotEqual(key_before, key_mid)

        # Size-changing rewrite changes it again.
        with open(path, "a", encoding="utf-8") as f:
            f.write("<!-- longer fallback content -->\n")
        self.assertNotEqual(key_mid, livetv._cache_key("main", cfg))

    def test_cache_key_covers_regions_event_groups_and_channel_group(self):
        """gracenote.regions, per-provider event_groups and channel group all feed the key."""
        cfg = _cfg([_channel(1, "News One")], [_lineup("main", [1])])
        base = livetv._cache_key("main", cfg)
        self.assertIsNotNone(base)

        cfg2 = copy.deepcopy(cfg)
        cfg2["gracenote"] = {"regions": ["US"]}
        self.assertNotEqual(base, livetv._cache_key("main", cfg2))

        cfg3 = copy.deepcopy(cfg)
        cfg3["providers"][0]["event_groups"] = {"Sports": {"kind": "slots", "zone": "Eastern"}}
        self.assertNotEqual(base, livetv._cache_key("main", cfg3))

        cfg4 = copy.deepcopy(cfg)
        cfg4["channels"][0]["group"] = "Sports"
        self.assertNotEqual(base, livetv._cache_key("main", cfg4))

    def test_catalog_stamp_change_changes_cache_key_and_regenerates(self):
        """A provider catalog-stamp change alone (no index, config or fallback change) folds
        into the key and regenerates the prog file through prepare_lineups."""
        ch = _channel(1, "News One", uuid="uuid-1")
        cfg = _cfg([ch], [_lineup("main", [1])])
        browser_v1 = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "v1")]}, stamps=(("p1", 111),))
        path = livetv.ensure("main", cfg, browser_v1, now=NOW)
        self.assertIsNotNone(path)
        with open(path, encoding="utf-8") as f:
            self.assertIn("v1", f.read())

        self.assertNotEqual(livetv._cache_key("main", cfg, browser_v1),
                            livetv._cache_key("main", cfg,
                                              StubBrowser({}, stamps=(("p1", 222),))))
        # Old-args callers still work and read no catalog stamps (() without a browser).
        self.assertIsNotNone(livetv._cache_key("main", cfg))
        self.assertEqual(livetv._cache_key("main", cfg),
                         livetv._cache_key("main", cfg, StubBrowser({})))

        browser_v2 = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "v2")]}, stamps=(("p1", 222),))
        livetv.prepare_lineups(cfg, browser_v2, now=NOW)
        with open(path, encoding="utf-8") as f:
            self.assertIn("v2", f.read())


# ---------------------------------------------------------------------------
# Step 1 (Task 4): livetv M3U flag tests
# ---------------------------------------------------------------------------

def _hdhomerun_channel(cid, name, *, uuid=None, number="", group=""):
    """A channel whose main stream is an HDHomeRun provider stream."""
    return {
        "id": cid,
        "uuid": uuid or "u%s" % cid,
        "name": name,
        "number": number,
        "group": group,
        "logo": "",
        "enabled": True,
        "streams": [{"provider": "hd1", "stream_id": str(cid)}],
        "guide": {"mode": "none", "station_id": "", "xmltv_id": "", "xmltv_provider": ""},
    }


def _hdhomerun_cfg(channels, lineups, base_url="http://coax:7780"):
    return {
        "providers": [{"id": "hd1", "name": "HDHomeRun", "type": "hdhomerun",
                       "host": "192.168.1.100"}],
        "channels": channels,
        "lineups": lineups,
        "xmltv_sources": [],
        "server": {"base_url": base_url},
        "transcode": "off",
    }


class LivetvM3uFlagTest(LivetvCase):
    """Step 1 (Task 4): livetv=True skips direct_hls and direct_url; every URL is {base}/stream/<uuid>.ts."""

    def _make_cfg(self, direct_hls=False, number="10"):
        ch = _hdhomerun_channel(1, "CNN HD", uuid="uuid-1", number=number)
        lineup = {"id": "main", "guide": "per-channel", "channels": [1], "enabled": True}
        if direct_hls:
            lineup["direct_hls"] = True
        cfg = _hdhomerun_cfg([ch], [lineup])
        return cfg, ch

    def test_m3u_livetv_variant_always_coax_ts(self):
        """livetv=True: every URL is {base}/stream/<uuid>.ts, never tuner URL or .m3u8."""
        cfg, ch = self._make_cfg()
        # Shared M3U (livetv=False) may have direct_url (tuner) or .ts via coax
        # livetv=True must always produce {base}/stream/<uuid>.ts
        result = output.m3u(cfg, "main", livetv=True)
        lines = result.strip().split("\n")
        url_lines = [l for l in lines if not l.startswith("#")]
        self.assertEqual(len(url_lines), 1)
        expected_url = "http://coax:7780/stream/uuid-1.ts"
        self.assertEqual(url_lines[0], expected_url)
        # Must NOT contain .m3u8
        self.assertNotIn(".m3u8", result)

    def test_m3u_livetv_true_no_direct_hls(self):
        """livetv=True: even a direct_hls lineup yields .ts URLs."""
        cfg, ch = self._make_cfg(direct_hls=True)
        # Patch _hls_main_url so direct_hls branch would fire for livetv=False
        with mock.patch.object(output, "_hls_main_url", return_value="http://cdn/stream.m3u8"):
            result = output.m3u(cfg, "main", livetv=True)
        self.assertNotIn(".m3u8", result)
        self.assertIn("/stream/uuid-1.ts", result)

    def test_m3u_livetv_true_no_direct_url(self):
        """livetv=True: even when direct_url returns a tuner URL, coax .ts is used instead."""
        cfg, ch = self._make_cfg()
        with mock.patch.object(output, "direct_url", return_value="http://tuner/stream/1.ts"):
            result = output.m3u(cfg, "main", livetv=True)
        self.assertNotIn("http://tuner", result)
        self.assertIn("/stream/uuid-1.ts", result)

    def test_m3u_livetv_false_unchanged(self):
        """livetv=False (default) keeps historical direct_url behavior."""
        cfg, ch = self._make_cfg()
        with mock.patch.object(output, "direct_url", return_value="http://tuner/1.ts"):
            result_false = output.m3u(cfg, "main", livetv=False)
            result_default = output.m3u(cfg, "main")
        self.assertIn("http://tuner/1.ts", result_false)
        self.assertEqual(result_false, result_default)

    def test_m3u_livetv_true_has_tvg_chno(self):
        """livetv=True result still has tvg-chno (same attrs as shared)."""
        cfg, ch = self._make_cfg(number="42")
        result = output.m3u(cfg, "main", livetv=True)
        self.assertIn('tvg-chno="42"', result)


# ---------------------------------------------------------------------------
# Step 2 (Task 4): ensure() semantics tests
# ---------------------------------------------------------------------------

class EnsureTest(LivetvCase):
    """ensure() semantics: first-gen synchronous, stale-while-revalidate, single-flight."""

    def setUp(self):
        super().setUp()
        livetv._reset_for_tests()

    def _make_browser_cfg(self, prog_title="v1"):
        ch = _channel(1, "News One", uuid="uuid-1", number="10")
        cfg = _cfg([ch], [_lineup("main", [1])])
        prog = _prog(1, NOW, NOW + 3600, prog_title)
        browser = StubBrowser({1: [prog]})
        return cfg, browser

    def test_ensure_first_generation_is_synchronous(self):
        """No existing file: ensure() generates synchronously and returns path with content."""
        cfg, browser = self._make_browser_cfg("v1")
        path = livetv.ensure("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)
        self.assertTrue(os.path.exists(path))
        with open(path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("v1", content)

    def test_ensure_returns_none_for_bad_id(self):
        """ensure() returns None for bad lineup_id (ValueError from prog_path)."""
        cfg = _cfg([], [])
        browser = StubBrowser({})
        result = livetv.ensure("bad id!", cfg, browser, now=NOW)
        self.assertIsNone(result)

    def test_ensure_regenerates_on_stamp_change(self):
        """Key change → stale-while-revalidate: ensure returns stale path, then background updates."""
        cfg, browser_v1 = self._make_browser_cfg("v1")

        # First gen (synchronous)
        path = livetv.ensure("main", cfg, browser_v1, now=NOW)
        self.assertIsNotNone(path)

        # Change the cache key by writing a new index file (changes _index_stamps result)
        # We do this by writing a new guide index db so the stamp changes.
        source = "dvr"
        idx_path = index.path(source)
        # Write a minimal SQLite file to change the stamp.
        import sqlite3
        conn = sqlite3.connect(idx_path)
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT, v TEXT)")
        conn.commit()
        conn.close()

        # v2 browser
        prog_v2 = _prog(1, NOW, NOW + 3600, "v2")
        browser_v2 = StubBrowser({1: [prog_v2]})

        # ensure() should return stale path immediately (key changed → background regen)
        returned_path = livetv.ensure("main", cfg, browser_v2, now=NOW)
        self.assertEqual(returned_path, path)

        # Poll until background regen writes v2
        deadline = time.time() + 5
        updated = False
        while time.time() < deadline:
            with open(path, encoding="utf-8") as f:
                content = f.read()
            if "v2" in content:
                updated = True
                break
            time.sleep(0.05)
        self.assertTrue(updated, "Background regen did not update the file to v2 within 5s")

    def test_game_entries_failure_keeps_the_previous_file(self):
        """game_entries raising must not install a guide with every game listing missing as a
        successful build: generate() keeps the previous file (and records no built key, so the
        next pass retries) instead of caching the hole."""
        cfg, browser_v1 = self._make_browser_cfg("v1")
        path = livetv.ensure("main", cfg, browser_v1, now=NOW)
        with open(path, encoding="utf-8") as f:
            before = f.read()
        with mock.patch.object(xmltv, "game_entries", side_effect=RuntimeError("boom")), \
                self.assertLogs("coax.guide.livetv", level="ERROR"):
            again = livetv.generate("main", cfg, browser_v1, now=NOW)
        self.assertEqual(again, path)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before)

    def test_ensure_no_duplicate_generation_concurrent(self):
        """While a background regen is in flight, a concurrent ensure does not start another."""
        generate_calls = []
        orig_generate = livetv.generate

        # First gen (need path to exist)
        cfg, browser_v1 = self._make_browser_cfg("v1")
        path = livetv.ensure("main", cfg, browser_v1, now=NOW)
        self.assertIsNotNone(path)

        # Trigger a stamp change
        source = "dvr"
        idx_path = index.path(source)
        import sqlite3
        conn = sqlite3.connect(idx_path)
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT, v TEXT)")
        conn.commit()
        conn.close()

        # Block generate inside the inflight lock (simulate slow generation)
        block_event = threading.Event()
        entered = threading.Event()

        def slow_generate(lineup_id, cfg_, browser_, now=None, publish_ok=None):
            generate_calls.append(1)
            entered.set()
            block_event.wait(timeout=10)
            return orig_generate(lineup_id, cfg_, browser_, now=now, publish_ok=publish_ok)

        prog_v2 = _prog(1, NOW, NOW + 3600, "v2")
        browser_v2 = StubBrowser({1: [prog_v2]})

        with mock.patch.object(livetv, "generate", side_effect=slow_generate):
            # First ensure triggers the background regen
            r1 = livetv.ensure("main", cfg, browser_v2, now=NOW)
            self.assertTrue(entered.wait(5), "background regen never entered generate")
            # A second ensure returns at once with the stale file while the rebuild is
            # still blocked — it must neither wait for the rebuild nor start another.
            second = {}

            def second_ensure():
                second["r"] = livetv.ensure("main", cfg, browser_v2, now=NOW)

            t2 = threading.Thread(target=second_ensure, daemon=True)
            t2.start()
            t2.join(timeout=2)
            try:
                self.assertFalse(t2.is_alive(), "second ensure blocked behind the rebuild")
                self.assertEqual(second.get("r"), path)
                with open(path, encoding="utf-8") as f:
                    self.assertIn("v1", f.read())   # still the stale guide, not the rebuild's
                self.assertEqual(len(generate_calls), 1)
            finally:
                block_event.set()
            t2.join(timeout=5)

        # Wait for background to finish, then: exactly 1 generate call despite 2 ensures
        deadline = time.time() + 5
        while time.time() < deadline:
            with open(path, encoding="utf-8") as f:
                if "v2" in f.read():
                    break
            time.sleep(0.05)
        self.assertEqual(len(generate_calls), 1,
                         "Expected exactly 1 generate call, got %d" % len(generate_calls))

    def test_ensure_thread_spawn_failure_releases_lock(self):
        """Thread/start raising in ensure(): no exception escapes, inflight lock released (I2)."""
        cfg, browser_v1 = self._make_browser_cfg("v1")
        path = livetv.ensure("main", cfg, browser_v1, now=NOW)
        self.assertIsNotNone(path)

        # Change the cache key
        idx_path = index.path("dvr")
        import sqlite3
        conn = sqlite3.connect(idx_path)
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT, v TEXT)")
        conn.commit()
        conn.close()

        browser_v2 = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "v2")]})
        with mock.patch.object(livetv.threading, "Thread",
                               side_effect=RuntimeError("cannot start thread")):
            result = livetv.ensure("main", cfg, browser_v2, now=NOW)   # must not raise
        self.assertEqual(result, path)
        self.assertFalse(livetv._inflight["main"].locked(),
                         "inflight lock leaked after Thread failure")

        # A subsequent ensure can spawn again and regenerates in the background.
        livetv.ensure("main", cfg, browser_v2, now=NOW)
        deadline = time.time() + 5
        updated = False
        while time.time() < deadline:
            with open(path, encoding="utf-8") as f:
                if "v2" in f.read():
                    updated = True
                    break
            time.sleep(0.05)
        self.assertTrue(updated, "ensure after spawn failure did not regenerate")

    def test_ensure_key_none_serves_existing_without_spawn(self):
        """current_key None (unknown lineup in cfg): serve existing file, spawn nothing (M1)."""
        cfg, browser = self._make_browser_cfg("v1")
        path = livetv.ensure("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)

        cfg_unknown = copy.deepcopy(cfg)
        cfg_unknown["lineups"] = []   # _cache_key -> None
        with mock.patch.object(livetv.threading, "Thread") as mock_thread:
            result = livetv.ensure("main", cfg_unknown, browser, now=NOW)
        self.assertEqual(result, path)
        mock_thread.assert_not_called()


# ---------------------------------------------------------------------------
# Step 6 (Task 4): prepare_lineups() tests
# ---------------------------------------------------------------------------

class PrepareLineupsTest(LivetvCase):
    """prepare_lineups() regenerates only ever-requested lineups whose cache key changed."""

    def setUp(self):
        super().setUp()
        livetv._reset_for_tests()

    def _write_index(self, source):
        """Write a minimal SQLite to change stamp for a source."""
        import sqlite3
        idx_path = index.path(source)
        conn = sqlite3.connect(idx_path)
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT, v TEXT)")
        conn.commit()
        conn.close()

    def test_unrequested_lineup_never_generated(self):
        """prepare_lineups does not generate for a lineup that was never requested via ensure()."""
        ch = _channel(1, "News One", uuid="uuid-1")
        cfg = _cfg([ch], [_lineup("main", [1])])
        prog = _prog(1, NOW, NOW + 3600, "Show")
        browser = StubBrowser({1: [prog]})

        with mock.patch.object(livetv, "generate", wraps=livetv.generate) as mock_gen:
            livetv.prepare_lineups(cfg, browser, now=NOW)
            mock_gen.assert_not_called()

    def test_requested_lineup_stamp_changed_regenerated(self):
        """A lineup that was ensure()'d and whose stamp changed is regenerated by prepare_lineups."""
        ch = _channel(1, "News One", uuid="uuid-1")
        cfg = _cfg([ch], [_lineup("main", [1])])
        prog_v1 = _prog(1, NOW, NOW + 3600, "v1")
        browser_v1 = StubBrowser({1: [prog_v1]})

        # Mark lineup as requested
        path = livetv.ensure("main", cfg, browser_v1, now=NOW)
        self.assertIsNotNone(path)

        # Change the stamp
        self._write_index("dvr")

        # prepare_lineups should regenerate
        prog_v2 = _prog(1, NOW, NOW + 3600, "v2")
        browser_v2 = StubBrowser({1: [prog_v2]})
        livetv.prepare_lineups(cfg, browser_v2, now=NOW)

        with open(path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("v2", content)

    def test_requested_lineup_key_unchanged_not_regenerated(self):
        """A lineup that was ensure()'d but whose key hasn't changed is NOT regenerated."""
        ch = _channel(1, "News One", uuid="uuid-1")
        cfg = _cfg([ch], [_lineup("main", [1])])
        prog_v1 = _prog(1, NOW, NOW + 3600, "v1")
        browser = StubBrowser({1: [prog_v1]})

        path = livetv.ensure("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)

        # Key unchanged — prepare_lineups should NOT regenerate
        with mock.patch.object(livetv, "generate", wraps=livetv.generate) as mock_gen:
            livetv.prepare_lineups(cfg, browser, now=NOW)
            mock_gen.assert_not_called()

    def test_failed_generate_does_not_record_built_key_and_prepare_retries(self):
        """Disk-guard failure must not record the new key; prepare retries after restore (I1)."""
        ch = _channel(1, "News One", uuid="uuid-1")
        cfg = _cfg([ch], [_lineup("main", [1])])
        browser_v1 = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "v1")]})
        path = livetv.ensure("main", cfg, browser_v1, now=NOW)
        self.assertIsNotNone(path)
        built_v1 = livetv._built_key["main"]

        self._write_index("dvr")   # stamp change -> new key
        key_v2 = livetv._cache_key("main", cfg)
        self.assertIsNotNone(key_v2)
        self.assertNotEqual(built_v1, key_v2)

        browser_v2 = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "v2")]})
        low_free = index.RESERVE - 1
        with mock.patch.object(shutil, "disk_usage",
                               return_value=Usage(total=10**12, used=0, free=low_free, files=0)):
            livetv.prepare_lineups(cfg, browser_v2, now=NOW)

        # Nothing written, key NOT recorded: prepare must retry later.
        self.assertEqual(livetv._built_key.get("main"), built_v1)
        with open(path, encoding="utf-8") as f:
            self.assertIn("v1", f.read())

        # Disk restored: prepare regenerates and only then records the key.
        livetv.prepare_lineups(cfg, browser_v2, now=NOW)
        with open(path, encoding="utf-8") as f:
            self.assertIn("v2", f.read())
        self.assertEqual(livetv._built_key.get("main"), key_v2)

    def test_prepare_prunes_unknown_lineup(self):
        """A lineup no longer in cfg is dropped from _requested/_built_key (M1)."""
        ch = _channel(1, "News One", uuid="uuid-1")
        cfg = _cfg([ch], [_lineup("main", [1])])
        browser = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "v1")]})
        path = livetv.ensure("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)
        self.assertIn("main", livetv._requested)

        cfg_gone = copy.deepcopy(cfg)
        cfg_gone["lineups"] = []
        livetv.prepare_lineups(cfg_gone, browser, now=NOW)
        self.assertNotIn("main", livetv._requested)
        self.assertNotIn("main", livetv._built_key)

    def test_prepare_prunes_idle_inflight_for_gone_lineup(self):
        """A gone lineup's idle _inflight lock is pruned alongside _requested/_built_key."""
        ch = _channel(1, "News One", uuid="uuid-1")
        cfg = _cfg([ch], [_lineup("main", [1])])
        browser = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "v1")]})
        path = livetv.ensure("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)
        self.assertIn("main", livetv._inflight)

        cfg_gone = copy.deepcopy(cfg)
        cfg_gone["lineups"] = []
        livetv.prepare_lineups(cfg_gone, browser, now=NOW)
        self.assertNotIn("main", livetv._inflight)
        self.assertNotIn("main", livetv._requested)
        self.assertNotIn("main", livetv._built_key)

    def test_prepare_keeps_held_inflight_then_prunes_after_release(self):
        """A held _inflight lock (regen in flight) is never deleted; once released, the next
        prepare pass prunes the gone lineup's entry."""
        ch = _channel(1, "News One", uuid="uuid-1")
        cfg = _cfg([ch], [_lineup("main", [1])])
        browser = StubBrowser({1: [_prog(1, NOW, NOW + 3600, "v1")]})
        path = livetv.ensure("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)

        cfg_gone = copy.deepcopy(cfg)
        cfg_gone["lineups"] = []
        lock = livetv._inflight["main"]
        lock.acquire()
        try:
            livetv.prepare_lineups(cfg_gone, browser, now=NOW)
            self.assertIn("main", livetv._inflight)   # held: kept
        finally:
            lock.release()
        livetv.prepare_lineups(cfg_gone, browser, now=NOW)
        self.assertNotIn("main", livetv._inflight)    # idle now: pruned

    def test_fallback_file_change_triggers_prepare_regen(self):
        """Today's-file rewrite (fallback source) changes the key; prepare regenerates (I3)."""
        T = NOW
        ch2 = _channel(2, "Sports Two")
        cfg = _cfg([ch2], [_lineup("main", [2])])

        def write_today(title):
            start = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(T - 1800))
            stop = time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(T + 1800))
            p = output.xmltv_path("main")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax">\n')
                f.write(f'  <programme start="{start}" stop="{stop}" channel="coax-2">'
                        f'<title>{title}</title></programme>\n</tv>\n')

        write_today("Copied Show")
        browser = StubBrowser({})
        path = livetv.ensure("main", cfg, browser, now=NOW)
        self.assertIsNotNone(path)
        with open(path, encoding="utf-8") as f:
            self.assertIn("Copied Show", f.read())

        write_today("Copied Show Extended Version")
        livetv.prepare_lineups(cfg, browser, now=NOW)
        with open(path, encoding="utf-8") as f:
            self.assertIn("Copied Show Extended Version", f.read())


class DestRegistryTest(unittest.TestCase):
    """LIVE_DESTS registry + lineup_dest_on/dest_lineups gating (Task 5)."""

    def cfg(self, jellyfin=None, channels_dvr=None, plex=None, emby=None):
        return {
            "channels_dvr": {"url": "http://dvr:8089", "enabled": True} if channels_dvr is None else channels_dvr,
            "jellyfin": {"enabled": True, "live_enabled": False} if jellyfin is None else jellyfin,
            "emby": {"enabled": True, "live_enabled": True} if emby is None else emby,
            "plex": {"enabled": True, "live_enabled": True} if plex is None else plex,
            "lineups": [
                {"id": "main", "jellyfin": {}, "dvr": {}},
                {"id": "kids", "jellyfin": {}},
                {"id": "plain"},
            ],
        }

    def test_lineup_dest_on_gates(self):
        cfg = self.cfg()
        main, kids, plain = cfg["lineups"]
        # jellyfin block present but live_enabled off -> False
        self.assertFalse(livetv.lineup_dest_on(cfg, main, "jellyfin"))
        # flip live on -> True
        cfg["jellyfin"]["live_enabled"] = True
        self.assertTrue(livetv.lineup_dest_on(cfg, main, "jellyfin"))
        self.assertTrue(livetv.lineup_dest_on(cfg, kids, "jellyfin"))
        # channels-dvr: block + enabled default True -> True; disabled -> False
        self.assertTrue(livetv.lineup_dest_on(cfg, main, "channels-dvr"))
        cfg["channels_dvr"] = {"url": "http://dvr:8089", "enabled": False}
        self.assertFalse(livetv.lineup_dest_on(cfg, main, "channels-dvr"))
        # no block -> False for every dest
        for dest in ("channels-dvr", "plex", "jellyfin", "emby"):
            self.assertFalse(livetv.lineup_dest_on(cfg, plain, dest), dest)
        # unknown dest -> False
        self.assertFalse(livetv.lineup_dest_on(cfg, main, "plex-off"))
        # plex/emby gates: enabled+live on blockless lineup -> False (no block)
        self.assertFalse(livetv.lineup_dest_on(cfg, main, "plex"))
        self.assertFalse(livetv.lineup_dest_on(cfg, main, "emby"))
        # unknown lineup id -> False (resolved via find_lineup, not an exception)
        self.assertFalse(livetv.lineup_dest_on(cfg, "nope", "jellyfin"))
        # lineup by id resolves the same as by dict
        cfg2 = self.cfg()
        cfg2["jellyfin"]["live_enabled"] = True
        self.assertTrue(livetv.lineup_dest_on(cfg2, "main", "jellyfin"))

    def test_dest_lineups_filters_and_orders(self):
        cfg = self.cfg()
        self.assertEqual([l["id"] for l in livetv.dest_lineups(cfg, "jellyfin")], [])
        cfg["jellyfin"]["live_enabled"] = True
        self.assertEqual([l["id"] for l in livetv.dest_lineups(cfg, "jellyfin")], ["main", "kids"])
        self.assertEqual(livetv.dest_lineups(cfg, "bogus"), [])

    def test_live_gate_is_live_enabled_only(self):
        """C1: for jellyfin/emby the live gate is `live_enabled` alone.

        Spec Global gates (2026-12-14-multi-backend-live-design.md): live must not
        force-enable VOD and VOD must not force-enable live, so `enabled` (the VOD
        switch) must not gate an opted-in lineup's live sync. This pins the corrected
        semantics; the previous `enabled is True and live_enabled is True` seeding is
        intentionally not preserved because it contradicted that spec and left
        live-only configs (enabled=False, live_enabled=True) with no sync.
        """
        # Live TV through coax's own Plex server is gone: a stored plex.live_enabled does nothing.
        stored = {"plex": {"live_enabled": True}, "lineups": [{"id": "main", "channels": [1], "plex": {}}]}
        self.assertEqual(livetv.dest_lineups(stored, "plex"), [])

        for dest in ("jellyfin", "emby"):
            block_key = livetv.DEST_BLOCKS[dest]

            def make(enabled, live_enabled, *, with_block=True):
                lineup = {"id": "main", "channels": [1]}
                if with_block:
                    lineup[block_key] = {}
                plain = {"id": "plain", "channels": [1]}
                return {
                    dest: {"enabled": enabled, "live_enabled": live_enabled},
                    "lineups": [lineup, plain],
                }, lineup, plain

            with self.subTest(dest=dest, case="live-only (enabled=False, live_enabled=True)"):
                cfg, lineup, _plain = make(False, True)
                self.assertTrue(livetv.lineup_dest_on(cfg, lineup, dest))
                self.assertEqual([l["id"] for l in livetv.dest_lineups(cfg, dest)], ["main"])

            with self.subTest(dest=dest, case="vod-only (enabled=True, live_enabled=False)"):
                cfg, lineup, _plain = make(True, False)
                self.assertFalse(livetv.lineup_dest_on(cfg, lineup, dest))
                self.assertEqual(livetv.dest_lineups(cfg, dest), [])

            with self.subTest(dest=dest, case="both off"):
                cfg, lineup, _plain = make(False, False)
                self.assertFalse(livetv.lineup_dest_on(cfg, lineup, dest))
                self.assertEqual(livetv.dest_lineups(cfg, dest), [])

            with self.subTest(dest=dest, case="no block -> False either way"):
                for enabled, live_enabled in ((False, True), (True, True), (True, False)):
                    cfg, lineup, plain = make(enabled, live_enabled, with_block=False)
                    self.assertFalse(livetv.lineup_dest_on(cfg, lineup, dest), (enabled, live_enabled))
                    self.assertFalse(livetv.lineup_dest_on(cfg, plain, dest), (enabled, live_enabled))
                    self.assertEqual(livetv.dest_lineups(cfg, dest), [])

    def test_channels_dvr_gate_unchanged(self):
        """channels-dvr semantics are unchanged by C1: `channels_dvr.enabled` (default on)."""
        lineup = {"id": "main", "dvr": {}, "channels": [1]}
        plain = {"id": "plain", "channels": [1]}

        def make(dvr_block):
            return {"channels_dvr": dvr_block, "lineups": [lineup, plain]}

        # enabled missing -> default True, block present -> on
        cfg = make({"url": "http://dvr:8089"})
        self.assertTrue(livetv.lineup_dest_on(cfg, lineup, "channels-dvr"))
        self.assertEqual([l["id"] for l in livetv.dest_lineups(cfg, "channels-dvr")], ["main"])
        # enabled True -> on; enabled False -> off
        self.assertTrue(livetv.lineup_dest_on(make({"enabled": True}), lineup, "channels-dvr"))
        cfg = make({"enabled": False})
        self.assertFalse(livetv.lineup_dest_on(cfg, lineup, "channels-dvr"))
        self.assertEqual(livetv.dest_lineups(cfg, "channels-dvr"), [])
        # no dvr block -> off even when enabled
        cfg = make({"enabled": True})
        self.assertFalse(livetv.lineup_dest_on(cfg, plain, "channels-dvr"))
