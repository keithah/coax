"""Quality limits: the steps under one viewer's limit, and when to move between them.

Used by both engines (as aslots is) and by the hub, which passes a limit as COAX_LIMIT="<height>:<kbps>" (0: not set).
kbps is everything coax sends: video, sound and the MPEG-TS around them.
"""
import math

RUNGS = ((1080, 8000), (720, 4500), (540, 2500), (480, 1500), (360, 800))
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


def surround(limit):
    """Whether Dolby Digital 5.1 can be this connection's sound. Decided once: a player froze for 11 s when the codec
    changed at a step, so steps change only its bitrate."""
    height, kbps = limit
    return (not height or height >= 720) and (not kbps or kbps >= 3000)


def steps(limit, height, fps, dolby):
    """What this limit allows, best first: [{height, fps, kbps, video, audio}], video and audio in kbps of their own.

    height and fps: the Transcode preset's, which stays a maximum too. The first step is the lowest of RUNGS that still
    reaches the limit; each step is cut to it."""
    max_height, max_kbps = limit
    max_height = min(max_height or height, height)
    first = max(k for k, (h, r) in enumerate(RUNGS) if not k or (h >= max_height or (max_kbps and r >= max_kbps)))
    out = []
    for h, total in RUNGS[first:]:
        total = min(total, max_kbps or total)
        low = total < 3000
        rate = min(fps, 25 if round(fps) in (25, 50) else 29.97) if low else fps
        audio = (384 if total >= 1500 else 192) if low else 640
        if not dolby:
            audio = 192 if not low else 128 if total >= 1000 else 96
        out.append({"height": min(h, max_height) // 2 * 2, "fps": rate, "kbps": total, "audio": audio,
                    "video": video_kbps(total, rate, audio)})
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
    (after a pause) reads at exactly real time and every write waits for it. So `lag` counts the seconds spent waiting that
    brought less than as many seconds of video. A provider or an encoder that is slow makes no write wait, and counts
    nothing. One long wait after steady reading is a pause; long waits with bursts between them are a slow connection
    behind a proxy that passes video on in lumps."""
    LAG = 2.0        # seconds behind before a step down; a player holds about 4 s
    GAP = 0.5        # a longer wait for one write is a pause, or a lump of a slow connection
    PAUSE = 10.0     # longer than this it is always a pause
    HOLD = 60.0      # calm seconds before a step up
    HOLD_MAX = 600.0
    DRAIN = 512 * 1024   # sent before the new encoder's bytes, at the old rate: not judged after a change

    def __init__(self, ladder, step=0, hold=HOLD):
        self.ladder = ladder
        self.step = min(max(int(step), 0), len(ladder) - 1)      # wanted
        self.hold = min(max(float(hold), self.HOLD), self.HOLD_MAX)
        self.sending = None      # the step of the encoder whose output goes out now
        self.drain = 0
        self.trial = False       # the last change was a step up that has not had a calm minute yet
        self.calm = self.last = None
        self.top = None          # newest timestamp sent
        self._clear()

    def _clear(self):
        self.lag = self.ahead = 0.0
        self.since = None        # (time, bytes) of when the lag began
        self.media = self.wall = math.inf   # since the last long wait; the first one counts as a pause (a player that starts)
        self.size = 0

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
        wall, self.last = now - self.last if self.last is not None else took, now
        if self.calm is None:
            self.calm = now
        if took > self.GAP:
            paused = took > self.PAUSE or self.media >= 1 and self.media <= 2 * self.wall
            if paused:                  # no proof of anything: as if it had not been
                self.calm += took
                if self.since:
                    self.since[0] += took
            wait = 0.0 if paused else max(took - self.ahead, 0.0)
            if not paused and self.since is None:     # it began with the last lump
                self.since = [now - took - self.wall, self.size]
            self.media, self.wall, self.size, self.ahead = got, 0.0, size, 0.0
        else:
            wait = 0.98 * took          # a player's clock may run a little slow
            self.media += got
            self.wall += wall
            self.size += size
        if self.sending != self.step or self.drain > 0:
            self.drain -= size
            self.lag, self.since, self.calm = 0.0, None, now
            return False
        lag = self.lag + wait - got
        self.ahead = max(self.ahead + max(-lag, 0.0) - wall, 0.0)
        self.lag = min(max(lag, 0.0), self.LAG + 1)   # at the last step a viewer can be behind for long; that is over at once
        if not self.lag:
            self.since = None
        elif self.since is None:
            self.since = [now - took, 0]
        reads = 0.0                 # what the connection carries, kbps
        if self.since:
            before = now - took - self.since[0]    # without the last wait: what comes in lumps comes after the wait
            if before > 0.5:
                reads = self.since[1] / before
            self.since[1] += size
            reads = max(reads, self.since[1] / max(now - self.since[0], 0.1)) * 0.008
        if self.lag > 0.5:
            self.calm = now
        if self.lag > self.LAG and self.step < len(self.ladder) - 1:
            self.step = next((k for k in range(self.step + 1, len(self.ladder)) if self.ladder[k]["kbps"] <= 0.9 * reads),
                             len(self.ladder) - 1)
            if self.trial:
                self.hold = min(self.hold * 2, self.HOLD_MAX)
            self.trial = False
            return True
        if self.trial and now - self.calm >= self.HOLD:
            self.trial, self.hold = False, self.HOLD
        if self.step and now - self.calm >= self.hold:
            self.step -= 1
            self.trial = True
            return True
        return False
