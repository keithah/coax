"""Gracenote's free listings grid (what zap2it became) as guide data, by Gracenote station id (Settings > Guide).

The user adds lineups by country and postal code (USA and CAN, the site's only two). A channel with a station that got
no programs from any other guide takes the programs of that station in the first lineup that carries it.

Refreshes read only what is stored in <cache>/zap2it-<lineup>.json; fill() downloads in a thread of its own, 14 days
in 6-hour requests, one at a time and paced, twice a day, and at once when a channel gets a station the lineup
carries. A failed run keeps the last good listings and is tried again after an hour.

The request and the XMLTV mapping come from pyzap2xml 4e50ce3 by nwgh (CC0; itself from jef/zap2xml, MIT). The lineup
finder and the categories come from daniel-widrick/zap2it-GuideScraping (MIT). See THIRD_PARTY_NOTICES.md.

shortcut: the Guide page's search does not include these programs (nor does it Plex's fill); index them if asked.
"""

import calendar
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from app import guide
from app.providers import net

log = logging.getLogger("coax.guide.zap2it")

BASE = "https://tvlistings.gracenote.com"
# A browser's, as the sources of this port send one; the site is a web page's API.
AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:152.0) Gecko/20100101 Firefox/152.0"
COUNTRIES = ("USA", "CAN")
DAYS = 14
CHUNK = 6 * 3600            # the most the grid gives in one request
PACE = 1.0                  # seconds between requests
BACKOFF = (30, 60, 120)     # waits after a 429, then the run ends
STALE = 12 * 3600           # a lineup is downloaded again after this
RETRY = 3600                # and after a failed run, not before this
TIMEOUT = 30
OVERALL = 120       # a whole answer; TIMEOUT only bounds one read


class Zap2itError(Exception):
    pass


def clock():                # tests replace clock, pause and fetch
    return time.time()


def pause(seconds):
    time.sleep(seconds)


def fetch(path, params=None, backoff=BACKOFF, timeout=TIMEOUT):
    """One GET of the site as JSON."""
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for wait in backoff + (None,):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT}),
                                        timeout=timeout) as response:
                return json.loads(net.read_within(response, OVERALL, "listings site"))
        except urllib.error.HTTPError as e:
            if e.code != 429 or wait is None:
                raise Zap2itError("the listings site answered HTTP %d" % e.code) from None
            pause(wait)
        except (OSError, ValueError) as e:
            raise Zap2itError("the listings site could not be read (%s)" % type(e).__name__) from None


def clean_postal(country, postal):
    """The postal code as the site takes it, or "" when it is none of the country's."""
    postal = re.sub(r"\s+", "", str(postal or "")).upper()
    pattern = {"USA": r"[0-9]{5}", "CAN": r"[A-Z][0-9][A-Z]([0-9][A-Z][0-9])?"}.get(country)
    return postal if pattern and re.fullmatch(pattern, postal) else ""


def providers(country, postal):
    """The lineups (cable, satellite, antenna) of a place."""
    postal = clean_postal(country, postal)
    if not postal:
        raise ValueError("give a country (USA or CAN) and its postal code")
    # Someone is waiting at the button: no backoff, a short timeout.
    data = fetch("/gapzap_webapi/api/Providers/getPostalCodeProviders/%s/%s/gapzap/en-us" % (country, postal),
                 backoff=(), timeout=15)
    if not isinstance(data, dict) or not isinstance(data.get("Providers"), list):
        raise Zap2itError("the listings site answered unexpectedly")
    def _sid(v):
        return str(v) if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v) else ""

    out = []
    for p in data["Providers"]:
        if isinstance(p, dict) and _sid(p.get("headendId")) and _sid(p.get("lineupId")):
            out.append({"country": country, "postal": postal, "headend": _sid(p["headendId"]),
                        "lineup": _sid(p["lineupId"]), "device": _sid(p.get("device")),
                        "name": " - ".join(p[k] for k in ("name", "location") if isinstance(p.get(k), str) and p.get(k))
                        or _sid(p["lineupId"]),
                        "type": p.get("type") if isinstance(p.get("type"), str) else ""})
    return out


def lineups(config):
    return (config.get("zap2it") or {}).get("lineups") or []


def key_of(lineup):
    if not isinstance(lineup, dict):
        return ""
    return "|".join(str(lineup.get(k) or "") if isinstance(lineup.get(k), (str, int))
                    and not isinstance(lineup.get(k), bool) else ""
                    for k in ("country", "postal", "headend", "lineup", "device"))


def path_of(lineup):
    key = key_of(lineup)
    return os.path.join(guide.cache_dir(), "zap2it-%s.json" % hashlib.sha1(key.encode("utf-8")).hexdigest()[:16])


def load(lineup):
    try:
        with open(path_of(lineup), encoding="utf-8") as f:
            kept = json.load(f)
        return kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(lineup, data):
    path = path_of(lineup)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-zap-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def wanted_stations(config):
    """The stations of the enabled channels in the enabled lineups."""
    listed = {str(c) for lu in config.get("lineups") or [] if isinstance(lu, dict)
              and lu.get("enabled", True) is not False
              for c in (lu.get("channels") if isinstance(lu.get("channels"), list) else [])}
    out = set()
    for ch in config.get("channels") or []:
        if not isinstance(ch, dict):
            continue
        _guide = ch.get("guide") if isinstance(ch.get("guide"), dict) else {}
        station = str(_guide.get("station_id") or "").strip()
        if station and ch.get("enabled", True) and str(ch.get("id")) in listed:
            out.add(station)
    return out


def _due(kept, wanted, now):
    def _ts(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 4102444800 else 0

    def _strs(v):
        return set(x for x in v if isinstance(x, str)) if isinstance(v, list) else set()

    if kept.get("error"):
        return now - _ts(kept.get("tried")) >= RETRY
    # a new station counts only when this lineup carries it: else every channel edit would download every lineup
    new = wanted - _strs(kept.get("stations"))
    if kept.get("carries") is not None:
        new &= _strs(kept.get("carries"))
    return now - _ts(kept.get("at")) >= STALE or bool(new)


def download(lineup, wanted, zone, now, carries):
    """The wanted stations' programs for DAYS from now: ({station: [event]}, the error that cut it short or "", the time
    it got to). Every station the lineup lists is added to the set carries. Raises Zap2itError when not even the first
    day came."""
    found, seen = {}, set()
    start = int(now) - int(now) % 3600
    for n in range(DAYS * 24 * 3600 // CHUNK):
        if n:
            pause(PACE)
        try:
            data = fetch("/api/grid", {
                "lineupId": lineup["lineup"], "headendId": lineup["headend"], "device": lineup.get("device") or "X",
                "country": lineup["country"], "postalCode": lineup["postal"], "timezone": zone,
                "time": start + n * CHUNK, "timespan": CHUNK // 3600, "isOverride": "true", "pref": "16,128",
                "aid": "orbebb", "languagecode": "en-us", "userId": "-"})
        except Zap2itError as e:
            if n * CHUNK < 86400:
                raise
            return found, str(e), start + n * CHUNK
        if not isinstance(data, dict) or not isinstance(data.get("channels"), list):
            # An error-shaped answer (HTTP 200 with an error object) is a failed chunk, not an empty grid:
            # returning empty here would replace the cached listings with nothing (PR #44 review).
            if n * CHUNK < 86400:
                raise Zap2itError("the listings site answered unexpectedly")
            return found, "the listings site answered unexpectedly", start + n * CHUNK
        for channel in data["channels"]:
            if not isinstance(channel, dict):
                continue
            station = str(channel.get("channelId") or "")
            carries.add(station)
            if station not in wanted:
                continue
            for event in (channel.get("events") if isinstance(channel.get("events"), list) else []):
                if not isinstance(event, dict):
                    continue
                at = (station, str(event.get("startTime") or ""))     # an airing across two requests comes twice
                if at not in seen:
                    seen.add(at)
                    found.setdefault(station, []).append(_slim(event))
    return found, "", start + DAYS * 24 * 3600


def _later(found, kept, wanted, since):
    """A run cut short adds nothing past `since`: the last good file's later events stay — except one a fresh
    airing overlaps (a fresh 05:30-06:30 with a 06:00 cutoff must not sit beside the cached 06:00-07:00; an
    airing starting exactly when the fresh one ends is kept)."""
    def span(e):
        return _epoch(e.get("startTime")), _epoch(e.get("endTime"))
    _kept_found = kept.get("found") if isinstance(kept, dict) else None
    for station, events in (_kept_found if isinstance(_kept_found, dict) else {}).items():
        if station not in wanted or not isinstance(events, list):
            continue
        have = {e.get("startTime") for e in found.get(station, ()) if isinstance(e, dict)}
        fresh = [span(e) for e in found.get(station, ()) if isinstance(e, dict)]
        more = []
        for e in events:
            if not isinstance(e, dict):
                continue
            if e.get("startTime") in have or (_epoch(e.get("startTime")) or 0) < since:
                continue
            start, stop = span(e)
            if start is not None and any(fs is not None and fe is not None and start < fe and fs < (stop or start)
                                         for fs, fe in fresh):
                continue   # overlaps a fresh airing: the fresh copy wins
            more.append(e)
        if more:
            found.setdefault(station, []).extend(more)


def _slim(event):
    """The fields programme_xml reads: every lineup file is loaded whole at each refresh."""
    if not isinstance(event, dict):
        return {"program": {}}
    out = {k: event[k] for k in ("startTime", "endTime", "flag", "tags", "filter", "rating", "thumbnail")
           if event.get(k)}
    program = event.get("program") if isinstance(event.get("program"), dict) else {}
    out["program"] = {k: program[k] for k in ("title", "episodeTitle", "shortDesc", "season", "episode", "id")
                      if program.get(k)}
    return out


def fill(config):
    """Download the lineups that are due. True when one stored new programs."""
    from app import tz
    wanted = wanted_stations(config)
    if not wanted:
        return False
    stored = False
    for lineup in lineups(config):
        if not isinstance(lineup, dict):
            continue
        now = clock()
        kept = load(lineup)
        if not _due(kept, wanted, now):
            continue
        carries = set()
        try:
            found, error, got_to = download(lineup, wanted, tz.effective(config)[0], now, carries)
        except Zap2itError as e:
            log.warning("zap2it %s: %s; kept the last listings", lineup.get("name"), e)
            _save(lineup, dict(kept, tried=now, error=str(e)))
            continue
        if not found and (kept.get("found") or {}):
            # every chunk answered, with no channel in any: an empty answer never replaces good listings
            log.warning("zap2it %s: the listings site answered with no channels; kept the last listings",
                        lineup.get("name"))
            _save(lineup, dict(kept, tried=now, error="the listings site answered with no channels"))
            continue
        if error:
            _later(found, kept, wanted, got_to)
        log.info("zap2it %s: %d of %d stations%s", lineup.get("name"), len(found), len(wanted),
                 "; cut short: " + error if error else "")
        _save(lineup, {"at": now, "tried": now, "error": error, "stations": sorted(wanted), "carries": sorted(carries),
                       "found": found})
        stored = True
    return stored


_lock = threading.Lock()
_thread = None
_next = None        # (config, done) asked for while a fill ran: it goes next


def fill_later(config, done):
    """fill() in a thread of its own, one at a time; done() when it stored something. Asked while one runs, the newest
    config is filled after it."""
    global _thread, _next
    if not lineups(config):
        return False

    def run(job):
        global _thread, _next
        while job:
            try:
                if fill(job[0]):
                    job[1]()
            except Exception:  # noqa: BLE001 - a bonus: never takes anything down
                log.exception("zap2it fill failed")
            with _lock:
                job, _next = _next, None
                if not job:
                    _thread = None

    with _lock:
        if _thread is not None:
            _next = (config, done)
            return False
        thread = threading.Thread(target=run, args=((config, done),), name="zap2it-fill", daemon=True)
        try:
            thread.start()
        except RuntimeError as e:
            log.warning("zap2it: no thread: %s", e)
            return False
        _thread = thread
        return True


def listings(config, now=None):
    """{station id: [event]} from what is stored, events not yet ended; the first lineup with a station gives it."""
    now = clock() if now is None else now
    out = {}
    for lineup in lineups(config):
        if not isinstance(lineup, dict):
            continue
        _kept = load(lineup)
        _found = _kept.get("found") if isinstance(_kept, dict) else None
        for station, events in (_found if isinstance(_found, dict) else {}).items():
            if station not in out and isinstance(events, list):
                left = [e for e in events if isinstance(e, dict) and (_epoch(e.get("endTime")) or 0) > now]
                if left:
                    out[station] = left
    return out


def status(config):
    """What Settings shows for each lineup."""
    out = []
    for lineup in lineups(config):
        if not isinstance(lineup, dict):
            continue
        kept = load(lineup)
        _found = kept.get("found") if isinstance(kept, dict) else None
        out.append({"key": key_of(lineup), "name": lineup.get("name") or lineup.get("lineup"), "read_at": kept.get("at"),
                    "stations": len(_found) if isinstance(_found, dict) else 0, "error": kept.get("error") or ""})
    return {"lineups": out, "wanted": len(wanted_stations(config))}


def _epoch(text):
    try:
        return calendar.timegm(time.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def _stamp(text):
    at = _epoch(text)
    return None if at is None else time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(at))


def _image(thumb):
    if not isinstance(thumb, str):
        return ""
    thumb = thumb.strip()
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in thumb):
        return ""
    if thumb.lower().startswith(("http://", "https://")):
        return thumb
    if thumb.startswith("//"):
        return "https:" + thumb
    if "://" in thumb or thumb.lower().startswith(("http:", "https:")):
        return ""   # a junk scheme (http:javascript:…, httpxyz://…) is not a bare asset id
    return "https://zpmc.tmsimg.com/assets/%s.jpg" % thumb


def _season_int(value):
    """A season/episode number as a safe int (0 for junk/bool/inf/huge): grid JSON is untrusted."""
    if isinstance(value, bool):
        return 0
    try:
        got = int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            got = int(float(value))
        except (TypeError, ValueError, OverflowError):
            return 0
    return got if abs(got) <= 10 ** 6 else 0


def programme_xml(event):
    """One grid event as an XMLTV <programme> (the caller sets its channel), or None without times or a title."""
    if not isinstance(event, dict):
        return None
    start, stop = _stamp(event.get("startTime")), _stamp(event.get("endTime"))
    program = event.get("program") if isinstance(event.get("program"), dict) else {}
    if not start or not stop or not program.get("title"):
        return None
    out = ET.Element("programme", {"start": start, "stop": stop, "channel": ""})

    def add(tag, text=None, attrs=None):
        child = ET.SubElement(out, tag, attrs or {})
        if text is not None:
            child.text = _clean(text)
        return child

    add("title", program["title"])
    if program.get("episodeTitle"):
        add("sub-title", program["episodeTitle"])
    if program.get("shortDesc"):
        add("desc", program["shortDesc"])
    _filters = event.get("filter") if isinstance(event.get("filter"), list) else []
    _seen_cats = set()
    for name in _filters:
        if len(_seen_cats) >= 8:
            break
        if not isinstance(name, str):
            continue
        _cat = name.replace("filter-", "").strip()
        if _cat and _cat.lower() not in _seen_cats:
            _seen_cats.add(_cat.lower())
            add("category", _cat)
    if event.get("thumbnail"):
        src = _image(str(event["thumbnail"]))
        if src and not _XML_BAD.search(src):   # an attribute is not cleaned like text: drop the icon whole instead
            add("icon", attrs={"src": src})
    season, episode = _season_int(program.get("season")), _season_int(program.get("episode"))
    if season > 0 and episode > 0:
        add("episode-num", "S%02dE%02d" % (season, episode), {"system": "onscreen"})
        add("episode-num", "%d . %d . " % (season - 1, episode - 1), {"system": "xmltv_ns"})
    if program.get("id"):
        add("episode-num", program["id"], {"system": "dd_progid"})
    flags = event.get("flag") if isinstance(event.get("flag"), list) else []
    tags = event.get("tags") if isinstance(event.get("tags"), list) else []
    if "Stereo" in tags:
        ET.SubElement(add("audio"), "stereo").text = "stereo"
    if "New" not in flags and "Live" not in flags:
        add("previously-shown")
    # <live> is not in the XMLTV DTD; players read it, and coax's Plex guide writes it too
    for flag, tag in (("Premiere", "premiere"), ("Finale", "last-chance"), ("New", "new"), ("Live", "live")):
        if flag in flags:
            add(tag)
    if "CC" in tags:
        add("subtitles", attrs={"type": "teletext"})
    if event.get("rating"):
        system = "VCHIP" if str(event["rating"]).startswith("TV") else "MPAA"
        ET.SubElement(add("rating", attrs={"system": system}), "value").text = _clean(event["rating"])
    return out


_XML_BAD = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _clean(text):
    return _XML_BAD.sub("", str(text))