"""Daily cleanup of files coax no longer needs.

Engines write small state files in /tmp (one per channel, per shared session) and coax keeps caches in
<data>/cache. Without cleanup these pile up as channels, providers and lineups come and go. Once at start
and then every CLEANUP_INTERVAL, remove:

- <data>/device-history.db: sessions last reported over a year ago.
- /tmp: engine state files (hlsloop-*, tsloop-*) not touched for a day. A running engine rewrites its
  own file every second, so live channels are never affected.
- <data>/cache: half-written temp files older than a day, engine recording-job files older than a day,
  caches and guide indexes for providers, XMLTV sources and lineups that no longer exist, health history for deleted
  channels, and Gracenote region indexes not used for STALE_DAYS.
- <data>/cache/logos: channel logos (and their copies with the rewind mark) nobody asked for in STALE_DAYS.
- <data>/hlsseg: a direct-HLS lineup's stored segments of a channel not played for a day.
- <data>/captions: days of collected captions older than captionlog.DAYS.

Config backups are handled by app.snapshots and are not touched here. Never raises.
"""

import logging
import os
import re
import shutil
import threading
import time

log = logging.getLogger("coax.cleanup")

CLEANUP_INTERVAL = 24 * 3600
_STOP = threading.Event()


def stop():
    """Ask the daily-cleanup loop to end (shutdown)."""
    _STOP.set()
DAY = 24 * 3600
STALE_DAYS = 30
TMP_DIR = "/tmp"


def _age(path, now):
    try:
        return now - os.path.getmtime(path)
    except OSError:
        return 0


def _remove(path):
    try:
        os.remove(path)
        return 1
    except OSError:
        return 0


def _ids(items):
    return {str(x.get("id")) for x in items or [] if isinstance(x, dict) and x.get("id") is not None}


def run(cfg, data_dir, tmp_dir=TMP_DIR, now=None, prune_recordings=None, prune_markers=None):
    """One cleanup pass. Returns the number of files removed."""
    now = time.time() if now is None else now
    removed = 0

    # /tmp: engine state and hardware-probe files.
    try:
        for name in os.listdir(tmp_dir):
            if re.match(r"^(hlsloop|tsloop)-", name):
                path = os.path.join(tmp_dir, name)
                limit = 3600 if "-sync-" in name else DAY
                if os.path.isfile(path) and _age(path, now) > limit:
                    removed += _remove(path)
    except OSError:
        pass

    cache = os.path.join(data_dir, "cache")
    from app.guide import zap2it
    zapped = {os.path.basename(zap2it.path_of(x)) for x in zap2it.lineups(cfg)}
    providers = _ids(cfg.get("providers")) | _ids(cfg.get("xmltv_sources"))
    lineups = _ids(cfg.get("lineups"))
    channels = _ids(cfg.get("channels"))
    # the TV lineups coax lineups number from: their last good numbers stay even when refreshes keep failing
    numbering = {"lineup-numbers-%s.json" % l.get("number_lineup") for l in cfg.get("lineups") or []
                 if isinstance(l, dict) and l.get("number_lineup")}
    try:
        names = os.listdir(cache)
    except OSError:
        names = []
    for name in names:
        path = os.path.join(cache, name)
        m_plex = re.match(r"^plexguide-(.+?)(-stations\.json)?$", name)
        plex_fill = bool((cfg.get("plex_guide") or {}).get("enabled"))    # its store is "plexguide-plex"
        if (m_plex and m_plex.group(1) not in providers and not (plex_fill and m_plex.group(1) == "plex")
                and _age(path, now) > DAY):
            # a deleted Plex guide source's stored days (a folder) and station list (app.guide.plexguide)
            if os.path.isdir(path) and not m_plex.group(2):
                shutil.rmtree(path, ignore_errors=True)
                removed += 0 if os.path.exists(path) else 1
                continue
            if os.path.isfile(path) and m_plex.group(2):
                removed += _remove(path)
                continue
        if not os.path.isfile(path):
            continue
        age = _age(path, now)
        m_cat = re.match(r"^catalog-(.+)\.json$", name)
        m_ids = re.match(r"^xmltv-ids-(.+)\.json$", name)
        m_guide = re.match(r"^xmltv-(.+)\.xml$", name)
        m_prog = re.match(r"^livetv-prog-(.+)\.xml$", name)      # livetv programmes doc (prog_path)
        m_index = re.match(r"^guide-xmltv-(.+)\.db$", name)
        if name.startswith(".tmp") or name.endswith(".tmp"):
            stale = age > DAY
        elif re.match(r"^(hlsloop|tsloop)-jobs-", name):
            stale = age > DAY
        elif name.startswith("zap2it-"):
            stale = name not in zapped and age > DAY
        elif m_cat:
            stale = m_cat.group(1) not in providers and age > DAY
        elif m_ids:
            stale = m_ids.group(1) not in providers and age > DAY
        elif m_prog:
            # livetv-prog-<lineup>.xml is the livetv programmes file of a lineup (app.guide.livetv.prog_path):
            # kept however old while the lineup exists, aged out a day after it goes. Its own prefix keeps it
            # out of the xmltv-<lineup>.xml namespace below (a lineup called prog-foo no longer collides).
            stale = m_prog.group(1) not in lineups and age > DAY
        elif m_guide:
            gid = m_guide.group(1)
            # A live lineup's own guide is kept however old — even when its id starts
            # with prog- (then xmltv-prog-foo.xml IS prog-foo's guide, not a legacy
            # programmes file). Everything else old goes, legacy xmltv-prog-* included:
            # a legacy file's gid is prog-<lineup>, which is in lineups only when that
            # very lineup exists, and then the file is its guide by the rule above.
            stale = gid not in lineups and age > DAY
        elif m_index:
            stale = m_index.group(1) not in providers and age > DAY
        elif name.startswith("gracenote-index-") or name.startswith("lineup-numbers-"):
            stale = name not in numbering and age > STALE_DAYS * DAY
        else:
            stale = False
        if stale:
            removed += _remove(path)

    # Channel logos (app.logos) nobody asked for: one in use is renewed, or counted as renewed, every week.
    logos = os.path.join(cache, "logos")
    try:
        for name in os.listdir(logos):
            if _age(os.path.join(logos, name), now) > (1 if name.endswith(".tmp") else STALE_DAYS) * DAY:
                removed += _remove(os.path.join(logos, name))
    except OSError:
        pass

    # Direct-HLS segment stores, one folder per channel session (hub.segstore_dir). A playing channel writes a
    # segment every few seconds; a store is kept after its session only for a warm resume minutes later.
    stores = os.path.join(data_dir, "hlsseg")
    try:
        for name in os.listdir(stores):
            path = os.path.join(stores, name)
            if os.path.isdir(path) and _age(path, now) > DAY:
                shutil.rmtree(path, ignore_errors=True)
                removed += 0 if os.path.exists(path) else 1
    except OSError:
        pass

    from app import captionlog
    try:
        removed += sum(_remove(path) for path in captionlog.old(data_dir, now))
    except OSError:
        pass

    try:
        if prune_markers is not None:
            prune_markers(now)
    except Exception:  # noqa: BLE001 - the rest of the cleanup goes on
        log.exception("cleanup: could not delete expired ad markers")

    # Recordings past the limits in Settings > General > Recordings (0: no limit). Also done after each recording.
    try:
        if prune_recordings is not None:
            # The same worker handles daily and end-of-recording scans so removal notices stay ordered.
            prune_recordings()
    except Exception:  # noqa: BLE001 - the rest of the cleanup goes on
        log.exception("cleanup: could not delete old recordings")

    history = os.path.join(cache, "history")
    try:
        for name in os.listdir(history):
            path = os.path.join(history, name)
            m = re.match(r"^(.+)\.jsonl(\.tmp)?$", name)
            if m and os.path.isfile(path):
                gone = m.group(1) not in channels or m.group(2)
                if (gone and _age(path, now) > DAY) or _age(path, now) > STALE_DAYS * DAY:
                    removed += _remove(path)
    except OSError:
        pass
    return removed


def start(store, data_dir, interval=CLEANUP_INTERVAL, prune_recordings=None, prune_history=None, prune_markers=None):
    def loop():
        while not _STOP.is_set():
            try:
                n = run(store.get(), data_dir, prune_recordings=prune_recordings, prune_markers=prune_markers)
                if n:
                    log.info("cleanup: removed %d old file%s", n, "" if n == 1 else "s")
            except Exception:  # noqa: BLE001 - cleanup never takes coax down
                log.exception("cleanup failed")
            if prune_history is not None:
                try:
                    prune_history()
                except Exception:  # noqa: BLE001 - retry at the next daily cleanup
                    log.exception("cleanup: could not prune device history")
            _STOP.wait(interval)
    threading.Thread(target=loop, name="coax-cleanup", daemon=True).start()
    log.info("cleanup: daily, for old engine state, caches and expired history")
