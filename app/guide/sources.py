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


def _kinds(config, wanted, ch, carries):
    """(best kind, {provider id of an own XMLTV id: whether it carries it}, {provider id of a FastChannels station
    pair}) of one channel, from the plan xmltv.build_plan made (as _wanted_by_channel lists it). Only a pair
    carries(pid, xmltv id) can give the kind; every source named is still returned."""
    kind, own, station = "none", {}, set()
    # The channel's own pair. Any other is FastChannels' for its station, also with an id another channel has as its own.
    own_pair = (str(xmltv._channel_provider(ch)), ((ch.get("guide") or {}).get("xmltv_id") or "").strip())
    for pid, xid in wanted.get(int(ch["id"]), ()):
        if (str(pid), xid) != own_pair:
            found = "fastchannels"
            station.add(pid)
        else:
            found = "own"
            own[pid] = own.get(pid, False) or carries(pid, xid)
        if _RANK[found] > _RANK[kind] and carries(pid, xid):
            kind = found
    if kind == "none" and xmltv._is_event_channel(config, ch):
        kind = "events"
    return kind, own, station


def _carrier(usable, now):
    """carries(pid, xmltv id): the source is usable and its feed has programs for the id that have not ended. A
    source with no usable index yet (never read, or damaged) may have them, as the Guide page counts it (browse.maybe)."""
    covered = {}

    def ids(pid):
        if pid not in covered:
            found = None
            reader = index.open_reader("xmltv-" + pid, now=now)
            if reader is not None:
                with reader:
                    found = reader.covered()
                    if reader.damaged:
                        found = None
            covered[pid] = found
        return covered[pid]

    def carries(pid, xid):
        if pid not in usable:
            return False
        found = ids(pid)
        return found is None or xid in found
    return carries


def _sources(config, needs):
    """{provider or standalone source id: (display name, kind, switched off, XMLTV URL, the provider as the refresh reads
    it)}. needs: the plan's {source id: {xmltv id: ...}}, which a Plex lineup source's address is made of."""
    logins = guide.Logins(config)
    out = {}
    for p in config.get("providers") or []:
        pid = str(p.get("id"))
        kind = "fastchannels" if p.get("type") == "fastchannels" else "provider"
        off = p.get("enabled", True) is False
        out[pid] = (logins.text(p.get("name")) or pid, kind, off, "" if off else xmltv.provider_xmltv_url(p), p)
    for x in config.get("xmltv_sources") or []:
        pid = str(x.get("id"))
        off = x.get("enabled", True) is False
        # As the refresh makes it of a standalone source (xmltv.refresh), so built_from reads its URL the same way.
        spec = {"id": x.get("id"), "name": x.get("name"), "type": "m3u", "xmltv_url": x.get("url") or "", "lines": []}
        if isinstance(x.get("plex"), dict):     # Plex's guide has no URL: its address is the lineup and its stations
            from app.guide import plexguide
            spec.update(plex=x["plex"], xmltv_url=plexguide.address(x["plex"], needs.get(pid, {}), pid))
        out[pid] = (logins.text(x.get("name")) or pid, "standalone", off, "" if off else spec["xmltv_url"].strip(), spec)
    return out


def _changed(pid, url, spec):
    """The source's index was built from another guide than its URL now. An address built from a provider's lines comes
    from whichever line was idle at the refresh, each with its own server: changed only when it is none of them."""
    urls = [url]
    if spec and not (spec.get("xmltv_url") or "").strip():
        urls += [xmltv.provider_xmltv_url(dict(spec, lines=[line])) for line in spec.get("lines") or []
                 if isinstance(line, dict) and line.get("enabled", True) is not False]
    return all(index.built_from("xmltv-" + pid, u, spec) is False for u in urls)


def summary(config, now=None):
    """The guide of each listed channel (a channel in several lineups counts once, by its best source), the sources
    that carry them and what the other players get. See the Guide tab."""
    now = time.time() if now is None else now
    configured = bool(dvrguide._url(config))
    needs, _ = xmltv.build_plan(config)
    wanted = _wanted_by_channel(needs)
    best, sent = {}, set()
    for lineup in config.get("lineups") or []:
        for ch, _position, _name in output._entries(config, lineup.get("id")):
            key = str(ch.get("id"))
            best.setdefault(key, ch)
            if output.sends_station(lineup, ch):
                sent.add(key)
    known = _sources(config, needs)
    usable = {pid for pid, (_name, _kind, off, url, _spec) in known.items() if not off and url}
    fc_on = any(kind == "fastchannels" and not off for _name, kind, off, _url, _spec in known.values())
    carries = _carrier(usable, now)
    counts = {"own": {}, "missing": {}, "station": {}, "fastchannels": 0, "events": 0, "none": 0, "no_guide": 0}
    used = {}       # source -> the XMLTV ids its listed channels use, for its days ahead
    for key, ch in best.items():
        try:
            kind, own, station = _kinds(config, wanted, ch, carries)
            for pid, xid in wanted.get(int(ch["id"]), ()):
                used.setdefault(pid, set()).add(xid)
        except (TypeError, ValueError):
            kind, own, station = "none", {}, set()       # a channel id that is no number is in no plan
        for pid, carried in own.items():    # a row for every source named, even one that cannot give the guide
            counts["own"][pid] = counts["own"].get(pid, 0) + 1
            if not carried and pid in usable:     # its feed lacks the channel's id (or has no programs left for it)
                counts["missing"][pid] = counts["missing"].get(pid, 0) + 1
        for pid in station:     # and for a FastChannels source used only by station
            counts["station"][pid] = counts["station"].get(pid, 0) + 1
        if kind != "own":
            counts[kind] += 1
        if kind == "none" and not (configured and key in sent):
            counts["no_guide"] += 1
    status = index.status()
    rows = []
    for pid in list(counts["own"]) + [p for p in counts["station"] if p not in counts["own"]]:
        n = counts["own"].get(pid, 0)
        name, kind, off, url, spec = known.get(pid, (pid, "provider", False, "", None))
        if kind == "fastchannels" and not fc_on:
            continue
        info = status.get("xmltv-" + pid) or {}
        horizon = index.horizon("xmltv-" + pid, used.get(pid, ()))     # one far-off program elsewhere says nothing
        ahead = round((horizon - now) / 86400, 1) if horizon is not None and horizon > now else None
        error = ("unknown source" if pid not in known else "switched off" if off else "no XMLTV URL" if not url
                 else info.get("error", ""))
        rows.append({
            "id": pid, "name": name, "kind": kind, "channels": n, "missing": counts["missing"].get(pid, 0),
            "by_station": counts["station"].get(pid, 0), "programs": info.get("programs", 0),
            "read_at": info.get("read_at"), "days_ahead": ahead, "error": error,
            # Read, but nothing left for the channels that use it: their programs have all ended.
            "ended": bool(pid in usable and info.get("read_at") and not error and ahead is None),
            # Its URL changed since its index was built: the counts are the old feed's until the next refresh.
            "changed": pid in usable and _changed(pid, url, spec),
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
                    for lu in config.get("lineups") or [] if lu.get("enabled", True) is not False],
        "lineups_off": sum(lu.get("enabled", True) is False for lu in config.get("lineups") or [])}


def _plain_guide(pid):
    from app.providers import fastchannels
    return fastchannels.load_state(pid)["plain_guide"]
