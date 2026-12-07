"""The Guide page's rows: the coax channels, the enabled channels of Channels DVR and the provider streams, each with
the index (app.guide.index) and channel its programs come from.

Reads the config, the cached catalogs and the index files only: no stream is opened and no request is made. Stream
URLs never reach a Row."""

import collections
import dataclasses
import logging
import threading
import time
from typing import NamedTuple

from app import backups, channels_dvr
from app.guide import events, index, match, output, xmltv
from app.providers import catalog

log = logging.getLogger("coax.guide.browse")

MAX_AGE = 60     # seconds before rows are checked again when no file changed: programs end


@dataclasses.dataclass(slots=True, eq=False)
class Row:
    """Shared between requests: never changed after the build."""
    key: str                        # "c:<channel id>", "d:<device>/<id>" or "s:<provider>/<stream id>"
    kind: str                       # "coax", "dvr" or "stream"
    name: str
    number: str = ""
    logo: str = ""
    group: str = ""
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
    allowed = match.regions(config)
    rows = _dvr_rows(dvr, covered, allowed) + _coax_rows(config, dvr, covered, allowed)
    rows.sort(key=lambda r: (output._num_key(r.number), output._name_key(r.name), r.key))
    on_channel = _streams_on_channels(config, entries)
    for provider in config.get("providers") or []:
        entry = entries.get(str(provider.get("id")))
        if entry:
            rows += _stream_rows(provider, entry, on_channel, dvr, covered, allowed)
    return rows


def _dvr_rows(dvr, covered, allowed):
    rows = []
    for key, data in dvr.others:
        name = data.get("name") or ""
        own = str(data.get("station") or "").strip()
        found = dvr.stations.find(name, "", own, data.get("call_sign") or "", allowed)
        programs = ("dvr", key, "own") if key in covered["dvr"] else dvr.programs(found)
        source, channel, how = programs or ("", "", "")
        rows.append(Row(
            key="d:" + key, kind="dvr", name=name, number=str(data.get("number") or ""), logo=data.get("logo") or "",
            hd=_is_hd(name, [data.get("hd")]), favorite=bool(data.get("favorite")),
            collections=tuple(data.get("collections") or ()), dvr_sources=(data.get("device"),),
            source=source, channel=channel, how=how, station=found[0] if found else "",
            channel_key=match.channel_key(name, "", allowed)))
    return rows


def _coax_rows(config, dvr, covered, allowed):
    off = output.off_providers(config)
    rows = []
    for ch in config.get("channels") or []:
        copies = dvr.copies.get("coax-%s" % ch.get("id"), [])
        if not output.listed(ch, off) or (not copies and "coax-%s" % ch.get("id") in dvr.hidden):
            continue
        name, group = ch.get("name") or "", ch.get("group") or ""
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
            key="c:%s" % ch.get("id"), kind="coax", name=name,
            number=next((str(d["number"]) for d in data if d.get("number")), str(ch.get("number") or "")),
            logo=ch.get("logo") or next((d["logo"] for d in data if d.get("logo")), ""), group=group,
            hd=_is_hd(name, [d.get("hd") for d in data]), favorite=any(d.get("favorite") for d in data),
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


def _stream_rows(provider, entry, on_channel, dvr, covered, allowed):
    """One provider's streams by group and name. Sorted a group at a time: name keys are large."""
    pid = str(provider.get("id"))
    selected = set(provider.get("groups") or [])
    event_groups = selected.intersection(provider.get("event_groups") or {})
    xmltv_source = "xmltv-" + pid
    in_xmltv, in_events = covered[xmltv_source], covered["events"]
    groups = collections.defaultdict(list)
    for sid, stream in entry["by_id"].items():
        if stream.get("stream_id") in (None, ""):
            continue
        name, group = stream.get("name") or "", stream.get("group") or ""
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
            key="s:" + key, kind="stream", name=name, logo=stream.get("logo") or "", group=group, hd=_is_hd(name),
            provider=pid, stream_id=sid, channel_id=channel_id, state=state, picked=group in selected,
            source=source, channel=channel, how=how, station=station or (found[0] if found else ""),
            channel_key=match.channel_key(name, group, allowed)))
    rows = []
    for group in sorted(groups, key=lambda g: (output._name_key(g), g)):
        rows += sorted(groups[group], key=lambda r: output._name_key(r.name))
    return rows
