"""Quality limits: the steps under one viewer's limit, and when to move between them.

Used by both engines (as aslots is) and by the hub, which passes a limit as COAX_LIMIT="<height>:<kbps>" (0: not set).
kbps is everything coax sends: video, sound and the MPEG-TS around them.
"""
import math
import os
import threading

RUNGS = ((1080, 8000), (720, 4500), (540, 2500), (480, 1500), (360, 800))
OPEN = (2160, 0)   # a limit lifted while its stream plays: any step
WR = 95443.717688888   # MPEG-TS timestamps wrap here, in seconds


def text(height, kbps):
    return "%d:%d" % (height or 0, kbps or 0)


def parse(value):
    """(max height, max kbps), 0 for one that is not set, or None without a limit."""
    try:
        height, kbps = (int(x) for x in (value or "").split(":"))
    except ValueError:
        return None
    return (height, kbps) if height > 0 or kbps > 0 else None


def listen(changes):
    """A limit changed while its stream plays: the hub writes it to the engine's stdin, one text() a line, and a thread adds
    each to `changes`. Call it before the first ffmpeg starts: one that inherited fd 0 would read the lines."""
    fd, null = os.dup(0), os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)

    def read():
        with open(fd, "rb") as lines:      # whole lines: half of "0:5000" is a limit too
            for line in lines:
                changes.extend(filter(None, [parse(line.decode("ascii", "replace"))]))
    threading.Thread(target=read, daemon=True).start()


def surround(limit):
    """Whether Dolby Digital 5.1 can be this connection's sound. Decided once: a player froze for 11 s when the codec
    changed at a step, so steps change only its bitrate."""
    height, kbps = limit
    return (not height or height >= 720) and (not kbps or kbps >= 3000)


def steps(limit, height, fps, rate, dolby):
    """What this limit allows, best first: [{height, fps, kbps, video, audio}], video and audio in kbps of their own.

    height, fps and rate ("6M"): the Transcode preset's, which stay maximums too. The first step is the lowest of RUNGS that still
    reaches the limit; each step is cut to it."""
    max_height, max_kbps = limit
    max_height = min(max_height or height, height)
    first = max(k for k, (h, r) in enumerate(RUNGS) if not k or (h >= max_height or (max_kbps and r >= max_kbps)))
    out = []
    for h, total in RUNGS[first:]:
        total = min(total, max_kbps or total)
        low = total < 3000
        frames = min(fps, 25 if round(fps) in (25, 50) else 29.97) if low else fps
        audio = (384 if total >= 1500 else 192) if low else 640
        if not dolby:
            audio = 192 if not low else 128 if total >= 1000 else 96
        out.append({"height": min(h, max_height) // 2 * 2, "fps": frames, "kbps": total, "audio": audio,
                    "video": min(video_kbps(total, frames, audio), int(float(rate[:-1]) * 1000))})
    return out


def video_kbps(total, fps, audio):
    """The encoder's bitrate for a total. MPEG-TS costs about 35 kbps of tables, 1 kbps for each frame a second (its
    header and the stuffing of its last packet) and 3% of the rest, sound 5%. The last tenth is for the encoder's
    buffer of half a second, full again after a restart: twice in 10 s stays under the total."""
    return int(((total - 35 - fps) / 1.03 - audio * 1.05) / 1.1)


def last_time(data, start):
    """The newest decode time of any PES that starts in data, or None. start: the offset of its first whole packet."""
    for j in range(start + (len(data) - start) // 188 * 188 - 188, start - 1, -188):
        p = data[j:j + 188]
        if p[0] != 71 or not p[1] & 64 or not p[3] & 16:
            continue
        o = 5 + p[4] if p[3] & 32 else 4
        if o + 19 > 188 or p[o:o + 3] != b"\x00\x00\x01" or not (192 <= p[o + 3] <= 239 or p[o + 3] == 189) \
                or not p[o + 7] & 128:
            continue
        q = p[o + 14:o + 19] if p[o + 7] & 64 else p[o + 9:o + 14]
        return ((q[0] >> 1 & 7) << 30 | q[1] << 22 | q[2] >> 1 << 15 | q[3] << 7 | q[4] >> 1) / 90000.0
    return None


class Viewer:
    """Which step this viewer gets, from the writes to it alone.

    A viewer that reads slower than real time makes writes wait. Waiting alone says nothing: a player with a full buffer
    reads at exactly real time, often in lumps of seconds, and every write waits for it. So `late` counts the seconds spent
    waiting that brought less than as many seconds of video. One pause makes a viewer late too, but once: the longest
    wait never counts (`pause`), and it is forgotten when the viewer then stays no later than it was. A provider or
    an encoder that is slow makes no write wait, and counts nothing."""
    LATE = 2.0       # seconds behind before a step down; a player holds about 4 s
    FORGET = 5.0     # seconds without falling further behind that make the longest wait a pause that is over
    STOPPED = 200    # kbps; waits that together bring less are one pause: TCP lets a little through now and then in one
    HOLD = 60.0      # calm seconds before a step up
    HOLD_MAX = 600.0
    DRAIN = 512 * 1024   # sent before the new encoder's bytes, at the old rate: not judged after a change

    def __init__(self, ladder, step=0, hold=HOLD, failed=None):
        self.ladder = ladder
        self.step = min(max(int(step), 0), len(ladder) - 1)      # wanted
        self.hold = min(max(float(hold), self.HOLD), self.HOLD_MAX)
        self.failed = failed     # the step that was tried and failed last: only it and better ones wait for `hold`, or end it
        self.sending = None      # the step of the encoder whose output goes out now
        self.drain = 0
        self.trial = False       # the last change was a step up that has not had a calm minute yet
        self.calm = None
        self.top = None          # newest timestamp sent
        self.seen = 0.0          # seconds of video sent, over all encoders
        self._clear()

    def moved(self, ladder):
        """The Viewer of the same connection under a changed limit: at its best step if it was, else no faster than now."""
        now = self.ladder[self.step]["kbps"] if self.step else math.inf
        new = Viewer(ladder, next((k for k, s in enumerate(ladder) if s["kbps"] <= now), len(ladder) - 1))
        new.sending = -1       # what goes out now is the old limit's
        new.seen = self.seen
        return new

    def _clear(self):
        self.late = self.pause = 0.0
        self.stop = (0.0, 0)     # seconds and bytes of the waits that may be one pause
        self.since = None        # when it began to be late
        self.size = 0            # sent since then
        self.low = math.inf      # the least late it was since `check`, and in the FORGET seconds before
        self.was = self.check = None

    def encoder(self, step):
        """Another encoder's output goes out from here on."""
        self.drain = self.DRAIN if self.sending is not None else 0
        self.sending, self.calm = step, None
        self._clear()

    def sent(self, now, took, at, size):
        """One write that ended now and waited `took` seconds, with the newest timestamp in it (last_time). True when
        the wanted step changed."""
        got = 0.0
        if at is not None:
            got = (at - self.top + WR / 2) % WR - WR / 2 if self.top is not None else 0.0
            if self.top is None or not -10 < got <= 0:   # audio and video are a little apart; a real jump starts over
                self.top = at
            got = got if 0 < got < 10 else 0.0
            self.seen += got
        if self.calm is None:
            self.calm = now
        if self.sending != self.step or self.drain > 0:
            self.drain -= size
            self.calm = now
            self._clear()
            return False
        self.late = max(self.late + 0.98 * took - got, 0.0)      # a player's clock may run a little slow
        if not self.late:
            self._clear()
        else:
            if self.since is None:
                self.since = self.check = now - took
            waited, size_ = self.stop[0] + took, self.stop[1] + size
            self.stop = (waited, size_) if size_ * 0.008 < self.STOPPED * waited else (took, size)
            self.pause = max(self.pause, self.stop[0])
            self.size += size
            self.low = min(self.low, self.late)
            if now - self.check >= self.FORGET and took < self.pause:
                if self.pause > 1 and self.was is not None and self.low <= self.was + 0.05:
                    self._clear()
                else:
                    self.was, self.low, self.check = self.low, math.inf, now
        behind = self.late - self.pause
        self.late = min(self.late, self.pause + self.LATE + 1)   # at the last step a viewer can be behind for long
        if behind > 0.5:
            self.calm = now
        if behind > self.LATE and self.step < len(self.ladder) - 1:
            if self.trial:
                self.failed = self.step
                self.hold = min(self.hold * 2, self.HOLD_MAX)
            reads = self.size * 0.008 / max(now - self.since - self.pause, 0.1)    # what the connection carries, kbps
            self.step = next((k for k in range(self.step + 1, len(self.ladder)) if self.ladder[k]["kbps"] <= 0.9 * reads),
                             len(self.ladder) - 1)
            self.trial = False
            return True
        if self.trial and now - self.calm >= self.HOLD:
            self.trial = False
            if self.failed is None or self.step <= self.failed:
                self.hold, self.failed = self.HOLD, None
        if self.step and now - self.calm >= (self.HOLD if self.failed is None or self.step - 1 > self.failed else self.hold):
            self.step -= 1
            self.trial = True
            return True
        return False
