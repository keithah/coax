"""Load, validate, migrate and save /data/config.json.

All state lives in one JSON file. Writes are atomic (temp file, fsync, rename), the file is kept at mode 0600
because it holds provider passwords, and the previous version is kept as config.json.bak.

The ConfigStore hands out the current config dict through get(). That dict is never mutated in place: every
change goes through update(), which works on a deep copy, validates it, saves it and then swaps it in. Readers
(the hub, the engine helpers, the guide) can therefore hold on to a snapshot without locking.
"""

import copy
import json
import logging
import os
import re
import tempfile
import threading
import uuid as uuidlib

log = logging.getLogger("coax.config")

CURRENT_VERSION = 1
MASK = "********"
DEFAULT_PATH = "/data/config.json"
# Directory holding config.json and cache/. main.py sets it from the config path; other modules read it.
DATA_DIR = "/data"

QUALITY_LIMITS = {"max_height": (144, 2160), "max_kbps": (500, 50000)}   # and their lowest and highest values
TRANSCODE_VALUES = ("off", "1080p60", "1080p30", "720p60", "720p30", "1080p50", "1080p25", "720p50", "720p25")
PROVIDER_TYPES = ("xtream", "m3u", "fastchannels", "hdhomerun", "dvrhdhr")
STREAM_FORMATS = ("hls", "ts")
# Time zones an event group of kind "slots" can read its channel times in; the first is the default.
SLOT_ZONES = ("America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "Europe/London",
              "Europe/Berlin", "UTC")
EVENT_GROUP_KINDS = ("slots", "teams")
GUIDE_MODES = ("gracenote", "xmltv", "none")  # a channel's guide is one source, never both
LINEUP_GUIDES = ("gracenote", "xmltv", "both", "per-channel")
# Which Gracenote guide coax reads for the details it adds itself (gracenote.guide; "" is off). The same names as
# app.guide.airings.BACKENDS: a new Gracenote guide is added to both.
GRACENOTE_GUIDES = ("", "channels_dvr", "plex")
LINEUP_SORTS = ("manual", "provider", "alpha")  # channel order in the lineup's M3U
# Live TV destinations: dest name -> the per-lineup block key that opts a lineup into it. The one
# registry: app.guide.livetv derives DEST_BLOCKS/LIVE_DESTS from this (config imports nothing from
# guide, so the mapping lives here to stay cycle-free).
LIVE_DEST_BLOCKS = {"channels-dvr": "dvr", "plex": "plex", "jellyfin": "jellyfin", "emby": "emby"}
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class ConfigError(ValueError):
    """A validation problem with a message meant for the user."""


_LANGS = []


def languages():
    """The audio language list (app/engine/languages.json, ISO 639-2), most spoken first."""
    if not _LANGS:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "engine", "languages.json"),
                      encoding="utf-8") as f:
                data = json.load(f)
            _LANGS.append({"top": data.get("top", 0),
                           "languages": [{"code": x["code"], "name": x["name"], "aliases": x.get("aliases", [])}
                                         for x in data.get("languages", [])]})
        except (OSError, ValueError) as exc:
            log.warning("language list unreadable: %s", exc)
            return {"top": 0, "languages": []}
    return _LANGS[0]


def language_codes():
    return tuple(x["code"] for x in languages()["languages"])




def default_config():
    return {
        "version": CURRENT_VERSION,
        "server": {"port": 7780, "base_url": "", "new_client_behind_seconds": 30, "channel_shutdown_delay": 10},
        "channels_dvr": {"url": "", "enabled": True},   # enabled: Channels DVR is an output (Settings, Outputs)
        # Plex's guide fills the channels that got no programs from their own guide and have a Plex
        # station (the channel's guide.plex_key, app.guide.plexmatch). Opt in.
        "plex_guide": {"enabled": False},
        # Gracenote's free listings (app.guide.zap2it) for station channels without programs; a lineup is what
        # Settings > Guide found for a postal code. An empty list: off.
        "zap2it": {"lineups": []},
        "transcode": "off",
        "transcode_dolby": False,   # always send Dolby Digital 5.1 at 640k while transcoding
        "audio_language": "",       # ISO 639-2 code of the audio track to prefer while transcoding ("" = main)
        # The most a device of coax's apps gets at home, and anyone away: null, {"max_height": n} or {"max_kbps": n}.
        "quality": {"home": None, "away": None},
        "providers": [],
        "channels": [],
        "lineups": [{"id": "main", "name": "Main", "guide": "per-channel", "channels": []}],
        "xmltv_sources": [],
        "gracenote": {"regions": [], "guide": ""},
        "timezone": "",
        "backups": {"enabled": True, "time": "03:30", "keep": 14},
        "autosave_minutes": 2,
        # Video on demand is removed for now. Its settings (plex, jellyfin and emby "enabled" and folders, providers'
        # "vod", lineups' "plex") keep their defaults, type checks and migrations so a stored config survives until it
        # returns. The comments below describe what they did, not what runs now.
        # coax's own Plex server for on demand titles. identity_dir is the Plex identity container's config folder,
        # mounted read-only (its certificate and machine id); identity_url is that container's address, which
        # checks each Plex client's token. No address is guessed: the user types it in Settings.
        "plex": {"enabled": False, "port": 32499, "identity_dir": "/plex-identity", "identity_url": "",
                 "live_enabled": False,    # serve live channels (HDHR tuners + coax XMLTV), independent of the VOD server above
                 "convert": True,          # convert for apps that cannot play a file as is (off: never)
                 "convert_heavy": False,    # full conversion of 4K, HDR and Dolby Vision video (heavy): off
                 "convert_old_formats": False},   # opt in: every app gets a title converted unless it is H.264, HEVC,
                                                  # AV1, VP9 or VVC in MKV, WebM, MP4, M4V, MOV, TS or MPG
        # Jellyfin plays coax's .strm files from a folder both containers mount: `folder` is where coax writes it,
        # `jellyfin_folder` the same folder as Jellyfin sees it (its libraries point there). url and api_key reach
        # Jellyfin's API, which coax uses to make its Movies and TV Shows libraries.
        "jellyfin": {"enabled": False, "url": "", "api_key": "", "token": "", "user": "", "folder": "/jellyfin",
                     "jellyfin_folder": "/media/coax", "live_enabled": False},
        # Emby, the same way as Jellyfin (`emby_folder` is the folder as Emby sees it), with an API key only.
        "emby": {"enabled": False, "url": "", "api_key": "", "folder": "/emby", "emby_folder": "/media/coax",
                 "live_enabled": False},
        "thesportsdb_key": "",   # TheSportsDB API key for event groups; masked like the Jellyfin API key
        # The Sports page: sports pinned first (taxonomy labels) and what goes in the guide as game channels, each
        # {"kind": "league", "team" or "game", "key": the sports index key}. A whole sport is never followed. A motorsport
        # league may carry "sessions": those of practice, sprint, qualifying, race it is followed for (missing: all).
        # A "game" entry is one game, added by Record on the Sports page (app/sports/record.py) and removed with it.
        # "favorites": leagues and teams pinned on the Sports page (page only), each {"kind": "league" or "team", "key"}.
        # "filter": what the page lists, per dimension (SPORTS_FILTER): {"mode": "all", "only" or "never", "items": [sport
        # labels, region names, country names, league keys or team keys]}. Page only: never the guide.
        "sports": {"pinned": [], "guide": [], "favorites": [], "filter": {}, "game_limit": SPORTS_GAME_LIMIT_DEFAULT},
        # Channel collections coax keeps in Channels DVR, by group name: {"mode": "mine" (coax made it) or
        # "shared" (the user's, coax adds to it), "slug": the DVR collection, "separate": named "<group> (coax)"}.
        # Which groups a lineup puts there is lineup["collections"].
        "dvr_collections": {},
        "next_channel_id": 1,
        "next_provider_id": 1,
        # Where coax's provider traffic leaves the house: a SOCKS5 sidecar (Gluetun or WARP) or direct.
        # Off by default, so an upgrade changes nothing until it is switched on in Settings.
        "egress": __import__("app.egress", fromlist=["default_settings"]).default_settings(),
        # The recorder's settings. No secrets, so no mask/unmask entry.
        "recorder": default_recorder(),
        # Remote access through the built-in Cloudflare Tunnel (Settings > Access). mode: off, free (a random
        # trycloudflare.com address) or account (hostname on the user's own domain). api_token is what the user
        # pasted; the rest is what Connect stored. api_token and tunnel_token are masked like passwords.
        "tunnel": default_tunnel(),
        # Settings > Access > Secure address at home (app/homehttps.py): hostname is what the user typed, "" for off. The
        # rest is the DNS record coax made for it, by which it knows its own. The certificate is a file, not in here.
        "home_https": default_home_https(),
        # Settings > Access: require_signin_at_home True makes the web UI and coax's own apps sign in on the home network
        # too. home_device_admin only sets the default user's first role (auth.migrate, Users.default): False, a viewer.
        # remote_discovery: register a public HTTPS address for six-digit Away from home codes.
        # collect_captions: keep the captions coax's apps send, to build the search for ads on (app/captionlog.py).
        "access": {"require_signin_at_home": False, "home_device_admin": True, "collect_captions": False, "remote_discovery": False, "remote_url": ""},
        # Settings > Access: the mail server (app/mail.py). password is masked like a line's; tested is the digest
        # of the settings the last passed test ran with.
        "mail": default_mail(),
    }


def default_mail():
    return {"host": "", "port": 587, "user": "", "password": "", "sender": "", "tested": "", "verify_invites": False}


TUNNEL_MODES = ("off", "free", "account")
TUNNEL_CONNECT = ("account_id", "zone_id", "tunnel_id", "tunnel_token", "dns_record_id")   # Connect's, by hostname
_HOST_LABELS = r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
_TLD = r"[a-z]{2,63}"
HOSTNAME_RE = re.compile(_HOST_LABELS + _TLD)
# A reverse proxy can also supply a punycode top-level domain.
_REMOTE_HOSTNAME_RE = re.compile(_HOST_LABELS + r"(?:" + _TLD + r"|xn--[a-z0-9-]{0,58}[a-z0-9])")


def default_tunnel():
    return dict({"mode": "off", "api_token": "", "hostname": ""}, **{k: "" for k in TUNNEL_CONNECT})


def default_home_https():
    return {k: "" for k in ("hostname", "zone_id", "record_id", "record_name", "record_address")}


def default_recorder():
    """The recorder block (see default_config): defaults only, unknown keys survive."""
    # keep_days, max_gb: recordings older or beyond that are deleted, 0 for no limit (Store.prune). No "enabled": the
    # folder decides (not writable is off). No pad before: a recording starts when it is asked for.
    return {"root": "/recordings", "retention_version": 1, "max_gb": 0, "keep_days": 0, "pad": {"post": 120}}


def default_provider():
    return {
        "id": "", "name": "", "type": "xtream", "server": "", "m3u_url": "", "xmltv_url": "",
        "user_agent": "", "format": "hls", "refresh_hours": 24, "lines": [], "auto_add": False, "groups": [],
        "max_streams": 0, "enabled": True, "transcode_input": False,   # play this provider through the transcoder even with the global setting off
        # group name -> {"kind": "slots", "zone": zone} or {"kind": "teams", "league": league}
        "event_groups": {},
        # groups whose channels are left out of outputs unless the lineup's TV lineup (number_lineup) carries them
        "tv_only_groups": [],
        # FastChannels only (app/providers/fcsources.py): source -> {"kind": "direct"|"tve"|"", "limit": streams at once,
        # 0 for no limit}, only what was changed, and the order of the sources that trade places
        "sources": {}, "source_order": [],
        "vod": {"movies": [], "series": [], "all": {"movies": [], "series": []},
                                                    "picks": {"movies": [], "series": []},
                                                    "plex_all": {"movies": [], "series": []},
                                                    "plex_picks": {"movies": [], "series": []},
                                                    "jellyfin_all": {"movies": [], "series": []},
                                                    "jellyfin_picks": {"movies": [], "series": []},
                                                    "emby_all": {"movies": [], "series": []},
                                                    "emby_picks": {"movies": [], "series": []}},
    }


SPORTS_GUIDE_KINDS = ("league", "team", "game")
SPORTS_FILTER = ("sports", "regions", "countries", "leagues", "teams")
SPORTS_GAME_LIMIT_DEFAULT = 100
SPORTS_GAME_LIMIT_MIN = 1
SPORTS_GAME_LIMIT_MAX = 300
SPORTS_FILTER_MODES = ("all", "only", "never")


def sports_filter(value):
    """The Sports page's filter with every dimension: a known mode (else "all") and its items, strings, each once."""
    value = value if isinstance(value, dict) else {}
    out = {}
    for dim in SPORTS_FILTER:
        d = value.get(dim) if isinstance(value.get(dim), dict) else {}
        items = d.get("items") if isinstance(d.get("items"), list) else []
        out[dim] = {"mode": d.get("mode") if d.get("mode") in SPORTS_FILTER_MODES else "all",
                    "items": list(dict.fromkeys(i.strip() for i in items if isinstance(i, str) and i.strip()))}
    return out


def normalize_sports(value):
    """The sports block with only what can be used: pins that are sport labels, favorites of a league or a team with a
    key, guide entries of a league, a team or a game with a key, each once (a league's "sessions" cleaned by sports_sessions). Anything else is dropped, never refused, so one stale entry cannot block a save."""
    from app.sports import taxonomy
    value = value if isinstance(value, dict) else {}
    pinned = [p for p in value.get("pinned") or [] if isinstance(p, str) and p in taxonomy.SPORTS] \
        if isinstance(value.get("pinned"), list) else []
    guide = []
    for e in value.get("guide") if isinstance(value.get("guide"), list) else []:
        if (isinstance(e, dict) and e.get("kind") in SPORTS_GUIDE_KINDS and isinstance(e.get("key"), str)
                and e["key"].strip()):
            entry = {"kind": e["kind"], "key": e["key"].strip()}
            picked = sports_sessions(e.get("sessions")) if e["kind"] == "league" else None
            if picked is not None:
                entry["sessions"] = picked
            if not any((x["kind"], x["key"]) == (entry["kind"], entry["key"]) for x in guide):
                guide.append(entry)
    favorites = []
    for e in value.get("favorites") if isinstance(value.get("favorites"), list) else []:
        if isinstance(e, dict) and e.get("kind") in ("league", "team") and isinstance(e.get("key"), str) \
                and e["key"].strip() and {"kind": e["kind"], "key": e["key"].strip()} not in favorites:
            favorites.append({"kind": e["kind"], "key": e["key"].strip()})
    raw_limit = value.get("game_limit")
    if (isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
            and SPORTS_GAME_LIMIT_MIN <= raw_limit <= SPORTS_GAME_LIMIT_MAX):
        game_limit = raw_limit
    else:
        game_limit = SPORTS_GAME_LIMIT_DEFAULT
    return {"pinned": list(dict.fromkeys(pinned)), "guide": guide, "favorites": favorites,
            "filter": sports_filter(value.get("filter")), "game_limit": game_limit}


def sports_sessions(value):
    """A league follow's session filter (motorsport, D6) as stored: the sessions picked, in taxonomy.SESSIONS order,
    unknown values left out; None (nothing stored: every session) for all four or anything that is not a list."""
    from app.sports import taxonomy
    if not isinstance(value, list):
        return None
    picked = [s for s in taxonomy.SESSIONS if s in value]
    return None if len(picked) == len(taxonomy.SESSIONS) else picked


def normalize_event_groups(value):
    """Return a clean event_groups dict: malformed entries are dropped, kind defaults to slots, an unknown slot
    zone becomes the default zone (logged), and a teams entry without a league is dropped."""
    out = {}
    if not isinstance(value, dict):
        return out
    for name, entry in value.items():
        if not isinstance(name, str) or not name or not isinstance(entry, dict):
            continue
        kind = entry.get("kind") or "slots"
        if kind == "teams":
            league = entry.get("league")
            if isinstance(league, str) and league.strip():
                out[name] = {"kind": "teams", "league": league.strip()}
            continue
        zone = entry.get("zone") or SLOT_ZONES[0]
        if zone not in SLOT_ZONES:
            log.warning("event group %r: unknown zone %r, using %s", name, zone, SLOT_ZONES[0])
            zone = SLOT_ZONES[0]
        out[name] = {"kind": "slots", "zone": zone}
    return out


def default_line():
    return {"id": "", "name": "", "server": "", "username": "", "password": "", "max_streams": 1, "search": "",
            "replace": ""}


def default_xmltv_source():
    return {"id": "", "name": "", "url": "", "refresh_hours": 24}


def default_channel():
    return {
        "id": 0, "uuid": "", "number": "", "name": "", "group": "", "logo": "", "enabled": True, "streams": [],
        "guide": {"mode": "none", "station_id": "", "xmltv_id": "", "xmltv_provider": "", "reviewed": False},
    }


def _fill(target, defaults):
    """Add missing keys from defaults (recursing into nested dicts). Returns target."""
    for key, value in defaults.items():
        if key not in target or target[key] is None:
            target[key] = copy.deepcopy(value)
        elif isinstance(value, dict) and isinstance(target[key], dict):
            _fill(target[key], value)
    return target


def lineups_off(config, channel):
    """Whether a channel is only in lineups switched off. One in no lineup is not."""
    mine = [lu for lu in config.get("lineups") or [] if channel.get("id") in (lu.get("channels") or [])]
    return bool(mine) and all(lu.get("enabled", True) is False for lu in mine)


def one_guide(g, xmltv_lineups_only=False):
    """A channel's guide is a Gracenote station or an XMLTV id, never both (mutates g).

    Gracenote is the default: a channel without a mode, or a new channel carrying only the provider's
    tvg-id, is a Gracenote channel waiting for a station, and the tvg-id is kept as a hint for Auto-match
    (the guide never uses it). An XMLTV channel the user set stays XMLTV and drops any station. A channel
    stored as "both" (older builds) keeps its station, unless every lineup it is in takes XMLTV or it has no
    station (then its XMLTV id was its guide).
    """
    mode = g.get("mode")
    if mode == "both" and g.get("xmltv_id") and (xmltv_lineups_only or not g.get("station_id")):
        g["mode"] = "xmltv"   # its XMLTV id was its guide; keep it
    elif mode in (None, "", "both") or (mode == "none" and (g.get("station_id") or g.get("xmltv_id"))):
        g["mode"] = "gracenote" if g.get("station_id") or g.get("xmltv_id") else "none"
    if g["mode"] == "gracenote" and g.get("station_id"):
        g["xmltv_id"] = ""
        g["xmltv_provider"] = ""
    elif g["mode"] == "xmltv" and g.get("station_id"):
        g["station_id"] = ""
        for key in ("call_sign", "station_name", "confidence"):
            g.pop(key, None)
    return g


def _anchor_number_stream(channel):
    """Remember which stream gives a channel its provider number (a lineup sorted by provider number).

    It is the channel's first stream when first seen, and stays put while that stream is on the channel, so
    a Smart Standby promotion or a drag on the Status card never renumbers the lineup."""
    refs = [r for r in channel.get("streams") or [] if isinstance(r, dict)]
    anchor = channel.get("number_stream")
    if isinstance(anchor, dict) and any((r.get("provider"), str(r.get("stream_id"))) ==
                                        (anchor.get("provider"), str(anchor.get("stream_id"))) for r in refs):
        return
    if refs:
        channel["number_stream"] = {"provider": refs[0].get("provider"), "stream_id": str(refs[0].get("stream_id"))}
    else:
        channel.pop("number_stream", None)


def fill_defaults(cfg):
    """Fill every missing key in place, including inside providers, lines and channels."""
    # Older files and backups had inert limit fields. Never activate deletion on upgrade.
    recorder = cfg.get("recorder")
    if isinstance(recorder, dict) and "retention_version" not in recorder:
        if recorder.get("keep_days") or recorder.get("max_gb"):
            log.warning("old recording limits ignored, set limits in Settings > General to enable cleanup")
        recorder.update(keep_days=0, max_gb=0)
    _fill(cfg, default_config())
    for provider in cfg.get("providers") or []:
        if isinstance(provider, dict):
            vod = provider.get("vod")
            if isinstance(vod, dict) and not isinstance(vod.get("all"), dict):
                # Written before the On demand page: every picked group went to Channels DVR whole, so each one
                # is an Add all group now and nothing in Channels DVR changes.
                vod["all"] = {"movies": list(vod.get("movies") or []), "series": list(vod.get("series") or [])}
            _fill(provider, default_provider())
            provider["event_groups"] = normalize_event_groups(provider.get("event_groups"))
            tv_only = provider.get("tv_only_groups")
            provider["tv_only_groups"] = list(dict.fromkeys(
                g.strip() for g in tv_only if isinstance(g, str) and g.strip())) if isinstance(tv_only, list) else []
            for line in provider.get("lines") or []:
                if isinstance(line, dict):
                    _fill(line, default_line())
    for channel in cfg.get("channels") or []:
        if isinstance(channel, dict):
            _fill(channel, default_channel())
            if not channel.get("uuid"):
                channel["uuid"] = str(uuidlib.uuid4())
            _anchor_number_stream(channel)
    for lineup in cfg.get("lineups") or []:
        if isinstance(lineup, dict):
            lineup.setdefault("name", lineup.get("id", ""))
            lineup.setdefault("channels", [])
            if not lineup.get("guide"):
                lineup["guide"] = "per-channel"
            if lineup.get("sort") not in LINEUP_SORTS:
                lineup["sort"] = "manual"
            lineup.setdefault("start_number", None)
            lineup.setdefault("number_lineup", "")   # a real TV lineup's id (Xfinity...) to take numbers from
            lineup.setdefault("number_lineup_name", "")   # its name, for the collection of the channels numbered from it
            lineup.setdefault("block_start", None)   # with number_lineup: where channels it does not carry count from (None: output.block_start)
            lineup.setdefault("tuner_numbers", True)  # with number_lineup: HDHomeRun channels keep the tuner's numbers
            lineup.setdefault("direct_hls", False)   # opt-in: register as an HLS source served from the engine loop's segment store (guide/output.lineup_direct_hls)
            lineup.setdefault("enabled", True)
            lineup.setdefault("collections", [])
            lineup.setdefault("collections_all", False)   # every group is a Channel collection, new ones too...
            lineup.setdefault("collections_off", [])      # ...but these, switched off by hand
    guides = {}   # channel id -> the guides of the lineups it is in
    for lineup in cfg.get("lineups") or []:
        if isinstance(lineup, dict):
            for cid in lineup.get("channels") or []:
                guides.setdefault(cid, set()).add(lineup.get("guide"))
    for ch in cfg.get("channels") or []:
        g = ch.get("guide") if isinstance(ch, dict) else None
        if isinstance(g, dict):
            one_guide(g, guides.get(ch.get("id")) == {"xmltv"})
    if not isinstance(cfg.get("autosave_minutes"), int) or isinstance(cfg.get("autosave_minutes"), bool):
        cfg["autosave_minutes"] = 2
    if not isinstance(cfg.get("timezone"), str):
        cfg["timezone"] = ""
    if not isinstance(cfg.get("gracenote"), dict):
        cfg["gracenote"] = {}
    cfg["gracenote"].setdefault("regions", [])
    cfg["gracenote"].setdefault("guide", "")
    if not isinstance(cfg.get("backups"), dict):
        cfg["backups"] = {}
    if not isinstance(cfg.get("thesportsdb_key"), str):
        cfg["thesportsdb_key"] = ""
    cfg["sports"] = normalize_sports(cfg.get("sports"))
    for key, value in (("enabled", True), ("time", "03:30"), ("keep", 14)):
        cfg["backups"].setdefault(key, value)
    if not isinstance(cfg.get("tunnel"), dict):
        cfg["tunnel"] = {}
    _fill(cfg["tunnel"], default_tunnel())
    if not isinstance(cfg.get("home_https"), dict):
        cfg["home_https"] = {}
    _fill(cfg["home_https"], default_home_https())
    if not isinstance(cfg.get("mail"), dict):
        cfg["mail"] = {}
    _fill(cfg["mail"], default_mail())
    if not isinstance(cfg.get("recorder"), dict):
        cfg["recorder"] = {}
    _fill(cfg["recorder"], default_recorder())
    root = cfg["recorder"]["root"]
    if not isinstance(root, str) or not root.strip():   # saved empty by earlier versions, which _fill leaves alone
        cfg["recorder"]["root"] = default_recorder()["root"]
    if not isinstance(cfg["recorder"].get("pad"), dict):
        cfg["recorder"]["pad"] = {}
    _fill(cfg["recorder"]["pad"], default_recorder()["pad"])
    cfg.pop("kodi", None)   # an old setting: Kodi uses the client API and has no switch of its own
    if not isinstance(cfg.get("plex"), dict):
        cfg["plex"] = {}
    _fill(cfg["plex"], default_config()["plex"])
    if not isinstance(cfg.get("plex_guide"), dict):
        cfg["plex_guide"] = {}
    _fill(cfg["plex_guide"], default_config()["plex_guide"])
    if not isinstance(cfg.get("zap2it"), dict):
        cfg["zap2it"] = {}
    _fill(cfg["zap2it"], default_config()["zap2it"])
    for dest in ("jellyfin", "emby"):   # a config from before Jellyfin or Emby: switched off
        if not isinstance(cfg.get(dest), dict):
            cfg[dest] = {}
        _fill(cfg[dest], default_config()[dest])
    for source in cfg.get("xmltv_sources") or []:
        if isinstance(source, dict):
            _fill(source, default_xmltv_source())
    # next_channel_id must always stay ahead of every id ever handed out
    ids = [c.get("id") for c in cfg.get("channels") or [] if isinstance(c, dict) and isinstance(c.get("id"), int)]
    if not isinstance(cfg.get("next_channel_id"), int) or cfg["next_channel_id"] <= max(ids, default=0):
        cfg["next_channel_id"] = max(ids, default=0) + 1
    # next_provider_id likewise, so a deleted provider's id (p2) is never handed to a new provider
    pids = [int(m.group(1)) for m in (re.match(r"^p(\d+)$", str(p.get("id"))) for p in cfg.get("providers") or []
                                      if isinstance(p, dict)) if m]
    if not isinstance(cfg.get("next_provider_id"), int) or isinstance(cfg.get("next_provider_id"), bool) \
            or cfg["next_provider_id"] <= max(pids, default=0):
        cfg["next_provider_id"] = max(pids, default=0) + 1
    return cfg


def migrate(cfg):
    """Bring an older config up to CURRENT_VERSION. Unknown newer versions are loaded as they are."""
    version = cfg.get("version")
    if not isinstance(version, int) or version < 1:
        # Pre-release files had no version key; the shape is the same as version 1.
        cfg["version"] = 1
        version = 1
    if version > CURRENT_VERSION:
        log.warning("config.json is version %s, newer than this build (%s); loading it as is",
                    version, CURRENT_VERSION)
    # The egress block arrived after version 1 shipped: an older file simply has it off.
    if not isinstance(cfg.get("egress"), dict):
        from app import egress as egressmod
        cfg["egress"] = egressmod.default_settings()
    _rename_plex_source(cfg)
    return cfg


def _rename_plex_source(cfg):
    """A Plex lineup source written by hand with the id "plex" (the plex_guide fill's own store, refused by
    validate) gets a free id, and the channels that named it follow. Without this the file would not load."""
    sources = cfg.get("xmltv_sources")
    if not isinstance(sources, list):
        return
    for source in sources:
        if isinstance(source, dict) and source.get("id") == "plex" and "plex" in source:
            taken = {s.get("id") for s in sources if isinstance(s, dict)}
            taken |= {p.get("id") for p in cfg.get("providers") or [] if isinstance(p, dict)}
            source["id"] = next_id("x", {t for t in taken if isinstance(t, str)})
            for channel in cfg.get("channels") or []:
                guide = channel.get("guide") if isinstance(channel, dict) else None
                if isinstance(guide, dict) and guide.get("xmltv_provider") == "plex":
                    guide["xmltv_provider"] = source["id"]
            log.warning('config.json: the Plex guide source with the id "plex" is now %s', source["id"])
            return


def _require(cond, message):
    if not cond:
        raise ConfigError(message)


def _int_in(value, low, high, what):
    _require(isinstance(value, int) and not isinstance(value, bool) and low <= value <= high,
             "%s must be a whole number from %s to %s" % (what, low, high))


def _num_in(value, low, high, what):
    _require(isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high,
             "%s must be a number from %s to %s" % (what, low, high))


def _str(value, what):
    _require(isinstance(value, str), "%s must be text" % what)


def _url(value, what, required=False):
    _str(value, what)
    if required:
        _require(value.strip() != "", "%s is required" % what)
    if value.strip():
        _require(not any(c.isspace() for c in value) and re.match(r"^https?://[^\s/]+", value.strip()) is not None,
                 "%s must start with http:// or https:// and contain no whitespace" % what)


def _media_folders(settings, dest):
    """Jellyfin's or Emby's two on demand folders: kept for VOD's return, only their type is checked."""
    for key in ("folder", dest + "_folder"):
        _str(settings.get(key), "%s.%s" % (dest, key))


def _egress(cfg):
    """The egress block: endpoints and the switches that decide whether any of them is used."""
    from app import egress as egressmod

    # A config written before this feature (or by a caller that omits the block) simply has it switched off:
    # validate fills the defaults rather than rejecting a file that never mentioned egress.
    block = cfg.get("egress")
    if block is None:
        cfg["egress"] = egressmod.default_settings()
        block = cfg["egress"]
    _require(isinstance(block, dict), "egress must be an object")
    for key, value in egressmod.default_settings().items():
        block.setdefault(key, value)
    _require(isinstance(block.get("enabled"), bool), "egress.enabled must be true or false")
    _require(block.get("mode") in ("auto", "fixed"), "egress.mode must be auto or fixed")
    # A string here makes the prober's own interval arithmetic raise on every loop, which ends the timer thread
    # and silently stops measuring; a number keeps the loop alive.
    _int_in(block.get("interval_minutes"), 5, 1440,
            "egress.interval_minutes (minutes between measurements, 5 to 1440)")
    endpoints = block.get("endpoints")
    _require(isinstance(endpoints, list), "egress.endpoints must be a list")
    _require(len(endpoints) <= 20, "egress supports at most 20 endpoints")
    seen = set()
    for endpoint in endpoints:
        _require(isinstance(endpoint, dict), "each egress endpoint must be an object")
        problem = egressmod.validate_endpoint(endpoint)
        _require(problem is None, "egress endpoint %s: %s" % (endpoint.get("name") or endpoint.get("id") or "?", problem))
        _require(ID_PATTERN.match(str(endpoint.get("id") or "")) is not None,
                 "an egress endpoint needs a simple id")
        _require(endpoint["id"] not in seen, "two egress endpoints share the id %s" % endpoint["id"])
        seen.add(endpoint["id"])
    assignments = block.get("assignments")
    _require(isinstance(assignments, dict), "egress.assignments must be an object")
    for provider_id, endpoint_id in assignments.items():
        _require(isinstance(endpoint_id, str), "egress.assignments[%s] must name an endpoint" % provider_id)
        _require(endpoint_id == egressmod.DIRECT or endpoint_id in seen,
                 "egress.assignments[%s] must be direct or the id of one of the endpoints" % provider_id)
    # What the last automatic round picked. Written by the prober, not the form, but validated the same way so a
    # removed endpoint cannot leave a provider pointing at an id that no longer exists.
    automatic = block.get("automatic")
    _require(isinstance(automatic, dict), "egress.automatic must be an object")
    for provider_id, endpoint_id in automatic.items():
        _require(isinstance(endpoint_id, str), "egress.automatic[%s] must name an endpoint" % provider_id)
        _require(endpoint_id == egressmod.DIRECT or endpoint_id in seen,
                 "egress.automatic[%s] must be direct or the id of one of the endpoints" % provider_id)
    default = block.get("default_endpoint")
    _require(isinstance(default, str), "egress.default_endpoint must be the id of one of the endpoints")
    _require(default in ("", egressmod.DIRECT) or default in seen,
             "egress.default_endpoint must be empty, direct, or the id of one of the endpoints")



def _zap_postal(lineup):
    from app.guide import zap2it
    return zap2it.clean_postal(lineup.get("country"), lineup.get("postal")) == lineup.get("postal")


def remote_origin(value):
    """Canonical HTTPS origin for the pairing directory, or empty if unsuitable."""
    if not isinstance(value, str) or not value.isascii():
        return ""
    match = re.fullmatch(r"https://([^:/]+)(?::([1-9][0-9]{0,4}))?/?", value.lower())
    if not match:
        return ""
    host, port = match.groups()
    private = (".local", ".internal", ".lan", ".home", ".localhost", ".home.arpa", ".localdomain")
    if not _REMOTE_HOSTNAME_RE.fullmatch(host) or host.endswith(private):
        return ""
    if port and int(port) > 65535:
        return ""
    return "https://" + host + (f":{port}" if port and port != "443" else "")


def validate(cfg):
    """Raise ConfigError with a readable message when cfg is not usable."""
    _require(isinstance(cfg, dict), "config must be a JSON object")
    server = cfg.get("server")
    _require(isinstance(server, dict), "server must be an object")
    _int_in(server.get("port"), 1, 65535, "server.port")
    # Deliberately no 7781 check here: a stored config on the tunnel port must still start
    # (the tunnel bind then fails and is swallowed); the save path refuses it (server.py).
    _url(server.get("base_url", ""), "server.base_url")
    _num_in(server.get("new_client_behind_seconds"), 0, 600, "server.new_client_behind_seconds")
    _num_in(server.get("channel_shutdown_delay"), 0, 3600, "server.channel_shutdown_delay")
    _require(isinstance(cfg.get("channels_dvr"), dict), "channels_dvr must be an object")
    _url(cfg["channels_dvr"].get("url", ""), "channels_dvr.url")
    _require(isinstance(cfg["channels_dvr"].get("enabled", True), bool), "channels_dvr.enabled must be true or false")
    _require(cfg.get("transcode") in TRANSCODE_VALUES,
             "transcode must be one of: %s" % ", ".join(TRANSCODE_VALUES))
    _require(isinstance(cfg.get("transcode_dolby", False), bool), "transcode_dolby must be true or false")
    al = cfg.get("audio_language", "")
    _require(isinstance(al, str) and (al == "" or re.fullmatch(r"[A-Za-z]{2,3}", al) is not None),
             "audio_language must be empty or a 2 or 3 letter language code")
    limits = cfg.get("quality", {})
    _require(isinstance(limits, dict), "quality must be an object")
    for place in ("home", "away"):
        limit = limits.get(place)
        if limit is not None:
            _require(isinstance(limit, dict) and len(limit) == 1 and set(limit) <= set(QUALITY_LIMITS),
                     "quality.%s must be null, max_height or max_kbps" % place)
            for key, value in limit.items():
                _int_in(value, *QUALITY_LIMITS[key], "quality.%s.%s" % (place, key))
    _require(isinstance(cfg.get("plex_guide"), dict) and isinstance(cfg["plex_guide"].get("enabled"), bool),
             "plex_guide.enabled must be true or false")
    zap = cfg.get("zap2it")
    _require(isinstance(zap, dict) and isinstance(zap.get("lineups"), list), "zap2it.lineups must be a list")
    for lineup in zap["lineups"]:
        _require(isinstance(lineup, dict) and lineup.get("country") in ("USA", "CAN")
                 and all(isinstance(lineup.get(k), str) and lineup.get(k) for k in ("postal", "headend", "lineup"))
                 and _zap_postal(lineup),
                 "a zap2it lineup needs a country (USA or CAN), postal, headend and lineup")
    plex = cfg.get("plex")
    _require(isinstance(plex, dict), "plex must be an object")
    _require(isinstance(plex.get("enabled"), bool), "plex.enabled must be true or false")
    _require(isinstance(plex.get("live_enabled", False), bool), "plex.live_enabled must be true or false")
    _require(isinstance(plex.get("convert_heavy", False), bool), "plex.convert_heavy must be true or false")
    _require(isinstance(plex.get("convert", True), bool), "plex.convert must be true or false")
    _require(isinstance(plex.get("convert_old_formats", False), bool), "plex.convert_old_formats must be true or false")
    _int_in(plex.get("port"), 1, 65535, "plex.port")
    _str(plex.get("identity_dir"), "plex.identity_dir")
    _url(plex.get("identity_url", ""), "plex.identity_url")
    jellyfin = cfg.get("jellyfin")
    _require(isinstance(jellyfin, dict), "jellyfin must be an object")
    _require(isinstance(jellyfin.get("enabled"), bool), "jellyfin.enabled must be true or false")
    _require(isinstance(jellyfin.get("live_enabled", False), bool), "jellyfin.live_enabled must be true or false")
    _url(jellyfin.get("url", ""), "jellyfin.url",
         required=jellyfin.get("live_enabled", False) is True)
    _str(cfg.get("thesportsdb_key", ""), "thesportsdb_key")
    _int_in((cfg.get("sports") or {}).get("game_limit"), SPORTS_GAME_LIMIT_MIN, SPORTS_GAME_LIMIT_MAX, "sports.game_limit")
    _require(isinstance(cfg.get("access"), dict) and isinstance(cfg["access"].get("require_signin_at_home"), bool),
             "access.require_signin_at_home must be true or false")
    _require(isinstance(cfg["access"].get("home_device_admin"), bool), "access.home_device_admin must be true or false")
    _require(isinstance(cfg["access"].get("remote_discovery"), bool), "access.remote_discovery must be true or false")
    address = cfg["access"].get("remote_url")
    _require(address == "" or remote_origin(address),
             "Enter a public HTTPS address such as https://tv.example.org without a path, or leave it blank for the tunnel.")
    _require(isinstance(cfg["access"].get("collect_captions"), bool), "access.collect_captions must be true or false")
    block = cfg.get("mail")
    _require(isinstance(block, dict), "mail must be an object")
    for key in ("host", "user", "password", "sender", "tested"):
        _str(block.get(key), "mail." + key)
    _int_in(block.get("port"), 1, 65535, "mail.port")
    _require(isinstance(block.get("verify_invites"), bool), "mail.verify_invites must be true or false")
    tunnel = cfg.get("tunnel")
    _require(isinstance(tunnel, dict), "tunnel must be an object")
    _require(tunnel.get("mode") in TUNNEL_MODES, "tunnel.mode must be off, free or account")
    for key in default_tunnel():
        _str(tunnel.get(key), "tunnel." + key)
    _require(tunnel["hostname"] == "" or HOSTNAME_RE.fullmatch(tunnel["hostname"]) is not None,
             "tunnel.hostname must be a host name like coax.example.com")
    home = cfg.get("home_https")
    _require(isinstance(home, dict), "home_https must be an object")
    for key in default_home_https():
        _str(home.get(key), "home_https." + key)
    _require(home["hostname"] == "" or HOSTNAME_RE.fullmatch(home["hostname"]) is not None,
             "home_https.hostname must be a host name like coax-home.example.com")
    _str(jellyfin.get("api_key"), "jellyfin.api_key")
    _str(jellyfin.get("token"), "jellyfin.token")
    _str(jellyfin.get("user"), "jellyfin.user")
    if jellyfin.get("live_enabled", False) is True:
        _require(jellyfin["api_key"].strip() != "" or jellyfin["token"].strip() != "",
                 "Connect to Jellyfin (Quick Connect) or enter an API key (Jellyfin Dashboard, API Keys)")
    _media_folders(jellyfin, "jellyfin")
    emby = cfg.get("emby")
    _require(isinstance(emby, dict), "emby must be an object")
    _require(isinstance(emby.get("enabled"), bool), "emby.enabled must be true or false")
    _require(isinstance(emby.get("live_enabled", False), bool), "emby.live_enabled must be true or false")
    _url(emby.get("url", ""), "emby.url",
         required=emby.get("live_enabled", False) is True)
    _str(emby.get("api_key"), "emby.api_key")
    if emby.get("live_enabled", False) is True:
        _require(emby["api_key"].strip() != "", "enter an Emby API key (Emby Dashboard, API Keys)")
    _media_folders(emby, "emby")
    _egress(cfg)
    recorder = cfg.get("recorder")
    if recorder is None:   # a config that never mentioned the recorder gets its defaults
        cfg["recorder"] = recorder = default_recorder()
    _require(isinstance(recorder, dict), "recorder must be an object")
    for key in ("keep_days", "max_gb"):
        value = recorder.get(key, 0)
        _require(type(value) in (int, float) and 0 <= value <= 100000, "recorder.%s must be a number, 0 or more" % key)

    providers = cfg.get("providers")
    _require(isinstance(providers, list), "providers must be a list")
    provider_ids = set()
    for provider in providers:
        _require(isinstance(provider, dict), "each provider must be an object")
        pid = provider.get("id")
        _require(isinstance(pid, str) and ID_PATTERN.match(pid), "provider id %r is not valid" % (pid,))
        _require(pid not in provider_ids, "provider id %s is used twice" % pid)
        provider_ids.add(pid)
        label = "provider %s" % (provider.get("name") or pid)
        _str(provider.get("name"), label + ": name")
        _require(provider["name"].strip() != "", label + ": name is required")
        _require(provider.get("type") in PROVIDER_TYPES, label + ": unknown provider type")
        _require(provider.get("format") in STREAM_FORMATS, label + ": format must be hls or ts")
        if provider["type"] in ("xtream", "fastchannels", "hdhomerun", "dvrhdhr"):
            _url(provider.get("server", ""), label + ": server", required=True)
        else:
            _url(provider.get("m3u_url", ""), label + ": M3U URL", required=True)
        _url(provider.get("xmltv_url", ""), label + ": XMLTV URL")
        _str(provider.get("user_agent"), label + ": user agent")
        _int_in(provider.get("max_streams", 0), 0, 1000, label + ": max streams")
        _num_in(provider.get("refresh_hours"), 0, 24 * 30, label + ": refresh hours (0 = manual only)")
        _require(isinstance(provider.get("auto_add"), bool), label + ": auto_add must be true or false")
        _require(isinstance(provider.get("enabled", True), bool), label + ": enabled must be true or false")
        _require(isinstance(provider.get("transcode_input", False), bool), label + ": transcode_input must be true or false")
        groups = provider.get("groups")
        _require(isinstance(groups, list) and all(isinstance(g, str) for g in groups),
                 label + ": groups must be a list of names")
        _require(isinstance(provider.get("event_groups", {}), dict), label + ": event_groups must be an object")
        sources = provider.get("sources", {})
        _require(isinstance(sources, dict), label + ": sources must be an object")
        for name, saved in sources.items():
            _require(isinstance(saved, dict) and saved.get("kind", "") in ("", "direct", "tve"),
                     "%s: source %s: kind must be direct, tve or empty" % (label, name))
            _int_in(saved.get("limit", 0), 0, 100, "%s: source %s: stream limit" % (label, name))
        _require(isinstance(provider.get("source_order", []), list), label + ": source_order must be a list")
        vod = provider.get("vod", {"movies": [], "series": []})
        _require(isinstance(vod, dict) and all(isinstance(vod.get(k, []), list) and all(isinstance(g, str) for g in vod.get(k, []))
                                               for k in ("movies", "series")),
                 label + ": vod must hold lists of movie and series group names")
        for key, what in (("library", "group names"), ("all", "group names"), ("picks", "title ids"),
                          ("plex_all", "group names"), ("plex_picks", "title ids"),
                          ("jellyfin_all", "group names"), ("jellyfin_picks", "title ids"),
                          ("emby_all", "group names"), ("emby_picks", "title ids")):
            part = vod.get(key, {})
            _require(isinstance(part, dict) and all(isinstance(part.get(k, []), list) and
                                                    all(isinstance(g, str) for g in part.get(k, []))
                                                    for k in ("movies", "series")),
                     label + ": vod.%s must hold lists of movie and series %s" % (key, what))
        lines = provider.get("lines")
        _require(isinstance(lines, list) and lines, label + ": at least one line is required")
        line_ids = set()
        for line in lines:
            _require(isinstance(line, dict), label + ": each line must be an object")
            lid = line.get("id")
            _require(isinstance(lid, str) and ID_PATTERN.match(lid), label + ": line id %r is not valid" % (lid,))
            _require(lid not in line_ids, label + ": line id %s is used twice" % lid)
            line_ids.add(lid)
            for key in ("name", "server", "username", "password", "search", "replace"):
                _str(line.get(key), "%s line %s: %s" % (label, lid, key))
            if (line.get("server") or "").strip():
                _require(not any(c.isspace() for c in line["server"]),
                         "%s line %s: server must contain no whitespace" % (label, lid))
                if "://" in line["server"]:
                    _url(line["server"], "%s line %s: server" % (label, lid))
            _int_in(line.get("max_streams"), 0, 1000, "%s line %s: max streams" % (label, lid))
            if provider["type"] == "xtream":
                _require(line["username"].strip() != "", "%s line %s: username is required" % (label, lid))
                _require(line["password"] != "", "%s line %s: password is required" % (label, lid))
            if line["search"]:
                try:
                    re.compile(line["search"])
                except re.error as exc:
                    raise ConfigError("%s line %s: search is not a valid regular expression (%s)"
                                      % (label, lid, exc))

    sources = cfg.get("xmltv_sources")
    _require(isinstance(sources, list), "xmltv_sources must be a list")
    source_ids = set()
    for source in sources:
        _require(isinstance(source, dict), "each XMLTV source must be an object")
        sid = source.get("id")
        _require(isinstance(sid, str) and ID_PATTERN.match(sid), "XMLTV source id %r is not valid" % (sid,))
        _require(sid not in source_ids and sid not in provider_ids,
                 "XMLTV source id %s is already used by another source or provider" % sid)
        source_ids.add(sid)
        label = "XMLTV source %s" % (source.get("name") or sid)
        _str(source.get("name"), label + ": name")
        _require(source["name"].strip() != "", label + ": name is required")
        if "plex" in source:
            # Plex's guide (app.guide.plexguide): a lineup id in place of an address
            plex = source["plex"]
            _require(isinstance(plex, dict) and isinstance(plex.get("lineup"), str)
                     and ID_PATTERN.match(plex["lineup"]), label + ": the Plex lineup id is not valid")
            # "plex" is where the plex_guide fill keeps its own stations (app.guide.plexguide.ENRICH)
            _require(sid != "plex", label + ': a Plex guide source cannot have the id "plex"; give it another id')
            _url(source.get("url", ""), label + ": URL")
        else:
            _url(source.get("url", ""), label + ": URL", required=True)
        _num_in(source.get("refresh_hours"), 1, 24 * 30, label + ": refresh hours")
    guide_sources = provider_ids | source_ids

    channels = cfg.get("channels")
    _require(isinstance(channels, list), "channels must be a list")
    channel_ids, uuids = set(), set()
    for channel in channels:
        _require(isinstance(channel, dict), "each channel must be an object")
        cid = channel.get("id")
        _int_in(cid, 1, 10 ** 9, "channel id")
        _require(cid not in channel_ids, "channel id %s is used twice" % cid)
        channel_ids.add(cid)
        label = "channel %s" % (channel.get("name") or cid)
        _require(isinstance(channel.get("uuid"), str) and channel["uuid"], label + ": uuid is missing")
        _require(channel["uuid"] not in uuids, label + ": uuid is used twice")
        uuids.add(channel["uuid"])
        for key in ("number", "name", "group", "logo"):
            _str(channel.get(key), "%s: %s" % (label, key))
        _require(channel["name"].strip() != "", "channel %s: name is required" % cid)
        if channel["number"].strip():
            _require(re.match(r"^\d+(\.\d+)?$", channel["number"].strip()) is not None,
                     label + ": number must look like 101 or 101.1")
        _require(isinstance(channel.get("enabled"), bool), label + ": enabled must be true or false")
        streams = channel.get("streams")
        _require(isinstance(streams, list), label + ": streams must be a list")
        for ref in streams:
            _require(isinstance(ref, dict) and isinstance(ref.get("provider"), str)
                     and isinstance(ref.get("stream_id"), str) and ref["stream_id"],
                     label + ": each stream needs provider and stream_id")
            _require(ref["provider"] in provider_ids,
                     label + ": stream refers to unknown provider %s" % ref["provider"])
        guide = channel.get("guide")
        _require(isinstance(guide, dict), label + ": guide must be an object")
        _require(guide.get("mode") in GUIDE_MODES, label + ": guide mode must be one of " + ", ".join(GUIDE_MODES))
        for key in ("station_id", "xmltv_id", "xmltv_provider"):
            _str(guide.get(key), "%s: guide.%s" % (label, key))
        plex_key = guide.get("plex_key", "")
        _require(plex_key == "" or (isinstance(plex_key, str) and ID_PATTERN.match(plex_key)),
                 label + ": guide.plex_key is not a Plex station id")
        if guide["xmltv_provider"]:
            _require(guide["xmltv_provider"] in guide_sources,
                     label + ": guide refers to unknown provider or XMLTV source %s" % guide["xmltv_provider"])
    _require((cfg.get("gracenote") or {}).get("guide", "") in GRACENOTE_GUIDES,
             "gracenote.guide must be one of: off, " + ", ".join(GRACENOTE_GUIDES[1:]))
    for i, region in enumerate((cfg.get("gracenote") or {}).get("regions") or []):
        _require(isinstance(region, dict) and re.match(r"^[A-Za-z]{3}$", str(region.get("country", "")))
                 and str(region.get("postal", "")).strip(),
                 "Gracenote region %d needs a 3-letter country code and a postal code" % (i + 1))
    backups = cfg.get("backups") or {}
    _require(re.match(r"^([01]\d|2[0-3]):[0-5]\d$", str(backups.get("time", ""))), "backup time must look like 03:30")
    _int_in(backups.get("keep"), 1, 365, "backups to keep")
    _int_in(cfg.get("next_channel_id"), 1, 10 ** 9 + 1, "next_channel_id")
    _require(cfg["next_channel_id"] > max(channel_ids, default=0), "next_channel_id must be above every channel id")

    lineups = cfg.get("lineups")
    _require(isinstance(lineups, list), "lineups must be a list")
    lineup_ids = set()
    for lineup in lineups:
        _require(isinstance(lineup, dict), "each lineup must be an object")
        lid = lineup.get("id")
        _require(isinstance(lid, str) and ID_PATTERN.match(lid),
                 "lineup id %r must use letters, digits, - or _" % (lid,))
        _require(lid not in lineup_ids, "lineup id %s is used twice" % lid)
        lineup_ids.add(lid)
        # DVR source-key collisions between lineups are refused at creation/edit in the server
        # (h_lineups_create/h_lineup_update), not here: validate also runs on load, and an existing
        # config whose ids collide must still start (its lineup view reports the shared source).
        _str(lineup.get("name"), "lineup %s: name" % lid)
        sn = lineup.get("start_number")
        _require(sn in (None, "") or (isinstance(sn, int) and not isinstance(sn, bool) and 0 <= sn <= 10 ** 7),
                 "lineup %s: start number must be a whole number" % lid)
        _require(isinstance(lineup.get("number_lineup_name", ""), str) and len(lineup.get("number_lineup_name", "")) <= 80,
                 "lineup %s: number_lineup_name must be a short name" % lid)
        _require(isinstance(lineup.get("collections_all", False), bool),
                 "lineup %s: collections_all must be true or false" % lid)
        _require(isinstance(lineup.get("collections_off", []), list)
                 and all(isinstance(g, str) for g in lineup.get("collections_off", [])),
                 "lineup %s: collections_off must be a list of group names" % lid)
        bs = lineup.get("block_start")
        _require(bs in (None, "") or (isinstance(bs, int) and not isinstance(bs, bool) and 0 <= bs <= 10 ** 7),
                 "lineup %s: block start must be a whole number" % lid)
        _require(isinstance(lineup.get("tuner_numbers", True), bool),
                 "lineup %s: tuner_numbers must be true or false" % lid)
        nl = lineup.get("number_lineup") or ""
        _require(isinstance(nl, str) and re.match(r"^[A-Za-z0-9-]{0,64}$", nl) is not None,
                 "lineup %s: number_lineup must be a Gracenote lineup id" % lid)
        _require(lineup.get("guide") in LINEUP_GUIDES,
                 "lineup %s: guide must be one of %s" % (lid, ", ".join(LINEUP_GUIDES)))
        _require(isinstance(lineup.get("enabled", True), bool), "lineup %s: enabled must be true or false" % lid)
        members = lineup.get("channels")
        _require(isinstance(members, list), "lineup %s: channels must be a list" % lid)
        for cid in members:
            _require(cid in channel_ids, "lineup %s: unknown channel %s" % (lid, cid))
        _require(len(set(members)) == len(members), "lineup %s: a channel is listed twice" % lid)
        # Optional dest source settings written by app.channels_dvr / app.livetv (kept as is): the
        # presence of a block is the opt-in. The keys are LIVE_DEST_BLOCKS's values, dvr included.
        for _dest_key in LIVE_DEST_BLOCKS.values():
            _require(isinstance(lineup.get(_dest_key, {}), dict), "lineup %s: %s must be an object" % (lid, _dest_key))
        groups = lineup.get("collections", [])
        _require(isinstance(groups, list) and all(isinstance(g, str) and g.strip() for g in groups),
                 "lineup %s: collections must be a list of group names" % lid)
        _require(len(set(groups)) == len(groups), "lineup %s: a collection group is listed twice" % lid)
    records = cfg.get("dvr_collections", {})
    _require(isinstance(records, dict), "dvr_collections must be an object")
    for name, rec in records.items():
        _require(isinstance(rec, dict), "collection %s must be an object" % name)
        _require(rec.get("mode") in ("mine", "shared"), "collection %s: mode must be mine or shared" % name)
        slug = rec.get("slug")
        _require(isinstance(slug, str) and (slug or rec.get("mode") == "mine"),
                 "collection %s: slug must be the DVR collection id" % name)
        _require(isinstance(rec.get("separate", False), bool), "collection %s: separate must be true or false" % name)
        _require(isinstance(rec.get("name", ""), str), "collection %s: name must be text" % name)
    slugs = [r.get("slug") for r in records.values() if isinstance(r, dict) and r.get("slug")]
    _require(len(set(slugs)) == len(slugs), "two collection groups use the same Channels DVR collection")
    return cfg


# ---------------------------------------------------------------- password masking

def _line_index(cfg):
    index = {}
    for provider in cfg.get("providers") or []:
        for line in provider.get("lines") or []:
            index[(provider.get("id"), line.get("id"))] = line
    return index


def mask(cfg):
    """Deep copy with every line password and the Jellyfin and Emby API keys and the TheSportsDB key replaced by MASK (empty ones stay
    empty)."""
    out = copy.deepcopy(cfg)
    for provider in out.get("providers") or []:
        for line in provider.get("lines") or []:
            if line.get("password"):
                line["password"] = MASK
    if out.get("thesportsdb_key"):
        out["thesportsdb_key"] = MASK
    for key in ("password", "tested"):   # tested is a hash over the password
        if isinstance(out.get("mail"), dict) and out["mail"].get(key):
            out["mail"][key] = MASK
    for key in ("api_token", "tunnel_token"):
        if isinstance(out.get("tunnel"), dict) and out["tunnel"].get(key):
            out["tunnel"][key] = MASK
    for dest in ("jellyfin", "emby"):
        for key in ("api_key", "token"):
            if isinstance(out.get(dest), dict) and out[dest].get(key):
                out[dest][key] = MASK
    # A Gluetun control-server key and a WARP+ licence are credentials too, and the egress block is returned by
    # GET /api/config like everything else.
    for endpoint in ((out.get("egress") or {}).get("endpoints") or []):
        if not isinstance(endpoint, dict):
            continue
        for key in ("api_key", "license_key"):
            if endpoint.get(key):
                endpoint[key] = MASK
    return out


def mask_provider(provider):
    return mask({"providers": [provider]})["providers"][0]


def mask_endpoint(endpoint):
    """One endpoint with its secrets replaced by MASK. Empty stays empty, so the form can tell "unset" from "set"."""
    if not isinstance(endpoint, dict):
        return endpoint
    out = dict(endpoint)
    for key in ("api_key", "license_key"):
        if out.get(key):
            out[key] = MASK
    return out


def unmasked_endpoint(endpoint, stored_cfg):
    """One endpoint with masked secrets replaced by the stored values.

    `GET /api/config` masks `api_key` and `license_key`, and the Settings form posts the row back as it holds it,
    so Test and Apply receive the mask itself. Without this, pressing either button on a saved endpoint sends
    "********" as the key and the control server rejects it - which reads as a wrong credential rather than as a
    masked field. A secret that is still masked and has no stored value stays empty: better to fail as unset than
    to send the mask.
    """
    if not isinstance(endpoint, dict):
        return endpoint
    out = dict(endpoint)
    previous = {e.get("id"): e for e in ((stored_cfg.get("egress") or {}).get("endpoints") or [])
                if isinstance(e, dict)}
    _restore_endpoint_secrets(out, previous.get(out.get("id")) or {})
    return out


# Each stored secret belongs to the address it was saved for: the control key to the control server, the WARP+
# licence to the SOCKS listener. A row whose address was edited gets the mask back as empty, never the old secret,
# or pressing Test after pointing a saved row somewhere else would send the stored key to the new host.
_SECRET_BOUND_TO = {"api_key": "control_url", "license_key": "socks"}


def _same_address(a, b):
    return str(a or "").strip().rstrip("/").lower() == str(b or "").strip().rstrip("/").lower()


def _restore_endpoint_secrets(endpoint, prior):
    """Replace MASK secrets in `endpoint` (in place) with `prior`'s, only where the bound address is unchanged."""
    for key, address in _SECRET_BOUND_TO.items():
        if endpoint.get(key) != MASK:
            continue
        if prior and _same_address(endpoint.get(address), prior.get(address)):
            endpoint[key] = prior.get(key, "")
        else:
            endpoint[key] = ""


def mail_moved(new, stored):
    """True when a mail block names another server or login: the stored password is not for it. A missing key keeps."""
    return any(k in new and new[k] != stored.get(k) for k in ("host", "port", "user"))


def unmask(new_cfg, old_cfg):
    """Replace MASK passwords in new_cfg with the stored value for the same provider and line (in place)."""
    old = _line_index(old_cfg)
    for provider in new_cfg.get("providers") or []:
        for line in provider.get("lines") or []:
            if line.get("password") == MASK:
                previous = old.get((provider.get("id"), line.get("id")))
                if previous is None:
                    raise ConfigError("line %s of provider %s has a masked password but no stored password; "
                                      "enter the password again" % (line.get("id"), provider.get("id")))
                line["password"] = previous.get("password", "")
    if new_cfg.get("thesportsdb_key") == MASK:
        new_cfg["thesportsdb_key"] = old_cfg.get("thesportsdb_key", "")
    block = new_cfg.get("mail")
    if isinstance(block, dict) and block.get("password") == MASK:
        stored = old_cfg.get("mail") or {}
        block["password"] = "" if mail_moved(block, stored) else stored.get("password", "")
    for key in ("api_token", "tunnel_token"):
        if isinstance(new_cfg.get("tunnel"), dict) and new_cfg["tunnel"].get(key) == MASK:
            new_cfg["tunnel"][key] = (old_cfg.get("tunnel") or {}).get(key, "")
    for dest in ("jellyfin", "emby"):
        server = new_cfg.get(dest)
        for key in ("api_key", "token"):
            if isinstance(server, dict) and server.get(key) == MASK:
                server[key] = (old_cfg.get(dest) or {}).get(key, "")
    # An endpoint detail can be a brand new one, so fall back to matching by id; an unknown id with a masked
    # secret cannot be recovered and is better empty than stored as the mask itself.
    previous = {e.get("id"): e for e in ((old_cfg.get("egress") or {}).get("endpoints") or [])
                if isinstance(e, dict)}
    for endpoint in ((new_cfg.get("egress") or {}).get("endpoints") or []):
        if not isinstance(endpoint, dict):
            continue
        _restore_endpoint_secrets(endpoint, previous.get(endpoint.get("id")) or {})
    return new_cfg


# ---------------------------------------------------------------- file I/O

def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:   # the file is already in place: atomic_write raising must mean nothing was written
            pass


def atomic_write(path, data, mode=0o600):
    """Write bytes to path atomically: temp file in the same directory, fsync, chmod, rename."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(directory)


class ConfigStore:
    """Thread-safe owner of the config file."""

    def __init__(self, path=DEFAULT_PATH):
        self.path = path
        self.data_dir = os.path.dirname(os.path.abspath(path))
        self._lock = threading.RLock()
        self._cfg = None
        self._unseen = None       # the config listeners last saw, while a newer one waits to be delivered
        self.discovery_generation = 0  # changes even when consecutive saves coalesce before notification
        self._notifying = False   # one thread delivers at a time, so listeners see saves in commit order
        # Change hooks: each is called as listener(old_cfg, new_cfg) after update() or replace() swaps in a config.
        self.listeners = []

    # -- reading
    def load(self):
        """Read the file (or create defaults), migrate, fill defaults and validate. Returns the config.
        A main file that cannot be used at all (bad JSON, or JSON that fails validation after migration:
        an upgrade tightening a rule, a restore carrying a newer shape) falls back to the known-good .bak;
        only if that also fails does loading refuse, with the main file's error."""
        with self._lock:
            if not os.path.exists(self.path):
                cfg = fill_defaults(migrate(default_config()))
                validate(cfg)
                self._cfg = cfg
                self._write(cfg)
                log.info("created %s", self.path)
                return cfg
            with open(self.path, "rb") as handle:
                raw = handle.read()

            def usable(blob):
                decoded = json.loads(blob.decode("utf-8-sig"))
                original = copy.deepcopy(decoded)   # fill_defaults mutates in place: the comparison below
                ready = fill_defaults(migrate(decoded))   # needs the pre-fill shape to tell whether to write
                validate(ready)
                return original, ready

            try:
                original, cfg = usable(raw)
            except (ValueError, TypeError, AttributeError, KeyError) as exc:
                try:
                    with open(self.path + ".bak", "rb") as handle:
                        original, cfg = usable(handle.read())
                except Exception:  # noqa: BLE001 - the .bak is only a fallback; its failure keeps the first error
                    raise ConfigError("%s is not usable (%s) and %s.bak does not load either" % (self.path, exc, self.path))
                log.error("%s is not usable (%s); using %s.bak", self.path, exc, self.path)
                # Keep the unusable original beside it (config.json.bad) before replacing: a newer-shape
                # config a future build could read must not be destroyed by the fallback. (Dec 2026 review)
                try:
                    atomic_write(self.path + ".bad", raw)
                except OSError:
                    pass
                atomic_write(self.path, json.dumps(cfg, indent=2).encode("utf-8"))
            self._cfg = cfg
            if cfg != original:
                self._write(cfg)
                log.info("updated defaults in %s", self.path)
            else:
                self._ensure_mode()
            return cfg

    def get(self):
        """Current config. Treat it as read-only; it is replaced, never mutated."""
        with self._lock:
            if self._cfg is None:
                return self.load()
            return self._cfg

    def snapshot(self):
        with self._lock:
            return copy.deepcopy(self.get())

    def masked(self):
        return mask(self.get())

    # -- writing
    def update(self, mutate):
        """Run mutate(cfg_copy) under the lock, then validate, save and swap in. Returns mutate's result."""
        with self._lock:
            cfg = copy.deepcopy(self.get())
            result = mutate(cfg)
            cfg = fill_defaults(cfg)
            validate(cfg)
            self._write(cfg)
            before, after = self._cfg["access"], cfg["access"]
            if before["remote_discovery"] and (not after["remote_discovery"] or
                                               remote_origin(before["remote_url"]) != remote_origin(after["remote_url"])):
                self.discovery_generation += 1
            old, self._cfg = self._cfg, cfg
            if self._unseen is None:
                self._unseen = old
        self._notify()
        return result

    def replace(self, new_cfg):
        """Replace the whole config (passwords that are MASK keep the stored value)."""
        with self._lock:
            new_cfg = copy.deepcopy(new_cfg)
            unmask(new_cfg, self.get())
            # A restore never changes the tunnel: an old backup would switch it off, a newer one bring back old
            # tokens, and the tunnel may be how the person restoring is connected.
            new_cfg["tunnel"] = copy.deepcopy(self.get().get("tunnel") or default_tunnel())
            # Nor the secure address at home: it goes with the tunnel's API token and a DNS record that is there now.
            new_cfg["home_https"] = copy.deepcopy(self.get().get("home_https") or default_home_https())
            # Nor who signs in at home: a restore keeps the server's accounts, and an old setting would switch it off.
            new_cfg["access"] = copy.deepcopy(self.get().get("access"))
            new_cfg["version"] = CURRENT_VERSION
            new_cfg["next_channel_id"] = max(int(new_cfg.get("next_channel_id") or 0),
                                             self.get().get("next_channel_id", 1))
            new_cfg["next_provider_id"] = max(int(new_cfg.get("next_provider_id") or 0),
                                              self.get().get("next_provider_id", 1))
            _rename_plex_source(new_cfg)    # a backup from before that id was refused must still restore
            new_cfg = fill_defaults(new_cfg)
            validate(new_cfg)
            self._write(new_cfg)
            old, self._cfg = self._cfg, new_cfg
            if self._unseen is None:
                self._unseen = old
        self._notify()
        return new_cfg

    def _notify(self):
        """Tell every listener about the newest config. A failing listener is logged, never raised.
        Listeners apply the pair they are given, so the pair always runs from the config they last saw
        to the newest one: a late delivery cannot flip state back, and a change is never lost behind
        an unrelated save (free -> off, then off -> off). One thread delivers at a time; a save that
        lands meanwhile (another thread's, or a listener's own) is delivered by that thread next,
        without waiting for it, so a listener blocked on a lock the saver holds cannot deadlock."""
        while True:
            with self._lock:
                if self._notifying or self._unseen is None:
                    return
                old_cfg, self._unseen, new_cfg = self._unseen, None, self._cfg
                self._notifying = True
            try:
                for listener in list(self.listeners):
                    try:
                        listener(old_cfg, new_cfg)
                    except Exception:  # noqa: BLE001
                        log.exception("config listener failed")
            finally:
                with self._lock:
                    self._notifying = False

    def _ensure_mode(self):
        try:
            if os.stat(self.path).st_mode & 0o077:
                os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _write(self, cfg):
        data = (json.dumps(cfg, indent=2, ensure_ascii=True) + "\n").encode("utf-8")   # ascii: a surrogate in a name must not abort the save
        if os.path.exists(self.path):
            # Keep one rolling backup of the previous good file.
            try:
                with open(self.path, "rb") as handle:
                    previous = handle.read()
                if previous != data:
                    atomic_write(self.path + ".bak", previous)
            except OSError as exc:
                log.warning("could not write %s.bak: %s", self.path, exc)
        atomic_write(self.path, data)


# ---------------------------------------------------------------- helpers used by the API

def new_channel(cfg, fields):
    """Create a channel dict with a fresh id and uuid, consuming next_channel_id (mutates cfg)."""
    channel = default_channel()
    for key in ("number", "name", "group", "logo", "enabled", "streams"):
        if key in fields:
            channel[key] = fields[key]
    if isinstance(fields.get("guide"), dict):
        channel["guide"].update(fields["guide"])
    channel["id"] = cfg["next_channel_id"]
    cfg["next_channel_id"] += 1
    channel["uuid"] = str(uuidlib.uuid4())
    return channel


def next_id(prefix, existing):
    """Next free id like p1, p2 (or l1, l2) not in existing."""
    numbers = [int(m.group(1)) for m in (re.match(r"^%s(\d+)$" % re.escape(prefix), e) for e in existing) if m]
    n = max(numbers, default=0) + 1
    while "%s%d" % (prefix, n) in existing:
        n += 1
    return "%s%d" % (prefix, n)
