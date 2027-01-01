"""What the Guide page shows. The rows: the coax channels, the enabled channels of Channels DVR and the provider
streams, each with the index (app.guide.index) and channel its programs come from. From them the answers: a page of the
grid, the airings a search finds with every place to watch them, one airing, and the filter bar. For a stream that is
added from the page: the guides it can get and the channels it can be a backup of.

Page requests read only the config, the cached catalogs and the index files. The timer can refresh TV lineup
numbers before preparing rows. Stream URLs never reach a Row, and logins never an answer."""

import collections
import dataclasses
import datetime
import itertools
import logging
import threading
import time
import zlib
from typing import NamedTuple

from app import backups, channels_dvr, guide, logos
from app import config as configmod
from app.backup_groups import picked_streams
from app.guide import dvrguide, eventindex, events, gracenote, index, match, output, xmltv
from app.providers import catalog, tuners

log = logging.getLogger("coax.guide.browse")

MAX_AGE = 60     # seconds before rows are checked again when no file changed: programs end
FIRST_HITS = 400  # programs read from one source for the first airings of a search, then three times as many until a page is full
MAX_HITS = 5000  # the most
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
    group_key: str = ""             # "c:<group>" or "p:<provider>:<group>" with no login in it; "" without a group
    source_name: str = ""           # "coax", the Channels DVR source or the provider
    feed: str = ""                  # coax channels: "<provider> - <group>" of the main stream ("FC" for FastChannels)
    quality: str = ""               # "4k", "fhd", "hd", "sd" or "" when neither the name nor Channels DVR says
    favorite: bool = False
    collections: tuple = ()
    dvr_sources: tuple = ()         # ids of the Channels DVR devices that have it enabled
    dvr_copies: tuple = ()          # coax channels: (device, number, lineup id) of each enabled copy, in lineup order
    provider: str = ""              # streams only, like stream_id
    stream_id: str = ""
    channel_id: int | None = None   # the coax channel, or the one a stream is on
    state: str = ""                 # streams: "added", or "off" when its only coax channels are disabled
    picked: bool = False            # streams: its group is selected
    source: str = ""                # the index source and channel of its programs
    channel: str = ""
    how: str = ""                   # "own" programs, or a station's by "id" or "name", or FastChannels' for the
                                    # station ("fastchannels"); "" without a guide
    station: str = ""               # station, channel_key and countries are for match.same_airing
    channel_key: tuple | None = None
    countries: tuple = ()


class Filters(NamedTuple):
    source: str = ""                # "" for all, "dvr:<device id>" or "provider:<id>"
    collection: str = ""
    favorites: bool = False
    quality: str = ""               # "4k", "fhd" and "hd" keep that or better, "sd" only SD
    all_groups: bool = False
    groups: frozenset = frozenset()  # group keys, or "c" / "p:<provider>" for all of a place: only rows in one
    keep: object = None             # row -> whether the caller may see it (a shared user's grants); None for all


class _Built(NamedTuple):
    config: dict
    stamps: dict
    at: float
    covered: dict
    rows: list
    include_dvr_hidden: bool = False    # export rows keep channels hidden only in Channels DVR; the page's do not
    history_ids: frozenset | None = None

    def same(self, config, stamps, include_dvr_hidden=False, history_ids=None):
        return (self.config is config and self.stamps == stamps
                and self.include_dvr_hidden == include_dvr_hidden and self.history_ids == history_ids)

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
        # Replace each build whole. Boolean keys separate the Guide page from exports that include hidden
        # DVR channels. ("history", visibility) keeps one missing-channel subset per view across lineups.
        self._built = {}
        self._prepared = None             # the index stamps prepare() last built for

    def rows(self, filters, also=""):
        """The rows the filters keep, in page order. The list is the caller's, the rows are shared. A stream on an
        enabled channel is only in the list of its provider, or in any with its key in `also`."""
        kind, _, wanted = filters.source.partition(":")
        out = []
        for row in self._all_rows():
            if row.kind == "stream":
                if not (row.picked or filters.all_groups):
                    continue
                if row.provider != wanted if kind == "provider" else (
                        kind or (row.state == "added" and row.key != also)):
                    continue
            elif kind and (kind != "dvr" or wanted not in row.dvr_sources):
                continue
            if ((filters.collection and filters.collection not in row.collections)
                    or (filters.favorites and not row.favorite) or (filters.quality and row.quality not in _AT_LEAST[filters.quality])
                    or (filters.groups and not _in_groups(row, filters.groups))
                    or (filters.keep and not filters.keep(row))):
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
        every word in the name or number, or in one program of those hours. In a row kept only for its programs, those
        with the words have "hit". limit is 1 to MAX_LIMIT."""
        offset, limit = _page(offset, limit)
        start = min(max(start, 0), _EVER)       # SQLite refuses larger numbers
        stop = start + min(max(hours, 1), MAX_HOURS) * 3600
        rows, words, hits = self.rows(filters), _words(text), {}
        if words:
            rows, hits = _matching(rows, words, start, stop)
        page = rows[offset:offset + limit]
        programs = {source: _read(source, lambda r: r.programs(channels, start, stop)) or {}
                    for source, channels in _by_source(page).items()}
        views = _Views(self._get_config())
        return {"total": len(rows), "offset": offset, "limit": limit, "start": start, "stop": stop, "rows": [
            {**views.row(row), "programs": [
                {**views.program(p), "hit": True} if p in hits.get(row.key, ()) else views.program(p)
                for p in programs.get(row.source, {}).get(row.channel, ())]} for row in page]}

    def own_programs(self, start, stop):
        """{coax channel id: [{"start", "stop", "title"}]} overlapping [start, stop), for the channels with programs
        that are theirs: their own guide, their station's, or FastChannels' for the station. Not a station only
        matched by name. What the Plex matching job compares a channel by (app.guide.plexjob)."""
        rows = [row for row in self._all_rows() if row.kind == "coax" and row.channel_id is not None
                and row.source and row.how in ("own", "id", "fastchannels")]
        programs = {source: _read(source, lambda r: r.programs(channels, start, stop)) or {}
                    for source, channels in _by_source(rows).items()}
        out = {}
        for row in rows:
            found = [{"start": p.start, "stop": p.stop, "title": p.title}
                     for p in programs.get(row.source, {}).get(row.channel, ())]
            if found:
                out[row.channel_id] = found
        return out

    def airings(self, filters, text, offset, limit, since=0):
        """The airings a search finds that have not ended, soonest first, each with the first MAX_PLACES places under
        each heading among the rows the filters keep. limit is 1 to MAX_LIMIT. Merging all that a broad search finds takes
        seconds, so only the first programs are read, enough for this page. "more" says there are others after the
        "total". A page that reaches the total is the last: a source had over MAX_HITS programs, or that is all. "now"
        says when: what has ended since is not in the next page's list. With `since` the offset counts from the first
        airing that starts then or later; the "offset" in the answer is always the one in the whole list."""
        offset, limit = _page(offset, limit)
        words, now = _words(text), int(self._now())
        sources = _by_source(self.rows(filters)) if words else {}
        steps = [FIRST_HITS * 3 ** i for i in range(20)]       # the same for every page, so the total never gets smaller
        steps = [n for n in steps if offset + limit <= n < MAX_HITS] + [MAX_HITS]
        # How far from a program another one can decide what it joins. With several regions that is more (_one_country).
        margin = (10 if len(match.regions(self._get_config())) > 1 else 4) * match.START_SLACK
        for most in steps:
            hits, cut = _first_hits(sources, words, now, most)
            # No entry after the cut starts earlier than this, so what is before it is in the same place in a longer list.
            # One more than the page: it must not look like the last. No more entries than programs: those are counted first.
            sure, last = cut - margin, cut == _EVER or most == MAX_HITS
            if last or sum(since <= p.start < sure for _source, p in hits) > offset + limit:
                airings = _Airings(sources)
                entries = airings.found(hits, words, now)
                if last or sum(since <= e.best.start < sure for e in entries) > offset + limit:
                    break
        if cut < _EVER:     # an entry has all its places only when every start that could join it is before the cut
            entries = [e for e in entries if e.last + match.START_SLACK < cut]
        entries.sort(key=lambda e: e.best.start)
        offset += sum(e.best.start < since for e in entries)
        page = entries[offset:offset + limit]
        own = [{hit: set(carriers) for hit, carriers in e.hits.items()} for e in page]
        airings.fill(page, entries, now)
        views = _Views(self._get_config())
        return {"total": len(entries), "more": cut < _EVER, "now": now, "offset": offset, "limit": limit,
                "items": [views.airing(e, sources, MAX_PLACES, o) for e, o in zip(page, own)]}

    def airing(self, filters, row_key, start, text="", title="", subtitle=""):
        """The airing of the program that starts at `start` on a row, with every place among the rows the filters keep.
        None when there is none (any more). The title and subtitle, as the page has them, tell two at one start apart.
        With the search that found it, it shows what airings() shows: the best of the programs found, not of all."""
        rows = self.rows(filters, also=row_key)     # the page keeps the row of a stream added since its list was loaded
        row = next((r for r in rows if r.key == row_key), None)
        if row is None or not row.source or not 0 <= start < _EVER:
            return None
        found, views = _read(row.source, lambda r: r.near(start, 0, [row.channel])) or (), _Views(self._get_config())
        if title:
            said = {"title": title, "subtitle": subtitle or ""}
            found = [p for p in found if views.program(p).items() >= said.items()]
        if not found:
            return None
        sources, now, words = _by_source(rows), int(self._now()), _words(text)
        program = found[0]
        if len(found) > 1 and words:        # two at one start: the one the search found
            hits = _read(row.source, lambda r: r.search(" ".join(words), [row.channel], start, start + 1, -1)) or ()
            program = next((p for p in found if p in hits), program)
        entry = _Airings(sources).of(row, program, now if program.stop > now else 0, words)
        return views.airing(entry, sources)

    def info(self, keep=None):
        """What the filter bar offers, and when each guide was read. keep: as in Filters."""
        config, rows = self._get_config(), [r for r in self._all_rows() if keep is None or keep(r)]
        logins = guide.Logins(config)
        with_rows = {device for row in rows for device in row.dvr_sources}
        devices, favorites = {}, False
        for data in _dvr_channels(config).values():
            if data.get("enabled", True) and data.get("device") in with_rows:
                devices.setdefault(data["device"], logins.text(data.get("source")) or data["device"])
                favorites = favorites or data.get("favorite") is not None
        providers = [p for p in config.get("providers") or [] if p.get("enabled", True) is not False]
        names = [{"id": str(p.get("id")), "name": logins.text(p.get("name")) or str(p.get("id"))} for p in providers]
        status, configured = index.status(), bool(dvrguide._url(config))
        if "dvr" in status and not dvrguide.stamp(config):
            status["dvr"]["read_at"] = None         # another server's
        guides = [("dvr", "Channels DVR")] if configured else []
        guides += [("xmltv-" + n["id"], n["name"]) for p, n in zip(providers, names)
                   if "xmltv-" + n["id"] in status or _has_xmltv(p)]
        guides += [("xmltv-%s" % x.get("id"), logins.text(x.get("name")) or str(x.get("id")))
                   for x in config.get("xmltv_sources") or [] if x.get("enabled", True) is not False]
        return {
            "zone": str(events._zone(config)), "dvr": {"configured": configured},
            "dvr_sources": [{"id": device, "name": name} for device, name in
                            sorted(devices.items(), key=lambda d: (output._name_key(d[1]), d[0]))],
            "providers": names,
            "groups": _groups(rows),
            "collections": sorted({c for row in rows for c in row.collections}, key=lambda c: (output._name_key(c), c)),
            # Quality also goes by name, so it works without Channels DVR.
            "has": {"favorites": favorites, "qualities": [q for q in QUALITIES if any(
                row.quality in _AT_LEAST[q] for row in rows)]},
            "ages": [{"id": source, "name": name, "read_at": status.get(source, {}).get("read_at"),
                      "error": status.get(source, {}).get("error", "")} for source, name in guides]}

    def watch_info(self, row_key):
        """The Watch dialog's header and feeds of a row: {"name", "logo", "line", "feeds"}, None for an unknown row.
        "line" is where it is from: the source and the group, with no login."""
        row = self.row(row_key)
        if row is None:
            return None
        config = self._get_config()
        logins = guide.Logins(config)
        line = " \u00b7 ".join(part for part in (row.source_name, logins.text(row.group)) if part)
        return {"name": row.name, "logo": logins.link(row.logo), "line": line, "feeds": _feeds(config, row, logins)}

    def watch_target(self, row_key, index=0, ident=None):
        """A feed of a row with the row's "name", None for an unknown row or feed. `ident` names the feed by what it
        is ({"provider", "stream_id"} or {"device", "number"}), found among the row's feeds as they are now: a feed
        moved to another place still plays, one disabled or gone is None. Without it the feed at `index` (an older
        playlist's address)."""
        row = self.row(row_key)
        if row is None or isinstance(index, bool) or not isinstance(index, int) or index < 0:
            return None
        config = self._get_config()
        feeds = _feeds(config, row, guide.Logins(config))
        if ident:
            fields = ("provider", "stream_id") if "provider" in ident else ("device", "number")
            want = tuple(str(ident.get(k) or "") for k in fields)
            if fields[0] == "provider":    # an older link can name the other path to a tuner
                want = tuners.keyer(config)(dict(zip(fields, want)))
            kind = "stream" if fields[0] == "provider" else "dvr"
            found = next((f for f in feeds if f["kind"] == kind and tuple(str(f[k]) for k in fields) == want), None)
            return {**found, "name": row.name} if found else None
        return {**feeds[index], "name": row.name} if index < len(feeds) else None

    def row(self, key):
        """The row with this key, None for an unknown one. A provider stream ("s:<provider>/<stream id>") has a row
        whatever its group and whether it is added, unless its provider is switched off."""
        if not isinstance(key, str) or not key:
            return None
        return next((row for row in self._all_rows() if row.key == key), None)

    def guides(self, row, default, event):
        """The guides a channel made from a stream row can get, [{"label", "guide"}]: the one its programs on the page
        come from, then `default`, the one a new channel gets. With `event`, a stream of an event group: only that.
        An id with a URL or login in it is never offered."""
        config = self._get_config()
        logins = guide.Logins(config)
        default = {key: value if logins.text(value) == value else "" for key, value in default.items()}
        if not default["xmltv_id"]:
            default["xmltv_provider"] = ""
        if event:
            return [{"label": "Event guide", "guide": default}]
        channels = _dvr_channels(config)
        found, supplier = [], channels.get(row.channel) if row.source == "dvr" else None
        names = {}
        for data in ([supplier] if supplier else []) + [d for d in channels.values() if d.get("enabled", True)]:
            names.setdefault(str(data.get("station") or "").strip(), logins.text(data.get("name")))

        def station(sid, note):
            return "Gracenote: %s%s" % (names.get(sid) or "station " + sid, note)
        if row.source == "xmltv-" + row.provider:
            if logins.text(row.channel) == row.channel:
                found.append(("Provider guide (XMLTV)", {
                    "mode": "xmltv", "station_id": "", "xmltv_id": row.channel, "xmltv_provider": row.provider}))
        elif supplier:
            sid = str(supplier.get("station") or "").strip()
            found.append((station(sid, " (matched by name)" if row.how == "name" else ""), {
                "mode": "gracenote", "station_id": sid, "xmltv_id": "", "xmltv_provider": ""}))
        if default["station_id"]:
            label = station(default["station_id"], "" if default["station_id"] in names else " (from the provider)")
        elif row.source == "events":        # coax writes it for a channel without a guide (events.lineup_events)
            label = "Event guide (from the stream's name)"
        else:
            label = "Gracenote, no station yet (Auto-match can find one)"
        if default not in [g for _label, g in found]:
            found.append((label, default))
        return [{"label": label, "guide": g} for label, g in found]

    def backup_targets(self, row):
        """The channels a stream row can be a backup of, [{"id", "number", "name", "reason"}]: those that look like the
        same channel first, with the reason, then the rest by number. Without those that have it, are turned off,
        or are hidden because their providers or lineups are switched off."""
        config, entry = self._get_config(), self._catalog(row.provider)
        logins, off = guide.Logins(config), output.off_providers(config)
        numbers = {r.channel_id: r.number for r in self._all_rows() if r.kind == "coax"}    # as the page shows them
        hidden_tv_only = output.hidden_tv_only_ids(config)
        channels, likely = [], {}
        for ch in config.get("channels") or []:
            on = streams_on_channels({"channels": [ch]}, {row.provider: entry})
            if (output.listed(config, ch, off) and not configmod.lineups_off(config, ch)
                    and str(ch.get("id")) not in hidden_tv_only
                    and (row.provider, row.stream_id) not in on):
                name, g = channel_name(ch, logins), ch.get("guide") or {}
                channels.append({"id": ch["id"], "number": numbers.get(ch["id"], str(ch.get("number") or "")),
                                 "name": name, "_channel": ch, "_d": backups.describe(name),
                                 "_tvg": backups.tvg_key(g.get("xmltv_id")), "_station": g.get("station_id")})
        channels.sort(key=lambda c: (output._num_key(c["number"]), output._name_key(c["name"]), c["id"]))
        if row.station:
            likely = {c["id"]: (c, backups.STATION_WHY) for c in channels if c["_station"] == row.station}
        stream = (entry["by_id"].get(row.stream_id) if entry else None) or {}
        for c, why, _sure, _best in [] if backups.FAST.search(row.group) else backups.find_backups(
                [row.name], {backups.tvg_key(stream.get("tvg_id"))}, set(likely), channels):
            likely[c["id"]] = c, why
        def lookup(pid, sid):
            return (self._catalog(pid) or {}).get("by_id", {}).get(sid)

        candidate = None
        if likely and entry:
            provider = next((p for p in config["providers"] if p["id"] == row.provider), {})
            allowed = match.regions(config)
            candidate = backups.review_candidate(entry, row.provider, row.stream_id,
                                                 lambda peers: picked_streams(provider, peers, allowed))
        if candidate:
            index = backups.Candidates({}, config["providers"], lookup)
            for cid, (c, why) in list(likely.items()):
                channel = c["_channel"]
                reason = backups.review_reason(channel, index.primary(channel), candidate, why)
                if reason:
                    likely.pop(cid)
                    likely[cid] = c, reason
        rest = [(c, "") for c in channels if c["id"] not in likely]
        return [{"id": c["id"], "number": c["number"], "name": c["name"], "reason": why}
                for c, why in [*likely.values(), *rest]]

    def programmes(self, lineup_id, start, stop, include_dvr_hidden=True, cfg=None):
        """{coax channel id: [Program, ...]} of programs overlapping [start, stop) for each coax channel in the
        lineup that has a programme source and at least one programme in the window. Channels with zero programmes
        are absent (omit-empty). Raises KeyError for an unknown lineup (propagated from listed_channels).

        An export (the livetv and client API EPG callers): a channel listed in the lineup keeps its programmes even when
        its only Channels DVR copy is turned off there, so include_dvr_hidden defaults True; the Guide page asks
        for rows without them."""
        cfg = cfg if cfg is not None else self._get_config()
        listed = {ch["id"] for ch in output.listed_channels(cfg, lineup_id)}
        ch_names = {ch.get("id"): ch.get("name") or "" for ch in cfg.get("channels") or []}
        # A cold build can cross a second boundary during a one-second live lookup.
        past = start < int(self._now())
        live = self._all_rows(include_dvr_hidden=include_dvr_hidden, config=cfg)
        rows = [row for row in live if row.kind == "coax" and row.channel_id in listed]
        # Build once for all missing sources across lineups. Never replace a live source.
        if past and any(not row.source for row in rows):
            missing = frozenset(row.channel_id for row in live if row.kind == "coax" and not row.source)
            rows.extend(row for row in self._all_rows(include_dvr_hidden, cfg, history_ids=missing)
                        if row.channel_id in listed)
        # Group coax channel_ids by their (source, channel) index key — one Reader.programs call per group.
        groups = {}
        for row in rows:
            if row.source and row.channel:
                groups.setdefault((row.source, row.channel), []).append(row)
        now = int(self._now())
        out = {}
        for (source, channel), group_rows in groups.items():
            if source == "dvr":
                # The export must come from THIS configured DVR: if the index file was
                # replaced (another server) after the rows were built, reading it under
                # the old server's channel keys would publish the wrong listings.
                def _read_dvr(r, ch=channel):
                    return r.programs([ch], start, stop) if dvrguide.is_of(r.origin, cfg) else None
                result = _read(source, _read_dvr, now=now)
            else:
                result = _read(source, lambda r, ch=channel: r.programs([ch], start, stop), now=now)
            if result is None:
                continue
            programs_for_channel = result.get(channel, [])
            for row in group_rows:
                if source == "dvr":
                    ch_name = ch_names.get(row.channel_id, "")
                    keys = match.name_keys([row.name, ch_name])
                    progs = [p for p in programs_for_channel
                             if not match.is_filler_keys(p.title, keys, p.subtitle)]
                else:
                    progs = list(programs_for_channel)
                if progs:
                    out[row.channel_id] = progs
        return out

    def catalog_stamps(self):
        """A sorted tuple of ((provider id), catalog stamp) for every provider switched on: the
        catalog half of _inputs' stamps, read-only for callers that key a cache on what the rows
        are read from (livetv's programmes cache key). A stamp is the CatalogCache entry's file
        stamp (None without a catalog). No rows are built and no programmes logic runs."""
        _config, stamps, _entries = self._inputs()
        return tuple(sorted((pid, stamps.get(("catalog", pid))) for pid in _providers_on(_config) if ("catalog", pid) in stamps))

    def prepare(self):
        """Build the rows again when an index was replaced since: for a timer, so the next request finds them ready. Does
        nothing before the first request has built them: the page may never be opened. The timer fetches missing
        TV numbers outside the build lock. A config change and programs that ended wait for the next request. The
        index of a source that was just switched on counts as new."""
        with self._lock:
            if not self._built:
                return
            built = self._built.get(False) or next(iter(self._built.values()))
        config = self._get_config()
        output.prepare_tv_numbers(config)
        stamps = _index_stamps(config)
        # Union of keys: a source removed (disabled) must count as changed too, or the
        # stamp mismatch never converges and the tick re-stats forever without rebuilding.
        _index_keys = {k for k in built.stamps
                       if isinstance(k, str) and (k in ("dvr", "events", "tv-lineups") or k.startswith("xmltv-"))}
        _sources = set(stamps) | _index_keys
        # A removed source (disabled/deleted) counts as changed even when its stamp was
        # None; a merely added source with no index yet does not (value compare covers it
        # once a file lands, and _prepared convergence below handles the rest).
        _changed = stamps != self._prepared and (
            any(built.stamps.get(source) != stamps.get(source) for source in _sources)
            or bool(_index_keys - set(stamps)))
        if _changed:
            self._all_rows()
            self._prepared = stamps   # only once the build landed: a failed build retries next tick

    def _all_rows(self, include_dvr_hidden=False, config=None, history_ids=None):
        history = history_ids is not None
        slot = ("history", include_dvr_hidden) if history else bool(include_dvr_hidden)
        built = self._built.get(slot)
        config, stamps, _entries = self._inputs(config)
        if built and built.same(config, stamps, include_dvr_hidden, history_ids) and built.fresh(self._now()):
            return built.rows
        with self._lock:
            config, stamps, entries = self._inputs(config)     # again: another request may have built them meanwhile
            built, now = self._built.get(slot), self._now()
            same = built is not None and built.same(config, stamps, include_dvr_hidden, history_ids)
            if same and built.fresh(now):
                return built.rows
            covered = _Covered(stamps, now - index.KEEP_BEFORE if history else now)
            if same and all(covered[source] == channels for source, channels in built.covered.items()):
                rows = built.rows       # no channel ran out of programs since
            elif history:
                rows = _build(config, entries, covered, include_dvr_hidden, history_ids=history_ids)
            else:
                rows = _build(config, entries, covered, include_dvr_hidden)
            self._built[slot] = _Built(config, stamps, now, covered, rows, include_dvr_hidden, history_ids)
            return rows

    def _inputs(self, config=None):
        """(config, the stamp of every file the rows are read from, the catalogs of the providers switched on). Stamps
        are taken before the files are read: one replaced during a build makes the next request build again.
        A caller with its own snapshot (programmes()) passes it so membership and rows come from one config."""
        config = config if config is not None else self._get_config()
        entries = {pid: self._catalog(pid) for pid in _providers_on(config)}
        stamps = _index_stamps(config)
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


def _first_hits(sources, words, now, most):
    """([(source, program)] of the first `most` programs of each source that a search finds, the start before which they
    are complete). Those from there on are left out."""
    hits, cut = [], _EVER
    for source, channels in sources.items():
        found = _read(source, lambda r: r.search(" ".join(words), channels, now, _EVER, most + 1)) or []
        if len(found) > most:
            cut = min(cut, found[-1].start)
        hits += [(source, p) for p in found]
    return [h for h in hits if h[1].start < cut], cut


def _matching(rows, words, start, stop):
    """(the rows a search keeps, {row key: the programs it found} for those that have the words only in a program)"""
    folded = [_fold(w) for w in words]
    keep, others, hits = set(), [], {}
    for row in rows:
        text = _fold("%s %s" % (row.name, row.number))
        if all(w in text for w in folded):
            keep.add(row.key)
        else:
            others.append(row)
    for source, channels in _by_source(others).items():
        found = set(_read(source, lambda r: r.search(" ".join(words), channels, start, stop, -1)) or ())     # -1: all
        for channel in {p.channel for p in found}:
            hits.update((row.key, found) for _position, row in channels[channel])
    return [row for row in rows if row.key in keep or row.key in hits], hits


# What match.same_airing compares: a program as one row has it.
_Member = collections.namedtuple("_Member", "start title subtitle program_id station channel_key countries episode")


def _carrier(position, row):
    """What tells the rows of one index channel apart: (station, channel key, countries, position). The position is only
    for a row without a station and channel key, which is like no other row."""
    return row.station, row.channel_key, row.countries, None if row.station or row.channel_key is not None else position


def _episode_for_match(hit):
    # DVR numbering is for XMLTV export. It may use different season splits from provider listings.
    source, program = hit
    return "" if source == dvrguide.SOURCE else program.episode


class _Entry:
    """Programs that are one airing. Those that name an episode or a game start within START_SLACK of each other, or all
    of them in an entry where none does. Every other one starts within START_SLACK of one that does."""

    def __init__(self, order=0):
        self.order = order
        self.start, self.last = _EVER, -_EVER       # the first and last start of the programs above
        self.hits = {}          # {(source, program): the carriers of the rows that are its places}
        self.named = False      # one names an episode or a game
        self.said = {}          # {program id, or the subtitle without one: the subtitles with it that say something}
        self.ids = {}           # {program id: the subtitles with it that say something}
        self.episodes = set()   # the episode numbers of the programs (index.episode_number)
        self.best = None        # the program it shows
        self.shown = None       # (source, program) of it, one of hits
        self.first = ()         # start and row position of the first program that may be shown

    def agrees(self, other):
        """No episode or game of two entries is another one. With one program id, two subtitles are one program. Two
        program ids are two programs, unless their subtitles say the same (match.same_airing). Two episode numbers that
        differ are two episodes."""
        return not any(match.other_episode(a, b) for a in self.episodes for b in other.episodes) and all(match.agree(mine | other.said.get(key, set()), theirs | self.said.get(their_key, set()))
                   for key, mine in self.said.items() for their_key, theirs in other.said.items()) and all(
            key == their_key or any(match.same_subtitle(a, b) for a in mine | other.ids.get(key, set())
                                    for b in theirs | self.ids.get(their_key, set()))
            for key, mine in self.ids.items() for their_key, theirs in other.ids.items())

    def takes(self, other):
        """Two entries can be one: they agree, and no start is too far from another."""
        return max(self.last, other.last) - min(self.start, other.start) <= match.START_SLACK and self.agrees(other)

    def add(self, hit, carriers):
        program = hit[1]
        self.hits.setdefault(hit, {}).update(dict.fromkeys(carriers))
        if match.says(program.subtitle):
            self.said.setdefault(program.program_id or program.subtitle, set()).add(program.subtitle)
        if program.program_id:
            self.ids.setdefault(program.program_id, set()).update([program.subtitle] * match.says(program.subtitle))
        episode = _episode_for_match(hit)
        if episode:
            self.episodes.add(episode)
        named = match.names(program.subtitle)
        self.named = self.named or named
        if named or not self.named:
            self.start, self.last = min(self.start, program.start), max(self.last, program.start)

    def join(self, other):
        for hit, carriers in other.hits.items():
            self.add(hit, carriers)


def _one(hit, carriers, order=0):
    entry = _Entry(order)
    entry.add(hit, carriers)
    return entry


class _Under:
    """Entries by the keys of their programs, to find the one a program is the same airing as."""

    def __init__(self, keys):
        self._keys = keys       # gives the _Keys of a hit
        # (key, start // START_SLACK): {(entry, member, carriers on its guide): the first two index channels with it}
        self._at = collections.defaultdict(dict)

    def add(self, entry, one, text=True, place=True, only=None):
        """Find entry by the programs of one, or by those in `only`."""
        for hit, carriers in one.hits.items():
            if only is not None and hit not in only:
                continue
            at, slot, keys = (hit[0], hit[1].channel), hit[1].start // match.START_SLACK, self._keys(hit)
            places = [(len(keys.places), keys.places[c]) for c in carriers] if place else []
            for shared, own in [(0, keys.text)] * text + places:
                for key, member in own.items():
                    channels = self._at[key, slot].setdefault((entry, member, shared), [])
                    if len(channels) < 2 and at not in channels:
                        channels.append(at)

    def find(self, one, takes=lambda entry: True, text=True, place=True):
        """The entry that a program of one fits best, by what it says (text) or by its station or channel key (place).
        What a program says comes first, then the station, then the channel key. A guide with few stations comes before
        one that many share. Programs of one index channel do not count: they are two, or one listed twice."""
        best, found = None, None
        for hit, carriers in one.hits.items():
            at, slot, keys = (hit[0], hit[1].channel), hit[1].start // match.START_SLACK, self._keys(hit)
            for own in [keys.text] * text + [keys.places[c] for c in carriers] * place:
                for key, member in own.items():
                    for near in (slot - 1, slot, slot + 1):
                        for (entry, theirs, shared), channels in self._at.get((key, near), {}).items():
                            rank = key[0] == "channel", shared, entry.order
                            if ((best is None or rank < best) and channels != [at]
                                    and match.same_airing(theirs, member) and takes(entry)):
                                best, found = rank, entry
        return found


class _Keys:
    """A program by what finds it: {key: member} for what it says, and the same for each carrier. Two members that are
    the same airing have a key in common, so only members under one key are compared."""

    def __init__(self, hit, carriers):
        program, episode = hit[1], _episode_for_match(hit)

        def member(*place):
            return _Member(program.start, program.title, program.subtitle, program.program_id, *place, episode)

        self.text, self.places = {}, {}
        title, subtitle = match._plain(program.title), match._plain(program.subtitle)
        if program.program_id:
            self.text["id", program.program_id] = member("", None, ())
        if title and match.says(program.subtitle):
            self.text["subtitle", title, subtitle] = member("", None, ())
            game = match.game_key(program.subtitle)
            if game:
                self.text["game", title, game] = member("", None, ())
        for carrier in carriers:
            station, channel_key, _countries, _position = carrier
            keys = self.places[carrier] = {}
            if title and station:
                keys["station", title, station] = member(*carrier[:3])
            if title and channel_key is not None:
                keys["channel", title, channel_key] = member(*carrier[:3])


class _Near:
    """The titles and program ids of some programs, each near the starts it has there. found is {program: the starts it
    was looked up for}, but has the (name, start it was looked up for) that were asked already."""

    def __init__(self, found, slack, but):
        self.slack = slack
        self.names, self.starts, self.asked = set(), set(), set()
        self._at = collections.defaultdict(set)         # (name, start // slack): the starts it is looked up for
        for p, origins in found.items():
            for name in (match._plain(p.title), ("id", p.program_id)):
                new = {o for o in origins if (name, o) not in but} if name not in ("", ("id", "")) else ()
                if new:
                    self.names.add(name)
                    self.starts.add(p.start)
                    self.asked.update((name, o) for o in new)
                    for i in (-1, 0, 1):
                        self._at[name, p.start // slack + i] |= new

    def origins(self, program):
        """The starts that a program is found for."""
        slot = program.start // self.slack
        return (self._at.get((match._plain(program.title), slot), set())
                | self._at.get((("id", program.program_id), slot), set()))


class _Airings:
    """Finds the programs that are one airing. sources is _by_source of the rows.

    Rows with one guide id can be different stations. So beside a program of another index channel a row is a place only
    - with all rows of its guide, when the two programs say the same (program id, subtitle, teams), or
    - with the rows of its own station or channel key, when the other program is on that.
    Another row of the same guide never brings it in. The rows of a program that join no other stay together.

    Which entry a program joins goes by what the programs say and the stations they are on, never by the order of the
    rows, the sources or the starts."""

    def __init__(self, sources):
        self._sources = sources
        self._known = {}            # (source, channel): {carrier: position of its first row}
        self._made = {}             # hit: its _Keys
        self._stations = None       # the Channels DVR channels with a station

    def _carriers(self, hit):
        at = hit[0], hit[1].channel
        if at not in self._known:
            carriers = {}
            for position, row in self._sources[at[0]][at[1]]:
                carriers.setdefault(_carrier(position, row), position)
            self._known[at] = dict(sorted(carriers.items(), key=lambda c: (c[0][0], repr(c[0][1:3]), c[1])))
        return self._known[at]

    def _keys(self, hit):
        if hit not in self._made:
            self._made[hit] = _Keys(hit, self._carriers(hit))
        return self._made[hit]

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
                [(c[0], repr(c[1:3])) for c in self._carriers(hit)], program.title, program.subtitle, hit[0],
                program.channel, program.start)

    def merge(self, hits):
        """The entries of [(source, program)]. Every row of a program is in one entry."""
        hits = dict.fromkeys(sorted(dict.fromkeys(hits), key=self._order))
        self._one_country(hits)
        linked = self._linked(hits)
        named = {hit: self._carriers(hit) for hit in hits if match.names(hit[1].subtitle)}
        groups = self._alike(named)

        # The programs without a name that have the program id of one with it.
        by_id, rest = _Under(self._keys), {}
        for group in groups:
            by_id.add(group, group, place=False)
        for hit in hits:
            if hit not in named:
                one = _one(hit, self._carriers(hit))
                group = by_id.find(one, one.agrees, place=False) if hit[1].program_id else None
                if group:
                    group.join(one)
                else:
                    rest[hit] = []

        # One episode or game written two ways is found by its station.
        entries, named_at = self._settle([one for group in groups for one in self._apart(group, linked)],
                                         text=False, only=named)

        # Every row of the rest on its own: does its station have one with a name? What names nothing never links two.
        for hit, left in rest.items():
            for carrier in self._carriers(hit):
                one = _one(hit, [carrier]) if carrier in linked[hit] else None
                entry = one and named_at.find(one, one.agrees, text=False)
                if entry:
                    entry.join(one)
                else:
                    left.append(carrier)

        # The rows left, among themselves. Two groups that each say something else are not linked by a station: it can
        # be one that a guide in them shares.
        others, single = _Under(self._keys), []
        for group in self._alike({hit: carriers for hit, carriers in rest.items() if carriers}):
            if len(group.hits) > 1:
                self._put(group, entries, None, others, text=False)
            else:
                single.append(group)
        for group in single:
            for one in self._apart(group, linked):
                self._put(one, entries, others.find(one, one.takes, text=False), others, text=False)

        # The rows of a program that joined nothing are together again.
        out, alone = [], {}
        for entry in entries:
            hit = next(iter(entry.hits))
            if len(entry.hits) > 1 or hit not in alone:
                out.append(entry)
                if len(entry.hits) == 1:
                    alone[hit] = entry
            else:
                alone[hit].join(entry)
        return out

    @staticmethod
    def _put(one, entries, entry, under, **how):
        if entry is None:
            entry = _Entry(len(entries))
            entries.append(entry)
        entry.join(one)
        under.add(entry, one, **how)

    def _settle(self, groups, text=True, place=True, only=None):
        """(the groups with those that fit put together, the _Under of them). Again until none fits another: a later
        group can link two earlier ones, and their order is only that of the alphabet."""
        while True:
            found, under = [], _Under(self._keys)
            for one in groups:
                self._put(one, found, under.find(one, one.takes, text, place), under, text=text, place=place, only=only)
            if len(found) == len(groups):
                return found, under
            groups = found

    def _alike(self, hits):
        """Groups of {hit: carriers} by what the programs say. Each says the same as one of another index channel."""
        return self._settle([_one(hit, carriers) for hit, carriers in hits.items()], place=False)[0]

    def _one_country(self, hits):
        """Take the channel key from the rows that can be a channel of two countries ("Cats" beside "US| Cats" and
        "UK| Cats"): they would link the two, or go with the first."""
        def near(key, start):       # all programs of an entry are within three times START_SLACK
            return [(key, start // (3 * match.START_SLACK) + i) for i in (-1, 0, 1)]
        places = [(keys, key, member) for hit in hits for keys in self._keys(hit).places.values()
                  for key, member in keys.items() if key[0] == "channel" and key[2][0] != "call"]
        marked = collections.defaultdict(set)
        for _keys, key, member in places:
            if member.countries:
                for at in near(key, member.start):
                    marked[at].add(member.countries)
        for keys, key, member in places if marked else ():
            can_be = [c for c in marked.get(near(key, member.start)[1], ()) if match.same_country(c, member.countries)]
            if any(not match.same_country(a, b) for a, b in itertools.combinations(can_be, 2)):
                del keys[key]

    def _linked(self, hits):
        """{hit: the carriers that another index channel can have the same station or channel key as}"""
        channels = {}       # key: its index channel, None for several
        for hit in hits:
            at = hit[0], hit[1].channel
            for keys in self._keys(hit).places.values():
                for key in keys:
                    channels[key] = at if channels.get(key, at) == at else None
        return {hit: {c for c, keys in self._keys(hit).places.items() if any(channels[key] is None for key in keys)}
                for hit in hits}

    @staticmethod
    def _apart(group, linked):
        """A group as it can join others by station: whole when its programs say the same, else each carrier alone."""
        if len(group.hits) > 1:
            return [group]
        [(hit, carriers)] = group.hits.items()
        rest = [c for c in carriers if c not in linked[hit]]
        return [_one(hit, some) for some in [[c] for c in carriers if c in linked[hit]] + [rest] * bool(rest)]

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
                    entry.best, entry.shown, rank = program, hit, mine
                entry.first = min(entry.first or (_EVER,), (program.start, position))

    def found(self, hits, words, after):
        """The entries of what a search found, by start and then row order. Programs that it did not find count where
        they decide which rows belong together."""
        words = {w for word in words for w in match._plain(word).split()}

        def elsewhere(hit):     # others with its title need not have the words, and it can join by station
            title = match._plain(hit[1].title).split()
            return (not all(any(t.startswith(w) for t in title) for w in words)
                    and (not match.names(hit[1].subtitle) or len(self._carriers(hit)) > 1))
        asking = [hit for hit in hits if elsewhere(hit)]
        more = self._pool(asking, after)
        entries, hits = self.merge([*hits, *more]), set(hits)
        for entry in entries:
            self._show(entry, hits)
        return sorted((e for e in entries if e.best), key=lambda e: e.first)

    def of(self, row, program, after, words=()):
        """The entry of a row's program, with every place. It shows the best program with the words, if one has them."""
        hit = row.source, program
        carrier = next(_carrier(position, r) for position, r in self._sources[row.source][row.channel] if r is row)
        [entry] = self._around([(hit, carrier)], [hit], after)
        self._show(entry, words and self._with(entry, words) or entry.hits)
        return entry

    def _with(self, entry, words):
        """The hits of an entry that a search for the words finds."""
        channels, starts = collections.defaultdict(set), [p.start for _source, p in entry.hits]
        for source, program in entry.hits:
            channels[source].add(program.channel)
        return entry.hits.keys() & {(source, p) for source, some in channels.items() for p in _read(
            source, lambda r: r.search(" ".join(words), some, min(starts), max(starts) + 1, -1)) or ()}

    def fill(self, page, entries, after):
        """Add to the entries of a page every other program that is the same airing and ends after `after`, whatever
        words it has. What is in one of `entries` stays there. What fits several goes to the first."""
        if not page:
            return
        taken = {(hit, c) for entry in entries for hit, carriers in entry.hits.items() for c in carriers}
        seeds = [next((hit, c) for hit, carriers in e.hits.items() for c in carriers) for e in page]
        around = self._around(seeds, [hit for e in page for hit in e.hits], after)
        for entry, full in zip(page, around):
            free = {hit: [c for c in carriers if (hit, c) not in taken] for hit, carriers in full.hits.items()}
            self._extend(entry, {hit: carriers for hit, carriers in free.items() if carriers})
            taken.update((hit, c) for hit, carriers in entry.hits.items() for c in carriers)

    def _extend(self, entry, more):
        """Add what can be in the entry of {hit: carriers}. A row of them can have fit only through one that is in
        another entry."""
        own = {hit: dict(carriers) for hit, carriers in entry.hits.items()}
        while more:
            trial = _Entry()
            for hit, carriers in own.items():
                trial.add(hit, carriers)
            kept, before = {}, None
            while len(kept) != before:          # again: one can agree only with another that came later
                before = len(kept)
                for hit, carriers in more.items():          # those with a name come first
                    one = _one(hit, carriers)
                    if hit not in kept and (trial.takes(one) if one.named or not trial.named else trial.agrees(one)):
                        trial.add(hit, carriers)
                        kept[hit] = carriers
            named = {hit for hit in trial.hits if match.names(hit[1].subtitle)}
            any_, with_name = _Under(self._keys), _Under(self._keys)
            any_.add(trial, trial)
            with_name.add(trial, trial, only=named or None)
            fits = {}
            for hit, carriers in trial.hits.items():
                under = any_ if hit in named else with_name
                fits[hit] = [c for c in carriers if under.find(_one(hit, [c]))]
            if any(len(fits[hit]) < len(carriers) for hit, carriers in own.items()):
                return          # a row of its own would be beside another station's program
            left = {hit: fits[hit] for hit in kept if fits[hit]}
            if left == more:
                for hit, carriers in more.items():
                    entry.add(hit, carriers)
                return
            more = left

    def _around(self, seeds, hits, after):
        """For each seed (hit, carrier) its entry among all programs that can be one airing with the hits."""
        pool = self._pool(hits, after)
        where = {(hit, c): e for e in self.merge(pool) for hit, carriers in e.hits.items() for c in carriers}
        return [where[seed] for seed in seeds]

    def _pool(self, hits, after):
        """The hits and every program that ends after `after` and can be one airing with them, or with one that can."""
        pool, asked = dict.fromkeys(hits), set()
        found = {p: {p.start} for _source, p in pool}
        while True:         # again for a title or program id that came with what was added
            # That far apart are two that each fit one other. Once for each start of the hits, so that a title many
            # programs have does not lead from one to the next through the day.
            near = _Near(found, 2 * match.START_SLACK, asked)
            if not near.names:
                return pool
            asked |= near.asked
            more = {hit: origins for hit, origins in self._near(near) if hit[1].stop > after}
            pool.update(dict.fromkeys(more))
            found = {}
            for (_source, p), origins in more.items():
                found[p] = found.get(p, set()) | origins

    def _near(self, near):
        """[(hit, the starts it is found for)]"""
        slack, spans = near.slack, []
        for start in sorted(near.starts):
            if spans and start - slack <= spans[-1][1]:
                spans[-1][1] = start + slack
            else:
                spans.append([start - slack, start + slack])

        def fits(title, program_id):
            return match._plain(title) in near.names or ("id", program_id) in near.names
        return [((source, p), origins) for source, channels in self._sources.items()
                for p in _read(source, lambda r: r.starting(spans, channels, fits)) or ()
                if (origins := near.origins(p))]


class _Views:
    """The JSON of rows and airings, without the logins of the providers in the config."""

    _PLACES = {"coax": "yours", "dvr": "dvr", "stream": "providers"}

    def __init__(self, config):
        self._config = config
        self._logins = guide.Logins(config)
        self._channels = {ch.get("id"): ch for ch in config.get("channels") or []}
        self._on = {str(p.get("id")) for p in config.get("providers") or [] if p.get("enabled", True) is not False}
        self._fc = {str(p.get("id")) for p in config.get("providers") or [] if p.get("type") == "fastchannels"}
        self._path = tuners.keyer(config)

    def row(self, row):
        channel = self._channels.get(row.channel_id) if row.kind == "stream" else None
        return {"key": row.key, "kind": row.kind, "name": row.name, "number": row.number,
                "logo": self._logins.link(row.logo), "group": self._logins.text(row.group),
                "source_name": row.source_name, "feed": row.feed, "provider": row.provider, "stream_id": row.stream_id,
                "channel_id": row.channel_id, "fc": row.kind == "stream" and str(row.provider) in self._fc,
                "channel_name": channel_name(channel, self._logins) if channel else "",
                "state": row.state, "how": row.how, "plays": self._plays(row)}

    def _plays(self, row):
        """Whether _feeds gives the row a feed to play, without building them: a page asks it of every place."""
        if row.kind == "dvr":
            return bool(row.dvr_sources)
        if row.kind == "stream":
            return row.provider in self._on
        ch = self._channels.get(row.channel_id) or {}
        return any(not r.get("disabled") and r.get("stream_id") not in (None, "") and self._path(r)[0] in self._on
                   for r in ch.get("streams") or [])

    def program(self, program):
        return {"start": program.start, "stop": program.stop, "title": self._logins.text(program.title),
                "subtitle": self._logins.text(program.subtitle)}

    def airing(self, entry, sources, limit=None, own=None):
        """limit is for the places under each heading; "counts" has them all. "row" is the first row with the program
        that is shown: Browser.airing finds the entry by it, the start and what it says. A place has the start and "said"
        of its own program: another program can be shown after an action, and the page still knows the entry by them. With
        `own`, the hits from before _Airings.fill, "said" is None for the others: those can be in an entry of another page."""
        places = {"yours": [], "dvr": [], "providers": []}
        own, found = entry.hits if own is None else own, []
        for (source, p), carriers in entry.hits.items():
            for position, row in sources[source][p.channel]:
                carrier = _carrier(position, row)
                if carrier in carriers:
                    found.append((carrier not in own.get((source, p), ()), p.start, p.title, p.subtitle, position, row, p))
        rows = {}       # position: (row, its program, whether that is not its own), the first of several
        for other, _start, _title, _subtitle, position, row, p in sorted(found, key=lambda f: f[:5]):
            rows.setdefault(position, (row, p, other))
        for position in sorted(rows):
            places[self._PLACES[rows[position][0].kind]].append(rows[position])
        source, shown = entry.shown
        row = next(row for position, row in sources[source][shown.channel]
                   if _carrier(position, row) in entry.hits[entry.shown])
        return {**self.program(entry.best), "row": row.key, "said": self._said(entry.best),
                "desc": self._logins.text(entry.best.desc), "image": self._logins.link(entry.best.image), "counts": {k: len(v) for k, v in places.items()},
                "places": {k: [{**self.row(row), "start": p.start, "said": None if other else self._said(p)}
                               for row, p, other in v[:limit]] for k, v in places.items()}}

    def _said(self, program):
        """A short mark of the title and subtitle: a row can have two programs at one start."""
        said = self.program(program)
        return zlib.crc32(("%s\n%s" % (said["title"], said["subtitle"])).encode("utf-8", "replace"))


def _feed(index, label, detail, kind, **more):
    return {"index": index, "label": label, "detail": detail, "kind": kind, "provider": "", "stream_id": "",
            "device": "", "number": "", "one_line": False, **more}


def _feeds(config, row, logins):
    """What a row can play, [{"index", "label", "detail", "kind", "provider", "stream_id", "device", "number",
    "one_line"}]. A Channels DVR channel plays through Channels DVR, a provider stream through coax. A coax channel
    plays first as Channels DVR has it, through its first copy in a lineup switched on ("dvr", "one_line" when its
    main stream's provider has one line in all), then on each of its enabled streams on a provider switched on;
    without a copy its main stream comes first. Empty when nothing is left to play."""
    if row.kind == "dvr":
        device = row.dvr_sources[0] if row.dvr_sources else ""
        return [_feed(0, "Default", "Ch %s" % row.number, "dvr", device=device or "", number=row.number)]
    providers = {str(p.get("id")): p for p in config.get("providers") or [] if p.get("enabled", True) is not False}

    def stream_feed(index, pid, sid):
        found = catalog.find_stream(pid, sid) or {}
        sid = str(found.get("stream_id") or sid)
        label = logins.text(providers[pid].get("name")) or pid
        # The quality the page shows for the name ("" when it says none); a fixed word, so one under a login counts.
        quality = _QUALITY_LABELS.get(_quality(str(found.get("name") or "")), "")
        detail = " \u00b7 ".join(part for part in (logins.text(found.get("name")) or "Stream " + sid, quality) if part)
        return _feed(index, label, detail, "stream", provider=pid, stream_id=sid)
    if row.kind == "stream":
        pid, sid = tuners.keyer(config)({"provider": row.provider, "stream_id": row.stream_id})
        return [stream_feed(0, pid, sid)] if pid in providers else []
    ch = next((c for c in config.get("channels") or [] if c.get("id") == row.channel_id), None)
    if ch is None:
        return []
    refs = [(str(r.get("provider")), str(r.get("stream_id"))) for r in tuners.route(config, ch.get("streams"))
            if not r.get("disabled") and str(r.get("provider")) in providers and r.get("stream_id") not in (None, "")]
    out = []
    lineups = {str(lu.get("id")): lu for lu in config.get("lineups") or [] if lu.get("enabled", True) is not False}
    # Through Channels DVR only when coax has a stream to send it: with none, its tune fails too.
    copy = next((c for c in row.dvr_copies if c[2] in lineups and c[1]), None) if refs else None
    if copy:
        device, number, lineup = copy
        kind = events.guide_source(lineups[lineup].get("guide") or "per-channel", ch.get("guide") or {})
        detail = " ".join(part for part in ("Ch " + number, {"gracenote": "Gracenote", "xmltv": "XMLTV"}.get(kind, ""))
                          if part)
        one = _one_line(providers[refs[0][0]])
        out.append(_feed(0, "Default", detail, "dvr", device=device, number=number, one_line=one))
    return out + [stream_feed(len(out) + i, pid, sid) for i, (pid, sid) in enumerate(refs)]


def _one_line(provider):
    """Whether a provider can play one stream at a time in all: its lines switched on together, and its own limit."""
    def count(value):
        try:
            return max(int(value), 0)
        except (TypeError, ValueError):
            return 0
    lines = [count(line.get("max_streams")) for line in provider.get("lines") or []
             if isinstance(line, dict) and line.get("enabled", True)]
    total = None if not lines or 0 in lines else sum(lines)       # None: no limit
    cap = count(provider.get("max_streams"))
    if cap:
        total = cap if total is None else min(total, cap)
    return total == 1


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


def _providers_on(config):
    return [str(p.get("id")) for p in config.get("providers") or [] if p.get("enabled", True) is not False]


def _index_stamps(config):
    """{index source: the stamp of its file, None without one} of what the rows are read from."""
    ids = _providers_on(config) + [str(s.get("id")) for s in config.get("xmltv_sources") or []
                                   if s.get("enabled", True) is not False]
    stamps = {"dvr": dvrguide.stamp(config), "events": _stamp("events"), **{"xmltv-" + i: _stamp("xmltv-" + i) for i in ids}}
    tv = output.tv_only_lineups(config)
    if tv:
        stamps["tv-lineups"] = gracenote.lineup_stamps(tv, gracenote.regions_of(config))
    return stamps


class _Covered(dict):
    """{source: its channels with a program that has not ended}, read on first use; empty for a source without a
    usable index. stamps has the sources that may be read, with None for those without a file."""

    def __init__(self, stamps, now):
        super().__init__()
        self._stamps, self.now = stamps, now
        self._unknown = set()

    def __missing__(self, source):
        found = _read(source, _covered, self.now) if self._stamps.get(source) else None
        if found is None and source in self._stamps:
            self._unknown.add(source)
        self[source] = found or frozenset()
        return self[source]

    def maybe(self, source, channel):
        """Whether the channel has programs, or may have: its source should have an index, but none is usable."""
        return channel in self[source] or source in self._unknown


def _covered(reader):
    """A Reader's covered(), None when the file is damaged. Empty when all programs have ended."""
    found = reader.covered()
    return None if reader.damaged else found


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


def _dvr_channels(config):
    # The origin again: the copy can be replaced by another server's after stamp().
    return (_read("dvr", lambda r: r.channels() if dvrguide.is_of(r.origin, config) else None)
            if dvrguide.stamp(config) else None) or {}


class _Dvr:
    """The channels of the "dvr" index: the enabled ones, coax's own copies by coax channel, and the stations."""

    def __init__(self, config, channels, covered):
        lineups = {channels_dvr.device_id(lu.get("id")): lu for lu in config.get("lineups") or []}
        position = {device: i for i, device in enumerate(lineups)}
        self.others = []                                  # [(key, data)] of the enabled channels that are not coax's
        self.copies = collections.defaultdict(list)       # "coax-<channel id>": [(key, data, lineup)], enabled ones
        self.hidden = set()                               # "coax-<channel id>" with a hidden copy
        self._suppliers = {}                              # station: the first enabled channel with programs for it
        self.fallback = {}                                # station: FastChannels' programs for it (_build)
        enabled = []
        for key, data in sorted(channels.items(), key=lambda kv: (output._num_key(kv[1].get("number")), kv[0])):
            lineup = lineups.get(data.get("device"))
            cid = str(data.get("id"))
            ours = lineup is not None and cid.startswith("coax-")
            if ours and lineup.get("enabled", True) is False:
                continue    # a switched-off lineup's copy, until Channels DVR drops it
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

    def fastchannels(self, station):
        """(source, channel, "fastchannels") of FastChannels' programs for a station, None without: the guide of a
        station Channels DVR has no programs for."""
        found = self.fallback.get(str(station or "").strip())
        return (found[0], found[1], "fastchannels") if found else None


def _fastchannels_stations(config, entries, covered):
    """{station: ("xmltv-<provider id>", XMLTV id)} of the FastChannels streams whose programs coax has, the first
    provider's first. FastChannels' native guide has programs for its channels with a Gracenote station too."""
    found = xmltv.fastchannels_stations(
        config, lambda pid: entries[pid]["by_id"].values() if entries.get(pid) else None,
        lambda pid, tvg_id: tvg_id in covered["xmltv-" + pid])
    return {station: ("xmltv-" + pid, tvg_id) for station, (pid, tvg_id) in found.items()}


def _in_groups(row, groups):
    """A row's group is among `groups`, by its key or by its place: "c" stands for every coax group, "p:<provider>"
    for every group of the provider."""
    if not row.group_key:
        return False
    return row.group_key in groups or ("c" if row.kind == "coax" else "p:" + row.provider) in groups


def _groups(rows):
    """What the Groups filter offers: coax channel groups by name, then each provider's groups in row order."""
    coax, streams = {}, {}
    for row in rows:
        if row.group_key:
            (coax if row.kind == "coax" else streams).setdefault(row.group_key, row)
    return [{"key": key, "name": key[2:], "provider": "", "picked": True}
            for key in sorted(coax, key=lambda k: (output._name_key(k[2:]), k))] + [
        {"key": key, "name": key.split(":", 2)[2], "provider": row.provider, "picked": row.picked}
        for key, row in streams.items()]


QUALITIES = ("4k", "fhd", "hd", "sd")
_AT_LEAST = {"4k": ("4k",), "fhd": ("fhd", "4k"), "hd": ("hd", "fhd", "4k"), "sd": ("sd",)}
_QUALITY_LABELS = {"4k": "4K", "fhd": "FHD", "hd": "HD", "sd": "SD"}
_BY_NAME = {2: "4k", 0: "fhd", 1: "hd", 5: "sd"}      # backups.describe's q


def _quality(name, flags=()):
    """Channels DVR's flag when it gives one, else what the name says. A flagged HD channel keeps the name's 4K or
    FHD."""
    by_name = _BY_NAME.get(backups.describe(name)["q"], "")
    flags = [f for f in flags if f is not None]
    if not flags:
        return by_name
    return (by_name if by_name in ("4k", "fhd") else "hd") if any(flags) else "sd"


def _build(config, entries, covered, include_dvr_hidden=False, history_ids=None):
    dvr = _Dvr(config, _dvr_channels(config), covered["dvr"])
    dvr.fallback = _fastchannels_stations(config, entries, covered)
    allowed, logins = match.regions(config), guide.Logins(config)
    coax = _coax_rows(config, dvr, covered, allowed, logins, include_dvr_hidden, history_ids)
    if history_ids is not None:
        return coax
    rows = _dvr_rows(dvr, covered, allowed, logins) + coax
    rows.sort(key=lambda r: (output._num_key(r.number), output._name_key(r.name), r.key))
    on_channel = streams_on_channels(config, entries)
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
            source_name=logins.text(data.get("source")) or data.get("device") or "",
            quality=_quality(name, [data.get("hd")]),
            favorite=bool(data.get("favorite")),
            collections=tuple(data.get("collections") or ()), dvr_sources=(data.get("device"),),
            source=source, channel=channel, how=how, station=found[0] if found else "",
            channel_key=match.channel_key(name, "", allowed), countries=match.countries(name, "", allowed)))
    return rows


def _coax_rows(config, dvr, covered, allowed, logins, include_dvr_hidden=False, history_ids=None):
    off = output.off_providers(config)
    hidden_tv_only = output.hidden_tv_only_ids(config)
    providers = {str(p.get("id")): p for p in config.get("providers") or []}
    rows = []
    for ch in config.get("channels") or []:
        if history_ids is not None and ch.get("id") not in history_ids:
            continue
        copies = dvr.copies.get("coax-%s" % ch.get("id"), [])
        if not output.listed(config, ch, off) or configmod.lineups_off(config, ch) or (
                not include_dvr_hidden and not copies and "coax-%s" % ch.get("id") in dvr.hidden) \
                or str(ch.get("id")) in hidden_tv_only:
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
        source, channel, how = _coax_programs(config, ch, copies, (main or {}).get("name") or "", event, found, dvr,
                                              covered) or ("", "", "")
        data = [d for _key, d, _lineup in copies]
        provider = providers.get(str(ref.get("provider"))) if ref else None
        # The provider's id when it has no name, as its stream rows say.
        named = provider and ("FC" if provider.get("type") == "fastchannels"
                              else logins.text(provider.get("name")) or str(provider.get("id")))
        feed = " - ".join(part for part in (named, logins.text((main or {}).get("group"))) if part) if provider else ""
        rows.append(Row(
            key="c:%s" % ch.get("id"), kind="coax", name=channel_name(ch, logins),
            number=next((str(d["number"]) for d in data if d.get("number")), str(ch.get("number") or "")),
            logo=logos.of(config, ch) or logos.note(next((d["logo"] for d in data if d.get("logo")), "")), group=group,
            group_key="c:" + logins.text(group) if group else "",
            source_name="coax", feed=feed, quality=_quality(name, [d.get("hd") for d in data]),
            favorite=any(d.get("favorite") for d in data),
            collections=tuple(dict.fromkeys(c for d in data for c in d.get("collections") or ())),
            dvr_sources=tuple(d["device"] for d in data), channel_id=ch.get("id"),
            dvr_copies=tuple((d["device"], str(d.get("number") or ""), str(lineup.get("id")))
                             for _key, d, lineup in copies),
            source=source, channel=channel, how=how, station=station or (found[0] if found else ""),
            channel_key=match.channel_key(*matched, allowed),
            countries=() if blocked else match.countries(name, group, allowed) or (
                match.countries(main.get("name"), main.get("group"), allowed) if main else ())))
    return rows


def _coax_programs(config, ch, copies, name, event, found, dvr, covered):
    """(source, channel, how) of a coax channel's programs, or None: its guide in Channels DVR, then its own in coax
    (station, XMLTV id, event entry), then FastChannels' programs for its station, then a station matched by name if
    Channels DVR has the channel. copies are its enabled ones in Channels DVR, name and event its main stream's name
    and key in the "events" index, found what Stations.find gave."""
    from_events = ("events", event, "own") if event in covered["events"] else None
    tag = events.event_group(config, ch)
    if tag and tag.get("kind") == "teams":     # its own name says the team, not its stream's
        key = eventindex.channel_key(ch.get("id"))
        return ("events", key, "own") if key in covered["events"] else None
    if tag:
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
    # A time with no day: the event entry coax sends when Gracenote placed it, read back from Channels DVR.
    placed = next((("dvr", key, "own") for key, _data, _lineup in copies
                   if key in covered["dvr"] and _placed(config, name, key, covered.now)), None)
    station = dvr.programs(found)
    by_id = station if station and station[2] == "id" else None
    return (by_id or from_xmltv or from_events or placed or dvr.fastchannels(g.get("station_id"))
            or (station if copies else None))


def _placed(config, name, key, now):
    """The copy's one program that has not ended is the game Gracenote placed for the name (events.placed)."""
    if not any(c.isdigit() for c in name):
        return False
    programs = (_read("dvr", lambda r: r.programs([key], now, _EVER, fresh_only=True)) or {}).get(key, [])
    if len(programs) != 1:
        return False
    zone = events._zone(config)
    p = programs[0]
    return events.placed(name, zone, datetime.datetime.fromtimestamp(now, zone),
                         datetime.datetime.fromtimestamp(p.start, datetime.timezone.utc), p.title, p.subtitle)


def channel_name(ch, logins):
    """The name of a coax channel as the page shows it."""
    return logins.text(ch.get("name")) or "Channel %s" % ch.get("id")


def streams_on_channels(config, entries):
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
    provider_name = logins.text(provider.get("name")) or pid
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
            # FastChannels' programs for the stream's own station go ahead of a station matched by name.
            by_station = dvr.programs(found) if group not in event_groups else None
            if group not in event_groups and not (by_station and by_station[2] == "id"):
                by_station = dvr.fastchannels(station) or by_station
            source, channel, how = by_station or ("", "", "")
        state, channel_id = on_channel.get((pid, sid), ("", None))
        groups[group].append(Row(
            key="s:" + key, kind="stream", name=name or "Stream " + sid, logo=stream.get("logo") or "", group=group,
            group_key="p:%s:%s" % (pid, logins.text(group)) if group else "",
            source_name=provider_name, quality=_quality(name),
            provider=pid, stream_id=sid, channel_id=channel_id, state=state, picked=group in selected,
            source=source, channel=channel, how=how, station=station or (found[0] if found else ""),
            channel_key=match.channel_key(name, group, allowed), countries=match.countries(name, group, allowed)))
    rows = []
    for group in sorted(groups, key=lambda g: (output._name_key(g), g)):
        rows += sorted(groups[group], key=lambda r: output._name_key(r.name))
    return rows
