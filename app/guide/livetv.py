"""Live TV programmes XMLTV renderer.

generate(lineup_id, cfg, browser, now=None) writes an XMLTV file (livetv-prog-<lineup_id>.xml) with:
  - A <channel> shell for every listed (non-game) channel in the lineup.
  - <programme> elements from browser.programmes() for channels that have them.
  - Fallback: for channels with no browser data, <programme> elements copied from today's
    cached XMLTV file (output.xmltv_path), keeping only in-window ones and dropping fillers.
  - Game channel <channel> and <programme> elements from xmltv.game_entries(), verbatim.

Never raises to caller: a failure returns the existing prog_path if present, else None.

ensure(lineup_id, cfg, browser, now=None) → str | None
  Marks the lineup as ever-requested. First-ever call: synchronous generation.
  On cache-key change: returns the stale path immediately, spawns background regen.
  Never raises.

prepare_lineups(cfg, browser, now=None) → None
  Called from the Timer thread. Synchronously regenerates every ever-requested lineup
  whose cache key has changed since it was last built.
"""

import hashlib
import inspect
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

from app import config as configmod
from app import guide
from app.guide import index, match, output, xmltv

log = logging.getLogger("coax.guide.livetv")

RENDERER_VERSION = 1
HORIZON_SECONDS = 3 * 86400

# ---------------------------------------------------------------------------
# Live dest registry: which backends a lineup is opted into, and whether each
# dest is switched on globally. Presence of the per-lineup block is the opt-in
# (mirrors lineup["dvr"]); pull surfaces (HDHR, Xtream, /output/*) stay implicit.
# ---------------------------------------------------------------------------

# Derived from config's LIVE_DEST_BLOCKS (the one registry; config validation reads the same mapping
# without importing this guide module): never duplicate the tuple here.
LIVE_DESTS = tuple(configmod.LIVE_DEST_BLOCKS)
DEST_BLOCKS = dict(configmod.LIVE_DEST_BLOCKS)


def _dest_gate_on(cfg, dest):
    """The global switch for one dest (not per-lineup). Unknown dest -> False."""
    if dest == "channels-dvr":
        return (cfg.get("channels_dvr") or {}).get("enabled", True) is not False
    if dest in ("plex", "jellyfin", "emby"):
        block = cfg.get(dest) or {}
        # Live is gated on live_enabled alone: live must not force-enable VOD, and
        # VOD (enabled) must not gate live (spec Global gates, C1).
        return block.get("live_enabled", False) is True
    if dest == "kodi":
        # No server credential in v1: the addon is pointed at coax per instance. The Kodi output switch
        # still pauses Kodi lineups when switched off in Settings.
        return (cfg.get("kodi") or {}).get("enabled", True) is not False
    return False


def lineup_dest_on(cfg, lineup, dest):
    """True when `lineup` (a lineup dict or id) is opted into `dest` and the dest is on.

    An unknown lineup id or dest is False, never an exception (callers poll this)."""
    if dest not in DEST_BLOCKS:
        return False
    try:
        resolved = output.find_lineup(cfg, lineup) if isinstance(lineup, str) else lineup
    except Exception:   # noqa: BLE001 - find_lineup variants differ; an unresolvable lineup is off
        return False
    if not isinstance(resolved, dict):
        return False
    if DEST_BLOCKS[dest] not in resolved:
        return False
    return _dest_gate_on(cfg, dest)


def dest_lineups(cfg, dest):
    """The lineup dicts opted into `dest` (and globally on), in config order."""
    if dest not in DEST_BLOCKS:
        return []
    return [lu for lu in (cfg.get("lineups") or []) if lineup_dest_on(cfg, lu, dest)]

# ---------------------------------------------------------------------------
# Module state for ensure() / prepare_lineups() single-flight caching
# ---------------------------------------------------------------------------

_requested = set()          # lineup_ids that have been ensure()'d at least once
_built_key = {}             # lineup_id -> cache key recorded only when a generate actually wrote the file
_published_gen = {}         # lineup_id -> count of files published: a render records its key only if no other render published after it
_inflight = {}              # lineup_id -> threading.Lock() (held while a regen is in flight)
_guard = threading.Lock()   # protects _requested, _built_key, _inflight, _published_gen
_written_local = threading.local()   # generate() sets .written=True only when its _generate replaced the file


def _reset_for_tests():
    """Clear all module state. Called by tests in setUp to prevent cross-test contamination."""
    global _requested, _built_key, _inflight, _published_gen
    with _guard:
        _requested = set()
        _built_key = {}
        _published_gen = {}
        _inflight = {}


def _catalog_stamps(browser):
    """A sorted tuple of ((pid), stamp) from the browser's catalog stamps, () without a browser
    or without the accessor (a StubBrowser in tests): the provider catalog stamps the browser
    already holds via its _inputs, folded into the cache key."""
    if browser is None:
        return ()
    stamps_of = getattr(browser, "catalog_stamps", None)
    if not callable(stamps_of):
        return ()
    return tuple(sorted(stamps_of() or ()))


def _cache_key(lineup_id, cfg, browser=None):
    """Compute the cache key for a lineup.

    Key = (RENDERER_VERSION, sorted(_index_stamps(cfg).items()),
           sha256(json of lineup-dict + its channel-dicts' fields + enabled provider ids
                  + per-provider event_groups and tv_only_groups + gracenote regions + sports guide),
           _catalog_stamps(browser), _fallback_stamp(lineup_id))

    The catalog stamps fold in so a provider catalog-only change (which can move a channel's
    programmes source) regenerates the prog file even when no index stamp or config field
    changed. `browser` defaults to None for callers with only (lineup_id, cfg): no catalog
    stamps then, and every source test doubles without the accessor reads ().

    Returns None if cfg doesn't contain the lineup (KeyError) or any import fails.
    """
    try:
        from app.guide.browse import _index_stamps  # module-private helper, shared here deliberately
        stamps = _index_stamps(cfg)
        stamps_key = tuple(sorted(stamps.items()))

        # Config fingerprint: lineup + its channels + providers + sports guide
        lineup = output.find_lineup(cfg, lineup_id)
        if lineup is None:
            return None

        channel_ids = set(lineup.get("channels") or [])
        channels_data = [
            {k: ch.get(k) for k in ("id", "name", "logo", "uuid", "guide", "streams", "enabled", "group")}
            for ch in (cfg.get("channels") or [])
            if ch.get("id") in channel_ids
        ]
        providers = cfg.get("providers") or []
        provider_ids = sorted(
            str(p.get("id")) for p in providers
            if p.get("enabled", True) is not False
        )
        # Per-provider event_groups tags decide slot/team treatment (source-only, events) -> guide content.
        # Type and selected groups feed the same decisions (FastChannels station selection,
        # event_group source-only treatment): both belong in the fingerprint.
        event_groups_fp = {str(p.get("id")): (p.get("type"), p.get("groups"), p.get("event_groups"),
                                             p.get("tv_only_groups"), p.get("transcode_input") is True)
                           for p in providers}
        regions = (cfg.get("gracenote") or {}).get("regions")
        sports_guide = (cfg.get("sports") or {}).get("guide")

        config_blob = json.dumps(
            {"lineup": lineup, "channels": channels_data, "providers": provider_ids,
             "event_groups": event_groups_fp, "regions": regions, "sports_guide": sports_guide,
             "transcode_off": (cfg.get("transcode") or "off") == "off"},
            sort_keys=True, separators=(",", ":"),
        ).encode()
        config_hash = hashlib.sha256(config_blob).hexdigest()

        # Provider catalog stamps (the browser's _inputs, via Browser.catalog_stamps): a
        # catalog-only change can move a channel's programmes source with no index stamp or
        # config change, so it must invalidate the prog file too.
        return (RENDERER_VERSION, stamps_key, config_hash, _catalog_stamps(browser),
                _fallback_stamp(lineup_id))
    except Exception:
        log.debug("livetv._cache_key failed for lineup %s", lineup_id, exc_info=True)
        return None


def _fallback_stamp(lineup_id):
    """(mtime_ns, size) of today's cached XMLTV — the file _write_fallback copies from; None if absent."""
    try:
        st = os.stat(output.xmltv_path(lineup_id))
    except (OSError, ValueError):
        return None
    return (st.st_mtime_ns, st.st_size)


def ensure(lineup_id, cfg, browser, now=None, get_cfg=None):
    """Return the programmes XMLTV path for lineup_id, generating if needed.

    - Marks lineup_id as ever-requested.
    - First call (no existing file): generates synchronously; records cache key; returns path or None.
    - Cache key unchanged: returns path immediately (no generation).
    - Cache key changed:
        - Tries to acquire the per-lineup inflight lock non-blocking.
        - Acquired → spawns daemon thread (holds lock until thread releases in finally); returns stale path.
        - Not acquired (another thread is already regenerating) → returns stale path.
    - Catches and logs all exceptions; never raises.
    """
    try:
        path = prog_path(lineup_id)
    except ValueError:
        log.debug("livetv.ensure: invalid lineup id %r", lineup_id)
        return None

    # Determine action under the guard.
    # Possible outcomes: "return_path", "first_gen", "spawn_regen", "return_stale"
    action = None
    lock = None
    current_key = _cache_key(lineup_id, cfg, browser)     # outside the guard: it hashes config and stats index files

    with _guard:
        _requested.add(lineup_id)
        lock = _inflight.setdefault(lineup_id, threading.Lock())
        file_exists = os.path.exists(path)

        if not file_exists:
            # First-ever generation: synchronous.
            # Acquire the inflight lock now (before leaving the guard) to prevent
            # a concurrent ensure on the same lineup from double-generating.
            if lock.acquire(blocking=False):
                action = "first_gen"
            else:
                # Another thread is already doing first-gen for this lineup; return None/existing.
                action = "return_stale"
        else:
            built = _built_key.get(lineup_id)
            if built is not None and built == current_key:
                action = "return_path"
            elif current_key is None:
                # Unknown in cfg / key uncomputable: serve the existing file, spawn nothing.
                action = "return_stale"
            elif lock.acquire(blocking=False):
                action = "spawn_regen"
            else:
                # Another thread is already regenerating; serve stale.
                action = "return_stale"

    if action == "return_path":
        return path

    if action == "return_stale":
        return path if os.path.exists(path) else None

    def _still_current():
        # The key this generation was started for, rechecked against CURRENT config at
        # completion (when a getter was wired): a save landing mid-generation must not
        # let the captured key be recorded as built over the newer config.
        if get_cfg is None:
            return current_key is not None
        try:
            return _cache_key(lineup_id, get_cfg(), browser) == current_key
        except Exception:  # noqa: BLE001 - uncomputable now: do not record, retry next time
            return False

    if action == "first_gen":
        # Synchronous under the inflight lock (already acquired above).
        try:
            if not _still_current():
                return path if os.path.exists(path) else None   # inputs moved on before generating: serve stale, retry next call
            with _guard:
                gen_before = _published_gen.get(lineup_id, 0)
            result, written = _generate_written(lineup_id, cfg, browser, now=now, get_cfg=get_cfg)
            with _guard:
                if result and written and current_key is not None and _still_current() and \
                        _published_gen.get(lineup_id, 0) == gen_before + 1:
                    _built_key[lineup_id] = current_key
            return result if result else (path if os.path.exists(path) else None)
        except Exception:
            log.exception("livetv.ensure: synchronous generate failed for lineup %s", lineup_id)
            return path if os.path.exists(path) else None
        finally:
            lock.release()

    # action == "spawn_regen": key changed, lock acquired, spawn background thread.
    def _regen():
        try:
            if not _still_current():
                return   # inputs moved on before generating: publish nothing over the newer guide
            with _guard:
                gen_before = _published_gen.get(lineup_id, 0)
            result, written = _generate_written(lineup_id, cfg, browser, now=now, get_cfg=get_cfg)
            with _guard:
                if result and written and current_key is not None and _still_current() and \
                        _published_gen.get(lineup_id, 0) == gen_before + 1:
                    # The captured key this regen was started for, not a recomputation at completion.
                    _built_key[lineup_id] = current_key
        except Exception:
            log.exception("livetv.ensure background regen failed for lineup %s", lineup_id)
        finally:
            lock.release()

    try:
        t = threading.Thread(target=_regen, daemon=True, name="livetv-regen-%s" % lineup_id)
        t.start()
    except Exception:
        # Never leak the inflight lock (prepare_lineups would block on it forever) and never raise.
        log.exception("livetv.ensure: could not spawn regen thread for lineup %s", lineup_id)
        try:
            lock.release()
        except RuntimeError:
            pass   # the thread somehow ran and already released it
    return path


def _prune_inflight(lineup_id):
    """Drop a lineup's _inflight entry only while its lock is idle (no regen in flight).

    Under _guard: ensure() takes the inflight lock only while holding _guard, so the
    locked() check and the pop are atomic against a new acquirer. A held lock object is
    never deleted out from under the thread regenerating with it.
    """
    with _guard:
        lock = _inflight.get(lineup_id)
        if lock is not None and not lock.locked():
            _inflight.pop(lineup_id, None)


def prepare_lineups(cfg, browser, now=None, only=None, get_cfg=None):
    """Synchronously regenerate every ever-requested lineup whose cache key has changed.

    Called from the Timer thread (every CHECK_SECONDS). Blocks on the per-lineup inflight lock
    so the Timer thread may wait; request threads only ever take the non-blocking path in ensure().

    only, when given, settles just those lineups: the live syncer settles its own lineup after a
    refresh, before it snapshots. A lineup named by `only` that was never ensure()'d — its first
    provision, or any lineup after a restart, when the dest has not fetched the document yet — is
    marked requested here and settled too: the syncer's snapshot must carry the settled document's
    stamp, or the dest's first fetch generating it looks like a change and provisions a second time.
    """
    with _guard:
        if only is not None:
            _requested.update(only)
        requested = set(_requested) if only is None else set(_requested) & set(only)

    for lineup_id in requested:
        # Prune lineups no longer in cfg: never regenerate them, forget their recorded key.
        try:
            known = output.find_lineup(cfg, lineup_id) is not None
        except Exception:
            log.debug("livetv.prepare_lineups: lineup lookup failed for %s", lineup_id, exc_info=True)
            continue
        if not known:
            with _guard:
                _requested.discard(lineup_id)
                _built_key.pop(lineup_id, None)
            _prune_inflight(lineup_id)
            continue

        try:
            path = prog_path(lineup_id)
        except ValueError:
            continue

        try:
            current_key = _cache_key(lineup_id, cfg, browser)
        except Exception:
            log.debug("livetv.prepare_lineups: cache key failed for %s", lineup_id, exc_info=True)
            continue
        if current_key is None:
            continue   # key uncomputable this tick: serve the existing file, retry next tick

        with _guard:
            built = _built_key.get(lineup_id)
            if built is not None and built == current_key and os.path.exists(path):
                continue   # key unchanged and the file is there: nothing to do
            lock = _inflight.setdefault(lineup_id, threading.Lock())

        # Acquire the lineup's inflight lock, verifying it is still the registered object
        # (the prune sweep can drop an unlocked entry we fetched under _guard; holding a
        # pruned object while ensure() makes a new one would run two generations at once).
        while True:
            with _guard:
                lock = _inflight.setdefault(lineup_id, threading.Lock())
            lock.acquire(blocking=True)
            with _guard:
                if _inflight.get(lineup_id) is lock:
                    break
            lock.release()   # pruned while we waited: retry with the current object

        # Recheck the key AFTER acquiring the lock (another thread may have just regenerated),
        # and recompute it fresh: inputs that changed while we waited make this pass's cfg
        # stale — skip rather than overwrite the newer build with last-pass content. With a
        # get_cfg the recheck reads the CURRENT config, not this pass's snapshot: two keys
        # derived from the same stale cfg would agree with each other while a newer config
        # B already built the guide this render is about to overwrite.
        try:
            with _guard:
                built = _built_key.get(lineup_id)
            fresh_cfg = get_cfg() if get_cfg is not None else cfg
            fresh_key = _cache_key(lineup_id, fresh_cfg, browser)
            if fresh_key is None or (built == fresh_key and os.path.exists(path)) or fresh_key != current_key:
                continue   # regenerated, uncomputable, inputs moved on — or the file was deleted under us: fall through and rebuild
            with _guard:
                gen_before = _published_gen.get(lineup_id, 0)
            result, written = _generate_written(lineup_id, fresh_cfg, browser, now=now, get_cfg=get_cfg)
            with _guard:
                # Record only if this render is still the latest publish AND its inputs
                # are still current: a config flip during generation (programmes are read
                # from current config by the browser) must not mark the older key built
                # over the newer file — the next tick regenerates.
                if result and written and _published_gen.get(lineup_id, 0) == gen_before + 1 and \
                        (get_cfg is None or _cache_key(lineup_id, get_cfg(), browser) == current_key):
                    _built_key[lineup_id] = current_key
        except Exception:
            log.exception("livetv.prepare_lineups: generate failed for lineup %s", lineup_id)
        finally:
            lock.release()

    # Sweep _inflight for lineups gone from cfg that an earlier tick could not prune because
    # their lock was held (their _requested entry is already gone, so the loop above no
    # longer visits them). A held lock is kept; _prune_inflight never deletes one.
    with _guard:
        inflight_ids = list(_inflight)
    for lineup_id in inflight_ids:
        try:
            known = output.find_lineup(cfg, lineup_id) is not None
        except Exception:
            log.debug("livetv.prepare_lineups: lineup lookup failed for %s", lineup_id, exc_info=True)
            continue
        if not known:
            _prune_inflight(lineup_id)


def prog_path(lineup_id):
    """Path of the generated programmes XMLTV file for a lineup.

    Raises ValueError for an unsafe lineup id (like guide_path).
    """
    # livetv-prog-<id>.xml, never xmltv-prog-<id>.xml: a lineup whose id starts with "prog-" (or is "prog-<other>")
    # would collide with the plain guide file xmltv-<prog-id>.xml if this lived under xmltv-, and cleanup
    # could not tell the two apart.
    return os.path.join(guide.cache_dir(), f"livetv-prog-{guide.check_id(lineup_id, 'lineup id')}.xml")


def _generate_written(lineup_id, cfg, browser, now=None, get_cfg=None):
    """(path, written) for one generation attempt, via public generate().

    `written` is True only when this call's _generate put the new file in place, or found it
    already there byte-identical — the disk guard and failure paths return the existing path
    with written=False, so callers must not record a built key for them. Routed through
    generate() to keep it the one entry point.

    With get_cfg, the publish itself is gated: the file is replaced only if the current
    config still hashes to this render's key at replace time, so a config flip during
    generation cannot leave the newer config's file published under the older key (or
    vice versa) — the next pass regenerates from current config."""
    _written_local.written = False
    publish_ok = None
    if get_cfg is not None:
        render_key = _cache_key(lineup_id, cfg, browser)
        if render_key is not None:
            def publish_ok():
                try:
                    return _cache_key(lineup_id, get_cfg(), browser) == render_key
                except Exception:  # noqa: BLE001 - uncomputable now: do not publish over the newer guide
                    return False
    result = generate(lineup_id, cfg, browser, now=now, publish_ok=publish_ok)
    written = bool(getattr(_written_local, "written", False))
    if written:
        with _guard:
            _published_gen[lineup_id] = _published_gen.get(lineup_id, 0) + 1
    return result, written


def generate(lineup_id, cfg, browser, now=None, publish_ok=None):
    """Write the programmes XMLTV file for `lineup_id` and return its path.

    Returns the path on success. On any failure — the disk guard included — returns the
    existing prog_path when one is already on disk, else None; an invalid lineup id returns
    None (there is no path to fall back to). Never raises to caller.
    """
    _written_local.written = False
    # Resolve prog_path first; ValueError (bad id) is swallowed -> None.
    try:
        path = prog_path(lineup_id)
    except ValueError:
        log.debug("livetv.generate: invalid lineup id %r", lineup_id)
        return None

    if now is None:
        now = time.time()

    try:
        result, written = _generate(lineup_id, cfg, browser, now, path, publish_ok=publish_ok)
        _written_local.written = written
        return result
    except Exception:
        _written_local.written = False
        log.exception("livetv.generate failed for lineup %s", lineup_id)
        return path if os.path.exists(path) else None


def _generate(lineup_id, cfg, browser, now, path, publish_ok=None):
    """Core implementation; may raise. Caller (generate) wraps in try/except.

    Returns (path_or_None, written): written is True when this call put the new file in place, or
    found it already there byte for byte (unchanged); the disk-guard path returns
    (existing_or_None, False).
    """
    cache = guide.cache_dir()

    # Disk guard: skip write if free space is below RESERVE (total==0 means network volume, skip guard).
    try:
        disk = shutil.disk_usage(cache)
        if disk.total and disk.free < index.RESERVE:
            log.warning("livetv: not enough disk space for lineup %s", lineup_id)
            return (path if os.path.exists(path) else None), False
    except OSError:
        # L2: index._check_room swallows this silently; here at least leave a debug trace.
        log.debug("livetv: disk_usage failed for lineup %s; writing without the disk guard",
                  lineup_id, exc_info=True)

    # Determine the browser window.
    window_start = now - 3 * 3600
    window_stop = now + HORIZON_SECONDS

    # Fetch programmes from browser, from THIS render's config snapshot (membership,
    # rows and names must be one config, or a mid-render flip mixes two). The kwarg is
    # passed only when the callable accepts it (test stubs may not) — decided by
    # signature, never by retrying after a TypeError from inside the call.
    try:
        _prog_params = inspect.signature(browser.programmes).parameters
    except (TypeError, ValueError):
        _prog_params = {}   # signature-less callable: no snapshot kwarg (never mask a call error as a retry)
    if ("cfg" in _prog_params and _prog_params["cfg"].kind is not inspect.Parameter.POSITIONAL_ONLY) or \
            any(p.kind is inspect.Parameter.VAR_KEYWORD for p in _prog_params.values()):
        found = browser.programmes(lineup_id, window_start, window_stop, cfg=cfg)
    else:
        found = browser.programmes(lineup_id, window_start, window_stop)
    # found: {coax channel id (int): [Program, ...]}

    # Build the listed (non-game) channels from the lineup.
    listed = output.listed_channels(cfg, lineup_id)
    # listed_channels raises KeyError for unknown lineup — propagated up, caught by generate().

    # Write atomically via a temp file.
    os.makedirs(cache, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=cache, prefix=".tmp-livetv-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
            f.write('<tv generator-info-name="coax">\n')

            # Channels without browser data, for fallback copy below.
            needs_fallback = []

            # Game entries computed up front (a failure propagates: see step 4), their
            # <channel> elements written with the shells so no <programme> precedes the
            # <channel> it references. All-HLS lineups carry no games in their playlist
            # (games() returns [] there), so their guide must not either.
            if output.lineup_direct_hls(cfg, lineup_id):
                game_chans, game_progs = [], []
            else:
                game_chans, game_progs = xmltv.game_entries(cfg, lineup_id, now=now)

            # 1. Shell <channel> elements for every non-game listed channel.
            for ch in listed:
                if output.is_game(ch):
                    continue
                coax_id = output.tvg_id(ch)   # "coax-<id>"
                f.write(_channel_elem(ch, coax_id))

                ch_int_id = ch["id"]
                if ch_int_id not in found:
                    needs_fallback.append(ch)
            for elem in game_chans:
                elem.tail = "\n"
                f.write("  " + ET.tostring(elem, encoding="unicode"))

            # 2. Programme elements from browser.programmes() per channel.
            for ch in listed:
                if output.is_game(ch):
                    continue
                ch_int_id = ch["id"]
                progs = found.get(ch_int_id)
                if not progs:
                    continue
                coax_id = output.tvg_id(ch)
                for p in progs:
                    if not p.stop:
                        continue
                    f.write(_programme_elem(p, coax_id))

            # 3. Fallback copy for channels with no browser data.
            if needs_fallback:
                _write_fallback(f, cfg, lineup_id, needs_fallback, window_start, window_stop)

            # 4. Game channel entries verbatim. A failure here propagates (generate()
            # keeps the previous file and records no built key, so the next pass retries):
            # installing a guide with every game listing missing as a "successful" build
            # would cache that hole until some unrelated input changed the key. Their
            # <channel> elements were computed with the shells (step 1) and written after
            # them, so every <programme> below references an already-declared channel.
            for elem in game_progs:
                elem.tail = "\n"
                f.write("  " + ET.tostring(elem, encoding="unicode"))

            f.write("</tv>\n")

        # fsync + atomic replace — unless the file already there is byte-identical: replacing it
        # anyway would bump its mtime, the stamp the live syncer's snapshot keys on, and churn a
        # refresh and a provisioning out of a regeneration that changed nothing (the same reason
        # xmltv's _Writer.finish keeps an identical guide in place).
        with open(tmp, "rb+") as f2:
            f2.flush()
            os.fsync(f2.fileno())
        if xmltv._same_file(tmp, path):
            os.unlink(tmp)
            return path, True
        if publish_ok is not None and not publish_ok():
            # Inputs moved on during generation: do not publish this render over the
            # newer guide (and do not let callers record its key as built).
            os.unlink(tmp)
            return (path if os.path.exists(path) else None), False
        os.replace(tmp, path)
        return path, True

    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# XMLTV serialisation helpers
# ---------------------------------------------------------------------------

def _stamp(ts):
    """XMLTV timestamp: YYYYMMDDHHMMSS +0000."""
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(ts))


def _channel_elem(ch, coax_id):
    """The <channel> shell string for a config channel (display-name + optional icon)."""
    elem = ET.Element("channel", {"id": coax_id})
    ET.SubElement(elem, "display-name").text = xmltv._xml_text(ch.get("name"))
    if xmltv._icon_url(ch.get("logo")):
        ET.SubElement(elem, "icon", {"src": xmltv._xml_text(xmltv._icon_url(ch.get("logo")))})
    elem.tail = "\n"
    return "  " + ET.tostring(elem, encoding="unicode")


def _programme_elem(p, coax_id):
    """The <programme> string for one Program namedtuple."""
    attrs = {
        "start": _stamp(p.start),
        "stop": _stamp(p.stop),
        "channel": coax_id,
    }
    elem = ET.Element("programme", attrs)

    ET.SubElement(elem, "title").text = xmltv._xml_text(p.title)

    if p.subtitle:
        ET.SubElement(elem, "sub-title").text = xmltv._xml_text(p.subtitle)

    if p.desc:
        ET.SubElement(elem, "desc").text = xmltv._xml_text(p.desc)

    if xmltv._icon_url(p.image):
        ET.SubElement(elem, "icon", {"src": xmltv._xml_text(xmltv._icon_url(p.image))})

    # Episode numbers.
    # episode format: "season.episode" (1-based, either part may be absent → "").
    if p.episode:
        parts = p.episode.split(".", 1)
        raw_season = parts[0] if parts else ""
        raw_ep = parts[1] if len(parts) > 1 else ""

        has_season = raw_season.isascii() and raw_season.isdecimal() and len(raw_season) <= 9 \
            and int(raw_season) > 0   # season 0 (S00 specials) has no xmltv_ns season part
        has_episode = raw_ep.isascii() and raw_ep.isdecimal() and len(raw_ep) <= 9 \
            and int(raw_ep) > 0   # episode 0 would emit a -1 index the reader then drops

        if has_season or has_episode:
            # xmltv_ns: 0-based, "season.episode." with blanks for unknowns.
            ns_season = str(int(raw_season) - 1) if has_season else ""
            ns_ep = str(int(raw_ep) - 1) if has_episode else ""
            ET.SubElement(elem, "episode-num", {"system": "xmltv_ns"}).text = f"{ns_season}.{ns_ep}."

            # onscreen: S02E05 or E05.
            if has_season and has_episode:
                onscreen = "S%02dE%02d" % (int(raw_season), int(raw_ep))
            elif has_episode:
                onscreen = "E%02d" % int(raw_ep)
            else:
                onscreen = None
            if onscreen:
                ET.SubElement(elem, "episode-num", {"system": "onscreen"}).text = onscreen

        # dd_progid: only for EP/MV ids (not SH or other shared ids), and only when
        # episode info is present (brief Step 2: episode="" yields no episode-num elements).
        if p.program_id and index.one_program_id(p.program_id):
            ET.SubElement(elem, "episode-num", {"system": "dd_progid"}).text = xmltv._xml_text(p.program_id)

    elem.tail = "\n"
    return "  " + ET.tostring(elem, encoding="unicode")


# ---------------------------------------------------------------------------
# Fallback copy
# ---------------------------------------------------------------------------

def _write_fallback(f, cfg, lineup_id, channels, window_start, window_stop):
    """Copy in-window, non-filler programmes from today's cached XMLTV file for channels
    that the browser returned nothing for. A missing file just means those channels get
    shell only. A corrupt or unreadable existing file propagates (like game_entries):
    generate() keeps the previous document and records no built key, so the next pass
    retries instead of caching a shell-only guide until some unrelated input changes.

    Uses streaming iterparse (start+end events, elem.clear() / root.clear() after each
    top-level element) following the xmltv._rewrite_events precedent.
    """
    today_path = output.xmltv_path(lineup_id)
    if not os.path.exists(today_path):
        return

    # Build lookup: coax channel id string → channel dict (for filler check).
    coax_id_to_ch = {}
    for ch in channels:
        coax_id_to_ch[output.tvg_id(ch)] = ch

    try:
        depth, root = 0, None
        with open(today_path, "rb") as stream:
            for event, elem in ET.iterparse(stream, events=("start", "end")):
                if event == "start":
                    if root is None:
                        root = elem
                    depth += 1
                    continue
                depth -= 1
                if depth != 1:
                    # Not a top-level element: don't clear yet (child elements still in progress).
                    continue
                # At depth==1 we have a fully-parsed top-level element.
                if elem.tag == "programme":
                    channel_attr = elem.get("channel") or ""
                    if channel_attr in coax_id_to_ch:
                        keep = False
                        try:
                            start_ts = _parse_stamp(elem.get("start") or "")
                            stop_ts = _parse_stamp(elem.get("stop") or "")
                            # Overlaps window [window_start, window_stop)?
                            in_window = stop_ts > window_start and start_ts < window_stop
                            if in_window:
                                ch = coax_id_to_ch[channel_attr]
                                title = (elem.findtext("title") or "").strip()
                                subtitle = (elem.findtext("sub-title") or "").strip()
                                keys = match.name_keys([ch.get("name") or ""])
                                if not match.is_filler_keys(title, keys, subtitle):
                                    keep = True
                        except (ValueError, TypeError):
                            pass
                        if keep:
                            xmltv._scrub_icons(elem)
                            elem.tail = "\n"
                            f.write("  " + ET.tostring(elem, encoding="unicode"))
                elem.clear()
                if root is not None:
                    root.clear()
    except Exception:
        log.exception("livetv: fallback copy failed for lineup %s (keeping the previous guide; "
                      "the next pass retries)", lineup_id)
        raise


def _parse_stamp(stamp):
    """Parse an XMLTV timestamp to a Unix timestamp.

    L7: delegate to index.parse_time so a non-UTC offset is applied (the old code stripped
    the offset and read the digits as UTC). No offset still means UTC. Unreadable stamps
    raise ValueError, as the fallback caller expects (it catches ValueError/TypeError).
    """
    ts = index.parse_time(stamp)
    if ts is None:
        raise ValueError("unreadable XMLTV timestamp: %r" % (stamp,))
    return ts
