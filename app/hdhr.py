"""HDHomeRun tuner emulation, one tuner device per lineup, for Plex Live TV (and Emby or Jellyfin set up as an
HDHomeRun): /hdhr/<lineup>/discover.json, lineup.json, lineup_status.json, device.xml. Added by address (no SSDP).

Channels play through /stream/<uuid>.ts like the lineup's M3U, so a tune is a hub tune like any other.
"""

import zlib
from xml.sax.saxutils import escape

from app.guide import output
from app.providers import is_enabled, usable_lines

UNLIMITED_TUNERS = 10   # what a device says when a provider line has no stream limit (an app needs a number)


def device_id(lineup_id):
    """Eight hex digits, stable per lineup: Plex keeps its DVR setup by device id."""
    return "%08X" % zlib.crc32(("coax-" + str(lineup_id)).encode("utf-8"))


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


def discover(config, lineup, base):
    url = "%s/hdhr/%s" % (base, lineup["id"])
    return {
        "FriendlyName": "coax %s" % (lineup.get("name") or lineup["id"]), "Manufacturer": "Silicondust",
        "ModelNumber": "HDTC-2US", "FirmwareName": "hdhomeruntc_atsc", "FirmwareVersion": "20200101",
        "DeviceID": device_id(lineup["id"]), "DeviceAuth": "coax", "BaseURL": url,
        "LineupURL": url + "/lineup.json", "TunerCount": tuner_count(config),
    }


def lineup_json(config, lineup_id, base):
    return [{"GuideNumber": number or str(ch["id"]), "GuideName": name, "URL": "%s/stream/%s.ts" % (base, ch["uuid"])}
            for ch, number, name in output.numbered(config, lineup_id)]


LINEUP_STATUS = {"ScanInProgress": 0, "ScanPossible": 0, "Source": "Cable", "SourceList": ["Cable"]}


def device_xml(config, lineup, base):
    d = discover(config, lineup, base)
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
