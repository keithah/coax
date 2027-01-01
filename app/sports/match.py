"""Streams for each indexed game, ranked. Pure: reads config and provider catalogs, writes nothing.

find(config, games) returns {game_key: [source]} where a source is
{"provider" (provider id), "provider_name", "provider_kind" ("iptv"|"fastchannels"|"hdhomerun"), "stream_id", "name",
"group", "why"}. Never a URL or a login. Candidates come from every group of every provider switched on, three ways:

  1. broadcaster: a broadcast's network name ("Fox", "USA Net") against channel names with their country prefix and
     quality tags off ("US: FOX 4K"). A prefixed name ("AU:", "UK|") or a group naming a country must be on the
     broadcast's country; an unprefixed name counts as US. A streaming package (Peacock, DAZN, Kayo...) is the
     provider groups of that name, where the game is found by both team names in the stream name.
  2. event rows and slots: events.parse on every stream name; both teams and the start time must agree.
  3. guide: programs naming both teams in a provider's guide index, for games starting within 24 h.
  A tagged slot's bare time uses the same first-seen day and group zone as the Guide.
  A game without two sides (a card, a race, a tournament) is found by its event's name instead (_event_words):
  an event row or guide program whose event text has every word of it and whose time is within the game, from
  CLOCK_NEAR before its start to its end (app.sports.guide.base_end; a fight card CARD_HOURS), never a show around a
  card (NOT_CARD: weigh-ins, countdown). A fight named solely for two fighters also matches a dated row
  naming just their surnames. Its broadcasters count as for any game.

Rank: the user's own channels showing the game, proof, guesses; in each, Providers page order, then network channel,
event row, guide. badge(sources) is the first source's kind.
"""

import datetime
import functools
import re
import zoneinfo

from app import names
from app.guide import events, gracenote
from app.providers import is_enabled

from . import common
from .common import FIGHT_PART
from .guide import CARD_HOURS, MAIN_CARD, NOT_MAIN, base_end, card_parts

KINDS = {"xtream": "iptv", "m3u": "iptv", "fastchannels": "fastchannels", "hdhomerun": "hdhomerun",
         "dvrhdhr": "hdhomerun"}   # DVR-proxied tuner plays and matches like the direct tuner
NETWORK, EVENT, GUIDE = 0, 1, 2
GUIDE_AHEAD = 24 * 3600
AT_THE = re.compile(r"\bat the\b|\bbowl\W*$", re.I)      # a place, not a team
RANKED = re.compile(r"^(?:#|no\.?\s*)?\d{1,2}\s+", re.I)     # "#5 Texas"
STATE = re.compile(r"\bst\.?$", re.I)     # "Ohio St."
# The word beside a school's name that makes it another school: Iowa State, Texas A&M, West Virginia.
SCHOOL_AFTER = {"state", "st", "tech", "a", "am", "southern", "atlantic", "international", "christian", "monroe", "pine"}
SCHOOL_BEFORE = {"north", "south", "east", "west", "northern", "southern", "eastern", "western", "central", "middle"}
# Genres of a sport, for guides that say only "Football".
SPORT_GENRE = re.compile(r"sport|ball|soccer|hockey|cricket|rugby|lacrosse|polo|tennis|curling|deport|futbol")

# Broadcast and stream name words to one spelling ("USA Net", "Golf Chnl", "NBC Sports Phil").
WORDS = {"net": "network", "ntwk": "network", "chnl": "channel", "chan": "channel", "phil": "philadelphia",
           "plus": "+"}
# Whole names to one spelling, after WORDS.
ALIASES = {"fox sports 1": "fs1", "fox sports 2": "fs2", "espn 2": "espn2", "espnu": "espnu", "the cw": "cw",
           "cbs sports network": "cbssn", "cbs sports": "cbssn", "nfl net": "nfl network",
           "paramount": "paramount+", "big ten network": "btn", "nbc sports ba": "nbc sports bay area",
           "nbc sports bo": "nbc sports boston", "paramount+ essential": "paramount+", "peacock premium": "peacock"}
PACKAGES = {"peacock", "paramount+", "kayo", "dazn", "espn+", "prime video", "amazon prime video", "apple tv",
            "apple tv+", "fubo", "max", "stan sport", "optus sport", "sling", "nfl+", "mlb tv", "nba league pass",
            "nhl tv", "tsn+", "sportsnet+", "fox one", "foxtel", "now", "sky go", "jiocinema", "jiohotstar", "hotstar",
            "netflix", "ppv"}   # a live event carried only there (WWE on Netflix, a PPV fight): a schedule may list it as a plain channel, not "streaming"
UHD = re.compile(r"\b(?:4k|uhd|ultra ?hd|(?:3840x)?2160(?:p(?:50|60)?)?)\b", re.I)    # a 4K/UHD feed: never picked automatically (here or in hub failover)
QUALITY = re.compile(r"\b(?:4k|uhd|2160p?|fhd|hd|sd|hevc|h265|1080p?|720p?|60fps|50fps|raw|backup|east|feed)\b", re.I)
BRACKETS = re.compile(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}")
# "classic" alone is a tournament name (World Baseball Classic, Winter Classic), not a replay: only replay wording counts.
NOT_LIVE = re.compile(r"\b(?:replays?|highlights?|encore|classics?\s+(?:replay|game|match|highlights?|encore)|reruns?|re-?air|condensed|recap)\b", re.I)
# "(W)" only in brackets (a bare W is too often something else), and the names of women's sides
WOMEN = re.compile(r"\(\s*w\s*\)|\b(?:lionesses|femenino|feminino|femenil|frauen)\b", re.I)
# "NCAAW" is the women's NCAA: keep "NCAA" so "NCAAW" still matches "NCAA Women"
NCAA_WOMEN = re.compile(r"\bncaaw\b", re.I)
SQUAD = {"women", "womens", "ladies", "u17", "u18", "u19", "u20", "u21", "u23", "b", "ii", "reserves", "res"}
VAGUE = {"united", "city"}
# Short names on Peacock event feeds. Compare whole sides only, after checking the squad.
CLUB_NAMES = {"man city": "manchester city", "man united": "manchester united",
              "nott m forest": "nottingham forest", "spurs": "tottenham hotspur"}
CLUB_NAMES.update({full: short for short, full in CLUB_NAMES.items()})
PREFIX = re.compile(r"^\s*\[?([A-Za-z]{2,3})\]?\s*[:|│｜\]]")
COUNTRIES = {"us": "US", "usa": "US", "united states": "US", "uk": "GB", "gb": "GB", "united kingdom": "GB",
             "england": "GB", "scotland": "GB", "wales": "GB", "au": "AU", "aus": "AU", "australia": "AU",
             "in": "IN", "ind": "IN", "india": "IN", "ca": "CA", "can": "CA", "canada": "CA", "ie": "IE",
             "ireland": "IE", "nz": "NZ", "new zealand": "NZ", "de": "DE", "germany": "DE", "fr": "FR",
             "france": "FR", "es": "ES", "spain": "ES", "it": "IT", "italy": "IT", "mx": "MX", "mexico": "MX",
             "br": "BR", "brazil": "BR", "pt": "PT", "portugal": "PT", "nl": "NL", "netherlands": "NL",
             "za": "ZA", "south africa": "ZA", "ar": "AR", "argentina": "AR"}

LEADING = {"us", "usa", "uk", "gb", "au", "aus", "nz", "ie", "ca"}   # codes a group may start with ("UK Sports"); never "in"


# Words left out when an event's name is compared ("Mens Giant Slalom at Val d'Isère", "Men's Giant Slalom Run 1 -
# Val d'Isère"): connectors and the "s" of a possessive. Men's and Mens are one word.
EVENT_SKIP = {"s", "at", "in", "and", "vs", "v", "presented", "by"}
EVENT_SAME = {"mens": "men", "womens": "women"}
HEAD = re.compile(r":| - | \| ")
# A teamless event can give its date in parentheses, without a "vs" or an "@".
CLOCK = re.compile(r"\d(?::\d{2}|\s*[ap]\.?m\b)", re.I)
# Shows around a fight card that are not the card (the prelims and a multiview are); never proof of a teamless game
# unless its own title says so. Two-team matching never reads these.
NOT_CARD = re.compile(r"\b(?:weigh[\s-]?ins?|press\s+conference|countdown|embedded)\b", re.I)
PROMO = re.compile(r"\b(?:promos?|promotional|trailers?|teasers?|interviews?|ceremonial|face[\s-]?offs?)\b", re.I)
FIGHT_FEED = re.compile(r"(?:hd|sd|fhd|uhd|4k|1080p?|720p?|english|(?:en |in )?(?:%s))" % events.LANGUAGE, re.I)


def is_uhd(stream):
    """A quality tag on the feed or its group. Normalize provider typography such as Uᴴᴰ."""
    return any(UHD.search(common._key(str(stream.get(k) or ""))) for k in ("name", "group"))


def _event_words(text):
    return frozenset(EVENT_SAME.get(w, w) for w in _words(text) if w not in EVENT_SKIP)


def _event_key(title):
    """The words a teamless game's event is named by: its title up to the first ':' or ' - ' ("UFC 335" of "UFC 335:
    Oliveira vs. Lopes") when that is two words or more, else the whole title. None under two words ("Final")."""
    head = _event_words(HEAD.split(title or "", 1)[0])
    words = head if len(head) >= 2 else _event_words(title)
    return words if len(words) >= 2 else None


def _fight_names(title):
    """A fight named solely for two fighters, e.g. Devin Haney vs Liam Paro. A numbered card still needs its number."""
    pair = re.fullmatch(r"[a-z]+ ([a-z]{3,}) vs? [a-z]+ ([a-z]{3,})", common._key(title))
    if pair and pair[1] != pair[2]:
        return frozenset(pair.groups())
    return None


def _open_card(game):
    title = game.get("title") or ""
    return (game.get("sport") == "Combat" and bool(title) and game.get("timed", True) and not game.get("teams")
            and not game.get("stop") and not game.get("final") and not card_parts(MAIN_CARD.sub(" ", title)))


def whole_card(game):
    """Only a timed, open-ended combat event can need a later main broadcast."""
    return _open_card(game) and not MAIN_CARD.search(game["title"])


def _main_time(game, key, surnames, rows, programs, airings):
    """A matching feed may start with the first prelims. Trust an explicit main card first, else a later
    airing of the same event. Close listings can include a short lead-in. Conflicting clocks prove neither."""
    explicit, later = set(), set()
    titles = {_event_words(game["title"]), surnames}
    league = game.get("league")
    if isinstance(league, dict):
        league = league.get("name")
    if league:
        titles.add(_event_words(league) | _event_words(game["title"]))
    if any(w.isdecimal() for w in key):
        titles.add(key)  # "UFC 335: Main Card" for "UFC 335: Oliveira vs. Lopes"

    def add(when, labeled):
        if labeled:
            explicit.add(int(when))
        elif when - game["start"] > common.CLOCK_NEAR.total_seconds():
            later.add(int(when))

    def consider(when, title, label, rec):
        text = " ".join((label, rec["name"], rec["group"]))
        if (not game["start"] <= when <= game["start"] + CARD_HOURS * 3600 or not _live_program(text)
                or NOT_CARD.search(text) or FIGHT_PART.search(text) or NOT_MAIN.search(text)
                or _event_words(MAIN_CARD.sub(" ", title)) not in titles):
            return
        add(when, MAIN_CARD.search(label))

    for rec, parsed in rows:
        consider(parsed["start"].timestamp(), parsed["event"], rec["name"], rec)
    for rec, prog in programs:
        consider(prog.start, prog.title, prog.title + " " + (getattr(prog, "subtitle", "") or ""), rec)
    for when, _, labeled in airings:
        add(when, labeled)
    times = explicit or later
    if times and max(times) - min(times) <= common.CLOCK_NEAR.total_seconds():
        return max(times), bool(explicit)


def _canon(text):
    words = [WORDS.get(w, w) for w in common._key(text.replace("+", " plus ")).split()]
    key = " ".join(words).replace(" +", "+")
    return ALIASES.get(key, key)


def _country(text):
    """The country code a name or broadcast names, or None."""
    return COUNTRIES.get(common._key(text)) if text else None


def us_broadcasts(casts):
    """A game's US broadcasts, for display (the Sports rows): those naming the US, plus those
    naming no country (ESPN's carry no country and count as US). Every named broadcast when none
    is US, as the README promises, even one whose country matching does not know ("Japan"): the
    row says who carries the game, and matching keeps its own country rule (find())."""
    named = [c for c in casts or [] if c.get("name")]
    us = [c for c in named if not c.get("country") or _country(c["country"]) == "US"]
    return dedupe_broadcasts(us or named)


def dedupe_broadcasts(casts):
    """The broadcasts once each, by canonical name and country (no country counts as US): the same
    network from two schedule sources ("FOX" and "Fox") is one entry, while a same-named network
    in two countries stays two. `kind` is merged rather than dropped: when any duplicate is a
    streaming entry the kept one is too, so package matching still sees it. Copies, never the
    caller's dicts."""
    out, index = [], {}
    for c in casts or []:
        if not c.get("name"):
            continue
        k = (_canon(c["name"]), _country(c.get("country")) if c.get("country") else "US")
        if not k[0]:
            continue
        if k not in index:
            index[k] = len(out)
            out.append(dict(c))
        elif c.get("kind") == "streaming" and out[index[k]].get("kind") != "streaming":
            out[index[k]]["kind"] = "streaming"
    return out


def _group_country(group):
    m = PREFIX.match(group or "")
    if m and m.group(1).lower() in COUNTRIES:
        return COUNTRIES[m.group(1).lower()]
    key = " " + common._key(group) + " "
    first = key.split()[:1]
    if first and first[0] in LEADING:
        return COUNTRIES[first[0]]
    return next((code for word, code in COUNTRIES.items() if len(word) > 3 and " %s " % word in key), None)


def _channel_key(name):
    text = BRACKETS.sub(" ", names.clean_name(name))
    return _canon(QUALITY.sub(" ", text))


# A tuner's names are call signs ("KTVU-HD"); a game names the network ("FOX"). The stations map
# bridges them: {"calls": {call sign: affiliate network}} from the Gracenote lineup index
# (app.sports.index builds it; tests pass one straight in). Main channel only: a subchannel
# (2.2, a diginet under the same call) is not the affiliate.
_CALL = re.compile(r"^([KWC][A-Z]{2,3})(?:[-\s]?(?:DT|TV|CD|LD|HD))?(?=$|[\s(:|])", re.IGNORECASE)
_SUB = re.compile(r"\.(\d+)$")


def _call_sign(name, stream_id):
    """The broadcast call sign a tuner stream's name gives ("KTVU FOX", "WCBS-TV (CBS)"), "" for the
    subchannels and everything else. The leading word only: a plain "FOX 11" is a network name, not a call."""
    sub = _SUB.search(str(stream_id or ""))
    if sub and int(sub.group(1)) > 1:
        return ""
    m = _CALL.match((name or "").strip())
    if not m:
        return ""
    # The stations map decides whether a call is real; a leading K/W/C word of call shape is
    # a candidate (a plain network name like "FOX 11" has no call shape and stays out).
    return m.group(1).upper()


def _sides(name):
    """Two team names from 'Arsenal v. Bournemouth' or 'Peacock 03: Arsenal vs Bournemouth', else None."""
    text = re.split(r"[:|]", names.clean_name(_women(name)))[-1]
    parts = [p.strip() for p in common._SIDES.split(BRACKETS.sub(" ", text))]
    return parts if len(parts) == 2 and all(parts) else None


def _both_women(name, sides):
    """A name that says Women once ("Barclays Women's Super League - Chelsea vs. Arsenal") says it of both sides."""
    if not sides or not {"women", "womens", "ladies"} & set(_words(name)):
        return sides
    return [side if SQUAD.intersection(_words(side)) else side + " Women" for side in sides]


def _women(text):
    return WOMEN.sub(" Women ", NCAA_WOMEN.sub("NCAA Women", text or ""))


@functools.lru_cache(maxsize=65536)
def _words(text):
    return tuple(w for w in common._key(_women(text)).split() if w not in common._STOP)


@functools.lru_cache(maxsize=262144)
def _same_team(side, team):
    """common._same_team, but a squad word (Women, U21, B, Reserves) must be on both or neither, and a name that is
    only 'United' or 'City' never matches."""
    a, b = _words(side), _words(team)
    if SQUAD.intersection(a) != SQUAD.intersection(b) or not set(a) - VAGUE - SQUAD or not set(b) - VAGUE - SQUAD:
        return False
    left, right = " ".join(a), " ".join(b)
    return common._same_team(left, right) or CLUB_NAMES.get(left) == right


def _same(sides, teams):
    (a, b), (x, y) = sides, teams
    return (_same_team(a, x) and _same_team(b, y)) or (_same_team(a, y) and _same_team(b, x))


def _when_agrees(row, start):
    """True when an event row's time is within CLOCK_NEAR of start (an aware datetime); None when it states none."""
    if row.get("kind") == "event" and row.get("start"):
        return abs(row["start"] - start) <= common.CLOCK_NEAR
    if row.get("kind") == "undated" and row.get("clock") and row.get("tz") in common.ZONES:
        local = start.astimezone(zoneinfo.ZoneInfo(common.ZONES[row["tz"]]))
        at = local.replace(hour=row["clock"][0], minute=row["clock"][1], second=0, microsecond=0)
        return min(abs(at + datetime.timedelta(days=d) - local) for d in (-1, 0, 1)) <= common.CLOCK_NEAR
    return None


def _disabled(config):
    """The disabled streams by the path in use: a tuner channel saved twice is one stream (tuners.route)."""
    from app.providers import tuners
    return {(str(ref.get("provider")), str(ref.get("stream_id")))
            for ch in config.get("channels") or [] for ref in tuners.route(config, ch.get("streams"))
            if ref.get("disabled")}


def _load(pid):
    from app.providers import catalog
    return catalog.load(pid)


class _Streams:
    """Every playable stream of the providers switched on, indexed once per find()."""

    def __init__(self, config, catalogs, zone, now, stations=None):
        off = _disabled(config)
        from app.providers import tuners
        key = tuners.keyer(config)
        self.by_channel, self.by_group, self.rows, self.row_words, self.by_tvg = {}, {}, [], {}, {}
        self.tvgs = {}
        seen = None
        calls = (stations or {}).get("calls") or {}
        self.dated, self.dated_words = [], {}       # dated event rows, with or without sides, by event word
        for rank, prov in enumerate(config.get("providers") or []):
            if not is_enabled(prov):
                continue
            pid = prov.get("id")
            slots = {group: events._slot_zone(tag) for group, tag in (prov.get("event_groups") or {}).items()
                     if isinstance(tag, dict) and tag.get("kind") == "slots" and group in (prov.get("groups") or [])}
            if slots and seen is None:
                seen = events._read_names()
            data = catalogs.get(pid, catalogs.get(str(pid))) if catalogs is not None else _load(pid)
            kind = KINDS.get((prov.get("type") or "xtream").lower(), "iptv")
            for order, s in enumerate((data or {}).get("streams") or []):
                sid = s.get("stream_id")
                if sid in (None, "") or key({"provider": pid, "stream_id": sid}) in off:
                    continue
                name = str(s.get("name") or "")
                if NOT_LIVE.search(name):
                    continue   # a replay or highlights is never the game
                if is_uhd(s):
                    continue   # a 4K/UHD feed is never picked for a game, by any tier (a 4K stream a user
                               # adds to a channel by hand still plays on that channel; automatic choice skips it)
                rec = {"rank": rank, "order": order, "provider": pid, "provider_name": prov.get("name") or str(pid),
                       "provider_kind": kind, "stream_id": sid, "name": name,
                       "group": str(s.get("group") or "")}
                m = PREFIX.match(name)
                country = COUNTRIES.get(m.group(1).lower()) if m else None
                rec["country"] = country or _group_country(s.get("group"))
                self.by_channel.setdefault(_channel_key(name), []).append(rec)
                if kind == "hdhomerun":
                    call = _call_sign(name, sid)
                    network = calls.get(call, "") if call else ""
                    if network:
                        rec["call_sign"] = call
                        self.by_channel.setdefault(_canon(network), []).append(rec)
                    # A tuner naming the network itself ("FOX 11", "ION"): the channel number is
                    # part of the GuideName, so index the bare network name too.
                    words = _channel_key(name).split()
                    # broadcast networks only: "ESPN 3" is not ESPN
                    if words and words[-1].isdigit() and " ".join(words[:-1]).upper() in gracenote.AFFILIATE:
                        self.by_channel.setdefault(" ".join(words[:-1]), []).append(rec)
                group = common._key(s.get("group") or "")
                self.by_group.setdefault(group, []).append(rec)
                raw = str(s.get("tvg_id") or "").strip()
                if raw:
                    rec["tvg"] = raw
                    # The guide index compares channel ids case-sensitively ("TV20WMYD.us"): index
                    # and ask by the id as written, so case variants never merge onto one another.
                    self.by_tvg.setdefault((pid, raw), []).append(rec)
                    self.tvgs.setdefault(pid, set()).add(raw)
                sides = common._SIDES.search(name)
                parsed = events.parse(_women(name), zone, now) if sides or CLOCK.search(name) else None
                # A tagged "8pm AEW Worlds End" has a clock and a day in the catalog's first-seen
                # file. Never assign today's date to a leftover name or a renamed slot.
                if rec["group"] in slots and (not parsed or parsed["kind"] == "undated"):
                    zone_name, group_zone = slots[rec["group"]]
                    day, at = events._note(seen, pid, sid, name, zone_name, record=False)
                    if day:
                        parsed = events.parse(_women(name), zone, now, group_zone=group_zone, day=day, seen=at)
                if parsed and parsed.get("kind") == "event" and parsed.get("start") and parsed.get("event"):
                    self._dated(rec, parsed)
                if parsed and parsed.get("kind") in ("event", "undated") and len(parsed.get("sides") or []) == 2:
                    rec["sides"], rec["parsed"] = _both_women(name, parsed["sides"]), parsed
                    self._row(rec, rec["sides"], parsed)
                elif sides:
                    rec["sides"], rec["parsed"] = _both_women(name, _sides(name)), {}
        self.tvgs = {pid: sorted(ids) for pid, ids in self.tvgs.items()}

    def _row(self, rec, sides, parsed):
        i = len(self.rows)
        self.rows.append((rec, sides, parsed))
        for side in sides:
            words = _words(side)
            alias = CLUB_NAMES.get(" ".join(words))
            if alias:
                words += _words(alias)
            for w in words:
                if w not in VAGUE:
                    self.row_words.setdefault(w, set()).add(i)

    def _dated(self, rec, parsed):
        i, words = len(self.dated), _event_words(parsed["event"])
        self.dated.append((rec, words, parsed))
        for w in words:
            self.dated_words.setdefault(w, set()).add(i)

    def titled(self, key, lo, hi):
        """Dated event rows whose event text has every word of key and whose time is in [lo, hi]."""
        found = set.intersection(*(self.dated_words.get(w, set()) for w in key))
        return [(rec, parsed) for rec, words, parsed in (self.dated[i] for i in sorted(found))
                if lo <= parsed["start"].timestamp() <= hi]

    def package(self, key):
        """Streams in groups named for a streaming package, with the two sides their names give."""
        found = []
        for group, recs in self.by_group.items():
            if re.search(r"(?:^| )%s(?: |$)" % re.escape(key.replace("+", "")), group):
                found += [rec for rec in recs if rec.get("sides")]
        return found


def _teams(game):
    return [t.get("name") or "" for t in game.get("teams") or []]


def _other_match(rec, teams):
    """True when the stream's name gives two sides that are not this game's teams."""
    return bool(rec.get("sides")) and (len(teams) != 2 or not _same(rec["sides"], teams))


def _feed(rec):
    return str(rec.get("provider")), str(rec.get("stream_id")), rec.get("name")


def find(config, games, guide=None, catalogs=None, now=None, stations=None, on_program=None, on_main=None,
         on_broadcast=None, own_shows=None):
    """{game key: [source]} for every game, best first. catalogs ({provider id: catalog}) defaults to the provider
    cache; guide ({provider id: app.guide.index.Reader}) is optional; now (an aware datetime) defaults to now.
    stations ({"calls": {call sign: affiliate network}}) lets a tuner's call-sign channels match the network
    a game names; without it they match nothing by name.
    own_shows(game) gives the streams (tuners.keyer) of the user's own channels whose guide has the game on, and of
    those with something else on.
    on_program(game, program) receives the matching provider airings, also while a game is on.
    on_main(game, utc_seconds, explicit) receives a card's proven main broadcast time, when known.
    on_broadcast(game, start, stop) receives the provider guide's own times for a single proven card airing.
    After kickoff a guide listing can confirm an existing guide source for this fixture or fill in
    details. It cannot add a new source.

    A source's "evidence" is true for proof (an event row with both teams and a time that agrees, a guide program
    naming both teams within 30 min of the start) and false for a guess (broadcaster channel, package group).
    The user's own channels showing the game come first, then proof, then guesses, each in provider order: a network
    airs several games at once, so its name alone can be another one. UHD feeds are never candidates."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    streams = _Streams(config, catalogs, common._zone(config), now, stations)
    if guide:
        guide = {pid: reader for pid, reader in guide.items()
                 if pid in streams.tvgs and getattr(reader, "source", None) != "events"}
    from app.providers import tuners
    via = tuners.keyer(config)
    packages = {}
    out = {}
    for game in games:
        teams = _teams(game)
        start = datetime.datetime.fromtimestamp(int(game.get("start") or 0), datetime.timezone.utc)
        hits = []   # (rec, evidence, tier, why)
        # Every broadcast is tried against streams of its own country, de-duplicated so the same
        # network from two schedule sources ("FOX" and "Fox", same country) is tried once. The
        # US-only list is a display rule (app.server.sports_game); matching stays general.
        for cast in dedupe_broadcasts(game.get("broadcasts")):
            key = _canon(cast.get("name") or "")
            if not key:
                continue
            # no country is US (ESPN); a country with no code here (TheSportsDB's "Japan") matches no channel
            want = _country(cast.get("country")) if cast.get("country") else "US"
            hits += [(rec, False, NETWORK, "broadcaster %s%s" % (cast.get("name"),
                    " (%s)" % rec["call_sign"] if rec.get("call_sign") else ""))
                    for rec in streams.by_channel.get(key, [])
                    if (rec["country"] or "US") == want and not _other_match(rec, teams)]
            if (cast.get("kind") == "streaming" or key in PACKAGES) and len(teams) == 2:
                if key not in packages:
                    packages[key] = streams.package(key)
                hits += [(rec, False, EVENT, "package %s" % cast.get("name")) for rec in packages[key]
                         if _same(rec["sides"], teams) and _when_agrees(rec["parsed"], start) is not False]
        if len(teams) == 2:
            seen = set()
            # either side's words: a row can name one side by its initials ("PSG"), which _same accepts
            for w in set(_words(teams[0]) + _words(teams[1])) - VAGUE:
                seen |= streams.row_words.get(w, set())
            for i in sorted(seen):
                rec, sides, parsed = streams.rows[i]
                if _same(sides, teams) and _when_agrees(parsed, start):
                    hits.append((rec, True, EVENT, "event %s" % parsed.get("event", rec["name"])))
        ahead = game["start"] - now.timestamp()
        # The index passes previous sources only for an unchanged fixture. Recheck the current
        # catalog and guide as usual, including disabled streams, changed slots and expired programs.
        previous = game.get("_previous_sources", ()) if ahead < 0 else ()
        proven = {_feed(s) for s in previous if s.get("evidence") and (s.get("why") or "").startswith("guide ")}
        read_guide = guide and (0 <= ahead <= GUIDE_AHEAD or
                                ((on_program or proven) and ahead < 0 and not game.get("final")
                                 and now.timestamp() < base_end(game)))
        programs = _guide(guide, streams, game) if read_guide and len(teams) == 2 else []
        key = _event_key(game.get("title")) if len(teams) != 2 and game.get("timed", True) else None
        if key:
            # to its expected end even once a source says it is over, a card to its main card
            lo, hi = game["start"] - int(common.CLOCK_NEAR.total_seconds()), base_end(dict(game, final=False))
            if game.get("sport") == "Combat":
                hi = max(hi, game["start"] + CARD_HOURS * 3600)
            shows = None if NOT_CARD.search(game.get("title") or "") else NOT_CARD
            rows = [(rec, parsed) for rec, parsed in streams.titled(key, lo, hi)
                    if not (shows and shows.search(" ".join([parsed["label"], parsed["event"], *parsed["notes"]])))]
            # DAZN lists the main broadcast as "Haney vs. Paro". A partial match against a longer
            # name could be another fighter, a prelims-only stream or a show about the fight.
            surnames = _fight_names(game["title"]) if game.get("sport") == "Combat" else None
            if surnames:
                for rec, parsed in streams.titled(surnames, lo, hi):
                    pair = re.fullmatch(r"([a-z]+) vs? ([a-z]+)", common._key(MAIN_CARD.sub(" ", parsed["event"])))
                    if (pair and frozenset(pair.groups()) == surnames
                            and not NOT_CARD.search(parsed["label"]) and not FIGHT_PART.search(parsed["label"])
                            and not NOT_MAIN.search(parsed["label"])
                            and all(FIGHT_FEED.fullmatch(n) or MAIN_CARD.fullmatch(n) for n in parsed["notes"])):
                        rows.append((rec, parsed))
            hits += [(rec, True, EVENT, "event %s" % parsed["event"]) for rec, parsed in rows]
            # A late guide refresh can provide the first proof that the main broadcast is still on.
            if read_guide or (guide and on_main and whole_card(game)
                              and -(CARD_HOURS + common.PPV_HOURS) * 3600 < ahead < 0):
                programs = _guide_event(guide, streams, key, lo, hi, shows)
            timing = guide and (on_broadcast or on_main) and -GUIDE_AHEAD < ahead <= GUIDE_AHEAD and _open_card(game)
            airings = list(_card_airings(guide, streams, game)) if timing else []
            main = None
            if (on_main or timing) and whole_card(game):
                main = _main_time(game, key, surnames, rows, programs, airings)
                if main and on_main:
                    on_main(game, *main)
            if airings and on_broadcast:
                broadcast = _broadcast(game, main, airings)
                if broadcast:
                    on_broadcast(game, *broadcast)
        for rec, prog in programs:
            if ahead >= 0 or (_feed(rec) in proven and (getattr(prog, "stop", None) or 0) > now.timestamp()):
                hits.append((rec, True, GUIDE, "guide %s" % prog.title))
            if on_program and game.get("timed", True):
                on_program(game, prog)
        here = set()
        if len(teams) == 2 and game.get("timed", True) and ahead <= GUIDE_AHEAD and not game.get("final") \
                and now.timestamp() < base_end(game):
            # A network airs several games at once, a station one of them. Only a guess goes: an event row or a
            # guide naming both teams stands.
            here, other = own_shows(game) if own_shows else (here, set())
            elsewhere = _on_provider(guide or {}, [h[0] for h in hits if not h[1]], game, teams, via) | other
            hits = [h for h in hits if h[1] or via(h[0]) not in elsewhere]
        best = {}
        for hit in hits:
            rec = hit[0]
            k = (str(rec["provider"]), str(rec["stream_id"]))
            if k not in best or (not hit[1], hit[2]) < (not best[k][1], best[k][2]):
                best[k] = hit
        ranked = sorted(best.values(), key=lambda h: (via(h[0]) not in here, not h[1], h[0]["rank"], h[2], h[0]["order"]))
        out[game["key"]] = [{f: rec[f] for f in ("provider", "provider_name", "provider_kind", "stream_id", "name", "group")}
                            | {"why": why, "evidence": evidence} for rec, evidence, _tier, why in ranked]
    return out


@functools.lru_cache(maxsize=65536)
def _program_sides(title, subtitle):
    """((the two sides a program's text names, whether it may name a place instead), ...), subtitle first; () for a
    replay. Kept: every game of an hour is compared with the same programs."""
    if not _live_program(title + " " + subtitle):
        return ()
    found = []
    for text in (subtitle, title):
        sides = _both_women(title + " " + subtitle, _sides(text))
        if sides:
            found.append(([STATE.sub("State", RANKED.sub("", side)) for side in sides], bool(AT_THE.search(text))))
    return tuple(found)


def _names_game(prog, teams):
    """True when a program names these two teams, False when it names two others, None when it does not settle it:
    no teams, a replay, or a name shared by two schools ("Washington" is no proof for Washington State)."""
    said = None
    for sides, place in _program_sides(prog.title, getattr(prog, "subtitle", "") or ""):
        for x, y in (teams, teams[::-1]):
            if all(_same_team(a, b) and _same_school(a, b) for a, b in zip(sides, (x, y))):
                return True
        # One team in common is this game with the other name written differently: a team plays once at a time.
        # Two sets of initials ("PHI @ DAL") may be this game too, and "Quarterfinal at the Rose Bowl" names a place.
        if not place and not re.fullmatch(r"[A-Z]{2,4} [A-Z]{2,4}", " ".join(sides)) and not any(
                common._same_team(" ".join(_plain(a)), " ".join(_plain(b))) for a in sides for b in teams):
            said = False
    return said


def _plain(name):
    return [w for w in _words(name) if w not in SQUAD]


def _same_school(side, team):
    """Not "Washington" for Washington State, nor "Virginia" for West Virginia; "Warriors" is Golden State."""
    short, long = sorted((_words(side), _words(team)), key=len)
    if not short or short[0] not in long:
        return True
    at = long.index(short[0])
    return not (SCHOOL_BEFORE.intersection(long[:at][-1:]) or SCHOOL_AFTER.intersection(long[at + len(short):][:1]))


def other_show(prog, teams):
    """Whether a program is certainly not this game: it names two other teams, or its genres name no sport."""
    said = _names_game(prog, teams)
    return said is False or (said is None and bool(prog.genres) and not SPORT_GENRE.search(common._key(prog.genres)))


def _on_provider(guide, recs, game, teams, via):
    """The streams among recs whose own provider's guide names two other teams half an hour into the game."""
    at, elsewhere = game["start"] + int(common.CLOCK_NEAR.total_seconds()), set()
    for pid, reader in guide.items():
        mine = {}
        for rec in recs:
            if rec["provider"] == pid and rec.get("tvg"):
                mine.setdefault(rec["tvg"], []).append(rec)
        for channel, programs in (reader.programs(list(mine), at, at + 1, fresh_only=True) if mine else {}).items():
            said = [_names_game(p, teams) for p in programs]
            if False in said and True not in said:
                elsewhere.update(map(via, mine.get(channel, [])))
    return elsewhere


def _guide_streams(streams, pid, channel):
    """The provider's streams for a guide program's channel, by the channel id as written. The
    guide index compares ids case-sensitively and the reader was asked only for these exact
    ids, so an exact key is the only correct answer; a case variant belongs to another channel."""
    return streams.by_tvg.get((pid, str(channel)), [])


def _live_program(label):
    """A replay or UHD tag in either the title or subtitle rules out the program."""
    return not (NOT_LIVE.search(label) or UHD.search(common._key(label)))


def _card_name(text):
    return common._key(re.sub(r"\blive\b", " ", MAIN_CARD.sub(" ", text), flags=re.I))


def _pair(name):
    pair = re.fullmatch(r"(.+?) (?:vs?|versus) (.+)", name)
    return frozenset(pair.groups()) if pair else None


def _same_card(name, number, title, subtitle):
    """A card number must agree. Otherwise require the exact name or two exact sides in one field.
    A title and subtitle naming different fights cannot prove a broadcast."""
    name = name[len(number):].strip()
    pair, short = _pair(name), _fight_names(name)
    found = False
    for field in (_card_name(title), _card_name(subtitle)):
        numbered = number and (field == number or field.startswith(number + " "))
        if numbered:
            found = True
            field = field[len(number):].strip()
        if not field:
            continue
        sides = _pair(field)
        if field == name or (sides and sides in (pair, short)):
            if not number:
                found = True
        elif any(w.isdecimal() for w in field.split()) or (sides and name) or (numbered and not sides):
            return False
    return found


def _card_airings(guide, streams, game):
    """A surname or subtitle can prove a card's start without qualifying a new stream.
    Keep the provider's stop only when supplied."""
    name = _card_name(game["title"])
    prefix = re.match(r"([a-z ]+ \d+)\b", name)
    number = prefix[1] if prefix else ""
    key = _fight_names(name) or _event_key(number or name)
    if not key or PROMO.search(game["title"]) or not _live_program(game["title"]):
        return
    start = game["start"]
    near = int(common.CLOCK_NEAR.total_seconds())
    last = start + (near if MAIN_CARD.search(game["title"]) else CARD_HOURS * 3600)
    for pid, reader in guide.items():
        source = getattr(reader, "source", None)
        if isinstance(source, str) and source != f"xmltv-{pid}":
            continue
        for prog in reader.search(" ".join(sorted(key)), streams.tvgs[pid], start, last + 1, 100, fresh_only=True):
            subtitle = getattr(prog, "subtitle", "") or ""
            label = prog.title + " " + subtitle
            if not start <= prog.start <= last or not _same_card(name, number, prog.title, subtitle):
                continue
            for rec in _guide_streams(streams, pid, prog.channel):
                text = " ".join((label, rec["name"], rec["group"]))
                if not _live_program(text) or PROMO.search(text) or card_parts(MAIN_CARD.sub(" ", text)):
                    continue
                stop = getattr(prog, "stop", None)
                supplied = getattr(reader, "has_explicit_stop", None)
                if not stop or stop <= prog.start or (supplied and not supplied(prog)):
                    stop = None
                yield prog.start, stop, bool(MAIN_CARD.search(label))
                break


def _broadcast(game, main, airings):
    """Prefer a labeled main, then a later airing, then the whole card. Ties must agree on both clocks."""
    start = game["start"]
    near = int(common.CLOCK_NEAR.total_seconds())
    main_start = main[0] if main else game.get("main_start") or start
    explicit, later, whole = set(), set(), set()
    labeled_starts = set()
    for when, stop, labeled in airings:
        if labeled:
            labeled_starts.add(when)
        if labeled or when > start + near:
            main_start = max(main_start, when)
        if stop:
            clocks = explicit if labeled else later if when > start + near else whole
            clocks.add((when, stop))
    clocks = explicit or later or whole
    if len(clocks) == 1:
        (when, stop), = clocks
        if explicit:
            # Even without a stop, a second Main Card listing can contradict the first.
            main_start = max(labeled_starts)
            if main_start - min(labeled_starts) > near:
                return
        if stop > main_start:
            return when, stop


def programs_of(reader, channels, game, limit=20):
    """Programs on these guide channels that name both of the game's teams and start within 30 min of it.
    Ask for each team's longest word or its known alias, at most four pairs. The title or subtitle must
    then give both teams."""
    teams = _teams(game)
    if len(teams) != 2:
        return []
    terms = []
    for team in teams:
        words = _words(team)
        word = max(set(words) - SQUAD, key=len, default="")
        if not word:
            return []
        alias = CLUB_NAMES.get(" ".join(words))
        if alias and word in VAGUE:
            word = " ".join(words)    # ask for "Man City", not just "City"
        terms.append((word, alias) if alias else (word,))
    queries = [a + " " + b for a in terms[0] for b in terms[1]]
    near = int(common.CLOCK_NEAR.total_seconds())
    # The index matches prefixes, so "Man City" can return "Manchester City" a second time.
    programs = dict.fromkeys(p for query in queries for p in reader.search(
        query, channels, game["start"] - near, game["start"] + near, limit, fresh_only=True))
    out = []
    for prog in programs:
        if abs(prog.start - game["start"]) <= near and _names_game(prog, teams):
            out.append(prog)
    return out


def _guide(guide, streams, game):
    """programs_of on every provider's guide, mapped to the provider's streams by tvg-id."""
    return [(rec, prog) for pid, reader in guide.items()
            for prog in programs_of(reader, streams.tvgs.get(pid, []), game)
            for rec in _guide_streams(streams, pid, prog.channel)]


def _guide_event(guide, streams, key, lo, hi, shows=None):
    """Programs whose title has every word of a teamless game's event and that start within it (never one of the
    shows around it)."""
    hits = []
    for pid, reader in guide.items():
        for prog in reader.search(" ".join(sorted(key)), streams.tvgs.get(pid, []), lo, hi, 20, fresh_only=True):
            label = prog.title + " " + (getattr(prog, "subtitle", "") or "")
            if (not lo <= prog.start <= hi or not _live_program(label) or not key <= _event_words(prog.title)
                    or shows and shows.search(label)):
                continue
            hits += [(rec, prog) for rec in _guide_streams(streams, pid, prog.channel)]
    return hits


def badge(sources):
    """The kind of the best source: 'fastchannels', 'hdhomerun', 'iptv', or None when there is none."""
    return sources[0]["provider_kind"] if sources else None
