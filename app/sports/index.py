"""The sports index: every game of today and the next 13 days, from ESPN, JustWatch Sports and TheSportsDB, in
one SQLite file (cache/sports.db), merged into canonical leagues, teams and games.

A refresh keeps each source's answers (table raw, per source, scope and day) and builds the whole file again from
them in a temporary file that is renamed over the old one, so a reader never sees half an index. A source that
does not answer, or answers with nothing, keeps its previous rows. ESPN answers are replaced per league and day:
a day where some scoreboards failed never deletes the games of the leagues that did not answer.

A first build is written as soon as ESPN's days are in (status ready, the other sources "not read yet") and again
at the end. JustWatch's events are the same in every country and only the offers differ, so each day's events
are read from one country (JW_FIRST) on ESPN's schedule, 14 reads on a first build, and the other countries'
offers follow JW_LATER reads a refresh: never read first, near days first, then whatever is oldest once it is
FAR_AGE old. With 26 countries that is 44 reads on a first build instead of 364, every country and day read
within 12 hourly refreshes (today and tomorrow within 2), and each read again about every 12 hours.

A source that refuses GIVE_UP reads in a row, or says it is busy (HTTP 429), is not asked again in that refresh;
what was not read stays due for the next one. Each source's status counts the days whose last read failed (kept
in meta "failed"): "ok", "ok, 2 days not answered (HTTP 503)", or "not answered (HTTP 429)" from half the days up
or when nothing it was asked in this refresh was answered. A refresh that asks a source nothing keeps its status.

Canonical keys: league '<sport>/<country or intl>/<slug>', team '<sport>/<country or intl>/<slug>', game
'<source>:<id>' of its first source in SOURCES order. Teams of different sources are one team when their names
are (common._same_team) in the same sport and country with the same squad words (a women's league's
clubs get " Women"); a game in an international competition finds its clubs in
any country. Games are one game when they have the same teams (or, without teams, the same title) and start
within common.CLOCK_NEAR. A team has no league: its games carry theirs, so a club follows itself into a cup.

Motorsport sessions carry each source's own title ("Crypto.com Miami Grand Prix Sprint" on ESPN, "Miami Grand Prix
2026 Sprint" on JustWatch, the race as the bare "Abu Dhabi Grand Prix" on TheSportsDB), so two sources' teamless
motorsport games are also one game when their series agree (_series), they are the same session (guide.session)
with the same number (practice 1 is never practice 2; a numbered and an unnumbered one only when each is the
other's only match, _join_numbers) and start within CLOCK_NEAR. Measured on Dec 11, 2026: the
three sources gave the same minute for all 9 sessions compared (Miami and Abu Dhabi F1, a NASCAR race), and the
nearest two sessions of one kind and number were 4 h 25 min apart (a NASCAR qualifying and its race; an F1 sprint
qualifying and sprint 19 h 30 min), so 30 minutes joins a session and never two.

Golf is listed per tournament by ESPN and per round by TheSportsDB: a round joins the one tournament of another
source whose days span it and whose title has its words (_join_rounds). Tennis is not joined: ESPN lists a
tournament ("Nitto ATP Finals") and TheSportsDB untimed single matches under another name ("Masters Cup Zverev vs
Jodar"), so they share no words; each stays listed by its source.

A game a source gives a date but no time ("timed": False, see app.sports.sources) has no clock to compare. An
untimed motorsport session joins the one timed session of its series, kind and number on its date (_join_untimed)
and takes its start. One that joins nothing stays listed on its date, "timed" False, until the date is over
everywhere (UNTIMED_KEEP); app.sports.guide never gives it a game channel.

A league key can stop being a league: when leagues of two sources become one row the better source's key wins
(the merge needs a shared game, so it can appear days after a follow was saved), a league whose country was
found from its name leaves '<sport>/intl/...', and a league can move from one country to another (TheSportsDB's
venue majority, ESPN's slug table). A team key can stop being a team too: a club seen only in an international
competition is '<sport>/intl/<name>' until a game of its own country comes into the window, which files it under
that country (national games are matched first), and a club moves with its league. Each build compares its
leagues and teams with the last build's: a key that is none now leads to the one key its source ids are filed
under now. The alias table keeps each such key (source "key", kind "league" or "team") with the key it is filed
under now, to the end of a chain (A became B, then C: A leads to C) and never in a loop, from build to build even
after the games that proved it are gone and in what it leads to's off-season (while it is no league or team
itself); canonical() reads it, and every stored follow, pin and filter item is resolved through it, so config
is never rewritten.

Stream URLs and credentials never enter the index.
"""

import collections
import datetime
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
import urllib.parse

from app import guide
from app.guide import events

from . import common, plugins, taxonomy
from . import details as event_info
from .guide import broadcast_stop, card_parts, end, estimated_card_end, session
from .match import CARD_HOURS, GUIDE_AHEAD, SQUAD, _country, _group_country, _open_card, _words, whole_card

log = logging.getLogger("coax.sports.index")

DAYS = 14                   # today and the next 13 days
KEEP_BEFORE = 3 * 3600      # a game without a stop stays at least this long after its start, and to its expected
                            # end with overtime (guide.end), so ESPN's "final" is still read for a long game
UNTIMED_KEEP = 24 * 3600    # an untimed game (start: 12:00 UTC of its date) stays until its date is over everywhere
NEAR_DAYS = 2               # today and tomorrow are read again every hour, later days less often
NEAR_AGE = 50 * 60
FAR_AGE = 6 * 3600 - 10 * 60
PAUSE = 2                   # seconds between two source reads, so a low-power host is not hammered
JW_FIRST, JW_LATER = plugins.JW_FIRST, plugins.JW_LATER
GIVE_UP = 2                 # reads of one source refused in a row: it is left alone until the next refresh
SOURCES = tuple(p.NAME for p in plugins.SOURCES)   # rank order, and the status keys
NEAR = int(common.CLOCK_NEAR.total_seconds())
WOMEN = {"women", "womens", "ladies"}

_SCHEMA = """
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE raw (source TEXT, scope TEXT, day TEXT, at INTEGER, data TEXT, PRIMARY KEY (source, scope, day));
CREATE TABLE fetched (source TEXT, scope TEXT, day TEXT, at INTEGER, PRIMARY KEY (source, scope, day));
CREATE TABLE league (key TEXT PRIMARY KEY, sport TEXT, country TEXT, name TEXT, kind TEXT, logo TEXT, sources TEXT);
CREATE TABLE team (key TEXT PRIMARY KEY, sport TEXT, country TEXT, name TEXT, logo TEXT, sources TEXT);
CREATE TABLE alias (source TEXT, source_id TEXT, kind TEXT, key TEXT, PRIMARY KEY (source, source_id, kind));
CREATE TABLE game (key TEXT PRIMARY KEY, league_key TEXT, start INTEGER, stop INTEGER, title TEXT, sources TEXT,
                   timed INTEGER, final INTEGER, description TEXT, image TEXT);
CREATE INDEX game_start ON game (start);
CREATE INDEX game_league ON game (league_key);
CREATE TABLE game_team (game_key TEXT, team_key TEXT, side INTEGER);
CREATE INDEX game_team_team ON game_team (team_key);
CREATE INDEX game_team_game ON game_team (game_key);
CREATE TABLE broadcast (game_key TEXT, country TEXT, name TEXT, kind TEXT, source TEXT);
CREATE INDEX broadcast_game ON broadcast (game_key);
CREATE TABLE sources (game_key TEXT PRIMARY KEY, data TEXT, badge TEXT);
"""

_lock = threading.Lock()


def path():
    return os.path.join(guide.cache_dir(), "sports.db")


RESERVE = {"b", "ii", "reserves", "res"}    # Real Sociedad B and Real Sociedad II are one side, never the first team


def squad(name):
    return {"reserve" if w in RESERVE else "women" if w in WOMEN else w for w in SQUAD.intersection(_words(name))}


def team_name(name, league):
    # a women's league names its clubs like the men's ("Chelsea"): the squad word keeps them apart
    if WOMEN & set(_words(league or "")) and not squad(name):
        return name + " Women"
    return name


def _base(name):
    """The name without its squad words, compared once the squads agree."""
    return " ".join(w for w in _words(name) if w not in SQUAD)


def _slug(text):
    return common._key(text).replace(" ", "-")


def _espn_country(g):
    """An ESPN game with the country (and so the kind) its league id gives, when the id gives one."""
    country = taxonomy.espn_country(g.get("league_id"))
    if country is None or country == g.get("country"):
        return g
    return dict(g, country=country, kind=taxonomy.league_kind(g.get("league"), True) if country else "international")


def _pair(a, b):
    """Two [away, home] lists of the same two sides, in either order (common._same_team level 1, same squad)."""
    def one(x, y):
        return squad(x["name"]) == squad(y["name"]) and common._same_team(_base(x["name"]), _base(y["name"]), 1)
    return one(a[0], b[0]) and one(a[1], b[1]) or one(a[0], b[1]) and one(a[1], b[0])


def _espn_filed(games):
    """{TheSportsDB league id: country} for a national league whose games ESPN also lists (same sides, starts
    within CLOCK_NEAR), when every such game is in one country of ESPN's. TheSportsDB's strCountry is the venue's:
    its NHL games in Toronto and Ottawa made a second NHL under Canada (production, Dec 12, 2026)."""
    espn = {}
    for g in games:
        if g["source"] == "espn" and len(g.get("teams") or []) == 2 and g.get("country"):
            espn.setdefault((g["sport"], g["start"] // NEAR), []).append(g)
    seen = {}
    for g in games:
        if g["source"] != "thesportsdb" or len(g.get("teams") or []) != 2 or not g.get("country") \
                or not g.get("league_id"):
            continue
        for e in (e for n in (-1, 0, 1) for e in espn.get((g["sport"], g["start"] // NEAR + n), ())):
            if abs(e["start"] - g["start"]) <= NEAR and _pair(e["teams"], g["teams"]):
                seen.setdefault(g["league_id"], set()).add(e["country"])
    return {k: v.pop() for k, v in seen.items() if len(v) == 1}


MOST = 0.6      # a TheSportsDB league is filed in the country of more than this share of its games, else International


def _name_country(g):
    """The country a league's name gives (as named() in _build reads it), else ""."""
    key = common._key(g.get("league"))
    return (taxonomy.cricket_country(key) if g["sport"] == "Cricket" else "") or taxonomy.NAMED_COUNTRY.get(key) \
        or taxonomy.leading_country(key)


def _sportsdb_countries(games, remembered=None):
    """({TheSportsDB league id: country, "" for International} of every league with a two-team game TheSportsDB
    gives a country, so all its games are filed in one country; {league id: country} of the ESPN decisions to
    remember for the next build). TheSportsDB's strCountry is the venue's: the AHL was under
    Canada (5 games) and the United States (14), with its clubs twice (production, Dec 12, 2026). The country is the
    one ESPN files the same games in (_espn_filed, or remembered: what it filed in an earlier build, so a build
    without ESPN's answers, ESPN down or the league between ESPN's windows, keeps it), else the one its name gives, else the one of more than MOST of
    its games, else none: a competition of clubs from several countries (Club Friendlies 2 in Finland and 2 in
    Brazil, the European Rugby Champions Cup 4 England, 3 France, 1 each South Africa, Ireland, Wales)."""
    venues = {}
    for g in games:
        if g["source"] == "thesportsdb" and len(g.get("teams") or []) == 2 and g.get("country") \
                and g.get("league_id"):
            venues.setdefault(g["league_id"], (g, collections.Counter()))[1][g["country"]] += 1
    espn, out = {**(remembered or {}), **_espn_filed(games)}, {}
    for lid, (g, n) in venues.items():
        top, count = n.most_common(1)[0]
        out[lid] = espn.get(lid) or _name_country(g) or (
            "" if taxonomy._INTERNATIONAL.search(g.get("league") or "") or count <= MOST * sum(n.values()) else top)
    return out, espn


def _bucket_keys(name):
    """Every key under which a team that common._same_team (levels 0 and 1) could match this name is filed: its
    words, and each run of 2 or 3 initials of words next to each other ("KC" in Kansas City). Two names that match
    share a key, so a merge compares a team only with the teams of its keys, never with every team of the sport."""
    words = [w for w in common._key(name).split() if w not in common._STOP]
    initials = "".join(w[0] for w in words)
    return set(words) | {initials[i:i + n] for n in (2, 3) for i in range(len(initials) - n + 1)} | {
        "~" + _skeleton("".join(words))}


FORM = {"bsc", "sv", "ssv", "tsv", "vfl", "vfb", "tsg", "fk", "sk", "bk", "ac", "cd", "ud", "sd", "ssc"}
VOWELS = "aeiou"


def _skeleton(joined):
    return "".join(c for c in joined if c not in VOWELS)


def _close(a, b):
    """Two bases (_base) of one club written apart: a club-form word in place of the city (Hertha BSC, Hertha
    Berlin), or the same letters but for spacing, a hyphen or one vowel of transliteration (Al-Hazm, AlHazm, Al
    Hazem). Al Nassr is never Al Nasr, Al Ittihad never Al Ittifaq."""
    wa, wb = a.split(), b.split()
    if len(wa) == len(wb) >= 2:
        diff = [(x, y) for x, y in zip(wa, wb) if x != y]
        if len(diff) == 1 and (diff[0][0] in FORM) != (diff[0][1] in FORM):
            return True
    ja, jb = sorted(("".join(wa), "".join(wb)), key=len)
    if ja == jb:
        return bool(ja)
    if len(jb) != len(ja) + 1 or len(ja) < 6:
        return False
    i = next((i for i in range(len(ja)) if ja[i] != jb[i]), len(ja))
    return jb[i] in VOWELS and ja[i:] == jb[i + 1:]


SESSION_NUMBER = re.compile(r"\b(?:practice|fp|qualifying|sprint|shootout|race) ?(\d)\b")     # of common._key


# Words that name another series when one league name has them and the other does not: "Formula 1 Academy" is not
# Formula 1, "NASCAR Cup Series" not a bare "NASCAR", "IndyCar NXT" not IndyCar. Any other extra word is a sponsor
# or filler ("Craftsman", "FIA", "World Championship", "O'Reilly Auto Parts"). From the names the sources gave on
# Dec 11, 2026 (Formula 1, Formula 2, NASCAR Cup Series, NASCAR O'Reilly Auto Parts Series, NASCAR Truck Series,
# NASCAR Craftsman Truck Series) and the feeder and sister series of ESPN's racing leagues (f1, irl, nascar-premier,
# nascar-secondary, nascar-truck); ESPN's list itself was not read again for this.
OTHER_SERIES = {"academy", "2", "3", "4", "f2", "f3", "f4", "e", "truck", "trucks", "xfinity", "cup", "lights",
                "nxt", "women", "womens", "w", "sprint", "junior", "juniors", "regional", "lites", "modified",
                "arca", "pro", "ii", "iii", "challenge", "classic", "historic", "esports", "virtual", "sim"}


def _series(a, b):
    """Two league names of one racing series: one's words are all in the other's and the extra words name no other
    series (ESPN "NASCAR Truck Series", JustWatch "NASCAR Craftsman Truck Series"; never "Formula 1" and "Formula 1
    Academy")."""
    a, b = set(common._key(a).split()), set(common._key(b).split())
    return bool(a and b) and (a <= b or b <= a) and not (a ^ b) & OTHER_SERIES


def _clock(group):
    """The start of a group's first member with a real time, None when every member is untimed."""
    return next((m[0]["start"] for m in group["members"] if m[0].get("timed", True)), None)


def _kin(a, b):
    """Two groups that may be one session: no source in both, and their series agree."""
    return (not {m[0]["source"] for m in a["members"]} & {m[0]["source"] for m in b["members"]}
            and _series(a["members"][0][0].get("league"), b["members"][0][0].get("league")))


def _join_numbers(groups):
    """A session one source numbers and another does not ("Practice 1", "Practice": a weekend with one practice) is
    one game when, in one series and kind, exactly one unnumbered session starts within CLOCK_NEAR of exactly one
    numbered session. Two of either near each other join nothing."""
    def near(a):
        return [x for x in groups if x["heat"] and x["heat"][:3] == a["heat"][:3]
                and bool(x["heat"][3]) != bool(a["heat"][3]) and _clock(x) is not None
                and abs(_clock(x) - _clock(a)) <= NEAR and _kin(a, x)]
    for g in [x for x in groups if x["heat"] and not x["heat"][3] and _clock(x) is not None]:
        found = near(g)
        if len(found) == 1 and near(found[0]) == [g]:
            found[0]["members"] += g["members"]
            groups.remove(g)


def _join_untimed(groups):
    """Each untimed motorsport session joins the timed session of another source with its series, kind and number
    on its date, when there is exactly one: first among those starting on that date in UTC, then among those within
    that date anywhere. TheSportsDB's untimed rows carry a date alone, and a calendar copied by hand may give the
    venue's own date: that day starts up to 14 h before the UTC day (UTC+14) and ends up to 12 h after it (UTC-12).
    Two candidates (a sprint weekend's sprint qualifying and sprint are both "sprint") join nothing."""
    for g in [x for x in groups if x["heat"] and _clock(x) is None]:
        day = g["start"] - g["start"] % 86400
        near = [x for x in groups if x["heat"] == g["heat"] and _clock(x) is not None and _kin(g, x)]
        for lo, hi in ((day, day + 86400), (day - 14 * 3600, day + 36 * 3600)):
            found = [x for x in near if lo <= _clock(x) < hi]
            if found:
                if len(found) == 1:
                    found[0]["members"] += g["members"]
                    groups.remove(g)
                break


ROUND = re.compile(r"(?: (?:first|second|third|fourth|final) round| round \d)+$")     # of common._key


def _join_rounds(groups):
    """A golf day of one source joins the tournament of another that spans it, when exactly one fits. ESPN lists a
    tournament as one event from its first day to its last ("DP World Tour Championship", stop the last day's
    00:00 Eastern, moved to the end of that day in _build); TheSportsDB lists each round ("DP WORLD TOUR
    CHAMPIONSHIP DUBAI Final Round", often untimed). They fit when the words of one title, its round words left
    out, are all in the other's, and the day starts between the tournament's start and stop. Measured with the premium key on Nov 15 and Dec 13, 2026."""
    def first(x):
        return x["members"][0][0]

    def words(x):
        return set(ROUND.sub("", common._key(first(x).get("title"))).split())
    golf = [x for x in groups if first(x)["sport"] == "Golf" and not first(x).get("teams")]
    spans = [x for x in golf if (first(x).get("stop") or 0) - first(x)["start"] >= 86400]
    for g in [x for x in golf if x not in spans]:
        mine = words(g)
        found = [x for x in spans if first(x)["source"] != first(g)["source"] and mine and words(x)
                 and (mine <= words(x) or words(x) <= mine) and first(x)["start"] <= g["start"] < first(x)["stop"]]
        if len(found) == 1:
            found[0]["members"] += g["members"]
            groups.remove(g)


def _days(now, zone):
    first = datetime.datetime.fromtimestamp(now, zone).date()
    return [(first + datetime.timedelta(days=i)).strftime("%Y%m%d") for i in range(DAYS)]


def _default_sources():
    """The real source functions; a module not built yet is left out (its source is skipped)."""
    from . import sources
    triller = events.Trillertv()   # one schedule and page allowance shared by all days in this refresh
    found = {"espn": sources.espn_day, "espn_leagues": sources.espn_leagues,
             "sportsdb": lambda key, day: sources.sportsdb_day(key, day, triller=triller),
             "sportsdb_tv": sources.sportsdb_tv, "sportsdb_event": sources.sportsdb_event,
             "sportsdb_search": sources.sportsdb_search}
    try:
        from . import dazn
        found["dazn"] = dazn.Schedule().broadcast
    except ImportError:
        log.info("DAZN schedule not available")
    try:
        from . import justwatch
        found["justwatch"], found["justwatch_countries"] = justwatch.day, justwatch.countries
    except ImportError:
        log.info("JustWatch Sports source not available")
    try:
        from . import match
        found["match"], found["badge"] = _match_with_guide(match), match.badge
    except ImportError:
        log.info("sports stream matching not available")
    return found


def _stations_of(match, config):
    """The tuner call-sign map for the matcher: {"calls": {call sign: affiliate network}} from
    the cached Gracenote lineup index, or None. Disk only (cached_matcher reads no network and
    builds nothing); any failure loses the tuner tier, never the match. Keys are the matcher's
    own call-sign form: Gracenote writes "KTVULD" / "WCBS-TV", a tuner writes "KTVU-HD", and
    _call_root does not bridge those, so each station's call sign goes through match._call_sign."""
    try:
        from app.guide import gracenote
        regions = gracenote.regions_of(config)
        matcher = gracenote.cached_matcher(regions) if regions else None
        if matcher is None:
            return None
        calls = {}
        for st in matcher.stations:
            # The network a station carries is its affiliate code's network: gracenote.AFFILIATE
            # maps a network name to its stations' affiliate code ("FOX" -> "FOX", "TELEMUNDO" ->
            # "TELE"), so invert it once. Two stations can normalize to one key (a main and its
            # "-DT" twin); the first in the index wins, which is the affinity the lineup carries.
            call = match._call_sign(st.get("call_sign") or "", "1.1")
            affiliate = (st.get("affiliate") or "").upper()
            network = next((name for name, code in gracenote.AFFILIATE.items()
                            if code.upper() == affiliate), "")
            if call and network:
                calls.setdefault(call, network)
        return {"calls": calls} if calls else None
    except Exception:  # noqa: BLE001 - tuner channels simply match nothing by network without it
        log.warning("sports matching: Gracenote stations not read; tuner call signs unmatched")
        return None


def _match_with_guide(match):
    """match.find with the guide-evidence tier wired (Dec 2026 review): publish called find(config, games)
    with guide=None, so the tier (a provider guide program naming both teams, mapped by tvg-id) never ran in
    production and its by_tvg indexing was dead. Readers are the per-provider XMLTV guide indexes the Guide
    page already builds; a provider with no index yet simply has no guide evidence. The stations map does
    the same for tuner call signs: an HDHomeRun names its channels KTVU-HD, a game says FOX, and the
    Gracenote lineup index already knows KTVU is FOX's affiliate."""
    def find(config, games):
        from app.guide import airings, dvrguide, index as gindex, xmltv
        from . import airs
        readers, own = {}, None
        clean = guide.Logins(config)

        def main(game, when, explicit):
            if explicit or not game.get("_main_explicit"):
                game.update(main_start=when, _main_explicit=explicit)

        def broadcast(game, when, stop):
            # The guide may cover just the main event. Keep the schedule's earlier start.
            if game["start"] <= when < stop:
                game["guide_stop"] = stop

        def fill(game, program):
            # A card can share streams across its parts. Each part needs its own program details.
            title = program.title + " " + program.subtitle
            if match.NOT_LIVE.search(title):
                return
            if game.get("sport") == "Combat":
                parts = card_parts(game.get("title") or "")
                if card_parts(title) != parts or (parts and abs(program.start - game["start"]) > NEAR):
                    return
            elif common._CARD_PART.search(title) or re.search(r"\bbuy[ -]?in\b", title, re.I):
                return
            details = game["details"]
            if not details.get("image"):
                image = clean.link(xmltv._icon_url(program.image))
                if image:
                    details["image"] = image
            place = game.get("place", "")
            if not details.get("desc") or details["desc"] == events.event_description("", place):
                desc = clean.text(program.desc).strip()
                if desc and common._key(desc) not in (common._key(program.title), common._key(game.get("title"))):
                    details["desc"] = events.event_description(desc, place)

        try:
            try:
                own = airings._open(config, dvrguide.SOURCE)
                own_shows = airs.own_shows(config, own) if own else None
            except Exception:  # noqa: BLE001 - without it no station is ruled out or put first
                own_shows = None
                log.warning("sports matching: the Channels DVR guide index was not read")
            for p in (config or {}).get("providers") or []:
                if not p.get("enabled", True):
                    continue
                try:
                    readers[str(p["id"])] = gindex.Reader("xmltv-%s" % p["id"])
                except FileNotFoundError:
                    continue   # no index built for this provider yet: no guide evidence, expected
                except Exception:  # noqa: BLE001 - an unreadable index loses its evidence, but say so
                    log.warning("sports matching: guide index of provider %s not read", p["id"])
                    continue
            return match.find(config, games, guide=readers or None, stations=_stations_of(match, config),
                              on_program=fill, on_main=main, on_broadcast=broadcast, own_shows=own_shows)
        finally:
            if own is not None:
                own.close()
            for reader in readers.values():
                reader.close()
    return find


def _error(exc):
    from app.guide.index import error_text
    return error_text(exc)


# ---------------------------------------------------------------- refresh

def _match_fixture(game):
    """The schedule may reuse an event ID for another matchup or move the start of the same one."""
    return (game["league_key"], game["start"], game["timed"], game["title"],
            [(team["key"], team["name"]) for team in game["teams"]])


def _current_fixture(saved, aliases):
    """Resolve only the old keys the new build explicitly moved. It already follows alias chains."""
    league, start, timed, title, teams = saved
    return (aliases.get(("key", league, "league"), league), start, timed, title,
            [(aliases.get(("key", key, "team"), key), name) for key, name in teams])


def _load(con):
    raw = {(s, sc, d): (at, json.loads(data)) for s, sc, d, at, data in con.execute("SELECT * FROM raw")}
    fetched = {(s, sc, d): at for s, sc, d, at in con.execute("SELECT * FROM fetched")}
    meta = dict(con.execute("SELECT k, v FROM meta"))
    previous = {g["key"]: (_match_fixture(g), g["sources"], g["badge"])
                for g in _games(con, "g.key IN (SELECT game_key FROM sources WHERE data != '[]')")}
    return raw, fetched, meta, previous


def _card_times(con):
    """The last proven broadcast times, including main starts from older indexes."""
    row = con.execute("SELECT v FROM meta WHERE k = 'card_times'").fetchone()
    try:
        if row:
            saved = json.loads(row[0])
            return saved if isinstance(saved, dict) else {}
        row = con.execute("SELECT v FROM meta WHERE k = 'main_starts'").fetchone()
        old = json.loads(row[0]) if row else {}
    except (ValueError, TypeError):
        return {}
    if not isinstance(old, dict):
        return {}
    return {k: dict(start=v[0], title=v[1], main_start=v[2], _main_explicit=v[3]) for k, v in old.items()
            if isinstance(v, list) and len(v) == 4 and isinstance(v[3], bool)}


def _restore_card(game, times):
    """A reused event ID, reschedule, result or explicit stop invalidates earlier broadcast evidence."""
    saved = times.get(game["key"])
    if (not isinstance(saved, dict) or not _open_card(game) or saved.get("start") != game["start"]
            or saved.get("title") != game["title"] or saved.get("league_key", game["league_key"]) != game["league_key"]):
        return {}
    main = saved.get("main_start")
    if type(main) is int and game["start"] <= main <= game["start"] + CARD_HOURS * 3600 and whole_card(game):
        game["main_start"] = main
    stop = broadcast_stop(dict(game, guide_stop=saved.get("guide_stop")))
    if stop is not None and "league_key" in saved:
        game["guide_stop"] = stop
    return saved


def _event_feeds(refs):
    """The Guide identifies an event by its exact dated name as well as its stream."""
    for ref in refs if isinstance(refs, list) else []:
        if isinstance(ref, dict) and ref.get("evidence"):
            yield (str(ref.get("provider")), str(ref.get("stream_id")), str(ref.get("name")))


def _us_dazn(game, feeds):
    """The US schedule needs a US broadcast or a proven DAZN stream with no contrary region."""
    for cast in game["broadcasts"]:
        if _country(cast.get("country")) == "US" and common._key(cast["name"]) in ("dazn", "dazn us", "dazn ppv"):
            return True
    for feed in feeds:
        if not feed.get("evidence"):
            continue
        regions = {_country(feed.get("country"))}
        named = False
        for label in (feed.get("name") or "", feed.get("group") or ""):
            regions.add(_group_country(label) or _country(label))
            words = common._key(label).split()
            if "dazn" in words:
                named = True
                # A region can follow the package name too ("DAZN UK 31").
                i = words.index("dazn")
                regions.update(_country(w) for w in words[max(0, i - 1):i + 2])
        if named and regions <= {None, "US"}:
            return True
    return False


def _dazn_time(game, feeds, now, read):
    """Ask once per fixture during refresh only. DAZN can correct its own times, never a provider stop."""
    if not (read and -GUIDE_AHEAD < game["start"] - now <= GUIDE_AHEAD and whole_card(game)
            and _us_dazn(game, feeds)):
        return
    try:
        answer = read(game)
        if not answer:
            return
        main, stop = answer
        if type(main) is not int or not game["start"] <= main <= game["start"] + CARD_HOURS * 3600:
            return
        if stop is not None and broadcast_stop(dict(game, main_start=main, guide_stop=stop)) is None:
            return
        game.update(main_start=main, _main_explicit=True)
        return stop
    except Exception as exc:  # noqa: BLE001 - an unavailable schedule must never lose a match
        log.warning("DAZN broadcast time unavailable (%s)", type(exc).__name__)


def _save_card_time(game, feeds, now, dazn):
    """Use the guide first. Only DAZN's own saved times may be replaced by a DAZN recheck."""
    provider = "guide_stop" in game
    if not provider:
        game["guide_stop"] = _dazn_time(game, feeds, now, dazn) or game.get("_dazn_stop")
    if broadcast_stop(game) is None:
        game.pop("guide_stop", None)
    if "main_start" not in game and "guide_stop" not in game:
        return None
    saved = {k: game[k] for k in ("league_key", "start", "title", "main_start", "_main_explicit", "guide_stop")
             if k in game}
    if "guide_stop" in game:
        if not provider:
            saved["dazn"] = True
        # A provider can keep the dated name in its slot after a short airing ended.
        # Preserve only its identity so the Guide cannot fall back to the longer estimate.
        fallback = estimated_card_end(dict(game, guide_stop=None))
        if now < max(game["guide_stop"], fallback or 0):
            refs = _event_feeds(feeds or game.get("_previous_sources"))
            names = [key for key in refs if all("://" not in field for field in key)]
            saved["feeds"] = names or game.get("_previous_feeds") or []
    return saved


def _kept_keys(con):
    """The key aliases (source "key") of the last build: {(source, old key, kind): key}."""
    return {(s, sid, kind): key for s, sid, kind, key in con.execute("SELECT * FROM alias WHERE source = 'key'")}


def _closed(value):
    """Fixture keys the planner should not recover from an older channel assignment."""
    try:
        days = json.loads(value or "{}")
        return {k: d for k, d in days.items() if isinstance(d, str)} if isinstance(days, dict) else {}
    except ValueError:
        return {}


def _kept_rows(con):
    """The leagues and teams of the last build: {(kind, key): [(source, id as in the alias table)]}."""
    rows = {("league", key): [(r["source"], r["id"]) for r in json.loads(refs) if r.get("id")]
            for key, refs in con.execute("SELECT key, sources FROM league")}
    rows.update({("team", key): [(r["source"], "%s|%s" % (sport, r["id"])) for r in json.loads(refs) if r.get("id")]
                 for key, sport, refs in con.execute("SELECT key, sport, sources FROM team")})
    return rows


def refresh(config, now=None, sources=None, sleep=time.sleep, on_publish=None):
    """Read what is due from every source, then build the index again. sources: {"espn": day -> games,
    "justwatch": (country, day) -> games, "justwatch_countries": () -> [country], "sportsdb": (key, day) -> games,
    "sportsdb_tv": (key, day) -> {event id: [broadcast]}, "sportsdb_event": (key, event id) -> game,
    "sportsdb_search": (key, title, day) -> games, "dazn": game -> (main start, optional stop) or None,
    "match": (config, games) -> {game key: [source]},
    "badge": [source] -> str or None}; a missing function skips its part. Never raises. on_publish, when given,
    runs after the intermediate (cold-start) publish too, so game channels can be planned from the ESPN-only
    index instead of waiting for the whole build (Dec 2026 review)."""
    with _lock:
        try:
            _refresh(config, time.time() if now is None else now, _default_sources() if sources is None else sources,
                     sleep, on_publish)
        except Exception:  # noqa: BLE001 - the next hour tries again; the old index stays
            log.exception("sports index refresh failed")


def _refresh(config, now, fns, sleep, on_publish=None):
    raw, fetched, meta, previous, kept, rows = {}, {}, {}, {}, {}, {}
    times = {}
    if os.path.exists(path()):
        try:
            with sqlite3.connect(path()) as con:
                raw, fetched, meta, previous = _load(con)
                times = _card_times(con)
                kept, rows = _kept_keys(con), _kept_rows(con)
        except (sqlite3.Error, ValueError) as exc:   # a kept row that is no JSON too: it stopped every refresh
            log.warning("sports index not readable, built again (%s)", exc)
    from .sources import ZONE
    eastern, utc = _days(now, ZONE), _days(now, datetime.timezone.utc)
    from . import sources as told
    try:    # [[source, scope, day, reason]] of the reads that failed last time they were tried
        failed = {tuple(k[:3]): k[3] for k in json.loads(meta.get("failed") or "[]")}
    except (ValueError, TypeError, IndexError):
        failed = {}
    streak, stopped, answered, notes = {}, {}, {}, {}

    def read(source, scope, day, i, call, age=None):
        """Calls call() when (source, scope, day) is due. The answer, or None when not due or not answered."""
        at = fetched.get((source, scope, day))
        if at is not None and now - at < (age or (NEAR_AGE if i < NEAR_DAYS else FAR_AGE)):
            return None
        name = _name(source)
        optional = source == "thesportsdb-event"
        if optional and (name in stopped or told.busy(name)):
            return None  # no failed day for each optional lookup skipped during a pause
        if name in stopped:     # refused a moment ago: not asked, and still due at the next refresh
            failed[(source, scope, day)] = stopped[name]
            return None
        if told.busy(name):     # still cooling down from an earlier 429: not asked, and left alone this refresh
            stopped[name] = told.why.get(name) or "HTTP 429"
            failed[(source, scope, day)] = stopped[name]
            return None
        told.why.pop(name, None)
        if not optional:
            answered.setdefault(name, 0)
        try:
            answer = call()
        except Exception as exc:  # noqa: BLE001 - one source never stops the others
            answer, error = None, _error(exc)
        else:
            error = None if answer is not None else told.why.get(name) or ""
        sleep(PAUSE)
        if error is None:
            streak[name] = 0
            if not optional:
                answered[name] += 1
            failed.pop((source, scope, day), None)
            fetched[(source, scope, day)] = now
            if told.busy(name):     # answered in part, and said 429 too
                stopped[name] = told.why.get(name) or ""
                log.warning("%s left alone until the next refresh (%s)", name, stopped[name])
            return answer
        failed[(source, scope, day)] = error
        streak[name] = streak.get(name, 0) + 1
        if streak[name] >= GIVE_UP or told.busy(name):
            stopped[name] = error
            log.warning("%s left alone until the next refresh (%s)", name, error or "not answered")
        return None

    def keep(r, answer):
        gone = set()
        for g in answer if isinstance(answer, list) else ():
            key = "%s:%s" % (r.raw, g["id"])
            if g.get("gone"):
                gone.add(str(g["id"]))
            if g.get("gone") or (g.get("final") and g.get("sport") == "Combat"):
                closed[key] = r.day
            else:
                closed.pop(key, None)    # back on the schedule, possibly at a different time
        if gone:    # canceled or postponed: the copy an earlier read kept goes, even with no game left that day
            answer = [g for g in answer if not g.get("gone")]
            for k in [k for k in raw if k[0] == r.raw and k[2] == r.day]:
                rest = [g for g in raw[k][1] if str(g.get("id")) not in gone]
                if len(rest) != len(raw[k][1]):
                    raw[k] = (raw[k][0], rest)
        for scope, part in (r.split(answer) if r.split else {r.scope: answer}).items():
            if part:      # an empty answer never replaces good data
                key = (r.raw, scope, r.day)
                if r.raw in ("espn", "thesportsdb") and key in raw:
                    part = _keep_details(part, raw[key][1])
                raw[key] = (now, part)

    first = min(eastern[0], utc[0])
    # and yesterday's answers: a game that started late yesterday can still be on (_build drops those that are over)
    since = min(_days(now - 86400, ZONE)[0], _days(now - 86400, datetime.timezone.utc)[0])
    closed = {key: day for key, day in _closed(meta.get("closed")).items() if day >= since}
    raw = {k: v for k, v in raw.items() if k[2] >= since}
    fetched = {k: v for k, v in fetched.items() if
               (now - v < events.SPORTSDB_RECHECK if k[0] == "thesportsdb-event" else k[2] >= first)}
    cold = "refreshed_at" not in meta

    def publish(last):
        try:
            known = fns["espn_leagues"]() if "espn_leagues" in fns else None
        except Exception:  # noqa: BLE001 - the leagues with games are listed all the same
            log.exception("ESPN league list not read for the index")
            known = None
        try:
            filed = json.loads(meta.get("filed") or "{}")
        except ValueError:
            filed = {}
        built = _build(raw, now, kept, known or (), filed, rows)
        meta["filed"] = json.dumps(built["filed"], sort_keys=True)
        # Only the same fixture can inherit evidence when the matcher fails or a provider rotates a slot.
        matched = {}
        for g in built["games"]:
            saved = previous.get(g["key"])
            if saved and _current_fixture(saved[0], built["aliases"]) == _match_fixture(g):
                matched[g["key"]] = saved[1:]
                g["_previous_sources"] = saved[1]
            old = _restore_card(g, times)
            if "main_start" in g:
                g["_main_explicit"] = old.get("_main_explicit") is True
            if "guide_stop" in g:
                g["_previous_feeds"] = old.get("feeds")
                if old.get("dazn") is True:
                    g["_dazn_stop"] = g.pop("guide_stop")
        if last and "match" in fns:
            try:
                found = fns["match"](config, built["games"]) or {}
                badge = fns.get("badge") or (lambda s: None)
                matched = {k: (v, badge(v)) for k, v in found.items()}
            except Exception:  # noqa: BLE001 - the games stay listed with their previous sources
                log.exception("sports stream matching failed")
        # Keep even an expired stop while its fixture is in raw. Losing it on the next refresh
        # would bring back a short card until its estimated end, or restore an older saved channel.
        clocks, active = {}, []
        # A result can remove the game before the Guide's estimate runs out. Keep the
        # confirmed end for its exact feeds, without putting the game back on the schedule.
        for g in built.pop("finished_cards"):
            card = dict(g, final=False, stop=None)
            saved = _restore_card(card, times)
            stop = card.pop("guide_stop", None)
            if (saved.get("feeds") and stop is not None and g.get("stop") in (None, stop)
                    and stop <= now < (estimated_card_end(card) or 0)):
                clocks[g["key"]] = saved
        for g in built["games"]:
            open_card = _open_card(g)
            if open_card:
                feeds = matched.get(g["key"], ([], None))[0]
                clock = _save_card_time(g, feeds, now, fns.get("dazn") if last else None)
                if clock:
                    clocks[g["key"]] = clock
            if open_card or (g["sport"] == "Combat" and g.get("stop") and not g.get("final")):
                if now >= end(g):
                    closed[g["key"]] = first
                    continue
                closed.pop(g["key"], None)
            active.append(g)
        built["games"] = active
        meta["closed"] = json.dumps(closed)
        meta.pop("main_starts", None)
        meta["card_times"] = json.dumps(clocks)
        keys = {g["key"] for g in built["games"]}
        matched = {k: v for k, v in matched.items() if k in keys}
        if last:
            try:
                cached = {scope for source, scope, _ in fetched if source == "thesportsdb-event"}
                withdrawn = event_info.fill(config, built["games"], matched, now, meta, fns, read,
                                            built["fixtures"], cached)
                if withdrawn:
                    # A sparse day would inherit the old draw again, even without another lookup.
                    removed = {_fixture_key(g) for g in withdrawn}
                    for key, (at, games) in raw.items():
                        if key[0] == "thesportsdb":
                            raw[key] = (at, [dict(g, desc="") if _fixture_key(g) in removed else g for g in games])
            except Exception as exc:  # noqa: BLE001 - an optional lookup must never lose the schedule
                log.warning("Sports event details skipped (%s)", type(exc).__name__)
        mine = {k: v for k, v in failed.items() if k[0] != "thesportsdb-event" and k[2] >= first}
        meta["failed"] = json.dumps([list(k) + [v] for k, v in sorted(mine.items())])
        for name in SOURCES:
            if name in answered or last or "source:" + name not in meta:
                meta["source:" + name] = _status(name, mine, answered.get(name, 1)) if name in answered or last \
                    else "not read yet"
        for name, note in notes.items():
            meta["source:" + name] = note
        for source in plugins.SOURCES:
            if not source.enabled(config):
                meta["source:" + source.NAME] = "off"
        meta["refreshed_at"] = str(int(now))
        del built["fixtures"]
        _write(raw, fetched, meta, matched, built)

    class Context:
        def __init__(self):
            self.now = now

        @staticmethod
        def fetched(source, scope, day):
            return fetched.get((source, scope, day), 0)

        @staticmethod
        def failed(source, scope, day):
            """Whether the last read of this failed (kept across refreshes in meta "failed")."""
            return (source, scope, day) in failed

        @staticmethod
        def stopped(name):
            return name in stopped

        @staticmethod
        def note(name, status):
            notes[name] = status

    ctx, days = Context(), {"eastern": eastern, "utc": utc}
    for source in plugins.SOURCES:
        if not source.enabled(config):
            continue
        try:
            for r in source.reads(config, fns, days, ctx):
                keep(r, read(r.raw, r.scope, r.day, r.i, r.call, r.age))
        except Exception as exc:  # noqa: BLE001 - one source never stops the others
            log.warning("%s not read (%s)", source.NAME, _error(exc))
            notes[source.NAME] = _error(exc)
        if source.FIRST and cold and answered.get(source.NAME):   # a first build is usable once these are in
            publish(False)
            if on_publish is not None:
                try:
                    on_publish()
                except Exception:  # noqa: BLE001 - a planning hook must never stop the refresh
                    log.exception("sports publish hook failed")
    publish(True)


def _name(source):
    return "thesportsdb" if source.startswith("thesportsdb") else source


def _status(name, failed, answered):
    """A source's status from the reads that failed last time: "ok" while fewer than half its days are missing
    and it answered something (answered: how many reads of this refresh it answered)."""
    mine = {k: v for k, v in failed.items() if _name(k[0]) == name}
    days = len({k[2] for k in mine})
    if not days:
        return "ok"
    why = next((v for _, v in sorted(mine.items(), key=lambda kv: kv[0][2], reverse=True) if v), "")
    text = "not answered" if days * 2 >= DAYS or not answered else "ok, %d day%s not answered" % (days, "" if days == 1 else "s")
    return text + (" (%s)" % why if why else "")


def _merged_raw(raw):
    """Every source game once (the newest answer wins), and TheSportsDB's TV listings by event id."""
    games, tv = {}, {}
    for (source, _, _), (at, data) in sorted(raw.items(), key=lambda kv: kv[1][0]):
        if source == "thesportsdb-tv":
            tv.update(data)
            continue
        for g in data:
            old = games.get((g["source"], str(g["id"])))
            if old:     # one event in several answers (JustWatch countries): keep every country's broadcasts
                g = dict(g, broadcasts=(g.get("broadcasts") or []) + [
                    b for b in old.get("broadcasts") or [] if b not in (g.get("broadcasts") or [])])
            games[(g["source"], str(g["id"]))] = g
    return list(games.values()), tv


def _fixture_key(g):
    return (g["id"], g.get("league_id"), g["start"], g.get("title"),
            tuple((t.get("id"), t.get("name")) for t in g.get("teams") or ()))


def _keep_details(games, previous):
    """Fill a partial answer from the same fixture on the previous refresh. Never carry over
    status, records, TV listings, or details from a rescheduled game or changed matchup."""
    known = {_fixture_key(g): g for g in previous}
    # A TrillerTV recheck may miss a US card. Only restore a confirmed time for the same
    # show on the original local date, and always take a new time when given.
    confirmed = {_fixture_key(dict(g, start=g["date_only_start"])): g for g in previous if "date_only_start" in g}
    out = []
    for g in games:
        if g.get("timed") is False:
            card = confirmed.get(_fixture_key(g))
            if card and all(g.get(k) == card.get(k) for k in ("sport", "country", "league")):
                g = dict(g, date_only_start=g["start"], start=card["start"], timed=True)
        old = known.get(_fixture_key(g))
        missing = {k: old[k] for k in ("desc", "place", "image") if old and old.get(k) and not g.get(k)}
        if g.get("desc_withdrawn"):
            missing.pop("desc", None)
        out.append(dict(g, **missing) if missing else g)
    return out


def _league_key(sport, country, name):
    return "%s/%s/%s" % (_slug(sport), _slug(country) or "intl", _slug(name) or "other")


def _build(raw, now, kept=None, known=(), filed=None, before=None):
    """known: ESPN's league list (sources.espn_leagues), each league filed as a league with no games when no game
    files it, under the key its first game will have, so a league in its off-season (the WNBA in December) can be
    found, pinned and followed now. filed: the last build's "filed" ({TheSportsDB league id: the country ESPN files
    it in}, _sportsdb_countries). before: the last build's leagues and teams (_kept_rows), so a key that stopped
    being one leads to the key its sources' league or team has now."""
    source_games, tv = _merged_raw(raw)
    # ESPN's golf endDate is the last day's 00:00 Eastern (Nov 15 05:00Z for a final round at 03:00Z): to its end
    source_games = [dict(g, stop=g["stop"] + 86400) if g["source"] == "espn" and g.get("sport") == "Golf"
                    and g.get("stop") else g for g in source_games]

    def last(g):
        if g.get("timed") is False:
            return g["start"] + UNTIMED_KEEP
        return g.get("stop") or max(g["start"] + KEEP_BEFORE, end(dict(g, league={"name": g.get("league")})))
    # a league's country is counted over every game kept (since yesterday), the ones over too: a league with one or
    # two games left would otherwise take the venue of those
    # an ESPN league's country comes from its slug here too, so answers kept from before the table are filed right
    everything = [_espn_country(g) if g["source"] == "espn" else g for g in source_games if g.get("sport")]
    # Another schedule may start up to NEAR later and include overtime or a full card.
    # An open card needs guide matching before pruning. Keep stops and results through grouping
    # so another schedule's open copy can never bring a finished card back.
    source_games = [g for g in everything if _open_card(g) or last(g) >= now
                    or (g["sport"] == "Combat" and (g.get("final") or g.get("stop")))
                    or (g.get("final") and len(g.get("teams") or []) == 2 and last(dict(g, final=False)) + NEAR >= now)]
    # TheSportsDB names where a game is played: its league takes one country (_sportsdb_countries)
    filed, espn_filed = _sportsdb_countries(everything, filed)
    source_games = [dict(g, country=filed[g["league_id"]], kind=g.get("kind") if filed[g["league_id"]]
                         else "international") if g["source"] == "thesportsdb" and g.get("country")
                    and g.get("league_id") in filed else g for g in source_games]
    # and a teamless event (a golf round, a race, a card) is its series', never its venue's: below, the series' name
    # or another source's league of that name may give a country, else it is International
    source_games = [dict(g, country="") if g["source"] == "thesportsdb" and not g.get("teams") else g
                    for g in source_games]
    # JustWatch names no country: a national league takes the one another source gives the same league name
    countries = {(g["sport"], common._key(g.get("league"))): g["country"] for g in source_games if g.get("country")}
    # and a league no source gives a country takes the one its name says (taxonomy): a cricket league by the table,
    # which wins even over a name that reads as international, any other by the country its name starts with
    def named(g):
        key = common._key(g.get("league"))
        cricket = taxonomy.cricket_country(key) if g["sport"] == "Cricket" else ""
        if cricket:
            return dict(g, country=cricket, kind=taxonomy.league_kind(g.get("league"), True), unfiled=True)
        if g.get("kind") == "international":
            return g
        country = (countries.get((g["sport"], key)) or taxonomy.NAMED_COUNTRY.get(key)
                   or taxonomy.leading_country(key))
        return dict(g, country=country, unfiled=bool(country))
    source_games = [g if g.get("country") else named(g) for g in source_games]
    rank = {s: i for i, s in enumerate(SOURCES)}
    # national games first, so a club has its country before it plays abroad
    source_games.sort(key=lambda g: (not g.get("country"), rank.get(g["source"], 9), g["start"], str(g["id"])))
    leagues, teams, aliases, buckets_of, groups, buckets, moved = {}, {}, {}, {}, [], {}, {}
    moved_teams = {}

    def league_of(g):
        sport, country = g["sport"], g.get("country") or ""
        name = g.get("league") or sport
        key = _league_key(sport, country, name)
        lg = leagues.setdefault(key, {"key": key, "sport": sport, "country": country, "name": name,
                                      "kind": g.get("kind") or "league", "logo": "", "sources": []})
        lg["logo"] = lg["logo"] or g.get("league_logo") or ""
        ref = {"source": g["source"], "id": str(g.get("league_id") or "")}
        if ref not in lg["sources"]:
            lg["sources"].append(ref)
        if ref["id"]:
            aliases[(g["source"], ref["id"], "league")] = key
        if g.get("unfiled"):    # its country was found here: a follow saved before that has the key without it
            moved["%s/intl/%s" % (_slug(sport), _slug(name) or "other")] = key
        return key

    def team_of(g, t):
        sport, country = g["sport"], g.get("country") or ""
        name = team_name(t["name"], g.get("league"))
        # source team ids are per sport and, for US sports, per league: the id must also name the team
        sid = "%s|%s" % (sport, t["id"]) if t.get("id") else ""
        found = aliases.get((g["source"], sid, "team")) if sid else None
        if found and (not common._same_team(_base(name), _base(teams[found]["name"]), 1)
                      or squad(name) != squad(teams[found]["name"])):
            found = None
        if not found:
            near = {id(x): x for k in _bucket_keys(_base(name)) for x in buckets_of.get((sport, k), ())}
            cands = [x for x in near.values() if (not country or x["country"] == country)
                     and squad(x["name"]) == squad(name)]
            hits = [x for x in cands if common._same_team(_base(name), _base(x["name"]), 0)] or [
                x for x in cands if common._same_team(_base(name), _base(x["name"]), 1)]
            if not hits and country:    # looser, so only within one country
                hits = [x for x in cands if x["country"] == country and _close(_base(name), _base(x["name"]))]
            if len(hits) == 1:      # "Kansas" is never Kansas State, Barcelona SC never one of two Barcelonas
                found = hits[0]["key"]
        if not found:
            base = "%s/%s/%s" % (_slug(sport), _slug(country) or "intl", _slug(name) or "team")
            found, n = base, 2
            while found in teams:
                found, n = "%s-%d" % (base, n), n + 1
            teams[found] = {"key": found, "sport": sport, "country": country, "name": name, "logo": "",
                            "sources": []}
            for k in _bucket_keys(_base(name)):
                buckets_of.setdefault((sport, k), []).append(teams[found])
        team = teams[found]
        team["logo"] = team["logo"] or t.get("logo") or ""
        ref = {"source": g["source"], "id": str(t.get("id") or "")}
        if sid and ref not in team["sources"]:
            team["sources"].append(ref)
        if sid:
            aliases[(g["source"], sid, "team")] = found
        if not country and team["country"]:     # a club met abroad: the key it had while only its cup was listed
            moved_teams["%s/intl/%s" % (_slug(sport), _slug(name) or "team")] = found
        return found

    for g in source_games:
        lkey = league_of(g)
        tkeys = [team_of(g, t) for t in g.get("teams") or [] if t.get("name")]
        bucket = (g["sport"], frozenset(tkeys)) if len(set(tkeys)) == 2 else (g["sport"], common._key(g["title"]))
        group = next((x for x in buckets.get(bucket, []) if abs(x["start"] - g["start"]) <= NEAR), None)
        kind = session(g) if len(set(tkeys)) != 2 else None
        if kind:    # a motorsport session under another source's title (see the module note)
            number = SESSION_NUMBER.search(common._key(g["title"]))
            heat = ("session", g["sport"], kind, number.group(1) if number else "")
            group = group or next((x for x in buckets.get(heat, []) if abs(x["start"] - g["start"]) <= NEAR
                                   and all(m[0]["source"] != g["source"] for m in x["members"])
                                   and _series(g.get("league"), x["members"][0][0].get("league"))), None)
        if group is None:
            group = {"start": g["start"], "members": [], "heat": heat if kind else None}
            groups.append(group)
        for k in (bucket, heat) if kind else (bucket,):     # found under its title or its session by the next source
            if group not in buckets.setdefault(k, []):
                buckets[k].append(group)
        group["members"].append((g, lkey, tkeys))

    finished_cards = []

    def current(group):
        # A finished card will never need the longer window reserved for finding its main broadcast.
        if not any(g.get("final") for g, _, _ in group["members"]):
            return True
        for g, league, _ in group["members"]:
            if g["sport"] == "Combat":
                finished_cards.append(dict(g, key="%s:%s" % (g["source"], g["id"]), league_key=league))
        return any((end(g) if whole_card(g) else last(g)) >= now for g, _, _ in group["members"])
    groups = [group for group in groups if current(group)]
    _join_numbers(groups)
    _join_untimed(groups)
    _join_rounds(groups)

    # One competition under each source's own name (ESPN "NCAA - Football", JustWatch "NCAA Division I, FBS Post
    # Season", TheSportsDB "NCAA Division 1 Football"): a league is the better source's league when two thirds of
    # the games it shares with better sources are that league's. Men's and women's share no game (team_of).
    def best(key):
        return min(rank.get(r["source"], 9) for r in leagues[key]["sources"])

    votes = {}
    for group in groups:
        group["members"].sort(key=lambda m: rank.get(m[0]["source"], 9))
        top = group["members"][0][1]
        for other in {m[1] for m in group["members"][1:]} - {top}:
            if best(other) > best(top):
                votes.setdefault(other, {})[top] = votes.get(other, {}).get(top, 0) + 1
    same = {}
    for other, found in votes.items():
        top = max(found, key=lambda k: (found[k], k))
        if found[top] * 3 >= sum(found.values()) * 2:
            same[other] = top

    def merged(key):
        while key in same:      # ends: each step is a better source's league
            key = same[key]
        return key

    for other in same:
        gone = leagues.pop(other)
        top = leagues[merged(other)]
        top["logo"] = top["logo"] or gone["logo"]
        top["sources"] += [r for r in gone["sources"] if r not in top["sources"]]
    aliases.update({k: merged(v) for k, v in aliases.items() if k[2] == "league"})
    # every key that is no longer a league, with the league it is now (see the module note)
    aliases.update({("key", old, "league"): merged(new)
                    for old, new in list(moved.items()) + [(k, k) for k in same] if old not in leagues})
    aliases.update({("key", old, "team"): new for old, new in moved_teams.items() if old not in teams})
    for lg in known or ():      # as _espn_game and named() file a game of it
        sport = taxonomy.sport_of("espn", lg.get("sport"))
        g = {"source": "espn", "sport": sport, "league": lg.get("name") or "", "kind": lg.get("kind") or "league",
             "country": "" if lg.get("kind") == "international" else lg.get("country") or ""}
        g = g if g["country"] or not sport else named(g)
        key = _league_key(sport or "", g.get("country") or "", g["league"] or sport or "")
        if sport and g["league"] and key not in leagues and ("key", key, "league") not in aliases:
            leagues[key] = {"key": key, "sport": sport, "country": g.get("country") or "", "name": g["league"],
                            "kind": g.get("kind") or "league", "logo": "",
                            "sources": [{"source": "espn", "id": "%s/%s" % (lg.get("sport"), lg.get("slug") or "")}]}

    games = []
    for group in groups:
        members = group["members"]
        g, lkey, tkeys = members[0][0], merged(members[0][1]), members[0][2]
        key = "%s:%s" % (g["source"], g["id"])
        casts, details = [], {}
        for m, _, _ in members:
            # A game keyed by ESPN can still have TheSportsDB's write-up and artwork.
            for field in ("desc", "preview", "place", "image"):
                if m.get(field):
                    details.setdefault(field, m[field])
            extra = tv.get(str(m["id"]), []) if m["source"] == "thesportsdb" else []
            for b in (m.get("broadcasts") or []) + extra:
                row = {"country": b.get("country") or "", "name": b.get("name") or "", "kind": b.get("kind") or "tv",
                       "source": m["source"]}
                if row["name"] and not any((r["country"], r["name"], r["kind"]) == (row["country"], row["name"],
                                                                                   row["kind"]) for r in casts):
                    casts.append(row)
            aliases[(m["source"], str(m["id"]), "game")] = key
        stop = next((m["stop"] for m, _, _ in members if m.get("stop")), None)
        desc = events.event_description(details.get("desc") or details.get("preview", ""), details.get("place", ""))
        games.append({"key": key, "sport": g["sport"], "league_key": lkey, "place": details.get("place", ""),
                      "details": {"desc": desc, "image": details.get("image") or event_info.matchup_image(g)},
                      "league": {"key": lkey, "name": leagues[lkey]["name"]},
                      # the first source with a real time gives the start; an untimed game keeps its date's noon
                      "start": g["start"] if _clock(group) is None else _clock(group),
                      "timed": _clock(group) is not None, "stop": stop, "title": g.get("title") or "",
                      "final": any(m.get("final") for m, _, _ in members),
                      "teams": [{"key": k, "name": teams[k]["name"], "logo": teams[k]["logo"]} for k in tkeys],
                      "broadcasts": casts,
                      "sources_of": [{"source": m["source"], "id": str(m["id"])} for m, _, _ in members]})
    games.sort(key=lambda x: (x["start"], x["key"]))
    # a league or team of the last build that is none now, whatever moved it (a country found or changed, a
    # merge), leads to the one key its source ids are filed under now
    for (kind, old), refs in (before or {}).items():
        now_at = {aliases.get((s, sid, kind)) for s, sid in refs} - {None}
        if old not in (leagues if kind == "league" else teams) and len(now_at) == 1:
            aliases.setdefault(("key", old, kind), now_at.pop())
    # a key that led to a league or team in the last build still does once the games that proved it are gone, as
    # long as it is no league or team itself, even in an off-season of what it leads to
    for k, new in (kept or {}).items():
        aliases.setdefault(k, new)
    # and to the end of a chain (A became B, B became C: A leads to C), so canonical() is one lookup; a loop is
    # dropped
    keyed = {k: v for k, v in aliases.items() if k[0] == "key"}
    for k, new in keyed.items():
        live, seen = leagues if k[2] == "league" else teams, {k[1]}
        while new not in live and ("key", new, k[2]) in keyed and new not in seen:
            seen.add(new)
            new = keyed[("key", new, k[2])]
        if k[1] in live or new in seen:
            del aliases[k]
        else:
            aliases[k] = new
    # Keep the original fixture for ID lookups even when another schedule supplied the display time and names.
    fixtures = {str(g["id"]): g for g in source_games if g["source"] == "thesportsdb"}
    return {"leagues": leagues, "teams": teams, "aliases": aliases, "games": games, "filed": espn_filed,
            "fixtures": fixtures, "finished_cards": finished_cards}


_SURROGATES = re.compile("[\ud800-\udfff]")


def _strip_surr(value):
    """Provider JSON can carry lone surrogates (\\ud800 escapes) in names: sqlite's UTF-8
    encode rejects them, failing every refresh. Strip them before storing (keys and values)."""
    if isinstance(value, str):
        return _SURROGATES.sub("", value)
    if isinstance(value, dict):
        return {_strip_surr(k): _strip_surr(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(_strip_surr(v) for v in value)
    if isinstance(value, list):
        return [_strip_surr(v) for v in value]
    return value


def _write(raw, fetched, meta, matched, built):
    raw, fetched, meta, matched, built = (_strip_surr(raw), _strip_surr(fetched), _strip_surr(meta),
                                          _strip_surr(matched), _strip_surr(built))
    folder = guide.cache_dir()
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-sports-", suffix=".db")
    os.close(fd)
    try:
        con = sqlite3.connect(tmp)
        con.executescript(_SCHEMA)
        con.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
        con.executemany("INSERT INTO raw VALUES (?, ?, ?, ?, ?)",
                        [(s, sc, d, at, json.dumps(data)) for (s, sc, d), (at, data) in raw.items()])
        con.executemany("INSERT INTO fetched VALUES (?, ?, ?, ?)", [k + (at,) for k, at in fetched.items()])
        con.executemany("INSERT INTO league VALUES (?, ?, ?, ?, ?, ?, ?)", [
            (x["key"], x["sport"], x["country"], x["name"], x["kind"], x["logo"], json.dumps(x["sources"]))
            for x in built["leagues"].values()])
        con.executemany("INSERT INTO team VALUES (?, ?, ?, ?, ?, ?)", [
            (x["key"], x["sport"], x["country"], x["name"], x["logo"], json.dumps(x["sources"]))
            for x in built["teams"].values()])
        con.executemany("INSERT INTO alias VALUES (?, ?, ?, ?)", [k + (v,) for k, v in built["aliases"].items()])
        for g in built["games"]:
            details = g.get("details") or {}
            con.execute("INSERT INTO game VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (g["key"], g["league_key"], g["start"], g["stop"], g["title"], json.dumps(g["sources_of"]),
                         int(g["timed"]), int(g["final"]), details.get("desc", ""), details.get("image", "")))
            con.executemany("INSERT INTO game_team VALUES (?, ?, ?)",
                            [(g["key"], t["key"], i) for i, t in enumerate(g["teams"])])
            con.executemany("INSERT INTO broadcast VALUES (?, ?, ?, ?, ?)",
                            [(g["key"], b["country"], b["name"], b["kind"], b["source"]) for b in g["broadcasts"]])
        con.executemany("INSERT INTO sources VALUES (?, ?, ?)",
                        [(k, json.dumps(v), badge) for k, (v, badge) in matched.items()])
        con.commit()
        con.close()
        os.replace(tmp, path())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- queries

def _open():
    if not os.path.exists(path()):
        return None
    return sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path()), uri=True)


def _has_details(con):
    return {"description", "image"} <= {c[1] for c in con.execute("PRAGMA table_info(game)")}


def event_details():
    """Proven matches for the Guide's dated event rows, read once per rebuild. A reused slot must still
    have the same name, including its time. Two games claiming the same row leave it alone. The sport
    lets the Guide recognize a fight even when the provider names only the fighters. A whole card's
    (estimated end, main start known) is separate from both the match window and a proven broadcast stop."""
    def read(con):
        found = {}
        if not _has_details(con):
            return found
        times = _card_times(con)
        live = set()

        def add(key, start, sport, desc, image, card, guide_stop):
            latest = start + (CARD_HOURS * 3600 if sport == "Combat" else NEAR)
            found[key] = None if key in found else (start - NEAR, latest, desc, image, sport, card, guide_stop)

        for game_key, league, start, sport, desc, image, data, title, stop, final, has_teams in con.execute(
                "SELECT g.key, g.league_key, g.start, l.sport, g.description, g.image, s.data, g.title, g.stop, g.final, "
                "CASE WHEN l.sport = 'Combat' THEN EXISTS (SELECT 1 FROM game_team t WHERE t.game_key = g.key) END "
                "FROM game g "
                "JOIN league l ON l.key = g.league_key JOIN sources s ON s.game_key = g.key "
                "WHERE g.timed AND s.data != '[]'"):
            try:
                refs = json.loads(data)
            except (ValueError, TypeError):
                continue
            card = guide_stop = None
            if sport == "Combat" and not has_teams:
                game = dict(key=game_key, league_key=league, sport=sport, title=title or "", start=start,
                            stop=stop, final=final)
                _restore_card(game, times)
                guide_stop = game.pop("guide_stop", None)
                if whole_card(game):
                    estimate = estimated_card_end(game)
                    if estimate is not None:
                        card = (estimate, "main_start" in game)
            saved = times.get(game_key) if final else None
            for key in _event_feeds(refs):
                if not isinstance(saved, dict) or not isinstance(saved.get("feeds"), list):
                    live.add(game_key)
                elif list(key) in saved["feeds"]:
                    continue  # a final row still in the schedule gets its confirmed stop below
                add(key, start, sport, desc, image, card, guide_stop)
        for game_key, saved in times.items():
            if game_key in live or not isinstance(saved, dict) or not isinstance(saved.get("feeds"), list):
                continue
            start = saved.get("start")
            if type(start) is not int or not isinstance(saved.get("title"), str):
                continue
            game = dict(key=game_key, league_key=saved.get("league_key"), start=start, sport="Combat", title=saved["title"])
            _restore_card(game, times)
            guide_stop = game.pop("guide_stop", None)
            if guide_stop is None:
                continue
            card = (estimated_card_end(game), "main_start" in game) if whole_card(game) else None
            for feed in saved["feeds"]:
                if isinstance(feed, list) and len(feed) == 3 and all(isinstance(v, str) for v in feed):
                    add(tuple(feed), start, "Combat", "", "", card, guide_stop)
        return found
    return _read(read, {})


def _games(con, where="1", args=()):
    # Until the first background refresh, the previous index still serves the schedule.
    details = "g.description, g.image" if _has_details(con) else "'', ''"
    rows = con.execute("SELECT g.key, g.league_key, l.name, l.logo, l.sport, g.start, g.stop, g.title, "
                       f"g.timed, g.final, {details} FROM game g "
                       "JOIN league l ON l.key = g.league_key WHERE %s ORDER BY g.start, g.key" % where, args).fetchall()
    sub = "SELECT g.key FROM game g WHERE %s" % where
    teams, casts, found = {}, {}, {}
    for gk, tk, name, logo in con.execute(
            "SELECT gt.game_key, t.key, t.name, t.logo FROM game_team gt JOIN team t ON t.key = gt.team_key "
            "WHERE gt.game_key IN (%s) ORDER BY gt.game_key, gt.side" % sub, args):
        teams.setdefault(gk, []).append({"key": tk, "name": name, "logo": logo})
    for gk, country, name, kind, source in con.execute(
            "SELECT game_key, country, name, kind, source FROM broadcast WHERE game_key IN (%s) ORDER BY rowid" % sub,
            args):
        casts.setdefault(gk, []).append({"country": country, "name": name, "kind": kind, "source": source})
    for gk, data, badge in con.execute("SELECT * FROM sources WHERE game_key IN (%s)" % sub, args):
        found[gk] = (json.loads(data), badge)
    times = _card_times(con)
    games = [{"key": k, "league_key": lk, "league": {"key": lk, "name": ln, **({"logo": logo} if logo else {})},
              "sport": sport, "start": start,
              "stop": stop, "timed": bool(timed), "final": bool(final), "title": title, "teams": teams.get(k, []),
              "broadcasts": casts.get(k, []), "sources": found.get(k, ([], None))[0],
              "badge": found.get(k, ([], None))[1], "details": {"desc": desc, "image": image}}
             for k, lk, ln, logo, sport, start, stop, title, timed, final, desc, image in rows]
    for game in games:
        _restore_card(game, times)
    return games


def _read(fn, default=None):
    con = None
    try:
        con = _open()
        if con is None:
            return default
        return fn(con)
    except sqlite3.Error as exc:
        log.warning("sports index not readable (%s)", exc)
        return default
    finally:
        if con is not None:
            con.close()


def status():
    """{"state": "ready" or "building", "refreshed_at": int or None, "sources": {source: "ok", "off" or error}}."""
    meta = _read(lambda con: dict(con.execute("SELECT k, v FROM meta")), {})
    return {"state": "ready" if meta else "building",
            "refreshed_at": int(meta["refreshed_at"]) if meta.get("refreshed_at") else None,
            "sources": {s: meta.get("source:" + s, "ok") for s in SOURCES}}


def tree():
    """[{"sport", "games", "countries": [{"country", "games", "leagues": [{"key", "name", "kind", "logo", "games"}]}]}]:
    sports in taxonomy.SPORTS order, "International" first, then countries and leagues by name. Leagues without
    games are left out."""
    rows = _read(lambda con: con.execute(
        "SELECT l.sport, l.country, l.key, l.name, l.kind, l.logo, COUNT(*) FROM league l "
        "JOIN game g ON g.league_key = l.key GROUP BY l.key").fetchall(), [])
    sports = {}
    for sport, country, key, name, kind, logo, n in rows:
        c = sports.setdefault(sport, {}).setdefault(country or "International", [])
        c.append({"key": key, "name": name, "kind": kind, "logo": logo, "games": n})
    order = {s: i for i, s in enumerate(taxonomy.SPORTS)}
    out = []
    for sport in sorted(sports, key=lambda s: (order.get(s, len(order)), s)):
        countries = [{"country": c, "games": sum(x["games"] for x in ls),
                      "leagues": sorted(ls, key=lambda x: x["name"].lower())}
                     for c, ls in sorted(sports[sport].items(), key=lambda kv: (kv[0] != "International", kv[0]))]
        out.append({"sport": sport, "games": sum(c["games"] for c in countries), "countries": countries})
    return out


def league(key):
    """{"league": {key, name, sport, country, kind, logo}, "teams": [{key, name, logo, games}], "games": [game]},
    or None for an unknown key."""
    def q(con):
        row = con.execute("SELECT key, name, sport, country, kind, logo FROM league WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        teams = [{"key": k, "name": n, "logo": lg, "games": c} for k, n, lg, c in con.execute(
            "SELECT t.key, t.name, t.logo, COUNT(*) FROM game_team gt JOIN team t ON t.key = gt.team_key "
            "JOIN game g ON g.key = gt.game_key WHERE g.league_key = ? GROUP BY t.key ORDER BY t.name", (key,))]
        return {"league": dict(zip(("key", "name", "sport", "country", "kind", "logo"), row)), "teams": teams,
                "games": _games(con, "g.league_key = ?", (key,))}
    return _read(q)


def team(key):
    """{"team": {key, name, sport, country, logo}, "games": [game]} with the games of every competition, or None."""
    def q(con):
        row = con.execute("SELECT key, name, sport, country, logo FROM team WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        return {"team": dict(zip(("key", "name", "sport", "country", "logo"), row)),
                "games": _games(con, "g.key IN (SELECT game_key FROM game_team WHERE team_key = ?)", (key,))}
    return _read(q)


def games(start, stop, league=None, team=None):
    """The games running between start and stop (unix seconds), of one league or team when given, by start."""
    where, args = "g.start < ? AND COALESCE(g.stop, g.start) >= ?", [stop, start]
    if league:
        where, args = where + " AND g.league_key = ?", args + [league]
    if team:
        where, args = where + " AND g.key IN (SELECT game_key FROM game_team WHERE team_key = ?)", args + [team]
    return _read(lambda con: _games(con, where, tuple(args)), [])


def followed(leagues, teams, games=()):
    """Every game of these league keys, of these team keys (in any competition) and with these game keys, by
    start."""
    leagues, teams, games = list(leagues), list(teams), list(games)
    if not leagues and not teams and not games:
        return []
    where = ("g.league_key IN (%s) OR g.key IN (SELECT game_key FROM game_team WHERE team_key IN (%s)) "
             "OR g.key IN (%s)") % (",".join("?" * len(leagues)) or "NULL", ",".join("?" * len(teams)) or "NULL",
                                    ",".join("?" * len(games)) or "NULL")
    return _read(lambda con: _games(con, where, tuple(leagues + teams + games)), [])


def starting(start, stop, *sports):
    """The games of the selected sports starting in [start, stop), by start."""
    marks = ",".join("?" * len(sports))
    return _read(lambda con: _games(con, "g.start >= ? AND g.start < ? AND g.league_key IN "
                                         f"(SELECT key FROM league WHERE sport IN ({marks}))", (start, stop, *sports)), [])


def starts():
    """[(sport, start)] of every game."""
    return _read(lambda con: con.execute(
        "SELECT l.sport, g.start FROM game g JOIN league l ON l.key = g.league_key").fetchall(), [])


def listing():
    """[(sport, league country, league key, start, [team keys])] of every game, for the page's filter and counts."""
    return [(sport, country, lk, start, tk.split("\t") if tk else []) for sport, country, lk, start, tk in _read(
        lambda con: con.execute(
            "SELECT l.sport, l.country, g.league_key, g.start, (SELECT group_concat(team_key, char(9)) FROM game_team "
            "WHERE game_key = g.key) FROM game g JOIN league l ON l.key = g.league_key").fetchall(), [])]


def countries():
    """Every country a league or team is filed under, by name."""
    return _read(lambda con: [r[0] for r in con.execute(
        "SELECT country FROM league WHERE country != '' UNION SELECT country FROM team WHERE country != '' "
        "ORDER BY 1")], [])


def teams_of(keys):
    """{key: {key, name, sport, country, logo}} of these team keys."""
    keys = list(keys)
    return _read(lambda con: {r[0]: dict(zip(("key", "name", "sport", "country", "logo"), r)) for r in
                              con.execute("SELECT key, name, sport, country, logo FROM team WHERE key IN (%s)"
                                          % ",".join("?" * len(keys)), keys)}, {}) if keys else {}


def leagues_of(keys):
    """{key: {key, name, sport, country, kind, logo}} of these league keys."""
    keys = list(keys)
    return _read(lambda con: {r[0]: dict(zip(("key", "name", "sport", "country", "kind", "logo"), r)) for r in
                              con.execute("SELECT key, name, sport, country, kind, logo FROM league WHERE key IN (%s)"
                                          % ",".join("?" * len(keys)), keys)}, {}) if keys else {}


def canonical(kind, keys):
    """{key: the key it is filed under now} of the league (kind "league") or team ("team") keys among these that
    became another's (two sources' leagues merged, a country found from the name, a club met abroad given its
    country). Other keys are left out."""
    keys = list(keys)
    return _read(lambda con: dict(con.execute(
        "SELECT source_id, key FROM alias WHERE source = 'key' AND kind = ? AND source_id IN (%s)"
        % ",".join("?" * len(keys)), [kind] + keys)), {}) if keys else {}


def closed():
    """Explicit schedule decisions that override a missing game's stored channel."""
    row = _read(lambda con: con.execute("SELECT v FROM meta WHERE k = 'closed'").fetchone())
    return set(_closed(row[0])) if row else set()


def renamed(keys):
    """{game key: the key the same game has now} of the game keys among these that a better source's copy took over
    (a game is keyed by its first source in SOURCES order, so 'justwatch:<id>' becomes 'espn:<id>' once ESPN lists
    it). Other keys are left out."""
    pairs = [(k,) + tuple(k.split(":", 1)) for k in keys if ":" in k]

    def q(con):
        found = {k: con.execute("SELECT key FROM alias WHERE kind = 'game' AND source = ? AND source_id = ?",
                                (source, sid)).fetchone() for k, source, sid in pairs}
        return {k: row[0] for k, row in found.items() if row and row[0] != k}
    return _read(q, {}) if pairs else {}


def exists(kind, key):
    """Whether the index knows this league or team key."""
    table = {"league": "league", "team": "team"}[kind]
    return bool(_read(lambda con: con.execute("SELECT 1 FROM %s WHERE key = ?" % table, (key,)).fetchone()))


def league_key_for(source, ref_id):
    """The league key a source's own league id files under now (the alias table: ESPN's "football/nfl",
    TheSportsDB's numeric id), or None. For seeding follows from event-group tags (app.sports.channels)."""
    row = _read(lambda con: con.execute(
        "SELECT key FROM alias WHERE source = ? AND kind = 'league' AND source_id = ?", (source, ref_id)).fetchone())
    return row[0] if row else None


def browse(sport, offseason=False):
    """[{"country", "leagues": [{key, name, kind, games, teams: [{key, name, logo, country, games}]}]}] of one sport:
    "International" first, then countries, leagues and teams by name. A team's games are all of its games, in any
    competition; leagues without games are left out, or listed with games 0 when offseason."""
    def q(con):
        teams = {}
        for lk, tk, name, logo, country, n in con.execute(
                "SELECT DISTINCT g.league_key, t.key, t.name, t.logo, t.country, "
                "(SELECT COUNT(*) FROM game_team x WHERE x.team_key = t.key) FROM game g "
                "JOIN league l ON l.key = g.league_key JOIN game_team gt ON gt.game_key = g.key "
                "JOIN team t ON t.key = gt.team_key WHERE l.sport = ?", (sport,)):
            teams.setdefault(lk, []).append({"key": tk, "name": name, "logo": logo, "country": country, "games": n})
        countries = {}
        for key, name, country, kind, n in con.execute(
                "SELECT l.key, l.name, l.country, l.kind, COUNT(g.key) FROM league l %s JOIN game g "
                "ON g.league_key = l.key WHERE l.sport = ? GROUP BY l.key" % ("LEFT" if offseason else ""), (sport,)):
            countries.setdefault(country or "International", []).append(
                {"key": key, "name": name, "kind": kind, "games": n,
                 "teams": sorted(teams.get(key, []), key=lambda t: t["name"].lower())})
        return [{"country": c, "leagues": sorted(ls, key=lambda x: x["name"].lower())}
                for c, ls in sorted(countries.items(), key=lambda kv: (kv[0] != "International", kv[0]))]
    return _read(q, [])


# A search that names a country (common._key form) finds that country's leagues and teams: the names the index files
# under (taxonomy) in any case, and these short and native forms. "american" is left out: it names a sport too.
COUNTRY_WORDS = {
    "us": (taxonomy.US,), "usa": (taxonomy.US,), "united states": (taxonomy.US,), "america": (taxonomy.US,),
    "united states of america": (taxonomy.US,),
    "uk": ("England", "Scotland", "Wales", "Northern Ireland"),
    "united kingdom": ("England", "Scotland", "Wales", "Northern Ireland"),
    "great britain": ("England", "Scotland", "Wales"), "britain": ("England", "Scotland", "Wales"),
    "espana": ("Spain",), "deutschland": ("Germany",), "italia": ("Italy",), "brasil": ("Brazil",),
    "nederland": ("Netherlands",), "holland": ("Netherlands",), "korea": ("South Korea",),
    "uae": ("United Arab Emirates",), "ksa": ("Saudi Arabia",),
}


def countries_named(text):
    """The countries a search names: a country the index files under (or its adjective, taxonomy), or a form in
    COUNTRY_WORDS; () when it names none."""
    key = common._key(text)
    if key in COUNTRY_WORDS:
        return COUNTRY_WORDS[key]
    found = taxonomy._LEADING.get(key) or next((c for c in taxonomy._LEADING.values() if common._key(c) == key), None)
    return (found,) if found else ()


def _hit(needle, name):
    """A name holds the search as whole words or a word's start ("us" is in "US Open", never in "Augsburg")."""
    return (" %s" % needle) in " " + common._key(name)


def search(text, limit=50, offseason=False):
    """{"leagues": [{key, name, sport, country, kind, logo, games}], "teams": [{key, name, sport, country, logo,
    league_names, games}], "countries": [country]} whose names hold text as whole words or a word's start, ignoring
    case and accents, and every league and team of a country the text names (countries_named, given back as
    "countries"): name hits first, at most limit of each. Only those with games, and leagues without games too (games
    0) when offseason."""
    needle = common._key(text)
    if not needle:
        return {"leagues": [], "teams": []}
    countries = countries_named(text)

    def pick(rows):
        hits = [r for r in rows if _hit(needle, r["name"])]
        return (hits + [r for r in rows if r["country"] in countries and r not in hits])[:limit]

    def q(con):
        leagues = pick([{"key": k, "name": n, "sport": s, "country": c, "kind": kd, "logo": lg, "games": g}
                        for k, n, s, c, kd, lg, g in con.execute(
                            "SELECT l.key, l.name, l.sport, l.country, l.kind, l.logo, COUNT(g.key) FROM league l "
                            "%s JOIN game g ON g.league_key = l.key GROUP BY l.key ORDER BY l.name"
                            % ("LEFT" if offseason else ""))])
        teams = pick([{"key": k, "name": n, "sport": s, "country": c, "logo": lg, "league_names": sorted(json.loads(ls)),
                       "games": g}
                      for k, n, s, c, lg, ls, g in con.execute(
                          "SELECT t.key, t.name, t.sport, t.country, t.logo, json_group_array(DISTINCT l.name), "
                          "COUNT(DISTINCT g.key) FROM team t "
                          "JOIN game_team gt ON gt.team_key = t.key JOIN game g ON g.key = gt.game_key "
                          "JOIN league l ON l.key = g.league_key GROUP BY t.key ORDER BY t.name")])
        return {"leagues": leagues, "teams": teams, "countries": list(countries)}
    return _read(q, {"leagues": [], "teams": [], "countries": list(countries)})
