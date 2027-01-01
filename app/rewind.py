"""Guide replay limits and live playlist measurements shared by sync and playback."""

import re

MAX_SECONDS = 86400
KEEPS = 600   # seconds of video in a live playlist from which its source is said to rewind (the short ones keep 5 minutes or less)


def guide_depth(seconds, early=False):
    """Keep only meaningful history and never advertise more than the guide holds."""
    return int(min(seconds, MAX_SECONDS)) if early or seconds >= KEEPS else 0


def hls_starts_in_past(text, inherited=False):
    """A nonnegative offset is relative to the beginning. Negative offsets are relative to live."""
    # Direct probing and sync concatenate the master and the chosen variant in that order.
    # The media playlist's own tag wins, even when its offset is negative.
    tags = re.findall(r"(?m)^#EXT-X-START:(.*)$", text)
    return bool(re.search(r"TIME-OFFSET=\d", tags[-1])) if tags else inherited


def hls_history(text):
    """Seconds listed on a live media playlist. Zero for finished, None if no durations were found."""
    if "#EXT-X-ENDLIST" in text:
        return 0
    return sum(float(n) for n in re.findall(r"(?m)^#EXTINF:\s*(\d+(?:\.\d+)?)", text)) or None
