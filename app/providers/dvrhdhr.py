"""HDHomeRun tuners Channels DVR itself holds, read through Channels DVR.

When Channels DVR is the DVR and also has the HDHomeRun as its own source, coax sweeps DVR's
`/devices` for the tuners DVR lists and plays their channels through DVR's own stream endpoint
(`/devices/<device>/channels/<number>/stream.mpg`, the same URL app/watch.py uses for a DVR feed).
The tuner stays DVR's: normal antenna viewing is DVR clients talking to DVR, so a coax restart never
disturbs someone watching. coax uses the same channels as a sports source and as backups.

Auto-provisioned by channels_dvr.sync_hdhr_provider (managed provider id MANAGED_ID); a user can also
add one by hand pointing at their Channels DVR URL.
"""

import time
import urllib.parse

from .net import ProviderError, get, read_json

GROUP = "HDHomeRun"
MANAGED_ID = "dvr-hdhr"


def base(provider):
    return (provider.get("server") or "").strip().rstrip("/")


def stream_id(device_id, number):
    """Catalog stream id: the DVR device and its channel number, '107AD491/2.1'."""
    return "%s/%s" % (device_id, number)


def parse_stream_id(sid):
    dev, _, number = str(sid or "").partition("/")
    return dev, number


def stream_url(provider, stream_id):
    """DVR's own MPEG-TS stream for one tuner channel: {dvr}/devices/<dev>/channels/<num>/stream.mpg."""
    dev, number = parse_stream_id(stream_id)
    if not dev or not number:
        raise ProviderError("DVR tuner stream id %r is not device/channel" % stream_id)
    root = base(provider)
    if not root:
        raise ProviderError("Channels DVR tuner provider %s has no DVR address" % provider.get("id"))
    return "%s/devices/%s/channels/%s/stream.mpg" % (
        root, urllib.parse.quote(dev, safe=""), urllib.parse.quote(number, safe=""))


def is_hdhr_device(d):
    """A real HDHomeRun tuner in DVR's /devices: hdhomerun firmware, or an IPAddress with no M3U
    Provider key (DVR's own M3U sources carry Provider and also report TunerCount/ModelNumber)."""
    if not isinstance(d, dict) or not d.get("DeviceID"):
        return False
    if str(d.get("FirmwareName") or "").lower().startswith("hdhomerun"):
        return True
    return bool(d.get("IPAddress")) and not d.get("Provider") and (d.get("TunerCount") or d.get("ModelNumber"))


def fetch_catalog(provider):
    """Channels DVR's HDHR devices and their usable channels. Hidden/disabled subchannels are left out,
    the same channels DVR itself ignores (Enabled 0 / Hidden 1)."""
    deadline = time.monotonic() + 120
    resp = get(base(provider) + "/devices", provider, label="Channels DVR devices", stream=True, deadline=deadline)
    try:
        data = read_json(resp, deadline, "Channels DVR devices")
    except ValueError:
        raise ProviderError("Channels DVR did not answer JSON for /devices; is the address a Channels DVR server?")
    finally:
        resp.close()
    devices = data if isinstance(data, list) else (data.get("devices") if isinstance(data, dict) else None)
    if not isinstance(devices, list):
        raise ProviderError("Channels DVR /devices did not answer a device list")
    streams = []
    for d in devices:
        if not is_hdhr_device(d):
            continue
        dev = str(d["DeviceID"])
        for ch in d.get("Channels") or []:
            if not isinstance(ch, dict) or ch.get("Hidden") or ch.get("Enabled") == 0:
                continue
            number = str(ch.get("GuideNumber") or ch.get("Number") or "").strip()
            name = str(ch.get("GuideName") or number).strip()
            if not number or not name:
                continue
            sid = stream_id(dev, number)
            streams.append({"stream_id": sid, "name": name, "group": GROUP,
                            "logo": str(ch.get("Logo") or ""), "num": number, "tvg_id": "",
                            "url": stream_url(provider, sid), "format": "ts"})
    return {"groups": [GROUP] if streams else [], "streams": streams}


def test_connection(provider):
    try:
        return {"ok": True, "streams": len(fetch_catalog(provider)["streams"])}
    except ProviderError as exc:
        return {"ok": False, "error": str(exc)}
