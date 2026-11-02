"""coax for any IPTV app and media server (CHANNELS_DVR=0).

With the switch off coax is the Channels DVR appliance as always. With CHANNELS_DVR=0 every lineup is served three ways,
none of them Channels DVR specific:
  - a plain M3U (guide.output.m3u_universal): the XMLTV address in the header, a number for every channel, no Gracenote
    station IDs;
  - the lineup's XMLTV (guide.xmltv, universal rules: every channel's guide is its XMLTV id, a channel matched to a
    Gracenote station uses its stream's tvg-id instead, and coax writes the channel list with the lineup's numbers);
  - an HDHomeRun tuner per lineup at /hdhr/<lineup>/ (discover.json, lineup.json, lineup_status.json, device.xml,
    tuners.html), for Plex, Jellyfin and Emby. It is only offered here: Channels DVR treats an HDHomeRun as a real
    antenna tuner.
The streams are the same /stream/<uuid>.ts addresses. Each connection is one engine and one provider line, as always
(the apps and media servers share their own tuners). The engines join HLS at the usual three segments behind live and
skip the Channels DVR viewer head start, recording extension and slow-play refill (app/engine, CHANNELS_DVR).
"""

import copy
import hashlib
import logging
import re
import threading
import time
from xml.sax.saxutils import escape

from app import config as configmod

log = logging.getLogger("coax.guide.sync")   # the Logs page files it under Guide

# The HDHomeRun model coax answers as: a network tuner that sends MPEG-TS over HTTP, as coax does. Not an HDTC model:
# Emby and Jellyfin take any ModelNumber containing "hdtc" for a transcoding tuner and offer each channel seven times
# (heavy, internet540 to internet240, mobile, native), asking for ?transcode=<profile>, which coax ignores.
MODEL = "HDHR5-4US"
FIRMWARE_NAME = "hdhomerun5_atsc"
FIRMWARE_VERSION = "20200101"
# Tuners offered for a provider with a line that has no stream limit (and no total limit): apps need a number.
UNLIMITED_TUNERS = 6

# libhdhomerun's device id check (hdhomerun_discover_validate_device_id): a valid id XORs to zero through this table.
_LOOKUP = (0xA, 0x5, 0xF, 0x6, 0x7, 0xC, 0x1, 0xB, 0x9, 0x2, 0x8, 0xD, 0x4, 0x3, 0xE, 0x0)


def enabled():
    """True while coax serves any app (CHANNELS_DVR=0)."""
    return not configmod.channels_dvr_available()


def device_id_valid(device_id):
    checksum = 0
    for shift in range(28, -1, -4):
        nibble = (device_id >> shift) & 0xF
        checksum ^= _LOOKUP[nibble] if (shift // 4) % 2 == 1 else nibble
    return checksum == 0


def device_id(lineup_id, salt=""):
    """A stable 8-hex-digit HDHomeRun device id for a lineup, with libhdhomerun's checksum (the last digit makes it
    valid). salt is the coax install (install_salt), so two coax servers never share an id."""
    seed = int(hashlib.sha1(("%s|%s" % (salt, lineup_id)).encode()).hexdigest()[:8], 16)
    base = seed & 0xFFFFFFF0
    for last in range(16):
        if device_id_valid(base | last):
            return "%08X" % (base | last)
    raise AssertionError("no valid HDHomeRun device id")   # unreachable: the last digit XORs straight in


def install_salt():
    """A random id made once per install (data/cache/hdhr-id), so device ids stay the same when the Base URL changes
    and two coax servers never share one. Created with O_EXCL, so two first requests at once agree on one id. Falls back
    to "" when the data folder cannot be written."""
    import os
    import secrets
    path = os.path.join(configmod.DATA_DIR, "cache", "hdhr-id")
    for _ in range(3):
        try:
            with open(path) as f:
                salt = f.read().strip()
            if salt:
                return salt
            time.sleep(0.05)   # another request just created it and is writing
            continue
        except FileNotFoundError:
            pass
        except OSError:
            break
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue           # lost the race: read the winner's id
        except OSError:
            break
        salt = secrets.token_hex(8)
        with os.fdopen(fd, "w") as f:
            f.write(salt)
        return salt
    log.warning("could not keep the HDHomeRun device id salt in %s; ids follow the lineup id only", path)
    return ""


def base_url(cfg):
    return ((cfg.get("server") or {}).get("base_url") or "").strip().rstrip("/")


def with_provider_numbers(cfg):
    """A copy of the config with each channel's provider number (_pnum), for lineups sorted by it. Same rule as the
    server's App.provider_num: the stream the channel was numbered by, else its first stream."""
    from app.providers import catalog
    cfg = copy.deepcopy(cfg)
    for ch in cfg.get("channels") or []:
        ref = ch.get("number_stream") or (ch.get("streams") or [None])[0]
        stream = catalog.find_stream(ref.get("provider"), ref.get("stream_id")) if isinstance(ref, dict) else None
        ch["_pnum"] = str((stream or {}).get("num") or "")
    return cfg


def lineup_numbers(cfg, lineup_id):
    """[(channel, number)] of a lineup as the M3U, the XMLTV and the HDHomeRun lineup list it."""
    from app.guide import output
    lineup = output.find_lineup(cfg, lineup_id)
    if lineup is None:
        raise KeyError(f"unknown lineup: {lineup_id}")
    if lineup.get("sort") == "provider":
        cfg = with_provider_numbers(cfg)
    return output.numbered(cfg, lineup_id)


def stream_tvg_id(channel, off=()):
    """(tvg-id, provider) of the first stream that can play and has one: the XMLTV id of a channel matched to a Gracenote
    station, which has no XMLTV id of its own. Disabled streams and providers in `off` (switched off) are skipped: a guide
    from them would never arrive. ("", "") when unknown."""
    from app.providers import catalog
    for ref in channel.get("streams") or []:
        if not isinstance(ref, dict) or ref.get("disabled") or ref.get("provider") in off:
            continue
        stream = catalog.find_stream(ref.get("provider"), ref.get("stream_id")) or {}
        tvg_id = (stream.get("tvg_id") or "").strip()
        if tvg_id:
            return tvg_id, str(ref.get("provider") or "")
    return "", ""


def tuner_count(cfg, lineup_id):
    """How many channels the lineup's providers can play at once: per provider switched on that a channel of the lineup
    uses, its lines' connections, capped by its total stream limit. At least 1."""
    from app.guide import output
    used = set()
    for ch, _number in output.entries(cfg, lineup_id):
        for ref in ch.get("streams") or []:
            if isinstance(ref, dict) and not ref.get("disabled"):
                used.add(str(ref.get("provider")))
    total = 0
    for provider in cfg.get("providers") or []:
        if str(provider.get("id")) not in used or provider.get("enabled", True) is False:
            continue
        lines = [line for line in provider.get("lines") or [] if line.get("enabled", True) is not False]
        cap = int(provider.get("max_streams") or 0)
        if any(int(line.get("max_streams") or 0) <= 0 for line in lines):   # 0 = no limit on that line
            total += cap if cap > 0 else UNLIMITED_TUNERS
            continue
        count = sum(int(line["max_streams"]) for line in lines)
        total += min(count, cap) if cap > 0 else count
    return max(total, 1)


def _lineup(cfg, lineup_id):
    from app.guide import output
    lineup = output.find_lineup(cfg, lineup_id)
    if lineup is None:
        raise KeyError(f"unknown lineup: {lineup_id}")
    return lineup


def hdhr_base(cfg, lineup_id):
    return "%s/hdhr/%s" % (base_url(cfg), lineup_id)


def discover(cfg, lineup_id):
    lineup = _lineup(cfg, lineup_id)
    root = hdhr_base(cfg, lineup_id)
    return {
        "FriendlyName": "coax %s" % (lineup.get("name") or lineup_id),
        "Manufacturer": "Silicondust",
        "ManufacturerURL": "https://github.com/mackid1993/coax",
        "ModelNumber": MODEL,
        "FirmwareName": FIRMWARE_NAME,
        "FirmwareVersion": FIRMWARE_VERSION,
        "DeviceID": device_id(lineup_id, install_salt()),
        "DeviceAuth": "coax",
        "BaseURL": root,
        "LineupURL": root + "/lineup.json",
        "TunerCount": tuner_count(cfg, lineup_id),
    }


def lineup_json(cfg, lineup_id):
    _lineup(cfg, lineup_id)
    root = base_url(cfg)
    return [{"GuideNumber": number, "GuideName": ch.get("name") or "", "URL": "%s/stream/%s.ts" % (root, ch["uuid"]),
             "HD": 1} for ch, number in lineup_numbers(cfg, lineup_id)]


def lineup_status(cfg, lineup_id):
    _lineup(cfg, lineup_id)
    return {"ScanInProgress": 0, "ScanPossible": 1, "Source": "Cable", "SourceList": ["Cable"]}


def tuners_html(cfg, lineup_id, lines=()):
    """The tuner status page a real HDHomeRun serves at /tuners.html. Emby reads it for its tuner list (Jellyfin no
    longer does): it strips the tags of each line, splits it at the first "Channel" and reads the rest as what the tuner
    plays, "none" when idle. So each tuner is one line with no space between its cells, and no other line says Channel.
    lines is the hub's line_status(): the lineup's channels playing fill the first tuners, as "<number> <name>"."""
    from app.guide import xmltv
    shown = {ch.get("id"): "%s %s" % (number, ch.get("name") or "") for ch, number in lineup_numbers(cfg, lineup_id)}
    playing = [shown[c.get("id")] for line in lines or () for c in line.get("channels") or () if c.get("id") in shown]
    rows = []
    for tuner in range(tuner_count(cfg, lineup_id)):
        # Emby cuts tags as text and never decodes entities: < and > go, & stays as is (A&E, not A&amp;E)
        text = " ".join(re.sub(r"[<>]", " ", xmltv.clean_text(playing[tuner])).split()) if tuner < len(playing) else ""
        rows.append("<tr><td>Tuner %d Channel</td><td>%s</td></tr>\n" % (tuner, text or "none"))
    return ("<!DOCTYPE html>\n<html>\n<head><title>Tuner status</title></head>\n<body>\n<table>\n%s</table>\n</body>\n"
            "</html>\n") % "".join(rows)


def device_xml(cfg, lineup_id):
    from app.guide import xmltv
    info = discover(cfg, lineup_id)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<root xmlns="urn:schemas-upnp-org:device-1-0">\n'
            '  <specVersion><major>1</major><minor>0</minor></specVersion>\n'
            '  <URLBase>%s</URLBase>\n'
            '  <device>\n'
            '    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>\n'
            '    <friendlyName>%s</friendlyName>\n'
            '    <manufacturer>%s</manufacturer>\n'
            '    <modelName>%s</modelName>\n'
            '    <modelNumber>%s</modelNumber>\n'
            '    <serialNumber>%s</serialNumber>\n'
            '    <UDN>uuid:%s</UDN>\n'
            '  </device>\n'
            '</root>\n') % tuple(escape(xmltv.clean_text(v)) for v in (
                info["BaseURL"], info["FriendlyName"], info["Manufacturer"], MODEL, MODEL, info["DeviceID"],
                info["DeviceID"]))


# ---------------------------------------------------------------- guide rebuilds

def _guide_snapshot(cfg):
    """(sources, listing) of the lineups' XMLTV files. sources is what needs the guide feeds downloaded again: each
    lineup's channels with their XMLTV ids (the stream's tvg-id for a station-matched channel) and the event channels'
    current events. listing is what only coax's own channel list shows: numbers, names, logos and order."""
    from app.guide import events, output
    sources, listing = [], []
    off = output.off_providers(cfg)
    for lineup in cfg.get("lineups") or []:
        lid = lineup.get("id")
        try:
            rows = lineup_numbers(cfg, lid)
            ids = sorted((ch.get("id"), (ch.get("guide") or {}).get("xmltv_id"),
                          (ch.get("guide") or {}).get("xmltv_provider"), stream_tvg_id(ch, off)) for ch, _n in rows)
            shown = [(ch.get("id"), number, ch.get("name"), ch.get("logo")) for ch, number in rows]
        except Exception:  # noqa: BLE001 - one lineup never stops the others
            log.exception("could not read lineup %s for the guide", lid)
            ids = shown = None
        try:
            fingerprint = events.fingerprint(cfg, lid)
        except Exception:  # noqa: BLE001
            log.exception("could not read the event channels of lineup %s", lid)
            fingerprint = None
        sources.append((lid, ids, fingerprint))
        listing.append((lid, shown))
    return sources, listing


class GuideSyncer:
    """With CHANNELS_DVR=0 nobody downloads coax's guide on a change (Channels DVR's source sync is off), and apps read
    the XMLTV whenever they like: bring it up to date a few seconds after a change. A channel added or removed, given
    another XMLTV id, or a slot with a new event rebuilds it from the guide feeds (xmltv.refresh downloads them all);
    a rename, renumbering, new logo or new order only rewrites coax's channel list in the files already built
    (xmltv.relist, no download), so editing channels never pulls every provider's feed again. Same
    register()/on_change() shape as channels_dvr.Syncer, so App.on_refresh pokes it the same way."""

    def __init__(self, store, debounce=3.0, refresh=None, relist=None, start=True):
        self.store = store
        self.debounce = debounce
        self.refresh = refresh
        self.relist = relist
        self._wake = threading.Event()
        self._due = None
        self._lock = threading.Lock()
        self._stop = False
        try:
            self.baseline = _guide_snapshot(store.get())
        except Exception:  # noqa: BLE001
            log.exception("could not read the config for the guide syncer")
            self.baseline = None
        self.thread = None
        if start:
            self.thread = threading.Thread(target=self._run, name="guide-sync", daemon=True)
            self.thread.start()

    def register(self):
        self.store.listeners.append(self.on_change)
        return self

    def on_change(self, old_cfg=None, new_cfg=None):
        with self._lock:
            self._due = time.monotonic() + self.debounce
        self._wake.set()

    def stop(self):
        self._stop = True
        self._wake.set()

    def _run(self):
        while not self._stop:
            self._wake.wait()
            self._wake.clear()
            while not self._stop:
                with self._lock:
                    wait = (self._due or 0) - time.monotonic()
                if wait <= 0:
                    break
                self._wake.wait(wait)
                self._wake.clear()
            if self._stop:
                return
            with self._lock:
                self._due = None
            self.sync()

    def sync(self):
        """Bring every lineup's XMLTV up to date. Never raises. Returns "refresh", "relist" or None (nothing changed)."""
        try:
            cfg = self.store.get()
            snap = _guide_snapshot(cfg)
            if snap == self.baseline:
                return None
            from app.guide import xmltv
            if self.baseline is None or snap[0] != self.baseline[0]:
                (self.refresh or xmltv.refresh)(cfg)
                done = "refresh"
                log.info("guide rebuilt for the lineups' new channels, guide ids or events")
            else:
                (self.relist or xmltv.relist)(cfg)
                done = "relist"
                log.info("guide channel list updated (names, numbers, logos or order)")
            self.baseline = snap
            return done
        except Exception:  # noqa: BLE001 - the syncer must never raise
            log.exception("guide update after a change failed")
            return None
