"""Lineup output for Channels DVR: the M3U playlist and the cached XMLTV file path."""

import re
import unicodedata

from app.guide import xmltv

STATION_ID_MODES = ("gracenote", "both")


def _attr(value):
    """Make a value safe inside a double-quoted M3U attribute.

    M3U has no escape syntax, so double quotes become single quotes and line breaks
    become spaces. Anything else is passed through unchanged.
    """
    text = "" if value is None else str(value)
    text = re.sub(r"[\r\n\t]+", " ", text).replace('"', "'")
    return text.strip()


def _title(value):
    """Channel title after the comma: one line, no surrounding whitespace."""
    text = re.sub(r"[\r\n\t]+", " ", "" if value is None else str(value))
    return text.replace('"', "'").strip()


def _num_key(value):
    try:
        return (0, float(str(value).strip()))
    except (TypeError, ValueError):
        return (1, 0.0)


# Punctuation in the order the browser's collation (ICU) sorts it, and letters it treats as their base letters.
_PUNCT = "_-,;:!?.'\"()[]{}@*/\\&#%`^+<=>|~$"
_FOLD = str.maketrans({"æ": "ae", "œ": "oe", "ø": "o", "ł": "l", "đ": "d", "ð": "d", "ı": "i", "ħ": "h"})


def _name_key(value):
    """A to Z the way the Channels page sorts (localeCompare, numeric, base sensitivity): accents and case ignored,
    numbers by value (PPV 2 before PPV 10), spaces before punctuation before digits before letters (ESPN before
    ESPN2)."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold().translate(_FOLD)
    key = []
    for part in re.findall(r"\d+|\D", text):
        if part.isdecimal():   # not isdigit: ❶ is a digit int() cannot read
            key.append((2, int(part), ""))
        elif part.isspace():
            key.append((0, 0, " "))
        elif part.isalpha():
            key.append((3, 0, part))
        else:
            key.append((1, _PUNCT.find(part) if part in _PUNCT else len(_PUNCT) + ord(part), part))
    return key


def ordered_ids(lineup, channels):
    """Channel ids of a lineup in its chosen order: manual (as arranged in coax, whatever order they were
    added to the lineup in), provider (the provider's own channel number, from _pnum), or alpha (by name).
    channels is {id: channel} in coax's order."""
    ids = list(lineup.get("channels") or [])
    mode = lineup.get("sort") or "manual"
    name = lambda cid: _name_key((channels.get(str(cid)) or {}).get("name"))  # noqa: E731
    if mode == "alpha":
        ids.sort(key=name)
    elif mode == "provider":
        ids.sort(key=lambda cid: (_num_key((channels.get(str(cid)) or {}).get("_pnum")), name(cid)))
    else:
        position = {cid: i for i, cid in enumerate(channels)}
        ids.sort(key=lambda cid: position.get(str(cid), 1 << 30))
    return ids


def off_providers(config):
    """Ids of the providers switched off on the Providers page."""
    return {str(p.get("id")) for p in config.get("providers") or [] if p.get("enabled", True) is False}


def listed(ch, off):
    """Whether a channel goes into a playlist: enabled, and not one whose every stream is on a provider that is
    switched off (a channel without streams is listed as before)."""
    refs = ch.get("streams") or []
    return ch.get("enabled", True) and not (refs and all(str(r.get("provider")) in off for r in refs))


def find_lineup(config, lineup_id):
    for lineup in config.get("lineups") or []:
        if str(lineup.get("id")) == str(lineup_id):
            return lineup
    return None


def entries(config, lineup_id):
    """[(channel, number)] for one lineup: every channel its playlist lists (see listed; none when the lineup is
    switched off), in lineup order, with the number it is listed under ("" when it has none: Channels DVR then numbers
    it itself). Raises KeyError if the lineup does not exist."""
    lineup = find_lineup(config, lineup_id)
    if lineup is None:
        raise KeyError(f"unknown lineup: {lineup_id}")
    if lineup.get("enabled", True) is False:
        return []
    channels = {}
    for ch in config.get("channels") or []:
        channels.setdefault(str(ch.get("id")), ch)
    off = off_providers(config)
    seen = set()
    start = lineup.get("start_number")
    start = start if isinstance(start, int) and not isinstance(start, bool) else None
    out = []
    for cid in ordered_ids(lineup, channels):
        ch = channels.get(str(cid))
        if ch is None or str(cid) in seen or not listed(ch, off) or not ch.get("uuid"):
            continue
        seen.add(str(cid))
        # A lineup with a start number numbers its channels in its own order from there.
        out.append((ch, str(start + len(out)) if start is not None else str(ch.get("number") or "")))
    return out


def _same_number(number):
    """What makes two channel numbers the same for an app: the integers of their parts, ATSC style (major.minor), so
    2, 02 and 2.0 are one number and 5.01 is 5.1, while 5.1 and 5.10 are two. The parts stay text without leading
    zeros, so a number of any length compares; text that is not digits and dots compares as itself."""
    parts = number.strip().split(".")
    if not all(part.isascii() and part.isdigit() for part in parts):
        return number
    parts = [part.lstrip("0") or "0" for part in parts]
    while len(parts) > 1 and parts[-1] == "0":
        parts.pop()
    return tuple(parts)


def numbered(config, lineup_id):
    """entries() with a number for every channel (apps and media servers need one): a channel without a number gets
    the next one after the highest number in the lineup, in lineup order. Numbers are unique by their parts (a second
    2, 02 or 2.0 gets a new one; 5.1 and 5.10 are two numbers); each keeps the text it was typed with."""
    rows = entries(config, lineup_id)
    used = set()
    top = 0
    for _ch, number in rows:
        if number:
            key = _same_number(number)
            used.add(key)
            # No app takes a number longer than 15 digits; one that long does not move the next number.
            if isinstance(key, tuple) and len(key[0]) <= 15:
                top = max(top, int(key[0]))
    out, taken = [], set()
    for ch, number in rows:
        if not number or _same_number(number) in taken:
            top += 1
            while (str(top),) in used:
                top += 1
            number = str(top)
            used.add((str(top),))
        taken.add(_same_number(number))
        out.append((ch, number))
    return out


def m3u(config, lineup_id):
    """M3U text for one lineup. Raises KeyError if the lineup does not exist.

    One entry per enabled channel (see entries), in lineup order:
      #EXTINF:-1 channel-id="coax-<id>" tvg-id="coax-<id>" tvg-name=".." tvg-logo=".."
        group-title=".." channel-number=".." tvc-guide-stationid="..",<name>
      {base_url}/stream/{uuid}.ts
    tvc-guide-stationid follows the lineup's guide: always (when the channel has a station id) for
    gracenote and both, never for xmltv, and for per-channel only when the channel's mode is gracenote or both.
    """
    lineup = find_lineup(config, lineup_id)
    if lineup is None:
        raise KeyError(f"unknown lineup: {lineup_id}")
    base_url = ((config.get("server") or {}).get("base_url") or "").strip().rstrip("/")
    lineup_guide = lineup.get("guide") or "per-channel"
    lines = ["#EXTM3U"]
    for ch, number in entries(config, lineup_id):
        coax_id = f"coax-{ch['id']}"
        name = ch.get("name") or ""
        attrs = [
            ("channel-id", coax_id),
            ("tvg-id", coax_id),
            ("tvg-name", name),
            ("tvg-logo", ch.get("logo") or ""),
            ("group-title", ch.get("group") or ""),
            ("channel-number", number),
        ]
        g = ch.get("guide") or {}
        station_id = _attr(g.get("station_id"))
        if lineup_guide in STATION_ID_MODES:
            wants_station = True
        elif lineup_guide == "xmltv":
            wants_station = False
        else:
            wants_station = g.get("mode") in STATION_ID_MODES
        if wants_station and station_id:
            attrs.append(("tvc-guide-stationid", station_id))
        attr_text = " ".join(f'{key}="{_attr(value)}"' for key, value in attrs)
        lines.append(f"#EXTINF:-1 {attr_text},{_title(name)}")
        lines.append(f"{base_url}/stream/{ch['uuid']}.ts")
    return "\n".join(lines) + "\n"


def m3u_universal(config, lineup_id):
    """M3U for any IPTV app (CHANNELS_DVR=0): the lineup's XMLTV address in the header (url-tvg, x-tvg-url) so apps
    load the guide by themselves, a number for every channel (tvg-chno, channel-number), and no Gracenote station
    IDs. Same channels, order and stream addresses as m3u(). Raises KeyError if the lineup does not exist."""
    if find_lineup(config, lineup_id) is None:
        raise KeyError(f"unknown lineup: {lineup_id}")
    base_url = ((config.get("server") or {}).get("base_url") or "").strip().rstrip("/")
    guide_url = f"{base_url}/output/xmltv/{lineup_id}.xml"
    lines = [f'#EXTM3U url-tvg="{_attr(guide_url)}" x-tvg-url="{_attr(guide_url)}"']
    for ch, number in numbered(config, lineup_id):
        coax_id = f"coax-{ch['id']}"
        name = ch.get("name") or ""
        attrs = [
            ("tvg-id", coax_id),
            ("tvg-name", name),
            ("tvg-chno", number),
            ("channel-number", number),
            ("tvg-logo", ch.get("logo") or ""),
            ("group-title", ch.get("group") or ""),
        ]
        # no control characters: the same names as the guide's channel list (xmltv._add_channels)
        attr_text = " ".join(f'{key}="{_attr(xmltv.clean_text(value))}"' for key, value in attrs)
        lines.append(f"#EXTINF:-1 {attr_text},{_title(xmltv.clean_text(name))}")
        lines.append(f"{base_url}/stream/{ch['uuid']}.ts")
    return "\n".join(lines) + "\n"


def xmltv_path(lineup_id):
    """Path of the cached XMLTV file for a lineup: /data/cache/xmltv-<lineup_id>.xml.

    The file may not exist yet (no refresh has run); the server should check and can
    serve xmltv.empty_document() instead. Raises ValueError for an unsafe lineup id.
    """
    return xmltv.guide_path(lineup_id)
