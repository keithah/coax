"""Breaks for POST /client/v1/ads. Clear streams share the timeline read from the outgoing pictures.
Protected video goes directly to the player, so no picture of it can be marked (app/engine/admarks.py).

The playlist of such a stream is not encrypted, and most sources announce their ads in it: coax reads the one the player
was sent to and answers with the ads on the player's own clock. The player says what time of day it is showing, since the
two share no other clock. Where nothing is announced, the captions the player reads tell, by their silence
(app/engine/captions.py). Only marker types and the streams that carried them persist.
"""
import base64
import bisect
import collections
import xml.etree.ElementTree as ET
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests

from app import renditions

sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "engine"))
import admarks    # noqa: E402 - the engines run as scripts of their own, so these name each other without the package
import captions   # noqa: E402

log = logging.getLogger("coax.server")

EVERY = 5            # seconds between an app's questions, in capabilities
DEADLINE = 4         # for a playlist, so that an answer is there before the next question
MOST = 4 << 20       # bytes of a playlist: Fubo lists four hours of video
KEEP = 15 * 60       # seconds without a question after which a play is over
SOURCE_FOR = 24 * 3600   # as drmrelay.SOURCE_FOR: a play still has the stream it started with
AHEAD = 1000         # of those lines
MOVED = 15.0         # seconds a play gets ahead of the time that went by only when its viewer moves it
LATEST = 1e11        # of a time of day: an app that sends milliseconds is told so
AWAY = 4 * EVERY     # seconds without a question after which nobody knows what was said meanwhile
NEAR = 600.0         # seconds around what is on the screen that an answer covers


def _joined(spans, tolerance=1):
    """Ads that follow at once are one break."""
    out = []
    for start, end in sorted(spans, key=lambda s: s[0]):
        if out and (out[-1][1] is None or start <= out[-1][1] + tolerance):
            out[-1][1] = None if end is None or out[-1][1] is None else max(end, out[-1][1])
        else:
            out.append([start, end])
    return out


def of_hls(marks, text, retain_cues=False, timed=None):
    """Return [[start, end or None]] in wall time. With retain_cues, carry the
    reader's cue history for NEAR seconds for paused players. Renumbering
    clears that history. Always rebuild dated ranges from the latest tags."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    first = next((int(line[22:]) for line in lines if re.fullmatch(r"#EXT-X-MEDIA-SEQUENCE:\d+", line)), 0)
    segs, dates, date, length = [], [], None, 0.0
    for line in lines:
        if line.startswith("#EXTINF:"):
            length = admarks._number(line[8:].partition(",")[0]) or 0.0
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            try:
                date = admarks._date(line[25:])
            except ValueError:
                pass
        elif not line.startswith("#"):
            segs.append({"n": first + len(segs), "d": length})
            dates.append(date)
            date = None if date is None else date + length
    if marks.last is not None and first > marks.last + 1:
        marks.open = None       # its end may have been in what was not read
    marks.playlist(lines, segs, retain=NEAR)
    # Keep cue history separate. A later tag may shorten a dated range already
    # outside the playlist, even one that was joined to a neighbouring break.
    before = marks.cue_history if retain_cues else ()
    if timed is not None:
        timed.intersection_update(marks.cue_ends)
    since = next((date for date in dates[:1] if date is not None), None)
    spans = [] if since is None else [[start, since if end is None else min(end, since)] for start, end in before
                                      if start < since and (end is None or end > since - NEAR)]
    for seg, date in zip(segs, dates):
        for start, left, _, *kind in marks.of.get(seg["n"], ()) if date is not None else ():
            if kind != ["cue"]:
                continue
            end = seg["d"] if left is None else min(left, seg["d"])
            if end > max(start, 0.0):
                if timed is not None and left is not None:
                    timed.add(round(date + left, 3))
                    # The cue reader closes a countdown with less than 300 ms left.
                    # Keep the earlier boundary when EXTINF rounding leaves a small remainder.
                    if 0 < left - end < 0.3:
                        timed.add(round(date + end, 3))
                spans.append([date + max(start, 0.0), date + end])
                if seg is segs[-1] and (left is None or left > end):    # it goes on past what is listed
                    spans[-1][1] = None if left is None else date + left
    marks.cue_history = _joined(spans)
    marks.cue_ends = {round(end, 3) for _, end in marks.cue_history if end is not None}
    estimates = []
    if since is not None:
        until = max(date + seg["d"] for seg, date in zip(segs, dates) if date is not None)
        for start, duration, out, _, _, _, _, estimate in marks.ranges.values():
            length = duration if duration is not None else estimate
            if not out or start >= until or length == 0 or (length or 0) > admarks.LONGEST:
                continue
            end = None if length is None else start + length
            if end is None and start + admarks.MOST <= since:
                continue
            spans.append([start, end])
            if duration is None and end is not None:
                estimates.append((start, end))
            elif timed is not None and end is not None:
                timed.add(round(end, 3))
    joined = _joined(spans)
    if timed is not None and estimates:
        for start, end in joined:
            if end is not None and any(a < end and b > start for a, b in estimates):
                timed.discard(round(end, 3))
    return joined


class Talk(captions.Quiet):
    """The silence of the captions, told from the lines a player reads instead of from the pictures."""

    def __init__(self):
        super().__init__()
        self.line, self.asked = "", None
        self.ahead = []         # lines a player has already, of what is not on the screen yet

    def hear(self, at, lines, clock):
        """at: the player's position now. lines: [start, end or None, text], new since the last call."""
        if self.asked and (clock - self.asked > AWAY or not -1 <= at - self.now <= clock - self.asked + MOVED):
            self.__init__()         # what was said there says nothing of here
        self.now, self.asked = at, clock
        lines = sorted(self.ahead + [tuple(line) for line in lines], key=lambda line: line[0])
        self.ahead = [line for line in lines if line[0] > at][:AHEAD]
        for start, end, text in lines:
            if start > at:
                break
            if not text.strip():
                continue
            silence = 0.0 if self.last is None else start - self.last
            if silence > captions.HINTED:
                self.text, self.line = "", ""       # what led to that break leads to no other
            if silence > captions.MOST:
                self.count = 0
            new = text[len(self.line):] if self.line and text.startswith(self.line) else " " + text    # live ones come again as they grow
            self.line, self.text, self.count = text, (self.text + new)[-captions.TEXT_LIMIT:], self.count + len(new)
            self.last = max(self.last or 0.0, max(start, at) if end is None else end)

    def silent(self):
        """The position since which the captions have been silent for so long that it is ads, or None."""
        if self.last is None or self.count < captions.TALK:
            return None
        after = captions.HINTED if captions.HINT.search(" ".join(self.text.upper().split())) else captions.QUIET
        return self.last + after if after < self.now - self.last < captions.MOST else None


class Pictures:
    """Read marks once, on the clock of the outgoing video. A remux can change the source timestamps."""

    def __init__(self, *, segment_seconds=None):
        self.reader = admarks.Marks()
        self.first = self.last = self.frame = self.prior = None
        self.rest = b""
        self.events = collections.deque(maxlen=2000)
        # A finite HLS segment needs every run to place marks on its program date.
        # A continuous TS viewer only needs the most recent buffered clocks.
        self.previous = collections.deque(maxlen=4 if segment_seconds is None else None)
        # A gap cannot exceed the entire segment. Allow sparse video but
        # never count more than ten seconds without pictures as elapsed video.
        self.forward_gap = admarks.NEAR if segment_seconds is None else min(segment_seconds, 10)
        self.failed = False

    def feed(self, chunk):
        # A broken picture must never interrupt the shared stream or a segment download.
        data = self.rest + chunk
        end = len(data) // 188 * 188
        self.rest = data[end:]
        try:
            self._read(data[:end])
        except Exception as exc:
            if not self.failed:
                log.warning("could not read ad marks (%s)", type(exc).__name__)
            self.gap()
            self.rest = data[end:]  # the next chunk still starts partway through this packet
            self.failed = True

    def _read(self, data):
        for i, p, _, at, head, cut in self.reader.pictures(data, outgoing=True):
            if cut is None and len(data) - i < admarks.AHEAD * 188:
                # Revisit this picture once its header is complete. Count its timestamp only once.
                self.rest = data[i:] + self.rest
                break
            key = cut is not None and self.reader.keyframe(p, head, through_slice=True)
            # B pictures can arrive out of order. A keyframe repeating or crossing
            # the latest PTS starts a new clock, even on a short replay.
            step = admarks.elapsed(at, self.last) if self.last is not None else None
            if step is not None and (step > self.forward_gap or step < -1 or (key and step <= 0)):
                self._archive()
            elif self.prior is not None:
                # Reordered pictures can be closer to their decode neighbor than to the highest PTS.
                for spacing in (abs(step), abs(admarks.elapsed(at, self.prior))):
                    if 0 < spacing <= 0.125:
                        self.frame = min(self.frame or spacing, spacing)
            self.prior = at
            if self.last is None or step > 0:
                self.last = at
            # Retain a full break plus the API lookback. The engine uses a shorter window for clock jumps.
            while self.events and admarks.elapsed(at, self.events[0][0]) > admarks.LONGEST + NEAR:
                self.events.popleft()
            if self.first is None:
                self.first = at
            elif admarks.elapsed(at, self.first) > admarks.LONGEST + NEAR:
                # Keep the interval unambiguous even on a day-long MPEG-TS stream.
                self.first = (at - round((admarks.LONGEST + NEAR) * admarks.TICKS)) % admarks.WRAP
            if cut is None:
                continue
            mark = self._mark(head)
            if mark is None and not key:
                continue
            if self.events:
                last, old = self.events[-1]
                gap = admarks.elapsed(at, last)
                if mark is None and old is None:
                    continue
                if mark and old and abs(gap) < 1 and mark[0] == old[0] and (
                        mark[1] is old[1] is None or mark[1] is not None and old[1] is not None
                        and abs(gap + mark[1] - old[1]) < 0.5):
                    continue    # a bridge can mark every frame
            self.events.append((at, mark))

    def _length(self):
        return admarks.elapsed(self.last, self.first) + (self.frame or 0)

    def _archive(self):
        # A player may still be displaying buffered pictures from before a switch.
        if self.first is not None:
            self.previous.append((time.monotonic(), self.first, self.last, tuple(self.events), self._length()))
            self.events = collections.deque(maxlen=2000)
            self.first = self.last = self.frame = self.prior = None

    def gap(self):
        """Resume at a fresh packet boundary without joining marks across missing video."""
        self._archive()
        self.reader = admarks.Marks()
        self.rest = b""

    def parts(self):
        """Each timestamp run in one segment, with its offset from the program date."""
        offset = 0.0
        for _, first, _, events, length in self.previous:
            yield offset, first, events, length
            offset += length
        if self.first is not None:
            yield offset, self.first, self.events, None

    def events_at(self, pts):
        """Prefer the newest clock containing this picture, including when timestamps repeat."""
        def contains(first, last, length):
            # Compare in ticks to exclude the exact end. An unmeasured frame still owns its PTS.
            return pts % admarks.WRAP == last or (pts - first) % admarks.WRAP < round(length * admarks.TICKS)

        if self.previous:
            now = time.monotonic()
            while self.previous and now - self.previous[0][0] > 60:
                self.previous.popleft()
            if self.first is None or not contains(self.first, self.last, self._length()):
                for _, first, last, events, length in reversed(self.previous):
                    if contains(first, last, length):
                        return events, admarks.elapsed(last, pts)
        return self.events, None

    _mark = staticmethod(admarks.read_mark)


class Clear:
    """One timeline per shared stream. Direct HLS segments may arrive out of order or more than once."""

    def __init__(self):
        self.pictures = Pictures()
        self.segments = {}
        self.windows = {}   # seq -> (discontinuity sequence, duration) from the published video
        self.dates = {}
        self.ends = {}
        self.lock = threading.Lock()

    def resume(self, old):
        """Keep scans made before the engine published the identity of the resumed store."""
        with old.lock:
            dates, ends = old.dates.copy(), old.ends.copy()
            windows, segments = old.windows.copy(), old.segments.copy()
        with self.lock:
            self.dates, self.ends, self.windows = dates, ends, windows
            segments.update(self.segments)
            self.segments = dict(list(segments.items())[-120:])

    def window(self, segments, run=0, dated=False):
        """Follow the published segments, including the old reserve still playing after a failover."""
        with self.lock:
            for row in segments:
                if len(row) > 2 and isinstance(row[2], int) and row[2] > 0:
                    run += row[2]
                self.windows[int(row[0])] = (run, row[1])
            if len(self.windows) > 360:
                self.windows = dict(sorted(self.windows.items())[-240:])
        return self.dates_for(segments) if dated else {}

    def _published(self, segments):
        return {int(row[0]): datetime.fromtimestamp(self.dates[int(row[0])], timezone.utc).isoformat(timespec="milliseconds")
                for row in segments if int(row[0]) in self.dates}

    def dates_for(self, segments):
        """Give native HLS players a shared clock even when each starts its item at zero."""
        if not segments:
            return {}
        first, last = int(segments[0][0]), int(segments[-1][0])
        with self.lock:
            before = max((n for n in self.ends if n < first), default=None)
            after = min((n for n in self.dates if n > last), default=None)
            # An older playlist request can finish after a newer one. Work back from
            # their first shared segment before assigning dates to the earlier ones.
            offset = 0.0
            for row in segments:
                seq = int(row[0])
                if seq in self.dates:
                    start = self.dates[seq] - offset
                    break
                offset += row[1]
            else:
                # Reserve space for missing segments at this window's average duration.
                # Bound the estimate since a restarted store can jump in sequence number.
                average = offset / len(segments)
                if before is not None:
                    start = self.ends[before] + min(first - before - 1, 240) * average
                elif after is not None:
                    start = self.dates[after] - offset - min(after - last - 1, 240) * average
                else:
                    start = time.time() - offset

            # Never move a published date. Skip only the missing interval that
            # cannot fit between two known dates. Resume at the next known one.
            limit = self.dates.get(after, float("inf"))
            limits = {}
            for row in reversed(segments):
                seq = int(row[0])
                limits[seq] = limit
                limit = self.dates.get(seq, limit)
            floor = self.ends.get(before, float("-inf"))
            for row in segments:
                seq = int(row[0])
                if seq in self.dates:
                    # Refresh by use, since a new store can have lower sequence numbers.
                    self.dates[seq] = self.dates.pop(seq)
                    start = floor = self.ends.setdefault(seq, self.dates[seq] + row[1])
                elif start < floor - 0.0005 or start + row[1] > limits[seq] + 0.0005:
                    start += row[1]
                else:
                    self.dates[seq] = start
                    start = floor = self.ends[seq] = start + row[1]
            while len(self.dates) > 240:
                oldest = next(iter(self.dates))
                del self.dates[oldest]
                self.ends.pop(oldest, None)
            return self._published(segments)

    def sent(self, seq, data):
        """Scan a cut segment after sending the bytes to its player."""
        def observe(feed):
            if feed:
                feed(data)
            return True

        self.scan(seq, observe)

    def scan(self, seq, send):
        """Supply an observer only for new segments. Publish only complete transfers."""
        with self.lock:
            # A cut or late segment can arrive before its playlist.
            duration = self.windows.get(seq, (None, 10))[1]
            pictures = None if seq in self.segments else Pictures(segment_seconds=duration)
        if send(pictures.feed if pictures else None) and pictures:
            self.segment(seq, pictures)

    def segment(self, seq, pictures):
        parts = list(pictures.parts())
        with self.lock:
            self.segments.pop(seq, None)
            self.segments[seq] = parts
            if len(self.segments) > 120:
                del self.segments[next(iter(self.segments))]

    @staticmethod
    def _near(segments, origin, latest_clock):
        """The marks of the segments on the clock of `origin`: a failover or a Switch brings another, which can overlap it."""
        runs, last, previous = [], None, None
        for _, marks, first, clock, duration, restart in segments:
            if restart or last is None or clock != previous or not 0 < admarks.elapsed(first, last) < 60:   # some are never asked for
                runs.append([])
            runs[-1].append((first, marks, duration))
            last, previous = first, clock
        for run in reversed(runs):
            # The next picture timestamp is more precise than a rounded playlist duration.
            end, _, duration = run[-1]
            if 0 <= admarks.elapsed(origin, run[0][0]) < admarks.elapsed(end, run[0][0]) + duration + 0.05:
                # Never extrapolate a countdown past the last known picture of an older clock.
                current = run is runs[-1] and previous == latest_clock
                room = None if current else admarks.elapsed(end, origin) + duration
                return [marks for _, marks, _ in run], room
        return [], None

    def during(self, at, date=None, pts=False, skip=False, segment=None):
        with self.lock:
            segments = []
            dates = self.dates
            boundary = None
            latest_clock = self.windows[max(self.windows)][0] if pts and self.windows else None
            if segment is None and not pts and date is not None and self.windows:
                # A switch can be published before a single picture of its new clock arrives.
                # Overlapping dates belong to the newest published sequence, independent of refresh order.
                anchor = max((n for n, start in dates.items() if n in self.windows
                              and start <= date < start + self.windows[n][1]), default=None)
                if anchor is None:
                    # A player may extrapolate beyond a rounded EXTINF. Follow the closest
                    # dated run for mute only, never authorize a seek from an inferred clock.
                    anchor = min((n for n in dates if n in self.windows),
                                 key=lambda n: (max(dates[n] - date, date - dates[n] - self.windows[n][1]), -n),
                                 default=None)
                    if anchor is None:
                        return []
                    skip = False
                run = self.windows[anchor][0]
                dates = {n: start for n, start in dates.items() if n in self.windows and self.windows[n][0] == run}
                if any(n > anchor and clock != run for n, (clock, _) in self.windows.items()):
                    last = anchor
                    while last + 1 in self.windows and self.windows[last + 1][0] == run:
                        last += 1
                    boundary = at + (dates[anchor] - date) + sum(self.windows[n][1] for n in range(anchor, last + 1))
            if segment is not None:
                # With separate audio there may be no dates. Anchor at the displayed segment.
                # Include consecutive buffered segments so an early return can shorten a break.
                seq, date = segment
                if not self.segments.get(seq) or seq not in self.windows or not 0 <= date < self.windows[seq][1]:
                    return []
                dates = {seq: 0.0}
                run, duration = self.windows[seq]
                # The playlist can announce a clock reset before the player downloads that segment.
                elapsed = duration - date
                following_seq = seq + 1
                while following_seq in self.windows:
                    next_run, length = self.windows[following_seq]
                    if next_run != run:
                        boundary = at + elapsed
                        break
                    elapsed += length
                    following_seq += 1
                while self.segments.get(seq + 1) and seq + 1 in self.windows:
                    following, length = self.windows[seq + 1]
                    if following != run or len(self.segments[seq]) != 1:
                        skip = False
                        break
                    delta = admarks.elapsed(self.segments[seq + 1][0][1], self.segments[seq][0][1])
                    if delta <= 0 or abs(delta - duration) > 0.25:
                        # A reset can hide an early program return. Keep muting but do not seek.
                        skip = False
                        break
                    dates[seq + 1] = dates[seq] + delta
                    seq, duration = seq + 1, length
            for seq in sorted(self.segments) if segment is None else dates:
                segment_date = dates.get(seq)
                clock, duration = self.windows.get(seq, (None, 60))
                for part, (offset, first, marks, length) in enumerate(self.segments[seq]):
                    start = None if segment_date is None else segment_date + offset
                    seconds = max(0, duration - offset) if length is None else length
                    segments.append((start, marks, first, clock, seconds, part > 0))
        if segments and not pts:
            if date is None:
                return []  # the time of most HLS players is unrelated to MPEG-TS timestamps
            events = [(at + (start - date) + admarks.elapsed(stamp, first), mark)
                      for start, marks, first, *_ in segments if start is not None
                      for stamp, mark in marks]
        else:
            origin = round(at * admarks.TICKS)
            if segments:
                groups, room = self._near(segments, origin, latest_clock)
            else:
                events, room = self.pictures.events_at(origin)
                groups = [events]
            if room is not None:
                boundary = at + room
            events = [(at + admarks.elapsed(stamp, origin), mark) for marks in groups for stamp, mark in marks]
        spans = []
        opened = None
        for when, mark in events:
            if mark is None:
                if opened is not None:
                    opened[1] = min(opened[1], when)
                    opened[3] = False
                    opened = None
                continue
            ident, left = mark
            end = when + (15 if left is None else left)
            if opened is None or when > opened[1] + 1 or when < opened[0]:
                if opened is not None:
                    opened[3] = False
                opened = [when, end, ident.startswith("quiet-"), left is None, left is not None and not ident.startswith("quiet-")]
                spans.append(opened)
            else:
                opened[1], opened[3] = end, left is None
                opened[2] &= ident.startswith("quiet-")
                # A guessed timeout or a silence joined to a source break is never a seek target.
                opened[4] &= left is not None and not ident.startswith("quiet-")
        return [{"start": round(start, 3), "end": None if unknown else round(end, 3), "by": "captions" if quiet else "source",
                 **({"skip": True} if skip and timed and not unknown
                    and (boundary is None or end <= boundary) else {})}
                for start, end, quiet, unknown, timed in spans
                if start < end and start < at + NEAR and end > (at if unknown else at - NEAR)]


def _dash_id(value):
    """Match numeric XML and binary IDs, including zero. Client event IDs can be arbitrary JSON."""
    if type(value) not in (int, str):
        return None
    value = str(value).strip()
    if value.isdecimal():
        return value.lstrip("0") or "0"
    if re.fullmatch("0[xX][0-9a-fA-F]{1,8}", value):
        return str(int(value, 16))
    return value or None


def _dash_splice(data, canceled, stops=None):
    """Decision, duration, cue type and ID. The player already placed the event on its clock."""
    if not isinstance(data, str) or len(data) > 8192:
        return None
    data = data.strip()
    if data.startswith("<"):
        # Media3 can return fragments with namespace declarations left on the MPD.
        # Reject declarations, entities and processing instructions. Match elements
        # and attributes by local name, rejecting ambiguous duplicate attributes.
        if "<!" in data or "<?" in data:
            return None
        # Strip prefixes only on names, never inside quoted attribute values.
        fragment = re.sub(r'''("[^"]*"|'[^']*')|(</?|\s)(?!xmlns:)[\w.-]+:(?=[\w.-]+(?:\s*=|[\s/>]))''',
                          lambda match: match[1] or match[2], data)
        root = ET.fromstring(fragment)
        # A cancellation and the start of another break can share a signal in either order.
        nodes = {}
        for node in root.iter():
            name = node.tag.rsplit("}", 1)[-1]
            if name == "SegmentationDescriptor" and node.get("segmentationEventCancelIndicator", "false") not in ("0", "false"):
                canceled.add(("segment", _dash_id(node.get("segmentationEventId"))))
            elif name == "SpliceInsert" and node.get("spliceEventCancelIndicator", "false") not in ("0", "false"):
                canceled.add(("insert", _dash_id(node.get("spliceEventId"))))
            else:
                nodes[name] = node
        if "Binary" in nodes:
            data = nodes["Binary"].text or ""
        elif "SpliceInsert" in nodes:
            insert = nodes["SpliceInsert"]
            ident = _dash_id(insert.get("spliceEventId"))
            flag = insert.get("outOfNetworkIndicator")
            if flag not in ("true", "false", "0", "1"):
                return None
            length = int(nodes["BreakDuration"].get("duration", "0")) if "BreakDuration" in nodes else 0
            return flag in ("1", "true"), length / admarks.TICKS, "insert", ident
        elif "SegmentationDescriptor" in nodes:
            # As in the binary decoder, an ad can end and the next one start in one signal.
            start = stop = None
            for desc in root.iter():
                if desc.tag.rsplit("}", 1)[-1] != "SegmentationDescriptor":
                    continue
                ident = _dash_id(desc.get("segmentationEventId"))
                if desc.get("segmentationEventCancelIndicator", "false") not in ("0", "false"):
                    continue
                kind = desc.get("segmentationTypeId")
                if kind is None:
                    for child in desc:
                        tag = child.tag.rsplit("}", 1)[-1]
                        if tag == "SegmentationTypeID":
                            kind = child.get("segmentationType")
                        elif tag == "SegmentationUpid":
                            kind = child.get("segmentationTypeId")
                        if kind is not None:
                            break
                    if kind is None:
                        continue
                kind = int(kind, 0)
                if kind in admarks.STARTS and start is None:
                    start = True, int(desc.get("segmentationDuration", "0")) / admarks.TICKS, kind, ident
                if kind - 1 in admarks.STARTS:
                    stop = False, None, kind - 1, ident
                    if stops is not None:
                        stops.add(kind - 1)
            return start or stop
        else:
            return None
    raw = base64.b64decode("".join(data.split()), validate=True)
    if len(raw) < 18 or len(raw) != 3 + ((raw[1] & 15) << 8 | raw[2]) or admarks.aslots._crc(raw):
        return None
    returns = []
    said = admarks.splice(raw, canceled, returns)
    if stops is not None:
        stops.update(stop[4] for stop in returns)
    if said:
        if said[4] == "cancel":
            canceled.add(("insert" if raw[13] == 5 else "segment", said[3]))
            return None
        return said[0], said[2], said[4], said[3]


def dash_breaks(events, at, skip):
    """Only this player's own observations. Never cache a client-supplied cue for another viewer."""
    if not isinstance(events, list) or len(events) > 16:
        return []
    nearby = [event for event in events if isinstance(event, dict) and type(event.get("start")) in (int, float)
              and at - admarks.LONGEST <= event["start"] <= at + NEAR]
    return [{"start": round(start, 3), "end": round(end, 3), "by": "source", **({"skip": True} if skip else {})}
            for start, end in dash_spans(nearby) if end > at - NEAR]


def dash_events(events):
    """Keep only decoded evidence, including standalone cancellations, for replay on the same clock."""
    decoded = []
    for event in events:
        canceled, stops = set(), set()
        try:
            # Media3 unwraps some in-band splice_insert commands before delivering metadata.
            if type(event.get("out")) is bool:
                cue = event["out"], None, "insert", None
            else:
                cue = _dash_splice(event.get("data"), canceled, stops)
        except (ValueError, OverflowError, ET.ParseError, RecursionError):
            continue
        if cue and not cue[0]:
            stops.discard(cue[2])
        if cue or canceled or stops:
            decoded.append({"start": event["start"], "duration": event.get("duration"), "id": event.get("id"),
                            "cue": cue, "canceled": sorted(canceled, key=str)})
            if stops:
                decoded[-1]["stops"] = sorted(stops)
    return decoded


def dash_spans(events, tolerance=1):
    return dash_ranges(dash_events(events), tolerance)


def dash_ranges(events, tolerance):
    """Combine decoded starts, stops and cancellations on one timeline."""
    canceled = {}
    for event in events:
        for family, ident in event["canceled"]:
            canceled.setdefault(family, set()).add(_dash_id(ident))
    starts, stops, seen, limits = {}, {}, {}, {}
    # Clients sort by proximity to the picture. Always resolve repeated IDs in presentation order.
    for event in sorted(events, key=lambda item: item["start"]):
        start, cue = event["start"], event["cue"]
        for kind in event.get("stops", ()):
            stops.setdefault(kind, []).append(start)
        if not cue:
            continue
        family = "insert" if cue[2] == "insert" else "segment"
        ids = canceled.get(family)
        # An anonymous start cannot rule out a cancellation. A named one
        # requires a matching SCTE ID, independent of the envelope's ID.
        cue_id = _dash_id(cue[3])
        if cue[0] and ids and (cue_id is None or cue_id in ids):
            continue
        if not cue[0]:
            stops.setdefault(cue[2], []).append(start)
            continue
        duration = event.get("duration") or cue[1]
        if type(duration) not in (int, float) or not 0 < duration <= admarks.LONGEST:
            continue
        # Different countdowns for the same break must not carry a seek into the program.
        end = start + min(duration, cue[1] or duration)
        if end <= start:
            continue
        ident = cue_id or _dash_id(event.get("id"))
        conflict = cue[1] and abs(duration - cue[1]) > 1
        if ident is not None:
            identity = cue[2], ident
            previous = seen.get(identity)
            announced = start + max(duration, cue[1] or duration)
            # Track the full chain of overlapping announcements separately from the safe return.
            if previous and start < previous[1]:
                start = previous[0]
                seen[identity] = start, max(previous[1], announced)
            elif not conflict:
                seen[identity] = start, announced
        key = (start, cue[2])
        if conflict:
            # A contradictory update can shorten an existing break but cannot establish one.
            limits[key] = min(end, limits.get(key, end))
            continue
        starts[key] = min(end, starts.get(key, end))
    # A single spot ending inside a placement opportunity does not close the whole opportunity.
    spans = []
    for (start, kind), end in starts.items():
        returns = stops.get(kind, ())  # already in presentation order
        i = bisect.bisect_right(returns, start)
        if i < len(returns):
            end = min(end, returns[i])
        spans.append((start, min(end, limits.get((start, kind), end))))
    return [(start, end) for start, end in _joined(spans, tolerance) if end - start <= admarks.LONGEST]


def dash_cues(body):
    return bool(re.search(rb"""<(?:[\w.-]+:)?(?:InbandEventStream|EventStream)\b[^>]*\bschemeIdUri\s*=\s*['"]urn:scte:scte35:""", body, re.I))


class Ads:
    def __init__(self, history=None):
        self.history = history
        self._lock = threading.Lock()
        self._sources = {}      # drmrelay.Relay.viewer() -> what its player was sent to, below
        self._plays = {}        # (viewer, the app's id of the play) -> [last asked, Talk]

    def sent(self, viewer, uid, provider, url, proxies=None, feed=None, direct_dash=False):
        """The viewer's player was sent to this manifest (bytes: DASH, which coax passes on). A device plays one channel at
        a time."""
        now = time.monotonic()
        known = bool(feed and self.history and self.history.known(feed))
        if isinstance(url, bytes) and dash_cues(url):
            known = True
            if self.history:
                self.history.note(feed, "dash-scte35")
        with self._lock:
            self._sources = {k: s for k, s in self._sources.items() if s["at"] + SOURCE_FOR > now}
            self._sources.pop(viewer, None)
            if not isinstance(url, str):
                # DASH event clocks are not interchangeable with HLS. Retain only the presence of SCTE cues.
                if isinstance(url, bytes):
                    self._sources[viewer] = {"at": now, "uid": uid, "dash": True, "marked": known}
                return
            self._sources[viewer] = {"at": now, "uid": uid, "provider": provider, "url": url, "proxies": proxies, "media": None,
                                     "direct_dash": direct_dash, "feed": feed, "marks": admarks.Marks(), "read": 0.0, "spans": [], "timed": set(), "lock": threading.Lock(),
                                     "cookies": requests.cookies.RequestsCookieJar(), "failed": False, "marked": known}

    def _announced(self, source):
        """[[start, end or None]], as times of day."""
        with source["lock"]:
            if time.monotonic() - source["read"] < EVERY - 1:
                return source["spans"]
            end = time.monotonic() + DEADLINE
            try:
                for _ in range(2):      # the master playlist, once, and a version of it
                    _code, body, at, _part = renditions.read(source["provider"], source["media"] or source["url"], source["url"], MOST,
                                                             proxies=source["proxies"], cookies=source["cookies"], seconds=max(end - time.monotonic(), 0.5))
                    text = body.decode("utf-8-sig", "replace")
                    lines = [line.strip() for line in text.splitlines()]
                    version = next((after for tag, after in zip(lines, lines[1:]) if tag.startswith("#EXT-X-STREAM-INF:")), None)
                    if not version:
                        break
                    source["media"] = urljoin(at, version)
                if "<MPD" in text[:4096]:
                    # Peacock's DASH and HLS cues differed by 12 s (Dec 28, 2026).
                    # Only the DASH player can put those events on the displayed picture's clock.
                    if dash_cues(body):
                        source["marked"] = True
                        if self.history:
                            self.history.note(source["feed"], "dash-scte35")
                    source.update(dash=True, failed=False)
                    return []
                if not text.lstrip().startswith("#EXTM3U"):
                    raise ValueError("no playlist")
                # A gap in playlist coverage can truncate an open break. Only a source countdown
                # that agrees with the final end is suitable for a seek.
                timed = source["timed"].copy()
                source["spans"] = of_hls(source["marks"], text, retain_cues=True, timed=timed)
                source["failed"] = False
                source["timed"] = timed.intersection(round(stop, 3) for _, stop in source["spans"] if stop is not None)
                if self.history:
                    for kind in source["marks"].seen:
                        self.history.note(source["feed"], kind)
                # A cue may scroll out of the playlist before another viewer arrives.
                source["marked"] |= bool(source["marks"].seen or source["spans"] or any(source["marks"].of.values())
                                         or any(r[2] for r in source["marks"].ranges.values())
                                         or "#EXT-X-CUE-IN" in text or "#EXT-X-CUE-OUT" in text
                                         or "SCTE35-OUT=" in text or "SCTE35-IN=" in text)
            except (renditions.RenditionError, ValueError) as exc:
                if not source["failed"]:
                    log.info("could not look for ads in a protected stream's playlist: %s",
                             exc if isinstance(exc, renditions.RenditionError) else "it cannot be read")
                else:
                    source["spans"] = [s for s in source["spans"] if s[1] is not None]      # nobody would see it end
                    source["marks"] = admarks.Marks()       # the next address can count its segments from elsewhere
                source["media"] = None      # that address can have run out
                source["failed"] = True
            source["read"] = time.monotonic()
            return source["spans"]

    def during(self, viewer, uid, batch, date, skip=False, dash=None):
        """[{"start", "end" (None: not known), "by"}] of the ads near what the player shows, on its own clock. batch: of
        captionlog.read. date: the time of day of the picture on the screen, or None."""
        now, at = time.monotonic(), batch["at"]
        with self._lock:
            self._plays = {k: p for k, p in self._plays.items() if p[0] + KEEP > now}
            play = self._plays.setdefault((viewer, batch["play"]), [now, Talk()])
            play[0], talk = now, play[1]
            source = self._sources.get(viewer)
        out = []
        if dash is not None and batch["stream"] == "widevine":
            out = dash_breaks(dash, at, skip)
            if out and source and source["uid"] == uid and source.get("direct_dash") and self.history:
                self.history.note(source["feed"], "player-dash-scte35")
        elif date is not None and source and source["uid"] == uid and not source.get("dash"):
            out = [{"start": round(at + start - date, 3), "end": None if end is None else round(at + end - date, 3), "by": "source",
                    **({"skip": True} if skip and source["marked"] and not source["failed"] and end is not None
                       and round(end, 3) in source["timed"] and 0 < end - start <= admarks.LONGEST else {})}
                   for start, end in self._announced(source) if start < date + NEAR and (date < start + admarks.MOST if end is None     # else the playlist stands still
                                             else end > date - NEAR)]
        with self._lock:
            talk.hear(at, batch["lines"], now)
            if any(ad["start"] <= at and (ad["end"] is None or at < ad["end"]) for ad in out):
                talk.announced()        # the source's word goes before what the captions suggest
            since = talk.silent()
        if since is not None:
            out.append({"start": round(since, 3), "end": None, "by": "captions"})
        return out
