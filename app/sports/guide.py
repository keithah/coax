"""Which games of the sports index are in the guide, and the game channel each one gets
(docs/superpowers/specs/2026-12-11-sports-design.md, "Game channels", "Followed game overflow", D5).

A game is chosen when its league is in config["sports"]["guide"] or one of its teams is (a team covers every
competition it plays in; "by" says which, the team winning). A chosen game holds a channel from 24 hours before its
start (its "from") to its expected end: its own stop, else the start plus its sport's length, plus events.OVERTIME.

The 50 cap: at most LIMIT chosen games start in any 24 hours, with or without a source (a game without one still
holds its channel, showing it as upcoming). The counter and the cap check count the same way. When the schedule
changes and a window goes over, the games placed last lose (over_limit, no channel): a game already in its 24-hour
window keeps its place, then a team follow beats a league follow, then the earlier start, then provider priority.

Numbers: the lowest number from FIRST not held by another placed game whose channel overlaps, in order of "from".
shortcut: numbers are planned from the follows on every read, never stored, so a follow added for a game already in
its window can move later-entered games to another number; store numbers when game channels reach the playlist.

Pure functions over index games (dicts with key, sport, league_key, start, stop, teams, sources) and config.
"""

import bisect
import datetime
import re

from app.guide import events

LIMIT = 50
FIRST, LAST = 6000, 6299         # the reserved pool (D5)
AHEAD = 24 * 3600                # a game's channel appears this long before its start
WINDOW = 24 * 3600               # the cap's window
OVERTIME = int(events.OVERTIME.total_seconds())
HOURS = {"Unamerican Football": 2, "American Football": 3.5, "Tennis": 12, "Golf": 12}   # tennis, golf: day blocks
CRICKET_SHORT = re.compile(r"\b(?:t20i?|t10|twenty20|hundred)\b")
MESSAGE = ("%s to %s would have %d game channels. coax allows %d in any 24 hours: Channels DVR lists only the first "
           "750 channels of a source and syncs each change slowly, so hundreds of short-lived channels make the "
           "guide slow and unusable.")


def hours(game):
    """The expected length of a game of its sport, in hours. Cricket by format: a T20 4 h, else a day of 8 h."""
    if game.get("sport") == "Cricket":
        text = events._key("%s %s" % (game.get("title") or "", (game.get("league") or {}).get("name") or ""))
        return 4 if CRICKET_SHORT.search(text) else 8
    return HOURS.get(game.get("sport"), events.GENERIC_HOURS)


def end(game):
    return int(game.get("stop") or game["start"] + hours(game) * 3600) + OVERTIME


def follows(config):
    """(league keys, team keys) in the guide."""
    entries = ((config or {}).get("sports") or {}).get("guide") or []
    return ({e["key"] for e in entries if e.get("kind") == "league"},
            {e["key"] for e in entries if e.get("kind") == "team"})


def by(game, leagues, teams):
    """'team' when one of the game's teams is followed, 'league' when its league is, else None."""
    if any(t.get("key") in teams for t in game.get("teams") or []):
        return "team"
    return "league" if game.get("league_key") in leagues else None


def chosen(games, config, now):
    """{game key: (game, by)} of the followed games not over yet."""
    leagues, teams = follows(config)
    out = {}
    for g in games:
        b = by(g, leagues, teams)
        if b and end(g) > now:
            out[g["key"]] = (g, b)
    return out


def _count(starts, t):
    """How many of the sorted starts fall in [t, t + WINDOW)."""
    return bisect.bisect_left(starts, t + WINDOW) - bisect.bisect_left(starts, t)


def _worst(starts, start):
    """The fullest window holding start, as (window start, count). Only a window beginning at a start can be the
    fullest: moving a window's beginning up to the next start loses no game."""
    lo = bisect.bisect_left(starts, start - WINDOW + 1)
    return max(((s, _count(starts, s)) for s in starts[lo:bisect.bisect_right(starts, start)]),
               key=lambda x: x[1], default=(start, 0))


def plan(games, config, now):
    """{game key: {"state": "in_guide", "no_source" or "over_limit", "channel": number or None, "from", "by"}} of
    every followed game not over yet."""
    picked = chosen(games, config, now)
    order = {str(p.get("id")): i for i, p in enumerate((config or {}).get("providers") or [])}

    def priority(item):
        g, b = item
        first = (g.get("sources") or [{}])[0].get("provider")
        return (g["start"] - AHEAD > now, b != "team", g["start"], order.get(str(first), len(order)), g["key"])

    placed, starts, out = [], [], {}
    for g, b in sorted(picked.values(), key=priority):
        if _worst(sorted(starts + [g["start"]]), g["start"])[1] > LIMIT:
            out[g["key"]] = {"state": "over_limit", "channel": None, "from": g["start"] - AHEAD, "by": b}
            continue
        bisect.insort(starts, g["start"])
        placed.append((g, b))
    held = []      # (from, end, number)
    for g, b in sorted(placed, key=lambda x: (x[0]["start"], x[0]["key"])):
        lo, hi = g["start"] - AHEAD, end(g)
        taken = {n for f, e, n in held if f <= hi and lo <= e}
        number = next((n for n in range(FIRST, LAST + 1) if n not in taken), None)
        held.append((lo, hi, number))
        state = "over_limit" if number is None else "no_source" if not g.get("sources") else "in_guide"
        out[g["key"]] = {"state": state, "channel": number, "from": lo, "by": b}
    return out


def counter(games, planned, now):
    """{"used": the game channels of games starting in the next 24 hours, "limit": LIMIT}."""
    return {"used": sum(1 for g in games if (planned.get(g["key"]) or {}).get("channel")
                        and now <= g["start"] < now + WINDOW), "limit": LIMIT}


def check(games, old_config, new_config, now):
    """The fullest 24-hour window holding a game the new follows add, as (start, stop, count) when it has more than
    LIMIT games, else None. games must hold every game of both configs' follows. Every chosen game counts, with or
    without a source; a change that adds no game is never refused."""
    old, new = chosen(games, old_config, now), chosen(games, new_config, now)
    starts = sorted(g["start"] for g, _ in new.values())
    worst = max((_worst(starts, new[k][0]["start"]) for k in new.keys() - old.keys()), key=lambda x: x[1],
                default=None)
    return (worst[0], worst[0] + WINDOW, worst[1]) if worst and worst[1] > LIMIT else None


def message(window, zone):
    """The refusal in plain words, the window in coax's zone ("Saturday 12:00 to Sunday 12:00")."""
    start, stop, count = window
    when = [datetime.datetime.fromtimestamp(t, zone).strftime("%A %H:%M") for t in (start, stop)]
    return MESSAGE % (when[0], when[1], count, LIMIT)
