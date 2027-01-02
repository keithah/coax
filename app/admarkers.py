"""Positive observations only. A playlist without an ad tells us nothing about the next one."""
import hashlib
import json
import logging
import os
import threading
import time

from app import adbreaks
from app.config import atomic_write

log = logging.getLogger("coax.server")
DAY = 86400
OBSERVED = {"hls-cue", "hls-daterange", "hls-scte35", "ts-scte35", "sei", "dash-scte35"}
# A direct player sees a manifest that the server never fetches. Keep its reports
# separate so an app cannot influence another viewer's handoff or skip decisions.
KINDS = OBSERVED | {"player-dash-scte35"}


class History:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "cache", "ad-markers.json")
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.rows = {}
        self.hls_kinds = {}
        self.dirty = False
        now = time.time()
        try:
            with open(self.path, "rb") as f:
                for provider, stream, kind, seen in json.load(f):
                    if (isinstance(provider, str) and isinstance(stream, str) and kind in KINDS
                            and type(seen) is int and seen <= now):
                        if seen <= now - 30 * DAY:
                            self.dirty = True
                            continue
                        self.rows[provider, stream, kind] = seen
        except FileNotFoundError:
            pass
        except (OSError, TypeError, ValueError, RecursionError):
            log.warning("Could not read ad marker history")

    def manifest(self, feed, text):
        """Observe an already fetched recording or relay playlist. No extra requests or playback state."""
        try:
            if "<MPD" in text[:4096]:
                if adbreaks.dash_cues(text.encode()):
                    self.note(feed, "dash-scte35")
            elif "#EXTM3U" in text and any(tag in text for tag in ("CUE-", "DATERANGE", "SCTE35")):
                for kind in self._hls_kinds(text):
                    self.note(feed, kind)
        except (ValueError, OverflowError, IndexError, TypeError):
            pass  # A bad cue cannot stop playback or a recording.

    def _hls_kinds(self, text):
        # Only marker tags affect the observed kinds. Cue tags take effect
        # with the next segment, so distinguish tags still waiting for one.
        digest = hashlib.sha256()
        waiting = False
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#"):
                if "CUE-" in line or "DATERANGE" in line or "SCTE35" in line:
                    digest.update(line.encode() + b"\n")
                    waiting = True
            elif line and waiting:
                digest.update(b"segment\n")
                waiting = False
        key = digest.digest()
        with self.lock:
            if key in self.hls_kinds:
                return self.hls_kinds[key]
        marks = adbreaks.admarks.Marks()
        adbreaks.of_hls(marks, text)
        kinds = tuple(marks.seen)
        with self.lock:
            self.hls_kinds[key] = kinds
            if len(self.hls_kinds) > 128:
                del self.hls_kinds[next(iter(self.hls_kinds))]
        return kinds

    def known(self, feed):
        with self.lock:
            return any(self.rows.get((str(feed[0]), str(feed[1]), kind), 0) > time.time() - 30 * DAY for kind in OBSERVED)

    def note(self, feed, kind):
        if not feed or kind not in KINDS:
            return
        now = int(time.time())
        key = str(feed[0]), str(feed[1]), kind
        with self.lock:
            if self.rows.get(key, 0) > now - DAY:
                return
            self.rows.pop(key, None)
            self.rows[key] = now
            while len(self.rows) > 10000:
                del self.rows[next(iter(self.rows))]
            self.dirty = True
        log.info("Ad marker %s on provider %s stream %s", kind, *key[:2])

    def prune(self, now):
        """Run at startup and daily, even when no new markers arrive."""
        with self.lock:
            for key, seen in list(self.rows.items()):
                if seen <= now - 30 * DAY:
                    del self.rows[key]
                    self.dirty = True
        self.flush()

    def persist(self, stopping):
        """Batch marker writes off the playback and recording threads."""
        while not stopping.wait(60):
            self.flush()

    def flush(self):
        # Serialize snapshots with pruning and shutdown. Notes during a write dirty the next one.
        with self.write_lock:
            with self.lock:
                if not self.dirty:
                    return
                snapshot = self.rows.copy()
                self.dirty = False
            try:
                atomic_write(self.path, json.dumps([[*k, v] for k, v in snapshot.items()]).encode())
            except OSError:
                with self.lock:
                    self.dirty = True
                log.warning("Could not save ad marker history")
