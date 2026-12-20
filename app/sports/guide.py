"""Which games of the sports index are in the guide, and the game channel each one gets
(docs/superpowers/specs/2026-12-11-sports-design.md, "Game channels", "Followed game overflow", D5).

A game is chosen when its league is in config["sports"]["guide"] or one of its teams is (a team covers every
competition it plays in; "by" says which, the team winning). A chosen game holds a channel from 24 hours before its
start (its "from") to its expected end: its own stop, else the start plus its sport's length, plus common.OVERTIME.
A fight card with no stop or final ends at its matched broadcast's stop. Without one, allow four hours from
the main broadcast, or CARD_HOURS in all when its main start is unknown. Neither needs extra overtime.
A game ESPN marks final (the index's "final") ends without the overtime: its channel goes at the first plan after
ESPN said so, never before the expected end minus the overtime (a viewer can still be watching the post-game).

The 50 cap: at most LIMIT game channels at any moment, each counted from 24 hours before its start to its end (a card
once), with or without a source (a game without one still holds its channel, showing it as upcoming). Said from any
moment on: the games under way then plus those starting in the next 24 hours. The counter and the cap check count the
same way. (Counting only the starts in 24 hours let 50 games under way sit beside 50 starting within a day: 100
channels.) When the schedule changes and a moment goes over, the games placed last lose (over_limit, no channel): a game already in its 24-hour
window keeps its place, then a team follow beats a league follow, then the earlier start, then provider priority.

Numbers: a game with a stored number (app.sports.channels, passed in as held) keeps it, outside the cap; the rest
group by displayed league label and then start time, leaving room for later additions between leagues.

Sessions (D6): a motorsport league may be followed for some of practice, sprint, qualifying and race only (its
entry's "sessions"; all four by default). A game of a session not picked is not chosen: no channel, not in the cap
or the counter, and a stored channel goes at the next plan like an unfollowed game's. A team follow is never filtered.

One game (kind "game", app.sports.record): a game the user pressed Record on is chosen on its own, "by" "game",
placed after team and league follows when the cap is tight; a game also followed by its team or league is by those.

A fight card (D7): the parts of one combat card (early prelims, prelims, main card) are one game channel, counted
once in the cap; each part keeps its own key and program. cards() groups them.

An untimed game (the index's "timed" False: a date, no clock, and no timed copy from another source) is never
chosen: its start is only its date's noon, and a channel for the whole day is not wanted. plan() lists it with
the state "no_time" and no channel, outside the cap and the counter, so the page can say why.

Pure functions over index games (dicts with key, sport, league_key, start, stop, teams, sources) and config, but
for one read: follows() and sessions() ask the index which league a stored league key is filed under now
(index.canonical), since two sources' leagues can become one row after a follow was saved.
"""

import bisect
import collections
import datetime
import re


from . import common, taxonomy

LIMIT = 50
FIRST, LAST = 6000, 6299         # the reserved pool (D5)
AHEAD = 24 * 3600                # a game's channel appears this long before its start
WINDOW = 24 * 3600               # the cap's window
OVERTIME = int(common.OVERTIME.total_seconds())
CARD_HOURS = 7      # match window and fallback from the first prelims when the main start is unknown
MAIN_CARD = re.compile(r"\bmain[\s-]*card\b", re.I)
NOT_MAIN = re.compile(r"\b(?:buy[\s-]?in|(?:pre|post)[\s-]?show|multi[\s-]?view|preview|analysis)\b", re.I)
HOURS = {"Unamerican Football": 2, "American Football": 3.5, "Tennis": 12, "Golf": 12}   # tennis, golf: day blocks
CRICKET_SHORT = re.compile(r"\b(?:t20i?|t10|twenty20|hundred)\b")
MESSAGE = ("%s to %s would have %d game channels. coax allows %d at any one time: Channels DVR lists only the first "
           "750 channels of a source and syncs each change slowly, so hundreds of short-lived channels make the "
           "guide slow and unusable.")


def hours(game):
    """The expected length of a game of its sport, in hours. Cricket by format: a T20 4 h, else a day of 8 h."""
    if game.get("sport") == "Cricket":
        text = common._key("%s %s" % (game.get("title") or "", (game.get("league") or {}).get("name") or ""))
        return 4 if CRICKET_SHORT.search(text) else 8
    return HOURS.get(game.get("sport"), common.GENERIC_HOURS)


def card_parts(title):
    """Segments named by a listing. A listing with any of these describes less than the whole card."""
    return {common._key(m[0]).replace(" ", "") for pattern in (common._CARD_PART, common.FIGHT_PART, NOT_MAIN, MAIN_CARD)
            for m in pattern.finditer(title)}


def broadcast_stop(game):
    """Only a real end after the broadcast began. A main start on its own is never a stop."""
    stop = game.get("guide_stop")
    if type(stop) is not int or stop <= game["start"]:
        return None
    main = game.get("main_start")
    if type(main) is int and game["start"] <= main <= game["start"] + CARD_HOURS * 3600 and stop <= main:
        return None
    try:
        datetime.datetime.fromtimestamp(stop, datetime.timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None
    return stop


def estimated_card_end(game):
    """An exact broadcast end takes priority over both estimates. A whole card may start at the undercard."""
    if game.get("sport") != "Combat" or not game.get("timed", True) or game.get("stop") or game.get("final"):
        return None
    title = game.get("title") or ""
    if not title.strip() or game.get("teams") or card_parts(MAIN_CARD.sub(" ", title)):
        return None
    stop = broadcast_stop(game)
    if stop is not None:
        return stop
    start = int(game["start"])
    main = start if MAIN_CARD.search(title) else game.get("main_start")
    if isinstance(main, (int, float)) and start <= main <= start + CARD_HOURS * 3600:
        return int(main) + common.PPV_HOURS * 3600
    return start + CARD_HOURS * 3600


def base_end(game):
    """Ordinary end for matching and grouping. Keeping a channel longer must not join unrelated events."""
    return int(game.get("stop") or game["start"] + hours(game) * 3600) + (0 if game.get("final") else OVERTIME)


def end(game):
    """The channel's end. A card estimate already includes the allowance for delays."""
    estimate = estimated_card_end(game)
    return estimate if estimate is not None else base_end(game)


# A motorsport game's session, from its title. TheSportsDB lists each session as its own event ("Spanish Grand Prix
# Practice 3", "... Qualifying", "... Sprint Shootout"; the race has the weekend's bare name), ESPN's F1 sessions
# are titled by app.sports.sources.SESSION, and ESPN's NASCAR and IndyCar list only the race. A sprint weekend's
# own qualifying (sprint qualifying, sprint shootout) goes with the sprint. "Sprint cars" are a kind of car.
_SESSION = (("sprint", re.compile(r"\bsprint\b(?! cars?\b)")),
            ("practice", re.compile(r"\b(?:practice|fp ?\d|warm ?up)\b")),
            ("qualifying", re.compile(r"\bqual(?:i|ifying|ification)?\b")))


def session(game):
    """'practice', 'sprint', 'qualifying' or 'race' for a Motorsport game with a title (a title that names no other
    session is the race); None for any other game, which no session filter ever leaves out."""
    text = common._key(game.get("title"))
    if game.get("sport") != "Motorsport" or not text:
        return None
    return next((name for name, words in _SESSION if words.search(text)), "race")


def _now(keys, kind="league"):
    """{stored league (or team) key: the key the index files it under now} of those that moved (index.canonical)."""
    from . import index     # here: the index imports this module
    return index.canonical(kind, keys)


def follows(config):
    """(league keys, team keys) in the guide: the keys as stored, and for a league or team whose key became another
    (index.canonical) that key too, so its games are chosen and it reads as in the guide."""
    entries = ((config or {}).get("sports") or {}).get("guide") or []
    leagues = {e["key"] for e in entries if e.get("kind") == "league"}
    teams = {e["key"] for e in entries if e.get("kind") == "team"}
    return leagues | set(_now(leagues).values()), teams | set(_now(teams, "team").values())


def picks(config):
    """The game keys in the guide one by one (entries of kind "game", made by Record), and for a game a better
    source's copy took over (index.renamed) its key now too."""
    from . import index     # here: the index imports this module
    keys = {e["key"] for e in ((config or {}).get("sports") or {}).get("guide") or [] if e.get("kind") == "game"}
    return keys | set(index.renamed(keys).values()) if keys else keys


def sessions(config):
    """{league key: the sessions it is followed for} of every league in the guide (the same keys as follows): all
    four unless its entry stores a list (app.config.sports_sessions). Only a motorsport game has a session, so only
    its leagues are filtered. A league followed under its own key and an old one keeps its own entry's sessions."""
    entries = ((config or {}).get("sports") or {}).get("guide") or []
    out = {e["key"]: list(e["sessions"]) if isinstance(e.get("sessions"), list) else list(taxonomy.SESSIONS)
           for e in entries if e.get("kind") == "league"}
    return {**{new: out[old] for old, new in _now(out).items()}, **out}


def by(game, leagues, teams, picks=()):
    """'team' when one of the game's teams is followed, 'league' when its league is, 'game' when only the game
    itself is in the guide (picks: picks()), else None."""
    if any(t.get("key") in teams for t in game.get("teams") or []):
        return "team"
    if game.get("league_key") in leagues:
        return "league"
    return "game" if game.get("key") in picks else None


def _followed(games, config):
    """[(game, by)] of the followed games, without the sessions a league is not followed for."""
    leagues, teams = follows(config)
    picked, chosen_games = sessions(config), picks(config)
    out = []
    for g in games:
        b = by(g, leagues, teams, chosen_games)
        # a league followed for some sessions only (D6): its other sessions are not chosen; a team follow is whole
        kind = session(g) if b == "league" else None
        if b and (kind is None or kind in picked.get(g.get("league_key"), ())):
            out.append((g, b))
        elif g.get("key") in chosen_games:     # a session the league is not followed for, recorded on its own
            out.append((g, "game"))
    return out


def chosen(games, config, now):
    """{game key: (game, by)} of the followed games not over yet, without the sessions a league is not followed for
    and without the untimed games (no clock time: no channel)."""
    picked = [(g, b) for g, b in _followed(games, config) if g.get("timed", True)]
    # A fight card's part that is over stays while a later part of its card is not: dropped, the card took the
    # next part's name and start mid-event ("UFC 334" became "UFC 334: Main Card", the prelims program went).
    card = cards([g for g, _ in picked])
    on = {card.get(g["key"]) for g, _ in picked if end(g) > now} - {None}
    return {g["key"]: (g, b) for g, b in picked if end(g) > now or card.get(g["key"]) in on}


def _stem(game):
    """A combat game's title without its card part words: "UFC 334: Prelims" and "UFC 334 Main Card" agree."""
    return common._key(common._CARD_PART.sub(" ", game.get("title") or ""))


def _card_numbers(title):
    """The event numbers a title carries ("UFC 334" -> {334}), from its stem (card-part words removed)."""
    return {int(w) for w in common._key(common._CARD_PART.sub(" ", title or "")).split()
            if w.isascii() and w.isdecimal() and len(w) <= 9}


def cards(games):
    """{game key: card key} of the combat games that are parts of one card: one league, starting within 12 hours of
    the card's first part, sharing its event name, or, when both name a card part (prelims, main card), running into
    the part before. Two events of one league that only overlap stay apart, and two numbered cards (UFC 334
    meeting UFC 335) never join on overlap alone. The card key is its first part's. Other games are left out."""
    out, card = {}, None
    for g in sorted((g for g in games if g.get("sport") == "Combat"),
                    key=lambda g: (g.get("league_key") or "", g["start"], g["key"])):
        nums = _card_numbers(g.get("title") or "")
        if (card and card["league"] == g.get("league_key") and g["start"] - card["start"] < WINDOW // 2
                and not (nums and card["nums"] and nums.isdisjoint(card["nums"]))
                and (_stem(g) and _stem(g) in card["stems"] or g["start"] < card["end"] and card["parts"]
                     and common._CARD_PART.search(g.get("title") or ""))):
            card["end"], card["stems"] = max(card["end"], base_end(g)), card["stems"] | {_stem(g)}
            card["nums"] |= nums
        else:
            card = {"key": g["key"], "league": g.get("league_key"), "start": g["start"], "end": base_end(g),
                    "stems": {_stem(g)}, "nums": nums,
                    "parts": bool(common._CARD_PART.search(g.get("title") or ""))}
        out[g["key"]] = card["key"]
    size = collections.Counter(out.values())
    return {k: c for k, c in out.items() if size[c] > 1}


def _units(picked):
    """[(game, by, part keys)]: each chosen game, and each card as one game running from its first part's start to
    its last part's end, with every part's sources, followed by team when any part is."""
    lead = cards([g for g, _ in picked.values()])
    groups = {}
    for g, b in picked.values():
        groups.setdefault(lead.get(g["key"], g["key"]), []).append((g, b))
    out = []
    for k, members in groups.items():
        if len(members) == 1:
            out.append((members[0][0], members[0][1], [k]))
            continue
        parts = sorted((g for g, _ in members), key=lambda g: (g["start"], g["key"]))
        over = all(g.get("final") for g in parts)       # a card is final when its last part is
        unit = dict(parts[0], key=k, stop=max(end(g) for g in parts) - (0 if over else OVERTIME), final=over,
                    sources=[s for g in parts for s in g.get("sources") or []])
        # The unit takes the highest priority any part carries (team, then league, then game): parts recorded
        # one by one (by="game") must not be promoted past a league follow at the cap (CodeRabbit review).
        by = next((p for p in ("team", "league") if any(b == p for _, b in members)), "game")
        out.append((unit, by, [g["key"] for g in parts]))
    return out


def _count(starts, ends, t):
    """How many game channels there are at t, from the games' sorted starts and sorted ends: a channel is there from
    AHEAD before its start to its end."""
    return bisect.bisect_right(starts, t + AHEAD) - bisect.bisect_right(ends, t)


def _worst(starts, ends, start, stop):
    """The fullest moment of the life of a game channel listed in starts and ends, as (moment, count). Only a moment
    a channel appears at can be the fullest: until the next one, channels only end."""
    return max(((s - AHEAD, _count(starts, ends, s - AHEAD))
                for s in starts[bisect.bisect_left(starts, start):bisect.bisect_left(starts, stop + AHEAD)]),
               key=lambda x: x[1], default=(start - AHEAD, 0))


def _place(units, held, config, now):
    """(placed, refused) units of plan()'s placement loop: priority order (held numbers first), a unit refused
    when the running peak in its window (itself included) passes LIMIT, held units never refused. held:
    {game key: number}. Shared by plan() and check() so the gate and the planner run the same placement
    (Dec 2026 review)."""
    held = held or {}
    order = {str(p.get("id")): i for i, p in enumerate((config or {}).get("providers") or [])}

    def mine(parts):
        return next((held[k] for k in parts if k in held), None)

    def priority(item):
        g, b, parts = item
        first = (g.get("sources") or [{}])[0].get("provider")
        return (mine(parts) is None, g["start"] - AHEAD > now, ("team", "league", "game").index(b), g["start"], order.get(str(first), len(order)),
                g["key"])

    placed, refused, starts, ends = [], [], [], []
    for g, b, parts in sorted(units, key=priority):
        bisect.insort(starts, g["start"])
        bisect.insort(ends, end(g))
        if mine(parts) is None and _worst(starts, ends, g["start"], end(g))[1] > LIMIT:
            starts.remove(g["start"])
            ends.remove(end(g))
            refused.append((g, b, parts))
            continue
        placed.append((g, b, parts))
    return placed, refused


def plan(games, config, now, held=None):
    """{game key: {"state": "in_guide", "no_source" or "over_limit", "channel": number or None, "from", "by"}} of
    every followed game not over yet; the parts of a card also carry "card", the card's key. held: {game key: number}
    of the stored game channels (a card is held when any of its parts is). A followed untimed game is
    {"state": "no_time", "channel": None, "from": None, "by"} until its date is over everywhere."""
    held = held or {}

    def mine(parts):
        return next((held[k] for k in parts if k in held), None)

    placed, refused = _place(_units(chosen(games, config, now)), held, config, now)
    out = {}

    def put(g, b, parts, state, number):
        for k in parts:
            out[k] = {"state": state, "channel": number, "from": g["start"] - AHEAD, "by": b}
            if len(parts) > 1:
                out[k]["card"] = g["key"]

    for g, b, parts in refused:
        put(g, b, parts, "over_limit", None)
    # Placement has already decided admission. Numbering must never change who gets a channel.
    labels = {g["key"]: common.league_label(g).casefold() for g, _, _ in placed}
    leagues = sorted(set(labels.values()))
    # Spread groups across the pool so the next hourly refresh can insert games between them.
    width = (LAST - FIRST + 1 - LIMIT) // max(1, len(leagues))
    preferred = {label: FIRST + i * width for i, label in enumerate(leagues)}
    reserved = set(held.values())
    taken = []

    def order(unit):
        g, _, parts = unit
        return mine(parts) is None, labels[g["key"]], g["start"], g["key"]

    ordered_games = sorted(placed, key=order)
    for pos, (g, b, parts) in enumerate(ordered_games):
        lo, hi = g["start"] - AHEAD, end(g)
        number = mine(parts)
        label = labels[g["key"]]
        overlap = [(n, other) for f, e, n, other in taken if f <= hi and lo <= e]
        rank = (label, g["start"], g["key"])
        busy = {n for n, _ in overlap}
        if number is None or number in busy:
            free = [n for n in range(FIRST, LAST + 1) if n not in busy and n not in reserved]
            # Existing assignments can predate grouping. Keep them even if no ordered gap exists.
            lower = max((n for n, other in overlap if other[0] < label), default=FIRST - 1)
            upper = min((n for n, other in overlap if other[0] > label), default=LAST + 1)
            gap = [n for n in free if lower < n < upper] or free
            # Leave space above the target for later kickoffs in the same group.
            # Count from the league boundary, not from the shrinking set of free numbers.
            group = [(n, other) for n, other in overlap if other[0] == label and n in reserved]
            before = max((n for n, other in group if other < rank), default=None)
            after = min((n for n, other in group if other > rank), default=None)
            if before is not None or after is not None:
                ordered = [n for n in gap if (before is None or n > before) and (after is None or n < after)]
                gap = ordered or gap
            target = before + 1 if before is not None else min(preferred[label], upper - LIMIT)
            if before is None and after is not None and gap and gap[-1] < after:
                # Fill from just below the first held kickoff, leaving room for earlier games.
                stop_rank = next(other for n, other in group if n == after)
                count = sum((labels[x["key"]], x["start"], x["key"]) < stop_rank
                            for x, _, _ in ordered_games[pos:] if labels[x["key"]] == label)
                target = gap[-min(len(gap), count)]
            number = next((n for n in gap if n >= target), gap[0] if gap else None)
        if number is not None:
            taken.append((lo, hi, number, rank))
        put(g, b, parts, "over_limit" if number is None else "no_source" if not g.get("sources") else "in_guide",
            number)
    for g, b in _followed(games, config):
        if not g.get("timed", True) and g["start"] + AHEAD > now:      # its start is 12:00 UTC of its date
            out[g["key"]] = {"state": "no_time", "channel": None, "from": None, "by": b}
    return out


def counter(games, planned, now):
    """{"used": the game channels there are in the next 24 hours, a card once: those of games under way (planned
    holds no game that is over) and of games starting within 24 hours, "limit": LIMIT}. games must hold the stored
    game channels' games too (channels.with_stored), or a game the index dropped mid-game is not counted."""
    return {"used": len({p.get("card") or g["key"] for g in games for p in [planned.get(g["key"]) or {}]
                         if p.get("channel") and g["start"] - AHEAD <= now}), "limit": LIMIT}


def check(games, old_config, new_config, now):
    """The fullest moment of a game channel the new follows add, as (moment, 24 hours later, count: the games under
    way then plus those starting in between) when it has more than LIMIT game channels, else None. games must hold every game of both configs' follows. Every chosen game counts, with or
    without a source; a change that adds no game is never refused.

    The decision runs plan()'s own placement (_place) on both configs with the stored held numbers, so the
    gate and the planner cannot disagree (Dec 2026 review, refined after RevEngine): refused when the new
    placement refuses a unit carrying a new part, or refuses a unit the old placement placed (the eviction
    case: an earlier session picked today pushing an already-followed race out). The reported count is the
    global peak over the new units, for the refusal message."""
    from . import channels as store_mod
    try:
        held = store_mod.held()   # stored numbers under the keys the index uses now (_renamed), as plan() sees them
        # plan() also weighs stored parts the index no longer lists (with_stored): simulate on the same games
        # (RevEngine review), or the gate accepts follows the planner then refuses.
        games = store_mod.with_stored(games, store_mod._renamed(store_mod._load()["channels"]))
    except Exception:  # noqa: BLE001 - an unreadable store: simulate with nothing held, as a fresh plan would
        held = {}
    old_keys = set(chosen(games, old_config, now))
    placed_old, _refused_old = _place(_units(chosen(games, old_config, now)), held, old_config, now)
    units = _units(chosen(games, new_config, now))
    _placed_new, refused_new = _place(units, held, new_config, now)
    was_placed = {tuple(parts) for _g, _b, parts in placed_old}
    if not any(set(parts) - old_keys or tuple(parts) in was_placed for _g, _b, parts in refused_new):
        return None
    all_starts = sorted(g["start"] for g, _, _ in units)
    all_ends = sorted(end(g) for g, _, _ in units)
    worst = max((_worst(all_starts, all_ends, g["start"], end(g)) for g, _, parts in units if set(parts) - old_keys),
                key=lambda x: x[1], default=None)
    if worst is None:   # the eviction case: every refused unit was already followed; still name the window
        worst = max((_worst(all_starts, all_ends, g["start"], end(g)) for g, _, _parts in refused_new),
                    key=lambda x: x[1], default=None)
    return (worst[0], worst[0] + WINDOW, worst[1]) if worst else None


def message(window, zone):
    """The refusal in plain words, the window in coax's zone ("Saturday 12:00 to Sunday 12:00")."""
    start, stop, count = window
    when = [datetime.datetime.fromtimestamp(t, zone).strftime("%A %H:%M") for t in (start, stop)]
    return MESSAGE % (when[0], when[1], count, LIMIT)
