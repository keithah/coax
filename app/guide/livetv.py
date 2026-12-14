"""Live TV programmes XMLTV renderer.

generate(lineup_id, cfg, browser, now=None) writes an XMLTV file (xmltv-prog-<lineup_id>.xml) with:
  - A <channel> shell for every listed (non-game) channel in the lineup.
  - <programme> elements from browser.programmes() for channels that have them.
  - Fallback: for channels with no browser data, <programme> elements copied from today's
    cached XMLTV file (output.xmltv_path), keeping only in-window ones and dropping fillers.
  - Game channel <channel> and <programme> elements from xmltv.game_entries(), verbatim.

Never raises to caller: a failure returns the existing prog_path if present, else None.
"""

import logging
import os
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET

from app import guide
from app.guide import index, match, output, xmltv

log = logging.getLogger("coax.guide.livetv")

RENDERER_VERSION = 1
HORIZON_SECONDS = 3 * 86400


def prog_path(lineup_id):
    """Path of the generated programmes XMLTV file for a lineup.

    Raises ValueError for an unsafe lineup id (like guide_path).
    """
    return os.path.join(guide.cache_dir(), f"xmltv-prog-{guide.check_id(lineup_id, 'lineup id')}.xml")


def generate(lineup_id, cfg, browser, now=None):
    """Write the programmes XMLTV file for `lineup_id` and return its path.

    Returns the path on success, the existing prog_path when the disk guard fires (or None
    when no file exists yet), and None on any other failure. Never raises to caller.
    """
    # Resolve prog_path first; ValueError (bad id) is swallowed -> None.
    try:
        path = prog_path(lineup_id)
    except ValueError:
        log.debug("livetv.generate: invalid lineup id %r", lineup_id)
        return None

    if now is None:
        now = time.time()

    try:
        return _generate(lineup_id, cfg, browser, now, path)
    except Exception:
        log.exception("livetv.generate failed for lineup %s", lineup_id)
        return path if os.path.exists(path) else None


def _generate(lineup_id, cfg, browser, now, path):
    """Core implementation; may raise. Caller (generate) wraps in try/except."""
    cache = guide.cache_dir()

    # Disk guard: skip write if free space is below RESERVE (total==0 means network volume, skip guard).
    try:
        disk = shutil.disk_usage(cache)
        if disk.total and disk.free < index.RESERVE:
            log.warning("livetv: not enough disk space for lineup %s", lineup_id)
            return path if os.path.exists(path) else None
    except OSError:
        pass

    # Determine the browser window.
    window_start = now - 3 * 3600
    window_stop = now + HORIZON_SECONDS

    # Fetch programmes from browser.
    found = browser.programmes(lineup_id, window_start, window_stop)
    # found: {coax channel id (int): [Program, ...]}

    # Build the listed (non-game) channels from the lineup.
    listed = output.listed_channels(cfg, lineup_id)
    # listed_channels raises KeyError for unknown lineup — propagated up, caught by generate().

    # Write atomically via a temp file.
    os.makedirs(cache, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=cache, prefix=".tmp-livetv-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
            f.write('<tv generator-info-name="coax">\n')

            # Channels without browser data, for fallback copy below.
            needs_fallback = []

            # 1. Shell <channel> elements for every non-game listed channel.
            for ch in listed:
                if output.is_game(ch):
                    continue
                coax_id = output.tvg_id(ch)   # "coax-<id>"
                f.write(_channel_elem(ch, coax_id))

                ch_int_id = ch["id"]
                if ch_int_id not in found:
                    needs_fallback.append(ch)

            # 2. Programme elements from browser.programmes() per channel.
            for ch in listed:
                if output.is_game(ch):
                    continue
                ch_int_id = ch["id"]
                progs = found.get(ch_int_id)
                if not progs:
                    continue
                coax_id = output.tvg_id(ch)
                for p in progs:
                    if not p.stop:
                        continue
                    f.write(_programme_elem(p, coax_id))

            # 3. Fallback copy for channels with no browser data.
            if needs_fallback:
                _write_fallback(f, cfg, lineup_id, needs_fallback, window_start, window_stop)

            # 4. Game channel entries verbatim.
            try:
                game_chans, game_progs = xmltv.game_entries(cfg, lineup_id, now=now)
                for elem in game_chans:
                    elem.tail = "\n"
                    f.write("  " + ET.tostring(elem, encoding="unicode"))
                for elem in game_progs:
                    elem.tail = "\n"
                    f.write("  " + ET.tostring(elem, encoding="unicode"))
            except Exception:
                log.exception("livetv: game_entries failed for lineup %s", lineup_id)

            f.write("</tv>\n")

        # fsync + atomic replace.
        with open(tmp, "rb+") as f2:
            f2.flush()
            os.fsync(f2.fileno())
        os.replace(tmp, path)
        return path

    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# XMLTV serialisation helpers
# ---------------------------------------------------------------------------

def _stamp(ts):
    """XMLTV timestamp: YYYYMMDDHHMMSS +0000."""
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(ts))


def _channel_elem(ch, coax_id):
    """The <channel> shell string for a config channel (display-name + optional icon)."""
    elem = ET.Element("channel", {"id": coax_id})
    ET.SubElement(elem, "display-name").text = xmltv._xml_text(ch.get("name"))
    if ch.get("logo"):
        ET.SubElement(elem, "icon", {"src": xmltv._xml_text(ch["logo"])})
    elem.tail = "\n"
    return "  " + ET.tostring(elem, encoding="unicode")


def _programme_elem(p, coax_id):
    """The <programme> string for one Program namedtuple."""
    attrs = {
        "start": _stamp(p.start),
        "stop": _stamp(p.stop),
        "channel": coax_id,
    }
    elem = ET.Element("programme", attrs)

    ET.SubElement(elem, "title").text = xmltv._xml_text(p.title)

    if p.subtitle:
        ET.SubElement(elem, "sub-title").text = xmltv._xml_text(p.subtitle)

    if p.desc:
        ET.SubElement(elem, "desc").text = xmltv._xml_text(p.desc)

    if p.image:
        ET.SubElement(elem, "icon", {"src": xmltv._xml_text(p.image)})

    # Episode numbers.
    # episode format: "season.episode" (1-based, either part may be absent → "").
    if p.episode:
        parts = p.episode.split(".", 1)
        raw_season = parts[0] if parts else ""
        raw_ep = parts[1] if len(parts) > 1 else ""

        has_season = raw_season.isdigit()
        has_episode = raw_ep.isdigit()

        if has_season or has_episode:
            # xmltv_ns: 0-based, "season.episode." with blanks for unknowns.
            ns_season = str(int(raw_season) - 1) if has_season else ""
            ns_ep = str(int(raw_ep) - 1) if has_episode else ""
            ET.SubElement(elem, "episode-num", {"system": "xmltv_ns"}).text = f"{ns_season}.{ns_ep}."

            # onscreen: S02E05 or E05.
            if has_season and has_episode:
                onscreen = "S%02dE%02d" % (int(raw_season), int(raw_ep))
            elif has_episode:
                onscreen = "E%02d" % int(raw_ep)
            else:
                onscreen = None
            if onscreen:
                ET.SubElement(elem, "episode-num", {"system": "onscreen"}).text = onscreen

        # dd_progid: only for EP/MV ids (not SH or other shared ids), and only when
        # episode info is present (brief Step 2: episode="" yields no episode-num elements).
        if p.program_id and index.one_program_id(p.program_id):
            ET.SubElement(elem, "episode-num", {"system": "dd_progid"}).text = xmltv._xml_text(p.program_id)

    elem.tail = "\n"
    return "  " + ET.tostring(elem, encoding="unicode")


# ---------------------------------------------------------------------------
# Fallback copy
# ---------------------------------------------------------------------------

def _write_fallback(f, cfg, lineup_id, channels, window_start, window_stop):
    """Copy in-window, non-filler programmes from today's cached XMLTV file for channels
    that the browser returned nothing for. Errors are caught locally: a missing or corrupt
    file just means those channels get shell only; generation is not aborted.

    Uses streaming iterparse (start+end events, elem.clear() / root.clear() after each
    top-level element) following the xmltv._rewrite_events precedent.
    """
    today_path = output.xmltv_path(lineup_id)
    if not os.path.exists(today_path):
        return

    # Build lookup: coax channel id string → channel dict (for filler check).
    coax_id_to_ch = {}
    for ch in channels:
        coax_id_to_ch[output.tvg_id(ch)] = ch

    try:
        depth, root = 0, None
        with open(today_path, "rb") as stream:
            for event, elem in ET.iterparse(stream, events=("start", "end")):
                if event == "start":
                    if root is None:
                        root = elem
                    depth += 1
                    continue
                depth -= 1
                if depth != 1:
                    # Not a top-level element: don't clear yet (child elements still in progress).
                    continue
                # At depth==1 we have a fully-parsed top-level element.
                if elem.tag == "programme":
                    channel_attr = elem.get("channel") or ""
                    if channel_attr in coax_id_to_ch:
                        keep = False
                        try:
                            start_ts = _parse_stamp(elem.get("start") or "")
                            stop_ts = _parse_stamp(elem.get("stop") or "")
                            # Overlaps window [window_start, window_stop)?
                            in_window = stop_ts > window_start and start_ts < window_stop
                            if in_window:
                                ch = coax_id_to_ch[channel_attr]
                                title = (elem.findtext("title") or "").strip()
                                subtitle = (elem.findtext("sub-title") or "").strip()
                                keys = match.name_keys([ch.get("name") or ""])
                                if not match.is_filler_keys(title, keys, subtitle):
                                    keep = True
                        except (ValueError, TypeError):
                            pass
                        if keep:
                            elem.tail = "\n"
                            f.write("  " + ET.tostring(elem, encoding="unicode"))
                elem.clear()
                if root is not None:
                    root.clear()
    except Exception:
        log.exception("livetv: fallback copy failed for lineup %s (channel gets shell only)", lineup_id)


def _parse_stamp(stamp):
    """Parse an XMLTV timestamp to a Unix timestamp (UTC).

    Accepts: YYYYMMDDHHMMSS +0000, YYYYMMDDHHMMSS Z, YYYYMMDDHHMMSS (assumed UTC).
    Uses calendar.timegm to interpret the datetime digits as UTC regardless of local timezone.
    """
    import calendar
    s = stamp.strip()
    # Strip timezone part (everything after the first space)
    s_stripped = s.split()[0] if " " in s else s
    # Pad to 14 digits if needed (YYYYMMDDHHMMSS)
    s_stripped = s_stripped[:14].ljust(14, "0")
    t = time.strptime(s_stripped, "%Y%m%d%H%M%S")
    return calendar.timegm(t)
