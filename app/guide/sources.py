"""Where each listed channel's guide comes from: the summary behind Settings > Guide."""

import time

from app import guide
from app.guide import dvrguide, index, output, xmltv

# A better source beats a worse one when a channel is in more than one lineup.
_RANK = {"own": 3, "fastchannels": 2, "events": 1, "none": 0}


def _wanted_by_channel(needs):
    """{coax channel id: [(provider id, xmltv id)]} from the plan's {provider id: {xmltv id: [coax channel ids]}}."""
    out = {}
    for pid, wanted in needs.items():
        for xid, coax_ids in wanted.items():
            for cid in coax_ids:
                out.setdefault(cid, []).append((pid, xid))
    return out


def _kinds(config, wanted, extra, ch, usable):
    """(best kind, {provider id of an own XMLTV id}) of one channel, from the plan xmltv.build_plan made (as
    _wanted_by_channel lists it). Only a source in usable (known, switched on, with an XMLTV URL) can give the kind;
    every own provider is still returned."""
    kind, own = "none", set()
    own_id = ((ch.get("guide") or {}).get("xmltv_id") or "").strip()
    for pid, xid in wanted.get(int(ch["id"]), ()):
        if xid in extra.get(pid, ()) and xid != own_id:
            found = "fastchannels"
        else:
            found = "own"
            own.add(pid)
        if pid in usable and _RANK[found] > _RANK[kind]:
            kind = found
    if kind == "none" and xmltv._is_event_channel(config, ch):
        kind = "events"
    return kind, own


def _sources(config):
    """{provider or standalone source id: (display name, kind, switched off, XMLTV URL)}."""
    logins = guide.Logins(config)
    out = {}
    for p in config.get("providers") or []:
        pid = str(p.get("id"))
        kind = "fastchannels" if p.get("type") == "fastchannels" else "provider"
        off = p.get("enabled", True) is False
        out[pid] = (logins.text(p.get("name")) or pid, kind, off, "" if off else xmltv.provider_xmltv_url(p))
    for x in config.get("xmltv_sources") or []:
        pid = str(x.get("id"))
        off = x.get("enabled", True) is False
        out[pid] = (logins.text(x.get("name")) or pid, "standalone", off, "" if off else (x.get("url") or "").strip())
    return out


def summary(config, now=None):
    """The guide of each listed channel (a channel in several lineups counts once, by its best source), the sources
    that carry them and what the other players get. See the Guide tab."""
    now = time.time() if now is None else now
    configured = bool(dvrguide._url(config))
    extra = {}
    needs, _ = xmltv.build_plan(config, extra)
    wanted = _wanted_by_channel(needs)
    best, sent = {}, set()
    for lineup in config.get("lineups") or []:
        for ch, _position, _name in output._entries(config, lineup.get("id")):
            key = str(ch.get("id"))
            best.setdefault(key, ch)
            if output.sends_station(lineup, ch):
                sent.add(key)
    known = _sources(config)
    usable = {pid for pid, (_name, _kind, off, url) in known.items() if not off and url}
    fc_on = any(kind == "fastchannels" and not off for _name, kind, off, _url in known.values())
    counts = {"own": {}, "fastchannels": 0, "events": 0, "none": 0, "no_guide": 0}
    for key, ch in best.items():
        try:
            kind, own = _kinds(config, wanted, extra, ch, usable)
        except (TypeError, ValueError):
            kind, own = "none", set()       # a channel id that is no number is in no plan
        for pid in own:         # a row for every source named, even one that cannot give the guide
            counts["own"][pid] = counts["own"].get(pid, 0) + 1
        if kind != "own":
            counts[kind] += 1
        if kind == "none" and not (configured and key in sent):
            counts["no_guide"] += 1
    status = index.status()
    rows = []
    for pid, n in counts["own"].items():
        name, kind, off, url = known.get(pid, (pid, "provider", False, ""))
        if kind == "fastchannels" and not fc_on:
            continue
        info = status.get("xmltv-" + pid) or {}
        horizon = index.horizon("xmltv-" + pid)
        ahead = round((horizon - now) / 86400, 1) if horizon is not None and horizon > now else None
        rows.append({
            "id": pid, "name": name, "kind": kind, "channels": n, "programs": info.get("programs", 0),
            "read_at": info.get("read_at"), "days_ahead": ahead,
            "error": ("unknown source" if pid not in known else "switched off" if off else "no XMLTV URL" if not url
                      else info.get("error", "")),
            "native": None if kind != "fastchannels" else not _plain_guide(pid)})
    rows.sort(key=lambda r: (output._name_key(r["name"]), r["id"]))
    return {
        "dvr": {"configured": configured, "stations": len(sent)},
        "own": rows,
        "fastchannels": {"channels": counts["fastchannels"]} if fc_on else None,
        "events": counts["events"],
        "no_guide": counts["no_guide"],
        "xmltv_none": counts["none"],
        "lineups": [{"id": str(lu.get("id")), "name": str(lu.get("name") or lu.get("id")),
                     "guide": lu.get("guide") or "per-channel"}
                    for lu in config.get("lineups") or [] if lu.get("enabled", True) is not False]}


def _plain_guide(pid):
    from app.providers import fastchannels
    return fastchannels.load_state(pid)["plain_guide"]
