"""Team schedules for event groups of kind "teams": which games a league has on a day.

A game is a dict: id, league (readable name), name, start (UTC), stop (UTC or None: ESPN gives no end), teams
[away, home], home_logo, place, source ("espn" or "thesportsdb").

ESPN's scoreboards are asked one league and one day at a time, kept in cache/espn-board-<league>-<day>.json and
refreshed at most hourly. When ESPN does not answer, the cached copy is used whatever its age, and that league and
day (or that league's team list) is not asked again for FAIL_SECONDS.

Only the full guide refresh (refresh, called from xmltv._refresh) goes to the network. The M3U, the sync tick and
the events-only guide rebuild read the cached copies (cached_games, cached_teams), whatever their age.
"""

import datetime
import json
import logging
import os
import time
import urllib.error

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


def _cache_path(league, day):
    from app import guide
    return os.path.join(guide.cache_dir(), "espn-board-%s-%s.json" % (league.replace("/", "-"), day))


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


def espn_games(league, day, get_json=None):
    """ESPN's games for a scoreboard path (`soccer/eng.1`) on a day (`YYYYMMDD`, Eastern), or None when ESPN does
    not answer and nothing is cached."""
    path = _cache_path(league, day)
    cached = _read(path)
    now = events.clock()
    if cached and (now - cached[0]).total_seconds() < REFRESH_SECONDS:
        return cached[1]
    failed = _failed.get((league, day))
    if failed is not None and datetime.timedelta(0) <= now - failed < datetime.timedelta(seconds=FAIL_SECONDS):
        return cached[1] if cached else None
    try:
        data = (get_json or events._espn_json)(events.ESPN_SCOREBOARD % (league, day)) or {}
        games = [{"id": g["id"], "league": ESPN_LEAGUES.get(league) or g["league"], "name": g["name"],
                  "start": g["start"], "stop": None, "teams": g["sides"], "home_logo": g["logo"],
                  "place": g["place"], "source": "espn"} for g in events.board_games(league, data)]
    except Exception as exc:  # noqa: BLE001 - an old copy beats no schedule
        log.warning("ESPN scoreboard %s for %s not read (%s)%s", league, day, type(exc).__name__,
                    "; using the cached copy" if cached else "")
        _failed[(league, day)] = now
        return cached[1] if cached else None
    _failed.pop((league, day), None)
    try:
        atomic_write_json(path, {"fetched_at": now.isoformat(),
                                 "games": [dict(g, start=g["start"].isoformat()) for g in games]})
    except OSError as exc:
        log.warning("could not keep the ESPN scoreboard for %s: %s", league, exc)
    return games


def team_games(config, league, day):
    """The league's games on `day`, from the source that covers it (ESPN for now), or None when the league is
    unknown or its source does not answer."""
    if league in ESPN_LEAGUES:
        return espn_games(league, day)
    return None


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
    of it gets events.LOOKUP_SECONDS: past that, or after the first connection error (an HTTP error answer is not
    one), the remaining leagues and days are skipped, logged once. Never raises."""
    fetch = get_json or events._espn_json
    deadline = time.monotonic() + events.LOOKUP_SECONDS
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

    now = events.clock()
    days = days_around(now)
    for league in sorted(team_leagues(config)):
        if league not in ESPN_LEAGUES:
            continue
        try:
            for day in days:
                if stop:
                    break
                espn_games(league, day, guarded)
            if stop or _backing_off((league, "teams"), now):
                continue
            before = len(stop)
            events.Espn(get_json=guarded)._load(league)
            if len(stop) > before:
                _failed[(league, "teams")] = now
            else:
                _failed.pop((league, "teams"), None)
        except Exception:  # noqa: BLE001 - a schedule never stops the guide refresh
            log.exception("could not refresh the %s schedule", league)
        if stop:
            break
    if stop:
        log.warning("ESPN %s; the remaining team schedules skipped until the next guide refresh",
                    "too slow" if stop[0] == "too slow" else "not answering (%s)" % stop[0])
