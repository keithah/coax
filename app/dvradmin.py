"""Channels DVR admin: reads (backups, clients, client settings, Trash, missing content, frames),
maintenance actions (a closed allowlist of body-less PUTs, plus prune-deleted with ids), and
client writes (per-key settings, rename/remove, copy/reset, sidebar, channel collections).

channels_dvr.py owns source sync state (Syncer baselines/locks) and dvrmon.py owns the 10 s polling
monitor with a 2-arg injected callable — admin is stateless request/response over _call(cfg, …), so it
gets its own module instead of tangling either lifecycle. Every function calls require_on(cfg) first
and takes an injectable call with the full channels_dvr._call signature (timeout=/missing_ok= included),
the dvr_collections injection pattern. No caching: admin reads are on-demand per click.

Maintenance is core only here — no routes or UI buttons yet. MANUAL GATE: no maintenance button may
ship until the maintainer clicks that action once against the real DVR (.10) and it behaves as
captured (Task 5 enables buttons individually). DELETE /dvr/guide is deliberately excluded from the
allowlist (highest risk on the DVR page) and pinned unreachable by test.

Client writes are likewise core only — no routes or UI yet. MANUAL GATE: no client-write button may
ship until the maintainer clicks each one once against the real DVR (.10) — rename, set a setting,
bare-PUT it empty (confirm it shows empty, not inherited), DELETE it back to inherit, copy
global→client, reset (confirm the sidebar survives), sidebar ≤15 round-trip — with
remove-client verified LAST, on a sacrificial stale client only.
"""

from urllib.parse import quote, urlencode

from app import channels_dvr

CLIENTS_PATH = "/dvr/clients/info"


def backups_list(cfg, call=None):
    """The DVR's backups: GET /dvr for the storage path and last backup, then GET /backups
    under <path>/Database without stats. Returns {"backups": [{name, time}], "path", "last_backup"}."""
    channels_dvr.require_on(cfg)
    call = call or channels_dvr._call
    info = call(cfg, "GET", "/dvr")
    info = info if isinstance(info, dict) else {}
    path = info.get("path") or ""
    database = str(path).rstrip("/") + "/Database"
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
        return (float(value), "")
    if isinstance(value, str) and value:
        try:
            return (float(value), "")
        except ValueError:
            return (0.0, value)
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
    path = "/dvr/clients/settings/" + quote(str(cid), safe="")
    data = call(cfg, "GET", path, missing_ok=True)
    if data is None:
        raise channels_dvr.DvrError("unknown Channels DVR client %s" % (cid,), 404)
    return data


def trash_list(cfg, call=None):
    """The DVR Trash, most recently deleted first: GET /dvr/files?deleted=1... Raw passthrough."""
    channels_dvr.require_on(cfg)
    call = call or channels_dvr._call
    path = "/dvr/files?" + urlencode({"deleted": "1", "raw": "false", "sort": "date_deleted", "limit": "5000"})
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
            any(not isinstance(item, str) or not item for item in ids):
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
    if needs_confirm and not confirm:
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
# value, a bare PUT ending at the <key> sets it empty, and DELETE …/settings/<cid>/<key>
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
            or "\x00" in cid or cid in (".", ".."):
        raise channels_dvr.DvrError("invalid Channels DVR client id %r" % (cid,), 400)
    return cid


def _key(key):
    """A client-setting key for a write path: a non-empty string of at most 200 chars with
    no ``/`` and no whitespace or control characters (it goes into the path raw, as one
    dotted segment). Anything else is a DvrError 400 before any DVR call."""
    if not isinstance(key, str) or not key or len(key) > 200 or "/" in key \
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in key):
        raise channels_dvr.DvrError("invalid client setting key %r" % (key,), 400)
    return key


def _alias(alias):
    """A client alias: a string that is non-empty (a whitespace-only alias is empty for
    this purpose), at most 128 chars like a client id, with no NUL/control characters.
    Unlike ``_cid`` it may contain ``/`` and ``\\``: the alias travels in a JSON body
    (``{"Alias": …}``), never in a path segment. Anything else is a DvrError 400."""
    if not isinstance(alias, str) or not alias.strip() or len(alias) > 128 \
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
    is quoted, the dotted key goes in raw (validated). ``value`` must be a string or None;
    anything else is a DvrError 400 before any DVR call. Returns the DVR's raw answer."""
    channels_dvr.require_on(cfg)
    cid = _cid(cid)
    key = _key(key)
    if value is not None and not isinstance(value, str):
        raise channels_dvr.DvrError("client setting value must be a string or null", 400)
    call = call or channels_dvr._call
    path = "/dvr/clients/settings/" + quote(cid, safe="") + "/" + key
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
            set_client_setting(cfg, dst, key, source[key], call=call)
        except channels_dvr.DvrError as exc:
            failures.append({"key": key, "error": exc.message})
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
        except channels_dvr.DvrError as exc:
            failures.append({"key": key, "error": exc.message})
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
