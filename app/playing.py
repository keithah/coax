"""What coax's own apps say they are playing (POST /client/v1/playing), for the Status page: a protected channel's video
never passes through coax, so only the player knows that it still plays, how far it is and how well.

Quality uses the names and units of CMCD version 2 (CTA-5004-B), each value a plain number. Diagnostics stay in memory. Registered devices keep session totals and titles on disk for up to a year.
"""
from contextlib import closing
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


class HistoryUnavailable(Exception):
    pass


class Plays:
    def __init__(self, history_path=None, registered=None):
        self.history_path = history_path
        self._warn_after = 0.0
        self._pending_removals = set()
        self._registered = registered
        self._prune_lock = threading.Lock()
        self._lock = threading.Lock()
        self._plays = {}   # {(user, device id or address, play): row}

    def _drop_silent(self, now):
        self._plays = {k: p for k, p in self._plays.items() if p["seen"] + PLAY_FOR > now}

    def note(self, user, device, ip, target, name, report, recording_title=None, reported_id=None, defer=None):
        """Keep a report. True for the first one of the play that says it failed: an app tries a dead channel again and
        again. None for one that arrives after the end of its play: an ended play stays, unlisted, until it runs out, so
        that such a report does not bring it back."""
        who = device["id"] if device else ip
        key = (user, who, report["play"])
        with self._lock:
            now = time.monotonic()
            self._drop_silent(now)
            old = self._plays.get(key)
            if old and old["state"] == "ended":
                return None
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
                # Once initialized, keep a running total even when writes fail. Only queue
                # samples while waiting for the first read of a possible pre-restart play.
                sample = (row["wall_seen"], report.get("elapsed"), report["state"])
                if "totals" in same:
                    row["totals"] = self._totals(same["totals"], [sample])
                else:
                    samples = same.get("samples", []) + [sample]
                    if len(samples) >= 64:
                        # No history available for an extended period. Preserve the whole
                        # observed play rather than dropping early retries or viewing time.
                        row["totals"] = self._totals(None, samples)
                    else:
                        row["samples"] = samples
            row["failed"] = same.get("failed", False) or report["state"] == "error"
            self._plays[key] = row
            mine = sorted((k for k in self._plays if k[:2] == key[:2]), key=lambda k: self._plays[k]["seen"])
            for extra in mine[:-PER_VIEWER]:
                del self._plays[extra]
        if device and self.history_path:
            if defer is None:
                self._remember(key, row, recording_title)
            else:
                defer.append(lambda: self._remember(key, row, recording_title))
        return row["failed"] and not same.get("failed")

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
    def _totals(saved, samples):
        # Restore the last committed total on restart. Only explicit elapsed times can
        # correct the start. A retry freezes the total through the first recovered picture.
        started, watched, anchor, retry, lost = saved or (samples[0][0], 0, samples[0][0], False, 0)
        for at, elapsed, state in samples:
            step = min(PLAY_FOR, max(0, at - anchor))
            if elapsed is not None:
                started = at - elapsed
            if retry or state == "error":
                lost = max(0, elapsed - watched) if elapsed is not None else lost + step
                retry = state != "playing"
            elif elapsed is not None:
                watched = max(0, elapsed - lost)
            else:
                watched += step
            anchor = at
        return started, watched, anchor, retry, lost

    def _remember(self, key, row, recording_title):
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
                        row["totals"] = self._totals(saved, row.pop("samples"))
                    started, watched, anchor, retry, lost = row["totals"]
                db.execute("""INSERT INTO plays VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(device, play) DO UPDATE SET seen=excluded.seen, anchor=excluded.anchor,
                    started=excluded.started, finished=excluded.finished, watched_s=excluded.watched_s,
                    retry=excluded.retry, lost=excluded.lost,
                    title=CASE WHEN excluded.title != plays.title THEN ''
                               ELSE coalesce(excluded.title, plays.title) END""",
                    (*identity, started, now, row["state"] == "ended", row["kind"], row["channel"],
                     recording_title or (row.get("program") or {}).get("title"), watched, anchor, retry, lost))
        except (OSError, sqlite3.Error) as exc:
            with self._lock:
                if time.monotonic() < self._warn_after:
                    return
                self._warn_after = time.monotonic() + 300
            logging.getLogger("coax.playing").warning("Cannot save device-history.db: %s", exc)

    def prune(self, removed=()):
        """Age out old sessions. Only an explicit registry removal can discard recent ones."""
        if not self.history_path:
            return
        with self._prune_lock:
            self._pending_removals.update(removed)
            pending = self._pending_removals
            retry = self.history_path + ".pending"
            log = logging.getLogger("coax.playing")
            readable = True
            try:
                if os.path.exists(retry):
                    with open(retry) as handle:
                        saved = json.load(handle)
                    if not isinstance(saved, list) or not all(isinstance(v, str) for v in saved):
                        raise ValueError("invalid device removal list")
                    pending.update(saved)
            except (OSError, ValueError) as exc:
                readable = False
                log.warning("Cannot read pending device removals: %s", exc)
            try:
                if os.path.exists(self.history_path):
                    with closing(sqlite3.connect(self.history_path, timeout=0.2)) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        self._setup(db)
                        db.execute("DELETE FROM plays WHERE seen < ?", (time.time() - 365 * 86400,))
                        db.executemany("DELETE FROM plays WHERE device=?", ((ident,) for ident in pending))
                if readable and os.path.exists(retry):
                    os.remove(retry)
                pending.clear()
            except (OSError, sqlite3.Error) as exc:
                log.warning("Cannot prune device-history.db: %s", exc)
                if pending:
                    from app.config import atomic_write
                    try:
                        if not readable:
                            # Keep damaged data for recovery without blocking later removal attempts.
                            os.replace(retry, retry + ".damaged-" + os.urandom(6).hex())
                        atomic_write(retry, json.dumps(sorted(pending)).encode())
                    except OSError as error:
                        log.warning("Cannot save pending device removals: %s", error)

    def history(self, device, now, days):
        if not os.path.exists(self.history_path):
            return []
        try:
            with closing(sqlite3.connect(self.history_path, timeout=0.2)) as db:
                db.row_factory = sqlite3.Row
                return [dict(r, client=device["name"]) for r in db.execute(
                    """SELECT started, kind, channel_name, title, cast(round(watched_s) as integer) AS watched_s FROM plays
                       WHERE device=? AND started>=? AND watched_s>=10 AND (finished OR seen<=?)""",
                    (device["id"], now - days * 86400, now - PLAY_FOR))]
        except sqlite3.Error as exc:
            raise HistoryUnavailable from exc

    def needs_program(self, user, device, ip, play):
        """True when the program that is on is not known, or is over."""
        with self._lock:
            row = self._plays.get((user, device["id"] if device else ip, play))
            return bool(row) and row["state"] != "ended" and time.time() >= (row["program"] or {}).get("until", 0)

    def set_program(self, user, device, ip, play, target, program):
        """program: {"title", "start", "end"}, or None for a guide without one, asked again in 5 minutes."""
        with self._lock:
            row = self._plays.get((user, device["id"] if device else ip, play))
            if row and row["target"] == target:
                row["program"] = dict(program or {}, until=program["end"] if program else time.time() + 300)

    def rows(self):
        """The plays for the Status page, each with its "target" (kind, id)."""
        now = time.monotonic()
        with self._lock:
            self._drop_silent(now)
            out = []
            for key, p in self._plays.items():
                if p["state"] == "ended":
                    continue
                row = {k: v for k, v in p.items() if k not in ("totals", "samples", "recording_title", "identity", "seen", "wall_seen", "started", "elapsed", "play", "program", "failed")}
                row.update(key="~".join(key), seconds=round(now - p["started"], 1), reported=round(now - p["seen"], 1))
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
