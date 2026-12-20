"""Schedule sources of the sports index: every game of a day, from ESPN and TheSportsDB, as normalized games.

A game is a dict:
    source      "espn" or "thesportsdb"
    id          the source's event id (a string)
    sport       a label of taxonomy.SPORTS
    country     the league's country, "" for an international competition or when the source does not say
    league, league_id, kind ("league", "cup" or "international")
    start       unix seconds; stop: unix seconds or None
    title       the source's event name
    desc, preview, place, image   optional program details from the same event
    teams       [away, home] as {"name", "id", "logo"}, or [] for an event without two sides (golf, racing)
    broadcasts  [{"country", "name", "kind": "tv" or "streaming"}]
    final       True once ESPN says the game is over (status completed, or state "post"); left out otherwise
    timed       False for a game its source gives a date but no time (start is then 12:00 UTC of that date, so the
                game stays on its date in nearly every zone); left out when the start is a real time
Every function returns None when its source does not answer and [] for a day without games.

ESPN, probed live on Dec 11, 2026 (public API, no credentials):
- The league list is sports.core.api.espn.com/v2/sports, then /v2/sports/<sport>/leagues?limit=1000: both are
  lists of $ref links only, so each league's name and country take one more request (league detail). That is
  about 350 requests, kept in cache/sports-espn-leagues.json for LEAGUES_DAYS. The detail names a country only
  for national football leagues (eng.2 England; uefa.champions and nfl none), so taxonomy.ESPN_COUNTRY fills the
  other national leagues. The core list of cricket leagues is empty.
- site.api.espn.com/apis/site/v2/sports/<sport>/all/scoreboard?dates= answers for soccer (143 games on Dec 12,
  every game of 11 sampled league scoreboards among them; the default limit is 100, so limit=1000) and mma (UFC
  and PFL). It answers 400 for football, basketball, hockey, baseball and racing, 404 for cricket, and for golf it
  answered but left out the DP World Tour event. So soccer and mma use "all" (ALL_BOARDS); its games name their
  league only by id, in uid "s:600~l:<id>~e:<id>", looked up in the league list.
- Cricket comes from site.web.api.espn.com/apis/v2/scoreboard/header?sport=cricket&dates= (all leagues, one
  request; it lists matches running on the day, multi-day tests included, and has no broadcasts).
- Every other sport is one scoreboard per league and day, WORKERS at a time. A racing weekend with typed
  competitions (F1) is one game per session (_espn_games).
Broadcasts are ESPN's US listings: competitions[].geoBroadcasts (type STREAMING or TV), then
competitions[].broadcasts[].names not already listed.

TheSportsDB (https://www.thesportsdb.com/documentation): eventsday.php?d=<date> without a league answers every
sport of a day, at most 3 games with the free key "123" and 1500 with a premium key (measured with the premium key
on Dec 12, 2026: 1229 games on Dec 12, 1212 on Dec 13, in 13 sports). Its TV listings are eventstv.php?d=<date>
(rows "tvevents": idEvent, strChannel, strCountry; free 1 row, premium 1500). The v2 route filter/tv/day answered
the same 99 rows for Dec 12 but stops at 100, so v1 is used, through the same gate as every other request. Keys
are never logged: a failure is logged as its HTTP status or exception type, never its URL (the v1 URL holds the
key). The free key answered every day asked on
Dec 11, 2026 (Dec 12 and Dec 25, HTTP 200): there is no horizon on the date. TheSportsDB limits requests per minute
(HTTP 429); after one, it is not asked again for schedule.FAIL_SECONDS.
"""

import concurrent.futures
import datetime
import json
import logging
import os
import re
import urllib.parse
import zoneinfo

from app.guide import Logins, events, schedule, xmltv
from app.providers.catalog import atomic_write_json

from . import common, taxonomy

log = logging.getLogger("coax.sports.sources")

CORE = "https://sports.core.api.espn.com/v2/sports"
SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/%s/scoreboard?dates=%s&limit=1000"
HEADER = "https://site.web.api.espn.com/apis/v2/scoreboard/header?sport=%s&dates=%s"
ALL_BOARDS = ("soccer", "mma")
HEADER_SPORTS = ("cricket",)
LEAGUES_DAYS = 7
WORKERS = 8
SPORTSDB_DAY_MOST = 1500    # eventsday.php rows with a premium key (documented; 1229 on Saturday Dec 12, 2026)
SPORTSDB_FREE = schedule.SPORTSDB_FREE    # free keys: one TV listing a day, so none are asked
ZONE = zoneinfo.ZoneInfo(schedule.SCHEDULE_ZONE)
_PUBLIC = Logins({})   # no URLs in a description or login parameters in a picture


why = {}    # source -> why its last request failed ("HTTP 429"), for the index's status


def _failed(source, exc):
    """Notes why a source failed and returns it for the log line: the HTTP status, a source's own message
    (ValueError), else the exception type. Never a URL. After HTTP 429 (too many requests) the whole source is
    not asked again for schedule.FAIL_SECONDS (busy)."""
    code = getattr(exc, "code", None)
    why[source] = "HTTP %d" % code if isinstance(code, int) else str(exc) if isinstance(exc, ValueError) \
        else type(exc).__name__
    if code == 429:
        schedule._failed[("sports", source)] = events.clock()
    return why[source]


def busy(source):
    """Whether the source answered HTTP 429 in the last schedule.FAIL_SECONDS."""
    return schedule._backing_off(("sports", source), events.clock())


def _unix(text):
    try:
        when = datetime.datetime.fromisoformat(str(text).replace(" ", "T"))
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return int(when.timestamp())


def _slug(ref):
    return urllib.parse.urlsplit(ref).path.rstrip("/").rsplit("/", 1)[-1]


def _pool(jobs, run):
    """run(job) for every job, WORKERS at a time: [(job, result or the exception)]."""
    def safe(job):
        try:
            return job, run(job)
        except Exception as exc:  # noqa: BLE001 - one league never stops the others
            return job, exc
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        return list(pool.map(safe, jobs))


# ---------------------------------------------------------------- ESPN leagues

def _league(sport, d):
    name = d.get("name") or d.get("shortName") or d.get("slug") or ""
    country = taxonomy.espn_country("%s/%s" % (sport, d.get("slug") or ""))
    if country is None:
        country = ((d.get("country") or {}).get("name") or "").strip()
    kind = "international" if sport == "soccer" and not country else taxonomy.league_kind(name, bool(country))
    return {"sport": sport, "slug": d.get("slug") or "", "id": str(d.get("id") or ""), "name": name,
            "abbreviation": d.get("abbreviation") or "", "country": "" if kind == "international" else country,
            "kind": kind}


def _enumerate(fetch):
    """Every ESPN league of a sport with a label, and whether some request failed. Raises when nothing answered."""
    sports = [s for s in (_slug(i["$ref"]) for i in (fetch(CORE + "?limit=1000") or {}).get("items") or [])
              if taxonomy.sport_of("espn", s)]
    pairs, failed = [], 0
    for sport, result in _pool(sports, lambda s: fetch("%s/%s/leagues?limit=1000" % (CORE, s))):
        if isinstance(result, Exception):
            failed += 1
            continue
        pairs += [(sport, _slug(i["$ref"])) for i in (result or {}).get("items") or []]
    leagues = []
    for (sport, slug), result in _pool(pairs, lambda p: fetch("%s/%s/leagues/%s" % (CORE, p[0], p[1]))):
        if isinstance(result, Exception) or not isinstance(result, dict):
            failed += 1
        else:
            leagues.append(_league(sport, dict(result, slug=result.get("slug") or slug)))
    if failed:
        log.warning("ESPN league list: %d requests not answered", failed)
    if not leagues:     # also an answer with no items at all: an empty list never replaces a good one
        raise ValueError("no league answered")
    return leagues, bool(failed)


def espn_leagues(get_json=None):
    """Every ESPN league as {"sport" (ESPN slug), "slug", "id", "name", "abbreviation", "country", "kind"}, kept
    LEAGUES_DAYS. When ESPN does not answer, the old copy whatever its age, else None. A list with some leagues
    missing is kept but asked again after schedule.FAIL_SECONDS."""
    from app import guide
    path = os.path.join(guide.cache_dir(), "sports-espn-leagues.json")
    now = events.clock()
    try:
        with open(path, encoding="utf-8") as f:
            stored = json.load(f)
        leagues = stored["leagues"] if isinstance(stored["leagues"], list) else None
        fresh = leagues is not None and events._time_ok(stored.get("fetched_at"), LEAGUES_DAYS)
    except (OSError, ValueError, KeyError, TypeError):
        leagues, fresh = None, False
    key = ("sports", "espn-leagues")
    if fresh or schedule._backing_off(key, now):
        return leagues
    try:
        found, partial = _enumerate(get_json or events._espn_json)
    except Exception as exc:  # noqa: BLE001 - an old list beats none
        log.warning("ESPN league list not read (%s)%s", type(exc).__name__, "; using the last copy" if leagues else "")
        schedule._failed[key] = now
        return leagues
    if partial:     # stamped stale, so it is asked again once the backoff is over
        schedule._failed[key] = now
        got = {(l["sport"], l["slug"]) for l in found}     # and the leagues not answered keep their old copy
        found += [l for l in leagues or [] if (l.get("sport"), l.get("slug")) not in got]
        stamp = now - datetime.timedelta(days=LEAGUES_DAYS)
    else:
        schedule._failed.pop(key, None)
        stamp = now
    try:
        atomic_write_json(path, {"fetched_at": stamp.isoformat(), "leagues": found})
    except OSError as exc:
        log.warning("could not keep the ESPN league list: %s", exc)
    return found


# ---------------------------------------------------------------- ESPN games

def _broadcasts(comp):
    found = []
    for b in comp.get("geoBroadcasts") or []:
        name = ((b.get("media") or {}).get("shortName") or "").strip()
        kind = "streaming" if ((b.get("type") or {}).get("shortName") or "").upper() == "STREAMING" else "tv"
        if name and not any(x["name"] == name for x in found):
            found.append({"country": "US", "name": name, "kind": kind})
    for b in comp.get("broadcasts") or []:
        for name in b.get("names") or []:
            if name and not any(x["name"] == name for x in found):
                found.append({"country": "US", "name": name, "kind": "tv"})
    return found


def _teams(competitors):
    sides = [c for c in competitors or [] if c.get("type", "team") == "team"]
    if len(sides) != 2 or len(competitors) != 2:
        return []
    sides.sort(key=lambda c: c.get("homeAway") != "away")
    out = []
    for c in sides:
        t = c.get("team") or c
        out.append({"name": t.get("displayName") or t.get("name") or "", "id": str(t.get("id") or c.get("id") or ""),
                    "logo": t.get("logo") or ""})
    return out


def _preview(e, comp, sport, final):
    """The named game or round and each team's overall record, without scores or postgame records."""
    note = next((n["headline"] for n in comp.get("notes") or [] if isinstance(n, dict)
                 and n.get("type") == "event" and isinstance(n.get("headline"), str)), "")
    week = e["week"].get("number") if isinstance(e.get("week"), dict) else None
    season = e["season"].get("slug") if isinstance(e.get("season"), dict) else None
    if not note and sport == "football" and isinstance(week, int) and season == "regular-season":
        note = "Week %d" % week
    parts = [note.strip().rstrip(".") + "."] if note.strip() else []
    if final:
        return _PUBLIC.text(" ".join(parts))
    sides = []
    for side in sorted(comp["competitors"], key=lambda c: c.get("homeAway") != "home"):
        team = side.get("team") or side
        name = team.get("displayName") or team.get("name")
        rank = side["curatedRank"].get("current") if isinstance(side.get("curatedRank"), dict) else None
        record = next((r.get("summary") for r in side.get("records") or []
                       if isinstance(r, dict) and r.get("type") in ("total", "ytd")), "")
        if not name or not re.fullmatch(r"\d+(?:-\d+){1,2}", str(record)):
            break
        prefix = "No. %d " % rank if isinstance(rank, int) and 1 <= rank <= 25 else ""
        sides.append("%s%s (%s)" % (prefix, name, record))
    if len(sides) == 2:
        parts.append(" vs. ".join(sides) + ".")
    return _PUBLIC.text(" ".join(parts))


def _espn_game(e, sport, lg):
    """A normalized game of a scoreboard or header event; lg is its league (from _league), or None."""
    comp = (e.get("competitions") or [e])[0]
    label = taxonomy.sport_of("espn", sport)
    # A finished or canceled bout says nothing about the rest of the card.
    multi = label == "Combat" and len(e.get("competitions") or []) > 1
    # a header event's "status" is text ("post"); its object is fullStatus
    statuses = (None if multi else comp.get("status"), e.get("status"), e.get("fullStatus"))
    status = next((s for s in statuses if isinstance(s, dict)), {}).get("type") or {}
    start = _unix(e.get("date") or comp.get("date"))
    if not label or start is None or not e.get("id"):
        return None
    if status.get("name") in ("STATUS_POSTPONED", "STATUS_CANCELED"):    # the index drops its kept copy
        return {"gone": True, "id": str(e["id"])}
    name = lg["name"] if lg else comp.get("altGameNote") or ""
    kind = lg["kind"] if lg else taxonomy.league_kind(name)
    place = _PUBLIC.text(events.espn_place(comp))[:200]
    teams = _teams(comp.get("competitors"))
    # over: the scoreboard's status type, or the header's text status ("post") for cricket
    final = (status.get("completed") or "post" in (status.get("state"), e.get("status"))
             or status.get("name") == "STATUS_FINAL")
    preview = _preview(e, comp, sport, final) if teams else ""
    # ESPN lists fighters as athletes. Only MMA has a known bout order on a multi-fight card.
    single_fight = sport == "boxing" and len(e.get("competitions") or []) == 1
    card = _PUBLIC.text(events.espn_card(e)) if sport == "mma" or single_fight else ""
    return {"source": "espn", "id": str(e["id"]), "sport": label,
            "country": "" if kind == "international" else (lg or {}).get("country", ""),
            "league": name, "league_id": "%s/%s" % (sport, lg["slug"]) if lg and lg["slug"] else "",
            "kind": kind, "start": start, "stop": _unix(e["endDate"]) if e.get("endDate") else None,
            "title": e.get("name") or "", "teams": teams, "broadcasts": _broadcasts(comp),
            **({"preview": preview} if preview else {}), **({"desc": card} if card else {}),
            **({"place": place} if place else {}),
            **({"final": True} if final else {})}


# ESPN's racing competition types (F1), as the words a session is told by (app.sports.guide.session)
SESSION = {"FP1": "Practice 1", "FP2": "Practice 2", "FP3": "Practice 3", "Qual": "Qualifying",
           "SS": "Sprint Shootout", "SR": "Sprint", "Race": "Race"}


def _espn_games(e, sport, lg):
    """The normalized games of a scoreboard event: one, or one per session for a racing weekend whose competitions
    name their type. Probed live on Dec 11, 2026: an F1 weekend is one event with five competitions (type
    abbreviation FP1, FP2, FP3, SS, SR, Qual, Race), each with its own id, date and broadcasts; NASCAR and IndyCar
    events are the race alone, one competition without a type."""
    comps = [c for c in e.get("competitions") or [] if (c.get("type") or {}).get("abbreviation")] \
        if sport == "racing" else []
    parts = [dict(e, id=c.get("id"), date=c.get("date"), endDate=None, competitions=[c],
                  name="%s %s" % (e.get("name") or "", SESSION.get(c["type"]["abbreviation"],
                                                                   c["type"]["abbreviation"])))
             for c in comps] or [e]
    return [g for g in (_espn_game(x, sport, lg) for x in parts) if g]


def _league_id(e):
    for part in str(e.get("uid") or "").split("~"):
        if part.startswith("l:"):
            return part[2:]
    return ""


def _day_bounds(day):
    start = datetime.datetime.strptime(day, "%Y%m%d").replace(tzinfo=ZONE)
    return int(start.timestamp()), int((start + datetime.timedelta(days=1)).timestamp())


def espn_day(day, get_json=None):
    """ESPN's games of an Eastern day (`YYYYMMDD`) in every league. None when the league list or every scoreboard
    did not answer; a day where only some scoreboards answered gives their games (the failures are logged). A
    canceled or postponed game comes as {"gone": True, "id"}, so the index drops the copy it kept."""
    fetch = get_json or events._espn_json
    if busy("espn"):
        return None
    leagues = espn_leagues(get_json)
    if leagues is None:
        return None
    by_id = {(l["sport"], l["id"]): l for l in leagues}
    jobs = [("all", s, None) for s in ALL_BOARDS] + [("header", s, None) for s in HEADER_SPORTS] + [
        ("league", l["sport"], l) for l in leagues
        if l["slug"] and l["sport"] not in ALL_BOARDS + HEADER_SPORTS and taxonomy.sport_of("espn", l["sport"])]
    lo, hi = _day_bounds(day)

    def run(job):
        how, sport, lg = job
        if how == "header":
            data = fetch(HEADER % (sport, day)) or {}
            games = []
            for s in data.get("sports") or []:
                for hl in s.get("leagues") or []:
                    league = _league(sport, hl)
                    for e in hl.get("events") or []:
                        g = _espn_game(e, sport, league)
                        if g and (g.get("gone") or g["start"] < hi and (g["stop"] or g["start"]) >= lo):
                            games.append(g)
            return games
        data = fetch(SCOREBOARD % ("%s/%s" % (sport, "all" if how == "all" else lg["slug"]), day)) or {}
        return [g for e in data.get("events") or []
                for g in _espn_games(e, sport, lg or by_id.get((sport, _league_id(e))))]

    results = _pool(jobs, run)
    failed = [job for job, r in results if isinstance(r, Exception)]
    limited = next((r for _, r in results if getattr(r, "code", None) == 429), None)
    if limited is not None:     # busy even beside boards that answered: the index stops ESPN this refresh
        _failed("espn", limited)
    if failed:
        log.warning("ESPN day %s: %d of %d scoreboards not read (%s)", day, len(failed), len(jobs),
                    type(next(r for _, r in results if isinstance(r, Exception))).__name__)
    if jobs and len(failed) == len(jobs):
        return None
    seen, games = set(), []
    for _, r in results:
        for g in r if isinstance(r, list) else []:
            if g["id"] not in seen:
                seen.add(g["id"])
                games.append(g)
    return games


# ---------------------------------------------------------------- TheSportsDB

def _sportsdb_game(e, *, daily=False):
    if str(e.get("strPostponed") or "").strip().lower() == "yes":
        # Only a schedule read can remove a fixture. A detail lookup remains a miss.
        return {"gone": True, "id": str(e["idEvent"])} if daily and e.get("idEvent") else None
    label = taxonomy.sport_of("thesportsdb", e.get("strSport"))
    start = _unix(e.get("strTimestamp"))
    away, home = e.get("strAwayTeam") or "", e.get("strHomeTeam") or ""
    # An event with a date but no time is stamped 00:00 (seen Dec 11, 2026: F2 "Abu Dhabi Sprint Race", strTime
    # "00:00:00"). Midnight UTC is also a real start (19:00 Eastern), so with two sides it is believed unless
    # strTime is empty; an event without sides (a race session, a card) at exactly 00:00:00 is taken as untimed.
    untimed = start is None or start % 86400 == 0 and (not e.get("strTime") or not (away and home))
    if untimed:
        day = _unix(e.get("dateEvent")) if e.get("dateEvent") else start
        start = None if day is None else day - day % 86400 + 12 * 3600
    if not label or start is None or not e.get("idEvent"):
        return None
    league = (e.get("strLeague") or "").strip()     # " FIS Cross-Country Ski World Cup" (Dec 12, 2026)
    kind = taxonomy.league_kind(league)
    teams = [{"name": away, "id": str(e.get("idAwayTeam") or ""), "logo": e.get("strAwayTeamBadge") or ""},
             {"name": home, "id": str(e.get("idHomeTeam") or ""), "logo": e.get("strHomeTeamBadge") or ""}]

    def text(field):
        value = e.get(field)
        return _PUBLIC.text(value.strip()) if isinstance(value, str) else ""

    place = ", ".join(x for x in (text("strVenue"), text("strCity")) if x)
    image = next((url for field in ("strThumb", "strPoster", "strFanart", "strBanner")
                  if (url := _PUBLIC.link(xmltv._icon_url(e.get(field))))), "")
    badge = _PUBLIC.link(xmltv._icon_url(e.get("strLeagueBadge")))
    desc = text("strDescriptionEN")[:8000]
    if desc and common._key(desc) == common._key(e.get("strEvent")):
        desc = ""   # a repeated title still needs a description
    # A draw with no named opponents can withdraw a bout given in an earlier answer.
    withdrawn = bool(desc) and label == "Combat" and not events.event_description(desc)
    return {"source": "thesportsdb", "id": str(e["idEvent"]), "sport": label,
            # shortcut: strCountry is the event's country, which is the league's except for a game played abroad;
            # the league's own country is one lookupleague.php request per league, if the tree needs it exact.
            # app.sports.index files a league ESPN also lists where ESPN does (_espn_filed)
            "country": "" if kind == "international" else e.get("strCountry") or "",
            "league": league, "league_id": str(e.get("idLeague") or ""), "kind": kind, "start": start,
            "stop": None, "title": e.get("strEvent") or "", "teams": teams if away and home else [],
            **({"league_logo": badge} if badge else {}),
            "desc": "" if withdrawn else desc, **({"desc_withdrawn": True} if withdrawn else {}),
            "place": place[:200], "image": image,
            "broadcasts": [], **({"timed": False} if untimed else {})}


def sportsdb_event(key, eid, get_json=None):
    """One card's details by its schedule id. An empty answer is a miss, not a failed schedule read."""
    if not key or not re.fullmatch(r"[0-9]+", eid) or busy("thesportsdb"):
        return None
    try:
        data = schedule._sportsdb_fetch(get_json)(schedule._sportsdb_url(key, "lookupevent.php?id=" + eid)) or {}
        rows = [e for e in data.get("events") or [] if str(e.get("idEvent")) == eid]
        return (_sportsdb_game(rows[0]) or {}) if len(rows) == 1 else {}
    except Exception as exc:  # noqa: BLE001 - only the status or type, never the URL with its key
        log.warning("TheSportsDB card not read (%s)", _failed("thesportsdb", exc))
        return None


def sportsdb_search(key, title, day, get_json=None):
    """Public schedule names only. Search is by UTC date, but may return other dates or several starts."""
    if not key or not title or busy("thesportsdb"):
        return None
    try:
        rest = "searchevents.php?e=%s&d=%s" % (urllib.parse.quote(title.replace(" ", "_"), safe=""), _date(day))
        data = schedule._sportsdb_fetch(get_json)(schedule._sportsdb_url(key, rest)) or {}
        rows = data.get("event") or data.get("events") or []
        return [g for g in map(_sportsdb_game, rows) if g]
    except Exception as exc:  # noqa: BLE001 - no request URL in the log
        log.warning("TheSportsDB event search failed (%s)", _failed("thesportsdb", exc))
        return None


def _date(day):
    return "%s-%s-%s" % (day[:4], day[4:6], day[6:])


def sportsdb_day(key, day, get_json=None, triller=None):
    """TheSportsDB's games of a day (`YYYYMMDD`; TheSportsDB's own date, UTC) in every sport. None without a key
    or when it does not answer (or answered HTTP 429 a moment ago)."""
    key = str(key or "").strip()
    if not key or busy("thesportsdb"):
        return None
    try:
        data = schedule._sportsdb_fetch(get_json)(schedule._sportsdb_url(key, "eventsday.php?d=%s" % _date(day))) or {}
        rows = data.get("events") or []
        if len(rows) >= SPORTSDB_DAY_MOST:
            log.warning("TheSportsDB day %s: %d games, the most one answer holds; some may be missing", day, len(rows))
        games = [g for e in rows if (g := _sportsdb_game(e, daily=True))]
    except Exception as exc:  # noqa: BLE001
        log.warning("TheSportsDB day %s not read (%s)", day, _failed("thesportsdb", exc))
        return None
    # Some US cards give only the local event date. Use the same Eastern day as the other
    # US schedules. A streaming page's venue can belong to a different show.
    for g in games:
        if triller and g.get("timed") is False and g["sport"] == "Combat" and g["country"] == "United States":
            try:
                date = datetime.datetime.fromtimestamp(g["start"], ZONE).date()
                show = triller.broadcast(g["league"], g["title"], date, ZONE)
                if show:
                    g.update(date_only_start=g["start"], start=show[0], timed=True,
                             image=g["image"] or _PUBLIC.link(xmltv._icon_url(show[1])))
            except Exception as exc:  # noqa: BLE001 - no event page must lose the day's other listings
                log.warning("TrillerTV card not read (%s)", type(exc).__name__)
    return games


def sportsdb_tv(key, day, get_json=None):
    """TheSportsDB's TV listings of a day (`YYYYMMDD`) as {event id: [broadcast]}, the country a name ("United
    Kingdom"). {} without a key or with a free key (one row a day); None when it does not answer."""
    key = str(key or "").strip()
    if not key or key in SPORTSDB_FREE:
        return {}
    if busy("thesportsdb"):
        return None
    try:
        data = schedule._sportsdb_fetch(get_json)(schedule._sportsdb_url(key, "eventstv.php?d=%s" % _date(day))) or {}
        rows = data.get("tvevents") or []
    except Exception as exc:  # noqa: BLE001
        log.warning("TheSportsDB TV listings %s not read (%s)", day, _failed("thesportsdb", exc))
        return None
    found = {}
    for row in rows if isinstance(rows, list) else []:
        event, name = str(row.get("idEvent") or ""), (row.get("strChannel") or "").strip()
        if not event or not name:
            continue
        cast = {"country": row.get("strCountry") or "", "name": name, "kind": "tv"}
        if cast not in found.setdefault(event, []):
            found[event].append(cast)
    return found
