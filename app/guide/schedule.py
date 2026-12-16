"""Team schedules for event groups of kind "teams": which games a league has on a day.

A game is a dict: id, league (readable name), name, start (UTC), stop (UTC or None: ESPN gives no end), teams
[away, home], home_logo, place, source ("espn" or "thesportsdb").

ESPN's scoreboards are asked one league and one day at a time, kept in cache/espn-board-<league>-<day>.json and
refreshed at most hourly. When ESPN does not answer, the cached copy is used whatever its age, and that league and
day (or that league's team list) is not asked again for FAIL_SECONDS.

TheSportsDB (optional, only with config["thesportsdb_key"]) is a second source. Its v1 API (the key is part of the
URL path; v2 is premium and not used: a premium key answers every v1 call with larger lists). Confirmed 2026-12-03 against the published free test key:
    league list   https://www.thesportsdb.com/api/v1/json/{key}/all_leagues.php
                  -> {"leagues": [{"idLeague", "strLeague", "strSport"}]}
    events by day https://www.thesportsdb.com/api/v1/json/{key}/eventsday.php?d=YYYY-MM-DD&l=<idLeague>
                  -> {"events": [{"idEvent", "strTimestamp" (UTC), "strEvent", "strLeague", "strHomeTeam",
                  "strAwayTeam", "strHomeTeamBadge", "strVenue", "strPostponed"}]} ("events" is null with no games)
    team list     https://www.thesportsdb.com/api/v1/json/{key}/search_all_teams.php?l=<strLeague>
                  -> {"teams": [{"strTeam", "strTeamShort", "strBadge"}]}
eventsday takes the league id (a name answers "Invalid League ID"), so a league value is "tsdb:<idLeague>". The
team list takes the league name (lookup_all_teams.php?id= answered another league's teams), found in the league
list. Its games and teams are kept in the same cache shapes as ESPN's (under the league "tsdb:<id>"), so
cached_games and cached_teams serve both. When ESPN does not answer for a league and day and nothing is cached, the
TheSportsDB league with the same name (SPORTSDB_ALIASES, else the same name or one ending in it) fills that day in
ESPN's cache, stamped stale so ESPN is asked again after the backoff. Not done: asking TheSportsDB when ESPN
answers but does not know a team. The key is never logged: every log line here names the host and the error type
only, and the key is also redacted in app.hub.

Only the full guide refresh (refresh, called from xmltv._refresh) goes to the network. The M3U, the sync tick and
the events-only guide rebuild read the cached copies (cached_games, cached_teams), whatever their age.
"""

import datetime
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse

from app.providers.catalog import atomic_write_json

from . import events

log = logging.getLogger("coax.guide.schedule")

REFRESH_SECONDS = 3600
FAIL_SECONDS = 600      # after ESPN fails for a league and day, it is not asked again for this long
SCHEDULE_ZONE = "America/New_York"   # scoreboards are asked by Eastern day

_failed = {}            # (league, day) or (league, "teams") -> when ESPN last failed for it

ESPN_LEAGUES = {
    "football/college-football": "College Football",
    "basketball/mens-college-basketball": "Men's College Basketball",
    "basketball/womens-college-basketball": "Women's College Basketball",
    "volleyball/womens-college-volleyball": "Women's College Volleyball",
    "soccer/usa.ncaa.m.1": "Men's College Soccer",
    "soccer/usa.ncaa.w.1": "Women's College Soccer",
    "hockey/mens-college-hockey": "Men's College Hockey",
    "hockey/womens-college-hockey": "Women's College Hockey",
    "field-hockey/womens-college-field-hockey": "Women's College Field Hockey",
    "baseball/college-baseball": "College Baseball",
    "baseball/college-softball": "College Softball",
    "lacrosse/mens-college-lacrosse": "Men's College Lacrosse",
    "lacrosse/womens-college-lacrosse": "Women's College Lacrosse",
    "football/nfl": "NFL",
    "basketball/nba": "NBA",
    "basketball/wnba": "WNBA",
    "hockey/nhl": "NHL",
    "baseball/mlb": "MLB",
    "soccer/usa.1": "MLS",
    "soccer/usa.nwsl": "NWSL",
    "soccer/usa.usl.1": "USL Championship",
    "soccer/eng.1": "Premier League",
    "soccer/eng.2": "EFL Championship",
    "soccer/eng.w.1": "Women's Super League",
    "soccer/esp.1": "La Liga",
    "soccer/ger.1": "Bundesliga",
    "soccer/ger.2": "2. Bundesliga",
    "soccer/ita.1": "Serie A",
    "soccer/fra.1": "Ligue 1",
    "soccer/mex.1": "Liga MX",
    "soccer/aus.1": "A-League Men",
    "soccer/uefa.champions": "UEFA Champions League",
    "soccer/uefa.europa": "UEFA Europa League",
    "soccer/uefa.europa.conf": "UEFA Conference League",
    "mma/ufc": "UFC",
}


SPORTSDB_V1 = "https://www.thesportsdb.com/api/v1/json/%s/"
SPORTSDB_LEAGUES_DAYS = 7
SPORTSDB_TIMEOUT = 5    # the Settings league list is asked for by a person waiting for it
# Every TheSportsDB v1 request in the process goes through one gate. The free key answers about 9 quick requests,
# then 429 for about 100 s (measured Dec 12, 2026); requests 2.1 s apart all pass. After a 429 nobody asks again
# until SPORTSDB_COOL has passed, so one caller's burst no longer fails every other caller's reads.
SPORTSDB_GAP = 2.1
# A premium key may ask 100 requests a minute (thesportsdb.com/documentation, "Rate Limits"; free 30, business 120):
# 0.7 s apart leaves room under it. The gap is read from the key in a v1 URL.
SPORTSDB_PREMIUM_GAP = 0.7
SPORTSDB_FREE = ("123", "3")    # the published free keys
SPORTSDB_COOL = 120
_SPORTSDB_KEY = re.compile(r"/api/v1/json/([^/?]+)/")
_sportsdb_gate = threading.Lock()
_sportsdb_next = 0.0    # time.monotonic() before which no request is sent
_sportsdb_cool = 0.0    # time.monotonic() before which every request is refused (after a 429)
SPORTSDB_ALIASES = {    # ESPN's league name -> TheSportsDB's
    "Premier League": "English Premier League", "EFL Championship": "English League Championship",
    "La Liga": "Spanish La Liga", "Bundesliga": "German Bundesliga", "Serie A": "Italian Serie A",
    "Ligue 1": "French Ligue 1", "MLS": "American Major League Soccer",
}


def _cache_path(league, day):
    from app import guide
    return os.path.join(guide.cache_dir(), "espn-board-%s-%s.json" % (league.replace("/", "-").replace(":", "-"), day))


def _read(path):
    """The cached {"fetched_at", "games"} with start times parsed, or None."""
    try:
        with open(path, encoding="utf-8") as f:
            stored = json.load(f)
        fetched = datetime.datetime.fromisoformat(stored["fetched_at"])
        games = [dict(g, start=datetime.datetime.fromisoformat(g["start"])) for g in stored["games"]]
        return fetched, games
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _games(league, day, fetch, failure, get_json=None):
    """The cached games of a league and day while fresh, else fetch() (a list of games) and keep them; when it
    fails, the cached copy whatever its age, else None, and the league and day is not asked again for FAIL_SECONDS.
    failure(exc, cached) is the one line logged."""
    path = _cache_path(league, day)
    cached = _read(path)
    now = events.clock()
    if cached and (now - cached[0]).total_seconds() < REFRESH_SECONDS:
        return cached[1]
    if _backing_off((league, day), now):
        return cached[1] if cached else None
    try:
        games = fetch()
    except _Stop:    # skipped, not failed: nothing to log and no backoff
        return cached[1] if cached else None
    except Exception as exc:  # noqa: BLE001 - an old copy beats no schedule
        log.warning("%s", failure(exc, cached))
        _failed[(league, day)] = now
        return cached[1] if cached else None
    _failed.pop((league, day), None)
    _keep(path, now, games)
    return games


def _keep(path, stamp, games, filled=False):
    """Cache games; filled marks a copy TheSportsDB filled in for ESPN (an empty one included), which the next
    refresh asks TheSportsDB for again while ESPN still does not answer."""
    stored = {"fetched_at": stamp.isoformat(), "games": [dict(g, start=g["start"].isoformat()) for g in games]}
    if filled:
        stored["filled"] = True
    try:
        atomic_write_json(path, stored)
    except OSError as exc:
        log.warning("could not keep a schedule: %s", exc)


def espn_games(league, day, get_json=None):
    """ESPN's games for a scoreboard path (`soccer/eng.1`) on a day (`YYYYMMDD`, Eastern), or None when ESPN does
    not answer and nothing is cached."""
    def fetch():
        data = (get_json or events._espn_json)(events.ESPN_SCOREBOARD % (league, day)) or {}
        return [{"id": g["id"], "league": ESPN_LEAGUES.get(league) or g["league"], "name": g["name"],
                 "start": g["start"], "stop": None, "teams": g["sides"], "home_logo": g["logo"],
                 "place": g["place"], "source": "espn"} for g in events.board_games(league, data)]

    def failure(exc, cached):
        return "ESPN scoreboard %s for %s not read (%s)%s" % (
            league, day, type(exc).__name__, "; using the cached copy" if cached else "")
    return _games(league, day, fetch, failure)


# ---------------------------------------------------------------- TheSportsDB

def _sportsdb_url(key, rest):
    return SPORTSDB_V1 % urllib.parse.quote(key, safe="") + rest


class SportsdbBusy(Exception):
    """TheSportsDB answered 429 a moment ago: not asked again until the cool-down has passed."""

    code = 429      # read as the 429 it stands for (sports.sources._failed)


def _retry_after(headers):
    """Seconds from a Retry-After header (delta-seconds only), or None. A date form is ignored."""
    try:
        value = headers.get("Retry-After") if headers is not None else None
    except Exception:  # noqa: BLE001 - no header is no instruction
        return None
    try:
        seconds = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def _sportsdb_get(url, sleep=time.sleep, now=time.monotonic):
    """One request through the gate: spaced SPORTSDB_GAP apart (SPORTSDB_PREMIUM_GAP with a premium key), refused
    during the cool-down after a 429. The cool-down is the server's Retry-After when it sends one, else SPORTSDB_COOL."""
    global _sportsdb_next, _sportsdb_cool
    with _sportsdb_gate:
        if now() < _sportsdb_cool:
            raise SportsdbBusy("HTTP 429")
        wait = _sportsdb_next - now()
        if wait > 0:
            sleep(wait)
        try:
            return events._espn_json(url, timeout=SPORTSDB_TIMEOUT)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                _sportsdb_cool = now() + (_retry_after(exc.headers) or SPORTSDB_COOL)
            raise
        finally:
            _sportsdb_next = now() + _sportsdb_gap(url)


def _sportsdb_gap(url):
    """SPORTSDB_PREMIUM_GAP after a request with a key that is not a free one, else SPORTSDB_GAP."""
    found = _SPORTSDB_KEY.search(url)
    return SPORTSDB_PREMIUM_GAP if found and urllib.parse.unquote(found.group(1)) not in SPORTSDB_FREE \
        else SPORTSDB_GAP


def _sportsdb_fetch(get_json):
    return get_json or _sportsdb_get


def sportsdb_leagues(key, get_json=None):
    """TheSportsDB's leagues as {league id: name}, kept 7 days (cache/sportsdb-leagues.json). When it does not
    answer, the old copy whatever its age, else {}. Asked again after FAIL_SECONDS at the earliest."""
    from app import guide
    path = os.path.join(guide.cache_dir(), "sportsdb-leagues.json")
    now = events.clock()
    try:
        with open(path, encoding="utf-8") as f:
            stored = json.load(f)
        leagues = {str(i): str(n) for i, n in stored["leagues"].items()}
        fresh = events._time_ok(stored.get("fetched_at"), SPORTSDB_LEAGUES_DAYS)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        leagues, fresh = None, False
    if fresh or _backing_off(("sportsdb", "leagues"), now):
        return leagues or {}
    try:
        data = _sportsdb_fetch(get_json)(_sportsdb_url(key, "all_leagues.php")) or {}
        found = {str(x["idLeague"]): str(x["strLeague"]) for x in data.get("leagues") or []
                 if x.get("idLeague") and x.get("strLeague")}
        if not found:
            raise ValueError("no leagues in the answer")
    except _Stop:
        return leagues or {}
    except SportsdbBusy:   # the gate's cool-down is not a failed read: asking again when it lifts may succeed
        return leagues or {}
    except Exception as exc:  # noqa: BLE001
        log.warning("TheSportsDB league list not read (%s)%s", type(exc).__name__,
                    "; using the last copy" if leagues else "")
        _failed[("sportsdb", "leagues")] = now
        return leagues or {}
    _failed.pop(("sportsdb", "leagues"), None)
    try:
        atomic_write_json(path, {"fetched_at": now.isoformat(), "leagues": found})
    except OSError as exc:
        log.warning("could not keep the TheSportsDB league list: %s", exc)
    return found


def _sportsdb_game(e):
    try:
        at = datetime.datetime.fromisoformat(e["strTimestamp"])
        start = at.astimezone(datetime.timezone.utc) if at.tzinfo else at.replace(tzinfo=datetime.timezone.utc)
    except (KeyError, TypeError, ValueError):
        return None
    if str(e.get("strPostponed") or "").lower() == "yes" or not e.get("idEvent"):
        return None
    away, home = e.get("strAwayTeam") or "", e.get("strHomeTeam") or ""
    return {"id": "tsdb-%s" % e["idEvent"], "league": e.get("strLeague") or "",
            "name": "%s at %s" % (away, home) if away and home else e.get("strEvent") or "",
            "start": start, "stop": None, "teams": [away, home], "home_logo": e.get("strHomeTeamBadge") or "",
            "place": e.get("strVenue") or "", "source": "thesportsdb"}


def sportsdb_games(key, league_id, day, get_json=None):
    """TheSportsDB's games for a league id on a day (`YYYYMMDD`, Eastern), kept under the league "tsdb:<id>" like
    ESPN's; None when it does not answer and nothing is cached."""
    league = "tsdb:%s" % league_id

    def fetch():
        date = "%s-%s-%s" % (day[:4], day[4:6], day[6:])
        data = _sportsdb_fetch(get_json)(_sportsdb_url(key, "eventsday.php?d=%s&l=%s" % (
            date, urllib.parse.quote(str(league_id), safe="")))) or {}
        return [g for g in map(_sportsdb_game, data.get("events") or []) if g]

    def failure(exc, cached):
        return "TheSportsDB games %s for %s not read (%s)%s" % (
            league_id, day, type(exc).__name__, "; using the cached copy" if cached else "")
    return _games(league, day, fetch, failure)


def _norm(name):
    return re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()


def sportsdb_match(espn_name, leagues):
    """The id of the TheSportsDB league with ESPN's league name (an alias, the same name, or the one name that ends
    in it), or None."""
    want = _norm(SPORTSDB_ALIASES.get(espn_name, espn_name))
    for hits in ([i for i, n in leagues.items() if _norm(n) == want],
                 [i for i, n in leagues.items() if _norm(n).endswith(" " + want)]):
        if hits:
            return hits[0] if len(hits) == 1 else None
    return None


def _sportsdb_teams(key, league_id, name, get_json, now):
    """Keep the team list of a TheSportsDB league (cache/espn-teams-tsdb-<id>.json, as ESPN's), asked again after
    ESPN_DAYS and backed off like ESPN's."""
    league = "tsdb:%s" % league_id
    path = events.teams_cache_path(league)
    try:
        with open(path, encoding="utf-8") as f:
            stored = json.load(f)
    except (OSError, ValueError):
        stored = None
    if (stored and events._time_ok(stored.get("fetched_at"), events.ESPN_DAYS)) or _backing_off((league, "teams"), now):
        return
    try:
        data = _sportsdb_fetch(get_json)(_sportsdb_url(key, "search_all_teams.php?l=%s" % urllib.parse.quote(name))) or {}
        teams = [{"name": t["strTeam"], "abbreviation": (t.get("strTeamShort") or "").upper(),
                  "logo": t.get("strBadge") or ""} for t in data.get("teams") or [] if t.get("strTeam")]
        if not teams:
            raise ValueError("no teams in the answer")
        atomic_write_json(path, {"fetched_at": now.isoformat(), "teams": teams})
    except _Stop:
        return
    except Exception as exc:  # noqa: BLE001
        log.warning("TheSportsDB team list %s not read (%s)%s", league_id, type(exc).__name__,
                    "; using the last copy" if stored else "")
        _failed[(league, "teams")] = now
        return
    _failed.pop((league, "teams"), None)


def _filled(league, day):
    """Whether the cached copy of a league and day is one TheSportsDB filled in for ESPN."""
    try:
        with open(_cache_path(league, day), encoding="utf-8") as f:
            return json.load(f).get("filled") is True
    except (OSError, ValueError, AttributeError):
        return False


def cached_games(league, day):
    """The league's cached games on `day` whatever their age, or None when there is no cached copy. No network."""
    cached = _read(_cache_path(league, day))
    return cached[1] if cached else None


def cached_teams(league):
    """ESPN's cached team list for a scoreboard path whatever its age ([{"name", "abbreviation", "logo"}]), or None
    when there is no cached copy. No network."""
    try:
        with open(events.teams_cache_path(league), encoding="utf-8") as f:
            teams = json.load(f)["teams"]
        return teams if isinstance(teams, list) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def team_leagues(config):
    """The leagues of the team groups that are tagged and selected on a provider switched on."""
    leagues = set()
    for provider in config.get("providers") or []:
        if provider.get("enabled", True) is False:
            continue
        selected = set(provider.get("groups") or [])
        for group, tag in ((provider.get("event_groups") or {}).items()):
            if isinstance(tag, dict) and tag.get("kind") == "teams" and tag.get("league") and group in selected:
                leagues.add(tag["league"])
    return leagues


def days_around(now):
    """Yesterday, today and tomorrow as Eastern `YYYYMMDD` days."""
    import zoneinfo
    today = now.astimezone(zoneinfo.ZoneInfo(SCHEDULE_ZONE)).date()
    return [(today + datetime.timedelta(days=offset)).strftime("%Y%m%d") for offset in (-1, 0, 1)]


def _backing_off(key, now):
    failed = _failed.get(key)
    return failed is not None and datetime.timedelta(0) <= now - failed < datetime.timedelta(seconds=FAIL_SECONDS)


class _Stop(Exception):
    """The refresh is past its deadline or ESPN did not connect: no more requests."""


def refresh(config, get_json=None):
    """Fetch the scoreboards for yesterday, today and tomorrow and the team list of every tagged team league, so
    the request paths find them cached. Part of the full guide refresh (it holds the refresh lock), so the whole
    of it gets events.LOOKUP_SECONDS: past that, or after the first connection error of a host (an HTTP error
    answer is not one), that host's remaining leagues and days are skipped, logged once. With a TheSportsDB key
    set, its leagues ("tsdb:<id>") are fetched too, and it fills the league and days ESPN did not answer for.
    Never raises."""
    deadline = time.monotonic() + events.LOOKUP_SECONDS

    def guard(fetch):
        stop = []

        def guarded(url):
            if stop:
                raise _Stop()
            if time.monotonic() > deadline:
                stop.append("too slow")
                raise _Stop()
            try:
                return fetch(url)
            except urllib.error.HTTPError:
                raise
            except Exception as exc:
                stop.append(type(exc).__name__)
                raise
        return stop, guarded

    key = str(config.get("thesportsdb_key") or "").strip()
    now = events.clock()
    days = days_around(now)
    leagues = sorted(team_leagues(config))
    espn_stop, espn = guard(get_json or events._espn_json)
    missing = []    # (ESPN league, day) with no schedule from ESPN
    for league in leagues:
        if league not in ESPN_LEAGUES:
            continue
        try:
            for day in days:
                # A cached copy, however old, is ESPN's answer still, unless TheSportsDB filled it in: that one is
                # asked for again (it may have the game now, or a new time) until ESPN answers and replaces it.
                if espn_stop:
                    if cached_games(league, day) is None or _filled(league, day):
                        missing.append((league, day))
                elif espn_games(league, day, espn) is None or _filled(league, day):
                    missing.append((league, day))
            if espn_stop or _backing_off((league, "teams"), now):
                continue
            before = len(espn_stop)
            events.Espn(get_json=espn)._load(league)
            if len(espn_stop) > before and espn_stop[-1] != "too slow":
                _failed[(league, "teams")] = now
            else:
                _failed.pop((league, "teams"), None)
        except Exception:  # noqa: BLE001 - a schedule never stops the guide refresh
            log.exception("could not refresh the %s schedule", league)
    if espn_stop:
        log.warning("ESPN %s; the remaining team schedules skipped until the next guide refresh",
                    "too slow" if espn_stop[0] == "too slow" else "not answering (%s)" % espn_stop[0])
    tsdb = [l for l in leagues if l.startswith("tsdb:")]
    if key and (tsdb or missing):
        _refresh_sportsdb(key, tsdb, missing, days, now, guard(get_json or events._espn_json))


def _refresh_sportsdb(key, tsdb, missing, days, now, guard):
    stop, fetch = guard
    try:
        names = sportsdb_leagues(key, fetch)
        for league in tsdb:
            lid = league[5:]
            if lid not in names:
                continue
            for day in days:
                if not stop:
                    sportsdb_games(key, lid, day, fetch)
            if not stop:
                _sportsdb_teams(key, lid, names[lid], fetch, now)
        for league, day in missing:
            lid = sportsdb_match(ESPN_LEAGUES[league], names)
            games = sportsdb_games(key, lid, day, fetch) if lid and not stop else None
            if games is not None:    # stamped stale, so ESPN is asked again once its backoff is over
                _keep(_cache_path(league, day), now - datetime.timedelta(seconds=REFRESH_SECONDS), games, True)
    except Exception:  # noqa: BLE001 - a schedule never stops the guide refresh
        log.exception("could not refresh the TheSportsDB schedules")
    if stop:
        log.warning("TheSportsDB %s; the remaining schedules skipped until the next guide refresh",
                    "too slow" if stop[0] == "too slow" else "not answering (%s)" % stop[0])
