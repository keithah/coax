"""Which Plex station is this channel? Call sign and name propose, the shows decide.

Plex's guide (app.guide.plexguide) has no Gracenote station ids, so a channel is matched to a Plex station in two
steps. Stations.candidates() proposes the stations with the channel's call sign or its cleaned-up name; judge()
keeps the one that lists the same shows at the same time as the channel's own guide does.

Why the second step (measured Dec 8, 2026 against a provider's guide and Plex's eight lineups of one US city): of 70
provider channels with a Plex station of the same name, 20 were another channel (other countries' feeds of the same
network, team and event slots), and East and Pacific feeds share a name too. Their shows tell them apart. The HD
and SD stations of one network list the same shows, so either is right and the first proposed is taken.

A channel with no shows of its own cannot be checked: its one candidate is a suggestion ("unverified"), never a
match. Nothing here reads the network or the disk.
"""

import re
import unicodedata

MAX_CANDIDATES = 6      # stations read for one channel at most (each costs a read of the service per day)
SAME = 0.6              # share of the channel's listed time with the same show at the same time: the same channel
LONGEST = 5 * 3600      # a longer "show" is a placeholder (one block a day with the channel's name)
PREFIX = 6              # titles this long may match as the start of a longer one ("Show" and "Show: Special")

_QUALITY = re.compile(r"\b(hd|fhd|uhd|4k|sd|hevc|h265|raw|backup|east)\b")
_COUNTRY = re.compile(r"^[a-z]{2,3}\s*[:|]\s*")
_BRACKETS = re.compile(r"\(.*?\)|\[.*?\]")
_MARKS = re.compile("[\u02b0-\u02b8\u1d2c-\u1d6a\u1d9c-\u1dbf]+")      # the small raised "Live" and "New" of a provider
_CUT = re.compile(r"\s{2,}|\s:\s|\s--\s")                             # ... and its "Show : Episode"


def _plain(text):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "", text.replace("&", " and "))


def name_key(name):
    """A channel or station name without its country prefix, brackets and quality words."""
    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii").lower()
    text = _BRACKETS.sub(" ", _COUNTRY.sub("", text.strip()))
    return _plain(_QUALITY.sub(" ", text))


def call_key(call_sign):
    """A call sign without its HD or TV ending: Plex lists CNN where Gracenote also has CNNHD."""
    text = re.sub(r"[^A-Z0-9]", "", str(call_sign or "").upper())
    if len(text) > 4:
        text = re.sub(r"(HD|TV|DT\d?)$", "", text)
    return text


def title_key(title):
    text = _MARKS.sub("", _CUT.split(str(title or "").strip())[0])
    return re.sub(r"^the(?=.)", "", _plain(text))


def _alike(a, b):
    if not a or not b:
        return False
    return a == b or (min(len(a), len(b)) >= PREFIX and (a.startswith(b) or b.startswith(a)))


class Stations:
    """Plex's stations ([{"id": grid key, "call_sign", "names": [...]}]) by call sign and by name."""

    def __init__(self, stations):
        self.by_call, self.by_name = {}, {}
        for station in stations or []:
            key = str(station.get("id") or "")
            if not key:
                continue
            call = call_key(station.get("call_sign"))
            if call:
                self.by_call.setdefault(call, set()).add(key)
            for name in list(station.get("names") or []) + [station.get("call_sign")]:
                name = name_key(name)
                if name:
                    self.by_name.setdefault(name, set()).add(key)

    def candidates(self, name, call_sign=""):
        """The grid keys to check for a channel, its call sign's first."""
        out = []
        calls = [call_sign] + ([name] if name and " " not in str(name).strip() else [])
        for call in calls:
            out += sorted(self.by_call.get(call_key(call), ()) if call_key(call) else ())
        out += sorted(self.by_name.get(name_key(name), ()) if name_key(name) else ())
        return list(dict.fromkeys(out))[:MAX_CANDIDATES]


def _judgeable(programs):
    kept = [(p["start"], p["stop"], title_key(p.get("title"))) for p in programs or []
            if p.get("stop", 0) - p.get("start", 0) < LONGEST and p.get("stop", 0) > p.get("start", 0)]
    kept = [p for p in kept if p[2]]
    return kept if len(kept) >= 2 else []


def score(mine, theirs):
    """The share of the channel's listed time (mine) where the station (theirs) lists the same show at the same
    time. None when it cannot be judged: fewer than two real shows on the channel, or none on the station."""
    mine = _judgeable(mine)
    theirs = [(p["start"], p["stop"], title_key(p.get("title")), title_key(p.get("sub"))) for p in theirs or []]
    if not mine or not theirs:
        return None
    total = same = 0
    for start, stop, title in mine:
        total += stop - start
        shared = sum(max(0, min(stop, b) - max(start, a)) for a, b, t, sub in theirs
                     if _alike(title, t) or _alike(title, sub))
        same += min(shared, stop - start)
    return same / total


def judge(mine, candidates, listings):
    """(verdict, grid key, share) for a channel's own programs against its candidates' (listings: {key: programs}).

    "same": that station lists the channel's shows (the first candidate among equals).
    "different": the shows could be compared and no candidate has them; no station.
    "unverified": nothing to compare; the station is the only candidate, else none. A suggestion, never a match.
    "none": no candidates.
    """
    if not candidates:
        return "none", "", None
    best, station = None, ""
    for key in candidates:
        share = score(mine, listings.get(key))
        if share is not None and (best is None or share > best):
            best, station = share, key
    if best is None:
        return "unverified", candidates[0] if len(candidates) == 1 else "", None
    if best >= SAME:
        return "same", station, best
    return "different", "", best
