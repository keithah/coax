"""Channels DVR integration: add a lineup as a custom M3U source and keep it in sync.

Adapted from ah4c's m3uintegration.go (github.com/sullrich/ah4c; MIT-style license,
Copyright 2023 Fancy Bits, LLC): PUT /providers/m3u/sources/<key>, then POST .../refresh.

add_or_update() creates or updates the DVR source for one lineup, reloads its channels and starts a guide
download. Syncer watches config changes and, a few seconds after the last one, refreshes the DVR source of every
lineup that was added this way (plus a guide download when channels or guide ids changed).

DVR endpoints used (all JSON, values are strings):
  PUT  /providers/m3u/sources/{key}            create or update a source
  GET  /providers/m3u/sources/{key}            read a source
  POST /providers/m3u/sources/{key}/refresh    reload the source's channel list
  GET  /dvr/lineups                            {"M3U-<key>": "<lineup id>", ...}
  GET  /devices                                every source and its channels (devices: the Channels page's check)
  PUT  /dvr/lineups/{lineup id}                download guide data for that lineup
  PUT  /dvr/guide?force=true                   refresh every guide source (after a renumber, see force_guide)
  GET  /devices/M3U-{key}/channels             the channels the DVR has for a source (a new game channel, see has_channels)
  GET  /devices/M3U-{key}/guide                its guide (whether a new game channel got its programs, see without_programs)

After each pass the Syncer also brings the Channel collections in line (app/dvr_collections.py).
"""

import copy
import json
import logging
import os
import re
import threading
import time
from urllib.parse import quote

import requests

log = logging.getLogger("coax.dvr")

USER_AGENT = "coax"
TIMEOUT = 10
REFRESH_TIMEOUT = 30
LOOKUP_TRIES = 5          # how often to look for the DVR lineup id of a fresh source
LOOKUP_DELAY = 2.0        # seconds between lookups (tests set 0)
# The tuner count every coax source gives Channels DVR. coax holds each provider to its own line limits itself and
# plays a stream limit message when a tune finds every line taken (server.STREAM_LIMIT_CLIP).
TUNERS = "6"
TICK_SECONDS = 300        # the syncer looks again this often with no config change (game channels come and go, a dated stream name ages out)
GAME_CHECK_DELAY = 60     # a new game channel's programs are looked for in Channels DVR this long after its download
GUIDE_STATE_FILE = "dvr_guide.json"   # owed whole-guide refreshes, freed numbers, refused parts and their held numbers, kept across restarts

# DVR guide options and how they map to lineup["guide"] in the config.
GUIDE_OPTIONS = ("gracenote", "xmltv", "gracenote_xmltv")
GUIDE_TO_LINEUP = {"gracenote": "gracenote", "xmltv": "xmltv", "gracenote_xmltv": "both"}
LINEUP_TO_GUIDE = {"gracenote": "gracenote", "xmltv": "xmltv", "both": "gracenote_xmltv",
                   "per-channel": "gracenote_xmltv"}
NUMBERING_VALUES = ("", "ignore")
LOGO_VALUES = ("", "guide")


class DvrError(Exception):
    """A Channels DVR problem with a message meant for the user. status 400 = coax setup, 502 = DVR side."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.message = message
        self.status = status


# ---------------------------------------------------------------- small helpers

def source_key(lineup_id, part="ts"):
    """DVR source key for a lineup, or for one part of a split lineup: 'coax' plus the lineup id with
    only letters and digits, plus 'hls' for the HLS part of a split lineup (guide.output.lineup_split)."""
    return "coax" + re.sub(r"[^A-Za-z0-9]", "", str(lineup_id)) + ("hls" if part == "hls" else "")


def device_id(lineup_id, part="ts"):
    return "M3U-" + source_key(lineup_id, part)


def _parts(cfg, lineup_id):
    """The DVR sources a lineup serves as: ["ts"] normally, ["ts", "hls"] for a split lineup
    (guide.output.lineup_split), ["ts"] carrying the legacy all-HLS registration when every channel
    qualifies (guide.output.lineup_direct_hls)."""
    try:
        from app.guide import output
        if output.lineup_split(cfg, lineup_id):
            return ["ts", "hls"]
    except Exception:  # noqa: BLE001 - a failed check keeps the single source
        log.exception("could not tell whether lineup %s splits", lineup_id)
    return ["ts"]


HDHR_PROVIDER_ID = "dvr-hdhr"   # the managed provider id for Channels DVR's own HDHomeRun tuners


def _clash_candidates(cfg, lineup):
    """Other lineups whose source keys could ever meet this one's: source keys strip every
    non-alphanumeric from the id and a split part appends "hls", so only strip-equal ids or an
    id + the "hls" suffix can collide. Checking just those keeps _parts (catalog reads) rare."""
    mine = re.sub(r"[^A-Za-z0-9]", "", str(lineup["id"]))
    for other in cfg.get("lineups") or []:
        if other["id"] == lineup["id"]:
            continue
        theirs = re.sub(r"[^A-Za-z0-9]", "", str(other["id"]))
        if theirs == mine or theirs == mine + "hls" or mine == theirs + "hls":
            yield other


def source_clashes(cfg, lineup):
    """All (source key, other lineup id) collisions for this lineup: "news-hls" beside split
    "news" would PUT two playlists to one DVR source (last write wins). The lineup must already
    be in cfg["lineups"]. Point-in-time: split status follows catalogs and channels, so callers
    recheck at each write."""
    candidates = list(_clash_candidates(cfg, lineup))
    if not candidates:
        return set()   # no id relation can collide: skip this lineup's own _parts (a catalog read)
    mine = {source_key(lineup["id"], part) for part in _parts(cfg, lineup["id"])}
    out = set()
    for other in candidates:
        for part in _parts(cfg, other["id"]):
            key = source_key(other["id"], part)
            if key in mine:
                out.add((key, other["id"]))
    return out


def source_clash(cfg, lineup):
    """The first source_clashes entry (sorted), or None."""
    clashes = source_clashes(cfg, lineup)
    return sorted(clashes)[0] if clashes else None


def part_source_clash(cfg, lineup, part):
    """(key, other id) when writing this part's source would overwrite another lineup's part.
    This lineup's TS part owns the key against another lineup's HLS part (the HLS writer is
    refused on its side). Strip-equal ids share one key per part: the earlier lineup in the
    config owns each part (TS and HLS alike), later ones are refused — never both sides."""
    key = source_key(lineup["id"], part)
    for other in _clash_candidates(cfg, lineup):
        for opart in _parts(cfg, other["id"]):
            if source_key(other["id"], opart) != key:
                continue
            if part == "ts" and opart == "hls":
                continue
            if part == opart:
                ids = [l["id"] for l in cfg.get("lineups") or []]
                if ids.index(other["id"]) > ids.index(lineup["id"]):
                    continue   # this lineup is earlier for the shared key: it keeps the part
            return key, other["id"]
    return None


def sync_hdhr_provider(store, cfg):
    """Sweep DVR /devices for HDHomeRun tuners and keep one managed provider pointing at Channels DVR,
    so DVR-held tuners are sports sources and backups without coax owning the tuner. Creates the
    provider once (channels_dvr.hdhr_made: a deleted one stays deleted), follows the DVR URL afterwards; never
    deletes and never fights a user edit (a different type on the fixed id). Read-only against DVR; any DVR problem is a no-op, never a sync
    failure. The config write wakes one more debounced pass, which finds nothing to change."""
    from app.providers import dvrhdhr
    url = ((cfg.get("channels_dvr") or {}).get("url") or "").strip().rstrip("/")
    if not url or (cfg.get("channels_dvr") or {}).get("enabled", True) is False:
        return
    try:
        devices = _call(cfg, "GET", "/devices", timeout=15)
    except Exception:  # noqa: BLE001 - the sweep is an enhancement; the source sync proceeds regardless
        log.debug("DVR HDHR sweep: /devices not read", exc_info=True)
        return
    if not any(dvrhdhr.is_hdhr_device(d) for d in (devices if isinstance(devices, list) else [])):
        return
    existing = next((p for p in cfg.get("providers") or [] if p.get("id") == HDHR_PROVIDER_ID), None)
    made = (cfg.get("channels_dvr") or {}).get("hdhr_made")
    if existing is None and made:
        return   # made once and deleted by the user: never again
    if existing is not None:
        if existing.get("type") != "dvrhdhr":
            return   # the user put something else on the fixed id; never overwrite it
        if not made:   # one from before the mark was kept
            store.update(lambda c: c.setdefault("channels_dvr", {}).update(hdhr_made=True))
        if (existing.get("server") or "").strip().rstrip("/") != url:
            def follow(c):
                p = next((x for x in c.get("providers") or [] if x.get("id") == HDHR_PROVIDER_ID), None)
                if p is not None and p.get("type") == "dvrhdhr":
                    p["server"] = url
            store.update(follow)
        return

    def create(c):
        from app import config as configmod
        p = configmod.default_provider()
        p.update({"id": HDHR_PROVIDER_ID, "name": "Channels DVR tuners", "type": "dvrhdhr",
                  "server": url, "format": "ts", "max_streams": 0, "xmltv_url": "",
                  "groups": [dvrhdhr.GROUP], "enabled": True,
                  "lines": [dict(configmod.default_line(), id="l1", name="Default", max_streams=0)]})
        c.setdefault("providers", []).append(p)
        c.setdefault("channels_dvr", {})["hdhr_made"] = True
    store.update(create)
    log.info("Channels DVR HDHomeRun tuners added as provider %s", HDHR_PROVIDER_ID)


def _find_lineup(cfg, lineup_id):
    for lineup in cfg.get("lineups") or []:
        if lineup.get("id") == lineup_id:
            return lineup
    raise DvrError("unknown lineup %s" % lineup_id, 404)


def dvr_url(cfg):
    url = ((cfg.get("channels_dvr") or {}).get("url") or "").strip().rstrip("/")
    if not url:
        raise DvrError("set the Channels DVR URL in Settings first", 400)
    return url


def is_on(cfg):
    """Channels DVR is an output: its URL is set and its switch (Settings, Outputs) is not off."""
    d = cfg.get("channels_dvr") or {}
    return d.get("enabled", True) is not False and bool((d.get("url") or "").strip())


def require_on(cfg):
    url = dvr_url(cfg)
    if not is_on(cfg):
        raise DvrError("Channels DVR is switched off in Settings, Outputs", 400)
    return url


def base_url(cfg):
    url = ((cfg.get("server") or {}).get("base_url") or "").strip().rstrip("/")
    if not url:
        raise DvrError("set the coax base URL in Settings first (the DVR needs it to reach coax)", 400)
    return url


def output_urls(cfg, lineup_id, part="ts"):
    base = base_url(cfg)
    m3u = base + "/output/m3u/%s%s.m3u" % (lineup_id, "-hls" if part == "hls" else "")
    return m3u, base + "/output/xmltv/%s.xml" % lineup_id


def defaults(cfg, lineup_id):
    """Prefilled options for the Add to Channels DVR dialog (stored choices win)."""
    lineup = _find_lineup(cfg, lineup_id)
    stored = lineup.get("dvr") or {}
    return {
        "guide": LINEUP_TO_GUIDE.get(lineup.get("guide"), "gracenote_xmltv"),
        "limit": TUNERS,
        "numbering": stored.get("numbering", ""),
        "start_number": stored.get("start_number", ""),
        "logos": stored.get("logos", "guide"),
        "name": stored.get("name") or "coax " + (lineup.get("name") or lineup_id),
    }


def clean_opts(cfg, lineup_id, opts):
    """Validate dialog options and fill defaults. Raises DvrError(400)."""
    opts = dict(opts or {})
    out = defaults(cfg, lineup_id)
    for key in out:
        if key != "limit" and opts.get(key) is not None:
            out[key] = str(opts[key]).strip()
    if out["guide"] not in GUIDE_OPTIONS:
        raise DvrError("guide must be one of " + ", ".join(GUIDE_OPTIONS), 400)
    if out["numbering"] not in NUMBERING_VALUES:
        raise DvrError("numbering must be empty or 'ignore'", 400)
    if out["numbering"] == "ignore":
        if not (out["start_number"].isascii() and out["start_number"].isdecimal()
                and len(out["start_number"]) <= 9):
            raise DvrError("start number must be a whole number", 400)
    else:
        out["start_number"] = ""
    if out["logos"] not in LOGO_VALUES:
        raise DvrError("logos must be empty or 'guide'", 400)
    if not out["name"]:
        out["name"] = "coax " + (_find_lineup(cfg, lineup_id).get("name") or lineup_id)
    return out


def source_payload(cfg, lineup_id, opts, part="ts"):
    """JSON body for PUT /providers/m3u/sources/{key} for one part of a lineup."""
    m3u_url, xml_url = output_urls(cfg, lineup_id, part)
    guide = opts["guide"]
    # The HLS part of a split lineup, and a legacy all-HLS lineup (guide.output.lineup_direct_hls),
    # register as HLS sources: their entries are coax's own master playlists over the engine loop's
    # segment store, so the loop's reserve/lead/failover stay in coax while the bridge's multi-audio
    # tracks and WebVTT subtitle renditions reach clients. The MPEG-TS part keeps MPEG-TS, as before.
    from app.guide import output as _output
    source_type = "HLS" if part == "hls" or _output.lineup_direct_hls(cfg, lineup_id) else "MPEG-TS"
    name = opts["name"] + " (HLS)" if part == "hls" else opts["name"]
    start_number = opts["start_number"]
    if part == "hls" and opts.get("numbering") == "ignore":
        # One number space over both sources: DVR counts per source from its start, so the
        # HLS part must begin after the TS part's entries or both parts' first channels
        # land on the same number (guide programmes file on the wrong channel).
        try:
            _ts_count = len(re.findall(r"^#EXTINF:", _output.m3u(cfg, lineup_id, "ts"), re.M))
            start_number = str(int(str(start_number or "0")) + _ts_count)
        except Exception:  # noqa: BLE001 - numbering offset is best-effort; the snapshot mirrors the same rule
            pass
    return {
        "name": name, "type": source_type, "source": "URL", "url": m3u_url, "text": "",
        "refresh": "24", "limit": opts["limit"], "satip": "",
        "numbering": opts["numbering"], "start_number": start_number, "logos": opts["logos"],
        "xmltv_url": "" if guide == "gracenote" else xml_url, "xmltv_refresh": "",
        "guide_preference": "xmltv" if guide == "xmltv" else "gracenote",
    }


# ---------------------------------------------------------------- DVR HTTP calls

def _call(cfg, method, path, body=None, timeout=TIMEOUT, missing_ok=False):
    """One DVR request. Returns parsed JSON (or text), None for a 404 when missing_ok. Raises DvrError."""
    url = dvr_url(cfg) + path
    try:
        resp = requests.request(method, url, json=body, timeout=timeout, headers={"User-Agent": USER_AGENT})
    except requests.RequestException as exc:
        err = DvrError("could not reach Channels DVR at %s: %s" % (dvr_url(cfg), exc))
        err.unanswered = True       # the request may have been carried out all the same
        raise err
    if resp.status_code == 404 and missing_ok:
        return None
    if not 200 <= resp.status_code < 300:
        detail = (resp.text or "").strip()[:300] or resp.reason
        raise DvrError("Channels DVR answered %s for %s %s: %s" % (resp.status_code, method, path, detail))
    try:
        return resp.json()
    except ValueError:
        return resp.text


def devices(cfg):
    """Every source Channels DVR has, with its channels (GET /devices). Raises DvrError."""
    answer = _call(cfg, "GET", "/devices")
    if answer is None:      # Channels DVR sends null for an empty list
        return []
    if not isinstance(answer, list):
        raise DvrError("Channels DVR did not answer /devices with a list")
    out = []
    for d in answer:
        if not isinstance(d, dict) or not str(d.get("DeviceID") or "").strip():
            # Without a DeviceID the view would index the source under "None" and could report an
            # installed lineup as not added; an identified source may still have no channels.
            raise DvrError("Channels DVR did not answer /devices with device records")
        channels = d.get("Channels")
        if channels is None:
            channels = []
        # An HDHomeRun tuner's channels carry no ID: their GuideNumber is their identity, so either counts.
        if not isinstance(channels, list) or not all(isinstance(c, dict) for c in channels) \
                or not all(str(c.get("ID") or c.get("GuideNumber") or "").strip() for c in channels):
            # A source whose channels could not be read must not look like a source with none:
            # every expected channel would read as missing and offer a Sync that fixes nothing.
            raise DvrError("Channels DVR did not answer /devices with channel lists")
        out.append(dict(d, Channels=channels))
    return out


def refresh_source(cfg, lineup_id, part="ts"):
    _call(cfg, "POST", "/providers/m3u/sources/%s/refresh" % source_key(lineup_id, part), timeout=REFRESH_TIMEOUT)


def lookup_lineup(cfg, lineup_id, tries=None, part="ts"):
    """DVR lineup id for this source (for example 'X-M3U'), or '' when the DVR has not made one yet."""
    tries = LOOKUP_TRIES if tries is None else tries
    for attempt in range(max(1, tries)):
        data = _call(cfg, "GET", "/dvr/lineups")
        if isinstance(data, dict) and data.get(device_id(lineup_id, part)):
            return str(data[device_id(lineup_id, part)])
        if attempt < tries - 1:
            time.sleep(LOOKUP_DELAY)
    return ""


STATIONS_LINEUP = "X-M3U"     # the DVR's lineup for Gracenote stations named in M3U sources


def download_guide(cfg, lineup_id, tries=None, stations=True, part="ts"):
    """Ask the DVR to fetch guide data for this source. Returns the DVR lineup id or '' when not found yet."""
    dvr_lineup = lookup_lineup(cfg, lineup_id, tries, part)
    if dvr_lineup:
        _call(cfg, "PUT", "/dvr/lineups/%s" % dvr_lineup, timeout=REFRESH_TIMEOUT)
        # A source with stations and XMLTV is listed under its XMLTV lineup, but the DVR keeps the stations' programs
        # in X-M3U. Without this a changed station kept the old station's programs until the DVR's own daily fetch.
        # Not for a change of game channels only (stations=False). A failure fails the sync, so it is tried again.
        guide_mode = (_find_lineup(cfg, lineup_id) or {}).get("guide")
        if stations and dvr_lineup != STATIONS_LINEUP and \
                (guide_mode in ("both", "per-channel", None) or str(dvr_lineup).startswith("XMLTV-")):
            _call(cfg, "PUT", "/dvr/lineups/%s" % STATIONS_LINEUP, timeout=REFRESH_TIMEOUT, missing_ok=True)
    return dvr_lineup


def has_channels(cfg, lineup_id, ids, tries=None, part="ts"):
    """Whether the DVR lists these channel ids (the M3U's channel-id) in the lineup's source, asked up to tries times.
    The reload request can answer before the DVR has taken the new playlist in, and a guide download started then
    files no programs for a channel the DVR does not know yet."""
    tries = LOOKUP_TRIES if tries is None else tries
    for attempt in range(max(1, tries)):
        rows = _call(cfg, "GET", "/devices/%s/channels" % device_id(lineup_id, part))
        if set(ids) <= {str(r.get("ID")) for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict)}:
            return True
        if attempt < tries - 1:
            time.sleep(LOOKUP_DELAY)
    return False


def without_programs(cfg, lineup_id, ids, now=None, part="ts"):
    """Which of these channel ids have no program in the DVR's guide for the coming hour (its own placeholders do
    not count)."""
    now = int(time.time() if now is None else now)
    rows = _call(cfg, "GET", "/devices/%s/guide?time=%d&duration=3600" % (device_id(lineup_id, part), now))
    have = {str((r.get("Channel") or {}).get("ChannelID")) for r in (rows if isinstance(rows, list) else [])
            if isinstance(r, dict) and any(isinstance(a, dict) and a.get("Source") != "placeholder"
                                           for a in r.get("Airings") or [])}
    return set(ids) - have


def _padding(cfg):
    """Channels DVR's default padding (GET /dvr "padding", seconds) as (start, end); 0 when it has none."""
    found = _call(cfg, "GET", "/dvr")
    pad = found.get("padding") if isinstance(found, dict) else None
    pad = pad if isinstance(pad, dict) else {}

    def secs(v):
        try:
            return max(0, int(float(v)))
        except (TypeError, ValueError):
            return 0
    return secs(pad.get("start")), secs(pad.get("end"))


def schedule(cfg, lineup_id, number, start, posted=None):
    """Record the program starting at start on game channel number (coax-game-<n>) of this lineup's source, as
    Channels DVR's own web UI records one airing: POST /dvr/jobs/new with {Name, Time, Duration, Channels, Airing},
    the airing as the guide gives it, Time and Duration widened by the DVR's default padding. A job the DVR already
    has for that airing (same start, same channel) is kept, never made twice. Returns {"id", "made", "end"}, or None
    while the DVR's guide has no such program yet. Raises DvrError; one from a POST that got no answer carries
    posted=start, since the DVR may have made the job. posted: the start of such an earlier try: a job found for
    it is coax's own (made True), so Cancel and a moved game can delete it."""
    rows = _call(cfg, "GET", "/devices/%s/guide?time=%d&duration=%d" % (device_id(lineup_id), int(start) - 60, 7200))
    row = next((r for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict)
                and str((r.get("Channel") or {}).get("ChannelID")) == "coax-game-%d" % int(number)), None)
    airing = next((a for a in (row or {}).get("Airings") or [] if isinstance(a, dict)
                   and a.get("Time") == int(start) and a.get("Source") != "placeholder"), None)
    if airing is None:
        return None
    channel = str((row.get("Channel") or {}).get("Number") or airing.get("Channel") or number)  # the DVR's number
    end = int(airing["Time"]) + int(airing.get("Duration") or 0)
    for job in _call(cfg, "GET", "/dvr/jobs") or []:
        if isinstance(job, dict) and (job.get("Airing") or {}).get("Time") == airing["Time"] and channel in (
                [str(c) for c in job.get("Channels") or []] + [str(job.get("Channel") or "")]):
            return {"id": str(job.get("ID") or ""), "made": posted == airing["Time"], "end": end}
    before, after = _padding(cfg)
    airing = {k: v for k, v in airing.items() if k != "SearchScore"}
    try:
        job = _call(cfg, "POST", "/dvr/jobs/new", {
            "Name": airing.get("Title") or "", "Time": int(airing["Time"]) - before,
            "Duration": int(airing.get("Duration") or 0) + before + after, "Channels": [channel], "Airing": airing})
    except DvrError as exc:
        if getattr(exc, "unanswered", False):
            exc.posted = airing["Time"]
        raise
    if not isinstance(job, dict) or not job.get("ID"):
        raise DvrError("Channels DVR did not return the new recording: %s" % str(job)[:200])
    return {"id": str(job["ID"]), "made": True, "end": end + after}


def unschedule(cfg, job_id):
    """Delete a Channels DVR recording job (DELETE /dvr/jobs/<id>, the call of Channels DVR's own web UI, which also
    takes a 404 as done)."""
    try:
        _path = "/dvr/jobs/%s" % quote(str(job_id), safe="")
    except UnicodeError:
        raise DvrError("invalid recording job id %r" % (job_id,), 400) from None
    _call(cfg, "DELETE", _path, missing_ok=True)


def _game_ids(games):
    """The DVR channel ids of a snapshot's game channels, by (number, game's channel id)."""
    return {(g[0], g[1]): "coax-game-%d" % g[0] for g in games or ()}


def force_guide(cfg):
    """Ask the DVR to refresh every guide source. Channels DVR files programs under the channel number: after a
    renumber, a Gracenote channel stays empty (its programs show on whoever took its old number) until this call;
    the lineup's own guide download only heals XMLTV channels (measured on production, AGENTS.md)."""
    _call(cfg, "PUT", "/dvr/guide?force=true", timeout=REFRESH_TIMEOUT)


def _numbers(text, start):
    """{channel-id: the number the DVR gives it} from an M3U: its channel-number, or, when the DVR source ignores the
    M3U's numbers and counts from its own start number (start, an int), that number plus its place."""
    out = {}
    for place, line in enumerate(re.findall(r"^#EXTINF:.*$", text, re.M)):
        cid = re.search(r'\bchannel-id="([^"]*)"', line)
        num = re.search(r'\bchannel-number="([^"]*)"', line)
        if cid:
            out[cid.group(1)] = str(start + place) if start is not None else (num.group(1) if num else "")
    return out


def _owners(pairs):
    """{number: channel id} from (channel id, number) pairs, for the numbers exactly one channel has. An empty number,
    or one several channels share, belongs to nobody, so it never counts as taken over. A channel may hold several
    numbers (one per lineup)."""
    owners = {}
    for cid, num in pairs:
        owners.setdefault(num, set()).add(cid)
    return {num: next(iter(cids)) for num, cids in owners.items() if num != "" and len(cids) == 1}


def _renumbered(was, now, freed, others=None):
    """Whether a channel moved, or a number got another channel (the DVR keeps the old programs on the number).
    freed ({number: channel id}, kept by the caller until a full guide refresh) remembers numbers their channel
    left, so another channel taking one in a later pass counts too; it is brought up to date here. others: the
    (channel id, number) pairs the other lineups last had (DVR numbers are one space), for a number moving between
    lineups."""
    was_at = _owners(was.items())
    owner = {**freed, **_owners(others or ()), **was_at}
    moved = any(was.get(cid, num) != num or owner.get(num, cid) != cid for cid, num in now.items())
    taken = set(now.values())
    freed.update((num, cid) for num, cid in was_at.items() if num not in taken)
    for num in taken:
        freed.pop(num, None)
    return moved


def status(cfg, lineup_id, part="ts"):
    """{"in_dvr": bool, "source": dict | None, "error": str} for one part of a lineup. Never raises for DVR problems."""
    _find_lineup(cfg, lineup_id)
    try:
        data = _call(cfg, "GET", "/providers/m3u/sources/%s" % source_key(lineup_id, part), missing_ok=True)
    except DvrError as exc:
        return {"in_dvr": False, "source": None, "error": exc.message}
    if not isinstance(data, dict) or data.get("error") or not (data.get("url") or data.get("name")):
        return {"in_dvr": False, "source": None, "error": ""}
    return {"in_dvr": True, "source": data, "error": ""}


# ---------------------------------------------------------------- add or update

def add_or_update(store, lineup_id, opts):
    """Create or update the DVR source for a lineup, reload its channels and start a guide download.

    store is the ConfigStore (the lineup's guide choice and the 'dvr' block are saved into the config).
    Returns {"key", "name", "created", "refreshed", "guide_lineup", "guide_started", "url", "xmltv_url"}.
    Raises DvrError.
    """
    cfg = store.get()
    opts = clean_opts(cfg, lineup_id, opts)
    require_on(cfg)
    base_url(cfg)
    from app.guide import output
    output.prepare_tv_numbers(cfg, lineup_id)
    for part in _parts(cfg, lineup_id):
        clash = part_source_clash(cfg, _find_lineup(cfg, lineup_id), part)
        if clash:
            raise DvrError("lineup %s would share Channels DVR source %s with lineup %s; "
                           "delete one lineup and recreate it under another id" % (lineup_id, clash[0], clash[1]),
                           status=400)

    # Save the guide choice first so the playlist the DVR is about to read matches it.
    wanted_guide = GUIDE_TO_LINEUP[opts["guide"]]
    if _find_lineup(cfg, lineup_id).get("guide") != wanted_guide:
        def set_guide(c):
            _find_lineup(c, lineup_id)["guide"] = wanted_guide
        store.update(set_guide)
        cfg = store.get()

    key = source_key(lineup_id)
    existed = status(cfg, lineup_id)["in_dvr"]
    parts = _parts(cfg, lineup_id)
    payload = source_payload(cfg, lineup_id, opts)
    _call(cfg, "PUT", "/providers/m3u/sources/%s" % key, payload)
    log.info("%s Channels DVR source %s for lineup %s", "updated" if existed else "added", key, lineup_id)
    hls_payload = None
    if "hls" in parts:
        hls_payload = source_payload(cfg, lineup_id, opts, "hls")
        hls_key = source_key(lineup_id, "hls")
        hls_existed = status(cfg, lineup_id, "hls")["in_dvr"]
        _call(cfg, "PUT", "/providers/m3u/sources/%s" % hls_key, hls_payload)
        log.info("%s Channels DVR source %s for lineup %s (HLS part)", "updated" if hls_existed else "added",
                 hls_key, lineup_id)

    # Saved once the DVR has it, before the reload: if the reload fails, the next pass sees the new numbering.
    def save(c):
        lineup = _find_lineup(c, lineup_id)
        previous = lineup.get("dvr") or {}
        lineup["dvr"] = {"key": key, "name": opts["name"], "limit": opts["limit"], "numbering": opts["numbering"],
                         "start_number": opts["start_number"], "logos": opts["logos"],
                         "added_at": previous.get("added_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if hls_payload is not None:
            lineup["dvr"]["hls_key"] = device_id(lineup_id, "hls")   # recorded association for the view's retired-part claim
        elif previous.get("hls_key"):
            lineup["dvr"]["hls_key"] = previous["hls_key"]   # the HLS source stays in the DVR when split turns off
    store.update(save)
    refresh_source(cfg, lineup_id)
    if hls_payload is not None:
        refresh_source(cfg, lineup_id, "hls")
    dvr_lineup = ""
    try:
        dvr_lineup = download_guide(cfg, lineup_id)
    except DvrError as exc:
        # The source is saved in the DVR and the config, but the guide download failed (busy/
        # unreachable): surface it instead of marking the Add synced — the caller's baseline
        # stays behind, so the next pass retries source and guide. An empty lineup id (the DVR
        # has none yet) below stays non-fatal by design.
        log.warning("guide download for %s did not start: %s", key, exc.message)
        raise
    if hls_payload is not None:
        try:
            download_guide(cfg, lineup_id, part="hls")
        except DvrError as exc:
            log.warning("guide download for %s did not start: %s", source_key(lineup_id, "hls"), exc.message)
            raise
    if not dvr_lineup:
        log.info("Channels DVR has no guide lineup for %s yet; it will fetch the guide on its own", key)

    out = {"key": key, "name": opts["name"], "created": not existed, "refreshed": True,
           "guide_lineup": dvr_lineup, "guide_started": bool(dvr_lineup),
           "url": payload["url"], "xmltv_url": payload["xmltv_url"]}
    if hls_payload is not None:
        out["hls"] = {"key": source_key(lineup_id, "hls"), "url": hls_payload["url"]}
    return out


# ---------------------------------------------------------------- automatic sync

def _snapshot(cfg, lineup_id, m3u_func):
    """What the DVR cares about for one lineup: playlist text, listed channels and guide fields."""
    from app.guide import output
    lineup = _find_lineup(cfg, lineup_id)
    output.prepare_tv_numbers(cfg, lineup_id)
    by_id = {c.get("id"): c for c in cfg.get("channels") or []}
    # Only channels that are in the playlist (output.listed_channels): adding a disabled channel (auto-add) changes
    # nothing for the DVR, and switching a lineup or provider back on downloads the guide for the channels it brings
    # back. A slot or team channel (output.source_only) and a channel in a TV-lineup only group its TV lineup does
    # not carry are in no output, so neither is a member here.
    members = [] if lineup.get("enabled", True) is False else [
        ch["id"] for ch in output.dvr_channels(cfg, output.listed_channels(cfg, lineup_id))]
    listed = set(members)
    guide_fields = []
    for cid in sorted(members, key=str):   # a playlist sort alone needs no guide rebuild
        g = (by_id.get(cid) or {}).get("guide") or {}
        # plex_key included: setting a Plex station by hand (or the plex_guide toggle below) changes the
        # lineup XMLTV's programs, so the snapshot must see it or the DVR keeps the old guide until the
        # next 12 h/provider refresh.
        guide_fields.append((cid, g.get("mode"), g.get("station_id"), g.get("xmltv_id"), g.get("xmltv_provider"),
                             g.get("plex_key", "")))
    built = True
    try:
        text = m3u_func(cfg, lineup_id)
    except Exception as exc:  # noqa: BLE001 - a broken playlist must not stop the syncer
        text, built = "error: %s" % exc, False
    # A split lineup's parts, as the DVR reads them: the injected builder takes the part when it can
    # (the server's does, provider numbering included); a two-argument builder feeds the TS part as
    # before and the HLS part comes from the output module.
    parts = _parts(cfg, lineup_id)
    part_texts = {}
    if "hls" in parts:
        for part in ("ts", "hls"):
            try:
                try:
                    part_texts[part] = m3u_func(cfg, lineup_id, part)
                except TypeError:
                    part_texts[part] = m3u_func(cfg, lineup_id) if part == "ts" else output.m3u(cfg, lineup_id, part)
            except Exception as exc:  # noqa: BLE001 - a broken playlist must not stop the syncer
                part_texts[part] = "error: %s" % exc
                built = False
        text = part_texts["ts"]
    try:
        from app.guide import events
        event_entries = events.fingerprint(cfg, lineup_id)
    except Exception:  # noqa: BLE001 - event entries never stop the syncer
        log.exception("could not read the event channels of lineup %s", lineup_id)
        event_entries = []
    dvr = lineup.get("dvr") or {}
    first = str(dvr.get("start_number") or "")
    start = (int(first) if first.isdigit() else 0) if dvr.get("numbering") == "ignore" else None
    # The source type the DVR holds for this lineup (source_payload's HLS/MPEG-TS choice): a
    # flip (opt-in toggled, transcoding switched) changes only the playlist's entry URLs, so
    # without tracking it here a refresh would leave the DVR source registered in the old type.
    try:
        source_type = "HLS" if output.lineup_direct_hls(cfg, lineup_id) else "MPEG-TS"
    except Exception:  # noqa: BLE001 - the snapshot must never fail over the type alone
        source_type = None
    part_types = {"ts": source_type}
    if "hls" in parts:
        # With numbers counted from a start, the HLS source starts after the MPEG-TS entries (source_payload), and
        # Channels DVR keeps that start until the source is written again: it is part of what the source is, so a
        # MPEG-TS part that grew or shrank rewrites it (else two channels share a number).
        hls_start = start + len(re.findall(r"^#EXTINF:", text or "", re.M)) if start is not None and built else None
        part_types["hls"] = "HLS" if start is None else ("HLS@%d" % hls_start if built else None)
    # The game channels listed, as the M3U lists them (one ending hides with no plan run): a change rewrites their
    # guide and downloads it. Their numbers never count as a renumber: each number keeps its channel id, and their
    # XMLTV programs are healed by the lineup's own guide download.
    # A card part's start or title is a program of its own in the XMLTV: a part that moves is a change too.
    # A late fight announcement or picture changes the XMLTV even when every channel and time stays put.
    games = tuple((ch["game_number"], ch["id"], ch["game"].get("start"), ch["game"].get("end"), name,
                   ch["game"].get("sport"), tuple(t.get("name") for t in ch["game"].get("teams") or []),
                   (ch["game"].get("league") or {}).get("name"),
                   tuple((p.get("key"), p.get("start"), p.get("title"), p.get("info", {}).get("desc"),
                          p.get("info", {}).get("image")) for p in ch["game"].get("parts") or []),
                   ch["game"]["info"].get("desc") or "", ch["game"]["info"].get("image") or ch.get("logo") or "")
                  for ch, _n, name in output.dvr_rows(cfg, output.games(cfg, lineup)))
    numbers = {cid: n for cid, n in _numbers(text, start).items() if not cid.startswith("coax-game-")} if built else None
    if numbers is not None and "hls" in parts:
        # One number space over both parts (numbers are computed over the whole lineup, then partitioned):
        # the HLS part counts from start + the TS part's entry count, mirroring source_payload.
        numbers.update({cid: n for cid, n in _numbers(part_texts.get("hls", ""), hls_start).items()
                        if not cid.startswith("coax-game-")})
    # Which part each numbered channel belongs to in THIS snapshot: held-number bookkeeping
    # must classify by the snapshot it compares (old numbers by the old assignment, the
    # refused write by the new one), not by whatever the config says when the pass runs.
    channel_parts = {}
    if numbers is not None:
        by_tvg = {output.tvg_id(ch): ch for ch in cfg.get("channels") or []}
        for cid in numbers:
            ch = by_tvg.get(cid)
            if ch is not None:
                channel_parts[cid] = "hls" if len(parts) > 1 and output._channel_hls_served(cfg, lineup, ch) else "ts"
    return {"m3u": text, "listed": listed, "guide": lineup.get("guide"), "guide_fields": guide_fields,
            "events": event_entries, "base_url": (cfg.get("server") or {}).get("base_url"), "source_type": source_type,
            "part_m3u": part_texts or None, "part_types": part_types,
            "games": games, "plex_guide": bool((cfg.get("plex_guide") or {}).get("enabled")),
            "channel_parts": channel_parts,
            "numbers": numbers}    # None: unknown, the caller keeps the last


def _in_event_group(entry):
    """Whether an events.fingerprint entry belongs to a channel in an event group (its last field)."""
    return len(entry) > 5 and bool(entry[5])


def _default_m3u(cfg, lineup_id, part=None):
    from app.guide import output
    return output.m3u(cfg, lineup_id, part)


def _guide_config(cfg):
    """Ignore the two source bookkeeping fields a sync can save between lineup downloads."""
    lineups = []
    for lineup in cfg.get("lineups") or []:
        if lineup.get("dvr"):
            settings = lineup["dvr"].copy()
            settings.pop("limit", None)
            settings.pop("hls_key", None)
            lineup = dict(lineup, dvr=settings)
        lineups.append(lineup)
    return dict(cfg, lineups=lineups)


def _default_xmltv_refresh(cfg):
    from app.guide import xmltv
    return xmltv.refresh(cfg, wait=False)       # the DVR is asked to download the guide next


def _default_events_refresh(cfg):
    from app.guide import xmltv
    return xmltv.refresh_events(cfg)


def _default_resolve(cfg):
    from app.guide import events
    return events.resolve(cfg)


def _default_collections_sync(store):
    from app import dvr_collections
    return dvr_collections.sync(store, dvr_collections.state_path(store))


class Syncer:
    """Keeps Channels DVR sources in step with coax. Register with store.listeners.append(syncer.on_change)."""

    def __init__(self, store, debounce=3.0, m3u_func=None, xmltv_refresh=None, start=True, events_refresh=None,
                 collections_sync=None, resolve=None, on_pushed=None):
        self.store = store
        self.on_pushed = on_pushed or (lambda: None)   # called after a pass or Sync now actually pushed to the DVR
        self.resolve = resolve or _default_resolve
        self.collections_sync = collections_sync or _default_collections_sync
        self.debounce = debounce
        self.m3u_func = m3u_func or _default_m3u
        self.xmltv_refresh = xmltv_refresh or _default_xmltv_refresh
        self.events_refresh = events_refresh or _default_events_refresh
        self.lock = threading.RLock()        # one DVR conversation at a time (sync or add)
        self.collections_lock = threading.RLock()   # Channel collections: the pass and the API's switches
        self._state_lock = threading.Lock()
        self._wake = threading.Event()
        self._due = None
        self._stop = False
        self.baseline = {}                   # lineup id -> snapshot last synced
        self._refused = {}                   # lineup id -> parts whose write a source clash refused (retried once it clears)
        self._held_numbers = {}              # lineup id -> part -> channel id -> last applied number while refused
        self.collection_errors = {}          # lineup id -> last Channel collections error ("" when fine)
        self._running = 0                    # passes running now (background and Sync now)
        self.results = {}                    # lineup id -> last sync result for the UI
        self._guide_check = {}               # lineup id -> DVR ids of game channels whose programs the next tick checks
        self._hdhr_sweep_at = 0.0            # monotonic time of the next DVR HDHR tuner sweep (startup, then hourly)
        self._hdhr_sweep_every = 3600.0
        # Whole-guide refresh state, on disk so a restart keeps it: lineups owed one (it failed), and numbers a
        # channel left since the last one ({number: channel id}, every lineup: DVR numbers are one space).
        self._guide_state_path = os.path.join(os.path.dirname(store.path), GUIDE_STATE_FILE)
        # Lineups whose pass failed after a renumber reached the DVR: written to disk with the owed ones, so a
        # restart pays the refresh, but never paid by this process (its stale baseline retries the whole pass).
        self._pending = set()
        self._owed, self._freed, self._refused, self._held_numbers = self._load_guide_state()
        self._saved_guide_state = self._guide_state()
        # Why the last whole-guide refresh failed; warned once per streak. One owed from before a restart keeps the card warning.
        self._refresh_error = "Not sent yet: coax restarted before Channels DVR took it." if self._owed else ""
        try:
            self._mark_all(store.get())
        except Exception:  # noqa: BLE001
            log.exception("could not read the config for the Channels DVR syncer")
        self.thread = None
        if start:
            self.thread = threading.Thread(target=self._run, name="dvr-sync", daemon=True)
            self.thread.start()

    def register(self):
        self.store.listeners.append(self.on_change)
        return self

    # -- change hook
    def on_change(self, old_cfg, new_cfg):
        """Config listener: (re)start the debounce timer."""
        with self._state_lock:
            self._due = time.monotonic() + self.debounce
        self._wake.set()

    def stop(self):
        self._stop = True
        self._wake.set()

    def _run(self):
        while not self._stop:
            if time.monotonic() >= self._hdhr_sweep_at:
                self._hdhr_sweep_at = time.monotonic() + self._hdhr_sweep_every
                try:
                    sync_hdhr_provider(self.store, self.store.get())
                except Exception:  # noqa: BLE001 - the tuner sweep never stops the syncer thread
                    log.exception("Channels DVR HDHR provider sweep failed")
            woken = self._wake.wait(TICK_SECONDS)
            if self._stop:
                return
            if not woken:
                self.sync_all(tick=True)   # the tick: an event started or ended, or a day rolled over
                continue
            self._wake.clear()
            # Wait until no change arrived for `debounce` seconds.
            while not self._stop:
                with self._state_lock:
                    due = self._due
                wait = (due or 0) - time.monotonic()
                if wait <= 0:
                    break
                self._wake.wait(wait)
                self._wake.clear()
            if self._stop:
                return
            with self._state_lock:
                self._running += 1             # before _due is cleared, so busy() has no false gap
                self._due = None
            try:
                self.sync_all()
            finally:
                with self._state_lock:
                    self._running -= 1

    # -- syncing
    def _mark_all(self, cfg):
        for lineup in cfg.get("lineups") or []:
            if lineup.get("dvr"):
                self.baseline[lineup["id"]] = self._settle(lineup["id"], _snapshot(cfg, lineup["id"], self.m3u_func))

    def mark_synced(self, lineup_id, cfg=None):
        cfg = cfg or self.store.get()
        with self.lock:
            self.baseline[lineup_id] = self._settle(lineup_id, _snapshot(cfg, lineup_id, self.m3u_func))

    @staticmethod
    def _did_push(result):
        """Whether a pass wrote to Channels DVR: a source rewrite, or any part's refresh was
        attempted or completed (a lost response may still have landed, and a later part failing
        must not hide an earlier part's change from the push hook). The public refreshed flag,
        by contrast, counts only completed refreshes."""
        r = result or {}
        return bool(r.get("refreshed") or r.get("refreshed_ts") or r.get("refreshed_hls")
                    or r.get("_attempted_ts") or r.get("_attempted_hls")
                    or r.get("source_updated") or r.get("_source_write"))

    def _fire_pushed(self):
        """After anything actually pushed: drop the lineup view's cached Devices answer. The hook
        only drops a cache, so a failure here must never fail the sync that pushed."""
        try:
            self.on_pushed()
        except Exception:  # noqa: BLE001
            log.exception("Channels DVR sync push hook failed")

    def _settle(self, lineup_id, snap):
        """A snapshot whose playlist failed has unknown numbers: it keeps the last known ones."""
        if snap["numbers"] is None:
            snap["numbers"] = (self.baseline.get(lineup_id) or {}).get("numbers") or {}
        return snap

    def sync_all(self, tick=False):
        """Compare every DVR lineup with its last synced state and push what changed, then the Channel collections.
        Never raises. tick: the five-minute pass with no config change, which never starts a full guide rebuild for
        an event entry that only moved with the clock. It still runs the collections."""
        with self._state_lock:
            self._running += 1
        try:
            self._sync_all(tick)
        finally:
            with self._state_lock:
                self._running -= 1

    def _sync_all(self, tick=False):
        with self.lock:
            try:
                cfg = self.store.get()
                lineups = [l["id"] for l in cfg.get("lineups") or [] if l.get("dvr")]
            except Exception:  # noqa: BLE001
                log.exception("Channels DVR sync could not read the config")
                return
            if (cfg.get("channels_dvr") or {}).get("enabled", True) is False:
                return   # switched off is a pause: baselines are kept, so switching on pushes what changed meanwhile
            state_changed = False
            for lineup_id in list(self.baseline):
                if lineup_id not in lineups:
                    gone = self.baseline.pop(lineup_id, None) or {}
                    if self._refused.pop(lineup_id, None) is not None:
                        state_changed = True
                    if self._held_numbers.pop(lineup_id, None) is not None:
                        state_changed = True   # un-added/deleted: no retry will ever land its renumber
                    # Its numbers are freed: another lineup's channel landing on one gets its old programs.
                    self._freed.update(_owners((gone.get("numbers") or {}).items()))
            live_ids = {l["id"] for l in cfg.get("lineups") or []}
            for lineup_id in [k for k in self._refused if k not in live_ids]:
                del self._refused[lineup_id]
                state_changed = True
            for lineup_id in [k for k in self._held_numbers if k not in live_ids]:
                del self._held_numbers[lineup_id]
                state_changed = True
            if state_changed:
                self._save_guide_state()   # once for the whole prune, not per lineup
        rebuilt = {}    # share each XMLTV rebuild across lineups using the same config
        refreshed_ids = None
        for lineup_id in lineups:
            with self.lock:
                # A rebuild writes every lineup. Even an intervening sync of a lineup
                # already processed must not have its guide replaced using stale settings.
                try:
                    current = self.store.get()
                except Exception:  # noqa: BLE001
                    log.exception("Channels DVR sync could not reload the config")
                    return
                if current is not cfg:
                    if (current.get("channels_dvr") or {}).get("enabled", True) is False:
                        return
                    if rebuilt and _guide_config(current) != _guide_config(cfg):
                        rebuilt.clear()
                    refreshed_ids = {l["id"] for l in current.get("lineups") or [] if l.get("dvr")}
                    cfg = current
                if refreshed_ids is not None and lineup_id not in refreshed_ids:
                    continue
                # Taken off before the pass, and only the pass adds to it: each new game channel is checked once.
                came = self._guide_check.pop(lineup_id, None) if tick else None
                result = self._sync(cfg, lineup_id, force=False, rebuilt=rebuilt, tick=tick) or {}
            if self._did_push(result):
                # Drop the lineup view's cached answer as each lineup's push lands, not once at
                # pass end: a long pass (several lineups, a guide rebuild) must not leave the
                # page comparing against pre-push DVR state until its next 300 s follow.
                self._fire_pushed()
            if came and not result.get("guide_started"):
                self._check_games(cfg, lineup_id, came)
        # _sync already recorded each move in _owed. An intervening Add or Sync now
        # may have paid it, so never put those same lineups back on the list.
        self._force_guide()
        self._record(cfg)
        # Slot names change only with a provider refresh (which starts a pass like this one) or a config change, so
        # those passes look up new names (cached, the next 48 h only), after pushing, so a lookup that waits on
        # ESPN never holds a config change back; the next tick's fingerprint carries the answers to Channels DVR.
        # The tick itself never looks up: nothing it could find is new.
        self._collections(lineups)
        if not tick:
            self.resolve(cfg)

    def _force_guide(self):
        """After the reloads, send one full DVR guide refresh for all lineups still in _owed.
        A failure leaves them there for the next pass without failing the sync."""
        with self.lock:                      # decided under the lock: Sync now and a pass never both send it
            owed = sorted(self._owed)
            if owed:
                try:
                    # A newer Sync now may have left work for a different DVR
                    # since this pass released the lock after its last lineup.
                    try:
                        cfg = self.store.get()
                    except Exception as exc:  # noqa: BLE001
                        raise DvrError("Could not reload Channels DVR settings.") from exc
                    require_on(cfg)
                    force_guide(cfg)
                    self._owed.clear()
                    self._freed.clear()      # the DVR guide is rewritten for the channels it has now
                    self._refresh_error = ""
                    log.info("Channels DVR guide refresh started: channel numbers changed")
                except DvrError as exc:
                    # Warned once per failing streak; the retries every pass stay quiet until one works.
                    (log.debug if self._refresh_error else log.warning)(
                        "Channels DVR guide refresh after a renumber failed, tried again next pass: %s", exc.message)
                    self._refresh_error = exc.message or "failed"
                for lineup_id in owed:
                    if lineup_id in self.results:
                        self.results[lineup_id]["guide_forced"] = not self._owed
            self._save_guide_state()

    def _check_later(self, lineup_id):
        """Look for the new game channels' programs GAME_CHECK_DELAY after their download (measured on production,
        Dec 11: Channels DVR's first download misses them, the second has them). The next tick is the fallback:
        whichever comes first takes the ids, so each channel is still checked once."""
        def check():
            came = self._guide_check.pop(lineup_id, None)
            if came:
                try:
                    self._check_games(self.store.get(), lineup_id, came)
                except Exception:  # noqa: BLE001 - a timer thread must never die silently
                    log.exception("the new game channels' programs could not be checked")
            self._record(self.store.get())
        timer = threading.Timer(GAME_CHECK_DELAY, check)
        timer.daemon = True
        timer.start()

    def _check_games(self, cfg, lineup_id, ids):
        """A minute after a game channel came (or the next tick): when Channels DVR still has no programs for it, one more guide
        download. Once per channel, whatever the answer: the DVR's own next download is the fallback."""
        with self.lock:
            try:
                listed = set(_game_ids((self.baseline.get(lineup_id) or {}).get("games")).values())
                missing = without_programs(cfg, lineup_id, ids & listed) if ids & listed else set()
                if missing and download_guide(cfg, lineup_id, stations=False):
                    log.info("Channels DVR had no programs for %d new game channels of %s; guide download started "
                             "once more", len(missing), source_key(lineup_id))
            except DvrError as exc:
                log.warning("could not check the new game channels' programs in Channels DVR: %s", exc.message)

    def _record(self, cfg):
        """Schedule the held Record requests (app.sports.record) whose game channel is live: in the first lineup whose
        Channels DVR guide has the game's program. Run after each pass (the tick included) and after the new game
        channels' guide check, until Channels DVR has the recording. A failure is stored on the request and logged
        once per reason. Never raises."""
        if (cfg.get("channels_dvr") or {}).get("enabled", True) is False:
            return
        try:
            from app.sports import channels as games, record
            record.expire(self.store)
            live = {p["key"]: (ch["game_number"], p["start"]) for ch in games.channels(cfg)
                    for p in ch["game"].get("parts") or []}
            with self.lock:
                # Read inside the lock: a caller that scheduled a request while this one waited must not have
                # its job id overwritten by a second, stale pass (CodeRabbit review).
                for key, r in record.requests().items():
                    # The game moved before it began: the job coax made is one fixed time in Channels DVR and
                    # stays at the old one. Delete it and schedule again (below, or once the guide has the new
                    # program). A job the DVR already had (no id kept) is the user's and is left alone.
                    # Postponed by more than a day, it has no channel until the old time is past.
                    # Reschedule that case too, but never cut a running recording for a short delay.
                    if (r.get("state") != "scheduled" or not r.get("job_id") or not isinstance(r.get("at"), int)
                            or key not in live):
                        continue
                    old, new, now = r["at"], int(live[key][1]), time.time()
                    if new != old and (now < old or (new - old > 24 * 3600 and new > now)):
                        try:
                            unschedule(cfg, r["job_id"])
                        except DvrError as exc:
                            log.warning("could not move the recording of %s in Channels DVR, tried again next "
                                        "pass: %s", key, exc.message)
                            continue
                        record.rehold(key)
                        log.info("recording of %s moved with its game: scheduled again at the new time", key)
                waiting = {k: r for k, r in record.requests().items() if r.get("state") != "scheduled"}
                if not waiting:
                    return
                for key in waiting:
                    if key not in live:
                        continue
                    number, start = live[key]
                    lineups = [l for l, snap in self.baseline.items() if any(g[0] == number for g in snap.get("games") or ())]
                    try:
                        found = next((f for f in (schedule(cfg, l, number, start, waiting[key].get("posted"))
                                                  for l in lineups) if f), None)
                    except DvrError as exc:
                        (log.warning if record.failed(key, exc.message, getattr(exc, "posted", None)) else log.debug)(
                            "could not schedule the recording of %s in Channels DVR, tried again next pass: %s",
                            key, exc.message)
                        continue
                    if found is None:
                        continue      # its program is not in Channels DVR's guide yet
                    try:
                        saved = record.scheduled(key, found["id"] if found["made"] else "", found["end"], int(start))
                    except OSError:
                        # The job id could not be kept: delete the job just made rather than strand it in
                        # Channels DVR with no way to cancel it (CodeRabbit review, PR #42).
                        log.exception("could not keep the recording request of %s on disk", key)
                        if found["made"]:
                            try:
                                unschedule(cfg, found["id"])
                            except Exception:  # noqa: BLE001 - the next pass retries the request whole
                                log.exception("could not delete the unsaved recording job of %s", key)
                        continue
                    if saved:
                        log.info("recording of %s scheduled in Channels DVR on channel %d", key, number)
                    elif found["made"]:
                        unschedule(cfg, found["id"])     # cancelled while it was being scheduled
        except Exception:  # noqa: BLE001 - the syncer must never raise
            log.exception("held recordings could not be scheduled")

    def _guide_state(self):
        return {"owed": sorted(self._owed | self._pending), "freed": dict(self._freed),
                "refused": {lid: sorted(parts) for lid, parts in self._refused.items() if parts},
                "held_numbers": {lid: {p: dict(nums) for p, nums in parts.items() if nums}
                                 for lid, parts in self._held_numbers.items() if parts}}

    def _load_guide_state(self):
        try:
            with open(self._guide_state_path, encoding="utf-8") as f:
                data = json.load(f)
            owed, freed = data.get("owed") or [], data.get("freed") or {}
            if not (isinstance(owed, list) and all(isinstance(x, str) for x in owed) and isinstance(freed, dict)
                    and all(isinstance(v, str) for v in freed.values())):
                raise ValueError("not a guide state")
            refused_raw = data.get("refused") or {}
            refused = ({str(k): {p for p in v if p in ("ts", "hls")}
                        for k, v in refused_raw.items() if isinstance(v, list)}
                       if isinstance(refused_raw, dict) else {})
            held_raw = data.get("held_numbers") or {}
            held = ({str(k): {p: {str(cid): str(num) for cid, num in nums.items()}
                              for p, nums in parts.items() if p in ("ts", "hls") and isinstance(nums, dict)}
                     for k, parts in held_raw.items() if isinstance(parts, dict)}
                    if isinstance(held_raw, dict) else {})
            return set(owed), dict(freed), {k: v for k, v in refused.items() if v}, \
                {k: {p: n for p, n in parts.items() if n} for k, parts in held.items() if parts}
        except FileNotFoundError:
            return set(), {}, {}, {}
        except (OSError, ValueError, AttributeError, TypeError):
            log.exception("could not read %s; no whole-guide refresh owed", self._guide_state_path)
            return set(), {}, {}, {}

    def _save_guide_state(self):
        state = self._guide_state()
        if state == self._saved_guide_state:
            return
        try:
            from app import config as configmod
            configmod.atomic_write(self._guide_state_path, json.dumps(state).encode("utf-8"))
            self._saved_guide_state = state
        except OSError:
            log.exception("could not write %s", self._guide_state_path)

    def _collections(self, lineups):
        """Bring the Channel collections in line, once per pass. A failure is kept in each DVR lineup's last result
        as collections_error; it never fails the source sync. It has its own lock, so a switch in the UI waits for
        a collections pass but never for a long source refresh or guide download."""
        with self.collections_lock:
            try:
                outcome = self.collections_sync(self.store)   # reads the config now, under the lock
            except Exception as exc:  # noqa: BLE001 - the syncer must never raise
                log.exception("Channel collections sync failed")
                outcome = {"ok": False, "error": str(exc)}
            error = "" if outcome.get("ok") else outcome.get("error") or "failed"
            for lineup_id in lineups:
                self.collection_errors[lineup_id] = error
                if lineup_id in self.results:      # never make a "last synced" time of the source from this pass
                    self.results[lineup_id]["collections_error"] = error

    def collections_error(self, lineup_id):
        return self.collection_errors.get(lineup_id, "")

    def busy(self):
        """True while a sync is due or running, so the UI knows a result is still coming."""
        with self._state_lock:
            return self._due is not None or self._running > 0

    def sync_now(self, lineup_id):
        """Refresh the DVR source and download its guide right away, plus the whole DVR guide refresh when a channel
        number moved or one is owed. Returns the result dict."""
        with self._state_lock:
            self._running += 1
        try:
            with self.lock:
                cfg = self.store.get()
                _find_lineup(cfg, lineup_id)
                result = self._sync(cfg, lineup_id, force=True)
            if self._did_push(result):
                self._fire_pushed()   # right after the sync, before the slow guide/collections work
            self._force_guide()
            self._collections([l["id"] for l in cfg.get("lineups") or [] if l.get("dvr")])
        finally:
            with self._state_lock:
                self._running -= 1
        return self.last_result(lineup_id) if result is not None else result

    def _sync(self, cfg, lineup_id, force, rebuilt=None, tick=False):
        with self.lock:
            result = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ok": True, "error": "",
                      "refreshed": False, "guide_started": False, "source_updated": False}
            try:
                lineup = _find_lineup(cfg, lineup_id)
                new = self._settle(lineup_id, _snapshot(cfg, lineup_id, self.m3u_func))
                old = self.baseline.get(lineup_id)
                if old is None and not force:
                    # First sight of this lineup (for example added in another way): just remember it.
                    self.baseline[lineup_id] = new
                    return None
                old = old or {}
                settings_changed = any(old.get(k) != new[k] for k in ("guide", "base_url", "plex_guide"))
                # The selected source type flipped (HLS <-> MPEG-TS) without a guide/base
                # change: the DVR source must be rewritten, or it keeps serving the old type.
                # A baseline from before type tracking (no source_type) counts as changed, so
                # an opted-in lineup is rewritten once into its correct type.
                type_changed = new.get("source_type") is not None and old.get("source_type") != new["source_type"]
                # Split lineups serve two sources: per-part types and playlists, tracked beside the
                # whole-lineup TS values above (the snapshot's "m3u"/"source_type" are the TS part's).
                parts = _parts(cfg, lineup_id)
                old_types = old.get("part_types") or {}
                new_types = new.get("part_types") or {}
                split_changed = set(old_types) != set(new_types)
                part_type_changed = {p: new_types.get(p) is not None and old_types.get(p) != new_types[p]
                                     for p in parts}
                old_part_m3u = old.get("part_m3u") or {}
                new_part_m3u = new.get("part_m3u") or {}
                part_playlist_changed = {p: force or old_part_m3u.get(p) != new_part_m3u.get(p) for p in parts}
                # Parts a previous pass refused (source clash) whose clash has now cleared: rewrite
                # them this pass even though the snapshot itself did not change.
                retry_parts = {p for p in self._refused.get(lineup_id, ())
                               if p in parts and part_source_clash(cfg, lineup, p) is None}
                stale_refused = {p for p in self._refused.get(lineup_id, ()) if p not in parts}
                if stale_refused:
                    self._refused[lineup_id] -= stale_refused
                    if not self._refused[lineup_id]:
                        del self._refused[lineup_id]
                    held_now = self._held_numbers.get(lineup_id)
                    if held_now:
                        for stale_part in stale_refused:
                            held_now.pop(stale_part, None)
                        if not held_now:
                            self._held_numbers.pop(lineup_id, None)
                    self._save_guide_state()
                # A source added before the tuner count was fixed at TUNERS is rewritten once.
                old_limit = bool(lineup.get("dvr")) and lineup["dvr"].get("limit") != TUNERS
                # New DVR numbering (an Add/Update whose reload failed) renumbers without a new playlist.
                playlist_changed = force or old.get("m3u") != new["m3u"] or old.get("numbers") != new["numbers"]
                # An event entry that differs (a channel with no guide whose stream name is an event) is written by
                # the full rebuild alone. The events-only rebuild rewrites the game channels' entries.
                changed_events = set(old.get("events", [])) ^ set(new["events"])
                untagged_event = any(not _in_event_group(e) for e in changed_events)
                full_guide = (force or settings_changed or bool(new["listed"] - old.get("listed", set()))
                              or old.get("guide_fields") != new["guide_fields"] or untagged_event)
                games_changed = old.get("games", ()) != new["games"]
                events_only = not full_guide and games_changed
                guide_changed = full_guide or events_only
                if not (settings_changed or type_changed or playlist_changed or guide_changed or old_limit
                        or split_changed or retry_parts or any(part_type_changed.values())
                        or any(part_playlist_changed.values())):
                    return None
                if tick and untagged_event and not (
                        settings_changed or type_changed or old_limit or playlist_changed
                        or split_changed or retry_parts or any(part_playlist_changed.values())
                        or bool(new["listed"] - old.get("listed", set()))
                        or old.get("guide_fields") != new["guide_fields"] or games_changed):
                    # Only a channel's event entry moved with the clock (a dated name aging out): a full
                    # rebuild downloads every provider's XMLTV, so it waits for the next config change, as before
                    # the tick existed. The baseline stays, so that change still sees the difference.
                    return None
                if old_limit and not settings_changed:
                    there = status(cfg, lineup_id)
                    if there["error"]:
                        raise DvrError(there["error"])
                    if not there["in_dvr"]:
                        # Deleted in Channels DVR: a PUT would add it back. Only the stored count is brought up to date.
                        def mark(c):
                            _find_lineup(c, lineup_id).setdefault("dvr", {})["limit"] = TUNERS
                        self.store.update(mark)
                        old_limit = False
                        if not (playlist_changed or guide_changed):
                            self.baseline[lineup_id] = new
                            return None
                if rebuilt is None:
                    rebuilt = {}

                def publication_error(kind):
                    if kind not in rebuilt:
                        refresh = self.xmltv_refresh if kind == "full" else self.events_refresh
                        try:
                            rebuilt[kind] = refresh(cfg)
                        except Exception as exc:  # noqa: BLE001
                            from app.guide import xmltv
                            reason = f"XMLTV {kind} refresh failed: {xmltv.safe_error(exc)}"
                            log.warning("%s before the DVR guide download (%s)", reason, xmltv.error_trace(exc))
                            rebuilt[kind] = False
                            rebuilt[kind + "_error"] = reason
                    summary = rebuilt[kind]
                    if summary is False:
                        return rebuilt.get(kind + "_error", "XMLTV refresh failed")
                    lineups = summary.get("lineups") if isinstance(summary, dict) else None
                    if isinstance(lineups, dict):
                        entry = lineups.get(lineup_id)
                        if not entry:
                            # A local rewrite skips a lineup without a file until its first full refresh.
                            return None if kind == "events" else "no guide published"
                        if entry.get("ok") is False:
                            return entry.get("error") or "guide not updated"
                    return None

                def rebuild():
                    if lineup.get("guide") == "gracenote":
                        return
                    # Share the work, but check each lineup's publication before downloading
                    # its file. A local game rewrite can still succeed during a provider outage.
                    if full_guide:
                        error = publication_error("full")
                    elif "full" not in rebuilt or publication_error("full"):
                        error = publication_error("events")
                    else:
                        return
                    if error:
                        raise DvrError("guide rebuild for lineup %s failed: %s" % (lineup_id, error))
                # The game channels that came: Channels DVR must know them before it downloads their programs.
                was = _game_ids(old.get("games"))
                came = {dvr_id for key, dvr_id in _game_ids(new["games"]).items() if key not in was}
                if events_only:
                    rebuild()    # local and cheap, so first: the file is ready whenever the DVR reads it
                # A part whose key another lineup owns is refused without aborting the pass: the
                # other parts still land (written and reloaded), the result records the refusal,
                # and the baseline still advances so the next pass does not re-PUT every tick.
                refused_parts = set()

                def channel_part(ch):
                    from app.guide import output as _output
                    return "hls" if len(parts) > 1 and _output._channel_hls_served(cfg, lineup, ch) else "ts"

                def record_held(part, was_refused):
                    # The numbers the DVR holds for the channels this (refused) part would write
                    # now, recorded with the refusal itself: a restart between the refusal save
                    # and the end-of-pass record would otherwise lose the renumber the retry
                    # must force-refresh the guide for. Selection is by the NEW snapshot's part
                    # assignment (a channel that migrated parts belongs to the write that will
                    # carry it), values are the OLD snapshot's numbers (what the DVR has).
                    # A channel with no entry yet is added on any refused pass — including one
                    # that migrated INTO this part after the first refusal — except when its old
                    # part was itself refused before this pass: the baseline advanced past its
                    # number while refused, so the DVR never applied it and recording it would
                    # force a needless refresh (the first applied number already held stands).
                    from app.guide import output as _output
                    by_tvg = {_output.tvg_id(ch): ch for ch in cfg.get("channels") or []}
                    held = self._held_numbers.setdefault(lineup_id, {})
                    new_parts = new.get("channel_parts") or {}
                    old_parts = old.get("channel_parts") or {}
                    for cid, num in (old.get("numbers") or {}).items():
                        if cid in held.get(part, {}):
                            continue
                        sel = new_parts.get(cid)
                        if sel is None:
                            ch = by_tvg.get(cid)
                            if ch is None:
                                continue
                            sel = channel_part(ch)
                        if sel != part:
                            continue
                        old_part = old_parts.get(cid)
                        if old_part is None:
                            ch = by_tvg.get(cid)
                            if ch is None:
                                continue
                            old_part = channel_part(ch)
                        if old_part in was_refused:
                            continue
                        held.setdefault(part, {})[cid] = num

                def refuse(part, clash, verb):
                    was_refused = set(self._refused.get(lineup_id, ()))
                    fresh = part not in was_refused
                    refused_parts.add(part)
                    self._refused.setdefault(lineup_id, set()).add(part)
                    record_held(part, was_refused)
                    self._save_guide_state()   # persisted together: a restart must not strand the owed write
                    result.update(ok=False, error="lineup %s would share Channels DVR source %s with lineup %s; "
                                                  "refusing to %s it (delete one lineup and recreate it under "
                                                  "another id)" % (lineup_id, clash[0], clash[1], verb))
                    if fresh:
                        log.warning("Channels DVR sync for lineup %s: %s", lineup_id, result["error"])

                if lineup.get("dvr") and (settings_changed or type_changed or old_limit or split_changed
                                          or retry_parts or any(part_type_changed.values())):
                    stored = dict(lineup["dvr"], guide=LINEUP_TO_GUIDE.get(lineup.get("guide"), "gracenote_xmltv"))
                    opts = clean_opts(cfg, lineup_id, stored)
                    for part in parts:
                        # Guide mode, URLs, source type, split shape or the tuner count changed: rewrite
                        # this part's source with the stored options (or retry a refused part).
                        if not (settings_changed or type_changed or old_limit or split_changed
                                or part in retry_parts or part_type_changed.get(part)):
                            continue
                        part_clash = part_source_clash(cfg, lineup, part)
                        if part_clash:
                            refuse(part, part_clash, "write")
                            continue
                        result["_source_write"] = True   # before the PUT: a lost response may still have landed
                        _call(cfg, "PUT", "/providers/m3u/sources/%s" % source_key(lineup_id, part),
                              source_payload(cfg, lineup_id, opts, part))
                        result["source_updated"] = True
                        self._fire_pushed()   # this source may have changed: drop the cached answer now
                # Recorded before each call: a refresh that times out here may still have been
                # carried out at the DVR, and its change must not hide behind the failure.
                ts_clash = part_source_clash(cfg, lineup, "ts") if "ts" not in refused_parts else None
                if ts_clash:
                    refuse("ts", ts_clash, "reload")
                if "ts" not in refused_parts:
                    result["_attempted_ts"] = True   # before the call: a lost response may still have landed
                    refresh_source(cfg, lineup_id)
                    result["refreshed_ts"] = True   # completed: the public refreshed result counts only these
                    self._fire_pushed()   # per source request, not per pass: partial pushes show at once
                if "hls" in parts and (part_playlist_changed.get("hls") or part_type_changed.get("hls")
                                       or split_changed or "hls" in retry_parts
                                       or settings_changed or type_changed or old_limit):
                    if "hls" not in refused_parts:
                        hls_clash = part_source_clash(cfg, lineup, "hls")
                        if hls_clash:
                            refuse("hls", hls_clash, "reload")
                    if "hls" not in refused_parts:
                        result["_attempted_hls"] = True   # before the call, as for TS above
                        refresh_source(cfg, lineup_id, "hls")
                        result["refreshed_hls"] = True
                        # Record the association automatic sync created (as Add does), so the
                        # lineup view still claims this source after the HLS part is retired.
                        hls_device = device_id(lineup_id, "hls")
                        if (lineup.get("dvr") or {}).get("hls_key") != hls_device:
                            def mark_hls(c, _lid=lineup_id, _key=hls_device):
                                _find_lineup(c, _lid).setdefault("dvr", {})["hls_key"] = _key
                            self.store.update(mark_hls)
                        self._fire_pushed()
                if old_limit:
                    # Only once the source is reloaded: a failed sync rewrites it again on the next try.
                    def mark(c):
                        _find_lineup(c, lineup_id).setdefault("dvr", {})["limit"] = TUNERS
                    self.store.update(mark)
                result["refreshed"] = bool(result.get("refreshed_ts") or result.get("refreshed_hls"))
                if result["refreshed"]:
                    log.info("Channels DVR source %s reloaded", source_key(lineup_id))
                guide_attempted, guide_ok = set(), set()
                hls_guide = "hls" in parts and "hls" not in refused_parts and (
                    full_guide or "hls" in retry_parts or part_playlist_changed.get("hls") or split_changed
                    or part_type_changed.get("hls"))
                if guide_changed or hls_guide or "ts" in retry_parts:
                    if full_guide:
                        rebuild()    # downloads every source: only once the reload worked (a failed pass is retried)
                    if came:
                        try:
                            if not has_channels(cfg, lineup_id, came):
                                log.info("Channels DVR does not list the new game channels of %s yet; their "
                                         "programs are checked at the next pass", source_key(lineup_id))
                        except DvrError as exc:
                            log.warning("could not read the channels of %s from Channels DVR: %s",
                                        source_key(lineup_id), exc.message)
                        self._guide_check.setdefault(lineup_id, set()).update(came)
                        self._check_later(lineup_id)
                    if (guide_changed or "ts" in retry_parts) and "ts" not in refused_parts:
                        guide_attempted.add("ts")
                        result["guide_lineup"] = download_guide(
                            cfg, lineup_id, stations=full_guide or "ts" in retry_parts)
                        if result["guide_lineup"]:
                            guide_ok.add("ts")
                        result["guide_started"] = bool(result["guide_lineup"])
                        if result["guide_started"]:
                            log.info("Channels DVR guide download started for %s", source_key(lineup_id))
                    if hls_guide:
                        guide_attempted.add("hls")
                        if download_guide(cfg, lineup_id, stations=full_guide or "hls" in retry_parts, part="hls"):
                            guide_ok.add("hls")
                            result["guide_started"] = True
                            log.info("Channels DVR guide download started for %s", source_key(lineup_id, "hls"))
                # Held numbers for still-owed parts were recorded by refuse() above, at the
                # first refusal from the then-baseline (the last applied numbers).
                # Only a part whose guide download actually started counts: an empty answer keeps
                # the marker (and the held record) for the next retry, but must not re-fire a
                # whole-guide refresh on every tick while the DVR keeps answering empty.
                held_moved = any(new["numbers"].get(cid) != num
                                 for part in (retry_parts - refused_parts) & guide_ok
                                 for cid, num in (self._held_numbers.get(lineup_id) or {}).get(part, {}).items())
                # A retried part's marker clears only now — after its PUT, reload and a guide
                # download that actually started — so a failure anywhere keeps it owed.
                for part in retry_parts:
                    if part not in refused_parts and (part not in guide_attempted or part in guide_ok) \
                            and lineup_id in self._refused:
                        self._refused[lineup_id].discard(part)
                        held_now = self._held_numbers.get(lineup_id)
                        if held_now:
                            held_now.pop(part, None)
                if lineup_id in self._refused and not self._refused[lineup_id]:
                    del self._refused[lineup_id]
                if self._held_numbers.get(lineup_id) == {}:
                    self._held_numbers.pop(lineup_id, None)
                # Only for a pass that got this far: a failed one is retried whole, renumber included.
                # The baseline compare counts only parts this pass actually applied: a renumber
                # inside a refused part never reached the DVR, so it must not force a whole-guide
                # refresh (held_moved above catches it on the retry pass that lands the part).
                if refused_parts:
                    from app.guide import output as _output
                    by_tvg = {_output.tvg_id(ch): ch for ch in cfg.get("channels") or []}

                    def applied(nums, snap):
                        # Each snapshot classified by its own part assignment: a channel that
                        # migrated into a refused part is excluded from the new map, one that
                        # migrated out of it is excluded from the old map.
                        snap_parts = (snap or {}).get("channel_parts") or {}
                        out = {}
                        for cid, num in (nums or {}).items():
                            part = snap_parts.get(cid)
                            if part is None:
                                ch = by_tvg.get(cid)
                                if ch is None:
                                    continue
                                part = channel_part(ch)
                            if part not in refused_parts:
                                out[cid] = num
                        return out

                    moved = self._moved(lineup_id, applied(old.get("numbers"), old),
                                        applied(new["numbers"], new))
                else:
                    moved = self._moved(lineup_id, old.get("numbers") or {}, new["numbers"])
                result["renumbered"] = moved or held_moved
                if result["renumbered"]:
                    # Owed before the save below: clearing the refused/held records must not
                    # strand the refresh if coax restarts before _force_guide runs.
                    self._owed.add(lineup_id)
                self._pending.discard(lineup_id)   # this pass succeeded: its own compare above decides
                self._save_guide_state()
                self.baseline[lineup_id] = new
            except DvrError as exc:
                result.update(ok=False, error=exc.message)
                log.warning("Channels DVR sync for lineup %s failed: %s", lineup_id, exc.message)
            except Exception as exc:  # noqa: BLE001 - the syncer must never raise
                result.update(ok=False, error=str(exc))
                log.exception("Channels DVR sync for lineup %s failed", lineup_id)
            if not result["ok"] and (result.get("_attempted_ts") or result.get("_attempted_hls")):
                self._owe_if_moved(lineup_id)   # the reload may have landed before the pass failed
            # The public refreshed flag counts completed refreshes (attempted ones are internal,
            # for _did_push): recomputed here, after the except blocks, so a part that completed
            # before a later part failed still reports refreshed (the per-part flags are stripped).
            result["refreshed"] = bool(result.get("refreshed_ts") or result.get("refreshed_hls"))
            # The per-part flags above exist only so _did_push can see a partial push on the dict
            # this pass returns; the stored (and API-returned) result keeps the public shape.
            self.results[lineup_id] = {k: v for k, v in result.items()
                                       if k not in ("refreshed_ts", "refreshed_hls", "_attempted_ts",
                                                    "_attempted_hls", "_source_write")}
            return copy.deepcopy(result)

    def _moved(self, lineup_id, was, now):
        """Whether this lineup's numbers moved or took a number someone left, against its own last numbers, the
        freed ones and the other DVR lineups' last numbers (DVR numbers are one space). Call under self.lock."""
        others = [(cid, num) for other, snap in list(self.baseline.items()) if other != lineup_id
                  for cid, num in (snap.get("numbers") or {}).items()]
        return _renumbered(was, now, self._freed, others)

    def _owe_if_moved(self, lineup_id):
        """A pass that failed after its source reached Channels DVR: a renumber it applied still owes the
        whole-guide refresh. The baseline stays behind, so this process retries the pass whole and sends the
        refresh when it succeeds; a restart builds the baseline from the saved config and would forget the move,
        so the lineup goes to disk as owed (and only there: see _pending). Call under self.lock."""
        try:
            now = _snapshot(self.store.get(), lineup_id, self.m3u_func)["numbers"]
            was = (self.baseline.get(lineup_id) or {}).get("numbers") or {}
            if now is not None and self._moved(lineup_id, was, now):
                self._pending.add(lineup_id)
                self._save_guide_state()
        except Exception:  # noqa: BLE001 - bookkeeping on a failure path: the failure itself is what is reported
            log.exception("could not record the owed guide refresh for lineup %s", lineup_id)

    def add(self, lineup_id, opts):
        """add_or_update under the sync lock, then remember the synced state so the hook does not repeat it. A new
        source or numbering that moves channel numbers sends the whole-guide refresh (and any owed one); a first Add
        that fails after its source PUT leaves an empty baseline, so the next pass reloads it."""
        with self.lock:
            before = self.baseline.get(lineup_id)
            try:
                result = add_or_update(self.store, lineup_id, opts)
            except Exception:
                # A first Add that failed after saving its source: an empty baseline, so the next pass reloads it
                # and checks its numbers instead of taking it as first seen.
                lineup = next((l for l in self.store.get().get("lineups") or [] if l.get("id") == lineup_id), {})
                if before is None and lineup.get("dvr"):
                    self.baseline[lineup_id] = {}
                if lineup.get("dvr"):   # saved only once the source was in the DVR
                    self._owe_if_moved(lineup_id)
                # The Add may have written a source before failing (even before saving its settings,
                # so lineup.get("dvr") can still be empty): the lineup view's cached Devices answer
                # is stale either way, and a spurious drop only costs one re-read.
                self._fire_pushed()
                raise
            self.mark_synced(lineup_id)
            # A renumber held while a part was refused is invisible to the baseline compare
            # (the refused pass already advanced it): the held record is the last applied
            # numbers, so a difference from what this Add just wrote still owes the refresh.
            # The obligation is recorded in _owed BEFORE the records are cleared and saved
            # (as _sync does): a restart between the clear and _force_guide must not lose it.
            held_now = self._held_numbers.get(lineup_id) or {}
            held_moved = any(self.baseline[lineup_id]["numbers"].get(cid) != num
                             for nums in held_now.values() for cid, num in nums.items())
            # A new numbering mode or start number renumbers the source in the DVR, and a new source can land on
            # numbers another lineup has or left.
            moved = held_moved or self._moved(lineup_id, (before or {}).get("numbers") or {},
                                              self.baseline[lineup_id]["numbers"])
            if moved:
                self._owed.add(lineup_id)
            self._refused.pop(lineup_id, None)   # both pops run: either record alone
            self._held_numbers.pop(lineup_id, None)  # must clear with a successful Add
            self._pending.discard(lineup_id)
            self._save_guide_state()   # owed refresh + cleared records persist together (no write when nothing changed)
            self.results[lineup_id] = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ok": True,
                                       "error": "", "refreshed": True, "guide_started": result["guide_started"],
                                       "source_updated": True}
            self._force_guide()
            self._fire_pushed()   # an Add pushes a source too: the lineup view's cache is stale now
            return result

    def last_result(self, lineup_id):
        return copy.deepcopy(self.results.get(lineup_id))

    def guide_refresh_error(self, lineup_id):
        """Why the whole-guide refresh this lineup is still owed failed, or "" (shown on its card)."""
        # No self.lock, like last_result: a pass holds it through the XMLTV rebuild, past the card's 15 s timeout.
        return self._refresh_error if lineup_id in self._owed else ""
