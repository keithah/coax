"""Finds ads that nobody announced by the captions: on many channels they stop for the whole of a break.

Measured on Dec 27 and 28, 2026 (Disney's and ESPN's channels, NFL Network): the captions stopped in every announced break,
within 3 seconds of its start, or 12 after a host's "we'll be back". Programs are quiet too, so a silence counts as ads only
after a while, sooner when the last words said that a break was coming. An ad with captions of its own is not found.
"""
import re

QUIET = 30.0        # seconds without a caption that are ads: between shows it was 42 once, else 26 at most
HINTED = 8.0        # the same after words that lead to a break
MOST = 300.0        # a longer silence is a program without captions; the longest announced break was 240
TALK = 200          # characters that came before, so that a program with next to no captions is left alone
TEXT_LIMIT = 200    # recent characters kept for the hint search
# Bound checkpoint clocks in seconds. About 17,400 years covers any relative
# caption clock and the full datetime span used by HLS date ranges in admarks.
CHECKPOINT_SECONDS = 1 << 39
STEP = 2.0          # seconds from one picture to the next at most: more is lost video, and nobody knows what was said in it
LATE = 1.0          # seconds until all pictures shown before one have come: they are sent out of order
HINT = re.compile(r"\b(STILL (TO COME|AHEAD)|COMING UP|WE('LL| WILL) BE (RIGHT )?BACK|BE RIGHT BACK|WHEN WE (RETURN|COME BACK)"
                  r"|(BACK|MORE) (RIGHT |JUST )?AFTER THIS|AFTER (THE|THIS|A)( QUICK| SHORT)? BREAK|(IS|ARE|JOINS US|THAT'S|UP) NEXT(?! TO)"
                  r"|STAY (WITH US|TUNED)|DON'T GO (AWAY|ANYWHERE))\b")


def pairs(head):
    """The CEA-608 bytes of the first field in what a picture has ahead of its first slice, without padding."""
    at = head.find(b"GA94\x03")
    if at < 0 or len(head) < at + 7:
        return b""
    d, out = head[at + 7:at + 7 + (head[at + 5] & 31) * 3], b""
    for i in range(0, len(d) - 2, 3):
        if d[i] & 7 == 4 and (d[i + 1] & 127 or d[i + 2] & 127):
            out += d[i + 1:i + 3]
    return out


def words(data):
    """The plain text in them. What moves the captions about is a space."""
    return "".join(chr(data[i] & 127) + chr(data[i + 1] & 127) if data[i] & 127 >= 32 else " " for i in range(0, len(data) - 1, 2)).replace("\0", "")


class Quiet:
    """put() for each picture, in the order they are sent."""

    def __init__(self, kept=None):
        self.now, self.last, self.text, self.count, self.early = 0.0, None, "", 0, []
        if isinstance(kept, (list, tuple)) and len(kept) == 4:
            now, last, text, count = kept
            # A replay can move now below zero or behind the last spoken words.
            if (type(now) in (int, float) and -CHECKPOINT_SECONDS <= now <= CHECKPOINT_SECONDS
                    and (last is None or type(last) in (int, float) and 0 <= last <= CHECKPOINT_SECONDS)
                    and isinstance(text, str) and len(text) <= TEXT_LIMIT
                    and type(count) is int and 0 <= count < 1 << 64):
                self.now, self.last, self.text, self.count = kept

    def keep(self):
        return [round(self.now, 2), self.last and round(self.last, 2), self.text, self.count]

    def put(self, passed, data, back=30.0):
        """passed: seconds since the picture before. back: how far the stream can go back to send something again; further is
        another clock, as at an ad put in, and the silence goes on. Whether this picture is in ads."""
        self.now += passed if -back < passed <= STEP else 0.0
        if data:
            self.early = self.early[-200:] + [(self.now, data)]
        ready = sorted((x for x in self.early if x[0] < self.now - LATE), key=lambda x: x[0])
        if ready:
            self.early = [x for x in self.early if x[0] >= self.now - LATE]
            self.text = (self.text + words(b"".join(x[1] for x in ready)))[-TEXT_LIMIT:]
        said = words(data).strip()
        if said:
            if self.last is not None and self.now - self.last > MOST:
                self.count = 0
            if self.last is not None and self.now - self.last > HINTED:
                self.text = ""      # what led to that break leads to no other
            self.count += len(said)
            self.last = max(self.now, self.last or 0.0)
        if self.last is None or self.count < TALK:
            return False
        return (HINTED if HINT.search(" ".join(self.text.upper().split())) else QUIET) < self.now - self.last < MOST

    def announced(self):
        """This picture is in ads by the channel's own word. When they end, so has the silence: the captions of a live program
        come 5 to 11 seconds after its sound."""
        if self.last is not None:
            if self.now - self.last > MOST:     # a program without captions was on
                self.count = 0
            self.last, self.text = max(self.last, self.now), ""
