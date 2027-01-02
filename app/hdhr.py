"""HDHomeRun tuner emulation, one tuner device per lineup, for Plex Live TV (and Emby or Jellyfin set up as an
HDHomeRun): /hdhr/<lineup>/discover.json, lineup.json, lineup_status.json, device.xml. Found by the UDP 65001 search real tuners answer, by SSDP
(what Plex-focused emulators answer), or added by address.

Channels play through /stream/<uuid>.ts like the lineup's M3U, so a tune is a hub tune like any other.
"""

import logging
import re
import socket
import struct
import threading
import time
import zlib
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from app import channels_dvr
from app.auth import is_local_ip
from app.guide import output
from app.providers import is_enabled, tuners, usable_lines

log = logging.getLogger("coax.hdhr")

_SURROGATES = re.compile("[\ud800-\udfff]")   # a surrogate in a lineup name must not crash device.xml's encode

UNLIMITED_TUNERS = 10   # what a device says when a provider line has no stream limit (an app needs a number)


_ID_CHECK = (0xA, 0x5, 0xF, 0x6, 0x7, 0xC, 0x1, 0xB, 0x9, 0x2, 0x8, 0xD, 0x4, 0x3, 0xE, 0x0)


def device_id(lineup_id):
    """Eight hex digits, stable per lineup (Plex keeps its DVR setup by device id), with the last digit set so
    the id passes libhdhomerun's hdhomerun_discover_validate_device_id, as a real tuner's does."""
    n = zlib.crc32(("coax-" + _SURROGATES.sub("", str(lineup_id))).encode("utf-8")) & 0xFFFFFFF0
    check = 0
    for shift in (28, 20, 12, 4):
        check ^= _ID_CHECK[(n >> shift) & 0xF]
    for shift in (24, 16, 8):
        check ^= (n >> shift) & 0xF
    return "%08X" % (n | check)


def tuner_count(config):
    """How many streams the providers switched on can play at once, UNLIMITED_TUNERS when there is no limit."""
    from app.hub import Hub
    through_dvr = tuners.via_dvr(config)
    total = 0
    for provider in config.get("providers") or []:
        if not is_enabled(provider) or str(provider.get("id")) in through_dvr:
            continue
        if provider.get("type") == "dvrhdhr" and not channels_dvr.is_on(config):
            continue
        limits = [int(line.get("max_streams") or 0) for line in usable_lines(provider)]
        # 0 is no limit: a line without one, a provider without lines (a plain M3U), FastChannels.
        lines = 0 if provider.get("type") == "fastchannels" or not limits or 0 in limits else sum(limits)
        cap = Hub._provider_cap(provider)
        n = min(lines, cap) if lines and cap else lines or cap
        if n == 0:
            return UNLIMITED_TUNERS
        total += n
    return max(1, total)


def enabled_lineups(config):
    return [l for l in config.get("lineups") or [] if l.get("enabled", True) is not False]


def discover(config, lineup, base, root=False):
    """root: the device as served at the root, for an address typed without a path."""
    url = _SURROGATES.sub("", base if root else "%s/hdhr/%s" % (base, lineup["id"]))
    return {
        "FriendlyName": "coax %s" % _SURROGATES.sub("", str(lineup.get("name") or lineup["id"])), "Manufacturer": "Silicondust",
        "ModelNumber": "HDTC-2US", "FirmwareName": "hdhomeruntc_atsc", "FirmwareVersion": "20200101",
        "DeviceID": device_id(lineup["id"]), "DeviceAuth": "coax", "BaseURL": url,
        "LineupURL": url + "/lineup.json", "TunerCount": tuner_count(config),
    }


def lineup_json(config, lineup_id, base):
    base = _SURROGATES.sub("", base)
    rows = output.dvr_rows(config, output.numbered(config, lineup_id))
    numbers = output.row_numbers(rows)   # Plex keys channels by number
    return [{"GuideNumber": number, "GuideName": name, "URL": "%s/stream/%s.ts" % (base, ch["uuid"])}
            for (ch, _n, name), number in zip(rows, numbers)]


LINEUP_STATUS = {"ScanInProgress": 0, "ScanPossible": 0, "Source": "Cable", "SourceList": ["Cable"]}


def device_xml(config, lineup, base, root=False):
    d = discover(config, lineup, base, root)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<root xmlns="urn:schemas-upnp-org:device-1-0">\n'
            '  <specVersion><major>1</major><minor>0</minor></specVersion>\n'
            '  <URLBase>%s</URLBase>\n'
            '  <device>\n'
            '    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>\n'
            '    <friendlyName>%s</friendlyName>\n'
            '    <manufacturer>Silicondust</manufacturer>\n'
            '    <modelName>HDTC-2US</modelName>\n'
            '    <modelNumber>HDTC-2US</modelNumber>\n'
            '    <serialNumber>%s</serialNumber>\n'
            '    <UDN>uuid:%s</UDN>\n'
            '  </device>\n'
            '</root>\n') % (escape(_SURROGATES.sub("", d["BaseURL"])), escape(_SURROGATES.sub("", d["FriendlyName"])),
                            d["DeviceID"], d["DeviceID"])


# -- UDP discovery, as a real tuner answers it
DISCOVER_PORT = 65001
DISCOVER_REQ, DISCOVER_RPY = 0x0002, 0x0003
TAG_DEVICE_TYPE, TAG_DEVICE_ID, TAG_TUNER_COUNT = 0x01, 0x02, 0x10
TAG_LINEUP_URL, TAG_BASE_URL, TAG_DEVICE_AUTH_STR, TAG_MULTI_TYPE = 0x27, 0x2A, 0x2B, 0x2D
TYPE_TUNER, WILDCARD = 0x00000001, 0xFFFFFFFF


def _tlv(tag, value):
    n = len(value)
    length = bytes([n]) if n <= 127 else bytes([(n & 0x7F) | 0x80, n >> 7])
    return bytes([tag]) + length + value


def frame(kind, payload):
    """type and length big endian, then the tags, then a CRC-32 of all of it, little endian."""
    head = struct.pack(">HH", kind, len(payload)) + payload
    return head + struct.pack("<I", zlib.crc32(head))


def parse(packet):
    """(type, {tag: value}) of a valid frame, else None."""
    if len(packet) < 8:
        return None
    kind, size = struct.unpack(">HH", packet[:4])
    if len(packet) != 8 + size or struct.unpack("<I", packet[-4:])[0] != zlib.crc32(packet[:-4]):
        return None
    tags, pos, end = {}, 4, 4 + size
    while pos + 2 <= end:
        tag, n = packet[pos], packet[pos + 1]
        pos += 2
        if n & 0x80:
            if pos >= end:
                return None
            n = (n & 0x7F) | (packet[pos] << 7)
            pos += 1
        if pos + n > end:
            return None
        tags[tag] = packet[pos:pos + n]
        pos += n
    return kind, tags


def wants_tuner(tags):
    """A discover request asks for tuners: by type, by the wildcard, or with no type at all."""
    types = tags.get(TAG_DEVICE_TYPE, b"") + tags.get(TAG_MULTI_TYPE, b"")
    found = {struct.unpack(">I", types[i:i + 4])[0] for i in range(0, len(types) - 3, 4)}
    return not found or bool(found & {TYPE_TUNER, WILDCARD})


def replies(config, request):
    """The reply frames to one request packet: one per lineup switched on. None without a Base URL."""
    parsed = parse(request)
    base = (config.get("server", {}).get("base_url") or "").strip().rstrip("/")
    if not parsed or parsed[0] != DISCOVER_REQ or not base or not wants_tuner(parsed[1]):
        return []
    asked = parsed[1].get(TAG_DEVICE_ID)
    asked = struct.unpack(">I", asked)[0] if asked and len(asked) == 4 else WILDCARD
    out = []
    for lineup in enabled_lineups(config):
        d = discover(config, lineup, base)
        number = int(d["DeviceID"], 16)
        if asked not in (WILDCARD, number):
            continue
        out.append(frame(DISCOVER_RPY, b"".join((
            _tlv(TAG_DEVICE_TYPE, struct.pack(">I", TYPE_TUNER)), _tlv(TAG_DEVICE_ID, struct.pack(">I", number)),
            _tlv(TAG_TUNER_COUNT, bytes([min(255, d["TunerCount"])])),
            _tlv(TAG_DEVICE_AUTH_STR, d["DeviceAuth"].encode()), _tlv(TAG_BASE_URL, d["BaseURL"].encode()),
            _tlv(TAG_LINEUP_URL, d["LineupURL"].encode())))))
    return out


_dvr_hosts = {}   # Channels DVR URL host -> (resolved at, its addresses)
_own_hosts = {}   # coax's Base URL host -> (resolved at, its addresses)
_dvr_warned = set()   # hosts already warned about as unresolvable (fail-closed discovery is logged once, not per retry)


def dvr_addresses(config):
    """The addresses of the Channels DVR set in Settings, looked up at most every 5 minutes. coax already
    reaches it by M3U, so its tuner search is never answered: an HDHomeRun source would list every channel twice.
    Returns None while a DVR host is set but has never resolved (a DNS failure at startup): the exclusion
    cannot be proven, so discovery stays silent rather than risk answering the DVR itself. A failed refresh
    keeps the last-known addresses and retries in 30 s instead of replacing them with the bare hostname,
    which no source IP could ever equal."""
    host = urlsplit(((config.get("channels_dvr") or {}).get("url") or "").strip()).hostname
    if not host:
        return set()
    at, found = _dvr_hosts.get(host, (float("-inf"), None))   # never looked up: now, even on a host up under 5 minutes
    if time.monotonic() - at > 300:
        try:
            resolved = {info[4][0] for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_UDP)}
            if resolved:
                found = resolved
                _dvr_warned.discard(host)
            _dvr_hosts[host] = (time.monotonic(), found)
        except OSError:
            if found is None and _is_ip(host):
                found = {host}   # an address typed into Settings matches as itself, no DNS needed
            if host not in _dvr_warned:
                _dvr_warned.add(host)
                log.warning("HDHomeRun discovery paused: the Channels DVR address %s does not resolve, so coax cannot "
                            "tell its search from other apps'; check the DVR URL in Settings", host)
            _dvr_hosts[host] = (time.monotonic() - 270, found)   # retry in 30 s, not 5 minutes, keeping the last-known set
    return found


def _gateways():
    """The default gateways of this machine or container, and the first address of each network without one: Docker's
    gateway there, and the compose file puts coax on two networks (Linux; none elsewhere). An interface with a
    default gateway is a real LAN on the host network, where .1 can be any machine."""
    try:
        with open("/proc/net/route", encoding="ascii") as f:
            rows = [(line.split()[0], *(struct.pack("=I", int(x, 16)) for x in line.split()[1:3])) for line in list(f)[1:]]
        none = bytes(4)
        found = {gateway for _face, net, gateway in rows if net == none and gateway != none}
        routed = {face for face, net, gateway in rows if net == none and gateway != none}
        found |= {struct.pack("!I", struct.unpack("!I", net)[0] + 1) for face, net, gateway in rows
                  if net != none and gateway == none and face not in routed}
        return {socket.inet_ntoa(x) for x in found}
    except (OSError, ValueError, IndexError, struct.error):
        return set()


def _from_dvr(config, ip):
    """Whether a search from ip is, or may be, the Channels DVR's own."""
    dvr = dvr_addresses(config)
    if dvr is None or ip in dvr:   # None: a DVR host is set but never resolved; fail closed
        return True
    # On coax's own machine the DVR's search comes through Docker, from the gateway's address instead of its own.
    # LAN apps keep their address there, so only another app on this machine is left unanswered with it.
    host = urlsplit((config.get("server", {}).get("base_url") or "").strip()).hostname
    return bool(dvr) and ip in _gateways() and (
        host == urlsplit(config["channels_dvr"]["url"].strip()).hostname or bool(dvr & _addresses(host)))


def _addresses(host):
    """host's addresses, looked up at most every 5 minutes: this runs in the discovery receive loop."""
    at, found = _own_hosts.get(host, (float("-inf"), set()))
    if time.monotonic() - at > 300:
        try:
            found = {info[4][0] for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_UDP)}
        except OSError:
            pass   # the last-known ones
        _own_hosts[host] = (time.monotonic(), found)
    return found


def _is_ip(host):
    try:
        socket.inet_pton(socket.AF_INET, host)
        return True
    except OSError:
        pass
    try:
        socket.inet_pton(socket.AF_INET6, host)
        return True
    except OSError:
        return False


def serve(sock, get_config, answer=None):
    """Answer requests on a bound UDP socket (answer(config, data) -> packets; 65001 discover requests by
    default), from the LAN only and never from Channels DVR, until the socket is closed."""
    answer = answer or replies
    while True:
        try:
            data, addr = sock.recvfrom(2048)
        except OSError:
            return
        if not is_local_ip(addr[0]):
            continue
        try:
            config = get_config()
            if _from_dvr(config, addr[0]):
                continue
            for packet in answer(config, data):
                sock.sendto(packet, addr)
        except Exception:  # noqa: BLE001 - one bad request or a closed path never ends discovery
            log.exception("HDHomeRun discovery reply failed")


# -- SSDP (UPnP) search, answered with each lineup's device.xml. Only searches are answered: an unprompted
# NOTIFY could not reach the LAN (from the bridge it stays on the host; the macvlan card's address is the
# LAN's broadcast address, which receivers drop as a source).
SSDP_GROUP, SSDP_PORT = "239.255.255.250", 1900
SSDP_TYPES = ("upnp:rootdevice", "urn:schemas-upnp-org:device:MediaServer:1")


def ssdp_replies(config, request):
    """The responses to one SSDP M-SEARCH: per lineup switched on, one per search target it matches."""
    lines = request.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
    if not lines[0].strip().upper().startswith("M-SEARCH * HTTP/1.1"):
        return []
    headers = {}
    for line in lines[1:]:
        key, colon, value = line.partition(":")
        if colon:
            headers[key.strip().lower()] = value.strip()
    base = (config.get("server", {}).get("base_url") or "").strip().rstrip("/")
    if headers.get("man", "").strip('"').lower() != "ssdp:discover" or not base:
        return []
    st = headers.get("st", "")
    out = []
    for lineup in enabled_lineups(config):
        d = discover(config, lineup, base)
        uuid = "uuid:" + d["DeviceID"]
        known = SSDP_TYPES + (uuid,)
        for target in known if st.lower() == "ssdp:all" else [t for t in known if t.lower() == st.lower()]:
            out.append(("HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=1800\r\nEXT:\r\nLOCATION: %s/device.xml\r\n"
                        "SERVER: Linux UPnP/1.0 coax/1\r\nST: %s\r\nUSN: %s\r\n\r\n"
                        % (d["BaseURL"], target, uuid if target == uuid else "%s::%s" % (uuid, target))).encode())
    return out


def _listen(port, name, get_config, answer, group=None):
    """A UDP listener thread on port; group: a multicast group joined on every network card (a plain join
    lands only on the default-route card, which is never the LAN card). None if the port is taken."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", port))
    except OSError as exc:
        sock.close()
        log.warning("%s off: cannot listen on UDP port %d: %s", name, port, exc)
        return None
    if group:
        for index, card in socket.if_nameindex():
            try:   # ip_mreqn: group, any local address, the card
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                socket.inet_aton(group) + socket.inet_aton("0.0.0.0") + struct.pack("@i", index))
            except OSError:
                pass   # lo, a card without IPv4, or a platform without ip_mreqn
    threading.Thread(target=serve, args=(sock, get_config, answer), name=name, daemon=True).start()
    return sock


def start(store):
    """Listen for the UDP 65001 search and for SSDP searches. coax runs without either if its port is taken."""
    return (_listen(DISCOVER_PORT, "HDHomeRun discovery", store.get, replies),
            _listen(SSDP_PORT, "SSDP discovery", store.get, ssdp_replies, SSDP_GROUP))
