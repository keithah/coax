"""JustWatch Sports as a schedule source of the sports index: every game of a day with the services that carry it
in one country, as normalized games (the shape of app.sports.sources).

Unofficial API: JustWatch publishes none. This is the GraphQL endpoint its own site (sports.justwatch.com) calls,
probed live on Dec 11, 2026 without credentials. The schema may change without notice and its terms do not grant
this use, so every failure is soft (None, logged, backed off) and nothing else depends on it.

What was measured:
- The query is a trimmed copy of the site's GetSingleStepSportOverview (sportEventBucketsV2, grouped by
  COMPETITION). Introspection is off.
- The server refuses an operation over complexity 350,000. Each event of this query costs 680 (first x bucketSize
  x 680 + 100; 373 before a racing step's parent was asked for), so a page is BUCKETS competitions of up to
  BUCKET_SIZE events. A competition with more events than
  that on a day (NCAA basketball: 350 on Dec 12) is asked again on its own with a bucket of up to MAX_EVENTS.
  A normal day is 1 to 3 requests per country (Dec 12: 21 competitions, 454 events, 2 requests).
- The events are the same in every country; only the offers differ (so the index reads each day's events with
  one country's offers first and the other countries' a few a refresh). Competitions name no country, so a game's
  country is "" (the index can take it from another source's league). Names are asked in English everywhere.
- The countries are the site's hreflang links (26 on Dec 11); "uk" in a path is GB.
- There is no horizon on the date: days 12 and 13 ahead (Dec 23 and 24) answered HTTP 200 with games on Dec 11.
  The first production build was refused those two days in every country (HTTPError, status not logged then)
  after about 600 requests in 14 minutes, which points to a limit on requests (an inference: it was not provoked
  again to read the status). A failure is logged with its HTTP status, and after HTTP 429 JustWatch is not asked
  again for schedule.FAIL_SECONDS.
- Racing is MultiStepSportEvent, not SingleStepSportEvent (probed Dec 11, 2026: FORMULA_RACING and NASCAR only;
  tennis is single step, and JustWatch lists no golf, cycling or combat). The list holds the steps themselves, each
  with its own id, start, end and offers and a parent that names the weekend. An F1 step is named "practice 1",
  "practice 2", "practice 3", "qualifying", "race", and on a sprint weekend "sprint" twice (the sprint qualifying,
  then the sprint; Miami, May 1 and 2). The F1 weekend itself is not listed. A NASCAR weekend ("NASCAR Cup Series
  at Texas") is listed, without offers, at the race's start, beside its two steps, both named after the race
  ("Würth 400 presented by LIQUI MOLY"): one at the race's start, one hours or a day before it (Saturday 17:40 to
  18:55 UTC on Prime Video for a Sunday race). That earlier step is taken as the qualifying broadcast (an inference
  from the times and the service in 5 weekends; JustWatch does not name it). Steps have no children and no teams.
- The sport types (SportType) are 13, read on Dec 12, 2026 with introspection off: the site's own JS bundle
  (sports.justwatch.com/appassets) declares AMERICAN_FOOTBALL, BASEBALL, BASKETBALL, CRICKET, ESPORTS_CSGO,
  ESPORTS_DOTA2, ESPORTS_LOL, FOOTBALL, FORMULA_RACING, ICE_HOCKEY, NASCAR, RUGBY and TENNIS, and the server refuses
  any other name as a filter ("Value \"GOLF\" does not exist in \"SportType!\" enum"; MMA, BOXING, HORSE_RACING,
  CYCLING, VOLLEYBALL, DARTS, SNOOKER, HOCKEY and more were tried). No esports event was listed in the US, Germany
  or Britain between Jan 2025 and Dec 2027; they are mapped all the same.
"""

import datetime
import json
import logging
import os
import re
import urllib.request

from app.guide import events, schedule
from app.providers import net
from app.providers.catalog import atomic_write_json

from . import sources, taxonomy
from .guide import session

log = logging.getLogger("coax.sports.justwatch")

API = "https://apis.justwatch.com/graphql"
SITE = "https://sports.justwatch.com/us/soccer"
AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
         "Chrome/131.0 Safari/537.36")
TIMEOUT = 30
OVERALL = 90        # a whole answer; TIMEOUT only bounds one read
BUCKETS, BUCKET_SIZE, MAX_EVENTS = 25, 20, 500     # 25 x 20 x 680 and 500 x 680 stay under 350,000
PAGES = 10          # pages of competitions per day, a bound in case the cursor never ends
TV = ("LINEAR_FLATRATE", "LINEAR_FREE")
SKIP = ("CANCELLED", "POSTPONED")
SPORTS = {      # JustWatch sport type (the whole SportType enum, see the module note) -> label
    "AMERICAN_FOOTBALL": "American Football", "BASEBALL": "Baseball", "BASKETBALL": "Basketball",
    "CRICKET": "Cricket", "FOOTBALL": "Unamerican Football", "FORMULA_RACING": "Motorsport",
    "ICE_HOCKEY": "Hockey", "NASCAR": "Motorsport", "RUGBY": "Rugby Union", "TENNIS": "Tennis",
    "ESPORTS_CSGO": "Esports", "ESPORTS_DOTA2": "Esports", "ESPORTS_LOL": "Esports",
}
assert set(SPORTS.values()) <= set(taxonomy.SPORTS)
# JustWatch names no country, and an NCAA competition ("NCAA Regular Season", "FBS Post Season") shares its name with
# no other source's league: it is American college sport.
US_COLLEGE = re.compile(r"\b(?:ncaa|fbs|fcs|college)\b", re.I)

QUERY = """query GetSportDay($country: Country!, $language: Language!, $platform: Platform!, $first: Int!,
    $bucketSize: Int, $after: String, $filter: SportEventFilter) {
  sportEventBucketsV2(country: $country, first: $first, bucketSize: $bucketSize, after: $after, filter: $filter,
      groupBy: COMPETITION, timezoneOffset: 0, sortBy: START_AT, sortOrder: ASC) {
    pageInfo { endCursor hasNextPage }
    edges {
      key { competition { id sport content(country: $country, language: $language) { name iconUrl } } }
      node { totalCount edges { node {
        id sport
        offers(country: $country, platform: $platform, filter: {bestOnly: false}) {
          monetizationType package { packageId clearName }
        }
        ... on MultiStepSportEvent {
          content(country: $country, language: $language) { name status startAt endAt }
          parent { id ... on MultiStepSportEvent { content(country: $country, language: $language) {
            name startAt } } }
        }
        ... on SingleStepSportEvent {
          content(country: $country, language: $language) { name status startAt endAt }
          competitors {
            homeTeam { competitors { id content(country: $country, language: $language) {
              name iconUrl(format: PNG) } } }
            awayTeam { competitors { id content(country: $country, language: $language) {
              name iconUrl(format: PNG) } } }
          }
        }
      } } }
    }
  }
}"""


def _post_json(url, body):
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": AGENT,
        "Origin": "https://sports.justwatch.com", "Referer": "https://sports.justwatch.com/"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(net.read_within(response, OVERALL, "JustWatch").decode("utf-8", "replace"))


def _get_text(url):
    request = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return net.read_within(response, OVERALL, "JustWatch").decode("utf-8", "replace")


def _icon(path):
    return "https://images.justwatch.com" + path.replace("{profile}", "s100").replace("{format}", "png") \
        if path and path.startswith("/") else ""


def _side(team):
    people = [c for c in (team or {}).get("competitors") or [] if c.get("content")]
    if not people:
        return None
    return {"name": " / ".join(c["content"].get("name") or "" for c in people),   # doubles: "A / B"
            "id": "/".join(c.get("id") or "" for c in people), "logo": _icon(people[0]["content"].get("iconUrl"))}


def _title(e, start):
    """A game's title: a single event's own name, a racing step's as "<weekend> <step>" ("Miami Grand Prix 2026
    Practice 1"). A step that starts before its weekend does (NASCAR, see the module note) is the qualifying."""
    name = ((e.get("content") or {}).get("name") or "").strip()
    weekend = (e.get("parent") or {}).get("content") or {}
    if not (weekend.get("name") or "").strip():
        return name
    title = "%s %s" % (weekend["name"].strip(), name.title() if name.islower() else name)
    first = sources._unix(weekend.get("startAt"))
    early = first is not None and start < first and session({"sport": "Motorsport", "title": title}) == "race"
    return title + " Qualifying" if early else title


def _game(e, comp, country):
    content = e.get("content") or {}
    label = SPORTS.get(e.get("sport"))
    start = sources._unix(content.get("startAt"))
    if not label or start is None or not e.get("id") or content.get("status") in SKIP:
        return None
    league = ((comp.get("content") or {}).get("name") or "").strip()
    kind = taxonomy.league_kind(league)
    sides = e.get("competitors") or {}
    teams = [_side(sides.get("awayTeam")), _side(sides.get("homeTeam"))]
    badge = _icon((comp.get("content") or {}).get("iconUrl")) if not all(teams) else ""
    casts = []
    for o in e.get("offers") or []:
        name = ((o.get("package") or {}).get("clearName") or "").strip()
        if name and not any(c["name"] == name for c in casts):
            casts.append({"country": country, "name": name,
                          "kind": "tv" if o.get("monetizationType") in TV else "streaming"})
    return {"source": "justwatch", "id": e["id"], "sport": label,
            "country": taxonomy.US if US_COLLEGE.search(league) else "", "league": league,
            "league_id": comp.get("id") or "", "kind": kind, "start": start,
            **({"league_logo": badge} if badge else {}),
            "stop": sources._unix(content["endAt"]) if content.get("endAt") else None,
            "title": _title(e, start), "teams": teams if all(teams) else [], "broadcasts": casts}


def _ask(post, country, lo, hi, first, size, after=None, competition=None):
    when = {"from": _iso(lo), "to": _iso(hi)}
    variables = {"country": country, "language": "en", "platform": "WEB", "first": first, "bucketSize": size,
                 "filter": dict({"startAt": when}, **({"competitionIds": [competition]} if competition else {}))}
    if after:
        variables["after"] = after
    data = post(API, {"operationName": "GetSportDay", "query": QUERY, "variables": variables}) or {}
    if data.get("errors") or not (data.get("data") or {}).get("sportEventBucketsV2"):
        raise ValueError("JustWatch answered %s" % ((data.get("errors") or [{}])[0].get("message") or "no data"))
    return data["data"]["sportEventBucketsV2"]


def _iso(unix):
    return datetime.datetime.fromtimestamp(unix, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def day(country, day, post_json=None):
    """JustWatch's games of an Eastern day (`YYYYMMDD`) with the offers of one country (ISO code, "GB"). None
    when JustWatch does not answer (then not asked again for schedule.FAIL_SECONDS)."""
    country = str(country or "").upper()
    key = ("sports", "justwatch", country, day)
    now = events.clock()
    if not country or schedule._backing_off(key, now) or sources.busy("justwatch"):
        return None
    post = post_json or _post_json
    lo, hi = sources._day_bounds(day)
    try:
        buckets, after = [], None
        for _ in range(PAGES):
            page = _ask(post, country, lo, hi, BUCKETS, BUCKET_SIZE, after)
            buckets += page.get("edges") or []
            info = page.get("pageInfo") or {}
            after = info.get("endCursor")
            if not info.get("hasNextPage") or not after:
                break
        games, seen = [], set()
        for b in buckets:
            comp = (b.get("key") or {}).get("competition") or {}
            node = b.get("node") or {}
            rows = [x.get("node") or {} for x in node.get("edges") or []]
            if (node.get("totalCount") or 0) > len(rows) and comp.get("id"):
                # shortcut: a competition over MAX_EVENTS in a day is cut there; none came near (NCAA: 350)
                whole = _ask(post, country, lo, hi, 1, min(node["totalCount"], MAX_EVENTS), competition=comp["id"])
                rows = [x.get("node") or {} for b2 in whole.get("edges") or []
                        for x in (b2.get("node") or {}).get("edges") or []]
            weekends = {(e.get("parent") or {}).get("id") for e in rows}
            for e in rows:
                if e.get("id") in weekends:     # a weekend listed beside its own steps (NASCAR): the steps are the games
                    continue
                g = _game(e, comp, country)
                if g and lo <= g["start"] < hi and g["id"] not in seen:
                    seen.add(g["id"])
                    games.append(g)
    except Exception as exc:  # noqa: BLE001 - an unofficial API never breaks the index
        log.warning("JustWatch %s day %s not read (%s)", country, day, sources._failed("justwatch", exc))
        schedule._failed[key] = now
        return None
    schedule._failed.pop(key, None)
    return games


_HREFLANG = re.compile(r'hreflang="[a-z]{2}-([A-Z]{2})"')


def countries(get_text=None):
    """The ISO codes of the countries JustWatch Sports offers, sorted, kept sources.LEAGUES_DAYS. When the site
    does not answer, the old copy whatever its age, else None."""
    from app import guide
    path = os.path.join(guide.cache_dir(), "sports-justwatch-countries.json")
    now = events.clock()
    try:
        with open(path, encoding="utf-8") as f:
            stored = json.load(f)
        found = stored["countries"] if isinstance(stored["countries"], list) else None
        fresh = found is not None and events._time_ok(stored.get("fetched_at"), sources.LEAGUES_DAYS)
    except (OSError, ValueError, KeyError, TypeError):
        found, fresh = None, False
    key = ("sports", "justwatch-countries")
    if fresh or schedule._backing_off(key, now):
        return found
    try:
        codes = sorted(set(_HREFLANG.findall((get_text or _get_text)(SITE))))
        if not codes:
            raise ValueError("no country links")
    except Exception as exc:  # noqa: BLE001
        log.warning("JustWatch country list not read (%s)%s", type(exc).__name__,
                    "; using the last copy" if found else "")
        schedule._failed[key] = now
        return found
    schedule._failed.pop(key, None)
    try:
        atomic_write_json(path, {"fetched_at": now.isoformat(), "countries": codes})
    except OSError as exc:
        log.warning("could not keep the JustWatch country list: %s", exc)
    return codes
