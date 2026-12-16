"""The job that finds each channel's Plex station (for the plex_guide setting), and what it found.

After a guide refresh, every enabled channel without a station is judged once (app.guide.plexmatch): the Plex
stations with its call sign or name are read for today, and the one listing the channel's own shows is kept. The
results live in <cache>/plexmatch.json, not in the config: they are coax's findings and can be found again. The
config holds only a station set by hand (the channel's guide.plex_key), which always wins and is never judged.

  same        the station; the guide refresh fills the channel from it when its own guide has no programs
  unverified  the channel has no shows to compare, and one station is like it: a suggestion, never used by itself
  different   stations are like it, and none lists its shows
  none        no station is like it

A matched channel is not judged again (once Plex fills it, its guide in Channels DVR is Plex's own and would agree
with anything); the others are, after RETRY. A channel whose name or guide changed starts over. A refusal by the
service ends the run; what was judged is kept and the rest waits for the next refresh.
"""

import hashlib
import logging
import os
import threading
import time

from app import guide
from app.guide import plexguide, plexmatch

log = logging.getLogger("coax.guide.plexjob")

RETRY = 7 * 86400       # a channel without a match is judged again after this

own_programs = None     # set by the server: (start, stop) -> {coax channel id: [{"start", "stop", "title"}]}

_lock = threading.Lock()
_thread = None


def results_path():
    return os.path.join(guide.cache_dir(), "plexmatch.json")


def load():
    kept = plexguide._read_json(results_path())
    if not isinstance(kept, dict):
        return {}
    # Entries of usable shape only (dict with str verdict/key): station_of calls .get on
    # them, and a missing/non-str sig simply never equals the computed one (no match).
    # `at` is normalized to a finite number: judge_channels subtracts it from now.
    out = {}
    for k, v in kept.items():
        if not isinstance(v, dict) or not isinstance(v.get("verdict"), str) \
                or not isinstance(v.get("key"), str):
            continue
        entry = dict(v)
        if "at" in entry:
            entry["at"] = plexguide._num(entry.get("at"))
        out[k] = entry
    return out


def save(results):
    plexguide._write_json(results_path(), results)


def _sig(ch):
    """What a channel was judged as: a change of name or guide starts it over."""
    g = ch.get("guide") or {}
    parts = [str(ch.get("name") or "")] + [str(g.get(k) or "") for k in ("call_sign", "station_id", "xmltv_id",
                                                                         "xmltv_provider")]
    return hashlib.sha1("\n".join(parts).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def station_of(ch, results):
    """The channel's Plex grid key: the one set by hand, else the one the job matched; "" without one."""
    by_hand = str((ch.get("guide") or {}).get("plex_key") or "").strip()
    if by_hand:
        return by_hand
    found = results.get(str(ch.get("id"))) or {}
    return found.get("key", "") if found.get("verdict") == "same" and found.get("sig") == _sig(ch) else ""


def _day_span(now):
    start = int(now) - int(now) % 86400
    return time.strftime("%Y-%m-%d", time.gmtime(start)), start, start + 86400


def judge_channels(config, stations, own, read_day, now, results):
    """Judge the channels that are due. own: {coax channel id: its programs today}; read_day(grid key, day) gives a
    station's programs of a UTC day (PlexGuideError when it cannot). Returns (the results, how many new matches)."""
    from app.guide import xmltv
    day, start, stop = _day_span(now)
    out, new, read = {}, 0, {}
    channels = [ch for ch in config.get("channels") or [] if isinstance(ch, dict) and ch.get("id") is not None]
    for ch in channels:      # what is known stays, for the channels that are still there as they were
        had = results.get(str(ch["id"]))
        if isinstance(had, dict) and had.get("sig") == _sig(ch):
            out[str(ch["id"])] = had

    def never(ch):      # switched off, or its station was set by hand
        return not ch.get("enabled", True) or bool(str((ch.get("guide") or {}).get("plex_key") or "").strip())

    def due(ch):
        had = out.get(str(ch["id"]))
        if never(ch) or (had and (had.get("verdict") == "same" or now - (had.get("at") or 0) < RETRY)):
            return False
        return not xmltv._is_event_channel(config, ch)

    for at, ch in enumerate(channels):
        cid = str(ch["id"])
        if never(ch):
            out.pop(cid, None)
            continue
        if not due(ch):
            continue
        candidates = stations.candidates(ch.get("name"), (ch.get("guide") or {}).get("call_sign") or "")
        try:
            for key in candidates:
                if key not in read:
                    read[key] = read_day(key, day)
        except plexguide.Refused as e:
            left = sum(1 for later in channels[at:] if due(later))
            words = ("1 channel waits" if left == 1 else "%d channels wait" % left) + " for the next refresh"
            if isinstance(e, plexguide.Resting):     # nothing was asked: not a new refusal
                log.info("Plex matching: resting after a refusal; %s", words)
            else:
                log.warning("Plex matching: too many requests; %s", words)
            break
        except plexguide.PlexGuideError as e:
            log.info("Plex matching: %s not judged (%s)", ch.get("name"), e)
            continue
        mine = [p for p in own.get(ch["id"]) or [] if p["stop"] > start and p["start"] < stop]
        verdict, key, share = plexmatch.judge(mine, candidates, read)
        out[cid] = {"verdict": verdict, "key": key, "share": share, "at": now, "sig": _sig(ch),
                    "name": str(ch.get("name") or "")}
        new += verdict == "same"
    return out, new


def status(config):
    """What Settings shows: whether it can work (Plex connected, a region, stations read) and the enabled channels
    by what was found. matched and suggested: [{"id", "name", "station"}]; different, none and waiting (not judged
    yet, or changed since) are counts. A station set by hand counts as matched. Reads nothing from the service."""
    from app.guide import xmltv
    kept = plexguide._read_json(plexguide.stations_path(plexguide.ENRICH))
    kept = kept if isinstance(kept, dict) else {}
    titles = {s.get("id"): ((s.get("names") if isinstance(s.get("names"), list) else [])
                             or [s.get("call_sign") or ""])[0]
              for s in plexguide._kept_stations(kept.get("stations"))}
    results = load()
    # via: which sign-in the guide reads with, "account" (the kept Connect to Plex sign-in), "server" (the Plex
    # server's own, connected before sign-ins were kept) or "" (none).
    via = "account" if plexguide.account_token() else "server" if plexguide.sidecar_token(config) else ""
    out = {"enabled": bool((config.get("plex_guide") or {}).get("enabled")),
           "connected": bool(via), "via": via,
           "region": any(plexguide.COUNTRIES.get(str((r or {}).get("country") or "").upper())
                         and str((r or {}).get("postal") or "").strip()
                         for r in (config.get("gracenote") or {}).get("regions") or []),
           "stations": len(titles), "matched": [], "suggested": [], "different": 0, "none": 0, "waiting": 0}
    for ch in config.get("channels") or []:
        if not isinstance(ch, dict) or ch.get("id") is None or not ch.get("enabled", True):
            continue
        if xmltv._is_event_channel(config, ch):
            continue
        key = station_of(ch, results)
        found = results.get(str(ch["id"])) or {}
        entry = {"id": ch["id"], "name": str(ch.get("name") or "")}
        if key:
            out["matched"].append(dict(entry, station=titles.get(key) or key))
        elif found.get("sig") != _sig(ch):
            out["waiting"] += 1
        elif found.get("verdict") == "unverified" and found.get("key"):
            out["suggested"].append(dict(entry, station=titles.get(found["key"]) or found["key"]))
        elif found.get("verdict") == "different":
            out["different"] += 1
        else:
            out["none"] += 1
    return out


def run(config, now=None):
    """One pass: the region's stations, the channels' own programs, the judging, the results. Returns the number of
    new matches. Does nothing while the setting is off."""
    if not (config.get("plex_guide") or {}).get("enabled") or own_programs is None:
        return 0
    now = plexguide.clock() if now is None else now
    listed = plexguide.region_stations(config, plexguide.token(config), now)
    if not listed:
        return 0
    _day, start, stop = _day_span(now)
    results, new = judge_channels(config, plexmatch.Stations(listed), own_programs(start, stop) or {},
                                  plexguide.read_day, now, load())
    save(results)
    counts = {}
    for found in results.values():
        counts[found.get("verdict")] = counts.get(found.get("verdict"), 0) + 1
    log.info("Plex matching: %d new; %s", new, ", ".join("%d %s" % (n, v) for v, n in sorted(counts.items())))
    return new


def run_later(config):
    """run() in a thread of its own, one at a time; a guide refresh is asked for when it matched something new."""
    global _thread
    if not (config.get("plex_guide") or {}).get("enabled") or own_programs is None:
        return False

    def work():
        try:
            if run(config):
                from app.providers import scheduler
                scheduler.request_guide()
        except Exception:  # noqa: BLE001 - a bonus: never takes anything down
            log.exception("Plex matching failed")

    with _lock:
        if _thread is not None and _thread.is_alive():
            return False
        thread = threading.Thread(target=work, name="plex-matching", daemon=True)
        try:
            thread.start()
        except RuntimeError as e:
            log.warning("Plex matching: no thread: %s", e)
            return False
        _thread = thread
        return True
