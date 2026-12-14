"""Channels DVR admin: reads (backups, clients, client settings, Trash, missing content, frames)
and maintenance actions (a closed allowlist of body-less PUTs, plus prune-deleted with ids).

channels_dvr.py owns source sync state (Syncer baselines/locks) and dvrmon.py owns the 10 s polling
monitor with a 2-arg injected callable — admin is stateless request/response over _call(cfg, …), so it
gets its own module instead of tangling either lifecycle. Every function calls require_on(cfg) first
and takes an injectable call with the full channels_dvr._call signature (timeout=/missing_ok= included),
the dvr_collections injection pattern. No caching: admin reads are on-demand per click.

Maintenance is core only here — no routes or UI buttons yet. MANUAL GATE: no maintenance button may
ship until the maintainer clicks that action once against the real DVR (.10) and it behaves as
captured (Task 5 enables buttons individually). DELETE /dvr/guide is deliberately excluded from the
allowlist (highest risk on the DVR page) and pinned unreachable by test.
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
