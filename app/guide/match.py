"""Guide matching helpers: filler titles (a channel's own name or a placeholder standing in for a program)."""

import functools
import re

from app import backups

_AMPM = r"[ap]\.?m\.?"
# After "@" a bare hour is a time; after a dash, or alone, it needs a colon or am/pm ("Survivor - 12" is a title).
_TIME_TAIL = re.compile(
    rf"(?:\s*@\s*\d{{1,2}}(?::\d{{2}})?\s*(?:{_AMPM})?"
    rf"|\s*[\-\u2013]\s*(?:\d{{1,2}}:\d{{2}}\s*(?:{_AMPM})?|\d{{1,2}}\s*{_AMPM})"
    rf"|\s+\d{{1,2}}:\d{{2}}\s*(?:{_AMPM})?"
    rf"|\s+\d{{1,2}}\s*{_AMPM})\s*$", re.IGNORECASE)
_PLACEHOLDERS = ("no event scheduled", "no game today")
_UP_NEXT = "up next: "


@functools.lru_cache(maxsize=8192)
def _compact_region(name):
    d = backups.describe(name)
    return d["compact"], d["region"]


def name_keys(names):
    """The (compact, region) pair of each channel name, computed once per channel."""
    return frozenset(k for k in (_compact_region(n) for n in names if n) if k[0])


def is_filler_keys(title, keys):
    """is_filler with the channel's names already reduced by name_keys."""
    text = (title or "").strip()
    low = text.lower()
    if not low:
        return False
    if low in _PLACEHOLDERS or low.startswith(_UP_NEXT):
        return True
    if not keys:
        return False
    return _compact_region(_TIME_TAIL.sub("", text).strip()) in keys


def is_filler(title, names):
    return is_filler_keys(title, name_keys(names))
