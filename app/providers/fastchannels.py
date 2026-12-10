"""FastChannels (FC): catalog, and the state coax keeps about it.

FC is a local aggregator with no sign-in. Its channels come from /api/channels (paged), the source display names
from /api/sources. Only usable channels are offered: active, approved, not a duplicate, HLS, no DRM bridge. A channel
coax already uses stays in the catalog with a short reason in "fc_state" so the user sees why it stopped working.

State file {data_dir}/cache/fastchannels-<provider_id>.json:
  {"resolved": {fc_id: {"play_url", "xmltv_id"}}, "owned": [fc_id], "in_use": [fc_id],
   "sync": {"at": iso, "error": str, "enabled": int, "disabled": int, "owned": int},
   "provider": provider id, "server": FC address (so what coax turned on can be turned off after the provider goes),
   "plain_guide": true when FC's native output is off (see GUIDE),
   "drm": {fc_id: when} coax's engine found DRM-protected, for DRM_FOR seconds (see mark_drm)}

The guide is FC's native feed (GUIDE): every channel with its own programs, those with a Gracenote station included.
FC's plain /m3u and /epg.xml leave those out (they go to its Gracenote M3U, which has no XMLTV), so coax reads the
plain ones only when native output is switched off in FC.
"""

import json
import logging
import os
import re
import threading
import time
from urllib.parse import quote

from . import catalog, m3u
from .net import ProviderError, get

log = logging.getLogger("coax.providers")

PER_PAGE = 500
MAX_PAGES = 200   # a runaway "pages" value must not loop forever
_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]")
# A tune or a backup lookup that meets a channel coax has not resolved yet asks FC itself, but only briefly: the engine
# reads its backup list with a 5 s timeout, and Channels DVR gives a tune 20 s. After a failed ask, tunes leave that FC
# alone for DOWN_FOR seconds (the syncer keeps trying), so a down FC costs one short wait, not one per stream.
TUNE_DEADLINE = 3.0
GUIDE = "/feeds/default/native"     # FC's built-in feed of all enabled channels: <GUIDE>/m3u and <GUIDE>/epg.xml
DOWN_FOR = 30.0
_down = {}   # provider id -> time.monotonic() until which a tune does not ask FC

# Tuning (resolve) and the syncer (reconcile) both rewrite a provider's state file: each load_state ... save_state
# runs under that provider's lock, held only around the file, never across a call to FC.
_state_locks = {}
_state_locks_guard = threading.Lock()


def base(provider):
    return (provider.get("server") or "").strip().rstrip("/")


def state_path(provider_id):
    safe = _SAFE_ID.sub("_", str(provider_id)) or "_"
    return os.path.join(catalog.data_dir(), "cache", "fastchannels-%s.json" % safe)


def state_lock(provider_id):
    with _state_locks_guard:
        return _state_locks.setdefault(str(provider_id), threading.Lock())


def _empty_state():
    return {"resolved": {}, "owned": [], "in_use": [], "sync": {}, "provider": "", "server": "", "plain_guide": False,
            "drm": {}}


def load_state(provider_id):
    state = _empty_state()
    try:
        with open(state_path(provider_id), "r", encoding="utf-8") as handle:
            saved = json.load(handle)
    except (OSError, ValueError):
        return state
    if isinstance(saved, dict):
        for key, default in state.items():
            if isinstance(saved.get(key), type(default)):
                state[key] = saved[key]
    return state


def known_ids():
    """Provider ids that have a state file naming them (written by the syncer)."""
    folder = os.path.join(catalog.data_dir(), "cache")
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    ids = []
    for name in sorted(names):
        if name.startswith("fastchannels-") and name.endswith(".json"):
            try:
                with open(os.path.join(folder, name), "r", encoding="utf-8") as handle:
                    pid = json.load(handle).get("provider")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(pid, str) and pid and state_path(pid) == os.path.join(folder, name):
                ids.append(pid)
    return ids


def forget(provider_id):
    try:
        os.remove(state_path(provider_id))
    except OSError:
        pass


def save_state(provider_id, state):
    merged = _empty_state()
    merged.update(state)
    catalog.atomic_write_json(state_path(provider_id), merged)


class NoPlayUrl(ProviderError):
    """FC answered, but gave no play address for the channel."""


def _get(provider, path, label, params=None, deadline=None):
    """GET from FC, with a 401 or 403 said as the sign-in coax cannot do."""
    try:
        return get(base(provider) + path, provider, params=params, label=label, deadline=deadline)
    except ProviderError as exc:
        if "(HTTP 401)" in str(exc) or "(HTTP 403)" in str(exc):
            raise ProviderError("FastChannels asked for a sign-in; coax needs FastChannels without a sign-in")
        raise


def _get_json(provider, path, label, params=None, deadline=None):
    resp = _get(provider, path, label, params=params, deadline=deadline)
    try:
        return resp.json()
    except ValueError:
        raise ProviderError("%s did not answer JSON; is the address a FastChannels server?" % label)
    finally:
        resp.close()


def list_channels(provider):
    """Every channel FC knows, all pages. A channel coax found DRM-protected (mark_drm) and FC has not flagged reads as
    FC's own DRM flag, so the catalog and the syncer treat it as DRM."""
    channels = []
    page = 1
    while page <= MAX_PAGES:
        data = _get_json(provider, "/api/channels", "FastChannels channels",
                         params={"page": page, "per_page": PER_PAGE})
        if not isinstance(data, dict) or not isinstance(data.get("channels"), list):
            raise ProviderError("FastChannels channels answered an unexpected shape")
        channels.extend(c for c in data["channels"] if isinstance(c, dict))
        try:
            pages = int(data.get("pages") or 1)
        except (TypeError, ValueError):
            pages = 1
        if page >= pages:
            break
        page += 1
    marked = drm_marks(load_state(provider.get("id")))
    for channel in channels:
        if str(channel.get("id")) in marked and not drm(channel):
            channel["disable_reason"] = SEEN_DRM
    return channels


SEEN_DRM = "DRM: found by coax"   # read by drm() and channel_state() like FC's own "DRM:<type>"
DRM_FOR = 7 * 24 * 3600   # a mark lapses after a week: a channel FC stops encrypting comes back; one still DRM is
                          # marked again by the engine within one playlist read of its next tune


def drm_marks(state, now=None):
    """FC ids with a DRM mark that has not lapsed."""
    now = time.time() if now is None else now
    return {i for i, t in state["drm"].items() if isinstance(t, (int, float)) and now - t < DRM_FOR}


def mark_drm(provider, fc_id):
    """coax's engine found this channel DRM-protected: keep it, and take it out of the cached catalog now as
    fetch_catalog would (a channel coax uses stays listed with the reason). Playing it is left to the engine and
    Smart Standby; Unblock or Undo on the stream clears the mark (unmark_drm)."""
    pid, fc_id = provider.get("id"), str(fc_id)
    with state_lock(pid):
        state = load_state(pid)
        if fc_id in drm_marks(state):
            return
        live = drm_marks(state)
        state["drm"] = {i: t for i, t in state["drm"].items() if i in live}   # lapsed marks go
        state["drm"][fc_id] = time.time()
        save_state(pid, state)
    log.warning("FastChannels channel %s is DRM-protected; coax no longer offers or tunes it", fc_id)
    with catalog._lock_for(pid):
        cached = catalog.load(pid)
        if not cached:
            return
        streams = []
        for stream in cached["streams"]:
            if stream.get("stream_id") == fc_id:
                if fc_id not in {str(i) for i in state["in_use"]}:
                    continue
                stream = dict(stream, fc_state=channel_state({"disable_reason": SEEN_DRM}))
            streams.append(stream)
        catalog.atomic_write_json(catalog.cache_path(pid), dict(cached, streams=streams))


def unmark_drm(provider, fc_id):
    """The user lifted the stream's block by hand: drop coax's DRM mark. The catalog lists it again at its next
    refresh. Returns whether there was a mark."""
    pid, fc_id = provider.get("id"), str(fc_id)
    with state_lock(pid):
        state = load_state(pid)
        if fc_id not in state["drm"]:
            return False
        del state["drm"][fc_id]
        save_state(pid, state)
    log.info("FastChannels channel %s: DRM mark cleared by hand", fc_id)
    return True


def source_names(provider):
    """{source name: display name}."""
    data = _get_json(provider, "/api/sources", "FastChannels sources")
    if isinstance(data, dict):
        data = data.get("sources")
    names = {}
    for source in data if isinstance(data, list) else []:
        if isinstance(source, dict) and source.get("name"):
            names[source["name"]] = source.get("display_name") or source["name"]
    return names


def guide_url(provider):
    """FC's XMLTV: the native feed's, or the plain one when the last catalog read found native output off."""
    plain = load_state(provider.get("id"))["plain_guide"]
    return base(provider) + ("/epg.xml" if plain else GUIDE + "/epg.xml")


def plain_guide_after(provider, url, exc):
    """The plain XMLTV to download when url, the native feed's, answered 404 (FC's native output was switched off
    after the last catalog read), else "". The caller calls set_plain_guide once it has it."""
    response = getattr(exc, "response", None)
    if getattr(response, "status_code", None) != 404 or url != base(provider) + GUIDE + "/epg.xml":
        return ""
    return base(provider) + "/epg.xml"


def set_plain_guide(provider, plain):
    """Record whether FC's native output is off, for guide_url."""
    with state_lock(provider.get("id")):
        state = load_state(provider.get("id"))
        if state["plain_guide"] != plain:
            state["plain_guide"] = plain
            save_state(provider.get("id"), state)


def feed_ids(provider):
    """{(number, name): XMLTV id} of the channels in FC's feed. FC's XMLTV covers exactly these, under the feed's
    tvg-id; /api/channels gives no XMLTV id, but its "number" and "name" are the feed's tvg-chno and tvg-name, so the
    feed names the guide of a channel coax has not resolved yet. The native feed (GUIDE) answers 404 while FC's
    native output is off: then the plain /m3u, and the state says so for guide_url."""
    plain = False
    try:
        resp = _get(provider, GUIDE + "/m3u", "FastChannels feed")
    except ProviderError as exc:
        if not str(exc).endswith("HTTP 404"):
            raise
        plain, resp = True, _get(provider, "/m3u", "FastChannels feed")
    try:
        entries = m3u.parse_bytes(resp.content)["entries"]
    finally:
        resp.close()
    set_plain_guide(provider, plain)
    return {(e["num"], e["tvg_name"]): e["tvg_id"] for e in entries if e["num"] and e["tvg_id"]}


def drm(channel):
    """"bridge" for a DRM channel FC plays through one of its bridges, "no bridge" for one FC has no bridge for, else
    "". FC's audit decides it per source: with a bridge mode on that handles the source's license it keeps the channel
    active and sets requires_drm_bridge, without one it turns the channel off with a "DRM" or "DRM:<type>" reason."""
    if channel.get("requires_drm_bridge"):
        return "bridge"
    return "no bridge" if str(channel.get("disable_reason") or "").startswith("DRM") else ""


def channel_state(channel):
    """"" for a channel coax can play, else a short reason it cannot."""
    mark = drm(channel)
    if mark:
        # coax plays FC's plain route, which never goes through a bridge: a bridged channel does not play there either.
        return "DRM via bridge" if mark == "bridge" else "DRM, no bridge"
    if (channel.get("stream_type") or "hls") != "hls":
        return "DASH"
    if channel.get("is_duplicate"):
        return "duplicate"
    if channel.get("review_state") == "pending":
        return "pending review"
    if channel.get("review_state") != "approved":
        return "not approved"
    if not channel.get("is_active", True):
        return channel.get("disable_reason") or "inactive"
    return ""


def fetch_catalog(provider):
    channels = list_channels(provider)
    try:
        names = source_names(provider)
    except ProviderError as exc:
        # Display names only: the channels are what matters, so their own source names group them meanwhile.
        log.warning("FastChannels sources of provider %s failed (%s); grouping by source name", provider.get("id"), exc)
        names = {}
    try:
        feed = feed_ids(provider)
    except ProviderError as exc:
        # Guide ids only: the channels still play, and those coax has resolved keep their own id.
        log.warning("FastChannels feed of provider %s failed (%s); unresolved channels have no guide id",
                    provider.get("id"), exc)
        feed = {}
    state = load_state(provider.get("id"))
    in_use = {str(i) for i in state["in_use"]}
    root = base(provider)
    groups, streams = [], []
    for channel in channels:
        sid = str(channel.get("id"))
        reason = channel_state(channel)
        if reason and sid not in in_use:
            continue
        source = channel.get("source_name") or ""
        group = names.get(source) or source or "FastChannels"
        if group not in groups:
            groups.append(group)
        resolved = state["resolved"].get(sid) or {}
        play = resolved.get("play_url") or ""
        logo = channel.get("logo_display_url") or ""
        streams.append({
            "stream_id": sid,
            "name": channel.get("name") or sid,
            "group": group,
            "logo": root + logo if logo.startswith("/") else logo,
            "num": str(channel.get("number") or ""),
            # Number and name both: a renumber between the two reads must not give a channel another one's guide.
            "tvg_id": (resolved.get("xmltv_id")
                       or feed.get((str(channel.get("number") or ""), channel.get("name") or ""), "")),
            "station_id": str(channel.get("gracenote_id") or ""),
            "url": root + play if play.startswith("/") else play,
            "format": "hls",
            "fc_state": reason,
        })
    return {"groups": groups, "streams": streams}


def resolve(provider, fc_id, deadline=None):
    """Ask FC for a channel's play address and XMLTV id, and keep them in the state."""
    fc_id = str(fc_id)
    data = _get_json(provider, "/api/channels/%s/preview" % quote(fc_id, safe=""), "FastChannels preview",
                     params={"detect": 0}, deadline=deadline)
    _down.pop(str(provider.get("id")), None)
    play = data.get("play_url") if isinstance(data, dict) else ""
    if not isinstance(play, str) or not play:
        raise NoPlayUrl("FastChannels gave no play address for channel %s" % fc_id)
    channel = data.get("channel") if isinstance(data.get("channel"), dict) else {}
    source, source_id = channel.get("source_name") or "", channel.get("source_channel_id") or ""
    entry = {"play_url": play, "xmltv_id": "%s.%s" % (source, source_id) if source and source_id else ""}
    with state_lock(provider.get("id")):
        state = load_state(provider.get("id"))
        state["resolved"][fc_id] = entry
        save_state(provider.get("id"), state)
    return entry


def stream_url(provider, stream_id):
    """The playable address of one channel; resolves it first when coax has not yet (briefly, see TUNE_DEADLINE)."""
    entry = load_state(provider.get("id"))["resolved"].get(str(stream_id)) or {}
    play = entry.get("play_url")
    if not play:
        pid = str(provider.get("id"))
        if _down.get(pid, 0) > time.monotonic():
            raise ProviderError("FastChannels did not answer a moment ago; channel %s has no play address yet"
                                % stream_id)
        try:
            play = resolve(provider, stream_id, deadline=time.monotonic() + TUNE_DEADLINE)["play_url"]
        except NoPlayUrl:
            raise
        except ProviderError:
            _down[pid] = time.monotonic() + DOWN_FOR
            raise
    return play if "://" in play else base(provider) + play


def test_connection(provider):
    try:
        return {"ok": True, "streams": len(fetch_catalog(provider)["streams"])}
    except ProviderError as exc:
        return {"ok": False, "error": str(exc)}
