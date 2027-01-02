"""Xtream Codes API output, for IPTV apps such as TiviMate: every lineup switched on, as one live channel list.

A channel in more than one lineup is listed once, from the first lineup it is in (Lineups page order). Categories
are the channels' groups. Streams play through the hub like any other tune (/live/<user>/<pass>/<channel id>.ts);
there is no on demand or catch-up here.
"""

import datetime
import xml.etree.ElementTree as ET
import zlib

from app import pvr
from app.guide import output, xmltv

GAME_IDS = 2_000_000_000   # a game channel's id here is this plus its number: above every config channel id (10**9)


def stream_id(ch):
    """The channel's id in this output: apps want a whole number, and /live/ takes digits only."""
    return GAME_IDS + ch["game_number"] if output.is_game(ch) else ch["id"]


def _may(ch, allowed):
    """allowed: the channel uids (pvr.channel_uid, as str) the caller may have, or None for no filter."""
    return allowed is None or str(pvr.channel_uid(ch, output)) in allowed


def entries(config, allowed=None):
    """(channel, channel number, name) of every channel the lineups switched on list, first lineup first, each
    channel once."""
    seen, out = set(), []
    for lineup in config.get("lineups") or []:
        for ch, number, name in output.dvr_rows(config, output.numbered(config, lineup.get("id"))):
            if stream_id(ch) not in seen:
                seen.add(stream_id(ch))
                out.append((ch, number, name))
    return [row for row in out if _may(row[0], allowed)]


def category_id(group):
    """A stable id for a group name: apps keep favorites and hidden categories by id."""
    return str(zlib.crc32((group or "").encode("utf-8", "surrogatepass")) % 1000000000)


def _group(ch):
    return ch.get("group") or "Other"


def categories(config, allowed=None):
    names = list(dict.fromkeys(_group(ch) for ch, _n, _name in entries(config, allowed)))
    return [{"category_id": category_id(g), "category_name": g, "parent_id": 0} for g in names]


def live_streams(config, category=None, allowed=None):
    rows, out = entries(config), []
    numbers = output.row_numbers(rows, str.isdigit)   # num is a whole number
    for (ch, _n, name), number in zip(rows, numbers):
        cat = category_id(_group(ch))
        if category and category != cat or not _may(ch, allowed):   # numbered over all: a cut moves no number
            continue
        out.append({
            "num": int(number),
            "name": name, "stream_type": "live", "stream_id": stream_id(ch),
            "stream_icon": xmltv._icon_url(ch.get("logo")), "epg_channel_id": output.tvg_id(ch),
            "added": "0", "is_adult": 0, "category_id": cat, "category_ids": [int(cat)],
            "custom_sid": "", "tv_archive": 0, "direct_source": "", "tv_archive_duration": 0,
        })
    return out


def find(config, channel_id, allowed=None):
    """_find, when the caller may have that channel."""
    ch = _find(config, channel_id)
    return ch if ch is None or _may(ch, allowed) else None


def _find(config, channel_id):
    """The channel with this id (stream_id) to play, else None: a listed one, or a source only one. A game channel is found by its number, so one that
    ended since the app read the list is gone."""
    if str(channel_id).isascii() and str(channel_id).isdecimal() and len(str(channel_id)) <= 18 \
            and int(channel_id) > GAME_IDS:
        from app.sports import channels
        ch = channels.find(config, uuid="game-%d" % (int(channel_id) - GAME_IDS))
        listed = ch is not None and any(output.carries_games(lu) for lu in config.get("lineups") or [])
        return ch if listed else None
    for ch, _number, _name in entries(config):
        if str(ch["id"]) == str(channel_id):
            return ch
    # A slot or team channel is never listed (output.source_only), but an app with an older list still plays it.
    return next((ch for ch in config.get("channels") or []
                 if str(ch.get("id")) == str(channel_id) and ch.get("uuid") and ch.get("enabled", True)
                 and output.source_only(config, ch)), None)


def login_info(base, username, password, timezone="UTC"):
    """player_api.php without an action: the account and server the app shows. timezone: coax's (app.tz)."""
    from urllib.parse import urlsplit
    from zoneinfo import ZoneInfo
    parts = urlsplit(base)
    host = parts.hostname or ""
    host = "[%s]" % host if ":" in host else host            # IPv6, as an app writes it back into an address
    port = str(parts.port or (443 if parts.scheme == "https" else 80))
    try:
        now = datetime.datetime.now(ZoneInfo(timezone))
    except (KeyError, ValueError, OSError):   # an unknown zone (ZoneInfoNotFoundError is a KeyError) or an empty one
        timezone, now = "UTC", datetime.datetime.now(datetime.timezone.utc)
    return {
        "user_info": {
            "username": username, "password": password, "message": "", "auth": 1, "status": "Active",
            "exp_date": None, "is_trial": "0", "active_cons": "0", "created_at": "0", "max_connections": "0",
            "allowed_output_formats": ["ts"],
        },
        "server_info": {
            "url": host, "port": port, "https_port": port if parts.scheme == "https" else "443",
            "server_protocol": parts.scheme or "http", "rtmp_port": "0", "timezone": timezone,
            "timestamp_now": int(now.timestamp()), "time_now": now.strftime("%Y-%m-%d %H:%M:%S"),
        },
    }


def m3u_plus(config, base, username, password, allowed=None):
    """get.php: the same channels as an M3U, with stream addresses that carry the login."""
    from urllib.parse import quote
    base = output._no_surrogates(str(base or ""))   # a surrogate base_url must not crash the playlist encode
    lines, rows = ["#EXTM3U"], entries(config)
    numbers = output.row_numbers(rows)
    for (ch, _n, name), number in zip(rows, numbers):
        if not _may(ch, allowed):
            continue
        attrs = [("tvg-id", output.tvg_id(ch)), ("tvg-name", name), ("tvg-logo", xmltv._icon_url(ch.get("logo"))),
                 ("tvg-chno", number), ("group-title", _group(ch))]
        text = " ".join('%s="%s"' % (k, output._attr(v)) for k, v in attrs)
        lines.append("#EXTINF:-1 %s,%s" % (text, output._title(name)))
        lines.append("%s/live/%s/%s/%s.ts" % (base, quote(output._no_surrogates(str(username or "")), safe=""),
                                              quote(output._no_surrogates(str(password or "")), safe=""),
                                              output._no_surrogates(str(stream_id(ch)))))
    return "\n".join(lines) + "\n"


class _Gone(Exception):
    """The app closed the connection while the guide was being sent."""


def write_xmltv(config, write, allowed=None):
    """xmltv.php: the lineups' cached guides as one document, each channel's elements from the first lineup that
    lists it. Every channel goes before any programme, as XMLTV requires. write(bytes) is called in pieces."""
    write(b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax">\n')
    keep = None if allowed is None else {output.tvg_id(ch) for ch, _n, _name in entries(config, allowed)}
    owner = {}        # coax-<id> -> the first lineup that lists it; a damaged guide keeps what it already claimed

    def send(data):   # an app that hangs up ends the whole document, not just this lineup's guide
        try:
            write(data)
        except OSError as exc:
            raise _Gone from exc

    lineups = [lineup for lineup in config.get("lineups") or [] if lineup.get("enabled", True) is not False]
    try:
        for tag in ("channel", "programme"):   # each guide is read once per tag
            for lineup in lineups:
                lid = lineup.get("id")
                try:
                    for _event, elem in ET.iterparse(xmltv.guide_path(lid)):
                        if elem.tag not in ("channel", "programme"):
                            continue
                        if elem.tag == tag:
                            ref = elem.get("id") if tag == "channel" else elem.get("channel")
                            if (keep is None or ref in keep) and owner.setdefault(ref, lid) == lid:
                                elem.tail = "\n"
                                send(b"  " + ET.tostring(elem, encoding="utf-8", xml_declaration=False))
                        elem.clear()
                except (OSError, ValueError, ET.ParseError):
                    pass      # no guide written for this lineup yet, or a damaged one
    except _Gone as gone:
        raise gone.__cause__
    write(b"</tv>\n")
