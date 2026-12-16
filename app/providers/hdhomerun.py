"""HDHomeRun: an antenna tuner on the LAN, read from its own HTTP API (no Channels DVR in between).

The user types the tuner's address (http://192.168.1.50); coax never discovers it. Its channels come from
/lineup.json, and each plays as MPEG-TS from http://<tuner>:5004/auto/v<GuideNumber>. With transcoding off the
M3U hands Channels DVR that address so the video never passes through coax (guide/output.py).
"""

import logging
import time
import urllib.parse

from .net import ProviderError, get, read_json

log = logging.getLogger("coax.providers.hdhomerun")

GROUP = "HDHomeRun"


def base(provider):
    return (provider.get("server") or "").strip().rstrip("/")


def stream_url(provider, stream_id):
    """The tuner's own address for one channel: port 5004, whatever port its API answers on."""
    host = urllib.parse.urlsplit(base(provider)).hostname or ""
    if not host:
        raise ProviderError("HDHomeRun provider %s has no address" % provider.get("id"))
    if ":" in host:
        host = "[%s]" % host   # IPv6
    return "http://%s:5004/auto/v%s" % (host, urllib.parse.quote(str(stream_id), safe="."))


def fetch_catalog(provider):
    deadline = time.monotonic() + 120
    resp = get(base(provider) + "/lineup.json", provider, label="HDHomeRun lineup", stream=True, deadline=deadline)
    try:
        data = read_json(resp, deadline, "HDHomeRun lineup")
    except ValueError:
        raise ProviderError("HDHomeRun lineup did not answer JSON; is the address an HDHomeRun tuner?")
    finally:
        resp.close()
    if not isinstance(data, list):
        raise ProviderError("HDHomeRun lineup did not answer a channel list; is the address an HDHomeRun tuner?")
    streams = []
    for ch in data:
        number = str((ch or {}).get("GuideNumber") or "").strip() if isinstance(ch, dict) else ""
        if not number or ch.get("DRM"):
            continue   # copy-protected channels cannot be played outside the tuner's own apps
        streams.append({"stream_id": number, "name": str(ch.get("GuideName") or number), "group": GROUP,
                        "logo": "", "num": number, "tvg_id": "", "url": stream_url(provider, number),
                        "format": "ts"})
    return {"groups": [GROUP] if streams else [], "streams": streams, "tuners": _tuners(provider)}


def _tuners(provider):
    """How many tuners the device has (/discover.json TunerCount), 0 when it does not answer.

    The hub holds at most that many sessions on the provider, so a QUATRO in two lineups (or
    beside Channels DVR's own tuner source) is never asked for a fifth tune it cannot give.
    Best effort: a lineup the tuner answers without discover still lists its channels."""
    try:
        deadline = time.monotonic() + 30
        resp = get(base(provider) + "/discover.json", provider, label="HDHomeRun discover", stream=True, deadline=deadline)
        try:
            data = read_json(resp, deadline, "HDHomeRun discover")
        finally:
            resp.close()
    except Exception as e:  # noqa: BLE001 - the count is a cap, not the catalog; unknown stays uncapped
        log.warning("HDHomeRun discover.json not read, tuner count unknown: %s", e)
        return 0
    try:
        return max(0, int(data.get("TunerCount") or 0))
    except (AttributeError, TypeError, ValueError):
        log.warning("HDHomeRun discover.json is not what a tuner answers, tuner count unknown")
        return 0


def test_connection(provider):
    try:
        return {"ok": True, "streams": len(fetch_catalog(provider)["streams"])}
    except ProviderError as exc:
        return {"ok": False, "error": str(exc)}
