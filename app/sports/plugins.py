"""The sports index's schedule sources and the game enrichers, each in rank order. Adding one is a class here and
one line in SOURCES or ENRICHERS.

A source says what to read; the index reads it (when due, PAUSE apart, a refusing source left alone, failures
kept per day) and builds games from every answer. reads(config, fns, days, ctx) yields Read rows:

  raw     the key its answer is kept under in sports.db's raw table ("espn", "thesportsdb-tv")
  scope   a part of the source ("" for all of it, a JustWatch country)
  day     YYYYMMDD; i is the day's place in its list (0 is today), which decides how often it is read again
  call    () -> the source's answer: a list of source games (app.sports.sources), [] for none, None when it did
          not answer
  split   optional: answer -> {scope: part}, to keep one answer as several scopes (ESPN's leagues)
  age     optional: read again only after this many seconds, instead of the near/far day ages

fns is the function table index.refresh is given (index._default_sources(), or a test's fakes): a source whose
function is missing reads nothing. days is {"eastern": [YYYYMMDD], "utc": [YYYYMMDD]}. ctx gives
fetched(raw, scope, day) (when it was last read, 0 for never), stopped(name) (left alone for this refresh) and
note(name, status) (a status that replaces the one its reads give). enabled(config) is False when the source
cannot run; the Sports page then shows it "off". FIRST: on a first build the index is written once this source's
reads are in, before the others are read. A source's later reads are generated lazily, so they see what the
earlier ones left.
"""

import collections
import logging

log = logging.getLogger("coax.sports.plugins")

JW_FIRST = "US"             # JustWatch's events are read with this country's offers (else the first listed)
JW_LATER = 30               # reads of the other countries' offers in one refresh

Read = collections.namedtuple("Read", "raw scope day i call split age", defaults=(None, None))


class Espn:
    NAME = "espn"
    FIRST = True

    def enabled(self, config):
        return True

    def reads(self, config, fns, days, ctx):
        if "espn" not in fns:
            return
        for i, day in enumerate(days["eastern"]):
            yield Read("espn", "", day, i, lambda day=day: fns["espn"](day), _by_league)


def _by_league(games):
    parts = {}
    for g in games or []:
        parts.setdefault(g.get("league_id") or g.get("league") or "", []).append(g)
    return parts


class JustWatch:
    """The events, the same in every country, from one country on ESPN's schedule; the other countries' offers
    JW_LATER reads a refresh: never read first, then the oldest, near days first."""
    NAME = "justwatch"
    FIRST = False

    def enabled(self, config):
        return True

    def reads(self, config, fns, days, ctx):
        if "justwatch" not in fns:
            return
        countries = []
        if "justwatch_countries" in fns:
            try:
                countries = sorted(fns["justwatch_countries"]() or [], key=lambda c: (c != JW_FIRST, c))
            except Exception as exc:  # noqa: BLE001
                from .index import _error, log
                log.warning("JustWatch country list not read (%s)", _error(exc))
        if not countries:
            ctx.note(self.NAME, "not answered (country list)")
            return
        eastern = days["eastern"]

        def read(c, day, i, age=None):
            return Read("justwatch", c, day, i, lambda: fns["justwatch"](c, day), None, age)

        for i, day in enumerate(eastern):
            yield read(countries[0], day, i)
        from .index import FAR_AGE
        # A read that failed last time goes last: never read, it sorted first at every refresh, and two failures
        # in a row end the source's refresh, so one country that never answers kept every other one unread.
        later = sorted((ctx.failed("justwatch", c, day), ctx.fetched("justwatch", c, day), i, c, day)
                       for i, day in enumerate(eastern) for c in countries[1:])
        for _bad, at, i, c, day in [x for x in later if not x[1] or ctx.now - x[1] >= FAR_AGE][:JW_LATER]:
            if ctx.stopped(self.NAME):
                break
            yield read(c, day, i, FAR_AGE)


class TheSportsDB:
    NAME = "thesportsdb"
    FIRST = False

    @staticmethod
    def _key(config):
        return str(config.get("thesportsdb_key") or "").strip()

    def enabled(self, config):
        return bool(self._key(config))

    def reads(self, config, fns, days, ctx):
        key = self._key(config)
        # After midnight UTC an evening card can still be on, or listed by its local date.
        # A cold cache has no copy of yesterday's UTC schedule to draw from.
        today = days["eastern"][0]
        if today < days["utc"][0] and "sportsdb" in fns:
            yield Read("thesportsdb", "", today, 0, lambda: fns["sportsdb"](key, today))
        for i, day in enumerate(days["utc"]):
            if "sportsdb" in fns:
                yield Read("thesportsdb", "", day, i, lambda day=day: fns["sportsdb"](key, day))
            if "sportsdb_tv" in fns:
                yield Read("thesportsdb-tv", "", day, i, lambda day=day: fns["sportsdb_tv"](key, day))


# Rank: when two sources list one game, the game's key and fields come from the first.
SOURCES = (Espn(), JustWatch(), TheSportsDB())


# ---------------------------------------------------------------- enrichers
#
# An enricher adds facts to games the guide lists. enrich(config, games) -> {game key: {field: value}} over the
# fields below, and never makes a request: it reads what is kept on disk (a guide index, its own cache filled by a
# timer of its own), so the game channel plan can ask it at once, also inside a request. For each field the first
# enricher in ENRICHERS with a value wins.

FIELDS = ("desc", "image", "program_id")


class Gracenote:
    """The game's Gracenote airing in coax's Gracenote guides (app.guide.airings, through app.sports.airings)."""
    NAME = "gracenote"

    def enabled(self, config):
        from . import airings
        return airings.enabled(config)

    def enrich(self, config, games):
        from . import airings
        return airings.find(config, games)


class Schedule:
    """Descriptions, venues and pictures already read with the game's schedule."""
    NAME = "schedule"

    def enabled(self, config):
        return True

    def enrich(self, config, games):
        return {g["key"]: g["details"] for g in games if g.get("details")}


ENRICHERS = (Gracenote(), Schedule())


def enrich(config, games):
    """{game key: {field: value}} from every enricher that can run, first value per field wins. Never raises."""
    out = {}
    for e in ENRICHERS:
        try:
            if not e.enabled(config):
                continue
            found = e.enrich(config, games) or {}
        except Exception:  # noqa: BLE001 - the games keep what the other enrichers give
            log.exception("enricher %s failed", e.NAME)
            continue
        for key, info in found.items():
            mine = out.setdefault(key, {})
            for f in FIELDS:
                if info.get(f) and f not in mine:
                    mine[f] = info[f]
    return {k: v for k, v in out.items() if v}
