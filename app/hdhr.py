"""HDHomeRun tuner emulation, one tuner device per lineup, for Plex Live TV (and Emby or Jellyfin set up as an
HDHomeRun): /hdhr/<lineup>/discover.json, lineup.json, lineup_status.json, device.xml. Added by address (no SSDP).

Channels play through /stream/<uuid>.ts like the lineup's M3U, so a tune is a hub tune like any other.
"""

import logging
import socket
import struct
import threading
import zlib
from xml.sax.saxutils import escape

from app.auth import is_local_ip
from app.guide import output
from app.providers import is_enabled, usable_lines

log = logging.getLogger("coax.hdhr")

UNLIMITED_TUNERS = 10   # what a device says when a provider line has no stream limit (an app needs a number)


_ID_CHECK = (0xA, 0x5, 0xF, 0x6, 0x7, 0xC, 0x1, 0xB, 0x9, 0x2, 0x8, 0xD, 0x4, 0x3, 0xE, 0x0)


def device_id(lineup_id):
    """Eight hex digits, stable per lineup (Plex keeps its DVR setup by device id), with the last digit set so
    the id passes libhdhomerun's hdhomerun_discover_validate_device_id, as a real tuner's does."""
    n = zlib.crc32(("coax-" + str(lineup_id)).encode("utf-8")) & 0xFFFFFFF0
    check = 0
    for shift in (28, 20, 12, 4):
        check ^= _ID_CHECK[(n >> shift) & 0xF]
    for shift in (24, 16, 8):
        check ^= (n >> shift) & 0xF
    return "%08X" % (n | check)


def tuner_count(config):
    """How many streams the providers switched on can play at once, UNLIMITED_TUNERS when there is no limit."""
    total = 0
    for provider in config.get("providers") or []:
        if not is_enabled(provider):
            continue
        limits = [int(line.get("max_streams") or 0) for line in usable_lines(provider)]
        # 0 is no limit: a line without one, a provider without lines (a plain M3U), FastChannels.
        lines = 0 if provider.get("type") == "fastchannels" or not limits or 0 in limits else sum(limits)
        cap = int(provider.get("max_streams") or 0)    # the provider's total stream limit, 0 for none
        n = min(lines, cap) if lines and cap else lines or cap
        if n == 0:
            return UNLIMITED_TUNERS
        total += n
    return max(1, total)


def enabled_lineups(config):
    return [l for l in config.get("lineups") or [] if l.get("enabled", True) is not False]


def discover(config, lineup, base, root=False):
    """root: the device as served at the root, for an address typed without a path."""
    url = base if root else "%s/hdhr/%s" % (base, lineup["id"])
    return {
        "FriendlyName": "coax %s" % (lineup.get("name") or lineup["id"]), "Manufacturer": "Silicondust",
        "ModelNumber": "HDTC-2US", "FirmwareName": "hdhomeruntc_atsc", "FirmwareVersion": "20200101",
        "DeviceID": device_id(lineup["id"]), "DeviceAuth": "coax", "BaseURL": url,
        "LineupURL": url + "/lineup.json", "TunerCount": tuner_count(config),
    }


def lineup_json(config, lineup_id, base):
    rows = output.numbered(config, lineup_id)
    numbers = output.unique_numbers([number for _ch, number, _name in rows])   # Plex keys channels by number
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
            '</root>\n') % (escape(d["BaseURL"]), escape(d["FriendlyName"]), d["DeviceID"], d["DeviceID"])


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


def serve(sock, get_config):
    """Answer discover requests on a bound UDP socket, from the LAN only, until the socket is closed."""
    while True:
        try:
            data, addr = sock.recvfrom(2048)
        except OSError:
            return
        if not is_local_ip(addr[0]):
            continue
        try:
            for packet in replies(get_config(), data):
                sock.sendto(packet, addr)
        except Exception:  # noqa: BLE001 - one bad request or a closed path never ends discovery
            log.exception("HDHomeRun discovery reply failed")


def start(store):
    """Listen on UDP 65001 in a thread. coax runs without it if the port is taken."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", DISCOVER_PORT))
    except OSError as exc:
        sock.close()
        log.warning("HDHomeRun discovery off: cannot listen on UDP port %d: %s", DISCOVER_PORT, exc)
        return None
    threading.Thread(target=serve, args=(sock, store.get), name="hdhr-discovery", daemon=True).start()
    return sock
