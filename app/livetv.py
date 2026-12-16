"""Live TV push syncer: keeps Jellyfin/Emby tuners+guides in step with coax lineups.

One LiveSyncer per destination (jellyfin, emby), connector injected (app.jellyfin.Jellyfin / app.emby.Emby,
whose provision/remove/live_status do the server calls). Shaped exactly like channels_dvr.Syncer: debounced
config listener, 300 s tick, in-memory baselines, owed retries. The XMLTV rebuild is asked at most once per
pass. A dest switched off is a pause (baselines kept, nothing deleted), like the DVR sync.
"""

import copy
import hashlib
import json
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


def make_prog_sync(get_browser, get_cfg=None):
    """The prog_sync callback a LiveSyncer settles with: prepare_lineups for just the one
    lineup. One definition for main's started syncers and the server's lazy one, so the
    settle-before-snapshot loop fix they share cannot drift between the two wirings.
    get_browser is called per settle (the browser may be made lazily)."""
    def _prog_sync(cfg, lineup_id):
        livetvdocs.prepare_lineups(cfg, get_browser(), only={lineup_id}, get_cfg=get_cfg)

    return _prog_sync


def _dest_identity(cfg, dest):
    """The destination server's identity: its normalized URL. A replaced server gets a fresh
    registration even when coax's Base URL and the lineup are unchanged."""
    return (str(((cfg.get(dest) or {}).get("url") or ""))).strip().rstrip("/")


def _sans_xml(snap):
    """A snapshot without its programmes-file stamp: guide-only churn (the stamp) never
    counts as a change worth a refresh or a provision — dests pull the guide live."""
    return {k: v for k, v in (snap or {}).items() if k != "xml"}


def _live_snapshot(cfg, lineup_id, dest=None):
    """What the connector cares about: the numbered rows, the livetv documents' stamps, the Base URL,
    and (when dest is known) the destination server's identity."""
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
            # A list, not a tuple: the snapshot is persisted as JSON and loaded back as
            # lists, so a tuple here would never compare equal after a restart and
            # every lineup would be re-provisioned on the first pass.
            return [st.st_mtime_ns, st.st_size]
        except OSError:
            return None

    # The rows hash covers everything the livetv M3U carries (order, numbers, names, uuids via the rows);
    # the programmes file's stamp is recorded in the baseline but guide-only churn is absorbed
    # there, not re-provisioned (dests pull the guide from coax's live URL).
    snap = {
        "rows": hashlib.sha256(repr(rows).encode()).hexdigest(),
        # The lineup's own name rides in the dest tuner's FriendlyName ("coax <name>"):
        # a rename-only change must re-provision or the dest keeps the stale name forever.
        "lineup_name": (lineup.get("name") or "") if lineup else "",
        "xml": stamp(livetvdocs.prog_path(lineup_id)),
        "base_url": ((cfg.get("server") or {}).get("base_url") or "").strip().rstrip("/"),
    }
    if dest is not None:
        snap["dest_url"] = _dest_identity(cfg, dest)
    return snap


def _default_xmltv_refresh(cfg):
    from app.guide import xmltv
    return xmltv.refresh(cfg, wait=False)


def _summary_entry(summary, lineup_id):
    """This lineup's row in an xmltv.refresh summary, or None.

    The real refresh keys its summary by str(lineup id) (xmltv.build_plan), so when the
    id as held in config is not a string, fall back to its string key."""
    if not isinstance(summary, dict):
        return None
    lineups = summary.get("lineups")
    if not isinstance(lineups, dict):
        return None
    entry = lineups.get(lineup_id)
    if entry is None and not isinstance(lineup_id, str):
        entry = lineups.get(str(lineup_id))
    return entry


def _xmltv_summary_failed(summary, lineup_id):
    """True when an xmltv.refresh summary says this lineup's guide was not rebuilt.

    xmltv.refresh never raises for a provider failure: it keeps the previous guide
    file and reports the lineup as {"ok": False} in the summary's "lineups". A
    summary that is absent or silent about the lineup is not a failure (older
    refresh callables return None, and a lineup the refresh did not write about
    kept whatever it had)."""
    entry = _summary_entry(summary, lineup_id)
    return isinstance(entry, dict) and entry.get("ok") is False


def _iso_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class LiveSyncer:
    """Keeps one dest's (Jellyfin's or Emby's) live tuners in step with coax. Register with the store."""

    def __init__(self, store, dest, connector, debounce=3.0, tick_seconds=TICK_SECONDS,
                 xmltv_refresh=None, snapshot_func=None, start=True, prog_sync=None):
        self.store = store
        self.dest = dest
        self.connector = connector
        self.debounce = debounce
        self.tick_seconds = tick_seconds
        self.xmltv_refresh = xmltv_refresh or _default_xmltv_refresh
        self.snapshot_func = snapshot_func or (lambda cfg, lineup_id: _live_snapshot(cfg, lineup_id, dest))
        # Settles this lineup's programmes document after a refresh: a callable (cfg, lineup_id)
        # that brings prog_path up to date synchronously (main wires guide.livetv.prepare_lineups,
        # the Timer's own synchronous regen). None leaves the document to that Timer, and a changed
        # stamp then re-provisions on a later pass — the behaviour before the loop fix.
        self.prog_sync = prog_sync
        self.lock = threading.RLock()        # one conversation with the dest server at a time
        self._state_lock = threading.Lock()
        self._wake = threading.Event()
        self._due = None
        self._stop = False
        self.baseline = {}                   # lineup id -> snapshot last applied to the dest
        self.results = {}                    # lineup id -> last sync result for the UI
        self._owed = set()                   # lineup ids whose last provision or refresh failed (retried every pass)
        self._queue_gen = {}                 # lineup id -> queue() count: a queue landing mid-provision must survive that provision's settle
        self._gone_gen = {}                  # lineup id -> seed_gone() count: a seeding landing mid-sweep must survive that sweep's discard
        self._cfg_gen = 0                    # meaningful config saves: an A->B->A save during provisioning is invisible to snapshot compares
        self._gone = set()                   # deleted lineup ids whose remote cleanup is still owed
        self._state_corrupt = False          # the saved state was unreadable: nothing is known applied
        self._running = 0
        try:
            self._mark_all(store.get())
        except Exception:  # noqa: BLE001 - the syncer must come up even if the first read fails
            log.exception("could not read the config for the %s live syncer", dest)
        self.thread = None
        if start:
            if self._owed or self._gone:
                # Restored debt should not wait out the first tick: wake an immediate pass.
                with self._state_lock:
                    self._due = time.monotonic()
                self._wake.set()
            self.thread = threading.Thread(target=self._run, name="%s-live-sync" % dest, daemon=True)
            self.thread.start()

    # -- baselines ----------------------------------------------------------

    def _state_path(self):
        data_dir = getattr(self.store, "data_dir", "") or ""
        if not data_dir:
            return ""
        return os.path.join(data_dir, "cache", "livetv-%s.json" % self.dest)

    def _load_state(self, cfg):
        """The applied snapshots, owed ids and pending cleanups saved by the last run.

        A state file written for another destination URL is kept, not discarded: its applied
        snapshots carry the old URL, so every changed lineup is pushed to the new server (and
        the connector ignores recorded Ids from the old server). Discarding them would let the
        first-sight rule assume the new server already has everything."""
        path = self._state_path()
        if not path:
            return {}
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return {}
        except Exception:  # noqa: BLE001 - a corrupt state file must not stop the syncer
            self._state_corrupt = True
            log.warning("%s live: unreadable state file %s; starting with no applied snapshots",
                        self.dest, path, exc_info=True)
            return {}
        if not isinstance(data, dict):
            self._state_corrupt = True
            return {}
        # Parseable but the wrong shape counts as corrupt, exactly like unreadable: nothing
        # can be trusted from it (applied snapshots, owed ids, pending cleanups are the three
        # fields _persist writes, each with its own type). A MISSING key keeps its old meaning
        # (_mark_all reads it as empty): only a present field of the wrong type is corrupt.
        # A missing FILE never reaches here: it is a genuine first sight (see the handler above).
        wrong = [key for key, kind in (("applied", dict), ("owed", list), ("gone", list))
                 if key in data and not isinstance(data[key], kind)]
        if wrong:
            self._state_corrupt = True
            log.warning("%s live: state file %s holds %s of the wrong type; starting with "
                        "no applied snapshots", self.dest, path, ", ".join(wrong))
            return {}
        saved = str(data.get("dest_url") or "")
        now = _dest_identity(cfg, self.dest)
        if saved and now and saved != now:
            log.info("%s live: destination address changed from %s to %s; reconciling registrations",
                     self.dest, saved, now)
        return data

    def _persist(self):
        """Save the applied snapshots, owed ids and pending cleanups (best effort, serialized
        on _state_lock so a queue/seed marking from another thread persists a whole snapshot,
        never an interleaved one)."""
        with self._state_lock:
            self._persist_locked()

    def _persist_locked(self):
        """_persist's body; _state_lock held (or the operation lock's own critical section)."""
        path = self._state_path()
        if not path:
            return
        try:
            from app.providers.catalog import atomic_write_json
            # Copy first (retrying briefly): a pass thread mutates these collections under
            # the operation lock while a queue/seed marking persists under _state_lock;
            # serializing the live dicts could raise RuntimeError mid-copy and lose the
            # very intent this persist exists to save. The copies are private once taken.
            payload = None
            for _attempt in range(3):
                try:
                    payload = {
                        "version": 1,
                        "dest_url": _dest_identity(self.store.get(), self.dest),
                        "applied": dict(self.baseline),
                        "owed": sorted(self._owed),
                        "gone": sorted(self._gone),
                    }
                    break
                except RuntimeError:
                    continue
            if payload is None:
                log.warning("%s live: could not snapshot state (collections kept changing)", self.dest)
                return
            atomic_write_json(path, payload)
        except Exception:  # noqa: BLE001 - state saving must never break a sync pass
            log.exception("%s live: could not save state", self.dest)

    def _mark_all(self, cfg):
        """Restore the applied snapshots saved before a restart. A lineup whose saved snapshot
        differs from the current config is pushed by the next pass; without a saved snapshot
        (a new opt-in) the current state is remembered, as before. Owed ids and pending
        cleanups also survive a restart."""
        saved = self._load_state(cfg)
        applied = saved.get("applied") if isinstance(saved.get("applied"), dict) else {}
        for lineup_id in saved.get("owed") or []:
            if isinstance(lineup_id, str):
                self._owed.add(lineup_id)
        for lineup_id in saved.get("gone") or []:
            if isinstance(lineup_id, str):
                self._gone.add(lineup_id)
        for lineup_id, snap in applied.items():
            if isinstance(lineup_id, str) and isinstance(snap, dict):
                self.baseline[lineup_id] = copy.deepcopy(snap)
        existing = {str(l.get("id")) for l in cfg.get("lineups") or []}
        for lineup_id in (getattr(self.connector, "state", {}) or {}).get("livetv") or {}:
            if str(lineup_id) not in existing:
                self._gone.add(str(lineup_id))    # deleted while coax was not watching
        # A corrupt state file left nothing known-applied: with no saved snapshots the
        # first-sight rule below would assume the dest server already has everything,
        # so seed every opted lineup as owed and let the next pass re-provision them
        # (provisioning is idempotent). A missing file is a genuine first sight.
        # The seeding runs with the gate either way (presence of the dest block is the
        # opt-in, as in summary()): persisting the debt now means a gate-off restart does
        # not lose it, and the gate-on pass that follows provisions the seeded lineups.
        corrupt = self._state_corrupt
        if corrupt:
            try:
                self._state_corrupt = False       # consumed: seeded once, never re-seeded
                block_key = livetvdocs.DEST_BLOCKS[self.dest]
                for lineup in cfg.get("lineups") or []:
                    lineup_id = lineup.get("id")
                    if lineup_id is None or block_key not in lineup or str(lineup_id) in self.baseline:
                        continue
                    self._owed.add(lineup_id)
                self._persist()                   # the debt (and the consumed flag) survives the restart
            except Exception:  # noqa: BLE001 - seeding must not stop the syncer coming up
                log.exception("could not seed owed lineups from the corrupt state of the %s live syncer",
                              self.dest)
        if not live_on(cfg, self.dest):
            return
        for lineup in livetvdocs.dest_lineups(cfg, self.dest):
            lineup_id = lineup["id"]
            if lineup_id in self.baseline:
                continue
            # A missing syncer state file must not baseline a re-pointed destination as
            # already provisioned: the connector's own record says which server its ids
            # belong to — a different current destination means owed, not first-sight.
            _entry = ((getattr(self.connector, "state", {}) or {}).get("livetv") or {}).get(lineup_id) or {}
            _block = lineup.get(livetvdocs.DEST_BLOCKS[self.dest]) or {}
            _dests = {str(d).strip().rstrip("/") for d in (_entry.get("dest_url"), _block.get("dest_url")) if d}
            if _dests and _dest_identity(cfg, self.dest) not in _dests:
                self._owed.add(lineup_id)
                continue
            try:
                self.baseline[lineup_id] = self.snapshot_func(cfg, lineup_id)
            except Exception:  # noqa: BLE001 - one bad lineup must not stop the others being remembered
                log.exception("could not snapshot lineup %s for the %s live syncer", lineup_id, self.dest)

    def mark_synced(self, lineup_id, cfg=None, snapshot=None):
        with self.lock:
            self.baseline[lineup_id] = (copy.deepcopy(snapshot) if snapshot is not None
                                        else self.snapshot_func(cfg or self.store.get(), lineup_id))
            self._persist()

    # -- change hook --------------------------------------------------------

    def register(self):
        self.store.listeners.append(self.on_change)
        return self

    def _meaningful_change(self, old_cfg, new_cfg):
        """Did this save change anything a provisioning pass reads?

        The connector's own bookkeeping writes (_live_save stamping tuner/guide ids into
        the lineup's dest block) must not count: while a lineup is owed after a failed
        guide refresh, each such write used to wake the worker, whose next pass wrote
        again — a self-sustaining provisioning loop at debounce pace instead of the
        300 s tick retry. A pass reads the live gate, the dest's address/credential, and
        each opted lineup's snapshot (rows, Base URL, dest identity); a save touching
        none of those needs no pass. Anything unreadable counts as meaningful."""
        if old_cfg is None or new_cfg is None:
            return True
        try:
            if live_on(old_cfg, self.dest) != live_on(new_cfg, self.dest):
                return True
            old_dest, new_dest = old_cfg.get(self.dest) or {}, new_cfg.get(self.dest) or {}
            for key in ("url", "token", "api_key", "live_enabled", "enabled"):
                if old_dest.get(key) != new_dest.get(key):
                    return True
            if (old_cfg.get("sports") or {}).get("guide") != (new_cfg.get("sports") or {}).get("guide"):
                # Follows change the game channels file ASYNC (the sports thread replans
                # ~0.25 s later): both snapshots here would read the same current file
                # and compare equal, suppressing the very wakeup the replan needs.
                return True
            old_opted = {l["id"] for l in livetvdocs.dest_lineups(old_cfg, self.dest)}
            new_opted = {l["id"] for l in livetvdocs.dest_lineups(new_cfg, self.dest)}
            if old_opted != new_opted:
                return True
            # Cheap slice first: snapshot_func runs output.numbered per lineup (and, for
            # provider-sorted lineups, deep-copies the config and loads provider catalogs
            # from disk) — far too much to run synchronously inside every save, on both
            # dest syncers. The snapshot reads only these inputs (plus the dest settings
            # compared above): Base URL, lineups sans dest blocks, channels, provider
            # identity/enabled/type. Equal slices cannot change any snapshot.
            def _slice(cfg):
                blocks = set(livetvdocs.DEST_BLOCKS.values())
                return (
                    ((cfg.get("server") or {}).get("base_url") or ""),
                    [{k: v for k, v in lu.items() if k not in blocks} for lu in cfg.get("lineups") or []],
                    cfg.get("channels") or [],
                    # Providers sans credentials: numbered() reads event_groups/groups
                    # (source-only treatment) beside id/enabled/type.
                    [{k: v for k, v in p.items() if k != "lines"} for p in cfg.get("providers") or []],
                    (cfg.get("sports") or {}).get("guide"),
                    (cfg.get("gracenote") or {}).get("regions"),
                    ((cfg.get("channels_dvr") or {}).get("url") or ""),
                    (cfg.get("transcode") or "off") == "off",   # direct-HLS eligibility reads it (game numbering)
                )
            if _slice(old_cfg) == _slice(new_cfg):
                return False
            for lineup_id in old_opted:
                if _sans_xml(self.snapshot_func(old_cfg, lineup_id)) != \
                        _sans_xml(self.snapshot_func(new_cfg, lineup_id)):
                    return True
            return False
        except Exception:  # noqa: BLE001 - when in doubt, sync
            log.exception("%s live: could not tell whether a config change matters", self.dest)
            return True

    def on_change(self, old_cfg, new_cfg):
        """Config listener: (re)start the debounce timer — for a change a pass reads."""
        if not self._meaningful_change(old_cfg, new_cfg):
            return
        with self._state_lock:
            self._cfg_gen += 1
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
                try:
                    self.sync_all(tick=True)
                except Exception:  # noqa: BLE001 - sync_all must never kill the only sync thread
                    log.exception("%s live sync pass failed; retrying next tick", self.dest)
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
                self._due = None
            try:
                self.sync_all()    # sync_all owns the _running accounting
            except Exception:  # noqa: BLE001 - see above: the thread must survive any pass failure
                log.exception("%s live sync pass failed; retrying next wake/tick", self.dest)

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
            return   # switched off is a pause: baselines and pending cleanups kept, nothing deleted
        refreshed = {}
        with self.lock:
            # Re-read under the lock: the pre-lock view can be stale by the time a busy
            # pass frees it — a lineup deleted and restored (recreated with its block)
            # while this pass waited must not be swept as gone from the old view.
            try:
                cfg = self.store.get()
            except Exception:  # noqa: BLE001
                log.exception("%s live sync could not read the config", self.dest)
                return
            if not live_on(cfg, self.dest):
                return
            opted = [l["id"] for l in livetvdocs.dest_lineups(cfg, self.dest)]
            existing = {str(l.get("id")) for l in cfg.get("lineups") or []}
            # Owed debt for a lineup that no longer exists is a cleanup, not a provision:
            # convert it (a delete landing between an Add's recheck and queue() leaves
            # exactly this) so the sweep below removes its remote objects this pass.
            with self._state_lock:
                _converted = False
                for _lid in list(self._owed):
                    if _lid not in opted and str(_lid) not in existing:
                        self._gone.add(_lid)
                        self._owed.discard(_lid)
                        _converted = True
                baseline_ids = list(self.baseline)   # snapshot: queue() pops baseline under _state_lock only
            if _converted:
                self._persist()
            for lineup_id in baseline_ids:
                if lineup_id in opted:
                    continue
                # Gate flipped off mid-sweep: stop discarding baselines/owed (a pause,
                # like the gone sweep and the opted loop below); the gate-on pass redoes it.
                try:
                    _gate_on = live_on(self.store.get(), self.dest)
                except Exception:  # noqa: BLE001 - unreadable config: keep the snapshot view
                    _gate_on = True
                if not _gate_on:
                    log.info("%s live baseline sweep stopped: live TV switched off", self.dest)
                    break
                if str(lineup_id) in existing:
                    # Still exists but no longer opted in (block stripped): provenance unknown, hands off.
                    # Re-read opted fresh first: an Add that landed (block + queue marking)
                    # while this pass waited must not lose its owed debt to this stale view.
                    # The generation compare under _state_lock closes the remaining window:
                    # a queue() landing between the recheck and the discard below (its
                    # marking takes only _state_lock) must keep its debt.
                    with self._state_lock:
                        queued_at_check = self._queue_gen.get(lineup_id, 0)
                        gone_at_check = self._gone_gen.get(lineup_id, 0)
                    try:
                        reopted = lineup_id in {l["id"] for l in livetvdocs.dest_lineups(self.store.get(), self.dest)}
                    except Exception:  # noqa: BLE001 - unreadable config: keep the snapshot view
                        reopted = False
                    if reopted:
                        continue
                    with self._state_lock:
                        if self._queue_gen.get(lineup_id, 0) != queued_at_check or \
                                self._gone_gen.get(lineup_id, 0) != gone_at_check:
                            continue   # an Add queued or a deletion seeded meanwhile: both markings stand
                        self.baseline.pop(lineup_id, None)
                        self._owed.discard(lineup_id)
                        # _gone stays: the sweep below removes the old remote objects for
                        # a present-but-not-opted-in lineup (discarding here would orphan
                        # them — the sweep is what owns that decision now).
                        self.results.pop(lineup_id, None)
                    self._persist()
                else:
                    # The lineup is gone from config: queue its remote cleanup. The sweep below
                    # removes it once this pass (a failure stays owed in self._gone — persisted,
                    # so a backend that is down for this pass or through a restart retries later).
                    self._gone.add(lineup_id)
                    self.baseline.pop(lineup_id, None)
                    self._owed.discard(lineup_id)
                    self.results.pop(lineup_id, None)
                    self._persist()
            with self._state_lock:
                gone_ids = sorted(self._gone)   # snapshot: seed_gone/queue mutate _gone under _state_lock only
            for lineup_id in gone_ids:
                # Fresh recheck right before the remote call: a lineup deleted, recreated
                # and re-Added while this pass waited (or during earlier remove calls)
                # must not lose its new registration to this sweep's stale snapshot.
                expected_block = None
                with self._state_lock:
                    queued_at_check = self._queue_gen.get(lineup_id, 0)
                    gone_at_check = self._gone_gen.get(lineup_id, 0)
                try:
                    now_cfg = self.store.get()
                    now_opted = [l["id"] for l in livetvdocs.dest_lineups(now_cfg, self.dest)]
                    now_existing = {str(l.get("id")) for l in now_cfg.get("lineups") or []}
                    now_live = live_on(now_cfg, self.dest)
                    _lu_now = next((l for l in now_cfg.get("lineups") or [] if l.get("id") == lineup_id), None)
                    _block_key = livetvdocs.DEST_BLOCKS[self.dest]
                    expected_block = dict(_lu_now.get(_block_key) or {}) if _lu_now is not None and _block_key in _lu_now else False
                except Exception:  # noqa: BLE001 - unreadable config: keep the snapshot view
                    now_opted, now_existing, now_live = opted, existing, True
                if not now_live:
                    # The gate flipped off mid-sweep: switched off is a pause — no further
                    # remote deletions start; the owed cleanups ride the next live pass.
                    self._persist()
                    return
                if lineup_id in now_opted:
                    # Back in the config opted in: no longer a deleted lineup. A gone id that
                    # reappears opted in is a reused id, and its remote objects were queued
                    # for deletion as a deleted lineup's: force re-provisioning (pop the stale
                    # baseline, mark owed) instead of silently discarding the marker and
                    # assuming the old registration still matches. The sweep above already
                    # popped the baseline when the lineup disappeared; pop again for a marker
                    # restored across a restart, so nothing stale is trusted. Generation-
                    # guarded like the top sweep: a delete+seed_gone landing between the
                    # recheck and here must keep its cleanup marker (and must not gain a
                    # stuck owed debt for a lineup that no longer exists).
                    with self._state_lock:
                        if self._queue_gen.get(lineup_id, 0) != queued_at_check or \
                                self._gone_gen.get(lineup_id, 0) != gone_at_check:
                            continue
                        self._gone.discard(lineup_id)
                        self.baseline.pop(lineup_id, None)
                        self._owed.add(lineup_id)
                    self._persist()
                    continue
                # Present again but NOT opted in (recreated without the dest block): the old
                # remote tuner/guide still exist and nothing will ever clean them up if the
                # marker is dropped here — fall through and remove them below. (The remove
                # itself rechecks incarnations before clearing any block.)
                try:
                    self.connector.remove(lineup_id, expected_block=expected_block)
                except Exception:  # noqa: BLE001 - keep it queued for the next pass
                    log.warning("%s live: removing gone lineup %s failed; will retry",
                                self.dest, lineup_id, exc_info=True)
                    continue
                with self._state_lock:
                    self._gone.discard(lineup_id)
                    self.results.pop(lineup_id, None)   # deleted lineup keeps no stale error in summaries
                self._persist()
        for lineup_id in opted:
            # Gate flipped off mid-pass: stop here (as the gone sweep does). Continuing
            # would only mark unchanged lineups owed at _sync's entry recheck — debt
            # the gate-on pass then pays with a re-provision for nothing.
            try:
                _gate_on = live_on(self.store.get(), self.dest)
            except Exception:  # noqa: BLE001 - _sync's own re-read handles an unreadable config
                _gate_on = True
            if not _gate_on:
                log.info("%s live sync pass stopped: live TV switched off", self.dest)
                break
            self._sync(cfg, lineup_id, force=False, tick=tick, refreshed=refreshed)

    def _settle_prog(self, lineup_id):
        """Bring this lineup's programmes document up to date, if a settler was wired.

        The refresh rebuilds the lineup guide; that file is the fallback source of the programmes
        document, so its new stamp invalidates the document's cache key and the document is
        regenerated (Timer or a request). Capturing `applied` before that regen left the baseline
        holding the pre-regen stamp: the next pass saw a changed snapshot, refreshed again, and
        provisioned again — every pass, forever. Settling here, before `applied` is captured,
        puts the settled stamp in the baseline, so a pass that changed nothing (identical guide,
        identical document) provisions nothing. Best effort, like everything else here: a failed
        settle leaves the old stamp in the baseline and the next pass retries whole.
        """
        if self.prog_sync is None:
            return
        try:
            self.prog_sync(self.store.get(), lineup_id)
        except Exception:  # noqa: BLE001 - the document settles later; the next pass retries
            log.exception("%s live: settling the programmes document of lineup %s failed",
                          self.dest, lineup_id)

    def _sync(self, cfg, lineup_id, force=False, tick=False, refreshed=None):
        with self.lock:
            # Re-read the config under the lock: a Remove, a lineup delete or a gate change may
            # have happened while this pass waited. A lineup no longer opted in must never be
            # provisioned from the stale snapshot the pass captured.
            try:
                cfg = self.store.get()
            except Exception:  # noqa: BLE001
                log.exception("%s live sync could not read the config", self.dest)
                return None
            lineup = next((l for l in cfg.get("lineups") or [] if l.get("id") == lineup_id), None)
            if lineup is None or livetvdocs.DEST_BLOCKS[self.dest] not in lineup:
                return None
            queued_at_start = self._queue_gen.get(lineup_id, 0)
            if not live_on(cfg, self.dest):
                # Gate off at entry (flipped while this pass waited for the lock): a
                # pause, not a discard — record the owed debt (force-only included,
                # or the gate-on pass sees no diff and never provisions), exactly
                # like the mid-provision recheck below.
                result0 = {"at": _iso_now(), "ok": False,
                           "error": "live TV switched off during provisioning", "created": False}
                with self._state_lock:
                    if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                        self._owed.add(lineup_id)
                    self.results[lineup_id] = result0
                    self._persist_locked()
                return copy.deepcopy(result0)
            result = {"at": _iso_now(), "ok": True, "error": "", "created": False}
            try:
                new = self.snapshot_func(cfg, lineup_id)
                old = self.baseline.get(lineup_id)
                if old is None and not force and lineup_id not in self._owed:
                    # First sight is only "already applied" when no record says otherwise:
                    # a connector record stamped for another destination means this
                    # destination has nothing yet — fall through and provision (owed).
                    _entry = ((getattr(self.connector, "state", {}) or {}).get("livetv") or {}).get(lineup_id) or {}
                    _block = lineup.get(livetvdocs.DEST_BLOCKS[self.dest]) or {}
                    _dests = {str(d).strip().rstrip("/") for d in (_entry.get("dest_url"), _block.get("dest_url")) if d}
                    if _dests and _dest_identity(cfg, self.dest) not in _dests:
                        self._owed.add(lineup_id)
                    else:
                        self.baseline[lineup_id] = new    # first sight: just remember it
                        self._persist()
                        return None
                # Guide-only churn (the programmes stamp) never provisions: dests pull the
                # guide from coax's live URL, so a regenerated document needs no tuner/guide
                # rewrite and no provider XMLTV download. Absorb the new stamp silently;
                # rows/base/dest changes still take the refresh-and-provision path below.
                changed = force or lineup_id in self._owed or _sans_xml(old) != _sans_xml(new)
                if not changed:
                    if old is not None and old.get("xml") != new.get("xml"):
                        self.baseline[lineup_id] = new
                        self._persist()
                    return None
                if refreshed is None:
                    refreshed = {}
                if not refreshed.get("attempted"):
                    refreshed["attempted"] = True
                    refreshed["cfg"] = cfg   # the inputs the rebuild actually ran on (see built_from below)
                    # Refresh runs once per pass, but the verdict is PER LINEUP: the summary
                    # reports each lineup rebuilt or not, so the first lineup provisioned
                    # must not settle the debt of every later one (its failure used to mark
                    # all of them owed, its success used to clear all of them).
                    try:
                        refreshed["summary"] = self.xmltv_refresh(cfg)
                    except Exception as exc:  # noqa: BLE001 - a failed rebuild must not block provisioning
                        refreshed["error"] = str(exc)
                        log.warning("%s live: XMLTV refresh before provisioning %s failed: %s",
                                    self.dest, lineup_id, exc)
                # This lineup's own verdict: a raised refresh rebuilt nobody, so it fails
                # every lineup provisioned this pass (the next pass retries whole); a summary
                # fails only the lineup it reports not ok.
                if refreshed.get("error") is not None:
                    refresh_failed = True
                elif _xmltv_summary_failed(refreshed.get("summary"), lineup_id):
                    refresh_failed = True
                    entry = _summary_entry(refreshed.get("summary"), lineup_id) or {}
                    log.warning("%s live: XMLTV refresh before provisioning %s kept the "
                                "previous guide: %s", self.dest, lineup_id,
                                entry.get("error") or "not rebuilt")
                else:
                    refresh_failed = False
                # The inputs the rebuild ran on, for this lineup. A save landing during the
                # rebuild (or between the rebuild and the applied snapshot below) leaves the
                # guide file built from older inputs than the ones provisioned: comparing
                # the applied snapshot against built_from — not against a fresh re-read of
                # config at settle time, which can agree with applied by construction —
                # keeps the lineup owed so the next pass rebuilds from current config.
                built_from = _sans_xml(self.snapshot_func(refreshed.get("cfg") or cfg, lineup_id))
                # Record only the snapshot provisioning is about to apply. Re-reading the config
                # after the remote writes could mark a Base URL (or row) change that arrived
                # mid-flight as already pushed; taking it before the call leaves it for the next
                # pass instead. The programmes document is settled first (see _settle_prog), so the
                # baseline carries the stamp the provisioned guide actually serves.
                self._settle_prog(lineup_id)
                # Final opt-in recheck before the remote call: the lineup may have been
                # deleted/recreated without the dest block during the refresh above —
                # provisioning it would write a dest block back without consent.
                _now_cfg = self.store.get()
                _now_lu = next((l for l in _now_cfg.get("lineups") or [] if l.get("id") == lineup_id), None)
                if _now_lu is None or livetvdocs.DEST_BLOCKS[self.dest] not in _now_lu:
                    result.update(ok=False, error="lineup changed during provisioning")
                    with self._state_lock:
                        # Mirror _add_locked: a lineup no longer opted in keeps no owed
                        # debt or stale result (generation-guarded against a newer queue()).
                        if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                            self._owed.discard(lineup_id)
                        self.results.pop(lineup_id, None)
                        self._persist_locked()
                    return copy.deepcopy(result)
                if not live_on(_now_cfg, self.dest):
                    # Gate flipped off mid-provision: a pause, not a discard — the owed
                    # debt and result survive for the gate-on pass (pause semantics).
                    # Force-only debt (sync_now on a synced lineup) is recorded here too,
                    # or the gate-on pass sees no diff and never provisions.
                    result.update(ok=False, error="live TV switched off during provisioning")
                    with self._state_lock:
                        if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                            self._owed.add(lineup_id)
                        self.results[lineup_id] = result
                        self._persist_locked()
                    return copy.deepcopy(result)
                with self._state_lock:
                    cfg_gen_at_applied = self._cfg_gen
                applied = self.snapshot_func(self.store.get(), lineup_id)
                # The snapshot took seconds (numbered rows + catalogs): recheck opt-in
                # and the gate immediately before the remote call, or a flip during
                # the snapshot provisions while live TV is off / without consent.
                _now_cfg = self.store.get()
                _now_lu = next((l for l in _now_cfg.get("lineups") or [] if l.get("id") == lineup_id), None)
                if _now_lu is None or livetvdocs.DEST_BLOCKS[self.dest] not in _now_lu:
                    result.update(ok=False, error="lineup changed during provisioning")
                    with self._state_lock:
                        if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                            self._owed.discard(lineup_id)
                        self.results.pop(lineup_id, None)
                        self._persist_locked()
                    return copy.deepcopy(result)
                if not live_on(_now_cfg, self.dest):
                    result.update(ok=False, error="live TV switched off during provisioning")
                    with self._state_lock:
                        if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                            self._owed.add(lineup_id)
                        self.results[lineup_id] = result
                        self._persist_locked()
                    return copy.deepcopy(result)
                answer = self.connector.provision(lineup_id)
                result["created"] = bool((answer or {}).get("created"))
                keep_owed = refresh_failed or built_from != _sans_xml(applied) or \
                    _sans_xml(self.snapshot_func(self.store.get(), lineup_id)) != _sans_xml(applied)
                # The generation reads, the baseline write and the owed discard are one
                # locked step against queue(): a queue() landing between the reads and the
                # discard would otherwise be erased by it (its baseline pop restored).
                with self._state_lock:
                    self.baseline[lineup_id] = applied
                    if keep_owed or self._queue_gen.get(lineup_id, 0) != queued_at_start or \
                            self._cfg_gen != cfg_gen_at_applied:
                        # The guide rebuild did not land, or config/a queue moved while the
                        # connector was provisioning (it may have applied inputs other than
                        # `applied`): keep the lineup owed so the next pass retries whole
                        # instead of marking this snapshot applied.
                        self._owed.add(lineup_id)
                    else:
                        self._owed.discard(lineup_id)
                self._persist()
            except jellyfinmod.JellyfinError as exc:
                result.update(ok=False, error=str(exc))
                self._owed.add(lineup_id)
                self._persist()
                log.warning("%s live sync for lineup %s failed: %s", self.dest, lineup_id, exc)
            except Exception as exc:  # noqa: BLE001 - the syncer must never raise
                result.update(ok=False, error=str(exc))
                self._owed.add(lineup_id)
                self._persist()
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
        """Provision under the sync lock and remember the applied state, so the next pass does not repeat it.
        The M8 umbrella covers the WHOLE body: any failure (snapshot, settle, provision) leaves
        the lineup owed for the next pass instead of escaping with nothing recorded."""
        try:
            return self._add_locked(lineup_id)
        except jellyfinmod.JellyfinError as exc:
            if exc.status == 409 and ("changed during provisioning" in str(exc)
                                      or "switched off during provisioning" in str(exc)):
                raise   # the recheck already recorded owed/results deliberately (discard or gate pause)
            with self._state_lock:
                self._owed.add(lineup_id)
                self._persist_locked()
            raise
        except Exception:
            with self._state_lock:
                self._owed.add(lineup_id)
                self._persist_locked()
            raise

    def _add_locked(self, lineup_id):
        with self.lock:
            before = self.baseline.get(lineup_id)
            queued_at_start = self._queue_gen.get(lineup_id, 0)
            refresh_failed = False
            refresh_cfg = self.store.get()
            # Entry recheck (mirror _sync): a lineup gone/not opted in, or the gate off,
            # stops here — no guide refresh or snapshot is spent on a dead provision.
            _entry_lu = next((l for l in refresh_cfg.get("lineups") or [] if l.get("id") == lineup_id), None)
            if _entry_lu is None or livetvdocs.DEST_BLOCKS[self.dest] not in _entry_lu:
                # Mirror the later rechecks: deliberate discard (generation-guarded),
                # so no dead owed/results survive for a lineup that is no longer opted in.
                with self._state_lock:
                    if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                        self._owed.discard(lineup_id)
                    self.results.pop(lineup_id, None)
                    self._persist_locked()
                raise jellyfinmod.JellyfinError("lineup changed during provisioning; retrying", 409)
            if not live_on(refresh_cfg, self.dest):
                # Gate-off pause (mirror _sync entry): owed + result recorded for the gate-on pass.
                with self._state_lock:
                    if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                        self._owed.add(lineup_id)
                    self.results[lineup_id] = {"at": _iso_now(), "ok": False,
                                               "error": "live TV switched off during provisioning", "created": False}
                    self._persist_locked()
                raise jellyfinmod.JellyfinError("live TV switched off during provisioning; retrying", 409)
            built_from = _sans_xml(self.snapshot_func(refresh_cfg, lineup_id))   # as in _sync
            try:
                summary = self.xmltv_refresh(refresh_cfg)
            except Exception as exc:  # noqa: BLE001 - mirror _sync: log and continue to provision
                # M8 umbrella: a refresh failure here used to escape add() with nothing owed,
                # so the next pass took the lineup for synced and never retried. Log it, keep
                # the lineup owed (the guide may be stale) and still provision below; the next
                # pass retries whole and clears the debt when the refresh succeeds.
                refresh_failed = True
                log.warning("%s live: XMLTV refresh before provisioning %s failed: %s",
                            self.dest, lineup_id, exc)
                self._owed.add(lineup_id)
            else:
                # xmltv.refresh never raises for a provider failure: it keeps the previous
                # guide file and reports the lineup as not ok in its summary. Same handling
                # as the exception path: log it, keep the lineup owed, still provision below.
                if _xmltv_summary_failed(summary, lineup_id):
                    refresh_failed = True
                    entry = _summary_entry(summary, lineup_id) or {}
                    log.warning("%s live: XMLTV refresh before provisioning %s kept the "
                                "previous guide: %s", self.dest, lineup_id,
                                entry.get("error") or "not rebuilt")
                    self._owed.add(lineup_id)
            # Capture the inputs the connector is about to apply, not the config after the
            # remote writes (a Base URL change mid-flight must stay owed for the next pass).
            # The programmes document is settled first, as in _sync (see _settle_prog).
            self._settle_prog(lineup_id)
            # Final opt-in recheck before the remote call, as in _sync. Discard/record
            # guards compare against queued_at_start (pass start), never a generation
            # captured after the refresh: a queue() landing during the refresh is newer
            # debt this recheck must not erase (as _sync's queued_at_start guards).
            _now_cfg = self.store.get()
            _now_lu = next((l for l in _now_cfg.get("lineups") or [] if l.get("id") == lineup_id), None)
            if _now_lu is None or livetvdocs.DEST_BLOCKS[self.dest] not in _now_lu:
                with self._state_lock:
                    if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                        self._owed.discard(lineup_id)
                    self.results.pop(lineup_id, None)
                    self._persist_locked()
                raise jellyfinmod.JellyfinError("lineup changed during provisioning; retrying", 409)
            if not live_on(_now_cfg, self.dest):
                # Gate flipped off mid-provision: a pause, not a discard — owed + result
                # recorded for the gate-on pass (mirror _sync's split).
                with self._state_lock:
                    if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                        self._owed.add(lineup_id)
                    self.results[lineup_id] = {"at": _iso_now(), "ok": False,
                                               "error": "live TV switched off during provisioning", "created": False}
                    self._persist_locked()
                raise jellyfinmod.JellyfinError("live TV switched off during provisioning; retrying", 409)
            with self._state_lock:
                cfg_gen_at_applied = self._cfg_gen
            applied = self.snapshot_func(self.store.get(), lineup_id)
            # Snapshot window recheck (as in _sync): opt-in and gate, immediately
            # before the remote call.
            _now_cfg = self.store.get()
            _now_lu = next((l for l in _now_cfg.get("lineups") or [] if l.get("id") == lineup_id), None)
            if _now_lu is None or livetvdocs.DEST_BLOCKS[self.dest] not in _now_lu:
                with self._state_lock:
                    if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                        self._owed.discard(lineup_id)
                    self.results.pop(lineup_id, None)
                    self._persist_locked()
                raise jellyfinmod.JellyfinError("lineup changed during provisioning; retrying", 409)
            if not live_on(_now_cfg, self.dest):
                with self._state_lock:
                    if self._queue_gen.get(lineup_id, 0) == queued_at_start:
                        self._owed.add(lineup_id)
                    self.results[lineup_id] = {"at": _iso_now(), "ok": False,
                                               "error": "live TV switched off during provisioning", "created": False}
                    self._persist_locked()
                raise jellyfinmod.JellyfinError("live TV switched off during provisioning; retrying", 409)
            try:
                answer = self.connector.provision(lineup_id)
            except Exception:
                # M8: any add() failure is owed, so the next pass retries without a snapshot change.
                self._owed.add(lineup_id)
                lineup = next((l for l in self.store.get().get("lineups") or [] if l.get("id") == lineup_id), {})
                if before is None and livetvdocs.DEST_BLOCKS[self.dest] in lineup:
                    self.baseline[lineup_id] = {}    # partial provision: the next pass retries whole
                self._persist()
                raise
            keep_owed = refresh_failed or built_from != _sans_xml(applied) or \
                _sans_xml(self.snapshot_func(self.store.get(), lineup_id)) != _sans_xml(applied)
            with self._state_lock:   # one locked step against queue(), as in _sync
                self.baseline[lineup_id] = applied
                if keep_owed or self._queue_gen.get(lineup_id, 0) != queued_at_start or \
                        self._cfg_gen != cfg_gen_at_applied:
                    self._owed.add(lineup_id)   # as in _sync: config/a queue moved mid-provision, retry whole
                else:
                    self._owed.discard(lineup_id)
            self.results[lineup_id] = {"at": _iso_now(), "ok": True, "error": "",
                                       "created": bool((answer or {}).get("created"))}
            self._persist()
            return answer

    def forget(self, lineup_id):
        """Drop local sync state for a lineup (the Remove route already deleted its server objects)."""
        with self.lock:
            # An Add that landed while the remote delete ran (its marking takes only
            # _state_lock) re-opted this lineup: its owed debt must survive this forget,
            # or the recreated lineup is silently never provisioned (the first-sight
            # branch would just remember its snapshot as applied). The generation compare
            # inside the lock also covers an Add queued after the recheck below.
            with self._state_lock:
                queued_at_check = self._queue_gen.get(lineup_id, 0)
                gone_at_check = self._gone_gen.get(lineup_id, 0)
            try:
                reopted = any(l.get("id") == lineup_id and livetvdocs.DEST_BLOCKS[self.dest] in l
                              for l in self.store.get().get("lineups") or [])
            except Exception:  # noqa: BLE001 - unreadable config: fall back to the remove intent
                reopted = False
            with self._state_lock:
                self.baseline.pop(lineup_id, None)
                if not reopted and self._queue_gen.get(lineup_id, 0) == queued_at_check:
                    self._owed.discard(lineup_id)
                if self._gone_gen.get(lineup_id, 0) == gone_at_check:
                    self._gone.discard(lineup_id)
                self.results.pop(lineup_id, None)
                self._persist_locked()

    def queue(self, lineup_id):
        """Mark a lineup owed so the next background pass provisions it, without blocking the
        caller on the guide rebuild or the dest server (the Add route). Dropping any stale
        baseline forces that pass to provision instead of taking the lineup for a first sight.
        The marking and its persist run under _state_lock — never the operation lock a
        provisioning pass holds across remote calls — so the intent is durable before this
        returns even while a pass runs, and the wake lands with the marker already saved."""
        with self._state_lock:
            self._queue_locked(lineup_id)
            self._persist_locked()
        self.request()

    def _queue_locked(self, lineup_id):
        """queue()'s marking; _state_lock held by the caller."""
        self._owed.add(lineup_id)
        self.baseline.pop(lineup_id, None)
        # Discard a pending cleanup only when the lineup is actually opted in now: a
        # delete+seed_gone that landed between the Add route's recheck and this marking
        # must keep its marker (the sweep below owns it), or the remote objects orphan.
        try:
            _opted = lineup_id in {l["id"] for l in livetvdocs.dest_lineups(self.store.get(), self.dest)}
        except Exception:  # noqa: BLE001 - unreadable config: keep the marker
            _opted = False
        if _opted:
            self._gone.discard(lineup_id)
        self._queue_gen[lineup_id] = self._queue_gen.get(lineup_id, 0) + 1

    def seed_gone(self, lineup_id):
        """Seed owed-gone cleanup for a lineup already deleted from the config (the delete
        route): the next background pass rechecks under the lock, sees it gone, and removes
        its tuner/guide (a failure stays owed and retries). Marking + persist run under
        _state_lock, never behind the operation lock a provisioning pass holds — the delete
        returns at once with the marker already durable for the sweep (and for a restart)."""
        with self._state_lock:
            self._seed_gone_locked(lineup_id)
            self._persist_locked()

    def _seed_gone_locked(self, lineup_id):
        """seed_gone()'s marking; _state_lock held by the caller."""
        self._gone_gen[lineup_id] = self._gone_gen.get(lineup_id, 0) + 1
        self._gone.add(lineup_id)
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
        served = [l["id"] for l in opted]     # an empty block {} is still served (presence = opt-in); opted already filtered on it.
        # `served` is a legacy alias of `lineups` below (identical ids), kept for compatibility:
        # the Settings badge in web/pages/settings.js reads both keys.
        error = ""
        last_sync = None
        # Snapshot the results first (retrying briefly): a pass thread replaces entries
        # under the operation lock while this runs on an HTTP thread, and iterating the
        # live dict could raise RuntimeError mid-read.
        results = []
        for _attempt in range(3):
            try:
                results = list(self.results.values())
                break
            except RuntimeError:
                continue
        for res in results:
            if res.get("at") and (last_sync is None or res["at"] > last_sync):
                last_sync = res["at"]
            if not res.get("ok") and not error:
                error = res.get("error", "")
        shadowed = False
        # Same snapshot discipline for the connector's live state (mutated under its own
        # lock by provision/save on other threads): copy with retries, never iterate live.
        entries = None
        for _attempt in range(3):
            try:
                entries = list((getattr(self.connector, "state", {}) or {}).get("livetv", {}).values())
                break
            except RuntimeError:
                continue
        if entries is None:
            log.warning("%s live: could not snapshot connector state for the status summary", self.dest)
            entries = []
        for entry in entries:
            if isinstance(entry, dict) and entry.get("shadowed"):
                shadowed = True
        return {"enabled": live_on(cfg, self.dest), "lineups": [l["id"] for l in opted], "served": served,
                "last_sync": last_sync, "error": error, "syncing": self.busy(), "shadowed": shadowed}
