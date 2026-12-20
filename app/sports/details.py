"""Fill gaps in live and upcoming events after merging schedules. Only the sports timer does lookups.
The channel planner, guide writers and players read the result from the sports index."""

import datetime
import json
import re

from app import guide
from app.guide import events

from . import airings, common
from . import guide as sports

GUIDE_LOOKUPS = 12  # additional reads per refresh for games selected for the guide
OTHER_LOOKUPS = 4   # other games with a stream, and fight cards


def matchup_image(game):
    """ESPN's game page share image, keyed by the event, even for two meetings on the same date.
    Only team scoreboards have this template. A race session or a card can return a 404."""
    league = game.get("league_id") or ""
    eid = str(game.get("id") or "")
    if (game["source"] != "espn" or len(game.get("teams") or []) != 2
            or not re.fullmatch(r"(?:football|basketball|baseball|hockey|soccer|lacrosse)/[a-z0-9][a-z0-9.-]*", league)
            or not re.fullmatch(r"[0-9]{9}", eid)):
        return ""
    return "https://s.secure.espncdn.com/stitcher/sports/%s/events/%s.png?templateId=espn.com.share.1" % (league, eid)


def _league(game):
    league = game.get("league")
    return league.get("name") if isinstance(league, dict) else league


def _teams(game):
    from .index import team_name
    return sorted(common._key(team_name(t["name"], _league(game))) for t in game.get("teams") or [])


def _same(game, row, eid):
    """A search can return yesterday's meeting, a different squad, or a different part of the show."""
    if not row or row.get("sport") != game["sport"]:
        return False
    if eid:
        # An untimed fixture still carries its noon marker. TrillerTV moves it to date_only_start.
        start = game["start"]
        if not row.get("timed", True) and game.get("timed", True):
            start = game.get("date_only_start")
        if row.get("id") != eid or row["start"] != start:
            return False
    elif not row.get("timed", True) or abs(row["start"] - game["start"]) > common.CLOCK_NEAR.total_seconds():
        return False
    if game["teams"]:
        sides = _teams(game)
        return len(set(sides)) == 2 and all(sides) and sides == _teams(row)
    title = common._key(game["title"])
    return (not row.get("teams") and bool(title) and title == common._key(row.get("title"))
            and common._key(_league(game)) == common._key(row.get("league")))


def _lookup(game, key, eid, name, day, fns):
    if eid:
        row = fns["sportsdb_event"](key, eid)
        if row is None:
            return None
        rows = [row]
    else:
        rows = fns["sportsdb_search"](key, name, day)
        if rows is None:
            return None
    found = [r for r in rows if _same(game, r, eid)]
    if len(found) != 1:
        return {}
    extra = {k: found[0][k] for k in ("desc", "image", "place") if found[0].get(k)}
    if found[0].get("desc_withdrawn"):
        extra["desc"] = ""  # clear the cached description even when the lookup has nothing else
    return extra


def _apply(game, extra):
    details = game["details"]
    if not details["image"]:
        details["image"] = extra.get("image", "")
    place = game.get("place") or ""
    if not details["desc"] or details["desc"] == events.event_description("", place):
        details["desc"] = events.event_description(extra.get("desc", ""), place or extra.get("place", ""))
    elif (not place and extra.get("place")
          and common._key(extra["place"].split(",")[0]) not in common._key(details["desc"])):
        details["desc"] = events.event_description(details["desc"], extra["place"])
    game["place"] = place or extra.get("place", "")


def fill(config, games, matched, now, meta, fns, read, fixtures, cached=()):
    """Use the remaining gaps after the full day's data and local guide matches.
    Keep successful fields between reads. Return any fixtures whose daily draw was withdrawn."""
    key = str(config.get("thesportsdb_key") or "").strip()
    if not key or not ("sportsdb_event" in fns or "sportsdb_search" in fns):
        return []
    withdrawn = []
    near = [g for g in games if g["timed"] and not g["final"] and g["start"] <= now + sports.AHEAD
            and now < sports.end(g)]
    selected = sports.chosen(near, config, now)
    # An existing Gracenote picture and write-up need no external lookup. The planner reads that
    # guide again independently, so it also sees changes between sports refreshes.
    local = airings.find(config, [g for g in near if g["key"] in selected]) if airings.enabled(config) else {}
    clean = guide.Logins(config)
    old = json.loads(meta.get("details") or "{}")
    # A fixture can disappear for a refresh and return before its next lookup is due.
    kept = {identity: extra for identity, extra in old.items() if identity in cached}
    left = {True: GUIDE_LOOKUPS, False: OTHER_LOOKUPS}

    def priority(g):
        return g["key"] not in selected, bool(g["details"]["image"]), g["start"]

    for g in sorted(near, key=priority):
        chosen = g["key"] in selected
        streams = matched.get(g["key"])
        eligible = chosen or g["sport"] == "Combat" or (streams and streams[0])
        info = g["details"]
        eid = next((r["id"] for r in g["sources_of"]
                    if r["source"] == "thesportsdb" and re.fullmatch(r"[0-9]+", r["id"])), "")
        if ("sportsdb_event" if eid else "sportsdb_search") not in fns:
            continue
        name = " vs ".join(t["name"] for t in reversed(g["teams"])) or g["title"]
        if not eid and (not name or len(name) > 180 or clean.text(name) != name
                        or re.search(r"[?=\x00-\x1f]", name) or len(common._key(name).split()) < 2):
            continue
        day = datetime.datetime.fromtimestamp(g["start"], datetime.timezone.utc).strftime("%Y%m%d")
        fixture = fixtures[eid] if eid else g
        parts = [g["key"], eid, g["start"], g["league_key"], g["title"], _teams(g)]
        if eid:
            parts.extend([fixture["start"], fixture.get("date_only_start"), fixture.get("league_id"),
                          _league(fixture), fixture["title"], _teams(fixture)])
        identity = json.dumps(parts)
        extra = old.get(identity) or {}
        listing = local.get(g["key"]) or {}
        have_image = info["image"] or listing.get("image")
        have_text = info["desc"] and info["desc"] != events.event_description("", g.get("place"))
        complete = have_image and (listing.get("desc") or (have_text and g.get("place")))
        if eligible and left[chosen] and not complete:
            def fetch():
                left[chosen] -= 1
                return _lookup(fixture, key, eid, name, day, fns)

            found = read("thesportsdb-event", identity, day, 0, fetch, events.SPORTSDB_RECHECK)
            if found:
                extra.update(found)
                if eid and found.get("desc") == "" and fixture.get("desc"):
                    withdrawn.append(fixture)
                    # A merged game may have a different schedule's description.
                    if info["desc"] == events.event_description(fixture["desc"], g.get("place")):
                        info["desc"] = ""
        if fixture.get("desc_withdrawn"):
            extra.pop("desc", None)
        if extra:
            _apply(g, extra)
            kept[identity] = extra
    meta["details"] = json.dumps(kept)
    return withdrawn
