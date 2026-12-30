"""The "dvr" guide source: every channel of Channels DVR and the programs of the enabled ones, read in the background.

read() is the only reader of /devices/<device id>/guide: one device and one day at a time, with GET requests only, and
never /devices/ANY/guide. Timer runs it every 4 hours, or 15 minutes after a read that failed or gave no program, and
rebuilds the "events" index (app.guide.eventindex) every hour and after a provider refresh, also during a read. After a
new index it has the rows of an opened Guide page built (Browser.prepare). When an empty XMLTV station gains identified airings,
Timer requests a full guide refresh. A lineup that fails to publish retries on a later DVR read."""

from contextlib import contextmanager
import functools
import hashlib
import logging
import threading
import time
import urllib.parse

import requests

from app import channels_dvr, guide
from app.guide import eventindex, index, match

log = logging.getLogger("coax.guide.dvrguide")

SOURCE = "dvr"
DAY = 86400
TIMEOUT = 30            # seconds for one answer, at most about a megabyte
CHECK_SECONDS = 60
RETRY_SECONDS = 15 * 60
EVENTS_SECONDS = 3600


def read(config, call=channels_dvr._call, now=None, between=None):
    """Read the Channels DVR guide into the "dvr" index. Returns the program count. Any failure raises and leaves the
    old index in place. between() is called after each day: all of them can take minutes."""
    now = int(time.time() if now is None else now)
    answer = call(config, "GET", "/devices", timeout=TIMEOUT)
    devices = [d for d in _list(answer, "/devices") if d.get("DeviceID")]
    if answer and not devices:          # an empty list is a server without a source, this is not
        raise ValueError("Channels DVR answered /devices without a device")
    members = _collections(config, call)
    kept = _kept_collections(config) if members is None else None
    # Without the field anywhere, nothing says which channels are favorites.
    favorites = any("Favorite" in ch for device in devices for ch in device.get("Channels") or [])
    empty = True        # no channel is enabled
    with index.Writer(SOURCE, now=now, logins=guide.Logins(config), origin=_origin(config)) as writer:
        for device in devices:
            channels = _channels(device, members or {}, favorites)
            if kept is not None:        # not read this time: the copy's lists stay
                for data in channels.values():
                    data["collections"] = kept.get(_key(data), [])
            enabled = {cid: data for cid, data in channels.items() if data["enabled"]}
            if enabled:
                empty = False
                _programs(config, call, now, str(device["DeviceID"]), enabled, writer, between)
            for data in channels.values():      # after the programs: the call signs come with them
                writer.channel(_key(data), data)
        return writer.commit(empty)


def _list(answer, path):
    """The objects in an answer. Channels DVR sends null for an empty list."""
    if answer is None:
        return []
    if not isinstance(answer, list):
        raise ValueError("Channels DVR did not answer %s with a list" % path)
    return [item for item in answer if isinstance(item, dict)]


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _key(data):
    return "%s/%s" % (data["device"], data["id"])


def _error(exc):
    """Error text without any address, Channels DVR's own included. The page shows it."""
    if isinstance(exc, channels_dvr.DvrError) and isinstance(exc.__context__, requests.RequestException):
        return "could not reach Channels DVR: " + index.error_text(exc.__context__)
    text, name = index.error_text(exc), type(exc).__name__
    return text if text == name or isinstance(exc, (channels_dvr.DvrError, ValueError, index.NoRoom)) else "%s: %s" % (name, text)


def _collections(config, call):
    """{channel id: [names of the collections that list it]}. None when they cannot be read."""
    path = "/dvr/collections/channels"
    members = {}
    try:
        for collection in _list(call(config, "GET", path, timeout=TIMEOUT), path):
            name = _text(collection.get("name"))
            for cid in collection.get("items") or []:
                names = members.setdefault(str(cid), [])
                if name and name not in names:
                    names.append(name)
    except Exception as e:  # noqa: BLE001 - the guide is worth having without them
        log.warning("Channel collections not read: %s", _error(e))
        return None
    return members


def _kept_collections(config):
    """{channel key: its collections} in the copy of this server, for a read that could not get them. Empty without one."""
    try:
        if stamp(config) is None:
            return {}
        with index.Reader(SOURCE) as reader:
            return {key: data.get("collections") or [] for key, data in reader.channels().items()}
    except Exception as e:  # noqa: BLE001 - the guide is worth having without them
        log.warning("Channel collections of the last copy not read: %s", _error(e))
        return {}


def _station(value):
    """The Gracenote station id. A custom source has the XMLTV id there ("Raccoon.us", "coax-5"), which is none."""
    text = str(value or "").strip()
    return text if text.isascii() and text.isdigit() else ""


def _channels(device, members, favorites):
    """{channel id: its data in the index} of one device."""
    out = {}
    device_id = str(device["DeviceID"])
    for ch in device.get("Channels") or []:
        number = str(ch.get("GuideNumber") or "")
        cid = str(ch.get("ID") or number)       # an HDHomeRun's channels have no ID
        if cid:
            out[cid] = {
                "id": cid, "device": device_id, "source": _text(device.get("FriendlyName")) or device_id,
                "number": number, "name": _text(ch.get("GuideName")), "call_sign": "",
                "station": _station(ch.get("Station")), "logo": _text(ch.get("Logo")),
                "hd": None if ch.get("HD") is None else bool(ch["HD"]),        # None: the name says
                "favorite": bool(ch.get("Favorite")) if favorites else None,
                "enabled": not (device.get("Disabled") or ch.get("Hidden") or ch.get("Enabled", 1) == 0),
                "collections": members.get(cid, [])}
    return out


def _programs(config, call, now, device_id, channels, writer, between=None):
    """Write the programs of one device's enabled channels and fill in their call signs."""
    newest = {}         # channel id: start of the last program written
    end = now + index.KEEP_AHEAD
    for begin in range(now - index.KEEP_BEFORE, end, DAY):
        path = "/devices/%s/guide?time=%d&duration=%d" % (
            urllib.parse.quote(device_id, safe=""), begin, min(DAY, end - begin))
        _day(_list(call(config, "GET", path, timeout=TIMEOUT), path), device_id, channels, newest, writer)
        if between is not None:
            between()


def _episode(airing):
    """Channels DVR gives one-based numbers. Zero and missing parts are unknown."""
    def part(key):
        value = airing.get(key)
        if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 4:
            value = int(value)
        return str(value) if type(value) is int and 0 < value <= 9999 else ""

    season, episode = part("SeasonNumber"), part("EpisodeNumber")
    return f"{season}.{episode}" if season or episode else ""


def _day(rows, device_id, channels, newest, writer):
    for row in rows:
        about = row.get("Channel") or {}
        data = channels.get(str(about.get("ChannelID") or ""))
        if data is None or about.get("DeviceID", device_id) != device_id:
            continue
        data["call_sign"] = data["call_sign"] or _text(about.get("CallSign"))
        names = match.name_keys([data["name"], _text(about.get("Name"))])
        airings = [a for a in row.get("Airings") or [] if isinstance(a, dict) and isinstance(a.get("Time"), int)]
        for a in sorted(airings, key=lambda a: a["Time"]):
            start, source = a["Time"], a.get("Source")
            if start <= newest.get(data["id"], 0):
                continue        # it began in the day before and is in both answers
            gracenote = source == "tms"
            # Cleaned before the cut: half a login is not known as one.
            title, subtitle = (writer.logins.text(text)[:index.TITLE_MAX] for text in (
                _text(a.get("Title")), _text(a.get("EventTitle")) or _text(a.get("EpisodeTitle"))))
            if not title or source == "placeholder" or (
                    not gracenote and match.is_filler_keys(title, names, subtitle)):
                continue
            newest[data["id"]] = start
            length = a.get("Duration")
            writer.program(
                _key(data), start, start + length if isinstance(length, int) else None, title, subtitle,
                _text(a.get("FullSummary")) or _text(a.get("Summary")), _text(a.get("Image")),
                _text(a.get("ProgramID")) if gracenote else "",     # the writer keeps the ids of one program
                episode=_episode(a) if gracenote else "",
                genres=[g for key in ("Categories", "Genres") if isinstance(a.get(key), list) for g in a[key]])


def _url(config):
    return ((config.get("channels_dvr") or {}).get("url") or "").strip().rstrip("/")


def _origin(config):
    """Which Channels DVR a copy is of, without its address."""
    return hashlib.sha256(_url(config).encode()).hexdigest()[:16]


def is_of(origin, config):
    """Whether a copy with this origin is of the config's server. One from before the origin was kept counts until it is
    read again (_due)."""
    return origin in ("", _origin(config))


@functools.lru_cache(maxsize=4)
def _origin_of(path, stamp):
    with index.Reader(SOURCE) as reader:
        return reader.origin


def stamp(config):
    """index.stamp of the copy, None when it is another server's: the address changed while coax was off, or during a
    read."""
    found = index.stamp(SOURCE)
    try:
        return found if found and is_of(_origin_of(index.path(SOURCE), found), config) else None
    except Exception:  # noqa: BLE001 - damaged: whoever reads it says so
        return found


def _drop():
    index._unlink(index.path(SOURCE))
    index.note(SOURCE, "")


_fill_lock = threading.Lock()
_fill_pending = None


def _station_schedules(origin, stations):
    """Take the fullest identified schedule per station, never the union of multiple tuners."""
    reader = index.open_reader(SOURCE)
    if reader is None:
        return {}
    with reader:
        if reader.origin != origin or not reader.meta["programs"]:
            return {}
        sources = {}
        for key, data in reader.channels().items():
            station = data.get("station")
            if station in stations and data.get("enabled"):
                sources.setdefault(station, []).append(key)
        now = int(time.time())
        schedules = {}
        for station, keys in sources.items():
            rows = reader.programs(keys, now, now + index.KEEP_AHEAD)
            programs = max(([p for p in group if p.program_id] for group in rows.values()), key=len, default=[])
            if programs:
                schedules[station] = programs
        return schedules


@contextmanager
def xmltv_publication(config, lineups):
    """Keep each lineup's last published gaps until its replacement reaches disk.

    Hold the lock from the index snapshot to publication so the timer cannot miss a new gap.
    Provider downloads have already finished. A failed lineup retries on the next DVR read.
    """
    global _fill_pending
    origin = _origin(config)
    with _fill_lock:
        waiting = {}
        # Gaps belong to published lineups, even before DVR setup or after a server change.
        if _fill_pending:
            waiting = {key: stations for key, stations in _fill_pending[1].items() if key in lineups}
        try:
            yield waiting
        finally:
            _fill_pending = (origin, waiting, set()) if waiting else None


def schedules_for_xmltv(config, stations):
    return _station_schedules(_origin(config), stations) if stations and _url(config) else {}


def _resume_xmltv(config):
    global _fill_pending
    with _fill_lock:
        if not _fill_pending or not _url(config):
            return
        origin, waiting, requested = _fill_pending
        # Only deduplicate requests for this server. The reader checks the actual index origin.
        if origin != _origin(config):
            origin = _origin(config)
            requested.clear()
            _fill_pending = (origin, waiting, requested)
        missing = set().union(*waiting.values()) - requested
        if not missing:
            return
        ready = _station_schedules(origin, missing)
        if not ready:
            return
        requested.update(ready)
    from app.providers import scheduler
    log.info("DVR guide now covers %d waiting stations, refreshing XMLTV", len(ready))
    scheduler.request_guide()


class Timer:
    """One background thread for both indexes. Register with store.listeners.append(timer.on_config). prepare is called
    at every check, and does nothing unless an index is new."""

    def __init__(self, store, read=read, rebuild=eventindex.rebuild, clock=time.time, prepare=lambda: None):
        self.store = store
        self._read = read
        self._rebuild = rebuild
        self._clock = clock
        self._prepare = prepare
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._events_due = threading.Event()
        self._events_at = 0             # so once at startup
        self._schedules = {}            # as the last rebuild read them
        self._failed = ("", 0)          # the address of the last failed read, and when
        self.thread = None

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="guide-index", daemon=True)
            self.thread.start()
        return self

    def stop(self):
        """Never waits: a read under way ends with the process and its temporary file is never used."""
        self._stop.set()
        self._wake.set()

    def wake_events(self):
        """Provider streams changed: rebuild the "events" index now."""
        self._events_due.set()
        self._wake.set()

    def on_config(self, old, new):
        """Config listener: another Channels DVR address means the copy is another server's. What the "events" index
        reads changed (a team channel renamed, a group tagged): it is built again now."""
        if _url(old) != _url(new):
            _drop()
            self._wake.set()
        if eventindex.inputs(old) != eventindex.inputs(new):
            self.wake_events()

    def _run(self):
        while not self._stop.is_set():
            self._wake.clear()
            self.tick()
            self._wake.wait(CHECK_SECONDS)

    def tick(self):
        """Do what is due. Never raises."""
        for what, job in (("event index", self._events), ("Channels DVR guide", self._guide),
                          ("Guide page rows", self._prepare)):
            if self._stop.is_set():
                return
            self._try(what, job)

    @staticmethod
    def _try(what, job):
        try:
            job()
        except Exception as e:  # noqa: BLE001 - the thread never dies
            log.warning("%s: %s", what, _error(e))

    def _events(self):
        now, previous = self._clock(), self._schedules
        requested = self._events_due.is_set()
        if requested:
            self._events_due.clear()    # before reading config: a refresh during the rebuild counts for the next one
        config = self.store.get()
        self._schedules = eventindex.schedules(config)  # keep the latest details even when equal, compare them once
        if requested or self._schedules != previous or not 0 <= now - self._events_at < EVENTS_SECONDS:
            self._events_at = now
            self._rebuild(config)

    def _between(self):
        """During a read. Only what was asked for: a refresh writes its schedules one by one."""
        if self._events_due.is_set():
            self._try("event index", self._events)

    def _guide(self):
        config, now = self.store.get(), self._clock()
        url = _url(config)
        if not url:
            _drop()                     # the address may have been cleared while coax was off
            return
        if index.stamp(SOURCE) and not stamp(config):
            _drop()
        if not self._due(url, now):
            return
        error = ""
        try:
            count = self._read(config, now=now, between=self._between)
        except Exception as e:  # noqa: BLE001 - the old copy stays
            error = _error(e)
        if _url(self.store.get()) != url:
            _drop()                     # the address changed during the read; on_config has asked for the next one
            return
        index.note(SOURCE, error)
        if error:
            self._failed = (url, self._clock())     # from the failure: a read can take minutes
            log.warning("Channels DVR guide not read, next try in %d minutes: %s", RETRY_SECONDS // 60, error)
        else:
            log.info("Channels DVR guide read: %s programs", count)
            if count:
                _resume_xmltv(config)

    def _due(self, url, now):
        failed_url, failed_at = self._failed
        if failed_url == url and 0 <= now - failed_at < RETRY_SECONDS:
            return False
        reader = index.open_reader(SOURCE)
        if reader is None:              # no copy, or a damaged one
            return True
        with reader:
            if not reader.origin:
                return True
            # Without a program Channels DVR may still be loading its own guide.
            fresh = index.FRESH_SECONDS if reader.meta["programs"] else RETRY_SECONDS
            return not 0 <= now - reader.meta["read_at"] < fresh
