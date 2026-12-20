"""Names, times and words for sports games, shared by app.sports and the old event code (app.guide.events, which
imports these back until it is retired). Standard library only, so either side can import it."""

import datetime
import difflib
import functools
import re
import unicodedata
import zoneinfo

GENERIC_HOURS = 3.0          # an event of no known league
PPV_HOURS = 4                # from the start of the main broadcast, including delays
OVERTIME = datetime.timedelta(hours=1)   # a game stays listed this long past its expected end (overtime, delays)
CLOCK_NEAR = datetime.timedelta(minutes=30)    # a name with one team matches a game starting this close to its time

# Zone abbreviations as providers write them. "EST" all year means New York, not a fixed offset: providers never
# switch to "EDT".
ZONES = {
    "ET": "America/New_York", "EST": "America/New_York", "EDT": "America/New_York",
    "CT": "America/Chicago", "CST": "America/Chicago", "CDT": "America/Chicago",
    "MT": "America/Denver", "MST": "America/Denver", "MDT": "America/Denver",
    "PT": "America/Los_Angeles", "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
    "GMT": "UTC", "UTC": "UTC", "UK": "Europe/London", "BST": "Europe/London", "LONDON": "Europe/London",
    "CET": "Europe/Berlin", "CEST": "Europe/Berlin",
}

# A fight card's parts are separate programs too: early prelims, prelims, main card, and a multiview of the card.
CARD_PART = (r"(?:early\s+)?prelim(?:s|inary(?:\s+card)?)?|main\s*card|multi[\s-]?view|weigh[\s-]?ins?"
             r"|press\s+conference|countdown|embedded")
_CARD_PART = re.compile(r"\b(?:%s)\b" % CARD_PART, re.I)
FIGHT_PART = re.compile(r"\b(?:prelims?|preliminar(?:y|ies)|under[\s-]?card|(?:pre|post)[\s-]?fight)\b", re.I)
_SIDES = re.compile(r"\s+(?:vs\.?|v\.?|versus|x|at|@)\s+", re.I)

_STOP = {"the", "fc", "sc", "cf", "afc", "club", "university", "of"}
FUZZY = 0.9     # how alike two words of 5 letters or more must be to count as one misspelled ("Clevland")


def _key(text):
    """Lower case letters and digits only, for comparing names."""
    text = unicodedata.normalize("NFKD", text or "")
    return re.sub(r"[^a-z0-9]+", " ", "".join(c for c in text if not unicodedata.combining(c)).lower()).strip()


def _word_in(word, words, loose):
    """A word is in a name when it is one of its words, the initials of words next to each other ("NY" in "New
    York Jets", "KC"), or, loose, the same word misspelled."""
    if word in words:
        return True
    if 2 <= len(word) <= 3 and word.isalpha() and word in "".join(w[0] for w in words):
        return True
    return loose and len(word) >= 5 and any(
        len(w) >= 5 and difflib.SequenceMatcher(None, word, w).ratio() >= FUZZY for w in words)


@functools.lru_cache(maxsize=8192)
def _team_words(name):
    """Normalize each team once while the index compares it with candidates at several levels."""
    return tuple(w for w in _key(name).split() if w not in _STOP)


def _same_team(ours, theirs, level=1):
    """Level 0: the same words. Level 1: every word of one name is in the other ("Devils" is "New Jersey Devils",
    "NY Jets" is "New York Jets"). Level 2: a word may also be misspelled ("Clevland"). Callers try the levels in
    turn (_hits), so "Kansas State" is Kansas State and not Kansas, and "Kansas" never becomes "Arkansas"."""
    a, b = _team_words(ours or ""), _team_words(theirs or "")
    if not a or not b:
        return False
    if level == 0:
        return set(a) == set(b)
    loose = level == 2
    return all(_word_in(w, b, loose) for w in a) or all(_word_in(w, a, loose) for w in b)


def _zone(config):
    """The zone of coax's Settings (or the host's), UTC when it is not a known zone."""
    from app import tz
    try:
        return zoneinfo.ZoneInfo(tz.effective(config)[0])
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return datetime.timezone.utc


_LEAGUE_LABELS = {
    "english premier league": "EPL", "national football league": "NFL",
    "national hockey league": "NHL", "national basketball association": "NBA",
    "major league baseball": "MLB", "major league soccer": "MLS",
    "women's national basketball association": "WNBA", "game changer wrestling": "GCW",
    "all elite wrestling": "AEW", "ultimate fighting championship": "UFC",
}


def league_label(game):
    league = game.get("league") or {}
    label = (league.get("name") or "").strip()
    key = league.get("key") or ""
    if label.casefold() == "premier league" and ("/england/" in key or key.endswith("/epl")):
        label = "EPL"
    return _LEAGUE_LABELS.get(label.casefold(), label)
