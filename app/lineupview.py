"""The Channels page's view: what each lineup sends to Channels DVR (the playlist's own function), beside what
Channels DVR says it has. Read-only: nothing here changes config or Channels DVR."""

import logging
import re
import time

from app import channels_dvr
from app.guide import output
from app.guide.dvrguide import _station, _text
from app.guide.events import stream_in_event_group
from app.providers import tuners

log = logging.getLogger(__name__)

SOURCE_LIMIT = 750   # Channels DVR loads the first 750 entries of each custom source.
_numbering_failed = set()   # lineups whose numbering is failing, each logged once until it numbers again


def _log_numbering_failure(lid, what):
    if lid in _numbering_failed:
        return
    _numbering_failed.add(lid)
    log.exception("could not %s lineup %s for the lineup view", what, lid)


def build(cfg, catalogs, devices, numbered_cfg=None):
    """cfg: the config. catalogs: {provider id: catalog}. devices: GET /devices of Channels DVR, None when it was
    not read. numbered_cfg(cfg, lineup) returns cfg with provider numbers, for lineups sorted by them; provider
    numbers do not depend on the lineup, so it is called once per build, for the first such lineup."""
    found = {str(d.get("DeviceID")): d for d in devices or []}
    pnum_cfg, pnum_done = cfg, False
    lineups, rows, extra = [], [], []
    sent = set()                    # channel ids with a row
    omitted = {}                    # channel id -> lineups whose numbered or fallback listing omitted this member
    coax_on = set()                 # DeviceIDs of the switched-on lineups
    owners = {}                     # DeviceID -> lineup id, both parts: an extra source still belongs to its lineup
    for lineup in cfg.get("lineups") or []:
        # First lineup wins a shared DeviceID (strip-equal ids): the earlier lineup owns the
        # shared part, as part_source_clash decides on the write side.
        owners.setdefault(channels_dvr.device_id(lineup["id"]), lineup["id"])
    by_cid = {ch["id"]: ch for ch in cfg.get("channels") or []}
    coax_ids = {output.tvg_id(ch) for ch in by_cid.values()}
    for lineup in cfg.get("lineups") or []:
        # HLS owners second, never overwriting: an id like "news-hls" makes its TS source the same
        # DeviceID as "news"'s HLS part, and the TS owner is the lineup that created that source.
        # Only a lineup that serves or served an HLS part claims its DeviceID: a TS-only lineup
        # never registered M3U-coax<id>hls, so an unrelated source with that id stays unclaimed.
        # Evidence it served one: a current HLS part, or a source on the DVR whose
        # channels are all coax-registered (a current channel id, or the coax-<id> form a deleted
        # channel's entry still carries), even after the flag was turned off or channels left.
        # The direct_hls flag alone is not evidence: a TS-only lineup with it on never created one.
        hls_device = found.get(channels_dvr.device_id(lineup["id"], "hls"))
        if "hls" in channels_dvr._parts(cfg, lineup["id"]) \
                or (lineup.get("dvr") or {}).get("hls_key") == channels_dvr.device_id(lineup["id"], "hls") \
                or (hls_device is not None and hls_device.get("Channels")
                    and all(str(c.get("ID") or "") in coax_ids
                            or re.fullmatch(r"coax-\d+", str(c.get("ID") or ""))
                            for c in hls_device.get("Channels") or [])):
            # The coax-<id> form also covers a deleted channel's entry (coax-9 after channel 9
            # went), which no current channel id matches: the DeviceID naming the lineup plus
            # entries in coax's own id form is the claim. A user source that merely carries
            # coax- channel names is not claimed on that evidence alone.
            owners.setdefault(channels_dvr.device_id(lineup["id"], "hls"), lineup["id"])
    shared = {}                     # DeviceID -> {lid, theirs, ids}: lineups can share one source (a split
    # lineup's HLS part and a lineup named like it, e.g. "news" split and "news-hls"), so a part's extras
    # are the source's channels no claiming lineup sends, attributed once to the first claimer.
    for lineup in cfg.get("lineups") or []:
        if lineup.get("enabled", True) is False:
            continue
        lid = lineup["id"]
        # A split lineup (guide.output.lineup_split) serves two DVR sources: its HLS channels and the rest.
        parts = channels_dvr._parts(cfg, lid)
        # A part the syncer refuses to write (its key is another lineup's source) is never compared
        # against that other lineup's channels: treat it as not in the DVR.
        refused = {part for part in parts if channels_dvr.part_source_clash(cfg, lineup, part)}
        source = {part: (None if part in refused else found.get(channels_dvr.device_id(lid, part)))
                  for part in parts}
        coax_on.update(channels_dvr.device_id(lid, part) for part in parts if part not in refused)
        theirs = {part: {str(c.get("ID")): c for c in (device or {}).get("Channels") or []}
                  for part, device in source.items()}
        dvr_opts = lineup.get("dvr") or {}
        renumbers = dvr_opts.get("numbering") == "ignore"    # Channels DVR numbers this source itself
        note = ""
        if renumbers:
            note = "DVR numbers"   # the row shows the number Channels DVR assigns, read-only (it wins
        elif lineup.get("number_lineup"):   # over a start number the DVR ignores for this source); the
            pass   # TV name is resolved below, once numbering is known to have entries to number
        elif isinstance(lineup.get("start_number"), int) and not isinstance(lineup.get("start_number"), bool):
            note = "start number"
        # added is False when Channels DVR was read and lacks any of the lineup's sources (a split lineup has two);
        # an unread DVR leaves it True only for a lineup with a writable part — an all-refused lineup
        # is never vacuously added, read or not.
        present = [p for p in parts if p not in refused]
        added = bool(present) and (devices is None or all(source[p] is not None for p in present))
        first = str(dvr_opts.get("start_number") or "")
        # The number Channels DVR assigns under "ignore": its start number plus the channel's place in its
        # own part source (as channels_dvr._numbers computes it). The HLS part starts after all TS entries.
        dvr_start = (int(first) if first.isdigit() else 0) if renumbers else None
        places = {part: 0 for part in parts}
        stations_used = []
        numbering_failed = False
        unlisted = {str(cid) for cid in lineup.get("channels") or []}
        ncfg = cfg
        try:
            if numbered_cfg and lineup.get("sort") == "provider":
                if not pnum_done:
                    pnum_cfg, pnum_done = numbered_cfg(cfg, lineup), True
                ncfg = pnum_cfg
            else:
                ncfg = cfg
            numbered = output.numbered(ncfg, lid, stations_used)
            _numbering_failed.discard(lid)
        except Exception:  # noqa: BLE001 - one lineup that will not number must not fail the whole view
            numbering_failed = True
            _log_numbering_failure(lid, "number")
            # The fallback rows carry own numbers, so no positional note may stand (a start number
            # or TV stations read before the failure would mislabel them read-only) -- except
            # "DVR numbers": those rows still take the DVR-assigned numbers below, as shown.
            if not renumbers:
                note = ""
            stations_used.clear()
            # Only what the playlist sends, in its order: output.listed_channels on the same
            # (possibly provider-numbered) config numbering used (its filters and source-only
            # skip are output._entries', so they cannot drift), and the live game rows
            # output.numbered appends. Inventing rows for channels it never sends would badge
            # them "missing" against every Sync, and dropping its game rows would report them
            # as stale extras. Unlistable: no rows.
            try:
                numbered = [(ch, str(ch.get("number") or ""), ch.get("name") or "")
                            for ch in output.listed_channels(ncfg, lid)]
            except Exception:  # noqa: BLE001
                _log_numbering_failure(lid, "list")
                numbered = []
                unlisted.clear()   # Neither path established membership, so infer no TV exclusions.
            try:
                numbered += output.games(ncfg, lineup)
            except Exception:  # noqa: BLE001 - the listed rows above still stand without games
                _log_numbering_failure(lid, "list game channels of")
        # The read-only note names who numbers the lineup. A TV lineup's name only when numbering
        # actually used its stations (stations_used is that very read, so note and numbers cannot
        # disagree): without stations output._real_numbers sends each channel's own number, made
        # unique, which the page must show (and let the user edit) as coax numbers, not as the TV
        # lineup's. A TV lineup takes precedence over a start number either way (output.numbered
        # checks it first), so an unreadable one gets no note, never the start number. An empty
        # lineup never reaches the read (stations_used stays empty), as output.numbered intends.
        if lineup.get("number_lineup") and not renumbers and stations_used and stations_used[0]:
            note = str(lineup.get("number_lineup_name") or "").strip() or str(lineup["number_lineup"])
        missing_parts = [p for p in present if source[p] is None]
        numbered = output.dvr_rows(ncfg, numbered)
        row_parts = [_part_of(cfg, lineup, ch) if len(parts) > 1 else parts[0] for ch, _, _ in numbered]
        sizes = {part: row_parts.count(part) for part in parts}
        over_limit = sum(max(0, size - SOURCE_LIMIT) for size in sizes.values())
        lineups.append({"id": lid, "name": lineup.get("name") or "", "number_note": note, "added": added,
                        **({"over_limit": over_limit, "source_limit": SOURCE_LIMIT}
                           if over_limit and added and devices is not None and not numbering_failed else {}),
                        **({"refused": True} if refused else {}),
                        **({"numbering_failed": True} if numbering_failed else {}),
                        **({"missing": missing_parts} if missing_parts else {})})
        ids = {part: set() for part in parts}
        for (ch, number, name), part in zip(numbered, row_parts):
            coax_id = output.tvg_id(ch)
            # The source this channel is in, as output.m3u divides a split lineup; every part otherwise.
            if renumbers:
                number = str(dvr_start + places[part] + (sizes["ts"] if part == "hls" else 0))
            places[part] += 1
            ids[part].add(coax_id)
            game = output.is_game(ch)
            if not game:
                sent.add(str(ch["id"]))
                unlisted.discard(str(ch["id"]))
            station = output.sends_station(lineup, ch)
            mine = _station(station)    # "" for one that is no number: Channels DVR would never show it
            diff = []
            # A lineup Channels DVR does not have (a part source missing too) shows no per-row badges:
            # the header says it is not added, and badges nobody counts or can Sync would only confuse.
            # A numbering-failed lineup's fallback rows likewise carry no diffs: coax did not
            # determine what it would send, so nothing here certifies a match (its lineup entry
            # says numbering_failed and the header excludes it from "Everything matches").
            if added and source[part] is not None and not numbering_failed:
                their = theirs[part].get(coax_id)
                if their is None:
                    if places[part] <= SOURCE_LIMIT:
                        diff = ["missing"]
                else:
                    if number and not renumbers and _same(str(their.get("GuideNumber") or "")) != _same(number):
                        diff.append("number")
                    if _text(their.get("GuideName")) != output._title(name):
                        diff.append("name")
                    # Without a station from coax, one in Channels DVR is its own mapping, which a sync keeps.
                    if mine and _station(their.get("Station")) != mine:
                        diff.append("station")
            rows.append({"key": "%s:%s" % (lid, coax_id), "lineup": lid, "channel": None if game else ch["id"],
                         "game": game, "number": number, "name": name, "station": station, "diff": diff})
        for cid in unlisted:
            omitted.setdefault(cid, []).append(lid)
        for part in parts:
            if part in refused:
                continue   # a refused part claims nothing: the owning lineup attributes the source's extras
            claim = shared.setdefault(channels_dvr.device_id(lid, part),
                                      {"lid": lid, "theirs": theirs[part], "ids": set()})
            claim["ids"] |= ids[part]
    for claim in shared.values():
        extra += [_entry(claim["lid"], c) for cid, c in claim["theirs"].items() if cid not in claim["ids"]]

    others = []
    for did, device in found.items():
        channels = device.get("Channels") or []
        # Only a DeviceID coax itself produces for a lineup in the config is coax's: the "M3U-coax" prefix
        # alone would claim a user's own source whose key starts with "coax" (such as "coaxbackup").
        # A deleted lineup's source therefore reads as another tuner, never as a difference to sync.
        if did not in owners:
            source = _text(device.get("FriendlyName")) or did
            others += [{"source": source, "number": str(c.get("GuideNumber") or ""), "name": _text(c.get("GuideName")),
                        "station": _station(c.get("Station"))} for c in channels]
        elif did not in coax_on:    # a lineup switched off (or no longer serving this part): what DVR still has
            owner = owners[did]
            part = "hls" if did == channels_dvr.device_id(owner, "hls") else "ts"
            # A part the lineup no longer serves (it stopped splitting): Sync reloads only the parts
            # it serves now, so it can never clear these; the page reports them apart from Sync.
            retired = part if part not in channels_dvr._parts(cfg, owner) else None
            extra += [_entry(owner, c, retired) for c in channels]

    # TV carriage can differ by lineup. Keep not_sent global and check the group only once
    # for a member sent elsewhere, using the actual rows instead of matching stations again.
    not_sent = _not_sent(cfg, sent)
    tv_only = {}
    for ch in by_cid.values():
        cid = str(ch["id"])
        if cid in omitted and (not_sent.get(cid) == "tv_only" or (cid in sent and output.in_tv_only_group(cfg, ch))):
            for lid in omitted[cid]:
                tv_only.setdefault(lid, []).append(ch["id"])
    return {"checked": devices is not None, "checked_at": int(time.time()) if devices is not None else 0, "error": "",
            "lineups": lineups, "rows": rows, "extra": extra, "not_sent": not_sent, "others": others,
            "tv_only_by_lineup": tv_only,
            "matches": _matches(cfg, catalogs)}


def _part_of(cfg, lineup, ch):
    """The source a channel of a split lineup is in: "hls" or "ts", as output.m3u divides it."""
    return "hls" if output._channel_hls_served(cfg, lineup, ch) else "ts"


def _same(number):
    """A number as output._num compares it ("01" is "1"); text that is no number compares as it is."""
    try:
        return output._num(number)
    except ValueError:
        return number


def _entry(lineup_id, their, retired=None):
    entry = {"lineup": lineup_id, "id": str(their.get("ID") or ""), "number": str(their.get("GuideNumber") or ""),
             "name": _text(their.get("GuideName"))}
    if retired:
        entry["retired"] = retired   # the part ("hls"/"ts") the lineup no longer serves
    return entry


def _not_sent(cfg, sent):
    """{channel id: why no lineup sends it}, the first reason that applies."""
    off = output.off_providers(cfg)
    from app import pvr
    states = {}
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
        elif tuners.all_off(cfg, refs, off):
            out[cid] = "providers_off"
        elif not held_by:
            out[cid] = "no_lineup"
        elif all(l.get("enabled", True) is False for l in held_by):
            out[cid] = "lineups_off"
        elif pvr.drm_only(cfg, ch, states):
            out[cid] = "drm_only"
        elif output.in_tv_only_group(cfg, ch):
            out[cid] = "tv_only"
    return out


def _matches(cfg, catalogs):
    """{channel id: {provider id: [streams with its station]}, only providers the channel has no stream from."""
    off = output.off_providers(cfg)
    stations = {}       # provider id: {station id: [streams, in catalog order]}
    for provider in cfg.get("providers") or []:
        pid = str(provider.get("id"))
        if pid in off:
            continue
        picked = set(provider.get("groups") or [])
        for s in (catalogs.get(provider.get("id")) or {}).get("streams") or []:
            # Never a stream that cannot play (FastChannels says so) nor one in an event group: the TV-lineup
            # matcher leaves both out (server.py), and offering one here would save an unusable first stream.
            if s.get("fc_state") or stream_in_event_group(provider, s):
                continue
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
