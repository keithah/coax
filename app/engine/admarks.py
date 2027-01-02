"""Finds the ads a channel announces, else those its captions are silent in (captions.py), and marks
their pictures so that a player can mute them or leave.

Announced are ads in the HLS playlist (EXT-X-CUE-OUT and its kin, EXT-X-DATERANGE with SCTE35-OUT) and in the SCTE 35
track of MPEG-TS. The mark is an H.264 SEI message (user data unregistered) with the UUID below and {"ad": id, "left":
seconds to the end of the ads, absent while that is not known} on every keyframe in an ad; one without it is in no ad that
anybody knows of. The DRM bridge writes the same one: it is a contract with the players.
A mark sits on its picture, so no clock is needed, and players that do not know it ignore it. A transcode loses it.
"""
import base64
import json
import re
from datetime import datetime

import aslots
import captions

UUID = bytes.fromhex("d2c1a7e65b3f4c8e9a71c63d85f4b92e")
MOST = 360.0        # seconds an ad without a stated end lasts at most: its end may never be announced
LONGEST = 1800.0    # what says it goes on for longer is a program, not a break
NEAR = 120.0        # an ad is announced seconds ahead: a cue further off is on another clock than the video
MARK = 16 * 188     # bytes a mark adds
TICKS, WRAP = 90000, 1 << 33
# SCTE 35 segmentation types that start a break or an ad: break, provider and distributor ad, placement opportunity, ad
# block. Each one's end is the next number. Programs and overlays are not among them: the show goes on under those.
STARTS = (0x22, 0x30, 0x32, 0x34, 0x36, 0x44, 0x46)
KEY = re.compile(rb"\x00\x00\x01[\x05\x25\x45\x65\x07\x27\x47\x67]")      # an IDR slice or the parameters before one
SLICE = re.compile(rb"\x00?\x00\x00\x01[\x01\x02\x05\x21\x22\x25\x41\x42\x45\x61\x62\x65]")
AHEAD = 64          # packets that a picture's parameters and messages take at most


def elapsed(a, b):
    """Seconds from b to a, two 33-bit clock readings."""
    return ((a - b + WRAP // 2) % WRAP - WRAP // 2) / TICKS


def splice(s):
    """What a SCTE 35 section says of ads: (starts, clock reading or None for now, seconds or None, id, kind), or None."""
    try:
        if s[0] != 0xFC or s[4] & 0x80:       # another table, or encrypted
            return None
        adjust = (s[4] & 1) << 32 | int.from_bytes(s[5:9], "big")

        def time(p):
            if not s[p] & 0x80:
                return None, p + 1
            return (((s[p] & 1) << 32 | int.from_bytes(s[p + 1:p + 5], "big")) + adjust) % WRAP, p + 5
        if s[13] == 5:                        # splice_insert
            if s[18] & 0x80:                  # cancelled
                return False, None, None, str(int.from_bytes(s[14:18], "big")), "cancel"
            flags, p, at = s[19], 20, None
            if not flags & 0x40:              # by component: from now on, near enough
                if not flags & 0x10:
                    return None
                p += 1 + s[20]
            elif not flags & 0x10:
                at, p = time(p)
            length = ((s[p] & 1) << 32 | int.from_bytes(s[p + 1:p + 5], "big")) / TICKS if flags & 0x20 else None
            return bool(flags & 0x80), at, length or None, str(int.from_bytes(s[14:18], "big")), "insert"
        if s[13] != 6:                        # time_signal: its descriptors say what it is
            return None
        at, p = time(14)
        end = p + 2 + int.from_bytes(s[p:p + 2], "big")
        p, found = p + 2, None
        while p < end:
            tag, d = s[p], s[p + 2:p + 2 + s[p + 1]]
            p += 2 + s[p + 1]
            if tag != 2 or d[:4] != b"CUEI":
                continue
            if d[8] & 0x80:
                found = found or (False, None, None, str(int.from_bytes(d[4:8], "big")), "cancel")
                continue
            q, length = 10 if d[9] & 0x80 else 11 + 6 * d[10], None
            if d[9] & 0x40:
                length, q = int.from_bytes(d[q:q + 5], "big") / TICKS, q + 5
            kind, ident = d[q + 2 + d[q + 1]], str(int.from_bytes(d[4:8], "big"))
            if kind in STARTS:                # one message can end an ad and start the next: the start counts
                return True, at, length or None, ident, kind
            if kind - 1 in STARTS:
                found = False, at, None, ident, kind - 1
        return found
    except IndexError:
        return None


def _date(text):
    return datetime.fromisoformat(text.strip().strip('"').replace("Z", "+00:00")).timestamp()


def _until(end, ads):
    """The end of the last ad that follows at once, so that a break of several ads is one. ads: (start, end) of each."""
    for start, stop in sorted(ads):
        if start <= end + 1 and stop > end:
            end = stop
    return end


def _number(text):
    """Seconds, also as 00:01:30, or None."""
    try:
        total = 0.0
        for part in text.split(":"):
            total = total * 60 + float(part)
        return max(total, 0.0)
    except (AttributeError, ValueError):
        return None


def binary_cue(name, value):
    """A binary SCTE-35 playlist tag, including a return without a matching start."""
    if name not in ("#EXT-OATCLS-SCTE35", "#EXT-X-SCTE35", "#EXT-X-SPLICEPOINT-SCTE35"):
        return None
    cue = re.search(r'CUE="([^"]+)"', value)
    try:
        return splice(base64.b64decode(cue[1] if cue else value.split(",")[0]))
    except ValueError:
        return None


def program_out(program, kind):
    """Either kind of return closes a single OUT. Two OUT formats have separate returns."""
    if program == "awaiting_plain_in":
        program = "plain"
    return "both" if program and program != kind else kind


def after_binary_in(program):
    """Once the binary OUT has returned, only a plain IN can close its companion."""
    return "awaiting_plain_in" if program in ("both", "awaiting_plain_in") else False


def cue_progress(value):
    """Elapsed and total seconds for either form of CUE-OUT-CONT."""
    so_far, whole = re.search(r"(?i)elapsedtime=([\d.]+)", value), re.search(r"(?i)(?<!\w)duration=([\d.]+)", value)
    short = re.match(r"([\d.]+)/([\d.]+)", value)
    so_far, whole = (short[1], short[2]) if short else (so_far and so_far[1], whole and whole[1])
    # Zero on a continuation means the total is still unknown.
    return _number(so_far), _number(whole) or None


def cue_duration(value):
    """Seconds, None for an open cue, zero for an explicit non-break."""
    found = re.match(r"(?i)\s*(?:.*?duration=)?\"?([\d.:]+)", value)
    return (_number(found[1]) or 0.0) if found else None


def _is_ad(text):
    """Whether the SCTE35-OUT of a date range can be an ad's: not when it is a whole message that says something else."""
    try:
        s = bytes.fromhex(text.strip('"')[2:])
    except ValueError:
        return True
    if len(s) < 15 or len(s) != 3 + ((s[1] & 15) << 8 | s[2]):
        return True
    said = splice(s)
    return bool(said and said[0])


def _is_replaced(a, r):
    """Whether a date range is Apple's announcement of ads in place of this part of the program (Disney's and ESPN's channels
    say it so), not of something before, after or between it."""
    if "X-RESUME-OFFSET" in a:      # a later tag of the same range can leave it out
        r[5] = _number(a["X-RESUME-OFFSET"])
    return a.get("CLASS") == '"com.apple.hls.interstitial"' and not re.search("PRE|POST", a.get("CUE", "")) and r[5] != 0


class Marks:
    """The ads of one stream. playlist() for each HLS playlist read, put() for each piece of video, in their order."""

    def __init__(self, kept=None):
        self.of = {}            # segment number: its ads as (seconds after its start, seconds to the ad's end or None, id)
        self.last = None        # the newest segment number read
        self.open = None        # the ad cue tags opened: [id, seconds left or None, seconds so far]
        self.program = False    # outstanding non-ad announcements and returns
        self.starts_in_program = False
        self.in_program = {}  # segments entered in that state, for overlapping playlist reads
        self.lost = False       # that ad went on for MOST: its end was missed
        self.ads = []           # of the SCTE 35 track: [start, end or None, id, kind], clock readings
        self.pmt = self.video = self.cues = None      # PIDs
        self.video_run = 0  # outgoing scan, including breaks after the last picture
        self.parts = {}
        self.now = None
        self.has_ad_range = False
        self.ranges = {}        # date range id: [start, seconds or None, whether it is an ad's, class, whether the next of it ends it,
                                # seconds after its start at which the program goes on, or None]
        self.waiting = None     # a cue for now, before any video said when that is
        self.cuts = {}          # segment number: where in it marks were put, as it came
        self.silent, self.again = False, False      # again: a restarted engine can be sent up to its whole reserve again
        self.quiet, self.read = captions.Quiet(), None      # ads by the silence of the captions; the clock at the last picture read
        if kept:
            try:
                of, last, cue, ranges, ads, pids, self.lost, quiet, self.read, *extra = kept
                self.program = extra[0] if extra else False
                self.quiet, self.again = captions.Quiet(quiet), True
                of = {int(n): [(*a,) for a in all_] for n, all_ in of.items()}
                (self.pmt, self.video, self.cues), self.of, self.last, self.open, self.ranges, self.ads = pids, of, last, cue, {i: [*r, None][:7] for i, r in ranges.items()}, list(ads)
            except (TypeError, ValueError, AttributeError):
                pass            # another version's

    def keep(self):
        """What a restarted engine goes on with: what opened a break may have left the playlist by then."""
        return [dict(self.of), self.last, self.open, dict(self.ranges), list(self.ads), [self.pmt, self.video, self.cues], self.lost, self.quiet.keep(), self.read, self.program]

    def plain(self, n, at):
        """The place in segment n as it came, of a place in it with its marks. Inside a mark: where the mark begins."""
        for k, cut in enumerate(self.cuts.get(n, ())):
            if at <= cut + k * MARK:
                return at - k * MARK
            if at < cut + (k + 1) * MARK + 188:
                return cut
        return at - len(self.cuts.get(n, ())) * MARK

    def marked(self, n, at):
        """The other way round."""
        return at + sum(cut < at for cut in self.cuts.get(n, ())) * MARK

    def anew(self):
        """The provider numbers its segments anew. The one that is being sent keeps its place, and a silence goes on."""
        cuts, quiet, read = self.cuts, self.quiet, self.read
        self.__init__()
        self.cuts, self.quiet, self.read = cuts, quiet, read

    # --- the playlist ---

    def playlist(self, lines, segs):
        """lines: the playlist. segs: its segments (dicts with n and d), in its order."""
        if self.last is not None and segs and segs[-1]["n"] < self.last - 50:
            self.anew()
        if self.last is not None and segs and segs[0]["n"] > self.last + 1:
            # A return or a new break may have fallen in the gap.
            self.open, self.program, self.lost = None, False, False
        tags, date, ranges, at = [], None, self.ranges, iter(segs)
        rows, over = [], []         # over: ranges that a tag ended here without saying when
        for x in lines:
            if x.startswith("#EXT-X-DATERANGE:"):
                a = dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', x[17:]))
                try:
                    r = ranges.get(a.get("ID", ""))
                    start = r[0] if r and "START-DATE" not in a else _date(a["START-DATE"])
                    if not r or r[0] != start:
                        r = ranges[a.get("ID", "")] = [start, None, False, a.get("CLASS"), a.get("END-ON-NEXT") == "YES", None, None]
                    r[2] = r[2] or "SCTE35-OUT" in a and _is_ad(a["SCTE35-OUT"]) or _is_replaced(a, r)
                    said = (_number(a.get("DURATION")), max(_date(a["END-DATE"]) - start, 0.0) if "END-DATE" in a else None,
                            r[6], _number(a.get("PLANNED-DURATION")), r[1], r[5] or None)
                    r[1] = next((x for x in said if x is not None), None)
                    if said[:3] == (None, None, None) and "SCTE35-IN" in a:
                        over.append(r)
                except (KeyError, ValueError):
                    pass
            elif x.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
                try:
                    date = _date(x[25:])
                except ValueError:
                    pass
            elif x.startswith("#"):
                tags.append(x)
            elif x:
                q = next(at, None)
                if q is None:
                    break
                for r in over if rows and date is not None else ():     # at the top a tag can be far from where the ads end
                    if date > r[0]:
                        r[1] = r[6] = date - r[0]
                rows.append((q, tags, date))
                over = []
                tags, date = [], None if date is None else date + q["d"]
        for q in ranges.values():
            if q[4]:
                q[1] = min((x[0] - q[0] for x in ranges.values() if x[3] == q[3] and x[0] > q[0]), default=q[1])
        # An expired range still identifies a marked feed, but cannot time a switch.
        self.has_ad_range = any(r[2] and r[1] != 0 and (r[1] or 0) <= LONGEST for r in ranges.values())
        dates = [date for _, _, date in rows if date is not None]
        if dates:       # the tag of a break can leave the playlist before its last segments
            self.ranges = {i: r for i, r in ranges.items() if r[0] + (r[1] or MOST) > dates[0]}
        elif rows:      # without a date on any segment a range can mark nothing: not kept for the life of the stream
            self.ranges = {}
        outs = [(start, length, i.strip('"')) for i, (start, length, out, *_) in self.ranges.items()
                if out and length != 0 and (length or 0) <= LONGEST]
        spans = [(start, start + length) for start, length, _ in outs if length]
        for q, tags, date in rows:
            n = q["n"]
            if self.last is None or n > self.last:
                if self.program:
                    self.in_program[n] = self.program
                self.of[n] = self._cues(tags, q["d"])
                self.last = n
            # Read each time: the end of an ad can come after its first segments.
            if date is not None and n in self.of:
                self.of[n] = [a for a in self.of[n] if a[3:]] + [
                    (start - date, None if length is None else _until(start + length, spans) - date, i) for start, length, i in outs
                    if start < date + q["d"] and date < start + (length or MOST)]
        first = segs[0]["n"] if segs else 0
        self.of = {n: a for n, a in self.of.items() if n >= first}
        self.in_program = {n: owner for n, owner in self.in_program.items() if n in self.of}
        self.starts_in_program = self.in_program.get(first, False)
        self.cuts = {n: a for n, a in self.cuts.items() if n >= first - 50}      # the engine may still be sending an older one

    def _cues(self, tags, length):
        """The ad that cue tags put this segment in. The last item tells it from a date range."""
        for x in tags:
            name, _, value = x.partition(":")
            if name in ("#EXT-X-CUE-OUT", "#EXT-X-CUE-OUT-CONT"):
                if name[-4:] == "CONT":
                    elapsed, whole = cue_progress(value)
                    if self.program and (whole is None or whole <= (elapsed or 0)):
                        continue
                    if whole is not None and not 0 < whole <= LONGEST:
                        self.program, self.open = self.program or "plain", None
                    elif whole is not None and whole > (elapsed or 0):
                        self.program = False
                    if self.program or self.open:
                        continue
                    left = whole and whole - (elapsed or 0.0)
                    if left is not None and left <= 0:
                        continue
                    if self.lost and not left:
                        continue
                else:
                    left = cue_duration(value)
                self._start(left)
            elif name == "#EXT-X-CUE-IN":
                self.open, self.lost, self.program = None, False, False
            elif (said := binary_cue(name, value)):
                if said[0]:
                    left = said[2]
                    # Classify the full splice first. A program near its end is still a program.
                    if name == "#EXT-X-SCTE35" and left is not None and 0 < left <= LONGEST:
                        progress = re.search(r'(?:^|,)\s*ELAPSED\s*=\s*"?([^",]*)', value)
                        if progress:
                            spent = _number(progress[1]) if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", progress[1].strip()) else None
                            if spent is None or not 0 <= spent < left:
                                self.open, self.program, self.lost = None, False, False
                                continue
                            left -= spent
                    self._start(left, binary=True)
                elif said[4] != "cancel":
                    self.open, self.lost = None, False
                    self.program = after_binary_in(self.program)
        if not self.open:
            return []
        ident, left, so_far = self.open
        self.open = [ident, None if left is None else left - length, so_far + length]
        if left - length < 0.3 if left is not None else so_far + length > MOST:
            self.open, self.lost = None, left is None
        return [(0.0, left, ident, "cue")]

    def _start(self, left, binary=False):
        if left is not None and not 0 < left <= LONGEST:
            self.program = program_out(self.program, "binary" if binary else "plain")
            self.open = None
            return
        self.program = False
        if self.open and left is None:        # a second tag for the same break, which says less
            return
        self.lost = False
        self.open = [self.open[0] if self.open else "cue-%d" % ((self.last or 0) + 1), left, 0.0]

    # --- the video ---

    def put(self, data, n=None):
        """The piece of MPEG-TS (whole packets) with its marks: of segment n, or the next one of an endless stream. Of that
        `held` is what has to come again ahead of the next piece: a picture whose first slice is not here yet."""
        self.held = b""
        given = self.of.get(n) or []
        if data[:1] != b"G" or len(data) % 188:
            return data
        # shortcut: H.264 in MPEG-TS only. fMP4 and HEVC stay unmarked, when a channel in them announces its ads.
        out, done, first, cuts, end = [], 0, None, [], len(data)
        for i, p, o, at, head, cut in self.pictures(data):
            new = first is None and n is not None
            first = at if first is None else first
            if self.now is not None and self.ads and abs(elapsed(at, self.now)) > NEAR:     # a reconnect sends up to 21 s again
                self.ads = []           # the video's clock began anew, and theirs with it
            self.now = at
            if self.waiting:
                said, self.waiting = self.waiting, None
                self._splice(said)
            if cut is None and n is None and len(data) - i < AHEAD * 188 and (self.ads or self.silent):
                end, self.held = i, data[i:]
                break
            self.silent = self.quiet.put(0.0 if self.read is None else elapsed(at, self.read), captions.pairs(head),
                                         NEAR if self.again else 30.0 if n is None else 2.0)
            self.read, self.again = at, False
            if UUID in head:        # the bridge's word, as the channel's below, goes before what the captions suggest
                self.quiet.announced()
            if not given and not self.ads and not self.silent:
                continue
            key = self.keyframe(p, head)
            ad = self._ad(at, elapsed(at, first), given) if key or new else None
            if ad:
                self.quiet.announced()
            elif self.silent and (key or new):
                ad = "quiet-%d" % self.quiet.last, None
            # A PES can begin with the end of the picture before: no telling then whose slice it is.
            if ad and cut and head.lstrip(b"\0")[:1] == b"\1" and head[:2] == b"\0\0" and UUID not in head:
                k, x = cut
                sei = _sei(*ad)
                out += (data[done:i], _longer(p, o, len(sei)), data[i + 188:k]) if k > i else (data[done:i],)
                out.append(_split(data[k:k + 188] if k > i else _longer(p, o, len(sei)), x, sei, key and k == i))
                done = k + 188
                cuts.append(k)
        if n is not None:
            self.cuts[n] = cuts
        return b"".join(out) + data[done:end] if out or self.held else data

    def pictures(self, data, *, outgoing=False):
        """Walk whole packets for both the engine and the server. Only the engine consumes splice cues."""
        for i in range(0, len(data), 188):
            if outgoing and (data[i] != 0x47 or (not data[i + 1] & 0x40 and not self.parts and not data[i + 3] & 0x20)):
                continue
            pid = (data[i + 1] & 31) << 8 | data[i + 2]
            if pid == self.video:
                if outgoing and data[i + 3] & 0x20 and data[i + 4] and data[i + 5] & 0x80:
                    self.video_run += 1
                if not data[i + 1] & 0x40:
                    continue
                p = data[i:i + 188]
                at = self._pts(p)
                if at is None:
                    continue
                o = 5 + p[4] if p[3] & 0x20 else 4
                head, cut = self._head(data, i, o + 9 + p[o + 8], outgoing)
                yield i, p, o, at, head, cut
            elif pid in (0, self.pmt) or (not outgoing and pid == self.cues):
                pmt, video = self.pmt, self.video
                self._table(pid, data[i:i + 188])
                if outgoing and pmt != self.pmt:
                    self.video = None  # wait for the replacement program map
                if outgoing and video is not None and video != self.video:
                    self.video_run += 1

    @staticmethod
    def keyframe(p, head, *, through_slice=False):
        if p[3] & 0x20 and p[4] and p[5] & 0x40:
            return True
        if KEY.search(head):
            if not through_slice:
                return True
            # SPS can precede reordered B pictures too. In an open GOP the first
            # macroblock (0) and I slice type (2 or 7) encode as 1 011 or 1 0001000.
            end = SLICE.search(head).end()
            if head[end - 1] & 31 == 5 or end < len(head) and (head[end] >> 4 == 11 or head[end] == 0x88):
                return True
        return _recovers(head)

    def _head(self, data, i, es, outgoing=False):
        """What the picture that begins at packet i has up to its first slice, and where that is: (packet, place in it) or None."""
        head, places = b"", []
        for k in range(i, min(i + 188 * AHEAD, len(data)), 188):
            if (data[k + 1] & 31) << 8 | data[k + 2] != self.video or not data[k + 3] & 0x10:
                continue
            if k > i and data[k + 1] & 0x40:
                return head, None
            at = es if k == i else 5 + data[k + 4] if data[k + 3] & 0x20 else 4
            places.append((len(head), k, at))
            head += data[k + at:k + 188]
            found = SLICE.search(head, max(places[-1][0] - 4, 0))
            if found:
                end = found.end()
                if outgoing and head[end - 1] & 31 != 5 and KEY.search(head, 0, end):
                    end += 1
                    if end > len(head):
                        continue
                began, k, at = next(x for x in reversed(places) if x[0] <= found.start())
                return head[:end], (k, at + found.start() - began)
        return head, None

    def _ad(self, at, since, given):
        """(id, seconds left or None) of the ad a picture is in: the one that goes on longest."""
        found = [(a[2], None if a[1] is None else a[1] - since) for a in given if a[0] <= since + 0.1]
        spans = [(elapsed(a[0], at), elapsed(a[1], at)) for a in self.ads if a[1] is not None]
        for start, end, ident, _ in self.ads:
            if elapsed(at, start) >= -0.1 and (end is not None or elapsed(at, start) < MOST):
                found.append((ident, None if end is None else _until(elapsed(end, at), spans)))
        self.ads = [a for a in self.ads if elapsed(a[0], at) < NEAR and (elapsed(at, a[0]) < MOST if a[1] is None else elapsed(at, a[1]) < 60)]
        found = [f for f in found if f[1] is None or f[1] > 0.1]
        return max(found, key=lambda f: f[1] or 0.0, default=None)

    @staticmethod
    def _pts(p):
        o = 5 + p[4] if p[3] & 0x20 else 4
        if p[3] & 0xC0 or not p[3] & 0x10 or o + 14 > 188 or p[o:o + 3] != b"\0\0\1" or not p[o + 7] & 0x80 or o + 9 + p[o + 8] > 188:
            return None
        b = p[o + 9:o + 14]
        return (b[0] >> 1 & 7) << 30 | b[1] << 22 | b[2] >> 1 << 15 | b[3] << 7 | b[4] >> 1

    def _table(self, pid, p):
        o = 5 + p[4] if p[3] & 0x20 else 4
        if not p[3] & 0x10 or o >= 188:
            return
        if p[1] & 0x40:
            self.parts[pid] = p[o + 1 + p[o]:]
        elif pid in self.parts:
            self.parts[pid] += p[o:]
        s = self.parts.get(pid, b"")
        size = 3 + ((s[1] & 15) << 8 | s[2]) if len(s) > 2 else 0
        if size < 12 or len(s) < size:
            return
        s = self.parts.pop(pid)[:size]
        if aslots._crc(s):
            return
        if pid == 0:
            self.pmt = next(((s[k + 2] & 31) << 8 | s[k + 3] for k in range(8, size - 7, 4) if s[k] or s[k + 1]), None)
        elif pid == self.pmt and s[0] == 2:
            self.video = self.cues = None
            k = 12 + ((s[10] & 15) << 8 | s[11])
            while k + 5 <= size - 4:
                es = (s[k + 1] & 31) << 8 | s[k + 2]
                if s[k] == 0x1B:
                    self.video = self.video or es
                elif s[k] == 0x86:
                    self.cues = self.cues or es
                k += 5 + ((s[k + 3] & 15) << 8 | s[k + 4])
        elif pid == self.cues:
            self._splice(splice(s))

    def _splice(self, said):
        if not said:
            return
        starts, at, length, ident, kind = said
        if kind == "cancel":
            self.ads = [a for a in self.ads if a[2] != ident]
            if self.waiting and self.waiting[3] == ident:
                self.waiting = None
            return
        at = self.now if at is None else at
        if at is None:
            self.waiting = said
        if at is None or (length or 0) > LONGEST:
            return
        end = None if length is None else round(at + length * TICKS) % WRAP
        if starts:
            old = next((a for a in self.ads if a[2] == ident and a[3] == kind and abs(elapsed(at, a[0])) < MOST), None)
            if old:
                old[1] = end if end is not None else old[1]     # each message is sent several times
            else:
                self.ads.append([at, end, ident, kind])
        else:
            for a in self.ads:
                if a[3] == kind and elapsed(at, a[0]) >= 0 and (a[1] is None or elapsed(a[1], at) > 0):
                    a[1] = at


def _recovers(head):
    """Whether a message ahead of the slice says that decoding can begin here (recovery point): the players go by that too."""
    for nal in head.split(b"\0\0\1")[1:]:
        if nal[:1] != b"\x06":
            continue
        s, p = nal.replace(b"\0\0\3", b"\0\0"), 1
        while p < len(s) - 2 and s[p] != 0x80:
            said = [0, 0]                           # a message's type and size, each 255 a byte and the rest
            for k in (0, 1):
                while p < len(s) - 1 and s[p] == 255:
                    said[k], p = said[k] + 255, p + 1
                said[k], p = said[k] + s[p], p + 1
                if p >= len(s):
                    return False
            if said[0] == 6:
                return True
            p += said[1]
    return False


def _sei(ident, left):
    body = {"ad": re.sub(r"[^\w:./+=-]", "", str(ident), flags=re.A)[:64] or "ad"}
    if left is not None:
        body["left"] = round(left, 3)
    text = UUID + json.dumps(body, separators=(",", ":")).encode()
    return b"\0\0\0\1\x06\x05" + bytes([len(text)]) + text + b"\x80"      # no zeros in it, so nothing to escape


def _longer(p, o, by):
    """The packet p, which begins a PES at o, with the length it states raised."""
    size = p[o + 4] << 8 | p[o + 5]
    size = size + by if size and size + by < 65536 else 0
    return p[:o + 4] + size.to_bytes(2, "big") + p[o + 6:]


def _split(p, cut, sei, key):
    """The packet p as 17 packets with the message in it at cut: 16 more, so that the counter of the packets after it
    (4 bits) still fits."""
    o = 5 + p[4] if p[3] & 0x20 else 4
    pes = p[o:cut] + sei + p[cut:]
    field = bytearray(p[5:o]) or bytearray(1)       # of the first packet: its clock stays there
    if key:
        field[0] |= 0x40
    room = 183 - len(field)
    head = min(room, len(pes) - 16)
    count, out = p[3] & 15, bytearray()
    field += b"\xff" * (room - head)
    out += bytes([0x47, p[1], p[2], 0x30 | count, len(field)]) + field + pes[:head]
    rest = pes[head:]
    for k in range(16):
        part = rest[len(rest) * k // 16:len(rest) * (k + 1) // 16]
        fill = 183 - len(part)
        out += bytes([0x47, p[1] & 0xBF, p[2], 0x30 | (count + k + 1) & 15, fill]) + b"\0" + b"\xff" * (fill - 1) + part
    return bytes(out)
