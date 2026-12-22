"""mDNS (DNS-SD) advertisement for coax on the LAN: _coax._tcp.local.

Kodi and other apps browse this name, then read the TXT url (coax's Base URL) or the SRV/A records. One responder
answers every query on UDP 5353 over IPv4 (and IPv6, answered with the same IPv4 address: coax's HTTP server
listens on IPv4). It runs on all network cards (like the HDHomeRun/SSDP listeners) and stops without noise when the
port is taken or no card can join the multicast group.

Answers go to whoever asked, as the SSDP listener answers: the discovery compose files give coax a listen-only card
whose only address is the LAN's broadcast address, so it hears the query and has no route back. A query from the
mDNS port is answered by multicast as well, so other listeners may cache it.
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
TYPE_A, TYPE_PTR, TYPE_TXT, TYPE_SRV, TYPE_ANY = 1, 12, 16, 33, 255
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


def parse_query(packet):
    """(id, [(name, qtype)], the question section's bytes) of a DNS query, names lower cased; None when the packet
    is not a query or cannot be read."""
    if len(packet) < 12:
        return None
    qid, flags, qd, _, _, _ = struct.unpack(">HHHHHH", packet[:12])
    if flags & 0x8000 or qd == 0 or qd > 64:
        return None
    out, pos = [], 12
    for _ in range(qd):
        name, end = _read_name(packet, pos)
        if name is None or end + 4 > len(packet):
            return None
        qtype, _qclass = struct.unpack(">HH", packet[end:end + 4])
        pos = end + 4
        out.append((name.lower(), qtype))
    # The question is written again rather than copied: a query name may use a compression pointer, and those bytes
    # would point at nothing in the answer.
    question = b"".join(_name(name) + struct.pack(">HH", qtype, CLASS_IN) for name, qtype in out)
    return qid, out, question


def query_names(packet):
    """[(name, qtype)] of a DNS query, lower cased; [] when the packet is not a query."""
    parsed = parse_query(packet)
    return parsed[1] if parsed else []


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


def _advert(config, probe):
    """(url, the IPv4 address to name, or None) coax advertises: its Base URL, the address Settings says reaches
    it (required for coax's own playlists, and the only reachable one when coax sits on Docker's bridge network),
    else http://<the card that reaches this querier>:<port>."""
    base = str(((config or {}).get("server") or {}).get("base_url") or "").strip().rstrip("/")
    try:
        probe_addr = ipaddress.IPv4Address(probe or "")
    except ipaddress.AddressValueError:
        probe_addr = None
    if base:
        try:
            found = ipaddress.IPv4Address(urlsplit(base).hostname or "")
        except (ValueError, ipaddress.AddressValueError):
            found = None     # a name: the url carries it, and the A record falls back to the querying card
        return base, found or probe_addr
    if probe_addr is None:
        return "", None      # no Base URL and no IPv4 card: nothing a client could reach
    return "http://%s:%d" % (probe, _port(config)), probe_addr


def reply(config, packet, ip, cache_flush=True, server_id=""):
    """The mDNS answer packet for one query asked of ip (the card that reaches the querier), or None when no
    answer is needed.

    cache_flush: the records may replace a cached copy (a query sent from the mDNS port, which is a multicast
    answer). A legacy query, from another port, gets its own id and question back and plain IN records, as
    RFC 6762 asks."""
    try:
        if not ip:
            return None
        parsed = parse_query(packet)
        if parsed is None:
            return None
        qid, names, question = parsed
        port = _port(config)
        url, told = _advert(config, ip)
        if not url:
            return None
        label = _instance()
        instance = "%s.%s" % (label, SERVICE)
        host = "coax-%08x.local" % (zlib.crc32(instance.encode("utf-8")) & 0xFFFFFFFF)
        txt = _txt({"url": url, "path": "/pvr/v1", "client": "/client/v1", "id": server_id, "name": label,
                    "version": "1"})
        srv = struct.pack(">HHH", 0, 0, port) + _name(host)
        rclass = CACHE_FLUSH if cache_flush else CLASS_IN
        # An A record and never AAAA: coax's HTTP server listens on IPv4, so an IPv6 address would be a URL no
        # client could play.
        address_rr = _rr(host, TYPE_A, rclass, TTL, told.packed) if told is not None else None
        records, seen = [], set()

        def add(record, key):
            if record is not None and key not in seen:
                seen.add(key)
                records.append(record)

        for name, qtype in names:
            if name == SERVICE and qtype in (TYPE_PTR, TYPE_ANY):
                add(_rr(SERVICE, TYPE_PTR, CLASS_IN, TTL, _name(instance)), ("ptr", SERVICE))
                add(_rr(instance, TYPE_SRV, rclass, TTL, srv), ("srv", instance))
                add(_rr(instance, TYPE_TXT, rclass, TTL, txt), ("txt", instance))
                add(address_rr, ("addr", host))
            elif name == SERVICES and qtype in (TYPE_PTR, TYPE_ANY):
                add(_rr(SERVICES, TYPE_PTR, CLASS_IN, TTL, _name(SERVICE)), ("services", SERVICES))
            elif name == instance.lower() and qtype in (TYPE_SRV, TYPE_TXT, TYPE_ANY):
                add(_rr(instance, TYPE_SRV, rclass, TTL, srv), ("srv", instance))
                add(_rr(instance, TYPE_TXT, rclass, TTL, txt), ("txt", instance))
            elif name == host.lower() and qtype in (TYPE_A, TYPE_ANY):
                add(address_rr, ("addr", host))
        if not records:
            return None
        return struct.pack(">HHHHHH", qid, 0x8400, len(names), len(records), 0, 0) + question + b"".join(records)
    except Exception:  # noqa: BLE001 - one bad packet never ends discovery
        log.exception("mDNS reply failed")
        return None


def _local_ip(address):
    """The IPv4 address of the card that reaches this querier, else the one with the default route; "" when
    neither (a host with no IPv4 at all)."""
    probe = None
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect((address[0], 9))      # a route lookup, no packet: the card that reaches this client
        ip = probe.getsockname()[0]
    except OSError:
        ip = ""
    finally:
        if probe is not None:
            probe.close()
    if not ip or ip.startswith("127.") or ip.startswith("169.254."):
        ip = _default_ip()
    return ip


def _default_ip():
    """The IPv4 address of the card with the default route; "" when there is none."""
    probe = None
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect((GROUP, PORT))
        ip = probe.getsockname()[0]
    except OSError:
        return ""
    finally:
        if probe is not None:
            probe.close()
    return "" if ip.startswith("127.") else ip


def serve(sock, get_config, multicast=(GROUP, PORT), server_id=""):
    while True:
        try:
            data, address = sock.recvfrom(9000)
            cfg = get_config() or {}
            answer = reply(cfg, data, _local_ip(address), cache_flush=address[1] == PORT,
                           server_id=server_id)
            if not answer:
                continue
            if address[1] == PORT:
                # A query from the mDNS port expects a multicast answer (RFC 6762), so every listener may cache it.
                # The unicast copy below is what actually reaches the querier on the discovery card, which has no
                # route back to the LAN; a duplicate answer costs nothing.
                try:
                    sock.sendto(answer, multicast)
                except OSError:
                    pass
            sock.sendto(answer, address)
        except OSError:
            continue
        except Exception:  # noqa: BLE001 - one bad request never ends the responder
            log.exception("mDNS listener failed")


def _start_ipv6(store, server_id):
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
        threading.Thread(target=serve, args=(sock, store.get, (GROUP6, PORT, 0, 0), server_id),
                         name="mDNS discovery IPv6", daemon=True).start()
        return sock
    except (OSError, AttributeError) as exc:
        if sock is not None:
            sock.close()
        log.debug("mDNS IPv6 discovery off: %s", exc)
        return None


def start(store, server_id):
    """Listen for mDNS queries on UDP 5353; None when no socket can listen."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", PORT))
    except OSError as exc:
        sock.close()
        log.warning("mDNS discovery off: cannot listen on UDP port %d: %s", PORT, exc)
        return _start_ipv6(store, server_id)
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
            return _start_ipv6(store, server_id)
    threading.Thread(target=serve, args=(sock, store.get, (GROUP, PORT), server_id), name="mDNS discovery",
                     daemon=True).start()
    _start_ipv6(store, server_id)
    return sock
