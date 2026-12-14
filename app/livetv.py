"""Live TV push syncer: keeps Jellyfin/Emby tuners+guides in step with coax lineups.

One LiveSyncer per destination (jellyfin, emby), connector injected (app.jellyfin.Jellyfin / app.emby.Emby,
whose provision/remove/live_status do the server calls). Shaped exactly like channels_dvr.Syncer: debounced
config listener, 300 s tick, in-memory baselines, owed retries. The XMLTV rebuild is asked at most once per
pass. A dest switched off is a pause (baselines kept, nothing deleted), like the DVR sync.
"""

import copy
import hashlib
import logging
import os
import threading
import time

from app import jellyfin as jellyfinmod
from app.guide import livetv as livetvdocs

log = logging.getLogger("coax.livetv")

TICK_SECONDS = 300        # look again this often with no config change (provider refreshes land via on_refresh too)


def live_on(cfg, dest):
    return ((cfg.get(dest) or {}).get("live_enabled")) is True


def _live_snapshot(cfg, lineup_id):
    """What the connector cares about: the numbered rows, the livetv documents' stamps, the Base URL."""
    from app.guide import output
    # M1: uuid/logo/group ride in the M3U beside id/number/name, so they belong in the hash.
    # M1 residual: so does tvc-guide-stationid (output.sends_station off the channel's guide
    # station_id and the lineup's guide mode; numbered rows carry no station of their own, and
    # the raw guide.station_id is the fallback when the lineup cannot be found). A station-only
    # change then re-provisions instead of leaving Jellyfin/Emby mapping the old station.
    lineup = output.find_lineup(cfg, lineup_id)
    if lineup is not None and lineup.get("sort") == "provider":
        # Parity with the livetv M3U (server.App.lineup_m3u): a provider-sorted lineup is ordered by
        # each channel's provider number, injected as _pnum on a deep copy (App.with_provider_numbers /
        # App.provider_num: the number_stream ref else the first stream, its catalog stream's "num").
        # Without it a provider renumbering changed the served M3U but not this snapshot, so the tuners
        # kept the old order. The catalogs are the same cache files App.catalogs reads.
        from app.providers import catalog as catalogmod
        cfg = copy.deepcopy(cfg)
        lineup = output.find_lineup(cfg, lineup_id)
        by_provider = {}
        for ch in cfg.get("channels") or []:
            ref = ch.get("number_stream") or (ch.get("streams") or [None])[0]
            num = ""
            if ref:
                pid = ref.get("provider")
                if pid not in by_provider:
                    try:
                        entry = catalogmod.load(pid)
                    except Exception:  # noqa: BLE001 - no catalog: "" like App.provider_num on a miss
                        log.exception("live snapshot: catalog of %s unreadable for provider numbers", pid)
                        entry = None
                    by_provider[pid] = {str(s.get("stream_id")): s
                                        for s in (entry or {}).get("streams") or [] if isinstance(s, dict)}
                stream = by_provider[pid].get(ref.get("stream_id"))
                num = str((stream or {}).get("num") or "")
            ch["_pnum"] = num

    def station_of(ch):
        if lineup is not None:
            return output.sends_station(lineup, ch)
        return ((ch.get("guide") or {}).get("station_id") or "")

    rows = [(str(ch.get("id")), number, name, ch.get("uuid") or "", ch.get("logo") or "",
             ch.get("group") or "", station_of(ch))
            for ch, number, name in output.numbered(cfg, lineup_id)]

    def stamp(path):
        try:
            st = os.stat(path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    # The rows hash covers everything the livetv M3U carries (order, numbers, names, uuids via the rows);
    # the programmes file's stamp covers guide churn the rows cannot see.
    return {
        "rows": hashlib.sha256(repr(rows).encode()).hexdigest(),
        "xml": stamp(livetvdocs.prog_path(lineup_id)),
        "base_url": ((cfg.get("server") or {}).get("base_url") or "").strip().rstrip("/"),
    }


def _default_xmltv_refresh(cfg):
    from app.guide import xmltv
    return xmltv.refresh(cfg, wait=False)


def _iso_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class LiveSyncer:
    """Keeps one dest's (Jellyfin's or Emby's) live tuners in step with coax. Register with the store."""

    def __init__(self, store, dest, connector, debounce=3.0, tick_seconds=TICK_SECONDS,
                 xmltv_refresh=None, snapshot_func=None, start=True):
        self.store = store
        self.dest = dest
        self.connector = connector
        self.debounce = debounce
        self.tick_seconds = tick_seconds
        self.xmltv_refresh = xmltv_refresh or _default_xmltv_refresh
        self.snapshot_func = snapshot_func or _live_snapshot
        self.lock = threading.RLock()        # one conversation with the dest server at a time
        self._state_lock = threading.Lock()
        self._wake = threading.Event()
        self._due = None
        self._stop = False
        self.baseline = {}                   # lineup id -> snapshot last synced
        self.results = {}                    # lineup id -> last sync result for the UI
        self._owed = set()                   # lineup ids whose last provision failed (retried every pass)
        self._running = 0
        try:
            self._mark_all(store.get())
        except Exception:  # noqa: BLE001 - the syncer must come up even if the first read fails
            log.exception("could not read the config for the %s live syncer", dest)
        self.thread = None
        if start:
            self.thread = threading.Thread(target=self._run, name="%s-live-sync" % dest, daemon=True)
            self.thread.start()

    # -- baselines ----------------------------------------------------------

    def _mark_all(self, cfg):
        """Remember the current state of every opted-in lineup, so a restart assumes the server has it."""
        if not live_on(cfg, self.dest):
            return
        for lineup in livetvdocs.dest_lineups(cfg, self.dest):
            try:
                self.baseline[lineup["id"]] = self.snapshot_func(cfg, lineup["id"])
            except Exception:  # noqa: BLE001 - one bad lineup must not stop the others being remembered
                log.exception("could not snapshot lineup %s for the %s live syncer", lineup["id"], self.dest)

    def mark_synced(self, lineup_id, cfg=None):
        cfg = cfg or self.store.get()
        with self.lock:
            self.baseline[lineup_id] = self.snapshot_func(cfg, lineup_id)

    # -- change hook --------------------------------------------------------

    def register(self):
        self.store.listeners.append(self.on_change)
        return self

    def on_change(self, old_cfg, new_cfg):
        """Config listener: (re)start the debounce timer."""
        with self._state_lock:
            self._due = time.monotonic() + self.debounce
        self._wake.set()

    def request(self):
        """Ask for a pass soon (provider refresh, Sync live now): due immediately, no debounce wait."""
        with self._state_lock:
            self._due = time.monotonic()
        self._wake.set()

    def stop(self):
        self._stop = True
        self._wake.set()

    def _run(self):
        while not self._stop:
            woken = self._wake.wait(self.tick_seconds)
            if self._stop:
                return
            if not woken:
                self.sync_all(tick=True)
                continue
            self._wake.clear()
            while not self._stop:            # wait until no change arrived for `debounce` seconds
                with self._state_lock:
                    due = self._due
                wait = (due or 0) - time.monotonic()
                if wait <= 0:
                    break
                self._wake.wait(wait)
                self._wake.clear()
            if self._stop:
                return
            with self._state_lock:
                self._running += 1
                self._due = None
            try:
                self.sync_all()
            finally:
                with self._state_lock:
                    self._running -= 1

    def busy(self):
        """True while a sync is due or running, so the UI knows a result is still coming."""
        with self._state_lock:
            return self._due is not None or self._running > 0

    # -- syncing ------------------------------------------------------------

    def sync_all(self, tick=False):
        """Push what changed for every opted-in lineup. Never raises."""
        with self._state_lock:
            self._running += 1
        try:
            self._sync_all(tick)
        finally:
            with self._state_lock:
                self._running -= 1

    def _sync_all(self, tick=False):
        try:
            cfg = self.store.get()
        except Exception:  # noqa: BLE001
            log.exception("%s live sync could not read the config", self.dest)
            return
        if not live_on(cfg, self.dest):
            return   # switched off is a pause: baselines kept, nothing deleted
        opted = [l["id"] for l in livetvdocs.dest_lineups(cfg, self.dest)]
        existing = {str(l.get("id")) for l in cfg.get("lineups") or []}
        refreshed = []
        with self.lock:
            for lineup_id in list(self.baseline):
                if lineup_id in opted:
                    continue
                if str(lineup_id) in existing:
                    # Still exists but no longer opted in (block stripped): provenance unknown, hands off.
                    self.baseline.pop(lineup_id, None)
                    self._owed.discard(lineup_id)
                    self.results.pop(lineup_id, None)
                else:
                    # The lineup is gone from config: best-effort remove (the connector reads its own
                    # state for the recorded Ids), then forget it locally whatever happened.
                    try:
                        self.connector.remove(lineup_id)
                    except Exception:  # noqa: BLE001 - a gone lineup must not wedge the pass
                        log.warning("%s live: removing gone lineup %s failed", self.dest, lineup_id, exc_info=True)
                    self.baseline.pop(lineup_id, None)
                    self._owed.discard(lineup_id)
                    self.results.pop(lineup_id, None)
        for lineup_id in opted:
            self._sync(cfg, lineup_id, force=False, tick=tick, refreshed=refreshed)

    def _sync(self, cfg, lineup_id, force=False, tick=False, refreshed=None):
        with self.lock:
            result = {"at": _iso_now(), "ok": True, "error": "", "created": False}
            try:
                new = self.snapshot_func(cfg, lineup_id)
                old = self.baseline.get(lineup_id)
                if old is None and not force:
                    self.baseline[lineup_id] = new    # first sight: just remember it
                    return None
                changed = force or lineup_id in self._owed or (old or {}) != new
                if not changed:
                    return None
                if refreshed is None:
                    refreshed = []
                if "done" not in refreshed:
                    refreshed.append("done")
                    try:
                        self.xmltv_refresh(cfg)
                    except Exception as exc:  # noqa: BLE001 - a failed rebuild must not block provisioning
                        log.warning("%s live: XMLTV refresh before provisioning %s failed: %s",
                                    self.dest, lineup_id, exc)
                answer = self.connector.provision(lineup_id)
                result["created"] = bool((answer or {}).get("created"))
                self.baseline[lineup_id] = self.snapshot_func(self.store.get(), lineup_id)
                self._owed.discard(lineup_id)
            except jellyfinmod.JellyfinError as exc:
                result.update(ok=False, error=str(exc))
                self._owed.add(lineup_id)
                log.warning("%s live sync for lineup %s failed: %s", self.dest, lineup_id, exc)
            except Exception as exc:  # noqa: BLE001 - the syncer must never raise
                result.update(ok=False, error=str(exc))
                self._owed.add(lineup_id)
                log.exception("%s live sync for lineup %s failed", self.dest, lineup_id)
            self.results[lineup_id] = result
            return copy.deepcopy(result)

    def sync_now(self, lineup_id):
        """Provision this lineup right away. Returns the result dict."""
        cfg = self.store.get()
        jellyfinmod._find_live_lineup(cfg, lineup_id)    # 404-shaped JellyfinError for an unknown lineup
        with self._state_lock:
            self._running += 1
        try:
            result = self._sync(cfg, lineup_id, force=True)
        finally:
            with self._state_lock:
                self._running -= 1
        return self.last_result(lineup_id) if result is not None else result

    def add(self, lineup_id):
        """Provision under the sync lock and remember the synced state, so the next pass does not repeat it."""
        with self.lock:
            before = self.baseline.get(lineup_id)
            refresh_failed = False
            try:
                self.xmltv_refresh(self.store.get())
            except Exception as exc:  # noqa: BLE001 - mirror _sync: log and continue to provision
                # M8 umbrella: a refresh failure here used to escape add() with nothing owed,
                # so the next pass took the lineup for synced and never retried. Log it, keep
                # the lineup owed (the guide may be stale) and still provision below; the next
                # pass retries whole and clears the debt when the refresh succeeds.
                refresh_failed = True
                log.warning("%s live: XMLTV refresh before provisioning %s failed: %s",
                            self.dest, lineup_id, exc)
                self._owed.add(lineup_id)
            try:
                answer = self.connector.provision(lineup_id)
            except Exception:
                # M8: any add() failure is owed, so the next pass retries without a snapshot change.
                self._owed.add(lineup_id)
                lineup = next((l for l in self.store.get().get("lineups") or [] if l.get("id") == lineup_id), {})
                if before is None and livetvdocs.DEST_BLOCKS[self.dest] in lineup:
                    self.baseline[lineup_id] = {}    # partial provision: the next pass retries whole
                raise
            self.mark_synced(lineup_id)
            if not refresh_failed:
                self._owed.discard(lineup_id)
            self.results[lineup_id] = {"at": _iso_now(), "ok": True, "error": "",
                                       "created": bool((answer or {}).get("created"))}
            return answer

    def forget(self, lineup_id):
        """Drop local sync state for a lineup (the Remove route already deleted its server objects)."""
        with self.lock:
            self.baseline.pop(lineup_id, None)
            self._owed.discard(lineup_id)
            self.results.pop(lineup_id, None)

    def last_result(self, lineup_id):
        return copy.deepcopy(self.results.get(lineup_id))

    def summary(self):
        """Status-line summary for the Settings card (no HTTP)."""
        cfg = self.store.get()
        block_key = livetvdocs.DEST_BLOCKS[self.dest]
        # M2: opted ids are reported regardless of the gate (presence = opt-in); the gate only
        # controls `enabled` below, so the Settings card can say "Live TV off" for opted lineups.
        opted = [l for l in (cfg.get("lineups") or []) if block_key in l]
        served = [l["id"] for l in opted]     # an empty block {} is still served (presence = opt-in); opted already filtered on it
        error = ""
        last_sync = None
        for res in self.results.values():
            if res.get("at") and (last_sync is None or res["at"] > last_sync):
                last_sync = res["at"]
            if not res.get("ok") and not error:
                error = res.get("error", "")
        shadowed = False
        for entry in (getattr(self.connector, "state", {}) or {}).get("livetv", {}).values():
            if isinstance(entry, dict) and entry.get("shadowed"):
                shadowed = True
        return {"enabled": live_on(cfg, self.dest), "lineups": [l["id"] for l in opted], "served": served,
                "last_sync": last_sync, "error": error, "syncing": self.busy(), "shadowed": shadowed}
