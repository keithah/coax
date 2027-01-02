"""Recordings on disk: one folder per recording with recording.json, one <track>.jsonl of segment rows per track, the
segment files and positions.json."""
import bisect
import hashlib
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import nullcontext
from functools import lru_cache
from itertools import chain

from app import adbreaks
from app.config import _fsync_dir, atomic_write
from app.recordings import emsg, hls

log = logging.getLogger("coax.recordings")

_PRUNE = threading.Lock()   # only one retention scan at a time

FLOOR = 5 << 30   # bytes free below which nothing new is written
PLAYBACK_GRACE = 4 * 3600  # seconds after a media request during which cleanup leaves the recording alone
ROW_CACHE_BYTES = 8 << 20
ONE_PLAY = 120    # seconds in which a user's refused licenses are one play: it asks for a key per track, and again

# Ids and names arrive from URLs: always fullmatch, "$" would let a trailing newline through.
_ID = re.compile(r"[0-9a-f]{32}")
_TRACK = re.compile(r"[a-z0-9-]+")
_NAME = re.compile(r"[a-z0-9-]{1,64}\.(mp4|m4s|ts|aac)")


class Full(Exception):
    """The recordings disk is at its floor."""


def _open_json(path):
    """Return a context manager that yields a binary file handle on entry.

    It yields None only if the path is missing or a parent is not a directory.
    All other open errors and all read errors propagate to the caller.
    """
    try:
        return open(path, "rb")
    except (FileNotFoundError, NotADirectoryError):
        return nullcontext()


def _read_json(path):
    with _open_json(path) as handle:
        return json.load(handle) if handle is not None else None


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _date_entry(entry):
    return (isinstance(entry, list) and len(entry) in (2, 4)
            and _number(entry[0]) and _number(entry[1])
            and (len(entry) == 2 or (isinstance(entry[2], (str, type(None))) and _number(entry[3]))))


def _event_id(value):
    return value is None or type(value) in (str, int)


def _mpd_entry(event):
    if not isinstance(event, dict) or not _number(event.get("start")) or "cue" not in event:
        return False
    if event.get("duration") is not None and not _number(event["duration"]):
        return False
    if not _event_id(event.get("id")):
        return False
    cue = event["cue"]
    if cue is not None:
        if not isinstance(cue, list) or len(cue) != 4 or type(cue[0]) is not bool:
            return False
        if cue[1] is not None and not _number(cue[1]):
            return False
        if not _event_id(cue[3]):
            return False
        if cue[2] != "insert" and cue[2] not in adbreaks.admarks.STARTS:
            return False
    stops = event.get("stops", [])
    canceled = event.get("canceled")
    return (isinstance(stops, list) and all(kind in adbreaks.admarks.STARTS for kind in stops)
            and isinstance(canceled, list)
            and all(isinstance(pair, list) and len(pair) == 2 and pair[0] in ("insert", "segment")
                    and _event_id(pair[1]) for pair in canceled))


@lru_cache(maxsize=256)
def _warn_bad_ads(path, version):
    # Warn once per damaged file version, even if the player polls every second.
    log.warning("Ignoring invalid ad metadata for recording %s (%s)",
                os.path.basename(os.path.dirname(path)), os.path.basename(path))


def _ad_metadata(path, valid):
    # Ignore a damaged optional file as a unit. A partial history could lose a
    # cancellation. Still propagate disk errors to the writer.
    with _open_json(path) as handle:
        if handle is None:
            return []
        try:
            entries = json.load(handle)
            if isinstance(entries, list) and all(valid(entry) for entry in entries):
                return entries
        except (ValueError, OverflowError, RecursionError):
            pass
        _warn_bad_ads(path, _open_version(handle))
        return []


def _write_json(path, value):
    atomic_write(path, json.dumps(value).encode("utf-8"))


def _version(stat):
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def _open_version(handle):
    try:
        return _version(os.fstat(handle.fileno()))
    except OSError:
        return None  # an unavailable cache stamp must not interrupt recording


class Store:
    def __init__(self, root: str):
        self.root = root
        self._lock = threading.RLock()
        self._timelines = OrderedDict()
        self._growing = OrderedDict()  # track path -> (file version, unmodified rows)
        self._playing = {}   # last media request, monotonic seconds
        self._marked = {}   # monotonic time of the last playback marker write
        self._unreadable = set()   # ids all() has already warned about

    def usable(self) -> bool:
        return os.path.isdir(self.root) and os.access(self.root, os.W_OK)

    def full(self) -> bool:
        return shutil.disk_usage(self.root).free < FLOOR

    def _folder(self, rec_id):
        if not isinstance(rec_id, str) or not _ID.fullmatch(rec_id):
            return None
        folder = os.path.join(self.root, rec_id)
        if os.path.islink(folder):
            raise ValueError("a recording folder cannot be a symbolic link")
        try:
            os.stat(os.path.join(folder, "recording.json"))   # isfile() would call an unreadable folder missing
        except (FileNotFoundError, NotADirectoryError):
            return None
        return folder

    def _require(self, rec_id):
        # atomic_write makes missing folders, so without this a late write would bring a deleted recording back.
        folder = self._folder(rec_id)
        if folder is None:
            raise KeyError(rec_id)
        return folder

    def create(self, owner: str, channel: dict, provider_id: str, stream_id: str, start: float, end: float,
               copy: str, program: dict = None, tracks: list = (), profile: str = None) -> dict:
        recording = {"id": uuid.uuid4().hex, "owner": owner, "profiles": [profile] if profile else [],
                     "channel": {"uid": channel["uid"], "name": channel["name"]},
                     "provider": provider_id, "stream": stream_id, "start": start, "end": end, "copy": copy,
                     "systems": [], "key_ids": [], "state": "recording", "reason": "", "refused": [],
                     "tracks": list(tracks), "program": program}
        folder = os.path.join(self.root, recording["id"])
        os.mkdir(folder)   # not makedirs: a root that is not mounted must fail, not be created
        _write_json(os.path.join(folder, "recording.json"), recording)
        return recording

    def get(self, rec_id: str):
        folder = self._folder(rec_id)
        return _read_json(os.path.join(folder, "recording.json")) if folder else None

    def all(self) -> list:
        try:
            names = os.listdir(self.root)
        except FileNotFoundError:
            return []
        found = []
        for name in names:
            try:
                recording = self.get(name)
                # Retention acts on this id. A copied or damaged record must never select another folder.
                if recording is not None and (not isinstance(recording, dict) or recording.get("id") != name):
                    raise ValueError("recording id does not match its folder")
                if recording is not None and (recording.get("state") not in ("recording", "done", "stopped")
                                              or not all(type(recording.get(k)) in (int, float) for k in ("start", "end"))):
                    raise ValueError("invalid recording state or dates")
            except (OSError, ValueError) as error:
                if name not in self._unreadable:
                    self._unreadable.add(name)
                    log.warning("cannot read recording %s: %s", name, type(error).__name__)
                continue
            if recording:
                found.append(recording)
        return sorted(found, key=lambda recording: recording["start"], reverse=True)

    def update(self, rec_id: str, **fields) -> dict:
        with self._lock:
            path = os.path.join(self._require(rec_id), "recording.json")
            recording = _read_json(path)
            if recording is None:
                raise KeyError(rec_id)
            recording.update(fields)
            _write_json(path, recording)
            if recording["state"] != "recording":
                self._forget_rows(os.path.dirname(path))
            return recording

    def reown(self, mapping: dict) -> int:
        """Moves owners and resume points from account names (casefolded keys, "" for no sign-in) to user ids. The
        number of recordings that changed owner. OSError, after trying all of them, when one could not be moved."""
        changed, failed = 0, 0
        for rec_id in os.listdir(self.root):   # not all(): it passes over what it cannot read
            try:
                with self._lock:   # per recording: a recorder is writing beside this
                    recording = self.get(rec_id)
                    if recording is None:
                        continue
                    owner = recording.get("owner") if isinstance(recording, dict) else None
                    if not isinstance(owner, str):   # not counted: it would keep the others' names waiting for good
                        log.warning("recording %s names no owner", rec_id)
                        continue
                    folder = self._require(rec_id)
                    positions = self._positions(folder)
                    positions = positions if isinstance(positions, dict) else {}
                    moved = {mapping.get(user.casefold(), user): at for user, at in positions.items()}
                    if moved != positions:
                        _write_json(os.path.join(folder, "positions.json"), moved)
                    if owner.casefold() in mapping:
                        self.update(rec_id, owner=mapping[owner.casefold()])
                        changed += 1
            except (OSError, ValueError) as error:
                failed += 1
                log.warning("cannot change the owner of recording %s: %s", rec_id, type(error).__name__)
        if failed:
            raise OSError("%d recordings keep their old owner until the next start" % failed)
        return changed

    def refuse(self, rec_id: str, user: str, now: float):
        """Notes that the source gave no key for a play."""
        with self._lock:
            recording = self.get(rec_id)
            if recording is None:
                raise KeyError(rec_id)
            refused = recording["refused"]
            if not refused or refused[-1]["user"] != user or now - refused[-1]["time"] > ONE_PLAY:
                self.update(rec_id, refused=refused + [{"time": now, "user": user}])

    def delete(self, rec_id: str):
        with self._lock:
            folder = self._folder(rec_id)
            if not folder:
                return
            # recording.json goes last, so a delete cut short is still listed and can be run again.
            for entry in list(os.scandir(folder)):
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path)
                elif entry.name != "recording.json":
                    os.remove(entry.path)
            os.remove(os.path.join(folder, "recording.json"))
            os.rmdir(folder)
            self._playing.pop(rec_id, None)
            self._marked.pop(rec_id, None)
            self._timelines.pop(rec_id, None)
            self._forget_rows(folder)

    def _forget_rows(self, folder):
        for path in list(self._growing):
            if os.path.dirname(path) == folder:
                del self._growing[path]

    def _size(self, rec_id: str, seen: set) -> int:
        """Bytes of a recording's files not yet in seen: one file can be in two recordings (link)."""
        total = 0
        for folder, _dirs, files in os.walk(os.path.join(self.root, rec_id)):
            for name in files:
                try:
                    info = os.stat(os.path.join(folder, name))
                except OSError:   # deleted meanwhile
                    continue
                if (info.st_dev, info.st_ino) not in seen:
                    seen.add((info.st_dev, info.st_ino))
                    total += info.st_size
        return total

    def playing(self, rec_id):
        """Each media or position request protects a paused player for four hours, as for a live DRM play."""
        with self._lock:
            now = self._playing[rec_id] = time.monotonic()
            if rec_id not in self._marked or now - self._marked[rec_id] >= 60:
                self._marked[rec_id] = now
                try:
                    folder = self._folder(rec_id)
                    if folder:
                        # Keep protection across a restart without writing on every segment.
                        fd = os.open(os.path.join(folder, ".played"), os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                        try:
                            os.utime(fd)
                        finally:
                            os.close(fd)
                except (OSError, ValueError) as exc:
                    log.warning("could not save playback time for %s (%s)", rec_id, type(exc).__name__)

    def prune(self, keep_days: float, max_gb: float, now: float) -> list:
        """Deletes the recordings that ended more than keep_days ago, then the oldest ones until all of them
        together are at most max_gb. 0 is no limit. Never one still recording. Returns what was deleted."""
        if not (keep_days or max_gb):
            return []
        with _PRUNE:
            return self._prune(keep_days, max_gb, now)

    def _prune(self, keep_days, max_gb, now):
        removed, kept = [], []
        with self._lock:
            cutoff = time.monotonic() - PLAYBACK_GRACE
            self._playing = {k: v for k, v in self._playing.items() if v >= cutoff}
        failed = set()

        def remove(rec):
            try:
                with self._lock:
                    if rec["id"] in self._playing:
                        return False
                    if rec["id"] not in self._marked:
                        marker = os.path.join(self.root, rec["id"], ".played")
                        try:
                            age = time.time() - os.stat(marker, follow_symlinks=False).st_mtime
                        except FileNotFoundError:
                            pass
                        else:
                            if age < PLAYBACK_GRACE + 60:
                                return False
                    self.delete(rec["id"])
            except (OSError, ValueError) as error:
                log.warning("cannot delete recording %s: %s", rec["id"], type(error).__name__)
                failed.add(rec["id"])
                return False
            removed.append(rec)
            return True

        for rec in sorted(self.all(), key=lambda r: r["end"]):
            if keep_days and rec["state"] != "recording" and rec["end"] < now - keep_days * 86400:
                if remove(rec):
                    continue
            kept.append(rec)

        # Count a shared file against the last copy we could delete. Recount only after a
        # failed delete: it may have removed some files and left links to others.
        while max_gb:
            seen = set()
            candidates = [r for r in kept if r["state"] != "recording" and r["id"] not in failed]
            total = sum(self._size(r["id"], seen) for r in kept if r["state"] == "recording" or r["id"] in failed)
            sizes = {r["id"]: self._size(r["id"], seen) for r in reversed(candidates)}
            total += sum(sizes.values())
            for rec in candidates:
                if total <= max_gb * (1 << 30):
                    return removed
                if not remove(rec):
                    # Playback is temporary. Wait for the next scan rather than erase newer recordings.
                    if rec["id"] not in failed:
                        return removed
                    deleted = {r["id"] for r in removed}
                    kept = [r for r in kept if r["id"] not in deleted]
                    break
                total -= sizes[rec["id"]]
            else:
                break
        return removed

    def add_track(self, rec_id: str, track: dict):
        stored = {key: track[key] for key in ("id", "kind", "line")}
        # A source address is never written to disk. "" says the rendition has no playlist of its own.
        if track.get("url") == "":
            stored["url"] = ""
        with self._lock:
            recording = self.get(rec_id)
            if recording is None:
                raise KeyError(rec_id)
            self.update(rec_id, tracks=recording["tracks"] + [stored])

    def set_target(self, rec_id: str, track_id: str, target: int):
        """Keeps a track's target duration, the first one given: it may not change under a player."""
        with self._lock:
            recording = self.get(rec_id)
            if recording is None:
                raise KeyError(rec_id)
            tracks = [dict(track, target=target) if track["id"] == track_id and not track.get("target") else track
                      for track in recording["tracks"]]
            if tracks != recording["tracks"]:
                self.update(rec_id, tracks=tracks)

    def append(self, rec_id: str, track_id: str, row: dict):
        if not _TRACK.fullmatch(track_id):
            raise ValueError("bad track id %r" % track_id)
        line = json.dumps(row).encode("utf-8") + b"\n"
        with self._lock:
            path = os.path.join(self._require(rec_id), track_id + ".jsonl")
            with open(path, "a+b") as handle:
                cached = self._growing.pop(path, None)
                if cached and cached[0] != _open_version(handle):
                    cached = None
                if handle.tell():
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":   # a crash tore the last row: do not glue this one onto it
                        line = b"\n" + line
                handle.write(line)
                if cached:
                    handle.flush()
                    version = _open_version(handle)
                    if version and version[-1] == cached[0][-1] + len(line):
                        cached[1].append(json.loads(line))
                        self._remember(path, version, cached[1])

    def _remember(self, path, version, rows):
        # Limit retained tracks and their combined JSONL size on small hosts.
        if version[-1] > ROW_CACHE_BYTES:
            self._growing.pop(path, None)
            return
        self._growing[path] = version, rows
        self._growing.move_to_end(path)
        while len(self._growing) > 16 or sum(v[-1] for v, _ in self._growing.values()) > ROW_CACHE_BYTES:
            self._growing.popitem(last=False)

    def rows(self, rec_id: str, track_id: str, *, growing=False) -> list:
        """Growing snapshots share read-only rows. Replace individual rows to project corrections."""
        folder = self._folder(rec_id)
        if not folder or not _TRACK.fullmatch(track_id):
            return []
        path = os.path.join(folder, track_id + ".jsonl")
        try:
            with open(path, "rb") as handle:
                if growing:
                    # Only Store.append can extend a cached snapshot. Replacements
                    # and other writers force a fresh read, even on the same inode.
                    version = _open_version(handle)
                    with self._lock:
                        cached = self._growing.get(path)
                        found = cached[1].copy() if cached and cached[0] == version else None
                        if found is not None:
                            self._growing.move_to_end(path)
                    if found is None:
                        found = self._parse_rows(handle, rec_id, track_id)
                        with self._lock:
                            if version and version == _open_version(handle):
                                self._remember(path, version, found.copy())
                else:
                    found = self._parse_rows(handle, rec_id, track_id)
        except FileNotFoundError:
            return []
        if found and "zero" in found[0] and track_id.startswith("v"):
            try:
                events = _ad_metadata(os.path.join(folder, track_id + "-mpd.json"), _mpd_entry)
                if events:
                    found[0] = dict(found[0], mpd=events)
            except (OSError, ValueError):
                pass
        return found

    @staticmethod
    def _parse_rows(handle, rec_id, track_id):
        found = []
        for line in handle:
            try:
                found.append(json.loads(line))
            except ValueError:
                log.warning("skipping a torn row in %s/%s.jsonl", rec_id, track_id)
        return found

    def add_mpd(self, rec_id, track_id, events):
        """Retain distinct observations across manifest refreshes, including returns after a segment is saved."""
        if not _TRACK.fullmatch(track_id) or not track_id.startswith("v"):
            raise ValueError("bad video track")
        with self._lock:
            path = os.path.join(self._require(rec_id), track_id + "-mpd.json")
            previous = _ad_metadata(path, _mpd_entry)
            merged = list(emsg.distinct(chain(previous, events)))
            if merged != previous:
                _write_json(path, merged)

    def add_dates(self, rec_id, track_id, dates):
        """Keep absolute times and opaque range identities. A refresh need not read any segment history."""
        if not _TRACK.fullmatch(track_id) or not track_id.startswith("v"):
            raise ValueError("bad video track")
        with self._lock:
            path = os.path.join(self._require(rec_id), track_id + "-ads.json")
            # Old files hold pairs only. Match those by start on the first correction.
            previous = {}
            for a, b, *extra in _ad_metadata(path, _date_entry):
                ident, through = extra or (None, b)
                old, latest = previous.get((a, ident), (b, through))
                previous[a, ident] = min(old, b), max(latest, through)
            current = previous.copy()
            for (ident, start), end in dates.items():
                key = start, hashlib.sha256(ident.encode()).hexdigest()
                legacy = current.pop((start, None), (end, end))
                old, through = current.get(key, legacy)
                current[key] = min(old, end), max(through, end)
            if current != previous:
                _write_json(path, [[a, b, ident, through] for (a, ident), (b, through) in current.items()])

    def _dated_ads(self, rec_id, track_id, rows):
        dates = _ad_metadata(os.path.join(self.root, rec_id, track_id + "-ads.json"), _date_entry)
        if not dates:
            return
        # Older rows have anonymous spans. Discard those overlapping a retracted
        # interval before projecting all the still valid dates back onto the row.
        removed = [(entry[1], entry[3]) for entry in dates if len(entry) == 4 and entry[1] < entry[3]]
        dates = sorted((a, b) for a, b, *_ in dates if 0 < b - a <= adbreaks.admarks.LONGEST)
        for i, row in enumerate(rows):
            original = ads = row.get("ads", ())
            if "dated_ads" in row:
                at, cues = row["dated_ads"]
                # Reproject from the latest ranges, keeping independent cue tags.
                ads = original[:cues]
            elif "at" in row:
                at = row["at"]
                if removed and ads:
                    ads = [[a, b] for a, b in ads
                           if not any(at + a < stop and at + b > start for start, stop in removed)]
            else:
                continue
            length = row["duration"]
            first = bisect.bisect_left(dates, (at - adbreaks.admarks.LONGEST,))
            last = bisect.bisect_left(dates, (at + length,))
            for start, end in dates[first:last]:
                if end > at:
                    span = [max(0, start - at), min(length, end - at)]
                    if span not in ads:
                        if ads is original:
                            ads = list(original)
                        ads.append(span)
            if ads != original:
                rows[i] = dict(row, ads=ads)

    def ads(self, rec):
        """Reuse a timeline until the recording state, a track or its ad metadata changes."""
        rec_id = rec["id"]

        def read(key):
            return self.ad_rows(rec_id, key, growing=rec["state"] == "recording")

        folder = self._require(rec_id)

        def version_of(name):
            try:
                stat = os.stat(os.path.join(folder, name))
            except FileNotFoundError:
                return None
            return _version(stat)

        tracks = [(t["id"], t["kind"], t.get("target")) for t in rec["tracks"] if t.get("url") != ""]
        files = ["emsg.json"]
        for key, kind, _ in tracks:
            if not _TRACK.fullmatch(key):
                return hls.ads(rec, read)
            files.append(key + ".jsonl")
            if kind == "video":
                files.extend((key + "-ads.json", key + "-mpd.json"))
        try:
            version = rec["state"], tracks, tuple(map(version_of, files))
        except OSError:
            return hls.ads(rec, read)
        with self._lock:
            cached = self._timelines.get(rec_id)
            if cached and cached[0] == version:
                self._timelines.move_to_end(rec_id)
                return cached[1]
        result = hls.ads(rec, read)
        with self._lock:
            self._timelines[rec_id] = version, result
            self._timelines.move_to_end(rec_id)
            if len(self._timelines) > 32:
                self._timelines.popitem(last=False)
        return result

    def ad_rows(self, rec_id, track_id, *, growing=False):
        rows = self.rows(rec_id, track_id, growing=growing)
        if rows and track_id.startswith("v"):
            try:
                if "zero" not in rows[0]:
                    self._dated_ads(rec_id, track_id, rows)
                    return rows
                recovered = _read_json(os.path.join(self.root, rec_id, "emsg.json"))
                if isinstance(recovered, dict):
                    for i, row in enumerate(rows):
                        if "events" in recovered:
                            if row["file"] in recovered["events"]:
                                rows[i] = dict(row, emsg=recovered["events"][row["file"]])
                            continue
                        spans = recovered.get(row["file"])
                        if spans:
                            extra = [[a, b] for a, b in spans if 0 <= a < b <= row["duration"]]
                            rows[i] = dict(row, ads=row.get("ads", []) + extra)
            except (OSError, ValueError, TypeError):
                pass  # optional recovered metadata must not prevent playback
        return rows

    def has_rows(self, rec_id: str, track_id: str) -> bool:
        """Whether a segment of this track is saved, without reading hours of rows."""
        folder = self._folder(rec_id)
        if not folder or not _TRACK.fullmatch(track_id):
            return False
        try:
            with open(os.path.join(folder, track_id + ".jsonl"), "rb") as handle:
                return handle.readline().endswith(b"\n")
        except FileNotFoundError:
            return False

    def path(self, rec_id: str, name: str):
        """Where a media file of this recording is, or would be; None for any other name."""
        folder = self._folder(rec_id)
        if not folder or not _NAME.fullmatch(name):
            return None
        path = os.path.realpath(os.path.join(folder, name))
        return path if os.path.dirname(path) == os.path.realpath(folder) else None

    def write(self, rec_id: str, name: str, body: bytes):
        with self._lock:
            self._require(rec_id)
            path = self.path(rec_id, name)
            if path is None:
                raise ValueError("bad file name %r" % name)
            if self.full():
                raise Full()
            atomic_write(path, body)

    def link(self, from_id: str, to_id: str, name: str):
        """The file of one recording in another one too: the same file, or a copy where that cannot be."""
        with self._lock:
            self._require(from_id)
            self._require(to_id)
            source, path = self.path(from_id, name), self.path(to_id, name)
            if source is None or path is None:
                raise ValueError("bad file name %r" % name)
            if self.full():
                raise Full()
            try:
                os.link(source, path)
            except OSError:   # no hard links on this disk, or the name is there already
                with open(source, "rb") as handle:
                    atomic_write(path, handle.read())
            else:
                _fsync_dir(os.path.dirname(path))

    def _positions(self, folder) -> dict:
        try:
            return _read_json(os.path.join(folder, "positions.json")) or {}
        except ValueError:   # a lost resume point, not a reason to stop saving them
            log.warning("positions of recording %s are corrupt, starting over", os.path.basename(folder))
            return {}

    def position(self, rec_id: str, user: str) -> float:
        folder = self._folder(rec_id)
        positions = folder and self._positions(folder)
        return float((positions or {}).get(user, 0.0))

    def set_position(self, rec_id: str, user: str, seconds: float):
        with self._lock:
            folder = self._require(rec_id)
            positions = self._positions(folder)
            positions[user] = float(seconds)
            _write_json(os.path.join(folder, "positions.json"), positions)
