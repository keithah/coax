"""Breaks for POST /client/v1/ads. Clear streams share the timeline read from the outgoing pictures.
Protected video goes directly to the player, so no picture of it can be marked (app/engine/admarks.py).

The playlist of such a stream is not encrypted, and most sources announce their ads in it: coax reads the one the player
was sent to and answers with the ads on the player's own clock. The player says what time of day it is showing, since the
two share no other clock. Where nothing is announced, the captions the player reads tell, by their silence
(app/engine/captions.py). Nothing here is written down.
"""
import collections
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urljoin
from xml.etree import ElementTree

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


def _joined(spans):
    """Ads that follow at once are one break."""
    out = []
    for start, end in sorted(spans, key=lambda s: s[0]):
        if out and (out[-1][1] is None or start <= out[-1][1] + 1):
            out[-1][1] = None if end is None or out[-1][1] is None else max(end, out[-1][1])
        else:
            out.append([start, end])
    return out


def _playlist_cues(lines, skip_return=False, programs=None):
    """An undated or unmatched cue can be the only remaining evidence of a marked channel."""
    returns, non_ads = set(), set()
    # A binary OUT may end with a plain IN. When both OUTs are present,
    # the binary return leaves the plain OUT waiting for its own IN.
    program = skip_return
    for line in lines:
        if not line.startswith("#"):
            continue
        tag, _, value = line.partition(":")
        if tag == "#EXT-X-CUE-OUT":
            length = admarks.cue_duration(value)
            if length is None or 0 < length <= admarks.LONGEST:
                return True
            # Ignore only the matching return. A stray IN still signals ads.
            program = admarks.program_out(program, "plain")
            continue
        if tag == "#EXT-X-CUE-IN" and program:
            program = False
            continue
        if tag == "#EXT-X-CUE-OUT-CONT":
            elapsed, length = admarks.cue_progress(value)
            if program and (length is None or length <= (elapsed or 0)):
                continue
            if length is None or 0 < length <= admarks.LONGEST:
                return True
            program = program or "plain"
            continue
        if tag == "#EXT-X-CUE-IN":
            return True
        if tag == "#EXT-X-DATERANGE":
            attrs = dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', value))
            ident = attrs.get("ID")
            if "SCTE35-OUT" in attrs:
                length = admarks._number(attrs.get("DURATION"))
                if length is None and "END-DATE" in attrs and "START-DATE" in attrs:
                    try:
                        length = admarks._date(attrs["END-DATE"]) - admarks._date(attrs["START-DATE"])
                    except ValueError:
                        pass
                if length is None:
                    length = admarks._number(attrs.get("PLANNED-DURATION"))
                if (length is None or 0 < length <= admarks.LONGEST) and admarks._is_ad(attrs["SCTE35-OUT"]):
                    return True
                if ident:
                    non_ads.add(ident)
            if "SCTE35-IN" in attrs:
                returns.add(ident)
        elif (cue := admarks.binary_cue(tag, value)) and cue[4] != "cancel":
            out, _, length, ident, kind = cue
            # Splice inserts and segmentation descriptors have separate ID spaces.
            if not out:
                if program == "plain":
                    non_ads.add((kind, ident))
                program = admarks.after_binary_in(program)
                returns.add((kind, ident))
            elif length is None or 0 < length <= admarks.LONGEST:
                return True
            else:
                program = admarks.program_out(program, "binary")
                if ident is not None:
                    non_ads.add((kind, ident))
    if programs is not None:
        # The OUT can scroll away before the IN appears. Remember only recent
        # program IDs for this playlist, even when it has no segment dates.
        programs.update(dict.fromkeys(non_ads))
        while len(programs) > 256:
            del programs[next(iter(programs))]
        non_ads.update(programs)
    return bool(returns - non_ads)


class _ManifestTree(ElementTree.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("unexpected document type")


def _dash_cues(body):
    """Read the same XML encodings and namespaces as the relay. None means invalid."""
    try:
        root = ElementTree.fromstring(body, parser=ElementTree.XMLParser(target=_ManifestTree()))
    except (ElementTree.ParseError, LookupError, ValueError):
        return None
    if root.tag.rsplit("}", 1)[-1] != "MPD":
        return None
    # A namespace alone can be on every channel, including channels without ads.
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1].lower()
        if tag in ("signal", "spliceinfosection"):
            return True
        if tag in ("eventstream", "inbandeventstream") and any(
                key.rsplit("}", 1)[-1].lower() == "schemeiduri" and "scte" in value.lower()
                for key, value in element.items()):
            return True
    return False


def of_hls(marks, text, before=()):
    """[[start, end or None]] of the ads in a media playlist, as times of day. marks: of the readings before, and before:
    what they gave. What has left the playlist stays for NEAR: a paused player still shows it."""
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
    marks.playlist(lines, segs)
    since = next((date for date in dates[:1] if date is not None), None)
    spans = [] if since is None else [[start, since if end is None else min(end, since)] for start, end in before
                                      if start < since and (end is None or end > since - NEAR)]
    for seg, date in zip(segs, dates):
        for start, left, *_ in marks.of.get(seg["n"], ()) if date is not None else ():
            end = seg["d"] if left is None else min(left, seg["d"])
            if end > max(start, 0.0):
                spans.append([date + max(start, 0.0), date + end])
                if seg is segs[-1] and (left is None or left > end):    # it goes on past what is listed
                    spans[-1][1] = None if left is None else date + left
    return _joined(spans)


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
            self.line, self.text, self.count = text, (self.text + new)[-200:], self.count + len(new)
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
        """Return whether this scan found a source announcement, even on an older clock."""
        self._announced = False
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
        return self._announced

    def _read(self, data):
        for i, p, _, at, head, cut in self.reader.pictures(data, outgoing=True):
            mark = self._mark(head)
            if mark and not mark[0].startswith("quiet-"):
                self._announced = True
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
                        return events
        return self.events

    @staticmethod
    def _mark(head):
        pos = head.find(admarks.UUID)
        if pos < 3 or head[pos - 2] != 5 or pos + head[pos - 1] > len(head):
            return None
        try:
            item = json.loads(head[pos + 16:pos + head[pos - 1]])
            if isinstance(item, dict) and isinstance(item.get("ad"), str):
                left = item.get("left")
                if "left" not in item or type(left) in (float, int) and 0 <= left <= admarks.LONGEST:
                    return item["ad"], left
        except (ValueError, RecursionError):
            pass
        return None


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
    def _near(segments, origin):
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
                return [marks for _, marks, _ in run]
        return []

    def during(self, at, date=None, pts=False):
        with self.lock:
            segments = []
            for seq in sorted(self.segments):
                segment_date = self.dates.get(seq)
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
            events = [(at + admarks.elapsed(stamp, origin), mark)
                      for marks in (self._near(segments, origin) if segments else [self.pictures.events_at(origin)]) for stamp, mark in marks]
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
                opened = [when, end, ident.startswith("quiet-"), left is None]
                spans.append(opened)
            else:
                opened[1], opened[3] = end, left is None
                opened[2] &= ident.startswith("quiet-")
        return [{"start": round(start, 3), "end": None if unknown else round(end, 3), "by": "captions" if quiet else "source"}
                for start, end, quiet, unknown in spans
                if start < end and start < at + NEAR and end > (at if unknown else at - NEAR)]


class Ads:
    def __init__(self):
        self._lock = threading.Lock()
        self._sources = {}      # drmrelay.Relay.viewer() -> what its player was sent to, below
        self._plays = {}        # (viewer, the app's id of the play) -> [last asked, Talk]

    def sent(self, viewer, uid, provider, url, proxies=None, play=None, *, refresh=False, current=None):
        """The viewer's player was sent to this manifest (bytes: DASH, which coax passes on). A device plays one channel at
        a time."""
        # Parse outside the lock. An unreadable refresh cannot authorize a switch.
        marked = isinstance(url, bytes) and _dash_cues(url) is not False
        now = time.monotonic()
        with self._lock:
            # A restart can publish between Relay.note and sent. Check under
            # the ads lock, in the same ads -> relay order as prepare_handoff.
            if current is not None and current(viewer) is not play:
                return
            # A delayed license can mutate the relay row. Keep the feed as it
            # was when the manifest was sent, including for WARP plays.
            feed = play.get("source") if isinstance(play, dict) else play
            # A continuing play can refresh its own evidence while other devices expire.
            self._sources = {k: s for k, s in self._sources.items()
                             if s["at"] + SOURCE_FOR > now or (refresh and k == viewer and s["play"] is play)}
            if refresh:
                previous = self._sources.get(viewer)
                if previous and previous["play"] is play:
                    if previous["uid"] != uid or previous["feed"] != feed:
                        return
                    if isinstance(url, str) and previous.get("url") == url:
                        previous["at"] = now
                        return
                elif current is None:
                    # Only a verified current play can restore missing ad state
                    # when a license renewed the hold before the first MPD.
                    return
            else:
                previous = self._sources.pop(viewer, None)
            # A refreshed manifest may have slid past the only cue we saw. Carry
            # that evidence, never the previous manifest's spans or clock.
            same_feed = previous and previous["uid"] == uid and previous["feed"] == feed
            if same_feed and previous["play"] is play:
                # Old redirects can still be reading when the next manifest arrives.
                evidence = previous["evidence"]
            else:
                evidence = {"marked": bool(same_feed and previous["evidence"]["marked"]), "pending": 0}
            source = {"at": now, "uid": uid, "play": play, "feed": feed, "evidence": evidence}
            if not isinstance(url, str):
                # DASH event clocks are not interchangeable with HLS. Retain only the presence of SCTE cues.
                if isinstance(url, bytes):
                    if marked:
                        evidence["marked"] = True
                    # Only relayed MPDs have no address. A redirect can also be DASH.
                    if refresh and same_feed and previous["play"] is play and "url" not in previous:
                        previous["at"] = now
                        return
                    self._sources[viewer] = {**source, "dash": True}
                return
            self._sources[viewer] = {**source, "provider": provider, "url": url,
                                     "proxies": proxies, "media": None,
                                     "marks": admarks.Marks(), "programs": {}, "read": 0.0, "spans": [], "lock": threading.Lock(),
                                     "cookies": requests.cookies.RequestsCookieJar(), "failed": False}

    def _announced(self, viewer, source):
        """[[start, end or None]], as times of day."""
        with source["lock"]:
            with self._lock:
                if self._sources.get(viewer) is not source:
                    return []
                if time.monotonic() - source["read"] < EVERY - 1:
                    return source["spans"]
                # Only downloads can add evidence. A reader waiting for this
                # same playlist will normally just take the cached result.
                source["evidence"]["pending"] += 1
            try:
                return self._read_playlist(source)
            finally:
                with self._lock:
                    source["evidence"]["pending"] -= 1

    def _read_playlist(self, source):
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
            if not text.lstrip().startswith("#EXTM3U"):
                marked = _dash_cues(body)
                if marked is None:
                    raise ValueError("no playlist")
                # shortcut: no DASH. Its cues were 12 s off the same channel's HLS (Peacock, Dec 28, 2026); see why first.
                if marked:
                    source["evidence"]["marked"] = True
                source.update(dash=True, read=time.monotonic(), spans=[], failed=False)
                return []
            source["spans"], source["failed"] = of_hls(source["marks"], text, source["spans"]), False
            # A cue may scroll out of the playlist before another viewer arrives.
            if (source["spans"] or any(source["marks"].of.values())
                    or any(r[2] and r[1] != 0 and (r[1] or 0) <= admarks.LONGEST
                           for r in source["marks"].ranges.values())
                    or _playlist_cues(lines, source["marks"].starts_in_program, source["programs"])):
                source["evidence"]["marked"] = True
        except (renditions.RenditionError, ValueError) as exc:
            if not source["failed"]:
                log.info("could not look for ads in a protected stream's playlist: %s",
                         exc if isinstance(exc, renditions.RenditionError) else "it cannot be read")
            else:
                source["spans"] = [s for s in source["spans"] if s[1] is not None]      # nobody would see it end
                source["programs"].clear()
                source["marks"] = admarks.Marks()       # the next address can count its segments from elsewhere
            source["media"] = None      # that address can have run out
            source["failed"] = True
        source["read"] = time.monotonic()
        return source["spans"]

    def retry_left(self, viewer, uid, play, date, left):
        """Polling advice only. A missed check cannot extend the last dated break or approve a tune."""
        with self._lock:
            source = self._sources.get(viewer)
            if (date is None or not source or source["uid"] != uid or source["play"] is not play
                    or source["feed"] != play["source"] or source.get("dash")):
                return 0
            evidence = source["evidence"]
            now = time.monotonic()
            if left is not None:
                evidence["retry"] = (date, date + left, now + left)
                return left
            if "retry" not in evidence:
                return 0
            previous, end, deadline = evidence["retry"]
            if date <= previous:
                return 0
            if not (source["failed"] or evidence["pending"] or not source["read"]):
                # A successful read can shorten the break or show a return to program.
                end = min(end, max((stop for start, stop in source["spans"]
                                    if start <= date and stop is not None and date < stop), default=date))
            evidence["retry"] = (date, end, deadline)
            return min(end - date, deadline - now)

    def handoff(self, viewer, uid, date):
        """(may switch, seconds left). No countdown without a dated source break. Never use caption guesses."""
        with self._lock:
            source = self._sources.get(viewer)
        if not source or source["uid"] != uid:
            return False, None
        asked = time.monotonic()
        # A redirected MPD can acquire cues after the first read. Relayed MPDs are checked on receipt.
        read = "url" in source and not (source.get("dash") and source["evidence"]["marked"])
        spans = self._announced(viewer, source) if read else []
        with self._lock:
            if self._sources.get(viewer) is not source or source["evidence"]["pending"]:
                return False, None
        if source.get("failed"):
            return False, None
        if not source["evidence"]["marked"]:
            return True, None
        if date is not None and not source.get("dash"):
            now = date + (time.monotonic() - asked)
            for start, end in spans:
                if start <= date and end is not None and end - now >= 6:
                    return True, end - now
        return False, None

    def prepare_handoff(self, viewer, uid, date, play=None):
        """Keep the direct playlist decision valid through the final relay switch."""
        with self._lock:
            source = self._sources.get(viewer)
        # A new play can have claimed its place before its manifest arrives.
        if play is not None and (not source or source["play"] is not play or source["feed"] != play.get("source")):
            return False, None, None
        asked = time.monotonic()
        allowed, left = self.handoff(viewer, uid, date)
        if not allowed or not source:
            return False, None, None
        approved = time.monotonic()

        def consume(switch):
            # The hub lock is held. Never wait for a playlist download. Keep both
            # HLS and DASH updates out between checking the cache and releasing direct.
            lock = source.get("lock")
            if lock and not lock.acquire(blocking=False):
                return False
            try:
                with self._lock:
                    if self._sources.get(viewer) is not source or source["evidence"]["pending"] or source.get("failed"):
                        return False
                    if left is None:
                        return not source["evidence"]["marked"] and switch()
                    if source.get("dash"):
                        return False
                    now = date + (time.monotonic() - asked)
                    # The original countdown was sampled between asked and approved.
                    return any(start <= date and end is not None and end - now >= 6
                               and left <= end - date <= left + (approved - asked) + 1e-6
                               for start, end in source["spans"]) and switch()
            finally:
                if lock:
                    lock.release()

        return True, left, consume

    def during(self, viewer, uid, batch, date):
        """[{"start", "end" (None: not known), "by"}] of the ads near what the player shows, on its own clock. batch: of
        captionlog.read. date: the time of day of the picture on the screen, or None."""
        now, at = time.monotonic(), batch["at"]
        with self._lock:
            self._plays = {k: p for k, p in self._plays.items() if p[0] + KEEP > now}
            play = self._plays.setdefault((viewer, batch["play"]), [now, Talk()])
            play[0], talk = now, play[1]
            source = self._sources.get(viewer)
        out = []
        if date is not None and source and source["uid"] == uid and not source.get("dash"):
            out = [{"start": round(at + start - date, 3), "end": None if end is None else round(at + end - date, 3), "by": "source"}
                   for start, end in self._announced(viewer, source) if start < date + NEAR and (date < start + admarks.MOST if end is None     # else the playlist stands still
                                             else end > date - NEAR)]
        with self._lock:
            talk.hear(at, batch["lines"], now)
            if any(ad["start"] <= at and (ad["end"] is None or at < ad["end"]) for ad in out):
                talk.announced()        # the source's word goes before what the captions suggest
            since = talk.silent()
        if since is not None:
            out.append({"start": round(since, 3), "end": None, "by": "captions"})
        return out
