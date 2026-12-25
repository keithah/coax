"""Live channels for the client API (/client/v1): pure logic behind the thin handlers in app/server.py.

Read-only JSON for coax's own apps and the Kodi add-on: lineups, channels (numbers/groups verbatim from
app.guide.output, so they cannot drift from the M3U), windowed EPG from the guide indexes
(Browser.programmes) and capabilities. No network reads happen here: catalog data comes
through the caller's lookup (the server's CatalogCache, fed from the on-disk catalogs).
"""

import datetime
import hashlib
import importlib
import logging
import re
import time

from app import guide
from app.guide import xmltv

log = logging.getLogger("coax.pvr")

# Game channels keep their pool number (6000-6599); their uid is 1_000_000_000 + that
# number: a synthetic reserved range, disjoint from config channel ids (validated
# <= 10**9) and from the sports per-game channel_id counter (900000000 up, int32-safe).
GAME_UID_BASE = 1_000_000_000


def _output(output):
    return output if output is not None else importlib.import_module("app.guide.output")


def is_game(ch, output=None):
    try:
        return bool(_output(output).is_game(ch))
    except Exception:  # noqa: BLE001 - fall back to the marker key itself
        return isinstance(ch, dict) and "game_number" in ch


def channel_uid(ch, output=None):
    """The stable uid: a normal channel's config id, a game channel's reserved range."""
    if is_game(ch, output):
        return GAME_UID_BASE + int(ch["game_number"])
    return int(ch["id"])


def lineups(cfg):
    """Every lineup, disabled included with enabled:false (the app picks one)."""
    return [{"id": str(lineup.get("id")), "name": lineup.get("name") or str(lineup.get("id")),
             "enabled": lineup.get("enabled", True) is not False}
            for lineup in (cfg or {}).get("lineups") or []]


def _main_ref(cfg, ch):
    """(ref, stream) of the channel's first non-disabled ref on an enabled provider: the same
    resolution output._hls_main_url uses. The catalog stream is filled in by the caller."""
    refs, providers = _refs(cfg, ch)
    return (refs[0] if refs else None), providers


def _refs(cfg, ch):
    """(refs, providers): the channel's non-disabled refs on enabled providers, in order, and those providers by id."""
    providers = {p["id"]: p for p in (cfg or {}).get("providers") or []
                 if isinstance(p, dict) and p.get("enabled", True) is not False}
    return [ref for ref in ch.get("streams") or []
            if isinstance(ref, dict) and not ref.get("disabled") and ref.get("provider") in providers], providers


def _catalog_stream(catalog_lookup, provider_id, stream_id):
    if catalog_lookup is None:
        return None
    try:
        return catalog_lookup(provider_id, str(stream_id)) or None
    except Exception:  # noqa: BLE001 - no catalog: the clear stream still plays
        log.warning("pvr: catalog lookup failed for %s/%s", provider_id, stream_id, exc_info=True)
        return None


# The ref fields merged over the catalog stream (pinned by test_ref_only_complete_drm_counts): the drm{} sub-keys ride the
# ref's own "drm" dict (merged wholesale when the catalog stream has none), and every top-level key
# _complete_drm reads off a stream -- drm_manifest_url, manifest_url, license_url, license_type,
# drm_type, and the FairPlay fields.
_FAIRPLAY_TEXT = ("server_certificate_url", "content_id", "req_data", "wrapper", "unwrapper")
_REF_DRM_KEYS = ("drm_manifest_url", "manifest_url", "license_url", "license_type", "drm_type",
                 "manifest_kind", "server_certificate", "unwrapper_params") + _FAIRPLAY_TEXT


def _merged_stream(cfg, ch, catalog_lookup=None):
    """(stream, ref): the channel's main catalog stream with its main ref's DRM fields merged in
    (what capabilities() reads): the catalog stream copied, the ref's drm{} dict filled in wholesale when the catalog stream has none, and each _REF_DRM_KEYS
    field the ref carries copied over only when the stream lacks it. `stream` is {} when the channel
    has no main ref on an enabled provider; `ref` is that main ref or None."""
    ref, _providers = _main_ref(cfg, ch)
    return ({} if ref is None else _merge_ref(ref, catalog_lookup)), ref


def _merge_ref(ref, catalog_lookup):
    stream = dict(_catalog_stream(catalog_lookup, ref.get("provider"), ref.get("stream_id")) or {})
    if isinstance(ref.get("drm"), dict) and "drm" not in stream:
        stream["drm"] = ref["drm"]
    for key in _REF_DRM_KEYS:
        if key in ref and key not in stream:
            stream[key] = ref[key]
    return stream


# What a player still needs from a DRM block once its addresses are the relay's.
_RELAY_KEYS = ("server_certificate", "content_id", "req_data", "wrapper", "unwrapper", "unwrapper_params")


def relay_drm(provider, entry):
    """{"fairplay": (kind, drm block), "widevine": ...}: the key systems coax's DRM relay can play a channel with, from
    its "resolved" entry in the FastChannels state, FairPlay first. The blocks still name the source's addresses.

    A source with both systems has its Widevine stream under "widevine", or is stored as Widevine beside the FairPlay
    fields when one manifest carries both. FastChannels names a certificate only
    for a channel with a FairPlay variant, which is always HLS, also when the captured manifest is DASH."""
    fastchannels = importlib.import_module("app.providers.fastchannels")
    stored = str(entry.get("license_type") or "").strip().lower()
    out = {}
    sources = {s: entry for s in {"fairplay": ("fairplay",), "widevine": ("fairplay", "widevine")}.get(stored, ())}
    if entry.get("widevine"):
        sources["widevine"] = entry["widevine"]
    for system, source in sources.items():
        stream = {"drm": fastchannels._catalog_drm(fastchannels.base(provider), dict(source, license_type=system))}
        complete = _complete_drm(stream)
        if complete is not None:
            out[system] = ("hls" if system == "fairplay" else _drm_kind(stream, complete[0]), complete[1])
    return out


def drm_source(cfg, ch, fc_states=None):
    """(provider, "resolved" entry) of the channel's main stream in the FastChannels state, what relay_drm reads. None
    when the main stream is another provider's. fc_states: see stream_descs."""
    refs, providers = _refs(cfg, ch)
    provider = providers[refs[0]["provider"]] if refs else {}
    if provider.get("type") != "fastchannels":
        return None
    fc_states = {} if fc_states is None else fc_states
    if provider["id"] not in fc_states:
        fc_states[provider["id"]] = importlib.import_module("app.providers.fastchannels").load_state(provider["id"])
    return provider, fc_states[provider["id"]]["resolved"].get(str(refs[0].get("stream_id"))) or {}


def listed_channel(cfg, uid, output=None):
    """(channel, name) of a uid some lineup lists, by the same rules channels() answers with, else None. Only that channel
    goes through them: a player asks this for every key, and a whole lineup takes far longer to number."""
    output = _output(output)
    one = dict(cfg, channels=[ch for ch in cfg.get("channels") or [] if channel_uid(ch, output) == uid])
    for lineup in cfg.get("lineups") or []:
        # A game channel is not in the config, and whether a lineup has it can depend on all of the lineup's channels.
        rows = output.numbered(one, lineup["id"]) if one["channels"] else output.games(cfg, lineup)
        for ch, _number, name in rows:
            if channel_uid(ch, output) == uid:
                return ch, name
    return None


def _drm_only(provider, ref, catalog_lookup):
    """Whether the hub cannot play this stream because it is encrypted. A bridged one is clear."""
    if provider.get("type") == "fastchannels" and str(ref.get("stream_id")) in \
            importlib.import_module("app.providers.fastchannels").bridged(provider):
        return False
    stream = _merge_ref(ref, catalog_lookup)
    return bool(any(stream.get(key) for key in ("drm", "license_url", "license_type", "drm_type"))
                or "DRM" in str(stream.get("fc_state") or ""))


def stream_descs(cfg, lineup_id, ch, base_url, catalog_lookup=None, hls_served=None, output=None, fc_states=None):
    """Every way to play one channel, in the order coax would play them: the channel's main stream first. coax's own clear
    stream, and a DRM entry per key system the relay can complete for the main stream (addresses under /client/v1/drm):
    the DRM ones first only when coax cannot play the main stream itself. Empty when every stream is encrypted and the
    relay completes none.

    hls_served(channel id) is hub.channel_hls_direct. fc_states keeps each FastChannels state read, for a caller with
    many channels."""
    base = (base_url or "").rstrip("/")
    refs, providers = _refs(cfg, ch)
    out = []
    encrypted = [_drm_only(providers[ref["provider"]], ref, catalog_lookup) for ref in refs]
    if not refs or not all(encrypted):
        kind, ext = ("hls", "m3u8") if hls_served is not None and hls_served(ch.get("id")) else ("ts", "ts")
        address = "%s/stream/%s." % (base, ch.get("uuid") or "")
        out.append({"kind": kind, "url": address + ext, "limit_url": address + "ts", "is_realtime": True})
    source = drm_source(cfg, ch, fc_states)
    if source is not None:
        drmrelay = importlib.import_module("app.drmrelay")   # it imports this module
        for system, (kind, wire) in relay_drm(*source).items():
            if not drmrelay.addresses(*source, system):   # the relay would answer 404
                continue
            relay = "%s/client/v1/drm/%d/%s/" % (base, channel_uid(ch, output), system)
            drm = {"type": system, "key_system": wire["key_system"], "manifest_url": relay + "manifest"}
            if system == "fairplay":
                drm["certificate_url"] = relay + "certificate"
            drm["license_url"] = relay + "license"
            drm.update((key, wire[key]) for key in _RELAY_KEYS if key in wire)
            out.append({"kind": kind, "is_realtime": True, "drm": drm})
    if encrypted and encrypted[0]:   # the main stream is DRM only: coax's own stream is a backup
        out.sort(key=lambda s: "drm" not in s)
    return out


def channels(cfg, lineup_id, base, catalog_lookup=None, output=None, hls_served=None):
    """Channel records for one lineup: output.numbered() (order, numbers, games) and
    output.grouped() (group lists) verbatim. A disabled lineup numbers to [] here, so the
    answer is 200 []. Unknown lineup: output.numbered raises KeyError (the handler 404s first).
    `base` is the address the caller reaches coax at.
    """
    output = _output(output)
    fc_states = {}
    rows = output.numbered(cfg, lineup_id)
    try:
        grouped_rows = output.grouped(cfg, lineup_id)
    except Exception:  # noqa: BLE001 - groups are decoration: never empty the channel list for them
        log.exception("pvr: groups lookup failed for lineup %s", lineup_id)
        grouped_rows = []
    groups_by = {}
    for ch, groups in grouped_rows:
        groups_by[output.tvg_id(ch)] = list(groups)
    out = []
    for ch, number, name in rows:
        groups = groups_by.get(output.tvg_id(ch))
        if groups is None:      # game channels are absent from grouped(): their own group only
            groups = [g for g in [ch.get("group") or ""] if g]
        streams = stream_descs(cfg, lineup_id, ch, base, catalog_lookup=catalog_lookup, hls_served=hls_served,
                               output=output, fc_states=fc_states)
        out.append({
            "uid": channel_uid(ch, output),
            "number": "" if number is None else str(number),
            "name": name or ch.get("name") or "",
            "logo": xmltv._icon_url(ch.get("logo")),
            "group": groups[0] if groups else "",
            "groups": groups,
            "playable": bool(streams),
            "streams": streams,
        })
    return out


def epg_uid(channel_uid_value, start):
    """Deterministic 31-bit EPG id (never Python hash(), which changes per run)."""
    return max(1, int(hashlib.sha256(f"{channel_uid_value}:{int(start)}".encode()).hexdigest()[:8], 16)
               & 0x7FFFFFFF)


def season_episode(episode):
    """"1.4" -> (1, 4), ".4" -> (0, 4), "" -> (0, 0); a non-digit part reads as 0."""
    parts = ("" if episode is None else str(episode)).split(".")

    def part(text):
        return int(text) if text.isascii() and text.isdigit() else 0

    return part(parts[0]) if parts else 0, part(parts[1]) if len(parts) > 1 else 0


# Which words of a guide make which category: the first line that finds one of a program's words decides. A film about a
# sport is a film, sports news is sports, and a series that only names a sport is a series.
_CATEGORIES = tuple((name, re.compile(r"(.* )?(%s)( \(.*\))?" % words, re.I)) for name, words in (
    ("movie", "movies?|films?"),
    ("sports", r"e?sports?( .*)?|motorsports?|olympics"),
    ("news", "news.*"),
    ("kids", r"kids( .*)?|children(['\u2019]s)?( .*)?"),
    ("series", "series|miniseries|episode|shows?|sitcom|soap( opera)?"),
    ("sports", "football|soccer|basketball|baseball|softball|hockey|golf|tennis|boxing|martial arts|mma|wrestling|racing"
               "|rugby|cricket|volleyball|lacrosse"),
))


def category(genres):
    """A program's one category from its guide's words, "" when they name none. English words only."""
    words = [w.strip() for g in genres for w in re.split(r"[/,;|&]| - ", g)]
    for name, wanted in _CATEGORIES:
        if any(wanted.fullmatch(w) for w in words):
            return name
    return ""


def _field(prog, name, default=""):
    if isinstance(prog, dict):
        value = prog.get(name, default)
    else:
        value = getattr(prog, name, default)
    return default if value is None else value


def _programmes_for(programmes, ch, output):
    """The programmes of one channel. Browser.programmes keys by the int config id (the
    landed Phase-0 shape); the str id and the tvg-id are tolerated for stub seams."""
    if not isinstance(programmes, dict):
        return []
    for key in (ch.get("id"), str(ch.get("id")), output.tvg_id(ch)):
        if key in programmes:
            return programmes[key] or []
    return []


def _xmltv_time(text):
    """XMLTV stamp to Unix seconds (offset applied via guide.index.parse_time), else None."""
    try:
        ts = importlib.import_module("app.guide.index").parse_time(text)
        if ts is not None:
            return ts
    except Exception:  # noqa: BLE001 - fall through to the local formats below
        pass
    s = (text or "").strip()
    for fmt in ("%Y%m%d%H%M%S %z", "%Y%m%d%H%M%S%z", "%Y%m%d%H%M%S"):
        try:
            moment = datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.timezone.utc)
        return int(moment.timestamp())
    return None


def _elem_episode(elem):
    """(season, episode) for a game <programme> element, by the index rules (xmltv_ns
    zero-based first, then onscreen); game elements carry system="coax" only, so (0, 0)."""
    try:
        nums = elem.findall("episode-num") or []
        if nums:
            return season_episode(importlib.import_module("app.guide.index").episode_number(nums))
    except Exception:  # noqa: BLE001 - a season guess is never worth losing the programme
        pass
    return (0, 0)


def _game_epg_records(cfg, lineup_id, game_uids, only_uid, start, end, game_entries, now):
    """EPG records for the game channels among `game_uids`, from xmltv.game_entries elements.

    Game channels are not Browser.programmes rows (browse keys only config channels), and the
    livetv renderer takes games from game_entries verbatim, so the EPG here must merge the same
    elements here or game channels never have guide data. Only uids numbered() lists (and the
    only_uid filter, when set) appear; programmes are kept when they overlap [start, end).
    The server handler passes the window it parsed (h_client_epg's start/end); an omitted bound
    defaults like the handler's: now-3h to three days on.
    """
    wanted = [u for u in game_uids if only_uid is None or u == only_uid]
    if not wanted:
        return []
    anchor = int(now) if now is not None else int(time.time())
    win_start = anchor - 3 * 3600 if start is None else int(start)
    win_end = win_start + 3 * 86400 if end is None else int(end)
    fn = game_entries
    if fn is None:
        try:
            fn = getattr(importlib.import_module("app.guide.xmltv"), "game_entries", None)
        except Exception:  # noqa: BLE001 - no guide module (stub envs): no game EPG, as before
            log.exception("pvr: game entries lookup failed for lineup %s", lineup_id)
            return []
    if fn is None:
        return []
    try:
        # Signature-decided (never retry after a TypeError from inside the call, which
        # would mask a real bug and drop the anchor): stubs without `now` get the old call.
        import inspect
        try:
            _params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            _params = {}   # signature-less callable: no `now` kwarg (never mask a call error as a retry)
        if ("now" in _params and _params["now"].kind is not inspect.Parameter.POSITIONAL_ONLY) or \
                any(p.kind is inspect.Parameter.VAR_KEYWORD for p in _params.values()):
            _chans, progs = fn(cfg, lineup_id, now=anchor)
        else:
            _chans, progs = fn(cfg, lineup_id)
    except Exception:  # noqa: BLE001 - game EPG is a bonus: ordinary EPG still answers
        log.exception("pvr: game entries lookup failed for lineup %s", lineup_id)
        return []
    logins = guide.Logins(cfg)
    by_uid = {}
    for elem in progs or []:
        channel = elem.get("channel") or ""
        digits = ""
        for char in reversed(channel):      # "coax-game-6000" -> 6000
            if char.isdigit():
                digits = char + digits
            else:
                break
        if not digits:
            continue
        uid = GAME_UID_BASE + int(digits)
        if uid not in wanted:
            continue
        start_ts = _xmltv_time(elem.get("start"))
        stop_ts = _xmltv_time(elem.get("stop"))
        if start_ts is None or stop_ts is None or stop_ts <= start_ts:
            continue
        if not (stop_ts > win_start and start_ts < win_end):
            continue
        season, episode = _elem_episode(elem)
        icon = elem.find("icon")
        by_uid.setdefault(uid, []).append({
            "epg_uid": epg_uid(uid, start_ts),
            "channel_uid": uid,
            "start": start_ts,
            "end": stop_ts,
            "title": elem.findtext("title") or "",
            "subtitle": elem.findtext("sub-title") or "",
            "plot": elem.findtext("desc") or "",
            "season": season,
            "episode": episode,
            "year": 0,
            "category": "sports",
            "genres": [c.text for c in elem.findall("category") if c.text],
            "image": logins.link(xmltv._icon_url(icon.get("src") if icon is not None else "")),
        })
    out = []
    for uid in wanted:      # numbered() row order, as for ordinary channels
        out.extend(by_uid.get(uid, []))
    return out


def epg(cfg, lineup_id, programmes, only_uid=None, output=None, start=None, end=None,
        game_entries=None, now=None):
    """EPG records for a lineup's listed channels from Browser.programmes' {id: [Program]},
    plus the game channels' programmes from xmltv.game_entries (they are not browser rows).

    Only uids output.numbered() lists can appear: programmes for any other coax id are
    dropped, and a requested uid with no listed channel is simply absent (the handler
    answers 200 []). year is always 0 (the guide index has no year field) and the rating
    is omitted for the same reason. Unknown lineup: numbered raises KeyError.
    `start`/`end` bound the game programmes (see _game_epg_records); ordinary programmes
    arrive already windowed by the caller's browser.programmes call.
    """
    output = _output(output)
    logins = guide.Logins(cfg)
    out = []
    game_uids = []
    for ch, _number, _name in output.numbered(cfg, lineup_id):
        uid = channel_uid(ch, output)
        if is_game(ch, output):
            game_uids.append(uid)
        if only_uid is not None and uid != only_uid:
            continue
        for prog in _programmes_for(programmes, ch, output):
            start_ts = int(_field(prog, "start", 0) or 0)
            stop = int(_field(prog, "stop", 0) or 0)
            if stop <= start_ts:
                continue
            season, episode = season_episode(_field(prog, "episode", ""))
            genres = str(_field(prog, "genres", "") or "").splitlines()
            out.append({
                "epg_uid": epg_uid(uid, start_ts),
                "channel_uid": uid,
                "start": start_ts,
                "end": stop,
                "title": str(_field(prog, "title", "") or ""),
                "subtitle": str(_field(prog, "subtitle", "") or ""),
                "plot": str(_field(prog, "desc", "") or ""),
                "season": season,
                "episode": episode,
                "year": 0,
                "category": category(genres),
                "genres": genres,
                "image": logins.link(xmltv._icon_url(_field(prog, "image", ""))),
            })
    out.extend(_game_epg_records(cfg, lineup_id, game_uids, only_uid, start, end,
                                   game_entries, now))
    return out


# Known DRM types. FairPlay plays only in AVPlayer and only with a certificate, see _complete_drm.
KEY_SYSTEMS = {"widevine": "com.widevine.alpha", "playready": "com.microsoft.playready",
               "clearkey": "org.w3.clearkey", "fairplay": "com.apple.fps"}


def _drm_kind(stream, manifest):
    """The stream kind for a DRM manifest: dash for a .mpd or a captured manifest_kind,
    else hls."""
    drm = stream.get("drm") if isinstance(stream.get("drm"), dict) else {}
    kind = str(drm.get("manifest_kind") or stream.get("manifest_kind") or "").lower()
    if kind == "dash":
        return "dash"
    path = str(manifest or "").split("?", 1)[0].split("#", 1)[0].lower()
    return "dash" if path.endswith(".mpd") else "hls"


def _complete_drm(stream):
    """(manifest_url, wire drm block) when a catalog stream carries complete DRM data, else None.

    Complete means a manifest URL, a license URL and a license type with a known key system
    (never guessed here), and for FairPlay a server_certificate or server_certificate_url.
    Optional wire fields are emitted only when the catalog carries them.
    """
    if not isinstance(stream, dict):
        return None
    drm = stream.get("drm") if isinstance(stream.get("drm"), dict) else {}
    manifest = (drm.get("manifest_url") or drm.get("manifest") or stream.get("drm_manifest_url")
                or stream.get("manifest_url") or "")
    license_url = drm.get("license_url") or stream.get("license_url") or ""
    kind = str(drm.get("license_type") or drm.get("type") or stream.get("license_type")
               or stream.get("drm_type") or "").strip().lower()
    if not manifest or not license_url or kind not in KEY_SYSTEMS:
        return None
    certificate = drm.get("server_certificate") or stream.get("server_certificate")
    if kind == "fairplay" and not (certificate or drm.get("server_certificate_url")
                                   or stream.get("server_certificate_url")):
        return None
    wire = {"type": kind, "key_system": KEY_SYSTEMS[kind], "license_url": str(license_url)}
    if kind == "fairplay":
        if certificate:
            wire["server_certificate"] = str(certificate)
        for key in _FAIRPLAY_TEXT:
            value = drm.get(key) or stream.get(key)
            if value:
                wire[key] = str(value)
        params = drm.get("unwrapper_params") or stream.get("unwrapper_params")
        if isinstance(params, dict) and params:
            wire["unwrapper_params"] = {str(k): str(v) for k, v in params.items()}
    return str(manifest), wire


def _capabilities_catalog_lookup(catalogs):
    """A stream lookup over a capabilities `catalogs` cache: entry["by_id"] first (the
    CatalogCache entry the server hands it), then the entry's own catalog streams."""
    def lookup(provider_id, stream_id):
        entry = catalogs.get(provider_id)
        if not isinstance(entry, dict):
            return None
        by_id = entry.get("by_id")
        if isinstance(by_id, dict):
            return by_id.get(str(stream_id))
        streams = []
        if isinstance(entry.get("catalog"), dict):
            streams = entry["catalog"].get("streams") or []
        elif isinstance(entry.get("streams"), list):
            streams = entry["streams"]
        return next((s for s in streams if str(s.get("stream_id")) == str(stream_id)), None)
    return lookup


def capabilities(cfg, catalogs=None):
    """{"recorder": "none", "recordings": false, "timers": false, "drm": bool}, what app.clientapi adds its own to.

    The recorder block is inert in v1 (nothing reads it), so the answer is always "none".
    drm is data-driven: true only when some channel an enabled lineup lists (a disabled channel, or one in no
    enabled lineup, is never offered) has a merged stream (_merged_stream) that is complete (_complete_drm). It says
    that DRM data is there, not that the relay can play it: the channel's "streams" say that. A complete stream in a
    provider catalog that no channel references deliberately does not count: scanning every enabled provider's whole
    catalog on each call was unbounded work for a stream nobody can tune. Game channels count too: channels() offers
    them from app.sports.channels (never in cfg["channels"]).
    """
    drm = False
    if catalogs is not None:
        lookup = _capabilities_catalog_lookup(catalogs)
        # Merged (catalog + main ref) completeness over the channels enabled lineups
        # serve, so a ref-only completion counts here too. There is deliberately no catalog-wide phase: an unreferenced
        # catalog stream never flips this, and neither does a channel no lineup offers.
        served = set()
        for lu in (cfg or {}).get("lineups") or []:
            if isinstance(lu, dict) and lu.get("enabled") is not False:
                # The offered set channels() emits (output.listed_channels): source-only
                # (event-group) and uuid-less channels are never offered, so a complete
                # stream only they reference must not flip the capability. (A game channel
                # derived from a source-only channel is offered with copied refs and can
                # emit DRM this count misses — dormant while no complete DRM block exists.)
                try:
                    listed = _output(None).listed_channels(cfg, lu.get("id"))
                except Exception:  # noqa: BLE001 - a lineup that cannot be listed offers nothing
                    log.warning("pvr: listed channels lookup failed for capabilities", exc_info=True)
                    continue
                served.update(str(c.get("id")) for c in listed)
        for ch in (cfg or {}).get("channels") or []:
            if not isinstance(ch, dict) or ch.get("enabled") is False \
                    or str(ch.get("id")) not in served:
                continue
            # The catalog lookup alone: a catalog miss merges ref-only, and a partial catalog drm{} is
            # never completed by the ref's.
            try:
                merged, _ref = _merged_stream(cfg, ch, lookup)
            except Exception:  # noqa: BLE001 - a channel whose lookup fails never flips the capability
                log.warning("pvr: merged stream lookup failed for capabilities", exc_info=True)
                continue
            if _complete_drm(merged) is not None:
                drm = True
                break
        if not drm:
            drm = _game_drm(cfg, lookup)
    return {"recorder": "none", "recordings": False, "timers": False, "drm": drm}


def _game_drm(cfg, lookup):
    """Whether a live game channel an enabled lineup carries comes with complete DRM data: the same
    merge and predicate the config channels above are judged by. A game channel comes from
    app.sports.channels and never from cfg["channels"], so the loop above cannot see it."""
    output = _output(None)
    if not any(output.carries_games(lu) and not output.lineup_direct_hls(cfg, lu.get("id"))
               for lu in (cfg or {}).get("lineups") or []
               if isinstance(lu, dict) and lu.get("enabled") is not False):
        return False
    try:
        from app.sports import channels as game_channels
        games = game_channels.channels(cfg)
    except Exception:  # noqa: BLE001 - a bug in the sports code never flips the capability
        log.warning("pvr: game channel lookup failed for capabilities", exc_info=True)
        return False
    for ch in games:
        try:
            merged, _ref = _merged_stream(cfg, ch, lookup)
        except Exception:  # noqa: BLE001 - a channel whose lookup fails never flips the capability
            log.warning("pvr: merged stream lookup failed for a game channel", exc_info=True)
            continue
        if _complete_drm(merged) is not None:
            return True
    return False
