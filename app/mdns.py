"""mDNS (DNS-SD) advertisement for coax on the LAN: _coax._tcp.local.

Kodi and other apps browse this name, then read the TXT url (http://<ip>:<port>) or the SRV/A/AAAA records.
One responder answers every query on UDP 5353 over IPv4 and IPv6 (where the host has IPv6 multicast). It runs on
all network cards (like the HDHomeRun/SSDP listeners) and stops without noise when the port is taken or no card
can join the multicast group.
"""

import ipaddress
import logging
import re
import socket
import struct
import threading
import zlib
from urllib.parse import urlsplit

log = logging.getLogger("coax.mdns")

SERVICE = "_coax._tcp.local"
SERVICES = "_services._dns-sd._udp.local"
GROUP, GROUP6, PORT = "224.0.0.251", "ff02::fb", 5353
TYPE_A, TYPE_PTR, TYPE_TXT, TYPE_AAAA, TYPE_SRV, TYPE_ANY = 1, 12, 16, 28, 33, 255
CLASS_IN = 1
CACHE_FLUSH = 0x8001
TTL = 120


def _name(text):
    labels = [p for p in text.strip(".").split(".") if p]
    return b"".join(bytes([len(p.encode("utf-8"))]) + p.encode("utf-8") for p in labels) + b"\x00"


def _read_name(data, pos):
    """(name, next position) of a DNS name, or (None, pos) when malformed or a compression loop."""
    labels, seen, end, jumped = [], set(), None, False
    while pos < len(data) and len(labels) < 128:
        if pos in seen:
            return None, pos
        seen.add(pos)
        length = data[pos]
        if length == 0:
            return ".".join(labels), (end if jumped else pos + 1)
        if length & 0xC0 == 0xC0:   # pointer
            if pos + 1 >= len(data):
                return None, pos
            if not jumped:
                end = pos + 2
                jumped = True
            pos = ((length & 0x3F) << 8) | data[pos + 1]
            continue
        if length & 0xC0:           # reserved label type
            return None, pos
        if length > 63 or pos + 1 + length > len(data):
            return None, pos
        labels.append(data[pos + 1:pos + 1 + length].decode("utf-8", "replace"))
        pos += 1 + length
    return None, pos


def query_names(packet):
    """[(name, qtype)] of a DNS query, lower cased; [] when the packet is not a query."""
    if len(packet) < 12:
        return []
    _, flags, qd, _, _, _ = struct.unpack(">HHHHHH", packet[:12])
    if flags & 0x8000 or qd == 0 or qd > 64:
        return []
    out, pos = [], 12
    for _ in range(qd):
        name, pos = _read_name(packet, pos)
        if name is None or pos + 4 > len(packet):
            return []
        qtype, _qclass = struct.unpack(">HH", packet[pos:pos + 4])
        pos += 4
        out.append((name.lower(), qtype))
    return out


def _rr(name, rtype, rclass, ttl, rdata):
    return _name(name) + struct.pack(">HHIH", rtype, rclass, ttl, len(rdata)) + rdata


def _txt(entries):
    out = b""
    for key, value in entries.items():
        item = ("%s=%s" % (key, value)).encode("utf-8")
        if len(item) > 255:
            continue
        out += bytes([len(item)]) + item
    return out


def _label(text):
    clean = re.sub(r"[^A-Za-z0-9 -]+", "-", text).strip(" -") or "coax"
    return clean[:40]


def _instance():
    return "Coax " + _label(socket.gethostname())


def _port(config):
    server = (config or {}).get("server") or {}
    base = (server.get("base_url") or "").strip()
    if base:
        try:
            found = urlsplit(base).port
            if found:
                return found
        except ValueError:
            pass
    try:
        return int(server.get("port") or 7780)
    except (TypeError, ValueError):
        return 7780


def reply(config, packet, ip):
    """The mDNS answer packet for one query from ip (IPv4 or IPv6), or None when no answer is needed."""
    try:
        if not ip:
            return None
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return None
        names = query_names(packet)
        if not names:
            return None
        port = _port(config)
        instance = "%s.%s" % (_instance(), SERVICE)
        service_key = "%s.%s" % (_instance(), SERVICE)
        host = "coax-%08x.local" % (zlib.crc32(service_key.encode("utf-8")) & 0xFFFFFFFF)
        txt = _txt({"url": "http://%s:%d" % ("[%s]" % addr.compressed if addr.version == 6 else addr.compressed, port),
                    "path": "/pvr/v1", "name": _instance(), "version": "1"})
        srv = struct.pack(">HHH", 0, 0, port) + _name(host)
        address_rr = _rr(host, TYPE_AAAA if addr.version == 6 else TYPE_A, CACHE_FLUSH, TTL, addr.packed)
        records, seen = [], set()

        def add(record, key):
            if key not in seen:
                seen.add(key)
                records.append(record)

        for name, qtype in names:
            if name == SERVICE and qtype in (TYPE_PTR, TYPE_ANY):
                add(_rr(SERVICE, TYPE_PTR, CLASS_IN, TTL, _name(instance)), ("ptr", SERVICE))
                add(_rr(instance, TYPE_SRV, CACHE_FLUSH, TTL, srv), ("srv", instance))
                add(_rr(instance, TYPE_TXT, CACHE_FLUSH, TTL, txt), ("txt", instance))
                add(address_rr, ("addr", host))
            elif name == SERVICES and qtype in (TYPE_PTR, TYPE_ANY):
                add(_rr(SERVICES, TYPE_PTR, CLASS_IN, TTL, _name(SERVICE)), ("services", SERVICES))
            elif name == instance.lower() and qtype in (TYPE_SRV, TYPE_TXT, TYPE_ANY):
                add(_rr(instance, TYPE_SRV, CACHE_FLUSH, TTL, srv), ("srv", instance))
                add(_rr(instance, TYPE_TXT, CACHE_FLUSH, TTL, txt), ("txt", instance))
            elif name == host.lower() and qtype in (TYPE_A, TYPE_AAAA, TYPE_ANY):
                add(address_rr, ("addr", host))
        if not records:
            return None
        return struct.pack(">HHHHHH", 0, 0x8400, 0, len(records), 0, 0) + b"".join(records)
    except Exception:  # noqa: BLE001 - one bad packet never ends discovery
        log.exception("mDNS reply failed")
        return None


def _local_ip(address):
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(address)      # the card that reaches this client is the card we advertise
        ip = probe.getsockname()[0]
        probe.close()
    except OSError:
        ip = None
    if not ip or ip.startswith("127.") or ip.startswith("169.254."):
        ip = _fallback_ip(address)
    return ip


def _local_ip6(address, scope):
    try:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        probe.connect((address, PORT, 0, scope))
        ip = probe.getsockname()[0]
        probe.close()
    except OSError:
        return None
    if not ip or ip.startswith("::1") or ip == "::" or ip.lower().startswith("fe80:"):
        return None   # a link-local URL needs a zone the TXT record cannot carry safely
    return ip


def serve(sock, get_config, family=socket.AF_INET):
    while True:
        try:
            data, address = sock.recvfrom(9000)
            cfg = get_config() or {}
            if family == socket.AF_INET6:
                ip = _local_ip6(address[0], address[3] if len(address) > 3 else 0)
            else:
                ip = _local_ip(address)
            answer = reply(cfg, data, ip)
            if answer:
                if address[1] == PORT:
                    # Standard mDNS: multicast replies for queries sent from 5353.
                    try:
                        if family == socket.AF_INET6:
                            sock.sendto(answer, (GROUP6, PORT, 0, address[3] if len(address) > 3 else 0))
                        else:
                            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                            sock.sendto(answer, (GROUP, PORT))
                    except OSError:
                        sock.sendto(answer, address)
                else:
                    sock.sendto(answer, address)
        except OSError:
            continue
        except Exception:  # noqa: BLE001 - one bad request never ends the responder
            log.exception("mDNS listener failed")


def _fallback_ip(address):
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect((GROUP, PORT))
        ip = probe.getsockname()[0]
        probe.close()
        return ip
    except OSError:
        return address[0]


def _start_ipv6(store):
    if not hasattr(socket, "AF_INET6"):
        return None
    sock = None
    try:
        join_group = getattr(socket, "IPV6_JOIN_GROUP", None)
        proto = getattr(socket, "IPPROTO_IPV6", None)
        if join_group is None or proto is None:
            return None
        sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(proto, socket.IPV6_V6ONLY, 1)
        except OSError:
            pass
        sock.bind(("::", PORT))
        joined = False
        for index, _card in socket.if_nameindex():
            try:
                mreq = socket.inet_pton(socket.AF_INET6, GROUP6) + struct.pack("@I", index)
                sock.setsockopt(proto, join_group, mreq)
                joined = True
            except (OSError, ValueError):
                pass   # lo, a card without IPv6, or a platform without the group
        if not joined:
            sock.close()
            return None
        threading.Thread(target=serve, args=(sock, store.get, socket.AF_INET6),
                         name="mDNS discovery IPv6", daemon=True).start()
        return sock
    except (OSError, AttributeError) as exc:
        if sock is not None:
            sock.close()
        log.debug("mDNS IPv6 discovery off: %s", exc)
        return None


def start(store):
    """Listen for mDNS queries on UDP 5353; None when no socket can listen."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", PORT))
    except OSError as exc:
        sock.close()
        log.warning("mDNS discovery off: cannot listen on UDP port %d: %s", PORT, exc)
        return _start_ipv6(store)
    joined = False
    for index, _card in socket.if_nameindex():
        try:   # ip_mreqn: group, any local address, the card
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                            socket.inet_aton(GROUP) + socket.inet_aton("0.0.0.0") + struct.pack("@i", index))
            joined = True
        except OSError:
            pass   # lo, a card without IPv4, or a platform without ip_mreqn
    if not joined:
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                            socket.inet_aton(GROUP) + socket.inet_aton("0.0.0.0"))
            joined = True
        except OSError as exc:
            sock.close()
            log.warning("mDNS discovery off: cannot join %s: %s", GROUP, exc)
            return _start_ipv6(store)
    threading.Thread(target=serve, args=(sock, store.get), name="mDNS discovery", daemon=True).start()
    _start_ipv6(store)
    return sock
