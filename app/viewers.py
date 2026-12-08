"""Who a viewer is, for the Status page: the host name its address resolves to and, for a public address, where it is.

Looked up in the background and cached for an hour, so the Status poll (every 3 s) never waits on DNS or ipinfo: the
first poll that sees an address shows it bare, a later one shows what was found. A LAN address has no place, so only
its name is looked up; a public one is located through egress.locate_ip (ipinfo, then ip-api, cached a day there).
"""
import ipaddress
import logging
import socket
import threading
import time

from app import egress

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
                info["location"] = {k: found.get(k) for k in ("city", "region", "country")}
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
