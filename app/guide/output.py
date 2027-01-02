"""Lineup output for Channels DVR: the M3U playlist and the cached XMLTV file path."""

import copy
import json
import logging
import math
import os
import re
import threading
import unicodedata

from app.guide import events, xmltv

log = logging.getLogger("coax.guide.output")

STATION_ID_MODES = ("gracenote", "both")

_SURROGATES = re.compile("[\ud800-\udfff]")


def _no_surrogates(text):
    """Lone surrogates (JSON \\ud800 escapes in a name) crash the handler's UTF-8 encode of
    the whole playlist: strip them from names written into M3U attributes/titles."""
    return _SURROGATES.sub("", text)


def _attr(value):
    """Make a value safe inside a double-quoted M3U attribute.

    M3U has no escape syntax, so double quotes become single quotes and line breaks
    become spaces. Anything else is passed through unchanged.
    """
    text = "" if value is None else str(value)
    text = _no_surrogates(re.sub(r"[\r\n\t]+", " ", text).replace('"', "'"))
    return text.strip()


def _title(value):
    """Channel title after the comma: one line, no surrounding whitespace."""
    text = re.sub(r"[\r\n\t]+", " ", "" if value is None else str(value))
    return _no_surrogates(text.replace('"', "'")).strip()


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
        if part.isdecimal() and len(part) <= 18:   # not isdigit: ❶ is a digit int() cannot read; unbounded runs neither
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


def with_provider_numbers(config):
    """A deep copy with each channel's provider number as _pnum, which ordered_ids sorts a provider-sorted lineup
    by, for callers without the server: App.provider_num's rule (the number_stream ref else the first stream, its
    catalog stream's "num"), from the same catalog cache files."""
    from app.providers import catalog
    config = copy.deepcopy(config)
    by_provider = {}
    for ch in config.get("channels") or []:
        ref = ch.get("number_stream") or (ch.get("streams") or [None])[0]
        num = ""
        if ref:
            pid = ref.get("provider")
            if pid not in by_provider:
                try:
                    entry = catalog.load(pid)
                except Exception:  # noqa: BLE001 - no catalog: "" like App.provider_num on a miss
                    log.exception("catalog of %s unreadable for provider numbers", pid)
                    entry = None
                by_provider[pid] = {str(s.get("stream_id")): s
                                    for s in (entry or {}).get("streams") or [] if isinstance(s, dict)}
            stream = by_provider[pid].get(ref.get("stream_id"))
            num = str((stream or {}).get("num") or "")
        ch["_pnum"] = num
    return config


def off_providers(config):
    """Ids of the providers switched off on the Providers page."""
    return {str(p.get("id")) for p in config.get("providers") or [] if p.get("enabled", True) is False}


def listed(config, ch, off):
    """Whether a channel goes into a playlist: enabled, and not one whose every stream is on a provider that is
    switched off (a channel without streams is listed as before)."""
    from app.providers import tuners
    return ch.get("enabled", True) and not tuners.all_off(config, ch.get("streams"), off)


def find_lineup(config, lineup_id):
    for lineup in config.get("lineups") or []:
        if str(lineup.get("id")) == str(lineup_id):
            return lineup
    return None


def _entries(config, lineup_id, channels=None):
    """(channel, position, name) for each channel m3u() lists for a lineup, in its order: [] when the lineup is
    switched off. Raises KeyError if the lineup does not exist. position counts from 1 and includes the channels
    left out as sources only (source_only), so their neighbors keep their numbers. name is the channel's own."""
    lineup = find_lineup(config, lineup_id)
    if lineup is None:
        raise KeyError(f"unknown lineup: {lineup_id}")
    if lineup.get("enabled", True) is False:
        return []
    out = []
    position = 0
    if channels is None:
        channels = listing(config, lineup)
    for ch in channels:
        position += 1    # a source only channel still takes its number, so its neighbors keep theirs
        if not source_only(config, ch):
            out.append((ch, position, ch.get("name") or ""))
    return out


def source_only(config, ch):
    """Whether a channel is in an event group (a slot channel or a team channel): never in any output (M3U, XMLTV,
    HDHomeRun, Xtream Codes, collections, the DVR snapshot), whatever its event is doing. It stays in config and
    on the Channels page, a tune of its uuid still plays, and its games are listed as game channels (app.sports).
    A lookup that fails makes it an ordinary channel (logged)."""
    try:
        return bool(events.event_group(config, ch))
    except Exception:  # noqa: BLE001 - a bug in the event code must not empty the playlist: an ordinary channel
        log.exception("event group lookup failed")
        return False


# Only group names for configured stream refs, never stale play addresses.
_tv_snapshot = (None, {})
_tv_groups_lock = threading.Lock()


def remember_tv_groups(store):
    """Keep the last known catalog groups across refreshes and restarts. Called on startup,
    config changes and catalog refresh, never from a playlist request or a dry run."""
    global _tv_snapshot
    from app.providers import catalog
    path = os.path.join(store.data_dir, "cache", "tv-groups.json")
    with _tv_groups_lock:
        cfg = store.get()
        active = {p["id"] for p in cfg["providers"] if p.get("tv_only_groups")}
        saved_path, previous = _tv_snapshot
        if path != saved_path:
            previous = {}
            if not active and not os.path.exists(path):
                return
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    previous = {pid: groups for pid, groups in data.items() if isinstance(groups, dict)}
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                log.warning("Could not read the saved TV groups", exc_info=True)
        current, unreadable = {}, set()
        for ch in cfg["channels"] if active or previous else ():
            for ref in ch.get("streams") or []:
                pid, sid = ref.get("provider"), str(ref.get("stream_id"))
                # Clearing the last restriction stops tracking new refs. Keep known groups
                # until the ref itself is removed, even if the stream has since vanished.
                if pid not in active and sid not in previous.get(pid, {}):
                    continue
                try:
                    stream = None if pid in unreadable else catalog.find_stream(pid, sid)
                except Exception:  # noqa: BLE001 - keep this provider's saved groups
                    log.exception("Could not read provider %s for TV groups", pid)
                    unreadable.add(pid)
                    stream = None
                group = stream.get("group") if stream is not None else previous.get(pid, {}).get(sid)
                if isinstance(group, str) and group:
                    current.setdefault(pid, {})[sid] = group
        if current != previous:
            catalog.atomic_write_json(path, current)
        _tv_snapshot = (path, current)


def in_tv_only_group(config, ch):
    """Whether the channel's main stream is in a provider group marked TV-lineup only (providers[].tv_only_groups):
    such a channel is left out of a lineup unless its TV lineup (number_lineup) carries it. It stays in config and
    the provider catalog, so Sports can still find its events and game channels."""
    ref = events.main_ref(config, ch)
    if ref is None:
        return False
    provider = next((p for p in config.get("providers") or []
                     if str(p.get("id")) == str(ref.get("provider"))), None)
    names = (provider or {}).get("tv_only_groups") or []
    if not names:
        return False
    from app.providers import catalog
    pid, sid = ref.get("provider"), str(ref.get("stream_id"))
    try:
        stream = catalog.find_stream(pid, sid)
    except Exception:  # noqa: BLE001 - use the same fallback as a missing catalog
        log.exception("TV-lineup only group lookup failed")
        stream = None
    if stream is not None:
        return stream.get("group") in names
    path, groups = _tv_snapshot
    return (path == os.path.join(os.path.dirname(catalog.cache_path(pid)), "tv-groups.json")
            and groups.get(pid, {}).get(sid) in names)


def tv_only_lineups(config, lineup_id=None):
    """TV lineup ids whose numbers can affect membership, once per TV lineup."""
    if not any(p.get("tv_only_groups") for p in config.get("providers") or []):
        return []
    return sorted({lu["number_lineup"] for lu in config.get("lineups") or []
                   if lu.get("enabled", True) is not False and lu.get("number_lineup") and lu.get("channels")
                   and (lineup_id is None or str(lu.get("id")) == str(lineup_id))})


def prepare_tv_numbers(config, lineup_id=None):
    """Fetch missing numbers before deciding membership or splitting a playlist, even if every channel
    needs a TV match. Only for output and background jobs. Listings under a lock read the cache alone."""
    cdvr = ((config.get("channels_dvr") or {}).get("url") or "").strip()
    if cdvr:
        from app.guide import gracenote
        for lid in tv_only_lineups(config, lineup_id):
            gracenote.lineup_numbers(cdvr, lid)


def _tv_table(config, lineup, *, fetch):
    """Keep the TV numbers and station index together for one listing, even during a background refresh."""
    from app.guide import gracenote
    cdvr = ((config.get("channels_dvr") or {}).get("url") or "").strip() if fetch else ""
    numbers = gracenote.lineup_numbers(cdvr, lineup["number_lineup"])
    matcher = gracenote.cached_matcher(gracenote.regions_of(config)) if numbers.get("stations") else None
    return numbers, matcher


def _tv_carried(config, lineup, channels, table=None):
    """Ids the TV lineup carries by station, call sign or name, even when a tuner supplies their numbers."""
    if not lineup.get("number_lineup"):
        return set()
    from app.guide import gracenote
    numbers, matcher = table or _tv_table(config, lineup, fetch=False)
    if not numbers.get("stations"):
        return set()
    out = set()
    for ch in channels:
        g = ch.get("guide") or {}
        try:
            if (gracenote.number_for(numbers, g, matcher)
                    or gracenote.number_by_name(numbers, matcher, g, ch.get("name") or "")):
                out.add(str(ch.get("id")))
        except Exception:  # noqa: BLE001 - no confirmed match for this channel, keep checking the rest
            log.exception("Could not check TV membership of channel %s", ch.get("id"))
    return out


def tv_only_exclusions(config, lineup, channels=None, table=None):
    """String ids the TV carriage rule excludes from this lineup. XMLTV checks its own membership list
    without imposing the playlist's other requirements (such as a stream uuid)."""
    if not any(p.get("tv_only_groups") for p in config.get("providers") or []):
        return set()
    if channels is None:
        members = {str(cid) for cid in lineup.get("channels") or []}
        channels = (ch for ch in config.get("channels") or [] if str(ch.get("id")) in members)
    restricted = [ch for ch in channels if in_tv_only_group(config, ch)]
    if not restricted:
        return set()
    return {str(ch.get("id")) for ch in restricted} - _tv_carried(config, lineup, restricted, table)


def listing(config, lineup, tv_excluded=None, *, table=None):
    """The channels a lineup's M3U goes through, in its order: each id once, listed (not off), with a uuid, the
    source only channels (source_only) included. Other channels in a TV-lineup only group (in_tv_only_group)
    are left out unless the lineup's TV lineup carries them."""
    channels = {}
    for ch in config.get("channels") or []:
        channels.setdefault(str(ch.get("id")), ch)
    off = off_providers(config)
    seen, candidates = set(), []
    for cid in ordered_ids(lineup, channels):
        ch = channels.get(str(cid))
        if ch is None or str(cid) in seen or not listed(config, ch, off) or not ch.get("uuid"):
            continue
        seen.add(str(cid))
        candidates.append(ch)
    if tv_excluded is None:
        tv_excluded = tv_only_exclusions(config, lineup, candidates, table)
    for ch in candidates:
        # Event sources still reserve their numbers and supply events. _entries omits them from the playlist.
        if str(ch.get("id")) not in tv_excluded or source_only(config, ch):
            yield ch


def dvr_rows(config, rows):
    """Filter after numbering so app-only channels reserve the same numbers on every device."""
    from app import pvr
    states = {}
    return [row for row in rows if not pvr.drm_only(config, row[0], states)]


def dvr_channels(config, channels):
    """The channel dictionaries a DVR can receive, without changing app membership."""
    from app import pvr
    states = {}
    return [ch for ch in channels if not pvr.drm_only(config, ch, states)]


def listed_channels(config, lineup_id):
    """The channel dicts m3u() lists for a lineup, in its order: [] when the lineup is switched off. Raises KeyError
    if the lineup does not exist. Channel collections use this so a collection holds exactly what the DVR loads:
    a source only channel is not in its collection either."""
    return [ch for ch, _position, _name in _entries(config, lineup_id)]


def hidden_tv_only_ids(config):
    """Hide restricted channels unless one of their enabled lineups carries them. The Guide can
    show carried event sources even though listed_channels always leaves them out of the playlist."""
    if not any(p.get("tv_only_groups") for p in config.get("providers") or []):
        return set()
    restricted = {str(ch.get("id")): ch for ch in config.get("channels") or [] if in_tv_only_group(config, ch)}
    hidden = set(restricted)
    for lineup in config.get("lineups") or []:
        if not hidden:
            break
        if lineup.get("enabled", True) is False:
            continue
        members = hidden.intersection(str(cid) for cid in lineup.get("channels") or [])
        if members:
            hidden -= _tv_carried(config, lineup, (restricted[cid] for cid in members))
    return hidden


def unique_numbers(numbers, keep=bool, floor=0):
    """Each number kept when keep(number) and no earlier one has it; the rest get whole numbers above the highest
    whole part in the list (and above floor), so no two channels share one. For outputs that need a number on
    every channel."""
    def _whole_int(s):
        return int(s) if s.isascii() and s.isdecimal() and len(s) <= 18 else None

    top = max((v for n in numbers if (v := _whole_int(n.split(".")[0])) is not None), default=0)
    top = max(top, floor)
    seen, out = set(), []
    for n in numbers:
        whole, dot, frac = n.partition(".")
        _wi = _whole_int(whole)
        key = (_wi if _wi is not None else whole, frac)   # "01" and "1" are one number
        if keep(n) and key not in seen:
            seen.add(key)
        else:
            top += 1
            n = str(top)
        out.append(n)
    return out


def row_numbers(rows, keep=bool):
    """unique_numbers over numbered() rows, the game channels' pool numbers claimed first, so a lineup channel on
    one of them moves and the game channel never does. numbered() already de-collides against held game numbers
    (_claim_pool, stable above the pool); this pass then guarantees every row a unique kept number, as HDHR
    and Xtream clients require one on every channel."""
    rows = _claim_pool(rows)
    order = sorted(range(len(rows)), key=lambda i: not is_game(rows[i][0]))    # stable: the rest keep their order
    out = [""] * len(rows)
    for i, n in zip(order, unique_numbers([rows[i][1] for i in order], keep)):
        out[i] = n
    return out


def _claim_pool(rows, reserved=(), whole=False):
    """Game channels hold their pool numbers (6000-6599) outright: an ordinary channel numbered on one a live
    game channel holds moves to the first free number above the pool, on every numbering path (its own number,
    a start number block walking into the pool, a tuner's or TV lineup's carried number). Two channels on one
    number files the game's program on the wrong channel in Channels DVR; "" (no number) is left alone. The
    bump target (first free above the pool) is the same whenever the collision happens, unlike row_numbers'
    above-the-highest rule (which HDHR/XC need, as every channel there must bear a number).
    whole: the lineup lists game channels and something is followed, so the whole pool is held whether a game is
    live or not. Held only while live, a channel on 6001 read 6001, 6600 or 6601 as games came and went, and each
    move is a renumber in Channels DVR."""
    held = {_num(str(ch["game_number"])) for ch, _n, _name in rows if is_game(ch)}
    try:
        from app.sports import guide as sports
        top = sports.LAST
        if whole:
            held |= {(n, "") for n in range(sports.FIRST, sports.LAST + 1)}
    except Exception:  # noqa: BLE001 - no sports code: the bump target only needs to clear the rows below
        top = 0
    if not held:
        return rows

    def key_of(n):
        whole, _dot, frac = n.partition(".")
        return (int(whole), frac) if whole.isascii() and whole.isdecimal() and len(whole) <= 18 else None

    # Reserved numbers (a TV lineup's station numbers, the pool) are never bump targets either, even when
    # the channel holding one is not in these rows (source-only channels are numbered but not emitted).
    taken = {k for k in (key_of(n) for _ch, n, _name in rows if n) if k is not None} | set(reserved)
    out = []
    for ch, n, name in rows:
        if n and not is_game(ch) and key_of(n) in held:
            top += 1
            while (top, "") in taken:
                top += 1
            taken.add((top, ""))
            out.append((ch, str(top), name))
        else:
            out.append((ch, n, name))
    return out


def _numbering_input(config, lineup_id):
    """Use one membership decision for visible entries and source-only number reservations."""
    lineup = find_lineup(config, lineup_id)
    table = _tv_table(config, lineup, fetch=True) if lineup and tv_only_lineups(config, lineup_id) else None
    channels = list(listing(config, lineup, table=table)) if lineup and lineup.get("enabled", True) is not False else []
    return lineup, channels, _entries(config, lineup_id, channels), table


def numbered(config, lineup_id, stations_out=None):
    """(channel, channel number, name) for each channel m3u() lists for a lineup, in its order. A lineup with a start
    number numbers its channels in its own order from there; a lineup with a TV lineup (number_lineup) takes that
    lineup's numbers (_real_numbers); else a channel keeps its own number ("" for none)."""
    lineup, channels, entries, table = _numbering_input(config, lineup_id)
    # The whole game pool stays reserved while games are followed, so ordinary channels do not renumber as
    # games come and go. A legacy single all-HLS source carries no game channels (games() is [] there).
    carries = carries_games(lineup)
    direct = carries and lineup_direct_hls(config, lineup_id, [ch for ch, _, _ in entries])
    whole = carries and not direct and bool((config.get("sports") or {}).get("guide"))
    game_channels = games(config, lineup, direct=direct)
    if lineup.get("number_lineup"):
        reserved = set()
        return _claim_pool(_real_numbers(config, lineup, channels, entries, table, reserved_out=reserved,
                                          stations_out=stations_out) + game_channels,
                           reserved, whole)
    start = lineup.get("start_number")
    start = start if isinstance(start, int) and not isinstance(start, bool) else None
    return _claim_pool([(ch, str(start + position - 1) if start is not None else (ch.get("number") or ""), name)
                        for ch, position, name in entries] + game_channels, whole=whole)


def carries_games(lineup):
    """Whether a lineup lists the game channels: switched on and sending XMLTV (D3): a Gracenote-only lineup cannot
    carry custom programs. A lineup served as one all-HLS source (lineup_direct_hls) cannot carry them either —
    games() checks that with the config in hand; a split lineup lists them in its MPEG-TS part (they are never
    HLS-served, _channel_hls_served)."""
    return (lineup.get("enabled", True) is not False and (lineup.get("guide") or "per-channel") != "gracenote")


def games(config, lineup, direct=None):
    """(channel, number, name) of the live game channels a lineup lists, after its own channels: their pool numbers
    as they are (no start number, no TV lineup numbers). Never in channel collections (grouped), as they come and go."""
    if not carries_games(lineup):
        return []
    if direct is None:
        direct = lineup_direct_hls(config, lineup.get("id"))
    if direct:
        return []   # a single all-HLS source cannot carry game channels (their addresses 404 there)
    try:
        from app.sports import channels
        return [(ch, str(ch["game_number"]), ch.get("name") or "") for ch in channels.channels(config)]
    except Exception:  # noqa: BLE001 - a bug in the sports code must not empty the playlist
        log.exception("game channels left out of lineup %s", lineup.get("id"))
        return []


def is_game(ch):
    return "game_number" in ch


def tvg_id(ch):
    """The channel-id and tvg-id: coax-<id>, or a game channel's fixed coax-game-<n>."""
    return "coax-game-%d" % ch["game_number"] if is_game(ch) else "coax-%s" % ch["id"]


def _tuner_number(providers, ch):
    """The tuner's own channel number when the channel's main stream is an HDHomeRun, else ""."""
    main = next((s for s in ch.get("streams") or [] if not s.get("disabled") and s.get("provider") in providers), None)
    if main is None or providers[main["provider"]].get("type") != "hdhomerun":
        return ""
    number = str(main.get("stream_id") or "")
    return number if re.match(r"^\d+(\.\d+)?$", number) else ""


def _num(n):
    whole, _dot, frac = n.partition(".")
    return (int(whole), frac)   # "01" and "1" are one number


def block_start(numbers):
    """Where a lineup's block starts when none is set: the next thousand after the TV lineup's highest number, and
    one more when that number is in the last 200 of its thousand (1500 -> 2000, 1800 -> 3000), so the TV lineup
    can grow without reaching the block."""
    top = max((_num(n)[0] for n in numbers.values()), default=0)
    return (top // 1000 + (2 if top % 1000 >= 800 else 1)) * 1000


def tv_group(lineup):
    """The group name of a lineup's TV lineup ("Xfinity San Francisco lineup"), "" without one: the channels that
    took their numbers from it, for a Channels DVR collection beside the lineup's own groups."""
    name = str(lineup.get("number_lineup_name") or "").strip()
    return "%s lineup" % name if lineup.get("number_lineup") and name else ""


def grouped(config, lineup_id):
    """(channel, group names) for each channel m3u() lists for a lineup: its own group, and the TV lineup's group
    (tv_group) when its number comes from there. Raises KeyError if the lineup does not exist."""
    lineup, channels, entries, table = _numbering_input(config, lineup_id)
    carried, tv = set(), tv_group(lineup)
    if tv:
        _real_numbers(config, lineup, channels, entries, table, carried)
    return [(ch, list(dict.fromkeys(g for g in (ch.get("group") or "", tv if str(ch.get("id")) in carried else "")
                                    if g))) for ch, _p, _n in entries]


def _real_numbers(config, lineup, channels, entries, table, carried=None, reserved_out=None, stations_out=None):
    """Numbers from a real TV lineup (number_lineup, e.g. Xfinity), claimed in this order, each in coax order:

    1. a channel on an HDHomeRun tuner keeps the tuner's number (unless the lineup's tuner_numbers is off);
    2. a channel the TV lineup carries, by station, call sign or name, takes its number there;
    3. a channel whose number in 1 or 2 a channel above already has takes the first free number after it, and a
       channel the TV lineup does not carry the first free number after the channel most like it there
       (gracenote.number_near), team and event channels excepted; never one the TV lineup uses for something else;
    4. every other channel (team and event channels, a channel like nothing in the TV lineup) is
       counted up from the lineup's block_start, or from block_start() of the TV lineup when none is set.

    Every channel of the lineup is numbered, the source only channels (source_only) too, so tagging or untagging an
    event group moves nobody else. When the TV lineup's numbers cannot be read, every channel keeps its own. `carried`, a set, is
    given the ids of the channels numbered in 2 and 3."""
    if not entries:
        return []   # switched off or empty: no reason to ask the DVR
    from app.guide import gracenote
    numbers, matcher = table or _tv_table(config, lineup, fetch=True)
    if stations_out is not None:
        stations_out.append(bool(numbers.get("stations")))   # the one read numbering itself used
    if not numbers.get("stations"):
        if reserved_out is not None:
            from app.sports import guide as _sports
            reserved_out.update((_n, "") for _n in range(_sports.FIRST, _sports.LAST + 1))
        own = unique_numbers([ch.get("number") or "" for ch, _p, _n in entries])
        return [(ch, n if ch.get("number") else "", name) for (ch, _p, name), n in zip(entries, own)]
    providers = {p["id"]: p for p in config.get("providers") or [] if p.get("enabled", True) is not False}
    tuners = lineup.get("tuner_numbers", True) is not False
    block = lineup.get("block_start")
    block = block if isinstance(block, int) and not isinstance(block, bool) else block_start(numbers["stations"])
    reserved = {_num(n) for n in numbers["stations"].values()}   # the TV lineup's own numbers: never handed out
    from app.sports import guide as sports
    reserved |= {(n, "") for n in range(sports.FIRST, sports.LAST + 1)}   # nor the game channel pool's (D5)
    if reserved_out is not None:
        reserved_out.update(reserved)
    taken, got, wanted, near = set(), {}, {}, {}

    def claim(i, n):
        if _num(n) not in taken:
            taken.add(_num(n))
            got[i] = n

    for i, ch in enumerate(channels):   # 1: tuners
        wanted[i] = _tuner_number(providers, ch) if tuners else ""
        if wanted[i]:
            claim(i, wanted[i])
    for i, ch in enumerate(channels):   # 2: carried by the TV lineup
        if not wanted[i]:
            g = ch.get("guide") or {}
            wanted[i] = (gracenote.number_for(numbers, g, matcher)
                         or gracenote.number_by_name(numbers, matcher, g, ch.get("name") or ""))
            if wanted[i]:
                claim(i, wanted[i])
            elif not source_only(config, ch):   # the TV lineup does not carry it: beside the channel most like it
                near[i] = gracenote.number_near(numbers, matcher, g, ch.get("name") or "")
    for i in range(len(channels)):
        if i in got:
            continue
        if wanted[i] or near.get(i):    # 3: right after its own number (a channel above has it), or one like it
            n = _num(wanted[i] or near[i])[0] + 1
            while (n, "") in taken or (n, "") in reserved:
                n += 1
        else:                           # 4: the block
            while (block, "") in taken or (block, "") in reserved:
                block += 1
            n = block
        claim(i, str(n))
    by_id = {str(ch.get("id")): got[i] for i, ch in enumerate(channels)}
    if carried is not None:
        carried.update(str(ch.get("id")) for i, ch in enumerate(channels)
                       if wanted[i] and not (tuners and _tuner_number(providers, ch)))
    return [(ch, by_id.get(str(ch.get("id")), ""), name) for ch, _p, name in entries]


def sends_station(lineup, ch):
    """The station id the M3U sends for a channel in a lineup (tvc-guide-stationid), "" for none. A lineup's guide
    decides: always (when the channel has a station id) for gracenote and both, never for xmltv, and for per-channel
    only when the channel's mode is gracenote or both."""
    lineup_guide = lineup.get("guide") or "per-channel"
    g = ch.get("guide") or {}
    if lineup_guide in STATION_ID_MODES:
        wants_station = True
    elif lineup_guide == "xmltv":
        wants_station = False
    else:
        wants_station = g.get("mode") in STATION_ID_MODES
    return _attr(g.get("station_id")) if wants_station else ""


def m3u(config, lineup_id, part=None, livetv=False):
    """M3U text for one lineup (or one part of a split lineup). Raises KeyError if the lineup does not exist.

    One entry per enabled channel (see listed; none when the lineup is switched off), in lineup order:
      #EXTINF:-1 channel-id="coax-<id>" tvg-id="coax-<id>" tvg-name=".." tvg-logo=".."
        group-title=".." channel-number=".." tvg-chno=".." tvc-guide-stationid="..",<name>
      {base_url}/stream/{uuid}.ts
    tvc-guide-stationid follows the lineup's guide: always (when the channel has a station id) for
    gracenote and both, never for xmltv, and for per-channel only when the channel's mode is gracenote or both.
    An event slot channel or a team channel (source_only) is never listed and keeps its number reserved: its
    games are listed as game channels (games).

    When livetv=True every URL is {base}/stream/<uuid>.ts; both the direct-HLS branch and the
    direct_url fallback are skipped so the playlist is always coax-only (for /livetv/<lineup>.m3u).
    part "ts"/"hls" (a split lineup, lineup_split): only that part's channels, numbers still computed over
    the whole lineup. part None: every channel, HLS-served ones at their master URL — the text the
    Xtream/HDHomeRun outputs and an unsplit lineup use.

    `tvg-chno` rides beside `channel-number` whenever the number is non-empty (absence =
    "auto-assign me"), in the shared and livetv playlists alike. The `livetv` parameter
    itself changed no bytes on the default path — every URL branch with `livetv=False` is
    the pre-livetv one; `livetv=True` differs only in that every URL is the coax `.ts`
    address.
    """
    lineup = find_lineup(config, lineup_id)
    if lineup is None:
        raise KeyError(f"unknown lineup: {lineup_id}")
    base_url = _no_surrogates(((config.get("server") or {}).get("base_url") or "").strip().rstrip("/"))
    lines = ["#EXTM3U"]
    # A lineup switched off lists no channels, so Channels DVR drops them until it is switched on again.
    for ch, number, name in dvr_rows(config, numbered(config, lineup_id)):
        served = _channel_hls_served(config, lineup, ch)
        if part == "hls" and not served:
            continue
        if part == "ts" and served:
            continue
        coax_id = tvg_id(ch)
        attrs = [
            ("channel-id", coax_id),
            ("tvg-id", coax_id),
            ("tvg-name", name),
            ("tvg-logo", xmltv._icon_url(ch.get("logo"))),
            ("group-title", ch.get("group") or ""),
            ("channel-number", number),
        ]
        if number:
            attrs.append(("tvg-chno", number))
        station_id = sends_station(lineup, ch)
        if station_id:
            attrs.append(("tvc-guide-stationid", station_id))
        attr_text = " ".join(f'{key}="{_attr(value)}"' for key, value in attrs)
        lines.append(f"#EXTINF:-1 {attr_text},{_title(name)}")
        # A channel served as HLS (_channel_hls_served: its lineup opted in and its main is an HLS
        # playlist) is served by coax's own HLS master playlist, backed by the engine loop's segment
        # store — standby/retry/failover stay in coax, and the bridge's subtitle renditions are
        # forwarded in the master. Everything else keeps the historical preference: tuner-direct,
        # else coax's MPEG-TS stream. When livetv=True both branches are skipped: every URL is
        # {base}/stream/<uuid>.ts so the playlist is always coax-only.
        _uuid = _no_surrogates(str(ch["uuid"]))   # a surrogate uuid must not crash the playlist encode
        if livetv:
            lines.append(f"{base_url}/stream/{_uuid}.ts")
        elif served:
            lines.append(f"{base_url}/stream/{_uuid}.m3u8")
        else:
            lines.append(direct_url(config, ch) or f"{base_url}/stream/{_uuid}.ts")
    return "\n".join(lines) + "\n"


def direct_url(config, ch):
    """Channels DVR's own address when the stream the hub would tune is a tuner it has, else "". Smart Standby is
    not asked, so the address does not move.

    Channels DVR then plays its tuner itself, whatever Transcode says, and the video never passes through coax; the
    price is no failover to the channel's backups. Only /output/m3u, the playlist Channels DVR reads, uses it."""
    return _no_surrogates(_direct(config, ch)[0])


def direct_tuner(config, ch):
    """The tuner channel ("<device>/<number>") behind direct_url, "" when the channel plays through coax."""
    return _direct(config, ch)[1]


def _direct(config, ch):
    from app.providers import tuners
    on = {p["id"]: p for p in config.get("providers") or [] if p.get("enabled", True) is not False}
    main = min((s for s in tuners.route(config, ch.get("streams"))
                if not s.get("disabled") and s.get("provider") in on and s.get("stream_id") not in (None, "")),
               key=lambda s: tuners.stream_rank(ch, on[s["provider"]]), default=None)
    url = tuners.dvr_url(config, main) if main else ""
    return url, str(main["stream_id"]) if url else ""


def main_ref(config, ch):
    """(ref, provider) of the channel's main stream: the first one switched on that coax plays, Sling, DirecTV and
    Fubo in their saved order. (None, None) without one. The hub also looks at blocks and scores."""
    from app.providers import fcsources
    providers = {p["id"]: p for p in config.get("providers") or [] if p.get("enabled", True) is not False}
    refs = [(s, providers[s["provider"]]) for s in ch.get("streams") or []
            if not s.get("disabled") and s.get("provider") in providers and not fcsources.refused(providers[s["provider"]], s)]
    return next(iter(refs if ch.get("game") is not None else fcsources.in_order(refs)), (None, None))


def _hls_main_url(config, ch):
    """The channel's main-stream URL when it is an HLS playlist address, else "".

    An HLS playlist stream is one marked format "hls" with an absolute http(s) .m3u8 address —
    what the FastChannels catalog sync stores for bridge channels. Relative or non-playlist
    addresses never qualify (a lineup serving those must keep the MPEG-TS registration).

    A channel created through the channel APIs stores only provider and stream_id in its
    reference (config.validate forbids neither, but never adds format/url), so resolve the
    reference through the provider's catalog — the way hub._open decides the engine format —
    before giving up: an opted-in lineup of such channels is still HLS. Only what the catalog
    reports as an HLS playlist qualifies, never a bare stream_id on an unknown provider."""
    main, provider = main_ref(config, ch)
    if main is None:
        return ""
    fmt = main.get("format") or ""
    url = main.get("url") or ""
    if not fmt and not url and main.get("stream_id") not in (None, ""):
        try:
            from app.providers import catalog, stream_format
            fmt = stream_format(provider, main) or ""
            hit = catalog.find_stream(main["provider"], str(main["stream_id"])) or {}
            url = hit.get("url") or ""
            fmt = fmt or hit.get("format") or ""
        except Exception:  # noqa: BLE001 - no catalog: the inline check below still applies
            pass
    if fmt != "hls":
        return ""
    return url if re.match(r"https?://\S+\.m3u8(?:\?\S*)?$", url) else ""


def _hls_opted_in(config, lineup):
    """Whether a lineup asks for HLS serving at all: the direct_hls opt-in, transcoding off, switched on."""
    return (lineup is not None and lineup.get("enabled", True) is not False
            and lineup.get("direct_hls") is True
            and (config.get("transcode") or "off") == "off")


def _channel_hls_served(config, lineup, ch):
    """True when this channel is served as HLS: its lineup opted in (_hls_opted_in) and its main stream
    is an HLS playlist (_hls_main_url), on a provider that does not transcode on input. Game channels
    are never served (their streams are whatever the providers have), nor one Channels DVR plays itself."""
    if is_game(ch) or not _hls_opted_in(config, lineup) or direct_url(config, ch):
        return False
    main, provider = main_ref(config, ch)
    if main is None or provider.get("transcode_input") is True:
        return False
    return bool(_hls_main_url(config, ch))


def lineup_direct_hls(config, lineup_id, listed=None):
    """True when an enabled lineup opts in ("direct_hls": true), transcoding is off, and every
    channel m3u() lists for it is HLS-served (_channel_hls_served).

    Such a lineup registers with Channels DVR as one HLS source whose entries are coax's own
    master playlists (/stream/<uuid>.m3u8), served from the engine loop's segment store: the
    loop keeps its reserve buffer, shared-viewer behavior, keepalive and failover exactly as
    for MPEG-TS output, while the bridge's multi-audio tracks and WebVTT subtitle renditions
    (forwarded in the master) reach clients untouched — coax's TS output cannot carry them.
    Channels registers one format per source. A mixed lineup splits instead (lineup_split).
    Opt-in only: never a default. Unknown lineup: False.
    """
    lineup = find_lineup(config, lineup_id)
    if not _hls_opted_in(config, lineup):
        return False
    if listed is None:
        try:
            listed = listed_channels(config, lineup_id)
        except KeyError:
            return False
    listed = dvr_channels(config, listed)
    if not listed:
        return False
    return all(_channel_hls_served(config, lineup, ch) for ch in listed)


def lineup_split(config, lineup_id):
    """True when an opted-in lineup serves as two Channels DVR sources: its HLS-served channels as an
    HLS source, the rest (and the game channels) as the MPEG-TS source it already is. Needs both parts
    non-empty: all-served is the legacy single HLS source (lineup_direct_hls), none-served is a plain
    MPEG-TS source. Automatic from the flag; the flag off is the opt-out. Unknown lineup: False."""
    lineup = find_lineup(config, lineup_id)
    if not _hls_opted_in(config, lineup):
        return False
    try:
        listed = listed_channels(config, lineup_id)
    except KeyError:
        return False
    listed = dvr_channels(config, listed)
    if not listed:
        return False
    served = [_channel_hls_served(config, lineup, ch) for ch in listed]
    return any(served) and not all(served)


def served_window(state):
    """The engine's state with the window the playlists list: from its "from" on, the breaks up to that segment in "dseq".
    The segments before it stay on disk for a player that still has them listed."""
    try:
        start, segs = state.get("from"), state.get("segs") or []
        kept = [e for e in segs if e[0] >= start] if isinstance(start, int) else []
        if not kept:
            return state
        gone = sum(e[2] for e in segs if len(e) > 2 and e[0] <= kept[0][0])
        return {**state, "segs": [kept[0][:2]] + kept[1:], "dseq": (state.get("dseq") or 0) + gone}
    except (TypeError, IndexError):     # broken: variant_playlist leaves out what is
        return state


def variant_playlist(state, query="", clock=None):
    """Media playlist text for the loop's stored segment window, or None when nothing is stored yet.

    `state` is the engine loop's published state dict (its "segs" window of [seq, duration]
    pairs plus "init"/"tgt"). Segment URIs are relative to the channel's variant URL
    (/stream/<uuid>/variant.m3u8), so they resolve beside it. A window entry with a third item is a segment
    that does not continue the one before it (another stream after a failover or a Switch, or a break of the source's
    own): it gets that many EXT-X-DISCONTINUITY, and "dseq" counts those that already left the window.
    `query` (the token, ads=1 or ads=marks, both or empty) goes on every address: players do not carry the playlist's own over.
    `clock` records the published window and its discontinuity sequence and optionally supplies program dates.
    """
    state = served_window(state) if isinstance(state, dict) else {}
    segs = []
    for e in state.get("segs") or []:
        if not isinstance(e, (list, tuple)) or len(e) < 2:
            continue
        seq, dur = e[0], e[1]
        if isinstance(seq, bool) or isinstance(dur, bool) \
                or not isinstance(seq, (int, float)) or not isinstance(dur, (int, float)) \
                or not (0 <= seq < 10 ** 15) or not (0 < dur < 3600) \
                or not math.isfinite(seq) or not math.isfinite(dur):
            continue
        segs.append(e)
    if not segs:
        return None
    first = int(segs[0][0])
    _tgt = state.get("tgt")
    target = _tgt if isinstance(_tgt, (int, float)) and not isinstance(_tgt, bool) \
        and 0 < _tgt < 3600 and math.isfinite(_tgt) \
        else max((float(e[1]) for e in segs), default=6)
    # EXT-X-MAP needs version 6+ (without EXT-X-I-FRAMES-ONLY); plain TS segments stay at 3.
    version = 6 if state.get("init") else 3
    lines = ["#EXTM3U", f"#EXT-X-VERSION:{version}",
             f"#EXT-X-TARGETDURATION:{max(1, int(target))}",
             f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    _dseq = 0
    if state.get("dseq") or any(len(e) > 2 for e in segs):
        try:
            _dseq = int(state.get("dseq") or 0)
        except (TypeError, ValueError, OverflowError):
            _dseq = 0
        _dseq = _dseq if 0 <= _dseq < 10 ** 15 else 0
        lines.append(f"#EXT-X-DISCONTINUITY-SEQUENCE:{_dseq}")
    if state.get("init"):
        lines.append('#EXT-X-MAP:URI="init.mp4%s"' % query)
    dates = clock(segs, _dseq) if clock else {}
    for e in segs:
        if len(e) > 2:
            lines += ["#EXT-X-DISCONTINUITY"] * (e[2] if isinstance(e[2], int) and 0 < e[2] < 100 else 1)
        if int(e[0]) in dates:
            lines.append("#EXT-X-PROGRAM-DATE-TIME:" + dates[int(e[0])])
        lines.append(f"#EXTINF:{float(e[1]):.3f},")
        lines.append(f"seg/{int(e[0])}.ts{query}")
    return "\n".join(lines) + "\n"


def _hls_attr_spans(text):
    """{KEY: (value, start, end)} of one HLS tag's attributes, parsed quote-aware (commas
    inside quotes don't split; a NAME="TYPE=AUDIO" value is data, never an attribute).
    start/end span the value CONTENT in text, so a caller can replace exactly that span."""
    spans = {}
    parts, start, in_quote = [], 0, False
    for idx, ch in enumerate(text):
        if ch == '"':
            in_quote = not in_quote
        elif ch == "," and not in_quote:
            parts.append((start, text[start:idx]))
            start = idx + 1
    parts.append((start, text[start:]))
    for off, seg in parts:
        m = re.match(r'\s*([A-Za-z0-9-]+)\s*=\s*("[^"]*"|[^,]*)', seg)
        if not m:
            continue
        key = m.group(1).upper()
        raw = m.group(2)
        vs, ve = off + m.start(2), off + m.end(2)
        if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
            value, vs, ve = raw[1:-1], vs + 1, ve - 1
        else:
            value = raw.strip()
            lead = len(raw) - len(raw.lstrip())
            vs += lead
            ve = vs + len(value)
        if key not in spans:
            spans[key] = (value, vs, ve)
    return spans


def _hls_attrs(text):
    """One HLS tag's attributes (values only; see _hls_attr_spans for replacement spans)."""
    return {k: v[0] for k, v in _hls_attr_spans(text).items()}


def _media_groups(lines, kind):
    """GROUP-ID values of the forwarded EXT-X-MEDIA lines of one TYPE (SUBTITLES/AUDIO), in
    order of first appearance: what the variant's SUBTITLES=/AUDIO= must name, nothing assumed."""
    groups = []
    for line in lines or []:
        if not isinstance(line, str) or not line.startswith("#EXT-X-MEDIA:"):
            continue
        attrs = _hls_attrs(line[len("#EXT-X-MEDIA:"):])
        if attrs.get("TYPE") != kind:
            continue
        gid = attrs.get("GROUP-ID")
        if gid and '"' not in gid and all(32 <= ord(ch) <= 126 for ch in gid) and gid not in groups:
            groups.append(gid)   # a quote/control in an unquoted GROUP-ID would malform STREAM-INF
    return groups


def master_playlist(media_lines, bandwidth=0, resolution="", variant="/stream/variant.m3u8"):
    """Master playlist text: rendition lines (verbatim EXT-X-MEDIA from the upstream master,
    already absolute-ized by the caller) plus the single looped variant.

    `variant` is the URI of this channel's variant playlist: the master lives at
    /stream/<uuid>.m3u8, so a bare "variant.m3u8" would resolve to /stream/variant.m3u8 —
    another channel's master route — never this channel's variant. A relative
    "<uuid>/variant.m3u8" or the absolute /stream/<uuid>/variant.m3u8 both resolve right;
    the server passes the absolute form. Rendition groups actually forwarded are associated
    on the variant (SUBTITLES= for TYPE=SUBTITLES, AUDIO= for TYPE=AUDIO — one group each;
    a variant names at most one group per kind, so the first forwarded group wins)."""
    # Strip surrogates ONCE and scan the stripped lines: group ids interpolated into the
    # STREAM-INF line come from _media_groups, so scanning the originals would leak one in.
    _media = [_no_surrogates(line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line))
              for line in (media_lines or [])]
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    lines.extend(_media)
    resolution = _no_surrogates(str(resolution or ""))
    if not re.fullmatch(r"\d+x\d+", resolution):
        resolution = ""   # anything else would inject playlist lines/attributes
    variant = re.sub(r"[\r\n\x00-\x1f\x7f]", "", _no_surrogates(str(variant or "")))
    res = f",RESOLUTION={resolution}" if resolution else ""
    try:
        _bw = int(bandwidth)
    except (TypeError, ValueError, OverflowError):
        _bw = 0
    if isinstance(bandwidth, bool) or _bw <= 0 or _bw > 10 ** 12:
        _bw = 8000000
    attrs = f"BANDWIDTH={_bw}{res}"
    for kind in ("AUDIO", "SUBTITLES"):
        groups = _media_groups(_media, kind)
        if groups:
            attrs += f',{kind}="{groups[0]}"'
    lines.append(f"#EXT-X-STREAM-INF:{attrs}")
    lines.append(variant)
    return "\n".join(lines) + "\n"


def xmltv_path(lineup_id):
    """Path of the cached XMLTV file for a lineup: /data/cache/xmltv-<lineup_id>.xml.

    The file may not exist yet (no refresh has run); the server should check and can
    serve xmltv.empty_document() instead. Raises ValueError for an unsafe lineup id.
    """
    return xmltv.guide_path(lineup_id)
