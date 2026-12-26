"""Recordings on disk: one folder per recording with recording.json, one <track>.jsonl of segment rows per track, the
segment files and positions.json."""
import json
import logging
import os
import re
import shutil
import threading
import uuid

from app.config import atomic_write

log = logging.getLogger("coax.recordings")

FLOOR = 5 << 30   # bytes free below which nothing new is written

# Ids and names arrive from URLs: always fullmatch, "$" would let a trailing newline through.
_ID = re.compile(r"[0-9a-f]{32}")
_TRACK = re.compile(r"[a-z0-9-]+")
_NAME = re.compile(r"[a-z0-9-]+\.(mp4|m4s|ts|aac)")


class Full(Exception):
    """The recordings disk is at its floor."""


def _read_json(path):
    try:
        with open(path, "rb") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None
    except ValueError as error:
        log.warning("cannot read %s: %s", path, error)
        return None


def _write_json(path, value):
    atomic_write(path, json.dumps(value).encode("utf-8"))


class Store:
    def __init__(self, root: str):
        self.root = root
        self._lock = threading.RLock()

    def usable(self) -> bool:
        return os.path.isdir(self.root) and os.access(self.root, os.W_OK)

    def _folder(self, rec_id):
        if not isinstance(rec_id, str) or not _ID.fullmatch(rec_id):
            return None
        folder = os.path.join(self.root, rec_id)
        return folder if os.path.isfile(os.path.join(folder, "recording.json")) else None

    def _require(self, rec_id):
        # atomic_write makes missing folders, so without this a late write would bring a deleted recording back.
        folder = self._folder(rec_id)
        if folder is None:
            raise KeyError(rec_id)
        return folder

    def create(self, owner: str, channel: dict, provider_id: str, stream_id: str, start: float, end: float,
               copy: str) -> dict:
        recording = {"id": uuid.uuid4().hex, "owner": owner,
                     "channel": {"uid": channel["uid"], "name": channel["name"]},
                     "provider": provider_id, "stream": stream_id, "start": start, "end": end, "copy": copy,
                     "systems": [], "key_ids": [], "state": "recording", "reason": "", "refused": [], "tracks": []}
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
        found = [recording for recording in map(self.get, names) if recording]
        return sorted(found, key=lambda recording: recording["start"], reverse=True)

    def update(self, rec_id: str, **fields) -> dict:
        with self._lock:
            path = os.path.join(self._require(rec_id), "recording.json")
            recording = _read_json(path)
            if recording is None:
                raise KeyError(rec_id)
            recording.update(fields)
            _write_json(path, recording)
            return recording

    def delete(self, rec_id: str):
        with self._lock:
            folder = self._folder(rec_id)
            if folder:
                shutil.rmtree(folder)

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

    def append(self, rec_id: str, track_id: str, row: dict):
        if not _TRACK.fullmatch(track_id):
            raise ValueError("bad track id %r" % track_id)
        line = json.dumps(row).encode("utf-8") + b"\n"
        with self._lock:
            with open(os.path.join(self._require(rec_id), track_id + ".jsonl"), "a+b") as handle:
                if handle.tell():
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":   # a crash tore the last row: do not glue this one onto it
                        line = b"\n" + line
                handle.write(line)

    def rows(self, rec_id: str, track_id: str) -> list:
        folder = self._folder(rec_id)
        if not folder or not _TRACK.fullmatch(track_id):
            return []
        try:
            with open(os.path.join(folder, track_id + ".jsonl"), "rb") as handle:
                lines = handle.read().splitlines()
        except FileNotFoundError:
            return []
        found = []
        for line in lines:
            try:
                found.append(json.loads(line))
            except ValueError:
                log.warning("skipping a torn row in %s/%s.jsonl", rec_id, track_id)
        return found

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
            if shutil.disk_usage(self.root).free < FLOOR:
                raise Full()
            atomic_write(path, body)

    def position(self, rec_id: str, user: str) -> float:
        folder = self._folder(rec_id)
        positions = folder and _read_json(os.path.join(folder, "positions.json"))
        return float((positions or {}).get(user, 0.0))

    def set_position(self, rec_id: str, user: str, seconds: float):
        with self._lock:
            path = os.path.join(self._require(rec_id), "positions.json")
            positions = _read_json(path) or {}
            positions[user] = float(seconds)
            _write_json(path, positions)
