"""Plex's guide service (epg.provider.plex.tv) read into an XMLTV file.

A guide source with a `plex` entry ({"lineup": <Plex lineup id>}) is not downloaded: build() writes the XMLTV that
app.guide.xmltv then parses like any other source. The file lists every station of the lineup (so the picker
offers them all, the id is Plex's grid key, the same for one station in every lineup) and has programs only for
the stations coax channels use.

What the service does (measured Dec 8, 2026, private and undocumented, so all of it can change):
  GET /lineups/<id>/channels            needs a Plex token (401 without): token(), the kept sign-in, else the sidecar's
  GET /grid?channelGridKey=K&date=D     one station, one UTC day, no token; there is no form for several
                                        stations or days; about 82 KB, 10 KB compressed; 14 days ahead
Programs carry Plex ids only (no Gracenote, TVDB or IMDb id).

Each station's days are kept in <cache>/plexguide-<source id>/<grid key>.json.gz and asked again only when old:
today after NEAR_AGE, the other days after FAR_AGE. A day that fails or comes back empty keeps what it had, and
the station list falls back on its last copy.

Today first, the future later: build() runs inside the guide refresh and reads only today's days (one read a
station at most), fill() reads the other days afterwards in a thread of its own (fill_later) and, when it stored
any, the guide is rebuilt from what is stored. Reads are PACE apart, one at a time (the service refuses the 251st
grid read within a minute); after a 429 or GIVE_UP failures in a row nothing is asked for REST.
build() raises only when there is nothing to write: no station list at all, or failures and not one program for
any station (the caller then keeps the lineups' previous guide).
"""

import gzip
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

from app import guide

log = logging.getLogger("coax.guide.plexguide")

SERVICE = "https://epg.provider.plex.tv"
TIMEOUT = (10, 30)              # connect, read (seconds)
DAYS_AHEAD = 14                 # as far as the service goes
NEAR_AGE = 6 * 3600             # today is asked again after this
FAR_AGE = 24 * 3600             # every other day after this
PACE = 1 / 3.0                  # seconds between reads: 180 a minute; the service refuses the 251st in a minute
GIVE_UP = 5                     # failures in a row: ask nothing more for REST
REST = 15 * 60                  # after a refusal or GIVE_UP failures (the refusal itself says "Retry-After: 60")
HD = ("720", "1080", "2160", "4k")


class PlexGuideError(RuntimeError):
    """The service refused, failed, or left nothing to write."""


class Refused(PlexGuideError):
    """HTTP 429: too many requests (measured: the 251st read within a minute, "Retry-After: 60", answering again
    10 s later). PACE keeps under it; if it still happens nothing more is asked in that pass."""


class Resting(Refused):
    """Not asked at all: the rest after a refusal is still running. A reader stops as for a refusal, and it is no
    new one."""


# ----------------------------------------------------------------------
# Seams that tests replace
# ----------------------------------------------------------------------

def clock():
    return time.time()


def pause(seconds):
    time.sleep(seconds)


def fetch(path, params=None, token=""):
    """One GET of the service as JSON. Raises PlexGuideError for anything but a 200 with JSON."""
    import requests   # lazy, as in app.guide.xmltv

    headers = {"Accept": "application/json", "X-Plex-Product": "coax", "X-Plex-Client-Identifier": "coax-guide"}
    if token:
        headers["X-Plex-Token"] = token
    try:
        with requests.get(SERVICE + path, params=params, headers=headers, timeout=TIMEOUT) as response:
            if response.status_code == 429:
                raise Refused("HTTP 429")
            if response.status_code != 200:
                raise PlexGuideError("HTTP %d" % response.status_code)
            return response.json()
    except PlexGuideError:
        raise
    except Exception as e:  # noqa: BLE001 - network and JSON errors alike are one failed read
        raise PlexGuideError(type(e).__name__) from None      # never the text: it can carry the address


def sidecar_token(config):
    """The Plex sidecar's own online token, or "" while Plex is not connected. A sidecar that Disconnect took out of
    the account, or could only put aside, still has its token on disk: it is not used again until the next
    Connect."""
    try:
        from app.plexserver import connect
        data_dir = os.path.dirname(guide.cache_dir())      # the marker is in <data>/cache, like everything here
        identity = connect.claimed_identity(config.get("plex"), data_dir)
        return identity.online_token if identity else ""
    except Exception as e:  # noqa: BLE001 - no token only means the station list comes from its last copy
        log.debug("Plex guide: no sidecar token: %s", type(e).__name__)
        return ""


# The Plex sign-in (Connect to Plex, app.guide.plexaccount), kept for the guide: it also works for someone who does
# not run the Plex server. Its token is kept in the cache folder, readable by coax only, and never in config.json:
# it is in no backup, no /api/config answer and no log. Losing it only means signing in again.
def account_path():
    return os.path.join(guide.cache_dir(), "plex-account.json")


def account_token():
    """The signed-in account's token, or "" when nobody signed in."""
    kept = _read_json(account_path())
    return str(kept.get("token") or "") if isinstance(kept, dict) else ""


def save_account(token):
    token = str(token or "")
    if not token or not all(33 <= ord(ch) <= 126 for ch in token):
        # Defense in depth (the Connect poll validates first): a token travels in an
        # Authorization header at every later fetch, so an unusable one is never kept.
        log.warning("Plex guide: refusing to keep an unusable sign-in token")
        return
    path = account_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # a file of its own for each write (two sign-ins may finish at once), made readable by coax only
    handle, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix="plex-account.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w") as out:
            json.dump({"token": str(token)}, out)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def forget_account():
    try:
        os.remove(account_path())
    except FileNotFoundError:
        pass


def token(config):
    """The sign-in the guide reads with: the kept one, else the Plex server's own (a server connected before
    sign-ins were kept needs no new sign-in). "" without either."""
    return account_token() or sidecar_token(config)


# ----------------------------------------------------------------------
# Names and files
# ----------------------------------------------------------------------

def address(plex, wanted, source_id=None):
    """What stands in for the source's URL: the lineup, the stations read from it and how many of their days are
    stored. The search index is rebuilt when it changes, so a station picked a minute ago, or the days a fill just
    brought, are not left out for hours."""
    keys = hashlib.sha1("\n".join(sorted(wanted)).encode("utf-8", "surrogatepass")).hexdigest()[:12]
    stored = 0
    if source_id:
        try:
            stored = sum(len(_load(source_id, key)) for key in _keys(source_id, wanted))
        except (OSError, ValueError):
            stored = 0
    return "plex://%s?stations=%s&days=%d" % (plex.get("lineup"), keys, stored)


def store_dir(source_id):
    return os.path.join(guide.cache_dir(), "plexguide-" + guide.check_id(source_id, "guide source id"))


def stations_path(source_id):
    return store_dir(source_id) + "-stations.json"


def station_file(grid_key):
    return grid_key + ".json.gz"


def _read_json(path, opener=open):
    try:
        with opener(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, EOFError):
        return None


def _write_json(path, data, opener=open):
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-")
    os.close(fd)
    try:
        with opener(tmp, "wt", encoding="utf-8") as f:
            # ensure_ascii: a lone-surrogate string from Plex JSON (\ud800 escapes) would
            # crash a raw UTF-8 write and poison storage forever; escaped, it round-trips
            # and the XML cleaning at write time removes it.
            json.dump(data, f, ensure_ascii=True, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _days(now):
    """The UTC days to hold, in the order they are asked: today first, yesterday (a show still on just after
    midnight UTC started there) last."""
    return [_day(now + n * 86400) for n in range(DAYS_AHEAD + 1)] + [_day(now - 86400)]


# ----------------------------------------------------------------------
# The service's answers, reduced
# ----------------------------------------------------------------------

def _container(answer):
    """The MediaContainer dict of a service answer ({} for any other shape: the service is
    undocumented, a wrong-shaped 200 must degrade to empty, never raise AttributeError)."""
    if not isinstance(answer, dict):
        return {}
    container = answer.get("MediaContainer")
    return container if isinstance(container, dict) else {}


def _dict_items(container, key):
    """The dict items of a container list field ([] for any other shape)."""
    items = container.get(key) if isinstance(container, dict) else None
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _stations(answer):
    """[{"id", "names", "icon"}] from a lineup's channel list."""
    out, seen = [], set()
    for ch in _dict_items(_container(answer), "Channel"):
        key = str(ch.get("gridKey") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        names = []
        for name in (ch.get("title"), ch.get("callSign"), ch.get("affiliateCallSign")):
            name = str(name or "").strip()
            if name and name not in names:
                names.append(name)
        out.append({"id": key, "names": names or [key], "icon": str(ch.get("thumb") or "")})
    return out


def _int(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            return int(float(value))   # float-strings ("2.0") parse like the sibling helpers
        except (TypeError, ValueError, OverflowError):
            return None


def _icon_url(value):
    """A station/programme icon URL: http(s) only, no whitespace/control/surrogate chars."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        return ""
    return value if value.lower().startswith(("http://", "https://")) else ""


def _num(value):
    """A finite stored timestamp (0 for anything else: a corrupt kept file must not crash readers).
    Range-checked BEFORE isfinite: math.isfinite(10**400) itself raises OverflowError."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if not (0 <= value <= 4102444800):
        return 0
    return value if math.isfinite(value) else 0


def _kept_stations(raw):
    """Kept station dicts of usable shape (str id + list names), others dropped."""
    if not isinstance(raw, list):
        return []
    return [s for s in raw if isinstance(s, dict) and isinstance(s.get("id"), str) and s.get("id")
            and isinstance(s.get("names"), list)]


def _programs(answer):
    """One day's airings, each what its <programme> needs."""
    out = []
    for item in _dict_items(_container(answer), "Metadata"):
        show, title = str(item.get("grandparentTitle") or "").strip(), str(item.get("title") or "").strip()
        kind = item.get("type")
        genres = [g.get("tag") for g in _dict_items(item, "Genre") if isinstance(g.get("tag"), str) and g.get("tag")]
        aired = "".join(c for c in str(item.get("originallyAvailableAt") or "")[:10] if c.isdigit())
        year = str(item.get("year") or "")
        icon = item.get("grandparentThumb") or item.get("thumb") or ""
        if not icon:
            for image in _dict_items(item, "Image"):
                if image.get("type") == "coverPoster":
                    icon = image.get("url") or ""
                    break
        base = {
            "title": show or title,
            "sub": title if show and title != show else "",
            "desc": str(item.get("summary") or "").strip(),
            "date": year if kind == "movie" else (aired if len(aired) == 8 else year),
            "genres": (["Movie"] if kind == "movie" else []) + genres,
            "icon": str(icon),
            "season": _int(item.get("parentIndex")) if kind == "episode" else None,
            "episode": _int(item.get("index")) if kind == "episode" else None,
            "rating": str(item.get("contentRating") or ""),
        }
        if not base["title"]:
            continue
        for media in _dict_items(item, "Media"):
            start, stop = _int(media.get("beginsAt")), _int(media.get("endsAt"))
            if start is None or stop is None or stop <= start:
                continue
            out.append(dict(base, start=start, stop=stop, hd=str(media.get("videoResolution") or "").lower() in HD,
                            new=bool(media.get("premiere")), live=bool(media.get("live"))))
    return out


# ----------------------------------------------------------------------
# XMLTV
# ----------------------------------------------------------------------

def _stamp(ts):
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(ts))


_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")


def _clean_xml(value):
    """XML 1.0-forbidden characters removed (incl. lone surrogates from JSON \\ud800 escapes):
    one bad string from Plex's JSON must not make the whole guide file unparsable."""
    return _XML_BAD.sub("", str(value or ""))


def _channel_xml(station):
    elem = ET.Element("channel", {"id": _clean_xml(station["id"])})
    for name in station["names"]:
        ET.SubElement(elem, "display-name").text = _clean_xml(name)
    if _icon_url(station.get("icon")):
        ET.SubElement(elem, "icon", {"src": _clean_xml(_icon_url(station.get("icon")))})
    return elem


def programme_xml(key, p):
    """One stored program as an XMLTV <programme> of channel `key`."""
    elem = ET.Element("programme", {"start": _stamp(p["start"]), "stop": _stamp(p["stop"]), "channel": _clean_xml(key)})
    ET.SubElement(elem, "title").text = _clean_xml(p["title"])
    if p.get("sub"):
        ET.SubElement(elem, "sub-title").text = _clean_xml(p["sub"])
    if p.get("desc"):
        ET.SubElement(elem, "desc").text = _clean_xml(p["desc"])
    if p.get("date"):
        ET.SubElement(elem, "date").text = _clean_xml(p["date"])
    for genre in p.get("genres") or []:
        ET.SubElement(elem, "category").text = _clean_xml(genre)
    if _icon_url(p.get("icon")):
        ET.SubElement(elem, "icon", {"src": _clean_xml(_icon_url(p.get("icon")))})
    season, episode = p.get("season"), p.get("episode")
    if episode is not None and episode > 0:
        has_season = season is not None and season > 0
        ET.SubElement(elem, "episode-num", {"system": "xmltv_ns"}).text = "%s.%d." % (
            season - 1 if has_season else "", episode - 1)
        ET.SubElement(elem, "episode-num", {"system": "onscreen"}).text = (
            "S%02dE%02d" % (season, episode) if has_season else "E%02d" % episode)
    if p.get("hd"):
        ET.SubElement(ET.SubElement(elem, "video"), "quality").text = "HDTV"
    if p.get("new"):
        ET.SubElement(elem, "new")
    if p.get("live"):
        ET.SubElement(elem, "live")
    if p.get("rating"):
        ET.SubElement(ET.SubElement(elem, "rating"), "value").text = _clean_xml(p["rating"])
    return elem


def _write_xmltv(dest_path, stations, programs):
    """programs: {grid key: [program, ...]}. Written beside dest_path and moved into place whole."""
    folder = os.path.dirname(dest_path) or "."
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-plexguide-", suffix=".xml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax">\n')
            for station in stations:
                out.write("  " + ET.tostring(_channel_xml(station), encoding="unicode") + "\n")
            for key in sorted(programs):
                for p in programs[key]:
                    out.write("  " + ET.tostring(programme_xml(key, p), encoding="unicode") + "\n")
            out.write("</tv>\n")
        os.replace(tmp, dest_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ----------------------------------------------------------------------
# The stored days
# ----------------------------------------------------------------------

_store_lock = threading.RLock()     # one day is stored at a time: the refresh and a fill may be on one station
_rest = {}                          # source id -> when it may ask the service again (after a refusal or failures)
_fills = {}                         # source id -> its fill thread
_fills_lock = threading.Lock()


EVERYONE = "*"                      # in _rest: a refusal rests every reader, the service's limit being one for all


def _resting(source_id, now):
    """Whether nothing may be asked now: after a refusal (anyone's), or after this source's failures in a row."""
    return now < max(_rest.get(EVERYONE, 0), _rest.get(source_id, 0) if source_id else 0)


_turn_lock = threading.Lock()
_last_read = [None]                 # when the service was last read, by anyone here: the limit is one for all of them


def _turn():
    """Wait until the service may be read again. Every read goes through here (the refresh, a fill, the matching
    job), so together they stay PACE apart."""
    with _turn_lock:
        if _last_read[0] is not None:
            wait = PACE - (time.monotonic() - _last_read[0])
            if wait > 0:
                pause(wait)
        _last_read[0] = time.monotonic()


def read_day(key, day):
    """One station's programs of one UTC day, straight from the service and not stored (the matching job's reads).
    Raises PlexGuideError."""
    if _resting(None, clock()):
        raise Resting("resting after a refusal")
    _turn()
    try:
        return _programs(fetch("/grid", {"channelGridKey": guide.check_id(key, "Plex grid key"), "date": day}, ""))
    except Refused:
        _rest[EVERYONE] = clock() + REST
        raise


# Gracenote's country codes (every one Settings > Auto-match region offers) as the service takes them. Answered
# when tried, Dec 2026: US, CA, MX, GB, DE, FR, AU. The others are the same standard and untried.
COUNTRIES = {"USA": "US", "CAN": "CA", "MEX": "MX", "PRI": "PR", "GBR": "GB", "IRL": "IE", "DEU": "DE", "FRA": "FR",
             "ESP": "ES", "ITA": "IT", "NLD": "NL", "BEL": "BE", "CHE": "CH", "AUT": "AT", "SWE": "SE", "NOR": "NO",
             "DNK": "DK", "FIN": "FI", "AUS": "AU", "KOR": "KR", "BRA": "BR", "ARG": "AR", "CHL": "CL", "COL": "CO",
             "PER": "PE", "DOM": "DO", "JAM": "JM", "PAN": "PA", "CRI": "CR", "BMU": "BM"}
STATIONS_AGE = 7 * 86400            # the region's station list is read again after this


def _region_list(answer):
    """[{"id", "call_sign", "names"}] of a lineup's channels: the names a channel may go by, not the network it
    carries (every affiliate of a network would otherwise be a candidate for the network's name)."""
    out = []
    for ch in _dict_items(_container(answer), "Channel"):
        key = str(ch.get("gridKey") or "")
        if not key:
            continue
        names = []
        for name in (ch.get("title"), ch.get("shortTitle"), ch.get("enhancedCallSign")):
            name = str(name or "").strip()
            if name and name not in names:
                names.append(name)
        out.append({"id": key, "call_sign": str(ch.get("callSign") or "").strip(), "names": names})
    return out


def region_stations(config, token, now=None):
    """Every station of every Plex lineup of the Auto-match regions, once each, for the matching job. Read with the
    token at most every STATIONS_AGE (or when the regions change) and kept; without a token, or when the service
    fails, the last list. [] when there is none."""
    now = clock() if now is None else now
    regions = []
    for region in ((config.get("gracenote") or {}).get("regions") or []):
        country = COUNTRIES.get(str((region or {}).get("country") or "").upper())
        postal = str((region or {}).get("postal") or "").strip()
        if country and postal and (country, postal) not in regions:
            regions.append((country, postal))
    if not regions:
        return []
    path = stations_path(ENRICH)
    kept = _read_json(path)
    kept = kept if isinstance(kept, dict) else {}
    kept_stations = _kept_stations(kept.get("stations"))
    same = kept.get("regions") == [list(r) for r in regions] and bool(kept_stations)
    if same and (not token or now - _num(kept.get("read_at")) < STATIONS_AGE):
        return kept_stations
    if not token:
        log.info("Plex guide: Plex is not connected, so its stations cannot be read")
        return []
    if _resting(None, now):         # nothing is asked after a refusal: the last list, as when the service fails
        return kept_stations if same else []
    began = time.monotonic()
    try:
        stations = {}
        for country, postal in regions:
            _turn()
            lineups = _dict_items(_container(fetch("/lineups", {"country": country, "postalCode": postal}, token)), "Lineup")
            for lineup in lineups:
                lineup_id = guide.check_id(str(lineup.get("id") or ""), "Plex lineup id")
                _turn()
                for station in _region_list(fetch("/lineups/%s/channels" % lineup_id, None, token)):
                    have = stations.setdefault(station["id"], station)
                    have["names"] += [n for n in station["names"] if n not in have["names"]]
        if not stations:
            raise PlexGuideError("no stations for the region")
    except (PlexGuideError, ValueError) as e:
        if isinstance(e, Refused):
            _rest[EVERYONE] = now + (time.monotonic() - began) + REST    # from the refusal, as in _ask
        log.warning("Plex guide: the region's stations were not read (%s)%s", e,
                    "; using the last list" if same else "")
        return kept_stations if same else []
    found = sorted(stations.values(), key=lambda s: s["id"])
    _write_json(path, {"regions": [list(r) for r in regions], "read_at": now, "stations": found})
    return found


def _keys(source_id, wanted):
    keys = []
    for key in sorted(set(wanted)):
        try:
            keys.append(guide.check_id(key, "Plex grid key"))
        except ValueError:
            log.warning("Plex guide %s: %r is not a station id; skipped", source_id, key)
    return keys


def _load(source_id, key):
    """{day: {"read_at", "programs"}} of one station, {} when nothing is stored. Kept shapes
    are normalized here (the one read path): a corrupt kept file must degrade to empty days,
    never crash store_day/_todo/_read_today with AttributeError/TypeError."""
    kept = _read_json(os.path.join(store_dir(source_id), station_file(key)), gzip.open)
    days = kept.get("days") if isinstance(kept, dict) else None
    if not isinstance(days, dict):
        return {}
    out = {}
    for day, have in days.items():
        if not isinstance(have, dict):
            continue
        programs = have.get("programs")
        out[day] = {"read_at": _num(have.get("read_at")),
                    "programs": [_clean_program(p) for p in programs if _clean_program(p) is not None]
                    if isinstance(programs, list) else []}
    return out


def _clean_program(p):
    """One kept program, normalized to what programme_xml requires (str title, sane finite
    start<stop in gmtime range, int-or-None season/episode, list-of-str genres) or None to drop.
    A corrupt kept entry must degrade away here, never crash build() on every refresh."""
    if not isinstance(p, dict) or not isinstance(p.get("title"), str):
        return None
    start, stop = p.get("start"), p.get("stop")
    if isinstance(start, bool) or isinstance(stop, bool) \
            or not isinstance(start, (int, float)) or not isinstance(stop, (int, float)) \
            or not (0 <= start < stop <= 4102444800) \
            or not math.isfinite(start) or not math.isfinite(stop):
        return None
    out = dict(p)
    out["start"], out["stop"] = start, stop
    for key in ("sub", "desc", "date", "icon", "rating"):
        if not isinstance(out.get(key), str):
            out[key] = str(out.get(key) or "")
    out["icon"] = _icon_url(out.get("icon"))
    genres = out.get("genres")
    _gout, _gseen = [], set()
    if isinstance(genres, list):
        for g in genres:
            if isinstance(g, str) and g.strip() and g.strip().lower() not in _gseen:
                _gseen.add(g.strip().lower())
                _gout.append(g.strip())
    out["genres"] = _gout[:8]
    for key in ("season", "episode"):
        _v = None if out.get(key) is None else _int(out.get(key))
        out[key] = _v if _v is not None and abs(_v) <= 10 ** 6 else None
    return out


def _save(source_id, key, days):
    _write_json(os.path.join(store_dir(source_id), station_file(key)), {"days": days}, gzip.open)


def store_day(source_id, key, day, programs, now):
    """Keep one day of one station. An empty answer for a day that had programs is taken as a hiccup: they stay."""
    with _store_lock:
        days = _load(source_id, key)
        have = days.get(day)
        have = have if isinstance(have, dict) else {}
        days[day] = {"read_at": now, "programs": programs or have.get("programs") or []}
        _save(source_id, key, days)


def _prune(source_id, keys, days):
    """Drop the days outside the window and the files of stations no longer wanted."""
    folder = store_dir(source_id)
    with _store_lock:
        for key in keys:
            stored = _load(source_id, key)
            kept = {day: stored[day] for day in days if day in stored}
            if len(kept) != len(stored):
                _save(source_id, key, kept)
        if os.path.isdir(folder):
            keep = {station_file(key) for key in keys}
            for name in os.listdir(folder):
                if name not in keep:
                    try:
                        os.unlink(os.path.join(folder, name))
                    except OSError:
                        pass


def _todo(source_id, keys, now, today_only=False):
    """The (station, day) reads that are due: never read, or read longer ago than the day's age allows. Today
    first, then day by day."""
    days = _days(now)
    today = days[0]
    with _store_lock:
        stores = {key: _load(source_id, key) for key in keys}

    def stale(key, day):
        have = stores[key].get(day)
        if not isinstance(have, dict):
            return True
        return now - _num(have.get("read_at")) > (NEAR_AGE if day == today else FAR_AGE)

    return [(key, day) for day in (days[:1] if today_only else days) for key in keys if stale(key, day)]


def _ask(source_id, tasks, now):
    """Read and store the tasks, PACE apart. Returns (asked, failed, stored). A 429 or GIVE_UP failures in a row
    end it and nothing is asked for REST: a guard that asks again at once would be refused again."""
    asked = failed = stored = row = 0
    if not tasks or _resting(source_id, now):
        return asked, failed, stored
    began = time.monotonic()        # a long fill runs for minutes: a rest counts from the refusal, not from `now`
    for key, day in tasks:
        if _resting(None, now):     # another reader was refused while this one was reading
            log.info("Plex guide %s: stopped after %d of %d reads: another reader was refused", source_id, asked,
                     len(tasks))
            break
        _turn()
        asked += 1
        try:
            programs = _programs(fetch("/grid", {"channelGridKey": key, "date": day}, ""))
        except PlexGuideError as e:
            failed += 1
            row += 1
            refused = isinstance(e, Refused)
            if refused or row >= GIVE_UP:
                _rest[EVERYONE if refused else source_id] = now + (time.monotonic() - began) + REST
                log.warning("Plex guide %s: %s after %d reads; asking no more for %d minutes", source_id,
                            "too many requests" if refused else "%d reads failed in a row (last: %s)" % (row, e),
                            asked, REST // 60)
                break
            continue
        row = 0
        store_day(source_id, key, day, programs, now)
        stored += 1
    return asked, failed, stored


# ----------------------------------------------------------------------
# build (inside the guide refresh: today) and fill (afterwards: the other days)
# ----------------------------------------------------------------------

def _station_list(source_id, lineup, token):
    """The lineup's stations from the service, else their last copy. Raises when there is neither."""
    path, why = stations_path(source_id), "Plex is not connected"
    if token:
        try:
            stations = _stations(fetch("/lineups/%s/channels" % lineup, None, token))
            if stations:
                _write_json(path, {"lineup": lineup, "stations": stations})
                return stations
            why = "the lineup has no stations"
        except PlexGuideError as e:
            why = str(e)
    kept = _read_json(path)
    kept_stations = _kept_stations(kept.get("stations")) if isinstance(kept, dict) else []
    if isinstance(kept, dict) and kept.get("lineup") == lineup and kept_stations:
        log.warning("Plex guide %s: station list not read (%s); using the last one", source_id, why)
        return kept_stations
    raise PlexGuideError("the Plex lineup's stations could not be read: %s" % why)


def _read_today(source_id, wanted, now):
    """Read today's due days of the wanted grid keys and return (keys, {key: stored programs in time order}, asked,
    failed). Only today is read here, so a guide refresh waits for one read a station at most."""
    keys = _keys(source_id, wanted)
    _prune(source_id, keys, _days(now))
    asked, failed, _ = _ask(source_id, _todo(source_id, keys, now, today_only=True), now)
    programs = {}
    for key in keys:
        with _store_lock:
            days = _load(source_id, key)
        if not isinstance(days, dict):
            days = {}
        by_start = {}
        for day in sorted(days):
            day_data = days.get(day)
            plist = day_data.get("programs") if isinstance(day_data, dict) else None
            if not isinstance(plist, list):
                continue
            for p in plist:
                if isinstance(p, dict) and isinstance(p.get("start"), (int, float)) \
                        and not isinstance(p.get("start"), bool) and math.isfinite(p["start"]) \
                        and isinstance(p.get("stop"), (int, float)) \
                        and not isinstance(p.get("stop"), bool) and math.isfinite(p["stop"]):
                    by_start.setdefault(p["start"], p)
        programs[key] = [by_start[start] for start in sorted(by_start)]
    return keys, programs, asked, failed


def build(dest_path, source, wanted, token="", now=None):
    """Write the source's XMLTV to dest_path: every station of its lineup, and the stored programs of the wanted
    grid keys. Returns the number of days still to read, which fill() does afterwards."""
    now = clock() if now is None else now
    source_id, lineup = str(source.get("id") or ""), str((source.get("plex") or {}).get("lineup") or "")
    guide.check_id(lineup, "Plex lineup id")
    if source_id == ENRICH:     # the plex_guide fill keeps its stations under this id: each would delete the other's
        raise PlexGuideError('a Plex guide source cannot have the id "%s"; give it another id' % ENRICH)
    stations = _station_list(source_id, lineup, token)
    keys, programs, asked, failed = _read_today(source_id, wanted, now)
    total = sum(len(found) for found in programs.values())
    if failed and not total:
        raise PlexGuideError("no program could be read (%d of %d reads failed)" % (failed, asked))
    if not total and _resting(source_id, now) and _todo(source_id, keys, now, today_only=True):
        # today was not asked for and nothing is stored: that is a guide put off, not an empty one
        raise PlexGuideError("no program is stored and Plex's guide is not asked for a while after its last failure")
    _write_xmltv(dest_path, stations, programs)
    left = len(_todo(source_id, keys, now))
    log.log(logging.WARNING if failed else logging.INFO,
            "Plex guide %s: %d stations, %d programs; %d days read, %d failed, %d left for later",
            source_id, len(keys), total, asked - failed, failed, left)
    return left


ENRICH = "plex"     # the store of the stations read as an enrichment (the plex_guide setting), not as a source


def listings(wanted, now=None):
    """({grid key: programs in time order}, days still to read) for the stations the guide refresh fills in from
    Plex. No station list and no token: a grid read needs neither. Never raises for the service: a station it
    could not read simply has what is stored, or nothing."""
    now = clock() if now is None else now
    keys, found, asked, failed = _read_today(ENRICH, wanted, now)
    left = len(_todo(ENRICH, keys, now))
    log.log(logging.WARNING if failed else logging.INFO,
            "Plex guide: %d stations filled in, %d programs; %d days read, %d failed, %d left for later",
            len(keys), sum(len(p) for p in found.values()), asked - failed, failed, left)
    return found, left


def fill(source, wanted, now=None):
    """Read every day that is due for the wanted grid keys, nearest first. Returns how many days it stored."""
    now = clock() if now is None else now
    source_id = str(source.get("id") or "")
    keys = _keys(source_id, wanted)
    asked, failed, stored = _ask(source_id, _todo(source_id, keys, now), now)
    if asked:
        log.log(logging.WARNING if failed else logging.INFO, "Plex guide %s: fill read %d days, %d failed",
                source_id, stored, failed)
    return stored


def fill_later(source, wanted, done):
    """Run fill() in a thread of its own, one at a time for a source, and call done(source id) when it stored
    something (the caller then has the guide rebuilt). False when one is already running or no thread starts."""
    source_id = str(source.get("id") or "")

    def run():
        try:
            if fill(source, wanted):
                done(source_id)
        except Exception:  # noqa: BLE001 - a fill never takes anything down with it
            log.exception("Plex guide %s: fill failed", source_id)

    with _fills_lock:
        running = _fills.get(source_id)
        if running is not None and running.is_alive():
            return False
        thread = threading.Thread(target=run, name="plexguide-fill-" + source_id, daemon=True)
        try:
            thread.start()
        except RuntimeError as e:
            log.warning("Plex guide %s: no thread for the fill: %s", source_id, e)
            return False
        _fills[source_id] = thread
        return True


def wait_for_fill(source_id, timeout=None):
    """Wait for the source's fill, if one runs. True when none is running afterwards."""
    with _fills_lock:
        thread = _fills.get(source_id)
    if thread is None:
        return True
    thread.join(timeout)
    return not thread.is_alive()
