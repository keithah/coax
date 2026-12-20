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
DVR_FAIL = 60.0               # after a failed read the next one waits this long (a hung DVR is not polled every TTL)
# "Watching ch7.1 from Den (Remux Running: 5s): ..." and, for an M3U source, "Watching ch4001 ESPN 2 from Den: buf=0%"
WATCHING = re.compile(r"^Watching ch\S+.*? from .")
_dvr = {"at": 0.0, "busy": False, "watchers": {}, "maps": {}, "_list_maps": {}, "_game_rows": {},
        "_game_devices": set(), "maps_at": 0.0, "failed_at": 0.0, "down": False, "game_error": False,
        "lineup_error": False}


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


def channel_of(device_id, number):
    """The coax channel id behind the DVR's channel `number` on source `device_id`, or None (not coax's, or not
    read yet: dvr_watchers fills the map while Status has a session)."""
    return (_dvr["maps"].get(device_id) or {}).get(str(number))


def _dvr_start(cfg, devices):
    threading.Thread(target=dvr_read, args=(cfg, devices), name="dvr-watchers", daemon=True).start()


def dvr_read(cfg, devices, call=None):
    """Read the DVR's activity now and remember who watches which coax channel. Never raises."""
    call = call or (lambda path: channels_dvr._call(cfg, "GET", path, timeout=5))
    found = {}
    try:
        streams = [s for s in (call("/dvr/activity") or {}).get("streams") or []
                   if (s.get("tuner") or {}).get("device_id") in devices and WATCHING.match(s.get("activity") or "")]
        if streams:
            if time.time() - _dvr["maps_at"] >= DVR_MAP_TTL:
                listed = {d: call("/devices/%s/channels" % d) or [] for d in devices}
                maps, game_rows = {}, {}
                for d, rows in listed.items():
                    by_number, games_here = {}, {}
                    for c in rows:
                        if not isinstance(c, dict):
                            continue
                        cid = str(c.get("ID") or "")
                        number = str(c.get("GuideNumber"))
                        if cid.startswith("coax-game-"):
                            games_here[number] = cid[len("coax-game-"):]
                        elif re.fullmatch(r"coax-\d+", cid):
                            by_number[number] = int(cid[5:])
                    maps[d] = by_number
                    if games_here:
                        game_rows[d] = games_here
                # Game channels have coax-game-<number> IDs, not coax-<numeric id>. Game numbers are reused
                # by later games while their channel ids are not, so keep the channel list cached and resolve
                # game numbers to their current channel id on every read. Otherwise a new game would briefly
                # fall back to the Docker gateway (172.21.0.1) or the old game's channel id.
                _dvr["_list_maps"] = maps
                _dvr["_game_rows"] = game_rows
                try:
                    from app.channels_dvr import device_id
                    from app.guide import output
                    _dvr["_game_devices"] = {device_id(lineup.get("id"), "ts")
                                             for lineup in cfg.get("lineups") or []
                                             if output.carries_games(lineup)
                                             and not output.lineup_direct_hls(cfg, lineup.get("id"))}
                    _dvr["lineup_error"] = False
                except Exception as exc:  # noqa: BLE001 - the cached game rows still match
                    if not _dvr.get("lineup_error"):
                        log.info("viewers: could not read lineups for game channels (%s); trying again later",
                                 type(exc).__name__)
                        _dvr["lineup_error"] = True
                    _dvr["_game_devices"] = set()
                _dvr["maps_at"] = time.time()
            maps = {d: dict(v) for d, v in _dvr["_list_maps"].items()}
            try:
                from app.sports import channels as games
                game_ids = {str(ch.get("number")): int(ch["id"]) for ch in games.channels()
                            if str(ch.get("id") or "").isdigit()}
                _dvr["game_error"] = False
            except Exception as exc:  # noqa: BLE001 - keep matching ordinary channels
                if not _dvr.get("game_error"):
                    log.info("viewers: could not read game channel ids (%s); trying again later",
                             type(exc).__name__)
                    _dvr["game_error"] = True
                game_ids = {}
            for d, rows in (_dvr["_game_rows"] or {}).items():
                for number, number_id in rows.items():
                    if number_id in game_ids:
                        maps.setdefault(d, {})[number] = game_ids[number_id]
            # A new game can use a number the cached channel list did not have yet, and a game takes a pool
            # number from an ordinary channel that list still shows. Match live streams only on DVR sources
            # that list game channels, so an ordinary channel on another source is never credited to a game.
            if game_ids:
                game_devices = set(_dvr["_game_rows"] or {}) | set(_dvr["_game_devices"] or set())
                for stream in streams:
                    tuner = stream.get("tuner") or {}
                    d, number = str(tuner.get("device_id") or ""), str(tuner.get("channel") or "")
                    if d in game_devices and d in maps and number in game_ids:
                        maps[d][number] = game_ids[number]
            _dvr["maps"] = maps
            found = watchers_from(streams, call("/dvr/clients/info") or [], maps)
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


def watchers_from(streams, clients, maps):
    """Match each watched stream to its coax channel (by the DVR's own channel numbers) and to the client the
    activity names (the connected one first, then the one seen last)."""
    by_name = {}
    for c in sorted(clients, key=lambda c: (bool(c.get("connected")), c.get("seen_at") or 0)):
        by_name[c.get("hostname")] = c
    ips = [ip for c in by_name.values() for ip in {c.get("local_ip"), c.get("remote_ip")} if ip]
    # An address several clients share (one household behind one router) names none of them.
    by_ip = {ip: c for c in by_name.values() for ip in (c.get("local_ip"), c.get("remote_ip")) if ips.count(ip) == 1}
    out = {}
    for s in streams:
        tuner = s["tuner"]
        cid = (maps.get(tuner.get("device_id")) or {}).get(str(tuner.get("channel")))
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
