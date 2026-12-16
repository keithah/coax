"""Channels DVR admin: reads (backups, clients, client settings, Trash, missing content, frames),
maintenance actions (a closed allowlist of body-less PUTs, plus prune-deleted with ids), and
client writes (per-key settings, rename/remove, copy/reset, sidebar, channel collections).

channels_dvr.py owns source sync state (Syncer baselines/locks) and dvrmon.py owns the 10 s polling
monitor with a 2-arg injected callable — admin is stateless request/response over _call(cfg, …), so it
gets its own module instead of tangling either lifecycle. Every function calls require_on(cfg) first
and takes an injectable call with the full channels_dvr._call signature (timeout=/missing_ok= included),
the dvr_collections injection pattern. No caching: admin reads are on-demand per click.

Maintenance shipped core+routes with Tasks 1-4 (this core, routes in app.server); no UI
buttons yet. MANUAL GATE: no maintenance button may
ship until the maintainer clicks that action once against the real DVR and it behaves as
captured (Task 5 enables buttons individually). DELETE /dvr/guide is deliberately excluded from the
allowlist (highest risk on the DVR page) and pinned unreachable by test.

Client writes likewise shipped core+routes (Tasks 1-4); no UI yet. MANUAL GATE: no client-write button may
ship until the maintainer clicks each one once against the real DVR — rename, set a setting,
bare-PUT it empty (confirm it shows empty, not inherited), DELETE it back to inherit, copy
global→client, reset (confirm the sidebar survives), sidebar ≤15 round-trip — with
remove-client verified LAST, on a sacrificial stale client only.

Backup writes likewise shipped core+routes, download-streaming handler included (it streams
from the URL backup_download_request builds). Download is verified: the maintainer clicked it
through against the real DVR on 2026-12-14 (the zip opens), so its Settings link is live.
MANUAL GATE (still gated): a restore bounces the real Channels DVR server, so no other backup
button (create, delete, restore, restore-from-file) ships until the maintainer clicks each one
through once against the real DVR — Back Up Now, delete a scratch backup, restore the test backup and
watch the bounce + re-enable (or the still-down copy path), then a restore-from-file round-trip
of the downloaded zip. Those four remain core+routes only, no UI yet.
"""

import logging
import re
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from urllib.parse import quote, urlencode

import requests

from app import channels_dvr

log = logging.getLogger("coax.dvr")

_SURROGATES = re.compile("[\ud800-\udfff]")


def _has_surrogate(value):
    """Lone surrogates pass every char check below but crash quote()/urlencode()'s UTF-8
    encode (a 500, not a 400): validators reject them, DVR-returned paths strip them."""
    return isinstance(value, str) and _SURROGATES.search(value) is not None

CLIENTS_PATH = "/dvr/clients/info"


def backups_list(cfg, call=None):
    """The DVR's backups: GET /dvr for the storage path and last backup, then GET /backups
    under <path>/Database without stats. Returns {"backups": [{name, time}], "path", "last_backup"}."""
    channels_dvr.require_on(cfg)
    call = call or channels_dvr._call
    info = call(cfg, "GET", "/dvr")
    info = info if isinstance(info, dict) else {}
    path = info.get("path") or ""
    database = _SURROGATES.sub("", str(path).rstrip("/")) + "/Database"   # a surrogate DVR path must not crash urlencode
    rows = call(cfg, "GET", "/backups?" + urlencode({"Path": database, "stats": "false"}))
    backups = [{"name": row.get("Name"), "time": row.get("Time")} if isinstance(row, dict)
               else {"name": None, "time": None} for row in (rows or [])]
    return {"backups": backups, "path": path, "last_backup": info.get("last_backup")}


def _seen_at(client):
    """(numeric, text) seen_at for sorting: numbers and numeric strings sort numerically,
    anything else (an ISO string) sorts as text, missing counts as 0."""
    value = client.get("seen_at") if isinstance(client, dict) else None
    if isinstance(value, bool) or value is None:
        return (0.0, "")
    if isinstance(value, (int, float)):
        try:
            return (float(value), "")
        except OverflowError:
            return (float("inf"), "")   # a huge numeric seen_at sorts newest, never crashes the list
    if isinstance(value, str) and value:
        try:
            return (float(value), "")
        except ValueError:
            return (0.0, value)
        except OverflowError:
            return (float("inf"), "")
    return (0.0, "")


def clients_list(cfg, call=None):
    """Every client in the DVR's registry, connected first and then most recently seen
    (a missing ``connected`` counts as not connected). Returns {"clients": [...], "total": int}."""
    channels_dvr.require_on(cfg)
    call = call or channels_dvr._call
    rows = call(cfg, "GET", CLIENTS_PATH)
    rows = rows if isinstance(rows, list) else []

    def key(client):
        connected = bool(client.get("connected")) if isinstance(client, dict) else False
        seen, seen_text = _seen_at(client)
        return (connected, seen, seen_text)

    clients = sorted(rows, key=key, reverse=True)
    return {"clients": clients, "total": len(clients)}


def client_settings(cfg, cid, call=None):
    """One client's flat {dotted.key: value} settings (``cid`` may be "global").
    The DVR answers null for an unknown client; that is an explicit DvrError 404 here,
    while a known client that inherits everything returns {}."""
    channels_dvr.require_on(cfg)
    call = call or channels_dvr._call
    path = "/dvr/clients/settings/" + quote(_cid(cid), safe="")   # same dot-segment guard as the writes
    data = call(cfg, "GET", path, missing_ok=True)
    if data is None:
        raise channels_dvr.DvrError("unknown Channels DVR client %s" % (cid,), 404)
    return data


def trash_list(cfg, call=None):
    """The DVR Trash, most recently deleted first: GET /dvr/files?deleted=1... Raw passthrough."""
    channels_dvr.require_on(cfg)
    call = call or channels_dvr._call
    path = "/dvr/files?" + urlencode({"deleted": "1", "raw": "false", "sort": "date_deleted", "limit": "100"})
    return call(cfg, "GET", path)


def missing_content(cfg, call=None):
    """Media the DVR expected but could not find: GET /dvr/pruner/deleted?raw=false. Raw passthrough."""
    channels_dvr.require_on(cfg)
    call = call or channels_dvr._call
    return call(cfg, "GET", "/dvr/pruner/deleted?" + urlencode({"raw": "false"}))


def frames_status(cfg, call=None):
    """Commercial-frame detection status: GET /dvr/frames?scope=detected. Raw passthrough."""
    channels_dvr.require_on(cfg)
    call = call or channels_dvr._call
    return call(cfg, "GET", "/dvr/frames?" + urlencode({"scope": "detected"}))


# Maintenance allowlist: action -> (method, path, needs_confirm), exactly as captured from the
# DVR web UI. Spec build order (guide-fetch first, prunes last) aside, this dict is closed:
# an unlisted action — "delete-guide", "guide-delete", a traversal — is a 400 with no DVR call,
# so DELETE /dvr/guide can never be reached through here. Completion is not tracked: these return
# on accept and the caller says "started — watch DVR activity".
MAINTENANCE = {
    "scan":          ("PUT", "/dvr/scanner/scan", False),
    "prune-imports": ("PUT", "/dvr/scanner/imports/prune", False),
    "reindex":       ("PUT", "/dvr/database/reindex", False),
    "movieinfo":     ("PUT", "/dvr/movieinfo/update", False),
    "fingerprint":   ("PUT", "/dvr/fingerprint", False),
    "guide-fetch":   ("PUT", "/dvr/guide", False),
    "guide-force":   ("PUT", "/dvr/guide?force=true", True),    # confirm: discards cached guide
    "virtual":       ("PUT", "/dvr/lineups/X-VIRTUAL", False),
    "logos":         ("PUT", "/dvr/guide/stations", False),
    "frames":        ("PUT", "/dvr/frames?scope=detected", False),
    "clear-cache":   ("DELETE", "/dvr/cache", False),
    "prune-deleted": ("PUT", "/dvr/pruner/deleted", False),    # special: needs ids, see prune_missing
}


def prune_missing(cfg, ids, call=None):
    """Move missing-content files to the DVR Trash and reconcile what actually pruned:
    PUT /dvr/pruner/deleted {"ids": [...]} -> {"pruned": [...]}. Ids the DVR does not
    report pruned are files that reappeared on disk: they come back as not_pruned and
    are left alone (never retried or trashed again here).

    Returns {"requested": [...], "pruned": [...], "not_pruned": [...]}, each list in
    requested order (the DVR's answer order and any extra ids in it are ignored).
    ``ids`` must be a non-empty list of non-empty strings; duplicates are dropped
    keeping first-seen order. An answer with no usable "pruned" list is treated as
    pruned == [] — every requested id reports not_pruned."""
    channels_dvr.require_on(cfg)
    if not isinstance(ids, list) or not ids or \
            any(not isinstance(item, str) or not item or _has_surrogate(item) for item in ids):
        raise channels_dvr.DvrError("prune-deleted needs a non-empty list of ids", 400)
    requested = list(dict.fromkeys(ids))
    call = call or channels_dvr._call
    answer = call(cfg, "PUT", "/dvr/pruner/deleted", {"ids": requested})
    pruned_raw = answer.get("pruned") if isinstance(answer, dict) else None
    pruned_set = {item for item in pruned_raw if isinstance(item, str)} \
        if isinstance(pruned_raw, list) else set()
    return {"requested": requested,
            "pruned": [item for item in requested if item in pruned_set],
            "not_pruned": [item for item in requested if item not in pruned_set]}


def maintenance(cfg, action, confirm=False, ids=None, call=None):
    """Run one allowlisted maintenance action. Unknown actions raise DvrError 400 with
    no DVR call; guide-force additionally requires confirm=True (it discards the cached
    guide) and runs with REFRESH_TIMEOUT, every other action uses _call's default timeout.
    Body-less actions return {"ok": True, "action": action, "result": <raw DVR answer>}.
    prune-deleted is the exception: it routes to prune_missing (``ids`` required) and
    returns that reconcile dict directly."""
    channels_dvr.require_on(cfg)
    entry = MAINTENANCE.get(action) if isinstance(action, str) else None
    if entry is None:
        raise channels_dvr.DvrError("unknown maintenance action %r" % (action,), 400)
    method, path, needs_confirm = entry
    if needs_confirm and confirm is not True:
        raise channels_dvr.DvrError("maintenance action %s needs confirm" % (action,), 400)
    call = call or channels_dvr._call
    if action == "prune-deleted":
        return prune_missing(cfg, ids, call=call)
    if action == "guide-force":
        result = call(cfg, method, path, timeout=channels_dvr.REFRESH_TIMEOUT)
    else:
        result = call(cfg, method, path)
    return {"ok": True, "action": action, "result": result}


# Client writes. Per-key settings URLs, not JSON: PUT …/settings/<cid>/<key>/<value> sets a
# value (cid, key and value each quoted with safe="" — dots pass through, except dot-segment
# cid/key/value ("." or "..") which set_client_setting rejects outright), a bare PUT ending
# at the <key> sets it empty, and DELETE …/settings/<cid>/<key>
# restores inheritance (null in the API below). The empty-vs-delete distinction is
# load-bearing and pinned by the URL-shape tests: "" is never a DELETE, None is never a
# bare PUT. Single writes return the DVR's raw answer; the loops (copy/reset) return the
# applied/reset and per-key failure lists the plan pins.
#
# The catalog keys below were generated by extracting the "key": values from SETTINGS in
# app/web/pages/clientSettingsCatalog.js (in that file's bundle order), itself ported from
# the DVR web-UI bundle clientSettings-VomK4BQP.js — 134 keys, deprecated ones included.
# serverside.navigationitems and serverside.channelcollections are NOT catalog keys: the
# bundle carries them as direct-bound constants beside the catalog, so a reset skips
# exactly those two while resetting every catalog key, serverside.* catalog keys
# (sourcelist, labelblocklist, labelallowlist) included.
CATALOG_KEYS = frozenset((
    'library.showlibrarytab', 'library.showonnowtab', 'library.showguidetab',
    'library.showonlatertab', 'library.showupnexttab', 'library.showrecordingstab',
    'library.showtvshowstab', 'library.showmoviestab', 'library.showvideostab',
    'library.showlibrarycollectionstab', 'library.showplayliststab', 'library.shownewstab',
    'library.showsportstab', 'library.showkidstab', 'library.showscheduletab',
    'library.showsearchtab', 'remote.shortcut.f2', 'remote.shortcut.f3',
    'remote.shortcut.f4', 'remote.shortcut.f1', 'remote.shortcut.f5',
    'remote.shortcut.f6', 'remote.shortcut.f7', 'remote.shortcut.f8',
    'remote.shortcut.f9', 'remote.shortcut.f10', 'general.startupsection.section',
    'general.startupsection.channel', 'general.startupsection.launchtype', 'general.quickguidefilter',
    'general.channelsurfingfilter', 'general.watchfromlibrarypromptenabled', 'general.showonnowfilters',
    'general.showguidefilters', 'general.showfavoritesfilter', 'general.showallchannelsfilter',
    'general.showhdchannelsfilter', 'general.showrecentsfilter', 'general.showrecentchannelsinquickguide',
    'general.kidsonlymodeenabled', 'general.showupnextintopshelf', 'general.channelsort',
    'lineup.merge_mode', 'library.libraryfeaturesenabled', 'library.browsebygenre',
    'library.browsebydecade', 'library.browsebyfolder', 'library.homesectionsections',
    'library.homesectionheroenabled', 'library.homesectionheroanimates', 'library.homesectionherocount',
    'library.homesectionherocontent', 'library.moviessectionsections', 'library.moviessectionheroenabled',
    'library.moviessectionheroanimates', 'library.moviessectionherocount', 'library.moviessectionherocontent',
    'library.tvshowssectionsections', 'library.tvshowssectionheroenabled', 'library.tvshowssectionheroanimates',
    'library.tvshowssectionherocount', 'library.tvshowssectionherocontent', 'library.kidssectionsections',
    'library.kidssectionheroenabled', 'library.kidssectionheroanimates', 'library.kidssectionherocount',
    'library.kidssectionherocontent', 'library.newssectionenabled', 'library.newssectionexcludeddeviceids',
    'library.sportssectionenabled', 'library.sportssectionliveonly', 'library.sportssectionexcludeddeviceids',
    'library.kidssectionenabled', 'library.continuewatchingdurationinhours', 'library.userichviews',
    'library.stackfranchises', 'library.allowdeletionforsourcetype', 'library.allowrecording',
    'library.spoilerfreemodeenabled', 'library.airingdisplayorder', 'streaming.quality.local.bitrate',
    'streaming.quality.wifi.bitrate', 'streaming.quality.cellular.bitrate', 'streaming.always_hls',
    'remote.seek.back.duration', 'remote.seek.forward.duration', 'playback.seek.showtimeline',
    'remote.sports.seek.back.duration', 'remote.sports.seek.forward.duration', 'playback.sports.seek.showtimeline',
    'remote.movies.seek.back.duration', 'remote.movies.seek.forward.duration', 'playback.movies.seek.showtimeline',
    'playback.pip.enabled', 'playback.pip.automatic', 'playback.pip.availability',
    'playback.buffer.protection.enabled', 'playback.buffer.protection.duration', 'player.shaketomute',
    'remote.useupdownforchannelsurfing', 'playback.autoplay.behaviour', 'playback.autoplay.includewatchedepisodes',
    'playback.autoplay.includewatchedkidsepisodes', 'playback.shuffle.includewatchedepisodes', 'playback.shuffle.includewatchedkidsepisodes',
    'playback.theatermode.enabled', 'playback.theatermode.prerollgroupid', 'playback.theatermode.trailertype',
    'playback.theatermode.trailercount', 'virtualchannels.showchannellogostyle', 'player.resumestyle.virtualchannels',
    'virtualchannels.showsguidearttype', 'virtualchannels.videosguidearttype', 'player.matchcontent.liveTV',
    'player.matchcontent.trailers', 'player.matchcontent.virtualchannels.movies', 'player.matchcontent.virtualchannels.tv',
    'multiview.enabled', 'multiview.limit', 'multiview.usespacing',
    'player.introskipstyle', 'player.commskipstyle', 'player.resumestyle',
    'player.jumptolastchannel.enabled', 'player.mobile.gestures.enabled', 'playback.showsignalnotifications-beta',
    'dvr.tuner-sharing', 'downloads.enabled', 'downloads.quality',
    'general.kioskmodeenabled', 'general.inheritsourcepriority', 'serverside.labelblocklist',
    'serverside.labelallowlist', 'serverside.sourcelist',
))

NAVIGATION_ITEMS_KEY = "serverside.navigationitems"
CHANNEL_COLLECTIONS_KEY = "serverside.channelcollections"


def _cid(cid):
    """A client id for a write path: a non-empty string of at most 128 chars with no
    ``/``, ``\\`` or NUL, and neither ``.`` nor ``..`` (``"global"`` passes like any id).
    Anything else is a DvrError 400 before any DVR call."""
    if not isinstance(cid, str) or not cid or len(cid) > 128 or "/" in cid or "\\" in cid \
            or "\x00" in cid or cid in (".", "..") or _has_surrogate(cid):
        raise channels_dvr.DvrError("invalid Channels DVR client id %r" % (cid,), 400)
    return cid


def _key(key):
    """A client-setting key for a write path: a non-empty string of at most 200 chars with
    no ``/`` and no whitespace or control characters, and neither ``.`` nor ``..`` (a bare
    dot segment would let the path escape its slot once the key travels quoted or not).
    The key is still quoted (``quote(key, safe="")``) at every path build, so characters
    like ``?``, ``#`` or ``%`` can never alter the path's structure; ``.`` is unreserved
    and stays, so ordinary dotted keys reach the DVR byte-identical. Anything else is a
    DvrError 400 before any DVR call."""
    if not isinstance(key, str) or not key or len(key) > 200 or "/" in key \
            or key in (".", "..") or _has_surrogate(key) \
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in key):
        raise channels_dvr.DvrError("invalid client setting key %r" % (key,), 400)
    return key


def _alias(alias):
    """A client alias: a string that is non-empty (a whitespace-only alias is empty for
    this purpose), at most 128 chars like a client id, with no NUL/control characters.
    Unlike ``_cid`` it may contain ``/`` and ``\\``: the alias travels in a JSON body
    (``{"Alias": …}``), never in a path segment. Anything else is a DvrError 400."""
    if not isinstance(alias, str) or not alias.strip() or len(alias) > 128 or _has_surrogate(alias) \
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in alias):
        raise channels_dvr.DvrError("invalid Channels DVR client alias %r" % (alias,), 400)
    return alias


def _str_list(values, what):
    """A comma-joined list input: must be a list of non-empty strings, none containing
    ``,`` (the separator). Returns the items deduped, first occurrence kept — duplicates
    carry no meaning in either comma-joined list. A DvrError 400 before any DVR call."""
    if not isinstance(values, list) \
            or any(not isinstance(item, str) or not item or "," in item for item in values):
        raise channels_dvr.DvrError(
            "%s must be a list of non-empty strings without commas" % (what,), 400)
    return list(dict.fromkeys(values))


def set_client_setting(cfg, cid, key, value, call=None):
    """Set one client setting: ``value=None`` DELETEs …/settings/<cid>/<key> (restore
    inheritance), ``value=""`` bare-PUTs that same path (path built ending at the key —
    no trailing segment), any other string PUTs …/<key>/<quote(value, safe="")>. The cid
    and the key are both quoted with ``safe=""`` (dots are unreserved and stay, so a
    dotted key arrives unchanged, while ``?``/``#``/``%`` in a key can never alter the
    path). ``value`` must be a string or None; anything else is a DvrError 400 before
    any DVR call. Returns the DVR's raw answer."""
    channels_dvr.require_on(cfg)
    cid = _cid(cid)
    key = _key(key)
    if value is not None and not isinstance(value, str):
        raise channels_dvr.DvrError("client setting value must be a string or null", 400)
    if _has_surrogate(value):
        raise channels_dvr.DvrError("invalid client setting value %r" % (value,), 400)
    if value in (".", ".."):
        # quote(value, safe="") leaves dots bare (unreserved), so a dot-segment value
        # would rewrite the request path itself instead of naming a value under the key.
        raise channels_dvr.DvrError("invalid client setting value %r" % (value,), 400)
    call = call or channels_dvr._call
    path = "/dvr/clients/settings/" + quote(cid, safe="") + "/" + quote(key, safe="")
    if value is None:
        return call(cfg, "DELETE", path)
    if value == "":
        return call(cfg, "PUT", path)
    return call(cfg, "PUT", path + "/" + quote(value, safe=""))


def rename_client(cfg, cid, alias, call=None):
    """Rename a client: PUT /dvr/clients/info/<cid>/alias {"Alias": alias} (the corrected
    bundle shape, not a bare PUT to /dvr/clients/info/<cid>). Returns the raw answer."""
    channels_dvr.require_on(cfg)
    cid = _cid(cid)
    alias = _alias(alias)
    call = call or channels_dvr._call
    return call(cfg, "PUT", "/dvr/clients/info/" + quote(cid, safe="") + "/alias",
                {"Alias": alias})


def remove_client(cfg, cid, confirm=False, call=None):
    """Remove a client from the DVR registry: DELETE /dvr/clients/info/<cid>. Requires
    ``confirm is True`` exactly (1, "true", missing all refuse) — a DvrError 400 with no
    DVR call otherwise. Returns the raw answer."""
    channels_dvr.require_on(cfg)
    cid = _cid(cid)
    if confirm is not True:
        raise channels_dvr.DvrError("removing a Channels DVR client needs confirm", 400)
    call = call or channels_dvr._call
    return call(cfg, "DELETE", "/dvr/clients/info/" + quote(cid, safe=""))


def _setting_string(value):
    """A settings GET value in the string form set_client_setting puts in the path: the DVR
    answers typed JSON (bool/number/string), the write path takes strings only. Booleans
    become true/false; numbers their plain decimal; anything else passes through unchanged
    for set_client_setting to reject (and copy_settings to collect as a per-key failure)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return value


def copy_settings(cfg, src, dst, call=None):
    """Copy every currently-set setting from client ``src`` to ``dst`` (either may be
    "global"), in sorted key order, through set_client_setting — so "" values stay bare
    PUTs and per-key validation failures land in ``failures``. All-settled semantics: a
    per-key failure is collected as {"key": …, "error": …} and never raises; only a
    failed source GET (or an invalid id) raises, before any write. Returns
    {"applied": [...], "failures": [...]}."""
    channels_dvr.require_on(cfg)
    src = _cid(src)
    dst = _cid(dst)
    call = call or channels_dvr._call
    source = client_settings(cfg, src, call=call)
    source = source if isinstance(source, dict) else {}
    applied = []
    failures = []
    for key in sorted(source):
        try:
            set_client_setting(cfg, dst, key, _setting_string(source[key]), call=call)
        except (channels_dvr.DvrError, UnicodeError) as exc:   # never raises: one bad key/value must not strand the rest
            failures.append({"key": key, "error": getattr(exc, "message", str(exc))})
        else:
            applied.append(key)
    return {"applied": applied, "failures": failures}


def reset_settings(cfg, cid, call=None):
    """Reset one client to defaults: DELETE every currently-set key that is in
    CATALOG_KEYS (the structural filter — catalog serverside.* keys are reset like any
    other). The two direct-bound keys, serverside.navigationitems and
    serverside.channelcollections, are never deleted: those currently set are reported
    in "skipped". Currently-set keys that are neither catalog nor those two are left
    completely alone — not deleted and not in any returned list (the plan's return shape
    has no "left" field). Per-key DELETE failures are collected as {"key": …, "error": …}
    and never raise; a failed GET of the current settings raises before any DELETE.
    Returns {"reset": [...], "skipped": [...], "failures": [...]}."""
    channels_dvr.require_on(cfg)
    cid = _cid(cid)
    call = call or channels_dvr._call
    current = client_settings(cfg, cid, call=call)
    current = current if isinstance(current, dict) else {}
    reset = []
    failures = []
    for key in sorted(current):
        if key not in CATALOG_KEYS:
            continue
        try:
            set_client_setting(cfg, cid, key, None, call=call)
        except (channels_dvr.DvrError, UnicodeError) as exc:   # never raises: one bad key/value must not strand the rest
            failures.append({"key": key, "error": getattr(exc, "message", str(exc))})
        else:
            reset.append(key)
    skipped = [key for key in (NAVIGATION_ITEMS_KEY, CHANNEL_COLLECTIONS_KEY) if key in current]
    return {"reset": reset, "skipped": skipped, "failures": failures}


def set_sidebar(cfg, cid, items, call=None):
    """Set a client's sidebar navigation: the comma-joined ``items`` on
    serverside.navigationitems, through set_client_setting. ``items`` must be a list of
    non-empty comma-free strings, at most 15 of them (the raw list is counted, before
    deduping); duplicates are dropped keeping first-seen order. An empty list joins to
    "" — a bare PUT, never a DELETE. Returns the raw answer."""
    channels_dvr.require_on(cfg)
    cid = _cid(cid)
    if isinstance(items, list) and len(items) > 15:
        raise channels_dvr.DvrError("the sidebar takes at most 15 items", 400)
    items = _str_list(items, "sidebar items")
    return set_client_setting(cfg, cid, NAVIGATION_ITEMS_KEY, ",".join(items), call=call)


def set_channelcollections(cfg, cid, slugs, call=None):
    """Set a client's channel collections: the comma-joined ``slugs`` on
    serverside.channelcollections, through set_client_setting. ``slugs`` must be a list
    of non-empty comma-free strings (no length cap); duplicates are dropped keeping
    first-seen order. An empty list joins to "" — a bare PUT, never a DELETE. Returns
    the raw answer."""
    channels_dvr.require_on(cfg)
    cid = _cid(cid)
    slugs = _str_list(slugs, "channel collection slugs")
    return set_client_setting(cfg, cid, CHANNEL_COLLECTIONS_KEY, ",".join(slugs), call=call)


# Backup writes. Shaping notes pinned by test: create is a body-less POST /backups with a 120 s
# timeout; delete is DELETE /backups?Name=<name> (capital Name, urlencode) behind confirm;
# download builds dvr_url + "/backups/download?name=<name>" (lowercase name) for the streaming
# handler in app.server and makes no call itself. Restore is the dangerous one: PUT
# /backups/restore stops the DVR server and leaves it disabled, its answer may be lost in the
# bounce (an unanswered DvrError is the expected outcome, never a failure), and the server is
# brought back by polling GET /dvr, POSTing the re-enable /dvr {"path": <path captured before
# the PUT>} on every failed poll (it usually fails while the server is still restarting) and
# again whenever a poll answers with recording disabled, until a GET reports it enabled — the
# bundle's own setup flow, with the path from our own GET /dvr, never from the browser. One
# restore (named or upload) at a time, module-wide.
RESTORE_POLL = 3.0              # seconds between GET /dvr polls while a restore bounces the server
RESTORE_TIMEOUT = 300           # give up polling (still-down) after this many seconds
# 2 GiB — confirm order of magnitude at manual gate (backups are whole-database zips; the
# server handler rejects Content-Length over this with 413 before parsing).
BACKUP_UPLOAD_MAX = 2 * 1024 * 1024 * 1024

_RESTORE_LOCK = threading.Lock()


def _backup_name(name):
    """A backup name for a query value: a non-empty string with no ``/``, no ``..`` and no
    control characters (C0 — CR, LF and tab included — or DEL): the name reaches a
    Content-Disposition header on download, so CR/LF here is header injection. A plain DVR
    backup filename like ``backup-2026-12-11.zip``; spaces are fine, they are urlencoded.
    Anything else is a DvrError 400 before any DVR call."""
    if not isinstance(name, str) or not name or "/" in name or ".." in name \
            or name == "." or _has_surrogate(name) \
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise channels_dvr.DvrError("invalid Channels DVR backup name %r" % (name,), 400)
    return name


def backup_create(cfg, call=None):
    """Create a backup now: POST /backups, no body, timeout=120 (a whole-database zip takes
    a while). Returns the DVR's raw answer."""
    channels_dvr.require_on(cfg)
    call = call or channels_dvr._call
    return call(cfg, "POST", "/backups", timeout=120)


def backup_delete(cfg, name, confirm=False, call=None):
    """Delete one backup: DELETE /backups?Name=<name> (capital ``Name``, urlencode — the
    captured shape, unlike the download's lowercase ``name``). Requires ``confirm is True``
    exactly — anything else is a DvrError 400 with no DVR call. Returns the raw answer."""
    channels_dvr.require_on(cfg)
    name = _backup_name(name)
    if confirm is not True:
        raise channels_dvr.DvrError("deleting a Channels DVR backup needs confirm", 400)
    call = call or channels_dvr._call
    return call(cfg, "DELETE", "/backups?" + urlencode({"Name": name}))


def backup_download_request(cfg, name, listed_dvr=None):
    """The URL the streaming download handler will fetch a backup from, and the filename to
    offer it under: (dvr_url + "/backups/download?" + urlencode({"name": name}), name) —
    lowercase ``name`` per the captured shape. Validates and builds only: no DVR call here;
    the server handler streams the bytes from it.

    listed_dvr, when the list link carries one, binds the download to the DVR that listed
    the backup: checked here against the SAME cfg snapshot require_on reads, so a config
    save racing the handler cannot swap the download to a different DVR's same-named
    backup between validation and lookup. Mismatch is a 409."""
    url = channels_dvr.require_on(cfg)
    if listed_dvr and str(listed_dvr).strip().rstrip("/") != str(url).strip().rstrip("/"):
        raise channels_dvr.DvrError(
            "the Channels DVR changed since this backup was listed; reload the list", 409)
    name = _backup_name(name)
    return url + "/backups/download?" + urlencode({"name": name}), name


@contextmanager
def _restore_lock():
    """One restore at a time across the module (named restore and upload share it): a
    non-blocking acquire, so a second concurrent restore is a DvrError 409 with no DVR
    call. Released on every exit path."""
    if not _RESTORE_LOCK.acquire(blocking=False):
        raise channels_dvr.DvrError("a Channels DVR backup restore is already in progress", 409)
    try:
        yield
    finally:
        _RESTORE_LOCK.release()


def _before_path(cfg, call):
    """The DVR's storage path from GET /dvr, captured before any restore PUT, with whether
    recording was enabled then. A missing or empty path is a DvrError 502 — never PUT
    blind, because the re-enable POST needs it. ``before_enabled`` matters to _wait_up:
    a server already disabled before dispatch proves no bounce when it merely stays
    disabled, so its later enabled answer can only count after real down evidence."""
    before = call(cfg, "GET", "/dvr")
    path = before.get("path") if isinstance(before, dict) else None
    if not isinstance(path, str) or not path:
        raise channels_dvr.DvrError(
            "Channels DVR did not report its storage path; refusing to restore blind", 502)
    return path, isinstance(before, dict) and before.get("enabled") is True


def _poll_says_down(exc):
    """Whether a failed restore poll is evidence the server went down. The server
    answered (any HTTP-error DvrError — not the unanswered transport wrapper _call
    raises) or refused/reset the connection (the process is gone, right after a
    dispatch that may have bounced it): both say down. A timed-out or otherwise
    unanswered poll says nothing — a hiccup before any transition is not a bounce."""
    if not isinstance(exc, channels_dvr.DvrError):
        return False
    if not getattr(exc, "unanswered", False):
        return True
    text = str(exc).lower()
    return "connection refused" in text or "connection reset" in text or "could not connect" in text


def _wait_up(cfg, before_path, call, poll=RESTORE_POLL, timeout=RESTORE_TIMEOUT,
             sleep=time.sleep, clock=time.monotonic, before_enabled=True, dispatched=False):
    """Poll GET /dvr until it reports the server up and recording enabled — strictly
    ``{"enabled": True}`` (missing, ``false``, ``0`` or ``"false"`` all read as not up:
    fail closed) — or ``timeout`` seconds pass (``poll`` seconds apart; ``sleep``/``clock``
    injectable for tests).

    A failed poll, and a poll whose answer is anything but enabled, each POST the re-enable
    (POST /dvr {"path": before_path} — the setup-flow variant, with the path captured
    pre-restore, never user input). The POST is retried on every such poll rather than once,
    because the first one usually lands while the server is still restarting. A POST's own
    failure is logged and ignored: the next poll decides, and up is never reported from
    anything but an enabled poll.

    Acceptance always needs the observed transition: the restore dispatch may not have
    landed at all (an unanswered PUT, a transport error on the upload), and even a
    delivered dispatch's first poll can race ahead of the bounce it just triggered — an
    enabled poll alone is never reported up. Polling continues for an observed
    down/disabled -> enabled transition; a poll that answers disabled/not-enabled,
    answers any HTTP error, or fails with a refused/reset connection (the server
    process is gone right after dispatch) before the first enabled one confirms the
    bounce happened, so the enabled poll after it reports up normally; a timed-out
    poll confirms nothing (a transport hiccup is not a down transition). If the server
    never goes down the result is {"ok": False, "state": "unconfirmed", "path": …}
    (never a false "up").

    Returns {"ok": True, "state": "up", "path": …} once an enabled poll follows an
    observed down transition, else {"ok": False, "state": "still-down", "path": …} — or,
    when no transition was ever observed, "unconfirmed". Neither shape raises."""
    deadline = clock() + timeout
    observed_down = False   # acceptance needs an observed transition (see docstring)
    while True:
        up = False
        answered = False
        try:
            answer = call(cfg, "GET", "/dvr")
            answered = True
            up = isinstance(answer, dict) and answer.get("enabled") is True
        except Exception as exc:            # noqa: BLE001 - a failed poll is a failed poll,
            # whatever raised it; still-down (never a crash) is the only safe shape here.
            # Only some failures are bounce evidence (see _poll_says_down): an answered
            # HTTP error, or a refused/reset connection right after dispatch. A timeout
            # is a hiccup, not a transition, and proves nothing.
            if _poll_says_down(exc):
                observed_down = True
            if not isinstance(exc, channels_dvr.DvrError):
                log.warning("Channels DVR restore: poll GET /dvr failed unexpectedly; "
                            "treating it as still down: %s", exc)
        if not up and answered and (before_enabled or dispatched):
            observed_down = True            # a definite not-enabled answer: the bounce was seen
            # (a server disabled before dispatch with no answered dispatch staying
            # disabled proves no bounce — only down-evidence failures count then; an
            # answered dispatch is itself the evidence the restore ran, so its
            # restarted-disabled answers count, and may be re-enabled below)
        if up and observed_down:
            return {"ok": True, "state": "up", "path": before_path}
        if up:                              # enabled, but no bounce was ever observed and the
            log.warning("Channels DVR restore: the server answers enabled before any bounce "
                        "was observed; the restore is unconfirmed, not up")
            remaining = deadline - clock()  # never re-enable a server that is already up:
            if remaining <= 0:              # it never went down, so there is nothing to fix
                return {"ok": False, "state": "unconfirmed", "path": before_path}
            sleep(min(poll, remaining))
            continue
        # Re-enable only when there is something to recover: the server was enabled
        # before dispatch, a bounce was actually observed, or the dispatch itself was
        # answered (an accepted restore leaves the server disabled until this POST —
        # skipping it would strand an accepted pre-disabled restore disabled forever).
        # A server disabled before dispatch whose restore never landed must not be
        # enabled as a side effect of polling.
        if before_enabled or observed_down or dispatched:
            try:
                call(cfg, "POST", "/dvr", {"path": before_path})
            except Exception as post_exc:      # noqa: BLE001 - logged and ignored; the next
                # poll decides (see the except above)
                log.warning("Channels DVR restore: re-enable POST /dvr failed; "
                            "polling decides: %s", post_exc)
        remaining = deadline - clock()
        if remaining <= 0:
            # One confirming read for the POST just sent: it may have landed at the deadline.
            try:
                answer = call(cfg, "GET", "/dvr")
                if isinstance(answer, dict) and answer.get("enabled") is True:
                    if observed_down:
                        return {"ok": True, "state": "up", "path": before_path}
                    return {"ok": False, "state": "unconfirmed", "path": before_path}
            except Exception:  # noqa: BLE001 - the confirming read is best-effort at the deadline
                pass
            if not observed_down:           # dispatch never observed bouncing:
                return {"ok": False, "state": "unconfirmed", "path": before_path}
            return {"ok": False, "state": "still-down", "path": before_path}        # throughout
        sleep(min(poll, remaining))


def backup_restore(cfg, name, confirm=False, call=None, poll=RESTORE_POLL,
                   timeout=RESTORE_TIMEOUT, sleep=time.sleep, clock=time.monotonic):
    """Restore one backup by name — this bounces the Channels DVR server. Requires
    ``confirm is True`` exactly (400, no call, otherwise) and the module restore lock
    (409 if a restore is already running). Sequence, all under the lock:
    1. GET /dvr and capture path (missing → DvrError 502, before any PUT);
    2. PUT /backups/restore {"Name": name} — an ``unanswered`` DvrError is the expected
       bounce (the request may have been carried out and the answer lost), so proceed to
       polling: the tail reports ``unconfirmed``, never up, unless a poll observes
       the server down/disabled before it comes back enabled; any other DvrError propagates
       (restore refused, server presumed still up, no polling);
    3. _wait_up: poll, a re-enable POST on every failed (or not-enabled) poll, up only once
       recording is enabled, else still-down (or unconfirmed, above).
    Returns _wait_up's {"ok", "state", "path"} dict."""
    channels_dvr.require_on(cfg)
    name = _backup_name(name)
    if confirm is not True:
        raise channels_dvr.DvrError("restoring a Channels DVR backup needs confirm", 400)
    call = call or channels_dvr._call
    with _restore_lock():
        before_path, before_enabled = _before_path(cfg, call)
        dispatched = False
        try:
            call(cfg, "PUT", "/backups/restore", {"Name": name})
            dispatched = True   # answered: the restore was accepted
        except channels_dvr.DvrError as exc:
            if not getattr(exc, "unanswered", False):
                raise
            # never answered: the restore may not have landed — polling decides (above)
        return _wait_up(cfg, before_path, call, poll=poll, timeout=timeout,
                        sleep=sleep, clock=clock, before_enabled=before_enabled,
                        dispatched=dispatched)


# Multipart parsing for restore-upload. Minimal stdlib-only parser (cgi is gone in 3.13):
# the stream is read in 256 KiB chunks and at most len(boundary)+4 bytes are ever held back
# unresolved (a delimiter split across chunks), splitting only on \r\n--<boundary> followed
# by \r\n (next part) or -- (final) — boundary-like bytes mid-line or followed by other
# characters are payload. Part headers are capped at 8 KiB; file parts spool to a
# TemporaryFile (the payload is never fully in RAM), text fields are collected as strings
# (capped at _TEXT_FIELD_MAX each — they are the only part held whole in RAM).
_MULTIPART_CHUNK = 256 * 1024
_PART_HEADERS_MAX = 8 * 1024
_TEXT_FIELD_MAX = 64 * 1024               # text parts are collected in RAM; file parts spool
_PARTS_MAX = 8                            # restore-upload carries confirm + file; headroom only
_TEXT_TOTAL_MAX = 64 * 1024               # aggregate RAM held by text fields across all parts


def _split_header_params(value):
    """Split a header value on ';' outside quoted strings (quotes and backslashes kept
    verbatim for _unquote_param)."""
    parts = []
    current = []
    in_quotes = False
    escaped = False
    for ch in value:
        if escaped:
            current.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            current.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
            continue
        if ch == ";" and not in_quotes:
            parts.append("".join(current))
            current = []
            continue
        current.append(ch)
    parts.append("".join(current))
    return parts


def _unquote_param(value):
    """One header parameter value: surrounding quotes removed and backslash escapes
    resolved; an unquoted value passes through stripped."""
    value = value.strip()
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        out = []
        escaped = False
        for ch in value[1:-1]:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                escaped = True
            else:
                out.append(ch)
        if escaped:
            out.append("\\")
        return "".join(out)
    return value


def _part_disposition(header_block):
    """(name, filename) from one part's headers, filename None for a text field and a
    string (possibly "") for a file part. Malformed headers — a line without a colon, no
    form-data Content-Disposition, or no name — are a DvrError 400."""
    try:
        text = header_block.decode("utf-8")
    except UnicodeDecodeError:
        text = header_block.decode("latin-1")
    headers = {}
    for line in text.split("\r\n"):
        if not line:
            continue
        if ":" not in line:
            raise channels_dvr.DvrError("malformed multipart part header", 400)
        key, value = line.split(":", 1)
        headers[key.strip().lower()] = value.strip()
    disposition = headers.get("content-disposition")
    if disposition is None:
        raise channels_dvr.DvrError("multipart part has no Content-Disposition", 400)
    segments = _split_header_params(disposition)
    if not segments or segments[0].strip().lower() != "form-data":
        raise channels_dvr.DvrError("multipart part is not form-data", 400)
    params = {}
    for segment in segments[1:]:
        if "=" not in segment:
            continue
        key, value = segment.split("=", 1)
        params[key.strip().lower()] = _unquote_param(value)
    name = params.get("name")
    if not name:
        raise channels_dvr.DvrError("multipart part has no name", 400)
    return name, params.get("filename")


def parse_multipart(stream, content_length, boundary):
    """Parse a multipart/form-data body from ``stream`` (read in 256 KiB chunks, never
    more than ``content_length`` bytes in total) under ``boundary`` (str or bytes).
    Returns (fields, parts): fields is {name: str} for text parts, parts is
    {name: (filename, TemporaryFile)} for file parts, each spool rewound to 0 and owned
    by the caller (close them). Truncated or malformed input is a DvrError 400 (any
    spools created along the way are closed)."""
    if isinstance(boundary, str):
        try:
            boundary = boundary.encode("utf-8")
        except UnicodeError:
            raise channels_dvr.DvrError("multipart boundary is invalid", 400) from None
    elif isinstance(boundary, (bytes, bytearray)):
        boundary = bytes(boundary)
    else:
        raise channels_dvr.DvrError("multipart boundary is missing", 400)
    boundary = boundary.strip()
    if len(boundary) >= 2 and boundary.startswith(b'"') and boundary.endswith(b'"'):
        boundary = boundary[1:-1].strip()
    if not boundary:
        raise channels_dvr.DvrError("multipart boundary is missing", 400)
    if isinstance(content_length, bool) or not isinstance(content_length, int) \
            or content_length < 0:
        raise channels_dvr.DvrError("multipart uploads need a valid Content-Length", 400)

    needle = b"\r\n--" + boundary                 # a part delimiter inside the body
    initial = b"--" + boundary                     # the first delimiter has no leading CRLF
    keep = len(boundary) + 4                      # unresolved tail held back: len(needle)
    fields = {}
    parts = {}
    part_count = 0
    text_total = 0                                # bytes of text fields finished so far (RAM held)
    current = None                                # {"name", "filename", "spool", "buf"}
    state = "preamble"                            # preamble -> headers -> body (-> headers …)
    done = False
    buf = bytearray()
    remaining = content_length

    def emit(data):
        if not data or current is None:
            return
        if current["spool"] is not None:
            current["spool"].write(data)
        elif len(current["buf"]) + len(data) > _TEXT_FIELD_MAX:
            raise channels_dvr.DvrError("multipart text field is too large", 400)
        elif text_total + len(current["buf"]) + len(data) > _TEXT_TOTAL_MAX:
            raise channels_dvr.DvrError("multipart text fields are too large in total", 400)
        else:
            current["buf"] += data

    def finish():
        nonlocal current, text_total
        if current["filename"] is None:
            text_total += len(current["buf"])
            try:
                fields[current["name"]] = bytes(current["buf"]).decode("utf-8")
            except UnicodeDecodeError:
                raise channels_dvr.DvrError("multipart text field is not UTF-8", 400)
        else:
            current["spool"].seek(0)
            previous = parts.get(current["name"])
            if previous is not None:
                previous[1].close()               # duplicate name: the later part wins
            parts[current["name"]] = (current["filename"], current["spool"])
        current = None

    def close_spools():
        spools = [spool for _name, spool in parts.values()]
        if current is not None and current["spool"] is not None:
            spools.append(current["spool"])
        for spool in spools:
            try:
                spool.close()
            except Exception:                     # noqa: BLE001 - cleanup must not mask the error
                pass

    try:
        while not done and remaining > 0:
            wanted = min(_MULTIPART_CHUNK, remaining)
            chunk = stream.read(wanted)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            if len(chunk) > wanted:               # a stream that ignores the size: stay in bounds
                chunk = chunk[:wanted]
            remaining -= len(chunk)
            buf += chunk
            while not done:
                if state == "preamble":
                    idx = buf.find(initial)
                    if idx < 0:
                        if len(buf) > keep:
                            del buf[:len(buf) - keep]
                        break
                    after = idx + len(initial)
                    if len(buf) < after + 2:
                        if idx:
                            del buf[:idx]
                        break
                    follow = bytes(buf[after:after + 2])
                    if follow == b"\r\n":
                        del buf[:after + 2]
                        state = "headers"
                        continue
                    if follow == b"--":
                        done = True
                        break
                    del buf[:after]               # lookalike in the preamble: discard through it
                    continue
                if state == "headers":
                    idx = buf.find(b"\r\n\r\n")
                    if idx < 0:
                        # +3: a terminator split across reads holds up to 3 of its bytes
                        # in buf; the completed-header idx check below enforces the cap.
                        if len(buf) > _PART_HEADERS_MAX + 3:
                            raise channels_dvr.DvrError("multipart part headers are too large", 400)
                        break
                    if idx > _PART_HEADERS_MAX:
                        raise channels_dvr.DvrError("multipart part headers are too large", 400)
                    block = bytes(buf[:idx])
                    del buf[:idx + 4]
                    name, filename = _part_disposition(block)
                    part_count += 1
                    if part_count > _PARTS_MAX:
                        raise channels_dvr.DvrError("multipart body has too many parts", 400)
                    current = {"name": name, "filename": filename,
                               "spool": tempfile.TemporaryFile() if filename is not None else None,
                               "buf": bytearray()}
                    state = "body"
                    continue
                # state == "body"
                idx = buf.find(needle)
                if idx < 0:
                    if len(buf) > keep:
                        emit(bytes(buf[:len(buf) - keep]))
                        del buf[:len(buf) - keep]
                    break
                after = idx + len(needle)
                if len(buf) < after + 2:
                    if idx:
                        emit(bytes(buf[:idx]))
                        del buf[:idx]
                    break
                follow = bytes(buf[after:after + 2])
                if follow == b"\r\n":
                    emit(bytes(buf[:idx]))
                    finish()
                    del buf[:after + 2]
                    state = "headers"
                    continue
                if follow == b"--":
                    emit(bytes(buf[:idx]))
                    finish()
                    done = True
                    break
                emit(bytes(buf[:after]))          # lookalike (\r\n--<boundary>X…): it is payload
                del buf[:after]
                continue
        if not done:
            raise channels_dvr.DvrError("truncated multipart body", 400)
    except Exception:
        close_spools()
        raise
    return fields, parts


_UPLOAD_CHUNK = 256 * 1024


def _upload_stream(fileobj, filename):
    """(body, headers): a streaming multipart/form-data body with one ``file`` part
    (application/zip), so the backup is never held whole in RAM (the incoming handler
    already spooled it to disk). Framing is single, always: requests sends a generator
    body chunked (``Transfer-Encoding: chunked``) and no Content-Length is set here —
    a manual Content-Length on top of a generator would put BOTH framings on the wire
    (requests prepares it that way). The generator yields head, the file in bounded
    reads, and the tail, so the length actually sent is exactly the length streamed."""
    boundary = uuid.uuid4().hex
    safe_name = filename.replace("\\", "\\\\").replace('"', '\\"')
    head = ("--%s\r\n"
            "Content-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
            "Content-Type: application/zip\r\n\r\n"
            % (boundary, safe_name)).encode("utf-8")
    tail = ("\r\n--%s--\r\n" % boundary).encode("utf-8")

    def chunks():
        yield head
        while True:
            chunk = fileobj.read(_UPLOAD_CHUNK)
            if not chunk:
                break
            yield chunk
        yield tail

    headers = {"Content-Type": "multipart/form-data; boundary=" + boundary}
    return chunks(), headers


def backup_restore_upload(cfg, fileobj, filename, confirm=False, call=None,
                          poll=RESTORE_POLL, timeout=RESTORE_TIMEOUT,
                          sleep=time.sleep, clock=time.monotonic, expected_dvr=None):
    """Restore from an uploaded backup zip: POST /backups/restore/upload as a streaming
    multipart body (``_upload_stream``: one ``file`` part, application/zip, timeout
    (10, 300) — not _call, which is JSON), then the same _wait_up tail as a named restore. Requires
    ``confirm is True`` exactly (400, no call and no upload, otherwise — the handler also
    checks the multipart confirm field, and this rechecks) and the module restore lock
    (409 under contention). The storage path is captured via GET /dvr first (missing →
    DvrError 502 before any upload). A non-2xx answer is a DvrError 502 with the DVR's
    text truncated (the URL in the message is the DVR base only — no filename or secrets).
    A transport failure enters the same _wait_up tail (the upload may
    have landed and bounced the DVR with the answer lost — polling decides, exactly like a
    named restore; an upload that never landed reads enabled on every poll, never gets a
    spurious re-enable POST, and reports ``unconfirmed``, not up),
    while a non-2xx answer stays a 502 with no polling: the server answered, so no
    bounce is in flight. Ownership: ``fileobj`` stays the caller's (the handler's spool) —
    this never closes it, though it seeks it to 0 when it can. Returns _wait_up's dict."""
    url = channels_dvr.require_on(cfg)
    if expected_dvr is not None and str(expected_dvr).strip().rstrip("/") != str(url).strip().rstrip("/"):
        raise channels_dvr.DvrError(
            "the Channels DVR changed while the backup was uploading; reload and retry", 409)
    if confirm is not True:
        raise channels_dvr.DvrError("restoring a Channels DVR backup needs confirm", 400)
    if not isinstance(filename, str) or not filename or _has_surrogate(filename) \
            or any(ord(c) < 32 or ord(c) == 127 for c in filename):
        raise channels_dvr.DvrError("invalid Channels DVR backup filename %r" % (filename,), 400)
    call = call or channels_dvr._call
    with _restore_lock():
        before_path, before_enabled = _before_path(cfg, call)
        try:
            fileobj.seek(0)
        except Exception:                         # noqa: BLE001 - a non-seekable file uploads as-is
            pass
        body, headers = _upload_stream(fileobj, filename)
        try:
            resp = requests.post(url + "/backups/restore/upload", data=body, headers=headers,
                                 timeout=(10, 300))
        except requests.RequestException as exc:
            # The answer was lost, not necessarily the upload: the DVR may have
            # taken the restore and bounced. Poll like a named restore, but
            # An upload that never landed reads enabled on every poll and must come
            # back unconfirmed (no re-enable POST), while a landed one gets the
            # usual re-enable and reports up.
            log.warning("Channels DVR restore upload to %s did not answer; "
                        "polling whether the restore landed: %s", url, str(exc)[:300])
            return _wait_up(cfg, before_path, call, poll=poll, timeout=timeout,
                            sleep=sleep, clock=clock, before_enabled=before_enabled)
        status = getattr(resp, "status_code", None)
        if status is None or not 200 <= status < 300:
            text = getattr(resp, "text", "") or ""
            if isinstance(text, bytes):
                text = text.decode("utf-8", "replace")
            detail = str(text).strip()[:300]
            raise channels_dvr.DvrError(
                "Channels DVR answered %s for POST /backups/restore/upload: %s"
                % (status, detail or "upload refused"), 502)
        return _wait_up(cfg, before_path, call, poll=poll, timeout=timeout,
                        sleep=sleep, clock=clock, before_enabled=before_enabled,
                        dispatched=True)   # a 2xx upload answer: the restore was accepted
