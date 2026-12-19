"""Gracenote station lookup and matching through a Channels DVR server.

Channels DVR exposes Gracenote (TMS) data:
  GET {cdvr}/tms/stations/{query}             search stations by name or call sign
  GET {cdvr}/tms/lineups/{country}/{postal}   real TV lineups for a place
  GET {cdvr}/dvr/guide/stations/{lineup_id}   stations carried by one lineup

The matching rules are ported from reference/m3u_editor_stationid_matcher.py and
reference/dispatcharr_stationid_matcher.py and keep their strictness:
  * A candidate is only "matched" (safe for one-click apply) when it is exact and
    unique within the user's lineups: an explicit call sign such as "(WABC)" or
    "KTLA-DT", or a channel name equal to the Gracenote name or call sign after
    removing feed words like HD/East/Channel.
  * Stations found Gracenote-wide (outside the lineups for the chosen countries)
    are offered as suggestions but never marked "matched".
  * Everything else is "review" or "unmatched".

suggest() returns:
  {"status": "matched" | "review" | "unmatched",
   "reason": "...",
   "best": candidate | None,          set only when status is "matched"
   "candidates": [candidate, ...]}    ranked, best first
where a candidate is:
  {"station_id", "call_sign", "name", "type", "affiliate", "logo", "lineups": [...],
   "countries": [...], "outside": bool, "confidence": 0..1, "reason": "..."}
"""

import concurrent.futures
import difflib
import functools
import json
import logging
import os
import re
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from app import guide

log = logging.getLogger("coax.guide.gracenote")

TIMEOUT = 20
INDEX_MAX_AGE = 7 * 24 * 3600   # rebuild cached lineup indexes weekly
GOOD_LOCAL = 0.8                # below this, also look Gracenote-wide
SUGGEST_THRESHOLD = 0.45

MATCHED, REVIEW, UNMATCHED, ERROR = "matched", "review", "unmatched", "error"


class GracenoteError(RuntimeError):
    """Channels DVR answered with an error or unusable data."""


class GracenoteUnreachable(GracenoteError):
    """The Channels DVR server could not be reached at all."""


# ----------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------

def _get_json(url, timeout=TIMEOUT):
    """GET a JSON document. Tests replace this function."""
    from app.providers.net import read_within
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = read_within(response, timeout, "Channels DVR JSON", limit=16 << 20).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = e.read(4096).decode("utf-8", "replace")[:200] if e.fp else ""
        raise GracenoteError(f"HTTP {e.code} from Channels DVR: {detail}".strip()) from None
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise GracenoteUnreachable(f"Channels DVR not reachable: {reason}") from None
    try:
        return json.loads(body) if body.strip() else None
    except ValueError:
        raise GracenoteError("Channels DVR returned something that is not JSON") from None


def _base(cdvr_url):
    return (cdvr_url or "").strip().rstrip("/")


def clean_query(term):
    """Gracenote answers HTTP 503 to "&" and to non-ASCII characters."""
    term = (term or "").replace("&", " and ")
    term = unicodedata.normalize("NFKD", term).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", term).strip()


def _station(raw, outside=False):
    """Normalize one station record from Channels DVR."""
    if not isinstance(raw, dict):
        raw = {}

    def _s(k):
        v = raw.get(k)
        return v if isinstance(v, str) else ""

    image = raw.get("preferredImage") if isinstance(raw.get("preferredImage"), dict) else {}
    return {
        "station_id": str(raw.get("stationId") or "") if isinstance(raw.get("stationId"), (str, int)) \
            and not isinstance(raw.get("stationId"), bool) else "",
        "call_sign": _s("callSign"),
        "name": _s("name"),
        "type": _s("type"),
        "affiliate": _s("affiliateCallSign"),
        "langs": [l for l in (raw.get("bcastLangs") if isinstance(raw.get("bcastLangs"), list) else [])
                  if isinstance(l, str)],
        "logo": image.get("uri").strip() if isinstance(image.get("uri"), str)
        and image.get("uri").strip().lower().startswith(("http://", "https://"))
        and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF
                    for c in image.get("uri").strip()) else "",
        "lineups": [],
        "countries": [],
        "outside": outside,
    }


def search(cdvr_url, query):
    """Gracenote-wide station search. Returns normalized station dicts.

    Gracenote returns only about 10 stations per search, and a quoted phrase misses names that differ
    in punctuation ("Hip-Hop" vs "Hip Hop"), so the plain words, the quoted phrase and the run-together
    form ("GustoTV") are each searched and merged, plain words first."""
    term = clean_query(query)
    base = _base(cdvr_url)
    if not term or not base:
        return []
    forms = [term, f'"{term}"']
    compact = re.sub(r"[^A-Za-z0-9]", "", term)
    if " " in term and len(compact) >= 4 and len(term.split()) <= 3:
        forms.append(compact)
    seen, out, failed = set(), [], None
    for form in forms:
        try:
            result = _get_json(f"{base}/tms/stations/{urllib.parse.quote(form, safe='')}")
        except GracenoteUnreachable:
            raise
        except GracenoteError as e:      # one form failing does not lose the others
            failed = e
            continue
        for r in (result if isinstance(result, list) else []):
            if isinstance(r, dict):
                _st = _station(r, outside=True)
                if _st["station_id"] and _st["station_id"] not in seen:
                    seen.add(_st["station_id"])
                    out.append(_st)
    if not out and failed is not None:
        raise failed
    return out


# ----------------------------------------------------------------------
# Lineup index (country / postal code restriction)
# ----------------------------------------------------------------------

def build_index(cdvr_url, country, postal):
    """All stations carried in the real lineups for one country and postal code."""
    base = _base(cdvr_url)
    try:
        lineups = _get_json(f"{base}/tms/lineups/{country}/{urllib.parse.quote(postal)}")
    except GracenoteUnreachable:
        raise
    except GracenoteError as e:
        if "1005" in str(e) or "invalid_lineup" in str(e):
            raise GracenoteError(f"Gracenote does not recognize postal code '{postal}' for "
                                 f"{country}. UK uses the outward code only, e.g. SW1A.") from None
        raise
    if not isinstance(lineups, list) or not lineups:
        raise GracenoteError(f"Gracenote returned no lineups for {country} {postal}. "
                             "Check the postal code (UK uses the outward code only, e.g. SW1A).")
    stations = {}
    for lineup in lineups:
        if not isinstance(lineup, dict):
            continue
        _lid = lineup.get("lineupId")
        lineup_id = str(_lid) if isinstance(_lid, (str, int)) and not isinstance(_lid, bool) and str(_lid) else ""
        if not lineup_id:
            continue
        label = f"{lineup.get('name') or lineup_id} {lineup.get('location') or ''}".strip()
        try:
            carried = _get_json(f"{base}/dvr/guide/stations/{urllib.parse.quote(lineup_id)}") or []
        except GracenoteUnreachable:
            raise   # server went away; stop instead of timing out on every lineup
        except GracenoteError as e:
            log.warning("Skipping lineup %s: %s", lineup_id, e)
            continue
        for raw in carried if isinstance(carried, list) else []:
            if not isinstance(raw, dict):
                continue
            _st = _station(raw)
            if not _st["station_id"]:
                continue
            st = stations.setdefault(_st["station_id"], _st)
            if label not in st["lineups"]:
                st["lineups"].append(label)

    # Cable and satellite lineups carry no station names; look them up by call sign.
    calls = sorted({s["call_sign"] for s in stations.values() if s["call_sign"] and not s["name"]})

    def lookup(call):
        try:
            return search(base, call)
        except GracenoteUnreachable:
            raise
        except GracenoteError:
            return []

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for results in pool.map(lookup, calls):
            for found in results:
                st = stations.get(found["station_id"])
                if st and not st["name"]:
                    st["name"] = found["name"]
                    st["type"] = st["type"] or found["type"]
                    st["logo"] = st["logo"] or found["logo"]

    # Subchannels carry diginets (MOVIES!, Catchy Comedy, Story) under the local call sign; the network
    # itself is only named by the affiliate call sign. Add those networks as stations of these lineups.
    nets = {}
    for st in stations.values():
        aff = (st.get("affiliate") or "").upper()
        if aff and aff != st["call_sign"].upper():
            nets.setdefault(aff, set()).update(st["lineups"])

    def network(aff):
        try:
            return aff, [r for r in search(base, aff) if r["call_sign"].upper() == aff]
        except GracenoteUnreachable:
            raise
        except GracenoteError:
            return aff, []

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for aff, found in pool.map(network, sorted(nets)):
            for net in found:
                if net["type"] != "Digital Broadcast Network" or not net["station_id"] \
                        or net["station_id"] in stations:
                    continue
                net = dict(net, outside=False, lineups=sorted(nets[aff]))
                stations[net["station_id"]] = net

    # An unknown postal code silently returns only nationwide satellite lineups.
    local = any(isinstance(lu, dict)
                and (lu.get("type") if isinstance(lu.get("type"), str) else "").upper() in ("OTA", "CABLE", "VMVPD")
                and not (str(lu.get("lineupId")) if isinstance(lu.get("lineupId"), (str, int))
                         and not isinstance(lu.get("lineupId"), bool) else "").endswith("-AFN-X")
                for lu in lineups)
    for st in stations.values():
        st["countries"] = [country]
    return {"country": country, "postal": postal, "built": time.time(),
            "lineups": len(lineups), "stations": stations, "local": local}


def _write_json_atomic(path, data):
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_index(cdvr_url, country, postal, cache_dir=None, rebuild=False):
    """Cached build_index(), stored as gracenote-index-<country>_<postal>.json."""
    country = (country or "").strip().upper()
    postal = (postal or "").strip()
    safe = re.sub(r"[^A-Za-z0-9]", "", f"{country}_{postal}")
    path = os.path.join(cache_dir or guide.cache_dir(), f"gracenote-index-{safe}.json")
    if not rebuild:
        try:
            with open(path, encoding="utf-8") as f:
                index = json.load(f)
            if not isinstance(index, dict):
                raise ValueError("index cache is not an object")
            _built = index.get("built")
            _built = _built if isinstance(_built, (int, float)) and not isinstance(_built, bool) else 0
            if time.time() - _built < INDEX_MAX_AGE and isinstance(index.get("stations"), dict):
                return index
        except (OSError, ValueError, AttributeError):
            pass
    index = build_index(cdvr_url, country, postal)
    try:
        _write_json_atomic(path, index)
    except OSError as e:
        log.warning("Could not cache the Gracenote lineup index: %s", e)
    return index


# ----------------------------------------------------------------------
# Channel numbers of a real TV lineup (Xfinity, DIRECTV...)
# ----------------------------------------------------------------------

_numbers_memo = {}       # path -> (file stamp, numbers)
_numbers_busy = set()    # lineup ids being refreshed in the background
_numbers_tried = {}      # lineup id -> when its numbers were last fetched (in place or in the background)
_numbers_first = threading.Lock()   # one in-place fetch at a time; readers arriving meanwhile wait for its file


def tv_lineups(cdvr_url, countries):
    """[{id, name, type}] of the cable, satellite and streaming lineups at each (country, postal). OTA lineups
    carry no channel numbers, so they are left out. A region Gracenote does not know is skipped, as in
    lineup_index(); an error only when no region answers."""
    out, seen, failed = [], set(), None
    for country, postal in countries or []:
        try:
            found = _get_json(f"{_base(cdvr_url)}/tms/lineups/{country}/{urllib.parse.quote(postal)}") or []
        except GracenoteUnreachable:
            raise
        except GracenoteError as e:
            log.warning("No lineups for %s %s: %s", country, postal, e)
            failed = e
            continue
        for lu in found if isinstance(found, list) else []:
            if not isinstance(lu, dict):
                continue
            _lid = lu.get("lineupId")
            lid = str(_lid) if isinstance(_lid, (str, int)) and not isinstance(_lid, bool) and str(_lid) else ""
            _type = lu.get("type") if isinstance(lu.get("type"), str) else ""
            if not lid or lid in seen or _type.upper() == "OTA":
                continue
            seen.add(lid)
            name = lu.get("name") if isinstance(lu.get("name"), str) and lu.get("name") else lid
            where = lu.get("location") if isinstance(lu.get("location"), str) else ""
            out.append({"id": lid, "name": name if where in name else f"{name} {where}".strip(),
                        "type": _type})
    if failed and not out:
        raise failed
    return out


def _numbers_path(lineup_id, cache_dir=None):
    return os.path.join(cache_dir or guide.cache_dir(),
                        "lineup-numbers-%s.json" % re.sub(r"[^A-Za-z0-9-]", "", lineup_id))


def _file_stamp(path):
    """Include the inode so an atomic replacement with the same timestamp still counts."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


def fetch_numbers(cdvr_url, lineup_id, cache_dir=None, timeout=TIMEOUT):
    """Fetch and cache {"stations": {station_id: number}, "calls": {call_sign: number},
    "station_calls": {station_id: call_sign}, "affiliates": {network station id: its local station's number}} for
    one lineup."""
    rows = _get_json(f"{_base(cdvr_url)}/dvr/guide/stations/{urllib.parse.quote(lineup_id)}", timeout) or []
    stations, calls, station_calls, affiliates, hd_numbers = {}, {}, {}, {}, set()
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        num = str(r.get("channel") or "").strip()
        if not re.match(r"^[0-9]{1,9}(\.[0-9]{1,6})?$", num):
            continue
        _sid_raw = r.get("stationId")
        sid = str(_sid_raw) if isinstance(_sid_raw, (str, int)) and not isinstance(_sid_raw, bool) else ""
        stations.setdefault(sid, num)
        _vq = r.get("videoQuality") if isinstance(r.get("videoQuality"), dict) else {}
        if str(_vq.get("videoType") or "").upper() == "HDTV":
            # The lineup's own SD/HD marker: catches feeds the callsign heuristic misses (TMS Pacific
            # pairs like HISTP 62 SDTV / HSTRYHP 1478 HDTV, where the HD suffix is HP, not HD).
            hd_numbers.add(num)
        if isinstance(r.get("callSign"), str) and r.get("callSign"):
            calls.setdefault(r["callSign"].upper(), num)
            station_calls.setdefault(sid, r["callSign"].upper())
        if isinstance(r.get("affiliateId"), (str, int)) and not isinstance(r.get("affiliateId"), bool) \
                and str(r.get("affiliateId")):   # KTVU is FOX here: the network's own station is found beside it
            aid = str(r["affiliateId"])
            affiliates[aid] = min(affiliates.get(aid, num), num, key=float)
    if not stations:
        raise GracenoteError(f"lineup {lineup_id} lists no channel numbers")
    data = {"built": time.time(), "stations": stations, "calls": calls, "station_calls": station_calls,
            "affiliates": affiliates, "hd": sorted(hd_numbers)}
    _write_json_atomic(_numbers_path(lineup_id, cache_dir), data)
    return data


def _call_root(call):
    """CNNHD and KTVU-DT have the roots CNN and KTVU: SD and HD feeds of one network. KTVU-DT2 is a subchannel,
    another network, so it keeps its digit."""
    return re.sub(r"(-?(HD|DT))+$", "", (call or "").upper().replace(" ", ""))


def lineup_numbers(cdvr_url, lineup_id, cache_dir=None):
    """The cached numbers for one lineup. A missing cache (a fresh host, a cleared cache) is fetched in place, at
    most every 5 minutes and for at most 5 s, so the DVR is not handed coax numbers and then renumbered again a
    moment later; {} if that fails. A copy older than a week is refreshed in the background."""
    path = _numbers_path(lineup_id, cache_dir)
    if not os.path.exists(path) and cdvr_url:
        with _numbers_first:   # a reader during the fetch gets its result, not coax numbers
            if not os.path.exists(path) and time.time() - _numbers_tried.get(lineup_id, 0) > 300:
                _numbers_tried[lineup_id] = time.time()
                try:
                    fetch_numbers(cdvr_url, lineup_id, cache_dir, timeout=5)   # Channels DVR is on the LAN
                except Exception as e:  # noqa: BLE001 - coax numbers until the DVR answers
                    log.warning("Could not read the channel numbers of lineup %s: %s", lineup_id, e)
    stamp = _file_stamp(path)
    if stamp is not None and _numbers_memo.get(path, (None,))[0] != stamp:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            # written before affiliates or the HDTV markers were kept: read again now (without the markers, BET HD
            # as BETHDP is not known as HD and BET keeps its SD number)
            data["_old"] = "affiliates" not in data or "hd" not in data
            for key in ("stations", "calls", "station_calls", "affiliates"):
                if not all(isinstance(k, str) and isinstance(v, str)
                           for k, v in data.setdefault(key, {}).items()):
                    raise TypeError(f"{key} is not a map of strings")
            # Number values must be in the format fetch_numbers writes: a hand-edited cache
            # with a non-numeric number would crash number_for's float() on every read.
            _num_ok = lambda v: isinstance(v, str) and re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,6})?", v or "") is not None
            if not all(_num_ok(v) for v in data["stations"].values()) \
                    or not all(_num_ok(v) for v in data["calls"].values()) \
                    or not all(_num_ok(v) for v in data["affiliates"].values()):
                raise TypeError("channel numbers are not numeric")
            if isinstance(data.get("hd"), list):
                data["hd"] = [v for v in data["hd"] if _num_ok(v)]
            elif "hd" in data:
                data["hd"] = []
            # The numbers of HD feeds: the lineup's own HDTV markers from fetch_numbers, plus the
            # callsign-derived set (CNNHD, KTVU-DT) for caches written before the marker was stored.
            # Where a network has an SD and an HD number, the HD one is used (_hd_first).
            data["hd"] = set(data.get("hd") or ()) | {
                num for call, num in data.get("calls", {}).items() if _call_root(call) != call}
            roots = {}   # root -> the number of its HD feed, else its lowest
            for call, num in data.get("calls", {}).items():
                root = _call_root(call)
                roots[root] = _hd_first(data, [roots.get(root, num), num])
            data["roots"] = roots
            # an SD number -> its network's HD number, for a match that only finds the SD station (by name)
            data["twin"] = {num: roots[_call_root(call)] for call, num in data.get("calls", {}).items()}
            _numbers_memo[path] = (stamp, data)
        except (OSError, ValueError, AttributeError, TypeError) as e:   # a damaged or hand-edited file
            log.warning("Could not read %s: %s", path, e)
    data = _numbers_memo.get(path, (None, {}))[1] if stamp is not None else {}
    if (cdvr_url and lineup_id not in _numbers_busy and stamp is not None
            and (time.time() - stamp[0] / 1e9 > INDEX_MAX_AGE or data.get("_old"))
            and time.time() - _numbers_tried.get(lineup_id, 0) > 300):    # a failed refresh waits 5 minutes
        _numbers_busy.add(lineup_id)
        _numbers_tried[lineup_id] = time.time()

        def refresh():
            try:
                fetch_numbers(cdvr_url, lineup_id, cache_dir)
            except Exception as e:  # noqa: BLE001 - keep the old numbers; try again on a later read
                log.warning("Could not refresh the channel numbers of lineup %s: %s", lineup_id, e)
            finally:
                _numbers_busy.discard(lineup_id)
        try:
            threading.Thread(target=refresh, daemon=True, name="lineup-numbers").start()
        except RuntimeError as exc:   # thread creation refused: freeing the busy flag must not leak
            _numbers_busy.discard(lineup_id)
            log.warning("Could not start the channel-numbers refresh for lineup %s: %s", lineup_id, exc)
    return data


def _hd_first(numbers, found):
    """Of a network's numbers in a real lineup, its HD feed's (the lowest of them), else the lowest."""
    hd = [n for n in found if n in numbers.get("hd", ())]
    return min(hd or found, key=float)


def _name_twin(numbers, matcher, num):
    """An SD number -> its network's HD number, by station names that agree once HD is gone: "CSPAN2" and "CSPAN2 HD",
    "BET (Pacific)" and "BET HD (Pacific)", whose call signs (CSPAN2 and CSPN2HD, BETP and BETHDP) do not pair. A
    Pacific feed pairs only with a Pacific feed."""
    if not num or matcher is None:
        return num
    memo = numbers.get("_twins")
    if memo is None or memo[0] is not matcher:   # built once per cached lineup and station index
        groups = {}
        for sid, n in numbers.get("stations", {}).items():
            key = tokens((matcher.by_id.get(sid) or {}).get("name") or "")
            if key:
                groups.setdefault(key, set()).add(n)
        twins = {}
        for found in groups.values():
            hd = [n for n in found if n in numbers.get("hd", ())]
            for n in found if hd else ():
                twins[n] = min(hd, key=float)
        memo = numbers["_twins"] = (matcher, twins)
    return memo[1].get(num, num)


def number_for(numbers, guide_info, matcher=None):
    """A channel's number in a real lineup: its HD feed's, of its station's and its SD/HD twin's (CNN takes CNN
    HD's 1111 over its own 56 on Xfinity; with the station index, C-SPAN2 takes CSPAN2 HD's 1129 over 109), else the
    lowest; "" if neither is carried."""
    sid = str((guide_info or {}).get("station_id") or "")
    call = str((guide_info or {}).get("call_sign") or "").upper().replace(" ", "")
    call = call or numbers.get("station_calls", {}).get(sid, "")
    found = [n for n in (numbers.get("stations", {}).get(sid) if sid else None,
                         numbers.get("calls", {}).get(call) if call else None,
                         numbers.get("roots", {}).get(_call_root(call)) if call else None) if n]
    return _name_twin(numbers, matcher, _hd_first(numbers, found)) if found else ""


def number_by_name(numbers, matcher, guide_info, channel_name):
    """A channel's number in a real lineup by name, for when number_for finds none: the lineup carries the network
    under another station (TNT's Pacific feed on a West coast lineup, where the channel has the East station) or
    the channel has no station at all. Names must be the same words once feed and quality words are gone, or the
    channel's name run together is a call sign there (Reelz, REELZ); the HD feed's number of those, else the
    lowest. "" for none."""
    if not numbers.get("stations"):
        return ""
    by_id = matcher.by_id if matcher is not None else {}
    memo = numbers.get("_names")
    if memo is None or memo[0] is not matcher:   # built once per cached lineup and station index
        names = {}
        for sid, num in numbers["stations"].items():
            key = tokens((by_id.get(sid) or {}).get("name") or "") - {"pacific"}
            if key:
                names[key] = _hd_first(numbers, [names.get(key, num), num])
        memo = numbers["_names"] = (matcher, names)
    own = (by_id.get(str((guide_info or {}).get("station_id") or "")) or {}).get("name") or ""
    for name in (own, channel_name):
        found = memo[1].get(tokens(name) - {"pacific"})
        if found:
            return _name_twin(numbers, matcher, numbers.get("twin", {}).get(found, found))
    compact = re.sub(r"[^A-Z0-9]", "", search_phrase(channel_name).upper())
    return numbers.get("roots", {}).get(_call_root(compact), "") if len(compact) >= 3 else ""


def _words(name):
    return frozenset(t for t in tokens(search_phrase(name)) if t not in GENERIC and t != "pacific")


def number_near(numbers, matcher, guide_info, channel_name):
    """The number of the channel in a real lineup most like one it does not carry, to stand beside: the local
    station of its network (the FOX network's own station beside KTVU), else a station sharing a word of its name,
    whole or inside a longer one (AccuWeather beside The Weather Channel, ESPN8 The Ocho beside ESPN). Of several,
    the most shared words, then the shortest name, then the lowest number. "" for none."""
    sid = str((guide_info or {}).get("station_id") or "")
    if sid and numbers.get("affiliates", {}).get(sid):
        return numbers.get("twin", {}).get(numbers["affiliates"][sid], numbers["affiliates"][sid])
    by_id = matcher.by_id if matcher is not None else {}
    memo = numbers.get("_words")
    if memo is None or memo[0] is not matcher:
        memo = numbers["_words"] = (matcher, [(_words((by_id.get(s) or {}).get("name") or ""), num)
                                              for s, num in numbers.get("stations", {}).items()], {})
    if (sid, channel_name) in memo[2]:    # every playlist asks for every channel: answered once
        return memo[2][(sid, channel_name)]
    mine = _words((by_id.get(sid) or {}).get("name") or "") | _words(channel_name)

    def shared(theirs):
        return sum(1 for a in mine if any(a == b or (min(len(a), len(b)) >= 4 and (a in b or b in a)) for b in theirs))
    best = min(((-shared(words), len(words), float(num), num) for words, num in memo[1] if words and shared(words)),
               default=None)
    memo[2][(sid, channel_name)] = numbers.get("twin", {}).get(best[3], best[3]) if best else ""
    return memo[2][(sid, channel_name)]


def lineup_index(cdvr_url, countries, cache_dir=None, rebuild=False):
    """Merged index for several (country, postal) pairs. Failing countries are reported, not fatal.

    Returns {"stations": {station_id: station}, "lineups": n, "problems": [str]}.
    """
    merged, problems, total = {}, [], 0
    for country, postal in countries or []:
        try:
            index = load_index(cdvr_url, country, postal, cache_dir, rebuild)
        except GracenoteUnreachable:
            raise
        except GracenoteError as e:
            log.warning("No lineups for %s %s: %s", country, postal, e)
            problems.append(f"{country} {postal}: {e}")
            continue
        total += index.get("lineups") if isinstance(index.get("lineups"), (int, float)) \
            and not isinstance(index.get("lineups"), bool) else 0
        if not index.get("local", True):
            problems.append(f"{country} {postal}: only nationwide satellite lineups were found; "
                            "the postal code may be wrong.")
        for sid, st in index["stations"].items():
            if not isinstance(st, dict):
                continue
            _lus = st.get("lineups") if isinstance(st.get("lineups"), list) else []
            have = merged.get(sid)
            _countries = st.get("countries") if isinstance(st.get("countries"), list) else [country]
            if have is None:
                merged[sid] = dict(st, lineups=list(_lus), countries=list(_countries))
                continue
            have["lineups"] += [x for x in _lus if x not in have["lineups"]]
            for c in _countries:
                if c not in have["countries"]:
                    have["countries"].append(c)
            for key in ("name", "type", "call_sign", "logo"):
                have[key] = have.get(key) or st.get(key, "")
    if countries and not merged and problems:
        raise GracenoteError("Gracenote returned no lineups for any selected country: "
                             + "; ".join(problems))
    return {"stations": merged, "lineups": total, "problems": problems}


# ----------------------------------------------------------------------
# Name normalization and similarity (ported unchanged in behavior)
# ----------------------------------------------------------------------

# Words that describe a feed rather than the station.
DROP_WORDS = {
    "hd", "fhd", "uhd", "sd", "4k", "hevc", "h265", "raw", "backup", "alt",
    "the", "channel", "network", "tv", "east", "feed", "ip",
}
PROVIDER_PREFIX = re.compile(r"^\s*(?:\[[A-Za-z]{2,4}\]|[A-Za-z]{2,4}\s*[:|])\s*")
LONG_PREFIX = re.compile(r"^\s*[A-Z][A-Z0-9 ]{0,14}\|\s*")   # "NFL TEAMS|", "US|"
# US/Canada broadcast call signs, only when they look deliberate:
# "(WABC)", "KTLA-DT", or the whole name ("US| WNYC").
EXPLICIT_CALLSIGN = re.compile(
    r"\(((?:[KW][A-Z]{2,3}|C[A-Z]{3}))(?:-(?:DT\d*|TV|CD|LD))?\)"      # in parentheses a C call sign needs four
    r"|\b([KWC][A-Z]{2,3})-(?:DT\d*|TV|CD|LD)\b"                     # letters ("(CBS)" is a network); "CKY-DT" is one
    r"|^\s*(?:[A-Z]{2,4}\s*[:|]\s*)?([KW][A-Z]{2,3})\s*$"
)
# Curated equivalences, applied to both channel names and Gracenote names.
ALIASES = [
    (re.compile(r"\bnat ?geo\b"), "national geographic"),
    (re.compile(r"\bsho\b"), "showtime"),
    (re.compile(r"\bid\b"), "investigation discovery"),
    (re.compile(r"\blmn\b"), "lifetime movie network"),
    (re.compile(r"\bhln\b"), "headline news"),
    (re.compile(r"\bgsn\b"), "game show network"),
    (re.compile(r"\bnyc\b"), "new york"),
    (re.compile(r"\bfs ?([12])\b"), r"fox sports \1"),
    (re.compile(r"\bdiscovery science\b"), "science"),
]
GENERIC = {"news", "sports", "sport", "movies", "movie", "plus", "pacific", "central", "live",
           "music", "kids", "family", "national", "television", "america", "american"}
JUNK = re.compile(r"\b(?:test|dummy|catalog|vod|on demand)\b", re.I)
# Gracenote's retired records ("DNU FX": do not use) and placeholders ("Channel Not Available 3").
RETIRED = re.compile(r"^\s*DNU\b|\bplaceholder\b|\bdo not use\b|\bnot available\b|\bno longer available\b"
                     r"|\bno programming available\b", re.I)


def retired(st):
    return bool(RETIRED.search(st.get("name") or "") or re.search(r"\bDNU\b", st.get("call_sign") or "", re.I))


def unusable(st):
    """A Gracenote search result that is never a channel's station."""
    return not st["station_id"] or st["type"] == "VODProvider" or JUNK.search(st["name"]) or retired(st)


def kind_rank(st):
    """Tiebreak: a streaming-only look-alike ("NHL" for NHL Network) after a real channel, a network record (no
    schedule of its own) last."""
    return {"Streaming": 1, "Network": 2}.get(st.get("type"), 0)


@functools.lru_cache(maxsize=20000)
def tokens(text):
    """Order-independent normalized word set for a channel or station name."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = PROVIDER_PREFIX.sub("", LONG_PREFIX.sub("", text)).lower()
    text = text.replace("&", " and ").replace("+", " plus ").replace("'", "")
    text = re.sub(r"(?<=[a-z0-9])-(?=[a-z0-9])", "", text)        # c-span -> cspan
    for pattern, replacement in ALIASES:
        text = pattern.sub(replacement, text)
    words = []
    for t in re.sub(r"[^a-z0-9]+", " ", text).split():
        if t.isdigit() and len(t) <= 2 and words and words[-1].isalpha() \
                and words[-1] not in DROP_WORDS:
            words[-1] += t                                       # qvc 2 -> qvc2
        else:
            words.append(t)
    out = []
    for t in words:
        t = "pacific" if t == "west" else t                     # West feeds are Pacific feeds
        if t not in DROP_WORDS and t not in out:
            out.append(t)
    return frozenset(out)


@functools.lru_cache(maxsize=200000)
def _token_similarity(a, b):
    if a == b:
        return 1.0
    if min(len(a), len(b)) >= 3 and (a.startswith(b) or b.startswith(a)):
        return 0.85
    if min(len(a), len(b)) >= 4 and a[0] == b[0] and abs(len(a) - len(b)) <= 3:
        ratio = difflib.SequenceMatcher(None, a, b).ratio()
        return ratio if ratio >= 0.8 else 0.0
    return 0.0


def similarity(a, b, call=""):
    """0..1, ignores word order. `call` (a call sign) may stand in for any word of `a`."""
    if not a or not (b or call):
        return 0.0
    b_plus = set(b) | ({call} if call else set())
    score_a = sum(max(_token_similarity(x, y) for y in b_plus) for x in a)
    if not b:
        return score_a / len(a) * 0.9
    score_b = sum(max(_token_similarity(y, x) for x in a) for y in b)
    return (score_a + score_b) / (len(a) + len(b))


def bare_call(station):
    """Call sign without a trailing HD, lowercase."""
    return re.sub(r"hd$", "", (station.get("call_sign") or "").lower())


def search_phrase(name):
    """Human search phrase for a channel name: no provider prefix, tags or HD/RAW noise."""
    t = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    t = PROVIDER_PREFIX.sub("", LONG_PREFIX.sub("", t))
    t = re.sub(r"\([^)]*\)", " ", t)
    t = re.sub(r"\b(?:HD|FHD|UHD|SD|4K|RAW|HEVC|EAST)\b", " ", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" -:|")


def _compact_variants(text):
    t = re.sub(r"[^a-z0-9]", "", search_phrase(text).lower().replace("&", "and"))
    return {t, t[3:] if t.startswith("the") and len(t) > 6 else t}


US_LANGS = {"en", "en-US"}


def language_weight(station):
    """1 for US English (or unknown), 0.85 for other English feeds (UK, Australia, Canada), 0.6 otherwise.

    Only a tiebreak between equally good name matches, after stations in your own lineups: it never lowers a
    match's confidence or drops a station, so an exact-name Telemundo or a UK user's own feeds stay exact."""
    langs = station.get("langs") or []
    if not langs or all(l in US_LANGS for l in langs):
        return 1.0
    if any(l in US_LANGS for l in langs):
        return 0.9    # US English plus another variant, e.g. a UK streaming feed
    if any(l.lower().startswith("en") for l in langs):
        return 0.85
    return 0.6


def foreign_label(station):
    langs = [l for l in station.get("langs") or [] if l not in US_LANGS]
    if not langs:
        return ""
    return {"en-GB": "UK feed", "en-AU": "Australian feed", "en-CA": "Canadian feed",
            "fr-CA": "French Canadian feed"}.get(langs[0], "%s-language feed" % langs[0])


def _brand(channel_name):
    """The channel's leading brand word ("spectrum" in "Spectrum News 1 Hudson Valley"), if distinctive."""
    for w in re.findall(r"[a-z0-9]+", search_phrase(channel_name).lower().replace("&", " ")):
        if w in DROP_WORDS:
            continue
        return w if len(w) >= 3 and w.isalpha() and w not in GENERIC else ""
    return ""


@functools.lru_cache(maxsize=200000)
def name_score(channel_name, station_name, call=""):
    score = _name_score(channel_name, station_name, call)
    # A station missing the channel's brand is a different channel: Spectrum News Hudson Valley is not
    # News 12 Hudson Valley, NBC New York News is not SportsNet New York.
    brand = _brand(channel_name)
    if brand and score < 0.95:
        have = set(tokens(station_name)) | ({call} if call else set())
        compact = re.sub(r"[^a-z0-9]", "", (station_name or "").lower())
        if not any(_token_similarity(brand, t) >= 0.8 for t in have) and brand not in compact:
            score *= 0.6
    return score


def _name_score(channel_name, station_name, call=""):
    """Order-independent similarity, plus run-together names (SHOXBET = SHO x BET)."""
    score = similarity(tokens(channel_name), tokens(station_name), call)
    a, b = _compact_variants(channel_name), _compact_variants(station_name)
    best = max((difflib.SequenceMatcher(None, x, y).ratio()
                for x in a for y in b if min(len(x), len(y)) >= 5), default=0.0)
    if best >= 0.88:
        score = max(score, best * 0.95)
    return score


def wants_hd(text):
    return bool(re.search(r"\b(?:HD|FHD|UHD|4K)\b", text or "", re.I))


def is_hd_station(station):
    return bool(re.search(r"\bHD\b", station["name"])) \
        or station["call_sign"].upper().endswith("HD")


def explicit_callsign(text):
    match = EXPLICIT_CALLSIGN.search((text or "").upper())
    return next((g for g in match.groups() if g), None) if match else None


# A bare capital word beside a network ("CBS 2 WCBS New York", "NBC WNBC") may be a call sign; never "WWE".
NETWORK_WORD = re.compile(r"\b(?:ABC|CBS|NBC|FOX|PBS|CW|ION|Telemundo|Univision|UniMas)\b", re.I)
BARE_CALLSIGN = re.compile(r"\b([KW][A-Z]{2,3})\b")
NOT_CALLS = {"WEST", "KIDS", "KBO", "KHL", "WBC", "WHL", "WNBA", "WPT", "WSL", "WSOP", "WTA", "WWE"}


# A network a name names -> its stations' Gracenote affiliate code, as read live (WNJU is "TELE", WXTV "UNI").
AFFILIATE = {"ABC": "ABC", "CBS": "CBS", "NBC": "NBC", "FOX": "FOX", "PBS": "PBS", "CW": "CW", "ION": "ION",
             "TELEMUNDO": "TELE", "UNIVISION": "UNI", "UNIMAS": "UNIMAS"}


def name_callsign(name):
    """(call sign, sure) a channel name gives. explicit_callsign is sure; a bare word beside a network is only a hint,
    which a station takes only when its own affiliate is that network (fits): "FOX WAR STORIES" is not station WAR."""
    call = explicit_callsign(name)
    if call or not NETWORK_WORD.search(name or ""):
        return call, bool(call)
    return next((c for c in BARE_CALLSIGN.findall(name) if c not in NOT_CALLS), None), False


def fits(name, station):
    """The station is an affiliate of a network the name names, or the name names none (Gracenote's affiliate code)."""
    nets = {AFFILIATE[w.upper()] for w in NETWORK_WORD.findall(name or "")}
    return not nets or (station.get("affiliate") or "").upper() in nets


# ----------------------------------------------------------------------
# Matcher over the user's lineup index
# ----------------------------------------------------------------------

class Matcher:
    def __init__(self, stations):
        """`stations`: {station_id: station} from lineup_index(), or a list."""
        self.saved_doubts = {}    # saved_doubt()'s answers, for as long as this index is the one in use
        if isinstance(stations, dict):
            self.by_id = stations
            self.stations = list(stations.values())
        else:
            self.stations = list(stations or [])
            self.by_id = {s["station_id"]: s for s in self.stations}
        # Junk cache entries (non-dict, non-str fields) are dropped: matching reads str fields unguarded.
        # Kept stations get their list/str fields coerced to the shapes matching tolerates.
        _cleaned = []
        for s in self.stations:
            if not isinstance(s, dict) or not isinstance(s.get("station_id"), str) or not s.get("station_id") \
                    or not isinstance(s.get("call_sign"), str) or not isinstance(s.get("name"), str):
                continue
            s = dict(s)
            s["lineups"] = s.get("lineups") if isinstance(s.get("lineups"), list) else []
            s["langs"] = s.get("langs") if isinstance(s.get("langs"), list) else []
            for _k in ("type", "affiliate", "logo"):
                if not isinstance(s.get(_k), str):
                    s[_k] = ""
            _cleaned.append(s)
        self.stations = _cleaned
        if isinstance(stations, dict):
            self.by_id = {s["station_id"]: s for s in self.stations}
        # A lineup can still carry a retired or placeholder record: by_id keeps it, matching never offers it.
        self.stations = [s for s in self.stations if not retired(s)]
        self.by_call, self.by_name, self.by_bare_call = {}, {}, {}
        for st in self.stations:
            call = st["call_sign"].upper()
            self.by_call.setdefault(call, []).append(st)
            bare = re.sub(r"HD$", "", call.lower())
            if len(bare) >= 3:
                self.by_bare_call.setdefault(bare, []).append(st)
            key = tokens(st["name"])
            if key:
                self.by_name.setdefault(key, []).append(st)

    @staticmethod
    def callsign(name, tvg_id=""):
        """(call sign, sure): the name's, else the provider tvg-id's, which is never sure: tvg-ids lie ("NBC 4" with
        WABC-DT.us, "CBS 4K" with KUNP's), so a station takes it only when it fits the name."""
        call, sure = name_callsign(name)
        return (call, sure) if call else (explicit_callsign(tvg_id), False)

    @staticmethod
    def _rank(cands):
        unique = {s["station_id"]: s for s in cands}
        return sorted(unique.values(), key=lambda s: (-len(s["lineups"]), s["name"]))

    @staticmethod
    def _resolve(cands, channel_name):
        """Return the single right station, or None if it is ambiguous."""
        cands = list({s["station_id"]: s for s in cands}.values())
        if len(cands) == 1:
            return cands[0]
        # Same network in SD and HD: take the one matching the channel's HD-ness.
        preferred = [s for s in cands if is_hd_station(s) == wants_hd(channel_name)]
        if len(preferred) == 1:
            return preferred[0]
        return None

    def match(self, name, tvg_id=""):
        """(status, best station or None, candidate stations, reason)."""
        call, sure = self.callsign(name, tvg_id)
        if call:
            exact = [s for s in self.by_call.get(call, []) if sure or fits(name, s)]
            # A call sign that is only a hint never beats an exact name ("Fox Sports 1" with KTTV's tvg-id).
            if len(exact) == 1 and (sure or not self.by_name.get(tokens(name))):
                return MATCHED, exact[0], [exact[0]], f"call sign {call}"
        key = tokens(name)
        cands = list(self.by_name.get(key, [])) if key else []
        if key and len(key) == 1:
            token = next(iter(key))
            by_call = self.by_bare_call.get(token, [])
            # "CNN" -> Cable News Network is safe; "Retro" -> RetroPlex
            # (call sign RETRO) is not, so that one goes to review.
            cands += [st for st in by_call if self._call_sign_is_name(st, key)]
            if not cands and by_call:
                return REVIEW, None, self._rank(by_call), "call sign matches but the name differs"
        if not cands and call:
            # The station's own feeds only (KPIXDT, KPIXD2, KILALD, WGNTV): any other longer call sign is another
            # station.
            cands = [s for s in self.stations if re.fullmatch(re.escape(call) + r"(?:HD|TV|LP|(?:DT|LD|CD|D)\d*|\d)?",
                                                              s["call_sign"].upper()) and (sure or fits(name, s))]
        if cands:
            best = self._resolve(cands, name)
            if best:
                return MATCHED, best, self._rank(cands), "exact name"
            return REVIEW, None, self._rank(cands), "several stations share this name"
        loose = self.suggest(name)
        if loose:
            return REVIEW, None, loose, "similar names only"
        return UNMATCHED, None, [], "nothing similar in your lineups"

    @staticmethod
    def _call_sign_is_name(st, key):
        """True when a call sign really is the station's name or acronym."""
        if not st["name"] or tokens(st["name"]) == key:
            return True
        words = re.findall(r"[A-Za-z0-9]+", st["name"].replace("&", " "))
        initials = "".join(w[0] for w in words).lower()
        call = re.sub(r"hd$", "", st["call_sign"].lower())
        # Acronyms: CNN = Cable News Network, HGTV starts with H-G-T.
        return initials == call or (len(initials) >= 3 and call.startswith(initials))

    def suggest(self, text, limit=15, threshold=SUGGEST_THRESHOLD):
        """Ranked loose suggestions for a channel name, ignoring word order."""
        if not tokens(text):
            return []
        scored = []
        for st in self.stations:
            score = name_score(text, st["name"], bare_call(st))
            if score >= threshold:
                scored.append((score, st))
        scored.sort(key=lambda x: (-x[0], -len(x[1]["lineups"]), x[1]["name"]))
        return [st for _, st in scored[:limit]]

    def search(self, text, limit=40):
        """Stations whose name or call sign contains every word of text."""
        want = tokens(text)
        if not want:
            return []
        hits = []
        for st in self.stations:
            hay = " ".join(tokens(st["name"])) + " " + st["call_sign"].lower()
            if all(w in hay for w in want):
                hits.append(st)
        return self._rank(hits)[:limit]


def global_candidates(cdvr_url, name, matcher, limit=8, search_fn=None):
    """Gracenote-wide candidates for a channel, outside the user's lineups (never auto-picked)."""
    search_fn = search_fn or search
    want = tokens(name)
    call, sure = name_callsign(name)
    phrase = search_phrase(name)
    queries = [call] if call else []                                # the call sign first: it names one station
    queries += [phrase] if phrase and phrase.upper() != call else []
    distinct = sorted((t for t in want if len(t) >= 4 and t not in GENERIC and not t.isdigit()
                       and t.upper() != call), key=len, reverse=True)
    found = {}
    for query in queries + distinct[:2]:
        if found and query not in queries and max(v[0] for v in found.values()) >= 0.8:
            break
        try:
            results = search_fn(cdvr_url, query)
        except GracenoteUnreachable:
            raise
        except GracenoteError as e:
            log.debug("Gracenote search %r failed: %s", query, e)
            continue
        for result in results:
            sid = result["station_id"]
            if unusable(result):
                continue
            st = matcher.by_id.get(sid) or result
            if unusable(st):
                # The lineup-index copy of this station is retired/junk while the search copy is clean (same
                # station id): the substitute must pass the same gate as the result it replaces.
                st = result
            score = name_score(name, st["name"], bare_call(st))
            shares = bool(set(distinct) & tokens(st["name"]))
            # "CNN" -> Cable News Network (call sign CNN): the call sign is the name's acronym.
            acronym = len(want) == 1 and bare_call(st) in want \
                and Matcher._call_sign_is_name(st, want)
            same_call = bool(call) and re.sub(r"(?:-?DT\d*|HD)$", "", st["call_sign"].upper()) == call \
                and (sure or fits(name, st))
            if score >= SUGGEST_THRESHOLD or shares or acronym or same_call:
                previous = found.get(sid)
                if not previous or score > previous[0]:
                    found[sid] = (score, st)
    ranked = sorted(found.values(), key=lambda x: (-round(x[0], 2), kind_rank(x[1]), not call_is_name(name, x[1]),
                                                   -language_weight(x[1]), x[1]["name"]))
    return [st for _, st in ranked[:limit]]


def call_is_name(channel_name, station):
    """The station's call sign is the channel's whole name ("ESPN 2" and ESPN2). Gracenote gives a network's regional
    feeds the same name and a longer call sign (ESP2ME, ESPN2MX, ESPN2AZ), so among equal names this is the main one."""
    call = bare_call(station)
    return bool(call) and tokens(channel_name) == frozenset([call])


def merge_candidates(name, *lists, limit=15):
    """One ranked list: best similarity first, stations in your lineups before outside ones, then the station whose
    call sign is the name, then the one whose call sign the others build on (a network's main feed; its regional
    feeds add letters), then US English."""
    seen = {}
    for stations in lists:
        for st in stations or []:
            seen.setdefault(st["station_id"], st)
    calls = [bare_call(st) for st in seen.values()]

    def stem(st):   # how many other candidates' call signs build on this one: COOK under COOKC, MNMT under MNMTSO
        call = bare_call(st)
        return sum(1 for c in calls if len(call) >= 3 and len(c) > len(call) and c.startswith(call))

    ranked = sorted(seen.values(), key=lambda st: (
        -round(name_score(name, st["name"], bare_call(st)), 2), kind_rank(st),
        bool(st.get("outside")), not call_is_name(name, st), -stem(st), -language_weight(st),
        -len(st.get("lineups", [])), st["name"]))
    return ranked[:limit]


# ----------------------------------------------------------------------
# Public suggestion API
# ----------------------------------------------------------------------

def _candidate(channel_name, st, call, best_id, sure=True):
    score = name_score(channel_name, st["name"], bare_call(st))
    station_call = st["call_sign"].upper()
    if call and call in (station_call, re.sub(r"HD$", "", station_call)) and (sure or fits(channel_name, st)):
        reason, score = f"call sign {call}", max(score, 0.95 if st.get("outside") else 1.0)
    elif tokens(channel_name) and tokens(channel_name) == tokens(st["name"]):
        reason, score = "exact name", max(score, 0.95)
    elif tokens(channel_name) == frozenset([bare_call(st)]) and bare_call(st):
        reason = "call sign matches the name"
        score = max(score, 0.9 if Matcher._call_sign_is_name(st, tokens(channel_name)) else 0.6)
    else:
        reason = "similar name"
    if st["station_id"] == best_id:
        score = 1.0
    if foreign_label(st):
        reason += ", " + foreign_label(st)
    if st.get("outside"):
        reason += ", outside your lineups"
    out = dict(st, lineups=list(st.get("lineups") or []), countries=list(st.get("countries") or []))
    out["outside"] = bool(st.get("outside"))
    out["confidence"] = round(min(score, 1.0), 2)
    out["reason"] = reason
    return out


def _doubt(cand, candidates):
    """Why this candidate may be the wrong station, for the page to flag; "" when nothing says so."""
    if not cand["outside"]:
        return ""
    same = sum(1 for c in candidates if c["outside"] and tokens(c["name"]) == tokens(cand["name"]))
    if same > 1:
        return ("%d stations outside your lineups share this name (regional feeds of one network): "
                "check that this is yours" % same)
    # A station outside your lineups with the name to itself is normal (free streaming channels are in no cable
    # lineup): only another country's or language's feed is worth a second look.
    return "Not in your lineups, a %s" % foreign_label(cand) if foreign_label(cand) else ""


def saved_doubt(matcher, channel_name, station_id):
    """Why a channel's saved station may be wrong: it is not in your lineups while exactly one station that is has
    this name. "" otherwise (in your lineups, or nothing surer to offer)."""
    if not station_id or not matcher.stations or str(station_id) in matcher.by_id:
        return ""
    seen = matcher.saved_doubts                              # asked on every channel listing; a miss is a fuzzy search
    if (channel_name, str(station_id)) not in seen:
        seen[channel_name, str(station_id)] = _saved_doubt(matcher, channel_name, station_id)
    return seen[channel_name, str(station_id)]


def _saved_doubt(matcher, channel_name, station_id):
    status, best, _, _ = matcher.match(channel_name)
    if status != MATCHED or best is None:
        return ""
    return "Station %s is not in your lineups, but %s (%s, %s) is and has this name" % (
        station_id, best["name"] or best["call_sign"], best["call_sign"], best["station_id"])


_cached = {}


def regions_of(config):
    """The Auto-match regions as (country, postal) pairs, normalized once for every reader of the
    lineup indexes (cached_matcher, the Sports tuner map, the Guide output)."""
    return [(str(r.get("country", "")).strip().upper(), str(r.get("postal", "")).strip())
            for r in (config.get("gracenote") or {}).get("regions") or []
            if isinstance(r, dict) and r.get("country")]


def _matcher_stamps(countries, cache_dir=None):
    paths = [os.path.join(cache_dir or guide.cache_dir(), "gracenote-index-%s.json"
                          % re.sub(r"[^A-Za-z0-9]", "", f"{c.strip().upper()}_{p.strip()}")) for c, p in countries or []]
    return tuple((p, stamp) for p in paths if (stamp := _file_stamp(p)) is not None)


def lineup_stamps(lineup_ids, countries):
    """The files that decide TV lineup membership, including name matches."""
    return (tuple((lid, _file_stamp(_numbers_path(lid))) for lid in lineup_ids),
            _matcher_stamps(countries))


def cached_matcher(countries, cache_dir=None):
    """A Matcher over the lineup indexes already on disk for these regions, or None. Reads no network and builds
    nothing, so a page listing can ask every time; rebuilt only when an index file changes."""
    try:
        key = _matcher_stamps(countries, cache_dir)
        if not key:
            return None
        if _cached.get("key") != key:
            stations = {}
            for p, _ in key:
                with open(p, encoding="utf-8") as f:
                    _data = json.load(f)
                if not isinstance(_data, dict):
                    raise ValueError("lineup index cache is not an object")
                _stations = _data.get("stations") or {}
                if not isinstance(_stations, dict):
                    raise ValueError("lineup index cache stations is not an object")
                stations.update(_stations)
            _cached.update(key=key, matcher=Matcher(stations))
        return _cached["matcher"]
    except (OSError, ValueError) as e:
        log.warning("Could not read the Gracenote lineup index: %s", e)
        return None


def suggest(channel_name, cdvr_url="", tvg_id="", index=None, countries=None,
            limit=10, wide=False, cache_dir=None, search_fn=None):
    """Ranked Gracenote candidates for one channel.

    index:     result of lineup_index(); restricts "matched" to the user's lineups.
    countries: [(country, postal), ...] used to build or load the index when
               `index` is not given.
    wide:      also search Gracenote-wide even when local matches are good.
    Without an index or countries, only Gracenote-wide results are possible and the
    status is at best "review".
    """
    if index is None and countries:
        index = lineup_index(cdvr_url, countries, cache_dir=cache_dir)
    matcher = index if isinstance(index, Matcher) else Matcher((index or {}).get("stations") or {})
    return _suggest_with(matcher, channel_name, cdvr_url, tvg_id, limit, wide, search_fn)


def _suggest_with(matcher, channel_name, cdvr_url, tvg_id, limit, wide, search_fn):
    channel_name = channel_name or ""
    call, sure = matcher.callsign(channel_name, tvg_id)
    if matcher.stations:
        status, best, cands, reason = matcher.match(channel_name, tvg_id)
    else:
        status, best, cands, reason = UNMATCHED, None, [], "no lineups selected"

    local = merge_candidates(channel_name, cands, matcher.search(channel_name),
                             matcher.suggest(channel_name), limit=30)
    top = name_score(channel_name, local[0]["name"], bare_call(local[0])) if local else 0.0
    if cdvr_url and (wide or status != MATCHED and top < GOOD_LOCAL):
        outside = global_candidates(cdvr_url, channel_name, matcher, limit=25, search_fn=search_fn)
        local = merge_candidates(channel_name, local, outside, limit=30)
        if status == UNMATCHED and outside:
            status, reason = REVIEW, "only found outside your lineups"

    # The matched station always leads the list.
    if best is not None:
        local = [best] + [s for s in local if s["station_id"] != best["station_id"]]
    best_id = best["station_id"] if best is not None else None
    candidates = [_candidate(channel_name, st, call, best_id, sure) for st in local]
    # Order by the confidence shown to the user (stable, so ties keep the lineup ranking).
    candidates.sort(key=lambda c: -c["confidence"])
    candidates = candidates[:limit]
    for c in candidates:
        c["doubt"] = _doubt(c, candidates)
        if c["doubt"] and not matcher.stations:
            c["doubt"] += ". Set Settings > Auto-match region so coax knows which stations are yours"
        # One of several same-named stations outside your lineups is a guess, never 100%: only the network's main
        # feed (its call sign is the name) keeps its score.
        if "share this name" in c["doubt"] and not call_is_name(channel_name, c):
            c["confidence"] = min(c["confidence"], 0.6)
    candidates.sort(key=lambda c: -c["confidence"])
    if status == UNMATCHED and candidates:
        status, reason = REVIEW, "similar names only"
    if not candidates and status != UNMATCHED:
        status, reason = UNMATCHED, "nothing similar found"
    return {
        "status": status,
        "reason": reason,
        "best": candidates[0] if best is not None and candidates else None,
        "candidates": candidates,
    }


def bulk_suggest(channels, cdvr_url="", index=None, countries=None, limit=5,
                 cache_dir=None, search_fn=None, progress=None):
    """Suggestions for many channels at once.

    channels: config channel dicts (uses "id", "name", optional "tvg_id").
    Returns [{"channel_id": id, "name": name, **suggest result}, ...] in input order.
    Gracenote-wide searches are cached per query, and if Channels DVR becomes
    unreachable, the rest continue with lineup matching only.
    """
    if index is None and countries:
        index = lineup_index(cdvr_url, countries, cache_dir=cache_dir)
    matcher = Matcher((index or {}).get("stations") or {})
    base_search = search_fn or search
    query_cache = {}

    def cached_search(url, query):
        key = query.lower()
        if key not in query_cache:
            query_cache[key] = base_search(url, query)
        return query_cache[key]

    results, url = [], cdvr_url
    for channel in channels or []:
        name = channel.get("name") or ""
        try:
            result = _suggest_with(matcher, name, url, channel.get("tvg_id") or "", limit,
                                   False, cached_search)
        except GracenoteUnreachable as e:
            log.warning("Channels DVR unreachable during bulk suggest: %s", e)
            url = ""   # stop trying the server; lineup matching still works
            result = _suggest_with(matcher, name, url, channel.get("tvg_id") or "", limit,
                                   False, cached_search)
        except Exception as e:   # one bad channel never stops the batch
            log.exception("Suggest failed for channel %r", name)
            result = {"status": ERROR, "reason": str(e), "best": None, "candidates": []}
        results.append(dict(result, channel_id=channel.get("id"), name=name))
        if progress:
            try:
                progress(len(results))
            except Exception:  # noqa: BLE001
                pass
    return results


# ----------------------------------------------------------------------
# Deep search (opt-in fallback)
# ----------------------------------------------------------------------

# Spelling variants Gracenote names use; each side is tried for the other.
SWAPS = [("new york", "nyc"), ("+", " plus"), (" plus", "+"), ("&", " and "), (" and ", " & "),
         ("television", "tv"), (" tv", ""), ("network", ""), ("channel", ""), ("east", ""), ("hd", "")]
DEEP_MAX_QUERIES = 24


def deep_queries(text):
    """Every reasonable way Gracenote might spell a channel, best first, at most DEEP_MAX_QUERIES.

    Gracenote search only returns stations whose names contain all the query words (about 10 at most, in a
    fixed order), so a missing or extra word hides the station. This tries the name, its spelling variants,
    the run-together form, word pairs and single distinctive words."""
    base = clean_query(search_phrase(text)) or clean_query(text)
    out = []

    def add(q):
        q = re.sub(r"\s+", " ", q).strip(" -:|")
        if len(q) >= 2 and q.lower() not in (x.lower() for x in out):
            out.append(q)

    call = name_callsign(text)[0]
    if call:
        add(call)                                                          # search_phrase drops "(KSHB)"
    add(base)
    low = base.lower()
    split = re.sub(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", " ", low)      # News12 -> News 12
    for form in (low, split):
        add(form)
        for a, b in SWAPS:                                                 # NYC for New York, + for Plus ...
            if a in form:
                add(re.sub(re.escape(a), b, form))
    add(re.sub(r"[^a-z0-9]", "", low))                                     # GustoTV
    # Multi-word places count as one word, so "new york" is never split into "new" and "york".
    words = [w.replace("_", " ") for w in re.findall(r"[a-z0-9+_]+", re.sub(r"\bnew york\b", "new_york", split))
             if w not in DROP_WORDS]

    def useful(ws):
        return any(len(w) >= 4 and w not in GENERIC and not w.isdigit() for w in ws)

    if len(words) > 1:
        for i in range(len(words)):                                        # drop one word at a time
            rest = words[:i] + words[i + 1:]
            if useful(rest):
                add(" ".join(rest))
    for w in sorted(words, key=len, reverse=True):                         # single distinctive words
        if useful([w]) and " " not in w:
            add(w)
    return out[:DEEP_MAX_QUERIES]


def deep_search(cdvr_url, text, limit=40, search_fn=None, workers=6):
    """Fuzzy fallback for a channel that normal matching cannot find: run every deep_queries() form, merge,
    and rank by name similarity times language (US English first). Slower: up to DEEP_MAX_QUERIES requests."""
    search_fn = search_fn or search
    queries = deep_queries(text)

    def one(q):
        try:
            return search_fn(cdvr_url, q)
        except GracenoteUnreachable:
            raise
        except GracenoteError:
            return []

    found = {}
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        for results in pool.map(one, queries):
            for st in results:
                if not unusable(st):
                    found.setdefault(st["station_id"], st)
    scored = []
    for st in found.values():
        score = name_score(text, st["name"], bare_call(st))
        if score >= 0.3:
            scored.append((score, st))
    scored.sort(key=lambda x: (-round(x[0], 2), kind_rank(x[1]), -language_weight(x[1]), x[1]["name"]))
    out = []
    for score, st in scored[:limit]:
        reason = "deep search"
        if foreign_label(st):
            reason += ", " + foreign_label(st)
        out.append(dict(st, confidence=round(min(score, 1.0), 2), reason=reason))
    return out


def lineup_stations(numbers, matcher, have=()):
    """The networks of a real TV lineup, for backups.for_lineup: [{"number", "name", "ids": [(station id, call
    sign)], "pacific": the ids that are Pacific feeds, "east": the network's own station in the index or ""}] in
    number order. The stations of one network (SD, HD, a Pacific feed: the same name once feed and
    quality words are gone) are one entry under its HD feed's number, else its lowest. `have`: the numbers channels already take
    there; a network with any of them is left out. A station with no name in the index is too."""
    by_id = matcher.by_id if matcher is not None else {}
    calls = numbers.get("station_calls", {})
    plain = {}      # a network's own (East) station anywhere in the index, for a stream that is not the Pacific feed
    for sid in sorted(by_id, key=lambda s: (s not in numbers.get("stations", {}), s)):
        plain.setdefault(frozenset(tokens(by_id[sid].get("name") or "")), sid)
    groups = {}
    for sid, num in numbers.get("stations", {}).items():
        full = (by_id.get(sid) or {}).get("name") or ""
        key = tokens(full) - {"pacific"}
        if not key:
            continue
        g = groups.setdefault(frozenset(key), {"number": num, "name": "", "ids": [], "numbers": set(), "pacific": set(),
                                               "east": plain.get(frozenset(key), "")})
        g["ids"].append((sid, calls.get(sid, "")))
        if "pacific" in tokens(full):
            g["pacific"].add(sid)
        g["numbers"].add(num)
        name = search_phrase(full)
        if name and (not g["name"] or len(name) < len(g["name"])):
            g["name"] = name                      # "CNN" over "CNN HD"
        g["number"] = _hd_first(numbers, [g["number"], num])
    taken = set(have)
    return sorted(({"number": g["number"], "name": g["name"], "ids": g["ids"], "pacific": g["pacific"],
                    "east": g["east"]} for g in groups.values()
                   if g["name"] and not g["numbers"] & taken), key=lambda g: float(g["number"]))
