"""The Channels page's view: what each lineup sends to Channels DVR (the playlist's own function), beside what
Channels DVR says it has. Read-only: nothing here changes config or Channels DVR."""

import time

from app import channels_dvr
from app.guide import output
from app.guide.dvrguide import _station, _text

COAX_DEVICE = channels_dvr.device_id("")    # every coax source's DeviceID starts with it


def build(cfg, catalogs, devices, numbered_cfg=None):
    """cfg: the config. catalogs: {provider id: catalog}. devices: GET /devices of Channels DVR, None when it was
    not read. numbered_cfg(cfg, lineup) returns cfg with provider numbers, for lineups sorted by them; provider
    numbers do not depend on the lineup, so it is called once per build, for the first such lineup."""
    found = {str(d.get("DeviceID")): d for d in devices or []}
    pnum_cfg, pnum_done = cfg, False
    lineups, rows, extra = [], [], []
    sent = set()                    # channel ids with a row
    coax_on = set()                 # DeviceIDs of the switched-on lineups
    for lineup in cfg.get("lineups") or []:
        if lineup.get("enabled", True) is False:
            continue
        lid = lineup["id"]
        device = found.get(channels_dvr.device_id(lid))
        coax_on.add(channels_dvr.device_id(lid))
        theirs = {str(c.get("ID")): c for c in (device or {}).get("Channels") or []}
        note = ""
        if lineup.get("number_lineup"):
            note = str(lineup.get("number_lineup_name") or "").strip() or str(lineup["number_lineup"])
        elif isinstance(lineup.get("start_number"), int):
            note = "start number"
        # added is False only when Channels DVR was read and has no such source.
        lineups.append({"id": lid, "name": lineup.get("name") or "", "number_note": note,
                        "added": devices is None or device is not None})
        renumbers = (lineup.get("dvr") or {}).get("numbering") == "ignore"    # Channels DVR numbers this source itself
        if numbered_cfg and lineup.get("sort") == "provider":
            if not pnum_done:
                pnum_cfg, pnum_done = numbered_cfg(cfg, lineup), True
            ncfg = pnum_cfg
        else:
            ncfg = cfg
        ids = set()
        for ch, number, name in output.numbered(ncfg, lid):
            coax_id = output.tvg_id(ch)
            ids.add(coax_id)
            game = output.is_game(ch)
            if not game:
                sent.add(str(ch["id"]))
            station = output.sends_station(lineup, ch)
            mine = _station(station)    # "" for one that is no number: Channels DVR would never show it
            diff = []
            if device is not None:
                their = theirs.get(coax_id)
                if their is None:
                    diff = ["missing"]
                else:
                    if number and not renumbers and _same(str(their.get("GuideNumber") or "")) != _same(number):
                        diff.append("number")
                    if str(their.get("GuideName") or "").strip() != output._title(name):
                        diff.append("name")
                    # Without a station from coax, one in Channels DVR is its own mapping, which a sync keeps.
                    if mine and _station(their.get("Station")) != mine:
                        diff.append("station")
            rows.append({"key": "%s:%s" % (lid, coax_id), "lineup": lid, "channel": None if game else ch["id"],
                         "game": game, "number": number, "name": name, "station": station, "diff": diff})
        extra += [_entry(lid, c) for cid, c in theirs.items() if cid not in ids]

    others = []
    for did, device in found.items():
        channels = device.get("Channels") or []
        if not did.startswith(COAX_DEVICE):
            source = _text(device.get("FriendlyName")) or did
            others += [{"source": source, "number": str(c.get("GuideNumber") or ""), "name": _text(c.get("GuideName")),
                        "station": _station(c.get("Station"))} for c in channels]
        elif did not in coax_on:    # a lineup switched off or deleted: what Channels DVR still has of it
            lid = next((l["id"] for l in cfg.get("lineups") or [] if channels_dvr.device_id(l["id"]) == did), "")
            extra += [_entry(lid, c) for c in channels]

    return {"checked": devices is not None, "checked_at": int(time.time()) if devices is not None else 0, "error": "",
            "lineups": lineups, "rows": rows, "extra": extra, "not_sent": _not_sent(cfg, sent), "others": others,
            "matches": _matches(cfg, catalogs)}


def _same(number):
    """A number as output._num compares it ("01" is "1"); text that is no number compares as it is."""
    try:
        return output._num(number)
    except ValueError:
        return number


def _entry(lineup_id, their):
    return {"lineup": lineup_id, "id": str(their.get("ID") or ""), "number": str(their.get("GuideNumber") or ""),
            "name": _text(their.get("GuideName"))}


def _not_sent(cfg, sent):
    """{channel id: why no lineup sends it}, the first reason that applies."""
    off = output.off_providers(cfg)
    holding = {}
    for lineup in cfg.get("lineups") or []:
        for cid in lineup.get("channels") or []:
            holding.setdefault(str(cid), []).append(lineup)
    out = {}
    for ch in cfg.get("channels") or []:
        cid = str(ch.get("id"))
        if cid in sent:
            continue
        refs = ch.get("streams") or []
        held_by = holding.get(cid) or []
        if output.source_only(cfg, ch):
            out[cid] = "event"
        elif not ch.get("enabled", True):
            out[cid] = "off"
        elif refs and all(str(r.get("provider")) in off for r in refs):
            out[cid] = "providers_off"
        elif not held_by:
            out[cid] = "no_lineup"
        elif all(l.get("enabled", True) is False for l in held_by):
            out[cid] = "lineups_off"
    return out


def _matches(cfg, catalogs):
    """{channel id: {provider id: [streams with its station]}}, only providers the channel has no stream from."""
    off = output.off_providers(cfg)
    stations = {}       # provider id: {station id: [streams, in catalog order]}
    for provider in cfg.get("providers") or []:
        pid = str(provider.get("id"))
        if pid in off:
            continue
        picked = set(provider.get("groups") or [])
        for s in (catalogs.get(provider.get("id")) or {}).get("streams") or []:
            station = str(s.get("station_id") or "").strip()
            if station and (s.get("group") or "") in picked:
                stations.setdefault(pid, {}).setdefault(station, []).append(
                    {"stream_id": str(s.get("stream_id")), "name": s.get("name") or ""})
    out = {}
    for ch in cfg.get("channels") or []:
        station = str((ch.get("guide") or {}).get("station_id") or "").strip()
        has = {str(r.get("provider")) for r in ch.get("streams") or []}
        hits = {pid: by[station] for pid, by in stations.items() if pid not in has and station in by}
        if station and hits:
            out[str(ch.get("id"))] = hits
    return out
