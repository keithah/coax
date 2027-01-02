"""Who a viewer is, for the Status page: the host name its address resolves to and, for a public address, where it is and
whose network it is on.

Looked up in the background and cached for an hour, so the Status poll (every 3 s) never waits on DNS or ipinfo: the
first poll that sees an address shows it bare, a later one shows what was found. A LAN address has no place, so only
its name is looked up; a public one is located through egress.locate_ip (ipinfo, then ip-api, cached a day there).
"""
import ipaddress
import logging
import re
import socket
import threading
import time

from app import channels_dvr, egress

log = logging.getLogger("coax.viewers")

TTL = 3600.0
KEEP = 256                    # addresses remembered at most; the oldest go first
_known = {}                   # {ip: (when, {"host": str|None, "location": dict|None})}
_busy = set()                 # addresses being looked up now
_lock = threading.Lock()


def describe(ip, start=None):
    """What is known of this address: {} until a lookup has answered, then {"host", "location"}. Starts a lookup when
    nothing fresh is known and none is running; never waits for it."""
    if not ip:
        return {}
    now = time.time()
    with _lock:
        hit = _known.get(ip)
        go = not (hit and now - hit[0] < TTL) and ip not in _busy
        if go:
            _busy.add(ip)
    if go:
        (start or _start)(ip)
    return dict(hit[1]) if hit else {}


def _start(ip):
    threading.Thread(target=resolve, args=(ip,), name="viewer-lookup", daemon=True).start()


def resolve(ip):
    """Look the address up now and remember the answer. Either half may be None; neither ever raises."""
    info = {"host": None, "location": None}
    try:
        try:
            addr = ipaddress.ip_address(ip)
            addr = getattr(addr, "ipv4_mapped", None) or addr
        except ValueError:
            addr = None
        try:
            name = socket.gethostbyaddr(str(addr or ip))[0]
            if name and name != str(addr or ip):
                info["host"] = name
        except (OSError, UnicodeError):
            pass
        if addr is not None and addr.is_global:
            found = egress.locate_ip(str(addr))
            if found:
                info["location"] = {k: found.get(k) for k in ("city", "region", "country", "org")}
    except Exception as exc:  # noqa: BLE001 - a name and a place are niceties; Status never depends on them
        log.info("viewers: could not look up %s (%s)", ip, type(exc).__name__)
    finally:
        with _lock:
            _known[ip] = (time.time(), info)
            _busy.discard(ip)
            if len(_known) > KEEP:
                for old in sorted(_known, key=lambda k: _known[k][0])[:len(_known) - KEEP]:
                    del _known[old]
    return info


# ---------------------------------------------------------------- who watches through Channels DVR
# coax only sees Channels DVR's own connection (often a Docker gateway address). The people are behind it: the DVR's
# activity names the client watching each channel, and its client list has that client's address and device.

DVR_TTL = 10.0                # the activity is read at most this often, and only while Status is open
DVR_MAP_TTL = 300.0           # the DVR's channel numbers for coax's sources
DVR_MAP_RETRY = 30.0          # read again this soon for a watched number the map lacks
DUE_EARLY = 60.0              # a recording counts this long before it starts: the DVR can tune early
DVR_FAIL = 60.0               # after a failed read the next one waits this long (a hung DVR is not polled every TTL)
# "Watching ch7.1 from Den (Remux Running: 5s): ..." and, for an M3U source, "Watching ch4001 ESPN 2 from Den: buf=0%"
WATCHING = re.compile(r"^Watching ch\S+.*? from .")
_dvr = {"at": 0.0, "busy": False, "watchers": {}, "maps": {}, "maps_at": 0.0, "failed_at": 0.0, "down": False}


def dvr_watchers(cfg, lineup_ids, start=None):
    """{coax channel id: [{"name", "ip", "device", "platform"}]} for the channels someone watches through Channels
    DVR, as last read. Starts a new read when that is older than DVR_TTL and none is running; never waits for it.
    A read three times that old is dropped when the new one starts: the first polls after a quiet spell name nobody
    until it lands, while a slow read under way keeps showing the last one."""
    devices = [channels_dvr.device_id(i) for i in lineup_ids]
    if not ((cfg.get("channels_dvr") or {}).get("url") or "").strip() or not devices:
        return {}
    with _lock:
        age = time.time() - _dvr["at"]
        cooling = _dvr.get("down") and time.time() - _dvr.get("failed_at", 0.0) < DVR_FAIL
        go = age >= DVR_TTL and not _dvr["busy"] and not cooling
        if go:
            _dvr["busy"] = True
            if age >= 3 * DVR_TTL:        # Status reopened: yesterday's viewers are no one. A slow read keeps its last.
                _dvr["watchers"] = {}
    if go:
        (start or _dvr_start)(cfg, list(devices))
    return _dvr["watchers"]


_games = {}                     # game-<n> -> the channel id it last had


def channel_of(device_id, number):
    """The coax channel id behind the DVR's channel `number` on source `device_id`, or None (not coax's, or not
    read yet: dvr_watchers fills the map while Status has a session)."""
    return _channel_id((_dvr["maps"].get(device_id) or {}).get(str(number)))


def _channel_id(mapped):
    """A game channel is mapped by its number (game-<n>), which later games reuse: its channel id is read at each use."""
    if not isinstance(mapped, str):
        return mapped
    from app.sports import channels as sportchannels
    ch = sportchannels.find(uuid=mapped)
    if ch:
        _games[mapped] = ch["id"]
    return _games.get(mapped)     # a game past its end is still being watched by whoever has it open


def _dvr_start(cfg, devices):
    threading.Thread(target=dvr_read, args=(cfg, devices), name="dvr-watchers", daemon=True).start()


def _numbers(call, device):
    """{the DVR's channel number: coax channel id, or "game-<n>"} of one of coax's sources."""
    return {str(c.get("GuideNumber")): int(m[2]) if not m[1] else "game-" + m[2]
            for c in call("/devices/%s/channels" % device) or []
            if (m := re.fullmatch(r"coax-(game-)?(\d+)", str(c.get("ID") or "")))}


def recorded(cfg, channel, ip, call=None):
    """Whether a tune from this address is, or may be, Channels DVR's for a recording due on this coax channel now. Read
    at a tune, which waits for it, so with a short timeout; a DVR that does not answer counts as recording (the channel
    then gets a stream of its own)."""
    if not ((cfg.get("channels_dvr") or {}).get("url") or "").strip():
        return False
    from app import hdhr
    if not hdhr._from_dvr(cfg, ip):
        return False      # an app's or Plex's tune
    # missing_ok: a lineup that is not in Channels DVR records nothing
    call = call or (lambda path: channels_dvr._call(cfg, "GET", path, timeout=2, missing_ok=True))
    try:
        now = time.time()
        due = {(j.get("DeviceID") or "", str(n)) for j in call("/dvr/jobs") or [] if not j.get("Skipped")
               and float(j.get("Time") or 0) - DUE_EARLY <= now < float(j.get("Time") or 0) + float(j.get("Duration") or 0)
               for n in [j.get("Channel"), *(j.get("Channels") or [])] if n}
        mine = {str(channel.get("id")), str(channel.get("uuid"))}      # a game channel is mapped by its number
        # A job says its source only when it is tied to one.
        return bool(due) and any(str(cid) in mine and due & {("", number), (device, number)}
                                 for device in (channels_dvr.device_id(l["id"]) for l in cfg.get("lineups") or [])
                                 for number, cid in _numbers(call, device).items())
    except Exception as exc:  # noqa: BLE001 - a tune never fails on this
        log.info("viewers: could not read the recordings from Channels DVR (%s)", type(exc).__name__)
        return True


def dvr_read(cfg, devices, call=None):
    """Read the DVR's activity now and remember who watches which coax channel. Never raises."""
    call = call or (lambda path: channels_dvr._call(cfg, "GET", path, timeout=5))
    found = {}
    try:
        streams = [s for s in (call("/dvr/activity") or {}).get("streams") or []
                   if (s.get("tuner") or {}).get("device_id") in devices and WATCHING.match(s.get("activity") or "")]
        if streams:
            # A watched number the map lacks is a channel added since it was read (a game goes up during the day).
            age = time.time() - _dvr["maps_at"]
            if age >= DVR_MAP_TTL or age >= DVR_MAP_RETRY and any(
                    str(s["tuner"].get("channel")) not in _dvr["maps"].get(s["tuner"]["device_id"], {}) for s in streams):
                # Over the old map: a game gone from the DVR's list at its end can still be playing.
                _dvr["maps"] = {d: _dvr["maps"].get(d, {}) | _numbers(call, d) for d in devices}
                _dvr["maps_at"] = time.time()
            found = watchers_from(streams, call("/dvr/clients/info") or [], _dvr["maps"])
    except Exception as exc:  # noqa: BLE001 - Status shows the DVR's own connection when this fails
        if not _dvr.get("down"):
            log.info("viewers: could not read who is watching from Channels DVR (%s); trying again later",
                     type(exc).__name__)
        with _lock:
            _dvr["down"], _dvr["failed_at"] = True, time.time()
            found = _dvr["watchers"]      # a hung DVR names nobody new; the last reading stands
    else:
        with _lock:
            _dvr["down"] = False
    finally:
        with _lock:
            _dvr.update(watchers=found, at=time.time(), busy=False)
    return found


def _address(text):
    try:
        return str(ipaddress.ip_address(text.strip("[]")))
    except ValueError:
        return ""


def unique_client(rows):
    """Repeated observations of the same device can agree, even if the DVR retained both rows."""
    if len(rows) < 2:
        return rows[0] if rows else {}
    first = rows[0]
    ids = {c.get("id") or c.get("cid") or c.get("ID") for c in rows}
    if len(ids) > 1:
        return {}
    ident = next(iter(ids))
    if not first.get("hostname") or not (first.get("local_ip") or first.get("remote_ip")
                                         or (isinstance(ident, str) and ident)):
        return {}
    if any(any(c.get(k) != first.get(k) for k in ("hostname", "local_ip", "remote_ip", "seen_from"))
           for c in rows[1:]):
        return {}
    return max(rows, key=lambda c: (bool(c.get("connected")), c.get("seen_at") if isinstance(c.get("seen_at"), (int, float)) else 0))


def client_names(clients):
    """Resolve activity names without assigning one client's address to a shared alias."""
    matches = {}
    for c in clients:
        host = c.get("hostname")
        alias = c.get("alias") or c.get("Alias")
        for name in (host, alias if alias != host else None):
            if isinstance(name, str) and name:
                matches.setdefault(name, []).append(c)
    result = {}
    for name, rows in matches.items():
        if len(rows) > 1 and all(c.get("hostname") == name for c in rows):
            rows = [c for c in rows if c.get("connected")] or rows
        result[name] = unique_client(rows)
    return result


def watchers_from(streams, clients, maps):
    """Match each watched stream to its coax channel (by the DVR's own channel numbers) and to the client the
    activity names. A duplicate hostname needs one connected client."""
    by_name = client_names(clients)
    ips = {}
    for c in clients:
        for ip in {c.get("local_ip"), c.get("remote_ip")}:
            if ip:
                ips.setdefault(ip, []).append(c)
    # An address several clients share (one household behind one router) names none of them.
    by_ip = {ip: unique_client(rows) for ip, rows in ips.items()}
    out = {}
    for s in streams:
        tuner = s["tuner"]
        cid = _channel_id((maps.get(tuner.get("device_id")) or {}).get(str(tuner.get("channel"))))
        # The viewer follows the last " from " (a channel's name can hold one too). A client's own name can end in
        # "(2)": take the longest known client the text names there, else the text up to " (" or ": ". A player that
        # is no Channels client is an address.
        tail = s["activity"].rsplit(" from ", 1)[1]
        name = max((h for h in by_name if h and (tail == h or tail.startswith((h + " (", h + ":")))), key=len,
                   default=re.split(r" \(|: |:$", tail)[0])
        c = by_name.get(name) or by_ip.get(_address(name)) or {"remote_ip": _address(name)}
        name = c.get("hostname") or name
        if cid is not None:
            out.setdefault(cid, []).append({"name": name, "ip": c.get("local_ip") or c.get("remote_ip") or "",
                                            "device": c.get("device") or "", "platform": c.get("platform") or ""})
    return out
