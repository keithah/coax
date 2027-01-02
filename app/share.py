"""Several viewers on one playing stream: one engine and one provider line, however many read it.

Every /stream connection is a Viewer of its Session's Share. Whoever has read everything so far pulls the next chunk out of
the session's copy loop (Session.iter_bytes) into a short buffer the others read from, so there is no thread of its own
and one viewer alone is what it always was: its slow reads hold the engine back, nothing is dropped. With others beside
it, a viewer that falls MAX_BYTES behind is dropped alone. A new viewer starts at a keyframe a few seconds back in the
buffer, which takes nothing from the engine's reserve. The hub decides who joins what (Hub._playing_for)."""

import collections
import itertools
import logging
import threading
import time

from app import adbreaks, bridgeclock
from app.engine import quality

log = logging.getLogger("coax.hub")

HISTORY = 12.0            # seconds kept for the next viewer: longer than the keyframe distance of a 10 s HLS segment
START = 4.0               # a new viewer starts at the last keyframe at least this far back, so its player has a buffer
MIN_DIRECT_LEAD = .85     # seconds for the direct player to reopen on the bridge
AD_PROJECTION = HISTORY + .5  # a fresh peer can briefly trail the edge after a segment burst
STARTUP = 1.90            # maximum lead for decoder startup when joining a steady peer
MAX_BYTES = 32 << 20      # most a stream keeps, for the history and for a slow viewer alike
AD_TOLERANCE = 2.0        # seconds of jitter allowed when comparing break ends
FRESH = 3.0               # a stream nobody pulled from for this long (its one viewer is paused) takes no new viewer

# PMT stream types of video: MPEG-1/2, MPEG-4, H.264, HEVC
VIDEO = (0x01, 0x02, 0x10, 0x1B, 0x24)


def _gap(pts, previous):
    # B pictures can reorder timestamps.
    return previous is not None and abs(adbreaks.admarks.elapsed(pts, previous)) > 1


class _SourceScan(adbreaks.admarks.Marks):
    """Check for source announcements even before the first identified picture."""

    prefix = b""
    announced = False

    def _prefix(self, data, stop):
        # The first PAT/PMT can age out before its pictures. An SEI on an
        # unidentified video PES can veto an unmarked switch, never supply
        # a picture or countdown for a match. Keep only one header's lookahead.
        limit = adbreaks.admarks.AHEAD * 188
        end = len(data) if stop is None else stop
        if self.prefix:
            end += len(self.prefix)
            data = self.prefix + data[:end + limit]
        self.prefix = data[-limit:] if stop is None else None
        probe = adbreaks.admarks.Marks()
        for i in range(0, end, 188):
            if data[i] != 0x47 or not data[i + 1] & 0x40:
                continue
            packet = data[i:i + 188]
            o = 5 + packet[4] if packet[3] & 0x20 else 4
            if probe._pts(packet) is None or packet[o + 3] & 0xf0 != 0xe0:
                continue
            probe.video = (packet[1] & 31) << 8 | packet[2]
            head, _ = probe._head(data, i, o + 9 + packet[o + 8], outgoing=True)
            mark = adbreaks.Pictures._mark(head)
            if mark and not mark[0].startswith("quiet-"):
                self.announced = True
                self.prefix = None
                return

    def pictures(self, data, *, outgoing):
        for picture in super().pictures(data, outgoing=outgoing):
            if self.prefix is not None:
                self._prefix(data, picture[0])
            yield picture
        if self.prefix is not None:
            self._prefix(data, None)


class _JoinScan(_SourceScan):
    """Resume an unfinished H.264 header without replaying table changes or discontinuities."""

    pending = None

    def scan(self, data, arrival):
        limit = adbreaks.admarks.AHEAD * 188
        if self.pending:
            tail, packet, o, pts = self.pending
            joined = tail + data[:limit - len(tail)]
            head, cut = self._head(joined, 0, o + 9 + packet[o + 8], outgoing=True)
            if self._ready(joined, 0, packet, o, pts, head, cut):
                yield -len(tail), packet, o, pts, head, cut
        for picture in self.pictures(data, outgoing=True):
            if self._ready(data, *picture) or arrival:
                yield picture

    def _ready(self, data, i, packet, o, pts, head, cut):
        self.pending = None
        if cut is not None or len(data) - i >= adbreaks.admarks.AHEAD * 188 or adbreaks.Pictures._mark(head):
            return True
        # A new video PES closes the previous header even if it had no slice.
        for j in range(i + 188, len(data), 188):
            if data[j + 1] & 0x40 and ((data[j + 1] & 31) << 8 | data[j + 2]) == self.video:
                return True
        self.pending = data[i:], packet, o, pts
        return False


def _matches_direct(left, pinned, pts, remaining):
    # Project each correction back to the pin. Comparing only to the first
    # bridge mark would allow its own error against the direct player twice.
    return abs(remaining + adbreaks.admarks.elapsed(pts, pinned) - left) <= AD_TOLERANCE


class _AdRun:
    """Keep a match only while the same announced break continues."""

    def __init__(self):
        self.name = self.reference = self.countdown = None

    def read(self, packet, pts, head, cut, access):
        mark = adbreaks.Pictures._mark(head)
        expired = self.countdown and adbreaks.admarks.elapsed(pts, self.countdown[0]) >= self.countdown[1]
        if mark and not mark[0].startswith("quiet-"):
            changed = self.name is not None and self.name != mark[0]
            # Some sources reuse an id for a different break. Compare with the
            # first end in this run so small corrections cannot accumulate.
            if self.reference and mark[1] is not None:
                origin, left = self.reference
                remaining = left - adbreaks.admarks.elapsed(pts, origin)
                changed |= abs(remaining - mark[1]) > AD_TOLERANCE
            elif expired:
                changed = True
            self.name = mark[0]
            if changed:
                self.reference = self.countdown = None
            if mark[1] is not None:
                self.countdown = pts, mark[1]
                if self.reference is None:
                    self.reference = self.countdown
            return mark, changed
        # Only a keyframe confirms that the programme has resumed. Intermediate
        # pictures carry no SEI even during a break.
        if self.name is not None and (
                mark or access or cut is not None and adbreaks.admarks.Marks.keyframe(packet, head, through_slice=True)
                or expired):
            self.name = self.reference = self.countdown = None
            return None, True
        return None, False


def _payload(pkt):
    """A packet's payload (b"" without one)."""
    if not pkt[3] & 0x10:
        return b""
    return pkt[5 + pkt[4]:] if pkt[3] & 0x20 else pkt[4:]


def _video_start(chunk, offset):
    """An aligned video PES header. Audio, tables and null packets do not qualify."""
    at = chunk.find(b"\x00\x00\x01")
    while 0 <= at < len(chunk) - 3:
        if 0xe0 <= chunk[at + 3] <= 0xef:
            i = at - (offset + at) % 188
            if i >= 0 and chunk[i] == 0x47 and chunk[i + 1] & 0x40 and at >= i + 4:
                start = i + (5 + chunk[i + 4] if chunk[i + 3] & 0x20 else 4)
                if at == start and chunk[i + 3] & 0x10:
                    return True
        at = chunk.find(b"\x00\x00\x01", at + 3)
    return False


def _section(pkts):
    """The table in these packets of one PID, from its table id, or b"" while its end is missing."""
    data = b"".join(map(_payload, pkts))
    data = data[1 + data[0]:] if data else b""
    size = 3 + ((data[1] & 0x0F) << 8 | data[2]) if len(data) > 2 else 0
    return data[:size] if size and len(data) >= size else b""


def _video(pmt):
    """(stream type, PID) of the first video in this program table, or (None, None)."""
    i = 12 + ((pmt[10] & 0x0F) << 8 | pmt[11])
    while i + 5 <= len(pmt) - 4:
        if pmt[i] in VIDEO:
            return pmt[i], (pmt[i + 1] & 0x1F) << 8 | pmt[i + 2]
        i += 5 + ((pmt[i + 3] & 0x0F) << 8 | pmt[i + 4])
    return None, None


def pmt_pid(pat):
    """The PID of the first program's table in this packet of the PAT, or None."""
    table = _section([pat])
    for k in range(8, len(table) - 7, 4):
        if table[k] or table[k + 1]:      # program 0 is the network table
            return (table[k + 2] & 0x1F) << 8 | table[k + 3]
    return None


def start_point(data, first, target):
    """Where a new viewer starts in this piece of MPEG-TS whose packets begin at `first`: (offset, the PAT and PMT to send
    before it). The last keyframe up to `target`, else the first one after it, else (no keyframe is marked) the last picture
    up to `target`, else `target` itself."""
    pat, pmt, partial = b"", b"", []
    tables = video = None
    best = picture = None
    for i in range(first, len(data) - 187, 188):
        if data[i] != 0x47:
            continue
        pid = (data[i + 1] & 0x1F) << 8 | data[i + 2]
        begins = data[i + 1] & 0x40
        if pid == video:
            if not begins or not pmt:
                continue
            if data[i + 3] & 0x20 and data[i + 4] and data[i + 5] & 0x40:     # random access: ffmpeg marks each keyframe
                if i > target and best:
                    break
                best = i, pat + pmt
                if i > target:
                    break
            elif i <= target or not picture:
                picture = i, pat + pmt
        elif pid == 0 and begins:
            found = pmt_pid(data[i:i + 188])
            if found is not None:
                pat, tables = data[i:i + 188], found
        elif pid == tables and (begins or partial):
            partial = [data[i:i + 188]] if begins else partial + [data[i:i + 188]]
            table = _section(partial)
            if len(table) >= 16:
                pmt, video, partial = b"".join(partial), _video(table)[1], []
    return best or picture or (first + max(target - first, 0) // 188 * 188, pat + pmt)


class Share:
    """The viewers of one session and the buffer they read. `viewers` changes only under the hub's lock (and `cond`)."""

    def __init__(self, session):
        self.session = session
        self._sample_after = 0.0
        self.ads = adbreaks.Clear()
        self.store_id, self.store_at = None, 0.0    # the direct HLS engine state this timeline follows
        self.store_mono = None
        self._ad_lock = threading.Lock()
        self._ad_offset = self._ad_skip = 0
        self._handoffs = {}    # viewer identity -> (expiry, matched keyframe offset, PAT/PMT, feed, buffered, arrival PTS, lead, scan)
        self._marked = False
        self._pictures = bridgeclock.Pictures()
        self._sync = None  # (monotonic seconds, target MPEG-TS seconds) for this feed
        self._feed = None
        self._feed_start = 0
        self.viewers = []
        self.cond = threading.Condition()    # taken after the hub's lock, never before it
        self.chunks = collections.deque()    # (offset, monotonic time, bytes)
        self.end = 0                         # offset of the next chunk; the output is whole packets from offset 0
        self.pulled = 0.0                    # when the last chunk came
        self.source = None
        self.pulling = False
        self.ended = False

    @property
    def live(self):
        """The viewers still being served: a dropped one stays in `viewers` until its connection notices."""
        return [v for v in list(self.viewers) if not v.dropped]

    def add(self, viewer):
        """Take a viewer in; False when the stream has ended or its last viewer just left. Under the hub's lock."""
        with self.cond:
            if self.ended or self.session.closed:
                return False
            viewer.at = self.chunks[0][0] if self.chunks else self.end     # keeps the buffer until place() is done
            self.viewers.append(viewer)
            return True

    def place(self, viewer, at=None):
        """Move a viewer to where it starts: the last keyframe up to `at`, by default START seconds back."""
        with self.cond:
            chunks = list(self.chunks)
            if not chunks:
                return
            viewer.at = chunks[0][0]      # keeps the buffer until its place is found
        base, now = chunks[0][0], time.monotonic()
        target = next((o for o, t, _ in reversed(chunks) if t <= now - START), base) if at is None else at
        at, viewer.tables = start_point(b"".join(c for _, _, c in chunks), -base % 188, target - base)
        with self.cond:
            viewer.at = base + at

    def _fresh_video(self, packet, now):
        # A split picture packet becomes available when its final byte arrives.
        return any(base <= packet + 187 < base + len(chunk) and now - stamp <= FRESH
                   for base, stamp, chunk in reversed(self.chunks))

    def _remember_mark(self, feed, at):
        # Scans run outside cond. The same feed may have restarted meanwhile.
        with self.cond:
            if self._feed == feed and at >= self._feed_start:
                self._marked = True

    def _peer_behind(self, now):
        # A player outside the buffer can take ten seconds to poll again.
        return any(v.engine is None and v in self._pictures.behind
                   and now - self._pictures.behind[v] < 15 for v in self.live)

    def _ad_peers_ready(self, now, edge):
        clock = self._pictures
        peers = self.live
        return all(clock.playing([v], now, edge, quality.WR, AD_PROJECTION) is not None
                   for v, stamp in clock.recent.items() if now - stamp < 8 and v in peers and v.engine is None)

    def handoff(self, who, left, *, arrival=False, peer_only=False):
        """Pin a buffered random access picture. A direct player also has to match its break countdown."""
        with self.cond:
            feed = self.session.cur_key
            if self._feed != feed:
                return False  # the new feed has not delivered its first chunk yet
            if self._marked and left is None and not arrival or time.monotonic() < self._pictures.next_check and left is not None:
                return False
            feed_start = self._feed_start
            chunks = [chunk for chunk in self.chunks if chunk[0] >= feed_start]
        if not chunks:
            return False
        base = chunks[0][0]
        data = b"".join(c for _, _, c in chunks)
        first = -base % 188
        marks = adbreaks.admarks
        lead = 0
        preferred_depth = None
        candidates = []
        anchor = None
        needs_peer = False
        timed_keys = []
        marked = timed = False
        untimed = []
        # Even an unmarked join needs the scanner's PMT to recognize a first mark
        # appended before align(). The SEI identifier can straddle packets.
        if left is None or arrival or marks.UUID[:8] in data or marks.UUID[8:] in data:
            whole = data[first:first + (len(data) - first) // 188 * 188]
            latest_pts = latest_packet = None
            scanner = _JoinScan()
            ad = _AdRun()
            run = scanner.video_run
            for i, packet, _, pts, head, cut in scanner.scan(whole, arrival):
                if run != scanner.video_run or _gap(pts, latest_pts):
                    run = scanner.video_run
                    ad = _AdRun()
                    candidates.clear()
                    timed_keys.clear()
                    timed = False
                    untimed.clear()
                latest_pts = pts
                latest_packet = base + first + i
                access = packet[3] & 0x20 and packet[4] and packet[5] & 0x40
                mark, changed = ad.read(packet, pts, head, cut, access)
                if mark and not marked:
                    self._remember_mark(feed, feed_start)
                    marked = True
                if arrival:
                    # A new tune has no direct picture to match. Measure video depth
                    # from the last uninterrupted run, even when chunks came in bursts.
                    if access and cut is not None:
                        candidates.append((0, base + first + i, pts))
                    continue
                if changed:
                    candidates.clear()
                    timed_keys.clear()
                    untimed.clear()
                    timed = False
                if not mark:
                    continue
                last_mark = pts
                if mark[1] is None:
                    timed_keys.clear()
                else:
                    timed = True
                    candidates = [c for c in candidates if _matches_direct(left, c[2], pts, mark[1])]
                # start_point needs the transport's random access indicator, even on an open GOP.
                if cut is None or not access or left is None:
                    continue
                if mark[1] is None:
                    untimed.append((base + first + i, pts))
                elif mark[1] >= 4:
                    candidates.append((abs(mark[1] - left), base + first + i, pts))
                    timed_keys.append((base + first + i, pts, mark[1]))
            if scanner.announced and not marked:
                self._remember_mark(feed, feed_start)
                marked = True
            if run != scanner.video_run and (arrival or left is not None):  # no picture yet since the break
                return False
            # Some bridges mark ads without an end time. Only during a dated source break,
            # require four seconds of confirmed ad ahead. A conflicting countdown must
            # never fall back to this path.
            if untimed and not timed:
                candidates = [(0, offset, pts) for offset, pts in untimed
                              if marks.elapsed(last_mark, pts) >= 4 and marks.elapsed(latest_pts, pts) <= HISTORY]
            if arrival and candidates:
                candidates = [(depth, offset, pts) for _, offset, pts in candidates
                              if 2 <= (depth := marks.elapsed(latest_pts, pts)) <= HISTORY]
                target = START
                if peer_only or self.session.reserve_empty:
                    with self.cond:
                        edge = latest_pts / marks.TICKS
                        playing = self._pictures.playing(self.live, time.monotonic(), edge, quality.WR, HISTORY)
                    if peer_only and playing is None:
                        return False  # Keep ordinary wall-clock placement without a steady peer.
                    if playing is not None:
                        # Allow the decoder to open while the peer catches up to this keyframe.
                        peer_depth = (edge - playing) % quality.WR
                        target = peer_depth - STARTUP
                        candidates = [c for c in candidates if c[0] >= target - .5 / marks.TICKS]
                        if candidates:
                            lead = max(0, peer_depth - min(c[0] for c in candidates))
                candidates = [(abs(depth - target), offset, pts) for depth, offset, pts in candidates]
            elif candidates:
                with self.cond:
                    now = time.monotonic()
                    edge = latest_pts / marks.TICKS
                    if not self._ad_peers_ready(now, edge):
                        return False
                    playing = self._pictures.playing(self.live, now, edge, quality.WR, AD_PROJECTION)
                depth = START
                if playing is not None:
                    # Prefer one second for untimed marks. Keep the window wider than
                    # a second so every retry cannot fall between adjacent keyframes.
                    peer_depth = (edge - playing) % quality.WR
                    depth = peer_depth - 1
                    half_tick = .5 / marks.TICKS
                    preferred_depth = depth + half_tick
                    min_depth = max(0, peer_depth - STARTUP - half_tick)
                    max_depth = peer_depth - MIN_DIRECT_LEAD + half_tick
                    needs_peer = True
                    direct = min(candidates)
                    candidates = [c for c in candidates
                                  if min_depth <= marks.elapsed(latest_pts, c[2]) <= max_depth]
                    # If the direct picture is far ahead, verify its countdown
                    # separately. Require timed keys spanning the peer through
                    # that anchor, all projecting to the same direct break end.
                    if (timed_keys and direct[0] <= AD_TOLERANCE
                            and not any(c[0] <= AD_TOLERANCE for c in candidates)
                            and marks.elapsed(latest_pts, timed_keys[0][1]) >= peer_depth - half_tick
                            and all(_matches_direct(left, direct[2], pts, remaining)
                                    for _, pts, remaining in timed_keys)):
                        anchor = direct[2]
                        candidates = [(abs(d - depth), offset, pts) for offset, pts, _ in timed_keys
                                      if offset < direct[1]
                                      and min_depth <= (d := marks.elapsed(latest_pts, pts)) <= max_depth]
                if not timed:
                    candidates = [(abs(marks.elapsed(latest_pts, pts) - depth), offset, pts)
                                  for _, offset, pts in candidates]
        at, tables = None, None
        # A live bridge can run without an upstream reserve. Only a matched frame with
        # two seconds of video buffered after it can cover that gap.
        buffered = False
        if candidates:
            covered = [c for c in candidates if marks.elapsed(latest_pts, c[2]) >= 2]
            choices = covered if covered and self.session.reserve_empty else candidates
            if preferred_depth is not None:
                # Use the shorter lead only when no usable picture gives a full second.
                choices = [c for c in choices if (not timed or c[0] <= AD_TOLERANCE)
                           and marks.elapsed(latest_pts, c[2]) <= preferred_depth] or choices
            match = min(choices)
            error, at, matched_pts = match
            buffered = match in covered
            if timed and error > AD_TOLERANCE:
                at = None
            else:
                # Keep the tables with the offset. They can leave the history before the matched picture.
                offset, tables = start_point(data, first, at - base)
                if base + offset != at or not tables:
                    at = None
        elif not arrival and left is None and not marked:
            # Pin an ordinary join in the same feed snapshot too. place() could pick a
            # keyframe from the previous feed while the new one is still filling.
            cutoff = time.monotonic() - START
            target = next((o for o, t, _ in reversed(chunks) if t <= cutoff), base)
            offset, tables = start_point(data, first, target - base)
            at = base + offset
        with self.cond:
            if self.session.cur_key != feed or self._feed_start != feed_start or not self.chunks:
                return False
            # During a group correction the peers have no steady clock to project.
            if marked and not arrival and time.monotonic() < self._pictures.next_check:
                return False
            if self.session.reserve_empty and not buffered:
                return False
            if at is None or at < self.chunks[0][0] or (self._marked and left is None and not arrival):
                return False
            now = time.monotonic()
            if not arrival and self._peer_behind(now):
                return False
            if candidates and not self._fresh_video(latest_packet, now):
                return False
            self._handoffs = {k: pair for k, pair in self._handoffs.items() if pair[0] > now}
            start = matched_pts / marks.TICKS if arrival else None
            if candidates and not arrival and not timed:
                # A first timed mark during align must agree with the direct
                # player's countdown at the pinned untimed picture.
                ad.reference = ad.countdown = matched_pts, left
            scan = (scanner, base + first + len(whole), latest_pts, latest_packet,
                    matched_pts if candidates else None, ad, left, anchor, needs_peer)
            self._handoffs[who] = (now + 5, at, tables, feed, buffered, start, lead, scan)
        return True

    def align(self, viewer, who):
        """Reject expired or evicted matches instead of silently jumping to another picture."""
        with self.cond:
            plan = self._handoffs.pop(who, None)
        if not plan:
            return False
        expires, at, tables, feed, buffered, start, lead, scan = plan
        scanner, offset, previous, latest_packet, matched_pts, ad, left, anchor, needs_peer = scan
        unmarked = matched_pts is None  # arrivals always pin a picture
        # Resume at the first unseen packet, including data received during handoff().
        # Check for another append before placing the viewer. Never parse under cond.
        while True:
            with self.cond:
                if (viewer.dropped or expires <= time.monotonic() or not self.chunks
                        or self.session.cur_key != feed or at < max(self._feed_start, self.chunks[0][0])
                        or unmarked and self._marked or self.session.reserve_empty and not buffered):
                    return False
                if self.end - offset < 188:
                    if start is None and self._peer_behind(time.monotonic()):
                        return False
                    if scanner.pending and start is None:
                        return False  # a first mark or a change of break may still follow
                    depth = 0
                    if not unmarked:
                        if start is None and time.monotonic() < self._pictures.next_check:
                            return False  # peers started correcting after picture selection
                        if needs_peer:
                            now = time.monotonic()
                            edge = previous / adbreaks.admarks.TICKS
                            if not self._ad_peers_ready(now, edge):
                                return False
                            playing = self._pictures.playing(self.live, now, edge, quality.WR, AD_PROJECTION)
                            if playing is None:
                                return False
                            ticks = adbreaks.admarks.TICKS
                            if (matched_pts / ticks - playing) % quality.WR > STARTUP + .5 / ticks:
                                return False
                        depth = adbreaks.admarks.elapsed(previous, matched_pts)
                        # HISTORY limits arrival clock projection. A countdown match
                        # can still be retained across a larger burst of video.
                        if (buffered and depth < 2 or start is not None and depth > HISTORY
                                or not self._fresh_video(latest_packet, time.monotonic())):
                            return False
                    viewer.at, viewer.tables = at, tables
                    viewer.aligned_end = self.end
                    viewer.aligned_buffered = depth >= 2
                    self.start_join_clock(viewer, project=True, start=start, lead=lead, ad_peer=needs_peer)
                    return True
                tail = []
                for base, _, chunk in reversed(self.chunks):
                    tail.append(chunk)
                    if base <= offset:
                        break
                end = self.end - self.end % 188
            data = b"".join(reversed(tail))[offset - base:end - base]
            run = scanner.video_run
            for i, packet, _, pts, head, cut in scanner.scan(data, start is not None):
                access = packet[3] & 0x20 and packet[4] and packet[5] & 0x40
                mark, changed = ad.read(packet, pts, head, cut, access)
                if mark:
                    self._remember_mark(feed, at)
                if not unmarked and _gap(pts, previous):
                    return False
                if start is None and (unmarked and mark or changed):
                    return False
                if start is None and mark and mark[1] is not None and not _matches_direct(
                        left, matched_pts if anchor is None else anchor, pts, mark[1]):
                    return False
                previous = pts
                latest_packet = offset + i
            if scanner.announced:
                self._remember_mark(feed, at)
            if not unmarked and run != scanner.video_run:
                return False
            offset = end

    def start_join_clock(self, viewer, *, project=False, start=None, lead=0, ad_peer=False):
        with self.cond:
            # Ordinary wall-clock placement gives no proof the peer picture is available.
            viewer.join_clock = project
            viewer.join_start = start
            viewer.join_lead = lead
            viewer.join_horizon = AD_PROJECTION if ad_peer else HISTORY
            self._pictures.joiners[viewer] = time.monotonic() + 10

    def remove(self, viewer):
        """Under the hub's lock. True when that was the last one served: nobody can join from here on. A dropped viewer whose
        connection is stuck keeps nothing alive."""
        with self.cond:
            if viewer not in self.viewers:
                return False
            self.viewers.remove(viewer)
            self._pictures.remove(viewer)
            last = not self.live
            self.ended = self.ended or last
            self.cond.notify_all()
            return last

    def left(self):
        """Every viewer's connection is gone (Session.client_gone)."""
        return all(v.gone() for v in self.live)

    def read(self, viewer, turn):
        """The viewer's next bytes, or None when its stream is over or another reader has taken its place (Viewer.taps)."""
        with self.cond:
            while True:
                if viewer.dropped or viewer.taps != turn or viewer not in self.viewers or self.session.closed:
                    return None
                if viewer.at < self.end:
                    for at, _, chunk in reversed(self.chunks):
                        if at <= viewer.at:
                            break
                    data = chunk[viewer.at - at:]
                    viewer.at = at + len(chunk)
                    return data
                if self.ended:
                    return None
                if not self.pulling:
                    break
                self.cond.wait(1.0)
            self.pulling = True
            self.source = self.source or self.session.iter_bytes()
        chunk = None
        try:
            chunk = next(self.source, None)
        finally:
            with self.cond:
                self.pulling = False
                if chunk is None:
                    self.ended = True
                else:
                    self._keep(chunk)
                    if viewer.taps == turn:
                        viewer.at = self.end     # it read everything before this chunk, and is given the chunk itself
                self.cond.notify_all()
        return chunk

    def breaks(self, at):
        """Scan only on an app's request. Never hold up the stream while reading the pictures."""
        with self._ad_lock:
            with self.cond:
                chunks = [(offset, data) for offset, _, data in self.chunks if offset >= self._ad_offset]
                feed, feed_start = self._feed, self._feed_start
                gap = chunks and chunks[0][0] != self._ad_offset
                self._ad_offset = self.end
            announced = False
            for offset, data in chunks:
                if gap or offset == feed_start and offset:
                    # Archive buffered events, but never finish a previous feed's SEI here.
                    self.ads.pictures.gap()
                    self._ad_skip = -offset % 188
                    gap = False
                # The next packet can be several short reads (or another poll) away.
                if self._ad_skip:
                    skip = min(self._ad_skip, len(data))
                    self._ad_skip -= skip
                    data = data[skip:]
                if data:
                    # Pictures replaces its reader on every gap, including a parse failure.
                    pictures = self.ads.pictures
                    if not isinstance(pictures.reader, _SourceScan):
                        pictures.reader = _SourceScan()
                    reader = pictures.reader
                    if (pictures.feed(data) or reader.announced) and offset >= feed_start:
                        announced = True
            if announced:
                self._remember_mark(feed, feed_start)
            return self.ads.during(at)

    def advancing(self, viewer):
        with self.cond:
            return viewer in self._pictures.advancing and time.monotonic() < self._pictures.next_check

    def joining(self):
        with self.cond:
            return self._pictures.fast_poll(time.monotonic())

    def bridge_reply(self, viewer, position, pictures, frames, catch_up, minimum, reset=False, *, reply=None):
        """Sample the target, polling flags and countdown under one lock at one instant."""
        with self.cond:
            now = time.monotonic()
            if reset and pictures and frames is not None:
                # Forget the old timeline even if no fresh edge is available.
                self._pictures.reset(viewer)
                viewer.join_clock = False
                viewer.join_start = None
            pts = self.bridge_time(position, viewer=viewer, pictures=pictures, frames=frames,
                                   catch_up=catch_up, minimum=minimum, now=now, reply=reply)
            clock = self._pictures
            joining = pts is not None and clock.fast_poll(now)
            advance = joining and catch_up and viewer in clock.advancing and now < clock.next_check
            start = clock.starts.get(viewer, 0)
            scheduled = pictures and pts is not None and viewer in clock.targets and now < start
            return pts, joining, advance, start - now if scheduled else None

    def bridge_time(self, position=None, *, viewer=None, pictures=False, frames=None, catch_up=False,
                    minimum=0, now=None, reply=None):
        """Run at 1x between bursts. Only reset for a stall or a jump to another timeline."""
        with self.cond:
            now = time.monotonic() if now is None else now
            if self.ended or now - self.pulled > FRESH or self._feed != self.session.cur_key:
                return None
            for offset, stamp, chunk in itertools.islice(reversed(self.chunks), 64):
                if offset < self._feed_start or now - stamp > FRESH:
                    return None
                edge = quality.last_time(chunk, -offset % 188)
                if edge is not None:
                    max_depth = quality.WR
                    if viewer is not None:
                        if viewer not in self.live or viewer.engine is not None:
                            return None
                        if now >= self._pictures.joiners.get(viewer, 0):
                            self._pictures.joiners.pop(viewer, None)
                            self._pictures.can_adjust.pop(viewer, None)
                            viewer.join_clock = False
                            viewer.join_start = None
                        if pictures:
                            if frames is not None:
                                viewer.join_clock = False
                            if viewer in self._pictures.joiners and frames is not None:
                                self._pictures.can_adjust[viewer] = catch_up
                            target = self._pictures.target(viewer, frames, now, edge, quality.WR, HISTORY, minimum)
                            if frames is not None and len(frames[1]) >= 5:
                                lag = (edge - frames[0]) % quality.WR
                                if lag <= HISTORY:
                                    self._pictures.behind.pop(viewer, None)
                                elif lag <= 300 and target is None:
                                    self._pictures.behind[viewer] = now
                                    if reply is not None:
                                        reply["rejoin"] = True
                            return target
                        # Only a steady peer may ask the player to hold the pinned picture.
                        # The fallback always needs a decodable timestamp.
                        if viewer.join_clock and viewer.join_start is not None:
                            depth = (edge - viewer.join_start) % quality.WR
                            if depth > HISTORY:
                                return None
                            max_depth = depth + .5 / adbreaks.admarks.TICKS
                        # Until the first frame sample, a plain read can be a
                        # retry of a lost startup response.
                        if viewer.join_clock and position is None:
                            peers = [v for v in self.live if v is not viewer]
                            playing = self._pictures.playing(peers, now, edge, quality.WR, viewer.join_horizon)
                            if playing is not None and (edge - playing) % quality.WR <= max_depth + viewer.join_lead:
                                return playing
                    # Follow the slowest playing viewer within the live window. A
                    # late join or rebuffer must not force that viewer to seek.
                    pts = (edge - START - 1) % quality.WR
                    if self._sync is not None:
                        then, target = self._sync
                        current = (target + now - then) % quality.WR
                        if 1 <= (edge - current) % quality.WR <= HISTORY:
                            pts = current
                    if position is not None and (edge - position) % quality.WR <= HISTORY \
                            and 0.025 < (pts - position) % quality.WR <= HISTORY:
                        pts = position % quality.WR
                    if (edge - pts) % quality.WR > max_depth:
                        return None
                    self._sync = now, pts
                    return pts
            return None

    def clock(self, viewer):
        """The newest decode time this viewer has been sent, or None. Sound and picture are up to a second apart, so the last
        one sent is not always it."""
        with self.cond:
            sent = [(at, c) for at, _, c in self.chunks if at < viewer.at][-64:]
        times = [t for at, c in sent if (t := quality.last_time(c, -at % 188)) is not None]
        return max(times, key=lambda t: (t - times[-1] + quality.WR / 2) % quality.WR) if times else None

    def _keep(self, chunk):
        now = self.pulled = time.monotonic()
        feed = getattr(self.session, "cur_key", None)
        if feed != self._feed:
            self._feed, self._feed_start = feed, self.end
            self._marked = False
            self._handoffs.clear()
            self._sync = None
            self._pictures = bridgeclock.Pictures()
        self.chunks.append((self.end, now, chunk))
        r = getattr(self.session, "recovery", None)
        if r and now >= self._sample_after:
            s = self.session
            proc, key = s.proc, s.cur_key
            if s.screen is not None or ((proc is None or s.no_video >= FRESH)
                                        and chunk.startswith(b"\x47\x1f\xff")
                                        and all(chunk[i:i+3] == b"\x47\x1f\xff" for i in range(188, len(chunk), 188))):
                r.output(proc, key, now, False)
                self._sample_after = now + 1
            elif proc is not None and s.video_proc is proc and _video_start(chunk, self.end):
                r.output(proc, key, now, True)
                self._sample_after = now + 1
        self.end += len(chunk)
        old = now - HISTORY
        needed = min((v.at for v in self.live), default=self.end)
        for expires, offset, *_ in self._handoffs.values():
            if expires > now:
                needed = min(needed, offset)
        while len(self.chunks) > 1 and (self.end - self.chunks[0][0] > MAX_BYTES
                                        or self.chunks[0][1] <= old and self.chunks[1][0] <= needed):
            self.chunks.popleft()
        for v in self.viewers:
            if not v.dropped and v.at < self.chunks[0][0]:
                v.dropped = True
                self._pictures.remove(v)

    def finish(self):
        """Close the copy loop, unless a viewer is still inside it (it ends by itself: the session is closed)."""
        with self.cond:
            self.ended = True
            self.chunks.clear()
            source = None if self.pulling else self.source
            self.cond.notify_all()
        if source is not None:
            source.close()


class Viewer:
    """One /stream connection. For the server it is the session: limit_by, iter_bytes, close. With a quality limit it has an
    engine of its own (hub.LimitedEngine), which reads the shared stream in its place (tap) and whose output it gets."""

    def __init__(self, session, channel_cfg, client_ip, user_agent):
        self.session = session
        self.bridge_viewer = None
        self.join_clock = False
        self.join_start = None
        self.join_lead = 0
        self.join_horizon = HISTORY
        self.aligned_buffered = False  # at least two seconds after the matched picture
        self.aligned_end = None     # last byte boundary checked by align()
        self.channel_id = channel_cfg.get("id")
        self.uuid = channel_cfg.get("uuid")
        self.name = channel_cfg.get("name") or str(self.channel_id)
        self.game = channel_cfg.get("game")
        self.client_ip, self.user_agent = client_ip, user_agent
        self.viewer_id = None     # only an individual MPEG-TS response can be disconnected by Status
        self.viewer_user = None
        self.viewer_device = None
        self.device = None          # the id of the coax device that opened it, set by the server
        self.started_at = time.time()
        self.bytes_out = 0
        self.asked = None           # whose connection it is, and the limits it asked for (server.App.limit_of)
        self.engine = None          # its LimitedEngine, once it has a quality limit
        self.taps = 0
        self.closed = False
        self._lock = threading.Lock()
        self.client_gone = None     # set by the server: callable, True once this connection closed
        self.joined = False         # it came to a stream that was already playing
        self.at = 0                 # the offset it reads next
        self.tables = b""           # PAT and PMT, sent before the first byte of a viewer that joined
        self.dropped = False
        self.cut = None             # the hlscut.Cut that reads it for HLS players

    @property
    def limit(self):
        return self.engine and self.engine.limit

    def limit_by(self, asked, limit_of):
        """asked: whose this connection is, limit_of(*asked): the quality limit it has by the Settings of now."""
        self.asked = asked
        self.relimit(limit_of)

    def relimit(self, limit_of):
        with self._lock:
            limit = limit_of(*self.asked) if self.asked and not self.closed else None
            if self.engine:
                self.engine.relimit(limit)
            elif limit:
                self.engine = self.session.hub.limited(self, limit)
                if self.engine is None:
                    log.info("[%s] %s has a quality limit now, and its player would get another format: ending its connection",
                             self.name, self.client_ip)
                    self.drop()

    def over(self):
        """The stream has ended for this viewer."""
        return self.dropped or self.session.closed or self.session.share.ended

    def gone(self):
        try:
            return bool(self.client_gone and self.client_gone())
        except Exception:  # noqa: BLE001 - as Session._dvr_left
            return False

    def drop(self):
        """End this viewer's connection and no other."""
        with self.session.share.cond:
            self.dropped = True
            self.session.share._pictures.remove(self)
            self.session.share.cond.notify_all()

    def tap(self):
        """The viewer's bytes of the shared stream. A newer reader (its engine was started again) ends an older one."""
        with self.session.share.cond:
            self.taps += 1
            mine = self.taps
        while (data := self.session.share.read(self, mine)) is not None:
            if self.tables:
                data, self.tables = self.tables + data, b""
            yield data

    def iter_bytes(self):
        if self.engine is None:
            for data in self.tap():
                self.bytes_out += len(data)
                yield data
                if self.engine:         # Settings limited it: its engine goes on from the last keyframe it got, not the next one
                    pad = b"\xff" * (-self.at % 188)
                    self.engine.go_on(self.session.share.clock(self))
                    self.session.share.place(self, self.at)
                    if pad:
                        yield pad
                    break
        if self.engine:
            for data in self.engine.iter_bytes():
                if self.over():
                    return
                self.bytes_out += len(data)
                yield data

    def close(self):
        """The connection is over. The last one closes the session: the engine dies, then the line is released."""
        self.session.hub.leave(self)
        with self._lock:
            self.closed, engine = True, self.engine
        if engine:
            engine.close()
