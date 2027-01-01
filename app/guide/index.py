"""One searchable SQLite file per guide source.

A source is "dvr" (the Channels DVR guide), "events" (event airings) or "xmltv-<id>" (a provider or
XMLTV source). Writers build a temporary file and rename it over the old one, so a Reader never sees a
half-written index. Readers open a file read-only and immutable; a Reader opened before a replacement
keeps answering from the copy it opened.

Only a keyed digest of the guide address identifies the feed for history. Stream URLs and credentials never
enter an index. Error text passes through the hub's redaction before it is stored or returned.
"""

import datetime
import functools
import hmac
import itertools
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.parse
from collections import namedtuple

from app import guide, rewind

log = logging.getLogger("coax.guide.index")

_SURROGATES = re.compile("[\ud800-\udfff]")


def _no_surrogates(text):
    """Lone surrogates (from JSON \\ud800 escapes in guide data) crash sqlite's UTF-8 encode:
    one poisoned title fails the whole batched commit. Strip them from stored text."""
    return _SURROGATES.sub("", str(text))

KEEP_BEFORE = rewind.MAX_SECONDS  # one day of listings for rewind
KEEP_AHEAD = 14 * 86400
FRESH_SECONDS = 4 * 3600
DESC_MAX = 400
TITLE_MAX = 500         # also of a subtitle, before it is compared: that takes the square of its length

BATCH = 5000
RESERVE = 500 * 1024 * 1024     # with fewer bytes free no index goes on: downloads and lineup files are written beside it
MAX_GUESSED_STOP_GAP = 6 * 3600

# episode: the season and episode number a guide gives beside the subtitle, "1.4" ("" or ".4" when not known).
# genres: the guide's own words ("Football", "Sports event"), one a line.
Program = namedtuple("Program", "channel start stop title subtitle desc image program_id episode genres",
                     defaults=("", ""))
GENRES_MAX = 8
GENRE_MAX = 60

_FIELDS = "p.channel, p.start, p.stop, p.title, p.subtitle, p.desc, p.image, p.program_id"
_LATER = ("episode", "genres")      # columns that a file from an older coax does not have

_SCHEMA = """
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE channel (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE program (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL,
    start INTEGER NOT NULL,
    stop INTEGER,
    title TEXT NOT NULL,
    subtitle TEXT NOT NULL,
    desc TEXT NOT NULL,
    image TEXT NOT NULL,
    program_id TEXT NOT NULL,
    episode TEXT NOT NULL DEFAULT '',
    genres TEXT NOT NULL DEFAULT '',
    explicit_stop INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE ends (channel TEXT PRIMARY KEY, stop INTEGER NOT NULL);
"""

_TIME = re.compile(r"^(\d{8}|\d{10}|\d{12}|\d{14})\s*(Z|[+-]\d{4})?$")
_ONE_PROGRAM = re.compile(r"(?:EP|MV)[0-9]+")
_POOL = re.compile(r"HTTPS?ConnectionPool\(.*")      # the host and path of a request, in another error's text
_NOT_ALNUM = re.compile(r"[^A-Za-z0-9]")

_lock = threading.Lock()
_notes = {}
_numbers = itertools.count(1)      # of the downloads, for note()
_noted_at = {}   # source -> the number its note was last set or cleared for
_logged = set()
_skipped = {}    # source without a sink in the download now being parsed -> the Sink that waits, None for a fresh file
_bad = {}        # source -> stamp of its file that failed a query: written again at the next download, fresh or not
_waiting = {}    # source -> its newest Sink that is read and not committed yet
_commit_lock = threading.Lock()     # one index is built at a time
_last_url = {}   # source -> which XMLTV guide was last indexed in this process (_guide_of); memory only


def _redact(text):
    # Imported lazily: app.hub imports the guide package.
    from app.hub import _redact as redact
    return redact(str(text))


def is_http_error(exc):
    """HTTP libraries can raise OSError subclasses containing a private URL."""
    return type(exc).__module__.split(".")[0] in ("requests", "urllib3", "http")


def error_text(exc):
    """Why something failed, without any address: that of a guide can have a login or token in any part of it."""
    name = type(exc).__name__
    if is_http_error(exc):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status:
            return "HTTP %s" % status
        if "Timeout" in name:
            return "timed out"
        if name == "ConnectionError":
            reason = getattr(exc.args[0] if exc.args else None, "reason", None)
            return "connection failed" + (" (%s)" % type(reason).__name__ if reason else "")
        return "request failed (%s)" % name
    return _redact(guide.no_url(_POOL.sub("", str(exc)))).strip() or name


def _is_source(source):
    """The name can be in a file name. After "xmltv-" it is an id of the config, which can have 64 characters itself."""
    return bool(re.fullmatch("xmltv-[A-Za-z0-9_-]{1,64}|[A-Za-z0-9][A-Za-z0-9_-]{0,63}", source))


def path(source):
    if not _is_source(source):
        raise ValueError(f"invalid guide source: {source!r}")
    return os.path.join(guide.cache_dir(), f"guide-{source}.db")


def parse_time(text):
    """XMLTV time to Unix seconds. No offset means UTC. Unreadable gives None."""
    m = _TIME.match((text or "").strip())
    if not m:
        return None
    digits = m.group(1).ljust(14, "0")
    try:
        moment = datetime.datetime(int(digits[0:4]), int(digits[4:6]), int(digits[6:8]),
                                   int(digits[8:10]), int(digits[10:12]), int(digits[12:14]),
                                   tzinfo=datetime.timezone.utc)
        offset = m.group(2)
        shift = 0
        if offset and offset != "Z":
            shift = (int(offset[1:3]) * 3600 + int(offset[3:5]) * 60) * (-1 if offset[0] == "-" else 1)
        return int(moment.timestamp()) - shift
    except (ValueError, OverflowError, OSError):
        return None


def one_program_id(value):
    """A Gracenote id of one episode, game or movie (EP, MV), else "". Other ids are shared by different programs, such
    as the SH id of "Paid Programming" on two stations."""
    value = _NOT_ALNUM.sub("", str(value or "")).upper()
    return value if _ONE_PROGRAM.fullmatch(value) else ""


def episode_number(nums):
    """The season and episode of a programme's <episode-num> elements, one-based, as "season.episode" with a part left
    blank when not known, or "". xmltv_ns ("0.3.", zero-based) first, then onscreen ("S01E04")."""
    found = {}
    for num in nums:
        found.setdefault((num.get("system") or "").lower(), (num.text or "").strip())
    season = episode = None
    if found.get("xmltv_ns"):
        parts = [p.split("/")[0].strip() for p in found["xmltv_ns"].split(".")]
        season, episode = (int(p) + 1 if p.isdecimal() and len(p) <= 4 else None for p in (parts + ["", ""])[:2])
    elif found.get("onscreen"):
        from app.guide import match
        said = match._said(found["onscreen"])
        season, episode = said.season, said.episode
    if season is None and episode is None:
        return ""
    return "%s.%s" % ("" if season is None else season, "" if episode is None else episode)


class NoRoom(Exception):
    """The volume has no room for an index beside what the lineups need."""


def _check_room(folder):
    try:
        disk = shutil.disk_usage(folder)
    except OSError:
        return
    if disk.total and disk.free < RESERVE:      # a network volume can say 0 for both
        raise NoRoom("not enough disk space")


def _unlink(p):
    try:
        os.unlink(p)
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("could not remove %s: %s", os.path.basename(p), _redact(e))


class Writer:
    """Builds a new index in a temporary file; commit() renames it over the old one. logins (guide.Logins) has the
    logins to keep out of it, origin identifies the feed for history (Reader.origin)."""

    def __init__(self, source, now=None, logins=None, origin=""):
        self.source = source
        self._origin = origin
        self.logins = logins or guide.Logins({})
        self.final = path(source)
        self.now = time.time() if now is None else now
        folder = os.path.dirname(self.final)
        os.makedirs(folder, exist_ok=True)
        _check_room(folder)
        fd, self.tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-guide-", suffix=".db")
        os.close(fd)
        self._db = None
        self._rows = []
        self._done = False
        self.programs = 0       # written so far
        self._keys = {}         # channel key: whether it can be stored
        try:
            self._db = sqlite3.connect(self.tmp, check_same_thread=False)     # read in one, built in another
            self._db.execute("PRAGMA journal_mode=OFF")
            self._db.execute("PRAGMA synchronous=OFF")
            self._db.executescript(_SCHEMA)
        except BaseException:
            self.discard()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.discard()

    def _clean(self, field, value):
        if isinstance(value, str):
            if field in ("logo", "icon"):
                from app.guide import xmltv as _xmltv
                return _xmltv._icon_url(self.logins.link(value))
            return self.logins.text(value)
        if isinstance(value, (list, tuple)):
            return [v for v in (self._clean(field, v) for v in value) if v != ""]
        return value

    def _stored(self, channel):
        """A key with a URL or login in it is never stored: its channel and programs are left out. Checked once a key."""
        key = str(channel)
        ok = self._keys.get(key)
        if ok is None:
            ok = self._keys[key] = self.logins.text(key) == key
        return ok

    def channel(self, channel, data):
        if not self._stored(channel):
            return
        data = {k: v if k in ("id", "device") else self._clean(k, v) for k, v in data.items()}     # those two are keys
        self._db.execute("INSERT OR REPLACE INTO channel (id, data) VALUES (?, ?)",
                         (_no_surrogates(channel), json.dumps(data, ensure_ascii=True)))   # ascii + stripped id: surrogate-safe sqlite storage

    def program(self, channel, start, stop, title, subtitle="", desc="", image="", program_id="", episode="",
                genres=(), explicit=True):
        from app.guide import xmltv as _xmltv
        if not self._stored(channel):
            return
        start = int(start)
        stop = int(stop) if stop is not None else None
        named, title = bool(title), self.logins.text(title)
        if named and not title:
            return              # only a URL
        if stop is not None and stop <= start:
            stop = None
        if start > self.now + KEEP_AHEAD:
            return
        if stop is not None and stop <= self.now - KEEP_BEFORE:
            return
        self._rows.append((_no_surrogates(channel), start, stop, _no_surrogates(title),
                           _no_surrogates(self.logins.text(subtitle)),
                           _no_surrogates(self.logins.text(desc)[:DESC_MAX]), _xmltv._icon_url(self.logins.link(image)),
                           _no_surrogates(one_program_id(program_id)),
                           _no_surrogates(episode or "")[:16], self._genres(genres), explicit and stop is not None))
        self.programs += 1
        if len(self._rows) >= BATCH:
            self._flush()

    def _genres(self, words):
        """Each word once, in the order given."""
        found = {}
        for word in words:
            if isinstance(word, str) and (word := " ".join(self.logins.text(word).split())[:GENRE_MAX]):
                found.setdefault(word.lower(), word)
        return _no_surrogates("\n".join(list(found.values())[:GENRES_MAX]))

    def _flush(self):
        _check_room(os.path.dirname(self.tmp))
        if self._rows:
            self._db.executemany(
                "INSERT INTO program (channel, start, stop, title, subtitle, desc, image, program_id, episode, genres,"
                " explicit_stop) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", self._rows)
            self._rows = []

    def commit(self, empty=False):
        """Finish the file and replace the old one. Returns the program count. Without a program the old one stays,
        unless it has none either or `empty` says that this is right."""
        try:
            return self._commit(empty)
        except BaseException:
            self.discard()
            raise

    def _history(self):
        """Keep earlier airings on returning channels, including a current show with a known end."""
        if not self._origin:
            return
        old = open_reader(self.source)
        if old is None:
            return
        with old:
            if old.origin != self._origin or not old._tracks_stops:
                return
            # A declared channel can have a gap for the entire download. Keep its completed history too.
            starts = {channel: int(self.now) for channel, in self._db.execute("SELECT id FROM channel")}
            starts.update(self._db.execute("SELECT channel, MIN(start) FROM program GROUP BY channel"))
            cutoff = int(self.now) - KEEP_BEFORE
            # An older or damaged index must never prevent a fresh download replacing it.
            # Reapply current login redaction and image rules even when the feed address has not changed.
            for p, explicit in old.history(cutoff, int(self.now)):
                if p.stop <= starts.get(p.channel, cutoff):
                    self.program(p.channel, p.start, p.stop, p.title, p.subtitle, p.desc, p.image, p.program_id,
                                 p.episode, genres=p.genres.splitlines(), explicit=explicit)
        self._flush()

    def _commit(self, empty):
        db = self._db
        self._flush()
        db.execute("CREATE INDEX program_channel_start ON program (channel, start)")
        db.execute(
            "UPDATE program SET stop = (SELECT MIN(q.start) FROM program q WHERE q.channel = program.channel"
            " AND q.start > program.start AND q.start <= program.start + ?) WHERE stop IS NULL",
            (MAX_GUESSED_STOP_GAP,))
        db.execute("UPDATE program SET stop = start + 3600 WHERE stop IS NULL")
        db.execute("DELETE FROM program WHERE stop <= ?", (int(self.now) - KEEP_BEFORE,))
        count = db.execute("SELECT COUNT(*) FROM program").fetchone()[0]
        if count == 0 and not empty and _existing_programs(self.source) > 0:
            raise ValueError("no programs")
        if count:
            # History is appended after the fresh rows. Sports matching needs the latest schedule alone.
            last = db.execute("SELECT MAX(id) FROM program").fetchone()[0]
            db.execute("INSERT INTO meta (k, v) VALUES ('last_fresh_id', ?)", (last,))
            try:
                self._history()
            except NoRoom:
                # The reserve was reached during an optional batch. Keep the completed fresh schedule.
                self._rows.clear()
                db.execute("DELETE FROM program WHERE id > ?", (last,))
                self.programs = count
            else:
                count = db.execute("SELECT COUNT(*) FROM program").fetchone()[0]
        # With what Reader.starting looks at, so it reads only the programs it wants.
        db.execute("CREATE INDEX program_start ON program (start, title, program_id)")
        # For Reader.covered, which would have to read every program.
        db.execute("INSERT INTO ends (channel, stop) SELECT channel, MAX(stop) FROM program GROUP BY channel")
        # content='': only the words and rowids are kept, the text is in program.
        db.execute("CREATE VIRTUAL TABLE search USING fts5(text, content='', tokenize='unicode61 remove_diacritics 2')")
        db.execute("INSERT INTO search (rowid, text) SELECT id, title || ' ' || subtitle || ' ' ||"
                   " CASE WHEN subtitle = '' THEN desc ELSE '' END FROM program")
        db.execute("INSERT INTO meta (k, v) VALUES ('read_at', ?)", (str(int(self.now)),))
        db.execute("INSERT INTO meta (k, v) VALUES ('programs', ?)", (str(count),))
        db.execute("INSERT INTO meta (k, v) VALUES ('origin', ?)", (self._origin,))
        db.commit()
        db.close()
        self._db = None
        with open(self.tmp, "rb+") as f:
            os.fsync(f.fileno())
        os.replace(self.tmp, self.final)
        self._done = True
        return count

    def discard(self):
        """Drop the temporary file. Safe at any time, also after commit."""
        db, self._db = self._db, None
        if db is not None:
            try:
                db.close()
            except sqlite3.Error as e:
                log.warning("guide index close failed: %s", _redact(e))
        self._rows = []
        if not self._done:
            _unlink(self.tmp)


def _existing_programs(source):
    """Program count of the file in place, 0 when missing or unreadable."""
    try:
        with Reader(source) as r:
            return r.meta["programs"]
    except (FileNotFoundError, sqlite3.Error, ValueError, KeyError):
        return 0


def _uri(p):
    return "file:" + urllib.parse.quote(p) + "?mode=ro&immutable=1"


def _guarded(default):
    """A damaged file can fail deep inside a query: log, note the error and answer with `default()`."""
    def wrap(fn):
        @functools.wraps(fn)
        def inner(self, *args, **kwargs):
            try:
                return fn(self, *args, **kwargs)
            except sqlite3.Error as e:
                self._damaged(e)
                return default()
        return inner
    return wrap


class Reader:
    """Read access to one index. Open one per request and close it."""

    def __init__(self, source, now=None):
        self.source = source
        self.now = now
        self.damaged = False        # an answer was empty because it could not be read
        p = path(source)
        if not os.path.exists(p):
            raise FileNotFoundError(p)
        self._db = sqlite3.connect(_uri(p), uri=True, check_same_thread=False)
        try:
            rows = dict(self._db.execute("SELECT k, v FROM meta").fetchall())
            self.meta = {"read_at": int(rows["read_at"]), "programs": int(rows["programs"])}
            self.origin = rows.get("origin", "")
            self._last_fresh_id = int(rows["last_fresh_id"]) if "last_fresh_id" in rows else None
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(program)")}
            self._later = [c for c in _LATER if c in columns]
            self._fields = ", ".join([_FIELDS] + ["p." + c if c in columns else "'' AS " + c for c in _LATER])
            self._tracks_stops = {"episode", "explicit_stop"} <= columns
        except BaseException:
            self._db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        try:
            self._db.close()
        except sqlite3.Error as e:
            log.warning("guide index close failed: %s", _redact(e))

    def _damaged(self, err):
        self.damaged = True
        text = _redact(err)
        log.warning("guide index %s unreadable: %s", self.source, text)
        _note_damaged(self.source, text)

    def _now(self):
        return int(time.time() if self.now is None else self.now)

    def _want(self, channels):
        self._db.execute("CREATE TEMP TABLE IF NOT EXISTS want (channel TEXT PRIMARY KEY)")
        self._db.execute("DELETE FROM want")
        self._db.executemany("INSERT OR IGNORE INTO want (channel) VALUES (?)", [(_no_surrogates(c),) for c in channels])

    @_guarded(dict)
    def channels(self):
        return {cid: json.loads(data) for cid, data in self._db.execute("SELECT id, data FROM channel")}

    @_guarded(set)
    def covered(self):
        """The channels with a program that has not ended."""
        return {row[0] for row in self._db.execute("SELECT channel FROM ends WHERE stop > ?", (self._now(),))}

    def history(self, cutoff, now):
        """Stream rows for the next index, preserving whether the end time was inferred."""
        try:
            rows = self._db.execute(f"SELECT {self._fields}, p.explicit_stop FROM program p"
                                    " WHERE p.stop > ? AND (p.stop <= ? OR (p.start < ? AND p.explicit_stop = 1))",
                                    (cutoff, now, now))
            for row in rows:
                yield Program(*row[:-1]), bool(row[-1])
        except sqlite3.Error as e:
            self._damaged(e)

    def _fresh(self, fresh_only):
        # The bound is parsed as an integer at open. Older files have no boundary.
        if fresh_only and self._last_fresh_id is not None:
            return f" AND p.id <= {self._last_fresh_id}"
        return ""

    @_guarded(dict)
    def programs(self, channels, start, stop, *, fresh_only=False):
        """Programs overlapping [start, stop) for each wanted channel, in start order."""
        if not channels:
            return {}
        self._want(channels)
        out = {}
        sql = (f"SELECT {self._fields} FROM program p JOIN want w ON w.channel = p.channel"
               " WHERE p.stop > ? AND p.start < ?")
        sql += self._fresh(fresh_only) + " ORDER BY p.channel, p.start, p.id"
        for row in self._db.execute(sql, (start, stop)):
            out.setdefault(row[0], []).append(Program(*row))
        return out

    @_guarded(bool)
    def has_explicit_stop(self, program):
        """Whether the source gave this program's end. Older indexes kept only the final time."""
        if not self._tracks_stops:
            return False
        # Match all fields that the file has, because two shows can occupy the same slot.
        fields = ", ".join([_FIELDS] + ["p." + c for c in self._later])
        values = [*program[:8], *(getattr(program, c) for c in self._later)]
        return self._db.execute(
            f"SELECT 1 FROM program p WHERE ({fields}) = ({', '.join('?' * len(values))})"
            " AND p.explicit_stop = 1 LIMIT 1", values).fetchone() is not None

    @_guarded(list)
    def search(self, text, channels, start, stop, limit, *, fresh_only=False):
        """Programs overlapping [start, stop) whose title, subtitle or matchup contains every typed word."""
        words = [w for w in (text or "").split() if any(c.isalnum() for c in w)]
        if not words or not channels:
            return []
        query = " ".join('"' + w.replace('"', '""') + '"*' for w in words)
        self._want(channels)
        rows = self._db.execute(
            f"SELECT {self._fields} FROM search JOIN program p ON p.id = search.rowid"
            " JOIN want w ON w.channel = p.channel"
            " WHERE search MATCH ? AND p.stop > ? AND p.start < ?" + self._fresh(fresh_only)
            + " ORDER BY p.start, p.id LIMIT ?",
            (query, start, stop, int(limit))).fetchall()
        return [Program(*r) for r in rows]

    @_guarded(list)
    def near(self, start, seconds, channels):
        """Programs that start within `seconds` of `start`, either side."""
        if not channels:
            return []
        self._want(channels)
        rows = self._db.execute(
            f"SELECT {self._fields} FROM program p JOIN want w ON w.channel = p.channel"
            " WHERE p.start BETWEEN ? AND ? ORDER BY p.start, p.id",
            (start - seconds, start + seconds)).fetchall()
        return [Program(*r) for r in rows]

    @_guarded(list)
    def starting(self, spans, channels, fits, *, fresh_only=False):
        """Programs that start in one of the (first, last) spans and for which fits(title, program_id) is true."""
        if not channels:
            return []
        self._want(channels)
        self._db.create_function("fits", 2, fits)
        rows = []
        for first, last in spans:
            rows += self._db.execute(       # CROSS JOIN: by start, and only what fits is looked up in want
                f"SELECT {self._fields} FROM program p CROSS JOIN want w ON w.channel = p.channel"
                " WHERE p.start BETWEEN ? AND ?" + self._fresh(fresh_only)
                + " AND fits(p.title, p.program_id) ORDER BY p.start, p.id", (first, last))
        return [Program(*r) for r in rows]


def open_reader(source, now=None):
    """A Reader for `source`, or None when the file is missing or damaged (logged once per file)."""
    try:
        return Reader(source, now=now)
    except FileNotFoundError:
        return None
    except (sqlite3.Error, ValueError, KeyError) as e:
        text = _redact(e)
        key = (source, stamp(source))
        with _lock:
            first = key not in _logged
            _logged.add(key)
        if first:
            log.warning("guide index %s unreadable: %s", source, text)
        _note_damaged(source, text)
        return None


def stamp(source):
    """(inode, mtime_ns, size) for caches. A replacement can keep both time and size. None when missing."""
    try:
        st = os.stat(path(source))
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def note(source, error, at=None):
    """Remember why a source has no usable guide. An empty string clears it. `at` is the number of the download it is about,
    else this is the newest: an index can be built after a later download, and says nothing about that one."""
    with _lock:
        _note(source, error, at)


def _note(source, error, at=None):
    at = next(_numbers) if at is None else at
    if at < _noted_at.get(source, 0):
        return
    _noted_at[source] = at
    if error:
        _notes[source] = _redact(error)
    else:
        _notes.pop(source, None)


def _note_damaged(source, text):
    """The file in place cannot be read. That is about no download: the next index clears it, also one being built, and the
    error of a download stays. The file is never kept as fresh."""
    at = stamp(source)
    with _lock:
        _notes.setdefault(source, _redact(f"damaged: {text}"))
        if at is not None:
            _bad[source] = at


def status():
    """{source: {"read_at": int | None, "programs": int, "error": str}} for every file or noted error."""
    sources = set(_notes)
    try:
        names = os.listdir(guide.cache_dir())
    except FileNotFoundError:
        names = []
    for name in names:
        if name.startswith("guide-") and name.endswith(".db"):
            src = name[len("guide-"):-len(".db")]
            if _is_source(src):
                sources.add(src)
    out = {}
    for src in sorted(sources):
        with _lock:
            error = _notes.get(src, "")
        info = {"read_at": None, "programs": 0, "error": error}
        try:
            with Reader(src) as r:
                info["read_at"] = r.meta["read_at"]
                info["programs"] = r.meta["programs"]
        except FileNotFoundError:
            pass
        except (sqlite3.Error, ValueError, KeyError) as e:
            info["error"] = info["error"] or f"damaged: {_redact(e)}"
        out[src] = info
    return out


def horizon(source, channels=None):
    """The latest end of any program in the file, or of the channels given, None when the file is missing or damaged
    (or has none of those channels)."""
    try:
        with Reader(source) as r:
            if channels is None:
                return r._db.execute("SELECT MAX(stop) FROM ends").fetchone()[0]
            r._want(channels)
            return r._db.execute("SELECT MAX(e.stop) FROM ends e JOIN want w ON w.channel = e.channel").fetchone()[0]
    except FileNotFoundError:
        return None
    except (sqlite3.Error, ValueError, KeyError) as e:
        log.warning("guide index %s unreadable: %s", source, _redact(e))
        return None


# ----------------------------------------------------------------------
# Provider XMLTV: fed from the refresh's single download
# ----------------------------------------------------------------------

def _catalog_names(provider_id):
    """{lowercased tvg-id: [stream names]} from the provider's cached catalog. Empty when there is none."""
    out = {}
    try:
        from app.providers import catalog
        data = catalog.load(provider_id)
        for stream in (data or {}).get("streams") or []:
            tvg = str(stream.get("tvg_id") or "").strip().casefold()
            name = str(stream.get("name") or "").strip()
            if tvg and name:
                out.setdefault(tvg, []).append(name)
    except Exception as e:  # noqa: BLE001 - the filler check is better with names, but never needed
        log.warning("guide index: catalog names for %s unavailable: %s", provider_id, _redact(e))
    return out


class Sink:
    """Takes the <channel> and <programme> elements of one XMLTV download and builds a source's index.
    element(), commit() and discard() never raise: the first error is logged and noted, and the sink goes quiet.
    others are the sinks of this refresh that are not committed yet: without room they go too.
    """

    def __init__(self, source, url, writer, catalog_names, others=()):
        self.source = source
        self.url = url          # _guide_of the address
        self._writer = writer
        self._catalog = catalog_names
        self._others = others
        self._channels = {}     # xmltv id -> {"names": [...], "icon": str}
        self._keys = {}         # xmltv id -> name keys for the filler check
        self._failed = False
        self._closed = False
        self._done = False      # its index is in place
        self._at = next(_numbers)       # for note(): the newest download it has the guide of

    def _fail(self, error):
        if not self._failed:
            text = error_text(error)
            log.warning("guide index %s failed: %s", self.source, text)
            with _lock:
                self._failed = True
                _note(self.source, text, self._at)
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.discard()
        if isinstance(error, NoRoom):
            _give_up(self._others, error)

    def has_programs(self):
        """False also when it failed. Without one its index can be refused ("no programs")."""
        writer = self._writer
        return not self._failed and writer is not None and writer.programs > 0

    def element(self, elem):
        if self._failed or self._closed:
            return
        try:
            if elem.tag == "channel":
                self._channel(elem)
            elif elem.tag == "programme":
                self._programme(elem)
        except Exception as e:  # noqa: BLE001
            self._fail(e)

    def _channel(self, elem):
        xid = elem.get("id") or ""
        if not xid:
            return
        names = [n for n in ((d.text or "").strip() for d in elem.findall("display-name")) if n]
        have = self._channels.get(xid)
        if have is None:
            from app.guide import xmltv as _xmltv
            icon = elem.find("icon")
            self._channels[xid] = {"names": names,
                                   "icon": _xmltv._icon_url(icon.get("src", "") if icon is not None else "")}
        else:
            have["names"].extend(n for n in names if n not in have["names"])
        self._keys.pop(xid, None)

    def _name_keys(self, xid):
        keys = self._keys.get(xid)
        if keys is None:
            from app.guide import match
            names = list((self._channels.get(xid) or {}).get("names") or [])
            names += self._catalog.get(xid.strip().casefold(), [])
            keys = self._keys[xid] = match.name_keys(names)
        return keys

    def _programme(self, elem):
        xid = elem.get("channel") or ""
        start = parse_time(elem.get("start"))
        clean = self._writer.logins.text        # before the cut: half a login is not known as one
        title = clean((elem.findtext("title") or "").strip())[:TITLE_MAX]
        if not xid or start is None or not title:
            return
        from app.guide import match
        subtitle = clean((elem.findtext("sub-title") or "").strip())[:TITLE_MAX]
        if match.is_filler_keys(title, self._name_keys(xid), subtitle):
            return
        from app.guide import xmltv as _xmltv
        icon = elem.find("icon")
        progid = ""
        nums = elem.findall("episode-num")
        for num in nums:
            if (num.get("system") or "").lower() == "dd_progid":
                progid = (num.text or "").strip()
                break
        self._writer.program(
            xid, start, parse_time(elem.get("stop")), title, subtitle, (elem.findtext("desc") or "").strip(),
            _xmltv._icon_url(icon.get("src", "") if icon is not None else ""), progid, episode_number(nums),
            [c.text for c in elem.findall("category")])

    def commit(self):
        if self._closed:
            return
        self._closed = True
        writer = self._writer
        try:
            if self._failed or writer is None:
                return
            for xid, data in self._channels.items():
                writer.channel(xid, data)
            writer.commit()
            with _lock:
                _last_url[self.source] = self.url
                self._done = True
                _note(self.source, "", self._at)
        except Exception as e:  # noqa: BLE001
            self._fail(e)
        finally:
            if writer is not None:
                writer.discard()

    def discard(self):
        self._closed = True
        writer, self._writer = self._writer, None
        if writer is not None:
            try:
                writer.discard()
            except Exception as e:  # noqa: BLE001
                log.warning("guide index %s discard failed: %s", self.source, _redact(e))


def hand_over(sinks):
    """These are read to their end and wait for commit_all. Called in the order of the refreshes: of two sinks of one source
    the later has the newer guide."""
    with _lock:
        _waiting.update((sink.source, sink) for sink in sinks)


def commit_all(sinks):
    """Build the indexes of sinks handed over, outside any lock of the lineups: this takes long. Never raises for an index."""
    if not sinks:
        return          # not even for those of another refresh
    try:
        with _commit_lock:
            for sink in sinks:
                with _lock:
                    newest = _waiting.get(sink.source) is sink
                if newest:
                    sink.commit()
                else:
                    sink.discard()
    finally:
        with _lock:
            for sink in sinks:
                if _waiting.get(sink.source) is sink:
                    del _waiting[sink.source]
        for sink in sinks:
            sink.discard()


def _give_up(sinks, error):
    for sink in list(sinks):
        if not (sink._failed or sink._closed):
            sink._fail(error)


def provider_sink(provider_id, url, provider=None, others=()):
    """A Sink for the provider's (or standalone XMLTV source's) next download, or None when its index is
    under FRESH_SECONDS old and was built from this same URL, or is being built from it with programs, or when no sink can be made.
    provider has the logins to keep out of the index, others as in Sink."""
    source = f"xmltv-{provider_id}"
    with _lock:
        _skipped.pop(source, None)
    try:
        url = _guide_of(url, provider)
        with _lock:
            same, waiting = _last_url.get(source) == url, _waiting.get(source)
            if waiting is not None and waiting.url == url and waiting.has_programs():
                _skipped[source] = waiting
                return None
        with _lock:
            bad = _bad.get(source)
        if same and waiting is None and (bad is None or bad != stamp(source)):   # another address replaces the file
            reader = open_reader(source)
            if reader is not None:      # None: the file was deleted or is damaged, so it is written again
                with reader:
                    # An empty one is built again: its feed can have recovered.
                    fresh = time.time() - reader.meta["read_at"] < FRESH_SECONDS and reader.meta["programs"] > 0
                if fresh:
                    with _lock:
                        _skipped[source] = None
                    return None
        logins = guide.Logins({"providers": [provider or {}]})
        origin = _history_origin(url, provider)
        return Sink(source, url, Writer(source, logins=logins, origin=origin), _catalog_names(provider_id), others)
    except Exception as e:  # noqa: BLE001 - an index problem never stops the guide
        text = error_text(e)
        log.warning("guide index %s not started: %s", source, text)
        note(source, text)
        if isinstance(e, NoRoom):
            _give_up(others, e)
        return None


def built_from(source, url, provider):
    """Whether the index in place was built from url (the provider's or standalone source's, as the refresh hands it to
    provider_sink), None when not known: the URL stays in memory only. The index stores a digest to match history."""
    with _lock:
        last = _last_url.get(source)
    return None if last is None else _guide_of(url, provider) == last


# Standalone guide builds have no server identity. In that case only reuse history in this process.
_history_key = os.urandom(32)


def set_history_key(server_key):
    """Bind XMLTV origins to this installation before starting guide refreshes."""
    global _history_key
    _history_key = hmac.digest(server_key.encode(), b"coax/xmltv/history/v1", "sha256")


def _history_origin(url, provider):
    """Line selection can rotate hosts. Use the provider address for its generated Xtream guides."""
    if provider and provider.get("type") == "xtream" and not (provider.get("xmltv_url") or "").strip():
        from app.guide import xmltv
        urls = {_guide_of(xmltv.provider_xmltv_url(dict(provider, lines=[line])), provider)
                for line in provider.get("lines") or [] if isinstance(line, dict) and line.get("enabled", True)}
        if url in urls:
            # Adding or toggling a line does not change the provider. An unrelated address still starts fresh.
            primary = provider.get("server") or next((line.get("server") for line in provider.get("lines") or []
                                                       if isinstance(line, dict) and line.get("server")), "")
            if primary:
                url = "xtream:" + primary.strip().rstrip("/")
    return hmac.digest(_history_key, url.encode(), "sha256").hex()


def _guide_of(url, provider):
    """Which guide an address is. One made from the provider's lines (Xtream's xmltv.php) carries the login of whichever
    line is idle, so without its query; an address set by hand is all of it."""
    if provider and not (provider.get("xmltv_url") or "").strip():
        return url.split("?", 1)[0]
    return url


def parsed_ok(provider_id):
    """The download parsed fine, without a sink. A fresh index is healthy: clear any old error for it. One that is being
    built clears it when it is done, and its own error is then about this download too."""
    source = f"xmltv-{provider_id}"
    with _lock:
        if source not in _skipped:
            return
        sink = _skipped.pop(source)
        if sink is None:
            _note(source, "")
        elif not sink._failed:
            sink._at = next(_numbers)
            if sink._done:
                _note(source, "", sink._at)
