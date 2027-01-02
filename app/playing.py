"""What coax's own apps say they are playing (POST /client/v1/playing), for the Status page: a protected channel's video
never passes through coax, so only the player knows that it still plays, how far it is and how well.

Quality uses the names and units of CMCD version 2 (CTA-5004-B), each value a plain number. Diagnostics stay in memory. Registered devices keep session totals and titles on disk for up to a year.
"""
from contextlib import closing
from dataclasses import dataclass
import errno
import ipaddress
import json
import logging
import os
import sqlite3
import re
import threading
import time

EVERY = 30       # seconds between an app's reports, in capabilities
PLAY_FOR = 90    # a play without a report this long is over: an app that was killed says nothing
PER_VIEWER = 8   # plays of one device, or of one address without a device
STREAMS = ("fairplay", "widevine", "hls", "ts")
STATES = {"s": "starting", "p": "playing", "k": "seeking", "r": "rebuffering", "a": "paused", "e": "ended",
          "f": "error", "q": "ended"}
NUMBERS = ("br", "tb", "bl", "mtp", "ltc", "msd", "bsa", "bsda", "dfa", "pr")   # kbps, ms and counts
MOST = 1e9
PLAY_ID = re.compile(r"[A-Za-z0-9-]{8,64}")


def number(value):
    """A number an app sent, None for anything else: one figure it got wrong must not cost the rest of its report."""
    if type(value) not in (int, float) or not 0 <= value <= MOST:   # NaN is in no range
        return None
    return value


def read(body, text):
    """One report as it is kept. ValueError when it does not say what plays. text cleans a player's own words."""
    cmcd = body.get("cmcd") if isinstance(body.get("cmcd"), dict) else {}
    play, kind, stream, sta = (body.get("play"), body.get("kind"), body.get("stream"), cmcd.get("sta"))
    if not isinstance(play, str) or not PLAY_ID.fullmatch(play):
        raise ValueError("play must be the play's own id, 8 to 64 letters, digits and dashes")
    if kind not in ("channel", "recording"):
        raise ValueError("kind must be channel or recording")
    if stream not in STREAMS:
        raise ValueError("stream must be one of " + ", ".join(STREAMS))
    if not isinstance(sta, str) or sta not in STATES:
        raise ValueError("cmcd.sta must be one of " + ", ".join(STATES))
    found = {key: number(body.get(key)) for key in ("elapsed", "position", "duration", "width", "height", "fps")}
    quality = {key: number(cmcd.get(key)) for key in NUMBERS}
    errors = cmcd.get("ec") if isinstance(cmcd.get("ec"), list) else []
    quality["ec"] = [text(e)[:80] for e in errors[:5] if isinstance(e, str)] or None
    return {"play": play, "kind": kind, "stream": stream, "state": STATES[sta],
            **{k: v for k, v in found.items() if v is not None},
            "quality": {k: v for k, v in quality.items() if v is not None}}


# The client sends codes only. Never accept a free-form player message in an automatic fallback log.
_FALLBACK = re.compile(
    r"(?:direct|warp) (?:manifest|certificate|challenge|license|key-session|playback|timeout|ended|unreachable)"
    r"(?: (?:HTTP|NSURLErrorDomain|AVFoundationErrorDomain|NSOSStatusErrorDomain|CoreMediaErrorDomain|NSCocoaErrorDomain|other)"
    r" -?[0-9]{1,19}){0,2}")


def fairplay_fallback(body, report):
    """Up to two FairPlay attempts, in the order the viewer tried them."""
    attempts = body.get("fairplay_fallback")
    if (report["kind"] != "channel" or report["stream"] not in ("ts", "hls")
            or report["state"] not in ("starting", "playing", "rebuffering")
            or not isinstance(attempts, list) or not 1 <= len(attempts) <= 2):
        return ""
    return ", ".join(a if isinstance(a, str) and _FALLBACK.fullmatch(a) else "invalid attempt" for a in attempts)


class HistoryUnavailable(Exception):
    pass


@dataclass(frozen=True)
class _PendingSeconds:
    """A counter relative to the watched or lost seconds we haven't read yet.

    Only two operations occur: add a gap, or take the remaining part of an elapsed
    time. Both keep a shifted, bounded value. Keeping the bounds handles a player
    correcting its elapsed time backwards without retaining a list of reports.
    """
    source: int
    sign: int = 1
    offset: float = 0
    low: float = 0
    high: float = float("inf")

    def plus(self, gap):
        return _PendingSeconds(self.source, self.sign, self.offset + gap, self.low + gap, self.high + gap)

    def remaining(self, elapsed):
        return _PendingSeconds(self.source, -self.sign, elapsed - self.offset,
                               max(0, elapsed - self.high), max(0, elapsed - self.low))

    def resolve(self, baseline):
        return min(self.high, max(self.low, self.sign * baseline[self.source] + self.offset))


class _PendingTimes:
    """The first gap needs the saved clock. Accumulate later reports for either retry state."""
    def __init__(self, first):
        self.first = first
        self.paths = [(None, _PendingSeconds(1), first[0], retry, _PendingSeconds(4)) for retry in (False, True)]

    def add(self, sample):
        self.paths = [Plays._advance(path, sample) for path in self.paths]

    def restore(self, saved):
        baseline = Plays._advance(saved, self.first)
        started, watched, at, retry, lost = self.paths[int(baseline[3])]
        return (baseline[0] if started is None else started, watched.resolve(baseline), at, retry, lost.resolve(baseline))


def _seconds(current, other, elapsed, step):
    if isinstance(current, _PendingSeconds):
        return current.plus(step) if elapsed is None else other.remaining(elapsed)
    return current + step if elapsed is None else max(0, elapsed - other)


class Plays:
    def __init__(self, history_path=None, registered=None):
        self.history_path = history_path
        self._warn_after = 0.0
        self._pending_removals = set()
        self._retrying = False
        self._busy = {}
        self._registered = registered
        self._prune_lock = threading.Lock()
        self._lock = threading.Lock()
        self._plays = {}   # {(user without a device, device id or address, play): row}

    @staticmethod
    def _key(user, device, ip, play):
        # Account names can change while a registered device is still playing.
        return ("", device["id"], play) if device else (user, ip, play)

    def _drop_silent(self, now):
        self._plays = {k: p for k, p in self._plays.items() if p["seen"] + PLAY_FOR > now}
        if self._busy and not self._retrying:
            self._busy = {k: r for k, r in self._busy.items() if self._plays.get(k) is r}
            self._start_writer()

    def note(self, user, device, ip, target, name, report, fallback="", *, recording_title=None, reported_id=None, defer=None):
        """Keep a report. True for the first one of the play that says it failed: an app tries a dead channel again and
        again. None for one that arrives after the end of its play: an ended play stays, unlisted, until it runs out, so
        that such a report does not bring it back.
        The second result is the first FairPlay fallback of this play, independent of any final failure."""
        key = self._key(user, device, ip, report["play"])
        with self._lock:
            now = time.monotonic()
            self._drop_silent(now)
            old = self._plays.get(key)
            if old and old["state"] == "ended":
                return None, ""
            # A game can disappear before its end report. Its public UID still identifies the play.
            identity = (target[0], reported_id if reported_id is not None else target[1])
            same = old if old and old["identity"] == identity else {}
            row = dict(report, user=user, device=device["name"] if device else "", device_id=device["id"] if device else None, client_ip=ip,
                       target=target, identity=identity, channel=name or same.get("channel", ""), seen=now, started=same.get("started", now), program=same.get("program"))
            # A recording may disappear before its final report reaches disk.
            recording_title = recording_title or same.get("recording_title")
            row["recording_title"] = recording_title
            # Anchor wall time once per continuous play. Clock changes must not add viewing time.
            row["wall_seen"] = same["wall_seen"] + (now - same["seen"]) if same else time.time()
            if "elapsed" in report:   # the app's own count: it outlives a coax restart
                row["started"] = now - report["elapsed"]
            # The start delay is sent once.
            if "msd" in same.get("quality", {}):
                row["quality"] = dict({"msd": same["quality"]["msd"]}, **row["quality"])
            if device and self.history_path:
                # Inherit all timing observations, including deferred and failed writes.
                sample = (row["wall_seen"], report.get("elapsed"), report["state"])
                if "totals" in same:
                    row["totals"] = self._advance(same["totals"], sample)
                elif "pending" in same:
                    row["pending"] = same["pending"]
                    row["pending"].add(sample)
                else:
                    row["pending"] = _PendingTimes(sample)
            row["failed"] = same.get("failed", False) or report["state"] == "error"
            row["logged_fallback"] = same.get("logged_fallback", False) or bool(fallback)
            self._busy.pop(key, None)
            self._plays[key] = row
            mine = sorted((k for k in self._plays if k[:2] == key[:2]), key=lambda k: self._plays[k]["seen"])
            for extra in mine[:-PER_VIEWER]:
                self._busy.pop(extra, None)
                del self._plays[extra]
        if device and self.history_path:
            if defer is None:
                self._remember(key, row, recording_title)
            else:
                defer.append(lambda: self._remember(key, row, recording_title))
        return row["failed"] and not same.get("failed"), "" if same.get("logged_fallback") else fallback

    @staticmethod
    def _setup(db):
        db.execute("""CREATE TABLE IF NOT EXISTS plays (
            device TEXT, play TEXT, started REAL, seen REAL, finished INTEGER,
            kind TEXT, channel_name TEXT, title TEXT, watched_s REAL, anchor REAL,
            retry INTEGER DEFAULT 0, lost REAL DEFAULT 0, PRIMARY KEY(device, play))""")
        db.execute("CREATE INDEX IF NOT EXISTS plays_seen ON plays(seen)")

        columns = {c[1] for c in db.execute("PRAGMA table_info(plays)")}
        if "retry" not in columns:
            db.execute("ALTER TABLE plays ADD COLUMN retry INTEGER DEFAULT 0")
        if "lost" not in columns:
            db.execute("ALTER TABLE plays ADD COLUMN lost REAL DEFAULT 0")
        db.execute("PRAGMA user_version=2")

    @staticmethod
    def _advance(saved, sample):
        # Only an explicit elapsed time corrects the start. Freeze the total during
        # a retry through the first recovered picture.
        at, elapsed, state = sample
        started, watched, anchor, retry, lost = saved or (at, 0, at, False, 0)
        step = min(PLAY_FOR, max(0, at - anchor))
        if elapsed is not None:
            started = at - elapsed
        if retry or state == "error":
            lost = _seconds(lost, watched, elapsed, step)
            retry = state != "playing"
        else:
            watched = _seconds(watched, lost, elapsed, step)
        return started, watched, at, retry, lost

    def _remember(self, key, row, recording_title, *, retry_write=True):
        # Skip stale work without contending for the database. Recheck registration
        # under the writer lock in case revocation races this first check.
        if self._registered and not self._registered(row["device_id"]):
            return
        # Keep only viewing totals and titles. No account names, addresses or playback diagnostics.
        now = time.time() - (time.monotonic() - row["seen"])
        try:
            # SQLite inherits the process umask. Create this file privately before SQLite opens it.
            try:
                os.close(os.open(self.history_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
            except FileExistsError:
                if os.stat(self.history_path).st_mode & 0o077:
                    os.chmod(self.history_path, 0o600)
            with closing(sqlite3.connect(self.history_path, timeout=0.2)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                    self._setup(db)
                if self._registered and not self._registered(row["device_id"]):
                    return
                identity = (row["device_id"], ":".join((row["play"], *row["identity"])))
                saved = None
                if "totals" not in row:
                    saved = db.execute("SELECT started, watched_s, anchor, retry, lost FROM plays WHERE device=? AND play=?",
                                       identity).fetchone()
                # Under the SQLite writer lock, check for a newer report before publishing
                # the running total. The next report inherits it even if the commit fails.
                with self._lock:
                    if self._plays.get(key) is not row:
                        return
                    if "totals" not in row:
                        row["totals"] = row.pop("pending").restore(saved)
                    started, watched, anchor, retry, lost = row["totals"]
                db.execute("""INSERT INTO plays VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(device, play) DO UPDATE SET seen=excluded.seen, anchor=excluded.anchor,
                    started=excluded.started, finished=excluded.finished, watched_s=excluded.watched_s,
                    retry=excluded.retry, lost=excluded.lost,
                    channel_name=coalesce(nullif(excluded.channel_name, ''), plays.channel_name),
                    title=CASE WHEN excluded.title != plays.title THEN ''
                               ELSE coalesce(excluded.title, plays.title) END""",
                    (*identity, started, now, row["state"] == "ended", row["kind"], row["channel"],
                     recording_title or (row.get("program") or {}).get("title"), watched, anchor, retry, lost))
        except (OSError, sqlite3.Error) as exc:
            code = getattr(exc, "sqlite_errorcode", 0) or 0
            # Retry temporary storage failures within the same bounded window as lock
            # contention. Repeated writes cannot repair corrupt or read-only databases.
            if ((code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR)
                    or getattr(exc, "errno", None) in (errno.ENOSPC, errno.EAGAIN, errno.EINTR, errno.EIO)):
                self._retry_busy(key, row, retry_write)
            with self._lock:
                if time.monotonic() < self._warn_after:
                    return
                self._warn_after = time.monotonic() + 300
            logging.getLogger("coax.playing").warning("Cannot save device-history.db: %s", exc)

    def _start_writer(self):
        """Called with the playback lock held. Keep queued writes if threads are exhausted."""
        if self._busy and not self._retrying:
            try:
                threading.Thread(target=self._retry_writes, name="device-history", daemon=True).start()
            except (RuntimeError, OSError):
                return
            self._retrying = True

    def _retry_busy(self, key, row, retry_write):
        # The last report may be the only one. A newer report always carries its totals.
        with self._lock:
            if self._plays.get(key) is not row or row["seen"] + PLAY_FOR <= time.monotonic():
                return
            self._busy[key] = row
            if not retry_write:
                # The inline attempt also failed. The next Status, history or play
                # request can restart the worker while the row is still retained.
                return
            self._start_writer()
            if self._retrying:
                return
            self._busy.pop(key, None)
        # A worker could not start. Make one bounded attempt without the lock,
        # even if this was the final report and no other player is active.
        self._remember(key, row, row.get("recording_title"), retry_write=False)

    def _retry_writes(self):
        delay = 0.5
        while True:
            time.sleep(delay)
            with self._lock:
                self._drop_silent(time.monotonic())
                pending = [(k, r) for k, r in self._busy.items() if self._plays.get(k) is r]
                self._busy.clear()
                if not pending:
                    self._retrying = False
                    return
            for key, row in pending:
                self._remember(key, row, row.get("recording_title"))
            delay = min(5, delay * 2)

    def prune(self, removed=()):
        """Age out old sessions. Only an explicit registry removal can discard recent ones."""
        if not self.history_path:
            return
        with self._prune_lock:
            self._pending_removals.update(removed)
            pending = self._pending_removals
            retry = self.history_path + ".pending"
            log = logging.getLogger("coax.playing")
            writable = True
            try:
                if os.path.exists(retry):
                    with open(retry) as handle:
                        saved = json.load(handle)
                    if not isinstance(saved, list) or not all(isinstance(v, str) for v in saved):
                        raise ValueError("invalid device removal list")
                    pending.update(saved)
            except ValueError as exc:
                log.warning("Invalid pending device removals: %s", exc)
                try:
                    # Keep the latest damaged list for recovery, even if pruning succeeds.
                    os.replace(retry, retry + ".damaged-latest")
                except OSError as error:
                    writable = False
                    log.warning("Cannot quarantine pending device removals: %s", error)
            except OSError as exc:
                writable = False
                log.warning("Cannot read pending device removals: %s", exc)
            try:
                if os.path.exists(self.history_path):
                    # A device removal must not wait for SQLite's writer lock. Leave
                    # busy removals for the next pass and age out history only in daily cleanup.
                    with closing(sqlite3.connect(self.history_path, timeout=0 if removed else 0.2)) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                            self._setup(db)
                        if not removed:
                            db.execute("DELETE FROM plays WHERE seen < ?", (time.time() - 365 * 86400,))
                        db.executemany("DELETE FROM plays WHERE device=?", ((ident,) for ident in pending))
                if writable and os.path.exists(retry):
                    os.remove(retry)
                pending.clear()
            except (OSError, sqlite3.Error) as exc:
                log.warning("Cannot prune device-history.db: %s", exc)
                if pending and writable:
                    from app.config import atomic_write
                    try:
                        atomic_write(retry, json.dumps(sorted(pending)).encode())
                    except OSError as error:
                        log.warning("Cannot save pending device removals: %s", error)

    def history(self, device, now, days):
        with self._lock:
            self._start_writer()
        if not self.history_path:
            return []
        try:
            try:
                os.stat(self.history_path)
            except FileNotFoundError:
                return []
            with closing(sqlite3.connect(self.history_path, timeout=0.2)) as db:
                # A first writer creates the private file before committing the schema.
                # An uninitialized database has no history. A missing table in an
                # initialized database still signals a real error.
                if not db.execute("PRAGMA user_version").fetchone()[0] and not db.execute(
                        "SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    return []
                db.row_factory = sqlite3.Row
                return [dict(r, client=device["name"]) for r in db.execute(
                    """SELECT started, kind, channel_name, title, cast(round(watched_s) as integer) AS watched_s FROM plays
                       WHERE device=? AND started>=? AND watched_s>=10 AND (finished OR seen<=?)""",
                    (device["id"], now - days * 86400, now - PLAY_FOR))]
        except (OSError, sqlite3.Error) as exc:
            raise HistoryUnavailable from exc

    def needs_history_program(self, user, device, ip, play):
        if not self.history_path or not device or (self._registered and not self._registered(device["id"])):
            return False
        with self._lock:
            row = self._plays.get(self._key(user, device, ip, play))
            return bool(row and row["state"] == "ended" and row["program"] is None)

    def needs_program(self, user, device, ip, play):
        """True when the program that is on is not known, or is over."""
        with self._lock:
            row = self._plays.get(self._key(user, device, ip, play))
            return bool(row) and row["state"] != "ended" and time.time() >= (row["program"] or {}).get("until", 0)

    def set_program(self, user, device, ip, play, target, program, *, ended=False):
        """program: {"title", "start", "end"}, or None for a guide without one, asked again in 5 minutes."""
        with self._lock:
            key = self._key(user, device, ip, play)
            row = self._plays.get(key)
            if not row or row["target"] != target or (row["state"] == "ended") != ended:
                return
            row["program"] = dict(program or {}, until=program["end"] if program else time.time() + 300)
        if ended and program and device and self.history_path:
            self._remember(key, row, row.get("recording_title"))

    def rows(self):
        """The plays for the Status page, each with its "target" (kind, id)."""
        now = time.monotonic()
        with self._lock:
            self._drop_silent(now)
            out = []
            for key, p in self._plays.items():
                if p["state"] == "ended":
                    continue
                row = {k: v for k, v in p.items() if k not in ("totals", "pending", "recording_title", "identity", "seen", "wall_seen", "started", "elapsed", "play", "program", "failed", "logged_fallback")}
                row.update(key="~".join((p["user"], *key[1:])), seconds=round(now - p["started"], 1), reported=round(now - p["seen"], 1))
                if (p["program"] or {}).get("title"):
                    row["program"] = {k: p["program"][k] for k in ("title", "start", "end")}
                out.append(row)
            return out


def join(plays, sessions):
    """Put each play of a clear channel on the viewer coax streams it to, as that client's "app": the one its device
    opened, else one at its address that no other device did (an app can reach coax by two addresses). One without a
    viewer of its own (HLS players share one) becomes one more client of the channel's session. Returns the plays no
    session has: protected ones and recordings."""
    live = [s for s in sessions if s.get("kind") != "watch"]
    free = [(str(c.get("channel_id", s.get("channel_id"))), c, c.pop("device_id", None))
            for s in live for c in s.get("clients") or []]
    left, rest = [], []

    def take(play, fits):
        found = next((f for f in free if f[0] == play["target"][1] and fits(*f[1:])), None)
        if found:
            free.remove(found)
            found[1]["app"] = play
        return found

    for p in plays:
        device = p.pop("device_id", None)
        if p["target"][0] != "channel" or p["stream"] not in ("hls", "ts"):
            left.append(p)
        elif not (device and take(p, lambda _c, opened, device=device: opened == device)):
            rest.append(p)
    for p in rest:   # after every device has its own
        if take(p, lambda c, opened, ip=p["client_ip"]: not opened and c.get("ip") == ip):
            continue
        target = p["target"][1]
        session, channel_id = next(((s, i) for s in live for i in (s.get("channel_id"), *(c.get("channel_id") for c in s.get("clients") or []))
                                    if str(i) == target), (None, None))
        if session is None:
            left.append(p)
            continue
        session["clients"].append({"ip": p["client_ip"], "user_agent": "", "connected": p["seconds"], "channel_id": channel_id, "app": p})
    return left


def viewer_details(session, client):
    """Status fields for a coax viewer. The player's picture takes priority over the engine's output."""
    app = client.get("app") or {}
    if not (app or client.get("viewer_user")):
        return {}
    result = {}
    # A device may fetch the video locally and send its playback reports through the public endpoint.
    # Keep the transport address intact for DVR matching and look up the address we actually display.
    reported = app.get("client_ip")
    if reported and reported != client.get("ip"):
        try:
            if ipaddress.ip_address(reported).is_global and not ipaddress.ip_address(client.get("ip")).is_global:
                result["viewer_ip"] = reported
        except ValueError:
            pass

    tc = session.get("transcode") or {}
    # output_step means this viewer has a separate encoder. An empty value means
    # its size is unknown. Lifting a limit leaves that encoder running on OPEN.
    step = client.get("output_step", client.get("quality"))
    if step is not None or tc.get("on"):
        result["delivery"] = "transcode"
    elif tc.get("profile") in (None, "off") and tc.get("on") is False:
        result["delivery"] = "passthrough"

    height = app.get("height")
    if not height:
        video = (session.get("input") or {}).get("video") or ""
        source = re.search(r"\b[0-9]+[x×]([0-9]+)\b", video)
        profile = re.match(r"([0-9]+)p", tc.get("profile") or "")
        if tc.get("on"):
            height = int(profile[1]) if profile else None
        elif source and tc.get("profile") in (None, "off"):
            height = int(source[1])
        if step is not None:
            # A viewer's encoder scales down to its current step, never up.
            cap = re.match(r"([0-9]+)p", step)
            height = min(height, int(cap[1])) if height and cap else None
    if height:
        result["resolution"] = "%dp" % height
    return result
