"""What the Guide page shows. The rows: the coax channels, the enabled channels of Channels DVR and the provider
streams, each with the index (app.guide.index) and channel its programs come from. From them the answers: a page of the
grid, the airings a search finds with every place to watch them, one airing, and the filter bar.

Reads the config, the cached catalogs and the index files only: no stream is opened and no request is made. Stream
URLs never reach a Row, and logins never an answer."""

import collections
import dataclasses
import datetime
import logging
import threading
import time
from typing import NamedTuple

from app import backups, channels_dvr, guide
from app.guide import dvrguide, events, index, match, output, xmltv
from app.providers import catalog

log = logging.getLogger("coax.guide.browse")

MAX_AGE = 60     # seconds before rows are checked again when no file changed: programs end
MAX_HITS = 5000  # programs read from one source for a search at any time
MAX_LIMIT = 200  # rows or airings in one answer
MAX_PLACES = 20  # under each heading of an airing in a list
MAX_HOURS = 6    # of the grid in one answer
MAX_TEXT = 200   # characters of a search that count

_EVER = 1 << 62  # later than any program


@dataclasses.dataclass(slots=True, eq=False)
class Row:
    """Shared between requests: never changed after the build."""
    key: str                        # "c:<channel id>", "d:<device>/<id>" or "s:<provider>/<stream id>"
    kind: str                       # "coax", "dvr" or "stream"
    name: str
    number: str = ""
    logo: str = ""
    group: str = ""
    source_name: str = ""           # "coax", the Channels DVR source or the provider
    hd: bool = False
    favorite: bool = False
    collections: tuple = ()
    dvr_sources: tuple = ()         # ids of the Channels DVR devices that have it enabled
    provider: str = ""              # streams only, like stream_id
    stream_id: str = ""
    channel_id: int | None = None   # the coax channel, or the one a stream is on
    state: str = ""                 # streams: "added", or "off" when its only coax channels are disabled
    picked: bool = False            # streams: its group is selected
    source: str = ""                # the index source and channel of its programs
    channel: str = ""
    how: str = ""                   # "own" programs, or a station's by "id" or "name"; "" without a guide
    station: str = ""               # station and channel_key are for match.same_airing
    channel_key: tuple | None = None


class Filters(NamedTuple):
    source: str = ""                # "" for all, "dvr:<device id>" or "provider:<id>"
    collection: str = ""
    favorites: bool = False
    hd: bool = False
    all_groups: bool = False


class _Built(NamedTuple):
    config: dict
    stamps: dict
    at: float
    covered: dict
    rows: list

    def same(self, config, stamps):
        return self.config is config and self.stamps == stamps

    def fresh(self, now):
        return 0 <= now - self.at < MAX_AGE


class Browser:
    """get_config gives the current config, which is replaced and never changed in place (ConfigStore.get).
    catalogs is the server's CatalogCache."""

    def __init__(self, get_config, catalogs, now=time.time):
        self._get_config = get_config
        self._catalogs = catalogs
        self._now = now
        self._lock = threading.Lock()     # held for a build
        self._built = None                # replaced whole, so a request never sees half of it

    def rows(self, filters):
        """The rows the filters keep, in page order. The list is the caller's, the rows are shared."""
        kind, _, wanted = filters.source.partition(":")
        out = []
        for row in self._all_rows():
            if row.kind == "stream":
                if not (row.picked or filters.all_groups):
                    continue
                if row.provider != wanted if kind == "provider" else (kind or row.state == "added"):
                    continue
            elif kind and (kind != "dvr" or wanted not in row.dvr_sources):
                continue
            if ((filters.collection and filters.collection not in row.collections)
                    or (filters.favorites and not row.favorite) or (filters.hd and not row.hd)):
                continue
            out.append(row)
        return out

    def start_of(self, day, clock):
        """Unix seconds of a day ("2026-12-06") and time ("15:00") in coax's zone, down to the half hour. An empty day
        is today, an empty time the time it is now. A time the clocks skip gives the next one there is, a time they
        repeat the first. Raises ValueError."""
        zone = events._zone(self._get_config())
        now = datetime.datetime.fromtimestamp(int(self._now()), zone)
        today = now.strftime("%Y-%m-%d")
        if not clock and (day or today) == today:
            return int(now.timestamp()) - now.minute % 30 * 60 - now.second
        wall = datetime.datetime.strptime("%s %s" % (day or today, clock or now.strftime("%H:%M")), "%Y-%m-%d %H:%M")
        wall -= datetime.timedelta(minutes=wall.minute % 30)
        try:
            while True:
                at = wall.replace(tzinfo=zone).timestamp()
                if datetime.datetime.fromtimestamp(at, zone).replace(tzinfo=None) == wall:
                    return int(at)
                wall += datetime.timedelta(minutes=1)
        except (OverflowError, OSError):
            raise ValueError("day out of range") from None

    def grid(self, filters, text, start, hours, offset, limit):
        """A page of rows with their programs in the hours (1 to MAX_HOURS) from start. A search keeps the rows with
        every word in the name or number, or in one program of those hours. limit is 1 to MAX_LIMIT."""
        offset, limit = _page(offset, limit)
        start = min(max(start, 0), _EVER)       # SQLite refuses larger numbers
        stop = start + min(max(hours, 1), MAX_HOURS) * 3600
        rows, words = self.rows(filters), _words(text)
        if words:
            rows = _matching(rows, words, start, stop)
        page = rows[offset:offset + limit]
        programs = {source: _read(source, lambda r: r.programs(channels, start, stop)) or {}
                    for source, channels in _by_source(page).items()}
        views = _Views(self._get_config())
        return {"total": len(rows), "offset": offset, "limit": limit, "start": start, "stop": stop, "rows": [
            {**views.row(row), "programs": [
                views.program(p) for p in programs.get(row.source, {}).get(row.channel, ())]} for row in page]}

    def airings(self, filters, text, offset, limit):
        """The airings a search finds that have not ended, soonest first, each with the first MAX_PLACES places under
        each heading among the rows the filters keep. limit is 1 to MAX_LIMIT. "more" says the list ends early: a source
        had over MAX_HITS programs."""
        offset, limit = _page(offset, limit)
        words, now = _words(text), int(self._now())
        sources = _by_source(self.rows(filters)) if words else {}
        hits, cut = [], _EVER
        for source, channels in sources.items():
            found = _read(source, lambda r: r.search(" ".join(words), channels, now, _EVER, MAX_HITS + 1)) or []
            if len(found) > MAX_HITS:
                cut = min(cut, found[-1].start)     # the source's programs are complete before this start
            hits += [(source, p) for p in found]
        airings = _Airings(sources)
        entries = airings.found([h for h in hits if h[1].start < cut], now)
        if cut < _EVER:     # an entry has all its places only when every start that could join it is before the cut
            entries = [e for e in entries if e.last + match.START_SLACK < cut]
        entries.sort(key=lambda e: e.best.start)
        page = entries[offset:offset + limit]
        airings.fill(page, entries, now)
        views = _Views(self._get_config())
        return {"total": len(entries), "more": cut < _EVER, "offset": offset, "limit": limit,
                "items": [views.airing(e, sources, MAX_PLACES) for e in page]}

    def airing(self, filters, row_key, start):
        """The airing of the program that starts at `start` on a row, with every place among the rows the filters keep.
        None when there is none (any more)."""
        rows = self.rows(filters)
        row = next((r for r in rows if r.key == row_key), None)
        if row is None or not row.source or not 0 <= start < _EVER:
            return None
        found = _read(row.source, lambda r: r.near(start, 0, [row.channel]))
        if not found:
            return None
        sources, now = _by_source(rows), int(self._now())
        airings = _Airings(sources)
        return _Views(self._get_config()).airing(airings.of(row, found[0], now if found[0].stop > now else 0), sources)

    def info(self):
        """What the filter bar offers, and when each guide was read."""
        config, rows = self._get_config(), self._all_rows()
        with_rows = {device for row in rows for device in row.dvr_sources}
        devices, favorites = {}, False
        for data in (_read("dvr", index.Reader.channels) or {}).values():
            if data.get("enabled", True) and data.get("device") in with_rows:
                devices.setdefault(data["device"], data.get("source") or data["device"])
                favorites = favorites or data.get("favorite") is not None
        providers = [p for p in config.get("providers") or [] if p.get("enabled", True) is not False]
        names = [{"id": str(p.get("id")), "name": p.get("name") or str(p.get("id"))} for p in providers]
        status, configured = index.status(), bool(dvrguide._url(config))
        guides = [("dvr", "Channels DVR")] if configured else []
        guides += [("xmltv-" + n["id"], n["name"]) for p, n in zip(providers, names)
                   if "xmltv-" + n["id"] in status or _has_xmltv(p)]
        guides += [("xmltv-%s" % x.get("id"), x.get("name") or str(x.get("id")))
                   for x in config.get("xmltv_sources") or [] if x.get("enabled", True) is not False]
        return {
            "zone": str(events._zone(config)), "dvr": {"configured": configured},
            "dvr_sources": [{"id": device, "name": name} for device, name in
                            sorted(devices.items(), key=lambda d: (output._name_key(d[1]), d[0]))],
            "providers": names,
            "collections": sorted({c for row in rows for c in row.collections}, key=lambda c: (output._name_key(c), c)),
            # HD also goes by name, so it works without Channels DVR.
            "has": {"favorites": favorites, "hd": any(row.hd for row in rows)},
            "ages": [{"id": source, "name": name, "read_at": status.get(source, {}).get("read_at"),
                      "error": status.get(source, {}).get("error", "")} for source, name in guides]}

    def _all_rows(self):
        built = self._built
        config, stamps, _entries = self._inputs()
        if built and built.same(config, stamps) and built.fresh(self._now()):
            return built.rows
        with self._lock:
            config, stamps, entries = self._inputs()     # again: another request may have built them meanwhile
            built, now = self._built, self._now()
            same = built is not None and built.same(config, stamps)
            if same and built.fresh(now):
                return built.rows
            covered = _Covered(stamps, now)
            if same and all(covered[source] == channels for source, channels in built.covered.items()):
                rows = built.rows       # no channel ran out of programs since
            else:
                rows = _build(config, entries, covered)
            self._built = _Built(config, stamps, now, covered, rows)
            return rows

    def _inputs(self):
        """(config, the stamp of every file the rows are read from, the catalogs of the providers switched on). Stamps
        are taken before the files are read: one replaced during a build makes the next request build again."""
        config = self._get_config()
        entries, sources = {}, ["dvr", "events"]
        for provider in config.get("providers") or []:
            if provider.get("enabled", True) is not False:
                pid = str(provider.get("id"))
                entries[pid] = self._catalog(pid)
                sources.append("xmltv-" + pid)
        sources += ["xmltv-%s" % s.get("id") for s in config.get("xmltv_sources") or []]
        stamps = {source: _stamp(source) for source in sources}
        stamps.update({("catalog", pid): entry and entry["stamp"] for pid, entry in entries.items()})
        return config, stamps, entries

    def _catalog(self, pid):
        try:
            return self._catalogs.get(pid)
        except Exception as e:  # noqa: BLE001 - one provider never stops the rest
            log.warning("guide: catalog of %s unreadable (%s)", pid, type(e).__name__)
            return None


# Answers
# ----------------------------------------------------------------------

def _page(offset, limit):
    return max(offset, 0), min(max(limit, 1), MAX_LIMIT)


def _words(text):
    """The words of a search that count, as index.Reader.search takes them. Without NUL and lone surrogates, which
    SQLite refuses: the index would be noted as damaged."""
    text = (text or "")[:MAX_TEXT].encode("utf-8", "replace").decode().replace("\0", " ")
    return [w for w in text.split() if any(c.isalnum() for c in w)]


def _fold(text):
    """Without case and accents, as the index's tokenizer does it."""
    return text.lower() if text.isascii() else match._fold(text).casefold()


def _by_source(rows):
    """{source: {channel: [(position, row)]}} of the rows with programs."""
    out = {}
    for position, row in enumerate(rows):
        if row.source:
            out.setdefault(row.source, {}).setdefault(row.channel, []).append((position, row))
    return out


def _matching(rows, words, start, stop):
    folded = [_fold(w) for w in words]
    keep, others = set(), []
    for row in rows:
        text = _fold("%s %s" % (row.name, row.number))
        if all(w in text for w in folded):
            keep.add(row.key)
        else:
            others.append(row)
    for source, channels in _by_source(others).items():
        found = _read(source, lambda r: r.search(" ".join(words), channels, start, stop, -1)) or ()     # -1: all
        for channel in {p.channel for p in found}:
            keep.update(row.key for _position, row in channels[channel])
    return [row for row in rows if row.key in keep]


# What match.same_airing compares: a program as one row has it.
_Member = collections.namedtuple("_Member", "start title subtitle program_id station channel_key")


def _carrier(position, row):
    """What tells the rows of one index channel apart: (station, channel key, position). The position is only for a row
    with neither, which is like no other row."""
    return row.station, row.channel_key, None if row.station or row.channel_key is not None else position


def _by_text(key):
    """A key of _members for what the program says, not for where it is on."""
    return key[0] not in ("station", "channel")


class _Entry:
    """Programs that are one airing. Those that name its game start within START_SLACK of each other, or all of them in
    an entry without a game. Every other one in an entry with a game starts within START_SLACK of one that names it."""

    def __init__(self, order=0):
        self.order = order
        self.start, self.last = _EVER, -_EVER       # the first and last start of the programs above
        self.hits = {}          # {(source, program): the carriers of the rows that are its places}
        self.games = {}         # {program id, or the subtitle without one: the subtitles with it that name a game}
        self.best = None        # the program it shows
        self.first = ()         # start and row position of the first program that may be shown

    def takes(self, other):
        """Two entries can be one: no start is too far from another, and no game is another one. With one program id,
        two subtitles are one game."""
        if max(self.last, other.last) - min(self.start, other.start) > match.START_SLACK:
            return False
        return all(any(match.same_game(a, b) for a in names | other.games.get(key, set())
                       for b in theirs | self.games.get(their_key, set()))
                   for key, names in self.games.items() for their_key, theirs in other.games.items())

    def add(self, hit, carriers):
        program = hit[1]
        self.hits.setdefault(hit, set()).update(carriers)
        game = match.game_key(program.subtitle)
        if game:
            self.games.setdefault(program.program_id or program.subtitle, set()).add(program.subtitle)
        if game or not self.games:
            self.start, self.last = min(self.start, program.start), max(self.last, program.start)


def _one(hit, carriers):
    entry = _Entry()
    entry.add(hit, carriers)
    return entry


class _Under:
    """Entries by the keys of their programs, to find the one a program is the same airing as."""

    def __init__(self):
        self._at = collections.defaultdict(dict)        # (key, start // START_SLACK): {(entry, member, shared): None}

    def add(self, entry, members, shared):
        """shared: how many carriers the program is on."""
        for key, _c, member in members:
            self._at[key, member.start // match.START_SLACK][entry, member, 0 if _by_text(key) else shared] = None

    def find(self, members, takes=lambda entry: True):
        """The entry that fits best: by station before channel key, by a guide with few stations before one that many
        share, then the first."""
        best, found = None, None
        for key, _c, member in members:
            at = member.start // match.START_SLACK
            for slot in (at - 1, at, at + 1):
                for entry, theirs, shared in self._at.get((key, slot), ()):
                    rank = key[0] == "channel", shared, entry.order
                    if (best is None or rank < best) and match.same_airing(theirs, member) and takes(entry):
                        best, found = rank, entry
        return found


def _members(program, carriers):
    """[(key, carrier, member)] of a program on the rows with these carriers. Two members that are the same airing have
    a key in common, so only members under one key are compared. The carrier is None under a key _by_text."""
    def member(station, channel_key):
        return _Member(program.start, program.title, program.subtitle, program.program_id, station, channel_key)

    out, anyone = [], member("", None)
    if program.program_id:
        out.append((("id", program.program_id), None, anyone))
    title, subtitle = match._plain(program.title), match._plain(program.subtitle)
    if title and subtitle:
        out.append((("subtitle", title, subtitle), None, anyone))
        game = match.game_key(program.subtitle)
        if game:
            out.append((("game", title, game), None, anyone))
    if title:
        for carrier in carriers:
            station, channel_key, _position = carrier
            if station:
                out.append((("station", title, station), carrier, member(station, channel_key)))
            if channel_key is not None:
                out.append((("channel", title, channel_key), carrier, member(station, channel_key)))
    return out


class _Near:
    """The titles and program ids of some hits, each near the starts it has there."""

    def __init__(self, hits, slack, but=()):
        self._slack = slack
        self.names, self.starts, self._at = set(), set(), set()
        for _source, p in hits:
            for name in (match._plain(p.title), ("id", p.program_id)):
                if name not in but and name not in ("", ("id", "")):
                    self.names.add(name)
                    self.starts.add(p.start)
                    self._at.update((name, p.start // slack + i) for i in (-1, 0, 1))

    def has(self, start, title, program_id):
        slot = start // self._slack
        return (match._plain(title), slot) in self._at or (("id", program_id), slot) in self._at


class _Airings:
    """Finds the programs that are one airing. sources is _by_source of the rows.

    Rows with one guide id can be different stations. So a row whose program names no game is a place of a game only
    when the row's own station or channel key is that of a program that names it, or the program ids are equal. Another
    row of the same guide never brings it in. The rows of a program that are no place of a game stay together.

    Which entry a program joins goes by what the programs say and the stations they are on, never by the order of the
    rows, the sources or the starts."""

    def __init__(self, sources):
        self._sources = sources
        self._known = {}            # (source, channel): {carrier: position of its first row}
        self._stations = None       # the Channels DVR channels with a station

    def _carriers(self, hit):
        at = hit[0], hit[1].channel
        if at not in self._known:
            self._known[at] = carriers = {}
            for position, row in self._sources[at[0]][at[1]]:
                carriers.setdefault(_carrier(position, row), position)
        return self._known[at]

    def _gracenote(self, hit):
        if hit[0] != "dvr" or hit[1].program_id:
            return hit[0] == "dvr"
        if self._stations is None:
            channels = _read("dvr", index.Reader.channels) or {}
            self._stations = {key for key, data in channels.items() if data.get("station")}
        return hit[1].channel in self._stations

    def _order(self, hit):
        """Programs with only a title come last. The start only orders programs that are alike."""
        program = hit[1]
        subtitle = match._plain(program.subtitle)
        return (not (subtitle or program.program_id), subtitle, program.program_id, match._plain(program.title),
                sorted((c[0], repr(c[1])) for c in self._carriers(hit)), program.start)

    def merge(self, hits):
        """The entries of [(source, program)]. Every row of a program is in one entry."""
        entries, games, others = [], _Under(), _Under()

        def join(into, under, one, entry):
            if entry is None:
                entry = _Entry(len(into))
                into.append(entry)
            for hit, carriers in one.hits.items():
                entry.add(hit, carriers)
                under.add(entry, _members(hit[1], carriers), len(carriers))

        def members(one, by_text=False):
            return [m for hit, carriers in one.hits.items() for m in _members(hit[1], carriers)
                    if not by_text or _by_text(m[0])]

        named, by_name, rest = [], _Under(), []
        for hit in sorted(dict.fromkeys(hits), key=self._order):
            if match.game_key(hit[1].subtitle):
                one = _one(hit, self._carriers(hit))
                join(named, by_name, one, by_name.find(members(one, True), one.takes))
            else:
                rest.append(hit)
        for one in named:       # then those that a later program links, and one game written two ways on one station
            join(entries, games, one, games.find(members(one), one.takes))
        for hit in rest:
            left = []
            for carrier in self._carriers(hit):
                entry = games.find(_members(hit[1], [carrier]))
                if entry:
                    entry.add(hit, [carrier])
                else:
                    left.append(carrier)
            if left:
                one = _one(hit, left)
                join(entries, others, one, others.find(members(one, True), one.takes)
                     or others.find(members(one), one.takes))
        return entries

    def _show(self, entry, hits):
        """Choose the program the entry shows among these."""
        rank = ()
        for hit, carriers in entry.hits.items():
            if hit in hits:
                program, known = hit[1], self._carriers(hit)
                position = min(known[c] for c in carriers)
                text = len(program.title) + len(program.subtitle) + len(program.desc)
                mine = self._gracenote(hit), text, -position
                if mine > rank:
                    entry.best, rank = program, mine
                entry.first = min(entry.first or (_EVER,), (program.start, position))

    def found(self, hits, after):
        """The entries of what a search found, by start and then row order. The games that its other programs are part
        of count as well, whatever words they have, when they end after `after`."""
        near = _Near((h for h in hits if not match.game_key(h[1].subtitle)), match.START_SLACK)
        games = []
        if near.starts:
            first, last = min(near.starts) - match.START_SLACK, max(near.starts) + match.START_SLACK
            games = [(source, p) for source, channels in self._sources.items()
                     for p in _read(source, lambda r: r.games(first, last, channels, near.has)) or ()
                     if p.stop > after and match.game_key(p.subtitle)]
        entries, hits = self.merge([*hits, *games]), set(hits)
        for entry in entries:
            self._show(entry, hits)
        return sorted((e for e in entries if e.best), key=lambda e: e.first)

    def of(self, row, program, after):
        """The entry of a row's program, with every place."""
        hit = row.source, program
        carrier = next(_carrier(position, r) for position, r in self._sources[row.source][row.channel] if r is row)
        [entry] = self._around([(hit, carrier)], [hit], after)
        self._show(entry, entry.hits)
        return entry

    def fill(self, page, entries, after):
        """Add to the entries of a page every other program that is the same airing and ends after `after`, whatever
        words it has. What is in one of `entries` stays there. What fits several goes to the first."""
        if not page:
            return
        taken = {(hit, c) for entry in entries for hit, carriers in entry.hits.items() for c in carriers}
        seeds = [next((hit, c) for hit, carriers in e.hits.items() for c in carriers) for e in page]
        around = self._around(seeds, [hit for e in page for hit in e.hits], after)
        for entry, full in zip(page, around):
            if bool(entry.games) != bool(full.games):
                continue
            games = _Under()
            for hit, carriers in [*entry.hits.items()]:
                if match.game_key(hit[1].subtitle):
                    games.add(entry, _members(hit[1], carriers), len(carriers))
            for hit, carriers in full.hits.items():         # the games come first
                free = [c for c in carriers if (hit, c) not in taken]
                game = match.game_key(hit[1].subtitle)
                if full.games and not game:
                    free = [c for c in free if games.find(_members(hit[1], [c]))]
                elif not entry.takes(_one(hit, carriers)):
                    continue
                if free:
                    entry.add(hit, free)
                    taken.update((hit, c) for c in free)
                    if game:
                        games.add(entry, _members(hit[1], free), len(free))

    def _around(self, seeds, hits, after):
        """For each seed (hit, carrier) its entry among all programs that can be one airing with the hits."""
        pool, asked = dict.fromkeys(hits), set()
        while True:         # again for a title or program id that came with what was added
            near = _Near(pool, 2 * match.START_SLACK, asked)        # that far apart are two that each fit one game
            if not near.names:
                break
            asked |= near.names
            pool.update(dict.fromkeys(hit for hit in self._near(near) if hit[1].stop > after))
        where = {(hit, c): e for e in self.merge(pool) for hit, carriers in e.hits.items() for c in carriers}
        return [where[seed] for seed in seeds]

    def _near(self, near):
        slack, spans = 2 * match.START_SLACK, []
        for start in sorted(near.starts):
            if spans and start - slack <= spans[-1][1]:
                spans[-1][1] = start + slack
            else:
                spans.append([start - slack, start + slack])

        def fits(title, program_id):
            return match._plain(title) in near.names or ("id", program_id) in near.names
        return [(source, p) for source, channels in self._sources.items()
                for p in _read(source, lambda r: r.starting(spans, channels, fits)) or ()
                if near.has(p.start, p.title, p.program_id)]


class _Views:
    """The JSON of rows and airings, without the logins of the providers in the config."""

    _PLACES = {"coax": "yours", "dvr": "dvr", "stream": "providers"}

    def __init__(self, config):
        self._logins = guide.Logins(config)

    def row(self, row):
        return {"key": row.key, "kind": row.kind, "name": row.name, "number": row.number,
                "logo": self._logins.link(row.logo), "group": row.group, "source_name": row.source_name,
                "provider": row.provider, "stream_id": row.stream_id, "channel_id": row.channel_id,
                "state": row.state, "how": row.how}

    def program(self, program):
        return {"start": program.start, "stop": program.stop, "title": self._logins.text(program.title),
                "subtitle": self._logins.text(program.subtitle)}

    def airing(self, entry, sources, limit=None):
        """limit is for the places under each heading; "counts" has them all."""
        places = {"yours": [], "dvr": [], "providers": []}
        rows = {position: row for (source, p), carriers in entry.hits.items()
                for position, row in sources[source][p.channel] if _carrier(position, row) in carriers}
        for position in sorted(rows):
            places[self._PLACES[rows[position].kind]].append(rows[position])
        return {**self.program(entry.best), "desc": self._logins.text(entry.best.desc),
                "image": self._logins.link(entry.best.image), "counts": {k: len(v) for k, v in places.items()},
                "places": {k: [self.row(row) for row in v[:limit]] for k, v in places.items()}}


def _has_xmltv(provider):
    try:
        return bool(xmltv.provider_xmltv_url(provider))
    except Exception:  # noqa: BLE001 - no server or no line set: nothing can be downloaded
        return False


# Building
# ----------------------------------------------------------------------

def _stamp(source):
    try:
        return index.stamp(source)
    except (OSError, ValueError):       # ValueError: an id that cannot be in a file name has no index
        return None


class _Covered(dict):
    """{source: its channels with a program that has not ended}, read on first use; empty for a source without a
    usable index. stamps has the sources that may be read, with None for those without a file."""

    def __init__(self, stamps, now):
        super().__init__()
        self._stamps, self._now = stamps, now
        self._unknown = set()

    def __missing__(self, source):
        found = _read(source, _covered, self._now) if self._stamps.get(source) else None
        if found is None and source in self._stamps:
            self._unknown.add(source)
        self[source] = found or frozenset()
        return self[source]

    def maybe(self, source, channel):
        """Whether the channel has programs, or may have: its source should have an index, but none is usable."""
        return channel in self[source] or source in self._unknown


def _covered(reader):
    """A Reader's covered(), None when it is empty although the file has programs: damaged, or all have ended."""
    found = reader.covered()
    return found if found or not reader.meta["programs"] else None


def _read(source, what, now=None):
    """The answer of a Reader method for the source, None without a usable index."""
    try:
        reader = index.open_reader(source, now=now)
        if reader is None:
            return None
        with reader:
            return what(reader)
    except Exception as e:  # noqa: BLE001 - one source never stops the rest
        log.warning("guide index %s unreadable: %s", source, index._redact(e))
        return None


class _Dvr:
    """The channels of the "dvr" index: the enabled ones, coax's own copies by coax channel, and the stations."""

    def __init__(self, config, channels, covered):
        lineups = {channels_dvr.device_id(lu.get("id")): lu for lu in config.get("lineups") or []}
        position = {device: i for i, device in enumerate(lineups)}
        self.others = []                                  # [(key, data)] of the enabled channels that are not coax's
        self.copies = collections.defaultdict(list)       # "coax-<channel id>": [(key, data, lineup)], enabled ones
        self.hidden = set()                               # "coax-<channel id>" with a hidden copy
        self._suppliers = {}                              # station: the first enabled channel with programs for it
        enabled = []
        for key, data in sorted(channels.items(), key=lambda kv: (output._num_key(kv[1].get("number")), kv[0])):
            lineup = lineups.get(data.get("device"))
            cid = str(data.get("id"))
            ours = lineup is not None and cid.startswith("coax-")
            if not data.get("enabled", True):
                if ours:
                    self.hidden.add(cid)
                continue
            enabled.append(data)
            if ours:
                self.copies[cid].append((key, data, lineup))
            else:
                self.others.append((key, data))
            if key in covered and data.get("station"):
                self._suppliers.setdefault(str(data["station"]).strip(), key)
        for copies in self.copies.values():
            copies.sort(key=lambda c: position[c[1]["device"]])
        self.stations = match.Stations(enabled)

    def programs(self, found):
        """(source, channel, how) of a station Stations.find gave, None when no channel has programs for it."""
        key = self._suppliers.get(found[0]) if found else None
        return ("dvr", key, found[1]) if key else None


def _is_hd(name, flags=()):
    """Channels DVR's flag when it gives one, else what the name says."""
    flags = [f for f in flags if f is not None]
    return any(flags) if flags else backups.describe(name)["q"] in (0, 1, 2)


def _build(config, entries, covered):
    dvr = _Dvr(config, _read("dvr", index.Reader.channels) or {}, covered["dvr"])
    allowed, logins = match.regions(config), guide.Logins(config)
    rows = _dvr_rows(dvr, covered, allowed, logins) + _coax_rows(config, dvr, covered, allowed, logins)
    rows.sort(key=lambda r: (output._num_key(r.number), output._name_key(r.name), r.key))
    on_channel = _streams_on_channels(config, entries)
    for provider in config.get("providers") or []:
        entry = entries.get(str(provider.get("id")))
        if entry:
            rows += _stream_rows(provider, entry, on_channel, dvr, covered, allowed, logins)
    return rows


def _dvr_rows(dvr, covered, allowed, logins):
    rows = []
    for key, data in dvr.others:
        name = logins.text(data.get("name"))
        own = str(data.get("station") or "").strip()
        found = dvr.stations.find(name, "", own, data.get("call_sign") or "", allowed)
        programs = ("dvr", key, "own") if key in covered["dvr"] else dvr.programs(found)
        source, channel, how = programs or ("", "", "")
        rows.append(Row(
            key="d:" + key, kind="dvr", name=name, number=str(data.get("number") or ""), logo=data.get("logo") or "",
            source_name=data.get("source") or data.get("device") or "", hd=_is_hd(name, [data.get("hd")]),
            favorite=bool(data.get("favorite")),
            collections=tuple(data.get("collections") or ()), dvr_sources=(data.get("device"),),
            source=source, channel=channel, how=how, station=found[0] if found else "",
            channel_key=match.channel_key(name, "", allowed)))
    return rows


def _coax_rows(config, dvr, covered, allowed, logins):
    off = output.off_providers(config)
    rows = []
    for ch in config.get("channels") or []:
        copies = dvr.copies.get("coax-%s" % ch.get("id"), [])
        if not output.listed(ch, off) or (not copies and "coax-%s" % ch.get("id") in dvr.hidden):
            continue
        name, group = logins.text(ch.get("name")), ch.get("group") or ""
        g = ch.get("guide") or {}
        ref = events.main_ref(config, ch)
        main = catalog.find_stream(ref.get("provider"), ref.get("stream_id")) if ref else None
        # coax takes the prefix off the names it saves. The stream still has it.
        blocked = main and not match.marks(main.get("name"), main.get("group")) <= allowed
        matched = ("", "") if blocked else (name, group)
        station = (g.get("station_id") or "").strip()
        call_sign = "" if blocked else g.get("call_sign") or ""
        found = dvr.stations.find(*matched, station, call_sign, allowed)
        event = "%s/%s" % (ref.get("provider"), main.get("stream_id")) if main else ""
        source, channel, how = _coax_programs(config, ch, copies, event, found, dvr, covered) or ("", "", "")
        data = [d for _key, d, _lineup in copies]
        rows.append(Row(
            key="c:%s" % ch.get("id"), kind="coax", name=name or "Channel %s" % ch.get("id"),
            number=next((str(d["number"]) for d in data if d.get("number")), str(ch.get("number") or "")),
            logo=ch.get("logo") or next((d["logo"] for d in data if d.get("logo")), ""), group=group,
            source_name="coax", hd=_is_hd(name, [d.get("hd") for d in data]),
            favorite=any(d.get("favorite") for d in data),
            collections=tuple(dict.fromkeys(c for d in data for c in d.get("collections") or ())),
            dvr_sources=tuple(d["device"] for d in data), channel_id=ch.get("id"),
            source=source, channel=channel, how=how, station=station or (found[0] if found else ""),
            channel_key=match.channel_key(*matched, allowed)))
    return rows


def _coax_programs(config, ch, copies, event, found, dvr, covered):
    """(source, channel, how) of a coax channel's programs, or None: its guide in Channels DVR, then its own in coax
    (station, XMLTV id, event entry), then a station matched by name if Channels DVR has the channel. copies are its
    enabled ones in Channels DVR, event its main stream's key in the "events" index, found what Stations.find gave."""
    from_events = ("events", event, "own") if event in covered["events"] else None
    if events.event_group(config, ch):
        return from_events
    g = ch.get("guide") or {}
    xmltv_id, source = (g.get("xmltv_id") or "").strip(), "xmltv-" + xmltv._channel_provider(ch)
    # Also an id kept only as a hint for Auto-match: it is the provider's own for the stream.
    from_xmltv = (source, xmltv_id, "own") if xmltv_id in covered[source] else None
    for key, data, lineup in copies:
        # Anything else Channels DVR has can be coax's event entry coming back, with its early start or of a game the
        # stream no longer has (events.lineup_events). coax writes one only into XMLTV, for a channel without a guide.
        lineup_guide = lineup.get("guide") or "per-channel"
        sent = events.guide_source(lineup_guide, g)
        if key in covered["dvr"] and (data.get("station") or lineup_guide == "gracenote" or sent == "gracenote"
                                      or (sent == "xmltv" and covered.maybe(source, xmltv_id))):
            return "dvr", key, "own"
    station = dvr.programs(found)
    by_id = station if station and station[2] == "id" else None
    return by_id or from_xmltv or from_events or (station if copies else None)


def _streams_on_channels(config, entries):
    """{(provider id, stream id): ("added" or "off", channel id)}: the first enabled channel a stream is on, else the
    first disabled one."""
    out = {}
    for ch in sorted(config.get("channels") or [], key=lambda ch: not ch.get("enabled", True)):
        state = "added" if ch.get("enabled", True) else "off"
        for ref in ch.get("streams") or []:
            pid, sid = str(ref.get("provider")), str(ref.get("stream_id"))
            entry = entries.get(pid)
            if entry and sid not in entry["by_id"]:      # a ref saved with an id the stream had before
                sid = str((catalog.find_stream(pid, sid) or {}).get("stream_id"))
            out.setdefault((pid, sid), (state, ch.get("id")))
    return out


def _stream_rows(provider, entry, on_channel, dvr, covered, allowed, logins):
    """One provider's streams by group and name. Sorted a group at a time: name keys are large."""
    pid = str(provider.get("id"))
    provider_name = provider.get("name") or pid
    selected = set(provider.get("groups") or [])
    event_groups = selected.intersection(provider.get("event_groups") or {})
    xmltv_source = "xmltv-" + pid
    in_xmltv, in_events = covered[xmltv_source], covered["events"]
    groups = collections.defaultdict(list)
    for sid, stream in entry["by_id"].items():
        if stream.get("stream_id") in (None, ""):
            continue
        name, group = logins.text(stream.get("name")), stream.get("group") or ""
        key = "%s/%s" % (pid, sid)
        tvg_id = stream.get("tvg_id") or ""
        station = str(stream.get("station_id") or "").strip()
        found = dvr.stations.find(name, group, station, "", allowed)
        if tvg_id in in_xmltv and group not in event_groups:
            source, channel, how = xmltv_source, tvg_id, "own"
        elif key in in_events:
            source, channel, how = "events", key, "own"
        else:
            source, channel, how = (group not in event_groups and dvr.programs(found)) or ("", "", "")
        state, channel_id = on_channel.get((pid, sid), ("", None))
        groups[group].append(Row(
            key="s:" + key, kind="stream", name=name or "Stream " + sid, logo=stream.get("logo") or "", group=group,
            source_name=provider_name, hd=_is_hd(name),
            provider=pid, stream_id=sid, channel_id=channel_id, state=state, picked=group in selected,
            source=source, channel=channel, how=how, station=station or (found[0] if found else ""),
            channel_key=match.channel_key(name, group, allowed)))
    rows = []
    for group in sorted(groups, key=lambda g: (output._name_key(g), g)):
        rows += sorted(groups[group], key=lambda r: output._name_key(r.name))
    return rows
