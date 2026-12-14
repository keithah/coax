"""Channels DVR admin reads: backups, clients, client settings, Trash, missing content and frames.

channels_dvr.py owns source sync state (Syncer baselines/locks) and dvrmon.py owns the 10 s polling
monitor with a 2-arg injected callable — admin is stateless request/response over _call(cfg, …), so it
gets its own module instead of tangling either lifecycle. Every function calls require_on(cfg) first
and takes an injectable call with the full channels_dvr._call signature (timeout=/missing_ok= included),
the dvr_collections injection pattern. No caching: admin reads are on-demand per click.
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
