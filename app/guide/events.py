"""Guide entries for event channels, read from the stream's own name and matched to Channels DVR's guide.

Providers carry live sports and other events on numbered channels that exist for one event at a time. The
channel is called "NHL 01: New Jersey Devils vs. Vegas Golden Knights @ 30 Oct 06:00 PM ET" today and
"NHL 01: NO EVENT" or another game tomorrow. These channels have no Gracenote station and rarely a useful XMLTV
entry, so Channels DVR shows them blank and nothing on them can be recorded.

For a channel with no guide of its own, coax reads the name its main stream has in the provider's catalog right
now. When that name is an event, the lineup's XMLTV gets an airing for it; when it says nothing is on, a "No event
scheduled" block. Any other name is left alone, so a normal channel never changes.

A game is then looked up in Channels DVR's own Gracenote guide (GET /dvr/guide/airings/<series id>, the upcoming
airings of one series on the user's sources; the series ids in SERIES were checked against Channels DVR). When the
same two teams play there at the time the name gives, the airing takes Gracenote's title, matchup, description,
picture, start and end. That also places a name with a time but no day ("NFL | 02 - 1pm Ravens at Bills"): the
day comes from Gracenote, never from a guess. The teams Gracenote names there give the Gracenote team ids of
games it does not list (an out-of-market game only the provider carries). A streaming game no TV guide lists
(ESPN+, Peacock, ...) is looked up on ESPN's public scoreboards, and team logos come from ESPN's team lists.

The approach and the Channels DVR details come from epg3r by Jon Maddox (https://github.com/maddox/epg3r).
No code was copied: these ideas from his Go code are reimplemented here in coax's own terms (the README's
Credits list them all):
  * Reading a slot name alone: the label, then the date, time and zone, then trailing notes, each piece on its
    own. What "nothing on" looks like (NO EVENT, TBD, an empty slot, a 2060-2099 sentinel date), and a "No event
    scheduled" block for it: an empty guide cell looks broken rather than empty.
  * "EST" all year means New York (providers never write "EDT"); a numeric date with a month over 12 is
    day-first; a date with no year takes the year nearest today.
  * The episode-num value starts with "episode/". Channels DVR uses such a value as the airing's identity
    whatever its system attribute says; any other episode-num is ignored and the sub-title decides. The id is
    the same on every channel carrying the event, so Channels DVR records it once.
  * The identity is the day (read in one zone, coax's) and the sides of a matchup in sorted order, never the
    minute: "A vs B" and "B at A" are one game, and a provider moving 7:00 to 7:05 is not a new one. Feed notes
    (Home, Away, In-Arena, "Panthers Broadcast") are the same game.
  * Airings are marked live and new, HDTV, with the "Sports event" and "Sports" categories, so Channels DVR
    files them as sports and passes that record only new airings see them; team ids go in
    <team-id system="tms">.
  * A time with no day is not evidence of a day: providers keep a game's name on a channel long after it
    ended, and reading it as today puts last night's game on tonight. Such a name gets an airing only when the
    Gracenote guide has that game at that time of day (that placement is coax's own).
  * A "start: ... stop: ..." window states no zone (epg3r found one provider's five hours off the others' for
    the same games) and its stop is the provider's block length, not the game's end, so it is never read. coax
    goes one step further: no time that names no zone ("19:30", "2026-10-30 13:00:00") is read as a date,
    because a guessed zone puts the airing, and its recording, hours off. The exception is a slot event group,
    whose user names the zone its slots are on: there such times, and a window's start, are read in it (parse).
  * League airing titles like Gracenote's, each league's Gracenote series, and game lengths per league (NFL
    3 h 30 min, NBA 3 h, ...), from epg3r's league table (the only data taken from epg3r; its team roster is
    not used). An airing read from a name starts 15 minutes early.
  * Team logos from ESPN's public logo server.
"""

import collections
import datetime
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
import unicodedata
import urllib.error
import xml.etree.ElementTree as ET
import zoneinfo

from app.sports.common import (CARD_PART, CLOCK_NEAR, FIGHT_PART, GENERIC_HOURS, OVERTIME, PPV_HOURS, ZONES,  # noqa: F401
                               _CARD_PART, _SIDES, _STOP, _key, _same_team, _zone)
from app.sports.guide import card_parts

log = logging.getLogger("coax.guide.events")

START_PAD = datetime.timedelta(minutes=15)   # a game read from a name or ESPN starts this early (pregame, early starts)
MAX_AIRING_SECONDS = 7 * 86400   # discard implausible durations from guide listings
FILLER_HOURS = 24            # a block with nothing on covers this much from the hour it was built in
FAR_DAYS = 30                # a date further than this from today is a sentinel ("2098 12 31"), not an event
ROLL_HOURS = 12              # a bare time already over when its name appeared is the next day's, if this near

# League words in slot labels, with what Gracenote calls their airings, the genre, and how long a game runs.
LEAGUES = {
    "NFL": ("NFL Football", "Football", 3.5),
    "MLB": ("MLB Baseball", "Baseball", 3.5),
    "NBA": ("NBA Basketball", "Basketball", 3.0),
    "NHL": ("NHL Hockey", "Hockey", 3.0),
    "WNBA": ("WNBA Basketball", "Basketball", 2.5),
    "MLS": ("MLS Soccer", "Soccer", 2.0),
    "NCAAF": ("College Football", "Football", 3.75),
    "NCAAB": ("College Basketball", "Basketball", 2.5),
    "NCAAM": ("College Basketball", "Basketball", 2.5),
    "NCAAMB": ("College Basketball", "Basketball", 2.5),
    "NCAAW": ("College Women's Basketball", "Basketball", 2.5),
    "NCAAWB": ("College Women's Basketball", "Basketball", 2.5),
}
CATEGORIES = ("Sports event", "Sports")

# The Gracenote series that holds each league's games, as Channels DVR lists them (/dvr/guide/airings/<id> answers
# "NFL Football", "NHL Hockey", ...). Public Gracenote ids, checked against Channels DVR's guide.
SERIES = {
    "NFL": "191277", "MLB": "191273", "NBA": "191276", "NHL": "191278", "WNBA": "191289", "MLS": "191274",
    "NCAAF": "191261", "NCAAB": "191260", "NCAAM": "191260", "NCAAMB": "191260", "NCAAW": "191292",
    "NCAAWB": "191292",
}
MATCH_HOURS = 2          # a dated name matches a Gracenote airing that starts this close to its time
CLOCK_MINUTES = 30       # a time with no day matches an airing within this of it, in a US zone
AHEAD_DAYS = 8           # how far ahead a time with no day looks for its game
US_ZONES = ("America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles")
LOOKUP_SECONDS = 60      # Channels DVR's guide, and ESPN's scoreboards, each get at most this long per guide rebuild
ESPN_AHEAD_DAYS = 3      # scoreboards are asked only for games from 6 hours ago to this many days ahead


def clock():
    """Now, in UTC. Tests replace it."""
    return datetime.datetime.now(datetime.timezone.utc)

# ESPN's public team lists, for team logos: https://site.api.espn.com/apis/site/v2/sports/<path>/teams
ESPN_PATHS = {
    "NFL": "football/nfl", "MLB": "baseball/mlb", "NBA": "basketball/nba", "NHL": "hockey/nhl",
    "WNBA": "basketball/wnba", "MLS": "soccer/usa.1", "NCAAF": "football/college-football",
    "NCAAB": "basketball/mens-college-basketball", "NCAAM": "basketball/mens-college-basketball",
    "NCAAMB": "basketball/mens-college-basketball", "NCAAW": "basketball/womens-college-basketball",
    "NCAAWB": "basketball/womens-college-basketball",
}
ESPN_TEAMS = "https://site.api.espn.com/apis/site/v2/sports/%s/teams?limit=1000"
ESPN_LEAGUE_LOGO = "https://a.espncdn.com/i/teamlogos/leagues/500/%s.png"   # nfl, mlb, nba, nhl, wnba, mls
ESPN_DAYS = 7            # team lists change a few times a year; kept on disk this long
# ESPN's public scoreboards list games by league whoever streams them (ESPN+, SECN+, Peacock, ...): asked, one day at
# a time, only for a game in a slot of no known league that Channels DVR's guide does not have.
ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/%s/scoreboard?dates=%s&limit=500"
ESPN_BOARDS = (
    "football/college-football", "basketball/mens-college-basketball", "basketball/womens-college-basketball",
    "volleyball/womens-college-volleyball", "soccer/usa.ncaa.m.1", "soccer/usa.ncaa.w.1", "hockey/mens-college-hockey",
    "hockey/womens-college-hockey", "field-hockey/womens-college-field-hockey", "baseball/college-baseball",
    "baseball/college-softball", "lacrosse/mens-college-lacrosse", "lacrosse/womens-college-lacrosse",
    "football/nfl", "basketball/nba", "basketball/wnba", "hockey/nhl", "baseball/mlb", "soccer/usa.1",
    "soccer/usa.nwsl", "soccer/usa.usl.1", "soccer/eng.1", "soccer/eng.2", "soccer/eng.w.1", "soccer/esp.1", "soccer/ger.1",
    "soccer/ger.2", "soccer/ita.1", "soccer/fra.1", "soccer/mex.1", "soccer/aus.1", "soccer/uefa.champions",
    "soccer/uefa.europa", "soccer/uefa.europa.conf", "mma/ufc",
)
SPORTS = {"mma": "Mixed martial arts", "field-hockey": "Field hockey"}

MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                      "nov", "dec"), 1)}

_MON = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?"
        r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?")
_WDAY = (r"(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?"
         r"|sun(?:day)?)\b\.?,?")
# "7pm London Knights" starts the team name. Accept London at the end, before a closing parenthesis,
# or before the stop field of a time window.
_ZONE = r"(?:%s|London(?=\s*(?:\)|stop\s*:|$)))" % "|".join(sorted(ZONES.keys() - {"LONDON"}, key=len, reverse=True))

# The slot label: an optional country ("USA | "), a label of up to four words ("NHL", "ESPN+", "DAZN US"), the
# slot number, then ":" or "|" or " - ". "NFL  | 02 - 1pm Ravens at Bills" and "NHL 01: ..." both read.
# "US (Peacock 002) | ..." puts the label in parentheses.
# A package can have two names ("SEC+ / ACC extra") or a separate plus sign ("The MW +").
_LABEL = r"(?P<label>[A-Za-z][\w+&'.]*(?:\s+(?:/\s+)?[A-Za-z][\w+&'.]*){0,3}?(?:\s+\+)?)"
SLOT = re.compile(r"^(?:[A-Z]{2,4}\s*[|:]\s*|[A-Z]{2,4}\s+(?=\())?\(?" + _LABEL + r"\s*\|?\s*"
                  r"(?P<num>\d{1,3}|4k)\s*\)?\s*(?::|\||\s-(?=\s|$))\s*(?P<rest>.*)$", re.I)
# The label last: "NEXT | TEMPLE VS. EAST CAROLINA | Fri 30 Oct 12:00 EDT (US) | 8K EXCLUSIVE | US: ESPN+ PPV 13".
TRAIL_SLOT = re.compile(r"^(?:[A-Z]{2,4}\s*:\s*)?" + _LABEL + r"\s+(?P<num>\d{1,3})$")
_STATUS = re.compile(r"^(?:live|next|end|ended|upcoming|soon|replay)$", re.I)
_QUALITY = re.compile(r"^(?:(?:\d+k|[fu]?hd|sd|raw|hevc|vip|exclusive|all|multi|\d{3,4}p)\s*)+$", re.I)
PLACEHOLDER = re.compile(r"^(?:no (?:scheduled )?(?:events?|games?|match(?:es)?|streams?)(?: scheduled| today)?|"
                         r"offline|off ?air|not scheduled|no schedule|tba|tbd|to be announced|coming soon|"
                         r"stand ?by|(?:channel |event |stream )?will be updated.*|24/7)\.?$", re.I)
# In a slot group, a label and number with nothing after ("PPV 07", "EVENT 26", "ESPN+ 12") is an empty slot when
# the number is padded, the label says nothing, or the label numbers the group's slots (slot_labels). "UFC 323",
# "Super Bowl 60" and "Formula 1" are events.
BARE_SLOT = re.compile(r"^" + _LABEL + r"\s*\(?(?P<num>\d{1,3})\)?$", re.I)
_PLAIN_LABEL = re.compile(r"^(?:events?|ppv|live|stream|channel)(?:\s+(?:events?|ppv|live|stream|channel))?$", re.I)
SLOT_LABEL_MIN = 5     # a label numbering this many streams of a group (1 or 2 digits) is its slots' label
SENTINEL = re.compile(r"^\(?\s*20[6-9]\d\b[^()]*\)?$")   # "(2098 12 31 08:00:17)": nothing scheduled
WINDOW = re.compile(r"\bstart:\s*(?P<y>\d{4})[ -](?P<mo>\d{2})[ -](?P<d>\d{2})\b"
                    r"(?:[ T]+(?P<h>\d{1,2}):(?P<mi>\d{2})(?::\d{2})?(?:\s*\(?(?P<tz>%s)\b\)?)?)?" % _ZONE, re.I)
_DATE = (r"(?:(?P<d1>\d{1,2})(?:st|nd|rd|th)?\s+(?P<m1>%(mon)s)|(?P<m2>%(mon)s)\s+(?P<d2>\d{1,2})(?:st|nd|rd|th)?"
         r"|(?P<y3>\d{4})[ -](?P<m3>\d{2})[ -](?P<d3>\d{2})|(?P<m4>\d{1,2})[./-](?P<d4>\d{1,2})"
         r"(?:[./-](?P<y4>\d{2,4}))?)(?:,?\s+(?P<y>\d{4}))?") % {"mon": _MON}
_TIME = (r"(?:(?P<h>\d{1,2})(?::(?P<mi>\d{2}))?\s*(?P<ap>[ap])\.?m\.?|(?P<h24>\d{1,2}):(?P<mi24>\d{2})(?::\d{2})?)"
         r"(?:\s*\(?(?P<tz>%s)\)?)?") % _ZONE
# A date and a time at the end of the name, in the arrangements providers use: "@ 30 Oct 06:00 PM ET",
# "@ Oct 30 4:55AM ET", "(09/13) 1:00PM ET", "| 09/03 07:00PM", "(Sunday 09.08 1:00 PM ET)".
SCHEDULE = re.compile(r"^(?P<body>.*?)\s*(?:[@|,-]\s*)?\(?(?:%(wd)s\s+)?%(date)s\)?\s*(?:%(wd)s\s+)?[,@|-]?\s*"
                      r"\(?%(time)s\)?\s*$" % {"wd": _WDAY, "date": _DATE, "time": _TIME}, re.I)
_TRAIL_PAREN = re.compile(r"\s*\(([^()]*)\)\s*$")
_TRAIL_DASH = re.compile(r"\s+[-|]\s+([^-|()@]+?)\s*$")   # "... 08:15 PM ET - Special Feed"
# Trailing notes that make it another event rather than another feed of the same one: a language (a Spanish
# broadcast is not the English one), a women's or men's game, game 2 of a doubleheader. Other notes ("Panthers
# Broadcast", "In-Arena", "FOX") name a feed, and every feed shares one listing.
LANGUAGE = (r"espa[nñ]ol|spanish|french|fran[cç]ais|portugu[eê]se?|portugu[eê]s|deutsch|german|italiano|italian|"
            r"arabic")
DISTINCT = re.compile(r"\b(?:w|m|women|men|women's|men's|womens|mens|game\s*\d+|%s|%s)\b" % (CARD_PART, LANGUAGE),
                      re.I)
_LANGUAGE = re.compile(r"\b(?:%s)\b" % LANGUAGE, re.I)


def _distinct_notes(notes):
    """The notes that make another program, as id parts. A note with a card part keeps its distinct words only
    ("(ESPN+ Main Card)" and "(Main Card)" are one main card on two feeds; "(Spanish Main Card)" and "(Women's Main
    Card)" are others); any other note counts whole ("Women's Singles Final" and "Women's Doubles Final" are two
    events)."""
    out = set()
    for n in notes:
        if not DISTINCT.search(n):
            continue
        if _CARD_PART.search(n):
            out.add(" ".join(sorted({_key(m.group(0)) for m in DISTINCT.finditer(n)})))   # in any order
        else:
            out.add(_key(n))
    return sorted(out)
# A time of day with no date: "1pm Ravens at Bills", "SNF 8:20pm Eagles at Commanders", "Phillies vs Marlins 7:05 PM".
_CLOCK = r"(?P<h>\d{1,2})(?::(?P<mi>\d{2}))?\s*(?P<ap>[ap])\.?m\.?(?:\s*\(?(?P<tz>%s)\)?)?" % _ZONE
_NIGHT = r"(?:(?:snf|mnf|tnf|sunday night|monday night|thursday night)\s+)?"
CLOCK_FIRST = re.compile(r"^%s%s\s+%s(?P<body>.+)$" % (_NIGHT, _CLOCK, _NIGHT), re.I)
CLOCK_LAST = re.compile(r"^(?P<body>.+?)\s*[@|,-]?\s*%s\s*$" % _CLOCK, re.I)
# The same on a 24-hour clock, read only in an event group: "19:30 Snowball Derby", "Snowball Derby 07:05 PT".
_CLOCK24 = r"(?P<h>\d{1,2}):(?P<mi>\d{2})(?::\d{2})?(?:\s*\(?(?P<tz>%s)\)?)?" % _ZONE
CLOCK24_FIRST = re.compile(r"^%s%s\s+%s(?P<body>.+)$" % (_NIGHT, _CLOCK24, _NIGHT), re.I)
CLOCK24_LAST = re.compile(r"^(?P<body>.+?)\s*[@|,-]?\s*%s\s*$" % _CLOCK24, re.I)
_CLOCK_ONLY = (re.compile(r"^%s$" % _CLOCK, re.I), re.compile(r"^%s$" % _CLOCK24, re.I))
_ALT_CAST = re.compile(r"\b(?:alt(?:ernate)?\s*cast|simulcast|megacast|manningcast|prime vision)\b", re.I)
_LEAD_DATE = re.compile(r"^(?:%s\s+)?\d{1,2}/\d{1,2}\s+-\s+" % _WDAY, re.I)


def _clean(name):
    text = "".join(ch for ch in unicodedata.normalize("NFKC", name or "") if ch not in "\u200b\u2069\ufeff")
    text = re.sub(r"[\u2010-\u2015]", "-", text)
    return re.sub(r"\s+", " ", text).strip()




def _year(month, day, today):
    """The year that puts month/day nearest today (a January game listed in December is next year's)."""
    best = None
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            when = datetime.date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((when - today).days) < abs((best - today).days):
            best = when
    return best


def _wall(date, hour, minute, tz):
    """A wall-clock time in tz as an aware datetime. A time the spring-forward clocks skip does not exist:
    combine() would silently read it an hour late (2:30am becomes 3:30am EDT, airing an hour behind the
    kickoff). Step forward to the first minute that exists, as browse.start_of does. A repeated fall-back
    time keeps fold 0 (the first one), which the round-trip accepts unchanged."""
    wall = datetime.datetime.combine(date, datetime.time(hour, minute))
    for _ in range(180):
        at = wall.replace(tzinfo=tz)
        if datetime.datetime.fromtimestamp(at.timestamp(), tz).replace(tzinfo=None) == wall:
            return at
        wall += datetime.timedelta(minutes=1)
    return wall.replace(tzinfo=tz)


def _when(m, now, group_zone=None):
    """The kickoff a SCHEDULE match names, as an aware datetime, or None when it states no zone or is not a real
    date. In an event group a time with no zone is on the group's clock (group_zone)."""
    g = m.groupdict()
    if g.get("tz"):
        tz = zoneinfo.ZoneInfo(ZONES[g["tz"].upper()])
    elif group_zone is not None:
        tz = group_zone
    else:
        return None   # the numbers alone do not say which clock they are on; a guessed zone misses the game
    today = now.astimezone(tz).date()
    try:
        if g["m1"] or g["m2"]:
            month, day = MONTHS[(g["m1"] or g["m2"]).lower()[:3]], int(g["d1"] or g["d2"])
            year = g["y"]
        elif g["y3"]:
            month, day, year = int(g["m3"]), int(g["d3"]), g["y3"]
        else:
            month, day = int(g["m4"]), int(g["d4"])
            if month > 12 >= day:     # a day-first feed
                month, day = day, month
            year = g["y4"] or g["y"]
        if year:
            year = int(year) + (2000 if int(year) < 100 else 0)
            date = datetime.date(year, month, day)
        else:
            date = _year(month, day, today)
        if g["h"] is not None:
            if int(g["h"]) > 12:
                return None
            hour, minute = int(g["h"]) % 12 + (12 if g["ap"].lower() == "p" else 0), int(g["mi"] or 0)
        else:
            hour, minute = int(g["h24"]), int(g["mi24"])
        when = _wall(date, hour, minute, tz)
    except (ValueError, TypeError, KeyError):
        return None
    if date is None or abs((date - today).days) > FAR_DAYS:
        return None
    return when


def _league(label):
    """The league is the whole label, after a country ("USA NBA"); "MLS NEXT Pro" is not MLS."""
    words = label.upper().split()
    words = words[1:] if len(words) == 2 and words[0] in ("US", "USA", "CA", "CAN", "UK") else words
    return words[0] if len(words) == 1 and words[0] in LEAGUES else ""


# A provider's run-together channel tag at the front of an event name, written out.
_TAGS = {"cbssportshq": "CBS Sports HQ"}
_LEAD_TAG = re.compile(r"^(?P<tag>[^:|]{2,20}?):\s+(?P<rest>.+)$")


def _tidy(body):
    """"cbssportshq: Just Football" reads "CBS Sports HQ: Just Football"; "UFC: UFC 335" reads "UFC 335" (a
    leading tag the rest of the name already says)."""
    m = _LEAD_TAG.match(body)
    if not m:
        return body
    tag, rest = m.group("tag").strip(), m.group("rest")
    if _key(tag) and re.search(r"\b%s\b" % re.escape(_key(tag)), _key(rest)):
        return rest
    full = _TAGS.get(tag.lower())
    return full + ": " + rest if full else body


def _peel_notes(body, notes):
    while True:
        p = _TRAIL_PAREN.search(body)
        if not p or p.start() == 0:
            return _tidy(body)
        notes.insert(0, p.group(1).strip())
        body = body[:p.start()].strip()


def _identity(league, label, day, body, notes, game=""):
    """One id per event: the league (or label), the day in coax's zone, the sides in sorted order (or the name),
    the notes that make it a different event, and the schedule's game id when there is one (two games of a
    doubleheader share everything else)."""
    sides = sorted(_key(side) for side in _SIDES.split(body)) if _SIDES.search(body) else [_key(body)]
    other = _distinct_notes(notes)
    key = "|".join([league or _key(label), day.isoformat()] + sides + other + (["game:" + game] if game else []))
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _sides(body):
    parts = _SIDES.split(body, maxsplit=1)
    return [part.strip() for part in parts] if len(parts) == 2 and all(p.strip() for p in parts) else []


def parse(name, zone, now, group_zone=None, day=None, seen=None, slot_labels=()):
    """What a stream's name says is on.

    Returns None for a name that is not an event channel's, {"kind": "idle", ...} for one that says nothing is
    on, {"kind": "event", "label", "slot", "event", "sides", "notes", "league", "start", "key"} for an event with
    a date, a time and a zone, or {"kind": "undated", ..., "clock": (hour, minute), "tz"} for a matchup with a time
    of day and no date (it gets an airing only when Channels DVR's guide places it). Any other slot name returns
    None: it gets no airing.

    group_zone (a ZoneInfo) is given only for a slot event group, whose user said which clock its names are on.
    Then a time that names no zone is read in it: a time of day alone is an event on day (a datetime.date, default
    now's date in group_zone), a date and time is that moment, a "start: ... stop:" window starts at its start (its
    stop is ignored). A name's own zone still wins. A slot name that is not idle and has no time to read is
    {"kind": "untimed", "label", "slot", "league", "event", "notes"}: something is on, when is unknown.
    seen (an aware datetime) is when the name first appeared: a time of day already over by then, whose next-day
    start is at most ROLL_HOURS after it, is the next day's ("1am" seen at 10pm is tonight's 1am).
    """
    name = _clean(name)
    if group_zone is not None:
        if PLACEHOLDER.match(name):
            return {"label": "", "slot": "", "league": None, "kind": "idle"}   # "24/7" or "NO EVENT" as the whole name
        bare = BARE_SLOT.match(name[1:-1].strip() if name[:1] == "[" and name[-1:] == "]" else name)   # "[PPV EVENT 37]"
        if bare:
            label, num = bare.group("label").strip(), bare.group("num")
            if num.startswith("0") or _PLAIN_LABEL.match(label) or (len(num) <= 2 and label.lower() in slot_labels):
                return {"label": label, "slot": num, "league": _league(label), "kind": "idle"}
    m = SLOT.match(name)
    if m:
        label, slot, rest = m.group("label").strip(), m.group("num"), m.group("rest").strip(" -|:")
    else:
        segs = [seg.strip() for seg in name.split("|")]
        m = TRAIL_SLOT.match(segs[-1]) if len(segs) >= 3 else None
        if not m:
            return None
        segs = segs[1:-1] if _STATUS.match(segs[0]) else segs[:-1]
        label, slot = m.group("label").strip(), m.group("num")
        rest = " | ".join(seg for seg in segs if seg and not _QUALITY.match(seg))
    base = {"label": label, "slot": slot, "league": _league(label)}
    if not rest or PLACEHOLDER.match(rest) or SENTINEL.match(rest):
        return dict(base, kind="idle")
    w = WINDOW.search(rest)
    if w:
        return _window(base, rest, w, zone, now, group_zone) if group_zone is not None else None
    notes = []
    s = SCHEDULE.match(rest)
    while not s and len(notes) < 3:
        # "@ 7 Dec 08:15 PM ET - Special Feed": a dashed note, only when a schedule ends just before it.
        d = _TRAIL_DASH.search(rest)
        if d and SCHEDULE.match(rest[:d.start()]):
            notes.insert(0, d.group(1).strip())
            rest = rest[:d.start()].strip()
            s = SCHEDULE.match(rest)
            break
        # "(09.08 1:00 PM ET) (FOX)": a note after the schedule.
        p = _TRAIL_PAREN.search(rest)
        if not p or p.start() == 0:
            break
        notes.insert(0, p.group(1).strip())
        rest = rest[:p.start()].strip()
        s = SCHEDULE.match(rest)
    if not s:
        if group_zone is not None:
            return _bare(base, rest, notes, zone, now, group_zone, day, seen)
        return _undated(base, rest, notes)
    start = _when(s, now, group_zone)
    if start is None:
        return None
    body = _LEAD_DATE.sub("", _peel_notes(s.group("body").strip(" -|:@"), notes)).strip()
    if not body:
        return None
    return dict(base, kind="event", event=body, sides=_sides(body), notes=notes, start=start,
                key=_identity(base["league"], label, start.astimezone(zone).date(), body, notes))


def _event(base, body, notes, start, zone):
    return dict(base, kind="event", event=body, sides=_sides(body), notes=notes, start=start,
                key=_identity(base["league"], base["label"], start.astimezone(zone).date(), body, notes))


def _untimed(base, rest, notes):
    body = _peel_notes(rest.strip(" -|:@"), notes)
    return dict(base, kind="untimed", event=body, notes=notes) if body else None


def _window(base, rest, w, zone, now, group_zone):
    """A "start: ... stop: ..." name in an event group: the start, on its own clock if it names one, else the
    group's."""
    notes = []
    body = _LEAD_DATE.sub("", _peel_notes(rest[:w.start()].strip(" -|:@"), notes)).strip()
    if w.group("h") is None:
        return _untimed(base, body, notes)
    tz = zoneinfo.ZoneInfo(ZONES[w.group("tz").upper()]) if w.group("tz") else group_zone
    try:
        start = _wall(datetime.date(int(w.group("y")), int(w.group("mo")), int(w.group("d"))),
                      int(w.group("h")), int(w.group("mi")), tz)
    except ValueError:
        return None
    if not body or abs((start.date() - now.astimezone(tz).date()).days) > FAR_DAYS:
        return None
    return _event(base, body, notes, start, zone)


def _bare(base, rest, notes, zone, now, group_zone, day, seen=None):
    """A name with no date in an event group: a time of day (12- or 24-hour) is an event on day, on the name's own
    clock if it names one, else the group's. A time with no name is None. No time at all is "untimed". An ambiguous or skipped local time (a DST change)
    takes fold 0. With seen (when the name first appeared), a time that had already ended by then is the next
    day's when that start is at most ROLL_HOURS after seen: providers post a late-night card in the evening. A time
    further off stays on day (a name left up from an event already over)."""
    if any(c.match(rest) for c in _CLOCK_ONLY):
        return None    # a time and no name
    m = None
    for first, last in ((CLOCK_FIRST, CLOCK_LAST), (CLOCK24_FIRST, CLOCK24_LAST)):
        m = first.match(rest) or last.match(rest)
        if m and m.re is last and rest[m.start("h") - 1].isdigit():
            m = None   # "Game 110:30am" is not a time of 0:30
        if m:
            break
    if m is None:
        return _untimed(base, rest, notes)
    hour, minute = int(m.group("h")), int(m.group("mi") or 0)
    if "ap" in m.re.groupindex:
        if hour > 12:
            return _untimed(base, rest, notes)
        hour = hour % 12 + (12 if m.group("ap").lower() == "p" else 0)
    if hour > 23 or minute > 59:
        return _untimed(base, rest, notes)
    body = _peel_notes(m.group("body").strip(" -|:@"), notes)
    if not body:
        return None
    named = bool(m.group("tz"))
    tz = zoneinfo.ZoneInfo(ZONES[m.group("tz").upper()]) if named else group_zone
    if named and tz.key != group_zone.key:
        # The name states its own clock: the day is that clock's day (seen's moment in it, else the stored
        # first-seen day read at noon in the group zone and converted, else now's), not the group zone's,
        # which is a day off whenever the two clocks straddle midnight differently. The stored day must not
        # be discarded when no moment was kept (an entry from before moments, or an unreadable names file):
        # a leftover name first seen days ago would otherwise re-date to today and list as a new event.
        if seen is not None:
            day = seen.astimezone(tz).date()
        elif day is not None:
            day = datetime.datetime.combine(day, datetime.time(12), group_zone).astimezone(tz).date()
        else:
            day = now.astimezone(tz).date()
    else:
        day = day or now.astimezone(group_zone).date()
    start = _wall(day, hour, minute, tz)
    if seen is not None:
        hours = LEAGUES[base["league"]][2] if base.get("league") in LEAGUES else GENERIC_HOURS
        later = _wall(day + datetime.timedelta(days=1), hour, minute, tz)
        if start + datetime.timedelta(hours=hours) <= seen and later - seen <= datetime.timedelta(hours=ROLL_HOURS):
            start = later
    return _event(base, body, notes, start, zone)


def _undated(base, rest, notes):
    m = CLOCK_FIRST.match(rest) or CLOCK_LAST.match(rest)
    if not m or int(m.group("h")) > 12:
        return None
    body = _peel_notes(m.group("body").strip(" -|:@"), notes)
    sides = _sides(body)
    if not sides:
        return None
    clock = (int(m.group("h")) % 12 + (12 if m.group("ap").lower() == "p" else 0), int(m.group("mi") or 0))
    key = hashlib.sha1("|".join([base["league"] or _key(base["label"]), "%02d:%02d" % clock]
                                + sorted(_key(x) for x in sides)).encode("utf-8")).hexdigest()[:16]
    return dict(base, kind="undated", event=body, sides=sides, notes=notes, clock=clock,
                tz=(m.group("tz") or "").upper(), key=key)


# ----------------------------------------------------------------------
# Channels DVR's Gracenote guide
# ----------------------------------------------------------------------



def _tokens(text):
    return set(_key(text).split()) - _STOP








def _same_game(sides, teams, level=1):
    if len(sides) != 2 or len(teams) != 2:
        return False
    (a, b), (x, y) = sides, [t[0] for t in teams]
    return ((_same_team(a, x, level) and _same_team(b, y, level))
            or (_same_team(a, y, level) and _same_team(b, x, level)))


def _hits(match):
    """match(level) for the closest level that finds anything: the same name, then a shorter one, then a
    misspelled one."""
    return match(0) or match(1) or match(2)


SPORTSDB_RETRY = 24 * 3600  # a name TheSportsDB did not know is asked again after this long
SPORTSDB_RECHECK = 6 * 3600  # a card near its start can get new opponents, venue or artwork
SPORTSDB_NAMES = 6          # new names asked per guide rebuild: the free key allows about 30 requests a minute
SPORTSDB_AGAIN = 2          # repeat lookups per source, counted apart from new names or pages
SPORTSDB_KEPT = 3 * 86400   # an answer is kept this long after it was last wanted
_SPORTSDB_LOCK = threading.Lock()
_NOT_A_NAME = {"v", "vs", "at", "the", "and", "hd", "live"}


class Sportsdb:
    """TheSportsDB's listing of an event no league source knows (a boxing card, a fight night): its description,
    picture and venue. Only with a key in Settings, only on the full guide rebuild, at most SPORTSDB_NAMES new names
    per rebuild, each asked by name, by its leading words up to a number ("ONE Friday Fights 182") and in that
    day's Fighting list. Answers and misses are kept in cache/sportsdb-events.json, which every other reader uses
    as it is. A listing counts only when it is the one listing within 36 hours of the name's time whose words hold
    the name's (Fury v Joshua, Tyson Fury vs Anthony Joshua; a name with neither two sides nor a number, such as
    Fight Night, is never matched that way) or are all in it. The key is never logged."""

    def __init__(self, key="", offline=False, get_json=None, clean=None):
        self.clean = clean or (lambda text: "" if "://" in text else text)    # Logins.text: no address, no login
        self.key, self.offline, self.get_json = str(key or "").strip(), offline or not str(key or "").strip(), get_json
        self._asked, self._again, self._down, self._kept = 0, 0, False, None
        self._rechecks = 0     # known listings leave at least one of SPORTSDB_AGAIN for a miss

    @staticmethod
    def _path():
        from app import guide
        return os.path.join(guide.cache_dir(), "sportsdb-events.json")

    def _load(self):
        if self._kept is None:
            try:
                with open(self._path(), encoding="utf-8") as f:
                    self._kept = json.load(f)
                if not isinstance(self._kept, dict):
                    raise ValueError("not an object")
            except FileNotFoundError:
                self._kept = {}
            except (OSError, ValueError) as exc:
                log.warning("could not read the kept TheSportsDB events (%s); starting fresh", exc)
                self._kept = {}
        return self._kept

    @staticmethod
    def _words(name):
        return frozenset(_key(name).split()) - _NOT_A_NAME

    def _fits(self, name, when, e):
        mine, theirs = self._words(name), self._words(e.get("strEvent") or "")
        try:
            at = datetime.datetime.fromisoformat(str(e.get("strTimestamp") or e.get("dateEvent") or ""))
        except ValueError:
            return False
        at = at if at.tzinfo else at.replace(tzinfo=datetime.timezone.utc)
        # A short name inside a longer listing must say which event it is: two sides or a number.
        exact = len(_sides(re.sub(r"\bv\b\.?", "vs", name, flags=re.I))) == 2 or any(w.isdigit() for w in mine)
        return (len(mine) >= 2 and len(theirs) >= 2 and ((mine <= theirs and exact) or theirs <= mine)
                and abs(at - when) <= datetime.timedelta(days=1, hours=12))

    def _ask(self, name, when):
        from app.guide import schedule
        get_json = schedule._sportsdb_fetch(self.get_json)
        plain = re.sub(r"\s+", " ", re.sub(r"\bv\b\.?", "vs", re.sub(r"\([^)]*\)", " ", name), flags=re.I)).strip()
        lead = re.match(r"^(.*?\b\d{1,4})\b", plain)
        asks = ["searchevents.php?e=" + urllib.parse.quote(q, errors="replace") for q in dict.fromkeys(
            [plain] + ([lead.group(1)] if lead and lead.group(1) != plain else []))]
        asks.append("eventsday.php?d=%s&s=Fighting" % when.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d"))
        for rest in asks:
            data = get_json(schedule._sportsdb_url(self.key, rest)) or {}
            found = {e.get("idEvent") or id(e): e for e in ((data.get("event") or data.get("events") or [])
                                                    if isinstance(data, dict) else [])
                     if isinstance(e, dict) and self._fits(name, when, e)}
            if len(found) == 1:     # two listings that fit say nothing about which one it is
                e = next(iter(found.values()))
                place = ", ".join(x for x in (e.get("strVenue"), e.get("strCity")) if x)
                return {"id": str(e.get("idEvent") or ""), "name": e.get("strEvent") or "",
                        "desc": (e.get("strDescriptionEN") or "").strip(),
                        "image": e.get("strThumb") or e.get("strPoster") or "", "place": place,
                        "league": e.get("strLeague") or ""}
        return None

    def event(self, p, now):
        """The kept or newly asked listing for a name parse read, or None."""
        if p is None or p.get("kind") not in ("event", "untimed") or p.get("league"):
            return None
        name, when = p["event"], p["start"] if p["kind"] == "event" else now
        if self.clean(name) != name:
            return None     # a stream named by its address: nothing of it goes to TheSportsDB
        # Two advertised starts give no single kickoff. Search by the matchup alone and keep the slot untimed.
        if p["kind"] == "untimed":
            name = re.sub(r"^\d{1,2}(?::\d\d)?[ap]m/\d{1,2}(?::\d\d)?[ap]m\s+(?=.+\s+vs?\.?\s+.)",
                          "", name, flags=re.I)
        # A name with no time is kept under the name alone: its listing must not go with the UTC day.
        # A timed one under its start: a kept listing is not checked against the time again.
        key = _key(name) + ("|" + when.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M")
                            if p["kind"] == "event" else "")
        with _SPORTSDB_LOCK:
            kept = self._load()
            row, stamp, changed = kept.get(key), clock().timestamp(), False
            old = (row or {}).get("event")
            near = p["kind"] == "event" and -SPORTSDB_RECHECK <= when.timestamp() - stamp <= 86400
            age = stamp - (row or {}).get("at", 0)
            again = row is not None and ((near and age >= SPORTSDB_RECHECK)
                                         or (not old and age >= SPORTSDB_RETRY))
            if (not self.offline and not self._down and len(self._words(name)) >= 2
                    and (not old or self._rechecks < SPORTSDB_AGAIN - 1)
                    and ((row is None and self._asked < SPORTSDB_NAMES) or (again and self._again < SPORTSDB_AGAIN))):
                self._asked, self._again = self._asked + (row is None), self._again + again
                self._rechecks += bool(old)
                try:
                    fresh = self._ask(name, when)
                    if old and fresh and old.get("id") and old["id"] == fresh["id"] and old["name"] == fresh["name"]:
                        for field in ("desc", "image", "place"):
                            fresh[field] = fresh[field] or old.get(field, "")
                    row, changed = {"at": stamp, "event": fresh or old}, True
                except Exception as exc:  # noqa: BLE001 - the name alone still gives a guide; never the URL (the key)
                    log.warning("TheSportsDB events not read (%s); event names only for this rebuild",
                                type(exc).__name__)
                    self._down = True
            if row is not None and not self.offline and (changed or stamp - row.get("seen", 0) > 86400):
                row["seen"] = stamp     # written when asked, else once a day: every event channel reads this
                kept[key] = row
                for k in [k for k, r in kept.items() if stamp - r.get("seen", r.get("at", 0)) > SPORTSDB_KEPT]:
                    del kept[k]
                try:
                    from app.providers import catalog
                    catalog.atomic_write_json(self._path(), kept)
                except OSError as exc:
                    log.warning("could not keep the TheSportsDB events (%s)", exc)
            return (row or {}).get("event")


WHOFIGHTS = "https://whofights-api-production.onrender.com/api/events"
WHOFIGHTS_FRESH = 6 * 3600  # the list is read again after this long, on a full guide rebuild


class Whofights:
    """Upcoming fight cards (BKFC, PFL, RIZIN, the boxing promoters ...) from the WhoFights list, a volunteer's
    public feed (MIT, github.com/T3mon/whofights-api): the card's full name, its promotion and venue for an event
    only its name describes. The whole list is one request with no key and no event name in it, read only when
    such an event asks and the kept copy (cache/whofights-events.json) is older than WHOFIGHTS_FRESH. When it does
    not answer, the kept copy serves whatever its age and it is not asked again for WHOFIGHTS_FRESH. Matched as
    Sportsdb matches: one listing within 36 hours whose words hold the name's."""

    def __init__(self, offline=False, get_json=None):
        self.offline, self.get_json, self._list = offline, get_json, None

    def _events(self):
        if self._list is None:
            from app import guide
            from app.providers import catalog
            path = os.path.join(guide.cache_dir(), "whofights-events.json")
            try:
                with open(path, encoding="utf-8") as f:
                    kept = json.load(f)
                kept = kept if (isinstance(kept, dict) and isinstance(kept.get("events"), list)
                                and isinstance(kept.get("at"), (int, float))) else {}
            except (OSError, ValueError):
                kept = {}
            if not self.offline and clock().timestamp() - kept.get("at", 0) > WHOFIGHTS_FRESH:
                kept = {"at": clock().timestamp(), "events": kept.get("events") or []}   # a failure waits as long
                try:
                    # Its free host sleeps when idle and takes up to 50 s to wake (its README).
                    data = (self.get_json or (lambda url: _espn_json(url, timeout=60)))(WHOFIGHTS)
                    if not isinstance(data, list):
                        raise ValueError("not a list")
                    new = [e for e in data if isinstance(e, dict)]
                    # The list is upcoming cards only: one that has started stays from the kept copy for 2 days.
                    listed = {e.get("id") for e in new}
                    since = (clock() - datetime.timedelta(days=2)).isoformat()
                    kept["events"] = new + [e for e in kept["events"] if e.get("id") not in listed
                                            and since <= str(e.get("startsAt") or "") <= clock().isoformat()]
                except Exception as exc:  # noqa: BLE001 - a volunteer's server: the name alone still gives a guide
                    log.warning("WhoFights fight cards not read (%s); using the kept copy", type(exc).__name__)
                try:
                    catalog.atomic_write_json(path, kept)
                except OSError as exc:
                    log.warning("could not keep the WhoFights fight cards (%s)", exc)
            self._list = kept.get("events") or []
        return self._list

    def event(self, p, now):
        """The one listing that fits a name parse read, shaped as Sportsdb.event's, or None."""
        if p is None or p.get("kind") not in ("event", "untimed") or p.get("league"):
            return None
        name, when = p["event"], p["start"] if p["kind"] == "event" else now
        if len(Sportsdb._words(name)) < 2:
            return None
        fits = {e.get("id") or (e.get("title"), e.get("startsAt")): e for e in self._events()
                if Sportsdb._fits(Sportsdb, name, when, {"strEvent": e.get("title"), "strTimestamp": e.get("startsAt")})}
        if len(fits) != 1:
            return None
        e = next(iter(fits.values()))
        league = str((e.get("promotion") or {}).get("name") or "") if isinstance(e.get("promotion"), dict) else ""
        return {"name": str(e.get("title") or ""), "image": "", "league": league,
                "desc": "%s.%s" % (str(e.get("title")).rstrip("."), " %s." % league if league else ""),
                "place": ", ".join(str(x) for x in (e.get("venue"), e.get("location")) if x)}


SHERDOG = "https://www.sherdog.com"
SHERDOG_FRESH = 6 * 3600    # its list of upcoming cards, and a card's own page, are read again after this long
_FIGHT_WORDS = frozenset("fc mma fight fights fighting night championship championships boxing wrestling bare "
                         "knuckle bareknuckle combat series league pro professional card main prelims event".split())
SHERDOG_PAGES = 4           # card pages read per guide rebuild
_SHERDOG_ROW = re.compile(
    r"document\.location='(/events/[^']+)'.*?itemprop=\"startDate\" content=\"([^\"]+)\".*?"
    r"itemprop=\"name\" content=\"([^\"]+)\".*?itemprop=\"location\">([^<]*)<", re.S)
_SHERDOG_BOUT = re.compile(r"<meta itemprop=\"name\" content=\"([^\"]+)\"")
_SHERDOG_WEIGHT = re.compile(r"class=\"weight_class\">([^<]+)")


def _web_text(url, timeout=10):
    """A web page's text (at most 4 MB), asked for under coax's own name."""
    import urllib.request
    request = urllib.request.Request(url, headers={"User-Agent": "coax", "Accept": "text/html"})
    end = time.monotonic() + timeout * 3
    with urllib.request.urlopen(request, timeout=timeout) as response:
        parts, size = [], 0
        while size <= (4 << 20):
            chunk = response.read(65536)
            if not chunk:
                break
            parts.append(chunk)
            size += len(chunk)
            if time.monotonic() > end:
                raise TimeoutError("web page took too long (overall deadline exceeded)")
        return b"".join(parts)[:4 << 20].decode("utf-8", "replace")


class Sherdog:
    """MMA cards worldwide from Sherdog's public pages (Ares, PFL, regional shows): who is fighting, as fight_card
    says it for UFC. Its list of upcoming cards is one page, read when an event with no league asks and the kept
    copy (cache/sherdog-events.json) is older than SHERDOG_FRESH; a card that fits has its own page read for the
    bouts, at most SHERDOG_PAGES pages per rebuild. No event name is sent. A page that does not answer, or whose
    markup has changed, leaves the kept copy, and is not asked again for SHERDOG_FRESH. Matched as Sportsdb
    matches."""

    def __init__(self, offline=False, get_text=None):
        self.offline, self.get_text, self._kept, self._pages, self._down = offline, get_text, None, 0, False
        self._again = 0

    @staticmethod
    def _path():
        from app import guide
        return os.path.join(guide.cache_dir(), "sherdog-events.json")

    def _save(self):
        try:
            from app.providers import catalog
            catalog.atomic_write_json(self._path(), self._kept)
        except OSError as exc:
            log.warning("could not keep the Sherdog fight cards (%s)", exc)

    def _get(self, path):
        return (self.get_text or _web_text)(SHERDOG + path)

    def _load(self):
        if self._kept is not None:
            return self._kept
        try:
            with open(self._path(), encoding="utf-8") as f:
                kept = json.load(f)
            ok = (isinstance(kept, dict) and isinstance(kept.get("at"), (int, float))
                  and isinstance(kept.get("events"), list) and isinstance(kept.get("cards"), dict))
            kept = kept if ok else {}
        except (OSError, ValueError):
            kept = {}
        self._kept = kept = {"at": kept.get("at", 0), "events": kept.get("events") or [], "cards": kept.get("cards") or {}}
        stamp = clock().timestamp()
        if not self.offline and stamp - kept["at"] > SHERDOG_FRESH:
            kept["at"] = stamp      # a failure waits as long
            try:
                page = self._get("/events")
                page = page[page.index(' id="upcoming_tab"'):page.index(' id="recentfights_tab"')]    # not the menu's data-id
                # One row at a time: a row that lacks a field must not take the next row's.
                rows = [_SHERDOG_ROW.search(row) for row in page.split("<tr ")[1:]]
                new = [{"url": u, "start": d, "name": html.unescape(n), "place": html.unescape(w).strip()}
                       for u, d, n, w in (m.groups() for m in rows if m)]
                if not new:
                    raise ValueError("no cards in the page")
                # Upcoming cards only: one that has started stays from the kept copy for 2 days.
                listed = {e["url"] for e in new}
                since = (clock() - datetime.timedelta(days=2)).isoformat()
                kept["events"] = new + [e for e in kept["events"] if isinstance(e, dict) and e.get("url") not in listed
                                        and since <= str(e.get("start") or "") <= clock().isoformat()]
                kept["cards"] = {u: c for u, c in kept["cards"].items() if u in {e["url"] for e in kept["events"]}}
            except Exception as exc:  # noqa: BLE001 - a website: the name alone still gives a guide
                log.warning("Sherdog fight cards not read (%s); using the kept copy", type(exc).__name__)
                self._down = True
            self._save()
        return kept

    def _card(self, url):
        """[[bout, weight]] of a card's page, main event first; the kept ones when it is not read."""
        kept, stamp = self._load(), clock().timestamp()
        card = kept["cards"].get(url) or {}
        # Pages read again are counted apart (SPORTSDB_AGAIN of them), so they never crowd out a card not read yet.
        again = bool(card)
        if (not self.offline and not self._down and re.fullmatch(r"/events/[\w.%-]+", url)
                and stamp - card.get("at", 0) > SHERDOG_FRESH
                and (self._again < SPORTSDB_AGAIN if again else self._pages < SHERDOG_PAGES)):
            self._pages, self._again = self._pages + (not again), self._again + again
            card = {"at": stamp, "bouts": card.get("bouts") or []}
            try:
                bouts = []
                for part in self._get(url).split('itemprop="subEvent"')[1:]:
                    bout, weight = _SHERDOG_BOUT.search(part), _SHERDOG_WEIGHT.search(part)
                    if bout:
                        bouts.append([html.unescape(bout.group(1)).replace(" vs ", " vs. "),
                                      html.unescape(weight.group(1)).strip() if weight else ""])
                card["bouts"] = bouts or card["bouts"]
            except Exception as exc:  # noqa: BLE001
                log.warning("a Sherdog fight card not read (%s); using the kept copy", type(exc).__name__)
                self._down = True       # one page that does not answer ends the asking for this rebuild
            kept["cards"][url] = card
            self._save()
        return card.get("bouts") or []

    def event(self, p, now):
        """The one card that fits a name parse read, shaped as Sportsdb.event's, or None."""
        if p is None or p.get("kind") not in ("event", "untimed") or p.get("league"):
            return None
        name, when = p["event"], p["start"] if p["kind"] == "event" else now
        # "Cage Fury FC 163" and "CFFC 163 - Cage Fury Fighting Championships 163".
        name = re.sub(r"^Cage Fury FC(?=\s+\d+\b)", "Cage Fury Fighting Championships", name, flags=re.I)
        if len(Sportsdb._words(name)) < 2:
            return None
        fits = {e.get("url"): e for e in self._load()["events"] if isinstance(e, dict) and Sportsdb._fits(
            Sportsdb, name, when, {"strEvent": e.get("name"), "strTimestamp": e.get("start")})}
        if not fits:
            # A promotion's name alone (Gamebred FC, for "GFC 13 - Gamebred BareKnuckle MMA 13"): its own words,
            # one of them long, in the one card of that day that has them all.
            own = Sportsdb._words(name) - _FIGHT_WORDS
            day = lambda e: datetime.datetime.fromisoformat(str(e.get("start"))[:10]).replace(tzinfo=datetime.timezone.utc)
            if any(len(w) >= 6 for w in own):
                fits = {e.get("url"): e for e in self._load()["events"]
                        if isinstance(e, dict) and own <= Sportsdb._words(e.get("name") or "")
                        and re.fullmatch(r"\d{4}-\d\d-\d\d", str(e.get("start"))[:10])
                        and datetime.timedelta(0) <= when - day(e) < datetime.timedelta(hours=36)}
        if len(fits) != 1:
            return None
        e = next(iter(fits.values()))
        bouts = ["%s%s" % (b, " (%s)" % w if w else "") for b, w in self._card(str(e["url"]))]
        text = str(e["name"]).rstrip(".") + "."
        if bouts:
            also = bouts[1:1 + CARD_ALSO]
            while also and len("; ".join(also)) > 260:      # a guide cell
                also.pop()
            more = len(bouts) - 1 - len(also)
            text += " Main event: %s." % bouts[0] + (
                " Also: %s%s." % ("; ".join(also), "; and %d more" % more if more else "") if also else "")
        return {"name": str(e["name"]), "desc": text, "image": "", "place": str(e.get("place") or ""), "league": "",
                "whole": True}


_LD_JSON = re.compile(r"<script[^>]*type=\"application/ld\+json\"[^>]*>(.*?)</script>", re.S)


def _ld_event(page):
    """The schema.org SportsEvent a web page describes itself with, or {}."""
    for block in _LD_JSON.findall(page):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "SportsEvent":
            return data
    return {}


def _iso_time(text):
    """An ISO time as an aware datetime (UTC when it names no zone), or None."""
    try:
        at = datetime.datetime.fromisoformat(str(text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=datetime.timezone.utc)


class _Site:
    """A streaming service's public pages as a source for the events it carries: a list of them (a few
    pages, read when an event with no league asks and the kept copy in cache/<FILE> is older than FRESH), then the
    page of each event a name fits (PAGES new pages per rebuild, SPORTSDB_AGAIN read again). No key, no event name
    sent, asked as "coax". A page that does not answer ends the asking for that rebuild and the kept copy serves.
    A name fits a listing when one's words are all in the other's (a year in the listing aside) and, where the
    list gives start times, the two are within NEAR; the event's own page must then start within PAGE_NEAR of the
    name's time, and exactly one event may be left."""

    HOST = FILE = LABEL = ""
    FRESH, PAGES = 6 * 3600, 4
    NEAR, PAGE_NEAR = datetime.timedelta(hours=3), datetime.timedelta(hours=12)

    def __init__(self, offline=False, get_text=None):
        self.offline, self.get_text, self._kept = offline, get_text, None
        self._new = self._again = 0
        self._down, self._words = False, None

    def _get(self, path):
        return (self.get_text or _web_text)(self.HOST + path)

    def _list(self):
        """[{"url", "name", "start" (ISO or "")}] of the service's events."""
        raise NotImplementedError

    def _path(self):
        from app import guide
        return os.path.join(guide.cache_dir(), self.FILE)

    def _save(self):
        try:
            from app.providers import catalog
            catalog.atomic_write_json(self._path(), self._kept)
        except OSError as exc:
            log.warning("could not keep the %s events (%s)", self.LABEL, exc)

    def _load(self):
        if self._kept is not None:
            return self._kept
        try:
            with open(self._path(), encoding="utf-8") as f:
                kept = json.load(f)
            ok = (isinstance(kept, dict) and isinstance(kept.get("at"), (int, float))
                  and isinstance(kept.get("events"), list) and isinstance(kept.get("pages"), dict))
            kept = kept if ok else {}
        except (OSError, ValueError):
            kept = {}
        self._kept = kept = {"at": kept.get("at", 0), "events": [e for e in kept.get("events") or [] if isinstance(e, dict)],
                             "pages": kept.get("pages") or {}}
        stamp = clock().timestamp()
        if not self.offline and stamp - kept["at"] > self.FRESH:
            kept["at"] = stamp      # a failure waits as long
            try:
                new = self._list()
                if not new:
                    raise ValueError("no events in the page")
                # A list of upcoming events drops one that has started: it stays from the kept copy for 2 days.
                listed, since = {e["url"] for e in new}, clock() - datetime.timedelta(days=2)
                kept["events"] = new + [e for e in kept["events"] if e.get("url") not in listed and _iso_time(e.get("start"))
                                        and since <= _iso_time(e["start"]) <= clock()]
                kept["pages"] = {u: c for u, c in kept["pages"].items() if u in {e["url"] for e in kept["events"]}}
            except Exception as exc:  # noqa: BLE001 - a website: the name alone still gives a guide
                log.warning("%s events not read (%s); using the kept copy", self.LABEL, type(exc).__name__)
                self._down = True
            self._save()
        return kept

    def _page(self, url):
        """The kept facts of an event's page {"name", "start", "desc", "image", "place"}, read when due."""
        kept, stamp = self._load(), clock().timestamp()
        page = kept["pages"].get(url) or {}
        again = bool(page)
        if (not self.offline and not self._down and stamp - page.get("at", 0) > self.FRESH
                and re.fullmatch(r"/[\w./%-]+", url)      # as the lists give them: never an address from a damaged file
                and (self._again < SPORTSDB_AGAIN if again else self._new < self.PAGES)):
            self._new, self._again = self._new + (not again), self._again + again
            page = dict(page, at=stamp)
            try:
                page.update(self._facts(_ld_event(self._get(url))))
            except Exception as exc:  # noqa: BLE001
                log.warning("a %s event page not read (%s); using the kept copy", self.LABEL, type(exc).__name__)
                self._down = True
            kept["pages"][url] = page
            self._save()
        return page

    @staticmethod
    def _facts(ld):
        """What an event page's SportsEvent says, in the shape _page keeps; {} when it has none."""
        if not ld:
            return {}
        place = next((x for x in (ld.get("location") if isinstance(ld.get("location"), list) else [ld.get("location")])
                      if isinstance(x, dict) and x.get("@type") == "Place"), {})
        address = place.get("address")
        if isinstance(address, dict):
            address = ", ".join(str(address[k]) for k in ("addressLocality", "addressRegion") if address.get(k))
        image = ld.get("image")
        return {"name": str(ld.get("name") or ""), "start": str(ld.get("startDate") or ""),
                "end": str(ld.get("endDate") or ""),
                "desc": str(ld.get("description") or ""), "image": str((image[0] if isinstance(image, list) and image else image) or ""),
                "place": ", ".join(str(x) for x in (place.get("name"), address) if x)}

    def _text(self, page):
        """The description a guide entry gets from an event page's facts."""
        return page.get("name", "").rstrip(".") + "."

    def event(self, p, now):
        """The one event that fits a name parse read, shaped as Sportsdb.event's, or None."""
        if p is None or p.get("kind") not in ("event", "untimed") or p.get("league"):
            return None
        name, when = p["event"], p["start"] if p["kind"] == "event" else now
        mine = Sportsdb._words(name)
        if len(mine) < 2:
            return None
        fits = []
        if self._words is None:     # once per rebuild: a list can be a thousand events long
            self._words = [(e, frozenset(w for w in Sportsdb._words(e.get("name") or "") if not re.fullmatch(r"20\d\d", w)),
                            _iso_time(e.get("start"))) for e in self._load()["events"]]
        for e, theirs, at in self._words:
            if len(theirs) >= 2 and (mine <= theirs or theirs <= mine) and (at is None or abs(at - when) <= self.NEAR):
                fits.append(e)
        if not 1 <= len(fits) <= 3:     # more than a few is a name too plain to look up
            return None

        def airs(e, page):      # the name's time is near the start, or inside a race weekend's days
            start, end = _iso_time(page.get("start") or e.get("start")), _iso_time(page.get("end"))
            return start is not None and start - self.PAGE_NEAR <= when <= max(end or start, start + self.PAGE_NEAR)
        pages = [(e, self._page(str(e["url"]))) for e in fits]
        if not all(page.get("start") for e, page in pages):
            return None     # a page not read yet says nothing: no match on the list alone, none while one is unread
        pages = [(e, page) for e, page in pages if airs(e, page)]
        if len(pages) != 1:
            return None
        e, page = pages[0]
        page = dict(page, name=page.get("name") or e.get("name") or "")
        return {"name": page["name"], "desc": self._text(page), "image": page.get("image") or "",
                "place": page.get("place") or "", "league": ""}


class Trillertv(_Site):
    """TrillerTV's schedule (wrestling, bare knuckle, boxing and MMA pay-per-views: GCW, BKFC ...): the
    promotion's own description, poster and venue from the event's page."""

    HOST, FILE, LABEL = "https://www.trillertv.com", "trillertv-events.json", "TrillerTV"
    _LINK = re.compile(r"href=\"(?:https://www\.trillertv\.com)?(/watch/[\w./%-]+)\"[^>]*>\s*(?:<span[^>]*></span>)?"
                       r"\s*([^<]+?)\s*</a>")
    _TIME = re.compile(r"<time[^>]*datetime=\"([^\"]+)\"")

    def _list(self):
        rows = [(self._LINK.search(row), self._TIME.search(row))       # one row at a time, its fields in any order
                for row in self._get("/schedule/").split("sch-item")[1:]]
        return [{"url": link.group(1), "name": html.unescape(link.group(2)), "start": at.group(1)}
                for link, at in rows if link and at]

    def broadcast(self, promotion, title, day, zone):
        """An exact start for a date-only card. The schedule and event page must agree on the
        promotion, full title (including any card number) and zoned time on that day."""
        prefix, key = _key(promotion), _key(title)
        if not prefix or not key:
            return None
        if key != prefix and not key.startswith(prefix + " "):
            key = prefix + " " + key
        if len(key.split()) < 2:
            return None

        def start(row):
            if _key(row.get("name")) not in (key, "%s %d" % (key, day.year)):
                return None
            try:
                at = datetime.datetime.fromisoformat(row.get("start") or "")
            except (ValueError, TypeError):
                return None
            return at if at.tzinfo and at.astimezone(zone).date() == day else None

        matches = [(row, at) for row in self._load()["events"] if (at := start(row))]
        if len(matches) != 1:
            return None
        row, at = matches[0]
        page = self._page(row.get("url") or "")
        if start(page) == at:
            return int(at.timestamp()), page.get("image")
        return None

    def _text(self, page):
        # "Official Live Stream: ✓ Promotion ✓ ... ✓ the description, cut short…": the last part, whole sentences.
        fields = [s.strip() for s in page.get("desc", "").split("✓")]
        text = fields[-1]
        # Some cards end with the billed wrestlers, venue and address instead of a synopsis.
        if len(fields) >= 4 and ", ".join(fields[-2:]) == page.get("place"):
            names = fields[-3]
            if ", " in names and not names.upper().startswith("LIVE "):
                return "Featuring %s." % names.rstrip(".")
            return super()._text(page)
        if text.endswith(("…", "...")):
            # The last whole sentence; "vs." and the like end none.
            whole = re.match(r"(.*(?<!\bvs)(?<!\bSt)(?<!\bJr)(?<!\bSr)(?<!\bDr)(?<!\bMr)(?<!\bMs)[.!?])\s", text, re.S)
            text = whole.group(1) if whole else ""
        return text or super()._text(page)


class Bkb(_Site):
    """BKB's next card. The schedule updates the headliners when a challenger is replaced.
    Only a numbered BKB slot asks, and any fighters it names must agree with the schedule."""

    HOST, FILE, LABEL = "https://bkbbareknuckle.com", "bkb-events.json", "BKB"
    _FIELD = re.compile(r"<span>(Event|Date|Venue|Headliners)</span>\s*<br\s*/?>(.*?)</span>", re.I | re.S)

    def _list(self):
        fields = self._FIELD.findall(self._get("/schedule/"))
        row = {k.lower(): html.unescape(re.sub("<[^>]*>", "", v)).strip() for k, v in fields}
        if len(fields) != 4 or len(row) != 4:
            return []
        card = re.match(r"BKB\s+(\d+)\b", row["event"], re.I)
        date = datetime.datetime.strptime(row["date"].split(" - ")[-1], "%B %d, %Y")
        if not card or not row["venue"] or len(_sides(row["headliners"])) != 2:
            return []
        return [{"url": "/schedule/bkb-" + card[1], "name": "BKB " + card[1], "start": date.date().isoformat(),
                 "fighters": row["headliners"], "place": row["venue"]}]

    def event(self, p, now):
        if not p or p.get("kind") != "event" or p.get("league"):
            return None
        card = re.fullmatch(r"BKB\s+(\d+)(?:\s*[:-]?\s+(.+))?", p["event"], re.I)
        if not card:
            return None
        for e in self._load()["events"]:
            date = _iso_time(e.get("start"))
            if e.get("name") != "BKB " + card[1] or not date or not 0 <= (p["start"] - date).total_seconds() < 36 * 3600:
                continue
            fighters = e.get("fighters") or ""
            headliners = Sportsdb._words(fighters)
            if card[2] and Sportsdb._words(card[2]) != headliners:
                continue
            if any(_sides(note) and Sportsdb._words(note) != headliners for note in p.get("notes", ())):
                continue
            names = re.sub(r"\bvs?\.?\s+", "vs. ", fighters.title(), flags=re.I)
            return {"name": e["name"], "desc": "BKB Bare Knuckle Boxing. %s." % names,
                    "place": e.get("place") or "", "image": ""}
        return None


class Floracing(_Site):
    """FloRacing's events (USAC, dirt and drag racing series): the venue, a picture and the event's full name. Its
    schedule page is filled in by a script, so the list is its sitemap: every event's address, named by its words
    and with no date, read once a day. The date comes from the event's own page, so a name that fits more than a
    few events (a series raced all season) is not looked up."""

    HOST, FILE, LABEL, FRESH = "https://www.floracing.com", "floracing-events.json", "FloRacing", 24 * 3600
    _EVENT = re.compile(r"<loc>https://www\.floracing\.com(/events/\d+-((?:20\d\d)-[a-z0-9-]+?))(?:/[a-z-]+)?</loc>")

    def _list(self):
        years = {str(clock().year), str(clock().year + 1)}
        maps = re.findall(r"<loc>https://www\.floracing\.com(/sitemap-\d+\.xml)</loc>", self._get("/sitemap.xml"))
        found = {}
        for path in maps[-4:]:     # it has two; a bound on what one refresh reads, newest last
            for url, slug in self._EVENT.findall(self._get(path)):
                if slug[:4] in years:
                    found[url] = {"url": url + "/information", "name": slug.replace("-", " "), "start": ""}
        return list(found.values())


def _match_list(text, limit):
    """TheSportsDB lists a wrestling card as pairs of lines, often ending with the title match.
    Keep complete, named bouts. Blank draws like '??? vs. ???' can otherwise fill the whole guide cell."""
    blocks = [block.splitlines() for block in re.split(r"\n[ \t]*\n+", text.replace("\r\n", "\n"))]
    if not all(len(lines) == 2 and re.search(r"\bmatch\b", lines[0], re.I)
               and re.search(r"\bvs?\b", lines[1], re.I) for lines in blocks):
        return None
    bouts = []
    for label, names in reversed(blocks):
        if re.search(r"\?{2,}|\b(?:TBA|TBD)\b", names, re.I):
            continue
        bout = " ".join(("%s · %s" % (label, names)).split()).rstrip(".") + "."
        if bout not in bouts and len(" ".join(bouts + [bout])) <= limit:
            bouts.append(bout)
    return "\n".join(bouts)


def event_description(text, place="", whole=False):
    """A slot or game channel's summary. Leave room for the venue in a card's description."""
    text = text.strip()
    venue = "At %s." % place.rstrip(".") if place else ""
    if not whole and "\n" in text:
        card = _match_list(text, 400 - len(venue) - 1)
        if card is not None:
            return "\n".join(x for x in (card, venue) if x)
    if len(text) > 400 and not whole:     # a guide cell: whole sentences up to about 400 characters, else whole words
        cut = re.split(r"(?<!\bvs)\. ", text[:400], flags=re.I)
        text = ". ".join(cut[:-1]) + "." if len(cut) > 1 else text[:400].rsplit(" ", 1)[0] + "..."
    return " ".join(x for x in (text, venue) if x)


def event_blurb(p, guide, now):
    """(description, picture) for an event only its name describes, or ("", "")."""
    e = (guide.bkb.event(p, now) or guide.sportsdb.event(p, now) or guide.sherdog.event(p, now)
         or guide.trillertv.event(p, now) or guide.whofights.event(p, now) or guide.floracing.event(p, now))
    if not e:
        return "", ""
    text = event_description(e["desc"] or e["name"], e["place"], e.get("whole")) or e["name"]
    return text + "".join(" (%s)" % n for n in p["notes"]), e["image"]


class Guide:
    """Upcoming league games in Channels DVR's own Gracenote guide, read once per guide rebuild, and only when a
    lineup has an event channel to match (most users never cause a request). Team logos for the games it does not
    list come from ESPN's public team lists (Espn)."""

    def __init__(self, config, get_json=None, now=None, espn=None):
        self.base = ((config.get("channels_dvr") or {}).get("url") or "").strip().rstrip("/")
        self.get_json = get_json
        self.now = now or clock()
        self.espn = espn or Espn()
        from app import guide as filters
        self.sportsdb = Sportsdb(config.get("thesportsdb_key"), offline=self.espn.offline,
                                 clean=filters.Logins(config).text)
        self.whofights = Whofights(offline=self.espn.offline, get_json=self.espn.get_json)
        self.sherdog = Sherdog(offline=self.espn.offline)
        self.bkb = Bkb(offline=self.espn.offline)
        self.trillertv = Trillertv(offline=self.espn.offline)
        self.floracing = Floracing(offline=self.espn.offline)
        self._games = None
        self._known = None
        self.incomplete = False     # Channels DVR's guide was not fully read: a miss here proves nothing

    def games(self):
        if self._games is None:
            self._games = self._fetch()
        return self._games

    def _fetch(self):
        if not self.base:
            return []
        from app.guide import gracenote
        get_json = self.get_json or gracenote._get_json
        games, deadline = [], time.monotonic() + LOOKUP_SECONDS
        for series in sorted(set(SERIES.values())):
            if time.monotonic() > deadline:
                log.warning("Channels DVR guide too slow; the rest of the event channels use their names only")
                self.incomplete = True
                break
            try:
                data = get_json(f"{self.base}/dvr/guide/airings/{series}") or {}
            except Exception as exc:  # noqa: BLE001 - names alone still give a guide
                log.warning("Channels DVR guide not read (%s); event channels use their names only", exc)
                self.incomplete = True
                break
            for airing in data.get("airings") or []:
                game = _game(series, airing)
                if game:
                    games.append(game)
        return games

    def match(self, p):
        """The Gracenote game a parsed name is, or None. Precise rather than eager: the same teams at the time the
        name gives (a time with no day: at that time of day, in the coming days), one program only, the live one
        when there is a replay too. A name that says it is another broadcast (a language) keeps its own listing."""
        if len(p.get("sides") or []) != 2 or any(_LANGUAGE.search(t) for t in [p["event"]] + p["notes"]):
            return None
        series = SERIES.get(p["league"])
        hits = _hits(lambda level: [g for g in self.games()
                                    if not (series and g["series"] != series) and not g["alt"]
                                    and _same_game(p["sides"], g["teams"], level) and self._at_time(p, g["start"])])
        # One program can air several times (live, then reruns) and on several channels: keep its live airing, else
        # the one nearest the time the name gives.
        target = p.get("start") or self.now
        hits.sort(key=lambda g: (not g["live"], abs((g["start"] - target).total_seconds())))
        programs = {}
        for g in hits:
            programs.setdefault(g["program"], g)
        games = list(programs.values())
        live = [g for g in games if g["live"]]
        if live:
            return live[0] if len(live) == 1 else None    # two live games of these teams: not sure which
        if len(games) == 1 or (p["kind"] == "event" and games):
            return games[0]
        return None

    def _at_time(self, p, start):
        if p["kind"] == "event":
            return abs((start - p["start"]).total_seconds()) <= MATCH_HOURS * 3600
        now = self.now
        if not now - datetime.timedelta(hours=4) <= start <= now + datetime.timedelta(days=AHEAD_DAYS):
            return False
        zones = [ZONES[p["tz"]]] if p.get("tz") else US_ZONES
        want = p["clock"][0] * 60 + p["clock"][1]
        for zone in zones:
            local = start.astimezone(zoneinfo.ZoneInfo(zone))
            diff = abs(local.hour * 60 + local.minute - want)
            if min(diff, 1440 - diff) <= CLOCK_MINUTES:
                return True
        return False

    def team_ids(self, p):
        """Gracenote team ids for both sides of a game Gracenote does not list, from the teams its listed games of
        that league name; only when each side is exactly one team."""
        series = SERIES.get(p["league"])
        if not series or len(p.get("sides") or []) != 2:
            return []
        teams = self.teams(series)
        ids = []
        for side in p["sides"]:
            hits = _hits(lambda level: {tid for name, tid in teams if _same_team(side, name, level)})
            if len(hits) != 1:
                return []
            ids.append(hits.pop())
        return ids if ids[0] != ids[1] else []


    def teams(self, series):
        """(name, Gracenote team id) for a league: every team Gracenote has named in this guide's games, remembered on
        disk (cache/gracenote-teams.json) so a team stays known after its last game here has left the guide."""
        if self._known is None:
            self._known = self._remember()
        return {(name, tid) for name, tid in self._known.get(series, {}).items()}

    def _remember(self):
        import json
        import os
        from app import guide
        path = os.path.join(guide.cache_dir(), "gracenote-teams.json")
        try:
            with open(path, encoding="utf-8") as f:
                known = json.load(f)
            known = {k: dict(v) for k, v in known.items() if isinstance(v, dict)}
        except (OSError, ValueError, TypeError, AttributeError):
            known = {}
        changed = False
        for game in self.games():
            for name, tid in game["teams"]:
                if name and tid and known.setdefault(game["series"], {}).get(name) != tid:
                    known[game["series"]][name] = tid
                    changed = True
        if changed:
            try:
                from app.providers import catalog
                catalog.atomic_write_json(path, known)   # unique temp + replace: concurrent Guides can't corrupt it
            except OSError as exc:
                log.warning("could not keep the Gracenote team list: %s", exc)
        return known


def espn_place(comp):
    venue = comp.get("venue")
    if not isinstance(venue, dict):
        return ""
    address = venue.get("address")
    address = address if isinstance(address, dict) else {}
    return ", ".join(x for x in (venue.get("fullName"), address.get("city"), address.get("state"))
                     if isinstance(x, str) and x)


def board_games(path, data):
    """The games on one ESPN scoreboard response (`path` is the scoreboard path, e.g. "soccer/eng.1"), as dicts:
    id, league (the board's own name), name, start (UTC), teams (name, "") in ESPN's order, sides ([away, home]
    names), logo (home team's), place, genre. An MMA event also has card, its bouts (_card), and main_named,
    whether the last scheduled bout names both fighters. Shared by Espn and schedule.espn_games."""
    league = ((data.get("leagues") or [{}])[0].get("name")) or ""
    sport = path.split("/")[0]
    games = []
    for event in data.get("events") or []:
        comp = (event.get("competitions") or [{}])[0]
        competitors = comp.get("competitors") or []
        teams = [c.get("team") or {} for c in competitors]
        home = next((c.get("team") or {} for c in competitors if c.get("homeAway") == "home"), {})
        away = next((c.get("team") or {} for c in competitors if c.get("homeAway") == "away"), {})
        try:
            start = datetime.datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            continue
        place = espn_place(comp)
        games.append({"id": str(event.get("id")), "league": league, "name": event.get("name") or "",
                      "start": start, "teams": [(t.get("displayName") or "", "") for t in teams],
                      "sides": [away.get("displayName") or "", home.get("displayName") or ""],
                      "logo": home.get("logo") or "", "place": place, "path": path,
                      "genre": SPORTS.get(sport, sport.replace("-", " ").capitalize())})
        if sport == "mma":
            games[-1]["card"], games[-1]["main_named"] = _card(event)
    return games


def _card(event):
    """The bouts of an MMA event on ESPN's scoreboard, in ESPN's order (the first fight first, the main event
    last): [{"fighters": [name, name], "weight": the weight class ("Women's Strawweight"), "title": whether it is
    for a title, "start": the bout's listed time as ESPN writes it}]. Plain values only, so the kept days file
    holds it as it is. The scoreboard names no card segment: the bouts of one segment share a start time
    (fight_card). It marks no title fight either, only the belt a fighter holds: a five-round bout at the weight
    of a belt one of the two holds is read as a title fight (a fight for a vacant title is not marked).
    Return the card and whether the last scheduled bout names both fighters. An incomplete main event
    must not promote the last undercard fight to the headline."""
    card, last_named = [], False
    for comp in event.get("competitions") or []:
        athletes = [c.get("athlete") or {}
                    for c in sorted(comp.get("competitors") or [], key=lambda c: c.get("order") or 0)]
        fighters = [a.get("displayName") or "" for a in athletes]
        last_named = len(fighters) == 2 and all(fighters)
        if not last_named:
            continue    # a bout with a fighter still to be named is left out
        weight = re.sub(r"^W ", "Women's ", (comp.get("type") or {}).get("abbreviation") or "")
        belts = {b.get("name") for a in athletes for b in a.get("accolades") or [] if b.get("type") == "Belt"}
        title = (((comp.get("format") or {}).get("regulation") or {}).get("periods") == 5
                 and bool(belts & {"UFC %s Title" % weight, "UFC Interim %s Title" % weight}))
        card.append({"fighters": fighters, "weight": weight, "title": title, "start": comp.get("date") or ""})
    return card, last_named


class Espn:
    """ESPN's public team list per league (site.api.espn.com), for a game's team logo. Read only when a game needs a
    logo, kept on disk for ESPN_DAYS (cache/espn-teams-<league>.json), the old copy used when ESPN does not answer.
    The scoreboard days a full guide rebuild reads are kept too (cache/espn-days.json). offline (the events-only
    rebuild of the DVR sync) never asks ESPN: it reads those copies whatever their age, so its airings match the
    last full rebuild's."""

    def __init__(self, get_json=None, offline=False, fresh=None):
        self.get_json = get_json
        self.offline = offline
        self.fresh = fresh        # a timedelta: a day kept on disk this recently is read from disk, not ESPN
        self._teams = {}
        self._days = {}
        self._down = False
        self._deadline = None     # LOOKUP_SECONDS from the first scoreboard of this rebuild

    def game(self, p):
        """ESPN's listing of a game no Gracenote guide has (most streaming and pay-per-view games), or None: the same
        two teams within MATCH_HOURS of the name's time, on exactly one scoreboard."""
        if p["kind"] != "event" or len(p.get("sides") or []) != 2 or any(
                _LANGUAGE.search(t) for t in [p["event"]] + p["notes"]):
            return None
        now = clock()
        if not now - datetime.timedelta(hours=6) <= p["start"] <= now + datetime.timedelta(days=ESPN_AHEAD_DAYS):
            return None    # last week's name still on a slot, or a game far ahead: not worth 35 requests
        day = p["start"].astimezone(zoneinfo.ZoneInfo("America/New_York")).strftime("%Y%m%d")
        near = [g for g in self._day(day)
                if abs((g["start"] - p["start"]).total_seconds()) <= MATCH_HOURS * 3600]
        hits = _hits(lambda level: {g["id"]: g for g in near if _same_game(p["sides"], g["teams"], level)})
        return next(iter(hits.values())) if len(hits) == 1 else None

    def _day(self, day):
        if day in self._days or self._down:
            return self._days.get(day, [])
        if self.offline:
            self._days[day] = _kept_days().get(day) or []
            return self._days[day]
        if self.fresh is not None:
            at = _kept_stamps().get(day)
            if at is not None and clock() - at < self.fresh:
                kept = _kept_days().get(day)
                if kept is not None:
                    self._days[day] = kept
                    return kept
        get_json = self.get_json or _espn_json
        games = []
        if self._deadline is None:
            self._deadline = time.monotonic() + LOOKUP_SECONDS
        answered = 0
        for path in ESPN_BOARDS:
            if time.monotonic() > self._deadline:
                log.warning("ESPN scoreboards too slow; the rest of the streaming events use their names only")
                self._down = True
                break
            try:
                data = get_json(ESPN_SCOREBOARD % (path, day)) or {}
            except urllib.error.HTTPError as exc:
                log.warning("ESPN scoreboard %s not read (HTTP %s); skipped", path, exc.code)
                continue    # one board ESPN renamed or refuses: the others still count
            except Exception as exc:  # noqa: BLE001 - names alone still give a guide
                log.warning("ESPN scoreboards not read (%s); streaming events use their names only", exc)
                self._down = True
                break
            answered += 1
            games.extend(board_games(path, data))
        if not answered and not self._down:
            # Every board refused (an ESPN outage or rate limit read as per-board HTTP errors): an empty day
            # kept to disk would read as an authoritative "no games" for RESOLVE_RETRY. Down, and not kept.
            log.warning("ESPN scoreboards all refused for %s; streaming events use their names only", day)
            self._down = True
        self._days[day] = games
        if not self._down:
            _keep_day(day, games)    # every board answered or refused: the events-only rebuild reads this copy
        return games

    def logo(self, league, p):
        """The home team's logo for a game (the side after "at" or "@", else the first), else the league's."""
        sides = p.get("sides") or []
        if league in ESPN_PATHS and len(sides) == 2:
            home = sides[1] if re.search(r"\s(?:at|@)\s", p["event"], re.I) else sides[0]
            for side in (home, sides[0] if home is sides[1] else sides[1]):
                hits = _hits(lambda level: {t["logo"] for t in self.teams(league)
                                            if t["logo"] and self._is(side, t, level)})
                if len(hits) == 1:
                    return hits.pop()
        short = {"NFL", "MLB", "NBA", "NHL", "WNBA", "MLS"}
        return ESPN_LEAGUE_LOGO % league.lower() if league in short else ""

    @staticmethod
    def _is(side, team, level=1):
        if side.strip().upper() == team["abbreviation"] and len(side.strip()) >= 2:
            return True
        return _same_team(side, team["name"], level)

    def teams(self, league):
        path = ESPN_PATHS[league]
        if path not in self._teams:
            self._teams[path] = self._load(path)
        return self._teams[path]

    def _load(self, path):
        import json
        cache = teams_cache_path(path)
        try:
            with open(cache, encoding="utf-8") as f:
                stored = json.load(f)
        except (OSError, ValueError):
            stored = None
        fresh = stored and _time_ok(stored.get("fetched_at"), ESPN_DAYS)
        if fresh or (self.offline and stored):
            return stored["teams"]
        if self.offline:
            return []
        try:
            get_json = self.get_json or _espn_json
            data = get_json(ESPN_TEAMS % path) or {}
            teams = []
            for league in ((data.get("sports") or [{}])[0].get("leagues") or []):
                for item in league.get("teams") or []:
                    t = item.get("team") or {}
                    logo = next((lg.get("href") for lg in t.get("logos") or []
                                 if "default" in (lg.get("rel") or [])), "") or ""
                    if t.get("displayName"):
                        teams.append({"name": t["displayName"], "abbreviation": (t.get("abbreviation") or "").upper(),
                                      "logo": logo})
            if not teams:
                raise ValueError("no teams in the answer")
        except Exception as exc:  # noqa: BLE001 - a game without a logo is still a game
            log.warning("ESPN team list %s not read (%s)%s", path, exc, "; using the last copy" if stored else "")
            return (stored or {}).get("teams") or []
        try:
            from app.providers import catalog
            catalog.atomic_write_json(cache, {"fetched_at": _time_now(), "teams": teams})
        except OSError as exc:
            log.warning("could not keep the ESPN team list %s: %s", path, exc)
        return teams


def _days_path():
    from app import guide
    return os.path.join(guide.cache_dir(), "espn-days.json")


_DAYS_LOCK = threading.Lock()


def _kept_days():
    """{day: [games]} from cache/espn-days.json (start times parsed); a missing or damaged file is empty."""
    try:
        with open(_days_path(), encoding="utf-8") as f:
            stored = json.load(f)
        return {day: [dict(g, start=datetime.datetime.fromisoformat(g["start"])) for g in games]
                for day, games in stored.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.warning("could not read the kept ESPN scoreboards (%s); slot games use their names only", exc)
        return {}


def _stamps_path():
    from app import guide
    return os.path.join(guide.cache_dir(), "espn-days-at.json")


def _kept_stamps():
    """{day: when that scoreboard day was last read from ESPN}; a missing or damaged file is empty."""
    try:
        with open(_stamps_path(), encoding="utf-8") as f:
            return {day: datetime.datetime.fromisoformat(at) for day, at in json.load(f).items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _keep_day(day, games):
    """Keep one scoreboard day's games, dropping days more than a day before the Eastern today."""
    oldest = (clock().astimezone(zoneinfo.ZoneInfo("America/New_York")).date()
              - datetime.timedelta(days=1)).strftime("%Y%m%d")
    with _DAYS_LOCK:
        try:
            with open(_days_path(), encoding="utf-8") as f:
                stored = json.load(f)
            if not isinstance(stored, dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            stored = {}
        except (OSError, ValueError) as exc:
            log.warning("could not read the kept ESPN scoreboards (%s); starting fresh", exc)
            stored = {}
        stored = {d: g for d, g in stored.items() if d >= oldest}
        stored[day] = [dict(g, start=g["start"].isoformat()) for g in games]
        stamps = {d: at.isoformat() for d, at in _kept_stamps().items() if d in stored}
        stamps[day] = clock().isoformat()
        try:
            from app.providers import catalog
            catalog.atomic_write_json(_days_path(), stored)
            catalog.atomic_write_json(_stamps_path(), stamps)
        except OSError as exc:
            log.warning("could not keep the ESPN scoreboards: %s", exc)


def teams_cache_path(path):
    """Where ESPN's team list for a scoreboard path is kept."""
    from app import guide
    return os.path.join(guide.cache_dir(), "espn-teams-%s.json" % path.replace("/", "-").replace(":", "-"))


def _time_now():
    return clock().isoformat()


def _time_ok(stamp, days):
    try:
        when = datetime.datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return False
    return clock() - when < datetime.timedelta(days=days)


def _espn_json(url, timeout=20):
    import json
    import urllib.request
    from app.providers.net import read_within
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        # Overall deadline + byte cap: the socket timeout alone bounds one recv, so a
        # trickling server could hold the caller (and its locks) indefinitely.
        return json.loads(read_within(response, timeout, "ESPN JSON").decode("utf-8", "replace"))


def _game(series, a):
    """One Gracenote airing from /dvr/guide/airings, or None when it is not usable (coax's own XMLTV comes back
    as source "xmltv:coax" and is never matched). Every field is type/bounds-validated: one junk airing
    must degrade to None, never kill the lineup's whole event guide."""
    if not isinstance(a, dict):
        return None
    _time = a.get("Time")
    if a.get("Source") != "tms" or not isinstance(a.get("ProgramID"), str) or not a.get("ProgramID") \
            or isinstance(_time, bool) or not isinstance(_time, (int, float)) or not (0 <= _time <= 4102444800):
        return None
    _raw = a.get("Raw") if isinstance(a.get("Raw"), dict) else {}
    program = _raw.get("program") if isinstance(_raw.get("program"), dict) else {}
    _teams_raw = program.get("teams") if isinstance(program.get("teams"), list) else []
    teams = [(t.get("name") if isinstance(t.get("name"), str) else "",
              t.get("teamBrandId") if isinstance(t.get("teamBrandId"), str) else "")
             for t in _teams_raw if isinstance(t, dict)]
    _event_title = a.get("EventTitle") if isinstance(a.get("EventTitle"), str) else ""
    if len(teams) != 2 and _event_title:
        teams = [(side, "") for side in _sides(_event_title)]
    start = datetime.datetime.fromtimestamp(_time, datetime.timezone.utc)
    tags = a.get("Tags") if isinstance(a.get("Tags"), list) else []
    _dur = a.get("Duration")
    _dur = _dur if isinstance(_dur, (int, float)) and not isinstance(_dur, bool) and 0 < _dur <= MAX_AIRING_SECONDS else 0

    def _s(v):
        return v if isinstance(v, str) else ""

    return {"series": series, "program": a["ProgramID"], "title": _s(a.get("Title")),
            "event": _event_title, "summary": _s(a.get("FullSummary")) or _s(a.get("Summary")),
            "image": _s(a.get("Image")), "start": start,
            "stop": start + datetime.timedelta(seconds=int(_dur) or 3 * 3600),
            "genres": _dedupe_genres(a.get("Genres") if isinstance(a.get("Genres"), list) else []),
            "categories": _dedupe_genres(a.get("Categories") if isinstance(a.get("Categories"), list) else []),
            "live": "Live" in tags, "new": "New" in tags, "teams": teams,
            "alt": bool(_ALT_CAST.search(_event_title))}


# ----------------------------------------------------------------------
# Which channels, and their XMLTV
# ----------------------------------------------------------------------

def guide_source(lineup_guide, g):
    """Where a channel's guide comes from in a lineup with this guide setting: "gracenote" (a station), "xmltv"
    (an XMLTV id the lineup sends, a new channel's provider tvg-id included) or "" (none)."""
    station, xmltv_id = (g.get("station_id") or "").strip(), (g.get("xmltv_id") or "").strip()
    if lineup_guide == "xmltv":
        return "xmltv" if xmltv_id else ""
    if lineup_guide in ("gracenote", "both"):
        if station:
            return "gracenote"
        return "xmltv" if lineup_guide == "both" and xmltv_id else ""
    mode = g.get("mode")
    if mode == "gracenote" and station:
        return "gracenote"
    return "xmltv" if mode == "xmltv" and xmltv_id else ""




def _stream_name(ref):
    try:
        from app.providers import catalog
        stream = catalog.find_stream(ref.get("provider"), ref.get("stream_id"))
    except Exception:  # noqa: BLE001 - a guide without event entries is better than no guide
        log.exception("could not read the catalog for an event channel")
        return ""
    return (stream or {}).get("name") or ""


# ----------------------------------------------------------------------
# Event groups
# ----------------------------------------------------------------------

def main_ref(config, ch):
    """The channel's main stream ref: the first one not disabled and not on a provider switched off, or None."""
    from app.guide import output
    off = output.off_providers(config)
    return next((r for r in ch.get("streams") or []
                 if not r.get("disabled") and str(r.get("provider")) not in off), None)


def stream_in_event_group(provider, stream):
    """Whether the stream's group is tagged as an event group on the provider (config dict) and selected: a tag
    kept on a deselected group has no effect, as in event_group below."""
    provider = provider or {}
    group = stream.get("group")
    return bool((provider.get("event_groups") or {}).get(group)) and group in (provider.get("groups") or [])


def event_group(config, ch):
    """The event group the channel's main stream is in: the normalized tag (kind and zone or league) plus
    "provider" and "stream_id", or None. A group counts when the provider tags it and has it selected, and the
    stream's catalog group still has the tag's name (a provider that renames a group makes them ordinary channels).
    A missing catalog gives None."""
    return _event_stream(config, ch)[0]


def _event_stream(config, ch):
    """(event_group's answer, the main stream's catalog entry), with one catalog read; (None, None) for an
    ordinary channel."""
    ref = main_ref(config, ch)
    if ref is None:
        return None, None
    provider = next((p for p in config.get("providers") or [] if str(p.get("id")) == str(ref.get("provider"))), None)
    tags = (provider or {}).get("event_groups") or {}
    if not tags:
        return None, None
    try:
        from app.providers import catalog
        stream = catalog.find_stream(ref.get("provider"), ref.get("stream_id"))
    except Exception:  # noqa: BLE001 - no catalog means an ordinary channel
        log.exception("could not read the catalog for an event group")
        return None, None
    group = (stream or {}).get("group")
    if not group or group not in tags or group not in (provider.get("groups") or []):
        return None, None
    return {**tags[group], "provider": ref.get("provider"), "stream_id": ref.get("stream_id")}, stream


_labels_memo = {}     # provider id: (the catalog dict it was counted from, {group: frozenset of labels})


def slot_labels(provider_id, group):
    """The labels (lower case) that number SLOT_LABEL_MIN or more streams of a provider's group ("espn+" for
    "ESPN+ 01: ...", "ESPN+ 02", ...): in that group a bare "ESPN+ 12" is an empty slot. Counted once per catalog."""
    try:
        from app.providers import catalog
        cat = catalog.load(provider_id)
    except Exception:  # noqa: BLE001 - catalog.load logs an unreadable file itself and never raises; no labels
        return frozenset()
    if not cat:
        return frozenset()
    kept = _labels_memo.get(str(provider_id))
    if kept is None or kept[0] is not cat:
        nums = {}
        for st in cat.get("streams") or []:
            name = _clean(st.get("name") or "")
            m = SLOT.match(name) or BARE_SLOT.match(name)
            if m and len(m.group("num")) <= 2:     # slots are numbered 1 to 99; "UFC 323" numbers events
                nums.setdefault((st.get("group"), m.group("label").strip().lower()), set()).add(m.group("num"))
        by_group = {}
        for (g, label), seen_nums in nums.items():
            if len(seen_nums) >= SLOT_LABEL_MIN:
                by_group.setdefault(g, set()).add(label)
        kept = _labels_memo[str(provider_id)] = (cat, {g: frozenset(v) for g, v in by_group.items()})
    return kept[1].get(group, frozenset())


DEFAULT_SLOT_ZONE = "America/New_York"


def visible(config, ch, now=None, memo=None):
    """Whether the M3U lists this channel right now: False only for an event slot/team channel
    currently hidden (no game today). Mirrors _entries' listing decision in guide/output.py.
    Callers that only need the boolean (the DVR sync snapshot) use this instead of re-deriving
    slot/team state; any failure inside counts as visible, like the M3U fallback there."""
    now = now or clock()
    slot = slot_state(config, ch, now)
    if slot is not None:
        return bool(slot.get("visible"))
    team = team_state(config, ch, now, memo)
    if team is not None:
        return bool(team.get("visible"))
    return True


def slot_state(config, ch, now=None):
    """What a slot channel has on right now ("visible": something is; the channel itself is in no output,
    output.source_only). None for a channel that is not in a slot event group (ordinary and team channels).

    {"visible", "label", "parsed", "end", "name"}: name is the stream's catalog name; label is "<label> <slot>" from the name ("NFL Game Pass 01"), else the
    channel's own name; parsed is parse's answer (None for no name or a name it rejects); end is an event's end.
    Visible: an event starting today in coax's zone or airing now (start <= now < end), an untimed slot, a name the
    parser rejects. Not visible: idle, ended, a later day, no catalog name. Never raises for a bad stored day."""
    tag, stream = _event_stream(config, ch)
    if tag is None or tag.get("kind") != "slots":
        return None
    return _slot(config, ch, tag, stream, now or clock())


def _slot_zone(tag):
    """(name, ZoneInfo) of the zone a slot group's names are in."""
    name = tag.get("zone") or DEFAULT_SLOT_ZONE
    try:
        return name, zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return DEFAULT_SLOT_ZONE, zoneinfo.ZoneInfo(DEFAULT_SLOT_ZONE)


def _slot(config, ch, tag, stream, now, names=None):
    """slot_state for a channel already known to be in a slot group (tag and stream from _event_stream). names, from
    record_names, holds the first-seen names instead of the file."""
    name = (stream or {}).get("name") or ""
    state = {"visible": False, "label": ch.get("name") or "", "parsed": None, "end": None, "name": name,
             "resolved": None, "title": "", "game": ""}
    if not name.strip():
        return state      # the stream is gone or nameless: nothing to show
    try:
        state["resolved"] = resolved_game(tag["provider"], tag["stream_id"], name)
    except Exception:  # noqa: BLE001 - the name alone still gives a guide
        log.exception("could not read the resolved slot games")
    zone_name, group_zone = _slot_zone(tag)
    try:
        if names is None:
            day, at = seen(tag["provider"], tag["stream_id"], name, zone_name)
        else:
            day, at = _note(names, tag["provider"], tag["stream_id"], name, zone_name)
    except Exception:  # noqa: BLE001 - a damaged names file must not take the playlist down
        log.exception("could not read the day a slot name was first seen")
        day, at = None, None
    zone = _zone(config)
    parsed = parse(name, zone, now, group_zone=group_zone, day=day, seen=at,
                   slot_labels=slot_labels(tag["provider"], (stream or {}).get("group")))
    state["parsed"] = parsed
    if parsed and parsed.get("label") and parsed.get("slot"):
        state["label"] = "%s %s" % (parsed["label"], parsed["slot"])
    kind = (parsed or {}).get("kind")
    if kind == "idle":
        return state
    game = state["resolved"]
    if game is not None and game.get("when") and kind == "event" and parsed["start"].isoformat() != game["when"]:
        game = state["resolved"] = None     # read at another start (the group's zone changed): not this name's game
    if game is not None and kind == "untimed" and game.get("stop") and now >= game["stop"] + OVERTIME:
        game = state["resolved"] = None     # the game it named is over: the slot is listed by its name alone
    if game is not None and kind in ("event", "untimed"):
        state["title"] = "%s: %s" % (parsed["league"] or parsed["label"], game["name"] or parsed["event"])
        state["game"] = game_key(game["game_id"], parsed["notes"])
    if kind == "event":
        hours = LEAGUES[parsed["league"]][2] if parsed.get("league") in LEAGUES else GENERIC_HOURS
        start = game["start"] if game is not None else parsed["start"]       # a resolved game's own airing
        end = (game or {}).get("stop") or start + datetime.timedelta(hours=hours)
        state["end"] = end
        today = start.astimezone(zone).date() == now.astimezone(zone).date()
        state["visible"] = now < end + OVERTIME and (start <= now or today)
        return state
    if parsed is None or kind == "untimed":
        state["visible"] = True   # a slot name that does not say NO EVENT: something is on
        return state
    if kind == "undated":
        # parse gives "undated" only without a group zone, so a slot never gets it; if it did, it is a matchup at
        # a time with no day, so something is on: shown, like untimed.
        state["visible"] = True
        return state
    state["visible"] = True       # a kind parse does not return today: never hide what cannot be read
    return state


# ESPN scoreboard paths that are a LEAGUES key, for a team game's title, genre and length.
TEAM_LEAGUES = {
    "football/nfl": "NFL", "basketball/nba": "NBA", "hockey/nhl": "NHL", "baseball/mlb": "MLB",
    "basketball/wnba": "WNBA", "soccer/usa.1": "MLS", "football/college-football": "NCAAF",
    "basketball/mens-college-basketball": "NCAAB",
}
SOCCER_HOURS = 2.0
_WOMEN = re.compile(r"\b(?:women|womens|w|ladies)\b")


def _women(name):
    return bool(_WOMEN.search(_key(name)))


def _team_hours(league):
    if league in TEAM_LEAGUES:
        return LEAGUES[TEAM_LEAGUES[league]][2]
    return SOCCER_HOURS if league.startswith("soccer/") else GENERIC_HOURS


def team_end(game, league):
    """When a team game ends: its own stop, else its start plus the league's length."""
    return game.get("stop") or game["start"] + datetime.timedelta(hours=_team_hours(league))


def _team_days(league, now, memo):
    """The league's cached games for yesterday, today and tomorrow (Eastern days), as {-1: games, 0: ..., 1: ...},
    each None when nothing is cached. Cache only: the full guide refresh fetches them (schedule.refresh). memo holds
    one call's answers (an M3U or a guide build), so each file is read once per call."""
    from app.guide import schedule
    out = {}
    for offset, day in zip((-1, 0, 1), schedule.days_around(now)):
        if (league, day) not in memo:
            memo[(league, day)] = schedule.cached_games(league, day)
        out[offset] = memo[(league, day)]
    return out


def _league_teams(league, memo):
    from app.guide import schedule
    if ("teams", league) not in memo:
        memo[("teams", league)] = schedule.cached_teams(league)
    return memo[("teams", league)]


def team_state(config, ch, now=None, memo=None):
    """Whether a team channel is listed in the M3U right now, and its game. None for a channel that is not in a
    team event group. Reads cached schedules only, never the network.

    {"visible", "game", "status", "name", "league", "end", "reason"}: name is the channel's own name (else the
    stream's). The team is the one team of the league's team list (ESPN's) the name matches; with no team list
    cached, the one side of the window's games it matches. status is "game" (a game today or airing now), "none"
    (a known team with no game today: hidden), "unknown_team" (the name matches no team, or more than one, or no side
    of a day TheSportsDB filled in for ESPN; reason "unknown" or "ambiguous") or "source_down" (no schedule cached for today). Listed: a game starting today in
    coax's zone that has not ended, a game airing now, an unknown team, no schedule. memo as in _team_days."""
    tag, stream = _event_stream(config, ch)
    if tag is None or tag.get("kind") != "teams":
        return None
    return _team(config, ch, tag, stream, now or clock(), {} if memo is None else memo)


def _team(config, ch, tag, stream, now, memo):
    league = tag.get("league") or ""
    name = _clean(ch.get("name") or (stream or {}).get("name") or "")
    state = {"visible": True, "game": None, "status": "source_down", "name": name, "league": league, "end": None,
             "reason": ""}

    def unknown(found):
        state.update(status="unknown_team", reason="ambiguous" if found else "unknown")
        return state

    women = _women(name)
    teams = _league_teams(league, memo)
    team = name
    if teams is not None:
        found = _hits(lambda level: {t["name"] for t in teams if t.get("name") and _women(t["name"]) == women
                                     and Espn._is(name, t, level)}) if name else set()
        if len(found) != 1:
            return unknown(found)
        team = found.pop()
    days = _team_days(league, now, memo)
    if days[0] is None:
        return state
    games = {}
    for day_games in days.values():
        for g in day_games or []:
            games.setdefault(g["id"], g)
    def match(level, pool=games.values()):
        return {side for g in pool for side in g.get("teams") or []
                if side and _women(side) == women and _same_team(team, side, level)}
    # A team from the list is matched to the boards' sides exactly (the two are ESPN's own names); with no list,
    # the channel's name is matched as loosely as it needs. A day TheSportsDB filled in for an ESPN league names
    # teams its own way ("Brighton and Hove Albion"), so its sides are matched as loosely as needed too.
    filled = [g for g in games.values() if g.get("source") == "thesportsdb"] if not league.startswith("tsdb:") else []
    filled_sides = _hits(lambda level: match(level, filled)) if team and filled else set()
    sides = ((match(0) if teams is not None else _hits(match)) if team else set()) | filled_sides
    if teams is None and len(sides) != 1:
        return unknown(sides)    # no team list: the window's games decide which team it is
    # Every game the team plays in, a derby (both sides match) included.
    mine = sorted((g for g in games.values() if any(side in sides for side in g.get("teams") or [])),
                  key=lambda g: g["start"])
    zone = _zone(config)
    state.update(status="none", visible=False)
    for i, g in enumerate(mine):
        aired = team_aired(g)       # Gracenote's airing, when a guide build matched it: the guide entry's times
        start, end = aired if aired else (g["start"], team_end(g, league))
        if now >= end + OVERTIME:
            continue
        if now >= end and any(o["start"] <= now for o in mine[i + 1:]):
            continue     # in its overtime hour, but the next game (a doubleheader's second) has started
        today = start.astimezone(zone).date() == now.astimezone(zone).date()
        if start <= now or today:
            state.update(visible=True, game=g, status="game", end=end)
        break     # the earliest game not over decides: on today, or on a later day
    if not state["visible"] and filled and not filled_sides:
        state.update(visible=True)   # TheSportsDB's names did not match: listed rather than hidden on a guess
        return unknown(set())
    return state


_NAMES_LOCK = threading.Lock()


def _names_path():
    from app import guide
    return os.path.join(guide.cache_dir(), "event-names.json")


_names_memo = {"stamp": None, "data": {}}
_NAMES_MEMO_LOCK = threading.Lock()   # a read never puts older data back over a write's (taken after _NAMES_LOCK)


def _read_names():
    """{"<provider>/<stream_id>": {"name", "day"}}; a missing or damaged file is an empty one. Read again only when
    the file changed (a tune's backup list reads it once per slot channel); a fresh copy for the caller to change."""
    path = _names_path()
    with _NAMES_MEMO_LOCK:
        return _read_names_locked(path)


def _read_names_locked(path):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        log.warning("could not read the slot names file (%s); starting fresh", exc)
        return {}
    stamp = (path, st.st_mtime_ns, st.st_size)
    if _names_memo["stamp"] != stamp:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as exc:
            log.warning("could not read the slot names file (%s); starting fresh", exc)
            data = {}
        _names_memo.update(stamp=stamp, data=data)
    return dict(_names_memo["data"])


def _note(names, provider_id, stream_id, name, zone, record=True):
    """Record now for a name that is new on its stream (in names); return (the day it was first seen, the moment
    or None). An entry written before the moment was kept has no moment: its day still counts. A URL in the name is
    left out, as the "events" index reads the names without, also in a name saved before that (it is saved again
    without). With record=False, only an already known day counts."""
    from app import guide
    name = guide.no_url(name)
    key = "%s/%s" % (provider_id, stream_id)
    entry = names.get(key)
    if isinstance(entry, dict) and isinstance(entry.get("name"), str) and guide.no_url(entry["name"]) == name:
        if record and entry["name"] != name:
            entry = names[key] = {**entry, "name": name}
        try:
            day = datetime.date.fromisoformat(entry.get("day"))
        except (TypeError, ValueError):
            day = None
        if day is not None:
            try:
                at = datetime.datetime.fromisoformat(entry["at"])
                at = at if at.tzinfo else None
            except (KeyError, TypeError, ValueError):
                at = None
            return day, at
    if not record:
        return None, None
    at = clock()
    day = at.astimezone(zoneinfo.ZoneInfo(zone)).date()
    names[key] = {"name": name, "day": day.isoformat(), "at": at.isoformat()}
    return day, at


def _write_names(names):
    from app.providers import catalog
    path = _names_path()
    with _NAMES_MEMO_LOCK:
        catalog.atomic_write_json(path, names)
        try:     # the memo holds what was written, even if a coarse clock gave the file its old stamp
            st = os.stat(path)
            _names_memo.update(stamp=(path, st.st_mtime_ns, st.st_size), data=dict(names))
        except OSError:
            _names_memo.update(stamp=None, data={})


def seen_day(provider_id, stream_id, name, zone):
    """The day (a date in zone) this exact name was first seen on the stream. A slot's name carries a time and
    no date, and providers leave yesterday's name up, so the day is when the name appeared, not today. An unseen
    or changed name records today."""
    return seen(provider_id, stream_id, name, zone)[0]


def seen(provider_id, stream_id, name, zone):
    """(seen_day's answer, the moment the name was first seen or None for an entry kept before moments were)."""
    key = "%s/%s" % (provider_id, stream_id)
    with _NAMES_LOCK:
        names = _read_names()
        before = dict(names.get(key) or {})
        found = _note(names, provider_id, stream_id, name, zone)
        if names.get(key) != before:
            try:
                _write_names(names)
            except OSError as exc:
                log.warning("could not keep the slot names: %s", exc)
        return found


def record_names(config, provider_id, loaded=None):
    """After a catalog refresh, and before the "events" index reads the provider's slots: note the name of every stream
    in its selected slot groups, so the day a name first appeared is the refresh that brought it, and the same for all
    who read it later. The catalog is loaded with the lock held: an older one never puts back a name. One file read and at most one write. Returns the
    names with the file's others, None without a slot group or after an error. Never raises. A dict `loaded` gets the
    streams it read under "streams", so the index is built from the same catalog as the names."""
    try:
        provider = next((p for p in config.get("providers") or [] if str(p.get("id")) == str(provider_id)), None)
        tags = (provider or {}).get("event_groups") or {}
        selected = set((provider or {}).get("groups") or [])
        zones = {g: _slot_zone(t)[0] for g, t in tags.items()
                 if isinstance(t, dict) and t.get("kind") == "slots" and g in selected}
        if not zones:
            return None
        from app.providers import catalog
        with _NAMES_LOCK:
            streams = (catalog.load(provider_id) or {}).get("streams") or []
            if loaded is not None:
                loaded["streams"] = streams
            names = _read_names()
            changed = False
            for stream in streams:
                zone = zones.get(stream.get("group"))
                if zone is None or stream.get("stream_id") is None:
                    continue
                key = "%s/%s" % (provider_id, stream.get("stream_id"))
                before = dict(names.get(key) or {})
                _note(names, provider_id, stream.get("stream_id"), stream.get("name") or "", zone)
                changed = changed or names.get(key) != before
            if changed:
                try:
                    _write_names(names)
                except OSError as exc:
                    log.warning("could not keep the slot names: %s", exc)
        return names
    except Exception:  # noqa: BLE001 - never break a refresh
        log.exception("could not record slot names for provider %s", provider_id)
        return None


# ----------------------------------------------------------------------
# Resolving slot names to real games
# ----------------------------------------------------------------------

RESOLVE_BACK = datetime.timedelta(hours=6)     # a slot game that started this long ago is still looked up
RESOLVE_AHEAD = datetime.timedelta(hours=48)   # and one starting this far ahead
RESOLVE_RETRY = datetime.timedelta(hours=2)    # a name no schedule had is asked again after this
_RESOLVED_LOCK = threading.Lock()
_RESOLVED_MEMO_LOCK = threading.Lock()   # short: a read never puts older games back over a write's
_resolved_memo = {"stamp": None, "data": {}}


def _resolved_path():
    from app import guide
    return os.path.join(guide.cache_dir(), "event-resolved.json")


def _read_resolved():
    """{"<provider>/<stream_id>": {"name", "at", "game"}} from cache/event-resolved.json, read again only when the
    file changed; a missing or damaged file is empty."""
    path = _resolved_path()
    with _RESOLVED_MEMO_LOCK:
        return _read_resolved_locked(path)


def _read_resolved_locked(path, memo=None, what="the resolved slot games"):
    memo = _resolved_memo if memo is None else memo
    try:
        st = os.stat(path)
    except OSError:
        return {}
    stamp = (path, st.st_mtime_ns, st.st_size)
    if memo["stamp"] != stamp:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            data = data if isinstance(data, dict) else {}
        except (OSError, ValueError) as exc:
            log.warning("could not read %s (%s)", what, exc)
            data = {}
        memo.update(stamp=stamp, data=data)
    return memo["data"]


_team_aired_memo = {"stamp": None, "data": {}}
_TEAM_AIRED_LOCK = threading.Lock()


def _team_aired_path():
    from app import guide
    return os.path.join(guide.cache_dir(), "event-team-airings.json")


def team_aired(g):
    """(start, stop) of Gracenote's airing of a team game, as the last guide build matched it (cache only), or None.
    A team channel is listed by it, so the M3U and the guide entry agree when Gracenote's times are not the
    schedule's."""
    with _RESOLVED_MEMO_LOCK:
        entry = _read_resolved_locked(_team_aired_path(), _team_aired_memo, "the team game airings").get(team_game_id(g))
    try:
        start, stop = datetime.datetime.fromisoformat(entry["start"]), datetime.datetime.fromisoformat(entry["stop"])
    except (KeyError, TypeError, ValueError):
        return None
    # A game ESPN moved since (a flex, a postponement) keeps its id: the old airing is not this game's any more.
    return (start, stop) if abs((start - g["start"]).total_seconds()) <= MATCH_HOURS * 3600 else None


def _keep_team_aired(found, now):
    """Store the Gracenote times a guide build matched ({team_game_id: (start, stop)}), dropping games that ended
    more than RESOLVE_BACK ago."""
    if not found:
        return
    with _TEAM_AIRED_LOCK:
        with _RESOLVED_MEMO_LOCK:
            old = _read_resolved_locked(_team_aired_path(), _team_aired_memo, "the team game airings")
        kept = {k: v for k, v in old.items() if not _stale(v, now)}
        kept.update({k: {"start": a.isoformat(), "stop": b.isoformat()} for k, (a, b) in found.items()})
        if kept == old:
            return
        from app.providers import catalog
        path = _team_aired_path()
        with _RESOLVED_MEMO_LOCK:
            catalog.atomic_write_json(path, kept)
            try:
                st = os.stat(path)
                _team_aired_memo.update(stamp=(path, st.st_mtime_ns, st.st_size), data=kept)
            except OSError:
                _team_aired_memo.update(stamp=None, data={})


def _stale(game, now):
    """A stored game (ISO times) that ended more than RESOLVE_BACK ago, or whose times cannot be read."""
    try:
        when = datetime.datetime.fromisoformat(game.get("stop") or game["start"])
    except (AttributeError, KeyError, TypeError, ValueError):     # AttributeError: an entry that is not a dict
        return True
    return when < now - RESOLVE_BACK


def resolved_game(provider_id, stream_id, name):
    """The real game a slot stream's current name was resolved to by resolve(), or None: {"source", "id", "title",
    "name", "place", "summary", "image", "start", "stop" (aware datetimes; stop may be None), "categories", "live",
    "new"}. Reads the cache only."""
    entry = _read_resolved().get("%s/%s" % (provider_id, stream_id))
    if not isinstance(entry, dict) or entry.get("name") != name or not isinstance(entry.get("game"), dict):
        return None
    g = entry["game"]
    if _stale(g, clock()):
        return None     # an untimed name left up after its game: read as unresolved until the next lookup
    try:
        return dict(g, game_id=g.get("game_id") or "%s:%s" % (g["source"], g["id"]), when=entry.get("when"),
                    start=datetime.datetime.fromisoformat(g["start"]),
                    stop=datetime.datetime.fromisoformat(g["stop"]) if g.get("stop") else None)
    except (KeyError, TypeError, ValueError):
        return None


def _lookups(config, now):
    """[("<provider>/<stream_id>", name, parsed, sides)] for every stream in a selected slot group whose name says
    a game is on from RESOLVE_BACK ago to RESOLVE_AHEAD ahead: a dated or timed name with one or two teams, or a
    name with two teams and no time. Names in another language are their own listing and are not looked up."""
    from app.providers import catalog
    zone = _zone(config)
    names = _read_names()
    out = []
    for provider in config.get("providers") or []:
        if provider.get("enabled", True) is False:
            continue
        selected = set(provider.get("groups") or [])
        zones = {g: _slot_zone(t) for g, t in (provider.get("event_groups") or {}).items()
                 if isinstance(t, dict) and t.get("kind") == "slots" and g in selected}
        if not zones:
            continue
        for stream in (catalog.load(provider.get("id")) or {}).get("streams") or []:
            tz = zones.get(stream.get("group"))
            name = stream.get("name") or ""
            if tz is None or stream.get("stream_id") is None or not name.strip():
                continue
            day, seen = _note(names, provider.get("id"), stream.get("stream_id"), name, tz[0])
            p = parse(name, zone, now, group_zone=tz[1], day=day, seen=seen,
                      slot_labels=slot_labels(provider.get("id"), stream.get("group")))
            if p is None or p["kind"] not in ("event", "untimed"):
                continue
            if any(_LANGUAGE.search(t) for t in [p["event"]] + p["notes"]):
                continue
            sides = p.get("sides") or _sides(p["event"])
            if p["kind"] == "event":
                if not now - RESOLVE_BACK <= p["start"] <= now + RESOLVE_AHEAD:
                    continue
                sides = sides or [p["event"]]
            elif len(sides) != 2:
                continue
            out.append(("%s/%s" % (provider.get("id"), stream.get("stream_id")), name, p, sides))
    return out


def _pick(sides, games, teams_of):
    """The one game (by id) whose teams are the sides: both of two sides, or the one side of a one-team name."""
    hits = _matches(sides, games, teams_of)
    return next(iter(hits.values())) if len(hits) == 1 else None


def _matches(sides, games, teams_of):
    """{id: game} of the games matching the sides at the closest level any of them matches (_hits)."""
    def match(level):
        found = {}
        for gid, g in games:
            teams = teams_of(g)
            if len(sides) == 2 and _same_game(sides, teams, level):
                found[gid] = g
            elif len(sides) == 1 and any(_same_team(sides[0], t[0], level) for t in teams):
                found[gid] = g
        return found
    return _hits(match)


AIRING_NEAR = datetime.timedelta(hours=1)   # a Gracenote airing and an ESPN game this close are one game


def _near(p, start, now):
    """Whether a game starting at start can be the one the name means."""
    if p["kind"] == "untimed":
        return now - RESOLVE_BACK <= start <= now + RESOLVE_AHEAD
    if len(p.get("sides") or []) == 2:
        return abs(start - p["start"]) <= datetime.timedelta(hours=MATCH_HOURS)
    return abs(start - p["start"]) <= CLOCK_NEAR


def _find(p, sides, guide, now):
    """The real game a slot name means, as resolved_game describes it, or None: Channels DVR's Gracenote guide
    first, then ESPN's scoreboards. Exactly one game, or nothing."""
    series = SERIES.get(p["league"])
    airings = [g for g in guide.games() if not g["alt"] and not (series and g["series"] != series)
               and _near(p, g["start"], now)]
    # One program airs live and again later: one program is one game, its live airing else the nearest one.
    target = p.get("start") or now
    airings.sort(key=lambda g: (not g["live"], abs((g["start"] - target).total_seconds())))
    programs = {}
    for g in airings:
        programs.setdefault(g["program"], g)
    # A live airing wins over a replay of another game of the same teams; two live matches stay ambiguous.
    # Levels over the whole live pool, so "Kansas" takes Kansas over a live Kansas State.
    live = [(k, g) for k, g in programs.items() if g["live"]]
    live_hits = list(_matches(sides, live, lambda g: g["teams"]).values())
    if len(live_hits) == 1:
        gracenote = live_hits[0]
    elif live_hits:
        gracenote = None
    else:
        gracenote = _pick(sides, list(programs.items()), lambda g: g["teams"])
    espn = _espn_find(p, sides, guide, now)
    if gracenote is not None:
        g = gracenote
        # ESPN's place only for the same airing: two games of the same teams can both be near the name.
        same = espn is not None and abs(espn["start"] - g["start"]) <= AIRING_NEAR
        # The game id keys the one-listing rule, and a team channel keys the same game by its schedule id
        # (espn:/tsdb-) even when Gracenote overlays its listing. So the slot keys by ESPN's id whenever the
        # name's ESPN game is the same two teams within MATCH_HOURS of the airing, not only within
        # AIRING_NEAR: a flexed start must not split one game into two listings (espn: here, gracenote:
        # there). gracenote: remains only when ESPN has no such game at all.
        near = espn is not None and abs(espn["start"] - g["start"]) <= datetime.timedelta(hours=MATCH_HOURS)
        return {"source": "gracenote", "id": g["program"], "title": g["title"], "name": g["event"] or p["event"],
                "place": espn["place"] if same else "", "summary": g["summary"], "image": g["image"],
                "start": g["start"], "stop": g["stop"],
                "categories": _dedupe_genres(g["genres"] + g["categories"]), "live": g["live"],
                "new": g["new"], "game_id": "espn:" + espn["id"] if near else "gracenote:" + g["program"]}
    if espn is None:
        return None
    g = espn
    return {"source": "espn", "id": g["id"], "title": g["league"], "name": g["name"], "place": g["place"],
            "summary": "", "image": g["logo"], "categories": [g["genre"]], "start": g["start"],
            # the length of ESPN's league (soccer 2 h), as a team channel gives the same game; a scoreboard day
            # kept before boards carried their path: the label's league
            "stop": g["start"] + datetime.timedelta(hours=_team_hours(g["path"]) if g.get("path") else
                                                    LEAGUES[p["league"]][2] if p.get("league") in LEAGUES else GENERIC_HOURS),
            "live": True, "new": True, "game_id": "espn:" + g["id"]}


def _espn_days(p, now):
    """The ESPN scoreboard days (Eastern) a name's game can be on: its start's day, or the lookup window's days
    for a name with no time."""
    eastern = zoneinfo.ZoneInfo("America/New_York")
    if p["kind"] == "event":
        return [p["start"].astimezone(eastern).strftime("%Y%m%d")]
    return sorted({(now + step).astimezone(eastern).strftime("%Y%m%d")
                   for step in (-RESOLVE_BACK, datetime.timedelta(0), RESOLVE_AHEAD / 2, RESOLVE_AHEAD)})


def _espn_find(p, sides, guide, now):
    """The one ESPN scoreboard game a slot name means, or None."""
    path = ESPN_PATHS.get(p["league"])
    games = {}
    for day in _espn_days(p, now):
        for g in guide.espn._day(day):
            if _near(p, g["start"], now) and (path is None or g.get("path") in (None, path)):
                games[g["id"]] = g
    return _pick(sides, list(games.items()), lambda g: g["teams"])


def resolve(config, now=None, guide=None):
    """Look up the real game behind every slot name from RESOLVE_BACK ago to RESOLVE_AHEAD ahead, and keep the
    answers in cache/event-resolved.json for resolved_game. A name already resolved is not asked again; a name no
    schedule had is asked again after RESOLVE_RETRY; a renamed slot is asked again at once. Entries for names no
    longer in the window are dropped. Run on a DVR sync pass after a provider refresh or a config change (never the
    five-minute tick) and in the full guide refresh. ESPN scoreboard days
    read within RESOLVE_RETRY come from disk. Returns the number of names newly resolved. Never raises."""
    try:
        now = now or clock()
        todo = _lookups(config, now)
        with _RESOLVED_LOCK:
            stored = dict(_read_resolved())
            kept, due = {}, []
            for key, name, p, sides in todo:
                entry = stored.get(key)
                when = p["start"].isoformat() if p.get("start") else ""
                # The same name read at another time (the group's zone was corrected) is a new question.
                if isinstance(entry, dict) and entry.get("name") == name and entry.get("when", when) == when:
                    try:
                        tried = datetime.datetime.fromisoformat(entry["at"])
                    except (KeyError, TypeError, ValueError):
                        tried = None
                    game = entry.get("game") if isinstance(entry.get("game"), dict) else None
                    fresh = tried is not None and now - tried < RESOLVE_RETRY
                    if game and _stale(game, now):
                        pass        # an untimed name left up after its game: look for the next one
                    elif game and (fresh or not str(game.get("game_id", "")).startswith("gracenote:")):
                        kept[key] = entry
                        continue
                    elif not game and fresh:
                        kept[key] = entry
                        continue
                    if game and not _stale(game, now):
                        # Matched in Gracenote only (ESPN was down): ask again for ESPN's id, keep it if none.
                        due.append((key, name, p, sides, entry))
                        continue
                due.append((key, name, p, sides, None))
            found = 0
            if due:
                guide = guide or Guide(config, now=now, espn=Espn(fresh=RESOLVE_RETRY))
                for key, name, p, sides, old in due:
                    game = _find(p, sides, guide, now)
                    if game is None and old is not None:
                        kept[key] = dict(old, at=now.isoformat())
                        continue
                    if game is None and (guide.incomplete or guide.espn._down):
                        continue    # a source did not answer: not a miss, asked again on the next pass
                    if game is not None:
                        if old is None or old.get("game", {}).get("game_id") != game.get("game_id"):
                            found += 1      # new, or a Gracenote-only match that now has ESPN's id
                        game = dict(game, start=game["start"].isoformat(),
                                    stop=game["stop"].isoformat() if game.get("stop") else None)
                    kept[key] = {"name": name, "at": now.isoformat(), "game": game,
                                 "when": p["start"].isoformat() if p.get("start") else ""}
            if kept != stored:
                from app.providers import catalog
                path = _resolved_path()
                with _RESOLVED_MEMO_LOCK:
                    catalog.atomic_write_json(path, kept)
                    try:     # the memo holds what was written, even if a coarse clock gave the file its old stamp
                        st = os.stat(path)
                        _resolved_memo.update(stamp=(path, st.st_mtime_ns, st.st_size), data=kept)
                    except OSError:
                        _resolved_memo.update(stamp=None, data={})
            if found:
                log.info("resolved %d slot name%s to a real game", found, "" if found == 1 else "s")
            return found
    except Exception:  # noqa: BLE001 - a lookup never stops a sync or a guide refresh
        log.exception("could not resolve slot names")
        return 0


def lineup_events(config, lineup_id, now=None, covered=None):
    """[(channel, parsed)] for the lineup's channels with an airing read from their name: every slot channel
    (event_group kind "slots"), and the other channels with no guide whose main stream's name is an event or says
    nothing is on. A channel whose guide is an XMLTV id counts as having none when its provider's XMLTV gave it no
    programs: covered is the set of channel ids that got some (None: unknown, count it as none). A slot channel is
    in whatever its guide setting, its programs and whether the M3U lists it right now, read as slot_state reads
    it (parsed is None for a name it cannot read). A lineup switched off, or one that takes Gracenote only (no
    XMLTV reaches Channels DVR), has none."""
    return [(ch, parsed) for ch, parsed, _state, _team in _lineup_events(config, lineup_id, now, covered)]


def _lineup_events(config, lineup_id, now=None, covered=None, tv_excluded=None):
    """lineup_events as (channel, parsed, slot_state, team_state) tuples (a state is None for a channel not in a
    group of that kind; a team channel has parsed None). Every
    team channel is in, like a slot channel."""
    from app.guide import output
    lineup = output.find_lineup(config, lineup_id)
    if lineup is None or lineup.get("enabled", True) is False or lineup.get("guide") == "gracenote":
        return []
    now = now or clock()
    zone = _zone(config)
    channels = {str(ch.get("id")): ch for ch in config.get("channels") or []}
    # listing applies enabled/provider checks and the TV-lineup only group rule, and keeps source-only event channels.
    shown = {str(ch.get("id")) for ch in output.listing(config, lineup, tv_excluded)}
    out, seen, memo = [], set(), {}
    for cid in lineup.get("channels") or []:
        ch = channels.get(str(cid))
        if ch is None or str(cid) in seen or str(cid) not in shown or not ch.get("uuid"):
            continue
        seen.add(str(cid))
        tag, stream = _event_stream(config, ch)
        kind = (tag or {}).get("kind")
        if kind == "slots":
            state = _slot(config, ch, tag, stream, now)
            out.append((ch, state["parsed"], state, None))   # the same reading as the M3U's, so they never disagree
            continue
        if kind == "teams":
            out.append((ch, None, None, _team(config, ch, tag, stream, now, memo)))
            continue
        source = guide_source(lineup.get("guide") or "per-channel", ch.get("guide") or {})
        # Programs in the file, an XMLTV id's or FastChannels' for the station, are its guide.
        if source == "gracenote" or (covered is not None and ch.get("id") in covered):
            continue
        ref = main_ref(config, ch)
        parsed = parse(_stream_name(ref), zone, now) if ref else None
        if parsed:
            out.append((ch, parsed, None, None))
    return out


def fingerprint(config, lineup_id):
    """What the lineup's event entries say, without the filler around them: the DVR sync rebuilds the guide when it
    changes (a catalog refresh gave a channel with no guide a new event name). Slot and team channels are in no
    output (output.source_only), so they have no entry here. An untimed name adds the text its guide entry is
    titled with: it has no key or start."""
    out = []
    for ch, p, state, team in _lineup_events(config, lineup_id):
        if team is None and state is None:
            out.append((ch.get("id"), p.get("kind"), p.get("key"), p["start"].isoformat() if p.get("start") else "",
                        (p.get("event") or "") if p.get("kind") == "untimed" else ""))
    return out


def _stamp(when):
    return when.astimezone(datetime.timezone.utc).strftime("%Y%m%d%H%M%S +0000")


_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")


def _dedupe_genres(values):
    """Category strings, stripped, deduped case-insensitively (first spelling wins), capped."""
    out, seen = [], set()
    for v in values or []:
        if not isinstance(v, str):
            continue
        v = v.strip()
        if v and v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return out[:20]


def _clean_xml(value):
    """XML 1.0-forbidden characters removed (incl. lone surrogates from JSON \\ud800 escapes):
    one bad string from a sports page must not make the whole guide unwritable."""
    return _XML_BAD.sub("", str(value or ""))


def _text(parent, tag, text, **attrs):
    elem = ET.SubElement(parent, tag, {k: _clean_xml(v) for k, v in attrs.items()})
    if text is not None:
        elem.text = _clean_xml(text)
    return elem


def _program(cid, start, stop, title, desc="", logo=""):
    elem = ET.Element("programme", {"start": _stamp(start), "stop": _stamp(stop), "channel": f"coax-{cid}"})
    _text(elem, "title", title, lang="en")
    if desc:
        _text(elem, "desc", desc, lang="en")
    from app.guide import xmltv as _xmltv
    if _xmltv._icon_url(logo):
        _text(elem, "icon", None, src=_xmltv._icon_url(logo))
    return elem


def entries(config, lineup_id, now=None, covered=None, listed=(), guide=None, tv_excluded=None):
    """XMLTV channel and program elements for the lineup's event channels: (channels, programs).
    covered as in lineup_events; listed holds channel ids that already have a channel element; guide is the
    rebuild's Guide (one for every lineup, so Channels DVR is asked once).
    A slot channel's display name is its slot label. A listed slot whose name cannot be read is shown like an
    untimed one, titled with the stream's name; a hidden one (no name) gets its channel element only. A team
    channel keeps its own name: its game today, else "No game today"; with an unknown team or no schedule, its
    name for a few hours first."""
    now = now or clock()
    hour = now.astimezone(datetime.timezone.utc).replace(minute=0, second=0, microsecond=0)
    until = hour + datetime.timedelta(hours=FILLER_HOURS)
    zone = _zone(config)
    guide = guide or Guide(config, now=now)
    channels, programs = [], []
    warned, aired = set(), {}
    for ch, p, state, team in _lineup_events(config, lineup_id, now, covered, tv_excluded):
        nothing = "No game today"   # team channels only: a slot with nothing on says nothing (it is hidden)
        if team is not None and team["status"] == "unknown_team" and team["name"] not in warned:
            warned.add(team["name"])
            log.warning("team channel %r matches %s team in %s; listed with no game", team["name"],
                        "more than one" if team["reason"] == "ambiguous" else "no", team["league"])
        airing = None
        if team is not None:
            airing = _team_airing(team, guide, zone, ch.get("logo") or "") if team["game"] else None
            if team.get("aired"):
                aired[team_game_id(team["game"])] = team["aired"]
        elif p is not None and state is not None and state.get("resolved") and p["kind"] in ("event", "untimed"):
            airing = game_airing(p, state["resolved"], guide, zone)
        elif p is not None and p["kind"] not in ("idle", "untimed"):
            airing = _airing(p, guide.match(p), guide, zone)
        card = fight_card(p, guide, now) if team is None else ""
        picture = ""
        if not card and team is None and p is not None and (
                airing is None or airing["desc"] == p["event"] + "".join(" (%s)" % n for n in p["notes"])):
            card, picture = event_blurb(p, guide, now)    # only the name describes it: a source's listing
        if card and airing is not None:
            airing["desc"] = card     # who is fighting says more than the card's name again
            airing["image"] = airing["image"] or picture
        if p is not None and p["kind"] == "undated" and airing is None:
            continue    # a time with no day that Gracenote does not place: no airing, as before
        cid, logo = ch["id"], ch.get("logo") or ""
        if cid not in listed:
            elem = ET.Element("channel", {"id": f"coax-{cid}"})
            _text(elem, "display-name", (state["title"] or state["label"]) if state is not None
                  else ch.get("name") or "")
            from app.guide import xmltv as _xmltv
            if _xmltv._icon_url(logo):
                _text(elem, "icon", None, src=_xmltv._icon_url(logo))
            channels.append(elem)
        if team is not None:
            if team["status"] in ("unknown_team", "source_down"):
                # Listed with no schedule to go by: its name for a few hours, so the guide cell is never empty.
                on = hour + datetime.timedelta(hours=GENERIC_HOURS)
                programs.append(_program(cid, hour, on, team["name"] or ch.get("name") or "", logo=logo))
                programs.append(_program(cid, on, until, nothing, logo=logo))
                continue
        elif p is None and not (state is not None and state["visible"]):
            continue    # a slot with no name: hidden from the M3U, nothing to say in the guide
        elif p is None or (p["kind"] == "untimed" and airing is None):
            # Something is on and nobody says when: its name for as long as the provider keeps it there.
            title = p["event"] if p is not None else (state["name"].strip() or state["label"])
            programs.append(_program(cid, hour, until, title, card, picture or logo))
            continue
        if airing is None:
            if team is not None:
                programs.append(_program(cid, hour, until, nothing, logo=logo))
            continue
        start, stop = airing["start"], airing["stop"]
        if start > hour:
            # The hours before it, one program an hour: when it starts on both coasts and how long that is, then
            # the event's own description and artwork. Never the airing's title or genres: a Sports genre makes
            # Channels DVR list each row as a sports program, left with "No airings" once the event starts.
            kick = airing["kickoff"]
            west, east = (kick.astimezone(zoneinfo.ZoneInfo(z)) for z in ("America/Los_Angeles", "America/New_York"))
            today = now.astimezone(west.tzinfo).date() == west.date()
            times = "%s / %s%s" % (west.strftime("%-I:%M %p %Z"), "" if east.date() == west.date() else east.strftime("%a "),
                                   east.strftime("%-I:%M %p %Z"))
            about = airing["desc"] if airing["desc"] and airing["desc"] != airing["name"] else ""
            # Hourly rows only for the last day before kickoff. A name dated weeks out used to write ~500
            # programmes per channel into the lineup XMLTV, bloating the file and slowing the DVR's guide
            # ingest; before that window one programme carries the same "starts ..." text for the whole span.
            rows_from = max(hour, (kick - datetime.timedelta(hours=24)).astimezone(datetime.timezone.utc)
                            .replace(minute=0, second=0, microsecond=0))
            if rows_from > hour:
                left = max(int((kick - hour).total_seconds() // 60), 0)
                wait = " ".join(x for x in ("%d h" % (left // 60) if left >= 60 else "", "%d min" % (left % 60) if left % 60 else "") if x)
                text = "Starts %s, %s%s.%s" % (west.strftime("%a %b %-d"), times, ", in " + wait if wait else "",
                                               " " + about if about else "")
                soon = _program(cid, hour, rows_from, "%s%s: %s" % ("" if today else west.strftime("%a "), times, airing["name"]),
                                text, airing["image"] or logo)
                if wait:
                    _text(soon, "sub-title", "Starts in " + wait, lang="en")
                programs.append(_order(soon))
            at = rows_from
            while at < start:
                end = min(at + datetime.timedelta(hours=1), start)
                left = max(int((kick - at).total_seconds() // 60), 0)
                wait = " ".join(x for x in ("%d h" % (left // 60) if left >= 60 else "", "%d min" % (left % 60) if left % 60 else "") if x)
                text = "Starts %s, %s%s.%s" % (west.strftime("%a %b %-d"), times, ", in " + wait if wait else "",
                                               " " + about if about else "")
                soon = _program(cid, at, end, "%s%s: %s" % ("" if today else west.strftime("%a "), times, airing["name"]),
                                text, airing["image"] or logo)
                if wait:
                    _text(soon, "sub-title", "Starts in " + wait, lang="en")     # the line under the title in a grid
                programs.append(_order(soon))
                at = end
        elem = _program(cid, start, stop, airing["title"], logo=airing["image"] or logo)
        if airing["title"] != airing["name"]:
            _text(elem, "sub-title", airing["name"], lang="en")
        _text(elem, "desc", airing["desc"], lang="en")
        for cat in airing["categories"]:
            _text(elem, "category", cat, lang="en")
        _text(elem, "episode-num", "episode/" + airing["key"], system="coax")
        _text(elem, "date", airing["kickoff"].astimezone(zone).strftime("%Y%m%d"))
        if airing["live"]:
            _text(elem, "live", None)
        _text(_text(elem, "video", None), "quality", "HDTV")
        if airing["new"]:
            _text(elem, "new", None)
        for tid in airing["teams"]:
            _text(elem, "team-id", tid, system="tms")
        programs.append(_order(elem))
        if stop < until:
            # The channel stays listed for OVERTIME past the game's end: its title covers that hour, so a game
            # running long is not called over. No episode id, so nothing records it on its own.
            tail = min(stop + OVERTIME, until)
            if tail > hour:
                programs.append(_program(cid, max(stop, hour), tail, airing["title"], airing["name"],
                                         airing["image"] or logo))
            if tail < until and team is not None:
                programs.append(_program(cid, max(tail, hour), until, nothing, logo=logo))
    try:
        _keep_team_aired(aired, now)
    except Exception:  # noqa: BLE001 - the listing falls back to the schedule's length
        log.exception("could not keep the team game airings")
    return channels, programs


_UFC_NUMBER = re.compile(r"\bufc\s*(\d{2,3})\b", re.I)
_PART = re.compile(r"\b(?:(?P<early>early\s+prelim)|(?P<prelims>prelim)|(?P<main>main\s*card))", re.I)
# ESPN names no segments: the bouts of one segment share a start time, so two times are prelims and the main card,
# three are early prelims, prelims and the main card. Any other count is read as one card.
CARD_PARTS = {2: ("prelims", "main"), 3: ("early", "prelims", "main")}
CARD_ALSO = 5    # bouts listed after the first one; a guide cell has little room, the rest are counted ("and 7 more")


def fight_card(p, guide, now):
    """The description of a UFC card for a name parse read, or "": the main event, then the other bouts from the
    top of the card down, each with its weight class, then the venue and the name's notes. From the mma/ufc
    scoreboard days Espn._day reads for a lookup (read again once the kept copy is RESOLVE_RETRY old; the
    events-only rebuild reads the kept copy, so both give the same text). The card is the one with the name's
    number ("UFC 334"), else the one with a fighter whose last name is in the name, else, for a name with no
    fighters, the only card of its days; a name with a number never takes another card. "UFC" is all the name must say, so "Fight Nigh" still matches. A name for one part (early
    prelims, prelims, main card) lists that part's bouts when the card has it."""
    if p is None or p.get("kind") not in ("event", "untimed"):
        return ""
    said = " ".join([p["event"]] + p["notes"])
    words = set(_key(said).split())
    if "ufc" not in words | set(_key(p.get("label") or "").split()):
        return ""
    if p["kind"] == "event" and not (now - RESOLVE_BACK <= p["start"]
                                     <= now + datetime.timedelta(days=ESPN_AHEAD_DAYS)):
        return ""     # as Espn.game: a name left up from last week, or a card far ahead, asks nothing
    cards = list({g["id"]: g for day in _espn_days(p, now) for g in guide.espn._day(day) if g.get("card")}.values())
    number = _UFC_NUMBER.search(said)
    # "UFC 334: Main Card" parses as the label UFC and the slot 334: a three-digit slot may be the card's number
    # ("UFC 01:" is a slot of a UFC group). Tried after the fighters, since a group's slots can also run past 100.
    slot = _UFC_NUMBER.search("%s %s" % (p.get("label") or "", p.get("slot") or "")
                              if len(str(p.get("slot") or "")) == 3 else "")

    def numbered(n):
        hits = [g for g in cards if n in _UFC_NUMBER.findall(g["name"])]
        if not hits:
            # A weigh-in or a press conference is on a day before its card: the numbered card is also looked for
            # in the scoreboard days already kept (no request), up to ESPN_AHEAD_DAYS past the name's own days.
            days = _espn_days(p, now)
            last = (datetime.datetime.strptime(days[-1], "%Y%m%d")
                    + datetime.timedelta(days=ESPN_AHEAD_DAYS)).strftime("%Y%m%d")
            hits = list({g["id"]: g for day, games in _kept_days().items() if days[0] <= day <= last
                         for g in games if g.get("card") and n in _UFC_NUMBER.findall(g["name"])}.values())
        return hits
    if number:
        hits = numbered(number.group(1))
    else:
        hits = [g for g in cards
                if any(_key(f).split()[-1:] and _key(f).split()[-1] in words for b in g["card"] for f in b["fighters"])]
        if not hits and slot:
            hits = numbered(slot.group(1))
        elif not hits and len(p.get("sides") or _sides(p["event"])) != 2:
            hits = cards    # names no fighters: the only card there is; fighters no card has take none
    if len(hits) != 1:
        return ""
    card = bouts = hits[0]["card"]
    times = sorted({b["start"] for b in card if b["start"]})
    part = _PART.search(said)
    parts = CARD_PARTS.get(len(times), ())
    if part and part.lastgroup in parts:
        bouts = [b for b in card if b["start"] == times[parts.index(part.lastgroup)]]
    text = _bout_text(bouts, hits[0].get("main_named", False) and bouts[-1] is card[-1])
    if hits[0].get("place"):
        text += " " + hits[0]["place"] + "."
    return text + "".join(" (%s)" % n for n in p["notes"])


def espn_card(event):
    """The Sports schedule has the whole event, including every competition on its scoreboard."""
    bouts, main = _card(event)
    return _bout_text(bouts, main) if bouts else ""


_VERSUS = re.compile(r"\s+(?:vs?\.?|versus)\s+", re.I)


def fight_subtitle(title, desc):
    """Use the billed main event for a card with a generic title. Keep an individual part's own billing."""
    if _VERSUS.search(title) or _CARD_PART.search(title):
        return title
    # _bout_text puts the weight class, other bouts and venue after the headliners.
    match = re.match(r"Main event:\s*([^\n(]+?)(?= \(|\. (?:Also:|At )|\n|$)", desc, re.I)
    if match:
        names = match[1].rstrip(". ")
        if len(_VERSUS.split(names)) == 2 and not re.search(r"\?|\b(?:TBA|TBD)\b", names, re.I):
            return names
    return title


def _bout_text(bouts, main):
    lines = ["%s vs. %s" % tuple(b["fighters"])
             + (" (%s%s)" % (b["weight"], " title" if b["title"] else "") if b["weight"] else "")
             for b in reversed(bouts)]
    text, label = "", "Bouts"
    if main:
        text, label, lines = "Main event: %s. " % lines[0], "Also", lines[1:]
    if lines:
        more = len(lines) - CARD_ALSO
        text += "%s: %s%s. " % (label, "; ".join(lines[:CARD_ALSO]), "; and %d more" % more if more > 0 else "")
    return text.strip()


def game_key(game_id, notes=()):
    """The episode id of a real game: the same game is one listing on every channel that carries it (a team
    channel, a slot, another provider's slot), and one recording. Notes that make it another program (a language,
    a fight card's part) keep it apart."""
    other = _distinct_notes(notes)
    return hashlib.sha1("|".join([game_id] + other).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def team_game_id(g):
    """A team schedule game's id in the resolver's form: ESPN's event id, or TheSportsDB's."""
    gid = str(g.get("id") or "")
    return gid if gid.startswith("tsdb-") else "espn:" + gid


def _team_airing(team, guide, zone, logo):
    """A team channel's game as an airing, built like a slot's resolved game (game_airing), so a game on a team
    channel and on a slot shows the same guide entry and shares one listing. Gracenote's listing of it, when
    Channels DVR's guide has one, gives the title, summary, picture and times."""
    g, league = team["game"], team["league"]
    key = TEAM_LEAGUES.get(league)
    teams = (list(g.get("teams") or []) + ["", ""])[:2]
    name = "%s at %s" % (teams[0], teams[1])
    sport = league.split("/")[0]
    genre = LEAGUES[key][1] if key else SPORTS.get(sport, sport.replace("-", " ").capitalize())
    game = {"source": "espn", "id": str(g.get("id") or ""), "game_id": team_game_id(g),
            "title": LEAGUES[key][0] if key else g.get("league") or name, "name": name, "place": g.get("place") or "",
            "summary": "", "image": g.get("home_logo") or "", "start": g["start"], "stop": team["end"],
            "categories": [genre] if genre else [], "live": True, "new": True}
    p = {"kind": "event", "sides": [t for t in teams if t], "event": name, "notes": [], "league": key or "",
         "label": key or "", "start": g["start"]}
    found = guide.match(p) if len(p["sides"]) == 2 else None
    if found is not None:
        team["aired"] = (found["start"], found["stop"])    # kept by entries for the team's listing (team_aired)
        game.update(source="gracenote", id=found["program"], title=found["title"] or game["title"],
                    name=found["event"] or name, summary=found["summary"], image=found["image"] or game["image"],
                    start=found["start"], stop=found["stop"],
                    categories=_dedupe_genres(found["genres"] + found["categories"]),
                    live=found["live"], new=found["new"])
    return game_airing(p, game, guide, zone, logo, team_ids=False)


def game_airing(p, game, guide, zone, logo="", team_ids=True):
    """The airing of a real game (a slot name resolve() matched, or a team channel's scheduled game): Gracenote's
    title and times when it listed the game, else the league's title as Gracenote writes it ("NFL Football") or the
    schedule's league; the matchup as the episode; the venue and the kickoff in coax's zone in the description;
    START_PAD before an unlisted kickoff, for the league's length; the id from game_key."""
    notes = "".join(" (%s)" % n for n in p["notes"])
    league = LEAGUES.get(p["league"])
    title = (game["title"] if game["source"] == "gracenote" else "") or (league[0] if league else "") \
        or game["title"] or game["name"] or p["event"]
    name = game["name"] or p["event"]
    kickoff = game["start"].astimezone(zone)
    when = kickoff.strftime("%a %b %-d, %-I:%M %p ") + (kickoff.tzname() or "")
    if game["source"] == "gracenote":
        start, stop = game["start"], game["stop"]
        desc = game["summary"] or name
    else:
        hours = league[2] if league else GENERIC_HOURS
        start = game["start"] - START_PAD
        stop = game["stop"] or game["start"] + datetime.timedelta(hours=hours)
        desc = name
    desc = desc.rstrip(".") + (". At " + game["place"] if game.get("place") else "") + ". " + when.strip() + "." + notes
    ids = guide.team_ids(dict(p, sides=p.get("sides") or _sides(p["event"]))) \
        if team_ids and game["source"] != "gracenote" else []
    return {"title": title, "name": name, "desc": desc,
            "image": game["image"] or logo or guide.espn.logo(p["league"], p), "kickoff": game["start"],
            "start": start, "stop": stop or start + datetime.timedelta(hours=GENERIC_HOURS),
            "categories": _dedupe_genres([c for c in game["categories"] if c] + list(CATEGORIES)),
            "live": game["live"], "new": game["new"], "teams": ids,
            "key": game_key(game.get("game_id") or "%s:%s" % (game["source"], game["id"]), p["notes"])}


def _airing(p, game, guide, zone, default_stop=None):
    """What the airing says: Gracenote's own listing when the guide has the game, else what the name gives."""
    notes = "".join(" (%s)" % n for n in p["notes"])
    if game is not None:
        # Gracenote's title, matchup, description, picture and times. No team ids here: the user's guide already
        # lists this game on a real channel, and a team pass would record it twice if Channels DVR does not take
        # the two for one program.
        name = game["event"] or p["event"]
        key = p["key"] if p["kind"] == "event" else _identity(p["league"], p["label"],
                                                              game["start"].astimezone(zone).date(), p["event"],
                                                              p["notes"])
        cats = _dedupe_genres(game["genres"] + game["categories"] + list(CATEGORIES))
        return {"title": game["title"] or name, "name": name, "desc": (game["summary"] or name) + notes,
                "image": game["image"] or guide.espn.logo(p["league"], p), "kickoff": game["start"],
                "start": game["start"],
                "stop": game["stop"], "categories": cats,
                "live": game["live"], "new": game["new"], "teams": [], "key": key}
    if p["kind"] != "event":
        return None
    espn = guide.espn.game(p) if not p["league"] else None
    if espn is not None:
        # A game only a streaming service carries, as ESPN's scoreboard lists it.
        desc = (espn["name"] + (". At " + espn["place"] if espn["place"] else "")) + notes
        return {"title": espn["league"] or espn["name"], "name": espn["name"], "desc": desc, "image": espn["logo"],
                "kickoff": espn["start"], "start": espn["start"] - START_PAD, "stop": espn["start"] + datetime.timedelta(hours=GENERIC_HOURS),
                "categories": [espn["genre"]] + list(CATEGORIES), "live": True, "new": True, "teams": [],
                "key": p["key"]}
    title, genre, hours = LEAGUES.get(p["league"], (p["event"], "", GENERIC_HOURS))
    stop = default_stop if default_stop and not p["league"] else p["start"] + datetime.timedelta(hours=hours)
    # A game only the provider carries: its team ids let a team pass record it.
    return {"title": title, "name": p["event"], "desc": p["event"] + notes,
            "image": guide.espn.logo(p["league"], p), "kickoff": p["start"], "start": p["start"] - START_PAD,
            "stop": stop,
            "categories": ([genre] if genre else []) + list(CATEGORIES), "live": True, "new": True,
            "teams": guide.team_ids(p), "key": p["key"]}


# The hours before an event ("6:00 PM PST / 9:00 PM EST: ...", "Sat 6:00 ...") and a team channel's filler.
_NOT_A_PROGRAM = re.compile(r"^(?:(?:[a-z]{3} )?\d{1,2}:\d\d [ap]m [a-z]{2,5} / |no (?:event|game) (?:scheduled|today))", re.I)


def _main_ppv(name, sport):
    """A main broadcast by label or proven fight match. Check the whole name, including notes and replay tags."""
    if sport and sport != "Combat":
        return False
    text = _key(name)
    if not sport and not re.search(r"\b(?:ppv|pay ?per ?view|main ?card)\b", text):
        return False
    parts = re.sub(r"\bmain ?card\b", "", text)
    return not (_REPLAY.search(text) or card_parts(parts) or re.search(r"\bpress\b", parts))


def stream_airing(config, provider, stream, now=None, memo=None):
    """What one provider stream says is on, for the Guide page's search: {"title", "subtitle", "desc", "image",
    "categories", "start", "stop"} with aware datetimes, or None. The stream is read as a channel holding only it would be, so
    the page and the M3U read a name the same way: a stream in a tagged and selected slot or team group, or any
    stream whose name parse reads as a dated event. start is the listed start (the kickoff), never START_PAD
    earlier. No network: cached schedules only, no Channels DVR lookup, no team ids. A slot with no time on its name
    is on from the current hour for FILLER_HOURS, as in entries. Idle slots, team streams with no game, and
    titles that are only placeholder text give None. memo (one rebuild's) shares the zone, the Guide and the
    team schedules between streams."""
    now = now or clock()
    memo = {} if memo is None else memo
    name = stream.get("name") or ""
    logo = stream.get("logo") or ""
    if "zone" not in memo:
        memo["zone"] = _zone(config)
    zone = memo["zone"]
    if ("guide",) not in memo:
        memo[("guide",)] = Guide({}, now=now, espn=Espn(offline=True))
    guide = memo[("guide",)]
    group = stream.get("group")
    tags = provider.get("event_groups") or {}
    tag = tags.get(group) if group and group in (provider.get("groups") or []) else None
    airing = p = None
    if isinstance(tag, dict) and tag.get("kind") in ("slots", "teams"):
        tag = {**tag, "provider": provider.get("id"), "stream_id": stream.get("stream_id")}
        ch = {"streams": [{"provider": provider.get("id"), "stream_id": stream.get("stream_id")}]}
        if tag["kind"] == "teams":
            state = _team(config, ch, tag, stream, now, memo)
            airing = _team_airing(state, guide, zone, logo) if state["game"] else None
        else:
            state = _slot(config, ch, tag, stream, now, memo.get("names"))
            p = state["parsed"]
            if p is not None and state.get("resolved") and p["kind"] in ("event", "untimed"):
                airing = game_airing(p, state["resolved"], guide, zone)
            elif p is None or p["kind"] == "untimed":
                title = p["event"] if p is not None else name.strip()
                if title and (p is not None or state["visible"]):
                    hour = now.astimezone(datetime.timezone.utc).replace(minute=0, second=0, microsecond=0)
                    airing = {"title": title, "name": title, "desc": "", "image": "", "kickoff": hour,
                              "start": hour, "stop": hour + datetime.timedelta(hours=FILLER_HOURS)}
    elif any(c.isdigit() for c in name):    # a dated event needs a date and a time: most names have no digit
        p = parse(name, zone, now)
    details = None
    if p is not None and p["kind"] == "event":
        key = (str(provider.get("id")), str(stream.get("stream_id")), name)
        details = memo.get("event_details", {}).get(key)
        if details and not details[0] <= p["start"].timestamp() <= details[1]:
            details = None
        if airing is None:
            sport = details[4] if details and len(details) > 4 else None
            stop = None
            if _main_ppv(name, sport):
                # The matched broadcast ends at the listed time even if this feed joins it late.
                start = p["start"].timestamp()
                listed = details[6] if details and len(details) > 6 else None
                end = start + PPV_HOURS * 3600
                if isinstance(listed, int) and start < listed <= start + MAX_AIRING_SECONDS:
                    end = listed
                elif details and len(details) > 5 and details[5] and not card_parts(name):
                    # Only whole-card feeds can borrow an estimate. A later clock may be the main.
                    card_end, main_known = details[5]
                    if start < card_end and (main_known or end < card_end):
                        end = card_end
                stop = datetime.datetime.fromtimestamp(end, p["start"].tzinfo)
            airing = _airing(p, guide.match(p), guide, zone, default_stop=stop)
    card = fight_card(p, guide, now) if airing is not None else ""
    if airing is not None and p is not None:
        notes = "".join(" (%s)" % n for n in p["notes"])
        needs_text = not card and (not airing["desc"] or airing["desc"] == p["event"] + notes)
        if details:
            _, _, summary, picture = details[:4]
            if needs_text and summary:
                card = summary + notes
            airing["image"] = airing["image"] or picture
        if needs_text and not card:
            card, picture = event_blurb(p, guide, now)    # as entries: the kept listing
            airing["image"] = airing["image"] or picture
    if card:
        airing["desc"] = card     # as entries
    return _shown(airing, logo)


def channel_airing(config, ch, now=None, memo=None):
    """stream_airing for a coax channel in a team group: its own name says the team, as in the lineup XMLTV
    (team_state). None for any other channel. memo as in stream_airing."""
    tag, stream = _event_stream(config, ch)
    if (tag or {}).get("kind") != "teams":
        return None
    now = now or clock()
    memo = {} if memo is None else memo
    if "zone" not in memo:
        memo["zone"] = _zone(config)
    state = _team(config, ch, tag, stream, now, memo)
    logo = ch.get("logo") or ""
    if ("guide",) not in memo:
        memo[("guide",)] = Guide({}, now=now, espn=Espn(offline=True))
    return _shown(_team_airing(state, memo[("guide",)], memo["zone"], logo) if state["game"] else None, logo)


def placed(name, zone, now, start, title, subtitle):
    """Whether a program in Channels DVR is the game Gracenote placed for an undated name ("1pm Ravens at Bills"), as
    entries places it (Guide.match): the same two teams at that time of day. The program is coax's own airing coming
    back, or one of a game the name no longer has."""
    p = parse(name, zone, now)
    if not p or p["kind"] != "undated":
        return False
    guide = Guide({}, now=now, espn=Espn(offline=True))
    sides = _sides(subtitle) or _sides(title)
    guide._games = [{"series": SERIES.get(p["league"]), "program": "", "start": start, "live": False, "alt": False,
                     "teams": [(side, "") for side in sides]}]
    return guide.match(p) is not None


def _shown(airing, logo):
    if airing is None:
        return None
    title = airing["title"]
    if not title.strip() or PLACEHOLDER.match(title.strip()) or _NOT_A_PROGRAM.match(title.strip()):
        return None
    return {"title": title, "subtitle": airing["name"] if airing["name"] != title else "", "desc": airing["desc"],
            "categories": airing.get("categories") or [],
            "image": airing["image"] or logo, "start": airing["kickoff"], "stop": airing["stop"]}


# Child order of a program element in the XMLTV DTD, which strict readers check.
_ORDER = ("title", "sub-title", "desc", "date", "category", "icon", "episode-num", "video", "new", "live", "team-id")


def _order(elem):
    kids = sorted(list(elem), key=lambda k: _ORDER.index(k.tag) if k.tag in _ORDER else len(_ORDER))
    for kid in list(elem):
        elem.remove(kid)
    elem.extend(kids)
    return elem


# Suggesting an event tag for a provider group (the Groups dialog): from the cached catalog and team lists only,
# never saved for the user.
SUGGEST_MIN = 4            # a group with fewer streams is never suggested
SUGGEST_SHARE = 0.5        # this share of a slot group's names are slots: events, or slots with nothing on
SUGGEST_LINEAR = 0.2       # fewer than this share may be 24/7 channels
SUGGEST_TEAMS = 3          # this many names of a team group each name exactly one team of the league
_SLOT_WORD = re.compile(r"\b(?:ppv|pay[\s-]?per[\s-]?view|events?|game\s?pass|peacock|dazn|%s)\b|espn\s?\+"
                        % "|".join(LEAGUES), re.I)
_NOTHING_ON = re.compile(r"\bno (?:scheduled )?(?:events?|games?|match(?:es)?)\b", re.I)
_ALWAYS_ON = re.compile(r"\b24\s?/\s?7\b")
_REPLAY = re.compile(r"\b(?:replays?|encore|classics?|highlights)\b", re.I)
# a zone counts only straight after a time ("08:15 PM ET", "19:30 CET"), never in a label ("DAZN UK 01") or a title
_SAID_ZONE = re.compile(r"(?:\d{1,2}:\d{2}(?:\s*[aApP]\.?[mM]\.?)?|\b\d{1,2}\s*[aApP]\.?[mM]\.?)\s*\(?(%s)\b"
                        % _ZONE, re.I)


def suggest_group(provider_id, group, names, now=None, memo=None):
    """What a provider group's stream names look like: {"kind": "slots", "zone": IANA name or "", "why"} or
    {"kind": "teams", "league", "why"}, or None for an ordinary group. Evidence, never the group's name alone:

    - slots: SUGGEST_SHARE of the names are slot names (a dated or timed event, a matchup, or a slot with nothing
      on), fewer than SUGGEST_LINEAR are 24/7 channels, fewer than half replays, and at least two names say an
      event or "no event" in words (one when the group's name has a slot word: PPV, Events, a league, ESPN+). A
      group of numbered channels and nothing else ("Sports 1" to "Sports 9") is never suggested.
    - teams: the group's name names a league with a team list on disk, and SUGGEST_TEAMS names each name exactly
      one of its teams.

    zone is set only when the names state one (ET, PT ...; the most stated wins): a bare time cannot say its clock,
    so the user picks it otherwise.
    """
    names = [n for n in (_clean(n or "") for n in names) if n]
    if len(names) < SUGGEST_MIN:
        return None
    now = now or clock()
    memo = {} if memo is None else memo
    # shortcut: names are not checked against real schedules (the research note's "fixtures"), add that if a
    # linear group is ever suggested on its names.
    labels = slot_labels(provider_id, group)
    guess = zoneinfo.ZoneInfo(DEFAULT_SLOT_ZONE)     # only to read the names' shapes; never offered as the zone
    slots = said = linear = replay = 0
    zones = collections.Counter()
    for name in names:
        linear += bool(_ALWAYS_ON.search(name))
        replay += bool(_REPLAY.search(name))
        try:
            p = parse(name, guess, now, group_zone=guess, slot_labels=labels)
        except Exception:  # noqa: BLE001 - one odd name never stops the dialog
            p = None
        if not p:
            continue
        matchup = len(p.get("sides") or _sides(p.get("event") or "")) == 2
        if p["kind"] == "untimed" and not matchup:
            continue      # "Sports 03: Sky Sports Football": any text after a numbered label, a channel as likely
        slots += 1
        if _NOTHING_ON.search(name) or p["kind"] == "event" or matchup:
            said += 1
        z = _SAID_ZONE.search(name) if p["kind"] in ("event", "undated") else None
        if z:
            zones[ZONES[z.group(1).upper()]] += 1
    n = len(names)
    if (slots / n >= SUGGEST_SHARE and linear / n < SUGGEST_LINEAR and replay / n < 0.5
            and said >= (1 if _SLOT_WORD.search(group or "") else 2)):
        zone = zones.most_common(1)[0][0] if zones else ""
        return {"kind": "slots", "zone": zone,
                "why": "%d of %d names are event slots" % (slots, n)}
    for league, label in TEAM_LEAGUES.items():
        if not re.search(r"\b%s\b" % re.escape(label), group or "", re.I):
            continue
        teams = _league_teams(league, memo)
        if teams is None:
            # No list on disk yet (they are kept for tagged leagues): ESPN's is read once, only for a group whose
            # name names the league, and kept ESPN_DAYS like any other.
            teams = memo[("teams", league)] = Espn()._load(league)
        # the whole name, as _team reads it: a name it could not resolve once tagged does not count
        one = sum(1 for name in names if len(_hits(
            lambda level, name=name: {t["name"] for t in teams if t.get("name") and _women(t["name"]) == _women(name)
                                      and Espn._is(name, t, level)})) == 1)   # the same match as _team
        if one >= SUGGEST_TEAMS:
            return {"kind": "teams", "league": league, "why": "%d of %d names are %s teams" % (one, n, label)}
    return None
