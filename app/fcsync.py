"""FastChannels sync: turn FC channels on in FC while a coax channel uses them, and off when none does.

FC builds a guide only for its enabled channels, so coax turns on what it uses. It turns off only what it turned on
itself ("owned" in the provider's state file): a channel turned on by hand in FC is never turned off by coax.
A config save only starts a timer; the FC calls run in this module's one thread, so a slow or down FC never holds
up a save. Errors are kept in the state's "sync" record (shown on the provider card) and retried next time.
"""

import logging
import threading
import time
from urllib.parse import quote

from app.providers import fastchannels, net
from app.providers.net import ProviderError

log = logging.getLogger("coax.fcsync")

PERIOD = 6 * 3600   # reconcile every 6 hours even without a change (FC may have turned channels off)
RETRY = 60          # after a failed sync, try again this soon (channels not yet turned on or resolved wait on it)
# Bridged channels join the resolve loop only to capture their preview's DRM fields (the bridge plays them, so
# their play addresses are not needed): at most this many per reconcile pass, on top of each resolve's own
# pairing read, so a first pass never bursts through every bridged channel FC offers. The resolve loop had no
# budget before -- it was simply sequential in this thread -- so non-bridged channels keep their old behaviour
# (re-resolved every pass: a play address can move) and only these extra capture resolves are capped. Deferred
# channels wait for the next pass (periodic, on wake, or RETRY after a failure elsewhere); deferral is no error.
BRIDGED_RESOLVE_PER_RUN = 25
CAPTURE_TTL = 7 * 24 * 3600   # a bridged channel's Kodi capture (preview/license addresses) is re-resolved once older than this


def desired(cfg, provider_id):
    """FC ids of the switched-on stream refs on this provider, in switched-on channels only: a switched-off channel
    (auto-added channels start that way) plays nothing, so it turns nothing on in FC."""
    wanted = set()
    for channel in cfg.get("channels") or []:
        if channel.get("enabled") is False:
            continue
        for ref in channel.get("streams") or []:
            if ref.get("provider") == provider_id and not ref.get("disabled") and ref.get("stream_id") is not None:
                wanted.add(str(ref["stream_id"]))
    return wanted


def used(cfg, provider_id):
    """FC ids any channel refers to on this provider, switched off or disabled included: the catalog keeps those
    listed even when FC stops offering them, so the channel shows FC's reason instead of a vanished stream."""
    return {str(ref["stream_id"]) for channel in cfg.get("channels") or [] for ref in channel.get("streams") or []
            if ref.get("provider") == provider_id and ref.get("stream_id") is not None}


def plan(desired, fc_enabled, owned, drm=frozenset()):
    """What to send to FC. fc_enabled maps each FC id FC lists to its is_enabled; an id FC does not list is never
    sent, and an owned id it does not list stays owned. The drm set includes refused channels and DRM streams coax does not
    play through the provider's DRM bridge line. Never turn those ids on. FC's plain route never goes through a bridge.
    Returns {"enable", "disable", "owned"} (owned: what coax owns once the changes are made)."""
    enable = {i for i in desired if fc_enabled.get(i) is False and i not in drm}
    disable = {i for i in owned - desired if fc_enabled.get(i) is True}
    new_owned = (owned & desired) | enable
    # Missing from FC's listing (a moment's gap): still coax's, so it is turned off once FC lists it again unused.
    new_owned |= {i for i in owned if i not in fc_enabled}
    return {"enable": enable, "disable": disable, "owned": new_owned}


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _captured(entry, now=None):
    """Whether a resolved entry already carries a fresh capture (fastchannels.resolve, since
    the Kodi handoff capture): a preview address, a license address, or the unpaired mark,
    stamped (captured_at) within CAPTURE_TTL. An entry without any of them is uncaptured and
    is re-resolved: written before the capture existed (play address and XMLTV id only), it
    is re-resolved once to upgrade it; written after a TRANSIENT pairing failure, resolve
    deliberately left it uncaptured (no license fields, no drm_unfetchable -- see
    fastchannels._manifest_paired's tri-state), so it is retried on the next pass, still
    bounded by BRIDGED_RESOLVE_PER_RUN. A capture older than the TTL (or unstamped, from
    before resolve stamped definite outcomes) is stale: preview/license addresses rotate,
    and a bridged channel that stays bridged must re-resolve eventually or Kodi keeps the
    stale handoff forever. A channel that stops being bridged is re-resolved every pass
    again like any other, so a stale capture is never pinned by this either way. One with FairPlay whose Widevine FC
    is not known (from before both were kept, or FC did not answer) is uncaptured too. A transient failure
    reading history makes a capture due for refresh once its shorter retry delay expires."""
    if not isinstance(entry, dict) or not any(k in entry for k in ("preview_url", "license_url", "drm_unfetchable")):
        return False
    if fastchannels.history_retry_due(entry, now):
        return False
    if fastchannels.has_fairplay(entry) and not fastchannels.widevine_known(entry, now):
        return False
    stamp = entry.get("captured_at")
    return isinstance(stamp, (int, float)) and 0 <= (time.time() if now is None else now) - stamp < CAPTURE_TTL


def _patch(provider, fc_id, on, name):
    """Turn one FC channel on or off. Returns "" or an error text."""
    verb = "on" if on else "off"
    try:
        url = fastchannels.base(provider) + "/api/channels/%s" % quote(fc_id, safe="")
        resp = net.send("PATCH", url, provider, json_body={"is_enabled": on}, label="FastChannels channel")
    except ProviderError as exc:
        return "could not turn %s %s: %s" % (name, verb, exc)
    except UnicodeError:
        return "could not turn %s %s: channel id cannot be encoded" % (name, verb)
    try:
        if resp.status_code >= 400:
            return "FastChannels did not turn %s %s: HTTP %d" % (name, verb, resp.status_code)
    finally:
        resp.close()
    return ""


def reconcile(provider, cfg, gen=None, current=None):
    """Bring FC in step with the channels using this provider. Returns the sync record; never raises. gen is
    fastchannels.resets() from before cfg was read: if the provider is pointed at another FC server since, this sync
    of the old one writes nothing more."""
    pid = provider.get("id")
    gen = fastchannels.resets(pid) if gen is None else gen
    wanted = desired(cfg, pid)
    sync = {"at": _now(), "error": "", "enabled": 0, "disabled": 0}
    if fastchannels.external_only(provider):
        return sync  # the selected feed owns this catalog, no admin writes or preview probes
    errors = []
    new_owned = None
    capture_cursor = None   # loaded from the saved state below; saved back only when loaded/advanced
    try:
        channels = fastchannels.list_channels(provider)
        by_id = {str(c.get("id")): c for c in channels}
        fc_enabled = {i: bool(c.get("is_enabled")) for i, c in by_id.items()}
        with fastchannels.state_lock(pid):
            loaded = fastchannels.load_state(pid)
            owned = {str(i) for i in loaded["owned"]}
            resolved_before = loaded["resolved"]   # what this pass may skip re-resolving (bridged captures)
            capture_cursor = loaded.get("capture_cursor") or 0   # where this pass's capture budget starts
        # A bridged channel coax plays at the provider's DRM bridge is not DRM to coax: FC must keep it on.
        at_bridge = fastchannels.bridged(provider)
        # A bridge lists only the channels FC has on, so one FC plays through a bridge and merely has off (active,
        # no reason given) is turned on when the provider has a bridge: waiting for the bridge to list it first
        # would wait forever. The same for one coax found DRM itself (SEEN_DRM), unless FC gave a reason of its own.
        has_bridge = bool(fastchannels.bridge_settings(provider))
        drm = {i for i, c in by_id.items() if fastchannels.drm(c) and i not in at_bridge
               and not (has_bridge and c.get("is_active")
                        and (not c.get("fc_reason") if c.get("disable_reason") == fastchannels.SEEN_DRM
                             else fastchannels.drm(c) == "bridge" and not c.get("disable_reason")))}
        # What FastChannels itself rejected, found a duplicate, serves as DASH or found dead is its user's or its
        # own decision: turning it on would undo that (an explicit enable approves a channel), every pass.
        refused = {i for i, c in by_id.items() if i not in drm and not fastchannels.drm(c) and fastchannels.channel_state(c)}
        if wanted & refused:
            log.info("FastChannels refused %d configured channel(s), leaving them off: %s", len(wanted & refused),
                     ", ".join("%s (%s)" % (by_id[i].get("name") or i, i) for i in sorted(wanted & refused)))
        steps = plan(wanted, fc_enabled, owned, drm | refused)
        new_owned = set(steps["owned"])
        drm_used = sorted(wanted & drm)
        seen = [i for i in drm_used if by_id[i].get("disable_reason") == fastchannels.SEEN_DRM]
        flagged = [i for i in drm_used if i not in seen]
        if flagged:
            log.info("FastChannels plays the DRM channel(s) %s used by coax channels only through a bridge, which coax's "
                     "route does not use; not turning them on",
                     ", ".join("%s (%s)" % (by_id[i].get("name") or i, i) for i in flagged))
        if seen:
            log.info("coax found the FastChannels channel(s) %s used by coax channels DRM-protected; not turning them on "
                     "(the mark lapses after a week; Unblock on the Status card clears it while the stream is blocked)",
                     ", ".join("%s (%s)" % (by_id[i].get("name") or i, i) for i in seen))
        for fc_id in sorted(steps["enable"]):
            if fastchannels.resets(pid) != gen:
                break   # repointed mid-sync: like the resolve loop, write nothing more to the old server
            name = by_id[fc_id].get("name") or fc_id
            if fc_id in owned:
                log.warning("FastChannels turned off %s (channel %s), which a coax channel uses (%s); turning it "
                            "on again", name, fc_id, by_id[fc_id].get("disable_reason") or "no reason given")
            error = _patch(provider, fc_id, True, name)
            if error:
                errors.append(error)
                if fc_id not in owned:
                    new_owned.discard(fc_id)   # not turned on: not coax's to turn off later
            else:
                sync["enabled"] += 1
        for fc_id in sorted(steps["disable"]):
            if fastchannels.resets(pid) != gen:
                break
            name = by_id[fc_id].get("name") or fc_id
            error = _patch(provider, fc_id, False, name)
            if error:
                errors.append(error)
                new_owned.add(fc_id)           # still on: try again next time
            else:
                sync["disabled"] += 1
        # The card counts what coax has on in FC now: an owned id FC does not list (kept in case it comes back) is
        # not a channel turned on there.
        sync["owned"] = len({i for i in new_owned if i in by_id})
        # Persist owned now, before the long resolve loop: a shutdown mid-pass must not
        # lose the ids this pass enabled remotely (they would leak ON in FC, unowned —
        # plan() only disables ids the persisted owned set remembers).
        try:
            with fastchannels.state_lock(pid):
                if fastchannels.resets(pid) == gen:
                    mid = fastchannels.load_state(pid)
                    mid["owned"] = sorted(new_owned)
                    # The server those ids were just turned on at, saved with them: a stop
                    # before the final save (provider removed, process stopped during the
                    # resolve loop) must still find the address release() turns them off at.
                    mid["provider"], mid["server"] = str(pid), fastchannels.base(provider)
                    fastchannels.save_state(pid, mid)
        except Exception:  # noqa: BLE001 - the final save below still records it
            log.exception("could not persist FastChannels owned ids mid-reconcile")
        missing = sorted(wanted - set(by_id))
        if missing:
            log.warning("FastChannels no longer lists channel(s) %s used by coax channels", ", ".join(missing))
        # This pass's capture budget, taken from a rotating start over the uncaptured bridged
        # channels: a sorted prefix that fails transiently every pass must not spend the whole
        # budget forever and starve the channels after it (they would never be attempted).
        # The cursor persists in the provider state and advances past this pass's slice.
        capture_cursor = int(capture_cursor or 0)
        eligible = sorted(i for i in (wanted & set(by_id))
                          if i in at_bridge and not _captured(resolved_before.get(i)))
        bridged_attempt = set()
        if eligible:
            start = capture_cursor % len(eligible)
            rotated = eligible[start:] + eligible[:start]
            bridged_attempt = set(rotated[:BRIDGED_RESOLVE_PER_RUN])
            capture_cursor = (start + BRIDGED_RESOLVE_PER_RUN) % len(eligible)
        for fc_id in sorted(wanted & set(by_id)):
            if fastchannels.resets(pid) != gen:
                break                                   # another server now: no old play addresses into its state
            # Once the channel identity is known, live DRM needs no preview probes.
            if (provider.get("external_token") and fastchannels.drm(by_id[fc_id])
                    and (resolved_before.get(fc_id) or {}).get("xmltv_id")):
                continue
            if fc_id in at_bridge:
                # The bridge plays it; resolving it is only for the preview capture fastchannels.resolve keeps
                # (license address and friends for the catalog's drm block). An already-captured entry is not
                # re-fetched, and this pass's capture budget bounds the rest, one sequential resolve at a time
                # in this thread, exactly as the loop below always ran. A failure is recorded per channel
                # (below) and never stops the pass; a definite pairing failure is resolve's drm_unfetchable
                # record (captured, never retried), while a transient one leaves the entry uncaptured
                # (play address and guide id only), so this loop retries it on the next pass under the same
                # per-run budget.
                if _captured(resolved_before.get(fc_id)):
                    continue
                if fc_id not in bridged_attempt:
                    continue
            try:
                # FC's play address can move. Keep asking, but reuse a recent optional history measurement.
                fastchannels.resolve(provider, fc_id, gen=gen, sync_entry=resolved_before.get(fc_id))
            except ProviderError as exc:
                errors.append("%s: %s" % (by_id[fc_id].get("name") or fc_id, exc))
    except ProviderError as exc:
        errors.append(str(exc))
    except Exception as exc:  # noqa: BLE001 - the syncer must keep running; the error shows on the card
        log.exception("FastChannels sync of provider %s failed", pid)
        errors.append("error: %s" % exc)
    sync["error"] = "; ".join(errors)
    if errors:
        log.warning("FastChannels sync of provider %s: %s", pid, sync["error"])
    try:
        in_use = used(current() if current else cfg, pid)   # a channel can be added during the network reads
        with fastchannels.state_lock(pid):
            if fastchannels.resets(pid) != gen:
                log.info("FastChannels provider %s now points at another server; dropping a sync of the old one", pid)
                return sync
            state = fastchannels.load_state(pid)
            if new_owned is not None:
                state["owned"] = sorted(new_owned)
            state["in_use"] = sorted(in_use)
            if not errors and by_id:
                # Keep configured streams (even disabled ones) and any preview refreshed during this pass.
                for sid in resolved_before.keys() - by_id.keys() - in_use:
                    if state["resolved"].get(sid) == resolved_before[sid]:
                        state["resolved"].pop(sid, None)
            state["provider"] = str(pid)
            if fastchannels.base(provider):
                state["server"] = fastchannels.base(provider)   # keep last-known: a cleared address must not erase it
                state.pop("no_server_reported", None)   # address is back: a future loss reports again, once
            if capture_cursor is not None:
                state["capture_cursor"] = capture_cursor
            state["sync"] = sync
            fastchannels.save_state(pid, state)
    except Exception:  # noqa: BLE001
        log.exception("could not save the FastChannels state of provider %s", pid)
    return sync


def release(provider_id, forget=False):
    """Turn off in FC every channel coax turned on for a provider that is gone or switched off: nothing in coax plays
    from it any more. A channel turned on by hand was never coax's and stays on. Uses the address the last sync saw.
    forget: the provider was deleted, so its state file goes once nothing is left to turn off. Returns an error text."""
    pid = str(provider_id)
    gen = fastchannels.resets(pid)   # the incarnation this release belongs to (see reconcile)
    with fastchannels.state_lock(pid):
        state = fastchannels.load_state(pid)
    owned = {str(i) for i in state["owned"]}
    if owned and not state["server"]:
        # Owned channels but no recorded server to turn them off at: forgetting the
        # state would silently leak them ON in FC. Keep the record and report once,
        # terminally (no error return: reconcile would retry this permanent case
        # every minute forever without ever being able to fix it).
        if not state.get("no_server_reported"):
            log.warning("FastChannels provider %s: %d owned channel(s) recorded with no server address; "
                        "cannot turn them off (state kept)", pid, len(owned))
            with fastchannels.state_lock(pid):
                _s = fastchannels.load_state(pid)
                if fastchannels.resets(pid) == gen:
                    _s["no_server_reported"] = True
                    fastchannels.save_state(pid, _s)
        return ""
    if not owned or not state["server"]:
        if forget:
            with fastchannels.state_lock(pid):
                if fastchannels.resets(pid) == gen:
                    fastchannels.forget(pid)
        return ""
    provider = {"id": pid, "type": "fastchannels", "server": state["server"]}
    errors, left, done = [], set(), 0
    try:
        by_id = {str(c.get("id")): c for c in fastchannels.list_channels(provider)}
    except ProviderError as exc:
        errors.append(str(exc))
        left = owned
    else:
        for fc_id in sorted(owned):
            if not by_id.get(fc_id, {}).get("is_enabled"):
                continue                       # gone from FC, or already off: nothing to undo
            error = _patch(provider, fc_id, False, by_id[fc_id].get("name") or fc_id)
            if error:
                errors.append(error)
                left.add(fc_id)
            else:
                done += 1
    if done:
        log.info("FastChannels provider %s is gone or switched off: turned off %d channel(s) coax had turned on",
                 pid, done)
    if errors:
        log.warning("FastChannels release of provider %s: %s", pid, "; ".join(errors))
    with fastchannels.state_lock(pid):
        if fastchannels.resets(pid) != gen:
            return "; ".join(errors)   # repointed mid-release: the new server's state is not ours to rewrite/forget
        if forget and not left:
            fastchannels.forget(pid)
        else:
            state = fastchannels.load_state(pid)
            state["owned"], state["in_use"] = sorted(left), []
            state["sync"] = {"at": _now(), "error": "; ".join(errors), "enabled": 0, "disabled": done,
                             "owned": len(left)}
            fastchannels.save_state(pid, state)
    return "; ".join(errors)


def _main_ref(channel):
    """The channel's first switched-on stream ref, or None."""
    return next((r for r in channel.get("streams") or [] if isinstance(r, dict) and not r.get("disabled")), None)


def guide_fills(cfg, provider_id, resolved):
    """{channel id: xmltv id} for each channel whose main stream is on this FC provider and whose guide has neither a
    station nor an XMLTV id (an XMLTV id that is only this FC channel's own Auto-match hint counts as none), and whose
    FC channel has a resolved XMLTV id (Ruling 7). FC builds its XMLTV only for the channels it has on, and such a
    channel (no Gracenote id in FC) otherwise has no guide at all."""
    fills = {}
    for channel in cfg.get("channels") or []:
        ref = _main_ref(channel)
        if not ref or ref.get("provider") != provider_id or ref.get("stream_id") is None:
            continue
        g = channel.get("guide") or {}
        entry = (resolved or {}).get(str(ref["stream_id"])) or {}
        xmltv_id = entry.get("xmltv_id") or ""
        hint = str(g.get("xmltv_id") or "").strip()
        # A Gracenote-mode guide whose only XMLTV id is this FC channel's own (the Auto-match hint a channel created
        # from an already resolved FC stream carries) is no guide yet: it is filled like an empty one.
        # "hints" names this stream's other own ids (a preview-resolved id a channel was created
        # with before the catalog aligned tvg_id with fc_tvg): those are replaceable hints too.
        own_hints = {str(h) for h in entry.get("hints") or []}
        own_hint = (hint and (hint == xmltv_id or hint in own_hints) and g.get("mode") == "gracenote"
                    and g.get("xmltv_provider") == provider_id)
        if str(g.get("station_id") or "").strip() or (hint and not own_hint):
            continue
        if xmltv_id:
            fills[channel.get("id")] = xmltv_id
    return fills


def guide_ids(provider_id):
    """{fc_id: {"xmltv_id"}} for guide_fills: each resolved channel's, and each bridged one's FC guide id from the
    catalog (a bridged channel not captured yet: reconcile resolves bridged channels for capture at most
    BRIDGED_RESOLVE_PER_RUN per pass). A bridged channel only the bridge names has none yet: a bridge id is never
    saved as a guide."""
    state = fastchannels.load_state(provider_id)
    ids = dict(state["resolved"])
    if state["bridged"]:
        from app.providers import catalog
        catalogued = set()
        for s in (catalog.load(provider_id) or {}).get("streams") or []:
            if s.get("stream_id") in state["bridged"]:
                catalogued.add(s["stream_id"])
                # The catalog's FC id (feed-first) wins over a preview-resolved id: a
                # preview id the feed never names has no programmes in any guide index,
                # and saving it as the guide would lose the channel's listings for good.
                # While the catalog carries no fc_tvg (feed down or absent), the preview
                # id is withheld entirely — a later pass with the feed back fills it.
                if s.get("fc_tvg"):
                    entry = {"xmltv_id": s["fc_tvg"]}
                    # Ids a channel created from this stream may already carry as its hint
                    # (the catalog tvg-id before it aligned with fc_tvg, and the preview-
                    # resolved id): guide_fills treats them as this stream's own replaceable
                    # hint, so a channel seeded with one still gets the feed's guide.
                    hints = [h for h in (s.get("tvg_id") or "", s.get("bridge_tvg") or "",
                                         (state["resolved"].get(s["stream_id"]) or {}).get("xmltv_id") or "")
                             if h and h != s["fc_tvg"]]
                    if hints:
                        entry["hints"] = sorted(set(hints))
                    ids[s["stream_id"]] = entry
                else:
                    ids.pop(s["stream_id"], None)
        for sid in list(state["bridged"]):
            if sid not in catalogued:
                ids.pop(sid, None)   # no catalog row at all: the preview id alone never fills
    return ids


def fill_guides(store, provider_id):
    """Give the channels guide_fills() finds FC's XMLTV guide, in one save; no save when there is nothing to fill.
    Never called under the state lock. The fill changes no desired id, so it never schedules another reconcile."""
    from app import config as configmod

    resolved = guide_ids(provider_id)
    if not guide_fills(store.get(), provider_id, resolved):
        return 0

    def mutate(cfg):
        fills = guide_fills(cfg, provider_id, resolved)   # checked again on the config being saved
        for channel in cfg.get("channels") or []:
            if channel.get("id") in fills:
                g = channel.setdefault("guide", {})
                g.update({"mode": "xmltv", "xmltv_id": fills[channel["id"]], "xmltv_provider": provider_id})
                configmod.one_guide(g)
        return len(fills)

    count = store.update(mutate)
    if count:
        log.info("FastChannels guide given to %d channel(s) of provider %s", count, provider_id)
    return count


def _fc_providers(cfg):
    return [p for p in cfg.get("providers") or []
            if p.get("type") == "fastchannels" and p.get("enabled", True)]


def _fingerprint(cfg):
    """What a reconcile depends on in the config: each switched-on FC provider's address, its DRM
    bridge playlists and their order (adding, removing or changing a playlist must schedule a
    pass), and desired ids."""
    def _main_slice(p):
        # fill_guides depends on each channel's main ref + guide emptiness: reordering
        # streams or clearing a guide must schedule a pass (desired() is a set: blind).
        out = []
        for ch in cfg.get("channels") or []:
            ref = _main_ref(ch)
            if not ref or ref.get("provider") != p.get("id"):
                continue
            g = ch.get("guide") or {}
            # A guide fill writes exactly this shape (xmltv mode + this provider): normalize
            # it to a marker so fill's own save does not schedule a redundant reconcile,
            # while a user clearing/changing the guide still differs and schedules.
            _filled = g.get("mode") == "xmltv" and g.get("xmltv_provider") == p.get("id") and g.get("xmltv_id")
            out.append((ch.get("id"), str(ref.get("stream_id")), g.get("mode") or "",
                        "filled" if _filled else (g.get("xmltv_id") or ""), g.get("station_id") or "",
                        g.get("xmltv_provider") or ""))
        return tuple(out)
    return {p.get("id"): (p.get("server"), fastchannels.bridge_settings(p), frozenset(desired(cfg, p.get("id"))),
                          frozenset(used(cfg, p.get("id"))), _main_slice(p))
            for p in _fc_providers(cfg)}


class FcSync:
    """One thread that reconciles every switched-on FastChannels provider after a change (debounced), on wake()
    and every 6 hours. Register with store.listeners.append(syncer.on_change)."""

    def __init__(self, store, debounce=5):
        self.store = store
        self.debounce = debounce
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._due = None
        self._next_periodic = None
        self._stop = False
        self.thread = None

    def register(self):
        self.store.listeners.append(self.on_change)
        return self

    def on_change(self, old_cfg, new_cfg):
        """Config listener: only starts the debounce timer, so a save never waits on FC."""
        if old_cfg is not None and new_cfg is not None:
            try:
                if _fingerprint(old_cfg) == _fingerprint(new_cfg):
                    return
            except Exception:  # noqa: BLE001 - when in doubt, reconcile
                log.exception("could not compare configs for the FastChannels sync")
        self._schedule(self.debounce)

    def wake(self):
        """Reconcile now (after a catalog refresh of a FastChannels provider)."""
        self._schedule(0)

    def _schedule(self, delay, sooner_only=False):
        with self._lock:
            due = time.monotonic() + delay
            if not (sooner_only and self._due is not None and self._due <= due):
                self._due = due
        self._wake.set()

    def start(self):
        if self.thread is None:
            self._next_periodic = time.monotonic() + PERIOD
            self._schedule(self.debounce)   # once at startup
            self.thread = threading.Thread(target=self._run, name="fc-sync", daemon=True)
            self.thread.start()
        return self

    def stop(self, timeout=None):
        self._stop = True
        self._wake.set()
        if timeout and self.thread is not None:
            self.thread.join(timeout)

    def _run(self):
        while not self._stop:
            with self._lock:
                due = self._due
            now = time.monotonic()
            target = min(due if due is not None else float("inf"), self._next_periodic)
            if target > now:
                self._wake.wait(target - now)
                self._wake.clear()
                continue
            with self._lock:
                self._due = None
            self._next_periodic = now + PERIOD
            self.reconcile_all()

    def reconcile_all(self):
        try:
            gens = dict(fastchannels.RESETS)   # before the config: a server change after it makes this sync stale
            cfg = self.store.get()
            providers = _fc_providers(cfg)
        except Exception:  # noqa: BLE001
            log.exception("FastChannels sync could not read the config")
            return
        failed = False
        for provider in providers:
            if self._stop:
                return
            failed |= bool(reconcile(provider, cfg, gens.get(str(provider.get("id")), 0), self.store.get).get("error"))
            try:
                fill_guides(self.store, provider.get("id"))
            except Exception:  # noqa: BLE001 - a guide fill must never stop the syncer
                log.exception("could not fill the FastChannels guide of provider %s", provider.get("id"))
        # FC providers deleted or switched off (or no longer FastChannels) since their last sync.
        active = {str(p.get("id")) for p in providers}
        present = {str(p.get("id")) for p in cfg.get("providers") or []}
        for pid in fastchannels.known_ids():
            if self._stop:
                return
            if pid not in active:
                try:
                    failed |= bool(release(pid, forget=pid not in present))
                except Exception:  # noqa: BLE001 - the syncer must keep running
                    log.exception("could not release the FastChannels channels of provider %s", pid)
        if failed:
            self._schedule(RETRY, sooner_only=True)
