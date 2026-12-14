"""Record on the Sports page: the games the user asked coax to record, held until Channels DVR has the recording
(docs/superpowers/specs/2026-12-11-sports-design.md, "Every game opens", "Recording").

A request is held from the press of Record (any time before the start, even days ahead and before the game has a
channel) to the game's end. The DVR syncer (app.channels_dvr.Syncer._record) schedules it once the game's channel
has the game's program in Channels DVR's guide, and tries again at each pass until Channels DVR has it.

Stored in <data>/sports-record.json (data, never config): {game key: request}, a request being
{"state": "held", "scheduled" or "failed", "start", "end", "added", "job_id", "error"}. "added": Record put the game
in the guide itself (a guide entry of kind game), so Cancel and the end take that entry out again; "job_id": the
Channels DVR job coax made ("" when the DVR already had one, which coax never deletes). A request is dropped after
the game's end. Keys follow a better source's copy (index.renamed), like the game channels.
"""

import json
import logging
import os
import threading
import time

from app import config as configmod

from . import guide

log = logging.getLogger("coax.sports.record")

FILE = "sports-record.json"
_lock = threading.RLock()


def path():
    return os.path.join(configmod.DATA_DIR, FILE)


def _load():
    try:
        with open(path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.exception("could not read %s; no held recordings until the next Record", path())
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _save(data, must=False):
    """Write the requests file. must=True propagates OSError: hold/drop/scheduled must not report a state
    change that never reached disk (the DVR syncer reads the file; a job whose id was not saved can never be
    cancelled). Best-effort saves (key migration, the failed annotation) stay logged-only. (CodeRabbit review)"""
    try:
        configmod.atomic_write(path(), json.dumps(data, sort_keys=True).encode("utf-8"))
    except OSError:
        log.exception("could not write %s", path())
        if must:
            raise


def _current():
    """The stored requests under the keys the index has for their games now; saved when one moved."""
    data = _load()
    from . import index     # here: the index imports guide, which this module imports
    moved = index.renamed(list(data)) if data else {}
    if moved:
        data = {moved.get(k, k): v for k, v in data.items()}
        _save(data)
    return data


def requests(now=None):
    """{game key: request} of every held request whose game is not over."""
    now = time.time() if now is None else now
    with _lock:
        return {k: v for k, v in _current().items() if v.get("end", 0) > now}


def public(request):
    """What the browser sees of a request: None, or {"state", "error"}."""
    return {"state": request.get("state") or "held", "error": request.get("error") or ""} if request else None


def hold(game, added):
    """Hold a request for this index game (start, expected end); a request already held is kept as it is."""
    with _lock:
        data = _current()
        if game["key"] not in data:
            data[game["key"]] = {"state": "held", "start": int(game["start"]), "end": _until(game),
                                 "added": bool(added), "job_id": "", "error": ""}
            _save(data, must=True)
        return data[game["key"]]


def drop(key):
    """Take the request off; the dropped request (None when there was none). The key is resolved first, so a
    caller holding the key from before the game moved to a better source still cancels it (CodeRabbit review)."""
    with _lock:
        data = _current()
        from . import index
        gone = data.pop(index.renamed([key]).get(key, key), None)
        if gone is not None:
            _save(data, must=True)
        return gone


def scheduled(key, job_id, end=None, at=None):
    """Mark the request scheduled with the Channels DVR job coax made ("" for one the DVR already had), for the
    program starting at `at`. False when the request was cancelled meanwhile (the caller then deletes the job it
    made)."""
    with _lock:
        data = _current()
        if key not in data:
            return False
        data[key].update(state="scheduled", job_id=job_id, error="", at=at)
        if end:
            data[key]["end"] = max(data[key].get("end", 0), int(end))
        _save(data, must=True)
        return True


def rehold(key):
    """Back to held, its job forgotten: the game moved and the caller deleted the job made for the old time."""
    with _lock:
        data = _current()
        if key in data:
            data[key].update(state="held", job_id="", at=None)
            _save(data, must=True)


def failed(key, error, posted=None):
    """Mark the request failed with Channels DVR's reason. True when the reason is new (the caller logs it once).
    posted: the program start of a job request that got no answer. Channels DVR may have made the job, and the
    next pass must know the job it then finds is coax's own."""
    with _lock:
        data = _current()
        if key not in data:
            return False
        new = data[key].get("state") != "failed" or data[key].get("error") != error
        if new or (posted is not None and data[key].get("posted") != posted):
            data[key].update(state="failed", error=error)
            if posted is not None:
                data[key]["posted"] = posted
            _save(data)
        return new


def _until(game):
    """When a request for this index game ends: its expected end (guide.end), or for an untimed game (start: 12:00
    UTC of its date) the end of that date everywhere, as guide.plan keeps it."""
    return guide.end(game) if game.get("timed", True) else int(game["start"]) + guide.AHEAD


def expire(store, now=None):
    """Drop the requests whose game is over, and the guide entries Record added for them. A request past its stored
    end whose game the index still lists later (postponed, or an untimed game given a time) is kept with the new
    start and end. Never raises."""
    now = time.time() if now is None else now
    try:
        from . import index
        with _lock:
            data = _current()
            over = {k: v for k, v in data.items() if v.get("end", 0) <= now}
            if not over:
                return []
            for g in index.followed((), (), list(over)):
                if g["key"] in over and _until(g) > now:
                    data[g["key"]].update(start=int(g["start"]), end=_until(g))
                    del over[g["key"]]
            # The request stays, flagged for cleanup, until its guide entry is out: deleting it first would
            # lose the `added` marker when unpick's config save fails, and the entry would never be removed.
            for k in over:
                data[k]["cleanup"] = True
            _save(data, must=True)
            pending = [k for k, v in over.items() if v.get("added")]
            if not pending:
                for k in over:
                    data.pop(k, None)
                _save(data, must=True)
                return list(over)
        unpick(store, pending)
        with _lock:
            data = _current()
            for k in over:
                if data.get(k, {}).get("cleanup"):
                    data.pop(k, None)
            _save(data, must=True)
        return list(over)
    except Exception:  # noqa: BLE001 - the next pass tries again
        log.exception("could not drop the recordings of games that are over")
        return []


def unpick(store, keys):
    """Take these games' own guide entries (kind game) out of the config, under any key they were stored at."""
    if not keys:
        return
    from . import index
    keys = set(keys)

    def mutate(cfg):
        entries = cfg["sports"]["guide"]
        games = [e["key"] for e in entries if e["kind"] == "game"]
        moved = index.renamed(games) if games else {}
        cfg["sports"]["guide"] = [e for e in entries if not (
            e["kind"] == "game" and (e["key"] in keys or moved.get(e["key"]) in keys))]
    store.update(mutate)
